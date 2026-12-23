"""Kamra's pricing engine.

Deterministic by design: agents and humans both get quotes from this module;
no LLM ever computes money. Resolution order per night:
  season-adjusted occupancy rate -> long-stay discount (guardrail floor)
  -> rate-plan modifier (or an agreed / contract rate) -> the desk's
  reservation discount -> meal plan -> voucher discount -> tax.

A rate plan may derive from a base plan (OPERA Cloud Base Rates / Derived
Rates): the base's price first, then the derived plan's own modifier, with
the plan's rounding step (SAP rounding DIFF) on the price the guest sees.
"""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from typing import NamedTuple

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, flt, getdate, nowdate

from kamra.branding import product_name
from kamra.localization import default_currency, pack_for
from kamra.ownership import local_only, require_local_fiscal


def _dec(v) -> Decimal:
	return Decimal(str(v or 0))


# OPERA Cloud Rate Code "Exchange Type": when a foreign contract's rate is fixed.
DEFAULT_FX_LOCK = "Fixed at Reservation"
ROUNDING_MODES = {"Nearest": ROUND_HALF_UP, "Up": ROUND_CEILING, "Down": ROUND_FLOOR}
# The most rate plans one derivation chain may hold, its root base included.
RATE_PLAN_CHAIN_LIMIT = 5

# Authoritative Reservation price-determination inputs (SAP condition-record key model).
# Kept in 1:1 parity with hospitality-tariffs@11 `Kamra Tariff Resolve` and kamra#32's
# reservation-discount inputs so Kamra's pricing engine and tariff guards cannot drift apart.
PRICE_DETERMINATION_GUARDED_FIELDS: tuple[tuple[str, str], ...] = (
	("property", "str"),
	("room_type", "str"),
	("rate_plan", "str"),
	("company", "str"),
	("group_booking", "str"),
	("meal_plan", "str"),
	("voucher", "str"),
	("adults", "int"),
	("children", "int"),
	("infants", "int"),
	("extra_beds", "int"),
	("pets", "int"),
	("is_day_use", "int"),
	("fixed_rate", "int"),
	("auto_price", "int"),
	("agreed_rate", "flt"),
	("over_capacity_charge", "flt"),
	("discount_type", "str"),
	("discount_value", "flt"),
	("discount_currency", "str"),
	("planned_check_in_time", "day_use_time"),
	("planned_check_out_time", "day_use_time"),
	("occupants", "occupant_ages"),
	("night_rates", "night_rates"),
)
PRICE_DETERMINATION_DATE_FIELDS: tuple[str, ...] = ("check_in_date", "check_out_date")
PRICE_DETERMINATION_SNAPSHOT_FIELDS: tuple[str, ...] = ("contract_tariff",)
PRICE_DETERMINATION_FIELDS: frozenset[str] = frozenset(
	[name for name, _kind in PRICE_DETERMINATION_GUARDED_FIELDS]
	+ list(PRICE_DETERMINATION_DATE_FIELDS)
	+ list(PRICE_DETERMINATION_SNAPSHOT_FIELDS)
)


class RatePlanChainError(frappe.ValidationError):
	"""A rate plan's base plans loop back to it or run too deep."""


def _minor_unit(currency: str | None) -> int:
	"""ISO 4217 decimals of a currency (CLDR data, as payment rounding uses)."""
	if not currency:
		return 2
	from babel.numbers import get_currency_precision
	return get_currency_precision(currency)


def rate_quantum(property: str | None = None, currency: str | None = None) -> Decimal:
	"""Currency minor-unit quantum (1 for UGX/JPY, 0.01 for USD, 0.001 for KWD)."""
	resolved = currency or (property_currency(property) if property else None)
	return Decimal(1).scaleb(-_minor_unit(resolved))


def round_rate_amount(amount, step, mode: str = "Nearest", currency: str | None = None) -> Decimal:
	"""A price rounded the way its rate plan says.

	`step` is the multiple to round to, for example 1,000 or 5,000 in a
	currency with no cents. A step of 0 rounds to the currency's ISO 4217
	minor unit: whole units for UGX or JPY, cents for USD, two decimals
	without a currency. Nearest rounds half up; Up and Down go to the
	higher or lower multiple."""
	rounding = ROUNDING_MODES.get(mode or "Nearest")
	if rounding is None:
		frappe.throw(_("Rounding mode must be Nearest, Up or Down."))
	step = _dec(step)
	if not step.is_finite() or step < 0:
		frappe.throw(_("The rounding step cannot be negative."))
	amount = _dec(amount)
	if step:
		return (amount / step).quantize(Decimal(1), rounding=rounding) * step
	return amount.quantize(Decimal(1).scaleb(-_minor_unit(currency)), rounding=rounding)


def resolve_rate_plan_chain(rate_plan) -> list:
	"""A rate plan and the base plans it derives from, root first - the
	order their modifiers apply. Takes a plan name or a Rate Plan document
	(an unsaved one too). A plan whose bases loop back to it is refused, and
	so is a chain of more than RATE_PLAN_CHAIN_LIMIT plans."""
	plan = frappe.get_doc("Rate Plan", rate_plan) if isinstance(rate_plan, str) else rate_plan
	chain = [plan]
	seen = {plan.name} if plan.name else set()
	while chain[0].get("base_rate_plan"):
		base = chain[0].base_rate_plan
		if base in seen:
			frappe.throw(_("The base rate plans of {0} loop back to it. Choose a base plan that does not "
			               "derive from it.").format(plan.get("rate_plan_name") or plan.name), RatePlanChainError)
		if len(chain) >= RATE_PLAN_CHAIN_LIMIT:
			frappe.throw(_("A rate plan can derive through at most {0} plans.").format(RATE_PLAN_CHAIN_LIMIT),
			             RatePlanChainError)
		seen.add(base)
		chain.insert(0, frappe.get_doc("Rate Plan", base))
	return chain


def property_currency(property: str) -> str:
	return frappe.get_cached_doc("Property", property).currency or default_currency(pack_for(property))


def _tariff_price_list_currency(plan) -> str | None:
	"""The currency of a rate plan's linked tariff Price List, if any."""
	price_list = plan.get("custom_tariff_price_list")
	if not price_list or not frappe.db.exists("DocType", "Price List"):
		return None
	return frappe.db.get_value("Price List", price_list, "currency") or None


def rate_plan_currency(chain: list) -> str:
	"""A plan's currency: its own, else its linked tariff price list's,
	else its nearest base plan's, else the property's."""
	for plan in reversed(chain):
		if plan.get("currency"):
			return plan.currency
		list_currency = _tariff_price_list_currency(plan)
		if list_currency:
			return list_currency
	return property_currency(chain[-1].property)


def _fx_stale_window() -> int:
	"""Days a published rate stays valid: ERPNext Accounts Settings.stale_days, at least 1."""
	if not frappe.db.exists("DocType", "Accounts Settings") or not frappe.get_meta(
			"Accounts Settings").has_field("stale_days"):
		return 1
	return max(1, cint(frappe.db.get_single_value("Accounts Settings", "stale_days")))


def workflow_state_field(doctype: str) -> str | None:
	return frappe.db.get_value("Workflow", {"document_type": doctype, "is_active": 1}, "workflow_state_field")


def posting_fx_rate(property: str, currency: str, on_date=None) -> tuple[Decimal, str] | None:
	"""The governed selling rate for one foreign unit in the property's
	currency on a date (never later than the business date), read the way
	the tariff resolver reads it (hospitality_tariffs.tariff_rate, SAP OB08
	valid-from): the latest ERPNext Currency Exchange row on or before that
	date and within Accounts Settings.stale_days. Only the rate - a contract
	is never re-priced here. (rate, its date), or None without exactly one
	positive row on that latest date."""
	from kamra.business_date import get_business_date

	home = property_currency(property)
	if not currency or currency == home:
		return Decimal(1), str(getdate(on_date or get_business_date(property)))
	if not frappe.db.exists("DocType", "Currency Exchange"):
		return None
	business = getdate(get_business_date(property))
	day = min(getdate(on_date), business) if on_date else business
	filters = {
		"from_currency": currency, "to_currency": home, "for_selling": 1,
		"date": ["between", [str(add_days(day, 1 - _fx_stale_window())), str(day)]]}
	state = workflow_state_field("Currency Exchange")
	if state:
		filters[state] = "Approved"
	rows = frappe.get_all("Currency Exchange", fields=["exchange_rate", "date"], filters=filters)
	latest = max((str(getdate(row.date)) for row in rows), default=None)
	rows = [row for row in rows if latest and str(getdate(row.date)) == latest]
	if len(rows) != 1 or _dec(rows[0].exchange_rate) <= 0:
		return None
	return _dec(rows[0].exchange_rate), latest


def posting_fx_status(property: str, currency: str, day):
	"""Explain an unusable quote without ever exposing it as a posting rate."""
	quote = posting_fx_rate(property, currency, day)
	home = property_currency(property)
	record = {"currency": currency, "to_currency": home, "rate": None, "date": None,
	          "stale_days": None, "workflow_state": None, "status": "Missing"}
	if currency == home:
		record.update(rate=1, date=str(day), stale_days=0, status="Available")
		return record
	if not frappe.db.exists("DocType", "Currency Exchange"):
		return record
	state = workflow_state_field("Currency Exchange")
	if quote:
		rate, effective = quote
		record.update(rate=float(rate), date=effective, status="Available",
		              stale_days=date_diff(day, effective), workflow_state="Approved" if state else None)
		return record
	filters = {"from_currency": currency, "to_currency": home, "for_selling": 1, "date": ["<=", day]}
	latest = frappe.get_all("Currency Exchange", filters=filters, fields=["date"] + ([state] if state else []),
	                        order_by="date desc, creation desc", limit=1)
	if latest:
		row = latest[0]
		age = date_diff(day, row.date)
		status = "Invalid"
		if state and row.get(state) != "Approved":
			status = "Unapproved"
		elif age >= _fx_stale_window():
			status = "Stale"
		record.update(date=str(row.date), stale_days=age, workflow_state=row.get(state) if state else None, status=status)
	return record


def rate_plan_fx_policy(rate_plan: str | None) -> str:
	"""The plan's exchange-rate lock; Fixed at Reservation when unset."""
	if not rate_plan:
		return DEFAULT_FX_LOCK
	return frappe.db.get_value("Rate Plan", rate_plan, "fx_lock_policy") or DEFAULT_FX_LOCK


def reservation_fx_policy(reservation) -> str:
	"""The exchange-rate lock a stay follows: the one its booking fixed in
	its contract snapshot, else its rate plan's. An OTA booking the OTA
	collects (prepaid or a virtual card) is fixed at reservation whatever its
	plan says (channel_manager); every other stay follows its rate plan."""
	return saved_contract_tariff(reservation).get("fx_lock_policy") or rate_plan_fx_policy(reservation.get("rate_plan"))


def contract_local_amount(rate_plan, nightly, fx_rate, home_currency) -> Decimal:
	"""A contract amount in the posting currency: converted at `fx_rate` and rounded as the plan rounds."""
	return round_rate_amount(_dec(nightly) * _dec(fx_rate), rate_plan.get("rounding_step"),
	                         rate_plan.get("rounding_mode") or "Nearest", home_currency)


def pet_charge_amount(prop, pets: int, nights: int) -> Decimal:
	"""What the property charges for this many pets over the stay, before
	tax. Per stay by default - most homestays charge once per pet, not per
	night - with Per night for the ones that price it like a room."""
	pets = max(0, cint(pets))
	if not pets:
		return Decimal(0)
	if not cint(prop.get("pets_allowed")):
		frappe.throw("This property does not accept pets.")
	amount = _dec(prop.get("pet_charge")) * pets
	if (prop.get("pet_charge_basis") or "Per stay") == "Per night":
		amount *= max(cint(nights), 1)
	return amount


def small_group_allows_stay(rt, check_in, check_out) -> bool:
	"""Does the small-group rate survive this particular stay?

	Properties that price small parties per head usually mean it midweek
	only, and treat a stay that touches a weekend as a weekend stay
	throughout - you cannot have two nights of a villa at the per-head rate
	because the first one happened to be a Thursday. `small_group_whole_stay`
	says so: every night has to fall on a small-group day, or the rate is off
	for the whole booking.

	Off (the default), each night is judged on its own, which is what a
	property wanting a simple midweek discount expects.
	"""
	if not rt.get("small_group_whole_stay"):
		return True
	days = rt.get("small_group_days")
	if not days:
		return True
	nights = max(1, int(date_diff(check_out, check_in) or 0))
	return all(
		days_cover(days, getdate(add_days(check_in, i)).strftime("%a").lower())
		for i in range(nights)
	)


def _small_group_rate(rt, adults: int, date=None) -> Decimal | None:
	"""Per-person rate for a party smaller than the room type's small-group
	threshold, or None when the rule does not apply.

	Whole-place lets (villas, homestays) often price a small midweek party
	per head rather than charging the full house rate - "under 5 guests, 4,000
	each". Kamra's standard model only ever ADDS for guests beyond base
	occupancy, so without this a party of three pays the eight-person rate.

	`small_group_days` scopes the rule to the days it applies on (blank = every
	day), which is what keeps a midweek-only rule from undercutting the weekend
	house rate. With no date in hand the rule is treated as day-agnostic.
	"""
	threshold = int(rt.get("small_group_max_adults") or 0)
	per_adult = _dec(rt.get("small_group_price_per_adult"))
	if not threshold or not per_adult or adults >= threshold:
		return None
	if date is not None and not days_cover(
			rt.get("small_group_days"), getdate(date).strftime("%a").lower()):
		return None
	return adults * per_adult


def _extra_adult_charge(rt, adults: int) -> Decimal:
	"""What guests beyond the base occupancy add, up to the room's capacity.

	The rate card only covers the room as sold - base occupancy plus the
	extra adults it can take. Anyone beyond the stated capacity is there by
	arrangement, on a mattress on the floor, and what they cost is agreed
	with the guest rather than read off a rate card. That amount lives on the
	booking (`over_capacity_charge`), so the engine stops at capacity and does
	not invent a price for people it was never asked about.
	"""
	base = int(rt.base_occupancy or 2)
	cap = int(rt.get("adults_capacity") or 0)
	billable = min(adults, cap) if cap else adults
	extra = max(0, billable - base)
	return extra * _dec(rt.extra_adult_price)


def occupancy_rate(rt, adults: int, children: int, date=None,
                   allow_small_group: bool = True) -> Decimal:
	"""Nightly room rate for a party, from Room Type occupancy pricing.

	`date` is optional and only used by the small-group rule, so every existing
	caller keeps its behaviour; pass the night being priced to honour
	`small_group_days`. `allow_small_group=False` switches that rate off for
	the whole stay - see small_group_allows_stay().
	"""
	room, extra = _occupancy_parts(rt, adults, children, date, allow_small_group)
	return room + extra


def extra_person_charge(rt, adults: int, children: int, date=None,
                        allow_small_group: bool = True) -> Decimal:
	"""The part of occupancy_rate() that extra adults and children add
	(OPERA Extra Adult / Extra Child). A per-head small-group price has none."""
	return _occupancy_parts(rt, adults, children, date, allow_small_group)[1]


def _occupancy_parts(rt, adults: int, children: int, date=None,
                     allow_small_group: bool = True) -> tuple[Decimal, Decimal]:
	"""occupancy_rate() as (the room as sold, what extra guests add)."""
	adults = max(1, int(adults or 1))
	children = int(children or 0)

	# Where children fill the base occupancy alongside adults, they also
	# decide whether the party is a small group: four adults and two children
	# are six guests, not a party of four with two extras.
	counts_children = bool(rt.get("children_within_base_occupancy"))
	guests = adults + children if counts_children else adults
	small = _small_group_rate(rt, guests, date) if allow_small_group else None
	if small is not None and counts_children:
		return small, Decimal(0)  # every guest, child or adult, is in the per-head price
	if small is not None:
		room, extra = small, Decimal(0)
	elif adults == 1 and rt.single_occupancy_price:
		room, extra = _dec(rt.single_occupancy_price), Decimal(0)
	else:
		room, extra = _dec(rt.base_price), _extra_adult_charge(rt, adults)

	# children between free_child_age and child_age_limit pay child_price;
	# the API treats older children as adults upstream.
	return room, extra + _child_charge(rt, adults, children, priced_per_head=small is not None)


def _child_charge(rt, adults: int, children: int,
                  priced_per_head: bool = False) -> Decimal:
	"""What the children in a party add to the nightly rate.

	By default every child is charged, which suits a room sold per person.
	A whole-place let is different: the rate buys the house up to its base
	occupancy, so a family of six adults and two children in a house that
	sleeps eight has already paid for all eight - charging the children again
	bills the same beds twice. `children_within_base_occupancy` switches to
	that reading, where children fill the base occupancy alongside adults and
	only the guests beyond it are charged.

	A small-group rate is already per head, so every child is charged there
	whichever way the flag is set.
	"""
	per_child = _dec(rt.child_price)
	if not children or not per_child:
		return Decimal(0)
	if priced_per_head or not rt.get("children_within_base_occupancy"):
		return children * per_child
	base = int(rt.base_occupancy or 2)
	# adults take the base occupancy first; children fill what is left
	free_seats = max(0, base - adults)
	return max(0, children - free_seats) * per_child


def party_by_age(rt, adults: int, child_ages) -> tuple[int, int, int]:
	"""Split a party's children by the room type's age bands.

	Returns (adults, children, infants). A child at or under `free_child_age`
	is an infant: free, and not counted toward the price tier or the room's
	capacity. Above `child_age_limit` a child is charged as an adult.
	"""
	free_age = rt.get("free_child_age")
	free_age = 5 if free_age is None else int(free_age)
	limit = rt.get("child_age_limit")
	limit = 11 if limit is None else int(limit)
	ages = [int(a) for a in (child_ages or []) if str(a).strip() != ""]
	infants = sum(1 for a in ages if a <= free_age)
	older = sum(1 for a in ages if a > limit)
	return (int(adults or 0) + older, len(ages) - infants - older, infants)


def capacity_overflow(cap, adults: int, children: int,
                      extra_guests: int = 0) -> tuple[int, int]:
	"""(guests above what the room sleeps, extra guests it may take).

	Guests above capacity arrive either as extra guests on top of a full room
	or, from older bookings and API callers, counted inside adults or
	children - never both, so the two are not added.

	`max_total_occupants` (when set) caps adults + children together, so a
	room that sleeps 6 adults or 6 children still refuses 6 + 1 (#342).
	"""
	cap_a = int(cap.get("adults_capacity") or 0)
	cap_c = int(cap.get("children_capacity") or 0)
	overflow = ((max(0, int(adults or 0) - cap_a) if cap_a else 0)
	            + (max(0, int(children or 0) - cap_c) if cap_c else 0))
	max_total = int(cap.get("max_total_occupants") or 0)
	if max_total:
		total = int(adults or 0) + int(children or 0)
		overflow = max(overflow, max(0, total - max_total))
	return max(int(extra_guests or 0), overflow), int(cap.get("max_extra_beds") or 0)


def forecast_sold_rooms(property: str, date,
                        exclude: str | None = None) -> int:
	"""Number of rooms sold for a night (live Confirmed / Checked In bookings,
	deduplicating shared rooms)."""
	return int(
		frappe.db.sql(
			"""SELECT COUNT(DISTINCT CASE WHEN IFNULL(share_group_id, '') != ''
			                            AND IFNULL(room, '') != ''
			                       THEN CONCAT('room:', room) ELSE CONCAT('stay:', name) END)
			   FROM `tabReservation`
			   WHERE property = %(p)s AND status IN ('Confirmed', 'Checked In')
			     AND name != %(x)s
			     AND check_in_date <= %(d)s
			     AND GREATEST(check_out_date,
			                  DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(d)s""",
			{"p": property, "d": str(date), "x": exclude or ""},
		)[0][0]
		or 0
	)


def forecast_occupancy(property: str, date,
                       exclude: str | None = None) -> float:
	"""Property occupancy for a future date: live reservations covering that
	night over sellable rooms. This is the demand signal hurdle tiers key on.

	`exclude` leaves one reservation out - re-quoting a saved booking must
	not count the booking itself, or an amendment would price against a
	house the original booking never saw."""
	from kamra.room_supply import supply

	total = supply(property, date, date)["sellable"]
	if not total:
		return 0.0
	sold = forecast_sold_rooms(property, date, exclude=exclude)
	return round(sold / total * 100, 1)


def demand_tier(property: str, room_type: str, date,
                occupancy: float | None = None) -> dict | None:
	"""The active hurdle tier for a date: the highest occupancy threshold the
	forecast has crossed (room-type-specific rows beat property-wide ones).
	Returns {occupancy, occupancy_from, premium_pct, min_rate} or None."""
	occ = forecast_occupancy(property, date) if occupancy is None else occupancy
	rows = frappe.get_all(
		"Hurdle Rate",
		filters={"property": property, "disabled": 0,
		         "occupancy_from": ("<=", occ),
		         "room_type": ("in", [room_type, "", None])},
		fields=["room_type", "occupancy_from", "premium_pct", "min_rate"],
		order_by="occupancy_from desc")
	if not rows:
		return None
	specific = [r for r in rows if r.room_type == room_type]
	t = specific[0] if specific else rows[0]
	return {"occupancy": occ, "occupancy_from": float(t.occupancy_from),
	        "premium_pct": float(t.premium_pct or 0),
	        "min_rate": float(t.min_rate or 0)}


def demand_adjust(property: str, room_type: str, date, rate: Decimal,
                  occupancy: float | None = None) -> tuple[Decimal, dict | None]:
	"""Apply the active demand tier: premium % on top of the season rate,
	then the hurdle floor - the rate never sells below the tier's minimum."""
	tier = demand_tier(property, room_type, date, occupancy)
	if not tier:
		return rate, None
	rate = rate * (Decimal(1) + _dec(tier["premium_pct"]) / Decimal(100))
	if tier["min_rate"] and rate < _dec(tier["min_rate"]):
		rate = _dec(tier["min_rate"])
	return rate, tier


def days_cover(days_of_week: str | None, day_abbr: str) -> bool:
	"""Does a comma-separated day list cover this weekday?

	A blank list runs every day; otherwise the weekday has to be listed, with
	the weekend/weekday shorthands expanded. Shared by seasons, rate
	guardrails and small-group pricing so all three read a day list the same
	way - note that "weekend" means Sat+Sun, so a property whose weekend is
	Fri+Sat spells the days out.
	"""
	if not days_of_week:
		return True
	normalized_days = set()
	for d in (x.strip().lower() for x in str(days_of_week).split(",")):
		if d in ("weekend", "weekends"):
			normalized_days.update(["sat", "sun"])
		elif d in ("weekday", "weekdays"):
			normalized_days.update(["mon", "tue", "wed", "thu", "fri"])
		else:
			normalized_days.add(d[:3])
	return day_abbr in normalized_days


def rail_for_day(guardrails, room_type: str | None, day_abbr: str):
	"""The rate guardrail that governs this weekday, or None. The most
	specific rail wins: room-type + days, then room-type, then
	property-wide + days, then property-wide."""
	ranked = [((1 if g.room_type == room_type else 0,
	            1 if g.days_of_week else 0), g)
	          for g in guardrails if (not g.room_type or g.room_type == room_type) and days_cover(g.days_of_week, day_abbr)]
	return max(ranked, key=lambda x: x[0])[1] if ranked else None


def long_stay_rule(property: str, room_type: str, nights: int):
	"""The Long Stay Discount a stay of `nights` earns, or None.

	The highest tier the stay reaches wins (7+ nights 10% and 28+ nights
	25%: a 30-night stay gets 25%); at the same tier a room-type rule beats
	a house-wide one."""
	if nights < 1:
		return None
	rules = frappe.get_all(
		"Long Stay Discount",
		filters={"property": property, "disabled": 0,
		         "min_nights": ("<=", nights),
		         "room_type": ("in", [room_type, "", None])},
		fields=["name", "min_nights", "discount_percent", "room_type"])
	if not rules:
		return None
	return max(rules, key=lambda r: (int(r.min_nights or 0),
	                                 1 if r.room_type else 0))


def _season_covers_day(season, day_abbr: str) -> bool:
	return days_cover(season.days_of_week, day_abbr)


def active_season(property: str, date, room_type: str | None = None):
	"""The season that prices `date` for this room type, or None.

	A season that names a room type moves only that room type's rate; one
	with the field left blank is house-wide - "blank = all", as the Seasons
	form says. The room-type season wins over a house-wide one and priority
	breaks the tie inside each group, the same most-specific-wins rule the
	rate guardrails use. Called without a room_type only house-wide seasons
	apply, so one room type's rate can never be charged for another.
	"""
	seasons = frappe.get_all(
		"Season",
		filters={
			"property": property,
			"disabled": 0,
			"start_date": ("<=", date),
			"end_date": (">=", date),
			"room_type": ("in", [room_type, "", None]),
		},
		fields=["name", "season_name", "adjustment_type", "adjustment_value",
		        "days_of_week", "room_type", "priority"],
		order_by="priority desc",
	)
	if not seasons:
		return None

	from frappe.utils import getdate
	day_abbr = getdate(date).strftime("%a").lower()
	todays = [s for s in seasons if _season_covers_day(s, day_abbr)]
	if not todays:
		return None

	# most specific wins, then priority - `todays` is already priority desc,
	# so max() keeps the highest-priority season within each group
	return max(todays, key=lambda x: (1 if x.room_type else 0,
	                                  float(x.priority or 0)))


def season_adjust(property: str, date, base: Decimal,
                  room_type: str | None = None) -> Decimal:
	"""Apply the active season covering `date` for this room type."""
	s = active_season(property, date, room_type)
	if not s:
		return base
	v = _dec(s.adjustment_value)
	if s.adjustment_type == "Percent":
		return base * (Decimal(1) + v / Decimal(100))
	if s.adjustment_type == "Amount":
		return base + v
	return v  # Absolute


def active_holiday_package(property: str, check_in, check_out,
                           room_type: str | None = None):
	"""The active Holiday Package that prices this stay, or None.

	A stay qualifies for a holiday package when:
	1. At least one billed night overlaps the package window.
	2. A room-type specific package beats a house-wide package, with priority breaking ties.
	"""
	from frappe.utils import add_days, date_diff, getdate

	nights = max(1, int(date_diff(check_out, check_in) or 0))
	last_night = add_days(check_in, nights - 1)

	packages = frappe.get_all(
		"Holiday Package",
		filters={
			"property": property,
			"disabled": 0,
			"start_date": ("<=", last_night),
			"end_date": (">=", check_in),
			"room_type": ("in", [room_type, "", None]),
		},
		fields=["name", "package_name", "room_type", "start_date", "end_date",
		        "package_nights", "minimum_nights", "extra_night_percent", "extra_night_price",
		        "price_1_pax", "price_2_pax", "price_3_pax",
		        "price_4_pax", "price_5_pax", "extra_adult_price", "child_price",
		        "flyer_image", "ota_strategy", "ota_daily_rate", "advance_percent",
		        "non_refundable", "inclusions", "priority"],
		order_by="priority desc",
	)
	if not packages:
		return None

	valid = []
	for p in packages:
		# If any night of the stay falls within the package window [start_date, end_date], the package applies
		if getdate(check_in) <= getdate(p.end_date) and getdate(last_night) >= getdate(p.start_date):
			valid.append(p)

	if not valid:
		return None

	return max(valid, key=lambda x: (1 if x.room_type else 0, float(x.priority or 0)))


def package_covering_date(property: str, date, room_type: str | None = None):
	"""The Holiday Package covering this single date, or None."""
	packages = frappe.get_all(
		"Holiday Package",
		filters={
			"property": property,
			"disabled": 0,
			"start_date": ("<=", date),
			"end_date": (">=", date),
			"room_type": ("in", [room_type, "", None]),
		},
		fields=["name", "package_name", "room_type", "start_date", "end_date",
		        "package_nights", "minimum_nights", "extra_night_percent", "extra_night_price",
		        "price_1_pax", "price_2_pax", "price_3_pax",
		        "price_4_pax", "price_5_pax", "extra_adult_price", "child_price",
		        "flyer_image", "ota_strategy", "ota_daily_rate", "priority"],
		order_by="priority desc",
	)
	if not packages:
		return None
	return max(packages, key=lambda x: (1 if x.room_type else 0, float(x.priority or 0)))


def room_gst_rate(property: str, room_type_doc, nightly_rate: Decimal) -> Decimal:
	"""Room-night tax rate, resolved by the property's localization pack
	(India = GST slab/fixed; other countries = their own). Kept named
	room_gst_rate for its many callers; the logic lives in the pack."""
	from kamra.localization import pack_for
	return pack_for(property).calculate_room_tax(
		property, room_type_doc, nightly_rate)


def rates_include_tax(property: str | None) -> bool:
	if not property:
		return False
	return bool(frappe.get_cached_doc("Property", property).get("rates_include_tax"))


def selling_currency(property: str | None) -> str | None:
	"""The currency a property prices in: its own, else its country pack's."""
	if not property:
		return None
	from kamra.localization import default_currency, pack_for
	return frappe.get_cached_doc("Property", property).currency or default_currency(pack_for(property))


def night_rate_places(property: str | None) -> int:
	"""The decimals a booking's locked night rate keeps: the ISO 4217 minor
	unit of the property's currency (three for KWD), never fewer than two.
	The net share of a tax-inclusive price is not a whole UGX: 127,118.64 of
	a 150,000 night at 18%, where 127,119 would bill 150,000.42."""
	return max(2, _minor_unit(selling_currency(property)))


def stay_season_rules(property: str, check_in, check_out,
                      room_type: str | None = None, *, billing_types_by_date=None) -> dict:
	"""The strictest season rules a stay runs into.

	Peak dates carry more than a price: New Year wants a two-night minimum,
	December wants no refunds. Those live on the Season that already prices
	the date, so one record covers the whole rule rather than a separate
	calendar nobody remembers to update.

	Returns the longest minimum stay any covered night asks for, whether any
	of them is non-refundable or wants full payment on booking, whether one
	switches the small-group rate off, and the holiday the stay touches.
	"""
	nights = max(1, int(date_diff(check_out, check_in) or 0))
	seasons = frappe.get_all(
		"Season",
		filters={"property": property, "disabled": 0,
		         "start_date": ("<=", add_days(check_in, nights - 1)),
		         "end_date": (">=", check_in),
		         "room_type": ("in", [room_type, "", None])},
		fields=["season_name", "start_date", "end_date", "days_of_week",
		        "minimum_nights", "non_refundable", "full_payment",
		        "no_small_group", "is_holiday", "advance_percent"])
	min_nights, non_refundable, named = 0, False, None
	advance_pct, advance_season = 0.0, None
	full_payment = no_small_group = False
	holiday = None
	for i in range(nights):
		date = add_days(check_in, i)
		day_abbr = getdate(date).strftime("%a").lower()
		for s in seasons:
			if not (getdate(s.start_date) <= getdate(date) <= getdate(s.end_date)):
				continue
			if not days_cover(s.days_of_week, day_abbr):
				continue
			if int(s.minimum_nights or 0) > min_nights:
				min_nights, named = int(s.minimum_nights), s.season_name
			if s.non_refundable:
				non_refundable = True
			full_payment = full_payment or bool(s.full_payment)
			if float(s.advance_percent or 0) > advance_pct:
				advance_pct = float(s.advance_percent)
				advance_season = s.season_name
			no_small_group = no_small_group or bool(s.no_small_group)
			if s.is_holiday and not holiday:
				holiday = s.season_name

	package_name = None
	for segment_type, dates in billing_segments(check_in, check_out, room_type, billing_types_by_date or {}):
		pkg = active_holiday_package(property, dates[0], add_days(dates[-1], 1), segment_type)
		if not pkg:
			continue
		package_name = pkg.package_name
		pkg_nights = int(getattr(pkg, "package_nights", None) or getattr(pkg, "minimum_nights", None) or 1)
		if pkg_nights > min_nights:
			min_nights, named = pkg_nights, pkg.package_name
		if pkg.non_refundable:
			non_refundable = True
		if float(pkg.advance_percent or 0) > advance_pct:
			advance_pct = float(pkg.advance_percent)
			advance_season = pkg.package_name
		holiday = pkg.package_name

	return {"minimum_nights": min_nights, "non_refundable": non_refundable,
	        "season": named, "nights": nights, "full_payment": full_payment,
	        "no_small_group": no_small_group, "is_holiday": bool(holiday),
	        "holiday": holiday, "advance_percent": advance_pct,
	        "advance_season": advance_season,
	        "package": package_name}


def booking_advance_amount(total, percent, currency: str) -> float:
	"""The quoted and booked advance, rounded once in the booking currency."""
	return float(round_rate_amount(_dec(total) * _dec(percent) / 100, 0, "Nearest", currency))


def advance_percent(property: str, stay_rules: dict) -> tuple[float, str | None]:
	"""The advance % a booking owes and the season that set it.

	A season on the stay's dates with an advance % sets it (the highest
	one when the stay crosses seasons, as the other season rules take the
	strictest); otherwise the property's usual "Deposit expected at
	booking". (pct, season name or None)."""
	season = float(stay_rules.get("advance_percent") or 0)
	if season > 0:
		return season, stay_rules.get("advance_season")
	return float(frappe.get_cached_value("Property", property,
	                                     "deposit_pct") or 0), None


def validate_voucher(property: str, voucher_code: str, nights: int,
                     check_limits: bool = True):
	"""Return the voucher doc if valid, else throw with a guest-readable reason.

	check_limits=False skips the active flag, validity dates and use limit.
	Re-pricing a booking that already holds the voucher passes it: the
	booking was accepted when it was made, and its own use would otherwise
	count against the limit (or the voucher would have expired since)."""
	if check_limits:
		require_local_fiscal()
	name = frappe.db.get_value(
		"Discount Voucher",
		{"property": property, "voucher_code": voucher_code.strip().upper()},
	)
	if not name:
		frappe.throw(f"Voucher '{voucher_code}' does not exist.")
	v = frappe.get_doc("Discount Voucher", name)
	if check_limits:
		today = getdate(nowdate())
		if v.disabled:
			frappe.throw(f"Voucher {v.voucher_code} is no longer active.")
		if v.valid_from and getdate(v.valid_from) > today:
			frappe.throw(f"Voucher {v.voucher_code} starts on {v.valid_from}.")
		if v.valid_to and getdate(v.valid_to) < today:
			frappe.throw(f"Voucher {v.voucher_code} expired on {v.valid_to}.")
		if v.max_uses and (v.times_used or 0) >= v.max_uses:
			frappe.throw(f"Voucher {v.voucher_code} has been fully redeemed.")
	if nights < (v.min_nights or 1):
		frappe.throw(
			f"Voucher {v.voucher_code} needs a stay of at least "
			f"{v.min_nights} nights."
		)
	if v.discount_type == "Amount" and v.get("currency"):
		v.currency = v.currency.strip().upper()
	return v


@local_only(require_local_fiscal)
def consume_voucher_use(voucher: str) -> None:
	"""Count one redemption, under a lock, and refuse a code that is used up.

	The check in validate_voucher is only the friendly early answer. Two
	bookings can both pass it. This update runs in the same transaction as
	the booking and only increments while the code is still under its cap
	(max_uses 0 means unlimited).
	"""
	row = frappe.db.sql(
		"""SELECT voucher_code, IFNULL(max_uses, 0), IFNULL(times_used, 0)
		   FROM `tabDiscount Voucher` WHERE name = %s FOR UPDATE""",
		voucher)
	if not row:
		frappe.throw(f"Voucher '{voucher}' does not exist.")
	code, max_uses, times_used = row[0][0], int(row[0][1] or 0), int(row[0][2] or 0)
	if max_uses and times_used >= max_uses:
		frappe.throw(f"Voucher {code} has been fully redeemed.")
	frappe.db.sql(
		"""UPDATE `tabDiscount Voucher`
		   SET times_used = COALESCE(times_used, 0) + 1
		   WHERE name = %s
		     AND (IFNULL(max_uses, 0) = 0 OR COALESCE(times_used, 0) < max_uses)""",
		voucher)


def apply_rate_plan(rate_plan: str | None, room_total: Decimal,
                    extra_person_total: Decimal = Decimal(0), nights: int = 1) -> Decimal:
	"""The stay's room total after its rate plan's modifier.

	The plan works on the whole stay's (season- and occupancy-priced) room
	total: Percent scales it, Amount adds to it, Absolute replaces it. The
	quote calls this, and so does the folio when it posts a night, so a
	booking and its room nights can never disagree about the plan.

	A derived plan first takes its base plan's price (the base's own base
	first), then applies its own modifier. `extra_person_total` is the part
	of room_total extra adults and children add: a derived plan leaves that
	part as its base priced it unless the plan sets adjust_extra_person
	(OPERA Base Rate Extra Person Calculation). A derived plan's Amount or
	Absolute is per night (`nights` of them), as on a contract night; a
	root plan's stays per stay.
	"""
	room_total = _dec(room_total)
	if not rate_plan:
		return room_total
	return _price_through(resolve_rate_plan_chain(rate_plan), room_total, _dec(extra_person_total), root=True,
	                      nights=max(cint(nights), 1))


def _apply_modifier(rp, amount: Fraction, nights: int, flat_share: Fraction) -> Fraction:
	v = Fraction(_dec(rp.modifier_value))
	if rp.modifier_type == "Percent":
		return amount * (1 + v / 100)
	if rp.modifier_type == "Amount":
		return amount + v * nights * flat_share
	if rp.modifier_type == "Absolute":
		return v * nights * flat_share
	return amount


def _price_through(plans: list, total: Decimal | Fraction, extras: Decimal | Fraction, root: bool, nights: int = 1,
                   flat_share: Fraction = Fraction(1)) -> Decimal:
	"""Apply each plan's modifier in turn. A root plan (no base) works on the
	whole price, its amount once; a derived plan leaves the extra-person
	part as its base left it unless the plan's adjust_extra_person is set,
	and adds or fixes its amount for each of the `nights`. A nightly flat_share allocates fixed
	taxable amounts to that night. Percentages apply directly to its price."""
	total = Fraction(total)
	extras = min(max(Fraction(extras), 0), max(total, 0))
	room = total - extras
	for depth, rp in enumerate(plans):
		derived = bool(depth or not root)
		count = nights if derived else 1
		if derived and not cint(rp.get("adjust_extra_person")):
			room = _apply_modifier(rp, room, count, flat_share)
			continue
		whole = room + extras
		priced = _apply_modifier(rp, whole, count, flat_share)
		extras = extras * priced / whole if whole else 0
		room = priced - extras
	result = room + extras
	return Decimal(result.numerator) / result.denominator


def plan_stay_nights(rate_plan: str, nights: list[tuple[Decimal, Decimal]], extra_person_total: Decimal | Fraction,
                     inclusive: bool, floor: Decimal = Decimal(0), *,
                     currency: str | None = None, gross_prices: bool = False,
                     inclusive_tariffs: list[Decimal] | None = None) -> tuple[list[Decimal], bool]:
	"""Each night's taxable room rate under the plan, for (taxable rate, GST
	%) nights before it. The plan's modifier works on the stay (a derived
	Amount or Absolute once per night), its result spread over the nights
	in proportion and held at the long-stay floor; the plan's rounding step
	then rounds each night's price as the guest sees it (OPERA per-night
	commercial rounding) - gross in a tax-inclusive house, net otherwise -
	unless that would take the stay below its floor. For 0%-tax nights when
	step is 0, amounts round to the currency's ISO 4217 minor unit so zero-
	tax / bridged stays never carry sub-unit fractions. Nights with no price
	of their own (an Absolute or Amount plan on a zero-priced room) share
	the plan's price evenly, the last night taking the remainder. The
	quote and the folio's unlocked nights both price through here. (rates,
	rounded): rounded when each night carries its own price to lock. With
	gross_prices the inputs are already gross and the stay's rounding
	remainder is distributed before individual components are taxed. With
	inclusive_tariffs, return the planned selling prices: the same net-based
	plan allocation applied directly to the original inclusive tariffs."""
	chain = resolve_rate_plan_chain(rate_plan)
	rp = chain[-1]
	bases = inclusive_tariffs if inclusive_tariffs is not None else [_dec(rate) for rate, _ in nights]
	if inclusive_tariffs is None:
		total = sum(map(Fraction, bases), Fraction(0))
	else:
		# Back out each original slab exactly when allocating a stay-wide
		# flat modifier. A rounded taxable base can move a gross half-unit tie.
		total = sum((Fraction(price) * 100 / (100 + Fraction(gst))
		             for price, (_, gst) in zip(bases, nights, strict=True)), Fraction(0))
	count = max(len(nights), 1)
	planned = max(_price_through(chain, total, extra_person_total, root=True, nights=count), _dec(floor))
	cur = currency or rp.get("currency")
	spread = bool(nights) and not total and planned > 0
	if spread:
		share = round_rate_amount(planned / len(nights), 0, currency=cur)
		rates = [share] * (len(nights) - 1) + [planned - share * (len(nights) - 1)]
		if inclusive_tariffs is not None:
			# With no original tariff the plan creates a taxable net price.
			rates = [rate * (1 + gst / 100) for rate, (_, gst) in zip(rates, nights, strict=True)]
	else:
		rates = []
		for base in bases:
			share = Fraction(base) / total if total else Fraction(0)
			minimum = Fraction(floor) * share
			price = _price_through(chain, base, Fraction(extra_person_total) * share,
			                       root=True, nights=count, flat_share=share)
			rates.append(max(price, Decimal(minimum.numerator) / minimum.denominator))
	step = _dec(rp.get("rounding_step"))
	mode = rp.get("rounding_mode") or "Nearest"
	if step <= 0:
		if inclusive_tariffs is not None:
			return rates, spread
		if gross_prices:
			# Split the payable gross without losing a minor unit between nights.
			accumulated = allocated = Decimal(0)
			shares = []
			for i, rate in enumerate(rates):
				accumulated += rate
				target = planned if i == len(rates) - 1 else accumulated
				through = round_rate_amount(target, 0, mode, cur)
				shares.append(through - allocated)
				allocated = through
			return shares, True
		rounded = [
			round_rate_amount(rate, 0, mode, cur) if (rate > 0 and not _dec(gst)) else rate
			for rate, (_rate, gst) in zip(rates, nights, strict=True)
		]
		if rounded != rates and sum(rounded, Decimal(0)) >= _dec(floor):
			return rounded, True
		return rates, spread
	taxes = [1 + _dec(gst) / 100 if inclusive else Decimal(1) for _, gst in nights]
	prices = rates if inclusive_tariffs is not None else [rate * tax for rate, tax in zip(rates, taxes, strict=True)]
	rounded = [round_rate_amount(price, step, mode) if price > 0 else price for price in prices]
	nets = [price / tax for price, tax in zip(rounded, taxes, strict=True)]
	if sum(nets, Decimal(0)) < _dec(floor):
		return rates, spread
	return (rounded if inclusive_tariffs is not None else nets), True


def rate_plan_factor(rate_plan: str | None, room_total: Decimal) -> Decimal:
	"""What each night of a stay is multiplied by under its rate plan.

	The quote applies the plan to the stay total and scales the room tax by
	the same ratio, which spreads the plan over the nights in proportion to
	their rates. A night's share of the planned total is therefore its rate
	times this factor - the folio uses it so each posted room night is
	exactly the night the guest was quoted."""
	room_total = _dec(room_total)
	if not rate_plan or not room_total:
		return Decimal(1)
	return _price_through(resolve_rate_plan_chain(rate_plan), 1, 0, root=True,
	                      flat_share=1 / Fraction(room_total))


def negotiated_rate_plan(property: str, company: str | None) -> str | None:
	"""The rate plan a company negotiated, as it applies at *property*.

	Corporate Accounts are chain-wide but rate plans belong to a property:
	the company's plan applies when it is this property's (and enabled);
	at a sister property the plan with the same code stands in for it.
	None when the company has no plan, or none fits here."""
	if not company:
		return None
	plan = frappe.db.get_value("Corporate Account", company,
	                           "negotiated_rate_plan")
	return _local_negotiated_plan(property, plan)


def travel_agent_rate_plan(property: str, travel_agent: str | None) -> str | None:
	if not travel_agent or not frappe.db.has_column("Travel Agent", "negotiated_rate_plan"):
		return None
	plan = frappe.db.get_value("Travel Agent", {"name": travel_agent, "disabled": 0}, "negotiated_rate_plan")
	return _local_negotiated_plan(property, plan)


def _local_negotiated_plan(property: str, plan: str | None) -> str | None:
	if not plan:
		return None
	rp = frappe.db.get_value("Rate Plan", plan,
	                         ["name", "property", "code", "disabled"],
	                         as_dict=True)
	if not rp:
		return None
	if rp.property == property:
		return None if rp.disabled else rp.name
	if rp.code:
		return frappe.db.get_value(
			"Rate Plan", {"property": property, "code": rp.code, "disabled": 0},
			"name")
	return None


def _version_move_dates(value, first, last):
	"""Resolve a legacy Version cutoff without using today's display format."""
	from datetime import datetime

	candidates = set()
	for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m-%d-%Y", "%m/%d/%Y", "%d.%m.%Y", "%Y.%m.%d"):
		try:
			day = datetime.strptime(str(value), fmt).date()
		except ValueError:
			continue
		if first <= day <= last:
			candidates.add(day)
	return candidates


def nightly_billing_room_types(reservation, dates=None) -> dict[str, str]:
	"""Frozen room types for nights before a paid move, keyed by business date."""
	recorded = reservation.get("room_move_night_types")
	recorded = frappe.parse_json(recorded) if recorded else {}
	tariff = saved_contract_tariff(reservation).get("tariff") or {}
	types = {str(n["date"]): n["room_type"] for n in tariff.get("nights") or [] if n.get("room_type")}
	types.update({day: name for day, name in (recorded or {}).items() if name})
	# Older moves recorded their effective date and the old room type together
	# in the reservation Version. Recover only dates covered by a recorded move.
	cutoff = reservation.get("room_move_rate_cutoff")
	if not cutoff or not reservation.get("name"):
		return types
	if dates is None:
		if reservation.get("check_out_date"):
			dates = _stay_nights(reservation.check_in_date, min(getdate(reservation.check_out_date), getdate(cutoff)))
		else:
			# Partial reservation projections can carry specific nights without a departure.
			dates = [row.stay_date for row in reservation.get("night_rates") or [] if row.get("stay_date")]
	days = {str(day) for day in dates if str(reservation.check_in_date) <= str(day) < str(cutoff)} - types.keys()
	if not days:
		return types
	# A Version Date is display text on older sites. Only consider interpretations
	# inside this stay. Adjacent Version entries and the final persisted cutoff
	# constrain ambiguous month/day readings.
	moves = []
	for version in frappe.get_all("Version", filters={
		"ref_doctype": "Reservation", "docname": reservation.name,
	}, fields=["creation", "data"], order_by="creation asc, name asc"):
		changes = {key: (old, new) for key, old, new in frappe.parse_json(version.data).get("changed", [])}
		if "room_move_rate_cutoff" in changes and "room_type" in changes:
			source = changes.get("room_type_to_charge", (None, None))[0] or changes["room_type"][0]
			old, new = changes["room_move_rate_cutoff"]
			moves.append((old, new, source, changes["room_type"][1]))

	first, last = getdate(reservation.check_in_date), getdate(cutoff)
	options = []
	for i, (_old, new, _source, target) in enumerate(moves):
		dates = _version_move_dates(new, first, last)
		# The next Version's old value records this same boundary, sometimes
		# in a later, unambiguous format. The latest boundary is a SQL Date.
		if i + 1 == len(moves):
			if last in dates or (not dates and target == reservation.room_type):
				dates = {last}
		else:
			old_dates = _version_move_dates(moves[i + 1][0], first, last)
			if old_dates and target == moves[i + 1][2]:
				dates = dates & old_dates if dates else old_dates
		options.append(dates)

	# Enforce chronological order in both directions, without guessing a
	# business date from the Version's wall clock when two readings survive.
	for i in range(1, len(options)):
		if options[i - 1]:
			options[i] = {d for d in options[i] if d >= min(options[i - 1])}
	for i in reversed(range(len(options) - 1)):
		if options[i + 1]:
			options[i] = {d for d in options[i] if d <= max(options[i + 1])}
	# Each entry describes only the interval starting at its previous cutoff.
	# A missing Version must never extend the following room back to arrival.
	for i, (old, _new, source, _target) in enumerate(moves):
		starts = _version_move_dates(old, first, last) if old else (set() if i else {first})
		if i and moves[i - 1][3] == source and options[i - 1]:
			starts = starts & options[i - 1] if starts and old else options[i - 1]
		if starts and options[i] and source:
			start, end = max(starts).isoformat(), min(options[i]).isoformat()
			for day in days - types.keys():
				if start <= day < end:
					types[day] = source
	if days - types.keys():
		frappe.throw(_("The room move history is ambiguous. Verify the effective dates before repricing."))
	return types


def billing_room_type(reservation, date=None):
	"""The nightly rate's room type, independent of where the guest sleeps."""
	if date is not None:
		day = str(getdate(date))
		recorded = nightly_billing_room_types(reservation, [day]).get(day)
		if recorded:
			return recorded
	return reservation.get("room_type_to_charge") or reservation.room_type


def billable_children(reservation, *, room_type=None) -> int:
	"""Chargeable children for a stay: total children less free children
	(occupants at or under the room type's free_child_age, or recorded
	infants, whichever is higher). Shared by quote_inputs,
	capture_contract_tariff and contract_tariff_for_new_dates so quotes,
	bookings, amendments and the tariff resolver agree."""
	free_children = 0
	free_child_age = frappe.db.get_value("Room Type", room_type or billing_room_type(reservation), "free_child_age")
	free_child_age = 6 if free_child_age is None else int(free_child_age)
	for occ in reservation.get("occupants") or []:
		age = occ.get("age") if isinstance(occ, dict) else getattr(occ, "age", None)
		if age and int(age) <= free_child_age:
			free_children += 1
	infants = cint(reservation.get("infants"))
	if infants > free_children:
		free_children = infants
	return max(0, cint(reservation.get("children")) - free_children)


class ContractRateRefused(frappe.ValidationError):
	"""The resolver did not authorize a price for this option."""


class PostingFXRefused(ContractRateRefused):
	"""No usable governed FX quote. Channels must retain their accepted price."""


def contract_rate(property, room_type, rate_plan, check_in, check_out, adults, children, extra_beds=0, *,
                  company=None, pricing_event="reservation", fx_date=None, group_booking=None, reservation=None):
	"""Resolve an optional contract without reading the provider's records.

	The resolver is told the plan's exchange-rate lock and rounding, the
	pricing event ("reservation", "check_in" or "posting") with the FX
	date it prices at, and the company for a customer price. An older
	resolver ignores what it does not know. A derived plan with no
	contract of its own takes its base plan's contract and applies its own
	modifier per night, in the contract currency, and its local rate is
	held to the property's Rate Guardrails as the resolver holds a base
	plan's. The local rate is rounded to the plan's rounding step; a
	resolver's figure is otherwise kept.

	A stay over a season or tariff change (OPERA Rate Changes During Stay,
	SAP condition validity) comes back with `nights`: one {date, nightly,
	agreed_rate, item_price} per stay night in date order (with its own
	extra_person when that renews too), the scalar figures being the
	check-in night's. Each night is derived, rounded and checked on its own
	and kept as tariff["nights"]; a list that does not cover the stay night
	by night, or whose first night is not the scalar figures, is refused.
	"nights": None is a one-rate answer."""
	if not rate_plan:
		return None
	from kamra.erp_bridge import bridge_call
	chain = resolve_rate_plan_chain(rate_plan)
	plan = chain[-1]
	form = {"property": property, "room_type": room_type, "check_in": str(check_in), "check_out": str(check_out),
	        "adults": cint(adults), "children": cint(children), "extra_beds": cint(extra_beds),
	        "fx_lock_policy": plan.get("fx_lock_policy") or DEFAULT_FX_LOCK,
	        "rounding_step": float(_dec(plan.get("rounding_step"))),
	        "rounding_mode": plan.get("rounding_mode") or "Nearest", "pricing_event": pricing_event}
	if company:
		form["company"] = company
	if group_booking:
		form["group_booking"] = group_booking
	if reservation:
		form["reservation"] = reservation
	if fx_date:
		form["fx_date"] = str(getdate(fx_date))
	# the plan's own contract, else the nearest base plan's
	for depth in range(len(chain) - 1, -1, -1):
		response = bridge_call("hospitality_tariffs.tariff_rate", **form, rate_plan=chain[depth].name) or {}
		result = response.get("tariff", response)
		if result and result.get("refusal"):
			raise ContractRateRefused(result["refusal"])
		if result and cint(result.get("is_tariff")):
			break
	else:
		if any(rp.get("custom_tariff_price_list") for rp in chain):
			raise ContractRateRefused(_("No approved contract tariffs."))
		return None
	try:
		agreed, nightly, fx = (_dec(result.get(k)) for k in ("agreed_rate", "nightly", "fx_rate"))
		allow_zero = plan.get("rate_category") in ("Complimentary", "House Use")
		amounts_ok = (agreed >= 0 and nightly >= 0) if allow_zero else (agreed > 0 and nightly > 0)
		if not (all(value.is_finite() for value in (agreed, nightly, fx)) and amounts_ok and fx > 0):
			raise ValueError
		price_date = str(getdate(result["fx_date"])) if result.get("fx_date") else None
		currency = result["currency"]
		if not currency or not price_date:
			raise ValueError
		nights = (_resolver_nights(result, check_in, check_out) if result.get("nights") is not None
		          else None)
	except (KeyError, TypeError, ValueError, InvalidOperation):
		raise ContractRateRefused(_("The contract rate is incomplete. Ask a manager to check the tariff."))
	prop_currency = property_currency(property)
	if currency != prop_currency and frappe.db.exists("DocType", "Currency Exchange") and workflow_state_field("Currency Exchange"):
		# A group block keeps the approved selling rate from its lock date.
		policy = result.get("fx_lock_policy") or form["fx_lock_policy"]
		block_locked = policy == "Fixed at Block" and (group_booking or reservation)
		published = posting_fx_rate(property, currency, price_date if block_locked else fx_date)
		if published != (fx, price_date):
			raise PostingFXRefused(_("No single approved posting exchange rate for {0}.").format(currency))
	step, mode = plan.get("rounding_step"), plan.get("rounding_mode") or "Nearest"
	derived = chain[depth + 1:]

	def price_night(nightly, agreed, extra_person=None):
		if derived:
			extras = _dec(result.get("extra_person") if extra_person is None else extra_person)
			nightly = _price_through(derived, nightly, extras, root=False)
			if nightly <= 0:
				raise ContractRateRefused(_("The derived rate plan prices this stay at zero or less. "
				                            "Ask a manager to check the rate plan."))
			nightly = round_rate_amount(nightly, 0, currency=currency)
			agreed = contract_local_amount(plan, nightly, fx, prop_currency)
		elif _dec(step) > 0:
			agreed = round_rate_amount(agreed, step, mode, prop_currency)
		return nightly, agreed

	# the scalars are the first night's: its own extra-person charge when the resolver gave one
	nightly, agreed = price_night(nightly, agreed, nights[0]["extra_person"] if nights else None)
	tariff = {"currency": currency, "nightly": float(nightly), "fx_rate": float(fx),
	          "fx_date": price_date, "property_currency": prop_currency}
	if nights is not None:
		tariff["nights"] = []
		for night in nights:
			night_nightly, night_agreed = price_night(night["nightly"], night["agreed_rate"], night["extra_person"])
			tariff["nights"].append({"date": night["date"], "nightly": float(night_nightly),
			                         "agreed_rate": float(night_agreed), "item_price": night["item_price"]})
	if derived:
		tariff["derived_from"] = chain[depth].name
		priced = ([(night["date"], _dec(night["agreed_rate"])) for night in tariff["nights"]] if nights is not None
		          else [(day, agreed) for day in _stay_nights(check_in, check_out)])
		_hold_to_guardrails(property, room_type, priced)
	return float(agreed), tariff


def _resolver_nights(result: dict, check_in, check_out) -> list[dict]:
	"""The resolver's per-night tariff (result["nights"]), checked: exactly
	one {date, nightly, agreed_rate, item_price} for each night of the stay
	(its check-in date for a day-use stay), in date order, each amount above
	zero, an optional extra_person at zero or more; the first night is the
	scalar nightly, agreed_rate and extra_person. Anything else raises
	ValueError. A night's extra_person is None when it has none."""
	raw = result["nights"]
	if not isinstance(raw, list):
		raise ValueError
	dates = _stay_nights(check_in, check_out)
	if len(raw) != len(dates):
		raise ValueError
	nights = []
	for day, night in zip(dates, raw, strict=True):
		if not isinstance(night, dict) or str(night.get("date") or "")[:10] != day:
			raise ValueError
		nightly, agreed = _dec(night["nightly"]), _dec(night["agreed_rate"])
		if not all(value.is_finite() and value > 0 for value in (nightly, agreed)):
			raise ValueError
		extra = None if night.get("extra_person") is None else _dec(night["extra_person"])
		if extra is not None and not (extra.is_finite() and extra >= 0):
			raise ValueError
		nights.append({"date": day, "nightly": nightly, "agreed_rate": agreed, "extra_person": extra,
		               "item_price": night.get("item_price")})
	first = nights[0]
	if (first["nightly"], first["agreed_rate"]) != (_dec(result.get("nightly")), _dec(result.get("agreed_rate"))):
		raise ValueError
	if first["extra_person"] is not None and result.get("extra_person") is not None \
			and first["extra_person"] != _dec(result["extra_person"]):
		raise ValueError
	return nights


def _hold_to_guardrails(property: str, room_type: str, nights: list) -> None:
	"""A derived contract's local rate, (date, rate) a night, within the
	property's Rate Guardrails: the most specific rail for each night's
	weekday (rail_for_day), as hospitality_tariffs.tariff_rate holds a
	base plan's tariff (HSP-TARIFF-004). Refused below its floor or above
	its ceiling."""
	rails = [rail for rail in frappe.get_all(
		"Rate Guardrail", filters={"property": property, "disabled": 0},
		fields=["room_type", "floor_price", "ceiling_price", "days_of_week"])
		if not rail.room_type or rail.room_type == room_type]
	if not rails:
		return
	for day, rate in nights:
		rail = rail_for_day(rails, room_type, getdate(day).strftime("%a").lower())
		if rail and rate < _dec(rail.floor_price):
			raise ContractRateRefused(_(
				"The derived rate plan prices the night of {0} below the Rate Guardrail floor. Revenue "
				"Management reviews the rate plan or the guardrail.").format(day))
		if rail and rate > _dec(rail.ceiling_price):
			raise ContractRateRefused(_(
				"The derived rate plan prices the night of {0} above the Rate Guardrail ceiling. Revenue "
				"Management reviews the rate plan or the guardrail.").format(day))


def contract_list_nightly(property: str, room_type: str, rate_plan: str, night, adults: int,
                          directory: dict | None = None) -> tuple[str, Decimal] | None:
	"""One night of a contract in its own currency, from the approved tariff
	master data (hospitality_tariffs.list_tariffs), never from a quote: SAP
	replicates a condition record to a channel in its condition currency and
	converts nothing, so it needs no exchange rate, while a tariff quote that
	needs one refuses without it (SG 105, HSP-TARIFF-003).

	The plan's own price list, else its nearest base plan's (as
	contract_rate looks), and on it the general Approved Item Price in force
	that night - the latest valid_from first, then the name - priced as
	hospitality_tariffs.tariff_rate prices it for `adults` (the room type's
	base occupancy) and no children or extra beds: the room line of the
	largest occupancy tier up to `adults`, else the smallest, and for each
	adult above that tier, up to the room's adults_capacity, the room type's
	own Extra Adult supplement, else TAR-EXTRA-ADULT. A derived plan's
	modifier then applies as contract_rate applies it. Rate Guardrails bind
	the property-currency rate, so they do not bind this one.

	(currency, nightly), or None when no price list prices the plan or a
	base plan. ContractRateRefused when no approved price covers the night
	(tariff_rate's HSP-TARIFF-002) or a derived plan prices it at zero or
	less; any other error when the directory cannot say which price is the
	contract's. `directory` (a dict) keeps the property's directory between
	calls, so a pass over many nights reads it once."""
	from kamra.erp_bridge import bridge_call
	directory = {} if directory is None else directory
	if property not in directory:
		directory[property] = bridge_call("hospitality_tariffs.list_tariffs", property=property) or {}
	listing = directory[property]
	lists = {}
	for price_list in listing.get("price_lists") or []:
		for plan in [*(price_list.get("rate_plan_details") or []), *(price_list.get("rate_plans") or [])]:
			lists.setdefault(plan.get("name") if isinstance(plan, dict) else plan, price_list)
	chain = resolve_rate_plan_chain(rate_plan)
	depth = next((i for i in range(len(chain) - 1, -1, -1) if chain[i].name in lists), None)
	if depth is None:
		return None
	price_list = lists[chain[depth].name]
	currency = price_list.get("currency")
	day = str(getdate(night))
	rt = frappe.db.get_value("Room Type", room_type, ["room_type_name", "adults_capacity"], as_dict=True) or {}
	label = rt.get("room_type_name") or room_type
	rows = [row for row in listing.get("items") or []
	        if row.get("price_list") == price_list.get("name") and not row.get("customer")]
	rooms = [row for row in rows if row.get("category") == "Room" and row.get("room_type") == label
	         and cint(row.get("occupancy_tier")) > 0]
	if not rooms:
		raise ContractRateRefused(_("The contract has no room tariff for {0} on {1}.").format(label, day))
	tiers = {cint(row["occupancy_tier"]) for row in rooms}
	tier = max((count for count in tiers if count <= adults), default=min(tiers))
	room = [row for row in rooms if cint(row["occupancy_tier"]) == tier]
	if len(room) != 1:
		frappe.throw(_("The tariff directory lists {0} room tariffs for {1} at {2} adults, so the contract's "
		               "cannot be told apart. Give each room type its own name.").format(len(room), label, tier))
	nightly = _approved_rate(room[0], day)
	if nightly is None or nightly <= 0:
		raise ContractRateRefused(_("The contract has no approved price for {0} on {1}.").format(label, day))
	capacity = cint(rt.get("adults_capacity"))
	extra_adults = max((capacity if capacity and adults > capacity else adults) - tier, 0)
	extras = Decimal(0)
	if extra_adults:
		line = next((row for row in rows if row.get("category") == "Supplement" and row.get("room_type") == label
		             and row.get("occupancy") == "Extra Adult"), None) \
			or next((row for row in rows if row.get("item_code") == "TAR-EXTRA-ADULT"), None)
		rate = _approved_rate(line, day) if line else None
		if rate is None or rate < 0:
			raise ContractRateRefused(_("The contract has no approved extra adult price for {0} on {1}.")
			                          .format(label, day))
		extras = rate * extra_adults
	nightly += extras
	derived = chain[depth + 1:]
	if derived:
		nightly = _price_through(derived, nightly, extras, root=False)
		if nightly <= 0:
			raise ContractRateRefused(_("The derived rate plan prices this stay at zero or less. "
			                            "Ask a manager to check the rate plan."))
		nightly = round_rate_amount(nightly, 0, currency=currency)
	return currency, nightly


def _approved_rate(row: dict, day: str) -> Decimal | None:
	"""The rate of a directory row's Approved version in force on `day`
	(YYYY-MM-DD): the latest valid_from, then the name, as tariff_rate
	resolves it. None when no Approved version covers the day."""
	versions = [version for version in [row.get("active"), *(row.get("history") or [])]
	            if version and version.get("workflow_state") == "Approved"
	            and str(version.get("valid_from") or "")[:10] <= day
	            and (not version.get("valid_upto") or str(version["valid_upto"])[:10] >= day)]
	if not versions:
		return None
	best = max(versions, key=lambda version: (str(version.get("valid_from") or "")[:10], str(version.get("name"))))
	rate = Decimal(str(best.get("rate")))
	if not rate.is_finite():
		raise ValueError(f"{best.get('name')}: {best.get('rate')!r} is not a price")
	return rate


def contract_night_rates(reservation) -> dict[str, float]:
	"""Each night's own contract rate, {date: agreed_rate}, from the
	booking's frozen contract: a stay over a tariff change (OPERA Rate
	Changes During Stay), while its agreed rate is still the contract as
	booked. A manager's agreed rate (set_agreed_rate) or a fixed rate is one
	price for every night (OPERA Fixed Rate), so it is empty then - and for
	a contract with one rate for the stay."""
	if cint(reservation.get("fixed_rate")):
		return {}
	snapshot = saved_contract_tariff(reservation)
	nights = (snapshot.get("tariff") or {}).get("nights") or []
	booked = snapshot.get("agreed_rate")
	if not nights or booked is None or abs(_dec(reservation.get("agreed_rate")) - _dec(booked)) > Decimal("0.005"):
		return {}
	return {str(night["date"]): float(night["agreed_rate"]) for night in nights}


def contract_tariff_for_new_dates(reservation, booked_check_in, booked_check_out,
                                  *, booked_agreed_rate=None) -> dict | None:
	"""The booking's frozen contract for its new dates (amend_stay, an early
	check-out, any save that moves them), or None when it does not change.

	The nights the contract already priced keep their locked rates. A night
	it never priced is resolved now through the tariff resolver (OPERA
	re-prices added nights from the rate code), at the booking's exchange
	rate date, and a night with no valid price refuses the new dates rather
	than bill another night's tariff, as does a night priced in another
	currency than the contract's (the rate plan's currency changed since
	booking: the contract is re-priced first, never re-denominated). A night that left the stay leaves the
	contract. When the contract's nights change, the stay's headline rate
	(contract_tariff["agreed_rate"] and tariff["nightly"]) follows the new
	first night (OPERA Daily Details / refresh-all-nights). A one-rate
	contract stays one rate while its rate still prices every night. A
	manager's agreed rate, a fixed rate (OPERA Fixed Rate), a stay priced by
	hand or by its group block keeps its price: None."""
	if not cint(reservation.get("auto_price")) or reservation.get("group_booking") \
			or cint(reservation.get("fixed_rate")):
		return None
	snapshot = saved_contract_tariff(reservation)
	tariff = snapshot.get("tariff") or {}
	booked = snapshot.get("agreed_rate")
	previous_agreed = reservation.get("agreed_rate") if booked_agreed_rate is None else booked_agreed_rate
	if not tariff.get("currency") or booked is None \
			or abs(_dec(previous_agreed) - _dec(booked)) > Decimal("0.005"):
		return None
	stay = _stay_nights(reservation.check_in_date, reservation.check_out_date)
	own = tariff.get("nights")
	if own:
		held = {str(night["date"]): night for night in own}
	elif booked_check_in and booked_check_out:
		held = {day: {"date": day, "nightly": tariff["nightly"], "agreed_rate": booked, "item_price": None}
		        for day in _stay_nights(booked_check_in, booked_check_out)}
	else:
		return None
	added = [day for day in stay if day not in held]
	if not added and (not own or [str(night["date"]) for night in own] == stay):
		return None
	runs: list[list[str]] = []
	for day in added:
		if runs and str(getdate(add_days(runs[-1][-1], 1))) == day:
			runs[-1].append(day)
		else:
			runs.append([day])
	# OPERA Cloud Managing Reservation Linked Profiles: changing the billing company
	# via change_stay_company must not re-price extensions; use the pricing company
	# frozen at booking when present (falling back to reservation.company for legacy stays).
	pricing_company = snapshot["company"] if "company" in snapshot else reservation.get("company")
	for run in runs:
		start, end = run[0], str(getdate(add_days(run[-1], 1)))
		resolved = contract_rate(reservation.property, billing_room_type(reservation), reservation.rate_plan, start, end,
			reservation.adults, billable_children(reservation), reservation.get("extra_beds"),
			company=pricing_company, fx_date=tariff.get("fx_date"),
			group_booking=reservation.get("group_booking"), reservation=reservation.get("name"))
		if not resolved:
			frappe.throw(_("The contract has no valid rate for the added nights {0} to {1}. Ask a manager to check "
			               "the tariff, or keep the stay's dates.").format(start, end), ContractRateRefused)
		agreed, priced = resolved
		if priced.get("currency") != tariff["currency"]:
			# a rate code's currency change never re-denominates a booking: OPERA refreshes it first
			frappe.throw(_("The rate plan now prices the added nights {0} to {1} in {2}, but this stay's contract "
			               "is in {3}. Ask a manager to re-price the stay's contract, or keep the stay's dates.")
			             .format(start, end, priced.get("currency"), tariff["currency"]), ContractRateRefused)
		by_date = {night["date"]: night for night in priced.get("nights") or []}
		for day in run:
			night = by_date.get(day) or {"nightly": priced["nightly"], "agreed_rate": agreed}
			held[day] = {"date": day, "nightly": night["nightly"], "agreed_rate": night["agreed_rate"],
			             "item_price": night.get("item_price")}
	nights = [held[day] for day in stay]
	if not own and all(_dec(night["nightly"]) == _dec(tariff["nightly"])
	                   and abs(_dec(night["agreed_rate"]) - _dec(booked)) <= Decimal("0.005") for night in nights):
		return None
	first = nights[0]
	if booked_agreed_rate is not None \
			and abs(_dec(reservation.get("agreed_rate")) - _dec(booked)) > Decimal("0.005") \
			and abs(_dec(reservation.get("agreed_rate")) - _dec(first["agreed_rate"])) > Decimal("0.005"):
		return None
	return {**snapshot, "agreed_rate": float(first["agreed_rate"]),
	        "tariff": {**tariff, "nightly": float(first["nightly"]), "nights": nights}}


def room_move_tariff(reservation, start, rate, tariff) -> dict:
	"""Keep the original contract terms before the destination tariff begins."""
	if getdate(start) <= getdate(reservation.check_in_date):
		return tariff

	booked = saved_contract_tariff(reservation)
	source = booked.get("tariff") or {}
	source_nights = {str(n["date"]): n for n in source.get("nights") or []}
	destination_nights = {str(n["date"]): n for n in tariff.get("nights") or []}
	home = property_currency(reservation.property)

	# A contract can start mid-stay on a previously non-contract booking.
	# Preserve those nights at their original room figure and in local currency.
	from kamra.folio import _nightly_gst, _nightly_room_rate, locked_night

	nights = []
	room_types = nightly_billing_room_types(reservation)
	for day in _stay_nights(reservation.check_in_date, start):
		original = source_nights.get(day) or {}
		agreed = original.get("agreed_rate", booked.get("agreed_rate"))
		if agreed is None:
			locked = locked_night(reservation, day)
			if locked is not None:
				net, gst = locked.rate, locked.gst_rate
				discount = _dec(locked.get("discount_amount"))
			else:
				net, gst = _nightly_room_rate(reservation, day), _nightly_gst(reservation, day)
				discount = Decimal(0)
			# The tariff stores the pre-discount price on the same entry basis.
			# Adding the locked discount also recovers the gross across GST slabs.
			agreed = float(entry_rate(net, gst, rates_include_tax(reservation.property),
			                          night_rate_places(reservation.property)) + discount)
		nights.append({
			"date": day, "nightly": source.get("nightly") or agreed, "agreed_rate": agreed,
			"currency": source.get("currency") or home, "property_currency": source.get("property_currency") or home,
			"fx_rate": source.get("fx_rate"), "fx_date": source.get("fx_date"),
			"fixed_rate": cint(reservation.get("fixed_rate")), **original,
			"room_type": room_types.get(day) or original.get("room_type") or billing_room_type(reservation),
		})
	for day in _stay_nights(start, reservation.check_out_date):
		nights.append(destination_nights.get(day) or {
			"date": day, "nightly": tariff["nightly"], "agreed_rate": rate,
		})
	return {**tariff, "nights": nights}


def _stay_nights(check_in, check_out) -> list[str]:
	"""Each night of a stay by date (its check-in date for a day-use stay)."""
	return [str(getdate(add_days(check_in, i))) for i in range(max(date_diff(check_out, check_in), 1))]


def agreed_rate_differs(amount, booked, home):
	"""Compare local nightly rates at the property's accounting precision."""
	return booked is not None and abs(_dec(amount) - _dec(booked)) > rate_quantum(currency=home) / 2


class ContractFXContext(NamedTuple):
	snapshot: dict
	night: dict | None
	terms: dict
	currency: str
	home: str
	nightly: Decimal


def contract_fx_context(reservation, policy, day=None) -> ContractFXContext | None:
	"""Return the booked terms that need FX at posting or check-in."""
	if cint(reservation.get("fixed_rate")) or reservation_fx_policy(reservation) != policy:
		return None
	snapshot = saved_contract_tariff(reservation)
	tariff = snapshot.get("tariff") or {}
	night = None
	if policy == "Current Date":
		key = str(getdate(day))
		night = next((n for n in tariff.get("nights") or [] if str(n.get("date")) == key), None)
	elif policy == "Fixed at Check In":
		booked = snapshot.get("agreed_rate")
		if agreed_rate_differs(reservation.get("agreed_rate"), booked,
		                      tariff.get("property_currency") or property_currency(reservation.property)):
			return None
	else:
		return None
	terms = {**tariff, **(night or {})}
	currency = terms.get("currency")
	nightly = _dec(terms.get("nightly"))
	if not currency or nightly <= 0 or (policy == "Current Date" and terms.get("fixed_rate")):
		return None
	home = terms.get("property_currency") or property_currency(reservation.property)
	if currency == home:
		return None
	return ContractFXContext(snapshot, night, terms, currency, home, nightly)


def relock_contract_fx_at_check_in(reservation) -> bool:
	"""OPERA Exchange Type "Fixed at Check In": a foreign contract converts
	at the posting rate of the check-in business date, not the booking's.

	Only the exchange rate moves: the booked contract amount (tariff
	nightly, a derived plan's modifier already in it) is converted again at
	the governed Currency Exchange rate for the business date and rounded
	as the plan rounds - the Item Price is never re-read, so a tariff
	revised after booking never re-prices the stay. The new agreed rate and
	snapshot go on the (unsaved) booking; its save re-locks the nights not
	yet charged. A booking whose agreed rate no longer matches the contract
	(a manager's override or a reservation discount) keeps it. The tariff
	resolver's own re-lock (kamra_fx_checkin_relock) is asked for on stays
	it priced (custom_tariff_currency) and on derived foreign-currency
	contract stays whose currency resolves through their base plan chain;
	OTA channel stays re-lock under kamra_contract_relocked only. No
	published rate refuses the check-in.
	A contract over a tariff change converts each booked night's own
	amount. A fixed rate is the manager's price and is never relocked. An
	OTA booking in the contract currency (a "channel" snapshot of the OTA's
	own nights) locks each converted night again. True when the booking was
	relocked."""
	context = contract_fx_context(reservation, "Fixed at Check In")
	if context is None:
		return False
	snapshot, tariff = context.snapshot, context.terms
	currency, home, nightly = context.currency, context.home, context.nightly
	from kamra.business_date import get_business_date
	business = get_business_date(reservation.property)
	posting = posting_fx_rate(reservation.property, currency, business)
	if not posting:
		raise ContractRateRefused(_(
			"No single published {0} exchange rate for {1}. Finance enters the current rate before this "
			"contract stay checks in.").format(currency, business))
	fx, fx_date = posting
	rp = frappe.get_doc("Rate Plan", reservation.rate_plan)
	agreed = float(contract_local_amount(rp, nightly, fx, home))
	relocked = {**tariff, "nightly": float(nightly), "fx_rate": float(fx), "fx_date": fx_date}
	if tariff.get("nights"):
		relocked["nights"] = [{**night, "agreed_rate": float(contract_local_amount(rp, night["nightly"], fx, home))}
		                      for night in tariff["nights"]]
	reservation.agreed_rate = agreed
	reservation.contract_tariff = {**snapshot, "tariff": relocked, "agreed_rate": agreed}
	if tariff.get("source") == "channel" and relocked.get("nights"):
		# an OTA booking's nights are locked from the OTA's price, not re-quoted
		from kamra.channel_manager import lock_channel_rates
		nights = [{"date": night["date"], "amount": night["agreed_rate"]} for night in relocked["nights"]]
		reservation.amount_after_tax = sum(night["amount"] for night in nights)
		lock_channel_rates(reservation, reservation.amount_after_tax, nights)
	reservation.flags.kamra_contract_relocked = True
	if reservation.get("custom_tariff_currency") or (
		tariff.get("source") != "channel"
		and not rp.get("custom_tariff_price_list")
		and rp.get("base_rate_plan")
		and rate_plan_currency(resolve_rate_plan_chain(rp)) != home
	):
		reservation.flags.kamra_fx_checkin_relock = True
	return True


def tax_basis(property):
	"""The invoice's tax vocabulary. This does not change posted line tax."""
	from kamra.erp_bridge import bridge_call
	return bridge_call("hospitality_kamra.tax_basis", property=property)


def _room_levy_label(prop):
	return prop.get("room_levy_label") or getattr(pack_for(prop.name), "ROOM_LEVY_LABEL", None) or "Room levy"


def quote_display_fields(prop, amount, levy, *, currency, inclusive, include_basis=False):
	"""Indicative amounts for the desk, independent of posted line tax."""
	from kamra.tax_display import estimate

	fields = {"tax_basis": None} if include_basis else {}
	before = len(getattr(frappe.local, "message_log", None) or [])
	try:
		basis = None
		if include_basis:
			fields["tax_basis"] = tax_basis(prop.name)
			# An empty result was already fetched by this request.
			basis = fields["tax_basis"] or {}
		display = estimate(amount, prop.name, currency=currency, inclusive=inclusive, basis=basis)
		if display is not None:
			fields["tax_display"] = display
	except Exception:
		# A broken optional ERP script must not prevent the desk seeing its quote.
		if getattr(frappe.local, "message_log", None):
			del frappe.local.message_log[before:]
	if flt(prop.get("room_levy_percent")) > 0 or flt(prop.get("room_levy_per_night")) > 0:
		fields["levy_display"] = {
			"label": _room_levy_label(prop),
			"amount": float(levy),
		}
	return fields


def saved_contract_tariff(reservation):
	"""Return the original contract, never re-resolve it at today's rate."""
	snapshot = reservation.get("contract_tariff")
	return frappe.parse_json(snapshot) if snapshot else {}


def default_rate_plan(property: str) -> str | None:
	"""The published default, or the sole active plan when the catalog is unambiguous."""
	if not property:
		return None
	rows = frappe.get_all(
		"Rate Plan",
		filters={"property": property, "disabled": 0},
		fields=["name", "is_default", "rate_category"],
		order_by="is_default desc, rate_plan_name asc, name asc",
		limit=2,
	)
	from kamra.rates import booking_default_plan
	return booking_default_plan(property, rows, allow_sole=True)


def _group_rate_plan(property: str, group_booking: str | None) -> str | None:
	"""Rate plan attached to a Group Booking (or its company's negotiated plan)."""
	if not group_booking:
		return None
	row = frappe.db.get_value(
		"Group Booking", group_booking, ["property", "rate_plan", "company"], as_dict=True,
	)
	if not row or (row.get("property") and row.get("property") != property):
		return None
	if row.get("rate_plan"):
		return row["rate_plan"]
	if row.get("company"):
		return negotiated_rate_plan(property, row["company"])
	return None


def resolve_booking_rate_plan(
	property: str,
	room_type: str,
	check_in_date,
	check_out_date,
	*,
	rate_plan: str | None = None,
	company: str | None = None,
	group_booking: str | None = None,
	reservation: str | None = None,
	travel_agent: str | None = None,
	adults: int = 2,
	children: int = 0,
	extra_beds: int = 0,
	check_availability: bool = True,
	check_stay_type: bool = True,
	required: bool | None = None,
) -> str | None:
	"""Resolve the rate plan for a booking or quote in OPERA Cloud order:
	chosen plan -> group's plan -> company's negotiated plan -> property's
	default plan (when `rate_plan_required` is on).

	When required, refuses with a plain actionable message naming what to set
	up (Rate Plans or Contract Tariffs) if no active plan resolves or the
	resolved plan has no approved tariff for the room type and stay dates.
	Complimentary / House Use / 0-rate plans are valid rate plans and pass."""
	from kamra.rates import effective_rate_plan_required

	enforce = effective_rate_plan_required(property) if required is None else bool(required)
	from kamra.rate_plan_eligibility import RatePlanStayTypeError, assert_plan_sells_stay

	candidate = (rate_plan or _group_rate_plan(property, group_booking) or negotiated_rate_plan(property, company)
	             or travel_agent_rate_plan(property, travel_agent) or (default_rate_plan(property) if enforce else None))

	if not candidate:
		if enforce:
			frappe.throw(
				_("A rate plan is required for this property. Set up a default rate plan in Rate Plans, "
				  "or choose a rate plan for this booking."), RatePlanStayTypeError
			)
		return None

	rp_doc = frappe.get_doc("Rate Plan", candidate)
	plan_label = rp_doc.get("rate_plan_name") or candidate
	if rp_doc.get("property") and rp_doc.get("property") != property:
		frappe.throw(
			_("Rate plan '{0}' belongs to another property. Choose an active rate plan in Rate Plans.")
			.format(plan_label)
		)
	if cint(rp_doc.get("disabled")):
		frappe.throw(
			_("Rate plan '{0}' is disabled. Enable it in Rate Plans or choose an active rate plan.")
			.format(plan_label)
		)

	if not rate_plan:
		from kamra.room_statistics import category_rules
		rules = category_rules(property)
		if rules.of(rp_doc.get("rate_category")) in rules.sign_off:
			frappe.throw(_("Choose a rate plan for this booking."), RatePlanStayTypeError)
	if check_stay_type:
		assert_plan_sells_stay(property, rp_doc, check_in_date, check_out_date)
	if check_availability:
		try:
			contract_rate(
				property, room_type, candidate, check_in_date, check_out_date,
				adults, children, extra_beds, company=company, group_booking=group_booking, reservation=reservation,
			)
		except ContractRateRefused as exc:
			rt_label = frappe.db.get_value("Room Type", room_type, "room_type_name") or room_type
			frappe.throw(
				_("Rate plan '{0}' has no approved tariff for {1} ({2} to {3}). "
				  "Approve a tariff in Contract Tariffs or choose another rate plan. ({4})")
				.format(plan_label, rt_label, str(getdate(check_in_date)), str(getdate(check_out_date)), str(exc))
			)
	return candidate


def resolve_group_rate_plan(
	property: str,
	*,
	rate_plan: str | None = None,
	company: str | None = None,
	required: bool | None = None,
	travel_agent: str | None = None,
) -> str | None:
	"""Resolve and validate the rate plan on a Group Booking header in OPERA
	order: chosen plan -> company's negotiated plan -> property's default plan
	(when `rate_plan_required` is on). Refuses with brand-free guidance when
	required and none resolves, or when the chosen plan is foreign/disabled."""
	from kamra.rates import effective_rate_plan_required

	enforce = effective_rate_plan_required(property) if required is None else bool(required)
	candidate = rate_plan or negotiated_rate_plan(property, company) or travel_agent_rate_plan(property, travel_agent)
	if not candidate and enforce:
		candidate = default_rate_plan(property)

	if not candidate:
		if enforce:
			frappe.throw(
				_("A rate plan is required for this property. Set up a default rate plan in Rate Plans, "
				  "or choose a rate plan for this group.")
			)
		return None

	rp_doc = frappe.get_doc("Rate Plan", candidate)
	plan_label = rp_doc.get("rate_plan_name") or candidate
	if rp_doc.get("property") and rp_doc.get("property") != property:
		frappe.throw(
			_("Rate plan '{0}' belongs to another property. Choose an active rate plan in Rate Plans.")
			.format(plan_label)
		)
	if cint(rp_doc.get("disabled")):
		frappe.throw(
			_("Rate plan '{0}' is disabled. Enable it in Rate Plans or choose an active rate plan.")
			.format(plan_label)
		)
	return candidate


def quote_with_contract(property, room_type, check_in_date, check_out_date, adults=2, children=0,
	                    meal_plan=None, rate_plan=None, voucher_code=None, *, extra_beds=0,
	                    discount_type=None, discount_value=0, discount_currency=None,
	                    night_discounts=None, travel_agent=None, group_booking=None, reservation=None, **kwargs):
	"""Use the same quote math as a booking with an agreed room rate. A desk
	discount comes off the contract's agreed rate, which stays the gross."""
	if date_diff(check_out_date, check_in_date) < 0:
		frappe.throw(_("Check-out cannot be before check-in."))
	if not rate_plan:
		rate_plan = resolve_booking_rate_plan(property, room_type, check_in_date, check_out_date,
		                                      company=kwargs.get("company"), travel_agent=travel_agent,
		                                      group_booking=group_booking, check_availability=False)
	resolved = contract_rate(property, room_type, rate_plan,
		check_in_date, check_out_date, adults, children, extra_beds, company=kwargs.get("company"),
		group_booking=group_booking, reservation=reservation)
	nights = {night["date"]: night["agreed_rate"] for night in (resolved[1].get("nights") or [])} if resolved else {}
	q = quote(property, room_type, check_in_date, check_out_date, adults, children,
	          meal_plan, rate_plan, voucher_code, agreed_rate=resolved[0] if resolved else 0,
	          agreed_nights=nights or None,
	          contract_tariff=resolved[1] if resolved else None,
	          discount_type=discount_type, discount_value=discount_value,
	          discount_currency=discount_currency,
	          night_discounts=night_discounts, **kwargs)
	if resolved:
		q.update(agreed_rate=resolved[0], tariff=resolved[1])
	return q


# A typed nightly price is a sanity-checked figure, not a free-for-all: the
# bound is far above any real room rate in any currency but stops a stray
# digit string (or an overflow probe) from reaching the ledger.
MAX_NIGHT_PRICE = Decimal("100000000")


def refuse_with_night_prices(what: str):
	"""Nights priced by hand and `what` both set the room price: say so."""
	frappe.throw(
		_("Nightly prices typed by hand cannot be combined with {0}. "
		  "Clear the typed prices, or remove {0}.").format(what),
		title=_("Prices typed by hand"))


def normalize_night_prices(night_prices, check_in_date, check_out_date) -> dict:
	"""Validate the nightly prices a desk typed: [{date, price}, ...] (a JSON
	string works too). Returns {"YYYY-MM-DD": Decimal} - empty when none were
	typed. Nothing is coerced or dropped: a malformed payload, a date outside
	the stay, a repeated date, or a price that is not a finite number above
	zero (with at most 2 decimals) is refused with the reason."""
	if night_prices in (None, "", [], {}):
		return {}
	if isinstance(night_prices, str):
		try:
			night_prices = frappe.parse_json(night_prices)
		except Exception:
			frappe.throw(_("night_prices must be a list of {date, price}."))
	if not isinstance(night_prices, (list, tuple)):
		frappe.throw(_("night_prices must be a list of {date, price}."))
	if date_diff(check_out_date, check_in_date) < 1:
		frappe.throw(_("Nightly prices need an overnight stay; a day-use stay is priced by its time slot."))
	first, last = getdate(check_in_date), getdate(check_out_date)
	out: dict = {}
	for row in night_prices:
		if not isinstance(row, dict) or set(row) != {"date", "price"}:
			frappe.throw(_("Each night price must be exactly {date, price}."))
		try:
			day = getdate(row["date"])
		except Exception:
			day = None
		if not day or not isinstance(row["date"], str):
			frappe.throw(_("{0} is not a valid night.").format(row["date"]))
		if not first <= day < last:
			frappe.throw(_("{0} is not a night of this stay ({1} to {2}).").format(
				day, first, last))
		if str(day) in out:
			frappe.throw(_("The night {0} is priced twice.").format(day))
		raw = row["price"]
		if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
			frappe.throw(_("The price for {0} must be a number.").format(day))
		try:
			price = Decimal(str(raw).strip())
		except Exception:
			frappe.throw(_("The price for {0} must be a number.").format(day))
		if not price.is_finite() or price <= 0:
			frappe.throw(_("The price for {0} must be above zero.").format(day))
		if price > MAX_NIGHT_PRICE:
			frappe.throw(_("The price for {0} is above the highest price {product} accepts ({1}).").format(
				day, f"{MAX_NIGHT_PRICE:,.0f}", product=product_name()))
		if price.as_tuple().exponent < -2:
			frappe.throw(_("The price for {0} can have at most 2 decimals.").format(day))
		out[str(day)] = price
	return out


DISCOUNT_TYPES = ("Percent", "Amount")
# what one night of Daily Details may carry; `rate` is the client's echo of
# the night it was shown - the server prices the night, a client never does
NIGHT_DISCOUNT_KEYS = frozenset(
	{"date", "discount_type", "discount_value", "discount_currency", "discount_reason", "fixed_rate", "rate"})
CENT = Decimal("0.01")


def effective_rate_currency(
	property: str | None,
	contract_tariff: dict | None = None,
	rate_plan: str | None = None,
) -> str:
	"""Transaction / document rate currency (SAP WAERK / OPERA Rate Code Currency):
	contract tariff currency first, else rate plan currency (walking base plan chain),
	else property currency (HWAER)."""
	if isinstance(contract_tariff, dict):
		tariff = contract_tariff.get("tariff") if isinstance(contract_tariff.get("tariff"), dict) else contract_tariff
		t_cur = (tariff.get("currency") or "").strip().upper()
		if t_cur:
			return t_cur
	if rate_plan:
		try:
			chain = resolve_rate_plan_chain(rate_plan)
			p_cur = (rate_plan_currency(chain) or "").strip().upper()
			if p_cur:
				return p_cur
		except Exception:
			pass
	return (property_currency(property) or "").strip().upper() if property else ""


def resolve_discount_currency(
	raw_currency: str | None,
	*,
	property: str | None = None,
	rate_currency: str | None = None,
) -> str:
	"""Resolve and validate the currency of a flat Amount discount (SAP KONWA).

	Allowed currencies are strictly {rate_currency, property_currency}. When omitted:
	An omitted currency keeps the original property-currency (HWAER) meaning.
	Callers that know the rate currency (WAERK) send it explicitly."""
	home = (property_currency(property) or "").strip().upper() if property else ""
	rc = (rate_currency or "").strip().upper() or home
	allowed = {c for c in (home, rc) if c}
	if raw_currency not in (None, ""):
		if not isinstance(raw_currency, str):
			frappe.throw(_("Discount currency must be a valid currency code."))
		code = raw_currency.strip().upper()
		if code:
			if allowed and code not in allowed:
				frappe.throw(
					_("Discount currency {0} is not valid for this stay. Use {1}.").format(
						code, " or ".join(sorted(allowed)),
					)
				)
			return code
	return home


def _discount_places(currency: str | None, property: str | None) -> int:
	if currency:
		return max(2, _minor_unit(currency))
	return night_rate_places(property)


def _discount_entry(discount_type, discount_value, where: str, places: int = 2) -> tuple[str | None, Decimal]:
	"""(type, value) of one discount as the desk entered it: Percent (0 to
	100, at most 2 decimals) or Amount (zero or more, at most `places`
	decimals: 2 by default, 3 for KWD via minor unit). A value without
	a type, a type that is neither, or a figure that is not a number is
	refused - never coerced."""
	raw = discount_value
	kind = discount_type.strip() if isinstance(discount_type, str) else discount_type
	max_dec = places if kind == "Amount" else 2
	if raw in (None, ""):
		value = Decimal(0)
	else:
		if isinstance(raw, bool) or not isinstance(raw, (int, float, str, Decimal)):
			frappe.throw(_("The discount {0} must be a number.").format(where))
		try:
			value = Decimal(str(raw).strip())
		except (InvalidOperation, ValueError):
			frappe.throw(_("The discount {0} must be a number.").format(where))
		if not value.is_finite():
			frappe.throw(_("The discount {0} must be a number.").format(where))
		if value < 0:
			frappe.throw(_("The discount {0} can't be below zero.").format(where))
		if value.as_tuple().exponent < -max_dec:
			if max_dec == 2:
				frappe.throw(_("The discount {0} can have at most 2 decimals.").format(where))
			frappe.throw(_("The discount {0} can have at most {1} decimals.").format(where, max_dec))
	if kind in (None, ""):
		if value:
			frappe.throw(_("Pick Percent or Amount for the discount {0}.").format(where))
		return None, Decimal(0)
	if kind not in DISCOUNT_TYPES:
		frappe.throw(_("A discount is Percent or Amount, not {0}.").format(kind))
	if kind == "Percent" and value > 100:
		frappe.throw(_("A percentage discount {0} is between 0 and 100.").format(where))
	return kind, value


def normalize_discounts(
	discount_type,
	discount_value,
	night_discounts,
	check_in_date,
	check_out_date,
	property: str | None = None,
	*,
	discount_currency: str | None = None,
	rate_currency: str | None = None,
	inherit_stay_currency: bool = True,
) -> dict:
	"""Validate the desk's reservation discount: one for the stay and,
	optionally, Daily Details nights of their own ([{date, discount_type,
	discount_value, discount_currency, discount_reason, fixed_rate}], a JSON
	string works too).

	Returns {"stay": (type, value) or None, "stay_currency": str or None,
	"nights": {date: {type, value, currency, reason, fixed_rate}}}, or {} when
	there is no discount. A night listed with no value is that night taken out
	of the stay's discount. Dates outside the stay, a night listed twice and
	unknown keys are refused."""
	raw_kind = discount_type.strip() if isinstance(discount_type, str) else discount_type
	stay_cur: str | None = None
	if raw_kind == "Amount" or discount_currency not in (None, ""):
		resolved_stay_cur = resolve_discount_currency(
			discount_currency,
			property=property,
			rate_currency=rate_currency,
		)
		stay_cur = resolved_stay_cur if raw_kind == "Amount" else None
	stay_places = _discount_places(stay_cur, property)
	kind, value = _discount_entry(discount_type, discount_value, _("for the stay"), places=stay_places)
	stay = (kind, value) if kind and value > 0 else None
	if not stay or kind != "Amount":
		stay_cur = None
	nights: dict = {}
	if night_discounts not in (None, "", [], {}):
		if isinstance(night_discounts, str):
			try:
				night_discounts = frappe.parse_json(night_discounts)
			except Exception:
				night_discounts = None
		if not isinstance(night_discounts, (list, tuple)):
			frappe.throw(_("night_discounts must be a list of {date, discount_type, discount_value}."))
		first = getdate(check_in_date)
		# a day-use stay bills one date: its check-in
		last = max(getdate(check_out_date), getdate(add_days(first, 1)))
		for row in night_discounts:
			if not isinstance(row, dict) or "date" not in row or not set(row) <= NIGHT_DISCOUNT_KEYS:
				frappe.throw(_("Each night discount is {date, discount_type, discount_value, "
				               "discount_reason, fixed_rate}."))
			try:
				day = getdate(row["date"]) if isinstance(row["date"], str) else None
			except Exception:
				day = None
			if not day:
				frappe.throw(_("{0} is not a valid night.").format(row["date"]))
			if not first <= day < last:
				frappe.throw(_("{0} is not a night of this stay ({1} to {2}).").format(
					day, first, last))
			if str(day) in nights:
				frappe.throw(_("The night {0} has two discounts.").format(day))
			fixed = row.get("fixed_rate")
			if fixed not in (None, "", 0, 1, True, False, "0", "1"):
				frappe.throw(_("fixed_rate is 0 or 1."))
			row_kind_raw = row.get("discount_type")
			row_kind = row_kind_raw.strip() if isinstance(row_kind_raw, str) else row_kind_raw
			row_raw_cur = row.get("discount_currency")
			row_cur: str | None = None
			if row_kind == "Amount" or row_raw_cur not in (None, ""):
				effective_raw = row_raw_cur
				if effective_raw in (None, "") and inherit_stay_currency:
					effective_raw = discount_currency
				resolved_row_cur = resolve_discount_currency(
					effective_raw,
					property=property,
					rate_currency=rate_currency,
				)
				row_cur = resolved_row_cur if row_kind == "Amount" else None
			row_places = _discount_places(row_cur, property)
			k, v = _discount_entry(row.get("discount_type"), row.get("discount_value"),
			                       _("for {0}").format(day), places=row_places)
			reason = row.get("discount_reason")
			nights[str(day)] = {"type": k, "value": v,
			                    "currency": row_cur if (k == "Amount" and v > 0) else None,
			                    "reason": reason if isinstance(reason, str) and reason else None,
			                    "fixed_rate": cint(fixed)}
	if not stay and not nights:
		return {}
	return {"stay": stay, "stay_currency": stay_cur, "nights": nights}


def entry_rate(rate, gst_rate, inclusive: bool, places: int = 2) -> Decimal:
	"""A night's room rate on the basis the desk sees and enters it: gross
	(to `places` decimals) where the property's rates include tax, else the
	net rate."""
	unit = Decimal(1).scaleb(-places)
	rate = _dec(rate)
	if inclusive:
		return (rate * (Decimal(1) + _dec(gst_rate) / Decimal(100))).quantize(
			unit, rounding=ROUND_HALF_UP)
	return rate.quantize(unit, rounding=ROUND_HALF_UP)


def contract_night_tariff(
	contract_tariff: dict | None,
	date: str | None = None,
	rate_plan: str | None = None,
	*,
	allow_stepped: bool = False,
) -> tuple[str, Decimal, Decimal] | None:
	"""(currency, nightly, fx_rate) for one night of a foreign-currency contract
	tariff, or None when the stay is not priced in a foreign tariff currency or
	when `allow_stepped=False` and the rate plan applies a commercial `rounding_step`
	(in which case SAP pricing-procedure / OPERA Rate Code semantics take percentage
	discounts off the rounded gross night rate rather than the unrounded foreign figure).
	Accepts either the inner `tariff` dict or the full `contract_tariff` snapshot."""
	if not isinstance(contract_tariff, dict):
		return None
	if not allow_stepped and rate_plan and _dec(frappe.db.get_value("Rate Plan", rate_plan, "rounding_step")) > 0:
		return None
	tariff = contract_tariff.get("tariff") if isinstance(contract_tariff.get("tariff"), dict) else contract_tariff
	if date and tariff.get("nights"):
		key = str(getdate(date))
		own = next((n for n in tariff["nights"] if str(n.get("date")) == key), None)
		if own is not None:
			tariff = {**tariff, **own}
	currency = (tariff.get("currency") or "").strip().upper()
	home = (tariff.get("property_currency") or "").strip().upper()
	fx = _dec(tariff.get("fx_rate"))
	if tariff.get("fixed_rate") or not currency or (home and currency == home) or fx <= 0:
		return None
	nightly = _dec(tariff.get("nightly"))
	if nightly <= 0:
		return None
	return currency, nightly, fx


def apply_currency_discount(
	*,
	gross_home: Decimal,
	kind: str | None,
	value: Decimal,
	home_currency: str,
	discount_currency: str | None = None,
	tariff_night: tuple[str, Decimal, Decimal] | None = None,
	rounding_step: Decimal = Decimal(0),
	date: str | None = None,
	property: str | None = None,
) -> dict:
	"""Canonical SAP WAERK -> HWAER / OPERA Cloud single-night discount math.

	Shared by pricing.discount_night (quotes & booking locks),
	folio.current_date_contract_night (Night Audit Current Date posting), and
	folio._day_use_discount so booking, check-in relock and night audit never drift.

	Returns:
	  net_home, discount_home (in home_currency minor unit)
	  gross_tx, net_tx, discount_tx (in rate_currency minor unit when tariff_night is present, else None)
	  currency (rate_currency if foreign tariff else None)
	  discount_currency (effective discount currency for Amount discounts, else None)
	"""
	home = (home_currency or "").strip().upper()
	entry_places = _minor_unit(home)
	entry_unit = Decimal(1).scaleb(-entry_places)
	gross_home = _dec(gross_home)
	value = _dec(value)
	step = _dec(rounding_step)

	rate_cur: str | None = None
	gross_tx_r: Decimal | None = None
	fx_rate: Decimal | None = None
	if tariff_night is not None:
		rate_cur, gross_tx_raw, fx_rate = tariff_night
		rate_cur = (rate_cur or "").strip().upper()
		if rate_cur and rate_cur != home and _dec(fx_rate) > 0:
			gross_tx_r = round_rate_amount(gross_tx_raw, 0, "Nearest", rate_cur)
		else:
			rate_cur = None
			fx_rate = None

	if not (kind and value > 0):
		return {
			"net_home": gross_home,
			"discount_home": Decimal(0),
			"gross_tx": gross_tx_r,
			"net_tx": gross_tx_r,
			"discount_tx": Decimal(0) if gross_tx_r is not None else None,
			"currency": rate_cur,
			"discount_currency": None,
		}

	if kind == "Percent":
		net_tx: Decimal | None = None
		disc_tx: Decimal | None = None
		if rate_cur and gross_tx_r is not None and fx_rate is not None:
			raw_local = round_rate_amount(tariff_night[1] * fx_rate, 0, "Nearest", home)
			use_foreign_pct = (step <= 0) and (round_rate_amount(gross_home, 0, "Nearest", home) == raw_local)
			net_tx = max(
				round_rate_amount(tariff_night[1] * (Decimal(1) - value / Decimal(100)), 0, "Nearest", rate_cur),
				Decimal(0),
			)
			disc_tx = max(gross_tx_r - net_tx, Decimal(0))
			if use_foreign_pct:
				net_home = max(round_rate_amount(net_tx * fx_rate, 0, "Nearest", home), Decimal(0))
			else:
				off = gross_home * value / Decimal(100)
				net_home = max(gross_home - off, Decimal(0)).quantize(entry_unit, rounding=ROUND_HALF_UP)
		else:
			off = gross_home * value / Decimal(100)
			net_home = max(gross_home - off, Decimal(0)).quantize(entry_unit, rounding=ROUND_HALF_UP)
		return {
			"net_home": net_home,
			"discount_home": max(gross_home - net_home, Decimal(0)),
			"gross_tx": gross_tx_r,
			"net_tx": net_tx,
			"discount_tx": disc_tx,
			"currency": rate_cur,
			"discount_currency": None,
		}

	# Amount discount (SAP RB00): apply in WAERK if denominated in rate_currency, else HWAER
	eff_disc_cur = (discount_currency or "").strip().upper() or home
	if rate_cur and gross_tx_r is not None and fx_rate is not None and eff_disc_cur == rate_cur:
		disc_tx = round_rate_amount(value, 0, "Nearest", rate_cur)
		if disc_tx > gross_tx_r:
			from kamra.localization import money_text
			frappe.throw(
				_("A discount of {0} is more than the room rate on {1} ({2}).").format(
					money_text(property, disc_tx, currency=rate_cur),
					date,
					money_text(property, gross_tx_r, currency=rate_cur),
				)
			)
		net_tx = max(gross_tx_r - disc_tx, Decimal(0))
		if net_tx == 0:
			net_home = Decimal(0)
		else:
			net_home = max(round_rate_amount(net_tx * fx_rate, 0, "Nearest", home), Decimal(0))
			net_home = min(net_home, gross_home)
		return {
			"net_home": net_home,
			"discount_home": max(gross_home - net_home, Decimal(0)),
			"gross_tx": gross_tx_r,
			"net_tx": net_tx,
			"discount_tx": disc_tx,
			"currency": rate_cur,
			"discount_currency": rate_cur,
		}

	# A foreign amount without a usable tariff must never subtract in home units.
	if eff_disc_cur != home:
		frappe.throw(_("No exchange rate available for {0} to {1}.").format(eff_disc_cur, home))
	# Home-currency Amount discount (or legacy blank discount_currency -> HWAER)
	if value > gross_home:
		frappe.throw(_("A discount of {0} is more than the room rate on {1} ({2}).").format(
			f"{value:,.2f}", date, f"{gross_home:,.2f}"))
	net_home = max(gross_home - value, Decimal(0)).quantize(entry_unit, rounding=ROUND_HALF_UP)
	disc_home = max(gross_home - net_home, Decimal(0))
	net_tx = None
	disc_tx = None
	if rate_cur and gross_tx_r is not None and fx_rate is not None:
		net_tx = Decimal(0) if net_home == 0 else min(
			gross_tx_r, round_rate_amount(net_home / fx_rate, 0, "Nearest", rate_cur),
		)
		disc_tx = max(gross_tx_r - net_tx, Decimal(0))
	return {
		"net_home": net_home,
		"discount_home": disc_home,
		"gross_tx": gross_tx_r,
		"net_tx": net_tx,
		"discount_tx": disc_tx,
		"currency": rate_cur,
		"discount_currency": home,
	}


def contract_discount_fields(calc: dict) -> dict:
	"""The contract-currency part of a priced night's breakdown."""
	if not calc["currency"]:
		return {}
	return {
		"contract_currency": calc["currency"],
		"contract_base_rate": float(calc["gross_tx"]),
		"contract_discount_amount": float(calc["discount_tx"]),
		"contract_rate": float(calc["net_tx"]),
	}


def discount_night(property, rt, base, base_gst, entry, kind, value, inclusive: bool,
                   night_over_cap=Decimal(0), date=None, *,
                   tariff_night: tuple[str, Decimal, Decimal] | None = None,
                   discount_currency: str | None = None,
                   plan_rounding_step: Decimal | float = 0) -> tuple[Decimal, Decimal, Decimal]:
	"""One night's desk discount, from the night's own base: `base` (before
	tax) at `base_gst`, which the desk sees as `entry` (gross where rates
	include tax). Evaluates via apply_currency_discount (WAERK first when
	foreign-denominated, then HWAER). The tax rate is read again from the
	discounted price (a slab can drop) and the tax backed out of it.
	Returns (net rate before tax, its tax rate, the discount on the desk's
	basis). The discount is what the guest is given: never negative, even when
	a lower slab leaves more of a cheaper gross before tax.

	Used when a booking is priced and when a booked stay's discount changes,
	so a night is discounted the same way both times."""
	if not (kind and value):
		return _dec(base), _dec(base_gst), Decimal(0)
	currency = selling_currency(property)
	places = night_rate_places(property)
	unit = Decimal(1).scaleb(-places)
	entry = _dec(entry)
	res = apply_currency_discount(
		gross_home=entry,
		kind=kind,
		value=_dec(value),
		home_currency=currency or "",
		discount_currency=discount_currency,
		tariff_night=tariff_night,
		rounding_step=_dec(plan_rounding_step),
		date=date,
		property=property,
	)
	net_entry = res["net_home"]
	gst = room_gst_rate(property, rt, net_entry + _dec(night_over_cap))
	net = (net_entry / (Decimal(1) + gst / Decimal(100))).quantize(
		unit, rounding=ROUND_HALF_UP) if inclusive else net_entry
	return net, gst, res["discount_home"]


def _discount_nights(property, rt, nightly: list, room_total: Decimal, disc: dict,
                     inclusive: bool, night_over_cap: Decimal, agreed_rate, *, night_room_types: dict,
                     contract_tariff: dict | None = None,
                     rate_plan: str | None = None,
                     exact_nets: list[Decimal] | None = None) -> tuple:
	"""Take the reservation discount off each night's accommodation.

	Each night's base is its share of the planned room total (season,
	demand, rate plan or agreed / contract rate already applied). The
	discount comes off it on the basis the desk sees it - gross where the
	property's rates include tax (discount_night). Nothing else on the stay
	moves. The nights are left at the property's night-rate decimals
	(night_rate_places), so the locked rows add up to the quote. Returns
	(room_total, room_tax,
	base total and discount total on the desk's basis)."""
	home = selling_currency(property) or property_currency(property)
	places = night_rate_places(property)
	unit = Decimal(1).scaleb(-places)
	step = _dec(frappe.db.get_value("Rate Plan", rate_plan, "rounding_step")) if rate_plan else Decimal(0)
	plan_free = sum((_dec(n["rate"]) for n in nightly), Decimal(0))
	factor = room_total / plan_free if plan_free else Decimal(1)
	new_total = new_tax = base_total = off_total = Decimal(0)
	stay_cur = disc.get("stay_currency")
	for idx, n in enumerate(nightly):
		gst = _dec(n["gst_rate"])
		if exact_nets is not None:
			base = exact_nets[idx].quantize(unit, rounding=ROUND_HALF_UP)
		else:
			base = (
				_dec(n["planned_rate"]).quantize(unit, rounding=ROUND_HALF_UP)
				if "planned_rate" in n
				else (_dec(n["rate"]) * factor).quantize(unit, rounding=ROUND_HALF_UP)
			)
		own = disc["nights"].get(n["date"])
		if own:
			kind, value = own["type"], own["value"]
			eff_disc_cur = own.get("currency") if kind == "Amount" else None
		else:
			kind, value = disc["stay"] or (None, Decimal(0))
			eff_disc_cur = stay_cur if kind == "Amount" else None
		if inclusive and "sold_room_gross" in n:
			entry = _dec(n["sold_room_gross"])
		else:
			entry = entry_rate(base, gst, inclusive, places)
		raw_tariff_night = contract_night_tariff(contract_tariff, n["date"], allow_stepped=True)
		calc = apply_currency_discount(
			gross_home=entry,
			kind=kind,
			value=value,
			home_currency=home,
			discount_currency=eff_disc_cur,
			tariff_night=raw_tariff_night,
			rounding_step=step,
			date=n["date"],
			property=property,
		)
		net, new_gst, off = discount_night(
			property, night_room_types.get(n["date"], rt), base, gst, entry, kind, value,
			inclusive, night_over_cap, n["date"],
			tariff_night=raw_tariff_night,
			discount_currency=eff_disc_cur,
			plan_rounding_step=step,
		)
		n.update({
			"base_rate": float(base), "rate": float(net), "gst_rate": float(new_gst),
			"discount_type": kind, "discount_value": float(value),
			"discount_currency": calc["discount_currency"] if (kind == "Amount" and value > 0) else None,
			"discount_amount": float(off),
			"discount_source": "night" if own else ("stay" if kind else None),
			"fixed_rate": 1 if (own and own["fixed_rate"]) or agreed_rate else 0,
			**contract_discount_fields(calc),
		})
		if "planned_rate" in n:
			n["planned_rate"] = n["rate"]
		if inclusive and kind and value:
			# The discounted selling price is known before its taxable net is rounded.
			n["sold_room_gross"] = float(calc["net_home"])
		if own:
			# the night's own Daily Details entry, kept on its locked row
			n["night_discount"] = {"discount_type": own["type"],
			                       "discount_value": float(own["value"]),
			                       "discount_currency": own.get("currency"),
			                       "discount_reason": own["reason"],
			                       "fixed_rate": own["fixed_rate"]}
			if own["reason"]:
				n["discount_reason"] = own["reason"]
		base_total += entry
		off_total += off
		new_total += net
		new_tax += _dec(n["package_tax"]) if n.get("package_tax") is not None else net * new_gst / Decimal(100)
	return new_total, new_tax, base_total, off_total


def stay_room_tax_rate(room_tax: Decimal, room_total: Decimal, nightly: list) -> Decimal:
	"""The room tax rate of a stay, for the lines taxed like the room
	(cleaning, pets, a taxable levy): the rate the room nights carry on
	average. A stay whose room is at no charge (a full comp) still carries
	its nights' own tax rate - the rate the folio posts the levy at
	(folio._nightly_gst reads the locked night) - so a fee is never untaxed
	because the room was given away."""
	if room_total:
		return room_tax / room_total * Decimal(100)
	rates = [_dec(n.get("gst_rate")) for n in nightly or []]
	return sum(rates, Decimal(0)) / len(rates) if rates else Decimal(0)


def booked_levy_inclusive(snapshot):
	"""A reservation sold before the inclusive option existed has an additive levy."""
	if isinstance(snapshot, str):
		try:
			snapshot = frappe.parse_json(snapshot)
		except (TypeError, ValueError):
			return 0
	return cint(snapshot.get("room_levy_inclusive")) if isinstance(snapshot, dict) else 0


def inclusive_levy_night(tariff, gst, prop, unit, *, tax_included=None):
	"""Split one sold tariff. The fixed fee and percentage are levy bases before VAT."""
	gross = max(Decimal(0), _dec(tariff)).quantize(unit, rounding=ROUND_HALF_UP)
	rate = _dec(gst) / 100
	taxable = prop.get("room_levy_taxable")
	levy_rate = rate if taxable is None or cint(taxable) else Decimal(0)
	inclusive = cint(prop.get("rates_include_tax")) if tax_included is None else tax_included
	room_factor = 1 + rate if inclusive else 1
	levy_factor = 1 + levy_rate if inclusive else 1
	pct = max(Decimal(0), _dec(prop.get("room_levy_percent") or 0)) / 100
	fixed = max(Decimal(0), _dec(prop.get("room_levy_per_night") or 0))
	room = max(Decimal(0), gross - fixed * levy_factor) / (room_factor + pct * levy_factor)
	levy_gross = min(gross, ((fixed + room * pct) * levy_factor).quantize(unit, rounding=ROUND_HALF_UP))
	room_gross = gross - levy_gross
	room = (room_gross / room_factor).quantize(unit, rounding=ROUND_HALF_UP)
	levy = (levy_gross / levy_factor).quantize(unit, rounding=ROUND_HALF_UP)
	room_tax = room_gross - room if inclusive else (room * rate).quantize(unit, rounding=ROUND_HALF_UP)
	levy_tax = levy_gross - levy if inclusive else (levy * levy_rate).quantize(unit, rounding=ROUND_HALF_UP)
	return room, room_tax, levy, levy_tax


def sold_night_gross(net, gst, unit, package_tax=None):
	"""Payable gross at the property's precision, including mixed-tax components."""
	net = _dec(net)
	tax = _dec(package_tax) if package_tax is not None else net * _dec(gst) / 100
	return (net + tax).quantize(unit, rounding=ROUND_HALF_UP)


def _pin_nights(nightly: list, locked: dict, inclusive: bool,
                places: int = 2, *, priced_nets: list[Decimal], gross_unit=None) -> tuple:
	"""Put each booked night's locked room price back on the quote's night
	(quote locked_nights) and total the room from them: (room total, room
	tax, base and discount on the desk's basis)."""
	room_total = room_tax = base_total = off_total = Decimal(0)
	for n, priced_net in zip(nightly, priced_nets, strict=True):
		row = locked.get(str(n["date"]))
		if row:
			if "package_id" in row:
				for key in ("package", "package_id", "room_gst_rate", "package_tax"):
					n.pop(key, None)
				n.update({key: row[key] for key in ("package", "package_id", "room_gst_rate", "package_tax")
				          if key in row})
			if row.get("sold_room_gross") is not None:
				n["sold_room_gross"] = row["sold_room_gross"]
			elif "sold_room_gross" in n:
				# Old source lock: use its own rate and tax, never today's rack.
				old_net = _dec(row["rate"])
				if not row.get("discount_amount") and row.get("quoted_base_rate"):
					old_net = _dec(row["quoted_base_rate"])
				n["sold_room_gross"] = float(sold_night_gross(old_net, row.get("gst_rate"), gross_unit,
				                                            row.get("package_tax")))
			n.update(rate=flt(row.get("rate")), gst_rate=flt(row.get("gst_rate")),
			         base_rate=flt(row.get("base_rate")) or flt(row.get("rate")),
			         quoted_base_rate=flt(row.get("quoted_base_rate")),
			         discount_amount=flt(row.get("discount_amount")),
			         demand_premium_pct=flt(row.get("demand_premium_pct")),
			         rate_code_amount=flt(row.get("rate_code_amount")))
		else:
			# A partial lock keeps the destination's planned price on new nights.
			n["rate"] = float(priced_net)
		# quote_night_rows consumes planned_rate when present.
		if "planned_rate" in n:
			n["planned_rate"] = n["rate"]
		rate, gst, off = _dec(n["rate"]), _dec(n["gst_rate"]), _dec(n.get("discount_amount"))
		room_total += rate
		if n.get("sold_room_gross") is not None:
			room_tax += _dec(n["sold_room_gross"]) - rate
		else:
			# A legacy lock can supply a different net without a component
			# breakdown. Only use package tax belonging to this locked price.
			component_tax = n.get("package_tax")
			if row and "package_tax" not in row and rate != priced_net:
				component_tax = None
			room_tax += _dec(component_tax) if component_tax is not None else rate * gst / 100
		base_total += _dec(n.get("sold_room_gross", entry_rate(rate, gst, inclusive, places))) + off
		off_total += off
	return room_total, room_tax, base_total, off_total


def billing_segments(check_in, check_out, room_type, types):
	"""Consecutive business dates charged to the same room type."""
	from itertools import groupby

	for name, dates in groupby(_stay_nights(check_in, check_out), key=lambda d: types.get(d, room_type)):
		yield name, list(dates)


def validate_package_discount(discount, package_dates):
	"""A discount may only reach non-package nights."""
	if not discount:
		return
	overrides = discount.get("nights", {})
	for day in package_dates:
		value = overrides[day]["value"] if day in overrides else discount.get("stay")
		if value:
			frappe.throw(_("A holiday package is sold at its own price and can't take a desk discount."))


def _package_night_price(pseudo_res, pkg_doc, night_rate: Decimal, room_gst: Decimal, night_date, sold_gross):
	"""Compute night tax matching post_package_night_split for inclusive elements."""
	if not pkg_doc.get("elements"):
		return night_rate, night_rate * room_gst / Decimal(100), room_gst, {}
	from kamra.packages import split_package_night
	split = split_package_night(pseudo_res, pkg_doc, night_rate, night_date, gst_rate=float(room_gst),
	                            fulfilled=pseudo_res.get("fixed_postings"), sold_gross=sold_gross)
	return _included_night_price(split, night_rate, room_gst, sold_gross)


def _included_night_price(split, night_rate, room_gst, sold_gross):
	inc_items = [item for item in split["elements"] if item["included_in_rate"]]
	if sold_gross is not None and inc_items:
		net = split["night_total"]
		tax = sold_gross - net
		effective = (tax * 100 / net).quantize(Decimal("0.01")) if net else room_gst
		return net, tax, effective, {"room_gst_rate": float(room_gst), "package_tax": str(tax)}
	if not inc_items or all(_dec(item["gst_rate"]) == room_gst for item in inc_items):
		return night_rate, night_rate * room_gst / Decimal(100), room_gst, {"room_gst_rate": float(room_gst)}
	tax_val = split["room_net"] * room_gst / Decimal(100) + sum(
		(item["amount"] * _dec(item["gst_rate"]) / Decimal(100) for item in inc_items),
		Decimal(0),
	)
	eff = (tax_val * Decimal(100) / night_rate).quantize(Decimal("0.01")) if night_rate else room_gst
	return night_rate, tax_val, eff, {"room_gst_rate": float(room_gst), "package_tax": str(tax_val)}


def _quote_meal_elements(party, meal, nightly, nets, package_prices, locked, inclusive, unit):
	"""Split the final selling price on eligible nights. Add-ons stay outside the locked room rate."""
	from kamra.packages import split_package_night

	net_delta = tax_delta = addon = addon_tax = flat = Decimal(0)
	for night, net in zip(nightly, nets, strict=True):
		day = night["date"]
		flat_amount = _dec((locked.get(day) or {}).get("meal_amount"))
		if flat_amount > 0:
			night["locked_meal_amount"] = float(flat_amount)
			flat += flat_amount
			continue
		if day in package_prices and package_prices[day][2].get("elements"):
			continue
		room_gst = _dec(night.get("room_gst_rate", night["gst_rate"]))
		gross = None
		old_tax = _dec(night.get("package_tax", net * _dec(night["gst_rate"]) / 100))
		if inclusive:
			gross = _dec(night["sold_room_gross"]) if "sold_room_gross" in night else sold_night_gross(net, room_gst, unit)
			if "sold_room_gross" in night:
				old_tax = gross - net
			night["sold_room_gross"] = float(gross)
		split = split_package_night(party, meal, net, day, gst_rate=room_gst, sold_gross=gross,
		                            fulfilled=party.fixed_postings)
		priced, tax, gst, metadata = _included_night_price(split, split["night_total"], room_gst, gross)
		if gross is not None:
			tax = gross - priced
		night.update(metadata, rate=float(priced), planned_rate=float(priced), gst_rate=float(gst))
		net_delta += priced - net
		tax_delta += tax - old_tax
		addon += split["addon_total"]
		addon_tax += sum(item["amount"] * _dec(item["gst_rate"]) / 100
		                 for item in split["elements"] if not item["included_in_rate"])
	return net_delta, tax_delta, addon, addon_tax, flat


def _plan_package_nights(rate_plan, nightly, package_prices, entry_rates, entry_extras, entry_floor,
                        currency, inclusive, room_tax_at):
	"""Price the stay on its advertised basis, then tax each night's actual components."""
	prices, _ = plan_stay_nights(rate_plan, [(rate, Decimal(0)) for rate in entry_rates],
	                             entry_extras, False, entry_floor, currency=currency, gross_prices=True)
	nets = []
	total_tax = Decimal(0)
	for night, price in zip(nightly, prices, strict=True):
		price = round_rate_amount(price, 0, currency=currency)
		if inclusive:
			night["sold_room_gross"] = price
		day = night["date"]
		room_gst = room_tax_at(day, price)
		net = price / (1 + room_gst / 100) if inclusive else price
		tax = price - net if inclusive else net * room_gst / 100
		effective = room_gst
		if day in package_prices:
			_, _, doc, party = package_prices[day]
			net, tax, effective, meta = _package_night_price(
				party, doc, net, room_gst, day, price if inclusive else None)
			# A crossing can turn a mixed-tax night into a single-rate night.
			night.pop("package_tax", None)
			night.update(meta)
		night["gst_rate"] = float(effective)
		nets.append(net)
		total_tax += tax
	return nets, total_tax


def _package_prices(pkg, doc, dates, adults, children, quantum, *, moved):
	"""Allocate package and additional-night prices over this billing segment."""
	duration = int(pkg.package_nights or pkg.minimum_nights or 1)
	total = doc.package_price_for(adults, children, nights=duration)
	# A mid-stay upgrade takes the package nightly share for the nights it
	# sells. A new short stay still buys the whole advertised package.
	divisor = duration if moved else min(len(dates), duration)
	daily = (total / Decimal(divisor)).quantize(quantum)
	start, end = getdate(pkg.start_date), getdate(pkg.end_date)

	def distance(day):
		date = getdate(day)
		return max((start - date).days, (date - end).days, 0)

	included = sorted(sorted(dates, key=distance)[:duration])
	percent = pkg.extra_night_percent
	percent = float(percent) if percent not in (None, "") else 100.0
	fixed_extra = _dec(pkg.extra_night_price)
	extra = (fixed_extra if fixed_extra > 0 else daily * _dec(percent) / 100).quantize(quantum)
	prices = {day: (extra, f"{pkg.package_name} (Additional Night)") for day in dates}
	for i, day in enumerate(included):
		rate = total - daily * i if i + 1 == divisor else daily
		prices[day] = (rate, pkg.package_name)
	return prices, duration, extra, percent


def quote(
	property: str,
	room_type: str,
	check_in_date: str,
	check_out_date: str,
	adults: int = 2,
	children: int = 0,
	meal_plan: str | None = None,
	rate_plan: str | None = None,
	voucher_code: str | None = None,
	check_voucher_limits: bool = True,
	over_capacity_charge: float = 0,
	exclude_reservation: str | None = None,
	pets: int = 0,
	company: str | None = None,
	agreed_rate: float = 0,
	check_in_time: str | None = None,
	check_out_time: str | None = None,
	night_prices=None,
	discount_type: str | None = None,
	discount_value: float = 0,
	discount_currency: str | None = None,
	night_discounts=None,
	locked_nights: dict | None = None,
	agreed_nights: dict | None = None,
	contract_tariff: dict | None = None,
	billing_types_by_date: dict | None = None,
) -> dict:
	"""locked_nights ({date: a locked night row}): a booked stay's room
	nights that keep their price (Reservation.pinned_room_nights); the
	meals, the voucher, the fees, the levy and the tax are priced around
	them as usual."""
	# a stay for a company is priced on the plan the company negotiated,
	# unless the caller named a plan of its own
	company_plan = False
	if not rate_plan and company:
		rate_plan = resolve_booking_rate_plan(property, room_type, check_in_date, check_out_date,
		                                      company=company, required=False, check_availability=False)
		company_plan = bool(rate_plan)
	nights = date_diff(check_out_date, check_in_date)
	day_use = nights == 0
	if nights < 0:
		frappe.throw("Check-out cannot be before check-in.")

	rt = frappe.get_doc("Room Type", room_type)
	# Tariff history also covers contract moves saved before rack moves kept these dates.
	types = {str(n["date"]): n["room_type"] for n in (contract_tariff or {}).get("nights") or []
	         if n.get("room_type")}
	types.update(billing_types_by_date or {})
	night_room_types = {day: frappe.get_cached_doc("Room Type", name) for day, name in types.items()
	                    if name != room_type}
	inclusive = rates_include_tax(property)
	stay_rules = stay_season_rules(property, check_in_date, check_out_date, room_type, billing_types_by_date=types)
	small_groups = {room_type: small_group_allows_stay(rt, check_in_date, check_out_date)
	                and not stay_rules["no_small_group"]}
	for name in set(types.values()) - {room_type}:
		room = frappe.get_cached_doc("Room Type", name)
		rules = stay_season_rules(property, check_in_date, check_out_date, name)
		small_groups[name] = small_group_allows_stay(room, check_in_date, check_out_date) and not rules["no_small_group"]

	nightly = []
	exact_nets: list[Decimal] = []
	room_total = Decimal(0)
	room_tax = Decimal(0)
	# what extra adults and children add to the card nights (for a derived plan)
	extra_person_total = Fraction(0)
	# Guests above the room's capacity, at the price agreed on this booking:
	# gathered per night so each night is taxed at its own rate.
	night_over_cap = _dec(over_capacity_charge)
	occ_cache: dict = {}
	# long-stay discount: off each night's rate before tax, so the nights
	# locked on the booking (and billed by the folio) already carry it. A
	# desk-agreed rate is a price a person set and is left alone.
	los = None if agreed_rate else long_stay_rule(property, room_type, nights)
	los_pct = _dec(los.discount_percent) if los else Decimal(0)
	rails = frappe.get_all(
		"Rate Guardrail",
		filters={"property": property, "disabled": 0,
		         "room_type": ("in", [room_type, *set(types.values()), "", None])},
		fields=["name", "room_type", "floor_price", "days_of_week"]) if los else []
	los_saved = Decimal(0)
	# the nights' floors (net of tax) on a long-stay discounted stay: the
	# rate plan and a voucher stack on top and must not undercut them either
	los_floor = Decimal(0)
	day_use_meta = None

	entry_rates = []
	entry_extras = entry_floor = Decimal(0)
	package_prices = {}
	pkg = None
	segments = list(billing_segments(check_in_date, check_out_date, room_type, types))
	for segment_type, dates in segments:
		pkg = None
		if agreed_rate or all(day in (locked_nights or {}) and day in types for day in dates):
			continue
		pkg = active_holiday_package(property, dates[0], add_days(dates[-1], 1), segment_type)
		if pkg:
			pkg_doc = frappe.get_doc("Holiday Package", pkg.name)
			prices, pkg_nights, extra_night_rate, pct_extra = _package_prices(
				pkg, pkg_doc, dates, adults, children, rate_quantum(property), moved=len(segments) > 1)
			party = frappe._dict(name="", property=property, adults=adults, children=children,
			                     check_in_date=dates[0], check_out_date=add_days(dates[-1], 1))
			package_prices.update({day: (*price, pkg_doc, party) for day, price in prices.items()})

	# Package entitlements span every segment that sold the same package.
	# Include elapsed locks when preparing the first/last posting dates.
	sold_packages = {day: values[2].name for day, values in package_prices.items()}
	for day, row in (locked_nights or {}).items():
		if day in types and "package_id" in row:
			sold_packages[day] = row.get("package_id")
	package_dates = {}
	for day, sold in sorted(sold_packages.items()):
		if sold:
			package_dates.setdefault(sold, []).append(day)
	fulfilled = {}
	if exclude_reservation and any(el.allowance_basis == "Fixed Per Stay"
	                               for _, _, doc, _ in package_prices.values() for el in doc.get("elements") or []):
		from kamra.packages import fixed_package_postings
		fulfilled = fixed_package_postings(exclude_reservation)
	for _rate, _label, doc, party in package_prices.values():
		party.package_dates = package_dates.get(doc.name, [])
		party.fixed_postings = fulfilled

	# Nights the desk priced by hand. Anything that would also move the room
	# price is refused rather than quietly dropped or stacked on the typed
	# figure: the guest was told that exact price.
	typed = normalize_night_prices(night_prices, check_in_date, check_out_date)
	# The desk's reservation discount, validated before anything is priced
	# and taken off the room nights once the rate plan has priced them.
	eff_rate_cur = effective_rate_currency(property, contract_tariff=contract_tariff, rate_plan=rate_plan)
	disc = normalize_discounts(
		discount_type, discount_value, night_discounts,
		check_in_date, check_out_date, property=property,
		discount_currency=discount_currency, rate_currency=eff_rate_cur,
	)
	if typed:
		refused = (
			(voucher_code, _("a voucher")),
			(rate_plan and not company_plan, _("a rate plan")),
			(company_plan, _("the company's negotiated rate plan")),
			(agreed_rate, _("an agreed rate")),
			(los, _("the long-stay discount")),
			(package_prices, _("a holiday package")),
			(disc, _("a discount")),
		)
		for hit, what in refused:
			if hit:
				refuse_with_night_prices(what)
	package_days = set(package_prices)
	for day, row in (locked_nights or {}).items():
		if day in types and "package_id" in row:
			if row.get("package_id"):
				package_days.add(day)
			else:
				package_days.discard(day)
	validate_package_discount(disc, package_days)

	def room_tax_at(day, tariff):
		return room_gst_rate(property, night_room_types.get(day, rt), tariff + night_over_cap)

	for day in _stay_nights(check_in_date, check_out_date):
		date = day
		night_rt = night_room_types.get(day, rt)
		if day in package_prices:
			rate, label, doc, party = package_prices[day]
			gst = room_tax_at(day, rate)
			factor = Decimal(1) + gst / 100 if inclusive else Decimal(1)
			entry_rates.append(rate)
			sold_gross = rate if inclusive else None
			rate /= factor
			rate, night_tax, effective, meta = _package_night_price(party, doc, rate, gst, day, sold_gross)
			nightly.append({"date": day, "rate": float(rate), "gst_rate": float(effective),
			                "demand_premium_pct": 0, "package": label, "package_id": doc.name,
			                "occupancy": 0, **meta})
			exact_nets.append(rate)
			room_total += rate
			room_tax += night_tax
			continue
		night_type = types.get(str(date), room_type)
		small_ok = small_groups[night_type]
		rate = season_adjust(
			property, date,
			occupancy_rate(night_rt, adults, children, date,
			               allow_small_group=small_ok),
			night_type
		)
		# demand pricing: when the house fills past a hurdle tier, the
		# premium applies and the tier's floor holds - decided here, in
		# code, never by the caller
		if str(date) not in occ_cache:
			occ_cache[str(date)] = forecast_occupancy(
				property, date, exclude=exclude_reservation)
		rate, tier = demand_adjust(property, night_type, date, rate,
		                           occupancy=occ_cache[str(date)])
		if agreed_rate:
			# a rate the desk agreed replaces the card and the premium; a
			# contract over a tariff change agrees each night's own rate
			rate, tier = _dec((agreed_nights or {}).get(str(date), agreed_rate)), None
		hand = typed.get(str(date))
		if hand is not None:
			# a night the desk priced: replaces the card, the season and
			# any demand premium. In a tax-inclusive property the typed
			# figure is gross, and the slab / back-out below read it the
			# way they read the card.
			rate, tier = hand, None
		night_extra = (Decimal(0) if agreed_rate or hand is not None else
		               extra_person_charge(night_rt, adults, children, date, allow_small_group=small_ok))
		if los_pct:
			off = rate * (Decimal(1) - los_pct / Decimal(100))
			# never below the owner's floor or the hurdle tier's minimum for
			# this night (a rate already under them is not raised by them)
			rail = rail_for_day(rails, night_type,
			                    getdate(date).strftime("%a").lower())
			floor = max(_dec(rail.floor_price) if rail else Decimal(0),
			            _dec(tier["min_rate"]) if tier else Decimal(0))
			floor = min(rate, floor)
			entry_floor += floor
			off = max(off, floor)
			gst_off = room_gst_rate(property, night_rt, off + night_over_cap)
			saved = rate - off
			los_saved += (saved / (Decimal(1) + gst_off / Decimal(100))
			              if inclusive else saved)
			los_floor += (floor / (Decimal(1) + gst_off / Decimal(100))
			              if inclusive else floor)
			rate = off
		# The agreed amount for extra beds counts toward the slab even though
		# it bills as its own line: GST reads what the unit fetches for the
		# day, not the occupancy its rate card started from. A room at 7,000
		# with 2,000 of extra beds is a 9,000 night, so 18%, not 5%.
		gst = room_tax_at(day, rate)
		entry_rates.append(rate)
		extra = min(night_extra, rate)
		entry_extras += extra
		extra_person_total += Fraction(extra) * 100 / (100 + Fraction(gst)) if inclusive else Fraction(extra)
		if inclusive:
			# configured price is gross — back out the taxable value
			rate = rate / (Decimal(1) + gst / Decimal(100))
		nightly.append({"date": str(date), "package_id": None, "rate": float(rate),
		                "gst_rate": float(gst),
		                "demand_premium_pct": tier["premium_pct"] if tier else 0,
		                "occupancy": occ_cache[str(date)],
		                **({"hand_set": True, "typed_price": float(hand)}
		                   if hand is not None else {})})
		exact_nets.append(rate)
		room_total += rate
		room_tax += rate * gst / Decimal(100)

	# Hourly / block day-use: replace the one nightly rate with hours/blocks
	# from the planned slot. Overnight stays and Nightly day-use plans are
	# untouched. An agreed desk rate still wins.
	if day_use and not agreed_rate:
		from kamra.day_use import quote_day_use_amount
		# Gross nightly (before tax back-out) as the Full-day overstay stand-in.
		nightly_gross = room_total * (Decimal(1) + (
			_dec(nightly[0]["gst_rate"]) / Decimal(100) if nightly else Decimal(0)
		)) if inclusive else room_total
		day_use_meta = quote_day_use_amount(
			property, rate_plan, check_in_time, check_out_time, nightly_gross)
		if day_use_meta:
			gross = _dec(day_use_meta["amount"])
			gst = room_gst_rate(property, night_room_types.get(str(check_in_date), rt), gross + night_over_cap)
			rate = (gross / (Decimal(1) + gst / Decimal(100))
			        if inclusive else gross)
			nightly[0] = {
				"date": str(check_in_date), "rate": float(rate),
				"gst_rate": float(gst),
				"demand_premium_pct": 0,
				"occupancy": occ_cache.get(str(check_in_date), 0),
				"billing_basis": day_use_meta["billing_basis"],
				"units": day_use_meta["units"],
				"unit_rate": float(
					rate / _dec(day_use_meta["units"])
					if day_use_meta["units"] else rate),
				"hours": day_use_meta["hours"],
			}
			exact_nets = [rate]
			room_total = rate
			room_tax = rate * gst / Decimal(100)
			# Hourly/block plans own the room total; nightly modifiers do not
			# stack on top (Absolute would wipe the hour math).
			rate_plan_applied = True
		else:
			rate_plan_applied = False
	else:
		rate_plan_applied = False

	prop_currency = property_currency(property)
	planned_by_plan = False
	if rate_plan and not agreed_rate and not rate_plan_applied:
		planned_by_plan = True
		old_room_total = room_total
		settled_tariffs = False
		if package_prices:
			planned, room_tax = _plan_package_nights(
				rate_plan, nightly, package_prices, entry_rates, entry_extras, entry_floor,
				prop_currency, inclusive, room_tax_at)
			rounded = True
		else:
			planned, rounded = plan_stay_nights(
				rate_plan, [(net, _dec(n["gst_rate"])) for net, n in zip(exact_nets, nightly, strict=True)],
				extra_person_total, inclusive, los_floor, currency=prop_currency,
				inclusive_tariffs=entry_rates if inclusive else None)
			# Preserve the plan's selling price when it crosses a slab. For an
			# inclusive rate, the adjusted gross now backs out a different tax.
			room_tax = Decimal(0)
			for i, (tariff, night) in enumerate(zip(planned, nightly, strict=True)):
				old_gst = _dec(night["gst_rate"])
				price = round_rate_amount(tariff, 0, currency=prop_currency)
				gst = _dec(room_tax_at(night["date"], price))
				if gst != old_gst:
					night["gst_rate"] = float(gst)
					rounded = True  # lock the adjusted net for this date
				if inclusive:
					settled_tariffs |= price != tariff
					night["sold_room_gross"] = price
					planned[i] = price / (1 + gst / 100)
				room_tax += planned[i] * gst / 100
		exact_nets = list(planned)
		if settled_tariffs and not rounded:
			# When fractional selling prices settle per night, keep each net
			# residual on its own date across stay extensions.
			lock_unit = Decimal(1).scaleb(-night_rate_places(property))
			planned = [net.quantize(lock_unit, rounding=ROUND_HALF_UP) for net in planned]
			rounded = True
		room_total = sum(planned, Decimal(0))
		if old_room_total:
			los_saved *= room_total / old_room_total
		if rounded:
			# each night's own rounded price: the booking locks exactly these
			for night, rate in zip(nightly, planned, strict=True):
				night["planned_rate"] = float(rate)

	# SAP TCURX / OPERA: 0%-tax stays (including bridged properties where the
	# native invoice owns tax) must not carry fractions of the currency's
	# smallest unit. Round each 0%-tax night at the line so charges_total
	# stays equal to the sum of lines while every line is payable.
	if planned_by_plan:
		adjusted = [
			round_rate_amount(rate, 0, "Nearest", prop_currency) if not _dec(n["gst_rate"]) else rate
			for rate, n in zip(planned, nightly, strict=True)
		]
		if adjusted != planned:
			exact_nets = list(adjusted)
			for night, rate in zip(nightly, adjusted, strict=True):
				night["planned_rate"] = float(rate)
			room_total = sum(adjusted, Decimal(0))
			room_tax = sum((rate * _dec(n["gst_rate"]) / Decimal(100) for rate, n in zip(adjusted, nightly, strict=True)),
			               Decimal(0))
	else:
		zero_tax_adjusted = False
		for idx, n in enumerate(nightly):
			if _dec(n["gst_rate"]):
				continue
			raw = _dec(n["rate"])
			rnd = round_rate_amount(raw, 0, "Nearest", prop_currency)
			if rnd != raw:
				n["rate"] = float(rnd)
				exact_nets[idx] = rnd
				zero_tax_adjusted = True
		if zero_tax_adjusted:
			room_total = sum((_dec(n["rate"]) for n in nightly), Decimal(0))

	# Preserve each night's exact pre-discount, pre-remainder taxable rate (9dp)
	# before _discount_nights() or quote_night_rows() rounds or absorbs remainders.
	_q9 = Decimal("0.000000001")
	for n, exact_net in zip(nightly, exact_nets, strict=True):
		n["quoted_base_rate"] = float(exact_net.quantize(_q9, rounding=ROUND_HALF_UP))

	# Gross, discount and net stay apart (the base rate is never overwritten):
	# the discount comes off the accommodation only, after every rule that
	# sets the room's price, so meals, extras and levies keep their own. The
	# base and the discount are on the basis the desk entered the discount
	# (gross where rates include tax), so a cut that drops a night into a
	# lower tax slab still reads as the cut it is.
	room_base_total = room_total + (room_tax if inclusive else Decimal(0))
	reservation_discount = Decimal(0)
	prop = frappe.get_cached_doc("Property", property)
	levy_inclusive = (
		booked_levy_inclusive(frappe.db.get_value("Reservation", exclude_reservation, "quote_snapshot"))
		if exclude_reservation else cint(prop.get("room_levy_inclusive"))
	)
	if disc:
		if inclusive and levy_inclusive:
			# With the levy inside the price a night sells at its exact gross. The
			# discount comes off that, as on a booked night (rediscount_locked_nights),
			# never off a gross rebuilt from the rounded net (0.01 away at 18%).
			from kamra.ledger import minor_unit
			for n, exact in zip(nightly, exact_nets, strict=True):
				n.setdefault("sold_room_gross", sold_night_gross(
					exact, n["gst_rate"], minor_unit(property), n.get("package_tax")))
		room_total, room_tax, room_base_total, reservation_discount = _discount_nights(
			property, rt, nightly, room_total, disc, inclusive, night_over_cap, agreed_rate,
			night_room_types=night_room_types, contract_tariff=contract_tariff,
			rate_plan=rate_plan, exact_nets=exact_nets)
	for n in nightly:
		n.setdefault("base_rate", n["rate"])
		n.setdefault("discount_type", None)
		n.setdefault("discount_value", 0)
		n.setdefault("discount_currency", None)
		n.setdefault("discount_amount", 0)
		n.setdefault("discount_source", None)
		n.setdefault("fixed_rate", 1 if agreed_rate else 0)
		if "contract_currency" not in n:
			tn = contract_night_tariff(contract_tariff, n["date"], allow_stepped=True)
			if tn is not None:
				t_cur, t_gross, _t_fx = tn
				gross_r = float(round_rate_amount(t_gross, 0, "Nearest", t_cur))
				n["contract_currency"] = t_cur
				n["contract_base_rate"] = gross_r
				n["contract_discount_amount"] = 0.0
				n["contract_rate"] = gross_r
	# Freeze the sold gross after a discount, slab change or package split. Posting
	# must reproduce it even after the booked net rounds in the night table.
	gross_unit = None
	if inclusive and (agreed_rate or disc or planned_by_plan or any(sold_packages.values()) or levy_inclusive):
		from kamra.ledger import minor_unit
		gross_unit = minor_unit(property)
		for n, exact in zip(nightly, exact_nets, strict=True):
			if "sold_room_gross" in n:
				n["sold_room_gross"] = float(n["sold_room_gross"])
				continue
			net = _dec(n["rate"]) if disc else exact
			n["sold_room_gross"] = float(sold_night_gross(net, n["gst_rate"], gross_unit,
			                                             n.get("package_tax")))
		room_tax = sum((_dec(n["sold_room_gross"]) for n in nightly), Decimal(0)) - room_total
	if package_prices and locked_nights:
		# A package owns the destination price. Only elapsed move nights
		# retain a previous room price when the stay otherwise qualifies.
		locked_nights = {day: row for day, row in locked_nights.items() if day in types}
	if locked_nights and not day_use:
		room_total, room_tax, room_base_total, reservation_discount = \
			_pin_nights(nightly, locked_nights, inclusive,
			            places=night_rate_places(property), gross_unit=gross_unit,
			            priced_nets=[_dec(n["rate"]) for n in nightly] if disc else exact_nets)

	from kamra.folio import _fnb_gst
	fnb_rate = _fnb_gst(property)  # the country pack's F&B rate

	billable_nights = max(nights, 1)
	meal_total = meal_tax = Decimal(0)
	meal_package = None
	if meal_plan:
		mp = frappe.get_doc("Meal Plan", meal_plan)
		flat = billable_nights * (
			adults * _dec(mp.price_per_adult)
			+ children * _dec(mp.price_per_child)
		)
		if mp.get("package_elements") and mp.property == property:
			from kamra.ledger import minor_unit
			from kamra.packages import fixed_package_postings, meal_element_package

			if not exclude_reservation or not frappe.db.get_value("Reservation", exclude_reservation, "share_group_id"):
				party = frappe._dict(name=exclude_reservation, property=property, adults=adults, children=children,
				                     check_in_date=check_in_date, check_out_date=check_out_date, fixed_postings={})
				if exclude_reservation and any(el.allowance_basis == "Fixed Per Stay" for el in mp.package_elements):
					party.fixed_postings = fixed_package_postings(exclude_reservation)
				nets = [_dec(n["rate"]) for n in nightly] if disc or locked_nights else exact_nets
				meal_package = meal_element_package(mp, property)
				meal_party = party
				net_delta, tax_delta, meal_total, meal_tax, flat = _quote_meal_elements(
					party, meal_package, nightly, nets, package_prices,
					locked_nights or {}, inclusive, minor_unit(property))
				room_total += net_delta
				room_tax += tax_delta
		if inclusive:
			flat /= Decimal(1) + _dec(fnb_rate) / Decimal(100)
		meal_total += flat
		meal_tax += flat * _dec(fnb_rate) / Decimal(100)

	# The folio posts the agreed extra bed as a separate taxable base even
	# when room tariffs include tax. Lock the room slab for that line;
	# mixed-rate package components retain their exact tax in package_tax.
	over_cap = night_over_cap * len(nightly)
	over_cap_tax = Decimal(0)
	if night_over_cap:
		for night in nightly:
			if "room_gst_rate" in night:
				night["gst_rate"] = night["room_gst_rate"]
			over_cap_tax += night_over_cap * _dec(night["gst_rate"]) / 100

	subtotal = room_total + meal_total

	discount = Decimal(0)
	voucher_name = None
	voucher_reference = {}
	if voucher_code:
		v = validate_voucher(property, voucher_code, max(nights, 1),
		                     check_limits=check_voucher_limits)
		voucher_name = v.name
		if v.discount_type == "Percent":
			discount = subtotal * _dec(v.value) / Decimal(100)
		else:
			home = property_currency(property)
			v_currency = (v.get("currency") or "").strip().upper() or home
			tx_amount = _dec(v.value)
			amount, fx = tx_amount, Decimal(1)
			if v_currency != home:
				tx_amount = round_rate_amount(tx_amount, 0, currency=v_currency)
				tariff = contract_tariff or {}
				tariff = tariff.get("tariff") or tariff
				fx = _dec(tariff.get("fx_rate")) if tariff.get("currency") == v_currency else Decimal(0)
				if not fx.is_finite() or fx <= 0:
					posting = posting_fx_rate(property, v_currency)
					if not posting:
						frappe.throw(_("No exchange rate from {0} to {1} is available for the business date.")
						             .format(v_currency, home), frappe.ValidationError)
					fx = posting[0]
				amount = round_rate_amount(tx_amount * fx, 0, currency=home)
			discount = min(amount, subtotal)
			voucher_reference = {"voucher_currency": v_currency, "voucher_tx_amount": float(tx_amount),
			                     "voucher_fx_rate": float(fx)}
		# ponytail: the floor guard covers long-stay stays only; a voucher
		# or rate plan alone keeps its old behaviour
		discount = min(discount, max(Decimal(0), subtotal - los_floor))

	tariff_net_total = room_total
	included_levy = included_levy_tax = Decimal(0)
	if levy_inclusive:
		from kamra.ledger import minor_unit
		unit = minor_unit(property)
		payable_fraction = 1 - discount / subtotal if subtotal else Decimal(1)
		meal_discount = (meal_total * (1 - payable_fraction)).quantize(unit, rounding=ROUND_HALF_UP)
		voucher_net = meal_discount
		voucher_tax = (meal_tax * (1 - payable_fraction)).quantize(unit, rounding=ROUND_HALF_UP)
		room_total = room_tax = Decimal(0)
		for n, exact in zip(nightly, exact_nets, strict=True):
			gst = _dec(n.get("room_gst_rate", n["gst_rate"]))
			tariff = _dec(n["sold_room_gross"]) if inclusive else (
				_dec(n["rate"]) if disc or locked_nights else exact)
			room, vat, fee, fee_vat = inclusive_levy_night(tariff * payable_fraction, gst, prop, unit)
			# The voucher is posted separately. Leave its share on the room
			# line, then reverse precisely that base and VAT on the voucher.
			if discount:
				reduction = tariff - (tariff * payable_fraction).quantize(unit, rounding=ROUND_HALF_UP)
				net_off = (reduction / (1 + gst / 100) if inclusive else reduction).quantize(unit, rounding=ROUND_HALF_UP)
				tax_off = reduction - net_off if inclusive else (net_off * gst / 100).quantize(unit, rounding=ROUND_HALF_UP)
				room += net_off
				vat += tax_off
				voucher_net += net_off
				voucher_tax += tax_off
			package = package_prices.get(n["date"])
			doc = package[2] if package else None
			if doc and doc.get("elements"):
				party = package[3]
			elif meal_package and not n.get("locked_meal_amount"):
				doc, party = meal_package, meal_party
			if doc and doc.get("elements"):
				room, vat, _effective, _meta = _package_night_price(
					party, doc, room, gst, n["date"], room + vat if inclusive else None)
			n.update(room_net=float(room), room_tax=float(vat), levy_net=float(fee), levy_tax=float(fee_vat),
			         levy_gst_rate=float(gst) if cint(prop.get("room_levy_taxable") if prop.get("room_levy_taxable") is not None else 1) else 0)
			room_total += room
			room_tax += vat
			included_levy += fee
			included_levy_tax += fee_vat
		subtotal = room_total + meal_total
		discount = voucher_net
		if voucher_code:
			voucher_reference["voucher_tax_amount"] = float(voucher_tax)

	taxable = subtotal - discount
	# discount reduces tax proportionally across the blended rate
	gross_tax = room_tax + meal_tax
	tax = gross_tax * (taxable / subtotal) if subtotal else Decimal(0)
	if levy_inclusive:
		tax = gross_tax - voucher_tax

	# Cleaning fee (ADR-008): separate line; taxable at room GST when enabled.
	cleaning = _dec(prop.get("cleaning_fee") or 0)
	cleaning_tax = Decimal(0)
	# the lines taxed like the room (cleaning, pets, a taxable levy) take the
	# room's own tax rate, a full comp included
	avg_gst = stay_room_tax_rate(room_tax, room_total, nightly)
	if cleaning > 0:
		if cint(prop.get("cleaning_fee_taxable") if prop.get("cleaning_fee_taxable") is not None else 1):
			if inclusive:
				cleaning = cleaning / (Decimal(1) + avg_gst / Decimal(100))
			cleaning_tax = cleaning * avg_gst / Decimal(100)
		tax += cleaning_tax
		total_base = taxable + cleaning
	else:
		total_base = taxable

	# The extra beds bill as their own line rather than buried in the room
	# rate: the guest is told what the house costs and what the extra beds
	# cost, and the desk agreed the second number separately. A rate plan or
	# a discount does not touch it - it is a figure a person agreed.
	if over_cap > 0:
		tax += over_cap_tax
		total_base += over_cap

	# Pets: their own line, taxed at the stay's room GST like the cleaning
	# fee. A voucher discounts the stay, not the pet charge.
	pets = max(0, cint(pets))
	pet_fee = pet_charge_amount(prop, pets, billable_nights)
	pet_tax = Decimal(0)
	if pet_fee > 0:
		if inclusive:
			pet_fee = pet_fee / (Decimal(1) + avg_gst / Decimal(100))
		pet_tax = pet_fee * avg_gst / Decimal(100)
		tax += pet_tax
		total_base += pet_fee

	# Room levy (municipality fee, city / tourism tax): a % of the room rate
	# net of discount and/or a fixed amount per occupied room-night (a local
	# hotel tax), posted per night as its own folio line
	levy_pct = _dec(prop.get("room_levy_percent") or 0)
	levy_fixed = _dec(prop.get("room_levy_per_night") or 0)
	levy = levy_tax = Decimal(0)
	if not levy_inclusive and levy_pct > 0 and room_total:
		room_net = room_total * (taxable / subtotal) if subtotal else room_total
		levy = room_net * levy_pct / Decimal(100)
	if not levy_inclusive and levy_fixed > 0:
		levy += levy_fixed * billable_nights
	if levy:
		if cint(prop.get("room_levy_taxable")
		        if prop.get("room_levy_taxable") is not None else 1):
			levy_tax = levy * avg_gst / Decimal(100)
		tax += levy_tax
		total_base += levy

	if levy_inclusive:
		levy, levy_tax = included_levy, included_levy_tax
		total_base += levy
		tax += levy_tax

	effective_pct = float(tax / total_base * 100) if total_base else 0
	# Document-level currency minor-unit rounding (SAP TCURX style: e.g. whole
	# UGX on tax-exclusive stays, never per-line rounding that loses a shilling).
	currency = prop.get("currency") or property_currency(property)
	if tax:
		total = round_rate_amount(total_base + tax, 0, "Nearest", currency)
		tax = total - total_base
	else:
		total = total_base

	deposit_required = float(prop.get("security_deposit_amount") or 0)

	room_label = "Room nights"
	if day_use_meta:
		room_label = day_use_meta.get("description") or "Day use"
	line_items = [
		{
			"component": "accommodation",
			"description": room_label,
			"amount": float(room_total),
			"tax_amount": float(room_tax * (taxable / subtotal) if subtotal else 0),
			"tax_rate": float(room_tax / room_total * 100) if room_total else 0,
			"is_tax_inclusive": bool(inclusive),
			"nights_applied": billable_nights,
		},
	]
	if los_saved > 0:
		# already inside the room nights above: shown, not subtracted again
		line_items[0]["description"] = (
			f"Room nights, long stay {float(los_pct):g}% off")
		line_items[0]["long_stay_discount"] = round(float(los_saved), 2)
	if reservation_discount > 0:
		# the desk's discount is inside the room nights too: gross and
		# discount are shown beside the net, never subtracted again
		line_items[0]["base_amount"] = float(room_base_total)
		line_items[0]["reservation_discount"] = float(reservation_discount)
	if meal_total:
		line_items.append({
			"component": "meal_plan",
			"description": "Meal plan",
			"amount": float(meal_total),
			"tax_amount": float(meal_tax * (taxable / subtotal) if subtotal else 0),
			"nights_applied": billable_nights,
		})
	if over_cap > 0:
		line_items.append({
			"component": "over_capacity",
			"description": "Extra guests by arrangement",
			"amount": float(over_cap),
			"tax_amount": float(over_cap_tax),
			"tax_rate": float(over_cap_tax / over_cap * 100) if over_cap else 0,
			"is_tax_inclusive": False,
			"nights_applied": billable_nights,
		})
	if cleaning > 0:
		line_items.append({
			"component": "cleaning_fee",
			"description": "Cleaning fee",
			"amount": float(cleaning),
			"tax_amount": float(cleaning_tax),
			"nights_applied": 0,
		})
	if pet_fee > 0:
		line_items.append({
			"component": "pet_charge",
			"description": f"Pets × {pets}",  # noqa: RUF001
			"amount": float(pet_fee),
			"tax_amount": float(pet_tax),
			"nights_applied": billable_nights
				if prop.get("pet_charge_basis") == "Per night" else 0,
		})
	if levy:
		levy_label = _room_levy_label(prop)
		line_items.append({
			"component": "room_levy",
			"description": levy_label,
			"amount": float(levy),
			"tax_amount": float(levy_tax),
			"nights_applied": billable_nights,
		})
	if discount:
		line_items.append({
			"component": "promotion",
			"description": "Discount",
			"amount": -float(discount),
			"tax_amount": 0.0,
			"nights_applied": billable_nights,
		})

	adv_pct, adv_season = advance_percent(property, stay_rules)

	contract_summary = None
	tariff_inner = (
		contract_tariff.get("tariff")
		if isinstance(contract_tariff, dict) and isinstance(contract_tariff.get("tariff"), dict)
		else (contract_tariff if isinstance(contract_tariff, dict) else None)
	)
	if tariff_inner:
		t_cur = (tariff_inner.get("currency") or "").strip().upper()
		t_fx = _dec(tariff_inner.get("fx_rate"))
		if t_cur and t_cur != (currency or "").strip().upper() and t_fx > 0:
			c_base = sum((_dec(n.get("contract_base_rate")) for n in nightly), Decimal(0))
			c_disc = sum((_dec(n.get("contract_discount_amount")) for n in nightly), Decimal(0))
			c_base = round_rate_amount(c_base, 0, "Nearest", t_cur)
			c_disc = round_rate_amount(c_disc, 0, "Nearest", t_cur)
			c_net = max(round_rate_amount(c_base - c_disc, 0, "Nearest", t_cur), Decimal(0))
			c_tax = Decimal(0)
			for n in nightly:
				n_tx = _dec(n.get("contract_rate"))
				n_gst = _dec(n.get("gst_rate"))
				if levy_inclusive and n_tx > 0:
					c_tax += round_rate_amount((_dec(n["room_tax"]) + _dec(n["levy_tax"])) / t_fx, 0, currency=t_cur)
				elif n_gst > 0 and n_tx > 0:
					if inclusive:
						c_tax += round_rate_amount(n_tx * n_gst / (Decimal(100) + n_gst), 0, "Nearest", t_cur)
					else:
						c_tax += round_rate_amount(n_tx * n_gst / Decimal(100), 0, "Nearest", t_cur)
			c_tax = round_rate_amount(c_tax, 0, "Nearest", t_cur)
			c_after_tax = c_net if inclusive else round_rate_amount(c_net + c_tax, 0, "Nearest", t_cur)
			extra_levy = Decimal(0) if levy_inclusive else levy + levy_tax
			has_extras = bool(meal_total or over_cap or cleaning or pet_fee or extra_levy or discount)
			extras_home = float(round_rate_amount(
				meal_total + meal_tax + over_cap + over_cap_tax + cleaning + cleaning_tax
				+ pet_fee + pet_tax + extra_levy - discount,
				0, "Nearest", currency,
			)) if has_extras else 0.0
			contract_summary = {
				"currency": t_cur,
				"fx_rate": float(t_fx),
				"fx_date": tariff_inner.get("fx_date"),
				"fx_lock_policy": tariff_inner.get("fx_lock_policy") or rate_plan_fx_policy(rate_plan),
				"room_base_total": float(c_base),
				"room_discount_total": float(c_disc),
				"room_net_total": float(c_net),
				"room_tax_included": bool(inclusive),
				"room_tax_amount": float(c_tax),
				"room_after_tax_total": float(c_after_tax),
				"has_home_currency_extras": has_extras,
				"home_extras_total": extras_home,
				"extras_home_total": extras_home,
			}

	from frappe.utils import now_datetime
	out = {
		"nights": nights,
		"day_use": day_use,
		"nightly": nightly,
		"room_total": float(room_total),
		"meal_total": float(meal_total),
		"cleaning_fee": float(cleaning),
		"over_capacity_total": float(over_cap),
		"pets": pets,
		"pet_charge": float(pet_fee),
		"room_levy": float(levy),
		"room_levy_inclusive": levy_inclusive,
		**({"tariff_net_total": float(tariff_net_total),
		    "room_levy_label": _room_levy_label(prop),
		    "room_levy_per_night": float(levy_fixed),
		    "room_levy_percent": float(levy_pct),
		    "room_levy_taxable": cint(prop.get("room_levy_taxable") if prop.get("room_levy_taxable") is not None else 1),
		    "room_tax_included": int(bool(inclusive))}
		   if levy_inclusive else {}),
		# every discount on the stay: the voucher plus the desk's discount
		# (which is already inside room_total, the net accommodation)
		"discount": float(discount + reservation_discount),
		# the voucher's part on its own: what the folio posts as its line
		"voucher_discount": float(discount),
		**voucher_reference,
		# the accommodation before the desk's discount and the discount
		# itself, both on the basis the desk entered it (gross where rates
		# include tax): base less discount is what the guest pays for the room
		"room_base_total": float(room_base_total),
		"reservation_discount_total": float(reservation_discount),
		"voucher": voucher_name,
		# the long-stay discount already taken off the room nights
		"long_stay": {"rule": los.name, "min_nights": int(los.min_nights),
		              "percent": float(los_pct),
		              "amount": round(float(los_saved), 2)}
		if los_saved > 0 else None,
		# what the booking should secure in advance: the % its dates ask
		# for (a season's advance %, else the property's usual deposit %)
		"advance": {"percent": adv_pct, "season": adv_season,
		            "amount": booking_advance_amount(total, adv_pct, currency)},
		"package": {
			"name": pkg.name,
			"package_name": pkg.package_name,
			"package_nights": pkg_nights,
			"extra_night_percent": pct_extra,
			"extra_night_price": float(extra_night_rate if len(segments[-1][1]) > pkg_nights else pkg.extra_night_price or 0),
			"inclusions": pkg.inclusions or "",
			"folio_display_mode": getattr(pkg_doc, "folio_display_mode", None) or "Inclusive",
			"elements_count": len(pkg_doc.get("elements") or []),
			"flyer_image": pkg.flyer_image or None,
			"ota_strategy": pkg.ota_strategy,
			"ota_daily_rate": float(pkg.ota_daily_rate or 0)
		} if pkg else None,
		"rate_plan": rate_plan or None,
		"amount_before_tax": float(total_base),
		"tax_percent": round(effective_pct, 2),
		"tax_amount": float(tax),
		"amount_after_tax": float(total),
		"line_items": line_items,
		"totals": {
			# before every discount, so subtotal - discount + tax is the total
			"subtotal": float(subtotal + reservation_discount + cleaning + pet_fee + levy),
			"discount": float(discount + reservation_discount),
			"tax": float(tax),
			"total": float(total),
			"deposit_required": deposit_required,
		},
		"currency": currency,
		"property_currency": currency,
		"rate_currency": eff_rate_cur or currency,
		"discount_currency": (disc or {}).get("stay_currency"),
		**({"contract_summary": contract_summary} if contract_summary else {}),
		"quote_version": 1,
		# the date rules this stay runs into, so a booking page or an agent
		# can say why a stay needs two nights or full payment
		"stay_rules": {k: stay_rules[k] for k in (
			"minimum_nights", "season", "non_refundable", "full_payment",
			"is_holiday", "holiday", "advance_percent", "advance_season")},
		"is_holiday": stay_rules["is_holiday"],
		"quoted_at": str(now_datetime()),
	}
	if day_use_meta:
		out["day_use_billing"] = {
			"billing_basis": day_use_meta["billing_basis"],
			"units": day_use_meta["units"],
			"hours": day_use_meta["hours"],
			"unit_rate": day_use_meta["unit_rate"],
			"full_day": bool(day_use_meta.get("full_day")),
			"description": day_use_meta.get("description"),
		}
	return out
