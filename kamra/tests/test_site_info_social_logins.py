"""Public login discovery, exercised without a running Frappe site."""

import sys
import unittest
from urllib.parse import parse_qsl, urlsplit
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kamra.tests.test_health_white_label import load, module


class TestSiteInfoSocialLogins(unittest.TestCase):
	def setUp(self):
		self.guest_methods = {}
		self.limited = set()

		def rate_limit(limit, seconds, **kw):
			def decorate(method):
				if limit > 0 and seconds > 0:
					self.limited.add(method)
				return method

			return decorate

		def whitelist(allow_guest=False, **kwargs):
			def decorate(method):
				if allow_guest:
					self.guest_methods[method] = kwargs.get("methods")
				return method

			return decorate

		self.frappe = Mock(conf={}, whitelist=whitelist)
		self.frappe.db.get_single_value.return_value = 0
		self.frappe.local = SimpleNamespace(message_log=[])
		self.frappe.session = SimpleNamespace(user="Guest")
		self.frappe.db.exists.side_effect = lambda dt, filters: (
			(dt == "Social Login Key" and filters in (
				{"name": "maximus", "enable_social_login": 1},
				{"name": "google", "enable_social_login": 1},
			)) or (dt == "User Social Login" and filters == {"parent": "employee", "provider": "maximus"})
		)
		self.authorize = Mock()
		self.frappe.db.get_value.return_value = None
		self.enterContext(
			patch.dict(
				sys.modules,
				{
					"frappe": self.frappe,
					"frappe.utils": Mock(get_url=lambda path: "https://hotel.example" + path),
					"frappe.utils.oauth": module("oauth", get_oauth2_authorize_url=self.authorize),
					"frappe.rate_limiter": module("rate_limiter", rate_limit=rate_limit),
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
			dict(name="fallback", provider_name="", enable_social_login=1, client_secret="private"),
			dict(name="two", provider_name="", enable_social_login=0, client_secret="private"),
		]

		def get_all(doctype, filters, fields, order_by):
			self.assertEqual(doctype, "Social Login Key")
			self.assertEqual(order_by, "name asc")
			self.assertEqual(set(fields), {"name", "provider_name"})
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
				{"name": "one", "provider_name": "Hotel ID"},
				{"name": "fallback", "provider_name": "fallback"},
			],
		)
		self.authorize.assert_not_called()

	def test_central_login_limits_seeded_guest_site_to_enabled_maximus(self):
		self.frappe.db.get_default.return_value = "1"
		for setting, central in (("0", False), ("1", True)):
			with self.subTest(setting=setting):
				self.frappe.db.get_single_value.return_value = setting
				self.frappe.get_all.side_effect = lambda dt, filters, **kw: [
					SimpleNamespace(name=name, provider_name=name)
					for name in ("google", "maximus") if filters.get("name", name) == name
				]
				info = self.api.site_info()
				self.frappe.db.get_single_value.assert_called_with("System Settings", "disable_user_pass_login")
				self.assertIs(info["central_login"], central)
				self.assertIs(info["demo_mode"], True)
				self.assertEqual([p["name"] for p in info["social_logins"]],
				                 ["maximus"] if central else ["google", "maximus"])

	def test_authenticated_shell_receives_seeded_site_flag_under_central_login(self):
		self.frappe.session.user = "employee"
		self.frappe.db.get_single_value.return_value = 1
		for seeded in ("0", "1"):
			with self.subTest(seeded=seeded):
				self.frappe.db.get_default.return_value = seeded
				info = self.api.site_info()
				self.assertIs(info["central_login"], True)
				self.assertIs(info["demo_mode"], seeded == "1")

	def test_staff_metadata_never_queries_providers(self):
		self.frappe.session.user = "employee"
		self.frappe.get_all.return_value = []
		self.assertEqual(self.api.site_info()["social_logins"], [])
		self.frappe.get_all.assert_not_called()
		self.authorize.assert_not_called()

	def start(self, provider):
		self.assertTrue(hasattr(self.api, "start_social_login"), "missing click-time endpoint")
		return self.api.start_social_login(provider)

	def test_start_issues_a_new_url_for_each_click_and_uses_site_mount(self):
		for white_label, mount in ((0, "/kamra"), (1, "/hotel")):
			self.frappe.conf["kamra_white_label"] = white_label
			self.authorize.return_value = f"https://id.example/start?state={white_label}"
			self.assertEqual(self.start("maximus"), {"auth_url": self.authorize.return_value + "&prompt=login"})
			self.authorize.assert_called_with("maximus", redirect_to=mount)
		self.assertEqual(self.authorize.call_count, 2)
		self.assertEqual(self.guest_methods[self.api.start_social_login], ["POST"])
		self.assertIn(self.api.start_social_login, self.limited)

	def test_start_rejects_disabled_or_unknown_provider_without_issuing_state(self):
		self.assertFalse(self.start("disabled").get("auth_url"))
		self.authorize.assert_not_called()

	def test_start_removes_only_private_messages_added_by_provider_failure(self):
		def throw_with_message(*args, **kwargs):
			self.frappe.local.message_log.append("private decryption error")
			raise ValueError("private decryption error")

		self.frappe.local.message_log.append("existing public message")
		self.authorize.side_effect = throw_with_message
		self.assertFalse(self.start("maximus").get("auth_url"))
		self.assertEqual(self.frappe.local.message_log, ["existing public message"])
		self.frappe.logger.return_value.warning.assert_called_once()

	def test_start_enforces_transport_before_returning_url(self):
		for url in ("http://id.example", "//id.example", "javascript:void(0)", "http://localhost.evil"):
			with self.subTest(url=url):
				self.authorize.return_value = url
				self.assertFalse(self.start("maximus").get("auth_url"))
		for url in ("http://localhost:9000/start", "http://127.0.0.1/start", "/authorize"):
			with self.subTest(url=url):
				self.authorize.return_value = url
				self.assertEqual(self.start("maximus"), {"auth_url": url + "?prompt=login"})

	def test_unavailable_configuration_leaves_local_login_available(self):
		self.frappe.get_all.side_effect = RuntimeError("configuration unavailable")
		self.assertEqual(self.api.site_info()["social_logins"], [])

	def test_start_replaces_all_existing_prompts(self):
		self.authorize.return_value = "/auth?prompt=none&state=a%2Bb&prompt=login&scope=x&scope=y#end"
		url = urlsplit(self.start("maximus")["auth_url"])
		self.assertCountEqual(parse_qsl(url.query), [
			("prompt", "login"), ("state", "a+b"), ("scope", "x"), ("scope", "y")
		])
		self.assertEqual(url.fragment, "end")

	def test_site_info_omits_idp_logout_url_and_helper_is_removed(self):
		self.assertFalse(hasattr(self.api, "_idp_logout_url"))
		self.frappe.db.get_value.return_value = ("https://id.example/realms/staff/", "hotel")
		self.frappe.get_all.return_value = []
		for user in ("Guest", "Administrator", "employee", "local"):
			with self.subTest(user=user):
				self.frappe.db.exists.reset_mock()
				self.frappe.session.user = user
				info = self.api.site_info()
				self.assertNotIn("idp_logout_url", info)
				self.frappe.db.exists.assert_not_called()

	def test_google_authorization_url_is_preserved(self):
		for query in ("state=a%20b", "state=x&prompt=select_account"):
			with self.subTest(query=query):
				self.authorize.return_value = "https://id.example/start?" + query
				self.assertEqual(self.start("google")["auth_url"], self.authorize.return_value)

	def test_policy_lookup_error_hides_password_fallbacks_without_idp_logout_url(self):
		self.frappe.db.get_single_value.side_effect = RuntimeError("settings unavailable")
		self.frappe.session.user = "employee"
		self.frappe.db.get_value.return_value = ("https://id.example", "hotel")
		self.frappe.db.get_default.return_value = "1"
		info = self.api.site_info()
		self.assertNotIn("idp_logout_url", info)
		self.assertIs(info["login_policy_error"], True)
		self.assertIs(info["central_login"], True)
		self.assertEqual(info["social_logins"], [])
		self.assertIs(info["demo_mode"], True)

	def test_paired_floor_device_cookie_hides_all_social_providers_when_not_central_login(self):
		self.frappe.db.get_single_value.return_value = 0
		self.frappe.get_all.side_effect = lambda dt, filters, **kw: [
			SimpleNamespace(name=name, provider_name=name.title())
			for name in ("google", "maximus") if filters.get("name", name) == name
		]
		self.frappe.local.request = SimpleNamespace(cookies={"ury_floor_device": "paired-token-123"})
		info = self.api.site_info()
		self.assertIs(info["central_login"], False)
		self.assertIs(info["paired_floor_device"], True)
		self.assertEqual(info["social_logins"], [])

		# Blank or whitespace cookie does not mark the browser as paired.
		for raw_cookie in ("", "   "):
			with self.subTest(raw_cookie=raw_cookie):
				self.frappe.local.request = SimpleNamespace(cookies={"ury_floor_device": raw_cookie})
				unpaired = self.api.site_info()
				self.assertIs(unpaired["paired_floor_device"], False)
				self.assertEqual([p["name"] for p in unpaired["social_logins"]], ["google", "maximus"])

	def test_paired_floor_device_cookie_blocks_all_providers_at_start_when_not_central_login(self):
		self.frappe.db.get_single_value.return_value = 0
		self.frappe.local.request = SimpleNamespace(cookies={"ury_floor_device": "paired-token-123"})
		self.authorize.return_value = "https://id.example/start?state=1"
		self.assertEqual(self.start("maximus"), {"auth_url": None})
		self.assertEqual(self.start("google"), {"auth_url": None})
		self.authorize.assert_not_called()

	def test_paired_floor_device_cookie_keeps_maximus_when_central_login_enabled(self):
		self.frappe.db.get_single_value.return_value = 1
		self.frappe.get_all.side_effect = lambda dt, filters, **kw: [
			SimpleNamespace(name=name, provider_name=name.title())
			for name in ("google", "maximus") if filters.get("name", name) == name
		]
		self.frappe.local.request = SimpleNamespace(cookies={"ury_floor_device": "paired-token-123"})
		info = self.api.site_info()
		self.assertIs(info["central_login"], True)
		self.assertIs(info["paired_floor_device"], True)
		self.assertEqual([p["name"] for p in info["social_logins"]], ["maximus"])
		self.authorize.return_value = "https://id.example/start?state=1"
		self.assertEqual(self.start("maximus"), {"auth_url": "https://id.example/start?state=1&prompt=login"})

	def test_central_login_rejects_another_enabled_key_at_start(self):
		self.frappe.db.get_single_value.return_value = 1
		self.authorize.return_value = "/authorize/google"
		self.assertFalse(self.start("google").get("auth_url"))
		self.authorize.assert_not_called()
