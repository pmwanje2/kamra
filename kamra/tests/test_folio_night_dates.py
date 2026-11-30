"""Accounting and service dates for nights posted before departure."""
import frappe

from kamra import api, folio
from kamra.room_statistics import posted_rooms
from kamra.tests.audit_fixtures import (
	PROP_A, AuditTestCase, make_property, make_reservation, make_room, make_room_type,
)


BUSINESS_DAY = "2026-11-26"
FUTURE_NIGHT = "2026-11-30"


class TestFolioNightDates(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(FUTURE_NIGHT)
		make_property(PROP_A, business_date=BUSINESS_DAY, room_levy_per_night=10)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "101")

	def reservation(self, **fields):
		return make_reservation(PROP_A, self.rt, BUSINESS_DAY, "2026-12-01",
		                        status="Checked In", room=self.room, **fields)

	def rows(self, res):
		return frappe.get_all("Folio Charge", filters={"reservation": res.name},
		                      fields=["charge_type", "posting_date", "stay_date", "idempotency_key"])

	def test_future_nightly_lines_and_checkout_retry(self):
		meal = frappe.get_doc({"doctype": "Meal Plan", "property": PROP_A, "code": "CP",
		                       "label": "Breakfast", "price_per_adult": 20}).insert()
		res = self.reservation(meal_plan=meal.name)
		res.over_capacity_charge = 15
		self.assertTrue(folio.post_room_night(res, FUTURE_NIGHT))
		rows = self.rows(res)
		self.assertCountEqual([r.charge_type for r in rows], ["Room", "Room Levy", "Extra Guests", "Meal Plan"])
		self.assertEqual({(str(r.posting_date), str(r.stay_date)) for r in rows}, {(BUSINESS_DAY, FUTURE_NIGHT)})
		charged = [n["date"] for n in api.reservation_detail(res.name)["night_rates"] if n["charged"]]
		self.assertEqual(charged, [FUTURE_NIGHT])
		booked = posted_rooms(PROP_A, BUSINESS_DAY, BUSINESS_DAY)
		stayed = posted_rooms(PROP_A, FUTURE_NIGHT, FUTURE_NIGHT)
		self.assertEqual((booked["rooms_sold"], stayed["rooms_sold"]), (0, 1))
		self.assertGreater(booked["room_revenue"], 0)
		self.assertEqual(stayed["room_revenue"], 0)
		self.assertFalse(folio.post_room_night(res, FUTURE_NIGHT))
		self.assertEqual(folio.post_remaining_nights(res), 4)
		self.assertEqual(folio.post_remaining_nights(res), 0)
		self.assertEqual(len(self.rows(res)), 20)
		self.assertIn(FUTURE_NIGHT, folio.charged_nights(res.name))

	def test_current_night_and_legacy_retry(self):
		res = self.reservation()
		folio.post_room_night(res, BUSINESS_DAY)
		rows = self.rows(res)
		self.assertEqual({(str(r.posting_date), str(r.stay_date)) for r in rows}, {(BUSINESS_DAY, BUSINESS_DAY)})
		frappe.db.sql("UPDATE `tabFolio Charge` SET stay_date=NULL WHERE reservation=%s", res.name)
		self.assertFalse(folio.post_room_night(res, BUSINESS_DAY))
		self.assertEqual(len(self.rows(res)), len(rows))

	def test_future_package_split(self):
		frappe.get_doc({"doctype": "Holiday Package", "property": PROP_A, "package_name": "Breakfast stay",
		                "room_type": self.rt, "start_date": BUSINESS_DAY, "end_date": FUTURE_NIGHT,
		                "package_nights": 5, "price_2_pax": 5000,
		                "elements": [{"element_name": "Breakfast", "element_type": "Meal",
		                              "transaction_code": "1100", "charge_type": "Meal Plan",
		                              "allowance_basis": "Per Room Night", "unit_allowance": 20,
		                              "posting_rhythm": "Every Night", "included_in_rate": 1}]}).insert()
		res = self.reservation()
		folio.post_room_night(res, FUTURE_NIGHT)
		rows = [r for r in self.rows(res) if (r.idempotency_key or "").startswith("pkg:")]
		self.assertCountEqual([r.charge_type for r in rows], ["Room", "Meal Plan"])
		self.assertEqual({(str(r.posting_date), str(r.stay_date)) for r in rows}, {(BUSINESS_DAY, FUTURE_NIGHT)})
		self.assertFalse(folio.post_room_night(res, FUTURE_NIGHT))
