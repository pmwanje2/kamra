import json
from inspect import unwrap

import frappe
from frappe.utils import add_days, nowdate

from kamra import api, approval_policy, dashboards, night_audit
from kamra.tests.audit_fixtures import (
	PROP_A, PROP_B, AuditTestCase, make_property, make_reservation, make_room, make_room_type,
)


class NightAuditExceptionTests(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.day = nowdate()
		make_property(PROP_A, business_date=self.day)

	def waiver(self, prop=PROP_A):
		return approval_policy.record_waiver(
			approval_policy.Gate("rates", False, True, approval_policy.POLICY_STATE, "policy_off"),
			property=prop, action="discount", reference_doctype="Property", reference_name=prop,
			reason_code="PROMO", reason="spring", amount=10, currency="INR",
			before={"rate": 50}, after={"rate": 40},
		)

	def night(self, number, fixed, parent_fixed, rate):
		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, number)
		doc = make_reservation(PROP_A, rt, self.day, add_days(self.day, 1), room=room)
		override = {"currency": "USD", "amount": 2, "fx_rate": 40, "set_by": "desk@example.org",
		            "policy_state": "approved", "reason_code": "GROUP"}
		frappe.db.set_value("Reservation", doc.name, {
			"status": "Checked In", "fixed_rate": parent_fixed,
			"contract_tariff": json.dumps({"agreed_override": override}),
		})
		filters = {"parent": doc.name, "stay_date": self.day}
		fields = {"rate": rate, "rate_code_amount": 100, "fixed_rate": fixed}
		row = frappe.db.get_value("Reservation Night Rate", filters, "name")
		if row:
			frappe.db.set_value("Reservation Night Rate", row, fields)
		else:
			frappe.get_doc({"doctype": "Reservation Night Rate", "parenttype": "Reservation",
			                "parentfield": "night_rates", **filters, **fields}).db_insert()
		return doc

	def test_waiver_scope_and_evidence(self):
		make_property(PROP_B)
		self.waiver(PROP_B)
		old = self.waiver()
		frappe.db.set_value("Agent Action Log", old, "creation", add_days(self.day, -1))
		name = self.waiver()
		result = night_audit.approvals_waived(PROP_A, self.day)
		self.assertEqual((result["count"], result["total_amount_home"]), (1, 10))
		row, = result["items"]
		self.assertEqual(str(row["time"]), str(frappe.db.get_value("Agent Action Log", name, "creation")))
		for key, expected in {
			"user": frappe.session.user, "action": "discount", "reason": "discount: PROMO spring",
			"reference_doctype": "Property", "reference_name": PROP_A, "amount": 10,
			"currency": "INR", "reason_code": "PROMO", "control": "rates",
			"policy_state": approval_policy.POLICY_STATE, "original_value": 50, "overridden_value": 40,
		}.items():
			self.assertEqual(row[key], expected, key)

	def test_variance_against_published_rate(self):
		stay = self.night("K41", 1, 0, 80)
		self.night("K42", 0, 1, 110)
		self.night("K43", 1, 1, 100)
		self.night("K44", 0, 0, 80)
		result = night_audit.fixed_rate_variance(PROP_A, self.day)
		self.assertEqual((result["count"], result["total_variance_home"]), (2, -10))
		row = next(r for r in result["items"] if r["reservation"] == stay.name)
		for key, expected in {
			"guest": stay.guest_name, "room": stay.room, "published_rate_home": 100,
			"fixed_rate_home": 80, "variance_home": -20, "variance_pct": -20,
			"quote_currency": "USD", "quote_amount": 2, "fx_rate": 40,
			"user": "desk@example.org", "reason_code": "GROUP", "policy_state": "approved",
		}.items():
			self.assertEqual(row[key], expected, key)
		self.assertEqual(night_audit.check_rate_variance(PROP_A, self.day)["count"], 0)

	def test_pack_and_blockers(self):
		self.waiver()
		self.night("K45", 1, 0, 80)
		checks = night_audit.run_checks(PROP_A, self.day)
		blockers = {c["key"] for c in night_audit.open_blockers(checks)}
		pack = night_audit.build_pack(PROP_A, self.day, checks=checks, acknowledgements=[],
		                              summary={}, no_shows=[], held_late=[])
		for key in ("approvals_waived", "fixed_rate_variance"):
			self.assertNotIn(key, blockers)
			self.assertIn(key, {r["key"] for r in pack["reports"]})
			self.assertEqual(pack[key]["count"], 1)

	def test_owner_snapshot_and_morning_briefing(self):
		for _ in range(21):
			self.waiver()
		self.night("K46", 1, 0, 80)
		exceptions = unwrap(dashboards.owner_snapshot)(PROP_A, self.day)["exceptions"]
		self.assertEqual(len(exceptions["items"]), 20)
		briefing = unwrap(api.owner_briefing)(PROP_A, str(add_days(self.day, 1)))
		for key, expected in {"approvals_waived": 21, "approvals_waived_amount_home": 210,
		                      "fixed_rate_variance_count": 1, "fixed_rate_variance_home": -20}.items():
			self.assertEqual(exceptions[key], expected)
			self.assertEqual(briefing[key], expected)
