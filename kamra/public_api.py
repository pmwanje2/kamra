"""Guest-facing booking engine API - the only allow_guest surface.

Read: property showcase + live availability with real quotes.
Write: one endpoint, create a Website booking. Everything else stays
behind auth. Money still comes only from the pricing engine.
"""

import base64
import re
from decimal import Decimal
from hmac import compare_digest
from io import BytesIO
from urllib.parse import parse_qsl, urlencode, urlsplit

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, cint, date_diff

from kamra.authz import act_as
from kamra.booking_slugs import resolve_public_slug, slugify
from kamra.branding import app_path, brand_context, brand_logo, product_name, white_label
from kamra.install import AGENT_EMAIL
from kamra.labels import room_type_label
from kamra.precheckin_links import active as _precheckin_link_active


def _require_public_property(property: str):
	if not frappe.db.exists("Property", {"name": property, "booking_engine_enabled": 1, "disabled": 0}):
		frappe.throw(frappe._("Online booking is unavailable for this property."))


def _room_type_filters(property: str, listing_slug: str | None = None,
                       location_slug: str | None = None) -> dict:
	filters: dict = {"property": property, "disabled": 0}
	if listing_slug:
		filters["listing_slug"] = listing_slug
	if location_slug:
		filters["location_slug"] = location_slug
	return filters


def _room_type_payload(rt, display_price: float | None = None) -> dict:
	return {
		"name": rt.name,
		"room_type_name": rt.room_type_name,
		"listing_slug": rt.get("listing_slug"),
		"location_slug": rt.get("location_slug"),
		"description": rt.description,
		"base_price": float(rt.base_price) if display_price is None else float(display_price),
		"base_occupancy": rt.base_occupancy,
		"adults_capacity": rt.adults_capacity,
		"children_capacity": rt.children_capacity,
		"bed_type": rt.bed_type,
		"room_view": rt.room_view,
		"room_category": rt.get("room_category"),
		"amenities": [a.strip() for a in re.split(r"[,\n]", rt.amenities or "") if a.strip()],
		"media": [
			{"media_type": m.media_type, "url": m.url, "caption": m.caption}
			for m in (rt.get("media") or [])
		],
		"location_name": rt.get("location_name"),
		"location_address": rt.get("location_address"),
		"google_maps_url": rt.get("google_maps_url"),
		"latitude": rt.get("latitude"),
		"longitude": rt.get("longitude"),
	}


def _property_payload(prop) -> dict:
	from kamra.fiscal import fiscal_bridge
	from kamra.localization import resolve_country
	return {
		"local_vouchers": not fiscal_bridge(),
		"name": prop.name,
		"property_name": prop.property_name,
		"property_slug": prop.get("page_slug") or slugify(prop.property_name),
		"description": prop.get("showcase_description"),
		"logo_url": prop.get("logo_url"),
		"hero_image": prop.get("hero_image"),
		"brand_accent": prop.get("brand_accent") or "Emerald",
		"star_category": prop.get("star_category"),
		"address_line": prop.address_line,
		"city": prop.city, "state": prop.state,
		"pincode": prop.pincode,
		"country": resolve_country(prop.name, prop),
		"phone": prop.phone, "email": prop.email,
		"website": prop.website,
		"google_reviews_url": prop.get("google_reviews_url"),
		"tripadvisor_url": prop.get("tripadvisor_url"),
		"amenities": [a.strip() for a in re.split(r"[,\n]", prop.get("property_amenities") or "") if a.strip()],
		"checkin_time": str(prop.checkin_time or ""),
		"checkout_time": str(prop.checkout_time or ""),
		"privacy_contact": prop.get("privacy_contact") or prop.email or prop.phone,
		"guest_retention_months": prop.get("guest_retention_months") or 0,
		"driving_directions": prop.get("driving_directions"),
		"latitude": prop.get("latitude"),
		"longitude": prop.get("longitude"),
		"gallery": [
			{"url": m.url, "caption": m.caption}
			for m in (prop.get("gallery") or [])
		],
		"faqs": [
			{"question": f.question, "answer": f.answer}
			for f in (prop.get("faqs") or [])
		],
		"house_rules": prop.get("house_rules"),
		"pets_policy": prop.get("pets_policy"),
		"children_policy": prop.get("children_policy"),
		"extra_bed_policy": prop.get("extra_bed_policy"),
		"meta_title": prop.get("meta_title"),
		"meta_description": prop.get("meta_description"),
		"og_image": prop.get("og_image"),
		"page_slug": prop.get("page_slug"),
		"booking_engine_enabled": prop.get("booking_engine_enabled"),
		"payment_mode": prop.get("booking_payment_mode") or "Pay at hotel",
		"advance_percent": float(prop.get("advance_percent") or 0),
		"registration_fee": float(prop.get("registration_fee") or 0),
		"cleaning_fee": float(prop.get("cleaning_fee") or 0),
		"pets_allowed": int(prop.get("pets_allowed") or 0),
		"pet_charge": float(prop.get("pet_charge") or 0),
		"pet_charge_basis": prop.get("pet_charge_basis") or "Per stay",
		"security_deposit_amount": float(prop.get("security_deposit_amount") or 0),
		"minimum_nights": int(prop.get("minimum_nights") or 1),
		"free_cancel_days": int(prop.get("free_cancel_days") or 0),
		"cancellation_fee": prop.get("cancellation_fee") or "None",
		"has_cancellation_tiers": bool(prop.get("cancellation_tiers")),
		"booking_mode": prop.get("booking_mode") or "Instant",
		"property_kind": prop.get("property_kind") or "Hotel",
	}


def _build_locations(prop, room_types: list[dict]) -> list[dict]:
	"""Group room types into shareable site/property cards for the catalog."""
	locations = []
	seen = {}
	for rt in room_types:
		key = rt["location_slug"] or rt["location_name"] or "__property__"
		if key not in seen:
			cover = None
			for m in rt.get("media") or []:
				if m.get("url"):
					cover = m["url"]
					break
			seen[key] = {
				"name": rt["location_name"] or prop.property_name,
				"slug": rt["location_slug"] or None,
				"address": rt["location_address"] or prop.address_line,
				"google_maps_url": rt["google_maps_url"],
				"latitude": rt["latitude"] if rt["location_name"] else prop.get("latitude"),
				"longitude": rt["longitude"] if rt["location_name"] else prop.get("longitude"),
				"phone": prop.get("phone"),
				"cover_image": cover or prop.get("hero_image"),
				"city": prop.city,
				"state": prop.state,
				"room_types": [],
				"listing_count": 0,
				"from_rate": rt["base_price"] if rt["base_price"] > 0 else 0.0,
			}
			locations.append(seen[key])
		seen[key]["room_types"].append(rt["name"])
		seen[key]["listing_count"] = len(seen[key]["room_types"])
		if rt["base_price"] > 0:
			prev = seen[key]["from_rate"]
			seen[key]["from_rate"] = rt["base_price"] if prev <= 0 else min(prev, rt["base_price"])
		if not seen[key].get("cover_image"):
			for m in rt.get("media") or []:
				if m.get("url"):
					seen[key]["cover_image"] = m["url"]
					break
		# Prefer a maps pin from any listing that has one.
		if not seen[key].get("google_maps_url") and rt.get("google_maps_url"):
			seen[key]["google_maps_url"] = rt["google_maps_url"]
		if seen[key].get("latitude") is None and rt.get("latitude") is not None:
			seen[key]["latitude"] = rt["latitude"]
			seen[key]["longitude"] = rt["longitude"]
	return locations


@frappe.whitelist(allow_guest=True)
def catalog_index(property_slug: str | None = None):
	"""Entry point for /book — how many properties, sites, or listings to show.

	Several properties live: mode "properties" lists them, and the guest
	picks one - /book?property=<slug> (or /stay/<slug>) calls back with
	that property's slug and gets its own sites / listings / catalog."""
	from kamra.booking_slugs import property_for_slug

	from kamra.rates import all_active_plans_use_tariffs
	from kamra.settings import get_setting

	if property_slug:
		chosen = property_for_slug(property_slug)
		if not chosen:
			frappe.throw(frappe._("Property not found."), frappe.DoesNotExistError)
		properties = [frappe._dict(name=chosen)]
	else:
		properties = frappe.get_all(
			"Property",
			filters={"booking_engine_enabled": 1, "disabled": 0},
			fields=["name", "property_name", "page_slug", "city", "state",
			        "hero_image", "logo_url", "property_kind",
			        "showcase_description"],
			order_by="property_name asc",
		)
	if len(properties) > 1:
		from kamra.api import _sellable_room_types
		for p in properties:
			p["property_slug"] = p.get("page_slug") or slugify(p["property_name"])
			p["description"] = p.pop("showcase_description", None)
			# a card needs a "from" price and a photo even when the
			# property never set a hero image; when rate_plan_required is on,
			# derive from the active default rate plan rather than raw base_price.
			p["all_active_plans_tariff"] = all_active_plans_use_tariffs(p.name)
			if p["all_active_plans_tariff"] or get_setting(p.name, "rate_plan_required"):
				prop_doc = frappe.get_cached_doc("Property", p.name)
				default_rp = _public_default_rate_plan(p.name)
				if default_rp:
					rts = frappe.get_all("Room Type", filters={"property": p.name, "disabled": 0}, pluck="name")
					sell = _sellable_room_types(p.name, rts)
					prices = [
						_showcase_room_price(prop_doc, frappe.get_cached_doc("Room Type", r), default_rp, True)
						for r in rts if r in sell
					]
					pos = [pr for pr in prices if pr > 0]
					p["from_rate"] = float(min(pos)) if pos else 0.0
				else:
					p["from_rate"] = 0.0
			else:
				p["from_rate"] = float(frappe.db.sql(
					"""SELECT MIN(base_price) FROM `tabRoom Type`
					WHERE property = %s AND disabled = 0""", p.name)[0][0] or 0)
			if not p.get("hero_image"):
				cover = frappe.db.sql(
					"""SELECT m.url FROM `tabRoom Type Media` m
					JOIN `tabRoom Type` rt ON rt.name = m.parent
					WHERE m.parenttype = 'Room Type' AND rt.property = %s
					  AND rt.disabled = 0 AND IFNULL(m.url, '') != ''
					ORDER BY rt.base_price, m.idx LIMIT 1""", p.name)
				p["hero_image"] = cover[0][0] if cover else None
		return {"mode": "properties", "properties": properties,
		        "ui_locale": _public_locale(properties[0].name)}

	from kamra.api import _sellable_room_types
	property_name = properties[0].name if properties else default_property()
	prop = frappe.get_doc("Property", property_name)
	all_tariff = all_active_plans_use_tariffs(property_name)
	require_plan = all_tariff or bool(get_setting(property_name, "rate_plan_required"))
	default_rp = _public_default_rate_plan(property_name)
	rt_names = frappe.get_all(
		"Room Type", filters={"property": property_name, "disabled": 0},
		pluck="name", order_by="base_price asc",
	)
	sellable = _sellable_room_types(property_name, rt_names)
	room_types = []
	for rt_name in rt_names:
		if rt_name not in sellable:
			continue
		rt_doc = frappe.get_doc("Room Type", rt_name)
		room_types.append(_room_type_payload(
			rt_doc, display_price=_showcase_room_price(prop, rt_doc, default_rp, require_plan),
		))
	locations = _build_locations(prop, room_types)
	sites = [loc for loc in locations if loc.get("slug")]

	if len(sites) > 1:
		return {
			"mode": "sites",
			"all_active_plans_tariff": all_tariff,
			"property": property_name,
			"sites": sites,
			"ui_locale": _public_locale(property_name),
		}
	if len(room_types) == 1 and room_types[0].get("listing_slug"):
		return {
			"mode": "single_listing",
			"all_active_plans_tariff": all_tariff,
			"property": property_name,
			"listing_slug": room_types[0]["listing_slug"],
		}
	return {
		"mode": "catalog",
		"all_active_plans_tariff": all_tariff,
		"property": property_name,
		"listing_count": len(room_types),
		"ui_locale": _public_locale(property_name),
	}


@frappe.whitelist(allow_guest=True)
def resolve_slug(slug: str):
	"""Resolve /stay/:slug to a listing or multi-listing site."""
	return resolve_public_slug(slug)


def _central_login_policy() -> bool | None:
	try:
		return frappe.db.get_single_value("System Settings", "disable_user_pass_login") in (1, "1")
	except Exception:
		frappe.logger().warning("Failed to read central login policy", exc_info=True)
		return None


def _social_logins(central_login: bool, paired_floor_device: bool = False) -> list[dict]:
	"""Public display names only; generate OAuth state when a guest selects one."""
	if frappe.session.user != "Guest" or (not central_login and paired_floor_device):
		return []
	try:
		filters = {"enable_social_login": 1}
		if central_login:
			filters["name"] = "maximus"
		keys = frappe.get_all(
			"Social Login Key",
			filters=filters,
			fields=["name", "provider_name"],
			order_by="name asc",
		)
	except Exception:
		return []
	return [
		{"name": key.name, "provider_name": key.provider_name or key.name}
		for key in keys
	]


def _safe_authorization_url(url: str) -> bool:
	if not url or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url):
		return False
	if url.startswith("/"):
		return not url.startswith("//")
	parsed = urlsplit(url)
	return parsed.username is None and parsed.password is None and bool(parsed.hostname) and (
		parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"})
	)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=60)
def start_social_login(provider: str):
	"""Issue a fresh authorization URL for the selected, currently enabled provider."""
	before = len(getattr(frappe.local, "message_log", None) or ())
	try:
		from frappe.utils.oauth import get_oauth2_authorize_url

		central_login = _central_login_policy()
		request = getattr(getattr(frappe, "local", None), "request", None)
		cookies = getattr(request, "cookies", None) or {}
		paired_floor_device = bool(str(cookies.get("ury_floor_device") or "").strip())
		if central_login is None or (central_login and provider != "maximus"):
			return {"auth_url": None}
		if not central_login and paired_floor_device:
			return {"auth_url": None}
		if isinstance(provider, str) and provider and frappe.db.exists(
			"Social Login Key", {"name": provider, "enable_social_login": 1}
		):
			url = get_oauth2_authorize_url(provider, redirect_to=app_path())
			if _safe_authorization_url(url):
				if provider != "maximus":
					return {"auth_url": url}
				parts = urlsplit(url)
				query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "prompt"]
				query.append(("prompt", "login"))
				return {"auth_url": parts._replace(query=urlencode(query)).geturl()}
	except Exception:
		# frappe.throw queues messages for the HTTP response before raising.
		if messages := getattr(frappe.local, "message_log", None):
			del messages[before:]
		frappe.logger().warning("Failed to start social login for %r", provider, exc_info=True)
	return {"auth_url": None}


@frappe.whitelist(allow_guest=True)
def site_info():
	"""Public site metadata for the login/boot screen.

	demo_mode identifies the seeded playground for the authenticated shell.
	Local demo sign-in also requires the site to allow password login.
	The login screen and bug reports use the public version.
	"""
	from kamra import __version__
	central_login = _central_login_policy()
	request = getattr(getattr(frappe, "local", None), "request", None)
	cookies = getattr(request, "cookies", None) or {}
	paired_floor_device = bool(str(cookies.get("ury_floor_device") or "").strip())
	info = {
		"login_policy_error": central_login is None,
		"central_login": central_login is not False,
		"paired_floor_device": paired_floor_device,
		"demo_mode": frappe.db.get_default("kamra_demo_mode") == "1",
		"social_logins": [] if central_login is None else _social_logins(central_login, paired_floor_device=paired_floor_device),
		**_brand(),
	}
	info["brand"] = brand_context(info["brand_logo"])
	if info["brand"]["white_label"]:
		return info
	return {
		**info,
		"app": "kamra",
		"version": __version__,
		# `bench --site <site> set-config kamra_channel nightly` labels a
		# channel build so it isn't mistaken for the last stable release;
		# kamra_build (a short commit id) is optional.
		"channel": (frappe.conf.get("kamra_channel") or "")[:20] or None,
		"build": (frappe.conf.get("kamra_build") or "")[:12] or None,
	}


def _brand() -> dict:
	"""A hotel's or partner's own name and logo, shown next to Kamra's
	(co-branding, as ERPNext does). Read from Frappe's own Website and Navbar
	Settings; Frappe's stock app name "Frappe" counts as not set."""
	name = product_name() if white_label() else (frappe.get_website_settings("app_name") or "").strip()
	return {"brand_name": None if name in ("", "Frappe") else name,
	        "brand_logo": brand_logo()}


@frappe.whitelist(allow_guest=True)
def default_property():
	"""Which Property the public booking engine (``/book``) should show.

	Each Kamra deploy is single-tenant: one site = one hotel/villa. The
	frontend used to hardcode the demo property name, which only worked
	on the seeded demo site and broke the booking engine on every other
	tenant (``Property <name> not found`` / permission error for Guest).

	Picks the Property with booking_engine_enabled=1; if none are flagged
	(fresh install) or several are, falls back to the first Property so
	the page still renders instead of hanging on a guest permission error.
	"""
	enabled = frappe.get_all(
		"Property", filters={"booking_engine_enabled": 1}, pluck="name", limit=1,
	)
	if enabled:
		return enabled[0]
	any_property = frappe.get_all("Property", pluck="name", limit=1)
	if any_property:
		return any_property[0]
	frappe.throw(frappe._("No property configured for this site."))
	raise  # frappe.throw always raises; CodeQL does not treat it as noreturn


def _public_locale(property: str) -> dict:
	from kamra.languages import enabled_codes, public_booking_language
	from kamra.localization import _minor_unit_for_currency, currency_precision_map, pack_for, privacy_terms
	prop = frappe.get_cached_doc("Property", property)
	pack = pack_for(property)
	loc = pack.locale(prop)
	currency = (loc.get("currency") or "").upper()
	decimals_map = currency_precision_map(property, home_currency=currency, pack=pack)
	# "" is a valid symbol (generic pack shows bare numbers)
	return {"currency_symbol": loc.get("currency_symbol") or "",
	        "locale": prop.get("locale") or loc.get("locale") or "en",
	        "currency": currency,
	        "decimals": decimals_map.get(currency, _minor_unit_for_currency(currency)),
	        "currency_decimals": decimals_map,
	        "default_language": public_booking_language(prop.get("booking_language")),
	        "enabled_languages": enabled_codes(),
	        **privacy_terms(pack)}


def _public_default_rate_plan(property: str) -> dict | None:
	"""The property's active default overnight rate plan for /book, or None."""
	from kamra.rate_plan_eligibility import plan_sells_stay
	plans = frappe.get_all(
		"Rate Plan",
		filters={"property": property, "disabled": 0},
		fields=["name", "is_default", "rate_plan_name", "stay_type", "meal_plan_policy", "default_meal_plan"],
		order_by="is_default desc, rate_plan_name asc, name asc",
	)
	from kamra.rates import default_plan, effective_rate_plan_required
	nightly = [plan for plan in plans if plan_sells_stay(plan, 1)]
	name = default_plan(nightly, allow_sole=len(plans) == 1 and effective_rate_plan_required(property))
	return next((plan for plan in nightly if plan["name"] == name), None)


def _quote_public_stay(prop, room_type: str, check_in_date: str, check_out_date: str,
                       adults: int, children: int, meal_plan: str | None = None, *,
                       rate_plan: str | None = None, voucher_code: str | None = None,
                       pets: int = 0) -> dict:
	"""Quote a stay for /book through the same contract-aware engine staff uses.

	When a Guest session quotes a property's active default rate plan on an
	online-booking-enabled property, run the read-only quote under the governed
	GUEST_AGENT so the tariff bridge can resolve the public default tariff
	without opening the bridge to arbitrary guest requests."""
	from contextlib import nullcontext

	from kamra.pricing import quote_with_contract

	escalate = (
		bool(rate_plan)
		and bool(prop.get("booking_engine_enabled"))
		and frappe.session.user == "Guest"
		and frappe.db.exists("User", GUEST_AGENT)
	)
	with act_as(GUEST_AGENT) if escalate else nullcontext():
		return quote_with_contract(
			prop.name, room_type, check_in_date, check_out_date,
			adults, children, meal_plan or None,
			rate_plan=rate_plan, voucher_code=voucher_code, pets=int(pets or 0),
		)


def _showcase_room_price(prop, rt, default_rp: dict | None, require_plan: bool) -> float:
	"""Nightly starting price for /book showcase. When rate_plan_required is on,
	never expose raw Room Type.base_price: price through the active default rate
	plan, or return 0.0 when no default plan or approved tariff applies."""
	if not require_plan:
		return float(rt.base_price or 0)
	if not default_rp:
		return 0.0
	from frappe.utils import add_days, nowdate
	from kamra.business_date import get_business_date
	from kamra.pricing import ContractRateRefused
	bdate = str(get_business_date(prop.name) or nowdate())
	next_day = str(add_days(bdate, 1))
	try:
		from kamra.rate_plan_eligibility import resolve_plan_meal_plan
		q = _quote_public_stay(
			prop, rt.name, bdate, next_day, 2, 0, resolve_plan_meal_plan(prop.name, default_rp, None),
			rate_plan=default_rp["name"],
		)
	except (ContractRateRefused, frappe.ValidationError, Exception):
		frappe.clear_messages()
		return 0.0
	return float(q.get("amount_after_tax") or 0)


@frappe.whitelist(allow_guest=True)
def showcase(property: str, listing_slug: str | None = None,
             location_slug: str | None = None):
	"""Everything the public booking page needs to render."""
	_require_public_property(property)
	prop = frappe.get_doc("Property", property)

	from kamra.api import _sellable_room_types
	from kamra.rates import all_active_plans_use_tariffs
	from kamra.settings import get_setting
	all_tariff = all_active_plans_use_tariffs(property)
	raw_required = bool(get_setting(property, "rate_plan_required"))
	require_plan = raw_required or all_tariff
	default_rp = _public_default_rate_plan(property)
	rt_names = frappe.get_all(
		"Room Type",
		filters=_room_type_filters(property, listing_slug, location_slug),
		pluck="name", order_by="base_price asc",
	)
	sellable = _sellable_room_types(property, rt_names)
	room_types = []
	for rt_name in rt_names:
		if rt_name not in sellable:
			continue
		rt_doc = frappe.get_doc("Room Type", rt_name)
		room_types.append(_room_type_payload(
			rt_doc, display_price=_showcase_room_price(prop, rt_doc, default_rp, require_plan),
		))

	locations = _build_locations(prop, room_types)

	experiences = frappe.get_all(
		"Experience",
		filters={"property": property, "disabled": 0,
		         "show_on_booking_page": 1},
		fields=["name", "experience_name", "category", "price", "duration",
		        "description", "image_url", "gst_rate"],
		order_by="category asc",
	)

	meal_plans = frappe.get_all(
		"Meal Plan", filters={"property": property, "disabled": 0},
		fields=["name", "code", "label", "price_per_adult"],
		order_by="price_per_adult asc",
	)

	from kamra.direct_booking_cart import public_rate_plans, public_upsells

	return {
		"ui_locale": _public_locale(property),
		"property": _property_payload(prop),
		"rate_plan_required": raw_required,
		"all_active_plans_tariff": all_tariff,
		"default_rate_plan": (
			{"name": default_rp["name"], "label": default_rp.get("rate_plan_name") or default_rp["name"]}
			if default_rp else None
		),
		"room_types": room_types,
		"locations": locations,
		"meal_plans": meal_plans,
		"experiences": experiences,
		"cart_rate_plans": public_rate_plans(property, default_rp),
		"cart_upsells": [{"name": row["name"], "label": row["label"],
		                   "basis": row["basis"], "price": float(row["price"])}
		                  for row in public_upsells(property).values()],
		"scope": {
			"listing_slug": listing_slug,
			"location_slug": location_slug,
		},
	}


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=60, seconds=3600)
def search_stay(property: str, check_in_date: str, check_out_date: str,
                adults: int = 2, children: int = 0,
                listing_slug: str | None = None,
                location_slug: str | None = None, pets: int = 0,
                child_ages=None, voucher_code: str | None = None):
	"""Availability + real quoted price per room type for the stay.

	Each available row also carries `plans`: the stay quoted room only
	(first) and with each meal plan, so the page lists real totals per plan. A valid
	`voucher_code` discounts every quote, and each plan then keeps its
	undiscounted `list_amount` for the strike-through; an invalid one is
	ignored here (check_voucher tells the guest why).

	`child_ages` (e.g. [3, 8, 13]) lets each room type's age bands decide who
	is free, a child or an adult; without it `children` are all children.
	Each row says whether the room type can take the party: `available`, a
	`reason` when it cannot, and `needs_confirmation` when the party is above
	what it sleeps but within the extra guests it allows by arrangement."""
	_require_public_property(property)
	# available_rooms is staff-only (@require_roles) since it's also an
	# MCP / Kamra Agent tool; guests need the same availability math without
	# role gate, so this calls the same underlying helpers directly.
	from kamra.api import _available_rooms_raw, _block_hold, _sellable_room_types
	from kamra.ledger import round_money
	from kamra.pricing import ContractRateRefused, capacity_overflow
	from kamra.siu.availability import has_active_sius, sellable_count

	nights = date_diff(check_out_date, check_in_date)
	if nights < 1:
		frappe.throw(frappe._("Check-out must be after check-in."))
	if nights > 30:
		frappe.throw(frappe._("Stays longer than 30 nights: please contact the hotel."))
	ages = _child_ages(child_ages)
	_party(None, adults, children, None)  # at least one adult, before any work

	prop = frappe.get_cached_doc("Property", property)
	from kamra.rates import all_active_plans_use_tariffs
	from kamra.settings import get_setting
	all_tariff = all_active_plans_use_tariffs(property)
	require_plan = all_tariff or bool(get_setting(property, "rate_plan_required"))
	default_rp = _public_default_rate_plan(property)
	plan_name = default_rp["name"] if default_rp else None
	plan_label = (default_rp.get("rate_plan_name") or default_rp["name"]) if default_rp else None
	voucher = _usable_voucher(property, voucher_code, nights)
	# the first plan is the room-only price: a free plan (EP) when the
	# property has one, else no meal plan at all
	mps = frappe.get_all(
		"Meal Plan", filters={"property": property, "disabled": 0},
		fields=["name", "price_per_adult", "price_per_child"],
		order_by="price_per_adult asc")
	free = [m.name for m in mps if not (m.price_per_adult or m.price_per_child)]
	from kamra.rate_plan_eligibility import MEAL_PLAN_GUEST_CHOICE, plan_meal_policy, resolve_plan_meal_plan
	if plan_meal_policy(default_rp) == MEAL_PLAN_GUEST_CHOICE:
		meal_plans = [free[0] if free else ""] + [m.name for m in mps if m.name not in free]
	else:
		meal_plans = [resolve_plan_meal_plan(property, default_rp, None) or ""]
	results = []
	rt_names = frappe.get_all(
		"Room Type",
		filters=_room_type_filters(property, listing_slug, location_slug),
		pluck="name", order_by="base_price asc",
	)
	from kamra.kamra.doctype.reservation.reservation import villa_lockout_conflict
	from kamra.rooms import nightly_inventory_position
	dates = [str(add_days(check_in_date, i)) for i in range(nights)]
	sellable = _sellable_room_types(property, rt_names)
	for rt in rt_names:
		if rt not in sellable:
			continue
		hold = _block_hold(property, rt, check_in_date, check_out_date)
		if has_active_sius(property, rt):
			left = max(0, sellable_count(
				property, rt, check_in_date, check_out_date) - (hold or 0))
		else:
			free = _available_rooms_raw(
				property, rt, check_in_date, check_out_date)
			if hold:
				free = free[:max(0, len(free) - hold)]
			left = len(free)
		positions = nightly_inventory_position(property, rt, dates).values()
		headroom = max(0, min(p["limit"] - p["rooms"] for p in positions))
		governed = min(min(p["limit"] - p["sold"] - p["hold"], p["house_free"]) for p in positions)
		if headroom and villa_lockout_conflict(property, rt, check_in_date, check_out_date):
			left = 0
		else:
			if headroom and any(p["claimed_members"] for p in positions):
				# A dated adjustment cannot release rooms promised to a composite stay.
				headroom = 0
			left = max(0, min(left + headroom, governed))
		rtd = frappe.get_cached_doc("Room Type", rt)
		a, c, infants = _party(rtd, adults, children, ages)
		above, beds = capacity_overflow(rtd, a, c)
		row = {"room_type": rt, "all_active_plans_tariff": all_tariff, "rooms_left": left, "quote": None,
		       "available": bool(left), "adults": a, "children": c,
		       "infants": infants, "rate_plan": plan_name, "rate_plan_label": plan_label}
		if above > beds:
			row.update(available=False, reason=frappe._(TOO_MANY_GUESTS))
			results.append(row)
			continue
		if above:
			row.update(needs_confirmation=True,
			           confirmation_reason=_over_capacity_note(above))
		if left:
			if require_plan and not plan_name:
				row.update(available=False, reason=frappe._(NO_RATE_AVAILABLE))
				results.append(row)
				continue
			try:
				plans = []
				for mp in meal_plans:
					pq = _quote_public_stay(
						prop, rt, check_in_date, check_out_date,
						a, c, mp or None, rate_plan=plan_name,
						voucher_code=voucher, pets=int(pets or 0),
					)
					total = pq["amount_after_tax"]
					due, policy, percent = _advance_terms(prop, total, pq.get("stay_rules"))
					split = {
						"advance_due": due,
						"balance_at_hotel": round_money(max(0.0, total - due), prop.name),
						"payment_policy": policy,
					}
					plan = {"meal_plan": mp, "amount_after_tax": total, **split}
					if voucher:
						plan["list_amount"] = _quote_public_stay(
							prop, rt, check_in_date, check_out_date, a, c,
							mp or None, rate_plan=plan_name, pets=int(pets or 0),
						)["amount_after_tax"]
					if not plans:
						q = pq
						q.update(split)
						q["advance"].update(percent=percent, amount=due)
					plans.append(plan)
				rules = q.get("stay_rules") or {}
				row["quote"] = q
				row["plans"] = plans
				need = max(int(rules.get("minimum_nights") or 0),
				           int(prop.get("minimum_nights") or 1))
				if nights < need:
					row.update(available=False, reason=(
						f"These dates need a stay of at least {need} nights"
						+ (f" ({rules['season']})." if rules.get("season") else ".")))
				else:
					from kamra.restrictions import evaluate_stay_restrictions
					ev = evaluate_stay_restrictions(
						property, rt, check_in_date, check_out_date, rate_plan=plan_name,
					)
					if not ev["allowed"]:
						row.update(
							available=False,
							reason=ev["summary"],
							restrictions=ev["violations"],
						)
			except ContractRateRefused:
				frappe.clear_messages()
				row.update(available=False, quote=None, reason=frappe._(NO_RATE_AVAILABLE))
			except frappe.ValidationError:
				frappe.clear_messages()
				if require_plan:
					row.update(available=False, reason=frappe._(NO_RATE_AVAILABLE), quote=None)
			except Exception:
				pass  # still list the room type even if this date range cannot be quoted
		results.append(row)
	return results


def _usable_voucher(property: str, code: str | None, nights: int) -> str | None:
	"""The code when it is valid for this stay, else None."""
	if not (code or "").strip():
		return None
	from kamra.pricing import validate_voucher
	try:
		validate_voucher(property, code, nights)
	except frappe.ValidationError:
		return None
	return code.strip()


def _res_by_token(token: str, *, for_update: bool = False):
	if not isinstance(token, str) or not re.fullmatch(r"(?:[0-9a-f]{24}|[0-9a-f]{32})", token):
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	row = frappe.db.get_value(
		"Reservation", {"precheckin_token": token}, ["name", "property", "precheckin_token"], as_dict=True,
	)
	if not row or not compare_digest(token, row.precheckin_token):
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	if for_update:
		from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory

		lock_property_for_inventory(row.property)
	res = frappe.get_doc("Reservation", row.name, for_update=for_update)
	if not compare_digest(token, res.precheckin_token or "") or not _precheckin_link_active(res):
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	return res


def precheckin_registration(res) -> dict:
	"""The reservation's own submitted profile; older stays use the Guest record."""
	raw = res.get("precheckin_registration")
	return frappe.parse_json(raw) if isinstance(raw, str) else (raw or {})


def registration_names(registration: dict, *, allow_partial: bool = False) -> list[str]:
	"""Explicit full names and the composed name. Cards can also display an incomplete name."""
	parts = [(registration.get(key) or "").strip() for key in ("first_name", "last_name")]
	full_names = [(registration.get(key) or "").strip() for key in ("verified_name", "legal_name", "full_name")]
	if all(parts) or allow_partial:
		full_names.append(" ".join(parts).strip())
	return [name for name in full_names if name]


@frappe.whitelist(allow_guest=True)
@rate_limit(limit=60, seconds=3600)
def precheckin_info(token: str):
	"""Stay summary for the pre-arrival check-in page."""
	if hasattr(frappe.local, "response_headers"):
		frappe.local.response_headers["Cache-Control"] = "no-store"
	res = _res_by_token(token)
	if res.status not in ("Confirmed", "Checked In"):
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	prop = frappe.get_doc("Property", res.property)
	registration = precheckin_registration(res)
	from kamra.localization import front_desk_vocabulary, pack_for
	vocab = front_desk_vocabulary(pack_for(res.property), res.property)
	return {
		"ui_locale": _public_locale(res.property),
		# which IDs this country accepts, and the likely nationality
		"id_types": vocab["id_types"],
		"id_type_hints": vocab["id_type_hints"],
		"default_nationality": vocab["default_nationality"],
		"property": {
			"property_name": prop.property_name,
			"logo_url": prop.get("logo_url"),
			"city": prop.city,
			"checkin_time": str(prop.checkin_time or ""),
			"phone": prop.phone,
			"house_rules": prop.get("house_rules"),
			"pets_policy": prop.get("pets_policy"),
			"children_policy": prop.get("children_policy"),
			"extra_bed_policy": prop.get("extra_bed_policy"),
			# drives what the guest is promised about their ID photo; the
			# page must not claim "deleted at checkout" under Store mode
			"id_retention": prop.get("id_retention") or "Store",
			"privacy_contact": prop.get("privacy_contact") or prop.get("email") or prop.phone,
			"guest_retention_months": prop.get("guest_retention_months") or 0,
		},
		"stay": {
			"reservation": res.name,
			"room_type": room_type_label(res.room_type, res.property),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"nights": res.nights,
			"adults": res.adults,
			"children": res.children,
			"status": res.precheckin_status,
		},
		"guest": {
			# The Guest profile is shared by multiple stays. A token for this
			# stay may only read the registration submitted for this stay.
			"full_name": res.guest_name,
			"phone": res.get("booked_by_phone"),
			"email": registration.get("email"),
			"id_type": registration.get("id_type"),
			"has_id_file": bool(res.get("id_document")),
			"has_address_file": bool(res.get("precheckin_address_file")),
			"nationality": registration.get("nationality"),
			# a boolean, never a URL: Frappe refuses a Guest session any
			# private file, so the guest cannot see their own scan back and a
			# read-back endpoint would only be a brute-force oracle for the
			# token. "We have it" is all the page needs to say.
			"has_id_document": bool(res.get("id_document")),
			"id_document_on": str(res.get("id_document_on") or ""),
		},
		# the others staying, as named at booking: name and age only - their
		# ID details are never sent back to the link. A row the desk has
		# confirmed (an age or an ID) is locked: the guest cannot change it.
		"occupants": [{"row": o.name, "full_name": o.full_name,
		               "age": o.age or o.get("guest_stated_age") or None,
		               "has_id": bool(o.id_number or o.get("id_file")),
		               "locked": bool(o.age or o.id_number or o.get("id_file"))}
		              for o in res.get("occupants") or []],
	}


def _merge_precheckin_occupants(res, rows) -> None:
	"""The people staying with the guest, from the pre-check-in page. The
	list is the guest's own: a row left out is removed, and a row sent back
	is edited in place. Only rows the desk has not confirmed can change.

	An age from this page is only what the guest says: it goes in
	guest_stated_age, never in `age`, because `age` decides who stays free
	and the price must not move on an unverified word. The desk confirms it
	at check-in. A child's ID is not kept unless the register needs it."""
	from kamra.localization import is_minor, minor_id_kept, pack_for, validate_id_type
	if isinstance(rows, str):
		rows = frappe.parse_json(rows) if rows.strip() else []

	def locked(row) -> bool:
		return bool(row.age or row.id_number or row.get("id_file"))

	doc = frappe.get_doc("Reservation", res.name)
	pack = pack_for(doc.property)
	default_nat = getattr(pack, "DEFAULT_NATIONALITY", "")
	by_row = {o.name: o for o in doc.get("occupants") or []}
	by_name = {(o.full_name or "").strip().lower(): o for o in doc.get("occupants") or []}
	kept = set()
	for o in (rows or [])[:20]:
		name = str(o.get("full_name") or "").strip()[:140]
		if not name or name.lower() == (doc.guest_name or "").strip().lower():
			continue
		# a blank or 0 age is not given (a baby's age is entered as 1)
		age = cint(o.get("age")) or None
		if age is not None and not 0 < age <= 120:
			age = None
		id_type = str(o.get("id_type") or "").strip()[:60]
		id_number = str(o.get("id_number") or "").strip()[:40]
		if is_minor(pack, age) and not minor_id_kept(pack, default_nat):
			id_type = id_number = ""
		if id_type and id_number:
			validate_id_type(doc.property, id_type)
		else:
			id_type = id_number = ""
		if o.get("row") and o["row"] not in by_row:
			frappe.throw(frappe._("Invalid occupant details."))
		row = by_row.get(o.get("row")) or by_name.get(name.lower())
		if row is None:
			row = doc.append("occupants", {"full_name": name, "nationality": default_nat})
			by_name[name.lower()] = row
		elif not locked(row):
			row.full_name = name
		kept.add(id(row))
		if not row.age and age is not None:
			row.guest_stated_age = age
		if id_number and not row.id_number:
			row.id_type, row.id_number = id_type, id_number
	for row in list(doc.get("occupants") or []):
		if id(row) not in kept and not locked(row):
			doc.remove(row)
	doc.save(ignore_permissions=True)


def _save_id_image(owner: str, data_url: str,
                   field: str = "id_file", *, doctype: str = "Guest") -> str | None:
	"""Store a guest document (ID or address proof) as a PRIVATE file
	attached to the guest profile or a single reservation. Replaces any
	earlier copy in the same slot; deleted at checkout under
	Verify & Discard."""
	m = re.match(r"^data:image/(jpeg|jpg|png|webp);base64,(.+)$",
	              data_url or "", re.S)
	if not m:
		frappe.throw(frappe._("The ID photo must be a JPEG, PNG or WebP image."))
	if len(m.group(2)) > 8_000_000:  # ~6 MB decoded
		frappe.throw(frappe._("The ID photo is too large - please retake it."))
	if doctype == "Reservation":
		from kamra.id_documents import _decode, _sanitise

		content = _sanitise(_decode(data_url))
		ext = "jpg"
	else:
		try:
			content = base64.b64decode(m.group(2), validate=True)
		except ValueError:
			frappe.throw(frappe._("The ID photo is invalid."))
		ext = "jpg" if m.group(1) in ("jpeg", "jpg") else m.group(1)
	# replace, never accumulate: one current document per record and slot
	for f in frappe.get_all("File", filters={
			"attached_to_doctype": doctype, "attached_to_name": owner,
			"attached_to_field": field}, pluck="name"):
		frappe.delete_doc("File", f, force=True, ignore_permissions=True)
	fdoc = frappe.get_doc({
		"doctype": "File",
		"file_name": f"{'address' if field in ('address_proof_file', 'precheckin_address_file') else 'id'}-{owner}.{ext}",
		"attached_to_doctype": doctype,
		"attached_to_name": owner,
		"attached_to_field": field,
		"is_private": 1,
		"content": content,
	}).insert(ignore_permissions=True)
	return fdoc.file_url


def _validate_registration_signature(signature: str) -> None:
	from PIL import Image, ImageChops, UnidentifiedImageError

	try:
		match = re.fullmatch(r"data:image/png;base64,([A-Za-z0-9+/=]+)", signature) if len(signature) <= 512_000 else None
		if not match:
			raise ValueError
		with Image.open(BytesIO(base64.b64decode(match[1], validate=True))) as image:
			if image.format != "PNG" or image.width * image.height > 8_000_000 or getattr(image, "is_animated", False):
				raise ValueError
			signed = image.convert("RGBA")
			paper = Image.new("RGBA", signed.size, "white")
			visible = Image.alpha_composite(paper, signed).convert("RGB")
			if not ImageChops.difference(paper.convert("RGB"), visible).getbbox():
				raise ValueError
	except (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError):
		frappe.throw(frappe._("The signature is invalid."))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=3600)
def precheckin_submit(token: str, id_type: str, id_number: str,
                      email: str = "", nationality: str = "",
                      address_line: str = "", city: str = "",
                      eta: str = "", special_requests: str = "",
                      signature: str = "", consent: int = 0,
                      id_image: str = "", address_image: str = "",
                      occupants: str = "", billing_address: str = ""):
	"""Submit the registration details and record consent for this reservation."""
	from kamra.direct_booking_cart import text
	from kamra.localization import pack_for, store_id_number, validate_id_type
	from kamra.savings import log_action

	res = _res_by_token(token, for_update=True)
	if res.status != "Confirmed":
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	if res.precheckin_status == "Verified":
		frappe.throw(frappe._("Check-in details were already verified by the desk."))
	if res.precheckin_status == "Submitted" or res.get("precheckin_terms_version"):
		frappe.throw(frappe._("Registration has already been submitted."))
	if consent not in (1, "1"):
		frappe.throw(frappe._("Please accept the registration declaration."))
	registration = {
		"id_type": text(id_type, 60, required=True),
		"id_number": text(id_number, 60, required=True),
		"email": text(email, 140), "nationality": text(nationality, 80),
		"address_line": text(address_line, 140), "city": text(city, 100),
	}
	validate_id_type(res.property, registration["id_type"])
	stored_id = store_id_number(pack_for(res.property), registration["id_type"], registration["id_number"])
	if stored_id is not None:
		registration["id_number"] = stored_id
	if registration["email"]:
		frappe.utils.validate_email_address(registration["email"], throw=True)
	billing_address = text(billing_address, 500)
	eta = text(eta, 5)
	if eta and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", eta):
		frappe.throw(frappe._("Enter a valid arrival time."))
	special_requests = text(special_requests, 2000)
	_validate_registration_signature(signature)
	if isinstance(occupants, str) and occupants:
		try:
			occupants = frappe.parse_json(text(occupants, 16_000))
		except ValueError:
			frappe.throw(frappe._("Invalid occupant details."))
	if occupants and (not isinstance(occupants, list) or len(occupants) > 20
	                  or any(not isinstance(o, dict) or not isinstance(o.get("row", ""), str) for o in occupants)):
		frappe.throw(frappe._("Invalid occupant details."))

	updates = {
		"precheckin_status": "Submitted", "precheckin_on": frappe.utils.now_datetime(),
		"eta": eta or None, "special_requests": special_requests or res.special_requests,
		"precheckin_signature": signature, "precheckin_consent": 1,
		"precheckin_registration": frappe.as_json(registration),
		"precheckin_billing_address": billing_address or None,
		"precheckin_consent_ip": getattr(frappe.local, "request_ip", None),
		"precheckin_terms_version": "1",
	}
	with act_as(GUEST_AGENT):
		if id_image:
			from kamra.id_documents import store_id_document

			store_id_document(res, id_image, source="Guest")
		if address_image:
			updates["precheckin_address_file"] = _save_id_image(
				res.name, address_image, "precheckin_address_file", doctype="Reservation",
			)
		frappe.db.set_value("Reservation", res.name, updates)
		if occupants:
			_merge_precheckin_occupants(res, occupants)
		log_action(
			action_type="self_checkin", reference_doctype="Reservation",
			reference_name=res.name, property=res.property, minutes_saved=8,
			rationale="Guest accepted registration declaration v1 online",
			agent_name="Self Check-in", channel="API",
		)
	return {"ok": True, "reservation": res.name}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def precheckin_upload_id(token: str, data: str):
	"""The guest photographs their ID during pre-arrival check-in.

	Deliberately NOT Frappe's upload_file. That endpoint would need the
	site-wide `allow_guests_to_upload_files` setting, which opens
	unauthenticated upload to the whole site; on its guest branch it sets
	ignore_permissions and never sees a token, so it cannot tell whether this
	guest owns this booking; and it takes is_private from the client - i.e.
	it trusts the browser to protect an Aadhaar scan. Here the token is the
	gate, the rate limit is real, and privacy is not negotiable.

	Optional by design: nothing downstream requires a document. A guest with
	a cracked camera or a bad lobby connection must still be able to
	pre-register, so the submit gate never mentions this.
	"""
	from kamra.id_documents import store_id_document

	res = _res_by_token(token, for_update=True)
	if res.status != "Confirmed":
		frappe.throw(frappe._("This check-in link is not valid anymore."))
	if res.precheckin_status == "Verified":
		frappe.throw(frappe._("The desk has already verified your check-in details."))

	with act_as(GUEST_AGENT):
		# owning the File as the agent matters: File.has_permission short-
		# circuits True for doc.owner, so a human owner would hand that
		# person a way in that skips the booking's own permission check
		store_id_document(res, data, source="Guest")

	from kamra.savings import log_action
	log_action(
		action_type="id_document_upload",
		reference_doctype="Reservation",
		reference_name=res.name,
		property=res.property,
		minutes_saved=3,
		rationale="Guest uploaded their ID photo at self check-in",
		agent_name="Self Check-in",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True}


# The governed writer: guest-initiated actions are always written as this user
# so a guest can never post directly.
GUEST_AGENT = AGENT_EMAIL


@frappe.whitelist(allow_guest=True)
def laundry_info(token: str):
	"""Laundry price list + stay context for the in-stay guest page.
	Read-only — the guest sees what things cost, never a folio."""
	res = _res_by_token(token)
	if res.status != "Checked In":
		frappe.throw("Laundry pickup is available once you're checked in.")
	guest = frappe.get_doc("Guest", res.guest)
	rates = frappe.get_all(
		"Laundry Rate",
		filters={"property": res.property, "disabled": 0},
		fields=["item_name", "service_type", "rate", "express_rate"],
		order_by="item_name asc, service_type asc",
	)
	from kamra.laundry import express_multiplier
	for r in rates:
		r["express_rate"] = r["express_rate"] or round(
			(r["rate"] or 0) * express_multiplier(res.property), 0)
	# is there already an open pickup for this room? (so the page can say so)
	pending = frappe.db.exists(
		"Laundry Order",
		{"room": res.room, "status": ["in", ["Requested", "Collected",
		                                     "In Process", "Ready"]]})
	return {
		"reservation": res.name,
		"room": res.room,
		"room_no": (res.room or "").split("-")[-1],
		"guest_name": guest.full_name,
		"property": res.property,
		"rates": rates,
		"has_open_order": bool(pending),
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def request_guest_laundry(token: str, notes: str = "", express: int = 0):
	"""In-house guest asks housekeeping to pick their laundry up. Written on
	the guest's behalf by the governed agent — the guest never touches pricing
	or the folio; staff count and price the bag at the door (status
	'Requested', exactly where a staff-logged pickup lands)."""
	res = _res_by_token(token)
	if res.status != "Checked In":
		frappe.throw("Laundry pickup is available once you're checked in.")
	# don't stack duplicate open requests for the same room
	existing = frappe.db.exists(
		"Laundry Order", {"room": res.room, "status": "Requested"})
	if existing:
		return {"ok": True, "order": existing, "already": True}

	with act_as(GUEST_AGENT):
		doc = frappe.get_doc({
			"doctype": "Laundry Order",
			"property": res.property,
			"room": res.room,
			"reservation": res.name,
			"status": "Requested",
			"express": 1 if int(express or 0) else 0,
			"notes": (notes or "").strip()[:200] or None,
		})
		doc.insert()

	from kamra.savings import log_action
	log_action(
		action_type="guest_laundry_request",
		reference_doctype="Laundry Order",
		reference_name=doc.name,
		property=res.property,
		rationale=f"Guest requested laundry pickup for {res.room}",
		agent_name="Guest Self-Service",
		channel="API",
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	return {"ok": True, "order": doc.name}


TOO_MANY_GUESTS = "The property cannot accommodate the number of people requested."
NO_RATE_AVAILABLE = "No rate is available for these dates. Please contact the property."


def _child_ages(child_ages) -> list[int] | None:
	"""Ages from the request - a list, a JSON list or "3,8,13". None when the
	caller sent only a children count."""
	if child_ages in (None, "", []):
		return None
	if isinstance(child_ages, str):
		raw = child_ages.strip()
		child_ages = frappe.parse_json(raw) if raw.startswith("[") else raw.split(",")
	ages = []
	for a in child_ages:
		if str(a).strip() == "":
			continue
		age = cint(a)
		if age < 0 or age > 17:
			frappe.throw(frappe._("Child ages must be between 0 and 17."))
		ages.append(age)
	return ages


def _party(rt_doc, adults, children, ages) -> tuple[int, int, int]:
	"""(adults, children, infants) for this room type: with ages, its own age
	bands decide; with only a count, every child is a child."""
	from kamra.pricing import party_by_age

	if cint(adults) < 1:
		frappe.throw(frappe._("At least one adult is required."))
	if ages is None:
		return cint(adults), cint(children), 0
	return party_by_age(rt_doc, cint(adults), ages)


def _over_capacity_note(above: int) -> str:
	return (f"{above} guest{'s' if above != 1 else ''} above what it sleeps: "
	        "possible only if the group is happy to share beds. The property "
	        "confirms the arrangement and the price for them.")


def _advance_terms(prop, total: float, rules: dict | None = None) -> tuple[float, str, float]:
	"""Amount due now, policy label and percentage of the stay - computed from the
	property's CURRENT booking-payment policy. Snapshotted onto the booking so
	a later policy change never re-bills an existing guest. A season marked
	full payment (holidays, December) takes the whole amount whatever the
	usual advance; a season with its own advance % (25, 50) asks that % for
	these dates. `rules` is the quote's stay_rules."""
	from kamra.ledger import currency_precision, round_money

	rules = rules or {}
	places = currency_precision(prop.name)
	mode = prop.get("booking_payment_mode") or "Pay at hotel"
	total = float(total or 0)
	sym = _public_locale(prop.name).get("currency_symbol", "") if prop.get("name") else ""
	season_pct = float(rules.get("advance_percent") or 0)
	if rules.get("full_payment") and mode != "Pay at hotel":
		due = round_money(total, prop.name)
		return due, f"Full payment ({sym}{due:,.{places}f}) on booking for these dates", 100.0
	if mode == "Advance percent" or (season_pct and mode != "Pay at hotel"):
		pct = season_pct or float(prop.get("advance_percent") or 0)
		due = round_money(Decimal(str(total)) * Decimal(str(pct)) / 100, prop.name)
		return due, f"{pct:g}% advance ({sym}{due:,.{places}f}) now, rest at the hotel", pct
	if mode == "Registration fee":
		due = round_money(min(float(prop.get("registration_fee") or 0), total), prop.name)
		percent = 100 * due / total if total > 0 else 0.0
		return due, f"{sym}{due:,.{places}f} registration fee now, rest at the hotel", percent
	if mode == "Full online":
		return round_money(total, prop.name), "Full amount paid online", 100.0
	return 0.0, "Pay at the hotel", 0.0


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=60, seconds=3600)
def cart_quote(property: str, lines: str | list):
	"""Quote live inventory and prices for all cart rooms, in input order.

	Each line carries room_type, check_in_date, check_out_date, adults and
	children. Optional fields are child_ages, meal_plan, rate_plan, pets,
	voucher_code and upsells (a list of published Experience names).
	The total and its tax use the property's currency precision.
	"""
	from kamra.direct_booking_cart import quote

	return quote(property, lines)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def create_multi_room_booking(property: str, lines: str | list, guest_name: str,
                              phone: str, email: str = "", special_requests: str = "",
                              marketing_consent: int = 0, *, idempotency_key: str, expected_quote: dict | None = None):
	"""Create all cart reservations in one transaction and return their reference.

	Accepts the same lines as cart_quote. The response includes the group
	reference for a multi-room booking and one pre-check-in token per
	confirmed reservation. Supply a unique idempotency_key of 16 to 128 letters,
	digits, underscores or hyphens. Reuse that key only to retry the same checkout.

	Pass the complete cart_quote the guest accepted as expected_quote. A missing
	or changed quote returns price_changed=true and the refreshed quote. Show it
	and obtain confirmation before submitting again. A completed checkout replays
	its original prices and references with the current reservation statuses.
	"""
	from kamra.direct_booking_cart import book as book_cart

	if hasattr(frappe.local, "response_headers"):
		frappe.local.response_headers["Cache-Control"] = "no-store"
	return book_cart(property, lines, guest_name, phone, email, special_requests, marketing_consent,
	                 idempotency_key, expected_quote=expected_quote)


def save_new_guest_contact(booking: dict, email: str, consent: int, property: str):
	"""Only the checkout that inserted the profile may initialise its contact details."""
	if not booking.get("guest_created"):
		return
	if email:
		frappe.db.set_value("Guest", booking["guest"], "email", email)
	if cint(consent):
		from kamra.privacy import set_marketing_consent
		set_marketing_consent(booking["guest"], 1, "Booking Page", property)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def book(property: str, room_type: str, check_in_date: str,
         check_out_date: str, guest_name: str, phone: str,
         email: str = "", adults: int = 2, children: int = 0,
         meal_plan: str = "", special_requests: str = "", addons=None,
         voucher_code: str = "", idempotency_key: str = "", pets: int = 0,
         child_ages=None, marketing_consent: int = 0):
	"""Create a Website booking. An existing guest profile is reused when
	both the phone and the full name match; staff verify at check-in.
	The advance owed is computed from the property's
	current payment policy and snapshotted onto the booking.

	Instant mode (default): Confirmed when nothing is due now, else
	Pending Payment with a hold window. Request to Book: Requested (no
	inventory) until the host approves. A party above what the room sleeps,
	within the extra guests it allows, is also Requested: the host confirms
	the sleeping arrangement and agrees the price for them.
	"""
	_require_public_property(property)
	if not guest_name.strip() or not phone.strip():
		frappe.throw(frappe._("Name and phone are required."))

	from kamra.ledger import round_money
	from kamra.pricing import capacity_overflow

	prop = frappe.get_cached_doc("Property", property)
	rtd = frappe.get_cached_doc("Room Type", room_type)
	adults, children, infants = _party(rtd, adults, children, _child_ages(child_ages))
	above, beds = capacity_overflow(rtd, adults, children)
	if above > beds:
		frappe.throw(frappe._(TOO_MANY_GUESTS))

	# a guest may only add experiences the hotel actually publishes for this
	# property - never a private, disabled or another property's experience,
	# and always at the hotel's own price (qty is all the guest controls)
	if isinstance(addons, str):
		addons = frappe.parse_json(addons)
	public_ids = set(frappe.get_all(
		"Experience",
		filters={"property": property, "disabled": 0, "show_on_booking_page": 1},
		pluck="name",
	))
	safe_addons = [
		{"experience": a["experience"], "qty": max(1, int(a.get("qty") or 1))}
		for a in (addons or [])
		if a.get("experience") in public_ids
	]

	from kamra.api import create_booking
	from kamra.pricing import ContractRateRefused
	from kamra.rates import effective_rate_plan_required
	from kamra.reservation_state import resolve_instant_status

	mode = getattr(prop, "booking_mode", None) or "Instant"
	hold_minutes = cint(getattr(prop, "hold_minutes", None) or 120)
	key = (idempotency_key or "").strip() or None
	default_rp = _public_default_rate_plan(property)
	plan_name = default_rp["name"] if default_rp else None

	if not plan_name and effective_rate_plan_required(property):
		frappe.throw(frappe._(NO_RATE_AVAILABLE))

	from kamra.restrictions import StayRestrictionError, evaluate_stay_restrictions
	ev = evaluate_stay_restrictions(
		property, room_type, check_in_date, check_out_date, rate_plan=plan_name,
	)
	if not ev["allowed"]:
		frappe.throw(ev["summary"], StayRestrictionError, title=frappe._("Stay restriction"))

	from kamra.rate_plan_eligibility import resolve_plan_meal_plan
	meal_plan = resolve_plan_meal_plan(property, default_rp, meal_plan)
	# Peek at payment terms before insert so Instant can choose status.
	try:
		q = _quote_public_stay(
			prop, room_type, check_in_date, check_out_date,
			int(adults), int(children), meal_plan or None,
			rate_plan=plan_name, voucher_code=voucher_code or None,
			pets=int(pets or 0),
		)
	except (ContractRateRefused, frappe.ValidationError):
		frappe.clear_messages()
		frappe.throw(frappe._(NO_RATE_AVAILABLE))
	stay_rules = q.get("stay_rules") or {}
	advance_due, policy, _ = _advance_terms(
		prop, float(q["amount_after_tax"] or 0), stay_rules)

	status = None
	hold_expires_on = None
	assign_room = 1
	if mode == "Request to Book" or above:
		status = "Requested"
		assign_room = 0
	else:
		status, hold_expires_on = resolve_instant_status(
			advance_due=advance_due, hold_minutes=hold_minutes, property=property,
		)

	with act_as(GUEST_AGENT):
		result = create_booking(
			property=property,
			room_type=room_type,
			check_in_date=check_in_date,
			check_out_date=check_out_date,
			guest_name=guest_name,
			phone=phone,
			adults=adults,
			# infants are on the booking but free and take no bed
			children=children + infants,
			stay_details={"infants": infants} if infants else None,
			over_capacity_guests=above,
			over_capacity_reason=(
				f"Booked online for {above} above capacity - the property "
				"confirms the sleeping arrangement and price") if above else None,
			pets=int(pets or 0),
			meal_plan=meal_plan or None,
			rate_plan=plan_name,
			voucher_code=voucher_code or None,
			source="Website",
			addons=safe_addons or None,
			assign_room=assign_room,
			status=status,
			idempotency_key=key,
			hold_expires_on=str(hold_expires_on) if hold_expires_on else None,
		)
		# snapshot the advance owed from the policy in force RIGHT NOW, so a
		# later change to the property's payment config never re-bills this guest
		total = float(result["amount_after_tax"] or 0)
		# Recompute against the saved total (voucher / engine may differ).
		advance_due, policy, _ = _advance_terms(prop, total, stay_rules)
		updates = {
			"advance_due": advance_due,
			"payment_policy": policy,
			"is_pay_at_hotel": 1 if advance_due < total else 0,
		}
		if not result.get("idempotent_replay"):
			updates["booking_contact_email"] = email
			updates["booking_marketing_opt_in"] = int(bool(cint(marketing_consent)))
		if special_requests:
			updates["special_requests"] = special_requests
		# Instant + pay-at-hotel: if pre-insert peek overestimated advance,
		# promote Pending Payment → Confirmed.
		if (
			mode == "Instant"
			and not result.get("idempotent_replay")
			and result.get("status") == "Pending Payment"
			and advance_due <= 0
		):
			frappe.flags.kamra_status_transition = True
			try:
				updates["status"] = "Confirmed"
				updates["hold_expires_on"] = None
			finally:
				frappe.flags.kamra_status_transition = False
		frappe.db.set_value("Reservation", result["reservation"], updates)
		save_new_guest_contact(result, email, marketing_consent, property)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional

	final_status = frappe.db.get_value(
		"Reservation", result["reservation"], "status")
	return {
		"reservation": result["reservation"],
		"amount_after_tax": result["amount_after_tax"],
		"advance_due": advance_due,
		"balance_at_hotel": round_money(
			max(0.0, float(result["amount_after_tax"] or 0) - advance_due), prop.name),
		"payment_policy": policy,
		"pay_at_hotel": advance_due <= 0,
		"status": final_status,
		"needs_confirmation": bool(above),
		"confirmation_reason": _over_capacity_note(above) if above else None,
		"is_holiday": bool(q.get("is_holiday")),
		"idempotent_replay": int(result.get("idempotent_replay") or 0),
		"cleaning_fee": float(
			frappe.db.get_value("Property", property, "cleaning_fee") or 0
		),
		"security_deposit_amount": float(
			frappe.db.get_value("Property", property, "security_deposit_amount") or 0
		),
	}


@frappe.whitelist(allow_guest=True)
def access_info(token: str):
	"""Guest access instructions when gates pass (precheckin token)."""
	from kamra.access import guest_access_info
	return guest_access_info(token)


@frappe.whitelist(allow_guest=True)
def check_voucher(property: str, code: str, nights: int = 1):
	"""Live promo-code feedback on the booking page. Never throws - returns
	{ok, message, discount_type, value} so the guest sees a friendly note."""
	from kamra.pricing import validate_voucher
	code = (code or "").strip()
	if not code:
		return {"ok": False, "message": "Enter a code."}
	try:
		v = validate_voucher(property, code, int(nights or 1))
	except Exception as e:
		return {"ok": False, "message": str(e)}
	from kamra.localization import money_text
	label = (f"{v.value:g}% off" if v.discount_type == "Percent"
	         else f"{money_text(property, round(v.value))} off")
	return {"ok": True, "message": f"'{v.voucher_code}' applied - {label}.",
	        "discount_type": v.discount_type, "value": float(v.value)}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=3600)
def hosting_enquiry(full_name: str, email: str, phone: str = "",
                    property_name: str = "", rooms: int = 0, city: str = "",
                    message: str = "", country: str = "",
                    interest: str = ""):
	"""Hosting / implementation enquiry from kamrapms.com. Stored first (a lead is
	never lost even without SMTP), then a best-effort email to the team.

	Leads are System Manager–only and purged after
	``hosting_enquiry_retention_months`` (default 24) unless status is Won.
	"""
	if white_label():  # the lead would go to Kamra's own inbox
		frappe.throw(frappe._("This site does not take hosting enquiries."))
	if not (full_name or "").strip() or not (email or "").strip():
		frappe.throw("Name and email are required.")
	doc = frappe.get_doc({
		"doctype": "Hosting Enquiry",
		"full_name": full_name.strip()[:140],
		"email": email.strip()[:140],
		"phone": (phone or "").strip()[:40] or None,
		"property_name": (property_name or "").strip()[:140] or None,
		"rooms": int(rooms or 0),
		"city": (city or "").strip()[:80] or None,
		"country": (country or "").strip()[:80] or None,
		"interest": (interest or "").strip()[:40]
		            if (interest or "").strip() in
		            ("Hosting", "Implementation", "Support AMC", "Partnership")
		            else None,
		"message": (message or "").strip()[:2000] or None,
		"status": "New",
	})
	doc.insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the completed operation before returning to an external/public caller; reviewed as intentional
	try:
		frappe.sendmail(
			recipients=["hello@kamrapms.com"],
			subject=f"Kamra {doc.interest or 'Cloud'} enquiry: {doc.full_name}"
			        + (f" ({doc.property_name})" if doc.property_name else ""),
			message=(
				f"<p><b>{doc.full_name}</b> &lt;{doc.email}&gt;"
				+ (f" · {doc.phone}" if doc.phone else "") + "</p>"
				+ (f"<p>Property: {doc.property_name}"
				   + (f", {doc.rooms} rooms" if doc.rooms else "")
				   + (f", {doc.city}" if doc.city else "") + "</p>"
				   if doc.property_name else "")
				+ (f"<p>{doc.message}</p>" if doc.message else "")
				+ f"<p>Ref: {doc.name}</p>"
			),
		)
	except Exception:
		pass  # no SMTP yet - the enquiry is already saved
	return {"ok": True,
	        "message": "Thanks - we'll get back to you within a day."}
