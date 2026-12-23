"""Walk-ins and advance room charges while End of Day is pending."""
from datetime import datetime
from unittest.mock import patch

import frappe

from kamra import api, folio, ledger
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	charges,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

OPEN_DAY = "2026-12-01"
ARRIVAL = "2026-12-02"
DEPARTURE = "2026-12-03"


class TestAfterMidnightWalkIn(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(ARRIVAL, "kamra.api", "kamra.business_date", "kamra.folio")
		self.clock = self.enterContext(patch("kamra.no_show.property_now",
		                                   return_value=datetime(2026, 12, 2, 1, 30)))
		self.enterContext(patch("kamra.kamra.doctype.reservation.reservation.today", return_value=ARRIVAL))
		make_property(PROP_A, country="Uganda", currency="UGX", business_date=OPEN_DAY)
		self.rt = make_room_type(PROP_A, "JRS", base_price=410619, tax_percent=0)
		self.room = make_room(PROP_A, self.rt, "107")

	def early_arrival(self):
		res = make_reservation(PROP_A, self.rt, ARRIVAL, DEPARTURE, status="Checked In",
		                       room=self.room, auto_price=1)
		self.assertEqual([str(row.stay_date) for row in res.night_rates], [ARRIVAL])
		# The desk agrees the rate the way staff do, so the night is priced again
		# with the Uganda hotel tax carved out of what the guest pays.
		api.set_agreed_rate(res.name, 377861, "RATE-PROMO", confirm_price=1)
		return res.reload()

	def check_advance_bill(self, mode):
		res = self.early_arrival()
		bill = ledger.force_advance_bill(res.name, mode)
		posted = {kind: [(str(r.stay_date), str(r.posting_date), r.amount) for r in charges(res.name, kind)]
		          for kind in ("Room", "Room Levy")}
		self.assertEqual(posted, {"Room": [(ARRIVAL, OPEN_DAY, 375861)],
		                          "Room Levy": [(ARRIVAL, OPEN_DAY, 2000)]})
		# Before VAT the guest is charged the agreed rate, no more and no less.
		self.assertEqual(sum(r.amount for r in charges(res.name)), 377861)
		self.assertEqual(bill["nights_posted"], [ARRIVAL])

	def test_advance_bill_tonight(self):
		self.check_advance_bill("tonight")

	def test_advance_bill_entire(self):
		self.check_advance_bill("entire")

	def test_prearrival_room_charge(self):
		res = self.early_arrival()
		with self.assertRaises(frappe.ValidationError):
			folio.post_room_night(res, OPEN_DAY)
		self.assertEqual(charges(res.name, "Room"), [])

	def test_walk_in_overnight(self):
		booked = api.walk_in(PROP_A, self.rt, self.room, ARRIVAL, "Midnight guest",
		                     check_in_time="01:22", check_out_time="11:00")
		res = frappe.get_doc("Reservation", booked["reservation"])
		self.assertEqual((str(res.check_in_date), str(res.check_out_date), res.is_day_use, res.nights),
		                 (OPEN_DAY, ARRIVAL, 0, 1))

	def test_same_business_day_walk_in_is_day_use(self):
		booked = api.walk_in(PROP_A, self.rt, self.room, OPEN_DAY, "Day guest",
		                     check_in_time="01:22", check_out_time="11:00")
		res = frappe.get_doc("Reservation", booked["reservation"])
		self.assertEqual((str(res.check_in_date), str(res.check_out_date), res.is_day_use),
		                 (OPEN_DAY, OPEN_DAY, 1))

	def test_unset_business_date_uses_calendar_date(self):
		frappe.db.set_value("Property", PROP_A, "business_date", None)
		booked = api.walk_in(PROP_A, self.rt, self.room, DEPARTURE, "Calendar guest")
		res = frappe.get_doc("Reservation", booked["reservation"])
		self.assertEqual((str(res.check_in_date), res.nights), (ARRIVAL, 1))

	def test_regular_booking_still_rejects_past_arrival(self):
		with self.assertRaisesRegex(frappe.ValidationError, "already passed"):
			api.create_booking(PROP_A, self.rt, OPEN_DAY, ARRIVAL, "Backdated guest")

	def check_calendar_arrival(self, open_day, hour):
		self.clock.return_value = datetime(2026, 12, 2, hour)
		frappe.db.set_value("Property", PROP_A, "business_date", open_day)
		booked = api.walk_in(PROP_A, self.rt, self.room, DEPARTURE, "Late audit guest")
		res = frappe.get_doc("Reservation", booked["reservation"])
		self.assertEqual((str(res.check_in_date), res.nights), (ARRIVAL, 1))

	def test_multiple_missed_audits(self):
		self.check_calendar_arrival("2026-11-28", 1)

	def test_daytime_audit_hold(self):
		self.check_calendar_arrival(OPEN_DAY, 15)

	def test_six_am_ends_rollover_window(self):
		self.check_calendar_arrival(OPEN_DAY, 6)

	def test_stale_arrival_after_eod(self):
		frappe.db.set_value("Property", PROP_A, "business_date", ARRIVAL)
		with self.assertRaisesRegex(frappe.ValidationError, "(?i)refresh"):
			api.walk_in(PROP_A, self.rt, self.room, ARRIVAL, "Stale quote", check_in_date=OPEN_DAY)
		self.assertFalse(frappe.db.exists("Reservation", {"room": self.room}))

	def test_public_booking_cannot_backdate_with_walk_in_source(self):
		with self.assertRaisesRegex(frappe.ValidationError, "already passed"):
			api.create_booking(PROP_A, self.rt, OPEN_DAY, ARRIVAL, "Public booking", source="Walk-in")
