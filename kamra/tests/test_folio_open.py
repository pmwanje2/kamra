"""Endpoint unit tests for the locale and rate preview used on folio open."""
import sys
import unittest
from unittest.mock import Mock, patch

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
		load_functions("api.py", "property_locale correct_charged_nights", self.api)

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
