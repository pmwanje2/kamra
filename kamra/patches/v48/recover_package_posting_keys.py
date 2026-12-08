"""Recover package posting identities on pre-upgrade window moves and splits."""

from collections import defaultdict
from decimal import Decimal

import frappe


def recover_package_posting_keys():
	from kamra.folio import STANDS_ON_ITS_DATE

	# Match the sold provision, independently of the current package name.
	# Part of a routed provision may still carry its original key.
	rows = frappe.db.sql("""
		WITH provisions AS (
		    SELECT a.property, a.reservation, a.business_date, a.transaction_code, a.charge_type,
		           a.idempotency_key, a.element_name, a.allocated_amount,
		           (SELECT SUM(fc.amount) FROM `tabFolio Charge` fc
		            JOIN `tabFolio` home ON home.name=fc.parent
		            WHERE home.property=a.property AND fc.idempotency_key=a.idempotency_key AND """ + STANDS_ON_ITS_DATE + """) AS keyed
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
		JOIN `tabFolio Charge` fc ON fc.reservation=a.reservation AND fc.stay_date=a.business_date
		  AND fc.charge_type=a.charge_type AND fc.transaction_code=a.transaction_code
		  AND fc.auto_posted=1 AND fc.parenttype='Folio'
		JOIN `tabFolio` f ON f.name=fc.parent AND f.property=a.property
		WHERE IFNULL(fc.idempotency_key,'') NOT LIKE 'pkg:%'
		  AND (a.keyed IS NULL OR a.keyed<a.allocated_amount)
		  AND fc.amount BETWEEN 0 AND a.allocated_amount-COALESCE(a.keyed,0)
		  AND IFNULL(fc.split_of,'')='' AND IFNULL(fc.reversal_of,'')=''
		  AND IFNULL(fc.fixed_charge_key,'')='' AND IFNULL(fc.allowance_serial,'')=''
		  AND IFNULL(fc.experience,'')='' AND IFNULL(fc.corrects_row,'')=''
		  AND EXISTS (
		      SELECT 1 FROM `tabFolio Ledger Entry` rev
		      WHERE rev.property=f.property AND rev.source_doctype='Folio Charge' AND rev.ledger='Guest'
		        AND rev.description=CONCAT('TRANSFER: to ',f.name) AND IFNULL(rev.reversal_of,'')!=''
		        AND (rev.transfer_target_charge=fc.name OR (IFNULL(rev.transfer_target_charge,'')=''
		             AND EXISTS (
		                 SELECT 1 FROM `tabFolio Ledger Entry` dst
		                 JOIN `tabFolio Ledger Entry` src ON src.property=dst.property AND src.description=dst.description
		                   AND src.ledger=dst.ledger AND src.source_doctype=dst.source_doctype
		                 WHERE src.name=rev.reversal_of AND src.folio=rev.folio AND src.source_name=rev.source_name
		                   AND dst.property=rev.property AND dst.folio=f.name AND dst.source_name=fc.name
		                   AND dst.source_doctype=rev.source_doctype AND dst.ledger=rev.ledger
		                   AND IFNULL(dst.reversal_of,'')='' AND dst.business_date=rev.business_date
		                   AND dst.creation>=rev.creation AND dst.owner=rev.owner
		                   AND dst.transaction_code=rev.transaction_code AND dst.debit=rev.credit AND dst.credit=rev.debit))))
		""", as_dict=True)
	for key, charges in _matched_parts(rows):
		# Old keyed moves wrote the retry key into the posting-key column.
		frappe.db.sql("""UPDATE `tabFolio Charge`
			SET transfer_group_key=COALESCE(NULLIF(transfer_group_key,''),NULLIF(idempotency_key,'')),
			    idempotency_key=%s WHERE name IN %s""", (key, tuple(charges)))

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
