from unittest.mock import patch

from kamra.tests.rate_matrix_harness import Doc
from kamra.tests.test_multicurrency_discounts import MultiCurrencyDiscountHarness

STAY = ("Tankhill", "Tankhill-STD", "2026-12-01", "2026-12-02")


class GroupTariffContextTests(MultiCurrencyDiscountHarness):
	def resolve(self, **context):
		self.pricing.contract_rate(*STAY[:2], "BB-USD", *STAY[2:], 2, 0, **context)
		return self.tariff_forms()[-1]

	def test_explicit_group(self):
		form = self.resolve(group_booking="GRP-001")
		self.assertEqual(form["group_booking"], "GRP-001")
		self.assertNotIn("reservation", form)

	def test_reservation_fallback(self):
		form = self.resolve(reservation="RES-001")
		self.assertEqual(form["reservation"], "RES-001")
		self.assertNotIn("group_booking", form)

	def test_unspecified_context_is_absent(self):
		form = self.resolve()
		self.assertNotIn("reservation", form)
		self.assertNotIn("group_booking", form)

	def test_get_quote_checks_and_prices_with_context(self):
		with (
			patch.object(self.api, "comp_rate_governance", return_value=None),
			patch.object(self.pricing, "tax_basis", return_value=None),
		):
			self.api.get_quote(*STAY, rate_plan="BB-USD", group_booking="GRP-001", reservation="RES-001")
		self.assertEqual(
			[(f.get("group_booking"), f.get("reservation")) for f in self.tariff_forms()],
			[("GRP-001", "RES-001")] * 2,
		)

	def test_reservation_prices_with_its_group_and_name(self):
		doc = self.make_res("RES-001", is_new=True, group_booking="GRP-001", agreed_rate=0)
		doc.capture_contract_tariff()
		form = self.tariff_forms()[-1]
		self.assertEqual((form.get("group_booking"), form.get("reservation")), ("GRP-001", "RES-001"))

	def test_group_quotation_prices_its_block(self):
		self.add(
			"Group Booking",
			"GRP-001",
			property=STAY[0],
			check_in_date=STAY[2],
			check_out_date=STAY[3],
			rate_plan="BB-USD",
			blocks=[Doc(room_type=STAY[1], rooms_blocked=1, block_rate=0)],
		)
		with (
			patch("kamra.localization.pack_for") as pack_for,
			patch.object(self.api, "_quotation_header", return_value={}),
		):
			pack_for.return_value.calculate_room_tax.return_value = 0
			self.api.group_quotation("GRP-001")
		self.assertEqual(self.tariff_forms()[-1].get("group_booking"), "GRP-001")

	def block_quote(self, *, rate=3600, source_state="Approved", policy="Fixed at Block", group="GRP-001"):
		self.rate("USD", 3600, "2026-11-24").workflow_state = source_state
		self.rate("USD", 3900, "2026-12-01").workflow_state = "Approved"
		self.tariffs["BB-USD"] = self.tariff(
			nightly=100, fx_rate=rate, fx_date="2026-11-24", agreed_rate=100 * rate
		)
		if policy:
			self.tariffs["BB-USD"]["fx_lock_policy"] = policy
		with patch.object(self.pricing, "workflow_state_field", return_value="workflow_state"):
			return self.pricing.contract_rate(*STAY[:2], "BB-USD", *STAY[2:], 2, 0, group_booking=group)

	def test_block_rate_uses_approved_fx_on_its_source_date(self):
		agreed, tariff = self.block_quote()
		self.assertEqual((agreed, tariff["fx_rate"], tariff["fx_date"]), (360000, 3600, "2026-11-24"))

	def test_group_rate_plan_lock_when_resolver_omits_policy(self):
		self.docs["Rate Plan", "BB-USD"].fx_lock_policy = "Fixed at Block"
		agreed, tariff = self.block_quote(policy=None)
		self.assertEqual((agreed, tariff["fx_date"]), (360000, "2026-11-24"))

	def test_no_group_context_keeps_posting_date_validation(self):
		with self.assertRaises(self.pricing.PostingFXRefused):
			self.block_quote(group=None)

	def test_block_rate_refuses_tampered_fx(self):
		with self.assertRaises(self.pricing.PostingFXRefused):
			self.block_quote(rate=3599)

	def test_block_rate_refuses_unapproved_source(self):
		with self.assertRaises(self.pricing.PostingFXRefused):
			self.block_quote(source_state="Pending")

	def test_group_quote_without_block_lock_still_requires_current_fx(self):
		with self.assertRaises(self.pricing.PostingFXRefused):
			self.block_quote(policy="Fixed at Reservation")

	def test_quote_and_booking_refuse_hand_priced_night_at_block_rate(self):
		self.roles = ["Hotel Admin"]
		prices = dict(group_booking="GRP-001", night_prices=[{"date": STAY[2], "price": 50}])

		def block_rate(group, room_type):
			return 100 if (group, room_type) == ("GRP-001", STAY[1]) else 0

		with (
			patch("kamra.group_blocks.group_rate", side_effect=block_rate),
			patch.object(self.api, "comp_rate_governance", return_value=None),
			patch.object(self.pricing, "tax_basis", return_value=None),
		):
			with self.assertRaisesRegex(self.frappe.ValidationError, "the group's block rate") as booking:
				self.api.create_booking(*STAY, guest_name="Group guest", room="101", **prices)
			with self.assertRaisesRegex(self.frappe.ValidationError, "the group's block rate") as quote:
				self.api.get_quote(*STAY, **prices)
		self.assertEqual(str(booking.exception), str(quote.exception))
