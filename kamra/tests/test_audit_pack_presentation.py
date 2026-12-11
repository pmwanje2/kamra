"""RED->GREEN tests for Kamra PR K-PRINT-1 backend presentation & report HTML print styles.

Covers:
- audit_pack_details.room_charges: resolves tabRoom.room_number (including share_room),
  tabRate Plan.rate_plan_name (NOT plan_name, T13), and tabUser.full_name while preserving
  room_id, rate_plan_id, and checked_in_by_id.
- audit_pack_details.checked_out_settlements: resolves tabRoom.room_number (preserving room_id),
  adds stay_type="day_use" on Day-Use stays (is_day_use=1, nights==0) vs "overnight",
  and falls back COALESCE(NULLIF(f.invoice_number,''), f.sales_invoice) when Folio.sales_invoice
  exists, while remaining meta-guarded on standalone sites without sales_invoice (T14).
- audit_pack_details.receipt_detail & by_cashier_tender: resolves tabUser.full_name for
  received_by, posted_by, and by_cashier_tender.posted_by with fallback to the raw user ID,
  while preserving *_id fields and leaving cashier_breakdown grouping by user ID intact.
- custom_reports._page_html / _table_html / _to_html: emits compact @media print styles
  (thead repeat, tr break-inside: avoid, td.num/th.num nowrap + tabular-nums, word-boundary wrap)
  and @page { size: A4 landscape } ONLY when >= 9 columns (no size declaration for < 9 columns).
"""

from __future__ import annotations

import ast
import html as html_lib
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


def _load_custom_report_html_helpers() -> dict:
	"""Load _tr, _table_html, _page_html, _to_html from kamra/custom_reports.py without requiring a Frappe site."""
	src = KAMRA / "custom_reports.py"
	tree = ast.parse(src.read_text(encoding="utf-8"))
	by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
	wanted = ("_tr", "_table_html", "_page_html", "_to_html", "_comparison_html")
	optional = ("_max_table_columns",)
	nodes = [by_name[name] for name in wanted if name in by_name]
	nodes.extend(by_name[name] for name in optional if name in by_name)
	for node in nodes:
		node.decorator_list = []

	frappe_stub = SimpleNamespace(
		utils=SimpleNamespace(escape_html=lambda s: html_lib.escape(str(s), quote=True)),
	)
	ns = {
		"re": re,
		"frappe": frappe_stub,
		"_": lambda text, lang=None: text,
	}
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(src), "exec"), ns)
	return ns


class TestCustomReportsPrintHtmlSiteless(unittest.TestCase):
	"""Siteless tests for kamra/custom_reports.py _page_html & _table_html print rules."""

	def setUp(self):
		self.helpers = _load_custom_report_html_helpers()

	def _payload(self, num_cols: int) -> dict:
		cols = [{"id": "guest", "label": "Guest", "type": "string"}]
		for i in range(1, num_cols):
			cols.append({"id": f"c{i}", "label": f"Col {i}", "type": "number"})
		row = {"guest": "David Okello", **{f"c{i}": 1000 * i for i in range(1, num_cols)}}
		return {
			"title": "Revenue Detail",
			"property": "Tankhill Inn By SEB",
			"from_date": "2026-12-10",
			"to_date": "2026-12-10",
			"row_count": 1,
			"columns": cols,
			"rows": [row],
		}

	def test_table_html_marks_numeric_headers_and_cells_with_num_class(self):
		html = self.helpers["_table_html"](self._payload(4), "en")
		self.assertIn("<th>Guest</th>", html)
		self.assertIn('<th class="num">Col 1</th>', html)
		self.assertIn("<td>David Okello</td>", html)
		self.assertIn('<td class="num">1000</td>', html)

	def test_page_html_print_styles_and_auto_landscape_threshold(self):
		narrow_html = self.helpers["_to_html"](self._payload(8), "en")
		self.assertIn("@page", narrow_html)
		self.assertIn("margin: 12mm", narrow_html)
		self.assertIn("display: table-header-group", narrow_html)
		self.assertIn("break-inside: avoid", narrow_html)
		self.assertIn("white-space: nowrap", narrow_html)
		self.assertIn("font-variant-numeric: tabular-nums", narrow_html)
		self.assertIn("overflow-wrap: break-word", narrow_html)
		# < 9 columns MUST NOT declare any @page size (keeps browser Layout picker live)
		self.assertNotRegex(narrow_html, r"@page\s*\{[^}]*\bsize\s*:")

		wide_html = self.helpers["_to_html"](self._payload(9), "en")
		self.assertRegex(wide_html, r"@page\s*\{[^}]*\bsize\s*:\s*A4\s+landscape\b")

		# Direct _page_html call (e.g., statements/proforma/packs) infers width from table headers too
		direct_wide_body = self.helpers["_table_html"](self._payload(10), "en")
		direct_wide = self.helpers["_page_html"]("Wide Report", "meta", direct_wide_body, "en")
		self.assertRegex(direct_wide, r"@page\s*\{[^}]*\bsize\s*:\s*A4\s+landscape\b")

		direct_narrow_body = self.helpers["_table_html"](self._payload(5), "en")
		direct_narrow = self.helpers["_page_html"]("Narrow Report", "meta", direct_narrow_body, "en")
		self.assertNotRegex(direct_narrow, r"@page\s*\{[^}]*\bsize\s*:")

	def test_audit_pack_details_has_no_sql_fstring_interpolation(self):
		"""P1-1: frappe-sql-format-injection forbids f-strings inside frappe.db.sql(...)."""
		src = (KAMRA / "audit_pack_details.py").read_text(encoding="utf-8")
		tree = ast.parse(src)
		offenders = []
		for node in ast.walk(tree):
			if (
				isinstance(node, ast.Call)
				and isinstance(node.func, ast.Attribute)
				and node.func.attr == "sql"
				and node.args
				and isinstance(node.args[0], ast.JoinedStr)
			):
				offenders.append(node.lineno)
		self.assertEqual(offenders, [], f"frappe.db.sql f-string found at lines {offenders}")

	def test_eval_harness_excludes_print_orientation_storage_key(self):
		"""P1-2: eval_harness whitelist audit must exclude localStorage prefix kamra.print.orientation."""
		src = (KAMRA / "scripts" / "eval_harness.py").read_text(encoding="utf-8")
		self.assertRegex(
			src,
			r"calls\s*-=\s*\{[^}]*[\"']kamra\.print\.orientation[\"']",
			"eval_harness.py must exclude kamra.print.orientation from frontend endpoint sweep",
		)


try:
	import frappe as _real_frappe
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	from kamra import api as _kamra_api
	from kamra import audit_pack_details as _details
	from kamra import cashier as _kamra_cashier
	from kamra import folio as _kamra_folio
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

	PROP_PRINT = "UT KPrint1 Presentation"

	class TestAuditPackPresentationBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-PRINT-1 presentation queries."""

		properties = (PROP_PRINT,)

		@classmethod
		def setUpClass(cls):
			super().setUpClass()
			ensure_bridge_field("Folio", "sales_invoice")

		def setUp(self):
			super().setUp()
			self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
			make_property(PROP_PRINT, country="Uganda", currency="UGX", business_date=TODAY,
			              gst_mode="Fixed", gst_rate_low=0, gst_rate_high=0, rates_include_tax=1,
			              require_cashier_pin=0)
			self.rt = make_room_type(PROP_PRINT, code="DLX", room_type_name="Deluxe", base_price=250000)
			self.r107 = make_room(PROP_PRINT, self.rt, "107")
			self.r108 = make_room(PROP_PRINT, self.rt, "108")
			self.r109 = make_room(PROP_PRINT, self.rt, "109")

			self.cashier_email = ensure_user("nampomba.kprint1@example.com", ["Front Desk"])
			_real_frappe.db.set_value("User", self.cashier_email, {
				"first_name": "Nampomba", "last_name": "Grace", "full_name": "Nampomba Grace",
			})
			self.poster_email = ensure_user("kato.kprint1@example.com", ["Front Desk"])
			_real_frappe.db.set_value("User", self.poster_email, {
				"first_name": "Kato", "last_name": "Samuel", "full_name": "Kato Samuel",
			})

			existing_plan = _real_frappe.db.get_value("Rate Plan", {"property": PROP_PRINT, "code": "DAYUSE"})
			if existing_plan:
				self.plan = existing_plan
				_real_frappe.db.set_value("Rate Plan", self.plan, "rate_plan_name", "Day Use Special")
			else:
				self.plan = _real_frappe.get_doc({
					"doctype": "Rate Plan",
					"property": PROP_PRINT,
					"code": "DAYUSE",
					"rate_plan_name": "Day Use Special",
					"disabled": 0,
				}).insert(ignore_permissions=True).name

		def test_room_charges_resolves_room_number_rate_plan_name_and_user_full_name_preserving_ids(self):
			# Ensure docnames are property-prefixed (not bare numbers/labels)
			self.assertIn(PROP_PRINT, self.r107)
			self.assertIn(PROP_PRINT, self.plan)

			res = make_reservation(
				PROP_PRINT, self.rt, TODAY, d(2), status="Checked In",
				room=self.r107, rate_plan=self.plan,
			)
			_real_frappe.db.set_value("Reservation", res.name, "checked_in_by", self.cashier_email)
			folio = _kamra_folio.open_folio(res)
			_kamra_api.add_folio_charge(folio, "Room", "Night 1", 250000, gst_rate=0)

			# Also add a shared-room charge where share_room points to r108
			res_share = make_reservation(
				PROP_PRINT, self.rt, TODAY, d(2), status="Checked In",
				room=self.r109, rate_plan=self.plan,
			)
			_real_frappe.db.set_value("Reservation", res_share.name, "checked_in_by", self.poster_email)
			folio_share = _kamra_folio.open_folio(res_share)
			_kamra_api.add_folio_charge(folio_share, "Room", "Shared night", 150000, gst_rate=0)
			_real_frappe.db.set_value(
				"Folio Charge", {"parent": folio_share, "charge_type": "Room"}, "share_room", self.r108,
			)

			rows = {r["reservation"]: r for r in _details.room_charges(PROP_PRINT, TODAY)}
			row1 = rows[res.name]
			self.assertEqual(row1["room"], "107")
			self.assertEqual(row1["room_id"], self.r107)
			self.assertEqual(row1["rate_plan"], "Day Use Special")
			self.assertEqual(row1["rate_plan_id"], self.plan)
			self.assertEqual(row1["checked_in_by"], "Nampomba Grace")
			self.assertEqual(row1["checked_in_by_id"], self.cashier_email)

			row2 = rows[res_share.name]
			self.assertEqual(row2["room"], "108")
			self.assertEqual(row2["room_id"], self.r108)
			self.assertEqual(row2["checked_in_by"], "Kato Samuel")
			self.assertEqual(row2["checked_in_by_id"], self.poster_email)

		def test_checked_out_settlements_room_number_day_use_stay_type_and_sales_invoice_fallback(self):
			# 1. Overnight stay with bridge sales_invoice and empty Folio.invoice_number
			res_overnight = make_reservation(
				PROP_PRINT, self.rt, d(-2), TODAY, status="Checked In", room=self.r107,
			)
			folio_overnight = _kamra_folio.open_folio(res_overnight)
			_kamra_api.add_folio_charge(folio_overnight, "Room", "Night", 1694915, gst_rate=0)
			_real_frappe.db.set_value("Folio", folio_overnight, {
				"invoice_number": "", "sales_invoice": "ACC-SINV-2026-00045",
			})
			_real_frappe.db.set_value("Reservation", res_overnight.name, {
				"status": "Checked Out", "check_out_business_date": TODAY, "is_day_use": 0,
			})

			# 2. Day-Use stay (is_day_use=1, arrival == departure -> nights == 0)
			res_day_use = make_reservation(
				PROP_PRINT, self.rt, TODAY, TODAY, status="Checked In", room=self.r108, is_day_use=1,
			)
			folio_day_use = _kamra_folio.open_folio(res_day_use)
			_kamra_api.add_folio_charge(folio_day_use, "Room", "Day use", 250000, gst_rate=0)
			_real_frappe.db.set_value("Folio", folio_day_use, {
				"invoice_number": None, "sales_invoice": "ACC-SINV-2026-00047",
			})
			_real_frappe.db.set_value("Reservation", res_day_use.name, {
				"status": "Checked Out", "check_out_business_date": TODAY, "is_day_use": 1,
			})

			# 3. Standalone-numbered folio keeps explicit invoice_number ahead of sales_invoice
			res_explicit = make_reservation(
				PROP_PRINT, self.rt, d(-1), TODAY, status="Checked In", room=self.r109,
			)
			folio_explicit = _kamra_folio.open_folio(res_explicit)
			_kamra_api.add_folio_charge(folio_explicit, "Room", "Night", 300000, gst_rate=0)
			_real_frappe.db.set_value("Folio", folio_explicit, {
				"invoice_number": "INV-LOCAL-001", "sales_invoice": "ACC-SINV-IGNORED",
			})
			_real_frappe.db.set_value("Reservation", res_explicit.name, {
				"status": "Checked Out", "check_out_business_date": TODAY, "is_day_use": 0,
			})

			rows = {r["name"]: r for r in _details.checked_out_settlements(PROP_PRINT, TODAY)}

			ov = rows[folio_overnight]
			self.assertEqual(ov["room"], "107")
			self.assertEqual(ov["room_id"], self.r107)
			self.assertEqual(ov["nights"], 2)
			self.assertEqual(ov["stay_type"], "overnight")
			self.assertEqual(ov["invoice_number"], "ACC-SINV-2026-00045")

			du = rows[folio_day_use]
			self.assertEqual(du["room"], "108")
			self.assertEqual(du["room_id"], self.r108)
			self.assertEqual(du["nights"], 0)
			self.assertEqual(du["stay_type"], "day_use")
			self.assertEqual(du["invoice_number"], "ACC-SINV-2026-00047")

			ex = rows[folio_explicit]
			self.assertEqual(ex["room"], "109")
			self.assertEqual(ex["invoice_number"], "INV-LOCAL-001")

		def test_checked_out_settlements_invoice_fallback_is_meta_guarded_on_standalone(self):
			res = make_reservation(
				PROP_PRINT, self.rt, d(-1), TODAY, status="Checked In", room=self.r107,
			)
			folio = _kamra_folio.open_folio(res)
			_kamra_api.add_folio_charge(folio, "Room", "Night", 250000, gst_rate=0)
			_real_frappe.db.set_value("Folio", folio, "invoice_number", "INV-STANDALONE-9")
			_real_frappe.db.set_value("Reservation", res.name, {
				"status": "Checked Out", "check_out_business_date": TODAY,
			})

			real_get_meta = _real_frappe.get_meta
			real_sql = _real_frappe.db.sql
			seen_sql: list[str] = []

			def fake_get_meta(doctype, *args, **kwargs):
				meta = real_get_meta(doctype, *args, **kwargs)
				if doctype == "Folio":
					return SimpleNamespace(has_field=lambda field: False if field == "sales_invoice" else meta.has_field(field))
				return meta

			def spy_sql(query, *args, **kwargs):
				seen_sql.append(query)
				return real_sql(query, *args, **kwargs)

			with patch("frappe.get_meta", side_effect=fake_get_meta), patch.object(_real_frappe.db, "sql", side_effect=spy_sql):
				rows = _details.checked_out_settlements(PROP_PRINT, TODAY)

			self.assertTrue(any("tabReservation" in q for q in seen_sql))
			self.assertFalse(any("sales_invoice" in q for q in seen_sql), "standalone query must not reference f.sales_invoice")
			row = next(r for r in rows if r["name"] == folio)
			self.assertEqual(row["invoice_number"], "INV-STANDALONE-9")
			self.assertEqual(row["room"], "107")
			self.assertEqual(row["stay_type"], "overnight")

		def test_receipt_detail_and_by_cashier_tender_resolve_full_name_with_fallback_and_ids(self):
			res = make_reservation(
				PROP_PRINT, self.rt, TODAY, d(2), status="Checked In", room=self.r107,
			)
			folio = guest_folio(res.name)
			_kamra_cashier.open_session(PROP_PRINT, 0)

			p1 = _kamra_api.add_folio_payment(folio, "Cash", 250000)
			p1_name = p1["payments"][-1]["name"]
			_real_frappe.db.set_value(
				"Cashier Transaction", {"folio": folio, "amount": 250000, "kind": "Payment"},
				"posted_by", self.cashier_email,
			)
			_real_frappe.db.set_value(
				"Folio Ledger Entry", {"folio": folio, "source_name": p1_name},
				"posted_by", self.poster_email,
			)

			# Second payment with an unmapped/legacy email to verify graceful fallback
			p2 = _kamra_api.add_folio_payment(folio, "Card", 100000, reference="CARD-99")
			p2_name = p2["payments"][-1]["name"]
			_real_frappe.db.set_value(
				"Cashier Transaction", {"folio": folio, "amount": 100000, "kind": "Payment"},
				"posted_by", "legacy.cashier@example.org",
			)
			_real_frappe.db.set_value(
				"Folio Ledger Entry", {"folio": folio, "source_name": p2_name},
				"posted_by", "legacy.poster@example.org",
			)

			detail = _details.receipt_detail(PROP_PRINT, TODAY)
			by_receipt = {r["receipt"]: r for r in detail["receipts"]}

			r1 = by_receipt[p1_name]
			self.assertEqual(r1["received_by"], "Nampomba Grace")
			self.assertEqual(r1["received_by_id"], self.cashier_email)
			self.assertEqual(r1["posted_by"], "Kato Samuel")
			self.assertEqual(r1["posted_by_id"], self.poster_email)

			r2 = by_receipt[p2_name]
			self.assertEqual(r2["received_by"], "legacy.cashier@example.org")
			self.assertEqual(r2["received_by_id"], "legacy.cashier@example.org")
			self.assertEqual(r2["posted_by"], "legacy.poster@example.org")
			self.assertEqual(r2["posted_by_id"], "legacy.poster@example.org")

			by_tender = {(row["posted_by_id"], row["mode"]): row for row in detail["by_cashier_tender"]}
			self.assertEqual(by_tender[(self.cashier_email, "Cash")]["posted_by"], "Nampomba Grace")
			self.assertEqual(by_tender[(self.cashier_email, "Cash")]["home_amount"], 250000.0)
			self.assertEqual(by_tender[("legacy.cashier@example.org", "Card")]["posted_by"], "legacy.cashier@example.org")
			self.assertEqual(by_tender[("legacy.cashier@example.org", "Card")]["home_amount"], 100000.0)

		def test_presentation_fallback_branches_and_overnight_day_use(self):
			"""P3-7: empty room_number, empty rate_plan_name, empty full_name / NULL checked_in_by, and is_day_use=1 with nights>0."""
			blank_room = make_room(PROP_PRINT, self.rt, "111")
			_real_frappe.db.set_value("Room", blank_room, "room_number", "")
			blank_rp = _real_frappe.db.get_value("Rate Plan", {"property": PROP_PRINT, "code": "BLNK"})
			if not blank_rp:
				blank_rp = _real_frappe.get_doc({
					"doctype": "Rate Plan",
					"property": PROP_PRINT,
					"code": "BLNK",
					"rate_plan_name": "Temporary",
					"disabled": 0,
				}).insert(ignore_permissions=True).name
			_real_frappe.db.set_value("Rate Plan", blank_rp, "rate_plan_name", "")
			blank_user = ensure_user("blank.fullname@example.com", ["Front Desk"])
			_real_frappe.db.set_value("User", blank_user, "full_name", "")

			res_blank = make_reservation(
				PROP_PRINT, self.rt, d(-1), d(1), status="Checked In",
				room=blank_room, rate_plan=blank_rp,
			)
			_real_frappe.db.set_value("Reservation", res_blank.name, "checked_in_by", blank_user)
			f_blank = guest_folio(res_blank.name)
			_kamra_api.add_folio_charge(f_blank, "Room", "Night", 200000, gst_rate=0)

			res_null_actor = make_reservation(
				PROP_PRINT, self.rt, d(-1), TODAY, status="Checked In",
				room=self.r109, rate_plan=self.plan,
			)
			_real_frappe.db.set_value("Reservation", res_null_actor.name, {
				"checked_in_by": None,
				"is_day_use": 1,
			})
			f_null = guest_folio(res_null_actor.name)
			_kamra_api.add_folio_charge(f_null, "Room", "Overstay night", 220000, gst_rate=0)

			rc_rows = {r["folio"]: r for r in _details.room_charges(PROP_PRINT, TODAY)}
			b = rc_rows[f_blank]
			self.assertEqual(b["room"], blank_room)
			self.assertEqual(b["rate_plan"], blank_rp)
			self.assertEqual(b["checked_in_by"], blank_user)

			n = rc_rows[f_null]
			self.assertIsNone(n["checked_in_by"])

			_real_frappe.db.set_value("Reservation", res_null_actor.name, {
				"status": "Checked Out",
				"check_out_business_date": TODAY,
			})
			co_rows = {r["name"]: r for r in _details.checked_out_settlements(PROP_PRINT, TODAY)}
			self.assertEqual(co_rows[f_null]["nights"], 1)
			self.assertEqual(co_rows[f_null]["stay_type"], "overnight")
