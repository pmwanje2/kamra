# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""PR-A3 (K-SET-DECOMP) siteless unit tests: SAP OBA1/KDF + OBA3/OBA4/OBXL
residual decomposition, separate gain/loss tolerances, lowest-of customer/role/property
limits, and ADR-0058 siteops.refusal/v2 fail-closed refusals.

Runs without a Frappe site (``python3 -m unittest``) and inside ``bench run-tests``.
"""

from __future__ import annotations

import csv
import json
import re
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness

ROOT = Path(__file__).resolve().parents[2]
TRANSLATIONS_DIR = ROOT / "kamra" / "translations"
LOCALES = ("ar", "de", "es", "fil", "fr", "id", "pt", "zh")
FORBIDDEN_VENDOR = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|HUF|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)

K_SET_DECOMP_TRANSLATION_KEYS = (
	"KMR-SET-004: Folio residual includes both an exchange difference (9400) and a payment difference (9410). "
	"Settle manually with Finance or clear the payment difference first.",
	"Invalid settlement tolerance limit for {0}. Enter positive finite amounts or percentages.",
)


class _ChildRow(Doc):
	def db_set(self, field, value):
		self[field] = value

	def as_dict(self):
		return dict(self)


class _StorableDoc(Doc):
	def __init__(self, store, *args, **kwargs):
		super().__init__(*args, **kwargs)
		object.__setattr__(self, "_store", store)

	def append(self, field, row):
		items = self.setdefault(field, [])
		entry = _ChildRow(dict(row))
		entry.setdefault("parent", self.get("name"))
		entry.setdefault("idx", len(items) + 1)
		items.append(entry)
		return entry

	def save(self, ignore_permissions: bool = False):
		store = object.__getattribute__(self, "_store")
		store._save_doc(self)
		return self

	def as_dict(self):
		return dict(self)


def _stub(name: str, **attrs) -> ModuleType:
	mod = ModuleType(name)
	vars(mod).update(attrs)
	return mod


class TestSettlementDifferenceDecompositionSiteless(RateMatrixHarness):
	modules = (
		"kamra.pricing",
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.ledger",
		"kamra.settings",
		"kamra.folio",
		"kamra.settlement_difference",
	)

	def extra_modules(self) -> dict:
		self.is_agent = False
		self.logged_actions: list[tuple] = []
		self.native_refund_ready = False
		self.refund_holds: dict = {}

		localization = _stub(
			"kamra.localization",
			default_currency=lambda pack: "UGX",
			setting_default=lambda prop, key: None,
			pack_for=lambda prop: SimpleNamespace(
				calculate_room_tax=lambda *a, **kw: 0,
				locale=lambda p: {"currency": "UGX", "currency_symbol": "UGX "},
			),
		)
		credit = _stub(
			"kamra.credit",
			_is_agent=lambda: self.is_agent,
			enforce_company_credit=lambda *a, **kw: {"ok": True},
		)
		refunds = _stub(
			"kamra.refunds",
			native_ready=lambda: self.native_refund_ready,
			active_holds=lambda folio, home, lock=False: dict(self.refund_holds),
		)
		savings = _stub(
			"kamra.savings",
			log_action=lambda *a, **kw: self.logged_actions.append((a, kw)),
		)
		api_stub = _stub(
			"kamra.api",
			_lock_folio_scope=lambda folios=None: None,
		)
		return {
			"kamra.localization": localization,
			"kamra.credit": credit,
			"kamra.refunds": refunds,
			"kamra.savings": savings,
			"kamra.api": api_stub,
		}

	def setUp(self):
		super().setUp()
		for attr, mod in (
			("pricing", self.pricing),
			("authz", self.authz),
			("approval_policy", self.approval_policy),
			("ledger", self.ledger),
			("settings", self.settings),
			("folio", self.folio),
			("settlement_difference", self.settlement_difference),
		):
			p = patch.object(kamra, attr, mod, create=True)
			p.start()
			self.addCleanup(p.stop)

		self._seq = 0
		self.settings_map: dict[tuple[str, str], object] = {}
		self.ledger_entries: list[dict] = []
		self.roles = ["Front Desk", "Hotel Admin"]
		self.frappe.local.response = self.frappe.response
		self.frappe.get_cached_value = self.get_value
		self.frappe.db.get_values = self._get_values
		self.frappe.db.set_value = self._set_value
		self.frappe.db.sql = lambda *a, **kw: []
		self.settings.get_setting = self._get_setting
		self.settlement_difference.get_setting = self._get_setting
		self.settlement_difference.record_charge_ledger = self._record_charge_ledger

		self.prop = "Tankhill Inn"
		self.bd = "2026-12-11"
		self.add(
			"Property",
			self.prop,
			property_name=self.prop,
			currency="UGX",
			business_date=self.bd,
			disabled=0,
			rates_include_tax=0,
			require_cashier_pin=0,
		)
		self.records["Property"] = [self.docs[("Property", self.prop)]]
		self.add(
			"Transaction Code",
			"9400",
			txn_type="Non-Revenue",
			charge_type="Exchange Difference",
			disabled=0,
			property=None,
			gl_code="GL-9400",
		)
		self.add(
			"Transaction Code",
			"9410",
			txn_type="Non-Revenue",
			charge_type="Payment Difference",
			disabled=0,
			property=None,
			gl_code="GL-9410",
		)

	def _next_id(self, prefix: str) -> str:
		self._seq += 1
		return f"{prefix}-{self._seq:04d}"

	def _get_setting(self, prop: str, key: str):
		if (prop, key) in self.settings_map:
			return self.settings_map[(prop, key)]
		spec_pair = self.settings.SETTINGS.get(key)
		return spec_pair[1].default if spec_pair else None

	def _set_setting(self, key: str, value):
		self.settings_map[(self.prop, key)] = value

	def _record_charge_ledger(self, folio_doc, row, business_date=None):
		self.ledger_entries.append({"folio": folio_doc.name, "row": dict(row), "business_date": business_date})

	def _save_doc(self, doc):
		if doc.get("doctype") == "Folio":
			for idx, row in enumerate(doc.get("charges") or (), start=1):
				if not row.get("name"):
					row["name"] = self._next_id("FC")
				if not row.get("creation"):
					row["creation"] = f"2026-12-11 10:00:{idx:02d}"
				row["parent"] = doc.name
			for idx, row in enumerate(doc.get("payments") or (), start=1):
				if not row.get("name"):
					row["name"] = self._next_id("FP")
				if not row.get("creation"):
					row["creation"] = f"2026-12-11 10:00:{idx:02d}"
				row["parent"] = doc.name
			doc["modified"] = f"2026-12-11 10:01:{self._seq:02d}"
			self.docs[("Folio", doc.name)] = doc
			self.records["Folio"] = [d for (dt, _), d in self.docs.items() if dt == "Folio"]
			self.records["Folio Charge"] = [
				c for d in self.records["Folio"] for c in (d.get("charges") or ())
			]

	def _set_value(self, doctype, name, field, value=None):
		doc = self.docs.get((doctype, name))
		if doc is None:
			return
		if isinstance(field, dict):
			doc.update(field)
		else:
			doc[field] = value

	def _get_values(self, doctype, filters=None, fieldname="name", order_by=None, as_dict=False, pluck=None, for_update=False):
		rows = []
		for row in self.records.get(doctype, []):
			ok = True
			for key, wanted in (filters or {}).items():
				val = row.get(key)
				if isinstance(wanted, (list, tuple)) and len(wanted) == 2:
					op, operand = wanted
					if op == "!=" and val == operand:
						ok = False
					elif op == "in" and val not in operand:
						ok = False
				elif val != wanted:
					ok = False
			if ok:
				rows.append(row)
		if pluck:
			return [r.get(pluck) for r in rows]
		if isinstance(fieldname, (list, tuple)):
			if as_dict:
				return [Doc({f: r.get(f) for f in fieldname}) for r in rows]
			return [tuple(r.get(f) for f in fieldname) for r in rows]
		return [r.get(fieldname) for r in rows]

	def _make_folio(
		self,
		name: str = "FOL-DECOMP-1",
		*,
		charges=(),
		payments=(),
		folio_type: str = "Guest",
		payee_type: str = "Guest",
		payee_company: str | None = None,
		payee_agent: str | None = None,
		guest: str | None = "GUEST-1",
	):
		doc = _StorableDoc(
			self,
			doctype="Folio",
			name=name,
			property=self.prop,
			reservation=None,
			folio_type=folio_type,
			payee_type=payee_type,
			payee_company=payee_company,
			payee_agent=payee_agent,
			guest=guest,
			status="Open",
			modified="2026-12-11 09:00:00",
			charges=[],
			payments=[],
			flags=Doc(),
		)
		for row in charges:
			doc.append("charges", row)
		for row in payments:
			doc.append("payments", row)
		self.folio._recalculate(doc)
		self._save_doc(doc)
		return doc

	# ------------------------------------------------------------------
	# 1. Pure decomposition math (§A2 worked example + boundary cases)
	# ------------------------------------------------------------------
	def test_pure_decompose_worked_example_a2(self):
		"""§A2 worked example: 1,000,000 UGX @ 3,700; guest tenders 270 USD @ GL 3,698 = 998,460."""
		out = self.settlement_difference.decompose_residual(
			Decimal("1000000"),
			[{
				"currency": "USD",
				"amount": Decimal("998460"),
				"fx_amount": Decimal("270"),
				"quoted_rate": Decimal("3700"),
				"exchange_rate": Decimal("3698"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("1000000") / Decimal("3700"),
			foreign_currency="USD",
			n_charge_lines=1,
		)
		self.assertEqual(out["residual"], Decimal("1540"))
		self.assertEqual(out["payment_difference_amount"], Decimal("1000"))
		self.assertEqual(out["fx_amount"], Decimal("540"))
		self.assertEqual(out["fx_amount"] + out["payment_difference_amount"], out["residual"])
		self.assertTrue(out["fx_material"])
		self.assertTrue(out["payment_material"])
		self.assertTrue(out["both_material"])
		self.assertEqual(out["direction"], "loss")

	def test_pure_decompose_single_component_and_offsetting_cases(self):
		sd = self.settlement_difference

		# (a) Pure commercial shortfall on USD tender with no rate divergence (q == r_gl): FX_H == 0
		short_only = sd.decompose_residual(
			Decimal("1000000"),
			[{
				"currency": "USD",
				"amount": Decimal("999000"),
				"fx_amount": Decimal("270"),
				"quoted_rate": Decimal("3700"),
				"exchange_rate": Decimal("3700"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("1000000") / Decimal("3700"),
			foreign_currency="USD",
		)
		self.assertEqual(short_only["fx_amount"], Decimal("0"))
		self.assertEqual(short_only["payment_difference_amount"], Decimal("1000"))
		self.assertFalse(short_only["fx_material"])
		self.assertTrue(short_only["payment_material"])
		self.assertFalse(short_only["both_material"])
		self.assertEqual(short_only["direction"], "loss")

		# (b) Pure commercial overpayment on USD tender with no rate divergence (q == r_gl): FX_H == 0, gain
		over_only = sd.decompose_residual(
			Decimal("1000000"),
			[{
				"currency": "USD",
				"amount": Decimal("1002700"),
				"fx_amount": Decimal("271"),
				"quoted_rate": Decimal("3700"),
				"exchange_rate": Decimal("3700"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("1000000") / Decimal("3700"),
			foreign_currency="USD",
		)
		self.assertEqual(over_only["fx_amount"], Decimal("0"))
		self.assertEqual(over_only["payment_difference_amount"], Decimal("-2700"))
		self.assertEqual(over_only["direction"], "gain")
		self.assertFalse(over_only["both_material"])

		# (c) Pure FX rate movement (guest paid exact foreign amount 270.00 USD == 270.00 USD): P_H == 0
		fx_only = sd.decompose_residual(
			Decimal("999000"),
			[{
				"currency": "USD",
				"amount": Decimal("998460"),
				"fx_amount": Decimal("270"),
				"quoted_rate": Decimal("3700"),
				"exchange_rate": Decimal("3698"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("999000") / Decimal("3700"),
			foreign_currency="USD",
		)
		self.assertEqual(fx_only["payment_difference_amount"], Decimal("0"))
		self.assertEqual(fx_only["fx_amount"], Decimal("540"))
		self.assertTrue(fx_only["fx_material"])
		self.assertFalse(fx_only["payment_material"])
		self.assertFalse(fx_only["both_material"])
		self.assertIsNone(fx_only["direction"])

		# (d) Pure translation rounding (Tankhill 2 nights: 1,557,624 vs 1,557,625 at 4198.45, 371 USD == 371 USD)
		rounding = sd.decompose_residual(
			Decimal("1557624"),
			[{
				"currency": "USD",
				"amount": Decimal("1557625"),
				"fx_amount": Decimal("371"),
				"quoted_rate": Decimal("4198.45"),
				"exchange_rate": Decimal("4198.45"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("1557624") / Decimal("4198.45"),
			foreign_currency="USD",
			n_charge_lines=4,
		)
		self.assertEqual(rounding["payment_difference_amount"], Decimal("0"))
		self.assertEqual(rounding["fx_amount"], Decimal("-1"))
		self.assertTrue(rounding["fx_material"])
		self.assertFalse(rounding["payment_material"])

		# (e) Legacy q == r_gl fractional-home commercial shortfall never leaks a phantom 1 UGX FX leg
		# 370 USD @ 4198.45 = 1,553,426.50 -> rounds to 1,553,427 UGX; bill 1,557,624 UGX -> H_res = 4,197
		no_phantom_fx = sd.decompose_residual(
			Decimal("1557624"),
			[{
				"currency": "USD",
				"amount": Decimal("1553427"),
				"fx_amount": Decimal("370"),
				"quoted_rate": Decimal("4198.45"),
				"exchange_rate": Decimal("4198.45"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("1557624") / Decimal("4198.45"),
			foreign_currency="USD",
			n_charge_lines=4,
		)
		self.assertEqual(no_phantom_fx["fx_amount"], Decimal("0"))
		self.assertEqual(no_phantom_fx["payment_difference_amount"], Decimal("4197"))
		self.assertFalse(no_phantom_fx["both_material"])

		# (f) Opposite-sign offsetting legs: P_H = -2,700 (commercial gain) + FX_H = +2,710 (FX loss) = +10 net
		offsetting = sd.decompose_residual(
			Decimal("1000000"),
			[{
				"currency": "USD",
				"amount": Decimal("999990"),
				"fx_amount": Decimal("271"),
				"quoted_rate": Decimal("3700"),
				"exchange_rate": Decimal("3690"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("1000000") / Decimal("3700"),
			foreign_currency="USD",
		)
		self.assertEqual(offsetting["residual"], Decimal("10"))
		self.assertEqual(offsetting["payment_difference_amount"], Decimal("-2700"))
		self.assertEqual(offsetting["fx_amount"], Decimal("2710"))
		self.assertTrue(offsetting["both_material"])

		# (g) Multi-tender (USD + UGX cash) telescopes cleanly
		multi = sd.decompose_residual(
			Decimal("1000000"),
			[
				{
					"currency": "USD",
					"amount": Decimal("499230"),
					"fx_amount": Decimal("135"),
					"quoted_rate": Decimal("3700"),
					"exchange_rate": Decimal("3698"),
				},
				{
					"currency": "UGX",
					"amount": Decimal("499000"),
					"fx_amount": Decimal("499000"),
					"quoted_rate": Decimal("1"),
					"exchange_rate": Decimal("1"),
				},
			],
			"UGX",
		)
		self.assertEqual(multi["residual"], Decimal("1770"))
		self.assertEqual(multi["payment_difference_amount"], Decimal("1500"))
		self.assertEqual(multi["fx_amount"], Decimal("270"))
		self.assertTrue(multi["both_material"])

		# (h) 3-decimal home currency (KWD) precision
		kwd = sd.decompose_residual(
			Decimal("100.000"),
			[{
				"currency": "USD",
				"amount": Decimal("99.500"),
				"fx_amount": Decimal("325.00"),
				"quoted_rate": Decimal("0.307"),
				"exchange_rate": Decimal("0.306153846"),
			}],
			"KWD",
			foreign_charges_exact=Decimal("100.000") / Decimal("0.307"),
			foreign_currency="USD",
		)
		# 325 * 0.307 = 99.775 KWD -> FX = 99.775 - 99.500 = 0.275 KWD; P_H = 100.000 - 99.775 = 0.225 KWD
		self.assertEqual(kwd["fx_amount"], Decimal("0.275"))
		self.assertEqual(kwd["payment_difference_amount"], Decimal("0.225"))
		self.assertTrue(kwd["both_material"])

	# ------------------------------------------------------------------
	# 2. Pure tolerance math: gain/loss split + OBA3 + OBA4 lowest-of
	# ------------------------------------------------------------------
	def test_pure_tolerance_gain_loss_split_and_oba3_oba4_lowest_of(self):
		sd = self.settlement_difference
		payments = Decimal("200000")

		# Separate gain vs loss property limits (explicit 0 must NOT fall back to symmetric)
		prop_split = {
			"amount": Decimal("5000"),
			"pct": Decimal("5"),
			"loss_amount": Decimal("1000"),
			"loss_pct": Decimal("1"),
			"gain_amount": Decimal("0"),
			"gain_pct": None,
		}
		loss_res = sd.evaluate_payment_tolerance(payments, "loss", property_policy=prop_split)
		gain_res = sd.evaluate_payment_tolerance(payments, "gain", property_policy=prop_split)
		self.assertEqual(loss_res["effective"], Decimal("1000"))
		self.assertEqual(gain_res["effective"], Decimal("0"))

		# OBA4 role hierarchy: Front Desk < Night Auditor < Finance
		role_cfg = (
			"Front Desk: loss=500/0.2%, gain=300/0.1%\n"
			"Night Auditor: loss=1500/1%, gain=1000/1%\n"
			"Finance: 5000, 5%"
		)
		prop_wide = {
			"amount": Decimal("3000"),
			"pct": Decimal("3"),
			"loss_amount": None,
			"loss_pct": None,
			"gain_amount": None,
			"gain_pct": None,
		}
		# Front Desk: 0.2% of 200,000 = 400 < 500 -> effective 400, role binds, higher_roles has Night Auditor & Finance
		fd_loss = sd.evaluate_payment_tolerance(
			payments, "loss", property_policy=prop_wide, role_limits=role_cfg, user_roles=("Front Desk",)
		)
		self.assertEqual(fd_loss["role"], Decimal("400"))
		self.assertEqual(fd_loss["effective"], Decimal("400"))
		self.assertEqual(fd_loss["binding_layer"], "role")
		self.assertIn("Night Auditor", fd_loss["higher_roles"])
		self.assertIn("Finance", fd_loss["higher_roles"])

		# Front Desk gain: 0.1% of 200,000 = 200 < 300 -> effective 200 (separate gain vs loss on role!)
		fd_gain = sd.evaluate_payment_tolerance(
			payments, "gain", property_policy=prop_wide, role_limits=role_cfg, user_roles=("Front Desk",)
		)
		self.assertEqual(fd_gain["effective"], Decimal("200"))

		# Multi-role user (Front Desk + Night Auditor) takes their highest role (1500)
		na_loss = sd.evaluate_payment_tolerance(
			payments, "loss", property_policy=prop_wide, role_limits=role_cfg, user_roles=("Front Desk", "Night Auditor")
		)
		self.assertEqual(na_loss["role"], Decimal("1500"))
		self.assertEqual(na_loss["effective"], Decimal("1500"))
		self.assertEqual(na_loss["binding_layer"], "role")
		self.assertEqual(na_loss["higher_roles"], ["Finance"])

		# Finance role ceiling (5000) capped by property limit (3000) -> property binds, no escalation
		fin_loss = sd.evaluate_payment_tolerance(
			payments, "loss", property_policy=prop_wide, role_limits=role_cfg, user_roles=("Finance",)
		)
		self.assertEqual(fin_loss["role"], Decimal("5000"))
		self.assertEqual(fin_loss["effective"], Decimal("3000"))
		self.assertEqual(fin_loss["binding_layer"], "property")
		self.assertEqual(fin_loss["higher_roles"], [])

		# Unlisted role when OBA4 is configured fails closed to 0
		unlisted = sd.evaluate_payment_tolerance(
			payments, "loss", property_policy=prop_wide, role_limits=role_cfg, user_roles=("Housekeeping",)
		)
		self.assertEqual(unlisted["role"], Decimal("0"))
		self.assertEqual(unlisted["effective"], Decimal("0"))

		# AI agent without Kamra Agent / AI Assistant line fails closed to 0 when OBA4 configured
		agent = sd.evaluate_payment_tolerance(
			payments, "loss", property_policy=prop_wide, role_limits=role_cfg, user_roles=("Front Desk",), is_agent=True
		)
		self.assertEqual(agent["role"], Decimal("0"))
		self.assertEqual(agent["effective"], Decimal("0"))

		# OBA3 customer/group limit lower than both OBA4 and property -> customer binds
		cust_cfg = json.dumps({
			"Company": {"loss_amount": 250, "loss_pct": 1, "gain_amount": 100, "gain_pct": 0.5},
			"VIP": {"amount": 2500, "pct": 2},
		})
		comp_loss = sd.evaluate_payment_tolerance(
			payments,
			"loss",
			property_policy=prop_wide,
			role_limits=role_cfg,
			user_roles=("Finance",),
			customer_limits=cust_cfg,
			customer_keys=("company:Acme", "Acme", "Company", "default"),
		)
		self.assertEqual(comp_loss["customer"], Decimal("250"))
		self.assertEqual(comp_loss["effective"], Decimal("250"))
		self.assertEqual(comp_loss["binding_layer"], "customer")
		self.assertEqual(comp_loss["higher_roles"], [])

		# Corrupt OBA4 / OBA3 config fails closed to 0
		for bad in ("Front Desk: NaN", "Front Desk: -50", "Front Desk: Infinity", "{not json"):
			with self.subTest(bad=bad):
				corrupt = sd.evaluate_payment_tolerance(
					payments, "loss", property_policy=prop_wide, role_limits=bad, user_roles=("Front Desk",)
				)
				self.assertEqual(corrupt["effective"], Decimal("0"))
				corrupt_c = sd.evaluate_payment_tolerance(
					payments, "loss", property_policy=prop_wide, customer_limits=bad, customer_keys=("Guest",)
				)
				self.assertEqual(corrupt_c["effective"], Decimal("0"))

	# ------------------------------------------------------------------
	# 3. Folio preview() & clear(): §A2 worked example refuses fail-closed
	# ------------------------------------------------------------------
	def test_preview_and_clear_worked_example_refuses_with_refusal_v2(self):
		self._set_setting("fx_difference_amount", 5000)
		self._set_setting("fx_difference_pct", 5)
		self._set_setting("settlement_difference_amount", 5000)
		self._set_setting("settlement_difference_pct", 5)

		bill = self._make_folio(
			"FOL-A2-EX",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Suite",
				"qty": 1,
				"rate": 1000000,
				"amount": 1000000,
				"gst_rate": 0,
				"contract_currency": "USD",
				"contract_fx_rate": 3700,
			}],
			payments=[{
				"posting_date": self.bd,
				"mode": "Foreign Cash",
				"payment_kind": "Payment",
				"currency": "USD",
				"fx_amount": 270,
				"exchange_rate": 3698,
				"amount": 998460,
			}],
		)

		view = self.settlement_difference.preview(bill)
		self.assertEqual(view["residual"], 1540.0)
		self.assertEqual(view["fx_amount"], 540.0)
		self.assertEqual(view["payment_difference_amount"], 1000.0)
		self.assertEqual(view["kind"], "none")
		self.assertIsNone(view["transaction_code"])
		self.assertFalse(view["clearable"])
		self.assertEqual(view["reason"], "both_components_material")
		self.assertIn("KMR-SET-004", view["reason_if_not_clearable"])
		by_code = {c["transaction_code"]: c for c in view["components"]}
		self.assertEqual(set(by_code), {"9400", "9410"})
		self.assertEqual(by_code["9400"]["amount"], 540.0)
		self.assertEqual(by_code["9410"]["amount"], 1000.0)
		self.assertEqual(by_code["9410"]["direction"], "loss")

		refusal = view["refusal"]
		self.assertIsInstance(refusal, dict)
		self.assertEqual(refusal["v"], 2)
		self.assertEqual(refusal["code"], "KMR-SET-004")
		self.assertEqual(refusal["stage"], "controller_validate")
		self.assertTrue(refusal["recoverable"])
		tools = [step["tool"] for step in refusal["next"]]
		self.assertIn("add_folio_payment", tools)
		self.assertIn("manual_settlement", tools)

		self.frappe.local.response.clear()
		with self.assertRaisesRegex(self.frappe.ValidationError, "KMR-SET-004"):
			self.settlement_difference.clear(bill.name, "a2-try-1", view["modified"])
		self.assertEqual(self.frappe.local.response["refusal"]["code"], "KMR-SET-004")
		self.assertEqual(self.frappe.local.response["refusal"]["v"], 2)
		self.assertEqual([c for c in bill.charges if c.get("transaction_code") in ("9400", "9410")], [])
		self.assertEqual(bill.balance, 1540.0)

	# ------------------------------------------------------------------
	# 4. Home-currency folio with explicit quoted_exchange_rate decomposes identically
	# ------------------------------------------------------------------
	def test_home_currency_folio_with_explicit_quoted_rate_decomposes(self):
		self._set_setting("fx_difference_amount", 5000)
		self._set_setting("fx_difference_pct", 5)
		self._set_setting("settlement_difference_amount", 5000)
		self._set_setting("settlement_difference_pct", 5)

		bill = self._make_folio(
			"FOL-HOME-QUOTED",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Local UGX Room",
				"qty": 1,
				"rate": 1000000,
				"amount": 1000000,
				"gst_rate": 0,
			}],
			payments=[{
				"posting_date": self.bd,
				"mode": "Foreign Cash",
				"payment_kind": "Payment",
				"currency": "USD",
				"fx_amount": 270,
				"quoted_exchange_rate": 3700,
				"exchange_rate": 3698,
				"amount": 998460,
			}],
		)
		view = self.settlement_difference.preview(bill)
		self.assertEqual(view["fx_amount"], 540.0)
		self.assertEqual(view["payment_difference_amount"], 1000.0)
		self.assertFalse(view["clearable"])
		self.assertEqual(view["refusal"]["code"], "KMR-SET-004")

	# ------------------------------------------------------------------
	# 5. Foreign tender with ONLY commercial shortfall routes to 9410, NEVER 9400
	# ------------------------------------------------------------------
	def test_foreign_tender_commercial_shortfall_only_routes_to_9410(self):
		# Generous FX policy, zero payment-difference policy -> must NOT use 9400!
		self._set_setting("fx_difference_amount", 50000)
		self._set_setting("fx_difference_pct", 10)
		self._set_setting("settlement_difference_amount", 0)
		self._set_setting("settlement_difference_pct", 0)

		bill = self._make_folio(
			"FOL-COMM-USD",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Suite",
				"qty": 1,
				"rate": 1000000,
				"amount": 1000000,
				"gst_rate": 0,
				"contract_currency": "USD",
				"contract_fx_rate": 3700,
			}],
			payments=[{
				"posting_date": self.bd,
				"mode": "Foreign Cash",
				"payment_kind": "Payment",
				"currency": "USD",
				"fx_amount": 270,
				"exchange_rate": 3700,
				"amount": 999000,
			}],
		)
		blocked = self.settlement_difference.preview(bill)
		self.assertEqual(blocked["kind"], "payment")
		self.assertEqual(blocked["transaction_code"], "9410")
		self.assertEqual(blocked["fx_amount"], 0.0)
		self.assertEqual(blocked["payment_difference_amount"], 1000.0)
		self.assertFalse(blocked["clearable"])
		self.assertEqual(blocked["refusal"]["v"], 2)
		self.assertEqual(blocked["refusal"]["code"], "KMR-SET-001")
		self.assertIn("add_folio_payment", [s["tool"] for s in blocked["refusal"]["next"]])
		self.assertIn("transfer_to_city_ledger", [s["tool"] for s in blocked["refusal"]["next"]])

		# Enable loss tolerance -> posts 9410 (never 9400!)
		self._set_setting("settlement_difference_loss_amount", 1000)
		self._set_setting("settlement_difference_loss_pct", 1)
		ready = self.settlement_difference.preview(bill)
		self.assertTrue(ready["clearable"])
		self.assertEqual(ready["transaction_code"], "9410")
		self.assertIsNone(ready["refusal"])
		cleared = self.settlement_difference.clear(bill.name, "comm-usd-1", ready["modified"])
		self.assertEqual(cleared["transaction_code"], "9410")
		self.assertEqual(cleared["kind"], "payment")
		self.assertEqual(cleared["balance"], 0.0)

	# ------------------------------------------------------------------
	# 6. OBA4 role refusal offers escalation & settings validation rejects bad configs
	# ------------------------------------------------------------------
	def test_oba4_role_refusal_and_settings_validation(self):
		self._set_setting("settlement_difference_amount", 5000)
		self._set_setting("settlement_difference_pct", 5)
		self._set_setting(
			"settlement_difference_limits_by_role",
			"Front Desk: 500, 1%\nNight Auditor: 1500, 2%\nFinance: 5000, 5%",
		)
		bill = self._make_folio(
			"FOL-OBA4",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Standard",
				"qty": 1,
				"rate": 200000,
				"amount": 200000,
				"gst_rate": 0,
			}],
			payments=[{
				"posting_date": self.bd,
				"mode": "Cash",
				"payment_kind": "Payment",
				"currency": "UGX",
				"fx_amount": 199000,
				"exchange_rate": 1,
				"amount": 199000,
			}],
		)
		self.roles = ["Front Desk"]
		view = self.settlement_difference.preview(bill)
		self.assertFalse(view["clearable"])
		self.assertEqual(view["tolerance"], 500.0)
		self.assertEqual(view["tolerance_breakdown"]["binding_layer"], "role")
		tools = [s["tool"] for s in view["refusal"]["next"]]
		self.assertIn("add_folio_payment", tools)
		self.assertIn("transfer_to_city_ledger", tools)
		self.assertIn("escalate_settlement_difference", tools)

		# Settings registry carries all 6 new keys and validates them
		for key in (
			"settlement_difference_gain_amount",
			"settlement_difference_gain_pct",
			"settlement_difference_loss_amount",
			"settlement_difference_loss_pct",
			"settlement_difference_limits_by_role",
			"settlement_difference_customer_limits",
		):
			self.assertIn(key, self.settings.SETTINGS)
		for bad in ("Front Desk: NaN", "Front Desk: -10", "broken_line"):
			with self.assertRaises(self.frappe.ValidationError):
				self.settings._validate(
					self.settings.SETTINGS["settlement_difference_limits_by_role"][1], bad
				)

	# ------------------------------------------------------------------
	# 7. All 8 backend translation CSVs cover K-SET-DECOMP strings cleanly
	# ------------------------------------------------------------------
	def test_translations_cover_all_8_locales_and_stay_white_label_clean(self):
		for lang in LOCALES:
			path = TRANSLATIONS_DIR / f"{lang}.csv"
			self.assertTrue(path.is_file(), f"Missing {path}")
			with path.open(encoding="utf-8", newline="") as handle:
				rows = [row for row in csv.reader(handle) if row]
			messages = {row[0]: row[1] for row in rows if len(row) >= 2}
			for key in K_SET_DECOMP_TRANSLATION_KEYS:
				with self.subTest(locale=lang, key=key):
					translated = messages.get(key, "")
					self.assertTrue(translated.strip(), f"Missing {lang} translation for {key!r}")
					self.assertEqual(
						re.findall(r"\{[^{}]*\}", translated),
						re.findall(r"\{[^{}]*\}", key),
					)
					self.assertIsNone(
						FORBIDDEN_VENDOR.search(translated),
						f"Vendor leak in {lang}.csv for {key!r}: {translated!r}",
					)

	# ------------------------------------------------------------------
	# 8. Round 1 review findings (P1-2, P2-1, P2-2, P3-1, P3-2)
	# ------------------------------------------------------------------
	def test_r1_p1_2_invalid_quoted_rate_rejected_and_preview_fails_closed(self):
		sd = self.settlement_difference
		bad_rates = (
			None,
			"",
			0,
			0.0,
			Decimal("0"),
			-1,
			Decimal("-3700"),
			"NaN",
			Decimal("NaN"),
			float("nan"),
			"inf",
			"-inf",
			float("inf"),
			False,
			True,
			"invalid",
		)
		for bad_rate in bad_rates:
			with self.subTest(case="commercial_mismatch", bad_rate=bad_rate):
				with self.assertRaises(ValueError):
					sd.decompose_residual(
						Decimal("1000000"),
						[{
							"currency": "USD",
							"amount": Decimal("998460"),
							"fx_amount": Decimal("270"),
							"quoted_rate": bad_rate,
							"exchange_rate": Decimal("3698"),
						}],
						"UGX",
						foreign_charges_exact=Decimal("1000000") / Decimal("3700"),
						foreign_currency="USD",
					)
			with self.subTest(case="exact_fx_match", bad_rate=bad_rate):
				with self.assertRaises(ValueError):
					sd.decompose_residual(
						Decimal("999000"),
						[{
							"currency": "USD",
							"amount": Decimal("998460"),
							"fx_amount": Decimal("270"),
							"quoted_rate": bad_rate,
							"exchange_rate": Decimal("3698"),
						}],
						"UGX",
						foreign_charges_exact=Decimal("999000") / Decimal("3700"),
						foreign_currency="USD",
					)

		# Omitted quoted_rate on foreign tender also raises ValueError
		with self.subTest(case="omitted_quoted_rate"):
			with self.assertRaises(ValueError):
				sd.decompose_residual(
					Decimal("1000000"),
					[{"currency": "USD", "amount": Decimal("998460"), "fx_amount": Decimal("270")}],
					"UGX",
				)

		self._set_setting("fx_difference_amount", 5000)
		self._set_setting("fx_difference_pct", 5)
		self._set_setting("settlement_difference_amount", 5000)
		self._set_setting("settlement_difference_pct", 5)

		# None / "" quoted_exchange_rate treated as unset -> falls back to contract_fx_rate
		for idx, unset_q in enumerate((None, ""), start=1):
			with self.subTest(unset_quoted_exchange_rate=unset_q):
				bill_ok = self._make_folio(
					f"FOL-P12-UNSET-{idx}",
					charges=[{
						"posting_date": self.bd,
						"stay_date": self.bd,
						"charge_type": "Room",
						"description": "Suite",
						"qty": 1,
						"rate": 1000000,
						"amount": 1000000,
						"gst_rate": 0,
						"contract_currency": "USD",
						"contract_fx_rate": 3700,
					}],
					payments=[{
						"posting_date": self.bd,
						"mode": "Foreign Cash",
						"payment_kind": "Payment",
						"currency": "USD",
						"fx_amount": 270,
						"quoted_exchange_rate": unset_q,
						"exchange_rate": 3698,
						"amount": 998460,
					}],
				)
				view_ok = sd.preview(bill_ok)
				self.assertEqual(view_ok["fx_amount"], 540.0)
				self.assertEqual(view_ok["payment_difference_amount"], 1000.0)
				self.assertFalse(view_ok["clearable"])
				self.assertEqual(view_ok["refusal"]["code"], "KMR-SET-004")

		# Explicit invalid <= 0 / non-finite quoted_exchange_rate must fail closed (NEVER fabricate -998460 / +1000000)
		for idx, bad_q in enumerate((0, 0.0, -1, "NaN", "inf", "-inf", False), start=1):
			with self.subTest(invalid_quoted_exchange_rate=bad_q):
				bill_bad = self._make_folio(
					f"FOL-P12-BAD-{idx}",
					charges=[{
						"posting_date": self.bd,
						"stay_date": self.bd,
						"charge_type": "Room",
						"description": "Suite",
						"qty": 1,
						"rate": 1000000,
						"amount": 1000000,
						"gst_rate": 0,
						"contract_currency": "USD",
						"contract_fx_rate": 3700,
					}],
					payments=[{
						"posting_date": self.bd,
						"mode": "Foreign Cash",
						"payment_kind": "Payment",
						"currency": "USD",
						"fx_amount": 270,
						"quoted_exchange_rate": bad_q,
						"exchange_rate": 3698,
						"amount": 998460,
					}],
				)
				view_bad = sd.preview(bill_bad)
				self.assertFalse(view_bad["clearable"])
				self.assertEqual(view_bad["fx_amount"], 0.0)
				self.assertEqual(view_bad["payment_difference_amount"], 0.0)
				self.assertEqual(view_bad["components"], [])
				self.assertIsNone(view_bad["foreign_currency"])
				self.assertEqual(view_bad["refusal"]["code"], "KMR-SET-001")
				with self.assertRaisesRegex(self.frappe.ValidationError, "KMR-SET-001"):
					sd.clear(bill_bad.name, f"p12-bad-{idx}", view_bad["modified"])

	def test_r1_p2_1_settings_validate_persists_dict_as_valid_json(self):
		sd = self.settlement_difference
		role_spec = self.settings.SETTINGS["settlement_difference_limits_by_role"][1]
		cust_spec = self.settings.SETTINGS["settlement_difference_customer_limits"][1]

		role_dict = {
			"Front Desk": {"amount": 500, "pct": 1},
			"Finance": {"loss_amount": 5000, "loss_pct": 5},
		}
		persisted_role = self.settings._validate(role_spec, role_dict)
		self.assertIsInstance(persisted_role, str)
		self.assertEqual(json.loads(persisted_role), role_dict)
		parsed_role = sd.parse_tolerance_tiers(persisted_role, strict=False)
		self.assertIsNotNone(parsed_role)
		self.assertEqual(parsed_role["front desk"]["amount"], Decimal("500"))
		self.assertEqual(parsed_role["front desk"]["pct"], Decimal("1"))
		self.assertEqual(parsed_role["finance"]["loss_amount"], Decimal("5000"))

		cust_dict = {
			"company:OBA3 Test Corp": {"loss_amount": 400, "loss_pct": 1},
			"VIP": {"amount": 2500, "pct": 2},
		}
		persisted_cust = self.settings._validate(cust_spec, cust_dict)
		self.assertIsInstance(persisted_cust, str)
		self.assertEqual(json.loads(persisted_cust), cust_dict)
		parsed_cust = sd.parse_tolerance_tiers(persisted_cust, strict=False)
		self.assertIsNotNone(parsed_cust)
		self.assertEqual(parsed_cust["company:oba3 test corp"]["loss_amount"], Decimal("400"))

		# Round-tripped JSON enforces configured limits instead of failing closed to 0
		prop_wide = {"amount": Decimal("5000"), "pct": Decimal("5")}
		eval_role = sd.evaluate_payment_tolerance(
			Decimal("200000"),
			"loss",
			property_policy=prop_wide,
			role_limits=persisted_role,
			user_roles=("Front Desk",),
		)
		self.assertEqual(eval_role["effective"], Decimal("500"))
		eval_cust = sd.evaluate_payment_tolerance(
			Decimal("200000"),
			"loss",
			property_policy=prop_wide,
			customer_limits=persisted_cust,
			customer_keys=("company:OBA3 Test Corp", "OBA3 Test Corp", "Company"),
		)
		self.assertEqual(eval_cust["effective"], Decimal("400"))

		# Empty dict persists as valid JSON and round-trips to {}
		empty_persisted = self.settings._validate(role_spec, {})
		self.assertEqual(json.loads(empty_persisted), {})
		self.assertEqual(sd.parse_tolerance_tiers(empty_persisted, strict=False), {})

	def test_r1_p2_2_parse_tolerance_tiers_accepts_prefixed_customer_keys(self):
		sd = self.settlement_difference
		cfg = (
			"company:OBA3 Test Corp: 400, 1%\n"
			"agent:OTA-1: 200, 0.5%\n"
			"guest_category:VIP: 300, 1%"
		)
		parsed = sd.parse_tolerance_tiers(cfg, strict=True)
		self.assertEqual(set(parsed), {"company:oba3 test corp", "agent:ota-1", "guest_category:vip"})
		self.assertEqual(parsed["company:oba3 test corp"]["label"], "company:OBA3 Test Corp")
		self.assertEqual(parsed["company:oba3 test corp"]["amount"], Decimal("400"))
		self.assertEqual(parsed["company:oba3 test corp"]["pct"], Decimal("1"))
		self.assertEqual(parsed["agent:ota-1"]["amount"], Decimal("200"))
		self.assertEqual(parsed["agent:ota-1"]["pct"], Decimal("0.5"))
		self.assertEqual(parsed["guest_category:vip"]["amount"], Decimal("300"))
		self.assertEqual(parsed["guest_category:vip"]["pct"], Decimal("1"))

		# Enforced end-to-end via preview() using _customer_keys()
		self._set_setting("settlement_difference_amount", 5000)
		self._set_setting("settlement_difference_pct", 5)
		self._set_setting("settlement_difference_customer_limits", cfg)
		bill = self._make_folio(
			"FOL-P22-CORP",
			folio_type="Company",
			payee_type="Company",
			payee_company="OBA3 Test Corp",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Corporate Room",
				"qty": 1,
				"rate": 200000,
				"amount": 200000,
				"gst_rate": 0,
			}],
			payments=[{
				"posting_date": self.bd,
				"mode": "Cash",
				"payment_kind": "Payment",
				"currency": "UGX",
				"fx_amount": 199400,
				"exchange_rate": 1,
				"amount": 199400,
			}],
		)
		view = sd.preview(bill)
		self.assertFalse(view["clearable"])
		self.assertEqual(view["tolerance"], 400.0)
		self.assertEqual(view["tolerance_breakdown"]["binding_layer"], "customer")

	def test_r1_p3_1_negative_net_credit_refund_folio_translation_rounding_is_fx(self):
		sd = self.settlement_difference
		# Pure decompose_residual on negative-net credit/refund folio (-1,557,624 vs -1,557,625 at 4198.45, -371 USD == -371 USD)
		out = sd.decompose_residual(
			Decimal("-1557624"),
			[{
				"currency": "USD",
				"amount": Decimal("-1557625"),
				"fx_amount": Decimal("371"),
				"quoted_rate": Decimal("4198.45"),
				"exchange_rate": Decimal("4198.45"),
			}],
			"UGX",
			foreign_charges_exact=Decimal("-1557624") / Decimal("4198.45"),
			foreign_currency="USD",
			n_charge_lines=4,
		)
		self.assertEqual(out["residual"], Decimal("1"))
		self.assertEqual(out["fx_amount"], Decimal("1"))
		self.assertEqual(out["payment_difference_amount"], Decimal("0"))
		self.assertTrue(out["fx_material"])
		self.assertFalse(out["payment_material"])
		self.assertFalse(out["both_material"])

		# End-to-end preview() and clear() on negative-net credit/refund folio with zero tolerance -> 9400 translation_rounding
		self._set_setting("fx_difference_amount", 0)
		self._set_setting("fx_difference_pct", 0)
		self._set_setting("settlement_difference_amount", 0)
		self._set_setting("settlement_difference_pct", 0)
		bill = self._make_folio(
			"FOL-P31-CREDIT",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Credit Note",
				"qty": 1,
				"rate": -1557624,
				"amount": -1557624,
				"gst_rate": 0,
				"contract_currency": "USD",
				"contract_fx_rate": 4198.45,
			}],
			payments=[{
				"posting_date": self.bd,
				"mode": "Foreign Cash",
				"payment_kind": "Refund",
				"currency": "USD",
				"fx_amount": 371,
				"exchange_rate": 4198.45,
				"amount": -1557625,
			}],
		)
		view = sd.preview(bill)
		self.assertTrue(view["clearable"])
		self.assertEqual(view["kind"], "fx")
		self.assertEqual(view["transaction_code"], "9400")
		self.assertEqual(view["fx_amount"], 1.0)
		self.assertEqual(view["payment_difference_amount"], 0.0)
		self.assertEqual(view["reason"], "translation_rounding")
		cleared = sd.clear(bill.name, "p31-neg-credit", view["modified"])
		self.assertEqual(cleared["transaction_code"], "9400")
		self.assertEqual(cleared["balance"], 0.0)

	def test_r1_p3_2_bool_rejected_and_signed_weighted_avg_q_on_partial_refunds(self):
		sd = self.settlement_difference
		# (a) Booleans rejected strictly and fail closed non-strictly
		for bad_bool in (False, True):
			with self.subTest(bad_bool=bad_bool):
				with self.assertRaises(ValueError):
					sd.parse_tolerance_tiers(bad_bool, strict=True)
				self.assertIsNone(sd.parse_tolerance_tiers(bad_bool, strict=False))
				prop_wide = {"amount": Decimal("5000"), "pct": Decimal("5")}
				ev_role = sd.evaluate_payment_tolerance(
					Decimal("200000"),
					"loss",
					property_policy=prop_wide,
					role_limits=bad_bool,
					user_roles=("Front Desk",),
				)
				self.assertEqual(ev_role["effective"], Decimal("0"))
				ev_cust = sd.evaluate_payment_tolerance(
					Decimal("200000"),
					"loss",
					property_policy=prop_wide,
					customer_limits=bad_bool,
					customer_keys=("Guest",),
				)
				self.assertEqual(ev_cust["effective"], Decimal("0"))
				for setting_key in ("settlement_difference_limits_by_role", "settlement_difference_customer_limits"):
					with self.assertRaises(self.frappe.ValidationError):
						self.settings._validate(self.settings.SETTINGS[setting_key][1], bad_bool)

		# (b) Multi-payment partial refund on home-currency folio uses signed fx_amount for avg_q
		# +300 USD @ q=3700 (GL 3698 -> 1,109,400) + refund -100 USD @ q=3800 (GL 3800 -> -380,000)
		# Net signed fx = +200 USD; weighted quoted home = 300*3700 - 100*3800 = 730,000 -> avg_q = 3650.0
		self._set_setting("fx_difference_amount", 1000)
		self._set_setting("fx_difference_pct", 1)
		self._set_setting("settlement_difference_amount", 0)
		self._set_setting("settlement_difference_pct", 0)
		bill_partial = self._make_folio(
			"FOL-P32-PARTIAL-REFUND",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Local UGX Room",
				"qty": 1,
				"rate": 730000,
				"amount": 730000,
				"gst_rate": 0,
			}],
			payments=[
				{
					"posting_date": self.bd,
					"mode": "Foreign Cash",
					"payment_kind": "Payment",
					"currency": "USD",
					"fx_amount": 300,
					"quoted_exchange_rate": 3700,
					"exchange_rate": 3698,
					"amount": 1109400,
				},
				{
					"posting_date": self.bd,
					"mode": "Foreign Cash",
					"payment_kind": "Refund",
					"currency": "USD",
					"fx_amount": 100,
					"quoted_exchange_rate": 3800,
					"exchange_rate": 3800,
					"amount": -380000,
				},
			],
		)
		view_partial = sd.preview(bill_partial)
		self.assertEqual(view_partial["posting_rate"], 3650.0)
		self.assertEqual(view_partial["foreign_charges"], 200.0)
		self.assertEqual(view_partial["foreign_payments"], 200.0)
		self.assertEqual(view_partial["fx_amount"], 600.0)
		self.assertEqual(view_partial["payment_difference_amount"], 0.0)
		self.assertEqual(view_partial["kind"], "fx")
		self.assertEqual(view_partial["transaction_code"], "9400")
		self.assertTrue(view_partial["clearable"])

		# (c) Net-zero signed fx_amount (+100 USD @ 3700 and -100 USD @ 3800) fails closed
		bill_net_zero = self._make_folio(
			"FOL-P32-NET-ZERO",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Local UGX Room",
				"qty": 1,
				"rate": 10000,
				"amount": 10000,
				"gst_rate": 0,
			}],
			payments=[
				{
					"posting_date": self.bd,
					"mode": "Foreign Cash",
					"payment_kind": "Payment",
					"currency": "USD",
					"fx_amount": 100,
					"quoted_exchange_rate": 3700,
					"exchange_rate": 3700,
					"amount": 370000,
				},
				{
					"posting_date": self.bd,
					"mode": "Foreign Cash",
					"payment_kind": "Refund",
					"currency": "USD",
					"fx_amount": 100,
					"quoted_exchange_rate": 3800,
					"exchange_rate": 3800,
					"amount": -380000,
				},
			],
		)
		view_zero = sd.preview(bill_net_zero)
		self.assertFalse(view_zero["clearable"])
		self.assertIsNone(view_zero["foreign_currency"])
		self.assertEqual(view_zero["fx_amount"], 0.0)
		self.assertEqual(view_zero["payment_difference_amount"], 0.0)
		self.assertEqual(view_zero["refusal"]["code"], "KMR-SET-001")

		# (d) Divergent refund rate giving non-positive weighted avg_q (+100 @ 3700, -90 @ 5000 -> -8000) fails closed
		bill_divergent = self._make_folio(
			"FOL-P32-DIVERGENT",
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"charge_type": "Room",
				"description": "Local UGX Room",
				"qty": 1,
				"rate": 10000,
				"amount": 10000,
				"gst_rate": 0,
			}],
			payments=[
				{
					"posting_date": self.bd,
					"mode": "Foreign Cash",
					"payment_kind": "Payment",
					"currency": "USD",
					"fx_amount": 100,
					"quoted_exchange_rate": 3700,
					"exchange_rate": 3700,
					"amount": 370000,
				},
				{
					"posting_date": self.bd,
					"mode": "Foreign Cash",
					"payment_kind": "Refund",
					"currency": "USD",
					"fx_amount": 90,
					"quoted_exchange_rate": 5000,
					"exchange_rate": 5000,
					"amount": -450000,
				},
			],
		)
		view_div = sd.preview(bill_divergent)
		self.assertFalse(view_div["clearable"])
		self.assertIsNone(view_div["foreign_currency"])
		self.assertEqual(view_div["fx_amount"], 0.0)
		self.assertEqual(view_div["payment_difference_amount"], 0.0)
		self.assertEqual(view_div["refusal"]["code"], "KMR-SET-001")


if __name__ == "__main__":
	import unittest
	unittest.main()
