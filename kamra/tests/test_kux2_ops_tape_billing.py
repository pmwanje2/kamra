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


def _load_functions(rel_path: str, names: tuple[str, ...], ns: dict) -> None:
	src = KAMRA / rel_path
	tree = ast.parse(src.read_text(encoding="utf-8"))
	by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
	nodes = []
	for name in names:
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

	def test_p2_10_open_window_auto_links_corporate_payee_company(self):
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
		)
		frappe_stub = SimpleNamespace(
			_=lambda s: s,
			throw=lambda msg: (_ for _ in ()).throw(RuntimeError(msg)),
			db=SimpleNamespace(
				get_value=lambda dt, name, fields=None, as_dict=False, for_update=False, **kw: (
					res_row if dt == "Reservation" else None
				),
			),
			get_doc=lambda d: FakeDoc(d),
		)
		ns = {
			"frappe": frappe_stub,
			"DIRECT_BILL": "Company Credit",
			"now_datetime": lambda: "2026-12-10 10:00:00",
			"_window_key": lambda reservation=None, group_booking=None: {"reservation": reservation},
			"next_window": lambda key, prop, start=2, for_update=False: start,
			"_company_credit": lambda company: company == "Leo Africa Institute",
			"existing_company_folio": lambda res, for_update=False: None,
			"_recalculate": lambda doc: None,
		}
		_load_functions("folio.py", ("open_window",), ns)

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
	from kamra import routing as _kamra_routing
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
			)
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

		def _make_corp(self, name: str = CORP_KUX2, credit: int = 1) -> str:
			if _real_frappe.db.exists("Corporate Account", name):
				doc = _real_frappe.get_doc("Corporate Account", name)
			else:
				doc = _real_frappe.get_doc({"doctype": "Corporate Account", "company_name": name})
			doc.credit_allowed = credit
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
