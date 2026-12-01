"""Public login discovery, exercised without a running Frappe site."""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kamra.tests.test_health_white_label import load, module


class TestSiteInfoSocialLogins(unittest.TestCase):
	def setUp(self):
		self.guest_methods = set()

		def whitelist(allow_guest=False, **kwargs):
			def decorate(method):
				if allow_guest:
					self.guest_methods.add(method)
				return method

			return decorate

		self.frappe = Mock(conf={}, whitelist=whitelist)
		self.authorize = Mock()
		self.enterContext(
			patch.dict(
				sys.modules,
				{
					"frappe": self.frappe,
					"frappe.utils": Mock(),
					"frappe.utils.oauth": module("oauth", get_oauth2_authorize_url=self.authorize),
					"frappe.rate_limiter": module("rate_limiter", rate_limit=lambda **kw: lambda f: f),
					**{
						f"kamra.{name}": Mock()
						for name in (
							"authz",
							"booking_slugs",
							"install",
							"labels",
							"precheckin_links",
						)
					},
				},
			)
		)
		self.enterContext(patch.dict(sys.modules, {"kamra.branding": load("branding")}))
		self.api = load("public_api")
		self.api._brand = lambda: {"brand_logo": None}
		self.api.brand_context = lambda logo: {"white_label": self.api.white_label()}

	def test_guest_receives_only_public_fields_of_enabled_providers(self):
		self.assertIn(self.api.site_info, self.guest_methods)
		rows = [
			dict(name="one", provider_name="Hotel ID", enable_social_login=1, client_secret="private"),
			dict(name="two", provider_name="", enable_social_login=0, client_secret="private"),
		]

		def get_all(doctype, filters, fields, order_by):
			self.assertEqual(doctype, "Social Login Key")
			self.assertEqual(order_by, "name asc")
			return [
				SimpleNamespace(**{key: row[key] for key in fields})
				for row in rows
				if all(row[k] == v for k, v in filters.items())
			]

		self.frappe.get_all.side_effect = get_all
		self.authorize.return_value = "/authorize/one"
		self.assertEqual(
			self.api.site_info()["social_logins"],
			[
				{"name": "one", "provider_name": "Hotel ID", "auth_url": "/authorize/one"},
			],
		)
		self.authorize.assert_called_once_with("one", redirect_to="/kamra")

	def test_bad_provider_does_not_hide_following_provider_with_fallback_name(self):
		self.frappe.get_all.return_value = [SimpleNamespace(name=k, provider_name="") for k in ("a", "b")]
		self.frappe.conf["kamra_white_label"] = 1
		self.authorize.side_effect = [ValueError("private error"), "/authorize/b"]
		self.assertEqual(
			self.api.site_info()["social_logins"],
			[
				{"name": "b", "provider_name": "b", "auth_url": "/authorize/b"},
			],
		)

		self.authorize.assert_called_with("b", redirect_to="/hotel")

	def test_unavailable_configuration_leaves_local_login_available(self):
		self.frappe.get_all.side_effect = RuntimeError("configuration unavailable")
		self.assertEqual(self.api.site_info()["social_logins"], [])
