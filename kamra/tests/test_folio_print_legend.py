"""Integration coverage for printed originals, copies, and pro forma identifiers."""

from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from kamra import api, ledger
from kamra.tests import test_fiscal_folio as fiscal_fixtures
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, make_property


class TestFolioPrintLegend(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A)
		self.folio = frappe.get_doc({"doctype": "Folio", "property": PROP_A}).insert(
			set_name="FOLIO-X"
		).name

	def print_document(self, document, number=None):
		return ledger._insert_folio_reprint(self.folio, PROP_A, number, None, document, None)

	def assert_print(self, document, number, revision, legend):
		result = self.print_document(document, number)
		self.assertEqual(result["revision"], revision)
		self.assertEqual(result["legend"], legend)
		self.assertEqual(frappe.db.get_value("Folio Reprint", result["reprint"], "revision"), revision)

	def test_invoice_copies_and_rebill(self):
		for document in ("Proforma", "Proforma", "Payment Receipt", "Interim Folio"):
			self.print_document(document, "SINV-1")
		self.assert_print("Guest Folio", "SINV-1", 1, "ORIGINAL")
		self.assert_print("Guest Folio", "SINV-1", 2, "COPY 1")
		self.assert_print("Guest Folio", "SINV-1", 3, "COPY 2")
		self.assert_print("Guest Folio", "SINV-2", 1, "ORIGINAL")

	def test_credit_notes_have_independent_counters(self):
		self.print_document("Guest Folio", "CN-1")
		self.assert_print("Credit Note", "CN-1", 1, "ORIGINAL")
		self.assert_print("Credit Note", "CN-2", 1, "ORIGINAL")
		self.assert_print("Credit Note", "CN-1", 2, "COPY 1")

	def test_blank_and_missing_numbers_share_a_counter(self):
		self.assert_print("Payment Receipt", None, 1, "ORIGINAL")
		self.assert_print("Payment Receipt", "", 2, "COPY 1")

	def test_copy_legend(self):
		for revision, expected in enumerate(("ORIGINAL", "ORIGINAL", "COPY 1", "COPY 2")):
			with self.subTest(revision=revision):
				self.assertEqual(ledger.copy_legend(revision), expected)

	def test_history_counts_only_guest_folio_copies(self):
		for document in ("Guest Folio", "Proforma", "Payment Receipt", "Credit Note", "Interim Folio"):
			for _ in range(3):
				self.print_document(document, "SINV-1")
		self.print_document("Guest Folio", "SINV-2")
		rows = ledger.folio_history(PROP_A, query=self.folio)["folios"]
		self.assertEqual([(row.name, row.reprints) for row in rows], [(self.folio, 2)])

	def test_interim_folio_is_a_valid_document(self):
		result = self.print_document("Interim Folio")
		self.assertEqual(frappe.db.get_value("Folio Reprint", result["reprint"], "reprint_of"), "Interim Folio")

	def test_proforma_includes_payments_and_estimated_tax(self):
		basis = {"amount": 18, "label": "VAT", "inclusive": True}
		with patch("kamra.tax_display.estimate", return_value=basis):
			result = ledger.generate_proforma(self.folio)
		self.assertIn("payments", result["invoice"])
		self.assertEqual(result["invoice"]["tax_display"], basis)

	def test_tax_basis_configuration_error(self):
		frappe.get_doc({
			"doctype": "Server Script", "name": "UT Proforma Tax Basis",
			"script_type": "API", "api_method": "hospitality_kamra.tax_basis",
			"script": 'frappe.throw("HSP-TAX-002: Missing invoice tax basis")',
		}).insert(ignore_permissions=True)
		frappe.msgprint("PRE-EXISTING WARNING")
		before = list(frappe.local.message_log)
		self.assertIsNone(ledger.generate_proforma(self.folio)["invoice"]["tax_display"])
		self.assertEqual(frappe.local.message_log, before)

	def test_tax_basis_permission_warning_survives(self):
		def deny(property):
			frappe.throw("Denied", frappe.PermissionError)

		frappe.msgprint("PRE-EXISTING WARNING")
		before = list(frappe.local.message_log)
		with patch("kamra.erp_bridge.is_bridge_active", return_value=True), patch("kamra.pricing.tax_basis", deny):
			self.assertIsNone(ledger.generate_proforma(self.folio)["invoice"]["tax_display"])
		self.assertEqual(frappe.local.message_log, before)

	def test_stay_payments_reconcile_with_security_deposit(self):
		doc = frappe.get_doc("Folio", self.folio)
		for kind, amount in (("Advance", 800000), ("Security Deposit", 100000)):
			doc.append("payments", {"mode": "Cash", "payment_kind": kind, "amount": amount,
				"posting_date": now_datetime().date(), "reference": "Guest transfer"})
		from kamra.folio import _recalculate

		_recalculate(doc)
		doc.save()
		self.assertEqual(doc.payments_total, 800000)
		invoice = ledger.generate_proforma(self.folio)["invoice"]
		payments = invoice["payments"]
		self.assertEqual(sum(p["amount"] for p in payments), invoice["folio"]["payments_total"])
		self.assertEqual([(p["amount"], p["mode_label"], p["receipt_no"], p["reference"]) for p in payments],
			[(800000, "Cash", f"{self.folio}/1", "Guest transfer")])

	def test_estimate_adds_exclusive_tax_only(self):
		frappe.db.set_value("Folio", self.folio, {
			"grand_total": 1259536, "payments_total": 800000, "balance": 459536,
		})
		for inclusive, total in ((True, 1259536), (False, 1486252)):
			with self.subTest(inclusive=inclusive), patch("kamra.tax_display.estimate", return_value={
				"inclusive": inclusive, "amount": 192133 if inclusive else 226716, "label": "VAT",
			}):
				estimate = ledger.generate_proforma(self.folio)["invoice"]["estimate"]
				self.assertEqual(estimate["grand_total"], total)
				self.assertEqual(estimate["balance"], total - 800000)

	def test_proforma_names(self):
		names = [
			frappe.get_doc({
				"doctype": "Proforma Folio",
				"property": PROP_A,
				"folio": self.folio,
				"generated_on": now_datetime(),
			}).insert().name
			for _ in range(2)
		]
		self.assertEqual(names, ["PF-FOLIO-X-01", "PF-FOLIO-X-02"])

	def test_interleaved_proformas_ignore_shared_series(self):
		for folio in ("FOLIO-A", "FOLIO-B"):
			frappe.get_doc({"doctype": "Folio", "property": PROP_A}).insert(set_name=folio)
		frappe.db.sql("""INSERT INTO `tabSeries` (name, current) VALUES ('', 198)
		                 ON DUPLICATE KEY UPDATE current = 198""")
		names = [
			frappe.get_doc({
				"doctype": "Proforma Folio", "property": PROP_A,
				"folio": folio, "generated_on": now_datetime(),
			}).insert().name
			for folio in ("FOLIO-A", "FOLIO-B", "FOLIO-A", "FOLIO-B")
		]
		self.assertEqual(names, ["PF-FOLIO-A-01", "PF-FOLIO-B-01", "PF-FOLIO-A-02", "PF-FOLIO-B-02"])

	def test_reprint_folio_is_indexed(self):
		self.assertEqual(frappe.get_meta("Folio Reprint").get_field("folio").search_index, 1)
		self.assertTrue(frappe.db.sql(
			"""SHOW INDEX FROM `tabFolio Reprint` WHERE Column_name = 'folio' AND Seq_in_index = 1"""
		))

	def test_document_numbers_at_public_entry_point(self):
		proformas = [frappe.get_doc({
			"doctype": "Proforma Folio", "property": PROP_A, "folio": self.folio,
			"generated_on": now_datetime(),
		}).insert().name for _ in range(2)]
		notes = ["CN-1", "CN-2"]
		for number in notes:
			frappe.get_doc({
				"doctype": "Credit Note", "property": PROP_A, "folio": self.folio,
				"original_invoice": "SINV-1", "credit_note_number": number,
				"issue_date": now_datetime().date(), "amount": 10, "reason": "Correction",
			}).insert()
		for document, numbers in (("Proforma", proformas), ("Credit Note", notes)):
			for number, revision, legend in (
				(numbers[0], 1, "ORIGINAL"), (numbers[1], 1, "ORIGINAL"), (numbers[0], 2, "COPY 1")
			):
				result = ledger.record_folio_reprint(self.folio, document, internal_number=number)
				self.assertEqual((result["revision"], result["legend"]), (revision, legend))
				self.assertEqual(frappe.db.get_value("Folio Reprint", result["reprint"], "internal_number"), number)

	def test_history_counts_originals_with_legacy_revision_numbers(self):
		for revision, (document, number) in enumerate((
			("Proforma", None), ("Guest Folio", "INV-1"), ("Guest Folio", "INV-1"),
			("Guest Folio", "INV-2"), ("Guest Folio", ""), ("Guest Folio", None),
		), start=1):
			frappe.get_doc({
				"doctype": "Folio Reprint", "folio": self.folio, "property": PROP_A,
				"reprint_of": document, "internal_number": number,
				"printed_on": now_datetime(), "revision": revision,
			}).insert()
		rows = ledger.folio_history(PROP_A, query=self.folio)["folios"]
		self.assertEqual([(row.name, row.reprints) for row in rows], [(self.folio, 2)])

	def test_concurrent_print_conflict_requests_retry(self):
		from pymysql.err import OperationalError

		for conflict in (frappe.QueryDeadlockError(1213, "Deadlock"), OperationalError(1020, "Record changed")):
			with self.subTest(conflict=conflict), patch.object(frappe.db, "sql", side_effect=conflict):
				with self.assertRaisesRegex(frappe.ValidationError, "(?i)retry|try again"):
					self.print_document("Guest Folio", "SINV-1")


class TestClosedFolioPrintLegend(fiscal_fixtures.FiscalStayFixture):
	def test_closed_fiscal_folio_after_non_fiscal_prints(self):
		for document in ("Proforma", "Proforma", "Payment Receipt", "Interim Folio"):
			ledger.record_folio_reprint(self.folio, document)
		self.settle()
		with fiscal_fixtures.FiscalFolioTests.owned_fiscal_reader(self, fiscal_fixtures.FISCALISED):
			def prints():
				return api.folio_invoice(self.folio)["document"]["prints"]

			self.assertEqual(prints(), 0)
			for _ in range(2):
				ledger.record_folio_reprint(self.folio, "Interim Folio")
			self.assertEqual(prints(), 0)
			first = api.reprint_fiscal_folio(self.folio)
			self.assertEqual(prints(), 1)
			second = api.reprint_fiscal_folio(self.folio)
			self.assertEqual(prints(), 2)
		self.assertEqual(first["document"]["number"], fiscal_fixtures.INVOICE)
		self.assertTrue(first["document"]["is_final"])
		self.assertEqual((first["revision"], first["legend"]), (1, "ORIGINAL"))
		self.assertEqual((second["revision"], second["legend"]), (2, "COPY 1"))

	def test_fully_credited_invoice_is_void(self):
		self.settle()
		gross = frappe.db.get_value("Folio", self.folio, "grand_total")
		ledger.issue_credit_note(self.folio, gross / 2, "Partial adjustment")
		self.assertFalse(api.folio_invoice(self.folio)["document"]["is_void"])
		ledger.issue_credit_note(self.folio, gross / 2, "Reverse remaining charges")
		self.assertTrue(api.folio_invoice(self.folio)["document"]["is_void"])
