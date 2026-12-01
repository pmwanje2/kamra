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
		self.floor.return_value = None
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
		for caller in ("Administrator", "Guest", "gm@alpha.ug", "agent", "outside"):
			self.site.set_user(caller)
			self.site.user_roles["agent"] = ["Kamra Agent"]
			self.site.user_permissions["outside"] = {"Company": [{"doc": "Elsewhere"}]}
			self.assertEqual(self.listed(pos_profile="Till"), set())
		self.site.set_user("desk@alpha.ug")
		for ctx in ({}, {"pos_profile": "Unknown"}, {"pos_profile": "Till", "property": "Other"},
		            {"pos_profile": "Till", "company": "Other"}):
			self.assertEqual(self.listed(**ctx), set())
		self.site.tables["POS Profile"][0]["company"] = "Other"
		self.assertEqual(self.listed(pos_profile="Till"), set())
