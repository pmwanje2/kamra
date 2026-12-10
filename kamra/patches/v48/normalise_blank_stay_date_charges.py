"""Repair advance-billed revenue charges from cutover, on explicit operator request.

Run only after hotel-revenue-recognition@8 is live or recognition is confirmed off.
Rehearse first (optional hotel_property and folio arguments scope either run):

    bench --site SITE execute kamra.patches.v48.normalise_blank_stay_date_charges.execute --kwargs '{"dry_run":true}'

Both sides of a void are historical evidence and stay together on their original dates.
"""

from datetime import date

import frappe


def execute(dry_run=False, hotel_property=None, folio=None):
	"""Return dated candidates, unresolved ledger links and the actual write count."""
	scope = []
	params = {}
	if hotel_property is not None:
		scope.append("f.property = %(property)s")
		params["property"] = hotel_property
	if folio is not None:
		scope.append("f.name = %(folio)s")
		params["folio"] = folio

	# Count source links before checking their dates. Even a second entry dated
	# after the charge makes the intended billing date ambiguous.
	rows = frappe.db.sql(
		"""
		SELECT fc.name AS charge, f.name AS folio, fc.posting_date,
		       COUNT(e.name) AS links, MAX(e.business_date) AS billed,
		       MAX(e.folio = f.name AND e.property = f.property AND e.ledger = 'Guest'
		           AND IFNULL(e.reversal_of, '') = '') AS matching
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		LEFT JOIN `tabFolio Ledger Entry` e ON e.source_doctype = 'Folio Charge' AND e.source_name = fc.name
		LEFT JOIN `tabTransaction Code` tc ON tc.name = COALESCE(NULLIF(fc.transaction_code, ''), e.transaction_code)
		LEFT JOIN `tabFolio Charge` rev ON rev.reversal_of = fc.name
		WHERE IFNULL(fc.stay_date, '') = ''
		  AND IFNULL(fc.reversal_of, '') = '' AND rev.name IS NULL
		  AND fc.charge_type NOT IN ('Opening Balance', 'Advance', 'Security Deposit', 'Deposit', 'Transfer')
		"""
		+ (" AND " + " AND ".join(scope) if scope else "")
		+ """
		GROUP BY fc.name, f.name, fc.posting_date
		HAVING MAX(tc.txn_type = 'Revenue') = 1
		ORDER BY fc.name
		"""
		+ ("" if dry_run else " FOR UPDATE"),
		params,
		as_dict=True,
	)

	candidates = []
	skipped = []
	for row in rows:
		if row.links != 1 or not row.matching or not row.billed:
			reason = "missing" if not row.links else "ambiguous" if row.links > 1 else "invalid"
			skipped.append({"charge": row.charge, "reason": reason})
			continue
		# Invalid legacy zero dates can be returned as strings by the DB driver.
		if not isinstance(row.billed, date) or not isinstance(row.posting_date, date):
			skipped.append({"charge": row.charge, "reason": "invalid date"})
			continue
		if row.billed >= row.posting_date:
			continue
		candidates.append(
			{
				"charge": row.charge,
				"folio": row.folio,
				"old_posting_date": str(row.posting_date),
				"new_posting_date": str(row.billed),
			}
		)
		if not dry_run:
			frappe.db.set_value(
				"Folio Charge",
				row.charge,
				{"stay_date": row.posting_date, "posting_date": row.billed},
				update_modified=False,
			)
	return {
		"candidates": candidates,
		"candidate_count": len(candidates),
		"updated": 0 if dry_run else len(candidates),
		"skipped": skipped,
	}
