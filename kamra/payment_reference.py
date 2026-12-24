# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""One charge is recorded once.

The reference on a card slip or a transfer tells the desk which money it is. A second
payment with the same method and reference is the same money typed twice, unless the
cashier says that one charge was split over several bills.

Every payment ends in a Folio save, so `guard_references` runs there and covers each
screen, the tools and the copy of an ERP payment. `normalise_reference` and `compare`
are the whole rule; the ERP applies the same one to its own payment entries.
"""

import hashlib
from collections import namedtuple
from contextlib import contextmanager
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import add_months, cint, escape_html, flt, format_datetime, nowdate
from frappe.utils.html_utils import sanitize_html

NO_REFERENCE = ("to-confirm", "no-ref")
# Written by Kamra itself when the desk typed none.
SYSTEM_REFERENCES = ("deposit:", "security-deposit:", "opening-deposit:", "trip:", "city-ledger:", "city-ledger-back:",
                     "pre-authorization captured")
# Cash has no slip, a payment link is settled once by its own id, and company credit is not money.
UNCHECKED_TENDERS = ("Cash", "Foreign Cash", "Payment Link", "Company Credit")
MONTHS = 12
LOCK_SECONDS = 10

Receipt = namedtuple("Receipt", "folio mode reference currency amount")


def normalise_reference(value, idempotency_key=None) -> str:
	"""The reference as it is compared: trimmed, single spaces, no case. Empty when there is none."""
	def plain(text):
		# as Frappe saves it, which cleans anything that looks like an HTML tag
		return " ".join(sanitize_html(str(text or "")).split()).casefold()

	text = plain(value)
	if text in NO_REFERENCE or text.startswith(SYSTEM_REFERENCES) or text == plain(idempotency_key):
		return ""
	return text[:140]


def compare(new: Receipt, old: Receipt) -> str | None:
	"""Whether two active receipts at one property are the same money.

	"duplicate": the same method, reference, currency and amount on one folio. Always refused.
	"shared": the same method and reference on another folio, or for another amount. Allowed only as
	one charge split over several bills, with the cashier's reason.
	None: unrelated."""
	reference = normalise_reference(new.reference)
	if not reference or new.mode != old.mode or reference != normalise_reference(old.reference):
		return None
	same_money = new.currency == old.currency and flt(new.amount, 9) == flt(old.amount, 9)
	return "duplicate" if new.folio == old.folio and same_money else "shared"


@contextmanager
def one_charge(pieces):
	"""Record the pieces of one charge in one request. `pieces` are (bill, reference) pairs.

	A reference on more than one bill is split by the request itself, so its pieces need no reason
	from the cashier. A payment recorded before the request still does."""
	bills = {}
	for bill, reference in pieces:
		bills.setdefault(normalise_reference(reference), set()).add(bill)
	outer = frappe.flags.kamra_one_charge
	frappe.flags.kamra_one_charge = frappe._dict(
		split={key for key, on in bills.items() if key and len(on) > 1}, rows=set())
	try:
		yield
	finally:
		frappe.flags.kamra_one_charge = outer


@frappe.whitelist()
def split_reason(folio: str, reference: str) -> str:
	"""Why this reference pays more than one bill, or "" when nobody confirmed a split.

	The ERP asks this while it posts the payment, before the folio row is saved. A saved reason belongs to
	the payment it was given for: it says nothing about a later payment with the same reference."""
	key = normalise_reference(reference)
	if not key:
		return ""
	if reason := (frappe.flags.kamra_split_reasons or {}).get((folio, key)) or _confirmed(_requested_reason(key)):
		return reason
	saved = frappe.get_all("Folio Payment", filters={
		"parenttype": "Folio", "parent": folio, "reference_key": key, "shared_reference_reason": ("is", "set"),
	}, pluck="shared_reference_reason", order_by="creation desc", limit=1)
	return saved[0] if saved and frappe.has_permission("Folio", "read", folio) else ""


def guard_references(doc) -> None:
	"""Refuse money that is already recorded, before anything of this save is posted."""
	before = doc.get_doc_before_save()
	saved = {row.name: row for row in before.payments} if before else {}
	changed = []
	for row in doc.payments or ():
		old = saved.get(row.name)
		if old and (old.reference or "", old.mode) == (row.reference or "", row.mode):
			# Only this module writes them. A direct save cannot.
			row.update({field: old.get(field) for field in ("reference_key", "shared_reference_reason")})
			continue
		moved = bool(_origin(row)) and _left_its_receipt(doc, row)
		row.reference_key = reference_key(row, doc.property, doc.payments, moved)
		if old and old.reference_key != row.reference_key and old.shared_reference_reason == row.shared_reference_reason:
			row.shared_reference_reason = None  # it was given for the earlier reference
		if row.reference_key and not moved:
			changed.append(row)
	for i, row in enumerate(changed):
		waiting = {id(later) for later in changed[i:]}
		_check(doc, row, [other for other in doc.payments if id(other) not in waiting])


def reference_key(row, property, siblings=(), moved=True) -> str:
	"""The reference this row's money came in with. It stays with the money when a receipt is moved to
	another bill or its method is corrected. Money going out has none.

	`moved` is False when the row only claims to carry on another receipt's money."""
	from kamra.masters import payment_tender_type

	if flt(row.amount) <= 0 or row.get("reversal_of") or payment_tender_type(row.mode, property) in UNCHECKED_TENDERS:
		return ""
	if moved and (name := _origin(row)):
		source = next((other for other in siblings if other.name == name), None) or frappe.db.get_value(
			"Folio Payment", name, ["reference", "reference_key", "idempotency_key"], as_dict=True)
		return source.reference_key or normalise_reference(source.reference, source.idempotency_key) if source else ""
	return normalise_reference(row.reference, row.idempotency_key)


def _origin(row):
	"""The receipt whose money this row carries on, after a transfer or a correction."""
	group = row.get("transfer_group_key") or ""
	if row.get("transferred_from") and group.startswith("PT:"):
		return group.split(":")[1]
	return row.get("repost_of")


def _left_its_receipt(doc, row) -> bool:
	"""Whether a line really took this row's money off the receipt it names."""
	if row.get("transferred_from"):
		taken = frappe.get_all("Folio Payment", filters={
			"parent": row.transferred_from, "transferred_to": doc.name, "transfer_group_key": row.transfer_group_key,
		}, pluck="amount")
	else:
		taken = [back.amount for back in doc.payments if back.get("refund_of") == row.repost_of]
	return any(abs(flt(amount) + flt(row.amount)) < 1 for amount in taken)


def _check(doc, row, siblings) -> None:
	from kamra.ledger import home_currency

	home = home_currency(doc.property)
	new = _receipt(row, doc.name, home)
	_lock(doc.property, row.mode, row.reference_key)
	recorded = [(old, _receipt(old, doc.name, home)) for old in _active(siblings, doc.property)]
	recorded += [(old, _receipt(old, old.parent, home)) for old in _on_other_bills(doc, row)]
	matches = [(compare(new, receipt), old, receipt) for old, receipt in recorded]
	if match := next((m for m in matches if m[0] == "duplicate"), None):
		frappe.throw(_("KMR-PAY-003: {0} is already recorded: {1} by {2} on {3}, {4}. Nothing was recorded. "
		               "A new charge has its own reference.").format(*_describe(doc, row, *match[1:])))
	charge = frappe.flags.kamra_one_charge or frappe._dict(split=(), rows=())
	reason = _confirmed(row.get("shared_reference_reason") or _requested_reason(row.reference_key))
	shared = [m for m in matches if m[0] == "shared" and m[1].name not in charge.rows]
	# A payment made on the ERP's own screen cannot answer here. The ERP checks it.
	if shared and not reason and not (row.get("payment_entry") and not _request().startswith("kamra.")):
		frappe.throw(_("KMR-PAY-004: {0} is already used: {1} by {2} on {3}, {4}. Nothing was recorded. "
		               "If one charge pays several bills, confirm that and give the reason.").format(
			*_describe(doc, row, *shared[0][1:])))
	if row.reference_key in charge.split:
		charge.rows.add(row.name)
		reason = reason or _("One payment split over several bills")
	row.shared_reference_reason = reason
	if reason:
		reasons = frappe.flags.kamra_split_reasons = frappe.flags.kamra_split_reasons or {}
		reasons[doc.name, row.reference_key] = reason


def _receipt(row, folio, home) -> Receipt:
	"""The money as it was typed: the foreign amount of a foreign payment, else the hotel's own."""
	foreign = flt(row.fx_amount)
	return Receipt(folio, row.mode, row.reference_key, row.currency if foreign else home, foreign or flt(row.amount))


def _describe(doc, row, old, receipt):
	from kamra.localization import money_text

	# a message is HTML: an unescaped < would cut it off
	return (escape_html(row.reference), money_text(doc.property, receipt.amount, receipt.currency), _(old.mode),
	        receipt.folio, format_datetime(old.creation))


def _request() -> str:
	return str((frappe.local.form_dict or {}).get("cmd") or "")


def _requested_reason(key):
	"""The ERP answers some of Kamra's payment requests itself and saves the row without the reason."""
	request = frappe.local.form_dict or {}
	typed = request.get("reference") or request.get("payment_reference")
	if _request().startswith("kamra.") and normalise_reference(typed) == key:
		return request.get("shared_reference_reason")


def _confirmed(reason) -> str:
	"""The reason a person gave. An assistant cannot confirm a split."""
	from kamra.credit import _is_agent

	reason = " ".join(str(reason or "").split())[:140]
	return "" if reason and _is_agent() else reason


def _active(rows, property):
	"""The receipts on one folio that still hold money, each with its reference."""
	from kamra.folio import _security_deposit_row_ids
	from kamra.payment_transfers import _remaining_transferable

	restored = {row.get("reversal_of") for row in rows if flt(row.amount) > 0} - {None, ""}
	rows = [row for row in rows if not (flt(row.amount) > 0 and row.get("reversal_of"))
	        and not (flt(row.amount) < 0 and row.get("payment_entry") in restored)]
	folio = frappe._dict(name=rows[0].parent if rows else None, payments=rows)
	left = {row.name: _remaining_transferable(folio, row, 3) for row in rows if flt(row.amount) > 0}
	deposits = None
	for i, back in enumerate(rows):
		if flt(back.amount) >= 0 or back.get("refund_of") or back.get("reversal_of") or back.get("transferred_to"):
			continue
		# A refund that names no receipt returns the latest money of its method that was there. A security
		# deposit is given back on its own: it never returns a payment, and a payment's refund never returns it.
		deposits = _security_deposit_row_ids(folio) if deposits is None else deposits
		owed = -Decimal(str(back.amount))
		for j, row in reversed(list(enumerate(rows[:i]))):
			if row.mode == back.mode and (j in deposits) == (i in deposits) and left.get(row.name):
				taken = min(owed, left[row.name])
				left[row.name] -= taken
				owed -= taken
	active = [row for row in rows if left.get(row.name)]
	for row in active:
		row.reference_key = row.reference_key or reference_key(row, property, rows)
	return active


def _on_other_bills(doc, row):
	"""Active receipts of the property with this method and reference, taken in the last months.

	Rows another till has just committed are not in this transaction's view, so they are read on a
	second connection. The lock is held: nobody else can add one now."""
	from kamra.kamra.doctype.folio.folio import committed_reader

	since = add_months(row.posting_date or nowdate(), -MONTHS)
	found = _candidates(frappe.local.db, doc, row, since)
	if frappe.db.db_type == "mariadb":
		with committed_reader() as reader:
			found = _candidates(reader, doc, row, since) | found
	bills = {}
	for payment in sorted(found.values(), key=lambda p: p.idx):
		bills.setdefault(payment.parent, []).append(payment)
	return [payment for rows in bills.values() for payment in _active(rows, doc.property)
	        if payment.reference_key == row.reference_key and str(payment.posting_date) >= str(since)]


def _candidates(db, doc, row, since):
	return {payment.name: payment for payment in db.sql("""
		SELECT p.* FROM `tabFolio Payment` p
		WHERE p.parenttype = 'Folio' AND p.parent IN (
			SELECT hit.parent FROM `tabFolio Payment` hit JOIN `tabFolio` f ON f.name = hit.parent
			WHERE hit.reference_key = %s AND hit.mode = %s AND hit.parenttype = 'Folio' AND hit.amount > 0
			  AND hit.posting_date >= %s AND hit.parent != %s AND f.property = %s)
	""", (row.reference_key, row.mode, since, doc.name or "", doc.property), as_dict=True)}


def _lock(property, mode, key) -> None:
	"""One payment with this reference at a time, until this transaction ends."""
	db = frappe.local.db
	if db.db_type != "mariadb":
		return
	name = "kamra-ref-" + hashlib.sha256("|".join((db.cur_db_name, property, mode, key)).encode()).hexdigest()[:40]
	held = db.__dict__.setdefault("kamra_reference_locks", set())
	if name in held:
		return
	if not cint(db.sql("SELECT GET_LOCK(%s, %s)", (name, LOCK_SECONDS))[0][0]):
		frappe.throw(_("Another payment with this reference is being recorded. Try again."))
	if not held:
		def release():
			for lock in held:
				db.sql("DO RELEASE_LOCK(%s)", lock)
			held.clear()

		db.after_commit.add(release)
		db.after_rollback.add(release)
	held.add(name)
