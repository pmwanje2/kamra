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
		self.pe = frappe._dict(name="PE", mode_of_payment="Bank", kamra_tender="Wallet",
			kamra_idempotency_key="pe-key", reference_no="AUTH-4")
		self.methods = [frappe._dict(code="Wire", description="Bank wire", mode_of_payment="Bank")]
		self.enterContext(patch.object(frappe, "get_roles", return_value=["Finance"]))
		self.enterContext(patch.object(frappe, "get_doc", side_effect=lambda dt, *a: self.doc if dt == "Folio" else self.pe))
		self.enterContext(patch.object(frappe.db, "get_value", return_value="2030-01-02"))
		self.enterContext(patch.object(frappe.db, "exists", return_value=True))
		self.allowed = self.enterContext(patch.object(frappe, "has_permission", return_value=True))
		self.enterContext(patch.object(display, "effective_payment_methods", return_value=self.methods))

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
			frappe.local.message_log.append({"message": "bridge"})
			return False
		self.allowed.side_effect = denied
		prior = list(frappe.local.message_log)
		self.assertEqual(self.resolve(), {"mode_label": "Cash", "reference": None, "display_kind": "Deposit"})
		self.assertEqual(frappe.local.message_log, prior)
