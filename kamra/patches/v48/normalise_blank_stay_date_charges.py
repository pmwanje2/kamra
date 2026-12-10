"""Repair advance-billed revenue and tax charges from cutover, on explicit operator request.

Run only after hotel-revenue-recognition@8 is live or recognition is confirmed off.
Rehearse first (optional hotel_property and folio arguments scope either run):

    bench --site SITE execute kamra.patches.v48.normalise_blank_stay_date_charges.execute --kwargs '{"dry_run":true}'

Corrected and reversed charges retain their historical dates. Review transfer and
split descendants manually: their ledger entries date the move or split. Conflicting
charge and ledger transaction classifications also require reconciliation.
"""

from datetime import date
from decimal import Decimal

import frappe
from frappe.utils import now_datetime


def _reversal_side_matches(source, moved, reversal):
	"""Match an exact posting or the two-place float rounding of the old reversal writer."""
	if None in (source, moved, reversal):
		return False
	if moved == reversal and source >= reversal:
		return True
	# Only the writer's inputs were rounded. Compare its result to the stored
	# reversal at full precision, including Python round's half-cent behaviour.
	stored = Decimal(str(reversal))
	return Decimal(str(round(float(moved), 2))) == stored and Decimal(str(round(float(source), 2))) >= stored


def _historical_reversal_matches(row):
	if not row.prior_count:
		return _reversal_side_matches(row.source_debit, row.debit, row.reversed_debit) and (
			_reversal_side_matches(row.source_credit, row.credit, row.reversed_credit)
		)

	# A transfer after a split cleared the *ledger* remainder. The receiving
	# charge kept its unrounded gross, so rounding that debit can give a different cent.
	# Frappe returns the database's DECIMAL columns as floats.
	source = Decimal(str(row.source_debit)) - Decimal(str(row.source_credit))
	moved = Decimal(str(row.debit)) - Decimal(str(row.credit))
	reversed_net = Decimal(str(row.reversed_debit)) - Decimal(str(row.reversed_credit))
	prior_reversed = Decimal(str(row.prior_reversed))
	remaining = source - prior_reversed
	if reversed_net != remaining and reversed_net != Decimal(str(round(float(remaining), 2))):
		return False

	# The difference between source and destination must also explain the prior
	# reversals. Each cent-rounded split can have discarded at most half a cent.
	# With just one such split we can replay its writer's rounding exactly.
	if row.rounded_splits == 1:
		rounded_split = Decimal(str(row.rounded_split_total))
		split_gross = source - moved - (prior_reversed - rounded_split)
		return Decimal(str(round(float(split_gross), 2))) == rounded_split
	return abs(remaining - moved) <= Decimal("0.005") * row.rounded_splits


def _historical_move_entries(rows, dry_run):
	entries = tuple(
		row.earlier_entry for row in rows if row.earlier_entry and row.links == 1 and row.matching
	)
	if not entries:
		return set()

	# One lookup for all possible receipts. A split can reverse just part of
	# the source balance. Keep every indistinguishable destination for review.
	receipts = frappe.db.sql(
		"""
		SELECT e.name, e.debit, e.credit, rev.credit AS reversed_debit, rev.debit AS reversed_credit,
		       src.debit AS source_debit, src.credit AS source_credit,
		       COUNT(prior.name) AS prior_count, COALESCE(SUM(prior.credit - prior.debit), 0) AS prior_reversed,
		       COUNT(CASE WHEN prior.description LIKE 'SPLIT: to %%'
		                  AND prior.credit - prior.debit = ROUND(prior.credit - prior.debit, 2)
		                  THEN 1 END) AS rounded_splits,
		       SUM(CASE WHEN prior.description LIKE 'SPLIT: to %%'
		                 AND prior.credit - prior.debit = ROUND(prior.credit - prior.debit, 2)
		                 THEN prior.credit - prior.debit ELSE 0 END) AS rounded_split_total
		FROM `tabFolio Ledger Entry` e
		JOIN `tabFolio Ledger Entry` rev
		  ON rev.property = e.property AND rev.ledger = e.ledger AND rev.source_doctype = e.source_doctype
		  AND rev.folio != e.folio AND rev.source_name != e.source_name
		  AND rev.business_date = e.business_date AND rev.owner = e.owner AND rev.creation <= e.creation
		  AND IFNULL(rev.transfer_target_charge, '') = ''
		  AND rev.description IN (CONCAT('TRANSFER: to ', e.folio), CONCAT('SPLIT: to ', e.folio))
		  AND rev.transaction_code <=> e.transaction_code
		JOIN `tabFolio Ledger Entry` src ON src.name = rev.reversal_of
		  AND src.property = rev.property AND src.folio = rev.folio AND src.ledger = rev.ledger
		  AND src.source_doctype = rev.source_doctype AND src.source_name = rev.source_name
		  AND IFNULL(src.reversal_of, '') = '' AND src.transaction_code <=> rev.transaction_code
		LEFT JOIN `tabFolio Ledger Entry` prior
		  ON rev.description = CONCAT('TRANSFER: to ', e.folio) AND prior.reversal_of = src.name
		  AND prior.property = src.property AND prior.folio = src.folio AND prior.ledger = src.ledger
		  AND prior.source_doctype = src.source_doctype AND prior.source_name = src.source_name
		  AND prior.creation < rev.creation
		WHERE e.name IN %s
		GROUP BY e.name, rev.name, e.debit, e.credit, rev.credit, rev.debit, src.debit, src.credit
		"""
		+ ("" if dry_run else " FOR UPDATE"),
		(entries,),
		as_dict=True,
	)
	return {r.name for r in receipts if _historical_reversal_matches(r)}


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

	# Some sites have a legacy reversal link in addition to the standard child fields.
	if frappe.get_meta("Folio Charge").has_field("reverses_entry"):
		scope.append("""IFNULL(fc.reverses_entry, '') = '' AND NOT EXISTS (
			SELECT 1 FROM `tabFolio Charge` legacy WHERE legacy.reverses_entry = fc.name)""")

	# Count source links before checking their dates. Even a second entry dated
	# after the charge makes the intended billing date ambiguous.
	rows = frappe.db.sql(
		"""
		SELECT fc.name AS charge, f.name AS folio, fc.posting_date,
		       COUNT(e.name) AS links, MAX(e.business_date) AS billed,
		       MAX(IFNULL(fc.split_of, '') != '') AS split_part,
		       MAX(IFNULL(fc.transfer_origin, '') != '' OR IFNULL(fc.transfer_group_key, '') != ''
		           OR IFNULL(e.transfer_target_charge, '') != '' OR IFNULL(e.transfer_source_total, 0) != 0
		           OR IFNULL(e.transfer_source_ref, '') != '') OR EXISTS (
		               SELECT 1 FROM `tabFolio Ledger Entry` receipt WHERE receipt.transfer_target_charge = fc.name
		           ) AS transferred,
		       MAX(CASE WHEN e.business_date < fc.posting_date THEN e.name END) AS earlier_entry,
		       MAX(IFNULL(fc.transaction_code, '') != '' AND IFNULL(e.transaction_code, '') != ''
		           AND NOT (tc.txn_type <=> ledger_tc.txn_type)) AS code_conflict,
		       MAX(e.folio = f.name AND e.property = f.property AND e.ledger = 'Guest'
		           AND IFNULL(e.reversal_of, '') = '') AS matching
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		LEFT JOIN `tabFolio Ledger Entry` e ON e.source_doctype = 'Folio Charge' AND e.source_name = fc.name
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		LEFT JOIN `tabTransaction Code` ledger_tc ON ledger_tc.name = e.transaction_code
		LEFT JOIN `tabFolio Ledger Entry` reversing_entry ON reversing_entry.reversal_of = e.name
		WHERE IFNULL(fc.stay_date, '') = ''
		  AND fc.charge_type NOT IN ('Opening Balance', 'Advance', 'Security Deposit', 'Deposit', 'Transfer')
		"""
		+ (" AND " + " AND ".join(scope) if scope else "")
		+ """
		GROUP BY fc.name, f.name, fc.posting_date
		HAVING split_part OR transferred OR (
		    (MAX(tc.txn_type IN ('Revenue', 'Tax')) = 1 OR MAX(ledger_tc.txn_type IN ('Revenue', 'Tax')) = 1)
		    AND COUNT(reversing_entry.name) = 0
		    AND MAX(IFNULL(fc.reversal_of, '') != '' OR IFNULL(fc.corrects_row, '') != '') = 0
		    AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` rev WHERE rev.reversal_of = fc.name)
		    AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` corr WHERE corr.corrects_row = fc.name)
		)
		ORDER BY fc.name
		"""
		+ ("" if dry_run else " FOR UPDATE"),
		params,
		as_dict=True,
	)

	# Frappe stores naive site-local timestamps. SQL NOW(6) uses the DB session timezone.
	modified = now_datetime()
	historical_moves = _historical_move_entries(rows, dry_run)
	candidates = []
	skipped = []
	for row in rows:
		if row.split_part or row.transferred:
			skipped.append({"charge": row.charge, "reason": "split" if row.split_part else "transfer"})
			continue
		if row.links != 1 or not row.matching or not row.billed:
			reason = "missing" if not row.links else "ambiguous" if row.links > 1 else "invalid"
			skipped.append({"charge": row.charge, "reason": reason})
			continue
		if row.code_conflict:
			skipped.append({"charge": row.charge, "reason": "transaction code conflict"})
			continue
		# Invalid legacy zero dates can be returned as strings by the DB driver.
		if not isinstance(row.billed, date) or not isinstance(row.posting_date, date):
			skipped.append({"charge": row.charge, "reason": "invalid date"})
			continue
		if row.billed >= row.posting_date:
			continue
		# Older writers named the destination in the source reversal. Its opposite
		# amount can identify several possible receiving entries, especially on a
		# partial split. None of those entries establishes an original billing day.
		if row.earlier_entry in historical_moves:
			skipped.append({"charge": row.charge, "reason": "historical transfer or split"})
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
			frappe.db.sql(
				"""UPDATE `tabFolio Charge` SET stay_date = %s, posting_date = %s,
				          modified = GREATEST(%s, COALESCE(modified + INTERVAL 1 MICROSECOND, %s))
				   WHERE name = %s""",
				(row.posting_date, row.billed, modified, modified, row.charge),
			)

	if candidates and not dry_run:
		# A stale parent save would rewrite its children. Advance each affected
		# folio's optimistic-lock timestamp in the same transaction as the repair.
		folios = sorted({candidate["folio"] for candidate in candidates})
		frappe.db.sql(
			"""UPDATE `tabFolio` SET modified = GREATEST(%s, COALESCE(modified + INTERVAL 1 MICROSECOND, %s))
			   WHERE name IN %s""",
			(modified, modified, tuple(folios)),
		)
		for name in folios:
			frappe.clear_document_cache("Folio", name)

	return {
		"candidates": candidates,
		"candidate_count": len(candidates),
		"updated": 0 if dry_run else len(candidates),
		"skipped": skipped,
	}
