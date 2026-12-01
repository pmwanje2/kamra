import frappe
from frappe.client import set_value

from kamra.tests.audit_fixtures import AuditTestCase, ensure_user

DOCTYPE = "Reason Code"


class ReasonCodeGovernanceTest(AuditTestCase):
	def new_code(self):
		return frappe.get_doc({
			"doctype": DOCTYPE, "code": "UT-" + frappe.generate_hash(length=8),
			"description": "Adjustment", "category": "Adjust", "requires_supervisor": 1,
		})

	def setUp(self):
		super().setUp()
		self.doc = self.new_code().insert()

	def act_as(self, role):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		user = ensure_user("reason-" + role.lower().replace(" ", "-") + "@test.local", [role])
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
		return user

	def test_front_desk_cannot_create_or_edit_reason_code(self):
		self.act_as("Front Desk")
		with self.assertRaises(frappe.PermissionError):
			self.new_code().insert(ignore_permissions=True)
		self.doc.category = "Refund"
		with self.assertRaises(frappe.PermissionError):
			self.doc.save(ignore_permissions=True)

	def test_front_desk_cannot_clear_requires_supervisor(self):
		self.act_as("Front Desk")
		with self.assertRaises(frappe.PermissionError):
			set_value(DOCTYPE, self.doc.name, "requires_supervisor", 0)
		self.assertEqual(self.doc.reload().requires_supervisor, 1)

	def test_kamra_agent_can_read_reason_code_only(self):
		self.act_as("Kamra Agent")
		self.doc.check_permission("read")
		for permission in ("create", "write", "delete"):
			self.assertFalse(frappe.has_permission(DOCTYPE, permission, doc=self.doc))

	def test_operational_role_cannot_delete_reason_code(self):
		self.act_as("Kamra Agent")
		with self.assertRaises(frappe.PermissionError):
			frappe.delete_doc(DOCTYPE, self.doc.name, ignore_permissions=True)

	def test_hotel_admin_and_finance_can_update_with_audit_comment(self):
		for role, field, old, new in (("Hotel Admin", "requires_supervisor", 1, 0),
		                              ("Finance", "disabled", 0, 1)):
			actor = self.act_as(role)
			self.doc.set(field, new)
			self.doc.save()
			filters = {"reference_doctype": DOCTYPE, "reference_name": self.doc.name,
			           "comment_type": "Info", "owner": actor}
			comments = frappe.get_all("Comment", filters=filters, pluck="content")
			self.assertEqual(len(comments), 1)
			for value in (field, f"{old} → {new}", actor):
				self.assertIn(value, comments[0])

	def test_audit_comment_cannot_be_edited_or_deleted(self):
		self.doc.disabled = 1
		self.doc.save()
		note = frappe.get_doc("Comment", {"reference_doctype": DOCTYPE,
		                      "reference_name": self.doc.name, "comment_type": "Info"})
		note.content = "Replacement"
		with self.assertRaises(frappe.PermissionError):
			note.save()
		with self.assertRaises(frappe.PermissionError):
			note.delete()
