import json
from inspect import unwrap
from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import api, approval_policy, dashboards, night_audit
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	AuditTestCase,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class NightAuditExceptionTests(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.day = nowdate()
		make_property(PROP_A, business_date=self.day)

	def waiver(self, prop=PROP_A, *, code="PROMO", currency="INR", amount=10, after=None, when=None):
		name = approval_policy.record_waiver(
			approval_policy.Gate("rates", False, True, approval_policy.POLICY_STATE, "policy_off"),
			property=prop, action="discount", reference_doctype="Property", reference_name=prop,
			reason_code=code, reason="spring", amount=amount, currency=currency,
			before={"rate": 50}, after={"rate": 40, **({"reason_code": code} if after is None else after)},
		)
		frappe.db.set_value("Agent Action Log", name, "creation", when or f"{self.day} 12:00:00")
		return name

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

	def fixed_booking_waiver(self, published):
		from kamra.settings import clear_cache, write_kv

		self.addCleanup(clear_cache, PROP_A)

		make_property(PROP_A, country="Uganda", currency="UGX", business_date=self.day,
		              rates_include_tax=1, gst_rate_low=18, gst_rate_high=18)
		room_type = make_room_type(PROP_A, base_price=published)
		make_room(PROP_A, room_type, "101")
		write_kv(PROP_A, "approval_pin_rates", 0)
		write_kv(PROP_A, "desk_rate_raise_limit_pct", 20)
		clear_cache(PROP_A)
		with patch.object(api, "_can_set_rate", return_value=False), patch(
			"kamra.pricing.posting_fx_rate", return_value=(3700, self.day)
		):
			booking = api.create_booking(
				property=PROP_A, room_type=room_type, guest_name="Fixed Desk Guest",
				check_in_date=add_days(self.day, 1), check_out_date=add_days(self.day, 4),
				fixed_rate_amount=60, fixed_rate_currency="USD", fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-MGR", fixed_rate_note="Desk quote",
			)
		filters = {"reference_name": booking["reservation"], "action_type": "approval_waived_by_policy"}
		name = frappe.db.get_value("Agent Action Log", filters)
		frappe.db.set_value("Agent Action Log", name, "creation", f"{self.day} 12:00:00")
		after = json.loads(frappe.db.get_value("Agent Action Log", name, "after_snapshot"))
		self.assertEqual((after["home_amount"], after["currency"], after["fx_rate"]), (222000, "UGX", 3700))
		report = night_audit.approvals_waived(PROP_A, self.day)
		row, = report["items"]
		return row, report["total_amount_home"]

	def test_fixed_booking_waiver_reports_three_night_discount(self):
		row, total = self.fixed_booking_waiver(250000)
		self.assertEqual(row["amount"], 84000)
		self.assertEqual(row["amount_home"], 84000)
		self.assertEqual(total, 84000)

	def test_fixed_booking_raise_has_zero_waived_amount(self):
		row, total = self.fixed_booking_waiver(200000)
		self.assertEqual(row["amount"], 0)
		self.assertEqual(row["amount_home"], 0)
		self.assertEqual(total, 0)

	def test_foreign_waiver_uses_recorded_conversion_or_waiver_fx_rate(self):
		self.waiver(currency="USD", amount=12.5, after={"fx_rate": 82.4, "home_amount": 222000})
		self.waiver(currency="USD", amount=12.5, after={"fx_rate": 82.4, "amount_home": 1029.99})
		report = night_audit.approvals_waived(PROP_A, self.day)
		self.assertCountEqual([row["amount_home"] for row in report["items"]], [1030, 1029.99])
		self.assertEqual(report["total_amount_home"], 2059.99)

	def test_waiver_scope_and_evidence(self):
		make_property(PROP_B)
		self.waiver(PROP_B)
		old = self.waiver()
		frappe.db.set_value("Agent Action Log", old, "creation", add_days(self.day, -1))
		name = self.waiver()
		result = night_audit.approvals_waived(PROP_A, self.day)
		self.assertEqual((result["count"], result["total_amount_home"]), (1, 10))
		row, = result["items"]
		self.assertEqual(row["time"], frappe.db.get_value("Agent Action Log", name, "creation").strftime("%Y-%m-%d %H:%M"))
		for key, expected in {
			"user": frappe.session.user, "action": "discount", "reason": "spring",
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
			"guest": stay.guest_name, "room": "K41", "published_rate_home": 100,
			"fixed_rate_home": 80, "variance_home": -20, "variance_pct": -20,
			"quote_currency": "USD", "quote_amount": 2, "fx_rate": 40,
			"user": "desk@example.org", "reason_code": "GROUP", "policy_state": "approved",
		}.items():
			self.assertEqual(row[key], expected, key)
		self.assertEqual(night_audit.check_rate_variance(PROP_A, self.day)["count"], 0)

	def test_tax_inclusive_meal_agreement_and_parity(self):
		make_property(PROP_A, business_date=self.day, currency="UGX", rates_include_tax=1)
		for room, net, agreed in (("T1", 154237.29, 222000), ("T2", 177966.10, 250000)):
			stay = self.night(room, 1, 0, net)
			frappe.db.set_value("Reservation Night Rate", {"parent": stay.name}, {
				"gst_rate": 18, "meal_amount": 40000, "rate_code_amount": 250000,
			})
			frappe.db.set_value("Reservation", stay.name, "contract_tariff", json.dumps({
				"agreed_override": {"home_amount": agreed, "currency": "USD", "amount": agreed / 4000, "fx_rate": 4000}
			}))
		report = night_audit.fixed_rate_variance(PROP_A, self.day)
		self.assertEqual((report["count"], report["total_variance_home"]), (1, -28000))
		item, = report["items"]
		self.assertEqual(item["fixed_rate_home"], item["quote_amount"] * item["fx_rate"])
		self.assertEqual((item["published_rate_home"], item["variance_pct"]), (250000, -11.2))

	def rounded_ugx_night(self, published, meal=0):
		make_property(PROP_A, business_date=self.day, currency="UGX", rates_include_tax=1)
		stay = self.night("R3", 1, 0, 101694.92)
		frappe.db.set_value("Reservation Night Rate", {"parent": stay.name}, {
			"gst_rate": 18, "meal_amount": meal, "rate_code_amount": published,
		})
		return stay

	def test_rounded_meal_agreement_uses_exact_agreed_home_amount(self):
		stay = self.rounded_ugx_night(250000, meal=40000)
		frappe.db.set_value("Reservation", stay.name, "contract_tariff", json.dumps({
			"agreed_override": {"home_amount": 160000, "currency": "USD", "amount": 40, "fx_rate": 4000},
		}))
		report = night_audit.fixed_rate_variance(PROP_A, self.day)
		row, = report["items"]
		self.assertEqual((row["fixed_rate_home"], row["variance_home"], row["variance_pct"]),
		                 (160000, -90000, -36.0))

	def test_tax_round_trip_alone_does_not_create_variance(self):
		stay = self.rounded_ugx_night(120000)
		frappe.db.set_value("Reservation", stay.name, "contract_tariff", None)
		report = night_audit.fixed_rate_variance(PROP_A, self.day)
		self.assertEqual((report["count"], report["items"], report["total_variance_home"]), (0, [], 0))

	def test_absent_and_invalid_override_and_excluded_statuses(self):
		from kamra.audit_pack_details import _snapshot

		self.assertEqual(_snapshot("{broken"), {})
		for room, status, tariff in (("A1", "Checked In", None), ("A2", "Checked In", '["bad"]'),
		                             ("A3", "Cancelled", "{}"), ("A4", "No Show", "{}")):
			stay = self.night(room, 1, 0, 80)
			frappe.db.set_value("Reservation", stay.name, {"contract_tariff": tariff, "status": status})
		report = night_audit.fixed_rate_variance(PROP_A, self.day)
		self.assertEqual(report["count"], 2)
		for item in report["items"]:
			self.assertEqual(item["user"], "not recorded")
			self.assertIsNone(item["quote_amount"])

	def test_multiword_waiver_reason(self):
		frappe.get_doc({"doctype": "Reason Code", "code": "LONG STAY", "description": "Extended stay",
		                "category": "Rate Change"}).insert(ignore_permissions=True, ignore_if_duplicate=True)
		log = frappe.get_doc("Agent Action Log", self.waiver(code="LONG STAY", after={}))
		self.assertNotIn("reason_code", json.loads(log.after_snapshot))
		self.assertEqual(log.rationale, "discount: LONG STAY spring")
		row, = night_audit.approvals_waived(PROP_A, self.day)["items"]
		self.assertEqual((row["reason_code"], row["reason"]), ("LONG STAY", "spring"))

	def test_waiver_business_date(self):
		from kamra.night_audit import _write_log

		yesterday = str(add_days(self.day, -1))
		tomorrow = str(add_days(self.day, 1))
		self.waiver(when=f"{tomorrow} 02:15:00")
		self.waiver(when=f"{tomorrow} 05:00:00")
		self.waiver(when=f"{self.day} 12:00:00", after={"business_date": yesterday})
		self.waiver(when=f"{yesterday} 23:30:00")
		with patch("kamra.night_audit.now_datetime", return_value=f"{yesterday} 23:00:00"):
			_write_log(PROP_A, "Manual", yesterday, "Closed", "Closed early", f"{yesterday} 22:59:00")
		rows = night_audit.approvals_waived(PROP_A, self.day)["items"]
		self.assertEqual([r["time"] for r in rows], [f"{tomorrow} 02:15", f"{yesterday} 23:30"])
		self.assertEqual(night_audit.approvals_waived(PROP_A, yesterday)["count"], 1)

	def test_unknown_foreign_amount_remains_visible(self):
		self.waiver(currency="USD", amount=300)
		for _ in range(21):
			self.waiver(amount=0)
		report = dashboards.owner_exceptions(PROP_A, self.day, include_items=True)
		self.assertIsNone(report["approvals_waived_amount_home"])
		self.assertEqual(len(report["items"]), 20)
		row = next(row for row in report["items"] if row["currency"] == "USD")
		self.assertIsNone(row["amount_home"])

	def test_exception_read_error_preserves_owner_endpoints(self):
		with patch("kamra.night_audit.approvals_waived", side_effect=ValueError("invalid waiver")):
			snapshot = unwrap(dashboards.owner_snapshot)(PROP_A, self.day)
			brief = unwrap(api.owner_briefing)(PROP_A, str(add_days(self.day, 1)))
		for report in (snapshot["exceptions"], brief["yesterday"]["exceptions"]):
			self.assertEqual(report["business_date"], self.day)
			self.assertIsNone(report["approvals_waived"])
			self.assertEqual(report["fixed_rate_variance_count"], 0)

	def test_nonempty_posting_integrity(self):
		from kamra.folio import save_folios

		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "Posted")
		res = make_reservation(PROP_A, rt, self.day, add_days(self.day, 1), status="Checked In", room=room)
		folio = frappe.get_doc("Folio", guest_folio(res.name))
		folio.append("charges", {"posting_date": self.day, "charge_type": "Room", "reservation": res.name,
		                         "description": "Manual room charge", "qty": 1, "rate": 1600, "amount": 1600})
		save_folios({folio.name: folio})
		check = night_audit.check_rate_variance(PROP_A, self.day)
		self.assertEqual((check["severity"], check["count"]), ("warn", 1))
		row, = check["items"]
		self.assertEqual((row["posted"], row["expected"], row["difference"]), (1600, 1000, 600))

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
		exceptions = unwrap(dashboards.owner_snapshot)(PROP_A, period="month")["exceptions"]
		self.assertEqual(exceptions["business_date"], self.day)
		self.assertEqual(len(exceptions["items"]), 20)
		briefing = unwrap(api.owner_briefing)(PROP_A, str(add_days(self.day, 1)))
		for key, expected in {"approvals_waived": 21, "approvals_waived_amount_home": 210,
		                      "fixed_rate_variance_count": 1, "fixed_rate_variance_home": -20}.items():
			self.assertEqual(exceptions[key], expected)
			self.assertEqual(briefing["yesterday"]["exceptions"][key], expected)
			self.assertNotIn(key, briefing)
