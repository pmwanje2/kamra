"""Staff policy and posting behaviour using the siteless Frappe harness."""
import json
from decimal import Decimal
from unittest.mock import Mock, call, patch

import kamra
from kamra.tests.rate_matrix_harness import TODAY, Doc, RateMatrixHarness, ValidationError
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
			if doc.doctype == "Allowance Request":
				def insert(**kwargs):
					rows = self.records.setdefault("Allowance Request", [])
					doc.name = f"REQ-{len(rows) + 1}"
					rows.append(doc)
					return doc
				doc.insert = insert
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
		self.frappe.get_cached_value = self.get_value
		self.frappe.db.get_values = lambda doctype, filters, fieldname, **kw: self.get_all(doctype, filters, fieldname)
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
		                                  posting_date=TODAY, transaction_code=code, is_alcohol=alcohol)
		                              for i, (group, code, alcohol) in enumerate([
		                                  ("Spa", "5000", 0), ("Food & Beverage", "2010", 0),
		                                  ("Food & Beverage", "2020", 1), ("Room", "1000", 0)])])
		self.api._pin_guard = Mock()
		self.api.post_discount = self.api.post_discount.__wrapped__
		self.api.post_allowance = self.api.post_allowance.__wrapped__
		self.authz.restricted_properties = lambda user=None: None
		self.folio.settlement_balance = lambda doc, *, for_update=False: doc.balance
		self.api.agent_channel = lambda: None
		self.api._allowance_needs_approval = Mock(return_value=False)

	def discount(self, **kw):
		return self.api.post_discount("F1", staff_beneficiary="E1", revenue_groups=["Spa", "F&B"],
		                              reason="Staff", **kw)

	def test_discount_preview_uses_rounded_ugx_document_total(self):
		self.bill.charges = [Doc(name="room", amount=70, gst_rate=18, charge_type="Room", posting_date=TODAY)]
		self.bill.balance = self.bill.grand_total = 83
		with patch.object(self.pricing, "property_currency", return_value="UGX"):
			self.assertEqual(self.api.post_discount("F1", value=50, preview=1)["balance_after"], 41)

	def test_pending_discount_replay_reprojects_each_stored_line(self):
		lines = [
			dict(ok=True, pending=True, folio="F1", request="R1", balance_now=500, balance_after=480),
			dict(ok=True, pending=True, folio="F1", request="R2", balance_now=500, balance_after=489),
			dict(ok=True, folio="F1", serial="D1"),
		]
		stored = json.dumps(dict(ok=True, pending=True, results=lines))
		self.frappe.db.get_values = Mock(return_value=[
			Doc(name=name, status="Pending", amount=amount, gst_rate=rate, discount_retry_result=stored)
			for name, amount, rate in [("R1", 20, 0), ("R2", 10, 10)]
		])
		self.bill.balance = 0
		result = self.api.post_discount("F1", 5, idempotency_key="split-retry")
		self.assertTrue(result["pending"])
		for line, name, after in zip(result["results"][:2], ("R1", "R2"), (-20, -11), strict=True):
			self.assertEqual((line["balance_now"], line["balance_after"]), (0, after))
			self.assertTrue(line["pending"])
			self.assertEqual(line["code"], "KMR-ALW-010")
			self.assertTrue(line["message"])
			self.assertEqual(line["request"], name)
		self.assertEqual(result["results"][2], lines[2])

	def test_folio_save_refuses_new_and_edited_credit(self):
		controller = self.load("kamra.kamra.doctype.folio.folio").Folio
		room = Doc(name="room", charge_type="Room", amount=10, posting_date=TODAY)
		payment = Doc(amount=10)
		for previous in ([], [Doc(name="credit", charge_type="Allowance", amount=-5)]):
			with self.subTest(previous=previous):
				old = Doc(status="Open", charges=[room, *previous], payments=[payment], balance=-5 if previous else 0)
				doc = controller(name="F1", status="Open", property="Test Hotel", payments=[payment],
				                 charges=[room, Doc(name="credit", charge_type="Allowance", amount=-10)],
				                 _doc_before_save=old, flags=Doc(), balance=0)
				with patch.object(self.ledger, "stamp_gl_codes"), patch("kamra.room_statistics.stamp_room_rate_category"):
					with self.assertRaisesRegex(ValidationError, "KMR-ALW-010"):
						doc.validate()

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

	def record_posting(self, folio, amount, reason, gst_rate, *, serial, **kwargs):
		self.bill.charges.append(Doc(name=serial, charge_type="Allowance", amount=-amount,
		                             gst_rate=gst_rate, allowance_serial=serial))

	def test_posted_ceiling_only_new_charges_unlock_more(self):
		with patch.object(self.api, "_allowance_serial", side_effect=["A1", "A2"]), patch.object(
			self.folio, "post_allowance", self.record_posting
		), patch("kamra.webhooks.emit_discount_applied", create=True):
			self.assertEqual(self.discount()["total"], 20)
			with self.assertRaises(ValidationError):
				self.discount()
			self.bill.charges.append(Doc(name="extra", charge_type="Spa", gst_rate=0, amount=50, posting_date=TODAY))
			self.assertEqual(self.discount()["total"], 10)
			self.bill.charges.append(Doc(name="void", reversal_of="A1", amount=20, charge_type="Allowance"))
			self.assertEqual(self.discount(preview=1)["total"], 20)

	def test_pending_ceiling_and_competing_approval(self):
		self.roles = ["Kamra Agent"]
		self.assertTrue(self.discount()["pending"])
		req, = self.records["Allowance Request"]
		with self.assertRaises(ValidationError):
			self.discount(preview=1)
		self.roles = ["Finance"]
		# A second legacy pending request for the same department consumes the ceiling.
		other = Doc({**req, "name": "REQ-2", "staff_beneficiary": "E2"})
		self.records["Allowance Request"].append(other)
		with patch.object(self.api, "_allowance_serial", return_value="A1"), patch.object(
			self.folio, "post_allowance", self.record_posting
		), patch("kamra.webhooks.emit_discount_applied", create=True):
			with self.assertRaises(ValidationError):
				self.api._post_allowance("F1", 20, "Staff", 0, "finance@test", req=req)
			other.status = "Rejected"
			self.assertEqual(self.api._post_allowance("F1", 20, "Staff", 0, "finance@test", req=req), "A1")

	def test_room_beneficiary_is_excluded_from_supervisor_pin(self):
		stats = self.load("kamra.room_statistics")
		rules = stats.parse_rules("Standard\nStaff: employee", "Hotel Admin\nFinance")
		def verify(prop, user, pin, roles, requester):
			if user in requester:
				raise ValidationError("Self approval")
			return user
		with patch.object(stats, "category_rules", return_value=rules), patch.object(
			self.authz, "verify_supervisor", verify
		), patch.object(self.authz, "supervisors_for", return_value=[]):
			options = dict(check=True, booked_category="Staff", staff_beneficiary="E1", supervisor_pin="1234")
			with self.assertRaises(ValidationError):
				self.api.comp_rate_governance("Test Hotel", "STAFF", supervisor_user=self.employee.user_id, **options)
			self.assertEqual(self.api.comp_rate_governance("Test Hotel", "STAFF", supervisor_user="gm@test",
			                                              **options)["approver"], "gm@test")

	def test_beneficiary_change_releases_only_previous_employee(self):
		from kamra.staff_benefits import record_room_benefit
		old = Doc(staff_beneficiary="E2", staff_benefit_amount=12)
		doc = Doc(property="Test Hotel", room_type="Double", adults=1, name="R1", staff_beneficiary="E1",
		          night_rates=[Doc(rate=80)])
		with patch("kamra.staff_benefits.policy_results", return_value=[{"approved": True}]) as check, patch.object(
			self.pricing, "quote", return_value={"room_total": 100}
		):
			record_room_benefit(doc, old)
			self.assertEqual([(c.kwargs["staff_beneficiary"], c.kwargs["amount"], c.kwargs["previous_amount"])
			                  for c in check.call_args_list], [("E2", 0, 12), ("E1", 20, 0)])

	def test_configured_alcohol_code_is_excluded_even_without_flag(self):
		self.bill.charges.append(Doc(name="special", charge_type="Food & Beverage", transaction_code="2999",
		                             amount=100, gst_rate=0, posting_date=TODAY))
		with patch("kamra.settings.get_setting", return_value="2999"):
			self.assertEqual(self.discount(preview=1)["total"], 20)

	def room_policy_provider(self):
		provider = Mock(side_effect=lambda **kw: {"approved": kw["staff_beneficiary"] == "E2"})
		self.frappe.get_hooks = lambda key: ["example.room_policy"] if key == "kamra_staff_discount_policy_check" else []
		self.frappe.get_attr = lambda path: provider
		return provider

	def test_standard_rate_releases_refused_employee_benefit(self):
		provider = self.room_policy_provider()
		reservation = self.load("kamra.kamra.doctype.reservation.reservation")
		stats = self.load("kamra.room_statistics")
		rules = stats.parse_rules("Standard\nStaff: employee", "Finance")
		old = Doc(rate_plan="STAFF", rate_category="Staff", staff_beneficiary="E1", staff_benefit_amount=12)
		doc = Doc(name="R1", property="Test Hotel", rate_plan="BAR", flags=Doc(),
		          staff_beneficiary="E1", staff_benefit_amount=12, _doc_before_save=old)
		self.plan("BAR", rate_category="Standard")
		with patch.object(stats, "category_rules", return_value=rules):
			reservation.Reservation.govern_rate_category(doc)
		provider.assert_called_once_with(property="Test Hotel", reservation="R1", staff_beneficiary="E1",
		                                 amount=0, previous_amount=12)
		self.assertEqual(doc.rate_category, "Standard")
		self.assertIsNone(doc.staff_beneficiary)
		self.assertEqual(doc.staff_benefit_amount, 0)

	def test_correcting_refused_employee_releases_old_and_checks_new_grant(self):
		from kamra.staff_benefits import record_room_benefit
		provider = self.room_policy_provider()
		self.add("Employee", "E2", status="Active")
		old = Doc(staff_beneficiary="E1", staff_benefit_amount=12)
		doc = Doc(name="R1", property="Test Hotel", room_type="Double", adults=1,
		          staff_beneficiary="E2", night_rates=[Doc(rate=80)])
		with patch.object(self.pricing, "quote", return_value={"room_total": 100}):
			record_room_benefit(doc, old)
			self.assertEqual(doc.staff_benefit_amount, 20)
			self.assertEqual(provider.call_args_list, [
				call(property="Test Hotel", reservation="R1", staff_beneficiary="E1", amount=0, previous_amount=12),
				call(property="Test Hotel", reservation="R1", staff_beneficiary="E2", amount=20, previous_amount=0),
			])
			# The same refusal still blocks a positive grant.
			doc.staff_beneficiary = "E1"
			with self.assertRaisesRegex(ValidationError, "Staff discount policy refused this benefit"):
				record_room_benefit(doc, None)
