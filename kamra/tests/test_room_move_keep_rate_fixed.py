"""K-MOVE (BUG-P1-05): Cross-type room moves on fixed-rate / discounted stays & KMR-MOVE-001.

Runs both siteless (``python3 -m unittest kamra.tests.test_room_move_keep_rate_fixed``)
and on a real Frappe v16 + MariaDB 11.8.9 bench
(``bench --site test.localhost run-tests --module kamra.tests.test_room_move_keep_rate_fixed``).
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import re
import unittest
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

KAMRA_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = KAMRA_ROOT.parent
TRANSLATIONS_DIR = KAMRA_ROOT / "translations"

KMR_MOVE_001_TEMPLATE = (
	"KMR-MOVE-001: This move would change the stay's discount or fixed rate on {0}. "
	"Choose Complimentary to keep the current price, or set a new rate (Revenue Manager/Hotel Admin). "
	"Nothing was moved."
)
GENERIC_DISCOUNT_MSG = (
	"A discount is given on the booking screen, with a reason, and "
	"signed off by a supervisor when it needs one."
)
ALL_LOCALES = ("ar", "de", "es", "fil", "fr", "id", "pt", "zh")
FORBIDDEN_BRAND_RE = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala",
	re.I,
)

try:
	import frappe

	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		ensure_user,
		make_property,
		make_room,
		make_room_type,
	)

	_HAS_FRAPPE = bool(getattr(frappe, "db", None))
except Exception:
	_HAS_FRAPPE = False


class _SitelessValidationError(Exception):
	pass


class _SitelessPermissionError(Exception):
	pass


class _AttrDict(dict):
	def __getattr__(self, name):
		try:
			return self[name]
		except KeyError as exc:
			raise AttributeError(name) from exc

	def __setattr__(self, name, value):
		self[name] = value

	def get(self, key, default=None):
		return super().get(key, default)


def _parse_date(val) -> dt.date:
	if isinstance(val, dt.datetime):
		return val.date()
	if isinstance(val, dt.date):
		return val
	return dt.date.fromisoformat(str(val)[:10])


def _add_days(val, days: int) -> dt.date:
	return _parse_date(val) + dt.timedelta(days=int(days))


def _date_diff(end, start) -> int:
	return (_parse_date(end) - _parse_date(start)).days


def _cint(val) -> int:
	try:
		return int(float(val or 0))
	except (TypeError, ValueError):
		return 0


def _flt(val) -> float:
	try:
		return float(val or 0.0)
	except (TypeError, ValueError):
		return 0.0


class _SitelessReservationDoc(_AttrDict):
	"""Minimal in-memory Reservation stub exercising the real Reservation and api move functions."""

	def __init__(self, data: dict, *, before: dict | None = None, on_save=None):
		super().__init__(deepcopy(data))
		self["flags"] = _AttrDict()
		self["night_rates"] = [
			_AttrDict(r) if isinstance(r, dict) else r for r in (self.get("night_rates") or [])
		]
		self._before_data = deepcopy(before if before is not None else data)
		self._on_save = on_save

	def is_new(self) -> bool:
		return False

	def get_doc_before_save(self):
		if self._before_data is None:
			return None
		return _SitelessReservationDoc(self._before_data, before=None)

	def set(self, key, value):
		self[key] = value

	def stay_window(self) -> tuple:
		if not self.get("check_in_date") or not self.get("check_out_date"):
			return None, None
		first = _parse_date(self["check_in_date"])
		return first, max(_parse_date(self["check_out_date"]), _add_days(first, 1))

	def stay_nights(self) -> list[str]:
		first, last = self.stay_window()
		if not first:
			return []
		return [str(_add_days(first, i)) for i in range(_date_diff(last, first))]

	def quote_inputs(self) -> dict:
		return {
			"property": self.get("property"),
			"room_type": self.get("room_type_to_charge") or self.get("room_type"),
			"check_in_date": str(self.get("check_in_date")),
			"check_out_date": str(self.get("check_out_date")),
			"agreed_rate": _flt(self.get("agreed_rate")),
			"discount_type": self.get("discount_type"),
			"discount_value": _flt(self.get("discount_value")),
			"night_discounts": [
				(str(_parse_date(r.stay_date)), r.get("discount_type"), _flt(r.get("discount_value")), _cint(r.get("fixed_rate")))
				for r in (self.get("night_rates") or [])
				if r.get("discount_type") or _cint(r.get("fixed_rate"))
			],
		}

	@staticmethod
	def rate_lock_key_for(inputs: dict) -> str:
		import hashlib
		import json

		raw = json.dumps(inputs, sort_keys=True, default=str)
		return hashlib.sha1(raw.encode()).hexdigest()[:20]  # nosec B324 -- test double

	def save(self):
		if self._on_save:
			self._on_save(self)
		self._before_data = deepcopy({k: v for k, v in self.items() if k != "flags"})


def _load_reservation_guard_ns() -> dict:
	"""Load real ``discount_inputs`` and ``Reservation.guard_discount_inputs`` via AST (no bench required)."""
	path = KAMRA_ROOT / "kamra" / "doctype" / "reservation" / "reservation.py"
	tree = ast.parse(path.read_text(encoding="utf-8"))

	def _throw(msg, exc=_SitelessValidationError, title=None):
		raise exc(msg)

	fake_frappe = SimpleNamespace(
		throw=_throw,
		ValidationError=_SitelessValidationError,
		PermissionError=_SitelessPermissionError,
	)

	nodes = []
	for node in tree.body:
		if isinstance(node, ast.FunctionDef) and node.name == "discount_inputs":
			nodes.append(node)
		elif isinstance(node, ast.ClassDef) and node.name == "Reservation":
			methods = [
				item
				for item in node.body
				if isinstance(item, ast.FunctionDef) and item.name == "guard_discount_inputs"
			]
			nodes.append(
				ast.ClassDef(
					name="Reservation",
					bases=[],
					keywords=[],
					body=methods,
					decorator_list=[],
				)
			)

	ns = {
		"frappe": fake_frappe,
		"_": lambda s: s,
		"cint": _cint,
		"flt": _flt,
		"getdate": _parse_date,
		"add_days": _add_days,
		"date_diff": _date_diff,
	}
	mod = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
	exec(compile(mod, str(path), "exec"), ns)
	return ns


def _load_api_move_ns(fake_frappe, *, move_price_fn, guard_fn, target_room_type: str, target_room: str):
	"""Load real ``_move_option`` and ``_move_reservation`` from ``kamra/api.py`` via AST."""
	path = KAMRA_ROOT / "api.py"
	tree = ast.parse(path.read_text(encoding="utf-8"))
	wanted = {"_move_option", "_move_reservation", "_require_price_confirmation"}
	selected = [
		node
		for node in tree.body
		if (isinstance(node, ast.FunctionDef) and node.name in wanted)
		or (isinstance(node, ast.ClassDef) and node.name == "PriceConfirmationRequired")
	]

	import builtins

	real_import = builtins.__import__
	stub_modules = {
		"kamra.kamra.doctype.reservation.reservation": SimpleNamespace(
			lock_property_for_inventory=lambda prop: None
		),
		"kamra.folio": SimpleNamespace(room_assignment_start=lambda doc, room: "2031-03-12"),
		"kamra.ledger": SimpleNamespace(
			_currency_places=lambda prop: 0,
			_round_currency=lambda val, places=0: round(float(val or 0), places),
		),
		"kamra.checkin": SimpleNamespace(revocation_warnings=lambda doc, rooms, kind: []),
		"kamra.housekeeping": SimpleNamespace(clear_stay_room_state=lambda prop, room: None),
		"kamra.savings": SimpleNamespace(log_action=lambda *a, **kw: None),
		"kamra.business_date": SimpleNamespace(get_business_date=lambda prop: "2031-03-12"),
		"kamra.webhooks": SimpleNamespace(emit_rate_overridden=lambda *a, **kw: None),
		"kamra.approval_policy": SimpleNamespace(record_waiver=lambda *a, **kw: None),
		"kamra.authz": SimpleNamespace(verify_supervisor=lambda *a, **kw: "admin@test.local"),
	}

	def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
		if name in stub_modules:
			return stub_modules[name]
		return real_import(name, globals, locals, fromlist, level)

	ns = {
		"__builtins__": {**vars(builtins), "__import__": _guarded_import},
		"frappe": fake_frappe,
		"_": lambda s: s,
		"cint": _cint,
		"flt": _flt,
		"assert_property_access": lambda prop: None,
		"_room_move_target": lambda doc, room, strict=False, lock=False: _AttrDict(
			name=target_room, room_type=target_room_type, housekeeping_status="Clean"
		),
		"_move_approval_gate": lambda prop: SimpleNamespace(required=False, waived=False, reason=None),
		"_discount_sign_off": lambda doc, u, p: None,
		"_move_price": move_price_fn,
	}
	mod = ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[]))
	exec(compile(mod, str(path), "exec"), ns)
	return ns


class TestRoomMoveKeepRateFixedSiteless(unittest.TestCase):
	"""Siteless unit tests covering all 4 rows of Blueprint §5.3 + exact E3b destination tariff bug + KMR-MOVE-001."""

	def setUp(self):
		self.res_ns = _load_reservation_guard_ns()
		self.discount_inputs = self.res_ns["discount_inputs"]
		self.guard_discount_inputs = self.res_ns["Reservation"].guard_discount_inputs

	def _make_fake_frappe(self, docs: dict[str, _SitelessReservationDoc]):
		def _throw(msg, exc=_SitelessValidationError, title=None):
			raise exc(msg)

		return SimpleNamespace(
			throw=_throw,
			ValidationError=_SitelessValidationError,
			PermissionError=_SitelessPermissionError,
			session=SimpleNamespace(user="admin@test.local"),
			get_doc=lambda dt_name, name, for_update=False: docs[name],
			db=SimpleNamespace(
				get_value=lambda dt_name, name, field=None: "Clean",
				set_value=lambda *a, **kw: None,
			),
		)

	def _fixed_usd130_data(self) -> dict:
		return {
			"name": "RES-USD130",
			"property": "PROP-TH",
			"status": "Checked In",
			"room_type": "JS",
			"room_type_to_charge": None,
			"original_room_type": "JS",
			"room": "RM-102",
			"rate_plan": "CP",
			"check_in_date": "2031-03-12",
			"check_out_date": "2031-03-14",
			"auto_price": 1,
			"fixed_rate": 1,
			"agreed_rate": 545799.0,
			"amount_after_tax": 1091598.0,
			"discount_type": None,
			"discount_value": 0.0,
			"discount_currency": None,
			"discount_reason": None,
			"upgrade_type": "None",
			"night_rates": [
				{"stay_date": "2031-03-12", "rate": 545799.0, "base_rate": 545799.0, "fixed_rate": 0},
				{"stay_date": "2031-03-13", "rate": 545799.0, "base_rate": 545799.0, "fixed_rate": 0},
			],
		}

	def _desk_discounted_data(self) -> dict:
		return {
			"name": "RES-DESK",
			"property": "PROP-TH",
			"status": "Confirmed",
			"room_type": "JS",
			"room_type_to_charge": None,
			"original_room_type": "JS",
			"room": "RM-102",
			"rate_plan": "CP",
			"check_in_date": "2031-03-12",
			"check_out_date": "2031-03-14",
			"auto_price": 1,
			"fixed_rate": 0,
			"agreed_rate": 629768.0,
			"amount_after_tax": 839690.0,
			"discount_type": None,
			"discount_value": 0.0,
			"discount_currency": None,
			"discount_reason": "RATE-PROMO",
			"upgrade_type": "None",
			"night_rates": [
				{
					"stay_date": "2031-03-12",
					"rate": 419845.0,
					"base_rate": 629768.0,
					"discount_type": "Amount",
					"discount_value": 50.0,
					"discount_currency": "USD",
					"discount_reason": "RATE-PROMO",
					"fixed_rate": 0,
				},
				{
					"stay_date": "2031-03-13",
					"rate": 419845.0,
					"base_rate": 629768.0,
					"discount_type": "Amount",
					"discount_value": 50.0,
					"discount_currency": "USD",
					"discount_reason": "RATE-PROMO",
					"fixed_rate": 0,
				},
			],
		}

	def test_fixed_rate_usd130_keep_rate_source_complimentary_preserves_tuples(self):
		"""Row 1 (keep-rate): fixed_rate=1 USD 130 cross-type source/Complimentary move keeps room_type_to_charge & tuples."""
		doc = _SitelessReservationDoc(self._fixed_usd130_data(), on_save=self.guard_discount_inputs)
		before_tuples = self.discount_inputs(doc)

		def _move_price_source(res, new_type, rate_mode, agreed_rate, *, authoritative=False):
			self.assertEqual(rate_mode, "source")
			res.room_type_to_charge = res.get("room_type_to_charge") or res.room_type
			res.set("room_type", new_type)
			return {
				"current_amount": 1091598.0,
				"new_amount": 1091598.0,
				"difference": 0.0,
				"auto_price": True,
				"reprices": False,
				"needs_confirmation": False,
				"nights": [],
			}

		fake_frappe = self._make_fake_frappe({"RES-USD130": doc})
		api_ns = _load_api_move_ns(
			fake_frappe,
			move_price_fn=_move_price_source,
			guard_fn=self.guard_discount_inputs,
			target_room_type="DLX",
			target_room="RM-201",
		)
		out = api_ns["_move_reservation"](
			"RES-USD130", "RM-201", "Guest recovery", 0, "source", None, None, None, "Complimentary"
		)
		self.assertTrue(out["ok"])
		self.assertEqual(doc.room, "RM-201")
		self.assertEqual(doc.room_type, "DLX")
		self.assertEqual(doc.room_type_to_charge, "JS")
		self.assertEqual(doc.fixed_rate, 1)
		self.assertEqual(doc.agreed_rate, 545799.0)
		self.assertEqual(doc.amount_after_tax, 1091598.0)
		self.assertEqual(self.discount_inputs(doc), before_tuples)

	def test_fixed_rate_usd130_destination_equal_contract_tariff_clears_fixed_rate_without_refusal(self):
		"""Row 1 (exact Tankhill E3b BUG-P1-05): destination move onto an equal contract tariff (545799 == 545799) must not trip guard_discount_inputs."""
		for upgrade_type in ("None", "Paid"):
			with self.subTest(upgrade_type=upgrade_type):
				doc = _SitelessReservationDoc(self._fixed_usd130_data(), on_save=self.guard_discount_inputs)

				def _move_price_dest_equal_contract(res, new_type, rate_mode, agreed_rate, *, authoritative=False):
					self.assertEqual(rate_mode, "destination")
					# Exact mirror of kamra/api.py:_move_price when contract_rate resolves equal rate (USD 130 == 545,799 UGX)
					res.set("room_type", new_type)
					res.set("room_type_to_charge", None)
					res.set("fixed_rate", 0)
					res.set("agreed_rate", 545799.0)
					res.flags.kamra_contract_relocked = True
					return {
						"current_amount": 1091598.0,
						"new_amount": 1091598.0,
						"difference": 0.0,
						"auto_price": True,
						"reprices": True,
						"needs_confirmation": False,
						"nights": [
							{"date": "2031-03-12", "rate": 545799.0, "demand_premium_pct": 0},
							{"date": "2031-03-13", "rate": 545799.0, "demand_premium_pct": 0},
						],
					}

				fake_frappe = self._make_fake_frappe({"RES-USD130": doc})
				api_ns = _load_api_move_ns(
					fake_frappe,
					move_price_fn=_move_price_dest_equal_contract,
					guard_fn=self.guard_discount_inputs,
					target_room_type="DLX",
					target_room="RM-201",
				)
				out = api_ns["_move_reservation"](
					"RES-USD130", "RM-201", "Guest request", 1, "destination", None, None, None, upgrade_type
				)
				self.assertTrue(out["ok"])
				self.assertEqual(doc.room, "RM-201")
				self.assertEqual(doc.room_type, "DLX")
				self.assertIsNone(doc.room_type_to_charge)
				self.assertEqual(doc.fixed_rate, 0)
				self.assertEqual(doc.agreed_rate, 545799.0)
				self.assertEqual(doc.amount_after_tax, 1091598.0)

	def test_desk_discounted_stay_keep_rate_source_preserves_discounts(self):
		"""Row 2: Desk-discounted stay moved cross-type with rate_mode='source' keeps discounts intact."""
		doc = _SitelessReservationDoc(self._desk_discounted_data(), on_save=self.guard_discount_inputs)
		before_tuples = self.discount_inputs(doc)

		def _move_price_source(res, new_type, rate_mode, agreed_rate, *, authoritative=False):
			self.assertEqual(rate_mode, "source")
			res.room_type_to_charge = res.get("room_type_to_charge") or res.room_type
			res.set("room_type", new_type)
			return {
				"current_amount": 839690.0,
				"new_amount": 839690.0,
				"difference": 0.0,
				"auto_price": True,
				"reprices": False,
				"needs_confirmation": False,
				"nights": [],
			}

		fake_frappe = self._make_fake_frappe({"RES-DESK": doc})
		api_ns = _load_api_move_ns(
			fake_frappe,
			move_price_fn=_move_price_source,
			guard_fn=self.guard_discount_inputs,
			target_room_type="DLX",
			target_room="RM-201",
		)
		out = api_ns["_move_reservation"](
			"RES-DESK", "RM-201", "Guest recovery", 0, "source", None, None, None, "Complimentary"
		)
		self.assertTrue(out["ok"])
		self.assertEqual(doc.room_type, "DLX")
		self.assertEqual(doc.room_type_to_charge, "JS")
		self.assertEqual(doc.amount_after_tax, 839690.0)
		self.assertEqual(self.discount_inputs(doc), before_tuples)

	def test_room_move_genuine_discount_or_fixed_rate_change_refuses_kmr_move_001(self):
		"""Row 3 (ADR-0058): flags.kamra_room_move surfaces KMR-MOVE-001 with sorted affected dates without loosening guard."""
		# (a) Single night fixed_rate dropped while kamra_room_move is set -> names only that date
		base = self._desk_discounted_data()
		base["night_rates"][0]["fixed_rate"] = 1
		base["night_rates"][1]["fixed_rate"] = 1
		doc_one = _SitelessReservationDoc(base)
		doc_one.flags.kamra_room_move = True
		doc_one.night_rates[1]["fixed_rate"] = 0
		with self.assertRaises(_SitelessPermissionError) as ctx_one:
			self.guard_discount_inputs(doc_one)
		self.assertEqual(str(ctx_one.exception), KMR_MOVE_001_TEMPLATE.format("2031-03-13"))

		# (b) Both nights' discounts cleared while kamra_room_move is set -> names both dates sorted
		doc_both = _SitelessReservationDoc(self._desk_discounted_data())
		doc_both.flags.kamra_room_move = True
		for row in doc_both.night_rates:
			row["discount_type"] = None
			row["discount_value"] = 0.0
		with self.assertRaises(_SitelessPermissionError) as ctx_both:
			self.guard_discount_inputs(doc_both)
		self.assertEqual(str(ctx_both.exception), KMR_MOVE_001_TEMPLATE.format("2031-03-12, 2031-03-13"))

		# (c) Stay-level fixed_rate altered while kamra_room_move is set (without kamra_agreed_rate_override) -> names stay nights
		doc_stay = _SitelessReservationDoc(self._fixed_usd130_data())
		doc_stay.flags.kamra_room_move = True
		doc_stay.fixed_rate = 0
		with self.assertRaises(_SitelessPermissionError) as ctx_stay:
			self.guard_discount_inputs(doc_stay)
		self.assertEqual(str(ctx_stay.exception), KMR_MOVE_001_TEMPLATE.format("2031-03-12, 2031-03-13"))

		# (d) Even with kamra_agreed_rate_override=True, tampering with stay or night discount STILL refuses with KMR-MOVE-001
		doc_tamper = _SitelessReservationDoc(self._desk_discounted_data())
		doc_tamper.flags.kamra_room_move = True
		doc_tamper.flags.kamra_agreed_rate_override = True
		doc_tamper.night_rates[0]["discount_value"] = 99.0
		with self.assertRaises(_SitelessPermissionError) as ctx_tamper:
			self.guard_discount_inputs(doc_tamper)
		self.assertEqual(str(ctx_tamper.exception), KMR_MOVE_001_TEMPLATE.format("2031-03-12"))

		# (e) Negative control: without flags.kamra_room_move, existing generic PermissionError is unchanged
		doc_plain = _SitelessReservationDoc(self._fixed_usd130_data())
		doc_plain.fixed_rate = 0
		with self.assertRaises(_SitelessPermissionError) as ctx_plain:
			self.guard_discount_inputs(doc_plain)
		self.assertEqual(str(ctx_plain.exception), GENERIC_DISCOUNT_MSG)
		self.assertNotIn("KMR-MOVE-001", str(ctx_plain.exception))

	def test_same_type_move_preserves_fixed_rate_regression(self):
		"""Row 4: Same-type move on fixed_rate=1 USD 130 stay stays untouched."""
		doc = _SitelessReservationDoc(self._fixed_usd130_data(), on_save=self.guard_discount_inputs)
		before_tuples = self.discount_inputs(doc)

		def _move_price_same(res, new_type, rate_mode, agreed_rate, *, authoritative=False):
			self.assertEqual(rate_mode, "source")
			return {
				"current_amount": 1091598.0,
				"new_amount": 1091598.0,
				"difference": 0.0,
				"auto_price": True,
				"reprices": False,
				"needs_confirmation": False,
				"nights": [],
			}

		fake_frappe = self._make_fake_frappe({"RES-USD130": doc})
		api_ns = _load_api_move_ns(
			fake_frappe,
			move_price_fn=_move_price_same,
			guard_fn=self.guard_discount_inputs,
			target_room_type="JS",
			target_room="RM-112",
		)
		out = api_ns["_move_reservation"](
			"RES-USD130", "RM-112", "Noise", 0, "source", None, None, None, None
		)
		self.assertTrue(out["ok"])
		self.assertEqual(doc.room, "RM-112")
		self.assertEqual(doc.room_type, "JS")
		self.assertEqual(doc.fixed_rate, 1)
		self.assertEqual(self.discount_inputs(doc), before_tuples)

	def test_kmr_move_001_translation_in_all_8_locales_and_white_label_clean(self):
		"""ADR-0058 KMR-MOVE-001 string is white-label clean and localized in all 8 backend CSV catalogues."""
		self.assertIsNone(FORBIDDEN_BRAND_RE.search(KMR_MOVE_001_TEMPLATE))
		for lang in ALL_LOCALES:
			csv_path = TRANSLATIONS_DIR / f"{lang}.csv"
			self.assertTrue(csv_path.is_file(), f"Missing {csv_path}")
			with csv_path.open(encoding="utf-8", newline="") as handle:
				rows = [row for row in csv.reader(handle) if len(row) >= 2]
			matches = [row[1] for row in rows if row[0] == KMR_MOVE_001_TEMPLATE]
			with self.subTest(lang=lang):
				self.assertEqual(len(matches), 1, f"{lang}.csv must contain KMR-MOVE-001 exactly once")
				translation = matches[0].strip()
				self.assertTrue(translation)
				self.assertIn("KMR-MOVE-001", translation)
				self.assertIn("{0}", translation)
				self.assertIsNone(
					FORBIDDEN_BRAND_RE.search(translation),
					f"{lang}.csv KMR-MOVE-001 leaks forbidden brand name: {translation!r}",
				)


if _HAS_FRAPPE:

	class TestRoomMoveKeepRateFixedBench(AuditTestCase):
		"""Live Frappe v16 + MariaDB 11.8.9 integration tests for K-MOVE (BUG-P1-05 & KMR-MOVE-001)."""

		PROP = "UT KMove Tankhill"
		properties = (PROP,)

		def setUp(self):
			super().setUp()
			from kamra import pricing
			from kamra.tests.test_agreed_rate import set_setting

			self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.api", "kamra.ledger")
			make_property(
				self.PROP,
				country="Uganda",
				currency="UGX",
				business_date=d(0),
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=1,
			)
			set_setting(self.PROP, "rate_override_limit_pct", 100)
			self.js = make_room_type(self.PROP, "JS", base_price=629768)
			self.dlx = make_room_type(self.PROP, "DLX", base_price=545799)
			self.std = make_room_type(self.PROP, "STD", base_price=419845)
			self.r_js1 = make_room(self.PROP, self.js, "102")
			self.r_js2 = make_room(self.PROP, self.js, "112")
			self.r_dlx = make_room(self.PROP, self.dlx, "201")
			self.r_dlx2 = make_room(self.PROP, self.dlx, "202")
			self.r_dlx3 = make_room(self.PROP, self.dlx, "203")
			self.r_std = make_room(self.PROP, self.std, "301")
			self.plan = frappe.get_doc(
				{
					"doctype": "Rate Plan",
					"property": self.PROP,
					"code": "CP",
					"rate_plan_name": "Bed and Breakfast",
					"modifier_type": "Percent",
					"modifier_value": 0,
					"discount_eligible": 1,
				}
			).insert(ignore_permissions=True).name

			self.admin = ensure_user("ut.kmove.admin@test.local", ["Hotel Admin", "Front Desk"])
			self.desk = ensure_user("ut.kmove.desk@test.local", ["Front Desk"])
			for user in (self.admin, self.desk):
				frappe.db.delete("User Permission", {"user": user, "allow": "Property"})
				frappe.get_doc(
					{
						"doctype": "User Permission",
						"user": user,
						"allow": "Property",
						"for_value": self.PROP,
					}
				).insert(ignore_permissions=True)
			frappe.clear_cache()

			def _contract_rate(_prop, rt, _rp, _start, _end, *_args, **_kwargs):
				if rt == self.js:
					return (
						629768.0,
						{
							"currency": "USD",
							"property_currency": "UGX",
							"nightly": 150.0,
							"fx_rate": 4198.45,
							"fx_date": str(d(0)),
						},
					)
				if rt == self.dlx:
					return (
						545799.0,
						{
							"currency": "USD",
							"property_currency": "UGX",
							"nightly": 130.0,
							"fx_rate": 4198.45,
							"fx_date": str(d(0)),
						},
					)
				if rt == self.std:
					return (
						419845.0,
						{
							"currency": "USD",
							"property_currency": "UGX",
							"nightly": 100.0,
							"fx_rate": 4198.45,
							"fx_date": str(d(0)),
						},
					)
				return None

			self.enterContext(patch.object(pricing, "posting_fx_rate", return_value=(Decimal("4198.45"), str(d(0)))))
			self.enterContext(patch.object(pricing, "contract_rate", side_effect=_contract_rate))

		def _book_admin_usd130(self, *, check_in=None, check_out=None, room=None, check_in_now=True):
			from kamra import api

			prev = frappe.session.user
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			try:
				out = api.create_booking(
					property=self.PROP,
					room_type=self.js,
					room=room or self.r_js1,
					rate_plan=self.plan,
					check_in_date=check_in or d(0),
					check_out_date=check_out or d(2),
					guest_name="UT USD 130 Fixed",
					fixed_rate_amount=130,
					fixed_rate_currency="USD",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-PROMO",
				)
				name = out["reservation"]
				if check_in_now:
					api.check_in(name, room=room or self.r_js1)
				return frappe.get_doc("Reservation", name)
			finally:
				frappe.set_user(prev)  # nosemgrep: frappe-setuser -- restore user

		def test_fixed_rate_usd130_keep_rate_move_source_complimentary(self):
			"""Row 1 (keep-rate): fixed_rate=1 USD 130 stay moved JS -> DLX via source/Complimentary preserves all terms."""
			from kamra import api
			from kamra.kamra.doctype.reservation.reservation import discount_inputs

			stay = self._book_admin_usd130()
			before = discount_inputs(stay)
			self.assertEqual((int(stay.fixed_rate), float(stay.agreed_rate), float(stay.amount_after_tax)), (1, 545799.0, 1091598.0))

			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			out = api.move_reservation(
				stay.name,
				self.r_dlx,
				rate_mode="source",
				upgrade_type="Complimentary",
				reason="Guest recovery",
			)
			stay.reload()
			self.assertTrue(out["ok"])
			self.assertEqual(stay.room, self.r_dlx)
			self.assertEqual(stay.room_type, self.dlx)
			self.assertEqual(stay.room_type_to_charge, self.js)
			self.assertEqual(stay.upgrade_type, "Complimentary")
			self.assertEqual((int(stay.fixed_rate), float(stay.agreed_rate), float(stay.amount_after_tax)), (1, 545799.0, 1091598.0))
			self.assertEqual(discount_inputs(stay), before)

			# Also verify per-night fixed_rate=1 markers survive a cross-type keep-rate move
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			booked = api.create_booking(
				property=self.PROP,
				room_type=self.js,
				room=self.r_js2,
				rate_plan=self.plan,
				check_in_date=d(5),
				check_out_date=d(7),
				guest_name="UT PerNight Fixed",
			)
			api.set_reservation_discount(
				booked["reservation"],
				night_discounts=[
					{"date": str(d(5)), "discount_type": "Percent", "discount_value": 10, "discount_reason": "RATE-PROMO", "fixed_rate": 1},
					{"date": str(d(6)), "discount_type": "Percent", "discount_value": 10, "discount_reason": "RATE-PROMO", "fixed_rate": 1},
				],
				reason_code="RATE-PROMO",
				confirm_price=1,
			)
			pn = frappe.get_doc("Reservation", booked["reservation"])
			pn_before = discount_inputs(pn)
			api.move_reservation(
				pn.name,
				self.r_dlx2,
				rate_mode="source",
				upgrade_type="Complimentary",
				reason="Guest recovery",
			)
			pn.reload()
			self.assertEqual(pn.room_type, self.dlx)
			self.assertEqual(pn.room_type_to_charge, self.js)
			self.assertEqual(discount_inputs(pn), pn_before)

		def test_fixed_rate_usd130_destination_equal_tariff_move_e3b_regression(self):
			"""Row 1 (exact live Tankhill E3b BUG-P1-05): fixed_rate=1 USD 130 stay moved to equal-tariff DLX (USD 130) succeeds."""
			from kamra import api, business_date, folio

			# (a) Exact move_room(upgrade_type="None") path that returned HTTP 403 on Tankhill E3b
			stay_a = self._book_admin_usd130()
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			res_a = api.move_room(stay_a.name, self.r_dlx, upgrade_type="None", reason="Guest request")
			stay_a.reload()
			self.assertTrue(res_a["ok"])
			self.assertEqual(stay_a.room, self.r_dlx)
			self.assertEqual(stay_a.room_type, self.dlx)
			self.assertIsNone(stay_a.room_type_to_charge)
			self.assertEqual((int(stay_a.fixed_rate), float(stay_a.agreed_rate), float(stay_a.amount_after_tax)), (0, 545799.0, 1091598.0))

			# (b) move_reservation(rate_mode="destination", upgrade_type="Paid", confirm_price=1) on equal contract tariff
			stay_b = self._book_admin_usd130(check_in=d(4), check_out=d(6), room=self.r_js2, check_in_now=False)
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			res_b = api.move_reservation(
				stay_b.name,
				self.r_dlx2,
				rate_mode="destination",
				upgrade_type="Paid",
				confirm_price=1,
				reason="Guest request",
			)
			stay_b.reload()
			self.assertTrue(res_b["ok"])
			self.assertEqual(stay_b.room_type, self.dlx)
			self.assertEqual((int(stay_b.fixed_rate), float(stay_b.agreed_rate), float(stay_b.amount_after_tax)), (0, 545799.0, 1091598.0))

			# (c) Mid-stay Day 2 (after Night 1 charged) equal-tariff destination move
			stay_c = self._book_admin_usd130(check_in=d(0), check_out=d(2), room=self.r_js2, check_in_now=True)
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- night audit posting
			folio.post_room_night(stay_c, d(0))
			business_date.advance_business_date(self.PROP, d(0))
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			res_c = api.move_reservation(
				stay_c.name,
				self.r_dlx3,
				rate_mode="destination",
				upgrade_type="Paid",
				confirm_price=1,
				reason="Mid-stay move",
			)
			stay_c.reload()
			self.assertTrue(res_c["ok"])
			self.assertEqual(stay_c.room, self.r_dlx3)
			self.assertEqual(stay_c.room_type, self.dlx)
			self.assertEqual((int(stay_c.fixed_rate), float(stay_c.agreed_rate), float(stay_c.amount_after_tax)), (0, 545799.0, 1091598.0))

		def test_desk_discounted_stay_keep_rate_move_preserves_discounts(self):
			"""Row 2: Desk-discounted stays (per-night desk lower & stay-level %) move cross-type with discounts unchanged."""
			from kamra import api
			from kamra.kamra.doctype.reservation.reservation import discount_inputs

			# (a) Front Desk _desk_tariff_lower per-night discount stay moved by Hotel Admin & Front Desk
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- Front Desk persona
			b1 = api.create_booking(
				property=self.PROP,
				room_type=self.js,
				room=self.r_js1,
				rate_plan=self.plan,
				check_in_date=d(2),
				check_out_date=d(4),
				guest_name="UT Desk Lower",
				fixed_rate_amount=100,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-PROMO",
			)
			s1 = frappe.get_doc("Reservation", b1["reservation"])
			before_1 = discount_inputs(s1)
			disc_amt_1 = float(s1.discount_amount)
			total_1 = float(s1.amount_after_tax)
			self.assertGreater(disc_amt_1, 0)

			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			api.move_reservation(
				s1.name,
				self.r_dlx,
				rate_mode="source",
				upgrade_type="Complimentary",
				reason="Guest recovery",
			)
			s1.reload()
			self.assertEqual(s1.room_type, self.dlx)
			self.assertEqual(s1.room_type_to_charge, self.js)
			self.assertEqual(float(s1.discount_amount), disc_amt_1)
			self.assertEqual(float(s1.amount_after_tax), total_1)
			self.assertEqual(discount_inputs(s1), before_1)

			# (b) Stay-level Percent discount stay moved by Front Desk
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- Front Desk persona
			b2 = api.create_booking(
				property=self.PROP,
				room_type=self.js,
				room=self.r_js2,
				rate_plan=self.plan,
				check_in_date=d(6),
				check_out_date=d(8),
				guest_name="UT Stay Percent",
				discount_type="Percent",
				discount_value=10,
				discount_reason="RATE-PROMO",
			)
			s2 = frappe.get_doc("Reservation", b2["reservation"])
			before_2 = discount_inputs(s2)
			total_2 = float(s2.amount_after_tax)
			api.move_reservation(
				s2.name,
				self.r_dlx,
				rate_mode="source",
				upgrade_type="Complimentary",
				reason="Guest recovery",
			)
			s2.reload()
			self.assertEqual(s2.room_type, self.dlx)
			self.assertEqual(s2.room_type_to_charge, self.js)
			self.assertEqual(float(s2.amount_after_tax), total_2)
			self.assertEqual(discount_inputs(s2), before_2)

		def test_move_altering_discount_or_fixed_rate_refuses_kmr_move_001_and_nothing_moved(self):
			"""Row 3 (ADR-0058): A room move altering a discount or fixed-rate night without sign-off refuses with KMR-MOVE-001."""
			from kamra import api

			# (a) Per-night fixed_rate dropped during room move -> KMR-MOVE-001 naming exact date; DB unchanged
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			booked = api.create_booking(
				property=self.PROP,
				room_type=self.js,
				room=self.r_js1,
				rate_plan=self.plan,
				check_in_date=d(0),
				check_out_date=d(2),
				guest_name="UT Move Refusal Night",
			)
			api.set_reservation_discount(
				booked["reservation"],
				night_discounts=[
					{"date": str(d(0)), "discount_type": "Percent", "discount_value": 10, "discount_reason": "RATE-PROMO", "fixed_rate": 1},
					{"date": str(d(1)), "discount_type": "Percent", "discount_value": 10, "discount_reason": "RATE-PROMO", "fixed_rate": 1},
				],
				reason_code="RATE-PROMO",
				confirm_price=1,
			)
			doc = frappe.get_doc("Reservation", booked["reservation"])
			doc.flags.kamra_room_move = True
			doc.flags.kamra_room_move_audit = True
			doc.room = self.r_dlx
			doc.room_type = self.dlx
			doc.night_rates[1].fixed_rate = 0
			with self.assertRaises(frappe.PermissionError) as ctx_night:
				doc.save()
			self.assertEqual(str(ctx_night.exception), KMR_MOVE_001_TEMPLATE.format(str(d(1))))
			self.assertNotIn(str(d(0)), str(ctx_night.exception))
			doc.reload()
			self.assertEqual((doc.room, doc.room_type), (self.r_js1, self.js))

			# (b) Stay-level fixed_rate cleared while kamra_room_move is set (without override) -> KMR-MOVE-001 with all dates
			fixed_stay = self._book_admin_usd130(check_in=d(4), check_out=d(6), room=self.r_js2, check_in_now=False)
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			fixed_stay.flags.kamra_room_move = True
			fixed_stay.flags.kamra_room_move_audit = True
			fixed_stay.room = self.r_dlx
			fixed_stay.room_type = self.dlx
			fixed_stay.fixed_rate = 0
			with self.assertRaises(frappe.PermissionError) as ctx_stay:
				fixed_stay.save()
			self.assertEqual(str(ctx_stay.exception), KMR_MOVE_001_TEMPLATE.format(f"{d(4)}, {d(5)}"))
			fixed_stay.reload()
			self.assertEqual((fixed_stay.room, fixed_stay.room_type, int(fixed_stay.fixed_rate)), (self.r_js2, self.js, 1))

			# (c) Negative control without flags.kamra_room_move -> retains generic discount PermissionError
			plain = frappe.get_doc("Reservation", fixed_stay.name)
			plain.fixed_rate = 0
			with self.assertRaises(frappe.PermissionError) as ctx_plain:
				plain.save()
			self.assertEqual(str(ctx_plain.exception), GENERIC_DISCOUNT_MSG)
			self.assertNotIn("KMR-MOVE-001", str(ctx_plain.exception))

		def test_same_type_move_regression(self):
			"""Row 4: Same-type moves on fixed_rate=1 and desk-discounted stays succeed without altering pricing."""
			from kamra import api
			from kamra.kamra.doctype.reservation.reservation import discount_inputs

			stay = self._book_admin_usd130()
			before = discount_inputs(stay)
			frappe.set_user(self.admin)  # nosemgrep: frappe-setuser -- Hotel Admin persona
			out = api.move_reservation(stay.name, self.r_js2, rate_mode="source", reason="Noise")
			stay.reload()
			self.assertTrue(out["ok"])
			self.assertEqual(stay.room, self.r_js2)
			self.assertEqual(stay.room_type, self.js)
			self.assertEqual((int(stay.fixed_rate), float(stay.agreed_rate), float(stay.amount_after_tax)), (1, 545799.0, 1091598.0))
			self.assertEqual(discount_inputs(stay), before)
