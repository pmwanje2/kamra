"""Shared FX rate staleness helpers used by both booking fixed-rate quotes and payment settlement rates."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation


def _parse_iso_date(raw) -> date | None:
	if not raw:
		return None
	if isinstance(raw, datetime):
		return raw.date()
	if isinstance(raw, date):
		return raw
	try:
		return date.fromisoformat(str(raw).strip()[:10])
	except (TypeError, ValueError):
		return None


def finite_non_negative_decimal(raw) -> Decimal | None:
	if raw in (None, "") or isinstance(raw, bool):
		return None
	try:
		value = Decimal(str(raw))
	except (InvalidOperation, ValueError, TypeError):
		return None
	if not value.is_finite() or value < 0:
		return None
	return value


def non_negative_setting(property: str, key: str) -> Decimal:
	from kamra.settings import get_setting

	dec = finite_non_negative_decimal(get_setting(property, key, 0))
	return dec if dec is not None else Decimal(0)


def fx_age_fields(raw_date, business_date, warning_days: int) -> dict:
	"""Return canonical (`rate_date`, `age_days`, `stale`) matching K-RATE-GUARD semantics."""
	rate_dt = _parse_iso_date(raw_date)
	biz_dt = _parse_iso_date(business_date)
	rate_date = str(rate_dt) if rate_dt else None
	age_days = max(0, int((biz_dt - rate_dt).days)) if rate_dt and biz_dt else None
	stale = bool(warning_days > 0 and age_days is not None and age_days > warning_days)
	return {"rate_date": rate_date, "age_days": age_days, "stale": stale}
