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
from contextlib import contextmanager
from decimal import Decimal
from typing import NamedTuple

OPEN_CHECKS = "hospitality_kamra.open_outlet_checks"
OPEN_TILLS = "hospitality_kamra.open_outlet_tills"
_TEXT = ("outlet", "table", "room", "reservation", "opened_at")


@contextmanager
def pack_outlet_cache():
	"""Give scheduled closes the same cache lifetime as an interactive pack."""
	import frappe

	previous = getattr(frappe.local, "audit_outlet_cache", None)
	frappe.local.audit_outlet_cache = {}
	try:
		yield
	finally:
		frappe.local.audit_outlet_cache = previous


def outlet_warning(reason):
	import frappe

	return {
		"status": "Unverified",
		"reason": reason,
		"message": frappe._("Outlet verification unavailable. Figures shown are partial."),
	}


class InvalidOutletResponse(ValueError):
	"""An installed provider returned invalid open checks or tills."""


def read_outlet_report(reader, *args, optional=False, for_close=False):
	"""Keep partial reports available. A close must reject malformed open items."""
	import frappe

	from kamra.erp_bridge import UnexpectedResponseType

	# The pack uses these snapshots in both legacy sections and the daily reconciliation.
	cache = getattr(frappe.local, "audit_outlet_cache", None)
	key = (getattr(getattr(frappe, "session", None), "user", None), reader, for_close, *args)
	if cache is not None and key in cache:
		return cache[key]
	message_count = len(frappe.local.message_log)
	try:
		result = reader(*args), None
	except Exception as exc:
		if isinstance(exc, (frappe.PermissionError, PermissionError)):
			warning = outlet_warning("outlet_permission_denied")
		elif for_close:
			if isinstance(exc, (InvalidOutletResponse, UnexpectedResponseType)):
				raise
			warning = outlet_warning("outlet_read_failed")
			warning["message"] = str(exc) or warning["message"]
		elif optional or isinstance(exc, (frappe.ValidationError, ValueError, UnexpectedResponseType)):
			warning = outlet_warning("outlet_provider_failed")
		else:
			raise
		del frappe.local.message_log[message_count:]
		result = None, warning
	if cache is not None:
		cache[key] = result
	return result


def _places(property: str | None) -> int:
	if not property:
		return 2
	import frappe

	from kamra.ledger import _currency_places

	try:
		return _currency_places(property)
	except frappe.DoesNotExistError:
		return 2


def open_outlet_checks(
	property: str,
	*,
	reservation: str | None = None,
	room: str | None = None,
	business_date: str | None = None,
) -> list[dict] | None:
	"""The outlet checks still open for a stay (reservation, room) or a
	property (business_date), or None when no script is installed."""
	from kamra import erp_bridge

	form = {"property": property, "reservation": reservation, "room": room, "business_date": business_date}
	result = erp_bridge.bridge_call(
		OPEN_CHECKS, response_types=(dict, list), **{k: v for k, v in form.items() if v is not None}
	)
	if result is None:
		return None
	rows = result.get("checks") if isinstance(result, dict) else None
	if not isinstance(rows, list):
		raise InvalidOutletResponse("Invalid outlet check response.")
	places = _places(property)
	return [_check(row, places=places) for row in rows]


def _check(row, *, places: int = 2) -> dict:
	if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"].strip():
		raise InvalidOutletResponse("Invalid outlet check response.")
	amount = row.get("amount")
	if isinstance(amount, bool) or not isinstance(amount, (int, float)):
		raise InvalidOutletResponse("Invalid outlet check response.")
	from kamra.ledger import _round_currency

	out = {"name": row["name"]}
	for key in _TEXT:
		value = row.get(key)
		if value is not None and not isinstance(value, str):
			raise InvalidOutletResponse("Invalid outlet check response.")
		out[key] = value or None
	try:
		if not math.isfinite(amount):
			raise InvalidOutletResponse("Invalid outlet check response.")
		out["amount"] = _round_currency(amount, places)
	except ArithmeticError as exc:
		raise InvalidOutletResponse("Invalid outlet check response.") from exc
	billed = row.get("billed", False)
	if not isinstance(billed, (bool, int)) or billed not in (0, 1):
		raise InvalidOutletResponse("Invalid outlet check response.")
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
		raise InvalidOutletResponse("Invalid outlet till response.") from exc
	if result is None:
		return None
	rows = result.get("tills") if isinstance(result, dict) else None
	if not isinstance(rows, list):
		raise InvalidOutletResponse("Invalid outlet till response.")
	places = _places(property)
	tills = [_till(row, places) for row in rows]
	if len({till["session"] for till in tills}) != len(tills):
		raise InvalidOutletResponse("Invalid outlet till response.")
	return tills


def _till(row, places: int) -> dict:
	from kamra.ledger import _round_currency

	if not isinstance(row, dict) or not isinstance(row.get("session"), str) or not row["session"].strip():
		raise InvalidOutletResponse("Invalid outlet till response.")
	transactions = row.get("transactions")
	if type(transactions) is not int or transactions < 0:
		raise InvalidOutletResponse("Invalid outlet till response.")
	roll = row.get("will_roll_forward", False)
	if not isinstance(roll, (bool, int)) or roll not in (0, 1):
		raise InvalidOutletResponse("Invalid outlet till response.")
	out = {"session": row["session"].strip(), "transactions": transactions}
	for key in ("outlet", "user", "user_name", "business_date", "opened_at"):
		value = row.get(key)
		if value is not None and not isinstance(value, str):
			raise InvalidOutletResponse("Invalid outlet till response.")
		out[key] = value or None
	for key in ("opening_float", "cash_taken"):
		value = row.get(key, 0.0)
		if isinstance(value, bool) or not isinstance(value, (int, float)):
			raise InvalidOutletResponse("Invalid outlet till response.")
		try:
			if value < 0 or not math.isfinite(value):
				raise InvalidOutletResponse("Invalid outlet till response.")
			out[key] = _round_currency(value, places)
		except ArithmeticError as exc:
			raise InvalidOutletResponse("Invalid outlet till response.") from exc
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
	if nullable and key in row and (value is None or value == ""):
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


def _count(row, key):
	value = row.get(key)
	if type(value) is not int or value < 0:
		raise ValueError(f"Invalid {key}.")
	return value


def _lines(
	payload, key, places, *, text=(), nullable=(), amounts=(), nullable_amounts=(), counts=(), flags=()
):
	rows = payload.get(key, [])
	if not isinstance(rows, list):
		raise ValueError(f"Invalid {key}.")
	result = []
	for row in rows:
		if not isinstance(row, dict):
			raise ValueError(f"Invalid {key} row.")
		out = {k: _text_value(row, k) for k in text}
		out.update({k: _text_value(row, k, nullable=True) for k in nullable})
		out.update({k: _amount(row, k, places) for k in amounts})
		for k in nullable_amounts:
			out[k] = None if k in row and row[k] is None else _amount(row, k, places)
		out.update({k: _count(row, k) for k in counts})
		for k in flags:
			if type(row.get(k)) not in (int, bool) or row[k] not in (0, 1):
				raise ValueError(f"Invalid {k}.")
			out[k] = bool(row[k])
		result.append(out)
	return result


def outlet_revenue_summary(
	property: str, start, end, *, by_date=False, _include_internal_keys=False
) -> dict | None:
	"""Sales and tax are net of package coverage. The allowance is informational."""
	dates = {"from_date": str(start), "to_date": str(end)}
	if by_date:
		dates["by_date"] = True
	result = _report(OUTLET_REVENUE, "outlets", property, **dates)
	if result is None:
		return None
	return normalize_erp_outlet_summary(
		result, _places(property), _include_internal_keys=_include_internal_keys
	)


OUTLET_ID_FIELDS = ("outlet_id", "pos_profile", "outlet")


def _outlet_id(row):
	"""Canonical rows may carry the POS profile separately from the display label."""
	if not isinstance(row, dict):
		raise ValueError("Invalid outlet report row.")
	for key in OUTLET_ID_FIELDS:
		if key in row:
			return _text_value(row, key)
	raise ValueError("Missing outlet identifier.")


class _OutletIdentity(NamedTuple):
	profile: str | None
	label: str | None
	name: str | None

	@property
	def entity_key(self):
		"""Declared profile IDs and legacy label/name pairs have separate namespaces."""
		return self.profile or (self.label, self.name)


def _outlet_identity(row, display):
	"""Return explicit profile, provider label and display name without conflating them."""
	if not isinstance(row, dict):
		raise ValueError("Invalid outlet report row.")
	profile = _outlet_id(row) if "outlet_id" in row or "pos_profile" in row else None
	if row.get("legacy_outlet"):
		# A receipt can declare a POS profile while settling a legacy aggregate.
		profile = (
			_text_value(row, "pos_profile") if display == "outlet_name" and row.get("pos_profile") else None
		)
	label_field = "outlet_label" if "outlet_label" in row else "outlet"
	label = _text_value(row, label_field) if label_field in row else profile
	name_field = display if row.get(display) else "name"
	name = _text_value(row, name_field) if row.get(name_field) else None
	return _OutletIdentity(profile, label, name)


def _canonical_outlets(summary):
	"""Match receipts against distinct outlet entities, before reconciling any amounts."""
	outlets = summary.get("outlets", [])
	payments = summary.get("payments_by_mode", [])
	if not isinstance(outlets, list) or not isinstance(payments, list):
		raise ValueError("Invalid outlet report rows.")
	entities = [_outlet_identity(row, "name") for row in outlets]
	if len({entity.entity_key for entity in entities}) != len(entities):
		raise ValueError("Duplicate outlet.")
	receipts = [_outlet_identity(row, "outlet_name") for row in payments]
	keys = [profile or label for profile, label, _ in entities]

	by_label = {}
	for index, entity in enumerate(entities):
		by_label.setdefault(entity.label, set()).add(index)
		if entity.name:
			by_label.setdefault(entity.name, set()).add(index)

	def matching_names(candidates, name, *, search_other_outlets=False):
		if not name:
			return candidates
		exact = {i for i in candidates if entities[i].name == name}
		if not exact and search_other_outlets:
			# A missing display name is weaker evidence than an exact name at another outlet.
			exact = {i for i in by_label.get(name, ()) if entities[i].name == name}
		return exact or {i for i in candidates if not entities[i].name}

	# Promote a legacy aggregate only when a receipt links it to a unique profile.
	# Consider all receipts before changing keys so the result is order independent.
	profiles = {entity.profile: i for i, entity in enumerate(entities) if entity.profile}
	named_owners = {}
	id_only_owners = {}
	receipt_candidates = {}
	for profile, label, name in receipts:
		if not profile or profile in profiles:
			continue
		candidates = matching_names(by_label.get(label, set()), name, search_other_outlets=True)
		if not candidates and name:
			candidates = matching_names(by_label.get(name, set()), name)

		# A receipt repeating only its ID can corroborate a legacy label, but
		# cannot displace another receipt that independently identifies the outlet.
		owners = named_owners
		if not candidates or (label == profile and not name):
			owners = id_only_owners
			candidates = matching_names(
				{i for i in by_label.get(profile, ()) if entities[i].label == profile}, name
			)
		receipt_candidates[profile, label, name] = {i for i in candidates if not entities[i].profile}
		if len(candidates) == 1:
			(index,) = candidates
			if not entities[index].profile:
				owners.setdefault(profile, set()).add(index)

	owners = id_only_owners | named_owners
	proposals = {}
	for profile, candidates in owners.items():
		for index in candidates:
			proposals.setdefault(index, set()).add(profile)

	by_id = {}
	canonical = []
	for index, row in enumerate(outlets):
		entity = entities[index]
		profile, label, _ = entity
		entity_key = entity.entity_key
		ids = proposals.get(index, set())
		if len(ids) == 1:
			(key,) = ids
			if len(owners[key]) == 1:
				profiles[key] = index
				keys[index] = entity_key = key
		key = keys[index]
		by_id.setdefault(key, set()).add(index)
		out = dict(row, outlet=key, outlet_key=entity_key)
		for field, alias in (
			("direct_bill", "to_company"),
			("package_allowance_applied", "package_allowance"),
		):
			if alias in row:
				out.setdefault(field, row[alias])
		if len(ids) > 1:
			out["conflicting_profiles"] = sorted(ids)
		if not profile:
			out["legacy_outlet"] = True
		if label != key:
			out["outlet_label"] = label
		canonical.append(out)

	def profile_matches(profile, label, name):
		if profile in profiles:
			index = profiles[profile]
			return {index} if entities[index].profile else matching_names({index}, name)
		# Failure to promote a profile does not invalidate evidence about which
		# aggregate its tender covers. Keep all candidates if it is ambiguous.
		possible = receipt_candidates.get((profile, label, name), set())
		claimed = matching_names(owners.get(profile, set()), name)
		return (possible & claimed) or possible or claimed or matching_names(by_id.get(profile, set()), name)

	# A terminal may serve multiple outlets. Record profile evidence first,
	# then collect named receipts against that same index regardless of order.
	for profile, label, name in receipts:
		if profile and label:
			by_label.setdefault(label, set()).update(profile_matches(profile, label, name))

	def legacy_matches(label, name):
		matches = matching_names(
			by_id.get(label, set()) | by_label.get(label, set()), name, search_other_outlets=True
		)
		if not matches and name:
			return matching_names(by_label.get(name, set()), name)
		return matches

	named_aliases = {}
	for profile, label, name in receipts:
		if not profile and label and name:
			named_aliases.setdefault(label, set()).update(legacy_matches(label, name))
	for label, matches in named_aliases.items():
		by_label.setdefault(label, set()).update(matches)

	resolved = []
	for row, (profile, label, name) in zip(payments, receipts, strict=True):
		matches = profile_matches(profile, label, name) if profile else legacy_matches(label, name)
		payment = dict(row, outlet_matches=[canonical[i]["outlet_key"] for i in sorted(matches)])
		if name:
			payment["outlet_name"] = name
		if len(matches) == 1:
			(index,) = matches
			payment["outlet"] = keys[index]
			payment["outlet_id"] = profile or keys[index]
			if canonical[index].get("legacy_outlet"):
				payment["legacy_outlet"] = True
				if profile:
					payment["pos_profile"] = profile
			else:
				payment.pop("legacy_outlet", None)
		elif profile or label:
			payment["outlet"] = profile or label
		if label and label != payment.get("outlet"):
			payment["outlet_label"] = label
		resolved.append(payment)
	return dict(summary, outlets=canonical, payments_by_mode=resolved)


def _without_outlet_keys(value):
	if isinstance(value, dict):
		return {key: _without_outlet_keys(item) for key, item in value.items() if key != "outlet_key"}
	if isinstance(value, list):
		return [_without_outlet_keys(item) for item in value]
	return value


def _copy_payment_classification(raw, payment):
	if "class" in raw:
		payment["class"] = _text_value(raw, "class")
	for field in ("reference", "transfer_group_key", "transferred_from", "transferred_to"):
		if field in raw:
			payment[field] = _text_value(raw, field, nullable=True)


def normalize_erp_outlet_summary(result, places, *, _include_internal_keys=False):
	"""Normalize provider revenue. Entity keys are only used by internal sales joins."""
	from kamra.ledger import _round_currency

	refs = result.get("folio_source_refs", [])
	if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref.strip() for ref in refs):
		raise ValueError("Invalid folio source references.")
	outlets = []
	result = _canonical_outlets(result)
	for row in result["outlets"]:
		out = {
			"outlet": _text_value(row, "outlet"),
			"name": _text_value(row, "name") if row.get("name") not in (None, "") else "",
		}
		# Keep the resolved ID explicit for consumers reconciling this summary.
		out["outlet_id"] = out["outlet"]
		if _include_internal_keys:
			out["outlet_key"] = row["outlet_key"]
		if row.get("legacy_outlet"):
			out["legacy_outlet"] = True
		if "outlet_label" in row:
			out["outlet_label"] = row["outlet_label"]
		out["bills"] = _count(row, "bills")
		out["covers"] = _count(row, "covers") if "covers" in row else 0
		out["cost_center"] = _text_value(row, "cost_center", nullable=True) if "cost_center" in row else None
		out["usali_department"] = (
			_text_value(row, "usali_department") if "usali_department" in row else "Food & Beverage"
		)
		for k in ("food", "beverage", "total"):
			out[k] = _amount(row, k, places)
		for k in (
			"other",
			"discounts",
			"tax",
			"service_charge",
			"tips",
			"round_off",
			"package_allowance_applied",
			"direct_payments",
			"to_rooms",
			"direct_bill",
			"unclassified",
		):
			out[k] = _amount(row, k, places) if k in row else 0.0
			# Keep display defaults distinct from reported amounts on every normalization.
			if k not in row or k in row.get("defaulted_amount_fields", ()):
				out.setdefault("defaulted_amount_fields", []).append(k)
		for k in (
			"non_alcoholic_beverage",
			"alcohol",
			"item_discount",
			"order_discount",
			"unreconciled_balance",
			"room_postings",
		):
			source = k if k in row or not k.endswith("_discount") else k + "s"
			if source in row:
				out[k] = _amount(row, source, places)
		components = ("food", "beverage", "other", "unclassified")
		net = sum(Decimal(str(row.get(k, 0))) for k in components)
		if abs(Decimal(str(row["total"])) - net) > Decimal(1).scaleb(-places):
			raise ValueError("Outlet net differs from its components.")
		out["total"] = _round_currency(sum(out[k] for k in components), places)
		out["gross_total"] = (
			_amount(row, "gross_total", places)
			if "gross_total" in row
			else _round_currency(
				sum(out[k] for k in ("total", "tax", "service_charge", "tips", "round_off")), places
			)
		)
		outlets.append(out)
	summary = {
		"outlets": sorted(outlets, key=lambda o: o["name"]),
		"folio_source_refs": refs,
		"payments_by_mode": _lines(
			result,
			"payments_by_mode",
			places,
			text=("outlet", "mode"),
			amounts=("amount",),
			counts=("txns",),
			flags=("is_room_charge", "is_direct_bill"),
		),
		"taxes_by_account": _lines(
			result,
			"taxes_by_account",
			places,
			text=("account",),
			nullable=("description",),
			amounts=("taxable_net", "tax_amount"),
		),
		"direct_postings": _lines(
			result,
			"direct_postings",
			places,
			text=("outlet", "outlet_name", "posting_type", "reference"),
			nullable=("party", "room", "folio"),
			amounts=("amount",),
		),
	}

	if result.get("available") is False:
		summary.update(available=False, reason=result.get("reason") or "provider reported day unavailable")
	if "by_date" in result:
		summary["by_date"] = (
			result["by_date"] if _include_internal_keys else _without_outlet_keys(result["by_date"])
		)
	for raw, payment in zip(result.get("payments_by_mode", []), summary["payments_by_mode"], strict=True):
		if _include_internal_keys:
			matches = raw["outlet_matches"]
			payment["outlet_key"] = matches[0] if len(matches) == 1 else None
		if "outlet_id" in raw or "pos_profile" in raw:
			payment["outlet_id"] = _outlet_id(raw)
		for field in ("outlet_label", "legacy_outlet", "pos_profile"):
			if field in raw:
				payment[field] = raw[field]
		if raw.get("outlet_name"):
			payment["outlet_name"] = _text_value(raw, "outlet_name")
		_copy_payment_classification(raw, payment)
	for raw, posting in zip(result.get("direct_postings", []), summary["direct_postings"], strict=True):
		if "customer_group" in raw:
			posting["customer_group"] = _text_value(raw, "customer_group", nullable=True)
	return summary


_normalize_revenue = normalize_erp_outlet_summary


def _optional_lines(method, key, property, start, end, text, amounts, *, balance_fields=()):
	def read():
		payload = _report(
			"hospitality_kamra." + method, key, property, from_date=str(start), to_date=str(end)
		)
		if payload is None:
			return None
		list(_records(payload[key], "reference"))
		places = _places(property)
		if key == "controls" and "detail" in payload and type(payload["detail"]) is not bool:
			raise ValueError("Invalid controls detail flag.")
		return {
			**({"detail": payload["detail"]} if key == "controls" and "detail" in payload else {}),
			key: _lines(payload, key, places, text=text, amounts=amounts),
			**{k: _amount(payload, k, places) for k in balance_fields if payload.get(k) is not None},
		}

	result, warning = read_outlet_report(read, optional=True)
	return warning or result


def outlet_controls(property, from_date, to_date):
	return _optional_lines(
		"outlet_controls",
		"controls",
		property,
		from_date,
		to_date,
		("reference", "outlet", "control"),
		("amount",),
	)


def receivables_movement(property, from_date, to_date):
	return _optional_lines(
		"receivables_movement",
		"movements",
		property,
		from_date,
		to_date,
		("reference", "party", "customer_group"),
		("amount",),
		balance_fields=("opening", "closing"),
	)


def outlet_cashier_sessions(property: str, business_date) -> list[dict] | None:
	"""Outlet shifts and their tender totals on the property business date."""
	result = _report(OUTLET_CASHIER_SESSIONS, "sessions", property, business_date=str(business_date))
	if result is None:
		return None
	places = _places(property)
	sessions = []
	for row in _records(result["sessions"], "session"):
		out = {
			k: _text_value(row, k)
			for k in (
				"session",
				"outlet",
				"user",
				"user_name",
				"business_date",
				"status",
				"opened_at",
				"source",
			)
		}
		if out["business_date"] != str(business_date) or out["status"] not in ("Open", "Closed"):
			raise ValueError("Invalid outlet shift date or status.")
		out["terminal"] = _text_value(row, "terminal", nullable=True)
		out["closed_at"] = _text_value(row, "closed_at", nullable=out["status"] == "Open")
		for k in (
			"opening_float",
			"cash",
			"card",
			"upi",
			"other",
			"room_charge",
			"paid_outs",
			"drops",
			"petty_cash",
			"expected_cash",
			"counted_cash",
			"variance",
		):
			if out["status"] == "Open" and k in ("counted_cash", "variance") and k in row and row[k] is None:
				out[k] = None
			else:
				out[k] = _amount(row, k, places)
		for k in ("outlet_name", "cost_center", "cashier_id"):
			if k in row:
				out[k] = _text_value(row, k, nullable=True)
		out["direct_bill"] = _amount(row, "direct_bill", places) if "direct_bill" in row else 0.0
		out["payment_modes"] = _lines(
			row,
			"payment_modes",
			places,
			text=("mode",),
			amounts=("expected",),
			nullable_amounts=("counted", "difference"),
		)
		for mode, raw in zip(out["payment_modes"], row.get("payment_modes", []), strict=True):
			if "opening_amount" in raw:
				mode["opening_amount"] = _amount(raw, "opening_amount", places)
		sessions.append({"cashier_id": None, **out, "foreign_drawers": []})
	return sessions


def outlet_room_postings(property: str, business_date) -> list[dict] | None:
	"""Room transfers already posted by the outlet, including any mismatches."""
	result = _report(OUTLET_ROOM_POSTINGS, "postings", property, business_date=str(business_date))
	return _posting_rows(result, property) if result is not None else None


def outlet_room_postings_range(property, start, end):
	"""Return known items and whether the provider confirmed the full reporting period."""
	start, end = str(start), str(end)
	result = _report(
		OUTLET_ROOM_POSTINGS, "postings", property, business_date=end, from_date=start, to_date=end
	)
	if result is None:
		return [], False
	coverage = result.get("from_date"), result.get("to_date")
	if coverage not in ((None, None), (start, end)):
		raise ValueError("Invalid outlet posting period.")
	return _posting_rows(result, property), coverage == (start, end)


def _posting_rows(result, property):
	places = _places(property)
	postings = []
	for row in _records(result["postings"], "name"):
		out = {k: _text_value(row, k) for k in ("name", "outlet", "posted_at")}
		for k in ("room", "reservation", "folio"):
			out[k] = _text_value(row, k, nullable=True) if k in row else None
		out["table_no"] = _text_value(row, "table_no", nullable=True)
		out["amount"] = _amount(row, "amount", places)
		if type(row.get("mismatch")) is not bool:
			raise ValueError("Invalid room mismatch flag.")
		for k in ("outlet_name", "guest_name", "source_ref"):
			if k in row:
				out[k] = _text_value(row, k, nullable=True)
		for k in ("net_amount", "tax_amount", "allowance_applied"):
			if k in row:
				out[k] = _amount(row, k, places)
		postings.append({**out, "mismatch": row["mismatch"] or not out["folio"]})
	return postings
