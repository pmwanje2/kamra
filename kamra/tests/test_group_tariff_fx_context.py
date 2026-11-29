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
		with (patch.object(self.api, "comp_rate_governance", return_value=None),
		      patch.object(self.pricing, "tax_basis", return_value=None)):
			self.api.get_quote(*STAY, rate_plan="BB-USD", group_booking="GRP-001", reservation="RES-001")
		self.assertEqual([(f.get("group_booking"), f.get("reservation")) for f in self.tariff_forms()],
		                 [("GRP-001", "RES-001")] * 2)

	def test_reservation_prices_with_its_group_and_name(self):
		doc = self.make_res("RES-001", is_new=True, group_booking="GRP-001", agreed_rate=0)
		doc.capture_contract_tariff()
		form = self.tariff_forms()[-1]
		self.assertEqual((form.get("group_booking"), form.get("reservation")), ("GRP-001", "RES-001"))

	def test_group_quotation_prices_its_block(self):
		self.add("Group Booking", "GRP-001", property=STAY[0], check_in_date=STAY[2],
		         check_out_date=STAY[3], rate_plan="BB-USD",
		         blocks=[Doc(room_type=STAY[1], rooms_blocked=1, block_rate=0)])
		with (patch("kamra.localization.pack_for") as pack_for,
		      patch.object(self.api, "_quotation_header", return_value={})):
			pack_for.return_value.calculate_room_tax.return_value = 0
			self.api.group_quotation("GRP-001")
		self.assertEqual(self.tariff_forms()[-1].get("group_booking"), "GRP-001")
