"""RED->GREEN tests for Kamra PR K-UX-2 backend contracts.

Covers:
- BUG-P2-03: `kamra.api.movable_rooms` returns real `unavailable_reason`
  ("Out of Order", "Out of Service", "Blocked", "Dirty", "Occupied", "Booked")
  and `occupancy_status` rather than collapsing all unavailable rooms into "Booked".
- BUG-P2-10: Corporate booking (`Reservation.company`) auto-links
  `Folio.payee_company = reservation.company` (and `payee_type = "Company"`)
  when opening secondary windows (`open_window` / `window_folio`) or saving a
  window routing instruction, while preserving Window 1 as Guest and honoring
  explicit payee overrides; `_proforma_pdf` renders each charge's `stay_date`
  instead of repeating `posting_date`.
- BUG-P3-03: `reservation_detail` strips the property prefix from `rate_plan_name`
  fallback when `Rate Plan.rate_plan_name` is empty, and returns the human label
  when populated.
- BUG-P3-06 / BUG-P3-07: `add_folio_payments` and `checkout_context` expose
  additive `receipt_details` (payment method & amount per receipt, gated by Folio
  read permission) without breaking existing `rows` / `receipts` equality, and
  `checkout_context` exposes verified `fiscal_fdn`.

Runs both siteless (`python3 -m unittest kamra.tests.test_kux2_ops_tape_billing`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import ast
import json
import sys
import unittest
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


class _AttrDict(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value


def _load_functions(rel_path: str, names: tuple[str, ...], ns: dict, *, optional: tuple[str, ...] = ()) -> None:
	src = KAMRA / rel_path
	tree = ast.parse(src.read_text(encoding="utf-8"))
	by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
	nodes = []
	for name in (*names, *(n for n in optional if n in by_name)):
		node = by_name[name]
		node.decorator_list = []
		nodes.append(node)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(src), "exec"), ns)


class TestKux2OpsTapeBillingSiteless(unittest.TestCase):
	"""Siteless stdlib tests for K-UX-2 backend contracts."""

	def _run_movable_rooms(self, *, res_status: str, ci: str, co: str, rooms: list[dict],
	                       available_names: set[str], blocked_names: set[str] = frozenset(),
	                       in_house_names: set[str] = frozenset(), peers: list[dict] = ()):
		def get_all(doctype, filters=None, fields=None, order_by=None, pluck=None):
			if doctype == "Room":
				return [_AttrDict(r) for r in rooms]
			if doctype == "Reservation":
				return [_AttrDict(p) for p in peers]
			if doctype == "Room Block":
				rows = [_AttrDict(room=name) for name in sorted(blocked_names)]
				return [r.room for r in rows] if pluck == "room" else rows
			return []

		res = _AttrDict(
			name="RES-1", property="Tankhill Inn By SEB", room="JS-102",
			room_type="JS", status=res_status, check_in_date=ci, check_out_date=co,
		)
		frappe_stub = SimpleNamespace(
			get_doc=lambda dt, name: res,
			get_all=get_all,
			db=SimpleNamespace(
				get_value=lambda dt, name, field=None, **kw: {
					"JS": "Junior Suite", "DLX": "Deluxe",
				}.get(name, name),
				sql=lambda query, params=None, **kw: (
					[(name,) for name in sorted(blocked_names)]
					if "tabRoom Block" in query else []
				),
			),
		)
		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None
		kamra_pkg = ModuleType("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]

		ns = {
			"frappe": frappe_stub,
			"getdate": lambda v: date.fromisoformat(str(v)[:10]),
			"nowdate": lambda: "2026-12-10",
			"ROOM_MOVE_READY_STATUSES": frozenset({"Clean", "Inspected", "Ready"}),
			"_available_rooms_raw": lambda prop, rt, c1, c2, exclude_out_of_service=False: [
				_AttrDict(name=r["name"])
				for r in rooms
				if r["room_type"] == rt and r["name"] in available_names
			],
			"in_house_rooms": lambda prop: set(in_house_names),
		}
		_load_functions("api.py", ("movable_rooms",), ns)
		with patch.dict(sys.modules, {"kamra": kamra_pkg, "kamra.crs": crs_mod}):
			return ns["movable_rooms"]("RES-1")

	def test_p2_03_movable_rooms_exposes_real_unavailability_reasons_for_in_house_move(self):
		rooms = [
			{"name": "JS-102", "room_number": "102", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Occupied"},
			{"name": "JS-112", "room_number": "112", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Vacant"},
			{"name": "JS-103", "room_number": "103", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Dirty", "occupancy_status": "Vacant"},
			{"name": "JS-109", "room_number": "109", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Out of Order", "occupancy_status": "Vacant"},
			{"name": "JS-111", "room_number": "111", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Out of Service", "occupancy_status": "Vacant"},
			{"name": "JS-110", "room_number": "110", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Occupied"},
			{"name": "JS-115", "room_number": "115", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Vacant"},
			{"name": "DLX-108", "room_number": "108", "room_type": "DLX", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Vacant"},
		]
		# JS-112, JS-103, DLX-108 are unbooked in _available_rooms_raw; JS-115 has an active Room Block
		out = self._run_movable_rooms(
			res_status="Checked In",
			ci="2026-12-10",
			co="2026-12-12",
			rooms=rooms,
			available_names={"JS-112", "JS-103", "DLX-108"},
			blocked_names={"JS-115"},
			in_house_names={"JS-102", "JS-110"},
			peers=[{"name": "RES-2", "room": "JS-110"}],
		)
		by_num = {r["room_number"]: r for r in out}
		self.assertIsNone(by_num["112"]["unavailable_reason"])
		self.assertTrue(by_num["112"]["free"])
		self.assertEqual(by_num["103"]["unavailable_reason"], "Dirty")
		self.assertFalse(by_num["103"]["free"])
		self.assertEqual(by_num["109"]["unavailable_reason"], "Out of Order")
		self.assertEqual(by_num["111"]["unavailable_reason"], "Out of Service")
		self.assertEqual(by_num["110"]["unavailable_reason"], "Occupied")
		self.assertEqual(by_num["110"]["swap_reservation"], "RES-2")
		self.assertEqual(by_num["115"]["unavailable_reason"], "Blocked")
		self.assertEqual(by_num["103"]["occupancy_status"], "Vacant")

	def test_p2_03_movable_rooms_keeps_future_dirty_room_free_and_marks_booked_vs_ooo(self):
		rooms = [
			{"name": "JS-102", "room_number": "102", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Vacant"},
			{"name": "JS-103", "room_number": "103", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Dirty", "occupancy_status": "Vacant"},
			{"name": "JS-109", "room_number": "109", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Out of Order", "occupancy_status": "Vacant"},
			{"name": "JS-110", "room_number": "110", "room_type": "JS", "floor": "1",
			 "housekeeping_status": "Clean", "occupancy_status": "Vacant"},
		]
		out = self._run_movable_rooms(
			res_status="Confirmed",
			ci="2026-12-15",
			co="2026-12-18",
			rooms=rooms,
			available_names={"JS-103"},
		)
		by_num = {r["room_number"]: r for r in out}
		self.assertTrue(by_num["103"]["free"])
		self.assertIsNone(by_num["103"]["unavailable_reason"])
		self.assertEqual(by_num["109"]["unavailable_reason"], "Out of Order")
		self.assertEqual(by_num["110"]["unavailable_reason"], "Booked")

	def _run_open_window_harness(
		self,
		*,
		default_billing: str = "Room and F&B",
		credit_allowed: int = 1,
		billing_rules: list[dict] | None = None,
		res_extra: dict | None = None,
		group_row: dict | None = None,
	):
		inserted = []

		class FakeDoc(_AttrDict):
			meta = SimpleNamespace(has_field=lambda f: False)

			def insert(self, ignore_permissions=False):
				self["name"] = f"FOLIO-W{self['window_no']}"
				inserted.append(dict(self))
				return self

		res_row = _AttrDict(
			name="RES-CORP", property="Tankhill Inn By SEB",
			guest="GST-1", company="Leo Africa Institute",
			group_booking=None, pays_own_charges=0,
			**(res_extra or {}),
		)
		rules = [_AttrDict(r) for r in (billing_rules or [])]

		def fake_get_value(dt, name, fields=None, as_dict=False, for_update=False, **kw):
			if dt == "Reservation":
				return res_row
			if dt == "Corporate Account" and fields == "credit_allowed":
				return credit_allowed
			if dt == "Group Booking":
				return _AttrDict(group_row) if group_row else None
			return None

		def fake_get_values(dt, filters=None, fieldname=None, as_dict=False, pluck=False, for_update=False, **kw):
			if dt == "Company Billing Rule":
				if pluck and isinstance(fieldname, str):
					return [r.get(fieldname) for r in rules]
				return list(rules)
			return []

		frappe_stub = SimpleNamespace(
			_=lambda s: s,
			throw=lambda msg: (_ for _ in ()).throw(RuntimeError(msg)),
			db=SimpleNamespace(get_value=fake_get_value, get_values=fake_get_values),
			get_doc=lambda d: FakeDoc(d),
		)
		room_charges = frozenset({
			"Room", "Meal Plan", "Room Levy", "Early Check-in", "Late Checkout", "Early Departure",
			"Cleaning Fee", "Extra Guests", "Discount", "Rate Adjustment",
		})
		defaults_map = {
			"Room and F&B": room_charges | {"Food & Beverage"},
			"Room only": room_charges,
			"Everything": None,
			"Nothing (guest pays unless rules say so)": frozenset(),
		}
		settings_mod = ModuleType("kamra.settings")
		settings_mod.get_setting = lambda prop, key: default_billing if key == "default_company_billing" else None
		kamra_pkg = ModuleType("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]

		ns = {
			"frappe": frappe_stub,
			"DIRECT_BILL": "Company Credit",
			"COMPANY_BILLING_DEFAULTS": defaults_map,
			"DEFAULT_COMPANY_BILLING": "Room and F&B",
			"now_datetime": lambda: "2026-12-10 10:00:00",
			"_window_key": lambda reservation=None, group_booking=None: {"reservation": reservation},
			"next_window": lambda key, prop, start=2, for_update=False: start,
			"_company_credit": lambda company: company == "Leo Africa Institute" and bool(credit_allowed),
			"existing_company_folio": lambda res, for_update=False: None,
			"_recalculate": lambda doc: None,
		}
		_load_functions(
			"folio.py",
			("default_company_billing", "_company_pays", "open_window"),
			ns,
			optional=("_company_policy_pays", "_stay_company_policy_pays"),
		)
		return ns, inserted, {"kamra": kamra_pkg, "kamra.settings": settings_mod}

	def test_p2_10_open_window_auto_links_corporate_payee_company(self):
		ns, inserted, mods = self._run_open_window_harness(default_billing="Room and F&B", credit_allowed=1)
		with patch.dict(sys.modules, mods):
			# Default secondary window on a corporate stay auto-links Company + payee_company
			name = ns["open_window"](reservation="RES-CORP", window_no=2)
			self.assertEqual(name, "FOLIO-W2")
			self.assertEqual(inserted[-1]["payee_type"], "Company")
			self.assertEqual(inserted[-1]["payee_company"], "Leo Africa Institute")
			self.assertEqual(inserted[-1]["folio_type"], "Company")
			self.assertEqual(inserted[-1]["payment_method"], "Company Credit")

			# Explicit Guest override is respected
			ns["open_window"](reservation="RES-CORP", window_no=3, payee_type="Guest")
			self.assertEqual(inserted[-1]["payee_type"], "Guest")
			self.assertIsNone(inserted[-1]["payee_company"])

			# Explicit bill_to_name (named friend) stays Guest
			ns["open_window"](reservation="RES-CORP", window_no=4, bill_to_name="Guest Friend")
			self.assertEqual(inserted[-1]["payee_type"], "Guest")
			self.assertIsNone(inserted[-1]["payee_company"])

	def test_p1_2_open_window_respects_billing_policy_siteless(self):
		# P1-2: Under "Nothing (guest pays unless rules say so)", W2 must NOT silently bill Company Credit
		ns, inserted, mods = self._run_open_window_harness(
			default_billing="Nothing (guest pays unless rules say so)", credit_allowed=1,
		)
		with patch.dict(sys.modules, mods):
			ns["open_window"](reservation="RES-CORP", window_no=2)
			self.assertEqual(inserted[-1]["payee_type"], "Guest")
			self.assertIsNone(inserted[-1]["payee_company"])
			self.assertEqual(inserted[-1]["folio_type"], "Extra")
			self.assertIsNone(inserted[-1]["payment_method"])

			# Explicit caller choice (e.g. + Window UI) still links Company under Nothing policy
			ns["open_window"](
				reservation="RES-CORP", window_no=3,
				payee_type="Company", payee_company="Leo Africa Institute",
			)
			self.assertEqual(inserted[-1]["payee_type"], "Company")
			self.assertEqual(inserted[-1]["payee_company"], "Leo Africa Institute")

		# P1-2: Under Nothing policy WITH explicit Company Billing Rule(pay_by="Company"), W2 auto-links
		ns_rule, inserted_rule, mods_rule = self._run_open_window_harness(
			default_billing="Nothing (guest pays unless rules say so)",
			credit_allowed=1,
			billing_rules=[{"charge_type": "Room", "transaction_code": None, "pay_by": "Company"}],
		)
		with patch.dict(sys.modules, mods_rule):
			ns_rule["open_window"](reservation="RES-CORP", window_no=2)
			self.assertEqual(inserted_rule[-1]["payee_type"], "Company")
			self.assertEqual(inserted_rule[-1]["payee_company"], "Leo Africa Institute")

		# P1-2: Non-credit company with no billing rules pays nothing -> W2 stays Guest
		ns_nocred, inserted_nocred, mods_nocred = self._run_open_window_harness(
			default_billing="Room and F&B", credit_allowed=0,
		)
		with patch.dict(sys.modules, mods_nocred):
			ns_nocred["open_window"](reservation="RES-CORP", window_no=2)
			self.assertEqual(inserted_nocred[-1]["payee_type"], "Guest")
			self.assertIsNone(inserted_nocred[-1]["payee_company"])

	def test_p3_8_open_window_enforces_n_gte_2_guard_on_company_folio_type_siteless(self):
		# P3-8: Explicit n >= 2 guard ensures Window 1 NEVER auto-links Company even if folio_type="Company"
		ns_w1, inserted_w1, mods_w1 = self._run_open_window_harness(
			default_billing="Room and F&B", credit_allowed=1,
		)
		with patch.dict(sys.modules, mods_w1):
			ns_w1["open_window"](reservation="RES-CORP", window_no=1, folio_type="Company")
			self.assertEqual(inserted_w1[-1]["window_no"], 1)
			self.assertEqual(inserted_w1[-1]["payee_type"], "Guest")
			self.assertIsNone(inserted_w1[-1]["payee_company"])

	def test_p2_4_latest_folio_proforma_includes_stay_date_on_lines(self):
		payload = {
			"property": {"legal_name": "SEB HOTEL MUYENGA LTD", "currency": "UGX"},
			"guest": {"name": "David Okello"},
			"folio": {"name": "FOLIO-1", "payments_total": 0, "charges": []},
			"stay": {
				"reservation": "RES-1", "room": "102", "room_number": "102",
				"room_type": "JS", "room_type_name": "Junior Suite",
				"check_in": "2026-12-10", "check_out": "2026-12-13", "nights": 3,
			},
			"lines": [
				{"posting_date": "2026-12-10", "stay_date": "2026-12-10", "description": "Night 1", "charge_type": "Room", "total": 415647},
				{"posting_date": "2026-12-10", "stay_date": "2026-12-11", "description": "Night 2", "charge_type": "Room", "total": 415647},
			],
			"projected_lines": [
				{"posting_date": "2026-12-10", "stay_date": "2026-12-12", "description": "Night 3", "charge_type": "Room", "total": 415647},
			],
			"payments": [],
			"estimate": {"grand_total": 1246941, "balance": 1246941},
		}
		pf_row = _AttrDict(
			name="PF-FOLIO-1-01", generated_on="2026-12-10 10:00:00",
			payload=json.dumps(payload), grand_total=1246941, balance=1246941,
		)
		frappe_stub = SimpleNamespace(
			db=SimpleNamespace(
				get_value=lambda dt, filt, fields=None, as_dict=False, order_by=None, **kw: (
					"Tankhill Inn By SEB" if dt == "Folio" else pf_row
				),
			),
		)
		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None
		kamra_pkg = ModuleType("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]
		ns = {"frappe": frappe_stub, "json": json}
		_load_functions("api.py", ("latest_folio_proforma",), ns)
		with patch.dict(sys.modules, {"kamra": kamra_pkg, "kamra.crs": crs_mod}):
			out = ns["latest_folio_proforma"]("FOLIO-1")
		self.assertEqual([line.get("stay_date") for line in out["invoice"]["lines"]], ["2026-12-10", "2026-12-11"])
		self.assertEqual([line.get("stay_date") for line in out["invoice"]["projected_lines"]], ["2026-12-12"])

	def test_p2_3_save_routing_instruction_never_opens_folio_on_closed_stay_siteless(self):
		opened_windows = []

		class FakeRoutingDoc(_AttrDict):
			def __getattr__(self, key):
				return self.get(key)

			def is_new(self):
				return not bool(self.get("name"))

			def set(self, key, val):
				self[key] = val

			def append(self, key, val):
				self.setdefault(key, []).append(_AttrDict(val))

			def insert(self, ignore_permissions=False):
				self["name"] = "RI-CLOSED-1"
				return self

			def save(self, ignore_permissions=False):
				return self

		def fake_get_value(dt, name, fields=None, as_dict=False, **kw):
			if dt == "Reservation":
				row = _AttrDict(
					name=name, property="Tankhill Inn By SEB", status="Checked Out",
					company="Leo Africa Institute", group_booking=None, pays_own_charges=0,
				)
				if isinstance(fields, str):
					return row.get(fields)
				return row
			return None

		frappe_stub = SimpleNamespace(
			parse_json=json.loads,
			throw=lambda msg, exc=None: (_ for _ in ()).throw(RuntimeError(msg)),
			db=SimpleNamespace(exists=lambda *a, **kw: False, get_value=fake_get_value),
			get_doc=lambda d: FakeRoutingDoc(d),
		)
		folio_mod = ModuleType("kamra.folio")
		folio_mod.window_folio = lambda **kw: (
			None if kw.get("existing_only") else (opened_windows.append(kw) or "FOLIO-UNWANTED")
		)
		folio_mod._stay_company_policy_pays = lambda *a, **kw: True
		folio_mod._company_pays = lambda *a, **kw: True
		savings_mod = ModuleType("kamra.savings")
		savings_mod.log_action = lambda *a, **kw: None
		kamra_pkg = ModuleType("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]

		ns = {
			"frappe": frappe_stub,
			"_": lambda s: s,
			"cint": lambda v: int(v or 0),
			"flt": lambda v: float(v or 0),
			"DAYS": ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"),
			"assert_record_access": lambda *a, **kw: None,
			"assert_property_access": lambda *a, **kw: None,
			"_resolve_routing_scope": lambda res, gb: ("Tankhill Inn By SEB", {"reservation": res}),
			"_serialize_instruction": lambda doc: dict(doc),
			"line_code": lambda ct, tc=None: tc,
			"code_charge_type": lambda tc: None,
		}
		_load_functions("routing.py", ("save_routing_instruction",), ns, optional=("_routing_instruction_company_pays",))
		with patch.dict(sys.modules, {
			"kamra": kamra_pkg,
			"kamra.folio": folio_mod,
			"kamra.savings": savings_mod,
		}):
			ns["save_routing_instruction"]({
				"reservation": "RES-CLOSED",
				"target_type": "Window",
				"target_window": 2,
				"codes": [{"charge_type": "Room"}],
			})
		self.assertEqual(opened_windows, [], "Saving routing on a Checked Out stay must never open a folio")

	def test_p2_10_proforma_pdf_uses_stay_date_for_advance_billed_nights(self):
		captured_html = []
		frappe_stub = SimpleNamespace(local=SimpleNamespace(lang="en"))

		pdf_mod = ModuleType("frappe.utils.pdf")
		pdf_mod.get_pdf = lambda html: (captured_html.append(html) or b"%PDF")
		utils_mod = ModuleType("frappe.utils")
		utils_mod.pdf = pdf_mod
		frappe_pkg = ModuleType("frappe")
		frappe_pkg.utils = utils_mod
		frappe_pkg.local = frappe_stub.local

		custom_reports = ModuleType("kamra.custom_reports")
		custom_reports._page_html = lambda title, meta, body, lang: body
		ledger_mod = ModuleType("kamra.ledger")
		from decimal import Decimal
		ledger_mod._money = lambda v: Decimal(str(v or 0))
		ledger_mod._settlement_places = lambda raw, v: 0
		pricing_mod = ModuleType("kamra.pricing")
		pricing_mod._minor_unit = lambda c: 0
		kamra_pkg = ModuleType("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]

		ns = {
			"json": json,
			"frappe": frappe_stub,
			"_": lambda s: s,
			"flt": lambda v: float(v or 0),
		}
		_load_functions("api.py", ("_proforma_pdf",), ns)

		payload = {
			"property": {"legal_name": "SEB HOTEL MUYENGA LTD", "currency": "UGX", "address": "Kampala"},
			"guest": {"name": "David Okello"},
			"folio": {"name": "FOLIO-1", "payments_total": 0, "charges": []},
			"stay": {"reservation": "RES-1", "room_number": "102", "room_type_name": "Junior Suite",
			         "check_in": "2026-12-10", "check_out": "2026-12-12"},
			"lines": [
				{"posting_date": "2026-12-10", "stay_date": "2026-12-10", "description": "Night 1", "total": 415647},
				{"posting_date": "2026-12-10", "stay_date": "2026-12-11", "description": "Night 2", "total": 415647},
			],
			"projected_lines": [],
			"payments": [],
			"estimate": {"grand_total": 831294, "balance": 831294},
		}
		doc = SimpleNamespace(name="PF-1", generated_on="2026-12-10 10:00:00",
		                      grand_total=831294, balance=831294, payload=json.dumps(payload))
		with patch.dict(sys.modules, {
			"frappe": frappe_pkg,
			"frappe.utils": utils_mod,
			"frappe.utils.pdf": pdf_mod,
			"kamra": kamra_pkg,
			"kamra.custom_reports": custom_reports,
			"kamra.ledger": ledger_mod,
			"kamra.pricing": pricing_mod,
		}):
			ns["_proforma_pdf"](doc)

		self.assertEqual(len(captured_html), 1)
		self.assertIn("<td>2026-12-10</td><td>Night 1</td>", captured_html[0])
		self.assertIn("<td>2026-12-11</td><td>Night 2</td>", captured_html[0])


try:
	import frappe as _real_frappe
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	from kamra import api as _kamra_api
	from kamra import folio as _kamra_folio
	from kamra import ledger as _kamra_ledger
	from kamra import routing as _kamra_routing
	from kamra import settings as _kamra_settings
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		make_property,
		make_reservation,
		make_room,
		make_room_type,
	)

	PROP_KUX2 = "UT KUX2 Ops Tape Billing"
	CORP_KUX2 = "UT Leo Africa Institute"

	class TestKux2OpsTapeBillingBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-UX-2."""

		properties = (PROP_KUX2,)

		def setUp(self):
			super().setUp()
			self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
			make_property(
				PROP_KUX2,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=1,
				require_cashier_pin=0,
				default_company_billing="Room and F&B",
			)
			_kamra_settings.clear_cache(PROP_KUX2)
			self.rt_js = make_room_type(PROP_KUX2, code="JS", room_type_name="Junior Suite", base_price=415647)
			self.rt_dlx = make_room_type(PROP_KUX2, code="DLX", room_type_name="Deluxe", base_price=500000)
			self.r102 = make_room(PROP_KUX2, self.rt_js, "102")
			self.r103 = make_room(PROP_KUX2, self.rt_js, "103")
			self.r109 = make_room(PROP_KUX2, self.rt_js, "109")
			self.r111 = make_room(PROP_KUX2, self.rt_js, "111")
			self.r112 = make_room(PROP_KUX2, self.rt_js, "112")
			self.r108 = make_room(PROP_KUX2, self.rt_dlx, "108")
			for room_name, hk in (
				(self.r102, "Clean"),
				(self.r103, "Dirty"),
				(self.r109, "Out of Order"),
				(self.r111, "Out of Service"),
				(self.r112, "Clean"),
				(self.r108, "Clean"),
			):
				_real_frappe.db.set_value("Room", room_name, "housekeeping_status", hk)

		def tearDown(self):
			_kamra_settings.clear_cache(PROP_KUX2)
			super().tearDown()

		def _make_corp(self, name: str = CORP_KUX2, credit: int = 1, rules=()) -> str:
			if _real_frappe.db.exists("Corporate Account", name):
				doc = _real_frappe.get_doc("Corporate Account", name)
			else:
				doc = _real_frappe.get_doc({"doctype": "Corporate Account", "company_name": name})
			doc.credit_allowed = credit
			doc.set("billing_rules", [{"charge_type": c, "pay_by": p} for c, p in rules])
			if doc.is_new():
				doc.insert(ignore_permissions=True)
			else:
				doc.save(ignore_permissions=True)
			return doc.name

		def test_bench_p2_03_movable_rooms_real_statuses(self):
			res = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Checked In", room=self.r102,
			)
			_real_frappe.db.set_value("Room", self.r102, "occupancy_status", "Occupied")
			out = _kamra_api.movable_rooms(res.name)
			by_num = {r["room_number"]: r for r in out}
			self.assertTrue(by_num["112"]["free"])
			self.assertIsNone(by_num["112"]["unavailable_reason"])
			self.assertFalse(by_num["103"]["free"])
			self.assertEqual(by_num["103"]["unavailable_reason"], "Dirty")
			self.assertFalse(by_num["109"]["free"])
			self.assertEqual(by_num["109"]["unavailable_reason"], "Out of Order")
			self.assertFalse(by_num["111"]["free"])
			self.assertEqual(by_num["111"]["unavailable_reason"], "Out of Service")

		def test_bench_p2_10_corporate_booking_auto_links_payee_company_on_window_and_routing(self):
			corp = self._make_corp(CORP_KUX2, credit=1)
			res = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Checked In", room=self.r102,
				booking_type="Corporate", company=corp,
			)
			w1 = _kamra_folio.open_folio(res)
			w1_vals = _real_frappe.db.get_value(
				"Folio", w1, ["window_no", "payee_type", "payee_company"], as_dict=True,
			)
			# Window 1 stays Guest per Folio.validate_payee invariant
			self.assertEqual((w1_vals.window_no, w1_vals.payee_type, w1_vals.payee_company), (1, "Guest", None))

			# Saving a Window W2 routing instruction on a corporate stay ensures W2 links payee_company
			_kamra_routing.save_routing_instruction({
				"reservation": res.name,
				"target_type": "Window",
				"target_window": 2,
				"codes": [{"charge_type": "Room"}],
			})
			w2_name = _kamra_folio.window_folio(reservation=res.name, window_no=2, existing_only=True)
			self.assertTrue(w2_name, "Routing to W2 on a corporate stay must materialize W2")
			w2_vals = _real_frappe.db.get_value(
				"Folio", w2_name,
				["window_no", "folio_type", "payee_type", "payee_company", "payment_method"],
				as_dict=True,
			)
			self.assertEqual(w2_vals.window_no, 2)
			self.assertEqual(w2_vals.folio_type, "Company")
			self.assertEqual(w2_vals.payee_type, "Company")
			self.assertEqual(w2_vals.payee_company, corp)
			self.assertEqual(w2_vals.payment_method, "Company Credit")

		def test_bench_p1_2_nothing_policy_blocks_silent_company_auto_link_on_laundry_routing(self):
			_real_frappe.db.set_value(
				"Property", PROP_KUX2, "default_company_billing",
				"Nothing (guest pays unless rules say so)",
			)
			_kamra_settings.clear_cache(PROP_KUX2)
			corp = self._make_corp(CORP_KUX2, credit=1, rules=())
			res = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Checked In", room=self.r102,
				booking_type="Corporate", company=corp,
			)
			_kamra_folio.open_folio(res)

			# Routing Laundry to W2 under "Nothing (guest pays...)" must NOT silently bill Company Credit
			_kamra_routing.save_routing_instruction({
				"reservation": res.name,
				"target_type": "Window",
				"target_window": 2,
				"codes": [{"charge_type": "Laundry"}],
			})
			posted = _kamra_api.post_stay_charge(res.name, "Laundry", "Express shirt press", 50000)
			w2_vals = _real_frappe.db.get_value(
				"Folio", posted["folio"],
				["window_no", "folio_type", "payee_type", "payee_company", "payment_method"],
				as_dict=True,
			)
			self.assertEqual(w2_vals.window_no, 2)
			self.assertEqual(w2_vals.payee_type, "Guest")
			self.assertIsNone(w2_vals.payee_company)
			self.assertNotEqual(w2_vals.payment_method, "Company Credit")

			# Explicit caller choice (e.g. + Window UI) still creates a Company window under Nothing policy
			w3 = _kamra_folio.open_window(
				reservation=res.name, window_no=3,
				payee_type="Company", payee_company=corp,
			)
			w3_vals = _real_frappe.db.get_value(
				"Folio", w3, ["payee_type", "payee_company", "payment_method"], as_dict=True,
			)
			self.assertEqual(w3_vals.payee_type, "Company")
			self.assertEqual(w3_vals.payee_company, corp)
			self.assertEqual(w3_vals.payment_method, "Company Credit")

			# Company Billing Rule with pay_by="Company" overrides Nothing default -> auto-links W2
			corp_rule = self._make_corp("UT KUX2 Rule Corp", credit=1, rules=(("Room", "Company"),))
			res_rule = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Checked In", room=self.r112,
				booking_type="Corporate", company=corp_rule,
			)
			_kamra_folio.open_folio(res_rule)
			_kamra_routing.save_routing_instruction({
				"reservation": res_rule.name,
				"target_type": "Window",
				"target_window": 2,
				"codes": [{"charge_type": "Room"}],
			})
			w2_rule = _kamra_folio.window_folio(reservation=res_rule.name, window_no=2, existing_only=True)
			self.assertTrue(w2_rule)
			w2_rule_vals = _real_frappe.db.get_value(
				"Folio", w2_rule, ["payee_type", "payee_company", "payment_method"], as_dict=True,
			)
			self.assertEqual(w2_rule_vals.payee_type, "Company")
			self.assertEqual(w2_rule_vals.payee_company, corp_rule)
			self.assertEqual(w2_rule_vals.payment_method, "Company Credit")

		def test_bench_p3_8_window_one_stays_guest_even_when_company_folio_type_passed(self):
			corp = self._make_corp(CORP_KUX2, credit=1, rules=())
			res = make_reservation(
				PROP_KUX2, self.rt_js, d(3), d(5), status="Confirmed",
				booking_type="Corporate", company=corp,
			)
			w1 = _kamra_folio.open_window(reservation=res.name, window_no=1, folio_type="Company")
			w1_vals = _real_frappe.db.get_value(
				"Folio", w1, ["window_no", "payee_type", "payee_company", "payment_method"], as_dict=True,
			)
			self.assertEqual(w1_vals.window_no, 1)
			self.assertEqual(w1_vals.payee_type, "Guest")
			self.assertIsNone(w1_vals.payee_company)
			self.assertNotEqual(w1_vals.payment_method, "Company Credit")

		def test_bench_p2_3_save_routing_instruction_never_opens_folio_on_closed_stays(self):
			corp = self._make_corp(CORP_KUX2, credit=1, rules=())
			for closed_status, offset in (("Checked Out", 4), ("Cancelled", 7)):
				with self.subTest(status=closed_status):
					res = make_reservation(
						PROP_KUX2, self.rt_js, d(offset), d(offset + 2), status="Confirmed",
						booking_type="Corporate", company=corp,
					)
					_real_frappe.db.set_value("Reservation", res.name, "status", closed_status)
					created = _kamra_routing.save_routing_instruction({
						"reservation": res.name,
						"target_type": "Window",
						"target_window": 2,
						"codes": [{"charge_type": "Room"}],
					})
					self.assertIsNone(
						_kamra_folio.window_folio(reservation=res.name, window_no=2, existing_only=True),
						f"Saving routing on {closed_status} stay must never open W2",
					)
					_kamra_routing.save_routing_instruction({
						"name": created["name"],
						"reservation": res.name,
						"target_type": "Window",
						"target_window": 2,
						"codes": [{"charge_type": "Room"}],
						"limit_type": "Percent",
						"limit_value": 50,
					})
					self.assertEqual(
						_real_frappe.db.count("Folio", {"reservation": res.name, "status": "Open"}),
						0,
						f"Editing routing on {closed_status} stay must never create an Open folio",
					)

		def test_bench_p2_4_latest_folio_proforma_exposes_stay_date_for_advance_billed_nights(self):
			res = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Checked In", room=self.r102,
			)
			w1 = _kamra_folio.open_folio(res)
			doc = _real_frappe.get_doc("Folio", w1)
			doc.append("charges", {
				"posting_date": TODAY, "stay_date": TODAY, "charge_type": "Room",
				"reservation": res.name, "description": "Advance night 1",
				"qty": 1, "rate": 415647, "amount": 415647, "gst_rate": 0, "auto_posted": 1,
			})
			doc.append("charges", {
				"posting_date": TODAY, "stay_date": d(1), "charge_type": "Room",
				"reservation": res.name, "description": "Advance night 2",
				"qty": 1, "rate": 415647, "amount": 415647, "gst_rate": 0, "auto_posted": 1,
			})
			_kamra_folio._recalculate(doc)
			doc.save(ignore_permissions=True)
			_kamra_ledger.generate_proforma(w1)

			latest = _kamra_api.latest_folio_proforma(w1)
			self.assertIsNotNone(latest)
			by_desc = {line["description"]: line for line in latest["invoice"]["lines"]}
			self.assertEqual(by_desc["Advance night 1"].get("stay_date"), str(TODAY))
			self.assertEqual(by_desc["Advance night 2"].get("stay_date"), str(d(1)))

		def test_bench_p3_03_reservation_detail_rate_plan_name_strips_property_prefix(self):
			plan_doc = _real_frappe.get_doc({
				"doctype": "Rate Plan",
				"property": PROP_KUX2,
				"code": "KUX2CP",
				"rate_plan_name": "Continental Plan",
				"disabled": 0,
			}).insert(ignore_permissions=True)
			res = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Confirmed",
				rate_plan=plan_doc.name,
			)
			detail = _kamra_api.reservation_detail(res.name)
			self.assertEqual(detail["rate_plan_name"], "Continental Plan")
			# Even when rate_plan_name is cleared on the master, never leak the property prefix
			_real_frappe.db.set_value("Rate Plan", plan_doc.name, "rate_plan_name", "")
			detail_fallback = _kamra_api.reservation_detail(res.name)
			self.assertNotIn(f"{PROP_KUX2}-", detail_fallback["rate_plan_name"] or "")

		def test_bench_p3_06_p3_07_split_receipt_details_and_fiscal_fdn(self):
			from kamra import cashier
			cashier.open_session(PROP_KUX2, 0)
			res = make_reservation(
				PROP_KUX2, self.rt_js, TODAY, d(2), status="Checked In", room=self.r102,
			)
			folio = _kamra_folio.open_folio(res)
			_kamra_api.add_folio_charge(folio, "Misc", "Stay deposit test", 876294, gst_rate=0)
			out = _kamra_api.add_folio_payments([
				{"folio": folio, "mode": "Cash", "amount": 438147},
				{"folio": folio, "mode": "Card", "amount": 438147, "reference": "CARD-1"},
			])
			# Additive receipt_details preserves existing rows shape
			self.assertIn("receipt_details", out)
			p1, p2 = out["rows"][0]["payment"], out["rows"][1]["payment"]
			self.assertEqual(out["receipt_details"][p1], {"mode": "Cash", "amount": 438147.0})
			self.assertEqual(out["receipt_details"][p2], {"mode": "Card", "amount": 438147.0})

			# checkout_context exposes matching receipt_details and verified fiscal_fdn
			_real_frappe.db.set_value("Folio", folio, "status", "Closed")
			fiscal = {
				"state": "fiscalised",
				"sales_invoice": "ACC-SINV-2026-00046",
				"fdn": "322000123456",
				"verification_code": "V-CODE-1",
				"sandbox": False,
				"charges_tax": True,
				"efris_enrolled": True,
			}
			with patch("kamra.fiscal.fiscal_status", return_value=fiscal), patch.object(
				_kamra_api,
				"_resolve_accounting_invoice",
				return_value=(_real_frappe._dict(name="ACC-SINV-2026-00046"), None, "submitted"),
			):
				ctx = _kamra_api.checkout_context(res.name)
			row = next(f for f in ctx["folios"] if f["folio"] == folio)
			self.assertEqual(row["receipt_details"][p1], {"mode": "Cash", "amount": 438147.0})
			self.assertEqual(row["receipt_details"][p2], {"mode": "Card", "amount": 438147.0})
			self.assertEqual(row["fiscal_fdn"], "322000123456")
