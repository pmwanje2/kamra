"""Financial summary shown to the desk during check-in."""
from unittest.mock import patch

import frappe

from kamra import api, folio
from kamra.checkin import _billing
from kamra.tests.audit_fixtures import (
	PROP_A, TODAY, AuditTestCase, d, make_property, make_reservation, make_room, make_room_type,
)


class TestCheckinStayPosition(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, country="Uganda", currency="UGX", business_date=TODAY,
		              rates_include_tax=1, gst_rate_low=18, gst_rate_high=18)
		room_type = make_room_type(PROP_A, "K6", base_price=579768)
		self.stay = make_reservation(PROP_A, room_type, TODAY, d(2), auto_price=1,
		                             room=make_room(PROP_A, room_type, "101"))
		self.stay.append("fixed_charges", {
			"description": "Airport transfer", "frequency": "On Departure", "qty": 1,
			"currency": "UGX", "unit_price": 100000, "booked_tax_rate": 0,
			"booked_at_checkout": 1, "active": 1,
		}).db_insert()
		self.bill = folio.open_folio(self.stay)

	def pay(self, amount, kind="Advance"):
		api.add_folio_payment(self.bill, "Cash", amount, kind=kind)

	def summary(self):
		return _billing(self.stay.reload())

	def test_confirmed_includes_booked_transfer(self):
		self.pay(800000)
		billing = self.summary()
		self.assertEqual(
			[billing[k] for k in ("stay_total", "advance_paid", "balance_due", "credit", "projection_unavailable")],
			[1259536, 800000, 459536, 0, 0],
		)

	def test_overpayment(self):
		self.pay(1300000)
		billing = self.summary()
		self.assertEqual((billing["balance_due"], billing["credit"]), (0, 40464))

	def test_ota_prepaid(self):
		self.stay.db_set("source", "OTA")
		self.stay.db_set("is_pay_at_hotel", 0)
		billing = self.summary()
		self.assertEqual(billing["payer"], "OTA prepaid")
		self.assertEqual(billing["balance_due"], 0)

	def test_security_hold_does_not_reduce_due(self):
		self.pay(800000)
		self.pay(100000, "Security Deposit")
		billing = self.summary()
		self.assertEqual((billing["advance_paid"], billing["balance_due"]), (800000, 459536))

	def test_in_house_projection_unavailable(self):
		self.pay(800000)
		frappe.db.set_value("Reservation", self.stay.name, "status", "Checked In")
		with patch.object(folio, "post_remaining_nights", side_effect=ValueError("projection failed")):
			billing = self.summary()
		self.assertEqual((billing["projection_unavailable"], billing["balance_due"]), (1, 459536))

	def test_final_balance_for_ended_and_departed_stays(self):
		self.pay(800000)
		for status in ("Cancelled", "No Show", "Checked Out"):
			with self.subTest(status=status):
				frappe.db.set_value("Reservation", self.stay.name, "status", status)
				billing = self.summary()
				self.assertEqual((billing["stay_total"], billing["balance_due"], billing["credit"]), (0, 0, 800000))
