"""Open checks at outlets another point of sale runs.

When the restaurant, bar and room service run on a separate point of sale,
the app's own POS Order table is empty. Its open checks are then
invisible to check-out and to the End of Day checklist. An integration can
answer for them with an enabled API Server Script at OPEN_CHECKS, called
through kamra.erp_bridge (no RPC of its own). The arguments are the property
and, for one stay, its reservation and room, or the business date being
closed.

The answer is ``{"checks": [{name, outlet, table, room, reservation,
amount, billed, opened_at}]}``. ``name`` and ``amount`` are required.
``billed`` is true once the bill was presented. Everything else is
optional text. A malformed answer raises ValueError: money nobody holds is
never waved through.

A site with no such script gets None, and every caller behaves as before.
"""

from __future__ import annotations

import math
from decimal import Decimal

OPEN_CHECKS = "hospitality_kamra.open_outlet_checks"
OPEN_TILLS = "hospitality_kamra.open_outlet_tills"
_TEXT = ("outlet", "table", "room", "reservation", "opened_at")


def _places(property: str | None) -> int:
	if not property:
		return 2
	import frappe

	from kamra.ledger import _currency_places
	try:
		return _currency_places(property)
	except frappe.DoesNotExistError:
		return 2


def open_outlet_checks(property: str, *, reservation: str | None = None,
                       room: str | None = None, business_date: str | None = None) -> list[dict] | None:
	"""The outlet checks still open for a stay (reservation, room) or a
	property (business_date), or None when no script is installed."""
	from kamra import erp_bridge

	form = {"property": property, "reservation": reservation, "room": room,
	        "business_date": business_date}
	result = erp_bridge.bridge_call(OPEN_CHECKS, response_types=(dict, list),
	                                **{k: v for k, v in form.items() if v is not None})
	if result is None:
		return None
	rows = result.get("checks") if isinstance(result, dict) else None
	if not isinstance(rows, list):
		raise ValueError("Invalid outlet check response.")
	places = _places(property)
	return [_check(row, places=places) for row in rows]


def _check(row, *, places: int = 2) -> dict:
	if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"].strip():
		raise ValueError("Invalid outlet check response.")
	amount = row.get("amount")
	if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not math.isfinite(float(amount)):
		raise ValueError("Invalid outlet check response.")
	from kamra.ledger import _round_currency
	out = {"name": row["name"]}
	for key in _TEXT:
		value = row.get(key)
		if value is not None and not isinstance(value, str):
			raise ValueError("Invalid outlet check response.")
		out[key] = value or None
	out["amount"] = _round_currency(amount, places)
	billed = row.get("billed", False)
	if not isinstance(billed, (bool, int)) or billed not in (0, 1):
		raise ValueError("Invalid outlet check response.")
	out["billed"] = bool(billed)
	return out


def open_outlet_tills(property: str, *, business_date: str | None = None) -> list[dict] | None:
	"""Return open outlet shifts for End of Day, or None without a provider."""
	from kamra import erp_bridge

	form = {"property": property}
	if business_date is not None:
		form["business_date"] = business_date
	try:
		result = erp_bridge.bridge_call(OPEN_TILLS, response_types=(dict, list), **form)
	except erp_bridge.UnexpectedResponseType as exc:
		raise ValueError("Invalid outlet till response.") from exc
	if result is None:
		return None
	rows = result.get("tills") if isinstance(result, dict) else None
	if not isinstance(rows, list):
		raise ValueError("Invalid outlet till response.")
	places = _places(property)
	tills = [_till(row, places) for row in rows]
	if len({till["session"] for till in tills}) != len(tills):
		raise ValueError("Invalid outlet till response.")
	return tills


def _till(row, places: int) -> dict:
	from kamra.ledger import _round_currency

	if not isinstance(row, dict) or not isinstance(row.get("session"), str) or not row["session"].strip():
		raise ValueError("Invalid outlet till response.")
	transactions = row.get("transactions")
	if type(transactions) is not int or transactions < 0:
		raise ValueError("Invalid outlet till response.")
	roll = row.get("will_roll_forward", False)
	if not isinstance(roll, (bool, int)) or roll not in (0, 1):
		raise ValueError("Invalid outlet till response.")
	out = {"session": row["session"].strip(), "transactions": transactions}
	for key in ("outlet", "user", "user_name", "business_date", "opened_at"):
		value = row.get(key)
		if value is not None and not isinstance(value, str):
			raise ValueError("Invalid outlet till response.")
		out[key] = value or None
	for key in ("opening_float", "cash_taken"):
		value = row.get(key, 0.0)
		if isinstance(value, bool) or not isinstance(value, (int, float)):
			raise ValueError("Invalid outlet till response.")
		try:
			if value < 0 or not math.isfinite(value):
				raise ValueError("Invalid outlet till response.")
			out[key] = _round_currency(value, places)
		except ArithmeticError as exc:
			raise ValueError("Invalid outlet till response.") from exc
	# Check the raw cash amount: rounding for display can hide a nonzero taking.
	out["will_roll_forward"] = bool(roll) and transactions == 0 and row.get("cash_taken", 0) == 0
	return out


OUTLET_REVENUE = "hospitality_kamra.outlet_revenue_summary"
OUTLET_CASHIER_SESSIONS = "hospitality_kamra.outlet_cashier_sessions"
OUTLET_ROOM_POSTINGS = "hospitality_kamra.outlet_room_postings"


def _report(method, key, property, **dates):
	from kamra import erp_bridge
	try:
		result = erp_bridge.bridge_call(method, response_types=(dict,), property=property, **dates)
	except erp_bridge.UnexpectedResponseType as exc:
		raise ValueError(f"Invalid {key} response.") from exc
	if result is not None and (not isinstance(result, dict) or not isinstance(result.get(key), list)):
		raise ValueError(f"Invalid {key} response.")
	return result


def _records(rows, id_key):
	seen = set()
	for row in rows:
		if not isinstance(row, dict):
			raise ValueError("Invalid outlet report row.")
		identifier = _text_value(row, id_key)
		if identifier in seen:
			raise ValueError(f"Duplicate {id_key}.")
		seen.add(identifier)
		yield row


def _text_value(row, key, nullable=False):
	value = row.get(key)
	if nullable and key in row and value is None:
		return None
	if not isinstance(value, str) or not value.strip():
		raise ValueError(f"Invalid {key}.")
	return value.strip()


def _amount(row, key, places):
	from kamra.ledger import _round_currency
	value = row.get(key)
	if type(value) not in (int, float):
		raise ValueError(f"Invalid {key}.")
	try:
		if not math.isfinite(value):
			raise ValueError(f"Invalid {key}.")
		return _round_currency(value, places)
	except ArithmeticError as exc:
		raise ValueError(f"Invalid {key}.") from exc


def outlet_revenue_summary(property: str, start, end) -> dict | None:
	"""Net sales by outlet, with the folio references included in those sales."""
	from kamra.ledger import _round_currency

	result = _report(OUTLET_REVENUE, "outlets", property, from_date=str(start), to_date=str(end))
	if result is None:
		return None
	refs = result.get("folio_source_refs")
	if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref.strip() for ref in refs):
		raise ValueError("Invalid folio source references.")
	places = _places(property)
	outlets = []
	for row in _records(result["outlets"], "outlet"):
		out = {k: _text_value(row, k) for k in ("outlet", "name")}
		bills = row.get("bills")
		if type(bills) is not int or bills < 0:
			raise ValueError("Invalid bill count.")
		out.update({k: _amount(row, k, places) for k in ("food", "beverage", "to_rooms", "total")})
		difference = Decimal(str(row["total"])) - Decimal(str(row["food"])) - Decimal(str(row["beverage"]))
		if abs(difference) > Decimal(1).scaleb(-places):
			raise ValueError("Outlet total differs from food and beverage.")
		# Use the displayed components for a total that ties in every report.
		out["total"] = _round_currency(Decimal(str(out["food"])) + Decimal(str(out["beverage"])), places)
		outlets.append({**out, "bills": bills})
	return {"outlets": sorted(outlets, key=lambda o: o["name"]), "folio_source_refs": refs}


def outlet_cashier_sessions(property: str, business_date) -> list[dict] | None:
	"""Outlet shifts and their tender totals on the property business date."""
	result = _report(OUTLET_CASHIER_SESSIONS, "sessions", property, business_date=str(business_date))
	if result is None:
		return None
	places = _places(property)
	sessions = []
	for row in _records(result["sessions"], "session"):
		out = {k: _text_value(row, k) for k in
		       ("session", "outlet", "user", "user_name", "business_date", "status", "opened_at", "source")}
		if out["business_date"] != str(business_date) or out["status"] not in ("Open", "Closed"):
			raise ValueError("Invalid outlet shift date or status.")
		out["terminal"] = _text_value(row, "terminal", nullable=True)
		out["closed_at"] = _text_value(row, "closed_at", nullable=out["status"] == "Open")
		for k in ("opening_float", "cash", "card", "upi", "other", "room_charge", "paid_outs",
		          "drops", "petty_cash", "expected_cash", "counted_cash", "variance"):
			if out["status"] == "Open" and k in ("counted_cash", "variance") and k in row and row[k] is None:
				out[k] = None
			else:
				out[k] = _amount(row, k, places)
		sessions.append({**out, "cashier_id": None, "foreign_drawers": []})
	return sessions


def outlet_room_postings(property: str, business_date) -> list[dict] | None:
	"""Room transfers already posted by the outlet, including any mismatches."""
	result = _report(OUTLET_ROOM_POSTINGS, "postings", property, business_date=str(business_date))
	if result is None:
		return None
	places = _places(property)
	postings = []
	for row in _records(result["postings"], "name"):
		out = {k: _text_value(row, k) for k in ("name", "outlet", "room", "reservation", "folio", "posted_at")}
		out["table_no"] = _text_value(row, "table_no", nullable=True)
		out["amount"] = _amount(row, "amount", places)
		if type(row.get("mismatch")) is not bool:
			raise ValueError("Invalid room mismatch flag.")
		postings.append({**out, "mismatch": row["mismatch"]})
	return postings
