"""Indicative tax for quotes based on the property's invoice tax basis."""

from decimal import ROUND_HALF_UP, Decimal

import frappe

from kamra import erp_bridge, pricing


def estimate(
	amount,
	property: str,
	*,
	inclusive: bool | None = None,
	currency: str | None = None,
	basis: dict | None = None,
) -> dict | None:
	is_bridge_active = getattr(erp_bridge, "is_bridge_active", None)
	if is_bridge_active is None or not is_bridge_active():
		return None
	if basis is None:
		before = len(getattr(frappe.local, "message_log", None) or [])
		try:
			basis = pricing.tax_basis(property)
		except frappe.PermissionError:
			if getattr(frappe.local, "message_log", None):
				del frappe.local.message_log[before:]
			return None
	if not basis or not basis.get("determined"):
		return None

	rate = Decimal(str(basis.get("rate") or 0))
	value = Decimal(str(amount or 0))
	if rate <= 0 or value <= 0:
		return None

	from kamra.localization import _minor_unit_for_currency
	from kamra.sop import format_money

	is_inclusive = bool(basis.get("inclusive") if inclusive is None else inclusive)
	currency = currency or pricing.property_currency(property)
	tax = value * rate / (100 + rate if is_inclusive else 100)
	places = _minor_unit_for_currency(currency)
	tax = tax.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
	label = basis.get("label")
	formatted = format_money(f"{currency} ", tax, decimals=places)
	return {
		"label": label,
		"rate": float(rate),
		"inclusive": is_inclusive,
		"amount": float(tax),
		"currency": currency,
		"text": f"{label} ≈ {formatted} · final on tax invoice",
	}
