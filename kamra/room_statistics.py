"""Room statistics: rooms sold, rooms by rate category, ADR, RevPAR and
occupancy. Every report computes them here, so the same posted nights give
the same figures in the flash, the night audit report, the owner's briefing,
the dashboards, the budget and the custom reports.

Each rate plan has a category from the property's own list (Settings →
Revenue → Complimentary and house use: rate_categories), and each category
says what it is left out of. The list is seeded with OPERA's rate code
Complimentary and House Use flags and its Manager Report:
- ADR is room revenue over the rooms sold minus comp and house use ("ADR
  minus Comp and House");
- RevPAR is room revenue over the rooms;
- occupancy counts comp and house-use rooms, because they are occupied.
A category left out of a figure adds neither rooms nor revenue to it.

Room revenue is what kamra.ledger books to the Rooms group's room-rate codes:
Room (1000) and Rate Adjustment (1010). A room sold is one booking or shared physical room on one posting
date with a Room line that stands on that date
(folio.STANDS_ON_ITS_DATE).

A stay keeps the category it was booked on (Reservation.rate_category, set
when the stay is put on its plan): OPERA's rate code changes reach no
reservation already booked, and its End of Day statistics stay as the night
closed. Only the configuration privilege (CONFIGURES: the property's
administrators, never the approvers as such) changes a plan's category or
the category and approver settings, and each change is logged.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import frappe

from kamra import revenue_basis as _revenue_basis
from kamra.revenue_basis import ROOM_REVENUE_TYPES

DAY_USE_STAY = getattr(
	_revenue_basis,
	"DAY_USE_STAY",
	"(IFNULL(r.is_day_use,0)=1 AND COALESCE(r.check_out_business_date, r.check_out_date) <= r.check_in_date)",
)

# the figures a category can be left out of
FIGURES = ("adr", "revpar", "occupancy")
# the words a rate_categories line may carry after its category
FLAGS = {"sign-off": "sign_off", "sign off": "sign_off", "no adr": "adr",
         "no revpar": "revpar", "no occupancy": "occupancy"}
# a stay's category as it was booked (blank: booked before categories, the
# default)
STAY_CATEGORY = "IFNULL(r.rate_category, '')"
# a posted room night's category as it was posted (blank: pre-R3 line before
# backfill, falls back to the stay's category)
POSTED_CATEGORY = "COALESCE(NULLIF(fc.rate_category, ''), IFNULL(r.rate_category, ''))"
# USALI 12th Ed day-use ADR numerator decision (R10): day-use revenue counts in
# Rooms Revenue / RevPAR and is excluded from the overnight ADR numerator.
ADR_EXCLUDES_DAY_USE_REVENUE = True


def can_configure() -> bool:
	"""The configuration privilege: who may change a plan's category, the
	categories and their approvers (OPERA keeps rate code configuration and
	comp authorization apart). The property's administrators
	(kamra.authz.ADMIN), whoever the approvers are."""
	from kamra.authz import ADMIN
	return frappe.session.user == "Administrator" or bool(set(ADMIN) & set(frappe.get_roles()))


@dataclass(frozen=True)
class CategoryRules:
	"""A property's rate categories (the first is a plan's when it names
	none), the ones a booking needs a sign-off on, what each is left out of
	and the roles that sign them off."""

	categories: tuple
	sign_off: frozenset
	out_of: dict = field(default_factory=dict)
	approvers: tuple = ()
	require_employee_beneficiary: frozenset = frozenset()
	report_groups: dict = field(default_factory=dict)

	@property
	def default(self) -> str:
		return self.categories[0]

	def canonical(self, value) -> str | None:
		"""The category as the list spells it (blank: the default), or None
		when the property lists no such category."""
		text = " ".join(str(value or "").split())
		if not text:
			return self.default
		return next((c for c in self.categories if c.casefold() == text.casefold()), None)

	def of(self, value) -> str:
		"""A plan's category for the statistics: one the list no longer
		names counts as the default."""
		return self.canonical(value) or self.default

	def counts(self, figure: str, value) -> bool:
		"""A stay on this category counts in `figure` (adr, revpar,
		occupancy)."""
		return self.of(value) not in self.out_of.get(figure, ())


def _seeded(key: str) -> str:
	from kamra.settings import SETTINGS
	return SETTINGS[key][1].default


def parse_rules(raw, approvers=None) -> CategoryRules:
	"""rate_categories (one category a line: "House Use: sign-off, no ADR")
	and rate_category_approvers (one role a line), blank for OPERA's
	defaults. A category listed twice keeps its first line; a word that is
	not a rule is ignored."""
	from kamra.settings import parse_list
	if raw is None or not str(raw).strip():
		raw = _seeded("rate_categories")
	report_groups = {}
	categories, seen, sign_off, employees = [], set(), set(), set()
	out_of: dict[str, set] = {f: set() for f in FIGURES}
	for line in str(raw).splitlines():
		head, _, rules = line.partition(":")
		name = " ".join(head.split())
		if not name or name.casefold() in seen:
			continue
		seen.add(name.casefold())
		categories.append(name)
		# Legacy seeded labels also work without explicit report-group flags.
		for token in (name, *rules.split(",")):
			group = token.strip().casefold()
			if group in ("complimentary", "house use"):
				report_groups[name] = group.replace(" ", "_")
		for word in rules.split(","):
			if word.strip().casefold() == "employee":
				employees.add(name)
				sign_off.add(name)
				continue
			rule = FLAGS.get(" ".join(word.split()).casefold())
			if rule == "sign_off":
				sign_off.add(name)
			elif rule:
				out_of[rule].add(name)
	if not categories:
		return parse_rules(None, approvers)
	if approvers is None or not str(approvers).strip():
		approvers = _seeded("rate_category_approvers")
	return CategoryRules(tuple(categories), frozenset(sign_off),
	                     {f: frozenset(v) for f, v in out_of.items()}, tuple(parse_list(approvers)), frozenset(employees), report_groups)


def category_rules(property: str | None) -> CategoryRules:
	"""The property's rate category rules (Settings → Revenue)."""
	from kamra.settings import get_setting
	return parse_rules(get_setting(property, "rate_categories"),
	                   get_setting(property, "rate_category_approvers"))


def rate_category(property: str | None, rate_plan: str | None) -> str:
	"""A rate plan's category at its property; no plan is the default."""
	rules = category_rules(property)
	value = frappe.db.get_value("Rate Plan", rate_plan, "rate_category") if rate_plan else None
	return rules.of(value)


def occupancy_pct(occupied, rooms) -> float:
	"""Rooms occupied over rooms, in % to one decimal."""
	return round(100 * occupied / rooms, 1) if rooms else 0


def counted_occupied(rules: CategoryRules, occupied, by_category: dict | None) -> int:
	"""The rooms occupied that occupancy counts: `occupied` less the rooms of
	the categories left out of occupancy (by_category: {category: rooms
	occupied}). Every reader of occupancy counts its rooms with this."""
	out = sum(int(n or 0) for c, n in (by_category or {}).items()
	          if not rules.counts("occupancy", c))
	return max(0, int(occupied or 0) - out)


def room_figures(rules: CategoryRules, *, room_revenue, rooms_sold, by_category=None,
                 rooms_occupied=None, occupancy_rooms=0, revpar_rooms=None, currency_places=None,
                 day_use_revenue=0) -> dict:
	"""ADR, RevPAR, occupancy and rooms by category from a period's room
	revenue and rooms.

	Each category carries rooms, posted revenue and occupancy ("occupied"
	defaults to "rooms"). rooms_occupied defaults to the rooms sold (a closed
	date). The occupied rooms are divided by occupancy_rooms, and room
	revenue by revpar_rooms (default occupancy_rooms). Each report passes its
	own denominators: the rooms not out of order, every room, or the room
	nights elapsed."""
	by = by_category or {}

	def left_out(figure: str, what: str) -> float:
		rows = [v for c, v in by.items() if c in rules.out_of.get(figure, ())]
		return sum(v.get(what, 0) for v in rows)

	paid = rooms_sold - left_out("adr", "rooms")
	day_use_excluded = (
		(float(day_use_revenue or 0) - left_out("adr", "day_use_revenue"))
		if ADR_EXCLUDES_DAY_USE_REVENUE
		else 0
	)
	adr_revenue = room_revenue - left_out("adr", "revenue") - day_use_excluded
	occupied = counted_occupied(rules, rooms_sold if rooms_occupied is None else rooms_occupied,
	                            occupied_by_category(by))
	revpar_rooms = occupancy_rooms if revpar_rooms is None else revpar_rooms

	def rate(amount, count):
		if not count:
			return 0
		if currency_places is None:
			return round(amount / count, 0)
		from kamra.ledger import _money, _round_currency
		return _round_currency(_money(amount) / _money(count), currency_places)
	return {
		# each category's rooms occupied: the nights posted, or the house in
		# house on an open date (with_occupied)
		"rooms_by_category": {c: int(occupied_by_category(by).get(c, 0))
		                      for c in rules.categories if c != rules.default},
		"occupancy_pct": occupancy_pct(occupied, occupancy_rooms),
		"adr": rate(adr_revenue, paid) if paid > 0 else 0,
		"revpar": rate(room_revenue - left_out("revpar", "revenue"), revpar_rooms),
	}


def occupied_by_category(by_category: dict | None) -> dict:
	"""{category: rooms occupied} out of a by_category ("occupied", else
	"rooms")."""
	return {c: v.get("occupied", v.get("rooms", 0)) for c, v in (by_category or {}).items()}


def add_rooms(by: dict, category: str, rooms=0, revenue=0.0, occupied=0, day_use_revenue=0.0) -> None:
	row = by.setdefault(category, {"rooms": 0, "revenue": 0.0, "occupied": 0})
	row["rooms"] += int(rooms or 0)
	row["revenue"] += float(revenue or 0)
	row["occupied"] += int(occupied or 0)
	if day_use_revenue:
		row["day_use_revenue"] = float(row.get("day_use_revenue") or 0) + float(day_use_revenue)


def sum_categories(rows) -> dict:
	"""Several periods' by_category as one."""
	out: dict = {}
	for by in rows:
		for category, v in (by or {}).items():
			add_rooms(
				out,
				category,
				v.get("rooms"),
				v.get("revenue"),
				v.get("occupied"),
				day_use_revenue=v.get("day_use_revenue", 0),
			)
	return out


def posted_rooms(property: str, start, end, rules: CategoryRules | None = None, *, exclude_source_refs=(), audit_origin=False) -> dict:
	"""Rooms sold and room revenue posted from start to end (inclusive), in
	total and by rate category, in one query. On a closed date a room sold is
	a room occupied, so each category's "occupied" is its rooms."""
	from kamra.revenue_basis import room_revenue
	rules = rules or category_rules(property)
	result = room_revenue(property, start, end, exclude_source_refs=exclude_source_refs, audit_origin=audit_origin)
	by = {}
	for category, rooms, earned in result["categories"]:
		add_rooms(by, rules.of(category), rooms, earned, rooms)
	for category, _du_rooms, du_rev in result.get("day_use_by_category", ()):
		if du_rev:
			add_rooms(by, rules.of(category), day_use_revenue=du_rev)
	return {"rooms_sold": sum(v["rooms"] for v in by.values()), "by_category": by,
	        "room_revenue": result["earned"], "billed_revenue": result["billed"], "deferral": result["deferral"],
	        "day_use_rooms": result.get("day_use_rooms", 0), "day_use_revenue": result.get("day_use_revenue", 0.0)}


def posted_night_category(property: str | None, reservation: str | None, stay_date) -> str:
	"""The rate category stamped on the standing Room charge for
	(reservation, stay_date), falling back to the stay's current category."""
	rules = category_rules(property)
	if reservation and stay_date:
		from kamra.folio import STANDS_ON_ITS_DATE
		row = frappe.db.sql(
			"""
			SELECT NULLIF(fc.rate_category, '')
			FROM `tabFolio Charge` fc
			WHERE fc.reservation = %(r)s AND fc.charge_type = 'Room'
			  AND COALESCE(fc.stay_date, fc.posting_date) = %(d)s AND """ + STANDS_ON_ITS_DATE + """
			ORDER BY fc.creation DESC LIMIT 1
			""", {"r": reservation, "d": str(stay_date)})
		if row and row[0][0]:
			return rules.of(row[0][0])
	cat = frappe.db.get_value("Reservation", reservation, "rate_category") if reservation else None
	return rules.of(cat)


def stamp_room_rate_category(folio_doc) -> None:
	"""Keep each saved room charge's posted rate category immutable, and stamp
	any newly added Room / Rate Adjustment line from the original posted night
	(for Rate Adjustment with stay_date) or the stay's current rate category."""
	old = None if folio_doc.is_new() else folio_doc.get_doc_before_save()
	old_by_name = {c.name: c for c in (old.charges if old else []) if c.name}
	rules = None
	stay_cache: dict[str, str] = {}
	for c in folio_doc.charges or []:
		prev = old_by_name.get(c.name) if c.name else None
		if prev is not None:
			if prev.get("rate_category"):
				c.rate_category = prev.rate_category
			continue
		if c.charge_type not in ROOM_REVENUE_TYPES or c.get("rate_category"):
			continue
		res_name = c.get("reservation") or folio_doc.get("reservation")
		if not res_name:
			continue
		if c.charge_type == "Rate Adjustment" and c.get("stay_date"):
			c.rate_category = posted_night_category(folio_doc.property, res_name, c.stay_date)
			continue
		if rules is None:
			rules = category_rules(folio_doc.property)
		if res_name not in stay_cache:
			stay_cache[res_name] = rules.of(
				frappe.db.get_value("Reservation", res_name, "rate_category"))
		c.rate_category = stay_cache[res_name]


def stay_categories(rules: CategoryRules, reservations) -> dict:
	"""Each of these stays' rate category, as booked: {reservation:
	category}."""
	if not reservations:
		return {}
	booked = dict(frappe.db.sql(
		"SELECT r.name, " + STAY_CATEGORY + " FROM `tabReservation` r WHERE r.name IN %(r)s",
		{"r": tuple(reservations)}))
	return {name: rules.of(booked.get(name)) for name in reservations}


def in_house_by_category(rules: CategoryRules, property: str, date=None) -> dict:
	"""Rooms in house by rate category, using the lead active sharer's category."""
	out: dict = {}
	seen = set()
	for room, group, category in frappe.db.sql(
			"""
			SELECT COALESCE(NULLIF(r.room, ''), r.name), r.share_group_id, """ + STAY_CATEGORY + """
			FROM `tabReservation` r
			WHERE r.property = %(p)s AND r.status = 'Checked In'
			  AND (%(d)s IS NULL OR r.check_in_date <= %(d)s)
			  AND NOT COALESCE(""" + DAY_USE_STAY + """, 0)
			ORDER BY r.is_share_primary DESC, r.check_in_date, r.name
			""", {"p": property, "d": str(date) if date else None}):
		key = (room,) if group else (room, category)
		if key in seen:
			continue
		seen.add(key)
		category = rules.of(category)
		out[category] = out.get(category, 0) + 1
	return out


def with_occupied(by_category: dict, occupied: dict) -> dict:
	"""by_category with each category's rooms occupied replaced by
	`occupied` ({category: rooms}): the house in house, not the nights
	posted."""
	out = {c: {**v, "occupied": 0} for c, v in (by_category or {}).items()}
	for category, rooms in (occupied or {}).items():
		add_rooms(out, category, occupied=rooms)
	return out


def booked_by_night(rules: CategoryRules, property: str, start, end, statuses, *,
                    day_use: bool = False) -> dict:
	"""Rooms on the books each night from start to end (end excluded), by
	the stays' rate categories: {date: {category: rooms}}. A stay in one of
	`statuses` covers the nights from its arrival to the night before it
	leaves; with day_use a same-day stay covers its own date (as the
	occupancy forecast counts it)."""
	from frappe.utils import add_days, getdate

	from kamra.shares import inventory_key
	leaves = ("GREATEST(r.check_out_date, DATE_ADD(r.check_in_date, INTERVAL 1 DAY))"
	          if day_use else "r.check_out_date")
	start, end = getdate(start), getdate(end)
	out: dict = {}
	seen = set()
	for row in frappe.db.sql(
			"SELECT r.name, r.room, r.share_group_id, r.check_in_date, " + leaves +
			" AS leaves, " + STAY_CATEGORY + """ AS category
			FROM `tabReservation` r
			WHERE r.property = %(p)s AND r.status IN %(st)s
			  AND r.check_in_date < %(e)s AND """ + leaves + """ > %(s)s
			ORDER BY r.is_share_primary DESC, r.check_in_date, r.name""",
			{"p": property, "st": tuple(statuses), "s": str(start), "e": str(end)}, as_dict=True):
		category = rules.of(row.category)
		key = inventory_key(row)
		night = max(getdate(row.check_in_date), start)
		while night < min(getdate(row.leaves), end):
			if (night, key) not in seen:
				seen.add((night, key))
				by = out.setdefault(str(night), {})
				by[category] = by.get(category, 0) + 1
			night = getdate(add_days(night, 1))
	return out


def _day_use_by_date(property: str, start, end, statuses) -> dict[str, int]:
	"""Distinct live day-use room stays per business date in [start, end)."""
	from kamra.shares import inventory_key

	out: dict[str, set] = {}
	for row in frappe.db.sql(
		"""
		SELECT r.name, r.room, r.share_group_id, r.check_in_date
		FROM `tabReservation` r
		WHERE r.property = %(p)s AND r.status IN %(st)s
		  AND r.check_in_date >= %(s)s AND r.check_in_date < %(e)s
		  AND """
		+ DAY_USE_STAY,
		{"p": property, "st": tuple(statuses), "s": str(start), "e": str(end)},
		as_dict=True,
	):
		out.setdefault(str(row.check_in_date), set()).add(inventory_key(row))
	return {day: len(keys) for day, keys in out.items()}


def _forecast_nights_detail(property: str, start, days: int, *, rules: CategoryRules | None = None) -> list[dict]:
	"""Per-night forecast including counted rooms_occupied for dashboard roll-ups."""
	from frappe.utils import add_days, getdate

	from kamra.reservation_state import LIVE_STATUSES
	from kamra.room_supply import supply

	n_days = max(0, int(days or 0))
	if not n_days:
		return []
	rules = rules or category_rules(property)
	first = getdate(start)
	last = getdate(add_days(first, n_days - 1))
	end = getdate(add_days(first, n_days))
	nights = booked_by_night(rules, property, first, end, LIVE_STATUSES, day_use=False)
	day_use_counts = _day_use_by_date(property, first, end, LIVE_STATUSES)
	supply_by_day = {row["date"]: int(row["sellable"]) for row in supply(property, first, last)["days"]}
	rows = []
	for i in range(n_days):
		day = str(getdate(add_days(first, i)))
		by = nights.get(day) or {}
		sold = sum(by.values())
		occupied = counted_occupied(rules, sold, by)
		sellable = supply_by_day.get(day, 0)
		rows.append(
			{
				"date": day,
				"sold": sold,
				"rooms_occupied": occupied,
				"sellable": sellable,
				"occupancy_pct": occupancy_pct(occupied, sellable),
				"day_use_rooms": int(day_use_counts.get(day, 0)),
			}
		)
	return rows


def forecast_nights(property: str, start, days: int, *, rules: CategoryRules | None = None) -> list[dict]:
	"""Canonical on-the-books nights forecast: LIVE_STATUSES, day_use=False,
	per-day room_supply sellable, and property rate-category rules."""
	return [
		{
			"date": row["date"],
			"sold": row["sold"],
			"sellable": row["sellable"],
			"occupancy_pct": row["occupancy_pct"],
			"day_use_rooms": row["day_use_rooms"],
		}
		for row in _forecast_nights_detail(property, start, days, rules=rules)
	]
