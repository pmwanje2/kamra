"""Verify native Payment Entry links for folio receipts and deposit history."""


def paired_source_payment(folio, row, filters):
	"""Resolve the original payment only through a matching debit and credit."""
	import frappe

	origin = row.get("transferred_from")
	key = row.get("transfer_group_key") or ""
	payment, _, suffix = key.removeprefix("PT:").rpartition(":")
	if not (origin and origin != folio and row.parent == folio and row.amount > 0
			and key.startswith("PT:") and payment and suffix):
		return None
	source = {**filters, "parent": origin}
	if not frappe.db.exists("Folio Payment", {
		**source, "transferred_to": folio, "transfer_group_key": key, "amount": -row.amount,
	}):
		return None
	return frappe.db.get_value("Folio Payment", {**source, "name": payment},
		["name", "idx", "reference"], as_dict=True)


def receipt_voucher(folio, row, *, for_history=False):
	"""Read only the voucher identity and lifecycle until PE read access is established."""
	import frappe

	key = row.get("payment_entry") or row.get("reversal_of") or row.reference
	if not (key or row.get("transferred_from")) or not frappe.db.exists("DocType", "Payment Entry"):
		return None, False, False, None
	if not frappe.get_meta("Payment Entry").has_field("kamra_ref"):
		return (key if key and frappe.db.exists("Payment Entry", key) else None), False, False, None
	fields = ["name", "kamra_ref", "docstatus"]
	voucher = frappe.db.get_value("Payment Entry", key, fields, as_dict=True) if key else None
	transfer_source = None
	if not voucher and row.get("transferred_from") and not (row.get("payment_entry") or row.get("reversal_of")):
		source = paired_source_payment(folio, row, {"parenttype": "Folio", "parentfield": "payments"})
		if source and source.reference:
			voucher = frappe.db.get_value("Payment Entry", source.reference, fields, as_dict=True)
			if not voucher or voucher.kamra_ref != row.transferred_from:
				return None, False, False, None
			# The destination keeps its local receipt number and tender.
			# Only the issue counter needs the source voucher alias.
			return voucher.name, for_history, voucher.docstatus == 2, row.transferred_from if for_history else None
	if not voucher:
		return None, False, False, None
	owned = voucher.kamra_ref == folio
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
