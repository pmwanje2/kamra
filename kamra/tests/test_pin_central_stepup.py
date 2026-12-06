"""Approval PIN enrollment at the Kamra / SiteOps proof-consumption boundary."""

import runpy
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kamra.tests.test_p53_doa_floor_pin import KAMRA, _FakeFrappe, _load_module


LOGIN_SETTING = {"doctype": "System Settings", "field": "disable_user_pass_login"}


def set_login_setting(site, raw):
	site.tables["Singles"] = [] if raw is None else [{**LOGIN_SETTING, "value": raw}]
	# Frappe casts Check fields on the singleton API, including missing/malformed values.
	try:
		cast_value = int(raw)
	except (TypeError, ValueError):
		cast_value = 0
	site.db.get_single_value = Mock(return_value=cast_value)


class PinCentralStepupTest(unittest.TestCase):
	def start_patch(self, patcher):
		result = patcher.start()
		self.addCleanup(patcher.stop)
		return result

	def setUp(self):
		self.site = _FakeFrappe()
		self.user = self.site.session.user
		self.authz, modules = _load_module("kamra.authz", "authz.py", self.site)
		self.start_patch(patch.dict(sys.modules, modules))
		set_login_setting(self.site, 1)
		self.store = self.start_patch(patch.object(self.authz, "approval_pin_enrollment_store",
		                                          return_value="horizontal"))
		self.verify = self.start_patch(patch.object(self.authz, "verify_pin_account_password"))
		self.write_local = self.start_patch(patch.object(self.authz, "write_cashier_pin"))
		self.setter = self.start_patch(patch.object(self.authz, "_call_floor_pin_script"))

	def test_password_refused_before_any_verification_or_write(self):
		for store in ("horizontal", "local"):
			with self.subTest(store=store):
				self.store.return_value = store
				self.assert_password_stepup_required()

	def assert_password_stepup_required(self):
		self.verify.reset_mock()
		self.setter.reset_mock()
		self.write_local.reset_mock()
		with self.assertRaisesRegex(self.site.ValidationError, r"\[KMR-PIN-STEPUP-REQUIRED\]"):
			self.authz.enroll_approval_pin(self.user, "4067", "account-password")
		self.verify.assert_not_called()
		self.setter.assert_not_called()
		self.write_local.assert_not_called()

	def test_indeterminate_setting_refuses_password(self):
		for value in (None, "", 0.0, "00", "bad", "1", True):
			with self.subTest(value=value):
				set_login_setting(self.site, value)
				self.assert_password_stepup_required()

	def test_setting_lookup_failure_refuses_password(self):
		set_login_setting(self.site, "0")
		with patch.object(self.site.db, "get_value", side_effect=RuntimeError("lookup failed")):
			self.assert_password_stepup_required()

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
		self.store.return_value = "local"
		for value in (0, "0", False):
			with self.subTest(value=value):
				set_login_setting(self.site, value)
				self.authz.enroll_approval_pin(self.user, "4067", "account-password")
				self.verify.assert_called_once_with(self.user, "account-password")
				self.write_local.assert_called_once_with(self.user, "4067")
				self.verify.reset_mock()
				self.write_local.reset_mock()


class CashierPinDocumentStepupTest(unittest.TestCase):
	def test_request_save_requires_stepup_before_password_check_or_hash_assignment(self):
		site = _FakeFrappe()
		user = site.session.user
		authz, modules = _load_module("kamra.authz", "authz.py", site)
		modules["kamra.authz"] = authz
		modules["frappe.model.document"] = SimpleNamespace(Document=SimpleNamespace)
		passwords = modules["frappe.utils.password"]
		passwords.check_password = Mock()
		passwords.remove_encrypted_password = Mock()
		site.local.request = SimpleNamespace(path="/api/resource/Cashier PIN")
		with (
			patch.dict(sys.modules, modules),
			patch.object(authz, "require_pin_identity", return_value=user),
			patch.object(authz, "pin_password_locked_until", return_value=None),
			patch.object(authz, "_record_pin_attempt"),
			patch.object(authz, "_revoke_horizontal_floor_pin"),
		):
			controller = runpy.run_path(str(KAMRA / "kamra/doctype/cashier_pin/cashier_pin.py"))["CashierPIN"]
			for value in (1, None, "bad"):
				with self.subTest(setting=value):
					set_login_setting(site, value)
					site.local.form_dict.update(current_password="account-password")
					doc = controller(user=user, pin="4067", pin_hash="existing-hash", is_new=lambda: True)
					with self.assertRaisesRegex(site.ValidationError, r"\[KMR-PIN-STEPUP-REQUIRED\]"):
						doc.validate()
					passwords.check_password.assert_not_called()
					self.assertEqual(doc.pin_hash, "existing-hash")
					site.db.get_single_value.assert_not_called()
