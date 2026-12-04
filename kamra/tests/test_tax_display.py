"""Tax estimates displayed on quotes before the final invoice."""

import unittest
from unittest.mock import patch

import frappe

from kamra.tax_display import estimate


class TaxDisplayTest(unittest.TestCase):
	def setUp(self):
		self.bridge = self.enterContext(patch("kamra.erp_bridge.is_bridge_active", return_value=True))
		self.basis = self.enterContext(patch("kamra.pricing.tax_basis", return_value={
			"determined": 1, "inclusive": 1, "rate": 18, "label": "VAT 18%",
		}))
		self.currency = self.enterContext(patch("kamra.pricing.property_currency", return_value="UGX"))

	def test_inclusive_ugx(self):
		self.assertEqual(estimate(1_259_536, "Hotel"), {
			"label": "VAT 18%", "rate": 18.0, "inclusive": True, "amount": 192133,
			"currency": "UGX", "text": "VAT 18% ≈ UGX 192,133 · final on tax invoice",
		})
		self.basis.assert_called_once_with("Hotel")
		self.currency.assert_called_once_with("Hotel")

	def test_inclusive_fx_parity(self):
		self.assertEqual(estimate(125_000, "Hotel")["amount"], 19068)

	def test_inclusive_ugx_rounds_down(self):
		self.assertEqual(estimate(629_768, "Hotel")["amount"], 96066)

	def test_exclusive_override(self):
		result = estimate(100_000, "Hotel", inclusive=False)
		self.assertEqual(result["amount"], 18000)
		self.assertIs(result["inclusive"], False)

	def test_explicit_usd(self):
		self.basis.return_value["inclusive"] = 0
		result = estimate("38.00", "Hotel", currency="USD", inclusive=True)
		self.assertEqual(result["amount"], 5.8)
		self.assertIs(result["inclusive"], True)
		self.assertEqual(result["currency"], "USD")
		self.assertEqual(result["text"], "VAT 18% ≈ USD 5.80 · final on tax invoice")

	def test_half_cent_rounds_up(self):
		self.basis.return_value["rate"] = "2.5"
		result = estimate("0.20", "Hotel", inclusive=False, currency="USD")
		self.assertEqual(result["amount"], 0.01)

	def test_undetermined_or_missing_basis(self):
		for basis in (None, {}, dict(self.basis.return_value, determined=0)):
			with self.subTest(basis=basis):
				self.basis.return_value = basis
				self.assertIsNone(estimate(125_000, "Hotel"))

	def test_inactive_bridge(self):
		self.bridge.return_value = False
		self.assertIsNone(estimate(125_000, "Hotel"))
		self.basis.assert_not_called()

	def test_nonpositive_amount(self):
		for amount in (0, -100):
			with self.subTest(amount=amount):
				self.assertIsNone(estimate(amount, "Hotel"))

	def test_nonpositive_rate(self):
		for rate in (0, -100):
			with self.subTest(rate=rate):
				self.basis.return_value["rate"] = rate
				self.assertIsNone(estimate(125_000, "Hotel"))

	def test_exclusive_basis_without_override(self):
		self.basis.return_value["inclusive"] = 0
		result = estimate(100_000, "Hotel")
		self.assertIs(result["inclusive"], False)
		self.assertEqual(result["amount"], 18000)

	def test_site_currency_precision(self):
		with patch("kamra.localization.frappe") as site:
			site.db.table_exists.return_value = True
			site.db.get_value.return_value = "#,###"
			result = estimate(12_500, "Hotel", currency="TZS")
			site.db.get_value.assert_any_call("Currency", "TZS", "number_format")
		self.assertEqual(result["text"], "VAT 18% ≈ TZS 1,907 · final on tax invoice")
		self.assertEqual(result["amount"], 1907)

	def test_integer_inclusive_override_returns_true(self):
		self.assertIs(estimate(100_000, "Hotel", inclusive=1)["inclusive"], True)

	def test_integer_exclusive_override_returns_false(self):
		self.assertIs(estimate(100_000, "Hotel", inclusive=0)["inclusive"], False)

	def test_supplied_basis_skips_fetch(self):
		result = estimate(100_000, "Hotel", basis=dict(self.basis.return_value, inclusive=0))
		self.assertEqual(result["amount"], 18000)
		self.basis.assert_not_called()

	def test_empty_supplied_basis_skips_fetch(self):
		self.assertIsNone(estimate(100_000, "Hotel", basis={}))
		self.basis.assert_not_called()

	def test_guest_without_tax_basis_permission(self):
		self.basis.side_effect = frappe.PermissionError
		self.assertIsNone(estimate(100_000, "Hotel"))

	def test_tax_basis_configuration_error_propagates(self):
		self.basis.side_effect = frappe.ValidationError("HSP-TAX-002")
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-TAX-002"):
			estimate(100_000, "Hotel")

	def test_guest_permission_error_preserves_earlier_messages(self):
		def deny_access(property):
			frappe.local.message_log.append({"message": "Guest cannot read the tax basis"})
			raise frappe.PermissionError

		self.basis.side_effect = deny_access
		with patch.object(frappe.local, "message_log", [{"message": "earlier"}], create=True):
			self.assertIsNone(estimate(100_000, "Hotel"))
			self.assertEqual(frappe.local.message_log, [{"message": "earlier"}])
