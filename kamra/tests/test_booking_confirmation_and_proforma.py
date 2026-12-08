"""Reservation confirmation and delivery of an issued proforma snapshot."""
import json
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
		with patch("kamra.receipt_voucher.receipt_voucher", return_value=("PE-7", True, False, self.folio)):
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

	def test_confirmation_net_of_unlinked_deposit_refund(self):
		from kamra import cashier
		cashier.open_session(self.res.property, 0)
		api.add_folio_payment(self.folio, "Cash", 200, kind="Advance")
		api.add_folio_payment(self.folio, "Cash", 30, kind="Security Deposit")
		api.refund_folio_payment(self.folio, 200, "Cash", reason="Return advance")
		confirmation = api.booking_quotation(self.res.name)["confirmation"]
		self.assertEqual(confirmation["received"], 0)
		self.assertEqual(confirmation["balance_due"], self.res.amount_after_tax)
		self.assertEqual([r["amount"] for r in confirmation["deposits"]], [200, -200])

	def test_changed_guest_requires_reissue(self):
		from kamra.tests.audit_fixtures import make_guest
		pf = ledger.generate_proforma(self.folio)["proforma"]
		self.outgoing_account()
		frappe.db.set_value("Reservation", self.res.name, "guest", make_guest("Replacement", email="another@guest.test"))
		with patch("frappe.utils.pdf.get_pdf", return_value=quotation._blank_pdf()), self.assertRaisesRegex(frappe.ValidationError, "reissue|new proforma"):
			api.email_proforma(pf)
		self.assertFalse(frappe.db.exists("Communication", {"reference_doctype": "Proforma Folio", "reference_name": pf}))

	def test_unbound_snapshot_requires_reissue(self):
		pf = ledger.generate_proforma(self.folio)["proforma"]
		invoice = json.loads(frappe.db.get_value("Proforma Folio", pf, "payload"))
		invoice.pop("delivery_party", None)
		frappe.db.set_value("Proforma Folio", pf, "payload", json.dumps(invoice))
		self.outgoing_account()
		with patch("frappe.utils.pdf.get_pdf", return_value=quotation._blank_pdf()), self.assertRaisesRegex(frappe.ValidationError, "reissue|new proforma"):
			api.email_proforma(pf)

	def test_folio_capabilities_match_role_gates(self):
		from kamra.tests.audit_fixtures import ensure_user
		pf = ledger.generate_proforma(self.folio)["proforma"]
		for role in ("Finance", "Kamra Agent", "Night Auditor", "Front Desk", "Revenue Manager"):
			user = "ut.document." + role.replace(" ", "").lower() + "@test.local"
			ensure_user(user, [role])
			generate = role in ("Finance", "Kamra Agent", "Front Desk")
			deliver = role in ("Revenue Manager", "Front Desk")
			with self.subTest(role=role):
				if role == "Revenue Manager":
					with self.assertRaises(frappe.PermissionError):
						self.as_user(user, api.folio_invoice, self.folio)
				else:
					invoice = self.as_user(user, api.folio_invoice, self.folio)
					self.assertEqual(invoice["can_generate_proforma"], generate)
					self.assertEqual(invoice["can_deliver_proforma"], deliver)
				if generate:
					self.as_user(user, ledger.generate_proforma, self.folio)
				else:
					with self.assertRaises(frappe.PermissionError):
						self.as_user(user, ledger.generate_proforma, self.folio)
				with patch("frappe.utils.pdf.get_pdf", return_value=b"pdf"):
					if deliver:
						self.as_user(user, api.download_proforma_pdf, pf)
					else:
						with self.assertRaises(frappe.PermissionError):
							self.as_user(user, api.download_proforma_pdf, pf)

	def test_reservation_document_eligibility(self):
		for status in ("Held", "Confirmed", "Checked In", "Cancelled"):
			frappe.db.set_value("Reservation", self.res.name, "status", status)
			self.assertEqual(api.reservation_detail(self.res.name)["actions"]["can_quote"], status != "Cancelled")

	def test_company_remittance_currency(self):
		banks = [frappe._dict(bank="Bank", account_name=name, bank_account_no=name, account=name,
			company=company, disabled=disabled, is_company_account=1, is_credit_card=0)
			for name, company, disabled in (("Local", "H", 0), ("Foreign", "H", 0), ("Closed", "H", 1), ("Private", "X", 0))]
		def query(doctype, filters, **kwargs):
			if doctype == "Bank Account":
				return [b for b in banks if all(b.get(k) == v for k, v in filters.items())]
			if doctype == "Account":
				self.assertEqual(filters["company"], "H")
				return [frappe._dict(name=k, account_currency=v) for k, v in (("Local", "UGX"), ("Foreign", "USD"))]
			return []
		with patch("frappe.db.exists", return_value=True), patch("frappe.get_all", side_effect=query):
			lines = api._booking_payment_instructions("H")
		self.assertEqual(len(lines), 2)
		self.assertTrue(any("Local" in line and "UGX" in line for line in lines))
		self.assertTrue(any("Foreign" in line and "USD" in line for line in lines))

	def test_pdf_escapes_guest_without_evaluating_a_template(self):
		from html import escape
		doc = frappe.get_doc("Proforma Folio", ledger.generate_proforma(self.folio)["proforma"])
		invoice = json.loads(doc.payload)
		invoice["guest"]["name"] = '<script>&"'
		doc.payload = json.dumps(invoice)
		with patch("frappe.render_template", side_effect=AssertionError("PDF must render directly")), patch("frappe.utils.pdf.get_pdf") as pdf:
			api._proforma_pdf(doc)
		self.assertIn(escape(invoice["guest"]["name"]), pdf.call_args.args[0])

	def test_pdf_tax_basis(self):
		doc = frappe.get_doc("Proforma Folio", ledger.generate_proforma(self.folio)["proforma"])
		invoice = json.loads(doc.payload)
		for inclusive, amount in ((True, 14), (False, 14), (True, 0)):
			with self.subTest(inclusive=inclusive, amount=amount):
				invoice["tax_display"] = {"label": "VAT-X", "inclusive": inclusive, "amount": amount}
				doc.payload = json.dumps(invoice)
				with patch("frappe.utils.pdf.get_pdf") as pdf:
					api._proforma_pdf(doc)
				html = pdf.call_args.args[0]
				self.assertEqual("of which VAT-X" in html, bool(inclusive and amount))
				self.assertEqual("VAT-X" in html, bool(amount))

	def test_confirmation_respects_partial_legacy_allocation(self):
		from kamra.tests.audit_fixtures import post_legacy_advance
		name = post_legacy_advance(frappe.get_doc("Folio", self.folio), 100)
		basis = json.dumps({"receipts": {name: "40"}})
		frappe.db.set_value("Reservation", self.res.name, "legacy_advance_basis", basis)
		q = api.booking_quotation(self.res.name)
		self.assertEqual(q["confirmation"]["received"], 40)
		self.assertEqual(sum(r["amount"] for r in q["confirmation"]["deposits"]), 40)
		self.assertEqual(frappe.db.get_value("Reservation", self.res.name, "legacy_advance_basis"), basis)

	def test_named_window_uses_verified_occupant_and_detects_reassignment(self):
		from kamra.tests.audit_fixtures import make_guest

		guest = make_guest("UT Second Occupant", phone="+12025550144", email="occupant@guest.test")
		self.res.append("occupants", {"full_name": "UT Second Occupant", "phone": "+12025550144"})
		self.res.save()
		window = folio.open_window(self.res.name, payee_type="Guest", bill_to_name="UT Second Occupant")
		issued = frappe.get_doc("Proforma Folio", ledger.generate_proforma(window)["proforma"])
		self.assertEqual(api._verified_proforma_recipient(issued), "occupant@guest.test")

		# A different profile that now has the same contact details is still a different payee.
		frappe.db.set_value("Guest", guest, "phone", "+12025550145")
		make_guest("UT Second Occupant", phone="+12025550144", email="occupant@guest.test")
		with self.assertRaisesRegex(frappe.ValidationError, "new proforma"):
			api._verified_proforma_recipient(issued)

	def test_named_window_without_verified_contact_refuses_email(self):
		from kamra.tests.audit_fixtures import make_guest

		make_guest("UT Name Only", email="unrelated@guest.test")
		self.res.append("occupants", {"full_name": "UT Name Only"})
		self.res.save()
		window = folio.open_window(self.res.name, payee_type="Guest", bill_to_name="UT Name Only")
		issued = ledger.generate_proforma(window)["proforma"]
		self.outgoing_account()
		with patch("frappe.utils.pdf.get_pdf", return_value=quotation._blank_pdf()), self.assertRaises(frappe.ValidationError):
			api.email_proforma(issued)
		self.assertFalse(frappe.db.exists("Communication", {"reference_doctype": "Proforma Folio", "reference_name": issued}))

	def test_agent_and_company_windows_require_their_own_contact(self):
		self.outgoing_account()
		for doctype, field, payee, link in (("Travel Agent", "agent_name", "Travel Agent", "payee_agent"),
				("Corporate Account", "company_name", "Company", "payee_company")):
			with self.subTest(payee=payee):
				party = frappe.get_doc({"doctype": doctype, field: "UT Window Payee", "contact_email": "billing@payee.test"}).insert()
				window = folio.open_window(self.res.name, payee_type=payee, **{link: party.name})
				issued = frappe.get_doc("Proforma Folio", ledger.generate_proforma(window)["proforma"])
				self.assertEqual(api._verified_proforma_recipient(issued), "billing@payee.test")
				party.db_set("contact_email", "")
				for name in (issued.name, ledger.generate_proforma(window)["proforma"]):
					with patch("frappe.utils.pdf.get_pdf", return_value=quotation._blank_pdf()), self.assertRaises(frappe.ValidationError):
						api.email_proforma(name)

	def test_delivery_only_view_reads_latest_issued_estimate_with_property_scope(self):
		from kamra.tests.audit_fixtures import ensure_user

		user = "ut.document.revenue@test.local"
		ensure_user(user, ["Revenue Manager"])
		self.assertTrue(self.as_user(user, api.whoami)["proforma_delivery_only"])
		self.assertFalse(self.as_user(quotation.DESK, api.whoami)["proforma_delivery_only"])
		self.assertIsNone(self.as_user(user, api.latest_folio_proforma, self.folio))
		ledger.generate_proforma(self.folio)
		issued = ledger.generate_proforma(self.folio)
		before = frappe.db.count("Proforma Folio")
		found = self.as_user(user, api.latest_folio_proforma, self.folio)
		self.assertEqual(found["proforma"], issued["proforma"])
		self.assertEqual(found["invoice"]["estimate"], issued["invoice"]["estimate"])
		self.assertNotIn("delivery_party", found["invoice"])
		self.assertNotIn("email", found["invoice"]["guest"])
		self.assertEqual(before, frappe.db.count("Proforma Folio"))
		with self.assertRaises(frappe.PermissionError):
			self.as_user(quotation.NIGHT, api.latest_folio_proforma, self.folio)
		with patch("kamra.crs.assert_property_access", side_effect=frappe.PermissionError), self.assertRaises(frappe.PermissionError):
			self.as_user(user, api.latest_folio_proforma, self.folio)

	def test_confirmation_pdf_keeps_fractional_zero_decimal_units(self):
		q = api.booking_quotation(self.res.name)
		q["property"].update(currency="UGX", currency_symbol="UGX ")
		q["confirmation"].update(deposits=[{"receipt_no": "R1", "amount": 99.75}, {"receipt_no": "R2", "amount": 10}],
			received=109.75, balance_due=0.25)
		html = api._booking_quotation_html(q)
		for value in ("UGX 99.75", "UGX 10</td>", "UGX 109.75", "Balance due: UGX 0.25"):
			self.assertIn(value, html)

	def test_proforma_pdf_keeps_fractional_zero_decimal_units(self):
		doc = frappe.get_doc("Proforma Folio", ledger.generate_proforma(self.folio)["proforma"])
		invoice = json.loads(doc.payload)
		invoice["property"]["currency"] = "UGX"
		invoice["estimate"] = {"grand_total": 100, "balance": 0.25}
		invoice["payments"] = [{"receipt_no": "R1", "amount": 99.75}]
		invoice["folio"]["payments_total"] = 99.75
		doc.payload = json.dumps(invoice)
		with patch("frappe.utils.pdf.get_pdf") as pdf:
			api._proforma_pdf(doc)
		html = pdf.call_args.args[0]
		for value in ("UGX 99.75", "Estimated total: UGX 100</p>", "Estimated balance due: UGX 0.25"):
			self.assertIn(value, html)

	def test_reopened_window_keeps_issued_bill_to_name(self):
		agent = frappe.get_doc({"doctype": "Travel Agent", "agent_name": "UT Issued Payee"}).insert()
		window = folio.open_window(self.res.name, payee_type="Travel Agent", payee_agent=agent.name)
		issued = ledger.generate_proforma(window)
		agent.db_set("agent_name", "UT New Payee")
		reopened = api.latest_folio_proforma(window)
		self.assertEqual(reopened["proforma"], issued["proforma"])
		self.assertEqual(reopened["invoice"]["bill_to"], {"name": "UT Issued Payee"})
		self.assertEqual(reopened["invoice"]["guest"]["name"], issued["invoice"]["guest"]["name"])

	def test_pdf_labels_issued_billing_party_and_distinct_stay_guest(self):
		from html import escape

		doc = frappe.get_doc("Proforma Folio", ledger.generate_proforma(self.folio)["proforma"])
		invoice = json.loads(doc.payload)
		guest = invoice["guest"]["name"]
		for payee in ("UT Buyer <A&B>", guest, None):
			with self.subTest(payee=payee):
				invoice["bill_to"] = {"name": payee} if payee else None
				doc.payload = json.dumps(invoice)
				with patch("frappe.utils.pdf.get_pdf") as pdf:
					api._proforma_pdf(doc)
				header = pdf.call_args.args[0].split("<table>", 1)[0].split("<body>", 1)[-1]
				if payee:
					self.assertIn("Bill to: " + escape(payee), header)
				self.assertEqual("Guest: " + escape(guest) in header, bool(payee and payee != guest))
				self.assertEqual(header.count(escape(guest)), 1)
