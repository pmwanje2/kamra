"""Indicative tax for quotes based on the property's invoice tax basis."""

from decimal import ROUND_HALF_UP, Decimal

from kamra import erp_bridge, pricing
from kamra.localization import money_text


def estimate(amount, property: str, *, inclusive: bool | None = None, currency: str | None = None) -> dict | None:
	if not erp_bridge.is_bridge_active():
		return None
	basis = pricing.tax_basis(property)
	if not basis or not basis.get("determined"):
		return None

	rate = Decimal(str(basis.get("rate") or 0))
	value = Decimal(str(amount or 0))
	if rate <= 0 or value <= 0:
		return None

	is_inclusive = bool(basis.get("inclusive")) if inclusive is None else inclusive
	currency = currency or pricing.property_currency(property)
	tax = value * rate / (100 + rate if is_inclusive else 100)
	tax = tax.quantize(pricing.rate_quantum(currency=currency), rounding=ROUND_HALF_UP)
	label = basis.get("label")
	formatted = money_text(None, tax, currency)
	return {
		"label": label,
		"rate": float(rate),
		"inclusive": is_inclusive,
		"amount": float(tax),
		"currency": currency,
		"text": f"{label} ≈ {formatted} · final on tax invoice",
	}
