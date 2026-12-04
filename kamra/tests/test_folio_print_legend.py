"""Integration coverage for printed originals, copies, and pro forma identifiers."""

import frappe
from frappe.utils import now_datetime

from kamra import ledger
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
