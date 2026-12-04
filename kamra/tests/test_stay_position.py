"""Financial position through a two-night stay in Uganda shillings."""

from unittest.mock import patch
from uuid import uuid4

import frappe

from kamra import api, folio
from kamra.authz import act_as
from kamra.tests.audit_fixtures import (
	PROP_A, PROP_B, TODAY, AuditTestCase, d, ensure_user, make_property,
	make_reservation, make_room, make_room_type,
)


class TestStayPosition(AuditTestCase):
	def setUp(self):
		super().setUp()
		from kamra import stay_position
		self.position = stay_position.stay_position
		self.endpoint = stay_position.get_stay_position
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, country="Uganda", currency="UGX", business_date=TODAY,
		              rates_include_tax=1, gst_rate_low=18, gst_rate_high=18)
		rt = make_room_type(PROP_A, "K1", base_price=629768)
		self.stay = make_reservation(PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"),
		                             auto_price=1)
		self.bill = folio.open_folio(self.stay)

	def pay(self, amount, kind):
		api.add_folio_payment(self.bill, "Cash", amount, kind=kind)

	def check_in(self):
		self.stay.reload()
		self.stay.status = "Checked In"
		self.stay.save()

	def assert_stage(self, phase, posted, balance, payment, due):
		position = self.position(self.stay.name)
		for field, expected in {
			"phase": phase, "total_cost_of_stay": 1259536, "deposits_received": 800000,
			"payments_received": payment, "received": 800000 + payment, "security_deposit_held": 0,
			"posted_charges": posted, "posted_balance": balance, "estimated_balance_due": due,
			"credit": 0, "projection_unavailable": 0,
		}.items():
			with self.subTest(field=field, phase=phase, posted=posted, payment=payment):
				self.assertEqual(position[field], expected)

	def test_five_stage_lifecycle(self):
		self.pay(800000, "Advance")
		self.assert_stage("pre_arrival", 0, None, 0, 459536)
		self.check_in()
		self.assertEqual(self.position(self.stay.name)["unposted_nights"], 2)
		self.assert_stage("in_house", 0, -800000, 0, 459536)
		folio.post_room_night(self.stay, TODAY)
		self.assertEqual(self.position(self.stay.name)["unposted_nights"], 1)
		self.assert_stage("in_house", 629768, -170232, 0, 459536)
		self.pay(459536, "Payment")
		self.assert_stage("in_house", 629768, -629768, 459536, 0)
		folio.post_remaining_nights(self.stay)
		self.assertEqual(self.position(self.stay.name)["unposted_nights"], 0)
		frappe.db.set_value("Reservation", self.stay.name, "status", "Checked Out")
		self.assert_stage("departed", 1259536, 0, 459536, 0)

	def test_overpayment(self):
		self.pay(1300000, "Advance")
		position = self.position(self.stay.name)
		self.assertEqual(position["credit"], 40464)
		self.assertEqual(position["estimated_balance_due"], 0)

	def test_security_hold_and_linked_refunds(self):
		self.pay(800000, "Advance")
		self.pay(100000, "Security Deposit")
		position = self.position(self.stay.name)
		self.assertEqual(position["received"], 800000)
		self.assertEqual(position["security_deposit_held"], 100000)
		self.assertEqual(position["estimated_balance_due"], 459536)
		self.pay(50000, "Payment")
		bill = frappe.get_doc("Folio", self.bill)
		returns = {"Advance": 200000, "Security Deposit": 40000, "Payment": 10000}
		for row in list(bill.payments):
			bill.append("payments", {"mode": "Cash", "posting_date": TODAY, "payment_kind": "Refund",
			                         "amount": -returns[row.payment_kind], "refund_of": row.name}).db_insert()
		position = self.position(self.stay.name)
		self.assertEqual(position["deposits_received"], 600000)
		self.assertEqual(position["payments_received"], 40000)
		self.assertEqual(position["security_deposit_held"], 60000)
		self.assertEqual(position["received"], 640000)

	def test_projection_exception(self):
		self.check_in()
		with patch.object(folio, "post_remaining_nights", side_effect=RuntimeError("projection failed")):
			position = self.position(self.stay.name)
		self.assertEqual(position["projection_unavailable"], 1)
		self.assertEqual(position["total_cost_of_stay"], 1259536)

	def test_projection_leaves_no_rows_even_on_posting_failure(self):
		self.check_in()
		count = frappe.db.count("Folio Charge")
		self.assertEqual(self.position(self.stay.name)["total_cost_of_stay"], 1259536)
		self.assertEqual(frappe.db.count("Folio Charge"), count)
		logs = frappe.db.count("Error Log")
		# Checkout deduplicates logs by reservation, day and exception class.
		posting_error = type(f"PostingError_{uuid4().hex}", (RuntimeError,), {})
		with patch.object(folio, "post_remaining_nights", side_effect=posting_error("posting failed")):
			position = self.position(self.stay.name)
		self.assertEqual(position["projection_unavailable"], 1)
		self.assertEqual(position["total_cost_of_stay"], 1259536)
		self.assertEqual(frappe.db.count("Folio Charge"), count)
		self.assertEqual(frappe.db.count("Error Log"), logs)

	def test_role_denied(self):
		user = ensure_user("bill-k1-housekeeping@example.com", ["Housekeeping"])
		with act_as(user), self.assertRaises(frappe.PermissionError):
			self.endpoint(self.stay.name)

	def test_property_scope(self):
		make_property(PROP_B)
		user = ensure_user("bill-k1-desk@example.com", ["Front Desk"])
		frappe.get_doc({"doctype": "User Permission", "user": user, "allow": "Property",
		                "for_value": PROP_B, "apply_to_all_doctypes": 1}).insert(ignore_permissions=True)
		frappe.clear_cache(user=user)
		with act_as(user), self.assertRaises(frappe.PermissionError):
			self.endpoint(self.stay.name)

	def test_company_window_payment_excluded(self):
		self.pay(800000, "Advance")
		company = folio.split_folio(self.stay.name, "Company")
		api.add_folio_payment(company, "Cash", 300000)
		position = self.position(self.stay.name)
		self.assertEqual(position["received"], 800000)
		self.assertEqual(position["estimated_balance_due"], 459536)

	def test_cancelled_with_deposit(self):
		self.pay(800000, "Advance")
		frappe.db.set_value("Reservation", self.stay.name, "status", "Cancelled")
		position = self.position(self.stay.name)
		self.assertEqual(position["phase"], "ended")
		self.assertEqual(position["total_cost_of_stay"], 0)
		self.assertEqual(position["credit"], 800000)
		self.assertEqual(position["estimated_balance_due"], 0)

	def test_no_show_with_posted_night(self):
		self.pay(800000, "Advance")
		folio.post_room_night(self.stay, TODAY)
		frappe.db.set_value("Reservation", self.stay.name, "status", "No Show")
		position = self.position(self.stay.name)
		self.assertEqual(position["phase"], "ended")
		self.assertEqual(position["posted_charges"], 629768)
		self.assertEqual(position["total_cost_of_stay"], 629768)
		self.assertEqual(position["credit"], 170232)
		self.assertEqual(position["estimated_balance_due"], 0)

	def test_booked_extra_in_estimate_and_projection_fallback(self):
		self.pay(800000, "Advance")
		self.stay.append("fixed_charges", {
			"description": "Airport transfer", "frequency": "On Departure", "qty": 1,
			"currency": "UGX", "unit_price": 100000, "booked_tax_rate": 0,
			"booked_at_checkout": 1, "active": 1,
		}).db_insert()
		for status in ("Confirmed", "Checked In"):
			frappe.db.set_value("Reservation", self.stay.name, "status", status)
			with self.subTest(status=status), patch.object(folio, "post_remaining_nights", side_effect=ValueError):
				position = self.position(self.stay.name)
				self.assertEqual(position["total_cost_of_stay"], 1359536)
				self.assertEqual(position["estimated_balance_due"], 559536)
				self.assertEqual(position["projection_unavailable"], int(status == "Checked In"))

	def test_projection_restores_logger_and_discards_callee_log(self):
		self.check_in()
		original = frappe.log_error
		title = f"Stay projection test {uuid4().hex}"
		def posting_failure(res):
			frappe.log_error(title=title, message="Dry run failed", reference_doctype="Reservation",
			                 reference_name=res.name)
			raise ValueError("posting failed")

		try:
			with patch.object(folio, "post_remaining_nights", side_effect=posting_failure):
				position = self.position(self.stay.name)
			self.assertEqual(position["projection_unavailable"], 1)
			self.assertIs(frappe.log_error, original)
			self.assertFalse(frappe.db.exists("Error Log", {"method": title}))
		finally:
			frappe.db.delete("Error Log", {"method": title})

	def test_departed_uses_credit_adjusted_guest_settlement(self):
		self.pay(800000, "Advance")
		self.check_in()
		folio.post_remaining_nights(self.stay)
		frappe.db.set_value("Reservation", self.stay.name, "status", "Checked Out")
		# On a bridged site the guest sums apply credit notes to the signed due.
		sums = api._guest_folio_sums([self.stay.name])
		self.assertEqual(sums[self.stay.name].due, 459536)
		sums[self.stay.name].due -= 500000
		with patch.object(api, "_guest_folio_sums", return_value=sums):
			position = self.position(self.stay.name)
		self.assertEqual(position["posted_balance"], -40464)
		self.assertEqual(position["credit"], 40464)
		self.assertEqual(position["estimated_balance_due"], 0)
