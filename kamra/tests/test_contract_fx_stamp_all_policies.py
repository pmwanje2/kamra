"""Contract-priced room postings and actual tender on a foreign-currency folio."""

import json
import sys
from decimal import Decimal
from types import ModuleType
from unittest.mock import Mock, patch

from kamra.tests.rate_matrix_harness import Doc

from kamra.tests.test_rate_matrix_fx_remediation import ContractStayHarness


class ContractPostingTest(ContractStayHarness):
	def setUp(self):
		super().setUp()
		self.tariff = dict(currency="USD", property_currency="UGX", nightly=38,
		                  fx_rate=4198.45, fx_date="2026-12-01")
		self.res.contract_tariff = json.dumps({"tariff": self.tariff, "agreed_rate": 159541})
		self.res.agreed_rate = 159541
		self.res.night_rates[0].rate = 159541

	def room_posting(self):
		with patch.object(self.folio, "_charge_posted", return_value=False), \
				patch.object(self.folio, "_post_room_levy"), patch.object(self.folio, "_append_charge") as append:
			self.folio.post_room_night(self.res, "2026-12-01", folios={})
		room, = [call.args[3] for call in append.call_args_list if call.args[2] == "Room"]
		return room

	def assert_posting(self, policy):
		self.res.contract_tariff = json.dumps({"tariff": self.tariff, "fx_lock_policy": policy})
		room = self.room_posting()
		self.assertEqual((room.get("contract_currency"), room.get("contract_fx_rate"),
		                  str(room.get("contract_fx_date")), room.get("contract_fx_stale")),
		                 ("USD", 4198.45, "2026-12-01", 0))

	def test_fixed_at_reservation(self):
		self.assert_posting("Fixed at Reservation")

	def test_fixed_at_check_in(self):
		self.assert_posting("Fixed at Check In")

	def test_fixed_at_block(self):
		self.assert_posting("Fixed at Block")

	def test_actual_credit_uses_foreign_cash_received(self):
		payment = dict(currency="USD", amount=48 * 4210, fx_amount=48)
		shown = self.folio.reference_currency(self.res, grand_total=159541, balance=159541-payment["amount"],
		                                     charges=[dict(amount=159541)], payments=[payment])
		self.assertEqual(shown["grand_total_reference"], 38)
		self.assertEqual(shown["balance_reference"], -10)
		self.assertEqual(shown["paid_reference"], 48)

	def stamp_override(self):
		from kamra.fixed_rate import stamp

		stamp(self.res, dict(currency="USD", amount=38, basis="net", fx_rate=4210.5,
		                     fx_date="2026-12-02", fx_source="USD-UGX-2026-12-02", policy_state="Required",
		                     nightly=[dict(entry=159999, published=159541)]),
		      dict(tariff=self.tariff, published_agreed_rate=159541), "RATE", "Agreed with guest")
		self.res.night_rates[0].rate = self.res.agreed_rate

	def test_booking_time_override_stamps_its_own_rate(self):
		self.stamp_override()
		room = self.room_posting()
		self.assertEqual((room.get("contract_currency"), room.get("contract_fx_rate"), room.get("contract_fx_date")),
		                 ("USD", 4210.5, "2026-12-02"))

	def test_fixed_rate_on_current_date_keeps_the_booking_lock_and_label(self):
		self.docs["Rate Plan", "CORP"].fx_lock_policy = "Current Date"
		self.res.fixed_rate = 1
		room = self.room_posting()
		shown = self.folio.reference_currency(self.res, charges=[room], payments=[])
		self.assertEqual((room.get("contract_currency"), room.get("contract_fx_rate"), room.get("contract_fx_date"),
		                  shown.get("fx_lock_policy")), ("USD", 4198.45, "2026-12-01", "Fixed rate"))

	def test_shared_night_uses_the_leaders_locked_currency(self):
		# Only inventory and the independent split allocation are outside this posting test.
		module = ModuleType("kamra.kamra.doctype.reservation.reservation")
		module.is_entire_place = module.lock_property_for_inventory = Mock()
		with patch.dict(sys.modules, {module.__name__: module}), patch.object(
				sys.modules["kamra.localization"], "_minor_unit_for_currency", return_value=0, create=True):
			shares = self.load("kamra.shares")
		self.res.share_rate_mode = "Split Equal"
		member = Doc(name="RES-2", property=self.res.property)
		with patch.object(shares, "_night_charges", return_value=({}, {}, {}, {})):
			night = shares._price_night(member, "2026-12-01", [self.res, member], {}, False, False, False)
		self.assertEqual(night["fx"], dict(contract_currency="USD", contract_fx_rate=4198.45,
		                                   contract_fx_date="2026-12-01", contract_fx_stale=0))

	def fixed_charge(self):
		fixed = self.load("kamra.fixed_charges")
		self.rate("USD", 4300, "2026-12-01")
		self.records["Reservation Fixed Charge"] = [Doc(name="FC1", parent=self.res.name, parenttype="Reservation",
			parentfield="fixed_charges", active=1, frequency="Daily", currency="USD", unit_price=10,
			start_date="2026-12-01", end_date="2026-12-02")]
		self.frappe.db.set_value = Mock()
		doc = Mock()
		with patch.object(fixed, "_resolve_window_folio", return_value="F"), patch.object(
				fixed, "_charge_key_standing", return_value=False), patch.object(fixed, "home_currency", return_value="UGX"), patch.object(
				fixed, "minor_unit", return_value=Decimal(1)):
			fixed.post_fixed_charges_for_date(self.res, "2026-12-01", folios={"F": doc})
		return doc.append.call_args.args[1]

	def test_fixed_charge_locked_at_block(self):
		self.res.contract_tariff = dict(tariff=self.tariff, fx_lock_policy="Fixed at Block")
		row = self.fixed_charge()
		self.assertEqual((row["contract_fx_rate"], row["amount"]), (4198.45, 41985))

	def test_fixed_charge_uses_booking_override(self):
		self.stamp_override()
		row = self.fixed_charge()
		self.assertEqual((row["contract_fx_rate"], row["amount"]), (4210.5, 42105))

	def summary(self, payments, balance):
		return self.folio.reference_currency(self.res, grand_total=159541, balance=balance,
		                                     charges=[dict(amount=159541)], payments=payments)

	def test_small_home_credit_is_settled_with_fx_drift(self):
		shown = self.summary([dict(currency="USD", fx_amount=37.90, amount=159559)], -18)
		self.assertEqual((shown["balance_reference"], shown.get("fx_rate_diff_reference")), (0, 0.10))

	def test_exact_mixed_tender_settlement(self):
		shown = self.summary([dict(currency="USD", fx_amount=20, amount=84200), dict(amount=75341)], 0)
		self.assertEqual((shown.get("paid_reference"), shown["balance_reference"], shown.get("fx_rate_diff_reference")),
		                 (37.94, 0, 0.06))

	def test_home_debt_with_no_foreign_residual(self):
		shown = self.summary([dict(currency="USD", fx_amount=38, amount=159000)], 541)
		self.assertEqual((shown["balance_reference"], shown.get("fx_rate_diff_reference")), (0.13, -0.13))

	def test_open_home_balance_discloses_same_sign_drift(self):
		shown = self.summary([dict(currency="USD", fx_amount=37, amount=155770)], 3771)
		self.assertEqual((shown["balance_reference"], shown.get("fx_rate_diff_reference")), (0.90, 0.10))

	def test_sub_cent_home_credit_even_when_actual_tender_exceeds_total(self):
		shown = self.summary([dict(currency="USD", fx_amount=38.01, amount=159559)], -18)
		self.assertEqual((shown["balance_reference"], shown.get("fx_rate_diff_reference")), (0, -0.01))

	def test_deposit_excluded_from_actual_paid(self):
		shown = self.summary([dict(currency="USD", amount=84200, fx_amount=20),
		                      dict(payment_kind="Security Deposit", amount=42000)], 75341)
		self.assertEqual(shown.get("paid_reference"), 20)

	def test_tax_as_posted_at_the_charge_rate(self):
		room = dict(amount=100000, gst_rate=18, tax_as_posted=1, gst_amount=17500,
		            contract_currency="USD", contract_fx_rate=4000)
		shown = self.folio.reference_currency(self.res, grand_total=117500, balance=117500,
		                                     charges=[room], payments=[])
		self.assertEqual(shown["grand_total_reference"], 29.38)
