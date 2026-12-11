"""RED -> GREEN tests for Kamra PR K-FIGURES-2:
USALI 12th Ed Day-Use, Closed-bill Credit Notes & Rebills, reports.contribution,
budget_vs_actual target_to_date, tape_chart house position (pricing frozen),
room_statistics.forecast_nights + Today tonight & room_discrepancies + manager_flash
outlook, owner_briefing movements, portfolio currency minor-unit rounding,
disabled Room Type supply exclusion from open day onward, and custom_reports hygiene.

Covers §8.1–§8.11 of the K-FIGURES-2 specification.
"""

from __future__ import annotations

import ast
import csv
import re
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


class TestKpiParitySiteless(unittest.TestCase):
	"""Siteless contract checks for K-FIGURES-2 (runnable without a Frappe site)."""

	def test_ci_module_manifest_registers_kpi_parity(self):
		manifest = KAMRA / "tests" / "ci_modules.d" / "kg2_dashboards.txt"
		self.assertTrue(manifest.is_file(), "kg2_dashboards.txt must exist")
		lines = [ln.partition("#")[0].strip() for ln in manifest.read_text(encoding="utf-8").splitlines()]
		self.assertIn("test_kpi_parity", [ln for ln in lines if ln])

	def test_credit_note_basis_exports_contract(self):
		from kamra import credit_note_basis

		self.assertTrue(callable(credit_note_basis.closed_bill_allowances))

	def test_day_use_and_forecast_contracts_exported(self):
		rb_src = (KAMRA / "revenue_basis.py").read_text(encoding="utf-8")
		rs_src = (KAMRA / "room_statistics.py").read_text(encoding="utf-8")
		rb_tree = ast.parse(rb_src)
		rs_tree = ast.parse(rs_src)
		rb_assigns = {
			t.id
			for n in rb_tree.body
			if isinstance(n, ast.Assign)
			for t in n.targets
			if isinstance(t, ast.Name)
		}
		rs_assigns = {
			t.id: n.value
			for n in rs_tree.body
			if isinstance(n, ast.Assign)
			for t in n.targets
			if isinstance(t, ast.Name)
		}
		rs_defs = {n.name for n in rs_tree.body if isinstance(n, ast.FunctionDef)}
		self.assertIn("DAY_USE_STAY", rb_assigns)
		self.assertIn("ADR_EXCLUDES_DAY_USE_REVENUE", rs_assigns)
		self.assertIsInstance(rs_assigns["ADR_EXCLUDES_DAY_USE_REVENUE"], ast.Constant)
		self.assertIs(rs_assigns["ADR_EXCLUDES_DAY_USE_REVENUE"].value, True)
		self.assertIn("forecast_nights", rs_defs)

	def test_no_sql_fstring_interpolation_in_credit_note_basis(self):
		"""Semgrep frappe-sql-format-injection forbids f-strings inside frappe.db.sql(...)."""
		path = KAMRA / "credit_note_basis.py"
		self.assertTrue(path.is_file(), "Missing kamra/credit_note_basis.py")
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
		self.assertEqual(offenders, [], f"frappe.db.sql f-string in credit_note_basis.py at lines {offenders}")

	def test_credit_note_basis_avoids_semgrep_identical_is_comparison(self):
		"""Semgrep identical-is-comparison flags `frappe is None` after `try: import frappe / except: frappe = None`."""
		path = KAMRA / "credit_note_basis.py"
		tree = ast.parse(path.read_text(encoding="utf-8"))
		offenders = [
			node.lineno
			for node in ast.walk(tree)
			if isinstance(node, ast.Compare)
			and any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops)
			and isinstance(node.left, ast.Name)
			and node.left.id == "frappe"
		]
		self.assertEqual(offenders, [], f"Use `not frappe` instead of `frappe is None` in credit_note_basis.py at lines {offenders}")

	def test_backend_translation_extractor_recognizes_k_figures_2_runtime_labels(self):
		"""extract_backend_strings must extract runtime report labels so check_backend_translations.py --lang fr passes."""
		import subprocess
		import sys

		proc = subprocess.run(
			[sys.executable, str(KAMRA.parent / "scripts" / "i18n" / "check_backend_translations.py"), "--lang", "fr"],
			cwd=str(KAMRA.parent),
			capture_output=True,
			text=True,
		)
		self.assertEqual(proc.returncode, 0, f"check_backend_translations.py --lang fr failed:\n{proc.stdout}\n{proc.stderr}")

	def test_backend_translation_csvs_cover_k_figures_2_messages(self):
		required = (
			"Revenue total (net of VAT)",
			"Order total (as rung)",
			"Outlet sales are reported from ERP POS",
			"POS & Outlets",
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
	from frappe.utils import add_days, getdate

	from kamra import (
		api,
		audit_report,
		books,
		custom_reports,
		dashboards,
		kpi,
		ledger,
		manager_period,
		pricing,
		reports,
		room_statistics,
		room_supply,
		rooms,
	)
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

	PROP_UGX = "UT KF2 Bridge UGX"
	PROP_USD = "UT KF2 Standalone USD"

	class TestKpiParityBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for Kamra PR K-FIGURES-2."""

		properties = (PROP_UGX, PROP_USD)

		@classmethod
		def setUpClass(cls):
			super().setUpClass()
			cls._created_custom_fields: list[tuple[str, str]] = []
			cls._created_si_tables = False
			cls._added_si_columns: list[str] = []

			for dt, fieldname in (("Folio", "sales_invoice"), ("Folio Charge", "source_ref")):
				if not _real_frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fieldname}):
					ensure_bridge_field(dt, fieldname)
					cls._created_custom_fields.append((dt, fieldname))

			if _real_frappe.db.exists("DocType", "Sales Invoice"):
				from frappe.custom.doctype.custom_field.custom_field import create_custom_field

				for dt, fn, label in (
					("Sales Invoice", "kamra_ref", "Kamra Ref"),
					("Sales Invoice", "kamra_rebill_of", "Kamra Rebill Of"),
					("Sales Invoice Item", "source_ref", "Source Ref"),
				):
					if not _real_frappe.db.has_column(dt, fn):
						create_custom_field(
							dt,
							{
								"fieldname": fn,
								"fieldtype": "Data",
								"label": label,
								"read_only": 1,
								"no_copy": 1,
							},
						)
						_real_frappe.clear_cache(doctype=dt)
						cls._created_custom_fields.append((dt, fn))
			elif not _real_frappe.db.table_exists("Sales Invoice"):
				_real_frappe.db.sql_ddl(
					"""
					CREATE TABLE `tabSales Invoice` (
						`name` VARCHAR(140) NOT NULL PRIMARY KEY,
						`docstatus` INT(1) NOT NULL DEFAULT 0,
						`is_return` INT(1) NOT NULL DEFAULT 0,
						`return_against` VARCHAR(140) DEFAULT NULL,
						`posting_date` DATE DEFAULT NULL,
						`kamra_ref` VARCHAR(140) DEFAULT NULL,
						`kamra_rebill_of` VARCHAR(140) DEFAULT NULL,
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
			else:
				for col, spec in (
					("is_return", "INT(1) NOT NULL DEFAULT 0"),
					("return_against", "VARCHAR(140) DEFAULT NULL"),
					("posting_date", "DATE DEFAULT NULL"),
					("kamra_ref", "VARCHAR(140) DEFAULT NULL"),
					("kamra_rebill_of", "VARCHAR(140) DEFAULT NULL"),
				):
					if not _real_frappe.db.has_column("Sales Invoice", col):
						_real_frappe.db.sql_ddl(f"ALTER TABLE `tabSales Invoice` ADD COLUMN `{col}` {spec}")
						cls._added_si_columns.append(col)

		@classmethod
		def tearDownClass(cls):
			try:
				if cls._created_si_tables:
					_real_frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabSales Invoice Item`")
					_real_frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabSales Invoice`")
				else:
					for col in reversed(cls._added_si_columns):
						if _real_frappe.db.has_column("Sales Invoice", col):
							_real_frappe.db.sql_ddl(f"ALTER TABLE `tabSales Invoice` DROP COLUMN `{col}`")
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
			self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.api", "kamra.reports")
			_real_frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test setup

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

			if not _real_frappe.db.exists("Currency", "USD"):
				_real_frappe.get_doc(
					{
						"doctype": "Currency",
						"currency_name": "USD",
						"symbol": "$",
						"fraction": "Cent",
						"fraction_units": 100,
						"number_format": "#,###.##",
						"enabled": 1,
					}
				).insert(ignore_permissions=True)
			else:
				_real_frappe.db.set_value("Currency", "USD", {"enabled": 1, "fraction_units": 100})

			make_property(
				PROP_UGX,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				rates_include_tax=1,
			)
			make_property(
				PROP_USD,
				country="United States",
				currency="USD",
				business_date=TODAY,
				rates_include_tax=0,
			)
			for p in (PROP_UGX, PROP_USD):
				_real_frappe.cache().delete_value(f"kamra:net_basis:{p}")
				if hasattr(_real_frappe.local, "net_basis_cache"):
					_real_frappe.local.net_basis_cache.clear()
			for dt in ("Credit Note", "Revenue Budget", "POS Order"):
				_real_frappe.db.delete(dt, {"property": ("in", (PROP_UGX, PROP_USD))})

		def tearDown(self):
			_real_frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore
			if self._inserted_sis and _real_frappe.db.table_exists("Sales Invoice"):
				_real_frappe.db.sql(
					"DELETE FROM `tabSales Invoice Item` WHERE parent IN %(names)s",
					{"names": tuple(self._inserted_sis)},
				)
				_real_frappe.db.sql(
					"DELETE FROM `tabSales Invoice` WHERE name IN %(names)s",
					{"names": tuple(self._inserted_sis)},
				)
			for dt in ("Credit Note", "Revenue Budget", "POS Order"):
				_real_frappe.db.delete(dt, {"property": ("in", (PROP_UGX, PROP_USD))})
			for p in (PROP_UGX, PROP_USD):
				_real_frappe.cache().delete_value(f"kamra:net_basis:{p}")
			super().tearDown()

		def _bridge_stack(self, *, tax_rate=18, inclusive=1, determined=1, pos_url=None):
			stack = ExitStack()
			dummy = SimpleNamespace(name="ut-kf2-bridge")

			def fake_script(method):
				if method in ("hospitality_kamra.tax_basis", "hospitality_kamra.tender_modes"):
					return dummy
				return None

			def fake_bridge_call(method, **form):
				if method == "hospitality_kamra.tax_basis":
					return {
						"label": "VAT 18%",
						"rate": tax_rate,
						"inclusive": inclusive,
						"determined": determined,
						"template": "Uganda VAT 18% Inclusive",
					}
				if method == "hospitality_kamra.erp_books":
					return {"screens": {}, "pos_url": pos_url}
				return None

			stack.enter_context(patch("kamra.erp_bridge.get_bridge_script", side_effect=fake_script))
			stack.enter_context(patch("kamra.erp_bridge.bridge_call", side_effect=fake_bridge_call))
			if pos_url is None:
				stack.enter_context(patch("kamra.erp_books.erp_pos_url", return_value=None))
			else:
				stack.enter_context(patch("kamra.erp_books.erp_pos_url", return_value=pos_url))
			return stack

		def _insert_si(
			self,
			name: str,
			*,
			posting_date: str,
			net_total: float,
			tax: float,
			docstatus: int = 1,
			is_return: int = 0,
			return_against: str | None = None,
			kamra_ref: str | None = None,
			kamra_rebill_of: str | None = None,
		):
			grand_total = net_total + tax
			_real_frappe.db.sql(
				"""
				INSERT INTO `tabSales Invoice`
					(`name`, `docstatus`, `is_return`, `return_against`, `posting_date`,
					 `kamra_ref`, `kamra_rebill_of`, `net_total`, `total_taxes_and_charges`, `grand_total`)
				VALUES (%(n)s, %(ds)s, %(ret)s, %(ra)s, %(pd)s, %(ref)s, %(rb)s, %(net)s, %(tax)s, %(gt)s)
				""",
				{
					"n": name,
					"ds": docstatus,
					"ret": is_return,
					"ra": return_against,
					"pd": posting_date,
					"ref": kamra_ref,
					"rb": kamra_rebill_of,
					"net": net_total,
					"tax": tax,
					"gt": grand_total,
				},
			)
			self._inserted_sis.append(name)

		def _charge(self, folio_name: str, *, posting_date: str, stay_date: str | None, amount: float,
		            charge_type: str = "Room", gst_amount: float = 0.0, **extra) -> str:
			doc = _real_frappe.get_doc("Folio", folio_name)
			row = doc.append(
				"charges",
				{
					"posting_date": posting_date,
					"stay_date": stay_date,
					"charge_type": charge_type,
					"description": extra.pop("description", f"UT {charge_type}"),
					"qty": 1,
					"rate": amount,
					"amount": amount,
					"gst_amount": gst_amount,
					"total": amount + gst_amount,
					"transaction_code": extra.pop("transaction_code", ledger.code_for_charge_type(charge_type)),
					"reservation": extra.pop("reservation", doc.reservation),
					**extra,
				},
			)
			row.db_insert()
			return row.name

		def _payment(self, folio_name: str, *, posting_date: str, mode: str, amount: float,
		             payment_kind: str = "Payment", reference: str = "", **extra) -> str:
			doc = _real_frappe.get_doc("Folio", folio_name)
			row = doc.append(
				"payments",
				{
					"posting_date": posting_date,
					"mode": mode,
					"payment_kind": payment_kind,
					"amount": amount,
					"reference": reference,
					**extra,
				},
			)
			row.db_insert()
			return row.name

		def _make_room(self, prop: str, rt: str, number: str, *, first: str = "2026-01-01",
		               hk: str = "Clean", occ: str = "Vacant") -> str:
			rm = make_room(prop, rt, number)
			_real_frappe.db.set_value(
				"Room", rm, {"inventory_from_date": first, "housekeeping_status": hk, "occupancy_status": occ}
			)
			return rm

		def _make_stay(self, prop: str, rt: str, ci: str, co: str, *, room: str,
		               status: str = "Checked Out", check_out_business_date: str | None = None,
		               is_day_use: int = 0) -> tuple[object, str]:
			"""Create a reservation with an ensured guest folio, then transition to target status."""
			res = make_reservation(prop, rt, ci, co, status="Checked In", room=room, is_day_use=is_day_use)
			folio_name = guest_folio(res.name)
			updates = {}
			if status != "Checked In":
				updates["status"] = status
			if check_out_business_date is not None:
				updates["check_out_business_date"] = check_out_business_date
			if str(ci) < TODAY:
				# Simulate a stay created on its historical business date so
				# manager_period's STATUS_AT_PERIOD_END sees it on `ci`.
				updates["audit_status_history"] = ""
			if updates:
				_real_frappe.db.set_value("Reservation", res.name, updates)
			return res, folio_name

		# ── §8.1 Day-Use under USALI 12th Edition ────────────────────────────

		def test_day_use_excluded_from_sold_and_occupancy(self):
			"""An overnight stay + a day-use stay in the same room on one date gives sold=1, Occ%<=100, day_use_rooms=1."""
			rt = make_room_type(PROP_USD, "STD", base_price=200)
			rm = self._make_room(PROP_USD, rt, "101")
			day = d(-1)

			_, f_over = self._make_stay(PROP_USD, rt, day, TODAY, room=rm, check_out_business_date=TODAY)
			self._charge(f_over, posting_date=day, stay_date=day, amount=200.0)

			_, f_du = self._make_stay(PROP_USD, rt, day, day, room=rm, check_out_business_date=day, is_day_use=1)
			self._charge(f_du, posting_date=day, stay_date=day, amount=80.0)

			p = kpi.period(PROP_USD, day, day)
			self.assertEqual(p["rooms"]["sold"], 1)
			self.assertEqual(p["rooms"]["occupied"], 1)
			self.assertLessEqual(p["rooms"]["occupancy_pct"], 100.0)
			self.assertEqual(p["rooms"]["occupancy_pct"], 100.0)
			self.assertEqual(p["rooms"]["day_use_rooms"], 1)

			# manager_period inherits sold=1 exclusion while preserving its own day_use counter
			audit = audit_report._period(PROP_USD, "Day", day, day, 1)
			self.assertEqual(audit["rooms_sold"], 1)
			self.assertEqual(audit["room_summary"]["sold"], 1)
			self.assertEqual(audit["room_summary"]["day_use"], 1)

			# Active day-use stay on open day is excluded from in_house_by_category
			du_live = make_reservation(PROP_USD, rt, TODAY, TODAY, status="Checked In", room=rm, is_day_use=1)
			rules = room_statistics.category_rules(PROP_USD)
			self.assertEqual(room_statistics.in_house_by_category(rules, PROP_USD, TODAY), {})
			self.assertEqual(kpi.period(PROP_USD, TODAY, TODAY)["rooms"]["occupied"], 0)
			_real_frappe.db.set_value("Reservation", du_live.name, "status", "Checked Out")

		def test_day_use_revenue_in_room_revenue_not_in_adr(self):
			"""Day-use revenue is included in Rooms Revenue & RevPAR, excluded from overnight ADR."""
			rt = make_room_type(PROP_USD, "STD", base_price=200)
			rm1 = self._make_room(PROP_USD, rt, "101")
			self._make_room(PROP_USD, rt, "102")
			day = d(-1)

			_, f_over = self._make_stay(PROP_USD, rt, day, TODAY, room=rm1, check_out_business_date=TODAY)
			self._charge(f_over, posting_date=day, stay_date=day, amount=200.0)

			_, f_du = self._make_stay(PROP_USD, rt, day, day, room=rm1, check_out_business_date=day, is_day_use=1)
			self._charge(f_du, posting_date=day, stay_date=day, amount=80.0)

			p = kpi.period(PROP_USD, day, day)
			self.assertEqual(p["rooms"]["sold"], 1)
			self.assertEqual(p["rooms"]["day_use_rooms"], 1)
			self.assertEqual(p["rooms"]["day_use_revenue"], 80.0)
			self.assertEqual(p["rooms"]["earned"], 280.0)
			self.assertEqual(p["rooms"]["adr"], 200.0)
			self.assertEqual(p["rooms"]["revpar"], 140.0)

			# Also verified on bridge net_basis (118% gross -> net)
			rt_u = make_room_type(PROP_UGX, "STD", base_price=236000)
			rm_u = self._make_room(PROP_UGX, rt_u, "201")
			_, f_ovu = self._make_stay(PROP_UGX, rt_u, day, TODAY, room=rm_u, check_out_business_date=TODAY)
			self._charge(f_ovu, posting_date=day, stay_date=day, amount=236000)
			_, f_duu = self._make_stay(PROP_UGX, rt_u, day, day, room=rm_u, check_out_business_date=day, is_day_use=1)
			self._charge(f_duu, posting_date=day, stay_date=day, amount=118000)

			with self._bridge_stack():
				pu = kpi.period(PROP_UGX, day, day)
			self.assertEqual(pu["rooms"]["sold"], 1)
			self.assertEqual(pu["rooms"]["day_use_rooms"], 1)
			self.assertEqual(pu["rooms"]["day_use_revenue"], 100000.0)
			self.assertEqual(pu["rooms"]["earned"], 300000.0)
			self.assertEqual(pu["rooms"]["adr"], 200000.0)
			self.assertEqual(pu["rooms"]["revpar"], 300000.0)

		def test_overstay_converted_counts_as_overnight(self):
			"""Guard: a day-use booking converted to an overnight stay (check_out > check_in) counts as overnight."""
			rt = make_room_type(PROP_USD, "STD", base_price=200)
			rm = self._make_room(PROP_USD, rt, "101")
			day = d(-1)

			_, f_conv = self._make_stay(
				PROP_USD, rt, day, TODAY, room=rm, check_out_business_date=TODAY, is_day_use=1,
			)
			self._charge(f_conv, posting_date=day, stay_date=day, amount=220.0)

			p = kpi.period(PROP_USD, day, day)
			self.assertEqual(p["rooms"]["sold"], 1)
			self.assertEqual(p["rooms"]["occupied"], 1)
			self.assertEqual(p["rooms"]["earned"], 220.0)
			self.assertEqual(p["rooms"]["adr"], 220.0)
			self.assertEqual(p["rooms"].get("day_use_rooms", 0), 0)
			self.assertEqual(p["rooms"].get("day_use_revenue", 0.0), 0.0)

		# ── §8.2 Closed-bill Credit Notes & Rebills ──────────────────────────

		def test_closed_bill_credit_notes_reduce_revenue_kamra_and_erp(self):
			"""Closed-bill Kamra Credit Notes and ERP SI returns reduce revenue; credit+rebill pairs net cleanly."""
			from kamra import credit_note_basis

			rt = make_room_type(PROP_USD, "STD", base_price=500)
			rm = self._make_room(PROP_USD, rt, "101")
			day = d(-1)

			# 1. Kamra standalone closed-bill Credit Note (no Allowance line on folio)
			_, f_s = self._make_stay(PROP_USD, rt, day, TODAY, room=rm, check_out_business_date=TODAY)
			self._charge(f_s, posting_date=day, stay_date=day, amount=500.0, gst_amount=50.0)
			_real_frappe.db.set_value("Folio", f_s, "status", "Closed")

			cn_doc = _real_frappe.get_doc(
				{
					"doctype": "Credit Note",
					"property": PROP_USD,
					"folio": f_s,
					"original_invoice": "INV-KF2-0001",
					"credit_note_number": "CN-KF2-0001",
					"issue_date": day,
					"amount": 110.0,
					"tax_amount": 10.0,
					"reason": "Rate correction after close",
					"status": "Issued",
				}
			)
			cn_doc.flags.ignore_links = True
			cn_doc.insert(ignore_permissions=True)

			rows_s = credit_note_basis.closed_bill_allowances(PROP_USD, day, day)
			self.assertEqual(len(rows_s), 1)
			self.assertEqual(rows_s[0]["source"], "kamra")
			self.assertEqual((rows_s[0]["net"], rows_s[0]["vat"]), (-100.0, -10.0))

			p_s = kpi.period(PROP_USD, day, day)
			self.assertEqual(p_s["allowances"]["closed_bill_credit_notes"], -100.0)
			self.assertEqual(p_s["total_revenue"], 400.0)

			ar_s = audit_report._period(PROP_USD, "Day", day, day, 1)
			self.assertEqual(ar_s["allowance_breakdown"]["closed_bill_credit_notes"], -100.0)
			self.assertEqual(ar_s["revenue_summary"]["property_net"], 400.0)
			self.assertEqual(ar_s["revenue_summary"]["property_tax"], 40.0)

			pnl_s = books.profit_and_loss(PROP_USD, day, day)
			rev_s = {r["key"]: r["amount"] for r in pnl_s["revenue"]}
			self.assertEqual(rev_s["allowances"], -100.0)
			self.assertEqual(pnl_s["tax_collected"], 40.0)

			flash_s = reports.manager_flash(PROP_USD, day)
			self.assertEqual(flash_s["today"]["allowances"], -100.0)
			self.assertEqual(flash_s["today"]["total_revenue"], 400.0)

			# 2. ERP bridged pure return + credit-and-rebill pair netting
			rt_u = make_room_type(PROP_UGX, "STD", base_price=590000)
			rm_u = self._make_room(PROP_UGX, rt_u, "201")
			_, f_u = self._make_stay(PROP_UGX, rt_u, day, TODAY, room=rm_u, check_out_business_date=TODAY)
			self._charge(f_u, posting_date=day, stay_date=day, amount=590000)
			_real_frappe.db.set_value("Folio", f_u, {"status": "Closed", "sales_invoice": "ACC-SINV-KF2-ORIG"})
			self._insert_si(
				"ACC-SINV-KF2-ORIG",
				posting_date=day,
				net_total=500000,
				tax=90000,
				kamra_ref=f_u,
			)
			# Pure return (-200k net, -36k VAT)
			self._insert_si(
				"ACC-SINV-KF2-RET1",
				posting_date=day,
				net_total=-200000,
				tax=-36000,
				is_return=1,
				return_against="ACC-SINV-KF2-ORIG",
			)
			with self._bridge_stack():
				erp_ret = credit_note_basis.closed_bill_allowances(PROP_UGX, day, day)
				self.assertEqual(len(erp_ret), 1)
				self.assertEqual(erp_ret[0]["source"], "erp")
				self.assertEqual((erp_ret[0]["net"], erp_ret[0]["vat"]), (-200000.0, -36000.0))

				p_ret = kpi.period(PROP_UGX, day, day)
				self.assertEqual(p_ret["allowances"]["closed_bill_credit_notes"], -200000.0)
				self.assertEqual(p_ret["total_revenue"], 300000.0)

				ar_ret = audit_report._period(PROP_UGX, "Day", day, day, 1)
				self.assertEqual(ar_ret["revenue_summary"]["property_net"], 300000.0)
				self.assertEqual(ar_ret["revenue_summary"]["property_tax"], 54000.0)

				flash_ret = reports.manager_flash(PROP_UGX, day)
				self.assertEqual(flash_ret["today"]["allowances"], -200000.0)
				self.assertEqual(flash_ret["today"]["total_revenue"], 300000.0)

				pnl_ret = books.profit_and_loss(PROP_UGX, day, day)
				rev_ret = {r["key"]: r["amount"] for r in pnl_ret["revenue"]}
				self.assertEqual(rev_ret["allowances"], -200000.0)
				self.assertEqual(pnl_ret["tax_collected"], 54000.0)

				# Add a rebill SI (+150k net, +27k VAT) -> pair nets to -50k net, -9k VAT
				self._insert_si(
					"ACC-SINV-KF2-REBILL1",
					posting_date=day,
					net_total=150000,
					tax=27000,
					is_return=0,
					kamra_rebill_of="ACC-SINV-KF2-ORIG",
				)
				erp_pair = credit_note_basis.closed_bill_allowances(PROP_UGX, day, day)
				self.assertEqual(len(erp_pair), 2)
				self.assertEqual(sum(r["net"] for r in erp_pair), -50000.0)
				self.assertEqual(sum(r["vat"] for r in erp_pair), -9000.0)

				p_pair = kpi.period(PROP_UGX, day, day)
				self.assertEqual(p_pair["allowances"]["closed_bill_credit_notes"], -50000.0)
				self.assertEqual(p_pair["total_revenue"], 450000.0)

		def test_erp_return_against_rebill_included_in_closed_bill_allowances(self):
			"""R1 P1(a): submitted ERP return against a rebilled invoice (empty kamra_ref) is included in closed_bill_allowances."""
			from kamra import credit_note_basis

			day = d(-1)
			rt_u = make_room_type(PROP_UGX, "STD", base_price=590000)
			rm_u = self._make_room(PROP_UGX, rt_u, "201")
			_, f_u = self._make_stay(PROP_UGX, rt_u, day, TODAY, room=rm_u, check_out_business_date=TODAY)
			self._charge(f_u, posting_date=day, stay_date=day, amount=590000)
			_real_frappe.db.set_value("Folio", f_u, {"status": "Closed", "sales_invoice": "ACC-SINV-R1A-ROOT"})

			# Root SI -> RET0 -> RB1 (empty kamra_ref) -> RET1 (return against rebill RB1)
			self._insert_si("ACC-SINV-R1A-ROOT", posting_date=day, net_total=500000, tax=90000, kamra_ref=f_u)
			self._insert_si(
				"ACC-SINV-R1A-RET0",
				posting_date=day,
				net_total=-500000,
				tax=-90000,
				is_return=1,
				kamra_ref="",
				return_against="ACC-SINV-R1A-ROOT",
			)
			self._insert_si(
				"ACC-SINV-R1A-RB1",
				posting_date=day,
				net_total=400000,
				tax=72000,
				is_return=0,
				kamra_ref="",
				kamra_rebill_of="ACC-SINV-R1A-ROOT",
			)
			self._insert_si(
				"ACC-SINV-R1A-RET1",
				posting_date=day,
				net_total=-400000,
				tax=-72000,
				is_return=1,
				kamra_ref="",
				return_against="ACC-SINV-R1A-RB1",
			)

			with self._bridge_stack():
				rows = credit_note_basis.closed_bill_allowances(PROP_UGX, day, day)
				docs = [r["document"] for r in rows]
				self.assertEqual(len(docs), len(set(docs)), f"Duplicate allowance rows: {docs}")
				self.assertIn("ACC-SINV-R1A-RET1", docs)
				self.assertEqual(
					set(docs),
					{"ACC-SINV-R1A-RET0", "ACC-SINV-R1A-RB1", "ACC-SINV-R1A-RET1"},
				)
				self.assertEqual(sum(r["net"] for r in rows), -500000.0)
				self.assertEqual(sum(r["vat"] for r in rows), -90000.0)

		def test_second_gen_rebill_resolves_root_folio_property_cycle_safe(self):
			"""R1 P1(b): 2nd-gen rebill (RB2 -> RB1 with submitted return RET1 -> ROOT) resolves root folio property without cross-property leaks or cycle hangs."""
			from kamra import credit_note_basis

			day = d(-1)
			rt_u = make_room_type(PROP_UGX, "STD", base_price=590000)
			rm_u = self._make_room(PROP_UGX, rt_u, "201")
			_, f_u = self._make_stay(PROP_UGX, rt_u, day, TODAY, room=rm_u, check_out_business_date=TODAY)
			self._charge(f_u, posting_date=day, stay_date=day, amount=590000)
			_real_frappe.db.set_value("Folio", f_u, {"status": "Closed", "sales_invoice": "ACC-SINV-R1B-ROOT"})

			# Other property folio chain on the same day must stay isolated
			rt_o = make_room_type(PROP_USD, "STD", base_price=500)
			rm_o = self._make_room(PROP_USD, rt_o, "101")
			_, f_o = self._make_stay(PROP_USD, rt_o, day, TODAY, room=rm_o, check_out_business_date=TODAY)
			self._charge(f_o, posting_date=day, stay_date=day, amount=500.0)
			_real_frappe.db.set_value("Folio", f_o, {"status": "Closed", "sales_invoice": "ACC-SINV-R1B-OTHER-ROOT"})
			self._insert_si("ACC-SINV-R1B-OTHER-ROOT", posting_date=day, net_total=500, tax=50, kamra_ref=f_o)
			self._insert_si(
				"ACC-SINV-R1B-OTHER-RET0",
				posting_date=day,
				net_total=-500,
				tax=-50,
				is_return=1,
				return_against="ACC-SINV-R1B-OTHER-ROOT",
			)
			self._insert_si(
				"ACC-SINV-R1B-OTHER-RB1",
				posting_date=day,
				net_total=400,
				tax=40,
				kamra_ref="",
				kamra_rebill_of="ACC-SINV-R1B-OTHER-ROOT",
			)

			# Malformed cycle without any folio must never infinite-loop or leak into results
			self._insert_si(
				"ACC-SINV-R1B-CYC-A",
				posting_date=day,
				net_total=10000,
				tax=1800,
				kamra_ref="",
				kamra_rebill_of="ACC-SINV-R1B-CYC-B",
			)
			self._insert_si(
				"ACC-SINV-R1B-CYC-B",
				posting_date=day,
				net_total=-10000,
				tax=-1800,
				is_return=1,
				kamra_ref="",
				return_against="ACC-SINV-R1B-CYC-A",
				kamra_rebill_of="ACC-SINV-R1B-CYC-A",
			)

			# Root SI -> RET0 -> RB1 -> RET1 -> RB2 (2nd-gen rebill with empty kamra_ref)
			self._insert_si("ACC-SINV-R1B-ROOT", posting_date=day, net_total=500000, tax=90000, kamra_ref=f_u)
			self._insert_si(
				"ACC-SINV-R1B-RET0",
				posting_date=day,
				net_total=-500000,
				tax=-90000,
				is_return=1,
				kamra_ref="",
				return_against="ACC-SINV-R1B-ROOT",
			)
			self._insert_si(
				"ACC-SINV-R1B-RB1",
				posting_date=day,
				net_total=400000,
				tax=72000,
				is_return=0,
				kamra_ref="",
				kamra_rebill_of="ACC-SINV-R1B-ROOT",
			)
			self._insert_si(
				"ACC-SINV-R1B-RET1",
				posting_date=day,
				net_total=-400000,
				tax=-72000,
				is_return=1,
				kamra_ref="",
				return_against="ACC-SINV-R1B-RB1",
			)
			self._insert_si(
				"ACC-SINV-R1B-RB2",
				posting_date=day,
				net_total=350000,
				tax=63000,
				is_return=0,
				kamra_ref="",
				kamra_rebill_of="ACC-SINV-R1B-RB1",
			)

			with self._bridge_stack():
				rows = credit_note_basis.closed_bill_allowances(PROP_UGX, day, day)
				docs = [r["document"] for r in rows]
				self.assertEqual(len(docs), len(set(docs)), f"Duplicate allowance rows: {docs}")
				self.assertIn("ACC-SINV-R1B-RB2", docs)
				self.assertEqual(
					set(docs),
					{"ACC-SINV-R1B-RET0", "ACC-SINV-R1B-RB1", "ACC-SINV-R1B-RET1", "ACC-SINV-R1B-RB2"},
				)
				self.assertEqual(sum(r["net"] for r in rows), -150000.0)
				self.assertEqual(sum(r["vat"] for r in rows), -27000.0)

				p_b = kpi.period(PROP_UGX, day, day)
				self.assertEqual(p_b["allowances"]["closed_bill_credit_notes"], -150000.0)
				self.assertEqual(p_b["total_revenue"], 350000.0)

				ar_b = audit_report._period(PROP_UGX, "Day", day, day, 1)
				self.assertEqual(ar_b["revenue_summary"]["property_net"], 350000.0)
				self.assertEqual(ar_b["revenue_summary"]["property_tax"], 63000.0)

				pnl_b = books.profit_and_loss(PROP_UGX, day, day)
				self.assertEqual(pnl_b["tax_collected"], 63000.0)

		def test_rebill_of_cancelled_without_return_invoice_is_not_counted(self):
			"""R1 P1(c): rebilling a cancelled-without-return SI (docstatus=2, no return) must not double-count revenue or VAT."""
			from kamra import credit_note_basis

			day = d(-1)
			rt_u = make_room_type(PROP_UGX, "STD", base_price=590000)
			rm_u = self._make_room(PROP_UGX, rt_u, "202")
			_, f_u = self._make_stay(PROP_UGX, rt_u, day, TODAY, room=rm_u, check_out_business_date=TODAY)
			self._charge(f_u, posting_date=day, stay_date=day, amount=590000)
			_real_frappe.db.set_value("Folio", f_u, {"status": "Closed", "sales_invoice": "ACC-SINV-R1-CANCELLED"})

			self._insert_si(
				"ACC-SINV-R1-CANCELLED",
				posting_date=day,
				net_total=500000,
				tax=90000,
				docstatus=2,
				is_return=0,
				kamra_ref=f_u,
			)
			self._insert_si(
				"ACC-SINV-R1-REBILL-NO-RET",
				posting_date=day,
				net_total=500000,
				tax=90000,
				docstatus=1,
				is_return=0,
				kamra_ref="",
				kamra_rebill_of="ACC-SINV-R1-CANCELLED",
			)

			with self._bridge_stack():
				rows = credit_note_basis.closed_bill_allowances(PROP_UGX, day, day)
				self.assertEqual(rows, [])

				p = kpi.period(PROP_UGX, day, day)
				self.assertEqual(p["allowances"]["closed_bill_credit_notes"], 0.0)
				self.assertEqual(p["total_revenue"], 500000.0)

				pnl = books.profit_and_loss(PROP_UGX, day, day)
				rev = {r["key"]: r["amount"] for r in pnl["revenue"]}
				self.assertEqual(rev["allowances"], 0.0)
				self.assertEqual(pnl["tax_collected"], 90000.0)

				ar = audit_report._period(PROP_UGX, "Day", day, day, 1)
				self.assertEqual(ar["revenue_summary"]["property_net"], 500000.0)
				self.assertEqual(ar["revenue_summary"]["property_tax"], 90000.0)

		# ── §8.3 reports.contribution ────────────────────────────────────────

		def test_contribution_matches_custom_report_earned_net(self):
			"""reports.contribution delegates to custom_reports._fetch_contribution (earned net, basis='earned', None share on 0)."""
			rt = make_room_type(PROP_UGX, "STD", base_price=236000)
			rm1 = self._make_room(PROP_UGX, rt, "101")
			rm2 = self._make_room(PROP_UGX, rt, "102")
			day = d(-1)
			future = d(3)

			res1 = make_reservation(PROP_UGX, rt, day, d(1), status="Checked In", room=rm1)
			_real_frappe.db.set_value("Reservation", res1.name, {"source": "OTA", "commission_amount": 20000})
			f1 = guest_folio(res1.name)
			# Earned on day (118,000 gross -> 100,000 net) + advance billed for future (236,000 gross, NOT earned on day)
			self._charge(f1, posting_date=day, stay_date=day, amount=118000)
			self._charge(f1, posting_date=day, stay_date=future, amount=236000)

			# Second stay booked in the window with 0 posted revenue -> must not inflate booked gross
			res2 = make_reservation(PROP_UGX, rt, day, d(1), status="Confirmed", room=rm2)
			_real_frappe.db.set_value("Reservation", res2.name, {"source": "Direct", "amount_after_tax": 999999})

			with self._bridge_stack():
				rep = reports.contribution(PROP_UGX, day, day, by="source")
				custom = custom_reports._fetch_contribution(PROP_UGX, day, day, by="source")

			self.assertEqual(rep["basis"], "earned")
			self.assertEqual(rep["by"], "source")
			self.assertEqual(rep["total"], 100000.0)
			self.assertEqual(rep["rows"], custom)
			self.assertEqual(len(rep["rows"]), 1)
			self.assertEqual(rep["rows"][0]["label"], "OTA")
			self.assertEqual(rep["rows"][0]["revenue"], 100000.0)
			self.assertEqual(rep["rows"][0]["share"], 100.0)

			# Zero-revenue night -> share is None (no `total or 1` hack!)
			rt_u = make_room_type(PROP_USD, "STD", base_price=100)
			rm_u = self._make_room(PROP_USD, rt_u, "301")
			_, f0 = self._make_stay(PROP_USD, rt_u, day, TODAY, room=rm_u, check_out_business_date=TODAY)
			self._charge(f0, posting_date=day, stay_date=day, amount=0.0)
			zero_rep = reports.contribution(PROP_USD, day, day, by="source")
			self.assertEqual(zero_rep["basis"], "earned")
			self.assertEqual(zero_rep["total"], 0.0)
			self.assertEqual(len(zero_rep["rows"]), 1)
			self.assertIsNone(zero_rep["rows"][0]["share"])

		# ── §8.4 budget_vs_actual ────────────────────────────────────────────

		def test_budget_variance_against_target_to_date(self):
			"""budget_vs_actual computes variance/attainment against target_to_date and exposes full_month fields."""
			# Use a fixed 31-day month: 2026-12, with business_date = 2026-12-11 -> 10 elapsed days (Dec 1..10)
			open_day = "2026-12-11"
			_real_frappe.db.set_value("Property", PROP_USD, "business_date", open_day)
			rt = make_room_type(PROP_USD, "STD", base_price=120)
			rm = self._make_room(PROP_USD, rt, "101")
			_, f = self._make_stay(PROP_USD, rt, "2026-12-01", "2026-12-11", room=rm, check_out_business_date="2026-12-11")
			for i in range(10):
				day = str(add_days("2026-12-01", i))
				self._charge(f, posting_date=day, stay_date=day, amount=120.0)

			reports.save_budget(
				PROP_USD,
				"2026-12",
				room_revenue_target=3100.0,
				occupancy_target=80.0,
				adr_target=100.0,
				revpar_target=80.0,
			)
			bva = reports.budget_vs_actual(PROP_USD, "2026-12")
			self.assertEqual((bva["days_elapsed"], bva["total_days"]), (10, 31))
			by_key = {r["key"]: r for r in bva["rows"]}

			rev = by_key["room_revenue"]
			# 10/31 of 3100 = 1000.00; actual = 1200.00 -> variance +200.00, attainment 120%
			self.assertEqual(rev["actual"], 1200.0)
			self.assertEqual(rev["target"], 3100.0)
			self.assertEqual(rev["target_full_month"], 3100.0)
			self.assertEqual(rev["target_to_date"], 1000.0)
			self.assertEqual(rev["variance"], 200.0)
			self.assertEqual(rev["attainment"], 120.0)
			self.assertEqual(rev["variance_full_month"], -1900.0)
			self.assertEqual(rev["attainment_full_month"], 39.0)

			# Rate metrics keep target_to_date == target_full_month
			occ = by_key["occupancy_pct"]
			self.assertEqual(occ["target_to_date"], 80.0)
			self.assertEqual(occ["target_full_month"], 80.0)
			self.assertEqual(occ["variance"], 20.0)
			self.assertEqual(occ["attainment"], 125.0)

		# ── §8.5 tape_chart house position (pricing frozen!) ─────────────────

		def test_tape_chart_overbooked_vs_sellable(self):
			"""With 4 physical rooms and 2 OOO (2 sellable), 3 overnight + 1 day-use gives sold=3 > sellable=2 (overbooked=True)."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rm1 = self._make_room(PROP_USD, rt, "101")
			rm2 = self._make_room(PROP_USD, rt, "102")
			rm3 = self._make_room(PROP_USD, rt, "103")
			rm4 = self._make_room(PROP_USD, rt, "104")
			_real_frappe.db.set_value("Property", PROP_USD, "house_overbooking_limit", 1)

			make_reservation(PROP_USD, rt, TODAY, d(1), status="Confirmed", room=rm1)
			make_reservation(PROP_USD, rt, TODAY, d(1), status="Checked In", room=rm2)
			make_reservation(PROP_USD, rt, TODAY, d(1), status="Held", room=rm3)
			# Add a day-use booking: must NOT inflate sold!
			make_reservation(PROP_USD, rt, TODAY, TODAY, status="Confirmed", room=rm4, is_day_use=1)
			# Rooms 103 & 104 go Out of Order after booking -> sellable drops to 2 while 3 overnight stays remain sold
			_real_frappe.db.set_value("Room", rm3, "housekeeping_status", "Out of Order")
			_real_frappe.db.set_value("Room", rm4, "housekeeping_status", "Out of Order")

			chart = api.tape_chart(PROP_USD, start_date=TODAY, days=1)
			pos = chart["position"][0]
			self.assertEqual(pos["sold"], 3)
			self.assertEqual(pos["sellable"], 2)
			self.assertEqual(pos["capacity"], 4)
			self.assertEqual(pos["limit"], 3)  # sellable (2) + overbooking (1)
			self.assertTrue(pos["overbooked"])
			self.assertEqual(pos["occupancy"], 150.0)
			self.assertEqual(pos["day_use_rooms"], 1)

		def test_tape_chart_does_not_change_pricing_signals(self):
			"""Guard + spy: tape_chart never calls pricing.forecast_sold_rooms/forecast_occupancy, and pricing is unchanged."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rm1 = self._make_room(PROP_USD, rt, "101")
			self._make_room(PROP_USD, rt, "102", hk="Out of Order")
			make_reservation(PROP_USD, rt, TODAY, d(1), status="Confirmed", room=rm1)

			expected_sold = pricing.forecast_sold_rooms(PROP_USD, TODAY)
			expected_occ = pricing.forecast_occupancy(PROP_USD, TODAY)

			with (
				patch("kamra.pricing.forecast_sold_rooms", side_effect=AssertionError("must not call pricing.forecast_sold_rooms")),
				patch("kamra.pricing.forecast_occupancy", side_effect=AssertionError("must not call pricing.forecast_occupancy")),
			):
				chart = api.tape_chart(PROP_USD, start_date=TODAY, days=1)

			self.assertEqual(chart["position"][0]["sold"], 1)
			self.assertEqual(chart["position"][0]["sellable"], 1)
			self.assertEqual(pricing.forecast_sold_rooms(PROP_USD, TODAY), expected_sold)
			self.assertEqual(pricing.forecast_occupancy(PROP_USD, TODAY), expected_occ)

		# ── §8.6 forecast_nights + Today tonight/discrepancies + flash outlook

		def test_today_tonight_equals_dashboard_today(self):
			"""Today payload carries tonight matching forecast_nights/Dashboard and room_discrepancies."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rm1 = self._make_room(PROP_USD, rt, "101", occ="Occupied")
			rm2 = self._make_room(PROP_USD, rt, "102", occ="Vacant")
			rm3 = self._make_room(PROP_USD, rt, "103", occ="Occupied")  # HK Occupied WITHOUT stay!
			self._make_room(PROP_USD, rt, "104", hk="Out of Order", occ="Vacant")

			# rm1: Checked In & HK Occupied (consistent)
			make_reservation(PROP_USD, rt, TODAY, d(2), status="Checked In", room=rm1)
			# rm2: Checked In but HK Vacant (in_house_without_hk_occupied!)
			make_reservation(PROP_USD, rt, TODAY, d(2), status="Checked In", room=rm2)
			# Re-set HK status to Vacant after check-in hook marks room Occupied.
			_real_frappe.db.set_value("Room", rm2, "occupancy_status", "Vacant")
			# Day-use confirmed today -> excluded from tonight.sold, counted in tonight.day_use_rooms
			make_reservation(PROP_USD, rt, TODAY, TODAY, status="Confirmed", room=rm3, is_day_use=1)

			desk_user = "ut-kf2-desk@kamra.local"
			ensure_user(desk_user, ["Front Desk"])

			fn_today = room_statistics.forecast_nights(PROP_USD, TODAY, 1)[0]
			dash_mgr = dashboards.property_dashboard(PROP_USD, TODAY)
			snap = api.front_desk_snapshot(PROP_USD, TODAY)

			_real_frappe.set_user(desk_user)  # nosemgrep: frappe-setuser -- Front Desk check
			try:
				dash_desk = dashboards.property_dashboard(PROP_USD, TODAY)
			finally:
				_real_frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore

			for payload in (dash_mgr, dash_desk, snap):
				self.assertEqual(payload["tonight"], fn_today)
				self.assertEqual(payload["tonight"]["sold"], 2)
				self.assertEqual(payload["tonight"]["sellable"], 3)
				self.assertEqual(payload["tonight"]["occupancy_pct"], 66.7)
				self.assertEqual(payload["tonight"]["day_use_rooms"], 1)
				self.assertEqual(payload["room_discrepancies"]["hk_occupied_without_stay"], ["103"])
				self.assertEqual(payload["room_discrepancies"]["in_house_without_hk_occupied"], ["102"])

			# Tonight equals Dashboard's forecast[0]
			self.assertEqual(dash_mgr["tonight"]["sold"], dash_mgr["forecast"][0]["booked"])
			self.assertEqual(dash_mgr["tonight"]["occupancy_pct"], dash_mgr["forecast"][0]["occupancy_pct"])

		def test_room_discrepancies_includes_active_checked_in_day_use(self):
			"""R1 P2-1(a): active Checked In day-use stay with Occupied room must not flag hk_occupied_without_stay while overnight metrics still exclude day-use."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rm_du = self._make_room(PROP_USD, rt, "101", occ="Vacant")
			make_reservation(PROP_USD, rt, TODAY, TODAY, status="Checked In", room=rm_du, is_day_use=1)
			self.assertEqual(_real_frappe.db.get_value("Room", rm_du, "occupancy_status"), "Occupied")

			disc = dashboards.room_discrepancies(PROP_USD)
			self.assertEqual(disc["hk_occupied_without_stay"], [])
			self.assertEqual(disc["in_house_without_hk_occupied"], [])

			# Overnight occupancy (tonight & in_house_by_category) still excludes day-use
			rules = room_statistics.category_rules(PROP_USD)
			self.assertEqual(room_statistics.in_house_by_category(rules, PROP_USD, TODAY), {})
			dash = dashboards.property_dashboard(PROP_USD, TODAY)
			self.assertEqual(dash["tonight"]["sold"], 0)
			self.assertEqual(dash["tonight"]["day_use_rooms"], 1)
			self.assertEqual(dash["room_discrepancies"]["hk_occupied_without_stay"], [])

		def test_room_discrepancies_expands_composite_sellable_unit_stays(self):
			"""R1 P2-1(b): Checked In composite/sellable-unit stays expand member rooms even when Reservation.room is empty."""
			rt_bed = make_room_type(PROP_USD, "BED", base_price=100)
			rm_a = self._make_room(PROP_USD, rt_bed, "201", occ="Vacant")
			rm_b = self._make_room(PROP_USD, rt_bed, "202", occ="Vacant")
			rt_fam = make_room_type(PROP_USD, "FAM", base_price=250)
			unit = _real_frappe.get_doc(
				{
					"doctype": "Sellable Unit",
					"property": PROP_USD,
					"room_type": rt_fam,
					"unit_name": "UT KF2 Family Suite",
					"unit_kind": "composite",
					"is_active": 1,
					"physical_rooms": [{"room": rm_a}, {"room": rm_b}],
				}
			).insert(ignore_permissions=True)

			stay_comp = make_reservation(PROP_USD, rt_fam, TODAY, d(1), sellable_unit=unit.name)
			api.check_in(stay_comp.name)
			stay_comp.reload()
			self.assertFalse(stay_comp.room)
			for rm in (rm_a, rm_b):
				self.assertEqual(_real_frappe.db.get_value("Room", rm, "occupancy_status"), "Occupied")

			self.assertEqual(
				dashboards.room_discrepancies(PROP_USD),
				{"hk_occupied_without_stay": [], "in_house_without_hk_occupied": []},
			)

			# Also verify sellable_unit fallback when occupied_members snapshot is absent
			_real_frappe.db.delete("Reservation Occupied Room", {"parent": stay_comp.name})
			self.assertEqual(
				dashboards.room_discrepancies(PROP_USD),
				{"hk_occupied_without_stay": [], "in_house_without_hk_occupied": []},
			)

		def test_room_discrepancies_expands_entire_place_stays(self):
			"""R1 P2-1(b): Checked In entire-place Villa stays expand member rooms via occupied_members and entire_place_rooms when Reservation.room is empty."""
			rt_std = make_room_type(PROP_UGX, "STD", base_price=100000)
			rm_v1 = self._make_room(PROP_UGX, rt_std, "301", occ="Vacant")
			rm_v2 = self._make_room(PROP_UGX, rt_std, "302", occ="Vacant")
			rt_vil = make_room_type(PROP_UGX, "VIL", base_price=300000, room_category="Villa")

			stay_vil = make_reservation(PROP_UGX, rt_vil, TODAY, d(1))
			api.check_in(stay_vil.name)
			stay_vil.reload()
			self.assertFalse(stay_vil.room)
			for rm in (rm_v1, rm_v2):
				self.assertEqual(_real_frappe.db.get_value("Room", rm, "occupancy_status"), "Occupied")

			self.assertEqual(
				dashboards.room_discrepancies(PROP_UGX),
				{"hk_occupied_without_stay": [], "in_house_without_hk_occupied": []},
			)

			# Also verify entire_place_rooms fallback when occupied_members snapshot is absent
			_real_frappe.db.delete("Reservation Occupied Room", {"parent": stay_vil.name})
			self.assertEqual(
				dashboards.room_discrepancies(PROP_UGX),
				{"hk_occupied_without_stay": [], "in_house_without_hk_occupied": []},
			)

		def test_occupancy_now_dict_unchanged(self):
			"""Guard: dashboards.occupancy_now preserves its exact 3-key dictionary contract."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			for i in range(4):
				self._make_room(PROP_USD, rt, f"10{i + 1}")
			self._make_room(PROP_USD, rt, "105", hk="Out of Order")

			out = dashboards.occupancy_now(PROP_USD, {"occupied": 3})
			self.assertEqual(out, {"occupied": 3, "sellable": 4, "occupancy_pct": 75.0})

		def test_flash_outlook_equals_dashboard_forecast(self):
			"""manager_flash 7-day outlook agrees exactly with property_dashboard forecast (LIVE_STATUSES, day_use=False, supply)."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rm1 = self._make_room(PROP_USD, rt, "101")
			rm2 = self._make_room(PROP_USD, rt, "102")
			rm3 = self._make_room(PROP_USD, rt, "103")
			rm4 = self._make_room(PROP_USD, rt, "104")
			rm5 = self._make_room(PROP_USD, rt, "105")

			# Mix of Confirmed, Held, Pending Payment, and Day-Use over the next 7 nights
			make_reservation(PROP_USD, rt, d(1), d(4), status="Confirmed", room=rm1)
			make_reservation(PROP_USD, rt, d(1), d(3), status="Held", room=rm2)
			make_reservation(PROP_USD, rt, d(2), d(5), status="Pending Payment", room=rm3)
			make_reservation(PROP_USD, rt, d(2), d(2), status="Confirmed", room=rm4, is_day_use=1)

			# Scheduled Maintenance block on rm5 for day +2..+4 -> sellable drops from 5 to 4 on d(2), d(3)
			_real_frappe.get_doc(
				{
					"doctype": "Room Block",
					"property": PROP_USD,
					"room": rm5,
					"reason": "Maintenance",
					"from_date": d(2),
					"to_date": d(4),
					"block_status": "Active",
				}
			).insert(ignore_permissions=True)

			flash = reports.manager_flash(PROP_USD, TODAY)
			dash = dashboards.property_dashboard(PROP_USD, TODAY)
			self.assertEqual(len(flash["outlook"]), 7)
			for i in range(7):
				ol = flash["outlook"][i]
				fc = dash["forecast"][i + 1]
				with self.subTest(day=ol["date"]):
					self.assertEqual(ol["date"], fc["date"])
					self.assertEqual(ol["booked"], fc["booked"])
					self.assertEqual(ol["occupancy_pct"], fc["occupancy_pct"])
			# Day +2 (index 1 in outlook): 3 overnight (Confirmed+Held+Pending Payment), day-use excluded, 4 sellable -> 75.0%
			self.assertEqual(flash["outlook"][1]["booked"], 3)
			self.assertEqual(flash["outlook"][1]["occupancy_pct"], 75.0)

		# ── §8.7 owner_briefing ──────────────────────────────────────────────

		def test_owner_briefing_counts_checked_in_arrivals_and_departed(self):
			"""owner_briefing counts checked-in arrivals and already-departed checkouts, plus arrivals_due/departures_due."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rms = [self._make_room(PROP_USD, rt, f"10{i + 1}") for i in range(6)]

			# Arrivals on TODAY: 1 Confirmed (due), 1 Checked In (arrived), 1 Cancelled (excluded), 1 No Show (excluded)
			make_reservation(PROP_USD, rt, TODAY, d(2), status="Confirmed", room=rms[0])
			make_reservation(PROP_USD, rt, TODAY, d(2), status="Checked In", room=rms[1])
			make_reservation(PROP_USD, rt, TODAY, d(2), status="Cancelled", room=rms[2])
			make_reservation(PROP_USD, rt, TODAY, d(2), status="No Show", room=rms[3])

			# Departures on TODAY: 1 Checked In due today, 1 Checked Out today
			make_reservation(PROP_USD, rt, d(-2), TODAY, status="Checked In", room=rms[4])
			dep_done = make_reservation(PROP_USD, rt, d(-2), TODAY, status="Checked Out", room=rms[5])
			_real_frappe.db.set_value("Reservation", dep_done.name, "check_out_business_date", TODAY)

			brief = api.owner_briefing(PROP_USD, TODAY)
			self.assertEqual(brief["arrivals_today"], 2)
			self.assertEqual(brief["arrivals_due"], 1)
			self.assertEqual(brief["departures_today"], 2)
			self.assertEqual(brief["departures_due"], 1)

		# ── §8.8 Portfolio currency minor-unit rounding ──────────────────────

		def test_portfolio_rounds_to_currency_minor_unit(self):
			"""Portfolio revenue_today, collections_today, and outstanding keep USD cents and UGX whole units."""
			day = d(-1)
			rt_usd = make_room_type(PROP_USD, "STD", base_price=1234.56)
			rm_usd = self._make_room(PROP_USD, rt_usd, "101")
			res_usd = make_reservation(PROP_USD, rt_usd, day, TODAY, status="Checked In", room=rm_usd)
			f_usd = guest_folio(res_usd.name)
			self._charge(f_usd, posting_date=day, stay_date=day, amount=1234.56)
			self._payment(f_usd, posting_date=day, mode="Cash", amount=1000.25)
			_real_frappe.db.set_value("Folio", f_usd, {"status": "Open", "balance": 234.31})

			rt_ugx = make_room_type(PROP_UGX, "STD", base_price=400000)
			rm_ugx = self._make_room(PROP_UGX, rt_ugx, "201")
			res_ugx = make_reservation(PROP_UGX, rt_ugx, day, TODAY, status="Checked In", room=rm_ugx)
			f_ugx = guest_folio(res_ugx.name)
			self._charge(f_ugx, posting_date=day, stay_date=day, amount=400000.6)
			self._payment(f_ugx, posting_date=day, mode="Cash", amount=250000.4)
			_real_frappe.db.set_value("Folio", f_ugx, {"status": "Open", "balance": 150000.5})

			my_props = [
				{"name": PROP_USD, "business_date": TODAY},
				{"name": PROP_UGX, "business_date": TODAY},
			]
			with patch("kamra.api.my_properties", return_value=my_props):
				port = dashboards.portfolio_dashboard(day)

			by_prop = {r["property"]: r for r in port["properties"]}
			usd = by_prop[PROP_USD]
			self.assertEqual(usd["revenue_today"], 1234.56)
			self.assertEqual(usd["collections_today"], 1000.25)
			self.assertEqual(usd["outstanding"], 234.31)
			self.assertEqual(port["by_currency"]["USD"]["revenue_today"], 1234.56)
			self.assertEqual(port["by_currency"]["USD"]["collections_today"], 1000.25)
			self.assertEqual(port["by_currency"]["USD"]["outstanding"], 234.31)

			ugx = by_prop[PROP_UGX]
			self.assertEqual(ugx["revenue_today"], 400001.0)
			self.assertEqual(ugx["collections_today"], 250000.0)
			self.assertEqual(ugx["outstanding"], 150001.0)

		# ── §8.9 Supply: disabled Room Types ─────────────────────────────────

		def test_supply_excludes_disabled_room_type_from_open_day_only(self):
			"""Disabled Room Types are excluded from open_day onward while closed days preserve history."""
			rt_active = make_room_type(PROP_USD, "ACT", base_price=100)
			rt_disabled = make_room_type(PROP_USD, "DIS", base_price=150)
			self._make_room(PROP_USD, rt_active, "101")
			self._make_room(PROP_USD, rt_active, "102")
			self._make_room(PROP_USD, rt_disabled, "201")
			self._make_room(PROP_USD, rt_disabled, "202")

			closed_day = d(-1)
			# Saved Night Audit Run pack on closed_day with 0 OOO (4 physical, 4 sellable)
			_real_frappe.get_doc(
				{
					"doctype": "Night Audit Run",
					"property": PROP_USD,
					"business_date": closed_day,
					"status": "Completed",
					"report_pack": _real_frappe.as_json({"room_status": {"out_of_order": 0, "out_of_service": 0}}),
				}
			).insert(ignore_permissions=True)

			# Now disable rt_disabled on open day
			_real_frappe.db.set_value("Room Type", rt_disabled, "disabled", 1)

			sup_closed = room_supply.supply(PROP_USD, closed_day, closed_day)
			sup_open = room_supply.supply(PROP_USD, TODAY, TODAY)
			sup_future = room_supply.supply(PROP_USD, d(1), d(1))
			sup_span = room_supply.supply(PROP_USD, closed_day, TODAY)

			self.assertEqual((sup_closed["physical"], sup_closed["sellable"]), (4, 4))
			self.assertEqual((sup_open["physical"], sup_open["sellable"]), (2, 2))
			self.assertEqual((sup_future["physical"], sup_future["sellable"]), (2, 2))
			self.assertEqual((sup_span["physical"], sup_span["sellable"]), (6, 6))

			# rooms._compute_insights matches room_supply for open day and closed day
			ins_open = rooms._compute_insights(PROP_USD, 1, getdate(d(1)), False)
			self.assertEqual(ins_open["summary"]["rooms"], 2)
			self.assertEqual(ins_open["summary"]["sellable_nights"], 2)
			self.assertEqual(ins_open["summary"]["unattributed_ooo_nights"], 0)

			ins_closed = rooms._compute_insights(PROP_USD, 1, getdate(TODAY), False)
			self.assertEqual(ins_closed["summary"]["rooms"], 4)
			self.assertEqual(ins_closed["summary"]["sellable_nights"], 4)
			self.assertEqual(ins_closed["summary"]["unattributed_ooo_nights"], 0)

		# ── §8.10 custom_reports hygiene ─────────────────────────────────────

		def test_custom_occupancy_by_day_equals_kpi_period(self):
			"""custom_reports occupancy_by_day matches kpi.period on closed/open days and forecast_nights on future days."""
			rt = make_room_type(PROP_USD, "STD", base_price=200)
			rm1 = self._make_room(PROP_USD, rt, "101")
			rm2 = self._make_room(PROP_USD, rt, "102")
			closed_day = d(-1)
			future_day = d(1)

			# Closed day: 1 overnight ($200) + 1 day-use ($60) in same room
			_, f_ov = self._make_stay(PROP_USD, rt, closed_day, TODAY, room=rm1, check_out_business_date=TODAY)
			self._charge(f_ov, posting_date=closed_day, stay_date=closed_day, amount=200.0)
			_, f_du = self._make_stay(PROP_USD, rt, closed_day, closed_day, room=rm1, check_out_business_date=closed_day, is_day_use=1)
			self._charge(f_du, posting_date=closed_day, stay_date=closed_day, amount=60.0)

			# Open day: 1 overnight in-house
			make_reservation(PROP_USD, rt, TODAY, d(2), status="Checked In", room=rm1)
			# Future day: 1 additional Confirmed booking on rm2
			make_reservation(PROP_USD, rt, future_day, d(2), status="Confirmed", room=rm2)

			rows = custom_reports._fetch_occupancy_by_day(PROP_USD, closed_day, future_day)
			by_date = {r["date"]: r for r in rows}

			for day in (closed_day, TODAY):
				canon = kpi.period(PROP_USD, day, day)["rooms"]
				r = by_date[day]
				with self.subTest(day=day):
					self.assertEqual(r["rooms_sold"], canon["sold"])
					self.assertEqual(r["occupancy_pct"], canon["occupancy_pct"])
					self.assertEqual(r["day_use_rooms"], canon["day_use_rooms"])
					self.assertEqual(r["adr"], canon["adr"])
					self.assertEqual(r["revpar"], canon["revpar"])

			fc_future = room_statistics.forecast_nights(PROP_USD, future_day, 1)[0]
			r_fut = by_date[future_day]
			self.assertEqual(r_fut["rooms_sold"], fc_future["sold"])
			self.assertEqual(r_fut["occupancy_pct"], fc_future["occupancy_pct"])
			self.assertEqual(r_fut["day_use_rooms"], fc_future["day_use_rooms"])

		def test_folio_charges_totals_only_revenue_rows(self):
			"""folio_charges lists all rows with revenue_kind/is_revenue/net_amount/vat/source_ref/reversal_of and totals only revenue rows."""
			rt = make_room_type(PROP_UGX, "STD", base_price=118000)
			rm = self._make_room(PROP_UGX, rt, "101")
			day = d(-1)
			_, f = self._make_stay(PROP_UGX, rt, day, TODAY, room=rm, check_out_business_date=TODAY)

			# Revenue row: Room 118,000 (bridge inclusive -> 100,000 net, 18,000 VAT)
			c_room = self._charge(f, posting_date=day, stay_date=day, amount=118000, charge_type="Room")
			# Reversal of a voided laundry charge -> nets to 0 (both are revenue rows)
			c_laundry = self._charge(f, posting_date=day, stay_date=day, amount=59000, charge_type="Laundry")
			self._charge(
				f, posting_date=day, stay_date=day, amount=-59000, charge_type="Laundry", reversal_of=c_laundry,
			)
			# Non-revenue rows: Opening Balance (8900), Outlet Tip (9300), Room Levy, POS transfer (source_ref)
			self._charge(f, posting_date=day, stay_date=None, amount=500000, charge_type="Opening Balance", transaction_code="8900")
			self._charge(f, posting_date=day, stay_date=day, amount=20000, charge_type="Outlet Tip", transaction_code="9300")
			self._charge(f, posting_date=day, stay_date=day, amount=10000, charge_type="Room Levy")
			c_pos = self._charge(f, posting_date=day, stay_date=day, amount=165000, charge_type="Food & Beverage")
			_real_frappe.db.set_value("Folio Charge", c_pos, "source_ref", "POS-INV-999")

			with self._bridge_stack():
				payload = custom_reports._run_dataset(PROP_UGX, "folio_charges", day, day)

			self.assertEqual(payload["row_count"], 7)  # complete listing
			col_ids = [c["id"] for c in payload["columns"]]
			for needed in ("revenue_kind", "is_revenue", "net_amount", "vat", "source_ref", "reversal_of"):
				self.assertIn(needed, col_ids)

			rev_rows = [r for r in payload["rows"] if r["is_revenue"]]
			non_rev_rows = [r for r in payload["rows"] if not r["is_revenue"]]
			self.assertEqual(len(rev_rows), 3)
			self.assertEqual(len(non_rev_rows), 4)
			self.assertTrue(any(r["source_ref"] == "POS-INV-999" and not r["is_revenue"] for r in payload["rows"]))
			self.assertTrue(any(r["reversal_of"] == c_laundry for r in payload["rows"]))
			self.assertEqual(payload["totals_label"], "Revenue total (net of VAT)")
			self.assertEqual(payload["totals"]["net_amount"], 100000.0)
			self.assertEqual(payload["totals"]["vat"], 18000.0)
			self.assertNotEqual(payload["totals"]["net_amount"], sum(r["amount"] for r in payload["rows"]))
			self.assertTrue(c_room)

		def test_payments_class_column(self):
			"""payments adds class from collection_basis and totals only direct collection classes (excluding deposits & transfers)."""
			rt = make_room_type(PROP_USD, "STD", base_price=100)
			rm = self._make_room(PROP_USD, rt, "101")
			day = d(-1)
			res = make_reservation(PROP_USD, rt, day, TODAY, status="Checked In", room=rm)
			f = guest_folio(res.name)

			self._payment(f, posting_date=day, mode="Cash", amount=150.0, payment_kind="Payment")
			self._payment(f, posting_date=day, mode="Card", amount=250.0, payment_kind="Payment")
			self._payment(f, posting_date=day, mode="Cash", amount=500.0, payment_kind="Security Deposit")
			self._payment(f, posting_date=day, mode="Cash", amount=300.0, payment_kind="Advance", reference="opening-deposit:DEP-1")
			self._payment(f, posting_date=day, mode="Cash", amount=75.0, payment_kind="Payment", transfer_group_key="PT:X:1")
			self._payment(f, posting_date=day, mode="Direct Bill", amount=400.0, payment_kind="Payment", reference="city-ledger:CL-1")

			payload = custom_reports._run_dataset(PROP_USD, "payments", day, day)
			col_ids = [c["id"] for c in payload["columns"]]
			self.assertIn("class", col_ids)
			self.assertEqual(payload["row_count"], 6)  # deposits & transfers listed
			classes = {r["class"] for r in payload["rows"]}
			self.assertIn("cash", classes)
			self.assertIn("card", classes)
			self.assertIn("folio_transfer", classes)
			self.assertIn("direct_bill", classes)
			# Totals sum ONLY direct collections (150 + 250 = 400), excluding deposits (500 + 300) and transfers (75 + 400)
			self.assertEqual(payload["totals"]["amount"], 400.0)

		def test_pos_orders_excludes_cancelled(self):
			"""pos_orders excludes Cancelled from totals, flags NC, relabels Order total (as rung), and shows ERP POS notice."""
			day = TODAY
			for status, total, nc in (("Delivered", 120.0, 0), ("Delivered", 50.0, 1), ("Cancelled", 900.0, 0)):
				doc = _real_frappe.get_doc(
					{
						"doctype": "POS Order",
						"property": PROP_UGX,
						"status": status,
						"order_total": total,
						"nc": nc,
						**({"nc_authorized_by": "General Manager"} if nc else {}),
					}
				)
				doc.flags.ignore_links = True
				doc.flags.ignore_mandatory = True
				doc.insert(ignore_permissions=True)
				_real_frappe.db.set_value(
					"POS Order",
					doc.name,
					{"creation": f"{day} 12:00:00", "order_total": total},
					update_modified=False,
				)

			# Standalone: no ERP POS notice
			payload = custom_reports._run_dataset(PROP_UGX, "pos_orders", day, day)
			cols = {c["id"]: c["label"] for c in payload["columns"]}
			self.assertEqual(cols["grand_total"], "Order total (as rung)")
			self.assertIn("nc", cols)
			self.assertEqual(payload["row_count"], 3)
			self.assertTrue(any(r["nc"] for r in payload["rows"]))
			self.assertEqual(payload["totals"]["grand_total"], 170.0)
			self.assertIsNone(payload.get("notice"))

			# ERP POS active (bridge + POS URL / profiles): shows notice linking to POS & Outlets
			with self._bridge_stack(pos_url="/pos"):
				erp_payload = custom_reports._run_dataset(PROP_UGX, "pos_orders", day, day)
			self.assertIsNotNone(erp_payload.get("notice"))
			self.assertEqual(erp_payload["notice"]["message"], "Outlet sales are reported from ERP POS")
			self.assertEqual(erp_payload["notice"]["link_label"], "POS & Outlets")
			self.assertTrue(erp_payload["notice"]["link_url"])

		def test_pos_orders_available_in_datasets_and_fnb_pack_when_erp_pos_active(self):
			"""R1 P2-2: when erp_pos_url() is set + bridge active + fnb enabled, list_report_datasets & _pack_sections expose pos_orders (and hide it when fnb is disabled)."""
			# Default property has fnb enabled
			self.assertIn("fnb", api.enabled_modules(PROP_UGX))
			with self._bridge_stack(pos_url="/pos"):
				datasets = custom_reports.list_report_datasets(PROP_UGX)
				dataset_ids = {row["id"] for row in datasets}
				self.assertIn("pos_orders", dataset_ids)
				self.assertNotIn("pos_items", dataset_ids)
				self.assertNotIn("kitchen_times", dataset_ids)

				fnb_sections = custom_reports._pack_sections(PROP_UGX, "fnb")
				fnb_datasets = {sec["dataset"] for sec in fnb_sections}
				self.assertIn("pos_orders", fnb_datasets)
				self.assertEqual(fnb_datasets, {"pos_orders"})

				# Matches _run_dataset availability
				payload = custom_reports._run_dataset(PROP_UGX, "pos_orders", TODAY, TODAY)
				self.assertIsNotNone(payload.get("notice"))

			# When fnb module is disabled on the property, pos_orders remains hidden everywhere
			_real_frappe.db.set_value("Property", PROP_UGX, "enabled_modules", "front-desk,admin")
			self.assertNotIn("fnb", api.enabled_modules(PROP_UGX))
			with self._bridge_stack(pos_url="/pos"):
				disabled_ids = {row["id"] for row in custom_reports.list_report_datasets(PROP_UGX)}
				self.assertNotIn("pos_orders", disabled_ids)
				self.assertEqual(custom_reports._pack_sections(PROP_UGX, "fnb"), [])
				with self.assertRaises(_real_frappe.ValidationError):
					custom_reports._run_dataset(PROP_UGX, "pos_orders", TODAY, TODAY)
