from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase

from kamra import assistant


class TestAssistantPOS(IntegrationTestCase):
	pos_tools = {"outlets", "outlet_dashboard", "outlet_menu", "wastage_report"}

	def test_discovery_follows_pos_ownership(self):
		with patch.object(frappe, "get_roles", return_value=["Hotel Admin"]):
			for url in ("/pos", None):
				with self.subTest(url=url), patch("kamra.erp_books.erp_pos_url", return_value=url):
					names = {tool["function"]["name"] for tool in assistant._tool_defs()}
					self.assertIn("front_desk_today", names)
					self.assertEqual(names & self.pos_tools, set() if url else self.pos_tools)

	def test_dispatch_follows_pos_ownership(self):
		endpoint = Mock(return_value=[], _kamra_roles={"Hotel Admin"})
		self.enterContext(patch.object(assistant, "_resolve", return_value=endpoint))
		self.enterContext(patch.object(frappe, "get_roles", return_value=["Hotel Admin"]))
		self.enterContext(patch.object(frappe, "get_cached_value", return_value="USD"))
		for tool in sorted(self.pos_tools):
			args = {"outlet": "Test Outlet"} if tool in {"outlet_dashboard", "outlet_menu"} else {}
			endpoint.reset_mock()
			with self.subTest(tool=tool, external=True), patch("kamra.erp_books.erp_pos_url", return_value="/pos"):
				with self.assertRaises(frappe.PermissionError):
					assistant._run_tool(tool, args, "Hotel")
				endpoint.assert_not_called()
			with self.subTest(tool=tool, external=False), patch("kamra.erp_books.erp_pos_url", return_value=None):
				endpoint.reset_mock()
				self.assertEqual(assistant._run_tool(tool, args, "Hotel"), [])
				endpoint.assert_called_once()
