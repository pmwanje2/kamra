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

	frappe_mod.__path__ = []
	frappe_mod.utils = utils_mod
	frappe_mod.core = core_mod
	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod
	sys.modules["frappe.utils.pdf"] = pdf_mod
	sys.modules["frappe.core"] = core_mod
	sys.modules["frappe.core.doctype"] = doctype_mod
	sys.modules["frappe.core.doctype.user_permission"] = up_pkg
	sys.modules["frappe.core.doctype.user_permission.user_permission"] = up_mod
	return (
		"frappe",
		"frappe.utils",
		"frappe.utils.pdf",
		"frappe.core",
		"frappe.core.doctype",
		"frappe.core.doctype.user_permission",
		"frappe.core.doctype.user_permission.user_permission",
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
		self.assertEqual(found.default, "landscape")
		self.assertEqual(found.options, ("landscape", "auto", "portrait"))

	def test_night_audit_pack_returns_property_default_print_orientation(self):
		pack = self._sample_pack()
		with (
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="landscape"),
		):
			resp = night_audit.night_audit_pack("AUDIT-2026-12-17-THI")
			self.assertEqual(resp["default_print_orientation"], "landscape")

		with (
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(pack)),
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
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(pack)),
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
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			patch("kamra.settings.get_setting", return_value="landscape"),
			patch("frappe.utils.pdf.get_pdf", side_effect=fake_get_pdf),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI", orientation="portrait")

		self.assertEqual((captured["options"] or {}).get("orientation"), "Portrait")
		self.assertRegex(captured["html"], r"@page\s*\{[^}]*\bsize\s*:\s*A4\s+portrait\b")

		with (
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(pack)),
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
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(pack)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=False),
			patch("kamra.settings.get_setting", return_value="landscape"),
			patch("frappe.utils.pdf.get_pdf", side_effect=fake_get_pdf),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI")

		self.assertNotIn("1,450,000", captured["html"])
		self.assertNotIn("290,000", captured["html"])
		self.assertIn("Jane &lt;Doe&gt;", captured["html"])

	def test_download_audit_pack_pdf_rejects_missing_pack(self):
		with (
			patch("frappe.db.exists", return_value=True),
			patch("frappe.db.get_value", return_value=self._sample_run(None)),
			patch("kamra.crs.assert_property_access"),
			patch("kamra.dashboards.sees_figures", return_value=True),
			self.assertRaises(frappe.ValidationError),
		):
			night_audit.download_audit_pack_pdf("AUDIT-2026-12-17-THI")


if __name__ == "__main__":
	unittest.main()
