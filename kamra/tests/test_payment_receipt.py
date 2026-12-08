from contextlib import contextmanager
import csv
from pathlib import Path
from unittest.mock import patch

from kamra import receipts
import frappe

from kamra import api, cashier
from kamra.authz import act_as
from kamra.folio import open_folio
from kamra.settings import write_kv
from kamra.tests.audit_fixtures import (
	TODAY, AuditTestCase, d, make_property, make_reservation, make_room, make_room_type,
)


class ReceiptFixture(AuditTestCase):
	properties = ("UT Receipt", "UT Other Receipt")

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

	@contextmanager
	def bridge(self):
		"""Tankhill stores the retry key on the voucher, not on its folio child."""
		doc = frappe.get_doc("Folio", self.folio)
		row = doc.payments[0]
		key = "2eb5a6e3-24fb-4704-929d-e73bec9ce2fa"
		pe = frappe._dict(name="ACC-PAY-003", kamra_ref=doc.name, mode_of_payment="Mobile Money",
			owner="Administrator", received_amount=38, paid_to_account_currency="USD",
			docstatus=1, creation=row.creation, reference_no=key)
		row.payment_entry = row.reference = pe.name
		row.idempotency_key = None
		get_doc, exists, get_value, get_meta = frappe.get_doc, frappe.db.exists, frappe.db.get_value, frappe.get_meta
		def read(dt, *args, **kw):
			if dt == "Folio" and args == (doc.name,):
				return doc
			if dt == "Payment Entry" and args == (pe.name,):
				return pe
			return get_doc(dt, *args, **kw)
		def lookup(doctype, filters=None, *args, **kw):
			if doctype == "Payment Entry" and filters == pe.name and kw.get("as_dict"):
				return frappe._dict({field: pe.get(field) for field in args[0]})
			if doctype == "Payment Entry" and isinstance(filters, str) and filters != pe.name:
				return None
			if doctype == "Payment Entry" and isinstance(filters, dict):
				return pe.name if filters == {"kamra_ref": doc.name, "reference_no": key, "docstatus": 1} else None
			return get_value(doctype, filters, *args, **kw)
		def voucher_exists(dt, name, *args, **kwargs):
			if dt == "Payment Entry" and isinstance(name, dict):
				return name == {"name": pe.name, "reference_no": pe.reference_no}
			if dt == "Payment Entry":
				return name == pe.name
			if (dt, name) == ("DocType", "Payment Entry"):
				return True
			return exists(dt, name, *args, **kwargs)
		with patch.object(receipts, "_read_folio", return_value=doc), patch.object(frappe, "get_doc", side_effect=read), \
			patch.object(frappe.db, "exists", side_effect=voucher_exists), \
			patch.object(frappe.db, "get_value", side_effect=lookup), patch.object(frappe, "get_meta",
				side_effect=lambda dt, *a, **k: frappe._dict(has_field=lambda f: f == "kamra_ref")
				if dt == "Payment Entry" else get_meta(dt, *a, **k)), patch.object(frappe, "has_permission", return_value=True) as permission:
			yield row, pe, permission


class TestPaymentReceipt(ReceiptFixture):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from kamra.tests.bridge_fields import ensure_bridge_field
		ensure_bridge_field("Folio Payment", "payment_entry")

	def test_transferred_voucher_keeps_prior_issues(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		source = frappe.get_doc("Folio", self.folio)
		dest = open_window(reservation=source.reservation)
		with self.bridge() as (row, pe, _):
			frappe.db.set_value("Folio Payment", row.name, "payment_entry", pe.name)
			receipts.record_receipt_print(source.name, row.name)
		move = transfer_folio_payment(source.name, row.name, dest, "Split payment", 5)
		dest_doc = frappe.get_doc("Folio", dest)
		with self.bridge() as (_, pe, permission), patch.object(receipts, "_read_folio", return_value=dest_doc):
			child = dest_doc.payments[-1]
			self.assertEqual(child.name, move["target_row"])
			comment = frappe.get_doc(dict(doctype="Comment", comment_type="Info", reference_doctype="Payment Entry",
				reference_name=pe.name, content="[RCPT-ISSUE] Printed"))
			comment.db_insert()
			identifier = child.transfer_group_key
			child.transfer_group_key = "unlinked"
			self.assertEqual(receipts._source(dest_doc, child.name).number, f"{dest}/{child.idx}")
			child.transfer_group_key = identifier
			header = receipts.payment_receipt(dest, child.name)["header"]
			self.assertEqual((header["receipt_no"], header["revision"]), (pe.name, 3))
			permission.return_value = False
			self.assertEqual(receipts._source(dest_doc, child.name).number, f"{dest}/{child.idx}")

	def test_cancelled_transfer_is_void_when_source_folio_is_hidden(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		source = frappe.get_doc("Folio", self.folio)
		dest = open_window(reservation=source.reservation)
		with self.bridge() as (row, pe, _):
			frappe.db.set_value("Folio Payment", row.name, "payment_entry", pe.name)
		child = transfer_folio_payment(source.name, self.a, dest, "Split payment", 5)["target_row"]
		dest_doc = frappe.get_doc("Folio", dest)
		with self.bridge() as (_, pe, permission), patch.object(receipts, "_read_folio", return_value=dest_doc):
			pe.docstatus = 2
			permission.return_value = False
			header = receipts.payment_receipt(dest, child)["header"]
			self.assertEqual(header["status"], "void")
			self.assertNotEqual(header["receipt_no"], pe.name)
			self.assertEqual(receipts.record_receipt_print(dest, child)["legend"], "VOID")

	def test_hidden_source_print_advances_destination_copy(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		source = frappe.get_doc("Folio", self.folio)
		dest = open_window(reservation=source.reservation)
		receipts.record_receipt_print(source.name, self.a)
		child = transfer_folio_payment(source.name, self.a, dest, "Split payment", 5)["target_row"]
		native = frappe.has_permission
		def permitted(dt=None, ptype="read", doc=None, **kw):
			if dt == "Folio" and ptype == "read" and getattr(doc, "name", doc) == source.name:
				return False
			return native(dt, ptype, doc, **kw)
		with patch.object(frappe, "has_permission", side_effect=permitted):
			result = receipts.record_receipt_print(dest, child)
			self.assertEqual(result["legend"], "COPY 1")
			self.assertNotIn(source.name, str(receipts.payment_receipt(dest, child)))

	def test_transfer_history_follows_both_legacy_numbers(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		source = frappe.get_doc("Folio", self.folio)
		dest = open_window(reservation=source.reservation)
		original = receipts.record_receipt_print(source.name, self.a)
		with self.bridge() as (row, pe, _):
			frappe.db.set_value("Folio Payment", row.name, "payment_entry", pe.name)
		move = transfer_folio_payment(source.name, self.a, dest, "Split payment", 5)
		child = move["target_row"]
		copy = receipts.record_receipt_print(dest, child)
		dest_doc = frappe.get_doc("Folio", dest)
		with self.bridge() as (_, pe, _):
			with patch.object(receipts, "_read_folio", return_value=dest_doc):
				first = receipts.record_receipt_print(dest, child)
			second = receipts.record_receipt_print(source.name, self.a)
			self.assertEqual([r["legend"] for r in (original, copy, first, second)],
			                 ["ORIGINAL", "COPY 1", "COPY 2", "COPY 3"])
			self.assertEqual((first["receipt_no"], second["receipt_no"]), (pe.name, pe.name))

	def test_deposit_history_checks_voucher_and_keeps_row_route(self):
		from kamra.deposit import deposit_state
		with self.bridge() as (row, pe, _):
			doc = receipts._read_folio(self.folio)
			row.payment_kind = "Security Deposit"
			res = frappe.get_doc("Reservation", doc.reservation)
			for owner, expected in ((doc.name, pe.name), ("OTHER", None)):
				with self.subTest(owner=owner):
					pe.kamra_ref = owner
					event = next(h for h in deposit_state(res)["history"] if h.get("payment") == row.name)
					self.assertEqual((event["folio"], event.get("payment_entry")), (self.folio, expected))

	def test_applied_tax_invoice_excludes_levy_with_fixed_heading(self):
		from kamra.localization import india
		si = frappe._dict(name="INV", taxes=[{"description": "Tourism Levy", "tax_amount": 2}])
		with patch("kamra.fiscal.fiscal_status", return_value=None), \
				patch("kamra.api._resolve_billing_invoice", return_value=(si, si, "submitted")):
			self.assertIsNone(receipts._applied_tax_invoice({}, ["INV"], {}, india, {"tax_label": "GST"}, "INR"))

	def test_fiscalised_levy_only_applied_reference_stays_neutral(self):
		from kamra.localization import india
		from kamra.tests.test_fiscal_folio import FISCALISED
		si = frappe._dict(name="INV", taxes=[{"description": "Tourism Levy", "tax_amount": 2}])
		with patch("kamra.fiscal.fiscal_status", return_value={**FISCALISED, "sales_invoice": si.name}), \
				patch("kamra.api._resolve_billing_invoice", return_value=(si, si, "submitted")):
			self.assertIsNone(receipts._applied_tax_invoice({}, [si.name], {}, india, {"tax_label": "GST"}, "INR"))

	def test_native_advance(self):
		with self.bridge() as (_, pe, _):
			pe.creation = "2026-01-01 09:30:05"
			result = receipts.payment_receipt(self.folio, self.a)
			h = result["header"]
			self.assertEqual((h["kind"], h["receipt_no"], h["status"], str(h["received_on"])),
				("advance_deposit", pe.name, "original", pe.creation))
			self.assertTrue(h["amount_in_words"])
			self.assertEqual((result["payment"]["mode"], result["payment"]["amount"]), ("Mobile Money", 20))
			r = result["running"]
			self.assertEqual(r["balance_due"], max(0, r["stay_total"] - r["paid_to_date"]))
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
			doc.append("payments", {"reversal_of": self.a, "amount": -20})
			self.assertEqual(receipts.payment_receipt(self.folio, self.a)["header"]["status"], "void")

	def test_access(self):
		with patch.object(frappe, "get_roles", return_value=["Guest"]), self.assertRaises(frappe.PermissionError):
			receipts.payment_receipt(self.folio, self.a)
		doc = frappe.get_doc("Folio", self.folio)
		with patch.object(type(doc), "check_permission", side_effect=frappe.PermissionError) as check:
			with self.assertRaises(frappe.PermissionError):
				receipts.payment_receipt(self.folio, self.a)
			check.assert_called_with("read")


	def test_keyed_advance_action(self):
		b = api.add_folio_payment(self.folio, "Cash", 12, kind="Advance", idempotency_key="receipt-b")
		self.pay()
		self.assertEqual(receipts.posted_receipt_action(self.folio, "receipt-b"),
			{"payment": b["payments"][-1]["name"], "preference": "ask"})
		self.assertIsNone(receipts.posted_receipt_action(self.folio, "")["payment"])
		with self.assertRaises(frappe.ValidationError):
			receipts.payment_receipt(self.folio, "missing")

	def test_unreadable_native_receipt(self):
		with self.bridge() as (row, pe, permission):
			permission.return_value = False
			result = receipts.payment_receipt(self.folio, self.a)
			self.assertEqual(result["header"]["receipt_no"], pe.name)
			self.assertEqual(result["payment"]["mode"], row.mode)
			self.assertIsNone(result["payment"]["reference"])

	def test_unverified_explicit_voucher(self):
		for field in ("payment_entry", "reversal_of"):
			for exists in (False, True):
				with self.subTest(field=field, exists=exists), self.bridge() as (row, pe, permission):
					row.payment_entry = row.reference = None
					row.set(field, pe.name)
					pe.kamra_ref = "OTHER"
					pe.references = [frappe._dict(reference_doctype="Sales Invoice", reference_name="SI-OTHER")]
					if not exists:
						row.set(field, "NO-SUCH-VOUCHER")
						permission.return_value = False
					result = receipts.payment_receipt(self.folio, row.name)
					self.assertEqual(result["header"]["receipt_no"], f"{self.folio}/{row.idx}")
					self.assertEqual(result["payment"]["mode"], row.mode)
					self.assertEqual(result["applied_to"], [])

	def test_restricted_viewer_prints_void_for_cancelled_voucher(self):
		with self.bridge() as (row, pe, permission):
			pe.docstatus = 2
			permission.return_value = False
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["header"]["legend"], "VOID")
			self.assertEqual(receipts.record_receipt_print(self.folio, row.name)["legend"], "VOID")

	def test_legacy_payment_keeps_issue_history_after_partial_transfer(self):
		with self.bridge() as (row, pe, _):
			row.payment_entry = None
			receipts.record_receipt_print(self.folio, row.name)
			doc = receipts._read_folio(self.folio)
			out = doc.append("payments", {"name": "UT-OUT", "amount": -5, "transferred_to": "OTHER",
				"payment_entry": pe.name, "mode": row.mode, "payment_kind": row.payment_kind})
			self.assertEqual(receipts.record_receipt_print(self.folio, row.name)["revision"], 2)
			self.assertEqual(receipts.record_receipt_print(self.folio, out.name)["revision"], 1)

	def test_other_property(self):
		other = make_property(self.properties[1])
		user = frappe.get_doc({"doctype": "User", "email": "receipt.desk@example.test",
			"first_name": "Receipt", "send_welcome_email": 0, "roles": [{"role": "Front Desk"}]}).insert()
		frappe.get_doc({"doctype": "User Permission", "user": user.name, "allow": "Property",
			"for_value": other}).insert()
		frappe.clear_cache(user=user.name)
		with act_as(user.name), self.assertRaises(frappe.PermissionError):
			receipts.payment_receipt(self.folio, self.a)

	def test_bridge_posted_action_resolves_submitted_voucher(self):
		with self.bridge() as (row, pe, _):
			self.assertEqual(receipts.posted_receipt_action(self.folio, pe.reference_no)["payment"], row.name)
			self.assertIsNone(receipts.posted_receipt_action(self.folio, "other")["payment"])

	def test_guest_reference_excludes_bridge_retry_key(self):
		with self.bridge() as (row, pe, _):
			for reference in (pe.name, pe.reference_no, None):
				row.reference = reference
				self.assertIsNone(receipts.payment_receipt(self.folio, row.name)["payment"]["reference"])
			row.reference = "Card slip 987"
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["payment"]["reference"], row.reference)

	def displayed_references(self, payment):
		from kamra.payment_display import payment_display
		return (payment_display(self.folio)[payment]["reference"],
			receipts.payment_receipt(self.folio, payment)["payment"]["reference"])

	def test_keyed_voucher_reference_after_stale_row_uuid(self):
		with self.bridge() as (row, pe, _):
			row.reference = "01234567-89ab-cdef-0123-456789abcdef"
			pe.kamra_idempotency_key = "retry-123"
			pe.reference_no = "A123456789B"
			self.assertEqual(self.displayed_references(row.name), ("A123456789B", "A123456789B"))

	def test_unreadable_voucher_reference_on_folio_row(self):
		with self.bridge() as (row, pe, permission):
			permission.side_effect = lambda doctype, *args, **kwargs: doctype != "Payment Entry"
			row.reference = pe.reference_no = "CHQ-88412-STANBIC"
			self.assertEqual(self.displayed_references(row.name), (None, None))
			row.reference = "Card slip 987"
			self.assertEqual(self.displayed_references(row.name), (row.reference, row.reference))

	def test_native_source_requires_matching_folio(self):
		with self.bridge() as (row, pe, _):
			row.payment_entry = None
			pe.kamra_ref = "different-folio"
			doc = receipts.payment_receipt(self.folio, row.name)
			self.assertEqual((doc["header"]["receipt_no"], doc["payment"]["mode"], doc["payment"]["amount"]),
				(f"{self.folio}/{row.idx}", row.mode, row.amount))

	def test_shared_history_with_different_native_read_access(self):
		with self.bridge() as (row, pe, permission):
			first = receipts.record_receipt_print(self.folio, row.name)
			self.assertEqual((first["status"], first["receipt_no"]), ("original", pe.name))
			permission.return_value = False
			h = receipts.payment_receipt(self.folio, row.name)["header"]
			self.assertEqual((h["status"], h["receipt_no"]), ("copy", pe.name))
			second = receipts.record_receipt_print(self.folio, row.name)
			self.assertEqual((second["status"], second["revision"]), ("copy", 2))
			self.assertEqual(frappe.db.count("Folio Reprint", {"folio": self.folio,
				"reprint_of": "Payment Receipt", "internal_number": pe.name}), 2)

	def test_applied_invoices_require_individual_invoice_read(self):
		with self.bridge() as (row, pe, permission):
			pe.references = [frappe._dict(reference_doctype="Sales Invoice", reference_name=name)
			                 for name in ("SI-readable", "SI-restricted", "SI-readable")]
			permission.side_effect = lambda dt, ptype=None, doc=None, **kw: (
				dt != "Sales Invoice" or doc == "SI-readable")
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["applied_to"], ["SI-readable"])

	def test_applied_invoices_require_payment_entry_read(self):
		with self.bridge() as (row, pe, permission):
			pe.references = [frappe._dict(reference_doctype=dt, reference_name=name) for dt, name in
			                 (("Sales Order", "SO-1"), ("Sales Invoice", "SI-1"), ("Sales Invoice", "SI-2"))]
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["applied_to"], ["SI-1", "SI-2"])
			permission.return_value = False
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["applied_to"], [])

	def test_native_refund_marks_the_original_void(self):
		with self.bridge() as (row, pe, _):
			doc = receipts._read_folio(self.folio)
			refund = doc.append("payments", {"payment_kind": "Refund", "amount": -20})
			for original in (row.name, pe.name):
				refund.refund_of = original
				self.assertEqual(receipts.payment_receipt(self.folio, row.name)["header"]["status"], "void")

	def test_refund_display_magnitude(self):
		doc = frappe.get_doc("Folio", self.folio)
		row = doc.payments[0]
		row.payment_kind, row.amount, row.fx_amount = "Refund", -5, -12
		with patch.object(receipts, "_read_folio", return_value=doc):
			result = receipts.payment_receipt(self.folio, row.name)
			self.assertEqual((result["payment"]["amount"], result["payment"]["fx_amount"]), (5, 12))
			self.assertNotIn("minus", result["header"]["amount_in_words"].lower())

	def test_next_copy_revision_matches_print(self):
		receipts.record_receipt_print(self.folio, self.a)
		for expected in (2, 3):
			header = receipts.payment_receipt(self.folio, self.a)["header"]
			printed = receipts.record_receipt_print(self.folio, self.a)
			self.assertEqual((header["status"], header["revision"]), ("copy", expected))
			self.assertEqual((printed["status"], printed["revision"]), ("copy", expected))

	def test_french_registry_preserves_integrated_translations(self):
		path = Path(receipts.__file__).parent / "translations" / "fr.csv"
		with path.open(encoding="utf-8-sig", newline="") as stream:
			keys = {row[0] for row in csv.reader(stream) if row}
		self.assertTrue({"Choose gross or net for the fixed rate.", "Unknown salutation.",
			"Group reservations must be Confirmed or Held.", "Enter a reason to reprint this receipt."} <= keys)

	def test_print_snapshots_totals_after_refunds(self):
		# The fixture already holds a 20 advance against the one-night stay.
		api.add_folio_payment(self.folio, "Cash", 980, kind="Advance")
		row = api.add_folio_payment(self.folio, "Cash", 100, kind="Advance")["payments"][-1]["name"]
		opened = receipts.payment_receipt(self.folio, row)
		self.assertEqual((opened["running"]["paid_to_date"], opened["running"]["credit"]), (1100, 100))
		for amount in (35, 65):
			api.refund_folio_payment(self.folio, amount, payment_row=row, reason="Return overpayment")

		logged = receipts.record_receipt_print(self.folio, row)
		printed = logged["receipt"]
		self.assertEqual((printed["header"]["status"], printed["header"]["revision"]), ("void", logged["revision"]))
		self.assertEqual((printed["running"]["paid_to_date"], printed["running"]["credit"]), (1000, 0))

	def test_partial_then_full_advance_refund(self):
		def header():
			return receipts.payment_receipt(self.folio, self.a)["header"]

		self.assertEqual(header()["status"], "original")
		api.refund_folio_payment(self.folio, 5, payment_row=self.a, reason="Return part of advance")
		partial = header()
		self.assertEqual(partial["status"], "original")
		self.assertIsNone(partial["cancelled_on"])
		self.assertEqual(receipts.record_receipt_print(self.folio, self.a)["status"], "original")
		api.refund_folio_payment(self.folio, 15, payment_row=self.a, reason="Return remaining advance")
		self.assertEqual(header()["status"], "void")
		self.assertEqual(receipts.record_receipt_print(self.folio, self.a)["status"], "void")

	def test_linked_refunds_use_home_currency_precision(self):
		with self.bridge() as (row, pe, _):
			doc = receipts._read_folio(self.folio)
			doc.append("payments", {"refund_of": row.name, "amount": -5})
			final = doc.append("payments", {"reversal_of": pe.name, "amount": -14.99})
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["header"]["status"], "original")
			final.amount = -14.999999999
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["header"]["status"], "void")

	def test_transfer_out_prints_have_their_own_history(self):
		with self.bridge() as (row, pe, _):
			doc = receipts._read_folio(self.folio)
			out = doc.append("payments", {"name": "UT-OUT", "amount": -5, "transferred_to": "OTHER-FOLIO",
				"payment_entry": pe.name, "mode": row.mode, "payment_kind": row.payment_kind})
			self.assertEqual(receipts.record_receipt_print(self.folio, out.name)["status"], "void")
			self.assertEqual(receipts.payment_receipt(self.folio, row.name)["header"]["status"], "original")
			self.assertEqual(receipts.record_receipt_print(self.folio, row.name)["revision"], 1)
			self.assertEqual(receipts.record_receipt_print(self.folio, out.name)["revision"], 2)

	def assert_linked_source(self, row, pe):
		doc = receipts.payment_receipt(self.folio, row.name)
		self.assertEqual((doc["header"]["receipt_no"], doc["payment"]["mode"], doc["header"]["received_on"]),
			(pe.name, pe.mode_of_payment, pe.creation))

	def test_sales_order_deposit_uses_explicit_entry(self):
		with self.bridge() as (row, pe, _):
			pe.creation = "2026-03-01 10:11:12"
			self.assert_linked_source(row, pe)

	def test_transferred_in_receipt_uses_explicit_entry(self):
		with self.bridge() as (row, pe, _):
			row.transferred_from = "OTHER-FOLIO"
			pe.creation = "2026-03-01 10:11:12"
			self.assert_linked_source(row, pe)

	def test_explicit_reversal_link_keeps_native_details_and_separate_history(self):
		with self.bridge() as (row, pe, _):
			doc = receipts._read_folio(self.folio)
			out = doc.append("payments", {"name": "UT-REV", "reversal_of": pe.name,
				"amount": -20, "mode": row.mode, "payment_kind": "Refund"})
			self.assert_linked_source(out, pe)
			self.assertEqual(receipts.record_receipt_print(self.folio, out.name)["revision"], 1)
			self.assertEqual(receipts.record_receipt_print(self.folio, row.name)["revision"], 1)

	def test_existing_plain_reference_audit_survives_native_permission_change(self):
		with self.bridge() as (row, pe, permission):
			# The older printer used the PE number even when the sole link was a reference.
			receipts.record_receipt_print(self.folio, row.name)
			row.payment_entry = None
			self.assert_linked_source(row, pe)
			permission.return_value = False
			preview = receipts.payment_receipt(self.folio, row.name)["header"]
			self.assertEqual((preview["receipt_no"], preview["status"]), (pe.name, "copy"))
			self.assertEqual(receipts.record_receipt_print(self.folio, row.name)["revision"], 2)

	def test_partial_transfer_in_prints_five_from_twenty(self):
		with self.bridge() as (row, pe, _):
			row.amount = 5
			row.transferred_from = "SOURCE-FOLIO"
			pe.received_amount = 20
			pe.mode_of_payment = "MTN Mobile Money"
			pe.creation = "2026-03-01 10:11:12"
			doc = receipts.payment_receipt(self.folio, row.name)
			h, payment = doc["header"], doc["payment"]
			self.assertEqual((h["receipt_no"], payment["mode"], h["received_on"]),
				(pe.name, "MTN Mobile Money", pe.creation))
			self.assertEqual(payment["amount"], 5)
			self.assertIn("Five", h["amount_in_words"])
			self.assertNotIn("Twenty", h["amount_in_words"])

	def test_transfer_out_prints_its_own_fx_at_positive_magnitude(self):
		with self.bridge() as (row, pe, _):
			row.transferred_to = "DESTINATION-FOLIO"
			row.amount, row.fx_amount, row.currency = -20, -10, "GBP"
			row.exchange_rate, row.exchange_rate_date = 2, TODAY
			pe.received_amount, pe.paid_to_account_currency = 16, "EUR"
			pe.base_received_amount, pe.target_exchange_rate = 20, 1.25
			doc = receipts.payment_receipt(self.folio, row.name)
			p = doc["payment"]
			self.assertEqual(doc["header"]["status"], "void")
			self.assertEqual((p["amount"], p["currency"], p["fx_amount"], p["fx_currency"],
				p["exchange_rate"], p["exchange_rate_date"]), (20, "USD", 10, "GBP", 2, TODAY))

	def test_compare_unmarked_allocation_to_native_home_amount(self):
		with self.bridge() as (row, pe, _):
			pe.received_amount, pe.paid_to_account_currency = 5, "EUR"
			pe.base_received_amount, pe.target_exchange_rate = 20, 4
			pe.posting_date = TODAY
			row.amount = 20
			p = receipts.payment_receipt(self.folio, row.name)["payment"]
			self.assertEqual((p["amount"], p["fx_amount"], p["fx_currency"], p["exchange_rate"]),
				(20, 5, "EUR", 4))
			row.amount = 5
			row.fx_amount = None
			p = receipts.payment_receipt(self.folio, row.name)["payment"]
			self.assertEqual((p["amount"], p["currency"], p["fx_amount"], p["fx_currency"]),
				(5, "USD", None, None))
