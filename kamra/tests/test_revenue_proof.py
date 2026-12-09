"""Cutover identity survives folio edits and transfers between billing windows."""
import hashlib
import json
from unittest.mock import patch

import frappe

from kamra import api, audit_report, folio, ledger, payment_transfers
from kamra.authz import act_as
from kamra.tests import test_revenue_basis_and_proof as revenue
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, ensure_user


class TestCutoverPaymentHistory(AuditTestCase):
	def setUp(self):
		super().setUp()
		# Production Folio saves journal child inserts. Frappe suppresses those Versions in tests.
		self._stack.enter_context(patch.object(frappe, "in_test", False))
		self.window, self.receipt, supervisor = revenue.TestRevenueBasis.imported_cash_deposit(self)
		self.approval = {"supervisor_user": supervisor, "supervisor_pin": "8394"}

	def payout_and_reverse(self):
		api.correct_folio_payment(self.window, self.receipt, action_type="partial_refund", refund_amount=10,
		                          reason_code="REF-OVER", reason_note="Cash returned", idempotency_key="pay",
		                          **self.approval)
		return api.correct_folio_payment(self.window, self.receipt, action_type="reverse_payment",
		                                 reason_code="REV-ERR", reason_note="Correction", idempotency_key="undo",
		                                 **self.approval)["reversal"]

	def change_reference(self, name):
		admin = ensure_user("ka1-hotel-admin@example.test", ["Hotel Admin"])
		with act_as(admin):
			doc = frappe.get_doc("Folio", self.window)
			next(p for p in doc.payments if p.name == name).reference = "Reviewed by Finance"
			doc.save()

	def amounts(self):
		p = audit_report._period(PROP_A, "Day", revenue.D1, revenue.D1, 1)
		return (p["collections"]["grand_total"], p["prior_system_advances"],
		        p["departmental_reconciliation"]["variance"], p["opening_receipts_to_reconcile"])

	def legacy_payout_and_reversal(self):
		debit = self.payout_and_reverse()
		digest = hashlib.sha256(json.dumps([self.receipt, "reverse_payment", "REV-ERR", "Correction",
		                                    None, None, frappe.session.user]).encode()).hexdigest()
		frappe.db.set_value("Folio Payment", debit, "correction_signature", digest)
		frappe.db.set_value("Folio Ledger Entry", {"folio": self.window, "source_name": debit},
		                    {"reversal_of": None, "description": "Refund Cash"})
		return debit

	def test_editing_legacy_debit_reference_preserves_verified_reversal(self):
		debit = self.legacy_payout_and_reversal()
		self.assertEqual(self.amounts(), (-10, 10, 0, []))
		self.change_reference(debit)
		self.assertEqual(self.amounts(), (-10, 10, 0, []))

	def test_upgrade_retains_legacy_credit_and_debit_evidence(self):
		debit = self.legacy_payout_and_reversal()
		frappe.db.set_value("Folio Ledger Entry", {"folio": self.window, "source_name": self.receipt},
		                    "description", "Advance Cash")
		self.change_reference(debit)
		self.change_reference(self.receipt)
		with patch.dict(frappe.flags, in_migrate=True):
			ledger.ensure_default_transaction_codes()
			ledger.ensure_default_transaction_codes()
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": self.window})
		self.assertEqual(self.amounts(), (-10, 10, 0, []))

	def test_editing_imported_credit_reference_preserves_payout(self):
		self.payout_and_reverse()
		self.assertEqual(self.amounts(), (-10, 10, 0, []))
		self.change_reference(self.receipt)
		self.assertEqual(self.amounts(), (-10, 10, 0, []))

	def test_reversing_transferred_opening_deposit_offsets_advances(self):
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		target = folio.open_window(reservation=stay)
		move = payment_transfers.transfer_folio_payment(self.window, self.receipt, target, "Split deposit", 10)
		self.assertEqual(self.amounts(), (0, 33.123, 0, []))
		api.correct_folio_payment(target, move["target_row"], action_type="reverse_payment",
		                          reason_code="REV-ERR", reason_note="Correction", idempotency_key="undo-move",
		                          **self.approval)
		self.assertEqual(self.amounts(), (0, 23.123, 0, []))
