"""Siteless unit tests for K-S1 stay-window core logic, contracts, and translations.

Runs directly via ``python3 -m unittest kamra.tests.test_stay_window_logic``
without requiring a Frappe bench, while ``kamra.tests.test_stay_window`` runs
the full 28-case MariaDB + Frappe integration suite (K1-01..K1-28) in CI.
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import importlib
import json
import re
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


class _AttrDict(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value


class _ValidationError(Exception):
	pass


class _PermissionError(Exception):
	pass


def _parse_date(val) -> dt.date:
	if isinstance(val, dt.datetime):
		return val.date()
	if isinstance(val, dt.date):
		return val
	return dt.date.fromisoformat(str(val)[:10])


def _add_days(val, days: int) -> dt.date:
	return _parse_date(val) + dt.timedelta(days=int(days))


def _make_frappe_stub(*, sql_rows=None, has_source_ref=False, has_sales_invoice=False,
                      can_read_folio=True, require_pin=0, allowances=None):
	frappe = ModuleType("frappe")
	frappe.ValidationError = _ValidationError
	frappe.PermissionError = _PermissionError
	frappe._ = lambda text: text
	frappe._dict = _AttrDict
	frappe.session = SimpleNamespace(user="desk@harbourview.test")
	frappe.flags = _AttrDict()
	frappe.local = SimpleNamespace(response={})

	def _throw(msg, exc=None, title=None):
		cls = exc or _ValidationError
		raise cls(msg)

	frappe.throw = _throw
	frappe.has_permission = lambda doctype, ptype="read", doc=None: can_read_folio if doctype == "Folio" else True
	frappe.get_roles = lambda user=None: ["Front Desk"]

	def _get_meta(doctype):
		fields = set()
		if doctype == "Folio Charge" and has_source_ref:
			fields.add("source_ref")
		if doctype == "Folio" and has_sales_invoice:
			fields.add("sales_invoice")
		return SimpleNamespace(has_field=lambda f: f in fields)

	frappe.get_meta = _get_meta

	def _get_value(doctype, name, fieldname=None, as_dict=False, for_update=False):
		if doctype == "Property" and fieldname == "require_cashier_pin":
			return require_pin
		if doctype == "Reservation Package Allowance" and isinstance(name, dict):
			key = name.get("idempotency_key")
			if allowances and key in allowances:
				return _AttrDict(allowances[key])
		if doctype == "Transaction Code" and fieldname == "default_tax_rate":
			return 0
		return None

	queries = []

	def _sql(query, params=None, as_dict=False):
		queries.append(query)
		if "AS folio" in query and "tabFolio Charge" in query and "SELECT DISTINCT" in query:
			return [{"folio": f} for f in sorted({r["folio"] for r in (sql_rows or [])})]
		return list(sql_rows or [])

	frappe.db = SimpleNamespace(
		sql=_sql,
		queries=queries,
		get_value=_get_value,
	)

	utils = ModuleType("frappe.utils")
	utils.add_days = _add_days
	utils.cint = lambda v: int(v or 0)
	utils.flt = lambda v: float(v or 0)
	utils.getdate = _parse_date
	utils.nowdate = lambda: "2031-03-12"
	utils.date_diff = lambda a, b: (_parse_date(a) - _parse_date(b)).days
	frappe.utils = utils
	return frappe, utils


def _load_stay_window(*, sql_rows=None, business_date="2031-03-12", places=0,
                      has_source_ref=False, has_sales_invoice=False,
                      can_read_folio=True, require_pin=0, agent_origin=False, allowances=None):
	frappe, utils = _make_frappe_stub(
		sql_rows=sql_rows,
		has_source_ref=has_source_ref,
		has_sales_invoice=has_sales_invoice,
		can_read_folio=can_read_folio,
		require_pin=require_pin,
		allowances=allowances,
	)
	bd_mod = ModuleType("kamra.business_date")
	bd_mod.get_business_date = lambda prop: business_date

	ledger_mod = ModuleType("kamra.ledger")
	ledger_mod._currency_places = lambda prop: places
	ledger_mod._round_currency = lambda val, p: round(float(val), p) if p else round(float(val))
	ledger_mod._format_currency_amount = lambda prop, amt: f"UGX {float(amt):,.0f}" if places == 0 else f"{float(amt):,.{places}f}"

	folio_mod = ModuleType("kamra.folio")
	folio_mod.NOT_VOIDED = "(IFNULL(fc.reversal_of, '') = '' AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` v WHERE v.parent = fc.parent AND v.reversal_of = fc.name))"
	folio_mod.sales_invoice_field = lambda: (["sales_invoice"] if has_sales_invoice else [])
	folio_mod._is_closed_or_invoiced = lambda f: bool(f.get("status") == "Closed" or f.get("invoice_number") or f.get("sales_invoice"))
	folio_mod._line_tax = lambda c, amt: Decimal(str(c.get("gst_amount") or 0)) if c.get("tax_as_posted") else amt * Decimal(str(c.get("gst_rate") or 0)) / Decimal(100)
	folio_mod.void_charges = lambda folio, rows, reason, **kw: {"reversals": []}

	ap_mod = ModuleType("kamra.approval_policy")
	ap_mod.is_agent_origin = lambda: agent_origin

	api_mod = ModuleType("kamra.api")
	api_mod._lock_folio_scope = lambda *args, **kwargs: None

	modules = {
		"frappe": frappe,
		"frappe.utils": utils,
		"kamra.business_date": bd_mod,
		"kamra.ledger": ledger_mod,
		"kamra.folio": folio_mod,
		"kamra.approval_policy": ap_mod,
		"kamra.api": api_mod,
	}
	sys.modules.pop("kamra.stay_window", None)
	return frappe, modules


def _row(**overrides):
	base = {
		"name": "FC-001",
		"folio": "FOLIO-0001",
		"posting_date": "2031-03-10",
		"stay_date": "2031-03-12",
		"charge_type": "Room",
		"transaction_code": "1000",
		"description": "Room Night",
		"amount": 400000,
		"gst_rate": 0,
		"gst_amount": 0,
		"tax_as_posted": 0,
		"total": 400000,
		"auto_posted": 1,
		"idempotency_key": None,
		"fixed_charge_key": None,
		"native_pos_order": None,
		"source_ref": None,
		"share_room": None,
		"share_group": None,
		"share_snapshot": None,
		"line_reservation": "RES-001",
		"idx": 1,
		"folio_status": "Open",
		"folio_type": "Guest",
		"window_no": 1,
		"payee_type": "Guest",
		"payee_company": None,
		"payee_agent": None,
		"guest": "GUEST-001",
		"guest_name": "Amara Osei",
		"invoice_number": None,
		"sales_invoice": None,
		"folio_balance": 2400000,
		"folio_grand_total": 2400000,
		"folio_property": "Harbour View Lodge",
		"folio_reservation": "RES-001",
	}
	base.update(overrides)
	return _AttrDict(base)


class StayWindowSitelessTest(unittest.TestCase):
	def setUp(self):
		self._saved_stay_window = sys.modules.get("kamra.stay_window")

	def tearDown(self):
		if self._saved_stay_window is None:
			sys.modules.pop("kamra.stay_window", None)
		else:
			sys.modules["kamra.stay_window"] = self._saved_stay_window

	def test_window_handles_regular_and_day_use_stays(self):
		_, modules = _load_stay_window()
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			self.assertEqual(sw.NIGHT_CHARGE_TYPES, ("Room", "Room Levy", "Extra Guests", "Meal Plan", "Rate Adjustment"))
			self.assertEqual(sw.window("2031-03-07", "2031-03-12"), (dt.date(2031, 3, 7), dt.date(2031, 3, 12)))
			# Day-use stay check_in == check_out has window [d, d + 1)
			self.assertEqual(sw.window("2031-03-12", "2031-03-12"), (dt.date(2031, 3, 12), dt.date(2031, 3, 13)))

	def test_plan_allow_list_and_exclusions_with_deterministic_token(self):
		rows = [
			_row(name="FC-ROOM", stay_date="2031-03-12", charge_type="Room", amount=400000, total=400000),
			_row(name="FC-LEVY", stay_date="2031-03-12", charge_type="Room Levy", amount=20000, total=20000),
			_row(name="FC-PKG", stay_date="2031-03-12", charge_type="Food & Beverage",
			     idempotency_key="pkg:RES-001:EL1:2031-03-12", amount=30000, total=30000),
			_row(name="FC-NIGHTLY", stay_date="2031-03-12", charge_type="Misc",
			     fixed_charge_key="fc:RES-001:ROW1:2031-03-12", amount=10000, total=10000),
			# Excluded lines (MUST NOT appear in plan nights!)
			_row(name="FC-DEP", stay_date="2031-03-12", charge_type="Taxi",
			     fixed_charge_key="fc:RES-001:ROW2:departure", amount=55000, total=55000),
			_row(name="FC-ARR", stay_date="2031-03-06", charge_type="Taxi",
			     fixed_charge_key="fc:RES-001:ROW3:arrival", amount=50000, total=50000),
			_row(name="FC-PKGOVER", stay_date="2031-03-12", charge_type="Food & Beverage",
			     idempotency_key="pkgover:RES-001:01", amount=15000, total=15000),
			_row(name="FC-OUTLET", stay_date="2031-03-12", charge_type="Food & Beverage",
			     native_pos_order="POS-001", amount=60000, total=60000),
			_row(name="FC-ED", stay_date="2031-03-12", charge_type="Early Departure",
			     amount=400000, total=400000),
			_row(name="FC-MANUAL", stay_date="2031-03-12", charge_type="Room",
			     auto_posted=0, amount=12000, total=12000),
		]
		_, modules = _load_stay_window(sql_rows=rows)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
			                check_in_date="2031-03-07", check_out_date="2031-03-13")
			p1 = sw.plan(res, "2031-03-07", "2031-03-12")
			self.assertIsNotNone(p1)
			self.assertEqual(p1["v"], 1)
			self.assertEqual(len(p1["token"]), 64)
			self.assertEqual(p1["credit_total"], 460000)
			line_names = {l["name"] for n in p1["nights"] for l in n["lines"]}
			self.assertEqual(line_names, {"FC-ROOM", "FC-LEVY", "FC-PKG", "FC-NIGHTLY"})
			self.assertTrue(any(n["code"] == "manual_charge_outside_stay" for n in p1["notices"]))

		# Business date rolls -> token MUST change!
		_, modules2 = _load_stay_window(sql_rows=rows, business_date="2031-03-13")
		with patch.dict(sys.modules, modules2):
			sw2 = importlib.import_module("kamra.stay_window")
			p2 = sw2.plan(res, "2031-03-07", "2031-03-12")
			self.assertNotEqual(p1["token"], p2["token"])
			self.assertEqual(p2["nights"][0]["state"], "audited")

	def test_guard_refusal_codes_adr0058_and_permission_neutrality(self):
		rows = [_row(name="FC-1", stay_date="2031-03-12", folio_status="Closed", invoice_number="INV-99")]
		frappe, modules = _load_stay_window(sql_rows=rows, can_read_folio=False)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-07", check_out_date="2031-03-13", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-07", check_out_date="2031-03-12",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaises(_ValidationError) as ctx:
				sw.guard(doc)
			msg = str(ctx.exception)
			self.assertIn("KMR-STAY-003", msg)
			# Caller lacks Folio read permission -> MUST NOT leak invoice number, folio name, or amount!
			self.assertNotIn("INV-99", msg)
			self.assertNotIn("FOLIO-0001", msg)
			self.assertNotIn("400,000", msg)
			refusal = frappe.local.response.get("refusal") or {}
			self.assertEqual(refusal.get("v"), 2)
			self.assertEqual(refusal.get("stage"), "workflow_state")
			self.assertNotIn("next", refusal)
			self.assertNotIn("expected", refusal)

		# Direct save without governed path -> KMR-STAY-005
		rows_open = [_row(name="FC-1", stay_date="2031-03-12")]
		_frappe2, modules2 = _load_stay_window(sql_rows=rows_open)
		with patch.dict(sys.modules, modules2):
			sw2 = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-07", check_out_date="2031-03-13", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-07", check_out_date="2031-03-12",
				flags=_AttrDict(),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-005"):
				sw2.guard(doc)

		# Audited night for agent origin -> KMR-STAY-002 with recoverable=False
		rows_aud = [_row(name="FC-1", stay_date="2031-03-11")]
		frappe3, modules3 = _load_stay_window(sql_rows=rows_aud, agent_origin=True)
		with patch.dict(sys.modules, modules3):
			sw3 = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-07", check_out_date="2031-03-13", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-07", check_out_date="2031-03-11",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-002"):
				sw3.guard(doc)
			self.assertFalse(frappe3.local.response["refusal"]["recoverable"])

	def test_source_seams_for_ks1_contracts(self):
		folio_src = (ROOT / "kamra" / "folio.py").read_text(encoding="utf-8")
		self.assertIn("def void_charges(", folio_src)
		self.assertIn("_is_closed_or_invoiced(folio)", folio_src.split("def void_charges(", 1)[1][:1500])

		pkg_src = (ROOT / "kamra" / "packages.py").read_text(encoding="utf-8")
		ensure_body = pkg_src.split("def _ensure_allowance_record(", 1)[1].split("\ndef ", 1)[0]
		self.assertIn("_charge_key_standing(key)", ensure_body)
		self.assertNotIn('frappe.db.exists("Folio Charge", {"idempotency_key": key})', ensure_body)
		void_prov_body = pkg_src.split("def void_unsold_provisional(", 1)[1].split("\ndef ", 1)[0]
		self.assertIn("_charge_key_standing", void_prov_body)
		breakage_body = pkg_src.split("def settle_package_breakage(", 1)[1].split("\ndef ", 1)[0]
		self.assertIn("STANDS_ON_ITS_DATE", breakage_body)

		api_tree = ast.parse((ROOT / "kamra" / "api.py").read_text(encoding="utf-8"))
		funcs = {n.name: n for n in api_tree.body if isinstance(n, ast.FunctionDef)}
		for fn_name in ("amend_stay", "early_departure", "check_out"):
			args = [a.arg for a in funcs[fn_name].args.args] + [a.arg for a in funcs[fn_name].args.kwonlyargs]
			self.assertIn("confirm_reversal", args, fn_name)
			self.assertIn("pin", args, fn_name)

		res_src = (ROOT / "kamra" / "kamra" / "doctype" / "reservation" / "reservation.py").read_text(encoding="utf-8")
		self.assertIn("stay_window.guard(self)", res_src)
		self.assertIn("stay_window.apply(self)", res_src)

	def test_ks1_backend_translations_present_in_all_8_locales(self):
		sw_path = ROOT / "kamra" / "stay_window.py"
		self.assertTrue(sw_path.is_file(), "kamra/stay_window.py must exist")
		tree = ast.parse(sw_path.read_text(encoding="utf-8"))
		needed = set()
		for node in ast.walk(tree):
			if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_":
				if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
					needed.add(node.args[0].value)
		self.assertTrue(needed, "Expected translated backend strings in stay_window.py")
		placeholder = re.compile(r"\{[^{}]*\}")
		for lang in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			csv_path = ROOT / "kamra" / "translations" / f"{lang}.csv"
			with csv_path.open(encoding="utf-8", newline="") as handle:
				mapping = {r[0]: r[1] for r in csv.reader(handle) if len(r) >= 2}
			for key in sorted(needed):
				with self.subTest(lang=lang, key=key):
					self.assertTrue(mapping.get(key), f"Missing {lang} translation for {key!r}")
					self.assertEqual(
						sorted(placeholder.findall(key)),
						sorted(placeholder.findall(mapping[key])),
					)

	def test_r1_p1_1_pkg_allowance_code_1400_is_classified_as_night_charge(self):
		"""R1 P1-1: Stock package code 1400 carries charge_type='Allowance' and MUST still reverse."""
		rows = [
			_row(name="FC-ROOM", stay_date="2031-03-12", charge_type="Room", amount=400000, total=400000),
			_row(
				name="FC-PKG-1400",
				stay_date="2031-03-12",
				charge_type="Allowance",
				transaction_code="1400",
				idempotency_key="pkg:RES-001:EL-BB:2031-03-12",
				amount=50000,
				total=50000,
			),
		]
		_, modules = _load_stay_window(sql_rows=rows)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
			                check_in_date="2031-03-11", check_out_date="2031-03-13")
			p = sw.plan(res, "2031-03-11", "2031-03-12")
			line_names = {line["name"] for n in p["nights"] for line in n["lines"]}
			self.assertEqual(line_names, {"FC-ROOM", "FC-PKG-1400"})
			self.assertEqual(p["credit_total"], 450000)
			self.assertFalse(any(n["code"] == "review_discount_or_allowance" for n in p["notices"]))

	def test_r1_p1_2_no_unscoped_charge_table_for_update_and_extensions_skip_locks(self):
		"""R1 P1-2: Plain extension runs zero queries/locks; shortening scopes FOR UPDATE by fc.parent IN."""
		rows = [_row(name="FC-1", stay_date="2031-03-12")]
		frappe, modules = _load_stay_window(sql_rows=rows)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			# Plain extension: zero queries and zero locks
			prev_ext = _AttrDict(check_in_date="2031-03-10", check_out_date="2031-03-12", status="Checked In")
			doc_ext = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-10", check_out_date="2031-03-15",
				flags=_AttrDict(kamra_stay_reversal_plan={"stale": True}),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev_ext,
			)
			sw.guard(doc_ext)
			self.assertEqual(frappe.db.queries, [])
			# P3-4: stale staged reversal plan cleared on unchanged/extension save
			self.assertNotIn("kamra_stay_reversal_plan", doc_ext.flags)

			# Shortening: any FOR UPDATE on tabFolio Charge MUST be scoped by fc.parent IN
			sw.plan(
				_AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
				          check_in_date="2031-03-10", check_out_date="2031-03-13"),
				"2031-03-10", "2031-03-12", lock=True,
			)
			for q in frappe.db.queries:
				if "FOR UPDATE" in q.upper() and "tabFolio Charge" in q:
					self.assertIn("fc.parent IN", q, f"Unscoped FOR UPDATE on tabFolio Charge: {q}")

	def test_r1_p1_4_and_p3_2_kmr_stay_003_sums_all_blocked_lines_on_folio(self):
		"""R1 P1-4 & P3-2: KMR-STAY-003 sums ALL blocked lines on the closed folio and omits unregistered tools."""
		rows = [
			_row(name="FC-1", stay_date="2031-03-12", charge_type="Room Levy", amount=20000, total=20000,
			     folio_status="Closed", invoice_number="INV-55"),
			_row(name="FC-2", stay_date="2031-03-12", charge_type="Room", amount=400000, total=400000,
			     folio_status="Closed", invoice_number="INV-55"),
			_row(name="FC-3", stay_date="2031-03-13", charge_type="Room", amount=420000, total=420000,
			     folio_status="Closed", invoice_number="INV-55"),
			_row(name="FC-4", stay_date="2031-03-14", charge_type="Room", amount=420000, total=420000,
			     folio_status="Closed", invoice_number="INV-55"),
		]
		frappe, modules = _load_stay_window(sql_rows=rows, can_read_folio=True)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-10", check_out_date="2031-03-15", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-10", check_out_date="2031-03-12",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaises(_ValidationError) as ctx:
				sw.guard(doc)
			msg = str(ctx.exception)
			self.assertIn("1,260,000", msg)
			self.assertNotIn("20,000", msg)
			refusal = frappe.local.response.get("refusal") or {}
			# P3-2: no unregistered issue_credit_note tool in next
			for step in refusal.get("next") or []:
				self.assertNotEqual(step.get("tool"), "issue_credit_note")

	def test_r1_p1_5_reversal_supervisor_pin_in_pin_fields(self):
		"""R1 P1-5: reversal_supervisor_pin is in authz._PIN_FIELDS so query-string/log scrubbing covers it."""
		authz_src = (ROOT / "kamra" / "authz.py").read_text(encoding="utf-8")
		block = authz_src.split("_PIN_FIELDS =", 1)[1].split("})", 1)[0]
		self.assertIn('"reversal_supervisor_pin"', block)

	def test_r1_p2_1_preview_includes_consumed_package_overage(self):
		"""R1 P2-1: Partly consumed allowance on reversed night adjusts preview balance_after and emits notice."""
		rows = [
			_row(name="FC-ROOM", stay_date="2031-03-12", charge_type="Room", amount=400000, total=400000, folio_balance=900000),
			_row(
				name="FC-PKG", stay_date="2031-03-12", charge_type="Allowance", transaction_code="1400",
				idempotency_key="pkg:RES-001:EL-BB:2031-03-12", amount=50000, total=50000, folio_balance=900000,
			),
		]
		allowances = {
			"pkg:RES-001:EL-BB:2031-03-12": {
				"name": "RPA-1", "status": "Open", "consumed_amount": 30000,
				"element_name": "Breakfast", "transaction_code": "1400", "charge_type": "Food & Beverage",
			}
		}
		_, modules = _load_stay_window(sql_rows=rows, allowances=allowances)
		modules["kamra.folio"].open_line_target = lambda res, ct: "FOLIO-0001"
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
			                check_in_date="2031-03-11", check_out_date="2031-03-13")
			p = sw.plan(res, "2031-03-11", "2031-03-12")
			self.assertEqual(p["credit_total"], 450000)
			self.assertEqual(p["overage_total"], 30000)
			self.assertEqual(p["by_folio"][0]["balance_after"], 480000)
			self.assertTrue(any(n["code"] == "package_allowance_overage" for n in p["notices"]))

	def test_r1_p2_3_redacts_preview_and_kmr_stay_001_without_folio_read(self):
		"""R1 P2-3: Caller without Folio read permission gets redacted preview and neutral KMR-STAY-001."""
		rows = [_row(name="FC-1", stay_date="2031-03-12", folio="FOLIO-SECRET-7", amount=400000, total=400000)]
		_frappe, modules = _load_stay_window(sql_rows=rows, can_read_folio=False)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
			                check_in_date="2031-03-11", check_out_date="2031-03-13")
			redacted = sw.redact_plan_for_caller(sw.plan(res, "2031-03-11", "2031-03-12"))
			blob = json.dumps(redacted)
			self.assertNotIn("FOLIO-SECRET-7", blob)
			self.assertNotIn("400000", blob)
			self.assertNotIn("2400000", blob)

			prev = _AttrDict(check_in_date="2031-03-11", check_out_date="2031-03-13", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-11", check_out_date="2031-03-12",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaises(_ValidationError) as ctx:
				sw.guard(doc)
			self.assertIn("KMR-STAY-001", str(ctx.exception))
			self.assertNotIn("400,000", str(ctx.exception))
			self.assertNotIn("FOLIO-SECRET-7", str(ctx.exception))

	def test_r1_p3_1_and_p3_3_each_room_clears_refusal_and_kmr_stay_002_recoverable_for_human(self):
		"""_each_room clears refusal on per-room failure; KMR-STAY-002 is recoverable=True for human callers (Finance sign-off in K-S2)."""
		api_src = (ROOT / "kamra" / "api.py").read_text(encoding="utf-8")
		each_room_body = api_src.split("def _each_room(", 1)[1].split("\n@frappe.whitelist", 1)[0]
		self.assertIn('pop("refusal"', each_room_body)

		rows_aud = [_row(name="FC-1", stay_date="2031-03-11")]
		frappe, modules = _load_stay_window(sql_rows=rows_aud, agent_origin=False)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-07", check_out_date="2031-03-13", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-07", check_out_date="2031-03-11",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-002"):
				sw.guard(doc)
			self.assertTrue(frappe.local.response["refusal"]["recoverable"])

	def test_r1_p2_2_preview_and_guard_tokens_match_for_moved_boundary_addon(self):
		"""R1 P2-2: plan() during guard(doc) with new dates on doc uses prev dates so token & reposts match preview."""
		import types
		from decimal import Decimal
		rows = [
			_row(name="FC-R", stay_date="2031-03-14", charge_type="Room", amount=400000, total=400000,
			     idempotency_key="pkg:RES-001:room:2031-03-14", folio_balance=1290000),
			_row(name="FC-P", stay_date="2031-03-14", charge_type="Allowance", amount=90000, total=90000,
			     idempotency_key="pkg:RES-001:EL-FAREWELL:stay", folio_balance=1290000),
		]
		rpa_row = _AttrDict(
			name="RPA-FAREWELL", status="Open", consumed_amount=30000,
			element_name="Farewell Dinner", transaction_code="1400", charge_type="Allowance",
		)
		_frappe, modules = _load_stay_window(sql_rows=rows, allowances={
			"pkg:RES-001:EL-FAREWELL:stay": rpa_row,
		})
		pkg_mod = types.ModuleType("kamra.packages")
		def fake_repost(res, old_win, new_win, *, reversed_keys=()):
			if new_win[1] >= old_win[1]:
				return []
			return [{
				"stay_date": "2031-03-13", "folio": "FOLIO-0001", "package": "HP-1",
				"package_doctype": "Holiday Package", "package_name": "Farewell Dinner",
				"element_row": "EL-FAREWELL", "element_name": "Farewell Dinner",
				"element_type": "Meal", "transaction_code": "1400", "charge_type": "Allowance",
				"consumption_day": "Default", "included_in_rate": 0,
				"idempotency_key": "pkg:RES-001:EL-FAREWELL:stay",
				"amount": Decimal("90000"), "gst_rate": 0.0, "tax": Decimal("0"), "gross": Decimal("90000"),
			}]
		pkg_mod.boundary_addon_repost_plan = fake_repost
		modules["kamra.packages"] = pkg_mod
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			preview_res = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			)
			pv = sw.plan(preview_res, "2031-03-12", "2031-03-14")
			self.assertEqual(pv["repost_total"], 90000)
			self.assertEqual(pv["overage_total"], 0)
			self.assertEqual(pv["by_folio"][0]["balance_after"], 890000)

			prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Harbour View Lodge", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14",
				flags=_AttrDict(stay_reversal_path=True, stay_reversal={"token": pv["token"]}),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			sw.guard(doc)
			staged = doc.flags.get("kamra_stay_reversal_plan")
			self.assertIsNotNone(staged)
			self.assertEqual(staged["plan"]["token"], pv["token"])
			self.assertEqual(staged["plan"]["repost_total"], 90000)

	def test_r2_p1_a_preview_source_captures_old_dates_before_reprice(self):
		"""R2 P1-A / R3 P3-2: amend_stay_preview captures orig check_in/check_out before _reprice_preview and forwards them."""
		import ast
		tree = ast.parse((ROOT / "kamra" / "api.py").read_text(encoding="utf-8"))
		fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "amend_stay_preview")
		orig_line = reprice_line = plan_call = None
		for node in ast.walk(fn):
			if isinstance(node, ast.Assign) and ast.unparse(node.value) == "(doc.check_in_date, doc.check_out_date)":
				orig_line = node.lineno
			if isinstance(node, ast.Call):
				func_src = ast.unparse(node.func)
				if func_src == "_reprice_preview":
					reprice_line = node.lineno
				elif func_src == "stay_window.plan":
					plan_call = node
		self.assertIsNotNone(orig_line)
		self.assertIsNotNone(reprice_line)
		self.assertLess(orig_line, reprice_line)
		self.assertIsNotNone(plan_call)
		kw = {k.arg: ast.unparse(k.value) for k in plan_call.keywords}
		self.assertEqual(kw.get("old_check_in"), "orig_in")
		self.assertEqual(kw.get("old_check_out"), "orig_out")

	def test_r2_p2_a_pure_extension_helper_and_amend_dates_guard(self):
		"""R2 P2-A / R3 P3-2: is_pure_extension detects pure extensions and gates stay_window.plan/PIN/locks in _amend_dates."""
		import ast
		_frappe, modules = _load_stay_window(sql_rows=[])
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			self.assertTrue(sw.is_pure_extension("2031-03-11", "2031-03-13", "2031-03-11", "2031-03-15"))
			self.assertTrue(sw.is_pure_extension("2031-03-11", "2031-03-13", "2031-03-10", "2031-03-13"))
			self.assertTrue(sw.is_pure_extension("2031-03-11", "2031-03-13", "2031-03-11", "2031-03-13"))
			self.assertFalse(sw.is_pure_extension("2031-03-11", "2031-03-13", "2031-03-11", "2031-03-12"))
			self.assertFalse(sw.is_pure_extension("2031-03-11", "2031-03-13", "2031-03-12", "2031-03-15"))

		tree = ast.parse((ROOT / "kamra" / "api.py").read_text(encoding="utf-8"))
		fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_amend_dates")
		guard_if = next(
			(
				n for n in ast.walk(fn)
				if isinstance(n, ast.If) and "stay_window.is_pure_extension" in ast.unparse(n.test)
			),
			None,
		)
		self.assertIsNotNone(guard_if)
		guarded_src = ast.unparse(guard_if.body)
		self.assertIn("stay_window.plan", guarded_src)
		self.assertIn("require_cashier_pin", guarded_src)
		self.assertIn("stay_window.lock_stay_folios", guarded_src)

	def test_r2_p2_b_discover_stay_folios_handles_tuple_sql_stub(self):
		"""R2 P2-B: _discover_stay_folios handles tuple rows like [(0,)] from siteless harnesses."""
		frappe, modules = _load_stay_window(sql_rows=[])
		frappe.db.sql = lambda *a, **kw: [(0,)]
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			self.assertEqual(sw._discover_stay_folios("RES-001", prop="Harbour View Lodge"), [])

	def test_r2_p3_1_fractional_tax_document_level_rounding_matches_folio(self):
		"""R2 P3-1: Fractional tax (Breakfast 25,035 @ 18% = 4,506.3) matches folio document-level rounding (429,541)."""
		from decimal import Decimal
		rows = [
			_row(name="FC-R1", stay_date="2031-03-12", charge_type="Room", amount=400000, gst_rate=0, total=400000, folio_balance=859083),
			_row(name="FC-B1", stay_date="2031-03-12", charge_type="Allowance", transaction_code="1400",
			     idempotency_key="pkg:RES-001:EL-B:2031-03-12", amount=25035, gst_rate=18, total=29541.3, folio_balance=859083),
			_row(name="FC-R2", stay_date="2031-03-13", charge_type="Room", amount=400000, gst_rate=0, total=400000, folio_balance=859083),
			_row(name="FC-B2", stay_date="2031-03-13", charge_type="Allowance", transaction_code="1400",
			     idempotency_key="pkg:RES-001:EL-B:2031-03-13", amount=25035, gst_rate=18, total=29541.3, folio_balance=859083),
		]
		frappe, modules = _load_stay_window(sql_rows=rows)
		folio_doc = _AttrDict(
			name="FOLIO-0001", property="Harbour View Lodge", status="Open",
			grand_total=859083, balance=859083,
			charges=[
				_AttrDict(amount=400000, gst_rate=0),
				_AttrDict(amount=25035, gst_rate=18),
				_AttrDict(amount=400000, gst_rate=0),
				_AttrDict(amount=25035, gst_rate=18),
			],
		)
		frappe.db.exists = lambda dt, name=None: dt == "Folio" and name == "FOLIO-0001"
		frappe.get_doc = lambda dt, name=None, **kw: folio_doc if dt == "Folio" else None
		modules["kamra.folio"]._charge_totals = lambda charges: (
			sum((Decimal(str(c.amount)) for c in charges), Decimal(0)),
			sum((Decimal(str(c.amount)) * Decimal(str(c.gst_rate or 0)) / Decimal(100) for c in charges), Decimal(0)),
		)
		modules["kamra.folio"]._rounded_grand_total = lambda f, ch, tx: (ch + tx).quantize(Decimal("1"))
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
			                check_in_date="2031-03-12", check_out_date="2031-03-14")
			p = sw.plan(res, "2031-03-12", "2031-03-13")
			self.assertEqual(p["by_folio"][0]["balance_after"], 429541)

	def test_r2_p3_3_boundary_repost_runtime_error_propagates(self):
		"""R2 P3-3: Runtime errors in boundary_addon_repost_plan must not be silently swallowed."""
		import types
		rows = [_row(name="FC-1", stay_date="2031-03-13", charge_type="Room", amount=400000, total=400000)]
		_frappe, modules = _load_stay_window(sql_rows=rows)
		pkg_mod = types.ModuleType("kamra.packages")
		def boom(*a, **kw):
			raise RuntimeError("repost boom")
		pkg_mod.boundary_addon_repost_plan = boom
		modules["kamra.packages"] = pkg_mod
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(name="RES-001", property="Harbour View Lodge", status="Checked In",
			                check_in_date="2031-03-12", check_out_date="2031-03-14")
			with self.assertRaisesRegex(RuntimeError, "repost boom"):
				sw.plan(res, "2031-03-12", "2031-03-13")


if __name__ == "__main__":
	unittest.main()
