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
		             "difference": diff, "status": "Balanced" if diff == 0 else "Out of Balance"})
	return rows


def _room_block_spans(property, end):
	"""Return unions of off-sale nights and maintenance nights, clipped to room inventory."""
	blocks = frappe.db.sql("""
		SELECT b.room, GREATEST(b.from_date, COALESCE(r.inventory_from_date, DATE(r.creation))) AS start_day,
		       IF(b.block_status='Released' AND COALESCE(b.released_business_date,DATE(b.released_on))<=%s,
		          LEAST(b.to_date, COALESCE(b.released_business_date,DATE(b.released_on))), b.to_date),
		       b.reason
		FROM `tabRoom Block` b JOIN `tabRoom` r ON r.name=b.room AND r.property=b.property
		WHERE b.property=%s AND b.from_date<=%s AND b.block_status IN ('Active','Released')
		ORDER BY b.room, start_day""", (end, property, end))

	def append_span(spans, room, lo, hi):
		if spans and spans[-1][0] == room and lo <= spans[-1][2]:
			spans[-1][2] = max(spans[-1][2], hi)
		else:
			spans.append([room, lo, hi])

	off_sale, maintenance = [], []
	for room, lo, hi, reason in blocks:
		if hi is None or hi <= lo:
			continue
		append_span(off_sale, room, lo, hi)
		if reason == "Maintenance":
			append_span(maintenance, room, lo, hi)
	return off_sale, maintenance


def _excluded_nights(spans, start, end, *, long_term=False):
	"""USALI retains maintenance of up to six calendar months. Sellable excludes every blocked night."""
	stop = add_days(end, 1)
	return sum(max(0, (min(hi, stop) - max(lo, start)).days)
	           for _, lo, hi in spans if not long_term or hi > add_months(lo, 6))


# Static query fragments for the two historical cutoffs. The PMS charge
# classification only distinguishes No Show; legacy cancellations affect
# the room summary's confirmed count.
_STATUS_CHANGES = """
	SELECT changes.prior FROM JSON_TABLE(COALESCE(NULLIF(r.audit_status_history,''),'[]'),
	     '$[*]' COLUMNS(day DATE PATH '$.day',
	     prior VARCHAR(32) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.before')) changes
"""
STATUS_AT_POSTING = "COALESCE((" + _STATUS_CHANGES + """
	WHERE changes.day > COALESCE(orig.posting_date,fc.posting_date) ORDER BY changes.day LIMIT 1) COLLATE utf8mb4_unicode_ci, r.status)"""
STATUS_AT_PERIOD_END = "COALESCE((" + _STATUS_CHANGES + """
	WHERE changes.day > %(e)s ORDER BY changes.day LIMIT 1) COLLATE utf8mb4_unicode_ci,
	CASE WHEN r.status='Cancelled' AND DATE(r.cancelled_on)>%(e)s
	          AND COALESCE(JSON_UNQUOTE(JSON_EXTRACT(r.audit_status_history,'$[last].after')),'')!='Cancelled'
	     THEN 'Confirmed' ELSE r.status END)"""


def room_summary(property, start, end, inventory, rooms, rules, total, places):
	from kamra.room_statistics import room_figures
	start, end = getdate(start), getdate(end)
	sold = rooms["rooms_sold"]
	usali = inventory["available_usali"]
	figures = room_figures(rules, room_revenue=rooms["room_revenue"], rooms_sold=sold,
	                       by_category=rooms["by_category"], occupancy_rooms=usali, currency_places=places)
	data = dict(inventory, sold=sold,
	            complimentary=0, house_use=0, adults=0, children=0, no_shows=0, day_use=0,
	            reservations_confirmed=0, reservations_unconfirmed=0, walk_ins=0,
	            trevpar=_round_currency(total / usali, places) if usali else 0)
	for category, posting in rooms["by_category"].items():
		group = rules.report_groups.get(category)
		if group:
			data[group] += posting["rooms"]
	for key in ("occupancy_pct", "revpar", "adr"):
		data[key] = figures[key]
	rows = frappe.db.sql("""
		SELECT """ + STATUS_AT_PERIOD_END + """ AS status, adults, children, audit_pax_history,
		       check_in_date BETWEEN %(s)s AND %(e)s AS in_period,
		       is_day_use AND check_in_date >= %(s)s AS day_use,
		       source='Walk-in' AND check_in_date >= %(s)s AS walk_ins,
		       GREATEST(check_in_date,%(s)s) AS first_day,
		       LEAST(DATE_ADD(%(e)s, INTERVAL 1 DAY),COALESCE(check_out_business_date,check_out_date)) AS stop_day
		FROM `tabReservation` r WHERE property=%(p)s AND check_in_date <= %(e)s
		      AND (DATE(r.creation) <= %(e)s OR JSON_VALUE(r.audit_status_history,'$[0].before')='')
		      AND GREATEST(check_in_date,COALESCE(check_out_business_date,check_out_date)) >= %(s)s""",
		{"p": property, "s": start, "e": end}, as_dict=True)
	for row in rows:
		if not row.status:
			continue
		if row.status != "Cancelled":
			data["day_use"] += int(row.day_use or 0)
			data["walk_ins"] += int(row.walk_ins or 0)
		if row.status in ("Checked In", "Checked Out"):
			first, stop = getdate(row.first_day), getdate(row.stop_day)
			for event in frappe.parse_json(row.audit_pax_history) or []:
				boundary = min(stop, getdate(event["day"]))
				if boundary > first:
					nights = (boundary - first).days
					adults, children = event["before"]
					data["adults"] += int(adults or 0) * nights
					data["children"] += int(children or 0) * nights
					first = boundary
			nights = max(0, (stop - first).days)
			data["adults"] += int(row.adults or 0) * nights
			data["children"] += int(row.children or 0) * nights
		elif row.status == "Confirmed":
			data["reservations_confirmed"] += int(row.in_period)
		elif row.status == "No Show":
			data["no_shows"] += int(row.in_period)
		elif row.status != "Cancelled":
			data["reservations_unconfirmed"] += int(row.in_period)
	data["avg_guests_per_room"] = round((data["adults"] + data["children"]) / sold, 2) if sold else 0
	return data
