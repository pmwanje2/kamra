from unittest.mock import patch

import frappe

from kamra import api, folio, receipts
from kamra.tests.audit_fixtures import (
	TODAY, AuditTestCase, PROP_A, d, make_property, make_reservation, make_room, make_room_type,
)
from kamra.tests.test_payment_receipt import ReceiptFixture


class TestReceiptHistory(ReceiptFixture):
	def issue(self, bill, row):
		result = receipts.record_receipt_print(bill, row, "Guest request")
		return result["revision"], result["legend"]

	def comment(self, entry, kind="Info"):
		frappe.get_doc(dict(doctype="Comment", reference_doctype="Payment Entry", reference_name=entry,
			comment_type=kind, content="[RCPT-ISSUE] Printed by ERP")).db_insert()

	def test_transfer_in_first_issue(self):
		bill = frappe.get_doc("Folio", self.folio)
		other = folio.split_folio(bill.reservation)
		payment = api.add_folio_payment(other, "Cash", 20)["payments"][-1]["name"]
		destination = frappe.get_doc("Folio", other)
		with self.bridge() as (row, pe, _):
			original = receipts._read_folio(self.folio)
			destination.payments[-1].payment_entry = pe.name
			destination.payments[-1].transferred_from = self.folio
			with patch.object(receipts, "_read_folio", side_effect=lambda name, lock: {
				self.folio: original, other: destination}[name]):
				issues = [self.issue(self.folio, row.name), self.issue(other, payment), self.issue(self.folio, row.name)]
			self.assertEqual(issues, [(1, "ORIGINAL"), (1, "ORIGINAL"), (2, "COPY 1")])

	def test_locking_history_uses_folio_index(self):
		# Give the optimizer enough unrelated history to make an index lookup selective.
		for index in range(100):
			frappe.get_doc(dict(doctype="Folio Reprint", folio=f"other-{index}", internal_number=f"PE-{index}",
				reprint_of="Payment Receipt", printed_on=TODAY)).db_insert()
		with self.bridge() as (row, pe, _):
			source = receipts._source(receipts._read_folio(self.folio), row.name)
			sql = frappe.db.sql
			plans = []

			def capture(query, *args, **kwargs):
				if "tabFolio Reprint" in str(query) and "FOR UPDATE" in str(query).upper():
					values = args[0] if args else kwargs.get("values")
					plans.extend(sql("EXPLAIN " + str(query), values, as_dict=True))
				return sql(query, *args, **kwargs)

			with patch.object(frappe.db, "sql", side_effect=capture):
				receipts._prior_issues(self.folio, source, lock=True)
			self.assertEqual(len(plans), 1)
			self.assertEqual(plans[0].key, "folio", plans)
			self.assertNotEqual(plans[0].type, "ALL", plans)

	def test_interleaved_issue_sequence(self):
		with self.bridge() as (row, pe, _):
			for expected in ((1, "ORIGINAL"), (3, "COPY 2"), (5, "COPY 4")):
				self.assertEqual(self.issue(self.folio, row.name), expected)
				if expected[0] < 5:
					self.comment(pe.name)

	def test_user_comment_does_not_count(self):
		with self.bridge() as (row, pe, _):
			self.comment(pe.name, "Comment")
			self.assertEqual(self.issue(self.folio, row.name), (1, "ORIGINAL"))

	def test_print_conflict_message(self):
		for error in (frappe.QueryDeadlockError(), Exception(1020, "Record has changed since last read")):
			with self.subTest(error=error), patch.object(receipts, "_read_folio", side_effect=error):
				with self.assertRaisesRegex(frappe.ValidationError, "The print station could not print.*Try again"):
					self.issue(self.folio, self.a)


class TestStayReceipt(AuditTestCase):
	def test_day_one_deposit_through_balance_payment(self):
		make_property(PROP_A, country="Uganda", currency="UGX", business_date=TODAY,
			rates_include_tax=1, gst_rate_low=18, gst_rate_high=18)
		room_type = make_room_type(PROP_A, "K1", base_price=629768)
		stay = make_reservation(PROP_A, room_type, TODAY, d(2), room=make_room(PROP_A, room_type, "101"),
			auto_price=1)
		bill = folio.open_folio(stay)

		def assert_receipt(payment, title, balance):
			result = receipts.payment_receipt(bill, payment)
			self.assertEqual(result["header"]["title"], title)
			self.assertEqual(result["running"]["stay_total"], 1259536)
			self.assertEqual(result["running"]["balance_due"], balance)

		deposit = api.add_folio_payment(bill, "Cash", 800000, kind="Advance")["payments"][-1]["name"]
		assert_receipt(deposit, "Advance Deposit Receipt", 459536)
		stay.reload()
		stay.status = "Checked In"
		stay.actual_check_in = TODAY
		stay.save()
		assert_receipt(deposit, "Advance Deposit Receipt", 459536)
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		payment = api.add_folio_payment(bill, "Cash", 459536, kind="Payment")["payments"][-1]["name"]
		self.assertEqual(str(frappe.db.get_value("Folio Payment", payment, "posting_date")), d(1))
		assert_receipt(payment, "Payment Receipt", 0)
