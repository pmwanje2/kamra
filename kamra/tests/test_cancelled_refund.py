"""A refund that Finance cancels puts the money back on the receipt it came from.

The ERP writes both lines on the folio: the refund names the receipt (`refund_of`), and its
cancellation is a second line with the same amount and `reversal_of`.
"""

import frappe

from kamra import folio as folio_mod
from kamra import receipts, settings, stay_position
from kamra.ledger import write_ledger_entry
from kamra.payment_transfers import _remaining_transferable
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	post_legacy_advance,
	stocked_room_type,
)


class TestCancelledRefund(AuditTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from frappe.custom.doctype.custom_field.custom_field import create_custom_field

		for fieldname in ("payment_entry", "reversal_of"):
			if not frappe.get_meta("Folio Payment").has_field(fieldname):
				field = create_custom_field(
					"Folio Payment", {"fieldname": fieldname, "label": fieldname, "fieldtype": "Data"}
				)
				cls.addClassCleanup(frappe.delete_doc, "Custom Field", field.name, force=True)
		frappe.clear_cache(doctype="Folio Payment")

	def setUp(self):
		super().setUp()
		self.prop = make_property("UT Cancelled Refund", currency="USD", business_date=TODAY)
		settings.write_kv(self.prop, "use_cashier_tills", 0)
		settings.clear_cache(self.prop)
		self.stay = make_reservation(self.prop, stocked_room_type(self.prop), d(1), d(3))
		self.folio = folio_mod.open_folio(self.stay)

	def line(self, amount, kind, **links):
		"""One line as the ERP copies it: appended and saved with the folio."""
		doc = frappe.get_doc("Folio", self.folio)
		doc.append("payments", dict(posting_date=TODAY, mode="Card", currency="USD", amount=amount,
		                            payment_kind=kind, **links))
		doc.save(ignore_permissions=True)
		return frappe.get_doc("Folio", self.folio).payments[-1].name

	def paid(self):
		return frappe.db.get_value("Reservation", self.stay.name, "advance_paid")

	def advances(self, *amounts):
		return [self.line(amount, "Advance", payment_entry=f"PE-{i}", reference=f"SLIP {i}")
		        for i, amount in enumerate(amounts)]

	def left(self, receipt):
		doc = frappe.get_doc("Folio", self.folio)
		return _remaining_transferable(doc, next(p for p in doc.payments if p.name == receipt), 2)

	def cancelled(self, receipt, **links):
		self.line(-50, "Refund", refund_of=receipt, payment_entry="PE-R")
		self.assertEqual(self.paid(), 100)
		self.line(50, "Payment", reversal_of="PE-R", **links)

	def test_the_advance_counts_again(self):
		_, second = self.advances(100, 50)
		self.cancelled(second)
		self.assertEqual(self.paid(), 150)

	def test_the_advance_counts_again_after_the_correction_dialog(self):
		# the ERP names the receipt on both lines of a refund from Kamra's own dialog
		_, second = self.advances(100, 50)
		self.cancelled(second, refund_of=second)
		self.assertEqual(self.paid(), 150)

	def test_the_only_advance_counts_again(self):
		receipt, = self.advances(50)
		self.line(-50, "Refund", refund_of=receipt, payment_entry="PE-R")
		self.assertEqual(self.paid(), 0)
		self.line(50, "Payment", reversal_of="PE-R", refund_of=receipt)
		self.assertEqual(self.paid(), 50)

	def test_the_receipt_can_be_moved_again(self):
		_, second = self.advances(100, 50)
		self.cancelled(second, refund_of=second)
		self.assertEqual(self.left(second), 50)

	def test_the_check_in_screen_shows_the_same_deposits(self):
		_, second = self.advances(100, 50)
		self.cancelled(second, refund_of=second)
		deposits, payments, held = stay_position._receipts(self.stay.name)
		self.assertEqual((deposits, payments, held), (150, 0, 0))

	def test_the_receipt_is_no_longer_void(self):
		receipt, = self.advances(50)
		self.line(-50, "Refund", refund_of=receipt, payment_entry="PE-R")

		def closed_by(i, *keys):
			doc = frappe.get_doc("Folio", self.folio)
			row = receipts._closing_reversal(doc, doc.payments[i], {doc.payments[i].name, *keys})
			return row and row.idx

		self.assertEqual(closed_by(0, "PE-0"), 2)
		self.line(50, "Payment", refund_of=receipt, reversal_of="PE-R")
		self.assertIsNone(closed_by(0, "PE-0"))
		self.assertEqual(closed_by(1, "PE-R"), 3)

	def test_a_refund_that_stands_still_counts(self):
		first, second = self.advances(100, 50)
		self.cancelled(second, refund_of=second)
		self.line(-30, "Refund", refund_of=second, payment_entry="PE-R2")
		self.assertEqual((self.paid(), self.left(first), self.left(second)), (120, 100, 20))

	def test_the_advance_counts_again_when_the_erp_removes_the_link(self):
		_, second = self.advances(100, 50)
		self.line(-50, "Refund", refund_of=second, payment_entry="PE-R")
		doc = frappe.get_doc("Folio", self.folio)
		doc.payments[-1].refund_of = None
		doc.append("payments", dict(posting_date=TODAY, mode="Card", currency="USD", amount=50,
		                            payment_kind="Payment", reversal_of="PE-R"))
		doc.save(ignore_permissions=True)
		self.assertEqual((self.paid(), self.left(second)), (150, 50))

	def test_the_counter_is_never_too_high(self):
		_, second = self.advances(100, 50)
		self.line(-50, "Refund", refund_of=second, payment_entry="PE-R")
		# The ERP cancels a payment entry as a whole. A line for less does not undo the refund.
		self.line(20, "Payment", reversal_of="PE-R")
		self.assertEqual((self.paid(), self.left(second)), (100, 0))
		for _ in range(2):  # the same cancellation copied twice counts once
			self.line(50, "Payment", reversal_of="PE-R")
			self.assertEqual((self.paid(), self.left(second)), (150, 50))

	def test_a_deposit_from_before_advances_were_marked_counts_once(self):
		receipt = post_legacy_advance(frappe.get_doc("Folio", self.folio), 100)
		folio_mod.reconcile_reservation_advance(self.stay.name, self.prop)
		self.assertEqual(self.paid(), 100)

		def ledger(row, **leg):  # the ERP writes its ledger lines after the folio is saved
			write_ledger_entry(property=self.prop, folio=self.folio, ledger="Deposit", description="Refund",
			                   source_doctype="Folio Payment", source_name=row, **leg)

		ledger(self.line(-50, "Refund", refund_of=receipt, payment_entry="PE-R"), debit=50)
		self.assertEqual(self.paid(), 50)
		ledger(self.line(50, "Payment", refund_of=receipt, reversal_of="PE-R"), credit=50)
		self.assertEqual(self.paid(), 100)
		folio_mod.reconcile_reservation_advance(self.stay.name, self.prop)
		self.assertEqual(self.paid(), 100)
