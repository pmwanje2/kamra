"""Refunds that the ERP writes on the folio, and their cancellation.

A refund from Kamra's own dialog names the receipt (`refund_of`). A refund made on the ERP's payment
form does not: only the Deposit ledger tells which advance it came from. The cancellation of either is a
second line with the same amount and `reversal_of`.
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


class ErpLinesCase(AuditTestCase):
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


class TestCancelledRefund(ErpLinesCase):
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


class TestRefundFromTheErpForm(ErpLinesCase):
	def ledger(self, row, **values):
		return write_ledger_entry(property=self.prop, folio=self.folio, ledger="Deposit",
		                          source_doctype="Folio Payment", source_name=row, **values)

	def booked_advances(self):
		"""Advances of 100 and 50 with their Deposit credits, as (receipt, credit) pairs."""
		return [(row, self.ledger(row, credit=amount, transaction_code="9002"))
		        for row, amount in zip(self.advances(100, 50), (100, 50), strict=True)]

	def refund(self, *parts, **links):
		"""The folio line first, then one Deposit debit on each advance the money came from."""
		row = self.line(-sum(amount for _, amount in parts), "Refund", payment_entry="PE-R", **links)
		for (receipt, credit), amount in parts:
			self.ledger(receipt, debit=amount, transaction_code="9004", reversal_of=credit,
			            description=f"Advance refund {row}")

	def assert_deposits(self, expected, payments=0):
		self.assertEqual((self.paid(), stay_position._receipts(self.stay.name)), (expected, (expected, payments, 0)))

	def test_the_counter_goes_down(self):
		_, second = self.booked_advances()
		self.refund((second, 50))
		self.assert_deposits(100)

	def test_the_counter_goes_down_when_the_guest_also_paid(self):
		_, second = self.booked_advances()
		self.line(80, "Payment", payment_entry="PE-G")
		self.refund((second, 50))
		self.assert_deposits(100, payments=80)

	def test_a_refund_from_two_advances(self):
		first, second = self.booked_advances()
		self.refund((first, 100), (second, 20))
		self.assert_deposits(30)

	def test_the_cancelled_refund_counts_again(self):
		_, second = self.booked_advances()
		self.refund((second, 50))
		self.line(50, "Payment", reversal_of="PE-R")
		self.assert_deposits(150)

	def test_a_refund_that_names_its_receipt_counts_once(self):
		_, second = self.booked_advances()
		self.refund((second, 50), refund_of=second[0])
		self.assert_deposits(100)

	def test_a_refund_of_an_ordinary_payment_leaves_the_deposits(self):
		self.booked_advances()
		self.line(80, "Payment", payment_entry="PE-G")
		self.line(-30, "Refund", payment_entry="PE-R")
		self.assert_deposits(150, payments=50)
