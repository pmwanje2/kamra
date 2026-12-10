"""RED->GREEN tests for Kamra Wave A PR K-RATE-ENTRY (P0-04 bridged ERP tax basis & P2-01 KMR-PIN-001).

Runs both siteless (``python3 -m unittest kamra.tests.test_fixed_rate_bridged_tax_basis``)
and inside a Frappe bench (registered under ``kamra/tests/ci_modules.d/``).
"""

from __future__ import annotations

import re
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, PermissionDenied, RateMatrixHarness, ValidationError

FORBIDDEN_VENDOR_RE = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)


class TestFixedRateBridgedTaxBasisAndEmptyApprovers(RateMatrixHarness):
	modules = (
		"kamra.settings",
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.pricing",
		"kamra.fixed_rate",
	)

	def extra_modules(self):
		self.erp_tax_active = False
		self.tax_basis_response = None
		self.tax_basis_error = None
		self.doa_script = None
		self.bridge_scripts: dict[str, object] = {}

		erp_bridge = ModuleType("kamra.erp_bridge")
		erp_bridge.erp_determines_tax = lambda: bool(self.erp_tax_active)
		erp_bridge.is_bridge_active = lambda: bool(self.erp_tax_active)
		erp_bridge.get_bridge_script = self._get_bridge_script
		erp_bridge.bridge_call = self._bridge_call
		erp_bridge.call_bridge_script = lambda script, form, response_types=None: {"ok": 1}

		# Stub modules lazily imported by fixed_rate.py
		api_stub = ModuleType("kamra.api")
		api_stub.agent_channel = lambda: None
		api_stub._can_set_rate = lambda: False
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
				{"currency": "GBP", "rate": 5434.78, "status": "Available", "date": "2026-12-10"},
			],
		}

		packages_stub = ModuleType("kamra.packages")
		packages_stub.meal_element_package = lambda doc, prop: None
		packages_stub.split_package_night = lambda *args, **kwargs: {"elements": [], "room_net": Decimal(0)}

		return {
			"kamra.erp_bridge": erp_bridge,
			"kamra.api": api_stub,
			"kamra.ledger": ledger_stub,
			"kamra.packages": packages_stub,
		}

	def _get_bridge_script(self, method: str):
		if method == "hospitality_kamra.tax_basis" and self.erp_tax_active:
			return object()
		if method in ("siteops_doa.verify_floor_authority", "siteops_doa.verify_floor_pin"):
			return self.doa_script
		return self.bridge_scripts.get(method)

	def _bridge_call(self, api_method: str, *, response_types=None, **form):
		self.bridge_calls.append((api_method, dict(form)))
		if api_method == "hospitality_kamra.tax_basis":
			if not self.erp_tax_active:
				return None
			if self.tax_basis_error is not None:
				raise self.tax_basis_error
			return self.tax_basis_response
		return super().bridge_call(api_method, response_types=response_types, **form)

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
		self.frappe.local.message_log = []
		self.frappe.session.user = "desk@tankhill.local"
		self.authz.restricted_properties = lambda user=None: None

		# On Uganda bridged sites, the country pack returns 0% (KMR-TAX-001) because ERP owns tax.
		self.pack_tax = Decimal("18")
		self.pricing.room_gst_rate = lambda prop, rt, value: Decimal("0") if self.erp_tax_active else self.pack_tax

	def _enable_bridged_tax(self, response, *, error=None):
		self.erp_tax_active = True
		self.tax_basis_response = response
		self.tax_basis_error = error

	# ── P0-04: Bridged ERP tax basis in _entry and booking_options_for_rates ──

	def test_p0_04_bridged_inclusive_net_entry_uses_erp_18_pct_not_0_pct_pack_slab(self):
		self._enable_bridged_tax({"label": "VAT", "rate": 18, "inclusive": True, "determined": True})

		# GBP 110.50 @ 5434.78 = UGX 600,543 (nearest whole UGX)
		gbp_amount = Decimal("110.50")
		fx_rate = Decimal("5434.78")
		home_amount = self.pricing.round_rate_amount(gbp_amount * fx_rate, 0, "Nearest", "UGX")
		self.assertEqual(home_amount, Decimal("600543"))

		# At 0 decimals (whole UGX): round(600543 * 1.18) = 708641 (NOT 600543!)
		entry_0dp = self.fixed_rate._entry(self.prop, self.rt, home_amount, "net", True, 0)
		self.assertEqual(entry_0dp, Decimal("708641"))

		# At night_rate_places (2dp): 600543 * 1.18 = 708640.74 (NOT 600543.00!)
		entry_2dp = self.fixed_rate._entry(self.prop, self.rt, home_amount, "net", True, 2)
		self.assertEqual(entry_2dp, Decimal("708640.74"))

		# Matching basis ("gross") leaves home_amount unchanged
		self.assertEqual(
			self.fixed_rate._entry(self.prop, self.rt, home_amount, "gross", True, 0),
			Decimal("600543"),
		)

		# booking_options_for_rates exposes structured tax_basis
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(
			opts["tax_basis"],
			{"label": "VAT", "rate": 18.0, "inclusive": True, "determined": True},
		)

	def test_p0_04_bridged_undetermined_refuses_mismatched_basis_with_kmr_rate_003(self):
		# Case 1: Inclusive property, determined=False, basis="net" -> KMR-RATE-003
		self._enable_bridged_tax({"label": "", "rate": 0, "inclusive": 0, "determined": False})
		with self.assertRaises(ValidationError) as ctx:
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", True, 2)
		msg = str(ctx.exception)
		self.assertIn("KMR-RATE-003", msg)
		self.assertIn("tax-inclusive", msg)
		self.assertIn("Finance", msg)
		self.assertIn("Nothing was booked", msg)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg), msg)

		# Matching basis ("gross") on inclusive property is still accepted when determined=False
		self.assertEqual(
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "gross", True, 0),
			Decimal("600543"),
		)

		# booking_options_for_rates reports determined=False and keeps property inclusive flag
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts["tax_basis"]["determined"], False)
		self.assertEqual(opts["tax_basis"]["inclusive"], True)

		# Case 2: Exclusive property, determined=False, basis="gross" -> KMR-RATE-003
		self.docs[("Property", self.prop)]["rates_include_tax"] = 0
		with self.assertRaises(ValidationError) as ctx_exc:
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "gross", False, 2)
		msg_exc = str(ctx_exc.exception)
		self.assertIn("KMR-RATE-003", msg_exc)
		self.assertIn("tax-exclusive", msg_exc)
		self.assertIn("Finance", msg_exc)
		self.assertIn("Nothing was booked", msg_exc)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg_exc), msg_exc)

		# Matching basis ("net") on exclusive property is accepted when determined=False
		self.assertEqual(
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", False, 0),
			Decimal("600543"),
		)

	def test_p0_04_bridged_tax_basis_bridge_error_refuses_with_kmr_rate_003_and_options_degrade(self):
		self._enable_bridged_tax(None, error=ValidationError("HSP-TAX-002: Missing tax template"))
		with self.assertRaises(ValidationError) as ctx:
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", True, 2)
		msg = str(ctx.exception)
		self.assertIn("KMR-RATE-003", msg)
		self.assertIn("HSP-TAX-002", msg)

		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts["tax_basis"]["determined"], False)

	def test_p0_04_bridged_exclusive_gross_entry_divides_by_1_18(self):
		self.docs[("Property", self.prop)]["rates_include_tax"] = 0
		self._enable_bridged_tax({"label": "VAT", "rate": 18, "inclusive": False, "determined": True})

		# 118,000 gross / 1.18 = 100,000 net
		entry = self.fixed_rate._entry(self.prop, self.rt, Decimal("118000"), "gross", False, 2)
		self.assertEqual(entry, Decimal("100000.00"))

	def test_p3_02_bridged_erp_property_basis_conflict_refuses_consistently_in_entry_plan_and_options(self):
		# Property is tax-inclusive (rates_include_tax=1), ERP template says exclusive (inclusive=False).
		# _entry must NOT silently turn gross 118,000 into 100,000 while plan_fixed_rate locks on inclusive basis.
		self.docs[("Property", self.prop)]["rates_include_tax"] = 1
		self._enable_bridged_tax({"label": "VAT", "rate": 18, "inclusive": False, "determined": True})

		with self.assertRaises(ValidationError) as ctx_entry:
			self.fixed_rate._entry(self.prop, self.rt, Decimal("118000"), "gross", True, 2)
		msg = str(ctx_entry.exception)
		self.assertIn("KMR-RATE-003", msg)
		self.assertIn("Finance", msg)
		self.assertIn("Nothing was booked", msg)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg), msg)

		with self.assertRaises(ValidationError) as ctx_plan:
			self.fixed_rate.plan_fixed_rate(
				self.prop,
				self.rt,
				None,
				"2026-12-10",
				"2026-12-11",
				amount=118000,
				currency="UGX",
				basis="gross",
				adults=2,
				children=0,
				meal_plan=None,
				business_date="2026-12-10",
			)
		self.assertIn("KMR-RATE-003", str(ctx_plan.exception))

		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts["tax_basis"]["determined"], False)
		self.assertEqual(opts["tax_basis"]["inclusive"], True)

		# Reverse conflict: property exclusive, ERP determined inclusive -> also refuses with KMR-RATE-003
		self.docs[("Property", self.prop)]["rates_include_tax"] = 0
		self._enable_bridged_tax({"label": "VAT", "rate": 18, "inclusive": True, "determined": True})
		with self.assertRaises(ValidationError) as ctx_rev:
			self.fixed_rate._entry(self.prop, self.rt, Decimal("100000"), "net", False, 2)
		self.assertIn("KMR-RATE-003", str(ctx_rev.exception))
		self.assertIn("Nothing was booked", str(ctx_rev.exception))
		opts_rev = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(opts_rev["tax_basis"]["determined"], False)
		self.assertEqual(opts_rev["tax_basis"]["inclusive"], False)

	def test_p3_03_options_tax_basis_rejects_nan_infinity_and_negative_rates(self):
		for bad_rate in (float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", "-Infinity", "1e400", -5):
			with self.subTest(bad_rate=bad_rate):
				self._enable_bridged_tax({"label": "VAT", "rate": bad_rate, "inclusive": True, "determined": True})
				opts = self.fixed_rate.booking_options_for_rates(self.prop)
				tb = opts["tax_basis"]
				self.assertFalse(tb["determined"])
				self.assertEqual(tb["rate"], 0.0)
				self.assertEqual(tb["label"], "")
				self.assertTrue(tb["inclusive"])

				with self.assertRaises(ValidationError) as ctx:
					self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", True, 2)
				self.assertIn("KMR-RATE-003", str(ctx.exception))

	def test_p2_01_property_locale_guards_tax_basis_errors_and_scrubs_message_log(self):
		import sys
		from unittest.mock import Mock

		from kamra.tests.test_settlement_book_rate import Row, load_functions

		for exc_cls, exc_msg, rates_inc in (
			(ValidationError, "HSP-TAX-002: Missing sales tax template", 1),
			(PermissionDenied, "HSP-TAX-002: Tax bridge permission denied", 0),
		):
			with self.subTest(exc=exc_cls.__name__, rates_include_tax=rates_inc):
				msg_log = ["existing-notice"]

				def failing_tax_basis(_prop):
					msg_log.append("HSP-TAX-002 leaked toast")
					raise exc_cls(exc_msg)

				prop_doc = Row(name=self.prop, currency="UGX", locale="en-UG", rates_include_tax=rates_inc)
				fake_frappe = SimpleNamespace(
					ValidationError=ValidationError,
					PermissionError=PermissionDenied,
					local=SimpleNamespace(message_log=msg_log),
					get_cached_doc=lambda dt, name: prop_doc,
					throw=lambda m, e=ValidationError: (_ for _ in ()).throw(e(m)),
					_=str,
				)
				pack = Mock()
				pack.locale.return_value = {"currency": "UGX", "locale": "en-UG", "currency_symbol": "UGX "}
				pack.fnb_tax_rate.return_value = 0

				loc_mod = SimpleNamespace(
					front_desk_vocabulary=lambda _p, _prop: {
						"payment_modes": ["Cash"],
						"outlet_payment_modes": ["Cash"],
						"foreign_cash_mode": None,
						"cash_fx_posting_mode": None,
					},
					integrations=lambda _p: {},
					pack_for=lambda _prop: pack,
					services_tax_rate=lambda _p, _prop: 0,
					tender_choices=lambda _prop, cash_fx_allowed=False: [],
				)
				cashier_mod = SimpleNamespace(
					cashier_allowed_modes=lambda _prop: None,
					cashier_mode_is_allowed=lambda mode, allowed: bool(mode),
				)
				modules = {
					"kamra.erp_bridge": SimpleNamespace(erp_determines_tax=lambda: True),
					"kamra.localization": loc_mod,
					"kamra.masters": SimpleNamespace(desk_vocabulary=lambda: {}),
					"kamra.pricing": SimpleNamespace(tax_basis=failing_tax_basis),
					"kamra.settings": SimpleNamespace(
						get_setting=lambda _p, _k, default=None: default,
						list_setting=lambda _p, _k: ["USD"],
					),
					"kamra.cashier": cashier_mod,
				}
				ns = {"frappe": fake_frappe, "_": str, "cint": int, "_FNB_WORDS": ()}
				load_functions("api.py", "property_locale", ns)

				with patch.dict(sys.modules, modules):
					out = ns["property_locale"](self.prop)

				# Prior message_log preserved, leaked bridge error scrubbed
				self.assertEqual(msg_log, ["existing-notice"])
				self.assertIs(out["rates_include_tax"], bool(rates_inc))
				tb = out["tax_basis"]
				self.assertIsInstance(tb, dict)
				self.assertIs(tb["determined"], False)
				self.assertIs(tb["inclusive"], bool(rates_inc))
				self.assertEqual(tb["rate"], 0)
				self.assertEqual(tb["source"], "property")
				self.assertIn("HSP-TAX-002", tb["reason"])

	def test_p0_04_bridged_determined_zero_percent_is_valid(self):
		self._enable_bridged_tax({"label": "VAT", "rate": 0, "inclusive": True, "determined": True})

		# Determined 0% slab is valid: net equals gross with no KMR-RATE-003 refusal
		entry = self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", True, 0)
		self.assertEqual(entry, Decimal("600543"))

	def test_r2_p1a_bridged_zero_percent_template_on_inclusive_property_is_bookable(self):
		# Exact dict returned by shipped Hotel Property Tax Basis bridge for 0% templates
		# (0% templates carry inclusive=0 because a 0% template has no inclusion to compare).
		for label, raw_rate in (("No VAT", 0.0), ("VAT 0%", 0)):
			with self.subTest(label=label, raw_rate=raw_rate):
				self.docs[("Property", self.prop)]["rates_include_tax"] = 1
				self._enable_bridged_tax({"label": label, "rate": raw_rate, "inclusive": 0, "determined": 1})

				self.assertEqual(
					self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "gross", True, 0),
					Decimal("600543"),
				)
				self.assertEqual(
					self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", True, 0),
					Decimal("600543"),
				)
				class _ReachedQuote(Exception):
					pass

				captured_agreed = []

				def _capture_quote(*_args, agreed_rate=None, **_kwargs):
					captured_agreed.append(agreed_rate)
					raise _ReachedQuote(agreed_rate)

				for basis in ("gross", "net"):
					with patch.object(self.fixed_rate.pricing, "quote", side_effect=_capture_quote):
						with self.assertRaises(_ReachedQuote):
							self.fixed_rate.plan_fixed_rate(
								self.prop,
								self.rt,
								None,
								"2026-12-10",
								"2026-12-11",
								amount=600543,
								currency="UGX",
								basis=basis,
								adults=2,
								children=0,
								meal_plan=None,
								business_date="2026-12-10",
							)
				self.assertEqual(captured_agreed, [600543.0, 600543.0])

				opts = self.fixed_rate.booking_options_for_rates(self.prop)
				self.assertEqual(
					opts["tax_basis"],
					{"label": label, "rate": 0.0, "inclusive": True, "determined": True},
				)

		# Symmetric: exclusive property with a 0% template marked inclusive=1 also uses property setting
		self.docs[("Property", self.prop)]["rates_include_tax"] = 0
		self._enable_bridged_tax({"label": "No VAT", "rate": 0.0, "inclusive": 1, "determined": 1})
		self.assertEqual(
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "gross", False, 0),
			Decimal("600543"),
		)
		self.assertEqual(
			self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", False, 0),
			Decimal("600543"),
		)
		opts_exc = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertEqual(
			opts_exc["tax_basis"],
			{"label": "No VAT", "rate": 0.0, "inclusive": False, "determined": True},
		)

	def test_r2_p3_empty_none_and_bool_tax_rates_are_rejected_as_malformed(self):
		self.docs[("Property", self.prop)]["rates_include_tax"] = 1
		for bad_rate in (None, "", "   ", False, True):
			with self.subTest(bad_rate=bad_rate):
				self._enable_bridged_tax({"label": "VAT", "rate": bad_rate, "inclusive": 1, "determined": 1})
				opts = self.fixed_rate.booking_options_for_rates(self.prop)
				tb = opts["tax_basis"]
				self.assertFalse(tb["determined"])
				self.assertEqual(tb["rate"], 0.0)
				self.assertEqual(tb["label"], "")
				self.assertTrue(tb["inclusive"])

				with self.assertRaises(ValidationError) as ctx:
					self.fixed_rate._entry(self.prop, self.rt, Decimal("600543"), "net", True, 2)
				self.assertIn("KMR-RATE-003", str(ctx.exception))

	def test_p0_04_non_bridged_property_keeps_pack_room_gst_rate_unchanged(self):
		self.erp_tax_active = False
		self.pack_tax = Decimal("12")

		entry = self.fixed_rate._entry(self.prop, self.rt, Decimal("100000"), "net", True, 2)
		self.assertEqual(entry, Decimal("112000.00"))

		# Non-bridged booking_options_for_rates returns tax_basis=None
		opts = self.fixed_rate.booking_options_for_rates(self.prop)
		self.assertIn("tax_basis", opts)
		self.assertIsNone(opts["tax_basis"])

	# ── P2-01: Empty approver list -> KMR-PIN-001 on server ──

	def test_p2_01_verify_supervisor_refuses_with_kmr_pin_001_when_no_approver_enrolled_standalone(self):
		self.doa_script = None
		self.records["Has Role"] = []
		self.records["Cashier PIN"] = []
		self.records["User"] = []

		with self.assertRaises(PermissionDenied) as ctx:
			self.authz.verify_supervisor(self.prop, None, None, requester="desk@tankhill.local")
		msg = str(ctx.exception)
		self.assertIn("KMR-PIN-001", msg)
		self.assertIn(
			"No manager at this property has an approval PIN yet. A manager enrols one under My Approval PIN.",
			msg,
		)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg), msg)

	def test_p2_01_verify_supervisor_refuses_with_kmr_pin_001_when_no_approver_enrolled_doa_bridge(self):
		self.doa_script = object()
		self.records["Has Role"] = []
		self.records["User"] = []

		with self.assertRaises(PermissionDenied) as ctx:
			self.authz.verify_supervisor(self.prop, "", None, requester="desk@tankhill.local")
		msg = str(ctx.exception)
		self.assertIn("KMR-PIN-001", msg)
		self.assertIn(
			"No manager at this property has an approval PIN yet. A manager enrols one under My Approval PIN.",
			msg,
		)

	def test_p2_01_fixed_rate_authorize_refuses_with_kmr_pin_001_when_supervisors_for_empty(self):
		self.records["Has Role"] = []
		self.records["Cashier PIN"] = []
		self.records["User"] = []
		self.add(
			"Reason Code",
			"RATE-PROMO",
			disabled=0,
			category="Rate Change",
			requires_supervisor=0,
		)
		self.frappe.db.get_value = lambda dt, flt, fn="name", as_dict=False, **kw: (
			Doc(name="RATE-PROMO", requires_supervisor=0)
			if dt == "Reason Code"
			else self.get_value(dt, flt, fn, as_dict=as_dict, **kw)
		)

		plan = {
			"raise_allowed": True,
			"nightly": [{"date": "2026-12-10", "published": 629768, "entry": 400000}],
		}
		gate = SimpleNamespace(required=True, waived=False, policy_state="pin_required")

		with self.assertRaises(PermissionDenied) as ctx:
			self.fixed_rate.authorize(self.prop, plan, gate, "RATE-PROMO", "Agreed", None, None)
		self.assertIn("KMR-PIN-001", str(ctx.exception))

	def test_p2_01_regression_supervisor_required_when_enrolled_approver_exists(self):
		self.doa_script = None
		self.records["Has Role"] = [Doc(parent="gm@tankhill.local", parenttype="User", role="Hotel Admin")]
		self.records["Cashier PIN"] = [Doc(name="gm@tankhill.local")]
		self.records["User"] = [
			Doc(name="gm@tankhill.local", full_name="General Manager", enabled=1, user_type="System User")
		]

		with self.assertRaisesRegex(PermissionDenied, "SUPERVISOR_REQUIRED"):
			self.authz.verify_supervisor(self.prop, None, None, requester="desk@tankhill.local")
