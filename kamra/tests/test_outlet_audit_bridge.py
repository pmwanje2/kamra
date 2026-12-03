"""An external outlet owns the sale, including the part transferred to a folio."""
from contextlib import ExitStack
from unittest.mock import patch

import frappe

from kamra import api, audit_report, cashier, night_audit, reports
from kamra.tests.audit_fixtures import (
	PROP_A, TODAY, AuditTestCase, d, guest_folio, make_property,
	make_reservation, make_room, make_room_type,
)
from kamra.tests.bridge_fields import ensure_bridge_field


OUTLET = dict(outlet="GRILL", name="Grill", bills=3, food=100, beverage=50,
              to_rooms=40, total=150)


class OutletAuditBridgeTestCase(AuditTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_bridge_field("Folio Charge", "source_ref")

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY)
		self.answers = {}
		stack = self.enterContext(ExitStack())
		stack.enter_context(patch("kamra.erp_books.erp_pos_url", return_value="/pos"))
		stack.enter_context(patch("kamra.erp_bridge.bridge_call", side_effect=self.provider))

	def provider(self, method, *, response_types, **form):
		if method not in self.answers:
			return None
		self.assertEqual(form["property"], PROP_A)
		if method.endswith("outlet_revenue_summary"):
			if not form["from_date"] <= TODAY <= form["to_date"]:
				return {"outlets": [], "folio_source_refs": []}
		else:
			self.assertEqual(form["business_date"], TODAY)
		return self.answers[method]

	def test_revenue(self):
		rt = make_room_type(PROP_A, "STD", base_price=1000)
		res = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In",
		                       room=make_room(PROP_A, rt, "101"))
		folio = guest_folio(res.name)
		for description, amount in (("desk", 12), ("transfer", 40)):
			api.add_folio_charge(folio, "Food & Beverage", description, amount, gst_rate=0)
		frappe.db.set_value("Folio Charge", {"parent": folio, "description": "transfer"},
		                    "source_ref", "CHECK-1")
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [OUTLET], "folio_source_refs": ["CHECK-1"]}
		self.assertEqual(audit_report._outlets(PROP_A, TODAY, TODAY), [OUTLET])
		for p in audit_report.build(PROP_A, TODAY)["periods"]:
			self.assertEqual((p["food"], p["beverage"], p["total_revenue"]), (112, 50, 162))
		depts = {r["department"]: r["amount"] for r in audit_report.departments(PROP_A, TODAY, TODAY)}
		self.assertEqual(depts, {"Rooms": 0, "Grill": 150, "Food and beverage on folios": 12})
		flash = reports.manager_flash(PROP_A, TODAY)
		for stats in (flash["today"], flash["mtd"], reports._day_stats(PROP_A, TODAY, 1)):
			self.assertEqual(stats["total_revenue"], 162)

	def test_sessions(self):
		desk = cashier.open_session(PROP_A, opening_float=20)["name"]
		session = dict(session="SHIFT", outlet="GRILL", terminal="1", user="erp",
		               user_name="Outlet cashier", business_date=TODAY, status="Closed",
		               source="POS", opened_at="2000-01-01 10:00:00", closed_at=TODAY,
		               opening_float=20, cash=10, card=5, upi=0, other=0, room_charge=40,
		               paid_outs=0, drops=0, petty_cash=0, expected_cash=30, counted_cash=28, variance=-2)
		self.answers["hospitality_kamra.outlet_cashier_sessions"] = {"sessions": [session]}
		rows = night_audit._cashier_sessions(PROP_A, TODAY)
		self.assertEqual([r["session"] for r in rows], ["SHIFT", desk])
		self.assertEqual(rows[0]["variance"], -2)

	def test_postings(self):
		self.answers["hospitality_kamra.outlet_room_postings"] = {"postings": [
			dict(name="CHECK-1", outlet="Grill", room="101", reservation="R1", folio="F1",
			     table_no=None, amount=40, posted_at=TODAY, mismatch=True)]}
		result = night_audit.check_pos_room_postings(PROP_A, TODAY)
		self.assertEqual((result["count"], result["amount"], result["mismatches"]), (1, 40, 1))
		self.assertEqual(result["items"][0]["bill_no"], "CHECK-1")

	def test_invalid_payloads(self):
		key = "hospitality_kamra.outlet_revenue_summary"
		for outlets in ([dict(OUTLET, total=42)], [OUTLET, OUTLET], [dict(OUTLET, food=float("nan"))]):
			self.answers[key] = {"outlets": outlets, "folio_source_refs": []}
			with self.assertRaises(ValueError):
				audit_report._outlets(PROP_A, TODAY, TODAY)
		self.answers["hospitality_kamra.outlet_cashier_sessions"] = {"sessions": [None]}
		self.answers["hospitality_kamra.outlet_room_postings"] = {"postings": [{}]}
		with self.assertRaises(ValueError):
			night_audit._cashier_sessions(PROP_A, TODAY)
		with self.assertRaises(ValueError):
			night_audit.check_pos_room_postings(PROP_A, TODAY)

	def test_absent_provider(self):
		self.assertEqual(audit_report._outlets(PROP_A, TODAY, TODAY), [])
		self.assertEqual(night_audit._cashier_sessions(PROP_A, TODAY), [])
		self.assertEqual(night_audit.check_pos_room_postings(PROP_A, TODAY)["count"], 0)
