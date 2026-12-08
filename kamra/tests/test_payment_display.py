from frappe.tests import IntegrationTestCase
from unittest.mock import Mock, patch

import frappe



class TestPaymentDisplay(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		from kamra import payment_display as display
		self.endpoint = display.payment_display
		self.row = frappe._dict(name="ROW", mode="Cash", payment_kind="Advance", reference="PE",
			payment_entry="PE", idempotency_key="row-key", posting_date="2030-01-02")
		self.doc = frappe._dict(name="F", property="Hotel", reservation="R", payments=[self.row],
			check_permission=Mock())
		self.pe = frappe._dict(name="PE", kamra_ref="F", docstatus=1, mode_of_payment="Bank", kamra_tender="Wallet",
			kamra_idempotency_key="pe-key", reference_no="AUTH-4")
		self.methods = [frappe._dict(code="Wallet", description="Bank wire", mode_of_payment="Bank")]
		self.enterContext(patch.object(frappe, "get_roles", return_value=["Finance"]))
		self.enterContext(patch.object(frappe, "get_doc", side_effect=lambda dt, *a: self.doc if dt == "Folio" else self.pe))
		self.stay = frappe._dict(status="Checked In", check_in_date="2030-01-02")
		self.enterContext(patch.object(frappe.db, "get_value", side_effect=lambda dt, key, fields, **kw:
			self.pe if dt == "Payment Entry" else self.stay.get(fields) if isinstance(fields, str) else self.stay))
		self.enterContext(patch.object(frappe, "get_meta", return_value=frappe._dict(has_field=lambda field: field == "kamra_ref")))
		def exists(doctype, filters):
			if doctype == "Payment Entry" and isinstance(filters, dict):
				return filters == {"name": self.pe.name, "reference_no": self.pe.reference_no}
			return True
		self.enterContext(patch.object(frappe.db, "exists", side_effect=exists))
		self.allowed = self.enterContext(patch.object(frappe, "has_permission", return_value=True))
		self.enterContext(patch.object(display, "effective_payment_methods", side_effect=lambda prop, enabled_only: [
			method for method in self.methods if not (enabled_only and method.disabled)]))

	def resolve(self):
		# No fixture writes are needed. Reject every SQL statement other than reads.
		sql = frappe.db.sql
		def readonly(query, *args, **kwargs):
			self.assertTrue(str(query).lstrip().lower().startswith(("select", "show", "describe")))
			return sql(query, *args, **kwargs)
		with patch.object(frappe.db, "sql", side_effect=readonly):
			result = self.endpoint("F")["ROW"]
		self.doc.check_permission.assert_called_with("read")
		return result

	def test_mode_precedence(self):
		self.assertEqual(self.resolve()["mode_label"], "Wallet")
		self.pe.kamra_tender = "  "
		self.assertEqual(self.resolve()["mode_label"], "Bank wire")
		self.methods.append(frappe._dict(code="Other", description="Other bank", mode_of_payment="Bank"))
		self.assertEqual(self.resolve()["mode_label"], "Bank")
		self.pe.mode_of_payment = None
		self.assertEqual(self.resolve()["mode_label"], "Cash")

	def test_business_date_and_explicit_kind(self):
		self.assertEqual(self.resolve()["display_kind"], "Payment")
		self.row.posting_date = "2030-01-01"
		self.assertEqual(self.resolve()["display_kind"], "Deposit")
		self.row.posting_date = "2030-01-03"
		self.pe.kamra_payment_kind = "Advance"
		self.assertEqual(self.resolve()["display_kind"], "Deposit")
		self.row.payment_kind = "Refund"
		self.assertEqual(self.resolve()["display_kind"], "Refund")

	def test_customer_reference(self):
		self.row.reference = "customer"
		self.assertEqual(self.resolve()["reference"], "customer")
		for internal in ("PE", "row-key", "pe-key", "deposit:123", "folio:456"):
			self.row.reference = internal
			self.pe.reference_no = "AUTH-4"
			self.assertEqual(self.resolve()["reference"], "AUTH-4")
			self.pe.reference_no = internal
			self.assertIsNone(self.resolve()["reference"])

	def test_unreadable_entry(self):
		def denied(*args, **kwargs):
			frappe.local.message_log = [{"message": "bridge"}]
			raise frappe.PermissionError
		self.allowed.side_effect = denied
		self.enterContext(patch.object(frappe.local, "message_log", [{"message": "Earlier warning"}]))
		prior = list(frappe.local.message_log)
		self.assertEqual(self.resolve(), {"mode_label": "Cash", "reference": None, "display_kind": "Deposit"})
		self.assertEqual(frappe.local.message_log, prior)

	def test_unique_enabled_method_and_mismatched_tender(self):
		self.methods.append(frappe._dict(code="Legacy", mode_of_payment="Bank", disabled=1))
		self.methods.append(frappe._dict(code="Card", mode_of_payment="Credit Card"))
		self.pe.kamra_tender = "Card"
		self.assertEqual(self.resolve()["mode_label"], "Bank wire")
		self.pe.kamra_tender = None
		self.assertEqual(self.resolve()["mode_label"], "Bank wire")

	def test_stays_without_check_in(self):
		for status in ("Pending", "Confirmed", "Late Arrival", "Cancelled", "No Show"):
			with self.subTest(status=status):
				self.stay.status = status
				self.assertEqual(self.resolve()["display_kind"], "Deposit")

	def test_arrival_day_payment_time(self):
		self.stay.checked_in_at = "2030-01-02 15:00:00"
		self.pe.creation = "2030-01-02 09:00:00"
		self.assertEqual(self.resolve()["display_kind"], "Deposit")
		self.pe.creation = "2030-01-02 16:00:00"
		self.assertEqual(self.resolve()["display_kind"], "Payment")

	def test_unreadable_entry_reference(self):
		self.allowed.return_value = False
		for reference in ("01234567-89AB-CDEF-0123-456789ABCDEF", "0e9fb7a5cd", "0E9Fb7A5CD", "0E9FB7A5CD"):
			with self.subTest(reference=reference):
				self.row.reference = reference
				self.assertIsNone(self.resolve()["reference"])
		for reference in (
			"CHQ-00123", "WIRE-2026-01", "123456789012", "QJK8Z4ABC3",
			"bankwire12345", "q7n4t2kb9w", "1234567890", "2026120701",
		):
			with self.subTest(reference=reference):
				self.row.reference = reference
				self.assertEqual(self.resolve()["reference"], reference)

	def test_readable_legacy_entry_reference(self):
		self.pe.kamra_idempotency_key = None
		for token in ("01234567-89ab-cdef-0123-456789abcdef", "0e9fb7a5cd"):
			with self.subTest(token=token):
				self.row.reference = "PE"
				self.pe.reference_no = token
				self.assertIsNone(self.resolve()["reference"])
				self.row.reference = token
				for reference in ("CHQ-88412-STANBIC", "CARD-AUTH-88412", "MPESA-9921", "ACC-PAY-2026-00014", "123456789012"):
					self.pe.reference_no = reference
					self.assertEqual(self.resolve()["reference"], reference)

	def test_distinct_hex_bank_reference(self):
		self.pe.kamra_idempotency_key = "retry-123"
		self.pe.reference_no = "A123456789B"
		self.assertEqual(self.resolve()["reference"], "A123456789B")

	def test_folio_and_receipt_show_legacy_cheque_reference(self):
		from kamra.receipts import _payment
		self.row.reference = "01234567-89ab-cdef-0123-456789abcdef"
		self.pe.kamra_idempotency_key = None
		self.pe.reference_no = "CHQ-88412-STANBIC"
		self.row.amount = self.pe.received_amount = 10
		self.assertEqual(self.resolve()["reference"], self.pe.reference_no)
		self.assertEqual(_payment(self.row, self.pe, "PE", "USD")["reference"], self.pe.reference_no)
