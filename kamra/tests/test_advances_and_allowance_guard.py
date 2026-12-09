"""Earned allowance limits and migrated guest advances on live folios."""
import frappe

from kamra import api, golive
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)
from kamra.tests.test_billing_approvals_split import set_setting


class TestGuestAdvances(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at()
		make_property(PROP_A, business_date=TODAY)
		set_setting(PROP_A, "use_cashier_tills", 0)
		set_setting(PROP_A, "allowance_approval", "Off")
		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "201")
		self.stay = make_reservation(PROP_A, rt, TODAY, d(3), status="Checked In", room=room)
		self.folio = guest_folio(self.stay.name)

	def charges(self):
		for date in (TODAY, d(1)):
			api.add_folio_charge(self.folio, "Laundry", "Laundry", 100, gst_rate=0)
			name = frappe.get_doc("Folio", self.folio).charges[-1].name
			frappe.db.set_value("Folio Charge", name, "stay_date", date)

	def test_future_service_cannot_be_written_off_even_at_zero_balance(self):
		self.charges()
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
			api.post_allowance(self.folio, 200, "Guest recovery")

	def test_total_active_allowances_can_equal_earned_amount(self):
		self.charges()
		api.post_allowance(self.folio, 100, "Guest recovery")
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
			api.post_allowance(self.folio, 1, "Guest recovery")

	def test_in_house_deposit_moves_once(self):
		csv = ("Type,Reservation,Amount,Mode,Evidence\n"
		       f"Deposit,{self.stay.name},80,Prior-system advance,receipt-201\n")
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 1)
		first = golive.run_opening(PROP_A, csv)
		self.assertEqual(first["errors"], [])
		self.assertEqual(first["posted"]["deposit"], 1)
		self.assertEqual(golive.run_opening(PROP_A, csv)["already_posted"], 1)
		rows = frappe.get_doc("Folio", self.folio).payments
		self.assertEqual([(r.reference, r.mode) for r in rows],
		                 [("opening-deposit:" + self.stay.name, "Prior-system advance")])
		entries = frappe.get_all("Folio Ledger Entry", filters={"source_name": rows[0].name},
		                         fields=["ledger", "credit", "debit"])
		self.assertCountEqual([(e.ledger, e.credit, e.debit) for e in entries],
		                      [("Deposit", 80, 0), ("Deposit", 0, 80), ("Guest", 80, 0)])
