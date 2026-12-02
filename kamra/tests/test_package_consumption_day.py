from unittest.mock import patch

import frappe

from kamra import folio, packages
from kamra.ledger import ensure_default_transaction_codes
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Forecast Next Day"


class TestPackageConsumptionDay(AuditTestCase):
	properties = (PROP,)

	def stay(self, nights=1, day="Next Day"):
		self.at(TODAY)
		make_property(PROP, business_date=d(0))
		rt = make_room_type(PROP, base_price=200)
		ensure_default_transaction_codes()
		plan = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Breakfast",
			"package_elements": [{"element_name": "Breakfast", "element_type": "Meal",
				"transaction_code": "1400", "allowance_basis": "Per Room Night",
				"unit_allowance": 20, "included_in_rate": 1, **({"consumption_day": day} if day else {})}],
		}).insert()
		self.res = make_reservation(PROP, rt, d(0), d(nights), status="Checked In",
			room=make_room(PROP, rt, "101"), meal_plan=plan.name)

	def row(self):
		return frappe.get_doc("Reservation Package Allowance",
			{"reservation": self.res.name, "business_date": d(0)})

	def test_schema(self):
		field = frappe.get_meta("Package Element").get_field("consumption_day")
		self.assertIsNotNone(field)
		self.assertEqual((field.fieldtype, field.default, field.options), ("Select", "Default", "Default\nSame Day\nNext Day"))

	def consume(self, day, amount):
		return packages.consume_package_allowance(self.res.name, transaction_code="1400",
			business_date=d(day), amount=amount)["absorbed"]

	def assert_settled(self, consumed):
		row = self.row()
		self.assertEqual((row.status, row.consumed_amount, row.breakage_amount), ("Settled", consumed, 20-consumed))
		entries = frappe.get_all("Folio Ledger Entry", filters={"ledger": "Package", "source_name": row.name},
			fields=["debit", "credit"])
		self.assertEqual((sum(r.debit for r in entries), sum(r.credit for r in entries)), (20, 20))

	def test_next_day_audits(self):
		self.stay(nights=3)
		folio.post_room_night(self.res, d(0))
		self.assertEqual(self.consume(0, 3), 0)
		folio.run_night_audit(PROP, d(0))
		row = self.row()
		self.assertEqual((row.status, row.consumption_day, str(row.consumption_date)), ("Open", "Next Day", d(1)))
		self.at(d(1))
		folio.run_night_audit(PROP, d(1))
		self.assert_settled(0)

	def departure(self, consumed):
		self.stay()
		folio.run_night_audit(PROP, d(0))
		if consumed:
			self.assertEqual(self.consume(1, consumed), consumed)
		self.res.db_set("status", "Checked Out")
		folio.post_remaining_nights(self.res)
		self.assert_settled(consumed)

	def test_departure_after_breakfast(self):
		self.departure(8)

	def test_departure_without_breakfast(self):
		self.departure(0)

	def test_same_day_closes_at_audit(self):
		self.stay(nights=2, day="Same Day")
		row = self.row()
		self.assertFalse(frappe.db.exists("Folio Charge", {"reservation": self.res.name}))
		self.assertEqual(self.consume(0, 7), 7)
		folio.run_night_audit(PROP, d(0))
		self.assert_settled(7)
		self.assertEqual(self.row().name, row.name)
		self.assertEqual(self.consume(1, 11), 11)
		self.assertEqual(frappe.db.count("Reservation Package Allowance", {"reservation": self.res.name}), 2)

	@patch("kamra.packages._carries_forward_within_stay", return_value=True)
	def test_carry_forward_starts_next_morning(self, _policy):
		self.stay(nights=3)
		folio.post_room_night(self.res, d(0))
		self.assertEqual(self.consume(0, 5), 0)
		folio.run_night_audit(PROP, d(0))
		self.at(d(1))
		folio.run_night_audit(PROP, d(1))
		self.assertEqual(self.window(), (d(1), d(3)))
		self.assertEqual(self.consume(2, 8), 8)
		self.assertEqual(self.row().consumed_amount, 8)

	def test_same_day_departure_closes_future_allowance(self):
		self.stay()
		folio.post_room_night(self.res, d(0))
		self.res.db_set({"check_out_date": d(0), "is_day_use": 1, "status": "Checked Out"})
		folio.post_remaining_nights(self.res)
		self.assert_settled(0)

	def test_meal_plan_editor_round_trip(self):
		self.stay()
		data = packages.list_package_elements(meal_plan=self.res.meal_plan)
		self.assertEqual(data["elements"][0]["consumption_day"], "Next Day")
		data["elements"][0]["consumption_day"] = "Same Day"
		packages.save_package_elements(meal_plan=self.res.meal_plan, elements=data["elements"])
		reloaded = packages.list_package_elements(meal_plan=self.res.meal_plan)
		self.assertEqual(reloaded["elements"][0]["consumption_day"], "Same Day")

		self.assertEqual(reloaded["elements"][0]["name"], data["elements"][0]["name"])

	def test_holiday_editor_keeps_child_id(self):
		self.stay()
		pkg = frappe.get_doc({
			"doctype": "Holiday Package", "property": PROP, "package_name": "Lunch",
			"room_type": self.res.room_type, "start_date": d(0), "end_date": d(1),
			"package_nights": 1, "price_2_pax": 200,
			"elements": [{"element_name": "Lunch", "transaction_code": "1400", "unit_allowance": 10}],
		}).insert()
		row = pkg.elements[0]
		data = packages.list_package_elements(pkg.name)
		data["elements"][0]["consumption_day"] = "Same Day"
		packages.save_package_elements(pkg.name, data["elements"])
		saved = pkg.reload().elements[0]
		self.assertEqual((saved.name, saved.consumption_day), (row.name, "Same Day"))

	def window(self):
		row = packages.package_allowance_summary(self.res.name)["rows"][0]
		return tuple(str(row[key]) if row[key] else None for key in ("valid_from_date", "valid_to_date"))

	def test_default_survives_posting_audit(self):
		self.stay(day=None)
		folio.run_night_audit(PROP, d(0))
		self.assertEqual(self.window(), (d(0), d(1)))
		self.assertEqual(self.consume(1, 20), 20)

	def test_next_day_cutoff_and_departure_audit(self):
		self.stay()
		folio.run_night_audit(PROP, d(0))
		self.assertEqual(self.window(), (d(1), d(1)))
		self.assertEqual(packages.settle_package_breakage(self.res.name, d(0))["settled_count"], 0)
		self.at(d(1))
		folio.run_night_audit(PROP, mode="manual", acknowledge=["departures_due"], note="Confirmed departure")
		self.assert_settled(0)

	def test_day_use_has_no_next_day_window(self):
		self.stay()
		# Early departure makes this a same-business-date stay.
		folio.post_room_night(self.res, d(0))
		self.res.db_set({"check_out_date": d(0), "is_day_use": 1})
		self.assertEqual(self.window(), (None, None))
		folio.run_night_audit(PROP, mode="manual", acknowledge=["departures_due"], note="Confirmed departure")
		self.assert_settled(0)

	def test_checked_out_and_after_departure_refuse_absorption(self):
		self.stay()
		folio.run_night_audit(PROP, d(0))
		with patch("kamra.packages._carries_forward_within_stay", return_value=True):
			self.assertEqual(self.consume(2, 1), 0)
		self.res.db_set("status", "Checked Out")
		self.assertEqual(self.consume(1, 1), 0)
		self.assertEqual(self.row().consumed_amount, 0)

	def test_legacy_backfill_preserves_open_balance(self):
		from kamra.patches.v48.backfill_allowance_consumption_date import execute

		self.stay(nights=2)
		folio.run_night_audit(PROP, d(0))
		row = self.row()
		frappe.db.set_value(row.doctype, row.name, {"consumption_date": None, "consumption_day": None})
		execute()
		self.assertEqual(self.window(), (d(0), d(1)))
		self.assertEqual(self.consume(1, 8), 8)
		execute()
		self.assertEqual(self.window(), (d(0), d(1)))
		self.assertEqual(self.consume(1, 12), 12)

	def test_previously_backfilled_legacy_rows(self):
		from kamra.patches.v48.backfill_allowance_consumption_date import execute

		self.stay()
		folio.run_night_audit(PROP, d(0))
		row = self.row()
		# Simulate a pre-K2 allocation already stamped by the first backfill.
		frappe.db.set_value(row.doctype, row.name, {
			"creation": "2000-01-01", "consumption_day": "Same Day", "consumption_date": d(0),
		})
		frappe.db.set_value("Package Element", row.package_element, {
			"consumption_day": "Same Day", "modified": "2000-01-01",
		}, update_modified=False)
		execute()
		execute()
		self.assertEqual(frappe.db.get_value("Package Element", row.package_element, "consumption_day"), "Default")
		self.assertEqual(self.consume(1, 20), 20)
