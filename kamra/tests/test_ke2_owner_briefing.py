"""K-E2 integration tests: owner_briefing aligned with canonical kpi.period, room_supply and collection_basis."""

from __future__ import annotations

from inspect import unwrap
from unittest.mock import patch

import frappe

from kamra import api, dashboards, kpi, ledger, reports
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	AuditTestCase,
	ensure_user,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

DESK = "ut-ke2-desk@kamra.local"
FIN = "ut-ke2-fin@kamra.local"
REV = "ut-ke2-rev@kamra.local"
GM = "ut-ke2-gm@kamra.local"
SCOPED_GM = "ut-ke2-scoped-gm@kamra.local"

D_NOV = "2026-11-25"
D_DEC1 = "2026-12-01"
D_DEC2 = "2026-12-02"
D_DEC7 = "2026-12-07"
D_DEC8 = "2026-12-08"
D_DEC9 = "2026-12-09"
D_DEC10 = "2026-12-10"
D_DEC12 = "2026-12-12"


class TestKE2OwnerBriefingCanonicalKPI(AuditTestCase):
	properties = (PROP_A, PROP_B)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from kamra.tests.bridge_fields import ensure_bridge_field

		ensure_bridge_field("Folio Charge", "source_ref")

	def setUp(self):
		super().setUp()
		ensure_user(DESK, ["Front Desk"])
		ensure_user(FIN, ["Finance"])
		ensure_user(REV, ["Revenue Manager"])
		ensure_user(GM, ["Hotel Admin"])
		ensure_user(SCOPED_GM, ["Hotel Admin"])

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore
		super().tearDown()

	def _stock_property(self, prop, *, currency, country, business_date, room_count, ooo_count=0, oos_count=0):
		make_property(prop, business_date=business_date, currency=currency, country=country)
		rt = make_room_type(prop, "STD", base_price=1000)
		rooms = []
		for i in range(room_count):
			rm = make_room(prop, rt, f"{101 + i}")
			frappe.db.set_value(
				"Room",
				rm,
				{"inventory_from_date": "2026-01-01", "housekeeping_status": "Clean"},
			)
			rooms.append(rm)
		for rm in rooms[room_count - ooo_count :]:
			frappe.get_doc(
				{
					"doctype": "Room Block",
					"property": prop,
					"room": rm,
					"reason": "Maintenance",
					"from_date": D_DEC1,
					"to_date": D_DEC10,
					"block_status": "Active",
				}
			).insert(ignore_permissions=True)
			frappe.db.set_value("Room", rm, "housekeeping_status", "Out of Order")
		if oos_count:
			start = room_count - ooo_count - oos_count
			for rm in rooms[start : start + oos_count]:
				frappe.db.set_value("Room", rm, "housekeeping_status", "Out of Service")
		res = make_reservation(prop, rt, "2026-11-20", "2026-12-20", status="Checked In", room=rooms[0])
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		return rt, rooms, doc

	def _charge(self, doc, billed, stay, amount, kind="Room", tax=0, **fields):
		row = doc.append(
			"charges",
			{
				"posting_date": billed,
				"stay_date": stay,
				"amount": amount,
				"charge_type": kind,
				"total": amount + tax,
				"gst_amount": tax,
				"transaction_code": fields.pop("transaction_code", ledger.code_for_charge_type(kind)),
				**fields,
			},
		)
		row.db_insert()
		ledger.record_charge_ledger(doc, row, business_date=billed)
		return row.name

	def _payment(self, doc, posting_date, mode, amount, *, kind="Payment", reference=""):
		row = doc.append(
			"payments",
			{
				"posting_date": posting_date,
				"mode": mode,
				"payment_kind": kind,
				"amount": amount,
				"reference": reference,
			},
		)
		row.db_insert()
		return row.name

	def test_owner_briefing_matches_kpi_period_dashboard_owner_snapshot_and_flash(self):
		"""Invariant 1: owner_briefing matches kpi.period, manager_flash, property_dashboard and owner_snapshot."""
		_, _, doc = self._stock_property(
			PROP_A,
			currency="UGX",
			country="Uganda",
			business_date=D_DEC9,
			room_count=5,
			ooo_count=1,
			oos_count=1,
		)
		# YTD prior-month earned night
		self._charge(doc, D_NOV, D_NOV, 250000, share_room="n0")
		# MTD earlier earned night
		self._charge(doc, D_DEC2, D_DEC2, 300000, share_room="n1")
		# Night billed on Dec 7, earned on Dec 8 (released into Dec 8)
		self._charge(doc, D_DEC7, D_DEC8, 350000, share_room="n2")
		# Night billed and earned on Dec 8
		self._charge(doc, D_DEC8, D_DEC8, 500000, share_room="n3")
		# Advance-billed future night billed on Dec 8 for Dec 12 (deferred, NOT earned on Dec 8 or MTD)
		self._charge(doc, D_DEC8, D_DEC12, 400000, share_room="n4")
		# Allowance on Dec 8
		self._charge(doc, D_DEC8, D_DEC8, -50000, kind="Allowance")
		# Live front-desk receipt + cutover opening advance (must stay out of collections)
		self._payment(doc, D_DEC8, "Cash", 200000, reference="LIVE-KE2")
		self._payment(doc, D_DEC8, "Cash", 600000, kind="Advance", reference="opening-deposit:DEP-KE2")

		outlet_dec8 = {
			"outlets": [
				{
					"outlet": "Main Grill",
					"name": "Main Grill",
					"bills": 5,
					"covers": 5,
					"food": 100000,
					"beverage": 50000,
					"alcohol": 0,
					"other": 0,
					"unclassified": 0,
					"item_discount": 0,
					"order_discount": 0,
					"total": 150000,
					"tax": 27000,
					"gross_total": 177000,
					"direct_payments": 127000,
					"direct_bill": 50000,
					"to_rooms": 0,
				}
			],
			"payments_by_mode": [
				{
					"outlet": "Main Grill",
					"mode": "Cash",
					"amount": 127000,
					"txns": 4,
					"is_direct_bill": False,
					"is_room_charge": False,
				},
				{
					"outlet": "Main Grill",
					"mode": "Direct Bill",
					"amount": 50000,
					"txns": 1,
					"is_direct_bill": True,
					"is_room_charge": False,
				},
			],
		}

		def provider(method, **params):
			if method.endswith("outlet_revenue_summary"):
				if params["from_date"] <= D_DEC8 <= params["to_date"]:
					return outlet_dec8
				return {"outlets": [], "payments_by_mode": []}
			return None

		frappe.set_user(GM)  # nosemgrep: frappe-setuser -- Hotel Admin user
		with (
			patch("kamra.erp_books.erp_pos_url", return_value="/pos"),
			patch("kamra.erp_bridge.bridge_call", side_effect=provider),
			patch("kamra.api.cash_summary", side_effect=AssertionError("owner_briefing must not call cash_summary")),
		):
			canon_today = kpi.period(PROP_A, D_DEC9, D_DEC9, id="day")
			canon_yest = kpi.period(PROP_A, D_DEC8, D_DEC8, id="day")
			canon_mtd = kpi.period(PROP_A, D_DEC1, D_DEC9, id="mtd")
			canon_ytd = kpi.period(PROP_A, "2026-01-01", D_DEC9, id="ytd")

			brief = api.owner_briefing(PROP_A, D_DEC9)
			dash = dashboards.property_dashboard(PROP_A, D_DEC9)
			owner = dashboards.owner_snapshot(PROP_A, D_DEC9)
			flash = reports.manager_flash(PROP_A, D_DEC9)
			dash_yest = dashboards.property_dashboard(PROP_A, D_DEC8)
			owner_yest = dashboards.owner_snapshot(PROP_A, D_DEC8)
			flash_yest = reports.manager_flash(PROP_A, D_DEC8)

			# Canonical Period v1 exact equality across Today, Yesterday, MTD and YTD
			self.assertEqual(brief["periods"]["day"], canon_today)
			self.assertEqual(brief["periods"]["today"], canon_today)
			self.assertEqual(brief["periods"]["yesterday"], canon_yest)
			self.assertEqual(brief["periods"]["mtd"], canon_mtd)
			self.assertEqual(brief["periods"]["ytd"], canon_ytd)

			self.assertEqual(brief["periods"]["day"], dash["periods"]["day"])
			self.assertEqual(brief["periods"]["today"], owner["periods"]["today"])
			self.assertEqual(brief["periods"]["today"], flash["periods"]["today"])
			self.assertEqual(brief["periods"]["mtd"], dash["periods"]["mtd"])
			self.assertEqual(brief["periods"]["mtd"], owner["periods"]["mtd"])
			self.assertEqual(brief["periods"]["mtd"], flash["periods"]["mtd"])
			self.assertEqual(brief["periods"]["ytd"], dash["periods"]["ytd"])
			self.assertEqual(brief["periods"]["ytd"], owner["periods"]["ytd"])

			self.assertEqual(brief["periods"]["yesterday"], dash_yest["periods"]["day"])
			self.assertEqual(brief["periods"]["yesterday"], owner_yest["periods"]["day"])
			self.assertEqual(brief["periods"]["yesterday"], flash_yest["periods"]["today"])

			# Today headline fields: 5 physical, 1 OOO, 1 OOS kept -> 4 sellable; 1 in-house -> 25.0%
			self.assertEqual(brief["date"], D_DEC9)
			self.assertEqual(brief["currency"], "UGX")
			self.assertEqual(brief["rooms_total"], 5)
			self.assertEqual(brief["sellable"], 4)
			self.assertEqual(brief["available_rooms"], 4)
			self.assertEqual(brief["ooo_rooms"], 1)
			self.assertEqual(brief["os_rooms"], 1)
			self.assertEqual(brief["rooms_occupied"], 1)
			self.assertEqual(brief["occupancy_pct"], 25.0)
			self.assertEqual(brief["room_revenue_today"], canon_today["rooms"]["earned"])
			self.assertEqual(brief["revenue_today"], canon_today["total_revenue"])
			self.assertEqual(brief["collections_today"], canon_today["collections"]["total"])

			# Yesterday (Dec 8 closed): earned 850k (400k future night deferred), outlet 150k, allowance -50k -> 950k total;
			# collections 200k desk + 127k outlet = 327k (600k cutover advance and 50k direct bill excluded)
			y = brief["yesterday"]
			self.assertEqual(y["date"], D_DEC8)
			self.assertEqual(y["room_revenue"], 850000.0)
			self.assertEqual(y["billed_room_revenue"], 900000.0)
			self.assertEqual(y["deferral"], canon_yest["rooms"]["deferral"])
			self.assertEqual(y["rooms_sold"], 2)
			self.assertEqual(y["sellable"], 4)
			self.assertEqual(y["occupancy_pct"], 50.0)
			self.assertEqual(y["adr"], 425000.0)
			self.assertEqual(y["revpar"], 212500.0)
			self.assertEqual(y["total_revenue"], 950000.0)
			self.assertEqual(y["trevpar"], 237500.0)
			self.assertEqual(y["allowances_total"], -50000.0)
			self.assertEqual(y["collections"]["front_desk"], 200000.0)
			self.assertEqual(y["collections"]["outlets"], 127000.0)
			self.assertEqual(y["collections"]["total"], 327000.0)
			self.assertEqual(y["collections"]["opening_receipts"], 600000.0)

			# Default date uses Property.business_date
			default_brief = api.owner_briefing(PROP_A)
			self.assertEqual(default_brief["date"], D_DEC9)
			self.assertEqual(default_brief["periods"], brief["periods"])

	def test_currency_minor_unit_precision_usd_and_kwd(self):
		"""Exact 2dp (USD) and 3dp (KWD) precision preserved across properties without currency mixing."""
		_, _, doc_usd = self._stock_property(
			PROP_A, currency="USD", country="United States", business_date=D_DEC9, room_count=4, ooo_count=1
		)
		self._charge(doc_usd, D_DEC8, D_DEC8, 100.25, share_room="u1")
		self._charge(doc_usd, D_DEC8, D_DEC8, 100.50, share_room="u2")
		self._charge(doc_usd, D_DEC8, D_DEC8, -10.15, kind="Allowance")
		self._payment(doc_usd, D_DEC8, "Cash", 190.60, reference="USD-LIVE")

		_, _, doc_kwd = self._stock_property(
			PROP_B, currency="KWD", country="Kuwait", business_date=D_DEC9, room_count=4, ooo_count=1
		)
		self._charge(doc_kwd, D_DEC8, D_DEC8, 50.125, share_room="k1")
		self._charge(doc_kwd, D_DEC8, D_DEC8, 50.250, share_room="k2")
		self._charge(doc_kwd, D_DEC8, D_DEC8, -1.125, kind="Allowance")
		self._payment(doc_kwd, D_DEC8, "Cash", 99.250, reference="KWD-LIVE")

		frappe.set_user(GM)  # nosemgrep: frappe-setuser -- Hotel Admin user
		with patch("kamra.erp_books.erp_pos_url", return_value=""):
			usd = api.owner_briefing(PROP_A, D_DEC9)
			kwd = api.owner_briefing(PROP_B, D_DEC9)

		self.assertEqual(usd["currency"], "USD")
		self.assertEqual(usd["yesterday"]["room_revenue"], 200.75)
		self.assertEqual(usd["yesterday"]["adr"], 100.38)
		self.assertEqual(usd["yesterday"]["revpar"], 66.92)
		self.assertEqual(usd["yesterday"]["allowances_total"], -10.15)
		self.assertEqual(usd["yesterday"]["total_revenue"], 190.6)
		self.assertEqual(usd["yesterday"]["collections"]["total"], 190.6)

		self.assertEqual(kwd["currency"], "KWD")
		self.assertEqual(kwd["yesterday"]["room_revenue"], 100.375)
		self.assertEqual(kwd["yesterday"]["adr"], 50.188)
		self.assertEqual(kwd["yesterday"]["revpar"], 33.458)
		self.assertEqual(kwd["yesterday"]["allowances_total"], -1.125)
		self.assertEqual(kwd["yesterday"]["total_revenue"], 99.25)
		self.assertEqual(kwd["yesterday"]["collections"]["total"], 99.25)

	def test_role_and_property_scope_authorization(self):
		"""Only Hotel Admin / System Manager / Administrator may call owner_briefing, scoped to permitted properties."""
		self._stock_property(PROP_A, currency="UGX", country="Uganda", business_date=D_DEC9, room_count=2)
		self._stock_property(PROP_B, currency="UGX", country="Uganda", business_date=D_DEC9, room_count=2)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": SCOPED_GM,
				"allow": "Property",
				"for_value": PROP_A,
			}
		).insert(ignore_permissions=True)

		for user in (DESK, FIN, REV):
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- verify role refusal
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				api.owner_briefing(PROP_A, D_DEC9)

		frappe.set_user(SCOPED_GM)  # nosemgrep: frappe-setuser -- property-scoped Hotel Admin
		with patch("kamra.erp_books.erp_pos_url", return_value=""):
			self.assertEqual(api.owner_briefing(PROP_A, D_DEC9)["date"], D_DEC9)
			with self.assertRaises(frappe.PermissionError):
				api.owner_briefing(PROP_B, D_DEC9)
			with self.assertRaises(frappe.PermissionError):
				unwrap(api.owner_briefing)(PROP_B, D_DEC9)

		frappe.set_user(GM)  # nosemgrep: frappe-setuser -- blank property guard
		with self.assertRaises(frappe.ValidationError):
			api.owner_briefing("   ", D_DEC9)

	def test_cross_day_outlet_room_charge_matches_flash_and_avoids_double_count(self):
		"""Cross-day POS bill (Dec 8 Grill CHECK-X charged to folio on Dec 9) matches flash/dashboard/owner_snapshot."""
		_, _, doc = self._stock_property(
			PROP_A,
			currency="UGX",
			country="Uganda",
			business_date=D_DEC9,
			room_count=5,
			ooo_count=1,
		)
		self._charge(doc, D_DEC8, D_DEC8, 300000, share_room="cd1")
		self._charge(doc, D_DEC9, D_DEC9, 300000, share_room="cd2")
		fnb_row = self._charge(doc, D_DEC9, D_DEC9, 100000, kind="Food & Beverage")
		frappe.db.set_value("Folio Charge", fnb_row, "source_ref", "KE2-CHECK-X")

		outlet_dec8 = {
			"outlets": [
				{
					"outlet": "Main Grill",
					"name": "Main Grill",
					"bills": 1,
					"covers": 1,
					"food": 100000,
					"beverage": 0,
					"alcohol": 0,
					"other": 0,
					"unclassified": 0,
					"item_discount": 0,
					"order_discount": 0,
					"total": 100000,
					"tax": 0,
					"gross_total": 100000,
					"direct_payments": 0,
					"direct_bill": 0,
					"to_rooms": 100000,
				}
			],
			"payments_by_mode": [
				{
					"outlet": "Main Grill",
					"mode": "Room Charge",
					"amount": 100000,
					"txns": 1,
					"is_direct_bill": False,
					"is_room_charge": True,
				}
			],
			"folio_source_refs": ["KE2-CHECK-X"],
		}

		def provider(method, **params):
			if method.endswith("outlet_revenue_summary"):
				if params["from_date"] <= D_DEC8 <= params["to_date"]:
					return outlet_dec8
				return {"outlets": [], "payments_by_mode": [], "folio_source_refs": []}
			return None

		frappe.set_user(GM)  # nosemgrep: frappe-setuser -- Hotel Admin user
		with (
			patch("kamra.erp_books.erp_pos_url", return_value="/pos"),
			patch("kamra.erp_bridge.bridge_call", side_effect=provider),
		):
			brief = api.owner_briefing(PROP_A, D_DEC9)
			flash = reports.manager_flash(PROP_A, D_DEC9)
			dash = dashboards.property_dashboard(PROP_A, D_DEC9)
			owner = dashboards.owner_snapshot(PROP_A, D_DEC9)

		self.assertEqual(brief["periods"]["today"], flash["periods"]["today"])
		self.assertEqual(brief["periods"]["day"], dash["periods"]["day"])
		self.assertEqual(brief["periods"]["today"], owner["periods"]["today"])
		today_fnb = next(d for d in brief["periods"]["today"]["departments"] if d["key"] == "fnb")
		self.assertEqual(today_fnb["net"], 0.0)
		self.assertEqual(brief["revenue_today"], 300000.0)
		self.assertEqual(brief["trevpar"], 75000.0)
		self.assertEqual(brief["yesterday"]["total_revenue"], 400000.0)
		self.assertEqual(
			brief["yesterday"]["total_revenue"] + brief["revenue_today"],
			brief["periods"]["mtd"]["total_revenue"],
		)
		self.assertEqual(brief["periods"]["mtd"]["total_revenue"], 700000.0)
