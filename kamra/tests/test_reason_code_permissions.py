import frappe
from frappe.client import set_value

from kamra.ledger import list_reason_codes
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

	def check_list_with_missing_default(self, role):
		code = "ADJ-COMP"
		frappe.db.delete(DOCTYPE, {"name": code})
		self.act_as(role)
		self.assertFalse(frappe.db.exists(DOCTYPE, code))

		rows = list_reason_codes(category="Adjust")

		self.assertEqual([row.requires_supervisor for row in rows if row.code == code], [1])
		self.assertEqual(frappe.db.get_value(DOCTYPE, code, ["category", "requires_supervisor"]),
		                 ("Adjust", 1))

	def test_front_desk_lists_missing_default(self):
		self.check_list_with_missing_default("Front Desk")

	def test_kamra_agent_lists_missing_default(self):
		self.check_list_with_missing_default("Kamra Agent")

	def test_hotel_admin_cannot_delete_code_with_audit_history(self):
		actor = self.act_as("Hotel Admin")
		self.doc.disabled = 1
		self.doc.save()
		filters = {"reference_doctype": DOCTYPE, "reference_name": self.doc.name,
		           "comment_type": "Info", "owner": actor}
		notes = frappe.get_all("Comment", filters=filters, fields=["name", "content"])
		self.assertEqual(len(notes), 1)
		with self.assertRaisesRegex(frappe.ValidationError, "Disable this Reason Code to preserve its audit history"):
			frappe.delete_doc(DOCTYPE, self.doc.name)
		self.assertTrue(frappe.db.exists(DOCTYPE, self.doc.name))
		self.assertEqual(frappe.get_all("Comment", filters=filters, fields=["name", "content"]), notes)

	def test_governance_role_permissions(self):
		rows = frappe.get_meta(DOCTYPE).permissions
		for role in ("Hotel Admin", "System Manager", "Finance"):
			with self.subTest(role=role):
				granted = {key for row in rows if row.role == role and row.permlevel == 0
				           for key in ("create", "write", "delete") if row.get(key)}
				expected = {"create", "write"} if role == "Finance" else {"create", "write", "delete"}
				self.assertEqual(granted, expected)
