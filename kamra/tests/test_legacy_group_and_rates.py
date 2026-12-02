from unittest.mock import patch

from kamra.tests.test_multicurrency_discounts import MultiCurrencyDiscountHarness


class LegacyGroupAndRateTests(MultiCurrencyDiscountHarness):
	def test_full_cancel_of_empty_group_records_transition(self):
		self.add("Group Booking", "G", property="Tankhill", status="Confirmed")
		with (
			patch.object(self.api, "_group_rooms", return_value=[]),
			patch.object(self.frappe.db, "exists", return_value=False),
			patch.object(self.frappe.db, "set_value", create=True) as update,
		):
			result = self.api.group_cancel("G")
		self.assertEqual(result.get("group_cancelled"), 1)
		update.assert_called_once_with("Group Booking", "G", "status", "Cancelled")
		self.assertEqual([entry["reference_name"] for entry in self.action_logs], ["G"])

	def test_unlocked_night_honours_agreed_inclusive_rate(self):
		self.room_tax = 18
		self.docs["Property", "Tankhill"].rates_include_tax = 1
		res = self.make_res(agreed_rate=118, night_rates=[])
		with patch.object(self.folio, "_planned_nights", return_value={}):
			self.assertAlmostEqual(self.folio._nightly_room_rate(res, res.check_in_date), 100)

	def test_deleted_plan_without_agreed_rate_uses_room_card(self):
		res = self.make_res(agreed_rate=0, night_rates=[])
		card = self.folio._plan_free_night_rate(res, res.check_in_date)
		with patch.object(self.pricing, "plan_stay_nights", side_effect=self.frappe.DoesNotExistError):
			self.assertEqual(self.folio._nightly_room_rate(res, res.check_in_date), float(card))

	def test_missing_plan_preserves_complimentary_and_house_use(self):
		for category in ("Complimentary", "House Use"):
			with self.subTest(category=category):
				res = self.make_res(rate_category=category, agreed_rate=0, night_rates=[])
				with patch.object(self.pricing, "plan_stay_nights", side_effect=self.frappe.DoesNotExistError):
					self.assertEqual(self.folio._nightly_room_rate(res, res.check_in_date), 0)

	def test_missing_plan_logs_the_affected_stay_and_plan(self):
		res = self.make_res(agreed_rate=0, night_rates=[])
		with (
			patch.object(self.pricing, "plan_stay_nights", side_effect=self.frappe.DoesNotExistError),
			patch.object(self.frappe, "logger") as logger,
		):
			self.folio._nightly_room_rate(res, res.check_in_date)
		warning = logger.return_value.warning
		warning.assert_called_once()
		self.assertIn(res.name, str(warning.call_args))
		self.assertIn(res.rate_plan, str(warning.call_args))

	def test_group_lock_precedes_room_selection(self):
		self.add("Group Booking", "G", property="Tankhill", status="Confirmed")
		events = []
		def read(doctype, *args, **kwargs):
			if doctype == "Group Booking" and kwargs.get("for_update"):
				events.append("lock")
			return self.get_value(doctype, *args, **kwargs)
		with (
			patch.object(self.frappe.db, "get_value", side_effect=read),
			patch.object(self.api, "_group_rooms", side_effect=lambda *a, **k: events.append("rooms") or []),
			patch.object(self.frappe.db, "set_value", create=True),
		):
			self.api.group_cancel("G")
		self.assertEqual(events[:2], ["lock", "rooms"])

	def test_missing_comp_plan_with_stale_agreement_remains_free(self):
		res = self.make_res(rate_plan="Removed comp plan", rate_category="Complimentary",
		                    agreed_rate=118, night_rates=[])
		self.assertEqual(self.folio._nightly_room_rate(res, res.check_in_date), 0)

	def test_full_day_overstay_bills_the_agreed_inclusive_night(self):
		self.room_tax = 18
		self.docs["Property", "Tankhill"].rates_include_tax = 1
		res = self.make_res(is_day_use=1, agreed_rate=118, night_rates=[])
		with (
			patch("kamra.day_use.plan_billing", return_value={"billing_basis": "Hourly", "min_hours": 1, "block_hours": 3}),
			patch("kamra.day_use.overstay_rule", return_value="Full day"),
			patch("kamra.day_use.reservation_slot_hours", return_value=(8, 4)),
		):
			self.assertEqual(self.folio._day_use_room_charge(res, res.check_in_date)[:2], (100, 18))

	def test_missing_plan_warning_is_emitted_once_for_the_stays_agreed_nights(self):
		res = self.make_res(rate_plan="Removed agreement", agreed_rate=118, night_rates=[])
		with patch.object(self.frappe, "logger") as logger:
			for day in ("2026-12-01", "2026-12-02"):
				self.folio._nightly_room_rate(res, day)
		logger.return_value.warning.assert_called_once()
