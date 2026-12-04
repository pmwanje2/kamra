"""Settlement book expiry is a Finance reminder on the night audit checklist."""
from unittest.mock import patch

import frappe

from kamra import ledger
from kamra.night_audit import night_audit_precheck
from kamra.tests.audit_fixtures import PROP_A, TODAY, YESTERDAY, AuditTestCase, d, make_property


class TestNightAuditFxExpiry(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY, currency="UGX")
		self.effective = {"USD": YESTERDAY}
		self.matrix = [{"mode": "Cash", "currencies": ["UGX", "USD"]}]
		self._stack.enter_context(patch("kamra.localization.tender_modes", return_value=self.matrix))
		self._stack.enter_context(patch("kamra.ledger._settlement_window", return_value=1))

		# Stand in for ERPNext's optional Currency Exchange table on the Kamra test site.
		exists = frappe.db.exists
		get_value = frappe.db.get_value
		get_all = frappe.get_all

		def exists_with_book(doctype, name=None, *args, **kwargs):
			if doctype == "DocType" and name == "Currency Exchange":
				return True
			return exists(doctype, name, *args, **kwargs)

		def latest_date(doctype, filters=None, *args, **kwargs):
			if doctype == "Currency Exchange":
				return self.effective.get(filters["from_currency"])
			return get_value(doctype, filters, *args, **kwargs)

		def book_rows(doctype, *args, **kwargs):
			if doctype == "Currency Exchange":
				filters = kwargs["filters"]
				date = self.effective.get(filters["from_currency"])
				start, end = filters["date"][1]
				if date and start <= date <= end:
					return [frappe._dict(date=date, exchange_rate=4000)]
				return []
			return get_all(doctype, *args, **kwargs)

		self._stack.enter_context(patch.object(frappe.local.db, "exists", side_effect=exists_with_book))
		self._stack.enter_context(patch.object(frappe.local.db, "get_value", side_effect=latest_date))
		self._stack.enter_context(patch.object(frappe, "get_all", side_effect=book_rows))

	def assert_warnings(self, *currencies):
		result = night_audit_precheck(PROP_A)
		self.assertEqual(result["blockers"], [])
		self.assertTrue(result["can_run"])
		self.assertCountEqual(
			[c["action"] for c in result["checks"] if c["severity"] == "warn"
			 and c["action"].startswith("Finance must approve a new ")],
			[f"Finance must approve a new {code}→UGX book rate before {TODAY}" for code in currencies],
		)

	def test_expires_today(self):
		self.assert_warnings("USD")

	def test_already_expired(self):
		self.effective["USD"] = d(-2)
		self.assert_warnings("USD")

	def test_valid_through_next_business_date(self):
		with patch("kamra.ledger._settlement_window", return_value=2):
			self.assert_warnings()

	def test_open_ended(self):
		with patch.object(ledger, "_settlement_terms", return_value={"valid_through": None}):
			self.assert_warnings()

	def test_only_expiring_tender_warns(self):
		self.matrix[0]["currencies"].append("EUR")
		self.effective.update(USD=d(-2), EUR=YESTERDAY)
		with patch("kamra.ledger._settlement_window", return_value=2):
			self.assert_warnings("USD")

	def test_non_tenderable(self):
		self.matrix[0]["currencies"] = ["UGX"]
		self.assert_warnings()

	def test_standalone_without_foreign_tenders(self):
		with patch("kamra.localization.tender_modes", return_value=None), patch(
			"kamra.settings.list_setting", return_value=[]
		):
			self.assert_warnings()
