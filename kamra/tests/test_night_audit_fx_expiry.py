"""Settlement book expiry is a Finance reminder on the night audit checklist."""
from unittest.mock import patch

import frappe

from kamra import ledger, night_audit
from kamra.folio import run_night_audit
from kamra.tests.audit_fixtures import PROP_A, TODAY, YESTERDAY, AuditTestCase, d, make_property


def book_rate(date=YESTERDAY, currency="USD", **overrides):
	return frappe._dict({"date": date, "from_currency": currency, "to_currency": "UGX",
	                     "for_selling": 1, "for_buying": 0, "workflow_state": "Approved",
	                     "exchange_rate": 4000, **overrides})


def matches(row, filters):
	for key, value in filters.items():
		if isinstance(value, (tuple, list)):
			operator, bound = value
			if operator == "<=":
				if str(row[key]) > str(bound):
					return False
			elif operator == "between":
				if not str(bound[0]) <= str(row[key]) <= str(bound[1]):
					return False
			else:
				raise AssertionError(f"Unsupported test filter {operator}")
		elif row[key] != value:
			return False
	return True


class TestNightAuditFxExpiry(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY, currency="UGX")
		self.rows = [book_rate()]
		self.matrix = [{"mode": "Cash", "currencies": ["UGX", "USD"]}]
		self._stack.enter_context(patch("kamra.localization.tender_modes", return_value=self.matrix))
		self._stack.enter_context(patch("kamra.ledger._settlement_window", return_value=1))
		self._stack.enter_context(patch("kamra.pricing.workflow_state_field", return_value="workflow_state"))

		exists = frappe.db.exists
		get_value = frappe.db.get_value
		get_all = frappe.get_all

		def exists_with_book(doctype, name=None, *args, **kwargs):
			if doctype == "DocType" and name == "Currency Exchange":
				return True
			return exists(doctype, name, *args, **kwargs)

		def ordered_rows(filters):
			return sorted((row for row in self.rows if matches(row, filters)),
			              key=lambda r: r.date, reverse=True)

		def latest_date(doctype, filters=None, *args, **kwargs):
			if doctype == "Currency Exchange":
				rows = ordered_rows(filters)
				return rows[0].date if rows else None
			return get_value(doctype, filters, *args, **kwargs)

		def book_rows(doctype, *args, **kwargs):
			if doctype == "Currency Exchange":
				rows = ordered_rows(kwargs["filters"])
				limit = kwargs.get("limit_page_length") or kwargs.get("limit")
				return rows[:limit]
			return get_all(doctype, *args, **kwargs)

		self._stack.enter_context(patch.object(frappe.local.db, "exists", side_effect=exists_with_book))
		self._stack.enter_context(patch.object(frappe.local.db, "get_value", side_effect=latest_date))
		self._stack.enter_context(patch.object(frappe, "get_all", side_effect=book_rows))

	def assert_warnings(self, *currencies):
		result = night_audit.night_audit_precheck(PROP_A)
		self.assertEqual(result["blockers"], [])
		self.assertTrue(result["can_run"])
		warnings = [item["message"] for check in result["checks"] if check["key"] == "fx_expiry"
		            and check["severity"] == "warn" for item in check["items"]]
		self.assertCountEqual(warnings, [
			f"Finance must approve a new {code}→UGX book rate before {TODAY}" for code in currencies])
		return result["checks"]

	def test_expires_today(self):
		self.assert_warnings("USD")

	def test_already_expired(self):
		self.rows = [book_rate(d(-2))]
		self.assert_warnings("USD")

	def test_valid_through_next_business_date(self):
		with patch("kamra.ledger._settlement_window", return_value=2):
			self.assert_warnings()

	def test_open_ended(self):
		with patch.object(ledger, "_settlement_terms", return_value={"valid_through": None}):
			self.assert_warnings()

	def test_only_expiring_tender_warns(self):
		self.matrix[0]["currencies"].append("EUR")
		self.rows = [book_rate(d(-2)), book_rate(currency="EUR")]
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

	def test_preapproved_tomorrow_clears_reminder(self):
		self.rows.append(book_rate(TODAY))
		checks = self.assert_warnings()
		self.assertFalse(any(c["key"].startswith("fx_expiry") and c["count"] for c in checks))

	def test_ineligible_replacements_do_not_clear_reminder(self):
		for replacement in (book_rate(TODAY, workflow_state="Draft"),
		                    book_rate(TODAY, workflow_state="Pending"), book_rate(d(1)),
		                    book_rate(TODAY, to_currency="KES"), book_rate(TODAY, currency="EUR"),
		                    book_rate(TODAY, for_buying=1, for_selling=0)):
			with self.subTest(replacement=replacement):
				self.rows = [book_rate(), replacement]
				self.assert_warnings("USD")

	def test_missing_rate(self):
		self.rows.clear()
		self.assert_warnings("USD")

	def test_ambiguous_rate(self):
		self.rows.extend([book_rate(TODAY), book_rate(TODAY)])
		self.assert_warnings("USD")

	def test_property_tenders_independent_of_cashier(self):
		with patch("kamra.cashier.cashier_allowed_modes", return_value=["Card"]):
			self.assert_warnings("USD")

	def test_check_order_and_rates_step_with_multiple_expiries(self):
		self.matrix[0]["currencies"] += ["USD", "EUR"]
		self.rows.append(book_rate(currency="EUR"))
		checks = night_audit.run_checks(PROP_A)
		self.assertEqual(tuple(c["key"] for c in checks), night_audit.ORDER)
		rates = next(keys for key, title, keys in night_audit.STEPS if key == "rates")
		self.assertIn("fx_expiry", rates)
		self.assert_warnings("EUR", "USD")

	def assert_bridge_failure_allows_rollover(self, exception):
		def broken_bridge(*args):
			frappe.msgprint("Raw FX bridge failure")
			raise exception("Raw FX bridge failure")

		with patch("kamra.localization.tender_modes", side_effect=broken_bridge):
			frappe.clear_messages()
			self.assertTrue(night_audit.run_checks(PROP_A))
			self.assert_warnings()
			self.assertEqual(run_night_audit(PROP_A)["next_business_date"], TODAY)
			self.assertNotIn("Raw FX bridge failure", str(frappe.local.message_log))

	def test_bridge_value_error_allows_rollover(self):
		self.assert_bridge_failure_allows_rollover(ValueError)

	def test_bridge_permission_error_allows_rollover(self):
		self.assert_bridge_failure_allows_rollover(frappe.PermissionError)
