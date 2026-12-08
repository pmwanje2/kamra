from unittest.mock import patch

import frappe

from kamra import erp_bridge, receipts
from kamra.tests.test_payment_receipt import ReceiptFixture


class TestBillingDocuments(ReceiptFixture):
	def setUp(self):
		super().setUp()
		self._stack.enter_context(patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True))
		self.invoice = dict(name="SI-1", outstanding=42, print_format="Hotel Invoice")
		self.receipt = dict(payment_entry="PE-1", row=1, print_format="Customer Payment Receipt")
		self.requested = [dict(doctype="Payment Entry", name="PE-1"), dict(doctype="Sales Invoice", name="SI-1")]
		load = frappe.get_doc
		def get_doc(dt, *args, **kw):
			if isinstance(dt, str) and dt in ("Sales Invoice", "Payment Entry"):
				return frappe._dict(flags=frappe._dict(customer_receipt={"legend": "COPY 9"}), run_method=lambda *args: None)
			return load(dt, *args, **kw)
		self._stack.enter_context(patch.object(frappe, "get_doc", side_effect=get_doc))
		entry = frappe.get_doc("Folio", self.folio)
		entry.payments[0].payment_entry = "PE-1"
		self._stack.enter_context(patch.object(receipts, "_read_folio", return_value=entry))
		self.result = dict(invoice=self.invoice, receipts=[self.receipt], credit_notes=[])

	def test_missing_script(self):
		with patch.object(erp_bridge, "get_bridge_script", return_value=None), patch.object(erp_bridge, "run_bridge_script") as run:
			self.assertFalse(receipts.billing_documents(self.folio)["available"])
			run.assert_not_called()

	def test_foreign_documents(self):
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print") as render:
			for dt in ("Sales Invoice", "Payment Entry"):
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
					receipts.document_pdf(self.folio, dt, "FOREIGN")
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
					receipts.email_billing_documents(self.folio, [self.requested[0], dict(doctype=dt, name="FOREIGN")])
			render.assert_not_called()

	def test_issue_before_render(self):
		issues = []
		def render(dt, name, fmt, as_pdf, doc):
			doc.run_method("before_print", {})
			self.assertEqual(doc.flags.customer_receipt["legend"], ["ORIGINAL", "COPY 1"][len(issues)])
			self.assertEqual((dt, name, fmt, as_pdf), ("Payment Entry", "PE-1", "Customer Payment Receipt", True))
			issues.append(frappe.db.count("Folio Reprint", {"folio": self.folio}))
			return b"%PDF-1"
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", side_effect=render):
			for _ in range(2):
				receipts.document_pdf(self.folio, "Payment Entry", "PE-1")
			self.assertEqual(issues, [1, 2])

	def test_send_one_email_and_guard_resend(self):
		folio = frappe.get_doc("Folio", self.folio)
		guest = frappe.db.get_value("Reservation", folio.reservation, "guest")
		frappe.db.set_value("Guest", guest, "email", "guest@example.org")
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", return_value=b"%PDF"), patch("frappe.core.doctype.communication.email.make", return_value={"name": "COMM-1"}) as mail:
			receipts.email_billing_documents(self.folio, self.requested)
			args = mail.call_args.kwargs
			self.assertEqual((args["doctype"], args["name"], args["recipients"]), ("Sales Invoice", "SI-1", ["guest@example.org"]))
			self.assertEqual(len(args["attachments"]), 2)
			with self.assertRaises(frappe.ValidationError):
				receipts.email_billing_documents(self.folio, self.requested[::-1], ["guest@example.org"])
			mail.assert_called_once()

	def test_property_refusal_precedes_lookup(self):
		with patch("kamra.crs.assert_property_access", side_effect=frappe.PermissionError), patch.object(erp_bridge, "bridge_call") as bridge:
			with self.assertRaises(frappe.PermissionError):
				receipts.billing_documents(self.folio)
			bridge.assert_not_called()

	def test_email_receipt_after_download_renders_copy_and_links_payment(self):
		self.result["invoice"] = None
		legends = []
		def render(dt, name, fmt, as_pdf, doc):
			doc.run_method("before_print", {})
			legends.append(doc.flags.customer_receipt["legend"])
			return b"%PDF"
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", side_effect=render), patch("frappe.core.doctype.communication.email.make", return_value={"name": "COMM-2"}) as mail:
			receipts.document_pdf(self.folio, "Payment Entry", "PE-1")
			receipts.email_billing_documents(self.folio, self.requested[:1], ["desk@example.org", "DESK@example.org"])
			self.assertEqual(legends, ["ORIGINAL", "COPY 1"])
			self.assertEqual(mail.call_args.kwargs["recipients"], ["desk@example.org"])
			self.assertEqual((mail.call_args.kwargs["doctype"], mail.call_args.kwargs["name"]), ("Payment Entry", "PE-1"))

	def test_disabled_runtime(self):
		with patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=False), patch.object(erp_bridge, "bridge_call") as bridge:
			self.assertFalse(receipts.billing_documents(self.folio)["available"])
			bridge.assert_not_called()

	def test_recipient_sources(self):
		doc = receipts._read_folio(self.folio)
		company = frappe.get_doc(dict(doctype="Corporate Account", company_name=self.folio, contact_email="billing@example.org")).insert()
		frappe.db.set_value("Reservation", doc.reservation, {"company": company.name, "booking_contact_email": "booker@example.org"})
		guest = frappe.db.get_value("Reservation", doc.reservation, "guest")
		frappe.db.set_value("Guest", guest, "email", "guest@example.org")
		with patch.object(erp_bridge, "bridge_call", return_value=self.result):
			self.assertCountEqual(receipts.billing_documents(self.folio)["recipients"],
				["guest@example.org", "booker@example.org", "billing@example.org"])
