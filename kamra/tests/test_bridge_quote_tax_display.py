"""Desk quote estimates must never alter the amounts posted to the folio."""
from types import ModuleType
from unittest.mock import patch

import frappe

from kamra import api, pricing, tax_display
from kamra.tests.audit_fixtures import AuditTestCase, PROP_A, TODAY, d, make_property, make_room_type, make_reservation, stocked_room_type


class TestBridgeQuoteTaxDisplay(AuditTestCase):
	def quote(self, amount, *, inclusive=True, day_use=False, bridge=True, determined=True,
	          error=None, group=False, **levy):
		prop = make_property(PROP_A, country="Uganda", currency="UGX", rates_include_tax=int(inclusive),
		                     gst_rate_low=18, **levy)
		room = make_room_type(prop, "K4", base_price=amount, tax_percent=18)
		basis = {"determined": int(determined), "inclusive": int(inclusive), "rate": 18, "label": "VAT 18%"}

		def tax_basis(property):
			if error:
				frappe.throw("HSP-TAX-002: unavailable tax basis", error)
			return basis

		with (
			patch("kamra.erp_bridge.is_bridge_active", return_value=bridge),
			patch("kamra.localization.uganda.is_bridge_active", return_value=bridge),
			patch.object(pricing, "tax_basis", side_effect=tax_basis) as lookup,
			patch.object(frappe.local, "message_log", [{"message": "earlier"}], create=True),
		):
			if group:
				result = api.group_price_preview(prop, TODAY, d(1), [{"room_type": room, "rooms_blocked": 1}])
			else:
				result = api.get_quote(prop, room, TODAY, TODAY if day_use else d(1))
			if bridge:
				lookup.assert_called_once_with(prop)
			self.assertEqual(frappe.local.message_log, [{"message": "earlier"}])
		if bridge and not group:
			self.assertEqual(result["tax_amount"], 0)
			self.assertEqual(result["totals"]["tax"], 0)
		return result

	def check_estimate(self, amount, expected, **options):
		result = self.quote(amount, room_levy_per_night=0, **options)
		self.assertEqual(result["day_use"], options.get("day_use", False))
		self.assertEqual(result["amount_after_tax"], amount)
		self.assertNotIn("levy_display", result)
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
		# a levy added on top of the rate, not Uganda's default carved out of it
		result = self.quote(100_000, room_levy_percent=2, room_levy_per_night=0, room_levy_inclusive=0)
		self.assertEqual(result["room_levy"], 2_000)
		self.assertEqual(result["levy_display"], {"label": "Local Hotel Tax", "amount": 2000})

	def test_fixed_levy(self):
		result = self.quote(100_000, room_levy_per_night=500)
		self.assertEqual(result["room_levy"], 500)
		self.assertEqual(result["levy_display"], {"label": "Local Hotel Tax", "amount": 500})

	def test_standalone(self):
		result = self.quote(100_000, inclusive=False, bridge=False, room_levy_per_night=0)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["tax_amount"], 18_000)
		self.assertEqual(result["amount_after_tax"], 118_000)

	def test_standalone_keeps_uganda_default_levy(self):
		# no levy override: a new Uganda property gets the 2,000 a night from #212
		result = self.quote(100_000, inclusive=False, bridge=False)
		self.assertEqual(result["room_levy"], 2_000)
		self.assertEqual(result["levy_display"], {"label": "Local Hotel Tax", "amount": 2000})
		self.assertEqual(result["tax_amount"], 17_640)  # (100,000 - 2,000) * 18%
		self.assertEqual(result["amount_after_tax"], 117_640)

	def test_undetermined(self):
		result = self.quote(125_000, determined=False)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["amount_after_tax"], 125_000)

	def test_desk_errors_preserve_messages_and_totals(self):
		for group in (False, True):
			for error in (frappe.ValidationError, frappe.PermissionError):
				with self.subTest(group=group, error=error):
					result = self.quote(125_000, error=error, group=group)
					self.assertNotIn("tax_display", result)
					self.assertEqual(result["total" if group else "amount_after_tax"], 125_000)

	def test_group_estimate(self):
		result = self.quote(125_000, group=True)
		self.assertEqual(result["tax_display"]["amount"], 19068)

	def test_core_quote_and_reservation_skip_estimate(self):
		prop = make_property(PROP_A, country="Uganda", currency="UGX")
		room = stocked_room_type(prop, "K4", base_price=100_000)
		with (
			patch("kamra.erp_bridge.is_bridge_active", return_value=True),
			patch("kamra.localization.uganda.is_bridge_active", return_value=True),
			patch.object(pricing, "tax_basis", side_effect=frappe.ValidationError("HSP-TAX-002: invalid template")) as basis,
			patch.object(tax_display, "estimate", wraps=tax_display.estimate) as estimate,
		):
			result = pricing.quote(prop, room, TODAY, d(1), agreed_rate=100_000)
			self.assertEqual(result["amount_after_tax"], 100_000)
			self.assertNotIn("tax_display", result)
			res = make_reservation(prop, room, TODAY, d(1))
			self.assertTrue(frappe.db.exists("Reservation", res.name))
			estimate.assert_not_called()
			basis.assert_not_called()

	def test_quote_with_minimal_bridge(self):
		with patch("kamra.tax_display.erp_bridge", ModuleType("kamra.erp_bridge")):
			result = self.quote(100_000, inclusive=False, bridge=False, room_levy_per_night=0)
		self.assertIsNone(result.get("tax_display"))
		self.assertEqual(result["tax_amount"], 18_000)
		self.assertEqual(result["amount_after_tax"], 118_000)
