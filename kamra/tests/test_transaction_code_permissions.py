"""Financial configuration is read-only for the roles that post folio charges."""

import frappe

from kamra import api
from kamra.tests.audit_fixtures import (
	PROP_A, TODAY, AuditTestCase, d, ensure_user, make_property, make_reservation,
	make_room, make_room_type,
)

DOCTYPE = "Transaction Code"
POSTING_ROLES = ("Front Desk", "Kamra Agent")


class TransactionCodePermissionsTestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		make_property(PROP_A, business_date=TODAY)
		self.code = self.new_code().insert().name

	def new_code(self):
		return frappe.get_doc({
			"doctype": DOCTYPE, "code": "UT-" + frappe.generate_hash(length=8),
			"description": "Desk laundry", "txn_type": "Revenue",
			"charge_type": "Laundry", "property": PROP_A,
		})

	def act_as(self, role):
		user = ensure_user("txn-" + role.lower().replace(" ", "-") + "@test.local", [role])
		frappe.get_doc({
			"doctype": "User Permission", "user": user, "allow": "Property",
			"for_value": PROP_A,
		}).insert()
		frappe.clear_cache(user=user)
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
		return user

	def test_role_permissions(self):
		rows = frappe.get_meta(DOCTYPE).permissions
		for role in (*POSTING_ROLES, "Hotel Admin", "Finance", "System Manager"):
			granted = {key for row in rows if row.role == role and row.permlevel == 0
			           for key in ("read", "write", "create", "delete", "print", "email", "report")
			           if row.get(key)}
			with self.subTest(role=role):
				if role in POSTING_ROLES:
					self.assertEqual(granted, {"read", "print", "email", "report"})
				else:
					self.assertTrue({"read", "write", "create"} <= granted)
					self.assertEqual("delete" in granted, role != "Finance")

	def check_read_only(self, role):
		user = self.act_as(role)
		doc = frappe.get_doc(DOCTYPE, self.code)
		doc.check_permission("read")
		for permission in ("read", "create", "write", "delete"):
			with self.subTest(permission=permission):
				self.assertEqual(bool(frappe.has_permission(DOCTYPE, permission, doc=doc, user=user)),
				                 permission == "read")
		with self.subTest(operation="insert"), self.assertRaises(frappe.PermissionError):
			self.new_code().insert()
		with self.subTest(operation="save"), self.assertRaises(frappe.PermissionError):
			doc.description = "Changed by posting role"
			doc.save()
		with self.subTest(operation="delete"), self.assertRaises(frappe.PermissionError):
			doc.delete()

	def test_front_desk_read_only(self):
		self.check_read_only("Front Desk")

	def test_kamra_agent_read_only(self):
		self.check_read_only("Kamra Agent")

	def checked_in_stay(self):
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		rt = make_room_type(PROP_A)
		return make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                        room=make_room(PROP_A, rt, "301"))

	def test_front_desk_posts_using_existing_code(self):
		stay = self.checked_in_stay()
		self.act_as("Front Desk")
		result = api.post_stay_charge(stay.name, "Laundry", "Shirt", 25, transaction_code=self.code)
		self.assertEqual(frappe.db.get_value("Folio Charge", {
			"parent": result["folio"], "transaction_code": self.code, "reservation": stay.name,
		}, "amount"), 25)

	def check_post_with_missing_default(self, role):
		stay = self.checked_in_stay()
		default_code = "8000"  # Misc
		frappe.db.delete(DOCTYPE, {"name": default_code})
		self.act_as(role)
		self.assertFalse(frappe.db.exists(DOCTYPE, default_code))

		result = api.post_stay_charge(stay.name, "Misc", "Lost key", 25)

		self.assertTrue(frappe.db.exists(DOCTYPE, default_code))
		self.assertEqual(frappe.db.get_value("Folio Charge", {
			"parent": result["folio"], "transaction_code": default_code, "reservation": stay.name,
		}, "amount"), 25)

	def test_front_desk_posts_with_missing_default(self):
		self.check_post_with_missing_default("Front Desk")

	def test_kamra_agent_posts_with_missing_default(self):
		self.check_post_with_missing_default("Kamra Agent")
