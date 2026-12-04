from unittest.mock import patch

from kamra import receipts
import frappe

from kamra import api, cashier
from kamra.folio import open_folio
from kamra.settings import write_kv
from kamra.tests.audit_fixtures import (
	TODAY, AuditTestCase, d, make_property, make_reservation, make_room, make_room_type,
)


class TestPaymentReceipt(AuditTestCase):
	properties = ("UT Receipt",)

	def setUp(self):
		super().setUp()
		self.prop = make_property(self.properties[0], currency="USD", business_date=TODAY)
		rt = make_room_type(self.prop)
		res = make_reservation(self.prop, rt, TODAY, d(1), room=make_room(self.prop, rt, "101"))
		self.folio = open_folio(res)
		cashier.open_session(self.prop, 0)
		self.a = self.pay()

	def pay(self):
		return api.add_folio_payment(self.folio, "Cash", 20, kind="Advance")["payments"][-1]["name"]

	def test_native_advance(self):
		doc = frappe.get_doc("Folio", self.folio)
		doc.payments[-1].payment_entry = "ACC-PAY-001"
		pe = frappe._dict(name="ACC-PAY-001", mode_of_payment="Mobile Money", creation="2026-01-01 09:30:05",
			owner="Administrator", received_amount=35, paid_to_account_currency="USD", docstatus=1)
		get_doc, exists = frappe.get_doc, frappe.db.exists
		def read(dt, *args, **kw):
			if dt == "Folio":
				return doc
			if dt == "Payment Entry":
				return pe
			return get_doc(dt, *args, **kw)
		with patch.object(frappe, "get_doc", side_effect=read), patch.object(frappe.db, "exists",
			side_effect=lambda dt, key, *a, **k: True if "Payment Entry" in (dt, key) else exists(dt, key, *a, **k)), patch.object(frappe, "has_permission", return_value=True):
			result = receipts.payment_receipt(self.folio, self.a)
			h = result["header"]
			self.assertEqual((h["kind"], h["receipt_no"], h["status"], str(h["received_on"])),
				("advance_deposit", pe.name, "original", pe.creation))
			self.assertTrue(h["amount_in_words"])
			self.assertEqual((result["payment"]["mode"], result["payment"]["amount"]), ("Mobile Money", 35))
			r = result["running"]
			self.assertEqual(r["balance_due"], r["stay_total"] - r["paid_to_date"])
			pe.docstatus = 2
			self.assertEqual(receipts.payment_receipt(self.folio, self.a)["header"]["status"], "void")

	def test_per_receipt_print_history(self):
		b = self.pay()
		write_kv(self.prop, "receipt_reprint_reason_required", 1)
		for p in (self.a, b):
			self.assertEqual(receipts.record_receipt_print(self.folio, p)["revision"], 1)
		with self.assertRaises(frappe.ValidationError):
			receipts.record_receipt_print(self.folio, self.a, " ")
		result = receipts.record_receipt_print(self.folio, self.a, "Guest request")
		self.assertEqual((result["revision"], result["status"]), (2, "copy"))

	def test_fallback_and_void(self):
		h = receipts.payment_receipt(self.folio, self.a)["header"]
		self.assertEqual(h["receipt_no"], f"{self.folio}/1")
		doc = frappe.get_doc("Folio", self.folio)
		with patch.object(receipts, "_read_folio", return_value=doc):
			doc.payments[0].transferred_to = "FOLIO-2"
			self.assertEqual(receipts.payment_receipt(self.folio, self.a)["header"]["status"], "void")
			doc.payments[0].transferred_to = None
			doc.append("payments", {"reversal_of": self.a})
			self.assertEqual(receipts.payment_receipt(self.folio, self.a)["header"]["status"], "void")

	def test_access(self):
		with patch.object(frappe, "get_roles", return_value=["Guest"]), self.assertRaises(frappe.PermissionError):
			receipts.payment_receipt(self.folio, self.a)
		doc = frappe.get_doc("Folio", self.folio)
		with patch.object(type(doc), "check_permission", side_effect=frappe.PermissionError) as check:
			with self.assertRaises(frappe.PermissionError):
				receipts.payment_receipt(self.folio, self.a)
			check.assert_called_with("read")
