"""Authoritative 3-tier ERP tax breakdown consumer & exact Decimal rounding conservation.

Implements the Kamra PMS side of the SAP S/4HANA + OPERA Cloud 1:1 Night Audit
``PMS sales by type`` and Daily Tax Summary contract (ADR-0056 / ADR-0058):

- On standalone sites (``not erp_bridge.is_bridge_active()``), Kamra keeps its native
  ``Folio Charge.gst_amount`` calculations untouched.
- On ERP-bridged sites (``KMR-TAX-001`` / ``HSP-TAX-001``), Kamra never computes or
  guesses ERP Tax Rules locally; it queries ``hospitality_kamra.audit_tax_breakdown``
  in bounded chunks (<= 500) memoized per request across Day / MTD / YTD.
- Fail-closed (ADR-0058): if the bridge is unavailable, raises, or leaves any charge
  unresolved, affected lines and buckets emit ``tax_status = "unresolved"`` with
  ``net = None`` and ``vat = None`` (never silent ``VAT = 0`` or Gross-as-Net).
- Exact ``Decimal`` (``ROUND_HALF_UP``) with Hamilton largest-remainder apportionment
  conserves ``net + vat + levy == gross`` to the currency minor unit on every resolved
  line, bucket row, and totals footer for both inclusive and exclusive tax properties.
"""

from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

try:
	import frappe
	from frappe import _
except ImportError:  # pragma: no cover - siteless unit tests
	frappe = None

	def _(msg: str) -> str:
		return msg

from kamra import erp_bridge

BRIDGE_METHOD = "hospitality_kamra.audit_tax_breakdown"
CHUNK_SIZE = 500
MAX_FOLIO_DRILLDOWN_ROWS = 200
_ZERO = Decimal("0")
_HUNDRED = Decimal("100")


def _dec(value, default: Decimal | None = _ZERO) -> Decimal | None:
	if value is None or value == "":
		return default
	try:
		d = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError):
		return default
	return d if d.is_finite() else default


def _quantize(value: Decimal, places: int) -> Decimal:
	quantum = Decimal(1).scaleb(-max(0, int(places)))
	return value.quantize(quantum, rounding=ROUND_HALF_UP)


def _to_float(value: Decimal | None, places: int) -> float | None:
	if value is None:
		return None
	q = _quantize(value, places)
	# Normalize -0.0 to 0.0 for clean JSON serialization.
	return 0.0 if q == _ZERO else float(q)


def _hamilton_apportion(
	exact_values: list[Decimal],
	target_total: Decimal,
	places: int,
	tie_keys: list[str],
) -> list[Decimal]:
	"""Quantize exact_values so their sum equals target_total via Hamilton largest-remainder."""
	if not exact_values:
		return []
	quantum = Decimal(1).scaleb(-max(0, int(places)))
	rounded = [x.quantize(quantum, rounding=ROUND_HALF_UP) for x in exact_values]
	target = target_total.quantize(quantum, rounding=ROUND_HALF_UP)
	delta = target - sum(rounded, _ZERO)
	units = int((delta / quantum).to_integral_value(rounding=ROUND_HALF_UP))
	if units == 0:
		return rounded

	n = len(rounded)
	step = quantum if units > 0 else -quantum
	remainders = [exact_values[i] - rounded[i] for i in range(n)]
	if units > 0:
		order = sorted(range(n), key=lambda i: (-remainders[i], tie_keys[i]))
	else:
		order = sorted(range(n), key=lambda i: (remainders[i], tie_keys[i]))
	for k in range(abs(units)):
		rounded[order[k % n]] += step
	return rounded


def _unresolved_entry(folio: str | None = None, message: str | None = None, code: str = "KMR-NA-TAX-001") -> dict:
	return {
		"folio": folio,
		"customer": None,
		"tax_status": "unresolved",
		"source": "bridge_unavailable",
		"erp_document_type": None,
		"erp_document": None,
		"subsequent_invoice": None,
		"tax_template": None,
		"tax_label": None,
		"item_code": None,
		"item_tax_template": None,
		"inclusive": None,
		"effective_rate": None,
		"is_levy_conduit": 0,
		"posted_net": None,
		"posted_vat": None,
		"posted_gross": None,
		"tax_accounts": [],
		"error_code": code,
		"error_message": message or _("Authoritative tax breakdown service is unavailable or incomplete."),
	}


def _request_cache() -> dict:
	if frappe is None or not hasattr(frappe, "local"):
		return {}
	cache = getattr(frappe.local, "_kamra_audit_tax_cache", None)
	if not isinstance(cache, dict):
		cache = {}
		frappe.local._kamra_audit_tax_cache = cache
	return cache


def fetch_tax_breakdown(property: str, as_of_date: str, charge_names: list[str] | tuple[str, ...]) -> dict:
	"""Fetch authoritative per-charge tax breakdown in chunks of 500 with per-request memoization."""
	as_of = str(as_of_date)
	unique_names = list(dict.fromkeys(str(n) for n in charge_names if n))
	cache = _request_cache()
	key = (str(property), as_of)
	entry = cache.get(key)
	if entry is None:
		entry = {"meta": {}, "lines": {}}
		cache[key] = entry

	missing = [n for n in unique_names if n not in entry["lines"]]
	for idx in range(0, len(missing), CHUNK_SIZE):
		batch = missing[idx : idx + CHUNK_SIZE]
		try:
			resp = erp_bridge.bridge_call(
				BRIDGE_METHOD,
				property=property,
				as_of_date=as_of,
				charge_names=batch,
			)
		except Exception:
			resp = None

		if not isinstance(resp, dict) or not isinstance(resp.get("lines"), dict):
			for name in batch:
				entry["lines"][name] = _unresolved_entry()
			continue

		for meta_key in (
			"schema_version",
			"property",
			"company",
			"currency",
			"precision",
			"as_of_date",
			"rates_include_tax",
			"room_levy_taxable",
			"room_levy_label",
			"property_tax_summary",
		):
			if meta_key in resp and resp[meta_key] is not None:
				entry["meta"][meta_key] = resp[meta_key]

		resp_lines = resp["lines"]
		for name in batch:
			line_info = resp_lines.get(name)
			if isinstance(line_info, dict) and line_info.get("tax_status") in ("posted", "estimated", "unresolved"):
				entry["lines"][name] = line_info
			else:
				entry["lines"][name] = _unresolved_entry(
					message=_("Tax breakdown response omitted charge {0}.").format(name),
				)

	return {
		**entry["meta"],
		"property": entry["meta"].get("property") or property,
		"as_of_date": entry["meta"].get("as_of_date") or as_of,
		"lines": {n: entry["lines"][n] for n in unique_names if n in entry["lines"]},
	}


def _make_resolved(
	row: dict,
	info: dict,
	*,
	tax_status: str,
	net: Decimal | None,
	vat: Decimal | None,
	levy: Decimal,
	gross: Decimal,
	error_code: str | None = None,
	error_message: str | None = None,
) -> dict:
	return {
		"name": str(row["name"]),
		"folio": row.get("folio") or info.get("folio") or "",
		"room": row.get("room") or "",
		"guest_name": row.get("guest_name") or "",
		"customer": info.get("customer") or "",
		"posting_date": str(row.get("posting_date") or ""),
		"charge_type": row.get("charge_type") or "",
		"type": row.get("type") or "incidental",
		"is_allowance": int(row.get("is_allowance") or 0),
		"is_rate_adjustment": int(row.get("is_rate_adjustment") or 0),
		"tax_status": tax_status,
		"source": info.get("source") or "",
		"erp_document_type": info.get("erp_document_type"),
		"erp_document": info.get("erp_document"),
		"subsequent_invoice": info.get("subsequent_invoice"),
		"tax_template": info.get("tax_template"),
		"tax_label": info.get("tax_label"),
		"effective_rate": info.get("effective_rate"),
		"is_levy_conduit": int(info.get("is_levy_conduit") or 0),
		"net": net,
		"vat": vat,
		"levy": levy,
		"gross": gross,
		"error_code": error_code if error_code is not None else info.get("error_code"),
		"error_message": error_message if error_message is not None else info.get("error_message"),
	}


def _find_same_day_void_pairs(raw_rows: list[dict]) -> dict[str, str]:
	"""Map void_charge_name -> original_charge_name for direct 1-hop same-day void pairs."""
	by_name = {str(r["name"]): r for r in raw_rows}
	paired_originals: set[str] = set()
	void_to_orig: dict[str, str] = {}
	for row in raw_rows:
		name = str(row["name"])
		ref = row.get("reversal_of") or row.get("corrects_row")
		if not ref:
			continue
		ref = str(ref)
		if ref == name or ref in void_to_orig or name in paired_originals:
			continue
		orig = by_name.get(ref)
		if orig is None or ref in paired_originals:
			continue
		# Only pair direct 1-hop voids of non-reversal originals (prevents chains and mutual cycles).
		if orig.get("reversal_of") or orig.get("corrects_row"):
			continue
		orig_date = str(row.get("orig_posting_date") or orig.get("posting_date") or "")
		if orig_date != str(row.get("posting_date") or ""):
			continue
		if row.get("type") != orig.get("type"):
			continue
		amt = _dec(row.get("amount"), None)
		orig_amt = _dec(orig.get("amount"), None)
		if amt is None or orig_amt is None or amt != -orig_amt:
			continue
		paired_originals.add(ref)
		void_to_orig[name] = ref
	return void_to_orig


def resolve_charge_lines(
	raw_rows: list[dict],
	breakdown: dict,
	places: int,
	*,
	room_levy_taxable: int | None = None,
) -> list[dict]:
	"""Resolve every operational charge line with exact Decimal conservation (net + vat + levy == gross)."""
	lines_map = breakdown.get("lines") or {}
	levy_taxable = (
		int(room_levy_taxable)
		if room_levy_taxable is not None
		else int(breakdown.get("room_levy_taxable") or 0)
	)
	default_inclusive = int(breakdown.get("rates_include_tax") if breakdown.get("rates_include_tax") is not None else 1)

	void_to_orig = _find_same_day_void_pairs(raw_rows)
	results: dict[str, dict] = {}
	tier1a_groups: dict[tuple[str, int], list[tuple[dict, dict]]] = defaultdict(list)
	tier2_groups: dict[tuple[str, Decimal, int], list[tuple[dict, dict]]] = defaultdict(list)

	for row in raw_rows:
		name = str(row["name"])
		if name in void_to_orig:
			# Deferred until original line is resolved so void cancels to exact 0.
			continue
		info = lines_map.get(name)
		amt = _dec(row.get("amount"), _ZERO)
		assert amt is not None
		if not isinstance(info, dict) or info.get("tax_status") not in ("posted", "estimated"):
			err_info = info if isinstance(info, dict) else _unresolved_entry(row.get("folio"))
			results[name] = _make_resolved(
				row,
				err_info,
				tax_status="unresolved",
				net=None,
				vat=None,
				levy=_ZERO,
				gross=_quantize(amt, places),
				error_code=err_info.get("error_code") or "KMR-NA-TAX-001",
				error_message=err_info.get("error_message") or _("Tax breakdown could not be determined."),
			)
			continue

		status = info["tax_status"]
		source = info.get("source") or ""
		is_conduit = int(info.get("is_levy_conduit") or 0) or (
			row.get("charge_type") == "Room Levy" and not levy_taxable
		)

		if is_conduit:
			levy_amt = _quantize(amt, places)
			results[name] = _make_resolved(
				row,
				info,
				tax_status=status,
				net=_ZERO,
				vat=_ZERO,
				levy=levy_amt,
				gross=levy_amt,
			)
			continue

		if status == "posted" and source == "sales_invoice" and info.get("erp_document"):
			inc_flag = int(info["inclusive"]) if info.get("inclusive") is not None else default_inclusive
			tier1a_groups[(str(info["erp_document"]), inc_flag)].append((row, info))
			continue

		if status == "posted":
			p_net = _dec(info.get("posted_net"), None)
			p_vat = _dec(info.get("posted_vat"), None)
			if p_net is None or p_vat is None:
				results[name] = _make_resolved(
					row,
					info,
					tax_status="unresolved",
					net=None,
					vat=None,
					levy=_ZERO,
					gross=_quantize(amt, places),
					error_code="KMR-NA-TAX-001",
					error_message=_("Posted tax breakdown missing net or VAT amount."),
				)
				continue
			q_net = _quantize(p_net, places)
			q_vat = _quantize(p_vat, places)
			if row.get("charge_type") == "Room Levy" and levy_taxable:
				results[name] = _make_resolved(
					row, info, tax_status="posted", net=_ZERO, vat=q_vat, levy=q_net, gross=q_net + q_vat
				)
			else:
				results[name] = _make_resolved(
					row, info, tax_status="posted", net=q_net, vat=q_vat, levy=_ZERO, gross=q_net + q_vat
				)
			continue

		# Tier 2: ERP Tax Rule + Item Tax Template
		eff_rate = _dec(info.get("effective_rate"), None)
		if eff_rate is None or eff_rate < _ZERO:
			results[name] = _make_resolved(
				row,
				info,
				tax_status="unresolved",
				net=None,
				vat=None,
				levy=_ZERO,
				gross=_quantize(amt, places),
				error_code=info.get("error_code") or "KMR-NA-TAX-001",
				error_message=info.get("error_message") or _("Invalid effective tax rate."),
			)
			continue
		inc_flag = int(info["inclusive"]) if info.get("inclusive") is not None else default_inclusive
		folio_key = str(row.get("folio") or info.get("folio") or "")
		tier2_groups[(folio_key, eff_rate, inc_flag)].append((row, info))

	# Resolve Tier 1a Sales Invoice groups with Hamilton conservation.
	# Fail closed across the entire Sales Invoice if any line is incomplete or non-finite.
	for (_inv_name, inc_flag), items in tier1a_groups.items():
		valid: list[tuple[dict, dict, Decimal, Decimal, Decimal]] = []
		invoice_invalid = False
		for row, info in items:
			p_net = _dec(info.get("posted_net"), None)
			p_vat = _dec(info.get("posted_vat"), None)
			raw_gross = info.get("posted_gross")
			if raw_gross is not None and raw_gross != "":
				p_gross = _dec(raw_gross, None)
				if p_gross is None:
					invoice_invalid = True
					break
			else:
				p_gross = None
			if p_net is None or p_vat is None:
				invoice_invalid = True
				break
			gross_val = p_gross if p_gross is not None else (p_net + p_vat)
			valid.append((row, info, p_net, p_vat, gross_val))

		if invoice_invalid or not valid:
			for row, info in items:
				amt = _dec(row.get("amount"), _ZERO)
				assert amt is not None
				results[str(row["name"])] = _make_resolved(
					row,
					info,
					tax_status="unresolved",
					net=None,
					vat=None,
					levy=_ZERO,
					gross=_quantize(amt, places),
					error_code="KMR-NA-TAX-001",
					error_message=_("Posted invoice line missing or invalid net, VAT, or gross amount."),
				)
			continue
		vat_target = _quantize(sum((v[3] for v in valid), _ZERO), places)
		tie_keys = [str(v[0]["name"]) for v in valid]
		vat_parts = _hamilton_apportion([v[3] for v in valid], vat_target, places, tie_keys)
		for (row, info, p_net, _p_vat, p_gross), q_vat in zip(valid, vat_parts, strict=True):
			if inc_flag:
				q_gross = _quantize(p_gross, places)
				q_base = q_gross - q_vat
			else:
				q_base = _quantize(p_net, places)
				q_gross = q_base + q_vat
			if row.get("charge_type") == "Room Levy" and levy_taxable:
				results[str(row["name"])] = _make_resolved(
					row, info, tax_status="posted", net=_ZERO, vat=q_vat, levy=q_base, gross=q_gross
				)
			else:
				results[str(row["name"])] = _make_resolved(
					row, info, tax_status="posted", net=q_base, vat=q_vat, levy=_ZERO, gross=q_gross
				)

	# Resolve Tier 2 open folio groups per (folio, effective_rate, inclusive) with Hamilton conservation
	for (_folio_key, rate, inc_flag), items in tier2_groups.items():
		tie_keys = [str(r["name"]) for r, _ in items]
		if inc_flag:
			grosses = [_quantize(_dec(r.get("amount"), _ZERO) or _ZERO, places) for r, _ in items]
			g_grp = sum(grosses, _ZERO)
			divisor = _HUNDRED + rate
			n_exacts = [g * _HUNDRED / divisor for g in grosses]
			n_grp = _quantize(g_grp * _HUNDRED / divisor, places)
			n_parts = _hamilton_apportion(n_exacts, n_grp, places, tie_keys)
			for (row, info), q_gross, q_base in zip(items, grosses, n_parts, strict=True):
				q_vat = q_gross - q_base
				if row.get("charge_type") == "Room Levy" and levy_taxable:
					results[str(row["name"])] = _make_resolved(
						row, info, tax_status="estimated", net=_ZERO, vat=q_vat, levy=q_base, gross=q_gross
					)
				else:
					results[str(row["name"])] = _make_resolved(
						row, info, tax_status="estimated", net=q_base, vat=q_vat, levy=_ZERO, gross=q_gross
					)
		else:
			bases = [_quantize(_dec(r.get("amount"), _ZERO) or _ZERO, places) for r, _ in items]
			n_grp = sum(bases, _ZERO)
			v_exacts = [b * rate / _HUNDRED for b in bases]
			v_grp = _quantize(n_grp * rate / _HUNDRED, places)
			v_parts = _hamilton_apportion(v_exacts, v_grp, places, tie_keys)
			for (row, info), q_base, q_vat in zip(items, bases, v_parts, strict=True):
				q_gross = q_base + q_vat
				if row.get("charge_type") == "Room Levy" and levy_taxable:
					results[str(row["name"])] = _make_resolved(
						row, info, tax_status="estimated", net=_ZERO, vat=q_vat, levy=q_base, gross=q_gross
					)
				else:
					results[str(row["name"])] = _make_resolved(
						row, info, tax_status="estimated", net=q_base, vat=q_vat, levy=_ZERO, gross=q_gross
					)

	# Resolve deferred same-day void pairs as exact negation of original
	for row in raw_rows:
		name = str(row["name"])
		if name not in void_to_orig:
			continue
		orig_res = results[void_to_orig[name]]
		info = lines_map.get(name) if isinstance(lines_map.get(name), dict) else {}
		if orig_res["tax_status"] == "unresolved":
			amt = _dec(row.get("amount"), _ZERO) or _ZERO
			results[name] = _make_resolved(
				row,
				info,
				tax_status="unresolved",
				net=None,
				vat=None,
				levy=_ZERO,
				gross=_quantize(amt, places),
				error_code=orig_res.get("error_code") or "KMR-NA-TAX-001",
				error_message=orig_res.get("error_message"),
			)
		else:
			results[name] = _make_resolved(
				row,
				info if info else orig_res,
				tax_status=orig_res["tax_status"],
				net=-orig_res["net"],
				vat=-orig_res["vat"],
				levy=-orig_res["levy"],
				gross=-orig_res["gross"],
			)

	return [results[str(r["name"])] for r in raw_rows]


def _build_disclosure(breakdown: dict, overall_status: str) -> str:
	if overall_status not in ("estimated", "mixed"):
		return ""
	summary = breakdown.get("property_tax_summary") or {}
	rate = summary.get("rate")
	inclusive = summary.get("inclusive")
	if inclusive is None:
		inclusive = breakdown.get("rates_include_tax")
	if rate is None:
		return ""
	try:
		rate_str = f"{float(rate):g}"
	except (TypeError, ValueError):
		return ""
	if int(inclusive or 0):
		return _(
			"Rates include estimated VAT ({0}%). Final tax breakdown is issued on the accounting tax invoice at settlement."
		).format(rate_str)
	return _("Estimated VAT ({0}%) is calculated on the accounting tax invoice at settlement.").format(rate_str)


def aggregate_pms_sales_by_type(
	resolved_lines: list[dict],
	closed_credit_notes: list[dict],
	places: int,
	*,
	breakdown: dict | None = None,
	include_folios: bool = False,
) -> tuple[list[dict], dict]:
	"""Aggregate resolved lines + closed-bill credit notes into pms_sales_by_type rows and tax_determination."""
	bd = breakdown or {}
	buckets: dict[str, list[dict]] = defaultdict(list)
	for line in resolved_lines:
		buckets[line["type"]].append(line)

	# Closed-bill credit notes / ERP rebills are Tier 1 posted ERP facts.
	cn_lines: list[dict] = []
	for cn in closed_credit_notes or ():
		cn_net = _quantize(_dec(cn.get("net"), _ZERO) or _ZERO, places)
		cn_vat = _quantize(_dec(cn.get("vat"), _ZERO) or _ZERO, places)
		if cn_net == _ZERO and cn_vat == _ZERO:
			continue
		cn_lines.append({
			"name": str(cn.get("document") or ""),
			"folio": str(cn.get("folio") or ""),
			"room": "",
			"guest_name": "",
			"customer": "",
			"posting_date": str(cn.get("date") or ""),
			"charge_type": "Credit Note",
			"type": "credit_note",
			"is_allowance": 1,
			"is_rate_adjustment": 0,
			"tax_status": "posted",
			"source": "credit_note" if cn.get("source") == "kamra" else "sales_invoice",
			"erp_document_type": "Sales Invoice" if cn.get("source") == "erp" else "Credit Note",
			"erp_document": cn.get("document"),
			"tax_template": None,
			"effective_rate": None,
			"net": cn_net,
			"vat": cn_vat,
			"levy": _ZERO,
			"gross": cn_net + cn_vat,
			"error_code": None,
			"error_message": None,
		})
	if cn_lines:
		buckets["credit_note"].extend(cn_lines)

	rows: list[dict] = []
	total_posted_gross = _ZERO
	total_estimated_gross = _ZERO
	total_unresolved_gross = _ZERO
	total_unresolved_count = 0
	all_error_codes: list[str] = []
	seen_statuses: set[str] = set()

	for sales_type in sorted(buckets):
		items = buckets[sales_type]
		posted_net = posted_vat = estimated_net = estimated_vat = _ZERO
		levy_total = gross_total = _ZERO
		discount_total = adjustment_total = _ZERO
		unres_count = 0
		unres_gross = _ZERO
		has_allowance_unres = False
		has_adj_unres = False
		bucket_statuses: set[str] = set()

		for item in items:
			st = item["tax_status"]
			bucket_statuses.add(st)
			seen_statuses.add(st)
			gross_total += item["gross"]
			levy_total += item["levy"]
			if st == "unresolved":
				unres_count += 1
				unres_gross += item["gross"]
				total_unresolved_count += 1
				total_unresolved_gross += item["gross"]
				if item.get("is_allowance"):
					has_allowance_unres = True
				if item.get("is_rate_adjustment"):
					has_adj_unres = True
				code = item.get("error_code")
				if code and code not in all_error_codes:
					all_error_codes.append(code)
			else:
				if st == "posted":
					posted_net += item["net"]
					posted_vat += item["vat"]
					total_posted_gross += item["gross"]
				else:
					estimated_net += item["net"]
					estimated_vat += item["vat"]
					total_estimated_gross += item["gross"]
				if item.get("is_allowance"):
					discount_total += item["net"]
				if item.get("is_rate_adjustment"):
					adjustment_total += item["net"]

		if unres_count > 0:
			row_status = "unresolved"
			row_net: Decimal | None = None
			row_vat: Decimal | None = None
			row_discount: Decimal | None = None if has_allowance_unres else discount_total
			row_adjustment: Decimal | None = None if has_adj_unres else adjustment_total
		else:
			if bucket_statuses == {"posted"}:
				row_status = "posted"
			elif bucket_statuses == {"estimated"}:
				row_status = "estimated"
			else:
				row_status = "mixed"
			row_net = posted_net + estimated_net
			row_vat = posted_vat + estimated_vat
			row_discount = discount_total
			row_adjustment = adjustment_total

		row_ctor = getattr(frappe, "_dict", dict)
		row = row_ctor({
			"type": sales_type,
			"tax_status": row_status,
			"net": _to_float(row_net, places),
			"vat": _to_float(row_vat, places),
			"levy": _to_float(levy_total, places),
			"discount": _to_float(row_discount, places),
			"adjustment": _to_float(row_adjustment, places),
			"gross": _to_float(gross_total, places),
			"posted_net": _to_float(posted_net, places),
			"posted_vat": _to_float(posted_vat, places),
			"estimated_net": _to_float(estimated_net, places),
			"estimated_vat": _to_float(estimated_vat, places),
			"unresolved_count": unres_count,
			"unresolved_gross": _to_float(unres_gross, places),
		})
		if include_folios:
			folios, total_folios = _folio_drilldown(items, places)
			row["folios"] = folios
			if total_folios > len(folios):
				row["folios_truncated"] = True
				row["folios_total_count"] = total_folios
		rows.append(row)

	if total_unresolved_count > 0:
		overall_status = "unresolved"
	elif not seen_statuses:
		overall_status = "no_activity"
	elif seen_statuses == {"posted"}:
		overall_status = "posted"
	elif seen_statuses == {"estimated"}:
		overall_status = "estimated"
	else:
		overall_status = "mixed"

	summary = bd.get("property_tax_summary") or {}
	inc = summary.get("inclusive")
	if inc is None:
		inc = bd.get("rates_include_tax")
	mode = "bridge_inclusive" if int(inc or 0) else "bridge_exclusive"
	meta = {
		"version": 2,
		"as_of_date": bd.get("as_of_date"),
		"status": overall_status,
		"mode": mode,
		"property_template": summary.get("template"),
		"property_tax_label": summary.get("label"),
		"property_tax_rate": summary.get("rate"),
		"inclusive": int(inc or 0),
		"room_levy_taxable": int(bd.get("room_levy_taxable") or 0),
		"room_levy_label": bd.get("room_levy_label") or _("Room levy"),
		"posted_gross": _to_float(total_posted_gross, places),
		"estimated_gross": _to_float(total_estimated_gross, places),
		"unresolved_gross": _to_float(total_unresolved_gross, places),
		"unresolved_count": total_unresolved_count,
		"error_codes": all_error_codes,
		"disclosure_text": _build_disclosure(bd, overall_status),
	}
	return rows, meta


def _folio_drilldown(
	items: list[dict], places: int, *, max_folios: int = MAX_FOLIO_DRILLDOWN_ROWS
) -> tuple[list[dict], int]:
	"""Group charge lines into bounded folio drill-down rows for interactive Day audit inspection."""
	grouped: dict[tuple, list[dict]] = defaultdict(list)
	for item in items:
		key = (
			item.get("folio") or "",
			item.get("tax_status") or "",
			item.get("erp_document_type") or "",
			item.get("erp_document") or "",
			item.get("tax_template") or "",
			item.get("error_code") or "",
		)
		grouped[key].append(item)

	sorted_keys = sorted(grouped)
	total_count = len(sorted_keys)
	out: list[dict] = []
	for key in sorted_keys[:max(0, int(max_folios))]:
		group = grouped[key]
		first = group[0]
		is_unres = first["tax_status"] == "unresolved"
		rate_set: set[float] = set()
		for i in group:
			if i.get("is_levy_conduit"):
				continue
			parsed_rate = _dec(i.get("effective_rate"), None)
			if parsed_rate is not None:
				rate_set.add(float(parsed_rate))
		rates = sorted(rate_set)
		net_sum = None if is_unres else sum((i["net"] for i in group), _ZERO)
		vat_sum = None if is_unres else sum((i["vat"] for i in group), _ZERO)
		levy_sum = sum((i["levy"] for i in group), _ZERO)
		gross_sum = sum((i["gross"] for i in group), _ZERO)
		sources = [i["source"] for i in group if i.get("source") and i["source"] != "levy_conduit"]
		out.append({
			"folio": first.get("folio") or "",
			"room": first.get("room") or "",
			"guest_name": first.get("guest_name") or "",
			"customer": first.get("customer") or "",
			"tax_status": first["tax_status"],
			"source": sources[0] if sources else (first.get("source") or ""),
			"erp_document_type": first.get("erp_document_type"),
			"erp_document": first.get("erp_document"),
			"tax_template": first.get("tax_template"),
			"effective_rates": rates,
			"net": _to_float(net_sum, places),
			"vat": _to_float(vat_sum, places),
			"levy": _to_float(levy_sum, places),
			"gross": _to_float(gross_sum, places),
			"error_code": first.get("error_code"),
			"error_message": first.get("error_message"),
		})
	return out, total_count
