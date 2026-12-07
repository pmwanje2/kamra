# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import re
from collections import Counter, defaultdict
from decimal import Decimal

import frappe


def execute():
	"""Recover the scheduled posting key from the original fixed-charge writer."""
	frappe.db.sql("""
		UPDATE `tabFolio Charge` fc
		JOIN `tabReservation Fixed Charge` schedule
		  ON schedule.name = SUBSTRING_INDEX(SUBSTRING_INDEX(fc.idempotency_key, ':', -2), ':', 1)
		SET fc.fixed_charge_key = fc.idempotency_key
		WHERE fc.auto_posted = 1 AND IFNULL(fc.fixed_charge_key, '') = ''
		  AND fc.idempotency_key LIKE 'fc:%'
		  AND fc.idempotency_key = CONCAT('fc:', schedule.parent, ':', schedule.name, ':',
		      SUBSTRING_INDEX(fc.idempotency_key, ':', -1))
		  AND SUBSTRING_INDEX(fc.idempotency_key, ':', -1) REGEXP '^(arrival|departure|[0-9]{4}-[0-9]{2}-[0-9]{2})$'
	""")
	_recover_transfers()


def _transfer_edges():
	"""Ledger reversals name the source row and target window. The transfer audit closes the batch."""
	return frappe.db.sql("""
		SELECT src.source_name AS old_row, dst.source_name AS new_row, src.folio, rev.creation,
		       src.transaction_code, src.description, src.debit, src.credit, src.business_date, src.creation AS posted_at
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio Ledger Entry` src ON src.name = rev.reversal_of
		JOIN `tabFolio Ledger Entry` dst
		  ON dst.folio = SUBSTRING(rev.description, CHAR_LENGTH('TRANSFER: to ') + 1)
		 AND dst.property = src.property AND dst.ledger = src.ledger
		 AND dst.source_doctype = 'Folio Charge' AND IFNULL(dst.reversal_of, '') = ''
		 AND dst.transaction_code = src.transaction_code AND dst.description = src.description
		 AND dst.debit = src.debit AND dst.credit = src.credit AND dst.owner = rev.owner
		 AND dst.creation >= rev.creation
		JOIN `tabAgent Action Log` action ON action.name = (
		    SELECT a.name FROM `tabAgent Action Log` a
		    WHERE a.action_type IN ('transfer_charge', 'transfer_charges')
		      AND a.reference_doctype = 'Folio' AND a.reference_name = dst.folio
		      AND a.actor = rev.owner AND a.creation >= rev.creation
		    ORDER BY a.creation, a.name LIMIT 1)
		WHERE rev.source_doctype = 'Folio Charge' AND rev.ledger = 'Guest'
		  AND rev.description LIKE 'TRANSFER: to %' AND dst.creation <= action.creation
		  AND LOCATE(CONCAT(' ', src.folio, ' → ', dst.folio), action.rationale) > 0
	""", as_dict=True)


def _original_key(move, charge):
	"""Prefer the exact removed row. Where versions were disabled, require a unique posted schedule."""
	version = frappe.db.get_value("Version", {"ref_doctype": "Folio", "docname": move.folio,
		"creation": (">=", move.creation)}, "data", order_by="creation asc")
	if version:
		for field, row in frappe.parse_json(version).get("removed", []):
			if field == "charges" and row.get("name") == move.old_row:
				key = row.get("idempotency_key") or ""
				match = re.fullmatch(r"fc:(.+):([^:]+):(arrival|departure|\d{4}-\d{2}-\d{2})", key)
				if match and row.get("auto_posted") and frappe.db.exists(
					"Reservation Fixed Charge", {"name": match[2], "parent": match[1]},
				):
					return key
				return None

	return _matching_schedule_key(move, charge)


def _matching_schedule_key(move, charge):
	from kamra.fixed_charges import _matches_trigger
	from kamra.pricing import property_currency, round_rate_amount

	# The ledger has no schedule key. Equal postings on the same day cannot distinguish
	# a scheduled charge from a second charge with the same code, description and amount.
	if frappe.db.count("Folio Ledger Entry", {"folio": move.folio, "source_doctype": "Folio Charge",
		"business_date": move.business_date, "transaction_code": move.transaction_code,
		"description": move.description, "debit": move.debit, "credit": move.credit,
		"reversal_of": ("is", "not set")}) != 1:
		return None
	source = frappe.db.get_value("Folio", move.folio, ["reservation", "window_no", "property"], as_dict=True)
	if not source or not source.reservation or not charge.stay_date:
		return None
	res = frappe.get_doc("Reservation", source.reservation)
	home = property_currency(source.property)
	currency = charge.contract_currency or home
	fx = Decimal(str(charge.contract_fx_rate or 0)) if currency != home else Decimal(1)
	if fx <= 0:
		return None
	schedules = frappe.get_all("Reservation Fixed Charge", filters={"parent": res.name,
		"window_no": source.window_no or 1, "post_count": (">", 0), "charge_type": charge.charge_type,
		"transaction_code": move.transaction_code, "qty": charge.qty,
		"currency": currency, "creation": ("<=", move.posted_at)}, fields=["*"])
	keys = []
	for row in schedules:
		if row.post_count == 1 and row.last_posted_business_date != charge.posting_date:
			continue
		description = (row.description or row.charge_type).strip()
		if row.supplement:
			description += " · " + row.supplement.strip()
		# Reproduce the original writer's unit price, line amount and FX note at the booked rate.
		price = round_rate_amount(row.unit_price, 0, currency=currency)
		if round_rate_amount(price * fx, 0, currency=home) != Decimal(str(charge.rate)):
			continue
		fx_note = ""
		if currency != home:
			amount = round_rate_amount(Decimal(str(row.qty)) * price * fx, 0, currency=home)
			if amount != Decimal(str(charge.amount)):
				continue
			fx_note = f" ({currency} {price:,f} @ {fx.normalize():,f})"
		if description[:140 - len(fx_note)] + fx_note != charge.description:
			continue
		if row.frequency == "On Arrival" and charge.stay_date == res.check_in_date:
			suffix = "arrival"
		elif row.frequency == "On Departure" and charge.stay_date == res.check_out_date:
			suffix = "departure"
		elif _matches_trigger(row, res, charge.stay_date, "night_audit"):
			suffix = str(charge.stay_date)
		else:
			continue
		keys.append(f"fc:{res.name}:{row.name}:{suffix}")
	return keys[0] if len(keys) == 1 else None


def _recover_transfers():
	from kamra.fixed_charges import _charge_key_standing

	edges = _transfer_edges()
	destinations = Counter(edge.old_row for edge in edges)
	predecessors = defaultdict(list)
	for edge in edges:
		predecessors[edge.new_row].append(edge)

	recovered = defaultdict(list)
	for name in predecessors.keys() - destinations.keys():
		charge = frappe.db.get_value("Folio Charge", name, ["auto_posted", "fixed_charge_key", "stay_date",
			"charge_type", "qty", "rate", "amount", "description", "posting_date", "contract_currency", "contract_fx_rate"], as_dict=True)
		if not charge or not charge.auto_posted or charge.fixed_charge_key:
			continue
		row = name
		while row in predecessors:
			links = predecessors[row]
			if len(links) != 1 or destinations[links[0].old_row] != 1:
				break  # identical lines in a batch: never infer a posting identity by position
			move = links[0]
			row = move.old_row
		else:
			key = _original_key(move, charge)
			if key:
				recovered[key].append(name)

	for key, names in recovered.items():
		if len(names) == 1 and not _charge_key_standing(key):
			frappe.db.sql("""UPDATE `tabFolio Charge` SET fixed_charge_key = %s
				WHERE name = %s AND IFNULL(fixed_charge_key, '') = ''""", (key, names[0]))
