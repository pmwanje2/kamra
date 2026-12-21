"""POS enrollment hook contracts against the existing authority and PIN stores."""

import sqlite3
import sys
import unittest
from unittest.mock import patch

from kamra import hooks
from kamra.tests.test_p53_doa_floor_pin import _base_site, _load_module


class EnrolledApprovers(unittest.TestCase):
	def setUp(self):
		self.site = _base_site()
		for permission in self.site.tables["User Permission"]:
			scopes = self.site.user_permissions.setdefault(permission["user"], {})
			scopes.setdefault(permission["allow"], []).append({"doc": permission["for_value"]})
		self.authz, modules = _load_module("kamra.authz", "authz.py", self.site)
		self.enterContext(patch.dict(sys.modules, modules))
		self.floor = self.enterContext(patch.object(self.authz, "_doa_floor_script", return_value="floor"))
		self.status = self.enterContext(patch.object(self.authz, "_horizontal_floor_status_script", return_value="status"))
		self.site.meta_fields["POS Profile"] = {"custom_property", "company"}
		self.site.tables["POS Profile"] = [
			{"name": "Till", "custom_property": "Grand Kampala", "company": "Alpha Hospitality Ltd"}
		]
		self.db = sqlite3.connect(":memory:")
		self.addCleanup(self.db.close)
		self.db.executescript("""
			create table tabDefaultValue(parent, parenttype, defkey, defvalue);
			create table `tabCashier PIN`(name, pin_hash, must_reset integer);
			create table __Auth(doctype, name, fieldname, encrypted integer, password);
		""")

		def query(sql, values=()):
			cursor = self.db.execute(sql.replace("%s", "?"), values)
			self.assertIn([col[0] for col in cursor.description], (["parent"], ["name"]))
			return cursor.fetchall()

		self.site.db.sql = query

	def listed(self, **context):
		return set(self.authz.list_enrolled_pos_override_pin_users(**context))

	def enroll_floor(self, user):
		self.db.execute("insert into tabDefaultValue values(?,?,?,?)",
		                (user, "SiteOps Floor PIN", "siteops_floor_pin_hash", "hash"))

	def configure_role(self, role):
		self.site.tables["Approval Limit"][0]["custom_floor_override_approver_roles"] = role
		self.site.tables["Role"].append({"name": role, "disabled": 0})
		self.site.tables["Has Role"].append({"parent": "gm@alpha.ug", "parenttype": "User", "role": role})

	def test_governed_enrollment_excludes_bypass_only_role(self):
		self.configure_role("URY Manager")
		role = "MX_BC_POS_FLOOR_OVERRIDE_APPROVE_PROC"
		self.site.tables["Role"].append({"name": role, "disabled": 0})
		self.site.tables["Has Role"].append({"parent": "duty@alpha.ug", "parenttype": "User", "role": role})
		self.site.tables["Approval Limit"][0]["custom_floor_override_approver_roles"] += f", {role}"
		for user in ("gm@alpha.ug", "duty@alpha.ug"):
			self.enroll_floor(user)
		self.assertEqual(self.listed(pos_profile="Till"), {"gm@alpha.ug", "duty@alpha.ug"})
		hooks = {"pos_bypass_roles": [None, 42, "", "  urY MANAGER  "]}
		with patch.object(self.authz.frappe, "get_hooks", side_effect=hooks.get):
			self.assertEqual(self.listed(pos_profile="Till"), {"duty@alpha.ug"})

	def test_direct_verification_requires_a_non_bypass_governed_role(self):
		self.configure_role("URY Manager")
		hooks = {"pos_bypass_roles": ["ury manager"]}
		verify = self.authz.verify_pos_override_pin
		with patch.object(self.authz.frappe, "get_hooks", side_effect=hooks.get), patch.object(
			sys.modules["kamra.erp_bridge"], "call_bridge_script", return_value={"ok": 1},
		) as bridge:
			self.assertEqual(verify("gm@alpha.ug", "2468", "Till"), {
				"ok": False, "name": None, "code": "POS-AUTH-NOT-ELIGIBLE",
			})
			bridge.assert_not_called()
			self.site.tables["Approval Limit"][0]["custom_floor_override_approver_roles"] += ", Hotel Admin"
			self.assertTrue(verify("gm@alpha.ug", "2468", "Till")["ok"])
			bridge.assert_called_once()

	def test_fallback_catalog_hook_is_site_scoped_and_excludes_bypass_roles(self):
		self.floor.return_value = None
		self.site.user_roles.update({"gm@alpha.ug": ["Floor Lead"], "duty@alpha.ug": ["URY Manager"]})
		self.db.executemany("insert into `tabCashier PIN` values(?,?,?)",
		                    [("gm@alpha.ug", "hash", 0), ("duty@alpha.ug", "hash", 0)])
		hooks = {
			"pos_floor_override_catalog_roles": [None, " ", " Floor Lead ", "URY Manager"],
			"pos_bypass_roles": ["ury manager"],
		}
		with patch.object(self.authz.frappe, "get_hooks", side_effect=hooks.get):
			self.assertEqual(self.listed(pos_profile="Till"), {"gm@alpha.ug"})
		self.assertEqual(self.listed(pos_profile="Till"), set())

	def test_governed_reserved_roles(self):
		self.enroll_floor("gm@alpha.ug")
		for role in ("All", "Guest", "Desk User", "Administrator", "System Manager", "Agent",
		             "Tenant Admin", "Script Manager", "Employee", "Employee Self Service", "Website Manager",
		             "Front Desk Agent", "Audit-Agent", "Regional Tenant Admin"):
			with self.subTest(role=role):
				self.configure_role(role)
				self.assertEqual(self.listed(pos_profile="Till"), set())

	def test_governed_roles_with_security_permissions(self):
		role = "Duty Lead"
		self.configure_role(role)
		self.enroll_floor("gm@alpha.ug")
		for table in ("DocPerm", "Custom DocPerm"):
			for parent in ("User", "User Permission", "Role", "Role Profile", "DocType", "Custom DocPerm", "Server Script"):
				for right in ("create", "write", "delete"):
					with self.subTest(table=table, parent=parent, right=right):
						self.site.tables[table] = [{"parent": parent, "role": role, right: 1}]
						self.assertEqual(self.listed(pos_profile="Till"), set())
			self.site.tables[table] = [{"parent": "User", "role": role, "read": 1},
			                           {"parent": "Property", "role": role, "write": 1}]
		self.assertEqual(self.listed(pos_profile="Till"), {"gm@alpha.ug"})

	def test_floor_amount_must_be_positive_and_configured(self):
		self.enroll_floor("gm@alpha.ug")
		for amount in (None, "", 0, -1):
			with self.subTest(amount=amount):
				self.site.tables["Approval Limit"][0]["custom_floor_override_max_amount"] = amount
				self.assertEqual(self.listed(pos_profile="Till"), set())

	def test_hybrid_combines_enrollments_under_governed_roles(self):
		self.enroll_floor("multi@alpha.ug")  # User Role Profile child membership
		self.db.executemany("insert into `tabCashier PIN` values(?,?,?)",
		                    [("duty@alpha.ug", "hash", 0), ("gm@alpha.ug", "hash", 1),
		                     ("finance@alpha.ug", "hash", 0)])
		self.assertEqual(self.listed(pos_profile="Till"), {"multi@alpha.ug"})
		self.status.return_value = None
		self.assertEqual(self.listed(pos_profile="Till"), {"multi@alpha.ug", "duty@alpha.ug"})

	def test_hook(self):
		self.assertEqual(hooks.pos_override_pin_enrolled_users, "kamra.authz.list_enrolled_pos_override_pin_users")

	def test_governed_enrollment_scope_and_role_profiles(self):
		for user in ("disabled", "web", "agent", "Guest", "other-property", "empty", "wrong-store", "platform"):
			self.site.tables["User"].append({"name": user, "enabled": int(user != "disabled"),
				"user_type": "Website User" if user == "web" else "System User"})
			self.site.tables["Has Role"].append({"parent": user, "parenttype": "User",
				"role": "System Manager" if user == "platform" else "Hotel Admin"})
		self.site.tables["Approval Limit"][0]["custom_floor_override_approver_roles"] += ", System Manager"
		self.site.user_roles["agent"] = ["Hotel Admin", "Kamra Agent"]
		self.site.user_permissions["other-property"] = {"Property": [{"doc": "Elsewhere"}]}
		for row in self.site.tables["User"]:
			user = row["name"]
			if user != "multi@alpha.ug":
				self.db.execute("insert into tabDefaultValue values(?,?,?,?)", (
					user, "Other" if user == "wrong-store" else "SiteOps Floor PIN",
					"siteops_floor_pin_hash", "" if user == "empty" else "hash-with-salt"))
		self.db.execute("insert into tabDefaultValue values(?,?,?,?)",
			("gm@alpha.ug", "SiteOps Floor PIN", "siteops_floor_pin_must_reset", "1"))
		self.assertEqual(self.listed(pos_profile="Till"), {"duty@alpha.ug"})

	def test_missing_doa_roles_fail_closed(self):
		self.db.execute("insert into tabDefaultValue values(?,?,?,?)",
			("gm@alpha.ug", "SiteOps Floor PIN", "siteops_floor_pin_hash", "hash"))
		for roles in ("", None, "System Manager"):
			self.site.tables["Approval Limit"][0]["custom_floor_override_approver_roles"] = roles
			self.assertEqual(self.listed(pos_profile="Till"), set())

	def test_legacy_hash_and_encrypted_credentials(self):
		self.floor.return_value = None  # Status script still present
		self.enroll_floor("gm@alpha.ug")
		for user in ("disabled", "web", "unencrypted"):
			self.site.tables["User"].append({"name": user, "enabled": int(user != "disabled"),
			                                 "user_type": "Website User" if user == "web" else "System User"})
			self.site.user_roles[user] = ["Hotel Admin"]
			self.db.execute("insert into `tabCashier PIN` values(?,?,?)",
			                (user, None if user == "unencrypted" else "hash", 0))
		self.db.execute("insert into __Auth values(?,?,?,?,?)", ("Cashier PIN", "unencrypted", "pin", 0, "data"))
		self.db.executemany("insert into `tabCashier PIN` values(?,?,?)", [
			("gm@alpha.ug", "hash", 0), ("finance@alpha.ug", None, 0),
			("gm.beta@beta.ug", "hash", 0), ("duty@alpha.ug", "hash", 0)])
		self.db.execute("insert into __Auth values(?,?,?,?,?)",
			("Cashier PIN", "finance@alpha.ug", "pin", 1, "ciphertext"))
		self.assertEqual(self.listed(pos_profile="Till"), {"gm@alpha.ug", "finance@alpha.ug"})
		self.db.execute("update `tabCashier PIN` set must_reset=1 where name='gm@alpha.ug'")
		self.db.execute("delete from __Auth")
		self.assertEqual(self.listed(pos_profile="Till"), set())

	def test_requester_and_context_gates(self):
		self.db.execute("insert into tabDefaultValue values(?,?,?,?)",
			("gm@alpha.ug", "SiteOps Floor PIN", "siteops_floor_pin_hash", "hash"))
		for user in ("agent", "outside", "web"):
			self.site.tables["User"].append({"name": user, "enabled": 1,
			                                 "user_type": "Website User" if user == "web" else "System User"})
		for caller in ("Administrator", "Guest", "gm@alpha.ug", "agent", "outside", "web"):
			self.site.set_user(caller)
			self.site.user_roles["agent"] = ["Kamra Agent"]
			self.site.user_permissions["outside"] = {"Company": [{"doc": "Elsewhere"}]}
			self.assertEqual(self.listed(pos_profile="Till"), set())
		self.site.set_user("desk@alpha.ug")
		self.site.flags.kamra_agent_call = True
		self.assertEqual(self.listed(pos_profile="Till"), set())
		self.site.flags.kamra_agent_call = False
		for ctx in ({}, {"pos_profile": "Unknown"}, {"pos_profile": "Till", "property": "Other"},
		            {"pos_profile": "Till", "company": "Other"}):
			self.assertEqual(self.listed(**ctx), set())
		other = "Beta Holdings Ltd"
		self.enroll_floor("gm.beta@beta.ug")
		self.site.tables["Approval Limit"].append(dict(self.site.tables["Approval Limit"][0], name=other, company=other))
		self.site.tables["POS Profile"][0]["company"] = other
		self.assertEqual(self.listed(pos_profile="Till"), set())
