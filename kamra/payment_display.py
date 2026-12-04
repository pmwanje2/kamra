"""Read-only customer-facing labels for folio payments."""

import frappe
from frappe.utils import getdate

from kamra.authz import require_roles
from kamra.masters import effective_payment_methods
from kamra.receipts import _native_link


def _entry(folio, row):
	link = row.get("payment_entry") or row.get("reversal_of")
	key = link
	messages = frappe.local.message_log
	start = len(messages)
	try:
		key, belongs = _native_link(folio, link, row.reference)
		if belongs and frappe.has_permission("Payment Entry", "read", key):
			return key, frappe.get_doc("Payment Entry", key)
	except (frappe.DoesNotExistError, frappe.PermissionError):
		pass
	finally:
		del messages[start:]
	return key or link, None


def _reference(row, pe, key):
	internal = {key, row.get("idempotency_key"), pe and pe.get("kamra_idempotency_key")}
	for value in (row.reference, pe and pe.get("reference_no")):
		value = (value or "").strip()
		if value and value not in internal and not value.startswith(("deposit:", "folio:")):
			return value
	return None


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def payment_display(folio: str) -> dict:
	doc = frappe.get_doc("Folio", folio)
	doc.check_permission("read")
	labels = {}
	for method in effective_payment_methods(doc.property, enabled_only=False):
		mode = method.get("mode_of_payment")
		if mode:
			labels[mode] = None if mode in labels else method.get("description") or method.get("code")
	arrival = frappe.db.get_value("Reservation", doc.reservation, "check_in_date") if doc.reservation else None
	result = {}
	for row in doc.payments:
		key, pe = _entry(doc.name, row)
		mode = pe and pe.get("mode_of_payment")
		tender = ((pe and pe.get("kamra_tender")) or "").strip()
		kind = row.payment_kind
		if kind == "Advance":
			in_house = (pe and not (pe.get("kamra_payment_kind") or "").strip()
				and arrival and row.posting_date and getdate(row.posting_date) >= getdate(arrival))
			kind = "Payment" if in_house else "Deposit"
		result[row.name] = {"mode_label": tender or labels.get(mode) or mode or row.mode or "",
			"display_kind": kind or "Payment", "reference": _reference(row, pe, key)}
	return result
