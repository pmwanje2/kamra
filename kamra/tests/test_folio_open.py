"""Endpoint unit tests for the locale and rate preview used on folio open."""
import importlib
import sys
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from kamra.tests.rate_matrix_harness import RateMatrixHarness
from kamra.tests.test_rate_matrix_parity_r11 import _tax_invoice_localization
from kamra.tests.test_settlement_book_rate import Row, load_functions


class FolioOpenTest(unittest.TestCase):
	def setUp(self):
		self.doc = Row(property="Hotel", auto_price=1, room_type="STD",
		               status="Checked In", amount_after_tax=100)
		self.frappe = Mock(ValidationError=ValueError)
		self.frappe.get_doc.return_value = self.doc
		self.frappe.throw.side_effect = ValueError
		self.frappe.get_cached_doc.side_effect = LookupError("unknown property")
		self.settings = Mock()
		self.settings.get_setting.return_value = "Correct back-dated rates"
		self.access = Mock(assert_property_access=Mock())
		modules = {f"kamra.{name}": Mock() for name in
		           ("erp_bridge", "localization", "masters", "pricing")}
		modules.update({"kamra.settings": self.settings, "kamra.crs": self.access})
		self.enterContext(patch.dict(sys.modules, modules))
		self.api = {"frappe": self.frappe, "_": str, "cint": int}
		load_functions("api.py", "property_locale _charged_night_correction_block correct_charged_nights", self.api)

	def test_locale_requires_property_before_lookup(self):
		for args in [(), ("",), (None,), ("  ",)]:
			with self.subTest(args=args), self.assertRaises(ValueError):
				self.api["property_locale"](*args)
		self.frappe.get_cached_doc.assert_not_called()

	def test_ineligible_preview_and_execution(self):
		for policy, auto, status in [
			("Keep charged nights", 1, "Checked In"),
			("Correct back-dated rates", 0, "Checked In"),
			("Correct back-dated rates", 1, "No Show"),
		]:
			self.settings.get_setting.return_value = policy
			self.doc.update(auto_price=auto, status=status)
			with self.subTest(policy=policy, auto=auto, status=status):
				result = self.api["correct_charged_nights"]("RES", dry_run=1)
				self.assertFalse(result["eligible"])
				self.assertEqual(result["nights"], [])
				with self.assertRaises(ValueError):
					self.api["correct_charged_nights"]("RES")

	def test_preview_checks_property_before_eligibility(self):
		self.access.assert_property_access.side_effect = PermissionError
		with self.assertRaises(PermissionError):
			self.api["correct_charged_nights"]("RES", dry_run=1)
		self.settings.get_setting.assert_not_called()


class FolioInvoiceCapabilityTest(RateMatrixHarness):
	modules = ("kamra.pricing", "kamra.folio", "kamra.authz", "kamra.api", "kamra.ledger")

	def extra_modules(self):
		return {"kamra.localization": _tax_invoice_localization(Decimal("0"))}

	def setUp(self):
		super().setUp()
		# Bench may already have loaded the package attribute used by folio_invoice.
		self.enterContext(patch.object(sys.modules["kamra"], "localization", sys.modules["kamra.localization"], create=True))
		# Exercise the real transport's response validation with the in-memory Frappe site.
		del sys.modules["kamra.erp_bridge"]
		self.bridge = importlib.import_module("kamra.erp_bridge")
		self.authz.restricted_properties = lambda user=None: None
		self.company_scope = self.enterContext(patch.object(self.authz, "_pin_company_scope", return_value=None))
		stay = self.stay = self.add("Reservation", "RES", property="Test Hotel", room_type="STD", auto_price=1, status="Checked In")
		stay.has_discount = lambda: False
		folio = self.bill = self.add("Folio", "FOL", property=stay.property, folio_type="Guest", status="Open",
		                 reservation=stay.name, charges=[], payments=[])
		folio.as_dict = lambda: {k: v for k, v in folio.items() if not callable(v)}
		self.folio._recalculate(folio)
		self.setting = self.enterContext(patch("kamra.settings.get_setting", return_value="Correct back-dated rates"))
		self.roles = ["Finance"]
		self.add("User", self.frappe.session.user, enabled=1)
		self.add("Cashier PIN", self.frappe.session.user, must_reset=0, locked_until=None)

	def test_folio_invoice_reports_charged_night_correction_capability(self):
		for policy, auto, role, expected in [
			("Keep charged nights", 1, "Finance", False),
			("Correct back-dated rates", 1, "Finance", True),
			("Correct back-dated rates", 1, "System Manager", False),
			("Correct back-dated rates", 0, "Finance", False),
			("Correct back-dated rates", 1, "Front Desk", False),
		]:
			self.roles = [role]
			self.stay.auto_price = auto
			self.setting.return_value = policy
			with self.subTest(policy=policy, auto=auto, role=role):
				invoice = self.api.folio_invoice(self.bill.name)
				self.assertIs(invoice["charged_night_correction"], expected)

	def test_only_open_nonvoid_folio_offers_correction(self):
		for status, docstatus in [("Closed", 1), ("Open", 2)]:
			self.bill.update(status=status, docstatus=docstatus)
			with self.subTest(status=status, docstatus=docstatus):
				self.assertIs(self.api.folio_invoice(self.bill.name)["charged_night_correction"], False)

	def test_checked_out_stay_supports_direct_preview_only(self):
		self.stay.status = "Checked Out"
		self.stay.requote = lambda: []
		self.stay.quote_night_rows = lambda quote: []
		self.stay.hold_charged_nights = lambda rows, correct: {"nights": [{"action": "corrected"}], "lines": []}
		self.assertTrue(self.api.correct_charged_nights(self.stay.name, dry_run=1)["eligible"])
		self.assertIs(self.api.folio_invoice(self.bill.name)["charged_night_correction"], False)

	def test_missing_reservation_falls_back_to_no_stay_invoice(self):
		self.bill.reservation = "deleted"
		invoice = self.api.folio_invoice(self.bill.name)
		self.assertIs(invoice["charged_night_correction"], False)
		self.assertIsNone(invoice["stay"]["reservation"])

	def test_reservation_at_another_property_cannot_be_corrected_from_this_folio(self):
		self.authz.restricted_properties = lambda user=None: {self.bill.property}
		self.stay.property = "Other Hotel"
		self.assertIs(self.api.folio_invoice(self.bill.name)["charged_night_correction"], False)

	def test_floor_authority_requires_a_different_approver(self):
		with patch.object(self.authz, "_doa_floor_script", return_value="siteops_doa.verify_floor_authority"):
			self.assertIs(self.api.folio_invoice(self.bill.name)["charged_night_correction"], False)

	def test_agent_with_finance_role_cannot_correct_charged_nights(self):
		self.roles = ["Finance", "Kamra Agent"]
		invoice = self.api.folio_invoice(self.bill.name)
		self.assertIs(invoice["charged_night_correction"], False)

	def test_correction_requires_pin_scope_for_the_property_company(self):
		self.docs["Property", self.bill.property].company = "Hotel Company"
		self.authz.restricted_properties = lambda user=None: {self.bill.property}
		self.company_scope.return_value = {"Hotel Company"}
		self.assertIs(self.api.folio_invoice(self.bill.name)["charged_night_correction"], True)
		self.company_scope.return_value = {"Other Company"}
		self.assertIs(self.api.folio_invoice(self.bill.name)["charged_night_correction"], False)

	def test_pin_status_refusal_still_opens_the_folio(self):
		for error in (self.frappe.PermissionError, self.frappe.ValidationError):
			with self.subTest(error=error), patch.object(
				self.authz, "approval_pin_state", side_effect=error("This account cannot manage approval PINs.")
			):
				invoice = self.api.folio_invoice(self.bill.name)
				self.assertEqual(invoice["folio"]["name"], self.bill.name)
				self.assertIs(invoice["charged_night_correction"], False)

	def test_malformed_siteops_pin_status_still_opens_the_folio(self):
		status = Mock(script="", execute_method=Mock(side_effect=lambda: self.frappe.response.update(message=[])))
		with patch.object(self.bridge, "get_bridge_script", side_effect=lambda method:
		                  status if method == "siteops_doa.my_floor_pin_status" else None):
			invoice = self.api.folio_invoice(self.bill.name)
		status.execute_method.assert_called_once_with()
		self.assertEqual(invoice["folio"]["name"], self.bill.name)
		self.assertIs(invoice["charged_night_correction"], False)

	def test_correction_preview_reports_pin_requirement_at_waiver_limit(self):
		self.stay.requote = lambda: []
		self.stay.quote_night_rows = lambda quote: []
		self.stay.hold_charged_nights = lambda rows, correct: {
			"nights": [{"action": "corrected"}],
			"lines": [{"night": "2026-12-01", "amount": amount, "gst_rate": 0}
			          for amount in (-100, 150)],
		}
		self.setting.side_effect = lambda prop, key, *args: (
			0 if key == "approval_pin_manager_resign" else "Correct back-dated rates")
		for limit, required in ((50, False), (49, True)):
			with self.subTest(limit=limit), patch.object(self.authz, "floor_override_max_amount", return_value=limit):
				preview = self.api.correct_charged_nights(self.stay.name, dry_run=1)
				self.assertIs(preview["requires_pin"], required)
