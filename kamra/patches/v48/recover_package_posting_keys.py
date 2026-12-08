"""Recover package posting identities on pre-upgrade window moves and splits."""

from collections import defaultdict
from decimal import Decimal

import frappe


def recover_package_posting_keys():
	from kamra.folio import STANDS_ON_ITS_DATE

	# Follow window moves back to the charge's stay. A cross-stay transfer
	# rewrites the receiving child's reservation to the new payer. A split
	# still represents its parent provision while any descendant stands.
	rows = frappe.db.sql("""
		WITH RECURSIVE moves AS (
		    SELECT rev.property, rev.source_name AS old_charge,
		           COALESCE(NULLIF(rev.transfer_target_charge,''), dst.source_name) AS new_charge,
		           COALESCE((SELECT removed.reservation FROM `tabVersion` v
		               JOIN JSON_TABLE(v.data, '$.removed[*][1]' COLUMNS (
		                   child VARCHAR(140) PATH '$.name', reservation VARCHAR(140) PATH '$.reservation'
		               )) removed ON removed.child=rev.source_name
		               WHERE v.ref_doctype='Folio' AND v.docname=rev.folio AND v.creation>=rev.creation
		               ORDER BY v.creation,v.name LIMIT 1), home.reservation) AS source_stay
		    FROM `tabFolio Ledger Entry` rev
		    JOIN `tabFolio` home ON home.name=rev.folio AND home.property=rev.property
		    JOIN `tabFolio Ledger Entry` src ON src.name=rev.reversal_of AND src.folio=rev.folio
		      AND src.property=rev.property AND src.source_name=rev.source_name
		    LEFT JOIN `tabFolio Ledger Entry` dst ON IFNULL(rev.transfer_target_charge,'')=''
		      AND dst.folio=SUBSTRING(rev.description,CHAR_LENGTH('TRANSFER: to ')+1)
		      AND dst.property=rev.property AND dst.source_doctype=rev.source_doctype AND dst.ledger=rev.ledger
		      AND IFNULL(dst.reversal_of,'')='' AND dst.business_date=rev.business_date AND dst.owner=rev.owner
		      AND dst.transaction_code=rev.transaction_code AND dst.debit=rev.credit AND dst.credit=rev.debit
		      AND dst.creation>=rev.creation AND dst.description=src.description
		      AND (dst.creation<=rev.creation + INTERVAL 2 SECOND OR EXISTS (
		          SELECT 1 FROM `tabVersion` v WHERE v.ref_doctype='Folio' AND v.docname=dst.folio
		            AND v.name=(SELECT first_save.name FROM `tabVersion` first_save
		                WHERE first_save.ref_doctype='Folio' AND first_save.docname=dst.folio
		                  AND first_save.creation BETWEEN rev.creation AND dst.creation
		                ORDER BY first_save.creation,first_save.name LIMIT 1)
		            AND v.owner=rev.owner AND JSON_CONTAINS(
		                JSON_EXTRACT(v.data,'$.added[*][1].name'),JSON_QUOTE(dst.source_name))))
		    WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest' AND rev.description LIKE 'TRANSFER: to %'
		), origins(property, charge, reservation) AS (
		    SELECT m.property,m.new_charge,m.source_stay FROM moves m
		    WHERE m.new_charge IS NOT NULL AND NOT EXISTS (SELECT 1 FROM moves prev WHERE prev.property=m.property AND prev.new_charge=m.old_charge)
		    UNION DISTINCT
		    SELECT m.property,m.new_charge,o.reservation FROM origins o
		    JOIN moves m ON m.property=o.property AND m.old_charge=o.charge
		), origin_stays AS (
		    SELECT property,charge,MIN(reservation) AS reservation FROM origins GROUP BY property,charge
		    HAVING COUNT(*)=COUNT(reservation) AND COUNT(DISTINCT reservation)=1
		), active_splits(ancestor) AS (
		    SELECT part.split_of FROM `tabFolio Charge` part WHERE IFNULL(part.split_of,'')!=''
		      AND IFNULL(part.reversal_of,'')=''
		      AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` v WHERE v.reversal_of=part.name)
		    UNION DISTINCT
		    SELECT part.split_of FROM active_splits s JOIN `tabFolio Charge` part ON part.name=s.ancestor
		    WHERE IFNULL(part.split_of,'')!=''
		), provisions AS (
		    SELECT a.property, a.reservation, a.business_date, a.transaction_code, a.charge_type,
		           a.idempotency_key, a.element_name, a.allocated_amount,
		           (SELECT SUM(fc.amount) FROM `tabFolio Charge` fc
		            JOIN `tabFolio` home ON home.name=fc.parent
		            LEFT JOIN origin_stays origin ON origin.property=a.property AND origin.charge=fc.name
		            WHERE home.property=a.property AND fc.idempotency_key=a.idempotency_key
		              AND (origin.reservation IS NULL OR origin.reservation=a.reservation) AND """ + STANDS_ON_ITS_DATE + """) AS keyed
		    FROM `tabReservation Package Allowance` a WHERE a.idempotency_key LIKE 'pkg:%'
		)
		SELECT fc.name AS charge, fc.amount, a.idempotency_key AS package_key,
		       COALESCE((SELECT posted.description FROM `tabFolio Ledger Entry` posted
		           WHERE posted.source_doctype='Folio Charge' AND posted.source_name=fc.name
		             AND posted.property=f.property AND posted.folio=f.name AND posted.ledger='Guest'
		             AND IFNULL(posted.reversal_of,'')='' ORDER BY posted.creation,posted.name LIMIT 1),
		           fc.description) AS description,
		       a.element_name, a.allocated_amount-COALESCE(a.keyed,0) AS outstanding
		FROM provisions a
		JOIN origin_stays o ON o.reservation=a.reservation AND o.property=a.property
		JOIN `tabFolio Charge` fc ON fc.name=o.charge AND fc.stay_date=a.business_date
		  AND fc.charge_type=a.charge_type AND fc.transaction_code=a.transaction_code
		  AND fc.auto_posted=1 AND fc.parenttype='Folio'
		JOIN `tabFolio` f ON f.name=fc.parent AND f.property=a.property
		LEFT JOIN `tabReservation Package Allowance` claimed ON claimed.property=a.property
		  AND claimed.idempotency_key=fc.idempotency_key
		WHERE (IFNULL(fc.idempotency_key,'') NOT LIKE 'pkg:%' OR claimed.reservation!=o.reservation)
		  AND (a.keyed IS NULL OR a.keyed<a.allocated_amount)
		  AND fc.amount BETWEEN 0 AND a.allocated_amount-COALESCE(a.keyed,0)
		  AND IFNULL(fc.split_of,'')='' AND IFNULL(fc.reversal_of,'')=''
		  AND IFNULL(fc.fixed_charge_key,'')='' AND IFNULL(fc.allowance_serial,'')=''
		  AND IFNULL(fc.experience,'')='' AND IFNULL(fc.corrects_row,'')=''
		  AND (NOT EXISTS (SELECT 1 FROM `tabFolio Charge` v WHERE v.reversal_of=fc.name)
		       OR EXISTS (SELECT 1 FROM active_splits s WHERE s.ancestor=fc.name))
		""", as_dict=True)
	for key, charges in _matched_parts(rows):
		# Old keyed moves wrote the retry key into the posting-key column.
		# A previous migration could have assigned the payer's package key.
		# That entitlement is never a caller's transfer retry key.
		frappe.db.sql("""UPDATE `tabFolio Charge` c
			LEFT JOIN `tabReservation Package Allowance` claimed ON claimed.idempotency_key=c.idempotency_key
			SET c.transfer_group_key=COALESCE(NULLIF(c.transfer_group_key,''),
			        IF(claimed.name IS NULL,NULLIF(c.idempotency_key,''),NULL)),
			    c.idempotency_key=%s WHERE c.name IN %s""", (key, tuple(charges)))

	# A split keeps the parent and stores its ID on each part. Forward the
	# entitlement through pre-upgrade splits, including splits of splits.
	while True:
		frappe.db.sql("""UPDATE `tabFolio Charge` part
			JOIN `tabFolio Charge` parent ON parent.name=part.split_of
			JOIN `tabFolio` src ON src.name=parent.parent
			JOIN `tabFolio` dst ON dst.name=part.parent AND dst.property=src.property
			SET part.transfer_group_key=COALESCE(NULLIF(part.transfer_group_key,''),NULLIF(part.idempotency_key,'')),
			    part.idempotency_key=parent.idempotency_key
			WHERE parent.idempotency_key LIKE 'pkg:%' AND IFNULL(part.idempotency_key,'') NOT LIKE 'pkg:%'""")
		if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
			break


def _matched_parts(rows):
	"""Claim only uniquely attributable parts whose net covers the full outstanding provision."""
	by_charge = defaultdict(list)
	for row in rows:
		by_charge[row.charge].append(row)

	claimed = set()
	while by_charge:
		by_key = defaultdict(list)
		for choices in by_charge.values():
			options = [r for r in choices if r.package_key not in claimed]
			if len(options) > 1:
				# The allowance snapshots the element name. The prefix on the
				# charge was the package display name at the time of posting.
				options = [r for r in options if (r.description or "").endswith(" · " + r.element_name)] or options
			if len(options) == 1:
				by_key[options[0].package_key].append(options[0])

		before = len(claimed)
		for key, parts in by_key.items():
			if sum(Decimal(str(r.amount)) for r in parts) == Decimal(str(parts[0].outstanding)):
				charges = [r.charge for r in parts]
				yield key, charges
				claimed.add(key)
				for charge in charges:
					del by_charge[charge]
		if len(claimed) == before:
			break


def execute():
	recover_package_posting_keys()
