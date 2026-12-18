"""P13: Itemised Package Elements, Revenue Splitting & Outlet Allowances.

Splits package nights deterministically onto distinct Transaction Codes
(Room Revenue vs Meal / Spa / Transport / F&B Allowances) using each
property's ISO 4217 currency minor unit (0/2/3dp), tracks outlet consumption
and over/under-allowance Profit & Loss (Package Breakage on 1410), and formats
guest-facing folios in Inclusive or Separate Add-on mode without altering GL truth.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate

from kamra.authz import (
	ADMIN,
	assert_property_access,
	require_roles,
	resolve_property_for_pos_profile,
	restricted_properties,
)
from kamra.business_date import get_business_date
from kamra.ledger import code_for_charge_type, home_currency, minor_unit
from kamra.pricing import (
	active_holiday_package,
	billing_room_type,
	billing_segments,
	nightly_billing_room_types,
	rate_quantum,
)

ELEMENT_TYPES = ("Meal", "Spa", "Transport", "F&B Allowance", "Utility/Amenity")
ALLOWANCE_BASES = (
	"Per Adult Night",
	"Per Child Night",
	"Per Person Night",
	"Per Room Night",
	"Fixed Per Stay",
)
POSTING_RHYTHMS = ("Every Night", "First Night", "Last Night")
DISPLAY_MODES = ("Inclusive", "Separate Add-on")
BREAKAGE_TRANSACTION_CODE = "1410"

_ELEMENT_TYPE_CHARGE_TYPE = {
	"Meal": "Meal Plan",
	"Spa": "Spa",
	"Transport": "Taxi",
	"F&B Allowance": "Food & Beverage",
	"Utility/Amenity": "Misc",
}


def _dec(val) -> Decimal:
	if val is None or val == "":
		return Decimal(0)
	return Decimal(str(val))


def _quantize(value, unit: Decimal) -> Decimal:
	return _dec(value).quantize(unit, rounding=ROUND_HALF_UP)


def _standing_charge_folio(idempotency_key: str, *, lock=False) -> str | None:
	"""Return parent Folio name of a standing Folio Charge matching idempotency_key, or None."""
	from kamra.folio import STANDS_ON_ITS_DATE

	rows = frappe.db.sql(
		"""
		SELECT fc.parent FROM `tabFolio Charge` fc
		WHERE fc.idempotency_key = %(key)s
		  AND """ + STANDS_ON_ITS_DATE + """
		LIMIT 1
		""" + (" FOR UPDATE" if lock else ""),
		{"key": idempotency_key},
	)
	return rows[0][0] if rows else None


def _charge_key_standing(idempotency_key: str) -> bool:
	"""True when a standing (not same-day voided) Folio Charge already holds this idempotency_key."""
	return bool(_standing_charge_folio(idempotency_key))


def _parse_consumed_refs(raw) -> list[str]:
	if not raw:
		return []
	if isinstance(raw, list):
		return [str(x) for x in raw if x]
	try:
		parsed = json.loads(raw)
		if isinstance(parsed, list):
			return [str(x) for x in parsed if x]
	except (TypeError, ValueError):
		pass
	return []


def _package_window(res, date):
	room_type = billing_room_type(res)
	if date is not None and res.get("room_move_rate_cutoff"):
		for name, dates in billing_segments(res.check_in_date, res.check_out_date, room_type,
		                                  nightly_billing_room_types(res)):
			if dates[0] <= str(getdate(date)) <= dates[-1]:
				return name, dates[0], add_days(dates[-1], 1)
	return room_type, res.check_in_date, res.check_out_date


def reservation_package_id(res, date=None, *, snapshot=None):
	"""The quoted nightly package, or the eligible billing segment on an old stay."""
	if snapshot is None:
		try:
			snapshot = frappe.parse_json(res.get("quote_snapshot") or "{}")
		except ValueError:
			snapshot = {}
	snapshot = snapshot if isinstance(snapshot, dict) else {}
	if date is not None:
		night = next((n for n in snapshot.get("nightly") or [] if n.get("date") == str(getdate(date))), {})
		if "package_id" in night:
			return night["package_id"]
	room_type, start, end = _package_window(res, date)
	name = (snapshot.get("package") or {}).get("name")
	if name:
		scope = frappe.db.get_value("Holiday Package", name, ["property", "room_type", "start_date", "end_date"],
		                            as_dict=True)
		if (scope and scope.property == res.property and scope.room_type in (None, "", room_type)
		        and getdate(scope.start_date) <= max(getdate(start), getdate(add_days(end, -1)))
		        and getdate(scope.end_date) >= getdate(start)):
			return name
	if not flt(res.get("agreed_rate")):
		pkg = active_holiday_package(res.property, start, end, room_type)
		return pkg.name if pkg else None


def meal_element_package(meal, property_name):
	"""Expose meal inclusions to the package splitter without supplying a room price."""
	if meal.get("package_elements") and meal.property == property_name:
		return frappe._dict(doctype="Meal Plan", name=meal.name, package_name=meal.label or meal.code,
		                    elements=meal.package_elements)


def active_package_for_reservation(res, date=None, *, include_meal=True, lock=False):
	"""Holiday elements take precedence over a local, unshared meal entitlement."""
	name = reservation_package_id(res, date)
	if name and frappe.db.exists("Holiday Package", name):
		doc = frappe.get_doc("Holiday Package", name, for_update=lock)
		if doc.property == res.property and doc.get("elements"):
			return doc
	if include_meal and res.get("meal_plan") and not res.get("share_group_id"):
		from kamra.folio import locked_night

		locked = locked_night(res, date) if date else None
		if not locked or flt(locked.meal_amount) <= 0:
			return meal_element_package(frappe.get_doc("Meal Plan", res.meal_plan, for_update=lock), res.property)
	return None


def _element_due_on_date(el, start, end, business_date) -> bool:
	bd = getdate(business_date)
	first_night = getdate(start)
	last_night = getdate(add_days(end, -1))
	if last_night < first_night:
		last_night = first_night

	rhythm = el.get("posting_rhythm") or "Every Night"
	basis = el.get("allowance_basis") or "Per Adult Night"
	if basis == "Fixed Per Stay":
		return bd == last_night if rhythm == "Last Night" else bd == first_night
	if rhythm == "First Night":
		return bd == first_night
	if rhythm == "Last Night":
		return bd == last_night
	return True


def _element_multiplier(basis: str, adults: int, children: int) -> int:
	if basis == "Per Adult Night":
		return max(1, adults)
	if basis == "Per Child Night":
		return max(0, children)
	if basis == "Per Person Night":
		return max(1, adults) + max(0, children)
	return 1


def _resolve_element_charge_type(el) -> str:
	if el.get("charge_type"):
		return el.charge_type
	code = el.get("transaction_code")
	if code:
		tc_ct = frappe.db.get_value("Transaction Code", code, "charge_type")
		if tc_ct:
			return tc_ct
	return _ELEMENT_TYPE_CHARGE_TYPE.get(el.get("element_type") or "", "Misc")


def included_package_amounts(property, bd, *, billed_ahead=False, reservations=None) -> dict[tuple[str, str], float]:
	"""Included non-room revenue by reservation and service day, across routed folios."""
	from kamra import revenue_basis as basis

	if reservations is not None and not reservations:
		return {}
	service_date = "COALESCE(fc.stay_date, fc.posting_date)"
	date_filter = ("fc.posting_date=%(d)s AND " + service_date + ">%(d)s"
	               if billed_ahead else service_date + "=%(d)s")
	params = {"p": property, "d": bd}
	scope = ""
	if reservations is not None:
		params["reservations"] = tuple(reservations)
		scope = " AND COALESCE(NULLIF(fc.reservation, ''), f.reservation) IN %(reservations)s"
	rows = frappe.db.sql("""
		SELECT COALESCE(NULLIF(fc.reservation, ''), f.reservation),
		       COALESCE(fc.stay_date, fc.posting_date), SUM(fc.amount)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		LEFT JOIN `tabReservation Package Allowance` rpa ON rpa.idempotency_key = fc.idempotency_key
		LEFT JOIN `tabPackage Element` pe ON pe.name = COALESCE(NULLIF(rpa.package_element, ''),
			SUBSTRING_INDEX(SUBSTRING_INDEX(fc.idempotency_key, ':', 3), ':', -1))
		WHERE f.property = %(p)s AND """ + date_filter + """
		  AND """ + basis.PACKAGE_ELEMENT + """
		  AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue', 'Payment')
		  AND IFNULL(fc.transaction_code, '') != '8900'
		  AND COALESCE(rpa.included_in_rate, pe.included_in_rate, 0) = 1
		  AND """ + basis.AS_OF_DATE + scope + """
		GROUP BY COALESCE(NULLIF(fc.reservation, ''), f.reservation), COALESCE(fc.stay_date, fc.posting_date)
		""", params)
	return {(res, str(day)): float(amount or 0) for res, day, amount in rows if res}


def fixed_package_postings(reservation, *, lock=False):
	"""Standing entitlements, including dated keys issued by older versions."""
	from kamra.folio import STANDS_ON_ITS_DATE

	if not reservation:
		return {}
	sql = """
		SELECT pe.name AS element, fc.idempotency_key, COALESCE(fc.stay_date, fc.posting_date) AS night
		FROM `tabFolio Charge` fc
		JOIN `tabPackage Element` pe
		  ON pe.name = SUBSTRING_INDEX(SUBSTRING_INDEX(fc.idempotency_key, ':', 3), ':', -1)
		WHERE fc.reservation = %s AND fc.idempotency_key LIKE 'pkg:%%'
		  AND pe.allowance_basis = 'Fixed Per Stay' AND """ + STANDS_ON_ITS_DATE
	rows = frappe.db.sql(sql + (" FOR UPDATE" if lock else ""), reservation, as_dict=True)
	return {r.element: (str(r.night), r.idempotency_key) for r in rows}


def redeemed_by_element(reservation, day):
	"""Net credits already used on this stay night, under the reservation lock."""
	return dict(frappe.qb.get_query("Reservation Package Allowance",
		filters={"reservation": reservation, "business_date": day, "status": ("in", ["Open", "Consumed"]),
		         "consumed_amount": (">", 0)}, fields=["package_element", "consumed_amount"],
		for_update=True, ignore_permissions=True).run())


def _prorated_shares(weights, budget, unit):
	"""Differences of rounded cumulative shares conserve the exact budget."""
	total = sum(weights)
	allocated = weight = Decimal(0)
	for amount in weights:
		weight += amount
		through = _quantize(budget * weight / total, unit)
		yield through - allocated
		allocated = through


def _cap_inclusions(items, field, budget, redeemed, unit, *, reconciling=False):
	weights = [item[field] for item in items]
	if not items or sum(weights) <= budget:
		return
	floors = []
	for item in items:
		spent = _quantize((redeemed or {}).get(item["element_row"]), unit)
		if field == "gross" and spent:
			# Net rounds half up: the smallest payable gross that still covers
			# spent is ceil((spent - half a minor unit) * the tax factor).
			factor = 1 + _dec(item["gst_rate"]) / 100
			spent = ((spent - unit / 2) * factor).quantize(unit, rounding=ROUND_CEILING)
		floors.append(min(spent, item[field]))
	reserved = sum(floors)
	if reserved > budget:
		if not reconciling:
			frappe.throw(_("The night value is below the package credit already redeemed."))
		# Price only the funded portion. The memo planner preserves the full
		# historical spend on each row, even when the corrected sale is smaller.
		shares = _prorated_shares(floors, budget, unit)
	else:
		# Replay the original capped split whenever it still covers every redemption.
		shares = list(_prorated_shares(weights, budget, unit))
		if any(share < floor for share, floor in zip(shares, floors, strict=True)):
			unspent = [amount - floor for amount, floor in zip(weights, floors, strict=True)]
			extra = _prorated_shares(unspent, budget - reserved, unit)
			shares = [floor + share for floor, share in zip(floors, extra, strict=True)]
	for item, share in zip(items, shares, strict=True):
		item[field] = share
		if field == "gross":
			item["amount"] = _quantize(share / (1 + _dec(item["gst_rate"]) / 100), unit)


def split_package_night(res, package_doc, night_total, business_date, *, gst_rate: float = 0.0,
                       fulfilled=None, sold_gross=None, redeemed=None, reconciliation_sale_keys=None,
                       sale_postings=None) -> dict:
	"""Split a package night deterministically into Room Net + due Package Elements.

	Included elements (`included_in_rate == 1`) are deducted from `night_total` to derive
	`room_net`, with rounding remainder absorbed into `room_net` so
	`room_net + included_total == night_total` down to the exact currency minor unit (0/2/3dp).
	Separate Add-on elements (`included_in_rate == 0`) post on top without reducing `room_net`.
	For memo reconciliation, supply the keys funded only by their element sale. Any
	historical spend above the revised price is handled by the allowance planner.
	"""
	bd_str = str(getdate(business_date))
	unit = minor_unit(res.property)
	total_dec = _quantize(night_total, unit)
	reconciling = reconciliation_sale_keys is not None
	adults = max(1, cint(res.get("adults") or 1))
	children = max(0, cint(res.get("children") or 0))
	pkg_mode = package_doc.get("folio_display_mode") or "Inclusive"

	included_items: list[dict] = []
	addon_items: list[dict] = []

	start, end = res.check_in_date, res.check_out_date
	if package_doc.get("doctype") != "Meal Plan" and res.get("room_move_rate_cutoff"):
		_, start, end = _package_window(res, bd_str)
	fixed_window = None
	for el in package_doc.get("elements") or []:
		fixed = el.get("allowance_basis") == "Fixed Per Stay"
		if sale_postings is not None and el.name in sale_postings:
			# The original folio sale fixes both the service night and the key,
			# even if the package now has a different basis or posting rhythm.
			if sale_postings[el.name] is None:
				continue
			prior = (bd_str, sale_postings[el.name])
		else:
			if fixed and fulfilled is None:
				fulfilled = fixed_package_postings(res.name)
			prior = fulfilled.get(el.name) if fixed else None
		if prior and prior[0] != bd_str:
			continue
		if fixed and not prior and fixed_window is None:
			dates = res.get("package_dates")
			if dates is None and package_doc.get("doctype") != "Meal Plan" and res.get("room_move_rate_cutoff"):
				from kamra.pricing import _stay_nights
				snapshot = frappe.parse_json(res.get("quote_snapshot") or "{}")
				dates = [day for day in _stay_nights(res.check_in_date, res.check_out_date)
				         if reservation_package_id(res, day, snapshot=snapshot) == package_doc.name]
			fixed_window = (dates[0], add_days(dates[-1], 1)) if dates else (start, end)
		window = fixed_window if fixed else (start, end)
		if not prior and not _element_due_on_date(el, *window, bd_str):
			continue
		mult = _element_multiplier(el.get("allowance_basis") or "Per Adult Night", adults, children)
		amt = _quantize(_dec(el.get("unit_allowance")) * Decimal(mult), unit)
		spent = _quantize((redeemed or {}).get(el.name), unit)
		if amt <= 0 and not spent and el.name not in (redeemed or {}):
			continue
		key = prior[1] if prior else f"pkg:{res.name}:{el.name}:" + ("stay" if fixed else bd_str)
		included = 1 if cint(el.get("included_in_rate")) else 0
		if reconciliation_sale_keys is not None and key in reconciliation_sale_keys:
			included = 0
		el_gst = flt(el.get("gst_rate"))
		if not el_gst and el.get("transaction_code"):
			el_gst = flt(frappe.db.get_value("Transaction Code", el.transaction_code, "default_tax_rate") or 0)
		if included and not el_gst and flt(gst_rate or 0) > 0:
			el_gst = flt(gst_rate)
		allowance_gross = amt if cint(el.get("tax_inclusive")) else None
		if allowance_gross is not None and el_gst > 0:
			amt = _quantize(amt / (Decimal(1) + _dec(el_gst) / Decimal(100)), unit)
		# A smaller party can release unused credit. Keep redeemed net in the
		# element sale so the room residual and package ledger still reconcile.
		if spent > amt:
			amt = spent
			if allowance_gross is not None:
				allowance_gross = amt + _quantize(amt * _dec(el_gst) / 100, unit)
		item = {
			"element_row": el.name,
			"consumption_day": el.get("consumption_day") or "Default",
			"element_name": el.element_name,
			"element_type": el.element_type or "Meal",
			"transaction_code": el.transaction_code,
			"charge_type": _resolve_element_charge_type(el),
			"amount": amt,
			"gst_rate": el_gst,
			"included_in_rate": included,
			"folio_display_mode": el.get("folio_display_mode") or pkg_mode,
			"idempotency_key": key,
		}
		if item["included_in_rate"]:
			if sold_gross is not None:
				item["gross"] = allowance_gross if allowance_gross is not None else amt + _quantize(amt * _dec(el_gst) / 100, unit)
			included_items.append(item)
		else:
			addon_items.append(item)

	if sold_gross is not None:
		# Allocate the advertised gross to inclusions first; only the residual
		# belongs to accommodation and attracts the room's tax rate.
		gross = _quantize(sold_gross, unit)
		_cap_inclusions(included_items, "gross", gross, redeemed, unit, reconciling=reconciling)
		for item in included_items:
			item["gst_amount"] = item["gross"] - item["amount"]
		room_gross = gross - sum((item["gross"] for item in included_items), Decimal(0))
		room_net = _quantize(room_gross / (1 + _dec(gst_rate) / 100), unit)
		total_dec = room_net + sum((item["amount"] for item in included_items), Decimal(0))

	_cap_inclusions(included_items, "amount", total_dec, redeemed, unit, reconciling=reconciling)
	included_total = sum((item["amount"] for item in included_items), Decimal(0))

	room_net = (total_dec - included_total).quantize(unit, rounding=ROUND_HALF_UP)
	addon_total = sum((i["amount"] for i in addon_items), Decimal(0))
	all_elements = included_items + addon_items

	return {
		"package": package_doc.name,
		"package_name": package_doc.package_name,
		"business_date": bd_str,
		"night_total": total_dec,
		"room_net": room_net,
		"room_gst_rate": flt(gst_rate),
		"room_idempotency_key": f"pkg:{res.name}:room:{bd_str}",
		"elements": all_elements,
		"included_total": included_total,
		"addon_total": addon_total,
		"total_posted": room_net + included_total + addon_total,
	}


def _transfer_redemptions_to_folio(res, row, excess, folios):
	"""Move the most recent outstanding sale amounts first, retaining the exact charge for returns."""
	stay = frappe.get_doc("Reservation", res.name)
	day = get_business_date(res.property)
	sales = frappe.qb.get_query(_REDEMPTION, filters={"reservation": res.name},
		fields=["name", "allocations", "returns", "transfers"], order_by="creation desc, name desc",
		for_update=True, ignore_permissions=True).run(as_dict=True)
	for sale in sales:
		original = _dec(json.loads(sale.allocations).get(row.name))
		if not original:
			continue
		returned = sum(_dec(refund.get(row.name)) for refund in json.loads(sale.returns or "{}").values())
		transfers = json.loads(sale.transfers or "{}")
		history = transfers.setdefault(row.name, [])
		on_folio = sum(_dec(t["amount"]) - _dec(t["credited"]) for t in history)
		moved = min(excess, original - returned - on_folio)
		if moved <= 0:
			continue
		key = f"pkgover:{sale.name}:{frappe.generate_hash(length=16)}"
		_post_allowance_overage(stay, row.transaction_code, row.charge_type, row.element_name,
			moved, day, key=key, folios=folios)
		history.append({"key": key, "amount": str(moved), "credited": "0"})
		frappe.db.set_value(_REDEMPTION, sale.name, "transfers", json.dumps(transfers))
		excess -= moved
		if not excess:
			return
	# Consumption posted anonymously or before sale records existed.
	_post_allowance_overage(stay, row.transaction_code, row.charge_type, row.element_name,
		excess, day, folios=folios)


def _adjust_provision(res, row, amount, *, void=False, folios=None):
	"""Reconcile an unsold preview. Any spend above the revised sale becomes outlet overage."""
	from kamra.ledger import record_package_allowance

	unit = minor_unit(res.property)
	amount = _quantize(amount, unit)
	delta = amount - _quantize(row.allocated_amount, unit)
	excess = max(Decimal(0), _quantize(row.consumed_amount, unit) - amount)
	if not delta and not void and row.status != "Voided":
		return

	if excess:
		_transfer_redemptions_to_folio(res, row, excess, folios)
		# Undo only the redemption transferred to the folio. Preserve its POS reference.
		record_package_allowance(res, row.name, credit=excess)
	record_package_allowance(res, row.name, credit=max(delta, 0), debit=max(-delta, 0))
	consumed = _quantize(row.consumed_amount, unit) - excess
	frappe.db.set_value(row.doctype, row.name, {
		"allocated_amount": float(amount), "consumed_amount": float(consumed),
		"overage_amount": float(_quantize(row.overage_amount, unit) + excess),
		"status": "Voided" if void else "Consumed" if consumed == amount else "Open",
		"settled_on": get_business_date(res.property) if void else None,
	})


def void_unsold_provisional(res, *, day=None, from_date=None, through=None, keep=()):
	"""Reverse provisional credits. Only a standing inclusion charge is evidence of a sale."""
	allowance = frappe.qb.DocType("Reservation Package Allowance")
	query = (frappe.qb.from_(allowance)
		.select(allowance.name, allowance.idempotency_key)
		.where((allowance.reservation == res.name) & (allowance.property == res.property)
			& (allowance.reconciled_sale == 0) & allowance.status.isin(["Open", "Consumed"])
			& allowance.idempotency_key.like("pkg:%")))
	if day is not None:
		query = query.where(allowance.business_date == day)
	if from_date is not None:
		query = query.where(allowance.business_date >= from_date)
	if through is not None:
		query = query.where(allowance.business_date <= through)
	if keep:
		query = query.where(allowance.idempotency_key.notin(keep))
	for name, key in query.for_update().run():
		if key and _charge_key_standing(key):
			continue
		row = frappe.get_doc("Reservation Package Allowance", name, for_update=True)
		_adjust_provision(res, row, 0, void=True)


void_unsold_same_day = void_unsold_provisional


def _ensure_allowance_record(res, package_doc, el_item: dict, bd_str: str, *, folios=None) -> str:
	from kamra.ledger import record_package_allowance

	key = el_item["idempotency_key"]
	existing = frappe.db.get_value("Reservation Package Allowance", {"idempotency_key": key},
		["name", "status"], as_dict=True, for_update=True)
	if not existing:
		# A source child keeps its identity when its display label changes.
		existing = frappe.db.get_value("Reservation Package Allowance", {
			"reservation": res.name, "business_date": bd_str,
			"package_element": el_item["element_row"], "idempotency_key": ("is", "not set"),
		}, ["name", "status"], as_dict=True, for_update=True)
		if existing:
			frappe.db.set_value("Reservation Package Allowance", existing.name, "idempotency_key", key)
	if existing:
		if (existing.status != "Settled"
				and not _charge_key_standing(key)):
			row = frappe.get_doc("Reservation Package Allowance", existing.name, for_update=True)
			amount = el_item["amount"]
			if folios is None:
				amount = max(amount, _dec(row.consumed_amount))
			_adjust_provision(res, row, amount, folios=folios)
			fields = ("element_name", "element_type", "transaction_code", "charge_type", "consumption_day", "included_in_rate")
			if str(row.business_date) != bd_str or any(row.get(k) != el_item[k] for k in fields):
				row.reload()
				row.update({k: el_item[k] for k in fields})
				row.business_date = bd_str
				row.valid_until = None
				row.save(ignore_permissions=True)
		return existing.name
	doc = frappe.get_doc({
		"doctype": "Reservation Package Allowance",
		"property": res.property,
		"reservation": res.name,
		"holiday_package": package_doc.name if package_doc.get("doctype") != "Meal Plan" else None,
		"meal_plan": package_doc.name if package_doc.get("doctype") == "Meal Plan" else None,
		"package_element": el_item["element_row"],
		"consumption_day": el_item["consumption_day"],
		"element_name": el_item["element_name"],
		"element_type": el_item["element_type"],
		"transaction_code": el_item["transaction_code"],
		"charge_type": el_item["charge_type"],
		"business_date": bd_str,
		"included_in_rate": 1 if cint(el_item.get("included_in_rate")) else 0,
		"idempotency_key": el_item["idempotency_key"],
		"allocated_amount": float(el_item["amount"]),
		"consumed_amount": 0,
		"overage_amount": 0,
		"breakage_amount": 0,
		"status": "Open",
	})
	doc.insert(ignore_permissions=True)
	record_package_allowance(res, doc.name, credit=el_item["amount"])
	return doc.name


def _extract_contract_fx(fx_posted: dict | None) -> dict:
	"""Return CONTRACT_FX_FIELDS when a night's room posting carries foreign contract FX."""
	from kamra.folio import CONTRACT_FX_FIELDS

	if not fx_posted or not fx_posted.get("contract_currency"):
		return {}
	try:
		rate = _dec(fx_posted.get("contract_fx_rate"))
	except (InvalidOperation, TypeError, ValueError):
		return {}
	if not rate.is_finite() or rate <= 0:
		return {}
	return {field: fx_posted[field] for field in CONTRACT_FX_FIELDS if field in fx_posted}


def _room_night_contract_fx(res, day: str) -> dict:
	"""Contract FX stamped on the night's standing room line, else the stay's contract FX."""
	if res.get("is_day_use") or res.get("share_group_id"):
		return {}
	from kamra.folio import NOT_VOIDED, contract_posting_fx

	rows = frappe.db.sql(
		"""SELECT fc.contract_currency, fc.contract_fx_rate, fc.contract_fx_date, fc.contract_fx_stale
		   FROM `tabFolio Charge` fc
		   WHERE fc.reservation = %(res)s AND fc.charge_type = 'Room'
		     AND COALESCE(fc.stay_date, fc.posting_date) = %(day)s
		     AND IFNULL(fc.reversal_of, '') = '' AND """ + NOT_VOIDED + """
		   LIMIT 1""",
		{"res": res.name, "day": day},
		as_dict=True,
	)
	if rows and isinstance(rows[0], dict):
		fx = _extract_contract_fx(rows[0])
		if fx:
			return fx
	return _extract_contract_fx(contract_posting_fx(res))


def post_package_night_split(
	res,
	package_doc,
	night_total,
	gst_rate: float,
	business_date,
	*,
	folios: dict,
	room_desc: str,
	fx_posted: dict | None = None,
	rate_category: str | None = None,
	sold_gross=None,
) -> dict:
	"""Idempotently post Room Net + Package Element Folio Charges and Allowance buckets."""
	from kamra.business_date import night_charge_dates
	from kamra.folio import _append_charge, _charge_posted

	dates = night_charge_dates(res.property, business_date)
	stay_date = dates["stay_date"]
	# Serialize claims even when the same stay is routed to distinct folios.
	frappe.db.get_value("Reservation", res.name, "name", for_update=True)
	fixed = {el.name for el in package_doc.get("elements") or [] if el.allowance_basis == "Fixed Per Stay"}
	fulfilled = fixed_package_postings(res.name, lock=True) if fixed else {}
	for f in folios.values():
		for c in f.charges:
			key = (c.get("idempotency_key") or "").split(":")
			if not c.creation and len(key) == 4 and key[:2] == ["pkg", res.name] and key[2] in fixed:
				fulfilled[key[2]] = (str(c.get("stay_date") or c.posting_date), c.idempotency_key)
	split = split_package_night(res, package_doc, night_total, stay_date, gst_rate=gst_rate, fulfilled=fulfilled,
	                            sold_gross=sold_gross, redeemed=redeemed_by_element(res.name, stay_date))

	tax_fields = {}
	if sold_gross is not None:
		# Net components are payable currency amounts. Allocate the remainder
		# of the locked gross to room tax after the included elements' tax.
		included_tax = sum((item["gst_amount"] for item in split["elements"] if item["included_in_rate"]), Decimal(0))
		tax_fields = {"tax_as_posted": 1, "gst_amount": float(_dec(sold_gross) - split["night_total"] - included_tax)}

	room_posted = False
	room_key = split["room_idempotency_key"]
	room_code = code_for_charge_type("Room") or "1000"
	if not _charge_key_standing(room_key) and not _charge_posted(res.name, "Room", stay_date):
		_append_charge(folios, res, "Room", {
			**(fx_posted or {}), **tax_fields,
			**dates,
			"charge_type": "Room",
			"transaction_code": room_code,
			"idempotency_key": room_key,
			"reservation": res.name,
			"rate_category": rate_category,
			"description": f"{room_desc} · {package_doc.package_name}",
			"qty": 1,
			"rate": float(split["room_net"]),
			"amount": float(split["room_net"]),
			"gst_rate": float(gst_rate or 0),
			"auto_posted": 1,
		})
		room_posted = True

	elements_posted = 0
	elements_amount = Decimal(0)
	addon_posted_amount = Decimal(0)
	element_fx = _extract_contract_fx(fx_posted)

	for el_item in split["elements"]:
		allowance = None
		if el_item["element_row"] in fixed:
			allowance = frappe.db.get_value("Reservation Package Allowance", {
				"reservation": res.name, "package_element": el_item["element_row"],
			}, ["name", "idempotency_key"], as_dict=True, for_update=True)
			if allowance and allowance.idempotency_key and el_item["element_row"] not in fulfilled:
				el_item["idempotency_key"] = allowance.idempotency_key
		el_key = el_item["idempotency_key"]
		pending = any(c.get("idempotency_key") == el_key for f in folios.values() for c in f.charges if not c.creation)
		if not pending and not _charge_key_standing(el_key):
			_append_charge(folios, res, el_item["charge_type"], {
				**element_fx,
				**dates,
				"charge_type": el_item["charge_type"],
				"transaction_code": el_item["transaction_code"],
				"idempotency_key": el_key,
				"reservation": res.name,
				"description": f"{package_doc.package_name} · {el_item['element_name']}",
				"qty": 1,
				"rate": float(el_item["amount"]),
				"amount": float(el_item["amount"]),
				"gst_rate": float(el_item["gst_rate"] or 0),
				**({"tax_as_posted": 1, "gst_amount": float(el_item["gst_amount"])} if "gst_amount" in el_item else {}),
				"auto_posted": 1,
			})
			elements_posted += 1
			elements_amount += el_item["amount"]
			if not el_item["included_in_rate"]:
				addon_posted_amount += el_item["amount"]
		if not allowance or allowance.idempotency_key == el_key:
			_ensure_allowance_record(res, package_doc, el_item, stay_date, folios=folios)

	return {
		"posted": room_posted,
		"room_net": float(split["room_net"]),
		"night_total": float(split["night_total"]),
		"elements_posted": elements_posted,
		"elements_amount": float(elements_amount),
		"addon_amount": float(addon_posted_amount),
		"total_posted": float(split["total_posted"]),
	}


def boundary_addon_repost_plan(res, old_win, new_win, *, reversed_keys=()) -> list[dict]:
	"""Separate add-on package elements due on a moved stay boundary whose Room
	night was already posted (e.g. a Last Night Fixed Per Stay add-on whose
	original last night is being reversed while the new last night is already
	billed). Pure read — used by stay_window.plan() so preview matches posted."""
	import kamra.folio as folio_mod

	charge_posted = getattr(folio_mod, "_charge_posted", None)
	open_target = getattr(folio_mod, "open_line_target", None)
	if not callable(charge_posted) or not callable(open_target):
		return []

	old_start, old_end = old_win
	new_start, new_end = new_win
	boundaries: list[str] = []
	if new_end < old_end:
		boundaries.append(str(getdate(add_days(new_end, -1))))
	if new_start > old_start:
		first_str = str(getdate(new_start))
		if first_str not in boundaries:
			boundaries.append(first_str)
	if not boundaries:
		return []

	reversed_set = set(reversed_keys or ())
	unit = minor_unit(res.property)
	res_view = frappe._dict(res.as_dict() if hasattr(res, "as_dict") else dict(res))
	res_view["check_in_date"] = str(new_start)
	res_view["check_out_date"] = str(new_end)
	res_view["package_dates"] = None

	fulfilled_all = fixed_package_postings(res.name)
	fulfilled_after = {k: v for k, v in fulfilled_all.items() if v[1] not in reversed_set}
	out: list[dict] = []
	seen_keys: set[str] = set()

	for day in boundaries:
		if not charge_posted(res.name, "Room", day):
			continue
		pkg = active_package_for_reservation(res_view, day)
		if not pkg:
			continue
		split = split_package_night(res_view, pkg, 0, day, fulfilled=fulfilled_after)
		for el_item in split["elements"]:
			if el_item.get("included_in_rate"):
				continue
			el_key = el_item["idempotency_key"]
			if el_key in seen_keys:
				continue
			if _charge_key_standing(el_key) and el_key not in reversed_set:
				continue
			seen_keys.add(el_key)
			amt = _quantize(_dec(el_item["amount"]), unit)
			gst_rate = flt(el_item.get("gst_rate") or 0)
			tax = _quantize(amt * _dec(gst_rate) / Decimal(100), unit)
			gross = amt + tax
			target = open_target(res, el_item["charge_type"])
			out.append({
				"stay_date": day,
				"folio": target,
				"package": pkg.name,
				"package_doctype": pkg.get("doctype") or "Holiday Package",
				"package_name": pkg.package_name,
				"element_row": el_item["element_row"],
				"element_name": el_item["element_name"],
				"element_type": el_item["element_type"],
				"transaction_code": el_item["transaction_code"],
				"charge_type": el_item["charge_type"],
				"consumption_day": el_item.get("consumption_day") or "Default",
				"included_in_rate": 0,
				"idempotency_key": el_key,
				"amount": amt,
				"gst_rate": gst_rate,
				"tax": tax,
				"gross": gross,
			})
	return out


def repost_boundary_addon_elements(res, items: list[dict]) -> list[str]:
	"""Post moved boundary add-on elements planned by boundary_addon_repost_plan."""
	if not items:
		return []
	from kamra.business_date import night_charge_dates
	from kamra.folio import _append_charge, save_folios

	folios: dict = {}
	posted_keys: list[str] = []
	for item in items:
		el_key = item["idempotency_key"]
		if _charge_key_standing(el_key):
			continue
		day = item["stay_date"]
		dates = night_charge_dates(res.property, day)
		element_fx = _room_night_contract_fx(res, day)
		_append_charge(folios, res, item["charge_type"], {
			**element_fx,
			**dates,
			"charge_type": item["charge_type"],
			"transaction_code": item["transaction_code"],
			"idempotency_key": el_key,
			"reservation": res.name,
			"description": f"{item['package_name']} · {item['element_name']}",
			"qty": 1,
			"rate": float(item["amount"]),
			"amount": float(item["amount"]),
			"gst_rate": float(item.get("gst_rate") or 0),
			"auto_posted": 1,
		})
		existing_rpa = frappe.db.get_value(
			"Reservation Package Allowance",
			{"reservation": res.name, "idempotency_key": el_key},
			["name", "status"],
			as_dict=True,
			for_update=True,
		)
		if existing_rpa and existing_rpa.status in ("Open", "Consumed"):
			rpa_doc = frappe.get_doc("Reservation Package Allowance", existing_rpa.name, for_update=True)
			rpa_doc.business_date = day
			rpa_doc.valid_until = None
			rpa_doc.save(ignore_permissions=True)
		else:
			pkg_doc = frappe._dict({
				"doctype": item.get("package_doctype") or "Holiday Package",
				"name": item["package"],
				"package_name": item["package_name"],
			})
			_ensure_allowance_record(
				res,
				pkg_doc,
				{
					"element_row": item["element_row"],
					"element_name": item["element_name"],
					"element_type": item["element_type"],
					"transaction_code": item["transaction_code"],
					"charge_type": item["charge_type"],
					"consumption_day": item.get("consumption_day") or "Default",
					"included_in_rate": 0,
					"idempotency_key": el_key,
					"amount": _dec(item["amount"]),
				},
				day,
				folios=folios,
			)
		posted_keys.append(el_key)
	if folios:
		save_folios(folios)
	return posted_keys


def _get_reservation_checked(reservation: str, *, for_update=False):
	# get_doc also checks existence. A separate plain read here would start
	# a repeatable-read snapshot before the writer acquires the stay lock.
	if not reservation:
		frappe.throw(_("Reservation {0} not found.").format(reservation), frappe.DoesNotExistError)
	res = frappe.get_doc("Reservation", reservation, for_update=for_update)
	assert_property_access(res.property)
	return res


def _carries_forward_within_stay(res) -> bool:
	field = "custom_carry_forward_policy"
	return bool(
		res.get("meal_plan")
		and frappe.db.has_column("Meal Plan", field)
		and frappe.db.get_value("Meal Plan", res.meal_plan, field) == "Carry Forward Within Stay"
	)


def allowance_valid_until(row, res):
	if _carries_forward_within_stay(res):
		return res.check_out_date
	if row.consumption_day in ("Same Day", "Next Day") and row.consumption_date:
		return row.consumption_date
	return add_days(row.business_date, int(row.consumption_day != "Same Day"))


def _consumption_window(row, checkout, carry_forward):
	start = getdate(row.consumption_date or row.business_date)
	end = getdate(checkout)
	if row.get("valid_until"):
		end = min(end, getdate(row.valid_until))
	elif not carry_forward:
		end = min(end, start + timedelta(days=int((row.consumption_day or "Default") == "Default")))
	return (start, end) if start <= end else (None, None)


def _post_allowance_overage(res, code, charge_type, label, amount, date, *, key=None, folios=None):
	from kamra.folio import open_line_target, save_folios

	target = open_line_target(res, charge_type)
	own_batch = folios is None
	if own_batch:
		folios = {}
	if target not in folios:
		folios[target] = frappe.get_doc("Folio", target, for_update=True)
	folios[target].append("charges", {
		"posting_date": date, "charge_type": charge_type, "transaction_code": code,
		"reservation": res.name, "description": f"{label.strip()} (Over package allowance)",
		"qty": 1, "rate": float(amount), "amount": float(amount),
		"gst_rate": flt(frappe.db.get_value("Transaction Code", code, "default_tax_rate")) if code else 0,
		"auto_posted": 0, "idempotency_key": key,
	})
	if own_batch:
		save_folios(folios)
	return target


def _locked_allowances(res):
	return frappe.db.sql(
		"""
		SELECT name, creation, business_date, consumption_day, consumption_date, valid_until, element_name, element_type,
		       transaction_code, charge_type, allocated_amount,
		       consumed_amount, overage_amount, status, consumed_refs
		FROM `tabReservation Package Allowance`
		WHERE reservation = %(res)s AND property = %(prop)s
		ORDER BY COALESCE(valid_until, business_date) ASC, COALESCE(consumption_date, business_date), creation, name
		FOR UPDATE
		""",
		{"res": res.name, "prop": res.property},
		as_dict=True,
	)


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Hotel Admin", "F&B Manager", "POS Integrator", "Kamra Agent")
def consume_package_allowance(
	reservation: str,
	transaction_code: str | None = None,
	amount: float = 0,
	business_date: str | None = None,
	source_ref: str | None = None,
	description: str | None = None,
	element_type: str | None = None,
) -> dict:
	"""Apply an outlet charge against open package allowances; post ONLY excess to the folio."""
	res = _get_reservation_checked(reservation, for_update=True)
	if res.status != "Checked In":
		frappe.throw(_("Package credit can only be redeemed during a checked-in stay."))
	unit = minor_unit(res.property)
	req_amount = _quantize(amount, unit)
	if req_amount <= 0:
		frappe.throw(_("Consumed amount must be greater than zero."))
	if not transaction_code and not element_type:
		frappe.throw(_("Provide a Transaction Code or Element Type for allowance consumption."))

	open_day = str(get_business_date(res.property))
	bd = str(getdate(business_date or open_day))
	src_ref = (source_ref or "").strip()
	overage_key = f"pkgover:{res.name}:{src_ref}" if src_ref else None

	if bd == open_day:
		from kamra.folio import refresh_allowances
		refresh_allowances(res, bd)
	all_rows = _locked_allowances(res)

	carry_forward = _carries_forward_within_stay(res)
	service_day = getdate(bd)
	if bd == open_day:
		from kamra.no_show import property_now

		# A late audit keeps the ledger open on yesterday, but breakfast is served today.
		local_day = property_now(res.property).date()
		if local_day == service_day + timedelta(days=1):
			service_day = local_day

	def _matches_scope(row) -> bool:
		start, end = _consumption_window(row, res.check_out_date, carry_forward)
		if start is None or not start <= service_day <= end:
			return False
		if transaction_code and row.transaction_code != transaction_code:
			return False
		if element_type and row.element_type != element_type:
			return False
		return True

	def _remaining_open(rows_list) -> Decimal:
		return sum(
			(
				max(Decimal(0), _quantize(x.allocated_amount, unit) - _quantize(x.consumed_amount, unit))
				for x in rows_list
				if x.status == "Open" and _matches_scope(x)
			),
			Decimal(0),
		)

	if src_ref:
		sale = _redemption_record(src_ref)
		if sale:
			original = json.loads(sale.allocations)
			legacy = json.loads(sale.legacy_request or "{}")
			expected = _dec(legacy["amount"]) if legacy else sum(map(Decimal, original.values()))
			if legacy:
				scope_matches = transaction_code == legacy["code"] and element_type == legacy["type"]
			else:
				scope_matches = all(
					(not transaction_code or transaction_code == r.transaction_code)
					and (not element_type or element_type == r.element_type)
					for r in all_rows if r.name in original
				)
			date_matches = legacy["business_date"] == bd if legacy else getdate(sale.service_date) == service_day
			if sale.reservation != res.name or req_amount != expected or not scope_matches or not date_matches:
				frappe.throw(_("Conflicting redemption for this source reference."))
			return {"reservation": res.name, "absorbed": 0.0, "guest_overage": 0.0,
			        "remaining_allowance": float(_remaining_open(all_rows)), "overage_folio": legacy.get("folio"),
			        "allowance_rows": [], "already_consumed": True}
		existing_folio = _standing_charge_folio(overage_key) if overage_key else None
		ref_already_recorded = any(src_ref in _parse_consumed_refs(r.get("consumed_refs")) for r in all_rows)
		if existing_folio or ref_already_recorded:
			return {
				"reservation": res.name,
				"absorbed": 0.0,
				"guest_overage": 0.0,
				"remaining_allowance": float(_remaining_open(all_rows)),
				"overage_folio": existing_folio,
				"allowance_rows": [],
				"already_consumed": True,
			}

	rows = [r for r in all_rows if r.status == "Open" and _matches_scope(r)]

	remaining_to_cover = req_amount
	absorbed_total = Decimal(0)
	touched_rows: list[dict] = []
	last_row_name: str | None = None
	resolved_code = transaction_code
	resolved_ct = None
	resolved_el_name = None

	for r, take, avail in _allocation_plan(res, rows, req_amount, unit, carry_forward):
		_debit_allowance(res, r, take, avail, src_ref)
		absorbed_total += take
		remaining_to_cover -= take
		last_row_name = r.name
		resolved_code = resolved_code or r.transaction_code
		resolved_ct = resolved_ct or r.charge_type
		resolved_el_name = resolved_el_name or r.element_name
		touched_rows.append({
			"name": r.name,
			"absorbed": float(take),
			"remaining": float(avail - take),
			"status": r.status,
		})

	guest_overage = _quantize(remaining_to_cover, unit)
	overage_folio = None
	if guest_overage > 0:
		if last_row_name:
			prev_over = _quantize(
				frappe.db.get_value("Reservation Package Allowance", last_row_name, "overage_amount") or 0,
				unit,
			)
			frappe.db.set_value(
				"Reservation Package Allowance",
				last_row_name,
				"overage_amount",
				float(_quantize(prev_over + guest_overage, unit)),
				update_modified=True,
			)
		resolved_ct = resolved_ct or (resolved_code and frappe.db.get_value("Transaction Code", resolved_code, "charge_type"))
		resolved_ct = resolved_ct or _ELEMENT_TYPE_CHARGE_TYPE.get(element_type or "", "Misc")
		overage_folio = _post_allowance_overage(res, resolved_code, resolved_ct,
			description or resolved_el_name or resolved_ct, guest_overage, bd, key=overage_key)

	if src_ref:
		amounts = {row["name"]: str(_quantize(row["absorbed"], unit)) for row in touched_rows}
		_save_redemption(res, src_ref, amounts, service_day, None, legacy={
			"business_date": bd, "amount": str(req_amount), "type": element_type, "code": transaction_code, "folio": overage_folio,
		})

	remaining_allowance = _remaining_open(all_rows)

	return {
		"reservation": res.name,
		"absorbed": float(absorbed_total),
		"guest_overage": float(guest_overage),
		"remaining_allowance": float(remaining_allowance),
		"overage_folio": overage_folio,
		"allowance_rows": touched_rows,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Hotel Admin", "Kamra Agent")
def settle_package_breakage(reservation: str, business_date: str | None = None) -> dict:
	"""Settle unconsumed package allowances as breakage profit without charging the guest."""
	from kamra.ledger import record_package_allowance

	res = _get_reservation_checked(reservation)
	unit = minor_unit(res.property)
	bd = str(getdate(business_date or get_business_date(res.property)))

	from kamra.folio import STANDS_ON_ITS_DATE

	frappe.db.sql("SELECT name FROM `tabReservation` WHERE name = %s FOR UPDATE", res.name)
	sql = """
		SELECT name, allocated_amount, consumed_amount
		FROM `tabReservation Package Allowance`
		WHERE reservation = %(res)s AND property = %(prop)s AND status = 'Open'
		    AND NOT (COALESCE(reconciled_sale, 0) = 0 AND COALESCE(idempotency_key, '') LIKE 'pkg:%%'
		        AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` fc
		            WHERE fc.idempotency_key = `tabReservation Package Allowance`.idempotency_key
		              AND """ + STANDS_ON_ITS_DATE + """))
	"""
	params = {"res": res.name, "prop": res.property}
	if business_date:
		sql += " AND COALESCE(consumption_date, business_date) <= %(bd)s"
		params["bd"] = bd
	sql += " FOR UPDATE"
	rows = frappe.db.sql(sql, params, as_dict=True)
	settled_count = 0
	breakage_total = Decimal(0)
	for r in rows:
		alloc = _quantize(r.allocated_amount, unit)
		cons = _quantize(r.consumed_amount, unit)
		unused = max(Decimal(0), _quantize(alloc - cons, unit))
		frappe.db.set_value(
			"Reservation Package Allowance",
			r.name,
			{
				"breakage_amount": float(unused),
				"status": "Settled",
				"settled_on": bd,
			},
			update_modified=True,
		)
		record_package_allowance(res, r.name, debit=unused, opening=unused, breakage=True)
		settled_count += 1
		breakage_total += unused

	return {
		"reservation": res.name,
		"settled_count": settled_count,
		"breakage_total": float(_quantize(breakage_total, unit)),
		"breakage_code": BREAKAGE_TRANSACTION_CODE,
	}


def expire_daily_allowances(res, business_date) -> dict:
	"""Night Audit Step 9 helper: settle allowances whose consumption window ends on the closing date as package breakage."""
	from kamra.ledger import record_package_allowance

	audit_date = getdate(business_date)
	departure_due = bool(res.get("check_out_date") and audit_date >= getdate(res.check_out_date))
	carry_forward = _carries_forward_within_stay(res)

	bd = str(audit_date)
	unit = minor_unit(res.property)
	frappe.db.sql("SELECT name FROM `tabReservation` WHERE name = %s FOR UPDATE", res.name)
	rows = frappe.db.sql(
		"""
		SELECT name, allocated_amount, consumed_amount
		FROM `tabReservation Package Allowance`
		WHERE reservation = %(res)s AND property = %(prop)s
		  AND status = 'Open'
		  AND (%(departure_due)s = 1 OR valid_until <= %(bd)s
		       OR (valid_until IS NULL AND %(carry_forward)s = 0 AND (COALESCE(consumption_date, business_date) < %(bd)s
		       OR (COALESCE(consumption_date, business_date) = %(bd)s
		           AND COALESCE(consumption_day, 'Default') IN ('Same Day', 'Next Day')))))
		FOR UPDATE
		""",
		{"res": res.name, "prop": res.property, "bd": bd, "departure_due": departure_due, "carry_forward": carry_forward},
		as_dict=True,
	)
	count = 0
	breakage = Decimal(0)
	for r in rows:
		alloc = _quantize(r.allocated_amount, unit)
		cons = _quantize(r.consumed_amount, unit)
		unused = max(Decimal(0), _quantize(alloc - cons, unit))
		frappe.db.set_value(
			"Reservation Package Allowance",
			r.name,
			{
				"breakage_amount": float(unused),
				"status": "Settled",
				"settled_on": bd,
			},
			update_modified=True,
		)
		record_package_allowance(res, r.name, debit=unused, opening=unused, breakage=True)
		count += 1
		breakage += unused
	return {"count": count, "breakage_amount": float(_quantize(breakage, unit))}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Hotel Admin", "Revenue Manager", "Kamra Agent")
def package_allowance_summary(reservation: str) -> dict:
	"""Package allowance P&L summary (allocated, consumed, overage billed, breakage profit)."""
	res = _get_reservation_checked(reservation)
	unit = minor_unit(res.property)
	rows = frappe.get_all(
		"Reservation Package Allowance",
		filters={"reservation": res.name, "property": res.property},
		fields=[
			"name", "holiday_package", "meal_plan", "element_name", "element_type",
			"transaction_code", "charge_type", "business_date", "consumption_day", "consumption_date", "valid_until",
			"allocated_amount", "consumed_amount", "overage_amount",
			"breakage_amount", "status", "settled_on", "consumed_refs",
		],
		order_by="business_date asc, creation asc",
	)
	carry_forward = _carries_forward_within_stay(res)
	for row in rows:
		row.element = row.element_name
		row.night_date = row.business_date
		row.source_refs = _parse_consumed_refs(row.pop("consumed_refs", None))
		row.remaining_amount = float(max(0, _quantize(row.allocated_amount, unit)
			- _quantize(row.consumed_amount, unit))) if row.status == "Open" else 0
		row.valid_from_date, row.valid_to_date = _consumption_window(row, res.check_out_date, carry_forward)
	# Outlet connectors can also supply opaque references. Only offer a document
	# link when the check belongs to this property or one of this stay's folios.
	refs = {ref for row in rows for ref in row.source_refs}
	source_documents = {}
	if refs:
		source_documents.update(dict.fromkeys(frappe.get_all("POS Order",
			filters={"property": res.property, "name": ("in", sorted(refs))}, pluck="name"), "POS Order"))
		if frappe.db.exists("DocType", "POS Invoice") and frappe.get_meta("POS Invoice").has_field("kamra_ref"):
			folios = frappe.get_all("Folio", filters={"reservation": res.name, "property": res.property}, pluck="name")
			if folios:
				source_documents.update(dict.fromkeys(frappe.get_all("POS Invoice",
					filters={"kamra_ref": ("in", folios), "name": ("in", sorted(refs))}, pluck="name"), "POS Invoice"))
	allocated = sum((_quantize(r.allocated_amount, unit) for r in rows), Decimal(0))
	consumed = sum((_quantize(r.consumed_amount, unit) for r in rows), Decimal(0))
	overage = sum((_quantize(r.overage_amount, unit) for r in rows), Decimal(0))
	breakage = sum((_quantize(r.breakage_amount, unit) for r in rows), Decimal(0))
	remaining = sum((_dec(row.remaining_amount) for row in rows), Decimal(0))
	entries = frappe.db.sql("""
		SELECT le.source_doctype, le.source_name, SUM(le.credit - le.debit) AS ledger_balance
		FROM `tabFolio Ledger Entry` le JOIN `tabFolio` f ON f.name = le.folio
		WHERE le.ledger = 'Package' AND le.property = %s AND f.reservation = %s
		GROUP BY le.source_doctype, le.source_name ORDER BY le.source_doctype, le.source_name
	""", (res.property, res.name), as_dict=True)
	balances = {(e.source_doctype, e.source_name): _quantize(e.ledger_balance, unit) for e in entries}
	balance = sum(balances.values(), Decimal(0))
	for row in rows:
		credit = balances.pop(("Reservation Package Allowance", row.name), Decimal(0))
		row.ledger_balance = float(credit)
		row.variance = float(credit - _dec(row.remaining_amount))
	unmatched = [{"source_doctype": dt, "source_name": name, "ledger_balance": float(credit)}
	             for (dt, name), credit in balances.items()]
	in_sync = not any(row.variance for row in rows) and not any(balances.values())
	variance = balance - remaining
	holiday_precedence = bool(res.get("meal_plan") and any(row.holiday_package for row in rows))
	if res.get("meal_plan") and not holiday_precedence:
		package = active_package_for_reservation(res)
		holiday_precedence = bool(package and package.doctype == "Holiday Package")
	return {
		"source_documents": source_documents,
		"total_allocated": float(allocated), "total_consumed": float(consumed),
		"total_remaining": float(remaining), "total_breakage": float(breakage),
		"unmatched_ledger": unmatched,
		"ledger_tie": {"in_sync": in_sync, "ledger_balance": float(balance),
		               "rows_remaining": float(remaining), "variance": float(variance)},
		"holiday_precedence": holiday_precedence,
		"precedence_note": _("Holiday Package takes precedence over Meal Plan.") if holiday_precedence else None,
		"reservation": res.name,
		"property": res.property,
		"currency": home_currency(res.property),
		"allocated_total": float(allocated),
		"consumed_total": float(consumed),
		"overage_total": float(overage),
		"breakage_total": float(breakage),
		"remaining_total": float(remaining),
		"net_package_profit": float(_quantize(breakage + overage, unit)),
		"rows": rows,
	}


def folio_package_inclusion_maps(
	fdoc,
	res=None,
	extra_lines=None,
) -> tuple[str, dict[str, int], dict[str, int], dict[tuple[str, str], str]]:
	"""Resolve `(default_display_mode, allowance_included, element_included, package_names)` for a Folio."""
	from kamra.package_folio import parse_package_charge_key

	prop_name = fdoc.get("property")
	folio_res = fdoc.get("reservation")
	if res is None and folio_res and frappe.db.exists("Reservation", folio_res):
		res = frappe.get_doc("Reservation", folio_res)
		if res.property != prop_name:
			res = None
	pkg_doc = active_package_for_reservation(res) if res else None

	if res and res.get("package_display_mode") in DISPLAY_MODES:
		mode = res.package_display_mode
	elif pkg_doc and pkg_doc.get("folio_display_mode") in DISPLAY_MODES:
		mode = pkg_doc.folio_display_mode
	else:
		mode = "Inclusive"

	element_included: dict[str, int] = {}
	if pkg_doc:
		for el in pkg_doc.get("elements") or []:
			element_included[el.name] = 1 if cint(el.get("included_in_rate")) else 0

	res_names: set[str] = set()
	if res:
		res_names.add(res.name)
	pkg_dates_by_res: dict[str, set[str]] = {}
	for c in [*(fdoc.get("charges") or []), *(extra_lines or [])]:
		parsed = parse_package_charge_key(c.get("idempotency_key") or "")
		if parsed:
			rname, _part_id, scope = parsed
			res_names.add(rname)
			stay_day = str(c.get("stay_date") or c.get("posting_date") or ("" if scope == "stay" else scope))
			pkg_dates_by_res.setdefault(rname, set()).add(stay_day)

	allowance_included: dict[str, int] = {}
	if res_names:
		for rpa in frappe.get_all(
			"Reservation Package Allowance",
			filters={"reservation": ("in", sorted(res_names)), "property": prop_name},
			fields=["idempotency_key", "included_in_rate"],
		):
			if rpa.get("idempotency_key"):
				allowance_included[rpa.idempotency_key] = 1 if cint(rpa.get("included_in_rate")) else 0

	package_names: dict[tuple[str, str], str] = {}
	res_cache: dict[str, object] = {res.name: res} if res else {}
	hp_cache: dict[str, str | None] = {}
	hp_elements_cache: dict[str, list[dict]] = {}
	for rname, days in pkg_dates_by_res.items():
		origin = res_cache.get(rname)
		if origin is None and frappe.db.get_value("Reservation", rname, "property") == prop_name:
			origin = frappe.get_doc("Reservation", rname)
			res_cache[rname] = origin
		if not origin:
			continue
		for day in days:
			pkg_id = reservation_package_id(origin, day)
			if pkg_id:
				if pkg_id not in hp_cache:
					hp_cache[pkg_id] = frappe.db.get_value(
						"Holiday Package",
						{"name": pkg_id, "property": prop_name},
						"package_name",
					)
				if pkg_id not in hp_elements_cache:
					hp_elements_cache[pkg_id] = frappe.get_all(
						"Package Element",
						filters={"parent": pkg_id, "parenttype": "Holiday Package"},
						fields=["name", "included_in_rate"],
					)
				for el in hp_elements_cache[pkg_id]:
					element_included.setdefault(el.name, 1 if cint(el.get("included_in_rate")) else 0)
				if hp_cache[pkg_id]:
					package_names[(rname, day)] = hp_cache[pkg_id]
					continue
			active = active_package_for_reservation(origin, day)
			if active and active.get("package_name"):
				package_names[(rname, day)] = active.package_name
			if active:
				for el in active.get("elements") or []:
					element_included.setdefault(el.name, 1 if cint(el.get("included_in_rate")) else 0)

	return mode, allowance_included, element_included, package_names


def assert_bundle_atomic_selection(fdoc, row_names, *, action: str = "move") -> tuple[list[str], dict[str, list[str]]]:
	"""Fail closed if a move/void selection splits a live inclusive package night."""
	from kamra.package_folio import inclusive_bundle_sibling_rows

	_mode, allowance_included, element_included, _pkg_names = folio_package_inclusion_maps(fdoc)
	missing, touched = inclusive_bundle_sibling_rows(
		fdoc.get("charges") or [],
		row_names,
		allowance_included=allowance_included,
		element_included=element_included,
	)
	if missing:
		if action == "void":
			frappe.throw(_(
				"Voiding an inclusive package night must reverse the room charge and its included package elements together."
			))
		frappe.throw(_(
			"Package night lines must move together with their room charge so the bundle and allowance stay intact."
		))
	return missing, touched


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Hotel Admin", "Kamra Agent")
def package_folio_view(folio: str, display_mode: str | None = None) -> dict:
	"""Guest-facing projection of a folio in Inclusive or Separate Add-on mode without mutating GL rows."""
	from kamra.package_folio import build_commercial_folio_projection

	if not frappe.db.exists("Folio", folio):
		frappe.throw(_("Folio {0} not found.").format(folio), frappe.DoesNotExistError)
	fdoc = frappe.get_doc("Folio", folio)
	assert_property_access(fdoc.property)

	default_mode, allowance_included, element_included, package_names = folio_package_inclusion_maps(fdoc)
	mode = display_mode if display_mode in DISPLAY_MODES else default_mode
	unit = minor_unit(fdoc.property)
	proj = build_commercial_folio_projection(
		fdoc.charges,
		display_mode=mode,
		allowance_included=allowance_included,
		element_included=element_included,
		package_names=package_names,
		unit=unit,
		include_voided=False,
	)
	return {
		"folio": fdoc.name,
		"currency": home_currency(fdoc.property),
		"display_mode": proj["display_mode"],
		"has_inclusive_packages": proj["has_inclusive_packages"],
		"lines": proj["commercial_lines"],
		"summary_by_head": proj["commercial_summary_by_head"],
	}


def _element_parent(holiday_package, meal_plan):
	if bool(holiday_package) == bool(meal_plan):
		frappe.throw(_("Select a Meal Plan or Holiday Package."))
	parent = frappe.get_doc("Meal Plan", meal_plan) if meal_plan else frappe.get_doc("Holiday Package", holiday_package)
	assert_property_access(parent.property)
	return parent


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Revenue Manager", "Hotel Admin", "Kamra Agent")
def list_package_elements(holiday_package: str | None = None, meal_plan: str | None = None) -> dict:
	"""Return Package Elements, active Transaction Codes, and per-occupancy Net Room Revenue preview."""
	pkg = _element_parent(holiday_package, meal_plan)

	unit = rate_quantum(pkg.property)
	currency = home_currency(pkg.property)
	pkg_nights = max(1, cint(pkg.get("package_nights") or pkg.get("minimum_nights") or 1))

	elements = [
		{
			"name": el.name,
			"element_name": el.element_name,
			"element_type": el.element_type or "Meal",
			"transaction_code": el.transaction_code,
			"charge_type": el.charge_type or _resolve_element_charge_type(el),
			"allowance_basis": el.allowance_basis or "Per Adult Night",
			"unit_allowance": float(_quantize(el.unit_allowance or 0, unit)),
			"consumption_day": el.consumption_day or "Default",
			"posting_rhythm": el.posting_rhythm or "Every Night",
			"included_in_rate": 1 if cint(el.included_in_rate) else 0,
			"folio_display_mode": el.folio_display_mode or pkg.get("folio_display_mode") or "Inclusive",
			"tax_inclusive": 1 if cint(el.tax_inclusive) else 0,
			"gst_rate": flt(el.gst_rate or 0),
		}
		for el in (pkg.get("package_elements" if meal_plan else "elements") or [])
	]

	txn_codes = frappe.get_all(
		"Transaction Code",
		filters={
			"disabled": 0,
			"txn_type": ("!=", "Payment"),
			"property": ("in", [pkg.property, "", None]),
		},
		fields=["code", "description", "charge_type", "txn_type", "revenue_group"],
		order_by="code asc",
		limit_page_length=200,
	)

	return {
		("meal_plan" if meal_plan else "holiday_package"): pkg.name,
		"package_name": pkg.get("label") if meal_plan else pkg.package_name,
		"property": pkg.property,
		"currency": currency,
		"package_nights": pkg_nights,
		"folio_display_mode": pkg.get("folio_display_mode") or "Inclusive",
		"price_1_pax": float(_quantize(pkg.get("price_1_pax") or pkg.get("price_2_pax") or 0, unit)),
		"price_2_pax": float(_quantize(pkg.get("price_2_pax") or 0, unit)),
		"price_3_pax": float(_quantize(pkg.get("price_3_pax") or 0, unit)),
		"price_4_pax": float(_quantize(pkg.get("price_4_pax") or 0, unit)),
		"elements": elements,
		"transaction_codes": txn_codes,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Revenue Manager", "Hotel Admin")
def save_package_elements(
	holiday_package: str | None = None,
	elements=None,
	folio_display_mode: str | None = None,
	meal_plan: str | None = None,
) -> dict:
	"""Save itemised elements on a meal plan or holiday package."""
	pkg = _element_parent(holiday_package, meal_plan)

	if isinstance(elements, str):
		elements = json.loads(elements)
	if not isinstance(elements, list):
		frappe.throw(_("Elements must be a list."))

	unit = rate_quantum(pkg.property)
	if not meal_plan and folio_display_mode is not None:
		if folio_display_mode not in DISPLAY_MODES:
			frappe.throw(_("Folio display mode must be Inclusive or Separate Add-on."))
		pkg.folio_display_mode = folio_display_mode

	table = "package_elements" if meal_plan else "elements"
	existing_rows = {row.name: row for row in pkg.get(table)}
	pkg.set(table, [])
	for raw in elements:
		if not isinstance(raw, dict):
			continue
		name_val = (raw.get("element_name") or "").strip()
		if not name_val:
			frappe.throw(_("Every package element needs a name."))
		el_type = raw.get("element_type") or "Meal"
		if el_type not in ELEMENT_TYPES:
			frappe.throw(_("Invalid element type: {0}.").format(el_type))
		basis = raw.get("allowance_basis") or "Per Adult Night"
		if basis not in ALLOWANCE_BASES:
			frappe.throw(_("Invalid allowance basis: {0}.").format(basis))
		rhythm = raw.get("posting_rhythm") or "Every Night"
		if rhythm not in POSTING_RHYTHMS:
			frappe.throw(_("Invalid posting rhythm: {0}.").format(rhythm))
		code = (raw.get("transaction_code") or "").strip()
		if not code or not frappe.db.exists("Transaction Code", code):
			frappe.throw(_("Select a valid Transaction Code for {0}.").format(name_val))
		allowance = _quantize(raw.get("unit_allowance") or 0, unit)
		if allowance < 0:
			frappe.throw(_("Unit allowance cannot be negative for {0}.").format(name_val))
		mode = raw.get("folio_display_mode") or pkg.get("folio_display_mode") or "Inclusive"
		if mode not in DISPLAY_MODES:
			mode = "Inclusive"
		# Keep the child identifier referenced by previously posted allowances.
		row = existing_rows.pop(raw.get("name"), None)
		row = pkg.append(table, row or {})
		row.update({
			"element_name": name_val[:140],
			"element_type": el_type,
			"transaction_code": code,
			"charge_type": raw.get("charge_type") or frappe.db.get_value("Transaction Code", code, "charge_type") or _ELEMENT_TYPE_CHARGE_TYPE.get(el_type, "Misc"),
			"allowance_basis": basis,
			"unit_allowance": float(allowance),
			"posting_rhythm": rhythm,
			"consumption_day": raw.get("consumption_day") or row.get("consumption_day") or "Default",
			"included_in_rate": 1 if cint(raw.get("included_in_rate", 1)) else 0,
			"folio_display_mode": mode,
			"tax_inclusive": 1 if cint(raw.get("tax_inclusive", 0)) else 0,
			"gst_rate": flt(raw.get("gst_rate") or 0),
		})

	pkg.save(ignore_permissions=True)
	from kamra.savings import log_action
	log_action(
		"package_elements_saved",
		pkg.doctype,
		pkg.name,
		pkg.property,
		rationale=f"Saved {len(pkg.get(table))} package element(s)",
	)
	return {"ok": True, **list_package_elements(holiday_package, meal_plan)}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Hotel Admin")
def set_reservation_package_display_mode(reservation: str, display_mode: str = "") -> dict:
	"""Override Inclusive vs Separate Add-on folio display mode for one stay."""
	res = _get_reservation_checked(reservation)
	val = (display_mode or "").strip()
	if val and val not in DISPLAY_MODES:
		frappe.throw(_("Display mode must be Inclusive, Separate Add-on, or blank."))
	frappe.db.set_value("Reservation", res.name, "package_display_mode", val, update_modified=True)
	from kamra.savings import log_action
	log_action(
		"package_display_mode",
		"Reservation",
		res.name,
		res.property,
		rationale=f"Package folio display mode set to {val or 'Package Default'}",
	)
	return {"ok": True, "reservation": res.name, "package_display_mode": val}


@frappe.whitelist(methods=["POST"])
@require_roles("Hotel Admin", "Revenue Manager")
def reconcile_package_allowances(reservation: str, mode="preview", supervisor_user=None, supervisor_pin=None,
                                 preview_digest: str | None = None):
	"""Reconcile sold-night entitlements without changing the sale recorded on the folio."""
	from kamra.authz import verify_supervisor
	from kamra.ledger import record_package_allowance
	from kamra.savings import log_action

	if not {"Hotel Admin", "Revenue Manager"}.intersection(frappe.get_roles()):
		frappe.throw(_("Reconciliation requires Hotel Admin or Revenue Manager."), frappe.PermissionError)
	if mode not in ("preview", "apply"):
		frappe.throw(_("Select preview or apply."))
	apply = mode == "apply"
	res = _get_reservation_checked(reservation, for_update=apply)
	if apply and res.status in ("Checked Out", "Cancelled", "No Show"):
		frappe.throw(_("Allowances cannot be reconciled after checkout, cancellation, or no-show."))
	result, writes = _allowance_reconciliation_plan(res, apply=apply)
	missing, adjusted, orphan = result["missing"], result["adjusted"], result["orphan"]
	approver = None
	if apply:
		if preview_digest != result["preview_digest"]:
			error = frappe.TimestampMismatchError(_("Allowances changed. Review the updated preview before confirming."))
			error.http_status_code = 409
			raise error
		if result["requires_approval"]:
			approval_amount = sum(abs(_dec(change["amount"]) - _dec(change["previous_amount"]))
			                      for change in missing + adjusted if change["past"])
			approver = verify_supervisor(res.property, supervisor_user, supervisor_pin, requester=frappe.session.user,
				amount=float(approval_amount), currency=home_currency(res.property),
				reference_doctype="Reservation", reference_name=res.name, action="reconcile_package_allowances")
		for day, pkg, item, row in writes:
			if row:
				amount = max(item["amount"], _dec(row.consumed_amount))
				delta = amount - _dec(row.allocated_amount)
				record_package_allowance(res, row.name, credit=max(0, delta), debit=max(0, -delta),
					opening=_dec(row.allocated_amount) - _dec(row.consumed_amount))
				status = "Consumed" if amount == _dec(row.consumed_amount) else "Open"
				if item.get("void") and not amount:
					status = "Voided"
				frappe.db.set_value("Reservation Package Allowance", row.name, {
					"allocated_amount": float(amount), "idempotency_key": item["idempotency_key"],
					"reconciled_sale": 1, "status": status,
					"included_in_rate": item.get("sale_included_in_rate", row.included_in_rate),
				})
			else:
				name = _ensure_allowance_record(res, pkg, item, day)
				frappe.db.set_value("Reservation Package Allowance", name, "reconciled_sale", 1)
	log_action("reconcile_package_allowances", "Reservation", res.name, res.property, approver=approver,
		rationale=f"{mode}: {len(missing)} missing, {len(adjusted)} adjusted, {len(orphan)} orphan",
		after_snapshot=result, strict=True)
	return result


# Package Element has a meal type, but no meal period. Its transaction code
# can be shared by every meal. Only explicit period names distinguish slots.
_MEAL_PERIODS = {
	"breakfast": {"breakfast", "desayuno", "fruhstuck", "almusal", "sarapan", "早餐", "افطار"},
	"lunch": {"lunch", "dejeuner", "almuerzo", "mittagessen", "almoco", "tanghalian", "午餐", "غداء"},
	"dinner": {"dinner", "supper", "diner", "cena", "abendessen", "jantar", "hapunan", "晚餐", "عشاء"},
}


def _entitlement_meal_slots(element_type, label):
	if element_type != "Meal":
		return set()
	folded = unicodedata.normalize("NFKD", (label or "").casefold())
	words = " ".join(re.findall(r"[^\W_]+", "".join(c for c in folded if not unicodedata.combining(c))))
	# Replace whole phrases first: déjeuner and petit-déjeuner are different periods.
	for phrase, period in (("petit dejeuner", "breakfast"), ("pequeno almoco", "breakfast"),
			("cafe da manha", "breakfast"), ("makan siang", "lunch"), ("makan malam", "dinner")):
		words = re.sub(r"\b" + phrase + r"\b", period, words)
	tokens = set(words.split())
	slots = {period for period, aliases in _MEAL_PERIODS.items() if tokens & aliases}
	if "brunch" in tokens:
		slots.update(("breakfast", "lunch"))
	return slots


def _allowance_sale_amounts(reservation, lock):
	"""Keep original element-sale keys as provenance, but fund credit only from live lines."""
	from kamra.folio import NOT_VOIDED

	lines = frappe.db.sql("""
		SELECT COALESCE(fc.stay_date, fc.posting_date), fc.charge_type, fc.idempotency_key, fc.amount,
		       """ + NOT_VOIDED + """ AS live
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON fc.parent = f.name
		WHERE COALESCE(NULLIF(fc.reservation, ''), f.reservation) = %s AND fc.auto_posted = 1
		  AND IFNULL(fc.reversal_of, '') = ''
		  AND (fc.charge_type = 'Room' OR fc.idempotency_key LIKE 'pkg:%%')"""
		+ (" FOR UPDATE" if lock else ""), reservation)
	room, elements = defaultdict(Decimal), defaultdict(Decimal)
	sale_dates, element_nights = set(), defaultdict(dict)
	for night, kind, key, amount, live in lines:
		# An element can be configured with the Room charge type. Its sale
		# still belongs exclusively to its element key, not the nightly pool.
		is_element = bool(key and key.startswith("pkg:") and key.rsplit(":", 2)[-2] != "room")
		if is_element:
			nights = element_nights[key]
			nights[str(night)] = nights.get(str(night), False) or bool(live)
		if not live:
			continue
		sale_dates.add(str(night))
		if is_element:
			elements[key] += _dec(amount)
		elif kind == "Room":
			room[str(night)] += _dec(amount)
	return sale_dates, room, elements, element_nights


def _sales_by_source(element_only, element_nights, by_key):
	"""Resolve each sale key to one live service night, including routed or re-posted sales."""
	source_sales = {key.rsplit(":", 2)[-2]: defaultdict(set) for key in element_only}
	for key, nights in element_nights.items():
		source = key.rsplit(":", 2)[-2]
		if source not in source_sales:
			continue
		live_days = [night for night, live in nights.items() if live]
		if not live_days:
			continue
		row = by_key.get(key)
		night = str(row.business_date) if row and str(row.business_date) in live_days else min(live_days)
		source_sales[source][night].add(key)
	return source_sales


def _allowance_reconciliation_plan(res, *, apply):
	from kamra.folio import allowance_night_split

	# A second apply may have waited on the reservation. Read its committed
	# entitlements and the property's current business date under the same lock.
	today = getdate(frappe.db.get_value("Property", res.property, "business_date", for_update=apply)
	                or get_business_date(res.property))
	rows = frappe.qb.get_query("Reservation Package Allowance",
		filters={"reservation": res.name, "property": res.property},
		fields=["name", "business_date", "package_element", "element_name", "status", "idempotency_key",
		        "consumed_amount", "allocated_amount", "element_type", "reconciled_sale", "included_in_rate"],
		order_by="business_date, creation, name", for_update=apply, ignore_permissions=True).run(as_dict=True)
	by_element = {(str(row.business_date), row.package_element): row for row in rows}
	by_key = {row.idempotency_key: row for row in rows if row.idempotency_key}
	days, room_sales, element_sales, element_nights = _allowance_sale_amounts(res.name, apply)
	# A keyed folio charge proves an element sale. Only the saved allowance
	# can also establish that it was included in the original room price.
	element_only = {row.idempotency_key for row in rows
	                if row.idempotency_key and row.reconciled_sale and not row.included_in_rate}
	for key, nights in element_nights.items():
		if key in by_key:
			included = by_key[key].included_in_rate
		else:
			# A legacy row can identify the sale by night and source child.
			# A re-posted stay key needs evidence on every possible sale date.
			source = key.rsplit(":", 2)[-2]
			legacy_rows = (by_element.get((night, source)) for night in nights)
			included = all(row and not row.idempotency_key and row.included_in_rate for row in legacy_rows)
		if not included:
			element_only.add(key)
	source_sales = _sales_by_source(element_only, element_nights, by_key)
	element_funded_slots = set()
	candidates = []
	matched = {}
	for day in sorted(days):
		if res.get("share_group_id") or not (str(res.check_in_date) <= day <= str(res.check_out_date)):
			continue
		if day == str(res.check_out_date) and not res.get("is_day_use"):
			continue
		pkg = active_package_for_reservation(res, day, lock=apply)
		if not pkg:
			continue
		redeemed = {}
		sale_postings = {}
		for el in pkg.elements:
			row = by_element.get((day, el.name))
			fixed = el.allowance_basis == "Fixed Per Stay"
			stay_key = f"pkg:{res.name}:{el.name}:stay"
			if el.name in source_sales and (fixed or stay_key in element_only):
				keys = source_sales[el.name].get(day, ())
				exact = stay_key if fixed else f"pkg:{res.name}:{el.name}:{day}"
				key = exact if exact in keys else min(keys, default=None)
				sale_postings[el.name] = key
				row = by_key.get(key) or row
				if key is None or key in element_only:
					element_funded_slots.add((day, el.name))
			elif fixed:
				row = by_key.get(stay_key) or row
			if row and row.status in ("Consumed", "Open"):
				redeemed[el.name] = row.consumed_amount
		split = allowance_night_split(res, pkg, day, redeemed, reconciliation_sale_keys=element_only,
		                             sale_postings=sale_postings)
		for item in split["elements"]:
			key = item["idempotency_key"]
			row = by_key.get(key) or by_element.get((day, item["element_row"]))
			# A basis edit can generate a different key without posting a sale.
			# Keep the recorded folio key for both funding and the allowance write.
			if row and row.idempotency_key in element_nights and key not in element_sales:
				key = item["idempotency_key"] = row.idempotency_key
			element_sold = key in element_sales
			if not element_sold and (not item["included_in_rate"] or day not in room_sales):
				continue
			if row:
				matched[row.name] = (day, key)
				if row.status == "Settled" or (row.status == "Voided" and not row.reconciled_sale):
					continue
				# A plan edit cannot reclassify the recorded sale. Only a different
				# standing folio line supplies new evidence of how the row was funded.
				if element_sold and row.idempotency_key != key:
					item["sale_included_in_rate"] = int(key not in element_only)
			backing_changed = bool(row and (
				(not row.reconciled_sale and not element_sold) or "sale_included_in_rate" in item
			))
			candidates.append((day, pkg, item, row, backing_changed))

	remaining = defaultdict(Decimal, room_sales)
	# Reserve the room-funded portion of each recorded redemption before pricing
	# new grants. Changing a plan cannot change which sale funded past spend.
	for row in rows:
		if not row.included_in_rate or row.status == "Voided":
			continue
		night = str(row.business_date)
		sale_day, matched_key = matched.get(row.name, (night, None))
		budget_day = night if night in room_sales else sale_day
		sale_key = row.idempotency_key or matched_key  # Legacy rows can lack the sale key.
		floor = row.allocated_amount if row.status == "Settled" else row.consumed_amount
		remaining[budget_day] -= max(0, _dec(floor) - element_sales.get(sale_key, 0))

	def funded_amount(night, key, included, requested, spent):
		reserved = max(spent, element_sales.get(key, 0))
		if not included:
			return min(requested, reserved)
		amount = min(requested, reserved + max(0, remaining[night]))
		remaining[night] -= max(0, amount - reserved)
		return amount

	prior_slots = defaultdict(list)
	orphan, missing, adjusted, resolution, writes = [], [], [], [], []
	for prior in rows:
		if prior.name in matched or prior.status == "Voided":
			continue
		night = str(prior.business_date)
		if prior.status == "Open":
			key = prior.idempotency_key
			included = prior.included_in_rate and (night, prior.package_element) not in element_funded_slots
			backed = key in element_sales or (included and night in room_sales)
			previous, spent = _dec(prior.allocated_amount), _dec(prior.consumed_amount)
			amount = previous
			if backed or prior.reconciled_sale or key in element_nights:
				amount = funded_amount(night, key, included, max(previous, spent), spent)
			if amount != previous:
				adjusted.append({"night_date": night, "sale_date": night, "element": prior.element_name,
					"amount": float(amount), "previous_amount": float(previous),
					"lost_backing": not backed, "past": getdate(night) < today})
				writes.append((night, None, {"amount": amount, "idempotency_key": key, "void": not amount}, prior))
				if not amount:
					continue
			else:
				orphan.append({"night_date": night, "element": prior.element_name, "name": prior.name,
				               "amount": float(previous)})
		elif prior.element_type != "Meal":
			continue
		prior_slots[night, prior.element_type].append(_entitlement_meal_slots(prior.element_type, prior.element_name))

	for day, pkg, item, row, backing_changed in candidates:
		spent = _dec(row.consumed_amount) if row else 0
		requested = item["amount"] = max(spent, item["amount"])
		night_date = str(row.business_date) if row else day
		change = {"night_date": night_date, "sale_date": day, "element": item["element_name"],
		          "amount": float(requested), "previous_amount": float(row.allocated_amount) if row else 0,
		          "backing_changed": backing_changed, "past": getdate(min(day, night_date)) < today}
		if not row or row.status == "Voided":
			slots = _entitlement_meal_slots(item["element_type"], item["element_name"])
			retained = prior_slots[day, item["element_type"]]
			ambiguous = item["element_type"] == "Meal" and (not slots or any(not prior for prior in retained))
			if ambiguous:
				resolution.append({**change, "reason": "meal_period"})
			if any(not slots or not prior or slots & prior for prior in retained):
				continue
		budget_day = night_date if night_date in room_sales else day
		item["amount"] = funded_amount(budget_day, item["idempotency_key"], item["included_in_rate"], requested, spent)
		if item["amount"] < requested:
			change.update(requested_amount=float(requested), amount=float(item["amount"]))
			if not item["amount"] and not row:
				resolution.append({**change, "reason": "room_budget" if item["included_in_rate"] else "element_budget"})
		if row and item["amount"] == _dec(row.allocated_amount) and not backing_changed:
			continue
		if not row and not item["amount"]:
			continue
		(adjusted if row else missing).append(change)
		writes.append((day, pkg, item, row))

	result = dict(missing=missing, adjusted=adjusted, orphan=orphan, resolution=resolution,
	              requires_approval=any(change["past"] for change in missing + adjusted))
	# Bind the displayed diff to its record identities and the terms of each
	# entitlement as well. Two distinct elements may have the same display name.
	terms = [(pkg.name if pkg else None, item, row.name if row else None, row.consumed_amount if row else 0)
	         for _, pkg, item, row in writes]
	payload = json.dumps([res.name, res.status, str(today), result, terms], sort_keys=True, default=str)
	result["preview_digest"] = hashlib.sha256(payload.encode()).hexdigest()
	return result, writes


_OUTLET_ROLES = ("POS Integrator", "Hotel Admin", "Front Desk", "Kamra Agent")
_REDEMPTION = "Outlet Package Redemption"


def _requires_cashier_assignment():
	# Both endpoints have already required a redemption role.
	return not set(frappe.get_roles()).intersection(ADMIN + _OUTLET_ROLES)


def _deny_cashier_redemption():
	frappe.throw(_("Not permitted to redeem package credit at this outlet."), frappe.PermissionError)


def _assert_cashier_redemption_scope(property, outlet):
	from frappe.core.doctype.user_permission.user_permission import get_user_permissions

	user = frappe.session.user
	allowed = restricted_properties(user)
	if (
		not property
		or not isinstance(outlet, str)
		or not outlet.strip()
		or (allowed is not None and property not in allowed)
		or not frappe.db.get_value("User", user, "enabled")
		or resolve_property_for_pos_profile(outlet, strict=True) != property
	):
		_deny_cashier_redemption()

	meta = frappe.get_meta("POS Profile")
	field = meta.get_field("applicable_for_users")
	if (
		not field
		or field.fieldtype != "Table"
		or not field.options
		or not frappe.db.table_exists(field.options)
	):
		_deny_cashier_redemption()
	child_meta = frappe.get_meta(field.options)
	if not child_meta.has_field("user"):
		_deny_cashier_redemption()
	member = {
		"parent": outlet,
		"parenttype": "POS Profile",
		"parentfield": "applicable_for_users",
		"user": user,
	}
	if child_meta.has_field("disabled"):
		member["disabled"] = 0
	if child_meta.has_field("enabled"):
		member["enabled"] = 1
	if not frappe.db.exists(field.options, member):
		_deny_cashier_redemption()

	perms = get_user_permissions(user)

	def assigned(doctype):
		return {
			p.doc
			for p in perms.get(doctype, [])
			if not p.applicable_for or p.applicable_for in ("POS Profile", _REDEMPTION)
		}

	profiles = assigned("POS Profile")
	branches = assigned("Branch") or {p.doc for p in perms.get("Branch", [])}
	if (profiles and outlet not in profiles) or (
		branches
		and (
			not meta.has_field("branch")
			or frappe.db.get_value("POS Profile", outlet, "branch") not in branches
		)
	):
		_deny_cashier_redemption()


def _redemption_id(source_ref):
	if not isinstance(source_ref, str) or not source_ref.strip() or len(source_ref) > 140:
		frappe.throw(_("Provide a source reference of up to 140 characters."))
	return hashlib.sha256(source_ref.encode()).hexdigest()


def _redemption_record(source_ref):
	return frappe.db.get_value(_REDEMPTION, _redemption_id(source_ref),
		["reservation", "service_date", "outlet", "allocations", "legacy_request"], as_dict=True, for_update=True)


def _save_redemption(res, source_ref, amounts, day, outlet, legacy=None):
	frappe.get_doc({
		"doctype": _REDEMPTION, "source_ref": source_ref, "reservation": res.name, "service_date": day,
		"outlet": outlet, "allocations": json.dumps(amounts), "legacy_request": json.dumps(legacy) if legacy else None,
	}).insert(ignore_permissions=True, set_name=_redemption_id(source_ref))


def _debit_allowance(res, row, amount, available, source_ref):
	from kamra.ledger import record_package_allowance

	updates = {"consumed_amount": float(_dec(row.consumed_amount) + amount),
	           "status": "Consumed" if amount == available else "Open"}
	if source_ref:
		refs = _parse_consumed_refs(row.get("consumed_refs"))
		updates["consumed_refs"] = json.dumps([*refs, source_ref])
	record_package_allowance(res, row.name, debit=amount, opening=available)
	frappe.db.set_value("Reservation Package Allowance", row.name, updates, update_modified=True)
	row.update(updates)


def _expiry_order(row, res, carry):
	_start, end = _consumption_window(row, res.check_out_date, carry)
	return getdate(row.valid_until or end), getdate(row.consumption_date or row.business_date), row.creation, row.name


def _allocation_plan(res, eligible_rows, total, unit, carry):
	for row in sorted(eligible_rows, key=lambda r: _expiry_order(r, res, carry)):
		available = _quantize(row.allocated_amount, unit) - _quantize(row.consumed_amount, unit)
		take = min(total, available)
		if take > 0:
			yield row, take, available
			total -= take
		if not total:
			break


def _outlet_amounts(lines, unit):
	if isinstance(lines, str):
		try:
			lines = json.loads(lines)
		except ValueError:
			frappe.throw(_("Invalid allocation JSON."))
	if not isinstance(lines, list) or not lines:
		frappe.throw(_("Provide a non-empty list of allowance allocations."))
	amounts = {}
	for line in lines:
		row = line.get("row") if isinstance(line, dict) else None
		if not isinstance(row, str) or not row.strip() or row in amounts:
			frappe.throw(_("Each allocation must identify a distinct allowance row."))
		try:
			amount = _quantize(line.get("amount"), unit)
		except (ValueError, InvalidOperation):
			frappe.throw(_("Invalid allocation amount."))
		if not amount.is_finite() or amount <= 0:
			frappe.throw(_("Allocation amounts must be positive after currency rounding."))
		amounts[row] = str(amount)
	return dict(sorted(amounts.items()))


def _outlet_row(res, name):
	row = frappe.get_doc("Reservation Package Allowance", name, for_update=True)
	if row.name != name or row.reservation != res.name or row.property != res.property:
		frappe.throw(_("Invalid allowance row for this reservation."))
	return row


def _outlet_result(source_ref, amounts):
	return {"source_ref": source_ref, "allocations": [{"row": row, "amount": float(value)} for row, value in amounts.items()]}


@frappe.whitelist(methods=["POST"])
@require_roles(*_OUTLET_ROLES, "URY Cashier")
def apply_outlet_redemption(reservation: str, allocations, source_ref: str, service_date: str, outlet: str):
	"""Debit the specified allowances, rejecting the entire sale if any line cannot be covered.

	On a database snapshot conflict, retry the same source_ref in a fresh transaction.
	"""
	source_ref = (source_ref or "").strip()
	res = _get_reservation_checked(reservation, for_update=True)
	if _requires_cashier_assignment():
		_assert_cashier_redemption_scope(res.property, outlet)
	unit = minor_unit(res.property)
	amounts = _outlet_amounts(allocations, unit)
	if not service_date or not outlet or not outlet.strip() or len(outlet) > 140:
		frappe.throw(_("Provide a service date and outlet."))
	day = getdate(service_date)
	sale = _redemption_record(source_ref)
	if sale:
		if (sale.reservation != res.name or getdate(sale.service_date) != day
				or (not sale.legacy_request and sale.outlet != outlet) or json.loads(sale.allocations) != amounts):
			frappe.throw(_("Conflicting redemption for this source reference."))
		return _outlet_result(source_ref, amounts)
	if res.status != "Checked In":
		frappe.throw(_("Package credit can only be redeemed during a checked-in stay."))

	carry = _carries_forward_within_stay(res)
	open_day = getdate(get_business_date(res.property))
	rows = _locked_allowances(res)
	if any(source_ref in _parse_consumed_refs(row.consumed_refs) for row in rows) or _standing_charge_folio(
		f"pkgover:{res.name}:{source_ref}"
	):
		frappe.throw(_("Conflicting redemption for this source reference."))

	# Only credits for the same transaction code and element type are interchangeable.
	pools = {}
	targets = {}
	for row in rows:
		start, end = _consumption_window(row, res.check_out_date, carry)
		if row.status != "Open" or not start or not start <= day <= end or open_day > end:
			continue
		pool = (row.transaction_code, row.element_type)
		pools.setdefault(pool, []).append(row)
		if row.name in amounts:
			targets[pool] = targets.get(pool, Decimal(0)) + Decimal(amounts[row.name])

	plan = [line for pool, total in targets.items()
	        for line in _allocation_plan(res, pools[pool], total, unit, carry)]
	if {row.name: take for row, take, _avail in plan} != {name: Decimal(v) for name, v in amounts.items()}:
		frappe.throw(_("Allocate available package credit in expiry order."))

	_save_redemption(res, source_ref, amounts, day, outlet)
	for row, take, available in plan:
		_debit_allowance(res, row, take, available, source_ref)
	return _outlet_result(source_ref, amounts)


def _live_overage_parts(res, transfer):
	"""Lock each billing window and reconcile its standing charges and earlier credits."""
	from kamra.folio import void_pairs

	parents = frappe.qb.get_query("Folio Charge", filters={"idempotency_key": transfer["key"]},
		fields=["parent"], for_update=True, ignore_permissions=True).run()
	parts = []
	for parent in sorted({p for p, in parents}):
		folio = frappe.get_doc("Folio", parent, for_update=True)
		voided = void_pairs(folio)
		live = [line for line in folio.charges if line.name not in voided]
		credits = {}
		for line in live:
			if line.corrects_row:
				credits[line.corrects_row] = credits.get(line.corrects_row, Decimal(0)) - _dec(line.amount)
		for line in live:
			if line.idempotency_key != transfer["key"]:
				continue
			if folio.property != res.property or line.reservation != res.name:
				frappe.throw(_("Check the billing window and reconcile the transferred outlet charge before retrying."))
			prior = credits.get(line.name, Decimal(0))
			if not 0 <= prior <= _dec(line.amount) or _dec(line.amount) <= 0:
				frappe.throw(_("Check the billing window and reconcile the transferred outlet charge before retrying."))
			if folio.status == "Closed" and prior < _dec(line.amount):
				frappe.throw(_("Reopen the settled folio before returning the outlet charge."))
			parts.append((folio, line, prior))

	# A missing or voided part, or a previous credit left on another window,
	# cannot be counted as money returned by this request.
	if (sum(_dec(line.amount) for _folio, line, _prior in parts) != _dec(transfer["amount"])
			or sum(prior for _folio, _line, prior in parts) != _dec(transfer["credited"])):
		frappe.throw(_("Check the billing window and reconcile the transferred outlet charge before retrying."))
	return parts


def _refund_transfers(res, history, requested):
	"""Credit live portions on their current folios with their posted tax."""
	from kamra.folio import save_folios

	unit = minor_unit(res.property)
	total = Decimal(0)
	for transfer in history:
		original = Decimal(transfer["amount"])
		prior = Decimal(transfer["credited"])
		amount = min(requested - total, original - prior)
		if not amount:
			continue
		left = amount
		touched = {}
		for folio, charge, credited in _live_overage_parts(res, transfer):
			base = _dec(charge.amount)
			cut = min(left, base - credited)
			if not cut:
				continue
			tax = _dec(charge.gst_amount)
			tax_credit = _quantize(tax * (credited + cut) / base, unit) - _quantize(tax * credited / base, unit)
			folio.append("charges", {
				"posting_date": get_business_date(res.property), "reservation": res.name,
				"charge_type": charge.charge_type, "transaction_code": charge.transaction_code,
				"description": _("Outlet package return"), "qty": 1, "rate": -float(cut),
				"amount": -float(cut), "gst_rate": charge.gst_rate, "gst_amount": -float(tax_credit),
				"tax_as_posted": 1, "corrects_row": charge.name,
			})
			touched[folio.name] = folio
			left -= cut
			if not left:
				break
		save_folios(touched)
		transfer["credited"] = str(prior + amount)
		total += amount
		if total == requested:
			break
	return total


@frappe.whitelist(methods=["POST"])
@require_roles(*_OUTLET_ROLES, "URY Cashier")
def reverse_outlet_redemption(source_ref: str, lines=None, return_ref: str | None = None):
	"""Return unrefunded sale amounts. Each partial return requires a stable transaction reference."""
	from kamra.folio import payment_savepoint

	# A later allocation can fail after an earlier window has been credited.
	with payment_savepoint():
		return _reverse_outlet_redemption(source_ref, lines, return_ref)


def _reverse_outlet_redemption(source_ref, lines, return_ref):
	from kamra.ledger import record_package_allowance

	source_ref = (source_ref or "").strip()
	key = _redemption_id(source_ref)
	reservation = frappe.db.get_value(_REDEMPTION, key, "reservation")
	cashier = _requires_cashier_assignment()
	if not reservation:
		if cashier:
			_deny_cashier_redemption()
		frappe.throw(_("Unknown redemption source reference."))
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	if not cashier:
		assert_property_access(res.property)
	sale = frappe.get_doc(_REDEMPTION, key, for_update=True)
	if cashier:
		_assert_cashier_redemption_scope(res.property, sale.outlet)
	original = json.loads(sale.allocations)
	requested = original if lines is None else _outlet_amounts(lines, minor_unit(res.property))
	if not requested.keys() <= original.keys():
		frappe.throw(_("Return lines must belong to the original redemption."))
	requests = json.loads(sale.return_requests or "{}")
	returns = json.loads(sale.returns or "{}")
	payload = None if lines is None else requested
	if return_ref is None:
		return_key = "full" if lines is None else json.dumps(requested)
		if lines is not None and return_key not in returns:
			frappe.throw(_("Provide a return reference for a partial return."))
	else:
		return_key = "ref:" + _redemption_id(return_ref)
	if return_key in returns:
		if return_key in requests and requests[return_key] != payload:
			frappe.throw(_("Conflicting return for this return reference."))
		return _outlet_result(source_ref, returns[return_key])

	open_day = getdate(get_business_date(res.property))
	carry = _carries_forward_within_stay(res)
	transfers = json.loads(sale.transfers or "{}")
	applied = {}
	for name, value in requested.items():
		prior = sum(_dec(refund.get(name)) for refund in returns.values())
		amount = min(Decimal(value), Decimal(original[name]) - prior)
		if amount <= 0:
			continue
		row = _outlet_row(res, name)
		applied[name] = str(amount)
		guest_credit = _refund_transfers(res, transfers.get(name, []), amount)
		if guest_credit:
			frappe.db.set_value(row.doctype, name, "overage_amount", _dec(row.overage_amount) - guest_credit)
			amount -= guest_credit
			if not amount:
				continue
		if row.status not in ("Open", "Consumed", "Settled") or amount > _dec(row.consumed_amount):
			frappe.throw(_("The returned amount exceeds the recorded consumption on {0}.").format(name))
		updates = {"consumed_amount": _dec(row.consumed_amount) - amount, "status": "Open"}
		record_package_allowance(res, name, credit=amount)
		# Older audits leave fully consumed rows marked Consumed after expiry.
		_start, end = _consumption_window(row, res.check_out_date, carry)
		if row.status == "Settled" or res.status != "Checked In" or not end or open_day > end:
			breakage = amount + row.remaining_amount
			record_package_allowance(res, name, debit=breakage, breakage=True)
			updates.update(status="Settled", settled_on=row.settled_on or open_day,
			               breakage_amount=_dec(row.breakage_amount) + breakage)
		frappe.db.set_value(row.doctype, name, updates)
	returns[return_key] = applied
	requests[return_key] = payload
	frappe.db.set_value(_REDEMPTION, key, {"returns": json.dumps(returns), "return_requests": json.dumps(requests),
	                                      "transfers": json.dumps(transfers)})
	return _outlet_result(source_ref, applied)
