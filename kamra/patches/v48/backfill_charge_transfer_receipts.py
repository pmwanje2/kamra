"""Preserve surviving pre-upgrade batch retry keys before the next window move."""

import frappe

from kamra.charge_transfer_receipts import legacy_batches


def execute():
	for receipt, source, target, key, moved in legacy_batches():
		frappe.db.set_value("Agent Action Log", receipt, {
			"transfer_group_key": key,
			"after_snapshot": frappe.as_json({"from_folio": source, "moved": moved}),
		}, update_modified=False)
