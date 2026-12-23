"""RED->GREEN tests for Kamra Night Audit Pack server-side A4 Landscape PDF,
default_audit_print_orientation property setting, and Uganda Local Hotel Tax defaults."""

from __future__ import annotations

import ast
import html as html_lib
import importlib
import json
import re
import sys
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

KAMRA = Path(__file__).resolve().parents[1]


def _install_frappe_stub():
	"""Install a minimal frappe stub when running siteless outside bench."""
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

	class _ValidationError(Exception):
		pass

	class _DoesNotExistError(Exception):
		pass

	class _PermissionError(Exception):
		pass

	frappe_mod = types.ModuleType("frappe")
	frappe_mod._dict = _Dict
	frappe_mod._ = lambda text, *args, **kwargs: text
	frappe_mod.ValidationError = _ValidationError
	frappe_mod.DoesNotExistError = _DoesNotExistError
	frappe_mod.PermissionError = _PermissionError

	def _throw(msg, exc=None, title=None):
		raise (exc or _ValidationError)(msg)

	frappe_mod.throw = _throw
	frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn) if not a or not callable(a[0]) else a[0]
	frappe_mod.local = types.SimpleNamespace(db=None, response={}, lang="en")
	frappe_mod.conf = {}
	frappe_mod.session = types.SimpleNamespace(user="auditor@example.com")
	frappe_mod.flags = types.SimpleNamespace(in_import=False)
	frappe_mod.db = types.SimpleNamespace(
		exists=lambda *a, **kw: True,
		get_value=lambda *a, **kw: None,
		get_single_value=lambda *a, **kw: None,
		table_exists=lambda *a, **kw: False,
		has_column=lambda *a, **kw: False,
		sql=lambda *a, **kw: [],
	)
	frappe_mod.get_hooks = lambda *a, **kw: {}
	frappe_mod.get_meta = lambda *a, **kw: types.SimpleNamespace(has_field=lambda *_: True)
	frappe_mod.get_roles = lambda *a, **kw: ["Finance"]
	frappe_mod.get_all = lambda *a, **kw: []
	frappe_mod.get_cached_doc = lambda *a, **kw: _Dict()
	frappe_mod.get_cached_value = lambda *a, **kw: None
	frappe_mod.as_json = lambda obj, **kw: json.dumps(obj, default=str)

	utils_mod = types.ModuleType("frappe.utils")
	utils_mod.escape_html = lambda s: html_lib.escape(str(s), quote=True)
	utils_mod.flt = lambda v, p=None: round(float(v or 0), p) if p is not None else float(v or 0)
	utils_mod.cint = lambda v: int(float(v or 0))
	utils_mod.cstr = lambda v: "" if v is None else str(v)
	utils_mod.getdate = lambda v=None: str(v or "2026-12-18")[:10]
	utils_mod.add_days = lambda d, n: str(d)
	utils_mod.add_years = lambda d, n: str(d)
	utils_mod.add_months = lambda d, n: str(d)
	utils_mod.add_to_date = lambda d, **kw: str(d)
	utils_mod.date_diff = lambda a, b: 0
	utils_mod.nowdate = lambda: "2026-12-18"
	utils_mod.now_datetime = lambda: "2026-12-18 12:00:00"
	utils_mod.get_datetime = lambda v=None: str(v or "2026-12-18 12:00:00")
	utils_mod.get_time = lambda v=None: str(v or "00:00:00")
	utils_mod.today = lambda: "2026-12-18"
	utils_mod.time_diff_in_seconds = lambda a, b: 0.0
	utils_mod.strip_html = lambda s: re.sub(r"<[^>]+>", "", str(s or ""))
	frappe_mod.logger = lambda *a, **kw: types.SimpleNamespace(
		info=lambda *x, **k: None, warning=lambda *x, **k: None, error=lambda *x, **k: None
	)
	frappe_mod.cache = lambda: types.SimpleNamespace(
		get_value=lambda *a, **kw: None, set_value=lambda *a, **kw: None, delete_value=lambda *a, **kw: None
	)
	frappe_mod.log_error = lambda *a, **kw: None
	frappe_mod.parse_json = lambda s: json.loads(s) if isinstance(s, str) else s

	pdf_mod = types.ModuleType("frappe.utils.pdf")
	pdf_mod.get_pdf = lambda html, options=None: b"%PDF-1.4 stub"

	core_mod = types.ModuleType("frappe.core")
	doctype_mod = types.ModuleType("frappe.core.doctype")
	up_pkg = types.ModuleType("frappe.core.doctype.user_permission")
	up_mod = types.ModuleType("frappe.core.doctype.user_permission.user_permission")
	up_mod.get_user_permissions = lambda *a, **kw: {}

	model_mod = types.ModuleType("frappe.model")
	doc_mod = types.ModuleType("frappe.model.document")

	class _Document:
		def _set_defaults(self):
			if hasattr(super(), "_set_defaults"):
				super()._set_defaults()

	doc_mod.Document = _Document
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


_PRE_EXISTING_KAMRA = {k for k in sys.modules if k == "kamra" or k.startswith("kamra.")}
_INSTALLED = _install_frappe_stub()


def tearDownModule():
	if _INSTALLED:
		for key in _INSTALLED:
			sys.modules.pop(key, None)
		kamra_pkg = sys.modules.get("kamra")
		for key in list(sys.modules):
			if key.startswith("kamra.") and key not in _PRE_EXISTING_KAMRA and not key.startswith("kamra.tests"):
				sys.modules.pop(key, None)
				sub = key.split(".", 2)[1]
				if kamra_pkg is not None and hasattr(kamra_pkg, sub):
					delattr(kamra_pkg, sub)

import frappe  # noqa: E402
from kamra import crs, dashboards, erp_bridge, hooks, localization, night_audit, settings  # noqa: E402
from kamra.localization import uganda  # noqa: E402


@contextmanager
def _saved_run(run):
	"""Serve one saved Night Audit Run and leave every other lookup alone.

	On a bench the role check also loads DocType metadata through `frappe.db`."""
	real_exists, real_get_value = frappe.db.exists, frappe.db.get_value

	def exists(doctype, *args, **kwargs):
		return True if doctype == "Night Audit Run" else real_exists(doctype, *args, **kwargs)

	def get_value(doctype, *args, **kwargs):
		return run if doctype == "Night Audit Run" else real_get_value(doctype, *args, **kwargs)

	with patch("frappe.db.exists", side_effect=exists), patch("frappe.db.get_value", side_effect=get_value):
		yield


class TestUgandaLocalHotelTaxDefaults(unittest.TestCase):
	def test_uganda_pack_declares_inclusive_non_taxable_2000_lht(self):
		self.assertEqual(getattr(uganda, "DEFAULT_ROOM_LEVY_PER_NIGHT", None), 2000.0)
		defaults = getattr(uganda, "SETTING_DEFAULTS", {})
		self.assertEqual(defaults.get("room_levy_taxable"), 0)
		self.assertEqual(defaults.get("room_levy_inclusive"), 1)

	def test_standalone_uganda_property_defaults_include_2000_inclusive_lht(self):
		with (
			patch.object(erp_bridge, "get_bridge_script", return_value=None),
			patch("frappe.get_hooks", return_value=hooks.kamra_localization),
			patch("frappe.db.exists", return_value=True),
			patch("frappe.get_meta") as get_meta,
		):
			get_meta.return_value.has_field.return_value = True
			defaults = localization.property_country_defaults("Uganda")
			self.assertEqual(defaults["room_levy_label"], "Local Hotel Tax")
			self.assertEqual(defaults["room_levy_per_night"], 2000.0)
			self.assertEqual(defaults["room_levy_taxable"], 0)
			self.assertEqual(defaults["room_levy_inclusive"], 1)

	def test_bridge_uganda_property_defaults_keep_lht_inclusive_and_defer_rate_to_erp_mapping(self):
		with (
			patch.object(erp_bridge, "get_bridge_script", return_value=Mock()),
			patch("frappe.get_hooks", return_value=hooks.kamra_localization),
			patch("frappe.db.exists", return_value=True),
			patch("frappe.get_meta") as get_meta,
		):
			get_meta.return_value.has_field.return_value = True
			defaults = localization.property_country_defaults("Uganda")
			self.assertEqual(defaults["room_levy_label"], "Local Hotel Tax")
			self.assertEqual(defaults["room_levy_taxable"], 0)
			self.assertEqual(defaults["room_levy_inclusive"], 1)
			# Bridge sites must not auto-populate >0 room_levy_per_night before
			# ERPNext Transaction Code 1310 -> Liability Item Default is seeded (TAX-CODE-002).
			self.assertNotIn("room_levy_per_night", defaults)


class TestAuditPackLandscapeSettingAndPdf(unittest.TestCase):
	def _sample_pack(self) -> dict:
		return {
			"version": 3,
			"property": "Tankhill Inn By SEB",
			"property_name": "Tankhill Inn <By SEB>",
			"business_date": "2026-12-17",
			"currency": "UGX",
			"currency_symbol": "UGX ",
			"generated_at": "2026-12-18 03:00:00",
			"generated_by": "Administrator",
			"statistics": {
				"occupancy_pct": 64.5,
				"adr": 290000,
				"revpar": 187050,
				"total_revenue": 1450000,
			},
			"manager_flash": {
				"today": {"rooms_sold": 5, "occupancy_pct": 64.5, "adr": 290000, "revpar": 187050, "total_revenue": 1450000},
				"collections": {"grand_total": 950000, "modes": [{"mode": "Cash", "amount": 950000}]},
			},
			"audit_report": {
				"periods": [
					{
						"label": "Day",
						"usali_departments": [
							{"department": "Rooms", "net": 1200000, "tax": 216000, "gross": 1416000},
						],
						"ledger_continuity": [
							{"ledger": "Guest ledger", "opening": 100000, "debits": 500000, "credits": 450000, "closing": 150000},
						],
					}
				]
			},
			"gl_control_tieout": {
				"status": "balanced",
				"total_variance": 0,
				"currency": "UGX",
			},
			"no_shows": [{"reservation": "RES-1", "guest_name": "Jane <Doe>", "room_type": "Deluxe"}],
			"exceptions": [{"kind": "Late arrival", "detail": "Held <script>alert(1)</script>"}],
		}

	def _sample_run(self, pack: dict | None) -> dict:
		return frappe._dict(
			name="AUDIT-2026-12-17-THI",
			property="Tankhill Inn By SEB",
			business_date="2026-12-17",
			status="Completed",
			room_charges_posted=5,
			amount_posted=1450000,
			no_shows_flagged=1,
			late_arrivals_held=1,
			no_show_fees_waived=0,
			folios_opened=2,
			run_trigger="Manual",
			run_by="paul@example.com",
			exceptions="[]",
			auditor_notes="Clean night <ok>",
			report_pack=json.dumps(pack) if pack is not None else None,
			creation="2026-12-18 03:00:00",
		)

	def test_settings_registry_exposes_default_audit_print_orientation_landscape(self):
		found = None
		for mod in settings.MODULES:
			for sec in mod.sections:
				if sec.id == "nightaudit":
					for item in sec.settings:
						if item.key == "default_audit_print_orientation":
							found = item
		self.assertIsNotNone(found, "default_audit_print_orientation must be registered in nightaudit settings")
		self.assertEqual(found.type, "select")
		self.assertEqual(found.default, "Landscape")
		self.assertEqual(found.options, ("Landscape", "Auto", "Portrait"))

	def test_night_audit_pack_returns_property_default_print_orientation(self):
		pack = self._sample_pack()
		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="landscape"),
		):
			resp = night_audit.night_audit_pack("AUDIT-2026-12-17-THI")
			self.assertEqual(resp["default_print_orientation"], "landscape")

		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="portrait"),
		):
			resp = night_audit.night_audit_pack("AUDIT-2026-12-17-THI")
			self.assertEqual(resp["default_print_orientation"], "portrait")

	def test_download_audit_pack_pdf_defaults_to_a4_landscape_escapes_html_and_streams_pdf(self):
		self.assertTrue(hasattr(night_audit, "download_audit_pack_pdf"))
		pack = self._sample_pack()
		captured: dict = {}

		def fake_get_pdf(html_doc, options=None):
			captured["html"] = html_doc
			captured["options"] = options
			return b"%PDF-1.4 audit-pack"

		frappe.local.response = {}
		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="landscape"),
			patch("frappe.utils.pdf.get_pdf", side_effect=fake_get_pdf),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI")

		self.assertEqual(frappe.local.response.get("type"), "download")
		self.assertEqual(frappe.local.response.get("filename"), "AUDIT-2026-12-17-THI.pdf")
		self.assertEqual(frappe.local.response.get("filecontent"), b"%PDF-1.4 audit-pack")
		self.assertEqual((captured["options"] or {}).get("orientation"), "Landscape")
		self.assertEqual((captured["options"] or {}).get("page-size"), "A4")
		self.assertRegex(captured["html"], r"@page\s*\{[^}]*\bsize\s*:\s*A4\s+landscape\b")
		# Escaped HTML prevents injection
		self.assertIn("Tankhill Inn &lt;By SEB&gt;", captured["html"])
		self.assertNotIn("<script>alert(1)</script>", captured["html"])
		self.assertIn("1,450,000", captured["html"])

	def test_download_audit_pack_pdf_honors_portrait_override_and_rejects_invalid_orientation(self):
		pack = self._sample_pack()
		captured: dict = {}

		def fake_get_pdf(html_doc, options=None):
			captured["html"] = html_doc
			captured["options"] = options
			return b"%PDF-1.4 portrait"

		frappe.local.response = {}
		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="landscape"),
			patch("frappe.utils.pdf.get_pdf", side_effect=fake_get_pdf),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI", orientation="portrait")

		self.assertEqual((captured["options"] or {}).get("orientation"), "Portrait")
		self.assertRegex(captured["html"], r"@page\s*\{[^}]*\bsize\s*:\s*A4\s+portrait\b")

		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			self.assertRaises(frappe.ValidationError),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI", orientation="diagonal")

	def test_download_audit_pack_pdf_strips_financial_figures_for_front_desk_role(self):
		pack = self._sample_pack()
		captured: dict = {}

		def fake_get_pdf(html_doc, options=None):
			captured["html"] = html_doc
			captured["options"] = options
			return b"%PDF-1.4 desk"

		frappe.local.response = {}
		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=False),
			patch("kamra.settings.get_setting", return_value="landscape"),
			patch("frappe.utils.pdf.get_pdf", side_effect=fake_get_pdf),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI")

		self.assertNotIn("1,450,000", captured["html"])
		self.assertNotIn("290,000", captured["html"])
		self.assertIn("Jane &lt;Doe&gt;", captured["html"])

	def test_r2_p1_server_pdf_uses_real_pack_keys_and_renders_core_sections_plus_desk_sections(self):
		# Real build_pack / audit_report / reports shapes (NOT synthetic amount/debits/credits):
		real_pack = {
			"version": 3,
			"property": "Tankhill Inn By SEB",
			"property_name": "Tankhill Inn By SEB",
			"business_date": "2026-12-17",
			"currency": "UGX",
			"statistics": {"occupancy_pct": "<script>x</script>", "adr": 310000, "revpar": 210000, "total_revenue": 2250000},
			"manager_flash": {
				"today": {"occupancy_pct": "<script>x</script>", "adr": 310000, "revpar": 210000, "total_revenue": 2250000},
				"collections": {
					"grand_total": 2415000,
					"modes": [{"mode": "Mobile Money", "front_desk": 2165000, "outlets": 250000, "total": 2415000, "txns": 3}],
				},
			},
			"audit_report": {
				"periods": [
					{
						"label": "Day",
						"ledger_continuity": [
							{
								"ledger": "Guest",
								"opening": 100000,
								"closing": 150000,
								"components": [{"key": "room", "amount": 50000}],
								"unexplained": 0,
								"status": "Balanced",
							}
						],
						"outlet_reconciliation": [{"outlet": "Grill Room", "pos_total": 250000, "folio_total": 250000, "variance": 0}],
					}
				]
			},
			"room_charges": [{"room": "106", "guest_name": "Daniel Kaze", "net": 313204, "tax": 56377, "levy": 2000, "gross": 371581}],
			"checked_out_settlements": [{"name": "FOLIO-2026-02556", "room": "107", "guest_name": "David Okello", "payment": 2165000, "balance": 0}],
			"pos_audit": {
				"outlets": [{"name": "Grill Room", "total": 211864, "tax": 38136, "gross_total": 250000}],
				"payments_by_mode": [{"outlet": "Grill Room", "mode": "Cash", "amount": 250000}],
				"room_postings": [{"folio": "FOLIO-2026-01403", "room": "106", "amount": 38000, "reference": "THI00006"}],
				"mismatches": [{"detail": "No outlet variance"}],
			},
			"cashier_sessions": [{"cashier_id": "Grace", "outlet": "Front Desk", "status": "Closed", "opening_float": 0, "expected_cash": 100000, "counted_cash": 100000, "variance": 0}],
			"departmental_reconciliation": {"status": "Balanced", "lhs": 2415000, "rhs": 2415000, "variance": 0},
			"gl_control_tieout": {
				"status": "out_of_balance",
				"total_variance": 5000,
				"currency": "UGX",
				"controls": [{"label": "Guest Ledger", "pms_balance": 150000, "gl_balance": 145000, "variance": 5000}],
				"unmatched_vouchers": [{"voucher_type": "Journal Entry", "voucher_no": "ACC-JV-2026-001", "amount": 5000, "reason": "manual_posting"}],
			},
			"receipt_detail": {"receipts": [{"receipt": "FP-2026-00912", "folio": "FOLIO-2026-02556", "mode": "Mobile Money", "home_amount": 2165000}]},
			"pms_sales_by_type": [{"type": "room", "net": 1906779, "vat": 343221, "levy": 10000, "gross": 2260000}],
			"room_status": {"occupied": 5, "vacant": 7, "out_of_order": 0},
			"journal": {
				"business_date": "2026-12-17",
				"lines": [
					{"date": "2026-12-17", "time": "14:22", "room": "107", "guest_name": "David Okello", "folio": "FOLIO-2026-02556", "transaction_code": "9000", "cashier": "Grace", "amount": 2165000}
				],
			},
			"prechecks": [{"key": "open_tills", "title": "Open outlet tills", "severity": "ok", "count": 0}],
		}
		html = night_audit._render_audit_pack_pdf_html("AUDIT-2026-12-17-THI", {"status": "Completed"}, real_pack, "landscape")
		# Real collection total (not 'amount' -> '—'), ledger continuity unexplained/status, and XSS escaped occupancy_pct
		self.assertIn("2,415,000", html)
		self.assertIn("2,165,000", html)
		self.assertIn("Balanced", html)
		self.assertNotIn("<script>x</script>", html)
		self.assertIn("&lt;script&gt;x&lt;/script&gt;", html)
		# Core sections rendered
		for needle in (
			"Daniel Kaze",
			"FOLIO-2026-02556",
			"Grill Room",
			"THI00006",
			"ACC-JV-2026-001",
			"FP-2026-00912",
			"Open outlet tills",
			"Grace",
		):
			self.assertIn(needle, html, f"Expected real pack content {needle!r} in server PDF HTML")
		# wkhtmltopdf-compatible print CSS
		self.assertIn("page-break-inside:avoid", html)
		self.assertNotIn("display:flex;flex-wrap:wrap;gap:8px", html)

		# Front Desk (figures_hidden=True): operational sections (prechecks, cashier_sessions, journal) preserved; financial figures stripped
		with patch("kamra.dashboards.sees_figures", return_value=False):
			desk_pack = night_audit._strip_figures(real_pack)
		desk_html = night_audit._render_audit_pack_pdf_html("AUDIT-2026-12-17-THI", {"status": "Completed"}, desk_pack, "landscape")
		self.assertIn("Open outlet tills", desk_html)
		self.assertIn("Grace", desk_html)
		self.assertNotIn("2,415,000", desk_html)
		self.assertNotIn("Daniel Kaze", desk_html)

	def test_r3_p1_real_build_pack_field_shapes_render_zero_em_dashes_or_dict_reprs(self):
		# Exact 100% authentic runtime schemas produced by build_pack(), audit_pack_details.py,
		# manager_period.outlet_reconciliation(), _revenue_centres(), journal_by_cashier(),
		# and _verified_gl_controls() — zero synthetic aliases (no pms_balance, amount, gross,
		# levy, pos_total, folio_total, counted, variance, detail, or list revenue_centres).
		pack = {
			"version": 3,
			"property": "Tankhill Inn By SEB",
			"property_name": "Tankhill Inn By SEB",
			"business_date": "2026-12-17",
			"currency": "UGX",
			"manager_flash": {
				"today": {"occupancy_pct": 72.0, "adr": 320000, "revpar": 230400, "total_revenue": 1920000},
				"collections": {
					"grand_total": 1500000,
					"modes": [{"mode": "Cash", "front_desk": 1200000, "outlets": 300000, "total": 1500000, "txns": 4}],
				},
			},
			"audit_report": {
				"periods": [
					{
						"label": "Day",
						# Real manager_period.outlet_reconciliation() shape
						"outlet_reconciliation": [
							{
								"outlet": "Grill Room",
								"gross": 412000,
								"allowance": -12000,
								"direct_tenders": 240000,
								"room_postings": 145000,
								"house_postings": 10000,
								"difference": 5000,
								"status": "Out of Balance",
							}
						],
					}
				]
			},
			# Real audit_pack_details.room_charges() shape (no gross, no levy)
			"room_charges": [
				{
					"stay_date": "2026-12-17",
					"room": "106",
					"guest_name": "Daniel Kaze",
					"folio": "FOLIO-2026-01403",
					"posted_rate": 380000,
					"adjustment": -20000,
					"net": 305085,
					"tax": 54915,
					"total": 360000,
					"billed_today": 360000,
				}
			],
			# Real audit_pack_details.room_charges(billed_ahead=True) shape
			"billed_ahead_room_charges": [
				{
					"stay_date": "2026-12-19",
					"room": "108",
					"guest_name": "Sarah Namono",
					"folio": "FOLIO-2026-01999",
					"posted_rate": 425000,
					"adjustment": 0,
					"net": 360169,
					"tax": 64831,
					"total": 425000,
					"billed_today": 425000,
				}
			],
			# Real _revenue_centres() dict shape (day + mtd -> outlets)
			"revenue_centres": {
				"day": {
					"outlets": [
						{"outlet": "OUT-GRILL", "name": "Grill Room", "total": 338983, "tax": 61017, "gross_total": 400000}
					]
				},
				"mtd": {
					"outlets": [
						{"outlet": "OUT-GRILL", "name": "Grill Room", "total": 5084746, "tax": 915254, "gross_total": 6000000}
					]
				},
			},
			# Real audit_pack_details.pos_audit() shape (native bill_no/total, structured mismatches, till direct_tenders/difference)
			"pos_audit": {
				"till_reconciliation": [
					{
						"outlet": "Grill Room",
						"mode": "Cash",
						"direct_tenders": 240000,
						"expected": 235000,
						"difference": 5000,
					}
				],
				"room_postings": [
					{
						"bill_no": "POS-BILL-771",
						"order": "POS-BILL-771",
						"folio": "FOLIO-2026-01403",
						"room": "106",
						"total": 145000,
					}
				],
				"mismatches": [
					{
						"reference": "POS-BILL-771",
						"outlet": "Grill Room",
						"folio": "FOLIO-2026-01403",
						"reason": "folio_mismatch",
						"difference": 5000,
					}
				],
			},
			# Real _verified_gl_controls() shape (subledger_balance, no pms_balance)
			"gl_control_tieout": {
				"status": "out_of_balance",
				"total_variance": 7500,
				"currency": "UGX",
				"controls": [
					{
						"label": "Guest Ledger",
						"subledger_balance": 987500,
						"gl_balance": 980000,
						"variance": 7500,
					}
				],
			},
			# Real journal_by_cashier() shape (debit/credit, no amount/total)
			"journal": {
				"business_date": "2026-12-17",
				"lines": [
					{
						"date": "2026-12-17",
						"time": "21:15",
						"room": "106",
						"guest_name": "Daniel Kaze",
						"folio": "FOLIO-2026-01403",
						"ledger": "Guest",
						"transaction_code": "1000",
						"cashier": "Grace",
						"debit": 360000,
						"credit": 0,
					},
					{
						"date": "2026-12-17",
						"time": "21:20",
						"room": "106",
						"guest_name": "Daniel Kaze",
						"folio": "FOLIO-2026-01403",
						"ledger": "Guest",
						"transaction_code": "9000",
						"cashier": "Grace",
						"debit": 0,
						"credit": 240000,
					},
				],
			},
		}
		html = night_audit._render_audit_pack_pdf_html("AUDIT-2026-12-17-THI", {"status": "Completed"}, pack, "landscape")
		# 1. GL control subledger_balance rendered (not em-dash)
		self.assertIn("987,500", html)
		# 2. Journal debit & credit rendered (not em-dash)
		self.assertIn('<th class="num">Debit</th>', html)
		self.assertIn('<th class="num">Credit</th>', html)
		self.assertIn("360,000", html)
		self.assertIn("240,000", html)
		# 3. Room charges & billed-ahead totals/posted_rate/adjustment/billed_today rendered
		self.assertIn("380,000", html)
		self.assertIn("-20,000", html)
		self.assertIn("425,000", html)
		self.assertIn("Sarah Namono", html)
		# 4. Revenue centres dict (Day + MTD outlets) rendered
		self.assertIn("Revenue centres — Day", html)
		self.assertIn("Revenue centres — MTD", html)
		self.assertIn("338,983", html)
		self.assertIn("400,000", html)
		self.assertIn("5,084,746", html)
		self.assertIn("6,000,000", html)
		# 5. Outlet reconciliation real fields rendered (gross, allowance, direct_tenders, room_postings, house_postings, difference, status)
		self.assertIn("412,000", html)
		self.assertIn("-12,000", html)
		self.assertIn("145,000", html)
		self.assertIn("10,000", html)
		self.assertIn("Out of Balance", html)
		# 6. Till reconciliation real fields (mode, direct_tenders, expected, difference)
		self.assertIn("235,000", html)
		# 7. POS room_postings (bill_no + total) and structured mismatches (zero Python dict repr!)
		self.assertIn("POS-BILL-771", html)
		self.assertIn("folio_mismatch", html)
		self.assertNotIn("&#x27;reference&#x27;", html)
		self.assertNotIn("{'reference'", html)
		# Zero em-dashes anywhere in these populated tables!
		self.assertNotIn(">—<", html)

	def test_r2_p1_uganda_property_insert_not_masked_by_property_json_schema_defaults(self):
		# Simulate real Frappe ORM insert where super()._set_defaults() populates
		# property.json defaults (room_levy_per_night=0, room_levy_taxable=1, room_levy_inclusive=0)
		# BEFORE before_insert() calls fill_property_defaults(self).
		from kamra.kamra.doctype.property.property import Property

		class _DocBase:
			def __init__(self, data):
				self.__dict__.update(data)

			def get(self, key, default=None):
				return self.__dict__.get(key, default)

			def set(self, key, value):
				self.__dict__[key] = value

		def _schema_defaults(doc):
			# Exact defaults from kamra/kamra/doctype/property/property.json
			for k, v in (
				("currency", "INR"),
				("room_levy_per_night", 0.0),
				("room_levy_taxable", 1),
				("room_levy_inclusive", 0),
			):
				if doc.get(k) in (None, ""):
					doc.set(k, v)

		# _DocBase comes first so the double needs no DocType, with or without a site.
		class _TestProperty(_DocBase, Property):
			pass

		with (
			patch.object(Property.__base__, "_set_defaults", _schema_defaults),
			patch.object(erp_bridge, "get_bridge_script", return_value=None),
			patch("frappe.get_hooks", return_value=hooks.kamra_localization),
			patch("frappe.db.exists", return_value=True),
			patch("frappe.get_meta") as get_meta,
		):
			get_meta.return_value.has_field.return_value = True

			# 1. Fresh Uganda property without explicit levy args -> Uganda defaults win!
			ug = _TestProperty({"country": "Uganda", "currency": None})
			ug._set_defaults()
			ug.before_insert()
			self.assertEqual(ug.get("currency"), "UGX")
			self.assertEqual(ug.get("room_levy_per_night"), 2000.0)
			self.assertEqual(ug.get("room_levy_taxable"), 0)
			self.assertEqual(ug.get("room_levy_inclusive"), 1)

			# 2. Explicit operator override on Uganda property -> caller value wins!
			ug_explicit = _TestProperty({
				"country": "Uganda",
				"currency": "USD",
				"room_levy_per_night": 0,
				"room_levy_inclusive": 0,
			})
			ug_explicit._set_defaults()
			ug_explicit.before_insert()
			self.assertEqual(ug_explicit.get("currency"), "USD")
			self.assertEqual(ug_explicit.get("room_levy_per_night"), 0)
			self.assertEqual(ug_explicit.get("room_levy_inclusive"), 0)
			self.assertEqual(ug_explicit.get("room_levy_taxable"), 0)

			# 3. Non-Uganda property (e.g. Kenya) -> neutral schema defaults preserved!
			ke = _TestProperty({"country": "Kenya", "currency": None})
			ke._set_defaults()
			ke.before_insert()
			self.assertEqual(ke.get("room_levy_per_night"), 0.0)
			self.assertEqual(ke.get("room_levy_taxable"), 1)
			self.assertEqual(ke.get("room_levy_inclusive"), 0)

	def test_r2_p3_dots_only_audit_name_sanitizes_to_safe_fallback_filename(self):
		pack = self._sample_pack()
		frappe.local.response = {}
		with (
			_saved_run(self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="landscape"),
			patch("frappe.utils.pdf.get_pdf", return_value=b"%PDF-1.4"),
		):
			night_audit.download_audit_pack_pdf("...")
		self.assertEqual(frappe.local.response.get("filename"), "night-audit-pack.pdf")

	def test_download_audit_pack_pdf_rejects_missing_pack(self):
		with (
			_saved_run(self._sample_run(None)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			self.assertRaises(frappe.ValidationError),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI")


if __name__ == "__main__":
	unittest.main()
