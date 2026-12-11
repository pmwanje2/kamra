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


def _out_of_service(property: str) -> int:
	from kamra.business_date import get_business_date
	from kamra.room_supply import supply

	day = get_business_date(property)
	return supply(property, day, day)["oos"]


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
	from kamra import net_basis
	from kamra.folio import _nightly_room_rate, _quoted_room_night
	from kamra.ledger import _round_currency
	from kamra.localization import _minor_unit_for_currency
	from kamra.pricing import property_currency
	from kamra.room_statistics import add_rooms, category_rules, room_figures, stay_categories
	from kamra.shares import inventory_key, nightly_share
	b = net_basis.for_property(property)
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
		SELECT fc.reservation, SUM(""" + b.net + """), MAX(NULLIF(fc.rate_category, ''))
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		""" + b.joins + """
		WHERE fc.reservation IN %(r)s AND fc.charge_type = 'Room'
		  AND IFNULL(tc.txn_type, '') != 'Non-Revenue'
		  AND COALESCE(fc.stay_date, fc.posting_date) = %(d)s AND """ + STANDS_ON_ITS_DATE + """
		GROUP BY fc.reservation
		""", {"r": stays or [""], "d": date, **b.params})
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
			else:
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
			if b.mode == net_basis.BRIDGE_INCLUSIVE and b.rate:
				each[name] = each[name] * (100.0 / (100.0 + b.rate))
	places = _minor_unit_for_currency(property_currency(property))
	revenue = (
		round(sum(each.values()), places)
		if b.mode == net_basis.STANDALONE
		else _round_currency(sum(each.values()), places)
	)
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
	                       occupancy_rooms=total_rooms, currency_places=places)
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
	return _outlet_data(property, start, end)


def _stats(property, lower, upper, *, id="day", outlet_data=None):
	from kamra.kpi import period
	from kamra.ledger import _currency_places, _round_currency

	details = {}
	p = period(property, lower, upper, id=id, outlet_data=outlet_data, details=details)
	r = p["rooms"]
	places = _currency_places(property)
	pax = frappe.db.sql(
		"""
		SELECT COALESCE(SUM((adults + IFNULL(children,0)) *
			DATEDIFF(LEAST(check_out_date, DATE_ADD(%(e)s, INTERVAL 1 DAY)),
			         GREATEST(check_in_date, %(s)s))),0)
		FROM `tabReservation` WHERE property=%(p)s AND status IN ('Checked In', 'Checked Out')
		AND check_in_date <= %(e)s AND check_out_date > %(s)s""",
		{"p": property, "s": lower, "e": upper},
	)[0][0]
	departments = {row["key"]: row["net"] for row in p["departments"]}
	stats = {
		"date": str(upper),
		"rooms_sold": r["sold"],
		"rooms_occupied": r["occupied"],
		"available_rooms": p["supply"]["sellable"],
		"occupancy_basis": "in_house" if p["status"] == "open" else "posted",
		"pax": int(pax),
		"revpax": _round_currency(p["total_revenue"] / int(pax), places) if pax else 0,
		"room_revenue": r["earned"],
		"fnb_revenue": departments["fnb"],
		"other_revenue": departments["other"] + departments["banquets"],
		"allowances": sum(p["allowances"].values()),
		"total_revenue": p["total_revenue"],
		"trevpar": p["trevpar"],
		"outlet_warning": details["outlet_warning"],
		"rooms_by_category": details["rooms_by_category"],
		**{k: r[k] for k in ("occupancy_pct", "adr", "revpar")},
		**(p["projected"] or {}),
	}
	return p, stats, details


def _day_parts(property: str, date: str, total_rooms: int, outlet_data=None) -> tuple[dict, dict]:
	_, stats, details = _stats(property, date, date, outlet_data=outlet_data)
	return stats, details["by_category"]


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

	from kamra.masters import payment_tender_types
	tenders = payment_tender_types(property, include_disabled=True) if desk else {}
	credit_modes = {mode for mode, tender in tenders.items() if tender == "Company Credit"}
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
def manager_flash(property: str, date: str | None = None, from_date: str | None = None):
	"""The daily flash: performance for the requested date, month to date,
	movement, collections by mode, and the 7-day outlook. With from_date,
	the day figures, trend, movement and collections cover from_date..date."""
	from kamra.business_date import report_range_end
	from kamra.movements import report_dates
	from kamra.room_statistics import forecast_nights

	dates = report_dates(property, date)
	date = dates["report_date"]
	start = from_date or date
	report_range_end(start, date)
	from kamra import kpi

	month_start = getdate(date).replace(day=1)
	# The default flash crosses month boundaries. An explicit selection keeps
	# its own daily series; older bridges support up to 31 daily reads per span.
	first = getdate(from_date or add_days(date, -13))
	end = getdate(date)
	trend = []
	while first <= end:
		last = min(getdate(add_days(first, 30)), end)
		span = kpi.sales(property, first, last, by_date=True)
		for day in span["by_date"]:
			key = day["date"]
			# Some providers attach posting lineage to the range only. References
			# are unique and the folio query still selects this service day.
			lineage = list(dict.fromkeys((*span["postings"], *day["postings"])))
			p, stats, details = _stats(property, key, key, outlet_data={**day, "postings": lineage})
			if not day["available"]:
				stats.update(
					dict.fromkeys(("fnb_revenue", "other_revenue", "total_revenue", "trevpar", "revpax"))
				)
				stats["reason"] = day["reason"]
			trend.append(stats)
		first = getdate(add_days(last, 1))
	day_period, day_stats, day_details = p, stats, details
	if str(start) == str(date) and span["by_date"][-1]["available"]:
		today_period, today, info = day_period, day_stats, day_details
	else:
		today_period, today, info = _stats(property, start, date)
	if str(month_start) == str(start):
		mtd_period, mtd = {**today_period, "id": "mtd"}, today
	else:
		mtd_period, mtd, _ = _stats(property, month_start, date, id="mtd")
	total_rooms = day_period["supply"]["physical"]
	sellable = day_period["supply"]["sellable"]
	movement = movement_counts(property, start, date)
	receipts = info["receipts"]
	collections = {
		**receipts,
		"transfers": info["transfer_details"],
		"date": str(start),
		"source": "folio_and_outlets",
		"grand_total": receipts["total"],
		"outlet_warning": info["outlet_warning"],
	}

	# the next 7 nights on the books: same canonical forecast_nights as Dashboard and Tape Chart
	outlook = [
		{
			"date": row["date"],
			"booked": row["sold"],
			"sellable": row["sellable"],
			"occupancy_pct": row["occupancy_pct"],
			"day_use_rooms": row["day_use_rooms"],
		}
		for row in forecast_nights(property, add_days(date, 1), 7)
	]

	return {
		**dates,
		"outlet_warning": collections.get("outlet_warning"),
		"from_date": str(start),
		"total_rooms": total_rooms,
		"sellable": sellable,
		"os_rooms": day_period["supply"]["oos"],
		"periods": {"today": today_period, "mtd": mtd_period},
		"available_rooms": sellable,
		"today": today,
		"mtd": mtd,
		"movement": movement,
		"collections": collections,
		"trend": trend,
		"outlook": outlook,
	}


def range_stats(property: str, start, end, total_rooms: int) -> dict:
	p, stats, _ = _stats(property, start, end)
	return {**stats, "period": p}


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

	# the nights that have happened: up to the business date (the night
	# being audited next), else through today
	from kamra.business_date import get_business_date
	from kamra.kpi import period as period_kpis

	window_end = min(max(get_business_date(property), start), nxt)
	elapsed = date_diff(window_end, start)
	p = period_kpis(property, start, add_days(window_end, -1), id="mtd") if elapsed else None
	room_nights = p["supply"]["sellable"] if p else 0
	agg = frappe.db.sql(
		"""
		SELECT
		  MAX(CASE WHEN fc.charge_type='Room' AND """
		+ STANDS_ON_ITS_DATE
		+ """
		      THEN COALESCE(fc.stay_date, fc.posting_date) END) AS posted_through
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent=f.name
		WHERE f.property=%(p)s AND COALESCE(fc.stay_date, fc.posting_date)>=%(s)s AND COALESCE(fc.stay_date, fc.posting_date)<%(n)s
		""",
		{"p": property, "s": start, "n": window_end},
		as_dict=True,
	)[0]
	sold = p["rooms"]["sold"] if p else 0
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

	actual = {k: p["rooms"][k] if p else 0 for k in ("occupancy_pct", "adr", "revpar")}
	actual["room_revenue"] = p["rooms"]["earned"] if p else 0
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
	from decimal import Decimal

	from kamra.ledger import _currency_places, _round_currency
	from kamra.pricing import property_currency

	places = _currency_places(property)
	currency = property_currency(property)
	rows = []
	for key, label in [("room_revenue", "Room Revenue"),
	                   ("occupancy_pct", "Occupancy %"),
	                   ("adr", "ADR / ARR"), ("revpar", "RevPAR")]:
		a, t_full = actual[key], target[key]
		if key == "room_revenue":
			t_to_date = (
				_round_currency(Decimal(str(t_full)) * Decimal(elapsed) / Decimal(days), places)
				if days
				else 0.0
			)
		else:
			t_to_date = t_full
		if key == "occupancy_pct":
			variance = round(a - t_to_date, 1)
			variance_full = round(a - t_full, 1)
		else:
			variance = _round_currency(Decimal(str(a)) - Decimal(str(t_to_date)), places)
			variance_full = _round_currency(Decimal(str(a)) - Decimal(str(t_full)), places)
		rows.append({
			"metric": label, "key": key, "actual": a,
			"target": t_full,
			"target_full_month": t_full,
			"target_to_date": t_to_date,
			"variance": variance,
			"attainment": round(100 * a / t_to_date, 0) if t_to_date else None,
			"variance_full_month": variance_full,
			"attainment_full_month": round(100 * a / t_full, 0) if t_full else None,
		})
	return {"period": period, "currency": currency, "periods": {"mtd": p}, "days_elapsed": elapsed,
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
	"""Who brings the business: earned net revenue + room nights + share +
	allocated commission, grouped by booking source, company, travel agent
	or OTA channel. Thin delegate to custom_reports._fetch_contribution.
	by = source | company | travel_agent | channel."""
	from decimal import Decimal

	from kamra import custom_reports
	from kamra.ledger import _currency_places, _round_currency

	by = by if by in ("source", "company", "travel_agent", "channel") else "source"
	rows = custom_reports._fetch_contribution(property, from_date, to_date, by=by)
	places = _currency_places(property)
	total = _round_currency(sum((Decimal(str(x["revenue"] or 0)) for x in rows), Decimal(0)), places)
	return {"by": by, "basis": "earned", "total": total, "rows": rows}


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
