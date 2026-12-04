"""Resolve group defaults before create_booking prices and authorizes each room."""
import frappe
from frappe import _
from frappe.utils import cint


def room_discounts(rooms, *, discount_type, discount_value, discount_reason, discount_currency,
                   discount_note, night_discounts, ota_total, supervisor, supervisor_pin):
	default = dict(discount_type=discount_type, discount_value=discount_value,
	               discount_reason=discount_reason, discount_currency=discount_currency,
	               discount_note=discount_note, night_discounts=night_discounts)
	resolved = []
	for row in rooms:
		terms = {key: row.get(key, value) for key, value in default.items()}
		if "discount_type" in row:
			# A room's stay-wide price replaces the default nightly schedule.
			terms["night_discounts"] = row.get("night_discounts")
			if terms["discount_type"] != discount_type:
				terms["discount_currency"] = row.get("discount_currency")
		if not terms["discount_type"] and not terms["night_discounts"]:
			resolved.append({})
			continue
		if float(ota_total or 0) > 0:
			frappe.throw(_("The OTA total already sets the price; it can't take a desk discount."))
		nights = terms["night_discounts"]
		if isinstance(nights, str):
			nights = frappe.parse_json(nights)
		fixed_night = isinstance(nights, list) and any(
			isinstance(n, dict) and cint(n.get("fixed_rate")) for n in nights
		)
		fixed = row.get("fixed_rate")
		if (
			fixed_night or row.get("fixed_rate_amount") is not None or isinstance(fixed, dict)
			or cint(fixed) or row.get("agreed_rate") is not None or row.get("night_prices")
		):
			frappe.throw(_("A fixed rate replaces discounts and typed prices; use one."))
		resolved.append({**terms, "supervisor_user": supervisor, "supervisor_pin": supervisor_pin})
	return resolved
