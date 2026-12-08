"""Preserve surviving pre-upgrade batch retry keys before the next window move."""

from collections import defaultdict

import frappe


def execute():
	# A transfer writes source reversals, saves the receiving children, posts
	# them to the destination ledger, then records one audit event for the batch.
	rows = frappe.db.sql("""
		SELECT DISTINCT receipt.name AS receipt, receipt.rationale, rev.folio AS src,
		       c.parent AS dst, c.name AS charge, COALESCE(NULLIF(c.transfer_group_key,''),c.idempotency_key) AS retry_key
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio` target ON target.name=SUBSTRING(rev.description,CHAR_LENGTH('TRANSFER: to ')+1)
		  AND target.property=rev.property
		JOIN `tabAgent Action Log` receipt ON receipt.name=(
		    SELECT action.name FROM `tabAgent Action Log` action
		    WHERE action.property=rev.property AND action.actor=rev.owner AND action.reference_doctype='Folio'
		      AND action.reference_name=target.name AND action.action_type IN ('transfer_charges','transfer_charge')
		      AND action.creation>=rev.creation ORDER BY action.creation,action.name LIMIT 1)
		JOIN `tabFolio Charge` c ON c.parent=target.name AND c.parenttype='Folio'
		WHERE rev.source_doctype='Folio Charge' AND rev.description LIKE 'TRANSFER: to %'
		  AND IFNULL(rev.reversal_of,'')!='' AND receipt.action_type='transfer_charges'
		  AND IFNULL(receipt.transfer_group_key,'')='' AND IFNULL(receipt.after_snapshot,'')=''
		  AND (IFNULL(c.transfer_group_key,'')!='' OR
		       (IFNULL(c.idempotency_key,'')!='' AND c.idempotency_key NOT LIKE 'pkg:%'))
		  AND (rev.transfer_target_charge=c.name OR (IFNULL(rev.transfer_target_charge,'')='' AND (
		      EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` posted
		          WHERE posted.source_doctype='Folio Charge' AND posted.source_name=c.name
		            AND posted.property=rev.property AND posted.folio=target.name AND posted.owner=rev.owner
		            AND posted.ledger=rev.ledger AND IFNULL(posted.reversal_of,'')=''
		            AND posted.creation BETWEEN rev.creation AND receipt.creation)
		      OR EXISTS (SELECT 1 FROM `tabVersion` saved
		          WHERE saved.ref_doctype='Folio' AND saved.docname=target.name AND saved.owner=rev.owner
		            AND saved.creation BETWEEN rev.creation AND receipt.creation
		            AND JSON_CONTAINS(JSON_EXTRACT(saved.data,'$.added[*][1].name'),JSON_QUOTE(c.name))))))
		""", as_dict=True)

	# Membership of the whole batch is enough. Two equal-valued rows need
	# no guessed one-to-one pairing with the individual reversals.
	batches = defaultdict(list)
	for row in rows:
		batches[(row.receipt, row.src, row.dst)].append(row)
	for (receipt, source, target), parts in batches.items():
		keys = {p.retry_key for p in parts}
		moved = len(parts)
		summary = (parts[0].rationale or "").partition(": ")[0]
		if len(keys) == 1 and summary == f"Moved {moved} charges {source} → {target}":
			frappe.db.set_value("Agent Action Log", receipt, {
				"transfer_group_key": keys.pop(),
				"after_snapshot": frappe.as_json({"from_folio": source, "moved": moved}),
			}, update_modified=False)
