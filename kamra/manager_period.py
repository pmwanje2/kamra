"""Period statistics and settlement controls for the manager's report."""

import frappe
from frappe.utils import add_days, add_months, getdate

from kamra.ledger import _round_currency


def outlet_reconciliation(outlets, places):
	rows = []
	for outlet in outlets:
		# The provider already removes package coverage from gross and room overage.
		# Show the pre-coverage check and the signed deduction on separate lines.
		coverage = outlet.get("package_allowance_applied", 0)
		gross = _round_currency(outlet["gross_total"] + coverage, places)
		room = _round_currency(outlet.get("room_postings", outlet["to_rooms"]), places)
		direct = outlet.get("direct_payments", 0)
		house = outlet.get("direct_bill", 0)
		diff = _round_currency(gross - coverage - room - direct - house, places)
		rows.append({"outlet": outlet["outlet"], "gross": gross, "allowance": -coverage,
		             "direct_tenders": direct, "room_postings": room, "house_postings": house,
		             "difference": diff, "status": "Balanced" if abs(diff) <= 10 ** -places else "Out of Balance"})
	return rows


def _long_term_ooo(property, start, end):
	"""Count intersecting room nights once, merging overlapping maintenance blocks."""
	blocks = frappe.db.sql("""
		SELECT room, from_date, to_date FROM `tabRoom Block`
		WHERE property=%s AND block_status='Active' AND reason='Maintenance' AND from_date <= %s
		ORDER BY room, from_date""", (property, end))
	spans = []
	for room, lo, hi in blocks:
		if spans and spans[-1][0] == room and lo <= spans[-1][2]:
			spans[-1][2] = max(spans[-1][2], hi)
		else:
			spans.append([room, lo, hi])
	return sum(max(0, (min(hi, add_days(end, 1)) - max(lo, start)).days)
	           for _, lo, hi in spans if hi > add_months(lo, 6))


def room_summary(property, start, end, inventory, available, sold, rules, figures, trevpar):
	start, end = getdate(start), getdate(end)
	room_nights = inventory * ((end - start).days + 1)
	data = dict(room_nights=room_nights, available_usali=max(0, room_nights - _long_term_ooo(property, start, end)), available_sellable=available,
	            ooo_nights=room_nights - available, sold=sold, complimentary=0, house_use=0, adults=0,
	            children=0, no_shows=0, day_use=0, reservations_confirmed=0, reservations_unconfirmed=0,
	            walk_ins=0, trevpar=trevpar)
	for category, count in figures["rooms_by_category"].items():
		group = rules.report_groups.get(category)
		if group:
			data[group] += count
	for key in ("occupancy_pct", "revpar", "adr"):
		data[key] = figures[key]
	rows = frappe.db.sql("""
		SELECT status,
		       SUM(check_in_date BETWEEN %(s)s AND %(e)s) AS in_period,
		       SUM(is_day_use AND check_in_date >= %(s)s) AS day_use,
		       SUM(source='Walk-in' AND check_in_date >= %(s)s) AS walk_ins,
		       SUM(adults * nights) AS adults, SUM(children * nights) AS children
		FROM (SELECT status, adults, children, is_day_use, source, check_in_date,
		             GREATEST(0, DATEDIFF(LEAST(DATE_ADD(%(e)s, INTERVAL 1 DAY),
		                      COALESCE(check_out_business_date,check_out_date)),
		                      GREATEST(check_in_date,%(s)s))) AS nights
		      FROM `tabReservation` WHERE property=%(p)s AND check_in_date <= %(e)s
		      AND GREATEST(check_in_date,COALESCE(check_out_business_date,check_out_date)) >= %(s)s) stays
		GROUP BY status""", {"p": property, "s": start, "e": end}, as_dict=True)
	for row in rows:
		if row.status != "Cancelled":
			data["day_use"] += int(row.day_use or 0)
			data["walk_ins"] += int(row.walk_ins or 0)
		if row.status in ("Checked In", "Checked Out"):
			data["adults"] += int(row.adults or 0)
			data["children"] += int(row.children or 0)
		elif row.status == "Confirmed":
			data["reservations_confirmed"] += int(row.in_period)
		elif row.status == "No Show":
			data["no_shows"] += int(row.in_period)
		elif row.status != "Cancelled":
			data["reservations_unconfirmed"] += int(row.in_period)
	data["avg_guests_per_room"] = round((data["adults"] + data["children"]) / sold, 2) if sold else 0
	return data
