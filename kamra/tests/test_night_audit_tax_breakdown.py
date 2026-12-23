"""RED -> GREEN tests for Authoritative Night Audit Tax Breakdown (Kamra PR 2).

Covers SAP S/4HANA + OPERA Cloud 1:1 backend contract:
- kamra.audit_tax_basis: chunked & memoized bridge client (<= 500/call), fail-closed
  KMR-NA-TAX-001 / HSP-NA-TAX-* propagation (never silent VAT=0 or Gross-as-Net),
  exact Decimal ROUND_HALF_UP + Hamilton largest-remainder conservation across UGX (0dp),
  USD (2dp), KWD (3dp) for both inclusive and exclusive tax properties, Tier 1a Sales Invoice,
  Tier 1b HRR Journal Entry, Tier 2 ERP Tax Rule + Item Tax Template (including 0% exempt
  vs unresolved distinction), same-day void cancellation, Room Levy conduit vs taxable,
  closed-bill credit notes, and bounded Day folio drill-down.
- Tankhill AUDIT-2026-12-18 acceptance figures: 794,225 Room (18% incl.) + 2,000 LHT
  -> 673,072 Net + 121,153 VAT + 2,000 Room levy = 796,225 Gross (exact).
- audit_pack_details.pms_sales_by_type + pack_warnings, audit_report._period taxes,
  night_audit.build_pack / _strip_figures RBAC / _render_audit_pack_pdf_html, and
  8-language backend translations with zero vendor names.
"""

from __future__ import annotations

import csv
import importlib
import json
import re
import sys
import types
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


def _install_frappe_stub():
	if "frappe" in sys.modules:
		return None

	class _Dict(dict):
		def __getattr__(self, key):
			try:
				return self[key]
			except KeyError as exc:
				raise AttributeError(key) from exc

		def __setattr__(self, key, value):
			self[key] = value

	frappe_mod = types.ModuleType("frappe")
	frappe_mod._ = lambda s: s
	frappe_mod._dict = _Dict
	frappe_mod.whitelist = lambda *a, **kw: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	frappe_mod.parse_json = lambda v: json.loads(v) if isinstance(v, str) else v
	frappe_mod.as_json = json.dumps
	frappe_mod.local = types.SimpleNamespace(form_dict=_Dict(), response={}, lang="en")
	frappe_mod.response = frappe_mod.local.response
	frappe_mod.db = types.SimpleNamespace(
		get_value=lambda *a, **kw: None,
		sql=lambda *a, **kw: [],
		exists=lambda *a, **kw: False,
		table_exists=lambda *a, **kw: False,
		has_column=lambda *a, **kw: False,
	)
	frappe_mod.get_cached_doc = lambda *a, **kw: _Dict()
	frappe_mod.get_doc = lambda *a, **kw: _Dict()
	frappe_mod.get_all = lambda *a, **kw: []
	frappe_mod.get_roles = lambda *a, **kw: ["Hotel Admin"]
	frappe_mod.get_meta = lambda *a, **kw: types.SimpleNamespace(has_field=lambda *x: False)
	frappe_mod.ValidationError = type("ValidationError", (Exception,), {})
	frappe_mod.PermissionError = type("PermissionError", (Exception,), {})
	frappe_mod.throw = lambda msg, exc=None: (_ for _ in ()).throw((exc or frappe_mod.ValidationError)(msg))
	frappe_mod.session = types.SimpleNamespace(user="Administrator")
	frappe_mod.cache = lambda: types.SimpleNamespace(get_value=lambda *a: None, set_value=lambda *a, **kw: None)

	utils_mod = types.ModuleType("frappe.utils")
	utils_mod.cint = lambda v: int(float(v or 0))
	utils_mod.flt = lambda v, p=None: round(float(v or 0), p) if p is not None else float(v or 0)
	utils_mod.getdate = lambda v=None: v
	utils_mod.nowdate = lambda: "2026-12-18"
	utils_mod.today = lambda: "2026-12-18"
	utils_mod.add_days = lambda d, n: d
	utils_mod.add_months = lambda d, n: d
	utils_mod.add_years = lambda d, n: d
	utils_mod.add_to_date = lambda d, **kw: d
	utils_mod.date_diff = lambda a, b: 0
	utils_mod.now_datetime = lambda: "2026-12-18 23:59:00"
	utils_mod.get_first_day = lambda d: d
	utils_mod.get_last_day = lambda d: d
	utils_mod.time_diff_in_hours = lambda a, b: 0.0
	utils_mod.escape_html = lambda s: (
		str(s)
		.replace("&", "&amp;")
		.replace("<", "&lt;")
		.replace(">", "&gt;")
		.replace('"', "&quot;")
	)
	pdf_mod = types.ModuleType("frappe.utils.pdf")
	pdf_mod.get_pdf = lambda html, options=None: b"%PDF"

	core_mod = types.ModuleType("frappe.core")
	doctype_mod = types.ModuleType("frappe.core.doctype")
	up_pkg = types.ModuleType("frappe.core.doctype.user_permission")
	up_mod = types.ModuleType("frappe.core.doctype.user_permission.user_permission")
	up_mod.get_permitted_documents = lambda *a, **kw: []
	model_mod = types.ModuleType("frappe.model")
	doc_mod = types.ModuleType("frappe.model.document")
	doc_mod.Document = type("Document", (), {})
	model_mod.document = doc_mod

	frappe_mod.__path__ = []
	frappe_mod.utils = utils_mod
	frappe_mod.core = core_mod
	frappe_mod.model = model_mod
	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod
	sys.modules["frappe.utils.pdf"] = pdf_mod
	sys.modules["frappe.core"] = core_mod
	sys.modules["frappe.core.doctype"] = doctype_mod
	sys.modules["frappe.core.doctype.user_permission"] = up_pkg
	sys.modules["frappe.core.doctype.user_permission.user_permission"] = up_mod
	sys.modules["frappe.model"] = model_mod
	sys.modules["frappe.model.document"] = doc_mod
	return (
		"frappe",
		"frappe.utils",
		"frappe.utils.pdf",
		"frappe.core",
		"frappe.core.doctype",
		"frappe.core.doctype.user_permission",
		"frappe.core.doctype.user_permission.user_permission",
		"frappe.model",
		"frappe.model.document",
	)


_INSTALLED = _install_frappe_stub()

import frappe

from kamra import audit_pack_details, audit_report, dashboards, erp_bridge, night_audit


def _line(
	name: str,
	*,
	folio: str = "FOLIO-2026-02960",
	room: str = "107",
	guest_name: str = "Guest A",
	posting_date: str = "2026-12-18",
	charge_type: str = "Room",
	sales_type: str = "room",
	amount: float = 248000.0,
	gst_amount: float = 0.0,
	is_allowance: int = 0,
	is_rate_adjustment: int = 0,
	reversal_of: str | None = None,
	corrects_row: str | None = None,
	orig_posting_date: str | None = None,
) -> dict:
	return {
		"name": name,
		"folio": folio,
		"room": room,
		"guest_name": guest_name,
		"posting_date": posting_date,
		"charge_type": charge_type,
		"type": sales_type,
		"amount": amount,
		"gst_amount": gst_amount,
		"is_allowance": is_allowance,
		"is_rate_adjustment": is_rate_adjustment,
		"reversal_of": reversal_of,
		"corrects_row": corrects_row,
		"orig_posting_date": orig_posting_date,
	}


def _tax_entry(
	*,
	folio: str = "FOLIO-2026-02960",
	customer: str = "Walk-In Guest - THI",
	tax_status: str = "estimated",
	source: str = "erp_tax_rule",
	erp_document_type: str | None = None,
	erp_document: str | None = None,
	tax_template: str | None = "VAT 18% Inclusive - THI",
	tax_label: str = "VAT 18%",
	effective_rate: float = 18.0,
	inclusive: int = 1,
	is_levy_conduit: int = 0,
	posted_net: float | None = None,
	posted_vat: float | None = None,
	posted_gross: float | None = None,
	error_code: str | None = None,
	error_message: str | None = None,
) -> dict:
	return {
		"folio": folio,
		"customer": customer,
		"tax_status": tax_status,
		"source": source,
		"erp_document_type": erp_document_type,
		"erp_document": erp_document,
		"subsequent_invoice": None,
		"tax_template": tax_template,
		"tax_label": tax_label,
		"item_code": "HOTEL-ROOM-NIGHT",
		"item_tax_template": "Uganda VAT 18% - THI",
		"inclusive": inclusive,
		"effective_rate": effective_rate,
		"is_levy_conduit": is_levy_conduit,
		"posted_net": posted_net,
		"posted_vat": posted_vat,
		"posted_gross": posted_gross,
		"tax_accounts": [{"account": "VAT Output - THI", "rate": effective_rate}] if effective_rate else [],
		"error_code": error_code,
		"error_message": error_message,
	}


def _breakdown(lines: dict, **overrides) -> dict:
	base = {
		"schema_version": 1,
		"property": "Tankhill Inn By SEB",
		"company": "Tankhill Inn Limited",
		"currency": "UGX",
		"precision": 0,
		"as_of_date": "2026-12-18",
		"rates_include_tax": 1,
		"room_levy_taxable": 0,
		"room_levy_label": "Local Hotel Tax",
		"property_tax_summary": {
			"determined": 1,
			"label": "VAT 18%",
			"rate": 18.0,
			"inclusive": 1,
			"template": "VAT 18% Inclusive - THI",
		},
		"lines": lines,
	}
	base.update(overrides)
	return base


def _folio_lines_sql(rows: list):
	"""Answer the report's folio-line query with `rows` and leave every other query alone.

	On a bench the report also loads DocType metadata through `frappe.db.sql`."""
	real_sql = frappe.db.sql

	def sql(query, *args, **kwargs):
		return rows if "FROM `tabFolio Charge` fc" in str(query) else real_sql(query, *args, **kwargs)

	return sql


class TestAuthoritativeNightAuditTaxBreakdown(unittest.TestCase):
	def _mod(self):
		return importlib.import_module("kamra.audit_tax_basis")

	def test_tankhill_2026_12_18_exact_vat_and_lht_conservation(self):
		"""Tankhill AUDIT-2026-12-18: 794,225 Room (18% incl.) + 2,000 LHT = 673,072 Net + 121,153 VAT + 2,000 Levy."""
		mod = self._mod()
		raw = [
			_line("FC-149", folio="FOLIO-2026-01403", room="110", guest_name="Guest 110", amount=290333.0),
			_line("FC-178", folio="FOLIO-2026-02896", room="104", guest_name="Guest 104", amount=255892.0),
			_line("FC-181", folio="FOLIO-2026-02960", room="107", guest_name="Murungi Shallot", amount=248000.0),
			_line(
				"FC-181-LHT",
				folio="FOLIO-2026-02960",
				room="107",
				guest_name="Murungi Shallot",
				charge_type="Room Levy",
				sales_type="room",
				amount=2000.0,
			),
			_line(
				"FC-178-MP",
				folio="FOLIO-2026-02896",
				room="104",
				guest_name="Guest 104",
				charge_type="Meal Plan",
				sales_type="incidental",
				amount=38000.0,
			),
		]
		bd = _breakdown({
			"FC-149": _tax_entry(folio="FOLIO-2026-01403"),
			"FC-178": _tax_entry(folio="FOLIO-2026-02896"),
			"FC-181": _tax_entry(folio="FOLIO-2026-02960"),
			"FC-181-LHT": _tax_entry(
				folio="FOLIO-2026-02960",
				source="levy_conduit",
				tax_label="Out of Scope",
				effective_rate=0.0,
				is_levy_conduit=1,
			),
			"FC-178-MP": _tax_entry(folio="FOLIO-2026-02896"),
		})

		resolved = mod.resolve_charge_lines(raw, bd, places=0, room_levy_taxable=0)
		rows, meta = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd, include_folios=True)
		by_type = {r["type"]: r for r in rows}

		room = by_type["room"]
		self.assertEqual((room["net"], room["vat"], room["levy"], room["gross"]), (673072.0, 121153.0, 2000.0, 796225.0))
		self.assertEqual(room["net"] + room["vat"] + room["levy"], room["gross"])
		self.assertEqual(room["tax_status"], "estimated")
		self.assertEqual(len(room["folios"]), 3)

		inc = by_type["incidental"]
		self.assertEqual((inc["net"], inc["vat"], inc["levy"], inc["gross"]), (32203.0, 5797.0, 0.0, 38000.0))
		self.assertEqual(meta["status"], "estimated")
		self.assertEqual(meta["mode"], "bridge_inclusive")
		self.assertIn("Rates include estimated VAT (18%).", meta["disclosure_text"])

	def test_mixed_tier1a_sales_invoice_tier1b_hrr_and_tier2_estimated(self):
		"""Mixed Sales Invoice (Tier 1a), HRR JE (Tier 1b), and open folio (Tier 2) produce exact mixed split + drill-down."""
		mod = self._mod()
		raw = [
			_line("FC-SI", folio="FOLIO-2026-02951", room="104", guest_name="Jane Doe", amount=250000.0),
			_line("FC-HRR", folio="FOLIO-2026-02955", room="105", guest_name="HRR Guest", amount=118000.0),
			_line("FC-OPEN", folio="FOLIO-2026-02960", room="107", guest_name="John Smith", amount=248000.0),
			_line(
				"FC-OPEN-LHT",
				folio="FOLIO-2026-02960",
				room="107",
				guest_name="John Smith",
				charge_type="Room Levy",
				sales_type="room",
				amount=2000.0,
			),
		]
		bd = _breakdown({
			"FC-SI": _tax_entry(
				folio="FOLIO-2026-02951",
				tax_status="posted",
				source="sales_invoice",
				erp_document_type="Sales Invoice",
				erp_document="ACC-SINV-2026-00075",
				posted_net=211864.41,
				posted_vat=38135.59,
				posted_gross=250000.0,
			),
			"FC-HRR": _tax_entry(
				folio="FOLIO-2026-02955",
				tax_status="posted",
				source="hrr_journal",
				erp_document_type="Journal Entry",
				erp_document="ACC-JV-2026-00412",
				posted_net=100000.0,
				posted_vat=18000.0,
				posted_gross=118000.0,
			),
			"FC-OPEN": _tax_entry(folio="FOLIO-2026-02960", tax_status="estimated", source="erp_tax_rule"),
			"FC-OPEN-LHT": _tax_entry(
				folio="FOLIO-2026-02960",
				tax_status="estimated",
				source="levy_conduit",
				effective_rate=0.0,
				is_levy_conduit=1,
			),
		})
		resolved = mod.resolve_charge_lines(raw, bd, places=0, room_levy_taxable=0)
		rows, meta = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd, include_folios=True)
		room = rows[0]

		self.assertEqual(room["tax_status"], "mixed")
		self.assertEqual(meta["status"], "mixed")
		self.assertEqual((room["posted_net"], room["posted_vat"]), (311864.0, 56136.0))
		self.assertEqual((room["estimated_net"], room["estimated_vat"]), (210169.0, 37831.0))
		self.assertEqual((room["net"], room["vat"], room["levy"], room["gross"]), (522033.0, 93967.0, 2000.0, 618000.0))
		self.assertEqual(room["net"] + room["vat"] + room["levy"], room["gross"])

		folios_by_id = {f["folio"]: f for f in room["folios"]}
		self.assertEqual(folios_by_id["FOLIO-2026-02951"]["erp_document"], "ACC-SINV-2026-00075")
		self.assertEqual(folios_by_id["FOLIO-2026-02951"]["tax_status"], "posted")
		self.assertEqual(folios_by_id["FOLIO-2026-02955"]["erp_document_type"], "Journal Entry")
		self.assertEqual(folios_by_id["FOLIO-2026-02960"]["tax_status"], "estimated")
		self.assertEqual(folios_by_id["FOLIO-2026-02960"]["levy"], 2000.0)

	def test_exempt_customer_and_exempt_item_are_estimated_zero_not_unresolved(self):
		"""Explicit 0% No VAT Tax Rule or 0% Item Tax Template -> estimated VAT=0 (distinct from unresolved)."""
		mod = self._mod()
		raw = [
			_line("FC-DIP", folio="FOLIO-DIP", amount=300000.0),
			_line("FC-EXM", folio="FOLIO-EXM", charge_type="Laundry", sales_type="incidental", amount=50000.0),
		]
		bd = _breakdown({
			"FC-DIP": _tax_entry(folio="FOLIO-DIP", tax_template="No VAT - THI", tax_label="No VAT", effective_rate=0.0),
			"FC-EXM": _tax_entry(folio="FOLIO-EXM", tax_label="VAT Exempt", effective_rate=0.0),
		})
		resolved = mod.resolve_charge_lines(raw, bd, places=0)
		rows, meta = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd)
		by_type = {r["type"]: r for r in rows}

		self.assertEqual(by_type["room"]["tax_status"], "estimated")
		self.assertEqual((by_type["room"]["net"], by_type["room"]["vat"], by_type["room"]["gross"]), (300000.0, 0.0, 300000.0))
		self.assertEqual(by_type["incidental"]["tax_status"], "estimated")
		self.assertEqual((by_type["incidental"]["net"], by_type["incidental"]["vat"], by_type["incidental"]["gross"]), (50000.0, 0.0, 50000.0))
		self.assertEqual(meta["status"], "estimated")
		self.assertEqual(meta["unresolved_count"], 0)

	def test_exclusive_tax_property_computes_gross_including_vat_defect_g5(self):
		"""Exclusive-tax bridge property: amount=100,000 + 18% VAT -> Net=100,000, VAT=18,000, Gross=118,000."""
		mod = self._mod()
		raw = [_line("FC-EX", folio="FOLIO-EX", amount=100000.0)]
		bd = _breakdown(
			{"FC-EX": _tax_entry(folio="FOLIO-EX", inclusive=0, effective_rate=18.0, tax_template="VAT 18% Exclusive")},
			rates_include_tax=0,
			property_tax_summary={"determined": 1, "label": "VAT 18%", "rate": 18.0, "inclusive": 0, "template": "VAT 18% Exclusive"},
		)
		resolved = mod.resolve_charge_lines(raw, bd, places=0)
		rows, meta = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd)
		room = rows[0]

		self.assertEqual((room["net"], room["vat"], room["levy"], room["gross"]), (100000.0, 18000.0, 0.0, 118000.0))
		self.assertEqual(room["net"] + room["vat"] + room["levy"], room["gross"])
		self.assertEqual(meta["mode"], "bridge_exclusive")
		self.assertIn("Estimated VAT (18%) is calculated on the accounting tax invoice", meta["disclosure_text"])

	def test_fail_closed_when_bridge_unavailable_or_single_folio_unresolved(self):
		"""ADR-0058 fail-closed: missing bridge or single unresolved line nullifies bucket Net/VAT (never 0!)."""
		mod = self._mod()
		# Case 1: Bridge unavailable (returns None)
		frappe.local._kamra_audit_tax_cache = {}
		with patch.object(erp_bridge, "bridge_call", return_value=None):
			bd = mod.fetch_tax_breakdown("Tankhill Inn By SEB", "2026-12-18", ["FC-1", "FC-2"])
		self.assertEqual(bd["lines"]["FC-1"]["tax_status"], "unresolved")
		self.assertEqual(bd["lines"]["FC-1"]["error_code"], "KMR-NA-TAX-001")

		raw = [
			_line("FC-OK", folio="FOLIO-OK", amount=250000.0),
			_line("FC-BAD", folio="FOLIO-BAD", amount=180000.0),
		]
		bd_partial = _breakdown({
			"FC-OK": _tax_entry(folio="FOLIO-OK", tax_status="estimated", effective_rate=18.0),
			"FC-BAD": _tax_entry(
				folio="FOLIO-BAD",
				tax_status="unresolved",
				source="error",
				tax_template=None,
				effective_rate=None,
				error_code="HSP-NA-TAX-002",
				error_message="No ERP Tax Rule resolved for customer ACME Ltd",
			),
		})
		resolved = mod.resolve_charge_lines(raw, bd_partial, places=0)
		rows, meta = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd_partial, include_folios=True)
		room = rows[0]

		self.assertEqual(room["tax_status"], "unresolved")
		self.assertIsNone(room["net"])
		self.assertIsNone(room["vat"])
		self.assertEqual(room["gross"], 430000.0)
		self.assertEqual(room["unresolved_count"], 1)
		self.assertEqual(room["unresolved_gross"], 180000.0)
		self.assertEqual(meta["status"], "unresolved")
		self.assertEqual(meta["unresolved_count"], 1)
		bad_folio = next(f for f in room["folios"] if f["folio"] == "FOLIO-BAD")
		self.assertEqual(bad_folio["error_code"], "HSP-NA-TAX-002")
		self.assertIsNone(bad_folio["net"])
		self.assertIsNone(bad_folio["vat"])

	def test_hamilton_rounding_conservation_multinight_ugx_usd_kwd_allowances_and_voids(self):
		"""Exact Decimal conservation across 3-night UGX folio, USD 2dp, KWD 3dp, allowances, and same-day voids."""
		mod = self._mod()
		# 3-night stay at 248,000 UGX on ONE folio -> 744,000 / 1.18 = 630,508.47 -> 630,508 Net + 113,492 VAT
		# (Per-line naive rounding would give 3 * 210,169 = 630,507 — off by 1 shilling vs checkout SI!)
		raw_3n = [
			_line("FC-N1", folio="F-3N", amount=248000.0),
			_line("FC-N2", folio="F-3N", amount=248000.0),
			_line("FC-N3", folio="F-3N", amount=248000.0),
		]
		bd_3n = _breakdown({r["name"]: _tax_entry(folio="F-3N") for r in raw_3n})
		res_3n = mod.resolve_charge_lines(raw_3n, bd_3n, places=0)
		rows_3n, _ = mod.aggregate_pms_sales_by_type(res_3n, [], places=0, breakdown=bd_3n)
		self.assertEqual((rows_3n[0]["net"], rows_3n[0]["vat"], rows_3n[0]["gross"]), (630508.0, 113492.0, 744000.0))

		# Same-day void cancels to exact 0 in every column; signed allowance + reversal cancel to 0
		raw_void = [
			_line("FC-ORIG", folio="F-V", posting_date="2026-12-18", amount=100001.0),
			_line(
				"FC-VOID",
				folio="F-V",
				posting_date="2026-12-18",
				amount=-100001.0,
				reversal_of="FC-ORIG",
				orig_posting_date="2026-12-18",
			),
			_line("FC-ALW", folio="F-V", charge_type="Allowance", sales_type="allowance", amount=-11800.0, is_allowance=1),
		]
		bd_void = _breakdown({r["name"]: _tax_entry(folio="F-V") for r in raw_void})
		res_void = mod.resolve_charge_lines(raw_void, bd_void, places=0)
		rows_void, _ = mod.aggregate_pms_sales_by_type(res_void, [], places=0, breakdown=bd_void)
		by_type = {r["type"]: r for r in rows_void}
		self.assertEqual((by_type["room"]["net"], by_type["room"]["vat"], by_type["room"]["gross"]), (0.0, 0.0, 0.0))
		self.assertEqual(
			(by_type["allowance"]["net"], by_type["allowance"]["vat"], by_type["allowance"]["discount"], by_type["allowance"]["gross"]),
			(-10000.0, -1800.0, -10000.0, -11800.0),
		)

		# USD 2dp & KWD 3dp stress conservation
		for places, currency, amt, rate in ((2, "USD", 99.99, 18.0), (3, "KWD", 33.333, 15.0)):
			raw_fx = [_line("FX-1", folio="F-FX", amount=amt), _line("FX-2", folio="F-FX", amount=amt)]
			bd_fx = _breakdown(
				{r["name"]: _tax_entry(folio="F-FX", effective_rate=rate) for r in raw_fx},
				currency=currency,
				precision=places,
			)
			res_fx = mod.resolve_charge_lines(raw_fx, bd_fx, places=places)
			for item in res_fx:
				self.assertEqual(item["net"] + item["vat"] + item["levy"], item["gross"])
			rows_fx, _ = mod.aggregate_pms_sales_by_type(res_fx, [], places=places, breakdown=bd_fx)
			q = Decimal(1).scaleb(-places)
			r0 = rows_fx[0]
			self.assertEqual(
				(Decimal(str(r0["net"])) + Decimal(str(r0["vat"])) + Decimal(str(r0["levy"]))).quantize(q),
				Decimal(str(r0["gross"])).quantize(q),
			)

	def test_closed_bill_credit_notes_emit_posted_credit_note_row(self):
		"""Closed-bill ERP credit notes appear as a Tier 1 posted credit_note row in pms_sales_by_type."""
		mod = self._mod()
		raw = [_line("FC-1", folio="F-1", amount=236000.0)]
		bd = _breakdown({"FC-1": _tax_entry(folio="F-1")})
		resolved = mod.resolve_charge_lines(raw, bd, places=0)
		cns = [{"source": "erp", "document": "ACC-SINV-RET-1", "date": "2026-12-18", "net": -50000.0, "vat": -9000.0}]
		rows, _ = mod.aggregate_pms_sales_by_type(resolved, cns, places=0, breakdown=bd, include_folios=True)
		by_type = {r["type"]: r for r in rows}

		cn = by_type["credit_note"]
		self.assertEqual(cn["tax_status"], "posted")
		self.assertEqual((cn["net"], cn["vat"], cn["levy"], cn["gross"]), (-50000.0, -9000.0, 0.0, -59000.0))
		self.assertEqual(cn["posted_net"], -50000.0)
		self.assertEqual(cn["posted_vat"], -9000.0)

	def test_fetch_tax_breakdown_chunks_at_500_and_memoizes_per_request(self):
		"""750 charges chunk into 500 + 250 calls; repeat call for overlapping IDs hits request memo (0 extra calls)."""
		mod = self._mod()
		frappe.local._kamra_audit_tax_cache = {}
		calls: list[list[str]] = []

		def fake_bridge(method, **kwargs):
			self.assertEqual(method, "hospitality_kamra.audit_tax_breakdown")
			names = list(kwargs["charge_names"])
			calls.append(names)
			return _breakdown({n: _tax_entry() for n in names})

		charge_ids = [f"FC-{i:04d}" for i in range(750)]
		with patch.object(erp_bridge, "bridge_call", side_effect=fake_bridge):
			first = mod.fetch_tax_breakdown("Tankhill Inn By SEB", "2026-12-18", charge_ids)
			second = mod.fetch_tax_breakdown("Tankhill Inn By SEB", "2026-12-18", charge_ids[:50])

		self.assertEqual([len(c) for c in calls], [500, 250])
		self.assertEqual(len(first["lines"]), 750)
		self.assertEqual(len(second["lines"]), 50)

	def test_taxable_room_levy_conserves_net_plus_vat_plus_levy_equals_gross(self):
		"""When room_levy_taxable=1, levy records levy net, vat includes levy VAT, and net+vat+levy==gross."""
		mod = self._mod()
		raw = [_line("FC-L", folio="F-L", charge_type="Room Levy", sales_type="room", amount=2360.0)]
		bd = _breakdown(
			{"FC-L": _tax_entry(folio="F-L", effective_rate=18.0, inclusive=1, is_levy_conduit=0)},
			room_levy_taxable=1,
		)
		resolved = mod.resolve_charge_lines(raw, bd, places=0, room_levy_taxable=1)
		rows, _ = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd)
		r = rows[0]
		self.assertEqual((r["net"], r["vat"], r["levy"], r["gross"]), (0.0, 360.0, 2000.0, 2360.0))

	def test_pack_warnings_surfaces_unresolved_tax_breakdown(self):
		"""pack_warnings emits KMR-NA-TAX-001 / HSP-NA-TAX-* warning when tax_determination has unresolved lines."""
		pack = {
			"statistics": {"history_complete": True},
			"audit_report": {"periods": []},
			"room_charges": [],
			"billed_ahead_room_charges": [],
			"checked_out_settlements": [],
			"tax_determination": {
				"status": "unresolved",
				"unresolved_count": 2,
				"unresolved_gross": 430000.0,
				"error_codes": ["HSP-NA-TAX-002"],
			},
			"pms_sales_by_type": [{"type": "room", "tax_status": "unresolved", "net": None, "vat": None, "levy": 0, "gross": 430000.0}],
		}
		fake_nb = types.SimpleNamespace(mode="bridge_inclusive", warnings=[], rate=18.0)
		with (
			patch.object(frappe.db, "sql", return_value=[(0, 0)]),
			patch("kamra.net_basis.for_property", return_value=fake_nb),
			patch("kamra.net_basis.missing_si_warnings", return_value=[]),
			patch("kamra.audit_pack_details.getdate", return_value=types.SimpleNamespace(replace=lambda **kw: "2026-12-01")),
		):
			warnings = audit_pack_details.pack_warnings("Tankhill Inn By SEB", "2026-12-18", pack, 1)
		codes = {w["code"] for w in warnings}
		self.assertIn("HSP-NA-TAX-002", codes)

	def test_pms_sales_by_type_bridged_calls_audit_tax_breakdown_and_standalone_skips(self):
		"""pms_sales_by_type calls hospitality_kamra.audit_tax_breakdown on bridge sites and keeps standalone untouched."""
		mod = self._mod()
		raw_rows = [
			frappe._dict(_line("FC-181", folio="FOLIO-2026-02960", room="107", guest_name="Murungi Shallot", amount=248000.0)),
			frappe._dict(
				_line(
					"FC-181-LHT",
					folio="FOLIO-2026-02960",
					room="107",
					guest_name="Murungi Shallot",
					charge_type="Room Levy",
					sales_type="room",
					amount=2000.0,
				)
			),
		]
		bd = _breakdown({
			"FC-181": _tax_entry(folio="FOLIO-2026-02960"),
			"FC-181-LHT": _tax_entry(
				folio="FOLIO-2026-02960",
				source="levy_conduit",
				effective_rate=0.0,
				is_levy_conduit=1,
			),
		})
		frappe.local._kamra_audit_tax_cache = {}
		with (
			patch.object(erp_bridge, "is_bridge_active", return_value=True),
			patch.object(erp_bridge, "bridge_call", return_value=bd) as mock_call,
			patch.object(frappe.db, "sql", side_effect=_folio_lines_sql(raw_rows)),
			patch("kamra.ledger._currency_places", return_value=0),
			patch("kamra.credit_note_basis.closed_bill_allowances", return_value=[]),
			patch.object(frappe, "get_cached_doc", return_value=frappe._dict(room_levy_taxable=0, room_levy_label="Local Hotel Tax")),
		):
			rows, meta = audit_pack_details.pms_sales_by_type(
				"Tankhill Inn By SEB",
				"2026-12-18",
				"2026-12-18",
				refs=[],
				include_folios=True,
				as_of_date="2026-12-18",
				return_meta=True,
			)
		self.assertEqual(mock_call.call_count, 1)
		self.assertEqual(mock_call.call_args.args[0], mod.BRIDGE_METHOD)
		self.assertEqual(mock_call.call_args.kwargs["as_of_date"], "2026-12-18")
		self.assertEqual((rows[0].net, rows[0].vat, rows[0].levy, rows[0].gross), (210169.0, 37831.0, 2000.0, 250000.0))
		self.assertEqual(meta["status"], "estimated")

		# Standalone path must never call bridge_call
		standalone_sql_rows = [
			frappe._dict({"type": "room", "net": 210169.0, "vat": 37831.0, "levy": 2000.0, "discount": 0.0, "adjustment": 0.0, "gross": 250000.0})
		]
		fake_stand = types.SimpleNamespace(mode="standalone", net="fc.amount", vat="IFNULL(fc.gst_amount,0)", joins="", params={})
		with (
			patch.object(erp_bridge, "is_bridge_active", return_value=False),
			patch.object(erp_bridge, "bridge_call") as mock_stand_call,
			patch("kamra.net_basis.for_property", return_value=fake_stand),
			patch("kamra.net_basis.STANDALONE", "standalone"),
			patch.object(frappe.db, "sql", side_effect=_folio_lines_sql(standalone_sql_rows)),
			patch("kamra.ledger._currency_places", return_value=0),
			patch("kamra.credit_note_basis.closed_bill_allowances", return_value=[]),
		):
			s_rows, s_meta = audit_pack_details.pms_sales_by_type(
				"Standalone Prop", "2026-12-18", "2026-12-18", refs=[], return_meta=True
			)
		self.assertEqual(mock_stand_call.call_count, 0)
		self.assertEqual(s_rows[0]["tax_status"], "standalone")
		self.assertEqual(s_meta["status"], "standalone")

	def test_period_taxes_payload_propagates_posted_estimated_and_unresolved_nulls(self):
		"""audit_report._build_period_taxes emits split posted/estimated VAT and nullifies vat_pms/vat_total on unresolved."""
		sales_mixed = [
			frappe._dict(
				type="room",
				tax_status="mixed",
				net=522033.0,
				vat=93967.0,
				posted_net=311864.0,
				posted_vat=56136.0,
				estimated_net=210169.0,
				estimated_vat=37831.0,
				levy=2000.0,
				gross=618000.0,
				unresolved_count=0,
				unresolved_gross=0.0,
			)
		]
		meta_mixed = {"status": "mixed", "room_levy_label": "Local Hotel Tax", "room_levy_taxable": 0}
		pos_taxes = [{"account": "VAT Output - THI", "tax_amount": 24300.0}]
		taxes = audit_report._build_period_taxes(sales_mixed, meta_mixed, pos_taxes, places=0)
		self.assertEqual(taxes["status"], "mixed")
		self.assertEqual(taxes["vat_pms"], 93967.0)
		self.assertEqual(taxes["vat_pms_posted"], 56136.0)
		self.assertEqual(taxes["vat_pms_estimated"], 37831.0)
		self.assertEqual(taxes["vat_pos_total"], 24300.0)
		self.assertEqual(taxes["vat_total"], 118267.0)
		self.assertEqual((taxes["levy"], taxes["levy_label"], taxes["levy_taxable"]), (2000.0, "Local Hotel Tax", 0))

		sales_unres = [
			frappe._dict(
				type="room",
				tax_status="unresolved",
				net=None,
				vat=None,
				posted_net=0.0,
				posted_vat=0.0,
				estimated_net=0.0,
				estimated_vat=0.0,
				levy=0.0,
				gross=180000.0,
				unresolved_count=1,
				unresolved_gross=180000.0,
			)
		]
		meta_unres = {"status": "unresolved", "room_levy_label": "Local Hotel Tax", "room_levy_taxable": 0}
		taxes_unres = audit_report._build_period_taxes(sales_unres, meta_unres, pos_taxes, places=0)
		self.assertEqual(taxes_unres["status"], "unresolved")
		self.assertIsNone(taxes_unres["vat_pms"])
		self.assertIsNone(taxes_unres["vat_total"])
		self.assertEqual(taxes_unres["vat_pms_unresolved_gross"], 180000.0)
		self.assertEqual(taxes_unres["vat_pos_total"], 24300.0)

	def test_strip_figures_hides_tax_determination_from_desk_roles(self):
		"""RBAC: tax_determination is in PACK_FIGURE_SECTIONS and stripped completely for non-figure roles."""
		self.assertIn("tax_determination", night_audit.PACK_FIGURE_SECTIONS)
		pack = {
			"version": 3,
			"property": "Tankhill Inn By SEB",
			"business_date": "2026-12-18",
			"pms_sales_by_type": [{"type": "room", "net": 673072, "vat": 121153, "levy": 2000, "gross": 796225}],
			"tax_determination": {"version": 2, "status": "estimated", "estimated_gross": 796225},
		}
		with patch.object(dashboards, "sees_figures", return_value=False):
			stripped = night_audit._strip_figures(pack)
		self.assertNotIn("tax_determination", stripped)
		self.assertNotIn("pms_sales_by_type", stripped)
		self.assertTrue(stripped.get("figures_hidden"))

	def test_pdf_renders_status_totals_disclosure_taxes_table_and_unresolved_dash(self):
		"""Server A4 Landscape PDF renders status, Totals tfoot, disclosure, Taxes & levies, and '—' for unresolved."""
		run = frappe._dict(name="AUDIT-2026-12-18-THI", property="Tankhill Inn By SEB", business_date="2026-12-18", status="Completed")
		pack_mixed = {
			"property_name": "Tankhill Inn By SEB",
			"business_date": "2026-12-18",
			"currency": "UGX",
			"tax_determination": {
				"version": 2,
				"status": "mixed",
				"room_levy_taxable": 0,
				"room_levy_label": "Local Hotel Tax",
				"disclosure_text": "Rates include estimated VAT (18%). Final tax breakdown is issued on the accounting tax invoice at settlement.",
			},
			"pms_sales_by_type": [
				{"type": "incidental", "tax_status": "estimated", "net": 32203, "vat": 5797, "levy": 0, "gross": 38000},
				{"type": "room", "tax_status": "mixed", "net": 673072, "vat": 121153, "levy": 2000, "gross": 796225},
			],
			"audit_report": {
				"periods": [
					{
						"label": "Day",
						"taxes": {
							"status": "mixed",
							"vat_pms": 126950,
							"vat_pms_posted": 38136,
							"vat_pms_estimated": 88814,
							"vat_pos": [{"account": "VAT Output - THI", "amount": 24300}],
							"vat_pos_total": 24300,
							"vat_total": 151250,
							"levy": 2000,
							"levy_label": "Local Hotel Tax",
							"levy_taxable": 0,
						},
					}
				]
			},
		}
		html_mixed = night_audit._render_audit_pack_pdf_html("AUDIT-2026-12-18-THI", run, pack_mixed, "landscape")
		self.assertIn("Posted + Estimated", html_mixed)
		self.assertIn("<tfoot>", html_mixed)
		self.assertIn("UGX 705,275", html_mixed)
		self.assertIn("UGX 126,950", html_mixed)
		self.assertIn("UGX 834,225", html_mixed)
		self.assertIn("Rates include estimated VAT (18%).", html_mixed)
		self.assertIn("Taxes &amp; levies", html_mixed)
		self.assertIn("UGX 151,250", html_mixed)
		self.assertNotRegex(html_mixed, re.compile(r"\b(Frappe|ERPNext|Kamra)\b", re.I))

		# Unresolved pack must render "—" (never "UGX 0") for null Net and VAT
		pack_unres = {
			"property_name": "Tankhill Inn By SEB",
			"business_date": "2026-12-18",
			"currency": "UGX",
			"tax_determination": {"version": 2, "status": "unresolved", "unresolved_count": 1, "unresolved_gross": 250000},
			"pms_sales_by_type": [{"type": "room", "tax_status": "unresolved", "net": None, "vat": None, "levy": 0, "gross": 250000}],
		}
		html_unres = night_audit._render_audit_pack_pdf_html("AUDIT-2026-12-18-THI", run, pack_unres, "landscape")
		self.assertIn("Tax Unresolved", html_unres)
		self.assertIn('<td class="num">—</td>', html_unres)
		self.assertNotIn("UGX 0</td><td class=\"num\">UGX 0", html_unres)

	def test_eight_locale_translations_cover_new_strings_without_vendor_names(self):
		"""All 8 backend translation CSVs contain the new Night Audit tax labels with zero vendor words."""
		required = {
			"Posted + Estimated",
			"Tax Unresolved",
			"Taxes & levies",
			"Local Hotel Tax (Room levy) is a non-VATable statutory pass-through excluded from the VAT base.",
			"Estimated VAT ({0}%) is calculated on the accounting tax invoice at settlement.",
			"Invalid effective tax rate.",
			"Measure",
			"Posted invoice line missing or invalid net, VAT, or gross amount.",
			"Posted tax breakdown missing net or VAT amount.",
			"Rates include estimated VAT ({0}%). Final tax breakdown is issued on the accounting tax invoice at settlement.",
			"Room levy",
			"Tax breakdown could not be determined.",
			"Tax breakdown response omitted charge {0}.",
		}
		vendor_re = re.compile(r"\b(Frappe|ERPNext|Kamra)\b", re.I)
		trans_dir = KAMRA / "translations"
		for locale in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			path = trans_dir / f"{locale}.csv"
			seen: dict[str, str] = {}
			dupes: list[str] = []
			with path.open(encoding="utf-8", newline="") as fh:
				for row in csv.reader(fh):
					if len(row) < 2:
						continue
					k, v = row[0].strip(), row[1].strip()
					if not k:
						continue
					if k in seen:
						dupes.append(k)
					seen[k] = v
			self.assertEqual(dupes, [], f"{path.name} has duplicate keys: {dupes}")
			for msg in required:
				self.assertTrue(seen.get(msg), f"{path.name} missing translation for: {msg}")
				self.assertIsNone(vendor_re.search(seen[msg]), f"{path.name} vendor word in: {seen[msg]}")
		# Semgrep identical-is-comparison guard: siteless modules must check `not frappe`, never `frappe is None`
		for rel in ("erp_bridge.py", "audit_tax_basis.py"):
			src = (KAMRA / rel).read_text(encoding="utf-8")
			self.assertNotIn("frappe is None", src, f"{rel} triggers Semgrep identical-is-comparison")

	def test_eight_locale_translations_use_lf_only(self):
		"""All 8 backend translation CSVs use uniform LF line endings (no CRLF)."""
		trans_dir = KAMRA / "translations"
		for locale in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			raw = (trans_dir / f"{locale}.csv").read_bytes()
			self.assertNotIn(b"\r\n", raw, f"{locale}.csv contains CRLF line endings")

	def test_chained_and_cyclic_same_day_voids_do_not_raise_keyerror(self):
		"""Out-of-order chained voids and mutual reversal cycles never raise KeyError."""
		mod = self._mod()
		# Reversed chain: C1(100) <- C2(-100) <- C3(100) presented as [C3, C2, C1]
		chained_rows = [
			{
				"name": "C3", "folio": "F-1", "room": "101", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": 118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": "C2", "corrects_row": None, "orig_posting_date": "2026-12-18",
			},
			{
				"name": "C2", "folio": "F-1", "room": "101", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": -118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": "C1", "corrects_row": None, "orig_posting_date": "2026-12-18",
			},
			{
				"name": "C1", "folio": "F-1", "room": "101", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": 118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": None, "corrects_row": None, "orig_posting_date": None,
			},
		]
		line_info = {
			"tax_status": "estimated", "source": "erp_tax_rule",
			"inclusive": 1, "effective_rate": 18.0, "is_levy_conduit": 0,
		}
		bd_chain = {
			"as_of_date": "2026-12-18", "rates_include_tax": 1, "room_levy_taxable": 0,
			"lines": {"C1": line_info, "C2": line_info, "C3": line_info},
		}
		res_chain = mod.resolve_charge_lines(chained_rows, bd_chain, places=0)
		rows_chain, _ = mod.aggregate_pms_sales_by_type(res_chain, [], places=0, breakdown=bd_chain)
		self.assertEqual((rows_chain[0]["net"], rows_chain[0]["vat"], rows_chain[0]["gross"]), (100000.0, 18000.0, 118000.0))

		# Mutual cycle: A <-> B
		cyclic_rows = [
			{
				"name": "A", "folio": "F-2", "room": "102", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": 118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": "B", "corrects_row": None, "orig_posting_date": "2026-12-18",
			},
			{
				"name": "B", "folio": "F-2", "room": "102", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": -118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": "A", "corrects_row": None, "orig_posting_date": "2026-12-18",
			},
		]
		bd_cycle = {
			"as_of_date": "2026-12-18", "rates_include_tax": 1, "room_levy_taxable": 0,
			"lines": {"A": line_info, "B": line_info},
		}
		res_cycle = mod.resolve_charge_lines(cyclic_rows, bd_cycle, places=0)
		rows_cycle, _ = mod.aggregate_pms_sales_by_type(res_cycle, [], places=0, breakdown=bd_cycle)
		self.assertEqual((rows_cycle[0]["net"], rows_cycle[0]["vat"], rows_cycle[0]["gross"]), (0.0, 0.0, 0.0))

	def test_multiline_tier1a_si_partial_missing_or_nonfinite_gross_fails_closed_whole_invoice(self):
		"""If any line of a multi-line Tier 1a Sales Invoice is incomplete or non-finite, the whole SI fails closed."""
		mod = self._mod()
		raw = [
			{
				"name": "SI-ROOM", "folio": "F-SI", "room": "101", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": 118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": None, "corrects_row": None, "orig_posting_date": None,
			},
			{
				"name": "SI-INC", "folio": "F-SI", "room": "101", "guest_name": "G",
				"posting_date": "2026-12-18", "charge_type": "Laundry", "type": "incidental",
				"amount": 59000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": None, "corrects_row": None, "orig_posting_date": None,
			},
		]
		# Case 1: second line missing posted_vat -> ENTIRE ACC-SINV-PARTIAL must fail closed (including SI-ROOM!)
		bd_missing = {
			"as_of_date": "2026-12-18", "rates_include_tax": 1, "room_levy_taxable": 0,
			"lines": {
				"SI-ROOM": {
					"tax_status": "posted", "source": "sales_invoice",
					"erp_document_type": "Sales Invoice", "erp_document": "ACC-SINV-PARTIAL",
					"inclusive": 1, "effective_rate": 18.0, "is_levy_conduit": 0,
					"posted_net": 100000, "posted_vat": 18000, "posted_gross": 118000,
				},
				"SI-INC": {
					"tax_status": "posted", "source": "sales_invoice",
					"erp_document_type": "Sales Invoice", "erp_document": "ACC-SINV-PARTIAL",
					"inclusive": 1, "effective_rate": 18.0, "is_levy_conduit": 0,
					"posted_net": 50000, "posted_vat": None, "posted_gross": 59000,
				},
			},
		}
		res_missing = mod.resolve_charge_lines(raw, bd_missing, places=0)
		self.assertEqual([r["tax_status"] for r in res_missing], ["unresolved", "unresolved"])
		self.assertTrue(all(r["net"] is None and r["vat"] is None for r in res_missing))

		# Case 2: explicitly provided non-finite posted_gross ("NaN") -> fails closed rather than falling back
		bd_nan_gross = {
			"as_of_date": "2026-12-18", "rates_include_tax": 1, "room_levy_taxable": 0,
			"lines": {
				"SI-ROOM": {
					"tax_status": "posted", "source": "sales_invoice",
					"erp_document_type": "Sales Invoice", "erp_document": "ACC-SINV-NAN",
					"inclusive": 1, "effective_rate": 18.0, "is_levy_conduit": 0,
					"posted_net": 100000, "posted_vat": 18000, "posted_gross": "NaN",
				},
			},
		}
		res_nan = mod.resolve_charge_lines(raw[:1], bd_nan_gross, places=0)
		self.assertEqual(res_nan[0]["tax_status"], "unresolved")
		self.assertIsNone(res_nan[0]["net"])
		self.assertIsNone(res_nan[0]["vat"])

	def test_standalone_pms_sales_by_type_does_not_append_closed_credit_notes(self):
		"""Standalone pms_sales_by_type preserves pre-PR behavior and does not append closed-bill credit_note rows."""
		folio_rows = [
			frappe._dict(
				type="room", net=100000.0, vat=18000.0, levy=0.0,
				discount=0.0, adjustment=0.0, gross=118000.0,
			)
		]

		fake_stand = types.SimpleNamespace(
			mode="standalone", net="fc.amount", vat="IFNULL(fc.gst_amount,0)", joins="", params={}
		)
		with (
			patch.object(erp_bridge, "is_bridge_active", return_value=False),
			patch.object(frappe.db, "sql", side_effect=_folio_lines_sql(folio_rows)),
			patch("kamra.ledger._currency_places", return_value=0),
			patch(
				"kamra.credit_note_basis.closed_bill_allowances",
				return_value=[{"source": "kamra", "document": "CN-1", "date": "2026-12-18", "net": -5000, "vat": -900}],
			) as mock_cn,
			patch("kamra.net_basis.for_property", return_value=fake_stand),
			patch("kamra.net_basis.STANDALONE", "standalone"),
		):
			rows, meta = audit_pack_details.pms_sales_by_type(
				"Standalone Prop", "2026-12-18", "2026-12-18", refs=[], return_meta=True
			)
		self.assertEqual([r["type"] for r in rows], ["room"])
		self.assertEqual(mock_cn.call_count, 0)
		self.assertEqual(meta["status"], "standalone")

	def test_folio_drilldown_is_bounded_and_handles_non_numeric_effective_rate(self):
		"""_folio_drilldown caps emitted folio rows cleanly and ignores non-numeric effective_rate."""
		mod = self._mod()
		raw = []
		lines = {}
		for idx in range(215):
			name = f"FC-{idx:04d}"
			raw.append({
				"name": name, "folio": f"FOLIO-{idx:04d}", "room": str(100 + idx), "guest_name": f"Guest {idx}",
				"posting_date": "2026-12-18", "charge_type": "Room", "type": "room",
				"amount": 118000, "is_allowance": 0, "is_rate_adjustment": 0,
				"reversal_of": None, "corrects_row": None, "orig_posting_date": None,
			})
			lines[name] = {
				"folio": f"FOLIO-{idx:04d}", "customer": "Walk-in", "tax_status": "posted",
				"source": "sales_invoice", "erp_document_type": "Sales Invoice",
				"erp_document": f"ACC-SINV-{idx:04d}", "inclusive": 1,
				"effective_rate": "bad-rate" if idx == 0 else 18.0,
				"is_levy_conduit": 0, "posted_net": 100000, "posted_vat": 18000, "posted_gross": 118000,
			}
		bd = {"as_of_date": "2026-12-18", "rates_include_tax": 1, "room_levy_taxable": 0, "lines": lines}
		resolved = mod.resolve_charge_lines(raw, bd, places=0)
		rows, _ = mod.aggregate_pms_sales_by_type(resolved, [], places=0, breakdown=bd, include_folios=True)
		self.assertEqual(len(rows), 1)
		self.assertEqual(len(rows[0]["folios"]), mod.MAX_FOLIO_DRILLDOWN_ROWS)
		self.assertTrue(rows[0]["folios_truncated"])
		self.assertEqual(rows[0]["folios_total_count"], 215)
		self.assertEqual(rows[0]["folios"][0]["effective_rates"], [])

	def test_empty_bridged_period_reports_no_activity_status(self):
		"""Empty bridged period emits status='no_activity' rather than misleading 'posted'."""
		rows, meta = self._mod().aggregate_pms_sales_by_type(
			[], [], places=0, breakdown={"as_of_date": "2026-12-18", "rates_include_tax": 1}
		)
		self.assertEqual(rows, [])
		self.assertEqual(meta["status"], "no_activity")

	def test_build_period_taxes_handles_missing_and_nonfinite_pos_tax_amount(self):
		"""_build_period_taxes tolerates POS entries missing tax_amount or carrying non-finite strings."""
		sales = [
			frappe._dict(
				type="room", tax_status="posted", net=100000.0, vat=18000.0,
				posted_net=100000.0, posted_vat=18000.0, estimated_net=0.0, estimated_vat=0.0,
				levy=0.0, gross=118000.0, unresolved_count=0, unresolved_gross=0.0,
			)
		]
		pos_taxes = [
			{"account": "VAT A"},
			{"account": "VAT B", "tax_amount": "NaN"},
			{"account": "VAT C", "tax_amount": 5000.0},
		]
		taxes = audit_report._build_period_taxes(sales, {"status": "posted"}, pos_taxes, places=0)
		self.assertEqual(taxes["vat_pos_total"], 5000.0)
		self.assertEqual(taxes["vat_total"], 23000.0)

	def test_pack_warnings_emits_kmr_na_tax_001_when_pms_sales_section_errored(self):
		"""If pms_sales_by_type raised inside build_pack, pack_warnings still surfaces KMR-NA-TAX-001."""
		pack = {
			"statistics": {"history_complete": True},
			"audit_report": {"periods": []},
			"room_charges": [],
			"billed_ahead_room_charges": [],
			"checked_out_settlements": [],
			"errors": {"pms_sales_by_type": "Bridge timeout"},
		}
		fake_nb = types.SimpleNamespace(mode="bridge_inclusive", warnings=[], rate=18.0)
		with (
			patch.object(frappe.db, "sql", return_value=[(0, 0)]),
			patch("kamra.net_basis.for_property", return_value=fake_nb),
			patch("kamra.net_basis.missing_si_warnings", return_value=[]),
			patch("kamra.audit_pack_details.getdate", return_value=types.SimpleNamespace(replace=lambda **kw: "2026-12-01")),
		):
			warnings = audit_pack_details.pack_warnings("Tankhill Inn By SEB", "2026-12-18", pack, 0)
		self.assertTrue(any(w.get("code") == "KMR-NA-TAX-001" for w in warnings), warnings)

	def test_pdf_tax_headers_not_double_escaped_and_kwd_3dp_decimal_footer(self):
		"""PDF Taxes & levies headers are escaped once (no &amp;amp;) and 3dp KWD formats to 3 decimals."""
		run = frappe._dict(name="AUDIT-KWD", property="Gulf Hotel", business_date="2026-12-18", status="Completed")
		pack = {
			"property_name": "Gulf Hotel",
			"business_date": "2026-12-18",
			"currency": "KWD",
			"tax_determination": {"version": 2, "status": "posted", "room_levy_taxable": 0},
			"pms_sales_by_type": [
				{"type": "room", "tax_status": "posted", "net": 10.125, "vat": 0.506, "levy": 0.0, "gross": 10.631},
				{"type": "incidental", "tax_status": "posted", "net": 0.2, "vat": 0.1, "levy": 0.0, "gross": 0.3},
			],
			"audit_report": {
				"periods": [
					{
						"label": "Day & MTD",
						"taxes": {
							"status": "posted",
							"vat_pms": 0.606,
							"vat_pms_posted": 0.606,
							"vat_pms_estimated": 0.0,
							"vat_pos_total": 0.0,
							"vat_total": 0.606,
							"levy": 0.0,
						},
					}
				]
			},
		}
		html = night_audit._render_audit_pack_pdf_html("AUDIT-KWD", run, pack, "landscape")
		self.assertIn("Day &amp; MTD", html)
		self.assertNotIn("Day &amp;amp; MTD", html)
		self.assertIn("KWD 10.325", html)
		self.assertIn("KWD 0.606", html)
		self.assertIn("KWD 10.931", html)


if __name__ == "__main__":
	unittest.main()
