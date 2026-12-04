"""Approval switches at the desk entry points, including delegated human sessions."""
from datetime import datetime
from unittest.mock import patch

import frappe

from kamra import api, checkin, settings
from kamra.tests import test_billing_approvals_split as billing
from kamra.tests import test_charged_night_rates as charged
from kamra.tests import test_payment_correction as payments
from kamra.tests import test_p12_restrictions_matrix as restrictions
from kamra.tests import test_reservation_discounts as discounts
from kamra.tests.audit_fixtures import PROP_A, TODAY, AuditTestCase, d, ensure_user, guest_folio, make_reservation


def switch(control, value):
	settings.write_kv(PROP_A, "approval_pin_" + control, value)
	settings.clear_cache(PROP_A)


def waivers(prop=PROP_A):
	return frappe.db.count("Agent Action Log", {"property": prop, "action_type": "approval_waived_by_policy"})


def eve():
	return patch.dict(frappe.flags, kamra_agent_origin="eve")


class DiscountWaivers(discounts.DiscountTestCase):
	def check_cut(self, control, pct):
		args = dict(discount_type="Percent", discount_value=pct, discount_reason="RATE-PROMO")
		switch(control, 1)
		with self.assertRaises(frappe.PermissionError):
			self.book(**args)
		switch(control, 0)
		with eve(), self.assertRaisesRegex(frappe.PermissionError, "no charge" if pct == 100 else "20%"):
			self.book(**args)
		with self.assertRaises(frappe.ValidationError):
			self.book(**{**args, "discount_reason": ""})
		before = waivers()
		name = self.book(**args)["reservation"]
		self.assertEqual(waivers(), before + 1)
		self.assertTrue(frappe.db.exists("Agent Action Log", {
			"action_type": "approval_waived_by_policy", "reference_doctype": "Reservation", "reference_name": name,
		}))

	def test_comp(self):
		self.check_cut("comps", 100)

	def test_comp_plan_still_requires_category_sign_off(self):
		switch("comps", 0)
		plan = self.plan("COMP", "Percent", -100, rate_category="Complimentary")
		with self.assertRaises(frappe.PermissionError):
			self.book(rate_plan=plan)

	def test_default_discount_pin_amount(self):
		switch("rates", 1)
		night = dict(date=d(5), discount_type="Amount", discount_value=50, rate=400,
		             discount_amount=50, rate_code_amount=1000, gst_rate=0)
		with patch.object(api, "_verify_discount_supervisor", return_value=discounts.GM) as verify:
			self.as_user(discounts.DESK, api.discount_governance, PROP_A, self.rt, None, [night],
			             check=True, reason_code="RATE-PROMO", supervisor_user=discounts.GM, supervisor_pin="4321")
		self.assertEqual(verify.call_args.kwargs["amount_home"], 50)

	def test_over_limit(self):
		self.check_cut("rates", 20)

	def test_floor_cap(self):
		switch("rates", 0)
		with patch("kamra.authz.floor_override_max_amount", return_value=100), self.assertRaises(frappe.PermissionError):
			self.book(discount_type="Percent", discount_value=20, discount_reason="RATE-PROMO")

	def test_voluntary_supervisor(self):
		switch("rates", 0)
		args = dict(discount_type="Percent", discount_value=20, discount_reason="RATE-PROMO",
		            supervisor_user=discounts.GM)
		with self.assertRaises(frappe.ValidationError):
			self.book(**args, supervisor_pin="0000")
		before = waivers()
		name = self.book(**args, supervisor_pin="4321")["reservation"]
		self.assertEqual(self.discount_logs(name)[0].approver, discounts.GM)
		self.assertEqual(waivers(), before)

	def test_eve_limit(self):
		settings.write_kv(PROP_A, "rate_override_limit_pct", 100)
		settings.write_kv(PROP_A, "rate_override_limits_by_role", "AI Assistant: 0")
		settings.clear_cache(PROP_A)
		frappe.set_user(discounts.DESK)  # nosemgrep: frappe-setuser -- test fixture
		self.assertEqual(api.desk_limit_pct(PROP_A), 100)
		with eve():
			self.assertEqual(api.desk_limit_pct(PROP_A), 0)


class AllowanceWaivers(AuditTestCase):
	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import make_property, make_room, make_room_type
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "101")
		ensure_user(billing.DESK, ["Front Desk"])
		ensure_user(billing.FINANCE, ["Finance"])
		billing.set_setting(PROP_A, "use_cashier_tills", 0)
		billing.set_setting(PROP_A, "allowance_approval", "Off")

	stay = billing.BillingApprovalsSplitTestCase.stay

	def test_post_and_decision(self):
		folio = guest_folio(self.stay().name)
		api.add_folio_charge(folio, "Laundry", "Laundry", 500, gst_rate=0)
		def post():
			return api.post_allowance(folio, 20, "Guest recovery", reason_code="ADJ-COMP")
		switch("allowances", 1)
		self.assertTrue(post()["pending"])
		switch("allowances", 0)
		switch("manager_resign", 0)
		with eve():
			self.assertTrue(post()["pending"])
		before = waivers()
		self.assertTrue(post()["serial"])
		self.assertEqual(waivers(), before + 1)
		frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
		request = post()["request"]
		with self.assertRaises(frappe.PermissionError):
			api.decide_allowance(request)
		frappe.set_user(billing.FINANCE)  # nosemgrep: frappe-setuser -- test fixture
		with eve(), self.assertRaises(frappe.PermissionError):
			api.decide_allowance(request)
		switch("manager_resign", 1)
		with self.assertRaises(frappe.ValidationError):
			api.decide_allowance(request)
		switch("manager_resign", 0)
		self.assertEqual(api.decide_allowance(request)["status"], "Approved")
		self.assertEqual(waivers(), before + 2)


	def test_active_workflow_requires_second_person(self):
		for state in ("Pending", "Approved"):
			if not frappe.db.exists("Workflow State", state):
				frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert()
		if not frappe.db.exists("Workflow Action Master", "Approve"):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": "Approve"}).insert()
		frappe.get_doc({
			"doctype": "Workflow", "workflow_name": "FDQ Allowance Four Eyes",
			"document_type": "Allowance Request", "is_active": 1, "workflow_state_field": "status",
			"states": [{"state": state, "doc_status": 0, "allow_edit": "System Manager"}
			           for state in ("Pending", "Approved")],
			"transitions": [{"state": "Pending", "action": "Approve", "next_state": "Approved",
			                 "allowed": "System Manager", "allow_self_approval": 0}],
		}).insert(ignore_permissions=True)
		self.addCleanup(frappe.clear_cache, doctype="Allowance Request")
		switch("allowances", 0)
		folio = guest_folio(self.stay().name)
		api.add_folio_charge(folio, "Laundry", "Laundry", 500, gst_rate=0)
		before = waivers()
		response = api.post_allowance(folio, 20, "Recovery", reason_code="ADJ-COMP")
		self.assertTrue(response.get("pending"))
		request = frappe.get_doc("Allowance Request", response["request"])
		self.assertEqual(request.status, "Pending")
		self.assertFalse(request.decided_by)
		self.assertEqual(waivers(), before)

	def test_platform_separation_of_duties(self):
		from kamra import approval_policy, ledger, staff_benefits
		for control in approval_policy.GATES:
			switch(control, 0)
		folio = guest_folio(self.stay().name)
		api.add_folio_charge(folio, "Room", "Room night", 500, gst_rate=0)
		with patch.object(staff_benefits, "folio_policy", return_value={"exclude_alcohol": False}), patch.object(
			staff_benefits, "check_limit"
		), patch.object(staff_benefits, "employee", return_value=frappe._dict(user_id=frappe.session.user)), patch.object(
			api, "_discount_lines", return_value=[dict(amount=10, gst_rate=0)]
		), patch.object(api, "_allocate_discount_minor_units", side_effect=lambda doc, lines, currency: lines):
			with self.assertRaises(frappe.ValidationError):
				api.post_discount(folio, value=10, reason="Staff", staff_beneficiary="E1")
		req = frappe._dict(property=PROP_A, status="Pending", requested_by=frappe.session.user)
		with patch.object(frappe, "get_doc", return_value=req), self.assertRaisesRegex(frappe.PermissionError, "another Finance"):
			ledger.decide_city_ledger_payment("CPR-FDQ")


class PaymentWaivers(AuditTestCase):

	def setUp(self):
		super().setUp()
		from kamra import cashier
		from kamra.tests.audit_fixtures import make_property, make_room, make_room_type
		make_property(PROP_A, business_date=TODAY, require_cashier_pin=0)
		rt = make_room_type(PROP_A)
		res = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "101"))
		self.folio = guest_folio(res.name)
		cashier.open_session(PROP_A, 0)
		self.row = api.add_folio_payment(self.folio, "Cash", 100)["payments"][-1]["name"]

	def test_reversal_uses_pin_without_floor_amount(self):
		user = payments.CorrectionTests.supervisor(self)
		switch("corrections", 1)
		from kamra.authz import verify_supervisor
		with patch("kamra.authz.verify_supervisor", wraps=verify_supervisor) as verify:
			payments.CorrectionTests.submit(self, "reverse_payment", "REV-ERR", "fdq-signed",
			                               supervisor_user=user, supervisor_pin="8394")
		self.assertEqual(verify.call_args.kwargs.get("amount", 0), 0)

	def test_reversal(self):
		def submit():
			return payments.CorrectionTests.submit(self, "reverse_payment", "REV-ERR", "fdq-reversal")
		switch("corrections", 1)
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			submit()
		switch("corrections", 0)
		with eve(), self.assertRaises(frappe.PermissionError):
			submit()
		before = waivers()
		opts = api.payment_correction_options(self.folio, self.row)
		action = next(a for a in opts["actions"] if a["id"] == "reverse_payment")
		self.assertEqual(action["requires"], [])
		self.assertFalse(any(c["requires_approval"] for c in action["reason_codes"]))
		with self.assertRaises(frappe.ValidationError):
			api.correct_folio_payment(self.folio, self.row, action_type="reverse_payment", reason_code="REV-ERR",
			                          reason_note="", idempotency_key="fdq-reversal")
		self.assertTrue(submit()["ok"])
		self.assertTrue(submit()["idempotent_replay"])
		self.assertEqual(waivers(), before + 1)


class ChargedWaivers(charged.ChargedNightRatesTestCase):
	def test_signed_correction_uses_pin_without_floor_amount(self):
		self.policy("Correct back-dated rates")
		_, stay = self.extend()
		ensure_user(charged.FIN, ["Finance"])
		billing.set_pin(charged.FIN, "4321")
		switch("manager_resign", 1)
		from kamra.authz import verify_supervisor
		frappe.set_user(charged.FIN)  # nosemgrep: frappe-setuser -- test fixture
		with patch("kamra.authz.verify_supervisor", wraps=verify_supervisor) as verify:
			api.correct_charged_nights(stay.name, reason="Tariff", pin="4321")
		self.assertEqual(verify.call_args.kwargs.get("amount", 0), 0)

	def test_resign(self):
		self.policy("Correct back-dated rates")
		_, stay = self.extend()
		ensure_user(charged.FIN, ["Finance"])
		switch("manager_resign", 1)
		frappe.set_user(charged.FIN)  # nosemgrep: frappe-setuser -- test fixture
		with self.assertRaises(frappe.ValidationError):
			api.correct_charged_nights(stay.name, reason="Tariff")
		switch("manager_resign", 0)
		with eve(), self.assertRaises(frappe.PermissionError):
			api.correct_charged_nights(stay.name, reason="Tariff")
		with self.assertRaises(frappe.ValidationError):
			api.correct_charged_nights(stay.name)
		before = waivers()
		api.correct_charged_nights(stay.name, reason="Tariff")
		self.assertEqual(waivers(), before + 1)


class ExistingWaivers(AuditTestCase):
	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import make_property, make_room, make_room_type
		self.at(TODAY, "kamra.api", "kamra.folio", "kamra.business_date")
		make_property(PROP_A, business_date=TODAY, currency="KWD")
		self.standard = make_room_type(PROP_A, "STD", base_price=100)
		suite = make_room_type(PROP_A, "STE", base_price=160)
		self.source = make_room(PROP_A, self.standard, "101")
		self.destination = make_room(PROP_A, suite, "201")

	def test_confirmed_keep_rate_move(self):
		stay = make_reservation(PROP_A, self.standard, TODAY, d(2), room=self.source, auto_price=1)
		frappe.db.set_value("Property", PROP_A, "complimentary_upgrade_approval", 0)
		api.move_reservation(stay.name, self.destination, rate_mode="source")
		self.assertEqual(stay.reload().room, self.destination)

	def test_comp_upgrade_policy(self):
		stay = make_reservation(PROP_A, self.standard, TODAY, d(2), status="Checked In", room=self.source, auto_price=1)
		def move():
			return api.move_room(stay.name, self.destination, upgrade_type="Complimentary", reason="Guest recovery")
		frappe.db.set_value("Property", PROP_A, "complimentary_upgrade_approval", 1)
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			move()
		frappe.db.set_value("Property", PROP_A, "complimentary_upgrade_approval", 0)
		preview = api.room_move_preview(stay.name, self.destination, upgrade_type="Complimentary")
		self.assertTrue(preview["approval_waived_by_policy"])
		self.assertEqual(preview["policy_state"], "pin_bypassed_by_property_policy")
		with eve(), self.assertRaises(frappe.PermissionError):
			move()
		before = waivers()
		move()
		self.assertEqual(waivers(), before + 1)

	def early_arrival(self, waiver_approval):
		frappe.db.set_value("Property", PROP_A, dict(early_checkin_cutoff="08:00:00",
			early_checkin_fee_type="Fixed", early_checkin_fee_value=5, checkin_time="14:00:00",
			early_checkin_waiver_approval=waiver_approval))
		return make_reservation(PROP_A, self.standard, TODAY, d(1), room=self.source)

	def test_early_checkin_policy(self):
		stay = self.early_arrival(waiver_approval=1)
		def waive():
			return api.check_in(stay.name, waive_early_checkin_reason="Guest recovery")
		with patch.object(checkin, "property_local_now", return_value=datetime(2031, 3, 12, 10)):
			from kamra.authz import verify_supervisor
			with patch("kamra.authz.verify_supervisor", wraps=verify_supervisor) as verify:
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
					waive()
			self.assertEqual(verify.call_args.kwargs.get("amount"), 5.0)
			frappe.db.set_value("Property", PROP_A, "early_checkin_waiver_approval", 0)
			with eve():
				self.assertTrue(checkin.early_checkin_fee(stay)["waiver_approval_required"])
				with self.assertRaises(frappe.PermissionError):
					waive()
			before = waivers()
			waive()
			self.assertEqual(waivers(), before + 1)

	def test_front_desk_waives_early_fee_above_floor_cap_when_approval_is_off(self):
		stay = self.early_arrival(waiver_approval=0)
		clerk = ensure_user("fdq.checkin@test.local", ["Front Desk"])
		frappe.set_user(clerk)  # nosemgrep: frappe-setuser -- test fixture
		with (
			patch.object(checkin, "property_local_now", return_value=datetime(2031, 3, 12, 10)),
			patch("kamra.authz.floor_override_max_amount", return_value=1),
		):
			with self.subTest("fee preview"):
				fee = checkin.early_checkin_fee(stay)
				self.assertEqual(fee["amount"], 5.0)
				self.assertFalse(fee["waiver_approval_required"])
			with self.subTest("check-in"):
				before = waivers()
				api.check_in(stay.name, waive_early_checkin_reason="Guest recovery")
				self.assertEqual(stay.reload().status, "Checked In")
				self.assertEqual(waivers(), before + 1)


class RestrictionWaivers(AuditTestCase):
	_make_hotel = restrictions.RestrictionsMatrixTestCase._make_hotel

	def test_restriction_previews_follow_pin_policy(self):
		from kamra import rates

		h = self._make_hotel()
		dates = (h.property, h.std, restrictions.day(4), restrictions.day(5))
		restrictions.bulk_set_restrictions(h.property, dates[2], dates[2], stop_sell=1)
		manager = ensure_user("fdq.revenue@test.local", ["Revenue Manager", "Front Desk"])
		clerk = ensure_user("fdq.desk@test.local", ["Front Desk"])
		billing.set_pin(manager)

		def check(required, waived, can_override):
			quote = api.get_quote(*dates, rate_plan=h.rate_plan)["restriction"]
			self.assertFalse(quote["allowed"])
			options = rates.rate_options(*dates)
			for source, preview in (("quote", quote), ("rate options", options)):
				with self.subTest(source=source, user=frappe.session.user, required=required, waived=waived):
					self.assertIs(preview.get("needs_supervisor"), required)
					self.assertIs(preview["can_override_restrictions"], can_override)
					self.assertIs(preview["approval_waived_by_policy"], waived)
					self.assertEqual(preview["policy_state"], "pin_bypassed_by_property_policy" if waived else None)
					self.assertEqual(preview["supervisors"], preview["restriction_supervisors"])
					if required and frappe.session.user != manager:
						self.assertIn(manager, [person["user"] for person in preview["supervisors"]])
					elif not required:
						self.assertEqual(preview["supervisors"], [])

		settings.write_kv(h.property, "approval_pin_restrictions", 1)
		settings.clear_cache(h.property)
		frappe.set_user(clerk)  # nosemgrep: frappe-setuser -- test fixture
		with patch("kamra.authz.supervisors_for") as supervisors:
			evaluation = restrictions.evaluate_stay_restrictions(*dates, rate_plan=h.rate_plan)
		self.assertFalse(evaluation["allowed"])
		with self.subTest("no supervisor query during stay evaluation"):
			supervisors.assert_not_called()
		with self.subTest("no supervisor data in stay evaluation"):
			self.assertNotIn("supervisors", evaluation)
		check(required=True, waived=False, can_override=False)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		settings.write_kv(h.property, "approval_pin_restrictions", 0)
		settings.clear_cache(h.property)
		frappe.set_user(clerk)  # nosemgrep: frappe-setuser -- test fixture
		check(required=False, waived=True, can_override=True)
		with eve():
			check(required=True, waived=False, can_override=False)
		frappe.set_user(manager)  # nosemgrep: frappe-setuser -- test fixture
		check(required=False, waived=False, can_override=True)
		with eve():
			check(required=True, waived=False, can_override=False)

	def test_reviewed_override(self):
		h = self._make_hotel()
		day = restrictions.day
		restrictions.bulk_set_restrictions(h.property, day(4), day(4), stop_sell=1)
		args = dict(property=h.property, room_type=h.std, check_in_date=day(4), check_out_date=day(5),
		            rate_plan=h.rate_plan, guest_name="Authorized stay", phone="+12025550130",
		            restriction_override_reason="Revenue release")
		with self.assertRaises(restrictions.StayRestrictionError):
			api.create_booking(**args)
		args["restriction_override_violations"] = [{"code": "stop_sell", "date": day(4)}]
		clerk = ensure_user("fdq.restrictions@test.local", ["Front Desk"])
		settings.write_kv(h.property, "approval_pin_restrictions", 1)
		settings.clear_cache(h.property)
		frappe.set_user(clerk)  # nosemgrep: frappe-setuser -- test fixture
		with self.assertRaises(frappe.PermissionError):
			api.create_booking(**args)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		settings.write_kv(h.property, "approval_pin_restrictions", 0)
		settings.clear_cache(h.property)
		before = waivers(h.property)
		with eve(), self.assertRaises(frappe.PermissionError):
			api.create_booking(**args)
		api.create_booking(**args)
		self.assertEqual(waivers(h.property), before)
		frappe.set_user(clerk)  # nosemgrep: frappe-setuser -- test fixture
		with self.assertRaises(restrictions.StayRestrictionError):
			api.create_booking(**{**args, "restriction_override_reason": ""})
		with eve(), self.assertRaises(frappe.PermissionError):
			api.create_booking(**args)
		api.create_booking(**{**args, "guest_name": "Desk override", "phone": "+12025550131"})
		self.assertEqual(waivers(h.property), before + 1)
