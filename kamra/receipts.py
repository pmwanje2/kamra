"""Front-desk receipts and their per-document print history."""

import re
from typing import NamedTuple

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_fullname, getdate, now_datetime

from kamra import localization, stay_position
from kamra.authz import require_roles
from kamra.ledger import _money, copy_legend, round_money
from kamra.receipt_voucher import paired_source_payment, receipt_voucher
from kamra.settings import get_setting


class ReceiptSource(NamedTuple):
	row: Document
	entry: Document | None
	number: str
	history_numbers: tuple[str, ...]  # canonical write key first, then any older display numbers
	void: bool
	reversal: Document | None
	native_key: str | None


def _read_folio(name, lock=False):
	doc = frappe.get_doc("Folio", name, for_update=lock)
	doc.check_permission("read")
	return doc


def _closing_reversal(doc, row, originals):
	"""Return the row that extinguished the original home-currency amount."""
	from kamra.folio import without_cancelled_refunds

	remaining = abs(_money(row.amount))
	standing = {p.name for p in without_cancelled_refunds(doc.payments)}
	for other in doc.payments:
		refund = other.get("refund_of") in originals and other.name in standing
		if other is row or not (refund or other.get("reversal_of") in originals):
			continue
		amount = abs(_money(other.amount))
		if amount:
			remaining -= amount
			if remaining <= 0 or round_money(remaining, doc.property) == 0:
				return other
	return None


def _source(doc, payment):
	row = next((r for r in doc.payments if r.name == payment and r.parent == doc.name), None)
	if not row or row.mode == "Company Credit":
		frappe.throw(_("KMR-RCPT-001: Payment row not found on this folio."))
	link = row.get("payment_entry") or row.get("reversal_of")
	native_key, belongs, cancelled, _origin = receipt_voucher(doc.name, row)
	pe = None
	if native_key and belongs and frappe.has_permission("Payment Entry", "read", native_key):
		pe = frappe.get_doc("Payment Entry", native_key)

	outgoing = row.get("transferred_to") or row.get("reversal_of")
	originals = {row.name}
	if not outgoing:
		voucher = native_key if belongs else None
		if voucher:
			originals.add(voucher)
	reversal = _closing_reversal(doc, row, originals)
	void = bool(cancelled or (pe and pe.docstatus == 2) or reversal or row.get("transferred_to"))

	fallback = f"{doc.name}/{row.idx}"
	number = native_key if belongs else None
	# A transfer or reversal can point back to the original voucher. Keep
	# that child’s issue history separate when the voucher number is shared.
	shared = number and any(
		r.name != row.name and (outgoing or not (r.get("transferred_to") or r.get("reversal_of"))) and number in (r.get("payment_entry"), r.reference)
		for r in doc.payments
	)
	owns_history = number and (not shared or (link and not outgoing))
	numbers = (number, fallback) if owns_history else (fallback,)
	return ReceiptSource(row, pe, number or fallback, numbers, void, reversal, native_key)


def _history(folio, number):
	return {"folio": folio, "reprint_of": "Payment Receipt", "internal_number": number}


def _transfer_history_keys(folio, source, native):
	"""All receipt aliases for the original payment and its paired transfer legs."""
	row = source.row
	if row.get("transferred_to") or row.get("reversal_of"):
		return
	origin = row.get("transferred_from") or folio
	common = {"parenttype": "Folio", "parentfield": "payments"}
	if native and row.get("payment_entry") == native and frappe.db.has_column("Folio Payment", "payment_entry"):
		common["payment_entry"] = native
	payment = row.name
	if origin != folio:
		original = paired_source_payment(folio, row, common)
		if not original:
			return
		payment = original.name
		yield origin, f"{origin}/{original.idx}"
	outgoing = frappe.get_all("Folio Payment", filters={**common, "parent": origin,
		"transferred_to": ("is", "set"), "amount": ("<", 0)}, fields=["transfer_group_key", "transferred_to", "amount"])
	legs = {(leg.transfer_group_key, leg.transferred_to, -leg.amount) for leg in outgoing
	        if (leg.transfer_group_key or "").startswith(f"PT:{payment}:")}
	if legs:
		incoming = frappe.get_all("Folio Payment", filters={**common, "transferred_from": origin,
			"transfer_group_key": ("in", [key for key, _, _ in legs])}, fields=["transfer_group_key", "parent", "amount", "idx"])
		for leg in incoming:
			if (leg.transfer_group_key, leg.parent, leg.amount) in legs:
				yield leg.parent, f"{leg.parent}/{leg.idx}"


def _prior_issues(folio, source, lock=False):
	# A reversal/transfer-out has its own receipt even if it points to the original PE.
	native = source.native_key if source.native_key in source.history_numbers else None
	if not native and source.row.get("transferred_from") and source.native_key:
		# Only use this alias in the internal issue count. The receipt payload
		# still uses the caller-visible voucher from _source.
		key, owned, _, origin = receipt_voucher(folio, source.row, for_history=True)
		if owned and origin:
			native = key
	if lock and native and frappe.db.table_exists("Payment Entry"):
		frappe.db.get_value("Payment Entry", native, "name", for_update=True)

	rows = frappe.qb.DocType("Folio Reprint")
	scope = (rows.folio == folio) & rows.internal_number.isin((*source.history_numbers, native) if native else source.history_numbers)
	for parent, fallback in _transfer_history_keys(folio, source, native):
		numbers = (native, fallback) if native else (fallback,)
		scope |= (rows.folio == parent) & rows.internal_number.isin(numbers)
	history = frappe.qb.from_(rows).select(rows.name).where((rows.reprint_of == "Payment Receipt") & scope)
	prior = len((history.for_update() if lock else history).run())
	if native and frappe.db.table_exists("Comment"):
		comments = frappe.qb.DocType("Comment")
		issues = frappe.qb.from_(comments).select(comments.name).where(
			(comments.reference_doctype == "Payment Entry") & (comments.reference_name == native)
			& (comments.comment_type == "Info") & comments.content.like("[RCPT-ISSUE]%"))
		prior += len((issues.for_update() if lock else issues).run())
	return prior


def _running(doc):
	if doc.folio_type != "Group" and doc.reservation:
		try:
			position = stay_position.stay_position(doc.reservation)
		except Exception:
			# Historical reservations may no longer be priceable.
			position = None
		if position:
			paid, due = position["received"], position["estimated_balance_due"]
			return dict(stay_total=position["total_cost_of_stay"], paid_to_date=paid, received=paid,
				balance_due=due, estimated_balance_due=due, credit=position["credit"])
	total, paid = _money(doc.grand_total), _money(doc.payments_total)
	due = max(0, total - paid)
	return dict(stay_total=total, paid_to_date=paid, received=paid, balance_due=due,
		estimated_balance_due=due, credit=max(0, paid - total))


def _bill_to(doc, res):
	if doc.bill_to_name:
		return doc.bill_to_name
	guest = doc.guest_name or res.get("guest_name")
	group = doc.folio_type == "Group" and doc.group_booking
	if doc.payee_type == "Guest":
		if guest or not group:
			return guest
		return frappe.db.get_value("Group Booking", group, "group_name")
	payee = doc.payee_company or doc.payee_agent
	if payee:
		return payee
	if group:
		booking = frappe.db.get_value("Group Booking", group, ["company", "group_name"], as_dict=True)
		if booking:
			return booking.company or guest or booking.group_name
	return res.get("company") or guest



def _is_legacy_stay_payment(pe, res):
	if not pe or pe.get("kamra_payment_kind") or not pe.get("posting_date"):
		return False
	posted = getdate(pe.posting_date)
	return any(date and getdate(date) <= posted for date in (
		res.get("check_in_date"), res.get("actual_check_in"), res.get("checked_in_at")))


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_FRAPPE_HASH = re.compile(r"[0-9a-fA-F]{10,}")


def customer_reference(row, pe, key):
	retry_key = ((pe and pe.get("kamra_idempotency_key")) or "").strip()
	internal = {key, retry_key, row.name, row.parent, row.get("payment_entry"),
		row.get("reversal_of"), row.get("idempotency_key")}
	# Only a voucher with a separate retry key identifies its own reference
	# as customer data. A legacy folio row can still contain a retry token.
	for candidate, check_format in ((row.reference, True), (pe and pe.get("reference_no"), not retry_key)):
		value = (candidate or "").strip()
		if not value or value in internal or value.startswith(("deposit:", "folio:")):
			continue
		if check_format and (_UUID.fullmatch(value) or (_FRAPPE_HASH.fullmatch(value) and not value.isdigit())):
			continue
		if not pe and key and frappe.db.exists("Payment Entry", {"name": key, "reference_no": value}):
			return None
		return value
	return None


def _payment(row, pe, native_key, home):
	ref = customer_reference(row, pe, native_key)
	owner = (pe and pe.owner) or row.owner
	result = dict(mode=row.mode, amount=row.amount, currency=home if row.fx_amount else row.currency or home, reference=ref,
		received_by=get_fullname(owner) if owner else None, exchange_rate=row.exchange_rate,
		exchange_rate_date=row.exchange_rate_date, fx_amount=row.fx_amount,
		fx_currency=row.currency if row.fx_amount else None)
	if pe:
		outbound = pe.get("payment_type") == "Pay"
		account = "paid_from" if outbound else "paid_to"
		side = "paid" if outbound else "received"
		currency = pe.get(account + "_account_currency") or home
		value = pe.get(side + "_amount")
		home_amount = value if currency == home else pe.get("base_" + side + "_amount")
		# Each folio receipts its allocation of the voucher, including its own FX.
		if row.get("transferred_from") or row.get("transferred_to") or abs(_money(row.amount)) != abs(_money(home_amount)):
			result.update(mode=pe.mode_of_payment, amount=abs(row.amount), currency=home,
				fx_amount=abs(row.fx_amount) if row.fx_amount is not None else None)
			return result
		result.update(mode=pe.mode_of_payment, amount=value, currency=currency,
			fx_amount=None, fx_currency=None, exchange_rate=None, exchange_rate_date=None)
		if currency != home:
			result.update(amount=home_amount, currency=home, fx_amount=value,
				fx_currency=currency, exchange_rate=pe.get("source_exchange_rate" if outbound else "target_exchange_rate"),
				exchange_rate_date=pe.get("posting_date"))
		else:
			other = "paid_to" if outbound else "paid_from"
			foreign = pe.get(other + "_account_currency")
			if foreign and foreign != home:
				result.update(fx_amount=pe.get("received_amount" if outbound else "paid_amount"),
					fx_currency=foreign, exchange_rate=pe.get("target_exchange_rate" if outbound else "source_exchange_rate"),
					exchange_rate_date=pe.get("posting_date"))
	return result


def _applied_tax_invoice(doc, applied, prop, pack, locale, currency):
	"""Use the printed folio's verified invoice when naming an applied reference."""
	if not applied:
		return None
	from kamra.api import _invoice_has_vat, _resolve_billing_invoice
	from kamra.fiscal import fiscal_status, is_final

	fiscal = fiscal_status(doc) or {}
	reader = fiscal.get("sales_invoice")
	if fiscal and not is_final(fiscal):
		return None
	si = _resolve_billing_invoice(doc, prop, currency, reader)[0]
	if not si or si.name not in applied or (fiscal and reader != si.name):
		return None
	return si.name if _invoice_has_vat(si, locale.get("tax_label")) else None


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def payment_receipt(folio: str, payment: str) -> dict:
	doc = _read_folio(folio)
	source = _source(doc, payment)
	return _receipt_payload(doc, source, _prior_issues(folio, source))


def _receipt_payload(doc, source, prior_prints):
	row, pe = source.row, source.entry
	void, reversal = source.void, source.reversal
	prop = frappe.get_cached_doc("Property", doc.property)
	pack = localization.pack_for(doc.property)
	loc = pack.locale(prop)
	home = loc.get("currency") or prop.currency
	tender = _payment(row, pe, source.native_key, home)
	res = frappe.get_doc("Reservation", doc.reservation) if doc.reservation else frappe._dict()
	if row.payment_kind == "Refund" or row.amount < 0:
		tender["amount"] = abs(tender["amount"])
		if tender["fx_amount"] is not None:
			tender["fx_amount"] = abs(tender["fx_amount"])
		kind, title, note = "refund", _("Refund Voucher"), _("Refund paid by {mode}.").format(mode=tender["mode"])
	elif row.payment_kind == "Advance" and not _is_legacy_stay_payment(pe, res):
		kind, title = "advance_deposit", _("Advance Deposit Receipt")
		note = _("Advance received against your stay. Not a tax invoice; the tax invoice is issued at check-out.")
	else:
		kind, title = ("security_deposit", _("Security Deposit Receipt")) if row.payment_kind == "Security Deposit" else ("payment", _("Payment Receipt"))
		note = _("Payment received against guest folio.")
	applied = list(dict.fromkeys(r.reference_name for r in (pe.get("references") or [])
		if r.reference_doctype == "Sales Invoice" and r.reference_name)) if pe else []
	applied = [name for name in applied if frappe.has_permission("Sales Invoice", "read", name)]
	return {
		"header": dict(kind=kind, title=title, receipt_no=source.number, revision=prior_prints + 1,
			prior_issues=prior_prints, legend="VOID" if void else copy_legend(prior_prints + 1),
			status="void" if void else "copy" if prior_prints else "original",
			void_reason=row.get("void_reason") or (pe and pe.get("void_reason")) or (reversal and reversal.get("void_reason")),
			cancelled_on=row.get("cancelled_on") or (pe and pe.docstatus == 2 and (pe.get("cancelled_on") or pe.modified))
				or (reversal and reversal.creation),
			transferred_to=row.get("transferred_to"), business_date=row.posting_date,
			received_on=pe.creation if pe else row.creation, printed_on=now_datetime(),
			amount_in_words=localization.amount_in_words(pack, prop, tender["amount"]),
			paper=get_setting(doc.property, "receipt_paper"),
			reprint_reason_required=cint(get_setting(doc.property, "receipt_reprint_reason_required"))),
		"property": dict(name=prop.property_name, legal_name=prop.legal_name, gstin=prop.gstin,
			tax_id_label=loc.get("tax_id_label") or _("Tax ID"), currency=home, locale=loc.get("locale"),
			address=", ".join(part for part in (prop.address_line, prop.city, prop.state, prop.pincode) if part),
			phone=prop.phone, email=prop.email, logo_url=prop.logo_url),
		"party": dict(guest_name=doc.guest_name or res.guest_name, bill_to=_bill_to(doc, res)),
		"stay": dict(reservation=doc.reservation, room_label=frappe.db.get_value("Room", res.room, "room_number") if res.room else None,
			room_type=res.room_type, check_in=res.check_in_date, check_out=res.check_out_date, nights=res.nights,
			pax=cint(res.adults) + cint(res.children), meal_plan=res.meal_plan, group_booking=res.group_booking),
		"payment": tender, "running": _running(doc),
		"applied_to": applied,
		"applied_tax_invoice": _applied_tax_invoice(doc, applied, prop, pack, loc, home),
		"legal_note": note,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def record_receipt_print(folio: str, payment: str, reason: str | None = None) -> dict:
	try:
		doc = _read_folio(folio, lock=True)
		source = _source(doc, payment)
		history = _history(folio, source.history_numbers[0])
		revision = _prior_issues(folio, source, lock=True) + 1
		reason = (reason or "").strip()
		if revision > 1 and cint(get_setting(doc.property, "receipt_reprint_reason_required")) and not reason:
			frappe.throw(_("Enter a reason to reprint this receipt."))
		receipt = _receipt_payload(doc, source, revision - 1)
		header = receipt["header"]
		frappe.get_doc(dict(doctype="Folio Reprint", **history, property=doc.property, invoice_number=source.number,
			printed_by=frappe.session.user, printed_on=header["printed_on"], reason=reason, revision=revision)).insert(ignore_permissions=True)
	except Exception as exc:
		from kamra.api import _is_snapshot_conflict

		if not _is_snapshot_conflict(exc):
			raise
		frappe.throw(_("The print station could not print.") + " " + _("Try again"))
	return dict(receipt=receipt, receipt_no=header["receipt_no"], revision=revision,
		legend=header["legend"], status=header["status"])


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def posted_receipt_action(folio: str, idempotency_key: str) -> dict:
	"""Resolve the specific submission, including replay after a lost response."""
	doc = _read_folio(folio)
	row = next((r for r in doc.payments if idempotency_key and r.idempotency_key == idempotency_key), None)
	if (not row and idempotency_key and any(r.get("payment_entry") for r in doc.payments)
			and frappe.db.exists("DocType", "Payment Entry") and frappe.get_meta("Payment Entry").has_field("kamra_ref")):
		entry = frappe.db.get_value("Payment Entry", {
			"kamra_ref": doc.name, "reference_no": idempotency_key, "docstatus": 1,
		}, "name")
		if entry:
			row = next((r for r in doc.payments if r.get("payment_entry") == entry), None)
	return dict(payment=row.name if row and row.mode != "Company Credit" else None, preference=get_setting(doc.property, "print_receipt_after_payment"))


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def receipt_print_preference(property: str) -> str:
	"""The desk needs this before the click to open a browser print tab."""
	return get_setting(property, "print_receipt_after_payment")


_OUTPUT_ROLES = ("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
_OUTPUT_FORMATS = {"Sales Invoice": "Hotel Invoice", "Payment Entry": "Customer Payment Receipt"}


def _recipient_list(values, explicit=False):
	from frappe.utils import validate_email_address

	if isinstance(values, str):
		values = [values]
	if not isinstance(values, (list, tuple)) or any(v is not None and not isinstance(v, str) for v in values):
		frappe.throw(_("Enter a valid email address."))
	addresses = {}
	for value in (part for v in values if v for part in re.split("[,;]", v)):
		email = value.strip()
		if not email:
			continue
		if validate_email_address(email) != email or any(c in email for c in "\r\n<>,; "):
			if explicit:
				frappe.throw(_("Enter a valid email address."))
			continue
		addresses.setdefault(email.casefold(), email)
	return list(addresses.values())


def _charged_company(doc):
	accounts = {}
	for row in doc.payments:
		prefix, _, account = (row.reference or "").partition(":")
		if row.mode == "Company Credit" and prefix in ("city-ledger", "city-ledger-back"):
			accounts[account] = accounts.get(account, 0) + _money(row.amount)
	for account, balance in accounts.items():
		if balance > 0:
			return frappe.db.get_value("City Ledger Account", {"name": account, "property": doc.property}, "company")
	return doc.payee_company if doc.payee_type == "Company" else None


def _contact_linked_to(contact, doctype, name):
	return contact and frappe.db.exists("Dynamic Link", {"parenttype": "Contact", "parent": contact,
		"link_doctype": doctype, "link_name": name})


def _dedicated_customer(customer, doctype, name):
	"""Require a direct link from this payer and no competing payer profile."""
	if not frappe.get_meta(doctype).has_field("customer") or frappe.db.get_value(doctype, name, "customer") != customer:
		return False
	for profile_type in ("Guest", "Corporate Account", "Travel Agent"):
		if frappe.get_meta(profile_type).has_field("customer"):
			filters = {"customer": customer}
			if profile_type == doctype:
				filters["name"] = ("!=", name)
			if frappe.db.exists(profile_type, filters):
				return False
	return True


def _customer_recipients(voucher, window, customer):
	"""The property's current walk-in mapping says nothing about an issued voucher."""
	bill_to = (window.bill_to_name or "").strip().casefold()
	issued_guest = voucher.get("kamra_guest")
	if window.payee_type == "Travel Agent":
		doctype, name, label, email = "Travel Agent", window.payee_agent, "agent_name", "contact_email"
	elif window.payee_type == "Company":
		doctype, name, label, email = "Corporate Account", window.payee_company, "company_name", "contact_email"
	elif window.payee_type == "Guest" or (not window.payee_type and window.folio_type == "Guest"):
		# Named occupant windows can inherit the lead guest's profile. A name
		# alone cannot identify another Guest, even if a directory entry matches.
		if not bill_to and issued_guest and issued_guest != window.guest:
			return []
		doctype, name, label, email = "Guest", issued_guest or window.guest, "full_name", "email"
	else:
		return []
	if not name:
		return []
	profile = frappe.db.get_value(doctype, name, [label, email], as_dict=True)
	if not profile or (bill_to and bill_to != (profile.get(label) or "").strip().casefold()):
		return []
	addresses = _recipient_list([profile.get(email)])
	if doctype == "Guest" and issued_guest:
		return addresses
	contact = voucher.get("contact_person")
	if _dedicated_customer(customer, doctype, name):
		if addresses or (doctype == "Guest" and bill_to):
			return addresses
		if doctype == "Corporate Account" and _contact_linked_to(contact, doctype, name):
			return _recipient_list([frappe.db.get_value("Contact", contact, "email_id")])
	elif doctype == "Guest" and bill_to:
		return []
	if _contact_linked_to(contact, doctype, name):
		addresses = _recipient_list([frappe.db.get_value("Contact", contact, "email_id")])
	else:
		# A mutable payee or booking reassignment cannot redirect an older
		# voucher. Its recorded address must agree with the verified payee.
		captured = {a.casefold() for a in _recipient_list([voucher.get("contact_email")])}
		addresses = [a for a in addresses if a.casefold() in captured]
	if not addresses:
		return []
	shared = frappe.db.get_value("Customer", customer, ["email_id", "customer_primary_contact"], as_dict=True)
	if not shared:
		return []
	# A matching address still proves nothing if ERPNext could have copied
	# it from the shared Customer rather than from the original payer.
	contacts = {shared.customer_primary_contact} if shared.customer_primary_contact else set()
	if _contact_linked_to(contact, "Customer", customer):
		contacts.add(contact)
	defaults = [shared.email_id, *(frappe.db.get_value("Contact", c, "email_id") for c in contacts)]
	inherited = {a.casefold() for a in _recipient_list(defaults)}
	return [a for a in addresses if a.casefold() not in inherited]


def _voucher_recipients(doctype, name, window):
	voucher = frappe.get_doc(doctype, name)
	customer = voucher.get("customer") if doctype == "Sales Invoice" else (
		voucher.get("party") if voucher.get("party_type") == "Customer" else None)
	if customer:
		return _customer_recipients(voucher, window, customer)
	addresses = _recipient_list([voucher.get("contact_email")])
	if addresses:
		return addresses
	guest = voucher.get("party") if voucher.get("party_type") == "Guest" else voucher.get("kamra_guest")
	if guest:
		return _recipient_list([frappe.db.get_value("Guest", guest, "email")])
	return []


@frappe.whitelist()
@require_roles(*_OUTPUT_ROLES)
def billing_documents(folio: str):
	from frappe.utils.safe_exec import is_safe_exec_enabled
	from kamra import erp_bridge
	from kamra.crs import assert_property_access

	doc = _read_folio(folio)
	assert_property_access(doc.property)
	result = erp_bridge.bridge_call("hospitality_kamra.billing_documents", folio=folio) if is_safe_exec_enabled() else None
	if not result or result.get("available") is False:
		return dict(available=False, invoice=None, receipts=[], credit_notes=[])
	invoice = result.get("invoice")
	notes = [dict(note, doctype="Sales Invoice") for note in result.get("credit_notes") or []]
	rows = {(r.idx, r.get("payment_entry")): r.name for r in doc.payments if r.mode != "Company Credit"}
	receipts = []
	for receipt in result.get("receipts") or []:
		name = receipt.get("payment_entry")
		payment = rows.get((receipt.get("row"), name))
		if name and payment:
			receipts.append(dict(receipt, doctype="Payment Entry", name=name, payment=payment))
	if invoice:
		invoice = dict(invoice, doctype="Sales Invoice")
	reason_policy = cint(get_setting(doc.property, "receipt_reprint_reason_required"))
	for item in receipts:
		item["reprint_reason_required"] = reason_policy
	for item in [*receipts, *notes, *([invoice] if invoice else [])]:
		item["recipients"] = _voucher_recipients(item["doctype"], item["name"], doc)
	return dict(available=True, charged_company=_charged_company(doc), invoice=invoice, credit_notes=notes, receipts=receipts)


def _selected_documents(doc, requested):
	from kamra.fiscal import assert_reprintable, fiscal_status

	catalog = billing_documents(doc.name)
	invoice = catalog.get("invoice")
	choices = [invoice, *(catalog.get("receipts") or []), *(catalog.get("credit_notes") or [])]
	owned = {(d["doctype"], d["name"]): d for d in choices if d and d.get("doctype") in _OUTPUT_FORMATS
		and d.get("name") and d.get("print_format") == _OUTPUT_FORMATS[d["doctype"]]}
	if not isinstance(requested, list) or not requested:
		frappe.throw(_("Select a billing document."))
	selected = {}
	for item in requested:
		key = (item.get("doctype"), item.get("name")) if isinstance(item, dict) else None
		if not key or not all(isinstance(s, str) for s in key) or key not in owned:
			frappe.throw(_("Document does not belong to this folio."), frappe.PermissionError)
		selected[key] = owned[key]
	# Preflight the entire bundle before issuing even its first receipt.
	if any(doctype == "Sales Invoice" for doctype, _name in selected):
		assert_reprintable(fiscal_status(doc))
	return catalog, list(selected.values())


def _issue_pdf(doc, item, invoice, reason):
	from kamra.ledger import _insert_folio_reprint

	dt, name = item["doctype"], item["name"]
	if dt == "Payment Entry":
		payment = item["payment"]
		issue = record_receipt_print(doc.name, payment, reason=reason)
	else:
		internal = doc.invoice_number if invoice and name == invoice["name"] else name
		issue = _insert_folio_reprint(doc.name, doc.property, internal, name, "Guest Folio", reason)
	# SiteOps Before Print computes its preview legend from the history count.
	# This issue has already been inserted. Apply its locked revision after
	# the native hook populates the rest of the print context.
	voucher = frappe.get_doc(dt, name)
	run_method = voucher.run_method

	def run_print_event(method, *args, **kwargs):
		result = run_method(method, *args, **kwargs)
		if method == "before_print":
			if dt == "Sales Invoice":
				voucher.flags.hotel_invoice_legend = issue["legend"]
			else:
				context = voucher.flags.customer_receipt or {}
				context["legend"] = issue["legend"]
				voucher.flags.customer_receipt = context
		return result

	voucher.run_method = run_print_event
	try:
		pdf = frappe.get_print(dt, name, item["print_format"], as_pdf=True, doc=voucher)
	finally:
		voucher.run_method = run_method
	filename = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip(".-") or "document"
	return {"fname": filename + ".pdf", "fcontent": pdf}


@frappe.whitelist(methods=["POST"])
@require_roles(*_OUTPUT_ROLES)
def document_pdf(folio: str, doctype: str, name: str, reason: str | None = None):
	doc = _read_folio(folio, lock=True)
	catalog, selected = _selected_documents(doc, [dict(doctype=doctype, name=name)])
	file = _issue_pdf(doc, selected[0], catalog.get("invoice"), reason)
	frappe.local.response.update(type="download", filename=file["fname"], filecontent=file["fcontent"],
		content_type="application/pdf")


_RECIPIENTS_OMITTED = object()


@frappe.whitelist(methods=["POST"])
@require_roles(*_OUTPUT_ROLES)
def email_billing_documents(folio: str, documents, recipients=_RECIPIENTS_OMITTED, reason: str | None = None):
	import hashlib
	import json

	from frappe.core.doctype.communication.email import make
	from frappe.utils import add_to_date
	from kamra.savings import log_action

	doc = _read_folio(folio, lock=True)
	catalog, selected = _selected_documents(doc, frappe.parse_json(documents))
	for item in selected:
		frappe.has_permission(item["doctype"], ptype="email", doc=item["name"], throw=True)
	allowed = set.intersection(*[{a.casefold() for a in item["recipients"]} for item in selected])
	if recipients is _RECIPIENTS_OMITTED:
		addresses = [a for a in selected[0]["recipients"] if a.casefold() in allowed]
		if not addresses:
			frappe.throw(_("These billing documents have no permitted recipient in common."))
	else:
		addresses = [] if recipients is None else _recipient_list(recipients, explicit=True)
		if not addresses:
			frappe.throw(_("Enter a recipient email address."))
		if any(a.casefold() not in allowed for a in addresses):
			frappe.throw(_("Choose only recipients linked to every selected document."), frappe.PermissionError)
	document_set = sorted((d["doctype"], d["name"]) for d in selected)
	key = hashlib.sha256(json.dumps(document_set).encode()).hexdigest()
	recent = {"reference_doctype": "Folio", "reference_name": folio, "action_type": "billing_documents_emailed",
		"executed_at": (">", add_to_date(now_datetime(), seconds=-60))}
	# Keep delivery addresses on the Communication. The audit log only needs
	# fingerprints of recipients actually queued for this document set.
	fingerprints = {a: hashlib.sha256((key + a.casefold()).encode()).hexdigest() for a in addresses}
	requested = set(fingerprints.values())
	# A locking read under the folio lock also sees the previous sender's commit.
	for snapshot in frappe.db.get_values("Agent Action Log", {**recent, "rationale": key},
			"after_snapshot", pluck=True, for_update=True):
		if requested.intersection(json.loads(snapshot)["queued_recipients"]):
			frappe.throw(_("These documents were emailed within the last 60 seconds."))
	invoice = catalog.get("invoice")
	attachments = [_issue_pdf(doc, item, invoice, reason) for item in selected]
	primary = invoice if invoice in selected else next((d for d in selected if d["doctype"] == "Sales Invoice"), selected[0])
	subject = _("Billing documents for {0}").format(folio)
	comm = make(doctype=primary["doctype"], name=primary["name"], subject=subject, content=frappe.utils.escape_html(subject),
		recipients=addresses, attachments=attachments, send_email=1)
	excluded = {a.casefold() for a in _recipient_list(comm.get("emails_not_sent_to") or [])}
	sent = [a for a in addresses if a.casefold() not in excluded]
	not_sent = [a for a in addresses if a.casefold() in excluded]
	result = {"communication": comm["name"], "sent_to": sent, "not_sent_to": not_sent}
	log_action("billing_documents_emailed", "Folio", folio, doc.property, rationale=key,
		after_snapshot={"communication": comm["name"], "queued_recipients": [fingerprints[a] for a in sent]}, strict=True)
	return result
