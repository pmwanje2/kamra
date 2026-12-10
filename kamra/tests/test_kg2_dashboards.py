"""K-G2 integration tests: dashboards & portfolio aligned to canonical kpi.period."""

from __future__ import annotations

from unittest.mock import patch

import frappe

from kamra import dashboards, kpi, ledger, reports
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

DESK = "ut-kg2-desk@kamra.local"
FIN = "ut-kg2-fin@kamra.local"

D_NOV = "2026-11-25"
D_DEC1 = "2026-12-01"
D_DEC2 = "2026-12-02"
D_DEC7 = "2026-12-07"
D_DEC8 = "2026-12-08"
D_DEC9 = "2026-12-09"
D_DEC10 = "2026-12-10"
D_DEC12 = "2026-12-12"


class TestKG2DashboardsCanonicalPeriod(AuditTestCase):
	properties = (PROP_A, PROP_B)

	def setUp(self):
		super().setUp()
		ensure_user(DESK, ["Front Desk"])
		ensure_user(FIN, ["Finance"])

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

	def test_dashboard_owner_flash_and_portfolio_match_kpi_period(self):
		"""Invariant 1: Today, MTD, YTD and custom range agree across Dashboard, Owner, Flash and Portfolio."""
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
		self._payment(doc, D_DEC8, "Cash", 200000, reference="LIVE-KG2")
		self._payment(doc, D_DEC8, "Cash", 600000, kind="Advance", reference="opening-deposit:DEP-KG2")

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

		frappe.set_user(FIN)  # nosemgrep: frappe-setuser -- Finance user
		with (
			patch("kamra.erp_books.erp_pos_url", return_value="/pos"),
			patch("kamra.erp_bridge.bridge_call", side_effect=provider),
			patch("kamra.api.cash_summary", side_effect=AssertionError("dashboards must not call cash_summary")),
			patch("kamra.api.my_properties", return_value=[{"name": PROP_A, "business_date": D_DEC9}]),
		):
			canon_day = kpi.period(PROP_A, D_DEC8, D_DEC8, id="day")
			canon_mtd = kpi.period(PROP_A, D_DEC1, D_DEC8, id="mtd")
			canon_ytd = kpi.period(PROP_A, "2026-01-01", D_DEC8, id="ytd")
			canon_custom = kpi.period(PROP_A, D_DEC2, D_DEC8, id="day")

			dash = dashboards.property_dashboard(PROP_A, D_DEC8, with_comparison=1)
			owner = dashboards.owner_snapshot(PROP_A, D_DEC8)
			flash = reports.manager_flash(PROP_A, D_DEC8)
			portfolio = dashboards.portfolio_dashboard(D_DEC8)

			# Canonical assertions on closed day Dec 8:
			# Earned rooms = 350k + 500k = 850k (400k future night deferred); sellable = 4 (OOS kept, OOO removed).
			# Total revenue = 850k + 150k outlet - 50k allowance = 950k.
			# Collections = 200k desk + 127k outlet = 327k (600k cutover advance and 50k direct bill excluded).
			self.assertEqual(canon_day["status"], "closed")
			self.assertEqual(canon_day["supply"]["sellable"], 4)
			self.assertEqual(canon_day["rooms"]["earned"], 850000.0)
			self.assertEqual(canon_day["rooms"]["billed"], 900000.0)
			self.assertEqual(canon_day["total_revenue"], 950000.0)
			self.assertEqual(canon_day["collections"]["front_desk"], 200000.0)
			self.assertEqual(canon_day["collections"]["outlets"], 127000.0)
			self.assertEqual(canon_day["collections"]["total"], 327000.0)
			self.assertEqual(canon_day["collections"]["opening_receipts"], 600000.0)

			# Exact equality across all four surfaces for Day, MTD and YTD
			port_row = portfolio["properties"][0]
			for surface in (dash, owner, port_row):
				self.assertEqual(surface["periods"]["day"], canon_day)
				self.assertEqual(surface["periods"]["today"], canon_day)
				self.assertEqual(surface["periods"]["mtd"], canon_mtd)
				self.assertEqual(surface["periods"]["ytd"], canon_ytd)
			self.assertEqual(flash["periods"]["today"], canon_day)
			self.assertEqual(flash["periods"]["mtd"], canon_mtd)

			# Backward-compatible headline fields on property_dashboard match canonical periods
			self.assertEqual(dash["currency"], "UGX")
			self.assertEqual(dash["total_rooms"], 5)
			self.assertEqual(dash["sellable"], 4)
			self.assertEqual(dash["room_revenue_today"], 850000.0)
			self.assertEqual(dash["allowances_today"], -50000.0)
			self.assertEqual(dash["revenue_today"], 950000.0)
			self.assertEqual(dash["adr"], canon_day["rooms"]["adr"])
			self.assertEqual(dash["revpar"], canon_day["rooms"]["revpar"])
			self.assertEqual(dash["trevpar"], canon_day["trevpar"])
			self.assertEqual(dash["occupancy_pct"], canon_day["rooms"]["occupancy_pct"])
			self.assertEqual(dash["collections_today"], 327000.0)
			self.assertEqual(dash["finance"]["collections_today"], 327000.0)
			self.assertEqual(dash["finance"]["collections_front_desk"], 200000.0)
			self.assertEqual(dash["finance"]["collections_outlets"], 127000.0)
			self.assertEqual(dash["statistics"]["mtd_revenue"], canon_mtd["total_revenue"])
			self.assertEqual(dash["statistics"]["adr"], canon_mtd["rooms"]["adr"])
			self.assertEqual(dash["statistics"]["revpar"], canon_mtd["rooms"]["revpar"])
			self.assertEqual(dash["statistics"]["mtd_occupancy_pct"], canon_mtd["rooms"]["occupancy_pct"])
			self.assertEqual(len(dash["trend"]), 14)

			# Comparison this_year matches canonical Day, MTD, YTD
			cmp_by_id = {p["id"]: p for p in dash["comparison"]["periods"]}
			self.assertEqual(cmp_by_id["today"]["this_year"]["period"], canon_day)
			self.assertEqual(cmp_by_id["mtd"]["this_year"]["period"], canon_mtd)
			self.assertEqual(cmp_by_id["ytd"]["this_year"]["period"], canon_ytd)

			# Portfolio row & single-currency totals match canonical figures
			self.assertEqual(port_row["collections_today"], 327000.0)
			self.assertEqual(port_row["revenue_today"], 950000.0)
			self.assertEqual(portfolio["totals"]["collections_today"], 327000.0)
			self.assertEqual(portfolio["totals"]["revenue_today"], 950000.0)
			self.assertEqual(portfolio["totals"]["adr"], canon_day["rooms"]["adr"])
			self.assertEqual(portfolio["totals"]["revpar"], canon_day["rooms"]["revpar"])
			self.assertEqual(portfolio["totals"]["trevpar"], canon_day["trevpar"])

			# Standalone _finance_slice uses collection_basis (including ERP outlets, excluding opening advance)
			fin = dashboards._finance_slice(PROP_A, D_DEC8)
			self.assertEqual(fin["collections_today"], 327000.0)
			self.assertEqual(fin["collections_front_desk"], 200000.0)
			self.assertEqual(fin["collections_outlets"], 127000.0)

			# Open business date emits status='open' and canonical sellable=4 (OOS kept, OOO removed)
			dash_open = dashboards.property_dashboard(PROP_A, D_DEC9)
			owner_open = dashboards.owner_snapshot(PROP_A, D_DEC9)
			self.assertEqual(dash_open["periods"]["day"]["status"], "open")
			self.assertEqual(owner_open["periods"]["day"]["status"], "open")
			self.assertEqual(dashboards._sellable(PROP_A), 4)

			# Custom date range equality across Dashboard, Owner, Flash, Portfolio and kpi.period
			dash_rng = dashboards.property_dashboard(PROP_A, D_DEC8, from_date=D_DEC2)
			owner_rng = dashboards.owner_snapshot(PROP_A, D_DEC8, from_date=D_DEC2)
			flash_rng = reports.manager_flash(PROP_A, D_DEC8, from_date=D_DEC2)
			port_rng = dashboards.portfolio_dashboard(D_DEC8, from_date=D_DEC2)
			self.assertEqual(dash_rng["periods"]["day"], canon_custom)
			self.assertEqual(owner_rng["periods"]["day"], canon_custom)
			self.assertEqual(flash_rng["periods"]["today"], canon_custom)
			self.assertEqual(port_rng["properties"][0]["periods"]["day"], canon_custom)

	def test_portfolio_ratio_of_sums_not_average_of_rates(self):
		"""Portfolio Occ, ADR, RevPAR, TRevPAR are sums of numerators over sums of denominators."""
		# PROP_A: 3 physical, 1 OOO -> 2 sellable; 1 sold @ $100 + $20 F&B -> Occ 50%, ADR $100, RevPAR $50, TRevPAR $60
		_, _, doc_a = self._stock_property(
			PROP_A, currency="USD", country="United States", business_date=D_DEC10, room_count=3, ooo_count=1
		)
		self._charge(doc_a, D_DEC8, D_DEC8, 100.0, share_room="a1")
		self._charge(doc_a, D_DEC8, D_DEC8, 20.0, kind="Food & Beverage")
		self._payment(doc_a, D_DEC8, "Cash", 120.0)

		# PROP_B: 10 sellable; 4 sold @ $250 ($1000 room) + $200 F&B -> Occ 40%, ADR $250, RevPAR $100, TRevPAR $120
		_, _, doc_b = self._stock_property(
			PROP_B, currency="USD", country="United States", business_date=D_DEC10, room_count=10, ooo_count=0
		)
		for i in range(4):
			self._charge(doc_b, D_DEC8, D_DEC8, 250.0, share_room=f"b{i}")
		self._charge(doc_b, D_DEC8, D_DEC8, 200.0, kind="Food & Beverage")
		self._payment(doc_b, D_DEC8, "Cash", 1200.0)

		frappe.set_user(FIN)  # nosemgrep: frappe-setuser -- Finance user
		# Include duplicate PROP_A entry to verify deduplication
		my_props = [
			{"name": PROP_A, "business_date": D_DEC10},
			{"name": PROP_B, "business_date": D_DEC10},
			{"name": PROP_A, "business_date": D_DEC10},
		]
		with patch("kamra.api.my_properties", return_value=my_props):
			out = dashboards.portfolio_dashboard(D_DEC8)
			out_mtd = dashboards.portfolio_dashboard(D_DEC8, period="mtd")

		canon_day = kpi.portfolio([PROP_A, PROP_B], D_DEC8, D_DEC8)["USD"]
		canon_mtd = kpi.portfolio([PROP_A, PROP_B], D_DEC1, D_DEC8)["USD"]

		# Ratio-of-sums: 5/12 = 41.7% (NOT avg 45.0%), $1100/5 = $220 (NOT avg $175),
		# $1100/12 = $91.67 (NOT avg $75), $1320/12 = $110.0 (NOT avg $90).
		self.assertFalse(out["mixed_currencies"])
		self.assertEqual(len(out["properties"]), 2)
		for bucket in (out["totals"], out["by_currency"]["USD"], out["periods"]["day"]["USD"]):
			self.assertEqual(bucket["sellable"], 12)
			self.assertEqual(bucket["occupancy_pct"], 41.7)
			self.assertEqual(bucket["adr"], 220.0)
			self.assertEqual(bucket["revpar"], 91.67)
			self.assertEqual(bucket["trevpar"], 110.0)
			self.assertEqual(bucket["total_revenue"], 1320.0)
			self.assertEqual(bucket["occupancy_pct"], canon_day["occupancy_pct"])
			self.assertEqual(bucket["adr"], canon_day["adr"])
			self.assertEqual(bucket["revpar"], canon_day["revpar"])
			self.assertEqual(bucket["trevpar"], canon_day["trevpar"])
		self.assertEqual(out["totals"]["collections_today"], 1320.0)
		self.assertEqual(out["totals"]["revenue_today"], 1320.0)
		self.assertEqual(out_mtd["totals"]["adr"], canon_mtd["adr"])
		self.assertEqual(out_mtd["totals"]["revpar"], canon_mtd["revpar"])
		self.assertEqual(out_mtd["totals"]["trevpar"], canon_mtd["trevpar"])
		self.assertEqual(out_mtd["totals"]["occupancy_pct"], canon_mtd["occupancy_pct"])

	def test_mixed_currency_portfolio_never_adds_across_currencies(self):
		"""Invariant 8: UGX (0dp) and KWD (3dp) properties never sum money into portfolio totals."""
		_, _, doc_a = self._stock_property(
			PROP_A, currency="UGX", country="Uganda", business_date=D_DEC10, room_count=2
		)
		self._charge(doc_a, D_DEC8, D_DEC8, 400000, share_room="u1")
		self._payment(doc_a, D_DEC8, "Cash", 400000)

		_, _, doc_b = self._stock_property(
			PROP_B, currency="KWD", country="Kuwait", business_date=D_DEC10, room_count=3
		)
		self._charge(doc_b, D_DEC8, D_DEC8, 500.0, share_room="k1")
		self._payment(doc_b, D_DEC8, "Cash", 500.0)

		frappe.set_user(FIN)  # nosemgrep: frappe-setuser -- Finance user
		my_props = [
			{"name": PROP_A, "business_date": D_DEC10},
			{"name": PROP_B, "business_date": D_DEC10},
		]
		with patch("kamra.api.my_properties", return_value=my_props):
			out = dashboards.portfolio_dashboard(D_DEC8)

		self.assertTrue(out["mixed_currencies"])
		self.assertTrue(out["totals"]["mixed_currencies"])
		self.assertIsNone(out["totals"]["currency"])
		for money_key in (
			"revenue_today",
			"collections_today",
			"outstanding",
			"total_revenue",
			"collections",
			"earned_room_revenue",
			"adr",
			"revpar",
			"trevpar",
		):
			self.assertIsNone(out["totals"][money_key], money_key)
		# Dimensionless room counts and ratio-of-sums occupancy still roll up cleanly
		self.assertEqual((out["totals"]["properties"], out["totals"]["sellable"]), (2, 5))
		self.assertEqual(out["totals"]["occupancy_pct"], 40.0)
		# Segregated per-currency buckets keep exact minor units
		self.assertEqual(set(out["by_currency"]), {"UGX", "KWD"})
		self.assertEqual(out["by_currency"]["UGX"]["revpar"], 200000)
		self.assertEqual(out["by_currency"]["UGX"]["collections"], 400000)
		self.assertEqual(out["by_currency"]["KWD"]["revpar"], 166.667)
		self.assertEqual(out["by_currency"]["KWD"]["collections"], 500.0)

	def test_front_desk_redaction_hides_periods_and_all_money_keys(self):
		"""Front Desk receives operational counts only, never periods, trend, revenue, or collections."""
		_, _, doc = self._stock_property(
			PROP_A, currency="UGX", country="Uganda", business_date=D_DEC9, room_count=3, ooo_count=1
		)
		self._charge(doc, D_DEC8, D_DEC8, 300000)
		self._payment(doc, D_DEC8, "Cash", 300000)

		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- Front Desk role boundary
		out = dashboards.property_dashboard(PROP_A, D_DEC8, with_comparison=1)
		self.assertTrue(out["figures_hidden"])
		for key in (
			*dashboards.FIGURE_KEYS,
			"periods",
			"trend",
			"currency",
			"allowances_today",
			"trevpar",
			"today",
			"mtd",
			"ytd",
			"collections",
		):
			self.assertNotIn(key, out, key)
		self.assertEqual(out["occupancy_now"]["sellable"], 2)
		with self.assertRaises(frappe.PermissionError):
			dashboards.owner_snapshot(PROP_A, D_DEC8)
		with self.assertRaises(frappe.PermissionError):
			dashboards.portfolio_dashboard(D_DEC8)
