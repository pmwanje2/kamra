"""Preserve surviving pre-upgrade batch retry keys before the next window move."""

import frappe


def execute():
	# Each reversal identifies its exact receiving child. Only stamp a batch's
	# original audit record when its source, destination and full count agree.
	frappe.db.sql("""
		UPDATE `tabAgent Action Log` receipt
		JOIN (
		    SELECT rev.property, rev.folio AS src, c.parent AS dst, rev.owner AS actor,
		           COALESCE(NULLIF(c.transfer_group_key,''), c.idempotency_key) AS retry_key,
		           COUNT(*) AS moved, MIN(rev.creation) AS started, MAX(c.creation) AS saved
		    FROM `tabFolio Ledger Entry` rev
		    JOIN `tabFolio Charge` c ON c.name=rev.transfer_target_charge AND c.parenttype='Folio'
		    WHERE rev.source_doctype='Folio Charge' AND IFNULL(rev.reversal_of,'')!=''
		      AND rev.description=CONCAT('TRANSFER: to ',c.parent)
		      AND (IFNULL(c.transfer_group_key,'')!='' OR
		           (IFNULL(c.idempotency_key,'')!='' AND c.idempotency_key NOT LIKE 'pkg:%'))
		    GROUP BY rev.property, rev.folio, c.parent, rev.owner, retry_key
		) batch ON batch.property=receipt.property AND batch.dst=receipt.reference_name AND batch.actor=receipt.actor
		SET receipt.transfer_group_key=batch.retry_key,
		    receipt.after_snapshot=JSON_OBJECT('from_folio',batch.src,'moved',batch.moved)
		WHERE receipt.reference_doctype='Folio' AND receipt.action_type='transfer_charges'
		  AND IFNULL(receipt.transfer_group_key,'')='' AND IFNULL(receipt.after_snapshot,'')=''
		  AND receipt.creation>=batch.saved
		  AND SUBSTRING_INDEX(receipt.rationale,': ',1)=CONCAT('Moved ',batch.moved,' charges ',batch.src,' → ',batch.dst)
		  AND receipt.name=(
		      SELECT first_move.name FROM `tabAgent Action Log` first_move
		      WHERE first_move.property=batch.property AND first_move.actor=batch.actor
		        AND first_move.reference_doctype='Folio' AND first_move.reference_name=batch.dst
		        AND first_move.action_type IN ('transfer_charges','transfer_charge') AND first_move.creation>=batch.started
		      ORDER BY first_move.creation,first_move.name LIMIT 1)
		""")
