"""Recover package posting identities on pre-upgrade window moves and splits."""

from collections import Counter

import frappe


def recover_package_posting_keys():
	from kamra.folio import STANDS_ON_ITS_DATE

	# Each provision records the actual sold element and service date. Match
	# the writer's full line signature and require evidence of a window move.
	rows = frappe.db.sql("""
		SELECT fc.name AS charge, a.idempotency_key AS package_key
		FROM `tabReservation Package Allowance` a
		JOIN `tabFolio Charge` fc ON fc.reservation=a.reservation AND fc.stay_date=a.business_date
		  AND fc.charge_type=a.charge_type AND fc.transaction_code=a.transaction_code
		  AND fc.amount=a.allocated_amount AND fc.auto_posted=1 AND fc.parenttype='Folio'
		JOIN `tabFolio` f ON f.name=fc.parent AND f.property=a.property
		LEFT JOIN `tabHoliday Package` pkg ON pkg.name=a.holiday_package
		LEFT JOIN `tabMeal Plan` meal ON meal.name=a.meal_plan
		WHERE a.idempotency_key LIKE 'pkg:%' AND IFNULL(fc.idempotency_key,'') NOT LIKE 'pkg:%'
		  AND IFNULL(fc.split_of,'')='' AND IFNULL(fc.reversal_of,'')=''
		  AND IFNULL(fc.fixed_charge_key,'')='' AND IFNULL(fc.allowance_serial,'')=''
		  AND fc.description=CONCAT(COALESCE(pkg.package_name,NULLIF(meal.label,''),meal.code),' · ',a.element_name)
		  AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` fc WHERE fc.idempotency_key=a.idempotency_key
		                  AND """ + STANDS_ON_ITS_DATE + """)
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
		                   AND dst.creation>=rev.creation AND dst.owner=rev.owner AND dst.description=fc.description
		                   AND dst.transaction_code=rev.transaction_code AND dst.debit=rev.credit AND dst.credit=rev.debit))))
		""", as_dict=True)
	by_charge = Counter(row.charge for row in rows)
	by_key = Counter(row.package_key for row in rows)
	for row in rows:
		if by_charge[row.charge] == by_key[row.package_key] == 1:
			# Old keyed moves wrote the retry key into the posting-key column.
			frappe.db.sql("""UPDATE `tabFolio Charge`
				SET transfer_group_key=COALESCE(NULLIF(transfer_group_key,''),NULLIF(idempotency_key,'')),
				    idempotency_key=%s WHERE name=%s""", (row.package_key, row.charge))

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
