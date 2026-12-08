"""Resolve legacy keyed charge moves from their surviving batch evidence."""

from collections import defaultdict

import frappe

from kamra.packages import PACKAGE_POSTING_KEY_SQL


def legacy_batches(property_name=None, source_folio=None, targets=None):
	"""Yield complete batches for migration, or for a retry on one property and source."""
	# A transfer writes source reversals, saves the receiving children, posts
	# them to the destination ledger, then records one audit event for the batch.
	# A zero-price line has no reversal. Its arrival can still be dated by a
	# receiving Version or zero debit and corroborated at the source folio.
	rows = frappe.db.sql("""
		WITH candidates AS (
		    SELECT c.name,c.parent,f.property,c.amount,c.total,c.description,c.transaction_code,c.charge_type,
		           COALESCE(NULLIF(c.transfer_group_key,''),c.idempotency_key) AS retry_key
		    FROM `tabFolio Charge` c JOIN `tabFolio` f ON f.name=c.parent AND c.parenttype='Folio'
		    WHERE (%(property)s IS NULL OR f.property=%(property)s)
		      AND (%(all_targets)s OR c.parent IN %(targets)s)
		      AND (IFNULL(c.transfer_group_key,'')!='' OR (IFNULL(c.idempotency_key,'')!=''
		      AND NOT """ + PACKAGE_POSTING_KEY_SQL + """))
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
		WHERE rev.source_doctype='Folio Charge' AND rev.description LIKE 'TRANSFER: to %%'
		  AND (%(source)s IS NULL OR rev.folio=%(source)s)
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
		WHERE receipt.action_type='transfer_charges' AND (%(source)s IS NULL OR src.name=%(source)s)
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
		""", {"property": property_name, "source": source_folio,
		      "all_targets": targets is None, "targets": tuple(targets or ("",))}, as_dict=True)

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
			yield receipt, source, target, keys.pop(), moved


def legacy_replay(property_name, source, charge_rows, key):
	"""Look up a retry within its source folio, including when its audit log was pruned."""
	# Look up the key first so a new move never scans the historical batches.
	params = {"property": property_name, "source": source, "rows": tuple(charge_rows), "key": key}
	candidates = frappe.db.sql("""SELECT c.name,c.parent FROM `tabFolio Charge` c
		JOIN `tabFolio` f ON f.name=c.parent AND f.property=%(property)s
		WHERE c.parenttype='Folio' AND (c.transfer_group_key=%(key)s OR
		      (IFNULL(c.transfer_group_key,'')='' AND c.idempotency_key=%(key)s
		       AND NOT """ + PACKAGE_POSTING_KEY_SQL + """))""", params)
	if not candidates:
		return None
	targets = {target for _, target in candidates}
	batches = [(target, moved) for _, _, target, batch_key, moved in legacy_batches(property_name, source, targets)
	           if batch_key == key]
	if len(batches) == 1:
		return batches[0]
	if batches:
		return None

	# With no batch audit, require ledger evidence for every requested row.
	# Modern reversals identify their receiving child. Older ones name the
	# receiving window and were followed by matching debits during the move.
	params["candidates"] = tuple(name for name, _ in candidates)
	rows = frappe.db.sql("""SELECT DISTINCT rev.source_name, c.name, c.parent
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio` f ON f.property=rev.property AND rev.description=CONCAT('TRANSFER: to ',f.name)
		JOIN `tabFolio Charge` c ON c.parent=f.name AND c.parenttype='Folio'
		WHERE rev.property=%(property)s AND rev.folio=%(source)s AND rev.source_name IN %(rows)s
		  AND rev.ledger='Guest' AND rev.source_doctype='Folio Charge' AND IFNULL(rev.reversal_of,'')!=''
		  AND c.name IN %(candidates)s
		  AND (rev.transfer_target_charge=c.name OR (IFNULL(rev.transfer_target_charge,'')='' AND EXISTS (
		      SELECT 1 FROM `tabFolio Ledger Entry` dst
		      JOIN `tabFolio Ledger Entry` original ON original.name=rev.reversal_of AND original.description=dst.description
		      WHERE dst.source_name=c.name AND dst.folio=f.name
		        AND dst.property=f.property AND dst.source_doctype=rev.source_doctype AND dst.ledger=rev.ledger
		        AND IFNULL(dst.reversal_of,'')='' AND dst.business_date=rev.business_date AND dst.owner=rev.owner
		        AND dst.transaction_code=rev.transaction_code AND dst.debit=rev.credit AND dst.credit=rev.debit
		        AND dst.creation BETWEEN rev.creation AND rev.creation + INTERVAL 2 SECOND)))""",
		params)
	destinations = {target for _, _, target in rows}
	originals = {old for old, _, _ in rows}
	received = {new for _, new, _ in rows}
	if len(destinations) == 1 and originals == set(charge_rows) and len(received) == len(originals):
		return destinations.pop(), len(received)
	return None
