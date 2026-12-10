"""Property-currency outlet sales, including optional business-day detail."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from kamra import outlet_checks
from kamra.ledger import _round_currency

_FIELDS = (
	"food",
	"non_alcoholic_beverage",
	"alcohol",
	"other",
	"unclassified",
	"bills",
	"covers",
	"item_discount",
	"order_discount",
	"net",
	"tax",
	"gross",
	"unreconciled_balance",
)
_MODES = {
	"cash": "cash",
	"foreign cash": "cash",
	"credit card": "card",
	"debit card": "card",
	"card": "card",
	"visa": "card",
	"mastercard": "card",
	"mobile money": "mobile_money",
	"mtn momo": "mobile_money",
	"airtel money": "mobile_money",
	"upi": "mobile_money",
	"room charge": "room_charge",
	"direct bill": "direct_bill",
	"package allowance": "package_allowance",
}


def _tender_class(payment):
	if payment["is_room_charge"]:
		return "room_charge"
	if payment["is_direct_bill"]:
		return "direct_bill"
	label = payment.get("class", payment["mode"]).casefold().replace("_", " ")
	return _MODES.get(label, "other")


def _tender_key(row):
	return row["mode"], row["class"]


def _aggregate_tenders(rows):
	grouped = {}
	for row in rows:
		key = _tender_key(row)
		total = grouped.setdefault(key, dict(mode=key[0], amount=Decimal(0), txns=0))
		total["class"] = key[1]
		total["amount"] += Decimal(str(row["amount"]))
		total["txns"] += row["txns"]
	return [dict(row, amount=float(row["amount"])) for row in grouped.values()]


def _totals(rows, places):
	return {key: _round_currency(sum(Decimal(str(row[key])) for row in rows), places) for key in _FIELDS}


def _averages(row, places):
	for denominator, key, default in (
		("bills", "average_check", 0),
		("covers", "average_check_per_cover", None),
	):
		row[key] = (
			_round_currency(Decimal(str(row["net"])) / row[denominator], places)
			if row[denominator]
			else default
		)


def _entity_key(row, fallback):
	key = row.get("outlet_key", row[fallback])
	# JSON summaries represent legacy (label, name) keys as arrays.
	return tuple(key) if isinstance(key, list) else key


def _snapshot(summary, places):
	from frappe import _

	payments = defaultdict(list)
	for p in summary["payments_by_mode"]:
		payments[_entity_key(p, "outlet")].append(
			{"mode": p["mode"], "class": _tender_class(p), "amount": p["amount"], "txns": p["txns"]}
		)
	rows = []
	warnings = []
	if None in payments:
		warnings.append(
			_("Some tenders could not be assigned to a single outlet. They are included in the report total.")
		)
	for outlet in summary["outlets"]:
		row = {key: outlet.get(key, 0) for key in _FIELDS}
		net = outlet["total"]
		key = _entity_key(outlet, "outlet")
		row.update(
			outlet=outlet.get("name")
			or outlet.get("outlet_label")
			or outlet.get("outlet_id")
			or outlet["outlet"],
			outlet_id=outlet["outlet"],
			outlet_key=key,
			outlet_label=outlet.get("outlet_label", outlet["outlet"]),
			net=net,
			gross=outlet["gross_total"],
			non_alcoholic_beverage=outlet.get(
				"non_alcoholic_beverage", _round_currency(outlet["beverage"] - row["alcohol"], places)
			),
			tenders=_aggregate_tenders(payments[key]),
		)
		if outlet.get("legacy_outlet"):
			row["legacy_outlet"] = True
		paid = sum(Decimal(str(t["amount"])) for t in row["tenders"])
		outstanding = Decimal(str(row["gross"])) - paid
		if "unreconciled_balance" not in outlet:
			row["unreconciled_balance"] = _round_currency(outstanding, places)
		elif abs(Decimal(str(row["unreconciled_balance"])) - outstanding) > Decimal("0.01"):
			warnings.append(
				f"Outlet {row['outlet_id']} settlement mismatch: tenders total {paid}, "
				f"reported balance {row['unreconciled_balance']}, gross {row['gross']}."
			)
		_averages(row, places)
		rows.append(row)
	return {
		"outlets": rows,
		"tenders": _aggregate_tenders(t for group in payments.values() for t in group),
		"taxes": summary["taxes_by_account"],
		"postings": list(dict.fromkeys(summary["folio_source_refs"])),
		"_source": summary,
		"totals": _totals(rows, places),
		"warnings": warnings,
	}


def _index_days(raw):
	if isinstance(raw, dict):
		return raw
	if not isinstance(raw, list):
		raise ValueError("Invalid daily outlet sales.")
	days = {}
	for row in raw:
		day = row["date"]
		if "outlets" not in row and any(key in row for key in outlet_checks.OUTLET_ID_FIELDS):
			group = days.setdefault(day, {"outlets": [], "payments_by_mode": []})
			group["outlets"].append(row)
			group["payments_by_mode"].extend(row.get("payments_by_mode", []))
		elif day in days:
			raise ValueError(f"Duplicate outlet summary for {day}.")
		else:
			days[day] = row
	return days


def _confirmed_profiles(days):
	# A legacy label/name pair may refer to a profile seen on another day.
	# Require both fields to agree and leave shared aliases or coexisting rows separate.
	pairs = {}
	declared_labels = set()
	profiles = defaultdict(set)
	for day in days:
		for row in day["outlets"]:
			key = row["outlet_key"]
			if not isinstance(key, str):
				continue
			name = row["outlet"]
			declared_labels.add((row["outlet_label"], name))
			for label in (key, row["outlet_label"]):
				pairs[label, name] = key
				profiles[label].add(key)
			profiles[name].add(key)
	confirmed = {
		(label, name): key
		for (label, name), key in pairs.items()
		if profiles[label] == profiles[name] == {key}
	}
	rejected = set()
	for day in days:
		sources = defaultdict(set)
		for row in day["outlets"]:
			key = row["outlet_key"]
			sources[confirmed.get(key, key)].add(key)
		for profile, keys in sources.items():
			if len(keys) < 2:
				continue
			# A declared profile owns its row. Otherwise only a unique declared
			# label/name pair can claim it ahead of a coexisting ID-only alias.
			matching_labels = keys & declared_labels
			if profile not in keys and len(matching_labels) == 1:
				rejected.update(keys - matching_labels)
			else:
				rejected.update(keys)
	return {pair: profile for pair, profile in confirmed.items() if pair not in rejected}


def _roll_up(days, places):
	confirmed = _confirmed_profiles(days)

	grouped = defaultdict(list)
	for day in days:
		for row in day["outlets"]:
			key = _entity_key(row, "outlet_id")
			grouped[confirmed.get(key, key)].append(row)
	outlets = []
	for key, rows in grouped.items():
		row = _totals(rows, places)
		row.update(
			outlet_id=key if isinstance(key, str) else rows[0]["outlet_id"],
			outlet_key=key,
			outlet=rows[0]["outlet"],
			tenders=_aggregate_tenders(t for r in rows for t in r["tenders"]),
		)
		if all(r.get("legacy_outlet") for r in rows):
			row["legacy_outlet"] = True
		row["bills"], row["covers"] = int(row["bills"]), int(row["covers"])
		_averages(row, places)
		outlets.append(row)
	return sorted(outlets, key=lambda row: (row["outlet"], row["outlet_id"]))


def _unattributed_vat(total, accounts):
	return Decimal(str(total)) - sum(Decimal(str(row["tax_amount"])) for row in accounts)


def _roll_up_taxes(days, places):
	accounts = {}
	for day in days:
		for tax in day["taxes"]:
			row = accounts.setdefault(
				tax["account"], dict(tax, taxable_net=Decimal(0), tax_amount=Decimal(0))
			)
			for field in ("taxable_net", "tax_amount"):
				row[field] += Decimal(str(tax[field]))
	return [
		dict(
			row,
			taxable_net=_round_currency(row["taxable_net"], places),
			tax_amount=_round_currency(row["tax_amount"], places),
		)
		for row in accounts.values()
	]


def _daily_summary(raw, places):
	if isinstance(raw, list):
		raw = {"outlets": raw}
	if raw.get("available") is False:
		raise ValueError(raw.get("reason") or "provider reported day unavailable")
	# Some bridges send canonical outlet rows with tenders nested under
	# each outlet; older summaries put payment lines alongside the outlets.
	outlets = []
	payments = list(raw.get("payments_by_mode", []))
	nested_start = len(payments)
	parent_keys = []
	for item in raw["outlets"]:
		row = dict(item)
		# Serialized sales rows use net and put the display name in outlet.
		# A provider aggregate has total and may legitimately omit its name.
		if "net" in row and "total" not in row:
			if row.get("legacy_outlet") and row.get("outlet_id") and "name" not in row:
				row.setdefault("outlet_label", row["outlet_id"])
			row["total"] = row["net"]
			row.setdefault("name", row.get("outlet"))
		if "outlet" not in row:
			row["outlet"] = outlet_checks._outlet_id(row)
		# Flat daily rows may be serialized sales rows with a separate legacy key.
		key = _entity_key(row, "outlet")
		if isinstance(key, tuple):
			row["outlet_label"], row["name"] = key
			row["legacy_outlet"] = True
		if "beverage" not in row:
			row["beverage"] = row.get("non_alcoholic_beverage", 0) + row.get("alcohol", 0)
		if "gross" in row:
			row.setdefault("gross_total", row["gross"])
		for tender in row.get("tenders", []):
			parent_keys.append(outlet_checks._outlet_identity(row, "name").entity_key)
			payments.append(
				{
					"outlet": row["outlet"],
					**{
						k: row[k]
						for k in ("outlet_id", "pos_profile", "outlet_label", "legacy_outlet")
						if k in row
					},
					"outlet_name": row.get("name") or "",
					"is_direct_bill": False,
					"is_room_charge": False,
					**tender,
				}
			)
		outlets.append(row)
	report = dict(raw, outlets=outlets, payments_by_mode=payments)
	summary = outlet_checks.normalize_erp_outlet_summary(report, places, _include_internal_keys=True)
	# Nested tenders already identify their parent, including legacy outlets with shared labels.
	if parent_keys:
		resolved = {
			outlet_checks._outlet_identity(row, "name").entity_key: row["outlet_key"]
			for row in summary["outlets"]
		}
		for payment, key in zip(summary["payments_by_mode"][nested_start:], parent_keys, strict=True):
			payment["outlet_key"] = resolved[key]
	return _snapshot(summary, places)


def _public_sales(result, include_source=False):
	for snapshot in (result, *result.get("by_date", ())):
		if not include_source:
			snapshot.pop("_source", None)
		for row in snapshot["outlets"]:
			row.pop("outlet_key", None)
			row.pop("outlet_label", None)
	return result


def sales(property_name, start_date, end_date, by_date=False, *, reader=None, include_source=False):
	"""Read the full span once. Older bridges need up to 31 additional one-day reads."""
	start, end = (date.fromisoformat(str(value)) for value in (start_date, end_date))
	if start > end:
		raise ValueError("Invalid outlet sales date range.")
	places = outlet_checks._places(property_name)

	def read(first, last, *, split=False):
		summary = (reader or outlet_checks.outlet_revenue_summary)(
			property_name, first, last, by_date=split, _include_internal_keys=True
		)
		if summary is None:
			raise ValueError("provider unavailable")
		if summary.get("available") is False:
			raise ValueError(summary["reason"])
		return summary

	def read_quiet(first, last, *, split=False):
		import frappe

		log = getattr(frappe.local, "message_log", None)
		before = len(log) if isinstance(log, list) else None
		try:
			return read(first, last, split=split)
		except Exception:
			current = getattr(frappe.local, "message_log", None)
			if isinstance(current, list):
				del current[before or 0 :]
			raise

	empty = outlet_checks.normalize_erp_outlet_summary({"outlets": []}, places)
	try:
		summary = read_quiet(start, end, split=by_date)
		result = _snapshot(summary, places)
	except Exception as exc:
		summary = empty
		result = _snapshot(empty, places)
		result["reason"] = str(exc)
		result["warnings"].append(f"Outlet sales unavailable: {exc}")
	if not by_date:
		return _public_sales(result, include_source)

	days = result["by_date"] = []
	native = summary.get("by_date")
	if native is not None:
		try:
			native = _index_days(native)
		except (KeyError, TypeError, ValueError) as exc:
			result["warnings"].append(f"Invalid daily outlet sales: {exc}")
			native = None
	count = (end - start).days + 1
	if native is None and count > 31:
		count = 31
		result["warnings"].append("Daily outlet sales limited to the first 31 days.")
	for offset in range(count):
		day = start + timedelta(days=offset)
		key = day.isoformat()
		try:
			if native is not None:
				detail = _daily_summary(native.get(key, {"outlets": []}), places)
			elif start == end:
				if summary is empty:
					raise ValueError(result["reason"])
				detail = _snapshot(summary, places)
			else:
				detail = _snapshot(read_quiet(day, day), places)
		except Exception as exc:
			detail = _snapshot(empty, places)
			detail["reason"] = str(exc)
			detail["warnings"].append(f"Outlet sales unavailable: {exc}")
		for warning in detail["warnings"]:
			if start != end or warning not in result["warnings"]:
				result["warnings"].append(f"{key}: {warning}")
		days.append(dict(detail, date=key, available="reason" not in detail))
	# A complete split is the source of the displayed totals. Two successive
	# queries can straddle a settlement. Keep range posting refs in either case.
	covered = [d for d in days if d["available"]]
	if summary is empty or len(covered) == (end - start).days + 1:
		rows = _roll_up(covered, places)
		totals = _totals(rows, places)
		tenders = _aggregate_tenders(t for day in covered for t in day["tenders"])
		if summary is not empty and (
			totals != result["totals"]
			or sorted(tenders, key=_tender_key) != sorted(result["tenders"], key=_tender_key)
		):
			result["warnings"].append("Range and daily outlet sales differ. Totals use the daily breakdown.")
		taxes = _roll_up_taxes(covered, places)
		daily_reconciled = all(_unattributed_vat(d["totals"]["tax"], d["taxes"]) == 0 for d in covered)
		if (
			(not daily_reconciled or not taxes)
			and result["taxes"]
			and (
				result["totals"]["tax"] == totals["tax"]
				and _unattributed_vat(totals["tax"], result["taxes"]) == 0
			)
		):
			taxes = result["taxes"]
		elif not daily_reconciled:
			gap = _unattributed_vat(totals["tax"], taxes)
			result["warnings"].append(f"Daily VAT account detail is incomplete. Net unattributed VAT: {gap}.")
		result.update(outlets=rows, totals=totals, tenders=tenders, taxes=taxes)
	else:
		result["covered_totals"] = _totals([d["totals"] for d in covered], places)
		result["unattributed_gap"] = {
			key: _round_currency(Decimal(str(amount)) - Decimal(str(result["covered_totals"][key])), places)
			for key, amount in result["totals"].items()
		}
	if summary is empty:
		result["postings"] = list(dict.fromkeys(ref for d in days for ref in d["postings"]))
	return _public_sales(result, include_source)
