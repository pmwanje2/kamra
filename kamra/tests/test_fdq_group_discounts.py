from contextlib import contextmanager
from unittest.mock import patch

import frappe

from kamra import api
from kamra.ledger import ensure_default_reason_codes
from kamra.tests.audit_fixtures import AuditTestCase, TODAY, d, ensure_user, make_property, make_room, make_room_type
from kamra.tests.test_agreed_rate import DESK, GM, set_setting


def resolve_group_tariff(doc, method):
	# SiteOps Before Validate sets the agreed price without a contract snapshot.
	if doc.group_booking and doc.is_new():
		doc.agreed_rate = 800


class TestGroupDiscounts(AuditTestCase):
	properties = ("UT Group Discounts",)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		self.prop = make_property(self.properties[0], business_date=d(0))
		self.rt = make_room_type(self.prop, base_price=1000)
		self.rooms = [dict(room_type=self.rt, room=make_room(self.prop, self.rt, str(i))) for i in range(101, 104)]
		self.plan = frappe.get_doc(dict(doctype="Rate Plan", property=self.prop, code="BAR",
			rate_plan_name="Group tariff", modifier_type="Percent", modifier_value=0, discount_eligible=1)).insert().name
		ensure_default_reason_codes()
		ensure_user(DESK, ["Front Desk"])
		ensure_user(GM, ["Hotel Admin"])
		frappe.db.delete("Cashier PIN", {"name": GM})
		frappe.get_doc(dict(doctype="Cashier PIN", user=GM, pin="4321")).insert(ignore_permissions=True)
		set_setting(self.prop, "rate_override_limit_pct", 20)
		set_setting(self.prop, "approval_pin_rates", 1)

	def book(self, value=10, **kw):
		frappe.set_user(DESK)  # nosemgrep: frappe-setuser -- test persona
		try:
			return api.create_group_booking(property=self.prop, group_name="Discount group", guest_name="Group guest",
				check_in_date=d(1), check_out_date=d(3), rooms=self.rooms, rate_plan=self.plan,
				discount_type="Percent", discount_value=value, discount_reason="RATE-PROMO", **kw)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore

	def check_rooms(self, result, values):
		self.assertEqual(result["skipped"], [])
		self.assertEqual(len(result["created"]), len(values))
		for name, value in zip(result["created"], values, strict=True):
			doc = frappe.get_doc("Reservation", name)
			self.assertEqual((doc.discount_type, doc.discount_value, doc.discount_reason), ("Percent", value, "RATE-PROMO"))
			self.assertEqual([n.discount_amount for n in doc.night_rates], [10 * value] * 2)

	def test_booking_discount(self):
		self.check_rooms(self.book(20), [20, 20, 20])

	def test_row_override(self):
		self.rooms[1].update(discount_type="Percent", discount_value=15, discount_reason="RATE-PROMO")
		self.check_rooms(self.book(), [10, 15, 10])

	def test_shared_signoff(self):
		self.rooms[1].update(discount_type="Percent", discount_value=30, discount_reason="RATE-PROMO")
		with self.assertRaises(frappe.PermissionError):
			self.book()
		self.assertFalse(frappe.db.exists("Group Booking", {"property": self.prop}))
		self.check_rooms(self.book(25, supervisor=GM, supervisor_pin="4321"), [25, 30, 25])

	def test_waiver(self):
		set_setting(self.prop, "approval_pin_rates", 0)
		self.check_rooms(self.book(30), [30, 30, 30])

	def test_manager_reason(self):
		self.rooms[1].update(discount_type="Percent", discount_value=5, discount_reason="RATE-MGR")
		with self.assertRaises(frappe.PermissionError):
			self.book()

	def test_fixed_conflict(self):
		self.rooms[1].update(fixed_rate_amount=900)
		with self.assertRaisesRegex(frappe.ValidationError, "(?i)fixed rate.*discount|discount.*fixed rate"):
			self.book()

	def test_ineligible(self):
		frappe.db.set_value("Rate Plan", self.plan, "discount_eligible", 0)
		with self.assertRaisesRegex(frappe.ValidationError, "discount"):
			self.book()

	def test_group_waiver_cap(self):
		set_setting(self.prop, "approval_pin_rates", 0)
		with patch("kamra.authz.floor_override_max_amount", return_value=1000):
			with self.assertRaises(frappe.PermissionError):
				self.book(25)
		self.assertFalse(frappe.db.exists("Group Booking", {"property": self.prop}))

	def test_group_verifies_total_once(self):
		with patch.object(api, "_verify_discount_supervisor", wraps=api._verify_discount_supervisor) as verify:
			result = self.book(25, supervisor=GM, supervisor_pin="4321")
		self.assertEqual([call.kwargs["amount_home"] for call in verify.call_args_list], [1500])
		for name in result["created"]:
			self.assertTrue(frappe.db.exists("Agent Action Log", {
				"action_type": "reservation_discount", "reference_name": name, "approver": GM,
			}))

	def test_discount_pin_does_not_authorize_fixed_rate(self):
		self.rooms[1].update(discount_type=None, fixed_rate_amount=500,
		                     fixed_rate_reason_code="RATE-PROMO")
		with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
			self.book(25, supervisor=GM, supervisor_pin="4321")
		self.assertFalse(frappe.db.exists("Group Booking", {"property": self.prop}))

	@contextmanager
	def tariff_resolver(self):
		hooks = frappe.get_doc_hooks()
		events = hooks.get("Reservation", {})
		def tariff(method, **form):
			if method == "hospitality_tariffs.tariff_rate" and form["rate_plan"] == self.plan:
				return {"tariff": {"is_tariff": 1, "currency": "INR", "agreed_rate": 800,
				                   "nightly": 800, "fx_rate": 1, "fx_date": d(1)}}

		with patch.dict(hooks, Reservation={**events, "before_validate": [
				*events.get("before_validate", []), f"{__name__}.resolve_group_tariff"]}), patch(
				"kamra.erp_bridge.bridge_call", side_effect=tariff):
			yield

	def test_tariff_signoff_verifies_actual_cut_once(self):
		with self.tariff_resolver(), patch.object(api, "_verify_discount_supervisor",
				wraps=api._verify_discount_supervisor) as verify:
			result = self.book(10, supervisor=GM, supervisor_pin="4321")
		self.assertEqual([call.kwargs["amount_home"] for call in verify.call_args_list], [1680])
		self.assertEqual(len(result["created"]), 3)
		for name in result["created"]:
			doc = frappe.get_doc("Reservation", name)
			self.assertEqual(doc.agreed_rate, 800)
			self.assertFalse(doc.contract_tariff)
			self.assertTrue(frappe.db.exists("Agent Action Log", {
				"action_type": "reservation_discount", "reference_name": name, "approver": GM}))

	def test_tariff_needs_signoff_on_actual_cut(self):
		with self.tariff_resolver(), self.assertRaisesRegex(frappe.PermissionError, "28%.*manager's sign-off"):
			self.book(10)
		self.assertFalse(frappe.db.exists("Reservation", {"property": self.prop}))
		self.assertFalse(frappe.db.exists("Group Booking", {"property": self.prop}))

	def test_tariff_larger_discount(self):
		with self.tariff_resolver():
			result = self.book(25, supervisor=GM, supervisor_pin="4321")
		self.assertEqual(len(result["created"]), 3)

	def test_tariff_mixed_nightly_discount(self):
		self.rooms[0].update(discount_type=None)
		self.rooms[1].update(night_discounts=[dict(date=d(1), discount_type="Percent",
		                                          discount_value=25, discount_reason="RATE-PROMO")])
		with self.tariff_resolver():
			result = self.book(10, supervisor=GM, supervisor_pin="4321")
		self.assertEqual(len(result["created"]), 3)

	def test_agent_without_pin_needs_hotel_signoff(self):
		with patch("kamra.approval_policy.is_agent_origin", return_value=True):
			with self.assertRaisesRegex(frappe.PermissionError, "25%.*20%.*manager's sign-off.*hotel screen"):
				self.book(25)
			with self.assertRaisesRegex(frappe.PermissionError, "can't use a supervisor's PIN"):
				self.book(25, supervisor=GM, supervisor_pin="4321")

	def test_group_waiver_high_cap(self):
		set_setting(self.prop, "approval_pin_rates", 0)
		with patch("kamra.authz.floor_override_max_amount", return_value=2000):
			result = self.book(25)
		self.check_rooms(result, [25, 25, 25])
		for name in result["created"]:
			self.assertTrue(frappe.db.exists("Agent Action Log", {
				"action_type": "approval_waived_by_policy", "reference_name": name}))

	def test_wrong_pin_verified_once_and_rolled_back(self):
		with patch.object(api, "_verify_discount_supervisor", wraps=api._verify_discount_supervisor) as verify:
			with self.assertRaisesRegex(frappe.ValidationError, "Wrong cashier PIN") as refusal:
				self.book(25, supervisor=GM, supervisor_pin="9876")
		verify.assert_called_once()
		self.assertNotIn("9876", str(refusal.exception))
		self.assertFalse(frappe.db.exists("Reservation", {"property": self.prop}))

	def test_group_self_approval(self):
		with self.assertRaises(frappe.PermissionError):
			self.book(25, supervisor=DESK, supervisor_pin="4321")
		self.assertFalse(frappe.db.exists("Reservation", {"property": self.prop}))

	def test_duplicate_undiscounted_room_rolls_back_group(self):
		set_setting(self.prop, "approval_pin_rates", 0)
		self.rooms[-1].update(room=self.rooms[0]["room"], discount_type=None)
		with self.assertRaises(frappe.ValidationError):
			self.book(25)
		self.assertFalse(frappe.db.exists("Group Booking", {"property": self.prop}))
		self.assertFalse(frappe.db.exists("Reservation", {"property": self.prop}))
		self.assertFalse(frappe.db.exists("Agent Action Log", {
			"property": self.prop, "action_type": "approval_waived_by_policy"}))
