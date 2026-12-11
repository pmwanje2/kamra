"""Exercise the cashier, desk and POS entry points without a Frappe site."""
import ast
import hashlib
import json
import sys
import unittest
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from unittest.mock import patch

from kamra.tests.test_fx_erp_rounding_parity import make_frappe_flt
from kamra.tests.test_v280_carrier_contract import functions


class Row(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


def load_functions(filename, names, context):
	source = functions(filename)
	nodes = [source[name] for name in names.split() if name in source]
	for node in nodes:
		node.decorator_list = []
	exec(compile(ast.Module(nodes, []), filename, "exec"), context)


class BookRateTests(unittest.TestCase):
	def setUp(self):
		self.day = "2026-12-04"
		self.window = 7
		self.matrix = [{"mode": "Cash", "currencies": ["USD"]}]
		self.allowed = None
		self.book = {"USD": "4198.45", "EUR": "4400.50", "GBP": "5150.15"}
		self.desk = Row(currency="USD", rate_date=self.day, market_rate=4262.604118,
		                source="Online", buy_rate=4210, sell_rate=4300, max_exchange=0, service_tax_pct=0)
		def lookup(table, filters, **kwargs):
			if table == "Exchange Rate":
				return [self.desk] if filters.get("currency", "USD") == "USD" else []
			self.assertEqual(table, "Currency Exchange")
			self.assertEqual((filters["to_currency"], filters["for_selling"], filters["state"]), ("UGX", 1, "Approved"))
			code = filters["from_currency"]
			if code in self.book and filters["date"][1][0] <= "2026-12-01" <= filters["date"][1][1]:
				return [Row(exchange_rate=self.book[code], date="2026-12-01")]
			return []

		def throw(msg):
			raise ValueError(msg)

		def add_days(day, days):
			return str(date.fromisoformat(str(day)) + timedelta(days=days))

		frappe_flt = make_frappe_flt()
		self.flt = frappe_flt
		frappe = SimpleNamespace(get_all=lookup, throw=throw, ValidationError=ValueError, _=str,
		                         db=SimpleNamespace(exists=lambda *a: True, get_value=lambda *a, **k: self.desk))
		ns = dict(frappe=frappe, get_business_date=lambda p: self.day, home_currency=lambda p: "UGX",
		          property_currency=lambda p: "UGX", _settlement_window=lambda: self.window, _fx_stale_window=lambda: self.window,
		          workflow_state_field=lambda dt: "state", getdate=lambda d: date.fromisoformat(str(d)),
		          add_days=add_days, flt=frappe_flt, Decimal=Decimal, ROUND_HALF_UP=ROUND_HALF_UP,
		          minor_unit=lambda p: Decimal(1), _EXCHANGE_STORAGE_LIMIT=10**12,
		          _posting_currencies=lambda *a: set(self.book), hashlib=hashlib, json=json)
		load_functions("pricing.py", "_dec posting_fx_rate", ns)
		load_functions("ledger.py", "_money round_cents fx_to_home _settlement_rate _settlement_terms _tender_currencies _payment_fx_age settlement_rate payment_rate list_exchange_rates currency_calculator validate_exchange_terms", ns)
		load_functions("pos_interface.py", "_convert_to_home", ns)
		self.fn = SimpleNamespace(**ns)
		def _matrix_allows(matrix, mode, currency, tender_type, *, property, home):
			if currency == home and tender_type == "Foreign Cash":
				return False
			if currency != home and tender_type not in ("Cash", "Foreign Cash", "Bank Transfer"):
				return False
			return matrix is None or any(row["mode"] == mode and currency in row["currencies"] for row in matrix)

		self.enterContext(patch.dict(sys.modules, {
			"frappe": frappe, "frappe.utils": SimpleNamespace(add_days=add_days, flt=frappe_flt, getdate=lambda d: date.fromisoformat(str(d))),
			"babel.numbers": SimpleNamespace(get_currency_precision=lambda c: 0 if c == "UGX" else 2),
			"kamra.ledger": self.fn, "kamra.business_date": self.fn,
			"kamra.cashier": SimpleNamespace(cashier_allowed_modes=lambda p: self.allowed),
			"kamra.settings": SimpleNamespace(list_setting=lambda p, key: ["gbp"], get_setting=lambda p, key, default=0: default),
			"kamra.localization": SimpleNamespace(
				tender_modes=lambda p: self.matrix,
				foreign_cash_posting_mode=lambda p: "Foreign Cash",
				_matrix_allows=_matrix_allows,
			),
			"kamra.masters": SimpleNamespace(
				disabled_payment_methods=lambda p: set(),
				is_system_payment_method=lambda mode, p=None: mode in ("Cash", "Foreign Cash", "Card", "Bank Transfer"),
				payment_tender_type=lambda mode, p=None: "Bank Transfer" if mode == "Wire" else mode,
			),
			"kamra.pricing": SimpleNamespace(**ns, _minor_unit=lambda c: 2,
			    posting_fx_status=lambda p,c,d: dict(currency=c, rate=float(self.book[c]), date="2026-12-01", status="Available")),
		}))

	def quote(self, code="USD", amount=38):
		return self.fn.payment_rate("Tankhill", code, amount)

	def test_tankhill(self):
		q = self.quote()
		self.assertEqual((q["rate"], q["home_amount"]), (4198.45, 159541))

	def test_after_audit(self):
		self.day = "2026-12-05"
		q = self.quote()
		self.assertEqual((q["rate"], q["valid_through"]), (4198.45, "2026-12-07"))

	def test_last_valid_day_and_expiry(self):
		self.day = "2026-12-07"
		q = self.quote()
		self.assertEqual((q["rate_type"], q["rate_source"], q["rate_date"], q["valid_through"]),
		                 ("M", "Currency Exchange", "2026-12-01", self.day))
		self.day = "2026-12-08"
		with self.assertRaisesRegex(ValueError, "KMR-FX-001.*Currency Exchange"):
			self.quote()

	def test_quote_binds_validity_window(self):
		original = self.quote()
		self.window = 8
		self.assertNotEqual(original["quote_id"], self.quote()["quote_id"])

	def test_desk_limit_still_applies(self):
		self.desk.max_exchange = 38
		self.assertEqual(self.quote()["max_exchange"], 38)
		with self.assertRaisesRegex(ValueError, "HSP-CASHIER-FX-LIMIT"):
			self.quote(amount=39)

	def test_minor_units(self):
		self.matrix = [{"mode": "Cash", "currencies": list(self.book)}]
		for code in self.book:
			rate, _ = self.fn.posting_fx_rate("Tankhill", code, self.day)
			for amount in range(1, 1001):
				q = self.quote(code, amount)
				self.assertEqual(q["rate"], float(rate))
				self.assertEqual(q["home_amount"], self.flt(self.flt(amount, 2) * self.flt(rate, 9), 0))

	def test_missing(self):
		del self.book["USD"]
		with self.assertRaisesRegex(ValueError, "KMR-FX-001.*Currency Exchange"):
			self.quote()

	def test_currency_desk(self):
		for direction, expected in (("Buy", 4210), ("Sell", 4300)):
			self.assertEqual(self.fn.currency_calculator("Tankhill", "USD", 1, direction)["exchange_rate"], expected)

	def test_pos(self):
		result = self.fn._convert_to_home("Tankhill", 38, "USD")
		self.assertEqual(result, (159541, "UGX", None))
		self.assertEqual(result[0], self.quote()["home_amount"])
		self.assertEqual(self.fn._convert_to_home("Tankhill", 2.345, "USD")[0], self.quote(amount=2.345)["home_amount"])

	def test_tender_matrix(self):
		out = self.fn.list_exchange_rates("Tankhill")
		self.assertIs(out["settlement_rates"], out["tender_rates"])
		self.assertEqual({r["currency"]: r["tenderable"] for r in out["settlement_rates"]},
		                 {"EUR": False, "GBP": False, "USD": True})

	def test_tender_picker_after_audit(self):
		self.day = "2026-12-05"
		listed = self.fn.list_exchange_rates("Tankhill")
		self.assertIn(("USD", "2026-12-01"), [(r["currency"], r["rate_date"]) for r in listed["tender_rates"]])

	def test_desk_rows_identify_only_desk_rates(self):
		row, = self.fn.list_exchange_rates("Tankhill")["rates"]
		self.assertNotIn("settlement_rate", row)
		self.assertEqual((row["buy_rate"], row["sell_rate"]), (4210, 4300))

	def tenderable(self):
		rows = self.fn.list_exchange_rates("Tankhill")["settlement_rates"]
		return {r["currency"] for r in rows if r["tenderable"]}

	def test_absent_matrix_uses_configured_currencies(self):
		self.matrix = None
		self.assertEqual(self.tenderable(), {"GBP"})
		self.matrix = []
		self.assertEqual(self.tenderable(), set())

	def test_matrix_respects_cashier_allowed_modes(self):
		self.matrix.append({"mode": "Wire", "currencies": ["EUR"]})
		self.allowed = ["Wire"]
		self.assertEqual(self.tenderable(), {"EUR"})
		self.allowed = []
		self.assertEqual(self.tenderable(), set())
