"""RED->GREEN tests for Kamra PR K-TENDER (P1-04 walk-in payment reference pre-check KMR-PAY-002).

Covers §10 and §1.3 of the Custom Rates & Multi-Currency blueprint:
- `kamra.localization.tender_requires_reference(property, mode)` matches the shared
  Card / Instant / Bank Transfer tender-type predicate (identical to frontend
  `tenderNeedsReference`).
- `kamra.api.walk_in` pre-checks the payment reference requirement BEFORE inserting
  any Reservation document:
  - Card, Instant (Mobile Money / UPI / custom Instant), or Bank Transfer walk-in
    with `payment_amount > 0` and blank/missing/whitespace `payment_reference`
    refuses with ADR-0058 code `KMR-PAY-002`, names the tender mode, and inserts
    ZERO Reservation rows.
  - Cash / Foreign Cash walk-in without reference succeeds.
  - Zero-amount walk-in (no payment collected at check-in) does not require a reference.
  - Card / Bank Transfer walk-in WITH a non-blank `payment_reference` succeeds,
    strips surrounding whitespace, stores `reference` & `posting_date` on `Folio Payment`
    and `Cashier Transaction`, and feeds ERP Payment Entry `reference_no` and
    `reference_date` (posting date) cleanly.

Runs both siteless (`python3 -m unittest kamra.tests.test_walk_in_reference_precheck`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import ast
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


def _load_functions(filename: str, names: tuple[str, ...], ns: dict) -> None:
	tree = ast.parse((KAMRA / filename).read_text(encoding="utf-8"))
	by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
	nodes = []
	for name in names:
		node = by_name[name]
		node.decorator_list = []
		nodes.append(node)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(KAMRA / filename), "exec"), ns)


class _ValidationError(Exception):
	pass


class TestWalkInReferencePrecheckSiteless(unittest.TestCase):
	"""Siteless stdlib tests for `tender_requires_reference` and `walk_in` KMR-PAY-002 pre-check."""

	def setUp(self):
		self.prop = "Tankhill Inn"
		self.business_date = "2026-12-10"
		self.tender_types = {
			"Cash": "Cash",
			"Foreign Cash": "Foreign Cash",
			"Card": "Card",
			"Bank Transfer": "Bank Transfer",
			"Mobile Money": "Instant",
			"UPI": "Instant",
			"Payment Link": "Payment Link",
			"PDQ Visa": "Card",
			"Airtel Money": "Instant",
			"Stanbic Wire": "Bank Transfer",
		}
		self.create_booking_calls: list[dict] = []
		self.add_payment_calls: list[dict] = []
		self.record_advance_calls: list[dict] = []
		self.check_in_calls: list[tuple] = []

		def throw(msg, exc=_ValidationError, title=None):
			raise exc(msg)

		def get_value(doctype, name, field=None, as_dict=False):
			if doctype == "Room":
				return SimpleNamespace(property=self.prop, room_type="DLX")
			if doctype == "Folio":
				return "FOL-WALKIN-1"
			return None

		self.frappe = SimpleNamespace(
			ValidationError=_ValidationError,
			PermissionError=PermissionError,
			throw=throw,
			_=lambda s: s,
			get_doc=lambda dt, name: SimpleNamespace(name=name, property=self.prop),
			db=SimpleNamespace(
				get_value=get_value,
				set_value=lambda *a, **k: None,
				exists=lambda *a, **k: False,
			),
		)

		self.masters_mod = ModuleType("kamra.masters")
		self.masters_mod.payment_tender_type = lambda mode, property=None: self.tender_types.get(mode)

		loc_source = (KAMRA / "localization" / "__init__.py").read_text(encoding="utf-8")
		loc_tree = ast.parse(loc_source)
		loc_funcs = {n.name: n for n in loc_tree.body if isinstance(n, ast.FunctionDef)}
		self.loc_ns = {"frappe": self.frappe}
		# Load constants and tender_requires_reference if defined
		const_nodes = [
			n for n in loc_tree.body
			if isinstance(n, ast.Assign)
			and any(isinstance(t, ast.Name) and t.id == "REFERENCE_REQUIRED_TENDER_TYPES" for t in n.targets)
		]
		if const_nodes:
			exec(compile(ast.Module(body=const_nodes, type_ignores=[]), "localization", "exec"), self.loc_ns)
		if "tender_requires_reference" in loc_funcs:
			exec(
				compile(ast.Module(body=[loc_funcs["tender_requires_reference"]], type_ignores=[]), "localization", "exec"),
				self.loc_ns,
			)

		self.localization_mod = ModuleType("kamra.localization")
		self.localization_mod.assert_payment_mode = lambda *a, **k: None
		self.localization_mod.validate_id_type = lambda *a, **k: None
		if "REFERENCE_REQUIRED_TENDER_TYPES" in self.loc_ns:
			self.localization_mod.REFERENCE_REQUIRED_TENDER_TYPES = self.loc_ns["REFERENCE_REQUIRED_TENDER_TYPES"]
		if "tender_requires_reference" in self.loc_ns:
			self.localization_mod.tender_requires_reference = self.loc_ns["tender_requires_reference"]

		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None

		bdate_mod = ModuleType("kamra.business_date")
		bdate_mod.effective_walk_in_check_in = lambda prop: self.business_date

		authz_mod = ModuleType("kamra.authz")
		authz_mod.require_cashier_pin = lambda prop, pin: None

		cashier_mod = ModuleType("kamra.cashier")
		cashier_mod.require_open_session = lambda prop: "SESS-1"

		checkin_mod = ModuleType("kamra.checkin")
		checkin_mod.assert_room_ready = lambda *a, **k: None
		checkin_mod.record_step = lambda *a, **k: None

		res_mod = ModuleType("kamra.kamra.doctype.reservation.reservation")
		res_mod.lock_property_for_inventory = lambda prop: None

		def fake_create_booking(**kwargs):
			self.create_booking_calls.append(kwargs)
			return {
				"reservation": f"RES-WALKIN-{len(self.create_booking_calls)}",
				"room": kwargs["room"],
				"guest": "GUEST-1",
				"amount_after_tax": 440837.0,
			}

		def fake_add_folio_payment(folio, mode, amount, **kwargs):
			self.add_payment_calls.append({"folio": folio, "mode": mode, "amount": amount, **kwargs})
			return {"payments": [{"amount": amount, "reference": kwargs.get("reference")}]}

		def fake_record_advance(reservation, amount, **kwargs):
			self.record_advance_calls.append({"reservation": reservation, "amount": amount, **kwargs})
			return {"folio": "FOL-WALKIN-1", "paid": amount}

		def fake_check_in(*args, **kwargs):
			self.check_in_calls.append((args, kwargs))

		self.api_ns = {
			"frappe": self.frappe,
			"_": lambda s: s,
			"cint": lambda v: int(v or 0),
			"_create_booking": fake_create_booking,
			"add_folio_payment": fake_add_folio_payment,
			"record_advance": fake_record_advance,
			"_check_in": fake_check_in,
		}
		_load_functions("api.py", ("walk_in",), self.api_ns)

		self.enterContext(
			patch.dict(
				sys.modules,
				{
					"frappe": self.frappe,
					"kamra.masters": self.masters_mod,
					"kamra.localization": self.localization_mod,
					"kamra.crs": crs_mod,
					"kamra.business_date": bdate_mod,
					"kamra.authz": authz_mod,
					"kamra.cashier": cashier_mod,
					"kamra.checkin": checkin_mod,
					"kamra.kamra.doctype.reservation.reservation": res_mod,
				},
			)
		)

	def test_tender_requires_reference_predicate_covers_card_instant_bank_transfer(self):
		fn = getattr(self.localization_mod, "tender_requires_reference", None)
		self.assertIsNotNone(fn, "kamra.localization.tender_requires_reference must be defined")
		for mode in ("Card", "Bank Transfer", "Mobile Money", "UPI", "PDQ Visa", "Airtel Money", "Stanbic Wire"):
			with self.subTest(required_mode=mode):
				self.assertTrue(fn(self.prop, mode))
		for mode in ("Cash", "Foreign Cash", "Payment Link", "Unknown Mode", "", None):
			with self.subTest(optional_mode=mode):
				self.assertFalse(fn(self.prop, mode))

	def test_walk_in_card_instant_bank_without_reference_refuses_kmr_pay_002_before_booking(self):
		for mode in ("Card", "Mobile Money", "Bank Transfer", "PDQ Visa"):
			for bad_ref in (None, "", "   "):
				for defer in (0, 1):
					with self.subTest(mode=mode, ref=bad_ref, defer=defer):
						self.create_booking_calls.clear()
						with self.assertRaises(_ValidationError) as ctx:
							self.api_ns["walk_in"](
								self.prop,
								"DLX",
								"ROOM-101",
								"2026-12-11",
								"Walk-In Guest",
								payment_mode=mode,
								payment_amount=100000,
								payment_reference=bad_ref,
								defer_check_in=defer,
							)
						msg = str(ctx.exception)
						self.assertIn("KMR-PAY-002", msg)
						self.assertIn(mode, msg)
						self.assertIn("Nothing was booked", msg)
						self.assertEqual(
							self.create_booking_calls,
							[],
							f"_create_booking must NOT be called when {mode} lacks payment_reference",
						)

	def test_walk_in_cash_without_reference_succeeds(self):
		out = self.api_ns["walk_in"](
			self.prop,
			"DLX",
			"ROOM-101",
			"2026-12-11",
			"Cash Walk-In",
			payment_mode="Cash",
			payment_amount=100000,
			payment_reference=None,
		)
		self.assertEqual(out["paid"], 100000)
		self.assertEqual(len(self.create_booking_calls), 1)
		self.assertEqual(len(self.add_payment_calls), 1)
		self.assertIsNone(self.add_payment_calls[0]["reference"])

	def test_walk_in_zero_amount_with_card_mode_does_not_require_reference(self):
		out = self.api_ns["walk_in"](
			self.prop,
			"DLX",
			"ROOM-101",
			"2026-12-11",
			"Zero Payment Walk-In",
			payment_mode="Card",
			payment_amount=0,
			payment_reference=None,
		)
		self.assertEqual(out["paid"], 0)
		self.assertEqual(len(self.create_booking_calls), 1)
		self.assertEqual(self.add_payment_calls, [])

	def test_walk_in_card_with_reference_strips_and_forwards_reference(self):
		out = self.api_ns["walk_in"](
			self.prop,
			"DLX",
			"ROOM-101",
			"2026-12-11",
			"Card Walk-In",
			payment_mode="Card",
			payment_amount=100000,
			payment_reference="  SLIP-7788  ",
		)
		self.assertEqual(out["paid"], 100000)
		self.assertEqual(len(self.add_payment_calls), 1)
		self.assertEqual(self.add_payment_calls[0]["reference"], "SLIP-7788")

		out_defer = self.api_ns["walk_in"](
			self.prop,
			"DLX",
			"ROOM-101",
			"2026-12-11",
			"Wire Deferred Walk-In",
			payment_mode="Bank Transfer",
			payment_amount=100000,
			payment_reference="  WIRE-9901  ",
			defer_check_in=1,
		)
		self.assertEqual(out_defer["paid"], 100000)
		self.assertEqual(len(self.record_advance_calls), 1)
		self.assertEqual(self.record_advance_calls[0]["reference"], "WIRE-9901")


try:
	import frappe as _real_frappe

	from kamra import api as _kamra_api
	from kamra import cashier as _kamra_cashier
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		make_property,
		make_room,
		make_room_type,
	)
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	PROP_WALKIN_REF = "UT Walk-In Reference Precheck"

	class TestWalkInReferencePrecheckBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-TENDER P1-04 (KMR-PAY-002)."""

		properties = (PROP_WALKIN_REF,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			self.enterContext(
				patch("kamra.no_show.property_now", return_value=datetime.fromisoformat(TODAY + "T10:00"))
			)
			make_property(
				PROP_WALKIN_REF,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=1,
				require_cashier_pin=0,
			)
			self.rt = make_room_type(PROP_WALKIN_REF, code="DLX", base_price=440837)
			self.room1 = make_room(PROP_WALKIN_REF, self.rt, "401")
			self.room2 = make_room(PROP_WALKIN_REF, self.rt, "402")
			self.room3 = make_room(PROP_WALKIN_REF, self.rt, "403")
			_kamra_cashier.open_session(PROP_WALKIN_REF, 0)

		def test_card_instant_bank_walk_in_without_reference_refuses_kmr_pay_002_with_zero_reservations(self):
			for mode in ("Card", "Mobile Money", "Bank Transfer"):
				for bad_ref in (None, "", "   "):
					for defer in (0, 1):
						with self.subTest(mode=mode, ref=bad_ref, defer=defer):
							before_res = _real_frappe.db.count("Reservation", {"property": PROP_WALKIN_REF})
							before_folio = _real_frappe.db.count("Folio", {"property": PROP_WALKIN_REF})
							with self.assertRaises(_real_frappe.ValidationError) as ctx:
								_kamra_api.walk_in(
									PROP_WALKIN_REF,
									self.rt,
									self.room1,
									d(1),
									"No Ref Guest",
									payment_mode=mode,
									payment_amount=100000,
									payment_reference=bad_ref,
									defer_check_in=defer,
								)
							msg = str(ctx.exception)
							self.assertIn("KMR-PAY-002", msg)
							self.assertIn(mode, msg)
							self.assertIn("Nothing was booked", msg)
							self.assertEqual(
								_real_frappe.db.count("Reservation", {"property": PROP_WALKIN_REF}),
								before_res,
								f"Reservation row leaked when {mode} walk-in lacked reference",
							)
							self.assertEqual(
								_real_frappe.db.count("Folio", {"property": PROP_WALKIN_REF}),
								before_folio,
							)

		def test_custom_card_payment_method_without_reference_refuses_kmr_pay_002(self):
			_real_frappe.get_doc({
				"doctype": "Payment Method",
				"code": "UT PDQ Visa",
				"description": "UT PDQ Visa",
				"property": PROP_WALKIN_REF,
				"tender_type": "Card",
				"disabled": 0,
			}).insert(ignore_permissions=True)
			with self.assertRaises(_real_frappe.ValidationError) as ctx:
				_kamra_api.walk_in(
					PROP_WALKIN_REF,
					self.rt,
					self.room1,
					d(1),
					"Custom Card Guest",
					payment_mode="UT PDQ Visa",
					payment_amount=100000,
					payment_reference=None,
				)
			self.assertIn("KMR-PAY-002", str(ctx.exception))
			self.assertIn("UT PDQ Visa", str(ctx.exception))
			self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_WALKIN_REF}), 0)

		def test_cash_walk_in_without_reference_succeeds(self):
			out = _kamra_api.walk_in(
				PROP_WALKIN_REF,
				self.rt,
				self.room1,
				d(1),
				"Cash Guest",
				payment_mode="Cash",
				payment_amount=100000,
				payment_reference=None,
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", out["reservation"]))
			self.assertEqual(out["paid"], 100000)
			folio = _real_frappe.get_doc("Folio", out["folio"])
			self.assertEqual(len(folio.payments), 1)
			self.assertEqual(folio.payments[0].mode, "Cash")
			self.assertFalse(folio.payments[0].reference)

		def test_card_and_bank_walk_in_with_reference_populates_payment_reference_and_posting_date(self):
			# Checked-in walk-in with Card reference (including whitespace trimming)
			card_out = _kamra_api.walk_in(
				PROP_WALKIN_REF,
				self.rt,
				self.room2,
				d(1),
				"Card Ref Guest",
				payment_mode="Card",
				payment_amount=150000,
				payment_reference="  AUTH-2026-99  ",
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", card_out["reservation"]))
			self.assertEqual(card_out["paid"], 150000)
			card_folio = _real_frappe.get_doc("Folio", card_out["folio"])
			self.assertEqual(len(card_folio.payments), 1)
			row = card_folio.payments[0]
			self.assertEqual(row.mode, "Card")
			self.assertEqual(row.reference, "AUTH-2026-99")
			self.assertEqual(str(row.posting_date), TODAY)
			# Matches Kamra ERP Folio Receipt Post bridge expression:
			# reference_no = row.get("idempotency_key") or row.get("reference")
			# reference_date = business_date (posting_date)
			pe_reference_no = row.get("idempotency_key") or row.get("reference")
			pe_reference_date = str(row.posting_date)
			self.assertEqual(pe_reference_no, "AUTH-2026-99")
			self.assertEqual(pe_reference_date, TODAY)

			txn = _real_frappe.db.get_value(
				"Cashier Transaction",
				{"folio": card_folio.name, "mode": "Card"},
				["reference", "amount"],
				as_dict=True,
			)
			self.assertIsNotNone(txn)
			self.assertEqual(txn.reference, "AUTH-2026-99")
			self.assertEqual(float(txn.amount), 150000.0)

			# Deferred check-in walk-in with Bank Transfer reference
			wire_out = _kamra_api.walk_in(
				PROP_WALKIN_REF,
				self.rt,
				self.room3,
				d(1),
				"Wire Ref Guest",
				payment_mode="Bank Transfer",
				payment_amount=200000,
				payment_reference="  WIRE-8821  ",
				defer_check_in=1,
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", wire_out["reservation"]))
			wire_folio = _real_frappe.get_doc("Folio", wire_out["folio"])
			self.assertEqual(wire_folio.payments[0].reference, "WIRE-8821")
			self.assertEqual(str(wire_folio.payments[0].posting_date), TODAY)
