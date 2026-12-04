"""Front-desk receipts and their per-document print history."""

from typing import NamedTuple

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_fullname, now_datetime

from kamra import localization
from kamra.api import _stay_balances
from kamra.authz import require_roles
from kamra.ledger import _money
from kamra.settings import get_setting


class ReceiptSource(NamedTuple):
	row: Document
	entry: Document | None
	number: str
	history_key: str
	void: bool
	reversal: Document | None
	native_key: str | None


def _read_folio(name, lock=False):
	doc = frappe.get_doc("Folio", name, for_update=lock)
	doc.check_permission("read")
	return doc


def _source(doc, payment):
	row = next((r for r in doc.payments if r.name == payment and r.parent == doc.name), None)
	if not row:
		frappe.throw(_("KMR-RCPT-001: Payment row not found on this folio."))
	key = row.get("payment_entry") or row.get("reversal_of") or row.reference
	pe = None
	exists = key and frappe.db.exists("DocType", "Payment Entry") and frappe.db.exists("Payment Entry", key)
	if exists and frappe.has_permission("Payment Entry", "read", key):
		candidate = frappe.get_doc("Payment Entry", key)
		if candidate.get("kamra_ref") == doc.name:
			pe = candidate
	originals = {row.name}
	if row.get("payment_entry"):
		originals.add(row.payment_entry)
	if pe:
		originals.add(pe.name)
	reversal = next((r for r in doc.payments if r.get("reversal_of") in originals or r.get("refund_of") in originals), None)
	void = bool((pe and pe.docstatus == 2) or reversal or row.get("transferred_to") or row.get("reversal_of"))
	fallback = f"{doc.name}/{row.idx}"
	return ReceiptSource(row, pe, pe.name if pe else fallback, row.get("payment_entry") or fallback,
		void, reversal, key if exists else None)


def _history_numbers(doc, source):
	"""Include the display numbers used by older printers; new writes use only history_key."""
	row = source.row
	numbers = {source.history_key, f"{doc.name}/{row.idx}"}
	# A legacy plain reference could be the only link. Match the old number
	# only when it belongs to this folio and uniquely identifies this row.
	if (not row.get("payment_entry") and source.native_key and row.reference == source.native_key
			and not any(r.name != row.name and source.native_key in (r.get("payment_entry"), r.reference)
				for r in doc.payments)
			and frappe.get_meta("Payment Entry").has_field("kamra_ref")
			and frappe.db.exists("Payment Entry", {"name": source.native_key, "kamra_ref": doc.name})):
		numbers.add(source.native_key)
	return sorted(numbers)


def _history(folio, number):
	return {"folio": folio, "reprint_of": "Payment Receipt", "internal_number": number}


def _payment(row, pe, native_key, home):
	internal_refs = {native_key, row.name, row.parent, row.get("payment_entry"), row.get("reversal_of"),
		row.get("idempotency_key"), pe and pe.get("reference_no")}
	ref = row.reference
	if not ref or ref in internal_refs or ref.startswith("deposit:"):
		ref = None
	elif not pe and native_key and frappe.get_meta("Payment Entry").has_field("kamra_ref") and frappe.db.exists(
		"Payment Entry", {"name": native_key, "kamra_ref": row.parent, "reference_no": ref}
	):
		ref = None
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
		result.update(mode=pe.mode_of_payment, amount=value, currency=currency,
			fx_amount=None, fx_currency=None, exchange_rate=None, exchange_rate_date=None)
		if currency != home:
			result.update(amount=pe.get("base_" + side + "_amount"), currency=home, fx_amount=value,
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


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def payment_receipt(folio: str, payment: str) -> dict:
	doc = _read_folio(folio)
	source = _source(doc, payment)
	row, pe, number, _canonical, void, reversal, native_key = source
	prior_prints = frappe.db.count("Folio Reprint", _history(folio, ("in", _history_numbers(doc, source))))
	prop = frappe.get_cached_doc("Property", doc.property)
	pack = localization.pack_for(doc.property)
	loc = pack.locale(prop)
	home = loc.get("currency") or prop.currency
	tender = _payment(row, pe, native_key, home)
	if row.payment_kind == "Refund" or row.amount < 0:
		tender["amount"] = abs(tender["amount"])
		if tender["fx_amount"] is not None:
			tender["fx_amount"] = abs(tender["fx_amount"])
		kind, title, note = "refund", _("Refund Voucher"), _("Refund paid by {mode}.").format(mode=tender["mode"])
	elif row.payment_kind == "Advance":
		kind, title = "advance_deposit", _("Advance Deposit Receipt")
		note = _("Advance received against your stay. Not a tax invoice; the tax invoice is issued at check-out.")
	else:
		kind, title = ("security_deposit", _("Security Deposit Receipt")) if row.payment_kind == "Security Deposit" else ("payment", _("Payment Receipt"))
		note = _("Payment received against guest folio.")
	res = frappe.get_doc("Reservation", doc.reservation) if doc.reservation else frappe._dict()
	balance = _stay_balances([doc.reservation]).get(doc.reservation, {})
	total = balance.get("total", doc.grand_total)
	paid = balance.get("paid", doc.payments_total)
	return {
		"header": dict(kind=kind, title=title, receipt_no=number, revision=prior_prints + 1 if prior_prints else 0,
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
		"party": dict(guest_name=doc.guest_name or res.guest_name, bill_to=doc.get("bill_to_name") or res.get("company") or doc.guest_name),
		"stay": dict(reservation=doc.reservation, room_label=frappe.db.get_value("Room", res.room, "room_number") if res.room else None,
			room_type=res.room_type, check_in=res.check_in_date, check_out=res.check_out_date, nights=res.nights,
			pax=cint(res.adults) + cint(res.children), meal_plan=res.meal_plan, group_booking=res.group_booking),
		"payment": tender, "running": dict(stay_total=total, paid_to_date=paid, balance_due=_money(total) - _money(paid)),
		"legal_note": note,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def record_receipt_print(folio: str, payment: str, reason: str | None = None) -> dict:
	doc = _read_folio(folio, lock=True)
	source = _source(doc, payment)
	history = _history(folio, source.history_key)
	# Locking read sees the previous printer's commit even under repeatable read.
	rows = frappe.qb.DocType("Folio Reprint")
	existing = (frappe.qb.from_(rows).select(rows.name).where((rows.folio == folio)
		& (rows.reprint_of == history["reprint_of"]) & rows.internal_number.isin(_history_numbers(doc, source))).for_update().run())
	revision = len(existing) + 1
	reason = (reason or "").strip()
	if revision > 1 and cint(get_setting(doc.property, "receipt_reprint_reason_required")) and not reason:
		frappe.throw(_("Enter a reason to reprint this receipt."))
	frappe.get_doc(dict(doctype="Folio Reprint", **history, property=doc.property, invoice_number=source.number,
		printed_by=frappe.session.user, printed_on=now_datetime(), reason=reason, revision=revision)).insert(ignore_permissions=True)
	return dict(receipt_no=source.number, revision=revision, status="void" if source.void else "original" if revision == 1 else "copy")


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
	return dict(payment=row.name if row else None, preference=get_setting(doc.property, "print_receipt_after_payment"))


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def receipt_print_preference(property: str) -> str:
	"""The desk needs this before the click to open a browser print tab."""
	return get_setting(property, "print_receipt_after_payment")
