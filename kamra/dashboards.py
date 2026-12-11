"""Operational dashboards - one property, and the whole portfolio.

Property dashboard: the day at a glance for a single hotel, arranged by
department (front desk / housekeeping / finance) on top of the numbers the
manager flash already computes. Portfolio dashboard: the same headline
metrics rolled up across every property the signed-in user can access, with
a per-property table - the chain's central view.
"""

from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe.utils import add_days, add_years, getdate

from kamra.audit_run_access import READ_ONLY_ROLES
from kamra.authz import ADMIN, require_roles


def _housekeeping_slice(property: str):
	"""Room-status breakdown + task load for the housekeeping department."""
	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["housekeeping_status", "occupancy_status"])
	status = {
		"Clean": 0, "Dirty": 0, "Pickup": 0,
		"Inspected": 0, "Ready": 0,
		"Out of Service": 0, "Out of Order": 0,
	}
	occupied = 0
	for r in rooms:
		status[r.housekeeping_status] = status.get(r.housekeeping_status, 0) + 1
		if r.occupancy_status == "Occupied":
			occupied += 1
	from frappe.utils import now_datetime
	open_tasks = frappe.get_all(
		"Housekeeping Task",
		filters={"property": property, "status": ("in", ["Pending", "In Progress"])},
		fields=["due_by"])
	now = now_datetime()
	overdue = sum(
		1 for t in open_tasks
		if t.due_by and frappe.utils.get_datetime(t.due_by) < now)
	return {
		"room_status": status,
		"occupied": occupied,
		"vacant": len(rooms) - occupied,
		"open_tasks": len(open_tasks),
		"overdue_tasks": overdue,
	}


def _finance_slice(property: str, date: str, *, receipts: dict | None = None, outlet_data=None):
	"""Collections (front desk + outlets, by mode), and money still owed on open folios."""
	if receipts is None:
		from kamra.collection_basis import collections

		receipts = collections(property, date, date, outlet_payments=outlet_data)
	outstanding, open_folios = _open_folio_totals(property)
	return {
		"collections_today": receipts["total"],
		"collections_front_desk": receipts["front_desk"],
		"collections_outlets": receipts["outlets"],
		"collections_by_mode": receipts.get("modes", []),
		"opening_receipts": receipts.get("opening_receipts", 0),
		"transfers": receipts.get("transfers", []),
		"outstanding": outstanding,
		"open_folios": open_folios,
	}


# who sees the money on the dashboard; the front desk sees arrivals,
# departures, in house, rooms and occupancy (now and on the books), never
# revenue, ADR, RevPAR, collections or outstanding
FIGURE_ROLES = ("Finance", "Night Auditor", "Kamra Agent", *READ_ONLY_ROLES, *ADMIN)
FIGURE_KEYS = (
	"occupancy_pct", "revenue_today", "revpar", "trevpar", "adr", "room_revenue_today",
	"allowances_today", "collections_today", "statistics", "finance",
	"today", "mtd", "ytd", "collections", "trend", "outlook", "comparison",
	"periods", "currency",
)
FORECAST_DAYS = 90


def _sellable(property: str, date: str | None = None) -> int:
	"""Canonical sellable supply: physical minus Out of Order (Out of Service stays in)."""
	from kamra.business_date import get_business_date
	from kamra.room_supply import supply

	day = date or get_business_date(property)
	return supply(property, day, day)["sellable"]


def _sum_money(values, currency: str | None) -> float:
	from kamra.ledger import _round_currency
	from kamra.pricing import _minor_unit

	total = sum((Decimal(str(v or 0)) for v in values), Decimal(0))
	return _round_currency(total, _minor_unit(currency))


def _ytd_start(property: str, date):
	from kamra.localization import financial_year_start, pack_for

	return financial_year_start(pack_for(property), getdate(date))


def _normalize_period_key(period: str | None) -> str:
	key = (period or "day").strip().lower()
	if key in ("day", "today"):
		return "day"
	if key in ("mtd", "month"):
		return "mtd"
	if key in ("ytd", "year"):
		return "ytd"
	frappe.throw(f"Unsupported period: {period}")


def _canonical_periods(
	property: str,
	date: str,
	from_date: str | None = None,
	*,
	day_period: dict | None = None,
	mtd_period: dict | None = None,
	details: dict | None = None,
) -> dict:
	"""Return canonical Period v1 payloads for day (or custom range), mtd and ytd."""
	from kamra.kpi import period as period_kpis

	end = getdate(date)
	start = getdate(from_date) if from_date else end
	if start > end:
		frappe.throw("The end date is before the start date.")
	month_start = end.replace(day=1)
	fy_start = _ytd_start(property, end)

	day_info: dict = {}
	if day_period is None:
		day_period = period_kpis(property, start, end, id="day", details=day_info)

	mtd_info: dict = {}
	if mtd_period is None:
		if start == month_start:
			mtd_period = {**day_period, "id": "mtd"}
			mtd_info = day_info
		else:
			mtd_period = period_kpis(property, month_start, end, id="mtd", details=mtd_info)

	ytd_info: dict = {}
	if fy_start == month_start:
		ytd_period = {**mtd_period, "id": "ytd"}
		ytd_info = mtd_info
	elif fy_start == start:
		ytd_period = {**day_period, "id": "ytd"}
		ytd_info = day_info
	else:
		ytd_period = period_kpis(property, fy_start, end, id="ytd", details=ytd_info)

	if details is not None:
		details["day"] = day_info
		details["mtd"] = mtd_info
		details["ytd"] = ytd_info
	return {
		"day": day_period,
		"today": day_period,
		"mtd": mtd_period,
		"ytd": ytd_period,
	}


def _advances_held(property: str) -> float:
	"""Net guest advances held on the Deposit subsidiary ledger as of the business date."""
	from kamra.business_date import get_business_date
	from kamra.ledger import _currency_places, _round_currency

	row = frappe.db.sql(
		"""SELECT COALESCE(SUM(credit - debit), 0)
		   FROM `tabFolio Ledger Entry`
		   WHERE property = %(p)s AND ledger = 'Deposit' AND business_date <= %(d)s""",
		{"p": property, "d": get_business_date(property)},
	)[0]
	return _round_currency(row[0] or 0, _currency_places(property))


def occupancy_now(property: str, hk: dict) -> dict:
	"""Rooms occupied right now over sellable rooms, the rooms in house on a
	category left out of occupancy not counted (kamra.room_statistics)."""
	from kamra.room_statistics import (
		category_rules,
		counted_occupied,
		in_house_by_category,
		occupancy_pct,
	)
	sellable = _sellable(property)
	occupied = hk["occupied"]
	rules = category_rules(property)
	counted = counted_occupied(rules, occupied, in_house_by_category(rules, property))
	return {"occupied": counted, "sellable": sellable,
	        "occupancy_pct": occupancy_pct(counted, sellable)}


def room_discrepancies(property: str) -> dict:
	"""Compare housekeeping Occupied status against physical rooms of active Checked In stays."""
	rooms = frappe.get_all(
		"Room",
		filters={"property": property},
		fields=["name", "room_number", "occupancy_status"],
	)
	by_name = {r.name: r.room_number or r.name for r in rooms}
	hk_occupied = {r.name for r in rooms if r.occupancy_status == "Occupied"}
	checked_in = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In"},
		fields=["name", "room", "room_type", "sellable_unit"],
	)
	in_house: set[str] = set()
	if checked_in:
		res_names = [r.name for r in checked_in if r.get("name")]
		occ_by_res: dict[str, list[str]] = {}
		if res_names:
			for row in frappe.get_all(
				"Reservation Occupied Room",
				filters={"parent": ("in", res_names)},
				fields=["parent", "room"],
			):
				if row.room and row.room in by_name:
					occ_by_res.setdefault(row.parent, []).append(row.room)

		unit_names = sorted(
			{
				r.sellable_unit
				for r in checked_in
				if r.get("sellable_unit") and not occ_by_res.get(r.get("name"))
			}
		)
		unit_members: dict[tuple[str, str], list[str]] = {}
		if unit_names:
			for row in frappe.db.sql(
				"""
				SELECT u.name AS unit, u.room_type, r.name AS room
				FROM `tabSellable Unit` u
				JOIN `tabSellable Unit Room` m ON m.parent = u.name
				JOIN `tabRoom` r ON r.name = m.room AND r.property = u.property
				WHERE u.name IN %(units)s
				  AND u.property = %(p)s
				  AND u.unit_kind = 'composite'
				ORDER BY m.idx
				""",
				{"units": tuple(unit_names), "p": property},
				as_dict=True,
			):
				unit_members.setdefault((row.unit, row.room_type), []).append(row.room)

		entire_cache: dict[str, list[str]] = {}
		for r in checked_in:
			members = occ_by_res.get(r.get("name"))
			if members:
				in_house.update(members)
				continue
			unit = r.get("sellable_unit")
			rt = r.get("room_type")
			if unit and rt:
				composite = unit_members.get((unit, rt))
				if composite:
					in_house.update(composite)
					continue
			if r.get("room"):
				in_house.add(r.room)
				continue
			if rt:
				if rt not in entire_cache:
					from kamra.kamra.doctype.reservation.reservation import (
						entire_place_rooms,
						uses_member_rooms,
					)

					if uses_member_rooms(property, rt):
						entire_cache[rt] = [
							rm.name
							for rm in entire_place_rooms(property, rt, include_out_of_order=True)
						]
					else:
						entire_cache[rt] = []
				in_house.update(entire_cache[rt])
	return {
		"hk_occupied_without_stay": sorted(by_name.get(rm, rm) for rm in hk_occupied - in_house),
		"in_house_without_hk_occupied": sorted(by_name.get(rm, rm) for rm in in_house - hk_occupied),
	}


def forecast_summary(forecast: list[dict], sellable: int) -> dict:
	"""30/60/90-day and weekly occupancy roll-ups of `occupancy_forecast`,
	using the shared room_statistics rule (rooms_occupied over sellable
	room-nights, rooms only, no money) so no frontend recomputes occupancy."""
	from kamra.room_statistics import occupancy_pct
	spans = []
	for n in (30, 60, 90):
		chunk = forecast[:n]
		spans.append({
			"days": n,
			"occupancy_pct": occupancy_pct(
				sum(x["rooms_occupied"] for x in chunk),
				sum(x.get("sellable", sellable) for x in chunk),
			),
		})
	weeks = []
	for i in range(0, len(forecast), 7):
		chunk = forecast[i:i + 7]
		weeks.append({
			"week_of": chunk[0]["date"],
			"booked": sum(x["booked"] for x in chunk),
			"rooms_occupied": sum(x["rooms_occupied"] for x in chunk),
			"held": sum(x["held"] for x in chunk),
			"occupancy_pct": occupancy_pct(
				sum(x["rooms_occupied"] for x in chunk),
				sum(x.get("sellable", sellable) for x in chunk),
			),
		})
	return {"spans": spans, "weeks": weeks}


def occupancy_forecast(property: str, date: str, days: int = FORECAST_DAYS) -> list[dict]:
	"""On the books for each night from date: canonical forecast_nights
	(LIVE_STATUSES, day_use=False, per-day room_supply sellable, category
	rules) plus group block rooms held but not yet picked up."""
	from kamra import room_statistics

	start = getdate(date)
	end = getdate(add_days(start, days))
	detail_fn = getattr(room_statistics, "_forecast_nights_detail", None)
	nights = (
		detail_fn(property, start, days)
		if callable(detail_fn)
		else room_statistics.forecast_nights(property, start, days)
	)
	held_by_night = _held_by_night(property, start, end)
	out = []
	for row in nights:
		d = row["date"]
		booked = int(row.get("sold", 0))
		counted = int(row.get("rooms_occupied", booked))
		sellable = int(row.get("sellable", 0))
		held = min(held_by_night.get(d, 0), max(0, sellable - booked))
		out.append({
			"date": d,
			"booked": booked,
			"rooms_occupied": counted,
			"sellable": sellable,
			"day_use_rooms": int(row.get("day_use_rooms", 0)),
			"held": held,
			"available": max(0, sellable - booked - held),
			"occupancy_pct": row["occupancy_pct"],
			"occupancy_with_holds_pct": room_statistics.occupancy_pct(counted + held, sellable),
		})
	return out


def _held_by_night(property: str, start, end) -> dict[str, int]:
	"""Group block rooms not yet picked up, per night, every room type: the
	same holds group_blocks keeps off sale (released and past-cutoff blocks
	no longer count)."""
	from kamra.group_blocks import _holding_groups, _unpicked
	out: dict[str, int] = {}
	for gb in _holding_groups(property, start, end):
		types = set(frappe.get_all("Group Room Block", filters={"parent": gb.name},
		                           pluck="room_type"))
		held = sum(_unpicked(gb.name, rt) for rt in types)
		if not held:
			continue
		d, co = max(getdate(gb.check_in_date), start), min(getdate(gb.check_out_date), end)
		while d < co:
			out[str(d)] = out.get(str(d), 0) + held
			d = getdate(add_days(d, 1))
	return out


COMPARE_METRICS = ("occupancy_pct", "rooms_sold", "room_revenue", "total_revenue", "adr", "revpar")


def _change(this, last):
	return round(100 * (this - last) / last, 1) if last else None


def comparison(
	property: str,
	date: str,
	total_rooms: int,
	forecast: list[dict],
	*,
	current: dict | None = None,
) -> dict:
	"""Today, month to date, year to date and the next 90 days on the books,
	each against the same dates one year back. Year to date starts at the
	country pack's financial year (April in India). The 90 days are the
	forecast's nights from tonight, over sellable rooms like the forecast."""
	from kamra.reports import range_stats
	from kamra.room_statistics import occupancy_pct
	d = getdate(date)
	ly = lambda x: getdate(add_years(x, -1))  # noqa: E731 - 29 Feb -> 28 Feb
	fy = _ytd_start(property, d)
	periods = []
	for pid, start, end in (("today", d, d), ("mtd", d.replace(day=1), d), ("ytd", fy, d)):
		this = (current or {}).get(pid) or range_stats(property, start, end, total_rooms)
		last = range_stats(property, ly(start), ly(end), total_rooms)
		periods.append({"id": pid, "from_date": str(start), "to_date": str(end),
		                "ly_from_date": str(ly(start)), "ly_to_date": str(ly(end)),
		                "this_year": this, "last_year": last,
		                "change_pct": {k: _change(this[k], last[k]) for k in COMPARE_METRICS}})
	# the future: rooms on the books against what last year actually sold
	if forecast:
		start, end = getdate(forecast[0]["date"]), getdate(forecast[-1]["date"])
		sellable = _sellable(property)
		sold = sum(x["booked"] for x in forecast)
		n = sum(x.get("sellable", sellable) for x in forecast)
		# occupancy by the same rule as last year's (range_stats)
		this = {"rooms_sold": sold,
		        "occupancy_pct": occupancy_pct(sum(x["rooms_occupied"] for x in forecast), n)}
		last = range_stats(property, ly(start), ly(end), sellable)
		periods.append({"id": "on_the_books", "rooms_basis": "sellable",
		                "from_date": str(start), "to_date": str(end),
		                "ly_from_date": str(ly(start)), "ly_to_date": str(ly(end)),
		                "this_year": this, "last_year": last,
		                "change_pct": {k: _change(this[k], last[k]) for k in this}})
	return {"financial_year_start": str(fy), "periods": periods}


def sees_figures() -> bool:
	return bool(set(FIGURE_ROLES) & set(frappe.get_roles()))


def _open_folio_totals(property: str) -> tuple[float, int]:
	"""What guests owe on open folios right now, and how many are open."""
	total, count = frappe.db.sql(
		"""SELECT COALESCE(SUM(GREATEST(balance, 0)), 0), COUNT(*) FROM `tabFolio`
		   WHERE property = %(p)s AND status = 'Open'""",
		{"p": property})[0]
	from kamra.folio import credit_note_positions, sales_invoice_field
	from kamra.ledger import _currency_places, _money, _round_currency

	if not count or not sales_invoice_field():
		return float(total or 0), int(count or 0)
	# The dashboard role and property gates authorize aggregate figures here.
	linked = frappe.get_all(
		"Folio", filters={"property": property, "status": "Open", "sales_invoice": ("is", "set")},
		fields=["name", "sales_invoice", "balance", "grand_total"], limit=0,
	)
	adjusted = _money(total)
	for row, credit in zip(linked, credit_note_positions(linked, property, read_note_numbers=False), strict=True):
		adjusted += _money(credit["net_collectible_balance"]) - max(_money(row.balance), 0)
	return _round_currency(adjusted, _currency_places(property)), int(count or 0)


def _pending_tariffs(property):
	if not frappe.db.exists("DocType", "Item Price") or not frappe.has_permission("Item Price", "read"):
		return 0
	from kamra.pricing import workflow_state_field
	if not frappe.get_meta("Rate Plan").has_field("custom_tariff_price_list"):
		return 0
	state = workflow_state_field("Item Price")
	if not state:
		return 0
	lists = frappe.get_all("Rate Plan", filters={"property": property, "custom_tariff_price_list": ["is", "set"]},
	                       pluck="custom_tariff_price_list", distinct=True)
	return frappe.db.count("Item Price", {"price_list": ["in", lists], state: "Draft"}) if lists else 0


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Revenue Manager", "Night Auditor", "Hotel Admin",
               "Kamra Agent", reject_blank_property=True)
def property_dashboard(
	property: str,
	date: str | None = None,
	with_comparison: int = 0,
	from_date: str | None = None,
):
	"""Everything one hotel's dashboard needs, by department. The year on
	year comparison is heavy, so only the Dashboard screen asks for it."""
	from inspect import unwrap

	from kamra.business_date import report_range_end
	from kamra.crs import assert_property_access
	assert_property_access(property)
	from kamra.movements import report_dates
	dates = report_dates(property, date)
	date = dates["report_date"]
	if from_date:
		report_range_end(from_date, date)
	hk = _housekeeping_slice(property)
	forecast = occupancy_forecast(property, date)
	summary = forecast_summary(forecast, _sellable(property))
	if forecast:
		f0 = forecast[0]
		tonight = {
			"date": f0["date"],
			"sold": f0["booked"],
			"sellable": f0.get("sellable", _sellable(property, date)),
			"occupancy_pct": f0["occupancy_pct"],
			"day_use_rooms": f0.get("day_use_rooms", 0),
		}
	else:
		from kamra import room_statistics

		fn_rows = room_statistics.forecast_nights(property, date, 1)
		tonight = fn_rows[0] if fn_rows else None
	discrepancies = room_discrepancies(property)
	if not sees_figures():
		from kamra.reports import movement_counts
		move = movement_counts(property, from_date or date, date)
		return {
			"property": property,
			"property_name": frappe.db.get_value("Property", property, "property_name"),
			**dates,
			"figures_hidden": True,
			**move,
			"front_desk": move,
			"housekeeping": hk,
			"occupancy_now": occupancy_now(property, hk),
			"tonight": tonight,
			"room_discrepancies": discrepancies,
			"forecast": forecast,
			"forecast_summary": summary,
		}
	from kamra.reports import _stats, manager_flash

	flash = unwrap(manager_flash)(property, date, from_date)
	day_period = flash["periods"]["today"]
	mtd_period = flash["periods"]["mtd"]
	today = flash.get("today") or {}
	mtd = flash.get("mtd") or {}
	move = flash.get("movement") or {}
	fy = _ytd_start(property, date)
	if str(fy) == mtd_period["from_date"]:
		ytd_period = {**mtd_period, "id": "ytd"}
		ytd_stats = mtd
	elif str(fy) == day_period["from_date"]:
		ytd_period = {**day_period, "id": "ytd"}
		ytd_stats = today
	else:
		ytd_period, ytd_stats, _ = _stats(property, fy, date, id="ytd")
	periods = {
		"day": day_period,
		"today": day_period,
		"mtd": mtd_period,
		"ytd": ytd_period,
	}
	finance = _finance_slice(property, date, receipts=flash["collections"])
	current = {
		**({} if from_date else {"today": {**today, "period": day_period}}),
		"mtd": {**mtd, "period": mtd_period},
		"ytd": {**ytd_stats, "period": ytd_period},
	}

	return {
		"property": property,
		"property_name": frappe.db.get_value("Property", property, "property_name"),
		**dates,
		**({"from_date": flash["from_date"]} if from_date else {}),
		"currency": day_period["currency"],
		"outlet_warning": flash.get("outlet_warning"),
		"total_rooms": day_period["supply"]["physical"],
		"sellable": day_period["supply"]["sellable"],
		"available_rooms": day_period["supply"]["sellable"],
		"os_rooms": day_period["supply"]["oos"],
		"pending_tariffs": _pending_tariffs(property),
		"periods": periods,
		# headline metrics (canonical day / selected range)
		"occupancy_pct": day_period["rooms"]["occupancy_pct"],
		"arrivals": move.get("arrivals", 0),
		"departures": move.get("departures", 0),
		"departures_overdue": move["departures_overdue"],
		"checked_out": move["checked_out"],
		"in_house": move.get("in_house", 0),
		"no_shows": move.get("no_shows", 0),
		# net of allowances (canonical kpi.period)
		"revenue_today": day_period["total_revenue"],
		# Room revenue ÷ sellable rooms — same period as revenue_today.
		# (MTD RevPAR lives under statistics.revpar and periods.mtd.)
		"revpar": day_period["rooms"]["revpar"],
		"trevpar": day_period["trevpar"],
		"adr": day_period["rooms"]["adr"],
		"room_revenue_today": day_period["rooms"]["earned"],
		# credits to guests, apart from the gross departments
		"allowances_today": _sum_money(day_period["allowances"].values(), day_period["currency"]),
		"collections_today": finance["collections_today"],
		# statistics (month to date, canonical mtd period)
		"statistics": {
			"mtd_occupancy_pct": mtd_period["rooms"]["occupancy_pct"],
			"mtd_revenue": mtd_period["total_revenue"],
			"adr": mtd_period["rooms"]["adr"],
			"revpar": mtd_period["rooms"]["revpar"],
			"trevpar": mtd_period["trevpar"],
			"rooms_sold_mtd": mtd_period["rooms"]["sold"],
		},
		# department dashboards
		"front_desk": move,
		"housekeeping": hk,
		"finance": finance,
		"today": today,
		"mtd": mtd,
		"ytd": ytd_stats,
		"collections": flash.get("collections"),
		"trend": flash.get("trend", []),
		"outlook": flash.get("outlook", []),
		"occupancy_now": occupancy_now(property, hk),
		"tonight": tonight,
		"room_discrepancies": discrepancies,
		"forecast": forecast,
		"forecast_summary": summary,
		**({"comparison": comparison(property, date, day_period["supply"]["physical"], forecast, current=current)}
		   if int(with_comparison or 0) else {}),
	}


def _whole(amount) -> float:
	"""Round money to whole units, half up - the way the portfolio shows it.
	Python's round() is half-to-even (11792.5 -> 11792) while the browser
	rounds half up (11,793), so a total rounded by one and a row by the other
	disagreed by a unit. Rows are rounded here once; same-currency totals add
	the rounded rows, so each currency tile equals the sum of its table."""
	return float(Decimal(str(amount or 0)).quantize(Decimal("1"), ROUND_HALF_UP))


def _round_money(amount, currency: str | None) -> float:
	"""Round money half-up to the currency's minor unit (UGX whole, USD cents)."""
	from kamra.ledger import _round_currency
	from kamra.pricing import _minor_unit

	return _round_currency(amount or 0, _minor_unit(currency))


def _property_summary(
	property: str,
	date: str,
	*,
	from_date: str | None = None,
	period: str | None = None,
	_details_out: dict | None = None,
):
	"""Compact headline numbers and canonical periods for one property in the portfolio."""
	from kamra.movements import departure_counts

	period_details: dict = {}
	periods = _canonical_periods(property, date, from_date, details=period_details)
	active_key = "day" if from_date else _normalize_period_key(period)
	active = periods[active_key]
	active_details = period_details[active_key]
	finance = _finance_slice(property, date, receipts=active_details["receipts"])
	range_start = active["from_date"]
	range_end = active["to_date"]
	if _details_out is not None:
		_details_out.update(period_details)
	return {
		"property": property,
		"property_name": frappe.db.get_value("Property", property, "property_name"),
		"currency": active["currency"],
		"total_rooms": active["supply"]["physical"],
		"sellable": active["supply"]["sellable"],
		"ooo": active["supply"]["ooo"],
		"oos": active["supply"]["oos"],
		"occupancy_pct": active["rooms"]["occupancy_pct"],
		"rooms_sold": active["rooms"]["sold"],
		"outlet_warning": active_details.get("outlet_warning"),
		# the rooms occupancy counts, over sellable room-nights (kpi.period):
		# what the portfolio totals add up
		"rooms_occupied": active["rooms"]["occupied"],
		"available_rooms": active["supply"]["sellable"],
		"adr": active["rooms"]["adr"],
		"revpar": active["rooms"]["revpar"],
		"trevpar": active["trevpar"],
		"room_revenue": active["rooms"]["earned"],
		"total_revenue": active["total_revenue"],
		"allowances": _sum_money(active["allowances"].values(), active["currency"]),
		"collections": active["collections"]["total"],
		"collections_front_desk": active["collections"]["front_desk"],
		"collections_outlets": active["collections"]["outlets"],
		"periods": periods,
		"arrivals": frappe.db.count("Reservation", {
			"property": property,
			"check_in_date": ("between", [range_start, range_end]),
			"status": ("in", ["Confirmed", "Checked In"]),
		}),
		**departure_counts(property, range_start, range_end),
		"in_house": frappe.db.count("Reservation", {
			"property": property, "status": "Checked In",
		}),
		"revenue_today": _round_money(active["total_revenue"], active["currency"]),
		"collections_today": _round_money(finance["collections_today"], active["currency"]),
		"outstanding": _round_money(finance["outstanding"], active["currency"]),
	}


def _aggregate_currency_buckets(
	entries: list[tuple[dict, dict]],
	period_key: str,
	*,
	include_operational: bool = False,
) -> dict[str, dict]:
	"""Aggregate canonical numerators and sellable denominators per currency (ratio-of-sums)."""
	from kamra.ledger import _round_currency
	from kamra.pricing import _minor_unit
	from kamra.room_statistics import occupancy_pct

	buckets: dict[str, dict] = {}
	for row, period_details in entries:
		p = row["periods"][period_key]
		d = period_details[period_key]
		currency = p["currency"]
		b = buckets.setdefault(
			currency,
			{
				"currency": currency,
				"properties": 0,
				"physical": 0,
				"ooo": 0,
				"oos": 0,
				"sellable": 0,
				"rooms_sold": 0,
				"occupied": 0,
				"paid_rooms": 0,
				"adr_revenue": Decimal(0),
				"revpar_revenue": Decimal(0),
				"earned_room_revenue": Decimal(0),
				"billed_room_revenue": Decimal(0),
				"total_revenue": Decimal(0),
				"allowances": Decimal(0),
				"collections": Decimal(0),
				"collections_front_desk": Decimal(0),
				"collections_outlets": Decimal(0),
				**(
					{
						"total_rooms": 0,
						"available_rooms": 0,
						"rooms_occupied": 0,
						"arrivals": 0,
						"departures": 0,
						"in_house": 0,
						"revenue_today": Decimal(0),
						"collections_today": Decimal(0),
						"outstanding": Decimal(0),
					}
					if include_operational
					else {}
				),
			},
		)
		b["properties"] += 1
		b["physical"] += p["supply"]["physical"]
		b["ooo"] += p["supply"]["ooo"]
		b["oos"] += p["supply"]["oos"]
		b["sellable"] += p["supply"]["sellable"]
		b["rooms_sold"] += p["rooms"]["sold"]
		b["occupied"] += p["rooms"]["occupied"]
		b["paid_rooms"] += d["paid_rooms"]
		b["adr_revenue"] += Decimal(str(d["adr_revenue"]))
		b["revpar_revenue"] += Decimal(str(d["revpar_revenue"]))
		b["earned_room_revenue"] += Decimal(str(p["rooms"]["earned"]))
		b["billed_room_revenue"] += Decimal(str(p["rooms"]["billed"]))
		b["total_revenue"] += Decimal(str(p["total_revenue"]))
		b["allowances"] += sum((Decimal(str(v)) for v in p["allowances"].values()), Decimal(0))
		b["collections"] += Decimal(str(p["collections"]["total"]))
		b["collections_front_desk"] += Decimal(str(p["collections"]["front_desk"]))
		b["collections_outlets"] += Decimal(str(p["collections"]["outlets"]))
		if include_operational:
			b["total_rooms"] += p["supply"]["physical"]
			b["available_rooms"] += p["supply"]["sellable"]
			b["rooms_occupied"] += p["rooms"]["occupied"]
			b["arrivals"] += row["arrivals"]
			b["departures"] += row["departures"]
			b["in_house"] += row["in_house"]
			b["revenue_today"] += Decimal(str(row["revenue_today"]))
			b["collections_today"] += Decimal(str(row["collections_today"]))
			b["outstanding"] += Decimal(str(row["outstanding"]))

	for currency, b in buckets.items():
		places = _minor_unit(currency)
		b["occupancy_pct"] = occupancy_pct(b["occupied"], b["sellable"])
		b["adr"] = _round_currency(b["adr_revenue"] / b["paid_rooms"], places) if b["paid_rooms"] else 0
		b["revpar"] = _round_currency(b["revpar_revenue"] / b["sellable"], places) if b["sellable"] else 0
		b["trevpar"] = _round_currency(b["total_revenue"] / b["sellable"], places) if b["sellable"] else 0
		for key in (
			"adr_revenue",
			"revpar_revenue",
			"earned_room_revenue",
			"billed_room_revenue",
			"total_revenue",
			"allowances",
			"collections",
			"collections_front_desk",
			"collections_outlets",
		):
			b[key] = _round_currency(b[key], places)
		if include_operational:
			for key in ("revenue_today", "collections_today", "outstanding"):
				b[key] = _round_currency(b[key], places)
	return buckets


@frappe.whitelist()
@require_roles("Finance", "Revenue Manager", "Hotel Admin", "Kamra Agent")
def portfolio_dashboard(
	date: str | None = None,
	from_date: str | None = None,
	period: str | None = None,
):
	"""The chain's central view: headline metrics rolled up across every
	property the signed-in user may access, plus a per-property table."""
	from kamra.api import my_properties
	from kamra.business_date import get_business_date, report_range_end
	from kamra.room_statistics import occupancy_pct

	if from_date and date:
		report_range_end(from_date, date)
	active_key = "day" if from_date else _normalize_period_key(period)
	entries: list[tuple[dict, dict]] = []
	rows: list[dict] = []
	seen: set[str] = set()
	for prop in my_properties():
		name = prop["name"]
		if name in seen:
			continue
		seen.add(name)
		day = date or prop.get("business_date") or get_business_date(name)
		if from_date:
			report_range_end(from_date, day)
		period_details: dict = {}
		row = {
			**_property_summary(
				name,
				day,
				from_date=from_date,
				period=active_key,
				_details_out=period_details,
			),
			"report_date": str(day),
		}
		entries.append((row, period_details))
		rows.append(row)
	days = {row["report_date"] for row in rows}
	date = date or (days.pop() if len(days) == 1 else None)

	period_buckets = {
		k: _aggregate_currency_buckets(entries, k) for k in ("day", "mtd", "ytd")
	}
	by_currency = _aggregate_currency_buckets(entries, active_key, include_operational=True)
	mixed_currencies = len(by_currency) > 1

	if len(by_currency) == 1:
		only_currency, b = next(iter(by_currency.items()))
		totals = {
			"properties": b["properties"],
			"currency": only_currency,
			"mixed_currencies": False,
			"total_rooms": b["total_rooms"],
			"sellable": b["sellable"],
			"available_rooms": b["sellable"],
			"rooms_sold": b["rooms_sold"],
			"rooms_occupied": b["rooms_occupied"],
			"occupancy_pct": b["occupancy_pct"],
			"arrivals": b["arrivals"],
			"departures": b["departures"],
			"in_house": b["in_house"],
			"adr": b["adr"],
			"revpar": b["revpar"],
			"trevpar": b["trevpar"],
			"earned_room_revenue": b["earned_room_revenue"],
			"total_revenue": b["total_revenue"],
			"collections": b["collections"],
			"collections_front_desk": b["collections_front_desk"],
			"collections_outlets": b["collections_outlets"],
			# sums of the already-rounded rows: the tile equals the table
			"revenue_today": b["revenue_today"],
			"collections_today": b["collections_today"],
			"outstanding": b["outstanding"],
		}
	elif mixed_currencies:
		sellable = sum(b["sellable"] for b in by_currency.values())
		occupied = sum(b["rooms_occupied"] for b in by_currency.values())
		totals = {
			"properties": len(rows),
			"currency": None,
			"mixed_currencies": True,
			"total_rooms": sum(b["total_rooms"] for b in by_currency.values()),
			"sellable": sellable,
			"available_rooms": sellable,
			"rooms_sold": sum(b["rooms_sold"] for b in by_currency.values()),
			"rooms_occupied": occupied,
			"occupancy_pct": occupancy_pct(occupied, sellable),
			"arrivals": sum(b["arrivals"] for b in by_currency.values()),
			"departures": sum(b["departures"] for b in by_currency.values()),
			"in_house": sum(b["in_house"] for b in by_currency.values()),
			# Mixed currencies are never added together; use by_currency[code].
			"adr": None,
			"revpar": None,
			"trevpar": None,
			"earned_room_revenue": None,
			"total_revenue": None,
			"collections": None,
			"collections_front_desk": None,
			"collections_outlets": None,
			"revenue_today": None,
			"collections_today": None,
			"outstanding": None,
		}
	else:
		totals = {
			"properties": 0,
			"currency": None,
			"mixed_currencies": False,
			"total_rooms": 0,
			"sellable": 0,
			"available_rooms": 0,
			"rooms_sold": 0,
			"rooms_occupied": 0,
			"occupancy_pct": 0,
			"arrivals": 0,
			"departures": 0,
			"in_house": 0,
			"adr": 0,
			"revpar": 0,
			"trevpar": 0,
			"earned_room_revenue": 0,
			"total_revenue": 0,
			"collections": 0,
			"collections_front_desk": 0,
			"collections_outlets": 0,
			"revenue_today": 0,
			"collections_today": 0,
			"outstanding": 0,
		}

	if mixed_currencies:
		rows.sort(key=lambda r: (r["currency"], -r["revenue_today"]))
	else:
		rows.sort(key=lambda r: r["revenue_today"], reverse=True)
	return {
		"date": date,
		**({"from_date": str(from_date)} if from_date else {}),
		"period": active_key,
		"mixed_currencies": mixed_currencies,
		"currencies": sorted(by_currency),
		"totals": totals,
		"by_currency": by_currency,
		"periods": {
			"day": period_buckets["day"],
			"today": period_buckets["day"],
			"mtd": period_buckets["mtd"],
			"ytd": period_buckets["ytd"],
		},
		"properties": rows,
		"outlet_warning": next((r["outlet_warning"] for r in rows if r.get("outlet_warning")), None),
	}


def owner_exceptions(property, day, *, include_items=False):
	from frappe.utils import flt

	from kamra.night_audit import approvals_waived, fixed_rate_variance

	def read(fn, total_key):
		try:
			return fn(property, day)
		except Exception:
			frappe.log_error(title=f"Owner exception report failed: {total_key}")
			return {"count": None, total_key: None, "items": []}

	waivers = read(approvals_waived, "total_amount_home")
	rates = read(fixed_rate_variance, "total_variance_home")
	out = {
		"business_date": str(getdate(day)),
		"approvals_waived": waivers["count"], "approvals_waived_amount_home": waivers["total_amount_home"],
		"fixed_rate_variance_count": rates["count"], "fixed_rate_variance_home": rates["total_variance_home"],
	}
	if include_items:
		items = [{"type": "approvals_waived", **r} for r in waivers["items"]]
		items.extend({"type": "fixed_rate_variance", **r} for r in rates["items"])
		items.sort(key=lambda r: (r["type"] == "approvals_waived" and r["amount"] is not None and r["amount_home"] is None,
		                          abs(flt(r.get("variance_home") or r.get("amount_home"))),
		                          r.get("time", "")), reverse=True)
		out["items"] = items[:20]
	return out


@frappe.whitelist()
@require_roles("Finance", "Revenue Manager", "Night Auditor", "Kamra Agent")
def owner_snapshot(property: str, date: str | None = None, from_date: str | None = None,
                   period: str | None = None):
	"""The owner's phone view of one hotel: the flash for a day (or
	from_date..date), what guests and companies still owe (as of now), and
	the last few night audits. Read only; the same figures as the flash and
	the ledgers. `period` (today, yesterday, month) counts from the
	property's business date, never the phone's clock."""
	from inspect import unwrap

	from kamra.business_date import get_business_date
	from kamra.ledger import DUE_BUCKETS, city_ledger_aging
	from kamra.night_audit import AUDIT_ROLES, night_audit_history
	from kamra.reports import _stats, manager_flash

	if not date:
		date = get_business_date(property)
		if period == "yesterday":
			date = add_days(date, -1)
		elif period in ("month", "mtd"):
			from_date = str(date)[:8] + "01"
	# this endpoint's gate stands in for the inner endpoints' own gates,
	# which predate the owner view and leave out some of its roles
	flash = unwrap(manager_flash)(property, str(date), from_date)
	day_period = flash["periods"]["today"]
	mtd_period = flash["periods"]["mtd"]
	fy = _ytd_start(property, date)
	if str(fy) == mtd_period["from_date"]:
		ytd_period = {**mtd_period, "id": "ytd"}
		ytd_stats = flash.get("mtd") or {}
	elif str(fy) == day_period["from_date"]:
		ytd_period = {**day_period, "id": "ytd"}
		ytd_stats = flash.get("today") or {}
	else:
		ytd_period, ytd_stats, _ = _stats(property, fy, str(date), id="ytd")
	periods = {
		"day": day_period,
		"today": day_period,
		"mtd": mtd_period,
		"ytd": ytd_period,
	}
	outstanding, open_folios = _open_folio_totals(property)
	try:
		ar = unwrap(city_ledger_aging)(property)["totals"]
	except frappe.PermissionError:
		# the ERP keeps the receivables and answers no lookup: unknown, never
		# a zero or the hotel app's stale ledger. Handled here, so the screen
		# gets no "kept in the accounting system" pop-up for it.
		frappe.clear_last_message()
		ar = None
	sees_audits = (set(AUDIT_ROLES) | set(ADMIN)) & set(frappe.get_roles())
	from kamra.ledger import _currency_places, _round_currency
	places = _currency_places(property)
	return {
		**flash,
		"currency": day_period["currency"],
		"periods": periods,
		"ytd": ytd_stats,
		"deferred_revenue": day_period["rooms"]["deferral"]["closing"],
		"advances_held": _advances_held(property),
		"exceptions": owner_exceptions(property, date, include_items=True),
		"pending_tariffs": _pending_tariffs(property),
		"property": property,
		"property_name": frappe.db.get_value("Property", property, "property_name"),
		"guest_balances": outstanding,
		"open_folios": open_folios,
		"city_ledger": _round_currency(sum(ar[k] for k in DUE_BUCKETS), places) if ar else None,
		"city_ledger_overdue": ar["overdue"] if ar else None,
		"audits": unwrap(night_audit_history)(property, 5) if sees_audits else None,
	}
