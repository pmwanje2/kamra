"""Approval PIN enrollment at the Kamra / SiteOps proof-consumption boundary."""

import sys
import unittest
from unittest.mock import Mock, patch

from kamra.tests.test_p53_doa_floor_pin import _FakeFrappe, _load_module


class PinCentralStepupTest(unittest.TestCase):
	def setUp(self):
		self.site = _FakeFrappe()
		self.user = self.site.session.user
		self.authz, modules = _load_module("kamra.authz", "authz.py", self.site)
		self.enterContext(patch.dict(sys.modules, modules))
		self.settings = {("System Settings", "disable_user_pass_login"): 1}
		self.site.db.get_single_value = lambda doctype, field: self.settings[doctype, field]
		self.store = self.enterContext(patch.object(self.authz, "approval_pin_enrollment_store",
		                                          return_value="horizontal"))
		self.verify = self.enterContext(patch.object(self.authz, "verify_pin_account_password"))
		self.write_local = self.enterContext(patch.object(self.authz, "write_cashier_pin"))
		self.setter = self.enterContext(patch.object(self.authz, "_call_floor_pin_script"))

	def test_password_refused_before_any_verification_or_write(self):
		for store in ("horizontal", "local"):
			with self.subTest(store=store):
				self.store.return_value = store
				with self.assertRaisesRegex(self.site.ValidationError, r"\[KMR-PIN-STEPUP-REQUIRED\]"):
					self.authz.enroll_approval_pin(self.user, "4067", "account-password")
				self.verify.assert_not_called()
				self.setter.assert_not_called()
				self.write_local.assert_not_called()

	def test_local_store_cannot_request_a_password_in_central_mode(self):
		self.store.return_value = "local"
		with self.assertRaisesRegex(self.site.ValidationError, r"\[KMR-PIN-STEPUP-REQUIRED\]"):
			self.authz.enroll_approval_pin(self.user, "4067", None)

	def test_horizontal_setter_consumes_floor_pin_proof(self):
		# Model the external setter's single-use central_reauth contract.
		proofs = {(self.user, "floor_pin")}
		shared_store = {}

		def set_with_proof(action, form):
			self.assertEqual((action, set(form)), ("set", {"pin"}))
			proof = (self.user, "floor_pin")
			if proof not in proofs:
				raise self.site.ValidationError("[SITEOPS-DOA-REAUTH]")
			proofs.remove(proof)
			shared_store[self.user, "siteops_floor_pin_hash"] = self.authz.hash_cashier_pin(form["pin"])

		self.setter.side_effect = set_with_proof
		self.authz.enroll_approval_pin(self.user, "4067", None)
		digest = shared_store[self.user, "siteops_floor_pin_hash"]
		self.assertTrue(self.authz._matches_cashier_hash("4067", digest))
		with self.assertRaisesRegex(self.site.ValidationError, "SITEOPS-DOA-REAUTH"):
			self.authz.enroll_approval_pin(self.user, "4067", None)
		self.verify.assert_not_called()
		self.write_local.assert_not_called()

	def test_password_enrollment_with_local_login_enabled(self):
		self.settings["System Settings", "disable_user_pass_login"] = 0
		self.store.return_value = "local"
		self.authz.enroll_approval_pin(self.user, "4067", "account-password")
		self.verify.assert_called_once_with(self.user, "account-password")
		self.write_local.assert_called_once_with(self.user, "4067")
