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


def _before_failed_rebuild(run):
	"""Recover the preceding report_pack from this audit run's tracked changes."""
	rows = frappe.db.sql("""
		SELECT change_row.old_pack
		FROM `tabVersion` v
		JOIN JSON_TABLE(v.data, '$.changed[*]' COLUMNS(
			fieldname VARCHAR(140) PATH '$[0]', old_pack LONGTEXT PATH '$[1]'
		)) change_row
		WHERE v.ref_doctype='Night Audit Run' AND v.docname=%s AND change_row.fieldname='report_pack'
		  AND JSON_VALID(change_row.old_pack)
		  AND NOT (JSON_VALUE(change_row.old_pack, '$.rebuilt_at') IS NOT NULL
		           AND JSON_EXISTS(change_row.old_pack, '$.errors.audit_report'))
		ORDER BY v.creation DESC, v.name DESC LIMIT 1""", (run,))
	return frappe.parse_json(rows[0][0]) if rows else None


def _closed_counts(property_name, start, end):
	"""Read just the saved counts. A missing section is distinct from a recorded zero."""
	rows = frappe.db.sql("""
		SELECT name, business_date, JSON_QUERY(report_pack, '$.room_status'),
		       JSON_QUERY(report_pack, '$.audit_report.periods[0].room_summary'),
		       JSON_VALUE(report_pack, '$.rebuilt_at'), JSON_EXISTS(report_pack, '$.errors.audit_report')
		FROM `tabNight Audit Run`
		WHERE property=%s AND business_date BETWEEN %s AND %s
		  AND status IN ('Completed', 'Completed with Warnings')
		ORDER BY creation""", (property_name, start, end))
	counts = {}
	for run, day, raw_status, raw_summary, rebuilt_at, failed_report in rows:
		status = frappe.parse_json(raw_status) or {}
		summary = frappe.parse_json(raw_summary) or {}
		if rebuilt_at and failed_report:
			prior = _before_failed_rebuild(run)
			if prior:
				status = prior.get("room_status") or {}
				periods = (prior.get("audit_report") or {}).get("periods") or []
				summary = (periods[0].get("room_summary") or {}) if periods else {}
				rebuilt_at = prior.get("rebuilt_at")
		ooo, oos = status.get("out_of_order"), status.get("out_of_service")
		summary_ooo = summary.get("ooo_nights")
		history_complete = summary.get("history_complete")
		# A rebuild regenerates room_status from the board. The manager summary
		# carries the counts and provenance read before the pack was replaced.
		if rebuilt_at and history_complete is not None:
			ooo, oos = summary_ooo, summary.get("oos_nights")
		trusted = not rebuilt_at if history_complete is None else str(history_complete).lower() in ("1", "true")
		complete = trusted and oos is not None and (ooo is not None or summary_ooo is not None)
		counts[day] = (max(int(ooo or 0), int(summary_ooo or 0)), int(oos or 0), complete,
		               summary_ooo is not None, summary.get("available_sellable"))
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
		SELECT r.name, COALESCE(r.inventory_from_date, DATE(r.creation)), r.housekeeping_status,
		       IFNULL(rt.disabled, 0)
		FROM `tabRoom` r
		LEFT JOIN `tabRoom Type` rt ON rt.name = r.room_type
		WHERE r.property=%s AND COALESCE(r.inventory_from_date, DATE(r.creation))<=%s
		""", (property_name, end))
	off_sale, maintenance = _room_block_spans(property_name, end)
	long_term = _long_term_spans(maintenance)
	scheduled_on_open = {room for room, lo, hi in maintenance if lo <= open_day < hi}
	one_day = timedelta(days=1)
	closed = _closed_counts(property_name, start, min(end, open_day - one_day)) if start < open_day else {}
	days = []
	available = 0
	for offset in range((end - start).days + 1):
		day = start + offset * one_day
		active_rooms = {
			name: status
			for name, first, status, rt_disabled in rooms
			if first <= day and (day < open_day or not rt_disabled)
		}
		physical = len(active_rooms)
		ooo_rooms = {room for room, lo, hi in maintenance if lo <= day < hi and room in active_rooms}
		oos = 0
		live_ooo = set()
		if day == open_day:
			live_ooo = {room for room, status in active_rooms.items() if status == "Out of Order"}
			oos = sum(status == "Out of Service" for status in active_rooms.values())
		elif day > open_day:
			live_ooo = {
				room
				for room, status in active_rooms.items()
				if status == "Out of Order" and room not in scheduled_on_open
			}
		ooo_rooms.update(live_ooo)
		ooo = len(ooo_rooms)
		usali_excluded = sum(lo <= day < hi and room in active_rooms for room, lo, hi in long_term)
		complete = day >= open_day
		saved_available = None
		if day in closed:
			saved_ooo, oos, complete, has_union, saved_available = closed[day]
			# Legacy snapshots carry aggregate counts. The saved manager summary
			# includes the block/live union when available.
			ooo = min(physical, max(ooo, saved_ooo))
			if not has_union and ooo_rooms and saved_ooo and ooo < physical:
				# Both sources identify outages, but their overlap is unknown.
				complete = False
		sellable = max(0, physical - ooo)
		off_sale_rooms = {room for room, lo, hi in off_sale if lo <= day < hi and room in active_rooms} | ooo_rooms
		if saved_available is None:
			available += max(0, sellable - len(off_sale_rooms - ooo_rooms))
		else:
			# The close-time union includes overlaps with live-only outages whose
			# room IDs are absent from legacy maintenance history.
			available += max(0, min(int(saved_available), sellable, physical - len(off_sale_rooms)))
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
