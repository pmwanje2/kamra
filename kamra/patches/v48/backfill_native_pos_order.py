"""Recover the order on existing native POS charges before their descriptions change."""

from collections import Counter

import frappe

from kamra.audit_report import _ORDER_PATTERN


def execute():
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
		WHERE fc.parenttype='Folio' AND fc.auto_posted=1 AND fc.charge_type='Food & Beverage'
		  AND IFNULL(fc.native_pos_order,'')=''""", {"pattern": _ORDER_PATTERN})

	_recover_window_transfers()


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
		LEFT JOIN `tabFolio Charge` fc ON fc.name=dst.source_name AND fc.parent=dst.folio
		  AND fc.parenttype='Folio' AND fc.auto_posted=1 AND fc.charge_type='Food & Beverage'
		LEFT JOIN `tabPOS Order` bill ON bill.property=src.property AND bill.posted_to_folio=1
		  AND bill.name=REGEXP_SUBSTR(src.description, %(pattern)s)
		WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest'
		  AND rev.description LIKE 'TRANSFER: to %%'
		  AND (saved.name IS NULL OR JSON_CONTAINS(JSON_EXTRACT(saved.data, '$.added[*][1].name'),
		                                         JSON_QUOTE(dst.source_name)))""", {"pattern": _ORDER_PATTERN}, as_dict=True)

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
