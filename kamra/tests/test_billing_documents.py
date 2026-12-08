from unittest.mock import patch

import frappe

from kamra import erp_bridge, receipts
from kamra.tests.test_payment_receipt import ReceiptFixture


class TestBillingDocuments(ReceiptFixture):
	def setUp(self):
		super().setUp()
		self._stack.enter_context(patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True))
		self.invoice = dict(name="SI-1", outstanding=42, print_format="Hotel Invoice")
		self.receipt = dict(payment_entry="PE-1", row=1, print_format="Customer Payment Receipt")
		self.requested = [dict(doctype="Payment Entry", name="PE-1"), dict(doctype="Sales Invoice", name="SI-1")]
		self.contacts = {"SI-1": "guest@example.org", "PE-1": "guest@example.org"}
		self.voucher_fields = {}
		self.email_permission = self._stack.enter_context(patch.object(frappe, "has_permission", wraps=frappe.has_permission))
		original_permission = frappe.has_permission._mock_wraps
		def permission(dt, *args, **kw):
			if isinstance(dt, str) and dt in ("Sales Invoice", "Payment Entry") and kw.get("ptype") == "email":
				return True
			return original_permission(dt, *args, **kw)
		self.email_permission.side_effect = permission
		load = frappe.get_doc
		def get_doc(dt, *args, **kw):
			if isinstance(dt, str) and dt in ("Sales Invoice", "Payment Entry"):
				return frappe._dict(**self.voucher_fields.get(args[0], {}), contact_email=self.contacts.get(args[0]), flags=frappe._dict(customer_receipt={"legend": "COPY 9"}), run_method=lambda *args: None)
			return load(dt, *args, **kw)
		self._stack.enter_context(patch.object(frappe, "get_doc", side_effect=get_doc))
		entry = frappe.get_doc("Folio", self.folio)
		entry.payments[0].payment_entry = "PE-1"
		self._stack.enter_context(patch.object(receipts, "_read_folio", return_value=entry))
		self.result = dict(invoice=self.invoice, receipts=[self.receipt], credit_notes=[])

	def test_missing_script(self):
		with patch.object(erp_bridge, "get_bridge_script", return_value=None), patch.object(erp_bridge, "run_bridge_script") as run:
			self.assertFalse(receipts.billing_documents(self.folio)["available"])
			run.assert_not_called()

	def test_foreign_documents(self):
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print") as render:
			for dt in ("Sales Invoice", "Payment Entry"):
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
					receipts.document_pdf(self.folio, dt, "FOREIGN")
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
					receipts.email_billing_documents(self.folio, [self.requested[0], dict(doctype=dt, name="FOREIGN")])
			render.assert_not_called()

	def test_issue_before_render(self):
		issues = []
		def render(dt, name, fmt, as_pdf, doc):
			doc.run_method("before_print", {})
			self.assertEqual(doc.flags.customer_receipt["legend"], ["ORIGINAL", "COPY 1"][len(issues)])
			self.assertEqual((dt, name, fmt, as_pdf), ("Payment Entry", "PE-1", "Customer Payment Receipt", True))
			issues.append(frappe.db.count("Folio Reprint", {"folio": self.folio}))
			return b"%PDF-1"
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", side_effect=render):
			for _ in range(2):
				receipts.document_pdf(self.folio, "Payment Entry", "PE-1")
			self.assertEqual(issues, [1, 2])

	def test_send_one_email_and_guard_resend(self):
		folio = frappe.get_doc("Folio", self.folio)
		guest = frappe.db.get_value("Reservation", folio.reservation, "guest")
		frappe.db.set_value("Guest", guest, "email", "guest@example.org")
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", return_value=b"%PDF"), patch("frappe.core.doctype.communication.email.make", return_value={"name": "COMM-1"}) as mail:
			receipts.email_billing_documents(self.folio, self.requested)
			args = mail.call_args.kwargs
			self.assertEqual((args["doctype"], args["name"], args["recipients"]), ("Sales Invoice", "SI-1", ["guest@example.org"]))
			self.assertEqual(len(args["attachments"]), 2)
			with self.assertRaises(frappe.ValidationError):
				receipts.email_billing_documents(self.folio, self.requested[::-1], ["guest@example.org"])
			mail.assert_called_once()

	def test_property_refusal_precedes_lookup(self):
		with patch("kamra.crs.assert_property_access", side_effect=frappe.PermissionError), patch.object(erp_bridge, "bridge_call") as bridge:
			with self.assertRaises(frappe.PermissionError):
				receipts.billing_documents(self.folio)
			bridge.assert_not_called()

	def test_email_receipt_after_download_renders_copy_and_links_payment(self):
		self.contacts["PE-1"] = "desk@example.org"
		legends = []
		def render(dt, name, fmt, as_pdf, doc):
			doc.run_method("before_print", {})
			legends.append(doc.flags.customer_receipt["legend"])
			return b"%PDF"
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", side_effect=render), patch("frappe.core.doctype.communication.email.make", return_value={"name": "COMM-2"}) as mail:
			receipts.document_pdf(self.folio, "Payment Entry", "PE-1")
			receipts.email_billing_documents(self.folio, self.requested[:1], ["desk@example.org", "DESK@example.org"])
			self.assertEqual(legends, ["ORIGINAL", "COPY 1"])
			self.assertEqual(mail.call_args.kwargs["recipients"], ["desk@example.org"])
			self.assertEqual((mail.call_args.kwargs["doctype"], mail.call_args.kwargs["name"]), ("Payment Entry", "PE-1"))

	def test_disabled_runtime(self):
		with patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=False), patch.object(erp_bridge, "bridge_call") as bridge:
			self.assertFalse(receipts.billing_documents(self.folio)["available"])
			bridge.assert_not_called()

	def test_recipient_sources_follow_vouchers_after_reassignment(self):
		doc = receipts._read_folio(self.folio)
		frappe.db.set_value("Reservation", doc.reservation, "booking_contact_email", "new@example.org")
		self.contacts["PE-1"] = "original@example.org"
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print") as render:
			catalog = receipts.billing_documents(self.folio)
			self.assertEqual(catalog["receipts"][0]["recipients"], ["original@example.org"])
			self.assertEqual(catalog["invoice"]["recipients"], ["guest@example.org"])
			for to in ("new@example.org", "other@example.org"):
				with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
					receipts.email_billing_documents(self.folio, self.requested[:1], to)
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				receipts.email_billing_documents(self.folio, self.requested)
			render.assert_not_called()

	def test_every_voucher_needs_email_permission_before_issue(self):
		allowed = self.email_permission.side_effect
		def deny(dt, *args, **kwargs):
			if dt == "Payment Entry" and kwargs.get("ptype") == "email":
				if kwargs.get("throw"):
					raise frappe.PermissionError
				return False
			return allowed(dt, *args, **kwargs)
		self.email_permission.side_effect = deny
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print") as render:
			with self.assertRaises(frappe.PermissionError):
				receipts.email_billing_documents(self.folio, self.requested[::-1], "guest@example.org")
			render.assert_not_called()
			self.assertFalse(frappe.db.exists("Folio Reprint", {"folio": self.folio}))

	def test_explicit_blank_recipients(self):
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print") as render:
			reservation = receipts._read_folio(self.folio).reservation
			frappe.db.set_value("Reservation", reservation, "booking_contact_email", "guest@example.org")
			for blank in ([], "", "  "):
				with self.assertRaises(frappe.ValidationError):
					receipts.email_billing_documents(self.folio, self.requested, blank)
			render.assert_not_called()

	def test_shared_customer_requires_window_payer_for_each_voucher(self):
		window = receipts._read_folio(self.folio)
		prop = frappe.get_cached_doc("Property", self.prop)
		shared = "UT shared customer"
		unrelated = "default@example.org"
		self.voucher_fields = {
			"SI-1": dict(customer=shared, contact_person="Shared default"),
			"PE-1": dict(party_type="Customer", party=shared, contact_person="Shared default"),
		}
		self.contacts = dict.fromkeys(self.voucher_fields, unrelated)
		frappe.db.set_value("Guest", window.guest, "email", "lead@example.org")
		agent = frappe.get_doc(dict(doctype="Travel Agent", agent_name="UT billing agency",
			contact_email="agency@example.org")).insert()
		company = frappe.get_doc(dict(doctype="Corporate Account", company_name="UT billing company",
			contact_email="company@example.org")).insert()
		get_value = frappe.db.get_value
		def payer_data(doctype, *args, **kwargs):
			if doctype == "Customer" and args and args[0] == shared:
				return frappe._dict(email_id=unrelated, customer_primary_contact=None)
			return get_value(doctype, *args, **kwargs)
		self._stack.enter_context(patch.object(frappe.db, "get_value", side_effect=payer_data))
		with patch.dict(prop.__dict__, walk_in_customer=shared), patch.object(erp_bridge, "bridge_call", return_value=self.result):
			occupant = frappe.get_doc(dict(doctype="Guest", first_name="Second", last_name="Occupant",
				email="occupant@example.org")).insert()
			window.update(dict(window_no=2, payee_type="Guest", bill_to_name=occupant.full_name))
			# The second guest's window inherits the lead guest's profile at creation.
			self.voucher_fields["PE-1"]["kamra_guest"] = window.guest
			for payee, link, address in (("Guest", None, "lead@example.org"),
					("Travel Agent", ("payee_agent", agent.name), "agency@example.org"),
					("Company", ("payee_company", company.name), "company@example.org")):
				window.payee_type = payee
				if link:
					window.bill_to_name = None
					window.set(*link)
				self.contacts = dict.fromkeys(self.voucher_fields, unrelated)
				with self.subTest(payee=payee):
					result = receipts.billing_documents(self.folio)
					self.assertEqual(result["invoice"]["recipients"], [])
					self.assertEqual(result["receipts"][0]["recipients"], [])
					with self.assertRaises(frappe.PermissionError):
						receipts.email_billing_documents(self.folio, self.requested, unrelated)
					self.contacts["PE-1"] = address
					# Only a voucher addressed to the verified window payer is eligible.
					receipt = receipts.billing_documents(self.folio)["receipts"][0]
					self.assertEqual(receipt["recipients"], [address] if link else [])
					if payee == "Guest":
						self.voucher_fields["PE-1"]["kamra_guest"] = occupant.name
						self.contacts["PE-1"] = unrelated
						self.assertEqual(receipts.billing_documents(self.folio)["receipts"][0]["recipients"], [occupant.email])

	def test_fiscal_gate_precedes_pdf_and_all_bundle_attachments(self):
		window = receipts._read_folio(self.folio)
		window.status = "Closed"
		final = dict(state="fiscalised", sales_invoice="SI-1", fdn="UT-FDN", verification_code="UT-VC",
			charges_tax=True, efris_enrolled=True)
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", return_value=b"%PDF") as render, patch("frappe.core.doctype.communication.email.make", return_value={"name":"COMM"}) as mail:
			for state, message in ((dict(state="pending"), "still pending"),
					(dict(final, sandbox=True), "test fiscal service"), (dict(state="unverified"), "status is unavailable")):
				for output in ("pdf", "email"):
					with self.subTest(state=state, output=output), patch("kamra.fiscal.fiscal_status", return_value=state):
						with self.assertRaisesRegex(frappe.ValidationError, message):
							if output == "pdf":
								receipts.document_pdf(self.folio, "Sales Invoice", "SI-1")
							else:
								receipts.email_billing_documents(self.folio, self.requested)
						self.assertFalse(frappe.db.exists("Folio Reprint", {"folio": self.folio}))
						render.assert_not_called()
						mail.assert_not_called()
			with patch("kamra.fiscal.fiscal_status", return_value=final):
				receipts.document_pdf(self.folio, "Sales Invoice", "SI-1")
				render.assert_called_once()

	def test_explicit_json_null_is_different_from_omission(self):
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", return_value=b"%PDF") as render, patch("frappe.core.doctype.communication.email.make", return_value={"name":"COMM"}) as mail:
			with self.assertRaises(frappe.ValidationError):
				receipts.email_billing_documents(self.folio, self.requested, recipients=None)
			render.assert_not_called()
			mail.assert_not_called()
			self.assertEqual(receipts.email_billing_documents(self.folio, self.requested)["sent_to"], ["guest@example.org"])

	def test_required_copy_reason_for_download_and_email(self):
		from kamra.settings import clear_cache, write_kv
		write_kv(self.prop, "receipt_reprint_reason_required", 1)
		clear_cache(self.prop)
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", return_value=b"%PDF") as render, patch("frappe.core.doctype.communication.email.make", return_value={"name":"COMM"}):
			receipts.document_pdf(self.folio, "Payment Entry", "PE-1")
			with self.assertRaises(frappe.ValidationError):
				receipts.document_pdf(self.folio, "Payment Entry", "PE-1")
			with self.assertRaises(frappe.ValidationError):
				receipts.email_billing_documents(self.folio, self.requested[:1], "guest@example.org")
			render.assert_called_once()
			receipts.document_pdf(self.folio, "Payment Entry", "PE-1", reason="Printer jam")
			receipts.email_billing_documents(self.folio, self.requested[:1], "guest@example.org", reason="Guest request")
			for reason in ("Printer jam", "Guest request"):
				self.assertTrue(frappe.db.exists("Folio Reprint", {"folio": self.folio, "reason": reason}))

	def test_exclusions_and_retry(self):
		a, b = "guest@example.org", "desk@example.org"
		self.contacts["PE-1"] = a + ", " + b
		with patch.object(erp_bridge, "bridge_call", return_value=self.result), patch.object(frappe, "get_print", return_value=b"%PDF"), patch("frappe.core.doctype.communication.email.make") as mail:
			mail.return_value = {"name":"COMM", "emails_not_sent_to": b.upper()}
			result = receipts.email_billing_documents(self.folio, self.requested[:1], [a,b])
			self.assertEqual((result["sent_to"], result["not_sent_to"]), ([a], [b]))
			with self.assertRaises(frappe.ValidationError):
				receipts.email_billing_documents(self.folio, self.requested[:1], [a])
			result = receipts.email_billing_documents(self.folio, self.requested[:1], [b])
			self.assertEqual((result["sent_to"], result["not_sent_to"]), ([], [b]))
			mail.return_value = {"name":"COMM-2", "emails_not_sent_to": ""}
			result = receipts.email_billing_documents(self.folio, self.requested[:1], [b])
			self.assertEqual(result["sent_to"], [b])


# Persist native ERP rows for rendering without posting accounting entries.
def store_doc(dt, name, **fields):
	doc = frappe.new_doc(dt)
	doc.update(fields)
	doc.name = name
	doc.db_insert()
	return doc


class TestNativeBillingOutput(ReceiptFixture):
	def test_shared_default_contact_on_native_sales_invoice(self):
		if "erpnext" not in frappe.get_installed_apps():
			self.skipTest("Requires ERPNext Customer and Sales Invoice")
		unrelated = "walk-in-default@example.org"
		contact = store_doc("Contact", "UT Shared Contact", first_name="Shared", email_id=unrelated)
		customer = store_doc("Customer", "UT Shared Customer", customer_name="UT Shared Customer",
			customer_primary_contact=contact.name, email_id=unrelated)
		store_doc("Dynamic Link", "UT Shared Contact Link", parent=contact.name, parenttype="Contact",
			parentfield="links", link_doctype="Customer", link_name=customer.name)
		invoice = store_doc("Sales Invoice", "UT-OUTPUT-SHARED", customer=customer.name,
			contact_person=contact.name, contact_email=unrelated)
		prop = frappe.get_cached_doc("Property", self.prop)
		window = frappe.get_doc("Folio", self.folio)
		window.update(dict(window_no=2, payee_type="Guest", bill_to_name="Second occupant"))
		listing = dict(invoice=dict(name=invoice.name, print_format="Hotel Invoice"))
		with patch.dict(prop.__dict__, walk_in_customer=customer.name), patch.object(receipts, "_read_folio", return_value=window), patch.object(erp_bridge, "bridge_call", return_value=listing):
			for captured in (unrelated, ""):
				frappe.db.set_value("Sales Invoice", invoice.name, "contact_email", captured)
				with self.subTest(captured=captured):
					self.assertEqual(receipts.billing_documents(self.folio)["invoice"]["recipients"], [])
			# A later payee can even own the address ERPNext copied. Only
			# independent evidence on the issued voucher authorizes that payee.
			agent = frappe.get_doc(dict(doctype="Travel Agent", agent_name="UT Default Agency",
				contact_email=unrelated)).insert()
			store_doc("Dynamic Link", "UT Shared Agency Contact", parent=contact.name, parenttype="Contact",
				parentfield="links", link_doctype="Travel Agent", link_name=agent.name)
			window.update(dict(payee_type="Travel Agent", payee_agent=agent.name, bill_to_name=None))
			for person in (contact.name, None):
				frappe.db.set_value("Sales Invoice", invoice.name, {"contact_email": unrelated, "contact_person": person})
				with self.subTest(default_contact=person):
					self.assertEqual(receipts.billing_documents(self.folio)["invoice"]["recipients"], [])

	def test_statutory_credit_note_pdf(self):
		from io import BytesIO

		from frappe.core.doctype.server_script.server_script_utils import run_server_script_for_doc_event
		from frappe.model import document
		from pypdf import PdfReader

		if "erpnext" not in frappe.get_installed_apps() or not frappe.db.exists("Print Format", "Hotel Invoice"):
			self.skipTest("Requires ERPNext and the SiteOps Hotel Invoice print format")

		company = store_doc("Company", "UT Output Seller", company_name="UT Output Seller", tax_id="SELLER-123", default_currency="USD")
		customer = store_doc("Customer", "UT Output Buyer", customer_name="Buyer <b>A</b>", tax_id="BUYER-456")
		values = dict(company=company.name, customer=customer.name, customer_name=customer.customer_name,
			currency="USD", posting_date="2026-01-15", grand_total=118, net_total=100, docstatus=1)
		invoice = store_doc("Sales Invoice", "UT-OUTPUT-INV", **values)
		note = store_doc("Sales Invoice", "UT-OUTPUT-CN", **{**values, "is_return":1, "return_against":invoice.name,
			"grand_total":-118, "net_total":-100, "total_taxes_and_charges":-18, "remarks":"Room rate correction"})
		store_doc("Sales Invoice Item", "UT-OUTPUT-ITEM", parent=note.name, parenttype="Sales Invoice",
			parentfield="items", idx=1, item_code="ROOM", description="Room &amp; breakfast <i>credit</i>", qty=-1,
			rate=100, amount=-100, net_amount=-100, docstatus=1)
		store_doc("Sales Taxes and Charges", "UT-OUTPUT-VAT", parent=note.name, parenttype="Sales Invoice",
			parentfield="taxes", idx=1, charge_type="On Net Total", account_head="VAT", rate=18,
			tax_amount=-18, tax_amount_after_discount_amount=-18, docstatus=1)
		# Observe what SiteOps supplies before Kamra assigns the locked copy legend.
		lines = []
		fixture_dispatch = document.run_server_script_for_doc_event
		def observe_event(doc, event):
			if event == "before_print" and doc.doctype == "Sales Invoice" and doc.name == note.name:
				# AuditTestCase pauses ERP scripts while creating its hotel fixtures.
				run_server_script_for_doc_event(doc, event)
				lines.append(doc.flags.hotel_invoice_lines)
			else:
				fixture_dispatch(doc, event)

		listing = dict(invoice=None, receipts=[], credit_notes=[dict(name=note.name, print_format="Hotel Invoice")])
		with patch.object(erp_bridge, "bridge_call", return_value=listing), patch.object(document, "run_server_script_for_doc_event", side_effect=observe_event):
			for legend in ("ORIGINAL", "COPY 1"):
				receipts.document_pdf(self.folio, "Sales Invoice", note.name)
				pdf = frappe.local.response.filecontent
				self.assertTrue(pdf.startswith(b"%PDF"))
				content = " ".join(" ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages).split())
				for token in ("CREDIT NOTE", invoice.name, note.name, "2026-01-15", "USD", "SELLER-123",
						"BUYER-456", "Buyer <b>A</b>", "Room & breakfast credit", "Room rate correction", "-118", "-100", legend):
					self.assertIn(token, content)
		self.assertEqual(lines, [[{"tax": -18, "gross": -118}]] * 2)


class TestHistoricalCustomerBilling(ReceiptFixture):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if "erpnext" not in frappe.get_installed_apps():
			return
		from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

		# Standalone ERPNext test sites lack these optional bridge links.
		fields = {}
		for dt, field in (("Property", "walk_in_customer"), ("Guest", "customer"), ("Corporate Account", "customer")):
			if not frappe.get_meta(dt).has_field(field):
				fields[dt] = [dict(fieldname=field, label=field, fieldtype="Link", options="Customer")]
		create_custom_fields(fields)

	def setUp(self):
		if "erpnext" not in frappe.get_installed_apps():
			self.skipTest("Requires native ERPNext billing vouchers")
		super().setUp()

	def _submit_invoice(self, customer, contact):
		from frappe.utils import today
		from erpnext.setup.setup_wizard.operations.install_fixtures import install, install_company

		year = today()[:4]
		install("Uganda")
		install_company(frappe._dict(fy_start_date=f"{year}-01-01", fy_end_date=f"{year}-12-31",
			company_name="UT Historical Seller", company_abbr="UTHS", currency="USD", country="Uganda",
			chart_of_accounts="Standard"))
		seller = frappe.get_doc("Company", "UT Historical Seller")
		prices = frappe.get_doc(dict(doctype="Price List", price_list_name="UT Historical Prices",
			enabled=1, selling=1, currency="USD")).insert()
		invoice = frappe.get_doc(dict(doctype="Sales Invoice", customer=customer.name, company=seller.name,
			contact_person=contact.name, contact_email=contact.email_id, currency="USD", posting_date=today(),
			selling_price_list=prices.name, price_list_currency="USD", plc_conversion_rate=1,
			items=[dict(item_name="Room", description="Room", qty=1, rate=100, uom="Nos",
				income_account=seller.default_income_account, cost_center=seller.cost_center)])).insert()
		invoice.submit()
		self.assertEqual(invoice.reload().docstatus, 1)
		return invoice

	def test_submitted_invoice_after_walk_in_customer_changes(self):
		shared_email = "shared-default@example.org"
		contact = store_doc("Contact", "UT Historical Contact", first_name="Shared", email_id=shared_email)
		old = store_doc("Customer", "UT Counter A", customer_name="UT Counter A",
			customer_primary_contact=contact.name, email_id=shared_email)
		new = store_doc("Customer", "UT Counter B", customer_name="UT Counter B")
		store_doc("Dynamic Link", "UT Historical Customer Link", parent=contact.name, parenttype="Contact",
			parentfield="links", link_doctype="Customer", link_name=old.name)
		frappe.db.set_value("Property", self.prop, "walk_in_customer", old.name)
		invoice = self._submit_invoice(old, contact)
		self.assertEqual(invoice.contact_email, shared_email)

		listing = dict(invoice=dict(name=invoice.name, print_format="Hotel Invoice"))
		documents = [dict(doctype="Sales Invoice", name=invoice.name)]
		with patch.object(erp_bridge, "bridge_call", return_value=listing), patch.object(frappe, "get_print", return_value=b"%PDF") as render, patch("frappe.core.doctype.communication.email.make", return_value={"name":"COMM"}) as mail:
			self.assertEqual(receipts.billing_documents(self.folio)["invoice"]["recipients"], [])
			frappe.db.set_value("Property", self.prop, "walk_in_customer", new.name)
			self.assertEqual(frappe.get_cached_doc("Property", self.prop).walk_in_customer, new.name)
			with self.subTest(operation="catalog"):
				self.assertEqual(receipts.billing_documents(self.folio)["invoice"]["recipients"], [])
			with self.subTest(operation="email"), self.assertRaises(frappe.PermissionError):
				receipts.email_billing_documents(self.folio, documents, [shared_email])
			render.assert_not_called()
			mail.assert_not_called()

	def test_dedicated_payer_receives_own_customer_voucher(self):
		window = frappe.get_doc("Folio", self.folio)
		for dt, address in (("Guest", "guest@example.org"), ("Corporate Account", "billing@example.org")):
			customer = store_doc("Customer", f"UT Dedicated {dt}", customer_name=f"UT Dedicated {dt}", email_id=address)
			payment = store_doc("Payment Entry", f"UT-DEDICATED-{dt}", party_type="Customer", party=customer.name)
			row = window.payments[0]
			row.payment_entry = payment.name
			listing = dict(receipts=[dict(payment_entry=payment.name, row=row.idx, print_format="Customer Payment Receipt")])
			with self.subTest(payer=dt), patch.object(receipts, "_read_folio", return_value=window), patch.object(erp_bridge, "bridge_call", return_value=listing):
				with self.subTest(linked=False):
					self.assertEqual(receipts.billing_documents(self.folio)["receipts"][0]["recipients"], [])
				if dt == "Guest":
					frappe.db.set_value("Guest", window.guest, {"customer": customer.name, "email": address})
					window.payee_type = "Guest"
				else:
					company = frappe.get_doc(dict(doctype=dt, company_name="UT Dedicated Payer", customer=customer.name,
						contact_email=address)).insert()
					window.update(dict(payee_type="Company", payee_company=company.name))
				self.assertEqual(receipts.billing_documents(self.folio)["receipts"][0]["recipients"], [address])
				# A second registered payer makes the ERP account ambiguous.
				frappe.get_doc(dict(doctype="Guest", first_name=f"Other {dt}", customer=customer.name)).insert()
				self.assertEqual(receipts.billing_documents(self.folio)["receipts"][0]["recipients"], [])

	def test_dedicated_guest_named_on_invoice_window(self):
		email = "guest-payer@example.org"
		contact = store_doc("Contact", "UT Guest Contact", first_name="Guest", email_id=email)
		customer = store_doc("Customer", "UT Guest Customer", customer_name="UT Guest Customer",
			customer_primary_contact=contact.name, email_id=email)
		store_doc("Dynamic Link", "UT Guest Customer Link", parent=contact.name, parenttype="Contact",
			parentfield="links", link_doctype="Customer", link_name=customer.name)
		window = frappe.get_doc("Folio", self.folio)
		frappe.db.set_value("Guest", window.guest, {"customer": customer.name, "email": email})
		window.update(dict(payee_type="Guest", bill_to_name="Third Party"))
		invoice = self._submit_invoice(customer, contact)
		self.assertFalse(invoice.get("kamra_guest"))
		self.assertEqual(invoice.contact_email, email)
		self.assertEqual(receipts._voucher_recipients("Sales Invoice", invoice.name, window), [])
		window.bill_to_name = frappe.db.get_value("Guest", window.guest, "full_name")
		self.assertEqual(receipts._voucher_recipients("Sales Invoice", invoice.name, window), [email])

	def test_dedicated_company_invoice_names_linked_contact(self):
		email = "accounts-payable@example.org"
		contact = store_doc("Contact", "UT Company Contact", first_name="Accounts", email_id=email)
		customer = store_doc("Customer", "UT Company Customer", customer_name="UT Company Customer",
			customer_primary_contact=contact.name, email_id=email)
		company = frappe.get_doc(dict(doctype="Corporate Account", company_name="UT Company Payer",
			customer=customer.name)).insert()
		self.assertFalse(company.contact_email)
		for dt, name in (("Customer", customer.name), ("Corporate Account", company.name)):
			store_doc("Dynamic Link", f"UT Company Contact {dt}", parent=contact.name, parenttype="Contact",
				parentfield="links", link_doctype=dt, link_name=name)
		window = frappe.get_doc("Folio", self.folio)
		window.update(dict(payee_type="Company", payee_company=company.name))
		invoice = self._submit_invoice(customer, contact)
		self.assertEqual(invoice.contact_person, contact.name)
		self.assertEqual(receipts._voucher_recipients("Sales Invoice", invoice.name, window), [email])

	def test_company_cannot_email_former_walk_in_customer_contact(self):
		email = "old-counter@example.org"
		contact = store_doc("Contact", "UT Old Counter Contact", first_name="Counter", email_id=email)
		old = store_doc("Customer", "UT Old Counter", customer_name="UT Old Counter")
		new = store_doc("Customer", "UT New Counter", customer_name="UT New Counter")
		store_doc("Dynamic Link", "UT Old Counter Contact Link", parent=contact.name, parenttype="Contact",
			parentfield="links", link_doctype="Customer", link_name=old.name)
		company = frappe.get_doc(dict(doctype="Corporate Account", company_name="UT Counter Company")).insert()
		frappe.db.set_value("Folio", self.folio, {"payee_type": "Company", "payee_company": company.name})
		frappe.db.set_value("Property", self.prop, "walk_in_customer", old.name)
		invoice = self._submit_invoice(old, contact)
		self.assertEqual(invoice.contact_person, contact.name)
		frappe.db.set_value("Property", self.prop, "walk_in_customer", new.name)
		frappe.db.set_value("Corporate Account", company.name, "customer", old.name)
		self.assertFalse(company.contact_email)

		listing = dict(invoice=dict(name=invoice.name, print_format="Hotel Invoice"))
		documents = [dict(doctype="Sales Invoice", name=invoice.name)]
		with patch.object(erp_bridge, "bridge_call", return_value=listing), patch.object(frappe, "get_print", return_value=b"%PDF") as render, patch("frappe.core.doctype.communication.email.make", return_value={"name":"COMM"}) as mail:
			with self.subTest(operation="catalog"):
				self.assertEqual(receipts.billing_documents(self.folio)["invoice"]["recipients"], [])
			with self.subTest(operation="email"), self.assertRaises(frappe.PermissionError):
				receipts.email_billing_documents(self.folio, documents, [email])
			render.assert_not_called()
			mail.assert_not_called()
