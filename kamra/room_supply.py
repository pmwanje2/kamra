"""Room-night inventory on the property business calendar."""

from datetime import timedelta

import frappe
from frappe.utils import add_months, getdate

from kamra.business_date import get_business_date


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


def _long_term_spans(maintenance):
	"""Exclude the whole scheduled interval once it exceeds six calendar months."""
	return [(room, lo, hi) for room, lo, hi in maintenance if hi > add_months(lo, 6)]


def _closed_counts(property_name, start, end):
	"""Read just the saved counts. A missing section is distinct from a recorded zero."""
	rows = frappe.db.sql("""
		SELECT business_date, JSON_VALUE(report_pack, '$.room_status.out_of_order'),
		       JSON_VALUE(report_pack, '$.room_status.out_of_service'),
		       JSON_VALUE(report_pack, '$.audit_report.periods[0].room_summary.ooo_nights'),
		       JSON_VALUE(report_pack, '$.audit_report.periods[0].room_summary.oos_nights'),
		       JSON_VALUE(report_pack, '$.audit_report.periods[0].room_summary.history_complete'),
		       JSON_VALUE(report_pack, '$.rebuilt_at')
		FROM `tabNight Audit Run`
		WHERE property=%s AND business_date BETWEEN %s AND %s
		  AND status IN ('Completed', 'Completed with Warnings')
		ORDER BY creation""", (property_name, start, end))
	counts = {}
	for day, ooo, oos, summary_ooo, summary_oos, history_complete, rebuilt_at in rows:
		# A rebuild regenerates room_status from the board. The manager summary
		# carries the counts and provenance read before the pack was replaced.
		if rebuilt_at and history_complete is not None:
			ooo, oos = summary_ooo, summary_oos
		trusted = not rebuilt_at if history_complete is None else str(history_complete).lower() in ("1", "true")
		complete = trusted and oos is not None and (ooo is not None or summary_ooo is not None)
		counts[day] = (max(int(ooo or 0), int(summary_ooo or 0)), int(oos or 0), complete, summary_ooo is not None)
	return counts


def supply(property_name, start_date, end_date):
	"""Count physical, OOO, OOS, sellable and USALI room-nights over an inclusive range."""
	counts, _ = _period_inventory(property_name, start_date, end_date)
	return counts


def _period_inventory(property_name, start_date, end_date):
	"""Return canonical supply and inventory fields for the manager report."""
	start, end = getdate(start_date), getdate(end_date)
	if start > end:
		raise ValueError("start_date must be on or before end_date")
	open_day = getdate(get_business_date(property_name))
	rooms = frappe.db.sql("""
		SELECT name, COALESCE(inventory_from_date, DATE(creation)), housekeeping_status
		FROM `tabRoom` WHERE property=%s AND COALESCE(inventory_from_date, DATE(creation))<=%s
		""", (property_name, end))
	off_sale, maintenance = _room_block_spans(property_name, end)
	long_term = _long_term_spans(maintenance)
	one_day = timedelta(days=1)
	closed = _closed_counts(property_name, start, min(end, open_day - one_day)) if start < open_day else {}
	days = []
	available = 0
	for offset in range((end - start).days + 1):
		day = start + offset * one_day
		physical = sum(first <= day for _, first, _ in rooms)
		ooo_rooms = {room for room, lo, hi in maintenance if lo <= day < hi}
		oos = 0
		live_ooo = set()
		if day == open_day:
			live_ooo = {room for room, first, status in rooms if first <= day and status == "Out of Order"}
			oos = sum(first <= day and status == "Out of Service" for _, first, status in rooms)
		ooo_rooms.update(live_ooo)
		ooo = len(ooo_rooms)
		usali_excluded = sum(lo <= day < hi for _, lo, hi in long_term)
		complete = day >= open_day
		if day in closed:
			saved_ooo, oos, complete, has_union = closed[day]
			# Legacy snapshots carry aggregate counts. The saved manager summary
			# includes the block/live union when available.
			ooo = min(physical, max(ooo, saved_ooo))
			if not has_union and ooo_rooms and saved_ooo and ooo < physical:
				# Both sources identify outages, but their overlap is unknown.
				complete = False
		sellable = max(0, physical - ooo)
		held = {room for room, lo, hi in off_sale if lo <= day < hi} - ooo_rooms
		available += max(0, sellable - len(held))
		days.append(dict(date=day.isoformat(), physical=physical, ooo=ooo, oos=oos,
		                 sellable=sellable, usali=physical - usali_excluded,
		                 history_complete=complete))
	counts = {key: sum(row[key] for row in days) for key in ("physical", "ooo", "oos", "sellable", "usali")}
	counts.update(history_complete=all(row["history_complete"] for row in days), days=days)
	manager = {"available_sellable": available}
	# A rebuilt Day section must carry the evidence from the original audit run.
	if start == end and start in closed:
		manager.update(history_complete=counts["history_complete"], oos_nights=counts["oos"])
	return counts, manager
