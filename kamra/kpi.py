"""Property-currency operating KPIs over inclusive service nights."""

from datetime import timedelta

from frappe.utils import getdate

from kamra import (
	audit_report,
	collection_basis,
	erp_books,
	net_basis,
	outlet_checks,
	outlet_sales,
	room_statistics,
	room_supply,
)
from kamra.business_date import get_business_date
from kamra.ledger import _currency_places, _round_currency
from kamra.pricing import property_currency

_OUTLET_FIELDS = (
	"outlet",
	"food",
	"non_alcoholic_beverage",
	"alcohol",
	"other",
	"unclassified",
	"bills",
	"covers",
	"average_check",
	"item_discount",
	"order_discount",
	"net",
	"tax",
	"gross",
	"tenders",
)
_DEPARTMENTS = {
	"Rooms": "rooms",
	"Food & Beverage": "fnb",
	"Banquets & Catering": "banquets",
	"Other Operated Departments": "other",
}


def sales(property, start, end, *, by_date=False):
	import frappe

	# A frozen audit pack shares its native/bridge reads across sections.
	pack_cache = getattr(frappe.local, "audit_outlet_cache", None)
	external = erp_books.erp_pos_url()
	absent = False
	if external and pack_cache is not None and by_date:
		day = audit_report._outlet_data(property, end, end)
		absent = (day.get("outlet_warning") or {}).get("reason") == "outlet_provider_missing"

	def read(prop, first, last, **options):
		if absent:
			return None
		if not external:
			return audit_report._local_outlets(prop, first, last)
		if pack_cache is not None and not by_date:
			result = audit_report._outlet_data(prop, first, last)
			if result.get("provider_missing"):
				raise ValueError(result["outlet_warning"]["message"])
			return result
		return outlet_checks.outlet_revenue_summary(prop, first, last, **options)

	return outlet_sales.sales(property, start, end, by_date=by_date, reader=read, include_source=True)


def period(property, start, end, *, id="day", outlet_data=None, details=None):
	"""Return a Period v1 payload. Report adapters may collect ancillary breakdowns in details."""
	start, end = getdate(start), getdate(end)
	basis = net_basis.for_property(property)
	inventory = room_supply.supply(property, start, end)
	snapshot = sales(property, start, end) if outlet_data is None else outlet_data
	source = snapshot["_source"]
	refs = snapshot["postings"]
	rules = room_statistics.category_rules(property)

	def posted(first, last):
		return room_statistics.posted_rooms(
			property, first, last, rules, exclude_source_refs=refs, audit_origin=True
		)

	room = posted(start, end)
	open_day = getdate(get_business_date(property))
	by = room["by_category"]
	if end >= open_day:
		closed = posted(start, open_day - timedelta(days=1))["by_category"] if start < open_day else {}
		occupied = room_statistics.occupied_by_category(closed)
		day = max(start, open_day)
		while day <= end:
			for category, n in room_statistics.in_house_by_category(rules, property, day).items():
				occupied[category] = occupied.get(category, 0) + n
			day += timedelta(days=1)
		by = room_statistics.with_occupied(by, occupied)
	counts = room_statistics.occupied_by_category(by)
	places = _currency_places(property)
	sellable = inventory["sellable"]
	figures = room_statistics.room_figures(
		rules,
		room_revenue=room["room_revenue"],
		rooms_sold=room["rooms_sold"],
		rooms_occupied=sum(counts.values()),
		by_category=by,
		occupancy_rooms=sellable,
		currency_places=places,
		day_use_revenue=room.get("day_use_revenue", 0),
	)
	tree, bridge = audit_report._department_tree(
		property,
		start,
		end,
		refs,
		room,
		source["outlets"],
		audit_report._banquets(property, start, end),
		places,
	)
	departments = [{**row, "key": _DEPARTMENTS[row["name"]]} for row in tree if row["name"] in _DEPARTMENTS]
	allowances = bridge["allowance_breakdown"]
	total = _round_currency(sum(r["net"] for r in departments) + sum(allowances.values()), places)
	transfer_details = [] if details is not None else None
	receipts = collection_basis.collections(
		property, start, end, outlet_payments=source, transfer_details=transfer_details
	)
	projected = None
	if start == end == open_day:
		from kamra.reports import _projected_room_revenue

		projected = _projected_room_revenue(property, str(start), sellable)
	warning = outlet_checks.outlet_warning("outlet_provider_failed") if snapshot.get("reason") else None
	if details is not None:
		day_use_excluded = (
			(
				float(room.get("day_use_revenue", 0) or 0)
				- sum(by[c].get("day_use_revenue", 0) for c in rules.out_of.get("adr", ()) if c in by)
			)
			if room_statistics.ADR_EXCLUDES_DAY_USE_REVENUE
			else 0
		)
		details.update(
			by_category=by,
			rooms_by_category=figures["rooms_by_category"],
			receipts=receipts,
			transfer_details=transfer_details,
			outlet_warning=warning,
			paid_rooms=room["rooms_sold"]
			- sum(by[c]["rooms"] for c in rules.out_of.get("adr", ()) if c in by),
			adr_revenue=room["room_revenue"]
			- sum(by[c]["revenue"] for c in rules.out_of.get("adr", ()) if c in by)
			- day_use_excluded,
			revpar_revenue=room["room_revenue"]
			- sum(by[c]["revenue"] for c in rules.out_of.get("revpar", ()) if c in by),
		)
	net_warnings = [
		f"{w['code']}: {w['message']}"
		for w in (*basis.warnings, *net_basis.missing_si_warnings(property, start, end, basis))
	]
	return {
		"id": id,
		"from_date": str(start),
		"to_date": str(end),
		"status": "closed" if end < open_day else "open",
		"currency": property_currency(property),
		"revenue_basis": net_basis.describe(basis),
		"supply": {k: v for k, v in inventory.items() if k != "days"},
		"rooms": {
			"sold": room["rooms_sold"],
			"occupied": room_statistics.counted_occupied(rules, sum(counts.values()), counts),
			"earned": room["room_revenue"],
			"billed": room["billed_revenue"],
			"deferral": room["deferral"],
			"day_use_rooms": room.get("day_use_rooms", 0),
			"day_use_revenue": room.get("day_use_revenue", 0),
			**{k: figures[k] for k in ("occupancy_pct", "adr", "revpar")},
		},
		"departments": departments,
		"outlets": [{k: r[k] for k in _OUTLET_FIELDS} for r in snapshot["outlets"]],
		"allowances": allowances,
		"total_revenue": total,
		"trevpar": _round_currency(total / sellable, places) if sellable else 0,
		"collections": {
			k: receipts[k] for k in ("front_desk", "outlets", "total", "opening_receipts", "transfers")
		},
		"projected": projected,
		"warnings": [
			*snapshot["warnings"],
			*bridge["warnings"],
			*net_warnings,
			*(
				r.get("message") or (f"{r['reason']}: {r['mode']}" if r.get("mode") else r["reason"])
				for r in receipts["warnings"]
			),
		],
	}


def portfolio(properties, start, end):
	"""Aggregate numerators and room nights separately for each currency."""
	totals = {}
	for prop in dict.fromkeys(properties):
		details = {}
		p = period(prop, start, end, details=details)
		currency = p["currency"]
		row = totals.setdefault(
			currency,
			dict.fromkeys(
				("occupied", "sellable", "paid_rooms", "adr_revenue", "revpar_revenue", "total_revenue"), 0
			),
		)
		row["occupied"] += p["rooms"]["occupied"]
		row["sellable"] += p["supply"]["sellable"]
		row["total_revenue"] += p["total_revenue"]
		for key in ("paid_rooms", "adr_revenue", "revpar_revenue"):
			row[key] += details[key]
	from kamra.pricing import _minor_unit

	for currency, row in totals.items():
		for rate, numerator, denominator in (
			("adr", "adr_revenue", "paid_rooms"),
			("revpar", "revpar_revenue", "sellable"),
			("trevpar", "total_revenue", "sellable"),
		):
			row[rate] = (
				_round_currency(row[numerator] / row[denominator], _minor_unit(currency))
				if row[denominator]
				else 0
			)
		row["occupancy_pct"] = room_statistics.occupancy_pct(row["occupied"], row["sellable"])
	return totals
