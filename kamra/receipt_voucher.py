"""Verify native Payment Entry links for folio receipts and deposit history."""


def receipt_voucher(folio, row, *, for_history=False):
	"""Read only the voucher identity and lifecycle until PE read access is established."""
	import frappe

	key = row.get("payment_entry") or row.get("reversal_of") or row.reference
	if not key or not frappe.db.exists("DocType", "Payment Entry"):
		return None, False, False, None
	if not frappe.get_meta("Payment Entry").has_field("kamra_ref"):
		return (key if frappe.db.exists("Payment Entry", key) else None), False, False, None
	voucher = frappe.db.get_value("Payment Entry", key, ["name", "kamra_ref", "docstatus"], as_dict=True)
	if not voucher:
		return None, False, False, None
	owned = voucher.kamra_ref == folio
	transfer_source = None
	if not owned and row.get("payment_entry") == voucher.name and voucher.kamra_ref and (
		row.get("transferred_from") == voucher.kamra_ref and row.get("transfer_group_key")
		and row.parent == folio and row.amount > 0 and frappe.db.has_column("Folio Payment", "payment_entry")
	):
		owned = bool(frappe.db.exists("Folio Payment", {
			"parenttype": "Folio", "parentfield": "payments", "parent": voucher.kamra_ref,
			"transferred_to": folio, "transfer_group_key": row.transfer_group_key,
			"payment_entry": voucher.name, "amount": -row.amount,
		}))
		if owned:
			transfer_source = voucher.kamra_ref
	cancelled = owned and voucher.docstatus == 2
	if transfer_source and not for_history and not frappe.has_permission("Folio", "read", transfer_source):
		# Suppress source identifiers while preserving the verified lifecycle.
		return voucher.name, False, cancelled, None
	return voucher.name, owned, cancelled, transfer_source
