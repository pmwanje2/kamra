"""Recover the order on existing native POS charges before their descriptions change."""

from collections import Counter

import frappe

from kamra.audit_report import _ORDER_PATTERN, _legacy_pos_charge, _legacy_pos_lineage


def execute():
	# Repair a previously inferred target if its underlying sale did not yet exist at the move.
	frappe.db.sql("""UPDATE `tabFolio Ledger Entry` rev
		JOIN `tabFolio Ledger Entry` dst ON dst.source_name=rev.transfer_target_charge
		  AND dst.property=rev.property AND dst.source_doctype='Folio Charge' AND dst.ledger='Guest'
		  AND rev.description=CONCAT('TRANSFER: to ',dst.folio) AND IFNULL(dst.reversal_of,'')=''
		JOIN `tabPOS Order` bill ON bill.property=dst.property AND bill.posted_to_folio=1
		  AND bill.name=REGEXP_SUBSTR(dst.description, %(pattern)s) AND bill.creation>rev.creation
		SET rev.transfer_target_charge=NULL, rev.transfer_source_total=0
		WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest' AND IFNULL(rev.reversal_of,'')!=''
		  AND IFNULL(rev.transfer_source_ref,'')=''""", {"pattern": _ORDER_PATTERN})
	# Earlier runs could stamp a scheduled charge (or its void) from text.
	frappe.db.sql("""UPDATE `tabFolio Charge` fc
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		SET fc.native_pos_order=NULL
		WHERE fc.auto_posted=1 AND fc.charge_type='Food & Beverage'
		  AND IFNULL(fc.native_pos_order,'')!='' AND NOT (""" + _legacy_pos_lineage() + ")")
	# A Guest ledger entry retains the description at posting even if the
	# folio has been edited. Fall back to the folio marker when available.
	frappe.db.sql("""
		UPDATE `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		LEFT JOIN `tabFolio Ledger Entry` posted ON posted.property=f.property AND posted.folio=f.name
		  AND posted.ledger='Guest' AND posted.source_doctype='Folio Charge'
		  AND posted.source_name=COALESCE(orig.name, fc.name) AND IFNULL(posted.reversal_of,'')=''
		JOIN `tabPOS Order` bill ON bill.property=f.property AND bill.posted_to_folio=1
		  AND bill.name=COALESCE(NULLIF(REGEXP_SUBSTR(posted.description, %(pattern)s),''),
		                         REGEXP_SUBSTR(COALESCE(orig.description,fc.description), %(pattern)s))
		SET fc.native_pos_order=bill.name
		WHERE fc.parenttype='Folio' AND """ + _legacy_pos_lineage() + """
		  AND IFNULL(fc.native_pos_order,'')=''""", {"pattern": _ORDER_PATTERN})

	# A split can precede or follow a move. Each pass only fills empty origins.
	while True:
		_recover_window_transfers()
		frappe.db.sql("""UPDATE `tabFolio Charge` fc
			JOIN `tabFolio` f ON f.name=fc.parent
			JOIN `tabFolio Charge` parent ON parent.name=COALESCE(NULLIF(fc.reversal_of,''),fc.split_of)
			JOIN `tabFolio` home ON home.name=parent.parent AND home.property=f.property
			JOIN `tabPOS Order` bill ON bill.name=parent.native_pos_order AND bill.property=f.property
			  AND bill.posted_to_folio=1
			SET fc.native_pos_order=bill.name
			WHERE IFNULL(fc.native_pos_order,'')='' AND """ + _legacy_pos_charge())
		if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
			break


def _recover_window_transfers():
	"""Reconstruct unambiguous transfer chains ending at an automatic POS charge."""
	# move_charges saves the receiving folio before posting its new debits. If
	# that version survives, reject later unrelated debits on the same window.
	edges = frappe.db.sql("""
		SELECT rev.name AS reversal, src.source_name AS old_charge, dst.source_name AS new_charge,
		       rev.transfer_target_charge AS recorded_target, src.debit-src.credit AS total,
		       bill.name AS original_order, fc.name AS surviving_charge, fc.native_pos_order
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio Ledger Entry` src ON src.name=rev.reversal_of
		  AND src.property=rev.property AND src.folio=rev.folio AND src.ledger=rev.ledger
		  AND src.source_doctype=rev.source_doctype AND src.source_name=rev.source_name
		  AND src.debit=rev.credit AND src.credit=rev.debit AND IFNULL(src.reversal_of,'')=''
		JOIN `tabFolio Ledger Entry` dst
		  ON dst.folio=SUBSTRING(rev.description, CHAR_LENGTH('TRANSFER: to ')+1)
		  AND dst.property=rev.property AND dst.ledger=rev.ledger AND dst.source_doctype=rev.source_doctype
		  AND dst.source_name!=src.source_name AND IFNULL(dst.reversal_of,'')=''
		  AND dst.debit=src.debit AND dst.credit=src.credit AND dst.transaction_code <=> src.transaction_code
		  AND dst.owner=rev.owner AND dst.business_date=rev.business_date AND dst.creation>=rev.creation
		  AND (IFNULL(rev.transfer_target_charge,'')='' OR rev.transfer_target_charge=dst.source_name)
		LEFT JOIN `tabVersion` saved ON saved.name=(
		    SELECT v.name FROM `tabVersion` v WHERE v.ref_doctype='Folio' AND v.docname=dst.folio
		      AND v.creation BETWEEN rev.creation AND dst.creation ORDER BY v.creation, v.name LIMIT 1)
		LEFT JOIN `tabVersion` removed ON removed.name=(
		    SELECT v.name FROM `tabVersion` v WHERE v.ref_doctype='Folio' AND v.docname=src.folio
		      AND v.creation BETWEEN rev.creation AND saved.creation ORDER BY v.creation, v.name LIMIT 1)
		LEFT JOIN `tabAgent Action Log` action ON saved.name IS NULL AND action.name=(
		    SELECT a.name FROM `tabAgent Action Log` a WHERE a.reference_doctype='Folio'
		      AND a.reference_name=dst.folio AND a.actor=rev.owner AND a.creation>=rev.creation
		      AND a.action_type IN ('transfer_charge','transfer_charges') ORDER BY a.creation,a.name LIMIT 1)
		LEFT JOIN `tabFolio Charge` fc ON fc.name=dst.source_name AND fc.parent=dst.folio
		  AND fc.parenttype='Folio' AND """ + _legacy_pos_charge() + """
		LEFT JOIN `tabPOS Order` bill ON bill.property=src.property AND bill.posted_to_folio=1
		  AND bill.name=REGEXP_SUBSTR(src.description, %(pattern)s) AND bill.creation<=src.creation
		WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest'
		  AND rev.description LIKE 'TRANSFER: to %%'
		  AND (rev.transfer_target_charge=dst.source_name
		       OR (EXISTS (SELECT 1 FROM JSON_TABLE(removed.data, '$.removed[*][1]' COLUMNS (
		               child VARCHAR(140) PATH '$.name', description VARCHAR(140) PATH '$.description'
		           )) AS old WHERE old.child=src.source_name AND old.description=dst.description)
		           AND JSON_CONTAINS(JSON_EXTRACT(saved.data, '$.added[*][1].name'),JSON_QUOTE(dst.source_name)))
		       OR (saved.name IS NULL
		           -- A new checkout always posts with its own order marker. A move copies the
		           -- line (possibly edited) and cannot introduce a different order here.
		           AND (NULLIF(REGEXP_SUBSTR(dst.description, %(pattern)s),'') IS NULL
		                OR (bill.name=REGEXP_SUBSTR(dst.description, %(pattern)s) AND dst.description=src.description))
		           AND (dst.description=src.description OR bill.name IS NOT NULL)
		           AND (dst.creation BETWEEN rev.creation AND rev.creation + INTERVAL 2 SECOND
		                OR (dst.creation<=action.creation AND (
		                    action.rationale=CONCAT('Moved charge ',src.source_name,' ',src.folio,' → ',dst.folio)
		                    OR (action.action_type='transfer_charges'
		                        AND SUBSTRING_INDEX(action.rationale,': ',1) REGEXP '^Moved [0-9]+ charges '
		                        AND SUBSTRING_INDEX(SUBSTRING_INDEX(action.rationale,': ',1),' charges ',-1)
		                            =CONCAT(src.folio,' → ',dst.folio)))))))""", {"pattern": _ORDER_PATTERN}, as_dict=True)

	# Old reversals identify a destination window, not a child. Include *all*
	# competing postings in both counts, including manual rows and deleted hops.
	outgoing = Counter(e.old_charge for e in edges)
	incoming = Counter(e.new_charge for e in edges)
	previous = {e.new_charge: e for e in edges if outgoing[e.old_charge] == incoming[e.new_charge] == 1}
	for leaf in previous.values():
		if not leaf.surviving_charge:
			continue
		path = []
		seen = set()
		row = leaf.new_charge
		while row in previous and row not in seen:
			seen.add(row)
			edge = previous[row]
			path.append(edge)
			row = edge.old_charge
		if row in incoming:  # cycle or an ambiguous earlier transfer
			continue
		orders = {edge.original_order for edge in path if edge.original_order}
		if leaf.native_pos_order:
			orders.add(leaf.native_pos_order)
		if len(orders) != 1:
			continue
		order, = orders
		if not leaf.native_pos_order:
			frappe.db.set_value("Folio Charge", leaf.new_charge, "native_pos_order", order, update_modified=False)
		for edge in path:
			if not edge.recorded_target:
				frappe.db.set_value("Folio Ledger Entry", edge.reversal, {
					"transfer_target_charge": edge.new_charge, "transfer_source_total": edge.total,
				}, update_modified=False)
