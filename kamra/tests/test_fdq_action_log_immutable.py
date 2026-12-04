import frappe

from kamra.savings import log_action
from kamra.tests.audit_fixtures import AuditTestCase


class ImmutableActionLogTests(AuditTestCase):
	def test_protected_actions(self):
		for action in ("approval_waived_by_policy", "fixed_rate_set"):
			name = log_action(action, strict=True)
			for field, value in (("rationale", "edited"), ("action_type", "other")):
				with self.subTest(action=action, field=field):
					doc = frappe.get_doc("Agent Action Log", name)
					doc.set(field, value)
					with self.assertRaisesRegex(frappe.ValidationError, "Approval records can't be changed or deleted[.]"):
						doc.save()
			with self.assertRaisesRegex(frappe.ValidationError, "Approval records can't be changed or deleted[.]"):
				frappe.delete_doc("Agent Action Log", name)

	def test_ordinary_action(self):
		name = log_action("settings_changed", strict=True)
		doc = frappe.get_doc("Agent Action Log", name)
		doc.rationale = "updated"
		doc.save()
		self.assertEqual(doc.reload().rationale, "updated")
		doc.delete()
		self.assertFalse(frappe.db.exists("Agent Action Log", name))
