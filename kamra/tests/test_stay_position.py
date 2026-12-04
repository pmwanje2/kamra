"""Financial position through a two-night stay in Uganda shillings."""

from unittest.mock import patch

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
		self.assert_stage("in_house", 0, -800000, 0, 459536)
		folio.post_room_night(self.stay, TODAY)
		self.assert_stage("in_house", 629768, -170232, 0, 459536)
		self.pay(459536, "Payment")
		self.assert_stage("in_house", 629768, -629768, 459536, 0)
		folio.post_remaining_nights(self.stay)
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
		with patch.object(folio, "post_remaining_nights", side_effect=RuntimeError("posting failed")):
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
