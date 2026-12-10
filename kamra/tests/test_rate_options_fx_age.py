"""RED->GREEN tests for Kamra Wave B PR K-RATE-GUARD (BUG-P1-06 FX staleness age badge).

Covers §8.2, §8.3, and §1.2 of the Custom Rates & Multi-Currency blueprint:
- Setting `fx_stale_warning_days` registered in `kamra.settings` (default 0 = off).
- `booking_options_for_rates` returns `fx_stale_warning_days`.
- Every `price_currencies[*]` entry gains `rate_date`, `age_days` (calendar days between
  `business_date` and `rate_date`, clamped `>= 0`, or `None` when missing), and
  `stale: bool(fx_stale_warning_days > 0 and age_days > fx_stale_warning_days)`.

Runs both siteless (`python3 -m unittest kamra.tests.test_rate_options_fx_age`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

from types import ModuleType
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import RateMatrixHarness


class TestRateOptionsFxAgeSiteless(RateMatrixHarness):
	modules = (
		"kamra.settings",
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.pricing",
		"kamra.fixed_rate",
	)

	def extra_modules(self):
		self.business_date = "2026-12-10"
		self.posting_rates: list[dict] = []

		erp_bridge = ModuleType("kamra.erp_bridge")
		erp_bridge.erp_determines_tax = lambda: False
		erp_bridge.is_bridge_active = lambda: False
		erp_bridge.get_bridge_script = lambda method: None
		erp_bridge.bridge_call = self.bridge_call

		api_stub = ModuleType("kamra.api")
		api_stub.agent_channel = lambda: None
		api_stub._can_set_rate = lambda: True
		api_stub.desk_limit_pct = lambda prop: 10.0
		api_stub.agreed_rate_reason_categories = lambda prop: ["Rate Change"]
		api_stub.rate_plan_discount_eligible = lambda plan, require=False: True

		ledger_stub = ModuleType("kamra.ledger")
		ledger_stub.ensure_default_reason_codes = lambda: None
		ledger_stub.list_exchange_rates = lambda prop: {
			"business_date": self.business_date,
			"posting_rates": [dict(row) for row in self.posting_rates],
		}

		self._extra_stubs = {
			"kamra.erp_bridge": erp_bridge,
			"kamra.api": api_stub,
			"kamra.ledger": ledger_stub,
		}
		return self._extra_stubs

	def load(self, name):
		for key, mod in getattr(self, "_extra_stubs", {}).items():
			if key.startswith("kamra.") and key.count(".") == 1:
				setattr(kamra, key.split(".", 1)[1], mod)
		mod = super().load(name)
		if name.startswith("kamra.") and name.count(".") == 1:
			setattr(kamra, name.split(".", 1)[1], mod)
		return mod

	def setUp(self):
		super().setUp()
		for attr, mod in (
			("settings", self.settings),
			("authz", self.authz),
			("approval_policy", self.approval_policy),
			("pricing", self.pricing),
			("fixed_rate", self.fixed_rate),
		):
			p = patch.object(kamra, attr, mod, create=True)
			p.start()
			self.addCleanup(p.stop)

		self.prop = "Tankhill Inn"
		self.add(
			"Property",
			self.prop,
			property_name=self.prop,
			currency="UGX",
			business_date=self.business_date,
			rates_include_tax=1,
		)
		self.kv_settings: dict[str, object] = {}
		self.settings.get_setting = lambda prop, key, default=None: self.kv_settings.get(
			key, self.settings.SETTINGS[key][1].default if key in self.settings.SETTINGS else default
		)
		self.fixed_rate.get_setting = self.settings.get_setting

	def _by_currency(self, opts):
		return {row["currency"]: row for row in opts["price_currencies"]}

	def test_settings_registry_registers_fx_stale_warning_days(self):
		self.assertIn("fx_stale_warning_days", self.settings.SETTINGS)
		mod, spec = self.settings.SETTINGS["fx_stale_warning_days"]
		self.assertEqual(mod.id, "finance")
		self.assertEqual(spec.default, 0)
		self.assertEqual(spec.type, "number")
		self.assertEqual(spec.min, 0)
		self.assertEqual(spec.unit, "days")

	def test_usd_9_days_old_with_warning_1_is_stale_and_age_days_9(self):
		self.kv_settings["fx_stale_warning_days"] = 1
		self.posting_rates = [
			{"currency": "USD", "rate": 4198.45, "status": "Available", "date": "2026-12-01"},
			{"currency": "EUR", "rate": 4545.45, "status": "Available", "date": "2026-12-10"},
			{"currency": "GBP", "rate": 5434.78, "status": "Available", "date": "2026-12-09"},
			{"currency": "KES", "rate": None, "status": "Missing", "date": None},
		]
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts["fx_stale_warning_days"], 1)

		rows = self._by_currency(opts)
		self.assertEqual(rows["UGX"]["rate_date"], "2026-12-10")
		self.assertEqual(rows["UGX"]["age_days"], 0)
		self.assertIs(rows["UGX"]["stale"], False)

		self.assertEqual(rows["USD"]["rate_date"], "2026-12-01")
		self.assertEqual(rows["USD"]["age_days"], 9)
		self.assertIs(rows["USD"]["stale"], True)

		# Fresh today (0 days) -> not stale
		self.assertEqual(rows["EUR"]["rate_date"], "2026-12-10")
		self.assertEqual(rows["EUR"]["age_days"], 0)
		self.assertIs(rows["EUR"]["stale"], False)

		# Exact threshold boundary (1 day old, warning=1) -> not stale (age_days > warning)
		self.assertEqual(rows["GBP"]["rate_date"], "2026-12-09")
		self.assertEqual(rows["GBP"]["age_days"], 1)
		self.assertIs(rows["GBP"]["stale"], False)

		# Missing currency -> rate_date=None, age_days=None, stale=False
		self.assertIsNone(rows["KES"]["rate_date"])
		self.assertIsNone(rows["KES"]["age_days"])
		self.assertIs(rows["KES"]["stale"], False)

	def test_warning_zero_disables_stale_flag(self):
		self.kv_settings["fx_stale_warning_days"] = 0
		self.posting_rates = [
			{"currency": "USD", "rate": 4198.45, "status": "Available", "date": "2026-12-01"},
		]
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts["fx_stale_warning_days"], 0)
		usd = self._by_currency(opts)["USD"]
		self.assertEqual(usd["rate_date"], "2026-12-01")
		self.assertEqual(usd["age_days"], 9)
		self.assertIs(usd["stale"], False)

	def test_future_rate_date_clamps_age_days_to_zero(self):
		self.kv_settings["fx_stale_warning_days"] = 1
		self.posting_rates = [
			{"currency": "USD", "rate": 4198.45, "status": "Available", "date": "2026-12-13"},
		]
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		usd = self._by_currency(opts)["USD"]
		self.assertEqual(usd["rate_date"], "2026-12-13")
		self.assertEqual(usd["age_days"], 0)
		self.assertIs(usd["stale"], False)


try:
	import frappe as _real_frappe

	from kamra import api as _kamra_api
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		make_property,
		make_room,
		make_room_type,
	)
	from kamra.tests.test_agreed_rate import set_setting
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	PROP_FX_AGE = "UT Rate Options FX Age"

	class TestRateOptionsFxAgeBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-RATE-GUARD (P1-06 FX age)."""

		properties = (PROP_FX_AGE,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			make_property(
				PROP_FX_AGE,
				country="Uganda",
				currency="UGX",
				business_date=d(0),
				gst_rate_low=18,
				gst_rate_high=18,
				rates_include_tax=1,
			)
			self.rt = make_room_type(PROP_FX_AGE, base_price=629768)
			make_room(PROP_FX_AGE, self.rt, "301")

		def test_booking_options_reports_fx_staleness_and_age_days(self):
			rates = [
				{"currency": "USD", "rate": 4198.45, "status": "Available", "date": d(-9)},
				{"currency": "EUR", "rate": 4545.45, "status": "Available", "date": d(0)},
				{"currency": "GBP", "rate": None, "status": "Missing", "date": None},
			]
			set_setting(PROP_FX_AGE, "fx_stale_warning_days", 1)
			with patch(
				"kamra.ledger.list_exchange_rates",
				return_value={"business_date": d(0), "posting_rates": rates},
			):
				opts = _kamra_api.booking_options(PROP_FX_AGE)

			self.assertEqual(opts["fx_stale_warning_days"], 1)
			by_cur = {row["currency"]: row for row in opts["price_currencies"]}
			self.assertEqual((by_cur["USD"]["rate_date"], by_cur["USD"]["age_days"], by_cur["USD"]["stale"]), (d(-9), 9, True))
			self.assertEqual((by_cur["EUR"]["rate_date"], by_cur["EUR"]["age_days"], by_cur["EUR"]["stale"]), (d(0), 0, False))
			self.assertEqual((by_cur["GBP"]["rate_date"], by_cur["GBP"]["age_days"], by_cur["GBP"]["stale"]), (None, None, False))
			self.assertEqual((by_cur["UGX"]["rate_date"], by_cur["UGX"]["age_days"], by_cur["UGX"]["stale"]), (d(0), 0, False))

			# Turning warning off (0) sets stale=False while preserving rate_date & age_days
			set_setting(PROP_FX_AGE, "fx_stale_warning_days", 0)
			with patch(
				"kamra.ledger.list_exchange_rates",
				return_value={"business_date": d(0), "posting_rates": rates},
			):
				opts_off = _kamra_api.booking_options(PROP_FX_AGE)

			self.assertEqual(opts_off["fx_stale_warning_days"], 0)
			usd_off = next(row for row in opts_off["price_currencies"] if row["currency"] == "USD")
			self.assertEqual((usd_off["rate_date"], usd_off["age_days"], usd_off["stale"]), (d(-9), 9, False))
