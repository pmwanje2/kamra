import frappe

from kamra.savings import log_action
from kamra.tests.audit_fixtures import AuditTestCase, ensure_user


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

	def test_protected_rename(self):
		for action in ("fixed_rate_set", "approval_waived_by_policy"):
			name = log_action(action, strict=True)
			doc = frappe.get_doc("Agent Action Log", name)
			new_name = name + "-renamed"
			with self.assertRaisesRegex(frappe.ValidationError, "Approval records can't be changed or deleted[.]"):
				doc.run_method("before_rename", name, new_name, False)
			with self.assertRaisesRegex(frappe.ValidationError, "Approval records can't be changed or deleted[.]"):
				frappe.rename_doc(doc.doctype, name, new_name)
			self.assertTrue(frappe.db.exists(doc.doctype, name))

	def test_protected_create_requires_internal_writer(self):
		user = ensure_user("ut-fdq-hotel-admin@kamra.local", ["Hotel Admin"])
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
		for action in ("fixed_rate_set", "approval_waived_by_policy"):
			doc = frappe.new_doc("Agent Action Log")
			doc.action_type = action
			with self.assertRaises(frappe.PermissionError):
				doc.validate()
			with self.assertRaises(frappe.PermissionError):
				doc.insert()
			self.assertTrue(frappe.db.exists(doc.doctype, log_action(action, strict=True)))

	def test_ordinary_action(self):
		name = log_action("settings_changed", strict=True)
		doc = frappe.get_doc("Agent Action Log", name)
		doc.rationale = "updated"
		doc.save()
		self.assertEqual(doc.reload().rationale, "updated")
		new_name = frappe.rename_doc(doc.doctype, name, name + "-renamed")
		doc = frappe.get_doc(doc.doctype, new_name)
		doc.delete()
		self.assertFalse(frappe.db.exists("Agent Action Log", new_name))
