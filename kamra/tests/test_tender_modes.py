"""Property-scoped tender vocabulary and validation without a database."""

import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe

from kamra import api, checkout, erp_bridge, hooks, localization

MAPPED = [
	{"mode": "Cash", "currencies": ["UGX", "USD"]},
	{"mode": "Card", "currencies": ["UGX"]},
	{"mode": "Mobile Money", "currencies": ["UGX"]},
]


class TenderModesTest(unittest.TestCase):
	def setUp(self):
		prop = frappe._dict(name="P", currency="UGX", gst_rate_low=0)
		mocks = (
			patch("frappe.get_hooks", return_value=hooks.kamra_localization),
			patch("frappe.get_cached_doc", return_value=prop),
			patch(
				"frappe.get_cached_value",
				side_effect=lambda dt, name, field: {"country": "Uganda", "currency": "UGX"}[field],
			),
			patch("frappe.db", new=Mock()),
			patch("frappe.conf", new={}),
			patch("frappe.throw", side_effect=frappe.ValidationError),
			patch("frappe._", side_effect=lambda s: s),
			patch("kamra.settings.get_setting", return_value=0),
			patch("kamra.settings.list_setting", return_value=["USD"]),
		)
		stack = ExitStack()
		self.addCleanup(stack.close)
		for mock in mocks:
			stack.enter_context(mock)
		frappe.db.get_value.return_value = None

	@contextmanager
	def bridge(self, response):
		script = Mock()

		def execute():
			self.assertEqual(frappe.local.form_dict, {"property": "P"})
			frappe.response["message"] = response

		script.execute_method.side_effect = execute
		previous_form = frappe._dict(original=True)
		tender_endpoint = "hospitality_kamra.tender_modes"
		with (
			patch("frappe.local", SimpleNamespace(form_dict=previous_form)),
			patch("frappe.response", frappe._dict(message="outer")),
			patch.object(erp_bridge, "get_bridge_script",
				side_effect=lambda method: script if method == tender_endpoint else None) as lookup,
		):
			yield
			lookup.assert_any_call(tender_endpoint)
			self.assertIs(frappe.local.form_dict, previous_form)
			self.assertEqual(frappe.response.message, "outer")

	def test_uganda_pack_works_without_bridge(self):
		with patch.object(erp_bridge, "get_bridge_script", return_value=None):
			pack = localization.pack_for("P")
			self.assertEqual(pack.DEFAULT_CURRENCY, "UGX")
			self.assertEqual(pack.FX_CURRENCIES, ["USD", "EUR", "GBP", "KES"])
			self.assertEqual(
				localization.payment_modes(pack), ["Cash", "Card", "Bank Transfer", "Mobile Money"]
			)
			self.assertEqual(localization.instant_payment_modes(pack), ["Mobile Money"])
			self.assertEqual(pack.locale(frappe._dict(name="P"))["currency"], "UGX")
			self.assertEqual(localization.money_text("P", 4148.25), "UGX 4,148")
			self.assertEqual(pack.fnb_tax_rate("P"), 0)
			localization.assert_payment_mode("P", "Mobile Money", "UGX")

	def test_standalone_notes_are_independent_of_domestic_cash_override(self):
		from kamra.cashier import authorized_posting_mode

		with (
			patch.object(erp_bridge, "get_bridge_script", return_value=None),
			patch("kamra.masters.is_system_payment_method", side_effect=lambda mode, property=None: mode != "Cash"),
			patch("kamra.cashier._agent_bypass", return_value=False),
			patch("kamra.cashier.cashier_allowed_modes", return_value=["Foreign Cash"]),
		):
			localization.assert_payment_mode("P", "Foreign Cash", "USD")
			self.assertEqual(authorized_posting_mode("P", "Foreign Cash", foreign=True), "Foreign Cash")
			locale = unwrap(api.property_locale)("P")
			self.assertEqual(locale["payment_modes"], [])
			self.assertIsNone(locale["cash_fx_posting_mode"])
			self.assertEqual(locale.get("foreign_cash_mode"), "Foreign Cash")
			self.assertIn("USD", locale["fx_currencies"])

	def test_locale_exposes_only_the_mapped_pairs(self):
		with self.bridge(MAPPED):
			locale = unwrap(api.property_locale)("P")
		self.assertEqual(locale["tender_modes"], MAPPED)
		self.assertEqual(locale["fx_currencies"], ["USD"])
		self.assertIsNone(locale["tax_basis"])

	def test_mapping_is_authoritative_even_for_pack_and_core_modes(self):
		with self.bridge({"tender_modes": MAPPED}):
			for mode, currency in (("Mobile Money", "UGX"), ("Cash", "USD"), ("Foreign Cash", "USD")):
				localization.assert_payment_mode("P", mode, currency)
			for mode, currency in (
				("Card", "USD"),
				("Mobile Money", "USD"),
				("Bank Transfer", "UGX"),
				("Cash", "EUR"),
				("Foreign Cash", "UGX"),
			):
				with self.subTest(mode=mode, currency=currency), self.assertRaises(frappe.ValidationError):
					localization.assert_payment_mode("P", mode, currency)
		with self.bridge([MAPPED[0]]):
			with self.assertRaises(frappe.ValidationError):
				localization.assert_payment_mode("P", "Mobile Money")

	def test_explicit_foreign_cash_mapping_is_used_for_posted_mode(self):
		with self.bridge([MAPPED[0], {"mode": "Foreign Cash", "currencies": ["EUR"]}]):
			localization.assert_payment_mode("P", "Cash", "EUR")
			localization.assert_payment_mode("P", "Foreign Cash", "EUR")
			with self.assertRaises(frappe.ValidationError):
				localization.assert_payment_mode("P", "Cash", "USD")

	def test_foreign_cash_alias_cannot_post_to_a_disabled_method(self):
		matrix = [
			{"mode": "Cash", "currencies": ["UGX", "USD"]},
			{"mode": "Foreign Cash", "currencies": ["EUR"]},
		]
		with self.bridge(matrix), patch("kamra.masters.disabled_payment_methods", return_value={"Foreign Cash"}):
			with self.subTest(path="writer"), self.assertRaises(frappe.ValidationError):
				localization.assert_payment_mode("P", "Cash", "USD")
			with self.subTest(path="choices"):
				self.assertEqual(localization.postable_modes("P", "USD", ["Cash"]), [])
			with self.subTest(path="locale"):
				self.assertEqual(unwrap(api.property_locale)("P")["tender_modes"],
				                 [{"mode": "Cash", "currencies": ["UGX"]}])
			localization.assert_payment_mode("P", "Cash", "UGX")

	def test_cashier_must_be_allowed_the_resolved_foreign_notes_method(self):
		def throw(msg, exc=frappe.ValidationError):
			raise exc(msg)

		matrix = [
			{"mode": "Cash", "currencies": ["UGX"]},
			{"mode": "Foreign Cash", "currencies": ["USD"]},
			{"mode": "Bank Transfer", "currencies": ["UGX", "USD"]},
		]
		folio = Mock(property="P", status="Open")
		folio.append.side_effect = AssertionError("restricted tender reached the payment row")
		with (
			self.bridge(matrix),
			patch("kamra.cashier.cashier_allowed_modes", return_value=["Cash", "Bank Transfer"]),
			patch("kamra.cashier._agent_bypass", return_value=False),
			patch("kamra.traces.assert_no_blocking_alerts"),
			patch("kamra.business_date.get_business_date", return_value="2031-03-12"),
			patch("kamra.ledger.payment_rate", return_value={
				"currency": "USD", "rate": 3700, "rate_date": "2031-03-12", "home_amount": 3700,
			}),
			patch("frappe.throw", side_effect=throw),
		):
			with self.subTest(path="locale"):
				loc = unwrap(api.property_locale)("P")
				self.assertEqual(loc["tender_modes"], [matrix[0], matrix[2]])
			with self.subTest(path="writer"), self.assertRaises(frappe.PermissionError):
				api._post_folio_payment(folio, "Cash", 1, None, "Payment", "USD", None, None, None)
		folio.save.assert_not_called()

	def test_empty_mapping_does_not_fall_back_to_pack_modes(self):
		with self.bridge([]):
			self.assertEqual(unwrap(api.property_locale)("P")["tender_modes"], [])
			with self.assertRaises(frappe.ValidationError):
				localization.assert_payment_mode("P", "Cash")

	def test_bad_mapping_does_not_fall_back_to_pack_modes(self):
		with self.bridge({"tender_modes": [{"mode": "Cash", "currencies": "UGX"}]}):
			with self.assertRaisesRegex(ValueError, "Invalid tender configuration"):
				localization.assert_payment_mode("P", "Cash")

	def test_folio_writer_rejects_unmapped_pair_before_posting(self):
		folio = Mock(property="P")
		with (
			self.bridge(MAPPED),
			patch.object(api, "_pin_guard"),
			patch("kamra.cashier.require_open_session", return_value=None),
			patch("kamra.folio.payment_savepoint", nullcontext),
			patch("kamra.traces.assert_no_blocking_alerts"),
			patch("frappe.get_doc", return_value=folio),
			patch(
				"kamra.business_date.get_business_date",
				side_effect=AssertionError("unmapped tender reached posting"),
			),
		):
			with self.assertRaises(frappe.ValidationError):
				unwrap(api.add_folio_payment)("F", "Bank Transfer", 10, currency="UGX")
		folio.append.assert_not_called()

	@contextmanager
	def checkout_modes(self):
		postable = ["Cash", "Card", "MTN MOMO", "AIRTEL MONEY"]
		candidates = ["Bank Transfer", *postable, "Mobile Money"]
		with (
			self.bridge([{"mode": m, "currencies": ["UGX"]} for m in postable]),
			patch.object(localization, "payment_modes", return_value=candidates),
			patch.object(localization, "outlet_payment_modes", return_value=candidates),
			patch("kamra.cashier.cashier_allowed_modes", return_value=None),
		):
			yield postable

	def test_checkout_context_offers_only_postable_modes(self):
		res = frappe._dict(name="R", property="P", status="Confirmed")
		position = {"folios": [], "owed": 0, "refund_due": 0, "to_city_ledger": []}
		with (
			self.checkout_modes() as expected,
			patch("frappe.get_doc", return_value=res),
			patch("frappe.get_all", return_value=[]),
			patch("kamra.authz.assert_property_access"),
			patch.object(checkout, "_", side_effect=lambda message: message),
			patch.object(checkout, "_places", return_value=0),
			patch.object(checkout, "_NoTrace", return_value=nullcontext()),
			patch.object(checkout, "settlement_position", return_value=position),
			patch.object(checkout, "_late_checkout", return_value=None),
			patch.object(checkout, "_till", return_value={"open": True}),
			patch.object(checkout, "_can_check_out", return_value=True),
			patch("kamra.deposit.deposit_state", return_value={}),
			patch("kamra.traces.check_point_alerts", return_value=[]),
		):
			self.assertEqual(checkout.checkout_context("R")["payment_modes"], expected)
			self.assertEqual(checkout._outlet_modes("P"), expected)

	def test_checkout_refund_modes_are_postable(self):
		with self.checkout_modes(), patch("kamra.deposit._last_mode", return_value="Mobile Money"):
			modes = checkout._modes("P")
			payments = [frappe._dict(mode=m, amount=a) for m, a in [("Bank Transfer", 100), ("Card", 10)]]
			self.assertEqual(checkout._main_mode(payments, modes), "Card")
			self.assertIsNone(checkout._deposit_mode("F", modes))
			self.assertEqual(checkout._fallback_mode(modes), "Cash")
			self.assertIsNone(checkout._fallback_mode([]))

	def test_ui_filter_and_fence_agree(self):
		candidates = ["Card", "Foreign Cash", "Bank Transfer", "Cash", "Mobile Money"]
		for matrix in (MAPPED, [*MAPPED, {"mode": "Foreign Cash", "currencies": ["EUR"]}], []):
			with self.bridge(matrix):
				for currency in ("UGX", "USD", "EUR"):
					with self.subTest(matrix=matrix, currency=currency):
						allowed = []
						for mode in candidates:
							try:
								localization.assert_payment_mode("P", mode, currency)
							except frappe.ValidationError:
								continue
							allowed.append(mode)
						self.assertEqual(localization.postable_modes("P", currency, candidates), allowed)

	def test_without_bridge_pack_modes_unchanged(self):
		modes = ["Bank Transfer", "Cash", "Mobile Money"]
		with patch.object(erp_bridge, "get_bridge_script", return_value=None):
			self.assertEqual(localization.postable_modes("P", "UGX", modes), modes)

	def test_invalid_matrix_offers_no_modes(self):
		with self.bridge([{"mode": "Cash", "currencies": "UGX"}]):
			self.assertEqual(localization.postable_modes("P", "UGX", ["Cash"]), [])

	def test_checkout_includes_mapped_system_method_outside_pack(self):
		matrix = [{"mode": mode, "currencies": ["UGX"]} for mode in ("Cheque", "Unknown")]
		with self.bridge(matrix), patch("kamra.cashier.cashier_allowed_modes", return_value=None):
			self.assertNotIn("Cheque", localization.payment_modes(localization.pack_for("P"), "P"))
			self.assertEqual(checkout._modes("P"), ["Cheque"])
			self.assertEqual(checkout._outlet_modes("P"), [])
			with patch("kamra.cashier.cashier_allowed_modes", return_value=["Card"]):
				self.assertEqual(checkout._modes("P"), [])
			with patch("kamra.masters.disabled_payment_methods", return_value={"Cheque"}):
				self.assertEqual(checkout._modes("P"), [])

	def test_installed_bridge_malformed_type_offers_no_modes(self):
		for response in (None, 42):
			with self.subTest(response=response), self.bridge(response):
				self.assertEqual(localization.postable_modes("P", "UGX", ["Cash"]), [])

	def test_locale_fails_closed_for_an_installed_malformed_bridge(self):
		for reply in (42, None, {"tender_modes": "invalid"}):
			with self.subTest(reply=reply), self.bridge(reply):
				self.assertEqual(unwrap(api.property_locale)("P")["tender_modes"], [])
		with patch.object(erp_bridge, "get_bridge_script", return_value=None), patch("frappe.local", SimpleNamespace()):
			self.assertIsNone(unwrap(api.property_locale)("P")["tender_modes"])
