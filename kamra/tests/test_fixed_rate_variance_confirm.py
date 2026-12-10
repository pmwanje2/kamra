"""RED->GREEN tests for Kamra Wave B PR K-RATE-GUARD (BUG-P0-01 server rate-variance confirmation KMR-RATE-002).

Covers §8.1, §8.3, §1.2, and §1.3 of the Custom Rates & Multi-Currency blueprint:
- Setting `rate_variance_confirm_pct` registered in `kamra.settings` (default 0 = off).
- `plan_fixed_rate` computes symmetric variance `(home - published) / published` and exposes
  `variance_pct`, `rate_variance_confirm_pct`, `needs_variance_confirmation`,
  `variance_published_home`, and `variance_entry_home`.
- `authorize` raises `RateVarianceConfirmationRequired` with ADR-0058 code `KMR-RATE-002`
  for EVERY role (including Hotel Admin / `can_set_rate`) when `rate_variance_confirm_pct > 0`
  and `|variance| * 100 > rate_variance_confirm_pct` without `confirm_rate_variance=1` /
  `fixed_rate_confirm_variance=1`.
- Passing `confirm_rate_variance=1` or `fixed_rate_confirm_variance=1` allows booking and
  records the confirmed variance in the `fixed_rate_set` audit log (`kamra.savings.log_action`).
- Setting `0` turns the gate off (100% backward compatible).
- `create_group_booking` refuses atomically when any single row exceeds the threshold without
  confirmation (zero Reservations and zero Group Bookings written).

Runs both siteless (`python3 -m unittest kamra.tests.test_fixed_rate_variance_confirm`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import ast
import json
import re
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, PermissionDenied, RateMatrixHarness, ValidationError

ROOT = Path(__file__).resolve().parents[2]

FORBIDDEN_VENDOR_RE = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)


class TestFixedRateVarianceConfirmSiteless(RateMatrixHarness):
	modules = (
		"kamra.settings",
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.pricing",
		"kamra.fixed_rate",
	)

	def extra_modules(self):
		self.can_set_rate_flag = True
		self.logged_actions: list[dict] = []

		erp_bridge = ModuleType("kamra.erp_bridge")
		erp_bridge.erp_determines_tax = lambda: False
		erp_bridge.is_bridge_active = lambda: False
		erp_bridge.get_bridge_script = lambda method: None
		erp_bridge.bridge_call = self.bridge_call

		api_stub = ModuleType("kamra.api")
		api_stub.agent_channel = lambda: None
		api_stub._can_set_rate = lambda: bool(self.can_set_rate_flag)
		api_stub.desk_limit_pct = lambda prop: 10.0
		api_stub.agreed_rate_reason_categories = lambda prop: ["Rate Change", "Discount"]
		api_stub.rate_plan_discount_eligible = lambda plan, require=False: True
		api_stub._verify_discount_supervisor = (
			lambda prop, supervisor, pin, amount_home=0.0, requester=None: self.authz.verify_supervisor(
				prop, supervisor, pin, requester=requester
			)
		)

		ledger_stub = ModuleType("kamra.ledger")
		ledger_stub.ensure_default_reason_codes = lambda: None
		ledger_stub.list_exchange_rates = lambda prop: {
			"business_date": "2026-12-10",
			"posting_rates": [
				{"currency": "USD", "rate": 4198.45, "status": "Available", "date": "2026-12-10"},
			],
		}

		packages_stub = ModuleType("kamra.packages")
		packages_stub.meal_element_package = lambda doc, prop: None
		packages_stub.split_package_night = lambda *args, **kwargs: {"elements": [], "room_net": Decimal(0)}

		savings_stub = ModuleType("kamra.savings")

		def _fake_log_action(action_type, **kwargs):
			self.logged_actions.append({"action_type": action_type, **kwargs})
			return f"LOG-{len(self.logged_actions)}"

		savings_stub.log_action = _fake_log_action

		self._extra_stubs = {
			"kamra.erp_bridge": erp_bridge,
			"kamra.api": api_stub,
			"kamra.ledger": ledger_stub,
			"kamra.packages": packages_stub,
			"kamra.savings": savings_stub,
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
			business_date="2026-12-10",
			rates_include_tax=1,
			gst_rate_low=18,
			gst_rate_high=18,
		)
		self.rt = "STD"
		self.add("Room Type", self.rt, property=self.prop, base_price=629768)
		self.frappe.session.user = "gm@tankhill.local"
		self.authz.restricted_properties = lambda user=None: None

		self.kv_settings: dict[str, object] = {}
		self.settings.get_setting = lambda prop, key, default=None: self.kv_settings.get(
			key, self.settings.SETTINGS[key][1].default if key in self.settings.SETTINGS else default
		)
		self.fixed_rate.get_setting = self.settings.get_setting

		self.published_home = Decimal("629768")
		self.usd_fx = Decimal("4198.45")

		self.pricing.posting_fx_rate = lambda prop, cur, day=None: (
			(Decimal(1), str(day or "2026-12-10")) if cur == "UGX" else (self.usd_fx, "2026-12-10")
		)
		self.pricing.room_gst_rate = lambda prop, rt, val: Decimal("18")

		def _fake_quote(prop, rt, ci, co, adults, children, meal_plan, rate_plan, *, agreed_rate=None, **kw):
			rate_val = float(agreed_rate) if agreed_rate is not None else float(self.published_home)
			net_val = round(rate_val / 1.18)
			tax_val = round(rate_val - net_val)
			return {
				"amount_after_tax": rate_val,
				"agreed_rate": rate_val,
				"nightly": [
					{
						"date": str(ci),
						"rate": net_val,
						"room_net": net_val,
						"room_tax": tax_val,
						"sold_room_gross": rate_val,
						"gst_rate": 18,
						"room_gst_rate": 18,
					}
				],
			}

		self.pricing.quote = _fake_quote
		self.pricing.quote_with_contract = lambda *a, **kw: _fake_quote(*a, **kw)

		orig_get_doc = self.frappe.get_doc

		def _get_doc_with_quote_rows(doctype, name=None, **kw):
			doc = orig_get_doc(doctype, name, **kw)
			if isinstance(doctype, dict) and doctype.get("doctype") == "Reservation":
				doc["quote_night_rows"] = lambda q: [
					{"stay_date": n["date"], "rate": n["room_net"]} for n in q["nightly"]
				]
			return doc

		self.frappe.get_doc = _get_doc_with_quote_rows

		orig_get_value = self.frappe.db.get_value

		def _get_value(dt, flt, fn="name", as_dict=False, **kw):
			if dt == "Reason Code":
				code = flt.get("name") if isinstance(flt, dict) else flt
				if code == "RATE-PROMO":
					return Doc(name="RATE-PROMO", requires_supervisor=0)
				return None
			return orig_get_value(dt, flt, fn, as_dict=as_dict, **kw)

		self.frappe.db.get_value = _get_value

	def _plan(self, amount, currency="USD", basis="gross", reason_code="RATE-PROMO"):
		return self.fixed_rate.plan_fixed_rate(
			self.prop,
			self.rt,
			None,
			"2026-12-11",
			"2026-12-12",
			amount=amount,
			currency=currency,
			basis=basis,
			adults=2,
			children=0,
			meal_plan=None,
			business_date="2026-12-10",
			reason_code=reason_code,
		)

	def test_settings_registry_registers_rate_variance_confirm_pct(self):
		self.assertIn("rate_variance_confirm_pct", self.settings.SETTINGS)
		mod, spec = self.settings.SETTINGS["rate_variance_confirm_pct"]
		self.assertEqual(mod.id, "finance")
		self.assertEqual(spec.default, 0)
		self.assertEqual(spec.type, "number")
		self.assertEqual(spec.min, 0)
		self.assertEqual(spec.max, 1000)
		self.assertEqual(spec.unit, "%")
		self.assertEqual(set(spec.editors or ()), {"Hotel Admin", "Finance"})

	def test_booking_options_for_rates_returns_rate_variance_confirm_pct(self):
		opts_default = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertIn("rate_variance_confirm_pct", opts_default)
		self.assertEqual(opts_default["rate_variance_confirm_pct"], 0)

		self.kv_settings["rate_variance_confirm_pct"] = 100
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts["rate_variance_confirm_pct"], 100)

	def test_manager_usd_350000_triggers_kmr_rate_002_and_confirm_logs_audit(self):
		self.can_set_rate_flag = True
		self.kv_settings["rate_variance_confirm_pct"] = 100

		q, gate = self._plan(350000, currency="USD")
		plan = q["fixed_rate"]
		self.assertTrue(plan["needs_variance_confirmation"])
		self.assertEqual(plan["rate_variance_confirm_pct"], 100.0)
		self.assertGreater(plan["variance_pct"], 233000.0)

		exc_cls = self.fixed_rate.RateVarianceConfirmationRequired
		self.assertTrue(issubclass(exc_cls, ValidationError))

		with self.assertRaises(exc_cls) as ctx:
			self.fixed_rate.authorize(
				self.prop, plan, gate, "RATE-PROMO", "Check currency", None, None
			)
		msg = str(ctx.exception)
		self.assertIn("KMR-RATE-002", msg)
		self.assertIn("USD 350,000.00", msg)
		self.assertIn("UGX 1,469,457,500", msg)
		self.assertIn("UGX 629,768", msg)
		self.assertIn("%", msg)
		self.assertIn("Nothing was booked", msg)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg), msg)

		# With confirm_rate_variance=1 -> passes and records confirmed variance in audit log
		gate2, approver = self.fixed_rate.authorize(
			self.prop,
			plan,
			gate,
			"RATE-PROMO",
			"Confirmed presidential villa buyout",
			None,
			None,
			confirm_rate_variance=1,
		)
		self.assertTrue(plan.get("variance_confirmed"))
		terms = self.fixed_rate.booking_terms(plan, "RATE-PROMO", "Confirmed presidential villa buyout")
		self.assertTrue(terms.get("variance_confirmed"))
		self.assertEqual(terms.get("rate_variance_confirm_pct"), 100.0)
		self.assertGreater(terms.get("variance_pct"), 233000.0)

		fake_night = Doc(stay_date="2026-12-11", rate_code_amount=629768, db_set=lambda *a, **k: None)
		fake_doc = Doc(property=self.prop, name="RES-2026-99999", fixed_rate=1, night_rates=[fake_night])
		self.fixed_rate.record_booking(fake_doc, plan, gate2, approver, terms)

		self.assertEqual(len(self.logged_actions), 1)
		entry = self.logged_actions[0]
		self.assertEqual(entry["action_type"], "fixed_rate_set")
		self.assertIn("KMR-RATE-002", entry.get("rationale") or "")
		self.assertTrue(entry["after_snapshot"]["variance_confirmed"])

	def test_symmetric_downward_ugx_350_triggers_kmr_rate_002(self):
		self.can_set_rate_flag = True
		self.kv_settings["rate_variance_confirm_pct"] = 50

		# UGX 350 vs UGX 629,768 -> -99.94% -> exceeds 50% threshold symmetrically
		q_low, gate_low = self._plan(350, currency="UGX")
		plan_low = q_low["fixed_rate"]
		self.assertTrue(plan_low["needs_variance_confirmation"])
		self.assertLess(plan_low["variance_pct"], -99.9)

		with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired) as ctx:
			self.fixed_rate.authorize(self.prop, plan_low, gate_low, "RATE-PROMO", "", None, None)
		msg = str(ctx.exception)
		self.assertIn("KMR-RATE-002", msg)
		self.assertIn("-99.9%", msg)
		self.assertIn("Nothing was booked", msg)

		# Confirmed downward variance passes
		self.fixed_rate.authorize(
			self.prop, plan_low, gate_low, "RATE-PROMO", "", None, None, confirm_rate_variance=1
		)
		self.assertTrue(plan_low.get("variance_confirmed"))

		# Within ratio threshold 50% (published/entry <= 1.5 -> entry >= 419,846; entry/published <= 1.5 -> entry <= 944,652)
		for safe_amount in (450000, 900000):
			with self.subTest(safe_amount=safe_amount):
				q_ok, gate_ok = self._plan(safe_amount, currency="UGX")
				self.assertFalse(q_ok["fixed_rate"]["needs_variance_confirmation"])
				self.fixed_rate.authorize(
					self.prop, q_ok["fixed_rate"], gate_ok, "RATE-PROMO", "", None, None
				)

	def test_p1_2_downward_ratio_measure_at_threshold_100(self):
		"""P1-2: Downward slips trigger KMR-RATE-002 at threshold=100 via symmetric ratio measure."""
		self.can_set_rate_flag = True
		self.kv_settings["rate_variance_confirm_pct"] = 100

		# UGX 350 on UGX 629,768 -> ratio = (629768 - 350)/350 * 100 = 179,833.7% > 100%
		q_low, gate_low = self._plan(350, currency="UGX")
		plan_low = q_low["fixed_rate"]
		self.assertTrue(plan_low["needs_variance_confirmation"])
		self.assertLess(plan_low["variance_pct"], -99.9)
		with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired) as ctx:
			self.fixed_rate.authorize(self.prop, plan_low, gate_low, "RATE-PROMO", "", None, None)
		msg = str(ctx.exception)
		self.assertIn("KMR-RATE-002", msg)
		self.assertIn("-99.9%", msg)
		self.assertIn("Nothing was booked", msg)

		# Confirmed downward slip at threshold 100 passes
		self.fixed_rate.authorize(
			self.prop, plan_low, gate_low, "RATE-PROMO", "", None, None, confirm_rate_variance=1
		)
		self.assertTrue(plan_low.get("variance_confirmed"))

		# -60% (ratio 150% > 100%) and just below 0.5x published (314,883 -> ratio 100.0006% > 100%) trigger
		for trigger_amount in (251907, 314883, 1259537):
			with self.subTest(trigger_amount=trigger_amount):
				q_hit, gate_hit = self._plan(trigger_amount, currency="UGX")
				self.assertTrue(q_hit["fixed_rate"]["needs_variance_confirmation"])
				with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired):
					self.fixed_rate.authorize(
						self.prop, q_hit["fixed_rate"], gate_hit, "RATE-PROMO", "", None, None
					)

		# Exact 0.5x (314,884 -> ratio 100%), exact 2x (1,259,536 -> ratio 100%), and interior amounts pass
		for safe_amount in (314884, 400000, 900000, 1259536):
			with self.subTest(safe_amount=safe_amount):
				q_ok, gate_ok = self._plan(safe_amount, currency="UGX")
				self.assertFalse(q_ok["fixed_rate"]["needs_variance_confirmation"])
				self.fixed_rate.authorize(
					self.prop, q_ok["fixed_rate"], gate_ok, "RATE-PROMO", "", None, None
				)

	def test_p2_1_all_zero_published_season_triggers_kmr_rate_002_without_zero_pct(self):
		"""P2-1: When every night has published <= 0, positive entry exceeds any positive threshold."""
		self.can_set_rate_flag = True
		self.published_home = Decimal("0")
		self.kv_settings["rate_variance_confirm_pct"] = 100

		q, gate = self._plan(350000, currency="USD")
		plan = q["fixed_rate"]
		self.assertTrue(plan["needs_variance_confirmation"])
		self.assertEqual(plan["variance_published_home"], 0.0)
		self.assertIsNone(plan["variance_pct"])

		with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired) as ctx:
			self.fixed_rate.authorize(self.prop, plan, gate, "RATE-PROMO", "", None, None)
		msg = str(ctx.exception)
		self.assertIn("KMR-RATE-002", msg)
		self.assertIn("USD 350,000.00", msg)
		self.assertIn("UGX 1,469,457,500", msg)
		self.assertIn("UGX 0", msg)
		self.assertIn("Nothing was booked", msg)
		self.assertNotIn("0%", msg)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg), msg)

		# Confirmed booking passes and writes clean audit rationale without misleading 0%
		gate2, approver = self.fixed_rate.authorize(
			self.prop, plan, gate, "RATE-PROMO", "Zero season override", None, None, confirm_rate_variance=1
		)
		self.assertTrue(plan.get("variance_confirmed"))
		terms = self.fixed_rate.booking_terms(plan, "RATE-PROMO", "Zero season override")
		fake_night = Doc(stay_date="2026-12-11", rate_code_amount=0, db_set=lambda *a, **k: None)
		fake_doc = Doc(property=self.prop, name="RES-2026-ZERO", fixed_rate=1, night_rates=[fake_night])
		self.fixed_rate.record_booking(fake_doc, plan, gate2, approver, terms)
		self.assertEqual(len(self.logged_actions), 1)
		rationale = self.logged_actions[0].get("rationale") or ""
		self.assertIn("KMR-RATE-002", rationale)
		self.assertNotIn("0% vs", rationale)

		# Setting 0 still disables gate even for all-zero published season
		self.kv_settings["rate_variance_confirm_pct"] = 0
		q_off, gate_off = self._plan(350000, currency="USD")
		self.assertFalse(q_off["fixed_rate"]["needs_variance_confirmation"])
		self.fixed_rate.authorize(self.prop, q_off["fixed_rate"], gate_off, "RATE-PROMO", "", None, None)

	def test_p3_2_near_threshold_variance_never_rounds_down_to_threshold(self):
		"""P3-2: Variance exceeding threshold by a tiny fraction never displays rounded down to threshold."""
		self.can_set_rate_flag = True
		self.kv_settings["rate_variance_confirm_pct"] = 100

		# 1,259,537 vs 629,768 -> +100.0001587886...% -> must not display as "+100%"
		q_up, gate_up = self._plan(1259537, currency="UGX")
		self.assertTrue(q_up["fixed_rate"]["needs_variance_confirmation"])
		with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired) as ctx_up:
			self.fixed_rate.authorize(self.prop, q_up["fixed_rate"], gate_up, "RATE-PROMO", "", None, None)
		msg_up = str(ctx_up.exception)
		self.assertIn("KMR-RATE-002", msg_up)
		self.assertIn("+100.0002%", msg_up)
		self.assertNotIn("+100%", msg_up)

		# 314,883 vs 629,768 -> -50.0001587886...% (ratio 100.000635%) -> must not display as "-50%"
		q_dn, gate_dn = self._plan(314883, currency="UGX")
		self.assertTrue(q_dn["fixed_rate"]["needs_variance_confirmation"])
		with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired) as ctx_dn:
			self.fixed_rate.authorize(self.prop, q_dn["fixed_rate"], gate_dn, "RATE-PROMO", "", None, None)
		msg_dn = str(ctx_dn.exception)
		self.assertIn("-50.0002%", msg_dn)
		self.assertNotIn("-50%", msg_dn)

		# Ultra-tiny overshoot rounds away from zero at 4 decimal places
		self.assertEqual(
			self.fixed_rate._fmt_signed_pct(Decimal("100.0000001"), threshold=Decimal("100")),
			"+100.0001",
		)

	def test_setting_zero_disables_gate_backward_compatible(self):
		self.can_set_rate_flag = True
		self.kv_settings["rate_variance_confirm_pct"] = 0

		for amount, cur in ((350000, "USD"), (350, "UGX")):
			with self.subTest(amount=amount, cur=cur):
				q, gate = self._plan(amount, currency=cur)
				self.assertFalse(q["fixed_rate"]["needs_variance_confirmation"])
				self.fixed_rate.authorize(
					self.prop, q["fixed_rate"], gate, "RATE-PROMO", "", None, None
				)

	def test_applies_to_front_desk_role_before_pin_check_and_preserves_pin_enforcement(self):
		self.can_set_rate_flag = False
		self.kv_settings["rate_variance_confirm_pct"] = 50
		self.records["Has Role"] = [Doc(parent="gm@tankhill.local", parenttype="User", role="Hotel Admin")]
		self.records["Cashier PIN"] = [Doc(name="gm@tankhill.local")]
		self.records["User"] = [
			Doc(name="gm@tankhill.local", full_name="GM", enabled=1, user_type="System User")
		]
		self.frappe.session.user = "desk@tankhill.local"

		q, gate = self._plan(350, currency="UGX")
		self.assertTrue(q["fixed_rate"]["needs_variance_confirmation"])
		self.assertTrue(gate.required)

		# Without confirmation -> KMR-RATE-002 even though no PIN was supplied
		with self.assertRaises(self.fixed_rate.RateVarianceConfirmationRequired) as ctx:
			self.fixed_rate.authorize(self.prop, q["fixed_rate"], gate, "RATE-PROMO", "", None, None)
		self.assertIn("KMR-RATE-002", str(ctx.exception))

		# With confirm_rate_variance=1 -> still enforces supervisor PIN (PermissionDenied)
		with self.assertRaises(PermissionDenied):
			self.fixed_rate.authorize(
				self.prop, q["fixed_rate"], gate, "RATE-PROMO", "", None, None, confirm_rate_variance=1
			)

	def test_api_booking_entrypoints_accept_confirm_variance_parameters(self):
		tree = ast.parse((ROOT / "kamra" / "api.py").read_text(encoding="utf-8"))
		funcs = {
			node.name: node
			for node in tree.body
			if isinstance(node, ast.FunctionDef)
			and node.name in ("create_booking", "_create_booking", "walk_in", "create_group_booking", "get_quote")
		}
		self.assertEqual(
			set(funcs),
			{"create_booking", "_create_booking", "walk_in", "create_group_booking", "get_quote"},
		)
		for name, fn in funcs.items():
			all_args = {a.arg for a in fn.args.args} | {a.arg for a in fn.args.kwonlyargs}
			with self.subTest(endpoint=name):
				self.assertIn("fixed_rate_confirm_variance", all_args)
				self.assertIn("confirm_rate_variance", all_args)


try:
	import frappe as _real_frappe

	from kamra import api as _kamra_api
	from kamra import fixed_rate as _kamra_fixed_rate
	from kamra import pricing as _kamra_pricing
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
	PROP_GUARD = "UT Rate Variance Guard"

	class TestFixedRateVarianceConfirmBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-RATE-GUARD (KMR-RATE-002)."""

		properties = (PROP_GUARD,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			make_property(
				PROP_GUARD,
				country="Uganda",
				currency="UGX",
				business_date=d(0),
				gst_rate_low=18,
				gst_rate_high=18,
				rates_include_tax=1,
			)
			self.rt = make_room_type(PROP_GUARD, base_price=629768)
			self.room1 = make_room(PROP_GUARD, self.rt, "201")
			self.room2 = make_room(PROP_GUARD, self.rt, "202")
			self.stay = dict(
				property=PROP_GUARD,
				room_type=self.rt,
				check_in_date=d(1),
				check_out_date=d(3),
			)
			self.fx = patch.object(
				_kamra_pricing, "posting_fx_rate", return_value=(Decimal("4198.45"), d(0))
			)
			self.fx.start()
			self.addCleanup(self.fx.stop)

		def test_manager_usd_350000_blocked_and_confirmed_with_audit_log(self):
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 100)
			exc_cls = _kamra_fixed_rate.RateVarianceConfirmationRequired

			# Quote preview reports needs_variance_confirmation without throwing
			q = _kamra_api.get_quote(
				**self.stay,
				fixed_rate_amount=350000,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
			)
			self.assertTrue(q["fixed_rate"]["needs_variance_confirmation"])
			self.assertEqual(q["fixed_rate"]["rate_variance_confirm_pct"], 100.0)
			self.assertGreater(q["fixed_rate"]["variance_pct"], 233000.0)

			# Unconfirmed booking refuses with KMR-RATE-002 and inserts nothing
			with self.assertRaises(exc_cls) as ctx:
				_kamra_api.create_booking(
					**self.stay,
					guest_name="Fat Finger Manager",
					fixed_rate_amount=350000,
					fixed_rate_currency="USD",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-PROMO",
				)
			self.assertIn("KMR-RATE-002", str(ctx.exception))
			self.assertIn("Nothing was booked", str(ctx.exception))
			self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_GUARD}), 0)

			# Confirmed via confirm_rate_variance=1 books and logs variance in audit row
			booked = _kamra_api.create_booking(
				**self.stay,
				guest_name="Confirmed Manager Guest",
				fixed_rate_amount=350000,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-PROMO",
				confirm_rate_variance=1,
			)
			res_name = booked["reservation"]
			log = _real_frappe.db.get_value(
				"Agent Action Log",
				{"reference_name": res_name, "action_type": "fixed_rate_set"},
				["rationale", "after_snapshot"],
				as_dict=True,
			)
			self.assertIsNotNone(log)
			self.assertIn("KMR-RATE-002", log.rationale or "")
			after = json.loads(log.after_snapshot)
			self.assertTrue(after.get("variance_confirmed"))
			self.assertEqual(after.get("rate_variance_confirm_pct"), 100.0)
			self.assertGreater(after.get("variance_pct"), 233000.0)

		def test_manager_ugx_350_symmetric_negative_variance_blocked_and_confirmed(self):
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 50)
			exc_cls = _kamra_fixed_rate.RateVarianceConfirmationRequired

			with self.assertRaises(exc_cls) as ctx:
				_kamra_api.create_booking(
					**self.stay,
					guest_name="Low Rate Manager",
					fixed_rate_amount=350,
					fixed_rate_currency="UGX",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-PROMO",
				)
			self.assertIn("KMR-RATE-002", str(ctx.exception))
			self.assertIn("-99.9%", str(ctx.exception))
			self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_GUARD}), 0)

			booked = _kamra_api.create_booking(
				**self.stay,
				guest_name="Low Rate Confirmed",
				fixed_rate_amount=350,
				fixed_rate_currency="UGX",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_confirm_variance=1,
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", booked["reservation"]))

		def test_setting_zero_is_backward_compatible(self):
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 0)
			booked = _kamra_api.create_booking(
				**self.stay,
				guest_name="Zero Gate Guest",
				fixed_rate_amount=350000,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-PROMO",
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", booked["reservation"]))

		def test_walk_in_enforces_kmr_rate_002_and_accepts_confirmation(self):
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 100)
			exc_cls = _kamra_fixed_rate.RateVarianceConfirmationRequired

			with patch("kamra.business_date.effective_walk_in_check_in", return_value=d(0)):
				with self.assertRaises(exc_cls) as ctx:
					_kamra_api.walk_in(
						PROP_GUARD,
						self.rt,
						self.room1,
						d(1),
						"Walk In Fat Finger",
						defer_check_in=1,
						fixed_rate_amount=350000,
						fixed_rate_currency="USD",
						fixed_rate_basis="gross",
						fixed_rate_reason_code="RATE-PROMO",
					)
				self.assertIn("KMR-RATE-002", str(ctx.exception))
				self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_GUARD}), 0)

				ok = _kamra_api.walk_in(
					PROP_GUARD,
					self.rt,
					self.room1,
					d(1),
					"Walk In Confirmed",
					defer_check_in=1,
					fixed_rate_amount=350000,
					fixed_rate_currency="USD",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-PROMO",
					fixed_rate_confirm_variance=1,
				)
				self.assertTrue(_real_frappe.db.exists("Reservation", ok["reservation"]))

		def test_manager_ugx_350_blocked_at_threshold_100(self):
			"""P1-2 bench: UGX 350 on UGX 629,768 room must refuse at OD-1 threshold 100."""
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 100)
			exc_cls = _kamra_fixed_rate.RateVarianceConfirmationRequired

			q = _kamra_api.get_quote(
				**self.stay,
				fixed_rate_amount=350,
				fixed_rate_currency="UGX",
				fixed_rate_basis="gross",
			)
			self.assertTrue(q["fixed_rate"]["needs_variance_confirmation"])
			self.assertLess(q["fixed_rate"]["variance_pct"], -99.9)

			with self.assertRaises(exc_cls) as ctx:
				_kamra_api.create_booking(
					**self.stay,
					guest_name="Downward Fat Finger 100",
					fixed_rate_amount=350,
					fixed_rate_currency="UGX",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-PROMO",
				)
			self.assertIn("KMR-RATE-002", str(ctx.exception))
			self.assertIn("-99.9%", str(ctx.exception))
			self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_GUARD}), 0)

			booked = _kamra_api.create_booking(
				**self.stay,
				guest_name="Downward Fat Finger 100 Confirmed",
				fixed_rate_amount=350,
				fixed_rate_currency="UGX",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_confirm_variance=1,
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", booked["reservation"]))

		def test_all_zero_published_season_blocked_and_confirmed(self):
			"""P2-1 bench: Room with an absolute 0-priced season must not silently bypass KMR-RATE-002."""
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 100)
			season = _real_frappe.get_doc(
				{
					"doctype": "Season",
					"property": PROP_GUARD,
					"season_name": "UT Zero Published Season",
					"room_type": self.rt,
					"start_date": d(1),
					"end_date": d(3),
					"adjustment_type": "Absolute",
					"adjustment_value": 0,
					"priority": 100,
				}
			).insert(ignore_permissions=True)
			self.addCleanup(
				lambda: _real_frappe.db.exists("Season", season.name)
				and _real_frappe.delete_doc("Season", season.name, force=True, ignore_permissions=True)
			)
			stay_zero = dict(self.stay)
			exc_cls = _kamra_fixed_rate.RateVarianceConfirmationRequired

			q = _kamra_api.get_quote(
				**stay_zero,
				fixed_rate_amount=350000,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
			)
			self.assertTrue(q["fixed_rate"]["needs_variance_confirmation"])
			self.assertEqual(q["fixed_rate"]["variance_published_home"], 0.0)
			self.assertIsNone(q["fixed_rate"]["variance_pct"])

			with self.assertRaises(exc_cls) as ctx:
				_kamra_api.create_booking(
					**stay_zero,
					guest_name="Zero Season Fat Finger",
					fixed_rate_amount=350000,
					fixed_rate_currency="USD",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-PROMO",
				)
			msg = str(ctx.exception)
			self.assertIn("KMR-RATE-002", msg)
			self.assertIn("UGX 0", msg)
			self.assertNotIn("0%", msg)
			self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_GUARD}), 0)

			booked = _kamra_api.create_booking(
				**stay_zero,
				guest_name="Zero Season Confirmed",
				fixed_rate_amount=350000,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-PROMO",
				confirm_rate_variance=1,
			)
			self.assertTrue(_real_frappe.db.exists("Reservation", booked["reservation"]))
			log = _real_frappe.db.get_value(
				"Agent Action Log",
				{"reference_name": booked["reservation"], "action_type": "fixed_rate_set"},
				"rationale",
			)
			self.assertIn("KMR-RATE-002", log or "")

		def test_create_group_booking_refuses_atomically_on_one_bad_row(self):
			set_setting(PROP_GUARD, "rate_variance_confirm_pct", 100)
			exc_cls = _kamra_fixed_rate.RateVarianceConfirmationRequired

			rooms = [
				{
					"room_type": self.rt,
					"fixed_rate_amount": 150,
					"fixed_rate_currency": "USD",
					"fixed_rate_basis": "gross",
				},
				{
					"room_type": self.rt,
					"fixed_rate_amount": 350000,
					"fixed_rate_currency": "USD",
					"fixed_rate_basis": "gross",
				},
			]
			with self.assertRaises(exc_cls) as ctx:
				_kamra_api.create_group_booking(
					PROP_GUARD,
					"Atomic Variance Refusal",
					d(1),
					d(3),
					rooms,
					"Group Leader",
					fixed_rate_reason_code="RATE-PROMO",
				)
			self.assertIn("KMR-RATE-002", str(ctx.exception))
			# Zero reservations and zero group headers remain after atomic rollback
			self.assertEqual(_real_frappe.db.count("Reservation", {"property": PROP_GUARD}), 0)
			self.assertFalse(
				_real_frappe.db.exists("Group Booking", {"group_name": "Atomic Variance Refusal"})
			)

			# Confirming only the offending row allows the whole group to book
			rooms[1]["fixed_rate_confirm_variance"] = 1
			out = _kamra_api.create_group_booking(
				PROP_GUARD,
				"Atomic Variance Confirmed",
				d(1),
				d(3),
				rooms,
				"Group Leader",
				fixed_rate_reason_code="RATE-PROMO",
			)
			self.assertEqual(len(out["created"]), 2)
			second_log = _real_frappe.db.get_value(
				"Agent Action Log",
				{"reference_name": out["created"][1], "action_type": "fixed_rate_set"},
				"rationale",
			)
			self.assertIn("KMR-RATE-002", second_log or "")
