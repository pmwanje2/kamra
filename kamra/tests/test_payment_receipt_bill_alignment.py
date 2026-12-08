from unittest.mock import patch

import frappe

from kamra import receipts
from kamra.tests.audit_fixtures import d
from kamra.tests.test_payment_receipt import ReceiptFixture


class TestBillAlignment(ReceiptFixture):
	def receipt(self):
		return receipts.payment_receipt(self.folio, self.a)

	def test_reference_only_receipt_follows_transfer_without_bridge_column(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		source = frappe.get_doc("Folio", self.folio)
		dest = open_window(reservation=source.reservation)
		child = transfer_folio_payment(source.name, self.a, dest, "Split payment", 5)["target_row"]
		receipts.record_receipt_print(dest, child)
		has_column = frappe.db.has_column
		def standalone(dt, field):
			if (dt, field) == ("Folio Payment", "payment_entry"):
				return False
			return has_column(dt, field)

		with self.bridge() as (row, pe, _), patch.object(frappe.db, "has_column", side_effect=standalone):
			row.payment_entry = None
			row.reference = pe.name
			header = self.receipt()["header"]
			self.assertEqual((header["receipt_no"], header["legend"]), (pe.name, "COPY 1"))

	def reference_transfer(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		source = frappe.get_doc("Folio", self.folio)
		dest = open_window(reservation=source.reservation)
		with self.bridge() as (_, pe, _):
			frappe.db.set_value("Folio Payment", self.a, "reference", pe.name)
		child = transfer_folio_payment(source.name, self.a, dest, "Split payment", 5)["target_row"]
		return frappe.get_doc("Folio", dest), child

	def test_cancelled_reference_transfer_is_void(self):
		dest, child = self.reference_transfer()
		with self.bridge() as (_, pe, _), patch.object(receipts, "_read_folio", return_value=dest):
			pe.docstatus = 2
			self.assertEqual(receipts.payment_receipt(dest.name, child)["header"]["status"], "void")

	def test_source_voucher_print_advances_reference_transfer(self):
		dest, child = self.reference_transfer()
		with self.bridge() as (row, _, _):
			row.payment_entry = None
			self.assertEqual(receipts.record_receipt_print(self.folio, self.a)["legend"], "ORIGINAL")
			with patch.object(receipts, "_read_folio", return_value=dest):
				self.assertEqual(receipts.record_receipt_print(dest.name, child)["legend"], "COPY 1")
			self.assertEqual(receipts.record_receipt_print(self.folio, self.a)["legend"], "COPY 2")

	def test_customer_reference(self):
		with self.bridge() as (row, pe, _):
			pe.kamra_idempotency_key = "retry-123"
			pe.reference_no = "MM-800K-DAY1"
			for row.reference in (pe.name, pe.reference_no):
				self.assertEqual(self.receipt()["payment"]["reference"], pe.reference_no)
			for internal in (pe.name, pe.kamra_idempotency_key, "deposit:123", "folio:123"):
				pe.reference_no = row.reference = internal
				self.assertIsNone(self.receipt()["payment"]["reference"])

	def test_legacy_advance_title(self):
		with self.bridge() as (_, pe, _):
			for offset, title in ((-1, "Advance Deposit Receipt"), (0, "Payment Receipt"), (1, "Payment Receipt")):
				pe.posting_date = d(offset)
				self.assertEqual(self.receipt()["header"]["title"], title)
			pe.kamra_payment_kind = "Advance"
			self.assertEqual(self.receipt()["header"]["title"], "Advance Deposit Receipt")

	def test_running_projection(self):
		with patch("kamra.stay_position.stay_position", return_value=dict(
			total_cost_of_stay=200, received=220, estimated_balance_due=0, credit=20
		)) as project:
			running = self.receipt()["running"]
			project.assert_called_once_with(frappe.db.get_value("Folio", self.folio, "reservation"))
			self.assertEqual([running[k] for k in ("stay_total", "received", "estimated_balance_due", "credit")],
				[200, 220, 0, 20])

	def test_native_issue_counter(self):
		with self.bridge() as (_, pe, permission):
			for name, content in ((pe.name, "[RCPT-ISSUE] Desk"), (pe.name, "Other"), ("OTHER", "[RCPT-ISSUE]")):
				frappe.get_doc(dict(doctype="Comment", reference_doctype="Payment Entry", reference_name=name,
					comment_type="Info", content=content)).db_insert()
			permission.return_value = False
			self.assertEqual(self.receipt()["header"]["legend"], "COPY 1")
			permission.return_value = True
			for revision in (2, 3):
				h = self.receipt()["header"]
				self.assertEqual((h["revision"], h["legend"]), (revision, f"COPY {revision - 1}"))
				log = receipts.record_receipt_print(self.folio, self.a, "Guest request")
				self.assertEqual((log["revision"], log["legend"]), (revision, h["legend"]))
			pe.docstatus = 2
			self.assertEqual(self.receipt()["header"]["legend"], "VOID")

	def test_walk_in_uses_folio_totals(self):
		with self.bridge():
			doc = receipts._read_folio(self.folio)
			doc.reservation = None
			doc.grand_total, doc.payments_total = 60, 75
			with patch("kamra.stay_position.stay_position") as project:
				running = self.receipt()["running"]
			project.assert_not_called()
			self.assertEqual((running["stay_total"], running["paid_to_date"], running["balance_due"], running["credit"]),
				(60, 75, 0, 15))
