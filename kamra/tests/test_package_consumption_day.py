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
		with self.assertRaises(frappe.ValidationError):
			self.consume(1, 1)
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


class TestSameDayReconciliation(AuditTestCase):
	properties = (PROP,)

	def plan(self, code, amount, *, day="Same Day", basis="Per Adult Night", extra=()):
		return frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": code, "label": code,
			"package_elements": [{"element_name": code, "allowance_basis": basis,
				"transaction_code": "1400", "unit_allowance": amount, "consumption_day": day,
				"included_in_rate": 1}, *extra],
		}).insert()

	def stay(self, nights=1, adults=2, **plan_kwargs):
		self.at(TODAY)
		make_property(PROP, business_date=d(0))
		rt = make_room_type(PROP, base_price=200)
		ensure_default_transaction_codes()
		self.cp = self.plan("CP", 10, **plan_kwargs)
		self.res = make_reservation(PROP, rt, d(0), d(nights), status="Checked In",
			room=make_room(PROP, rt, "201"), adults=adults, meal_plan=self.cp.name)

	def rows(self, day=0):
		return frappe.get_all("Reservation Package Allowance",
			filters={"reservation": self.res.name, "business_date": d(day)},
			fields=["name", "meal_plan", "allocated_amount", "consumed_amount", "overage_amount",
				"breakage_amount", "status", "idempotency_key", "consumed_refs"])

	def consume(self, day, amount):
		return packages.consume_package_allowance(self.res.name, transaction_code="1400",
			business_date=d(day), amount=amount, source_ref=f"outlet-{day}-{amount}")["absorbed"]

	def ledger(self, row, code):
		entries = frappe.get_all("Folio Ledger Entry", filters={"source_name": row.name,
			"ledger": "Package", "transaction_code": code}, fields=["credit", "debit"])
		return sum(entry.credit - entry.debit for entry in entries)

	def assert_sold(self, row, amount):
		self.assertEqual(frappe.db.get_value("Folio Charge", {"idempotency_key": row.idempotency_key}, "amount"), amount)
		self.assertEqual(row.allocated_amount, amount)
		self.assertEqual(self.ledger(row, "1400"), row.breakage_amount)
		self.assertEqual(self.ledger(row, "1410"), -row.breakage_amount)

	def assert_void(self, row):
		self.assertEqual((row.status, row.allocated_amount, row.breakage_amount), ("Voided", 0, 0))
		self.assertEqual((self.ledger(row, "1400"), self.ledger(row, "1410")), (0, 0))
		self.assertFalse(frappe.db.exists("Folio Charge", {"idempotency_key": row.idempotency_key}))

	def test_audit_reconciles_occupancy_increase(self):
		self.stay()
		self.assertEqual(self.consume(0, 20), 20)
		# Simulate a desk/import update which bypasses document hooks: posting is authoritative.
		self.res.db_set("adults", 3)
		folio.run_night_audit(PROP, d(0))
		row, = self.rows()
		self.assertEqual((row.consumed_amount, row.breakage_amount), (20, 10))
		self.assert_sold(row, 30)
		folio.post_room_night(self.res.reload(), d(0))
		self.assert_sold(self.rows()[0], 30)

	def test_decrease_preserves_redeemed_credit_at_sale(self):
		self.stay(adults=3)
		self.assertEqual(self.consume(0, 25), 25)
		self.res.db_set("adults", 2)
		folio.run_night_audit(PROP, d(0))
		row, = self.rows()
		self.assert_sold(row, 25)
		self.assertEqual((row.consumed_amount, row.overage_amount, row.breakage_amount), (25, 0, 0))
		self.assertIn("outlet-0-25", row.consumed_refs)
		self.assertEqual(frappe.db.count("Folio Charge", {"reservation": self.res.name,
			"transaction_code": "1400", "amount": 5}), 0)

	def test_plan_switch_replaces_live_entitlement(self):
		self.stay()
		self.res.meal_plan = self.plan("MAP", 15).name
		self.res.save()
		self.assertEqual(self.consume(0, 24), 24)
		folio.run_night_audit(PROP, d(0))
		rows = {r.meal_plan: r for r in self.rows()}
		self.assert_void(rows[self.cp.name])
		new = rows[self.res.meal_plan]
		self.assertEqual((new.consumed_amount, new.breakage_amount), (24, 6))
		self.assert_sold(new, 30)

	def shorten(self, spent):
		from kamra.checkout import apply_early_departure

		self.stay(nights=3)
		folio.run_night_audit(PROP, d(0))
		self.at(d(1))
		if spent:
			self.assertEqual(self.consume(1, spent), spent)
		apply_early_departure(self.res.name, "Leaving today", fee="None")
		row, = self.rows(1)
		self.assert_void(row)
		self.assertEqual(row.overage_amount, spent)
		if spent:
			self.assertEqual(frappe.db.count("Folio Charge", {"reservation": self.res.name,
				"transaction_code": "1400", "amount": spent}), 1)
		self.assertEqual(self.consume(1, 1), 0)
		packages.settle_package_breakage(self.res.name)
		self.assert_void(self.rows(1)[0])

	def test_shortened_unsold_night(self):
		self.shorten(0)

	def test_shortened_partly_consumed_night(self):
		self.shorten(8)

	def test_no_departure_day_rollover(self):
		self.stay()
		folio.run_night_audit(PROP, d(0))
		self.assertEqual(self.rows(1), [])
		self.assertEqual(self.consume(1, 5), 0)

	def test_mixed_checkin_opens_both_elements(self):
		self.stay(extra=[{"element_name": "Default meal", "transaction_code": "1400",
			"unit_allowance": 5, "consumption_day": "Default"}])
		self.assertEqual(len(self.rows()), 2)

	def test_default_cutoff_is_strict(self):
		self.stay(nights=3, day="Default")
		folio.post_room_night(self.res, d(0))
		self.assertEqual(packages.expire_daily_allowances(self.res, d(0))["count"], 0)
		self.assertEqual(packages.expire_daily_allowances(self.res, d(1))["count"], 1)

	def test_oldest_default_night_first(self):
		self.stay(nights=3, day="Default")
		folio.post_room_night(self.res, d(0))
		folio.post_room_night(self.res, d(1))
		self.assertEqual(self.consume(1, 8), 8)
		self.assertEqual([self.rows(day)[0].consumed_amount for day in (0, 1)], [8, 0])

	def test_posted_room_excludes_new_meal_plan(self):
		self.stay(day="Default")
		folio.post_room_night(self.res, d(0))
		self.res.db_set("meal_plan", self.plan("MAP", 15).name)
		folio.provision_same_day_allowances(self.res, d(0))
		self.assertEqual([r.meal_plan for r in self.rows()], [self.cp.name])

	def test_shared_holiday_does_not_provision(self):
		self.stay(day="Default")
		element = {"element_name": "Lunch", "transaction_code": "1400", "consumption_day": "Same Day",
			"allowance_basis": "Per Room Night", "unit_allowance": 10}
		pkg = frappe.get_doc({"doctype": "Holiday Package", "property": PROP, "package_name": "Shared lunch",
			"room_type": self.res.room_type, "start_date": d(0), "end_date": d(1),
			"package_nights": 1, "price_2_pax": 200, "elements": [element]}).insert()
		self.res.db_set("share_group_id", "UT-SHARED")
		with patch("kamra.packages.reservation_package_id", return_value=pkg.name):
			folio.provision_same_day_allowances(self.res, d(0))
		self.assert_void(self.rows()[0])

	def test_checkout_discards_unsold_night_without_amend_hook(self):
		self.stay(nights=3)
		folio.run_night_audit(PROP, d(0))
		self.res.db_set({"check_out_date": d(1), "status": "Checked Out"})
		folio.post_remaining_nights(self.res)
		self.assert_void(self.rows(1)[0])

	def test_reversed_arrival_withdraws_provision(self):
		from kamra.api import reverse_check_in

		self.stay()
		reverse_check_in(self.res.name, "Wrong guest")
		self.assert_void(self.rows()[0])

	def test_provision_is_not_eligible_for_manual_breakage(self):
		self.stay()
		self.assertEqual(packages.settle_package_breakage(self.res.name, d(0))["settled_count"], 0)
		self.assertEqual(self.consume(0, 7), 7)

	def test_audit_voids_the_old_plan_after_an_imported_plan_change(self):
		self.stay()
		old, = self.rows()
		replacement = self.plan("MAP", 15)
		frappe.db.set_value("Reservation", self.res.name, "meal_plan", replacement.name)

		folio.run_night_audit(PROP, d(0))
		rows = {row.meal_plan: row for row in self.rows()}
		self.assertEqual(rows[self.cp.name].name, old.name)
		self.assert_void(rows[self.cp.name])
		self.assertFalse(frappe.db.exists("Folio Ledger Entry", {
			"source_name": old.name, "ledger": "Package", "transaction_code": "1410",
		}))
		self.assert_sold(rows[replacement.name], 30)

	def test_first_redemption_opens_a_new_same_day_entitlement(self):
		self.stay(day="Default")
		self.cp.package_elements[0].consumption_day = "Same Day"
		self.cp.save()
		self.assertEqual(len(self.rows()), 1)

		self.assertEqual(self.consume(0, 8), 8)
		row, = self.rows()
		self.assertEqual((row.allocated_amount, row.consumed_amount), (20, 8))

	def test_day_use_guest_can_redeem_on_the_stay_date(self):
		self.stay(nights=0)
		self.assertTrue(self.res.is_day_use)
		self.assertEqual(self.res.check_in_date, self.res.check_out_date)
		self.assertEqual(self.consume(0, 8), 8)
		row, = self.rows()
		self.assertEqual(row.consumed_amount, 8)

	def test_decrease_to_the_redeemed_amount_leaves_the_row_consumed(self):
		self.stay(adults=3)
		self.assertEqual(self.consume(0, 20), 20)
		self.res.db_set("adults", 2)

		folio.run_night_audit(PROP, d(0))
		row, = self.rows()
		self.assertEqual((row.status, row.consumed_amount, row.breakage_amount), ("Consumed", 20, 0))
		self.assert_sold(row, 20)

	def test_fixed_per_stay_sale_reconciles_the_original_provision(self):
		self.stay(nights=2, basis="Fixed Per Stay")
		original, = self.rows()
		self.assertEqual(original.allocated_amount, 10)
		self.cp.package_elements[0].unit_allowance = 18
		self.cp.save()

		folio.run_night_audit(PROP, d(0))
		row, = self.rows()
		self.assertEqual(row.name, original.name)
		self.assert_sold(row, 18)
		self.assertEqual(row.breakage_amount, 18)
		self.assertEqual(self.rows(1), [])

	def test_sale_syncs_the_changed_element_and_consumption_window(self):
		self.stay()
		original, = self.rows()
		self.cp.package_elements[0].update({
			"element_name": "Breakfast credit", "element_type": "F&B Allowance",
			"transaction_code": "2000", "charge_type": "Food & Beverage",
			"consumption_day": "Next Day", "included_in_rate": 0,
		})
		self.cp.save()

		folio.run_night_audit(PROP, d(0))
		row = frappe.get_doc("Reservation Package Allowance", original.name)
		self.assertEqual((row.element_name, row.element_type, row.transaction_code, row.charge_type),
			("Breakfast credit", "F&B Allowance", "2000", "Food & Beverage"))
		self.assertEqual((row.included_in_rate, row.consumption_day, str(row.consumption_date)),
			(0, "Next Day", d(1)))
		redeemed = packages.consume_package_allowance(self.res.name, transaction_code="2000",
			business_date=d(1), amount=8)
		self.assertEqual(redeemed["absorbed"], 8)

	def test_next_day_row_provisioned_at_check_in(self):
		self.stay(day="Next Day")
		row, = self.rows()
		self.assertEqual((row.allocated_amount, row.status), (20, "Open"))
		self.assertFalse(frappe.db.exists("Folio Charge", {"idempotency_key": row.idempotency_key}))

	def test_next_day_row_provisioned_at_bd_roll_before_posting(self):
		self.stay(nights=3, day="Next Day")
		folio.run_night_audit(PROP, d(0))
		row, = self.rows(1)
		self.assertEqual(row.status, "Open")
		self.assertFalse(frappe.db.exists("Folio Charge", {"idempotency_key": row.idempotency_key}))

	def test_late_audit_breakfast_consumes_night_n_row(self):
		self.stay(nights=2, day="Next Day")
		from datetime import datetime
		with patch("kamra.no_show.property_now", return_value=datetime.fromisoformat(d(1) + "T07:30:00")):
			result = packages.consume_package_allowance(self.res.name, transaction_code="1400", amount=8)
		self.assertEqual(result["absorbed"], 8)
		self.assertEqual(self.rows()[0].consumed_amount, 8)
		self.assertFalse(self.rows(1))

	def test_valid_until_per_consumption_day(self):
		self.stay(nights=3, extra=[{"element_name": day, "transaction_code": "1400",
			"unit_allowance": 5, "consumption_day": day} for day in ("Next Day", "Default")])
		def expiries():
			return {day: str(end) for day, end in frappe.get_all("Reservation Package Allowance",
				filters={"reservation": self.res.name}, fields=["consumption_day", "valid_until"], as_list=True)}
		self.assertEqual(expiries(), {"Same Day": d(0), "Default": d(1), "Next Day": d(1)})
		with patch("kamra.packages._carries_forward_within_stay", return_value=True):
			for row in self.rows():
				doc = frappe.get_doc("Reservation Package Allowance", row.name)
				doc.valid_until = None
				doc.save()
			self.assertEqual(set(expiries().values()), {d(3)})

	def test_night_posting_adjusts_provisional_row_no_duplicate(self):
		self.stay(day="Next Day")
		provision, = self.rows()
		self.res.db_set("adults", 3)
		for _ in range(2):
			folio.post_room_night(self.res, d(0))
			row, = self.rows()
			self.assertEqual((row.name, row.allocated_amount), (provision.name, 30))
			self.assertEqual(frappe.db.count("Folio Charge", {"idempotency_key": row.idempotency_key}), 1)

	def test_unsold_provisional_rows_void_on_early_checkout_all_elements(self):
		from kamra.checkout import apply_early_departure
		self.stay(nights=3, extra=[{"element_name": day, "transaction_code": "1400",
			"unit_allowance": 5, "consumption_day": day} for day in ("Next Day", "Default")])
		folio.run_night_audit(PROP, d(0))
		self.at(d(1))
		apply_early_departure(self.res.name, "Leaving today", fee="None")
		self.assertEqual(len(self.rows(1)), 3)
		for row in self.rows(1):
			self.assert_void(row)

	def test_audit_settles_rows_with_valid_until_on_or_before_closing_bd(self):
		self.stay(nights=4, day="Default")
		for day in (0, 1, 2):
			folio.post_room_night(self.res, d(day))
			frappe.db.set_value("Reservation Package Allowance", self.rows(day)[0].name, "valid_until", d(day))
		self.assertEqual(packages.expire_daily_allowances(self.res, d(1))["count"], 2)
		self.assertEqual([self.rows(day)[0].status for day in (0, 1, 2)], ["Settled", "Settled", "Open"])

	def test_earliest_expiry_first(self):
		self.stay(nights=3, day="Default")
		for day in (0, 1):
			folio.post_room_night(self.res, d(day))
		# The newer bucket expires first despite its later business date.
		frappe.db.set_value("Reservation Package Allowance", self.rows(0)[0].name, "valid_until", d(2))
		frappe.db.set_value("Reservation Package Allowance", self.rows(1)[0].name, "valid_until", d(1))
		self.assertEqual(self.consume(1, 25), 25)
		self.assertEqual([self.rows(day)[0].consumed_amount for day in (0, 1)], [5, 20])

	def test_guest_count_reduction_never_below_consumed(self):
		self.stay(nights=2, adults=3)
		self.assertEqual(self.consume(0, 25), 25)
		self.res.adults = 2
		self.res.save()
		row, = self.rows()
		self.assertEqual((row.allocated_amount, row.consumed_amount, row.overage_amount), (25, 25, 0))

	def test_advance_posting_splits_nights_when_element_exists(self):
		from kamra.ledger import force_advance_bill
		self.stay(nights=2, day="Next Day")
		force_advance_bill(self.res.name, "entire")
		for day in (0, 1):
			row, = self.rows(day)
			self.assertEqual(row.allocated_amount, 20)
			self.assertEqual(frappe.db.get_value("Folio Charge", {"idempotency_key": row.idempotency_key}, "amount"), 20)

	def test_backfill_valid_until_patch_idempotent(self):
		from kamra.patches.v48.backfill_allowance_valid_until import execute
		self.stay(day="Next Day")
		row, = self.rows()
		frappe.db.set_value("Reservation Package Allowance", row.name, "valid_until", None)
		execute()
		self.assertEqual(str(frappe.db.get_value("Reservation Package Allowance", row.name, "valid_until")), d(1))
		frappe.db.set_value("Reservation Package Allowance", row.name, "valid_until", d(2))
		execute()
		self.assertEqual(str(frappe.db.get_value("Reservation Package Allowance", row.name, "valid_until")), d(2))

	def test_capped_split_keeps_redeemed_credit_after_guest_reduction(self):
		self.stay(nights=2, extra=[{"element_name": "Spa", "allowance_basis": "Per Room Night",
			"transaction_code": "3100", "unit_allowance": 200, "included_in_rate": 1}])
		self.cp.package_elements[0].unit_allowance = 75
		self.cp.save()
		self.assertEqual(self.consume(0, 85.71), 85.71)
		self.res.adults = 1
		self.res.save()
		folio.post_room_night(self.res, d(0))
		row = frappe.get_doc("Reservation Package Allowance",
			{"reservation": self.res.name, "transaction_code": "1400", "business_date": d(0)})
		self.assertEqual((row.allocated_amount, row.consumed_amount, row.overage_amount), (85.71, 85.71, 0))
		self.assertEqual(frappe.db.get_value("Folio Charge", {"idempotency_key": row.idempotency_key}, "amount"), 85.71)
		self.assertFalse(frappe.db.exists("Folio Charge", {"reservation": self.res.name,
			"description": ("like", "%Over package allowance%")}))

	def test_pos_open_business_date_matches_implicit_late_breakfast(self):
		from datetime import datetime
		self.stay(nights=2, day="Next Day")
		with patch("kamra.no_show.property_now", return_value=datetime.fromisoformat(d(1) + "T07:30:00")):
			for dates in ({}, {"business_date": d(0)}):
				used = packages.consume_package_allowance(self.res.name, transaction_code="1400", amount=8, **dates)
				self.assertEqual((used["absorbed"], used["guest_overage"]), (8, 0))
		self.assertEqual(self.rows()[0].consumed_amount, 16)

	def test_keyless_renamed_source_reuses_allowance(self):
		self.stay()
		before, = self.rows()
		frappe.db.set_value("Reservation Package Allowance", before.name, "idempotency_key", None)
		self.cp.package_elements[0].element_name = "Buffet breakfast"
		self.cp.save()
		folio.provision_allowances(self.res, d(0))
		after, = self.rows()
		self.assertEqual((after.name, after.idempotency_key), (before.name, before.idempotency_key))
		self.assertEqual(frappe.db.get_value("Reservation Package Allowance", after.name, "element_name"),
			"Buffet breakfast")

	def test_terminal_stay_cannot_redeem_or_charge_an_overage(self):
		from kamra.ledger import force_advance_bill
		self.stay(nights=2)
		force_advance_bill(self.res.name, "entire")
		charges = frappe.db.count("Folio Charge", {"reservation": self.res.name})
		for status in ("Cancelled", "No Show"):
			with self.subTest(status=status):
				self.res.db_set("status", status)
				with self.assertRaises(frappe.ValidationError):
					self.consume(0, 25)
				self.assertEqual(self.rows()[0].consumed_amount, 0)
				self.assertEqual(frappe.db.count("Folio Charge", {"reservation": self.res.name}), charges)

	def test_amendment_on_arrival_ahead_of_business_date(self):
		self.stay(nights=2)
		frappe.db.set_value("Property", PROP, "business_date", d(-1))
		before, = self.rows()
		self.res.adults = 1
		self.res.save()
		after, = self.rows()
		self.assertEqual((after.name, after.allocated_amount), (before.name, 10))

	def test_outlet_return_after_provisional_transfer_to_guest(self):
		from kamra.checkout import apply_early_departure

		self.stay(nights=3)
		folio.run_night_audit(PROP, d(0))
		self.at(d(1))
		row, = self.rows(1)
		for ref, amount in [("breakfast-A", 5), ("breakfast-B", 3)]:
			packages.apply_outlet_redemption(self.res.name, [{"row": row.name, "amount": amount}], ref, d(1), "Cafe")
		apply_early_departure(self.res.name, "Leaving today", fee="None")

		def guest_net():
			return sum(frappe.get_all("Folio Charge", filters={"reservation": self.res.name,
				"transaction_code": "1400", "stay_date": ("is", "not set")}, pluck="amount"))

		before = guest_net()
		for _attempt in range(2):
			packages.reverse_outlet_redemption("breakfast-A")
		self.assertEqual(guest_net(), before - 5)
		self.assert_void(self.rows(1)[0])
		self.assertEqual(self.rows(1)[0].overage_amount, 3)

	def transferred_cafe_charge(self):
		from kamra.checkout import apply_early_departure

		self.stay(nights=3, extra=[{
			"element_name": "Cafe", "element_type": "F&B Allowance", "transaction_code": "2000",
			"charge_type": "Food & Beverage", "unit_allowance": 10, "consumption_day": "Same Day",
		}])
		folio.run_night_audit(PROP, d(0))
		self.at(d(1))
		row = frappe.db.get_value("Reservation Package Allowance",
			{"reservation": self.res.name, "element_name": "Cafe", "business_date": d(1)}, "name")
		src = frappe.db.get_value("Folio", {"reservation": self.res.name, "window_no": 1})
		other = folio.open_window(self.res.name)
		baseline = self.window_balances(src, other)
		packages.apply_outlet_redemption(self.res.name, [{"row": row, "amount": 8}], "cafe-sale", d(1), "Cafe")
		apply_early_departure(self.res.name, "Leaving today", fee="None")
		charge = frappe.db.get_value("Folio Charge", {"parent": src, "idempotency_key": ("like", "pkgover:%")})
		self.assertIsNotNone(charge)
		self.assertEqual(self.window_balances(src, other), (baseline[0] + 8, 0))
		return src, other, charge, baseline

	def window_balances(self, *windows):
		return tuple(frappe.db.get_value("Folio", name, "balance") for name in windows)

	def test_return_split_overage_credits_both_live_windows_once(self):
		src, other, charge, baseline = self.transferred_cafe_charge()
		folio.split_charge(src, charge, other, amount=3)
		self.assertEqual(self.window_balances(src, other), (baseline[0] + 5, 3))
		for _attempt in range(2):
			result = packages.reverse_outlet_redemption("cafe-sale")
			self.assertEqual(result["allocations"][0]["amount"], 8)
			self.assertEqual(self.window_balances(src, other), baseline)

	def test_return_moved_overage_credits_current_window_once(self):
		src, other, charge, baseline = self.transferred_cafe_charge()
		folio.transfer_charges(src, [charge], other)
		self.assertEqual(self.window_balances(src, other), (baseline[0], 8))
		for _attempt in range(2):
			result = packages.reverse_outlet_redemption("cafe-sale")
			self.assertEqual(result["allocations"][0]["amount"], 8)
			self.assertEqual(self.window_balances(src, other), baseline)

	def test_return_voided_overage_refuses_without_recording_credit(self):
		src, other, charge, baseline = self.transferred_cafe_charge()
		folio.void_charge(src, charge, "Wrong outlet charge")
		for _attempt in range(2):
			with self.assertRaises(frappe.ValidationError):
				packages.reverse_outlet_redemption("cafe-sale")
			self.assertEqual(self.window_balances(src, other), baseline)
			sale = frappe.get_doc("Outlet Package Redemption", {"source_ref": "cafe-sale"})
			self.assertFalse(sale.returns)
			history, = frappe.parse_json(sale.transfers).values()
			self.assertEqual(float(history[0]["credited"]), 0)
