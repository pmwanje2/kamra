"""RED->GREEN tests for Kamra PR K-TENDER (P2-04b tenderable payment_rate gate KMR-FX-003 + P1-06 FX age).

Covers §10, §8.2, and §1.3 of the Custom Rates & Multi-Currency blueprint:
- Extract `_tender_currencies(property, mode=None)` from `kamra/ledger.py`.
- `payment_rate(property, currency, amount=..., mode=...)`:
  - When `amount` is given for a currency NOT tenderable for the property (or for the
    specified `mode`), refuses with ADR-0058 code `KMR-FX-003` and mints NO `quote_id`.
  - When `amount` is given for a tenderable currency, succeeds and returns `quote_id`,
    `home_amount`, AND FX staleness metadata (`rate_date`, `age_days`, `stale`).
  - Display-only calls (`amount is None` and `folio_in_currency`) continue working
    unchanged even for non-tenderable currencies AND return `rate_date`, `age_days`, `stale`.
  - Staleness uses the exact `fx_stale_warning_days` semantics from K-RATE-GUARD (#193):
    `age_days = max(0, (business_date - rate_date).days)`,
    `stale = bool(fx_stale_warning_days > 0 and age_days > fx_stale_warning_days)`.
  - `list_exchange_rates` also enriches `settlement_rates` / `tender_rates` with
    `age_days` and `stale`.

Runs both siteless (`python3 -m unittest kamra.tests.test_payment_rate_tenderable`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import unittest
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from kamra.tests.test_fx_erp_rounding_parity import make_frappe_flt

KAMRA = Path(__file__).resolve().parents[1]


class _ValidationError(Exception):
	pass


class _Row(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


def _load_optional_functions(filename: str, names: tuple[str, ...], ns: dict) -> set[str]:
	tree = ast.parse((KAMRA / filename).read_text(encoding="utf-8"))
	by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
	loaded = set()
	nodes = []
	for name in names:
		if name in by_name:
			node = by_name[name]
			node.decorator_list = []
			nodes.append(node)
			loaded.add(name)
	if nodes:
		exec(compile(ast.Module(body=nodes, type_ignores=[]), str(KAMRA / filename), "exec"), ns)
	return loaded


class TestPaymentRateTenderableSiteless(unittest.TestCase):
	"""Siteless stdlib tests for `_tender_currencies`, `KMR-FX-003`, and FX staleness on `payment_rate`."""

	def setUp(self):
		self.prop = "Tankhill Inn"
		self.home = "UGX"
		self.business_date = "2026-12-10"
		self.window = 14
		self.warning_days = 1
		self.fx_currencies = ["USD"]
		self.matrix: list[dict] | None = [
			{"mode": "Cash", "currencies": ["UGX", "USD"]},
			{"mode": "Card", "currencies": ["UGX"]},
		]
		self.allowed_modes: list[str] | None = None
		self.disabled_methods: set[str] = set()
		self.rates = {
			"USD": (4198.45, "2026-12-01"),  # 9 days old
			"EUR": (4545.45, "2026-12-10"),  # today (0 days)
			"GBP": (5434.78, "2026-12-09"),  # 1 day old (exact boundary when warning=1)
		}
		self.tender_types = {
			"Cash": "Cash",
			"Foreign Cash": "Foreign Cash",
			"Card": "Card",
			"Bank Transfer": "Bank Transfer",
			"Mobile Money": "Instant",
		}
		self.folio_doc = _Row(name="FOL-1", property=self.prop, grand_total=419845.0, balance=419845.0)

		def throw(msg, exc=_ValidationError, title=None):
			raise exc(msg)

		def add_days(day, days):
			return str(date.fromisoformat(str(day)) + timedelta(days=days))

		def getdate(val):
			return date.fromisoformat(str(val))

		self.flt = make_frappe_flt()
		self.frappe = SimpleNamespace(
			ValidationError=_ValidationError,
			PermissionError=PermissionError,
			throw=throw,
			_=lambda s: s,
			get_all=lambda dt, **k: [],
			get_doc=lambda dt, name: self.folio_doc,
			db=SimpleNamespace(exists=lambda *a, **k: False),
		)

		def settlement_rate(prop, currency, day):
			rate, eff = self.rates[currency]
			return {
				"rate": float(rate),
				"rate_type": "M",
				"rate_source": "Currency Exchange",
				"rate_date": eff,
				"valid_through": add_days(eff, self.window - 1),
			}

		self.ns = {
			"frappe": self.frappe,
			"_": lambda s: s,
			"flt": self.flt,
			"cint": lambda v: int(v or 0),
			"Decimal": Decimal,
			"ROUND_HALF_UP": ROUND_HALF_UP,
			"ROUND_UP": ROUND_UP,
			"hashlib": hashlib,
			"json": json,
			"getdate": getdate,
			"home_currency": lambda prop: self.home,
			"get_business_date": lambda prop: self.business_date,
			"_settlement_window": lambda: self.window,
			"_settlement_terms": lambda rate, eff, win: {
				"rate": float(rate),
				"rate_type": "M",
				"rate_source": "Currency Exchange",
				"rate_date": eff,
				"valid_through": add_days(eff, win - 1),
			},
			"_settlement_places": lambda hp, bal: hp,
			"_posting_currencies": lambda *a: set(self.rates),
			"settlement_rate": settlement_rate,
		}
		self.loaded = _load_optional_functions(
			"ledger.py",
			(
				"_money",
				"round_cents",
				"fx_to_home",
				"home_to_fx",
				"_tender_currencies",
				"_payment_fx_age",
				"list_exchange_rates",
				"payment_rate",
				"folio_in_currency",
			),
			self.ns,
		)

		def foreign_cash_mapping(prop, rows):
			if rows is None:
				return "Foreign Cash"
			if any(r["mode"] == "Foreign Cash" for r in rows):
				return "Foreign Cash"
			return "Cash"

		def _currency_allows(tender_type, currency, home, *, mapped=False):
			if currency == home:
				return tender_type != "Foreign Cash"
			return tender_type in ("Cash", "Foreign Cash", "Bank Transfer") or (mapped and tender_type == "Card")

		def _matrix_allows(matrix, mode, currency, tender_type, *, property, home):
			if not _currency_allows(tender_type, currency, home, mapped=matrix is not None):
				return False
			if currency != home and tender_type in ("Cash", "Foreign Cash") and mode in self.tender_types:
				mapped = foreign_cash_mapping(property, matrix)
				if mapped is None:
					return False
				mode = mapped
			return matrix is None or any(row["mode"] == mode and currency in row["currencies"] for row in matrix)

		self.enterContext(
			patch.dict(
				sys.modules,
				{
					"frappe": self.frappe,
					"frappe.utils": SimpleNamespace(add_days=add_days, flt=self.flt, getdate=getdate),
					"babel.numbers": SimpleNamespace(
						get_currency_precision=lambda c: 0 if c == "UGX" else 2,
					),
					"kamra.cashier": SimpleNamespace(
						cashier_allowed_modes=lambda prop: self.allowed_modes,
					),
					"kamra.settings": SimpleNamespace(
						list_setting=lambda prop, key: list(self.fx_currencies) if key == "fx_currencies" else [],
						get_setting=lambda prop, key, default=0: (
							self.warning_days if key == "fx_stale_warning_days" else default
						),
					),
					"kamra.localization": SimpleNamespace(
						FOREIGN_CURRENCY_TENDER_TYPES=("Cash", "Foreign Cash", "Bank Transfer"),
						tender_modes=lambda prop: self.matrix,
						_foreign_cash_mapping=foreign_cash_mapping,
						foreign_cash_posting_mode=lambda prop: (
							None if "Foreign Cash" in self.disabled_methods else "Foreign Cash"
						),
						_matrix_allows=_matrix_allows,
					),
					"kamra.masters": SimpleNamespace(
						disabled_payment_methods=lambda prop: set(self.disabled_methods),
						is_system_payment_method=lambda mode, prop=None: mode in self.tender_types,
						payment_tender_type=lambda mode, prop=None: self.tender_types.get(mode),
					),
					"kamra.pricing": SimpleNamespace(
						_minor_unit=lambda c: 0 if c == "UGX" else 2,
						posting_fx_status=lambda prop, code, day: {
							"currency": code,
							"rate": self.rates[code][0],
							"date": self.rates[code][1],
							"status": "Available",
						},
					),
					"kamra.folio": SimpleNamespace(
						settlement_balance=lambda doc: float(doc.balance),
					),
				},
			)
		)

	def test_tender_currencies_extracted_and_respects_matrix_mode_and_standalone(self):
		self.assertIn("_tender_currencies", self.loaded, "Extract _tender_currencies(property, mode=None) in ledger.py")
		fn = self.ns["_tender_currencies"]

		# Bridged matrix
		self.assertEqual(fn(self.prop), {"UGX", "USD"})
		self.assertEqual(fn(self.prop, mode="Cash"), {"UGX", "USD"})
		self.assertEqual(fn(self.prop, mode="Card"), {"UGX"})

		# Bridged matrix with Foreign Cash mapping
		self.matrix = [
			{"mode": "Cash", "currencies": ["UGX"]},
			{"mode": "Foreign Cash", "currencies": ["USD"]},
		]
		self.assertEqual(fn(self.prop, mode="Cash"), {"UGX", "USD"})
		self.allowed_modes = ["Cash"]
		self.assertEqual(fn(self.prop, mode="Cash"), {"UGX"})
		self.allowed_modes = None

		# Standalone (matrix is None)
		self.matrix = None
		self.fx_currencies = ["USD", "GBP"]
		self.assertEqual(fn(self.prop), {"USD", "GBP"})
		self.assertEqual(fn(self.prop, mode="Cash"), {"UGX", "USD", "GBP"})
		self.assertEqual(fn(self.prop, mode="Foreign Cash"), {"USD", "GBP"})
		self.assertEqual(fn(self.prop, mode="Card"), {"UGX"})

	def test_non_tenderable_currency_with_amount_refuses_kmr_fx_003_and_mints_no_quote(self):
		# EUR has a valid book rate, but is NOT in the bridged tender matrix (only USD is)
		with self.assertRaises(_ValidationError) as ctx:
			self.ns["payment_rate"](self.prop, "EUR", amount=100)
		msg = str(ctx.exception)
		self.assertIn("KMR-FX-003", msg)
		self.assertIn("EUR", msg)
		self.assertIn("UGX", msg)

		# Mode-scoped refusal: USD is tenderable on Cash, NOT on Card
		with self.assertRaises(_ValidationError) as card_ctx:
			self.ns["payment_rate"](self.prop, "USD", amount=100, mode="Card")
		card_msg = str(card_ctx.exception)
		self.assertIn("KMR-FX-003", card_msg)
		self.assertIn("USD", card_msg)
		self.assertIn("Card", card_msg)
		self.assertIn("UGX", card_msg)

		# Standalone mode: EUR not in fx_currencies -> KMR-FX-003
		self.matrix = None
		self.fx_currencies = ["USD"]
		with self.assertRaises(_ValidationError) as standalone_ctx:
			self.ns["payment_rate"](self.prop, "EUR", amount=50)
		self.assertIn("KMR-FX-003", str(standalone_ctx.exception))

	def test_display_only_calls_without_amount_work_for_non_tenderable_currencies(self):
		# EUR is NOT tenderable, but display-only payment_rate & folio_in_currency succeed!
		display = self.ns["payment_rate"](self.prop, "EUR")
		self.assertEqual(display["currency"], "EUR")
		self.assertEqual(display["rate"], 4545.45)
		self.assertNotIn("quote_id", display)
		self.assertEqual(display["rate_date"], "2026-12-10")
		self.assertEqual(display["age_days"], 0)
		self.assertIs(display["stale"], False)

		shown = self.ns["folio_in_currency"]("FOL-1", "EUR")
		self.assertEqual(shown["currency"], "EUR")
		self.assertEqual(shown["rate_date"], "2026-12-10")
		self.assertEqual(shown["age_days"], 0)
		self.assertIs(shown["stale"], False)
		self.assertGreater(shown["grand_total"], 0)

	def test_payment_rate_and_list_exchange_rates_return_fx_staleness_metadata(self):
		# USD rate is 9 days old, warning=1 -> stale=True, age_days=9
		q = self.ns["payment_rate"](self.prop, "USD", amount=50)
		self.assertRegex(q["quote_id"], r"^[0-9a-f]{64}$")
		self.assertEqual(q["rate_date"], "2026-12-01")
		self.assertEqual(q["age_days"], 9)
		self.assertIs(q["stale"], True)

		# Exact threshold boundary: GBP rate is 1 day old, warning=1 -> stale=False
		self.matrix = [{"mode": "Cash", "currencies": ["UGX", "USD", "GBP"]}]
		q_gbp = self.ns["payment_rate"](self.prop, "GBP", amount=20)
		self.assertEqual(q_gbp["rate_date"], "2026-12-09")
		self.assertEqual(q_gbp["age_days"], 1)
		self.assertIs(q_gbp["stale"], False)

		# Warning off (0) -> stale=False while preserving rate_date & age_days
		self.warning_days = 0
		q_off = self.ns["payment_rate"](self.prop, "USD", amount=50)
		self.assertEqual(q_off["rate_date"], "2026-12-01")
		self.assertEqual(q_off["age_days"], 9)
		self.assertIs(q_off["stale"], False)

		# list_exchange_rates settlement_rates carries rate_date, age_days, stale
		self.warning_days = 1
		listed = self.ns["list_exchange_rates"](self.prop)
		by_cur = {r["currency"]: r for r in listed["settlement_rates"]}
		self.assertEqual((by_cur["USD"]["rate_date"], by_cur["USD"]["age_days"], by_cur["USD"]["stale"]), ("2026-12-01", 9, True))
		self.assertEqual((by_cur["GBP"]["rate_date"], by_cur["GBP"]["age_days"], by_cur["GBP"]["stale"]), ("2026-12-09", 1, False))
		self.assertEqual((by_cur["EUR"]["rate_date"], by_cur["EUR"]["age_days"], by_cur["EUR"]["stale"]), ("2026-12-10", 0, False))

	def test_p3_1_tender_currencies_delegates_to_matrix_allows_and_matches_posting(self):
		fn = self.ns["_tender_currencies"]

		# Counterexample 1: Cash row groups all notes, cashier allowed only Foreign Cash -> USD allowed
		self.matrix = [{"mode": "Cash", "currencies": ["UGX", "USD"]}]
		self.allowed_modes = ["Foreign Cash"]
		self.assertEqual(fn(self.prop, mode="Foreign Cash"), {"USD"})
		self.assertEqual(fn(self.prop), {"USD"})

		# A card follows its settlement accounts, so a USD card account makes USD tenderable by card
		self.matrix = [{"mode": "Card", "currencies": ["UGX", "USD"]}]
		self.allowed_modes = None
		self.assertEqual(fn(self.prop, mode="Card"), {"UGX", "USD"})
		self.assertEqual(fn(self.prop), {"UGX", "USD"})

	def test_r2_p3_1_grouped_cash_bridge_with_cash_only_cashier_matches_posting(self):
		"""Opus R2 P3-1: Cash-grouped bridge + cashier allowed only Cash -> USD is NOT tenderable."""
		fn = self.ns["_tender_currencies"]
		self.matrix = [{"mode": "Cash", "currencies": ["UGX", "USD"]}]
		self.allowed_modes = ["Cash"]
		self.assertEqual(fn(self.prop, mode="Cash"), {"UGX"})
		self.assertEqual(fn(self.prop), {"UGX"})
		with self.assertRaises(_ValidationError) as ctx:
			self.ns["payment_rate"](self.prop, "USD", amount=50, mode="Cash")
		self.assertIn("KMR-FX-003", str(ctx.exception))

	def test_r2_p3_2_direct_imports_honor_sys_modules_and_fail_closed(self):
		"""Opus R2 P3-2 + bench siteless fix: direct submodule imports honor sys.modules and drop getattr fallbacks."""
		fn = self.ns["_tender_currencies"]
		kamra_pkg = sys.modules["kamra"]

		class _Poison:
			def __getattr__(self, name):
				raise AssertionError(f"touched stale kamra package attribute .{name} instead of sys.modules")

		with (
			patch.object(kamra_pkg, "localization", _Poison(), create=True),
			patch.object(kamra_pkg, "masters", _Poison(), create=True),
		):
			self.assertEqual(fn(self.prop, mode="Cash"), {"UGX", "USD"})

		# Fail closed (ImportError) if kamra.masters loses a required helper instead of silently falling back
		with patch.dict(
			sys.modules,
			{"kamra.masters": SimpleNamespace(payment_tender_type=lambda m, p=None: self.tender_types.get(m))},
		):
			with self.assertRaises(ImportError):
				fn(self.prop, mode="Cash")

	def test_p3_2_payment_fx_age_reuses_shared_staleness_helpers(self):
		ledger_src = (KAMRA / "ledger.py").read_text(encoding="utf-8")
		fixed_src = (KAMRA / "fixed_rate.py").read_text(encoding="utf-8")
		self.assertIn("fx_staleness", ledger_src, "_payment_fx_age must reuse kamra.fx_staleness")
		self.assertIn("fx_staleness", fixed_src, "fixed_rate must share kamra.fx_staleness with ledger")
		self.warning_days = "invalid"
		res = self.ns["_payment_fx_age"](self.prop, "2026-12-01", "2026-12-10")
		self.assertEqual(res, {"rate_date": "2026-12-01", "age_days": 9, "stale": False})

	def test_p3_3_refund_kmr_fx_003_says_nothing_was_refunded(self):
		with self.assertRaises(_ValidationError) as ctx:
			self.ns["payment_rate"](self.prop, "EUR", amount=50, mode="Foreign Cash", for_refund=True)
		msg = str(ctx.exception)
		self.assertIn("KMR-FX-003", msg)
		self.assertIn("Nothing was refunded.", msg)
		self.assertNotIn("Nothing was paid.", msg)

		api_src = (KAMRA / "api.py").read_text(encoding="utf-8")
		self.assertIn("for_refund=True", api_src, "Refund callers in kamra/api.py must pass for_refund=True")


try:
	import frappe as _real_frappe

	from kamra import ledger as _kamra_ledger
	from kamra.folio import open_folio as _open_folio
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		make_property,
		make_reservation,
		stocked_room_type,
	)
	from kamra.tests.test_agreed_rate import set_setting
	from kamra.tests.test_payment_rate_window import BookRateFixture
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	PROP_TENDERABLE = "UT Payment Rate Tenderable"

	class TestPaymentRateTenderableBench(BookRateFixture, AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-TENDER P2-04b + P1-06 payment side."""

		properties = (PROP_TENDERABLE,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			make_property(
				PROP_TENDERABLE,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				require_cashier_pin=0,
			)
			self.rt = stocked_room_type(PROP_TENDERABLE, code="DLX", base_price=440837)

		def test_non_tenderable_eur_refused_kmr_fx_003_while_display_and_stale_usd_succeed(self):
			self.publish(d(-9), 4198.45, currency="USD", property=PROP_TENDERABLE)
			self.publish(TODAY, 4545.45, currency="EUR", property=PROP_TENDERABLE)
			set_setting(PROP_TENDERABLE, "fx_stale_warning_days", 1)

			matrix = [
				{"mode": "Cash", "currencies": ["UGX", "USD"]},
				{"mode": "Card", "currencies": ["UGX"]},
			]
			res = make_reservation(PROP_TENDERABLE, self.rt, TODAY, d(2))
			folio = _open_folio(res)

			with (
				patch("kamra.localization.tender_modes", return_value=matrix),
				patch.object(_kamra_ledger, "_settlement_window", return_value=14),
			):
				# EUR not tenderable -> amount call refused with KMR-FX-003 (no quote_id)
				with self.assertRaises(_real_frappe.ValidationError) as ctx:
					_kamra_ledger.payment_rate(PROP_TENDERABLE, "EUR", amount=100)
				self.assertIn("KMR-FX-003", str(ctx.exception))
				self.assertIn("EUR", str(ctx.exception))

				# USD on Card (home-only) -> refused with KMR-FX-003 naming Card
				with self.assertRaises(_real_frappe.ValidationError) as card_ctx:
					_kamra_ledger.payment_rate(PROP_TENDERABLE, "USD", amount=50, mode="Card")
				self.assertIn("KMR-FX-003", str(card_ctx.exception))
				self.assertIn("Card", str(card_ctx.exception))

				# Display-only payment_rate & folio_in_currency succeed for non-tenderable EUR
				display = _kamra_ledger.payment_rate(PROP_TENDERABLE, "EUR")
				self.assertNotIn("quote_id", display)
				self.assertEqual((display["rate_date"], display["age_days"], display["stale"]), (TODAY, 0, False))

				shown = _kamra_ledger.folio_in_currency(folio, "EUR")
				self.assertEqual(shown["currency"], "EUR")
				self.assertEqual((shown["rate_date"], shown["age_days"], shown["stale"]), (TODAY, 0, False))

				# Tenderable USD (9 days old, warning=1) -> quote_id + stale=True, age_days=9
				q = _kamra_ledger.payment_rate(PROP_TENDERABLE, "USD", amount=50)
				self.assertRegex(q["quote_id"], r"^[0-9a-f]{64}$")
				self.assertEqual((q["rate_date"], q["age_days"], q["stale"]), (d(-9), 9, True))

				# list_exchange_rates carries tenderable + age_days + stale
				listed = _kamra_ledger.list_exchange_rates(PROP_TENDERABLE)
				by_cur = {r["currency"]: r for r in listed["settlement_rates"]}
				self.assertTrue(by_cur["USD"]["tenderable"])
				self.assertEqual((by_cur["USD"]["rate_date"], by_cur["USD"]["age_days"], by_cur["USD"]["stale"]), (d(-9), 9, True))
				self.assertFalse(by_cur["EUR"]["tenderable"])
				self.assertEqual((by_cur["EUR"]["rate_date"], by_cur["EUR"]["age_days"], by_cur["EUR"]["stale"]), (TODAY, 0, False))

				# Warning off (0) -> stale=False while preserving age_days=9
				set_setting(PROP_TENDERABLE, "fx_stale_warning_days", 0)
				q_off = _kamra_ledger.payment_rate(PROP_TENDERABLE, "USD", amount=50)
				self.assertEqual((q_off["rate_date"], q_off["age_days"], q_off["stale"]), (d(-9), 9, False))

		def test_grouped_cash_matrix_cash_only_cashier_matches_authorized_posting_mode(self):
			from kamra.cashier import authorized_posting_mode

			self.publish(TODAY, 4198.45, currency="USD", property=PROP_TENDERABLE)
			matrix = [{"mode": "Cash", "currencies": ["UGX", "USD"]}]
			with (
				patch("kamra.localization.tender_modes", return_value=matrix),
				patch("kamra.cashier._agent_bypass", return_value=False),
				patch("kamra.cashier.cashier_allowed_modes", return_value=["Cash"]),
				patch.object(_kamra_ledger, "_settlement_window", return_value=14),
			):
				with self.assertRaises(_real_frappe.PermissionError):
					authorized_posting_mode(PROP_TENDERABLE, "Cash", foreign=True)
				self.assertEqual(_kamra_ledger._tender_currencies(PROP_TENDERABLE, mode="Cash"), {"UGX"})
				self.assertEqual(_kamra_ledger._tender_currencies(PROP_TENDERABLE), {"UGX"})
				with self.assertRaises(_real_frappe.ValidationError) as ctx:
					_kamra_ledger.payment_rate(PROP_TENDERABLE, "USD", amount=50, mode="Cash")
				self.assertIn("KMR-FX-003", str(ctx.exception))
