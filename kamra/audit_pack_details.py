"""Property-scoped operational detail saved with the End of Day reports."""

import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt, getdate

from kamra.folio import STANDS_ON_ITS_DATE, project_settlement_balances


def _snapshot(value):
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			return {}
	return value if isinstance(value, dict) else {}


def _changed_value(snapshot, key, metadata):
	if key in snapshot:
		return snapshot[key]
	values = {k: v for k, v in snapshot.items() if k not in metadata}
	if len(values) == 1:
		return next(iter(values.values()))
	return values or None


def waiver_detail(row, home, codes):
	before = _snapshot(row.before_snapshot)
	after = _snapshot(row.after_snapshot)
	action, _, explanation = (row.rationale or "").partition(": ")
	code = after.get("reason_code") or before.get("reason_code")
	if not code:
		# Older logs only include the reason code as a prefix in the rationale.
		code = next((c for c in codes if explanation == c or explanation.startswith(c + " ")), None)
	reason = after.get("reason") or before.get("reason")
	if not reason:
		reason = explanation
		if code and (reason == code or reason.startswith(code + " ")):
			reason = reason[len(code):].lstrip()
	amount = after.get("amount")
	currency = after.get("currency") or home
	# In a fixed-rate booking snapshot, home_amount is the agreed price for one night.
	amount_home = amount if currency == home else after.get("amount_home")
	if amount_home is None and amount is not None and flt(after.get("fx_rate")) > 0:
		amount_home = flt(amount) * flt(after["fx_rate"])
	return {
		"user": row.actor or row.approver, "time": row.creation.strftime("%Y-%m-%d %H:%M"),
		"action": action, "reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
		"amount": amount, "currency": currency, "amount_home": amount_home,
		"reason_code": code,
		"reason": reason, "control": before.get("control"), "policy_state": before.get("policy_state"),
		"original_value": _changed_value(before, "original_value", {"control", "policy_state", "reason_code", "reason", "business_date"}),
		"overridden_value": _changed_value(after, "overridden_value",
		                                  {"amount", "currency", "amount_home", "home_amount", "fx_rate", "reason_code", "reason", "business_date"}),
	}


def fixed_rate_detail(row, places, inclusive):
	from kamra.ledger import _round_currency
	from kamra.pricing import _dec, entry_rate

	override = _snapshot(_snapshot(row.contract_tariff).get("agreed_override"))
	before = _snapshot(row.before_snapshot)
	after = _snapshot(row.after_snapshot)
	fixed = entry_rate(row.fixed_rate_home, row.gst_rate, inclusive, places)
	# Locking the net can lose half a unit at the night's precision. Gross up
	# that error on the same basis as the rate to bound the round trip.
	tolerance = 0
	if inclusive and row.gst_rate:
		half_net_unit = _dec("0.5").scaleb(-places)
		tolerance = entry_rate(half_net_unit, row.gst_rate, inclusive, places)
	# A meal-inclusive agreement records the whole quote. Include the locked meal
	# only when the recorded agreement reconciles with this particular night.
	if row.meal_amount and override.get("home_amount") is not None:
		with_meal = fixed + _dec(row.meal_amount)
		agreed = _dec(override["home_amount"])
		if abs(with_meal - agreed) <= tolerance:
			fixed = agreed
	diff = fixed - _dec(row.published_rate_home)
	variance = _round_currency(diff, places)
	if abs(_dec(variance)) <= tolerance:
		return None
	return {
		"reservation": row.reservation, "room": row.room, "guest": row.guest,
		"published_rate_home": flt(row.published_rate_home), "fixed_rate_home": float(fixed),
		"quote_currency": override.get("currency"), "quote_amount": override.get("amount"),
		"fx_rate": override.get("fx_rate"), "variance_home": variance,
		"variance_pct": round(float(100 * diff / _dec(row.published_rate_home)), 2),
		"user": override.get("set_by") or after.get("set_by") or row.actor or _("not recorded"),
		"reason_code": override.get("reason_code") or after.get("reason_code") or row.discount_reason,
		"policy_state": override.get("policy_state") or after.get("policy_state") or before.get("policy_state"),
	}


def room_status(property, bd, stats, os_rooms):
	stays = frappe.db.sql("""
		SELECT room, name, rate_plan, adults, children, check_in_date,
		       COALESCE(check_out_business_date, check_out_date) AS departure, status
		FROM `tabReservation` WHERE property=%(p)s AND status IN ('Checked In', 'Checked Out')
		AND check_in_date <= %(d)s AND COALESCE(check_out_business_date, check_out_date) >= %(d)s
		ORDER BY rate_plan, room, name""", {"p": property, "d": bd}, as_dict=True)
	rooms = defaultdict(set)
	pax = defaultdict(int)
	plans = defaultdict(lambda: {"adults": 0, "children": 0})
	occupied = set()
	for stay in stays:
		departed = stay.status == "Checked Out" and str(stay.departure) == bd
		groups = []
		if str(stay.check_in_date) == bd:
			groups.append("arrived")
		elif not departed and str(stay.departure) > bd:
			groups.append("stayover")
		if departed:
			groups.append("checked_out")
		if not departed and str(stay.departure) > bd:
			occupied.add(stay.room or stay.name)
			plan = plans[stay.rate_plan]
			for key in ("adults", "children"):
				plan[key] += stay[key] or 0
		for group in groups:
			rooms[group].add(stay.room or stay.name)
			for key in ("adults", "children"):
				pax[f"{group}_{key}"] += stay[key] or 0
	sellable = stats["available_rooms"]
	return {"total_rooms": stats["total_rooms"], "sellable": sellable, "occupied": len(occupied),
	        "vacant": max(0, sellable - len(occupied)), "out_of_service": os_rooms,
	        "out_of_order": stats["total_rooms"] - sellable,
	        **{f"{g}_rooms": len(rooms[g]) for g in ("arrived", "stayover", "checked_out")},
	        **{f"{g}_{k}": pax[f"{g}_{k}"] for g in ("arrived", "stayover", "checked_out") for k in ("adults", "children")},
	        "pax_by_rate_plan": [{"rate_plan": plan, **counts} for plan, counts in plans.items()]}


def room_charges(property, bd):
	return frappe.db.sql("""
		SELECT COALESCE(fc.stay_date,fc.posting_date) AS stay_date, GROUP_CONCAT(DISTINCT f.name) AS folio,
		       r.name AS reservation, COALESCE(NULLIF(MAX(fc.share_room),''),r.room) AS room,
		       r.guest_name, r.checked_in_by, n.base_rate AS standard_rate, n.rate AS booked_rate,
		       SUM(fc.amount) AS posted_rate, SUM(fc.gst_amount) AS tax, SUM(fc.total) AS total,
		       ROUND(100 * (SUM(fc.amount) - n.rate) / NULLIF(n.rate, 0), 2) AS variance_pct
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabReservation` r ON r.name=COALESCE(NULLIF(fc.reservation,''),f.reservation)
		  AND r.property=f.property
		LEFT JOIN `tabReservation Night Rate` n ON n.parent=r.name AND n.stay_date=COALESCE(fc.stay_date,fc.posting_date)
		WHERE f.property=%(p)s AND fc.posting_date=%(d)s AND fc.charge_type='Room'
		  AND """ + STANDS_ON_ITS_DATE + """
		GROUP BY COALESCE(r.name,f.name), COALESCE(fc.stay_date,fc.posting_date)
		ORDER BY r.room, stay_date""", {"p": property, "d": bd}, as_dict=True)


def checked_out_settlements(property, bd):
	rows = frappe.db.sql("""
		SELECT r.name AS reservation, r.room, r.guest_name, r.check_in_date AS arrival,
		       COALESCE(r.check_out_business_date,r.check_out_date) AS departure,
		       f.name, f.invoice_number, f.tax_total AS tax, f.balance, f.payments_total AS payment,
		       SUM(CASE WHEN c.charge_type IN ('Room','Rate Adjustment') THEN c.amount ELSE 0 END) AS room_revenue,
		       SUM(CASE WHEN c.charge_type IN ('Allowance','Discount') THEN c.amount ELSE 0 END) AS discount,
		       SUM(CASE WHEN c.charge_type NOT IN ('Room','Rate Adjustment','Allowance','Discount')
		                THEN c.amount ELSE 0 END) AS extras
		FROM `tabReservation` r LEFT JOIN `tabFolio` f ON f.reservation=r.name AND f.property=r.property
		  AND NOT (f.folio_type='Group' AND IFNULL(f.group_booking,'')!='')
		LEFT JOIN `tabFolio Charge` c ON c.parent=f.name
		WHERE r.status='Checked Out' AND r.property=%(p)s AND COALESCE(r.check_out_business_date,r.check_out_date)=%(d)s
		GROUP BY r.name, f.name ORDER BY r.room, f.name""", {"p": property, "d": bd}, as_dict=True)
	project_settlement_balances([r for r in rows if r.name], property)
	for row in rows:
		row["nights"] = (getdate(row.departure) - getdate(row.arrival)).days
	return rows


def cashier_breakdown(property, bd, sessions, collections):
	"""Attribute posted collections to users; retain differences from expected shift tenders."""
	from kamra.ledger import _currency_places, _round_currency
	from kamra.erp_books import erp_pos_url

	places = _currency_places(property)
	desk = frappe.db.sql("""
		SELECT posting.posted_by AS user, posting.session, fp.parent AS folio, fp.mode, fp.amount, fp.reference
		FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
		LEFT JOIN `tabFolio Ledger Entry` posting ON posting.name=(
		    SELECT le.name FROM `tabFolio Ledger Entry` le WHERE le.property=f.property
		      AND le.folio=fp.parent AND le.source_name=fp.name
		      AND le.source_doctype IN ('Folio Payment','Security Deposit Refund')
		    ORDER BY le.creation, le.name LIMIT 1)
		WHERE f.property=%s AND fp.posting_date=%s AND IFNULL(fp.transfer_group_key, '')=''
		ORDER BY fp.creation, fp.name""", (property, bd), as_dict=True)
	# Receipt references need not be unique. Consume each till posting just
	# once within the ledger-linked session, even for equal cash amounts.
	till_users = defaultdict(list)
	for session, folio, mode, amount, reference, actor in frappe.db.sql("""
		SELECT session, folio, mode, amount, reference, posted_by FROM `tabCashier Transaction`
		WHERE property=%s AND business_date=%s AND IFNULL(folio,'')!=''
		  AND IFNULL(pos_order,'')='' AND kind IN ('Payment','Refund')
		ORDER BY creation DESC, name DESC""", (property, bd)):
		till_users[(session, folio, mode, amount, reference or "")].append(actor)
	for payment in desk:
		actors = till_users[(payment.session, payment.folio, payment.mode, payment.amount, payment.reference or "")]
		if actors:
			payment.user = actors.pop()
	native = frappe.db.sql("""
		SELECT posted_by AS user, outlet, mode, SUM(amount) AS amount FROM `tabCashier Transaction`
		WHERE property=%s AND business_date=%s AND IFNULL(pos_order,'')!='' AND kind IN ('Payment','Refund')
		GROUP BY posted_by, outlet, mode""", (property, bd), as_dict=True) if not erp_pos_url() else []
	internal = {(r.get("outlet"), r["mode"]) for r in collections["transfers"] if r.get("outlet") or r.get("is_direct_bill")}
	rows = [r for r in [*desk, *native] if (r.get("outlet"), r["mode"]) not in internal]
	for shift in sessions:
		if not shift.get("source"):
			continue
		modes = shift.get("payment_modes") or [
			{"mode": label, "expected": shift[k]} for k, label in
			(("cash", "Cash"), ("card", "Card"), ("upi", "Instant payments"), ("other", "Other")) if shift[k]]
		from kamra.masters import payment_tender_type
		# Older mode rows only report a shift-level cash opening. Deduct it once.
		opening = shift["opening_float"] if shift.get("payment_modes") else 0
		for mode in modes:
			if (shift["outlet"], mode["mode"]) in internal:
				continue
			cash_mode = payment_tender_type(mode["mode"], property) == "Cash"
			float_amount = mode.get("opening_amount")
			if float_amount is None:
				float_amount = opening if cash_mode else 0
			if cash_mode:
				opening = max(0, opening - float_amount)
			rows.append({"user": shift["user"], "mode": mode["mode"], "amount": mode["expected"] - float_amount})
	users, modes = defaultdict(float), defaultdict(float)
	for row in rows:
		users[row["user"]] += flt(row["amount"])
		modes[row["mode"]] += flt(row["amount"])
	posted = {m["mode"]: m["total"] for m in collections["modes"]}
	return {
		"cashier_collections_by_mode": [
			{"mode": mode, "amount": posted.get(mode, 0), "attributed": _round_currency(modes[mode], places),
			 "difference": _round_currency(posted.get(mode, 0) - modes[mode], places)}
			for mode in sorted(posted.keys() | modes.keys())],
		"cashier_collections_by_user": [{"user": user, "amount": _round_currency(total, places)}
		                               for user, total in users.items()],
	}
