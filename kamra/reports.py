"""MIS reporting — the manager's flash and the trend behind it.

Everything is computed from folios (posted money) and reservations
(occupancy), never estimated: the same numbers the GST invoice and the
cash drawer reconcile to.
"""

import json

import frappe
from frappe.utils import add_days, getdate, nowdate

from kamra.authz import require_roles
from kamra.folio import STANDS_ON_ITS_DATE


def _out_of_order(property: str, date: str, open_date: bool) -> int:
	"""Rooms not for sale on date: Out of Order now for the open business
	date (as dashboards._sellable), else under an Active Maintenance block."""
	if open_date:
		return frappe.db.count("Room", {
			"property": property, "housekeeping_status": "Out of Order"})
	return int(frappe.db.sql(
		"""
		SELECT COUNT(DISTINCT room) FROM `tabRoom Block`
		WHERE property = %(p)s AND block_status = 'Active'
		  AND reason = 'Maintenance' AND from_date <= %(d)s AND to_date > %(d)s
		""", {"p": property, "d": date})[0][0] or 0)


def _out_of_service(property: str) -> int:
	"""Informational count of rooms in Out of Service (OS). Never deducted
	from sellable inventory or RevPAR denominators."""
	return frappe.db.count("Room", {
		"property": property, "housekeeping_status": "Out of Service"})


PROJECTED_KEYS = ("projected_room_revenue", "projected_adr", "projected_revpar")


def _projected_room_revenue(property: str, date: str, total_rooms: int) -> dict:
	"""Room revenue the open business date will post, from the rooms in
	house (OPERA's daytime flash): each stay the night audit will post a
	night for - arrival <= date < departure, as folio.run_night_audit
	selects them - at the rate the audit posts (the locked nightly rate),
	or what is already posted for it. ADR and RevPAR are over those stays by
	the property's rate categories (kamra.room_statistics: OPERA leaves comp
	and house use out of ADR). The posted figures are left as they are;
	these are labelled projected."""
	from kamra.folio import _nightly_room_rate, _quoted_room_night
	from kamra.room_statistics import add_rooms, category_rules, room_figures, stay_categories
	from kamra.shares import inventory_key, nightly_share
	from kamra.localization import _minor_unit_for_currency
	from kamra.pricing import property_currency
	rows = frappe.get_all("Reservation", filters={
		"property": property, "status": "Checked In",
		"check_in_date": ("<=", date), "check_out_date": (">", date)},
		fields=["name", "room", "share_group_id", "quote_snapshot", "meal_plan", "property"],
		order_by="is_share_primary desc, check_in_date asc, name asc")
	stays = [row.name for row in rows]
	share_nights = {
		row.name: nightly_share(frappe.get_doc("Reservation", row.name), date)
		for row in rows if row.share_group_id
	}
	posted_rows = frappe.db.sql(
		"""
		SELECT fc.reservation, SUM(fc.amount), MAX(NULLIF(fc.rate_category, ''))
		FROM `tabFolio Charge` fc
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		WHERE fc.reservation IN %(r)s AND fc.charge_type = 'Room'
		  AND IFNULL(tc.txn_type, '') != 'Non-Revenue'
		  AND COALESCE(fc.stay_date, fc.posting_date) = %(d)s AND """ + STANDS_ON_ITS_DATE + """
		GROUP BY fc.reservation
		""", {"r": stays or [""], "d": date})
	posted = {n: float(v or 0) for n, v, _c in posted_rows}
	posted_cat = {n: c for n, _v, c in posted_rows if c}
	unposted = [n for n in stays if n not in posted]
	each = dict(posted)
	if unposted:
		# one read for every unposted stay's locked nights, not a get_doc each
		rates: dict = {}
		for r in frappe.get_all("Reservation Night Rate", filters={
				"parenttype": "Reservation", "parent": ("in", unposted),
				"stay_date": date}, fields=["parent", "rate"]):
			rates[r.parent] = float(r.rate or 0)
		for row in rows:
			name = row.name
			if name in posted:
				continue
			if share_nights.get(name):
				each[name] = float(share_nights[name]["rate"])
				continue
			night = _quoted_room_night(row, str(date))
			if night.get("room_net") is not None:
				each[name] = float(night["room_net"])
				if row.meal_plan or night.get("package_id") or night.get("package"):
					# Only the residual after included elements is room revenue.
					from kamra.packages import active_package_for_reservation, split_package_night
					res = frappe.get_doc("Reservation", name)
					package = active_package_for_reservation(res, date)
					if package:
						gross = (night["room_net"] + night["room_tax"]) if night.get("sold_room_gross") is not None else None
						split = split_package_night(res, package, night["room_net"], date,
						                            gst_rate=night.get("room_gst_rate", night["gst_rate"]),
						                            sold_gross=gross)
						each[name] = float(split["room_net"])
			elif name in rates:
				each[name] = rates[name]
			else:  # booked before rates were locked: priced as the audit prices it
				each[name] = _nightly_room_rate(frappe.get_doc("Reservation", name), date)
	revenue = round(sum(each.values()), _minor_unit_for_currency(property_currency(property)))
	rules = category_rules(property)
	by: dict = {}
	categories = stay_categories(rules, stays)
	counted = set()
	for row in rows:
		key = inventory_key(row)
		room = int(key not in counted)
		counted.add(key)
		night = share_nights.get(row.name)
		category = rules.of(night["category"] if night else posted_cat.get(row.name) or categories[row.name])
		add_rooms(by, category, room, each.get(row.name, 0), room)
	figures = room_figures(rules, room_revenue=revenue, rooms_sold=len(counted), by_category=by,
	                       occupancy_rooms=total_rooms)
	return {
		"projected_room_revenue": revenue,
		"projected_adr": figures["adr"],
		"projected_revpar": figures["revpar"],
	}


def _day_stats(property: str, date: str, total_rooms: int) -> dict:
	"""One date's figures (rooms, revenue, ADR, RevPAR, occupancy)."""
	return _day_parts(property, date, total_rooms)[0]


def _dashboard_outlets(property, start, end):
	from kamra.audit_report import _outlet_data
	from kamra.erp_books import erp_pos_url
	try:
		return _outlet_data(property, start, end)
	except frappe.PermissionError:
		if not erp_pos_url():
			raise
		frappe.clear_last_message()
		return {"outlets": [], "folio_source_refs": [], "provider_missing": True,
		        "outlet_warning": {"status": "Unverified", "reason": "outlet_permission_denied",
		                           "message": frappe._("Outlet figures are unavailable for your role. Figures shown are partial.")}}


def _operated_revenue(property, start, end, summary):
	from kamra import audit_report
	if summary.get("provider_missing"):
		return None
	banquet = audit_report._banquets(property, start, end)["total"]
	f = audit_report._folio(property, start, end, exclude_source_refs=summary["folio_source_refs"])
	fnb = sum(o["total"] for o in summary["outlets"] if o["usali_department"] == "Food & Beverage") + f["food"] + f["beverage"] + f["meal_plan_minibar"]
	other = f["other"] + banquet
	other += sum(o["total"] for o in summary["outlets"] if o["usali_department"] != "Food & Beverage")
	return fnb, other, f["allowances"]


def _day_folio_revenue(property, date):
	row = frappe.db.sql(
		"""
		SELECT
		  COALESCE(SUM(CASE WHEN fc.charge_type IN ('Food & Beverage',
		        'Meal Plan', 'Minibar') THEN fc.amount ELSE 0 END), 0)
		        AS fnb_revenue,
		  COALESCE(SUM(CASE WHEN fc.charge_type NOT IN ('Room', 'Rate Adjustment',
		        'Food & Beverage', 'Meal Plan', 'Minibar', 'Discount',
		        'Opening Balance', 'Allowance', 'Outlet Tip', 'Room Levy')
		        THEN fc.amount ELSE 0 END), 0) AS other_revenue,
		  -- a credit to the guest, not a revenue stream: its own figure
		  COALESCE(SUM(CASE WHEN fc.charge_type = 'Allowance'
		        THEN fc.amount ELSE 0 END), 0) AS allowances
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		WHERE IFNULL(tc.txn_type, '') != 'Non-Revenue' AND f.property = %(p)s AND fc.posting_date = %(d)s
		""",
		{"p": property, "d": date}, as_dict=True)[0]
	fnb = float(row.fnb_revenue or 0)
	other = float(row.other_revenue or 0)
	allowances = float(row.allowances or 0)
	return fnb, other, allowances


def _day_parts(property: str, date: str, total_rooms: int, outlet_data=None) -> tuple[dict, dict]:
	"""_day_stats and the date's rooms by rate category, which _sum_days
	totals for a span."""
	from kamra.room_statistics import (
		category_rules,
		counted_occupied,
		in_house_by_category,
		occupied_by_category,
		posted_rooms,
		room_figures,
		with_occupied,
	)
	rules = category_rules(property)
	summary = outlet_data if outlet_data is not None else _dashboard_outlets(property, date, date)
	rooms = posted_rooms(property, date, date, rules, exclude_source_refs=summary["folio_source_refs"])
	bridged = _operated_revenue(property, date, date, summary)
	if bridged is None:
		fnb, other, allowances = _day_folio_revenue(property, date)
	else:
		fnb, other, allowances = bridged
	sold = rooms["rooms_sold"]
	rev = rooms["room_revenue"]
	total_rev = rev + fnb + other + allowances
	# guests (pax) in-house that night — the denominator for RevPAX
	pax = int(frappe.db.sql(
		"""
		SELECT COALESCE(SUM(adults + IFNULL(children, 0)), 0)
		FROM `tabReservation`
		WHERE property = %(p)s AND status IN ('Checked In', 'Checked Out')
		  AND check_in_date <= %(d)s AND check_out_date > %(d)s
		""",
		{"p": property, "d": date})[0][0] or 0)
	# occupancy as OPERA's manager report counts it: rooms occupied over
	# rooms not out of order. Room nights post at night audit, so until the
	# audit closes the date the rooms occupied are the rooms in house.
	from kamra.business_date import get_business_date
	in_house = getdate(date) >= getdate(get_business_date(property))
	occupied = sold
	by = rooms["by_category"]
	if in_house:
		house = in_house_by_category(rules, property, date)
		occupied = sum(house.values())
		by = with_occupied(by, house)
	available = max(total_rooms - _out_of_order(property, date, in_house), 0)
	projected = _projected_room_revenue(property, date, total_rooms) \
		if in_house else {}
	figures = room_figures(rules, room_revenue=rev, rooms_sold=sold, by_category=by,
	                       rooms_occupied=occupied, occupancy_rooms=available)
	return ({
		**projected,
		"outlet_warning": summary.get("outlet_warning"),
		"date": str(date),
		"rooms_sold": sold,
		# the rooms the occupancy counts (a category left out of it is not)
		"rooms_occupied": counted_occupied(rules, occupied, occupied_by_category(by)),
		"available_rooms": available,
		"occupancy_basis": "in_house" if in_house else "posted",
		"pax": pax,
		"room_revenue": rev,
		"fnb_revenue": fnb,
		"other_revenue": other,
		"allowances": allowances,
		"total_revenue": total_rev,
		# rooms_by_category, occupancy_pct, adr, revpar
		**figures,
		# RevPAX — total guest spend (room + all ancillary) per in-house guest.
		# Captures the F&B / experiences / upgrades revenue that RevPAR misses.
		"revpax": round(total_rev / pax, 0) if pax else 0,
		"trevpar": total_rev / available if available else 0,
	}, by)


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin")
def void_allowance_report(
	property: str,
	from_date: str | None = None,
	to_date: str | None = None,
):
	"""Audit trail of every void, allowance (with the manager who approved
	it, when one had to) and invoice cancellation on a property, plus
	allowances a manager rejected: who reversed what, when, and why. The compliance answer to
	"show me every write-off" - read straight from the action log, so it
	cannot drift from what actually happened."""
	from kamra.crs import assert_property_access

	assert_property_access(property)
	filters = [
		["property", "=", property],
		[
			"action_type",
			"in",
			["void_charge", "post_allowance", "allowance_rejected",
			 "cancel_invoice", "pos_void_item", "pos_cancel_order"],
		],
	]
	if from_date:
		filters.append(["creation", ">=", from_date])
	if to_date:
		filters.append(["creation", "<=", f"{to_date} 23:59:59"])
	rows = frappe.get_all(
		"Agent Action Log",
		filters=filters,
		fields=["creation", "actor", "action_type", "reference_doctype",
		        "reference_name", "rationale", "approver", "after_snapshot"],
		order_by="creation desc",
		limit_page_length=0,
	)
	label = {
		"void_charge": "Void",
		"post_allowance": "Allowance",
		# asked for, refused by a manager: kept so the trail shows both
		"allowance_rejected": "Allowance rejected",
		"cancel_invoice": "Invoice cancelled",
		# restaurant bills: a voided line, or a whole bill cancelled
		"pos_void_item": "POS void",
		"pos_cancel_order": "POS bill cancelled",
	}
	pos = {"pos_void_item", "pos_cancel_order"}

	def serial(r):
		# the allowance voucher number (kamra.api.allowance_voucher)
		if r.action_type != "post_allowance" or not r.after_snapshot:
			return None
		try:
			return (json.loads(r.after_snapshot) or {}).get("serial")
		except ValueError:
			return None

	return [
		{
			"when": str(r.creation),
			"actor": r.actor,
			"action": label.get(r.action_type, r.action_type),
			# a folio, or the POS bill for the restaurant rows
			"folio": None if r.action_type in pos else r.reference_name,
			"pos_order": r.reference_name if r.action_type in pos else None,
			"approver": r.approver,
			"serial": serial(r),
			"detail": r.rationale,
		}
		for r in rows
	]


def movement_counts(property: str, start: str, date: str) -> dict:
	"""Arrivals, departures, no-shows over start..date, and who is in house."""
	from kamra.movements import departure_counts

	def count(field, statuses):
		return frappe.db.count("Reservation", {
			"property": property, field: ("between", [start, date]),
			"status": ("in", statuses)})

	return {
		"arrivals": count("check_in_date", ["Confirmed", "Checked In"]),
		**departure_counts(property, start, date),
		"departures_basis": "planned", "checked_out_basis": "actual",
		"in_house": frappe.db.count("Reservation", {
			"property": property, "status": "Checked In"}),
		"no_shows": count("check_in_date", ["No Show"]),
	}


def _collection_summary(property, start, end, outlet_data=None):
	from kamra.ledger import _currency_places, _round_currency

	summary = outlet_data if outlet_data is not None else _dashboard_outlets(property, start, end)
	desk = frappe.db.sql("""
		SELECT fp.mode, COUNT(*) AS txns, SUM(fp.amount) AS amount,
		       IF(IFNULL(fp.transfer_group_key, '') != '', 1, 0) AS internal_transfer
		FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
		WHERE f.property=%(p)s AND fp.posting_date BETWEEN %(s)s AND %(e)s
		GROUP BY fp.mode, internal_transfer""", {"p": property, "s": start, "e": end}, as_dict=True)
	places = _currency_places(property)
	modes, transfers = {}, []
	def add(row, source):
		slot = modes.setdefault(row["mode"], {"mode": row["mode"], "txns": 0, "front_desk": 0., "outlets": 0.})
		slot[source] += float(row["amount"])
		slot["txns"] += row["txns"]

	from kamra.masters import payment_tender_type
	credit_modes = {mode for mode in {r.mode for r in desk}
	                if payment_tender_type(mode, property) == "Company Credit"}
	for row in desk:
		if row.internal_transfer or row.mode in credit_modes:
			transfers.append({**row, "is_direct_bill": row.mode in credit_modes})
		else:
			add(row, "front_desk")
	for row in summary.get("payments_by_mode", []):
		if row["is_room_charge"] or row["is_direct_bill"]:
			transfers.append(row)
		else:
			add(row, "outlets")
	for row in modes.values():
		row["total"] = _round_currency(row["front_desk"] + row["outlets"], places)
	return {"date": start, "outlet_warning": summary.get("outlet_warning"), "modes": sorted(modes.values(), key=lambda r: -r["total"]),
	        "transfers": transfers, "source": "folio_and_outlets",
	        "grand_total": _round_currency(sum(r["total"] for r in modes.values()), places)}


@frappe.whitelist()
@require_roles("Finance", "Revenue Manager", "Night Auditor", "Kamra Agent")
def manager_flash(property: str, date: str | None = None,
                  from_date: str | None = None):
	"""The daily flash: performance for the requested date, month to date,
	movement, collections by mode, and the 7-day outlook. With from_date,
	the day figures, trend, movement and collections cover from_date..date."""
	from kamra.business_date import report_range_end
	from kamra.movements import report_dates
	from kamra.room_statistics import (
		booked_by_night,
		category_rules,
		counted_occupied,
		occupancy_pct,
	)
	dates = report_dates(property, date)
	date = dates["report_date"]
	start = from_date or date
	report_range_end(start, date)
	total_rooms = frappe.db.count("Room", {"property": property}) or 0
	sellable = max(total_rooms - _out_of_order(property, date, True), 0)

	month_start = getdate(date).replace(day=1)
	from kamra.erp_books import erp_pos_url
	summaries = {}
	daily_basis = None
	if erp_pos_url():
		# Report each distinct span once. Source refs from the longest span
		# also deduplicate its constituent room/folio posting days.
		for lower in dict.fromkeys((str(month_start), str(start), str(date))):
			summaries[lower] = _dashboard_outlets(property, lower, date)
		daily_basis = {**summaries[min(summaries)], "outlets": []}
	month, month_by = _days(property, month_start, getdate(date), total_rooms, daily_basis)
	offset = (getdate(start) - month_start).days
	if offset >= 0:
		days, days_by = month[offset:], month_by[offset:]
	else:
		earlier, earlier_by = _days(property, getdate(start), getdate(add_days(month_start, -1)), total_rooms, daily_basis)
		days, days_by = earlier + month, earlier_by + month_by

	movement = movement_counts(property, start, date)

	collections = _collection_summary(property, start, date, summaries.get(str(start)))
	def period(rows, categories, lower):
		stats = dict(rows[0]) if len(rows) == 1 else _sum_days(property, rows, categories, total_rooms)
		for outlet in summaries.get(str(lower), {}).get("outlets", []):
			key = "fnb_revenue" if outlet["usali_department"] == "Food & Beverage" else "other_revenue"
			stats[key] += outlet["total"]
			stats["total_revenue"] += outlet["total"]
		stats["trevpar"] = stats["total_revenue"] / stats["available_rooms"] if stats["available_rooms"] else 0
		stats["revpax"] = round(stats["total_revenue"] / stats["pax"]) if stats["pax"] else 0
		return stats

	today = period(days, days_by, start)
	mtd = period(month, month_by, month_start)
	trend = days if len(days) > 1 else month[-14:]
	if summaries and summaries[min(summaries)]["outlets"]:
		# The range contract has no per-date breakdown. Historical daily
		# totals cannot be inferred by spreading MTD sales across days.
		unknown = dict.fromkeys(("fnb_revenue", "other_revenue", "total_revenue", "trevpar", "revpax"))
		trend = [{**row, **unknown} for row in trend[:-1]] + [period(days[-1:], days_by[-1:], date)]

	# the next 7 nights on the books, occupancy by the property's rate
	# categories (kamra.room_statistics)
	rules = category_rules(property)
	nights = booked_by_night(rules, property, add_days(date, 1), add_days(date, 8),
	                         ("Confirmed", "Checked In"))
	outlook = []
	for i in range(1, 8):
		od = str(getdate(add_days(date, i)))
		by = nights.get(od) or {}
		booked = sum(by.values())
		outlook.append({
			"date": od, "booked": booked,
			"occupancy_pct": occupancy_pct(counted_occupied(rules, booked, by), sellable),
		})

	return {
		**dates, "outlet_warning": collections.get("outlet_warning"), "from_date": str(start), "total_rooms": total_rooms,
		"sellable": sellable,
		"os_rooms": _out_of_service(property),
		"available_rooms": days[-1]["available_rooms"],
		"today": today, "mtd": mtd, "movement": movement,
		"collections": collections,
		"trend": trend,
		"outlook": outlook,
	}


def _days(property: str, d, end, total_rooms: int, outlet_data=None) -> tuple[list[dict], list[dict]]:
	"""Each date's stats from d to end, and each date's rooms by rate
	category (for _sum_days)."""
	out, by = [], []
	while d <= end:
		stats, cats = _day_parts(property, str(d), total_rooms, outlet_data)
		out.append(stats)
		by.append(cats)
		d = getdate(add_days(d, 1))
	return out, by


def _sum_days(property: str, days: list[dict], by_category: list[dict],
              total_rooms: int) -> dict:
	"""Several days' stats as one: totals, with rates over the whole span."""
	from kamra.room_statistics import (
		category_rules,
		occupied_by_category,
		room_figures,
		sum_categories,
	)
	tot = {k: sum(d[k] for d in days) for k in
	       ("rooms_sold", "rooms_occupied", "available_rooms", "pax", "room_revenue",
	        "fnb_revenue", "other_revenue", "total_revenue")}
	by = sum_categories(by_category)
	# every room occupied, each day's rooms_occupied being the counted ones
	figures = room_figures(category_rules(property), room_revenue=tot["room_revenue"],
	                       rooms_sold=tot["rooms_sold"], by_category=by,
	                       rooms_occupied=sum(occupied_by_category(by).values()),
	                       occupancy_rooms=tot["available_rooms"])
	return {**tot,
	        "occupancy_basis": "in_house" if any(
	            d["occupancy_basis"] == "in_house" for d in days) else "posted",
	        **figures,
	        "revpax": round(tot["total_revenue"] / tot["pax"], 0) if tot["pax"] else 0,
	        "trevpar": tot["total_revenue"] / tot["available_rooms"] if tot["available_rooms"] else 0,
	        "allowances": sum(d["allowances"] for d in days)}


def range_stats(property: str, start, end, total_rooms: int) -> dict:
	"""start..end as one span in a single query: the totals _sum_days(_days())
	would give (a room sold is one reservation on one posting date), without
	a query per day - year to date is a year of days."""
	from kamra.room_statistics import category_rules, posted_rooms, room_figures
	rules = category_rules(property)
	summary = _dashboard_outlets(property, start, end)
	rooms = posted_rooms(property, start, end, rules, exclude_source_refs=summary["folio_source_refs"])
	bridged = _operated_revenue(property, start, end, summary)
	if bridged is None:
		row = frappe.db.sql(
			"""
			SELECT
			  COALESCE(SUM(CASE WHEN fc.charge_type NOT IN ('Discount', 'Opening Balance', 'Outlet Tip', 'Room Levy')
			        THEN fc.amount ELSE 0 END), 0) AS total_revenue
			FROM `tabFolio Charge` fc
			JOIN `tabFolio` f ON fc.parent = f.name
			LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
			WHERE IFNULL(tc.txn_type, '') != 'Non-Revenue' AND f.property = %(p)s AND fc.posting_date BETWEEN %(s)s AND %(e)s
			""",
			{"p": property, "s": str(start), "e": str(end)}, as_dict=True)[0]
		total_revenue = float(row.total_revenue or 0)
	else:
		total_revenue = rooms["room_revenue"] + sum(bridged)
	# Comparison callers choose their inventory basis, including a precomputed
	# sellable count for forward comparisons. Do not remove blocked rooms twice.
	n = total_rooms * ((getdate(end) - getdate(start)).days + 1)
	return {"outlet_warning": summary.get("outlet_warning"),
	        "rooms_sold": rooms["rooms_sold"], "room_revenue": rooms["room_revenue"],
	        "total_revenue": total_revenue,
	        **room_figures(rules, room_revenue=rooms["room_revenue"],
	                       rooms_sold=rooms["rooms_sold"], by_category=rooms["by_category"],
	                       occupancy_rooms=n)}


def _month_bounds(period: str):
	"""'2026-07' -> (first day, first day of next month, days in month)."""
	from datetime import datetime

	from frappe.utils import add_days, date_diff, get_first_day, get_last_day

	start = get_first_day(datetime.strptime(period + "-01", "%Y-%m-%d"))
	last = get_last_day(start)
	nxt = add_days(last, 1)
	return str(start), str(nxt), date_diff(nxt, start)


@frappe.whitelist()
@require_roles("Finance", "Revenue Manager", "Kamra Agent")
def budget_vs_actual(property: str, period: str | None = None):
	"""Monthly target vs actual: room revenue, occupancy %, ADR, RevPAR - with
	variance. period is 'YYYY-MM' (defaults to the current month).

	"Actual" is posted money: Room charges on folios, dated inside the month.
	A room night reaches a folio when End of Day (night audit) posts it, so a
	stay in-house tonight counts once its night is audited - not before.
	Occupancy and RevPAR divide by the room nights elapsed so far (to the
	business date), not the whole month, so a month-to-date figure compares
	with a monthly occupancy target. `on_books_nights` / `unposted_nights`
	say how many sold nights in the same window are still waiting for End
	of Day, so a zero is explained rather than mysterious."""
	from frappe.utils import date_diff

	period = period or nowdate()[:7]
	start, nxt, days = _month_bounds(period)
	total_rooms = frappe.db.count("Room", {"property": property}) or 0

	# the nights that have happened: up to the business date (the night
	# being audited next), else through today
	business = frappe.db.get_value("Property", property, "business_date") \
		if frappe.db.has_column("Property", "business_date") else None
	upto = str(getdate(business)) if business else str(add_days(nowdate(), 1))
	window_end = min(max(upto, start), nxt)
	elapsed = date_diff(window_end, start)
	room_nights = total_rooms * elapsed

	from kamra.room_statistics import category_rules, posted_rooms, room_figures
	rules = category_rules(property)
	rooms = posted_rooms(property, start, add_days(nxt, -1), rules)
	agg = frappe.db.sql(
		"""
		SELECT
		  MAX(CASE WHEN fc.charge_type='Room' AND """ + STANDS_ON_ITS_DATE + """
		      THEN COALESCE(fc.stay_date, fc.posting_date) END) AS posted_through
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent=f.name
		WHERE f.property=%(p)s AND COALESCE(fc.stay_date, fc.posting_date)>=%(s)s AND COALESCE(fc.stay_date, fc.posting_date)<%(n)s
		""",
		{"p": property, "s": start, "n": nxt}, as_dict=True)[0]
	sold = rooms["rooms_sold"]
	room_rev = rooms["room_revenue"]
	# sold nights in the same elapsed window, whether posted yet or not -
	# and, stay by stay, how many of them End of Day hasn't posted. Per stay,
	# not house totals: a no-show or cancellation fee posts a Room charge for
	# a stay that isn't on the books, and must not hide another stay's gap.
	stays = frappe.db.sql(
		"""
		SELECT name, DATEDIFF(LEAST(check_out_date, %(e)s),
		                      GREATEST(check_in_date, %(s)s)) AS nights
		FROM `tabReservation`
		WHERE property=%(p)s
		  AND status IN ('Confirmed', 'Checked In', 'Checked Out')
		  AND check_in_date < %(e)s AND check_out_date > %(s)s
		""",
		{"p": property, "s": start, "e": window_end}, as_dict=True)
	on_books = sum(int(r.nights or 0) for r in stays)
	posted_by_stay = dict(frappe.db.sql(
		"""
		SELECT COALESCE(fc.reservation, f.reservation) AS res,
		       COUNT(DISTINCT COALESCE(fc.stay_date, fc.posting_date))
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent=f.name
		WHERE f.property=%(p)s AND fc.charge_type='Room'
		  AND """ + STANDS_ON_ITS_DATE + """
		  AND COALESCE(fc.stay_date, fc.posting_date)>=%(s)s AND COALESCE(fc.stay_date, fc.posting_date)<%(e)s
		GROUP BY res
		""",
		{"p": property, "s": start, "e": window_end})) if stays else {}
	unposted = sum(max(0, int(r.nights or 0) - int(posted_by_stay.get(r.name) or 0))
	               for r in stays)

	figures = room_figures(rules, room_revenue=room_rev, rooms_sold=sold,
	                       by_category=rooms["by_category"], occupancy_rooms=room_nights)
	actual = {
		"room_revenue": round(room_rev, 0),
		"occupancy_pct": figures["occupancy_pct"],
		"adr": figures["adr"],
		"revpar": figures["revpar"],
	}
	b = frappe.db.get_value(
		"Revenue Budget", {"property": property, "period": period},
		["name", "room_revenue_target", "occupancy_target", "adr_target",
		 "revpar_target"], as_dict=True) or {}
	target = {
		"room_revenue": float(b.get("room_revenue_target") or 0),
		"occupancy_pct": float(b.get("occupancy_target") or 0),
		"adr": float(b.get("adr_target") or 0),
		"revpar": float(b.get("revpar_target") or 0),
	}
	rows = []
	for key, label in [("room_revenue", "Room Revenue"),
	                   ("occupancy_pct", "Occupancy %"),
	                   ("adr", "ADR / ARR"), ("revpar", "RevPAR")]:
		a, t = actual[key], target[key]
		rows.append({
			"metric": label, "key": key, "actual": a, "target": t,
			"variance": round(a - t, 1),
			"attainment": round(100 * a / t, 0) if t else None,
		})
	return {"period": period, "days_elapsed": elapsed,
	        "total_days": days, "rows": rows, "has_budget": bool(b),
	        "basis": "posted",
	        "posted_nights": sold,
	        "posted_through": str(agg.posted_through) if agg.posted_through else None,
	        "on_books_nights": on_books,
	        "unposted_nights": unposted,
	        "elapsed_room_nights": room_nights}


@frappe.whitelist(methods=["POST"])
@require_roles("Revenue Manager", "Hotel Admin", "Finance")
def save_budget(property: str, period: str, room_revenue_target: float = 0,
                occupancy_target: float = 0, adr_target: float = 0,
                revpar_target: float = 0):
	name = frappe.db.get_value(
		"Revenue Budget", {"property": property, "period": period})
	doc = frappe.get_doc("Revenue Budget", name) if name \
		else frappe.new_doc("Revenue Budget")
	doc.update({
		"property": property, "period": period,
		"room_revenue_target": room_revenue_target,
		"occupancy_target": occupancy_target,
		"adr_target": adr_target, "revpar_target": revpar_target,
	})
	doc.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


@frappe.whitelist()
@require_roles("Finance", "Revenue Manager", "Kamra Agent")
def contribution(property: str, from_date: str, to_date: str,
                 by: str = "source"):
	"""Who brings the business: revenue + room nights + share + the
	commission paid for it (travel agent or OTA), grouped by booking source,
	company, travel agent or OTA channel.
	by = source | company | travel_agent | channel."""
	col = {"source": "r.source", "company": "r.company",
	       "travel_agent": "r.travel_agent",
	       "channel": "r.channel"}.get(by, "r.source")
	rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; interpolated text is a constant or whitelisted identifier, not user input
		f"""
		SELECT COALESCE({col}, 'Direct') AS label,
		       COUNT(*) AS bookings,
		       COALESCE(SUM(r.nights),0) AS room_nights,
		       COALESCE(SUM(r.amount_after_tax),0) AS revenue,
		       COALESCE(SUM(r.commission_amount),0) AS commission
		FROM `tabReservation` r
		WHERE r.property=%(p)s
		  AND r.status IN ('Confirmed','Checked In','Checked Out')
		  AND r.check_in_date>=%(f)s AND r.check_in_date<=%(t)s
		GROUP BY label
		ORDER BY revenue DESC
		""",
		{"p": property, "f": from_date, "t": to_date}, as_dict=True)
	total = sum(float(x.revenue or 0) for x in rows) or 1
	for x in rows:
		x["revenue"] = round(float(x.revenue or 0), 0)
		x["commission"] = round(float(x.commission or 0), 0)
		x["share"] = round(100 * x["revenue"] / total, 1)
	return {"by": by, "total": round(total, 0), "rows": rows}


@frappe.whitelist()
@require_roles("Front Desk", "Hotel Admin", "Kamra Agent")
def sla_report(property: str, from_date: str, to_date: str):
	"""Operations SLA health from Service Tickets over a window: overall
	resolution and breach rates, a breakdown by category and by priority,
	and the currently-overdue queue aged by how long it's past its due time.

	Time-to-resolve is measured creation -> resolved_on; a ticket counts as
	breached if it was resolved after due_by, or is still open past due_by."""
	tickets = frappe.db.sql(
		"""
		SELECT name, subject, category, priority, status, breached,
		       creation, due_by, resolved_on, resolved_by, assigned_to_user
		FROM `tabService Ticket`
		WHERE property=%(p)s AND DATE(creation)>=%(f)s AND DATE(creation)<=%(t)s
		""",
		{"p": property, "f": from_date, "t": to_date}, as_dict=True)

	from frappe.utils import get_datetime, now_datetime, time_diff_in_seconds
	now = now_datetime()

	def resolve_mins(tk):
		if tk.resolved_on:
			return time_diff_in_seconds(get_datetime(tk.resolved_on),
			                            get_datetime(tk.creation)) / 60
		return None

	def is_breached(tk):
		if tk.breached:
			return True
		if not tk.due_by:
			return False
		end = get_datetime(tk.resolved_on) if tk.resolved_on else now
		return end > get_datetime(tk.due_by)

	# a ticket is resolved when it is Resolved or Closed - one rule for the
	# headline and every breakdown. A ticket closed without passing through
	# Resolved has no resolved_on, so it counts as resolved but adds no
	# time to the averages.
	done = ("Resolved", "Closed")
	total = len(tickets)
	resolved = [t for t in tickets if t.status in done]
	breached = [t for t in tickets if is_breached(t)]
	res_mins = [m for m in (resolve_mins(t) for t in resolved) if m is not None]

	def group_by(key):
		g: dict[str, dict] = {}
		for t in tickets:
			k = t.get(key) or "Other"
			row = g.setdefault(k, {"label": k, "count": 0, "breached": 0,
			                       "resolved": 0, "mins": []})
			row["count"] += 1
			if is_breached(t):
				row["breached"] += 1
			if t.status in done:
				row["resolved"] += 1
				m = resolve_mins(t)
				if m is not None:
					row["mins"].append(m)
		out = []
		for row in g.values():
			mins = row.pop("mins")
			row["avg_resolve_mins"] = round(sum(mins) / len(mins)) if mins else None
			row["breach_pct"] = round(100 * row["breached"] / row["count"], 1) \
				if row["count"] else 0
			out.append(row)
		return sorted(out, key=lambda r: r["count"], reverse=True)

	# overdue queue: still open, past due, aged
	overdue = []
	for t in tickets:
		if t.status in ("Resolved", "Closed", "Cancelled") or not t.due_by:
			continue
		over_min = time_diff_in_seconds(now, get_datetime(t.due_by)) / 60
		if over_min <= 0:
			continue
		overdue.append({
			"name": t.name, "category": t.category, "priority": t.priority,
			"subject": t.subject, "assigned_to_user": t.assigned_to_user,
			"overdue_hours": round(over_min / 60, 1),
		})
	overdue.sort(key=lambda r: r["overdue_hours"], reverse=True)

	# who solved them, and the whole open backlog - not only this window's
	solver: dict[str, dict] = {}
	for t in resolved:
		who = t.resolved_by or ""
		row = solver.setdefault(who, {"user": who or None, "resolved": 0, "breached": 0, "mins": []})
		row["resolved"] += 1
		if is_breached(t):
			row["breached"] += 1
		m = resolve_mins(t)
		if m is not None:
			row["mins"].append(m)
	people = {u.name: u.full_name for u in frappe.get_all(
		"User", filters={"name": ["in", [k for k in solver if k]]}, fields=["name", "full_name"])} if solver else {}
	by_resolver = []
	for row in solver.values():
		mins = row.pop("mins")
		row["name"] = people.get(row["user"]) or row["user"] or "Not recorded"
		row["avg_resolve_mins"] = round(sum(mins) / len(mins)) if mins else None
		by_resolver.append(row)
	by_resolver.sort(key=lambda x: x["resolved"], reverse=True)

	open_all = frappe.db.sql(
		"""SELECT name, subject, category, priority, status, creation, due_by, assigned_to_user
		   FROM `tabService Ticket` WHERE property=%s AND status IN ('Open','In Progress')
		   ORDER BY creation ASC""", property, as_dict=True)
	buckets = [("Under 1 day", 0, 1), ("1 to 3 days", 1, 3), ("3 to 7 days", 3, 7), ("Over 7 days", 7, 10**6)]
	aging = []
	for label, lo, hi in buckets:
		n = sum(1 for t in open_all
		        if lo <= time_diff_in_seconds(now, get_datetime(t.creation)) / 86400 < hi)
		aging.append({"label": label, "count": n})
	asg = {u.name: u.full_name for u in frappe.get_all(
		"User", filters={"name": ["in", [t.assigned_to_user for t in open_all if t.assigned_to_user] or [""]]},
		fields=["name", "full_name"])}
	oldest_open = [{
		"name": t.name, "subject": t.subject, "category": t.category, "priority": t.priority,
		"status": t.status, "age_days": round(time_diff_in_seconds(now, get_datetime(t.creation)) / 86400, 1),
		"assigned_to_user": t.assigned_to_user, "assigned_to_name": asg.get(t.assigned_to_user),
	} for t in open_all[:15]]

	return {
		"from": from_date, "to": to_date,
		"total": total,
		"resolved": len(resolved),
		"open": total - len(resolved),
		"breached": len(breached),
		"breach_pct": round(100 * len(breached) / total, 1) if total else 0,
		"avg_resolve_mins": round(sum(res_mins) / len(res_mins)) if res_mins else None,
		"by_category": group_by("category"),
		"by_priority": group_by("priority"),
		"overdue": overdue,
		"by_resolver": by_resolver,
		"aging": aging,
		"oldest_open": oldest_open,
		"open_total": len(open_all),
		"unassigned_open": sum(1 for t in open_all if not t.assigned_to_user),
	}
