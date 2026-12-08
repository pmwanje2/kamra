"""Preserve surviving pre-upgrade batch retry keys before the next window move."""

from collections import defaultdict

import frappe


def execute():
	# A transfer writes source reversals, saves the receiving children, posts
	# them to the destination ledger, then records one audit event for the batch.
	# A zero-price line has no reversal. Its arrival can still be dated by a
	# receiving Version or zero debit and corroborated at the source folio.
	rows = frappe.db.sql("""
		WITH candidates AS (
		    SELECT c.name,c.parent,f.property,c.amount,c.total,c.description,c.transaction_code,c.charge_type,
		           COALESCE(NULLIF(c.transfer_group_key,''),c.idempotency_key) AS retry_key
		    FROM `tabFolio Charge` c JOIN `tabFolio` f ON f.name=c.parent AND c.parenttype='Folio'
		    WHERE IFNULL(c.transfer_group_key,'')!='' OR (IFNULL(c.idempotency_key,'')!=''
		      AND NOT (COALESCE(c.auto_posted,0)=1 AND (EXISTS (
		          SELECT 1 FROM `tabReservation Package Allowance` a
		          WHERE a.property=f.property AND a.idempotency_key=c.idempotency_key)
		          OR c.idempotency_key REGEXP '^pkg:[^:]+:[^:]+:(stay|[0-9]{4}-[0-9]{2}-[0-9]{2})$')))
		), zero_arrivals AS (
		    SELECT c.*,saved.owner AS actor,saved.creation AS arrived
		    FROM candidates c JOIN `tabVersion` saved ON saved.ref_doctype='Folio' AND saved.docname=c.parent
		      AND JSON_CONTAINS(JSON_EXTRACT(saved.data,'$.added[*][1].name'),JSON_QUOTE(c.name))
		    WHERE c.amount=0 AND c.total=0
		    UNION ALL
		    SELECT c.*,posted.owner,posted.creation
		    FROM candidates c JOIN `tabFolio Ledger Entry` posted ON posted.source_name=c.name
		      AND posted.source_doctype='Folio Charge' AND posted.property=c.property AND posted.folio=c.parent
		      AND posted.ledger='Guest' AND IFNULL(posted.reversal_of,'')='' AND posted.debit=0 AND posted.credit=0
		    WHERE c.amount=0 AND c.total=0
		)
		SELECT DISTINCT receipt.name AS receipt, receipt.rationale, rev.folio AS src,
		       c.parent AS dst, c.name AS charge, c.retry_key
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio` target ON target.name=SUBSTRING(rev.description,CHAR_LENGTH('TRANSFER: to ')+1)
		  AND target.property=rev.property
		JOIN `tabAgent Action Log` receipt ON receipt.name=(
		    SELECT action.name FROM `tabAgent Action Log` action
		    WHERE action.property=rev.property AND action.actor=rev.owner AND action.reference_doctype='Folio'
		      AND action.reference_name=target.name AND action.action_type IN ('transfer_charges','transfer_charge')
		      AND action.creation>=rev.creation ORDER BY action.creation,action.name LIMIT 1)
		JOIN candidates c ON c.parent=target.name AND c.property=rev.property
		WHERE rev.source_doctype='Folio Charge' AND rev.description LIKE 'TRANSFER: to %'
		  AND IFNULL(rev.reversal_of,'')!='' AND receipt.action_type='transfer_charges'
		  AND IFNULL(receipt.transfer_group_key,'')='' AND IFNULL(receipt.after_snapshot,'')=''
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
		UNION
		SELECT receipt.name, receipt.rationale, src.name, c.parent, c.name, c.retry_key
		FROM zero_arrivals c
		JOIN `tabAgent Action Log` receipt ON receipt.name=(
		    SELECT action.name FROM `tabAgent Action Log` action
		    WHERE action.property=c.property AND action.actor=c.actor AND action.reference_doctype='Folio'
		      AND action.reference_name=c.parent AND action.action_type IN ('transfer_charges','transfer_charge')
		      AND action.creation>=c.arrived ORDER BY action.creation,action.name LIMIT 1)
		JOIN `tabFolio` src ON src.property=c.property AND src.name=SUBSTRING_INDEX(SUBSTRING_INDEX(
		    SUBSTRING_INDEX(receipt.rationale,': ',1),' → ',1),' charges ',-1)
		WHERE receipt.action_type='transfer_charges'
		  AND (EXISTS (SELECT 1 FROM `tabVersion` v
		      JOIN JSON_TABLE(v.data,'$.removed[*][1]' COLUMNS (
		          kind VARCHAR(140) PATH '$.charge_type', memo TEXT PATH '$.description',
		          amount DECIMAL(21,9) PATH '$.amount', total DECIMAL(21,9) PATH '$.total'
		      )) removed ON removed.amount=0 AND removed.total=0 AND removed.kind=c.charge_type
		        AND removed.memo=c.description
		      WHERE v.name=(SELECT last_save.name FROM `tabVersion` last_save
		          WHERE last_save.ref_doctype='Folio' AND last_save.docname=src.name AND last_save.owner=c.actor
		            AND last_save.creation<=c.arrived ORDER BY last_save.creation DESC,last_save.name DESC LIMIT 1))
		    OR (c.arrived BETWEEN receipt.creation - INTERVAL 2 SECOND AND receipt.creation AND EXISTS (
		        SELECT 1 FROM `tabFolio Ledger Entry` old
		        WHERE old.property=c.property AND old.folio=src.name AND old.source_doctype='Folio Charge'
		          AND old.ledger='Guest' AND old.debit=0 AND old.credit=0 AND old.creation<=c.arrived
		          AND old.transaction_code=c.transaction_code AND old.description=c.description
		          AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` present WHERE present.name=old.source_name))))
		  AND IFNULL(receipt.transfer_group_key,'')='' AND IFNULL(receipt.after_snapshot,'')=''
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
