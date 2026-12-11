"""Site-less compatibility checks for the v2.8.0 carrier.

Bench tests cover Frappe's runtime permissions and database integration.
"""

import ast
import hashlib
import json
import re
import runpy
import sys
import unittest
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


def functions(filename):
	return {
		node.name: node
		for node in ast.parse((KAMRA / filename).read_text(encoding="utf-8")).body
		if isinstance(node, ast.FunctionDef)
	}


class TestV280CarrierContract(unittest.TestCase):
	def test_foreign_payment_amount_returns_bound_quote(self):
		ledger = functions("ledger.py")
		payment_rate = ledger["payment_rate"]
		self.assertIn("amount", [arg.arg for arg in payment_rate.args.args])

		# Execute the real calculation without importing the bench-bound ledger.
		row = SimpleNamespace(rate_date="2026-11-21", source="Online", market_rate=4032.258064516,
			buy_rate=3951.612903226, sell_rate=4112.903225806, max_exchange=500.0)
		row.get = lambda key: getattr(row, key, None)
		numbers = ModuleType("babel.numbers")
		numbers.get_currency_precision = {"UGX": 0}.__getitem__
		from kamra.tests.test_fx_erp_rounding_parity import make_frappe_flt

		frappe_flt = make_frappe_flt()
		utils = ModuleType("frappe.utils")
		utils.add_days = lambda value, days: str(date.fromisoformat(value) + timedelta(days=days))
		utils.getdate = lambda value: date.fromisoformat(str(value))
		utils.flt = frappe_flt
		def _throw(msg, *a, **k):
			raise ValueError(msg)
		namespace = {
			"frappe": SimpleNamespace(get_all=lambda *args, **kwargs: [row], throw=_throw, _=lambda s: s),
			"_": lambda s: s,
			"home_currency": lambda property: "UGX",
			"get_business_date": lambda property: "2026-11-21",
			"_settlement_window": lambda: 1,
			"settlement_rate": lambda p, c, d: dict(rate=4198.45, rate_date=d, rate_type="M",
				rate_source="Currency Exchange", valid_through=d),
			"flt": frappe_flt,
			"Decimal": Decimal,
			"ROUND_HALF_UP": ROUND_HALF_UP,
			"hashlib": hashlib,
			"json": json,
		}
		payment_rate.decorator_list = []
		module = ast.Module(
			body=[ledger[name] for name in ("_settlement_rate", "_tender_currencies", "_payment_fx_age", "_money", "round_cents", "fx_to_home", "payment_rate") if name in ledger],
			type_ignores=[],
		)
		with patch.dict(sys.modules, {
			"frappe.utils": utils,
			"babel.numbers": numbers,
			"kamra.cashier": SimpleNamespace(cashier_allowed_modes=lambda p: None),
			"kamra.localization": SimpleNamespace(
				tender_modes=lambda p: None,
				foreign_cash_posting_mode=lambda p: "Foreign Cash",
				_matrix_allows=lambda *a, **k: True,
			),
			"kamra.masters": SimpleNamespace(
				disabled_payment_methods=lambda p: set(),
				is_system_payment_method=lambda mode, p=None: False,
				payment_tender_type=lambda mode, p=None: mode,
			),
			"kamra.settings": SimpleNamespace(list_setting=lambda p, k: ["USD"], get_setting=lambda p, k, d=0: d),
		}):
			exec(compile(module, str(KAMRA / "ledger.py"), "exec"), namespace)
			quote = namespace["payment_rate"]("Test Hotel", "USD", amount=130)
			other = namespace["payment_rate"]("Test Hotel", "USD", amount=131)
		# 130 * 4198.45 = 545,798.5 -> 545,798 under Frappe default "Banker's Rounding (legacy)"
		self.assertEqual((quote["rate"], quote["home_amount"]), (4198.45, 545798))
		self.assertRegex(quote["quote_id"], r"^[0-9a-f]{64}$")
		self.assertNotEqual(quote["quote_id"], other["quote_id"])

	def test_erp_bridge_entry_points_are_whitelisted(self):
		for filename, name in (
			("api.py", "erp_correction_context"),
			("authz.py", "list_supervisors"),
			("authz.py", "verify_supervisor_approval"),
		):
			with self.subTest(method=name):
				function = functions(filename).get(name)
				self.assertIsNotNone(function, f"{name} is missing from {filename}")
				self.assertIn(
					"frappe.whitelist",
					[ast.unparse(d.func) for d in function.decorator_list if isinstance(d, ast.Call)],
				)

	def test_closed_folio_line_target_is_preserved(self):
		self.assertIn("open_line_target", tuple(functions("folio.py")))

	def test_password_reset_stays_with_central_sign_in(self):
		for redirect in runpy.run_path(str(KAMRA / "hooks.py"))["website_redirects"]:
			self.assertIsNone(re.match(redirect["source"], "/update-password"), redirect)

	def test_upstream_night_prices_survive_walk_in(self):
		api = functions("api.py")
		for method in ("get_quote", "create_booking", "walk_in"):
			with self.subTest(method=method):
				args = api[method].args
				self.assertIn("night_prices", [arg.arg for arg in args.args + args.kwonlyargs])
		self.assertTrue(
			any(
				node.arg == "night_prices" and isinstance(node.value, ast.Name) and node.value.id == "night_prices"
				for call in ast.walk(api["walk_in"])
				if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in ("create_booking", "_create_booking")
				for node in call.keywords
			),
			"walk_in must forward night_prices to the booking writer",
		)
