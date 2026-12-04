from decimal import Decimal
from unittest.mock import patch

import frappe

from kamra import api, pricing
from kamra.ledger import ensure_default_transaction_codes
from kamra.tests.audit_fixtures import AuditTestCase, TODAY, d, make_property, make_room, make_room_type
from kamra.tests.test_agreed_rate import set_setting

PROP = "UT Fixed Rate Desk"


class TestBookingFixedRate(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP, country="Uganda", currency="UGX", business_date=d(0),
		              gst_rate_low=18, gst_rate_high=18, rates_include_tax=1)
		self.rt = make_room_type(PROP, base_price=250000)
		self.room = make_room(PROP, self.rt, "101")
		self.stay = dict(property=PROP, room_type=self.rt, check_in_date=d(1), check_out_date=d(4))
		self.fx = patch.object(pricing, "posting_fx_rate", return_value=(Decimal(3700), d(0)))
		self.fx.start()
		self.addCleanup(self.fx.stop)

	def quote(self, amount=60, currency="USD", basis="gross", **kwargs):
		return api.get_quote(**self.stay, fixed_rate_amount=amount, fixed_rate_basis=basis,
		                     fixed_rate_currency=currency, **kwargs)["fixed_rate"]

	def book(self, amount=60, **kwargs):
		result = api.create_booking(**self.stay, guest_name="Fixed Desk Guest", fixed_rate_amount=amount,
		                            fixed_rate_basis="gross", fixed_rate_currency="USD", **kwargs)
		return frappe.get_doc("Reservation", result["reservation"])

	def breakfast(self):
		ensure_default_transaction_codes()
		return frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Breakfast",
			"package_elements": [{"element_name": "Breakfast", "element_type": "Meal",
			                      "transaction_code": "1400", "allowance_basis": "Per Adult Night",
			                      "unit_allowance": 20000, "included_in_rate": 1, "tax_inclusive": 1}],
		}).insert().name

	def test_tankhill(self):
		plan = frappe.get_doc({"doctype": "Rate Plan", "property": PROP, "code": "BB",
		                       "rate_plan_name": "Bed and breakfast", "modifier_type": "Percent",
		                       "modifier_value": 0}).insert().name
		quote = self.quote(meal_plan=self.breakfast(), rate_plan=plan)
		self.assertEqual((quote["total_home"], quote["total_quote_currency"], quote["cut_pct"]),
		                 (666000, 180, 11.2))
		self.assertEqual(len(quote["nightly"]), 3)
		for n in quote["nightly"]:
			self.assertEqual((n["entry"], n["published"], n["meal_carved"]), (222000, 250000, 40000))
			self.assertAlmostEqual(n["net"], 154237.29, places=2)
			self.assertAlmostEqual(n["tax"], 27762.71, places=2)

	def test_net_and_boundary(self):
		self.assertEqual(self.quote(100000, "UGX", "net")["nightly"][0]["entry"], 118000)
		with patch.object(pricing, "room_gst_rate", side_effect=lambda p, rt, t: 10 if t < 115 else 5):
			# Slab oscillation around 108: 108 -> 118.8 -> 113.4.
			with self.assertRaisesRegex(frappe.ValidationError, "tax-slab boundary"):
				self.quote(108, "UGX", "net")

	def test_inclusive_levy_leaves_cleaning_separate(self):
		frappe.db.set_value("Property", PROP, {"room_levy_inclusive": 1, "room_levy_per_night": 1000,
		                                      "cleaning_fee": 5000, "cleaning_fee_taxable": 0})
		frappe.clear_document_cache("Property", PROP)
		q = api.get_quote(**self.stay, fixed_rate_amount=222000, fixed_rate_currency="UGX",
		                  fixed_rate_basis="gross")
		self.assertEqual(q["cleaning_fee"], 5000)
		n = q["fixed_rate"]["nightly"][0]
		self.assertGreater(n["levy"], 0)
		self.assertEqual(sum(n[k] for k in ("net", "tax", "levy", "levy_tax")), n["entry"])

	def test_package_guard(self):
		with self.assertRaisesRegex(frappe.ValidationError, "below the breakfast/package"):
			self.quote(40000, "UGX", meal_plan=self.breakfast())

	def test_unusable_posting_rates(self):
		for status in ("Missing", "Stale", "Unapproved"):
			with self.subTest(status=status), patch.object(pricing, "posting_fx_rate", return_value=None), patch.object(
				pricing, "posting_fx_status", return_value={"status": status}
			), self.assertRaisesRegex(frappe.ValidationError, "No USD exchange rate is available"):
				self.quote()

	def test_booking_snapshot_and_audit(self):
		doc = self.book(fixed_rate_reason_code="RATE-PROMO", fixed_rate_note="Desk quote")
		self.assertTrue(doc.fixed_rate and doc.auto_price)
		self.assertEqual(doc.agreed_rate, 222000)
		self.assertEqual([n.rate_code_amount for n in doc.night_rates], [250000] * 3)
		snap = pricing.saved_contract_tariff(doc)["agreed_override"]
		self.assertEqual((snap["currency"], snap["amount"], snap["basis"], snap["fx_rate"]),
		                 ("USD", 60, "gross", 3700))
		self.assertTrue({"fx_date", "fx_source", "home_amount", "published_home", "reason_code",
		                 "note", "set_by", "set_at", "policy_state"} <= snap.keys())
		self.assertIsNone(pricing.contract_fx_context(doc, "Fixed at Check In"))
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": doc.name,
		                                                      "action_type": "fixed_rate_set"}))

	def test_governed_cut(self):
		with patch.object(api, "_can_set_rate", return_value=False):
			set_setting(PROP, "approval_pin_rates", 1)
			self.assertTrue(self.quote()["needs_supervisor"])
			set_setting(PROP, "approval_pin_rates", 0)
			self.assertTrue(self.quote()["approval_waived_by_policy"])
			doc = self.book(fixed_rate_reason_code="RATE-PROMO")
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": doc.name,
		                                                      "action_type": "approval_waived_by_policy"}))

	def test_raise_limit_and_reason(self):
		with patch.object(api, "_can_set_rate", return_value=False):
			for limit, amount in ((0, 68), (10, 80)):
				set_setting(PROP, "desk_rate_raise_limit_pct", limit)
				with self.assertRaises(frappe.PermissionError):
					self.book(amount, fixed_rate_reason_code="RATE-PROMO")
			with self.assertRaises(frappe.ValidationError):
				self.book(70)
			self.assertEqual(self.book(70, fixed_rate_reason_code="RATE-PROMO").agreed_rate, 259000)

	def test_exclusivity(self):
		for other in ({"discount_value": 1}, {"night_prices": [{"date": d(1), "price": 100}]}):
			with self.subTest(other=other), self.assertRaisesRegex(
				frappe.ValidationError, "A fixed rate replaces discounts and typed prices; use one."
			):
				self.book(**other)

	def test_options_and_guest_search(self):
		options = api.booking_options(PROP)
		self.assertTrue({"salutations", "price_currencies", "desk_limit_pct", "desk_rate_raise_limit_pct",
		                 "rates_include_tax", "fixed_rate_reason_codes"} <= options.keys())
		salutation = frappe.get_doc({"doctype": "Salutation", "salutation": "UT Dr"}).insert().name
		doc = self.book(fixed_rate_reason_code="RATE-PROMO", salutation=salutation)
		self.assertEqual(doc.salutation, salutation)
		self.assertEqual(next(row.salutation for row in api.guest_search("Fixed Desk") if row.name == doc.guest),
		                 salutation)

	def test_available_third_currency(self):
		doc = self.book(fixed_rate_reason_code="RATE-PROMO")
		self.assertEqual(api.rate_override_preview(doc.name, 59, "EUR")["override_currency"], "EUR")
		with patch.object(pricing, "posting_fx_rate", return_value=None), self.assertRaises(frappe.ValidationError):
			api.rate_override_preview(doc.name, 59, "GBP")

	def test_memo(self):
		from kamra.fixed_rate import format_fixed_rate_memo
		ct = {"agreed_override": {"currency": "USD", "amount": 60, "fx_rate": 3700}}
		self.assertEqual(format_fixed_rate_memo(ct, "UGX"), "Quoted USD 60.00 @ 3,700")
		self.assertIsNone(format_fixed_rate_memo(ct, "USD"))

	def test_group_and_walk_in(self):
		common = dict(fixed_rate_amount=240000, fixed_rate_basis="gross", fixed_rate_currency="UGX")
		res = api.create_group_booking(PROP, "Fixed rooms", d(2), d(5),
		                               [{"room_type": self.rt, **common}], "Group guest",
		                               fixed_rate_reason_code="RATE-PROMO")
		self.assertEqual(frappe.db.get_value("Reservation", res["created"][0], "agreed_rate"), 240000)
		with patch("kamra.business_date.effective_walk_in_check_in", return_value=d(0)):
			res = api.walk_in(PROP, self.rt, self.room, d(1), "Walk in guest", defer_check_in=1,
			                  fixed_rate_reason_code="RATE-PROMO", **common)
		self.assertEqual(frappe.db.get_value("Reservation", res["reservation"], "agreed_rate"), 240000)

	def test_agent_contract(self):
		from kamra.mcp_tools import TOOLS
		booking = next(tool for tool in TOOLS if tool.name == "create_booking")
		self.assertFalse(any(key.startswith("fixed_rate") for key in booking.parameters))
		with patch("kamra.approval_policy.is_agent_origin", return_value=True), self.assertRaises(frappe.PermissionError):
			self.book(fixed_rate_reason_code="RATE-PROMO")
