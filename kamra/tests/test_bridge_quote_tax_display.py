"""Desk quote estimates must never alter the amounts posted to the folio."""
from types import ModuleType
from unittest.mock import patch

import frappe

from kamra import pricing
from kamra.tests.audit_fixtures import AuditTestCase, PROP_A, TODAY, d, make_property, make_room_type


class TestBridgeQuoteTaxDisplay(AuditTestCase):
	def quote(self, amount, *, inclusive=True, day_use=False, bridge=True, determined=True,
	          denied=False, **levy):
		prop = make_property(PROP_A, country="Uganda", currency="UGX", rates_include_tax=int(inclusive),
		                     gst_rate_low=18, **levy)
		room = make_room_type(prop, "K4", base_price=amount, tax_percent=18)
		basis = {"determined": int(determined), "inclusive": int(inclusive), "rate": 18, "label": "VAT 18%"}

		def tax_basis(property):
			if denied:
				frappe.throw("Guest cannot read the tax basis", frappe.PermissionError)
			return basis

		with (
			patch("kamra.erp_bridge.is_bridge_active", return_value=bridge),
			patch("kamra.localization.uganda.is_bridge_active", return_value=bridge),
			patch.object(pricing, "tax_basis", side_effect=tax_basis),
			patch.object(frappe.local, "message_log", [], create=True),
		):
			result = pricing.quote(prop, room, TODAY, TODAY if day_use else d(1), agreed_rate=amount)
			self.assertEqual(frappe.local.message_log, [])
		if bridge:
			self.assertEqual(result["tax_amount"], 0)
			self.assertEqual(result["totals"]["tax"], 0)
		return result

	def check_estimate(self, amount, expected, **options):
		result = self.quote(amount, **options)
		self.assertEqual(result["day_use"], options.get("day_use", False))
		self.assertEqual(result["amount_after_tax"], amount)
		self.assertIsNone(result.get("levy_display"))
		display = result.get("tax_display")
		self.assertIsInstance(display, dict)
		self.assertEqual(display["currency"], "UGX")
		self.assertEqual(display["amount"], expected)
		self.assertEqual(display["label"], "VAT 18%")
		self.assertEqual(display["inclusive"], options.get("inclusive", True))
		self.assertIn("≈", display["text"])
		self.assertIn("final on tax invoice", display["text"])

	def test_inclusive(self):
		self.check_estimate(1_259_536, 192_133)

	def test_day_use(self):
		self.check_estimate(125_000, 19_068, day_use=True)

	def test_exclusive(self):
		self.check_estimate(100_000, 18_000, inclusive=False)

	def test_percentage_levy(self):
		result = self.quote(100_000, room_levy_percent=2)
		self.assertEqual(result["room_levy"], 2_000)
		self.assertTrue(result.get("levy_display"))

	def test_fixed_levy(self):
		result = self.quote(100_000, room_levy_per_night=500)
		self.assertEqual(result["room_levy"], 500)
		self.assertTrue(result.get("levy_display"))

	def test_standalone(self):
		result = self.quote(100_000, inclusive=False, bridge=False)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["tax_amount"], 18_000)
		self.assertEqual(result["amount_after_tax"], 118_000)

	def test_undetermined(self):
		result = self.quote(125_000, determined=False)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["amount_after_tax"], 125_000)

	def test_guest_denied_basis(self):
		result = self.quote(125_000, denied=True)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["amount_after_tax"], 125_000)

	def test_quote_with_minimal_bridge(self):
		with patch("kamra.tax_display.erp_bridge", ModuleType("kamra.erp_bridge")):
			result = self.quote(100_000, inclusive=False, bridge=False)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["tax_amount"], 18_000)
		self.assertEqual(result["amount_after_tax"], 118_000)
