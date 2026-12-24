# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""K-FX-ROUND (BUG-MC-P0-02) tests: canonical ERPNext flt() rounding parity.

Verifies that Kamra's foreign-to-home payment/refund/POS conversion (`fx_to_home`)
delegates to Frappe's `flt(flt(fx_amount, fx_places) * flt(rate, 9), digits)` so
Kamra and ERPNext `PaymentEntry.set_amounts_in_company_currency` agree to the
minor unit under every `System Settings.rounding_method`:
- "Banker's Rounding (legacy)" (Frappe default; half-even at precision 0, half-up at >0)
- "Banker's Rounding" (true half-even at every precision)
- "Commercial Rounding" (round half away from zero)

Also verifies that `home_to_fx` (`ROUND_UP`, R2 display rule) remains untouched.
Runs both siteless (`python3 -m unittest`) and inside a Frappe bench.
"""

from __future__ import annotations

import ast
import copy
import functools
import hashlib
import json
import math
import sys
import unittest
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import MAX_PREC, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation, localcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]

ROUNDING_METHODS = (
	"Banker's Rounding (legacy)",
	"Banker's Rounding",
	"Commercial Rounding",
)

ISO_PRECISION = {
	"UGX": 0,
	"JPY": 0,
	"USD": 2,
	"EUR": 2,
	"GBP": 2,
	"INR": 2,
	"KWD": 3,
}


def _cint(value) -> int:
	if value is None:
		return 0
	try:
		return int(value)
	except Exception:
		try:
			return int(float(value))
		except Exception:
			return 0


def _bankers_rounding_legacy(num: float, precision: int):
	"""Exact mirror of frappe/utils/data.py:_bankers_rounding_legacy (v16.60.2)."""
	multiplier = 10**precision
	num = round(num * multiplier if precision else num, 8)
	floor_num = math.floor(num)
	decimal_part = num - floor_num
	if not precision and decimal_part == 0.5:
		num = floor_num if (floor_num % 2 == 0) else floor_num + 1
	else:
		if decimal_part == 0.5:
			num = floor_num + 1
		else:
			num = round(num)
	return (num / multiplier) if precision else num


def _round_away_from_zero(num: float, precision: int):
	"""Exact mirror of frappe/utils/data.py:_round_away_from_zero (v16.60.2)."""
	if num == 0:
		return 0.0
	epsilon = math.ulp(abs(num))
	rounding_step = 10.0**-precision
	if math.isfinite(num) and epsilon >= rounding_step / 4:
		with localcontext() as ctx:
			ctx.prec = MAX_PREC
			ctx.rounding = ROUND_HALF_UP
			return float(Decimal(num).quantize(Decimal(1).scaleb(-precision)))
	return round(num + math.copysign(epsilon, num), precision)


def _bankers_rounding(num: float, precision: int):
	"""Exact mirror of frappe/utils/data.py:_bankers_rounding (v16.60.2)."""
	if num == 0:
		return 0.0
	sign = -1 if num < 0 else 1
	multiplier = 10**precision
	num = round(abs(num) * multiplier, 12)
	if num == 0:
		return 0.0
	floor_num = math.floor(num)
	decimal_part = num - floor_num
	epsilon = 2.0 ** (math.log(num, 2) - 52.0)
	if epsilon < 0.5 and abs(decimal_part - 0.5) < epsilon:
		num = floor_num if (floor_num % 2 == 0) else floor_num + 1
	else:
		num = round(num)
	return sign * num / multiplier


class _InvalidRoundingMethod(Exception):
	pass


def make_frappe_flt(get_rounding_method=lambda: "Banker's Rounding (legacy)"):
	"""Exact siteless mirror of frappe/utils/data.py:flt + rounded (v16.60.2)."""

	def rounded(num, precision=0, rounding_method=None):
		precision = _cint(precision)
		method = rounding_method or get_rounding_method() or "Banker's Rounding (legacy)"
		if method == "Banker's Rounding":
			return _bankers_rounding(num, precision)
		if method == "Banker's Rounding (legacy)":
			return _bankers_rounding_legacy(num, precision)
		if method == "Commercial Rounding":
			return _round_away_from_zero(num, precision)
		raise _InvalidRoundingMethod(f"Unknown Rounding Method: {method}")

	def flt(s, precision=None, rounding_method=None):
		if s is None:
			return 0.0
		if isinstance(s, str):
			s = s.replace(",", "")
		try:
			num = float(s)
			if precision is not None:
				num = rounded(num, precision, rounding_method)
		except _InvalidRoundingMethod:
			raise
		except Exception:
			num = 0.0
		return num

	return flt


@functools.cache
def _ast_functions(filename: str) -> dict[str, ast.FunctionDef]:
	return {
		node.name: node
		for node in ast.parse((KAMRA / filename).read_text(encoding="utf-8")).body
		if isinstance(node, ast.FunctionDef)
	}


def _load_functions(filename: str, names: tuple[str, ...], context: dict) -> None:
	source = _ast_functions(filename)
	nodes = []
	for name in names:
		node = copy.deepcopy(source[name])
		node.decorator_list = []
		nodes.append(node)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(KAMRA / filename), "exec"), context)


class _Row(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


class _ValidationError(Exception):
	pass


class TestFxErpRoundingParitySiteless(unittest.TestCase):
	"""Siteless parity tests executing real Kamra production functions."""

	def setUp(self):
		self.day = "2026-12-10"
		self.rounding_method = "Banker's Rounding (legacy)"
		self.home_ccy = "UGX"
		self.rates = {
			"USD": 4198.45,
			"EUR": 4400.50,
			"GBP": 5150.15,
			"KWD": 13650.125,
			"JPY": 27.55,
		}
		self.flt = make_frappe_flt(lambda: self.rounding_method)
		self.captured_refunds: list[dict] = []

		def throw(msg, exc=None, title=None):
			raise (exc or _ValidationError)(msg)

		def add_days(day, days):
			return str(date.fromisoformat(str(day)) + timedelta(days=int(days)))

		def get_precision(code):
			code = (code or "").strip().upper()
			if code in ISO_PRECISION:
				return ISO_PRECISION[code]
			return 2

		self.utils = ModuleType("frappe.utils")
		self.utils.flt = self.flt
		self.utils.cint = _cint
		self.utils.add_days = add_days
		self.utils.getdate = lambda val: date.fromisoformat(str(val))

		self.frappe = SimpleNamespace(
			ValidationError=_ValidationError,
			PermissionError=PermissionError,
			_=lambda text: text,
			throw=throw,
			get_all=lambda *a, **kw: [],
			get_system_settings=lambda key: self.rounding_method if key == "rounding_method" else None,
			utils=self.utils,
			db=SimpleNamespace(
				exists=lambda *a, **kw: True,
				get_value=lambda *a, **kw: None,
				get_single_value=lambda dt, field: (
					self.rounding_method if (dt, field) == ("System Settings", "rounding_method") else None
				),
			),
		)

		def settlement_rate(prop, ccy, day):
			code = (ccy or "").strip().upper()
			if code not in self.rates:
				throw(f"KMR-FX-001: No approved {code} rate")
			return {
				"rate": self.rates[code],
				"rate_date": day,
				"rate_type": "M",
				"rate_source": "Currency Exchange",
				"valid_through": day,
			}

		def fake_refund_writer(folio, amount, mode, reason, **kw):
			record = {"folio": folio, "amount": amount, "mode": mode, "reason": reason, **kw}
			self.captured_refunds.append(record)
			return {"ok": True, "amount": amount, "fx": kw.get("fx")}

		self.ns = {
			"frappe": self.frappe,
			"_": self.frappe._,
			"flt": self.flt,
			"cint": _cint,
			"Decimal": Decimal,
			"InvalidOperation": InvalidOperation,
			"_FLOAT_DUST": Decimal("1e-9"),
			"ROUND_HALF_UP": ROUND_HALF_UP,
			"ROUND_UP": ROUND_UP,
			"hashlib": hashlib,
			"json": json,
			"nullcontext": nullcontext,
			"home_currency": lambda prop: self.home_ccy,
			"get_business_date": lambda prop: self.day,
			"_settlement_window": lambda: 7,
			"settlement_rate": settlement_rate,
			"_settlement_places": lambda home_places, balance: home_places,
			"_currency_places": lambda prop: get_precision(self.home_ccy),
			"_refund_folio_payment": fake_refund_writer,
		}
		_ledger_src = _ast_functions("ledger.py")
		_ledger_names = tuple(
			n for n in ("_money", "round_cents", "_round_currency", "_parse_currency_amount", "fx_to_home", "home_to_fx", "_tender_currencies", "_payment_fx_age", "payment_rate")
			if n in _ledger_src
		)
		_load_functions("ledger.py", _ledger_names, self.ns)
		_load_functions("pos_interface.py", ("_convert_to_home",), self.ns)
		_load_functions("api.py", ("refund_folio_payment",), self.ns)

		self.ledger_mod = ModuleType("kamra.ledger")
		for k in (
			"_currency_places",
			"_money",
			"_parse_currency_amount",
			"_round_currency",
			"round_cents",
			"fx_to_home",
			"home_to_fx",
			"home_currency",
			"payment_rate",
			"settlement_rate",
		):
			setattr(self.ledger_mod, k, self.ns[k])

		self.current_folio = None
		self.remaining_refundable_dec = Decimal("0")

		folio_mod = ModuleType("kamra.folio")
		folio_mod.payment_folio_for_update = lambda folio, lock_standalone=True: self.current_folio
		folio_mod._security_deposit_row_ids = lambda doc: set()
		folio_mod.payment_savepoint = lambda: nullcontext()
		folio_mod.settlement_balance = lambda doc: float(doc.get("balance") or 0)

		refunds_mod = ModuleType("kamra.refunds")
		refunds_mod.guard_local = lambda doc: None
		refunds_mod.remaining_refundable = lambda doc, pay: self.remaining_refundable_dec

		babel_numbers = ModuleType("babel.numbers")
		babel_numbers.get_currency_precision = get_precision

		cashier_mod = ModuleType("kamra.cashier")
		cashier_mod.authorized_posting_mode = lambda prop, mode, foreign=False: mode
		cashier_mod.cashier_allowed_modes = lambda prop: None

		localization_mod = ModuleType("kamra.localization")
		localization_mod.FOREIGN_CURRENCY_TENDER_TYPES = ("Foreign Cash", "Bank Transfer")
		localization_mod.assert_payment_mode = lambda *a, **kw: None
		localization_mod.money_text = lambda prop, amt: f"{self.home_ccy} {amt:,.0f}"
		localization_mod.tender_modes = lambda prop: None
		localization_mod.foreign_cash_posting_mode = lambda prop: "Foreign Cash"
		localization_mod.takes_currency = lambda prop, mode, currency: mode in localization_mod.FOREIGN_CURRENCY_TENDER_TYPES
		localization_mod._matrix_allows = lambda matrix, mode, currency, tender_type, *, property, home: (
			(tender_type != "Foreign Cash" if currency == home else tender_type in localization_mod.FOREIGN_CURRENCY_TENDER_TYPES)
			and (matrix is None or any(row["mode"] == mode and currency in row["currencies"] for row in matrix))
		)

		settings_mod = ModuleType("kamra.settings")
		settings_mod.list_setting = lambda prop, key: list(self.rates) if key == "fx_currencies" else []
		settings_mod.get_setting = lambda prop, key, default=0: default

		masters_mod = ModuleType("kamra.masters")
		masters_mod.default_mode_for_tender = lambda prop, tender: tender
		masters_mod.disabled_payment_methods = lambda prop: set()
		masters_mod.is_system_payment_method = lambda mode, prop=None: mode in (
			"Cash",
			"Foreign Cash",
			"Card",
			"Bank Transfer",
		)
		masters_mod.payment_tender_type = lambda mode, prop=None: (
			"Foreign Cash" if mode in ("Cash", "Foreign Cash") else mode
		)

		pricing_mod = ModuleType("kamra.pricing")
		pricing_mod._minor_unit = get_precision

		business_date_mod = ModuleType("kamra.business_date")
		business_date_mod.get_business_date = lambda prop: self.day

		self.enterContext(
			patch.dict(
				sys.modules,
				{
					"frappe": self.frappe,
					"frappe.utils": self.utils,
					"babel.numbers": babel_numbers,
					"kamra.ledger": self.ledger_mod,
					"kamra.folio": folio_mod,
					"kamra.refunds": refunds_mod,
					"kamra.cashier": cashier_mod,
					"kamra.localization": localization_mod,
					"kamra.masters": masters_mod,
					"kamra.pricing": pricing_mod,
					"kamra.business_date": business_date_mod,
					"kamra.settings": settings_mod,
				},
			)
		)

	def test_fx_to_home_usd_eur_gbp_sweep_matches_flt_all_rounding_methods(self):
		"""USD 10..1000 step 10 @ 4198.45 plus EUR/GBP sample rates match flt under all 3 methods."""
		cases = (
			("USD", 4198.45, range(10, 1001, 10)),
			("EUR", 4400.50, range(1, 101)),
			("GBP", 5150.15, range(10, 1001, 10)),
		)
		for method in ROUNDING_METHODS:
			self.rounding_method = method
			for ccy, rate, amounts in cases:
				with self.subTest(method=method, currency=ccy):
					mismatches = []
					for amount in amounts:
						expected = self.flt(self.flt(amount, 2) * self.flt(rate, 9), 0)
						actual = self.ns["fx_to_home"](amount, rate, 0)
						if actual != expected:
							mismatches.append((amount, actual, expected))
					self.assertEqual(
						mismatches,
						[],
						f"{method} {ccy}@{rate}: {len(mismatches)} mismatches, first 5={mismatches[:5]}",
					)

		# Spot-check the documented Tankhill ties explicitly:
		# USD 10 * 4198.45 = 41,984.5  -> 41,984 under legacy/banker's, 41,985 under Commercial
		# USD 50 * 4198.45 = 209,922.5 -> 209,922 under legacy/banker's, 209,923 under Commercial
		# USD 90 * 4198.45 = 377,860.5 -> 377,860 under legacy/banker's, 377,861 under Commercial
		# USD 30 * 4198.45 = 125,953.5 -> 125,954 under all three (odd integer part)
		for method, expectations in (
			("Banker's Rounding (legacy)", ((10, 41984), (30, 125954), (50, 209922), (90, 377860))),
			("Banker's Rounding", ((10, 41984), (30, 125954), (50, 209922), (90, 377860))),
			("Commercial Rounding", ((10, 41985), (30, 125954), (50, 209923), (90, 377861))),
		):
			self.rounding_method = method
			for usd, expected in expectations:
				with self.subTest(spot=True, method=method, usd=usd):
					self.assertEqual(self.ns["fx_to_home"](usd, 4198.45, 0), expected)

	def test_fx_to_home_explicit_fx_places_sweep_and_precision(self):
		"""fx_to_home(..., fx_places=...) matches flt(flt(a, fx_places)*flt(r, 9), digits) and stays compatible."""
		# Full USD 10..1000 step 10 + EUR/GBP sweep with explicit fx_places=2
		for method in ROUNDING_METHODS:
			self.rounding_method = method
			for ccy, rate, amounts in (
				("USD", 4198.45, range(10, 1001, 10)),
				("EUR", 4400.50, range(1, 101)),
				("GBP", 5150.15, range(10, 1001, 10)),
			):
				with self.subTest(method=method, currency=ccy):
					mismatches = []
					for amount in amounts:
						expected = self.flt(self.flt(amount, 2) * self.flt(rate, 9), 0)
						actual = self.ns["fx_to_home"](amount, rate, 0, fx_places=2)
						if actual != expected:
							mismatches.append((amount, actual, expected))
					self.assertEqual(mismatches, [])

		# Positional 2-arg call (digits=2 default, fx_places=None): 1 * 2.345
		for method, expected in (
			("Banker's Rounding (legacy)", 2.35),
			("Commercial Rounding", 2.35),
			("Banker's Rounding", 2.34),
		):
			self.rounding_method = method
			with self.subTest(compat_method=method):
				val = self.ns["fx_to_home"](1, 2.345)
				self.assertIsInstance(val, float)
				self.assertEqual(val, expected)

		# 3-decimal foreign currency (KWD -> USD), 0-decimal foreign currency (JPY -> UGX)
		self.rounding_method = "Banker's Rounding (legacy)"
		self.assertEqual(self.ns["fx_to_home"](11.944, 3.25, 2, fx_places=3), 38.82)
		self.assertEqual(self.ns["fx_to_home"](100.4, 27.55, 0, fx_places=0), self.flt(self.flt(100.4, 0) * self.flt(27.55, 9), 0))
		# High-precision (>9 dp) rate must round to 9 dp via flt(rate, 9) before multiplying:
		# without precision=9, 2_000_000_000 * 1.0000000004 = 2_000_000_000.8 -> 2_000_000_001.
		self.assertEqual(self.ns["fx_to_home"](130, 4032.258064516, 0, fx_places=2), 524194.0)
		self.assertEqual(self.ns["fx_to_home"](2_000_000_000, 1.0000000004, 0, fx_places=2), 2_000_000_000.0)
		# Negative zero normalizes to positive +0.0 (under Commercial Rounding, flt(-0.1, 0) yields -0.0;
		# assertEqual alone treats -0.0 == 0.0, so assert copysign).
		self.rounding_method = "Commercial Rounding"
		neg_zero = self.ns["fx_to_home"](-0.1, 1.0, 0, fx_places=2)
		self.assertEqual(neg_zero, 0.0)
		self.assertEqual(math.copysign(1.0, neg_zero), 1.0)
		self.rounding_method = "Banker's Rounding (legacy)"
		self.assertEqual(math.copysign(1.0, self.ns["fx_to_home"](-0.0, 4198.45, 0, fx_places=2)), 1.0)

	def test_payment_rate_usd_50_matches_rounding_method_and_passes_fx_places(self):
		"""payment_rate(USD, 50) returns 209,922 under legacy Banker's and 209,923 under Commercial."""
		observed_kwargs: list[dict] = []
		real_fx = self.ns["fx_to_home"]

		def spy_fx(fx_amount, rate, digits=2, **kw):
			observed_kwargs.append({"fx_amount": fx_amount, "rate": rate, "digits": digits, **kw})
			return real_fx(fx_amount, rate, digits, **kw)

		self.ns["fx_to_home"] = spy_fx
		self.ledger_mod.fx_to_home = spy_fx

		self.rounding_method = "Banker's Rounding (legacy)"
		q_legacy = self.ns["payment_rate"]("Tankhill", "USD", 50)
		self.assertEqual(q_legacy["home_amount"], 209922)
		self.assertEqual(observed_kwargs[-1].get("fx_places"), 2)

		self.rounding_method = "Banker's Rounding"
		q_banker = self.ns["payment_rate"]("Tankhill", "USD", 50)
		self.assertEqual(q_banker["home_amount"], 209922)

		self.rounding_method = "Commercial Rounding"
		q_commercial = self.ns["payment_rate"]("Tankhill", "USD", 50)
		self.assertEqual(q_commercial["home_amount"], 209923)
		self.assertNotEqual(q_legacy["quote_id"], q_commercial["quote_id"])

		# 3-decimal foreign currency passes fx_places=3
		self.rounding_method = "Banker's Rounding (legacy)"
		self.ns["payment_rate"]("Tankhill", "KWD", 11.944)
		self.assertEqual(observed_kwargs[-1].get("fx_places"), 3)

	def test_refund_conversion_matches_flt_at_halfway_tie(self):
		"""Linked (api.py:2229) and unlinked foreign refunds match flt() at USD 50 @ 4198.45."""
		observed_kwargs: list[dict] = []
		real_fx = self.ns["fx_to_home"]

		def spy_fx(fx_amount, rate, digits=2, **kw):
			observed_kwargs.append({"fx_amount": fx_amount, "rate": rate, "digits": digits, **kw})
			return real_fx(fx_amount, rate, digits, **kw)

		self.ns["fx_to_home"] = spy_fx
		self.ledger_mod.fx_to_home = spy_fx

		for method, expected in (
			("Banker's Rounding (legacy)", 209922),
			("Banker's Rounding", 209922),
			("Commercial Rounding", 209923),
		):
			self.rounding_method = method
			self.captured_refunds.clear()
			observed_kwargs.clear()

			# 1. Linked payment row refund (hits api.py:2229 fx_to_home directly)
			pay_row = _Row(
				name="PAY-USD-50",
				amount=float(expected),
				mode="Foreign Cash",
				payment_kind="Payment",
				currency="USD",
				fx_amount=50.0,
				exchange_rate=4198.45,
				exchange_rate_date=self.day,
			)
			self.current_folio = _Row(
				name="FOL-1",
				property="Tankhill",
				folio_type="Guest",
				reservation="RES-1",
				payments=[pay_row],
				balance=0.0,
			)
			self.remaining_refundable_dec = Decimal(str(expected))

			with self.subTest(path="linked_explicit", method=method):
				out = self.ns["refund_folio_payment"](
					"FOL-1",
					amount=50,
					mode="Foreign Cash",
					reason="Return USD 50 notes",
					payment_row="PAY-USD-50",
					currency="USD",
				)
				self.assertEqual(out["amount"], expected)
				self.assertEqual(self.captured_refunds[-1]["amount"], expected)
				self.assertEqual(self.captured_refunds[-1]["fx"]["fx_amount"], -50.0)
				self.assertEqual(observed_kwargs[-1].get("fx_places"), 2)

			# Full linked refund with amount=None (must not overshoot left_dec under legacy Banker's)
			with self.subTest(path="linked_full_none", method=method):
				out_full = self.ns["refund_folio_payment"](
					"FOL-1",
					amount=None,
					mode="Foreign Cash",
					reason="Full return",
					payment_row="PAY-USD-50",
					currency="USD",
				)
				self.assertEqual(out_full["amount"], expected)

			# 2. Unlinked foreign refund (hits payment_rate -> fx_to_home)
			with self.subTest(path="unlinked", method=method):
				out_unlinked = self.ns["refund_folio_payment"](
					"FOL-1",
					amount=50,
					mode="Foreign Cash",
					reason="Unlinked return",
					payment_row=None,
					currency="USD",
				)
				self.assertEqual(out_unlinked["amount"], expected)

	def test_pos_convert_to_home_matches_flt_at_halfway_tie(self):
		"""POS _convert_to_home (pos_interface.py:326) matches flt() at USD 50 @ 4198.45."""
		observed_kwargs: list[dict] = []
		real_fx = self.ns["fx_to_home"]

		def spy_fx(fx_amount, rate, digits=2, **kw):
			observed_kwargs.append({"fx_amount": fx_amount, "rate": rate, "digits": digits, **kw})
			return real_fx(fx_amount, rate, digits, **kw)

		self.ns["fx_to_home"] = spy_fx
		self.ledger_mod.fx_to_home = spy_fx

		for method, expected in (
			("Banker's Rounding (legacy)", 209922),
			("Banker's Rounding", 209922),
			("Commercial Rounding", 209923),
		):
			self.rounding_method = method
			with self.subTest(method=method):
				home_amt, home_ccy, err = self.ns["_convert_to_home"]("Tankhill", 50, "USD")
				self.assertIsNone(err)
				self.assertEqual(home_ccy, "UGX")
				self.assertEqual(home_amt, expected)
				self.assertEqual(observed_kwargs[-1].get("fx_places"), 2)

	def test_live_report_replay_usd_50_zero_difference_and_no_deduction_row(self):
		"""Pure replay of live Tankhill report case: USD 50 @ 4198.45 -> 209,922 UGX, 0 diff, 0 deductions."""
		self.rounding_method = "Banker's Rounding (legacy)"
		quote = self.ns["payment_rate"]("Tankhill", "USD", 50)
		kamra_home = quote["home_amount"]
		self.assertEqual(kamra_home, 209922)

		# ERPNext PaymentEntry.set_amounts_in_company_currency (payment_entry.py:1212-1223)
		paid_amount = kamra_home  # home-currency receivable side (UGX)
		source_exchange_rate = 1.0
		received_amount = quote["fx_amount"]  # 50.0 USD
		target_exchange_rate = quote["rate"]  # 4198.45
		base_paid_amount = self.flt(self.flt(paid_amount) * self.flt(source_exchange_rate), 0)
		base_received_amount = self.flt(self.flt(received_amount) * self.flt(target_exchange_rate), 0)
		difference_amount = self.flt(base_paid_amount - base_received_amount, 0)
		deductions = [] if difference_amount == 0 else [{"amount": difference_amount}]

		self.assertEqual(base_paid_amount, 209922)
		self.assertEqual(base_received_amount, 209922)
		self.assertEqual(difference_amount, 0)
		self.assertEqual(deductions, [])

		# Tankhill hca@3 Cashier Payment Validate line 40 & line 88
		self.assertFalse(deductions, "HSP-CASHIER-ADJUSTMENT must not trigger")
		self.assertEqual(
			self.flt(self.flt(received_amount) * target_exchange_rate, 0),
			self.flt(paid_amount, 0),
			"HSP-CASHIER-FX-AMOUNT must accept Kamra's quoted home amount",
		)

	def test_home_to_fx_still_rounds_up_regression(self):
		"""Regression: home_to_fx keeps ROUND_UP regardless of System Settings.rounding_method."""
		for method in ROUNDING_METHODS:
			self.rounding_method = method
			with self.subTest(method=method):
				self.assertEqual(self.ns["home_to_fx"](1000, 83.10), 12.04)
				self.assertEqual(self.ns["home_to_fx"](209922, 4198.45, 2), 50.0)
				self.assertEqual(self.ns["home_to_fx"](209923, 4198.45, 2), 50.01)
				self.assertEqual(self.ns["home_to_fx"](41984, 4198.45, 2), 10.0)
				self.assertEqual(self.ns["home_to_fx"](41985, 4198.45, 2), 10.01)


try:
	import frappe as _real_frappe
	from frappe.utils import flt as _real_flt

	from kamra import api as _kamra_api
	from kamra import cashier as _kamra_cashier
	from kamra import ledger as _kamra_ledger
	from kamra import pos_interface as _kamra_pos
	from kamra.tests.audit_fixtures import (
		PROP_A,
		TODAY,
		AuditTestCase,
		d,
		guest_folio,
		make_property,
		make_reservation,
		make_room,
		make_room_type,
	)
	from kamra.tests.test_payment_rate_window import BookRateFixture
except ImportError:
	_real_frappe = None


if _real_frappe is not None:

	class TestFxErpRoundingParityBench(BookRateFixture, AuditTestCase):
		"""Real-Frappe bench tests driving System Settings.rounding_method through frappe.utils.flt."""

		properties = (PROP_A,)

		def setUp(self):
			super().setUp()
			self._orig_rounding_method = _real_frappe.db.get_single_value("System Settings", "rounding_method")
			self.addCleanup(self._restore_rounding_method)
			make_property(PROP_A, business_date=TODAY, currency="UGX", require_cashier_pin=0)
			rt = make_room_type(PROP_A, "STD", base_price=250_000)
			res = make_reservation(
				PROP_A,
				rt,
				TODAY,
				d(2),
				status="Checked In",
				room=make_room(PROP_A, rt, "101"),
			)
			self.folio = guest_folio(res.name)
			_kamra_cashier.open_session(PROP_A, 0)
			self.publish(TODAY, 4198.45, "USD")

		def _clear_system_settings_cache(self):
			_real_frappe.clear_document_cache("System Settings", "System Settings")
			if hasattr(_real_frappe, "client_cache"):
				_real_frappe.client_cache.delete_value(
					_real_frappe.get_document_cache_key("System Settings", "System Settings")
				)
			if hasattr(_real_frappe.local, "system_settings"):
				delattr(_real_frappe.local, "system_settings")

		def _set_rounding_method(self, method: str):
			_real_frappe.db.set_single_value("System Settings", "rounding_method", method)
			self._clear_system_settings_cache()
			self.assertEqual(_real_frappe.get_system_settings("rounding_method"), method)

		def _restore_rounding_method(self):
			_real_frappe.db.set_single_value(
				"System Settings", "rounding_method", self._orig_rounding_method or "Banker's Rounding (legacy)"
			)
			self._clear_system_settings_cache()

		def test_siteless_mirror_matches_real_frappe_flt(self):
			"""Sanity-check that make_frappe_flt agrees with real frappe.utils.flt on the canonical tie cases
			shared across Frappe v16.25..v16.60.2 (full sweep parity is proven by test_fx_to_home_matches_real_flt_all_rounding_methods)."""
			for method in ROUNDING_METHODS:
				self._set_rounding_method(method)
				mirror = make_frappe_flt(lambda m=method: m)
				for amt in (10, 50, 90, 130):
					self.assertEqual(
						mirror(mirror(amt, 2) * mirror(4198.45, 9), 0),
						_real_flt(_real_flt(amt, 2) * _real_flt(4198.45, 9), 0),
					)
				self.assertEqual(mirror(2.345, 2), _real_flt(2.345, 2))

		def test_fx_to_home_matches_real_flt_all_rounding_methods(self):
			for method in ROUNDING_METHODS:
				self._set_rounding_method(method)
				for rate, amounts in (
					(4198.45, range(10, 1001, 10)),
					(4400.50, range(1, 101)),
					(5150.15, range(10, 1001, 10)),
				):
					for amt in amounts:
						self.assertEqual(
							_kamra_ledger.fx_to_home(amt, rate, 0, fx_places=2),
							_real_flt(_real_flt(amt, 2) * _real_flt(rate, 9), 0),
						)

		def test_payment_rate_refund_and_pos_match_real_flt_at_usd_50_tie(self):
			for method, expected in (
				("Banker's Rounding (legacy)", 209922),
				("Banker's Rounding", 209922),
				("Commercial Rounding", 209923),
			):
				self._set_rounding_method(method)
				with self.subTest(method=method):
					quote = _kamra_ledger.payment_rate(PROP_A, "USD", 50)
					self.assertEqual(quote["home_amount"], expected)

					pos_amt, pos_ccy, pos_err = _kamra_pos._convert_to_home(PROP_A, 50, "USD")
					self.assertIsNone(pos_err)
					self.assertEqual((pos_amt, pos_ccy), (expected, "UGX"))

					paid = _kamra_api.add_folio_payment(
						self.folio, "Cash", 50, currency="USD", quote_id=quote["quote_id"]
					)
					pay_row = paid["payments"][-1]["name"]
					self.assertEqual(paid["payments"][-1]["amount"], expected)

					refunded = _kamra_api.refund_folio_payment(
						self.folio,
						50,
						"Foreign Cash",
						"Return USD 50 notes",
						payment_row=pay_row,
						currency="USD",
					)
					refund_doc = _real_frappe.get_doc("Folio Payment", refunded["refund"])
					self.assertEqual(refund_doc.amount, -expected)

		def test_home_to_fx_unchanged_under_all_rounding_methods(self):
			for method in ROUNDING_METHODS:
				self._set_rounding_method(method)
				self.assertEqual(_kamra_ledger.home_to_fx(1000, 83.10), 12.04)
				self.assertEqual(_kamra_ledger.home_to_fx(209922, 4198.45, 2), 50.0)
				self.assertEqual(_kamra_ledger.home_to_fx(209923, 4198.45, 2), 50.01)


if __name__ == "__main__":
	unittest.main()
