"""Read-only customer-facing labels for folio payments."""

import re

import frappe
from frappe.utils import get_datetime, getdate

from kamra.authz import require_roles
from kamra.masters import effective_payment_methods
from kamra.receipts import _native_link


def _entry(folio, row):
	link = row.get("payment_entry") or row.get("reversal_of")
	key = link
	messages = frappe.local.message_log
	saved = list(messages)
	try:
		key, belongs = _native_link(folio, link, row.reference)
		if belongs and frappe.has_permission("Payment Entry", "read", key):
			return key, frappe.get_doc("Payment Entry", key)
	except (frappe.DoesNotExistError, frappe.PermissionError):
		pass
	finally:
		messages[:] = saved
		frappe.local.message_log = messages
	return key or link, None


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_FRAPPE_HASH = re.compile(r"[0-9a-fA-F]{10,}")


def _reference(row, pe, key):
	internal = {key, row.get("idempotency_key"), pe and pe.get("kamra_idempotency_key")}
	for value in (row.reference, pe and pe.get("reference_no")):
		value = (value or "").strip()
		# Numeric bank reference numbers can be as long as a document hash.
		if pe is None and (_UUID.fullmatch(value) or (_FRAPPE_HASH.fullmatch(value) and not value.isdigit())):
			continue
		if value and value not in internal and not value.startswith(("deposit:", "folio:")):
			return value
	return None


def _in_house_payment(stay, row, pe):
	if not pe or (pe.get("kamra_payment_kind") or "").strip() or not stay or not row.posting_date:
		return False
	if stay.status in ("Pending", "Confirmed", "Late Arrival", "Cancelled", "No Show"):
		return False
	checked_in = stay.actual_check_in or stay.checked_in_at
	if not checked_in and stay.status not in ("Checked In", "Checked Out"):
		return False
	arrival = checked_in or stay.check_in_date
	if not arrival:
		return False
	posted, arrived = getdate(row.posting_date), getdate(arrival)
	if posted != arrived:
		return posted > arrived
	# A business date alone cannot order two events on arrival day.
	created = pe.get("creation") or row.get("creation")
	return not checked_in or bool(created and get_datetime(created) >= get_datetime(checked_in))


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def payment_display(folio: str) -> dict:
	doc = frappe.get_doc("Folio", folio)
	doc.check_permission("read")
	labels = {}
	tender_modes = {}
	for method in effective_payment_methods(doc.property, enabled_only=True):
		mode = method.get("mode_of_payment")
		if mode:
			tender_modes[method.get("code")] = mode
			labels[mode] = None if mode in labels else method.get("description") or method.get("code")
	stay = frappe.db.get_value("Reservation", doc.reservation,
		["status", "actual_check_in", "checked_in_at", "check_in_date"], as_dict=True) if doc.reservation else None
	result = {}
	for row in doc.payments:
		key, pe = _entry(doc.name, row)
		mode = pe and pe.get("mode_of_payment")
		tender = ((pe and pe.get("kamra_tender")) or "").strip()
		if not mode or tender_modes.get(tender) != mode:
			tender = None
		kind = row.payment_kind
		if kind == "Advance":
			kind = "Payment" if _in_house_payment(stay, row, pe) else "Deposit"
		result[row.name] = {"mode_label": tender or labels.get(mode) or mode or row.mode or "",
			"display_kind": kind or "Payment", "reference": _reference(row, pe, key)}
	return result
