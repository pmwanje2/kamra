"""Cutover identity survives folio edits and transfers between billing windows."""
import hashlib
import json
from unittest.mock import patch

import frappe

from kamra import api, audit_report, cashier, folio, golive, ledger, payment_transfers, settings
from kamra.authz import act_as
from kamra.tests import test_revenue_basis_and_proof as revenue
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, ensure_user, make_reservation, stocked_room_type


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

	def assert_origin_warning(self, expected):
		period = audit_report._period(PROP_A, "Day", revenue.D1, revenue.D1, 1)
		self.assertEqual("opening_receipt_reconciliation_required" in period["warnings"], expected)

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
		rows = frappe.get_all("Folio Payment", {"parent": self.window}, pluck="name")
		self.assertEqual(self.amounts(), (0, 0, 0, sorted(rows)))
		self.assert_origin_warning(True)
		self.assertEqual(frappe.db.get_value("Folio Ledger Entry", {"source_name": self.receipt}, "description"),
		                 ledger.UNVERIFIED_ADVANCE)
		self.assertEqual(frappe.db.get_value("Folio Ledger Entry", {"source_name": debit}, "reversal_of"),
		                 ledger.original_payment_credit(self.window, self.receipt).name)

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

	def disable_tills(self):
		session = cashier.require_open_session(PROP_A)
		cashier.close_session(session, counted_cash=0)
		settings.write_kv(PROP_A, "use_cashier_tills", 0)
		settings.clear_cache(PROP_A)
		self.addCleanup(settings.clear_cache, PROP_A)

	def prune_payment_insert(self, window, payment):
		for version in frappe.get_all("Version", {"ref_doctype": "Folio", "docname": window}, ["name", "data"]):
			if any(key == "payments" and row.get("name") == payment for key, row in json.loads(version.data).get("added", [])):
				frappe.db.delete("Version", version.name)
		self.assertNotIn(payment, ledger.posted_payment_snapshots(window))

	def legacy_bank_reversal(self):
		stay = make_reservation(PROP_A, stocked_room_type(PROP_A, "BANK"), revenue.D2, "2026-12-05")
		golive._post_deposit(PROP_A, {"reservation": stay.name, "amount": 15, "mode": "Bank Transfer", "evidence": []}, revenue.D1)
		window = revenue.guest_folio(stay.name)
		receipt = frappe.db.get_value("Folio Payment", {"parent": window, "payment_kind": "Advance"})
		debit = api.correct_folio_payment(window, receipt, action_type="reverse_payment",
		                                  reason_code="REV-ERR", reason_note="Correction", idempotency_key="undo-bank",
		                                  **self.approval)["reversal"]
		# Recreate the old ledger and digest. Only the debit's insert Version was pruned.
		digest = hashlib.sha256(json.dumps([receipt, "reverse_payment", "REV-ERR", "Correction",
		                                    None, None, frappe.session.user]).encode()).hexdigest()
		frappe.db.set_value("Folio Payment", debit, "correction_signature", digest)
		# Keep the import marker so these tests isolate attribution of the legacy debit.
		frappe.db.set_value("Folio Ledger Entry", {"folio": window, "source_name": debit},
		                    {"description": "Refund Bank Transfer", "reversal_of": None})
		self.prune_payment_insert(window, debit)
		self.assertIn(receipt, ledger.posted_payment_snapshots(window))
		self.assertFalse(frappe.db.exists("Cashier Transaction", {"folio": window}))
		return window, receipt, debit

	def test_backfill_verifies_drawerless_bank_reversal_without_insert_version(self):
		self.disable_tills()
		window, receipt, debit = self.legacy_bank_reversal()
		for _ in range(2):
			with patch.dict(frappe.flags, in_migrate=True):
				ledger.ensure_default_transaction_codes()
			self.assertEqual(self.amounts(), (0, 33.123, 0, []))
			self.assertEqual(frappe.db.get_value("Folio Ledger Entry", {"folio": window, "source_name": debit},
			                                     "reversal_of"), ledger.original_payment_credit(window, receipt).name)
			frappe.db.set_value("Folio Payment", debit, "reference", "Reviewed by Finance")

	def test_backfill_flags_drawerless_debit_with_unverifiable_reference(self):
		self.disable_tills()
		_, _, debit = self.legacy_bank_reversal()
		frappe.db.set_value("Folio Payment", debit, "reference", "REV-ERR: Unrelated note")
		with patch.dict(frappe.flags, in_migrate=True):
			ledger.ensure_default_transaction_codes()
		self.assertEqual(self.amounts(), (-15, 48.123, 0, [debit]))

	def check_ordinary_advance(self, session):
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		reference = "opening-deposit:cashier-copy"
		api.record_advance(stay, 5, "Cash", reference=reference)
		row = frappe.db.get_value("Folio Payment", {"parent": self.window, "reference": reference})
		self.assertEqual(ledger.original_payment_credit(self.window, row).session or None, session)
		self.assertEqual(self.amounts(), (5, 33.123, 0, []))
		return row

	def test_cashier_advance_with_opening_reference_is_a_collection(self):
		session = cashier.require_open_session(PROP_A)
		self.assertTrue(session)
		self.check_ordinary_advance(session)

	def test_drawerless_advance_with_opening_reference_is_a_collection(self):
		self.disable_tills()
		self.check_ordinary_advance(None)

	def test_migration_distinguishes_legacy_drawerless_credit_from_import(self):
		self.disable_tills()
		ordinary = self.check_ordinary_advance(None)
		# Both credits used the same ledger description before provenance markers.
		for row in (self.receipt, ordinary):
			credit = ledger.original_payment_credit(self.window, row)
			frappe.db.set_value("Folio Ledger Entry", credit.name, "description", "Advance Cash")

		periods = []
		with patch.dict(frappe.flags, in_migrate=True):
			for _ in range(2):
				ledger.ensure_default_transaction_codes()
				periods.append(self.amounts())
		self.assertEqual(periods, [(38.123, 0, 0, [self.receipt])] * 2)
		self.assert_origin_warning(True)

	def keyed_legacy_credit(self):
		self.disable_tills()
		self.check_ordinary_advance(None)  # Existing KWD 5 drawerless collection.
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		key = "desk-deposit-press"
		api.record_advance(stay, 7, "Cash", reference=f"opening-deposit:{stay}", idempotency_key=key)
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "idempotency_key": key})
		snapshot = ledger.posted_payment_snapshots(self.window)[payment]
		self.assertEqual((snapshot["reference"], snapshot["idempotency_key"]), (f"opening-deposit:{stay}", key))
		self.assertEqual(self.amounts(), (12, 33.123, 0, []))
		credits = [ledger.original_payment_credit(self.window, row).name for row in (self.receipt, payment)]
		for credit in credits:
			frappe.db.set_value("Folio Ledger Entry", credit, "description", "Advance Cash")
		return payment, credits

	def check_keyed_credit_after_migrations(self, credits):
		results = []
		with patch.dict(frappe.flags, in_migrate=True):
			for _ in range(2):
				ledger.ensure_default_transaction_codes()
				markers = [frappe.db.get_value("Folio Ledger Entry", credit, "description") for credit in credits]
				results.append((self.amounts(), markers))
		self.assertEqual(results, [((45.123, 0, 0, [self.receipt]), [ledger.UNVERIFIED_ADVANCE, "Verified advance receipt: Cash"])] * 2)
		self.assert_origin_warning(True)

	def test_keyed_advance_with_exact_import_reference(self):
		_, credits = self.keyed_legacy_credit()
		self.check_keyed_credit_after_migrations(credits)

	def test_keyed_advance_with_key_only_in_insert_snapshot(self):
		payment, credits = self.keyed_legacy_credit()
		frappe.db.set_value("Folio Payment", payment, "idempotency_key", None)
		self.check_keyed_credit_after_migrations(credits)

	def test_keyed_advance_without_insert_snapshot(self):
		payment, credits = self.keyed_legacy_credit()
		self.prune_payment_insert(self.window, payment)
		self.check_keyed_credit_after_migrations(credits)

	def test_unkeyed_desk_receipt_with_exact_import_reference_needs_reconciliation(self):
		self.disable_tills()
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		api.record_advance(stay, 7, "Cash", reference=f"opening-deposit:{stay}")
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "amount": 7})
		credit = ledger.original_payment_credit(self.window, payment).name
		frappe.db.set_value("Folio Ledger Entry", credit, "description", "Advance Cash")

		with patch.dict(frappe.flags, in_migrate=True):
			for _ in range(2):
				ledger.ensure_default_transaction_codes()
				self.assertEqual(self.amounts(), (7, 33.123, 0, [payment]))
				self.assertEqual(frappe.db.get_value("Folio Ledger Entry", credit, "description"), ledger.UNVERIFIED_ADVANCE)
				self.assert_origin_warning(True)

	def test_legacy_tender_named_receipt_cash_is_reconciled_once(self):
		self.disable_tills()
		mode = "receipt: Cash"
		frappe.get_doc(
			{"doctype": "Payment Method", "property": PROP_A, "code": mode, "tender_type": "Other"}
		).insert()
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		api.record_advance(stay, 7, mode, reference=f"opening-deposit:{stay}")
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "amount": 7})
		credit = ledger.original_payment_credit(self.window, payment).name
		# The pre-upgrade writer prefixed every configurable tender name with "Advance ".
		frappe.db.set_value("Folio Ledger Entry", credit, "description", f"Advance {mode}")
		self.prune_payment_insert(self.window, payment)

		with (
			patch.dict(frappe.flags, in_migrate=True),
			patch.object(
				ledger, "_classify_historical_advance", wraps=ledger._classify_historical_advance
			) as classify,
		):
			for _ in range(2):
				ledger.ensure_default_transaction_codes()
				self.assertEqual(
					frappe.db.get_value("Folio Ledger Entry", credit, "description"),
					ledger.UNVERIFIED_ADVANCE,
				)
				self.assertEqual(self.amounts(), (7, 33.123, 0, [payment]))
				self.assert_origin_warning(True)
			self.assertEqual(sum(call.args[0].source_name == payment for call in classify.call_args_list), 1)

	def test_keyed_legacy_tender_named_origin_requires_reconciliation(self):
		self.disable_tills()
		mode = "origin requires reconciliation"
		frappe.get_doc(
			{"doctype": "Payment Method", "property": PROP_A, "code": mode, "tender_type": "Other"}
		).insert()
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		key = "desk-receipt-three"
		api.record_advance(stay, 3, mode, reference=f"deposit:{stay}", idempotency_key=key)
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "idempotency_key": key})
		credit = ledger.original_payment_credit(self.window, payment).name
		# This was a real tender description before ledger provenance markers existed.
		frappe.db.set_value("Folio Ledger Entry", credit, "description", f"Advance {mode}")

		with patch.dict(frappe.flags, in_migrate=True):
			for _ in range(2):
				ledger.ensure_default_transaction_codes()
				self.assertEqual(
					frappe.db.get_value("Folio Ledger Entry", credit, "description"),
					f"Verified advance receipt: {mode}",
				)
				self.assertEqual(self.amounts(), (3, 33.123, 0, []))
				self.assert_origin_warning(False)

	def check_legacy_prior_system_tender(self, rebuild):
		from kamra.patches.v40 import backfill_charge_ledger

		self.disable_tills()
		mode = "Prior-system advance"
		frappe.get_doc({"doctype": "Payment Method", "property": PROP_A, "code": mode, "tender_type": "Other"}).insert()
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		api.record_advance(stay, 7, mode, reference=f"opening-deposit:{stay}")
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "amount": 7})
		credit = ledger.original_payment_credit(self.window, payment).name
		self.assertEqual(
			frappe.db.get_value("Folio Ledger Entry", credit, "description"), f"Verified advance receipt: {mode}"
		)
		self.assertEqual(self.amounts(), (7, 33.123, 0, []))
		if rebuild:
			frappe.db.delete("Folio Ledger Entry", credit)
		else:
			frappe.db.set_value("Folio Ledger Entry", credit, "description", f"Advance {mode}")

		with patch.dict(frappe.flags, in_migrate=True):
			for _ in range(2):
				if rebuild:
					backfill_charge_ledger.execute()
				ledger.ensure_default_transaction_codes()
				credit = ledger.original_payment_credit(self.window, payment).name
				self.assertEqual(
					frappe.db.get_value("Folio Ledger Entry", credit, "description"),
					ledger.UNVERIFIED_ADVANCE,
				)
				self.assertEqual(self.amounts(), (7, 33.123, 0, [payment]))
				self.assert_origin_warning(True)
				proof = audit_report._period(PROP_A, "Day", revenue.D1, revenue.D1, 1)[
					"departmental_reconciliation"
				]
				self.assertEqual(proof["opening_receipts_to_reconcile"], [payment])
				self.assertIn("opening_receipt_reconciliation_required", proof["warnings"])
				self.prune_payment_insert(self.window, payment)

	def test_legacy_prior_system_tender_with_import_reference_needs_reconciliation(self):
		self.check_legacy_prior_system_tender(rebuild=False)

	def test_v40_rebuilt_prior_system_tender_with_import_reference_needs_reconciliation(self):
		self.check_legacy_prior_system_tender(rebuild=True)

	def test_live_import_identity_survives_reference_edit_and_version_pruning(self):
		self.change_reference(self.receipt)
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": self.window})
		credit = ledger.original_payment_credit(self.window, self.receipt).name
		with patch.dict(frappe.flags, in_migrate=True):
			for _ in range(2):
				ledger.ensure_default_transaction_codes()
				self.assertEqual(frappe.db.get_value("Folio Ledger Entry", credit, "description"), ledger.OPENING_DEPOSIT)
				self.assertEqual(self.amounts(), (0, 33.123, 0, []))
				self.assert_origin_warning(False)

	def test_desk_reference_precedes_configurable_prior_system_tender(self):
		self.disable_tills()
		frappe.get_doc(
			{
				"doctype": "Payment Method",
				"property": PROP_A,
				"code": "Prior-system advance",
				"tender_type": "Other",
			}
		).insert()
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		api.record_advance(stay, 7, "Prior-system advance")
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "amount": 7})
		self.assertEqual(
			ledger.posted_payment_snapshots(self.window)[payment]["reference"], f"deposit:{stay}"
		)
		credit = ledger.original_payment_credit(self.window, payment).name
		frappe.db.set_value("Folio Ledger Entry", credit, "description", "Advance Prior-system advance")
		for _ in range(2):
			with patch.dict(frappe.flags, in_migrate=True):
				ledger.ensure_default_transaction_codes()
			self.assertEqual(self.amounts(), (7, 33.123, 0, []))
			self.assertEqual(
				frappe.db.get_value("Folio Ledger Entry", credit, "description"),
				"Verified advance receipt: Prior-system advance",
			)

	def check_rebuilt_desk_credit(self, key):
		from kamra.patches.v40 import backfill_charge_ledger

		self.disable_tills()
		stay = frappe.db.get_value("Folio", self.window, "reservation")
		api.record_advance(stay, 9, "Cash", reference=f"opening-deposit:{stay}", idempotency_key=key)
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "amount": 9})
		credit = ledger.original_payment_credit(self.window, payment).name
		frappe.db.delete("Folio Ledger Entry", credit)
		for _ in range(2):
			backfill_charge_ledger.execute()
			rebuilt = ledger.original_payment_credit(self.window, payment).name
			self.assertEqual(
				frappe.db.get_value("Folio Ledger Entry", rebuilt, "description"),
				"Verified advance receipt: Cash" if key else ledger.UNVERIFIED_ADVANCE,
			)
			self.assertEqual(self.amounts(), (9, 33.123, 0, [] if key else [payment]))
			self.assert_origin_warning(not key)

	def test_v40_rebuilds_keyed_credit_as_desk_receipt(self):
		self.check_rebuilt_desk_credit("desk-nine")

	def test_v40_rebuilds_ambiguous_credit_for_reconciliation(self):
		self.check_rebuilt_desk_credit(None)

	def check_offsetting_currency_rows(self, mode):
		api.add_folio_payment(self.window, mode, 100, reference="desk-payment")
		payment = frappe.db.get_value("Folio Payment", {"parent": self.window, "reference": "desk-payment"})
		api.correct_folio_payment(
			self.window,
			payment,
			action_type="reverse_payment",
			reason_code="REV-ERR",
			reason_note="Correction",
			idempotency_key="undo-100",
			**self.approval,
		)
		period = audit_report._period(PROP_A, "Day", revenue.D1, revenue.D1, 1)
		rows = period["collections"]["by_tender_currency"]
		self.assertEqual(
			[(r["mode"], r["currency"], r.get("txns"), r["home_amount"], r["fx_amount"]) for r in rows],
			[(mode, "KWD", 2, 0, 0)],
		)
		self.assertEqual(self.amounts(), (0, 33.123, 0, []))

	def test_offsetting_card_transactions_survive_cash_exclusion(self):
		self.check_offsetting_currency_rows("Card")

	def test_excluded_cash_receipt_reduces_currency_count(self):
		self.check_offsetting_currency_rows("Cash")
