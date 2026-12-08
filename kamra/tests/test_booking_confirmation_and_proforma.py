"""Reservation confirmation and delivery of an issued proforma snapshot."""
from unittest.mock import patch

import frappe

from kamra import api, folio, ledger
from kamra.tests import test_booking_quotation as quotation
from kamra.tests.audit_fixtures import AuditTestCase


class BookingDocuments(AuditTestCase):
	properties = quotation.BookingQuotationTestCase.properties
	_forget_accounts = quotation.BookingQuotationTestCase._forget_accounts
	outgoing_account = quotation.BookingQuotationTestCase.outgoing_account
	as_user = quotation.BookingQuotationTestCase.as_user

	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import PROP_A, TODAY, d, ensure_user, make_guest, make_property, make_reservation, make_room, make_room_type
		self.at(TODAY)
		make_property(PROP_A, business_date=TODAY)
		rt = make_room_type(PROP_A, "STD", base_price=1000)
		make_room(PROP_A, rt, "101")
		self.res = make_reservation(PROP_A, rt, d(5), d(7), guest=make_guest("UT Documents", email=quotation.GUEST_EMAIL))
		ensure_user(quotation.DESK, ["Front Desk"])
		ensure_user(quotation.NIGHT, ["Night Auditor"])
		self.folio = folio.open_folio(self.res)

	def test_confirmation_and_quotation(self):
		bill = frappe.get_doc("Folio", self.folio)
		row = bill.append("payments", {"mode": "Cash", "payment_kind": "Advance", "amount": 100, "posting_date": self.res.check_in_date})
		bill.save(ignore_permissions=True)
		for status in ("Confirmed", "Checked In", "Held"):
			frappe.db.set_value("Reservation", self.res.name, "status", status)
			q = api.booking_quotation(self.res.name)
			if status == "Held":
				self.assertEqual(q["title"], "Booking Quotation")
				self.assertNotIn("confirmation", q)
			else:
				self.assertEqual(q["title"], "Booking Confirmation")
				c = q["confirmation"]
				self.assertEqual(c["deposits"], [{"receipt_no": f"{self.folio}/{row.idx}", "amount": 100}])
				self.assertEqual(c["received"], 100)
				self.assertEqual(c["balance_due"], q["totals"]["total"] - 100)
				self.assertFalse(c["instructions"])

	def test_verified_receipt_number_is_independent_of_entry_read_access(self):
		bill = frappe.get_doc("Folio", self.folio)
		bill.append("payments", {"mode": "Cash", "reference": "PE-7", "payment_kind": "Advance",
			"amount": 110, "posting_date": self.res.check_in_date})
		bill.save(ignore_permissions=True)
		with patch("kamra.receipts._native_link", return_value=("PE-7", True)):
			confirmation = self.as_user(quotation.DESK, api.booking_quotation, self.res.name)["confirmation"]
		self.assertEqual(confirmation["deposits"], [{"receipt_no": "PE-7", "amount": 110}])

	def test_native_bank_instructions(self):
		with patch("frappe.db.exists", return_value=True), patch("frappe.get_all", return_value=[
			frappe._dict(bank="Example Bank", account_name="Hotel", bank_account_no="123", iban="", account=None)
		]) as lookup:
			self.assertIn("123", " ".join(api._booking_payment_instructions("Hotel Co")))
			self.assertTrue(any(c.args[0] == "Bank Account" and c.kwargs["filters"]["company"] == "Hotel Co"
				and c.kwargs["filters"]["is_company_account"] == 1 for c in lookup.call_args_list))

	def test_delivery_permissions(self):
		pf = ledger.generate_proforma(self.folio)["proforma"]
		for method in (api.download_proforma_pdf, api.email_proforma):
			with self.assertRaises(frappe.PermissionError):
				self.as_user(quotation.NIGHT, method, pf)
			with patch("kamra.crs.assert_property_access", side_effect=frappe.PermissionError), self.assertRaises(frappe.PermissionError):
				self.as_user(quotation.DESK, method, pf)

	def test_snapshot_pdf_and_email(self):
		pf = ledger.generate_proforma(self.folio)["proforma"]
		self.outgoing_account()
		def counts():
			return tuple(frappe.db.count(dt) for dt in ("Folio Ledger Entry", "GL Entry") if frappe.db.table_exists(dt))
		before = counts()
		with patch("frappe.utils.pdf.get_pdf", return_value=quotation._blank_pdf()) as pdf:
			api.download_proforma_pdf(pf)
			self.assertIn("Pro forma – estimate only, not a tax invoice", pdf.call_args.args[0])
			self.assertEqual(frappe.local.response.filename, pf + ".pdf")
			out = api.email_proforma(pf)
			self.assertEqual(out["sent_to"], quotation.GUEST_EMAIL)
			comm = frappe.get_doc("Communication", out["communication"])
			self.assertEqual((comm.reference_doctype, comm.reference_name), ("Proforma Folio", pf))
			with self.assertRaisesRegex(frappe.ValidationError, "QUOTE_RECENTLY_SENT"):
				api.email_proforma(pf)
		self.assertEqual(before, counts())
