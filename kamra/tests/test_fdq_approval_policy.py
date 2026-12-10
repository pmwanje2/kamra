import json
from unittest.mock import patch

import frappe

from kamra import authz, settings
from kamra.tests.audit_fixtures import PROP_A, PROP_B, AuditTestCase, ensure_user, make_property

CONTROLS = ("rates", "comps", "allowances", "corrections", "restrictions", "manager_resign")
MESSAGE = "Add an 'AI Assistant: 0' line first, so AI agents keep their own limit."


class ApprovalPolicyTests(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		settings.clear_cache()
		self.addCleanup(settings.clear_cache)
		self.agent = self._stack.enter_context(patch("kamra.credit._is_agent", return_value=False))
		self._stack.enter_context(patch.dict(frappe.flags, kamra_agent_origin=None))

	def test_defaults(self):
		settings.write_kv(PROP_A, "rate_override_limit_pct", 5)
		make_property(PROP_B)
		for prop in (PROP_A, PROP_B):
			for control in CONTROLS:
				self.assertEqual(settings.get_setting(prop, "approval_pin_" + control), 1)
			self.assertEqual(settings.get_setting(prop, "desk_rate_raise_limit_pct"), 0)
			self.assertEqual(settings.get_setting(prop, "rate_variance_confirm_pct"), 0)

	def test_policy_precedence(self):
		from kamra.approval_policy import Gate, gate

		for control in CONTROLS:
			def evaluate(required=True):
				return gate(PROP_A, control, legacy_required=required)
			self.assertEqual(evaluate(), Gate(control, True, False, None, "policy_on"))
			settings.write_kv(PROP_A, "approval_pin_" + control, 0)
			self.assertEqual(evaluate(), Gate(control, False, True, "pin_bypassed_by_property_policy", "policy_off"))
			for agent, origin in ((True, None), (False, "eve")):
				self.agent.return_value = agent
				with patch.dict(frappe.flags, kamra_agent_origin=origin):
					self.assertEqual(evaluate(), Gate(control, True, False, None, "agent_origin"))
					self.assertEqual(evaluate(False), Gate(control, False, False, None, "not_needed"))

	def test_unknown_control(self):
		from kamra.approval_policy import gate
		with self.assertRaises((KeyError, ValueError)):
			gate(PROP_A, "typo", legacy_required=False)

	def test_floor_cap(self):
		from kamra.approval_policy import gate, gate_existing
		settings.write_kv(PROP_A, "approval_pin_rates", 0)
		for active, cap, amount, reason in (
			(True, None, 1, "doa_cap"), (True, 0, 1, "doa_cap"), (True, -1, 1, "doa_cap"),
			(False, 10, 11, "doa_cap"), (True, 10, 10, "policy_off"), (True, 10, 9, "policy_off"),
			(False, None, 10, "policy_off"),
		):
			with self.subTest(active=active, cap=cap, amount=amount), patch.object(
				authz, "floor_override_max_amount", return_value=cap
			) as lookup, patch.object(authz, "doa_floor_bridge_active", return_value=active):
				for fn, control, args in (
					(gate, "rates", {"legacy_required": True}),
					(gate_existing, "early_checkin_waiver", {"setting_on": False, "waive_when_off": True}),
				):
					g = fn(PROP_A, control, amount_home=amount, company="Company", **args)
					self.assertEqual((g.reason, g.required, g.waived), (reason, reason == "doa_cap", reason == "policy_off"))
					lookup.assert_called_with(PROP_A, "Company")

	def test_existing_setting(self):
		from kamra.approval_policy import Gate, gate_existing
		control = "complimentary_upgrade"
		for agent, on, expected in (
			(False, False, Gate(control, False, False, None, "not_needed")),
			(False, True, Gate(control, True, False, None, "policy_on")),
			(True, False, Gate(control, True, False, None, "agent_origin")),
		):
			self.agent.return_value = agent
			self.assertEqual(gate_existing(PROP_A, control, setting_on=on), expected)

	def test_existing_setting_off_without_waiver_skips_floor(self):
		from kamra.approval_policy import Gate, gate_existing

		with patch.object(authz, "doa_floor_bridge_active", return_value=True), patch.object(
			authz, "floor_override_max_amount", return_value=10
		) as cap:
			control = "complimentary_upgrade"
			self.assertEqual(
				gate_existing(PROP_A, control, setting_on=False, amount_home=11),
				Gate(control, False, False, None, "not_needed"),
			)
			cap.assert_not_called()

	def test_non_finite_amount_requires_approval(self):
		from kamra.approval_policy import Gate, gate

		settings.write_kv(PROP_A, "approval_pin_rates", 0)
		with patch.object(authz, "doa_floor_bridge_active", return_value=True), patch.object(
			authz, "floor_override_max_amount", return_value=10
		):
			for amount in (float("nan"), float("inf"), float("-inf")):
				with self.subTest(amount=amount):
					self.assertEqual(
						gate(PROP_A, "rates", legacy_required=True, amount_home=amount),
						Gate("rates", True, False, None, "doa_cap"),
					)

	def test_only_explicit_off_values_waive(self):
		from kamra.approval_policy import gate

		for raw, expected in (("bad value", True), ("2", True), ("0", False), ("false", False)):
			with self.subTest(raw=raw):
				settings.write_kv(PROP_A, "approval_pin_rates", raw)
				self.assertEqual(gate(PROP_A, "rates", legacy_required=True).required, expected)
				settings.save_settings(PROP_A, "finance", {"approval_pin_rates": raw})
				self.assertEqual(gate(PROP_A, "rates", legacy_required=True).required, expected)

	def test_waiver_log(self):
		from kamra.approval_policy import gate, record_waiver
		args = dict(property=PROP_A, action="discount", reference_doctype="Property",
		            reference_name=PROP_A, reason_code="PROMO", reason="spring", amount=10,
		            currency="USD", before={"rate": 50}, after={"rate": 40})
		with self.assertRaises(ValueError):
			record_waiver(gate(PROP_A, "rates", legacy_required=True), **args)
		settings.write_kv(PROP_A, "approval_pin_rates", 0)
		g = gate(PROP_A, "rates", legacy_required=True)
		doc = frappe.get_doc("Agent Action Log", record_waiver(g, **args))
		self.assertEqual(doc.action_type, "approval_waived_by_policy")
		self.assertEqual(doc.approval_status, "Approved")
		self.assertEqual(doc.approver, frappe.session.user)
		self.assertEqual(doc.rationale, "discount: PROMO spring")
		self.assertEqual(json.loads(doc.before_snapshot), dict(rate=50, control="rates", policy_state="pin_bypassed_by_property_policy"))
		self.assertEqual(json.loads(doc.after_snapshot), dict(rate=40, amount=10, currency="USD"))

		with patch("kamra.savings._insert", side_effect=RuntimeError("audit insert failed")) as insert:
			with self.assertRaisesRegex(RuntimeError, "audit insert failed"):
				record_waiver(g, **args)
			insert.assert_called_once()

	def test_schema_and_desk_permissions(self):
		mod = next(m for m in settings.settings_schema(PROP_A)["modules"] if m["id"] == "finance")
		ids = [s["id"] for s in mod["sections"]]
		section = mod["sections"][ids.index("cashier") + 1]
		self.assertEqual(section["id"], "manager_approvals")
		keys = [s["key"] for s in section["settings"]]
		self.assertEqual(
			keys,
			["approval_pin_" + c for c in CONTROLS]
			+ ["desk_rate_raise_limit_pct", "rate_variance_confirm_pct"],
		)
		for key in keys:
			self.assertEqual(settings.SETTINGS[key][1].editors, ("Hotel Admin", "Finance"))
		frappe.set_user(ensure_user("ut-fdq-desk@kamra.local", ["Front Desk"]))  # nosemgrep: frappe-setuser -- test fixture
		for key in keys:
			with self.assertRaises(frappe.PermissionError):
				settings.save_settings(
					PROP_A,
					"finance",
					{key: 3 if key in ("desk_rate_raise_limit_pct", "rate_variance_confirm_pct") else 0},
				)

	def test_effective_ai_tier(self):
		def save(**changes):
			settings.save_settings(PROP_A, "finance", changes)

		save(rate_override_limit_pct=10)
		with self.assertRaisesRegex(frappe.ValidationError, MESSAGE):
			save(approval_pin_rates=0)
		save(approval_pin_rates=0, rate_override_limits_by_role=" ai ASSISTANT : 0 ")
		for tiers in ("", "AI Assistant: nan", "AI Assistant: inf", "AI Assistant: typo", "Front Desk: 0"):
			with self.assertRaisesRegex(frappe.ValidationError, MESSAGE):
				save(rate_override_limits_by_role=tiers)
		save(rate_override_limits_by_role="", rate_override_limit_pct=0)
		with self.assertRaisesRegex(frappe.ValidationError, MESSAGE):
			save(rate_override_limit_pct=1)

	def test_origin_flag_keeps_cashier_pin(self):
		frappe.db.set_value("Property", PROP_A, "require_cashier_pin", 1)
		frappe.set_user(ensure_user("ut-fdq-desk@kamra.local", ["Front Desk"]))  # nosemgrep: frappe-setuser -- test fixture
		with patch.dict(frappe.flags, kamra_agent_origin="eve"), self.assertRaisesRegex(frappe.ValidationError, "PIN_"):
			authz.require_cashier_pin(PROP_A)
