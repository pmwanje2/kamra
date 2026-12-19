"""RED -> GREEN tests for Kamra PR K-FIGURES-1:
P0 net-of-VAT parity on KMR-TAX-001 bridge sites + Night Audit Pack integrity.

Covers §7.2-§7.8 of the K-FIGURES-1 specification:
- kamra.net_basis: STANDALONE (byte-identical SQL), BRIDGE_INCLUSIVE (SI line ratio ->
  SI folio ratio -> open-folio flat rate), BRIDGE_EXCLUSIVE, BRIDGE_UNDETERMINED
  (KMR-NET-001), cancelled/missing SI fallback (KMR-NET-002), and 24h viewer-independent
  frappe.cache caching.
- All 12 converted read sites (§7.3): revenue_basis._category_postings, audit_report
  (_folio, _department_tree with EARNED tax, _local_outlets), audit_pack_details
  (room_charges, checked_out_settlements, pms_sales_by_type), reports._projected_room_revenue,
  rooms (_posted_room_revenue, _compute_insights), books (_revenue, tax_collected),
  night_audit._local_room_postings, custom_reports._fetch_contribution.
- Tankhill acceptance figures: FOLIO-2026-02556 (1,694,915 + 305,085 + 165,000 = 2,165,000)
  and FOLIO-2026-02785 (211,864 + 38,136 = 250,000), checked-out folio identity + KMR-COF-001.
- pms_sales_by_type earned filter, TC 8900 exclusion, and new 'allowance' type.
- audit_report._period collections via collection_basis.collections + _legacy_collection_shape
  (keys read by consumers: modes, transfers, grand_total, outlet_warning, date, source,
  opening_receipts, by_tender_currency; classless ERP modes counted as other with warning).
- room_charges Rate Adjustment inclusion, posting_variance = posted_rate + adjustment - booked_rate,
  net & tax columns, TC 8900 / TC 9100 exclusion.
- accounting.export_invoices sales_invoice fallback (meta-guarded), SI totals, and currency precision.
- api._apply_accounting_invoice_taxes additive outlet_transfers_total & outlet_transfers_vat_included.
- Gross guest-ledger & control_tieout invariance (T23).
"""

from __future__ import annotations

import ast
import csv
import json
import re
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


class TestNetBasisSiteless(unittest.TestCase):
	"""Siteless contract checks for K-FIGURES-1 (runnable without a Frappe site)."""

	def test_ci_module_manifest_registers_net_basis(self):
		manifest = KAMRA / "tests" / "ci_modules.d" / "14-kf1-net-basis.txt"
		self.assertTrue(manifest.is_file(), "14-kf1-net-basis.txt must exist")
		lines = [ln.partition("#")[0].strip() for ln in manifest.read_text(encoding="utf-8").splitlines()]
		self.assertIn("test_net_basis", [ln for ln in lines if ln])

	def test_net_basis_module_exports_contract(self):
		from kamra import net_basis

		self.assertEqual(net_basis.STANDALONE, "standalone")
		self.assertEqual(net_basis.BRIDGE_INCLUSIVE, "bridge_inclusive")
		self.assertEqual(net_basis.BRIDGE_EXCLUSIVE, "bridge_exclusive")
		self.assertEqual(net_basis.BRIDGE_UNDETERMINED, "bridge_undetermined")
		self.assertTrue(callable(net_basis.for_property))
		self.assertTrue(callable(net_basis.describe))

	def test_no_sql_fstring_interpolation_in_net_basis_and_audit_pack_details(self):
		"""Semgrep frappe-sql-format-injection forbids f-strings inside frappe.db.sql(...)."""
		for rel in ("net_basis.py", "audit_pack_details.py"):
			path = KAMRA / rel
			self.assertTrue(path.is_file(), f"Missing {rel}")
			tree = ast.parse(path.read_text(encoding="utf-8"))
			offenders = [
				node.lineno
				for node in ast.walk(tree)
				if (
					isinstance(node, ast.Call)
					and isinstance(node.func, ast.Attribute)
					and node.func.attr == "sql"
					and node.args
					and isinstance(node.args[0], ast.JoinedStr)
				)
			]
			self.assertEqual(offenders, [], f"frappe.db.sql f-string in {rel} at lines {offenders}")

	def test_backend_translation_csvs_cover_k_figures_1_messages(self):
		required = (
			"Checked-out folio totals do not reconcile",
			"Revenue is shown including tax because the ERP tax basis could not be read.",
			"The folio's sales invoice is missing or cancelled; VAT is estimated at the property rate.",
		)
		vendor_re = re.compile(r"(?<![a-z0-9])(?:kamra|frappe|erpnext|ury)(?![a-z0-9])", re.I)
		tdir = KAMRA / "translations"
		for lang in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			with self.subTest(lang=lang):
				path = tdir / f"{lang}.csv"
				self.assertTrue(path.is_file(), f"Missing {path.name}")
				seen: dict[str, str] = {}
				dupes: list[str] = []
				with path.open(encoding="utf-8-sig", newline="") as fh:
					for row in csv.reader(fh):
						if len(row) < 2:
							continue
						k, v = row[0], row[1]
						if k in seen:
							dupes.append(k)
						seen[k] = v
				self.assertEqual(dupes, [], f"{path.name} has duplicate keys: {dupes}")
				for msg in required:
					self.assertTrue(seen.get(msg), f"{path.name} missing translation for: {msg}")
					self.assertIsNone(
						vendor_re.search(seen[msg]),
						f"{path.name} has vendor name in translation for {msg}: {seen[msg]}",
					)


try:
	import frappe as _real_frappe
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	from frappe.utils import flt, getdate

	from kamra import (
		accounting,
		api,
		audit_pack_details,
		audit_report,
		books,
		custom_reports,
		kpi,
		ledger,
		night_audit,
		reports,
		revenue_basis,
		rooms,
	)
	from kamra import folio as folio_mod
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		ensure_user,
		guest_folio,
		make_property,
		make_reservation,
		make_room,
		make_room_type,
	)
	from kamra.tests.bridge_fields import ensure_bridge_field
	from kamra.tests.test_printed_invoice_vat_and_day_use import _fake_sales_invoice

	PROP_BRIDGE = "UT KF1 Bridge UGX"
	PROP_STAND = "UT KF1 Standalone INR"

	class TestNetBasisBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for Kamra PR K-FIGURES-1."""

		properties = (PROP_BRIDGE, PROP_STAND)

		@classmethod
		def setUpClass(cls):
			super().setUpClass()
			cls._created_custom_fields: list[tuple[str, str]] = []
			cls._created_si_tables = False

			for dt, fieldname in (("Folio", "sales_invoice"), ("Folio Charge", "source_ref")):
				if not _real_frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fieldname}):
					ensure_bridge_field(dt, fieldname)
					cls._created_custom_fields.append((dt, fieldname))

			if _real_frappe.db.exists("DocType", "Sales Invoice"):
				if not _real_frappe.db.has_column("Sales Invoice Item", "source_ref"):
					from frappe.custom.doctype.custom_field.custom_field import create_custom_field

					create_custom_field(
						"Sales Invoice Item",
						{
							"fieldname": "source_ref",
							"fieldtype": "Data",
							"label": "Source Ref",
							"read_only": 1,
							"no_copy": 1,
						},
					)
					_real_frappe.clear_cache(doctype="Sales Invoice Item")
					cls._created_custom_fields.append(("Sales Invoice Item", "source_ref"))
			elif not _real_frappe.db.table_exists("Sales Invoice"):
				# Frappe-only CI bench (no ERPNext installed): create minimal temporary SQL tables
				# so NetBasis LEFT JOIN and SI line-ratio correlated subqueries execute against real MariaDB.
				_real_frappe.db.sql_ddl(
					"""
					CREATE TABLE `tabSales Invoice` (
						`name` VARCHAR(140) NOT NULL PRIMARY KEY,
						`docstatus` INT(1) NOT NULL DEFAULT 0,
						`net_total` DECIMAL(21,9) NOT NULL DEFAULT 0,
						`total_taxes_and_charges` DECIMAL(21,9) NOT NULL DEFAULT 0,
						`grand_total` DECIMAL(21,9) NOT NULL DEFAULT 0
					) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
					"""
				)
				_real_frappe.db.sql_ddl(
					"""
					CREATE TABLE `tabSales Invoice Item` (
						`name` VARCHAR(140) NOT NULL PRIMARY KEY,
						`parent` VARCHAR(140) NOT NULL,
						`source_ref` VARCHAR(140) DEFAULT NULL,
						`net_amount` DECIMAL(21,9) NOT NULL DEFAULT 0,
						`amount` DECIMAL(21,9) NOT NULL DEFAULT 0,
						`kamra_allowance_refs` TEXT DEFAULT NULL,
						KEY `idx_parent_source` (`parent`, `source_ref`)
					) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
					"""
				)
				cls._created_si_tables = True

		@classmethod
		def tearDownClass(cls):
			try:
				if cls._created_si_tables:
					_real_frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabSales Invoice Item`")
					_real_frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabSales Invoice`")
				for dt, fieldname in reversed(cls._created_custom_fields):
					cf = _real_frappe.db.get_value("Custom Field", {"dt": dt, "fieldname": fieldname})
					if cf:
						_real_frappe.delete_doc("Custom Field", cf, force=True, ignore_permissions=True)
						_real_frappe.clear_cache(doctype=dt)
			finally:
				super().tearDownClass()

		def setUp(self):
			super().setUp()
			self._inserted_sis: list[str] = []
			self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
			_real_frappe.set_user("Administrator")

			if not _real_frappe.db.exists("Currency", "UGX"):
				_real_frappe.get_doc(
					{
						"doctype": "Currency",
						"currency_name": "UGX",
						"symbol": "UGX ",
						"fraction": "",
						"fraction_units": 1,
						"number_format": "#,###.##",
						"enabled": 1,
					}
				).insert(ignore_permissions=True)
			else:
				_real_frappe.db.set_value("Currency", "UGX", {"enabled": 1, "fraction_units": 1})

			make_property(
				PROP_BRIDGE,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				gst_mode="Fixed",
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=1,
			)
			self.rt_ug = make_room_type(PROP_BRIDGE, code="DLX", room_type_name="Deluxe", base_price=250000, tax_percent=0)
			self.r107 = make_room(PROP_BRIDGE, self.rt_ug, "107")
			self.r108 = make_room(PROP_BRIDGE, self.rt_ug, "108")

			make_property(
				PROP_STAND,
				country="India",
				currency="INR",
				business_date=TODAY,
				gst_mode="Fixed",
				gst_rate_low=18,
				gst_rate_high=18,
				rates_include_tax=0,
			)
			self.rt_in = make_room_type(PROP_STAND, code="STD", room_type_name="Standard", base_price=1000, tax_percent=18)
			self.r201 = make_room(PROP_STAND, self.rt_in, "201")

			self._clear_net_basis_cache()

		def tearDown(self):
			_real_frappe.set_user("Administrator")
			for si_name in self._inserted_sis:
				_real_frappe.db.sql("DELETE FROM `tabSales Invoice Item` WHERE parent=%s", (si_name,))
				_real_frappe.db.sql("DELETE FROM `tabSales Invoice` WHERE name=%s", (si_name,))
			self._clear_net_basis_cache()
			super().tearDown()

		def _clear_net_basis_cache(self):
			for prop in (PROP_BRIDGE, PROP_STAND):
				_real_frappe.cache().delete_value(f"kamra:net_basis:{prop}")
			if hasattr(_real_frappe.local, "net_basis_cache"):
				delattr(_real_frappe.local, "net_basis_cache")

		def _insert_si(
			self,
			name: str,
			*,
			docstatus: int = 1,
			net_total: float,
			total_taxes: float,
			grand_total: float,
			items: list[dict] = (),
			folio_name: str | None = None,
		):
			self._inserted_sis.append(name)
			_real_frappe.db.sql("DELETE FROM `tabSales Invoice Item` WHERE parent=%s", (name,))
			_real_frappe.db.sql("DELETE FROM `tabSales Invoice` WHERE name=%s", (name,))
			_real_frappe.db.sql(
				"""
				INSERT INTO `tabSales Invoice`
				  (`name`, `docstatus`, `net_total`, `total_taxes_and_charges`, `grand_total`)
				VALUES (%s, %s, %s, %s, %s)
				""",
				(name, docstatus, net_total, total_taxes, grand_total),
			)
			for idx, item in enumerate(items, 1):
				_real_frappe.db.sql(
					"""
					INSERT INTO `tabSales Invoice Item`
					  (`name`, `parent`, `source_ref`, `net_amount`, `amount`)
					VALUES (%s, %s, %s, %s, %s)
					""",
					(
						item.get("name") or f"{name}-item-{idx}",
						name,
						item.get("source_ref"),
						item["net_amount"],
						item["amount"],
					),
				)

		def _bridge_context(
			self,
			*,
			tax_basis_payload: dict | None = None,
			tax_basis_error: Exception | None = None,
			outlet_summary: dict | None = None,
			control_tieout: dict | None = None,
			audit_tax_breakdown: dict | None = None,
			audit_tax_breakdown_error: Exception | None = None,
		):
			stack = ExitStack()
			dummy_script = SimpleNamespace(name="hospitality_kamra.tax_basis")
			payload = (
				{"label": "VAT", "rate": 18, "inclusive": 1, "determined": 1}
				if tax_basis_payload is None and tax_basis_error is None
				else tax_basis_payload
			)
			has_determined_basis = (
				tax_basis_error is None
				and isinstance(payload, dict)
				and int(payload.get("determined") or 0) == 1
			)

			def _clear_audit_tax_cache():
				if hasattr(_real_frappe.local, "_kamra_audit_tax_cache"):
					delattr(_real_frappe.local, "_kamra_audit_tax_cache")

			_clear_audit_tax_cache()
			stack.callback(_clear_audit_tax_cache)

			def fake_get_bridge_script(api_method: str):
				if api_method == "hospitality_kamra.tax_basis":
					return dummy_script
				if api_method == "hospitality_kamra.audit_tax_breakdown" and (
					audit_tax_breakdown is not None or audit_tax_breakdown_error is not None or has_determined_basis
				):
					return SimpleNamespace(name=api_method)
				if api_method == "hospitality_kamra.control_tieout" and control_tieout is not None:
					return SimpleNamespace(name=api_method)
				if api_method == "hospitality_kamra.outlet_revenue_summary" and outlet_summary is not None:
					return SimpleNamespace(name=api_method)
				return None

			def fake_bridge_call(api_method: str, **form):
				if api_method == "hospitality_kamra.tax_basis":
					if tax_basis_error is not None:
						raise tax_basis_error
					return payload
				if api_method == "hospitality_kamra.audit_tax_breakdown":
					if audit_tax_breakdown_error is not None:
						raise audit_tax_breakdown_error
					if audit_tax_breakdown is not None:
						return audit_tax_breakdown
					if not has_determined_basis:
						return None
					prop_name = form.get("property") or PROP_BRIDGE
					prop_doc = _real_frappe.get_cached_doc("Property", prop_name)
					levy_taxable = int(prop_doc.get("room_levy_taxable") or 0)
					inc_flag = int(payload.get("inclusive") if payload.get("inclusive") is not None else 1)
					rate = float(payload.get("rate") or 0)
					charge_names = list(form.get("charge_names") or [])
					charge_rows = (
						_real_frappe.db.sql(
							"SELECT name, parent, charge_type FROM `tabFolio Charge` WHERE name IN %(names)s",
							{"names": tuple(charge_names)},
							as_dict=True,
						)
						if charge_names
						else []
					)
					by_name = {str(r["name"]): r for r in charge_rows}
					lines = {}
					for cname in charge_names:
						crow = by_name.get(str(cname)) or {}
						is_conduit = 1 if (crow.get("charge_type") == "Room Levy" and not levy_taxable) else 0
						lines[str(cname)] = {
							"folio": crow.get("parent") or "",
							"customer": prop_doc.get("walk_in_customer") or "Walk-in",
							"tax_status": "estimated",
							"source": "levy_conduit" if is_conduit else "erp_tax_rule",
							"erp_document_type": None,
							"erp_document": None,
							"tax_template": None if is_conduit else f"{payload.get('label') or 'VAT'} {rate:g}%",
							"tax_label": payload.get("label") or "VAT",
							"inclusive": inc_flag,
							"effective_rate": 0.0 if is_conduit else rate,
							"is_levy_conduit": is_conduit,
							"posted_net": None,
							"posted_vat": None,
							"posted_gross": None,
							"tax_accounts": [],
							"error_code": None,
							"error_message": None,
						}
					return {
						"schema_version": 1,
						"property": prop_name,
						"as_of_date": form.get("as_of_date") or TODAY,
						"rates_include_tax": inc_flag,
						"room_levy_taxable": levy_taxable,
						"property_tax_summary": {
							"label": payload.get("label") or "VAT",
							"rate": rate,
							"inclusive": inc_flag,
						},
						"lines": lines,
					}
				if api_method == "hospitality_kamra.control_tieout" and control_tieout is not None:
					return control_tieout
				if api_method == "hospitality_kamra.outlet_revenue_summary" and outlet_summary is not None:
					return outlet_summary
				return None

			stack.enter_context(patch("kamra.erp_bridge.get_bridge_script", side_effect=fake_get_bridge_script))
			stack.enter_context(patch("kamra.erp_bridge.bridge_call", side_effect=fake_bridge_call))
			if outlet_summary is not None:
				stack.enter_context(patch("kamra.erp_books.erp_pos_url", return_value="/pos"))
			return stack

		def _append_charge(
			self,
			folio_name: str,
			*,
			charge_type: str = "Room",
			amount: float,
			posting_date: str = TODAY,
			stay_date: str | None = TODAY,
			description: str = "Night",
			gst_rate: float = 0,
			gst_amount: float = 0,
			transaction_code: str | None = None,
			reservation: str | None = None,
			source_ref: str | None = None,
			gl_code: str | None = None,
			reversal_of: str | None = None,
		) -> str:
			doc = _real_frappe.get_doc("Folio", folio_name)
			row = doc.append(
				"charges",
				{
					"posting_date": posting_date,
					"stay_date": stay_date,
					"charge_type": charge_type,
					"description": description,
					"qty": 1,
					"rate": amount,
					"amount": amount,
					"gst_rate": gst_rate,
					"gst_amount": gst_amount,
					"total": amount + gst_amount,
					"reservation": reservation or doc.reservation,
					"transaction_code": transaction_code or ledger.code_for_charge_type(charge_type),
					"gl_code": gl_code,
					"reversal_of": reversal_of,
				},
			)
			row.db_insert()
			if source_ref is not None:
				_real_frappe.db.set_value("Folio Charge", row.name, "source_ref", source_ref, update_modified=False)
			ledger.record_charge_ledger(doc, row, business_date=posting_date)
			doc.reload()
			charges_total = sum(flt(c.amount) for c in doc.charges)
			tax_total = sum(flt(c.gst_amount) for c in doc.charges)
			grand_total = charges_total + tax_total
			_real_frappe.db.set_value(
				"Folio",
				folio_name,
				{
					"charges_total": charges_total,
					"tax_total": tax_total,
					"grand_total": grand_total,
					"balance": grand_total - flt(doc.payments_total),
				},
				update_modified=False,
			)
			return row.name

		# ── 1. Standalone SQL byte-identical guard ───────────────────────────

		def test_standalone_sql_is_unchanged(self):
			from kamra import net_basis

			with patch("kamra.erp_bridge.get_bridge_script", return_value=None):
				b = net_basis.for_property(PROP_STAND)
			self.assertEqual(b.mode, net_basis.STANDALONE)
			self.assertEqual(b.net, "fc.amount")
			self.assertEqual(b.vat, "IFNULL(fc.gst_amount,0)")
			self.assertEqual(b.joins, "")
			self.assertEqual(b.label, "as_posted")
			self.assertIsNone(b.rate)
			self.assertEqual(b.warnings, ())
			self.assertEqual(
				net_basis.describe(b),
				{"mode": "standalone", "label": "as_posted", "vat_rate": None},
			)

			res = make_reservation(PROP_STAND, self.rt_in, TODAY, d(2), status="Checked In", room=self.r201)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=1000, gst_rate=18, gst_amount=180)
			with patch("kamra.erp_bridge.get_bridge_script", return_value=None):
				p = kpi.period(PROP_STAND, TODAY, TODAY)
			self.assertEqual(p["rooms"]["earned"], 1000.0)
			self.assertEqual(p["revenue_basis"], {"mode": "standalone", "label": "as_posted", "vat_rate": None})
			rooms_dept = next(r for r in p["departments"] if r["key"] == "rooms")
			self.assertEqual((rooms_dept["net"], rooms_dept["tax"], rooms_dept["gross"]), (1000.0, 180.0, 1180.0))

		# ── 2. Bridge open folio: all revenue read sites net of VAT ──────────

		def test_bridge_open_folio_room_revenue_is_net(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, gst_rate=0, gst_amount=0)
			self._append_charge(folio, charge_type="Laundry", amount=59000, gst_rate=0, gst_amount=0)

			# Second in-house stay with UNPOSTED booked gross rate 118,000 for _projected_room_revenue
			res2 = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r108)
			_real_frappe.db.set_value(
				"Reservation Night Rate",
				{"parent": res2.name, "stay_date": TODAY},
				{"rate": 118000, "base_rate": 118000},
			)
			_real_frappe.db.set_value("Reservation", res2.name, "quote_snapshot", None)

			with self._bridge_context():
				p = kpi.period(PROP_BRIDGE, TODAY, TODAY)
				proj = reports._projected_room_revenue(PROP_BRIDGE, TODAY, 2)
				posted_map = rooms._posted_room_revenue([res.name])
				insights = rooms._compute_insights(PROP_BRIDGE, 7, getdate(d(1)), True, TODAY)
				book_rev = books._revenue(PROP_BRIDGE, TODAY, TODAY)
				book_tax = books.tax_collected(PROP_BRIDGE, TODAY, TODAY)
				contrib = custom_reports._fetch_contribution(PROP_BRIDGE, TODAY, TODAY)

			self.assertEqual(p["rooms"]["earned"], 100000.0)
			self.assertEqual(p["rooms"]["adr"], 100000.0)
			self.assertEqual(p["rooms"]["revpar"], 50000.0)
			rooms_dept = next(r for r in p["departments"] if r["key"] == "rooms")
			self.assertEqual((rooms_dept["net"], rooms_dept["tax"], rooms_dept["gross"]), (100000.0, 18000.0, 118000.0))
			other_dept = next(r for r in p["departments"] if r["key"] == "other")
			self.assertEqual((other_dept["net"], other_dept["tax"], other_dept["gross"]), (50000.0, 9000.0, 59000.0))
			self.assertEqual(p["total_revenue"], 150000.0)
			self.assertEqual(
				p["revenue_basis"],
				{"mode": "bridge_inclusive", "label": "net_of_vat", "vat_rate": 18.0},
			)
			# Projected room revenue: posted 100,000 net + unposted 118,000 * 100/118 = 100,000 -> 200,000 net
			self.assertEqual(proj["projected_room_revenue"], 200000.0)
			self.assertEqual(proj["projected_adr"], 100000.0)
			# rooms.py, books.py, custom_reports.py all net
			self.assertEqual(posted_map[res.name], 100000.0)
			room107_insight = next(r for r in insights["rooms"] if r["room"] == self.r107)
			self.assertEqual(room107_insight["revenue"], 100000.0)
			self.assertEqual(book_rev["rooms"], 100000.0)
			self.assertEqual(book_rev["other"], 50000.0)
			self.assertEqual(book_tax, 27000.0)
			self.assertEqual(sum(flt(r["revenue"]) for r in contrib), 100000.0)

		# ── 3. Closed folio uses SI line ratio (Tankhill FOLIO-2026-02785 + mixed exempt) ──

		def test_bridge_closed_folio_uses_si_line_ratio(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, TODAY, status="Checked In", room=self.r108)
			_real_frappe.db.set_value("Reservation", res.name, "is_day_use", 1)
			folio = guest_folio(res.name)
			c_room = self._append_charge(folio, charge_type="Room", amount=250000, stay_date=TODAY, posting_date=TODAY)
			self._insert_si(
				"ACC-SINV-2026-00047",
				docstatus=1,
				net_total=211864.41,
				total_taxes=38135.59,
				grand_total=250000.0,
				items=[{"source_ref": c_room, "net_amount": 211864.41, "amount": 250000.0}],
			)
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-2026-00047",
					"tax_total": 38135.59,
					"grand_total": 250000.0,
					"payments_total": 250000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 17:00:00",
				},
				update_modified=False,
			)
			_real_frappe.db.set_value(
				"Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)

			with self._bridge_context():
				p = kpi.period(PROP_BRIDGE, TODAY, TODAY)
				co_rows = {r["name"]: r for r in audit_pack_details.checked_out_settlements(PROP_BRIDGE, TODAY)}

			self.assertEqual(p["rooms"]["earned"], 211864.0)
			rooms_dept = next(r for r in p["departments"] if r["key"] == "rooms")
			self.assertEqual((rooms_dept["net"], rooms_dept["tax"], rooms_dept["gross"]), (211864.0, 38136.0, 250000.0))

			row = co_rows[folio]
			self.assertEqual(row["invoice_number"], "ACC-SINV-2026-00047")
			self.assertEqual(row["room_revenue"], 211864.0)
			self.assertEqual(row["tax"], 38136.0)
			self.assertEqual(row["outlet_transfers"], 0.0)
			self.assertEqual(row["total_charged"], 250000.0)
			self.assertEqual(row["identity_variance"], 0.0)
			self.assertEqual(row["stay_type"], "day_use")
			self.assertNotIn("warning", row)

			# Mixed taxed + exempt line in one SI: exempt line preserves ratio 1.0 via SI line ratio
			res_mix = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			f_mix = guest_folio(res_mix.name)
			c_taxed = self._append_charge(f_mix, charge_type="Room", amount=118000, stay_date=TODAY, posting_date=TODAY)
			c_exempt = self._append_charge(f_mix, charge_type="Spa", amount=50000, stay_date=TODAY, posting_date=TODAY)
			# Allowance folded into taxed SI item via kamra_allowance_refs (no own SI item -> falls back to folio ratio)
			self._insert_si(
				"ACC-SINV-MIXED-01",
				docstatus=1,
				net_total=150000.0,
				total_taxes=18000.0,
				grand_total=168000.0,
				items=[
					{"source_ref": c_taxed, "net_amount": 100000.0, "amount": 118000.0},
					{"source_ref": c_exempt, "net_amount": 50000.0, "amount": 50000.0},
				],
			)
			_real_frappe.db.set_value(
				"Folio",
				f_mix,
				{"status": "Closed", "sales_invoice": "ACC-SINV-MIXED-01", "tax_total": 18000.0, "grand_total": 168000.0},
				update_modified=False,
			)
			with self._bridge_context():
				p_mix = kpi.period(PROP_BRIDGE, TODAY, TODAY)
			other_dept = next(r for r in p_mix["departments"] if r["key"] == "other")
			# Exempt Spa line stays 50,000 net / 0 tax (NOT diluted by folio-level ratio!)
			self.assertEqual((other_dept["net"], other_dept["tax"]), (50000.0, 0.0))

		# ── 4. Tankhill FOLIO-2026-02556 checked-out identity + printed invoice disclosure ──

		def test_checked_out_identity_tankhill_02556(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-2), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			c1 = self._append_charge(folio, charge_type="Room", amount=1000000, posting_date=d(-2), stay_date=d(-2))
			c2 = self._append_charge(folio, charge_type="Room", amount=1000000, posting_date=d(-1), stay_date=d(-1))
			# POS room transfer posted on a prior night (d(-1)) of the stay, gross 165,000 via ACC-JV-2026-00004
			self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Main Grill Dinner",
				amount=165000,
				posting_date=d(-1),
				stay_date=None,
				source_ref="ACC-JV-2026-00004",
			)
			self._insert_si(
				"ACC-SINV-2026-00045",
				docstatus=1,
				net_total=1694915.25,
				total_taxes=305084.75,
				grand_total=2000000.0,
				items=[
					{"source_ref": c1, "net_amount": 847457.63, "amount": 1000000.0},
					{"source_ref": c2, "net_amount": 847457.62, "amount": 1000000.0},
				],
			)
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-2026-00045",
					"tax_total": 305084.75,
					"grand_total": 2165000.0,
					"payments_total": 2165000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 11:00:00",
				},
				update_modified=False,
			)
			_real_frappe.db.set_value(
				"Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)

			with self._bridge_context():
				row = next(r for r in audit_pack_details.checked_out_settlements(PROP_BRIDGE, TODAY) if r["name"] == folio)

			self.assertEqual(row["invoice_number"], "ACC-SINV-2026-00045")
			self.assertEqual(row["room_revenue"], 1694915.0)
			self.assertEqual(row["room_revenue_base"], 1694915.0)
			self.assertEqual(row["adjustment"], 0.0)
			self.assertEqual(row["discount"], 0.0)
			self.assertEqual(row["extras"], 0.0)
			self.assertEqual(row["levy"], 0.0)
			self.assertEqual(row["tax"], 305085.0)
			self.assertEqual(row["outlet_transfers"], 165000.0)
			self.assertEqual(row["tips"], 0.0)
			self.assertEqual(row["opening"], 0.0)
			self.assertEqual(row["other"], 0.0)
			self.assertEqual(row["total_charged"], 2165000.0)
			self.assertEqual(row["payment"], 2165000.0)
			self.assertEqual(row["balance"], 0.0)
			self.assertEqual(row["identity_variance"], 0.0)
			self.assertNotIn("warning", row)
			self.assertEqual(
				row["room_revenue"] + row["discount"] + row["extras"] + row["levy"]
				+ row["tax"] + row["outlet_transfers"] + row["tips"] + row["opening"] + row["other"],
				row["total_charged"],
			)

			# Also verify printed invoice _apply_accounting_invoice_taxes additive disclosure (no total change)
			fake_si = _fake_sales_invoice(
				"ACC-SINV-2026-00045",
				folio_name=folio,
				net_total=1694915.25,
				total_taxes=305084.75,
				grand_total=2000000.0,
				items=[
					{"item_code": "ITEM-ROOM", "source_ref": c1, "net_amount": 847457.63, "amount": 1000000.0},
					{"item_code": "ITEM-ROOM", "source_ref": c2, "net_amount": 847457.62, "amount": 1000000.0},
				],
				taxes=[
					{
						"charge_type": "On Net Total",
						"account_head": "VAT - THL",
						"description": "VAT 18%",
						"rate": 18.0,
						"tax_amount": 305084.75,
						"tax_amount_after_discount_amount": 305084.75,
						"included_in_print_rate": 1,
						"item_wise_tax_detail": json.dumps({"ITEM-ROOM": [18.0, 305084.75]}),
					}
				],
			)
			real_get_doc = _real_frappe.get_doc
			real_exists = _real_frappe.db.exists
			with (
				patch(
					"frappe.get_doc",
					side_effect=lambda dt, nm=None, *a, **k: (
						fake_si if dt == "Sales Invoice" and nm == "ACC-SINV-2026-00045" else real_get_doc(dt, nm, *a, **k)
					),
				),
				patch(
					"frappe.db.exists",
					side_effect=lambda dt, nm=None, *a, **k: (
						True if dt == "DocType" and nm == "Sales Invoice" else real_exists(dt, nm, *a, **k)
					),
				),
			):
				inv = api.folio_invoice(folio)
			self.assertAlmostEqual(flt(inv["folio"]["charges_total"]), 1859915.25, places=2)
			self.assertAlmostEqual(flt(inv["folio"]["tax_total"]), 305084.75, places=2)
			self.assertAlmostEqual(flt(inv["folio"]["grand_total"]), 2165000.0, places=2)
			self.assertAlmostEqual(flt(inv["outlet_transfers_total"]), 165000.0, places=2)
			self.assertTrue(inv["outlet_transfers_vat_included"])

		# ── 5. Identity variance warns KMR-COF-001 ───────────────────────────

		def test_identity_variance_warns_kmr_cof_001(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=d(-1), stay_date=d(-1))
			# Corrupt grand_total by +500 UGX (>= 1 minor unit) without a matching line
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{"grand_total": 118500.0, "payments_total": 118500.0, "balance": 0.0},
				update_modified=False,
			)
			_real_frappe.db.set_value(
				"Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)

			with self._bridge_context():
				rows = audit_pack_details.checked_out_settlements(PROP_BRIDGE, TODAY)
				row = next(r for r in rows if r["name"] == folio)
				warnings = audit_pack_details.pack_warnings(
					PROP_BRIDGE, TODAY, {"checked_out_settlements": rows, "statistics": {}}, 1
				)

			self.assertEqual(row["identity_variance"], 500.0)
			self.assertEqual(row.get("warning"), "KMR-COF-001")
			cof = [w for w in warnings if w.get("code") == "KMR-COF-001"]
			self.assertEqual(len(cof), 1)
			self.assertEqual(cof[0]["severity"], "warning")
			self.assertEqual(cof[0]["message"], "Checked-out folio totals do not reconcile")

		# ── 6. POS transfer VAT never leaks into PMS VAT ─────────────────────

		def test_pos_transfer_vat_never_in_pms_vat(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)
			self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Restaurant Transfer",
				amount=165000,
				posting_date=TODAY,
				stay_date=None,
				source_ref="POS-INV-001",
			)
			_real_frappe.db.set_value(
				"Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)
			outlet_summary = {
				"outlets": [
					{
						"outlet": "Main Grill",
						"name": "Main Grill",
						"usali_department": "Food & Beverage",
						"food": 139831,
						"beverage": 0,
						"other": 0,
						"total": 139831,
						"tax": 25169,
						"gross_total": 165000,
						"to_rooms": 165000,
						"direct_payments": 0,
						"direct_bill": 0,
						"bills": 1,
						"covers": 1,
					}
				],
				"folio_source_refs": ["POS-INV-001"],
				"payments_by_mode": [
					{
						"outlet": "Main Grill",
						"mode": "Room Charge",
						"amount": 165000,
						"txns": 1,
						"is_room_charge": True,
						"is_direct_bill": False,
					}
				],
				"taxes_by_account": [
					{"account": "VAT - Output", "description": "VAT 18%", "taxable_net": 139831, "tax_amount": 25169}
				],
			}

			with self._bridge_context(outlet_summary=outlet_summary):
				period = audit_report._period(PROP_BRIDGE, "Day", TODAY, TODAY, 2)
				sales = audit_pack_details.pms_sales_by_type(PROP_BRIDGE, TODAY, TODAY, refs=["POS-INV-001"])
				co_row = next(r for r in audit_pack_details.checked_out_settlements(PROP_BRIDGE, TODAY) if r["name"] == folio)

			# Departments: Rooms VAT = 18,000; F&B is only the POS outlet (no folio duplicate)
			rooms_dept = next(d_row for d_row in period["usali_departments"] if d_row["name"] == "Rooms")
			self.assertEqual((rooms_dept["net"], rooms_dept["tax"]), (100000.0, 18000.0))
			fnb_dept = next(d_row for d_row in period["usali_departments"] if d_row["name"] == "Food & Beverage")
			self.assertEqual((fnb_dept["net"], fnb_dept["tax"]), (139831.0, 25169.0))
			# pms_sales_by_type: only room 100k / 18k VAT; POS transfer excluded completely
			self.assertEqual(len(sales), 1)
			self.assertEqual(sales[0]["type"], "room")
			self.assertEqual((sales[0]["net"], sales[0]["vat"]), (100000.0, 18000.0))
			# checked_out_settlements: POS transfer in its own gross column, PMS VAT stays 18,000
			self.assertEqual(co_row["room_revenue"], 100000.0)
			self.assertEqual(co_row["tax"], 18000.0)
			self.assertEqual(co_row["outlet_transfers"], 165000.0)
			self.assertEqual(co_row["extras"], 0.0)
			self.assertEqual(co_row["identity_variance"], 0.0)

		# ── 7. Undetermined basis is gross with KMR-NET-001 ──────────────────

		def test_undetermined_basis_is_gross_with_kmr_net_001(self):
			from kamra import net_basis

			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)

			for case, ctx_kwargs in (
				("hsp_tax_002", {"tax_basis_error": _real_frappe.ValidationError("HSP-TAX-002")}),
				("determined_0", {"tax_basis_payload": {"label": "VAT", "rate": 18, "inclusive": 1, "determined": 0}}),
			):
				with self.subTest(case=case):
					self._clear_net_basis_cache()
					with self._bridge_context(**ctx_kwargs):
						b = net_basis.for_property(PROP_BRIDGE)
						p = kpi.period(PROP_BRIDGE, TODAY, TODAY)
						warnings = audit_pack_details.pack_warnings(PROP_BRIDGE, TODAY, {"statistics": {}}, 1)
					self.assertEqual(b.mode, net_basis.BRIDGE_UNDETERMINED)
					self.assertEqual(b.label, "gross_incl_tax")
					self.assertEqual(b.net, "fc.amount")
					self.assertEqual(b.vat, "0")
					self.assertEqual(b.joins, "")
					self.assertTrue(any(w["code"] == "KMR-NET-001" for w in b.warnings), b.warnings)
					self.assertEqual(p["rooms"]["earned"], 118000.0)
					self.assertEqual(
						p["revenue_basis"],
						{"mode": "bridge_undetermined", "label": "gross_incl_tax", "vat_rate": None},
					)
					self.assertTrue(any("KMR-NET-001" in str(w) for w in p["warnings"]), p["warnings"])
					self.assertTrue(any(w.get("code") == "KMR-NET-001" for w in warnings), warnings)

		# ── 8. Cancelled or missing SI falls back to open ratio with KMR-NET-002 ──

		def test_cancelled_or_missing_si_falls_back_with_kmr_net_002(self):
			from kamra import net_basis

			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)
			# Cancelled SI (docstatus=2)
			self._insert_si(
				"ACC-SINV-CANCELLED-01",
				docstatus=2,
				net_total=50000.0,
				total_taxes=68000.0,
				grand_total=118000.0,
			)
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{"status": "Closed", "sales_invoice": "ACC-SINV-CANCELLED-01"},
				update_modified=False,
			)

			with self._bridge_context():
				p = kpi.period(PROP_BRIDGE, TODAY, TODAY)
				si_warnings = net_basis.missing_si_warnings(PROP_BRIDGE, TODAY, TODAY)
				pack_warns = audit_pack_details.pack_warnings(PROP_BRIDGE, TODAY, {"statistics": {}}, 1)

			# Must ignore cancelled SI's distorted ratio and fall back to flat 18% open ratio -> 100,000 net / 18,000 VAT
			self.assertEqual(p["rooms"]["earned"], 100000.0)
			rooms_dept = next(r for r in p["departments"] if r["key"] == "rooms")
			self.assertEqual((rooms_dept["net"], rooms_dept["tax"]), (100000.0, 18000.0))
			self.assertTrue(any(w.get("code") == "KMR-NET-002" for w in si_warnings), si_warnings)
			self.assertTrue(any(w.get("code") == "KMR-NET-002" for w in pack_warns), pack_warns)

		# ── 9. Viewer-independent basis via 24h cache ────────────────────────

		def test_viewer_independent_basis(self):
			from kamra import net_basis

			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)

			readonly_user = ensure_user("kf1.readonly@example.com", ["Revenue Manager"])

			# 1. Authorised staff viewer warms the property cache
			with self._bridge_context():
				staff_basis = net_basis.for_property(PROP_BRIDGE)
				staff_period = kpi.period(PROP_BRIDGE, TODAY, TODAY)

			self.assertEqual(staff_basis.mode, net_basis.BRIDGE_INCLUSIVE)
			self.assertEqual(staff_period["rooms"]["earned"], 100000.0)

			# 2. Read-only viewer whose bridge call raises PermissionError uses the warm cache
			if hasattr(_real_frappe.local, "net_basis_cache"):
				delattr(_real_frappe.local, "net_basis_cache")
			_real_frappe.set_user(readonly_user)
			with self._bridge_context(tax_basis_error=_real_frappe.PermissionError("staff only")):
				ro_basis = net_basis.for_property(PROP_BRIDGE)
				ro_period = kpi.period(PROP_BRIDGE, TODAY, TODAY)

			self.assertEqual(ro_basis.mode, staff_basis.mode)
			self.assertEqual(ro_basis.rate, staff_basis.rate)
			self.assertEqual(ro_period["rooms"]["earned"], staff_period["rooms"]["earned"])
			self.assertEqual(ro_period["revenue_basis"], staff_period["revenue_basis"])

			# 3. Cold cache + PermissionError falls back cleanly to bridge_undetermined with KMR-NET-001
			self._clear_net_basis_cache()
			with self._bridge_context(tax_basis_error=_real_frappe.PermissionError("staff only")):
				cold_basis = net_basis.for_property(PROP_BRIDGE)
			self.assertEqual(cold_basis.mode, net_basis.BRIDGE_UNDETERMINED)
			self.assertTrue(any(w["code"] == "KMR-NET-001" for w in cold_basis.warnings))

		# ── 10. Department tax is EARNED (billed ahead not counted on billing day) ──

		def test_department_tax_is_earned(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			# Billed on d(-1) for stay night TODAY (billed ahead!)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=d(-1), stay_date=TODAY)

			with self._bridge_context():
				p_billed = audit_report._period(PROP_BRIDGE, "Day", d(-1), d(-1), 2)
				p_earned = audit_report._period(PROP_BRIDGE, "Day", TODAY, TODAY, 2)

			rooms_billed = next(r for r in p_billed["usali_departments"] if r["name"] == "Rooms")
			rooms_earned = next(r for r in p_earned["usali_departments"] if r["name"] == "Rooms")
			self.assertEqual((rooms_billed["net"], rooms_billed["tax"]), (0.0, 0.0))
			self.assertEqual((rooms_earned["net"], rooms_earned["tax"]), (100000.0, 18000.0))
			# Settlement proof balances on both days (deferral carries tax + net together)
			self.assertEqual(p_billed["departmental_reconciliation"]["variance"], 0.0)
			self.assertEqual(p_earned["departmental_reconciliation"]["variance"], 0.0)

		# ── 11. pms_sales_by_type earned filter, TC 8900 exclusion & allowance type ──

		def test_pms_sales_allowance_type(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(3), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)
			# Billed ahead for tomorrow: MUST NOT appear in TODAY's earned pms_sales_by_type
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=d(1))
			# Allowance (TC 9100) and Discount -> new 'allowance' type
			self._append_charge(folio, charge_type="Allowance", amount=-23600, posting_date=TODAY, stay_date=TODAY, transaction_code="9100")
			self._append_charge(folio, charge_type="Discount", amount=-11800, posting_date=TODAY, stay_date=TODAY)
			# Opening balance via TC 8900 (even with Misc charge_type) -> MUST be excluded
			self._append_charge(folio, charge_type="Misc", amount=50000, posting_date=TODAY, stay_date=TODAY, transaction_code="8900")
			# Room Levy -> stays in levy column, NOT in net or vat
			self._append_charge(folio, charge_type="Room Levy", amount=2000, posting_date=TODAY, stay_date=TODAY)

			with self._bridge_context():
				rows = {r["type"]: r for r in audit_pack_details.pms_sales_by_type(PROP_BRIDGE, TODAY, TODAY, refs=[])}

			self.assertIn("allowance", rows)
			self.assertNotIn("incidental", rows)
			alw = rows["allowance"]
			self.assertEqual(alw["net"], -30000.0)
			self.assertEqual(alw["discount"], -30000.0)
			self.assertEqual(alw["vat"], -5400.0)
			self.assertEqual(alw["gross"], -35400.0)
			rm = rows["room"]
			self.assertEqual(rm["net"], 100000.0)
			self.assertEqual(rm["vat"], 18000.0)
			self.assertEqual(rm["levy"], 2000.0)
			self.assertEqual(rm["gross"], 120000.0)

		# ── 12. _period collections via collection_basis (classless ERP modes) ──

		def test_period_collections_count_classless_erp_modes(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			# Opening deposit on front desk should be separated ONCE into prior_system_advances
			fdoc = _real_frappe.get_doc("Folio", folio)
			op = fdoc.append(
				"payments",
				{"posting_date": TODAY, "mode": "Cash", "payment_kind": "Advance", "reference": f"opening-deposit:{res.name}", "amount": 50000},
			)
			op.db_insert()
			ledger.record_payment_ledger(fdoc, op.as_dict(), opening_deposit=True)

			outlet_summary = {
				"outlets": [
					{
						"outlet": "Main Grill",
						"name": "Main Grill",
						"usali_department": "Food & Beverage",
						"food": 625212,
						"beverage": 0,
						"other": 0,
						"total": 625212,
						"tax": 112538,
						"gross_total": 737750,
						"direct_payments": 737750,
						"direct_bill": 0,
						"to_rooms": 0,
						"bills": 3,
						"covers": 3,
					}
				],
				"folio_source_refs": [],
				"payments_by_mode": [
					{"outlet": "Main Grill", "mode": "Cash", "amount": 100000, "txns": 1, "is_direct_bill": False, "is_room_charge": False},
					{"outlet": "Main Grill", "mode": "credit_card", "amount": 387750, "txns": 1, "is_direct_bill": False, "is_room_charge": False},
					{"outlet": "Main Grill", "mode": "airtel_money", "amount": 250000, "txns": 1, "is_direct_bill": False, "is_room_charge": False},
				],
				"taxes_by_account": [
					{"account": "VAT", "description": "VAT 18%", "taxable_net": 625212, "tax_amount": 112538}
				],
			}

			with self._bridge_context(outlet_summary=outlet_summary):
				period = audit_report._period(PROP_BRIDGE, "Day", TODAY, TODAY, 2)

			cols = period["collections"]
			self.assertEqual(cols["grand_total"], 737750.0)
			self.assertEqual(period["prior_system_advances"], 50000.0)
			by_mode = {m["mode"]: m for m in cols["modes"]}
			self.assertEqual(by_mode["credit_card"]["total"], 387750.0)
			self.assertEqual(by_mode["credit_card"]["class"], "other")
			self.assertEqual(by_mode["airtel_money"]["total"], 250000.0)
			self.assertEqual(by_mode["airtel_money"]["class"], "other")
			self.assertTrue(any("credit_card" in str(w) for w in period["warnings"]), period["warnings"])
			self.assertTrue(any("airtel_money" in str(w) for w in period["warnings"]), period["warnings"])
			self.assertEqual(period["departmental_reconciliation"]["variance"], 0.0)

		# ── 13. room_charges includes Rate Adjustment, net/vat, excludes 8900/9100 ──

		def test_room_charges_include_rate_adjustment_exclude_8900(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			_real_frappe.db.set_value(
				"Reservation Night Rate",
				{"parent": res.name, "stay_date": TODAY},
				{"base_rate": 250000, "rate": 250000},
			)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=250000, posting_date=TODAY, stay_date=TODAY)
			self._append_charge(folio, charge_type="Rate Adjustment", amount=-30000, posting_date=TODAY, stay_date=TODAY, description="Manager rate adj")
			# Excluded lines on same stay night: TC 8900 Opening and TC 9100 Allowance (even if charge_type='Room')
			self._append_charge(folio, charge_type="Room", amount=99999, posting_date=TODAY, stay_date=TODAY, transaction_code="8900")
			self._append_charge(folio, charge_type="Room", amount=-5000, posting_date=TODAY, stay_date=TODAY, transaction_code="9100")

			with self._bridge_context():
				row = next(r for r in audit_pack_details.room_charges(PROP_BRIDGE, TODAY) if r["reservation"] == res.name)

			# posted_rate stays gross; adjustment is gross Rate Adjustment; posting_variance = posted_rate + adjustment - booked_rate
			self.assertEqual(flt(row["posted_rate"]), 250000.0)
			self.assertEqual(flt(row["adjustment"]), -30000.0)
			self.assertEqual(flt(row["posting_variance"]), -30000.0)
			# net & tax derived from combined Room + Rate Adjustment (220,000 gross @ 18% incl -> 186,441 net / 33,559 VAT)
			self.assertEqual(flt(row["net"]), 186441.0)
			self.assertEqual(flt(row["tax"]), 33559.0)

		# ── 14. accounting.export_invoices SI fallback & UGX 0dp precision ───

		def test_export_invoices_sales_invoice_fallback_and_ugx_precision(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			c_room = self._append_charge(folio, charge_type="Room", amount=250000, posting_date=d(-1), stay_date=d(-1))
			# Also attach a POS transfer so SI totals (250,000) differ from folio grand_total (415,000)
			self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Bar Tab",
				amount=165000,
				posting_date=d(-1),
				stay_date=None,
				source_ref="POS-INV-EXP-1",
			)
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-EXPORT-UGX",
					"tax_total": 38135.59,
					"grand_total": 415000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 10:00:00",
				},
				update_modified=False,
			)
			fake_si = _fake_sales_invoice(
				"ACC-SINV-EXPORT-UGX",
				folio_name=folio,
				net_total=211864.41,
				total_taxes=38135.59,
				grand_total=250000.0,
				currency="UGX",
				items=[{"item_code": "ITEM-ROOM", "source_ref": c_room, "net_amount": 211864.41, "amount": 250000.0}],
				taxes=[
					{
						"charge_type": "On Net Total",
						"account_head": "VAT - THL",
						"description": "VAT 18%",
						"rate": 18.0,
						"tax_amount": 38135.59,
						"tax_amount_after_discount_amount": 38135.59,
						"included_in_print_rate": 1,
						"item_wise_tax_detail": json.dumps({"ITEM-ROOM": [18.0, 38135.59]}),
					}
				],
			)
			real_get_doc = _real_frappe.get_doc
			real_exists = _real_frappe.db.exists
			with (
				patch(
					"frappe.get_doc",
					side_effect=lambda dt, nm=None, *a, **k: (
						fake_si if dt == "Sales Invoice" and nm == "ACC-SINV-EXPORT-UGX" else real_get_doc(dt, nm, *a, **k)
					),
				),
				patch(
					"frappe.db.exists",
					side_effect=lambda dt, nm=None, *a, **k: (
						True if dt == "DocType" and nm == "Sales Invoice" else real_exists(dt, nm, *a, **k)
					),
				),
			):
				exported = accounting.export_invoices(PROP_BRIDGE, TODAY, TODAY)

			row = next((r for r in exported["rows"] if r["invoice_number"] == "ACC-SINV-EXPORT-UGX"), None)
			self.assertIsNotNone(row, f"Folio with NULL invoice_number & set sales_invoice was filtered out: {exported['rows']}")
			# UGX has 0 decimal places (NOT rounded to 2dp!) and exports SI totals (not POS transfer)
			self.assertEqual(row["taxable"], 211864.0)
			self.assertEqual(row["total_tax"], 38136.0)
			self.assertEqual(row["grand_total"], 250000.0)
			self.assertEqual(row["vat"], 38136.0)
			self.assertEqual(exported["totals"]["taxable"], 211864.0)
			self.assertEqual(exported["totals"]["total_tax"], 38136.0)
			self.assertEqual(exported["totals"]["grand_total"], 250000.0)

		# ── 15. Control tie-out & gross guest ledger unchanged (T23 guard) ───

		def test_control_tieout_unchanged(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)
			tieout_payload = {
				"status": "Balanced",
				"in_balance": True,
				"total_variance": 0,
				"tolerance": 0,
				"currency": "UGX",
				"controls": [
					{"key": "guest_ledger", "gl_balance": 118000, "subledger_balance": 118000, "variance": 0, "status": "Balanced"},
					{"key": "guest_advance_received", "gl_balance": 0, "subledger_balance": 0, "variance": 0, "status": "Balanced"},
					{"key": "guest_ledger_clearing", "gl_balance": 0, "subledger_balance": 0, "variance": 0, "status": "Balanced"},
					{"key": "room_tax_revenue", "gl_balance": 0, "subledger_balance": 0, "variance": 0, "status": "Balanced"},
					{"key": "city_ledger_ar", "gl_balance": 0, "subledger_balance": 0, "variance": 0, "status": "Balanced"},
				],
			}

			with patch("kamra.erp_bridge.get_bridge_script", return_value=None):
				bal_standalone = audit_report._period_balances(PROP_BRIDGE, TODAY, TODAY, ())
			with self._bridge_context(control_tieout=tieout_payload):
				bal_bridge = audit_report._period_balances(PROP_BRIDGE, TODAY, TODAY, ())
				tieout_check = night_audit.check_gl_control_tieout(PROP_BRIDGE, TODAY)

			self.assertEqual(bal_bridge, bal_standalone)
			guest_row = next(r for r in bal_bridge[0] if r["ledger"] == "Guest")
			self.assertEqual(guest_row["debit"], 118000.0)
			self.assertEqual(guest_row["carried_forward"], 118000.0)
			self.assertEqual(tieout_check["summary"], tieout_payload)

		# ── 16. Bridge exclusive mode ────────────────────────────────────────

		def test_bridge_exclusive_mode(self):
			from kamra import net_basis

			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=100000, posting_date=TODAY, stay_date=TODAY)

			with self._bridge_context(tax_basis_payload={"label": "VAT", "rate": 18, "inclusive": 0, "determined": 1}):
				b = net_basis.for_property(PROP_BRIDGE)
				p = kpi.period(PROP_BRIDGE, TODAY, TODAY)

			self.assertEqual(b.mode, net_basis.BRIDGE_EXCLUSIVE)
			self.assertEqual(b.net, "fc.amount")
			self.assertEqual(b.label, "net_of_vat")
			self.assertEqual(p["rooms"]["earned"], 100000.0)
			rooms_dept = next(r for r in p["departments"] if r["key"] == "rooms")
			self.assertEqual((rooms_dept["net"], rooms_dept["tax"], rooms_dept["gross"]), (100000.0, 18000.0, 118000.0))

		# ── 17. Audit pack builder exposes revenue_basis & orders warnings after checked_out ──

		def test_night_audit_build_pack_exposes_revenue_basis_and_warnings(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=d(-1), stay_date=d(-1))
			# Introduce a 500 UGX grand_total variance so KMR-COF-001 must land in pack["warnings"]
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{"grand_total": 118500.0, "payments_total": 118500.0, "balance": 0.0},
				update_modified=False,
			)
			_real_frappe.db.set_value(
				"Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)

			with self._bridge_context():
				pack = night_audit.build_pack(
					PROP_BRIDGE,
					TODAY,
					checks=[],
					acknowledgements=[],
					summary={"status": "Completed"},
					no_shows=[],
					held_late=[],
				)

			self.assertEqual(
				pack.get("revenue_basis"),
				{"mode": "bridge_inclusive", "label": "net_of_vat", "vat_rate": 18.0},
			)
			self.assertTrue(
				any(w.get("code") == "KMR-COF-001" for w in pack.get("warnings") or []),
				pack.get("warnings"),
			)

		# ── 18a. R1 [P1-1a]: export_invoices excludes POS outlet transfers from item-level lines & header codes ──

		def test_r1_export_invoices_excludes_pos_transfers_from_lines_and_codes(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			c_room = self._append_charge(
				folio,
				charge_type="Room",
				amount=250000,
				posting_date=d(-1),
				stay_date=d(-1),
				gl_code="4000-ROOM",
			)
			self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Bar Tab",
				amount=165000,
				posting_date=d(-1),
				stay_date=None,
				source_ref="POS-INV-R1-1",
				gl_code="4100-POS-FNB",
			)
			c_pos_orig = self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Voided Grill Tab",
				amount=50000,
				posting_date=d(-1),
				stay_date=None,
				source_ref="POS-INV-R1-VOID",
				gl_code="4100-POS-FNB",
			)
			self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Reversal of Voided Grill Tab",
				amount=-50000,
				posting_date=d(-1),
				stay_date=None,
				reversal_of=c_pos_orig,
				gl_code="4100-POS-FNB",
			)
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-R1-SUBMITTED",
					"tax_total": 38135.59,
					"grand_total": 415000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 10:00:00",
				},
				update_modified=False,
			)
			fake_submitted = _fake_sales_invoice(
				"ACC-SINV-R1-SUBMITTED",
				folio_name=folio,
				net_total=211864.41,
				total_taxes=38135.59,
				grand_total=250000.0,
				currency="UGX",
				docstatus=1,
				items=[{"item_code": "ITEM-ROOM", "source_ref": c_room, "net_amount": 211864.41, "amount": 250000.0}],
				taxes=[
					{
						"charge_type": "On Net Total",
						"account_head": "VAT - THL",
						"description": "VAT 18%",
						"rate": 18.0,
						"tax_amount": 38135.59,
						"tax_amount_after_discount_amount": 38135.59,
						"included_in_print_rate": 1,
						"item_wise_tax_detail": json.dumps({"ITEM-ROOM": [18.0, 38135.59]}),
					}
				],
			)
			real_get_doc = _real_frappe.get_doc
			real_exists = _real_frappe.db.exists

			def fake_service_code(_pack, _prop, charge_type=None):
				if charge_type == "Room":
					return {"label": "SAC", "value": "996311"}
				if charge_type == "Food & Beverage":
					return {"label": "SAC", "value": "996331"}
				return None

			with (
				patch(
					"frappe.get_doc",
					side_effect=lambda dt, nm=None, *a, **k: (
						fake_submitted if dt == "Sales Invoice" and nm == "ACC-SINV-R1-SUBMITTED" else real_get_doc(dt, nm, *a, **k)
					),
				),
				patch(
					"frappe.db.exists",
					side_effect=lambda dt, nm=None, *a, **k: (
						True if dt == "DocType" and nm == "Sales Invoice" else real_exists(dt, nm, *a, **k)
					),
				),
				patch("kamra.localization.service_code_for", side_effect=fake_service_code),
			):
				exported = accounting.export_invoices(PROP_BRIDGE, TODAY, TODAY)

			row = next(r for r in exported["rows"] if r["invoice_number"] == "ACC-SINV-R1-SUBMITTED")
			# Item-level lines must exclude POS outlet transfers (and their reversals)
			self.assertEqual(len(row["lines"]), 1, row["lines"])
			self.assertEqual(row["lines"][0]["description"], "Room")
			self.assertEqual(row["lines"][0]["service_code"], "996311")
			self.assertEqual(row["lines"][0]["gl_code"], "4000-ROOM")
			self.assertEqual(row["lines"][0]["taxable"], 211864.0)
			self.assertEqual(row["lines"][0]["total_tax"], 38136.0)
			self.assertEqual(row["lines"][0]["total"], 250000.0)
			self.assertEqual(sum(ln["taxable"] for ln in row["lines"]), row["taxable"])
			self.assertEqual(sum(ln["total_tax"] for ln in row["lines"]), row["total_tax"])
			self.assertEqual(sum(ln["total"] for ln in row["lines"]), row["grand_total"])
			# Header service_code and gl_code must not carry the excluded POS outlet transfer codes
			self.assertEqual(row["service_code"], "996311")
			self.assertEqual(row["gl_code"], "4000-ROOM")

		# ── 18b. R1 [P1-1b]: export_invoices skips unfinalised/cancelled bridge folios under accounting_unavailable ──

		def test_r1_export_invoices_skips_unfinalised_and_cancelled_bridge_si(self):
			r109 = make_room(PROP_BRIDGE, self.rt_ug, "109")

			# Folio 1: submitted SI -> included
			res_ok = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio_ok = guest_folio(res_ok.name)
			c_ok = self._append_charge(folio_ok, charge_type="Room", amount=250000, posting_date=d(-1), stay_date=d(-1))
			_real_frappe.db.set_value(
				"Folio",
				folio_ok,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-R1-FINAL",
					"tax_total": 38135.59,
					"grand_total": 250000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 10:00:00",
				},
				update_modified=False,
			)

			# Folio 2: closed bridged folio with empty invoice_number & cancelled SI (docstatus=2, no active rebill) -> excluded
			res_can = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r108)
			folio_can = guest_folio(res_can.name)
			c_can = self._append_charge(folio_can, charge_type="Room", amount=250000, posting_date=d(-1), stay_date=d(-1))
			_real_frappe.db.set_value(
				"Folio",
				folio_can,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-R1-CANCELLED",
					"tax_total": 0.0,
					"grand_total": 250000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 11:00:00",
				},
				update_modified=False,
			)

			# Folio 3: closed bridged folio with empty invoice_number & draft SI (docstatus=0) -> excluded
			res_dft = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=r109)
			folio_dft = guest_folio(res_dft.name)
			c_dft = self._append_charge(folio_dft, charge_type="Room", amount=118000, posting_date=d(-1), stay_date=d(-1))
			_real_frappe.db.set_value(
				"Folio",
				folio_dft,
				{
					"status": "Closed",
					"invoice_number": None,
					"sales_invoice": "ACC-SINV-R1-DRAFT",
					"tax_total": 0.0,
					"grand_total": 118000.0,
					"balance": 0.0,
					"closed_on": f"{TODAY} 12:00:00",
				},
				update_modified=False,
			)

			sis = {
				"ACC-SINV-R1-FINAL": _fake_sales_invoice(
					"ACC-SINV-R1-FINAL",
					folio_name=folio_ok,
					net_total=211864.41,
					total_taxes=38135.59,
					grand_total=250000.0,
					currency="UGX",
					docstatus=1,
					items=[{"item_code": "ITEM-ROOM", "source_ref": c_ok, "net_amount": 211864.41, "amount": 250000.0}],
					taxes=[
						{
							"charge_type": "On Net Total",
							"account_head": "VAT - THL",
							"description": "VAT 18%",
							"rate": 18.0,
							"tax_amount": 38135.59,
							"tax_amount_after_discount_amount": 38135.59,
							"included_in_print_rate": 1,
							"item_wise_tax_detail": json.dumps({"ITEM-ROOM": [18.0, 38135.59]}),
						}
					],
				),
				"ACC-SINV-R1-CANCELLED": _fake_sales_invoice(
					"ACC-SINV-R1-CANCELLED",
					folio_name=folio_can,
					net_total=211864.41,
					total_taxes=38135.59,
					grand_total=250000.0,
					currency="UGX",
					docstatus=2,
					items=[{"item_code": "ITEM-ROOM", "source_ref": c_can, "net_amount": 211864.41, "amount": 250000.0}],
					taxes=[],
				),
				"ACC-SINV-R1-DRAFT": _fake_sales_invoice(
					"ACC-SINV-R1-DRAFT",
					folio_name=folio_dft,
					net_total=100000.0,
					total_taxes=18000.0,
					grand_total=118000.0,
					currency="UGX",
					docstatus=0,
					items=[{"item_code": "ITEM-ROOM", "source_ref": c_dft, "net_amount": 100000.0, "amount": 118000.0}],
					taxes=[],
				),
			}
			real_get_doc = _real_frappe.get_doc
			real_exists = _real_frappe.db.exists
			real_get_all = _real_frappe.get_all
			with (
				patch(
					"frappe.get_doc",
					side_effect=lambda dt, nm=None, *a, **k: (
						sis[nm] if dt == "Sales Invoice" and nm in sis else real_get_doc(dt, nm, *a, **k)
					),
				),
				patch(
					"frappe.db.exists",
					side_effect=lambda dt, nm=None, *a, **k: (
						True if dt == "DocType" and nm == "Sales Invoice" else real_exists(dt, nm, *a, **k)
					),
				),
				patch(
					"frappe.get_all",
					side_effect=lambda dt, *a, **k: [] if dt == "Sales Invoice" else real_get_all(dt, *a, **k),
				),
			):
				exported = accounting.export_invoices(PROP_BRIDGE, TODAY, TODAY)

			self.assertEqual([r["invoice_number"] for r in exported["rows"]], ["ACC-SINV-R1-FINAL"])
			self.assertEqual(exported["totals"]["invoices"], 1)
			self.assertEqual(exported["totals"]["taxable"], 211864.0)
			self.assertEqual(exported["totals"]["total_tax"], 38136.0)
			self.assertEqual(exported["totals"]["grand_total"], 250000.0)

		# ── 19. R1 [P2-1]: books.tax_collected excludes Non-Revenue, TC 9300, and POS transfer reversals ──

		def test_r1_books_tax_collected_excludes_non_revenue_9300_and_pos_transfer_reversals(self):
			res = make_reservation(PROP_BRIDGE, self.rt_ug, TODAY, d(2), status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			# Taxable room charge: 118,000 @ 18% inclusive -> 18,000 VAT
			self._append_charge(folio, charge_type="Room", amount=118000, posting_date=TODAY, stay_date=TODAY)
			# Non-Revenue transaction code (9400 Exchange Difference) -> must NOT impute VAT
			self._append_charge(
				folio,
				charge_type="Exchange Difference",
				amount=59000,
				posting_date=TODAY,
				stay_date=TODAY,
				transaction_code="9400",
			)
			# TC 9300 posted under a non-'Outlet Tip' charge_type -> must NOT impute VAT
			self._append_charge(
				folio,
				charge_type="Misc",
				amount=11800,
				posting_date=TODAY,
				stay_date=TODAY,
				transaction_code="9300",
			)
			# POS outlet transfer + reversal whose reversal row omits source_ref -> must NOT impute negative VAT
			orig_pos = self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="POS Grill Transfer",
				amount=165000,
				posting_date=TODAY,
				stay_date=None,
				source_ref="POS-INV-TAX-REV-1",
			)
			self._append_charge(
				folio,
				charge_type="Food & Beverage",
				description="Reversal of POS Grill Transfer",
				amount=-165000,
				posting_date=TODAY,
				stay_date=None,
				reversal_of=orig_pos,
				source_ref=None,
			)

			with self._bridge_context():
				collected = books.tax_collected(PROP_BRIDGE, TODAY, TODAY)

			self.assertEqual(collected, 18000.0)

			# Standalone SQL remains byte-identical (no extra orig/tc joins)
			res_st = make_reservation(PROP_STAND, self.rt_in, TODAY, d(2), status="Checked In", room=self.r201)
			folio_st = guest_folio(res_st.name)
			self._append_charge(folio_st, charge_type="Room", amount=1000, gst_rate=18, gst_amount=180)
			executed_sql: list[str] = []
			real_sql = _real_frappe.db.sql

			def capture_sql(query, *args, **kwargs):
				executed_sql.append(query)
				return real_sql(query, *args, **kwargs)

			with (
				patch("kamra.erp_bridge.get_bridge_script", return_value=None),
				patch.object(_real_frappe.db, "sql", side_effect=capture_sql),
			):
				st_collected = books.tax_collected(PROP_STAND, TODAY, TODAY)

			self.assertEqual(st_collected, 180.0)
			folio_query = next(q for q in executed_sql if "`tabFolio Charge`" in q)
			self.assertNotIn("`tabTransaction Code`", folio_query)
			self.assertNotIn("fc.reversal_of", folio_query)

		# ── 20. R1 [P2-3]: checked_out_settlements multi-bucket UGX rounding reconciles without false KMR-COF-001 ──

		def test_r1_checked_out_settlements_multi_bucket_ugx_rounding_reconciles(self):
			# Case 1: 250,000 VAT-inclusive Room + 250,000 VAT-inclusive Extra = 500,000 total charged, 76,271 tax
			# Unrounded: 211,864.4068 + 211,864.4068 + 76,271.1864 = 500,000.0000
			# Naive per-bucket 0dp rounding gives 211,864 + 211,864 + 76,271 = 499,999 (false 1 UGX variance!)
			res = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r107)
			folio = guest_folio(res.name)
			self._append_charge(folio, charge_type="Room", amount=250000, posting_date=d(-1), stay_date=d(-1))
			self._append_charge(folio, charge_type="Laundry", amount=250000, posting_date=d(-1), stay_date=d(-1))
			_real_frappe.db.set_value(
				"Folio",
				folio,
				{"grand_total": 500000.0, "payments_total": 500000.0, "balance": 0.0},
				update_modified=False,
			)
			_real_frappe.db.set_value(
				"Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)

			# Case 2: Genuine mismatch (missing tax on a closed folio with submitted SI) MUST still emit KMR-COF-001
			res_bad = make_reservation(PROP_BRIDGE, self.rt_ug, d(-1), TODAY, status="Checked In", room=self.r108)
			folio_bad = guest_folio(res_bad.name)
			c_bad = self._append_charge(folio_bad, charge_type="Room", amount=250000, posting_date=d(-1), stay_date=d(-1))
			self._insert_si(
				"ACC-SINV-R1-BADTAX",
				docstatus=1,
				net_total=211864.41,
				total_taxes=38135.59,
				grand_total=250000.0,
				items=[{"source_ref": c_bad, "net_amount": 211864.41, "amount": 250000.0}],
			)
			_real_frappe.db.set_value(
				"Folio",
				folio_bad,
				{
					"status": "Closed",
					"sales_invoice": "ACC-SINV-R1-BADTAX",
					"tax_total": 0.0,  # corrupted/missing tax on folio header!
					"grand_total": 250000.0,
					"payments_total": 250000.0,
					"balance": 0.0,
				},
				update_modified=False,
			)
			_real_frappe.db.set_value(
				"Reservation", res_bad.name, {"status": "Checked Out", "check_out_business_date": TODAY}
			)

			with self._bridge_context():
				rows = {r["name"]: r for r in audit_pack_details.checked_out_settlements(PROP_BRIDGE, TODAY)}

			good = rows[folio]
			self.assertEqual(good["total_charged"], 500000.0)
			self.assertEqual(good["tax"], 76271.0)
			self.assertEqual(good["identity_variance"], 0.0)
			self.assertNotIn("warning", good)
			self.assertEqual(
				good["room_revenue"] + good["discount"] + good["extras"] + good["levy"]
				+ good["tax"] + good["outlet_transfers"] + good["tips"] + good["opening"] + good["other"],
				good["total_charged"],
			)
			self.assertEqual(good["room_revenue_base"] + good["adjustment"], good["room_revenue"])

			bad = rows[folio_bad]
			self.assertEqual(bad.get("warning"), "KMR-COF-001")
			self.assertEqual(bad["identity_variance"], 38136.0)

		# ── 21. R1 [P3-1]: net_basis.for_property evicts stale cache on determined==0 or non-permission error ──

		def test_r1_for_property_evicts_cache_on_undetermined_or_config_error_without_refresh(self):
			from kamra import net_basis

			readonly_user = ensure_user("kf1.r1.readonly@example.com", ["Revenue Manager"])
			cache_key = f"kamra:net_basis:{PROP_BRIDGE}"

			for case, ctx_kwargs in (
				("determined_0", {"tax_basis_payload": {"label": "VAT", "rate": 18, "inclusive": 1, "determined": 0}}),
				("hsp_tax_002", {"tax_basis_error": _real_frappe.ValidationError("HSP-TAX-002")}),
			):
				with self.subTest(case=case):
					_real_frappe.set_user("Administrator")
					self._clear_net_basis_cache()

					# 1. Warm cache with a valid determined basis
					with self._bridge_context():
						warm = net_basis.for_property(PROP_BRIDGE)
					self.assertEqual(warm.mode, net_basis.BRIDGE_INCLUSIVE)
					self.assertIsNotNone(_real_frappe.cache().get_value(cache_key))

					# 2. Subsequent staff call (refresh=False) observes determined==0 or config error -> MUST evict cache
					if hasattr(_real_frappe.local, "net_basis_cache"):
						delattr(_real_frappe.local, "net_basis_cache")
					with self._bridge_context(**ctx_kwargs):
						degraded = net_basis.for_property(PROP_BRIDGE, refresh=False)
					self.assertEqual(degraded.mode, net_basis.BRIDGE_UNDETERMINED)
					self.assertIsNone(
						_real_frappe.cache().get_value(cache_key),
						f"Stale net_basis cache was not evicted on {case} with refresh=False",
					)

					# 3. Read-only viewer hitting PermissionError must NOT read stale cached basis
					if hasattr(_real_frappe.local, "net_basis_cache"):
						delattr(_real_frappe.local, "net_basis_cache")
					_real_frappe.set_user(readonly_user)
					with self._bridge_context(tax_basis_error=_real_frappe.PermissionError("staff only")):
						ro_basis = net_basis.for_property(PROP_BRIDGE)
					self.assertEqual(ro_basis.mode, net_basis.BRIDGE_UNDETERMINED)
					self.assertTrue(any(w["code"] == "KMR-NET-001" for w in ro_basis.warnings))
