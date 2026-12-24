"""Whitelisted API for the Kamra front-desk UI.

Every endpoint here is also, by design, an agent tool: the same governed
surface serves the React console today and the MCP layer next.
"""

import json
import math
from contextlib import nullcontext
from contextvars import ContextVar
from functools import wraps

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, get_datetime, getdate, now_datetime, nowdate

from kamra.ownership import local_only, require_local_fiscal, require_local_tax
from kamra.labels import meal_plan_label, room_type_label
from kamra.branding import product_name, public_url
from kamra.authz import PROFORMA_DELIVERY_ROLES, proforma_capabilities
from kamra.authz import act_as, assert_property_access, require_it_admin, require_roles, scrub_pin_arguments
from kamra.install import AGENT_EMAIL

# The apps a property actually runs. The launcher and the sidebar read
# this so a serviced-apartment operator never sees an empty restaurant.
ALL_MODULES = ("front-desk", "housekeeping", "operations", "fnb", "events",
               "revenue", "finance", "booking-engine", "admin")


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Revenue Manager", "Housekeeping",
               "Housekeeping Supervisor", "Kamra Agent", "Night Auditor", "F&B Manager")
def enabled_modules(property: str) -> list:
	"""Which parts of Kamra this property runs. Empty setting = all of
	them, so an existing property keeps working untouched."""
	raw = frappe.db.get_value("Property", property, "enabled_modules")
	picked = [m.strip() for m in (raw or "").split(",") if m.strip()]
	return picked or list(ALL_MODULES)


@frappe.whitelist(methods=["POST"])
@require_roles("Hotel Admin")
def set_enabled_modules(property: str, modules) -> dict:
	"""Turn parts of the product on or off for one property."""
	if isinstance(modules, str):
		modules = [m.strip() for m in modules.split(",")]
	unknown = [m for m in modules if m and m not in ALL_MODULES]
	if unknown:
		frappe.throw(_("Unknown module(s): {0}").format(", ".join(unknown)))
	# Front desk is the product. Admin holds Settings, Rooms and Room
	# Types - switch it off and you lose the only screen that could switch
	# it back on, and the ability to add a room at all. Neither is optional.
	picked = sorted({m for m in modules if m} | {"front-desk", "admin"})
	frappe.db.set_value("Property", property, "enabled_modules",
	                    ",".join(picked))
	return {"ok": True, "modules": picked}


@frappe.whitelist(allow_guest=True, methods=["GET"])
def csrf_token():
	"""The session's current CSRF token. An open tab asks for it when its
	page-load token went stale because someone signed in or out in another
	tab (Frappe rotates the token on login). None for a guest. A GET, like
	the boot page that already carries the token, and readable only by the
	same origin."""
	if frappe.session.user == "Guest":
		return None
	return frappe.sessions.get_csrf_token()


PIN_SELF_SERVICE_ROLES = (
	"Finance", "Front Desk", "Revenue Manager", "Housekeeping", "F&B Manager",
	"Hotel Admin", "Night Auditor", "URY Manager", "URY Admin", "Accounts Manager",
	"Housekeeping Supervisor", "System Manager",
)


@frappe.whitelist(allow_guest=True)
def whoami():
	"""Current user + roles - drives which modules the UI shows.

	allow_guest so the SPA's initial "am I logged in?" probe returns
	{user: "Guest"} cleanly instead of a 403 in the console.
	"""
	user = frappe.session.user
	roles = frappe.get_roles(user)
	return {
		"user": user,
		"full_name": frappe.db.get_value("User", user, "full_name") or user,
		"roles": roles,
		"proforma_delivery_only": bool(latest_folio_proforma._kamra_roles.intersection(roles)
			and not folio_invoice._kamra_roles.intersection(roles)),
		"can_manage_approval_pin": (
			user not in ("Administrator", "Guest")
			and "Kamra Agent" not in roles
			and bool(set(PIN_SELF_SERVICE_ROLES).intersection(roles))
			and bool(frappe.db.get_value("User", user, "enabled"))
		),
	}


@frappe.whitelist()
@require_it_admin
def developer_info():
	"""REST base URL + whether the current user already has an API key.

	Drives the on-site Developers page. The secret itself is never returned
	here - Frappe stores it hashed; it's only shown once, at generation time.
	"""
	user = frappe.session.user
	return {
		"user": user,
		"has_key": bool(frappe.db.get_value("User", user, "api_key")),
		"base_url": frappe.utils.get_url(),
	}


@frappe.whitelist(methods=["POST"])
@require_it_admin
def generate_api_key():
	"""Generate (or rotate) the current user's REST API key + secret.

	Self-service: acts only on the signed-in user, so any authenticated staff
	member can mint a key scoped to their own roles. The secret is returned
	once here and stored hashed thereafter.
	"""
	user = frappe.session.user
	if user == "Guest":
		frappe.throw("Sign in to generate an API key.")
	doc = frappe.get_doc("User", user)
	api_secret = frappe.generate_hash(length=15)
	if not doc.api_key:
		doc.api_key = frappe.generate_hash(length=15)
	doc.api_secret = api_secret
	doc.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"api_key": doc.api_key, "api_secret": api_secret}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent", "Hotel Admin", "System Manager")
def upload_room_image():
	"""Uploads an image file for room types / properties to public files."""
	req = getattr(frappe.local, "request", None)
	files = getattr(req, "files", {}) if req else {}
	if "file" not in files:
		frappe.throw("No file uploaded.")
	file = files["file"]
	filename = file.filename
	content = file.stream.read()

	from frappe.utils.file_manager import save_file
	saved = save_file(filename, content, None, None, is_private=0)
	return {"file_url": saved.file_url}


def _assert_within_guardrails(guardrails, room_type, rate: float,
                              start_date, end_date,
                              property: str | None = None) -> list:
	"""Refuse a rate that breaks the owner's rails on any day in the range,
	and return the rails that were actually applied.

	Rails can be scoped to days of the week, so a property can hold a hard
	weekend floor while still allowing a midweek discount. The most specific
	rail wins for each day: room-type + days, then room-type, then
	property-wide + days, then property-wide.
	"""
	applied: list = []
	if not guardrails:
		return applied
	from frappe.utils import add_days, date_diff

	from kamra.localization import money_text
	from kamra.pricing import rail_for_day

	span = min(int(date_diff(end_date, start_date)) + 1, 92)
	checked: set = set()
	for i in range(span):
		day = add_days(start_date, i)
		day_abbr = getdate(day).strftime("%a").lower()
		if day_abbr in checked:
			continue  # the rails repeat weekly; one check per weekday is enough
		checked.add(day_abbr)
		rail = rail_for_day(guardrails, room_type, day_abbr)
		if not rail:
			continue
		if rail.name not in applied:
			applied.append(rail.name)
		prop = property or (rail.get("property") if isinstance(rail, dict) else getattr(rail, "property", None))
		scope = f" on {day_abbr.title()}" if rail.days_of_week else ""
		if rate < float(rail.floor_price):
			frappe.throw(
				f"Blocked by guardrail {rail.name}: {money_text(prop, rate)} is below "
				f"the floor of {money_text(prop, rail.floor_price)}{scope}."
			)
		if rate > float(rail.ceiling_price):
			frappe.throw(
				f"Blocked by guardrail {rail.name}: {money_text(prop, rate)} is above "
				f"the ceiling of {money_text(prop, rail.ceiling_price)}{scope}."
			)
	return applied


@frappe.whitelist()
@require_roles("Revenue Manager", "Kamra Agent")
def set_room_rate(property: str, room_type: str, start_date: str,
                  end_date: str, rate: float, reason: str = "",
                  agent: str | None = None, days_of_week: list | str | None = None):
	"""Set the nightly rate for a room type over a date range - bounded by
	the owner's Rate Guardrails (PRD FR-30). This is the Revenue Agent's
	write tool: it can never price outside the rails.

	Guardrails still clamp the rate; the change is recorded in the action log.
	"""
	from kamra.booking_refs import resolve_room_type
	room_type = resolve_room_type(property, room_type)
	rate = float(rate)

	guardrails = frappe.get_all(
		"Rate Guardrail",
		filters={"property": property, "disabled": 0,
		         "room_type": ("in", [room_type, "", None])},
		fields=["name", "property", "room_type", "floor_price", "ceiling_price",
		        "days_of_week"],
	)
	rails_applied = _assert_within_guardrails(guardrails, room_type, rate,
	                                          start_date, end_date,
	                                          property=property)

	# the hurdle is the DYNAMIC floor: when demand tiers are active for any
	# date in range, a manual rate can't undercut the minimum sell rate
	from frappe.utils import add_days, date_diff

	# Validate hurdle rates for each day in range
	from kamra.localization import money_text
	from kamra.pricing import demand_tier
	for i in range(min(int(date_diff(end_date, start_date)) + 1, 92)):
		day = add_days(start_date, i)
		tier = demand_tier(property, room_type, day)
		if tier and tier["min_rate"] and rate < tier["min_rate"]:
			frappe.throw(
				f"Blocked by the hurdle rate: occupancy for {day} is "
				f"{tier['occupancy']:.0f}%, so the minimum sell rate is "
				f"{money_text(property, round(tier['min_rate']))} - "
				f"{money_text(property, round(rate))} undercuts it."
			)

	from frappe.utils import date_diff

	season_name_suffix = f" {days_of_week}" if days_of_week else ""
	days_str = ",".join(days_of_week) if isinstance(days_of_week, list) else days_of_week

	season = frappe.get_doc({
		"doctype": "Season",
		"property": property,
		"season_name": f"Rate set {room_type_label(room_type, property)} {start_date}→{end_date}{season_name_suffix}",
		# scope it to the room type the caller priced - a blank room_type
		# would set this rate for every room type in the house
		"room_type": room_type,
		"start_date": start_date,
		"end_date": end_date,
		"adjustment_type": "Absolute",
		"adjustment_value": rate,
		"priority": 100,
		"days_of_week": days_str
	})
	season.insert()
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("set_room_rate", "Season", season.name, property,
	           minutes_saved=6, rationale=reason or (
	               f"Set {room_type_label(room_type, property)} rate "
	               f"{money_text(property, round(rate))} "
	               f"for {start_date}→{end_date}"))
	from kamra.webhooks import emit_rate_overridden
	emit_rate_overridden(property, {
		"scope": "room_type", "season": season.name, "room_type": room_type,
		"rate": rate, "start_date": str(start_date), "end_date": str(end_date),
		"days_of_week": days_str or None, "reason": (reason or "").strip() or None})
	return {
		"season": season.name, "rate": rate,
		"guardrail_checked": rails_applied[0] if rails_applied else None,
		"guardrails_checked": rails_applied,
	}


def _sum_briefing_money(values, currency: str | None) -> float:
	from decimal import Decimal

	from kamra.ledger import _round_currency
	from kamra.pricing import _minor_unit

	total = sum((Decimal(str(v or 0)) for v in values), Decimal(0))
	return _round_currency(total, _minor_unit(currency))


def _owner_briefing_periods(property: str, day, yesterday):
	"""Return canonical Period v1 payloads for today, yesterday, MTD and YTD."""
	from kamra import kpi
	from kamra.kpi import period as period_kpis
	from kamra.localization import financial_year_start, pack_for

	# Match manager_flash's 14-day outlet span lineage so cross-day POS room
	# charges are excluded consistently across owner_briefing, flash and dashboards.
	span = kpi.sales(property, add_days(day, -13), day, by_date=True)
	by_date = {row["date"]: row for row in span.get("by_date", ())}

	def _outlet_for(target):
		row = by_date.get(str(target))
		if not row or not row.get("available"):
			return None
		lineage = list(dict.fromkeys((*span.get("postings", ()), *row.get("postings", ()))))
		return {**row, "postings": lineage}

	day_details: dict = {}
	day_period = period_kpis(
		property, day, day, id="day", outlet_data=_outlet_for(day), details=day_details
	)
	yesterday_details: dict = {}
	yesterday_period = period_kpis(
		property,
		yesterday,
		yesterday,
		id="day",
		outlet_data=_outlet_for(yesterday),
		details=yesterday_details,
	)

	month_start = day.replace(day=1)
	if month_start == day:
		mtd_period = {**day_period, "id": "mtd"}
	else:
		mtd_period = period_kpis(property, month_start, day, id="mtd")

	fy_start = financial_year_start(pack_for(property), day)
	if fy_start == month_start:
		ytd_period = {**mtd_period, "id": "ytd"}
	else:
		ytd_period = period_kpis(property, fy_start, day, id="ytd")

	return (
		{
			"day": day_period,
			"today": day_period,
			"yesterday": yesterday_period,
			"mtd": mtd_period,
			"ytd": ytd_period,
		},
		day_details,
		yesterday_details,
	)


@frappe.whitelist()
@require_roles(reject_blank_property=True)
def owner_briefing(property: str, date: str | None = None):
	"""Deterministic numbers for the owner's morning briefing (PRD FR-70).
	An LLM turns this into prose; it never invents the figures."""
	from kamra.business_date import get_business_date
	from kamra.dashboards import owner_exceptions

	assert_property_access(property)

	resolved_date = (date.strip() if isinstance(date, str) else date) or get_business_date(property)
	day = getdate(resolved_date)
	day_str = str(day)
	yesterday = getdate(add_days(day, -1))
	yesterday_str = str(yesterday)

	periods, day_details, yesterday_details = _owner_briefing_periods(property, day, yesterday)
	day_period = periods["day"]
	yesterday_period = periods["yesterday"]
	currency = day_period["currency"]

	from kamra.movements import departure_counts

	arrivals_due = frappe.db.count(
		"Reservation",
		{"property": property, "status": "Confirmed", "check_in_date": day_str},
	)
	arrivals = frappe.db.count(
		"Reservation",
		{"property": property, "status": ("in", ["Confirmed", "Checked In"]), "check_in_date": day_str},
	)
	dep = departure_counts(property, day_str, day_str)
	departures_due = int(dep.get("departures") or 0)
	departures = departures_due + int(dep.get("checked_out") or 0)

	open_tickets = frappe.get_all(
		"Service Ticket",
		filters={"property": property,
		         "status": ("in", ["Open", "In Progress"])},
		fields=["name", "subject", "priority", "due_by"],
	)

	minutes = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(minutes_saved), 0) FROM `tabAgent Action Log`
		WHERE property = %(property)s AND DATE(creation) = %(date)s
		""",
		{"property": property, "date": yesterday_str},
	)[0][0]

	audit = frappe.db.get_value(
		"Night Audit Run", {"property": property, "business_date": yesterday_str,
		                    "status": ("!=", "Draft")},
		["name", "room_charges_posted", "no_shows_flagged"], as_dict=True,
	)

	next_7 = availability_calendar(property, day_str, 7)
	pickup = [
		{"date": c["date"],
		 "rooms_available": sum(
			 rt["cells"][i]["available"] for rt in next_7["room_types"]
		 )}
		for i, c in enumerate(next_7["room_types"][0]["cells"])
	] if next_7["room_types"] else []

	return {
		"date": day_str,
		"currency": currency,
		"occupancy_pct": day_period["rooms"]["occupancy_pct"],
		"rooms_occupied": day_period["rooms"]["occupied"],
		"rooms_total": day_period["supply"]["physical"],
		"sellable": day_period["supply"]["sellable"],
		"available_rooms": day_period["supply"]["sellable"],
		"ooo_rooms": day_period["supply"]["ooo"],
		"os_rooms": day_period["supply"]["oos"],
		"room_revenue_today": day_period["rooms"]["earned"],
		"revenue_today": day_period["total_revenue"],
		"adr": day_period["rooms"]["adr"],
		"revpar": day_period["rooms"]["revpar"],
		"trevpar": day_period["trevpar"],
		"allowances_today": _sum_briefing_money(day_period["allowances"].values(), currency),
		"collections_today": day_period["collections"]["total"],
		"collections": day_period["collections"],
		"outlet_warning": day_details.get("outlet_warning"),
		"periods": periods,
		"arrivals_today": arrivals,
		"arrivals_due": arrivals_due,
		"departures_today": departures,
		"departures_due": departures_due,
		"yesterday": {
			"date": yesterday_str,
			"exceptions": owner_exceptions(property, yesterday_str),
			"rooms_sold": yesterday_period["rooms"]["sold"],
			"rooms_occupied": yesterday_period["rooms"]["occupied"],
			"sellable": yesterday_period["supply"]["sellable"],
			"occupancy_pct": yesterday_period["rooms"]["occupancy_pct"],
			"room_revenue": yesterday_period["rooms"]["earned"],
			"billed_room_revenue": yesterday_period["rooms"]["billed"],
			"deferral": yesterday_period["rooms"]["deferral"],
			"adr": yesterday_period["rooms"]["adr"],
			"revpar": yesterday_period["rooms"]["revpar"],
			"trevpar": yesterday_period["trevpar"],
			"departments": yesterday_period["departments"],
			"outlets": yesterday_period["outlets"],
			"allowances": yesterday_period["allowances"],
			"allowances_total": _sum_briefing_money(yesterday_period["allowances"].values(), currency),
			"total_revenue": yesterday_period["total_revenue"],
			"collections": yesterday_period["collections"],
			"outlet_warning": yesterday_details.get("outlet_warning"),
			"rooms_by_category": yesterday_details.get("rooms_by_category", {}),
			"night_audit": audit,
			"agent_minutes_saved": float(minutes or 0),
		},
		"open_tickets": open_tickets,
		"next_7_days_availability": pickup,
	}


def _apply_country_defaults(p: dict):
	"""The country picks the pack; the pack knows the currency and clock.
	Explicit values from the caller always win."""
	country = (p.get("country") or "").strip()
	if not country:
		return
	p["country"] = country
	from kamra.localization import pack_for_country
	pack = pack_for_country(country)
	cur = p.get("currency") or getattr(pack, "DEFAULT_CURRENCY", None)
	if cur and frappe.db.exists("Currency", cur):
		p["currency"] = cur
		frappe.db.set_value("Currency", cur, "enabled", 1)
	elif p.get("currency"):
		frappe.throw(f"Unknown currency {p['currency']}.")
	if not p.get("timezone") and getattr(pack, "DEFAULT_TIMEZONE", None):
		p["timezone"] = pack.DEFAULT_TIMEZONE
	# a flat-VAT pack's rate seeds the property rate (the Property controller
	# fills the same pack defaults for any other insert); on ERP bridge sites
	# folio lines stay at 0% (KMR-TAX-001) because accounting owns tax
	from kamra.erp_bridge import is_bridge_active
	if p.get("gst_rate_low") in (None, "") and getattr(pack, "DEFAULT_VAT", None) and not is_bridge_active():
		p["gst_rate_low"] = float(pack.DEFAULT_VAT)
	# the levy's name follows the country; its % is the operator's to set
	if not p.get("room_levy_label") and getattr(pack, "ROOM_LEVY_LABEL", None):
		p["room_levy_label"] = pack.ROOM_LEVY_LABEL


def default_floor(room_number: str) -> str:
	"""Best-guess floor for a room the wizard creates without one.

	Hotel numbering puts the floor before the last two digits (101 -> 1,
	1205 -> 12). Floor 0 and anything that isn't hotel numbering (1, G01,
	"Room 3", "Villa A") is a small place's ground floor.
	"""
	n = str(room_number or "").strip()
	if n.isdigit() and len(n) >= 3 and int(n[:-2]):
		return str(int(n[:-2]))
	return "Ground"


@frappe.whitelist()
def setup_property(payload):
	"""One-call property onboarding - the wizard's submit button and the
	migration agent's tool. payload = {property:{property_name, city,
	gstin?, phone?, ...}, room_types:[{code,name,base_price,adults?,
	extra_adult_price?,tax_percent?}], rooms:[{room_type_code,
	numbers:["101","102"]}], meal_plans:[{code,label?,price_per_adult}]}"""
	if isinstance(payload, str):
		payload = json.loads(payload)
	frappe.only_for(("System Manager", "Hotel Admin"))

	p = payload["property"]
	from kamra.property_presets import apply_kind_defaults, skip_meal_plans
	apply_kind_defaults(p)
	_apply_country_defaults(p)
	# Inventory topology: rooms (hotel / multi-unit) or whole_property (entire place).
	topology = (payload.get("inventory_topology") or "rooms").strip()
	if topology not in ("rooms", "whole_property"):
		frappe.throw(f"Unknown inventory_topology '{topology}'")

	if frappe.db.exists("Property", p["property_name"]):
		frappe.throw(f"Property '{p['property_name']}' already exists.")

	prop = frappe.get_doc({"doctype": "Property", **p})
	prop.insert()
	# property scope is enforced: a creator pinned to their first property
	# must not lose sight of the one they just added
	from kamra.authz import restricted_properties
	if restricted_properties() is not None:
		frappe.get_doc({
			"doctype": "User Permission", "user": frappe.session.user,
			"allow": "Property", "for_value": prop.name,
			"apply_to_all_doctypes": 1,
		}).insert(ignore_permissions=True)
	try:
		from kamra.property_presets import KIND_STR, normalize_kind
		from kamra.turnover import ensure_default_profile
		ensure_default_profile(
			prop.name,
			str_defaults=normalize_kind(prop.property_kind) == KIND_STR,
		)
	except Exception:
		frappe.log_error(title="Turnover Profile ensure after setup_property")

	# What the owner switched on (guided setup). Empty keeps the default:
	# every module, exactly as before.
	picked_modules = payload.get("modules")
	if picked_modules:
		unknown = [m for m in picked_modules if m not in ALL_MODULES]
		if unknown:
			frappe.throw(_("Unknown module(s): {0}").format(", ".join(unknown)))
		prop.db_set("enabled_modules", ",".join(
			sorted(set(picked_modules) | {"front-desk", "admin"})))
	wants = [w for w in (payload.get("wants") or []) if w in ("channel-manager", "whatsapp")]
	if wants:
		prop.db_set("setup_wants", ",".join(wants))
	pos_made = {}
	if payload.get("pos"):
		from kamra.onboarding import create_pos_setup
		pos_made = create_pos_setup(prop.name, payload["pos"])

	rt_by_code = {}
	weekends_created = 0
	for rt in payload.get("room_types", []):
		# Entire-place listings use Villa so the SIU backfill creates a
		# whole_property sellable unit (ADR-001 / ADR-002).
		category = rt.get("room_category", "Private")
		if topology == "whole_property":
			category = "Villa"
		doc = frappe.get_doc({
			"doctype": "Room Type",
			"property": prop.name,
			"room_type_code": rt["code"],
			"room_type_name": rt["name"],
			"base_price": rt["base_price"],
			"base_occupancy": rt.get("base_occupancy", 2),
			"extra_adult_price": rt.get("extra_adult_price", 0),
			"adults_capacity": rt.get("adults", 2),
			"children_capacity": rt.get("children", 1),
			"room_category": category,
			"air_conditioning": rt.get("air_conditioning", ""),
			"free_child_age": rt.get("free_child_age", 0),
			# unset = the country pack's standard rate, not an Indian slab
			"tax_percent": rt.get("tax_percent"),
		})
		doc.insert()
		rt_by_code[rt["code"]] = doc.name

		# Auto-create a Season for weekend (Fri+Sat) pricing if provided
		weekend_price = rt.get("weekend_price")
		if weekend_price and float(weekend_price) > 0:
			import datetime
			year_end = str(datetime.date.today().replace(year=datetime.date.today().year + 2))
			frappe.get_doc({
				"doctype": "Season",
				"property": prop.name,
				"season_name": f"{rt['name']} Weekend",
				"room_type": doc.name,
				"start_date": str(datetime.date.today()),
				"end_date": year_end,
				"adjustment_type": "Absolute",
				"adjustment_value": float(weekend_price),
				"days_of_week": "fri, sat",
				"priority": 100,
			}).insert()
			weekends_created += 1

	rooms_created = 0
	for spec in payload.get("rooms", []):
		rt_name = rt_by_code.get(spec["room_type_code"])
		if not rt_name:
			frappe.throw(f"Unknown room type code {spec['room_type_code']}")
		for num in spec["numbers"]:
			num = str(num).strip()
			frappe.get_doc({
				"doctype": "Room", "property": prop.name,
				"room_number": num, "room_type": rt_name,
				# the Today room board groups by floor - never leave it blank
				"floor": str(spec.get("floor") or "").strip() or default_floor(num),
			}).insert()
			rooms_created += 1

	# Entire-place with no physical rooms: still create a whole_property SIU
	# via Room Type Villa sync / backfill.
	meal_plans_created = 0
	if not skip_meal_plans(prop.property_kind):
		for mp in payload.get("meal_plans", []):
			frappe.get_doc({
				"doctype": "Meal Plan", "property": prop.name,
				"code": mp["code"], "label": mp.get("label"),
				"price_per_adult": mp.get("price_per_adult", 0),
				"price_per_child": mp.get("price_per_child", 0),
				"is_default": mp.get("is_default", 0),
			}).insert()
			meal_plans_created += 1

	from kamra.savings import log_action
	log_action("setup_property", "Property", prop.name, prop.name,
	           minutes_saved=45,
	           rationale=f"Onboarded {prop.name} ({prop.property_kind}): "
	                     f"{len(rt_by_code)} room types, {rooms_created} rooms",
	           channel="API")
	# Ensure Sellable Units exist for the new inventory (ADR-001).
	siu_stats = {}
	try:
		from kamra.siu.units import backfill_property
		siu_stats = backfill_property(prop.name)
	except Exception:
		frappe.log_error(title="Sellable Unit backfill after setup_property")
	return {"property": prop.name, "room_types": len(rt_by_code),
	        "rooms": rooms_created,
	        "meal_plans": meal_plans_created,
	        "property_kind": prop.property_kind,
	        "inventory_topology": topology,
	        "pos": pos_made,
	        "sellable_units": siu_stats}



@frappe.whitelist()
def import_bookings(property: str, bookings):
	"""Bulk booking import - the switch-over tool. Each row: {guest_name,
	phone?, room_type_code, check_in, check_out, adults?, children?,
	amount_after_tax?, channel?, status?}. Rows with a fixed amount keep
	it (auto_price off); others are priced by the engine."""
	if isinstance(bookings, str):
		bookings = json.loads(bookings)
	frappe.only_for(("System Manager", "Hotel Admin"))
	from kamra.authz import assert_property_access
	assert_property_access(property)

	created, errors = [], []
	for i, row in enumerate(bookings):
		try:
			rt = frappe.db.get_value(
				"Room Type",
				{"property": property, "room_type_code": row["room_type_code"]},
			)
			if not rt:
				raise frappe.ValidationError(
					f"unknown room type code {row['room_type_code']}")
			guest = _find_or_create_guest(row["guest_name"], row.get("phone"),
			                              property, where="an import")
			doc = frappe.get_doc({
				"doctype": "Reservation",
				"property": property,
				"guest": guest,
				"room_type": rt,
				"check_in_date": row["check_in"],
				"check_out_date": row["check_out"],
				"adults": row.get("adults", 2),
				"children": row.get("children", 0),
				"source": "PMS",
				"channel": row.get("channel"),
				"auto_price": 0 if row.get("amount_after_tax") else 1,
			})
			if row.get("amount_after_tax"):
				doc.amount_after_tax = row["amount_after_tax"]
				# the import is the governed writer of its fixed amount
				# (Reservation.guard_locked_nights)
				doc.flags.kamra_night_rates_writer = True
			doc.insert()
			if row.get("status") in ("Checked In", "Cancelled"):
				doc.status = row["status"]
				doc.save()
			created.append(doc.name)
		except Exception as e:
			errors.append({"row": i + 1,
			               "guest": row.get("guest_name"),
			               "error": str(e)[:160]})

	from kamra.savings import log_action
	log_action("import_bookings", "Property", property, property,
	           minutes_saved=2 * len(created),
	           rationale=f"Imported {len(created)} bookings "
	                     f"({len(errors)} skipped)",
	           channel="API")
	return {"created": len(created), "reservations": created[:50],
	        "errors": errors}


def _pack_tax_id_label(prop) -> str:
	from kamra.localization import pack_for
	return pack_for(prop.name).locale(prop).get("tax_id_label") or "Tax ID"


def _pack_tax_label(property: str) -> str:
	from kamra.localization import pack_for
	prop = frappe.get_cached_doc("Property", property)
	return pack_for(property).locale(prop).get("tax_label") or "Tax"


def _stay_money(res):
	"""The GRC's money line: what the stay owes and what's been taken -
	advances and held deposits called out separately."""
	folio = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest"},
		["name", "grand_total", "payments_total", "balance"], as_dict=True)
	if not folio:
		return None
	fdoc = frappe.get_doc("Folio", folio.name)
	rows = fdoc.payments or []
	def ksum(kind):
		return sum(float(r.amount or 0) for r in rows
		           if (r.payment_kind or "Payment") == kind)
	from kamra.folio import security_deposit_held_on_folio, settlement_balance
	from kamra.ledger import _currency_places, _round_currency
	return {
		"folio": folio.name,
		"grand_total": float(folio.grand_total or 0),
		"paid_total": float(folio.payments_total or 0),
		"balance": settlement_balance(fdoc),
		"advance": ksum("Advance"),
		"deposit_held": _round_currency(
			max(0.0, security_deposit_held_on_folio(fdoc)),
			_currency_places(res.property),
		),
		"refunded": -ksum("Refund"),
	}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def registration_card(reservation: str):
	"""Everything the printed GRC (guest registration card) needs."""
	from kamra.day_use import format_hhmm as _format_hhmm
	res = frappe.get_doc("Reservation", reservation)
	guest = frappe.get_doc("Guest", res.guest)
	from kamra.public_api import precheckin_registration, registration_names

	registration = precheckin_registration(res)
	names = registration_names(registration, allow_partial=True)
	profile = {**guest.as_dict(), **registration}
	profile["id_file"] = res.get("id_document") or guest.get("id_file")
	profile["address_proof_file"] = res.get("precheckin_address_file") or guest.get("address_proof_file")
	prop = frappe.get_doc("Property", res.property)
	return {
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				prop.address_line, prop.city, prop.state, prop.pincode])),
			"gstin": prop.gstin, "phone": prop.phone, "email": prop.email,
			"tax_id_label": _pack_tax_id_label(prop),
			"checkin_time": str(prop.checkin_time or ""),
			"checkout_time": str(prop.checkout_time or ""),
		},
		"money": _stay_money(res),
		"readiness": {
			"id_on_file": bool(profile.get("id_file") or profile.get("id_number")),
			"address_on_file": bool(profile.get("address_proof_file")),
			"occupants": len(res.get("occupants") or []),
			"pax": int(res.adults or 0) + int(res.children or 0),
			"precheckin_status": res.get("precheckin_status") or "Not sent",
			"signed": bool(res.get("precheckin_signature")),
		},
		"signature": res.get("precheckin_signature") or None,
		"tax_label": _pack_tax_label(res.property),
		"reservation": {
			"room_id": res.room,
			"room_number": frappe.db.get_value("Room", res.room, "room_number")
			               if res.room else None,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name")
			                  if res.room_type else None,
			"actual_check_in": str(res.actual_check_in) if res.get("actual_check_in") else None,
			"actual_check_out": str(res.actual_check_out) if res.get("actual_check_out") else None,
			"name": res.name, "status": res.status,
			"room": (res.room or "").split("-")[-1],
			"room_type": room_type_label(res.room_type, res.property),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			# the times agreed for this booking; the card falls back to the
			# property's standard times when none were set
			"planned_check_in_time": (
				_format_hhmm(res.planned_check_in_time) or None
				if res.get("planned_check_in_time") not in (None, "") else None
			),
			"planned_check_out_time": (
				_format_hhmm(res.planned_check_out_time) or None
				if res.get("planned_check_out_time") not in (None, "") else None
			),
			"nights": res.nights, "adults": res.adults,
			"children": res.children, "is_day_use": res.get("is_day_use"),
			"rate_total": float(res.amount_after_tax or 0),
			"advance_paid": float(res.advance_paid or 0),
			"company": res.get("company"),
			"booked_by_name": res.get("booked_by_name"),
			"source": res.source, "eta": res.get("eta"),
			"special_requests": res.special_requests,
			"precheckin_status": res.get("precheckin_status"),
		},
		"guest": {
			"full_name": names[0] if names else guest.full_name, "phone": guest.phone,
			"email": profile.get("email"), "nationality": profile.get("nationality"),
			"id_type": profile.get("id_type"), "id_number": profile.get("id_number"),
			"id_file": profile.get("id_file"),
			"address_proof_file": profile.get("address_proof_file"),
			"guest_id": guest.name,
			"billing_address": res.get("precheckin_billing_address"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				profile.get("address_line"), profile.get("city")])),
		},
		"occupants": [
			{"row": o.name, "full_name": o.full_name, "age": o.age or None,
			 "guest_stated_age": o.get("guest_stated_age") or None,
			 "gender": o.gender, "nationality": o.nationality,
			 "id_type": o.id_type, "id_number": o.id_number,
			 "phone": o.phone, "id_file": o.get("id_file"),
			 "arrived_at": _dt(o.get("arrived_at")), "left_at": _dt(o.get("left_at"))}
			for o in (res.get("occupants") or [])
		],
	}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Night Auditor", "Revenue Manager", "Kamra Agent")
def cash_summary(property: str, date: str | None = None,
                 to_date: str | None = None):
	"""Cashier reconciliation: what the system says was collected today,
	per payment mode - the number the drawer must match at shift close.

	Prefers Cashier Transaction totals (FO + POS); falls back to folio
	payments for properties that have not opened a till yet."""
	from kamra.business_date import get_business_date
	date = date or get_business_date(property)
	try:
		from kamra.cashier import cash_summary_v2
		return cash_summary_v2(property, date, to_date)
	except frappe.ValidationError:
		raise
	except Exception:
		pass
	rows = frappe.db.sql(
		"""
		SELECT fp.mode, COUNT(*) AS txns, COALESCE(SUM(fp.amount), 0) AS total
		FROM `tabFolio Payment` fp
		JOIN `tabFolio` f ON fp.parent = f.name
		WHERE f.property = %(property)s AND fp.posting_date BETWEEN %(date)s AND %(to)s
		GROUP BY fp.mode ORDER BY total DESC
		""",
		{"property": property, "date": date, "to": to_date or date}, as_dict=True,
	)
	return {"date": date, "modes": rows,
	        "grand_total": float(sum(r.total for r in rows)),
	        "source": "folio"}


_DEPOSIT_STATUSES = ("Confirmed", "Pending Payment", "Held")


def _confirm_status(res):
	"""Held / Pending Payment → Confirmed: money has secured the booking."""
	if res.status not in ("Pending Payment", "Held"):
		return
	if res.status == "Held":
		from kamra.settings import get_setting

		if not get_setting(res.property, "confirm_hold_on_advance"):
			return
	frappe.flags.kamra_status_transition = True
	try:
		res.status = "Confirmed"
		res.hold_expires_on = None
		res.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
	from kamra.reservation_state import resolve_paid_hold_expiry_alerts

	resolve_paid_hold_expiry_alerts(res.name, note="Hold confirmed on advance payment")
	res.reload()


def booking_advance_percent(res) -> float:
	"""The advance % this booking owes: the season % its dates asked for
	when it was priced (kept in its quote snapshot, so a later change to
	the season never re-bills it), else the property's deposit %."""
	snap = res.get("quote_snapshot")
	if snap is None and res.get("name"):
		snap = frappe.db.get_value("Reservation", res.name, "quote_snapshot")
	if snap:
		try:
			rules = (json.loads(snap) if isinstance(snap, str) else snap
			         ).get("stay_rules") or {}
			if float(rules.get("advance_percent") or 0) > 0:
				return float(rules["advance_percent"])
		except (ValueError, TypeError, AttributeError):
			pass  # unreadable snapshot: the property's usual %
	return float(frappe.get_cached_value("Property", res.property,
	                                     "deposit_pct") or 0)


def _deposit_state(res, *, for_payment=True) -> dict:
	"""What the booking should have secured it with (its advance %, the
	figure the quote promised), what has come in before arrival, and any
	link already out with the guest."""
	from kamra.fixed_charges import MissingFixedChargeRate
	from kamra.folio import existing_guest_window, reservation_advance_balance
	from kamra.ledger import _money, _round_currency, _settlement_places
	from kamra.pricing import _minor_unit, booking_advance_amount, property_currency

	currency = property_currency(res.property)
	pct = booking_advance_percent(res)
	expected = booking_advance_amount(res.amount_after_tax, pct, currency)
	paid = float(res.advance_paid or 0)
	native_places = _minor_unit(currency)
	places = _settlement_places(native_places, paid)
	window = existing_guest_window(res.name)
	can_take = res.status in _DEPOSIT_STATUSES
	state = {
		"pct": pct, "expected": expected, "paid": paid,
		"due": max(0.0, _round_currency(_money(expected) - _money(paid), places)),
		"link_url": window.payment_link_url if window else None,
		"link_amount": float(window.payment_link_amount) if window and window.payment_link_amount else None,
		"can_take": can_take,
	}
	if for_payment and can_take:
		try:
			balance = reservation_advance_balance(res, window)
		except MissingFixedChargeRate:
			# The drawer can show the booking while Finance refreshes the arrival rate.
			state["home_decimals"] = native_places
		else:
			state["home_decimals"] = _settlement_places(native_places, balance)
	return state


def _security_deposit_state(res) -> dict | None:
	try:
		from kamra.deposit import deposit_state
		return deposit_state(res)
	except Exception:
		frappe.log_error(title="security deposit state failed")
		return None


def _paid_with_key(key: str, *, reservation: str | None = None,
                   folio: str | None = None) -> str | None:
	"""The folio a payment with this idempotency key already landed on -
	scoped to one booking's folios, or to one folio."""
	return (frappe.db.sql(
		"""SELECT f.name FROM `tabFolio Payment` fp
		   JOIN `tabFolio` f ON f.name = fp.parent
		   WHERE fp.idempotency_key = %(key)s AND fp.parenttype = 'Folio'
		     AND (f.name = %(folio)s OR f.reservation = %(res)s) LIMIT 1""",
		{"key": key, "folio": folio or "", "res": reservation or ""})
		or [[None]])[0][0]


def _deposit_reservation(reservation: str):
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	if res.status not in _DEPOSIT_STATUSES:
		frappe.throw(_("A deposit is taken before arrival - this booking is "
		               "{0}. Take in-house payments on the folio.").format(
			res.status))
	return res


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def record_advance(reservation: str, amount: float, mode: str = "Cash",
                   reference: str | None = None, pin: str | None = None,
                   idempotency_key: str | None = None, currency: str | None = None,
                   quote_id: str | None = None, shared_reference_reason: str | None = None):
	"""Take a deposit / advance on a booking before arrival (#114). Opens
	the guest folio early so the money sits on the stay from day one and
	the balance at check-in is right; recorded through the shared receipt writer,
	so the till, cashier PIN and ledger see it like any other payment.
	A Held / Pending Payment booking is confirmed by it.

	Pass idempotency_key (one per "Take advance" press): a retry with the
	same key returns the first result instead of posting again."""
	# one advance at a time per booking: the lock serializes a double
	# submit, so advance_paid and the key check below see the first post
	frappe.get_doc("Reservation", reservation, for_update=True)
	key = (idempotency_key or "").strip() or None
	if key:
		res = frappe.get_doc("Reservation", reservation)
		from kamra.crs import assert_property_access
		assert_property_access(res.property)
		folio = _paid_with_key(key, reservation=res.name)
		if folio:
			return {"folio": folio, "status": res.status,
			        "deposit": _deposit_state(res), "idempotent_replay": 1}
	res = _deposit_reservation(reservation)
	amount = float(amount or 0)
	if amount <= 0:
		frappe.throw(_("Enter the deposit amount."))
	from kamra.localization import assert_payment_mode
	assert_payment_mode(res.property, mode, currency, pack_only=True)
	# money guards before any write: a locked till refuses cleanly
	from kamra.authz import require_cashier_pin
	from kamra.cashier import require_open_session
	require_cashier_pin(res.property, pin)
	require_open_session(res.property)

	_confirm_status(res)
	from kamra.folio import open_folio
	folio = open_folio(res)
	if frappe.db.get_value("Folio", folio, "property") != res.property:
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	posted = add_folio_payment(folio, mode, amount,
	                  reference=reference or f"deposit:{res.name}", pin=pin,
	                  kind="Advance", idempotency_key=key, currency=currency, quote_id=quote_id,
	                  shared_reference_reason=shared_reference_reason)
	amount = posted["payments"][-1]["amount"]
	from kamra.ledger import _currency_places
	places = max(_currency_places(res.property), 2)
	res.reload()
	from kamra.savings import log_action
	log_action("record_advance", "Folio", folio, res.property,
	           rationale=f"{mode} deposit {amount:,.{places}f} on {res.name}")
	return {"folio": folio, "status": res.status, "paid": amount,
	        "deposit": _deposit_state(res)}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def deposit_payment_link(reservation: str, amount: float | None = None):
	"""A payment link for the booking deposit - the deposit still due by
	default, or any amount the desk agrees with the guest. Paid through the
	gateway, it posts to the folio as an Advance (settle_payment_link)."""
	res = _deposit_reservation(reservation)
	amount = float(amount or 0) or _deposit_state(res)["due"]
	if amount <= 0:
		frappe.throw(_("No deposit is due - enter the amount to request."))
	from kamra.folio import open_folio
	from kamra.ledger import _currency_places
	from kamra.payments import create_payment_link
	link = create_payment_link(open_folio(res), amount=amount,
	                           purpose="Booking deposit")
	prop = frappe.get_cached_value("Property", res.property, "property_name")
	digits = _currency_places(res.property)
	link["message"] = _(
		"Hello {guest}, please pay the deposit of {cur} {amount} to secure "
		"your booking {ref} at {property} ({checkin} → {checkout}): {url}"
	).format(guest=res.guest_name, cur=link["currency"],
	         amount=f"{amount:,.{digits}f}", ref=res.name, property=prop,
	         checkin=res.check_in_date, checkout=res.check_out_date,
	         url=link["url"])
	link["deposit"] = _deposit_state(res)
	return link


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Hotel Admin")
def simulate_payment_link(reservation: str):
	"""Test mode only: act as the gateway and mark the outstanding link
	paid - for demos and training, never on a live gateway."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	from kamra.payments import _settings, settle_payment_link
	if not _settings(res.property).test_mode:
		frappe.throw(_("Only available while the payment gateway is in test mode."))
	f = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest"},
		["name", "payment_link_id", "payment_link_amount"], as_dict=True)
	if not f or not f.payment_link_id:
		frappe.throw(_("No payment link has been sent for this booking."))
	posted = settle_payment_link(f.name, f.payment_link_id,
	                             float(f.payment_link_amount or 0))
	res.reload()
	return {"posted": posted, "status": res.status,
	        "deposit": _deposit_state(res)}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Hotel Admin", "Kamra Agent")
def security_deposit(reservation: str):
	"""The stay's refundable security (damage) deposit: policy amount, what
	is held, withheld and refunded, its history and which actions are open."""
	from kamra.deposit import _reservation, deposit_state
	return deposit_state(_reservation(reservation))


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def collect_security_deposit(reservation: str, amount: float,
                             mode: str = "Cash", reference: str | None = None,
                             pin: str | None = None,
                             idempotency_key: str | None = None,
                             currency: str | None = None, quote_id: str | None = None,
                             shared_reference_reason: str | None = None):
	"""Take a refundable security deposit (villas: the damage deposit). Lands
	on the guest folio as a Security Deposit payment and in the Deposit
	ledger - a liability held for the guest, never revenue. Cashier PIN and
	open till as for any payment. `currency` is the money taken, where the
	deposit refund can return it in the same currency.

	Pass idempotency_key (one per Collect press): a retry with the same key
	returns the first result instead of posting again."""
	from kamra.deposit import collect_deposit
	return collect_deposit(reservation, amount, mode=mode, reference=reference,
	                       pin=pin, idempotency_key=idempotency_key, currency=currency, quote_id=quote_id,
	                       shared_reference_reason=shared_reference_reason)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Kamra Agent")
def waive_security_deposit(reservation: str, reason: str):
	"""Waive the property's security deposit for this stay (reason required).
	Refused once money has been taken - refund it instead."""
	from kamra.deposit import waive_deposit
	return waive_deposit(reservation, reason)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Hotel Admin")
def withhold_security_deposit(reservation: str, amount: float, reason: str,
                              evidence: str | None = None,
                              pin: str | None = None):
	"""Keep all or part of the held deposit against damage (reason required).
	The withheld part posts as a damage charge on the guest folio and moves
	from the Deposit ledger to the Guest ledger to pay it."""
	from kamra.deposit import withhold_deposit
	return withhold_deposit(reservation, amount, reason, evidence, pin=pin)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Hotel Admin")
def refund_security_deposit(reservation: str, amount: float | None = None,
                            mode: str | None = None, note: str | None = None,
                            pin: str | None = None,
                            reason_code: str | None = None,
                            idempotency_key: str | None = None,
                            lane: str = "desk",
                            source_row: str | None = None,
                            folio: str | None = None):
	"""Refund what is still held (all of it by default). Routes through the
	governed native deposit refund lane when enabled; otherwise preserves the
	legacy local deposit refund path and K-DEP-1 fail-fast guard."""
	from kamra.refunds import (
		deterministic_deposit_refund_key,
		native_ready_deposit,
		request_deposit_refund,
	)

	if native_ready_deposit():
		key = (idempotency_key or "").strip() or deterministic_deposit_refund_key(
			reservation=reservation,
			folio=folio,
			source_row=source_row,
			amount=amount,
			destination_mode=mode,
			reason_code=reason_code,
			lane=lane,
		)
		return request_deposit_refund(
			reservation,
			amount,
			destination_mode=mode,
			reason_code=reason_code,
			note=note or "",
			pin=pin,
			idempotency_key=key,
			lane=lane,
			source_row=source_row,
			folio=folio,
		)
	from kamra.deposit import refund_deposit
	return refund_deposit(reservation, amount, mode=mode, note=note, pin=pin)


@frappe.whitelist()
@require_roles("Front Desk", "Hotel Admin", "Kamra Agent")
def release_access_instructions(reservation: str, force: int = 0):
	from kamra.access import release_access
	return release_access(reservation, force=int(force or 0))


def _lock_reservation_for_inventory(reservation: str):
	"""Lock Property then Reservation FOR UPDATE under current_locking_read() (§1.1/§1.2)."""
	res_prop = frappe.db.get_value("Reservation", reservation, "property")
	if not res_prop:
		frappe.throw(_("Reservation {0} not found.").format(reservation), frappe.DoesNotExistError)
	assert_property_access(res_prop)
	from kamra.folio import current_locking_read
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory

	with current_locking_read():
		lock_property_for_inventory(res_prop)
		return frappe.get_doc("Reservation", reservation, for_update=True)


def _assert_active_hold_not_expired(res) -> None:
	from kamra.reservation_state import hold_money_held, hold_now

	if res.get("hold_expires_on") and get_datetime(res.hold_expires_on) <= hold_now(res.property):
		# Holds that already carry net payment/deposit are deliberately kept by expire_holds
		# (KMR-HOLD-006) so the desk — or record_advance — can confirm or extend them.
		has_money, _total = hold_money_held(res)
		if has_money:
			return
		exp_str = get_datetime(res.hold_expires_on).strftime("%Y-%m-%d %H:%M")
		frappe.throw(
			_(
				"KMR-HOLD-002: This hold expired at {0} and is awaiting release. Create a new booking or release the hold first."
			).format(exp_str),
			title=_("Hold expired"),
		)


@frappe.whitelist()
@require_roles("Front Desk", "Hotel Admin", "Kamra Agent")
def confirm_pending_reservation(reservation: str):
	"""Confirm a Held or Pending Payment reservation without requiring payment."""
	res = _lock_reservation_for_inventory(reservation)
	if res.status not in ("Held", "Pending Payment"):
		frappe.throw(
			_("KMR-HOLD-004: Only a held booking can be confirmed or extended here (this one is {0}).").format(res.status),
			title=_("Not a held booking"),
		)
	_assert_active_hold_not_expired(res)
	prev_status = res.status
	frappe.flags.kamra_status_transition = True
	try:
		res.status = "Confirmed"
		res.hold_expires_on = None
		res.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
	from kamra.reservation_state import is_tx_aborting_db_error, resolve_paid_hold_expiry_alerts

	resolve_paid_hold_expiry_alerts(res.name, note="Hold confirmed")
	dep_state = None
	try:
		from kamra.deposit import deposit_state, ensure_deposit_for_reservation

		ensure_deposit_for_reservation(res)
		dep_state = deposit_state(res)
	except Exception as exc:
		if is_tx_aborting_db_error(exc):
			raise
		frappe.log_error(
			title=f"Security deposit sync failed on hold confirm ({res.name})",
			reference_doctype="Reservation",
			reference_name=res.name,
			defer_insert=True,
		)
	from kamra.savings import log_action

	log_action(
		"confirm_hold",
		"Reservation",
		res.name,
		res.property,
		rationale=f"Confirmed {prev_status} reservation {res.name}",
	)
	return {"reservation": res.name, "status": res.status, "deposit_state": dep_state}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Kamra Agent")
def extend_hold(reservation: str, hold_expires_on: str):
	"""Extend the expiry window of an active Held or Pending Payment reservation."""
	res = _lock_reservation_for_inventory(reservation)
	if res.status not in ("Held", "Pending Payment"):
		frappe.throw(
			_("KMR-HOLD-004: Only a held booking can be confirmed or extended here (this one is {0}).").format(res.status),
			title=_("Not a held booking"),
		)
	_assert_active_hold_not_expired(res)
	from kamra.reservation_state import desk_hold_expiry

	# Blank requested expiry must refuse (never silently substitute the default).
	target_expiry = hold_expires_on if hold_expires_on not in (None, "") else "invalid"
	new_expiry = desk_hold_expiry(res.property, target_expiry, check_in_date=res.check_in_date)
	old_expiry = str(res.hold_expires_on) if res.get("hold_expires_on") else None
	res.hold_expires_on = new_expiry
	res.save(ignore_permissions=True)
	from kamra.reservation_state import resolve_paid_hold_expiry_alerts

	resolve_paid_hold_expiry_alerts(res.name, note=f"Hold extended to {new_expiry}")
	from kamra.savings import log_action

	log_action(
		"extend_hold",
		"Reservation",
		res.name,
		res.property,
		rationale=f"Extended hold {res.name}: {old_expiry or 'none'} → {new_expiry}",
		before_snapshot={"hold_expires_on": old_expiry},
		after_snapshot={"hold_expires_on": str(new_expiry)},
	)
	return {
		"reservation": res.name,
		"status": res.status,
		"hold_expires_on": str(new_expiry),
	}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def folio_payment_link(folio: str):
	from kamra.payments import create_payment_link
	return create_payment_link(folio)


@frappe.whitelist()
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_queue(property: str):
	"""The housekeeper's phone view: prioritized task queue + room board.
	Checkout cleans for rooms with an arrival today jump the queue."""
	from kamra.business_date import get_business_date
	from kamra.housekeeping import _occupied_rooms, turndown_is_current

	today = nowdate()
	arriving_rooms = set(frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Confirmed",
		         "check_in_date": today, "room": ("is", "set")},
		pluck="room",
	))

	tasks = frappe.get_all(
		"Housekeeping Task",
		filters={"property": property,
		         "status": ("in", ["Pending", "In Progress"])},
		fields=["name", "room", "task_type", "priority", "status", "notes",
		        "assigned_to_user", "assignment_status", "due_by", "creation", "business_date"],
		order_by="creation asc",
	)
	me = frappe.session.user
	now_dt = now_datetime()
	prio_rank = {"Urgent": 0, "High": 1, "Medium": 2, "Low": 3}
	for t in tasks:
		t["arrival_today"] = t.room in arriving_rooms
		t["mine"] = bool(t.assigned_to_user) and t.assigned_to_user == me
		t["claimable"] = not t.assigned_to_user
		t["overdue"] = bool(t.due_by and get_datetime(t.due_by) < now_dt)
	tasks.sort(key=lambda t: (
		not t["arrival_today"],
		0 if t.task_type == "Checkout Clean" else 1,
		prio_rank.get(t.priority, 9),
		str(t.creation),
	))

	rooms = frappe.get_all(
		"Room",
		filters={"property": property},
		fields=["name", "room_number", "floor", "housekeeping_status",
		        "occupancy_status", "os_oo_reason", "os_oo_until"],
		order_by="room_number asc",
	)

	rooms_by_name = {room.name: room for room in rooms}
	business_day = get_business_date(property)
	occupied = _occupied_rooms(property) if any(t.task_type == "Turndown" for t in tasks) else set()
	tasks = [task for task in tasks if task.task_type != "Turndown" or (
		task.room in rooms_by_name and turndown_is_current(
			task.business_date, business_day, rooms_by_name[task.room].housekeeping_status, task.room in occupied))]
	for task in tasks:
		room = rooms_by_name.get(task.room)
		task["room_number"] = room.room_number if room else None

	# guest context the housekeeper needs on the floor: who's in the room or
	# arriving, whether they're a VIP, their requests and arrival timing
	ctx = {}
	stays = frappe.get_all(
		"Reservation",
		filters={"property": property, "room": ("is", "set"),
		         "status": ("in", ["Confirmed", "Checked In"]),
		         "check_in_date": ("<=", today), "check_out_date": (">=", today)},
		fields=["room", "guest", "guest_name", "status", "special_requests",
		        "eta", "check_in_date", "check_out_date"],
	) + frappe.get_all(
		"Reservation",
		filters={"property": property, "room": ("is", "set"),
		         "status": "Confirmed", "check_in_date": today},
		fields=["room", "guest", "guest_name", "status", "special_requests",
		        "eta", "check_in_date", "check_out_date"],
	)
	vips = set(frappe.get_all(
		"Guest", filters={"name": ("in", [s.guest for s in stays if s.guest]), "vip": 1},
		pluck="name")) if stays else set()
	for s in stays:
		c = ctx.setdefault(s.room, {})
		if s.guest in vips:
			c["vip"] = 1
		if s.special_requests:
			c["special_requests"] = s.special_requests
		if str(s.check_in_date) == today:
			c["arrival_today"] = 1
			c["eta"] = str(s.eta or "")
			c["arriving_guest"] = s.guest_name
		if str(s.check_out_date) == today:
			c["departure_today"] = 1
		if s.status == "Checked In":
			c["in_house_guest"] = s.guest_name

	for r in rooms:
		r["arrival_today"] = r.name in arriving_rooms
		r.update(ctx.get(r.name, {}))
	# tasks carry the same context so a card can show the VIP star inline
	for t in tasks:
		c = ctx.get(t.room, {})
		t["vip"] = c.get("vip", 0)
		t["special_requests"] = t.get("special_requests") or c.get("special_requests")
		t["eta"] = c.get("eta")

	# completion media (proof-of-clean photos/videos) attached to each task
	task_names = [t.name for t in tasks]
	media = {}
	if task_names:
		for f in frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Housekeeping Task",
			         "attached_to_name": ("in", task_names)},
			fields=["attached_to_name", "file_url"], order_by="creation asc"):
			media.setdefault(f.attached_to_name, []).append(f.file_url)
	for t in tasks:
		t["media"] = media.get(t.name, [])

	return {"date": today, "tasks": tasks, "rooms": rooms}


@frappe.whitelist()
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_update_task(task: str, status: str):
	"""Start or complete a housekeeping task from the phone.

	An Inspection is completed by passing it: Done on an inspection is taken
	as Verified, which moves the room to Ready (inspection required by the
	turnover profile) or Inspected - never back to plain Clean. Verifying -
	an inspection or anyone's clean - is a supervisor's call, the same rule
	set_housekeeping_status applies to Inspected / Ready."""
	if status not in ("In Progress", "Done", "Verified"):
		frappe.throw("Status must be In Progress, Done or Verified.")
	doc = frappe.get_doc("Housekeeping Task", task)
	from kamra.housekeeping import assert_turndown_actionable
	assert_turndown_actionable(doc)
	if doc.task_type == "Inspection" and status == "Done":
		status = "Verified"
	if status == "Verified" and not _is_room_supervisor():
		frappe.throw(_("Only a housekeeping supervisor can pass an inspection "
		               "or verify a clean."), frappe.PermissionError)
	doc.status = status
	doc.save()
	if status in ("Done", "Verified"):
		from kamra.savings import log_action
		log_action("housekeeping_done", "Housekeeping Task", doc.name,
		           doc.property, minutes_saved=3,
		           rationale=f"{doc.task_type} for {doc.room} closed from mobile",
		           channel="API")
	return {"ok": True, "task": doc.name, "status": doc.status}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_upload_media(task: str):
	"""Attach a completion photo/video (proof of clean) to a housekeeping task.

	Uploaded from the housekeeper's phone while the room is being serviced. Stored
	public and attached to the task, so it stays with the record after the task
	closes and drops out of the live queue."""
	if not frappe.db.exists("Housekeeping Task", task):
		frappe.throw("Task not found.")
	req = getattr(frappe.local, "request", None)
	files = getattr(req, "files", {}) if req else {}
	if "file" not in files:
		frappe.throw("No file uploaded.")
	f = files["file"]
	content = f.stream.read()
	if len(content) > 25 * 1024 * 1024:
		frappe.throw("File is too large - keep photos/videos under 25 MB.")
	# endpoint-gated (Kamra authorizes on the route, not the doctype), so the
	# File is created ignore_permissions and attached to the task.
	saved = frappe.get_doc({
		"doctype": "File",
		"file_name": f.filename,
		"content": content,
		"attached_to_doctype": "Housekeeping Task",
		"attached_to_name": task,
		"is_private": 0,
	}).insert(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("hk_media_upload", "Housekeeping Task", task,
	           frappe.db.get_value("Housekeeping Task", task, "property"),
	           rationale=f"Completion media added to {task}", channel="API")
	return {"file_url": saved.file_url, "file_name": saved.file_name}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_delete_media(task: str, file_url: str):
	"""Remove a completion photo/video from a housekeeping task."""
	name = frappe.db.get_value("File", {
		"attached_to_doctype": "Housekeeping Task",
		"attached_to_name": task,
		"file_url": file_url,
	})
	if not name:
		frappe.throw("That file is not attached to this task.")
	frappe.delete_doc("File", name, ignore_permissions=True)
	return {"ok": True}


@frappe.whitelist()
@require_roles("Housekeeping", "Front Desk", "Hotel Admin", "Kamra Agent")
def hk_task_media(task: str):
	"""Completion photos/videos attached to one housekeeping task (newest first)."""
	return frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Housekeeping Task",
		         "attached_to_name": task},
		fields=["file_url"], order_by="creation desc", pluck="file_url")


@frappe.whitelist()
@require_roles("Housekeeping", "Front Desk", "Hotel Admin", "Kamra Agent")
def hk_room_media(room: str):
	"""Photos/videos from the room's LATEST cleaning only - so the front desk
	sees just the most recent clean, not older cycles. Lets reception confirm a
	room is genuinely guest-ready."""
	tasks = frappe.get_all("Housekeeping Task", filters={"room": room}, pluck="name")
	if not tasks:
		return []
	# the newest attached file marks the most recent cleaning that has media
	latest = frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Housekeeping Task",
		         "attached_to_name": ("in", tasks)},
		fields=["attached_to_name"], order_by="creation desc", limit=1)
	if not latest:
		return []
	return frappe.get_all(
		"File",
		filters={"attached_to_doctype": "Housekeeping Task",
		         "attached_to_name": latest[0].attached_to_name},
		fields=["file_url"], order_by="creation asc", pluck="file_url")


def _hk_staff(property: str) -> list[dict]:
	"""Enabled staff who can work housekeeping tasks at this property: a
	Housekeeping or Housekeeping Supervisor role, and no property
	restriction that leaves this one out."""
	holders = set(frappe.get_all(
		"Has Role",
		filters={"role": ("in", ["Housekeeping", "Housekeeping Supervisor"]),
		         "parenttype": "User",
		         "parent": ("not in", ["Administrator", "Guest"])},
		pluck="parent"))
	if not holders:
		return []
	from kamra.authz import restricted_properties
	users = frappe.get_all(
		"User", filters={"name": ("in", list(holders)), "enabled": 1},
		fields=["name", "full_name"], order_by="full_name asc")
	out = []
	for user in users:
		allowed = restricted_properties(user.name)
		if allowed is None or property in allowed:
			out.append({"user": user.name, "full_name": user.full_name or user.name})
	return out


@frappe.whitelist()
@require_roles("Housekeeping Supervisor", "Front Desk", "Kamra Agent")
def hk_staff(property: str):
	"""Who a supervisor can hand a housekeeping task to at this property."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	return _hk_staff(property)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Housekeeping", "Kamra Agent")
def hk_assign_task(task: str, user: str):
	"""A supervisor hands a task to a specific housekeeper (awaits accept).
	Attendants take work from the pool with hk_claim_task; handing a task to
	someone else is the supervisor's (or desk's) call, and only to a
	housekeeper who can work this property."""
	if not _is_room_supervisor():
		frappe.throw(_("Only a housekeeping supervisor can assign tasks."),
		             frappe.PermissionError)
	doc = frappe.get_doc("Housekeeping Task", task)
	from kamra.housekeeping import assert_turndown_actionable
	assert_turndown_actionable(doc)
	if doc.status not in ("Pending", "In Progress"):
		frappe.throw(_("Task {0} is already {1}.").format(doc.name, doc.status))
	if user not in {s["user"] for s in _hk_staff(doc.property)}:
		frappe.throw(_("{0} is not housekeeping staff at this property.").format(user))
	doc.assigned_to_user = user
	doc.assignment_status = "Assigned"
	doc.save()
	from kamra.savings import log_action
	log_action("hk_assign", "Housekeeping Task", doc.name, doc.property,
	           rationale=f"{doc.task_type} {doc.room} → {user}")
	return {"ok": True, "assignment_status": "Assigned", "assigned_to_user": user}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_claim_task(task: str):
	"""A housekeeper takes an unassigned task from the pool for themselves."""
	doc = frappe.get_doc("Housekeeping Task", task)
	from kamra.housekeeping import assert_turndown_actionable
	assert_turndown_actionable(doc)
	if doc.assigned_to_user and doc.assigned_to_user != frappe.session.user:
		frappe.throw(f"Already taken by {doc.assigned_to_user}.")
	doc.assigned_to_user = frappe.session.user
	doc.assignment_status = "Accepted"
	doc.save()
	return {"ok": True, "assignment_status": "Accepted"}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_accept_task(task: str):
	"""The assigned housekeeper accepts the task handed to them."""
	doc = frappe.get_doc("Housekeeping Task", task)
	from kamra.housekeeping import assert_turndown_actionable
	assert_turndown_actionable(doc)
	doc.assignment_status = "Accepted"
	if not doc.assigned_to_user:
		doc.assigned_to_user = frappe.session.user
	doc.save()
	return {"ok": True, "assignment_status": "Accepted"}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_reject_task(task: str, reason: str = ""):
	"""Decline a task - it drops back into the pool for someone else,
	keeping the reason on record."""
	doc = frappe.get_doc("Housekeeping Task", task)
	from kamra.housekeeping import assert_turndown_actionable
	assert_turndown_actionable(doc)
	who = doc.assigned_to_user or frappe.session.user
	doc.assigned_to_user = None
	doc.assignment_status = "Unassigned"
	doc.reject_reason = f"{who}: {reason}" if reason else who
	doc.save()
	from kamra.savings import log_action
	log_action("hk_reject", "Housekeeping Task", doc.name, doc.property,
	           rationale=f"{who} declined {doc.task_type} {doc.room}: {reason}")
	return {"ok": True, "assignment_status": "Unassigned"}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_log_item(property: str, item_description: str, condition: str = "Found",
                room: str | None = None):
	"""A floor housekeeper logs a lost/found/missing/damaged item from the
	phone. Lands in the Lost & Found register for the desk to reconcile."""
	doc = frappe.get_doc({
		"doctype": "Lost And Found Item",
		"property": property,
		"item_description": item_description,
		"condition": condition,
		"found_in_room": room or None,
		"found_on": nowdate(),
		"found_by": frappe.session.user,
		"status": "In Storage",
	}).insert()
	from kamra.savings import log_action
	log_action("lost_found_logged", "Lost And Found Item", doc.name, property,
	           rationale=f"{condition}: {item_description}"
	                     + (f" in {room}" if room else ""))
	return {"ok": True, "name": doc.name}


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def hk_post_consumable(room: str, charge_type: str, description: str,
                       amount: float):
	"""Housekeeping posts what they find in the room - minibar consumption or
	laundry - onto the in-house guest's folio. Scoped to those two types so
	the floor can't touch discounts, allowances or room charges."""
	if charge_type not in ("Minibar", "Laundry"):
		frappe.throw("Housekeeping can only post Minibar or Laundry.")
	if float(amount) <= 0:
		frappe.throw("Amount must be positive.")
	res = frappe.db.get_value(
		"Reservation",
		{"room": room, "status": "Checked In"},
		["name", "property"], as_dict=True)
	if not res:
		frappe.throw("No checked-in guest in that room to bill.")
	from kamra.pos import assert_room_charges_allowed
	assert_room_charges_allowed(res.name)
	# post through the governed agent user (same pattern as public bookings):
	# the housekeeper is authorized above and scoped to two charge types, and
	# GST is still resolved server-side. Attribution is stamped below.
	# laundry is a taxable service at the country pack's services rate (the
	# same rate a Laundry Order bills at); minibar resolves to the F&B rate
	# inside post_stay_charge
	gst_rate = 0
	if charge_type == "Laundry":
		from kamra.localization import pack_for, services_tax_rate
		gst_rate = services_tax_rate(pack_for(res.property), res.property)
	with act_as(AGENT_EMAIL):
		out = post_stay_charge(res.name, charge_type, description, float(amount),
		                       gst_rate=gst_rate)
	from kamra.savings import log_action
	from kamra.localization import money_text
	log_action("hk_charge", "Folio", out.get("folio"), res.property,
	           rationale=f"{charge_type} {money_text(res.property, amount)} "
	                     f"to {room} ({description})")
	return {"ok": True, "folio": out.get("folio"), "balance": out.get("settlement_balance", out.get("balance"))}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def create_ticket(property: str, subject: str, category: str,
                  priority: str = "Medium", room: str | None = None,
                  reservation: str | None = None, guest: str | None = None,
                  description: str | None = None, source: str = "Manual"):
	"""Create a guest-request ticket. This is also the agent tool for
	'guest wants towels / AC is broken' - PRD FR-42."""
	doc = frappe.get_doc({
		"doctype": "Service Ticket",
		"property": property,
		"subject": subject,
		"category": category,
		"priority": priority,
		"room": room or None,
		"reservation": reservation or None,
		"guest": guest or None,
		"description": description,
		"source": source,
	})
	doc.insert()
	if source in ("AI Agent", "WhatsApp", "Voice", "QR"):
		from kamra.savings import log_action
		log_action("create_ticket", "Service Ticket", doc.name, property,
		           minutes_saved=4,
		           rationale=f"Captured request without staff: {subject}",
		           agent_name="Concierge",
		           # the ticket source names who raised it; the log channel
		           # names how it reached Kamra (an AI agent is API)
		           channel=({"AI Agent": agent_channel() or "API", "QR": "API"}
		                    .get(source, source)))
	return {"ticket": doc.name, "due_by": str(doc.due_by)}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def tickets_list(property: str, show_closed: int = 0):
	filters = {"property": property}
	if not int(show_closed):
		filters["status"] = ("in", ["Open", "In Progress"])
	rows = frappe.get_all(
		"Service Ticket",
		filters=filters,
		fields=["name", "subject", "category", "priority", "status", "source",
		        "room", "guest_name", "due_by", "resolved_on", "breached",
		        "assigned_to_user", "creation"],
		order_by="creation desc",
		limit=200,
	)
	now = str(frappe.utils.now_datetime())
	for r in rows:
		r["overdue"] = bool(
			r.status in ("Open", "In Progress")
			and r.due_by and str(r.due_by) < now
		)
	return rows


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def advance_ticket(ticket: str, status: str, resolution_note: str | None = None):
	allowed = {"In Progress", "Resolved", "Closed", "Cancelled"}
	if status not in allowed:
		frappe.throw(f"Status must be one of {sorted(allowed)}")
	doc = frappe.get_doc("Service Ticket", ticket)
	doc.status = status
	if resolution_note:
		doc.resolution_note = resolution_note
	doc.save()
	return {"ticket": doc.name, "status": doc.status,
	        "breached": bool(doc.breached)}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Night Auditor", "Kamra Agent")
def get_folio(reservation: str):
	"""Folio for a reservation - opens one if the guest is checked in."""
	name = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest"}
	)
	if not name:
		res = frappe.get_doc("Reservation", reservation)
		if res.status not in ("Checked In", "Checked Out"):
			return None
		from kamra.folio import open_folio
		name = open_folio(res)
	folio = frappe.get_doc("Folio", name)
	return _desk_folio_dict(folio)


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def add_folio_charge(folio: str, charge_type: str, description: str,
                     amount: float, gst_rate: float = 0,
                     posting_date: str | None = None, is_alcohol: int = 0,
                     reservation: str | None = None,
                     transaction_code: str | None = None):
	_refuse_opening_balance(charge_type)
	# check what the caller sent, before the hotel's own rules pick a rate
	finfo = frappe.db.get_value("Folio", folio, ["property", "reservation", "guest"], as_dict=True)
	if finfo:
		from kamra.traces import assert_no_blocking_alerts
		assert_no_blocking_alerts(
			"Cashier", finfo.property,
			reservation=reservation or finfo.reservation,
			guest=finfo.guest,
		)
	_check_charge_amount_and_tax(
		finfo.property if finfo else None, amount, gst_rate)
	return _with_snapshot_retry(
		lambda: _post_folio_charge(folio, charge_type, description, amount,
		                           gst_rate, posting_date, is_alcohol, reservation,
		                           transaction_code=transaction_code)
	)


_ROOM_RATE_GUIDANCE = "Room charges change through the stay's rate. Use Change rate (posts the difference today) or, at check-out, Clear difference."


def _refuse_opening_balance(charge_type: str):
	"""An opening balance is carried over by the go-live import only - a
	hand-posted one would look like an old-system balance to the audit."""
	if charge_type in ("Exchange Difference", "Payment Difference"):
		frappe.throw(_("These charges can only be posted by settlement difference clearing."))
	if charge_type == "Opening Balance":
		frappe.throw("Opening balances are posted by the go-live import "
		             "only (Go-live import screen).")
	if charge_type == "Rate Adjustment":
		frappe.throw(f"Rate adjustments are posted by {product_name()} when a stay's rate "
		             "changes. " + _(_ROOM_RATE_GUIDANCE))


def _post_folio_charge(folio: str, charge_type: str, description: str,
                       amount: float, gst_rate: float = 0,
                       posting_date: str | None = None, is_alcohol: int = 0,
                       reservation: str | None = None,
                       routing_instruction: str | None = None, tax: float | None = None,
                       transaction_code: str | None = None, venue_booking: str | None = None):
	"""Put one charge on a bill. Not whitelisted and does no amount or rate
	check: a caller that takes an amount or rate from outside calls
	_check_charge_amount_and_tax on it first. Code that posts rates the
	hotel itself decided (the agent's post_stay_charge, banquet billing)
	calls this directly. `tax` is a routed part's own tax, worked out to the
	currency's minor unit when routing split the charge: kept as posted."""
	_refuse_opening_balance(charge_type)
	_lock_folio_scope(reservations=[reservation] if reservation else (), folios=[folio])
	doc = frappe.get_doc("Folio", folio)
	if doc.status == "Closed":
		frappe.throw("Folio is closed.")
	from kamra.business_date import assert_transaction_date
	from kamra.ledger import code_is_alcohol, record_charge_ledger, resolve_transaction_code
	bd = assert_transaction_date(doc.property, posting_date, label="Posting date")
	code = resolve_transaction_code(
		charge_type, transaction_code=transaction_code,
		is_alcohol=int(is_alcohol or 0), property=doc.property)
	effective_alcohol = 1 if (int(is_alcohol or 0) or code_is_alcohol(code)) else 0
	# tax is the hotel's rule, not the caller's guess - without this an
	# F&B/minibar charge posted without a rate lands on the bill untaxed
	gst_rate = _resolve_charge_gst(doc.property, charge_type, description,
	                               effective_alcohol, float(gst_rate or 0),
	                               transaction_code=code)
	if not float(gst_rate or 0):
		from kamra.pricing import property_currency, round_rate_amount
		amount = float(round_rate_amount(amount, 0, "Nearest", property_currency(doc.property)))
		if amount <= 0:
			frappe.throw("Charge amount must be more than zero. To reduce a "
			             "bill, post an allowance or void the charge.")
	doc.append("charges", {
		"posting_date": bd,
		"charge_type": charge_type,
		"transaction_code": code,
		"venue_booking": venue_booking,
		"reservation": reservation or doc.reservation,
		"description": description,
		"qty": 1,
		"rate": float(amount),
		"amount": float(amount),
		"gst_rate": float(gst_rate),
		"is_alcohol": effective_alcohol,
		"routing_instruction": routing_instruction,
		**({"gst_amount": float(tax), "tax_as_posted": 1} if tax is not None else {}),
	})
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save()
	charge = doc.charges[-1]
	try:
		record_charge_ledger(doc, charge.as_dict())
		import kamra.ledger as _ledger_mod
		if hasattr(_ledger_mod, "sync_folio_rounding_ledger"):
			_ledger_mod.sync_folio_rounding_ledger(doc)
	except Exception:
		frappe.log_error(title="ledger charge write failed")
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("post_charge", "Folio", doc.name, doc.property,
	           rationale=f"{charge_type}: {description} "
	                     f"{money_text(doc.property, amount)}")
	from kamra.webhooks import emit_folio_posted
	emit_folio_posted(doc, charge)
	from kamra.whatsapp import queue_room_charge_alert
	queue_room_charge_alert(doc, charge)
	return _desk_folio_dict(doc)




def _pin_guard(folio: str, pin=None, *, property=None):
	from kamra.authz import require_cashier_pin
	if property is None:
		property = frappe.db.get_value("Folio", folio, "property")
	require_cashier_pin(property, pin)


_fresh_receipt = ContextVar("kamra_fresh_receipt", default=False)


def _has_transaction_effects(db):
	return db.transaction_writes or any(q._functions for q in (
		db.after_commit, db.before_commit, db.before_rollback, db.after_rollback,
	))


def _at_transaction_start(db):
	"""Only an unused connection or Frappe's just-opened transaction is ours.

	A successful START TRANSACTION ends all previous locks, writes and
	savepoints. Any intervening caller statement makes this proof unavailable.
	"""
	if _has_transaction_effects(db):
		return False
	last = str(getattr(db, "last_query", "") or "").strip().upper()
	return last in ("START TRANSACTION", "COMMIT AND CHAIN", "ROLLBACK AND CHAIN") or (
		not last and not db.sql("SELECT @@in_transaction")[0][0]
	)


def _receipt_transaction(fn):
	@wraps(fn)
	def guarded(*args, **kwargs):
		# Establish ownership before role, property and PIN checks open a read view.
		fresh = getattr(frappe.db, "db_type", None) == "mariadb" and _at_transaction_start(frappe.db)
		token = _fresh_receipt.set(fresh)
		try:
			return fn(*args, **kwargs)
		finally:
			_fresh_receipt.reset(token)
	return guarded


@frappe.whitelist()
@_receipt_transaction
@require_roles("Finance", "Front Desk", "Kamra Agent")
def add_folio_payment(folio: str, mode: str, amount: float,
                      reference: str | None = None, pin: str | None = None,
                      kind: str = "Payment", currency: str | None = None,
                      idempotency_key: str | None = None, quote_id: str | None = None,
                      shared_reference_reason: str | None = None):
	"""Record money received on the stay ledger. kind labels WHY it came
	in - Payment (against the bill), Advance (collected before/at
	check-in) or Security Deposit (held, refundable). Refunds go through
	refund_folio_payment so they can never be entered by accident.

	currency: leave out (or pass the home currency) for a normal payment.
	A foreign code means `amount` is the foreign money received (cash, a bank
	transfer, or a card with a settlement account in that currency); the server
	converts it at the published settlement rate, posts the
	home amount and keeps the foreign amount and rate on the row.
	A reference that is already used is refused: the same money on the same
	folio always (KMR-PAY-003), another folio or amount (KMR-PAY-004) until
	shared_reference_reason says why one charge pays several bills.
	A retry with the same idempotency_key returns the folio without
	posting again."""
	if kind not in ("Payment", "Advance", "Security Deposit"):
		frappe.throw("kind must be Payment, Advance or Security Deposit.")
	if float(amount) <= 0:
		frappe.throw("Amount must be positive.")
	_pin_guard(folio, pin)
	from kamra.folio import payment_savepoint
	key = (idempotency_key or "").strip() or None
	doc, sess, replay = _with_snapshot_retry(
		lambda: _prepare_direct_receipt(folio, key), receipt_lock=True,
	)
	if replay:
		out = _desk_folio_dict(doc)
		out["idempotent_replay"] = 1
		return out
	with payment_savepoint():
		return _post_folio_payment(doc, mode, amount, reference, kind, currency, key, quote_id, sess,
		                           shared_reference_reason)


def _prepare_direct_receipt(name, key):
	from kamra.cashier import require_open_session
	from kamra.folio import lock_receipt_till, payment_folio_for_update

	doc = payment_folio_for_update(name, lock_standalone=True)
	if key and any(p.get("idempotency_key") == key for p in doc.payments):
		return doc, None, True
	session = None
	try:
		session = require_open_session(doc.property)
	except Exception:
		if "Kamra Agent" not in frappe.get_roles() and frappe.session.user != "Administrator":
			raise
	if session:
		lock_receipt_till(session)
	return doc, session, False


def _post_folio_payment(doc, mode, amount, reference, kind, currency, key, quote_id, sess, shared_reference_reason=None):
	if doc.status == "Closed":
		frappe.throw(_("This folio is closed. Record corrections through a credit note or reopen per policy."))
	from kamra.traces import assert_no_blocking_alerts
	assert_no_blocking_alerts(
		"Cashier", doc.property, reservation=doc.reservation, guest=doc.guest
	)
	from kamra.localization import assert_payment_mode
	from kamra.masters import payment_tender_type
	assert_payment_mode(doc.property, mode, currency)
	from kamra.business_date import get_business_date
	from kamra.cashier import authorized_posting_mode, record_cashier_txn
	from kamra.ledger import home_currency, payment_rate
	from kamra.pricing import _minor_unit
	bd = get_business_date(doc.property)
	# Property currency — never leave Folio Payment on the INR schema default (#341)
	currency_home = home_currency(doc.property)
	fx = None
	currency = (currency or "").strip().upper()
	foreign = bool(currency and currency != currency_home)
	mode = authorized_posting_mode(doc.property, mode, foreign=foreign)
	tender = payment_tender_type(mode, doc.property)
	if tender == "Foreign Cash":
		if not foreign:
			frappe.throw(_("Foreign Cash needs the currency of the notes received."))
	if foreign:
		if kind == "Security Deposit":
			from kamra.refunds import foreign_deposit_ready
			if not foreign_deposit_ready():
				frappe.throw("Take a security deposit in the hotel's currency: "
				             "it is refunded in that currency.")
		r = payment_rate(doc.property, currency, amount, folio=doc.name, mode=mode)
		if quote_id and quote_id != r["quote_id"]:
			frappe.throw("HSP-CASHIER-FX-RATE: The published rate changed. Refresh the preview and confirm again.")
		fx = {"currency": r["currency"], "fx_amount": r["fx_amount"],
		      "exchange_rate": r["rate"], "exchange_rate_date": r["rate_date"]}
		amount = r["home_amount"]
		if amount <= 0:
			frappe.throw("Amount must be positive.")
	currency = currency_home
	doc.append("payments", {
		"posting_date": bd,
		"payment_kind": kind,
		"mode": mode,
		"amount": float(amount),
		"reference": reference,
		"shared_reference_reason": shared_reference_reason,
		"currency": currency,
		**(fx or {}),  # an FX row keeps the foreign currency, amount and rate
		"idempotency_key": key,
	})
	prev_grand = doc.get("grand_total")
	from kamra.folio import _recalculate
	_recalculate(doc, payments_only=True)
	doc.save()
	pay = doc.payments[-1]
	fx_note = (f"{fx['currency']} {fx['fx_amount']:,.{_minor_unit(fx['currency'])}f} @ {fx['exchange_rate']}"
	           if fx else None)
	record_cashier_txn(
		doc.property, "Payment", mode, float(amount),
		folio=doc.name, reference=reference, notes=fx_note, session=sess,
		tender_validated=True, currency=pay.currency, fx_amount=float(pay.fx_amount or 0))
	from kamra import ledger as _ledger_mod
	_ledger_mod.record_payment_ledger(doc, pay.as_dict(), session=sess, ordinary_receipt=True)
	if (
		prev_grand is not None
		and abs(float(doc.grand_total or 0) - float(prev_grand)) > 1e-9
		and hasattr(_ledger_mod, "sync_folio_rounding_ledger")
	):
		_ledger_mod.sync_folio_rounding_ledger(doc, session=sess)
	if kind in ("Advance", "Security Deposit"):
		from kamra.webhooks import emit_payment
		emit_payment("deposit.received", doc, pay)
	if kind == "Advance" and doc.reservation and frappe.db.get_value(
			"Reservation", doc.reservation, "status") == "Checked In":
		# an advance taken from a guest already in house pays the stay
		from kamra.ledger import transfer_advances_to_guest
		transfer_advances_to_guest(doc.reservation)
	elif kind == "Advance" and doc.folio_type == "Group" and doc.get("group_booking"):
		# the group's bill: paid in advance while any room of the group is in
		# house, it pays the group at once, whichever room it is anchored to
		from kamra.ledger import transfer_group_advances
		transfer_group_advances(doc.group_booking)
	# Both append paths use a shared Frappe naming series. Allocate the next
	# number from its current row while retaining the caller's read view.
	from kamra.folio import current_locking_read
	if kind == "Security Deposit" and doc.reservation and \
	   (doc.folio_type or "Guest") == "Guest":
		# keep the stay's Security Deposit record in step, whichever screen
		# took the money (the deposit panel or the folio's own payment form)
		from kamra.deposit import record_collected
		with current_locking_read():
			record_collected(doc.reservation, float(amount), mode)
	elif kind != "Security Deposit":
		# who took which money, for the activity log (a deposit logs its own)
		from kamra.localization import money_text
		from kamra.savings import log_action
		with current_locking_read():
			log_action("folio_payment", "Folio", doc.name, doc.property,
			           rationale=f"{kind} {money_text(doc.property, amount)} by {mode}"
			                     + (f" ({fx_note})" if fx_note else "")
			                     + (f" ({reference})" if reference else ""))
	return _desk_folio_dict(doc)


MAX_SPLIT_LINES = 20


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def add_folio_payments(payments, pin: str | None = None):
	"""Record several payments in one request: one guest settling a bill
	part by cash, part by card, part by UPI.

	`payments` is a list of {folio, mode, amount, currency?, quote_id?,
	reference?, shared_reference_reason?, kind?, idempotency_key?}. Each row is posted exactly as add_folio_payment
	posts it (till, ledger, activity log), and all rows share one
	transaction, so if any row is refused none is kept and the folio is
	never left half-paid. Rows with one reference on several folios are one
	charge split between them. Returns the folios touched and how many rows
	were posted."""
	if isinstance(payments, str):
		payments = json.loads(payments)
	if not isinstance(payments, list) or not payments:
		frappe.throw("Give at least one payment.")
	if len(payments) > MAX_SPLIT_LINES:
		frappe.throw(f"At most {MAX_SPLIT_LINES} payments at a time.")
	for i, row in enumerate(payments, 1):
		if not isinstance(row, dict) or not row.get("folio") or not row.get("mode"):
			frappe.throw(f"Payment {i}: a folio and a mode are needed.")
		if float(row.get("amount") or 0) <= 0:
			frappe.throw(f"Payment {i}: the amount must be positive.")
	folios: list[str] = []
	rows = []
	receipt_details: dict[str, dict] = {}
	# a savepoint, so a refused row undoes the rows before it even when the
	# caller keeps the transaction open (a request would roll back anyway)
	_with_snapshot_retry(lambda: _lock_folio_scope(
		folios=[row["folio"] for row in payments], include_guest_windows=True,
	))
	from kamra.credit import _is_agent
	from kamra.payment_reference import one_charge
	# an assistant cannot decide that one charge pays several bills
	pieces = [] if _is_agent() else [(row["folio"], row.get("reference")) for row in payments]
	frappe.db.savepoint("split_payment")
	try:
		with one_charge(pieces):
			for row in payments:
				posted = add_folio_payment(
					row["folio"], row["mode"], float(row["amount"]),
					reference=(row.get("reference") or "").strip() or None,
					pin=pin, kind=row.get("kind") or "Payment",
					currency=row.get("currency"), quote_id=row.get("quote_id"),
					idempotency_key=row.get("idempotency_key"), shared_reference_reason=row.get("shared_reference_reason"),
				)
				if posted.get("idempotent_replay"):
					key = row["idempotency_key"].strip()
					payment = next(p for p in posted["payments"] if p.get("idempotency_key") == key)
				else:
					payment = posted["payments"][-1]
				rows.append(dict(folio=row["folio"], payment=payment["name"], kind=payment["payment_kind"]))
				receipt_details[payment["name"]] = {
					"mode": payment.get("mode") or row.get("mode"),
					"amount": abs(flt(payment.get("amount") or row.get("amount"))),
				}
				if row["folio"] not in folios:
					folios.append(row["folio"])
	except Exception:
		frappe.db.rollback(save_point="split_payment")
		raise
	return {"posted": len(payments), "folios": folios, "rows": rows, "receipt_details": receipt_details}


def _booked_correction_script(doc, row_name, method):
	from kamra.corrections import _row
	from kamra.erp_bridge import get_bridge_script

	row, charge = _row(doc, row_name)
	if not charge and row.get("payment_entry"):
		return get_bridge_script("hospitality_kamra." + method)


@frappe.whitelist()
def erp_correction_context(api_method: str) -> dict:
	"""safe_exec creates separate flags. Expose only the active method's verified actors."""
	flags = frappe.flags
	if flags.kamra_erp_correction_authorized is not True or flags.kamra_erp_correction_method != api_method:
		frappe.throw("A governed folio correction is required.", frappe.PermissionError)
	return {"requester": flags.kamra_erp_correction_requester, "approver": flags.kamra_erp_correction_approver}


def _execute_correction_script(script, args, approver=None):
	from kamra.erp_bridge import run_bridge_script

	flags = dict(kamra_erp_correction_authorized=True, kamra_erp_correction_method=script.api_method,
	             kamra_erp_correction_requester=frappe.session.user, kamra_erp_correction_approver=approver)
	previous = {k: frappe.flags[k] for k in flags if k in frappe.flags}
	try:
		with act_as(approver) if approver else nullcontext():
			frappe.flags.update(flags)
			return run_bridge_script(script, args)
	finally:
		for k in flags:
			frappe.flags.pop(k, None)
		frappe.flags.update(previous)


@frappe.whitelist()
@require_roles("Front Desk", "Finance")
def payment_correction_options(folio: str, payment_row: str):
	from kamra.corrections import options
	doc = frappe.get_doc("Folio", folio)
	script = _booked_correction_script(doc, payment_row, "payment_correction_options")
	if script:
		result = _execute_correction_script(script, dict(folio=folio, row_name=payment_row))
		if result and "actions" in result:
			# Booked guest refunds are requested and paid through checkout.
			result["actions"] = [a for a in result["actions"] if a["id"] not in ("guest_refund", "partial_refund")]
		return result
	return options(doc, payment_row)


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Front Desk", "Finance")
def correct_folio_payment(folio: str, payment_row: str, action: str | None = None,
                          reason_code: str | None = None, reason: str | None = None,
                          idempotency_key: str | None = None, pin=None,
                          supervisor_pin=None, supervisor_user: str | None = None,
                          refund_amount: float | None = None, destination_mode: str | None = None,
                          action_type: str | None = None, reason_note: str | None = None):
	from kamra.authz import SUPERVISOR_ROLES, verify_supervisor
	from kamra.corrections import correct
	from kamra.folio import payment_folio_for_update, payment_savepoint
	doc = payment_folio_for_update(folio, lock_standalone=True)
	script = _booked_correction_script(doc, payment_row, "correct_folio_payment")
	if script:
		if (action_type or action) in ("guest_refund", "partial_refund"):
			from kamra.refunds import request
			result = request(folio, payment_row, refund_amount, reason_code, reason_note or reason or "",
			                 idempotency_key, destination_mode, pin=pin)
			return {**result, "ok": True, "doctype": "Payment Entry", "name": result["payment_entry"]}
		approver = None
		if supervisor_user is not None or supervisor_pin is not None:
			approver = verify_supervisor(doc.property, supervisor_user, supervisor_pin,
			                             roles=SUPERVISOR_ROLES, requester=frappe.session.user)
		action = action_type or action
		if action == "reclassify_tender" and destination_mode:
			from kamra.cashier import authorized_posting_mode
			from kamra.corrections import _row

			row, _charge = _row(doc, payment_row)
			destination_mode = authorized_posting_mode(doc.property, destination_mode, foreign=bool(row.get("fx_amount")))
		result = _execute_correction_script(script, dict(folio=folio, row_name=payment_row,
			action=action, reason_code=reason_code, reason_text=reason_note or reason,
			new_payment_mode=destination_mode, refund_amount=refund_amount, supervisor=approver,
			idempotency_key=(idempotency_key or "").strip()), approver)
		if (isinstance(result, dict) and not result.get("idempotent_replay")
				and (result.get("reversal") or result.get("refund"))):
			from kamra.settlement_difference import reconcile_linked_difference
			updated = frappe.get_doc("Folio", folio, for_update=True)
			payment = next((p for p in doc.payments if p.name == payment_row), None)
			replacement = None
			if action == "reclassify_tender":
				replacement = next((p for p in updated.payments if p.name == result.get("repost")), None)
			if payment:
				reversed_line = reconcile_linked_difference(updated, payment, replacement)
				if reversed_line:
					result["balance"] = reversed_line["balance"]
		if doc.reservation:
			from kamra.folio import reconcile_reservation_advance

			updated = frappe.get_doc("Folio", folio, for_update=True)
			reconcile_reservation_advance(doc.reservation, doc.property, changed_folio=updated)
		return result
	if (action_type or action) == "partial_refund":
		from kamra.refunds import guard_local
		guard_local(doc)
	with payment_savepoint() if (action_type or action) == "partial_refund" else nullcontext():
		return correct(folio, payment_row, action_type or action, reason_code, reason_note or reason,
		               (idempotency_key or "").strip(), pin, supervisor_user, supervisor_pin, refund_amount, destination_mode)


@frappe.whitelist()
@require_roles("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
def refund_options(folio: str):
	from kamra.refunds import options
	return options(frappe.get_doc("Folio", folio))


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
def request_folio_refund(folio: str, payment_row: str, amount: float, reason_code: str,
                         note="", idempotency_key="", destination_mode=None, lane="desk", pin=None):
	from kamra.refunds import request
	return request(folio, payment_row, amount, reason_code, note, idempotency_key, destination_mode, lane, pin)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Hotel Admin")
def request_security_deposit_refund(
	reservation: str | None = None,
	amount: float | None = None,
	destination_mode: str | None = None,
	reason_code: str | None = None,
	note: str = "",
	pin=None,
	idempotency_key: str = "",
	lane: str = "desk",
	source_row: str | None = None,
	folio: str | None = None,
):
	"""Request a governed native security-deposit refund on the deposit refund lane."""
	from kamra.refunds import request_deposit_refund

	return request_deposit_refund(
		reservation,
		amount,
		destination_mode=destination_mode,
		reason_code=reason_code,
		note=note,
		pin=pin,
		idempotency_key=idempotency_key,
		lane=lane,
		source_row=source_row,
		folio=folio,
	)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Finance", "Accounts Manager", "Accounts User")
def approve_folio_refund(payment_entry: str, supervisor_user: str, supervisor_pin=None):
	from kamra.refunds import approve
	return approve(payment_entry, supervisor_user, supervisor_pin)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin")
def pay_out_folio_refund(payment_entry: str, reference_no: str, pin=None):
	from kamra.refunds import payout
	return payout(payment_entry, reference_no, pin)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Finance", "Accounts Manager", "Accounts User")
def decide_folio_refund(payment_entry: str, action: str):
	from kamra.refunds import decide_refund
	return decide_refund(payment_entry, action)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Finance")
def send_refund_for_release(payment_entry: str):
	from kamra.refunds import release
	return release(payment_entry)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
def withdraw_folio_refund(payment_entry: str, reason: str = ""):
	from kamra.refunds import withdraw
	return withdraw(payment_entry, reason)


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Finance", "Front Desk", "Kamra Agent")
def refund_folio_payment(folio: str, amount: float | None = None,
                         mode: str | None = None, reason: str = "",
                         pin: str | None = None,
                         reason_code: str | None = None,
                         supervisor_pin: str | None = None,
                         payment_row: str | None = None,
                         idempotency_key: str | None = None,
                         currency: str | None = None):
	"""Give money back on an open folio - a held security deposit at
	checkout, or an over-collected advance. Stored as a negative ledger
	row so every balance still sums exactly; a reason is mandatory.

	payment_row refunds against one payment line: mode defaults to that
	payment's mode (or the home Cash tender for home-currency refunds of a
	Foreign Cash tender) and amount to what is left of it. Pass currency for
	a foreign-currency refund so the foreign drawer and tender stay aligned.
	A retry with the same idempotency_key returns the first refund instead of
	paying out twice."""
	from kamra.folio import payment_folio_for_update
	key = (idempotency_key or "").strip() or None
	doc = payment_folio_for_update(folio, lock_standalone=True)
	from kamra.refunds import guard_local, remaining_refundable
	guard_local(doc)
	if key and any(p.get("idempotency_key") == key for p in doc.payments):
		from kamra.folio import settlement_balance
		return {"ok": True, "idempotent_replay": 1, "balance": settlement_balance(doc)}

	from babel.numbers import get_currency_precision

	from kamra.ledger import (
		_currency_places,
		_money,
		_parse_currency_amount,
		_round_currency,
		fx_to_home,
		home_currency,
		payment_rate,
	)
	from kamra.cashier import authorized_posting_mode
	from kamra.localization import FOREIGN_CURRENCY_TENDER_TYPES, assert_payment_mode, money_text
	from kamra.masters import default_mode_for_tender, payment_tender_type
	from kamra.pricing import _minor_unit

	home = home_currency(doc.property)
	raw_places = _currency_places(doc.property)
	req_ccy = (currency or "").strip().upper()
	foreign = bool(req_ccy and req_ccy != home)
	fx_meta: dict | None = None
	left_dec = None

	if payment_row:
		pay = next((p for p in doc.payments if p.name == payment_row), None)
		if not pay or float(pay.amount or 0) <= 0:
			frappe.throw(_("That payment is not on this folio."))
		if pay.payment_kind == "Security Deposit":
			frappe.throw(_("A security deposit is refunded from the stay's "
			               "deposit (refund_deposit), not from the bill."))
		left_dec = remaining_refundable(doc, pay)
		if left_dec <= 0:
			frappe.throw(_("This payment is already refunded in full."))
		pay_tender = payment_tender_type(pay.mode, doc.property)
		if foreign:
			fx_places = _minor_unit(req_ccy)
			mode = mode or (
				pay.mode if pay_tender in FOREIGN_CURRENCY_TENDER_TYPES
				else default_mode_for_tender(doc.property, "Foreign Cash")
			)
			mode = authorized_posting_mode(doc.property, mode, foreign=True)
			if payment_tender_type(mode, doc.property) not in FOREIGN_CURRENCY_TENDER_TYPES:
				frappe.throw(_("{0} cannot refund in foreign currency {1}.").format(mode, req_ccy))
			if amount in (None, ""):
				if pay.get("exchange_rate") and (pay.get("currency") or "").upper() == req_ccy:
					fx_refund = _round_currency(left_dec / _money(pay.exchange_rate), fx_places)
					if fx_refund <= 0:
						frappe.throw(_("Refund amount must be positive."))
				else:
					frappe.throw(_("Give the foreign currency amount to refund."))
			else:
				fx_refund = float(_parse_currency_amount(amount, fx_places))
			if pay.get("exchange_rate") and (pay.get("currency") or "").upper() == req_ccy:
				rate = float(pay.exchange_rate)
				rate_date = pay.get("exchange_rate_date")
				home_amt = fx_to_home(fx_refund, rate, get_currency_precision(home), fx_places=fx_places)
			else:
				r = payment_rate(doc.property, req_ccy, fx_refund, mode=mode, for_refund=True)
				rate = r["rate"]
				rate_date = r["rate_date"]
				home_amt = r["home_amount"]
			if _money(home_amt) > left_dec:
				frappe.throw(_("Only {0} of this payment is left to refund.").format(
					money_text(doc.property, float(left_dec))))
			fx_meta = {
				"currency": req_ccy,
				"fx_amount": -fx_refund,
				"exchange_rate": rate,
				"exchange_rate_date": rate_date,
			}
			amount = home_amt
		else:
			if amount in (None, ""):
				amount_dec = left_dec
			else:
				amount_dec = _home_refund_amount(doc, amount, raw_places, receipt_remaining=left_dec)
			if amount_dec > left_dec:
				frappe.throw(_("Only {0} of this payment is left to refund.").format(
					money_text(doc.property, float(left_dec))))
			amount = float(amount_dec)
			if not mode:
				mode = (
					default_mode_for_tender(doc.property, "Cash")
					if pay_tender == "Foreign Cash"
					else pay.mode
				)
	elif foreign:
		if amount in (None, "") or not mode:
			frappe.throw(_("Give the amount and the mode to refund."))
		assert_payment_mode(doc.property, mode, req_ccy)
		mode = authorized_posting_mode(doc.property, mode, foreign=True)
		if payment_tender_type(mode, doc.property) not in FOREIGN_CURRENCY_TENDER_TYPES:
			frappe.throw(_("{0} cannot refund in foreign currency {1}.").format(mode, req_ccy))
		fx_places = _minor_unit(req_ccy)
		fx_refund = float(_parse_currency_amount(amount, fx_places))
		r = payment_rate(doc.property, req_ccy, fx_refund, mode=mode, for_refund=True)
		fx_meta = {
			"currency": r["currency"],
			"fx_amount": -fx_refund,
			"exchange_rate": r["rate"],
			"exchange_rate_date": r["rate_date"],
		}
		amount = r["home_amount"]

	if amount in (None, "") or not mode:
		frappe.throw(_("Give the amount and the mode to refund."))
	if not foreign and payment_tender_type(mode, doc.property) == "Foreign Cash":
		frappe.throw(_("Foreign Cash refund needs the foreign currency of the notes returned."))
	# A fresh home-currency payout (including checkout) uses today's posting
	# matrix. A return linked to a historical payment retains its own rules.
	validate_home_mode = not payment_row and not foreign
	if validate_home_mode:
		assert_payment_mode(doc.property, mode, home)
	from kamra.folio import _security_deposit_row_ids, payment_savepoint
	# Only security-bearing Guest windows can shift a settled sibling's allocation.
	protect_allocation = doc.get("folio_type") == "Guest" and doc.reservation and _security_deposit_row_ids(doc)
	with payment_savepoint() if protect_allocation or payment_row else nullcontext():
		return _refund_folio_payment(folio, amount, mode, reason, pin=pin,
		                             reason_code=reason_code,
		                             supervisor_pin=supervisor_pin,
		                             refund_of=payment_row, idempotency_key=key,
		                             fx=fx_meta, locked_doc=doc, tender_validated=validate_home_mode, receipt_remaining=left_dec)


def _home_refund_amount(doc, amount, currency_places, *, receipt_remaining=None, legacy_credit=True):
	"""Allow a historical fraction to clear the selected receipt or the unlinked folio."""
	from decimal import InvalidOperation
	from kamra.ledger import _money, _parse_currency_amount

	if legacy_credit and not doc.get("sales_invoice") and not doc.get("invoice_number"):
		credit = -_money(doc.get("balance"))
		try:
			value = _money(amount)
			if value.is_finite() and 0 < value <= credit and value in (credit, receipt_remaining):
				return value
		except InvalidOperation:
			pass  # the normal currency parser reports invalid input
	return _parse_currency_amount(amount, currency_places)


def _refund_folio_payment(folio: str, amount: float, mode: str, reason: str,
                          pin: str | None = None,
                          reason_code: str | None = None,
                          supervisor_pin: str | None = None,
                          ledger: str | None = None,
                          refund_of: str | None = None,
                          idempotency_key: str | None = None, correction: dict | None = None,
                          bookkeeping_action: str | None = None, session: str | None = None,
                          allow_closed: bool = False,
                          fx: dict | None = None, reconcile_advance: bool = True, *,
                          security_deposit_refund: bool = False, locked_doc=None, tender_validated: bool = False,
                          refund_places: int | None = None, receipt_remaining=None):
	"""The one refund writer (folio row, till, ledger). Not whitelisted:
	ledger lets a security-deposit refund release the Deposit ledger -
	callers that pass it have already checked the deposit's balance.

	A pre-arrival Advance still sitting in Deposit is refunded there too
	(#343), not onto Guest, and Reservation.advance_paid is reduced."""
	if float(amount) <= 0:
		frappe.throw("Refund amount must be positive.")
	if not (reason or "").strip() and not reason_code:
		frappe.throw("A refund reason is required.")
	_pin_guard(folio, pin)
	from kamra.folio import payment_folio_for_update
	doc = locked_doc or payment_folio_for_update(folio, lock_standalone=True)
	if doc.status == "Closed" and not (allow_closed and ledger == "Deposit"):
		frappe.throw("This folio is closed - refunds need a credit note "
		             "via allowance on a new folio.")
	from kamra.cashier import assert_cashier_mode_allowed, record_cashier_txn, require_open_session
	if bookkeeping_action is None:
		assert_cashier_mode_allowed(doc.property, mode)
		from kamra.masters import payment_tender_type
		if payment_tender_type(mode, doc.property) == "Foreign Cash" and not fx and not (correction or {}).get("fx_amount"):
			frappe.throw(_("Foreign Cash refund needs the foreign currency of the notes returned."))
	from decimal import ROUND_HALF_UP, Decimal
	from kamra.ledger import (
		_currency_places,
		_money,
		_settlement_places,
		require_reason,
	)
	from kamra.pricing import _minor_unit
	raw_places = max(_currency_places(doc.property), refund_places or 0)
	places = max(raw_places, 2)
	if bookkeeping_action is None:
		amount_dec = _home_refund_amount(doc, amount, raw_places, receipt_remaining=receipt_remaining,
		                                 legacy_credit=not ledger and not fx)
		places = _settlement_places(places, amount_dec)
		amount = float(amount_dec)
	else:
		amount_dec = _money(amount)
	reason_text = require_reason(
		"Refund", reason_code, reason or "",
		supervisor_pin=supervisor_pin, property=doc.property)
	unit_calc = Decimal(1).scaleb(-places)
	if not ledger:
		from kamra.folio import _legacy_security_deposit_refunded, _security_deposit_row_ids, sync_deposit_payment_totals
		sync_deposit_payment_totals(doc)
		sec_idx = _security_deposit_row_ids(doc)
		received = sum(
			(_money(p.amount) for idx, p in enumerate(doc.payments)
			 if idx not in sec_idx and _money(p.amount) > 0),
			Decimal(0),
		)
		refunded = -sum(
			(_money(p.amount) for idx, p in enumerate(doc.payments)
			 if idx not in sec_idx and _money(p.amount) < 0),
			Decimal(0),
		)
		legacy_security_refunded = _legacy_security_deposit_refunded(doc, sec_idx)
		collected_left = (received - refunded + legacy_security_refunded).quantize(
			unit_calc, rounding=ROUND_HALF_UP)
		if amount_dec > collected_left:
			from kamra.localization import money_text
			frappe.throw(f"Only {money_text(doc.property, float(collected_left))} was collected on "
			             "this folio - can't refund more than that.")
	# money goes back only when the guest is in credit; a guest who still
	# owes settles first. A security deposit release (ledger set) has its
	# own balance check in kamra.deposit.
	from kamra.folio import settlement_balance
	balance_dec = _money(settlement_balance(doc) if not ledger else 0)
	if not ledger and (balance_dec >= 0 or amount_dec > -balance_dec):
		from kamra.ledger import _format_currency_amount
		if balance_dec >= 0:
			frappe.throw(_("The guest owes {0} - nothing is due back to refund.").format(
				_format_currency_amount(doc.property, balance_dec)))
		frappe.throw(_("Only {0} is due back to the guest - can't refund more than that.").format(
			_format_currency_amount(doc.property, -balance_dec)))
	# Pre-arrival advance: release Deposit liability, not Guest (#343)
	release_advance = False
	if not ledger:
		ledger = _prearrival_advance_refund_ledger(doc, amount_dec, refund_of)
		release_advance = ledger == "Deposit"
	from kamra.business_date import get_business_date
	bd = get_business_date(doc.property)
	from kamra.localization import default_currency, pack_for
	currency = (frappe.get_cached_value("Property", doc.property, "currency")
	            or default_currency(pack_for(doc.property)))
	sess = session
	if correction is None:
		try:
			sess = require_open_session(doc.property)
		except Exception:
			if "Kamra Agent" not in frappe.get_roles() and \
			   frappe.session.user != "Administrator":
				raise
	if refund_of and bookkeeping_action != "reclassify_tender":
		from kamra.settlement_difference import reconcile_linked_difference
		original = next((p for p in doc.payments if p.name == refund_of), None)
		if original:
			reversed_line = reconcile_linked_difference(doc, original)
			# Corrections supply the ledger explicitly. The reconciled bill still caps a payout.
			if reversed_line and bookkeeping_action is None and amount_dec > -_money(reversed_line["balance"]):
				frappe.throw(_("Amount exceeds the remaining refundable balance."))
	doc.append("payments", {
		"posting_date": bd,
		"payment_kind": "Refund",
		"mode": mode,
		"amount": -float(amount),
		"reference": str(reason_text)[:140],
		"currency": currency,
		"refund_of": refund_of,
		"idempotency_key": idempotency_key,
		**(fx or {}),
		**(correction or {}),
	})
	if security_deposit_refund:
		doc.flags.kamra_pending_security_refund = doc.payments[-1]
	prev_grand = doc.get("grand_total")
	from kamra.folio import _recalculate
	_recalculate(doc, payments_only=True)
	doc.save()
	pay = doc.payments[-1]
	fx_amt_val = float(pay.get("fx_amount") or 0)
	fx_d = _minor_unit(pay.get("currency"))
	fx_note = (
		f"{pay.currency} {abs(fx_amt_val):,.{fx_d}f} @ {pay.exchange_rate}"
		if fx_amt_val and pay.get("exchange_rate") else None
	)
	if sess or correction is None:
		record_cashier_txn(
			doc.property, "Refund", mode, -float(amount),
			folio=doc.name, reference=str(reason_text)[:140], notes=fx_note,
			session=sess, tender_validated=tender_validated or bool(fx or correction),
			currency=pay.get("currency"), fx_amount=fx_amt_val)
	try:
		from kamra import ledger as _ledger_mod
		_ledger_mod.record_payment_ledger(
			doc, pay.as_dict(), session=sess, ledger=ledger, security_deposit_refund=security_deposit_refund,
		)
		if (
			prev_grand is not None
			and abs(float(doc.grand_total or 0) - float(prev_grand)) > 1e-9
			and hasattr(_ledger_mod, "sync_folio_rounding_ledger")
		):
			_ledger_mod.sync_folio_rounding_ledger(doc, session=sess)
	except Exception:
		if correction or ledger == "Deposit":
			raise
		frappe.log_error(title="ledger refund write failed")
	if doc.reservation and reconcile_advance:
		from kamra.folio import reconcile_reservation_advance
		reconcile_reservation_advance(doc.reservation, doc.property, changed_folio=doc)
	if doc.reservation and not bookkeeping_action:
		from kamra.reservation_state import resolve_paid_hold_expiry_alerts_if_unfunded
		resolve_paid_hold_expiry_alerts_if_unfunded(doc.reservation, note="Payment refunded")
	if bookkeeping_action:
		from kamra.savings import log_action
		log_action(bookkeeping_action, "Folio", doc.name, doc.property,
		           rationale=f"{refund_of}: {amount} {mode} ({reason_text})")
		return {"ok": True, "balance": settlement_balance(doc), "reversal": pay.name}
	from kamra.webhooks import emit_payment
	emit_payment("folio.refunded", doc, pay)
	if ledger == "Deposit":  # a security deposit, or an advance still held
		emit_payment("deposit.refunded", doc, pay)
	if ledger != "Deposit":  # a deposit refund logs itself (kamra.deposit)
		from kamra.localization import money_text
		from kamra.savings import log_action
		log_action("folio_refund", "Folio", doc.name, doc.property,
		           rationale=f"Refund {money_text(doc.property, amount)} by {mode}: "
		                     f"{str(reason_text)[:100]}")
	elif release_advance or correction:
		from kamra.localization import money_text
		from kamra.savings import log_action
		log_action("folio_refund", "Folio", doc.name, doc.property,
		           rationale=f"Advance refund {money_text(doc.property, amount)} "
		                     f"by {mode}: {str(reason_text)[:100]}")
	return {"ok": True, "balance": settlement_balance(doc), "refund": pay.name}


def _prearrival_advance_refund_ledger(doc, amount, refund_of=None) -> str | None:
	"""Deposit when a pre-arrival Advance is still held there; else None
	(record_payment_ledger defaults Refund → Guest)."""
	if not doc.reservation:
		return None
	status = frappe.db.get_value("Reservation", doc.reservation, "status", for_update=True)
	if status not in ("Confirmed", "Held", "Pending Payment", "Waitlist"):
		return None
	from kamra.ledger import _advance_refund_ledger
	return _advance_refund_ledger(doc, amount, refund_of)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def set_actual_times(reservation: str, actual_check_in: str | None = None,
                     actual_check_out: str | None = None):
	"""Correct the recorded arrival/departure moments - early check-ins
	and late checkouts should show what actually happened, not just when
	the button was pressed. Early/late charges stay explicit folio lines."""
	from frappe.utils import get_datetime
	updates = {}
	if actual_check_in:
		updates["actual_check_in"] = get_datetime(actual_check_in)
	if actual_check_out:
		updates["actual_check_out"] = get_datetime(actual_check_out)
	if not updates:
		frappe.throw("Nothing to update.")
	frappe.db.set_value("Reservation", reservation, updates)
	from kamra.savings import log_action
	res = frappe.db.get_value("Reservation", reservation,
	                          ["property", "guest_name"], as_dict=True)
	log_action("set_actual_times", "Reservation", reservation, res.property,
	           rationale=f"Actual times corrected for {res.guest_name}: "
	                     + ", ".join(f"{k}={v}" for k, v in updates.items()))
	return {"ok": True, **{k: str(v) for k, v in updates.items()}}


_FNB_WORDS = ("food", "dinner", "lunch", "breakfast", "meal", "restaurant",
              "f&b", "fnb", "beverage", "snack", "room service", "cafe",
              "kitchen", "buffet", "minibar", "mini bar")


def _check_charge_amount_and_tax(property: str, amount, gst_rate):
	"""A posted charge is a positive amount taxed at one of the country
	pack's rates. Reductions go through allowances and voids, not through a
	minus charge, and an unknown rate would put made-up tax on the bill."""
	try:
		amount = float(amount)
	except (TypeError, ValueError):
		frappe.throw("Charge amount must be a number.")
	if not math.isfinite(amount):
		frappe.throw("Charge amount must be a number.")
	if not amount > 0:
		frappe.throw("Charge amount must be more than zero. To reduce a "
		             "bill, post an allowance or void the charge.")
	from kamra.localization import pack_for
	allowed = [float(r) for r in pack_for(property).tax_rate_options(property)]
	if float(gst_rate or 0) not in allowed:
		frappe.throw("Tax rate {0}% is not allowed. Use one of: {1}.".format(
			f"{float(gst_rate or 0):g}",
			", ".join(f"{r:g}" for r in allowed)))


def _resolve_charge_gst(property: str, charge_type: str, description: str,
                        is_alcohol: int, provided: float,
                        transaction_code: str | None = None) -> float:
	"""The tax rate a charge actually carries, decided server-side so a caller
	(human or agent) cannot mis-tax it. On ERP bridge sites (KMR-TAX-001),
	folio lines carry 0% tax because ERPNext Tax Rule decides tax on the
	invoice. On standalone sites, a Transaction Code's own default tax %
	(OPERA Generates, including an explicit 0%) applies first; alcohol carries
	its own rate (explicit provided rate or the pack's alcohol/services rate);
	food & beverage uses the F&B rate from the localization pack; a taxi with
	no rate the services rate; otherwise the given rate."""
	from kamra.erp_bridge import is_bridge_active
	from kamra.fiscal import fiscal_bridge
	if charge_type == "Outlet Tip" or is_bridge_active() or fiscal_bridge():
		return 0.0
	from kamra.ledger import code_default_tax_rate, code_is_alcohol
	alc = bool(int(is_alcohol or 0)) or (bool(transaction_code) and code_is_alcohol(transaction_code))
	tc_rate = code_default_tax_rate(transaction_code)
	if tc_rate is not None:
		return tc_rate
	if alc:
		if provided:
			return float(provided)
		from kamra.localization import pack_for, services_tax_rate
		pack = pack_for(property)
		alc_fn = getattr(pack, "alcohol_tax_rate", None)
		if alc_fn is not None:
			return float(alc_fn(property))
		return float(services_tax_rate(pack, property))
	text = f"{charge_type} {description}".lower()
	if any(w in text for w in _FNB_WORDS):
		from kamra.folio import _fnb_gst
		return float(_fnb_gst(property))
	# a taxi is a taxable guest service: the desk form sends no rate
	if charge_type == "Taxi" and not provided:
		from kamra.localization import pack_for, services_tax_rate
		return services_tax_rate(pack_for(property), property)
	return float(provided or 0)


@frappe.whitelist()
@scrub_pin_arguments
@require_roles("Finance", "Front Desk", "Kamra Agent")
def void_folio_charge(folio: str, charge_row: str, reason: str = "",
                      pin: str | None = None,
                      reason_code: str | None = None,
                      supervisor_pin: str | None = None,
                      supervisor_user: str | None = None):
	"""Remove a wrong charge line from an open folio (the bill-correction
	path): the line stays and a signed reversal line with the reason and
	user follows it (folio.void_charge). PIN-guarded like other money
	actions for humans; agents are accountable through the action log.

	Voiding an audited night charge (both stay_date and posting_date before
	the open business date) follows §6 / §9.2: Front Desk and agents are
	refused (KMR-STAY-002); Finance or Hotel Admin sign-off with a reason
	and manager_resign approval gate is required."""
	_pin_guard(folio, pin)
	prop = frappe.db.get_value("Folio", folio, "property")

	from decimal import Decimal

	from kamra import stay_window
	from kamra.business_date import get_business_date
	from kamra.folio import _line_tax, payment_savepoint, void_charge
	from kamra.ledger import require_reason
	from kamra.package_folio import inclusive_bundle_sibling_rows, parse_package_charge_key

	charge_fields = [
		"name", "charge_type", "stay_date", "posting_date", "amount",
		"gst_rate", "gst_amount", "tax_as_posted", "auto_posted",
		"idempotency_key", "fixed_charge_key", "native_pos_order",
	]
	get_meta = getattr(frappe, "get_meta", None)
	if get_meta and get_meta("Folio Charge").has_field("source_ref"):
		charge_fields.append("source_ref")

	def _load_charge(*, for_update: bool = False):
		return frappe.db.get_value(
			"Folio Charge",
			{"name": charge_row, "parent": folio},
			charge_fields,
			as_dict=True,
			for_update=for_update,
		)

	def _resolve_pkg_bundle(row, *, for_update: bool = False):
		parsed = parse_package_charge_key((row or {}).get("idempotency_key") or "")
		if not parsed:
			return None, [row] if row else []
		from kamra.packages import folio_package_inclusion_maps

		fdoc = frappe.get_doc("Folio", folio, for_update=for_update)
		_mode, allow_inc, el_inc, _pkg_names = folio_package_inclusion_maps(fdoc)
		_, touched = inclusive_bundle_sibling_rows(
			fdoc.charges, [row["name"]], allowance_included=allow_inc, element_included=el_inc,
		)
		bnames = touched.get(row["name"]) or [row["name"]]
		if len(bnames) > 1 and parsed[1] != "room":
			frappe.throw(_(
				"Included package elements can't be voided on their own. Void the parent room night instead so the bundle stays intact."
			))
		by_name = {c.name: c for c in fdoc.charges}
		rows = [by_name[n] for n in bnames if n in by_name]
		return fdoc, (rows or [row])

	def _bundle_audited_and_gross(prop_name: str, rows):
		if not prop_name or not rows:
			return None, None
		bdate = get_business_date(prop_name)
		audited = next(
			(d for d in (stay_window.is_audited_night_charge(r, bdate) for r in rows) if d is not None),
			None,
		)
		gross = float(
			sum(abs(Decimal(str(r.get("amount") or 0)) + _line_tax(r, Decimal(str(r.get("amount") or 0)))) for r in rows)
		)
		return audited, gross

	# Pre-check audited-night sign-off BEFORE snapshot retry / savepoint so wrong
	# supervisor PIN attempts persist and are never retried.
	approver = None
	waiver = None
	pre_row = _load_charge(for_update=False) if prop else None
	if pre_row and pre_row.get("source_ref"):
		frappe.throw(_(
			"Outlet POS charges can't be voided on the hotel folio. Return the check at the outlet point of sale, or post a folio allowance."
		))
	_pre_doc, pre_bundle = _resolve_pkg_bundle(pre_row, for_update=False) if (prop and pre_row) else (None, [])
	pre_audited, bundle_amount_home = _bundle_audited_and_gross(prop, pre_bundle) if (prop and pre_row) else (None, None)
	if pre_audited is not None:
		effective_reason = (reason or "").strip() or (reason_code or "").strip()
		approver, waiver = stay_window.verify_audited_void_signoff(
			prop,
			folio,
			pre_row,
			pre_audited,
			reason=effective_reason,
			supervisor_user=supervisor_user,
			supervisor_pin=supervisor_pin,
			amount_home=bundle_amount_home,
		)

	reason_text = require_reason(
		"Void", reason_code, reason or "",
		supervisor_pin=supervisor_pin, property=prop)

	def _run():
		nonlocal approver, waiver
		with payment_savepoint():
			_lock_folio_scope(folios=[folio])
			locked_prop = frappe.db.get_value("Folio", folio, "property") or prop
			locked_row = _load_charge(for_update=True) if locked_prop else None
			locked_doc, locked_bundle = (
				_resolve_pkg_bundle(locked_row, for_update=True)
				if (locked_prop and locked_row)
				else (None, [])
			)
			locked_audited, locked_gross = (
				_bundle_audited_and_gross(locked_prop, locked_bundle)
				if (locked_prop and locked_row)
				else (None, None)
			)
			# Re-verify under lock if the business date rolled between pre-check and lock acquisition.
			if locked_audited is not None and approver is None:
				approver, waiver = stay_window.verify_audited_void_signoff(
					locked_prop,
					folio,
					locked_row,
					locked_audited,
					reason=str(reason_text),
					supervisor_user=supervisor_user,
					supervisor_pin=supervisor_pin,
					amount_home=locked_gross,
				)
			if waiver and locked_audited is not None:
				from kamra import approval_policy

				approval_policy.record_waiver(
					waiver["gate"],
					property=locked_prop,
					action=waiver["action"],
					reference_doctype="Folio",
					reference_name=folio,
					reason_code=reason_code,
					reason=str(reason_text),
					amount=waiver["amount"],
					after={"approver": waiver["approver"], "charge_row": charge_row, "stay_date": str(locked_audited)},
				)
			if locked_doc is not None and len(locked_bundle) > 1:
				from kamra.folio import void_charges

				out = void_charges(
					locked_doc,
					[r.name for r in locked_bundle],
					str(reason_text),
					approver=approver,
					strict_log=bool(locked_audited is not None),
				)
				first = out["reversals"][0]
				return {**out, "removed": first["removed"], "reversal": first["reversal"]}
			return void_charge(
				folio,
				charge_row,
				str(reason_text),
				approver=approver,
				strict_log=bool(locked_audited is not None),
			)

	return _with_snapshot_retry(_run)


# lines a correction may not touch: a room night and its levy change through
# the stay's rate (Kamra posts the rate adjustment), the rest are adjustments
_UNCORRECTABLE = ("Room", "Meal Plan", "Room Levy", "Rate Adjustment", "Allowance",
                  "Discount", "Opening Balance", "Exchange Difference", "Payment Difference")


_SNAPSHOT_CONFLICT_CODES = frozenset({1020, 1205, 1213})
_FOLIO_CONFLICT_RETRIES = 5


def _is_snapshot_conflict(exc: Exception) -> bool:
	"""True when MariaDB rejects a locking read or write under snapshot
	isolation (error 1020 "Record has changed since last read") or a transient
	deadlock/lock-wait/timestamp conflict that succeeds after rollback on a
	fresh snapshot (matches kamra.channel_manager._WEBHOOK_CONFLICT_RETRIES)."""
	from kamra.stay_window import _is_db_conflict

	return _is_db_conflict(exc)


def _lock_folio_scope(reservations=(), folios=(), *, include_guest_windows=False, lock_groups=False) -> None:
	"""Lock Reservations and every Folio a posting/correction/split/move may
	touch in one canonical order (Reservation, optional Group Booking, then Folio, each ascending)
	before any write, so concurrent writers serialize cleanly without AB/BA
	deadlocks or mid-transaction MariaDB 11.8 snapshot conflicts (1020)."""
	res_ids = {r for r in (reservations or ()) if r}
	folio_ids = {f for f in (folios or ()) if f}
	group_ids: set[str] = set()
	if folio_ids:
		for row in frappe.get_all(
			"Folio",
			filters={"name": ("in", sorted(folio_ids))},
			fields=["name", "reservation", "group_booking"],
		):
			if row.reservation:
				res_ids.add(row.reservation)
			if row.group_booking:
				group_ids.add(row.group_booking)
	if res_ids:
		for row in frappe.get_all(
			"Reservation",
			filters={"name": ("in", sorted(res_ids))},
			fields=["name", "group_booking"],
		):
			if row.group_booking:
				group_ids.add(row.group_booking)
		for target_res in frappe.get_all(
			"Routing Instruction",
			filters={
				"reservation": ("in", sorted(res_ids)),
				"disabled": 0,
				"target_type": "Room",
				"target_reservation": ("is", "set"),
			},
			pluck="target_reservation",
		):
			if target_res:
				res_ids.add(target_res)
	if res_ids:
		from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
		properties = frappe.get_all("Reservation", filters={"name": ("in", sorted(res_ids))},
		                            pluck="property", distinct=True)
		for property_name in sorted(p for p in properties if p):
			lock_property_for_inventory(property_name)
		locked_reservations = frappe.db.sql(
			"SELECT group_booking FROM `tabReservation` WHERE name IN %s ORDER BY name FOR UPDATE",
			(tuple(sorted(res_ids)),),
		)
		if lock_groups:
			group_ids.update(group for (group,) in locked_reservations if group)
		for fname in frappe.get_all(
			"Folio",
			filters={"reservation": ("in", sorted(res_ids)), "status": "Open"},
			pluck="name",
		):
			folio_ids.add(fname)
	if group_ids:
		if lock_groups:
			# Keyed group settlement also takes the group lock before its folios.
			frappe.db.sql(
				"SELECT name FROM `tabGroup Booking` WHERE name IN %s ORDER BY name FOR UPDATE",
				(tuple(sorted(group_ids)),),
			)
		for fname in frappe.get_all(
			"Folio",
			filters={
				"group_booking": ("in", sorted(group_ids)),
				"folio_type": "Group",
				"status": "Open",
			},
			pluck="name",
		):
			folio_ids.add(fname)
	if include_guest_windows and res_ids and folio_ids:
		frappe.db.sql(
			"""SELECT name FROM `tabFolio` WHERE name IN %s OR (reservation IN %s AND folio_type = 'Guest')
			   ORDER BY name FOR UPDATE""", (tuple(sorted(folio_ids)), tuple(sorted(res_ids))),
		)
	elif folio_ids:
		frappe.db.sql(
			"SELECT name FROM `tabFolio` WHERE name IN %s ORDER BY name FOR UPDATE",
			(tuple(sorted(folio_ids)),),
		)


def _first_read_transaction(db):
	"""Prove there are no caller effects if InnoDB itself aborts a routing operation.

	Only the first transaction qualifies: with no previous transaction end,
	the engine's write and savepoint counts all belong to this transaction.
	This proof never authorizes rollback and is not used for receipt locks.
	"""
	if _has_transaction_effects(db):
		return False
	counts = db.sql("""SHOW SESSION STATUS WHERE Variable_name IN
		('Com_commit', 'Com_rollback', 'Com_savepoint', 'Handler_write', 'Handler_update', 'Handler_delete')""")
	return len(counts) == 6 and not any(int(value) for _, value in counts)


def _with_snapshot_retry(fn, *, receipt_lock=False):
	"""Only restart a transaction we acquired with no caller work or savepoints."""
	from kamra.folio import payment_savepoint

	if getattr(frappe.db, "db_type", None) != "mariadb" or getattr(frappe.local, "_kamra_snapshot_retry_depth", 0):
		return fn()
	db = frappe.db
	owned = _at_transaction_start(db) or (
		receipt_lock and _fresh_receipt.get() and not _has_transaction_effects(db)
	)
	only_reads = not receipt_lock and not owned and _first_read_transaction(db)
	frappe.local._kamra_snapshot_retry_depth = 1
	try:
		for attempt in range(1, _FOLIO_CONFLICT_RETRIES + 1):
			try:
				with nullcontext() if owned else payment_savepoint():
					return fn()
			except Exception as exc:
				if not _is_snapshot_conflict(exc) or attempt == _FOLIO_CONFLICT_RETRIES:
					raise
				if owned:
					frappe.db.rollback()
				elif isinstance(exc, frappe.TimestampMismatchError):
					# A savepoint cannot advance the caller's repeatable read view.
					raise
				elif not frappe.db.sql("SELECT @@in_transaction")[0][0]:
					# InnoDB itself ended the transaction. Never discard an active
					# caller transaction to refresh a read view.
					if not only_reads:
						raise
					frappe.db.value_cache.clear()
				frappe.clear_messages()
	finally:
		frappe.local._kamra_snapshot_retry_depth = 0


def _still_covers(instruction: str, charge_type: str, transaction_code: str | None) -> bool:
	"""Does this routing instruction still route a line of this type and code?"""
	from kamra.routing import covers, line_code
	ri = frappe.get_doc("Routing Instruction", instruction)
	return not ri.disabled and covers(ri, charge_type, line_code(charge_type, transaction_code))


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Finance", "Front Desk", "Kamra Agent")
def correct_folio_charge(folio: str, charge_row: str, reason: str = "",
                         amount: float | None = None,
                         gst_rate: float | None = None,
                         charge_type: str | None = None,
                         description: str | None = None,
                         pin: str | None = None,
                         reason_code: str | None = None,
                         supervisor_pin: str | None = None,
                         idempotency_key: str | None = None):
	"""Correct a posted line on an open folio without editing it: a reversal
	of the original and a repost with the right amount, tax rate or charge
	type, both linked to the original (corrects_row). Same roles, PIN and
	Void reason codes as void_folio_charge. A retry with the same
	idempotency_key returns the first correction."""
	return _with_snapshot_retry(
		lambda: _correct_folio_charge_once(
			folio, charge_row, reason=reason, amount=amount, gst_rate=gst_rate,
			charge_type=charge_type, description=description, pin=pin,
			reason_code=reason_code, supervisor_pin=supervisor_pin,
			idempotency_key=idempotency_key,
		)
	)


def _correct_folio_charge_once(folio: str, charge_row: str, reason: str = "",
                               amount: float | None = None,
                               gst_rate: float | None = None,
                               charge_type: str | None = None,
                               description: str | None = None,
                               pin: str | None = None,
                               reason_code: str | None = None,
                               supervisor_pin: str | None = None,
                               idempotency_key: str | None = None):
	key = (idempotency_key or "").strip() or None
	from kamra.folio import settlement_balance
	# Lock Reservation -> every open/target Folio (incl. Window 1 overflow extra_docs)
	# in canonical order before any read or write.
	lock_res = [
		r for r in (
			frappe.db.get_value("Folio", folio, "reservation"),
			frappe.db.get_value("Folio Charge", charge_row, "reservation"),
		) if r
	]
	_lock_folio_scope(reservations=lock_res, folios=[folio], lock_groups=True)
	doc = frappe.get_doc("Folio", folio)
	if key:
		done = [c for c in doc.charges if c.get("idempotency_key") == key]
		if done:
			if done[0].corrects_row != charge_row:
				frappe.throw(_("This idempotency_key was already used for "
				               "another correction."))
			rev_row = next((c for c in done if float(c.amount or 0) < 0), done[0])
			rep_row = next((c for c in done if float(c.amount or 0) >= 0), None)
			ov = frappe.db.get_value(
				"Folio Charge",
				{"parenttype": "Folio", "parent": ("!=", doc.name),
				 "idempotency_key": key, "corrects_row": charge_row},
				["parent", "name"], as_dict=True)
			primary_repost = rep_row.name if rep_row else (ov.name if ov else done[-1].name)
			out = {"ok": True, "idempotent_replay": 1, "folio": doc.name,
			       "reversal": rev_row.name, "repost": primary_repost,
			       "balance": settlement_balance(doc)}
			if ov:
				out["overflow_folio"] = ov.parent
				out["overflow_row"] = ov.name
			return out
	_pin_guard(folio, pin)
	if doc.status == "Closed":
		frappe.throw(_("This folio is settled - issue a credit note, or "
		               "cancel the invoice first."))
	orig = next((c for c in doc.charges if c.name == charge_row), None)
	if not orig:
		frappe.throw(_("That charge line is not on this folio."))
	from kamra.folio import void_pairs
	if orig.name in void_pairs(doc):
		frappe.throw(_("This line was voided or split. Correct the line that stands "
		               "in its place."))
	if orig.corrects_row:
		frappe.throw(_("This line is itself a correction. Correct the "
		               "reposted line instead."))
	if any(c.corrects_row == orig.name for c in doc.charges):
		frappe.throw(_("This line was already corrected. Correct the "
		               "reposted line instead."))
	if orig.get("source_ref"):
		frappe.throw(_(
			"Outlet POS charges can't be corrected on the hotel folio. Return the check at the outlet point of sale, or post a folio allowance."
		))
	from kamra.package_folio import parse_package_charge_key
	parsed_pkg = parse_package_charge_key(orig.get("idempotency_key") or "")
	if parsed_pkg and parsed_pkg[1] != "room":
		frappe.throw(_(
			"Included package charges can't be corrected on their own. Adjust the stay's rate or void the full room night."
		))
	if orig.charge_type in _UNCORRECTABLE or float(orig.amount or 0) <= 0:
		message = _("A {0} line can't be corrected here. Room nights change through the stay's rate; "
		            "reverse an allowance or discount with a charge.").format(_(orig.charge_type))
		if orig.charge_type in ("Room", "Meal Plan", "Room Levy", "Rate Adjustment"):
			message += " " + _(_ROOM_RATE_GUIDANCE)
		frappe.throw(message)
	from kamra.ledger import (
		_original_charge_entry,
		code_is_alcohol,
		record_charge_ledger,
		require_reason,
		resolve_transaction_code,
	)
	reason_text = str(require_reason(
		"Void", reason_code, reason or "",
		supervisor_pin=supervisor_pin, property=doc.property))
	new_type = charge_type or orig.charge_type
	new_desc = (description or "").strip() or orig.description
	new_amount = float(orig.amount) if amount in (None, "") else float(amount)
	_refuse_opening_balance(new_type)
	if new_type in _UNCORRECTABLE:
		message = _("A correction can't repost as {0}.").format(_(new_type))
		if new_type in ("Room", "Room Levy", "Rate Adjustment"):
			message += " " + _(_ROOM_RATE_GUIDANCE)
		frappe.throw(message)
	orig_alcohol = int(orig.is_alcohol or 0)
	repost_code = (
		orig.transaction_code if new_type == orig.charge_type
		else resolve_transaction_code(new_type, is_alcohol=0, property=doc.property)
	)
	repost_alcohol = (
		orig_alcohol if new_type == orig.charge_type
		else (1 if code_is_alcohol(repost_code) else 0)
	)
	rate_in = float(orig.gst_rate or 0) if gst_rate in (None, "") else float(gst_rate)
	_check_charge_amount_and_tax(doc.property, new_amount, rate_in)
	new_rate = _resolve_charge_gst(doc.property, new_type, new_desc,
	                               repost_alcohol, rate_in,
	                               transaction_code=repost_code)
	if not float(new_rate or 0):
		from kamra.pricing import property_currency, round_rate_amount
		new_amount = float(round_rate_amount(new_amount, 0, "Nearest", property_currency(doc.property)))
		if new_amount <= 0:
			frappe.throw("Charge amount must be more than zero. To reduce a "
			             "bill, post an allowance or void the charge.")
	from kamra.ledger import _currency_places, _round_currency
	places = max(_currency_places(doc.property), 2)
	if (new_type, new_desc, _round_currency(new_amount, places), new_rate) == (
			orig.charge_type, orig.description, _round_currency(orig.amount, places),
			float(orig.gst_rate or 0)):
		frappe.throw(_("Nothing to correct: the line already has these values."))
	from kamra.business_date import get_business_date
	bd = get_business_date(doc.property)
	common = {"posting_date": bd, "stay_date": orig.stay_date or orig.posting_date,
	          "reservation": orig.reservation, "is_alcohol": orig_alcohol,
	          "corrects_row": orig.name, "idempotency_key": key, "qty": 1}
	repost_common = {**common, "is_alcohol": repost_alcohol}
	# a routed line's correction stays routed while the instruction still covers
	# it, re-applying Amount and Percent limits on the original posting date with
	# any overflow sent to Window 1. A reclassification no longer covered by its
	# instruction or company/group billing rules re-routes via line_parts.
	from decimal import ROUND_DOWN, Decimal

	from kamra import folio as fm
	from kamra import routing as routing_mod

	routed = orig.get("routing_instruction")
	repost_routed = routed if routed and _still_covers(routed, new_type, repost_code) else None
	doc_part: tuple[Decimal, Decimal] | None = None
	extra_posts: list[tuple[str, tuple[Decimal, Decimal], str | None]] = []
	if repost_routed and orig.reservation:
		ri = frappe.get_doc("Routing Instruction", repost_routed)
		line = fm.line_figures(doc.property, new_type, new_amount, gst_rate=new_rate)
		if ri.limit_type == "Amount":
			orig_fig = fm.routed_figure(
				doc.property, orig.charge_type, orig.amount, orig.gst_amount)
			used_before = routing_mod.used(
				ri.name, (orig.stay_date or orig.posting_date) if cint(ri.per_day) else None)
			left = Decimal(str(ri.limit_value or 0)) - (used_before - orig_fig)
			if left < line["figure"]:
				if left <= 0:
					doc_part = (Decimal(0), Decimal(0))
					ov_part = fm.cut_figure(line, line["figure"])
				else:
					doc_part, ov_part = fm.split_figure(
						line, left.quantize(line["unit"], ROUND_DOWN))
				if ov_part[0] + ov_part[1] > 0:
					extra_posts.append((
						fm.window_folio(reservation=orig.reservation, window_no=1),
						ov_part, None,
					))
		elif ri.limit_type == "Percent":
			routed_p, ov_part = fm.split_figure(
				line, line["figure"] * Decimal(str(ri.limit_value or 0)) / 100)
			if ov_part[0] + ov_part[1] > 0:
				doc_part = routed_p
				extra_posts.append((
					fm.window_folio(reservation=orig.reservation, window_no=1),
					ov_part, None,
				))
	elif orig.reservation and (
		routed or (new_type != orig.charge_type and doc.folio_type in ("Company", "Group"))
	):
		res_doc = frappe.get_doc("Reservation", orig.reservation)
		parts = fm.line_parts(
			res_doc, new_type, new_amount, orig.stay_date or orig.posting_date,
			transaction_code=repost_code, gst_rate=new_rate,
		)
		if len(parts) == 1 and parts[0]["folio"] == doc.name:
			repost_routed = parts[0]["routing_instruction"]
		else:
			doc_part = (Decimal(0), Decimal(0))
			for p in parts:
				if "gst_amount" in p:
					pt = (Decimal(str(p["amount"])), Decimal(str(p["gst_amount"])))
				else:
					pl = fm.line_figures(doc.property, new_type, p["amount"], gst_rate=new_rate)
					pt = fm.cut_figure(pl, pl["figure"])
				if p["folio"] == doc.name:
					doc_part = pt
					repost_routed = p["routing_instruction"]
				elif pt[0] + pt[1] > 0:
					extra_posts.append((p["folio"], pt, p["routing_instruction"]))

	# the reversal books back at the codes the original was posted with
	doc.append("charges", {
		**common, "charge_type": orig.charge_type, "routing_instruction": routed,
		"transaction_code": orig.transaction_code, "gl_code": orig.gl_code,
		"description": f"Reversal: {orig.description}"[:140],
		"rate": -float(orig.amount), "amount": -float(orig.amount),
		"gst_rate": float(orig.gst_rate or 0),
		# a line split to the minor unit is reversed with the tax it was posted with
		"tax_as_posted": orig.get("tax_as_posted"),
		"gst_amount": -float(orig.gst_amount or 0),
	})
	rev_idx = len(doc.charges) - 1
	rep_idx = None
	extra_docs: dict[str, object] = {}
	extra_indices: list[tuple[str, int]] = []
	if extra_posts:
		if doc_part is not None and (doc_part[0] + doc_part[1] > 0):
			doc.append("charges", {
				**repost_common, "charge_type": new_type, "transaction_code": repost_code,
				"description": new_desc,
				"rate": float(doc_part[0]), "amount": float(doc_part[0]),
				"gst_rate": new_rate, "gst_amount": float(doc_part[1]),
				"tax_as_posted": 1, "routing_instruction": repost_routed,
			})
			rep_idx = len(doc.charges) - 1
		for target_folio, ov_part, ov_ri in extra_posts:
			ov_doc = doc if target_folio == doc.name else extra_docs.setdefault(
				target_folio, frappe.get_doc("Folio", target_folio))
			ov_doc.append("charges", {
				**repost_common, "charge_type": new_type, "transaction_code": repost_code,
				"description": new_desc,
				"rate": float(ov_part[0]), "amount": float(ov_part[0]),
				"gst_rate": new_rate, "gst_amount": float(ov_part[1]),
				"tax_as_posted": 1, "routing_instruction": ov_ri,
			})
			extra_indices.append((target_folio, len(ov_doc.charges) - 1))
	else:
		doc.append("charges", {
			**repost_common, "charge_type": new_type, "transaction_code": repost_code,
			"description": new_desc,
			"rate": new_amount, "amount": new_amount, "gst_rate": new_rate,
			"routing_instruction": repost_routed,
		})
		rep_idx = len(doc.charges) - 1
	from kamra.folio import _recalculate
	_recalculate(doc)
	doc.save(ignore_permissions=True)
	rev = doc.charges[rev_idx]
	rep = doc.charges[rep_idx] if rep_idx is not None else None
	for ov_doc in extra_docs.values():
		_recalculate(ov_doc)
		ov_doc.save(ignore_permissions=True)
	extra_rows = [
		(doc if tf == doc.name else extra_docs[tf],
		 (doc if tf == doc.name else extra_docs[tf]).charges[idx])
		for tf, idx in extra_indices
	]
	overflow_doc = extra_rows[0][0] if extra_rows else None
	overflow_row = extra_rows[0][1] if extra_rows else None
	first = _original_charge_entry(doc.name, orig.name)
	record_charge_ledger(doc, rev.as_dict(), reversal_of=first.name if first else None)
	from kamra.webhooks import emit_folio_posted
	emit_folio_posted(doc, rev)
	if rep is not None:
		record_charge_ledger(doc, rep.as_dict())
		emit_folio_posted(doc, rep)
	for ov_d, ov_r in extra_rows:
		record_charge_ledger(ov_d, ov_r.as_dict())
		emit_folio_posted(ov_d, ov_r)
	import kamra.ledger as _ledger_mod
	if hasattr(_ledger_mod, "sync_folio_rounding_ledger"):
		_ledger_mod.sync_folio_rounding_ledger(doc)
		for ov_doc in extra_docs.values():
			_ledger_mod.sync_folio_rounding_ledger(ov_doc)
	primary_repost = rep or overflow_row
	from kamra.localization import money_text
	from kamra.savings import log_action
	log_action("correct_charge", "Folio", doc.name, doc.property,
	           rationale=f"Corrected {orig.charge_type} {orig.description} "
	                     f"{money_text(doc.property, orig.amount)} to {new_type} "
	                     f"{money_text(doc.property, new_amount)} at {new_rate:g}%: "
	                     f"{reason_text[:100]}",
	           before_snapshot={"row": orig.name, "charge_type": orig.charge_type,
	                            "amount": orig.amount, "gst_rate": orig.gst_rate},
	           after_snapshot={"reversal": rev.name, "repost": primary_repost.name,
	                           **({"overflow_folio": overflow_doc.name,
	                               "overflow_row": overflow_row.name}
	                              if overflow_row is not None else {})})
	out = {"ok": True, "folio": doc.name, "reversal": rev.name,
	       "repost": primary_repost.name, "balance": settlement_balance(doc)}
	if overflow_row is not None:
		out["overflow_folio"] = overflow_doc.name
		out["overflow_row"] = overflow_row.name
	return out


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def post_stay_charge(reservation: str, charge_type: str, description: str,
                     amount: float, gst_rate: float = 0, is_alcohol: int = 0,
                     transaction_code: str | None = None):
	"""Post a charge to a stay letting its routing pick the window - its
	Routing Instructions first, then the billing rules: corporate room and
	meals land on the company's window, anything unrouted on the guest's.
	A routing limit splits the charge (`parts`). Liquor posts under its own
	transaction code (default 2010) and bills where the rules send that code.
	The agent-facing way to post charges."""
	return _with_snapshot_retry(
		lambda: _post_stay_charge_once(
			reservation, charge_type, description, amount,
			gst_rate=gst_rate, is_alcohol=is_alcohol,
			transaction_code=transaction_code,
		)
	)


def _post_stay_charge_once(reservation: str, charge_type: str, description: str,
                           amount: float, gst_rate: float = 0, is_alcohol: int = 0,
                           transaction_code: str | None = None):
	# Lock Reservation -> Group Booking -> every open or routed Folio
	# before any read or write so concurrent posts/corrections serialize cleanly.
	_lock_folio_scope(reservations=[reservation], lock_groups=True)
	res = frappe.get_doc("Reservation", reservation)
	if res.status not in ("Confirmed", "Checked In", "Checked Out"):
		frappe.throw("Reservation is not active.")
	parts, gst_rate, code, raw_alcohol = _prepare_stay_charge(
		res, charge_type, description, amount, gst_rate, is_alcohol, transaction_code)
	return _write_stay_charge(reservation, charge_type, description, parts, gst_rate, code, raw_alcohol)


def _prepare_stay_charge(res, charge_type, description, amount, gst_rate, is_alcohol, transaction_code):
	"""Resolve the posting's tax and exact routed lines under the caller's folio scope lock."""
	from kamra.business_date import get_business_date
	from kamra.folio import line_parts
	from kamra.ledger import resolve_transaction_code

	raw_alcohol = 1 if int(is_alcohol or 0) else 0
	# check what the caller sent, not the rate the hotel picks below
	_check_charge_amount_and_tax(res.property, amount, gst_rate)
	code = resolve_transaction_code(
		charge_type, transaction_code=transaction_code,
		is_alcohol=raw_alcohol, property=res.property)
	# GST is decided by the hotel's tax rules, not by the caller's guess:
	# food & beverage carries the F&B rate (5% in India), not 12/18.
	gst_rate = _resolve_charge_gst(res.property, charge_type, description,
	                               raw_alcohol, gst_rate,
	                               transaction_code=code)
	parts = line_parts(res, charge_type, float(amount), get_business_date(res.property),
	                   transaction_code=code, gst_rate=gst_rate)
	return parts, gst_rate, code, raw_alcohol


def _write_stay_charge(reservation, charge_type, description, parts, gst_rate, code, raw_alcohol):
	outs = [_post_folio_charge(p["folio"], charge_type, description, p["amount"],
	                           gst_rate, is_alcohol=raw_alcohol, reservation=reservation,
	                           routing_instruction=p["routing_instruction"],
	                           tax=p.get("gst_amount"), transaction_code=code)
	        for p in parts]
	return {"folio": parts[0]["folio"], "folio_type": outs[0].get("folio_type"),
	        "balance": outs[0].get("settlement_balance", outs[0].get("balance")),
	        "parts": [{"folio": p["folio"], "amount": p["amount"],
	                   "routing_instruction": p["routing_instruction"]} for p in parts]}


@frappe.whitelist(methods=["POST"])
def open_folio_window(reservation: str | None = None, group_booking: str | None = None,
                      payee_type: str | None = None, payee_company: str | None = None,
                      payee_agent: str | None = None, payment_method: str | None = None,
                      bill_to_name: str | None = None):
	"""Open the next billing window (OPERA windows 1-8, up to the property's
	folio_windows) on a stay or on a group's master bill, with its own payee
	and payment method. Each window closes to its own invoice. Allowed to
	whoever may create a Folio (native permissions)."""
	from kamra.authz import assert_record_access
	assert_record_access("Reservation", reservation)
	assert_record_access("Group Booking", group_booking)
	frappe.has_permission("Folio", "create", throw=True)
	from kamra.folio import open_window
	name = open_window(reservation=reservation or None, group_booking=group_booking or None,
	                   payee_type=payee_type or None, payee_company=payee_company or None,
	                   payee_agent=payee_agent or None, payment_method=payment_method or None,
	                   bill_to_name=bill_to_name or None)
	row = frappe.db.get_value("Folio", name, ["window_no", "property", "payee_type"],
	                          as_dict=True)
	from kamra.savings import log_action
	log_action("open_folio_window", "Folio", name, row.property,
	           rationale=f"Window {row.window_no} opened for "
	                     f"{reservation or group_booking}, payee {row.payee_type}")
	return {"folio": name, "window_no": row.window_no}


@frappe.whitelist(methods=["POST"])
def route_outlet_charge(reservation: str, transaction_code: str, amount: float,
                        dry_run: int = 0, **_unknown):
	"""For the accounting bridge's room charge: the open folio an outlet
	check of this transaction code lands on for this stay, by the stay's
	routing (OPERA routes a Simphony check by its transaction code). An
	outlet check is a fiscal receipt, so it routes whole or not at all.
	Returns `{folio, window_no, routing_instruction}` so the copied line
	carries the instruction and its usage counts. `is_alcohol` was removed
	in K1 (beverage/alcohol items carry their own transaction code, default
	2010), and unknown parameters (including legacy `is_alcohol`) are
	rejected on every request. Available
	to whoever may write a Folio (native permissions); posts nothing. The
	code must be an enabled revenue code with a charge type. `dry_run` (a
	draft check's lookup) opens no bill: `folio` is None when the window
	would open one."""
	extra = sorted(k for k in _unknown if k not in ("cmd", "_"))
	if extra:
		frappe.throw(
			_("Unexpected parameter(s) for route_outlet_charge: {0}. "
			  "Pass a transaction_code instead (is_alcohol was removed).").format(
				", ".join(extra)))
	from kamra.authz import assert_record_access
	assert_record_access("Reservation", reservation)
	frappe.has_permission("Folio", "write", throw=True)
	res = frappe.get_doc("Reservation", reservation)
	code = frappe.db.get_value("Transaction Code", transaction_code,
	                           ["charge_type", "disabled", "txn_type", "property"], as_dict=True)
	if not code or code.disabled or code.txn_type == "Payment":
		frappe.throw(_("Transaction code {0} is not an enabled charge code.").format(
			transaction_code))
	from kamra.ledger import assert_transaction_code_property
	assert_transaction_code_property(transaction_code, code.property, res.property)
	if not code.charge_type:
		frappe.throw(_("Transaction code {0} has no charge type. Set one under Transaction "
		               "codes.").format(transaction_code))
	from kamra.folio import routed_target

	def lookup():
		folio, instruction = routed_target(res, code.charge_type, amount=flt(amount),
		                                   transaction_code=transaction_code)
		return folio, frappe.db.get_value("Folio", folio, "window_no"), instruction

	if not cint(dry_run):
		folio, window, instruction = lookup()
		return {"folio": folio, "window_no": window, "routing_instruction": instruction}
	# the same routing, then nothing it opened is kept
	frappe.db.savepoint("route_outlet_dry_run")
	try:
		folio, window, instruction = lookup()
	finally:
		frappe.db.rollback(save_point="route_outlet_dry_run")
	return {"folio": folio if frappe.db.exists("Folio", folio) else None,
	        "window_no": window, "routing_instruction": instruction}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def set_billing_rules(company: str, rules):
	"""Replace a company's billing rules (OPERA profile routing). rules =
	[{charge_type | transaction_code, pay_by}]: a rule names a charge type,
	every code of it, or one transaction code."""
	if isinstance(rules, str):
		rules = frappe.parse_json(rules)
	doc = frappe.get_doc("Corporate Account", company)
	doc.set("billing_rules", [])
	for r in rules or []:
		row = doc.append("billing_rules", {
			"transaction_code": r.get("transaction_code") or None,
			"pay_by": r.get("pay_by") or "Company",
		})
		# a code rule covers its code alone: no charge type (a Select would
		# otherwise take its first option)
		row.charge_type = None if row.transaction_code else r.get("charge_type")
	doc.save()
	return {"company": company, "rules": len(doc.billing_rules)}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def get_billing_rules(company: str):
	doc = frappe.get_doc("Corporate Account", company)
	return [{"charge_type": None if r.get("transaction_code") else r.charge_type,
	         "transaction_code": r.get("transaction_code"), "pay_by": r.pay_by}
	        for r in (doc.get("billing_rules") or [])]


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def company_billing_default(company: str, property: str | None = None):
	"""What this company pays when it has no billing rules: the property's
	`default_company_billing` for a credit company, nothing otherwise.
	`charge_types` is None when every charge type is covered."""
	from kamra.folio import COMPANY_BILLING_DEFAULTS, default_company_billing
	if property:
		from kamra.crs import assert_property_access
		assert_property_access(property)
	doc = frappe.get_doc("Corporate Account", company)
	has_rules = bool(doc.get("billing_rules"))
	label = default_company_billing(property)
	covered = COMPANY_BILLING_DEFAULTS[label]
	return {
		"company": company,
		"credit_allowed": bool(doc.credit_allowed),
		"has_rules": has_rules,
		"default": label,
		"charge_types": None if covered is None else sorted(covered),
		"applies": bool(doc.credit_allowed) and not has_rules,
	}


def split_names(names) -> list[str]:
	"""Names from a list, or one string separated by ; , or new lines."""
	if isinstance(names, str):
		import re
		names = re.split(r"[;,\n]", names)
	out = []
	for n in names or []:
		n = (n or "").strip()[:140]
		if n and n.lower() not in {x.lower() for x in out}:
			out.append(n)
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def add_occupant_names(reservation: str, names):
	"""Add the other people staying to the stay's occupant register by name
	(at booking, before anyone's ID is seen). Names already on the register
	are left as they are; age and ID are filled at check-in."""
	doc = frappe.get_doc("Reservation", reservation)
	have = {(o.full_name or "").strip().lower() for o in doc.get("occupants") or []}
	have.add((doc.guest_name or "").strip().lower())
	added = 0
	for n in split_names(names)[:20]:
		if n.lower() not in have:
			doc.append("occupants", {"full_name": n})
			have.add(n.lower())
			added += 1
	if added:
		doc.save()
	return {"reservation": reservation, "added": added}


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def update_occupants(reservation: str, occupants, confirm_price: int = 0):
	"""Replace the stay's occupant register.
	occupants = [{full_name, age, gender, nationality, id_type, id_number, phone,
	              arrived_at, left_at}]
	Guests sharing a room can arrive and leave at different times: see
	_occupant_times for how arrived_at / left_at are kept.
	A child keeps name and age only: no phone, and ID details only where the
	country's register needs them (see localization.minor_id_kept).
	If occupant ages change billable_children (affecting room, meal-plan or
	extension pricing), only Revenue Manager / Hotel Admin may save it, and
	a change in the stay total requires confirm_price=1."""
	if isinstance(occupants, str):
		occupants = frappe.parse_json(occupants)
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.localization import is_minor, minor_id_kept, pack_for, store_id_number, validate_id_type
	from kamra.pricing import billable_children
	old_billable = billable_children(doc)
	previous_occupants = list(doc.get("occupants") or [])
	pack = pack_for(doc.property)
	default_nat = getattr(pack, "DEFAULT_NATIONALITY", "")
	# scans survive edits even when the client sends stale rows: carry the
	# stored id_file for any row that comes back without one
	existing_scans = {o.name: o.get("id_file")
	                  for o in (doc.get("occupants") or [])}
	existing_types = {o.name: o.get("id_type")
	                  for o in (doc.get("occupants") or [])}
	stated_ages = {o.name: o.get("guest_stated_age")
	               for o in (doc.get("occupants") or [])}
	existing_photos = {o.name: o.get("photo")
	                   for o in (doc.get("occupants") or [])}
	carried = ("full_name", "age", "gender", "nationality", "id_type", "id_number", "phone")
	existing_rows = {o.name: {k: o.get(k) for k in carried}
	                 for o in (doc.get("occupants") or [])}
	# who arrived (or left) when: kept for rows the client sends back without
	# it; a guest added to a stay already in house arrived now
	existing_times = {o.name: (o.get("arrived_at"), o.get("left_at"))
	                  for o in (doc.get("occupants") or [])}
	# a client that replaces the list without row ids (an agent) still
	# keeps each guest's times: match by name
	times_by_name = {(o.full_name or "").strip().casefold(): existing_times[o.name]
	                 for o in (doc.get("occupants") or [])}
	in_house_now = now_datetime().replace(microsecond=0) \
		if doc.status == "Checked In" else None
	doc.set("occupants", [])
	stale_scans, minors_trimmed = [], 0
	for o in occupants or []:
		# a saved row keeps what the client left out, and the stored ID
		# number when the client only has the masked one (check-in shows it so)
		prev = existing_rows.get(o.get("row")) or {}
		o = {**prev, **{k: v for k, v in o.items() if v is not None}}
		stored = store_id_number(pack, o.get("id_type"), o.get("id_number"))
		if stored is not None:
			o["id_number"] = stored
		elif "•" in str(o.get("id_number") or ""):
			if not prev:
				# a masked number for a row that is gone: saving it would wipe the ID
				frappe.throw(_("The guest list changed since you opened it. Reload and save again."))
			o["id_number"] = prev.get("id_number") or ""
		if not (o.get("full_name") or "").strip():
			continue
		nationality = o.get("nationality") or default_nat
		row = {
			"full_name": o["full_name"].strip(),
			"age": o.get("age") or None,
			"gender": o.get("gender") or "",
			"nationality": nationality,
			"id_type": o.get("id_type") or "",
			"id_number": (o.get("id_number") or "").strip(),
			"phone": o.get("phone") or "",
			# an uploaded ID survives a register edit
			"id_file": o.get("id_file")
			           or existing_scans.get(o.get("row")) or None,
			"guest_stated_age": stated_ages.get(o.get("row")) or None,
			"photo": existing_photos.get(o.get("row")) or None,
		}
		row.update(_occupant_times(
			o, existing_times.get(o.get("row"))
			or times_by_name.get(row["full_name"].casefold()), in_house_now))
		if is_minor(pack, row["age"]):
			# a child's phone is never needed; ID only where the register asks
			trim = {"phone": ""} if minor_id_kept(pack, nationality) else \
			       {"phone": "", "id_type": "", "id_number": "", "id_file": None}
			if any(row[k] for k in trim):
				minors_trimmed += 1
				if row["id_file"] and "id_file" in trim:
					stale_scans.append(row["id_file"])
			row.update(trim)
		if row["id_type"] and row["id_type"] != existing_types.get(o.get("row")):
			validate_id_type(doc.property, row["id_type"])
		doc.append("occupants", row)
	new_billable = billable_children(doc)
	if new_billable != old_billable:
		if not _can_set_rate():
			doc.set("occupants", previous_occupants)
			frappe.throw(
				_("Changing occupant ages that affect the stay rate requires Revenue Manager or Hotel Admin."),
				frappe.PermissionError,
			)
		preview = _reprice_preview(doc)
		if preview["needs_confirmation"] and not cint(confirm_price):
			doc.set("occupants", previous_occupants)
			_require_price_confirmation(preview, confirm_price)
	doc.save(ignore_permissions=_can_set_rate())
	# a row taken off the register takes its ID scan and photo with it
	kept = {o.get("id_file") for o in doc.occupants} | {o.get("photo") for o in doc.occupants}
	stale_scans += [url for url in list(existing_scans.values()) + list(existing_photos.values())
	                if url and url not in kept]
	if stale_scans:
		from kamra.privacy import _delete_files
		for url in set(stale_scans):
			_delete_files("Reservation", reservation, url=url)
	return {"reservation": reservation, "occupants": len(doc.occupants),
	        "minors_trimmed": minors_trimmed,
	        "rows": [
	            {"row": o.name, "full_name": o.full_name, "age": o.age or None,
	             "gender": o.gender, "nationality": o.nationality,
	             "id_type": o.id_type, "id_number": o.id_number,
	             "phone": o.phone, "id_file": o.get("id_file"),
	             "photo": o.get("photo"),
	             "arrived_at": _dt(o.get("arrived_at")),
	             "left_at": _dt(o.get("left_at"))}
	            for o in doc.occupants]}


def _dt(v) -> str | None:
	return str(v)[:19] if v else None


def _occupant_times(o: dict, existing, in_house_now) -> dict:
	"""arrived_at / left_at for one register row. A value the client sends
	wins (the desk's "arrived now", or a corrected time; an empty one clears
	it); a row sent back without the key keeps what it had; a new row on a
	stay already in house arrived now."""
	had_in, had_out = existing or (None, None)
	out = {}
	for key, had in (("arrived_at", had_in), ("left_at", had_out)):
		out[key] = (get_datetime(o[key]) if o.get(key) else None) if key in o else had
	if out["arrived_at"] is None and existing is None:
		out["arrived_at"] = in_house_now
	if out["arrived_at"] and out["left_at"] and out["left_at"] < out["arrived_at"]:
		frappe.throw(_("{0} cannot leave before they arrived.").format(
			o.get("full_name") or _("A guest")))
	return out


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def split_folio(reservation: str, folio_type: str = "Extra"):
	from kamra.folio import split_folio as _split
	return {"folio": _split(reservation, folio_type)}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def delete_folio(folio: str):
	"""Remove an empty split/extra folio created by mistake.

	Guards: never the primary Guest folio, and only when it carries no
	charges and no payments - money is never dropped this way.
	"""
	doc = frappe.get_doc("Folio", folio)
	if doc.folio_type == "Guest":
		frappe.throw("The primary guest folio can't be deleted.")
	if doc.get("charges") or doc.get("payments"):
		frappe.throw(
			"This folio has charges or payments - move them to another folio first."
		)
	if doc.docstatus == 1:
		doc.cancel()
	frappe.delete_doc("Folio", folio, ignore_permissions=True, force=True)
	return {"deleted": folio}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def transfer_folio_charge(from_folio: str, charge_row: str, to_folio: str):
	from kamra.folio import transfer_charge
	transfer_charge(from_folio, charge_row, to_folio)
	from kamra.savings import log_action
	log_action("transfer_charge", "Folio", to_folio,
	           rationale=f"Moved charge {charge_row} {from_folio} → {to_folio}")
	return {"ok": True}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def transfer_folio_charges(from_folio: str, charge_rows: list[str] | str, to_folio: str | None = None,
                           to_company: int = 0, to_reservation: str | None = None,
                           reason: str | None = None,
                           idempotency_key: str | None = None):
	"""Move charge lines off one open folio, ledger and all. Give one target:
	to_folio (another folio of the same stay or group), to_company=1 (the
	stay's Company folio, opened if needed) or to_reservation (the open Guest
	folio of another in-house stay here; Finance or Hotel Admin, with a
	reason). A retry with the same idempotency_key returns the first move."""
	if isinstance(charge_rows, str):
		charge_rows = frappe.parse_json(charge_rows)
	charge_rows = list(dict.fromkeys(charge_rows or []))
	if not charge_rows:
		frappe.throw(_("Pick the charges to move."))
	if sum((bool(to_folio), bool(cint(to_company)), bool(to_reservation))) != 1:
		frappe.throw(_("Give one target: to_folio, to_company or to_reservation."))
	key = (idempotency_key or "").strip() or None

	def _transfer_once():
		_lock_folio_scope(
			reservations=[to_reservation] if to_reservation else (),
			folios=[f for f in (from_folio, to_folio) if f],
		)
		src = frappe.get_doc("Folio", from_folio)
		if key:
			from kamra.charge_transfer_receipts import transfer_replay
			from kamra.folio import void_pairs

			selection = set(charge_rows) - void_pairs(src)
			replay = transfer_replay(src, selection, key, to_folio=to_folio, to_reservation=to_reservation)
			if replay:
				return replay
		from kamra.folio import _assert_same_stay, move_charges, open_company_folio
		new_res = None
		if to_folio:
			dst = frappe.get_doc("Folio", to_folio)
			_assert_same_stay(src, dst)
		elif cint(to_company):
			res = src.reservation and frappe.get_doc("Reservation", src.reservation)
			if not res or not res.company:
				frappe.throw(_("This stay bills to no company. Set one with "
				               "change_stay_company first."))
			dst = frappe.get_doc("Folio", open_company_folio(res))
		else:
			if not (set(frappe.get_roles()) & {"Finance", "Hotel Admin", "System Manager"}) \
					and frappe.session.user != "Administrator":
				frappe.throw(_("Moving charges to another stay needs Finance or "
				               "Hotel Admin."), frappe.PermissionError)
			if not (reason or "").strip():
				frappe.throw(_("Give a reason to move charges to another stay."))
			res = frappe.db.get_value("Reservation", to_reservation,
			                          ["name", "property", "status"], as_dict=True)
			if not res or res.property != src.property:
				frappe.throw(_("That stay is not at this property."))
			if res.status != "Checked In":
				frappe.throw(_("Charges move only to a stay that is checked in."))
			if res.name == src.reservation:
				frappe.throw(_("That is the same stay. Use to_folio."))
			target = frappe.db.get_value("Folio", {
				"reservation": res.name, "folio_type": "Guest", "status": "Open"})
			if not target:
				frappe.throw(_("That stay has no open guest folio."))
			dst = frappe.get_doc("Folio", target)
			new_res = res.name
		if dst.name == src.name:
			frappe.throw(_("Pick a different folio to move the charges to."))
		moved = move_charges(src, dst, charge_rows, reservation=new_res, key=key)
		from kamra.savings import log_action
		log_action("transfer_charges", "Folio", dst.name, src.property,
		           rationale=f"Moved {len(moved)} charges {src.name} → {dst.name}"
		                     + (f": {reason.strip()}" if (reason or "").strip() else ""),
		           after_snapshot={"from_folio": src.name, "moved": len(moved), "charges": sorted(selection)} if key else None,
		           transfer_group_key=key, strict=bool(key))
		return {"ok": True, "moved": len(moved), "to_folio": dst.name}

	return _with_snapshot_retry(_transfer_once)


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def split_folio_charge(from_folio: str, charge_row: str, to_folio: str,
                       percent: float | None = None,
                       amount: float | None = None, qty: float | None = None):
	"""Split one charge line in two - by percent, amount or quantity - on
	its own folio or onto another of the stay or group."""
	from kamra.folio import split_charge

	def _split_once():
		out = split_charge(from_folio, charge_row, to_folio,
		                   percent=float(percent) if percent else None,
		                   amount=float(amount) if amount else None,
		                   qty=float(qty) if qty else None)
		from kamra.savings import log_action
		from kamra.localization import money_text
		log_action("split_charge", "Folio", to_folio,
		           rationale=f"Split {money_text(frappe.db.get_value('Folio', to_folio, 'property'), out['moved'])} of {charge_row} "
		                     f"{from_folio} → {to_folio}")
		return {"kept": out["kept"], "moved": out["moved"]}

	return _with_snapshot_retry(_split_once)


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def open_guest_bills(reservation: str, names=None):
	"""A separate bill for each guest sharing the room: one Extra folio per
	other occupant (or per name given), invoiced in that guest's name. The
	main guest keeps the Guest folio."""
	if isinstance(names, str):
		names = frappe.parse_json(names) if names.strip().startswith("[") \
			else [n for n in names.split(",")]
	from kamra.folio import open_guest_bills as _open
	out = _open(reservation, names)
	from kamra.savings import log_action
	log_action("open_guest_bills", "Reservation", reservation,
	           frappe.db.get_value("Reservation", reservation, "property"),
	           rationale="Separate bills for " + ", ".join(b["name"] for b in out))
	return {"bills": out}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def share_folio_charges(from_folio: str, charge_rows, to_folios,
                        shares=None):
	"""Share charge lines (room nights) between the guests' bills: evenly,
	or by a percent per other bill (`shares`); the source keeps the rest."""
	charge_rows, to_folios, shares = (
		frappe.parse_json(v) if isinstance(v, str) else v
		for v in (charge_rows, to_folios, shares))
	from kamra.folio import share_charges

	def _share_once():
		out = share_charges(from_folio, charge_rows or [], to_folios or [],
		                    shares or None)
		from kamra.savings import log_action
		log_action("split_charge", "Folio", from_folio,
		           rationale=f"Shared {out['lines']} charges from {from_folio} "
		                     f"with {', '.join(to_folios)}")
		return out

	return _with_snapshot_retry(_share_once)


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def change_stay_company(reservation: str, reason: str,
                        company: str | None = None, move: str = "rules",
                        override_reason: str | None = None):
	"""Change (or remove) the company a stay bills to, mid-stay or at
	check-out. Charges posted from now on route by the new company's
	billing rules. Charges already posted move too: `move="rules"` puts
	each line where the new company's rules send it (company bill or the
	guest's), `move="guest"` sends everything on the company bill back to
	the guest. Refused once a bill was issued to the old company. Credit
	control runs for the new company. The rate stays as booked (matching
	OPERA Cloud Managing Reservation Linked Profiles,
	https://docs.oracle.com/en/industries/hospitality/opera-cloud/25.1/ocsuh/t_managing_profiles_linking_reservations.htm,
	across both booked and extended nights); who and why go on the record."""
	from kamra.credit import credit_applies, enforce_company_credit
	from kamra.folio import _company_pays, open_company_folio, transfer_charges
	res = frappe.get_doc("Reservation", reservation)
	if res.status in ("Checked Out", "Cancelled", "No Show"):
		frappe.throw(_("This stay is {0}; its company can't change now.").format(
			_(res.status).lower()))
	if not (reason or "").strip():
		frappe.throw(_("Say why the company changes - it goes on the record."))
	if move not in ("rules", "guest"):
		frappe.throw(_("move must be rules or guest."))
	company = (company or "").strip() or None
	old = res.company or None
	if company == old:
		frappe.throw(_("The stay already bills to that company."))
	if company and not frappe.db.exists("Corporate Account",
	                                    {"name": company, "disabled": 0}):
		frappe.throw(_("Pick an active company."))
	# the stay's own company window(s): those billing the old company, or
	# from before windows. A second sponsor's window (another payee) is that
	# sponsor's bill and is left as it is, settled or not.
	company_folios = [f for f in frappe.get_all(
		"Folio", filters={"reservation": res.name, "folio_type": "Company"},
		fields=["name", "status", "invoice_number", "payments_total", "payee_type",
		        "payee_company", "window_no"], order_by="window_no asc")
		if (f.payee_type or "Company") == "Company" and f.payee_company in (None, "", old)]
	for f in company_folios:
		if f.status == "Closed":
			frappe.throw(_("Invoice {0} was already issued to the old company. "
			               "Cancel that invoice first, then change the company.")
			             .format(f.invoice_number or f.name))
		if flt(f.payments_total):
			frappe.throw(_("The company bill {0} already has payments or was "
			               "moved to the city ledger. Settle that with the old "
			               "company first.").format(f.name))
	booking_type = res.booking_type
	if company and booking_type == "Individual":
		booking_type = "Corporate"
	elif not company and booking_type == "Corporate":
		booking_type = "Individual"
	# db_set, not save: a company change must not re-price the stay.
	# Backfill the original pricing company into legacy contract_tariff snapshots
	# that predate freezing "company" at booking so extensions keep the booked rate.
	from kamra.pricing import saved_contract_tariff
	updates = {"company": company, "booking_type": booking_type}
	snapshot = saved_contract_tariff(res)
	if isinstance(snapshot, dict) and snapshot and "company" not in snapshot:
		updates["contract_tariff"] = json.dumps({**snapshot, "company": old})
	res.db_set(updates)
	# the stay's company window now bills the new company (its payee decides
	# who pays); with no company it is the guest's until it is empty
	from kamra.folio import DIRECT_BILL, _company_credit
	for f in company_folios:
		fdoc = frappe.get_doc("Folio", f.name)
		fdoc.payee_type = "Company" if company else "Guest"
		fdoc.payee_company = company
		fdoc.payment_method = DIRECT_BILL if _company_credit(company) else None
		fdoc.save(ignore_permissions=True)

	def company_pays(c) -> bool:
		return bool(company) and _company_pays(
			company, c.charge_type, res.property, c.get("transaction_code"))

	moved = 0
	guest = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest",
		          "status": "Open"})
	from kamra.folio import void_pairs

	def live(folio_doc):
		# a voided (or split) line and its reversal net to nothing and stay on
		# the bill they were posted to; what stands in their place moves
		pairs = void_pairs(folio_doc)
		return [c for c in folio_doc.charges if c.name not in pairs]

	for f in company_folios:
		doc = frappe.get_doc("Folio", f.name)
		lines = live(doc)
		# rules: an allowance stays with the bill it wrote down
		back = [c.name for c in lines
		        if move == "guest" or not company
		        or (c.charge_type != "Allowance" and not company_pays(c))]
		# an allowance wrote down the charges on this bill and has no link to
		# one line: it follows the charges that leave, in proportion
		allowances = [c for c in lines
		              if c.charge_type == "Allowance" and c.name not in back]
		out_total = sum(flt(c.amount) for c in lines if c.name in back)
		kept_total = sum(flt(c.amount) for c in lines
		                 if c.charge_type != "Allowance" and c.name not in back)
		if allowances and out_total > 0 and kept_total <= 0:
			back += [c.name for c in allowances]
			allowances = []
		if back:
			if not guest:
				frappe.throw(_("The guest has no open folio to take these charges."))
			transfer_charges(doc.name, back, guest, allow_partial_package=True)
			moved += len(back)
		if out_total > 0:
			from kamra.folio import split_charge
			from kamra.ledger import _currency_places, _round_currency
			places = max(_currency_places(doc.property), 2)
			share = out_total / (out_total + kept_total)
			for a in allowances:
				part = _round_currency(abs(flt(a.amount)) * share, places)
				if 0 < part < abs(flt(a.amount)):
					split_charge(doc.name, a.name, guest, amount=part, credit=True)
					moved += 1
	# a group stay's routing is the group's: only its own company bill moves
	if move == "rules" and company and guest and not res.get("group_booking"):
		gdoc = frappe.get_doc("Folio", guest)
		inbound = [c.name for c in live(gdoc)
		           if c.charge_type != "Allowance" and company_pays(c)]
		if inbound:
			transfer_charges(guest, inbound, open_company_folio(res), allow_partial_package=True)
			moved += len(inbound)
	credit = None
	if company and credit_applies(company):
		# the stay's own company window, never a second sponsor's
		cf = frappe.db.get_value("Folio", {"reservation": res.name, "status": "Open",
		                                   "payee_type": "Company", "payee_company": company,
		                                   "window_no": (">", 0)},
		                         ["name", "balance"], as_dict=True, order_by="window_no asc")
		from kamra.folio import project_settlement_balances
		project_settlement_balances([cf] if cf else [], res.property)
		credit = enforce_company_credit(
			company, res.property, flt(cf.balance) if cf else 0,
			override_reason=override_reason, context=_("company change"),
			reference_doctype="Reservation", reference_name=res.name,
			exclude_folios=[cf.name] if cf else None)
	from kamra.savings import log_action

	def label(c):
		return (frappe.db.get_value("Corporate Account", c, "company_name") or c) \
			if c else "no company"
	log_action("change_company", "Reservation", res.name, res.property,
	           rationale=f"Company {label(old)} -> {label(company)}: "
	                     f"{reason.strip()[:300]}. {moved} charge lines moved.",
	           channel=agent_channel() or "Desk",
	           before_snapshot={"company": old},
	           after_snapshot={"company": company, "move": move, "moved": moved})
	return {"ok": True, "reservation": res.name, "company": company,
	        "previous_company": old, "moved": moved,
	        "credit_warning": (credit or {}).get("warning")}


_FOLIO_LIST_FIELDS = ["name", "folio_type", "status", "invoice_number", "sales_invoice",
                      "grand_total", "payments_total", "balance",
                      "bill_to_name", "window_no", "payee_type",
                      "payee_company", "payee_agent", "payment_method"]


def _folio_list_fields():
	from kamra.folio import sales_invoice_field

	return _FOLIO_LIST_FIELDS if sales_invoice_field() else [
		field for field in _FOLIO_LIST_FIELDS if field != "sales_invoice"
	]


def _filter_folio_invoice_refs(rows, property):
	"""Attach the collectible balance and the references visible to this reader."""
	from kamra.folio import credit_note_positions

	for row, position in zip(rows, credit_note_positions(rows, property), strict=True):
		row.update(position)


def _folio_dict_with_visible_payments(doc):
	from kamra.folio import visible_payment_rows

	row = doc.as_dict()
	row["payments"] = visible_payment_rows(row.get("payments") or [])
	return row


def _desk_folio_dict(doc):
	row = _folio_dict_with_visible_payments(doc)
	if row.get("sales_invoice"):
		_filter_folio_invoice_refs([row], doc.property)
	return row


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin", "Night Auditor", "Kamra Agent")
def billing_folios(property: str, limit: int = 100, start: int = 0) -> list[dict]:
	"""Read folios at this property with their current collectible balances."""
	from kamra.folio import credit_note_positions

	rows = frappe.get_list(
		"Folio", filters={"property": property},
		fields=[*_folio_list_fields(), "guest_name", "reservation"],
		order_by="modified desc", limit_page_length=max(1, min(int(limit or 100), 500)),
		limit_start=max(0, int(start or 0)),
	)
	return [{**row, **credit} for row, credit in zip(rows, credit_note_positions(rows, property), strict=True)]


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Night Auditor", "Kamra Agent")
def reservation_folios(reservation: str):
	"""All folios of a stay (guest + splits) with balances - plus the
	group master folio when the stay belongs to a group, so charges can
	be moved between a guest's bill and the company's consolidated one."""
	property, stay_company, group = frappe.db.get_value(
		"Reservation", reservation, ["property", "company", "group_booking"]) or (None, None, None)
	rows = frappe.get_all(
		"Folio",
		filters={"reservation": reservation, "property": property},
		fields=_folio_list_fields(),
		order_by="creation asc",
	)
	if group:
		seen = {r.name for r in rows}
		rows += [m for m in frappe.get_all(
			"Folio",
			filters={"group_booking": group, "folio_type": "Group", "property": property},
			fields=_folio_list_fields(),
		) if m.name not in seen]
	# name the company or travel agent each window bills to: a stay can carry
	# a second sponsor's company window or a travel agent window alongside the
	# guest's and the group's
	group_company = group and frappe.db.get_value("Group Booking", group, "company")
	agent_ids = list({r.payee_agent for r in rows if r.get("payee_agent")})
	agent_names = dict(frappe.get_all(
		"Travel Agent", filters={"name": ["in", agent_ids]},
		fields=["name", "agent_name"], as_list=True)) if agent_ids else {}
	for r in rows:
		if r.payee_type == "Company" or r.folio_type == "Company":
			r["company"] = r.payee_company or stay_company
		elif r.folio_type == "Group":
			r["company"] = r.payee_company or group_company or stay_company
		if r.payee_type == "Travel Agent" and r.payee_agent:
			r["agent_name"] = agent_names.get(r.payee_agent) or r.payee_agent
	from kamra.folio import receipt_rows
	by_name = {r.name: r for r in rows}
	for r in rows:
		r["receipts"] = []
	if by_name:
		for receipt in receipt_rows({"name": ("in", list(by_name)), "property": property}):
			by_name[receipt.folio]["receipts"].append(receipt)
	_filter_folio_invoice_refs(rows, property)
	return rows


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def group_master_folio(group_booking: str):
	"""Get-or-create the group's consolidated company folio."""
	from kamra.folio import open_group_folio
	return {"folio": open_group_folio(group_booking)}


def _select_group_folio(group_booking: str, *, open_only: bool = False,
                        window_no: int | None = None,
                        property: str | None = None, for_update: bool = False):
	"""Deterministically select a Group Master folio window.

	When `window_no` is given, match that exact window (1..window_cap) only
	(accepting legacy window_no=0 for window 1). When omitted, prefer Open
	Window 1, then the lowest Open window (2..8), then newest Window 1, then
	newest Group folio."""
	filters: dict = {"group_booking": group_booking, "folio_type": "Group"}
	if open_only:
		filters["status"] = "Open"
	if window_no is not None:
		from kamra.folio import window_cap
		prop = property or frappe.db.get_value("Group Booking", group_booking, "property")
		cap = window_cap(prop)
		win = int(window_no)
		if not 1 <= win <= cap:
			frappe.throw(_("Window must be from 1 to {0}.").format(cap))
		filters["window_no"] = ("in", [0, 1]) if win == 1 else win
	rows = frappe.db.get_values(
		"Folio", filters, ["name", "status", "balance", "window_no"],
		order_by="creation desc, name desc", limit=1 if window_no is not None else None,
		as_dict=True, for_update=for_update,
	)
	if not rows:
		return None
	open_rows = [r for r in rows if r.status == "Open"]
	if open_rows:
		w1_open = [r for r in open_rows if int(r.get("window_no") or 1) == 1]
		if w1_open:
			return w1_open[0]
		return min(open_rows, key=lambda r: int(r.get("window_no") or 1))
	w1_all = [r for r in rows if int(r.get("window_no") or 1) == 1]
	return w1_all[0] if w1_all else rows[0]


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def group_folios(group_booking: str):
	"""The whole group's billing picture: the master folio plus every
	member reservation's folios, with balances."""
	property = frappe.db.get_value("Group Booking", group_booking, "property")
	masters = frappe.get_all(
		"Folio", filters={"group_booking": group_booking, "property": property,
		                  "folio_type": "Group"},
		fields=_folio_list_fields(),
		order_by="window_no asc, creation desc")
	selected = _select_group_folio(group_booking)
	master = next((m for m in masters if selected and m.name == selected.name), None) \
		or (masters[0] if masters else None)
	members = frappe.get_all(
		"Reservation",
		filters={"group_booking": group_booking, "property": property},
		fields=["name", "guest_name", "room", "status"],
		order_by="creation asc")
	for m in members:
		m["folios"] = [f for f in frappe.get_all(
			"Folio", filters={"reservation": m.name, "property": property},
			fields=_folio_list_fields()) if f.folio_type != "Group"]
	rows = [f for member in members for f in member["folios"]]
	if master:
		rows.append(master)
	_filter_folio_invoice_refs(rows, property)
	return {"master": master, "members": members}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def set_group_master(group_booking: str, reservation: str):
	"""Make this room the group's main room: its guest pays for the group.
	The posting master keeps no stay; the main room's guest becomes its
	window 1 payee (a company group keeps its company as payee)."""
	gb = frappe.get_doc("Group Booking", group_booking)
	from kamra.authz import assert_property_access
	assert_property_access(gb.property)
	if frappe.db.get_value("Reservation", reservation, "group_booking") != gb.name:
		frappe.throw(_("That reservation is not part of this group."))
	updates = {"master_reservation": reservation}
	if not gb.get("master_pays") or gb.master_pays.startswith("Nothing"):
		updates["master_pays"] = "Room only"
	gb.db_set(updates)
	# window 1 is the main room's; another window keeps its own payee
	bill = frappe.db.get_value(
		"Folio", {"group_booking": gb.name, "folio_type": "Group", "window_no": 1,
		          "status": "Open"})
	if bill:
		fdoc = frappe.get_doc("Folio", bill)
		fdoc.guest = frappe.db.get_value("Reservation", reservation, "guest")
		if not gb.company:
			fdoc.payee_type = "Guest"
			fdoc.payee_company = None
			fdoc.payee_agent = None
		fdoc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("group_master", "Group Booking", gb.name, gb.property,
	           rationale=f"Main room set to {reservation}")
	return {"ok": True, "master_reservation": reservation, "master_folio": bill}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def set_pays_own_charges(reservation: str, value: int = 1):
	"""Opt a group room out of the main room's bill (or back in). Affects new
	charges only; move lines already posted with transfer_folio_charges."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.authz import assert_property_access
	assert_property_access(res.property)
	if not res.get("group_booking"):
		frappe.throw(_("Only a room of a group booking can pay its own charges."))
	value = 1 if int(value or 0) else 0
	res.db_set("pays_own_charges", value)
	return {"ok": True, "reservation": res.name, "pays_own_charges": value}


def _lock_group_settlement(group_booking, window_no, idempotency_key):
	gb = frappe.get_doc("Group Booking", group_booking)
	from kamra.authz import assert_property_access
	assert_property_access(gb.property)
	key = None
	from kamra.folio import current_locking_read
	with current_locking_read():
		frappe.db.get_value("Group Booking", gb.name, "name", for_update=True)
		if idempotency_key:
			from hashlib import sha256
			scope = json.dumps([gb.name, window_no, idempotency_key])
			key = "group:" + sha256(scope.encode()).hexdigest()
			# A replay follows its receipt even if another window is preferred now.
			replay = frappe.db.sql("""
				SELECT p.name, p.payment_kind, p.parent
				FROM `tabFolio Payment` p
				JOIN `tabFolio` f ON f.name = p.parent
				WHERE f.group_booking = %s AND f.folio_type = 'Group' AND f.property = %s
				  AND p.parenttype = 'Folio' AND p.parentfield = 'payments'
				  AND p.payment_kind = 'Payment' AND p.idempotency_key = %s
				ORDER BY p.creation, p.name LIMIT 1 FOR UPDATE
			""", (gb.name, gb.property, key), as_dict=True)
			if replay:
				row = replay[0]
				parent = frappe.db.get_value("Folio", row.parent, "*", as_dict=True, for_update=True)
				return gb, frappe.get_doc({"doctype": "Folio", **parent}), key, row
		selected = _select_group_folio(gb.name, open_only=True, window_no=window_no)
		current = _select_group_folio(gb.name, open_only=True, window_no=window_no, for_update=True)
		if (current and current.name) != (selected and selected.name):
			frappe.throw(_("The folio changed in another transaction. Retry the payment in a new transaction."), frappe.TimestampMismatchError)
		if not selected:
			frappe.throw(_("This group has no open group bill."))
		folio = selected.name
		# The group and selected window are locked. Its legacy lead-room link
		# does not put any guest window in the scope of this settlement.
		locked = frappe.get_doc("Folio", folio, for_update=True)
	if locked.group_booking != gb.name or locked.folio_type != "Group" or locked.property != gb.property:
		frappe.throw(_("This group has no open group bill."))
	if locked.status != "Open":
		frappe.throw(_("This group has no open group bill."))
	if locked.modified != frappe.db.get_value("Folio", folio, "modified"):
		frappe.throw(_("This bill changed while it was being moved to the company's account. Try again."), frappe.TimestampMismatchError)
	return gb, locked, key, None


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def settle_group_bill(group_booking: str, mode: str | None = None,
                      amount: float | None = None, to_city_ledger: int = 0,
                      reference: str | None = None, pin: str | None = None,
                      credit_override_reason: str | None = None,
                      window_no: int | None = None, idempotency_key: str | None = None,
                      currency: str | None = None, quote_id: str | None = None,
                      shared_reference_reason: str | None = None):
	"""Settle the group's master bill: take a payment on it (`mode`, and
	`amount`, default the whole balance; required when `currency` is foreign) or, for a group whose company has
	credit, move the balance to the city ledger. Pass `window_no` (1-8) to
	target a specific group window; when omitted, prefers open Window 1 then
	the lowest open window. The bill closes (and is invoiced) once nothing is
	left on it. What only conversion left on it comes back as `difference`: clear
	it, then call this again without a payment to close the bill. Allowed while rooms are still in house: the reply warns, and
	their later charges open a new group bill."""
	gb, locked, key, replay = _lock_group_settlement(
		group_booking, window_no, None if int(to_city_ledger or 0) else idempotency_key,
	)
	folio = locked.name
	from kamra.ledger import _currency_places, _round_currency
	from kamra.folio import settlement_balance
	places = _currency_places(gb.property)
	eps = 0.5 * (10 ** -places)
	rows = []
	balance = _round_currency(settlement_balance(locked, for_update=bool(replay)), places)
	if replay:
		_pin_guard(folio, pin, property=locked.property)
		if frappe.has_permission("Folio", "read", doc=locked):
			rows.append(dict(folio=folio, payment=replay.name, kind=replay.payment_kind))
	elif int(to_city_ledger or 0) and balance > eps:
		company = locked.payee_company or gb.company
		if not company:
			frappe.throw(_("Only a company group can go to the city ledger."))
		from kamra.ledger import city_ledger_transfer
		city_ledger_transfer(folio, company, pin=pin,
		                     credit_override_reason=credit_override_reason)
	elif balance > eps:
		if not mode:
			frappe.throw(_("Choose how the group bill is paid."))
		from kamra.ledger import home_currency
		if not flt(amount) and (currency or "").strip().upper() not in ("", home_currency(gb.property)):
			frappe.throw(_("Enter the amount taken in {0}.").format(currency))
		posted = add_folio_payment(folio, mode, flt(amount) or balance, reference=reference, pin=pin,
		                           idempotency_key=key, currency=currency, quote_id=quote_id,
		                           shared_reference_reason=shared_reference_reason)
		if frappe.has_permission("Folio", "read", doc=locked):
			payment = next(p for p in posted["payments"] if p.get("idempotency_key") == key) if key else posted["payments"][-1]
			rows.append(dict(folio=folio, payment=payment["name"], kind=payment["payment_kind"]))
	if not replay:
		balance = _round_currency(settlement_balance(frappe.get_doc("Folio", folio, for_update=True)), places)
	out = {
		"folio": folio,
		"window_no": int(locked.get("window_no") or 1),
		"rows": rows,
		"balance": balance,
		"closed": False,
	}
	if replay and locked.status == "Closed":
		out.update(closed=True, invoice_number=locked.invoice_number)
	elif not replay and abs(balance) <= eps:
		out["invoice_number"] = close_folio(folio, pin=pin)["invoice_number"]
		out["closed"] = True
	in_house = frappe.db.count("Reservation", {"group_booking": gb.name,
	                                           "status": "Checked In"})
	out["difference"] = None
	# A repeat that runs beside the first request may not see its receipt yet. The first one then reports what is left.
	current = not replay or locked.modified == frappe.db.get_value("Folio", folio, "modified")
	if current and not out["closed"] and balance and locked.status == "Open":
		# The desk clears conversion rounding with clear_settlement_difference, then closes the bill.
		from kamra.settlement_difference import preview
		view = preview(frappe.get_doc("Folio", folio))
		if view["reason"] == "translation_rounding":
			out["difference"] = view
	if in_house and out["closed"]:
		out["warning"] = _("{0} room(s) of the group are still in house. "
		                   "Their new charges open a new group bill.").format(in_house)
	return out


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def close_folio(folio: str, pin: str | None = None):
	"""Close a settled folio and issue its invoice number.

	The Guest folio of a stay that is still checked in stays open, so
	tonight's charges and the night audit have a bill to post to. Invoice
	what is already paid with part_settle_folio (Settle & continue stay).
	Any other folio, including a company folio, can still close while the
	guest is in house.
	"""
	_pin_guard(folio, pin)
	row = frappe.db.get_value(
		"Folio", folio, ["property", "folio_type", "reservation", "status"], as_dict=True)
	prop = row.property if row else None
	# closing an in-house guest's own bill leaves nothing open for tonight's
	# charges, and the night audit then fails on the frozen bill
	if row and row.status != "Closed" and (row.folio_type or "Guest") == "Guest" \
			and row.reservation and frappe.db.get_value(
				"Reservation", row.reservation, "status") == "Checked In":
		frappe.throw(_("The guest is still in house, so their bill stays open for "
		               "tonight's charges. To invoice what is paid so far, use "
		               "Settle & continue stay."))
	try:
		from kamra.cashier import require_open_session
		require_open_session(prop)
	except Exception:
		if "Kamra Agent" not in frappe.get_roles() and \
		   frappe.session.user != "Administrator":
			raise
	from kamra.folio import close_folio as _close
	was_open = frappe.db.get_value("Folio", folio, "status") != "Closed"
	invoice_number = _close(folio)
	if was_open:
		from kamra.savings import log_action
		log_action("close_folio", "Folio", folio, prop,
		           rationale=f"Folio closed, invoice {invoice_number}")
	return {"invoice_number": invoice_number}


def _allowance_amount(doc, amount, gst_rate):
	if not flt(gst_rate):
		from kamra.pricing import property_currency, round_rate_amount
		amount = float(round_rate_amount(abs(flt(amount)), 0, "Nearest", property_currency(doc.property)))
	else:
		from kamra.pricing import night_rate_places
		amount = round(abs(flt(amount)), night_rate_places(doc.property))
	if not amount:
		frappe.throw(_("Allowance amount is required."))
	return amount


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def preview_allowance(folio: str, amount: float, gst_rate: float = 0):
	"""Read the same signed settlement projection that posting checks under lock."""
	from kamra.folio import allowance_balance_after, settlement_balance

	doc = frappe.get_doc("Folio", folio)
	doc.check_permission("read")
	value = _allowance_amount(doc, amount, gst_rate)
	balance = flt(settlement_balance(doc))
	return {"balance_now": balance, "balance_after": allowance_balance_after(doc, balance, value, flt(gst_rate))}


def _locked_allowance_projection(doc, amount, gst_rate):
	from kamra.folio import allowance_balance_after, settlement_balance

	balance = flt(settlement_balance(doc, for_update=True))
	after = allowance_balance_after(doc, balance, amount, flt(gst_rate))
	return {"balance_now": balance, "balance_after": after}, after < min(0, balance)


def _pending_allowance_result(doc, request_name, preview, creates_credit):
	from kamra.localization import money_text

	result = {**preview, "ok": True, "pending": True, "request": request_name, "folio": doc.name}
	if creates_credit:
		result.update(code="KMR-ALW-010", message=_(
			"This allowance would leave the hotel owing the guest {0}. An allowance reduces what the guest owes. "
			"To give money back, approve this credit and then refund it."
		).format(money_text(doc.property, abs(preview["balance_after"]))))
	return result


def _allowance_request_result(doc, request):
	if request.status == "Pending" and not (
		doc.status == "Closed" or doc.get("sales_invoice") or doc.get("invoice_number")
	):
		preview, creates_credit = _locked_allowance_projection(doc, request.amount, request.gst_rate)
		return _pending_allowance_result(doc, request.name, preview, creates_credit)
	return {"ok": True, "folio": doc.name, "request": request.name, "status": request.status,
	        "pending": request.status == "Pending", "serial": request.serial}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def post_allowance(folio: str, amount: float, reason: str = "",
                   gst_rate: float = 0, pin: str | None = None,
                   reason_code: str | None = None,
                   supervisor: str | None = None,
                   supervisor_pin: str | None = None, idempotency_key: str | None = None):
	"""Write off part of a bill against a specific folio, with a reason.

	An allowance that creates or increases guest credit requires a distinct
	approver at any amount. The pending response includes KMR-ALW-010 and
	the signed settlement balances before and after the proposed credit.

	When the property wants a manager's approval (Settings, Finance:
	allowance_approval / allowance_approval_above) or the reason code needs
	a supervisor, manager self-approval is never permitted: fast Floor PIN
	posting is allowed ONLY when `amount` is within the company's governed
	`custom_floor_override_max_amount` AND `supervisor_pin` belongs to a
	different authorized floor approver.
	Otherwise, creates a Pending Allowance Request ({"pending": True,
	"request": ...}) routed to Approvals Inbox. AI agents can ask, never
	approve. Every allowance that posts gets a voucher serial
	(allowance_voucher)."""
	from kamra.localization import money_text
	_pin_guard(folio, pin)
	doc = frappe.get_doc("Folio", folio, for_update=True)
	if idempotency_key:
		existing = frappe.db.get_value("Allowance Request", {
			"folio": folio, "requested_by": frappe.session.user, "idempotency_key": idempotency_key,
			"discount_retry_result": None,
		}, ["name", "status", "serial", "amount", "gst_rate"], as_dict=True, for_update=True)
		if existing:
			return _allowance_request_result(doc, existing)
	if doc.status == "Closed":
		frappe.throw(_("This folio is settled - pass the allowance on the "
		               "guest's open folio, or cancel the invoice first."))
	amount = _allowance_amount(doc, amount, gst_rate)
	preview, creates_credit = _locked_allowance_projection(doc, amount, gst_rate)

	text = _allowance_reason(reason_code, reason)
	discount = _discount_allowance_fx.get()
	fx_fields = discount[3] if discount and discount[1] == folio else {}

	department, pending, signatory = _discount_department.get() or ({}, False, None)

	def _record_request(now, key=None):
		req = frappe.get_doc({
			"doctype": "Allowance Request", "property": doc.property,
			"folio": doc.name, "reservation": doc.reservation,
			"amount": amount, "gst_rate": flt(gst_rate), "idempotency_key": key,
			"reason_code": reason_code or None, "reason": text,
			"status": "Pending", "requested_by": frappe.session.user,
			"requested_on": now, "channel": agent_channel() or "Desk",
			**fx_fields, **department,
		})
		req.flags.kamra_discount_source = bool(department)
		req.flags.kamra_fx_discount_source = bool(fx_fields)
		return req.insert(ignore_permissions=True)

	def _record_and_post(approver: str | None = None) -> str:
		has_workflow = bool(
			frappe.db.exists("Workflow", {"document_type": "Allowance Request", "is_active": 1})
		)
		if not has_workflow:
			serial = _post_allowance(doc.name, amount, text, gst_rate, approver, reason_code=reason_code)
			if idempotency_key:
				frappe.db.set_value("Allowance Request", {"serial": serial}, "idempotency_key",
				                    idempotency_key, update_modified=False)
			return serial
		now = now_datetime()
		req = _record_request(now, idempotency_key)
		serial = _post_allowance(doc.name, amount, text, gst_rate, approver,
		                         req=req, reason_code=reason_code)
		frappe.db.set_value(
			"Allowance Request",
			req.name,
			{
				"status": "Approved",
				"decided_by": approver,
				"decided_on": now if approver else None,
				"serial": serial,
			},
			update_modified=False,
		)
		# The Pending insert ran the workflow hook. The audit update bypasses it.
		if frappe.db.table_exists("Workflow Action"):
			frappe.db.set_value(
				"Workflow Action",
				{"reference_doctype": "Allowance Request", "reference_name": req.name, "status": "Open"},
				{"status": "Completed", "completed_by": approver},
			)
		return serial

	from kamra import approval_policy
	agent = approval_policy.is_agent_origin()
	amount_home = discount[2] if discount and discount[0] == doc.property else amount
	amount_needs_approval = _allowance_needs_approval(doc.property, amount_home, None, creates_credit=creates_credit)
	reason_needs = bool(reason_code and not amount_needs_approval and _allowance_needs_approval(doc.property, amount_home, reason_code))
	has_workflow = reason_needs and frappe.db.exists("Workflow", {"document_type": "Allowance Request", "is_active": 1})
	g = approval_policy.gate(doc.property, "allowances", legacy_required=reason_needs and not has_workflow,
	                         amount_home=amount_home)
	if pending or agent or amount_needs_approval or reason_needs:
		sup_user = (supervisor or "").strip()
		sup_pin = (supervisor_pin or "").strip()
		if not pending and not agent and (sup_user or sup_pin):
			from kamra.authz import (
				doa_floor_bridge_active,
				floor_override_max_amount,
				verify_supervisor,
			)
			if not doa_floor_bridge_active():
				floor_max = floor_override_max_amount(doc.property)
				if floor_max is not None and (floor_max <= 0 or amount_home > floor_max):
					frappe.throw(
						_("[SITEOPS-DOA-LIMIT] Amount exceeds the floor PIN limit; "
						  "route this request through Approvals Inbox.")
					)
			approver = verify_supervisor(
				doc.property,
				sup_user,
				sup_pin,
				roles=_allowance_approver_roles(doc.property),
				requester=frappe.session.user,
				document_owner=frappe.session.user,
				amount=amount_home,
				reference_doctype="Folio",
				reference_name=doc.name,
				reason=text,
			)
			serial = _record_and_post(approver)
			return {"ok": True, "folio": folio, **preview, "approved_by": approver,
			        "serial": serial}
		if not creates_credit and not pending and g.waived and _may_approve_allowance(doc.property):
			approver = signatory or frappe.session.user
			serial = _record_and_post(approver)
			if not signatory:
				approval_policy.record_waiver(g, property=doc.property, action="post_allowance",
					reference_doctype="Folio", reference_name=doc.name, reason_code=reason_code,
					reason=text, amount=amount_home, after={"approver": approver})
			return {"ok": True, "folio": folio, **preview, "approved_by": approver, "serial": serial}
		req = _record_request(now_datetime(), idempotency_key)
		from kamra.webhooks import emit_approval
		emit_approval("approval.requested", req)
		from kamra.savings import log_action
		log_action("allowance_requested", "Folio", doc.name, doc.property,
		           rationale=f"Asked for an allowance of "
		                     f"{money_text(doc.property, amount)}: {text}",
		           channel=agent_channel() or "Desk",
		           approval_status="Pending")
		return _pending_allowance_result(doc, req.name, preview, creates_credit)
	serial = _record_and_post(signatory)
	return {"ok": True, "folio": folio, **preview, "serial": serial}


class NoRoomNightsToDiscount(frappe.ValidationError):
	"""A discount comes off posted room nights and the bill has none yet.
	The desk screen keys on this class to offer Advance bill."""


class AdvancePaidIsLedgerOwned(frappe.ValidationError):
	"""Reservation.advance_paid is what the folio recorded; payments and
	refunds keep it (frappe.db.set_value). A booking save never changes it."""


def _discount_lines(doc, kind: str, value: float, basis: str, *, exact: bool = False,
                    groups_scope=("Room",), policy=None, approving_request=None) -> list[dict]:
	"""What a discount takes off the room nights on the bill, one line per
	tax rate (the allowance reverses tax at the rate of the nights it
	reduces). Percent is the same per night or for the stay; an Amount is
	either for the stay (spread over the rates by value) or per room night.
	Exact shares are used by the FX path until the balance cap has applied."""
	from kamra import staff_benefits as staff
	groups = {}
	scoped = groups_scope != ("Room",) or policy is not None
	codes = staff.adjustment_codes(doc.property, groups_scope) if scoped else {}
	from kamra.folio import voided_rows
	from kamra.ledger import _currency_places, _money, _round_currency
	voided = voided_rows(doc)
	beverage_code = None
	if policy and policy["exclude_alcohol"]:
		from kamra.settings import get_setting
		beverage_code = get_setting(doc.property, "beverage_transaction_code")
	for c in doc.charges:
		if flt(c.amount) <= 0 or c.name in voided or c.get("reversal_of"):
			continue
		group = staff.charge_group(c, policy, beverage_code) if scoped else c.charge_type
		if group not in groups_scope:
			continue
		g = groups.setdefault((group, flt(c.gst_rate)), {"base": _money(0), "nights": 0})
		g["base"] += _money(c.amount)
		g["nights"] += 1
	if not groups and scoped:
		staff.refuse()
	if not groups:
		frappe.throw(_("No nights are posted yet. Use Advance bill to post the stay "
		               "now, then give the discount, or use a rate plan or promo "
		               "code at booking."), NoRoomNightsToDiscount)
	base = sum(g["base"] for g in groups.values())
	value = _money(flt(value))
	if not policy and value <= 0:
		frappe.throw(_("Enter a discount above zero."))
	if policy:
		want = staff.available_discounts(doc, groups, policy, voided, approving_request, _currency_places(doc.property))
		if not any(want.values()):
			staff.refuse()
	elif kind == "Percent":
		if value > 100:
			frappe.throw(_("A discount can't be more than 100%."))
		want = {r: g["base"] * value / 100 for r, g in groups.items()}
	elif basis == "Night":
		want = {r: value * g["nights"] for r, g in groups.items()}
	else:
		want = {r: value * g["base"] / base for r, g in groups.items()}
	places = max(_currency_places(doc.property), 2)
	eps = _money("0.5").scaleb(-places)
	lines = []
	for rate, share in want.items():
		amount = share if exact else _round_currency(share, places)
		if amount > 0:
			lines.append({"gst_rate": rate[1],
			              **({"discount_group": rate[0], "transaction_code": codes.get(rate[0], "9100")} if scoped else {}), "amount": amount, "nights": groups[rate]["nights"],
			              "base": _round_currency(groups[rate]["base"], places)})
	if sum(_money(ln["amount"]) for ln in lines) > base + eps:
		from kamra.localization import money_text
		frappe.throw(_("The discount is more than the room nights on the bill ({0}).")
		             .format(money_text(doc.property, base)))
	return lines


def _discount_tax_inclusive(lines: list[dict], places: int = 2) -> float:
	"""How much an allowance set of lines takes off the folio balance
	(base + the tax those lines reverse)."""
	from kamra.ledger import _round_currency
	return _round_currency(sum(flt(ln["amount"]) * (1 + flt(ln["gst_rate"]) / 100)
	                           for ln in lines), places)


def _cap_discount_to_open_balance(doc, lines: list[dict], *, exact: bool = False) -> list[dict]:
	"""Refuse a discount on a settled open folio, and never let one push
	the balance below zero. The room-night base cap in `_discount_lines`
	still applies first; this is a second guard against the open balance
	(tax-inclusive), so a fully paid folio cannot take a discount."""
	from decimal import Decimal
	from kamra.ledger import _currency_places, _money, _round_currency
	places = max(_currency_places(doc.property), 2)
	eps = 0.5 * (10 ** -places)
	step = Decimal(1).scaleb(-places)
	from kamra.folio import settlement_balance
	balance = settlement_balance(doc)
	if balance <= eps:
		frappe.throw(_("This folio has no open balance. Use a refund or "
		               "credit note instead."))
	if exact:
		impact = sum(ln["amount"] * (1 + _money(ln["gst_rate"]) / 100) for ln in lines)
		if impact <= _money(balance):
			return lines
		scale = _money(balance) / impact
		return [{**ln, "amount": ln["amount"] * scale} for ln in lines]
	impact = _discount_tax_inclusive(lines, places)
	if impact <= balance + eps:
		return lines
	# Scale each line's pre-tax amount so the tax-inclusive total fits.
	# Lines share one scale so the mix of GST rates stays proportional.
	scale = balance / impact if impact else 0
	capped = []
	for ln in lines:
		amount = _round_currency(flt(ln["amount"]) * scale, places)
		if amount > 0:
			capped.append({**ln, "amount": amount})
	if not capped or _discount_tax_inclusive(capped, places) <= 0:
		frappe.throw(_("This folio has no open balance. Use a refund or "
		               "credit note instead."))
	# Fix residual rounding so we never exceed the open balance.
	while capped and _discount_tax_inclusive(capped, places) > balance + eps:
		capped[-1]["amount"] = _round_currency(_money(capped[-1]["amount"]) - step, places)
		if capped[-1]["amount"] <= 0:
			capped.pop()
	if not capped:
		frappe.throw(_("This folio has no open balance. Use a refund or "
		               "credit note instead."))
	return capped


def _allocate_discount_minor_units(doc, lines: list[dict], currency: str) -> list[dict]:
	"""Allocate the capped discount across tax rates in whole minor units."""
	from decimal import Decimal
	from kamra.ledger import _currency_places
	from kamra.pricing import round_rate_amount

	digits = _currency_places(doc.property)
	places = max(digits, 2)
	from kamra.folio import settlement_balance
	balance = settlement_balance(doc)
	remainder = Decimal(0)
	amounts = []
	for line in lines:
		share = line["amount"] + remainder
		amount = round_rate_amount(share, 0, currency=currency)
		remainder = share - amount
		amounts.append(amount)

	def with_amounts(amounts):
		return [{**line, "amount": float(amount)} for line, amount in zip(lines, amounts, strict=True)]

	rounded = with_amounts(amounts)
	if _discount_tax_inclusive(rounded, places) > balance:
		# The same minor unit can cost more tax on one row than another.
		# Start with the whole units, then assign remaining units where they fit.
		target = sum(amounts)
		unit = Decimal(1).scaleb(-digits)
		amounts = [round_rate_amount(line["amount"], 0, "Down", currency) for line in lines]
		remaining = target - sum(amounts)
		for i in sorted(range(len(lines)), key=lambda i: (lines[i]["gst_rate"], amounts[i] - lines[i]["amount"])):
			if remaining <= 0:
				break
			if amounts[i] == lines[i]["amount"]:
				continue
			amounts[i] += unit
			if _discount_tax_inclusive(with_amounts(amounts), places) > balance:
				amounts[i] -= unit
			else:
				remaining -= unit
		rounded = with_amounts(amounts)
	return [line for line in rounded if line["amount"] > 0]


def _folio_discount_tariff(doc):
	from kamra.pricing import property_currency, saved_contract_tariff
	home = property_currency(doc.property)
	if not doc.reservation:
		return home, {}
	snapshot = saved_contract_tariff(frappe.get_doc("Reservation", doc.reservation))
	return home, snapshot.get("tariff") or snapshot


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Kamra Agent")
def folio_discount_currency(folio: str):
	from kamra.pricing import posting_fx_rate
	doc = frappe.get_doc("Folio", folio)
	home, tariff = _folio_discount_tariff(doc)
	currency = tariff.get("currency")
	rate = posting_fx_rate(doc.property, currency) if currency and currency != home else None
	return {"home_currency": home, "contract_currency": currency if rate else None}


# One discount can split into multiple allowances by tax rate. All of them
# use the whole discount for approval and carry the same transaction FX.
_discount_department = ContextVar("discount_department", default=None)
_discount_allowance_fx = ContextVar("discount_allowance_fx", default=None)


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def post_discount(folio: str, value: float = 0, kind: str = "Percent",
                  basis: str = "Stay", reason: str = "",
                  reason_code: str | None = None, pin: str | None = None,
                  voucher_code: str | None = None, preview: int = 0,
                  discount_currency: str | None = None, revenue_groups=None, charge_types=None,
                  staff_beneficiary: str | None = None, supervisor: str | None = None,
                  supervisor_pin: str | None = None, idempotency_key: str | None = None):
	"""Give a discount on the room nights already on the bill: a percent, or
	an amount for the whole stay or per room night. A promo code
	(voucher_code, a Discount Voucher) sets the kind and value instead.

	It posts as an allowance, so the property's allowance approval, the
	voucher serial and the allowance report all apply: above the approval
	line the desk only asks and a manager approves. preview=1 returns the
	lines without posting."""
	from kamra.localization import money_text
	from kamra import staff_benefits as staff
	from kamra.credit import _is_agent
	doc = frappe.get_doc("Folio", folio, for_update=not cint(preview))
	if idempotency_key and not cint(preview):
		requests = frappe.db.get_values("Allowance Request", {
			"folio": folio, "requested_by": frappe.session.user, "idempotency_key": idempotency_key,
			"discount_retry_result": ("is", "set"),
		}, ["name", "status", "serial", "amount", "gst_rate", "discount_retry_result"], as_dict=True, for_update=True)
		if requests:
			_pin_guard(folio, pin)
			replay = json.loads(requests[0].discount_retry_result)
			by_name = {r.name: r for r in requests}
			for i, line in enumerate(replay["results"]):
				if request := by_name.get(line.get("request")):
					replay["results"][i] = _allowance_request_result(doc, request)
			replay["pending"] = any(line.get("pending") for line in replay["results"])
			return replay
	groups_scope = staff.scope(revenue_groups, charge_types)
	policy = staff.folio_policy(doc, staff_beneficiary, groups_scope)
	if voucher_code and (policy or groups_scope != ("Room",)):
		staff.refuse()
	if policy and (discount_currency or kind != "Percent"):
		staff.refuse()
	if doc.status == "Closed":
		frappe.throw(_("This folio is settled - give the discount on the guest's "
		               "open folio, or cancel the invoice first."))
	if kind not in ("Percent", "Amount") or basis not in ("Stay", "Night"):
		frappe.throw(_("Pick a percent or an amount, per night or for the stay."))
	label = ""
	source_currency = (discount_currency or "").strip().upper()
	fx_fields, conversion = {}, None
	fx_label = ""
	if (voucher_code or "").strip():
		from kamra.folio import voided_rows
		from kamra.pricing import validate_voucher
		voided = voided_rows(doc)
		nights = sum(1 for c in doc.charges if c.charge_type == "Room"
		             and not c.get("reversal_of") and c.name not in voided)
		v = validate_voucher(doc.property, voucher_code, max(nights, 1))
		if any(v.voucher_code in (c.description or "") for c in doc.charges
		       if c.charge_type == "Allowance") or (
			doc.reservation and frappe.db.get_value(
				"Reservation", doc.reservation, "voucher") == v.name):
			frappe.throw(_("Promo code {0} is already on this stay.").format(v.voucher_code))
		kind = "Percent" if v.discount_type == "Percent" else "Amount"
		value, basis = flt(v.value), "Stay"
		label = _("Promo code {0}").format(v.voucher_code)
		source_currency = (v.get("currency") or "").strip().upper() if kind == "Amount" else ""
	if source_currency:
		from decimal import Decimal, InvalidOperation
		from kamra.pricing import posting_fx_rate, round_rate_amount
		home, tariff = _folio_discount_tariff(doc)
		if kind != "Amount" or (not label and source_currency not in (home, tariff.get("currency"))):
			frappe.throw(_("Enter an amount in the property or stay currency."))
		if source_currency != home:
			try:
				tx_amount = Decimal(str(value))
			except (InvalidOperation, ValueError):
				frappe.throw(_("Enter a discount above zero."))
			if not tx_amount.is_finite() or tx_amount <= 0:
				frappe.throw(_("Enter a discount above zero."))
			tx_amount = round_rate_amount(tx_amount, 0, currency=source_currency)
			rate = posting_fx_rate(doc.property, source_currency)
			if not rate:
				frappe.throw(_("No exchange rate from {0} to {1} is available for the business date.")
				             .format(source_currency, home), frappe.ValidationError)
			fx, fx_date = rate
			value = float(round_rate_amount(tx_amount * fx, 0, currency=home))
			fx_fields = {"contract_currency": source_currency, "contract_fx_rate": float(fx),
			             "contract_fx_date": fx_date}
			conversion = {"home_amount": value, "home_currency": home, "fx_rate": float(fx)}
			fx_label = f"{source_currency} {tx_amount:,f} @ {fx.normalize():,f}"
	from kamra.ledger import _currency_places, _round_currency
	places = max(_currency_places(doc.property), 2)
	exact = bool(fx_fields or policy)
	lines = _discount_lines(doc, kind, value, basis, exact=exact, groups_scope=groups_scope, policy=policy)
	lines = _cap_discount_to_open_balance(doc, lines, exact=exact)
	if exact:
		from kamra.pricing import property_currency
		lines = _allocate_discount_minor_units(doc, lines, property_currency(doc.property))
		if not lines:
			frappe.throw(_("The discount is below the smallest amount that can be posted."))
	total = _round_currency(sum(ln["amount"] for ln in lines), places)
	if policy:
		if not lines:
			staff.refuse()
		staff.check_limit(policy, total)
		label = _("Discount")
	if not label:
		label = (_("Discount {0}%").format(f"{flt(value):g}") if kind == "Percent"
		         else _("Discount {0} per night").format(money_text(doc.property, value))
		         if basis == "Night" else _("Discount"))
	if cint(preview):
		from kamra.folio import allowances_balance_after, settlement_balance
		balance_now = settlement_balance(doc)
		proposed = [{**line, "amount": _allowance_amount(doc, line["amount"], line["gst_rate"])} for line in lines]
		return {"lines": lines, "total": total, "label": label,
		        "balance_now": balance_now, "balance_after": allowances_balance_after(doc, balance_now, proposed),
		        **({"conversion": conversion} if conversion else {})}
	note = (reason or "").strip()
	if not (note or reason_code or (voucher_code or "").strip()):
		frappe.throw(_("A discount needs a reason - it goes on the record."))
	# post_allowance puts the reason code's text in front of this
	text = f"{label}: {note}" if note else label
	if fx_label:
		heading = label if voucher_code else _("Discount")
		details = note or (_allowance_reason(reason_code, "") if reason_code else "")
		text = _("{0}: {1} ({2})").format(heading, fx_label, details) if details else f"{heading}: {fx_label}"
	agent = _is_agent()
	scoped = bool(policy or groups_scope != ("Room",))
	pending = agent or (scoped and not _may_approve_allowance(doc.property))
	verified_supervisor = None
	if policy and not agent and staff.employee(staff_beneficiary).user_id == frappe.session.user:
		from kamra.authz import verify_supervisor
		if not supervisor or supervisor.casefold() == frappe.session.user.casefold():
			staff.refuse()
		staff.require_staff_supervisor(supervisor)
		verified_supervisor = verify_supervisor(doc.property, supervisor, supervisor_pin, roles=("Hotel Admin", "Finance"),
		                  requester=frappe.session.user, amount=total, reference_doctype="Folio",
		                  reference_name=folio)
	token = _discount_allowance_fx.set((doc.property, folio, total, fx_fields) if fx_fields or scoped else None)
	try:
		results = []
		for ln in lines:
			fields = {}
			if scoped:
				fields = {"staff_beneficiary": staff_beneficiary, "discount_group": ln["discount_group"],
				          "transaction_code": ln["transaction_code"]}
			context = _discount_department.set((fields, pending, verified_supervisor))
			try:
				result = post_allowance(folio, ln["amount"], reason=text, gst_rate=ln["gst_rate"],
				                        pin=pin, reason_code=reason_code)
			finally:
				_discount_department.reset(context)
			results.append(result)
	finally:
		_discount_allowance_fx.reset(token)
	if (voucher_code or "").strip():
		from kamra.pricing import consume_voucher_use
		consume_voucher_use(v.name)
	response = {"ok": True, "folio": folio, "total": total,
	            "pending": any(r.get("pending") for r in results), "results": results}
	if idempotency_key:
		# A discount may split across tax groups with different approval outcomes.
		# Bind all their requests to this submission before releasing the folio lock.
		replay = {"idempotency_key": idempotency_key, "discount_retry_result": json.dumps(response)}
		for result in results:
			request = result.get("request") or {"serial": result["serial"]}
			frappe.db.set_value("Allowance Request", request, replay, update_modified=False)
	return response


_ALLOWANCE_APPROVERS = {
	"Hotel Admin": ("Hotel Admin",),
	"Hotel Admin or Finance": ("Hotel Admin", "Finance"),
}


def _allowance_approver_roles(prop: str) -> tuple:
	"""Roles that approve an allowance here. With the setting Off, only a
	supervisor reason code asks, and the usual supervisor roles decide."""
	from kamra.settings import get_setting
	return _ALLOWANCE_APPROVERS.get(get_setting(prop, "allowance_approval"),
	                                ("Hotel Admin", "Finance"))


def _may_approve_allowance(prop: str, user: str | None = None) -> bool:
	user = user or frappe.session.user
	return user == "Administrator" or bool(
		set(_allowance_approver_roles(prop) + ("System Manager",))
		& set(frappe.get_roles(user)))


def _allowance_needs_approval(prop: str, amount: float,
                              reason_code: str | None, *, creates_credit: bool = False) -> bool:
	from kamra.settings import get_setting
	if creates_credit:
		return True
	if reason_code and frappe.db.get_value("Reason Code", reason_code,
	                                       "requires_supervisor"):
		return True
	if get_setting(prop, "allowance_approval") not in _ALLOWANCE_APPROVERS:
		return False
	discount = _discount_allowance_fx.get()
	if discount and discount[0] == prop:
		amount = discount[2]
	return amount > flt(get_setting(prop, "allowance_approval_above"))


def _allowance_reason(reason_code: str | None, reason: str) -> str:
	"""The text that goes on the bill and the record: the reason code's
	description (an Adjust code), then the desk's note."""
	note = (reason or "").strip()
	if reason_code:
		from kamra.ledger import ensure_default_reason_codes
		ensure_default_reason_codes()
		row = frappe.db.get_value("Reason Code", reason_code,
		                          ["category", "description", "disabled"],
		                          as_dict=True)
		if not row or row.disabled:
			frappe.throw(_("That reason code is not in use."))
		if row.category != "Adjust":
			frappe.throw(_("Pick an Adjust reason code for an allowance."))
		return f"{row.description}: {note}" if note else row.description
	if not note:
		frappe.throw(_("An allowance needs a reason - it goes on the record."))
	return note


def _allowance_serial(prop: str) -> str:
	"""The next voucher number: ALW-<property short code>-<YY>-#####, one
	series per short code, taken only when an allowance posts. A changed
	short code starts a new series; the old one is never reused."""
	from frappe.model.naming import make_autoname
	from kamra.kamra.doctype.property.property import default_short_code
	code = (frappe.db.get_value("Property", prop, "short_code")
	        or default_short_code(prop, exclude=prop))
	return make_autoname(f"ALW-{code}-.YY.-.#####")


def _post_allowance(folio: str, amount: float, text: str, gst_rate,
                    approver: str | None = None,
                    requested_by: str | None = None, req=None,
                    reason_code: str | None = None) -> str:
	"""The one allowance writer behind the desk, approvals and agents.
	Every allowance that posts gets a voucher serial, kept on the bill line
	and on its Allowance Request: the approved request (`req`, the caller
	saves it), or an Approved one written here for an allowance that
	posted straight away. Returns the serial."""
	prop = frappe.db.get_value("Folio", folio, "property")
	department, _, _signatory = _discount_department.get() or ({}, False, None)
	if req and req.get("discount_group"):
		department = {k: req.get(k) for k in ("staff_beneficiary", "discount_group", "transaction_code")}
	if req and req.get("staff_beneficiary"):
		from kamra import staff_benefits as staff
		bill = frappe.get_doc("Folio", folio, for_update=True)
		policy = staff.folio_policy(bill, req.staff_beneficiary, [req.discount_group])
		staff.check_limit(policy, amount)
		if approver and staff.employee(req.staff_beneficiary).user_id == approver:
			staff.refuse()
		current = _discount_lines(bill, "Percent", 0, "Stay", exact=True, groups_scope=(req.discount_group,),
		                          policy=policy, approving_request=req.name)
		from kamra.pricing import property_currency
		current = _allocate_discount_minor_units(bill, _cap_discount_to_open_balance(bill, current, exact=True),
		                                         property_currency(prop))
		if not any(ln["gst_rate"] == flt(gst_rate) and amount <= ln["amount"]
		           and ln["transaction_code"] == req.transaction_code for ln in current):
			staff.refuse()
	serial = _allowance_serial(prop)
	from kamra.folio import post_allowance as _allow
	fx_fields = {}
	discount = _discount_allowance_fx.get()
	if req and req.get("contract_currency"):
		fx_fields = {key: req.get(key) for key in ("contract_currency", "contract_fx_rate", "contract_fx_date")}
	elif discount and discount[1] == folio:
		fx_fields = discount[3]
	_allow(folio, amount, text, flt(gst_rate), approver=approver,
	       requested_by=requested_by, serial=serial,
	       approved_credit=bool(approver and approver != (requested_by or frappe.session.user)),
	       **({"transaction_code": department["transaction_code"]} if department else {}), **fx_fields)
	if req is None:
		now = now_datetime()
		req = frappe.get_doc({
			"doctype": "Allowance Request", "property": prop, "folio": folio,
			"reservation": frappe.db.get_value("Folio", folio, "reservation"),
			"amount": amount, "gst_rate": flt(gst_rate),
			"reason_code": reason_code or None, "reason": text,
			"status": "Approved", "requested_by": frappe.session.user,
			"requested_on": now, "channel": agent_channel() or "Desk",
			"decided_by": approver, "decided_on": now if approver else None,
			"serial": serial, **department, **fx_fields})
		req.flags.kamra_discount_source = bool(department)
		req.flags.kamra_decision = True
		req.flags.kamra_fx_discount_source = bool(fx_fields)
		req.insert(ignore_permissions=True)
	else:
		req.serial = serial
	from kamra.webhooks import emit_discount_applied
	emit_discount_applied(folio, amount, gst_rate, text, serial, approver, req.name)
	from kamra.savings import log_action
	from kamra.localization import money_text
	log_action("allowance", "Folio", folio,
	           rationale=f"Allowance {serial} {money_text(prop, amount)}: {text}",
	           approver=approver)
	return serial


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Hotel Admin")
def decide_allowance(allowance_request: str, approve: int = 1,
                     note: str = "", pin: str | None = None,
                     supervisor: str | None = None,
                     supervisor_pin: str | None = None):
	"""Approve or reject a pending allowance. When an active Workflow exists on
	Allowance Request, the workflow engine applies its approval rules (refusing self-approval,
	Administrator, or DoA role mismatch). Approving posts it on the folio;
	a rejection needs a note and is kept with who and why. AI agents never
	decide."""
	from kamra.authz import (
		_check_user_pin,
		_scrub_pin_from_form_dict,
		act_as,
		doa_floor_bridge_active,
		verify_supervisor,
	)
	from kamra import approval_policy
	from kamra.localization import money_text
	if approval_policy.is_agent_origin():
		frappe.throw(_("An allowance decision needs a manager at the hotel screen."), frappe.PermissionError)
	# Match posting and replay: lock the parent folio before its request.
	folio = frappe.db.get_value("Allowance Request", allowance_request, "folio")
	if not folio:
		raise frappe.DoesNotExistError(allowance_request)
	frappe.get_doc("Folio", folio, for_update=True)
	req = frappe.get_doc("Allowance Request", allowance_request, for_update=True)
	if req.folio != folio:
		raise frappe.TimestampMismatchError(allowance_request)
	if req.status != "Pending":
		frappe.throw(_("This allowance was already {0}.").format(
			_(req.status).lower()))

	def complete_open_actions(decided_by: str) -> None:
		# Frappe's transition hook completes at most one matching action.
		if frappe.db.table_exists("Workflow Action"):
			frappe.db.set_value(
				"Workflow Action",
				{"reference_doctype": "Allowance Request", "reference_name": req.name, "status": "Open"},
				{"status": "Completed", "completed_by": decided_by},
			)

	approver = (supervisor or "").strip() or frappe.session.user
	has_workflow = bool(
		frappe.db.exists("Workflow", {"document_type": "Allowance Request", "is_active": 1})
	)
	doa_active = doa_floor_bridge_active()
	requesters = {
		str(u).strip().casefold()
		for u in (req.get("requested_by"), req.get("owner"))
		if u and str(u).strip()
	}

	if has_workflow or doa_active:
		if not approver or approver.casefold() in ("administrator", "guest"):
			frappe.throw(
				_("[HSP-DOA-ROLE] Allowance decisions require a named active user."),
				frappe.PermissionError,
			)
		if approver.casefold() in requesters:
			frappe.throw(
				_("[HSP-DOA-SELF] You cannot approve or reject your own allowance request."),
				frappe.PermissionError,
			)
	elif cint(approve) and approver.casefold() in requesters:
		frappe.throw(_("You asked for this allowance; another manager approves it."),
		             frappe.PermissionError)

	note = (note or "").strip()
	if not cint(approve) and not note:
		frappe.throw(_("Say why the allowance is rejected - it goes on the record."))
	if cint(approve) and frappe.db.get_value("Folio", req.folio, "status") == "Closed":
		frappe.throw(_("This folio is settled now. Reject this request and "
		               "pass the allowance on the guest's open folio."))

	g = approval_policy.gate(req.property, "manager_resign", legacy_required=bool(cint(approve)) and not has_workflow,
	                         amount_home=flt(req.amount))
	if has_workflow:
		try:
			if supervisor:
				approver = verify_supervisor(
					req.property,
					supervisor,
					supervisor_pin,
					roles=_allowance_approver_roles(req.property),
					requester=(req.requested_by, frappe.session.user),
					document_owner=req.get("owner"),
					amount=flt(req.amount),
					reference_doctype="Allowance Request",
					reference_name=req.name,
					reason=req.reason,
				)
			elif pin or supervisor_pin:
				_check_user_pin(approver, pin or supervisor_pin, req.property)
		finally:
			_scrub_pin_from_form_dict()

		from frappe.model.workflow import apply_workflow

		action = "Approve" if cint(approve) else "Reject"
		req.flags.kamra_decision = True
		if supervisor and approver.casefold() != str(frappe.session.user or "").casefold():
			with act_as(approver):
				apply_workflow(req, action)
		else:
			apply_workflow(req, action)

		decided_by = req.get("decided_by") or approver
		if cint(approve):
			if not req.get("serial"):
				_post_allowance(req.folio, flt(req.amount), req.reason, req.gst_rate,
				                decided_by, requested_by=req.requested_by, req=req)
			frappe.db.set_value(
				"Allowance Request",
				req.name,
				{"serial": req.serial, "decision_note": note},
				update_modified=False,
			)
		else:
			frappe.db.set_value(
				"Allowance Request",
				req.name,
				"decision_note",
				note,
				update_modified=False,
			)
			from kamra.savings import log_action
			log_action("allowance_rejected", "Folio", req.folio, req.property,
			           rationale=f"Rejected {money_text(req.property, req.amount)} "
			                     f"({req.reason}) asked by {req.requested_by}: {note}",
			           approver=decided_by, approval_status="Rejected")
		req.decision_note = note
		complete_open_actions(decided_by)
		from kamra.webhooks import emit_approval
		emit_approval("approval.decided", req)
		return {"ok": True, "request": req.name, "status": req.status,
		        "decided_by": decided_by, "serial": req.serial}

	if not _may_approve_allowance(req.property, approver):
		frappe.throw(_("{0} can't approve allowances here. It needs: {1}.").format(
			approver, ", ".join(_(r) for r in _allowance_approver_roles(req.property))),
			frappe.PermissionError)
	if supervisor:
		approver = verify_supervisor(
			req.property,
			approver,
			supervisor_pin,
			roles=_allowance_approver_roles(req.property),
			requester=(req.requested_by, frappe.session.user),
			document_owner=req.get("owner"),
			amount=flt(req.amount),
			reference_doctype="Allowance Request",
			reference_name=req.name,
			reason=req.reason,
		)
	elif cint(approve) and (g.required or pin or supervisor_pin):
		# an approval is signed with the manager's own PIN every time, even
		# when they are the one signed in and the property's cashier PIN is off
		if doa_active and approver.casefold() == str(frappe.session.user or "").casefold():
			try:
				_check_user_pin(approver, pin or supervisor_pin, req.property)
			finally:
				_scrub_pin_from_form_dict()
		else:
			verify_supervisor(req.property, approver, pin or supervisor_pin)
	elif not cint(approve):
		_pin_guard(req.folio, pin)
	if g.waived and not (supervisor or pin or supervisor_pin):
		approval_policy.record_waiver(g, property=req.property, action="decide_allowance",
			reference_doctype="Allowance Request", reference_name=req.name, reason_code=req.reason_code,
			reason=note or req.reason, amount=req.amount, after={"approver": approver})
	if cint(approve):
		_post_allowance(req.folio, flt(req.amount), req.reason, req.gst_rate,
		                approver, requested_by=req.requested_by, req=req)
		req.status = "Approved"
	else:
		req.status = "Rejected"
		from kamra.savings import log_action
		log_action("allowance_rejected", "Folio", req.folio, req.property,
		           rationale=f"Rejected {money_text(req.property, req.amount)} "
		                     f"({req.reason}) asked by {req.requested_by}: {note}",
		           approver=approver, approval_status="Rejected")
	req.decided_by = approver
	req.decided_on = now_datetime()
	req.decision_note = note
	req.flags.kamra_decision = True
	req.save(ignore_permissions=True)
	complete_open_actions(approver)
	from kamra.webhooks import emit_approval
	emit_approval("approval.decided", req)
	return {"ok": True, "request": req.name, "status": req.status,
	        "decided_by": approver, "serial": req.serial}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin", "Kamra Agent", "Accounts Manager", "Accounts User")
def allowance_requests(property: str, status: str = "Pending",
                       folio: str | None = None):
	"""Allowances waiting for a manager (or decided ones, by status), with
	the stay they are for. can_decide says if the caller may approve;
	each row says if the caller may decide it (never their own request) and
	if decide_allowance will ask for their PIN to approve it.
	require_cashier_pin says if a rejection takes the PIN where no workflow
	decides."""
	assert_property_access(property)
	from kamra import approval_policy
	from kamra.authz import ADMIN, doa_floor_bridge_active, floor_override_max_amount
	from kamra.refunds import approvals
	refunds = approvals(property, folio) if status == "Pending" else []
	has_workflow = bool(
		frappe.db.exists("Workflow", {"document_type": "Allowance Request", "is_active": 1})
	)
	if not set(frappe.get_roles()).intersection({*ADMIN, "Finance", "Front Desk", "Kamra Agent"}):
		return {"requests": [], "refunds": refunds, "can_decide": False, "has_workflow": has_workflow}
	# the same tests decide_allowance applies
	current_user = str(frappe.session.user or "").strip()
	named_user = bool(current_user and current_user.casefold() not in ("administrator", "guest"))
	can_decide = (
		not approval_policy.is_agent_origin()
		and _may_approve_allowance(property)
		and (named_user or not (has_workflow or doa_floor_bridge_active()))
	)
	# the PIN guard on a rejection lets Administrator through
	require_cashier_pin = current_user != "Administrator" and bool(
		frappe.db.get_value("Property", property, "require_cashier_pin"))
	filters = {"property": property}
	if status:
		filters["status"] = status
	if folio:
		filters["folio"] = folio
	rows = frappe.get_all(
		"Allowance Request", filters=filters,
		fields=["name", "serial", "folio", "reservation", "amount", "gst_rate",
		        "reason_code", "reason", "status", "requested_by", "owner",
		        "requested_on", "channel", "decided_by", "decided_on",
		        "decision_note"],
		order_by="requested_on desc", limit_page_length=200)
	stays = {r.name: r for r in frappe.get_all(
		"Reservation",
		filters={"name": ["in", list({r.reservation for r in rows if r.reservation}) or [""]]},
		fields=["name", "guest_name", "room"])}
	folios = {f.name: f for f in frappe.get_all(
		"Folio", filters={"name": ["in", list({r.folio for r in rows}) or [""]]},
		fields=["name", "status", "bill_to_name"])}
	people = {u.name: u for u in frappe.get_all(
		"User", filters={"name": ["in", list({r.decided_by for r in rows if r.decided_by}) or [""]]},
		fields=["name", "full_name", "kamra_job_title"])}
	for r in rows:
		s = stays.get(r.reservation) or {}
		f = folios.get(r.folio) or {}
		u = people.get(r.decided_by) or {}
		r.update(guest_name=s.get("guest_name"), room=s.get("room"),
		         folio_status=f.get("status"),
		         bill_to_name=f.get("bill_to_name"),
		         decided_by_name=u.get("full_name"),
		         decided_by_title=u.get("kamra_job_title"))
		requesters = {str(who).strip().casefold() for who in (r.requested_by, r.owner) if who}
		pending = r.status == "Pending"
		self_requested = current_user.casefold() in requesters
		g = approval_policy.gate(property, "manager_resign", legacy_required=not has_workflow,
		                         amount_home=flt(r.amount)) if pending else None
		r.update(has_workflow=has_workflow, self_requested=self_requested,
		         pin_required=bool(g and g.required), pin_reason=g.reason if g else None,
		         can_decide_row=can_decide and pending and not self_requested)
	return {"requests": rows, "refunds": refunds, "can_decide": can_decide,
	        "has_workflow": has_workflow,
	        "require_cashier_pin": require_cashier_pin,
	        "floor_override_max_amount": floor_override_max_amount(property)}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin")
def allowance_voucher(allowance_request: str):
	"""The printable allowance voucher for a posted allowance, by request
	name or serial: who asked, the manager who approved it, if their PIN was
	checked, and what it took off the bill. Rejected or waiting requests have
	none."""
	name = frappe.db.get_value("Allowance Request",
	                           {"serial": allowance_request}) or allowance_request
	if not frappe.db.exists("Allowance Request", name):
		frappe.throw(_("No such allowance."), frappe.DoesNotExistError)
	req = frappe.get_doc("Allowance Request", name)
	assert_property_access(req.property)
	if req.status != "Approved" or not req.serial:
		frappe.throw(_("Only a posted allowance has a voucher."))
	prop = frappe.get_doc("Property", req.property)
	stay = frappe.db.get_value("Reservation", req.reservation,
	                           ["guest_name", "room"], as_dict=True) or {}
	line = frappe.db.get_value(
		"Folio Charge", {"parent": req.folio, "allowance_serial": req.serial},
		["amount", "gst_amount", "total"], as_dict=True) or {}
	from frappe.utils import get_fullname
	approver_roles = frappe.get_roles(req.decided_by) if req.decided_by else []
	role = next((r for r in _allowance_approver_roles(req.property)
	             + ("System Manager",) if r in approver_roles), None)
	title = (frappe.db.get_value("User", req.decided_by, "kamra_job_title")
	         if req.decided_by else None)
	# No field keeps how it was approved, so the voucher claims a PIN only when
	# nothing on record shows an approval without one: a workflow decision, or
	# a policy waiver (on the folio when managers post their own).
	this_request = {"reference_doctype": "Allowance Request", "reference_name": req.name}
	waiver = {"action_type": "approval_waived_by_policy"}
	without_pin = (
		frappe.db.exists("Workflow Action", this_request)
		or frappe.db.exists("Comment", {**this_request, "comment_type": "Workflow"})
		or frappe.db.exists("Agent Action Log", {**this_request, **waiver})
		or (req.decided_by == req.requested_by and frappe.db.exists("Agent Action Log", {
			"reference_doctype": "Folio", "reference_name": req.folio, "approver": req.decided_by, **waiver}))
	)
	return {
		"property": {
			"property_name": prop.property_name,
			"address": ", ".join(p for p in (prop.address_line, prop.city,
			                                 prop.state, prop.pincode) if p),
			"phone": prop.phone,
		},
		"name": req.name, "serial": req.serial,
		"posted_on": str(req.decided_on or req.modified),
		"folio": req.folio,
		"bill_to_name": frappe.db.get_value("Folio", req.folio, "bill_to_name"),
		"reservation": req.reservation,
		"guest_name": stay.get("guest_name"),
		"room": frappe.db.get_value("Room", stay.get("room"), "room_number")
		if stay.get("room") else None,
		"amount": flt(req.amount), "gst_rate": flt(req.gst_rate),
		"tax": abs(flt(line.get("gst_amount"))),
		"total": abs(flt(line.get("total"))) or flt(req.amount),
		"reason_code": req.reason_code, "reason": req.reason,
		"requested_by": req.requested_by,
		"requested_by_name": get_fullname(req.requested_by),
		"requested_on": str(req.requested_on or ""),
		"channel": req.channel,
		"approved_by": req.decided_by,
		"approved_by_name": get_fullname(req.decided_by) if req.decided_by else None,
		"approved_by_role": role,
		# the staff job title from Staff & access, or the role when unset
		"approved_by_title": title or role,
		"approved_with_pin": bool(req.decided_by and not without_pin),
		"approved_on": str(req.decided_on or ""),
	}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin")
def allowance_approvers(property: str):
	"""Managers who can approve an allowance on the spot here (role from
	the property setting, cashier PIN set). Names only."""
	assert_property_access(property)
	from kamra.authz import supervisors_for
	return supervisors_for(property, _allowance_approver_roles(property))


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def part_settle_folio(folio: str, pin: str | None = None):
	"""Interim invoice mid-stay: freeze the paid folio, open a fresh one."""
	_pin_guard(folio, pin)
	from kamra.folio import part_settle as _settle
	return _settle(folio)


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Finance", "Front Desk", "Kamra Agent")
def cancel_invoice(folio: str, reason: str, pin: str | None = None):
	"""Void an invoice into the register and reopen the folio for correction.
	An invoice the ERPNext bridge issued goes to the bridge's credit and
	re-bill instead; the folio is not reopened here."""
	_pin_guard(folio, pin)
	from kamra.folio import bridge_invoice, cancel_invoice as _cancel, route_to_credit_and_rebill
	doc = frappe.get_doc("Folio", folio)
	if bridge_invoice(doc):
		# the whole invoice credited and re-billed: the same roles as a credit
		# note, the same checks and the same record as a cancellation here
		from kamra.authz import require_invoice_correction_role
		require_invoice_correction_role()
		if doc.status != "Closed":
			frappe.throw(_("Only a settled folio with an invoice can be cancelled."))
		if doc.folio_type == "Account":
			frappe.throw(_("An account invoice can't be cancelled - issue a credit "
			               "note against it instead."))
		if not (reason or "").strip():
			frappe.throw(_("A cancellation needs a reason - it goes on the record."))
		out = route_to_credit_and_rebill(doc, reason.strip())
		from kamra.savings import log_action
		log_action("cancel_invoice", "Folio", folio,
		           rationale=f"Invoice {bridge_invoice(doc)} sent for credit and re-bill: {reason}")
		return out
	out = _cancel(folio, reason)
	from kamra.savings import log_action
	log_action("cancel_invoice", "Folio", folio,
	           rationale=f"Invoice {out['cancelled']} cancelled: {reason}")
	return out


def _si_matches_folio_scope(si, prop, prop_currency: str | None) -> bool:
	"""Verify an accounting Sales Invoice belongs to the folio's own Company,
	currency, and is a regular (non-return) invoice."""
	if cint(si.get("is_return")):
		return False
	prop_company = prop.get("company") if prop else None
	si_company = si.get("company")
	si_meta = getattr(si, "meta", None)
	if prop_company or si_company or (si_meta and si_meta.has_field("company")):
		if not prop_company or si_company != prop_company:
			return False
	si_currency = si.get("currency")
	if prop_currency:
		if si_currency:
			if si_currency != prop_currency:
				return False
		elif si_meta and si_meta.has_field("currency"):
			return False
	return True


def _invoice_customer(doc, prop):
	from kamra.payment_transfers import window_payer

	stay_company = group_company = None
	if not doc.get("payee_company") and doc.get("payee_type") in (None, "", "Company"):
		if doc.get("folio_type") == "Company" and doc.get("reservation"):
			stay_company = frappe.db.get_value("Reservation", doc.reservation, "company")
		elif doc.get("folio_type") == "Group" and doc.get("group_booking"):
			group_company = frappe.db.get_value("Group Booking", doc.group_booking, "company")
	payee, company = window_payer(doc, stay_company, group_company)
	if payee == "Company" and company and frappe.get_meta("Corporate Account").has_field("customer"):
		customer = frappe.db.get_value("Corporate Account", company, "customer")
		if customer:
			return customer
	if doc.get("customer"):
		return doc.get("customer")
	if doc.get("guest") and frappe.get_meta("Guest").has_field("customer"):
		customer = frappe.db.get_value("Guest", doc.guest, "customer")
		if customer:
			return customer
	if prop and prop.get("walk_in_customer"):
		return prop.get("walk_in_customer")
	if doc.get("reservation") and frappe.db.exists("DocType", "Customer"):
		guest_name = frappe.db.get_value("Reservation", doc.reservation, "guest_name")
		if guest_name:
			return frappe.db.get_value("Customer", {"customer_name": guest_name}, "name")
	return None


def _resolve_accounting_invoice(doc, prop=None, prop_currency: str | None = None, *,
                               candidate=None, for_update=False, saved_revision=False):
	"""Resolve the active submitted accounting Sales Invoice for a bridged folio.

	Enforces native Sales Invoice read permission (role, doc-level, and User
	Permissions), Company/currency isolation, explicit bridge folio linkage
	(`kamra_ref == doc.name`), and follows `kamra_rebill_of` when a linked
	invoice was cancelled or credited and replaced. A saved revision stops at
	the named invoice once its own ancestry has been verified. Never imports accounting
	internals. Returns `(current_si, source_si, state)` where `state` is one of
	`"none"`, `"submitted"`, `"cancelled"`, `"not_final"`, `"wrong_customer"`, or `"unavailable"`.
	"""
	si_name = candidate or doc.get("sales_invoice")
	if not si_name:
		return None, None, "none"
	try:
		if not frappe.db.exists("DocType", "Sales Invoice"):
			return None, None, "unavailable"
		if not frappe.has_permission("Sales Invoice", ptype="read"):
			return None, None, "unavailable"
		lock = {"for_update": True} if for_update else {}
		si = frappe.get_doc("Sales Invoice", si_name, **lock)
	except Exception as exc:
		if for_update and _is_snapshot_conflict(exc):
			raise
		return None, None, "unavailable"
	if not frappe.has_permission("Sales Invoice", ptype="read", doc=si):
		return None, None, "unavailable"
	if not _si_matches_folio_scope(si, prop, prop_currency):
		return None, None, "unavailable"
	customer = _invoice_customer(doc, prop)
	if (si.get("customer") or None) != (customer or None):
		return None, None, "wrong_customer"
	if si.docstatus == 0:
		return None, None, "not_final"

	from kamra.folio import _active_folio_invoices, _readable_invoice_names

	# Document-backed readers may supply bridge fields without SQL metadata.
	# Both readers use the same ownership, descendant selection and depth rules.
	def fetch_documents(field, names):
		rows = []
		for name in names:
			candidates = [name] if field == "name" else frappe.get_all(
				"Sales Invoice", filters={field: name, "is_return": 0, "docstatus": ("in", [1, 2])},
				pluck="name", order_by="docstatus asc, creation desc, name asc",
			)
			for candidate in candidates:
				row = si if candidate == si.name else frappe.get_doc("Sales Invoice", candidate, **lock)
				if (row.get(field) == name and row.docstatus in (1, 2) and not row.get("is_return")
				        and (row.get("customer") or None) == (customer or None)
				        and _si_matches_folio_scope(row, prop, prop_currency)):
					rows.append(row)
		return rows

	try:
		try:
			indexed = frappe.db.has_column("Sales Invoice", "kamra_ref")
		except (frappe.DoesNotExistError, frappe.db.TableMissingError):
			indexed = False
		scope = {"company": prop.get("company") if prop else None, "currency": prop_currency}
		if indexed and not all(scope.values()):
			return None, None, "unavailable"
		if customer or (indexed and frappe.db.has_column("Sales Invoice", "customer")):
			scope["customer"] = customer or ["is", "not set"]
		active, paths = _active_folio_invoices(
			{doc.name: si.name}, scope, ["name"], fetch=None if indexed else fetch_documents, for_update=for_update,
			saved_revision=saved_revision,
		)
		if doc.name not in active:
			if doc.name in paths and si.docstatus == 2 and si.get("kamra_ref") == doc.name:
				return None, None, "cancelled"
			return None, None, "not_final" if doc.name in paths else "unavailable"
		path = paths[doc.name]
		if not _readable_invoice_names(path, filter_list=indexed, for_update=for_update).issuperset(path):
			return None, None, "unavailable"
		current = active[doc.name].name
		return (si if current == si.name else frappe.get_doc("Sales Invoice", current, **lock),
		        si if path[0] == si.name else frappe.get_doc("Sales Invoice", path[0], **lock),
		        "cancelled" if saved_revision and si.docstatus == 2 else "submitted")
	except (frappe.DoesNotExistError, frappe.PermissionError, frappe.db.TableMissingError):
		return None, None, "unavailable"


def _load_accounting_invoice(doc, prop=None, prop_currency: str | None = None):
	"""Read the active submitted accounting Sales Invoice for a bridged folio.
	Returns None if missing, unpermitted, draft, cancelled (without a submitted
	rebill), or outside the folio's Company/currency/link scope."""
	si, _source_si, _state = _resolve_accounting_invoice(doc, prop=prop, prop_currency=prop_currency)
	return si


def _resolve_billing_invoice(doc, prop, currency, reader_invoice, *, for_update=False):
	"""Resolve the stored invoice first, then verify a distinct fiscal reader candidate."""
	resolved = _resolve_accounting_invoice(doc, prop=prop, prop_currency=currency, for_update=for_update)
	if resolved[0] is None and reader_invoice and reader_invoice != doc.get("sales_invoice"):
		fallback = _resolve_accounting_invoice(doc, prop=prop, prop_currency=currency, candidate=reader_invoice, for_update=for_update)
		if fallback[0] is not None or resolved[2] == "none" or fallback[2] == "wrong_customer":
			return fallback
	return resolved


def _readable_invoice_returns(si, folio, *, for_update=False, require_complete=False):
	"""Read submitted returns belonging to the verified invoice and its payer."""
	def unavailable():
		if require_complete:
			frappe.throw(_("The folio balance could not be verified."))
		return []

	if not frappe.has_permission("Sales Invoice", ptype="read"):
		return unavailable()
	filters = {"return_against": si.name, "is_return": 1, "docstatus": 1}
	try:
		if for_update:
			names = [r.name for r in frappe.db.get_values("Sales Invoice", filters, "name", for_update=True, as_dict=True)]
		else:
			names = frappe.get_all("Sales Invoice", filters=filters, pluck="name")
		if names and (require_complete or (getattr(si, "meta", None) and si.meta.has_field("kamra_ref"))):
			from kamra.folio import _readable_invoice_names
			visible = _readable_invoice_names(names, for_update=for_update)
		else:
			visible = names
	except Exception as exc:
		if for_update and _is_snapshot_conflict(exc):
			raise
		return unavailable()
	if require_complete and set(names) != set(visible):
		return unavailable()
	returns = []
	lock = {"for_update": True} if for_update else {}
	for ret_name in visible or []:
		try:
			ret = frappe.get_doc("Sales Invoice", ret_name, **lock)
		except Exception as exc:
			if for_update and _is_snapshot_conflict(exc):
				raise
			unavailable()
			continue
		if not frappe.has_permission("Sales Invoice", ptype="read", doc=ret):
			unavailable()
			continue
		if int(ret.get("docstatus") or 0) != 1 or not cint(ret.get("is_return")):
			continue
		if ret.get("return_against") != si.name or ret.get("kamra_ref") not in (None, "", folio):
			continue
		if si.get("company") and ret.get("company") != si.get("company"):
			continue
		if si.get("currency") and ret.get("currency") != si.get("currency"):
			continue
		if (ret.get("customer") or None) == (si.get("customer") or None):
			returns.append(ret)
	return returns


def _clean_accounting_tax_label(tx, rate: float, fallback: str) -> str:
	import re

	raw = (tx.get("description") or "").strip()
	if not raw:
		raw = (tx.get("account_head") or "").strip()
		if " - " in raw:
			raw = raw.rsplit(" - ", 1)[0].strip()
	label = raw
	if rate:
		for fmt_rate in (f"{rate:g}", f"{rate:.2f}"):
			label = re.sub(
				rf"\s*(?:@\s*)?\(?{re.escape(fmt_rate)}\s*%\)?$",
				"", label,
			).strip()
	return label or fallback


def _parse_item_wise_tax(raw) -> dict:
	if isinstance(raw, dict):
		return raw
	if not raw or not isinstance(raw, str):
		return {}
	try:
		parsed = json.loads(raw)
		return parsed if isinstance(parsed, dict) else {}
	except ValueError:
		return {}


def _provisional_tax_note(doc, prop, lines, voided, label):
	if doc.get("invoice_number") or flt(prop.get("gst_rate_low")) or flt(prop.get("gst_rate_high")):
		return None
	if any(flt(row.get("gst_rate")) or flt(row.get("gst_amount")) for row in lines if row["row"] not in voided):
		return None
	dt = "Sales Taxes and Charges Template"
	template = None
	if prop.get("company") and frappe.db.exists("DocType", dt):
		template = frappe.db.get_value(dt, {"company": prop.company, "is_default": 1, "disabled": 0}, "name")
	if template and frappe.has_permission(dt, "read", doc=template):
		rows = frappe.get_doc(dt, template).get("taxes") or []
		# A sum of independent percentages of net total is meaningful. Fixed
		# amounts, compounded taxes and mixed inclusive/exclusive rows are not.
		inclusive = {cint(row.get("included_in_print_rate")) for row in rows}
		if len(inclusive) == 1 and all(row.get("charge_type") == "On Net Total" and flt(row.get("rate")) > 0
		                               and row.get("add_deduct_tax") != "Deduct" for row in rows):
			rate = f"{sum(flt(row.get('rate')) for row in rows):g}"
			if 1 in inclusive:
				return _("Rates include estimated {0} ({1}%). Final tax breakdown is issued on the accounting tax invoice at settlement.").format(label, rate)
			return _("Estimated {0} ({1}%) is calculated on the accounting tax invoice at settlement.").format(label, rate)
	if cint(prop.get("rates_include_tax")):
		return _("Tax-inclusive rates. Final {0} breakdown is issued on the tax invoice at settlement.").format(label)
	if template:
		return _("Tax is calculated on the accounting tax invoice at settlement.")
	return None


def _apply_accounting_invoice_taxes(doc, prop, prop_currency: str | None, folio_dict: dict,
                                    lines: list[dict], pairs: set[str], split: list,
                                    default_tax_label: str, *, resolved=None) -> dict:
	"""When a closed bridged folio carries a linked accounting Sales Invoice,
	replace the 0% folio tax lines and summary with the accounting invoice's
	own tax breakdown (single source of truth). If the accounting invoice
	cannot be read, report tax_source='accounting_unavailable' and emit no
	fake 0% summary rows."""
	si, source_si, state = resolved or _resolve_accounting_invoice(doc, prop=prop, prop_currency=prop_currency)
	if state == "none":
		note = _provisional_tax_note(doc, prop, lines, pairs, default_tax_label)
		return {
			"tax_source": "accounting_deferred" if note else "folio",
			"tax_summary": [] if note else None, "gst_summary": [] if note else None,
			"accounting_tax_note": note, "by_head": None,
			"si": None, "state": "none", "erp_credited": 0.0,
			"outlet_transfers_total": 0.0,
			"outlet_transfers_vat_included": False,
		}

	if si is None:
		return {
			"tax_source": "accounting_unavailable",
			"tax_summary": [],
			"gst_summary": [],
			"accounting_tax_note": _("Tax as per the accounting invoice"),
			"by_head": None,
			"si": None,
			"state": state,
			"erp_credited": 0.0,
			"outlet_transfers_total": 0.0,
			"outlet_transfers_vat_included": False,
		}

	from kamra.ledger import _money, _round_currency
	from kamra.pricing import _minor_unit

	places = max(_minor_unit(si.get("currency") or prop_currency), 2)
	items = list(si.get("items") or [])
	taxes = list(si.get("taxes") or [])
	si_net_total = float(si.get("net_total") or 0)
	si_tax_total = float(si.get("total_taxes_and_charges") or 0)
	si_grand_total = float(si.get("grand_total") or 0)

	# ERPNext v16 stores per-line tax breakdown in the `item_wise_tax_details`
	# child table (item_row -> item.name, tax_row -> tax.name); ERPNext v15
	# stores a JSON map on each tax row's `item_wise_tax_detail`. Support both,
	# with a proportional net_amount fallback if neither is populated.
	item_idx_by_name = {it.get("name"): idx for idx, it in enumerate(items) if it.get("name")}
	v16_by_tax: dict[str, list] = {}
	for det in si.get("item_wise_tax_details") or []:
		trow = det.get("tax_row")
		if trow:
			v16_by_tax.setdefault(trow, []).append(det)

	item_rates = [0.0] * len(items)
	item_taxes = [0.0] * len(items)
	item_taxed = [False] * len(items)
	item_inclusive = [False] * len(items)
	tax_summary = []
	gst_summary = []

	for tx in taxes:
		raw_tax = tx.get("tax_amount_after_discount_amount")
		tax_amt = float(raw_tax if raw_tax is not None else (tx.get("tax_amount") or 0))
		tx_rate = float(tx.get("rate") or 0)
		tx_incl = bool(cint(tx.get("included_in_print_rate")))
		v16_rows = v16_by_tax.get(tx.get("name") or "", [])
		detail = {} if v16_rows else _parse_item_wise_tax(tx.get("item_wise_tax_detail"))

		taxable_for_row = 0.0
		detail_rates = set()
		has_item_detail = False

		if v16_rows:
			has_item_detail = True
			for det in v16_rows:
				e_rate = float(det.get("rate") or 0)
				e_tax = float(det.get("amount") or 0)
				e_taxable = float(det.get("taxable_amount") or 0)
				if e_rate:
					detail_rates.add(e_rate)
				idx = item_idx_by_name.get(det.get("item_row"))
				if e_rate or abs(e_tax) > 1e-6:
					taxable_for_row += e_taxable
					if idx is not None:
						item_taxed[idx] = True
						if tx_incl:
							item_inclusive[idx] = True
				if idx is not None:
					if e_rate:
						item_rates[idx] += e_rate
					item_taxes[idx] = _round_currency(item_taxes[idx] + e_tax, places)
		elif detail:
			# Match items referenced by v15 item_wise_tax_detail JSON
			by_key: dict[str, list[int]] = {}
			for idx, it in enumerate(items):
				key = it.get("item_code") if it.get("item_code") in detail else (
					it.get("item_name") if it.get("item_name") in detail else None
				)
				if key is not None:
					by_key.setdefault(key, []).append(idx)
			has_item_detail = bool(by_key)
			for key, idxs in by_key.items():
				entry = detail.get(key)
				if not isinstance(entry, (list, tuple)) or len(entry) < 2:
					continue
				e_rate = float(entry[0] or 0)
				e_tax = float(entry[1] or 0)
				if e_rate:
					detail_rates.add(e_rate)
				if e_rate or abs(e_tax) > 1e-6:
					taxable_for_row += sum(float(items[i].get("net_amount") or 0) for i in idxs)
					for idx in idxs:
						item_taxed[idx] = True
						if tx_incl:
							item_inclusive[idx] = True
				net_sum = sum(float(items[i].get("net_amount") or 0) for i in idxs)
				allocated = 0.0
				for pos, idx in enumerate(idxs):
					if e_rate:
						item_rates[idx] += e_rate
					if pos == len(idxs) - 1:
						share = _round_currency(e_tax - allocated, places)
					elif abs(net_sum) > 1e-9:
						share = _round_currency(e_tax * float(items[idx].get("net_amount") or 0) / net_sum, places)
					else:
						share = _round_currency(e_tax / len(idxs), places)
					allocated += share
					item_taxes[idx] = _round_currency(item_taxes[idx] + share, places)
		elif items and abs(tax_amt) > 1e-6:
			net_sum = sum(float(it.get("net_amount") or 0) for it in items)
			allocated = 0.0
			for pos, it in enumerate(items):
				if abs(float(it.get("net_amount") or 0)) > 1e-6:
					item_taxed[pos] = True
					if tx_incl:
						item_inclusive[pos] = True
				if tx_rate:
					item_rates[pos] += tx_rate
				if pos == len(items) - 1:
					share = _round_currency(tax_amt - allocated, places)
				elif abs(net_sum) > 1e-9:
					share = _round_currency(tax_amt * float(it.get("net_amount") or 0) / net_sum, places)
				else:
					share = _round_currency(tax_amt / len(items), places)
				allocated += share
				item_taxes[pos] = _round_currency(item_taxes[pos] + share, places)

		# Do not emit a phantom header-template row (e.g. 18% with 0 taxable / 0 tax
		# when all items are 0% exempt).
		if abs(tax_amt) < 1e-6 and (not has_item_detail or abs(taxable_for_row) < 1e-6):
			continue
		if tx_rate == 0 and tx.get("charge_type") != "Actual" and len(detail_rates) == 1:
			tx_rate = next(iter(detail_rates))
		taxable = _round_currency(taxable_for_row if has_item_detail else si_net_total, places)
		tax_rounded = _round_currency(tax_amt, places)
		label = _clean_accounting_tax_label(tx, tx_rate, default_tax_label)
		tax_summary.append({
			"rate": tx_rate,
			"taxable": taxable,
			"total_tax": tax_rounded,
			"parts": [{"label": label, "rate": tx_rate, "amount": tax_rounded}],
		})
		cgst_amt = _round_currency(tax_amt * float(split[0][1]), places) if split else tax_rounded
		sgst_amt = _round_currency(tax_amt * float(split[-1][1]), places) if len(split) >= 2 else 0.0
		gst_summary.append({
			"rate": tx_rate,
			"taxable": taxable,
			"cgst": cgst_amt,
			"sgst": sgst_amt,
			"total_tax": tax_rounded,
		})

	# Include 0% / exempt taxable base so mixed (e.g. 18% + 0% exempt) and pure-exempt
	# invoices account for the full net total without phantom taxed buckets.
	exempt_net = _round_currency(
		sum(float(it.get("net_amount") or 0) for idx, it in enumerate(items) if not item_taxed[idx]),
		places,
	)
	if abs(exempt_net) > 1e-6:
		tax_summary.append({
			"rate": 0.0,
			"taxable": exempt_net,
			"total_tax": 0.0,
			"parts": [{"label": default_tax_label, "rate": 0.0, "amount": 0.0}],
		})
		gst_summary.append({
			"rate": 0.0,
			"taxable": exempt_net,
			"cgst": 0.0,
			"sgst": 0.0,
			"total_tax": 0.0,
		})

	# Map accounting items back to folio lines (source_ref == charge.name) and
	# restore netted allowance/discount lines from kamra_allowance_refs so line
	# totals reconcile exactly to si.net_total, si.total_taxes_and_charges, si.grand_total.
	# On a rebill (kamra_rebill_of), unique source_ref stays on the original SI, so
	# fall back to the replaced source SI's positional item references.
	line_by_row = {ln["row"]: ln for ln in lines}
	source_items = list(source_si.get("items") or []) if source_si is not None and source_si is not si else []
	has_explicit_incl = any(tx.get("included_in_print_rate") is not None for tx in taxes)
	allowance_deltas: dict[str, list[float]] = {}  # row -> [net, tax, total, rate]
	mapped_rows: set[str] = set()

	for idx, it in enumerate(items):
		ref = it.get("source_ref")
		al_refs = it.get("kamra_allowance_refs")
		if not ref and len(source_items) == len(items):
			ref = source_items[idx].get("source_ref")
			al_refs = al_refs or source_items[idx].get("kamra_allowance_refs")
		ln = line_by_row.get(ref) if ref else None
		if not ln:
			continue
		mapped_rows.add(ref)
		it_net = _round_currency(float(it.get("net_amount") or 0), places)
		it_tax = _round_currency(item_taxes[idx], places)
		it_rate = round(item_rates[idx], 4)
		it_gross = _round_currency(it_net + it_tax, places)
		it_amount = float(it.get("amount") or 0)
		is_inclusive = item_inclusive[idx] if has_explicit_incl else (abs(it_gross - it_amount) < 0.05 and it_gross > 0)

		add_net = 0.0
		add_tax = 0.0
		add_gross = 0.0
		for raw_line in (al_refs or "").splitlines():
			parts = raw_line.strip().split()
			if len(parts) < 2:
				continue
			al_row = parts[0]
			try:
				take = float(parts[1])
			except ValueError:
				continue
			if take <= 0 or al_row not in line_by_row:
				continue
			if is_inclusive and it_gross > 0:
				t_net = _round_currency(take * it_net / it_gross, places)
				t_tax = _round_currency(take - t_net, places)
				t_gross = _round_currency(take, places)
			else:
				t_net = _round_currency(take, places)
				t_tax = _round_currency(take * it_rate / 100.0, places)
				t_gross = _round_currency(t_net + t_tax, places)
			add_net = _round_currency(add_net + t_net, places)
			add_tax = _round_currency(add_tax + t_tax, places)
			add_gross = _round_currency(add_gross + t_gross, places)
			slot = allowance_deltas.setdefault(al_row, [0.0, 0.0, 0.0, it_rate])
			slot[0] = _round_currency(slot[0] - t_net, places)
			slot[1] = _round_currency(slot[1] - t_tax, places)
			slot[2] = _round_currency(slot[2] - t_gross, places)
			if it_rate:
				slot[3] = it_rate

		final_net = _round_currency(it_net + add_net, places)
		final_tax = _round_currency(it_tax + add_tax, places)
		final_gross = _round_currency(it_gross + add_gross, places)
		qty = float(ln.get("qty") or 1) or 1.0
		ln["amount"] = final_net
		ln["rate"] = _round_currency(final_net / qty, places)
		ln["gst_rate"] = it_rate
		ln["gst_amount"] = final_tax
		ln["total"] = final_gross

	for al_row, (d_net, d_tax, d_gross, d_rate) in allowance_deltas.items():
		ln = line_by_row[al_row]
		mapped_rows.add(al_row)
		ln["amount"] = d_net
		ln["rate"] = d_net
		ln["gst_rate"] = d_rate
		ln["gst_amount"] = d_tax
		ln["total"] = d_gross

	# Non-voided outlet transfer charges (posted via Journal Entry, not Sales Invoice)
	transfer_net = 0.0
	transfer_tax = 0.0
	transfer_gross = 0.0
	for c in doc.charges:
		if c.name not in mapped_rows and c.name not in pairs and c.get("source_ref"):
			transfer_net += float(c.amount or 0)
			transfer_tax += float(c.gst_amount or 0)
			transfer_gross += float(c.total or 0)

	folio_dict["charges_total"] = _round_currency(si_net_total + transfer_net, places)
	folio_dict["tax_total"] = _round_currency(si_tax_total + transfer_tax, places)
	folio_dict["grand_total"] = _round_currency(si_grand_total + transfer_gross, places)

	by_head = {}
	for ln in lines:
		head_name = "Discount" if ln["charge_type"] == "Allowance" else (ln["charge_type"] or "Other")
		head = by_head.setdefault(
			head_name,
			{"head": head_name, "amount": 0.0, "tax": 0.0,
			 "total": 0.0, "lines": 0, "service_code": ln.get("service_code")},
		)
		head["amount"] = _round_currency(head["amount"] + float(ln["amount"] or 0), places)
		head["tax"] = _round_currency(head["tax"] + float(ln["gst_amount"] or 0), places)
		head["total"] = _round_currency(head["total"] + float(ln["total"] or 0), places)
		head["lines"] += ln["row"] not in pairs

	returns = _readable_invoice_returns(si, doc.name)
	outlet_transfers_total = _round_currency(transfer_gross, places)
	return {
		"tax_source": "accounting",
		"tax_summary": tax_summary,
		"gst_summary": gst_summary,
		"accounting_tax_note": None,
		"by_head": by_head,
		"si": si,
		"state": "submitted",
		"erp_credited": _round_currency(sum(abs(_money(note.get("grand_total"))) for note in returns), places),
		"returns": returns,
		"outlet_transfers_total": outlet_transfers_total,
		"outlet_transfers_vat_included": bool(outlet_transfers_total),
	}


def _tax_summary_has_vat(tax_summary: list[dict] | None, tax_label: str) -> bool:
	"""Return True only when a non-zero VAT/GST tax line is present (never
	for 0%/exempt invoices or non-VAT levies/service charges)."""
	non_vat_markers = ("levy", "service charge", "local hotel tax", "tourism", "municipal")
	vat_markers = ("vat", "gst", "cgst", "sgst", "igst", "mwst", "tva", "iva")
	norm_label = (tax_label or "").strip().lower()
	for row in tax_summary or ():
		if abs(float(row.get("total_tax") or 0)) <= 1e-6:
			continue
		parts = row.get("parts") or ()
		if not parts:
			return True
		for part in parts:
			if abs(float(part.get("amount") or 0)) <= 1e-6:
				continue
			lbl = (part.get("label") or "").strip().lower()
			if any(m in lbl for m in non_vat_markers):
				continue
			if (norm_label and norm_label in lbl) or any(m in lbl for m in vat_markers):
				return True
	return False


def _final_fiscal_invoice_title(fiscal, si, pack, tax_label):
	from kamra.fiscal import fiscal_title
	from kamra.localization import invoice_title

	if fiscal.get("state") == "fiscalised":
		return fiscal_title(fiscal)
	return invoice_title(pack, tax_charged=_invoice_has_vat(si, tax_label))


def _invoice_has_vat(si, tax_label):
	from kamra.ledger import _money

	vat = _money(0)
	for tax in si.get("taxes") or ():
		amount = tax.get("tax_amount_after_discount_amount")
		if amount is None:
			amount = tax.get("tax_amount") or 0
		label = _clean_accounting_tax_label(tax, float(tax.get("rate") or 0), tax_label)
		line = {"total_tax": amount, "parts": [{"label": label, "amount": amount}]}
		if _tax_summary_has_vat([line], tax_label):
			vat += _money(amount)
	return vat > 0


def _folio_bill_company(doc, res):
	# a guest's own bill in a shared room is made out to that guest, never
	# the company
	bill_company = None if doc.get("bill_to_name") or not res else res.company
	if doc.folio_type == "Group" and doc.get("group_booking"):
		bill_company = frappe.db.get_value(
			"Group Booking", doc.group_booking, "company") or bill_company
	# a billing window is made out to its own payee (OPERA: each window's
	# payee profile): a company, a travel agent, or the guest
	if doc.get("payee_type") == "Company":
		bill_company = doc.payee_company
	elif doc.get("payee_type"):
		bill_company = None
	if doc.folio_type == "Account":
		# billed to the account it was raised on (as zatca._folio_buyer), or the event's company
		account = frappe.db.get_value(
			"City Ledger Entry", {"folio": doc.name, "kind": "Invoice"},
			"account", order_by="creation asc")
		bill_company = account and frappe.db.get_value(
			"City Ledger Account", account, "company")
		if not bill_company and doc.get("venue_booking"):
			bill_company = frappe.db.get_value("Venue Booking", doc.venue_booking, "company")
	return bill_company


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Night Auditor", "Kamra Agent", "Accounts Manager", "Accounts User")
def folio_invoice(folio: str, allow_proforma_fallback: bool = False):
	"""Everything the bill needs to print itself.

	The PMS folio screen may opt into an issued-proforma view indicator when
	the caller can deliver that document but has no live invoice access.

	A tax invoice is a legal document, not a screenshot of a table: the
	service code belongs on each LINE (a room night, a restaurant cover
	and a laundry bag are three different supplies), the tax has to be
	named the way the country names it, the total has to appear in words,
	and the guest wants a summary by what they bought before they read
	forty lines. All of that is assembled here so every surface that
	prints a bill - the folio screen, a PDF, an email - agrees.

	Statement fields (stable for integrations):

	- `lines`: each charge line: row, posting_date, stay_date,
	  charge_type, description, qty, rate, amount (pre-tax), gst_rate,
	  gst_amount, total, service_code, transaction_code, gl_code (as
	  posted), corrects_row (a correction's original line), reversal_of
	  and void_reason (a void's or a split's reversal), split_of (the line
	  a split part or reversal came from), reservation, is_alcohol,
	  auto_posted
	- `payments`: row, posting_date, payment_kind, mode, amount (refunds
	  negative), reference, currency, fx_amount, exchange_rate,
	  transaction_code, gl_code, refund_of (the payment a refund is against)
	- `statement`: lines and payments in date order: date, row, kind
	  (Charge or the payment kind), charge_type, description, reference,
	  method, transaction_code, gl_code, charges, credits, tax, balance
	  (running)
	- `tax_summary`: per rate, taxable, total_tax and the country's parts
	- `allocations`: company payments that cleared this bill: payment,
	  account, posting_date, reference, amount
	- `credited`: what the issued credit notes on this invoice add up to
	- `credited_amount`, `credit_notes`, `credit_status`, `settlement_balance`, `net_collectible_balance`:
	  the current accounting credit position alongside the original folio
	- `folio`, `bill_to`, `guest`, `stay`, `property`, `document`
	"""
	from decimal import ROUND_HALF_UP, Decimal

	from kamra import localization as loc
	from kamra.authz import ADMIN
	from kamra.business_date import get_business_date
	from kamra.folio import _credit_projections, active_billing_contract, reference_currency
	from kamra.ledger import _currency_places, _money, _round_currency, _settlement_places, credited_total
	from kamra.refunds import approvals, pending_status

	doc = frappe.get_doc("Folio", folio)
	if not set(frappe.get_roles()).intersection({*ADMIN, "Finance", "Front Desk", "Night Auditor", "Kamra Agent"}):
		# Accounting approvers have a read-only invoice view for their eligible requests.
		if not approvals(doc.property, folio):
			if allow_proforma_fallback and proforma_capabilities()["can_deliver_proforma"]:
				return {"view": "issued_proforma"}
			frappe.throw(_("Not permitted"), frappe.PermissionError)
	prop = frappe.get_doc("Property", doc.property)
	# an Account folio (raised on a company's AR account) has no stay
	try:
		res = frappe.get_doc("Reservation", doc.reservation) if doc.reservation else None
	except frappe.DoesNotExistError:
		res = None
	# require_roles checks property access for the folio. Only use a stay in that same scope.
	if res and res.property != doc.property:
		res = None
	pack = loc.pack_for(doc.property)
	_loc_ctx = pack.invoice_context(prop)

	# B2B: corporate bookings carry the buyer's GSTIN on the invoice.
	# A group master folio bills to the GROUP's company.
	bill_to = None
	bill_company = _folio_bill_company(doc, res)
	if bill_company:
		company = frappe.db.get_value(
			"Corporate Account", bill_company, ["company_name", "gstin"], as_dict=True)
		if company:
			bill_to = {"name": company.company_name, "gstin": company.gstin}

	if doc.get("payee_type") == "Travel Agent" and doc.get("payee_agent"):
		bill_to = {"name": frappe.db.get_value("Travel Agent", doc.payee_agent, "agent_name")
		           or doc.payee_agent, "gstin": None}
	if doc.get("bill_to_name"):
		bill_to = {"name": doc.bill_to_name, "gstin": None}
	buyer_tax_id = (bill_to or {}).get("gstin")
	split = loc.tax_split(pack, prop, buyer_tax_id)

	# per-line service codes + a summary of what was actually bought
	from kamra.folio import void_pairs
	pairs = void_pairs(doc)
	charge_by_name = {c.name: c for c in doc.charges}
	lines, by_rate, by_head = [], {}, {}
	for c in doc.charges:
		code = loc.service_code_for(pack, prop, c.charge_type)
		orig_charge = charge_by_name.get(c.get("reversal_of")) if c.get("reversal_of") else None
		lines.append({
			"row": c.name, "posting_date": str(c.posting_date),
			"charge_type": c.charge_type, "description": c.description,
			"qty": c.qty, "rate": c.rate, "amount": c.amount,
			"gst_rate": c.gst_rate, "gst_amount": c.gst_amount,
			"total": c.total, "is_alcohol": c.is_alcohol,
			"auto_posted": c.auto_posted,
			"service_code": (code or {}).get("value"),
			"transaction_code": c.get("transaction_code"),
			"gl_code": c.get("gl_code"),
			"corrects_row": c.get("corrects_row"),
			# a void's (or a split's) reversal, and the line it reverses
			"reversal_of": c.get("reversal_of"),
			"void_reason": c.get("void_reason"),
			"split_of": c.get("split_of"),
			"reservation": c.get("reservation"),
			"stay_date": str(c.stay_date) if c.get("stay_date") else None,
			"idempotency_key": c.get("idempotency_key") or "",
			"is_outlet_transfer": bool(c.get("source_ref") or (orig_charge and orig_charge.get("source_ref"))),
		})
		c_amount = Decimal(str(c.amount or 0))
		c_tax = Decimal(str(c.gst_amount or 0))
		c_total = Decimal(str(c.total or 0))
		key = float(c.gst_rate or 0)
		slot = by_rate.setdefault(key, {"taxable": Decimal(0), "tax": Decimal(0)})
		slot["taxable"] += c_amount
		slot["tax"] += c_tax
		# the guest's bill calls an allowance what it is to them: a discount
		head_name = "Discount" if c.charge_type == "Allowance" else (c.charge_type or "Other")
		head = by_head.setdefault(
			head_name,
			{"head": head_name, "amount": Decimal(0), "tax": Decimal(0),
			 "total": Decimal(0), "lines": 0, "service_code": (code or {}).get("value")})
		head["amount"] += c_amount
		head["tax"] += c_tax
		head["total"] += c_total
		# a voided line and its reversal net to nothing: not a line bought
		head["lines"] += c.name not in pairs

	prop_currency = prop.currency or loc.default_currency(pack)
	folio_dict = _folio_dict_with_visible_payments(doc)
	from kamra.fiscal import fiscal_status, fiscal_title, visible_fiscal_references
	from kamra.fiscal import is_final as fiscal_final
	fiscal = fiscal_status(doc)
	can_read = frappe.has_permission("Folio", ptype="read", doc=doc)
	reader_invoice = (fiscal or {}).get("sales_invoice")
	resolved = (_resolve_billing_invoice(doc, prop, prop_currency, reader_invoice) if can_read
	            else (None, None, "unavailable" if doc.get("sales_invoice") or reader_invoice else "none"))
	acct_tax = _apply_accounting_invoice_taxes(
		doc, prop, prop_currency, folio_dict, lines, pairs, split, _loc_ctx["tax_label"], resolved=resolved,
	)
	raw_places = _currency_places(doc.property)
	unit = Decimal(1).scaleb(-raw_places)
	currency_rounded = False
	if acct_tax["by_head"] is not None:
		by_head = acct_tax["by_head"]
	else:
		doc_charges = Decimal(str(doc.charges_total or 0))
		doc_tax = Decimal(str(doc.tax_total or 0))
		doc_grand = Decimal(str(doc.grand_total or 0))
		taxed_heads = [h for h in by_head.values() if abs(h["tax"]) > Decimal("1e-9")]
		taxable_rates = [(rate, v) for rate, v in by_rate.items() if rate > 0]
		grand_on_unit = abs(doc_grand - doc_grand.quantize(unit, rounding=ROUND_HALF_UP)) < Decimal("1e-9")
		if taxed_heads and grand_on_unit:
			# Round every head and rate bucket cleanly to the currency's ISO 4217 minor unit
			# (0 for UGX, 2 for USD, 3 for KWD), then fold any exact minor-unit residual onto
			# the dominant taxed head/rate bucket so every row sits on minor units while sums
			# reconcile exactly to document subtotal, tax_total, and grand_total.
			currency_rounded = True
			target_grand = doc_grand.quantize(unit, rounding=ROUND_HALF_UP)
			target_charges = doc_charges.quantize(unit, rounding=ROUND_HALF_UP)
			target_tax = target_grand - target_charges

			for h in by_head.values():
				h["amount"] = h["amount"].quantize(unit, rounding=ROUND_HALF_UP)
				h["tax"] = (
					Decimal(0) if abs(h["tax"]) <= Decimal("1e-9")
					else h["tax"].quantize(unit, rounding=ROUND_HALF_UP)
				)
			amt_residual = target_charges - sum((h["amount"] for h in by_head.values()), Decimal(0))
			if amt_residual:
				amt_pool = taxed_heads or list(by_head.values())
				dominant_amt = max(amt_pool, key=lambda h: (abs(h["amount"]), abs(h["tax"]), h["head"]))
				dominant_amt["amount"] += amt_residual
			tax_residual = target_tax - sum((h["tax"] for h in by_head.values()), Decimal(0))
			if tax_residual:
				dominant_head = max(taxed_heads, key=lambda h: (abs(h["tax"]), abs(h["amount"]), h["head"]))
				dominant_head["tax"] += tax_residual
			for h in by_head.values():
				h["total"] = h["amount"] + h["tax"]

			for rate, v in by_rate.items():
				v["taxable"] = v["taxable"].quantize(unit, rounding=ROUND_HALF_UP)
				v["tax"] = Decimal(0) if rate == 0 else v["tax"].quantize(unit, rounding=ROUND_HALF_UP)
			rate_taxable_residual = target_charges - sum((v["taxable"] for v in by_rate.values()), Decimal(0))
			if rate_taxable_residual and by_rate:
				rate_pool = taxable_rates or list(by_rate.items())
				_dom_r, dom_slot = max(rate_pool, key=lambda item: (abs(item[1]["taxable"]), item[0]))
				dom_slot["taxable"] += rate_taxable_residual
			rate_tax_residual = target_tax - sum((v["tax"] for v in by_rate.values()), Decimal(0))
			if rate_tax_residual and taxable_rates:
				_dom_r, dom_slot = max(taxable_rates, key=lambda item: (abs(item[1]["taxable"]), item[0]))
				dom_slot["tax"] += rate_tax_residual

			folio_dict["charges_total"] = float(target_charges)
			folio_dict["tax_total"] = float(target_tax)
		else:
			tax_delta = doc_tax - sum((v["tax"] for v in by_rate.values()), Decimal(0))
			if abs(tax_delta) > Decimal("1e-9"):
				if taxable_rates:
					_dominant_rate, dominant = max(
						taxable_rates, key=lambda item: (abs(item[1]["taxable"]), item[0]),
					)
					dominant["tax"] += tax_delta
				if taxed_heads:
					dominant_head = max(taxed_heads, key=lambda h: (abs(h["tax"]), abs(h["amount"]), h["head"]))
					dominant_head["tax"] += tax_delta
					dominant_head["total"] = dominant_head["amount"] + dominant_head["tax"]

		for h in by_head.values():
			h["amount"] = float(h["amount"])
			h["tax"] = float(h["tax"])
			h["total"] = float(h["total"])

	# A bridged folio is final once its linked accounting Sales Invoice is
	# submitted (real bridged check-outs set only sales_invoice, not
	# invoice_number). A draft or cancelled Sales Invoice is never final.
	acct_si = acct_tax["si"]
	acct_state = acct_tax["state"]
	if acct_state == "submitted" and acct_si is not None:
		settled = True
		doc_number = acct_si.name
	elif acct_state in ("wrong_customer", "unavailable", "not_final", "cancelled"):
		settled = False
		doc_number = doc.name
	else:
		settled = bool(doc.invoice_number)
		doc_number = doc.invoice_number or doc.name
	# what the tax authority requires ON the bill (ZATCA: QR + Arabic title)
	statutory = (
		loc.invoice_print_block(pack, "Folio", doc.name, doc.invoice_number or doc_number)
		if settled and acct_tax["tax_source"] != "accounting_unavailable"
		else None
	)
	def _split_parts(tax_dec: Decimal) -> list[Decimal]:
		if not split:
			return []
		if len(split) == 1:
			return [tax_dec]
		if currency_rounded:
			amts = [
				(tax_dec * Decimal(str(share))).quantize(unit, rounding=ROUND_HALF_UP)
				for _lbl, share in split[:-1]
			]
			amts.append(tax_dec - sum(amts, Decimal(0)))
			return amts
		return [tax_dec * Decimal(str(share)) for _lbl, share in split]

	tax_summary = (
		acct_tax["tax_summary"] if acct_tax["tax_summary"] is not None else [
			{"rate": rate, "taxable": float(v["taxable"]), "total_tax": float(v["tax"]),
			 "parts": [{"label": label.upper(),
			            "rate": round(rate * float(share), 4),
			            "amount": float(part_amt)}
			           for (label, share), part_amt in zip(split, _split_parts(v["tax"]), strict=True)]}
			for rate, v in sorted(by_rate.items())
		]
	)
	credit, owned_invoice = ({}, None)
	if can_read:
		source = resolved[1]
		returns = acct_tax.get("returns", [])
		rebilled = bool(acct_si and source and acct_si.name != source.name)
		credit, owned_invoice = _credit_projections([doc], doc.property, verified={
			doc.name: (acct_si, returns, rebilled),
		})[0]
	if acct_state == "unavailable" and doc.invoice_number and (
		owned_invoice or not frappe.db.exists("DocType", "Sales Invoice")
	):
		doc_title = _(loc.neutral_invoice_title(pack))
	elif not settled:
		doc_title = _("Provisional Bill")
	else:
		tax_charged = _tax_summary_has_vat(tax_summary, _loc_ctx.get("tax_label") or "")
		doc_title = (statutory or {}).get("title") or _(loc.invoice_title(pack, tax_charged=tax_charged))

	doc_footer = _loc_ctx.get("footer")
	if acct_tax["tax_source"] == "accounting_unavailable" and doc_footer and "tax invoice" in doc_footer.lower():
		doc_footer = "This is a computer-generated invoice."

	# under the ERPNext accounting bridge the tax invoice is the ERP Sales
	# Invoice and its fiscal identifiers (EFRIS FDN, verification code, QR);
	# this folio's own number is then an internal reference only
	number, final, internal_number = doc_number, settled, None
	if fiscal:
		owns_fiscal = bool(owned_invoice and owned_invoice == fiscal["sales_invoice"])
		final, internal_number = owns_fiscal and fiscal_final(fiscal), doc.invoice_number
		if acct_tax["tax_source"] == "accounting_unavailable":
			# Restricted viewer (lacks Sales Invoice read) or unreadable accounting invoice:
			# never leak accounting tax metadata or elevate the neutral title (#48).
			fiscal = {**fiscal, "charges_tax": None, "tax_template": None}
			doc_title = _(fiscal_title(fiscal)) if not final else _(loc.neutral_invoice_title(pack))
		elif not final:
			doc_title = _(fiscal_title(fiscal))
		elif acct_tax["tax_source"] == "accounting":
			# Authoritative accounting taxes were read (#48): preserve its
			# _tax_summary_has_vat + pack invoice_title for final non-EFRIS
			# invoices (so a 2% Tourism Levy with 0% VAT stays neutral "Invoice");
			# fiscalised invoices keep their statutory "Tax Invoice" title.
			doc_title = _(_final_fiscal_invoice_title(fiscal, acct_si, pack, _loc_ctx["tax_label"]))
		else:
			doc_title = _(fiscal_title(fiscal))
		matching_accounting_invoice = acct_si is not None and acct_si.name == fiscal["sales_invoice"]
		fiscal = visible_fiscal_references(fiscal, credit)
		if fiscal["state"] == "unverified" and not owns_fiscal:
			doc_title = _(fiscal_title(fiscal))
		elif final and not fiscal["sales_invoice"] and not matching_accounting_invoice:
			doc_title = _(loc.neutral_invoice_title(pack))
		number = fiscal["sales_invoice"] or doc.name
	payments = [{
		"row": p.name, "posting_date": str(p.posting_date),
		"payment_kind": p.payment_kind or "Payment", "mode": p.mode,
		"amount": p.amount, "reference": p.reference,
		"currency": p.currency, "fx_amount": p.get("fx_amount"),
		"exchange_rate": p.get("exchange_rate"), "exchange_rate_date": p.get("exchange_rate_date"),
		"fx_rate_date": p.get("exchange_rate_date"),
		"transaction_code": p.get("transaction_code"),
		"gl_code": p.get("gl_code"), "refund_of": p.get("refund_of"),
	} for p in folio_dict["payments"]]
	from kamra.erp_bridge import get_bridge_script
	from kamra.folio import CREDIT_AND_REBILL
	gst_summary = (
		acct_tax["gst_summary"] if acct_tax["gst_summary"] is not None else [
			{"rate": rate, "taxable": float(v["taxable"]),
			 "cgst": float(_split_parts(v["tax"])[0]) if split else float(v["tax"]),
			 "sgst": float(_split_parts(v["tax"])[-1]) if split else 0.0,
			 "total_tax": float(v["tax"])}
			for rate, v in sorted(by_rate.items())
		]
	)
	places = max(raw_places, 2)
	_prop_locale = pack.locale(prop) if callable(getattr(pack, "locale", None)) else {}
	if "sales_invoice" in folio_dict:
		folio_dict["sales_invoice"] = credit.get("sales_invoice")
	billing_contract = active_billing_contract(res) if res else None
	is_void = acct_state == "cancelled" or doc.docstatus == 2 or credit.get("credit_status") == "Credited"
	if final and not doc.get("sales_invoice") and _money(doc.grand_total) > 0:
		notes = frappe.get_all("Credit Note", filters={
			"folio": doc.name, "original_invoice": number, "status": "Issued",
		}, pluck="amount")
		is_void = is_void or sum(map(_money, notes)) >= _money(doc.grand_total)
	guest = _invoice_guest(res) if res else {"name": doc.guest_name}
	party, _recipient = _proforma_party(doc, res, bill_company, guest.get("email"))
	from kamra.package_folio import build_commercial_folio_projection
	from kamra.packages import folio_package_inclusion_maps
	pkg_mode, allow_inc, el_inc, pkg_names = folio_package_inclusion_maps(doc, res)
	pkg_proj = build_commercial_folio_projection(
		lines,
		display_mode=pkg_mode,
		allowance_included=allow_inc,
		element_included=el_inc,
		package_names=pkg_names,
		unit=unit,
		include_voided=True,
		target_charges=Decimal(str(folio_dict["charges_total"])) if (currency_rounded or acct_tax["by_head"] is not None) else None,
		target_tax=Decimal(str(folio_dict["tax_total"])) if (currency_rounded or acct_tax["by_head"] is not None) else None,
	)
	row_bundles = pkg_proj["row_bundle_map"]
	for line in lines:
		meta = row_bundles.get(line["row"])
		line["bundle_key"] = meta["bundle_key"] if meta else None
		line["bundle_rows"] = list(meta["bundle_rows"]) if meta else [line["row"]]
		line["package_included_child"] = bool(meta["package_included_child"]) if meta else False
	summary_by_head_sorted = sorted(by_head.values(), key=lambda h: -h["total"])
	commercial_summary_by_head = (
		pkg_proj["commercial_summary_by_head"]
		if pkg_proj["has_inclusive_packages"] and pkg_proj["display_mode"] == "Inclusive"
		else summary_by_head_sorted
	)
	return {
		"pending_refunds": pending_status(doc) if res and res.status == "Checked Out" else [],
		"business_date": str(get_business_date(doc.property)),
		"folio": folio_dict,
		"delivery_party": party,
		**proforma_capabilities(),
		**credit,
		"currency_decimals": _settlement_places(raw_places, credit.get("settlement_balance", doc.balance)),
		"lines": lines,
		"commercial_lines": pkg_proj["commercial_lines"],
		"commercial_summary_by_head": commercial_summary_by_head,
		"package_display_mode": pkg_proj["display_mode"],
		"has_inclusive_packages": pkg_proj["has_inclusive_packages"],
		"payments": payments,
		"statement": _folio_statement(lines, payments, places=places),
		"allocations": _folio_allocations(doc.name, property=doc.property),
		# what the issued credit notes on this invoice add up to: the most a
		# new one may credit is the invoice total less this
		"credited": _round_currency(
			Decimal(str(credited_total(doc.name))) + Decimal(str(acct_tax.get("erp_credited") or 0.0)),
			places,
		),
		"bill_to": bill_to,
		"statutory": statutory,
		"fiscal": fiscal,
		"bridge_credit_and_rebill": bool(get_bridge_script(CREDIT_AND_REBILL)),
		"charged_night_correction": bool(
			doc.status == "Open" and not is_void and res and res.status == "Checked In"
			and _can_approve_charged_nights(frappe.session.user)
			and _charged_night_correction_block(res) is None
			and _can_self_approve_charged_nights(res)
		),
		"tax_source": acct_tax["tax_source"],
		"outlet_transfers_total": acct_tax.get("outlet_transfers_total", 0.0),
		"outlet_transfers_vat_included": bool(acct_tax.get("outlet_transfers_vat_included")),
		"document": {
			# a bill before settlement is provisional and must say so - the
			# invoice number only exists once the folio closes, and under the
			# bridge only once the fiscal document is issued
			"title": doc_title,
			"title_local": (statutory or {}).get("title_ar"),
			"is_final": final,
			"is_void": is_void,
			"number": number,
			"internal_number": internal_number,
			"reprint": None,
			"prints": frappe.db.sql(
				"""SELECT COUNT(*) FROM `tabFolio Reprint`
				   WHERE folio=%s AND reprint_of='Guest Folio'
				     AND COALESCE(NULLIF(internal_number, ''), folio)=%s""",
				(doc.name, doc.invoice_number or doc.name),
			)[0][0] if final else 0,
			"date": str(doc.closed_on or "")[:10] or nowdate(),
			"amount_in_words": loc.amount_in_words(pack, prop, folio_dict["grand_total"]),
			"footer": doc_footer,
			# the hotel's own lines under the statutory one - CIN, bank
			# details for a transfer
			"invoice_footer": prop.get("invoice_footer"),
			"service_code_label": (_loc_ctx.get("service_code") or {}).get(
				"label", "SAC"),
			"accounting_tax_note": acct_tax["accounting_tax_note"],
		},
		"property": {
			"currency": _prop_locale.get("currency") or prop.currency or loc.default_currency(pack),
			"currency_symbol": _prop_locale.get("currency_symbol", ""),
			"locale": _prop_locale.get("locale") or "en-US",
			"name": prop.property_name, "legal_name": prop.legal_name,
			"logo_url": prop.get("logo_url"),
			"address_line": prop.address_line, "city": prop.city,
			"state": prop.state, "pincode": prop.pincode,
			"address": ", ".join(filter(None, [prop.address_line, prop.city,  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
			                                   prop.state, prop.pincode])),
			"gstin": prop.gstin or (frappe.db.get_value("Company", prop.company, "tax_id")
			         if prop.get("company") and frappe.db.exists("DocType", "Company") else None),
			"phone": prop.phone, "email": prop.email,
			"website": prop.get("website"),
			# country pack owns the service code + place-of-supply rule
			"sac": _loc_ctx["sac"],
			"place_of_supply": _loc_ctx["place_of_supply"],
			"tax_label": _loc_ctx["tax_label"],
			"tax_id_label": _loc_ctx["tax_id_label"],
			"tax_note": loc.invoice_tax_note(pack),
		},
		"guest": guest,
		"stay": {"reservation": None, "company": bill_company} if not res else {
			"reservation": res.name, "status": res.status,
			**billing_contract,
			**({
				"agreed_currency": res.get("agreed_currency"),
				"agreed_amount": flt(res.get("agreed_amount")),
				"agreed_basis": res.get("agreed_basis") or None,
				"agreed_fx_rate": flt(res.get("agreed_fx_rate")),
				"agreed_fx_date": str(res.get("agreed_fx_date") or "") or None,
			} if res.get("agreed_currency") else {}),
			# the contract currency beside home amounts (Property reference currency calculation)
			"reference_currency": reference_currency(
				res, grand_total=doc.grand_total, balance=doc.balance, charges=doc.charges, payments=doc.payments,
				billing_contract=billing_contract,
				adjustment=_money(credit.get("settlement_balance", doc.balance)) - _money(doc.balance),
			),
			"check_in": str(res.check_in_date),
			"check_out": str(res.check_out_date),
			"arrival": str(res.get("actual_check_in") or "") or None,
			"departure": str(res.get("actual_check_out") or "") or None,
			"nights": res.nights, "room": res.room,
			"room_number": frappe.db.get_value("Room", res.room, "room_number") if res.room else None,
			"room_type": res.room_type, "room_type_name": room_type_label(res.room_type, res.property),
			"adults": res.adults, "children": res.children,
			"pax": int(res.adults or 0) + int(res.children or 0),
			"meal_plan": res.get("meal_plan"), "meal_plan_name": meal_plan_label(res.get("meal_plan"), res.property),
			"company": res.company,
			"group_booking": res.get("group_booking"),
			"booked_by_name": res.get("booked_by_name"),
			"booked_by_phone": res.get("booked_by_phone"),
			"contact_preference": res.get("contact_preference"),
		},
		"summary_by_head": summary_by_head_sorted,
		"tax_summary": tax_summary,
		# kept for callers written against the pre-v2 shape
		"gst_summary": gst_summary,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def reprint_fiscal_folio(folio: str, reason: str | None = None):
	"""Reprint a settled folio's tax invoice (OPERA Folio History, Reprint).

	Under the ERPNext accounting bridge that is the fiscal document: the ERP
	Sales Invoice number with its fiscal identifiers. A fiscal document that
	is still pending, from a test fiscal service, or whose status can't be
	read is not a tax invoice, so it is not reprinted as one. Each reprint is
	logged with its revision."""
	data = folio_invoice(folio)
	if data["folio"]["status"] != "Closed":
		frappe.throw(_("Only a settled folio has an invoice to reprint."))
	fiscal, document = data["fiscal"], data["document"]
	if not document["is_final"]:
		from kamra.fiscal import assert_reprintable
		assert_reprintable(fiscal)
		frappe.throw(_("Only a settled folio has an invoice to reprint."))
	from kamra.ledger import _insert_folio_reprint
	row = data["folio"]
	reprint = _insert_folio_reprint(
		folio, row["property"], row.get("invoice_number"), fiscal["sales_invoice"] if fiscal else row.get("sales_invoice"),
		"Guest Folio", reason,
	)
	document["reprint"] = reprint["revision"]
	return {**data, **reprint}


def _folio_statement(lines: list, payments: list, places: int = 2) -> list[dict]:
	"""Charges and payments in date order with a running balance: charges
	(with tax) and refunds in `charges`, payments, allowances and reversals
	in `credits`."""
	from decimal import Decimal

	from kamra.ledger import _round_currency

	rows = []
	for ln in lines:
		total = _round_currency(ln["total"] or 0, places)
		rows.append((ln["posting_date"], 0, {
			"date": ln["posting_date"], "row": ln["row"], "kind": "Charge",
			"charge_type": ln["charge_type"], "description": ln["description"],
			"reference": ln.get("corrects_row"), "method": None,
			"transaction_code": ln["transaction_code"], "gl_code": ln["gl_code"],
			"charges": max(total, 0), "credits": max(-total, 0),
			"tax": _round_currency(ln["gst_amount"] or 0, places)}))
	for p in payments:
		amt = _round_currency(p["amount"] or 0, places)
		rows.append((p["posting_date"], 1, {
			"date": p["posting_date"], "row": p["row"], "kind": p["payment_kind"],
			"charge_type": None, "description": f"{p['payment_kind']} {p['mode'] or ''}".strip(),
			"reference": p["reference"], "method": p["mode"],
			"transaction_code": p["transaction_code"], "gl_code": p["gl_code"],
			"charges": max(-amt, 0), "credits": max(amt, 0), "tax": 0.0}))
	balance, out = Decimal(0), []
	for _d, _o, r in sorted(rows, key=lambda x: (x[0], x[1])):
		balance += Decimal(str(r["charges"])) - Decimal(str(r["credits"]))
		out.append({**r, "balance": _round_currency(balance, places)})
	return out


def _folio_allocations(folio: str, property: str | None = None) -> list[dict]:
	"""Company payments (city ledger) that cleared this bill, and how much
	of each."""
	from decimal import Decimal

	from kamra.ledger import _currency_places, _round_currency

	prop = property or frappe.db.get_value("Folio", folio, "property")
	places = max(_currency_places(prop), 2)
	eps = Decimal("0.5").scaleb(-places)
	by_payment: dict[str, Decimal] = {}
	for e in frappe.get_all("Folio Ledger Entry", filters={
			"folio": folio, "source_doctype": "City Ledger Entry"},
			fields=["source_name", "credit", "debit"]):
		by_payment[e.source_name] = by_payment.get(e.source_name, Decimal(0)) + \
			Decimal(str(e.credit or 0)) - Decimal(str(e.debit or 0))
	if not by_payment:
		return []
	cle = {c.name: c for c in frappe.get_all(
		"City Ledger Entry", filters={"name": ("in", list(by_payment)), "kind": "Payment"},
		fields=["name", "account", "posting_date", "reference"])}
	return [{"payment": n, "account": cle[n].account,
	         "posting_date": str(cle[n].posting_date),
	         "reference": cle[n].reference, "amount": _round_currency(a, places)}
	        for n, a in by_payment.items() if n in cle and abs(a) > eps]


def _invoice_guest(res) -> dict:
	"""Who the bill is addressed to, as the guest register knows them -
	nationality included, because a foreign guest's invoice needs it and
	so does the police report."""
	g = frappe.db.get_value(
		"Guest", res.guest,
		["full_name", "phone", "email", "nationality", "address_line",
		 "city", "id_type", "id_number"], as_dict=True) or {}
	return {
		"guest_id": res.guest,
		"name": g.get("full_name") or res.guest_name,
		"phone": g.get("phone"), "email": g.get("email"),
		"nationality": g.get("nationality"),
		"address": ", ".join(filter(None, [g.get("address_line"), g.get("city")])),  # nosemgrep: frappe-no-functional-code -- drops empty address parts
		"id_type": g.get("id_type"),
	}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Accounts Manager", "Night Auditor", "Kamra Agent")
def run_night_audit(property: str, business_date: str | None = None,
                    acknowledge=None, note: str | None = None, expected_evidence: str | None = None,
                    gl_variance_fingerprint: str | None = None,
                    expected_business_date: str | None = None,
                    early_close_override: int = 0,
                    early_close_reason_code: str | None = None,
                    early_close_rationale: str | None = None,
                    confirm_business_date: str | None = None,
                    require_expected_date: int = 0):
	"""Close the current business date. Refused while a blocking pre-check
	has items, unless each is
	listed in `acknowledge` (check keys) with a `note` giving the reason."""
	# Night audit is a front-desk / night-auditor ritual, not admin-only.
	from kamra.folio import run_night_audit as _run
	from kamra.night_audit import assert_can_close_day, record_run
	assert_can_close_day(property)
	extra = {"expected_evidence": expected_evidence} if expected_evidence is not None else {}
	if gl_variance_fingerprint is not None:
		extra["gl_variance_fingerprint"] = gl_variance_fingerprint
	if expected_business_date is not None:
		extra["expected_business_date"] = expected_business_date
	if early_close_override:
		extra["early_close_override"] = early_close_override
	if early_close_reason_code is not None:
		extra["early_close_reason_code"] = early_close_reason_code
	if early_close_rationale is not None:
		extra["early_close_rationale"] = early_close_rationale
	if confirm_business_date is not None:
		extra["confirm_business_date"] = confirm_business_date
	if require_expected_date:
		extra["require_expected_date"] = require_expected_date
	return record_run(property, "Manual", lambda: _run(
		property, business_date, acknowledge=acknowledge, note=note, mode="manual", **extra))


@frappe.whitelist()
@require_roles()
@local_only(require_local_tax)
def gstr1_rows(from_date: str, to_date: str, property: str | None = None):
	"""Invoice-level rows for a GSTR-1 style export (v0: B2C summary).
	Filter by property - each GSTIN files its own return. The return is the
	India pack's: a property elsewhere is refused, and without a property
	only the user's India properties are included."""
	from kamra import localization as loc
	if property:
		return loc.tax_return_rows(loc.pack_for(property), property,
		                           from_date, to_date)
	scope = _property_scope()
	names = scope[1] if scope else frappe.get_all("Property", pluck="name")
	india = loc.pack_for_country("India")
	return loc.tax_return_rows(india, [p for p in names if loc.pack_for(p) is india],
	                           from_date, to_date)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def guests_with_stats(search: str | None = None):
	"""Guest list with stay stats - the CRM index."""
	from kamra.authz import guest_scope_sql
	scope_sql, params = guest_scope_sql("g")
	where = f"WHERE {scope_sql}"
	join_scope = (" AND r.property IN %(scope_properties)s"
	              if "scope_properties" in params else "")
	if search:
		where += " AND (g.full_name LIKE %(q)s OR g.phone LIKE %(q)s)"
		params["q"] = f"%{search}%"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; interpolated text is a constant or whitelisted identifier, not user input
		f"""
		SELECT
			g.name, g.full_name, g.phone, g.email, g.vip,
			COUNT(r.name) AS bookings,
			SUM(CASE WHEN r.status IN ('Checked In','Checked Out') THEN 1 ELSE 0 END) AS stays,
			COALESCE(SUM(CASE WHEN r.status != 'Cancelled' THEN r.nights ELSE 0 END), 0) AS nights,
			COALESCE(SUM(CASE WHEN r.status != 'Cancelled' THEN r.amount_after_tax ELSE 0 END), 0) AS lifetime_value,
			MAX(r.check_in_date) AS last_stay
		FROM `tabGuest` g
		LEFT JOIN `tabReservation` r ON r.guest = g.name{join_scope}
		{where}
		GROUP BY g.name
		ORDER BY lifetime_value DESC, g.modified DESC
		LIMIT 200
		""",
		params,
		as_dict=True,
	)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def guest_search(q: str):
	"""Typeahead for attaching a booking to an existing profile."""
	q = (q or "").strip()
	if len(q) < 2:
		return []
	from kamra.authz import guest_scope_sql
	scope_sql, params = guest_scope_sql("g")
	params["q"] = f"%{q}%"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; the interpolated scope clause is a constant from authz
		f"""
		SELECT g.name, g.full_name, g.phone, g.email, g.vip, g.blacklisted, g.salutation,
		       g.blacklist_reason,
		       COUNT(r.name) AS stays, MAX(r.check_in_date) AS last_stay
		FROM `tabGuest` g
		LEFT JOIN `tabReservation` r
		       ON r.guest = g.name AND r.status IN ('Checked In', 'Checked Out')
		WHERE (g.full_name LIKE %(q)s OR g.phone LIKE %(q)s) AND {scope_sql}
		GROUP BY g.name
		ORDER BY stays DESC, g.modified DESC
		LIMIT 8
		""",
		params, as_dict=True,
	)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def guest_alert(
	guest: str | None = None,
	phone: str | None = None,
	property: str | None = None,
	reservation: str | None = None,
	trigger_area: str = "Reservation",
):
	"""Is the guest a booking would attach to blacklisted, or holding active
	multi-trigger Guest Alerts? The desk asks before booking so the warning
	shows up front, not as a refusal at the end."""
	from kamra import phone as phone_mod
	from kamra.traces import check_point_alerts
	prop = property
	if reservation and not prop:
		prop = frappe.db.get_value("Reservation", reservation, "property")
	if prop:
		from kamra.crs import assert_property_access
		assert_property_access(prop)
	name = guest or (frappe.db.get_value("Guest", {"phone": phone_mod.matching(phone)})
	                 if phone else None)
	if not name:
		alerts = (
			check_point_alerts(trigger_area, prop, reservation=reservation, phone=phone)
			if prop and reservation
			else []
		)
		return {"guest": None, "blacklisted": 0, "blacklist_reason": None, "alerts": alerts}
	g = frappe.db.get_value(
		"Guest", name, ["name", "full_name", "blacklisted", "blacklist_reason"],
		as_dict=True)
	if not g:
		return {"guest": None, "blacklisted": 0, "blacklist_reason": None, "alerts": []}
	from kamra.authz import assert_guest_access
	try:
		assert_guest_access(g.name)
		visible = True
	except frappe.PermissionError:
		visible = False
	alerts = (
		check_point_alerts(
			trigger_area, prop, reservation=reservation, guest=g.name if visible else None
		)
		if prop and visible
		else []
	)
	return {
		"guest": g.name if visible else None,
		"full_name": g.full_name if visible else None,
		"blacklisted": 1 if g.blacklisted else 0,
		"blacklist_reason": g.blacklist_reason if visible else None,
		"can_override": 1 if _is_admin() else 0,
		"alerts": alerts,
	}


def _is_admin() -> bool:
	from kamra.authz import ADMIN
	return bool(set(ADMIN) & set(frappe.get_roles()))


@frappe.whitelist(methods=["POST"])
@require_roles(scope={"guest": "Guest"})
def set_guest_blacklist(guest: str, blacklisted: int, reason: str):
	"""Blacklist a guest, or lift it. Hotel Admin only; a reason is required
	either way and lands in the activity log with the before/after."""
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("A reason is required."))
	flag = 1 if cint(blacklisted) else 0
	before = frappe.db.get_value(
		"Guest", guest, ["blacklisted", "blacklist_reason"], as_dict=True)
	if before is None:
		frappe.throw(_("Guest profile {0} not found.").format(guest))
	frappe.db.set_value("Guest", guest, {
		"blacklisted": flag,
		# the standing reason is the one that put them on the list
		"blacklist_reason": reason[:500] if flag else None,
	})
	last_property = frappe.db.get_value(
		"Reservation", {"guest": guest}, "property", order_by="creation desc")
	from kamra.savings import log_action
	log_action(
		action_type="guest_blacklisted" if flag else "guest_blacklist_removed",
		reference_doctype="Guest",
		reference_name=guest,
		property=last_property,
		rationale=reason,
		before_snapshot={"blacklisted": cint(before.blacklisted),
		                 "blacklist_reason": before.blacklist_reason},
		after_snapshot={"blacklisted": flag,
		                "blacklist_reason": reason if flag else None},
	)
	return {"guest": guest, "blacklisted": flag,
	        "blacklist_reason": reason if flag else None}


_GUEST_LINKS = [  # every doctype that points at a Guest
	("Reservation", "guest"), ("Folio", "guest"),
	("Service Ticket", "guest"), ("Lost And Found Item", "guest"),
	("Security Deposit", "guest"),
	("Venue Booking", "customer"),  # banquet uses customer, not guest
	("WhatsApp Message", "guest"),
]


@frappe.whitelist()
@require_roles(scope={"source": "Guest", "target": "Guest"})
def merge_guests(source: str, target: str):
	"""Merge a duplicate profile into the surviving one: every linked
	document is repointed, missing contact fields are copied over, and
	the duplicate is deleted. Money is untouched - folios keep their
	lines and totals."""
	if source == target:
		frappe.throw("Pick two different profiles to merge.")
	src = frappe.get_doc("Guest", source)
	dst = frappe.get_doc("Guest", target)

	moved = {}
	for doctype, field in _GUEST_LINKS:
		if not frappe.db.exists("DocType", doctype):
			continue
		if not frappe.get_meta(doctype).has_field(field):
			continue
		rows = frappe.get_all(doctype, filters={field: source}, pluck="name")
		for name in rows:
			frappe.db.set_value(doctype, name, field, target,
			                    update_modified=False)
		if rows:
			moved[doctype] = len(rows)
	# denormalized guest_name on stays and bills follows the survivor
	for doctype in ("Reservation", "Folio"):
		frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- values are parameterized; interpolated text is a constant or whitelisted identifier, not user input
			f"UPDATE `tab{doctype}` SET guest_name = %s WHERE guest = %s",
			(dst.full_name, target))

	# fill the survivor's blanks from the duplicate; strictest flags win
	for field in ("phone", "email", "id_type", "id_number", "nationality",
	              "address_line", "city", "guest_notes"):
		if not dst.get(field) and src.get(field):
			dst.set(field, src.get(field))
	if src.vip:
		dst.vip = 1
	if src.blacklisted:
		dst.blacklisted = 1
		dst.blacklist_reason = dst.blacklist_reason or src.blacklist_reason
	dst.save(ignore_permissions=True)
	frappe.delete_doc("Guest", source, ignore_permissions=True)

	from kamra.savings import log_action
	log_action("merge_guests", "Guest", target,
	           rationale=f"Merged {source} into {target}: "
	                     + ", ".join(f"{k}×{v}" for k, v in moved.items()))
	return {"target": target, "moved": moved}


@frappe.whitelist()
@require_roles(scope={"guest": "Guest"})
def anonymize_guest(guest: str):
	"""Permanently anonymize a guest under the right to erasure (DPDP s.12).
	Stays and bills remain available for accounting."""
	from kamra.privacy import erase_guest

	return erase_guest(guest, reason="request")


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent", scope={"guest": "Guest"})
def guest_journey(guest: str):
	"""One guest's full story: profile, stats, chronological timeline.
	This is the CRM detail view - and the context an AI concierge loads
	before speaking to a returning guest."""
	from kamra.guest_documents import guest_documents

	doc = frappe.get_doc("Guest", guest)

	filters = {"guest": guest}
	scope = _property_scope()
	if scope:  # a restricted user sees only the stays at their properties
		filters["property"] = scope
	reservations = frappe.get_all(
		"Reservation",
		filters=filters,
		fields=[
			"name", "status", "source", "channel", "room", "room_type",
			"check_in_date", "check_out_date", "nights", "adults", "children",
			"amount_after_tax", "discount_amount", "special_requests",
			"booking_type", "company", "creation",
			"actual_check_in", "actual_check_out", "property",
		],
		order_by="check_in_date desc",
	)

	live = [r for r in reservations if r.status != "Cancelled"]
	stats = {
		"bookings": len(reservations),
		"stays": sum(1 for r in reservations if r.status in ("Checked In", "Checked Out")),
		"nights": sum(r.nights or 0 for r in live),
		"lifetime_value": float(sum(r.amount_after_tax or 0 for r in live)),
		"first_seen": str(min((r.creation for r in reservations), default="")),
	}

	timeline = []
	for r in reservations:
		timeline.append({
			"ts": str(r.creation),
			"type": "booking",
			"title": f"Booked {room_type_label(r.room_type, r.property)}"
			         f" · {r.nights} night{'s' if (r.nights or 0) != 1 else ''}",
			"detail": f"{r.check_in_date} → {r.check_out_date}"
			          f" · via {r.channel or r.source}"
			          + (f" · {r.company}" if r.company else ""),
			"amount": float(r.amount_after_tax or 0),
			"reference": r.name,
		})
		if r.actual_check_in:
			timeline.append({
				"ts": str(r.actual_check_in), "type": "check_in",
				"title": f"Checked in · Room {r.room.split('-')[-1] if r.room else '-'}",
				"detail": r.special_requests or "", "reference": r.name,
			})
		if r.actual_check_out:
			timeline.append({
				"ts": str(r.actual_check_out), "type": "check_out",
				"title": "Checked out",
				"detail": f"Folio {_currency_symbol(r.property)}"
				          f"{float(r.amount_after_tax or 0):,.0f}",
				"reference": r.name,
			})
		if r.status == "Cancelled":
			timeline.append({
				"ts": str(r.creation), "type": "cancelled",
				"title": "Booking cancelled", "detail": r.name,
				"reference": r.name,
			})

	# agent touches on this guest's reservations
	res_names = [r.name for r in reservations]
	if res_names:
		for log in frappe.get_all(
			"Agent Action Log",
			filters={
				"reference_doctype": "Reservation",
				"reference_name": ("in", res_names),
			},
			fields=["creation", "agent_name", "actor", "action_type",
			        "rationale", "minutes_saved", "action_channel"],
			order_by="creation desc",
			limit=50,
		):
			# a person at the desk is the actor and leaves agent_name empty
			who = log.agent_name or (
				frappe.utils.get_fullname(log.actor) if log.actor else "") \
				or "Staff"
			what = (log.action_type or "").replace("_", " ")
			timeline.append({
				"ts": str(log.creation), "type": "agent",
				"title": f"{who} · {what[:1].upper()}{what[1:]}",
				"detail": log.rationale or "",
				"channel": log.action_channel,
			})

	timeline.sort(key=lambda e: e["ts"], reverse=True)

	return {
		"guest": {
			"name": doc.name, "full_name": doc.full_name,
			"first_name": doc.first_name, "phone": doc.phone,
			"email": doc.email, "vip": doc.vip,
			"nationality": doc.nationality, "id_type": doc.id_type,
			"id_number": doc.id_number,
			"id_place_of_issue": doc.get("id_place_of_issue"),
			"id_issue_date": str(doc.get("id_issue_date") or "") or None,
			"id_expiry_date": str(doc.get("id_expiry_date") or "") or None,
			"blacklisted": doc.get("blacklisted"),
			"blacklist_reason": doc.get("blacklist_reason"),
			"marketing_consent": doc.get("marketing_consent") or 0,
			"marketing_consent_date": doc.get("marketing_consent_date"),
			"marketing_consent_source": doc.get("marketing_consent_source"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				doc.get("address_line"), doc.get("city")])),
			"notes": doc.guest_notes,
		},
		"stats": stats,
		"documents": guest_documents(guest, scope),
		"reservations": reservations,
		"timeline": timeline,
	}


def _currency_symbol(property: str | None) -> str:
	"""The property's currency symbol from its country pack."""
	if not property:
		return ""
	from kamra.localization import pack_for
	return pack_for(property).locale(
		frappe.get_cached_doc("Property", property)).get("currency_symbol", "")


def _property_scope():
	"""Filter value for a call that left `property` out: the user's own
	properties when they're restricted, else None (no filter)."""
	from kamra.authz import restricted_properties
	allowed = restricted_properties()
	return ("in", sorted(allowed)) if allowed is not None else None


@frappe.whitelist()
def my_properties():
	"""List the properties the current user can access under their User Permissions."""
	filters = {"disabled": 0}
	scope = _property_scope()
	if scope is not None:
		filters["name"] = scope
	list_properties = frappe.get_list
	accounting_roles = {"Accounts Manager", "Accounts User"}
	if accounting_roles.intersection(frappe.get_roles()) and not frappe.has_permission("Property", "read"):
		# Approval-only staff can discover their assigned hotels without reading Property settings.
		if scope is None or not scope[1]:
			return []
		list_properties = frappe.get_all
	props = list_properties(
		"Property",
		filters=filters,
		fields=["name", "property_name", "city", "business_date"],
		order_by="property_name asc",
	)
	from kamra.business_date import get_business_date
	from kamra.no_show import property_now
	for row in props:
		row["business_date"] = str(row.business_date or get_business_date(row.name))
		row["calendar_date"] = str(property_now(row.name).date())
	return props


def _stay_balances(names: list) -> dict:
	"""What each stay costs, has paid and still owes - one rule set shared
	by the Today board and the reservation drawer so they never disagree.

	Only the Guest folio counts (summed, so a part-settled stay with a fresh
	folio still adds up). The group master is the company's bill and Extra /
	Company folios are routed elsewhere, so neither is this guest's balance.

	- Checked In / Checked Out / No Show / Cancelled with a Guest folio: the
	  folio is the bill.
	- No Show / Cancelled with no folio: nothing is owed; any advance taken
	  is a refund due.
	- Confirmed with an early deposit folio: the booking total is the bill,
	  the folio holds what was paid.
	- Confirmed with no folio: the booking-time advance is all we know."""
	names = list({n for n in names if n})
	if not names:
		return {}
	resv = {r.name: r for r in frappe.get_all(
		"Reservation", filters={"name": ("in", names)},
		fields=["name", "property", "status", "amount_after_tax", "advance_paid",
		        "check_out_date"])}
	folios = _guest_folio_sums(names)
	# A guest due out has nights the night audit has not posted yet;
	# check-out posts them before it counts what is owed, so the board does
	# the same (and throws the postings away) rather than show a balance
	# that check-out then refuses.
	today = getdate(nowdate())
	due_out = [n for n, r in resv.items() if r.status == "Checked In"
	           and r.check_out_date and getdate(r.check_out_date) <= today]
	unavailable: set = set()
	if due_out:
		projected, unavailable = _checkout_projection(due_out)
		folios.update(projected)
	from kamra.fixed_charges import booked_upsell_totals
	from kamra.ledger import _currency_places, _money, _round_currency, round_money
	warnings = {}
	expected = [n for n, r in resv.items() if r.status not in ("Cancelled", "No Show")
	            and not (n in folios and r.status in ("Checked In", "Checked Out"))]
	upsells = booked_upsell_totals(expected, warnings=warnings)
	out = {}
	for name, res in resv.items():
		folio = folios.get(name)
		places = max(_currency_places(res.get("property")), 2)
		total_booked = float(res.amount_after_tax or 0)
		if name in upsells:
			total_booked = round_money(_money(total_booked) + upsells[name], res.property)
		adv = float(res.advance_paid or 0)
		ended = res.status in ("No Show", "Cancelled")
		if folio and (ended or res.status in ("Checked In", "Checked Out")):
			m = {"total": float(folio.total), "paid": float(folio.paid),
			     "due": float(folio.due), "has_folio": True, "source": "folio"}
		elif ended:
			m = {"total": 0.0, "paid": adv, "due": 0.0, "has_folio": False,
			     "source": "none"}
			if adv > 0:
				m["refund_due"] = adv
		elif folio:
			paid = float(folio.paid)
			m = {"total": total_booked, "paid": paid,
			     "due": max(0.0, _round_currency(_money(total_booked) - _money(paid), places)),
			     "has_folio": True, "source": "booking"}
		else:
			m = {"total": total_booked, "paid": adv,
			     "due": max(0.0, _round_currency(_money(total_booked) - _money(adv), places)),
			     "has_folio": False, "source": "booking"}
		# the posted figures stand in: check-out's own sheet says why
		m["projection_unavailable"] = name in unavailable or name in warnings
		if name in warnings:
			m["balance_warning"] = warnings[name]
		out[name] = m
	return out


def _guest_folio_sums(names: list) -> dict:
	"""Guest-folio total / paid / balance per reservation."""
	if not names:
		return {}
	sums = {row.reservation: row for row in frappe.db.sql(
		"""
		SELECT reservation,
		       COALESCE(SUM(grand_total), 0) AS total,
		       COALESCE(SUM(payments_total), 0) AS paid,
		       COALESCE(SUM(balance), 0) AS due
		FROM `tabFolio`
		WHERE reservation IN %(names)s AND folio_type = 'Guest'
		GROUP BY reservation
		""",
		{"names": list(names)}, as_dict=True,
	)}

	from kamra.folio import credit_note_positions, sales_invoice_field
	if sums and sales_invoice_field():
		linked = frappe.get_all("Folio", filters={
			"reservation": ("in", list(sums)), "folio_type": "Guest", "sales_invoice": ("is", "set"),
		}, fields=["name", "property", "reservation", "balance", "grand_total", "sales_invoice"], limit=0)
		by_property = {}
		for row in linked:
			by_property.setdefault(row.property, []).append(row)
		from kamra.ledger import _money
		for prop, rows in by_property.items():
			for row, pos in zip(rows, credit_note_positions(rows, prop, read_note_numbers=False), strict=True):
				sums[row.reservation].due = (_money(sums[row.reservation].due)
				                             + _money(pos["settlement_balance"]) - _money(row.balance))
	return sums


PROJECTION_ERROR = "Kamra: check-out balance projection"


def _checkout_projection(names: list) -> tuple[dict, set]:
	"""Guest-folio sums as they will stand at check-out: every remaining
	night posted by the same writer check-out uses (post_remaining_nights),
	inside a savepoint that is rolled back. Nothing is kept - not the
	charges, the ledger lines, nor the realtime pings their saves queue -
	so this is a read.

	Returns (sums, unavailable): a stay whose nights could not be posted
	keeps its posted figures and is named in `unavailable`. The boards poll
	this every 30 seconds, so a failure is logged once per stay, business
	date and error class, not on every poll."""
	from kamra.business_date import get_business_date
	from kamra.folio import post_remaining_nights

	db = frappe.db
	queues = (db.before_commit, db.after_commit, db.after_rollback)
	saved = [list(q._functions) for q in queues]
	had_log = hasattr(frappe.local, "_realtime_log")
	saved_log = list(getattr(frappe.local, "_realtime_log", None) or [])
	sp = "kamra_checkout_projection"
	failed: dict = {}
	sums: dict = {}
	db.savepoint(sp)
	try:
		for name in names:
			res = frappe.get_doc("Reservation", name)
			db.savepoint(f"{sp}_stay")
			try:
				post_remaining_nights(res)
			except Exception as e:
				db.rollback(save_point=f"{sp}_stay")
				failed[name] = (res.property, type(e).__name__, frappe.get_traceback())
		ok = [n for n in names if n not in failed]
		sums = _guest_folio_sums(ok)
	finally:
		db.rollback(save_point=sp)
		for q, fns in zip(queues, saved):
			q._functions.clear()
			q._functions.extend(fns)
		if had_log:
			frappe.local._realtime_log = saved_log
		elif hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
	for name, (prop, error, trace) in failed.items():
		title = f"{PROJECTION_ERROR} {get_business_date(prop)} {error}"
		if frappe.db.exists("Error Log", {"reference_doctype": "Reservation",
		                                  "reference_name": name, "method": title}):
			continue
		frappe.log_error(title=title, message=trace,
		                 reference_doctype="Reservation", reference_name=name)
	return sums, set(failed)


def _stay_balance(reservation: str) -> dict:
	"""_stay_balances for one booking."""
	return _stay_balances([reservation]).get(reservation) or {
		"total": 0.0, "paid": 0.0, "due": 0.0, "has_folio": False,
		"source": "none"}


@frappe.whitelist()
@require_roles("Front Desk", "Night Auditor", "Kamra Agent", "Finance", "Revenue Manager", reject_blank_property=True)
def front_desk_snapshot(property: str | None = None, date: str | None = None):
	"""Everything the front desk needs for one day, in one call."""
	from kamra.authz import assert_property_access
	from kamra.business_date import get_business_date
	from kamra.movements import completed_on, departure_state
	if property is None:
		props = my_properties()
		if len(props) != 1:
			frappe.throw(_("Select a property to view its business day."))
		property = props[0]["name"]
		assert_property_access(property)
	business_date = get_business_date(property)
	date = str(date or business_date)
	res_filters = {"property": property, "check_in_date": date, "status": "Confirmed"}
	inh_filters = {"property": property, "status": "Checked In"}
	room_filters = {"property": property}

	res_fields = [
		"name", "guest_name", "room_type", "room", "status", "source",
		"check_in_date", "check_out_date", "nights", "adults", "children",
		"special_requests", "channel", "precheckin_status", "eta",
		"precheckin_token", "booked_by_name", "booked_by_phone",
		"booker_relation", "contact_preference", "company",
	]

	arrivals = frappe.get_all(
		"Reservation", filters=res_filters, fields=res_fields,
		order_by="creation asc",
	)
	in_house = frappe.get_all(
		"Reservation", filters=inh_filters, fields=res_fields,
		order_by="room asc",
	)

	departures = [r for r in in_house if departure_state(r, date) == "due_today"]
	overdue = [r for r in in_house if departure_state(r, date) == "overdue"]
	stay = frappe.qb.DocType("Reservation")
	completed = (frappe.qb.from_(stay).select(*(stay[field] for field in res_fields))
	             .where((stay.property == property) & completed_on(stay, date, date))
	             .orderby(stay.room).run(as_dict=True))

	# payment state per stay - the same rules as the reservation drawer
	all_rows = arrivals + in_house + completed
	money = _stay_balances([r.name for r in all_rows])
	show_precheckin = frappe.db.get_value("Property", property, "show_online_precheckin_completion")
	for r in all_rows:
		m = money.get(r.name) or {}
		r["pre_checked_in"] = bool(show_precheckin and r.precheckin_status in ("Submitted", "Verified"))
		r["paid_total"] = m.get("paid", 0.0)
		r["balance_warning"] = m.get("balance_warning")
		r["balance_due"] = None if r["balance_warning"] else m.get("due", 0.0)
	rooms = frappe.get_all(
		"Room",
		filters=room_filters,
		fields=[
			"name", "room_number", "room_type", "floor",
			"housekeeping_status", "occupancy_status",
		],
		order_by="room_number asc",
	)

	numbers = {r.name: r.room_number for r in rooms}
	for row in all_rows:
		row["room_number"] = numbers.get(row.room)

	minutes = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(minutes_saved), 0)
		FROM `tabAgent Action Log`
		WHERE DATE(creation) >= %(since)s
		""",
		{"since": add_days(date, -30)},
	)[0][0]

	from kamra.dashboards import room_discrepancies
	from kamra.room_statistics import forecast_nights

	tonight_rows = forecast_nights(property, date, 1)

	return {
		"date": date,
		# an arrival due on or before it can be marked a no-show at the desk
		"business_date": business_date,
		"departures_due": departures,
		"departures_overdue": overdue,
		"checked_out": completed,
		"arrivals": arrivals,
		"departures": departures,
		"in_house": in_house,
		"rooms": rooms,
		"tonight": tonight_rows[0] if tonight_rows else None,
		"room_discrepancies": room_discrepancies(property),
		"minutes_saved_30d": float(minutes or 0),
	}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent", "Finance", "Revenue Manager")
def find_reservations(property: str, query: str | None = None,
                      status: str | None = None, limit: int = 20):
	"""Search reservations by guest name, room number, or reference - optionally
	filtered by status. The way to resolve a room number or a name to an actual
	reservation before acting on it."""
	filters = {"property": property}
	if status:
		filters["status"] = status
	or_filters = None
	if query and query.strip():
		q = f"%{query.strip()}%"
		or_filters = [
			["name", "like", q],
			["guest_name", "like", q],
			["room", "like", q],
		]
	from kamra.rooms import add_room_numbers
	rows = frappe.get_all(
		"Reservation",
		filters=filters,
		or_filters=or_filters,
		fields=[
			"name", "guest", "guest_name", "room", "room_type", "status",
			"check_in_date", "check_out_date", "nights", "adults", "children",
			"amount_after_tax", "advance_paid",
		],
		order_by="check_in_date desc",
		limit=int(limit or 20),
	)
	return add_room_numbers(rows, property)


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Revenue Manager", "Kamra Agent")
def find_invoices(property: str, query: str | None = None, limit: int = 8):
	"""Resolve an invoice number (or partial) to its folio and stay, so the
	command palette can jump straight from 'INV-KDP-26-00042' to the bill."""
	q = (query or "").strip()
	if not q:
		return []
	rows = frappe.get_all(
		"Folio",
		filters={"property": property, "invoice_number": ["like", f"%{q}%"]},
		fields=["name", "invoice_number", "reservation", "guest",
		        "guest_name", "grand_total", "status", "folio_type"],
		order_by="modified desc",
		limit=int(limit or 8),
	)
	return rows


STAY_INSTRUCTION_FOR = ("Front Desk", "Housekeeping", "F&B", "Concierge",
                         "Transport", "Maintenance", "Security")


def _stay_instruction_rows(reservation: str) -> list:
	from kamra.business_date import get_business_date
	from kamra.traces import _format_trace_row
	prop = frappe.db.get_value("Reservation", reservation, "property")
	bd = get_business_date(prop) if prop else nowdate()
	rows = frappe.get_all(
		"Stay Instruction",
		filters={"parent": reservation, "parenttype": "Reservation",
		         "parentfield": "instructions"},
		fields=["name", "parent", "department", "instruction", "status",
		        "trace_date", "trace_time", "trace_status", "activated_on",
		        "done_by", "done_on", "resolved_by", "resolved_at", "todo_ref",
		        "owner", "creation"],
		order_by="idx asc")
	return [_format_trace_row({**r, "property": prop}, bd) for r in rows]


@frappe.whitelist()
@require_roles("Front Desk", "Housekeeping", "Housekeeping Supervisor", "Night Auditor", "Finance", "F&B Manager", "Kamra Agent")
def stay_instructions(reservation: str):
	"""The special instructions / dated traces on a stay (a VIP amenity, a 6am
	wake-up, a no-feather pillow) - each for one department, Scheduled / Open /
	Overdue until someone marks it Done."""
	res_prop = frappe.db.get_value("Reservation", reservation, "property")
	if not res_prop:
		frappe.throw(_("Reservation {0} not found.").format(reservation),
		             frappe.DoesNotExistError)
	from kamra.crs import assert_property_access
	assert_property_access(res_prop)
	return _stay_instruction_rows(reservation)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Housekeeping Supervisor", "Night Auditor", "Finance", "F&B Manager", "Kamra Agent")
def add_stay_instruction(
	reservation: str,
	department: str,
	instruction: str,
	trace_date: str | None = None,
	trace_time: str | None = None,
):
	"""Add an instruction / dated trace to a stay for one department. Written
	as its own child row so it never re-saves (and re-validates) the whole booking."""
	from kamra.traces import add_trace
	out = add_trace(
		reservation=reservation,
		department=department,
		instruction=instruction,
		trace_date=trace_date,
		trace_time=trace_time,
	)
	return out["traces"]


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Housekeeping", "Housekeeping Supervisor", "Night Auditor", "Finance", "F&B Manager", "Kamra Agent")
def set_stay_instruction_status(reservation: str, row: str, status: str, note: str | None = None):
	"""Mark one instruction / trace Done (stamping who and when and closing any
	linked ToDo), or reopen it."""
	from kamra.traces import resolve_trace
	out = resolve_trace(reservation=reservation, row=row, status=status, note=note)
	return out["traces"]


def _checkin_backfill(res) -> list[dict]:
	"""Soft-required check-in steps still open (Checked In or Confirmed).
	Empty when nothing applies or everything is done / skipped."""
	if res.status not in ("Confirmed", "Checked In"):
		return []
	from kamra.checkin import evaluate, soft_pending
	steps, _ctx = evaluate(res)
	return [{"step": s["step_key"], "title": s["title"], "tip": s.get("tip") or ""}
	        for s in soft_pending(steps)]


def _detail_rate_plans(res) -> list[dict]:
	"""The plans Amend stay can move a stay to (OPERA Stay Details' Rate
	Code list): the property's enabled non-tariff plans, and the stay's own
	when it has since been disabled, so the picker can still show where it is.
	Contract-tariff stays keep their locked tariff and cannot switch rate plans
	in Amend stay, so they return no selectable list."""
	from kamra.channel_manager import _is_tariff_owned_stay, _rate_plan_has_tariff
	if _is_tariff_owned_stay(res):
		return []
	current = res.rate_plan
	fields = ["name", "rate_plan_name", "code", "rate_category", "meal_plan_policy", "default_meal_plan"]
	plans = [
		p for p in frappe.get_all(
			"Rate Plan", filters={"property": res.property, "disabled": 0},
			fields=fields, order_by="rate_plan_name asc, name asc",
		)
		if not _rate_plan_has_tariff(p["name"])
	]
	if current and all(p["name"] != current for p in plans):
		own = frappe.db.get_value("Rate Plan", current, fields, as_dict=True)
		if own:
			plans.insert(0, own)
	return plans


@frappe.whitelist()
@require_roles("Front Desk", "Night Auditor", "Kamra Agent", "Finance", "Revenue Manager")
def reservation_detail(reservation: str):
	"""Everything about one booking in a single call - stay, money, guest,
	booker and the actions currently available. Powers the reservation drawer."""
	from kamra.business_date import get_business_date
	from kamra.folio import active_billing_contract, charged_nights
	from kamra.kamra.doctype.reservation.reservation import uses_member_rooms
	from kamra.pricing import effective_rate_currency, property_currency, saved_contract_tariff
	from kamra.settings import get_setting
	from kamra.shares import share_summary
	res = frappe.get_doc("Reservation", reservation)
	night_charged = set(charged_nights(res.name)) if res.get("night_rates") else set()
	home_cur = property_currency(res.property)
	saved_ct = saved_contract_tariff(res)
	rate_cur = effective_rate_currency(res.property, contract_tariff=saved_ct, rate_plan=res.rate_plan)
	tariff_inner = (
		saved_ct.get("tariff")
		if isinstance(saved_ct, dict) and isinstance(saved_ct.get("tariff"), dict)
		else None
	)
	fx_rate = flt(tariff_inner.get("fx_rate")) if tariff_inner else 0.0
	agreed_override = saved_ct.get("agreed_override") if isinstance(saved_ct, dict) else None
	desk_agreed = saved_ct.get("desk_agreed") if isinstance(saved_ct, dict) else None

	# guest identity + stay history
	guest = None
	if res.guest:
		g = frappe.db.get_value(
			"Guest", res.guest,
			["name", "full_name", "phone", "email", "vip", "blacklisted"],
			as_dict=True,
		)
		if g:
			g["stays"] = frappe.db.count("Reservation", {
				"guest": res.guest, "status": ("in", ["Checked In", "Checked Out"])})
			g["last_stay"] = frappe.db.get_value(
				"Reservation", {"guest": res.guest, "status": "Checked Out",
				                "name": ("!=", res.name)},
				"check_out_date", order_by="check_out_date desc")
			guest = g

	money = _stay_balance(res.name)
	# the drawer's "Open folio" link - the newest guest folio (a
	# part-settled stay has several; the fresh one is the open one)
	folio = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest"},
		["name"], as_dict=True, order_by="creation desc")

	fx_residual = False
	if folio and fx_rate and rate_cur != home_cur:
		from kamra.folio import reference_currency, settlement_balance
		from kamra.ledger import _money
		bill = frappe.get_doc("Folio", folio.name)
		if bill.status == "Open" and bill.balance:
			ref = reference_currency(res, grand_total=bill.grand_total, balance=bill.balance,
			                         charges=bill.charges, payments=bill.payments,
			                         adjustment=_money(settlement_balance(bill)) - _money(bill.balance)) or {}
			drift = ref.get("fx_rate_diff_reference")
			fx_residual = bool(ref.get("home_balance") and drift and (
				not ref.get("balance_reference") or abs(ref["balance_reference"] + drift) < 1e-8))

	booker = None
	if res.booked_by_name:
		booker = {
			"name": res.booked_by_name, "phone": res.booked_by_phone,
			"relation": res.booker_relation,
			"contact_preference": res.contact_preference,
		}

	cancellation = None
	if res.get("cancellation_number") or res.status == "Cancelled":
		cancellation = {
			"reason": res.get("cancellation_reason"),
			"note": res.get("cancellation_note"),
			"number": res.get("cancellation_number"),
			"fee": float(res.get("cancellation_fee") or 0),
			"cancelled_on": res.get("cancelled_on"),
		}

	# a stay in a group: the desk can check the whole group in from here
	group = None
	if res.get("group_booking"):
		group = {
			"name": res.group_booking,
			"group_name": frappe.db.get_value("Group Booking", res.group_booking, "group_name"),
			"rooms": frappe.db.count("Reservation", {
				"group_booking": res.group_booking,
				"status": ("in", ["Confirmed", "Checked In", "Checked Out"])}),
			"to_check_in": frappe.db.count("Reservation", {
				"group_booking": res.group_booking, "status": "Confirmed"}),
		}

	CHANNEL_REVIEW_REASONS = {
		"channel.modify_needs_review": "update_not_applied",
		"channel.cancel_needs_review": "update_not_applied",
		"channel.modify_discount_removed": "discount_removed",
		"channel.modify_discount_review": "discount_review",
		"channel.restriction_mismatch": "restriction_mismatch",
	}
	channel_review_needed = int(res.get("channel_review_needed") or 0)
	channel_reviews = []
	if channel_review_needed:
		last_cleared = frappe.db.get_value(
			"Agent Action Log",
			{"reference_doctype": "Reservation", "reference_name": res.name,
			 "action_type": "channel.review_cleared"},
			"creation", order_by="creation desc")
		review_filters = {
			"reference_doctype": "Reservation",
			"reference_name": res.name,
			"action_type": ("in", list(CHANNEL_REVIEW_REASONS)),
		}
		if last_cleared:
			review_filters["creation"] = (">", last_cleared)
		channel_reviews = [
			{"name": row.name, "action_type": row.action_type,
			 "reason": CHANNEL_REVIEW_REASONS.get(row.action_type, "update_not_applied"),
			 "rationale": row.rationale, "executed_at": _dt(row.executed_at or row.creation)}
			for row in frappe.get_all(
				"Agent Action Log", filters=review_filters,
				fields=["name", "action_type", "rationale", "executed_at", "creation"],
				order_by="creation desc", limit_page_length=10)
		]
	channel_review_reason = (
		(res.get("channel_review_reason")
		 or (channel_reviews[0]["reason"] if channel_reviews else "update_not_applied"))
		if channel_review_needed else None
	)

	night_details = [
		{"date": str(n.stay_date), "rate": float(n.rate or 0),
		 "demand_premium_pct": float(n.demand_premium_pct or 0),
		 "base_rate": float(n.get("base_rate") or n.rate or 0),
		 "discount_amount": float(n.get("discount_amount") or 0),
		 "discount_type": n.get("discount_type") or None,
		 "discount_value": float(n.get("discount_value") or 0),
		 "discount_currency": n.get("discount_currency") or None,
		 # the night's own reason (Daily Details); blank follows the stay
		 "discount_reason": n.get("discount_reason") or None,
		 **_entry_figures(res.property, n),
		 **_booked_contract_discount_fields(res, saved_ct, n),
		 # already on the folio: its discount is settled there (a folio
		 # allowance), so the Daily Details editor leaves it alone
		 "charged": str(n.stay_date) in night_charged}
		for n in (res.get("night_rates") or [])]
	first_contract_night = next((nr for nr in night_details if nr.get("contract_currency")), None)

	from kamra.rooms import add_room_numbers
	room_number = add_room_numbers([{"room": res.room}], res.property)[0]["room_number"]

	from kamra.refunds import pending_status
	pending = []
	if res.status == "Checked Out":
		for guest_bill in frappe.get_list("Folio", filters={"reservation": res.name, "folio_type": ["not in", ["Group", "Company"]]},
		                                 fields=["name", "property"], limit_page_length=0):
			pending.extend(pending_status(guest_bill))

	from kamra.reservation_state import DEFAULT_HOLD_MINUTES, MAX_HOLD_MINUTES
	return {
		"name": res.name,
		"pending_refunds": pending,
		**active_billing_contract(res),
		"property_currency": home_cur,
		"rate_currency": rate_cur,
		**({"agreed_override": agreed_override} if agreed_override else {}),
		**({"desk_agreed": desk_agreed} if desk_agreed else {}),
		**({
			"agreed_currency": res.get("agreed_currency"),
			"agreed_amount": flt(res.get("agreed_amount")),
			"agreed_basis": res.get("agreed_basis") or None,
			"agreed_fx_rate": flt(res.get("agreed_fx_rate")),
			"agreed_fx_date": str(res.get("agreed_fx_date") or "") or None,
		} if res.get("agreed_currency") else {}),
		"group": group,
		"share": share_summary(res) if res.has_permission("read") else None,
		"walk_protected": _walk_protected(res),
		"relocation": {"property": res.relocated_property, "reason": res.relocation_reason,
		               "cost_minor": res.relocation_cost_minor, "currency": res.relocation_currency,
		               "reference": res.relocation_recovery_reference} if res.walked else None,
		"status": res.status,
		"hold_expires_on": _dt(res.get("hold_expires_on")) if res.get("hold_expires_on") else None,
		"hold_minutes": int(get_setting(res.property, "hold_minutes") or DEFAULT_HOLD_MINUTES),
		"hold_max_minutes": MAX_HOLD_MINUTES,
		"hold_release_fee_policy": get_setting(res.property, "hold_release_fee_policy") or "No fee",
		"source": res.source,
		"channel": res.channel,
		"channel_review_needed": channel_review_needed,
		"channel_review_reason": channel_review_reason,
		"channel_reviews": channel_reviews,
		"booking_type": res.booking_type,
		"property": res.property,
		"check_in_date": res.check_in_date,
		"check_out_date": res.check_out_date,
		"nights": res.nights,
		"adults": res.adults,
		"children": res.children,
		"room": res.room,
		"room_number": room_number,
		"room_type": res.room_type,
		"original_room_type": res.get("original_room_type") or res.room_type,
		"room_type_to_charge": res.get("room_type_to_charge") or res.room_type,
		"room_type_to_charge_name": frappe.db.get_value(
			"Room Type", res.get("room_type_to_charge") or res.room_type, "room_type_name"),
		"upgrade_type": res.get("upgrade_type") or "None",
		"upgrade_reason": res.get("upgrade_reason"),
		"upgrade_approved_by": res.get("upgrade_approved_by"),
		"room_type_name": frappe.db.get_value(
			"Room Type", res.room_type, "room_type_name") if res.room_type else None,
		# the plan's label ("Breakfast"), not its internal ID
		"meal_plan_name": (frappe.db.get_value(
			"Meal Plan", res.meal_plan, "label") or res.meal_plan)
			if res.meal_plan else None,
		"meal_plan": res.meal_plan,
		"rate_plan": res.rate_plan,
		"rate_plan_name": (
			frappe.db.get_value("Rate Plan", res.rate_plan, "rate_plan_name")
			or (
				res.rate_plan[len(res.property) + 1:]
				if res.property and res.rate_plan.startswith(f"{res.property}-")
				else res.rate_plan
			)
		) if res.rate_plan else None,
		"rate_category": res.get("rate_category") or None,
		"rate_plans": _detail_rate_plans(res),
		"special_requests": res.special_requests,
		"eta": res.eta,
		"late_arrival": int(res.get("late_arrival") or 0),
		# who is in the room and when each arrived / left (names only here;
		# IDs stay on the registration card)
		"occupants": [{"full_name": o.full_name, "arrived_at": _dt(o.get("arrived_at")),
		               "left_at": _dt(o.get("left_at"))}
		              for o in (res.get("occupants") or [])],
		"booked_check_out_date": str(res.get("booked_check_out_date") or "") or None,
		"early_departure_reason": res.get("early_departure_reason"),
		# the nightly rates confirmed at booking - what the folio bills
		"night_rates": night_details,
		# the desk's discount on the stay (each night's own is on its row)
		"discount": {
			"discount_type": res.get("discount_type") or None,
			"discount_value": flt(res.get("discount_value")),
			"discount_currency": res.get("discount_currency") or None,
			"discount_reason": res.get("discount_reason") or None,
			"fixed_rate": cint(res.get("fixed_rate")),
			"rate_currency": rate_cur,
			"property_currency": home_cur,
			**({"fx_rate": fx_rate} if fx_rate else {}),
			**({
				"contract_base_nightly": first_contract_night["contract_base_rate"],
				"contract_discount_amount": first_contract_night["contract_discount_amount"],
				"contract_net_nightly": first_contract_night["contract_rate"],
			} if first_contract_night else {}),
		},
		"precheckin_status": res.precheckin_status,
		"precheckin_token": res.get("precheckin_token"),
		# the scan itself is never in this payload - id_document is only the
		# private path, fetched separately through id_document_image so one
		# role gate governs who ever sees the picture
		"id_document": res.get("id_document"),
		"id_document_source": res.get("id_document_source"),
		"id_document_on": str(res.get("id_document_on") or "") or None,
		"id_document_discarded": res.get("id_document_discarded") or 0,
		"precheckin_verified_by": res.get("precheckin_verified_by"),
		"precheckin_verified_on": str(res.get("precheckin_verified_on") or "") or None,
		"amount_after_tax": float(res.amount_after_tax or 0),
		"advance_paid": float(res.advance_paid or 0),
		"company": res.company,
		"travel_agent": res.travel_agent,
		"folio_name": folio.name if folio else None,
		"fx_residual": fx_residual,
		"can_adjust_charged_nights": get_setting(res.property, "charged_night_rate_change") == "Post the difference today",
		"money": money,
		"deposit": _deposit_state(res),
		"security_deposit": _security_deposit_state(res),
		"guest": guest,
		"booker": booker,
		"cancellation": cancellation,
		"actions": {
			"can_check_in": res.status == "Confirmed" and (
				bool(res.room) or bool(res._composite_members()) or uses_member_rooms(res.property, res.room_type)),
			"can_check_out": res.status == "Checked In",
			"can_cancel": res.status in ("Confirmed", "Checked In", "Held", "Pending Payment"),
			# an arrival due on or before the business date (eod_mark_no_show)
			"can_no_show": res.status == "Confirmed"
			and getdate(res.check_in_date) <= getdate(get_business_date(res.property)),
			"can_quote": res.status in _QUOTE_STATUSES,
			"can_amend": res.status in ("Confirmed", "Checked In", "Held", "Pending Payment"),
			"can_confirm_hold": res.status in ("Held", "Pending Payment"),
			"can_extend_hold": res.status in ("Held", "Pending Payment"),
			"can_release_hold": res.status in ("Held", "Pending Payment"),
			# may fix a rate over a plan that takes no discount (_can_set_rate)
			"can_set_rate": _can_set_rate(),
			# undo checkout: same business day only (reinstate_checkout)
			"can_reinstate": res.status == "Checked Out" and bool(res.get("check_out_business_date"))
			and str(res.check_out_business_date) == str(get_business_date(res.property)),
			# undo check-in: same business day, nothing on the bill (reverse_check_in)
			"can_reverse_check_in": res.status == "Checked In"
			and not _reverse_check_in_blocker(res),
		},
		# Warnings are NOT capabilities, and they live apart on purpose. A
		# missing ID must never appear in `actions` - the guest is standing
		# at the desk with a physical card, and no arrival gets blocked over
		# an upload that didn't happen. The desk sees it and decides.
		"warnings": {
			"id_document_missing": not res.get("id_document")
			and not res.get("id_document_discarded"),
			"id_unverified": res.precheckin_status == "Submitted",
			"channel_review_needed": bool(channel_review_needed),
		},
		"checkin_backfill": _checkin_backfill(res),
		"business_date": str(get_business_date(res.property)),
		"traces": _stay_instruction_rows(res.name),
		"alerts": _reservation_alert_summary(res),
		# the reason-code categories the screen offers (the property's settings)
		"reason_categories": {"discount": discount_reason_categories(res.property),
		                      "agreed_rate": agreed_rate_reason_categories(res.property)},
	}


def _reservation_alert_summary(res) -> dict:
	from kamra.traces import alert_summary, check_point_alerts
	items = check_point_alerts(
		"Reservation", res.property, reservation=res.name, guest=res.guest
	)
	return alert_summary(items)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def upload_id_document(reservation: str, data: str):
	"""Capture the guest's ID at the counter, when they never uploaded one.

	Same storage as the guest path, different gate: there the token proves
	ownership, here @require_roles does. This exists so that "never block
	check-in" has somewhere to go - the desk flags a missing document, then
	fixes it in the same breath instead of turning the guest away."""
	from kamra.id_documents import store_id_document

	res = frappe.get_doc("Reservation", reservation)
	store_id_document(res, data, source="Desk")
	from kamra.savings import log_action
	log_action("id_document_capture", "Reservation", res.name, res.property,
	           minutes_saved=1,
	           rationale=f"ID captured at the desk for {res.guest_name}")
	return {"ok": True}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def id_document_image(reservation: str):
	"""The ID scan as a data URL, for the desk to eyeball.

	Why not just point an <img> at the /private/files/ URL: Frappe would
	authorise that through File.has_permission -> the Reservation's own
	doctype permissions. On a site whose Custom DocPerm rows omit Front Desk
	(as ours do - any custom perm on a doctype REPLACES all its standard
	perms), that check says no, and the desk gets a broken image while a
	Hotel Admin sees it. Kamra's authorization has always lived on the
	endpoint rather than the doctype (see authz.py), so the image is served
	the same way as everything else here: one gate, one rule, works for
	every role the app actually grants.
	"""
	import base64

	url = frappe.db.get_value("Reservation", reservation, "id_document")
	if not url:
		frappe.throw("No ID document on this booking.")
	name = frappe.db.get_value("File", {
		"attached_to_doctype": "Reservation", "attached_to_name": reservation,
		"attached_to_field": "id_document",
	})
	if not name:
		frappe.throw("That ID document is no longer stored.")
	content = frappe.get_doc("File", name).get_content()
	return {
		"data": "data:image/jpeg;base64," + base64.b64encode(content).decode(),
		"captured_on": str(frappe.db.get_value("Reservation", reservation,
		                                       "id_document_on") or ""),
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def verify_precheckin(reservation: str):
	"""The desk has held the document against the human and agrees.

	This is the write that finally makes precheckin_status="Verified" real -
	the enum has existed since pre-arrival check-in shipped and no code path
	ever set it. precheckin_submit already refuses to touch a Verified
	booking, so the guest is locked out of rewriting a checked card the
	moment this lands; that guard was clearly written for this."""
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	if res.precheckin_status != "Submitted":
		frappe.throw(frappe._("Only a submitted pre-check-in can be verified."))
	frappe.db.set_value("Reservation", res.name, {
		"precheckin_status": "Verified",
		"precheckin_verified_by": frappe.session.user,
		"precheckin_verified_on": frappe.utils.now_datetime(),
	})
	from kamra.savings import log_action
	log_action("verify_precheckin", "Reservation", res.name, res.property,
	           minutes_saved=2,
	           rationale=f"Desk verified {res.guest_name}'s ID against the document")
	return {"ok": True, "status": "Verified"}


@frappe.whitelist()
@require_roles("Front Desk", "Night Auditor", "Kamra Agent")
def checkin_context(reservation: str):
	"""Everything the check-in flow needs in one round trip: how complete
	the guest's registration is, the assigned room - or the allocator's
	suggestion plus every room the desk may hand over instead."""
	res = frappe.get_doc("Reservation", reservation)
	guest = frappe.get_doc("Guest", res.guest) if res.guest else None

	room_assigned = None
	if res.room:
		room_assigned = frappe.db.get_value(
			"Room", res.room,
			["name", "room_number", "housekeeping_status"], as_dict=True)

	# a whole villa with no Room of its own takes the property's member
	# rooms at check-in, so the desk checks it in as one unit. A villa type
	# with its own rooms gets the normal picker (one unit per stay).
	from kamra.kamra.doctype.reservation.reservation import (
		entire_place_rooms, uses_member_rooms)
	entire_place = None
	if not res.room:
		members = res._composite_members()
		if not members and uses_member_rooms(res.property, res.room_type):
			members = entire_place_rooms(res.property, res.room_type)
		if members:
			entire_place = {"rooms": [r.room_number or r.name for r in members]}

	suggestion = None
	rooms = []
	if not res.room and not entire_place and res.status == "Confirmed":
		rooms = [
			{"name": r["name"], "room_number": r["room_number"],
			 "housekeeping_status": r["housekeeping_status"]}
			for r in available_rooms(res.property, res.room_type,
			                         res.check_in_date, res.check_out_date,
			                         group_booking=res.group_booking,
			                         ready_now=1)]
		from kamra.allocation import suggest_allocation
		for p_ in suggest_allocation(
				res.property, str(res.check_in_date))["proposals"]:
			if p_["reservation"] == res.name:
				suggestion = {
					"room": p_["suggested_room"],
					"room_number": p_["room_number"],
					"why": p_["why"],
					"needs_review": p_["needs_review"],
				}
				break

	from kamra.business_date import get_business_date
	from kamra.checkin import room_readiness_policy
	policy = room_readiness_policy(res.property)
	return {
		"business_date": str(get_business_date(res.property)),
		"checkin_room_readiness": policy["policy"],
		"requires_inspection": int(policy["requires_inspection"]),
		"reservation": {
			"name": res.name, "status": res.status,
			"guest": res.guest, "guest_name": res.guest_name,
			"room_type": res.room_type,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name"),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"adults": res.adults, "children": res.children,
			"planned_check_in_time": str(res.get("planned_check_in_time") or ""),
			"vip": frappe.db.get_value("Guest", res.guest, "vip")
			       if res.guest else 0,
		},
		"readiness": {
			"phone": bool(guest and guest.get("phone")),
			"email": bool(guest and guest.get("email")),
			"id_on_file": bool(guest and guest.get("id_file")),
			"address_on_file": bool(guest and guest.get("address_proof_file")),
			"precheckin_status": res.get("precheckin_status") or "Not sent",
			"link_sent": bool(res.get("precheckin_link_sent")),
		},
		"room_assigned": room_assigned,
		"entire_place": entire_place,
		"suggestion": suggestion,
		"rooms": rooms,
	}


@frappe.whitelist()
@scrub_pin_arguments
@require_roles("Front Desk", "Night Auditor", "Kamra Agent")
def check_in(reservation: str, room: str | None = None,
             waive_early_checkin_reason: str | None = None,
             supervisor_user: str | None = None, supervisor_pin: str | None = None,
             dirty_room_reason: str | None = None,
             dirty_room_supervisor_user: str | None = None,
             dirty_room_supervisor_pin: str | None = None):
	"""Check the guest in: the last step of the guided check-in.

	Hard gate: a room must be assigned (or passed here), the arrival date
	must be on or before the property's open business date (KMR-CHK-002),
	and under Require ready the room must be ready or approved by a
	supervisor with their PIN and a reason (KMR-CHK-001 / KMR-CHK-003).
	Soft-required steps (ID, deposit, registration card, …) may still be
	open — the desk is warned and finishes them later."""
	return _check_in(
		reservation,
		room=room,
		waive_early_checkin_reason=waive_early_checkin_reason,
		supervisor_user=supervisor_user,
		supervisor_pin=supervisor_pin,
		dirty_room_reason=dirty_room_reason,
		dirty_room_supervisor_user=dirty_room_supervisor_user,
		dirty_room_supervisor_pin=dirty_room_supervisor_pin,
	)


def _check_in(reservation: str, room: str | None = None,
              waive_early_checkin_reason: str | None = None,
              supervisor_user: str | None = None, supervisor_pin: str | None = None,
              dirty_room_reason: str | None = None,
              dirty_room_supervisor_user: str | None = None,
              dirty_room_supervisor_pin: str | None = None,
              *, _skip_arrival_date_guard: bool = False,
              _room_ready_override: dict | None = None):
	doc = frappe.get_doc("Reservation", reservation)
	assert_property_access(doc.property)
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(doc.property)
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	if doc.status == "Checked In":
		if room and room != doc.room:
			frappe.throw(_("Use Move Room to change a checked-in reservation's room."))
		return {"ok": True, "reservation": doc.name, "room": doc.room,
		        "checked_in_by": doc.get("checked_in_by")}
	from kamra.checkin import (
		after_check_in,
		assert_arrival_date_ready,
		assert_ready,
		assert_room_ready,
		early_checkin_fee,
		evaluate,
		log_dirty_room_override,
		post_early_checkin_fee,
		soft_pending,
	)
	if doc.status == "Confirmed" and not _skip_arrival_date_guard:
		assert_arrival_date_ready(doc)
	from kamra.traces import assert_no_blocking_alerts
	assert_no_blocking_alerts(
		"Check-In", doc.property, reservation=doc.name, guest=doc.guest
	)
	fee = early_checkin_fee(doc)
	waiver = (waive_early_checkin_reason or "").strip()
	approver = None
	if fee["amount"] and waiver:
		from kamra import approval_policy
		g = approval_policy.gate_existing(doc.property, "early_checkin_waiver",
			setting_on=fee["waiver_approval_required"], waive_when_off=True)
		if g.reason == "agent_origin":
			frappe.throw(_("Waiving the early check-in fee needs a manager at the hotel screen."), frappe.PermissionError)
		if g.required or supervisor_user or supervisor_pin:
			from kamra.authz import verify_supervisor
			approver = verify_supervisor(
				doc.property, supervisor_user, supervisor_pin, requester=frappe.session.user,
				amount=fee["amount"], currency=fee["currency"], action="early_checkin_fee_waiver",
				reference_doctype="Reservation", reference_name=doc.name, reason=waiver)
		if g.waived and not approver:
			approval_policy.record_waiver(g, property=doc.property, action="early_checkin_fee_waiver",
				reference_doctype="Reservation", reference_name=doc.name, reason_code=None, reason=waiver,
				amount=fee["amount"], currency=fee["currency"], after={"approver": approver})
		doc.early_checkin_waived_reason = waiver
		doc.flags.kamra_room_move_audit = True
	dirty_override = _room_ready_override
	if doc.status == "Confirmed":
		assert_ready(doc, room=room)
		if dirty_override is None:
			dirty_override = assert_room_ready(
				doc,
				room or doc.room,
				supervisor_user=dirty_room_supervisor_user,
				supervisor_pin=dirty_room_supervisor_pin,
				reason=dirty_room_reason,
				log=False,
			)
	if room:
		doc.room = room
	if doc.status != "Checked In":
		# a contract whose plan fixes its exchange rate at check-in converts
		# at today's posting rate; the save re-locks the uncharged nights
		from kamra.pricing import relock_contract_fx_at_check_in
		relock_contract_fx_at_check_in(doc)
	doc.flags.kamra_check_in = True
	doc.status = "Checked In"
	doc.save()
	from kamra.savings import log_action
	if fee["amount"]:
		if waiver:
			log_action("early_checkin_fee_waived", "Reservation", doc.name, doc.property,
			           rationale=waiver, approver=approver, before_snapshot=fee)
		else:
			post_early_checkin_fee(doc, fee["amount"])
	if dirty_override:
		log_dirty_room_override(doc, dirty_override)
	if doc.room:
		where = frappe.db.get_value("Room", doc.room, "room_number") or doc.room
	else:
		where = doc.sellable_unit or "the whole villa"
	log_action("check_in", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name} into {where}")
	out = {"ok": True, "reservation": doc.name, "room": doc.room,
	       "checked_in_by": frappe.session.user}
	keys = after_check_in(doc)
	steps, _ctx = evaluate(doc)
	pending = soft_pending(steps)
	if pending:
		out["pending_backfill"] = [
			{"step": s["step_key"], "title": s["title"]} for s in pending]
	if keys:
		out["keys"] = keys
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def walk_in(property: str, room_type: str, room: str, check_out_date: str,
            guest_name: str, phone: str | None = None,
            guest: str | None = None, adults: int = 2, children: int = 0,
            meal_plan: str | None = None, voucher_code: str | None = None,
            company: str | None = None, id_type: str | None = None,
            rate_plan: str | None = None,
            id_number: str | None = None, nationality: str | None = None,
            payment_mode: str | None = None, payment_amount: float = 0,
            payment_reference: str | None = None, pin: str | None = None,
            idempotency_key: str | None = None,
            check_in_time: str | None = None,
            check_out_time: str | None = None,
            blacklist_override_reason: str | None = None,
            credit_override_reason: str | None = None,
            defer_check_in: int = 0,
            booked_via: str | None = None,
            ota_ref: str | None = None,
            ota_total: float = 0,
            ota_commission_pct: float | None = None, currency: str | None = None,
            quote_id: str | None = None, night_prices=None, extra_beds: int = 0,
            discount_type: str | None = None, discount_value: float = 0,
            discount_currency: str | None = None,
            discount_reason: str | None = None, night_discounts=None,
            fixed_rate: int = 0, supervisor_pin: str | None = None,
            supervisor_user: str | None = None, discount_note: str | None = None,
            comp_supervisor_user: str | None = None, comp_supervisor_pin: str | None = None,
            travel_agent: str | None = None,
            restriction_override_reason: str | None = None, restriction_supervisor_user: str | None = None,
            restriction_supervisor_pin: str | None = None, restriction_override_violations=None, staff_beneficiary: str | None = None,
            check_in_date: str | None = None,
            fixed_rate_amount=None, fixed_rate_currency=None, fixed_rate_basis=None,
            fixed_rate_reason_code=None, fixed_rate_note=None, salutation=None,
            fixed_rate_confirm_variance: int = 0, confirm_rate_variance: int = 0,
            dirty_room_reason: str | None = None,
            dirty_room_supervisor_user: str | None = None,
            dirty_room_supervisor_pin: str | None = None,
            shared_reference_reason: str | None = None):
	"""Walk-in in one step: book, register the ID, check into the chosen
	room and take the money - the counter flow that used to be four screens.

	defer_check_in=1 books, assigns the room and takes the money (as an
	advance) but leaves the stay Confirmed, so the desk finishes it in the
	guided check-in. Without it, check_in runs now (room is enough; other
	soft-required steps stay as backfill). The walk-in records the steps it
	does itself (room, who pays, the ID when given).

	It is the same writers chained (create_booking → check_in →
	add_folio_payment), inside one request, so it is all-or-nothing: a
	refused PIN or a room that just sold rolls the booking back too.
	Before 06:00 property time, yesterday is the arrival date if it is still
	open. Otherwise arrival is on the property's current calendar date.

	An OTA guest who books and arrives the same day is a walk-in booked
	via that site: booked_via / ota_ref / ota_total / ota_commission_pct
	work as in create_booking (the stay's source is then OTA). night_prices
	books nights at the desk's own prices, and discount_type /
	discount_value / discount_reason / night_discounts give the desk's
	discount (supervisor_user + supervisor_pin above the desk's limit), as in
	create_booking - priced before the money is taken."""
	from kamra.crs import assert_property_access
	from kamra.localization import (
		assert_payment_mode,
		tender_requires_reference,
		validate_id_type,
	)
	assert_property_access(property)

	amount = float(payment_amount or 0)
	if amount < 0:
		frappe.throw(_("Payment amount cannot be negative."))
	payment_reference = (payment_reference or "").strip() or None
	if amount:
		assert_payment_mode(property, payment_mode, currency, pack_only=True)
		if tender_requires_reference(property, payment_mode) and not payment_reference:
			frappe.throw(
				_(
					"KMR-PAY-002: {0} needs the payment reference (slip, approval or transaction number) "
					"before the booking is made. Nothing was booked."
				).format(payment_mode)
			)
	id_type = (id_type or "").strip() or None
	validate_id_type(property, id_type)

	from kamra.business_date import effective_walk_in_check_in
	arrival = effective_walk_in_check_in(property)
	if check_in_date is not None and check_in_date != arrival:
		frappe.throw(_("The walk-in arrival date has changed. Refresh and re-quote before booking."))
	check_in_date = arrival
	# a same-day check-out is a day-use walk-in (hourly), never the past
	if str(check_out_date) < check_in_date:
		frappe.throw(_("Check-out must be today (day use) or later ({0}).")
		             .format(check_in_date))

	r = frappe.db.get_value("Room", room, ["property", "room_type"],
	                        as_dict=True)
	if not r or r.property != property or r.room_type != room_type:
		frappe.throw(_("Room {0} is not a {1} room here.").format(
			room, room_type))

	# Money guards first, so a locked till refuses before anything is booked
	# rather than after the guest already holds a key.
	if amount:
		from kamra.authz import require_cashier_pin
		from kamra.cashier import require_open_session
		require_cashier_pin(property, pin)
		require_open_session(property)

	# Room readiness guard under property lock BEFORE creating any reservation (BUG-P1-02).
	dirty_override = None
	if not cint(defer_check_in):
		is_replay = bool(
			idempotency_key
			and frappe.db.exists("Reservation", {"property": property, "idempotency_key": idempotency_key})
		)
		if not is_replay:
			from kamra.checkin import assert_room_ready
			from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory

			lock_property_for_inventory(property)
			dirty_override = assert_room_ready(
				None,
				room,
				property=property,
				supervisor_user=dirty_room_supervisor_user,
				supervisor_pin=dirty_room_supervisor_pin,
				reason=dirty_room_reason,
				log=False,
			)

	booked = _create_booking(
		_allow_walk_in_arrival=True,
		fixed_rate_amount=fixed_rate_amount, fixed_rate_currency=fixed_rate_currency, fixed_rate_basis=fixed_rate_basis,
		fixed_rate_reason_code=fixed_rate_reason_code, fixed_rate_note=fixed_rate_note, salutation=salutation,
		fixed_rate_confirm_variance=fixed_rate_confirm_variance, confirm_rate_variance=confirm_rate_variance,
		property=property, room_type=room_type,
		check_in_date=check_in_date, check_out_date=check_out_date,
		guest_name=guest_name, phone=phone, guest=guest,
		adults=adults, children=children, meal_plan=meal_plan,
		rate_plan=rate_plan,
		voucher_code=voucher_code, company=company,
		booking_type="Corporate" if company else "Individual",
		source="Walk-in", room=room, assign_room=0, travel_agent=travel_agent,
		idempotency_key=idempotency_key,
		check_in_time=check_in_time, check_out_time=check_out_time,
		blacklist_override_reason=blacklist_override_reason,
		credit_override_reason=credit_override_reason,
		booked_via=booked_via, ota_ref=ota_ref, ota_total=ota_total,
		ota_commission_pct=ota_commission_pct, night_prices=night_prices,
		stay_details={"extra_beds": cint(extra_beds)} if extra_beds else None,
		discount_type=discount_type, discount_value=discount_value,
		discount_currency=discount_currency,
		discount_reason=discount_reason, night_discounts=night_discounts,
		fixed_rate=fixed_rate, supervisor_pin=supervisor_pin,
		supervisor_user=supervisor_user, discount_note=discount_note,
		comp_supervisor_user=comp_supervisor_user, comp_supervisor_pin=comp_supervisor_pin,
		staff_beneficiary=staff_beneficiary,
		restriction_override_reason=restriction_override_reason, restriction_supervisor_user=restriction_supervisor_user,
		restriction_supervisor_pin=restriction_supervisor_pin, restriction_override_violations=restriction_override_violations)
	reservation = booked["reservation"]
	folio_filter = {"reservation": reservation, "folio_type": "Guest"}

	if booked.get("idempotent_replay"):
		# a double-tap on the button: report what the first tap did
		return {
			"reservation": reservation, "room": booked["room"],
			"room_number": frappe.db.get_value(
				"Room", booked["room"], "room_number"),
			"folio": frappe.db.get_value("Folio", folio_filter),
			"idempotent_replay": 1,
		}

	raw_id_number = (id_number or "").strip() or None
	stored_id_number = None
	if raw_id_number:
		from kamra.localization import pack_for, store_id_number
		effective_id_type = id_type or frappe.db.get_value("Guest", booked["guest"], "id_type")
		stored_id_number = store_id_number(pack_for(property), effective_id_type, raw_id_number) or raw_id_number
	id_fields = {k: v for k, v in (("id_type", id_type),
	                               ("id_number", stored_id_number),
	                               ("nationality", (nationality or "").strip() or None)) if v}
	if id_fields:
		frappe.db.set_value("Guest", booked["guest"], id_fields)

	# what the walk-in counter did itself, recorded under this operator
	from kamra.checkin import record_step
	res_doc = frappe.get_doc("Reservation", reservation)
	reg_id_fields = {k: v for k, v in id_fields.items() if k in ("id_type", "id_number")}
	if reg_id_fields:
		from kamra.public_api import precheckin_registration
		reg = precheckin_registration(res_doc)
		merged_reg = {**reg, **reg_id_fields}
		if merged_reg != reg:
			payload = frappe.as_json(merged_reg)
			frappe.db.set_value(
				"Reservation",
				res_doc.name,
				"precheckin_registration",
				payload,
				update_modified=False,
			)
			res_doc.precheckin_registration = payload
	record_step(res_doc, "billing_check", "done", note="Walk-in",
	            payer="Company" if company else "Guest")
	if id_fields.get("id_number"):
		record_step(res_doc, "guest_ids", "done", note="Walk-in ID")

	if cint(defer_check_in):
		folio = None
		if amount:
			advance = record_advance(reservation, amount, mode=payment_mode,
			                       reference=payment_reference, pin=pin, currency=currency, quote_id=quote_id,
			                       shared_reference_reason=shared_reference_reason)
			folio, amount = advance["folio"], advance["paid"]
		return {
			"reservation": reservation, "room": room,
			"room_number": frappe.db.get_value("Room", room, "room_number"),
			"folio": folio or frappe.db.get_value("Folio", folio_filter),
			"checked_in": 0,
			"amount_after_tax": booked.get("amount_after_tax"),
			"paid": amount,
			**({"credit_warning": booked["credit_warning"]}
			   if booked.get("credit_warning") else {}),
		}

	_check_in(
		reservation,
		room,
		_skip_arrival_date_guard=True,
		_room_ready_override=dirty_override,
	)
	folio = frappe.db.get_value("Folio", folio_filter)

	if amount:
		posted = add_folio_payment(folio, payment_mode, amount,
		                  reference=payment_reference, pin=pin,
		                  kind="Advance", currency=currency, quote_id=quote_id,
		                  shared_reference_reason=shared_reference_reason)
		amount = posted["payments"][-1]["amount"]

	return {
		"reservation": reservation,
		"room": room,
		"room_number": frappe.db.get_value("Room", room, "room_number"),
		"folio": folio,
		"amount_after_tax": booked.get("amount_after_tax"),
		"paid": amount,
		**({"credit_warning": booked["credit_warning"]}
		   if booked.get("credit_warning") else {}),
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def upload_occupant_id(reservation: str, row: str, image: str, kind: str = "id"):
	"""ID document (kind "id") or face photo (kind "photo") for one
	occupant on the stay register. Same security pipeline as every ID
	image: decoded, re-encoded through PIL (the sanitisation boundary),
	stored private, attached to the reservation so checkout retention
	rules find it. Checkout discards the ID, never the photo."""
	from kamra.id_documents import _decode, _sanitise

	if kind not in ("id", "photo"):
		frappe.throw("kind must be 'id' or 'photo'.")
	res = frappe.get_doc("Reservation", reservation)
	match = [o for o in (res.get("occupants") or []) if o.name == row]
	if not match:
		frappe.throw("No such occupant row on this stay.")
	occ = match[0]
	from kamra.localization import adult_age, is_minor, minor_id_kept, pack_for
	pack = pack_for(res.property)
	if is_minor(pack, occ.age or None) and not minor_id_kept(pack, occ.nationality):
		frappe.throw(f"Registration law needs only the name and age of a guest under "
		             f"{adult_age(pack)}; their ID and photo are not kept.")
	if kind == "photo":
		content = _sanitise(_decode(image))
		old_photo = occ.get("photo")
		fdoc = frappe.get_doc({
			"doctype": "File",
			"file_name": f"occupant-photo-{res.name}-{occ.idx}.jpg",
			"attached_to_doctype": "Reservation",
			"attached_to_name": res.name,
			"is_private": 1,
			"content": content,
		}).insert(ignore_permissions=True)
		frappe.db.set_value("Stay Occupant", occ.name, "photo", fdoc.file_url,
		                    update_modified=False)
		if old_photo:  # only once the new one is safely stored
			from kamra.privacy import _delete_files
			_delete_files("Reservation", res.name, url=old_photo)
		from kamra.savings import log_action
		log_action("occupant_photo_capture", "Reservation", res.name, res.property,
		           rationale=f"Photo taken for occupant {occ.full_name}")
		return {"ok": True, "file": fdoc.file_url, "row": occ.name}
	content = _sanitise(_decode(image))
	fdoc = frappe.get_doc({
		"doctype": "File",
		"file_name": f"occupant-id-{res.name}-{occ.idx}.jpg",
		"attached_to_doctype": "Reservation",
		"attached_to_name": res.name,
		"is_private": 1,
		"content": content,
	}).insert(ignore_permissions=True)
	frappe.db.set_value("Stay Occupant", occ.name, "id_file", fdoc.file_url,
	                    update_modified=False)
	from kamra.savings import log_action
	log_action("occupant_id_capture", "Reservation", res.name, res.property,
	           rationale=f"ID captured for occupant {occ.full_name}")
	return {"ok": True, "file": fdoc.file_url, "row": occ.name}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent", scope={"guest": "Guest", "reservation": "Reservation"})
def upload_guest_document(guest: str, kind: str, image: str, reservation: str | None = None):
	"""Replace the private document shown on the registration card. A card
	can display a stay-specific scan or fall back to the guest profile."""
	from kamra.id_documents import ACTIVE_STATUSES, store_id_document
	from kamra.public_api import _save_id_image

	if kind not in ("id", "address"):
		frappe.throw(frappe._("kind must be 'id' or 'address'."))
	if not frappe.db.exists("Guest", guest):
		frappe.throw(frappe._("Guest not found."))
	if reservation:
		res = frappe.get_doc("Reservation", reservation, for_update=True)
		if res.guest != guest:
			frappe.throw(frappe._("Not permitted"), frappe.PermissionError)
		if res.status not in ACTIVE_STATUSES:
			frappe.throw(frappe._("This booking is no longer active."))
		stay_field = "id_document" if kind == "id" else "precheckin_address_file"
		if res.get(stay_field):
			if kind == "id":
				url = store_id_document(res, image, source="Desk")
			else:
				url = _save_id_image(res.name, image, stay_field, doctype="Reservation")
				frappe.db.set_value("Reservation", res.name, stay_field, url, update_modified=False)
			return {"ok": True, "file": url}
	field = "id_file" if kind == "id" else "address_proof_file"
	url = _save_id_image(guest, image, field)
	frappe.db.set_value("Guest", guest, field, url, update_modified=False)
	return {"ok": True, "file": url}


def _mask_id(value: str | None) -> str | None:
	"""'987654321012' → '••••••••1012' - enough for the register audit
	trail without holding the full number."""
	if not value or len(value) <= 4 or value.startswith("•"):
		return value
	return "•" * (len(value) - 4) + value[-4:]


def _scrub_stay_ids(res):
	"""Verify & Discard retention: after checkout, keep only the last 4
	digits of every ID collected for the stay - and the ID scan itself leaves
	with the guest.

	The scan has to go with the number. Masking the digits while a full
	photograph of the same Aadhaar sits on disk would make the whole setting
	a lie."""
	if frappe.db.get_value("Property", res.property, "id_retention") \
			!= "Verify & Discard":
		return
	for o in res.get("occupants") or []:
		if o.id_number:
			frappe.db.set_value("Stay Occupant", o.name, "id_number",
			                    _mask_id(o.id_number), update_modified=False)
		if o.get("id_file"):
			# occupant scans leave with the party, like every other ID
			for f in frappe.get_all("File", filters={
					"attached_to_doctype": "Reservation",
					"attached_to_name": res.name,
					"file_url": o.id_file}, pluck="name"):
				frappe.delete_doc("File", f, force=True,
				                  ignore_permissions=True)
			frappe.db.set_value("Stay Occupant", o.name, "id_file", None,
			                    update_modified=False)
	from kamra.public_api import precheckin_registration

	profile = precheckin_registration(res)
	if profile.get("id_number"):
		profile["id_number"] = _mask_id(profile["id_number"])
		frappe.db.set_value("Reservation", res.name, "precheckin_registration",
		                    frappe.as_json(profile), update_modified=False)
	if res.get("precheckin_address_file"):
		for file_name in frappe.get_all("File", filters={
				"attached_to_doctype": "Reservation",
				"attached_to_name": res.name,
				"attached_to_field": "precheckin_address_file"}, pluck="name"):
			frappe.delete_doc("File", file_name, force=True, ignore_permissions=True)
		frappe.db.set_value("Reservation", res.name, "precheckin_address_file", None, update_modified=False)
	guest_id = frappe.db.get_value("Guest", res.guest, "id_number")
	if guest_id:
		frappe.db.set_value("Guest", res.guest, "id_number",
		                    _mask_id(guest_id), update_modified=False)
	from kamra.id_documents import discard_id_document
	discard_id_document(res.name)  # logs and moves on; never breaks checkout
	# the document photos are part of the same promise: verified, discarded
	for field in ("id_file", "address_proof_file"):
		if frappe.db.get_value("Guest", res.guest, field):
			for f in frappe.get_all("File", filters={
					"attached_to_doctype": "Guest",
					"attached_to_name": res.guest,
					"attached_to_field": field}, pluck="name"):
				frappe.delete_doc("File", f, force=True,
				                  ignore_permissions=True)
			frappe.db.set_value("Guest", res.guest, field, None,
			                    update_modified=False)


def cancellation_tier_for(property: str, days_before: int) -> dict | None:
	"""The tier covering a cancellation this many days before arrival.

	Tiers are bands keyed by the days remaining: 7/0%, 3/50%, 0/100% reads
	as free beyond a week, half between three and seven days, nothing back
	inside three. The band with the highest `days_before` at or below the
	days remaining wins. A property with no tiers keeps the single-window
	policy, so nothing changes for anyone who has not set them up.
	"""
	rows = frappe.get_all(
		"Cancellation Tier",
		# a child table is addressed by all three: parent alone would pick up
		# rows from any other doctype that grows a Cancellation Tier table,
		# and quietly change what a guest is charged
		filters={"parenttype": "Property", "parentfield": "cancellation_tiers",
		         "parent": property},
		fields=["days_before", "charge_pct", "label"],
		order_by="days_before desc")
	if not rows:
		return None
	for t in rows:
		if int(days_before) >= int(t.days_before or 0):
			return {"days_before": int(t.days_before or 0),
			        "charge_pct": float(t.charge_pct or 0),
			        "label": t.label}
	# earlier than every band (a late cancellation on a policy whose lowest
	# band is above zero): the strictest one applies
	last = rows[-1]
	return {"days_before": int(last.days_before or 0),
	        "charge_pct": float(last.charge_pct or 0), "label": last.label}


def _cancellation_terms(res):
	"""Policy + fee estimate for a reservation, before anyone commits."""
	from frappe.utils import date_diff

	from kamra.folio import percent_fee, policy_fee

	policy = frappe.db.get_value(
		"Property", res.property,
		["free_cancel_days", "cancellation_fee", "hold_release_fee_policy"], as_dict=True)
	days_before = date_diff(res.check_in_date, nowdate())
	is_hold = res.status in ("Held", "Pending Payment")
	hold_fee_policy = (policy.get("hold_release_fee_policy") if policy else None) or "No fee"
	if is_hold and hold_fee_policy != "Apply cancellation policy":
		return {
			"days_before_arrival": days_before,
			"free_cancel_days": int(policy.free_cancel_days or 0) if policy else 0,
			"inside_window": False,
			"fee_basis": "None",
			"tier": None,
			"estimated_fee": 0.0,
			"hold_release": True,
			"hold_release_fee_policy": hold_fee_policy,
		}
	hold_meta = {"hold_release": True, "hold_release_fee_policy": hold_fee_policy} if is_hold else {}

	from kamra.pricing import billing_room_type, nightly_billing_room_types, stay_season_rules

	rules = stay_season_rules(res.property, res.check_in_date,
	                          res.check_out_date, billing_room_type(res),
	                          billing_types_by_date=nightly_billing_room_types(res) if res.get("room_move_rate_cutoff") else None)
	if rules["non_refundable"]:
		# Peak dates are sold on the understanding that they are not given
		# back; no band of the policy applies.
		return {
			"days_before_arrival": days_before,
			"free_cancel_days": int(policy.free_cancel_days or 0),
			"inside_window": True,
			"fee_basis": "100% of stay",
			"tier": {"days_before": days_before, "charge_pct": 100.0,
			         "label": rules["season"] or "Non-refundable dates"},
			"non_refundable_season": rules["season"],
			"estimated_fee": percent_fee(res, 100),
			**hold_meta,
		}

	tier = cancellation_tier_for(res.property, days_before)
	if tier:
		pct = tier["charge_pct"]
		return {
			"days_before_arrival": days_before,
			"free_cancel_days": int(policy.free_cancel_days or 0),
			"inside_window": pct > 0,
			"fee_basis": f"{pct:g}% of stay",
			"tier": tier,
			"estimated_fee": percent_fee(res, pct) if pct else 0.0,
			**hold_meta,
		}

	inside_window = days_before < int(policy.free_cancel_days or 0)
	basis = policy.cancellation_fee or "None"
	fee = policy_fee(res, basis) if inside_window and basis != "None" else 0.0
	return {
		"days_before_arrival": days_before,
		"free_cancel_days": int(policy.free_cancel_days or 0),
		"inside_window": inside_window,
		"fee_basis": basis,
		"tier": None,
		"estimated_fee": fee,
		**hold_meta,
	}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def cancellation_preview(reservation: str):
	"""What cancelling right now would cost - shown before confirming."""
	res = frappe.get_doc("Reservation", reservation)
	return _cancellation_terms(res)


def _do_cancel(res, reason: str = "Guest request", note: str | None = None,
               waive_fee: int = 0, issue_credit_note: int = 0) -> dict:
	"""Shared cancel path for desk API and OTA channel manager. The reason
	is one of the hotel's Cancellation Reason codes (kamra.masters); an
	unknown or switched-off one is recorded as Other."""
	from frappe.model.naming import make_autoname

	if int(issue_credit_note or 0):
		require_local_fiscal()
	from kamra.masters import CANCELLATION, OTHER_REASON, enabled_codes
	if reason not in enabled_codes(CANCELLATION):
		reason = OTHER_REASON
	terms = _cancellation_terms(res)

	summary = (f"Cancel {res.name} · {reason}"
	           + (" · fee waived" if int(waive_fee or 0) else ""))

	fee = 0.0
	if terms["inside_window"] and not int(waive_fee or 0) \
			and terms["fee_basis"] != "None":
		from kamra.folio import post_policy_fee
		tier = terms.get("tier")
		fee = post_policy_fee(
			res, terms["fee_basis"],
			f"Cancellation fee ({terms['fee_basis']})",
			pct=tier["charge_pct"] if tier else None)

	res.status = "Cancelled"
	res.hold_expires_on = None
	res.cancellation_reason = reason
	res.cancellation_note = note or ""
	res.cancellation_number = make_autoname("CXL-.YYYY.-.#####")
	res.cancellation_fee = fee
	res.cancelled_on = frappe.utils.now_datetime()
	frappe.flags.kamra_cancelling = True
	try:
		# ignore_permissions: both callers are pre-authorized — the desk wrapper
		# via @require_roles, the OTA webhook worker as a trusted internal caller
		# (it runs as Guest). Validation (villa lockout etc.) still runs.
		res.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_cancelling = False
	from kamra.reservation_state import resolve_paid_hold_expiry_alerts

	resolve_paid_hold_expiry_alerts(res.name, note="Hold released / reservation cancelled")

	voucher_code = None
	if int(issue_credit_note or 0) == 1:
		credit_amount = max(0.0, float(res.advance_paid or 0) - fee)
		if credit_amount > 0:
			import random
			import string
			code_suffix = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
			voucher_code = f"CN-{res.name.split('-')[-1]}-{code_suffix}"

			from frappe.utils import add_days, today
			from kamra.pricing import property_currency
			voucher = frappe.get_doc({
				"doctype": "Discount Voucher",
				"property": res.property,
				"voucher_code": voucher_code,
				"discount_type": "Amount",
				"value": credit_amount,
				"currency": property_currency(res.property),
				"valid_from": today(),
				"valid_to": add_days(today(), 180),
				"max_uses": 1,
				"disabled": 0
			})
			# a site rule on promo codes can tell this system credit note apart
			voucher.flags.kamra_credit_note = 1
			voucher.insert(ignore_permissions=True)

	from kamra.savings import log_action
	log_action("cancel_reservation", "Reservation", res.name, res.property,
	           minutes_saved=8, rationale=summary)

	return {"reservation": res.name,
	        "cancellation_number": res.cancellation_number,
	        "fee": fee, "waived": bool(int(waive_fee or 0)),
	        "credit_note_voucher": voucher_code}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def cancel_reservation(reservation: str, reason: str = "Guest request",
                       note: str | None = None, waive_fee: int = 0,
                       agent: str | None = None, issue_credit_note: int = 0):
	"""Cancel a booking, applying the property's cancellation policy:
	free outside the window, else the configured fee lands on the folio.
	Issues a cancellation number the guest can hold on to. Pass
	waive_fee=1 to cancel graciously (logged).

	The cancellation is recorded in the action log.
	"""
	res = _lock_reservation_for_inventory(reservation)
	if res.status not in ("Confirmed", "Held", "Pending Payment"):
		frappe.throw("Only confirmed or held bookings can be cancelled - "
		             "checked-in stays check out.")
	if res.status in ("Held", "Pending Payment"):
		from kamra.reservation_state import hold_money_held

		has_money, total_paid = hold_money_held(res)
		if has_money:
			from kamra.localization import money_text

			frappe.throw(
				_("KMR-HOLD-003: This hold has {0} paid. Confirm the booking, or refund the payment first. Nothing was changed.").format(
					money_text(res.property, total_paid)
				),
				title=_("Payment held on reservation"),
			)
	return _do_cancel(res, reason=reason, note=note, waive_fee=waive_fee,
	                  issue_credit_note=issue_credit_note)


def _walk_protected(res):
	from kamra.pricing import negotiated_rate_plan
	if res.get("walk_protected"):
		return True
	guest = frappe.db.get_value("Guest", res.guest, ["vip", "walk_protected", "loyalty_tier"], as_dict=True)
	return bool((guest and (guest.vip or guest.walk_protected or guest.loyalty_tier))
	            or (res.company and negotiated_rate_plan(res.property, res.company)))


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin")
def walk_reservation(reservation: str, relocated_property: str, reason: str,
                     cost: str = "0", recovery_reference: str = "", confirm_protected: int = 0):
	from kamra.ledger import _currency_places
	from kamra.pricing import property_currency
	from kamra.sell_limits import relocation_minor_units
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	assert_property_access(res.property)
	if res.status != "Confirmed" or not relocated_property.strip() or not reason.strip():
		frappe.throw(_("A confirmed reservation, relocation property and reason are required."))
	if _walk_protected(res) and not cint(confirm_protected):
		frappe.throw(_("Confirm relocation of this protected guest."))
	try:
		minor = relocation_minor_units(cost, _currency_places(res.property))
	except ValueError as exc:
		frappe.throw(_(str(exc)))
	from kamra.masters import OTHER_REASON
	res.flags.record_relocation = True
	res.walked = 1
	res.relocated_property = relocated_property.strip()
	res.relocation_reason = reason.strip()
	res.relocation_cost_minor = minor
	res.relocation_currency = property_currency(res.property)
	res.relocation_recovery_reference = recovery_reference.strip()
	return _do_cancel(res, reason=OTHER_REASON, note=res.relocation_reason, waive_fee=1)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def cancellation_letter(reservation: str):
	"""Everything the printable cancellation confirmation needs."""
	res = frappe.get_doc("Reservation", reservation)
	if res.status != "Cancelled":
		frappe.throw("This reservation is not cancelled.")
	prop = frappe.get_doc("Property", res.property)
	guest = frappe.get_doc("Guest", res.guest)
	return {
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"address": ", ".join(filter(None, [  # nosemgrep: frappe-no-functional-code -- filter(None, ...) drops empty address parts; equivalent to a comprehension
				prop.address_line, prop.city, prop.state, prop.pincode])),
			"phone": prop.phone, "email": prop.email,
		},
		"guest": {"full_name": guest.full_name, "phone": guest.phone,
		          "email": guest.email},
		"reservation": {
			"name": res.name,
			"room_type": room_type_label(res.room_type, res.property),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"nights": res.nights,
			"amount_after_tax": float(res.amount_after_tax or 0),
			"cancellation_number": res.cancellation_number,
			"cancellation_reason": res.relocation_reason if res.walked else res.cancellation_reason,
			"cancellation_fee": float(res.cancellation_fee or 0),
			"cancelled_on": str(res.cancelled_on or ""),
			"advance_paid": float(res.advance_paid or 0),
		},
	}


def _assert_settled(doc, credit_override_reason: str | None = None) -> list[dict]:
	"""A guest never departs owing money, or owed it (issue #132).

	Every night is posted first, because night audit may not have run for the
	last one. Only what the company pays moves to the city ledger: the stay's
	Company folio. A group's master bill is settled with the group
	(settle_group_bill), never by one member's check-out. The guest's own
	folios (Guest, Extra) - liquor, extras, anything the
	billing rules left on the guest - are the guest's to settle, so a balance
	there refuses the check-out. Closed folios count too: a bill closed with
	money still on it is still owed. frappe.flags.allow_unsettled_checkout is
	for seed and test scripts only - no endpoint sets it.

	Before anything moves, the property's credit control (kamra.credit)
	checks each company once for everything the stay bills to it. Returns
	the checks that warned or were overridden, for the desk to show.
	"""
	if frappe.flags.allow_unsettled_checkout:
		return []
	from kamra.checkout import outstanding_amounts, settlement_position
	from kamra.folio import post_remaining_nights
	from kamra.ledger import _format_currency_amount

	post_remaining_nights(doc)
	# the one judgement of what is owed either way, shared with the desk's
	# check-out sheet (checkout_context)
	position = settlement_position(doc.name, lock_refunds=True)
	if position["owed"] or position["refund_due"]:
		from kamra.settings import get_setting
		if get_setting(doc.property, "auto_clear_fx_difference_at_checkout"):
			from kamra.credit import _is_agent
			from kamra.settlement_difference import preview
			for row in position["folios"]:
				if not row["balance"] or row["city_ledger_company"] or _is_agent():
					continue
				view = preview(frappe.get_doc("Folio", row["name"]))
				if view["kind"] == "fx" and view["clearable"]:
					clear_settlement_difference(row["name"], f"checkout-fx:{view['modified']}", view["modified"])
			position = settlement_position(doc.name, lock_refunds=True)
	owed, refund = outstanding_amounts(position)
	to_city_ledger = position["to_city_ledger"]
	if owed or refund:
		from kamra.ledger import _money
		from kamra.settlement_difference import preview

		def _fx_checkout_views(direction: int) -> list[dict]:
			matching = [
				row for row in position["folios"]
				if not row["city_ledger_company"]
				and ((row["balance"] > 0) if direction > 0 else (row["balance"] < 0))
			]
			if not matching:
				return []
			if direction > 0 and sum(_money(row["balance"]) for row in matching) != _money(owed):
				return []
			if direction < 0 and sum(_money(-row["balance"]) for row in matching) != _money(position["refund_due"]):
				return []
			return [preview(frappe.get_doc("Folio", row["name"])) for row in matching]

		def _missing_9400(view: dict) -> bool:
			if view["kind"] != "fx" or view["clearable"] or view.get("gl_code"):
				return False
			if view.get("reason") == "translation_rounding":
				return True
			return bool(
				view.get("foreign_currency")
				and _money(view.get("tolerance")) > 0
				and max(abs(_money(view.get("residual"))), abs(_money(view.get("replacement_amount")))) <= _money(view.get("tolerance"))
			)

		if owed:
			views = _fx_checkout_views(1)
			amount_text = _format_currency_amount(doc.property, owed)
			is_rounding = bool(views) and all(v.get("reason") == "translation_rounding" for v in views)
			if views and all(v["kind"] == "fx" and v["clearable"] for v in views):
				msg = (
					_("KMR-SET-003: {0} is still owed from exchange rounding. Use Clear {0} & continue "
					  "on the check-out sheet (posts to Exchange Difference 9400), then check out. "
					  "The stay is still checked in.")
					if is_rounding else
					_("KMR-SET-003: {0} is still owed from an exchange-rate difference. Use Clear {0} & continue "
					  "on the check-out sheet (posts to Exchange Difference 9400), then check out. "
					  "The stay is still checked in.")
				)
				frappe.throw(msg.format(amount_text), title=_("Settle before check-out"))
			if views and all(_missing_9400(v) for v in views):
				msg = (
					_("KMR-SET-003: {0} is still owed from exchange rounding, but the ERP has no "
					  "Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
					  "(9400), then use Clear {0} & continue on the check-out sheet. "
					  "The stay is still checked in.")
					if is_rounding else
					_("KMR-SET-003: {0} is still owed from an exchange-rate difference, but the ERP has no "
					  "Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
					  "(9400), then use Clear {0} & continue on the check-out sheet. "
					  "The stay is still checked in.")
				)
				frappe.throw(msg.format(amount_text), title=_("Settle before check-out"))
			frappe.throw(_("Cannot check out: {0} is still owed. Collect payment "
			               "or transfer it to the city ledger before departure.").format(amount_text),
			             title=_("Settle before check-out"))
		if refund:
			views = _fx_checkout_views(-1)
			amount_text = _format_currency_amount(doc.property, refund)
			is_rounding = bool(views) and all(v.get("reason") == "translation_rounding" for v in views)
			if views and all(v["kind"] == "fx" and v["clearable"] for v in views):
				msg = (
					_("KMR-SET-003: The guest is owed {0} from exchange rounding. Use Clear {0} & continue "
					  "on the check-out sheet (posts to Exchange Difference 9400), then check out. "
					  "The stay is still checked in.")
					if is_rounding else
					_("KMR-SET-003: The guest is owed {0} from an exchange-rate difference. Use Clear {0} & continue "
					  "on the check-out sheet (posts to Exchange Difference 9400), then check out. "
					  "The stay is still checked in.")
				)
				frappe.throw(msg.format(amount_text), title=_("Settle before check-out"))
			if views and all(_missing_9400(v) for v in views):
				msg = (
					_("KMR-SET-003: The guest is owed {0} from exchange rounding, but the ERP has no "
					  "Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
					  "(9400), then use Clear {0} & continue on the check-out sheet. "
					  "The stay is still checked in.")
					if is_rounding else
					_("KMR-SET-003: The guest is owed {0} from an exchange-rate difference, but the ERP has no "
					  "Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
					  "(9400), then use Clear {0} & continue on the check-out sheet. "
					  "The stay is still checked in.")
				)
				frappe.throw(msg.format(amount_text), title=_("Settle before check-out"))
			frappe.throw(_("Cannot check out: the guest is owed {0}. Issue the "
			               "refund before departure.").format(amount_text),
			             title=_("Settle before check-out"))
	if position.get("refund_due"):
		doc.flags.deferred_refund_folios = [f["name"] for f in position["folios"] if f["balance"] < 0]
	# nothing moves until the guest's side is settled - and the company's
	# credit is checked once for everything the stay bills to it
	from kamra.credit import enforce_company_credit
	by_company: dict[str, dict[str, float]] = {}
	for folio, company, balance in to_city_ledger:
		by_company.setdefault(company, {})[folio] = balance
	credit = []
	for company, folios in by_company.items():
		amount = sum(folios.values())
		res = enforce_company_credit(
			company, doc.property, amount,
			override_reason=credit_override_reason,
			context="check-out", reference_doctype="Reservation",
			reference_name=doc.name, exclude_folios=list(folios))
		if not res["ok"]:
			credit.append(res)
	from kamra.ledger import transfer_to_city_ledger
	for folio, company, _balance in to_city_ledger:
		transfer_to_city_ledger(folio, company, credit_check=False)
	return credit



@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def checkout_context(reservation: str, capability_contract: int = 0):
	"""Everything the guided check-out needs in one round trip, without
	changing anything: each folio with its lines and invoice, as it will
	stand once check-out posts the remaining nights (worked out inside a
	savepoint that is always rolled back), bills not on the folio yet (open
	restaurant orders, laundry), a late check-out, what the guest owes
	(`collect`) or is owed (`refunds`: a held security deposit first, through
	its own refund path), what moves to the city ledger and its credit
	check, whether a cashier PIN and an open till are needed, every refusal
	check-out would give (`blockers`, each tied to its step) and the
	property's check-out SOP. The amounts shown here are the amounts
	checked when the guest leaves.
	Safe to call again and again: opening the sheet writes nothing."""
	from kamra.checkout import checkout_context as _context
	from kamra.sop import _template_steps, evaluate_sop_steps, next_tip

	ctx = _context(reservation)
	prop = frappe.db.get_value("Reservation", reservation, "property")
	meta, steps = _template_steps(prop, "checkout")
	evaluated = evaluate_sop_steps("checkout", steps, ctx) if meta else []
	ctx["sop"] = {
		"name": meta.get("name") if meta else None,
		"key": "checkout",
		"title": (meta or {}).get("title") or "Checkout",
		"steps": evaluated,
		"next_tip": next_tip(evaluated),
	}
	if int(capability_contract):
		ctx["checkout_permissions"] = ctx["actions"]
		ctx["actions"] = ctx.pop("refund_actions")

	return ctx


def _reverse_check_in_blocker(doc) -> str | None:
	"""Why this stay's check-in can't be reversed now, or None (OPERA's
	Reverse Check In: arrived on the current business date, nothing posted
	or paid, nothing open, no deposit held). The day is the stay's arrival
	business date, not the calendar date of checked_in_at: between midnight
	and the night audit the calendar is a day ahead of the hotel day."""
	from kamra.business_date import get_business_date
	from kamra.checkout import _pending_bills
	if doc.status != "Checked In":
		return _("Only a checked-in stay can have its check-in reversed.")
	if not doc.get("check_in_date") or \
	   str(getdate(doc.check_in_date)) != str(get_business_date(doc.property)):
		return _("The night audit has run since this check-in, so it can't be "
		         "reversed. Check the guest out instead.")
	# the group's bill anchored to this stay is the group's: what other rooms
	# posted to it is no reason to keep this check-in
	folios = frappe.get_all("Folio", filters={"reservation": doc.name,
	                                          "folio_type": ("!=", "Group")}, pluck="name")
	if folios and frappe.db.exists("Folio Charge", {"parent": ("in", folios),
	                                                "charge_type": "Room"}):
		return _("A room night is posted for this stay: check the guest out instead.")
	if folios and (frappe.db.exists("Folio Charge", {"parent": ("in", folios)})
	               or frappe.db.exists("Folio Payment", {"parent": ("in", folios)})):
		return _("A charge or payment is on the bill: void it, or check the guest out.")
	# restaurant / laundry not on the bill yet, and a draft ERPNext POS
	# Invoice raised against one of the stay's folios
	if any(b["billable"] for b in _pending_bills(doc, [])) or (
			folios and frappe.db.exists("DocType", "POS Invoice")
			and frappe.get_meta("POS Invoice").has_field("kamra_ref")
			and frappe.db.exists("POS Invoice", {"kamra_ref": ("in", folios),
			                                     "docstatus": 0})):
		return _("A restaurant or laundry bill is still open for this stay: settle or "
		         "cancel it first.")
	# an authorization holds the deposit with no payment on the bill
	if frappe.db.exists("Security Deposit", {"reservation": doc.name,
	                                         "status": ("in", ("Collected", "Held"))}):
		return _("A security deposit is held for this stay: release or refund it "
		         "first, or check the guest out.")
	return None


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def reverse_check_in(reservation: str, reason: str, pin: str | None = None):
	"""Undo a check-in made by mistake (wrong guest, wrong room), on the
	arrival's business date and before anything is posted, open or paid.
	The stay goes back to Confirmed (arrival) with its room; the room is
	released and marked Dirty so housekeeping inspects it before it is sold
	again. From there the desk checks the guest in again or cancels the
	booking. An agent acts for a Front Desk, Finance or Hotel Admin user,
	never passes a cashier PIN and is refused where the property requires
	one; the user it acts for is the logged actor."""
	from kamra.authz import require_cashier_pin
	from kamra.credit import _is_agent
	from kamra.shares import other_sharer_in_house
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Say why the check-in is being reversed."))
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	assert_property_access(doc.property)
	if _is_agent():
		if frappe.session.user != "Administrator" and not (
				set(frappe.get_roles()) & {"Front Desk", "Finance", "Hotel Admin",
				                           "System Manager"}):
			frappe.throw(_("Only Front Desk, Finance or Hotel Admin may reverse a check-in."),
			             frappe.PermissionError)
		if pin is not None:
			frappe.throw(_("An AI agent cannot pass a cashier PIN: undo the check-in "
			               "on the hotel screen."), frappe.PermissionError)
		if cint(frappe.db.get_value("Property", doc.property, "require_cashier_pin")):
			frappe.throw(_("This property requires a cashier PIN: undo the check-in "
			               "on the hotel screen."), frappe.PermissionError)
	blocker = _reverse_check_in_blocker(doc)
	if blocker:
		frappe.throw(blocker)
	require_cashier_pin(doc.property, pin)
	rooms = doc._occupied_rooms(checking_in=False)
	doc.status = "Confirmed"
	frappe.flags.kamra_status_transition = True
	try:
		# authorized above (role guard, property scope, agent boundary):
		# Finance reads Reservation but may reverse a check-in
		doc.save(ignore_permissions=True)
	finally:
		frappe.flags.kamra_status_transition = False
	doc.db_set({"actual_check_in": None, "checked_in_at": None, "checked_in_by": None},
	           update_modified=False)
	# nobody is in house: the next check-in stamps everyone's arrival again
	for occ in doc.get("occupants") or []:
		if occ.get("arrived_at"):
			occ.db_set("arrived_at", None, update_modified=False)
	for room in rooms:
		if other_sharer_in_house(doc, room):
			continue
		if frappe.db.get_value("Room", room, "housekeeping_status") in ("Out of Order", "Out of Service"):
			frappe.db.set_value("Room", room, "occupancy_status", "Vacant")
		else:
			frappe.db.set_value("Room", room, {"occupancy_status": "Vacant",
			                                   "housekeeping_status": "Dirty"})
	key_result = _revoke_stay_keys(doc, rooms)
	from kamra.savings import log_action
	log_action("reverse_check_in", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name}: {reason}")
	return {"ok": True, "reservation": doc.name, "status": doc.status,
	        "rooms": rooms, "key_result": key_result}


def _revoke_stay_keys(doc, rooms: list[str]) -> dict | None:
	"""Return the room-scoped intents that will be delivered after reversal commits."""
	from kamra.checkin import revocation_warnings
	pending = revocation_warnings(doc, rooms, "reverse_checkin_revoke")
	if not pending:
		return None
	intents = tuple(pending)
	out = {"ok": False, "adapter": intents[0]["adapter"], "manual": False,
	       "message": intents[0].get("message", ""), "pending_revocations": pending}

	def summarize():
		out["ok"] = not pending
		if pending:
			out["message"] = pending[0].get("message") or _("The lock system did not answer. Cancel the keys at the encoder.")
		else:
			out["message"] = intents[-1].get("message") or _(intents[-1]["status"])
		if getattr(frappe.local, "request", None):
			frappe.local.committed_reverse_keys = (doc.name, out)

	frappe.db.after_commit.add(summarize)
	return out


def publish_reverse_key_result(request, response):
	"""Frappe serializes RPC results before commit. Publish only this committed reversal."""
	committed = getattr(frappe.local, "committed_reverse_keys", None)
	if not committed or response.status_code != 200 or not response.is_json:
		return
	reservation, result = committed
	envelope = response.get_json()
	if isinstance(envelope, dict):
		for field in ("message", "data"):
			payload = envelope.get(field)
			if isinstance(payload, dict) and payload.get("reservation") == reservation and "key_result" in payload:
				payload["key_result"] = result
				response.set_data(frappe.as_json(envelope))
				break


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance")
def reinstate_checkout(reservation: str, reason: str, pin: str | None = None):
	"""Undo a checkout made by mistake, the same business day: before the
	night audit runs. Each bill closed at checkout has its invoice
	cancelled the auditable way (the number goes to the Cancelled Invoice
	register; where the country needs it, a credit note is issued), a
	company bill comes back off the company's account, and the guest is
	in house again in the same room. Refused once the night audit has run,
	when someone else is in the room, or when the company has paid."""
	from kamra.authz import require_cashier_pin
	from kamra.folio import bridge_invoice, cancel_invoice, invoiced, refuse_bridge_correction
	from kamra.ledger import reverse_city_ledger_transfer

	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Say why the checkout is being undone."))
	doc = frappe.get_doc("Reservation", reservation)
	if doc.status != "Checked Out":
		frappe.throw(_("Only a checked-out stay can be reinstated."))
	require_cashier_pin(doc.property, pin)
	from kamra.business_date import get_business_date
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_bookings
	bd = get_business_date(doc.property)
	out_bd = doc.get("check_out_business_date")
	if not out_bd or str(out_bd) != str(bd):
		frappe.throw(_("The night audit has run since this checkout, so it can't "
		              "be undone. Make a new booking, or ask Finance to correct the bills."))
	# the room may already be re-let: a guest in house, or today's arrival
	# given it. The overlap guard on save misses a stay that ended today.
	rooms = doc._occupied_rooms(checking_in=False)
	taken = rooms and frappe.db.sql(
		"""SELECT name FROM `tabReservation` WHERE name != %(name)s AND room IN %(rooms)s
		   AND ((status = 'Checked In' AND
		         (%(share)s = '' OR IFNULL(share_group_id, '') != %(share)s))
		        OR (status IN ('Confirmed', 'Held') AND check_in_date <= %(day)s))
		   LIMIT 1""", {"name": doc.name, "rooms": tuple(rooms), "day": bd,
		               "share": doc.get("share_group_id") or ""}, as_dict=True)
	taken = taken or villa_lockout_bookings(doc.property, doc.room_type, bd,
	                                        add_days(bd, 1), exclude=doc.name, limit=1)
	if taken:
		frappe.throw(_("The room has been given to {0} since the checkout, so it "
		              "can't be undone. Move that stay first, or make a new booking.").format(
			taken[0].name))
	# only the bills this checkout closed (since the last night audit) or
	# left open; a bill settled earlier in the stay keeps its invoice and
	# its company account entry
	day_start = frappe.db.get_value(
		"Night Audit Run", {"property": doc.property, "status": ("!=", "Draft")},
		"creation", order_by="creation desc")
	# the group's bill anchored to this stay is the group's: settled with the
	# group, it keeps its invoice when one room's check-out is undone
	fields = ["name", "property", "status", "invoice_number", "closed_on", "modified", "folio_type"]
	if frappe.db.has_column("Folio", "sales_invoice"):
		fields.append("sales_invoice")
	folios = [f for f in frappe.get_all(
		"Folio", filters={"reservation": doc.name}, fields=fields)
		if f.folio_type != "Group"
		and (f.status != "Closed" or not day_start
		     or ((f.closed_on or f.modified)
		         and get_datetime(f.closed_on or f.modified) >= get_datetime(day_start)))]
	for f in folios:
		if f.status == "Closed" and bridge_invoice(f):
			refuse_bridge_correction(f)
	cancelled, brought_back = [], 0.0
	for f in folios:
		if f.status == "Closed" and invoiced(f):
			cancelled.append(cancel_invoice(f.name, f"Checkout reinstated: {reason}")["cancelled"])
	for f in folios:
		brought_back += reverse_city_ledger_transfer(f.name, reason)
	doc.status = "Checked In"
	frappe.flags.kamra_status_transition = True
	try:
		doc.save()
	finally:
		frappe.flags.kamra_status_transition = False
	from kamra.savings import log_action
	log_action("reinstate_checkout", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name}: {reason}"
	                     + (f"; invoices cancelled {', '.join(cancelled)}" if cancelled else ""))
	warnings = []
	if frappe.db.get_value("Security Deposit", {"reservation": doc.name, "status": "Withheld"}):
		warnings.append(_("The security deposit was applied to the bill at checkout and "
		                  "stays applied. Take a new deposit if the guest needs one."))
	if frappe.db.get_value("Property", doc.property, "id_retention") == "Verify & Discard":
		warnings.append(_("The guest's ID was discarded at checkout. Capture it again "
		                  "in the check-in steps."))
	from kamra.ledger import _currency_places, _round_currency
	places = max(_currency_places(doc.property), 2)
	return {"ok": True, "reservation": doc.name, "status": doc.status,
	        "cancelled_invoices": cancelled, "from_city_ledger": _round_currency(brought_back, places),
	        "warnings": warnings}


@frappe.whitelist()
@require_roles("Front Desk", "Night Auditor", "Kamra Agent")
def check_out(reservation: str, credit_override_reason: str | None = None,
              early_reason: str | None = None, early_fee: str | None = None,
              alert_override_reason: str | None = None,
              pin: str | None = None, confirm_reversal: str | None = None):
	"""Check a guest out. What the company pays moves to the city ledger,
	after the property's credit control: a warning comes back in
	`credit_warnings`; a block refuses (CREDIT_BLOCKED) unless Finance or a
	Hotel Admin passes `credit_override_reason` (logged). Agents can't
	override.

	Leaving before the booked date: pass `early_reason` and the stay is
	first shortened to today with the property's early-departure charge
	(early_departure, below). Without it, a property whose charge is not
	"All Nights" refuses, so unused nights are never billed by accident;
	under "All Nights" every booked night is billed as before."""
	# Locked before the open-check read and held to the save, so no other
	# write to this stay lands between them. The ERP's check-out fence
	# (KMR-CO-002, After Save) reads the outlet checks again at the save.
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	from kamra.checkout import assert_no_active_card_hold
	assert_no_active_card_hold(doc)
	from kamra.traces import assert_no_blocking_alerts
	assert_no_blocking_alerts(
		"Check-Out", doc.property, reservation=doc.name, guest=doc.guest,
		override_reason=alert_override_reason,
	)
	from kamra.checkout import apply_early_departure, early_departure_plan
	if (early_reason or "").strip():
		apply_early_departure(doc.name, early_reason, early_fee, pin=pin, confirm_reversal=confirm_reversal)
		doc = frappe.get_doc("Reservation", reservation, for_update=True)
	else:
		plan = early_departure_plan(doc)
		if plan and plan["policy"] != "All Nights":
			frappe.throw(
				_("{0} is leaving {1} night(s) early (booked to {2}). Give the reason "
				  "(early_reason) so the stay is shortened and the property's early "
				  "departure charge ({3}) applies.").format(
					doc.guest_name, plan["unused_nights"], plan["booked_check_out"],
					_(plan["policy"])),
				title=_("Leaving early"))
	from kamra.checkout import assert_no_open_bills
	assert_no_open_bills(doc)
	credit = _assert_settled(doc, credit_override_reason)
	doc.status = "Checked Out"
	doc.flags.kamra_check_out = True  # passed the checks above (Reservation.validate)
	doc.save()
	pending = []
	rooms = getattr(doc.flags, "checkout_key_rooms", None)
	if rooms:
		from kamra.checkin import revocation_warnings
		pending = revocation_warnings(doc, rooms, "checkout_revoke")
	_scrub_stay_ids(doc)
	from kamra.savings import log_action
	log_action("check_out", "Reservation", doc.name, doc.property,
	           rationale=f"{doc.guest_name} departed")
	out = {"ok": True, "reservation": doc.name, "pending_revocations": pending}
	if doc.flags.deferred_refund_folios:
		out["deferred_refund_folios"] = doc.flags.deferred_refund_folios
	if credit:
		out["credit_warnings"] = [
			{"company": c["company"], "reasons": c["reasons"],
			 "overridden": bool(c.get("overridden"))} for c in credit]
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def early_departure(reservation: str, reason: str, fee: str | None = None,
                    pin: str | None = None, confirm_reversal: str | None = None):
	"""A guest in house is leaving before the booked date: shorten the stay
	to today through the amend path (availability, channel manager, unused
	advance-billed night reversals and price follow), post the property's
	early-departure charge for the unused nights (None / One Night / All
	Nights) and log the reason. Then settle and check out as usual. `fee`
	other than the property's policy needs Finance or a Hotel Admin.
	checkout_context shows the plan (`early_departure`) before anything
	changes."""
	def _run():
		from kamra.crs import assert_property_access
		assert_property_access(frappe.db.get_value("Reservation", reservation, "property"))
		from kamra.checkout import apply_early_departure
		return apply_early_departure(reservation, reason, fee, pin=pin, confirm_reversal=confirm_reversal)

	return _with_snapshot_retry(_run)


HK_SUPERVISOR = "Housekeeping Supervisor"
# who oversees rooms: the supervisor, the desk, and the property's admins
_ROOM_SUPERVISORS = {HK_SUPERVISOR, "Front Desk", "Hotel Admin",
                     "System Manager", "Kamra Agent"}
# what an attendant may set by hand; passing a room (Inspected / Ready) or
# taking it out of service / out of order is a supervisor's call
_ATTENDANT_STATUSES = {"Clean", "Dirty", "Pickup"}


def _is_room_supervisor() -> bool:
	return frappe.session.user == "Administrator" or \
		bool(_ROOM_SUPERVISORS & set(frappe.get_roles()))


@frappe.whitelist(methods=["POST"])
@require_roles("Housekeeping", HK_SUPERVISOR, "Front Desk", "Kamra Agent")
def set_housekeeping_status(
	room: str,
	status: str,
	reason: str | None = None,
	until_date: str | None = None,
):
	"""Change a room's housekeeping status - role, property and DocPerm
	checked (#99): an attendant can mark Clean / Dirty / Pickup, only a
	supervisor can pass a room or take it out of service / out of order,
	nobody can touch a room of a property they aren't assigned to, and
	removing Write on Room in the role permissions actually removes the ability."""
	allowed = {"Clean", "Dirty", "Pickup", "Inspected", "Ready", "Out of Service", "Out of Order"}
	if status not in allowed:
		frappe.throw(f"Invalid status. Use one of {sorted(allowed)}")
	r = frappe.db.get_value("Room", room, ["property", "housekeeping_status"],
	                        as_dict=True)
	if not r:
		frappe.throw(_("Room {0} not found.").format(room), frappe.DoesNotExistError)
	from kamra.crs import assert_property_access
	assert_property_access(r.property)
	frappe.has_permission("Room", "write", doc=room, throw=True)
	if status not in _ATTENDANT_STATUSES and not _is_room_supervisor():
		frappe.throw(
			_("Only a housekeeping supervisor can set a room to {0}.").format(status),
			frappe.PermissionError)
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(r.property)
	r.housekeeping_status = frappe.db.get_value("Room", room, "housekeeping_status", for_update=True)
	clean_reason = (reason or "").strip()[:500] or None
	clean_until = str(getdate(until_date)) if until_date else None
	if status == r.housekeeping_status and not (clean_reason or clean_until):
		return {"ok": True, "room": room, "status": status}
	updates: dict = {"housekeeping_status": status}
	if status in ("Out of Service", "Out of Order"):
		updates["os_oo_reason"] = clean_reason
		updates["os_oo_until"] = clean_until
		updates["os_oo_set_by"] = frappe.session.user
	else:
		updates["os_oo_reason"] = None
		updates["os_oo_until"] = None
		updates["os_oo_set_by"] = None
	frappe.db.set_value("Room", room, updates)
	# This path writes directly, so the Room document hook does not run.
	from kamra.channel_ari import enqueue_ari_change, serviceability_changed
	if serviceability_changed(r.housekeeping_status, status):
		enqueue_ari_change(r.property, kinds="availability", reason=f"Room {room}", strict=True)
	from kamra.housekeeping import UNSERVICEABLE_ROOMS, retire_turndown_tasks
	if status in UNSERVICEABLE_ROOMS:
		retire_turndown_tasks(r.property, room=room)
	from kamra.savings import log_action
	suffix = f": {clean_reason}" if clean_reason else ""
	if clean_until:
		suffix += f" (until {clean_until})"
	log_action("room_status", "Room", room, r.property,
	           rationale=f"{r.housekeeping_status or '-'} → {status}{suffix}")
	if status == "Out of Order" and r.housekeeping_status != "Out of Order":
		# set_value skips the Room hooks, so the bell is told here
		from kamra.notifications import room_out_of_order
		room_out_of_order(r.property, room)
	return {"ok": True, "room": room, "status": status}


@frappe.whitelist()
@require_roles("Housekeeping", "Front Desk", "Kamra Agent")
def room_board(property: str):
	"""Every room at a glance for the housekeeping supervisor: status,
	occupancy, who is in it, and its open task - the board the desk has,
	inside the Housekeeping module (#99)."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	from kamra.housekeeping import BOARD_FIELDS, _occupied_rooms, board_status, turndown_is_current
	can_supervise = _is_room_supervisor()
	can_manage_work = can_supervise and bool(set(frappe.get_roles()) & {
		"Administrator", "System Manager", "Hotel Admin", "Front Desk", HK_SUPERVISOR})
	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "floor",
		        "housekeeping_status", "occupancy_status",
		        "os_oo_reason", "os_oo_until", "os_oo_set_by", *BOARD_FIELDS],
		order_by="room_number asc",
	)
	in_house = {
		r.room: r for r in frappe.get_all(
			"Reservation",
			filters={"property": property, "status": "Checked In",
			         "room": ("is", "set")},
			fields=["room", "guest_name", "check_out_date", "is_day_use",
			        "planned_check_out_time", "status"])}
	from kamra.business_date import get_business_date
	business = get_business_date(property)
	clean_tasks = {}
	tasks = {}
	occupied = _occupied_rooms(property)
	room_status = {room.name: room.housekeeping_status for room in rooms}
	for t in frappe.get_all(
			"Housekeeping Task",
			filters={"property": property,
			         "status": ("in", ["Pending", "In Progress"])},
			fields=["name", "room", "task_type", "status", "priority",
			        "assigned_to_user", "due_by", "business_date", "reservation.check_out_business_date as departure_day"],
			order_by="creation asc"):
		if t.task_type == "Turndown" and not turndown_is_current(
				t.business_date, business, room_status.get(t.room), t.room in occupied):
			continue
		tasks.setdefault(t.room, t)
		day = t.departure_day if t.task_type == "Checkout Clean" and t.departure_day else t.due_by
		if t.task_type in ("Checkout Clean", "Stayover Clean") and str(day)[:10] == business:
			clean_tasks.setdefault(t.room, []).append({"name": t.name, "type": t.task_type})
	names = {u.name: u.full_name for u in frappe.get_all(
		"User", filters={"name": ("in", list({t.assigned_to_user for t in
		                                      tasks.values() if t.assigned_to_user}))},
		fields=["name", "full_name"])} if tasks else {}
	for r in rooms:
		stay = in_house.get(r.name)
		r["guest_name"] = stay.guest_name if stay and can_supervise else None
		# Day-use is due only once its planned ETD has passed; overnight
		# stays stay date-based (checkout date ≤ today).
		from kamra.day_use import format_hhmm as _format_hhmm, is_due_out as _is_due_out
		r["due_out"] = bool(stay and _is_due_out(stay))
		# a day-use room turns the same day: housekeeping plans on its slot
		r["day_use"] = bool(stay and stay.is_day_use)
		r["etd"] = _format_hhmm(stay.planned_check_out_time) or None \
			if stay and stay.planned_check_out_time not in (None, "") else None
		r["clean_tasks"] = clean_tasks.get(r.name, [])
		t = tasks.get(r.name)
		r["task"] = {
			"name": t.name, "type": t.task_type, "status": t.status,
			"priority": t.priority,
			"assignee": names.get(t.assigned_to_user) or t.assigned_to_user,
		} if t else None
	from kamra.floors import floors_for
	room_types = [{"name": t.name, "room_type_name": t.room_type_name} for t in frappe.get_all(
		"Room Type", filters={"property": property}, fields=["name", "room_type_name"],
		order_by="room_type_name asc")]
	return {"rooms": board_status(property, rooms, business_date=business),
	        "business_date": business, "can_supervise": can_supervise,
	        "can_manage_work": can_manage_work,
	        "floors": floors_for(property), "room_types": room_types}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def availability_calendar(property: str, start_date: str | None = None, days: int = 14):
	"""Per room-type, per date: rooms available and the 2-adult quoted default-plan rate.
	Powers the calendar view and, later, the agent's availability tool."""
	from kamra.group_blocks import block_hold_by_night
	from kamra.kamra.doctype.reservation.reservation import villa_locked_nights
	from kamra.pricing import property_currency, rates_include_tax
	from kamra.rates import default_overnight_plan, quote_plan_night_rate
	from kamra.reservation_state import LIVE_STATUSES
	from kamra.shares import inventory_key
	from kamra.siu.availability import capacity_by_night, has_active_sius

	start = start_date or nowdate()
	days = min(int(days), 31)
	dates = [add_days(start, i) for i in range(days)]

	room_types = frappe.get_all(
		"Room Type",
		filters={"property": property, "disabled": 0},
		fields=["name", "room_type_name", "base_price", "adults_capacity"],
		order_by="base_price asc",
	)
	default_plan = default_overnight_plan(property)
	default_plan_name = default_plan["name"] if default_plan else None
	default_plan_label = (
		(default_plan.get("rate_plan_name") or default_plan_name)
		if default_plan else None
	)
	inclusive = bool(rates_include_tax(property))
	home = property_currency(property)
	no_public_rate = _("No public rate")
	rate_cache: dict[tuple, float | None] = {}

	def _cell(date, available, rt_name, adults):
		rate = quote_plan_night_rate(
			property,
			rt_name,
			date,
			default_plan_name,
			adults=adults,
			children=0,
			inclusive=inclusive,
			home=home,
			cache=rate_cache,
		)
		cell = {
			"date": str(date),
			"available": available,
			"rate": rate,
		}
		if rate is None:
			cell["rate_label"] = no_public_rate
		return cell

	end = add_days(start, days)
	rows = []
	for rt in room_types:
		rt_adults = max(1, min(2, cint(rt.get("adults_capacity")) or 2))
		# nights the villa <-> room lockout or a group block takes off sale
		locked = villa_locked_nights(property, rt.name, start, end)
		held = block_hold_by_night(property, rt.name, dates)
		if has_active_sius(property, rt.name):
			caps = capacity_by_night(property, rt.name, start, end)
			total = max(caps) if caps else 0
			cells = []
			for i, date in enumerate(dates):
				cap = caps[i] if i < len(caps) else 0
				avail = 0 if str(date) in locked else max(0, cap - held.get(str(date), 0))
				cells.append(_cell(date, avail, rt.name, rt_adults))
		else:
			total = frappe.db.count(
				"Room",
				{"property": property, "room_type": rt.name},
			)
			if not total:
				continue
			bookings = frappe.get_all(
				"Reservation",
				filters={
					"room_type": rt.name,
					"status": ("in", list(LIVE_STATUSES)),
					"check_in_date": ("<", end),
					"check_out_date": (">", start),
				},
				fields=["name", "room", "share_group_id", "check_in_date", "check_out_date"],
			)
			cells = []
			for date in dates:
				d = getdate(date)
				taken = len({
					inventory_key(b) for b in bookings
					if getdate(b.check_in_date) <= d < getdate(b.check_out_date)
				})
				avail = 0 if str(date) in locked else max(0, total - taken - held.get(str(date), 0))
				cells.append(_cell(date, avail, rt.name, rt_adults))
		rows.append({
			"room_type": rt.name,
			"room_type_name": rt.room_type_name,
			"total_rooms": total,
			"rate_plan": default_plan_name,
			"rate_plan_label": default_plan_label,
			"cells": cells,
		})
	return {
		"start": str(start),
		"days": days,
		"dates": [str(d) for d in dates],
		"rate_plan": default_plan_name,
		"rate_plan_label": default_plan_label,
		"currency": home,
		"room_types": rows,
	}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def tape_chart(property: str, start_date: str | None = None, days: int = 14):
	"""Rooms × dates grid with reservation bars - the front desk's home."""
	from frappe.utils import getdate

	start = getdate(start_date or nowdate())
	days = min(int(days), 31)
	end = add_days(start, days)

	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "housekeeping_status",
		        "occupancy_status", "floor"],
		order_by="room_type asc, room_number asc",
	)
	# room-type labels (accordion headers show the name, not the Link id)
	rt_names = {
		rt.name: rt.room_type_name for rt in frappe.get_all(
			"Room Type", filters={"property": property},
			fields=["name", "room_type_name"])}
	for r in rooms:
		r["room_type_name"] = rt_names.get(r.room_type, r.room_type)
	from kamra.reservation_state import LIVE_STATUSES

	bookings = frappe.get_all(
		"Reservation",
		filters={
			"property": property, "room": ("is", "set"),
			"status": ("in", list(LIVE_STATUSES)),
			"check_in_date": ("<", end), "check_out_date": (">=", start),
		},
		fields=["name", "room", "guest", "guest_name", "status",
		        "hold_expires_on",
		        "check_in_date", "check_out_date", "is_day_use", "adults",
		        "planned_check_in_time", "planned_check_out_time",
		        "precheckin_status", "source", "booking_type", "company",
		        "travel_agent", "group_booking", "share_group_id", "is_share_primary"],
	)
	# VIP flag rides in from the guest profile (one lookup per distinct guest)
	guests = {b.guest for b in bookings if b.guest}
	vip = set(frappe.get_all(
		"Guest", filters={"name": ("in", list(guests)), "vip": 1},
		pluck="name")) if guests else set()
	by_room = {}
	for b in bookings:
		b["vip"] = 1 if b.guest in vip else 0
		by_room.setdefault(b.room, []).append(b)
	# rooms held out of sale (house use, VIP, maintenance) draw as bands too
	blocks = frappe.get_all(
		"Room Block",
		filters={
			"property": property, "block_status": "Active",
			"from_date": ("<", end), "to_date": (">", start),
		},
		fields=["name", "room", "reason", "from_date", "to_date", "note"],
	)
	blocks_by_room = {}
	for k in blocks:
		blocks_by_room.setdefault(k.room, []).append(k)
	for r in rooms:
		# Departing overnight stays supply turnover times but have no bar on
		# the first chart date. A day-use stay still occupies that day's slot.
		r["bookings"] = [
			b for b in by_room.get(r.name, ()) if b.is_day_use or getdate(b.check_out_date) > start
		]
		r["blocks"] = blocks_by_room.get(r.name, [])

	# changeover conflicts: same room turns over today and the incoming
	# guest lands before (or within the hk buffer of) the outgoing one
	from kamra.day_use import format_hhmm as _format_hhmm
	conflicts = []
	for r in rooms:
		by_date_out = {}
		for booking in by_room.get(r.name, ()):
			etd = _format_hhmm(booking.planned_check_out_time)
			if etd:
				by_date_out.setdefault(booking.check_out_date, []).append((etd, booking))
		for departures in by_date_out.values():
			departures.sort(key=lambda item: (item[0], item[1].name), reverse=True)
		for b in r["bookings"]:
			in_eta = _format_hhmm(b.planned_check_in_time)
			if not in_eta:
				continue
			for out_etd, out in by_date_out.get(b.check_in_date, ()):
				if out_etd < in_eta:
					break
				if out.name == b.name or (b.share_group_id and b.share_group_id == out.share_group_id):
					continue
				if out.is_day_use and _format_hhmm(out.planned_check_in_time) > in_eta:
					continue
				conflicts.append({
					"room": r.name, "room_number": r.room_number,
					"date": str(b.check_in_date),
					"out_res": out.name, "out_guest": out.guest_name,
					"etd": out_etd,
					"in_res": b.name, "in_guest": b.guest_name,
					"eta": in_eta,
				})
				break

	# the day-by-day house position: sold vs sellable vs the overbooking
	# ceiling, plus the demand tier the pricing engine is applying.
	# pricing.forecast_sold_rooms / forecast_occupancy remain frozen (§8.5).
	from kamra.pricing import demand_tier
	from kamra.room_statistics import forecast_nights

	prop_ob = cint(frappe.get_cached_doc("Property", property).get("house_overbooking_limit"))
	capacity = len(rooms)
	position = []
	for row in forecast_nights(property, start, days):
		d = row["date"]
		sold = row["sold"]
		sellable = row["sellable"]
		occ = row["occupancy_pct"]
		tier = demand_tier(property, "", d, occupancy=occ)
		position.append({
			"date": d,
			"sold": sold,
			"sellable": sellable,
			"capacity": capacity,
			"occupancy": occ,
			"limit": sellable + prop_ob,
			"overbooked": sold > sellable,
			"day_use_rooms": row["day_use_rooms"],
			"premium_pct": tier["premium_pct"] if tier else 0,
			"min_rate": tier["min_rate"] if tier else 0,
		})

	return {
		"start": str(start), "days": days,
		"dates": [str(add_days(start, i)) for i in range(days)],
		"rooms": rooms,
		"position": position,
		"conflicts": conflicts,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def send_precheckin_link(reservation: str, channel: str = "WhatsApp"):
	"""Rotate and send the guest's self check-in link. Sends
	over a connected channel when there is one; otherwise returns the link for
	the desk to share. Marks when it went out so the arrivals board can show it;
	a link nobody was sent is not marked."""
	from kamra.precheckin_links import active, new_link_fields

	res = frappe.db.get_value(
		"Reservation", reservation,
		["name", "property", "guest", "guest_name", "status", "check_out_date"],
		as_dict=True, for_update=True)
	if not res:
		frappe.throw(frappe._("Reservation not found."))
	if not active(res):
		frappe.throw(_("This check-in link is not valid anymore."))
	link_fields = new_link_fields(res)
	link_fields["precheckin_link_sent"] = None
	frappe.db.set_value("Reservation", reservation, link_fields)

	link = public_url(f"checkin/{link_fields['precheckin_token']}")
	phone = frappe.db.get_value("Guest", res.guest, "phone") if res.guest else None
	sent = False
	if phone:
		try:
			from kamra.agents_channels import send_outbound
			# send_outbound reports a dropped message ({"sent": False}) rather
			# than raising, e.g. when no channel is connected
			out = send_outbound(res.property, channel, phone,
			                    f"Hi {res.guest_name}, check in early and skip the "
			                    f"front-desk queue for your stay: {link}")
			sent = bool(out and out.get("sent"))
		except Exception:
			sent = False  # no live channel; fall back to returning the link

	if sent:
		frappe.db.set_value("Reservation", reservation, "precheckin_link_sent",
		                    frappe.utils.now_datetime())
	from kamra.savings import log_action
	log_action("send_precheckin_link", "Reservation", reservation, res.property,
	           minutes_saved=2,
	           rationale=f"Self check-in link {'sent via ' + channel if sent else 'generated'}")
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "link": link, "sent": sent,
	        "channel": channel if sent else None}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def set_stay_times(reservation: str, eta: str | None = None,
                   etd: str | None = None):
	"""Set the planned arrival (ETA) and departure (ETD) times for any stay.
	These drive the hotel-position view on the tape chart: back-to-back
	rooms conflict when the incoming guest lands before the outgoing one
	leaves, and the day's arrival flow is planned around them.

	On a day-use stay the times also re-price an hourly or block rate plan
	(same write path as booking — Reservation.save → apply_pricing)."""
	doc = frappe.get_doc("Reservation", reservation)
	eta, etd = _stay_slot(str(doc.check_in_date), str(doc.check_out_date),
	                      eta, etd)
	if cint(doc.is_day_use):
		doc.planned_check_in_time = eta or None
		doc.planned_check_out_time = etd or None
		doc.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
		return {"ok": True, "amount_after_tax": float(doc.amount_after_tax or 0)}
	frappe.db.set_value("Reservation", reservation, {
		"planned_check_in_time": eta or None,
		"planned_check_out_time": etd or None,
	})
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def set_day_use_times(reservation: str, from_time: str, to_time: str):
	"""Set planned check-in/out times for a day-use booking (drives the hourly
	tape view)."""
	return set_stay_times(reservation, from_time, to_time)


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent")
def position_briefing(property: str, date: str | None = None):
	"""The GM / front-desk position briefing - what Kamra Agent reads out
	at the morning meeting: today's occupancy against the overbooking
	ceiling, arrivals with ETAs, departures with ETDs and balances,
	back-to-back conflicts, the demand tier pricing is applying, and a
	7-day outlook."""
	from frappe.utils import getdate

	from kamra.pricing import demand_tier, forecast_occupancy, forecast_sold_rooms

	d = str(getdate(date or nowdate()))
	prop = frappe.get_cached_doc("Property", property)
	capacity = frappe.db.count("Room", {"property": property})
	house_limit = cint(prop.get("house_overbooking_limit"))
	ob_pct = house_limit * 100 / capacity if capacity else 0

	arrivals = frappe.get_all(
		"Reservation",
		filters={"property": property, "check_in_date": d,
		         "status": "Confirmed"},
		fields=["name", "guest_name", "room", "room_type",
		        "planned_check_in_time", "adults", "children",
		        "precheckin_status", "company", "group_booking"],
		order_by="planned_check_in_time asc")
	departures = frappe.get_all(
		"Reservation",
		filters={"property": property, "check_out_date": d,
		         "status": "Checked In"},
		fields=["name", "guest_name", "room",
		        "planned_check_out_time"],
		order_by="planned_check_out_time asc")
	from kamra.day_use import format_hhmm as _format_hhmm
	for a in arrivals:
		a["eta"] = _format_hhmm(a.planned_check_in_time) or None \
			if a.planned_check_in_time not in (None, "") else None
		a["room_no"] = (a.room or "").split("-")[-1] or None
	for dep in departures:
		dep["etd"] = _format_hhmm(dep.planned_check_out_time) or None \
			if dep.planned_check_out_time not in (None, "") else None
		dep["room_no"] = (dep.room or "").split("-")[-1]
	# what check-out will ask for, unposted nights included
	dep_money = _stay_balances([dep.name for dep in departures])
	for dep in departures:
		dep["balance_due"] = (dep_money.get(dep.name) or {}).get("due", 0.0)

	# back-to-back: departure and arrival share a room today and the times cross
	conflicts = []
	dep_by_room = {x.room: x for x in departures if x.room and x.etd}
	for a in arrivals:
		out = dep_by_room.get(a.room)
		if out and a["eta"] and a["eta"] <= out["etd"]:
			conflicts.append({
				"room_no": out["room_no"], "out_guest": out.guest_name,
				"etd": out["etd"], "in_guest": a.guest_name, "eta": a["eta"]})

	outlook = []
	for i in range(7):
		day = str(add_days(d, i))
		occ = forecast_occupancy(property, day)
		tier = demand_tier(property, "", day, occupancy=occ)
		outlook.append({"date": day, "occupancy": occ,
		                "premium_pct": tier["premium_pct"] if tier else 0,
		                "min_rate": tier["min_rate"] if tier else 0})

	occ_today = outlook[0]["occupancy"]
	out = {
		"date": d,
		"occupancy": occ_today,
		"sold": forecast_sold_rooms(property, d),
		"capacity": capacity,
		"overbooking_pct": ob_pct,
		"overbooking_limit": capacity + house_limit,
		"arrivals": arrivals,
		"departures": departures,
		"changeover_conflicts": conflicts,
		"demand_tier": ({"premium_pct": outlook[0]["premium_pct"],
		                 "min_rate": outlook[0]["min_rate"]}
		                if outlook[0]["premium_pct"] or outlook[0]["min_rate"]
		                else None),
		"outlook": outlook,
	}
	# the front desk sees no occupancy or rates, as on the dashboard
	# (kamra.dashboards.FIGURE_ROLES); balances due stay, the desk collects them
	from kamra.dashboards import sees_figures
	if not sees_figures():
		for k in ("occupancy", "sold", "overbooking_pct", "overbooking_limit",
		          "demand_tier", "outlook"):
			out.pop(k)
		out["figures_hidden"] = True
	return out


# Demand tiers are a revenue control: the revenue manager sets them (the
# Settings -> Revenue card), the desk and finance keep the access they had.
HURDLE_ROLES = ("Front Desk", "Finance", "Revenue Manager", "Kamra Agent")


@frappe.whitelist()
@require_roles(*HURDLE_ROLES)
def hurdle_rates(property: str):
	"""The demand tiers: at each occupancy threshold, the premium applied
	and the minimum sell rate enforced. A row with a room type applies to
	that type only and beats the property-wide row at the same threshold."""
	rows = frappe.get_all(
		"Hurdle Rate", filters={"property": property, "disabled": 0},
		fields=["name", "room_type", "occupancy_from", "premium_pct",
		        "min_rate"],
		order_by="occupancy_from asc")
	names = {r.room_type for r in rows if r.room_type}
	labels = dict(frappe.get_all(
		"Room Type", filters={"name": ("in", list(names))},
		fields=["name", "room_type_name"], as_list=True)) if names else {}
	for r in rows:
		r["room_type_name"] = labels.get(r.room_type) if r.room_type else None
	return rows


@frappe.whitelist(methods=["POST"])
@require_roles(*HURDLE_ROLES, scope={"name": "Hurdle Rate"})
def save_hurdle_rate(property: str, occupancy_from: float,
                     premium_pct: float = 0, min_rate: float = 0,
                     room_type: str | None = None, name: str | None = None):
	if not (0 <= float(occupancy_from) <= 100):
		frappe.throw("Occupancy threshold must be between 0 and 100.")
	if float(premium_pct or 0) < 0 or float(min_rate or 0) < 0:
		frappe.throw("Premium and hurdle must not be negative.")
	if room_type:
		from kamra.booking_refs import resolve_room_type
		room_type = resolve_room_type(property, room_type)
	doc = (frappe.get_doc("Hurdle Rate", name) if name
	       else frappe.new_doc("Hurdle Rate"))
	doc.update({
		"property": property, "room_type": room_type or None,
		"occupancy_from": float(occupancy_from),
		"premium_pct": float(premium_pct or 0),
		"min_rate": float(min_rate or 0),
	})
	# the role gate above is the permission; Revenue Manager has no DocPerm
	doc.save(ignore_permissions=True)
	return {"ok": True, "name": doc.name}


@frappe.whitelist(methods=["POST"])
@require_roles(*HURDLE_ROLES, scope={"name": "Hurdle Rate"})
def delete_hurdle_rate(name: str):
	frappe.delete_doc("Hurdle Rate", name, ignore_permissions=True)
	return {"ok": True}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def tape_chart_hourly(property: str, date: str | None = None):
	"""Single-day, rooms x hours. Day-use bookings sit at their planned times;
	an overnight stay covering this day shows as a full-width occupied band."""
	from frappe.utils import getdate

	d = getdate(date or nowdate())
	prop = frappe.get_cached_doc("Property", property)

	def _hour(v, default):
		try:
			return int(str(v).split(":")[0])
		except (ValueError, AttributeError):
			return default

	start_h = _hour(prop.get("hourly_view_start"), 6)
	end_h = _hour(prop.get("hourly_view_end"), 23) or 23
	if end_h <= start_h:
		start_h, end_h = 6, 23

	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "housekeeping_status"],
		order_by="room_type asc, room_number asc")
	rt_names = {rt.name: rt.room_type_name for rt in frappe.get_all(
		"Room Type", filters={"property": property},
		fields=["name", "room_type_name"])}
	for r in rooms:
		r["room_type_name"] = rt_names.get(r.room_type, r.room_type)

	from kamra.reservation_state import LIVE_STATUSES

	rows = frappe.get_all(
		"Reservation",
		filters={"property": property, "room": ("is", "set"),
		         "status": ("in", list(LIVE_STATUSES)),
		         "check_in_date": ("<=", str(d)),
		         "check_out_date": (">=", str(d))},
		fields=["name", "room", "guest", "guest_name", "status", "hold_expires_on",
		        "is_day_use",
		        "check_in_date", "check_out_date", "planned_check_in_time",
		        "planned_check_out_time", "source", "booking_type", "company",
		        "group_booking", "travel_agent"])
	vipset = set(frappe.get_all(
		"Guest", filters={"name": ("in", [r.guest for r in rows if r.guest] or [""]),
		                  "vip": 1}, pluck="name"))
	by_room = {}
	for b in rows:
		b["vip"] = 1 if b.guest in vipset else 0
		# overnight (multi-day) stay that includes today -> full band, no times
		b["overnight"] = 0 if b.is_day_use else 1
		if b.is_day_use:
			from kamra.day_use import format_hhmm as _format_hhmm
			b["from_hour"] = (
				_format_hhmm(b.planned_check_in_time) or "10:00"
				if b.planned_check_in_time not in (None, "") else "10:00"
			)
			b["to_hour"] = (
				_format_hhmm(b.planned_check_out_time) or "18:00"
				if b.planned_check_out_time not in (None, "") else "18:00"
			)
		by_room.setdefault(b.room, []).append(b)
	for r in rooms:
		r["bookings"] = by_room.get(r.name, [])
	return {"date": str(d), "start_hour": start_h, "end_hour": end_h,
	        "rooms": rooms}


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def venue_calendar(property: str, start_date: str | None = None, days: int = 14):
	"""Venues × dates with their bookings - the banquet/function diary. Shows
	each venue's schedule so you can see availability and spot conflicts."""
	from frappe.utils import getdate

	start = getdate(start_date or nowdate())
	days = min(int(days), 31)
	end = add_days(start, days)
	venues = frappe.get_all(
		"Venue", filters={"property": property, "disabled": 0},
		fields=["name", "venue_name", "capacity", "base_price"],
		order_by="venue_name asc")
	bookings = frappe.get_all(
		"Venue Booking",
		filters={"property": property,
		         "event_date": ("between", [str(start), str(add_days(end, -1))])},
		fields=["name", "venue", "event_type", "status", "event_date",
		        "start_time", "end_time", "customer_name", "attendees",
		        "quoted_amount", "advance_received"],
		order_by="event_date asc, start_time asc")
	by_venue = {}
	for b in bookings:
		b["start_time"] = str(b.start_time or "")[:5]
		b["end_time"] = str(b.end_time or "")[:5]
		b["event_date"] = str(b.event_date)
		by_venue.setdefault(b.venue, []).append(b)
	for v in venues:
		v["bookings"] = by_venue.get(v.name, [])
	return {
		"start": str(start), "days": days,
		"dates": [str(add_days(start, i)) for i in range(days)],
		"venues": venues,
	}


ROOM_MOVE_READY_STATUSES = {"Clean", "Inspected", "Ready"}


def _room_move_target(doc, room, *, strict=False, lock=False):
	target = frappe.db.get_value(
		"Room", {"name": room, "property": doc.property},
		["room_type", "housekeeping_status", "occupancy_status"],
		as_dict=True, for_update=lock)
	if not target:
		message = (
			_("The destination room is outside this property.") if strict
			else _("Room {0} is not in this property.").format(room)
		)
		frappe.throw(message, frappe.PermissionError)
	if doc.status == "Checked In" and (not doc.room or doc.get("occupied_members")
			or (doc.sellable_unit and doc._composite_members(for_update=lock))):
		frappe.throw(_("Room Move requires a stay assigned to a single physical room."))
	if room != doc.room:
		if target.housekeeping_status in ("Out of Service", "Out of Order") or (
				strict and (target.housekeeping_status not in ROOM_MOVE_READY_STATUSES
				            or target.occupancy_status != "Vacant")):
			frappe.throw(_("Choose a vacant room marked Clean, Inspected or Ready."))
	if doc.unit_for_room(room):
		target.room_type = doc.room_type
	return target


def _move_option(doc, target_type, upgrade_type, rate_mode):
	if upgrade_type not in (None, "None", "Complimentary", "Paid"):
		frappe.throw(_("Choose a valid upgrade type."))
	if target_type == doc.room_type:
		return ("custom" if upgrade_type is None and rate_mode == "custom"
		        and doc.status != "Checked In" else "source"), "None"
	if upgrade_type == "Complimentary" or (upgrade_type is None and rate_mode == "source"):
		return "source", "Complimentary"
	if upgrade_type in ("None", "Paid"):
		return "destination", "Paid"
	return rate_mode, "Paid"


def _move_approval_required(property):
	return _move_approval_gate(property).required


def _move_approval_gate(property):
	from kamra.approval_policy import gate_existing
	return gate_existing(property, "complimentary_upgrade", waive_when_off=True,
		setting_on=bool(frappe.db.get_value("Property", property, "complimentary_upgrade_approval")))


def _swap_rooms(reservation, new_room, swap_reservation, reason):
	from kamra.business_date import get_business_date
	from kamra.folio import room_assignment_start
	from kamra.housekeeping import clear_stay_room_state
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.savings import log_action

	property = frappe.db.get_value("Reservation", reservation, "property")
	assert_property_access(property)
	lock_property_for_inventory(property)
	stays = {name: frappe.get_doc("Reservation", name, for_update=True)
	         for name in sorted({reservation, swap_reservation})}
	stay, other = stays[reservation], stays[swap_reservation]
	if (stay.property != other.property or stay.status != "Checked In"
			or other.status != "Checked In" or stay.room_type != other.room_type
			or not stay.room or other.room != new_room or stay.room == new_room):
		frappe.throw(_("Choose two checked-in rooms of the same type at this property."))
	for doc in sorted((stay, other), key=lambda res: res.room):
		target = _room_move_target(doc, doc.room, lock=True)
		if target.housekeeping_status not in ROOM_MOVE_READY_STATUSES:
			frappe.throw(_("Both rooms must be marked Clean, Inspected or Ready."))
	savepoint = "room_swap"
	frappe.db.savepoint(savepoint)
	try:
		stay.room, other.room = other.room, stay.room
		# The first save sees the other stay at its old address in the database.
		# Validate against its destination while both stays are locked.
		stay.flags.pending_room_swap = (other.name, other.room, other.unit_for_room(other.room))
		for doc, counterpart in ((stay, other), (other, stay)):
			doc.flags.kamra_swap_reservation = counterpart.name
			doc.save()
			clear_stay_room_state(property, doc.room)
			frappe.db.set_value("Room", doc.room, "occupancy_status", "Occupied")
			log_action("room_move", "Reservation", doc.name, property, rationale=reason or "",
			           before_snapshot={"room": counterpart.room, "assignment_since": room_assignment_start(doc, counterpart.room)},
			           after_snapshot={"room": doc.room, "swapped_with": counterpart.name,
			                           "effective_date": str(get_business_date(property))})
	except Exception:
		frappe.db.rollback(save_point=savepoint)
		raise
	from kamra.checkin import revocation_warnings
	pending = revocation_warnings(stay, [other.room], "room_move_revoke")
	revocation_warnings(other, [stay.room], "room_move_revoke", pending)
	return {"ok": True, "pending_revocations": pending, "room": stay.room, "room_type": stay.room_type,
	        "room_type_to_charge": stay.get("room_type_to_charge") or stay.room_type,
	        "amount_after_tax": float(stay.amount_after_tax or 0)}


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Front Desk", "Kamra Agent")
def move_room(reservation: str, new_room: str, upgrade_type: str = "None",
              reason: str | None = None, confirm_price: int = 0,
              supervisor_user: str | None = None, supervisor_pin: str | None = None,
              swap_reservation: str | None = None):
	"""Move into a ready room using the booked rate or a server-priced rate."""
	if swap_reservation:
		if upgrade_type != "None":
			frappe.throw(_("A room swap keeps both booked rates."))
		return _swap_rooms(reservation, new_room, swap_reservation, reason)
	return _move_reservation(
		reservation, new_room, reason, confirm_price, "destination", None,
		supervisor_user, supervisor_pin, upgrade_type)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def move_reservation(reservation: str, new_room: str,
                     reason: str | None = None, confirm_price: int = 0,
                     rate_mode: str = "destination",
                     agreed_rate: float | None = None,
                     supervisor_user: str | None = None,
                     supervisor_pin: str | None = None,
                     upgrade_type: str | None = None):
	"""Room move / upgrade - mid-stay or before arrival. Overlap guard re-runs.
	One writer for the tape chart, the reservation drawer and the GRC (#113).

	The new room may be a DIFFERENT room type (e.g. Standard -> Suite): the
	reservation's room type follows the room it moves into, so upgrades and
	downgrades are allowed. If the booking auto-prices, the new type's rate
	is quoted and locked - shown first by room_move_preview, and refused
	unless confirm_price=1 when it changes the bill. A same-type move keeps
	the locked nightly rates; a manually-priced booking keeps its amount.

	rate_mode: "destination" (the new type's rate, above), "source" (keep
	what the guest pays now) or "custom" (agreed_rate per night; Revenue
	Manager / admins only). A discounted stay re-priced for its new room type
	takes the discount rules again (supervisor_user + pin_secret sign it
	off when it needs one)."""
	return _move_reservation(reservation, new_room, reason, confirm_price, rate_mode,
	                         agreed_rate, supervisor_user, supervisor_pin, upgrade_type)


def _move_reservation(reservation, new_room, reason, confirm_price, rate_mode,
                      agreed_rate, supervisor_user, supervisor_pin, upgrade_type):
	doc = frappe.get_doc("Reservation", reservation)
	assert_property_access(doc.property)
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(doc.property)
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	if doc.status not in ("Confirmed", "Checked In", "Held", "Pending Payment"):
		frappe.throw(_("Only active reservations can be moved."))
	target = _room_move_target(
		doc, new_room, strict=upgrade_type is not None or doc.status == "Checked In", lock=True)
	if new_room == doc.room:
		return {"ok": True, "room": doc.room, "room_type": doc.room_type,
		        "room_type_to_charge": doc.get("room_type_to_charge") or doc.room_type,
		        "amount_after_tax": float(doc.amount_after_tax or 0)}
	old_room = doc.room
	old_type = doc.room_type
	old_amount = float(doc.amount_after_tax or 0)
	new_type = target.room_type
	rate_mode, classification = _move_option(doc, new_type, upgrade_type, rate_mode)
	upgrade_approver = None
	reason = (reason or "").strip()
	if classification == "Complimentary":
		g = _move_approval_gate(doc.property)
		if g.reason == "agent_origin":
			frappe.throw(_("A complimentary upgrade needs a manager at the hotel screen."), frappe.PermissionError)
		if not reason and (upgrade_type is not None or doc.status == "Checked In" or g.required):
			frappe.throw(_("Enter a reason for the complimentary upgrade."))
		upgrade_approver = frappe.session.user
		if g.required or supervisor_user or supervisor_pin:
			from kamra.authz import verify_supervisor
			upgrade_approver = verify_supervisor(
				doc.property, supervisor_user, supervisor_pin, requester=frappe.session.user,
				action="complimentary_upgrade",
				reference_doctype="Reservation", reference_name=doc.name, reason=reason)
		elif g.waived:
			from kamra.approval_policy import record_waiver
			record_waiver(g, property=doc.property, action="complimentary_upgrade",
				reference_doctype="Reservation", reference_name=doc.name, reason_code=None,
				reason=reason, after={"approver": upgrade_approver, "room": new_room})
	else:
		_discount_sign_off(doc, supervisor_user, supervisor_pin)
	from kamra.folio import room_assignment_start
	before = {"room": old_room, "room_type": old_type, "amount_after_tax": old_amount,
	          "assignment_since": room_assignment_start(doc, old_room),
	          "room_type_to_charge": doc.get("room_type_to_charge") or old_type,
	          "upgrade_type": doc.get("upgrade_type")}
	doc.flags.kamra_room_move_audit = True
	doc.original_room_type = doc.get("original_room_type") or old_type
	before_rate = flt(doc.get("agreed_rate"))
	before_fixed = cint(doc.get("fixed_rate"))
	preview = _move_price(doc, new_type, rate_mode, agreed_rate,
	                      authoritative=upgrade_type is not None)
	_require_price_confirmation(preview, confirm_price)
	if new_type != old_type:
		doc.upgrade_type = "None" if preview["difference"] < 0 else classification
		doc.upgrade_reason = reason or None
		doc.upgrade_approved_by = upgrade_approver
	doc.flags.kamra_room_move = True
	doc.room = new_room
	from kamra.ledger import _currency_places, _round_currency
	places = _currency_places(doc.property)
	eps = 0.5 * (10 ** -places)
	if (rate_mode == "custom"
			or abs(flt(doc.get("agreed_rate")) - before_rate) >= eps
			or (doc.flags.get("kamra_contract_relocked")
			    and cint(doc.get("fixed_rate")) != before_fixed)):
		# the room move is a governed writer of the agreed rate
		# (Reservation.guard_agreed_rate): a custom rate is a manager's, even
		# at the rate the stay already holds; the new room's own rate clears it,
		# including when the destination contract tariff equals before_rate
		doc.flags.kamra_agreed_rate_override = True
	if rate_mode == "custom":
		doc.fixed_rate = 1  # a rate set by hand: OPERA's Fixed Rate
	if rate_mode == "source":
		# keep what the guest pays: re-key the lock so the save keeps the rates
		doc.rate_lock_key = doc.rate_lock_key_for(doc.quote_inputs())
	doc.save()
	pending = []
	if doc.status == "Checked In" and old_room and old_room != new_room:
		from kamra.checkin import revocation_warnings
		pending = revocation_warnings(doc, [old_room], "room_move_revoke")
		from kamra.housekeeping import clear_stay_room_state
		clear_stay_room_state(doc.property, old_room)
		clear_stay_room_state(doc.property, new_room)
		if frappe.db.get_value("Room", old_room, "housekeeping_status") in ("Out of Order", "Out of Service"):
			frappe.db.set_value("Room", old_room, "occupancy_status", "Vacant")
		else:
			frappe.db.set_value("Room", old_room,
			                    {"occupancy_status": "Vacant",
			                     "housekeeping_status": "Dirty"})
		frappe.db.set_value("Room", new_room, "occupancy_status", "Occupied")
	from kamra.savings import log_action
	note = f"{old_room} → {new_room}"
	if new_type and new_type != old_type:
		note += f" · {old_type} → {new_type}"
	if abs(float(doc.amount_after_tax or 0) - old_amount) > eps:
		note += (f" · re-priced {old_amount:,.{places}f} → "
		         f"{float(doc.amount_after_tax or 0):,.{places}f} (confirmed)")
	if rate_mode != "destination":
		note += f" · rate: {rate_mode}"
	if rate_mode == "custom":
		from kamra.webhooks import emit_rate_overridden
		emit_rate_overridden(doc.property, {
			"scope": "stay", "reservation": doc.name, "room_type": doc.room_type,
			"room": doc.room, "rate": float(agreed_rate or 0),
			"start_date": str(doc.check_in_date), "end_date": str(doc.check_out_date),
			"previous_amount": _round_currency(old_amount, places),
			"amount_after_tax": _round_currency(doc.amount_after_tax, places),
			"reason": (reason or "").strip() or None})
	# who signed off the discount the move re-priced (as amend_stay logs it)
	approver = (doc.flags.get("kamra_discount_governance") or {}).get("approver")
	if approver:
		note += f" · discount signed off by {approver}"
	if (reason or "").strip():
		note += f" · {reason.strip()[:140]}"
	from kamra.business_date import get_business_date
	after = {"room": doc.room, "room_type": doc.room_type,
	         "amount_after_tax": float(doc.amount_after_tax or 0),
	         "room_type_to_charge": doc.get("room_type_to_charge") or doc.room_type,
	         "upgrade_type": doc.get("upgrade_type")}
	log_action("room_move", "Reservation", doc.name, doc.property, rationale=note,
	           approver=upgrade_approver or approver, before_snapshot=before,
	           after_snapshot={**after, "nights": preview["nights"], "reason": reason,
	                           "effective_date": str(get_business_date(doc.property) if doc.status == "Checked In"
	                                                 else doc.check_in_date)})
	return {"ok": True, "pending_revocations": pending, **after}


def _can_set_rate() -> bool:
	# the same people who may set room rates (set_room_rate)
	return _is_admin() or "Revenue Manager" in frappe.get_roles()


def _check_night_prices(property: str, room_type: str, check_in_date: str,
                        check_out_date: str, night_prices, *,
                        voucher_code: str | None = None,
                        rate_plan: str | None = None,
                        company: str | None = None, ota_total: float = 0,
                        group_booking: str | None = None, travel_agent: str | None = None) -> dict:
	"""Gate for nights a desk priced by hand ({"YYYY-MM-DD": Decimal}, empty
	when none were typed). Refuses - with the reason, never silently - a payload
	that is malformed, a caller without the right to set rates, or a booking
	whose price something else already decides: a voucher, a rate plan (its
	own or the company's negotiated one), an OTA total or a group block rate."""
	from kamra.pricing import negotiated_rate_plan, normalize_night_prices, refuse_with_night_prices
	from kamra.rates import effective_rate_plan_required
	typed = normalize_night_prices(night_prices, check_in_date, check_out_date)
	if not typed:
		return {}
	if not _can_set_rate():
		frappe.throw(_("Only a Revenue Manager or Hotel Admin can set nightly prices."),
		             frappe.PermissionError)
	if effective_rate_plan_required(property):
		frappe.throw(
			_("Hand-set nightly prices cannot be used while a rate plan is required for this property. "
			  "Choose a rate plan or apply a discount instead.")
		)
	if voucher_code:
		refuse_with_night_prices(_("a voucher"))
	if rate_plan:
		refuse_with_night_prices(_("a rate plan"))
	from kamra.pricing import travel_agent_rate_plan
	if travel_agent_rate_plan(property, travel_agent):
		refuse_with_night_prices(_("a rate plan"))
	if negotiated_rate_plan(property, company):
		refuse_with_night_prices(_("the company's negotiated rate plan"))
	if flt(ota_total) > 0:
		refuse_with_night_prices(_("an OTA total, which already sets the price"))
	from kamra.group_blocks import group_rate
	if group_rate(group_booking, room_type) > 0:
		refuse_with_night_prices(_("the group's block rate"))
	return typed


def _record_night_prices(doc, typed: dict) -> None:
	"""Leave the trail for a booking priced night by night: a comment on the
	reservation, the action log, and the rate.overridden webhook (scope night)."""
	from kamra.localization import money_text
	from kamra.savings import log_action
	from kamra.webhooks import emit_rate_overridden
	typed_text = ", ".join(f"{d} {float(p):,.2f}" for d, p in sorted(typed.items()))
	doc.add_comment("Comment", _("Hand-set nightly prices: {0}. The other nights are at the rate card.")
	                .format(typed_text))
	log_action(
		"set_night_prices", "Reservation", doc.name, doc.property,
		rationale=(f"Hand-set nightly prices on {doc.room_type} "
		           f"{doc.check_in_date}→{doc.check_out_date}: "
		           + ", ".join(f"{d} {money_text(doc.property, float(p))}"
		                       for d, p in sorted(typed.items()))
		           + f"; total {money_text(doc.property, doc.amount_after_tax)}"))
	from kamra.ledger import _currency_places, _round_currency
	emit_rate_overridden(doc.property, {
		"scope": "night", "reservation": doc.name, "room_type": doc.room_type,
		"room": doc.room, "start_date": str(doc.check_in_date),
		"end_date": str(doc.check_out_date),
		"nights": [{"date": d, "price": float(p)} for d, p in sorted(typed.items())],
		"amount_after_tax": _round_currency(doc.amount_after_tax, max(_currency_places(doc.property), 2)),
		"reason": None})


def _current_nightly(res) -> float:
	"""What one night of this stay costs now, on the basis an agreed rate is
	entered in: the locked rates' average (the rate the folio bills), else
	the agreed rate. The locked rates are always before tax; where the
	property's prices include tax (rates_include_tax) an agreed rate is a
	gross price, so each locked night is put back to gross with its own tax
	rate before the two are compared."""
	from kamra.ledger import _currency_places, _round_currency
	from kamra.pricing import rates_include_tax
	rows = res.get("night_rates") or []
	if rows:
		gross = rates_include_tax(res.property)
		rates = [flt(r.rate) * (1 + flt(r.gst_rate) / 100 if gross else 1)
		         for r in rows]
		return _round_currency(sum(rates) / len(rates), max(_currency_places(res.property), 2))
	return flt(res.get("agreed_rate"))


# who may ask an AI agent to agree a rate for them: the people who set one
# at the desk themselves
AGREED_RATE_CALLER_ROLES = ("Front Desk", "Revenue Manager", "Hotel Admin")


def _refuse_agent_rate(reason: str):
	frappe.throw(_("{0} A manager approves it on the hotel screen.").format(reason),
	             frappe.PermissionError)


def _property_company(property: str) -> str | None:
	meta = frappe.get_meta("Property")
	for fld in ("company", "custom_company"):
		if meta and meta.has_field(fld):
			company = frappe.db.get_value("Property", property, fld)
			if company:
				return company
	try:
		prop_doc = frappe.get_cached_doc("Property", property)
		company = prop_doc.get("company") or prop_doc.get("custom_company")
		if company:
			return company
	except Exception:
		pass
	try:
		return frappe.db.get_single_value("Global Defaults", "default_company") or None
	except Exception:
		return None


def _verify_discount_supervisor(property: str, supervisor_user: str | None,
                                supervisor_pin: str | None, *,
                                amount_home: float,
                                requester: str | None = None) -> str:
	"""Verify a supervisor's PIN and enforce Company-currency DoA floor/discount caps.

	`amount_home` is always translated into Property/Company currency (HWAER) so
	a foreign-currency discount can never bypass a Company-currency Approval Limit."""
	from kamra.authz import verify_supervisor
	from kamra.erp_bridge import get_bridge_script
	from kamra.localization import money_text

	req = requester or frappe.session.user
	company = _property_company(property)
	amt = flt(amount_home)
	approver = verify_supervisor(
		property, supervisor_user, supervisor_pin, requester=req,
		company=company, amount=amt, max_amount_field="custom_floor_override_max_amount",
	)
	if amt <= 0 or not company or get_bridge_script("siteops_doa.verify_floor_authority") is not None:
		return approver

	if frappe.db.exists("DocType", "Approval Limit"):
		meta = frappe.get_meta("Approval Limit")
		if meta and meta.has_field("custom_floor_override_max_amount"):
			approver_roles = list(frappe.get_roles(approver) or [])
			if approver_roles:
				limits = frappe.get_all(
					"Approval Limit",
					filters={
						"company": company,
						"role": ("in", approver_roles),
						"disabled": 0,
					},
					fields=["role", "custom_floor_override_max_amount"],
				)
				caps = [
					flt(row.get("custom_floor_override_max_amount"))
					for row in (limits or [])
					if flt(row.get("custom_floor_override_max_amount")) > 0
				]
				if caps and amt > max(caps) + 1e-6:
					max_cap = max(caps)
					frappe.throw(
						_("[SITEOPS-DOA-LIMIT] Discount {0} exceeds supervisor approval limit {1}.").format(
							money_text(property, amt), money_text(property, max_cap),
						),
						frappe.PermissionError,
					)
	return approver


RATE_RAISE_ROLES = ("Revenue Manager", "Hotel Admin")


def _noninteractive_rate_call():
	request = getattr(getattr(frappe, "local", None), "request", None)
	return bool(frappe.flags.get("in_job") or (request and request.headers.get("Authorization")))


def _manual_meal_amounts(res, snap, quoted, locked, days, places):
	"""Recover the booked flat meal amounts for rows a manual stay never locked."""
	from kamra.ledger import _round_currency

	if not res.meal_plan:
		return {}
	amounts = {}
	for day in days:
		night = quoted.get(day) or {}
		amount = locked[day].meal_amount if day in locked else night.get("locked_meal_amount", night.get("meal_amount"))
		if amount is not None:
			amounts[day] = flt(amount)
	missing = [day for day in days if day not in amounts]
	if missing:
		plan = frappe.get_cached_doc("Meal Plan", res.meal_plan)
		if plan.get("package_elements"):
			return amounts  # package posting owns these nights
		if snap.get("meal_total") is not None:
			remaining = flt(snap["meal_total"]) - sum(amounts.values())
			for i, day in enumerate(missing):
				amounts[day] = _round_currency(remaining / (len(missing) - i), places)
				remaining -= amounts[day]
		else:
			flat = (res.adults or 1) * flt(plan.price_per_adult) + (res.children or 0) * flt(plan.price_per_child)
			amounts.update(dict.fromkeys(missing, flat))
	return amounts


def _manual_room_gst(res, day, posted, old, quoted, entry):
	from kamra.pricing import _dec, billing_room_type, room_gst_rate

	for rate in (posted.get("posted_gst_rate"), posted.get("gst_rate"), old.gst_rate if old else None,
	             quoted.get("room_gst_rate"), quoted.get("gst_rate")):
		if rate is not None:
			return flt(rate)
	if quoted.get("room_net") and quoted.get("room_tax") is not None:
		return 100 * flt(quoted["room_tax"]) / flt(quoted["room_net"])
	room = frappe.get_cached_doc("Room Type", billing_room_type(res, day))
	return float(room_gst_rate(res.property, room, _dec(entry)))


def _manual_package_addons(res, days, *, holiday, meals=None):
	"""Use the posting schedule and tax rate of each separately priced package element."""
	from kamra.packages import active_package_for_reservation, split_package_night
	from kamra.pricing import _dec

	amount = tax = _dec(0)
	for day in days:
		package = active_package_for_reservation(res, day, include_meal=not holiday)
		if not package or (package.doctype == "Holiday Package") != holiday:
			continue
		if meals and meals.get(day):  # a locked flat meal replaces the meal entitlement
			continue
		split = split_package_night(res, package, 0, day)
		amount += split["addon_total"]
		tax += sum(el["amount"] * _dec(el["gst_rate"]) / 100 for el in split["elements"]
		           if not el["included_in_rate"])
	return amount, tax


def _restore_manual_meal_item(res, snap, days, meals):
	"""Recover the meal line for legacy stays whose quote line items are missing."""
	from kamra.folio import _fnb_gst
	from kamra.pricing import _dec

	if snap.get("line_items") or not res.meal_plan:
		return
	flat = sum(map(_dec, meals.values()), _dec(0))
	amount, tax = _manual_package_addons(res, days, holiday=False, meals=meals)
	amount += flat
	tax += flat * _dec(_fnb_gst(res.property)) / 100
	if amount:
		snap["meal_total"] = float(amount)
		snap["line_items"] = [dict(component="meal_plan", amount=float(amount), tax_amount=float(tax),
		                           nights_applied=len(days))]


def _posted_desk_price(charge, *, included_levy, inclusive_tax):
	net, tax = charge["base"], charge["tax"]
	if included_levy:
		net += charge["levy_base"]
		tax += charge["levy_tax"]
	return net + (tax if inclusive_tax else 0)


def _room_rate_history(res, snap, quoted, posted):
	"""Recover each booked room price on both the nightly net and desk entry bases."""
	from kamra.ledger import _round_currency
	from kamra.pricing import _stay_nights, booked_levy_inclusive, night_rate_places, rates_include_tax

	days = _stay_nights(res.check_in_date, res.check_out_date)
	places = night_rate_places(res.property)
	inclusive = rates_include_tax(res.property)
	locked = {str(r.stay_date): r for r in res.get("night_rates") or []}
	meals = _manual_meal_amounts(res, snap, quoted, locked, days, places)
	_restore_manual_meal_item(res, snap, days, meals)
	net, entry = {}, {}
	included = booked_levy_inclusive(snap)
	for day in days:
		charge, old, night = posted.get(day), locked.get(day), quoted.get(day) or {}
		if charge:
			net[day] = _posted_desk_price(charge, included_levy=included, inclusive_tax=False)
			entry[day] = _posted_desk_price(charge, included_levy=included, inclusive_tax=inclusive)
		elif old:
			net[day] = flt(old.rate)
			entry[day] = net[day] * (1 + flt(old.gst_rate) / 100 if inclusive else 1)
		elif night.get("rate") is not None:
			discounted = snap.get("reservation_discount_total") or snap.get("rediscounted_at")
			net[day] = flt(night["rate"] if discounted else night.get("planned_rate", night["rate"]))
			entry[day] = flt(night.get("sold_room_gross", net[day] * (1 + flt(night.get("gst_rate")) / 100))) if inclusive else net[day]

	missing = [day for day in days if day not in net]
	if missing:
		header = res.amount_after_tax if inclusive else res.amount_before_tax
		extras = sum(flt(item.get("amount")) + (flt(item.get("tax_amount")) if inclusive else 0)
		             for item in snap.get("line_items") or [] if item.get("component") != "accommodation"
		             and not (included and item.get("component") == "room_levy"))
		fallback = flt(res.get("agreed_rate")) or (flt(header) - extras - sum(entry.values())) / len(missing)
		for day in missing:
			gst = _manual_room_gst(res, day, {}, None, {}, fallback) if inclusive else 0
			entry[day], net[day] = fallback, fallback / (1 + gst / 100)
	return ({day: _round_currency(entry[day], places) for day in days},
	        {day: _round_currency(net[day], places) for day in days}, meals)


def _manual_rate_preview(res, amount, snap, quoted, posted, prior, meals):
	"""Change the room component of hand-priced nights, preserving other charges."""
	from kamra.ledger import _round_currency, minor_unit
	from kamra.pricing import (
		booked_levy_inclusive,
		inclusive_levy_night,
		night_rate_places,
		rates_include_tax,
	)

	places = night_rate_places(res.property)
	inclusive = rates_include_tax(res.property)
	prop = frappe.get_cached_doc("Property", res.property)
	unit = minor_unit(res.property)
	included = booked_levy_inclusive(snap)
	locked = {str(r.stay_date): r for r in res.get("night_rates") or []}
	rows, nights = [], []
	for day in prior:
		old = locked.get(day)
		charged = posted.get(day) or {}
		entry = res.posted_agreed_entry(charged) or amount
		gst = _manual_room_gst(res, day, charged, old, quoted.get(day) or {}, entry)
		factor = 1 + gst / 100 if inclusive else 1
		booked = quoted.get(day) or {}
		net = _round_currency(entry / factor, places)
		tax = entry - net if inclusive else net * gst / 100
		night = dict(quoted.get(day) or {}, date=day, sold_room_gross=entry if inclusive else net + tax,
		             room_gst_rate=gst, rate=net, gst_rate=gst, base_rate=net, discount_amount=0)
		if included:
			room, vat, fee, fee_vat = inclusive_levy_night(entry, gst, prop, unit)
			night.update(room_net=float(room), room_tax=float(vat), levy_net=float(fee), levy_tax=float(fee_vat),
			             levy_gst_rate=gst if prop.get("room_levy_taxable") != 0 else 0)
		row = old.as_dict() if old else {}
		row.update(stay_date=day, rate=net, hand_price=entry, base_rate=net, quoted_base_rate=net,
		           discount_amount=0, gst_rate=gst, rate_code_amount=row.get("rate_code_amount", booked.get("rate_code_amount", prior[day])),
		           sold_room_gross=night["sold_room_gross"], meal_amount=meals.get(day, 0))
		if day in meals:
			night["locked_meal_amount"] = meals[day]
		if included:
			row["levy_components"] = night
		rows.append(row)
		nights.append(night)
	res.flags.manual_agreed_rate = True
	hold = res.hold_charged_nights(rows)
	was = flt(res.amount_after_tax)
	_apply_manual_rate_totals(res, snap, prop, posted, rows, nights, hold["lines"],
	                          inclusive=inclusive, included=included, places=places)
	res.agreed_rate = amount
	res.flags.rate_change_lines = res.flags.preview_rate_lines = hold["lines"]
	res.flags.kamra_repriced_rows = rows
	return dict(current_amount=was, new_amount=res.amount_after_tax,
	            difference=round(res.amount_after_tax - was, places), needs_confirmation=res.amount_after_tax != was,
	            charged_nights=_charged_nights_summary(hold, places),
	            nights=[dict(date=r["stay_date"], rate=r["rate"]) for r in rows])


def _apply_manual_rate_totals(res, snap, prop, posted, rows, nights, adjustments, *, inclusive, included, places):
	"""Rebuild room and levy components while retaining the booked charges for meals and other extras."""
	from kamra.ledger import _currency_places, _round_currency

	lines = {line["night"]: line for line in adjustments}
	levy_taxable = prop.get("room_levy_taxable") != 0
	room_base = room_tax = levy = levy_tax = 0.0
	for row, night in zip(rows, nights, strict=True):
		day = row["stay_date"]
		charged = posted.get(day)
		if charged:
			line = lines.get(day) or {}
			net = charged["base"] + flt(line.get("amount"))
			tax = charged["tax"] + flt(line.get("gst_amount", flt(line.get("amount")) * charged["gst_rate"] / 100))
			fee, fee_vat = charged["levy_base"], charged["levy_tax"]
			row["rate"] = _round_currency(net + (fee if included else 0), places)
			night_tax = tax + (fee_vat if included else 0)
			row["hand_price"] = _round_currency(row["rate"] + (night_tax if inclusive else 0), places)
			night.update(rate=row["rate"], sold_room_gross=net + tax + (fee + fee_vat if included else 0))
			if included:
				night.update(room_net=net, room_tax=tax, levy_net=fee, levy_tax=fee_vat)
		elif included:
			net, tax, fee, fee_vat = (night[k] for k in ("room_net", "room_tax", "levy_net", "levy_tax"))
		else:
			net = row["rate"]
			tax = night["sold_room_gross"] - net
			fee = net * flt(prop.get("room_levy_percent")) / 100 + flt(prop.get("room_levy_per_night"))
			fee_vat = fee * row["gst_rate"] / 100 if levy_taxable else 0
		room_base += net
		room_tax += tax
		levy += fee
		levy_tax += fee_vat
		row.pop("levy_components", None)
	items = list(snap.get("line_items") or [])
	if not any(li.get("component") == "holiday_package_addons" for li in items):
		addons, vat = _manual_package_addons(res, [n["date"] for n in nights], holiday=True)
		if addons:
			items.append(dict(component="holiday_package_addons", description="Holiday package add-ons",
			                  amount=float(addons), tax_amount=float(vat), nights_applied=len(nights)))
	for component, subtotal, vat in (("accommodation", room_base, room_tax), ("room_levy", levy, levy_tax)):
		item = next((li for li in items if li.get("component") == component), None)
		if item is None:
			if not subtotal and not vat:
				continue
			item = {"component": component, "nights_applied": len(nights)}
			items.append(item)
		item.update(amount=subtotal, tax_amount=vat)
	res.amount_before_tax = _round_currency(sum(flt(li.get("amount")) for li in items), places)
	res.amount_after_tax = _round_currency(
		res.amount_before_tax + sum(flt(li.get("tax_amount")) for li in items), _currency_places(res.property))
	res.tax_amount = _round_currency(res.amount_after_tax - res.amount_before_tax, places)
	room_base_total = sum(r["hand_price"] + flt(r.get("discount_amount")) for r in rows)
	reservation_discount = sum(flt(r.get("discount_amount")) for r in rows)
	voucher = flt(snap.get("voucher_discount"))
	res.discount_amount = voucher + reservation_discount
	snap.update(nightly=nights, line_items=items, room_total=room_base, room_levy=levy,
	            room_base_total=room_base_total, reservation_discount_total=reservation_discount, discount=res.discount_amount,
	            amount_before_tax=res.amount_before_tax, tax_amount=res.tax_amount, amount_after_tax=res.amount_after_tax)
	snap.setdefault("totals", {}).update(subtotal=res.amount_before_tax + res.discount_amount, discount=res.discount_amount,
	                                     tax=res.tax_amount, total=res.amount_after_tax)
	if included:
		snap["tariff_net_total"] = sum(r["rate"] for r in rows)
	res.quote_snapshot = frappe.as_json(snap)


def _rate_override_plan(res, agreed_rate, override_currency: str | None = None, charged_choice=None) -> dict:
	"""Who may set this agreed rate, and what it would do to the bill.
	Leaves res holding the new agreed rate, its discount cleared, for the
	save that follows.

	An agreed rate is OPERA's Fixed Rate: it replaces the desk's discount on
	every night still to come, so the rate entered is what the guest pays
	(_clear_desk_discount). Its cut is each night's whole cut from the
	night's rate-code amount (Reservation.rate_code_amounts) - never from
	the rate an earlier agreed rate left - so a chain of agreed rates is
	judged as one cut. The front desk works within rate_override_limit_pct
	and above the Rate Guardrail floor; past either, a supervisor signs it
	off. An AI agent is held to the front desk's limit whoever it acts for:
	a Revenue Manager's or Hotel Admin's own right to set any rate is theirs
	at the hotel screen, not the agent's."""
	from decimal import Decimal
	from kamra import approval_policy
	from kamra.folio import charged_nights
	from kamra.pricing import (
		billing_room_type,
		booked_levy_inclusive,
		nightly_billing_room_types,
		effective_rate_currency,
		entry_rate,
		night_rate_places,
		property_currency,
		rail_for_day,
		rates_include_tax,
		round_rate_amount,
		saved_contract_tariff,
	)
	raw_rate = flt(agreed_rate)
	if raw_rate <= 0:
		frappe.throw(_("Enter the new nightly rate."))
	from kamra.settings import get_setting
	policy = get_setting(res.property, "charged_night_rate_change")
	if charged_choice not in (None, "", "keep", "post_difference") or (
			charged_choice and policy != "Post the difference today"):
		frappe.throw(_("This property does not permit the selected charged-night adjustment."))
	res.flags.post_rate_difference = policy == "Post the difference today" and charged_choice != "keep"
	if not res.get("auto_price") and policy != "Post the difference today":
		frappe.throw(_("This booking is priced by hand; change its amount instead."))
	home = property_currency(res.property)
	inclusive = rates_include_tax(res.property)
	saved_ct = saved_contract_tariff(res)
	rate_cur = effective_rate_currency(res.property, contract_tariff=saved_ct, rate_plan=res.get("rate_plan"))
	ov_cur = (override_currency or "").strip().upper() or home
	fx_used = None
	fx_date = None
	ov_amount = raw_rate
	if ov_cur != home:
		tariff_inner = (
			saved_ct.get("tariff")
			if isinstance(saved_ct, dict) and isinstance(saved_ct.get("tariff"), dict)
			else None
		)
		if tariff_inner and (tariff_inner.get("currency") or "").strip().upper() == ov_cur and flt(tariff_inner.get("fx_rate")) > 0:
			fx_used = Decimal(str(tariff_inner["fx_rate"]))
			fx_date = tariff_inner.get("fx_date")
		else:
			from kamra.business_date import get_business_date
			from kamra.fixed_rate import posting_terms
			day = res.get("check_in_date") if ov_cur == rate_cur else get_business_date(res.property)
			fx_used, fx_date, _source = posting_terms(res.property, ov_cur, day, home)
		if not fx_used or fx_used <= 0:
			frappe.throw(_("No exchange rate available for {0} to {1}.").format(ov_cur, home))
		ov_dec = round_rate_amount(Decimal(str(raw_rate)), 0, "Nearest", ov_cur)
		ov_amount = float(ov_dec)
		home_agreed = float(round_rate_amount(ov_dec * fx_used, 0, "Nearest", home))
		base_snap = {k: v for k, v in saved_ct.items() if k != "desk_agreed"} if isinstance(saved_ct, dict) else {}
		res.contract_tariff = {
			**base_snap,
			"agreed_override": {
				"currency": ov_cur,
				"amount": ov_amount,
				"basis": "gross" if inclusive else "net",
				"fx_rate": float(fx_used), "fx_date": fx_date,
				"home_amount": home_agreed,
			},
		}
	else:
		home_agreed = raw_rate
		from kamra.business_date import get_business_date
		fx_date = str(get_business_date(res.property))
		base_snap = {k: v for k, v in saved_ct.items() if k != "desk_agreed"} if isinstance(saved_ct, dict) else {}
		res.contract_tariff = {**base_snap, "agreed_override": {"currency": home, "amount": raw_rate,
		                      "basis": "gross" if inclusive else "net",
		                      "home_amount": raw_rate, "fx_rate": 1, "fx_date": fx_date}}
	res.flags.rate_override_currency = ov_cur if fx_used else None
	res.flags.rate_override_amount = ov_amount
	res.flags.rate_override_fx_date = fx_date
	current = _current_nightly(res)
	limit = desk_limit_pct(res.property)
	agent = approval_policy.is_agent_origin() or _noninteractive_rate_call()
	manager = _can_set_rate() and not agent
	cleared = _clear_desk_discount(res)
	res.flags.kamra_repriced_rows = None
	res.flags.preview_rate_lines = []
	posted = charged_nights(res.name)
	included = booked_levy_inclusive(res.quote_snapshot)
	places = night_rate_places(res.property)
	locked = res.get("night_rates") or []
	if not res.get("auto_price") or len(locked) < max(cint(res.nights), 1):
		from kamra.ledger import _round_currency
		snapshot = frappe.parse_json(res.get("quote_snapshot") or "{}") or {}
		booked = {n["date"]: n for n in snapshot.get("nightly") or []}
		prior, previous_net, meals = _room_rate_history(res, snapshot, booked, posted)
		current = _round_currency(sum(prior.values()) / len(prior), places)
	else:
		prior = {str(r.get("stay_date")): flt(entry_rate(r.get("rate"), r.get("gst_rate"), inclusive, places))
		         for r in locked}
		previous_net = {str(r.get("stay_date")): flt(r.get("rate")) for r in locked}
		previous_net.update({day: _posted_desk_price(charge, included_levy=included, inclusive_tax=False)
		                     for day, charge in posted.items()})
	if res.get("auto_price"):
		pv = _reprice_preview(res, agreed_rate=home_agreed)
	else:
		pv = _manual_rate_preview(res, home_agreed, snapshot, booked, posted, prior, meals)
	for night in pv["nights"]:
		if night["date"] in previous_net:
			night["previous_rate"] = previous_net[night["date"]]
	credit = 0
	if res.flags.preview_rate_lines:
		from kamra.folio import rate_adjustment_credit
		credit = rate_adjustment_credit(res, res.flags.preview_rate_lines)
	pv.update(charged_night_policy=policy, expected_modified=str(res.get("modified") or ""),
	          needs_credit_approval=bool(credit), credit_amount=credit)
	if policy == "Post the difference today":
		from kamra.business_date import get_business_date
		pv["business_date"] = str(get_business_date(res.property))
	rows = res.flags.get("kamra_repriced_rows") or res.get("night_rates") or []
	charged = set(posted)
	money_eps = 0.5 * (10 ** -max(places, 2))
	room_types = nightly_billing_room_types(res)
	default_type = billing_room_type(res)
	rails = frappe.get_all(
		"Rate Guardrail", filters={"property": res.property, "disabled": 0,
		                           "room_type": ("in", [default_type, *set(room_types.values()), "", None])},
		fields=["room_type", "floor_price", "days_of_week"])
	zero_codes = {str(r.stay_date) for r in res.get("night_rates") or [] if r.get("rate_code_amount") == 0}
	night_raised = raises_from_zero = False
	cut, increase, floor, override_discount_home = 0.0, 0.0, [], 0.0
	for r in rows:
		day = str(getdate(r.get("stay_date")))
		if day in charged and not res.flags.post_rate_difference:
			continue  # on the folio: it keeps what it holds
		net = flt(entry_rate(r.get("rate"), r.get("gst_rate"), inclusive, places))
		code = flt(r.get("rate_code_amount")) if r.get("rate_code_amount") is not None else net
		old_entry = prior.get(day, code)
		if day not in charged and net > old_entry + money_eps:
			night_raised = True
			if old_entry == 0 or code == 0 or day in zero_codes:
				raises_from_zero = True
			if old_entry > 0:
				increase = max(increase, 100 * (net - old_entry) / old_entry)
		if code > 0:
			increase = max(increase, 100 * (net - code) / code)
			cut = max(cut, 100 * (code - net) / code)
			override_discount_home += max(code - net, 0.0)
		rail = rail_for_day(rails, room_types.get(day, default_type), getdate(day).strftime("%a").lower())
		# the floor is on the price basis the rate card uses
		if rail and flt(rail.floor_price) and net < flt(rail.floor_price) - money_eps:
			floor.append(day)
	cut = round(max(cut, 0.0), 2)
	raise_limit = float(get_setting(res.property, "desk_rate_raise_limit_pct") or 0)
	gate = approval_policy.gate(res.property, "rates", legacy_required=not manager and (cut > limit + 0.005 or bool(floor)),
	                            amount_home=override_discount_home)
	raises = night_raised or home_agreed > current + money_eps
	for line in res.flags.preview_rate_lines:
		if not line.get("requires_rate_reason"):
			continue
		delta = line["amount"]
		if inclusive:
			delta += line.get("gst_amount", delta * line["gst_rate"] / 100)
		if delta > money_eps:
			raises = True
			before = _posted_desk_price(posted[line["night"]], included_levy=included, inclusive_tax=inclusive)
			if before > 0:
				increase = max(increase, 100 * delta / before)
			else:
				raises_from_zero = True
	if raises and current > 0 and res.flags.post_rate_difference:
		increase = max(increase, 100 * (home_agreed - current) / current)
	if raises and not current and not prior:
		raises_from_zero = True
	raise_allowed = (not raises_from_zero and increase <= raise_limit + 0.005) if raise_limit > 0 else not raises
	pv.update(current_nightly=current, agreed_rate=home_agreed,
	          override_currency=ov_cur, override_amount=ov_amount,
	          **({"fx_rate": float(fx_used)} if fx_used else {}),
	          override_discount_total_home=round(override_discount_home, places),
	          reduction_pct=cut, limit_pct=limit, can_set_rate=manager,
	          agent=agent, floor_breach=floor, replaces_discount=bool(cleared),
	          raises=raises,
	          raise_pct=None if raises_from_zero else increase, raise_limit_pct=raise_limit,
	          raise_allowed=manager or (not frappe.flags.get("kamra_agent_origin") and raise_allowed and not (agent and raises)),
	          approval_waived_by_policy=gate.waived, approval_control=gate.control, policy_state=gate.policy_state,
	          needs_supervisor=gate.required)
	# who can sign a desk cut off here: the people verify_supervisor accepts
	# (names only); a manager or an agent never picks one
	from kamra.authz import supervisors_for
	pv["needs_raise_approval"] = not (manager or agent or raise_allowed)
	if pv["needs_raise_approval"]:
		pv["supervisors"] = [s for s in supervisors_for(res.property, roles=RATE_RAISE_ROLES, exclude=frappe.session.user)
		                     if set(RATE_RAISE_ROLES).intersection(frappe.get_roles(s["user"]))]
	else:
		pv["supervisors"] = [] if agent or (manager and not credit) else supervisors_for(
			res.property, exclude=frappe.session.user)
	if pv["needs_raise_approval"] and (credit or gate.required):
		discount_users = {s["user"] for s in supervisors_for(res.property, exclude=frappe.session.user)}
		pv["supervisors"] = [s for s in pv["supervisors"] if s["user"] in discount_users]
	return pv


def _discount_snapshot(doc) -> dict:
	"""The stay's discount for an audit row: the stay's own and each night's
	daily details (base, discount and net on the locked row)."""
	return {
		"discount_type": doc.get("discount_type") or None,
		"discount_value": flt(doc.get("discount_value")),
		"discount_currency": doc.get("discount_currency") or None,
		"discount_reason": doc.get("discount_reason") or None,
		"fixed_rate": cint(doc.get("fixed_rate")),
		"nights": [{"date": str(getdate(r.stay_date)), "base_rate": flt(r.get("base_rate")),
		            "discount_type": r.get("discount_type") or None,
		            "discount_value": flt(r.get("discount_value")),
		            "discount_currency": r.get("discount_currency") or None,
		            "discount_amount": flt(r.get("discount_amount")),
		            "discount_reason": r.get("discount_reason") or None,
		            "rate": flt(r.get("rate")), "rate_code_amount": flt(r.get("rate_code_amount"))}
		           for r in sorted(doc.get("night_rates") or [], key=lambda r: getdate(r.stay_date))],
	}


def _clear_desk_discount(doc) -> dict | None:
	"""OPERA's Fixed Rate: a rate set by hand (set_agreed_rate, a custom-rate
	room move) replaces the desk's discount, so the rate entered is what the
	guest pays. Clears it in memory - the stay's and every night's Daily
	Details, so the re-quote never takes a discount off the agreed rate - and
	marks the save a governed discount change; returns the discount as it
	was (_discount_snapshot), or None when the stay had none. A night already
	on the folio keeps what it was charged (Reservation.hold_charged_nights)."""
	if not doc.has_discount():
		return None
	was = _discount_snapshot(doc)
	doc.discount_type, doc.discount_value, doc.discount_currency, doc.discount_reason = None, 0, None, None
	for r in doc.get("night_rates") or []:
		r.discount_type, r.discount_value, r.discount_currency, r.discount_reason, r.fixed_rate = None, 0, None, None, 0
	doc.flags.kamra_reservation_discount = True
	return was


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def rate_override_preview(reservation: str, agreed_rate: float, override_currency: str | None = None, charged_nights: str | None = None):
	"""What an agreed nightly rate would do to this stay before the desk
	confirms it: the new nightly rates and total, the cut against what the
	guest pays now, the property's limit for the front desk and whether a
	supervisor has to sign it off. Nothing is written."""
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	from kamra.fixed_rate import price_currencies
	preview = _rate_override_plan(res, agreed_rate, override_currency=override_currency, charged_choice=charged_nights)
	preview["price_currencies"] = price_currencies(res.property)
	return preview


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def set_agreed_rate(reservation: str, agreed_rate: float, reason_code: str,
                    reason: str = "", confirm_price: int = 0,
                    pin: str | None = None, supervisor: str | None = None,
                    override_currency: str | None = None, charged_nights: str | None = None,
                    supervisor_user: str | None = None, supervisor_pin: str | None = None,
                    expected_modified: str | None = None, idempotency_key: str | None = None):
	"""Agree a different nightly rate for one stay, in place: the guest keeps
	their room, only this stay's nightly rates change (locked as usual, so
	the folio and check-out bill it). The rate card - room type, season,
	tariff - is never touched. Nights already charged follow the property's
	rate-change policy.

	reason_code is a Rate Change reason (RATE-PROMO, RATE-MGR, ...).
	Revenue Manager / Hotel Admin set any positive rate. The front desk may
	raise within desk_rate_raise_limit_pct, or above it with a distinct Revenue Manager / Hotel Admin PIN,
	and lower it by up to rate_override_limit_pct (Finance settings);
	a bigger cut, or a reason code that requires a supervisor, is signed
	off by a Hotel Admin or Finance user with their PIN (supervisor + pin).
	An AI agent may only apply a cut within the front desk's limit, for a
	signed-in Front Desk / Revenue Manager / Hotel Admin; anything that
	needs a supervisor (and any supervisor + pin it passes) is refused, for
	a manager to approve on the hotel screen.
	Call rate_override_preview first and pass confirm_price=1. Posting a
	charged-night difference also requires the preview's expected_modified or
	a stable idempotency_key for this submission."""
	from copy import deepcopy

	from kamra import approval_policy, fixed_rate
	from kamra.credit import _is_agent
	from kamra.ledger import ensure_default_reason_codes
	from kamra.localization import money_text
	from kamra.pricing import property_currency, saved_contract_tariff
	from kamra.savings import log_action

	supervisor, pin = supervisor or supervisor_user, pin or supervisor_pin
	doc = frappe.get_doc("Reservation", reservation, for_update=True)
	assert_property_access(doc.property)
	if frappe.flags.get("kamra_agent_origin"):
		_refuse_agent_rate(_("An AI agent can't agree a rate on its own."))
	agent = _is_agent() or _noninteractive_rate_call()
	if agent:
		if not set(AGREED_RATE_CALLER_ROLES) & set(frappe.get_roles()):
			_refuse_agent_rate(_("An AI agent can't agree a rate on its own."))
		if (supervisor or "").strip() or (pin or "").strip():
			_refuse_agent_rate(_("An AI agent can't use a supervisor's PIN."))
	# Under the reservation lock, replay the original authorized result even if
	# a later rate change has advanced the revision. The audit never holds a PIN.
	request_key = (idempotency_key or "").strip()
	signature = None
	if request_key:
		from hashlib import sha256

		request_key = sha256(json.dumps([doc.name, request_key]).encode()).hexdigest()
		signature = [frappe.session.user, agent, flt(agreed_rate), (override_currency or "").upper().strip(),
		             charged_nights or "", reason_code, reason or "", supervisor or ""]
		previous = frappe.db.get_value("Agent Action Log", {"rate_request_key": request_key}, "after_snapshot",
		                               for_update=True)
		if previous:
			receipt = json.loads(previous)
			if receipt["request"] != signature:
				frappe.throw(_("Idempotency key already used"))
			return receipt["result"]
	if expected_modified is not None and str(doc.modified) != expected_modified:
		frappe.throw(_("This stay changed. Preview the rate again."), frappe.TimestampMismatchError)
	if doc.status not in ("Confirmed", "Checked In"):
		frappe.throw(_("Only an active reservation can take an agreed rate."))
	ensure_default_reason_codes()
	code = frappe.db.get_value("Reason Code", reason_code or "",
	                           ["category", "requires_supervisor", "disabled"],
	                           as_dict=True)
	categories = agreed_rate_reason_categories(doc.property)
	if code and not code.disabled and code.category in categories:
		why = reason_code
	elif not reason_code and (reason or "").strip() and not (categories and frappe.db.exists(
			"Reason Code", {"category": ["in", categories], "disabled": 0})):
		# the hotel switched every code of those categories off: a written reason
		why, code = reason.strip()[:140], frappe._dict(requires_supervisor=0)
	else:
		frappe.throw(_("Pick a {0} reason code for the agreed rate.").format(
			_categories_text(categories)))
	old_amount = flt(doc.amount_after_tax)
	before = _discount_snapshot(doc)
	# The fixed-rate preview mutates its document. Keep the booked gross and
	# original version for the discount writer and its concurrent-save check.
	discount_candidate = not _can_set_rate() and not doc.fixed_rate and saved_contract_tariff(doc).get("tariff")
	repriced = deepcopy(doc) if discount_candidate else doc
	plan = _rate_override_plan(repriced, agreed_rate, override_currency=override_currency, charged_choice=charged_nights)
	old_nightly = plan["current_nightly"]
	actions = {n["action"] for n in (plan.get("charged_nights") or {}).get("nights", [])}
	adjusting = bool(actions.intersection({"adjust_today", "credited"}))
	if "adjust_today" in actions and (not reason_code or code.category != "Rate Change"):
		frappe.throw(_("Pick a Rate Change reason code for the adjustment."))
	as_discount = bool(discount_candidate and not adjusting and repriced.auto_price and plan["reduction_pct"] > 0
	                   and not plan["raises"] and not plan["raise_pct"])
	if as_discount:
		discount = fixed_rate.plan_stay_discount(doc, plan, reason_code)
		gate = approval_policy.gate(doc.property, "rates", legacy_required=discount["needs_supervisor"],
		                            amount_home=discount["discount_total_home"])
		plan.update(reduction_pct=discount["max_pct"], needs_supervisor=gate.required or discount["comp"],
		            policy_state=gate.policy_state,
		            approval_waived_by_policy=gate.waived and not discount["comp"],
		            override_discount_total_home=discount["discount_total_home"])
	else:
		doc = repriced
	approver = None
	if agent:
		if plan["raises"]:
			_refuse_agent_rate(_("An AI agent can lower a stay's rate, not raise it."))
		if plan["needs_credit_approval"]:
			_refuse_agent_rate(_("Creating guest credit requires a distinct supervisor's PIN."))
		if plan["needs_supervisor"] or code.requires_supervisor:
			if plan["reduction_pct"] <= plan["limit_pct"] + 0.005:
				why_approval = _("A night under the rate floor") if plan["floor_breach"] else _("The reason")
				_refuse_agent_rate(_("{0} needs a manager's sign-off.").format(why_approval))
			_refuse_agent_rate(_("A cut of {0}% is over the front desk's limit of {1}%, "
			                     "or the reason needs a manager.").format(
				f"{plan['reduction_pct']:g}", f"{plan['limit_pct']:g}"))
	elif not plan["can_set_rate"]:
		if not plan["raise_allowed"]:
			from kamra.authz import verify_supervisor
			if not supervisor or not pin:
				frappe.throw(_("KMR-RATE-001: A Revenue Manager / Hotel Admin must approve this raise with their PIN."), frappe.PermissionError)
			if supervisor.strip().casefold() in ("administrator", "guest") or not set(RATE_RAISE_ROLES).intersection(frappe.get_roles(supervisor)):
				frappe.throw(_("This raise requires a Revenue Manager or Hotel Admin."), frappe.PermissionError)
			approver = verify_supervisor(doc.property, supervisor, pin, roles=RATE_RAISE_ROLES, requester=frappe.session.user)
		if plan["needs_supervisor"] or (code.requires_supervisor and not as_discount) or (plan["approval_waived_by_policy"] and pin):
			if not (supervisor or "").strip():
				if plan["floor_breach"] and plan["reduction_pct"] <= plan["limit_pct"] + 0.005:
					frappe.throw(_("{0} is under the rate floor: a Hotel Admin or Finance user "
					               "signs it off with their PIN.").format(", ".join(plan["floor_breach"])),
					             frappe.PermissionError)
				if plan["reduction_pct"] <= plan["limit_pct"] + 0.005:
					frappe.throw(_("{0} needs a manager's sign-off: a Hotel Admin or Finance user signs "
					               "it off with their PIN.").format(_("The reason")), frappe.PermissionError)
				frappe.throw(_("A cut of {0}% is over the front desk's limit of {1}%, "
				               "or the reason needs a manager: a Hotel Admin or Finance "
				               "user signs it off with their PIN.").format(
					f"{plan['reduction_pct']:g}", f"{plan['limit_pct']:g}"),
					frappe.PermissionError)
			approver = _verify_discount_supervisor(
				doc.property, supervisor, pin,
				amount_home=plan.get("override_discount_total_home") or 0,
				requester=frappe.session.user,
			)
	if plan["needs_credit_approval"]:
		if not supervisor or not pin:
			frappe.throw(_("Creating guest credit requires a distinct supervisor's PIN."), frappe.PermissionError)
		approver = _verify_discount_supervisor(doc.property, supervisor, pin, amount_home=plan["credit_amount"],
		                                      requester=frappe.session.user)
		doc.flags.approved_rate_credit = plan["credit_amount"]
	if "adjust_today" in actions and not (expected_modified or request_key):
		frappe.throw(_("Preview the rate or supply an idempotency key before posting a charged-night adjustment."))
	if as_discount:
		_require_price_confirmation(discount, confirm_price)
		doc.flags.kamra_discount_context.update(supervisor_user=supervisor, supervisor_pin=pin)
		from frappe.utils import now_datetime
		from kamra.business_date import get_business_date
		from kamra.folio import charged_nights
		from kamra.pricing import rates_include_tax
		home_cur = property_currency(doc.property)
		ov_cur = plan.get("override_currency") or home_cur
		ov_amt = flt(plan.get("override_amount") or plan["agreed_rate"])
		desk_fx = flt(plan.get("fx_rate")) if ov_cur != home_cur else 1.0
		desk_fx_date = repriced.flags.get("rate_override_fx_date") or str(get_business_date(doc.property))
		charged = set(charged_nights(doc.name))
		pub_rates = [
			flt(r.get("rate_code_amount"))
			for r in (doc.get("night_rates") or [])
			if r.get("stay_date") and str(getdate(r.get("stay_date"))) not in charged
			and flt(r.get("rate_code_amount")) > 0
		]
		if not pub_rates:
			pub_rates = [
				flt(r.get("rate_code_amount"))
				for r in (repriced.flags.get("kamra_repriced_rows") or [])
				if r.get("stay_date") and str(getdate(r.get("stay_date"))) not in charged
				and flt(r.get("rate_code_amount")) > 0
			]
		published_home = (sum(pub_rates) / len(pub_rates)) if pub_rates else flt(old_nightly)
		desk_terms = {
			"currency": ov_cur,
			"amount": ov_amt,
			"basis": "gross" if rates_include_tax(doc.property) else "net",
			"home_amount": flt(plan["agreed_rate"]),
			"published_home": flt(published_home),
			"fx_rate": desk_fx,
			"fx_date": desk_fx_date,
			"fx_source": None,
			"reason_code": reason_code,
			"note": reason or "",
			"set_by": frappe.session.user,
			"set_at": str(now_datetime()),
		}
		doc.flags.kamra_desk_agreed_update = {"terms": desk_terms}
	else:
		_require_price_confirmation(plan, confirm_price)
		doc.flags.kamra_agreed_rate_override = True
		doc.fixed_rate = 1
		from kamra.business_date import get_business_date
		from kamra.pricing import rates_include_tax
		home_cur = property_currency(doc.property)
		ov_cur = plan.get("override_currency") or home_cur
		ov_amt = flt(plan.get("override_amount") or plan["agreed_rate"])
		fixed_rate.stamp_agreed_fields(doc, {
			"currency": ov_cur,
			"amount": ov_amt,
			"basis": "gross" if rates_include_tax(doc.property) else "net",
			"fx_rate": flt(plan.get("fx_rate")) if ov_cur != home_cur else 1.0,
			"fx_date": doc.flags.get("rate_override_fx_date") or str(get_business_date(doc.property)),
		})
		fixed_rate.set_authority(doc, "set_agreed_rate", plan["reduction_pct"], plan["raise_pct"],
		                         plan["limit_pct"], plan["raise_limit_pct"], approver, reason_code)
	# the role and limit checks above are the permission; Revenue Manager
	# has no write DocPerm on Reservation
	if adjusting:
		doc.flags.rate_adjustment_audit = f"{reason_code} · {approver or frappe.session.user}"
	atomic = nullcontext()
	if adjusting or request_key:
		from kamra.folio import payment_savepoint
		atomic = payment_savepoint()
	with atomic:
		with act_as(approver) if plan["needs_raise_approval"] and approver else nullcontext():
			doc.save(ignore_permissions=True)
		approver = approver or (doc.flags.get("kamra_discount_governance") or {}).get("approver")
		if as_discount:
			_log_discount(doc, doc.flags.kamra_discount_governance, before, note_text=reason)
		home_cur = property_currency(doc.property)
		ov_cur = plan.get("override_currency") or home_cur
		ov_amt = flt(plan.get("override_amount") or plan["agreed_rate"])
		if ov_cur != home_cur:
			new_rate_label = f"{money_text(doc.property, ov_amt, currency=ov_cur)} ({money_text(doc.property, plan['agreed_rate'])})"
		else:
			new_rate_label = f"{flt(plan['agreed_rate']):,.2f}"
		note = (f"{why}: {old_nightly:,.2f} → {new_rate_label} a night"
		        f" · total {old_amount:,.2f} → {flt(doc.amount_after_tax):,.2f}")
		if (reason or "").strip() and why != reason.strip()[:140]:
			note += f" · {reason.strip()[:140]}"
		if plan.get("replaces_discount"):
			note += " · replaces the stay's discount"
		result = {
			"ok": True, "applied_as": "discount" if as_discount else "fixed_rate",
			"reservation": doc.name, "room": doc.room, "agreed_rate": flt(doc.agreed_rate),
			"override_currency": ov_cur, "override_amount": ov_amt,
			**({"fx_rate": plan["fx_rate"]} if plan.get("fx_rate") else {}),
			"nights": [{"date": str(r.stay_date), "rate": flt(r.rate)} for r in doc.night_rates],
			"amount_after_tax": flt(doc.amount_after_tax), "approver": approver,
		}
		log_action("rate_override", "Reservation", doc.name, doc.property,
		           rationale=note, approver=approver, strict=bool(request_key or adjusting or plan["needs_raise_approval"]),
		           rate_request_key=request_key or None,
		           before_snapshot={**before, "nightly": old_nightly, "amount_after_tax": old_amount},
		           after_snapshot={**_discount_snapshot(doc), "reason_code": reason_code, "agreed_rate": flt(doc.agreed_rate),
		                           "override_currency": ov_cur, "override_amount": ov_amt,
		                           "amount_after_tax": flt(doc.amount_after_tax),
		                           **({"request": signature, "result": result} if request_key else {})})
		if plan["approval_waived_by_policy"]:
			gate = approval_policy.Gate("rates", False, True, plan["policy_state"], "policy_off")
			approval_policy.record_waiver(gate, property=doc.property, action="rate_override",
				reference_doctype="Reservation", reference_name=doc.name, reason_code=why, reason=reason,
				amount=plan["override_discount_total_home"], currency=home_cur, before=before, after=_discount_snapshot(doc))
		return result


# --- reservation and walk-in discounts --------------------------------------
# OPERA Cloud Reservation Discounts (Rate Code "Discount" flag, Look to Book,
# Walk-In, Stay Details, Daily Details) and SAP S/4HANA's manual discount
# condition: a percentage OR an amount off each night's room rate, gross and
# net kept apart, a mandatory reason, the desk's limit and a supervisor's
# sign-off above it. One set of rules, discount_governance, for every place a
# discount is given; Reservation.validate runs it on the nights it locks.

def discount_reason_categories(property: str) -> list[str]:
	"""The Reason Code categories a discount takes (RATE-PROMO, ADJ-RATE, ...):
	the property's discount_reason_categories setting (OPERA's discount
	reasons, SAP's order reasons for the purpose). The codes themselves are
	the Reason Code records."""
	from kamra.settings import list_setting
	return list_setting(property, "discount_reason_categories")


def agreed_rate_reason_categories(property: str) -> list[str]:
	"""The Reason Code categories an agreed rate takes: the property's
	agreed_rate_reason_categories setting."""
	from kamra.settings import list_setting
	return list_setting(property, "agreed_rate_reason_categories")


def _categories_text(categories: list[str]) -> str:
	return " or ".join(_(c) for c in categories)


def desk_limit_pct(property: str) -> float:
	"""The cut the person asking may give at the desk, in % (OPERA's
	authorizer levels, SAP's condition limits by responsibility): the
	highest of their roles' limits in rate_override_limits_by_role, else the
	property's rate_override_limit_pct. An AI agent takes its own role's
	line (AGENT_ROLE) whoever it acts for, and with none the lowest limit
	the property sets, so it never gives more than anyone at the desk.
	Revenue Managers and Hotel Admins are not held to it (_can_set_rate)."""
	from kamra.approval_policy import is_agent_origin
	from kamra.install import AGENT_ROLE
	from kamra.settings import get_setting
	base = flt(get_setting(property, "rate_override_limit_pct"))
	tiers = {}
	for line in str(get_setting(property, "rate_override_limits_by_role") or "").splitlines():
		role, sep, pct = line.rpartition(":")
		try:
			value = float(pct) if sep and role.strip() else None
		except ValueError:
			value = None
		# nan or inf is no limit at all (nan compares False with every cut)
		if value is not None and math.isfinite(value):
			key = AGENT_ROLE if role.strip().casefold() == "ai assistant" else role.strip()
			tiers[key] = min(max(value, 0.0), 100.0)
	if not tiers:
		return base
	if is_agent_origin():
		return tiers.get(AGENT_ROLE, min(base, *tiers.values()))
	mine = [pct for role, pct in tiers.items() if role in set(frappe.get_roles())]
	return max(mine) if mine else base


def discount_reasons(property: str) -> list[dict]:
	"""The active reason codes a reservation discount can be given with."""
	from kamra.ledger import ensure_default_reason_codes
	ensure_default_reason_codes()
	categories = discount_reason_categories(property)
	if not categories:
		return []
	return frappe.get_all(
		"Reason Code",
		filters={"disabled": 0, "category": ["in", categories]},
		fields=["name", "code", "description", "category", "requires_supervisor"],
		order_by="category asc, code asc")


def discount_options(property: str) -> dict:
	"""What a booking screen needs to offer a discount: whether this user
	may give one, the front desk's limit and the reasons to pick from."""
	# who may call the discount action (its declared roles, require_roles)
	allowed = getattr(set_reservation_discount, "_kamra_roles", None) or ()
	return {
		"can_discount": bool(set(allowed) & set(frappe.get_roles())),
		# this person's own limit (desk_limit_pct)
		"rate_override_limit_pct": desk_limit_pct(property),
		"discount_reasons": discount_reasons(property),
	}


def _discount_reason(reason_code, property: str, *, seed_defaults: bool = True) -> frappe._dict:
	"""The discount's reason code, or a refusal: it must be an active code of
	a category the property's discounts take (SAP's mandatory order reason)."""
	from kamra.ledger import ensure_default_reason_codes
	if seed_defaults:
		ensure_default_reason_codes()
	code = None
	if isinstance(reason_code, str) and reason_code.strip():
		code = frappe.db.get_value(
			"Reason Code", reason_code.strip(),
			["name", "category", "requires_supervisor", "disabled"], as_dict=True)
	categories = discount_reason_categories(property)
	if not code or code.disabled or code.category not in categories:
		frappe.throw(_("Pick a {0} reason code for the discount.").format(_categories_text(categories)),
		             title=_("Discount reason"))
	return code


def rate_plan_discount_eligible(rate_plan, *, require=False):
	flag = frappe.db.get_value("Rate Plan", rate_plan, "discount_eligible") if rate_plan else None
	eligible = flag is None or bool(cint(flag))
	if require and not eligible:
		frappe.throw(_("The rate plan {0} can't be discounted at the desk. A Revenue Manager "
		               "or Hotel Admin can fix the rate instead.").format(
			frappe.db.get_value("Rate Plan", rate_plan, "rate_plan_name") or rate_plan),
			title=_("Discount"))
	return eligible


def discount_governance(property: str, room_type: str | None, rate_plan: str | None,
                        nightly: list[dict], *, reason_code: str | None = None,
                        fixed_rate=0, check: bool = False,
                        supervisor_user: str | None = None,
                        supervisor_pin: str | None = None,
                        fixed_held: bool = False, group_plan_only: bool = False,
                        capability_only: bool = False, correction_requires_pin: bool = True,
                        desk_agreed_extension: dict | None = None):
	"""The rules for a reservation or walk-in discount, on the nights it
	prices ({date, base_rate, discount_amount, rate, gst_rate} - a quote's
	nights or a booking's locked rows).

	- Each discounted night carries an active Rate Change or Adjust reason
	  (the night's own, else the stay's).
	- A rate plan marked not discountable (discount_eligible 0) takes none,
	  unless a Revenue Manager / Hotel Admin fixes the rate (fixed_rate).
	- The front desk may cut each night by up to rate_override_limit_pct; a
	  deeper cut, a night under its rate guardrail floor or a reason code
	  that requires a supervisor is signed off by a Hotel Admin or Finance
	  user with their PIN, never the person asking. A Revenue Manager /
	  Hotel Admin gives any cut short of a full comp.
	- A full comp (a night at zero) is always signed off by another
	  supervisor with their PIN - whoever gives it, a Hotel Admin or
	  System Manager included (separation of duties: nobody approves their
	  own comp).
	- An AI agent is held to the front desk's limit whoever it acts for, and
	  never uses a supervisor's PIN.

	A night is discounted when its discount was entered (a type and a value
	above zero), and every % is read on the basis the desk entered it -
	gross where the property's rates include tax - so a cut that drops the
	night into a lower tax slab is judged as the cut it is.

	fixed_held: the stay already holds a manager's fixed-rate override
	(a re-price of a booked stay is judged with it, not asked for it again).

	check=False is the preview (get_quote, discount_preview): nothing is
	refused and no PIN is checked. check=True enforces it and returns the
	approver."""
	from kamra.authz import supervisors_for, verify_supervisor
	from kamra import approval_policy
	from kamra.pricing import entry_rate, night_rate_places, rail_for_day, rates_include_tax

	inclusive = rates_include_tax(property)
	places = night_rate_places(property)

	def entry(n) -> float:
		# what the desk sees for the night after the discount
		return flt(entry_rate(n.get("rate"), n.get("gst_rate"), inclusive, places))

	discounted = [n for n in nightly if n.get("discount_type") and flt(n.get("discount_value")) > 0]
	base_total = sum(entry(n) + flt(n.get("discount_amount")) for n in nightly)
	discount_total = sum(flt(n.get("discount_amount")) for n in nightly)

	def cut(n) -> float:
		# the discount's share of the night's base (in contract currency when
		# the discount was entered in contract currency), or - under an agreed
		# rate that overrides the rate code - the whole cut from the night's
		# rate-code amount, whichever is deeper
		c_base = flt(n.get("contract_base_rate"))
		c_disc = flt(n.get("contract_discount_amount"))
		if (
			c_base > 0
			and c_disc > 0
			and n.get("discount_currency")
			and n.get("discount_currency") == n.get("contract_currency")
		):
			share = 100 * c_disc / c_base
		else:
			base = entry(n) + flt(n.get("discount_amount"))
			share = 100 * flt(n.get("discount_amount")) / base if base else 0.0
		code = flt(n.get("rate_code_amount"))
		return max(share, 100 * (code - entry(n)) / code if code else 0.0)

	max_pct = max((cut(n) for n in discounted), default=0.0)
	comp = any(flt(n.get("rate")) <= 0 for n in discounted)
	floor_breach = []
	if discounted:
		types = {n.get("room_type") or room_type for n in discounted}
		rails = frappe.get_all(
			"Rate Guardrail", filters={"property": property, "disabled": 0,
			                           "room_type": ("in", [*types, "", None])},
			fields=["room_type", "floor_price", "days_of_week"])
		for n in discounted:
			rail = rail_for_day(rails, n.get("room_type") or room_type, getdate(n["date"]).strftime("%a").lower())
			# the floor is on the price basis the rate card uses
			if rail and flt(rail.floor_price) and entry(n) < flt(rail.floor_price) - 0.5 * (10 ** -max(places, 2)):
				floor_breach.append(str(n["date"]))
	limit = desk_limit_pct(property)
	agent = approval_policy.is_agent_origin()
	manager = _can_set_rate() and not agent
	fixed = bool(cint(fixed_rate)) or any(
		cint((n.get("night_discount") or {}).get("fixed_rate")) for n in discounted)
	codes, reason_ok = {}, True
	for n in discounted:
		why = n.get("discount_reason") or reason_code
		if why in codes:
			continue
		try:
			codes[why] = _discount_reason(why, property, seed_defaults=not capability_only)
		except frappe.ValidationError:
			if check:
				raise
			reason_ok = False
	reason_sup = any(cint(c.requires_supervisor) for c in codes.values())
	desk_needs = max_pct > limit + 0.005 or bool(floor_breach) or reason_sup
	amount_home = round(sum(max(flt(n.get("discount_amount")), flt(n.get("rate_code_amount")) - entry(n))
	                        for n in discounted), places)
	controls = {}
	if comp:
		controls["comps"] = True
	remaining = [n for n in discounted if flt(n.get("rate")) > 0]
	if not comp or (not manager and any(
		cut(n) > limit + 0.005 or str(n["date"]) in floor_breach
		or cint((codes.get(n.get("discount_reason") or reason_code) or {}).get("requires_supervisor"))
		for n in remaining
	)):
		controls["rates"] = bool(discounted and not manager and desk_needs)
	requires_eligible_plan = bool(discounted) and not (fixed or fixed_held)
	eligible = rate_plan_discount_eligible(rate_plan, require=check and requires_eligible_plan)
	fixed_rate_denied = bool(discounted) and fixed and not (manager or fixed_held)
	out = {
		"base_total": round(base_total, places), "discount_total": round(discount_total, places),
		"discount_total_home": round(discount_total, places),
		"net_total": round(base_total - discount_total, places),
		"effective_pct": round(100 * discount_total / base_total, 2) if base_total else 0.0,
		"max_pct": round(max_pct, 2), "limit_pct": limit,
		"can_set_rate": manager, "agent": agent,
		"eligible": eligible, "fixed_rate": int(fixed), "comp": comp,
		"floor_breach": floor_breach, "reason_requires_supervisor": reason_sup,
		"reason_ok": reason_ok,
		"approver": None,
	}
	if check and discounted and agent:
		if not set(AGREED_RATE_CALLER_ROLES) & set(frappe.get_roles()):
			_refuse_agent_rate(_("An AI agent can't give a discount on its own."))
		if (supervisor_user or "").strip() or (supervisor_pin or "").strip():
			_refuse_agent_rate(_("An AI agent can't use a supervisor's PIN."))
	if check and fixed_rate_denied:
		if agent:
			_refuse_agent_rate(_("An AI agent can't fix a rate."))
		frappe.throw(_("Only a Revenue Manager or Hotel Admin can fix a rate to discount it."),
		             frappe.PermissionError)
	why = (_("A night at no charge") if comp
	       else _("A cut of {0}% is over the front desk's limit of {1}%").format(
		f"{round(max_pct, 2):g}", f"{limit:g}") if max_pct > limit + 0.005 and not manager
	       else _("A night under the rate floor") if floor_breach
	       else _("The reason"))
	extension_refusal_code = None
	extension_refusal_message = None
	if desk_agreed_extension and discounted and not manager and not comp and max_pct > limit + 0.005:
		from kamra.fixed_rate import format_extension_limit_refusal
		over_nights = [(cut(n), str(n["date"])) for n in discounted if cut(n) > limit + 0.005]
		if over_nights:
			worst_cut, worst_date = max(over_nights, key=lambda item: (round(item[0], 6), item[1]))
			# Tie-break earliest date when cuts are equal
			worst_date = min(d_str for c_val, d_str in over_nights if round(c_val, 6) == round(worst_cut, 6))
			extension_refusal_code = "KMR-RATE-004"
			extension_refusal_message = format_extension_limit_refusal(
				date=worst_date,
				currency=desk_agreed_extension.get("currency") or "",
				amount=desk_agreed_extension.get("amount") or 0,
				cut_pct=worst_cut,
				limit_pct=limit,
			)
	if group_plan_only:
		# The group owns a savepoint. Keep the actual insert's facts for its
		# single decision after every room has finished pricing.
		out.update(controls=controls, amount_home=amount_home, signoff_reason=why,
		           reason_code=", ".join(codes), dates=", ".join(str(n["date"]) for n in discounted))
		return out
	gates = [approval_policy.gate(property, control, legacy_required=required, amount_home=amount_home)
	         for control, required in controls.items()]
	g = next((decision for decision in gates if decision.required), gates[0])
	needs_supervisor = g.required
	out.update(needs_supervisor=needs_supervisor, approval_waived_by_policy=g.waived,
	           approval_control=g.control, policy_state=g.policy_state,
	           supervisors=supervisors_for(property, exclude=frappe.session.user)
	           if needs_supervisor and not agent and not capability_only else [])
	if needs_supervisor and extension_refusal_code:
		out["refusal_code"] = extension_refusal_code
		out["refusal_message"] = extension_refusal_message
	if capability_only:
		# A waived discount still checks a separate approver if the correction
		# supplies the caller's PIN.
		out["can_self_approve"] = (
			not agent and reason_ok and (eligible or not requires_eligible_plan)
			and not fixed_rate_denied and not needs_supervisor and not (g.waived and correction_requires_pin)
		)
	if not check or not discounted:
		return out
	if not needs_supervisor:
		if g.waived and (supervisor_user or supervisor_pin):
			out["approver"] = _verify_discount_supervisor(property, supervisor_user, supervisor_pin,
				amount_home=round(discount_total, places), requester=frappe.session.user)
			out.update(approval_waived_by_policy=False, policy_state=None)
		elif g.waived:
			# Reservation.validate precedes insertion. Its on_update hook consumes these once
			# the reservation can serve as the immutable log's dynamic link.
			out["_pending_waivers"] = [
				(decision, dict(reason_code=", ".join(codes), amount=amount_home,
				                reason=", ".join(str(n["date"]) for n in discounted)))
				for decision in gates if decision.waived
			]
		return out
	if agent:
		_refuse_agent_rate(extension_refusal_message or _("{0} needs a manager's sign-off.").format(why))
	if not (supervisor_user or "").strip() or (extension_refusal_message and not (supervisor_pin or "").strip()):
		if extension_refusal_message:
			frappe.throw(extension_refusal_message, frappe.PermissionError)
		frappe.throw(_("{0} needs a manager's sign-off: a Hotel Admin or Finance user signs "
		               "it off with their PIN.").format(why), frappe.PermissionError)
	out["approver"] = _verify_discount_supervisor(
		property, supervisor_user, supervisor_pin,
		amount_home=round(discount_total, places),
		requester=frappe.session.user,
	)
	return out


def comp_rate_governance(property: str, rate_plan: str | None, *, check: bool = False,
                         supervisor_user: str | None = None,
                         supervisor_pin: str | None = None, booked_category: str | None = None,
                         staff_beneficiary: str | None = None, reservation=None) -> dict:
	"""A rate plan whose category needs a sign-off (Rate Plan.rate_category
	and the property's rate_categories: OPERA's Complimentary and House Use
	by default) is signed off by another supervisor with their PIN whoever
	books it, as a full comp is (discount_governance): OPERA's comp
	authorizer. The approvers are the roles in rate_category_approvers.
	Nobody signs off their own (verify_supervisor), nor a booking on a plan
	whose category they set (Rate Plan.rate_category_set_by: maker-checker
	against the configuration change too), and an AI agent can't book one or
	use a PIN.

	check=False is the preview (get_quote, amend_stay_preview): nothing is
	refused and no PIN is checked. check=True enforces it and returns the
	approver (Reservation.govern_rate_category).
	{rate_category, needs_supervisor, agent, supervisors, approver}"""
	from kamra.authz import supervisors_for, verify_supervisor
	from kamra import approval_policy
	from kamra.room_statistics import category_rules, rate_category
	rules = category_rules(property)
	category = booked_category or rate_category(property, rate_plan)
	staff = category in rules.require_employee_beneficiary
	roles = ("Hotel Admin", "Finance") if staff else rules.approvers
	legacy = category in rules.sign_off
	agent = approval_policy.is_agent_origin()
	# Employee benefits retain their independent maker/checker rule.
	if legacy or staff or category in ("Complimentary", "House Use"):
		g = approval_policy.gate_existing(property, "rate_category", setting_on=legacy or staff, waive_when_off=True)
	else:
		g = approval_policy.Gate("rate_category", False, False, None, "not_needed")
	needs = g.required
	# the booker, and whoever set the plan's category
	makers = [frappe.session.user,
	          frappe.db.get_value("Rate Plan", rate_plan, "rate_category_set_by")
	          if rate_plan and (needs or g.waived) else None]
	if staff and staff_beneficiary:
		from kamra.staff_benefits import employee
		makers.append(employee(staff_beneficiary).user_id)
	out = {"approval_waived_by_policy": g.waived, "policy_state": g.policy_state, "approval_control": g.control,
	       "require_employee_beneficiary": staff, "rate_category": category, "needs_supervisor": needs, "agent": agent,
	       # who can sign it off here (names only); nobody signs their own
	       "supervisors": supervisors_for(property, roles=roles, exclude=makers)
	       if needs and not agent else [],
	       "approver": None}
	if not check:
		return out
	if not (needs or (g.waived and (supervisor_user or supervisor_pin))):
		if g.waived:
			if reservation is not None:
				reservation.flags.kamra_comp_waiver = g
			else:
				approval_policy.record_waiver(g, property=property, action="comp_rate_sign_off",
					reference_doctype="Rate Plan", reference_name=rate_plan, reason_code=category, reason=rate_plan)
		return out
	why = _("A {0} rate plan").format(_(category))
	if agent:
		_refuse_agent_rate(_("{0} needs a manager's sign-off.").format(why))
	if not (supervisor_user or "").strip():
		frappe.throw(_("{0} needs a manager's sign-off: a {1} user signs it off with their "
		               "PIN.").format(why, _(" or ").join(_(r) for r in roles)),
		             frappe.PermissionError)
	if staff:
		from kamra.staff_benefits import require_staff_supervisor
		require_staff_supervisor(supervisor_user)
	out["approver"] = verify_supervisor(property, supervisor_user, supervisor_pin,
	                                    roles=roles, requester=makers)
	out.update(approval_waived_by_policy=False, policy_state=None)
	return out


def _restriction_sign_off(doc, user, pin, reason, violations):
	if reason:
		doc.flags.kamra_restriction_override = {"user": user, "pin": pin, "reason": reason, "violations": violations}


def _comp_sign_off(doc, comp_supervisor_user=None, comp_supervisor_pin=None) -> None:
	"""A comp or house-use plan's own sign-off, when the discount's
	(_discount_sign_off) is by a manager who can't approve the comp
	(Reservation.govern_rate_category)."""
	if (comp_supervisor_user or "").strip() or (comp_supervisor_pin or "").strip():
		doc.flags.kamra_comp_supervisor = {"user": comp_supervisor_user, "pin": comp_supervisor_pin}


def _night_rows_as_nights(rows, doc) -> list[dict]:
	"""A booking's night rows in the shape discount_governance reads: each
	night's own Daily Details discount, else the stay's (doc's)."""
	from kamra.pricing import billing_room_type, nightly_billing_room_types
	room_types = nightly_billing_room_types(doc)
	default_type = billing_room_type(doc)
	stay = (
		doc.get("discount_type") or None,
		flt(doc.get("discount_value")),
		doc.get("discount_currency") or None,
	)
	out = []
	for r in rows:
		# a dict from quote_night_rows or a saved row: both read with .get
		get = r.get
		kind, value, cur = (
			(get("discount_type"), flt(get("discount_value")), get("discount_currency") or None)
			if get("discount_type")
			else stay
		)
		day = str(getdate(get("stay_date")))
		item = {"date": day, "room_type": room_types.get(day, default_type), "rate": flt(get("rate")),
		        "base_rate": flt(get("base_rate")) or flt(get("rate")),
		        "discount_amount": flt(get("discount_amount")),
		        "discount_type": kind, "discount_value": value,
		        "discount_currency": cur,
		        "gst_rate": flt(get("gst_rate")),
		        "rate_code_amount": flt(get("rate_code_amount")),
		        "discount_reason": get("discount_reason") or None,
		        "night_discount": {"fixed_rate": cint(get("fixed_rate"))}}
		if get("contract_currency"):
			item["contract_currency"] = get("contract_currency")
			item["contract_base_rate"] = flt(get("contract_base_rate"))
			item["contract_discount_amount"] = flt(get("contract_discount_amount"))
			item["contract_rate"] = flt(get("contract_rate"))
		out.append(item)
	return out


def govern_reservation_discount(doc) -> None:
	"""Reservation.validate's call, after the nights are priced: the rules
	on the nights this save locks, for the discount a governed action put on
	the booking (flags.kamra_discount_context). The outcome (approver,
	effective %) waits in flags.kamra_discount_governance for the log."""
	ctx = doc.flags.get("kamra_discount_context")
	if not isinstance(ctx, dict):
		return
	# a night already on the folio keeps what it holds; its rules were
	# settled when it was given, so only the nights still to come are judged
	charged = set(ctx.get("charged") or ())
	judged_dates = set(ctx.get("judged_dates") or ())
	nights = [
		n for n in _night_rows_as_nights(doc.night_rates, doc)
		if n["date"] not in charged and (not judged_dates or n["date"] in judged_dates)
	]
	doc.flags.kamra_discount_governance = discount_governance(
		doc.property, doc.room_type, doc.rate_plan, nights,
		reason_code=doc.get("discount_reason") or ctx.get("reason_code"),
		fixed_rate=ctx.get("fixed_rate"), check=True,
		supervisor_user=ctx.get("supervisor_user"), supervisor_pin=ctx.get("supervisor_pin"),
		group_plan_only=ctx.get("group_plan_only", False),
		desk_agreed_extension=ctx.get("desk_agreed_extension"))


def _repriced_nights(doc, rows, dates) -> list[dict]:
	"""The re-priced nights the discount rules judge: those in `dates`,
	nights already on the folio left out."""
	from kamra.folio import charged_nights
	charged = set(charged_nights(doc.name))
	dates = set(dates)
	return [n for n in _night_rows_as_nights(rows, doc)
	        if n["date"] in dates and n["date"] not in charged]


def govern_repriced_discount(doc, dates) -> None:
	"""Reservation.validate's call when a save re-priced a discounted stay
	(a new rate plan, room type, party or dates): the discount rules on the
	nights that changed, with the stay's own reason and any manager's
	fixed-rate override it already holds. A supervisor signs it off with
	flags.kamra_discount_supervisor ({user, pin}: amend_stay,
	move_reservation, correct_charged_nights); nights already on the folio
	are not judged again."""
	nights = _repriced_nights(doc, doc.night_rates, dates)
	if not nights:
		return
	sign = doc.flags.get("kamra_discount_supervisor") or {}
	doc.flags.kamra_discount_governance = discount_governance(
		doc.property, doc.room_type, doc.rate_plan, nights,
		reason_code=doc.get("discount_reason"), check=True,
		fixed_held=doc.holds_manager_fixed_rate(),
		supervisor_user=sign.get("user"), supervisor_pin=sign.get("pin"))


def _repriced_governance(res) -> dict:
	"""What the discount rules say about a re-price a preview just priced
	(_reprice_preview, res holding the changes in memory): the same nights,
	reasons and fixed-rate override the save judges
	(Reservation.judged_nights), with who can sign it off. Never checks a
	PIN. {discount_governance, needs_supervisor, supervisors}."""
	out = {"discount_governance": None, "needs_supervisor": False, "supervisors": []}
	rows = res.flags.get("kamra_repriced_rows")
	if not rows or not res.has_discount() or res.flags.get("kamra_room_pinned"):
		return out
	ctx = res.flags.get("kamra_discount_context") if isinstance(res.flags.get("kamra_discount_context"), dict) else None
	if ctx and ctx.get("desk_agreed_extension"):
		judged_dates = set(ctx.get("judged_dates") or ())
		nights = _repriced_nights(res, rows, judged_dates) if judged_dates else []
		if not nights:
			return out
		gov = discount_governance(
			res.property, res.room_type, res.rate_plan, nights,
			reason_code=res.get("discount_reason") or ctx.get("reason_code"),
			fixed_held=res.holds_manager_fixed_rate(),
			desk_agreed_extension=ctx["desk_agreed_extension"],
		)
		return {"discount_governance": gov, "needs_supervisor": bool(gov["needs_supervisor"]),
		        "supervisors": gov["supervisors"]}
	saved = res.stored()
	nights = _repriced_nights(res, rows, res.judged_nights(saved, rows)) if saved else []
	if not nights:
		return out
	gov = discount_governance(res.property, res.room_type, res.rate_plan, nights,
	                          reason_code=res.get("discount_reason"),
	                          fixed_held=res.holds_manager_fixed_rate())
	return {"discount_governance": gov, "needs_supervisor": bool(gov["needs_supervisor"]),
	        "supervisors": gov["supervisors"]}


def _discount_sign_off(doc, supervisor_user=None, supervisor_pin=None) -> None:
	"""A supervisor's sign-off handed to the save that re-prices a
	discounted stay (Reservation.regovern_repriced_discount)."""
	if (supervisor_user or "").strip() or (supervisor_pin or "").strip():
		doc.flags.kamra_discount_supervisor = {"user": supervisor_user, "pin": supervisor_pin}


def _set_discount_inputs(doc, disc: dict, reason_code, fixed_rate, *,
                         charged=frozenset(), supervisor_user=None, supervisor_pin=None, group_plan_only=False) -> None:
	"""Put a discount the desk asked for on the booking, for the save that
	prices and governs it: the stay's own fields, each Daily Details night on
	its row (a night not listed follows the stay's discount) and the flags
	that tell Reservation.validate this is a governed action. Nights already
	on the folio keep what they had."""
	stay = (disc or {}).get("stay")
	stay_cur = (disc or {}).get("stay_currency")
	nights = (disc or {}).get("nights") or {}
	doc.discount_type = stay[0] if stay else None
	doc.discount_value = float(stay[1]) if stay else 0
	doc.discount_currency = stay_cur if stay else None
	doc.discount_reason = (reason_code or "").strip() or None if disc else None
	if cint(fixed_rate):
		doc.fixed_rate = 1
	if (doc.is_new() or not doc.get("name")) and not doc.get("night_rates"):
		# a booking being made: its Daily Details ride on flags and the
		# insert carries no night rows until Reservation.validate locks them
		# (a Before Validate writer - hospitality-tariffs' tariff resolver -
		# refuses a new booking that already has night rows: HSP-TARIFF-007)
		doc.flags.kamra_initial_night_discounts = [
			{"date": day, "discount_type": own["type"] or "Percent",
			 "discount_value": float(own["value"]),
			 "discount_currency": own.get("currency"),
			 "discount_reason": own["reason"] or doc.discount_reason,
			 "fixed_rate": cint(own["fixed_rate"])}
			for day, own in sorted(nights.items())]
		nights = {}
	rows = {str(getdate(r.stay_date)): r for r in doc.get("night_rates") or []}
	for day in nights:
		if day not in rows:
			rows[day] = doc.append("night_rates", {"stay_date": day})
	for day, row in rows.items():
		if day in charged:
			continue
		own = nights.get(day)
		# a night listed with no discount is that night out of the stay's
		row.discount_type = (own["type"] or "Percent") if own else None
		row.discount_value = float(own["value"]) if own else 0
		row.discount_currency = own.get("currency") if own else None
		row.discount_reason = (own["reason"] or doc.discount_reason) if own else None
		row.fixed_rate = cint(own["fixed_rate"]) if own else 0
	doc.flags.kamra_reservation_discount = True
	doc.flags.kamra_discount_context = {
		"reason_code": doc.discount_reason, "fixed_rate": cint(fixed_rate),
		"supervisor_user": supervisor_user, "supervisor_pin": supervisor_pin,
		"charged": sorted(charged), "group_plan_only": group_plan_only}


def _log_discount(doc, gov: dict | None, before: dict | None = None,
                  channel: str | None = None, note_text: str | None = None, *, strict=False) -> None:
	"""The hotel's audit trail for a discount: who gave it, why, what it
	took off and who signed it off, each night's daily details before and
	after (OPERA's Changes Log, SAP's pricing change document) and the
	desk's optional note."""
	from kamra.localization import money_text
	from kamra.savings import log_action
	if not gov:
		return
	disc_cur = doc.get("discount_currency") or None
	what = (f"{doc.discount_value:g}% off" if doc.get("discount_type") == "Percent"
	        else f"{money_text(doc.property, doc.discount_value, currency=disc_cur)} off a night" if doc.get("discount_type")
	        else "Daily Details discount" if gov.get("discount_total") else "discount removed")
	note = (f"{doc.get('discount_reason') or 'no reason'}: {what} · base "
	        f"{money_text(doc.property, gov['base_total'])} less {money_text(doc.property, gov['discount_total'])} = "
	        f"{money_text(doc.property, gov['net_total'])} ({gov['effective_pct']:g}% effective)")
	if doc.get("fixed_rate"):
		note += " · fixed rate"
	if (note_text or "").strip():
		note += f" · {note_text.strip()[:140]}"
	log_action("reservation_discount", "Reservation", doc.name, doc.property,
	           rationale=note, approver=gov.get("approver"), strict=strict,
	           before_snapshot=before,
	           after_snapshot={**_discount_snapshot(doc),
	                           "discount_total": gov["discount_total"],
	                           "amount_after_tax": flt(doc.amount_after_tax)},
	           **({"channel": channel} if channel else {}))


def _discount_plan(doc, discount_type=None, discount_value=0, reason_code=None,
                   night_discounts=None, fixed_rate=0, discount_currency=None) -> dict:
	"""Put the discount on doc in memory and say what saving it would do:
	each night's base, discount and net (nights already on the folio keep
	what they hold), the new total against the current one, and the rules
	(effective %, whether a supervisor signs it off). Nothing is written.

	A stay whose nights are all locked takes the discount in place on each
	night's booked base (Reservation.rediscount_locked_nights - the save
	runs the same code, so this is exactly what it persists); today's rate
	card, season, demand, rate plan and meal prices never enter it. A night
	already billed may come back unchanged (the editor shows the whole
	stay); changing one is a folio allowance, not a discount."""
	from kamra.folio import charged_nights
	from kamra.pricing import contract_night_tariff, effective_rate_currency, normalize_discounts, saved_contract_tariff
	if doc.status not in ("Confirmed", "Checked In"):
		frappe.throw(_("Only an active reservation can take a discount."))
	if not doc.get("auto_price"):
		frappe.throw(_("This booking is priced by hand; change its amount instead."))
	saved_ct = saved_contract_tariff(doc)
	rate_cur = effective_rate_currency(doc.property, contract_tariff=saved_ct, rate_plan=doc.get("rate_plan"))
	disc = normalize_discounts(
		discount_type, discount_value, night_discounts,
		doc.check_in_date, doc.check_out_date, property=doc.property,
		discount_currency=discount_currency, rate_currency=rate_cur,
	)
	charged = set(charged_nights(doc.name))
	rows_now = {str(getdate(r.stay_date)): r for r in doc.get("night_rates") or []}

	def unchanged(day, own) -> bool:
		row = rows_now.get(day)
		return (
			bool(row)
			and (row.get("discount_type") or None) == (own["type"] or "Percent")
			and (row.get("discount_currency") or None) == (own.get("currency") or None)
			and abs(flt(row.get("discount_value")) - float(own["value"])) < 0.0005
		)
	on_folio = sorted(day for day, own in ((disc or {}).get("nights") or {}).items()
	                  if day in charged and not unchanged(day, own))
	if on_folio:
		frappe.throw(_("{0} is already on the folio: a discount there is a folio allowance "
		               "(Discount on the bill).").format(", ".join(on_folio)))
	current = flt(doc.amount_after_tax)
	# decided before the discount goes on, as the save decides it
	in_place = doc.nights_cover_stay() and doc.lock_is_current()
	override = saved_ct.get("agreed_override") or {}
	if (override.get("currency") == rate_cur and flt(saved_ct.get("agreed_rate")) > 0
			and flt(override.get("home_amount")) == flt(doc.agreed_rate)
			and contract_night_tariff(saved_ct, allow_stepped=True)):
		stay_currency = disc.get("stay_currency")
		per_night = disc.get("nights", {})
		if any(per_night.get(day, {"currency": stay_currency})["currency"] == rate_cur
		       for day in doc.stay_nights() if day not in charged):
			doc.restore_contract_discount_base(saved_ct)
			saved_ct = saved_contract_tariff(doc)
	_set_discount_inputs(doc, disc, reason_code, fixed_rate, charged=charged)
	if in_place:
		priced = doc.rediscount_locked_nights()
		rows, new = priced["rows"], priced["amount_after_tax"]
	else:
		# a stay booked before its nights were locked: priced as a new one
		q = doc.requote()
		rows = doc.quote_night_rows(q)
		hold = doc.hold_charged_nights(rows)
		from kamra.pricing import property_currency, round_rate_amount
		new = float(round_rate_amount(
			flt(q["amount_after_tax"]) + hold["base"] + hold["tax"], 0, "Nearest",
			property_currency(doc.property),
		))
	nights = _night_rows_as_nights(rows, doc)
	plan = discount_governance(doc.property, doc.room_type, doc.rate_plan,
	                           [n for n in nights if n["date"] not in charged],
	                           reason_code=doc.discount_reason, fixed_rate=fixed_rate)
	from kamra.ledger import _currency_places, _money, _round_currency
	places = max(_currency_places(doc.property), 2)
	eps = 0.5 * (10 ** -places)

	plan.update(
		current_amount=current, new_amount=new,
		difference=_round_currency(_money(new) - _money(current), places),
		needs_confirmation=abs(new - current) > eps,
		discount_currency=(disc or {}).get("stay_currency"),
		rate_currency=rate_cur,
		nights=[{"date": n["date"], "base_rate": flt(r.get("base_rate")) or flt(r.get("rate")),
		         "discount_type": n["discount_type"],
		         "discount_value": n["discount_value"] if n["discount_type"] else 0,
		         "discount_currency": n.get("discount_currency"),
		         "discount_amount": flt(r.get("discount_amount")), "rate": flt(r.get("rate")),
		         **_entry_figures(doc.property, r),
		         **_booked_contract_discount_fields(doc, saved_ct, r),
		         "own": bool(r.get("discount_type")),
		         "charged": n["date"] in charged} for r, n in zip(rows, nights, strict=True)])
	return plan


def _booked_contract_discount_fields(doc, snapshot: dict, row) -> dict:
	"""Project locked room figures into contract currency using the quote's rounding."""
	from kamra.pricing import (
		_dec, apply_currency_discount, contract_discount_fields, contract_night_tariff,
		entry_rate, night_rate_places, property_currency, rates_include_tax,
	)
	day = str(row.get("stay_date"))
	tariff_night = contract_night_tariff(snapshot, day, allow_stepped=True)
	if tariff_night is None:
		return {}
	home = property_currency(doc.property)
	source = row if row.get("discount_type") else doc
	kind = source.get("discount_type")
	value = _dec(source.get("discount_value"))
	currency = source.get("discount_currency") or home
	off = _dec(row.get("discount_amount"))
	net = entry_rate(row.get("rate"), row.get("gst_rate"), rates_include_tax(doc.property),
	                 night_rate_places(doc.property))
	if kind == "Amount" and currency == tariff_night[0]:
		value = min(value, tariff_night[1])
	elif kind != "Percent":
		# Use the booked local discount so the foreign net comes from the
		# rounded local net, including a half-minor-unit exchange difference.
		kind, value, currency = "Amount", off, home
	calc = apply_currency_discount(
		gross_home=net + off, kind=kind, value=value, home_currency=home,
		discount_currency=currency, tariff_night=tariff_night, date=day, property=doc.property,
	)
	override = snapshot.get("agreed_override") or {}
	if not off and override.get("currency") == tariff_night[0] and _dec(override.get("home_amount")) == net:
		calc["net_tx"] = _dec(override["amount"])
	return contract_discount_fields(calc)


def _entry_figures(property: str, row) -> dict:
	"""A night's base and net room rate on the basis the desk enters a
	discount (gross where the property's rates include tax), beside the
	before-tax base_rate / rate: base less discount_amount is the net."""
	from kamra.pricing import entry_rate, night_rate_places, rates_include_tax
	places = night_rate_places(property)
	net = flt(entry_rate(row.get("rate"), row.get("gst_rate"), rates_include_tax(property), places))
	return {"entry_base_rate": round(net + flt(row.get("discount_amount")), places), "entry_rate": net}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def discount_preview(reservation: str, discount_type: str | None = None,
                     discount_value: float = 0, reason_code: str | None = None,
                     night_discounts=None, fixed_rate: int = 0,
                     discount_currency: str | None = None):
	"""What a discount would do to this stay before the desk confirms it
	(Stay Details / Daily Details): base, discount and net per night and in
	total, the effective %, the front desk's limit and whether a supervisor
	signs it off. Nothing is written."""
	doc = frappe.get_doc("Reservation", reservation)
	assert_property_access(doc.property)
	return _discount_plan(doc, discount_type, discount_value, reason_code,
	                      night_discounts, fixed_rate, discount_currency=discount_currency)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def set_reservation_discount(reservation: str, discount_type: str | None = None,
                             discount_value: float = 0, reason_code: str | None = None,
                             night_discounts=None, fixed_rate: int = 0,
                             supervisor_pin: str | None = None,
                             supervisor_user: str | None = None, confirm_price: int = 1,
                             discount_note: str | None = None,
                             discount_currency: str | None = None):
	"""Give (or change, or clear) a confirmed or in-house stay's discount: a
	% OR an amount off each night still to come, or Daily Details nights of
	their own (night_discounts). The base rate, the agreed rate and the
	contract snapshot stay as booked; each night locks its base, discount
	and net and the folio bills the net. Nights already on the folio keep
	what they hold (a folio allowance covers those). The rules are
	discount_governance's; a supervisor signs off with supervisor_user +
	supervisor_pin. Call discount_preview first; confirm_price=0 refuses a
	change in the total until it is confirmed. discount_note is the desk's
	optional free text beside the reason code; it goes on the audit row."""
	doc = frappe.get_doc("Reservation", reservation)
	assert_property_access(doc.property)
	before = {**_discount_snapshot(doc), "amount_after_tax": flt(doc.amount_after_tax)}
	plan = _discount_plan(doc, discount_type, discount_value, reason_code,
	                      night_discounts, fixed_rate, discount_currency=discount_currency)
	_require_price_confirmation(plan, confirm_price)
	doc.flags.kamra_discount_context.update(supervisor_user=supervisor_user,
	                                        supervisor_pin=supervisor_pin)
	from kamra.pricing import saved_contract_tariff
	existing_desk_agreed = (saved_contract_tariff(doc) or {}).get("desk_agreed")
	if isinstance(existing_desk_agreed, dict):
		before_discounts = {n["date"]: flt(n.get("discount_amount")) for n in before.get("nights") or []}
		plan_nights = plan.get("nights") or []
		after_discounts = {n["date"]: flt(n.get("discount_amount")) for n in plan_nights}
		uncharged_after = [flt(n.get("discount_amount")) for n in plan_nights if not n.get("charged")]
		discounts_wiped = (
			not after_discounts
			or all(abs(v) < 0.005 for v in after_discounts.values())
			or (bool(uncharged_after) and all(abs(v) < 0.005 for v in uncharged_after))
		)
		amounts_changed = (
			set(before_discounts) != set(after_discounts)
			or any(abs(before_discounts[d] - after_discounts[d]) >= 0.005 for d in after_discounts)
		)
		if discounts_wiped or amounts_changed:
			doc.flags.kamra_desk_agreed_update = {"clear": True}
		else:
			updated_terms = dict(existing_desk_agreed)
			night_reasons = {
				n.get("discount_reason")
				for n in plan_nights
				if flt(n.get("discount_amount")) > 0 and n.get("discount_reason")
			}
			effective_reason = doc.get("discount_reason") or (
				next(iter(night_reasons)) if len(night_reasons) == 1 else None
			)
			changed_meta = False
			if effective_reason and effective_reason != updated_terms.get("reason_code"):
				updated_terms["reason_code"] = effective_reason
				changed_meta = True
			if discount_note is not None and discount_note != updated_terms.get("note"):
				updated_terms["note"] = discount_note
				changed_meta = True
			if changed_meta:
				doc.flags.kamra_desk_agreed_update = {"terms": updated_terms}
	# the role and limit checks are the permission; Revenue Manager has no
	# write DocPerm on Reservation
	doc.save(ignore_permissions=True)
	gov = doc.flags.get("kamra_discount_governance")
	_log_discount(doc, gov, before, note_text=discount_note)
	return {"ok": True, "reservation": doc.name, "room": doc.room,
	        "discount_type": doc.get("discount_type"),
	        "discount_value": flt(doc.get("discount_value")),
	        "discount_currency": doc.get("discount_currency"),
	        "discount_reason": doc.get("discount_reason"),
	        "nights": [{"date": str(r.stay_date), "base_rate": flt(r.base_rate),
	                    "discount_amount": flt(r.discount_amount), "rate": flt(r.rate)}
	                   for r in doc.night_rates],
	        "amount_after_tax": flt(doc.amount_after_tax),
	        "approver": (gov or {}).get("approver")}


# --- the reservation's Changes Log -------------------------------------------
# OPERA Cloud Actions > Changes Log and SAP's pricing change documents
# (CDHDR / CDPOS), from what Frappe and Kamra already record: the Version rows
# Reservation keeps (track_changes) and the audit rows of the governed
# actions. Nothing new is stored.

# the fields the log shows: what is sold, its price and the discount; keys,
# snapshots and tokens never show
CHANGE_LOG_FIELDS = (
	"status", "check_in_date", "check_out_date", "room", "room_type", "rate_plan", "meal_plan",
	"adults", "children", "extra_beds", "voucher", "company", "market_segment", "auto_price",
	"agreed_rate", "fixed_rate", "discount_type", "discount_value", "discount_currency",
	"discount_reason", "amount_after_tax")
CHANGE_LOG_TITLES = {
	"create_reservation": "Booked", "reservation_discount": "Discount",
	"rate_override": "Agreed rate", "room_move": "Room move", "amend_stay": "Dates changed",
	"correct_charged_nights": "Rate correction", "set_night_prices": "Nightly prices",
	"channel.modify_needs_review": "Channel update not applied",
	"channel.cancel_needs_review": "Channel cancel not applied",
	"channel.modify_discount_removed": "Channel update — discount removed",
	"channel.modify_discount_review": "Channel update — discount review"}


def _night_rate_changes(before: dict, after: dict) -> list[dict]:
	"""Each night whose rate moved ({date: rate} before and after); a night
	only on one side was added to or taken out of the stay."""
	out = []
	for day in sorted(set(before) | set(after)):
		was, now = before.get(day), after.get(day)
		if was is None or now is None or abs(was - now) >= 0.005:
			out.append({"date": day, "from": was, "to": now})
	return out


def _version_nights(data: dict) -> list[dict]:
	"""The nights a save re-locked, from its Version row: the night rows it
	took off and the ones it put on (Reservation replaces them whole)."""
	def rates(key):
		return {str(getdate(row["stay_date"])): flt(row.get("rate"))
		        for table, row in data.get(key) or []
		        if table == "night_rates" and isinstance(row, dict) and row.get("stay_date")}
	return _night_rate_changes(rates("removed"), rates("added"))


def _snapshot_nights(before, after) -> list[dict]:
	"""The nights an audit row's before / after snapshots hold
	(_discount_snapshot). A discount given at booking has nothing before
	it: each night goes from its base to its rate."""
	def rates(snap, column="rate"):
		try:
			snap = json.loads(snap) if isinstance(snap, str) else snap
		except ValueError:
			return {}
		return {str(n["date"]): flt(n.get(column)) or flt(n.get("rate"))
		        for n in (snap or {}).get("nights") or []
		        if isinstance(n, dict) and n.get("date")} if isinstance(snap, dict) else {}
	was, now = rates(before), rates(after)
	if now and not before:
		was = rates(after, "base_rate")
	return _night_rate_changes(was, now) if was and now else []


def _change_entry(kind: str, by: str | None, at, **values) -> dict:
	from frappe.utils import get_fullname
	approver = values.pop("approver", None)
	return {"kind": kind, "at": str(at), "by": by, "by_name": get_fullname(by) if by else None,
	        "approver": approver, "approver_name": get_fullname(approver) if approver else None,
	        "action_type": None, "title": None, "rationale": None, "fields": [], "nights": [],
	        **values}


def _format_change_value(meta, property: str, fieldname: str, value) -> str:
	"""Format a Version changed-field value in the property's currency when it
	is a Currency field (so historical or site-default Version rows never show
	another currency symbol or wrong minor-unit decimals)."""
	if value in (None, ""):
		return ""
	df = meta.get_field(fieldname)
	if df and df.fieldtype == "Currency":
		import re

		from kamra.localization import money_text
		if isinstance(value, (int, float)):
			return money_text(property, value)
		text = str(value).strip()
		match = re.search(r"\d[\d,]*(?:\.\d+)?", text)
		if match:
			num = float(match.group(0).replace(",", ""))
			if text.startswith("-") or re.search(r"-\s*[^\d\s]", text):
				num = -num
			return money_text(property, num)
	return str(value)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent", "Finance", "Revenue Manager")
def reservation_changes(reservation: str):
	"""The reservation's Changes Log, newest first: every save Frappe
	recorded on it (its Version rows: the fields in CHANGE_LOG_FIELDS and
	each night's rate, before and after) and every governed action (the
	audit rows: who, why, each night before and after, and who signed it
	off). Read only."""
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	meta = frappe.get_meta("Reservation")
	entries = []
	for v in frappe.get_all("Version", filters={"ref_doctype": "Reservation", "docname": res.name},
	                        fields=["owner", "creation", "data"], order_by="creation desc", limit=200):
		try:
			data = json.loads(v.data or "{}")
		except ValueError:
			continue
		if not isinstance(data, dict):
			continue
		fields = [{"field": f, "label": meta.get_label(f),
		           "from": _format_change_value(meta, res.property, f, old),
		           "to": _format_change_value(meta, res.property, f, new)}
		          for f, old, new in data.get("changed") or [] if f in CHANGE_LOG_FIELDS]
		nights = _version_nights(data)
		if fields or nights:
			entries.append(_change_entry("change", v.owner, v.creation, fields=fields, nights=nights))
	for a in frappe.get_all(
			"Agent Action Log", filters={"reference_doctype": "Reservation", "reference_name": res.name},
			fields=["action_type", "actor", "approver", "rationale", "creation",
			        "before_snapshot", "after_snapshot"],
			order_by="creation desc", limit=200):
		entries.append(_change_entry(
			"action", a.actor, a.creation, action_type=a.action_type, approver=a.approver,
			title=CHANGE_LOG_TITLES.get(a.action_type) or (a.action_type or "").replace("_", " ").capitalize(),
			rationale=a.rationale, nights=_snapshot_nights(a.before_snapshot, a.after_snapshot)))
	entries.sort(key=lambda e: e["at"], reverse=True)
	return {"entries": entries}


def _move_price(res, new_type: str | None, rate_mode: str,
                agreed_rate: float | None, *, authoritative=False) -> dict:
	"""Price preview for a room move. Leaves res holding the move's price
	inputs (room type, agreed rate) for the save that follows."""
	if rate_mode not in ("destination", "source", "custom"):
		frappe.throw(_("Unknown rate option: {0}").format(rate_mode))
	res.flags.kamra_move_currency_places = True
	changes = {} if not new_type or new_type == res.room_type else {"room_type": new_type}
	start, end = getdate(res.check_in_date), getdate(res.check_out_date)
	if changes and res.status == "Checked In" and rate_mode != "source":
		from kamra.business_date import get_business_date
		res.flags.kamra_move_cutoff = str(get_business_date(res.property))
		start = max(start, getdate(res.flags.kamra_move_cutoff))
		# An hourly stay has a rate on arrival day. A move after the last
		# billable night only changes the physical room.
		if rate_mode == "destination" and start >= max(end, getdate(add_days(res.check_in_date, 1))):
			rate_mode = "source"
	if rate_mode == "source":
		if changes:
			res.room_type_to_charge = res.get("room_type_to_charge") or res.room_type
		# keep what the guest pays: nothing is re-priced (move_reservation
		# re-keys the lock), so nothing is judged again and no sign-off is due
		for k, v in changes.items():
			res.set(k, v)
		res.flags.kamra_repriced_rows = None
		current = float(res.amount_after_tax or 0)
		return {"current_amount": current, "new_amount": current, "difference": 0.0,
		        "auto_price": bool(res.get("auto_price")), "reprices": False,
		        "needs_confirmation": False, "nights": []}
	if rate_mode == "custom":
		if not _can_set_rate():
			frappe.throw(_("Only a Revenue Manager or Hotel Admin can enter a new rate."),
			             frappe.PermissionError)
		if float(agreed_rate or 0) <= 0:
			frappe.throw(_("Enter the new nightly rate."))
		if not res.get("auto_price"):
			frappe.throw(_("This booking is priced by hand; change its amount instead."))
		# a rate set by hand replaces the desk's discount (OPERA's Fixed Rate)
		_clear_desk_discount(res)
		changes["agreed_rate"] = float(agreed_rate)
	else:
		changes["agreed_rate"] = 0  # the destination's own rate card
	if changes:
		if res.flags.get("kamra_move_cutoff"):
			from kamra.pricing import billing_room_type, nightly_billing_room_types

			history = nightly_billing_room_types(res)
			source = billing_room_type(res)
			res.room_move_night_types = {day: history.get(day, source) for day in res.stay_nights()
			                             if day < str(start)}
		if rate_mode == "destination":
			from kamra.pricing import (
				billable_children, contract_rate, room_move_tariff, saved_contract_tariff,
			)

			saved_ct = saved_contract_tariff(res)
			booked_tariff = saved_ct.get("tariff")
			if (authoritative or booked_tariff) and not res.get("auto_price"):
				frappe.throw(_("A paid room move needs a server-priced reservation."))
			resolved = contract_rate(
				res.property, new_type, res.rate_plan, start, end,
				res.adults, billable_children(res, room_type=new_type), res.get("extra_beds"), company=res.get("company"),
				group_booking=res.get("group_booking"), reservation=res.name)
			if resolved:
				if not res.get("auto_price"):
					frappe.throw(_("A paid room move needs a server-priced reservation."))
				rate, tariff = resolved
				changes.update(fixed_rate=0, agreed_rate=rate)
				res.contract_tariff = {"tariff": room_move_tariff(res, start, rate, tariff),
				                       "agreed_rate": rate, "company": res.get("company")}
				from kamra.fixed_rate import stamp_agreed_fields
				stamp_agreed_fields(res, None)
				res.flags.kamra_contract_relocked = True
			elif booked_tariff:
				frappe.throw(_("The destination room type has no rate in this contract."))
			elif isinstance(saved_ct, dict) and (saved_ct.get("agreed_override") or saved_ct.get("desk_agreed")):
				cleaned = {k: v for k, v in saved_ct.items() if k not in ("agreed_override", "desk_agreed")}
				res.contract_tariff = cleaned or None
				from kamra.fixed_rate import stamp_agreed_fields
				stamp_agreed_fields(res, None)
				res.flags.kamra_contract_relocked = True
		if res.flags.get("kamra_move_cutoff"):
			# Each earlier locked row carries the occupied room's rate and tax.
			res.room_move_rate_cutoff = start
		res.room_type_to_charge = None
	return _reprice_preview(res, **changes)


class PriceConfirmationRequired(frappe.ValidationError):
	"""An amendment would change what the guest pays; the caller has to see
	the new price (the *_preview endpoint) and pass confirm_price=1."""


def _reprice_preview(res, **changes) -> dict:
	"""What saving these changes would do to the bill - priced by the same
	code the save runs (Reservation.requote), the booking itself left out of
	the house's occupancy. Nothing is written.

	A booking with manual pricing (auto_price off) keeps its amount; one
	whose price inputs do not change keeps its locked nightly rates."""
	current = float(res.amount_after_tax or 0)
	old_key = res.get("rate_lock_key")
	booked = (res.get("check_in_date"), res.get("check_out_date"))
	original_agreed = res.get("agreed_rate")
	for k, v in changes.items():
		res.set(k, v)
	out = {"current_amount": current, "new_amount": current,
	       "difference": 0.0, "auto_price": bool(res.get("auto_price")),
	       "reprices": False, "needs_confirmation": False, "nights": []}
	# a stay with hand-set nights is re-priced around them (the save does it
	# in Reservation.keep_hand_set_nights); any other manual price is kept
	hand = any(flt(r.get("hand_price")) > 0 for r in res.get("night_rates") or [])
	if (not res.get("auto_price") and not hand) or not res.room_type:
		return out
	# new dates: the contract prices the nights it never priced, as the save will
	res.reprice_contract_nights(*booked)
	try:
		inputs = res.quote_inputs()
		if res.get("night_rates") and old_key == res.rate_lock_key_for(inputs) and not res.flags.get("post_rate_difference"):
			return out  # same stay, same locked rates
		q = res.requote()
		# the same nights the save locks: charged nights held by the policy
		rows = res.quote_night_rows(q)
		hold = res.hold_charged_nights(rows)
		res.flags.preview_rate_lines = hold["lines"]
		# for a caller that judges them (_rate_override_plan); never saved
		res.flags.kamra_repriced_rows = rows
		from kamra.pricing import property_currency, round_rate_amount
		new = float(round_rate_amount(
			float(q["amount_after_tax"]) + hold["base"] + hold["tax"], 0, "Nearest",
			property_currency(res.property),
		))
		from kamra.ledger import _currency_places, _money, _round_currency
		places = (_currency_places(res.property) if res.flags.get("kamra_move_currency_places")
		          else max(_currency_places(res.property), 2))
		eps = 0.5 * (10 ** -places)
		out.update({
			"new_amount": new,
			"difference": _round_currency(_money(new) - _money(current), places),
			"reprices": True,
			"needs_confirmation": abs(new - current) > eps,
			"places": places,
			"nights": [{"date": str(r["stay_date"]), "rate": r["rate"],
			            "demand_premium_pct": r["demand_premium_pct"]}
			           for r in rows],
		})
		if hold["nights"]:
			out["charged_nights"] = _charged_nights_summary(hold, places=places)
		return out
	finally:
		if "agreed_rate" not in changes:
			res.agreed_rate = original_agreed


def _charged_nights_summary(hold: dict, places: int = 2) -> dict:
	"""What a rate change does to the nights already on the folio, for a
	preview: the policy, each night touched, what stays above the new price
	(kept nights - the desk may give it back as an allowance) and the
	credit lines Kamra posts (tax included)."""
	from kamra.ledger import _round_currency
	lines = hold["lines"]
	return {
		"policy": hold["policy"],
		"nights": hold["nights"],
		"kept_difference": _round_currency(hold["base"] + hold["tax"], places),
		"credit_total": _round_currency(sum(
			line["amount"] + line.get("gst_amount", line["amount"] * line["gst_rate"] / 100) for line in lines), places),
	}


def _require_price_confirmation(preview: dict, confirm_price) -> None:
	if preview["needs_confirmation"] and not cint(confirm_price):
		places = int(preview.get("places", 2))
		frappe.throw(
			_("This change re-prices the stay from {0} to {1}. Show the guest "
			  "the new price, then confirm it (confirm_price=1).").format(
				f"{preview['current_amount']:,.{places}f}",
				f"{preview['new_amount']:,.{places}f}"),
			exc=PriceConfirmationRequired, title=_("Confirm the new price"))


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def room_move_preview(reservation: str, new_room: str,
                      rate_mode: str = "destination",
                      agreed_rate: float | None = None,
                      upgrade_type: str | None = None):
	"""What a move would do to the bill before the desk confirms it: a
	same-type swap keeps the price (and the locked nightly rates); an
	upgrade / downgrade on an auto-priced booking is re-quoted at the new
	type's rate by the pricing engine, and move_reservation then needs
	confirm_price=1."""
	res = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	from kamra.ledger import _currency_places
	from kamra.pricing import property_currency

	new_type = _room_move_target(
		res, new_room, strict=upgrade_type is not None or res.status == "Checked In").room_type
	same_type = new_type == res.room_type
	booked = res.get("original_room_type") or res.room_type
	rate_mode, classification = _move_option(res, new_type, upgrade_type, rate_mode)
	pv = _move_price(res, new_type, rate_mode, agreed_rate,
	                 authoritative=upgrade_type is not None)
	move_gate = _move_approval_gate(res.property) if classification == "Complimentary" else None
	requires_approval = bool(move_gate and move_gate.required)
	governance = _repriced_governance(res)
	discount = governance["discount_governance"] or {}
	if requires_approval:
		from kamra.authz import supervisors_for
		governance["supervisors"] = supervisors_for(res.property, exclude=frappe.session.user)
	return {
		# a discounted stay re-priced for its new room: the discount rules
		# the move will run, and who can sign them off
		**governance,
		"approval_required": requires_approval,
		"approval_waived_by_policy": move_gate.waived if move_gate else bool(discount.get("approval_waived_by_policy")),
		"policy_state": move_gate.policy_state if move_gate else discount.get("policy_state"),
		"original_room_type_name": frappe.db.get_value("Room Type", booked, "room_type_name"),
		"room_type_to_charge": res.get("room_type_to_charge") or res.room_type,
		"currency": property_currency(res.property),
		"places": _currency_places(res.property),
		"same_type": same_type,
		"new_room_type": new_type,
		"new_room_type_name": frappe.db.get_value(
			"Room Type", new_type, "room_type_name") if new_type else None,
		"current_amount": pv["current_amount"],
		"new_amount": pv["new_amount"],
		"difference": pv["difference"],
		"needs_confirmation": pv["needs_confirmation"],
		"nights": pv["nights"],
		"auto_price": pv["auto_price"],
		"in_house": res.status == "Checked In",
		"can_set_rate": _can_set_rate(),
	}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def movable_rooms(reservation: str, check_in_date: str | None = None,
                  check_out_date: str | None = None):
	"""Every room the booking could move into - across ALL room types, so the
	front desk can upgrade (Standard -> Suite) as well as swap same-type. Each
	room is flagged free/occupied for the dates and carries its type name; the
	booking's current type is listed first."""
	res = frappe.get_doc("Reservation", reservation)
	ci = check_in_date or res.check_in_date
	co = check_out_date or res.check_out_date
	from kamra.crs import assert_property_access
	assert_property_access(res.property)
	rooms = frappe.get_all(
		"Room", filters={"property": res.property},
		fields=["name", "room_number", "room_type", "floor",
		        "housekeeping_status", "occupancy_status"], order_by="room_number")
	# A swap needs two ready rooms of the same type and a checked-in peer.
	ready = {r.name for r in rooms if r.housekeeping_status in ROOM_MOVE_READY_STATUSES}
	swap_targets = sorted(r.name for r in rooms if r.name in ready and r.name != res.room
	                      and r.room_type == res.room_type and r.occupancy_status == "Occupied")
	swaps = {}
	if res.status == "Checked In" and res.room in ready and swap_targets:
		peers = frappe.get_all("Reservation",
			filters={"property": res.property, "status": "Checked In", "room_type": res.room_type,
			         "room": ("in", swap_targets)}, fields=["name", "room"])
		for peer in peers:
			# Ambiguous legacy occupancy is not an eligible swap.
			swaps[peer.room] = peer.name if peer.room not in swaps else None
	# availability is computed per type; union the free rooms across every type
	types = {r.room_type for r in rooms}
	free = set()
	for rt in types:
		free |= {
			r.name
			for r in _available_rooms_raw(
				res.property, rt, ci, co, exclude_out_of_service=True
			)
		}
	in_house: set[str] = set()
	if getdate(ci) <= getdate(nowdate()):
		# a guest still checked in holds the room until they check out,
		# whatever their departure date says (as available_rooms ready_now)
		in_house = in_house_rooms(res.property)
		free -= in_house
	blocked = {
		row[0]
		for row in frappe.db.sql(
			"""
			SELECT DISTINCT k.room
			FROM `tabRoom Block` k
			JOIN `tabRoom` r ON r.name = k.room
			WHERE r.property = %(property)s
			  AND k.block_status = 'Active'
			  AND k.from_date < %(check_out)s
			  AND k.to_date > %(check_in)s
			""",
			{"property": res.property, "check_in": ci, "check_out": co},
		)
	}
	type_name = {
		t: (frappe.db.get_value("Room Type", t, "room_type_name") or t)
		for t in types
	}
	out = []
	for r in rooms:
		is_free = r.name == res.room or (
			r.name in free and (res.status != "Checked In"
				or (r.name in ready and r.occupancy_status == "Vacant")))
		if is_free:
			reason = None
		elif r.housekeeping_status in ("Out of Order", "Out of Service"):
			reason = r.housekeeping_status
		elif r.name in blocked:
			reason = "Blocked"
		elif (r.occupancy_status == "Occupied" and (res.status == "Checked In" or r.name in in_house)) or r.name in in_house:
			reason = "Occupied"
		elif r.name not in free:
			reason = "Booked"
		elif res.status == "Checked In" and r.name not in ready:
			reason = r.housekeeping_status or "Dirty"
		elif res.status == "Checked In" and r.occupancy_status != "Vacant":
			reason = "Occupied"
		else:
			reason = "Booked"
		out.append({
			"name": r.name, "room_number": r.room_number,
			"room_type": r.room_type, "floor": r.floor,
			"housekeeping_status": r.housekeeping_status,
			"occupancy_status": r.occupancy_status,
			"current": r.name == res.room,
			"room_type_name": type_name.get(r.room_type, r.room_type),
			# the guest's own current room counts as available to them
			"free": is_free,
			"unavailable_reason": reason,
			"same_type": r.room_type == res.room_type,
			"swap_reservation": swaps.get(r.name) if r.room_type == res.room_type else None,
		})
	# current type first, then the rest - so a same-type swap is the default and
	# upgrades/downgrades follow
	out.sort(key=lambda r: (not r["same_type"], r["room_type_name"], r["room_number"]))
	return out


def _prepare_stay_extension(doc, check_in_date: str, check_out_date: str,
                            party: dict | None = None, plan: dict | None = None, *,
                            supervisor_user: str | None = None,
                            supervisor_pin: str | None = None) -> dict:
	"""Prepare extension pricing for added nights (P1-03).

	For desk-agreed stays (`contract_tariff.desk_agreed` with `fixed_rate == 0`),
	applies the property's `extension_rate_policy`:
	- "Carry agreed price" (default): computes night discount = max(0, published(d) - agreed_home)
	  on each added night, preserves original reason_code, and governs added nights through
	  `_set_discount_inputs` (refusing over-limit cuts with KMR-RATE-004 unless signed off).
	- "Current rate": leaves added nights at the current published tariff and itemizes them.
	"""
	from copy import deepcopy
	from decimal import Decimal
	from kamra import fixed_rate as fr_mod
	from kamra.folio import charged_nights
	from kamra.pricing import (
		_stay_nights,
		effective_rate_currency,
		entry_rate,
		night_rate_places,
		normalize_discounts,
		property_currency,
		rates_include_tax,
		saved_contract_tariff,
	)

	orig_in, orig_out = doc.check_in_date, doc.check_out_date
	orig_agreed = doc.get("agreed_rate")
	orig_nights = set(doc.stay_nights())
	new_nights = _stay_nights(check_in_date, check_out_date)
	new_nights_set = set(new_nights)
	added_dates = [day for day in new_nights if day not in orig_nights]

	saved_ct = saved_contract_tariff(doc)
	desk_agreed = saved_ct.get("desk_agreed") if isinstance(saved_ct, dict) else None
	home = property_currency(doc.property)
	policy = fr_mod.extension_rate_policy(doc.property)

	if not added_dates:
		return {
			"added_dates": [],
			"added_nights": [],
			"extension_rate_policy": policy if desk_agreed else None,
			"desk_agreed": desk_agreed,
		}

	if not (desk_agreed and not cint(doc.get("fixed_rate")) and cint(doc.get("auto_price"))):
		return {
			"added_dates": added_dates,
			"added_nights": None,
			"extension_rate_policy": None,
			"desk_agreed": None,
		}

	probe = deepcopy(doc)
	for k, v in {"check_in_date": check_in_date, "check_out_date": check_out_date,
	             **(party or {}), **(plan or {})}.items():
		probe.set(k, v)
	probe.reprice_contract_nights(orig_in, orig_out, booked_agreed_rate=orig_agreed)
	q_pub = probe.requote()
	inclusive = rates_include_tax(doc.property)
	places = night_rate_places(doc.property)
	added_set = set(added_dates)
	published_by_date: dict[str, Decimal] = {}
	for n in q_pub.get("nightly") or []:
		day = str(n["date"])
		if day not in added_set:
			continue
		if inclusive and "sold_room_gross" in n:
			pub = Decimal(str(n["sold_room_gross"])) + Decimal(str(n.get("discount_amount") or 0))
		else:
			pub = entry_rate(
				n.get("base_rate", n.get("planned_rate", n.get("quoted_base_rate", n["rate"]))),
				n["gst_rate"],
				inclusive,
				places,
			)
		published_by_date[day] = pub

	agreed_home = fr_mod.desk_agreed_home_amount(doc, desk_agreed)
	repriced_ct = saved_contract_tariff(probe)
	eff_plan = (plan or {}).get("rate_plan") or doc.get("rate_plan")
	rate_cur = effective_rate_currency(doc.property, contract_tariff=repriced_ct, rate_plan=eff_plan)
	reason_code = desk_agreed.get("reason_code") or doc.get("discount_reason")

	added_breakdown: list[dict] = []
	new_added_discounts: list[dict] = []
	for day in added_dates:
		pub = published_by_date.get(day, Decimal(0))
		if policy == "Carry agreed price" and pub > agreed_home:
			disc_home = pub - agreed_home
			nd = fr_mod.night_discount(day, pub, agreed_home, rate_cur, repriced_ct, home)
			if reason_code:
				nd["discount_reason"] = reason_code
			new_added_discounts.append(nd)
			added_breakdown.append({
				"date": day,
				"basis": "agreed",
				"published_rate": float(pub),
				"applied_rate": float(agreed_home),
				"discount": float(disc_home),
				"currency": home,
			})
		else:
			added_breakdown.append({
				"date": day,
				"basis": "current",
				"published_rate": float(pub),
				"applied_rate": float(pub),
				"discount": 0.0,
				"currency": home,
			})

	if policy == "Carry agreed price" and new_added_discounts:
		existing_night_discounts = []
		for r in doc.get("night_rates") or []:
			r_day = str(getdate(r.stay_date))
			if r_day not in new_nights_set or r_day in added_set:
				continue
			if r.get("discount_type") and flt(r.get("discount_value")) > 0:
				entry = {
					"date": r_day,
					"discount_type": r.discount_type,
					"discount_value": flt(r.discount_value),
				}
				if r.get("discount_currency"):
					entry["discount_currency"] = r.discount_currency
				if r.get("discount_reason"):
					entry["discount_reason"] = r.discount_reason
				if cint(r.get("fixed_rate")):
					entry["fixed_rate"] = 1
				existing_night_discounts.append(entry)
		combined = existing_night_discounts + new_added_discounts
		disc = normalize_discounts(
			doc.get("discount_type"),
			flt(doc.get("discount_value")),
			combined,
			check_in_date,
			check_out_date,
			property=doc.property,
			discount_currency=doc.get("discount_currency"),
			rate_currency=rate_cur,
			inherit_stay_currency=False,
		)
		charged = set(charged_nights(doc.name))
		_set_discount_inputs(
			doc,
			disc,
			reason_code,
			0,
			charged=charged,
			supervisor_user=supervisor_user,
			supervisor_pin=supervisor_pin,
		)
		doc.flags.kamra_discount_context["judged_dates"] = sorted(added_dates)
		doc.flags.kamra_discount_context["desk_agreed_extension"] = desk_agreed

	return {
		"added_dates": added_dates,
		"added_nights": added_breakdown,
		"extension_rate_policy": policy,
		"desk_agreed": desk_agreed,
	}


def _added_nights_from_repriced_rows(doc, added_dates: list[str]) -> list[dict]:
	if not added_dates:
		return []
	from kamra.pricing import property_currency
	home = property_currency(doc.property)
	rows_by_date = {
		str(getdate(r.get("stay_date"))): r
		for r in (doc.flags.get("kamra_repriced_rows") or doc.get("night_rates") or [])
		if r.get("stay_date")
	}
	is_fixed = bool(cint(doc.get("fixed_rate")))
	out = []
	for day in added_dates:
		row = rows_by_date.get(day)
		if not row:
			continue
		figs = _entry_figures(doc.property, row)
		applied = flt(figs["entry_rate"])
		published = flt(row.get("rate_code_amount")) or flt(figs["entry_base_rate"])
		disc = flt(row.get("discount_amount"))
		out.append({
			"date": day,
			"basis": "agreed" if is_fixed else "current",
			"published_rate": published,
			"applied_rate": applied,
			"discount": disc,
			"currency": home,
		})
	return out


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent")
def amend_stay_preview(reservation: str, check_in_date: str, check_out_date: str,
                       adults: int | None = None, children: int | None = None,
                       rate_plan: str | None = None):
	"""What new dates (or a new party: adults, children) would do to the
	bill, before anything changes: the current and new totals and the new
	nightly rates, priced by the engine from today's rules. amend_stay needs
	confirm_price=1 when the total changes. For a stay in house,
	`charged_nights` says what the property's rate-change policy does to
	nights already on the folio: kept at their charged rate (kept_difference
	is what the desk may give back as an allowance) or credited
	(credit_total, posted by Kamra). A discounted stay also gets the
	discount rules the amendment will run (discount_governance,
	needs_supervisor and who can sign it off: supervisors). A new rate_plan
	gets comp_governance: a Complimentary or House Use plan's sign-off."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	orig_in, orig_out = doc.check_in_date, doc.check_out_date
	party = _party(adults, children)
	plan = _plan_change(doc, rate_plan, check_in_date=check_in_date, check_out_date=check_out_date)
	ext = _prepare_stay_extension(doc, check_in_date, check_out_date, party=party, plan=plan)
	pv = _reprice_preview(doc, check_in_date=check_in_date,
	                      check_out_date=check_out_date, **party, **plan)
	added_nights = (
		ext["added_nights"]
		if ext["added_nights"] is not None
		else _added_nights_from_repriced_rows(doc, ext["added_dates"])
	)
	from kamra import stay_window
	if stay_window.is_pure_extension(orig_in, orig_out, check_in_date, check_out_date):
		billed_nights = None
	else:
		billed_nights = stay_window.redact_plan_for_caller(
			stay_window.plan(
				doc,
				check_in_date,
				check_out_date,
				old_check_in=orig_in,
				old_check_out=orig_out,
			)
		)
	return {**pv, "billed_nights": billed_nights, **_repriced_governance(doc),
	        "added_nights": added_nights,
	        "extension_rate_policy": ext["extension_rate_policy"],
	        **({"desk_agreed": ext["desk_agreed"]} if ext.get("desk_agreed") else {}),
	        "comp_governance": comp_rate_governance(doc.property, plan["rate_plan"], staff_beneficiary=doc.get("staff_beneficiary"))
	        if plan else comp_rate_governance(doc.property, doc.rate_plan, booked_category=doc.rate_category,
	                                          staff_beneficiary=doc.staff_beneficiary)
	        if doc.get("staff_beneficiary") else None}


def _is_tariff_target_plan(doc, plan: str, check_in_date=None, check_out_date=None) -> bool:
	"""True when `plan` is priced by a contract tariff (via its own or base
	plan's custom_tariff_price_list, or via the hospitality_tariffs resolver)."""
	from kamra.channel_manager import _rate_plan_has_tariff
	if _rate_plan_has_tariff(plan):
		return True
	if not doc.room_type:
		return False
	from kamra.pricing import ContractRateRefused, billable_children, contract_rate
	try:
		return bool(contract_rate(
			doc.property, doc.room_type, plan,
			check_in_date or doc.check_in_date, check_out_date or doc.check_out_date,
			doc.adults, billable_children(doc), doc.get("extra_beds"), company=doc.get("company"),
			group_booking=doc.get("group_booking"), reservation=doc.name,
		))
	except ContractRateRefused:
		return True


def _plan_change(doc, rate_plan, check_in_date=None, check_out_date=None) -> dict:
	"""amend_stay's rate plan change: the plan resolved at the stay's
	property, when it is another plan than the stay's.

	Contract-tariff stays keep their locked contract rate (hospitality-tariffs@11)
	and cannot be switched onto or off a tariff plan in Amend stay: keeping the
	tariff's agreed_rate on another plan would misclassify a paid stay as
	Complimentary, and switching onto a tariff plan without resolving its
	contract would fall back to the local card rate."""
	if rate_plan in (None, ""):
		return {}
	from kamra.booking_refs import resolve_rate_plan
	plan = resolve_rate_plan(doc.property, rate_plan)
	if not plan or plan == doc.get("rate_plan"):
		return {}
	from kamra.channel_manager import _is_tariff_owned_stay
	if _is_tariff_owned_stay(doc):
		frappe.throw(
			_("A contract-tariff stay's rate plan cannot be changed in Amend stay. "
			  "Apply a reservation discount, set an agreed rate, or rebook on the new plan."),
			title=_("Rate plan"))
	if _is_tariff_target_plan(doc, plan, check_in_date=check_in_date, check_out_date=check_out_date):
		frappe.throw(
			_("A stay cannot be moved onto a contract-tariff rate plan in Amend stay. "
			  "Rebook on the tariff plan so its contract rate and currency are resolved."),
			title=_("Rate plan"))
	from kamra.rate_plan_eligibility import resolve_plan_meal_plan
	meal = resolve_plan_meal_plan(doc.property, plan, doc.get("meal_plan"), strict=False)
	updates = {"rate_plan": plan}
	if meal != (doc.get("meal_plan") or None):
		updates["meal_plan"] = meal
	return updates


def _party(adults=None, children=None) -> dict:
	"""A party change for amend_stay: only what was given, refused when it
	is not a party (at least one adult, no fewer than no children)."""
	out = {}
	if adults not in (None, ""):
		if cint(adults) < 1:
			frappe.throw(_("A stay needs at least one adult."), title=_("Room capacity"))
		out["adults"] = cint(adults)
	if children not in (None, ""):
		if cint(children) < 0:
			frappe.throw(_("Children can't be fewer than none."), title=_("Room capacity"))
		out["children"] = cint(children)
	return out


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent")
def amend_stay(reservation: str, check_in_date: str, check_out_date: str,
               confirm_price: int = 0, supervisor_user: str | None = None,
               supervisor_pin: str | None = None, adults: int | None = None,
               children: int | None = None, rate_plan: str | None = None,
               comp_supervisor_user: str | None = None, comp_supervisor_pin: str | None = None,
               restriction_override_reason: str | None = None, restriction_supervisor_user: str | None = None,
               restriction_supervisor_pin: str | None = None, restriction_override_violations=None,
               staff_beneficiary: str | None = None,
               confirm_reversal: str | None = None, pin: str | None = None,
               reversal_supervisor_user: str | None = None, reversal_supervisor_pin: str | None = None,
               reversal_reason: str | None = None):
	"""Extend / shorten a stay; the overlap guard validates the new window.

	An auto-priced stay is re-quoted for its new dates and its nightly
	rates re-locked. That changes what the guest pays, so call
	amend_stay_preview first, show the new price, and pass confirm_price=1;
	without it a change in the total is refused. A manually-priced stay
	keeps its amount. Nights already charged are never re-priced in place:
	the property's rate-change policy keeps them or credits them
	(Reservation.hold_charged_nights).

	If advance-billed nights fall outside the new dates, amend_stay_preview
	returns `billed_nights` with the exact credit and confirmation `token`;
	pass `confirm_reversal` (that token, plus `pin` where the property
	requires a cashier PIN) so those unused nights are reversed atomically
	with the date change.

	A discounted stay's new nights take its discount and the discount rules
	again (discount_governance): a cut over the desk's limit or under the
	rate floor is signed off with supervisor_user + supervisor_pin.

	adults / children change the party the same way (the governed party
	change): the room is re-priced for it - unless the stay holds a fixed
	rate, which keeps its room rate (OPERA) - and the discount rules run
	again, with the same sign-off.

	rate_plan moves the stay to another plan (OPERA Stay Details), re-priced
	the same way. A Complimentary or House Use plan is signed off with
	supervisor_user + supervisor_pin when that manager can approve it, else
	with comp_supervisor_user + comp_supervisor_pin (comp_rate_governance)."""
	def _run():
		doc = frappe.get_doc("Reservation", reservation)
		from kamra.crs import assert_property_access
		assert_property_access(doc.property)
		party = _party(adults, children)
		plan = _plan_change(doc, rate_plan, check_in_date=check_in_date, check_out_date=check_out_date)
		allow_finance_save = False
		if not frappe.has_permission("Reservation", "write", doc=doc):
			from kamra import stay_window
			from kamra.authz import role_label
			allowed = ", ".join(role_label(r) for r in ("Front Desk", "Kamra Agent"))
			orig_in, orig_out = doc.check_in_date, doc.check_out_date
			if (
				staff_beneficiary is not None
				or party
				or plan
				or getdate(check_in_date) < getdate(orig_in)
				or getdate(check_out_date) > getdate(orig_out)
				or stay_window.is_pure_extension(orig_in, orig_out, check_in_date, check_out_date)
			):
				frappe.throw(
					f"Not permitted - needs one of: {allowed}.",
					frappe.PermissionError,
				)
			sw_plan = stay_window.plan(
				doc,
				check_in_date,
				check_out_date,
				old_check_in=orig_in,
				old_check_out=orig_out,
			)
			has_finance_scope = bool(
				sw_plan
				and (
					(sw_plan.get("requires") or {}).get("supervisor")
					or any(b.get("code") == "KMR-STAY-003" for b in (sw_plan.get("blocked") or []))
				)
			)
			if not has_finance_scope:
				frappe.throw(
					f"Not permitted - needs one of: {allowed}.",
					frappe.PermissionError,
				)
			allow_finance_save = True
		_discount_sign_off(doc, supervisor_user, supervisor_pin)
		if staff_beneficiary is not None:
			doc.staff_beneficiary = staff_beneficiary
		_comp_sign_off(doc, comp_supervisor_user, comp_supervisor_pin)
		_restriction_sign_off(doc, restriction_supervisor_user, restriction_supervisor_pin, restriction_override_reason, restriction_override_violations)
		return _amend_dates(
			doc, check_in_date, check_out_date, confirm_price,
			party=party,
			plan=plan,
			confirm_reversal=confirm_reversal, pin=pin,
			reversal_supervisor_user=reversal_supervisor_user,
			reversal_supervisor_pin=reversal_supervisor_pin,
			reversal_reason=reversal_reason,
			allow_finance_save=allow_finance_save,
		)

	return _with_snapshot_retry(_run)


def _amend_dates(doc, check_in_date: str, check_out_date: str,
                 confirm_price: int = 0, note: str = "", party: dict | None = None,
                 plan: dict | None = None, *, confirm_reversal: str | None = None,
                 pin: str | None = None, reversal_supervisor_user: str | None = None,
                 reversal_supervisor_pin: str | None = None,
                 reversal_reason: str | None = None,
                 allow_finance_save: bool = False) -> dict:
	"""amend_stay's writer, for callers that already checked access (the
	early check-out shortens a stay through it)."""
	if doc.status not in ("Confirmed", "Checked In", "Held", "Pending Payment"):
		frappe.throw("Only active reservations can be amended.")
	orig_in, orig_out = doc.check_in_date, doc.check_out_date
	old = f"{orig_in}→{orig_out}"
	old_party = f"{cint(doc.adults)}+{cint(doc.children)}"
	old_plan = doc.get("rate_plan")
	old_amount = float(doc.amount_after_tax or 0)
	sign = doc.flags.get("kamra_discount_supervisor") or {}
	ext = _prepare_stay_extension(
		doc,
		check_in_date,
		check_out_date,
		party=party,
		plan=plan,
		supervisor_user=sign.get("user"),
		supervisor_pin=sign.get("pin"),
	)
	_require_price_confirmation(
		_reprice_preview(doc, check_in_date=check_in_date,
		                 check_out_date=check_out_date, **(party or {}), **(plan or {})),
		confirm_price)
	from kamra import stay_window
	if not stay_window.is_pure_extension(orig_in, orig_out, check_in_date, check_out_date):
		sw_plan = stay_window.plan(
			doc,
			check_in_date,
			check_out_date,
			old_check_in=orig_in,
			old_check_out=orig_out,
		)
		if sw_plan:
			has_open_lines = any(
				not line.get("settled_elsewhere")
				for night in (sw_plan.get("nights") or [])
				for line in (night.get("lines") or [])
			)
			if has_open_lines:
				from kamra.authz import require_cashier_pin
				require_cashier_pin(doc.property, pin)
			doc.flags.kamra_stay_locked_folios = stay_window.lock_stay_folios(
				doc.name, prop=doc.property, share_group=doc.get("share_group_id"),
			)
	doc.flags.stay_reversal_path = True
	doc.flags.stay_reversal = {
		"token": confirm_reversal,
		"reason": reversal_reason or note,
		"supervisor_user": reversal_supervisor_user,
		"supervisor_pin": reversal_supervisor_pin,
	}
	if plan:
		doc.flags.kamra_rate_plan_change = True
	doc.save(ignore_permissions=allow_finance_save or bool(doc.flags.get("ignore_permissions")))
	rev = doc.flags.pop("kamra_stay_reversal_result", None)
	from kamra.savings import log_action
	discount_approver = (doc.flags.get("kamra_discount_governance") or {}).get("approver")
	# a move to a comp or house-use plan: who signed it off
	# (Reservation.log_comp_sign_off)
	comp_approver = doc.flags.get("kamra_comp_approver")
	rev_approver = (rev or {}).get("approver")
	approver = rev_approver or discount_approver or comp_approver
	after_snap = {}
	if rev:
		after_snap["stay_reversal"] = rev
	if ext.get("desk_agreed") and ext.get("added_nights"):
		after_snap["desk_agreed_extension"] = {
			"policy": ext["extension_rate_policy"],
			"added_nights": ext["added_nights"],
			"reason_code": ext["desk_agreed"].get("reason_code"),
			"note": ext["desk_agreed"].get("note"),
		}
	ext_note = (ext.get("desk_agreed") or {}).get("note") if ext.get("added_nights") else None
	log_action("amend_stay", "Reservation", doc.name, doc.property,
	           rationale=f"{old} → {check_in_date}→{check_out_date}; "
	                     + (f"party {old_party} → {cint(doc.adults)}+{cint(doc.children)}; "
	                        if party else "")
	                     + (f"rate plan {old_plan or 'none'} → {doc.rate_plan}; " if plan else "")
	                     + f"total {old_amount:,.2f} → "
	                     f"{float(doc.amount_after_tax or 0):,.2f}"
	                     + (" (new price confirmed)" if cint(confirm_price) else "")
	                     + (f"; extension policy {ext['extension_rate_policy']}"
	                        if ext.get("desk_agreed") and ext.get("added_nights") else "")
	                     + (f"; reversed {len(rev['nights'])} billed night(s) ({', '.join(rev['nights'])}), credit {rev['credit_total']}"
	                        if rev else "")
	                     + (f"; discount signed off by {discount_approver}"
	                        if discount_approver else "")
	                     + (f"; rate category signed off by {comp_approver}" if comp_approver else "")
	                     + (f"; {ext_note}" if ext_note and ext_note != note else "")
	                     + (f"; {note}" if note else ""),
	           **({"approver": approver} if approver else {}),
	           **({"after_snapshot": after_snap} if after_snap else {}),
	           strict=True)
	out = {"ok": True, "nights": doc.nights,
	       "previous_amount": old_amount,
	       "amount_after_tax": doc.amount_after_tax}
	if rev:
		out["reversed_nights"] = rev["nights"]
		out["reversed_credit"] = rev["credit_total"]
	return out


def _can_approve_charged_nights(user: str) -> bool:
	return bool({"Finance", "Hotel Admin"}.intersection(frappe.get_roles(user)))


def _charged_night_correction_amount(property, lines):
	deltas = {}
	for line in lines:
		gross = flt(line["amount"]) * (1 + flt(line["gst_rate"]) / 100)
		deltas[line["night"]] = deltas.get(line["night"], 0) + gross
	from kamra.ledger import _currency_places
	return round(sum(map(abs, deltas.values())), _currency_places(property))


def _can_sign_charged_nights_with_pin(property: str) -> bool:
	from kamra.authz import _pin_scope_allows, _property_company, approval_pin_state, doa_floor_bridge_active

	user = frappe.session.user
	if doa_floor_bridge_active() or not _pin_scope_allows(user, property, _property_company(property)):
		return False
	if not frappe.db.get_value("User", user, "enabled"):
		return False
	# Local supervisor verification requires a Cashier PIN row even when
	# the configured PIN store supplies the lock and enrollment status.
	state = approval_pin_state(user, bridge_active=False)
	return bool(state["has_pin"] and not state["must_reset"] and not state["locked"]
	            and frappe.db.exists("Cashier PIN", user))


def _can_self_approve_charged_nights(doc) -> bool:
	"""Can FolioView submit the correction with just the caller's credentials?"""
	from copy import deepcopy
	from kamra.approval_policy import gate, is_agent_origin
	from kamra.erp_bridge import UnexpectedResponseType
	from kamra.room_statistics import category_rules

	try:
		if is_agent_origin():
			return False
		employee_category = doc.get("rate_category") in category_rules(doc.property).require_employee_beneficiary
		discounted = doc.has_discount()
		if not employee_category and not discounted and gate(doc.property, "manager_resign", legacy_required=True).required:
			# The property always requires a PIN. No rate preview is needed here.
			return _can_sign_charged_nights_with_pin(doc.property)
		# Compare the rates the save would write, including posted nights for an
		# employee benefit. Requoting sets flags, so work on a copy.
		preview = deepcopy(doc)
		preview.flags.correct_charged_nights = True
		quote = preview.requote()
		rows = preview.quote_night_rows(quote)
		hold = preview.hold_charged_nights(rows, correct=True)
		amount = _charged_night_correction_amount(doc.property, hold["lines"])
		requires_pin = gate(doc.property, "manager_resign", legacy_required=True, amount_home=amount).required
		if requires_pin and not _can_sign_charged_nights_with_pin(doc.property):
			return False
		if employee_category and not preview.keeps_employee_benefit(doc, rows):
			if preview.get("rate_plan"):
				return False  # the changed benefit needs fresh plan sign-off
			# Validate the blank-plan benefit against the nights and room total the save uses.
			preview.set("night_rates", rows)
			preview.quote_snapshot = frappe.as_json(quote)
			preview.govern_rate_category(old=doc)
		if not discounted or preview.flags.get("kamra_room_pinned"):
			return True
		nights = _repriced_nights(preview, rows, preview.judged_nights(doc, rows))
		if not nights:
			return True
		gov = discount_governance(doc.property, doc.room_type, doc.rate_plan, nights,
		                          reason_code=doc.get("discount_reason"),
		                          fixed_held=doc.holds_manager_fixed_rate(), capability_only=True,
		                          correction_requires_pin=requires_pin)
	except (frappe.ValidationError, frappe.PermissionError, UnexpectedResponseType):
		return False
	return gov["can_self_approve"]


def _charged_night_correction_block(doc) -> str | None:
	from kamra.settings import get_setting
	if get_setting(doc.property, "charged_night_rate_change") != "Correct back-dated rates":
		return _("Correcting charged nights is off. Choose Correct back-dated "
		         "rates under Settings, Stay policies, Rate changes in house.")
	if not doc.get("auto_price") or not doc.room_type:
		return _("This stay is priced by hand; its rates are not re-quoted.")
	if doc.status not in ("Checked In", "Checked Out"):
		return _("Only a stay with charged nights can be corrected.")
	return None


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Finance", "Hotel Admin")
def correct_charged_nights(reservation: str, reason: str | None = None,
                           pin: str | None = None,
                           supervisor: str | None = None, dry_run: int = 0):
	"""Correct the rate of nights already charged, for a hotel that fixed a
	wrong tariff: each charged night whose rate differs from today's quote
	is reversed and posted again at that rate (both lines dated the business
	date, the night named in the description, each taxed at its own rate);
	nights still to come take the rate directly. Posted lines are never
	edited. Only when the property's rate-change policy is Correct
	back-dated rates; needs a reason and, when policy requires it, the PIN of the
	Finance / Hotel Admin approver (supervisor, default the caller). On a
	discounted stay the re-quote takes the discount rules again, and that
	approver signs them off too - a person other than the caller (an
	over-limit cut by a Finance user, any night at no charge). dry_run=1
	lists the nights without changing anything. Not an agent tool."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	ineligible = _charged_night_correction_block(doc)
	if ineligible:
		if cint(dry_run):
			return {"eligible": False, "requires_pin": True, "nights": [], "lines": 0,
			        "current_amount": float(doc.amount_after_tax or 0)}
		frappe.throw(ineligible)
	doc.flags.correct_charged_nights = True
	hold = doc.hold_charged_nights(doc.quote_night_rows(doc.requote()), correct=True)
	corrected = [n for n in hold["nights"] if n["action"] == "corrected"]
	summary = {"nights": corrected, "lines": len(hold["lines"]),
	           "current_amount": float(doc.amount_after_tax or 0)}
	from kamra import approval_policy
	amount_home = _charged_night_correction_amount(doc.property, hold["lines"])
	g = approval_policy.gate(doc.property, "manager_resign", legacy_required=True, amount_home=amount_home)
	if cint(dry_run):
		return {**summary, "eligible": bool(corrected), "requires_pin": g.required}
	if not corrected:
		frappe.throw(_("Every charged night already has the current rate."))
	if not (reason or "").strip():
		frappe.throw(_("A correction needs a reason. It goes on the record."))
	from kamra.authz import verify_supervisor
	if g.reason == "agent_origin":
		frappe.throw(_("Correcting charged nights needs a manager at the hotel screen."), frappe.PermissionError)
	approver = frappe.session.user
	if g.required or supervisor or pin:
		approver = verify_supervisor(doc.property, supervisor or approver, pin)
	# a folio correction: Finance or Hotel Admin only, whatever other roles
	# a supervisor list may grow to (the POS's F&B Manager, say)
	if not _can_approve_charged_nights(approver):
		frappe.throw(_("{0} cannot approve this. A rate correction needs a "
		               "Finance or Hotel Admin user.").format(approver),
		             frappe.PermissionError)
	# the re-quote takes a discounted stay's discount rules again on the
	# nights still to come: the correction's approver signs them off, never
	# the person correcting (maker-checker, as amend_stay / move_reservation)
	if g.waived and not (supervisor or pin):
		approval_policy.record_waiver(g, property=doc.property, action="correct_charged_nights",
			reference_doctype="Reservation", reference_name=doc.name, reason_code=None, reason=reason,
			amount=amount_home, after={"approver": approver})
	_discount_sign_off(doc, approver if pin else None, pin)
	doc.rate_lock_key = None  # re-quote, so the save runs the correction
	# Finance has no write on Reservation; the gate is this endpoint
	doc.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action("correct_charged_nights", "Reservation", doc.name, doc.property,
	           rationale=f"{reason.strip()}; approved by {approver}; "
	                     + ", ".join(f"{n['date']} {n['charged']:,.2f} to {n['new']:,.2f}"
	                                 for n in corrected)
	                     + f"; total {summary['current_amount']:,.2f} to "
	                       f"{float(doc.amount_after_tax or 0):,.2f}")
	return {**summary, "ok": True, "amount_after_tax": doc.amount_after_tax}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def set_late_arrival(reservation: str, late_arrival: int = 1,
                     eta: str | None = None):
	"""Flag (or unflag) a confirmed arrival as arriving late, optionally with
	the ETA the guest gave. With the property's late-arrival protection on,
	the night audit holds a flagged arrival as Due In instead of marking it
	a no-show; the next audit decides."""
	doc = frappe.get_doc("Reservation", reservation)
	from kamra.crs import assert_property_access
	assert_property_access(doc.property)
	if doc.status != "Confirmed":
		frappe.throw(_("Only an arrival that has not checked in can be flagged late."))
	values = {"late_arrival": 1 if cint(late_arrival) else 0}
	if eta is not None:
		values["eta"] = (eta or "").strip()[:60] or None
	frappe.db.set_value("Reservation", doc.name, values)
	from kamra.savings import log_action
	log_action("late_arrival", "Reservation", doc.name, doc.property,
	           rationale=(f"{doc.name} flagged late arrival"
	                      if values["late_arrival"] else
	                      f"{doc.name} late-arrival flag cleared")
	                     + (f" · ETA {values['eta']}" if values.get("eta") else ""))
	return {"ok": True, **values}


def _sellable_room_types(property: str, room_type_names: list[str]) -> set[str]:
	"""Room types that have at least one physical room or active sellable unit."""
	if not room_type_names:
		return set()
	from kamra.siu.availability import has_active_sius
	with_rooms = set(frappe.get_all(
		"Room",
		filters={"property": property, "room_type": ("in", list(room_type_names))},
		pluck="room_type",
	))
	return {rt for rt in room_type_names if rt in with_rooms or has_active_sius(property, rt)}


def _plan_uses_tariff_list(plan_name: str | None, plans: list[dict]) -> bool:
	"""True when `plan_name` (or an ancestor via base_rate_plan) carries a governed tariff price list."""
	if not plan_name:
		return False
	by_name = {p.get("name"): p for p in plans if p.get("name")}
	seen: set[str] = set()
	current = plan_name
	while current and current not in seen and len(seen) < 8:
		seen.add(current)
		row = by_name.get(current)
		if row is None and hasattr(frappe, "db") and hasattr(frappe.db, "get_value"):
			row = frappe.db.get_value(
				"Rate Plan",
				current,
				["name", "custom_tariff_price_list", "base_rate_plan"],
				as_dict=True,
			) or {}
		if not row:
			return False
		if row.get("custom_tariff_price_list"):
			return True
		current = row.get("base_rate_plan")
	return False


def _default_booking_room_type(
	property: str,
	sellable_types: list[dict],
	default_plan: str | None,
	plans: list[dict],
	pricing_date: str | None,
) -> str | None:
	"""Select the booking dialog's default room type (P2-01 / P2-2 / P3-7).

	Until OD-9 adds Room Type.inventory_class, picks purely from the default
	plan's priced room types (cheapest priced type on the default plan),
	falling back to `sellable_types[0]` (cheapest base_price per #549) when
	the default plan has no governed tariffs or none are priced. Zero hardcoded
	room-type name regexes or bed_type priority jumps.
	"""
	if not sellable_types:
		return None
	if len(sellable_types) == 1:
		return sellable_types[0]["name"]

	if default_plan and pricing_date and _plan_uses_tariff_list(default_plan, plans):
		try:
			from kamra.pricing import ContractRateRefused, contract_list_nightly
		except Exception:
			contract_list_nightly = None
			ContractRateRefused = Exception
		if contract_list_nightly is not None:
			directory: dict = {}
			priced: list[tuple[float, float, str, str]] = []
			before_msg = len(getattr(getattr(frappe, "local", None), "message_log", None) or [])
			for rt in sellable_types:
				adults = max(1, min(2, int(rt.get("adults_capacity") or 2)))
				try:
					res = contract_list_nightly(
						property, rt["name"], default_plan, pricing_date, adults, directory=directory
					)
				except ContractRateRefused:
					msg_log = getattr(getattr(frappe, "local", None), "message_log", None)
					if isinstance(msg_log, list) and len(msg_log) > before_msg:
						del msg_log[before_msg:]
					continue
				except Exception:
					msg_log = getattr(getattr(frappe, "local", None), "message_log", None)
					if isinstance(msg_log, list) and len(msg_log) > before_msg:
						del msg_log[before_msg:]
					priced = []
					break
				if res is None:
					break
				_, nightly = res
				priced.append(
					(
						float(nightly),
						float(rt.get("base_price") or 0),
						str(rt.get("room_type_name") or rt["name"]),
						rt["name"],
					)
				)
			if priced:
				priced.sort(key=lambda item: (item[0], item[1], item[2]))
				return priced[0][3]

	return sellable_types[0]["name"]


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def booking_options(property: str, date: str | None = None):
	"""Everything the booking form needs to render its dropdowns."""
	from kamra.channel_manager import channel_commission_pcts
	from kamra.rates import all_active_plans_use_tariffs, booking_default_plan, picker_currency
	from kamra.settings import get_setting
	from kamra.rate_plan_eligibility import plan_sells_stay
	plan_fields = ["name", "rate_plan_name", "code", "is_default", "discount_eligible", "rate_category", "stay_type", "billing_basis"]
	meta = frappe.get_meta("Rate Plan")
	if meta.has_field("custom_tariff_price_list"):
		plan_fields.extend(("custom_tariff_price_list", "base_rate_plan"))
	if meta.has_field("currency"):
		plan_fields.append("currency")
	plan_fields.extend(k for k in ("meal_plan_policy", "default_meal_plan") if meta.has_field(k))
	plans = frappe.get_all(
		"Rate Plan", filters={"property": property, "disabled": 0},
		fields=plan_fields,
		order_by="rate_plan_name asc, name asc")
	rt_fields = ["name", "room_type_code", "room_type_name", "base_price",
	             "adults_capacity", "children_capacity", "room_category",
	             "max_extra_beds"]
	all_room_types = frappe.get_all(
		"Room Type", filters={"property": property, "disabled": 0},
		fields=rt_fields,
		# cheapest first; name breaks ties so the dialog default is stable (#549)
		order_by="base_price asc, room_type_name asc",
	)
	companies = frappe.get_all("Corporate Account", filters={"disabled": 0},
	                           fields=["name", "company_name", "negotiated_rate_plan"])
	active_names = {p.name for p in plans}
	for plan in plans:
		plan.currency = picker_currency(plan)
		plan.meal_plan_policy = plan.get("meal_plan_policy") or "Guest Choice"
	# A chain-wide company can negotiate a sister property's plan with the same code.
	from kamra.pricing import negotiated_rate_plan
	for company in companies:
		if company.negotiated_rate_plan and company.negotiated_rate_plan not in active_names:
			company.negotiated_rate_plan = negotiated_rate_plan(property, company.name)
	raw_required = bool(get_setting(property, "rate_plan_required"))
	all_tariff = all_active_plans_use_tariffs(property, plans)
	default = booking_default_plan(property, plans, allow_sole=raw_required or all_tariff)
	agent_fields = ["name", "agent_name", "commission_pct"]
	if frappe.db.has_column("Travel Agent", "negotiated_rate_plan"):
		agent_fields.append("negotiated_rate_plan")
	agents = frappe.get_all("Travel Agent", filters={"disabled": 0}, fields=agent_fields, order_by="agent_name asc")
	from kamra.pricing import travel_agent_rate_plan
	for agent in agents:
		if agent.get("negotiated_rate_plan") and agent.negotiated_rate_plan not in active_names:
			agent.negotiated_rate_plan = travel_agent_rate_plan(property, agent.name)
	sellable = _sellable_room_types(property, [rt["name"] for rt in all_room_types])
	sellable_room_types = [rt for rt in all_room_types if rt["name"] in sellable]
	from kamra.authz import supervisors_for
	from kamra.fixed_rate import booking_options_for_rates
	from kamra.reservation_state import DEFAULT_HOLD_MINUTES, MAX_HOLD_MINUTES
	prop_policy = _booking_property_policy(property)
	pricing_date = prop_policy.get("business_date")
	if date:
		try:
			pricing_date = str(getdate(date))
		except Exception:
			pass
	default_rt = _default_booking_room_type(
		property, sellable_room_types, default, plans, pricing_date
	)
	return {
		**booking_options_for_rates(property),
		"hold_minutes": int(get_setting(property, "hold_minutes") or DEFAULT_HOLD_MINUTES),
		"hold_max_minutes": MAX_HOLD_MINUTES,
		"room_types": sellable_room_types,
		"default_room_type": default_rt,
		"meal_plans": frappe.get_all(
			"Meal Plan", filters={"property": property, "disabled": 0},
			fields=["name", "code", "label", "price_per_adult", "is_default"],
			order_by="price_per_adult asc",
		),
		"rate_plans": [{key: value for key, value in plan.items() if key not in
		                ("custom_tariff_price_list", "base_rate_plan")} for plan in plans],
		"default_plan": default,
		"default_plan_by_stay_type": {
			key: next((p.name for p in plans if p.name == default and plan_sells_stay(p, length)), None)
			for key, length in (("overnight", 1), ("day_use", 0))
		},
		"default_rate_plan": default,
		"all_active_plans_tariff": all_tariff,
		"rate_plan_required": raw_required,
		"companies": companies,
		"travel_agents": agents,
		"experiences": frappe.get_all(
			"Experience", filters={"property": property, "disabled": 0},
			fields=["name", "experience_name", "category", "price",
			        "gst_rate"],
			order_by="price asc",
		),
		"property": prop_policy,
		"checkin_room_readiness": prop_policy["checkin_room_readiness"],
		"requires_inspection": bool(prop_policy["requires_inspection"]),
		"room_readiness_supervisors": supervisors_for(property, exclude=frappe.session.user)
		if prop_policy["checkin_room_readiness"] == "Require ready" else [],
		"ota_channels": _ota_channels(property),
		"ota_commission": channel_commission_pcts(),
		# who may type a night's price on the booking screen (night_prices)
		"can_set_rate": _can_set_rate(),
		# the inline discount: who may give one, the desk's limit, the reasons
		**discount_options(property),
	}


def _refuse_taken_ota_ref(property: str, ota_ref: str | None,
                          group_booking: str | None = None) -> None:
	"""One OTA reference books once. The rooms of one multi-room booking
	share it (same group booking); any other booking with it is refused."""
	if not ota_ref:
		return
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	lock_property_for_inventory(property)
	rows = frappe.db.sql(
		"""SELECT name, group_booking FROM `tabReservation`
		   WHERE property = %s AND ota_ref = %s AND status != 'Cancelled'
		   FOR UPDATE""",
		(property, ota_ref), as_dict=True)
	for r in rows:
		if not group_booking or r.group_booking != group_booking:
			frappe.throw(_("OTA booking {0} is already reservation {1}.").format(
				ota_ref, r.name))


def _ota_channels(property: str) -> list[str]:
	"""The common OTAs, then any other site this property has booked through."""
	from kamra.channel_manager import OTA_CHANNELS
	used = frappe.get_all("Reservation", filters={
		"property": property, "source": "OTA", "channel": ["is", "set"]},
		pluck="channel", distinct=True, limit=50)
	return OTA_CHANNELS + sorted({c for c in used if c not in OTA_CHANNELS})


def _booking_property_policy(property: str) -> dict:
	"""Property policy fields for the booking dialog — never null strings."""
	from kamra.checkin import room_readiness_policy
	from kamra.no_show import property_now

	prop = frappe.db.get_value(
		"Property", property,
		["sell_message", "free_cancel_days", "cancellation_fee",
		 "no_show_charge", "deposit_pct", "country", "pets_allowed",
		 "pet_charge", "pet_charge_basis", "checkin_time", "checkout_time",
		 "business_date", "checkin_room_readiness"],
		as_dict=True,
	) or {}
	readiness = room_readiness_policy(property)
	local_now = property_now(property)
	prop["local_datetime"] = local_now.isoformat()
	prop["business_date"] = str(prop.get("business_date") or local_now.date())
	prop["checkin_room_readiness"] = prop.get("checkin_room_readiness") or readiness["policy"]
	prop["requires_inspection"] = int(readiness["requires_inspection"])
	# the property's standard times: the booking dialog offers them as the
	# arrival and departure time of an overnight stay
	prop["checkin_time"] = str(prop.get("checkin_time") or "14:00")[:5]
	prop["checkout_time"] = str(prop.get("checkout_time") or "11:00")[:5]
	prop["pets_allowed"] = int(prop.get("pets_allowed") or 0)
	prop["pet_charge"] = float(prop.get("pet_charge") or 0)
	prop["pet_charge_basis"] = prop.get("pet_charge_basis") or "Per stay"
	prop["cancellation_fee"] = prop.get("cancellation_fee") or "None"
	prop["no_show_charge"] = prop.get("no_show_charge") or "None"
	prop["free_cancel_days"] = int(prop.get("free_cancel_days") or 0)
	prop["deposit_pct"] = float(prop.get("deposit_pct") or 0)
	prop["sell_message"] = prop.get("sell_message") or ""
	# drives the dial-code prefix on guest phone inputs
	from kamra.localization import resolve_country
	prop["country"] = resolve_country(property, prop)
	return prop


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def get_quote(property: str, room_type: str, check_in_date: str,
              check_out_date: str, adults: int = 2, children: int = 0,
              meal_plan: str | None = None, rate_plan: str | None = None,
              voucher_code: str | None = None,
              over_capacity_charge: float = 0, pets: int = 0,
              company: str | None = None,
              check_in_time: str | None = None,
              check_out_time: str | None = None,
              night_prices=None, extra_beds: int = 0,
              discount_type: str | None = None, discount_value: float = 0,
              discount_currency: str | None = None,
              discount_reason: str | None = None, night_discounts=None,
              fixed_rate: int = 0, supervisor_pin: str | None = None,
              supervisor_user: str | None = None, travel_agent: str | None = None,
              group_booking: str | None = None, reservation: str | None = None, staff_beneficiary: str | None = None,
              fixed_rate_amount=None, fixed_rate_currency=None, fixed_rate_basis=None,
              fixed_rate_reason_code: str | None = None,
              fixed_rate_confirm_variance: int = 0, confirm_rate_variance: int = 0):
	"""Price a stay. With a company and no rate plan, the company's
	negotiated plan applies - the same plan create_booking stores.
	check_in_time / check_out_time price an hourly or block day-use plan.

	night_prices ([{date, price}], a Revenue Manager / Hotel Admin only)
	prices those nights at the typed figure - tax included when the
	property's rates include tax - and the rest at the rate card. A voucher,
	rate plan, long-stay discount or holiday package with typed nights is
	refused.

	discount_type / discount_value / discount_reason / night_discounts
	price the desk's discount the way create_booking will, and
	discount_governance says what booking it takes (the effective %, the
	front desk's limit, whether a supervisor signs it off). A quote never
	checks a PIN: supervisor_user / supervisor_pin are accepted so a booking
	screen can send one payload, and ignored."""
	from kamra.booking_refs import resolve_meal_plan, resolve_rate_plan, resolve_room_type
	from kamra.pricing import ContractRateRefused, quote_display_fields, quote_with_contract, resolve_booking_rate_plan

	# agents name things the way staff do ("Deluxe", "breakfast"); resolve
	# to IDs at this property or refuse with the valid options
	room_type = resolve_room_type(property, room_type)
	meal_plan = resolve_meal_plan(property, meal_plan)
	rate_plan = resolve_rate_plan(property, rate_plan)
	if fixed_rate_amount is not None:
		from kamra.fixed_rate import check_inputs
		check_inputs(property, locals())
	typed = _check_night_prices(
		property, room_type, check_in_date, check_out_date, night_prices,
		voucher_code=voucher_code, rate_plan=rate_plan, company=company,
		group_booking=group_booking, travel_agent=travel_agent)
	if not typed:
		rate_plan = resolve_booking_rate_plan(
			property, room_type, check_in_date, check_out_date,
			rate_plan=rate_plan, company=company, travel_agent=travel_agent,
			adults=int(adults), children=int(children), extra_beds=extra_beds,
			group_booking=group_booking, reservation=reservation,
		)
	if rate_plan:
		from kamra.rate_plan_eligibility import resolve_plan_meal_plan
		meal_plan = resolve_plan_meal_plan(property, rate_plan, meal_plan, strict=True)
	try:
		if fixed_rate_amount is not None:
			from kamra.authz import supervisors_for
			from kamra.fixed_rate import plan_fixed_rate
			q, _gate = plan_fixed_rate(
				property, room_type, rate_plan, check_in_date, check_out_date, amount=fixed_rate_amount,
				reason_code=fixed_rate_reason_code, currency=fixed_rate_currency, basis=fixed_rate_basis,
				adults=adults, children=children,
				meal_plan=meal_plan, company=company, group_booking=group_booking, pets=int(pets or 0),
				over_capacity_charge=float(over_capacity_charge or 0), check_in_time=check_in_time,
				check_out_time=check_out_time, extra_beds=extra_beds)
			q["fixed_rate"]["supervisors"] = [] if _can_set_rate() else supervisors_for(
				property, exclude=frappe.session.user)
			q["fixed_rate_preview"] = q["fixed_rate"]
		else:
			q = quote_with_contract(property, room_type, check_in_date, check_out_date,
			                        int(adults), int(children), meal_plan or None,
			                        rate_plan or None, voucher_code or None,
			                        over_capacity_charge=float(over_capacity_charge or 0),
			                        pets=int(pets or 0), company=company or None,
			                        group_booking=group_booking, reservation=reservation,
			                        check_in_time=check_in_time or None, check_out_time=check_out_time or None,
			                        extra_beds=extra_beds,
			                        night_prices=[{"date": d, "price": str(p)} for d, p in typed.items()],
			                        discount_type=discount_type or None,
			                        discount_value=discount_value,
			                        discount_currency=discount_currency,
			                        night_discounts=night_discounts)
	except ContractRateRefused as exc:
		frappe.throw(str(exc))
	if discount_type or night_discounts not in (None, "", [], {}):
		q["discount_governance"] = discount_governance(
			property, room_type, q.get("rate_plan"), q["nightly"],
			reason_code=discount_reason, fixed_rate=fixed_rate)
	# a Complimentary or House Use plan: who signs the booking off
	from kamra.restrictions import evaluate_stay_restrictions, restriction_authority
	q["restriction"] = {
		**evaluate_stay_restrictions(property, room_type, check_in_date, check_out_date, rate_plan),
		**restriction_authority(property, include_policy=True),
	}
	q["comp_governance"] = comp_rate_governance(property, q.get("rate_plan") or rate_plan,
	                                            staff_beneficiary=staff_beneficiary)
	prop = frappe.get_cached_doc("Property", property)
	inclusive = bool(cint(prop.get("rates_include_tax")))
	q.update(quote_display_fields(
		prop, q["amount_after_tax"] if inclusive else q["amount_before_tax"], q["room_levy"],
		currency=q["currency"], inclusive=inclusive, include_basis=True,
	))
	q["cancellation"] = cancellation_outlook(property, room_type, check_in_date, check_out_date)
	return q


def _fee_label(basis: str) -> str:
	"""'First Night' -> 'the first night'; '50% of stay' -> '50% of the stay'."""
	if "%" in basis:
		return basis.replace("of stay", "of the stay")
	return f"the {basis.lower()}"


def cancellation_outlook(property: str, room_type: str, check_in_date: str,
                         check_out_date: str) -> dict:
	"""The cancellation terms a quote can promise, decided by the same rules
	cancellation_preview applies when someone actually cancels (season,
	tiers, then the single free window) - evaluated from today, so a window
	that has already closed is never offered as a future date.

	free_now: cancelling today costs nothing. free_until: the last date that
	is still free (None while free_now means free right up to arrival)."""
	from frappe.utils import add_days, date_diff

	from kamra.pricing import stay_season_rules

	days_now = date_diff(check_in_date, nowdate())
	rules = stay_season_rules(property, check_in_date, check_out_date,
	                          room_type)
	if rules["non_refundable"]:
		return {"free_now": False, "free_until": None,
		        "fee_basis": "100% of stay",
		        "fee_label": _fee_label("100% of stay"),
		        "non_refundable_season": rules["season"]
		        or "Non-refundable dates"}

	def charge(d: int) -> tuple[bool, str]:
		"""(charged?, basis) for a cancellation d days before arrival -
		the branch _cancellation_terms takes."""
		tier = cancellation_tier_for(property, d)
		if tier:
			return tier["charge_pct"] > 0, f"{tier['charge_pct']:g}% of stay"
		policy = frappe.db.get_value(
			"Property", property, ["free_cancel_days", "cancellation_fee"],
			as_dict=True)
		basis = policy.cancellation_fee or "None"
		inside = d < int(policy.free_cancel_days or 0)
		return inside and basis != "None", basis

	charged_now, basis_now = charge(days_now)
	if charged_now:
		return {"free_now": False, "free_until": None,
		        "fee_basis": basis_now, "fee_label": _fee_label(basis_now),
		        "non_refundable_season": None}

	# free today: walk towards arrival to the first day that costs. Charges
	# only change where a tier band starts or where the free window ends,
	# so those are the only days worth asking about.
	free_days = int(frappe.db.get_value(
		"Property", property, "free_cancel_days") or 0)
	tiers = frappe.get_all(
		"Cancellation Tier",
		filters={"parenttype": "Property", "parentfield": "cancellation_tiers",
		         "parent": property},
		pluck="days_before")
	edges = {int(t or 0) - 1 for t in tiers} | {free_days - 1, -1}
	for d in sorted((e for e in edges if e < days_now), reverse=True):
		charged, basis = charge(d)
		if charged:
			last_free = add_days(check_in_date, -(d + 1))
			return {"free_now": True, "free_until": str(last_free),
			        "fee_basis": basis, "fee_label": _fee_label(basis),
			        "non_refundable_season": None}
	return {"free_now": True, "free_until": None, "fee_basis": "None",
	        "fee_label": "", "non_refundable_season": None}


def _phone_for(raw: str | None, property: str | None) -> str:
	"""A phone read with the property's country (kamra.phone): E.164, or as
	typed when it can't be read. Blank stays blank."""
	from kamra import phone as phone_mod
	return phone_mod.for_property(raw, property)[0]


def _find_or_create_guest(guest_name: str, phone: str | None,
                          property: str | None = None, where: str = "a booking"):
	# read with the property's country (#468). A local number is stored as
	# E.164; one already written with + is kept as written. A number that
	# can't be read is kept as typed and flagged - never refused.
	from kamra import phone as phone_mod
	typed = (phone or "").strip()
	phone, problem = phone_mod.for_property(typed, property)
	if phone:
		# a profile saved before numbers were normalised, or stored as
		# E.164, still matches a spaced or local writing of the same number
		existing = frappe.db.get_value("Guest", {"phone": phone_mod.matching(typed, property)})
		if existing:
			return existing
	return _insert_booking_guest(guest_name, phone, problem, property, where)


def _insert_booking_guest(guest_name, phone, problem, property, where):
	from kamra import phone as phone_mod
	parts = guest_name.strip().split(" ", 1)
	# the likely nationality follows the property's country, not India's
	from kamra.localization import pack_for
	nationality = getattr(pack_for(property), "DEFAULT_NATIONALITY", None) \
		if property else None
	guest = frappe.get_doc({
		"doctype": "Guest",
		"first_name": parts[0],
		"last_name": parts[1] if len(parts) > 1 else "",
		"phone": phone or None,
		"nationality": nationality or None,
	}).insert(ignore_permissions=True)
	phone_mod.flag(problem, "Guest", guest.name, property, where)
	return guest.name


def _guest_for_row(guest_name: str, phone: str | None, property: str | None = None) -> str:
	return _resolve_row_guest(guest_name, phone, property)[0]


def _resolve_row_guest(guest_name: str, phone: str | None, property: str | None) -> tuple[str, bool]:
	"""Reuse a matching profile, or insert one and report that this call owns its creation."""
	from kamra import phone as phone_mod
	typed = (phone or "").strip()
	normalized, problem = phone_mod.for_property(typed, property)
	if normalized:
		same = frappe.db.get_value("Guest", {
			"phone": phone_mod.matching(typed, property), "full_name": guest_name.strip(),
		}, "name")
		if same:
			return same, False
	return _insert_booking_guest(guest_name, normalized, problem, property, "a booking"), True


def _blacklist_gate(guest: str, property: str, override_reason: str | None):
	"""A blacklisted guest is refused unless a Hotel Admin confirms with a
	reason. The override is scoped to this guest for this request only and
	is logged; Reservation.validate_blacklist still refuses everyone else."""
	flagged, reason = frappe.db.get_value(
		"Guest", guest, ["blacklisted", "blacklist_reason"]) or (0, None)
	if not flagged:
		return
	override_reason = (override_reason or "").strip()
	if not override_reason:
		return  # validate_blacklist refuses with the standing reason
	if not _is_admin():
		frappe.throw(_("Only a Hotel Admin can book a blacklisted guest."),
		             frappe.PermissionError)
	frappe.flags.kamra_blacklist_override = guest
	from kamra.savings import log_action
	log_action(
		action_type="blacklist_override",
		reference_doctype="Guest",
		reference_name=guest,
		property=property,
		rationale=f"Booked despite blacklist ({reason or 'no reason'}): {override_reason}",
	)


# How long an identical agent booking counts as a retry of the first one.
from kamra.reservation_state import AGENT_DUPLICATE_WINDOW_MINUTES  # noqa: E402


def agent_channel() -> str | None:
	"""The channel of the agent tool call running now ("MCP" from the MCP
	registry, "Chat" from the in-app copilot), or None for a human caller.

	frappe.flags.kamra_agent_call holds the channel name; a bare True (an
	older caller) still counts as an agent call, logged as "API"."""
	flag = getattr(frappe.flags, "kamra_agent_call", None)
	if not flag:
		return None
	return flag if isinstance(flag, str) else "API"


def _booking_result(doc) -> dict:
	"""create_booking's response for a reservation document."""
	return {
		"reservation": doc.name,
		"room": doc.room,
		"room_number": frappe.db.get_value("Room", doc.room, "room_number") if doc.room else None,
		"guest": doc.guest,
		"amount_after_tax": doc.amount_after_tax,
		"discount": doc.discount_amount,
		"status": doc.status,
	}


def _booking_replay(reservation: str) -> dict:
	"""create_booking's response for a booking that already exists."""
	out = _booking_result(frappe.get_doc("Reservation", reservation))
	out["idempotent_replay"] = 1
	return out


def _collapse(value) -> str:
	"""Trimmed, inner whitespace collapsed - how two spellings of one name
	are compared."""
	return " ".join(str(value or "").split())


def _assert_key_matches(reservation: str, key: str, room_type: str,
                        check_in_date: str, check_out_date: str, *,
                        guest: str | None, guest_name: str | None,
                        phone: str | None) -> None:
	"""An idempotency_key replays only the booking it was first used for.
	The same key on a different stay or guest is a caller bug: refuse it
	rather than hand back someone else's reservation as a success."""
	r = frappe.db.get_value(
		"Reservation", reservation,
		["room_type", "check_in_date", "check_out_date", "guest", "guest_name",
		 "property"],
		as_dict=True)
	same_stay = (r.room_type == room_type
	             and getdate(r.check_in_date) == getdate(check_in_date)
	             and getdate(r.check_out_date) == getdate(check_out_date))
	if guest:
		same_guest = r.guest == guest
	else:
		# the stored name comes from the guest profile; a phone match covers
		# a profile found by phone under a different spelling. Compare the
		# canonical number: storage keeps a leading + as written and stores
		# a local number as E.164.
		from kamra import phone as phone_mod
		stored = frappe.db.get_value("Guest", r.guest, "phone") if r.guest else None
		region = phone_mod.region_for(r.property)
		same_guest = (
			_collapse(r.guest_name).casefold() == _collapse(guest_name).casefold()
			or bool(phone and str(phone).strip() and stored and
			        phone_mod.canonical(stored, region)
			        == phone_mod.canonical(phone, region)))
	if not (same_stay and same_guest):
		frappe.throw(
			_("This idempotency_key ({0}) was already used for a different "
			  "booking ({1}: {2}, {3} to {4}, {5}). Use a new key for a new "
			  "booking.").format(key, reservation, r.room_type,
			                     r.check_in_date, r.check_out_date,
			                     r.guest_name or r.guest),
			title=_("Idempotency key already used"))


def _recent_agent_duplicate(property: str, room_type: str, check_in_date: str,
                            check_out_date: str, *, guest: str | None,
                            guest_name: str | None, phone: str | None,
                            meal_plan: str | None, rate_plan: str | None,
                            adults: int, children: int,
                            waitlist: int = 0) -> str | None:
	"""A reservation identical to this one (same guest, property, room type,
	dates, meal plan, rate plan and party size) created within the duplicate
	window - or None. Only live stays count (a waitlist call matches only
	Waitlist stays): an Inquiry or a cancelled booking is not a retry.

	The guest is matched by profile when given, else by phone, else by the
	name (trimmed, whitespace collapsed; the column collation ignores case):
	without a phone every call creates a new guest profile, so the profile
	alone can't catch a retry."""
	from frappe.utils import add_to_date

	from kamra.reservation_state import LIVE_STATUSES

	since = add_to_date(now_datetime(), minutes=-AGENT_DUPLICATE_WINDOW_MINUTES)
	conds = ["r.property = %(property)s", "r.room_type = %(room_type)s",
	         "r.check_in_date = %(ci)s", "r.check_out_date = %(co)s",
	         "r.creation >= %(since)s",
	         "IFNULL(r.meal_plan, '') = %(meal_plan)s",
	         "IFNULL(r.rate_plan, '') = %(rate_plan)s",
	         "r.adults = %(adults)s", "r.children = %(children)s"]
	values = {"property": property, "room_type": room_type,
	          "ci": getdate(check_in_date), "co": getdate(check_out_date),
	          "since": since, "meal_plan": meal_plan or "",
	          "rate_plan": rate_plan or "", "adults": int(adults or 0),
	          "children": int(children or 0)}
	if waitlist:
		conds.append("r.status = 'Waitlist'")
	else:
		conds.append("r.status IN %(live)s")
		values["live"] = LIVE_STATUSES
	if guest:
		conds.append("r.guest = %(guest)s")
		values["guest"] = guest
	elif phone and str(phone).strip():
		# storage keeps a leading + as written and stores a local number as
		# E.164, so a retry matches every form of that number
		from kamra import phone as phone_mod
		conds.append("g.phone IN %(phones)s")
		values["phones"] = tuple(phone_mod.matching(phone, property)[1])
	elif _collapse(guest_name):
		conds.append(
			"REGEXP_REPLACE(TRIM(r.guest_name), '[[:space:]]+', ' ') = %(gname)s")
		values["gname"] = _collapse(guest_name)
	else:
		return None
	rows = frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- conds holds only fixed SQL fragments written above; every value is bound through `values`
		f"""SELECT r.name FROM `tabReservation` r
		JOIN `tabGuest` g ON g.name = r.guest
		WHERE {' AND '.join(conds)}
		ORDER BY r.creation DESC LIMIT 1""",
		values,
	)
	return rows[0][0] if rows else None


def _stay_slot(check_in_date, check_out_date, t_in=None, t_out=None):
	"""Normalise a booking's planned times to HH:MM:SS (or None). A day-use
	slot must end after it starts - the room is only the guest's for those
	hours. End-of-day check-out '24:00' is valid."""
	def norm(v, *, allow_end_of_day: bool = False):
		if not v:
			return None
		parts = str(v).strip().split(":")
		try:
			h, m = int(parts[0]), int(parts[1] if len(parts) > 1 else 0)
		except ValueError:
			frappe.throw(_("Times are HH:MM, e.g. 10:00."))
		valid = (0 <= h <= 23 and 0 <= m <= 59) or (allow_end_of_day and h == 24 and m == 0)
		if not valid:
			frappe.throw(_("Times are HH:MM, e.g. 10:00."))
		return f"{h:02d}:{m:02d}:00"
	t_in, t_out = norm(t_in), norm(t_out, allow_end_of_day=True)
	if str(check_in_date) == str(check_out_date) and t_in and t_out \
			and t_out <= t_in:
		frappe.throw(_("A day-use slot must end after it starts."))
	return t_in, t_out


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def create_booking(property: str, room_type: str, check_in_date: str,
                   check_out_date: str, guest_name: str,
                   phone: str | None = None, adults: int = 2,
                   children: int = 0, meal_plan: str | None = None,
                   rate_plan: str | None = None,
                   voucher_code: str | None = None,
                   booking_type: str = "Individual",
                   company: str | None = None,
                   group_booking: str | None = None,
                   source: str = "Manual", assign_room: int = 1,
                   travel_agent: str | None = None,
                   booked_by_name: str | None = None,
                   booked_by_phone: str | None = None,
                   booker_relation: str | None = None,
                   contact_preference: str | None = None,
                   guest: str | None = None,
                   waitlist: int = 0,
                   addons=None,
                   guest_category: str | None = None,
                   stay_details=None,
                   instructions=None,
                   room: str | None = None,
                   status: str | None = None,
                   idempotency_key: str | None = None,
                   hold_expires_on: str | None = None,
                   over_capacity_reason: str | None = None,
                   over_capacity_guests: int = 0,
                   over_capacity_charge: float = 0,
                   check_in_time: str | None = None,
                   check_out_time: str | None = None,
                   blacklist_override_reason: str | None = None,
                   pets: int = 0,
                   credit_override_reason: str | None = None,
                   booked_via: str | None = None,
                   ota_ref: str | None = None,
                   ota_total: float = 0,
                   ota_commission_pct: float | None = None,
                   marketing_consent: int = 0,
                   market_segment: str | None = None,
                   night_prices=None,
                   discount_type: str | None = None,
                   discount_value: float = 0,
                   discount_currency: str | None = None,
                   discount_reason: str | None = None,
                   night_discounts=None,
                   fixed_rate: int = 0,
                   supervisor_pin: str | None = None,
                   supervisor_user: str | None = None,
                   discount_note: str | None = None,
                   comp_supervisor_user: str | None = None,
                   comp_supervisor_pin: str | None = None,
                   sellable_unit: str | None = None,
               restriction_override_reason: str | None = None, restriction_supervisor_user: str | None = None,
               restriction_supervisor_pin: str | None = None, restriction_override_violations=None, staff_beneficiary: str | None = None,
                   fixed_rate_amount=None, fixed_rate_currency=None, fixed_rate_basis=None,
                   fixed_rate_reason_code=None, fixed_rate_note=None, salutation=None,
                   fixed_rate_confirm_variance: int = 0, confirm_rate_variance: int = 0,
                   email: str | None = None):
	"""One-call booking: attach to an existing guest profile when given,
	else reuse a profile whose phone and full name both match (a
	blacklisted phone always resolves to its profile) / create one.
	Optional auto room assignment,
	voucher applied, price computed by the engine.

	waitlist=1 parks the stay with no room and status Waitlist - for dates
	that are sold out or restricted; promote it later when a room frees.

	status / idempotency_key / hold_expires_on support Instant public booking
	(ADR-006 / ADR-007). Desk callers leave them unset → Confirmed.

	Day use: check_out_date == check_in_date books a same-day stay, priced
	by the quote engine (one billable date). check_in_time / check_out_time
	(HH:MM) are its slot - they place it on the hourly tape and tell
	housekeeping when the room turns; on an overnight stay they are the
	ETA / ETD.

	A stay billed to a company on credit runs the property's credit check
	for its amount. The response includes any warning in `credit_warning`;
	a block refuses (CREDIT_BLOCKED) unless Finance or a Hotel Admin passes
	`credit_override_reason`, which is logged. Agents can't override.

	night_prices ([{date, price}]) books those nights at the figure the desk
	agreed (tax included when the property's rates include tax) and the rest
	at the rate card; the booking is then priced by hand (auto_price off),
	each typed night is locked in night_rates and logged. Only a Revenue
	Manager or Hotel Admin may; a voucher, rate plan, company plan, OTA
	total or group block rate with typed nights is refused.

	discount_type (Percent / Amount) + discount_value + discount_reason give
	the stay a desk discount off each night's room rate, on any rate plan
	that allows one (discount_eligible) - night_discounts sets Daily Details
	nights of their own. The rules are discount_governance's (the desk's
	limit; supervisor_user + supervisor_pin above it; fixed_rate is a Revenue
	Manager's / Hotel Admin's override of a plan that is not discountable).
	discount_note is the desk's optional free text beside the reason; it goes
	on the discount's audit row. Leaving them out books exactly as before."""
	return _create_booking(**locals())


def _create_booking(property: str, room_type: str, check_in_date: str,
                   check_out_date: str, guest_name: str,
                   phone: str | None = None, adults: int = 2,
                   children: int = 0, meal_plan: str | None = None,
                   rate_plan: str | None = None,
                   voucher_code: str | None = None,
                   booking_type: str = "Individual",
                   company: str | None = None,
                   group_booking: str | None = None,
                   source: str = "Manual", assign_room: int = 1,
                   travel_agent: str | None = None,
                   booked_by_name: str | None = None,
                   booked_by_phone: str | None = None,
                   booker_relation: str | None = None,
                   contact_preference: str | None = None,
                   guest: str | None = None,
                   waitlist: int = 0,
                   addons=None,
                   guest_category: str | None = None,
                   stay_details=None,
                   instructions=None,
                   room: str | None = None,
                   status: str | None = None,
                   idempotency_key: str | None = None,
                   hold_expires_on: str | None = None,
                   over_capacity_reason: str | None = None,
                   over_capacity_guests: int = 0,
                   over_capacity_charge: float = 0,
                   check_in_time: str | None = None,
                   check_out_time: str | None = None,
                   blacklist_override_reason: str | None = None,
                   pets: int = 0,
                   credit_override_reason: str | None = None,
                   booked_via: str | None = None,
                   ota_ref: str | None = None,
                   ota_total: float = 0,
                   ota_commission_pct: float | None = None,
                   marketing_consent: int = 0,
                   market_segment: str | None = None,
                   night_prices=None,
                   discount_type: str | None = None,
                   discount_value: float = 0,
                   discount_currency: str | None = None,
                   discount_reason: str | None = None,
                   night_discounts=None,
                   fixed_rate: int = 0,
                   supervisor_pin: str | None = None,
                   supervisor_user: str | None = None,
                   discount_note: str | None = None,
                   comp_supervisor_user: str | None = None,
                   comp_supervisor_pin: str | None = None,
                   sellable_unit: str | None = None,
               restriction_override_reason: str | None = None, restriction_supervisor_user: str | None = None,
               restriction_supervisor_pin: str | None = None, restriction_override_violations=None, staff_beneficiary: str | None = None,
                    *, _allow_walk_in_arrival: bool = False, _group_discounts=None,
                    fixed_rate_amount=None, fixed_rate_currency=None, fixed_rate_basis=None,
                    fixed_rate_reason_code=None, fixed_rate_note=None, salutation=None,
                    fixed_rate_confirm_variance: int = 0, confirm_rate_variance: int = 0,
                    email: str | None = None):
	from kamra.crs import assert_property_access
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.reservation_state import find_by_idempotency, lock_sius_for_booking
	assert_property_access(property)
	# Before the free-room read and the stay insert, so a second booking
	# waits and then sees this one.
	lock_property_for_inventory(property)
	check_in_time, check_out_time = _stay_slot(
		check_in_date, check_out_date, check_in_time, check_out_time)

	# names ("Deluxe", "Breakfast") or codes resolve to this property's IDs;
	# unknown / ambiguous values are refused with the valid options
	from kamra.booking_refs import (resolve_meal_plan, resolve_rate_plan,
	                                resolve_room_type)
	room_type = resolve_room_type(property, room_type)
	meal_plan = resolve_meal_plan(property, meal_plan)
	rate_plan = resolve_rate_plan(property, rate_plan)
	if not int(waitlist or 0) and not room and room_type not in _sellable_room_types(property, [room_type]):
		if frappe.db.exists("Room", {"property": property}):
			from kamra.kamra.doctype.reservation.reservation import InventoryRefused
			frappe.throw(_("{0} has no rooms configured.").format(room_type), exc=InventoryRefused)
	# refused here, before the guest or any inventory is touched
	if fixed_rate_amount is not None:
		from kamra.fixed_rate import check_inputs
		check_inputs(property, locals())
	typed = _check_night_prices(
		property, room_type, check_in_date, check_out_date, night_prices,
		voucher_code=voucher_code, rate_plan=rate_plan, company=company,
		ota_total=ota_total if booked_via else 0, group_booking=group_booking, travel_agent=travel_agent)
	# "MCP" / "Chat" while an agent tool call runs; its bookings are AI Agent
	# bookings whichever agent surface made them
	channel = agent_channel()
	if channel and source == "Manual":
		source = "AI Agent"

	# Booked via an OTA and keyed in from its email: tag the site and its
	# reference, and keep the price the OTA charged (as a channel manager
	# booking does). One reference books once. The OTA's commission is its
	# default % (its Travel Agent record of type OTA) unless the desk says.
	from kamra.channel_manager import (canonical_channel,
	                                   channel_commission_pcts,
	                                   lock_channel_rates, set_ota_commission)
	via = canonical_channel(booked_via)
	ota_ref = (ota_ref or "").strip() or None
	if via:
		source = "OTA"
		if ota_commission_pct in (None, ""):
			ota_commission_pct = channel_commission_pcts().get(via)
	_refuse_taken_ota_ref(property, ota_ref, group_booking)

	key = (idempotency_key or "").strip() or None
	if key:
		existing = find_by_idempotency(property, key)
		if existing:
			_assert_key_matches(existing, key, room_type, check_in_date,
			                    check_out_date, guest=guest,
			                    guest_name=guest_name, phone=phone)
			return _booking_replay(existing)

	from kamra.group_blocks import group_rate
	from kamra.pricing import (
		contract_rate,
		effective_rate_currency,
		normalize_discounts,
		property_currency,
		resolve_booking_rate_plan,
	)
	from kamra.settings import get_setting
	has_block_rate = bool(group_booking and float(group_rate(group_booking, room_type) or 0) > 0)
	parsed_stay = (
		frappe.parse_json(stay_details) if isinstance(stay_details, str) else stay_details
	)
	extra_beds_count = cint((parsed_stay or {}).get("extra_beds")) if isinstance(parsed_stay, dict) else 0
	rate_plan = resolve_booking_rate_plan(
		property, room_type, check_in_date, check_out_date,
		rate_plan=rate_plan, company=company, group_booking=group_booking, travel_agent=travel_agent,
		adults=int(adults), children=int(children), extra_beds=extra_beds_count,
		check_availability=not has_block_rate,
	)
	if rate_plan:
		from kamra.rate_plan_eligibility import resolve_plan_meal_plan
		meal_plan = resolve_plan_meal_plan(property, rate_plan, meal_plan, strict=True)
	# the desk's discount: resolved against the booking's effective rate currency
	# (WAERK) before any guest or inventory write; rules run on the priced nights
	rate_cur = effective_rate_currency(property, rate_plan=rate_plan)
	if rate_plan and rate_cur == property_currency(property):
		resolved_ct = contract_rate(
			property, room_type, rate_plan, check_in_date, check_out_date,
			int(adults), int(children), extra_beds_count, company=company, group_booking=group_booking,
		)
		if resolved_ct:
			rate_cur = effective_rate_currency(property, contract_tariff=resolved_ct[1], rate_plan=rate_plan)
	disc = normalize_discounts(
		discount_type, discount_value, night_discounts,
		check_in_date, check_out_date, property=property,
		discount_currency=discount_currency, rate_currency=rate_cur,
	)
	if disc and booked_via and flt(ota_total) > 0:
		frappe.throw(_("The OTA total already sets the price; it can't take a desk discount."))

	# An agent that retries a tool call (timeout, lost response, a model
	# that repeats itself) must not book the guest twice. Without a key,
	# an identical agent booking made moments ago is returned instead of a
	# second one. Desk bookings (several identical rooms for one party) are
	# never subject to this guard, nor are group pickups: several identical
	# rooms for one party is what a block is, and the block bounds it.
	if not key and not group_booking and (channel or source == "AI Agent"):
		recent = _recent_agent_duplicate(
			property, room_type, check_in_date, check_out_date,
			guest=guest, guest_name=guest_name, phone=phone,
			meal_plan=meal_plan, rate_plan=rate_plan,
			adults=int(adults or 0), children=int(children or 0),
			waitlist=int(waitlist or 0))
		if recent:
			from kamra.savings import log_action
			log_action(
				"agent_duplicate_booking_blocked", "Reservation", recent,
				property,
				rationale=(f"Identical booking for {guest_name} ({room_type} "
				           f"{check_in_date}→{check_out_date}) was already made "
				           f"in the last {AGENT_DUPLICATE_WINDOW_MINUTES} minutes; "
				           f"returned {recent} instead of booking again"),
				channel=channel or "API")
			out = _booking_replay(recent)
			out["duplicate_of_recent"] = 1
			out["note"] = (
				f"An identical booking ({recent}) was made in the last "
				f"{AGENT_DUPLICATE_WINDOW_MINUTES} minutes, so no new "
				"reservation was created. To book another identical room on "
				"purpose, call again with a new idempotency_key.")
			return out

	plan = None
	if fixed_rate_amount is not None:
		from kamra.fixed_rate import authorize, plan_fixed_rate, stamp
		quote, fixed_gate = plan_fixed_rate(
			property, room_type, rate_plan, check_in_date, check_out_date, amount=fixed_rate_amount,
			currency=fixed_rate_currency, basis=fixed_rate_basis, adults=adults, children=children,
			reason_code=fixed_rate_reason_code, meal_plan=meal_plan, company=company, group_booking=group_booking, pets=int(pets or 0),
			over_capacity_charge=float(over_capacity_charge or 0), check_in_time=check_in_time,
			check_out_time=check_out_time, extra_beds=extra_beds_count)
		plan = quote["fixed_rate"]
		fixed_gate, fixed_approver = authorize(
			property, plan, fixed_gate, fixed_rate_reason_code, fixed_rate_note, supervisor_user, supervisor_pin,
			confirm_rate_variance=cint(fixed_rate_confirm_variance) or cint(confirm_rate_variance),
		)

	guest_created = False
	if guest:
		if not frappe.db.exists("Guest", guest):
			frappe.throw(f"Guest profile {guest} not found.")
	else:
		# a phone already on another profile never replaces the typed name,
		# but a blacklisted profile's number still meets its blacklist
		from kamra import phone as phone_mod
		banned = phone and frappe.db.get_value(
			"Guest", {"phone": phone_mod.matching(phone, property), "blacklisted": 1})
		if banned:
			guest = banned
		else:
			guest, guest_created = _resolve_row_guest(guest_name, phone, property)
	_blacklist_gate(guest, property, blacklist_override_reason)
	if (salutation or "").strip():
		if not frappe.db.exists("Salutation", salutation):
			frappe.throw(_("Unknown salutation."))
	clean_email = (email or "").strip() or None
	if clean_email and not frappe.utils.validate_email_address(clean_email):
		frappe.throw(_("Enter a valid email address."))
	if guest_category:
		frappe.db.set_value("Guest", guest, "guest_category", guest_category)
		if guest_category == "VIP":
			frappe.db.set_value("Guest", guest, "vip", 1)

	voucher = None
	if voucher_code:
		from frappe.utils import date_diff

		from kamra.pricing import validate_voucher
		voucher = validate_voucher(
			property, voucher_code,
			date_diff(check_out_date, check_in_date),
		).name

	# a property can turn room assignment at booking off (Settings > Front Desk);
	# a room the caller named (a walk-in) is still honoured
	if not get_setting(property, "assign_room_on_booking"):
		assign_room = 0

	if not room and int(assign_room) and not int(waitlist or 0):
		# Serialize hybrid / SIU capacity before reading free rooms (ADR-007).
		lock_sius_for_booking(property, room_type)
		# a group pickup books against its own block, not general inventory
		free = available_rooms(property, room_type, check_in_date,
		                       check_out_date, group_booking=group_booking,
		                       for_assignment=1)
		if free and getdate(check_in_date) <= getdate(nowdate()):
			# arriving today: hand out a room nobody is still checked in to
			# before one whose guest departs today but has not left yet
			occupied = in_house_rooms(property)
			free = sorted(free, key=lambda r: r["name"] in occupied)
		# SIU path returns plain dicts; legacy SQL returns frappe._dict.
		room = free[0]["name"] if free else None
	elif not int(waitlist or 0):
		lock_sius_for_booking(property, room_type)

	effective_status = "Waitlist" if int(waitlist or 0) else (status or "Confirmed")
	if effective_status == "Held":
		from kamra.reservation_state import desk_hold_expiry

		hold_expires_on = desk_hold_expiry(property, hold_expires_on, check_in_date=check_in_date)

	doc = frappe.get_doc({
		"doctype": "Reservation",
		"property": property,
		"guest": guest,
		"room_type": room_type,
		"room": room,
		"sellable_unit": sellable_unit,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"adults": int(adults),
		"children": int(children),
		"pets": max(0, int(pets or 0)),
		"meal_plan": meal_plan or None,
		"rate_plan": rate_plan or None,
		"voucher": voucher,
		"booking_type": booking_type,
		# corporate business defaults to the Corporate segment
		"market_segment": market_segment or ("Corporate" if company else None),
		"company": company or None,
		"group_booking": group_booking or None,
		"source": source,
		"is_day_use": 1 if check_in_date == check_out_date else 0,
		"planned_check_in_time": check_in_time,
		"planned_check_out_time": check_out_time,
		"travel_agent": travel_agent or None,
		"booked_by_name": booked_by_name or None,
		# read with the property's country, like the guest's (#468); a CRS
		# leg copying an older itinerary's booker phone is read here too
		"booked_by_phone": _phone_for(booked_by_phone, property) or None,
		"booker_relation": booker_relation or None,
		"contact_preference": contact_preference
			or ("Booker" if booked_by_name else "Guest"),
		"auto_price": 1,
		"idempotency_key": key,
		"hold_expires_on": hold_expires_on or None,
	})
	if int(waitlist or 0):
		doc.status = "Waitlist"
	elif status:
		doc.status = status
	# an OTA total keyed in from the channel's email: the stay is billed at the
	# channel's own nights (lock_channel_rates), on every attempt
	ota_locked = bool(via and float(ota_total or 0) > 0)
	if via:
		doc.channel, doc.ota_ref = via, ota_ref
		if ota_locked:
			doc.auto_price = 0
			doc.amount_after_tax = float(ota_total)
			lock_channel_rates(doc, float(ota_total))
	elif doc.get("group_booking"):
		# a room picked up from a block bills the group's negotiated rate,
		# priced by the engine like any agreed rate; the pickup is its
		# governed writer (Reservation.guard_agreed_rate)
		from kamra.group_blocks import group_rate
		doc.agreed_rate = group_rate(doc.group_booking, doc.room_type)
		doc.flags.kamra_agreed_rate_override = True

	# Booking a party above the room's capacity is a decision someone makes
	# by arrangement; the reason is what records who agreed it, and the
	# reservation refuses without one.
	if (over_capacity_reason or "").strip():
		doc.over_capacity_reason = over_capacity_reason.strip()
	if over_capacity_guests:
		doc.over_capacity_guests = int(over_capacity_guests)
	if over_capacity_charge:
		doc.over_capacity_charge = float(over_capacity_charge)

	# The desk's nightly prices: Reservation.keep_hand_set_nights prices the
	# booking with them in this first save (typed nights at the typed price,
	# the rest at the rate card) and locks the nights.
	if typed:
		doc.auto_price = 0
		doc.set("night_rates", [{"stay_date": d, "hand_price": float(p)}
		                        for d, p in sorted(typed.items())])
		# checked above (_check_night_prices): the only insert that may
		# carry a typed price (Reservation.guard_locked_nights)
		doc.flags.kamra_night_prices_writer = True
	# the discount the insert prices and governs (Reservation.validate)
	discount_request = dict(supervisor_user=supervisor_user, supervisor_pin=supervisor_pin,
	                        group_plan_only=_group_discounts is not None)
	if disc:
		_set_discount_inputs(doc, disc, discount_reason, fixed_rate, **discount_request)
	# a Complimentary or House Use plan is signed off on the insert too
	# (Reservation.govern_rate_category): by the discount's approver when
	# their roles cover it, else by comp_supervisor_user with their PIN
	_discount_sign_off(doc, supervisor_user, supervisor_pin)
	if staff_beneficiary is not None:
		doc.staff_beneficiary = staff_beneficiary
	_comp_sign_off(doc, comp_supervisor_user, comp_supervisor_pin)
	_restriction_sign_off(doc, restriction_supervisor_user, restriction_supervisor_pin, restriction_override_reason, restriction_override_violations)

	# extras chosen at booking - priced from the Experience, posted to the
	# folio the moment it opens
	if isinstance(addons, str):
		addons = frappe.parse_json(addons)
	for a in addons or []:
		exp = frappe.db.get_value(
			"Experience", a.get("experience"),
			["experience_name", "price", "gst_rate"], as_dict=True)
		if not exp:
			continue
		qty = float(a.get("qty") or 1)
		doc.append("addons", {
			"experience": a["experience"],
			"description": exp.experience_name,
			"qty": qty,
			"rate": float(exp.price or 0),
			"amount": qty * float(exp.price or 0),
			"gst_rate": float(exp.gst_rate or 0),
		})

	# Arrival, transport, purpose and service flags - the details a real
	# front desk collects. Whitelisted so a caller can't set arbitrary fields.
	_STAY_KEYS = {
		"arrival_mode", "arrival_ref", "arrival_datetime", "pickup_required",
		"pickup_note", "departure_mode", "departure_ref", "departure_datetime",
		"drop_required", "drop_note", "purpose", "extra_beds", "infants",
		"valet_parking", "early_checkin", "late_checkout",
	}
	if isinstance(stay_details, str):
		stay_details = frappe.parse_json(stay_details)
	for k, v in (stay_details or {}).items():
		if k in _STAY_KEYS and v not in (None, ""):
			doc.set(k, v)

	# Special instructions, each routed to the team that acts on it.
	if isinstance(instructions, str):
		instructions = frappe.parse_json(instructions)
	if instructions:
		from datetime import date as _date
		from kamra.business_date import get_business_date
		from kamra.traces import _compute_trace_status

		trace_bd = str(getdate(get_business_date(property)))
		default_tdate = str(getdate(check_in_date))
		if default_tdate < trace_bd:
			default_tdate = trace_bd
		for ins in instructions:
			if ins.get("instruction"):
				raw_tdate = ins.get("trace_date")
				if raw_tdate in (None, ""):
					tdate = default_tdate
				elif isinstance(raw_tdate, _date):
					tdate = raw_tdate.strftime("%Y-%m-%d")
				elif isinstance(raw_tdate, str):
					cleaned = raw_tdate.strip()
					if not cleaned:
						tdate = default_tdate
					elif len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
						try:
							tdate = _date.fromisoformat(cleaned).isoformat()
						except ValueError:
							frappe.throw(_("Invalid trace date."), frappe.ValidationError)
					else:
						frappe.throw(_("Invalid trace date."), frappe.ValidationError)
				else:
					frappe.throw(_("Invalid trace date."), frappe.ValidationError)
				if tdate < trace_bd:
					tdate = trace_bd
				tstatus = _compute_trace_status("Open", tdate, trace_bd)
				activated_on = trace_bd if tstatus in ("Open", "Overdue") else None
				doc.append("instructions", {
					"department": ins.get("department") or "Front Desk",
					"instruction": ins["instruction"],
					"trace_date": tdate,
					"trace_status": tstatus,
					"activated_on": activated_on,
				})
	# One-tap service flags become instructions for the right department, so
	# a pickup or a valet request reaches the people who fulfil it.
	for flag, dept, text in (
		("pickup_required", "Transport", "Airport / station pickup"),
		("drop_required", "Transport", "Airport / station drop"),
		("valet_parking", "Concierge", "Valet parking"),
		("early_checkin", "Front Desk", "Early check-in requested"),
		("late_checkout", "Front Desk", "Late check-out requested"),
	):
		if doc.get(flag):
			note = text
			if flag == "pickup_required" and doc.get("arrival_ref"):
				note = f"{text} · {doc.arrival_ref}"
			doc.append("instructions", {
				"department": dept, "instruction": note, "status": "Open",
			})

	if _allow_walk_in_arrival:
		doc.flags.allow_past_check_in = True

	# A company on credit: check its credit for this stay. The booking is
	# priced on insert, so it is checked straight after, inside a savepoint
	# that a refusal rolls back (a group loop that catches the error must
	# not keep the room).
	from kamra.credit import credit_applies, credit_policy
	gate_credit = (credit_applies(company) and doc.status != "Waitlist"
	               and credit_policy(property) != "off")
	# Concurrent bookings race on tabSeries (RES-YYYY-#####); retry instead
	# of returning HTTP 500 QueryDeadlockError (#344).
	credit = None
	for attempt in (1, 2, 3):
		try:
			if gate_credit:
				frappe.db.savepoint("kamra_credit_gate")
			if (salutation or "").strip():
				frappe.db.set_value("Guest", guest, "salutation", salutation)
			if clean_email:
				frappe.db.set_value("Guest", guest, "email", clean_email)
			if plan:
				terms = stamp(doc, plan, quote, fixed_rate_reason_code, fixed_rate_note, fixed_approver,
				              supervisor_user, supervisor_pin)
			doc.insert(ignore_permissions=False)
			if plan:
				from kamra.fixed_rate import record_booking
				record_booking(doc, plan, fixed_gate, fixed_approver, terms)
			if gate_credit:
				from kamra.credit import enforce_company_credit
				try:
					credit = enforce_company_credit(
						company, property, float(doc.amount_after_tax or 0),
						override_reason=credit_override_reason,
						context="booking", reference_doctype="Reservation",
						reference_name=doc.name)
				except Exception:
					frappe.db.rollback(save_point="kamra_credit_gate")
					raise
			break
		except frappe.DuplicateEntryError:
			existing = None
			if getattr(doc, "ota_live_key", None):
				existing = frappe.db.get_value(
					"Reservation", {"ota_live_key": doc.ota_live_key}, "name")
			if existing:
				frappe.throw(_("OTA booking {0} is already reservation {1}.").format(
					ota_ref or doc.ota_ref, existing))
			raise
		except frappe.QueryDeadlockError:
			if frappe.flags.kamra_atomic_booking_cart or _group_discounts is not None:
				raise  # retrying a single insert would discard the rest of the cart
			frappe.db.rollback()
			if attempt == 3:
				raise
			# Guest may have been created in the rolled-back transaction
			guest_created = False
			if not frappe.db.exists("Guest", guest):
				guest, guest_created = _resolve_row_guest(guest_name, phone, property)
			payload = doc.as_dict()
			payload.pop("name", None)
			payload["guest"] = guest
			if not typed:
				# the failed attempt's validate locked its nights: the retry
				# is inserted unpriced, as the first try was (a Before
				# Validate writer refuses a new booking with night rows:
				# HSP-TARIFF-007), and prices them again. The nights the
				# caller wrote before the insert are written again below.
				payload.pop("night_rates", None)
			doc = frappe.get_doc(payload)
			if typed:
				doc.flags.kamra_night_prices_writer = True
			if ota_locked:
				# the channel's own nights, as the first attempt locked them
				lock_channel_rates(doc, float(ota_total))
			if flt(doc.get("agreed_rate")) and doc.get("group_booking"):
				doc.flags.kamra_agreed_rate_override = True
			if disc:
				_set_discount_inputs(doc, disc, discount_reason, fixed_rate, **discount_request)
			_discount_sign_off(doc, supervisor_user, supervisor_pin)
			_comp_sign_off(doc, comp_supervisor_user, comp_supervisor_pin)
			_restriction_sign_off(doc, restriction_supervisor_user, restriction_supervisor_pin, restriction_override_reason, restriction_override_violations)
	if via:
		set_ota_commission(doc, ota_commission_pct)
	if typed:
		_record_night_prices(doc, typed)
	if disc:
		audit_channel = channel or ("API" if source == "AI Agent" else "Desk")
		if _group_discounts is None:
			_log_discount(doc, doc.flags.get("kamra_discount_governance"), channel=audit_channel,
			              note_text=discount_note)
		else:
			_group_discounts.append((doc, audit_channel, discount_note))

	from kamra.savings import log_action
	log_action(
		action_type="create_reservation",
		reference_doctype="Reservation",
		reference_name=doc.name,
		property=property,
		minutes_saved=8 if source == "AI Agent" else 0,
		rationale=f"Booked {room_type} {check_in_date}→{check_out_date} for {guest_name}",
		channel=channel or ("API" if source == "AI Agent" else "Desk"),
	)
	if cint(marketing_consent):
		from kamra.privacy import set_marketing_consent
		set_marketing_consent(doc.guest, 1, "Desk", property)
	out = _booking_result(doc)
	if source == "Website":
		out["guest_created"] = guest_created
	if credit and not credit["ok"]:
		out["credit_warning"] = {
			"company": company, "reasons": credit["reasons"],
			"overridden": bool(credit.get("overridden"))}
	return out


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent", "Revenue Manager")
def waitlist(property: str):
	"""All waitlisted stays for the property, by arrival date."""
	return frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Waitlist"},
		fields=["name", "guest_name", "room_type", "check_in_date",
		        "check_out_date", "nights", "adults", "children",
		        "amount_after_tax"],
		order_by="check_in_date asc")


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def promote_waitlist(reservation: str):
	"""Promote a waitlisted stay to Confirmed when a room is free for its
	dates. Assigns the first free room; the overlap guard validates it."""
	doc = frappe.get_doc("Reservation", reservation)
	if doc.status != "Waitlist":
		frappe.throw("Only waitlisted reservations can be promoted.")
	free = available_rooms(doc.property, doc.room_type,
	                       doc.check_in_date, doc.check_out_date,
	                       for_assignment=1)
	if not free:
		frappe.throw("Still no room free for those dates.")
	doc.room = free[0]["name"]
	doc.status = "Confirmed"
	doc.save()
	from kamra.savings import log_action
	log_action("waitlist_promote", "Reservation", doc.name, doc.property,
	           rationale=f"Promoted from waitlist into {doc.room}")
	return {"ok": True, "reservation": doc.name, "room": doc.room}


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def waitlist_ready(property: str):
	"""Waitlisted stays that CAN now be accommodated - a room is free for
	their dates. This is the signal the voice/WhatsApp agent watches so it
	can proactively reach the guest the moment a room opens."""
	ready = []
	for r in frappe.get_all(
			"Reservation",
			filters={"property": property, "status": "Waitlist"},
			fields=["name", "guest", "guest_name", "room_type",
			        "check_in_date", "check_out_date", "nights",
			        "adults", "children", "amount_after_tax"]):
		free = available_rooms(property, r.room_type,
		                       r.check_in_date, r.check_out_date)
		if free:
			r["rooms_free"] = len(free)
			r["phone"] = frappe.db.get_value(
				"Guest", r.guest, "phone") if r.guest else None
			ready.append(r)
	return ready


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def create_group_booking(property: str, group_name: str, check_in_date: str,
                         check_out_date: str, rooms: str | list,
                         guest_name: str, phone: str | None = None,
                         company: str | None = None,
                         meal_plan: str | None = None,
                         rate_plan: str | None = None,
                         booked_via: str | None = None,
                         ota_ref: str | None = None,
                         ota_total: float = 0,
                         ota_commission_pct: float | None = None,
                         group_type: str | None = None,
                         booking_type: str | None = None,
                         master_index: int | None = None,
                         master_pays: str | None = None,
                         comp_supervisor_user: str | None = None,
                         comp_supervisor_pin: str | None = None, travel_agent: str | None = None,
                         fixed_rate_reason_code=None, fixed_rate_note=None, salutation=None, supervisor_pin=None, supervisor=None,
                         status: str | None = None, discount_type=None, discount_value=None,
                         discount_reason=None, discount_currency=None, discount_note=None, night_discounts=None,
                         hold_expires_on: str | None = None,
                         fixed_rate_confirm_variance: int = 0, confirm_rate_variance: int = 0):
	"""Create a Group Booking plus one reservation per requested room.
	`rooms` = [{"room_type": <name>, "count": 2, "room": <optional>,
	"guest_name": <optional>, "night_prices": <optional>}, ...] (JSON string
	ok). A row's `night_prices` ([{date, price}], as in create_booking) price
	that row's rooms night by night; every row keeps its own. A room can
	override the group rate plan, fixed-rate reason and note. A fixed rate uses
	only its own room’s supervisor and PIN.
	Reservations default to Confirmed. Held reservations use an Open group header
	when every room is held.

	`master_index` picks the main room (the index of the room as expanded
	by count, default the first): its guest pays what `master_pays` covers
	(a key of folio.COMPANY_BILLING_DEFAULTS, default "Room only") for every
	room on one group bill. If that room could not be booked, the next one
	made is the main room. Pass neither to keep a plain group.

	Booked via an OTA (see create_booking): every room carries the site and
	the one OTA reference, and the sold total (`ota_total`, tax included) is
	split across the rooms in proportion to their rate-card prices, each
	room locked to its share.

	A Complimentary or House Use plan is signed off once for every room:
	comp_supervisor_user + comp_supervisor_pin (create_booking)."""
	from kamra.fixed_rate import group_room_inputs
	rooms = group_room_inputs(rooms)
	status = "Confirmed" if status is None else status
	if status not in ("Confirmed", "Held") or any(
		row.get("status", status) not in ("Confirmed", "Held") for row in rooms
	):
		frappe.throw(_("Group reservations must be Confirmed or Held."))
	lines = [spec for spec in rooms for _n in range(int(spec.get("count", 1)))]
	if any(spec.get("status", status) == "Held" for spec in lines):
		from kamra.reservation_state import desk_hold_expiry

		for spec in lines:
			if spec.get("status", status) == "Held":
				desk_hold_expiry(property, spec.get("hold_expires_on") or hold_expires_on, check_in_date=check_in_date)
	from kamra.group_discounts import approve_discounts, room_discounts
	discounts = room_discounts(lines, discount_type=discount_type, discount_value=discount_value,
	                           discount_reason=discount_reason, discount_currency=discount_currency,
	                           discount_note=discount_note, night_discounts=night_discounts, ota_total=ota_total)
	for spec in lines:
		if spec.get("fixed_rate_amount") is not None:
			from kamra.fixed_rate import check_inputs
			check_inputs(property, {**spec, "ota_total": ota_total})
	from kamra.folio import COMPANY_BILLING_DEFAULTS, payment_savepoint
	with_master = master_index is not None or bool(master_pays)
	if master_pays and master_pays not in COMPANY_BILLING_DEFAULTS:
		frappe.throw(_("master_pays must be one of: {0}").format(
			", ".join(COMPANY_BILLING_DEFAULTS)))

	ota_ref = (ota_ref or "").strip() or None
	_refuse_taken_ota_ref(property, ota_ref)  # before the group is made
	from kamra.booking_refs import resolve_meal_plan, resolve_rate_plan
	from kamra.pricing import resolve_group_rate_plan
	if not rate_plan and lines and all(spec.get("rate_plan") for spec in lines):
		rate_plan = lines[0]["rate_plan"]
	rate_plan = resolve_rate_plan(property, rate_plan)
	if not any(spec.get("night_prices") for spec in lines):
		rate_plan = resolve_group_rate_plan(property, rate_plan=rate_plan, company=company, travel_agent=travel_agent)

	# Use the same terms for OTA weights and reservations. An explicit blank clears the group meal.
	def room_terms(spec):
		plan = resolve_rate_plan(property, spec.get("rate_plan")) or rate_plan
		meal = resolve_meal_plan(property, spec.get("meal_plan", meal_plan))
		if plan:
			from kamra.rate_plan_eligibility import resolve_plan_meal_plan
			meal = resolve_plan_meal_plan(property, plan, meal)
		return {**spec, "rate_plan": plan, "meal_plan": meal}

	lines = [room_terms(spec) for spec in lines]
	shares = [0.0] * len(lines)
	total = float(ota_total or 0) if booked_via else 0
	if total > 0 and lines:
		weights = [float(get_quote(
			property, spec["room_type"], check_in_date, check_out_date,
			adults=int(spec.get("adults", 2)),
			children=int(spec.get("children", 0)),
			meal_plan=spec["meal_plan"], rate_plan=spec["rate_plan"],
			company=company, travel_agent=travel_agent).get("amount_after_tax") or 0) for spec in lines]
		if not sum(weights):
			weights = [1.0] * len(lines)
		from kamra.ledger import _currency_places, _round_currency
		places = max(_currency_places(property), 2)
		for i, w in enumerate(weights):
			shares[i] = _round_currency(total * w / sum(weights), places)
		shares[-1] = _round_currency(total - sum(shares[:-1]), places)  # rounding

	# Nights a room was priced by hand are checked for every room before the
	# group is made: a refusal must stop the booking, not show up later as a
	# room skipped from the group.
	for spec in lines:
		if spec.get("night_prices"):
			from kamra.booking_refs import resolve_room_type
			from kamra.pricing import quote as price_quote
			rt = resolve_room_type(property, spec["room_type"])
			typed = _check_night_prices(
				property, rt, check_in_date, check_out_date,
				spec["night_prices"], rate_plan=spec["rate_plan"], company=company,
				ota_total=total, travel_agent=travel_agent)
			price_quote(property, rt, check_in_date, check_out_date,
			            int(spec.get("adults", 2)), int(spec.get("children", 0)),
			            company=company or None, night_prices=[
			                {"date": d, "price": str(p)} for d, p in typed.items()])

	group_discounts = [] if any(discounts) else None
	atomic = group_discounts is not None or any(spec.get("fixed_rate_amount") is not None for spec in lines)
	with payment_savepoint() if atomic else nullcontext():
		group = frappe.get_doc({
			"doctype": "Group Booking",
			"property": property,
			"group_name": group_name,
			"company": company or None,
			"rate_plan": rate_plan or None,
			"group_type": group_type or None,
			"check_in_date": check_in_date,
			"check_out_date": check_out_date,
			"status": "Open" if lines and all(spec.get("status", status) == "Held" for spec in lines) else "Confirmed",
		}).insert(ignore_permissions=False)

		created, skipped = [], []
		main = None
		for i, (spec, share) in enumerate(zip(lines, shares, strict=True)):
			fixed_row = spec.get("fixed_rate_amount") is not None
			row_name = spec.get("guest_name") or guest_name
			row_phone = spec.get("phone") or phone
			same_guest = row_name.strip().casefold() == guest_name.strip().casefold() and row_phone == phone
			try:
				res = _create_booking(
					property=property,
					room_type=spec["room_type"],
					room=spec.get("room"),
					check_in_date=check_in_date,
					check_out_date=check_out_date,
					guest_name=row_name, phone=row_phone,
					adults=int(spec.get("adults", 2)),
					children=int(spec.get("children", 0)),
					meal_plan=spec["meal_plan"],
					rate_plan=spec["rate_plan"], status=spec.get("status", status),
					hold_expires_on=spec.get("hold_expires_on") or hold_expires_on,
					booking_type=booking_type or ("Corporate" if company else "Group"),
					company=company, travel_agent=travel_agent,
					group_booking=group.name, _group_discounts=group_discounts,
					booked_via=booked_via,
					ota_ref=ota_ref,
					ota_total=share,
					ota_commission_pct=ota_commission_pct,
					night_prices=spec.get("night_prices"), fixed_rate_amount=spec.get("fixed_rate_amount"),
					fixed_rate_currency=spec.get("fixed_rate_currency"), fixed_rate_basis=spec.get("fixed_rate_basis"),
					fixed_rate_reason_code=spec.get("fixed_rate_reason_code", fixed_rate_reason_code),
					fixed_rate_note=spec.get("fixed_rate_note", fixed_rate_note),
					fixed_rate_confirm_variance=(
						spec["fixed_rate_confirm_variance"]
						if "fixed_rate_confirm_variance" in spec
						else spec["confirm_rate_variance"]
						if "confirm_rate_variance" in spec
						else (cint(fixed_rate_confirm_variance) or cint(confirm_rate_variance))
					),
					salutation=salutation if same_guest else None,
					**(dict(supervisor_pin=spec.get("supervisor_pin"),
					        supervisor_user=spec.get("supervisor_user")) if fixed_row else discounts[i]),
					comp_supervisor_user=comp_supervisor_user,
					comp_supervisor_pin=comp_supervisor_pin,
				)
				created.append(res["reservation"])
				if main is None and i >= int(master_index or 0):
					main = res["reservation"]
			except Exception as e:
				if fixed_row or group_discounts is not None:
					raise
				skipped.append({"room_type": spec["room_type"], "reason": str(e)})

		if not created:
			# no room could be booked: leave no empty group behind
			frappe.delete_doc("Group Booking", group.name, ignore_permissions=True, force=True)
			frappe.clear_messages()
			frappe.throw(_("No room could be booked, so the group was not created. {0}").format(
				"; ".join(dict.fromkeys(s["reason"] for s in skipped))))
		if group_discounts:
			approve_discounts(property, group_discounts, supervisor, supervisor_pin)
		if with_master and created:
			group.db_set({"master_reservation": main or created[0],
			              "master_pays": master_pays or "Room only"})
		return {"group_booking": group.name, "created": created, "skipped": skipped,
		        "master_reservation": group.get("master_reservation")}


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
def rooming_list_template(property: str):
	"""An Excel rooming list for the group booking screen to paste or
	upload: Name, Phone, Room type (a dropdown of this property's room
	types) and Other guests, with a sheet explaining how to fill it."""
	from io import BytesIO

	from openpyxl import Workbook
	from openpyxl.styles import Font, PatternFill
	from openpyxl.worksheet.datavalidation import DataValidation

	from kamra.crs import assert_property_access
	assert_property_access(property)
	types = frappe.get_all("Room Type", filters={"property": property},
	                       pluck="room_type_name", order_by="room_type_name asc")
	wb = Workbook()
	ws = wb.active
	ws.title = "Rooming List"
	headers = ["Name", "Phone", "Room type", "Other guests"]
	for c, h in enumerate(headers, 1):
		cell = ws.cell(row=1, column=c, value=h)
		cell.font = Font(name="Arial", bold=True, color="FFFFFF")
		cell.fill = PatternFill("solid", fgColor="0F766E")
	for r in range(2, 202):
		ws.cell(row=r, column=2).number_format = "@"  # keep +91... as typed
	for col, width in zip("ABCD", (30, 18, 18, 40), strict=True):
		ws.column_dimensions[col].width = width
	ws.freeze_panes = "A2"
	if types:
		# a range, not an inline list: no length limit, and commas are safe
		lists = wb.create_sheet("Lists")
		for i, room_type in enumerate(types, 1):
			lists.cell(row=i, column=1, value=room_type)
		lists.sheet_state = "hidden"
		dv = DataValidation(type="list", formula1=f"Lists!$A$1:$A${len(types)}",
		                    allow_blank=True)
		dv.add("C2:C201")
		ws.add_data_validation(dv)
	help_ws = wb.create_sheet("How to use")
	for i, line in enumerate([
		"One guest per row: the guest the room is booked for.",
		"Name is required. Phone, Room type and Other guests are optional.",
		"Room type: pick from the list. Empty = any room of the group.",
		"Other guests: everyone else staying in that room, separated by ; (e.g. Ravi Rao; Meera Rao).",
		"Do not add the main guest - they are already room 1.",
		f"In {product_name()}: copy the rows (with the header) and use Paste from Excel,",
		"or File > Save As > CSV and use Upload CSV.",
	], 1):
		help_ws.cell(row=i, column=1, value=line).font = Font(name="Arial")
	help_ws.column_dimensions["A"].width = 95
	buf = BytesIO()
	wb.save(buf)
	frappe.response["filename"] = "rooming-list-template.xlsx"
	frappe.response["filecontent"] = buf.getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def create_group_with_rooming_list(property: str, group_name: str,
                                   check_in_date: str, check_out_date: str,
                                   blocks, guests=None,
                                   phone: str | None = None,
                                   company: str | None = None,
                                   group_type: str | None = None,
                                   cutoff_date: str | None = None,
                                   master_index: int | None = None,
                                   master_pays: str | None = None,
                                   attrition_pct: float = 0,
                                   deposit_due: float = 0,
                                   quotation_only: int = 0,
                                   rate_plan: str | None = None,
                                   comp_supervisor_user: str | None = None,
                                   comp_supervisor_pin: str | None = None):
	"""The desk's group flow: group -> room blocks -> rooming list ->
	reservations. A Confirmed group holds `blocks` ([{room_type,
	rooms_blocked, block_rate, nightly_counts}]) off sale - nightly_counts
	({"YYYY-MM-DD": rooms}) when the number differs night to night, and
	block_rate the negotiated rate its rooms are billed. Each `guests` row
	({room_type, guest_name, phone, others, check_in_date, check_out_date})
	is booked now against that hold, on the group's dates or its own nights
	inside them. Blocked rooms with no guest stay held until the cutoff.

	`master_index` is the guests row whose room pays `master_pays` for the
	group (omit both, or pass `company`, for a company-paid group).
	`quotation_only` saves an Open group (a proposal): nothing is held or
	booked until the block is confirmed. Everything is checked before the
	group is made, so a refusal leaves nothing behind."""
	import json as _json

	from kamra.booking_refs import resolve_room_type
	from kamra.folio import COMPANY_BILLING_DEFAULTS
	from kamra.group_blocks import group_nights, parse_nightly

	blocks = frappe.parse_json(blocks) if isinstance(blocks, str) else (blocks or [])
	guests = frappe.parse_json(guests) if isinstance(guests, str) else (guests or [])
	quote_only = bool(cint(quotation_only))
	if quote_only:
		guests = []
	if getdate(check_in_date) < getdate(nowdate()):
		frappe.throw(_("Check-in {0} has already passed. Pick today or a later date.")
		             .format(check_in_date))
	if getdate(check_out_date) <= getdate(check_in_date):
		frappe.throw(_("Departure must be after arrival."))
	if master_pays and master_pays not in COMPANY_BILLING_DEFAULTS:
		frappe.throw(_("master_pays must be one of: {0}").format(
			", ".join(COMPANY_BILLING_DEFAULTS)))
	if not 0 <= flt(attrition_pct) <= 100:
		frappe.throw(_("Allowed shortfall must be between 0 and 100%."))

	nights = group_nights(check_in_date, check_out_date)
	counts: dict[str, dict[str, int]] = {}  # room type -> night -> rooms
	rates: dict[str, float] = {}
	for b in blocks:
		rt = resolve_room_type(property, b.get("room_type"))
		flat = cint(b.get("rooms_blocked"))
		nightly = parse_nightly(b.get("nightly_counts") or b.get("nightly"))
		row = counts.setdefault(rt, {d: 0 for d in nights})
		for d in nights:
			row[d] += nightly.get(d, flat) if nightly else flat
		if flt(b.get("block_rate")) > 0:
			rates[rt] = flt(b.get("block_rate"))
	counts = {rt: c for rt, c in counts.items() if any(c.values())}
	if not counts:
		frappe.throw(_("Block at least one room."))
	if rates and not _can_set_rate():
		frappe.throw(_("Only a Revenue Manager or Hotel Admin can set a group rate."),
		             frappe.PermissionError)

	short = []
	for rt, by_night in (counts.items() if not quote_only else []):
		if len(set(by_night.values())) == 1:
			n = by_night[nights[0]]
			free = len(available_rooms(property, rt, check_in_date, check_out_date))
			if free < n:
				short.append(_("{0}: {1} blocked, {2} free").format(rt, n, free))
			continue
		for d, n in by_night.items():
			free = len(available_rooms(property, rt, d, str(add_days(d, 1)))) if n else 0
			if free < n:
				short.append(_("{0} on {1}: {2} blocked, {3} free").format(rt, d, n, free))
	if short:
		frappe.throw(_("Not enough rooms for these dates. {0}").format("; ".join(short)))

	used: dict[str, dict[str, int]] = {rt: {d: 0 for d in nights} for rt in counts}
	for gst in guests:
		gst["room_type"] = resolve_room_type(property, gst.get("room_type"))
		if not (gst.get("guest_name") or "").strip():
			frappe.throw(_("Every rooming list row needs a guest name."))
		gci = str(getdate(gst.get("check_in_date") or check_in_date))
		gco = str(getdate(gst.get("check_out_date") or check_out_date))
		if not (getdate(check_in_date) <= getdate(gci) < getdate(gco) <= getdate(check_out_date)):
			frappe.throw(_("{0}: the stay must be inside the group's dates.").format(gst["guest_name"]))
		gst["check_in_date"], gst["check_out_date"] = gci, gco
		if gst["room_type"] not in counts:
			frappe.throw(_("No rooms blocked for {0}.").format(gst["room_type"]))
		for d in group_nights(gci, gco):
			used[gst["room_type"]][d] += 1
			if used[gst["room_type"]][d] > counts[gst["room_type"]][d]:
				frappe.throw(_("More guests than blocked rooms for {0} on {1}.")
				             .format(gst["room_type"], d))
	with_master = not company and (master_index is not None or bool(master_pays))
	if with_master and not guests and not quote_only:
		frappe.throw(_("Name the main room's guest in the rooming list."))

	from kamra.booking_refs import resolve_rate_plan
	from kamra.pricing import resolve_group_rate_plan
	rate_plan = resolve_rate_plan(property, rate_plan)
	rate_plan = resolve_group_rate_plan(property, rate_plan=rate_plan, company=company)

	comp_approver = None
	if not quote_only and guests:
		comp_plan = rate_plan
		if not comp_plan and company:
			from kamra.pricing import negotiated_rate_plan
			comp_plan = negotiated_rate_plan(property, company)
		if comp_plan:
			comp_approver = comp_rate_governance(
				property, comp_plan, check=True,
				supervisor_user=comp_supervisor_user,
				supervisor_pin=comp_supervisor_pin,
			).get("approver")

	blocked = {rt: max(c.values()) for rt, c in counts.items()}
	group = frappe.get_doc({
		"doctype": "Group Booking",
		"property": property,
		"group_name": group_name,
		"company": company or None,
		"rate_plan": rate_plan or None,
		"group_type": group_type or None,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"cutoff_date": cutoff_date or None,
		"attrition_pct": flt(attrition_pct),
		"deposit_due": flt(deposit_due),
		"status": "Open" if quote_only else "Confirmed",
		"blocks": [{
			"room_type": rt, "rooms_blocked": blocked[rt],
			"block_rate": rates.get(rt, 0),
			"nightly_counts": _json.dumps(c) if len(set(c.values())) > 1 else None,
		} for rt, c in counts.items()],
	}).insert(ignore_permissions=False)

	created, skipped, warnings = [], [], []
	main = None
	for i, gst in enumerate(guests):
		others = split_names(gst.get("others"))
		capacity = cint(frappe.get_cached_value("Room Type", gst["room_type"], "adults_capacity")) or 2
		name = gst["guest_name"].strip()
		row_phone = gst.get("phone") or (phone if i == cint(master_index) else None)
		sp = f"kamra_group_guest_{i}"
		frappe.db.savepoint(sp)
		try:
			res = create_booking(
				property=property, room_type=gst["room_type"],
				check_in_date=gst["check_in_date"], check_out_date=gst["check_out_date"],
				guest_name=name, phone=row_phone,
				guest=_guest_for_row(name, row_phone, property),
				# the guest and the others named with them, as far as the room sleeps
				adults=cint(gst.get("adults")) or min(1 + len(others), capacity),
				children=cint(gst.get("children")),
				rate_plan=gst.get("rate_plan") or rate_plan or None,
				booking_type="Corporate" if company else "Group",
				company=company, group_booking=group.name, source="Manual",
				comp_supervisor_user=comp_supervisor_user,
				comp_supervisor_pin=comp_supervisor_pin)
		except Exception as e:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			skipped.append({"room_type": gst["room_type"], "guest_name": name, "reason": str(e)})
			continue
		created.append(res["reservation"])
		if main is None and i >= cint(master_index):
			main = res["reservation"]
		if others:
			# the room is booked: a failure here is a note, not a skipped room
			sp_names = f"kamra_group_names_{i}"
			frappe.db.savepoint(sp_names)
			try:
				add_occupant_names(res["reservation"], others)
			except Exception as e:
				frappe.db.rollback(save_point=sp_names)
				frappe.clear_messages()
				warnings.append({"reservation": res["reservation"], "guest_name": name,
				                 "reason": str(e)})

	if with_master and created:
		group.db_set({"master_reservation": main or created[0],
		              "master_pays": master_pays or "Room only"})
	elif with_master and quote_only:
		group.db_set("master_pays", master_pays or "Room only")
	from kamra.savings import log_action
	log_action("group_created", "Group Booking", group.name, property,
	           rationale=(f"{group_name}: quotation for {sum(blocked.values())} rooms"
	                      if quote_only else
	                      f"{group_name}: {sum(blocked.values())} rooms blocked, "
	                      f"{len(created)} named on the rooming list"),
	           channel=agent_channel() or "Desk",
	           **({"approver": comp_approver} if comp_approver else {}))
	return {"group_booking": group.name, "status": group.status,
	        "created": created, "skipped": skipped, "warnings": warnings,
	        "blocked": sum(blocked.values()),
	        "held": 0 if quote_only else max(0, sum(blocked.values()) - len(created)),
	        "cutoff_date": str(group.cutoff_date or ""),
	        "master_reservation": group.get("master_reservation")}


def _block_hold(property: str, room_type: str, check_in_date: str,
                check_out_date: str, for_group: str | None = None, *, for_update=False) -> int:
	"""Rooms held by confirmed group blocks overlapping the window that
	haven't been picked up yet (kamra.group_blocks). A block stops holding
	once its cutoff passes; the scheduler then writes the release record.
	The group's own pickups see their held rooms, not a shortage."""
	from kamra.group_blocks import block_hold
	return block_hold(property, room_type, check_in_date, check_out_date,
	                  for_group=for_group, for_update=for_update)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent", "Revenue Manager", "Hotel Admin")
def inventory_availability(property: str, check_in_date: str, check_out_date: str,
                           room_type: str | None = None, siu: str | None = None,
                           include_reasons: int = 0):
	"""Sellable Unit availability (ADR-003). Prefer this over ad-hoc room SQL."""
	from kamra.siu.availability import availability as avail
	return avail(
		property,
		siu=siu or None,
		room_type=room_type or None,
		check_in_date=check_in_date,
		check_out_date=check_out_date,
		include_reasons=bool(int(include_reasons or 0)),
	)


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def available_rooms(property: str, room_type: str, check_in_date: str,
                    check_out_date: str, group_booking: str | None = None,
                    ready_now: int = 0, for_assignment: int = 0):
	"""Rooms of a type with no overlapping live reservation - the same
	logic the double-booking guard enforces, exposed as a query. Confirmed
	group blocks hold their unsold rooms out of general sale; pass the
	group to book against its own block.

	A stay may start on another's departure date, so a room whose guest
	departs today is "free" for a booking. Pass ready_now=1 when the guest
	is being put in the room now (check-in, walk-in, allocation for today):
	a room whose occupant is still Checked In is then left out until they
	check out - the same rule Reservation.validate_room_vacant enforces.

	Pass for_assignment=1 (implied by ready_now=1) when picking a specific
	physical room to assign: Out of Service rooms are excluded from room
	assignment while remaining in room-type sellable capacity (for_assignment=0)."""
	return _available_rooms(property, room_type, check_in_date, check_out_date, group_booking,
	                        ready_now, for_assignment)


def _available_rooms(property, room_type, check_in_date, check_out_date, group_booking,
                     ready_now, for_assignment, *, for_update=False):
	exclude_oos = bool(int(for_assignment or 0) or int(ready_now or 0))
	# Prefer Sellable Unit availability when SIUs exist for this type
	# (ADR-003). Fall back to legacy Room SQL during migration.
	rooms = None
	from kamra.siu.availability import has_active_sius
	if has_active_sius(property, room_type, for_update=for_update):
		from kamra.siu.availability import available_rooms_via_siu
		rooms = available_rooms_via_siu(
			property, room_type, check_in_date, check_out_date,
			for_update=for_update, exclude_out_of_service=exclude_oos,
		)
	if rooms is None:
		rooms = _available_rooms_raw(property, room_type, check_in_date,
		                             check_out_date,
		                             for_update=for_update, exclude_out_of_service=exclude_oos)
	if int(ready_now or 0) and getdate(check_in_date) <= getdate(nowdate()):
		occupied = in_house_rooms(property, for_update=for_update)
		rooms = [r for r in (rooms or []) if r["name"] not in occupied]
	hold = _block_hold(property, room_type, check_in_date, check_out_date,
	                   for_group=group_booking, for_update=for_update)
	if hold:
		rooms = rooms[:max(0, len(rooms) - hold)]
	# Always frappe._dict so callers can use row["name"] or row.name.
	return [frappe._dict(r) for r in (rooms or [])]


def in_house_rooms(property: str, *, for_update=False) -> set[str]:
	"""Rooms a guest is checked in to right now, whatever their departure
	date says - they stay occupied until the guest checks out."""
	direct = set(frappe.db.get_values(
		"Reservation",
		filters={"property": property, "status": "Checked In",
		         "room": ("is", "set"),
		         "check_in_date": ("<=", nowdate())},
		fieldname="room", pluck=True, for_update=for_update))
	members = frappe.db.sql("""
		SELECT COALESCE(p.room, m.room) FROM `tabReservation` b
		LEFT JOIN `tabReservation Occupied Room` p ON p.parent=b.name
		LEFT JOIN `tabSellable Unit` u ON p.name IS NULL AND u.name=b.sellable_unit AND u.property=b.property AND u.unit_kind='composite'
		LEFT JOIN `tabSellable Unit Room` m ON m.parent=u.name
		WHERE COALESCE(p.room, m.room) IS NOT NULL AND b.property=%s AND b.status='Checked In' AND b.check_in_date<=%s"""
		+ (" FOR UPDATE" if for_update else ""), (property, nowdate()))
	return direct.union(room for room, in members)


def _available_rooms_raw(property: str, room_type: str, check_in_date: str,
                         check_out_date: str,
                         exclude_out_of_service: bool = False, *, for_update=False):
	# villa <-> room lockout: a booked whole villa takes its member rooms off
	# sale and any booked member room takes the villa off sale - the same
	# query validate_villa_lockout refuses a booking on
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_conflict
	if villa_lockout_conflict(property, room_type, check_in_date, check_out_date, for_update=for_update):
		return []
	from kamra.reservation_state import LIVE_STATUSES
	params = {
		"live_statuses": LIVE_STATUSES,
		"property": property,
		"room_type": room_type,
		"check_in": check_in_date,
		"check_out": check_out_date,
	}
	params["excluded"] = ("Out of Order", "Out of Service") if exclude_out_of_service else ("Out of Order",)
	lock = " FOR UPDATE" if for_update else ""
	rooms = frappe.db.sql(
		"""
		SELECT r.name, r.room_number, r.housekeeping_status
		FROM `tabRoom` r
		WHERE r.property = %(property)s
		  AND r.room_type = %(room_type)s
		  AND r.housekeeping_status NOT IN %(excluded)s
		  AND NOT EXISTS (
			SELECT 1 FROM `tabReservation` b
			WHERE b.room = r.name
			  AND b.status IN %(live_statuses)s
			  AND b.check_in_date < GREATEST(%(check_out)s,
			                                 DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
			  AND GREATEST(b.check_out_date,
			               DATE_ADD(b.check_in_date, INTERVAL 1 DAY)) > %(check_in)s
		    """ + lock + """
		  )
		  AND NOT EXISTS (
			SELECT 1 FROM `tabRoom Block` k
			WHERE k.room = r.name
			  AND k.block_status = 'Active'
			  AND k.from_date < %(check_out)s
			  AND k.to_date > %(check_in)s
		    """ + lock + """
		  )
		ORDER BY r.room_number
		""" + lock,
		params,
		as_dict=True,
	)

	if rooms:
		from kamra.siu.availability import claimed_member_rooms
		claimed = claimed_member_rooms(property, check_in_date, check_out_date, for_update=for_update)
		rooms = [r for r in rooms if r.name not in claimed]
	return rooms


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def room_blocks(property: str, active_only: int = 1):
	"""Rooms held out of sale (house use, VIP, maintenance)."""
	filters = {"property": property}
	if int(active_only or 0):
		filters["block_status"] = "Active"
	rows = frappe.get_all(
		"Room Block", filters=filters,
		fields=["name", "room", "reason", "from_date", "to_date",
		        "block_status", "note", "released_by", "released_on"],
		order_by="from_date asc",
	)
	from kamra.rooms import add_room_numbers
	return add_room_numbers(rows, property)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def create_room_block(property: str, room: str, from_date: str,
                      to_date: str, reason: str = "House Use",
                      note: str | None = None):
	"""Hold a room out of sale for a date range. Refused if the room is
	already booked in that window (move the guest first)."""
	doc = frappe.get_doc({
		"doctype": "Room Block",
		"property": property,
		"room": room,
		"from_date": from_date,
		"to_date": to_date,
		"reason": reason,
		"note": note or None,
		"block_status": "Active",
	})
	doc.insert()
	from kamra.savings import log_action
	log_action("room_block", "Room Block", doc.name, property,
	           rationale=f"{reason}: {room} {from_date}→{to_date}")
	return {"name": doc.name}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent", scope={"name": "Room Block"})
def release_room_block(name: str):
	"""Free a held room before its end date (the room returns to sale)."""
	doc = frappe.get_doc("Room Block", name)
	if doc.release():
		from kamra.savings import log_action
		log_action("room_unblock", "Room Block", doc.name, doc.property,
		           rationale=f"released {doc.room}")
	return {"name": doc.name, "block_status": "Released"}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Night Auditor", "Revenue Manager", "Housekeeping",
               "F&B Manager")
def cashier_pin_status(property: str | None = None):
	"""Does this property demand a PIN on money actions, and does the
	signed-in user have one set yet? Includes unlock / lockout state."""
	from kamra.authz import cashier_unlock_status
	return cashier_unlock_status(property)


@frappe.whitelist(methods=["GET"])
@require_roles(*PIN_SELF_SERVICE_ROLES)
def my_pin_status():
	"""Approval PIN enrollment and lock status for the signed-in user."""
	from kamra.authz import (
		approval_pin_enrollment_store,
		approval_pin_state,
		pin_password_locked_until,
		require_pin_identity,
	)

	user = require_pin_identity()
	state = approval_pin_state(user)
	locks = [until for until in (state["locked_until"], pin_password_locked_until(user)) if until]
	state.update(locked=bool(locks), locked_until=str(max(locks)) if locks else None)
	store = approval_pin_enrollment_store()
	if store == "unavailable":
		state["reauth"] = {"mode": "unavailable", "message": _("Approval PIN enrollment is unavailable on this site.")}
		return state
	state["reauth"] = {"mode": "password"}
	if store == "local":
		return state
	for hook in frappe.get_hooks("approval_pin_reauth") or ():
		if not isinstance(hook, str) or "." not in hook or not all(part.isidentifier() for part in hook.split(".")):
			continue
		try:
			provider = frappe.get_attr(hook)
		except (AttributeError, ImportError, ValueError, getattr(frappe, "AppNotInstalledError", ImportError)):
			continue
		if not callable(provider):
			continue
		descriptor = provider()
		if (isinstance(descriptor, dict) and descriptor.get("mode") == "identity_provider"
		    and descriptor.get("purpose") == "floor_pin"
		    and all(isinstance(descriptor.get(key), str) and descriptor[key] for key in ("start", "label"))):
			state["reauth"] = descriptor
			break
	return state


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles(*PIN_SELF_SERVICE_ROLES)
def set_cashier_pin(pin: str, current_pin: str | None = None, password: str | None = None,
                    current_password: str | None = None):
	"""Enroll or rotate an approval PIN using a password or a floor PIN step-up proof.

	HTTP callers send `pin_secret` and an optional `current_password` in the POST body.
	"""
	from kamra.authz import enroll_approval_pin, require_pin_identity
	from kamra.savings import log_action

	user = require_pin_identity(for_update=True)
	enroll_approval_pin(user, pin, current_password)
	log_action("set_cashier_pin", "Cashier PIN", user, None)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Hotel Admin")
def reset_cashier_pin(user: str, property: str | None = None):
	"""Admin reset: wipe the user's PIN and force re-enrollment."""
	from kamra.authz import manage_pos_override_pin

	actor = frappe.session.user
	if not user or user.casefold() == actor.casefold():
		frappe.throw(_("Choose another staff member to reset their PIN."))
	manage_pos_override_pin("clear", user=user, caller=actor, property=property)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "user": user, "must_reset": True}


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Finance", "Front Desk", "Night Auditor", "Revenue Manager", "Housekeeping",
               "F&B Manager")
def verify_cashier_pin(property: str | None = None, pin: str | None = None):
	"""Validate the PIN and open a 15-minute sliding unlock window.

	HTTP callers send `property` and `pin_secret` in the POST body.
	"""
	from kamra.authz import unlock_cashier_session
	return unlock_cashier_session(property, pin)


# ---------------------------------------------------------------------------
# MICE: group room blocks + pickup (Group Rooms Control)
# ---------------------------------------------------------------------------

def _block_stay_adjustments(counts, nightly_gross, cleaning, cleaning_tax, taxable, currency_places):
	"""Count contiguous room stays and round each stay with its one-time fee.

	When the nightly block changes size, existing rooms continue first. Rooms
	added later or picked up again after a gap start a new stay.
	"""
	from itertools import groupby

	from kamra.ledger import _round_currency

	stays = 0
	rounding = 0.0
	previous = 0
	for level in sorted(set(counts.values()) - {0}):
		rooms = level - previous
		previous = level
		for occupied, days in groupby(counts, key=lambda day: counts[day] >= level):
			if occupied:
				stays += rooms
				if taxable:
					gross = sum(nightly_gross[day] for day in days) + cleaning + cleaning_tax
					rounding += rooms * (_round_currency(gross, currency_places) - gross)
	return stays, rounding


def _block_prices(property: str, check_in_date: str, check_out_date: str,
                  blocks, company: str | None = None, rate_plan: str | None = None,
                  *, group_booking: str | None = None, allow_unavailable: bool = False) -> dict:
	"""What a room block costs: per room type, its rooms per night × the
	night's rate (the group rate when set, else the rate-card price for 2
	adults, room only, on the company's negotiated rate plan when it has
	one: the plan its stays are booked on) plus room tax. The same numbers
	drive the booking screen, the group's totals and the quotation."""
	from decimal import Decimal

	from kamra.booking_refs import resolve_room_type
	from kamra.group_blocks import group_nights, parse_nightly
	from kamra.ledger import _currency_places, _round_currency
	from kamra.pricing import apply_rate_plan, quote, quote_with_contract, room_gst_rate
	currency_places = _currency_places(property)
	places = max(currency_places, 2)
	nights = group_nights(check_in_date, check_out_date)
	prop = frappe.get_cached_doc("Property", property)
	tax_inclusive = cint(prop.get("rates_include_tax"))
	levy_inclusive = cint(prop.get("room_levy_inclusive"))
	levy_fixed = max(flt(frappe.db.get_value("Property", property, "room_levy_per_night")), 0.0)
	rows = []
	before = room_tax = levy = levy_tax = sold = rounding = 0.0
	cleaning_total = cleaning_tax_total = 0.0
	refusal = None
	for b in blocks or []:
		rt = resolve_room_type(property, b.get("room_type"))
		nightly = parse_nightly(b.get("nightly_counts") or b.get("nightly"))
		flat = cint(b.get("rooms_blocked"))
		counts = {d: nightly.get(d, flat) if nightly else flat for d in nights}
		if not any(counts.values()):
			continue
		rate = flt(b.get("block_rate"))
		rt_doc = frappe.get_cached_doc("Room Type", rt)
		night_components = {}
		quoted = False
		rounding_per_night = 0.0
		try:
			price_block = quote if rate else quote_with_contract
			q = price_block(property, rt, check_in_date, check_out_date,
			                min(2, cint(rt_doc.adults_capacity) or 2), 0, company=company,
			                rate_plan=rate_plan, **({"agreed_rate": rate} if rate else {"group_booking": group_booking}))
			quoted = True
			# the quote's nights are the plan-free card; its room total is
			# the plan's. Each night carries the plan's share, as the folio
			# posts it (rate_plan_factor).
			if levy_inclusive:
				night_components = {str(n["date"]): (n["room_net"], n["room_tax"], n["levy_net"], n["levy_tax"])
				                    for n in q["nightly"]}
			card = sum(float(n["rate"]) for n in q["nightly"])
			factor = float(q["room_total"]) / card if card else 1.0
			per = {str(getdate(n["date"])): float(n["rate"]) * factor for n in q["nightly"]}
			room_total = sum(per.values())
			billable_q = max(len(q["nightly"]), 1)
			pct_levy = max(flt(q.get("room_levy")) - levy_fixed * billable_q, 0.0)
			# percent levy scales with room rate; fixed per-night levy scales with room_nights
			levy_share = pct_levy / room_total if room_total else 0
			components = {item["component"]: item for item in q.get("line_items", [])}
			cleaning_line = components.get("cleaning_fee", {})
			cleaning = flt(cleaning_line.get("amount"))
			cleaning_tax = flt(cleaning_line.get("tax_amount"))
			levy_vat = flt(components.get("room_levy", {}).get("tax_amount"))
			levy_tax_share = levy_vat / q["room_levy"] if q.get("room_levy") else 0
			room_vat = flt(components.get("accommodation", {}).get("tax_amount"))
			tax_share = room_vat / room_total if room_total else 0
			if "tax_amount" in q and (not levy_inclusive or cleaning):
				# Pricing rounds the whole stay once. Keep that residual off the sold tariff.
				raw_tax = sum(flt(item.get("tax_amount")) for item in q["line_items"])
				rounding_per_night = (q["tax_amount"] - raw_tax) / billable_q

		except frappe.ValidationError as exc:
			from kamra.rates import effective_rate_plan_required
			if rate_plan or effective_rate_plan_required(property):
				if not allow_unavailable:
					raise
				# Historical group detail still needs the room-night counts for pickup.
				refusal = str(exc)
				frappe.clear_messages()
				rows.append({"room_type": rt, "room_nights": sum(counts.values())})
				continue
			# a closed or restricted date: show the card price (on the
			# company's plan, as quote prices it), tax at its slab
			base = rate or flt(rt_doc.base_price)
			from kamra.pricing import negotiated_rate_plan
			plan = negotiated_rate_plan(property, company) if company and not rate else None
			if plan and nights:
				base = float(apply_rate_plan(plan, Decimal(str(base * len(nights))), nights=len(nights))) / len(nights)
			per = {d: base for d in nights}
			levy_share = max(flt(prop.get("room_levy_percent")), 0) / 100
			tax_share = float(room_gst_rate(property, rt_doc, Decimal(str(base)))) / 100
			levy_tax_share = tax_share if prop.get("room_levy_taxable") in (None, 1, "1") else 0
			cleaning = max(flt(prop.get("cleaning_fee")), 0)
			cleaning_rate = tax_share if prop.get("cleaning_fee_taxable") in (None, 1, "1") else 0
			if tax_inclusive:
				cleaning /= 1 + cleaning_rate
			cleaning_tax = cleaning * cleaning_rate
			if tax_inclusive and not levy_inclusive:
				per = {d: base / (1 + tax_share) for d in nights}

		row_before = sum(n * per.get(d, 0) for d, n in counts.items())
		room_nights = sum(counts.values())
		row_room_tax = row_before * tax_share
		row_levy = row_before * levy_share + room_nights * levy_fixed
		row_levy_tax = row_levy * levy_tax_share
		if levy_inclusive:
			if not night_components:
				from kamra.ledger import minor_unit
				from kamra.pricing import inclusive_levy_night
				for day, price in per.items():
					room, vat, fee, fee_vat = inclusive_levy_night(
						price, room_gst_rate(property, rt_doc, Decimal(str(price))), prop, minor_unit(property))
					night_components[day] = (float(room), float(vat), float(fee), float(fee_vat))
			row_before, row_room_tax, row_levy, row_levy_tax = (
				sum(count * night_components[day][i] for day, count in counts.items()) for i in range(4))
		row_rounding = rounding_per_night * room_nights
		stays = max(counts.values())
		if cleaning and (len(set(counts.values())) > 1 or not quoted):
			if levy_inclusive:
				nightly_gross = {day: sum(parts) for day, parts in night_components.items()}
			else:
				nightly_gross = {day: price * (1 + tax_share) + (price * levy_share + levy_fixed) * (1 + levy_tax_share)
				                 for day, price in per.items()}
			stays, row_rounding = _block_stay_adjustments(
				counts, nightly_gross, cleaning, cleaning_tax, row_room_tax or row_levy_tax or cleaning_tax, currency_places)
		row_cleaning = stays * cleaning
		row_cleaning_tax = stays * cleaning_tax
		row_tax = row_room_tax + row_levy_tax + row_cleaning_tax + row_rounding
		row_sold = row_before + (row_room_tax if tax_inclusive else 0)
		if levy_inclusive:
			row_sold += row_levy + (row_levy_tax if tax_inclusive else 0)
		rows.append({
			"room_type": rt, "room_type_name": rt_doc.room_type_name,
			"rooms": max(counts.values()), "nightly": counts if nightly else {},
			"room_nights": room_nights, "group_rate": rate > 0,
			"sold_rate": _round_currency(row_sold / room_nights, places),
			"sold_subtotal": _round_currency(row_sold, places),
			"cleaning_fee_per_room": _round_currency(cleaning + (cleaning_tax if tax_inclusive else 0), places),
			"cleaning_fee": _round_currency(row_cleaning, places), "cleaning_tax": _round_currency(row_cleaning_tax, places),
			"room_tax": _round_currency(row_room_tax, places), "levy_tax": _round_currency(row_levy_tax, places),
			"rate": _round_currency(row_before / room_nights, places) if room_nights else 0,
			"before_tax": _round_currency(row_before, places), "tax": _round_currency(row_tax, places),
			"levy": _round_currency(row_levy, places),
			"total": _round_currency(row_before + row_tax + row_levy + row_cleaning, places),
		})
		before += row_before
		cleaning_total += row_cleaning
		cleaning_tax_total += row_cleaning_tax
		room_tax += row_room_tax
		levy_tax += row_levy_tax
		sold += row_sold
		rounding += row_rounding
		levy += row_levy
	if refusal:
		return {"rows": rows, "nights": len(nights), "before_tax": None, "tax": None,
		        "levy": None, "total": None, "refusal": refusal}
	return {"rows": rows, "nights": len(nights), "rates_include_tax": tax_inclusive,
	        "rounding": _round_currency(rounding, places),
	        "cleaning_fee": _round_currency(cleaning_total, places), "cleaning_tax": _round_currency(cleaning_tax_total, places),
	        "sold_subtotal": _round_currency(sold, places), "room_tax": _round_currency(room_tax, places),
	        "levy_tax": _round_currency(levy_tax, places),
	        "room_levy_inclusive": levy_inclusive,
	        "room_levy_label": prop.get("room_levy_label"), "before_tax": _round_currency(before, places),
	        "tax": _round_currency(room_tax + levy_tax + cleaning_tax_total + rounding, places), "levy": _round_currency(levy, places),
	        "total": _round_currency(before + room_tax + levy_tax + levy + cleaning_total + cleaning_tax_total + rounding, places)}


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def group_price_preview(property: str, check_in_date: str, check_out_date: str,
                        blocks, company: str | None = None, rate_plan: str | None = None):
	"""The price of a block before it is booked (New group booking)."""
	from kamra.crs import assert_property_access
	from kamra.pricing import quote_display_fields, resolve_group_rate_plan
	assert_property_access(property)
	blocks = frappe.parse_json(blocks) if isinstance(blocks, str) else blocks
	comp_plan = resolve_group_rate_plan(property, rate_plan=rate_plan, company=company)
	prices = _block_prices(property, check_in_date, check_out_date, blocks, company=company, rate_plan=comp_plan)
	prop = frappe.get_cached_doc("Property", property)
	inclusive = bool(prices["rates_include_tax"])
	amount = prices["total"] if inclusive else prices["total"] - prices["tax"]
	prices.update(quote_display_fields(prop, amount, prices["levy"], currency=prop.currency, inclusive=inclusive))
	return {**prices,
	        "can_set_rate": _can_set_rate(),
	        "comp_governance": comp_rate_governance(property, comp_plan)}


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin", "Kamra Agent")
def group_quotation(group_booking: str):
	"""The group's quotation / proforma: the hotel, the group, its rooms per
	type and night with the rate and tax, the total, the deposit asked and
	the terms (cutoff, allowed shortfall, who pays). Nothing is posted."""
	from kamra.crs import assert_property_access
	from kamra.group_blocks import effective_cutoff
	gb = frappe.get_doc("Group Booking", group_booking)
	assert_property_access(gb.property)
	prop = frappe.get_doc("Property", gb.property)
	from kamra.localization import pack_for
	ctx = pack_for(gb.property).invoice_context(prop) or {}
	prices = _block_prices(gb.property, str(gb.check_in_date), str(gb.check_out_date), [
		{"room_type": b.room_type, "rooms_blocked": b.rooms_blocked,
		 "block_rate": b.block_rate, "nightly_counts": b.get("nightly_counts")}
		for b in gb.blocks], company=gb.get("company"), rate_plan=gb.get("rate_plan"), group_booking=gb.name)
	contact = None
	if gb.get("master_reservation"):
		contact = frappe.db.get_value("Reservation", gb.master_reservation, "guest_name")
	return {
		"property": _quotation_header(prop, ctx),
		"group": {
			"name": gb.name, "group_name": gb.group_name, "group_type": gb.get("group_type"),
			"status": gb.status, "company": gb.company and frappe.db.get_value(
				"Corporate Account", gb.company, "company_name") or gb.company,
			"contact": contact, "master_pays": gb.get("master_pays"),
			"check_in_date": str(gb.check_in_date), "check_out_date": str(gb.check_out_date),
			"cutoff_date": str(effective_cutoff(gb.cutoff_date, gb.check_in_date)),
			"attrition_pct": flt(gb.get("attrition_pct")),
			"deposit_due": flt(gb.get("deposit_due")),
		},
		"prices": prices,
		"issued_on": nowdate(),
	}


def _quotation_header(prop, ctx: dict) -> dict:
	"""The hotel block at the top of a quotation (group or single booking)."""
	from kamra.localization import pack_for
	loc = pack_for(prop.name).locale(prop) or {}
	return {
		"property_name": prop.property_name, "logo_url": prop.get("logo_url"),
		"address": ", ".join(x for x in (prop.get("address_line"), prop.get("city"),
		                                 prop.get("state"), prop.get("pincode")) if x),
		"phone": prop.get("phone"), "email": prop.get("email"),
		"website": prop.get("website"), "tax_id": prop.get("gstin"),
		"tax_id_label": ctx.get("tax_id_label") or "Tax ID",
		"tax_label": ctx.get("tax_label") or "Tax",
		"currency": loc.get("currency") or prop.get("currency"),
		"currency_symbol": loc.get("currency_symbol"),
		"locale": loc.get("locale"),
	}


# Refusals for a single booking's quotation. Closed and append-only: a
# caller (the hotel screen, an agent) keys on the id before the colon.
QUOTE_REFUSALS = {
	"QUOTE_NO_EMAIL_ACCOUNT": "This site has no outgoing email account. An "
	                          "administrator sets one up (Email Account, default "
	                          "outgoing); until then print the quotation or save it as PDF.",
	"QUOTE_NO_RECIPIENT_EMAIL": "The booking has no email address on record for the "
	                            "booker. Add it to the guest profile first.",
	"QUOTE_BOOKING_CLOSED": "Only a booking that is still to come or in house gets a quotation.",
	"QUOTE_RECENTLY_SENT": "This quotation was emailed less than a minute ago. Wait a "
	                       "minute before sending the same quotation again.",
}
QUOTE_RESEND_SECONDS = 60
_QUOTE_STATUSES = ("Inquiry", "Quoted", "Requested", "Held", "Pending Payment", "Waitlist", "Confirmed",
                   "Checked In")


def _refuse_quote(code: str):
	frappe.throw(f"{code}: {_(QUOTE_REFUSALS[code])}")


def _quotation_recipient(res) -> str | None:
	"""Where the booker reads email. The guest profile carries the only
	address a booking has; when someone else booked and asked to be the
	contact, that address is not theirs, so nobody is picked."""
	if res.get("booked_by_name") and res.get("contact_preference") == "Booker":
		return None
	email = frappe.db.get_value("Guest", res.guest, "email") if res.guest else None
	return (email or "").strip() or None


def _booking_quote_snapshot(res) -> dict:
	"""Read the booked price snapshot, which may be absent on older stays."""
	snap = res.get("quote_snapshot")
	try:
		data = json.loads(snap) if isinstance(snap, str) else snap
	except ValueError:
		return {}
	return data if isinstance(data, dict) else {}


def _quote_line_label(res, item: dict, meal_label: str | None) -> str:
	component = item.get("component")
	if component == "meal_plan" and meal_label:
		return _("Meal plan: {0}").format(meal_label)
	if component == "promotion" and res.get("voucher"):
		code = frappe.db.get_value("Discount Voucher", res.voucher, "voucher_code")
		return _("Discount: voucher {0}").format(code or res.voucher)
	return _(item.get("description") or component or "")


def _quotation_lines(res, nights: list[dict], meal_label: str | None, snapshot: dict) -> list[dict]:
	"""The price as an OPERA proforma shows it: room nights, then each
	inclusion (meal plan), fee and discount on its own line. The room line
	is the nights listed above it. The lines plus tax are the booking's
	total exactly: whatever the snapshot does not explain (a price set by
	hand, nights already charged) is its own adjustment line."""
	from kamra.pricing import night_rate_places
	places = night_rate_places(res.property)
	items = [li for li in (snapshot.get("line_items") or []) if isinstance(li, dict)]
	target = flt(flt(res.amount_after_tax) - flt(res.tax_amount), places)
	room = next((li for li in items if li.get("component") == "accommodation"), None)
	if nights:
		room_amount = flt(sum(n["rate"] for n in nights), places)
	elif room:
		room_amount = flt(room.get("amount"), places)
	else:
		room_amount = target
	lines = [{"component": "accommodation",
	          "description": _((room or {}).get("description")
	                           or ("Room nights" if nights or room else "Stay as booked")),
	          "amount": room_amount}]
	for li in items:
		if li.get("component") == "accommodation" or not flt(li.get("amount"), places):
			continue
		lines.append({"component": li.get("component"),
		              "description": _quote_line_label(res, li, meal_label),
		              "amount": flt(li.get("amount"), places)})
	rest = flt(target - sum(line["amount"] for line in lines), places)
	if rest:
		lines.append({"component": "adjustment",
		              "description": _("Adjustment to the booked price"), "amount": rest})
	return lines


def _quotation_terms(cancellation: dict, meal_label: str | None, included_levy_label: str | None) -> list[str]:
	"""The terms printed under the price, matching the lines shown."""
	c = cancellation or {}
	if c.get("free_now") and c.get("free_until"):
		terms = [_("Free cancellation until {0}; after that {1} is charged.").format(
			c["free_until"], c.get("fee_label"))]
	elif c.get("free_now"):
		terms = [_("Free cancellation.")]
	else:
		terms = [_("Cancelling now is charged {0}.").format(c.get("fee_label"))]
	if meal_label:
		terms.append(_("Meal plan included: {0}, as priced above.").format(meal_label))
	else:
		terms.append(_("Room only: meals are not included."))
	if included_levy_label:
		terms.append(_("The quoted room tariff includes {0}.").format(included_levy_label))
	terms.append(_("The lines above plus tax make up the total. Anything else taken "
	               "during the stay is billed separately."))
	return terms


def _booking_payment_instructions(company):
	"""Publish only remittance identifiers on the property's own enabled bank accounts."""
	if not company or not frappe.db.exists("DocType", "Bank Account"):
		return []
	accounts = frappe.get_all("Bank Account", filters={"company": company, "is_company_account": 1, "disabled": 0, "is_credit_card": 0},
		fields=["account_name", "bank", "bank_account_no", "iban", "account"], order_by="name")
	linked = {a.account for a in accounts if a.account}
	currencies = {}
	if linked:
		currencies = {row.name: row.account_currency for row in frappe.get_all("Account",
			filters={"company": company, "name": ("in", sorted(linked))}, fields=["name", "account_currency"])}
	modes = {}
	if any(account.account for account in accounts) and frappe.db.exists("DocType", "Mode of Payment Account"):
		enabled = frappe.get_all("Mode of Payment", filters={"enabled": 1}, pluck="name")
		if enabled:
			for row in frappe.get_all("Mode of Payment Account", filters={"company": company,
					"parenttype": "Mode of Payment", "parent": ("in", enabled)}, fields=["parent", "default_account"],
					order_by="parent"):
				modes.setdefault(row.default_account, []).append(row.parent)
	return [" · ".join(dict.fromkeys(x for x in (*modes.get(a.account, []), a.bank, a.account_name,
		a.bank_account_no, a.iban, currencies.get(a.account)) if x)) for a in accounts
		if (a.bank_account_no or a.iban) and (not a.account or currencies.get(a.account))]


def _booking_confirmation(res, prop):
	from kamra.folio import reservation_advance_position
	from kamra.ledger import _money
	from kamra.receipt_voucher import receipt_voucher

	net, lines, _stale = reservation_advance_position(res.name, res.property, res.get("legacy_advance_basis"))
	deposits = []
	for row, amount in lines:
		if row is None:
			number = _("Deposit adjustment")
		else:
			voucher, owned, _cancelled, _origin = receipt_voucher(row.parent, row)
			number = voucher if owned else f"{row.parent}/{row.idx}"
		deposits.append({"receipt_no": number, "amount": float(amount)})
	return {"deposits": deposits, "received": net, "balance_due": float(_money(res.amount_after_tax) - _money(net)),
		"instructions": _booking_payment_instructions(prop.get("company"))}


def _booking_quotation(res) -> dict:
	import hashlib
	from decimal import Decimal

	from kamra import tax_display
	from kamra.localization import pack_for
	from kamra.pricing import rates_include_tax, reservation_fx_policy, round_rate_amount, saved_contract_tariff
	quote_snapshot = _booking_quote_snapshot(res)
	prop = frappe.get_doc("Property", res.property)
	ctx = pack_for(res.property).invoice_context(prop) or {}
	included_levy_label = None
	room_nets = {}
	if quote_snapshot.get("room_levy_inclusive"):
		included_levy_label = quote_snapshot.get("room_levy_label") if quote_snapshot.get("room_levy") else None
		room_nets = {n["date"]: n["room_net"] for n in quote_snapshot.get("nightly") or []
		             if n.get("room_net") is not None}
	nights = [{"date": str(n.stay_date), "rate": flt(room_nets.get(str(n.stay_date), n.rate)),
	           "meal": flt(n.get("meal_amount"))}
	          for n in (res.get("night_rates") or [])]
	meal_label = ((frappe.db.get_value("Meal Plan", res.meal_plan, "label")
	               or res.meal_plan) if res.meal_plan else None)
	cancellation = cancellation_outlook(res.property, res.room_type,
	                                    str(res.check_in_date), str(res.check_out_date))
	q = {
		"property": _quotation_header(prop, ctx),
		"booking": {
			"name": res.name, "status": res.status, "guest_name": res.guest_name,
			"booked_by": res.get("booked_by_name"),
			"company": (res.company and frappe.db.get_value(
				"Corporate Account", res.company, "company_name")) or res.company,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name") if res.room_type else None,
			"meal_plan": meal_label,
			"adults": cint(res.adults), "children": cint(res.children),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date), "nights": cint(res.nights),
		},
		"nights": nights,
		"lines": _quotation_lines(res, nights, meal_label, quote_snapshot),
		"totals": {
			"before_tax": flt(res.amount_before_tax), "tax": flt(res.tax_amount),
			"discount": flt(res.get("discount_amount")),
			"total": flt(res.amount_after_tax),
			"deposit_due": _deposit_state(res)["due"],
		},
		"cancellation": cancellation,
		"terms": _quotation_terms(cancellation, meal_label, included_levy_label),
		"email_to": _quotation_recipient(res),
	}
	q["title"] = "Booking Quotation"
	if res.status in ("Confirmed", "Checked In"):
		q["title"] = "Booking Confirmation"
		q["confirmation"] = _booking_confirmation(res, prop)
	snapshot = saved_contract_tariff(res)
	tariff = snapshot.get("tariff") or snapshot
	currency = tariff.get("currency")
	fx = Decimal(str(tariff.get("fx_rate") or 0))
	if currency and currency != q["property"]["currency"] and fx.is_finite() and fx > 0:
		def reference(amount):
			return float(round_rate_amount(Decimal(str(amount or 0)) / fx, 0, currency=currency))

		# On older or edited bookings a saved tariff may still exist even
		# though there is no transaction amount for the booked nightly price.
		snapshot_nights = quote_snapshot.get("nightly") or []
		saved_nights = {
			str(row.get("date")): row for row in snapshot_nights if isinstance(row, dict)
		} if not quote_snapshot.get("rediscounted_at") else {}
		locked_home_rates = {}
		if (saved_nights and quote_snapshot.get("room_total") is not None
		        and all(isinstance(row, dict) and "date" in row and "rate" in row for row in snapshot_nights)):
			# Match the booking lock's spread, minor-unit rounding and final-night remainder.
			locked_home_rates = {
				str(row["stay_date"]): row["rate"] for row in res.quote_night_rows(quote_snapshot)
			}
		inclusive = (quote_snapshot.get("contract_summary") or {}).get("room_tax_included")
		if inclusive is None:
			inclusive = rates_include_tax(res.property)
		contract_nights = []
		for night, row in zip(nights, res.get("night_rates") or [], strict=True):
			booked = saved_nights.get(night["date"], {})
			canonical = booked.get("contract_rate")
			gst = flt(row.get("gst_rate"))
			expected_home_rate = locked_home_rates.get(night["date"], flt(booked.get("rate")))
			exact = (isinstance(canonical, (int, float)) and booked.get("contract_currency") == currency
			         and expected_home_rate == night["rate"] and flt(booked.get("gst_rate")) == gst)
			if exact and inclusive:
				# Pricing snapshots store the rate-entry amount. Quotation
				# nights are before tax, so remove tax in the same currency.
				net = Decimal(str(canonical)) / (1 + Decimal(str(gst)) / 100)
				canonical = float(round_rate_amount(net, 0, currency=currency))
			contract_nights.append({
				"date": night["date"], "contract_rate": canonical if exact else reference(night["rate"]),
				"estimated": not exact,
				"contract_base_rate": reference(row.get("base_rate") or night["rate"]),
				"contract_discount": reference(row.get("discount_amount")),
			})

		q["currency_reference"] = {
			"contract_currency": currency,
			"fx_rate": float(fx),
			"fx_date": tariff.get("fx_date"),
			"fx_lock_policy": reservation_fx_policy(res),
			"nights": contract_nights,
			"contract_totals": {key: reference(amount) for key, amount in q["totals"].items()},
		}
	display = tax_display.estimate(
		q["totals"]["total"], res.property, inclusive=rates_include_tax(res.property),
		currency=q["property"]["currency"],
	)
	if display is not None:
		q["totals"]["tax_display"] = display
	# what the guest is shown, so a resend of the same quotation is recognised
	q["version"] = hashlib.sha1(json.dumps(q, sort_keys=True, default=str).encode()
	                            ).hexdigest()[:12]  # nosec B324 -- change detector, not security
	q["issued_on"] = nowdate()
	return q


def _booking_quotation_html(q: dict) -> str:
	"""The quotation as a printable page, for the PDF the email carries."""
	from babel.core import Locale, UnknownLocaleError
	from babel.numbers import format_decimal

	from kamra.custom_reports import _page_html
	from kamra.ledger import _settlement_places
	from kamra.localization import pack_for
	from kamra.pricing import _minor_unit
	esc = frappe.utils.escape_html
	lang = (getattr(frappe.local, "lang", None) or "en").replace("_", "-")
	try:
		locale = Locale.parse(lang, sep="-")
	except (UnknownLocaleError, ValueError):
		locale = Locale.parse("en")

	def number(amount, pattern):
		return esc(format_decimal(amount, format=pattern, locale=locale, numbering_system="default"))

	def decimal_pattern(digits):
		return "#,##0" + ("." + "0" * digits if digits else "")

	p, b, t = q["property"], q["booking"], q["totals"]
	currency = p.get("currency") or ""
	raw_sym = p.get("currency_symbol")
	if raw_sym is None:
		prop_name = frappe.db.get_value("Reservation", b.get("name"), "property") if b.get("name") else None
		if prop_name:
			loc = pack_for(prop_name).locale(frappe.get_cached_doc("Property", prop_name)) or {}
			raw_sym = loc.get("currency_symbol")
			currency = currency or loc.get("currency") or ""
		if raw_sym is None:
			raw_sym = frappe.db.get_value("Currency", currency, "symbol") or ""
	sym = esc(raw_sym or "")
	home_places = _minor_unit(currency)
	right = "style='text-align:end'"
	ref = q.get("currency_reference")
	contract = ref["contract_currency"] if ref else ""
	contract_pattern = decimal_pattern(_minor_unit(contract)) if ref else ""
	contract_rates = {n["date"]: n for n in ref["nights"]} if ref else {}

	def money(amount, *, recorded=False):
		prefix = f"{esc(currency)} " if ref else sym
		places = _settlement_places(0, amount) if recorded and not home_places else home_places
		return prefix + number(amount or 0, decimal_pattern(places))

	def contract_cell(night):
		if not ref:
			return ""
		value = ""
		if night is not None:
			prefix = "≈ " if night.get("estimated") else ""
			value = f"{prefix}{esc(contract)} {number(night['contract_rate'], contract_pattern)}"
		return f"<td {right}>{value}</td>"

	rate_header = esc(_("Rate / night"))
	fx_note = ""
	if ref:
		rate_header = (f"{esc(_('Property accounting currency'))} ({esc(currency)})</th>"
		               f"<th {right}>{esc(_('Rate currency'))} ({esc(contract)})")
		rate = format_decimal(ref["fx_rate"], format="#,##0.#########", locale=locale, numbering_system="default")
		fx_note = "<p>" + esc(_("1 {0} = {1} {2}").format(contract, rate, currency)) + "</p>"
		fx_note += "<p>" + esc(_("Amounts marked ≈ are estimates.")) + "</p>"
	nights = "".join(
		f"<tr><td>{esc(n['date'])}</td><td {right}>{money(n['rate'])}</td>"
		f"{contract_cell(contract_rates.get(n['date']))}</tr>" for n in q["nights"])
	lines = "".join(
		f"<tr><td>{esc(x['description'])}</td><td {right}>{money(x['amount'])}</td></tr>"
		for x in q["lines"])
	display = t.get("tax_display")
	tax_row = (f"<tr><td colspan='2' {right}>{esc(display['text'])}</td></tr>" if display else
	           f"<tr><td>{esc(_(p['tax_label']))}</td><td {right}>{money(t['tax'])}</td></tr>")
	body = (
		f"<p>{esc(p['address'])}<br>{esc(' · '.join(x for x in (p.get('phone'), p.get('email')) if x))}</p>"
		f"<p><b>{esc(_('Guest'))}:</b> {esc(b.get('guest_name') or '')}<br>"
		f"<b>{esc(_('Stay'))}:</b> {esc(b['check_in_date'])} → {esc(b['check_out_date'])}"
		f" · {esc(_('{0} night(s)').format(b['nights']))} · {esc(b.get('room_type_name') or '')}</p>"
		+ fx_note
		+ (f"<table><thead><tr><th>{esc(_('Night'))}</th><th {right}>"
		   f"{rate_header}</th></tr></thead><tbody>{nights}</tbody></table>"
		   if nights else "")
		+ f"<h2>{esc(_('Price'))}</h2><table><tbody>{lines}"
		+ tax_row
		+ f"<tr><td><b>{esc(_('Total'))}</b></td><td {right}><b>{money(t['total'])}</b></td></tr>"
		+ (f"<tr><td>{esc(_('Deposit to confirm'))}</td><td {right}>{money(t['deposit_due'], recorded=True)}</td></tr>"
		   if t["deposit_due"] > 0 and not q.get("confirmation") else "")
		+ (f"<tr><td>{esc(_('Total in rate currency'))}</td>"
		   f"{contract_cell({'contract_rate': ref['contract_totals']['total'], 'estimated': True})}</tr>" if ref else "")
		+ "</tbody></table><h2>" + esc(_("Terms")) + "</h2><ul>"
		+ "".join(f"<li>{esc(x)}</li>" for x in q["terms"]) + "</ul>")
	meta = " · ".join([p["property_name"], b["name"], _("Issued {0}").format(q["issued_on"])])
	if confirmation := q.get("confirmation"):
		body += "<h2>" + esc(_("Deposits received")) + "</h2><table>"
		for row in confirmation["deposits"]:
			body += f"<tr><td>{esc(row['receipt_no'])}</td><td>{money(row['amount'], recorded=True)}</td></tr>"
		body += f"</table><p>{esc(_('Total deposits received'))}: {money(confirmation['received'], recorded=True)}</p>"
		body += f"<p>{esc(_('Balance due'))}: {money(confirmation['balance_due'], recorded=True)}</p>"
		if confirmation["instructions"]:
			body += "<h2>" + esc(_("Payment instructions")) + "</h2>"
			body += "".join(f"<p>{esc(line)}</p>" for line in confirmation["instructions"])
	title = _("Booking Confirmation") if q.get("confirmation") else _("Booking Quotation")
	return _page_html(title, meta, body, lang)


def _sent_recently(res, version: str) -> bool:
	"""This version of the booking's quotation already went out within the
	last QUOTE_RESEND_SECONDS (the quotation_emailed log row)."""
	from frappe.utils import add_to_date
	since = add_to_date(now_datetime(), seconds=-QUOTE_RESEND_SECONDS)
	for snap in frappe.get_all("Agent Action Log", filters={
			"action_type": "quotation_emailed", "reference_doctype": "Reservation",
			"reference_name": res.name, "executed_at": (">", since)},
			pluck="after_snapshot"):
		try:
			if (json.loads(snap or "{}") or {}).get("version") == version:
				return True
		except (ValueError, TypeError, AttributeError):
			continue
	return False


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
def booking_quotation(reservation: str):
	"""One booking's quotation / proforma: the hotel, the stay, each night's
	booked rate, the totals and deposit, and the cancellation terms. The
	same layout as group_quotation. Nothing is posted."""
	from kamra.crs import assert_property_access
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	return _booking_quotation(res)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Hotel Admin")
def email_booking_quotation(reservation: str):
	"""Email the booking's quotation to the booker, as a PDF, through
	Frappe's own email: a Communication logged on the Reservation and sent
	by the site's outgoing account. It goes to the address on record only
	(the guest profile's email); no other recipient, cc or bcc can be given.
	The mail is queued (status "Queued"); Frappe's Email Queue delivers it.
	Refuses with QUOTE_NO_EMAIL_ACCOUNT, QUOTE_NO_RECIPIENT_EMAIL,
	QUOTE_BOOKING_CLOSED, or QUOTE_RECENTLY_SENT when the same version of
	the quotation went out less than a minute ago."""
	from frappe.core.doctype.communication.email import make
	from frappe.email.doctype.email_account.email_account import EmailAccount
	from frappe.utils.pdf import get_pdf

	from kamra.crs import assert_property_access
	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	if res.status not in _QUOTE_STATUSES:
		_refuse_quote("QUOTE_BOOKING_CLOSED")
	if not EmailAccount.find_outgoing(match_by_doctype="Reservation"):
		_refuse_quote("QUOTE_NO_EMAIL_ACCOUNT")
	email = _quotation_recipient(res)
	if not email:
		_refuse_quote("QUOTE_NO_RECIPIENT_EMAIL")
	# one send per quotation version a minute; the row lock makes a double
	# click wait for the first send's log row
	frappe.db.get_value("Reservation", res.name, "name", for_update=True)
	q = _booking_quotation(res)
	if _sent_recently(res, q["version"]):
		_refuse_quote("QUOTE_RECENTLY_SENT")
	subject = _("Quotation {0} from {1}").format(res.name, q["property"]["property_name"])
	message = _("Dear {0}, please find your quotation for {1} to {2} attached. "
	            "Reference {3}.").format(res.guest_name or _("Guest"),
	                                     q["booking"]["check_in_date"],
	                                     q["booking"]["check_out_date"], res.name)
	filename = f"Quotation-{res.name}.pdf"
	if q.get("confirmation"):
		subject = _("Booking Confirmation") + f" · {res.name} · " + q["property"]["property_name"]
		message = f"{subject}\n{q['booking']['check_in_date']} → {q['booking']['check_out_date']}"
		filename = f"Booking Confirmation-{res.name}.pdf"
	pdf = get_pdf(_booking_quotation_html(q))
	comm = make(doctype="Reservation", name=res.name, subject=subject,
	            content=frappe.utils.escape_html(message), recipients=[email],
	            send_email=1,
	            attachments=[{"fname": filename, "fcontent": pdf}])
	from kamra.savings import log_action
	log_action("quotation_emailed", "Reservation", res.name, res.property,
	           rationale=f"Quotation PDF to {email} ({comm['name']})",
	           after_snapshot={"version": q["version"], "to": email,
	                           "communication": comm["name"]})
	# Frappe queues the mail; the Email Queue sends it
	return {"ok": True, "status": "Queued", "sent_to": email,
	        "communication": comm["name"]}


def _issued_proforma(name, *, lock=False):
	from kamra.crs import assert_property_access

	doc = frappe.get_doc("Proforma Folio", name, for_update=lock)
	assert_property_access(doc.property)
	return doc


@frappe.whitelist()
@require_roles(*PROFORMA_DELIVERY_ROLES)
def latest_folio_proforma(folio: str):
	"""Open the most recent issued guest document without exposing the live ledger."""
	from kamra.crs import assert_property_access

	prop = frappe.db.get_value("Folio", folio, "property")
	assert_property_access(prop)
	if not prop:
		return None
	row = frappe.db.get_value("Proforma Folio", {"folio": folio, "property": prop},
		["name", "generated_on", "payload", "grand_total", "balance"], as_dict=True,
		order_by="generated_on desc, creation desc, name desc")
	if not row:
		return None
	inv = json.loads(row.payload)

	def fields(source, keys):
		return {key: source.get(key) for key in keys}

	line_fields = ("posting_date", "stay_date", "description", "charge_type", "total")
	bill = inv["folio"]
	return {"proforma": row.name, "issued_on": str(row.generated_on)[:10], "invoice": {
		"property": inv["property"], "guest": {"name": inv["guest"]["name"]},
		"bill_to": fields(inv["bill_to"], ("name",)) if inv.get("bill_to") else None,
		"stay": fields(inv.get("stay") or {}, ("reservation", "room", "room_number", "room_type",
			"room_type_name", "check_in", "check_out", "nights")),
		"folio": {"name": folio, "payments_total": bill["payments_total"], "charges": []},
		"lines": [fields(line, line_fields) for line in inv.get("lines", bill.get("charges") or [])],
		"projected_lines": [fields(line, line_fields) for line in inv.get("projected_lines") or []],
		"payments": [fields(payment, ("row", "posting_date", "amount", "mode", "mode_label",
			"reference", "receipt_no", "payment_entry")) for payment in inv.get("payments") or []],
		"estimate": inv.get("estimate") or {"grand_total": row.grand_total, "balance": row.balance},
		"tax_display": inv.get("tax_display"),
	}}


def _proforma_pdf(doc):
	from html import escape

	from frappe.utils.pdf import get_pdf

	from kamra.custom_reports import _page_html
	from kamra.ledger import _money, _settlement_places
	from kamra.pricing import _minor_unit

	invoice = json.loads(doc.payload)
	prop, guest = invoice["property"], invoice["guest"]
	folio, stay = invoice["folio"], invoice.get("stay") or {}
	estimate = invoice.get("estimate") or {"grand_total": doc.grand_total, "balance": doc.balance}
	currency = prop.get("currency") or ""
	places = _minor_unit(currency)

	def text(value):
		return escape(str(value if value is not None else ""))

	def money(value):
		digits = places or _settlement_places(0, value)
		return text(f"{currency} {_money(value):,.{digits}f}".strip())

	def total(label, value):
		return f"<p>{text(label)}: {money(value)}</p>"

	hotel = prop.get("legal_name") or prop.get("name")
	payee = ((invoice.get("bill_to") or {}).get("name") or "").strip()
	guest_name = (guest.get("name") or "").strip()
	addressee = f"{text(_('Bill to'))}: {text(payee)}" if payee else text(guest_name)
	if payee and guest_name and payee != guest_name:
		addressee += f"<br>{text(_('Guest'))}: {text(guest_name)}"
	stay_details = [stay.get(key) for key in ("reservation", "room_number", "room_type_name", "check_in", "check_out")]
	body = [f"<h2>{text(hotel)}</h2><p>{text(prop.get('address'))}</p>",
		f"<p>{addressee}</p><p>{text(' · '.join(str(v) for v in stay_details if v))}</p>",
		f"<table><thead><tr><th>{text(_('Date'))}</th><th>{text(_('Description'))}</th>",
		f"<th>{text(_('Amount'))}</th></tr></thead><tbody>"]
	posted = invoice.get("commercial_lines") or invoice.get("lines", folio.get("charges") or [])
	projected = invoice.get("commercial_projected_lines")
	if projected is None:
		projected = invoice.get("projected_lines") or []
	for index, line in enumerate([*posted, *projected]):
		description = text(line.get("description") or line.get("charge_type"))
		if line.get("included_elements"):
			description += f" ({text(_('Includes {0}').format(', '.join(str(el) for el in line['included_elements'])))})"
		if index >= len(posted):
			description += f" ({text(_('Projected'))})"
		body.append(f"<tr><td>{text(line.get('stay_date') or line.get('posting_date'))}</td><td>{description}</td><td>{money(line['total'])}</td></tr>")
	body.append(f"</tbody></table><h2>{text(_('Deposits and payments received'))}</h2>")
	for row in invoice.get("payments") or []:
		details = (row.get("posting_date"), row.get("receipt_no"), row.get("mode_label") or row.get("mode"), row.get("reference"))
		body.append(f"<p>{text(' · '.join(str(v) for v in details if v))} · {money(row['amount'])}</p>")
	body.append(total(_("Estimated total"), estimate["grand_total"]))
	tax = invoice.get("tax_display")
	if tax and flt(tax.get("amount")) > 0:
		label = _("of which {0} ≈") if tax.get("inclusive") else _("{0} ≈")
		body.append(total(label.format(tax["label"]), tax["amount"]))
	body.append(total(_("Less received"), folio["payments_total"]))
	balance = _money(estimate["balance"])
	body.append(total(_("Estimated balance due"), max(0, balance)))
	if balance < 0:
		body.append(total(_("Credit on stay"), -balance))
	body.append("<footer>" + text(_("Pro forma – estimate only, not a tax invoice. The tax invoice is issued at check-out.")) + "</footer>")
	meta = f"{doc.name} · {str(doc.generated_on)[:10]}"
	return get_pdf(_page_html(_("Proforma"), meta, "".join(body), getattr(frappe.local, "lang", "en")))


@frappe.whitelist(methods=["GET"])
@require_roles(*PROFORMA_DELIVERY_ROLES)
def download_proforma_pdf(proforma: str):
	doc = _issued_proforma(proforma)
	frappe.local.response.update(filename=f"{doc.name}.pdf", filecontent=_proforma_pdf(doc), type="download")


def _named_window_guest(bill, res):
	"""Resolve the printed name within this stay; names alone are not guest identifiers."""
	name = bill.bill_to_name.strip().casefold()
	occupants = res.get("occupants") if res else ()
	matches = [o for o in occupants or () if (o.full_name or "").strip().casefold() == name]
	guest = frappe.db.get_value("Guest", bill.guest, ["name", "full_name", "email"], as_dict=True) if bill.guest else None
	if guest and (guest.full_name or "").strip().casefold() == name:
		# Two people on the stay with the printed name make the addressee ambiguous.
		return None if matches else guest
	if len(matches) != 1:
		return None
	occupant = matches[0]
	# Stay Occupant has no Guest link or email. Corroborate the profile with its recorded ID or phone.
	if not (occupant.phone or (occupant.id_type and occupant.id_number)):
		return None
	match = {"full_name": occupant.full_name.strip()}
	for field in ("phone", "id_type", "id_number"):
		if occupant.get(field):
			match[field] = occupant.get(field)
	guests = frappe.get_all("Guest", filters=match, fields=["name", "email"], limit=2)
	return guests[0] if len(guests) == 1 else None


def _proforma_party(bill, res, company, guest_email):
	"""Fingerprint the payee and contact used for this particular estimate."""
	import hashlib

	if bill.reservation and not res:
		return None, None
	booker = res.get("booking_contact_email") if res else None
	preference = res.get("contact_preference") if res else None
	window_guest = None
	if bill.payee_type == "Travel Agent":
		email = bill.payee_agent and frappe.db.get_value("Travel Agent", bill.payee_agent, "contact_email")
	elif bill.payee_type == "Company":
		email = bill.payee_company and frappe.db.get_value("Corporate Account", bill.payee_company, "contact_email")
	elif not bill.payee_type and (bill.folio_type in ("Company", "Account") or (company and bill.folio_type == "Group")):
		email = company and frappe.db.get_value("Corporate Account", company, "contact_email")
	elif bill.get("bill_to_name"):
		guest = _named_window_guest(bill, res)
		if not guest:
			return None, None
		window_guest, email = guest.name, guest.email
	elif bill.guest and (not res or (bill.payee_type == "Guest" and bill.guest != res.guest)):
		window_guest = bill.guest if res else None
		email = frappe.db.get_value("Guest", bill.guest, "email")
	elif bill.payee_type == "Guest":
		email = guest_email if res and res.guest and res.guest == bill.guest else None
	elif res and bill.guest and bill.guest != res.guest:
		return None, None
	elif preference == "Booker":
		email = booker
	else:
		email = guest_email or booker
		if not email and company:
			email = frappe.db.get_value("Corporate Account", company, "contact_email")
	email = (email or "").strip()
	identity = [bill.property, bill.name, bill.reservation, bill.guest, res.guest if res else None,
		company, bill.payee_type, bill.payee_agent, bill.get("bill_to_name"), bill.get("group_booking"),
		res.get("booked_by_name") if res else None, preference, email]
	if window_guest or bill.payee_type == "Travel Agent":
		identity.append(window_guest or bill.payee_agent)
	elif bill.payee_type == "Company" and bill.payee_company != company:
		identity.append(bill.payee_company)
	return hashlib.sha256(json.dumps(identity).encode()).hexdigest(), email


def _verified_proforma_recipient(doc):
	issued = json.loads(doc.payload).get("delivery_party")
	bill = frappe.get_doc("Folio", doc.folio, for_update=True)
	if issued and doc.property == bill.property and doc.reservation == bill.reservation:
		res = frappe.get_doc("Reservation", bill.reservation, for_update=True) if bill.reservation else None
		if not res or res.property == doc.property:
			guest_email = frappe.db.get_value("Guest", res.guest, "email") if res and res.guest else None
			live, recipient = _proforma_party(bill, res, _folio_bill_company(bill, res), guest_email)
			if issued == live:
				return recipient
	frappe.throw(_("The recipient could not be verified. Please issue a new proforma."))


@frappe.whitelist(methods=["POST"])
@require_roles(*PROFORMA_DELIVERY_ROLES)
def email_proforma(proforma: str):
	from frappe.core.doctype.communication.email import _make
	from frappe.email.doctype.email_account.email_account import EmailAccount
	from frappe.utils import add_to_date

	doc = _issued_proforma(proforma, lock=True)
	since = add_to_date(now_datetime(), seconds=-QUOTE_RESEND_SECONDS)
	if frappe.db.get_value("Communication", {"reference_doctype": doc.doctype, "reference_name": doc.name,
			"communication_medium": "Email", "sent_or_received": "Sent", "creation": (">", since)},
			"name", for_update=True):
		frappe.throw("QUOTE_RECENTLY_SENT: " + _("This proforma was emailed less than a minute ago."))
	if not EmailAccount.find_outgoing(match_by_doctype=doc.doctype):
		_refuse_quote("QUOTE_NO_EMAIL_ACCOUNT")
	email = _verified_proforma_recipient(doc)
	if not email:
		_refuse_quote("QUOTE_NO_RECIPIENT_EMAIL")
	subject = _("Proforma") + f" · {doc.name}"
	# The endpoint authorizes delivery for the quotation roles, including Revenue Manager.
	comm = _make(doctype=doc.doctype, name=doc.name, subject=subject, content=frappe.utils.escape_html(subject),
		recipients=[email], send_email=1, attachments=[{"fname": f"{doc.name}.pdf", "fcontent": _proforma_pdf(doc)}])
	return {"ok": True, "status": "Queued", "sent_to": email, "communication": comm["name"]}

def _group_money(gb, prices, rooming, group_folios, member_folios) -> dict:
	"""The group's room money: what the block is worth, what the named
	rooms are booked at, the advance on the group bill, everything paid so
	far on the group's bills, and what is still to pay - the open balances
	on those bills, plus the booked room nights not charged yet."""
	live = [r for r in rooming if r.status in ("Confirmed", "Checked In", "Checked Out")]
	booked = sum(flt(r.amount_after_tax) for r in live)
	folios = [f.name for f in group_folios + member_folios]
	posted = flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(total), 0) FROM `tabFolio Charge`
		   WHERE parent IN %(f)s AND (charge_type IN ('Room', 'Meal Plan', 'Room Levy', 'Extra Guests')
		   OR (charge_type = 'Cleaning Fee' AND auto_posted = 1))""",
		{"f": folios or [""]})[0][0])
	open_balances = sum(f.settlement_balance for f in group_folios + member_folios)
	# the advance alone: a settlement on the same bill is not a deposit
	deposits = flt(frappe.db.sql(
		"""SELECT COALESCE(SUM(amount), 0) FROM `tabFolio Payment`
		   WHERE parent IN %(f)s AND payment_kind = 'Advance'""",
		{"f": [f.name for f in group_folios] or [""]})[0][0])
	from kamra.ledger import _currency_places, _round_currency
	places = max(_currency_places(gb.property), 2)
	paid = sum(flt(f.payments_total) for f in group_folios + member_folios)
	return {"block_value": prices["total"], "booked": _round_currency(booked, places),
	        "deposits": _round_currency(deposits, places), "paid": _round_currency(paid, places),
	        "deposit_due": flt(gb.get("deposit_due")),
	        "due": _round_currency(max(0.0, open_balances + max(0.0, booked - posted)), places)}


def _group_attrition(gb, prices: dict) -> dict:
	"""How much of the block the group has picked up, in room-nights, and
	the fee its allowed shortfall (attrition %) permits for the rest."""
	from kamra.group_blocks import effective_cutoff, unpicked_by_night
	from kamra.ledger import _currency_places, _round_currency
	places = max(_currency_places(gb.property), 2)
	blocked = sum(r["room_nights"] for r in prices["rows"])
	held = sum(sum(unpicked_by_night(gb.name, r["room_type"]).values())
	           for r in prices["rows"])
	picked = max(0, blocked - held)
	allowed = flt(gb.get("attrition_pct"))
	short = max(0.0, blocked * (1 - allowed / 100) - picked)
	per_rn = prices["total"] / blocked if blocked and prices["total"] is not None else 0
	days = (effective_cutoff(gb.cutoff_date, gb.check_in_date) - getdate(nowdate())).days
	pct = round(picked / blocked * 100, 1) if blocked else 100.0
	return {"blocked_room_nights": blocked, "picked_room_nights": picked,
	        "pickup_pct": pct, "allowed_pct": allowed,
	        "shortfall_room_nights": round(short, 1),
	        "fee_estimate": _round_currency(short * per_rn, places) if prices["total"] is not None else None,
	        "days_to_cutoff": days,
	        # a warning matters until the group arrives, not after it has stayed
	        "warn": bool(blocked) and gb.status == "Confirmed"
	        and getdate(nowdate()) <= getdate(gb.check_in_date)
	        and pct < 100 - allowed and days <= 7}


@frappe.whitelist()
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def group_detail(group_booking: str):
	"""Everything Group Rooms Control needs: the block, per-type pickup,
	the rooming list, the tied event and the master folio."""
	from kamra.crs import assert_property_access
	from kamra.group_blocks import _unpicked, effective_cutoff, parse_nightly
	gb = frappe.get_doc("Group Booking", group_booking)
	assert_property_access(gb.property)
	released_on = frappe.db.get_value("Group Booking", gb.name, "released_on") \
		if frappe.db.has_column("Group Booking", "released_on") else None
	pickup = []
	for b in gb.blocks:
		picked = frappe.db.count("Reservation", {
			"group_booking": gb.name, "room_type": b.room_type,
			"status": ("in", ["Confirmed", "Checked In", "Checked Out"])})
		pickup.append({
			"room_type": b.room_type,
			"rooms_blocked": b.rooms_blocked,
			"block_rate": b.block_rate,
			"nightly_counts": parse_nightly(b.get("nightly_counts")),
			"picked_up": picked,
			"remaining": _unpicked(gb.name, b.room_type),
			"rooms_released": int(b.get("rooms_released") or 0) if released_on else 0,
		})
	prices = _block_prices(gb.property, str(gb.check_in_date), str(gb.check_out_date), [
		{"room_type": b.room_type, "rooms_blocked": b.rooms_blocked,
		 "block_rate": b.block_rate, "nightly_counts": b.get("nightly_counts")}
		for b in gb.blocks], company=gb.get("company"), rate_plan=gb.get("rate_plan"), group_booking=gb.name, allow_unavailable=True)
	rooming = frappe.get_all(
		"Reservation",
		filters={"group_booking": gb.name},
		fields=["name", "guest", "guest_name", "room_type", "room", "status",
		        "check_in_date", "check_out_date", "pays_own_charges", "amount_after_tax"],
		order_by="creation asc")
	numbers = dict(frappe.get_all(
		"Room", filters={"name": ("in", [r.room for r in rooming if r.room])},
		fields=["name", "room_number"], as_list=True)) if rooming else {}
	phones = dict(frappe.get_all(
		"Guest", filters={"name": ("in", [r.guest for r in rooming] or [""])},
		fields=["name", "phone"], as_list=True))
	# each room's own bill (extras, and the room when it pays its own):
	# what that guest still owes at check-out
	from kamra.folio import credit_note_positions, receipt_rows, sales_invoice_field
	fields = ["name", "reservation", "payments_total", "grand_total", "balance", *sales_invoice_field()]
	group_folios = frappe.get_all("Folio", filters={
		"property": gb.property, "group_booking": gb.name, "folio_type": "Group"}, fields=fields)
	member_folios = frappe.get_all("Folio", filters={
		"property": gb.property, "reservation": ("in", [r.name for r in rooming] or [""]),
		"folio_type": ("!=", "Group")}, fields=fields)
	all_folios = group_folios + member_folios
	for f, pos in zip(all_folios, credit_note_positions(all_folios, gb.property, read_note_numbers=False), strict=True):
		f.settlement_balance = pos["settlement_balance"]
	own = {}
	for f in member_folios:
		own[f.reservation] = own.get(f.reservation, 0) + f.settlement_balance
	type_names = dict(frappe.get_all(
		"Room Type", filters={"property": gb.property},
		fields=["name", "room_type_name"], as_list=True))
	for p in pickup:
		p["room_type_name"] = type_names.get(p["room_type"], p["room_type"])
	from kamra.ledger import _currency_places, _round_currency
	places = max(_currency_places(gb.property), 2)
	for r in rooming:
		r["room_number"] = numbers.get(r.room)
		r["is_master"] = r.name == gb.get("master_reservation")
		r["phone"] = phones.get(r.guest)
		r["room_type_name"] = type_names.get(r.room_type, r.room_type)
		r["own_balance"] = _round_currency(own.get(r.name, 0), places)
		r["amount"] = flt(r.amount_after_tax)
	event = None
	if gb.get("event"):
		event = frappe.db.get_value(
			"Venue Booking", gb.event,
			["name", "venue", "event_type", "event_date", "status",
			 "attendees", "quoted_amount"], as_dict=True)
	bill = _select_group_folio(gb.name)
	master = bill.name if bill else None
	# the rooms the group has: per type, the block or the live bookings,
	# whichever is more (a group booked straight off create_group_booking
	# has no block at all, only its reservations)
	per_type = {b.room_type: int(b.rooms_blocked or 0) for b in gb.blocks}
	live = {}
	for r in rooming:
		if r.status in ("Confirmed", "Checked In", "Checked Out"):
			live[r.room_type] = live.get(r.room_type, 0) + 1
	rooms_total = sum(max(per_type.get(t, 0), live.get(t, 0))
	                  for t in set(per_type) | set(live))
	from kamra.business_date import get_business_date
	from kamra.pricing import negotiated_rate_plan
	comp_plan = negotiated_rate_plan(gb.property, gb.company) if gb.company else None
	live_reservations = {r.name for r in rooming if r.status in ("Confirmed", "Checked In", "Checked Out")}
	master_balance = next((f.settlement_balance for f in group_folios if f.name == master), 0)
	from kamra.reservation_state import GROUP_CLOSE_BLOCKING_STATUSES
	protected = (*GROUP_CLOSE_BLOCKING_STATUSES, "No Show")
	return {
		"business_date": get_business_date(gb.property),
		"can_cancel_empty_group": gb.status != "Cancelled" and not any(r.status in protected for r in rooming)
			and not _group_bill_with_activity(gb.name),
		"comp_governance": comp_rate_governance(gb.property, comp_plan),
		"group": {
			"rooms_total": rooms_total,
			"name": gb.name, "group_name": gb.group_name, "property": gb.property,
			"company": gb.company, "status": gb.status,
			"group_type": gb.get("group_type"),
			"master_reservation": gb.get("master_reservation"),
			"master_pays": gb.get("master_pays"),
			"in_house": sum(1 for r in rooming if r.status == "Checked In"),
			"check_in_date": str(gb.check_in_date),
			"check_out_date": str(gb.check_out_date),
			"cutoff_date": str(gb.cutoff_date) if gb.cutoff_date else None,
			"released_on": str(released_on) if released_on else None,
			"holds_inventory": gb.status == "Confirmed" and not released_on
			and effective_cutoff(gb.cutoff_date, gb.check_in_date)
			>= getdate(nowdate()),
			"notes": gb.notes,
			"attrition_pct": flt(gb.get("attrition_pct")),
			"deposit_due": flt(gb.get("deposit_due")),
		},
		"pickup": pickup,
		"quote_available": prices["total"] is not None,
		"quote_refusal": prices.get("refusal"),
		"money": _group_money(gb, prices, rooming, group_folios, [f for f in member_folios if f.reservation in live_reservations]),
		"attrition": _group_attrition(gb, prices),
		"room_types": [{"name": k, "room_type_name": v} for k, v in type_names.items()],
		"can_set_rate": _can_set_rate(),
		"rooming_list": rooming,
		"event": event,
		"master_folio": master,
		"receipts": receipt_rows({"group_booking": gb.name, "property": gb.property, "folio_type": "Group"},
		                         kinds=("Advance", "Payment", "Refund")),
		"master_folio_status": bill.status if bill else None,
		"master_folio_balance": _round_currency(master_balance, places),
	}


def _group_bill_with_activity(group_booking: str, *, for_update=False):
	"""An open posting-master window that must be settled or refunded first."""
	from kamra.folio import security_deposit_held_on_folio

	names = frappe.qb.get_query(
		"Folio", fields=["name"], filters={"group_booking": group_booking, "folio_type": "Group", "status": "Open"},
		order_by="name", for_update=for_update,
	).run(pluck=True)
	for name in names:
		bill = frappe.get_doc("Folio", name, for_update=for_update)
		if bill.balance or bill.charges or bill.payments_total or security_deposit_held_on_folio(bill):
			return name
	return None


def _group_rooms(group_booking: str, reservations, statuses: tuple, *, for_update=False) -> list:
	"""The group's reservations in `statuses`: the ones picked on the
	rooming list, or every room when nothing is picked."""
	from kamra.crs import assert_property_access
	assert_property_access(
		frappe.db.get_value("Group Booking", group_booking, "property"))
	if isinstance(reservations, str):
		reservations = json.loads(reservations) if reservations.strip() else []
	filters = {"group_booking": group_booking, "status": ("in", statuses)}
	if reservations:
		filters["name"] = ("in", list(reservations))
	return frappe.db.get_values(
		"Reservation", filters, ["name", "room", "status", "check_in_date", "check_out_date"],
		as_dict=True, order_by="creation asc", for_update=for_update)


def _each_room(rows: list, fn) -> dict:
	"""Run `fn` on every room in its own savepoint, so one bad room is
	rolled back and reported without stopping the rest. Re-raises database
	deadlocks / snapshot conflicts (which roll back the whole transaction)."""
	results = []
	for i, r in enumerate(rows):
		sp = f"kamra_group_room_{i}"
		frappe.db.savepoint(sp)
		try:
			results.append({"reservation": r.name, **(fn(r) or {})})
		except Exception as e:
			if _is_snapshot_conflict(e):
				raise
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			resp = getattr(frappe.local, "response", None)
			if isinstance(resp, dict):
				resp.pop("refusal", None)
			results.append({"reservation": r.name, "error": str(e)})
	return {"results": results}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def set_rooming_names(group_booking: str, names):
	"""Name the rooms of a group from the rooming list.
	`names` = [{"reservation": ..., "guest_name": ..., "phone": ...}, ...].
	Each named room gets its own guest profile (an existing one when the
	phone matches) and its open guest folio follows. Rows left blank or
	unchanged are skipped."""
	if isinstance(names, str):
		names = json.loads(names)
	wanted = {n.get("reservation"): n for n in names if n.get("reservation")}
	rows = _group_rooms(group_booking, list(wanted) or ["-"],
	                    ("Confirmed", "Checked In"))

	def rename(r):
		row = wanted[r.name]
		guest_name = (row.get("guest_name") or "").strip()
		phone = (row.get("phone") or "").strip() or None
		res = frappe.get_doc("Reservation", r.name)
		current_phone = frappe.db.get_value("Guest", res.guest, "phone")
		if not guest_name or (guest_name == res.guest_name
		                      and (not phone or phone == current_phone)):
			return {"unchanged": 1}
		guest = _guest_for_row(guest_name, phone, res.property)
		res.guest = guest
		res.guest_name = frappe.db.get_value("Guest", guest, "full_name")
		res.save()
		for folio in frappe.get_all(
				"Folio", filters={"reservation": res.name, "folio_type": "Guest",
				                  "status": "Open"}, pluck="name"):
			frappe.db.set_value("Folio", folio,
			                    {"guest": guest, "guest_name": res.guest_name})
		return {"guest": guest, "guest_name": res.guest_name}

	return _each_room(rows, rename)


def _assign_free_room(reservation: str) -> str | None:
	"""Put a confirmed stay with no room number into a free room of its
	type (the group's own held rooms count as free for it). An arrival due
	today only gets a room nobody is still checked in to."""
	res = frappe.get_doc("Reservation", reservation)
	if res.room:
		return res.room
	free = available_rooms(
		res.property, res.room_type, str(res.check_in_date),
		str(res.check_out_date), group_booking=res.get("group_booking"),
		ready_now=1)
	if not free:
		return None
	res.room = free[0]["name"]
	res.save()
	return res.room


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def group_assign_rooms(group_booking: str, reservations=None):
	"""Give every confirmed room of the group that has no room number a
	free room of its type (the picked ones, or all)."""
	def one(r):
		if r.room:
			return {"unchanged": 1}
		room = _assign_free_room(r.name)
		if not room:
			return {"skipped": "No free room of this type"}
		return {"assigned": 1,
		        "room_number": frappe.db.get_value("Room", room, "room_number")}

	return _each_room(
		_group_rooms(group_booking, reservations, ("Confirmed",)), one)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def group_cancel(group_booking: str, reservations=None,
                 reason: str = "Guest request", waive_fee: int = 0):
	"""Cancel the group's confirmed rooms (the picked ones, or all), each
	under the cancellation policy. A full cancellation also closes an empty
	group. A room that has stayed keeps the group open."""
	from kamra.crs import assert_property_access
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	from kamra.reservation_state import GROUP_CLOSE_BLOCKING_STATUSES
	from kamra.savings import log_action

	prop = frappe.db.get_value("Group Booking", group_booking, "property")
	assert_property_access(prop)
	lock_property_for_inventory(prop)
	gb = frappe.db.get_value("Group Booking", group_booking, ["status", "property"],
	                         as_dict=True, for_update=True)
	out = _each_room(
		_group_rooms(group_booking, reservations, ("Confirmed",), for_update=True),
		lambda r: {"cancelled": 1, **(cancel_reservation(
			r.name, reason=reason, waive_fee=cint(waive_fee)) or {})})
	cancelled_rooms = any(x.get("cancelled") for x in out["results"])
	if not gb or gb.status == "Cancelled" or (reservations is not None and not cancelled_rooms):
		return out
	protected = GROUP_CLOSE_BLOCKING_STATUSES
	if not cancelled_rooms:
		protected += ("No Show",)
	if frappe.db.get_value("Reservation", {"group_booking": group_booking, "status": ("in", protected)},
	                       "name", for_update=True):
		return out
	bill = _group_bill_with_activity(group_booking, for_update=True)
	if bill:
		if cancelled_rooms:
			return {**out, "group_cancelled": 0, "notice": _(
				"The group remains open. Settle or refund the group bill and close it before cancelling the group.")}
		frappe.throw(_("Settle or refund group bill {0} and close it before cancelling the group.").format(bill))
	frappe.db.set_value("Group Booking", group_booking, "status", "Cancelled")
	log_action("group_cancel", "Group Booking", group_booking, gb.property, rationale=reason)
	out["group_cancelled"] = 1
	return out


def _group_room_target_dates(r, old_ci, old_co, new_ci, new_co):
	"""Compute one group room's target (check_in, check_out) relative to group move."""
	shift = (new_ci - old_ci).days
	ci, co = getdate(r.check_in_date), getdate(r.check_out_date)
	if (ci, co) == (old_ci, old_co):
		return new_ci, new_co
	ci = max(getdate(add_days(ci, shift)), new_ci)
	co = min(getdate(add_days(co, shift)), new_co)
	if ci >= co:
		frappe.throw(_("This guest's own nights fall outside the new dates."))
	return ci, co


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def group_amend_preview(group_booking: str, check_in_date: str,
                        check_out_date: str, reservations=None):
	"""Read-only preview of moving a group's rooms to new dates: per-room
	billed nights to credit, blocks, confirmation tokens, and group totals."""
	from decimal import Decimal

	from kamra import stay_window
	from kamra.crs import assert_property_access
	from kamra.ledger import _currency_places, _round_currency

	gb = frappe.get_doc("Group Booking", group_booking)
	assert_property_access(gb.property)
	old_ci, old_co = getdate(gb.check_in_date), getdate(gb.check_out_date)
	new_ci, new_co = getdate(check_in_date), getdate(check_out_date)
	if new_co <= new_ci:
		frappe.throw(_("Departure must be after arrival."))

	statuses = ("Confirmed", "Checked In")
	rows = _group_rooms(group_booking, reservations, statuses)
	places = _currency_places(gb.property)

	rooms_out = []
	total_credit = Decimal(0)
	total_overage = Decimal(0)
	total_repost = Decimal(0)
	total_nights = 0
	any_blocked = False
	any_audited = False
	any_redacted = False
	seen_credit_lines: set[tuple[str, str]] = set()

	for r in rows:
		doc = frappe.get_doc("Reservation", r.name)
		orig_in, orig_out = doc.check_in_date, doc.check_out_date
		target_ci = target_co = None
		try:
			target_ci, target_co = _group_room_target_dates(r, old_ci, old_co, new_ci, new_co)
			if stay_window.is_pure_extension(orig_in, orig_out, target_ci, target_co):
				bn = None
			else:
				bn = stay_window.redact_plan_for_caller(
					stay_window.plan(
						doc,
						str(target_ci),
						str(target_co),
						old_check_in=orig_in,
						old_check_out=orig_out,
					)
				)
			pv = _reprice_preview(doc, check_in_date=str(target_ci), check_out_date=str(target_co))
		except Exception as exc:
			if _is_snapshot_conflict(exc) or isinstance(exc, frappe.PermissionError):
				raise
			frappe.clear_messages()
			resp = getattr(frappe.local, "response", None)
			if isinstance(resp, dict):
				resp.pop("refusal", None)
			if isinstance(exc, frappe.ValidationError):
				err_msg = str(exc)
			else:
				frappe.log_error(title=f"Group amend preview failed for {r.name}", defer_insert=True)
				err_msg = _("Could not preview date change for this room.")
			err_row = {
				"reservation": r.name,
				"guest_name": doc.guest_name,
				"room": doc.room,
				"old_check_in": str(orig_in),
				"old_check_out": str(orig_out),
				"error": err_msg,
				"billed_nights": None,
				"credit_total": 0,
				"blocked": [],
				"token": None,
			}
			if target_ci is not None and target_co is not None:
				err_row["new_check_in"] = str(target_ci)
				err_row["new_check_out"] = str(target_co)
			rooms_out.append(err_row)
			continue

		if bn:
			if bn.get("redacted"):
				any_redacted = True
			else:
				room_lines = [
					line
					for night in (bn.get("nights") or [])
					for line in (night.get("lines") or [])
				]
				has_overlap = any(
					(line.get("folio") or "", line.get("name") or "") in seen_credit_lines
					for line in room_lines
					if line.get("name")
				)
				if not has_overlap:
					for line in room_lines:
						if line.get("name"):
							seen_credit_lines.add((line.get("folio") or "", line.get("name") or ""))
					total_credit += Decimal(str(bn.get("credit_total") or 0))
				else:
					for line in room_lines:
						key = (line.get("folio") or "", line.get("name") or "")
						if key[1] and key in seen_credit_lines:
							continue
						if key[1]:
							seen_credit_lines.add(key)
						total_credit += Decimal(str(line.get("total") or 0))
				total_overage += Decimal(str(bn.get("overage_total") or 0))
				total_repost += Decimal(str(bn.get("repost_total") or 0))
			total_nights += len(bn.get("nights") or [])
			if bn.get("blocked"):
				any_blocked = True
			if (bn.get("requires") or {}).get("supervisor"):
				any_audited = True

		rooms_out.append({
			"reservation": r.name,
			"guest_name": doc.guest_name,
			"room": doc.room,
			"old_check_in": str(orig_in),
			"old_check_out": str(orig_out),
			"new_check_in": str(target_ci),
			"new_check_out": str(target_co),
			"price_preview": pv,
			"billed_nights": bn,
			"credit_total": (None if (bn and bn.get("redacted")) else (bn["credit_total"] if bn else 0)),
			"blocked": (bn["blocked"] if bn else []),
			"token": (bn["token"] if bn else None),
		})

	audited_supervisors = []
	if any_audited and not any_redacted:
		for rm in rooms_out:
			bn_sups = (rm.get("billed_nights") or {}).get("audited_supervisors")
			if not rm.get("error") and not rm.get("blocked") and bn_sups is not None:
				audited_supervisors = list(bn_sups)
				break
		else:
			audited_supervisors = stay_window.audited_approvers_for(gb.property, caller=frappe.session.user)

	total_net = total_credit - total_overage - total_repost
	return {
		"group_booking": gb.name,
		"check_in_date": str(new_ci),
		"check_out_date": str(new_co),
		"rooms": rooms_out,
		"credit_total": None if any_redacted else _round_currency(total_credit, places),
		"overage_total": None if any_redacted else _round_currency(total_overage, places),
		"repost_total": None if any_redacted else _round_currency(total_repost, places),
		"net_credit_total": None if any_redacted else _round_currency(total_net, places),
		"nights_count": total_nights,
		"has_blocked": any_blocked,
		"has_audited": any_audited,
		"audited_supervisors": audited_supervisors,
		"redacted": any_redacted,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def group_amend_dates(group_booking: str, check_in_date: str,
                      check_out_date: str, reservations=None,
                      confirm_price: int = 0,
                      reversal_tokens=None,
                      pin: str | None = None,
                      reversal_supervisor_user: str | None = None,
                      reversal_supervisor_pin: str | None = None,
                      reversal_reason: str | None = None):
	"""Move the group's rooms (the picked ones, or all) to new dates. Each
	stay is re-quoted as amend_stay does, so pass confirm_price=1 once the
	desk has accepted that prices may change. When rooms have advance-billed
	nights outside the new dates, call group_amend_preview first and pass
	`reversal_tokens` ({reservation: token}). A guest on their own nights
	keeps them relative to the group's arrival, inside the new dates.

	When every room moved, the group moves too: its rooms per night shift
	with it, and the rooms it still holds must be free on the new dates, or
	the whole change is refused."""
	import json as _json

	from kamra.crs import assert_property_access
	from kamra.group_blocks import _unpicked, effective_cutoff, group_nights, parse_nightly
	gb = frappe.get_doc("Group Booking", group_booking)
	assert_property_access(gb.property)
	old_ci, old_co = getdate(gb.check_in_date), getdate(gb.check_out_date)
	new_ci, new_co = getdate(check_in_date), getdate(check_out_date)
	if new_co <= new_ci:
		frappe.throw(_("Departure must be after arrival."))
	if isinstance(reversal_tokens, str):
		reversal_tokens = frappe.parse_json(reversal_tokens) if reversal_tokens.strip() else {}
	tokens = reversal_tokens if isinstance(reversal_tokens, dict) else {}
	statuses = ("Confirmed", "Checked In")

	def one(r):
		ci, co = _group_room_target_dates(r, old_ci, old_co, new_ci, new_co)
		return {"amended": 1, **(amend_stay(
			r.name, str(ci), str(co), confirm_price=cint(confirm_price),
			confirm_reversal=tokens.get(r.name), pin=pin,
			reversal_supervisor_user=reversal_supervisor_user,
			reversal_supervisor_pin=reversal_supervisor_pin,
			reversal_reason=reversal_reason,
		) or {})}

	sp = "kamra_group_amend"
	frappe.db.savepoint(sp)
	every_room = {r.name for r in _group_rooms(group_booking, None, statuses)}
	out = _each_room(_group_rooms(group_booking, reservations, statuses), one)
	if not every_room <= {x["reservation"] for x in out["results"] if x.get("amended")}:
		return out

	old_nights = group_nights(old_ci, old_co)
	new_nights = group_nights(new_ci, new_co)
	for b in gb.blocks:
		nightly = parse_nightly(b.get("nightly_counts"))
		if nightly:
			by_position = [nightly.get(d, b.rooms_blocked) for d in old_nights]
			moved = {d: by_position[i] if i < len(by_position) else b.rooms_blocked
			         for i, d in enumerate(new_nights)}
			b.nightly_counts = _json.dumps(moved)
			b.rooms_blocked = max(moved.values())
	gb.check_in_date, gb.check_out_date = str(new_ci), str(new_co)
	gb.save()
	if gb.status == "Confirmed" and not gb.get("released_on") \
			and effective_cutoff(gb.cutoff_date, new_ci) >= getdate(nowdate()):
		short = []
		for b in gb.blocks:
			held = _unpicked(gb.name, b.room_type)
			free = len(available_rooms(gb.property, b.room_type, str(new_ci), str(new_co),
			                           group_booking=gb.name)) if held else 0
			if held > free:
				short.append(_("{0}: {1} kept, {2} free").format(b.room_type, held, free))
		if short:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			frappe.throw(_("The rooms kept for this group are not free on those dates. {0}")
			             .format("; ".join(short)))
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def group_check_in(group_booking: str, reservations=None):
	"""Check in a group's arrivals in one go. Rooms still unassigned get
	the same suggestion the tape chart makes; then each stay goes through
	check_in, the same call as a single check-in. One stay that cannot go
	in (no free room) does not stop the rest. IDs, deposits and the
	registration card stay open per room to finish later, as with any
	check-in. `reservations` limits it to some of the group."""
	from kamra.allocation import apply_allocation, suggest_allocation
	from kamra.business_date import get_business_date

	gb = frappe.get_doc("Group Booking", group_booking)
	today = get_business_date(gb.property)
	filters = {"group_booking": gb.name, "status": "Confirmed"}
	if reservations:
		if isinstance(reservations, str):
			reservations = frappe.parse_json(reservations)
		filters["name"] = ("in", list(reservations))
	else:
		filters["check_in_date"] = ("<=", today)
	arrivals = frappe.get_all("Reservation", filters=filters,
	                          fields=["name", "guest_name", "room", "check_in_date"],
	                          order_by="creation asc")
	mine = {a.name: str(a.check_in_date) for a in arrivals if not a.room}
	# suggestions are per arrival date: a late arrival from yesterday too
	for day in sorted(set(mine.values())):
		plan = suggest_allocation(gb.property, day)
		pairs = [{"reservation": p["reservation"], "room": p["suggested_room"]}
		         for p in plan["proposals"] if p["reservation"] in mine]
		if pairs:
			apply_allocation(gb.property, pairs)
	checked_in, skipped, to_finish = [], [], 0
	for a in arrivals:
		sp = f"gci_{len(checked_in) + len(skipped)}"
		frappe.db.savepoint(sp)
		try:
			out = check_in(a.name)
		except Exception as e:
			frappe.db.rollback(save_point=sp)
			frappe.clear_messages()
			skipped.append({"reservation": a.name, "guest_name": a.guest_name,
			                "reason": str(e) or "Could not check in"})
			continue
		pending = out.get("pending_backfill") or []
		to_finish += 1 if pending else 0
		checked_in.append({"reservation": a.name, "guest_name": a.guest_name,
		                   "room": out.get("room"), "keys": out.get("keys"),
		                   "pending": [p["title"] for p in pending]})
	# the same rows in the per-room shape the other group actions return
	results = [{"reservation": x["reservation"], "checked_in": 1} for x in checked_in] \
		+ [{"reservation": x["reservation"], "skipped": x["reason"]} for x in skipped]
	return {"checked_in": checked_in, "skipped": skipped, "to_finish": to_finish,
	        "business_date": today, "results": results}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def save_group_blocks(group_booking: str, blocks, cutoff_date: str | None = None,
                      status: str | None = None, attrition_pct: float | None = None,
                      deposit_due: float | None = None):
	"""Set the room block (list of {room_type, rooms_blocked, block_rate,
	nightly_counts}) and optionally the cutoff/status, allowed shortfall %
	and deposit due. Confirmed blocks hold inventory. A row sent without
	nightly_counts keeps its rooms per night while its Rooms Blocked is
	unchanged; a new Rooms Blocked makes every night that number."""
	import json as _json

	from kamra.group_blocks import parse_nightly
	if isinstance(blocks, str):
		blocks = frappe.parse_json(blocks)
	gb = frappe.get_doc("Group Booking", group_booking)
	before = {b.room_type: b for b in gb.blocks}
	gb.blocks = []
	for b in blocks or []:
		if not b.get("room_type") or not int(b.get("rooms_blocked") or 0):
			continue
		was = before.get(b["room_type"])
		if flt(b.get("block_rate")) != flt(was.block_rate if was else 0) and not _can_set_rate():
			# the block rate is billed, so changing it is a rate decision
			frappe.throw(_("Only a Revenue Manager or Hotel Admin can change a group rate."),
			             frappe.PermissionError)
		nightly = parse_nightly(b.get("nightly_counts"))
		old = before.get(b["room_type"])
		if not nightly and old and old.get("nightly_counts") \
				and int(old.rooms_blocked) == int(b["rooms_blocked"]):
			nightly = parse_nightly(old.nightly_counts)
		gb.append("blocks", {
			"room_type": b["room_type"],
			"rooms_blocked": max(nightly.values()) if nightly else int(b["rooms_blocked"]),
			"block_rate": float(b.get("block_rate") or 0),
			"nightly_counts": _json.dumps(nightly) if nightly else None,
		})
	if attrition_pct is not None:
		gb.attrition_pct = flt(attrition_pct)
	if deposit_due is not None:
		gb.deposit_due = flt(deposit_due)
	if cutoff_date is not None:
		gb.cutoff_date = cutoff_date or None
		# a cutoff pushed back into the future re-opens a released block:
		# its unpicked rooms are held again until the new date
		from kamra.group_blocks import effective_cutoff
		if gb.get("released_on") and effective_cutoff(
				gb.cutoff_date, gb.check_in_date) >= getdate(nowdate()):
			gb.released_on = None
			frappe.db.set_value("Group Booking", gb.name, "released_on", None,
			                    update_modified=False)
	if status:
		gb.status = status
	gb.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "blocks": len(gb.blocks)}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def pickup_group_room(group_booking: str, room_type: str, guest_name: str,
                      phone: str | None = None, adults: int = 2,
                      children: int = 0, idempotency_key: str | None = None,
                      rate_plan: str | None = None,
                      comp_supervisor_user: str | None = None,
                      comp_supervisor_pin: str | None = None):
	"""Name a guest into the block: creates a reservation on the group's
	dates against its held inventory. Every call books a room (a block is
	several identical rooms for one party); pass idempotency_key to make a
	retry safe. A company block whose negotiated plan needs a comp sign-off
	takes comp_supervisor_user + comp_supervisor_pin."""
	gb = frappe.get_doc("Group Booking", group_booking)
	out = create_booking(
		property=gb.property, room_type=room_type,
		check_in_date=str(gb.check_in_date),
		check_out_date=str(gb.check_out_date),
		guest_name=guest_name, phone=phone,
		adults=int(adults), children=int(children),
		rate_plan=rate_plan or gb.get("rate_plan") or None,
		booking_type="Group", company=gb.company,
		group_booking=gb.name, source="Manual",
		idempotency_key=idempotency_key,
		comp_supervisor_user=comp_supervisor_user,
		comp_supervisor_pin=comp_supervisor_pin)
	if not out.get("idempotent_replay"):
		from kamra.savings import log_action
		approver = frappe.db.get_value(
			"Agent Action Log",
			{"action_type": "comp_rate_sign_off", "reference_name": out["reservation"]},
			"approver",
		)
		log_action("group_pickup", "Group Booking", gb.name, gb.property,
		           rationale=f"{guest_name} picked up a {room_type_label(room_type, gb.property)}"
		                     f" from block {gb.group_name}",
		           channel=agent_channel() or "Desk",
		           **({"approver": approver} if approver else {}))
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Revenue Manager", "Kamra Agent")
def create_group_block(property: str, group_name: str, check_in_date: str,
                       check_out_date: str, blocks,
                       company: str | None = None,
                       cutoff_date: str | None = None,
                       venue: str | None = None,
                       event_type: str | None = None,
                       event_date: str | None = None,
                       attendees: int = 0,
                       customer_phone: str | None = None,
                       notes: str | None = None,
                       rate_plan: str | None = None):
	"""One call drafts the whole piece of MICE business: the group, its room
	block, and (optionally) the banquet event - the agent wedge: an inquiry
	agent turns "30 rooms + a 200-pax wedding on Dec 12" into a proposal."""
	if isinstance(blocks, str):
		blocks = frappe.parse_json(blocks)
	if any(flt(b.get("block_rate")) > 0 for b in blocks or []) and not _can_set_rate():
		frappe.throw(_("Only a Revenue Manager or Hotel Admin can set a group rate."),
		             frappe.PermissionError)
	from kamra.booking_refs import resolve_rate_plan, resolve_room_type
	from kamra.pricing import resolve_group_rate_plan
	rate_plan = resolve_rate_plan(property, rate_plan)
	rate_plan = resolve_group_rate_plan(property, rate_plan=rate_plan, company=company)
	gb = frappe.get_doc({
		"doctype": "Group Booking",
		"property": property,
		"group_name": group_name,
		"company": company,
		"rate_plan": rate_plan or None,
		"check_in_date": check_in_date,
		"check_out_date": check_out_date,
		"cutoff_date": cutoff_date,
		"status": "Open",
		"notes": notes,
	})
	for b in blocks or []:
		gb.append("blocks", {
			# agents name room types the way staff do ("Deluxe", "DLX")
			"room_type": resolve_room_type(property, b.get("room_type")),
			"rooms_blocked": int(b.get("rooms_blocked") or 0),
			"block_rate": float(b.get("block_rate") or 0),
		})
	gb.insert(ignore_permissions=True)
	event = None
	if venue:
		ev = frappe.get_doc({
			"doctype": "Venue Booking",
			"property": property,
			"venue": venue,
			"event_type": event_type or "Other",
			"status": "Enquiry",
			"event_date": event_date or check_in_date,
			"customer_name": group_name,
			"customer_phone": customer_phone,
			"company": company,
			"attendees": int(attendees or 0),
			"group_booking": gb.name,
		})
		ev.insert(ignore_permissions=True)
		gb.event = ev.name
		gb.save(ignore_permissions=True)
		event = ev.name
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	from kamra.savings import log_action
	log_action("group_block_drafted", "Group Booking", gb.name, property,
	           minutes_saved=15,
	           rationale=f"Drafted block '{group_name}' "
	                     f"({sum(int(b.get('rooms_blocked') or 0) for b in blocks or [])} rooms"
	                     f"{' + event' if event else ''})")
	return {"group_booking": gb.name, "event": event, "status": gb.status}



@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Revenue Manager", "Housekeeping")
def my_connector_credentials(property: str):
	"""Personal MCP credentials for connecting Claude (or any MCP client)
	AS YOURSELF. The key acts with exactly your roles - Frappe enforces the
	same gates as the UI, so a front-desk connection can do front-desk
	things and nothing more. Regenerating invalidates the old secret.

	Platform-wide / service keys stay on the Developers page (IT admin)."""
	user = frappe.session.user
	api_key = frappe.db.get_value("User", user, "api_key")
	if not api_key:
		api_key = frappe.generate_hash(length=15)
	api_secret = frappe.generate_hash(length=15)
	u = frappe.get_doc("User", user)
	u.api_key = api_key
	u.api_secret = api_secret
	u.save(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	from kamra.savings import log_action
	log_action("connector_key_issued", "User", user,
	           rationale="Personal MCP connector credentials (re)generated")
	return {"api_key": api_key, "api_secret": api_secret,
	        "base_url": frappe.utils.get_url(), "property": property,
	        "user": user}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Revenue Manager", "Housekeeping", "Night Auditor")
def linked_records(doctype: str, name: str):
	"""The connective tissue: for any record, everything it's attached to -
	guest, reservation(s), folio(s), company, group, event - so every screen
	can offer one-tap paths to billing and editing. One endpoint, all types."""
	from kamra.authz import assert_guest_access, assert_record_access, restricted_properties
	if doctype == "Guest":
		assert_guest_access(name)
	elif frappe.db.exists("DocType", doctype):
		assert_record_access(doctype, name)
	out = {"guest": None, "guest_name": None, "reservations": [],
	       "folios": [], "company": None, "group_booking": None,
	       "group_name": None, "event": None, "event_type": None}

	def folios_for(filters):
		from kamra import localization as loc
		rows = frappe.get_all("Folio", filters=filters,
			fields=["name", "property", "folio_type", "status", "balance",
			        "invoice_number"], order_by="creation asc")
		from kamra.folio import project_settlement_balances
		by_property = {}
		for row in rows:
			by_property.setdefault(row.property, []).append(row)
		for prop, group in by_property.items():
			project_settlement_balances(group, prop)
		cache: dict[str, dict] = {}
		for row in rows:
			p = row.get("property")
			if p and p not in cache:
				prop_doc = frappe.get_cached_doc("Property", p)
				pl = loc.pack_for(p).locale(prop_doc)
				cache[p] = {
					"currency": pl.get("currency") or prop_doc.get("currency") or "",
					"currency_symbol": pl.get("currency_symbol", ""),
					"locale": pl.get("locale") or "en-US",
				}
			if p in cache:
				row.update(cache[p])
		return rows

	if doctype == "Reservation":
		r = frappe.db.get_value("Reservation", name,
			["guest", "guest_name", "company", "group_booking"], as_dict=True)
		if not r:
			frappe.throw(frappe._("Reservation not found."))
		out.update(guest=r.guest, guest_name=r.guest_name, company=r.company,
		           group_booking=r.group_booking)
		out["folios"] = folios_for({"reservation": name})
	elif doctype == "Venue Booking":
		v = frappe.db.get_value("Venue Booking", name,
			["company", "group_booking", "customer_name", "event_type"],
			as_dict=True)
		if not v:
			frappe.throw("Event not found.")
		out.update(company=v.company, group_booking=v.group_booking,
		           guest_name=v.customer_name, event=name,
		           event_type=v.event_type)
		if v.group_booking:
			out["folios"] = folios_for(
				{"group_booking": v.group_booking, "folio_type": "Group"})
	elif doctype == "Group Booking":
		g = frappe.db.get_value("Group Booking", name,
			["company", "event", "group_name"], as_dict=True)
		if not g:
			frappe.throw("Group not found.")
		out.update(company=g.company, event=g.event, group_booking=name,
		           group_name=g.group_name)
		if g.event:
			out["event_type"] = frappe.db.get_value(
				"Venue Booking", g.event, "event_type")
		out["folios"] = folios_for(
			{"group_booking": name, "folio_type": "Group"})
	elif doctype == "Guest":
		filters = {"guest": name}
		allowed = restricted_properties()
		if allowed is not None:
			filters["property"] = ("in", sorted(allowed))
		out["guest"] = name
		out["guest_name"] = frappe.db.get_value("Guest", name, "full_name")
		out["reservations"] = frappe.get_all("Reservation",
			filters=filters,
			fields=["name", "status", "check_in_date"],
			order_by="check_in_date desc", limit=5)
		out["folios"] = folios_for(filters)[-5:]
	if out["group_booking"] and not out.get("group_name"):
		out["group_name"] = frappe.db.get_value(
			"Group Booking", out["group_booking"], "group_name")
	return out


@frappe.whitelist()
@require_roles("Front Desk", "Night Auditor", "Finance", "Accounts Manager", "Revenue Manager", "Housekeeping",
               "Kamra Agent", "F&B Manager")
def property_locale(property: str | None = None):
	"""Currency, number locale and tax vocabulary for this property, from its
	localization pack. Drives the frontend's money formatting and tax dropdowns
	so no screen hardcodes ₹ or GST %. `integrations` says which country
	integrations (gateways, tax return, ID checks) this property has."""
	if not property or not property.strip():
		frappe.throw(_("Property is required."), frappe.ValidationError)
	from kamra.erp_bridge import erp_determines_tax
	from kamra.localization import front_desk_vocabulary, integrations, pack_for, services_tax_rate, tender_choices
	from kamra.masters import desk_vocabulary
	from kamra.pricing import tax_basis
	from kamra.settings import get_setting, list_setting
	prop = frappe.get_cached_doc("Property", property)
	pack = pack_for(property)
	loc = dict(pack.locale(prop))
	if prop.get("locale"):
		loc["locale"] = prop.get("locale")
	date_fmt = get_setting(property, "date_format") or ""
	if not isinstance(date_fmt, str) or not date_fmt:
		try:
			from frappe.utils.dateutils import get_user_date_format
			candidate = get_user_date_format()
			date_fmt = candidate if isinstance(candidate, str) else ""
		except Exception:
			date_fmt = ""
	from kamra.cashier import cashier_allowed_modes, cashier_mode_is_allowed
	vocab = front_desk_vocabulary(pack, property)
	allowed = cashier_allowed_modes(property)
	cash_fx_allowed = cashier_mode_is_allowed(vocab["cash_fx_posting_mode"], allowed)
	if not cashier_mode_is_allowed(vocab["foreign_cash_mode"], allowed):
		vocab["foreign_cash_mode"] = None
	if not cash_fx_allowed:
		vocab["cash_fx_posting_mode"] = None
	t_modes = tender_choices(property, cash_fx_allowed=cash_fx_allowed)
	if allowed is not None:
		allowed_set = set(allowed)
		vocab["payment_modes"] = [m for m in vocab["payment_modes"] if m in allowed_set]
		vocab["outlet_payment_modes"] = [m for m in vocab["outlet_payment_modes"] if m in allowed_set]
		if t_modes is not None:
			t_modes = [row for row in t_modes if row["mode"] in allowed_set]
	prop_inclusive = bool(cint(prop.get("rates_include_tax")))
	before_msg = len(getattr(frappe.local, "message_log", None) or [])
	try:
		resolved_tax_basis = tax_basis(property)
	except Exception as exc:
		if getattr(frappe.local, "message_log", None):
			del frappe.local.message_log[before_msg:]
		resolved_tax_basis = {
			"determined": False,
			"inclusive": prop_inclusive,
			"rate": 0,
			"label": "",
			"source": "property",
			"reason": str(exc).strip() or type(exc).__name__,
		}
	return {**loc, **vocab,
	        "cashier_allowed_modes": allowed,
	        "date_format": date_fmt,
	        # the hotel's own Market codes, booker relations and Cancellation
	        # Reasons, [{value, label}], for the booking and cancel screens
	        **desk_vocabulary(),
	        "integrations": integrations(pack),
	        "tender_modes": t_modes,
	        "fx_currencies": list_setting(property, "fx_currencies"),
	        "rates_include_tax": prop_inclusive,
	        "tax_basis": resolved_tax_basis,
	        "erp_tax_managed": bool(erp_determines_tax()),
	        # the rate the server puts on any food & beverage charge, whatever
	        # rate the caller picked (_resolve_charge_gst) - so the folio's
	        # charge form shows the rate that will apply instead of a choice
	        # that is ignored
	        "fnb_tax_rate": float(pack.fnb_tax_rate(property)),
	        "fnb_charge_words": list(_FNB_WORDS),
	        # the property's rate on a guest service (laundry, spa, misc): the
	        # charge form starts there, so a hotel that charges no tax opens
	        # on 0% rather than a made-up rate
	        "services_tax_rate": float(services_tax_rate(pack, property)),
	        # a dry property hides every alcohol field and label
	        "sells_alcohol": bool(int(get_setting(property, "sells_alcohol") or 0))}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance")
def verify_tax_id(property: str, tax_id: str, business_name: str = ""):
	"""Check a buyer's tax ID before the invoice goes out, where the
	property's country pack offers it."""
	from kamra import localization as loc
	return loc.verify_tax_id(loc.pack_for(property), property, tax_id,
	                         business_name)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", scope={"guest": "Guest", "reservation": "Reservation"})
def verify_guest_id(property: str, guest: str, id_type: str, consent: int = 0, reservation: str | None = None):
	"""Read the guest's ID document on file into the profile, where the
	property's country pack offers it. consent: the desk confirms the guest
	was told."""
	from kamra import localization as loc
	stay = None
	if reservation:
		stay = frappe.get_doc("Reservation", reservation)
		if stay.guest != guest or stay.property != property:
			frappe.throw(frappe._("Not permitted"), frappe.PermissionError)
	result = loc.verify_guest_id(loc.pack_for(property), property, guest,
	                             id_type, consent, stay=stay)
	if stay is None:
		return result

	from kamra.public_api import precheckin_registration
	from kamra.savings import log_action

	# The partner call can take time. Check ownership and the source again
	# under lock, then merge into the latest registration for this stay.
	stay = frappe.get_doc("Reservation", reservation, for_update=True)
	if stay.guest != guest or stay.property != property:
		frappe.throw(frappe._("Not permitted"), frappe.PermissionError)
	current_image = stay.get("id_document") or frappe.db.get_value("Guest", guest, "id_file", for_update=True)
	# Replacing a document can reuse its URL with a new File record.
	scanned_url = frappe.db.get_value("File", result.pop("source_file"), "file_url", for_update=True)
	if not current_image or current_image != scanned_url:
		frappe.throw(frappe._("Not permitted"), frappe.PermissionError)
	registration = precheckin_registration(stay)
	filled = {key: value for key, value in result["filled"].items()
	          if value != registration.get(key)
	          and (key not in ("nationality", "address_line", "first_name", "last_name")
	               or not registration.get(key))}
	if filled:
		stay.db_set("precheckin_registration", frappe.as_json({**registration, **filled}))
	log_action("scan_guest_id", "Reservation", reservation, property, minutes_saved=3,
	           rationale=f"{id_type} read by the ID verification partner; filled {', '.join(filled) or 'nothing new'}",
	           channel="API")
	return {**result, "filled": filled}


@frappe.whitelist()
@require_roles("Finance")
@local_only(require_local_fiscal)
def zatca_settings(property: str):
	"""The property's ZATCA (Saudi e-invoicing) settings, created from the
	property on first use, plus what is still missing for a valid invoice
	and where the invoice chain stands."""
	from kamra import zatca
	from kamra.crs import assert_property_access
	assert_property_access(property)
	s = zatca.settings_for(property)
	return {
		"name": s.name,
		"missing": zatca.readiness(s),
		"issued": frappe.db.count(zatca.RECORD, {"property": property}),
		"last_icv": s.last_icv,
		"onboarding_status": s.onboarding_status,
		"environment": s.environment,
	}


@frappe.whitelist()
@require_roles("Finance")
@local_only(require_local_fiscal)
def zatca_invoice_xml(invoice_number: str, property: str,
                      document_type: str = "Invoice"):
	"""The UBL XML behind an issued invoice or credit note - for the
	accountant, an auditor or a ZATCA query."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	rec = frappe.db.get_value(
		"ZATCA Invoice", {"property": property, "invoice_number": invoice_number,
		                  "document_type": document_type},
		["xml", "uuid", "icv", "invoice_hash", "status"], as_dict=True)
	if not rec:
		frappe.throw(_("No ZATCA record for {0}.").format(invoice_number))
	return rec


@frappe.whitelist()
def localization_countries():
	"""Countries with a dedicated tax & invoicing pack, with the currency,
	time zone and tax vocabulary picking one sets up. Read-only reference
	data for the setup wizard and Settings."""
	from kamra.localization import supported_countries
	return supported_countries()


@frappe.whitelist()
@require_roles("Front Desk", "Kamra Agent")
def pending_deposit_refunds(property: str):
	"""Returns a list of checked-out reservations with pending security deposit refunds
	for NEFT processing (e.g. Tuesday/Saturday payout batches).
	"""
	reservations = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked Out"},
		fields=["name", "guest_name", "check_in_date", "check_out_date"]
	)

	pending = []
	for res in reservations:
		folio_name = frappe.db.get_value("Folio", {"reservation": res.name}, "name")
		if not folio_name:
			continue

		payments = frappe.get_all(
			"Folio Payment",
			filters={"parent": folio_name, "parenttype": "Folio"},
			fields=["payment_kind", "amount"]
		)

		deposits_sum = sum(p.amount for p in payments if p.payment_kind == "Security Deposit")
		refunds_sum = sum(p.amount for p in payments if p.payment_kind == "Refund")

		if deposits_sum > refunds_sum:
			pending.append({
				"reservation": res.name,
				"guest_name": res.guest_name,
				"check_out_date": res.check_out_date,
				"deposit_amount": float(deposits_sum),
				"refunded_amount": float(refunds_sum),
				"pending_refund": float(deposits_sum - refunds_sum)
			})

	return pending


@frappe.whitelist()
@require_roles("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
def settlement_difference_preview(folio: str):
	from kamra.settlement_difference import preview
	return preview(frappe.get_doc("Folio", folio))


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
def clear_settlement_difference(folio: str, idempotency_key: str, expected_modified: str | None = None, pin: str | None = None):
	from kamra.settlement_difference import clear
	_pin_guard(folio, pin)
	return _with_snapshot_retry(lambda: clear(folio, idempotency_key, expected_modified))
