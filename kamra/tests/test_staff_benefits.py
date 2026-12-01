"""Staff policy and posting behaviour using the siteless Frappe harness."""
from decimal import Decimal
from unittest.mock import Mock, patch

import kamra

from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness, ValidationError
from kamra.tests.test_rate_matrix_parity_r6 import stub_module
from kamra.tests.test_rate_matrix_parity_r11 import _tax_invoice_localization


class StaffBenefitsTest(RateMatrixHarness):
	modules = ("kamra.pricing", "kamra.authz", "kamra.api", "kamra.folio", "kamra.ledger")

	def extra_modules(self):
		localization = _tax_invoice_localization(Decimal(0))
		localization.money_text = lambda prop, value: str(value)
		return {
			"kamra.localization": localization,
			"kamra.webhooks": stub_module("kamra.webhooks", emit_approval=Mock()),
			"kamra.savings": stub_module("kamra.savings", log_action=Mock()),
		}

	def get_doc(self, doctype, *args, **kwargs):
		doc = super().get_doc(doctype, *args, **kwargs)
		if isinstance(doctype, dict):
			doc.flags = Doc()
		return doc

	def setUp(self):
		super().setUp()
		# The harness reloads Frappe for every case. Bind the policy adapter
		# to that case too, including imports through the package attribute.
		import importlib.util
		if importlib.util.find_spec("kamra.staff_benefits"):
			adapter = self.load("kamra.staff_benefits")
			binding = patch.object(kamra, "staff_benefits", adapter, create=True)
			binding.start()
			self.addCleanup(binding.stop)
		self.records["Employee"] = []
		self.employee = self.add("Employee", "E1", status="Active", user_id="employee@test")
		self.records["Transaction Code"] = [
			Doc(name="9510", code="9510", txn_type="Adjustment", revenue_group="Spa",
			    charge_type="Allowance", property="Test Hotel", disabled=0),
		]
		self.policy = dict(approved=True, percentages={"Spa": 20, "F&B": 10}, exclude_alcohol=True)
		self.frappe.get_hooks = lambda key: ["example.policy"] if key == "kamra_resolve_staff_folio_discount" else []
		self.frappe.get_attr = lambda path: lambda **kw: self.policy
		self.bill = self.add("Folio", "F1", property="Test Hotel", status="Open", balance=500,
		                     charges=[Doc(name=str(i), amount=100, gst_rate=0, charge_type=group,
		                                  transaction_code=code, is_alcohol=alcohol)
		                              for i, (group, code, alcohol) in enumerate([
		                                  ("Spa", "5000", 0), ("Food & Beverage", "2010", 0),
		                                  ("Food & Beverage", "2020", 1), ("Room", "1000", 0)])])
		self.api._pin_guard = Mock()
		self.api.post_discount = self.api.post_discount.__wrapped__
		self.api.post_allowance = self.api.post_allowance.__wrapped__
		self.authz.restricted_properties = lambda user=None: None
		self.folio.settlement_balance = lambda doc: 500
		self.api.agent_channel = lambda: None
		self.api._allowance_needs_approval = lambda *args: False

	def discount(self, **kw):
		return self.api.post_discount("F1", staff_beneficiary="E1", revenue_groups=["Spa", "F&B"],
		                              reason="Staff", **kw)

	def test_folio_staff_discount_by_revenue_group(self):
		result = self.discount(preview=1)
		self.assertEqual(result["total"], 20)
		self.assertEqual(result["lines"][0]["transaction_code"], "9510")
		with patch.object(self.api, "_allowance_serial", return_value="ALW-1"), patch.object(
			self.folio, "post_allowance"
		) as post, patch("kamra.webhooks.emit_discount_applied", create=True):
			self.assertFalse(self.discount()["pending"])
			self.assertEqual(post.call_args.kwargs["transaction_code"], "9510")
		self.assertEqual(self.api.post_discount("F1", value=10, preview=1)["total"], 10)

	def test_folio_staff_discount_cap_refusal_and_self_sod(self):
		self.policy.update(remaining_cap=19)
		with self.assertRaises(ValidationError):
			self.discount()
		self.policy.update(remaining_cap=100)
		self.employee.user_id = self.frappe.session.user
		with self.assertRaises(ValidationError):
			self.discount(supervisor=self.employee.user_id, supervisor_pin="1234")

	def test_kamra_agent_staff_folio_discount_stays_pending(self):
		self.roles = ["Kamra Agent"]
		with patch.object(self.api, "_post_allowance") as post:
			self.assertTrue(self.discount()["pending"])
			post.assert_not_called()

	def test_staff_category_requires_active_beneficiary(self):
		stats = self.load("kamra.room_statistics")
		rules = stats.parse_rules("Standard\nStaff: employee", "Hotel Admin\nFinance")
		self.assertIn("Staff", rules.require_employee_beneficiary)
		from kamra.staff_benefits import record_room_benefit
		doc = Doc(property="Test Hotel", rate_category="Staff", room_type="Double", adults=1,
		          night_rates=[Doc(rate=80), Doc(rate=80)], flags=Doc())
		with patch.object(self.pricing, "quote", return_value={"room_total": 200}):
			with self.assertRaises(ValidationError):
				record_room_benefit(doc, None)
			doc.staff_beneficiary = "E1"
			self.employee.status = "Left"
			with self.assertRaises(ValidationError):
				record_room_benefit(doc, None)
			self.employee.status = "Active"
			record_room_benefit(doc, None)
			self.assertEqual(doc.staff_benefit_amount, 40)
