"""The quotation's indicative VAT is separate from the booked accounting tax."""

import unittest
from unittest.mock import patch

import frappe
from bs4 import BeautifulSoup

from kamra import api, tax_display


class QuotationTaxDisplayTest(unittest.TestCase):
	def setUp(self):
		self.prop = frappe._dict(name="Hotel", property_name="Hotel", currency="UGX")
		self.res = frappe._dict(name="Booking", property="Hotel", check_in_date="2026-03-20",
		                        check_out_date="2026-03-21", nights=1, tax_amount=0)
		self.enterContext(patch("frappe.get_doc", return_value=self.prop))
		pack = self.enterContext(patch("kamra.localization.pack_for")).return_value
		pack.invoice_context.return_value = {"tax_label": "VAT"}
		pack.locale.side_effect = lambda prop: {"currency_symbol": prop.currency + " "}
		self.enterContext(patch.object(api, "cancellation_outlook", return_value={"free_now": True}))
		self.enterContext(patch.object(api, "_deposit_state", return_value={"due": 0}))
		self.enterContext(patch("kamra.pricing.night_rate_places", return_value=2))
		self.inclusive = self.enterContext(patch("kamra.pricing.rates_include_tax", return_value=True))
		self.bridge = self.enterContext(patch("kamra.erp_bridge.is_bridge_active", return_value=True))
		self.basis = self.enterContext(patch("kamra.pricing.tax_basis", return_value={
			"determined": 1, "inclusive": 1, "rate": 18, "label": "VAT 18%",
		}))
		self.enterContext(patch("kamra.pricing.property_currency", return_value="UGX"))

	def quote(self, total):
		self.res.amount_after_tax = total
		self.res.amount_before_tax = total - self.res.tax_amount
		return api._booking_quotation(self.res)

	def rows(self, quote):
		page = BeautifulSoup(api._booking_quotation_html(quote), "html.parser")
		return [row.get_text(" ", strip=True) for row in page.select("tr")]

	def display(self, quote):
		display = quote["totals"].get("tax_display")
		self.assertIsNotNone(display)
		return display

	def test_bridge_estimate_and_accounting_tax(self):
		self.res.contract_tariff = '{"currency":"USD","fx_rate":4000}'
		q = self.quote(1_259_536)
		self.assertEqual(q["currency_reference"]["contract_currency"], "USD")
		self.assertEqual(q["totals"]["tax"], 0)
		display = self.display(q)
		self.assertEqual((display["amount"], display["label"], display["currency"]),
		                 (192133, "VAT 18%", "UGX"))
		rows = self.rows(q)
		self.assertIn("VAT 18% ≈ UGX 192,133 · final on tax invoice", " ".join(rows))
		self.assertNotIn("VAT UGX 0", rows)

	def test_day_use_matches_direct_estimate(self):
		self.res.is_day_use = 1
		self.res.nights = 0
		self.res.check_out_date = self.res.check_in_date
		display = self.display(self.quote(125_000))
		self.assertEqual(display, tax_display.estimate(125_000, self.prop.name, inclusive=True))
		self.assertEqual(display["amount"], 19068)

	def test_exclusive_property_overrides_inclusive_basis(self):
		self.inclusive.return_value = False
		self.assertEqual(self.display(self.quote(100_000))["amount"], 18000)

	def test_usd_quotation(self):
		self.prop.currency = "USD"
		display = self.display(self.quote(38))
		self.assertEqual((display["amount"], display["currency"]), (5.80, "USD"))
		self.assertIn("USD 5.80", display["text"])

	def test_standard_tax(self):
		self.bridge.return_value = False
		self.res.tax_amount = 18_000
		q = self.quote(118_000)
		self.assertIsNone(q["totals"].get("tax_display"))
		self.assertEqual(q["totals"]["tax"], 18_000)
		self.assertIn("VAT UGX 18,000", self.rows(q))

	def test_undetermined_basis(self):
		self.basis.return_value["determined"] = 0
		with patch.object(frappe.local, "message_log", [], create=True):
			q = self.quote(125_000)
			self.assertIsNone(q["totals"].get("tax_display"))
			self.assertIn("VAT UGX 0", self.rows(q))
			self.assertEqual(frappe.local.message_log, [])

	def test_guest_denied_basis(self):
		def deny(property):
			frappe.local.message_log.append({"message": "Guest cannot read this basis"})
			raise frappe.PermissionError

		self.basis.side_effect = deny
		with patch.object(frappe.local, "message_log", [], create=True):
			q = self.quote(125_000)
			self.assertIsNone(q["totals"].get("tax_display"))
			self.assertIn("VAT UGX 0", self.rows(q))
			self.assertEqual(frappe.local.message_log, [])

	def test_print_escapes_estimate(self):
		q = self.quote(125_000)
		label = "<em>VAT</em>"
		text = label + " ≈ UGX 19,068 · final on tax invoice"
		q["totals"]["tax_display"] = {"label": label, "text": text}
		html = api._booking_quotation_html(q)
		self.assertIn(frappe.utils.escape_html(text), html)
		self.assertNotIn(label, html)
