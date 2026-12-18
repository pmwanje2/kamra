"""Commercial guest-facing package folio projection and bundle-atomic guards.

Decouples commercial guest billing output (Oracle OPERA Cloud Included-in-Rate /
SAP S/4HANA SD bundle pricing) from internal GL / USALI departmental revenue
allocation without mutating underlying Folio Charge or Folio Ledger rows.
"""

from __future__ import annotations

from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

DISPLAY_MODES = ("Inclusive", "Separate Add-on")


def _dec(val: Any) -> Decimal:
	if val is None or val == "":
		return Decimal(0)
	return Decimal(str(val))


def _quantize(value: Any, unit: Decimal) -> Decimal:
	return _dec(value).quantize(unit, rounding=ROUND_HALF_UP)


def _row_name(row: Any) -> str:
	if isinstance(row, dict):
		return str(row.get("row") or row.get("name") or "")
	return str(getattr(row, "name", None) or getattr(row, "row", None) or "")


def _get(row: Any, field: str, default: Any = None) -> Any:
	if isinstance(row, dict):
		return row.get(field, default)
	getter = getattr(row, "get", None)
	if callable(getter):
		val = getter(field)
		return default if val is None else val
	val = getattr(row, field, default)
	return default if val is None else val


def parse_package_charge_key(key: Any) -> tuple[str, str, str] | None:
	"""Parse `pkg:<reservation>:<part_id>:<scope>` into a 3-tuple, else None.

	Explicitly ignores `pkgover:...` overage keys and unkeyed legacy charges.
	"""
	if not isinstance(key, str) or not key.startswith("pkg:"):
		return None
	parts = key.split(":")
	if len(parts) != 4 or not all(parts):
		return None
	return parts[1], parts[2], parts[3]


def _voided_row_names(rows: list[Any]) -> set[str]:
	voided: set[str] = set()
	for r in rows:
		rev_of = _get(r, "reversal_of")
		if rev_of:
			voided.add(str(rev_of))
			rname = _row_name(r)
			if rname:
				voided.add(rname)
	return voided


def _element_label(description: str, charge_type: str) -> str:
	text = (description or "").strip()
	if " · " in text:
		tail = text.rsplit(" · ", 1)[-1].strip()
		if tail:
			return tail
	return text or charge_type or "Package"


def _classify_pkg_row(
	row: Any,
	*,
	allowance_included: dict[str, int],
	element_included: dict[str, int],
) -> tuple[tuple[str, str] | None, bool, bool]:
	"""Return `(bundle_key, is_included, is_room)` for a charge row."""
	key = _get(row, "idempotency_key") or ""
	parsed = parse_package_charge_key(key)
	if not parsed:
		return None, False, False
	res_name, part_id, scope = parsed
	stay_date = str(_get(row, "stay_date") or _get(row, "posting_date") or ("" if scope == "stay" else scope))
	bkey = (res_name, stay_date)
	if part_id == "room":
		return bkey, True, True
	inc = allowance_included.get(key, element_included.get(part_id, 1))
	return bkey, bool(int(inc or 0)), False


def inclusive_bundle_groups(
	rows: list[Any],
	*,
	allowance_included: dict[str, int] | None = None,
	element_included: dict[str, int] | None = None,
	voided_names: set[str] | None = None,
) -> dict[tuple[str, str], list[Any]]:
	"""Group live inclusive package nights that contain BOTH a room row and >=1 included child row."""
	allow_map = allowance_included or {}
	el_map = element_included or {}
	voided = voided_names if voided_names is not None else _voided_row_names(rows)

	candidates: dict[tuple[str, str], list[tuple[Any, bool]]] = OrderedDict()
	for r in rows:
		rname = _row_name(r)
		if _get(r, "reversal_of") or (rname and rname in voided):
			continue
		bkey, is_included, is_room = _classify_pkg_row(
			r, allowance_included=allow_map, element_included=el_map,
		)
		if bkey and is_included:
			candidates.setdefault(bkey, []).append((r, is_room))

	bundles: dict[tuple[str, str], list[Any]] = OrderedDict()
	for bkey, entries in candidates.items():
		has_room = any(is_room for _, is_room in entries)
		has_child = any(not is_room for _, is_room in entries)
		if has_room and has_child:
			# Stable order: Room rows first, then included elements in posting order
			ordered = [r for r, is_room in entries if is_room] + [r for r, is_room in entries if not is_room]
			bundles[bkey] = ordered
	return bundles


def inclusive_bundle_sibling_rows(
	charges: list[Any],
	row_names: list[str] | set[str],
	*,
	allowance_included: dict[str, int] | None = None,
	element_included: dict[str, int] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
	"""Return `(missing_siblings, bundles_by_selected_row)` for bundle-atomic move/void checks."""
	selected = {str(n) for n in row_names if n}
	if not selected:
		return [], {}
	bundles = inclusive_bundle_groups(
		charges, allowance_included=allowance_included, element_included=element_included,
	)
	member_to_bundle: dict[str, list[str]] = {}
	for members in bundles.values():
		names = [_row_name(m) for m in members if _row_name(m)]
		for mname in names:
			member_to_bundle[mname] = names

	missing: list[str] = []
	missing_seen: set[str] = set()
	touched: dict[str, list[str]] = {}
	for sname in row_names:
		key = str(sname)
		if key in member_to_bundle:
			brows = member_to_bundle[key]
			touched[key] = brows
			for sib in brows:
				if sib not in selected and sib not in missing_seen:
					missing_seen.add(sib)
					missing.append(sib)
	return missing, touched


def _normalize_line(row: Any, unit: Decimal) -> dict[str, Any]:
	rname = _row_name(row)
	amt = _quantize(_get(row, "amount", 0), unit)
	gst = _quantize(_get(row, "gst_amount", 0), unit)
	raw_total = _get(row, "total")
	tot = _quantize(raw_total if raw_total is not None else (amt + gst), unit)
	raw_rate = _get(row, "rate")
	rate_val = _quantize(raw_rate if raw_rate is not None else amt, unit)
	gst_rate = float(_get(row, "gst_rate", 0) or 0)
	out = {
		"row": rname,
		"name": rname,
		"posting_date": str(_get(row, "posting_date") or ""),
		"stay_date": str(_get(row, "stay_date") or _get(row, "posting_date") or ""),
		"charge_type": _get(row, "charge_type") or "",
		"transaction_code": _get(row, "transaction_code"),
		"gl_code": _get(row, "gl_code"),
		"service_code": _get(row, "service_code"),
		"description": _get(row, "description") or "",
		"qty": float(_get(row, "qty", 1) or 1),
		"rate": float(rate_val),
		"amount": float(amt),
		"gst_rate": gst_rate,
		"gst_rates": [gst_rate],
		"gst_amount": float(gst),
		"total": float(tot),
		"idempotency_key": _get(row, "idempotency_key") or "",
		"reversal_of": _get(row, "reversal_of"),
		"void_reason": _get(row, "void_reason"),
		"split_of": _get(row, "split_of"),
		"reservation": _get(row, "reservation"),
		"is_alcohol": _get(row, "is_alcohol"),
		"auto_posted": _get(row, "auto_posted"),
		"source_ref": _get(row, "source_ref"),
		"is_outlet_transfer": bool(_get(row, "is_outlet_transfer") or _get(row, "source_ref")),
		"allowance_serial": _get(row, "allowance_serial"),
		"projected": bool(_get(row, "projected", False)),
	}
	return out


def build_commercial_folio_projection(
	raw_lines: list[Any],
	*,
	display_mode: str = "Inclusive",
	allowance_included: dict[str, int] | None = None,
	element_included: dict[str, int] | None = None,
	package_names: dict[tuple[str, str], str] | None = None,
	unit: Decimal = Decimal("0.01"),
	include_voided: bool = False,
	target_charges: Decimal | None = None,
	target_tax: Decimal | None = None,
) -> dict[str, Any]:
	"""Build commercial guest-facing lines & summary without altering GL/tax truth."""
	mode = display_mode if display_mode in DISPLAY_MODES else "Inclusive"
	allow_map = allowance_included or {}
	el_map = element_included or {}
	pkg_name_map = package_names or {}
	voided = _voided_row_names(raw_lines)

	bundles = inclusive_bundle_groups(
		raw_lines,
		allowance_included=allow_map,
		element_included=el_map,
		voided_names=voided,
	)
	has_inclusive_packages = bool(bundles)

	# Precompute bundle metadata keyed by member row identity
	row_to_bkey: dict[str, tuple[str, str]] = {}
	bkey_to_row_names: dict[tuple[str, str], list[str]] = {}
	row_is_child: set[str] = set()
	for bkey, members in bundles.items():
		brows = [_row_name(m) for m in members]
		bkey_to_row_names[bkey] = brows
		for idx, m in enumerate(members):
			mname = _row_name(m)
			row_to_bkey[mname] = bkey
			_, _, is_room = _classify_pkg_row(m, allowance_included=allow_map, element_included=el_map)
			if not is_room and idx > 0:
				row_is_child.add(mname)

	# Also index rows without unique names (e.g. projected lines without DB `name`) by object id
	obj_to_bkey: dict[int, tuple[str, str]] = {}
	obj_is_child: set[int] = set()
	for bkey, members in bundles.items():
		for m in members:
			obj_to_bkey[id(m)] = bkey
			_, _, is_room = _classify_pkg_row(m, allowance_included=allow_map, element_included=el_map)
			if not is_room:
				obj_is_child.add(id(m))

	commercial_lines: list[dict[str, Any]] = []
	emitted_bundles: set[tuple[str, str]] = set()

	for raw in raw_lines:
		rname = _row_name(raw)
		is_voided_row = bool(_get(raw, "reversal_of")) or (bool(rname) and rname in voided)
		if is_voided_row and not include_voided:
			continue

		bkey = None if is_voided_row else (row_to_bkey.get(rname) if rname else obj_to_bkey.get(id(raw)))

		if mode == "Inclusive" and bkey is not None:
			if bkey in emitted_bundles:
				continue
			emitted_bundles.add(bkey)
			members = bundles[bkey]
			norm_members = [_normalize_line(m, unit) for m in members]
			room_norm = norm_members[0]
			child_norms = norm_members[1:]

			amt_sum = sum((_dec(m["amount"]) for m in norm_members), Decimal(0))
			gst_sum = sum((_dec(m["gst_amount"]) for m in norm_members), Decimal(0))
			tot_sum = sum((_dec(m["total"]) for m in norm_members), Decimal(0))
			amt_q = float(_quantize(amt_sum, unit))
			gst_q = float(_quantize(gst_sum, unit))
			tot_q = float(_quantize(tot_sum, unit))

			distinct_rates = sorted({float(m["gst_rate"]) for m in norm_members})
			single_rate = distinct_rates[0] if len(distinct_rates) == 1 else None

			included_elements: list[str] = []
			for cm in child_norms:
				label = _element_label(cm["description"], cm["charge_type"])
				if label not in included_elements:
					included_elements.append(label)

			fallback_pkg = pkg_name_map.get(bkey) or "Package"
			desc = room_norm["description"] or f"Package Stay — {fallback_pkg} ({bkey[1]})"
			bundle_key = f"bundle:{bkey[0]}:{bkey[1]}"
			bundle_rows = [m["row"] for m in norm_members if m["row"]]

			commercial_lines.append({
				**room_norm,
				"description": desc,
				"qty": 1.0,
				"rate": amt_q,
				"amount": amt_q,
				"gst_rate": single_rate,
				"gst_rates": distinct_rates,
				"gst_amount": gst_q,
				"total": tot_q,
				"bundled": True,
				"bundle_key": bundle_key,
				"bundle_rows": bundle_rows,
				"package_included_child": False,
				"included_elements": included_elements,
				"breakdown": norm_members,
			})
		else:
			norm = _normalize_line(raw, unit)
			bundle_key = f"bundle:{bkey[0]}:{bkey[1]}" if bkey else None
			bundle_rows = bkey_to_row_names[bkey] if bkey else ([norm["row"]] if norm["row"] else [])
			is_child = (rname in row_is_child) if rname else (id(raw) in obj_is_child)
			commercial_lines.append({
				**norm,
				"bundled": False,
				"bundle_key": bundle_key,
				"bundle_rows": bundle_rows,
				"package_included_child": bool(bkey and is_child),
				"included_elements": [],
				"breakdown": [],
			})

	# Commercial summary by head (matching folio_invoice's by_head contract)
	by_head: dict[str, dict[str, Any]] = {}
	for ln in commercial_lines:
		rname = ln.get("row") or ""
		if ln.get("reversal_of") or (rname and rname in voided):
			continue
		ct = ln.get("charge_type") or "Other"
		head_name = "Discount" if ct == "Allowance" else ct
		slot = by_head.setdefault(
			head_name,
			{
				"head": head_name,
				"amount": Decimal(0),
				"tax": Decimal(0),
				"total": Decimal(0),
				"lines": 0,
				"service_code": ln.get("service_code"),
			},
		)
		slot["amount"] += _dec(ln["amount"])
		slot["tax"] += _dec(ln["gst_amount"])
		slot["total"] += _dec(ln["total"])
		slot["lines"] += 1

	for slot in by_head.values():
		slot["amount"] = _quantize(slot["amount"], unit)
		slot["tax"] = Decimal(0) if abs(slot["tax"]) <= Decimal("1e-9") else _quantize(slot["tax"], unit)

	if by_head and target_charges is not None:
		target_c = _quantize(_dec(target_charges), unit)
		amt_residual = target_c - sum((s["amount"] for s in by_head.values()), Decimal(0))
		if amt_residual:
			taxed_slots = [s for s in by_head.values() if abs(s["tax"]) > Decimal("1e-9")]
			amt_pool = taxed_slots or list(by_head.values())
			dom_amt = max(amt_pool, key=lambda h: (abs(h["amount"]), abs(h["tax"]), h["head"]))
			dom_amt["amount"] += amt_residual
	if by_head and target_tax is not None:
		target_t = _quantize(_dec(target_tax), unit)
		tax_residual = target_t - sum((s["tax"] for s in by_head.values()), Decimal(0))
		if tax_residual:
			taxed_slots = [s for s in by_head.values() if abs(s["tax"]) > Decimal("1e-9")]
			if taxed_slots:
				dom_tax = max(taxed_slots, key=lambda h: (abs(h["tax"]), abs(h["amount"]), h["head"]))
				dom_tax["tax"] += tax_residual

	summary_list = [
		{
			"head": slot["head"],
			"amount": float(slot["amount"]),
			"tax": float(slot["tax"]),
			"total": float(slot["amount"] + slot["tax"]),
			"lines": slot["lines"],
			"service_code": slot["service_code"],
		}
		for slot in by_head.values()
	]
	summary_list.sort(key=lambda h: -h["total"])

	return {
		"display_mode": mode,
		"has_inclusive_packages": has_inclusive_packages,
		"commercial_lines": commercial_lines,
		"commercial_summary_by_head": summary_list,
		"row_bundle_map": {
			rname: {
				"bundle_key": f"bundle:{bkey[0]}:{bkey[1]}",
				"bundle_rows": bkey_to_row_names[bkey],
				"package_included_child": rname in row_is_child,
			}
			for rname, bkey in row_to_bkey.items()
			if rname
		},
	}
