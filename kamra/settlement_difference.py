"""Property-governed clearing of open guest ledger differences.

Implements SAP 1:1 separation between realized FX differences (OBA1/KDF -> 9400)
and commercial payment differences (OBA3/OBA4/OBXL -> 9410), with separate gain
and loss tolerances, lowest-of customer/role/property ceilings, and ADR-0058
siteops.refusal/v2 fail-closed refusals.
"""
import json
from decimal import Decimal
from functools import cache

import frappe
from frappe import _

from kamra import folio as billing
from kamra.business_date import get_business_date
from kamra.ledger import _money, home_currency, record_charge_ledger
from kamra.pricing import rate_quantum, round_rate_amount
from kamra.settings import get_setting
from kamra.settlement_codes import SETTLEMENT_CHARGE_TYPES, is_settlement_charge

CODES = {"9400": "fx", "9410": "payment"}
RATE_QUANTUM = Decimal("0.000000001")
REFUSAL = "KMR-SET-001: No clearable settlement difference within this property's tolerance."
REFUSAL_BOTH = (
	"KMR-SET-004: Folio residual includes both an exchange difference (9400) and a payment difference (9410). "
	"Settle manually with Finance or clear the payment difference first."
)
_TIER_FLAT_KEYS = frozenset(("amount", "pct", "gain_amount", "gain_pct", "loss_amount", "loss_pct"))
_TIER_ALLOWED_KEYS = _TIER_FLAT_KEYS | frozenset(("gain", "loss"))


def _row_get(row, key, default=None):
	if hasattr(row, "get"):
		return row.get(key, default)
	return getattr(row, key, default)


def _utf16_len(text: str) -> int:
	return len(text.encode("utf-16-le")) // 2


def build_refusal(
	code: str,
	message: str,
	*,
	stage: str = "controller_validate",
	recoverable: bool = True,
	next_steps: list[dict] | None = None,
) -> dict:
	"""Construct an additive ADR-0058 siteops.refusal/v2 refusal payload."""
	payload = {
		"v": 2,
		"schema": "siteops.refusal/v2",
		"code": code,
		"message": message,
		"stage": stage,
		"recoverable": bool(recoverable),
	}
	if recoverable and next_steps:
		bounded = []
		for step in next_steps[:8]:
			if not isinstance(step, dict) or not step.get("tool"):
				bounded = []
				break
			args = step.get("args") if isinstance(step.get("args"), dict) else {}
			encoded = json.dumps(args, separators=(",", ":"))
			if len(encoded.encode("utf-8")) > 2048 or _utf16_len(encoded) > 2048:
				bounded = []
				break
			clean = {"tool": str(step["tool"]), "args": args}
			for field in ("label", "reason", "effect"):
				val = step.get(field)
				if val:
					clean[field] = str(val)[:140]
			bounded.append(clean)
		if bounded:
			payload["next"] = bounded
	return payload


def _attach_refusal(payload: dict | None) -> None:
	if not payload:
		return
	local = getattr(frappe, "local", None)
	resp = getattr(local, "response", None)
	if not isinstance(resp, dict):
		resp = getattr(frappe, "response", None)
	if isinstance(resp, dict):
		resp["refusal"] = payload


def _is_legacy_package_element(row, reservation) -> bool:
	"""True for auto-posted package element keys `pkg:<res>:<element>:<date|stay>` (not `:room:`)."""
	if not reservation:
		return False
	key = _row_get(row, "idempotency_key") or ""
	prefix = f"pkg:{reservation}:"
	if not key.startswith(prefix):
		return False
	tail = key[len(prefix):]
	if ":" not in tail:
		return False
	element, suffix = tail.rsplit(":", 1)
	return bool(element) and element != "room" and bool(suffix)


def _translation_rounding_bound(rate: Decimal, foreign_currency: str, home: str, n_lines: int) -> Decimal:
	"""Worst-case home residual from per-line home rounding plus foreign minor-unit rounding."""
	return (
		Decimal("0.5") * rate * rate_quantum(currency=foreign_currency)
		+ Decimal(n_lines + 1) * Decimal("0.5") * rate_quantum(currency=home)
	)


def _active(doc):
	voided = billing.void_pairs(doc)
	return [c for c in doc.charges if c.name not in voided]


def _split_payees(doc, for_update):
	if doc.folio_type == "Group" and doc.group_booking:
		scope = billing._window_key(group_booking=doc.group_booking)
	elif doc.reservation:
		scope = billing._window_key(reservation=doc.reservation)
	else:
		return False
	fields = ["folio_type", "payee_type", "payee_company", "payee_agent", "guest", "bill_to_name"]
	if for_update:
		rows = frappe.db.get_values("Folio", filters=scope, fieldname=fields, order_by="name asc",
			as_dict=True, for_update=True)
	else:
		rows = frappe.get_all("Folio", filters=scope, fields=fields)
	return len({(r.payee_type or ("Company" if r.folio_type == "Company" else "Guest"),
		r.payee_company, r.payee_agent, r.guest, r.bill_to_name or "") for r in rows}) > 1


def _active_payments(doc, home):
	security = billing._security_deposit_row_ids(doc)
	payments = [row for idx, row in enumerate(doc.payments) if idx not in security]
	originals = {row.name: row for row in payments}
	reversed_rows = set()
	for row in payments:
		source = originals.get(row.refund_of)
		if (source and source.name not in reversed_rows and _money(row.amount) == -_money(source.amount)
				and (row.currency or home) == (source.currency or home)
				and abs(_money(row.fx_amount)) == abs(_money(source.fx_amount))):
			reversed_rows.update((source.name, row.name))
	return [row for row in payments if row.name not in reversed_rows]


def _parse_nonneg_decimal(raw, *, max_value: Decimal | None = None) -> Decimal | None:
	if isinstance(raw, bool) or raw is None or raw == "":
		return None
	try:
		val = Decimal(str(raw).strip())
	except Exception:
		return None
	if not val.is_finite() or val < 0:
		return None
	if max_value is not None and val > max_value:
		return None
	return val


def _parse_positive_decimal(raw) -> Decimal | None:
	val = _parse_nonneg_decimal(raw)
	return val if val is not None and val > 0 else None


def _is_unset_tier_config(raw) -> bool:
	return not isinstance(raw, bool) and raw in (None, "", 0)


def _canonical_tier_key(label: str) -> str:
	norm = label.strip().casefold()
	return "kamra agent" if norm == "ai assistant" else norm


def _normalize_tier_dict(label: str, raw: dict) -> dict | None:
	if not isinstance(raw, dict) or not raw:
		return None
	if any(k not in _TIER_ALLOWED_KEYS for k in raw):
		return None
	tier = {
		"label": label,
		"amount": None,
		"pct": None,
		"gain_amount": None,
		"gain_pct": None,
		"loss_amount": None,
		"loss_pct": None,
	}
	has_any = False
	for key in _TIER_FLAT_KEYS:
		if key in raw and raw[key] not in (None, ""):
			max_v = Decimal(100) if key.endswith("pct") else None
			val = _parse_nonneg_decimal(raw[key], max_value=max_v)
			if val is None:
				return None
			tier[key] = val
			has_any = True
	for side in ("gain", "loss"):
		if side in raw and raw[side] is not None:
			sub = raw[side]
			if not isinstance(sub, dict) or not sub or any(k not in ("amount", "pct") for k in sub):
				return None
			for sub_key in ("amount", "pct"):
				if sub_key in sub and sub[sub_key] not in (None, ""):
					max_v = Decimal(100) if sub_key == "pct" else None
					val = _parse_nonneg_decimal(sub[sub_key], max_value=max_v)
					if val is None:
						return None
					tier[f"{side}_{sub_key}"] = val
					has_any = True
	return tier if has_any else None


def _parse_tier_line_body(label: str, body: str) -> dict | None:
	tier = {
		"label": label,
		"amount": None,
		"pct": None,
		"gain_amount": None,
		"gain_pct": None,
		"loss_amount": None,
		"loss_pct": None,
	}
	parts = [p.strip() for p in body.split(",")]
	if not parts or any(not p for p in parts):
		return None
	has_any = False
	for token in parts:
		if "=" in token:
			k, _, v = token.partition("=")
			key = k.strip().casefold()
			val_str = v.strip()
			if not val_str:
				return None
			if key in ("gain", "loss"):
				sub_parts = [s.strip() for s in val_str.split("/")]
				if not sub_parts or len(sub_parts) > 2 or any(not s for s in sub_parts):
					return None
				for sp in sub_parts:
					if sp.endswith("%"):
						pct_val = _parse_nonneg_decimal(sp[:-1], max_value=Decimal(100))
						if pct_val is None:
							return None
						tier[f"{key}_pct"] = pct_val
					else:
						amt_val = _parse_nonneg_decimal(sp)
						if amt_val is None:
							return None
						tier[f"{key}_amount"] = amt_val
					has_any = True
			elif key in _TIER_FLAT_KEYS:
				is_pct = key.endswith("pct")
				cleaned = val_str[:-1].strip() if is_pct and val_str.endswith("%") else val_str
				parsed = _parse_nonneg_decimal(cleaned, max_value=Decimal(100) if is_pct else None)
				if parsed is None:
					return None
				tier[key] = parsed
				has_any = True
			else:
				return None
		elif token.endswith("%"):
			pct_val = _parse_nonneg_decimal(token[:-1], max_value=Decimal(100))
			if pct_val is None:
				return None
			tier["pct"] = pct_val
			has_any = True
		else:
			amt_val = _parse_nonneg_decimal(token)
			if amt_val is None:
				return None
			tier["amount"] = amt_val
			has_any = True
	return tier if has_any else None


def parse_tolerance_tiers(raw, *, strict: bool = False) -> dict[str, dict] | None:
	"""Parse OBA4 role or OBA3 customer/group tolerance tiers from text or JSON.

	Returns ``{}`` when unset/empty. On malformed/non-finite/negative input,
	raises ``ValueError`` when ``strict=True`` and returns ``None`` otherwise
	so callers fail closed to 0.
	"""
	def _fail(reason: str):
		if strict:
			raise ValueError(reason)
		return None

	if isinstance(raw, bool):
		return _fail("boolean is not a valid tolerance tier")
	if raw is None or raw == "" or raw == 0:
		return {}

	if isinstance(raw, dict):
		out: dict[str, dict] = {}
		for raw_key, raw_val in raw.items():
			if not isinstance(raw_key, str) or not raw_key.strip():
				return _fail("empty key")
			label = raw_key.strip()
			if isinstance(raw_val, dict):
				tier = _normalize_tier_dict(label, raw_val)
			else:
				amt = _parse_nonneg_decimal(raw_val)
				tier = _normalize_tier_dict(label, {"amount": amt}) if amt is not None else None
			if tier is None:
				return _fail(f"invalid entry for {label}")
			out[_canonical_tier_key(label)] = tier
		return out

	if not isinstance(raw, str):
		return _fail("unsupported tolerance tier type")

	text = raw.strip()
	if not text:
		return {}
	if text.startswith("{") or text.startswith("["):
		try:
			parsed = json.loads(text)
		except Exception:
			return _fail("invalid json")
		if not isinstance(parsed, dict):
			return _fail("json must be an object")
		return parse_tolerance_tiers(parsed, strict=strict)

	out = {}
	for line in text.splitlines():
		stripped = line.strip()
		if not stripped or stripped.startswith("#"):
			continue
		name, sep, body = stripped.rpartition(":")
		label = name.strip()
		if not sep or not label or not body.strip():
			return _fail(f"invalid line: {stripped}")
		tier = _parse_tier_line_body(label, body.strip())
		if tier is None:
			return _fail(f"invalid tier values for {label}")
		out[_canonical_tier_key(label)] = tier
	return out


def _eval_tier_limit(tier: dict, direction: str, payments_total: Decimal) -> Decimal:
	amt = tier.get(f"{direction}_amount")
	if amt is None:
		amt = tier.get("amount")
	pct = tier.get(f"{direction}_pct")
	if pct is None:
		pct = tier.get("pct")
	caps: list[Decimal] = []
	if amt is not None:
		if not amt.is_finite() or amt <= 0:
			return Decimal(0)
		caps.append(amt)
	if pct is not None:
		if not pct.is_finite() or pct <= 0:
			return Decimal(0)
		caps.append(max(Decimal(0), payments_total) * pct / Decimal(100))
	return min(caps) if caps else Decimal(0)


def _cap_amount_pct(raw_amount, raw_pct, payments_total: Decimal) -> Decimal:
	amount = _money(raw_amount)
	pct = _money(raw_pct)
	if not (amount.is_finite() and pct.is_finite()) or min(amount, pct) <= 0:
		return Decimal(0)
	return min(amount, max(Decimal(0), payments_total) * pct / Decimal(100))


def evaluate_payment_tolerance(
	payments_total,
	direction: str,
	*,
	property_policy: dict,
	role_limits=None,
	user_roles=(),
	is_agent: bool = False,
	customer_limits=None,
	customer_keys=(),
) -> dict:
	"""Pure SAP OBA3/OBA4/property lowest-of payment-difference tolerance evaluator.

	Each active layer computes ``min(amount, payments_total * pct / 100)`` with
	separate gain (over-payment) and loss (under-payment) limits.
	"""
	pay = max(Decimal(0), _money(payments_total))
	policy = property_policy or {}
	side_amt_raw = policy.get(f"{direction}_amount")
	side_pct_raw = policy.get(f"{direction}_pct")
	prop_amt_raw = policy.get("amount") if side_amt_raw in (None, "") else side_amt_raw
	prop_pct_raw = policy.get("pct") if side_pct_raw in (None, "") else side_pct_raw
	prop_limit = _cap_amount_pct(prop_amt_raw, prop_pct_raw, pay)

	role_limit: Decimal | None = None
	parsed_roles: dict[str, dict] | None = {}
	if not _is_unset_tier_config(role_limits):
		parsed_roles = parse_tolerance_tiers(role_limits, strict=False)
		if parsed_roles is None:
			role_limit = Decimal(0)
		elif parsed_roles:
			if is_agent:
				tier = parsed_roles.get("kamra agent")
				role_limit = _eval_tier_limit(tier, direction, pay) if tier else Decimal(0)
			else:
				norm_roles = {str(r).strip().casefold() for r in (user_roles or ()) if r}
				matched = [tier for k, tier in parsed_roles.items() if k in norm_roles]
				role_limit = max((_eval_tier_limit(t, direction, pay) for t in matched), default=Decimal(0))

	customer_limit: Decimal | None = None
	if not _is_unset_tier_config(customer_limits):
		parsed_cust = parse_tolerance_tiers(customer_limits, strict=False)
		if parsed_cust is None:
			customer_limit = Decimal(0)
		elif parsed_cust:
			for ck in (customer_keys or ()):
				norm = str(ck).strip().casefold()
				if norm and norm in parsed_cust:
					customer_limit = _eval_tier_limit(parsed_cust[norm], direction, pay)
					break

	layers: dict[str, Decimal] = {"property": prop_limit}
	if role_limit is not None:
		layers["role"] = role_limit
	if customer_limit is not None:
		layers["customer"] = customer_limit
	effective = min(layers.values())

	binding = "property"
	for layer_name in ("customer", "property", "role"):
		if layer_name in layers and layers[layer_name] == effective:
			binding = layer_name
			break

	higher_roles: list[str] = []
	if binding == "role" and isinstance(parsed_roles, dict) and parsed_roles:
		higher_roles = [
			tier["label"]
			for key, tier in parsed_roles.items()
			if key != "kamra agent" and _eval_tier_limit(tier, direction, pay) > effective
		]

	return {
		"direction": direction,
		"property": prop_limit,
		"role": role_limit,
		"customer": customer_limit,
		"effective": effective,
		"binding_layer": binding,
		"higher_roles": higher_roles,
	}


def decompose_residual(
	charges_home,
	tenders,
	home_currency_code: str,
	*,
	foreign_charges_exact=None,
	foreign_currency: str | None = None,
	n_charge_lines: int = 1,
) -> dict:
	"""Pure SAP OBA1 (KDF -> 9400) vs OBA3/OBA4 (OBXL -> 9410) residual decomposition.

	In property (home) currency H:
	  H_res = charges_H - sum(receipts_H)
	  FX_H  = rate movement between quote and GL posting + translation rounding
	  P_H   = H_res - FX_H  (commercial under-payment > 0 loss; over-payment < 0 gain)
	"""
	charges_h = _money(charges_home)
	receipts_h = sum((_money(_row_get(t, "amount")) for t in tenders), Decimal(0))
	h_res = charges_h - receipts_h
	has_foreign = any((_row_get(t, "currency") or home_currency_code) != home_currency_code for t in tenders)

	if not has_foreign:
		fx_h = Decimal(0)
		p_h = h_res
	else:
		tender_quotes: list[Decimal | None] = []
		for tender in tenders:
			t_cur = _row_get(tender, "currency") or home_currency_code
			if t_cur == home_currency_code:
				tender_quotes.append(None)
			else:
				q_raw = _row_get(tender, "quoted_rate")
				if q_raw is None:
					q_raw = _row_get(tender, "quoted_exchange_rate")
				q_i = _parse_positive_decimal(q_raw)
				if q_i is None:
					raise ValueError(
						f"Invalid quoted_rate for foreign tender ({t_cur}): {q_raw!r}. Must be finite and > 0."
					)
				tender_quotes.append(q_i)

		same_fx_currency = bool(
			foreign_currency
			and foreign_currency != home_currency_code
			and tenders
			and all((_row_get(t, "currency") or home_currency_code) == foreign_currency for t in tenders)
		)
		exact_fx_match = False
		if same_fx_currency and foreign_charges_exact is not None:
			tendered = sum(
				(
					abs(_money(_row_get(t, "fx_amount"))).copy_sign(_money(_row_get(t, "amount")))
					for t in tenders
				),
				Decimal(0),
			)
			if tendered != 0:
				charges_x = round_rate_amount(_money(foreign_charges_exact), 0, currency=foreign_currency)
				paid_x = round_rate_amount(tendered, 0, currency=foreign_currency)
				exact_fx_match = charges_x != 0 and charges_x == paid_x

		if exact_fx_match:
			# Guest tendered the exact foreign bill (within currency X minor unit);
			# any home residual is rate movement and/or translation rounding -> 9400.
			p_h = Decimal(0)
			fx_h = h_res
		else:
			covered_h = Decimal(0)
			for tender, q_i in zip(tenders, tender_quotes, strict=True):
				t_cur = _row_get(tender, "currency") or home_currency_code
				t_amt = _money(_row_get(tender, "amount"))
				if t_cur == home_currency_code:
					covered_h += t_amt
				else:
					fx_signed = abs(_money(_row_get(tender, "fx_amount"))).copy_sign(t_amt)
					covered_h += round_rate_amount(fx_signed * q_i, 0, currency=home_currency_code)
			fx_h = round_rate_amount(covered_h - receipts_h, 0, currency=home_currency_code)
			p_h = h_res - fx_h

	fx_material = fx_h != 0
	payment_material = p_h != 0
	direction = "loss" if p_h > 0 else ("gain" if p_h < 0 else None)
	return {
		"residual": h_res,
		"fx_amount": fx_h,
		"payment_difference_amount": p_h,
		"fx_material": fx_material,
		"payment_material": payment_material,
		"both_material": fx_material and payment_material,
		"direction": direction,
	}


def _contract_fx(doc, charges):
	"""Each charge with the contract currency and rate it was priced in, if any."""
	@cache
	def stay_contract():
		stay = frappe.get_doc("Reservation", doc.reservation)
		return {} if stay.is_day_use else billing.contract_posting_fx(stay)

	for row in charges:
		cur, rate = row.contract_currency, _money(row.contract_fx_rate)
		legacy_contract_line = (
			row.auto_posted
			and doc.reservation
			and not row.share_snapshot
			and not row.transfer_origin
			and (row.charge_type == "Room" or _is_legacy_package_element(row, doc.reservation))
		)
		if not cur and legacy_contract_line:
			contract = stay_contract()
			cur, rate = contract.get("contract_currency"), _money(contract.get("contract_fx_rate"))
		yield row, cur, rate


def _conversion_rounding(doc, charges, payments, home, residual):
	"""What is left on a hotel-currency bill whose rest was paid in the nearest amount of another currency.

	At 3,700 no USD amount pays UGX 235,280 exactly: 63.59 posts 235,283. The paid amount is what was due,
	converted and rounded to the currency's smallest coin, so the UGX 3 is conversion rounding, not money owed."""
	if any(cur and cur != home for _row, cur, _rate in _contract_fx(doc, charges)):
		return {}
	for p in payments:
		rate = _money(p.exchange_rate)
		if (p.currency or home) == home or not rate.is_finite() or rate <= 0 or _money(p.fx_amount) <= 0:
			continue
		due = round_rate_amount((residual + _money(p.amount)) / rate, 0, currency=p.currency)
		if due == _money(p.fx_amount):
			return dict(foreign_currency=p.currency, foreign_charges=float(due), foreign_payments=float(due),
			            posting_rate=float(rate), payment_rate=float(rate))
	return {}


def _foreign_analysis(doc, charges, payments, home):
	"""Use each posting's FX evidence. Legacy contract room and package-element lines may lack a stamp."""
	if not any(p.currency and p.currency != home for p in payments):
		return None, None
	# Mixed or undocumented FX tender cannot be valued in a single reference
	# currency. Never use a domestic payment tolerance for that position.
	if not charges:
		return {}, None
	currency = payments[0].currency
	if not currency or currency == home or any(
		p.currency != currency or not p.fx_amount for p in payments
	):
		return {}, None
	if sum(_money(p.amount) for p in payments) != _money(doc.payments_total):
		return {}, None  # e.g. a held security deposit is outside the bill
	foreign = Decimal(0)
	rates = set()
	all_charges_match_contract = True
	any_charge_has_contract = False
	for row, cur, rate in _contract_fx(doc, charges):
		if cur:
			any_charge_has_contract = True
		if cur != currency or not rate.is_finite() or rate <= 0:
			all_charges_match_contract = False
			break
		foreign += _money(row.total) / rate
		rates.add(rate)

	weighted_quote_rate: Decimal | None = None
	explicit_quotes: list[Decimal] | None = None
	if not all_charges_match_contract:
		# Allow home-currency billed folios ONLY when no charge has conflicting contract FX
		# and every foreign payment carries an explicit positive finite quoted_exchange_rate.
		if any_charge_has_contract:
			return {}, None
		explicit_quotes = []
		for p in payments:
			q_raw = _row_get(p, "quoted_exchange_rate")
			q_val = _parse_positive_decimal(q_raw)
			if q_val is None:
				return {}, None
			explicit_quotes.append(q_val)
		rates = set(explicit_quotes)
		charges_h = sum((_money(c.total) for c in charges), Decimal(0))
		if len(rates) == 1:
			foreign = charges_h / next(iter(rates))
		else:
			signed_fx = [abs(_money(p.fx_amount)).copy_sign(_money(p.amount)) for p in payments]
			net_fx_p = sum(signed_fx, Decimal(0))
			if net_fx_p == 0:
				return {}, None
			weighted_home_q = sum(
				(fx_s * q for fx_s, q in zip(signed_fx, explicit_quotes, strict=True)),
				Decimal(0),
			)
			avg_q = weighted_home_q / net_fx_p
			if not avg_q.is_finite() or avg_q <= 0:
				return {}, None
			weighted_quote_rate = avg_q
			foreign = charges_h / avg_q

	tendered = sum(abs(_money(p.fx_amount)).copy_sign(_money(p.amount)) for p in payments)
	charges_x = round_rate_amount(foreign, 0, currency=currency)
	paid_x = round_rate_amount(tendered, 0, currency=currency)
	charge_rates_9dp = {r.quantize(RATE_QUANTUM) for r in rates}
	single_posting_rate = next(iter(charge_rates_9dp)) if len(charge_rates_9dp) == 1 else None
	payment_rates_9dp = set()
	stated_payment_rates = []
	for p in payments:
		fx_signed = abs(_money(p.fx_amount)).copy_sign(_money(p.amount))
		stated = _money(_row_get(p, "exchange_rate"))
		if stated.is_finite() and stated > 0:
			stated_payment_rates.append(stated)
			payment_rates_9dp.add(stated.quantize(RATE_QUANTUM))
		elif fx_signed:
			payment_rates_9dp.add((_money(p.amount) / fx_signed).quantize(RATE_QUANTUM))
		else:
			payment_rates_9dp.add(Decimal(0))
	posting_rate = None
	quote_rate_dec = None
	if len(rates) == 1:
		quote_rate_dec = next(iter(rates))
		posting_rate = float(quote_rate_dec)
	elif single_posting_rate is not None:
		quote_rate_dec = single_posting_rate
		posting_rate = float(single_posting_rate)
	elif weighted_quote_rate is not None:
		quote_rate_dec = weighted_quote_rate
		posting_rate = float(weighted_quote_rate)
	elif foreign:
		quote_rate_dec = sum(_money(c.total) for c in charges) / foreign
		posting_rate = float(quote_rate_dec)

	if explicit_quotes is not None:
		payment_quote_rates = explicit_quotes
	else:
		payment_quote_rates = []
		for p in payments:
			q_raw = _row_get(p, "quoted_exchange_rate")
			if q_raw in (None, ""):
				if quote_rate_dec is None or not quote_rate_dec.is_finite() or quote_rate_dec <= 0:
					return {}, None
				payment_quote_rates.append(quote_rate_dec)
			else:
				q_val = _parse_positive_decimal(q_raw)
				if q_val is None:
					return {}, None
				payment_quote_rates.append(q_val)

	if len(stated_payment_rates) == len(payments) and len(payment_rates_9dp) == 1:
		payment_rate = float(next(iter(payment_rates_9dp)))
	else:
		payment_rate = float(_money(doc.payments_total) / tendered) if tendered else None
	single_rate_match = single_posting_rate is not None and payment_rates_9dp == {single_posting_rate}
	foreign_dict = dict(
		foreign_currency=currency,
		foreign_charges=float(charges_x),
		foreign_payments=float(paid_x),
		posting_rate=posting_rate,
		payment_rate=payment_rate,
	)
	fx_meta = {
		"single_posting_rate": single_posting_rate,
		"single_rate_match": single_rate_match,
		"fx_equal": bool(tendered != 0 and charges_x != 0 and charges_x == paid_x),
		"currency": currency,
		"n_lines": len(charges),
		"foreign_exact": foreign,
		"quote_rate": quote_rate_dec,
		"payment_quote_rates": payment_quote_rates,
	}
	return foreign_dict, fx_meta


def _foreign(doc, charges, payments, home):
	"""Use each posting's FX evidence. Legacy contract room and package-element lines may lack a stamp."""
	return _foreign_analysis(doc, charges, payments, home)[0]


def _fx_tolerance(doc) -> Decimal:
	return _cap_amount_pct(
		get_setting(doc.property, "fx_difference_amount"),
		get_setting(doc.property, "fx_difference_pct"),
		_money(doc.payments_total),
	)


def _customer_keys(doc) -> list[str]:
	keys: list[str] = []
	payee_type = _row_get(doc, "payee_type") or (
		"Company" if _row_get(doc, "folio_type") == "Company" else "Guest"
	)
	if payee_type == "Company":
		company = _row_get(doc, "payee_company")
		if company:
			keys.extend((f"company:{company}", str(company)))
		keys.append("Company")
	elif payee_type == "Travel Agent":
		agent = _row_get(doc, "payee_agent")
		if agent:
			keys.extend((f"agent:{agent}", str(agent)))
		keys.append("Travel Agent")
	else:
		cat = _row_get(doc, "guest_category")
		if not cat and _row_get(doc, "guest"):
			cat = frappe.db.get_value("Guest", doc.guest, "guest_category")
		if cat:
			keys.extend((f"guest_category:{cat}", str(cat)))
		if _row_get(doc, "folio_type") == "Group":
			keys.append("Group")
		keys.append("Guest")
	keys.extend(("default", "*"))
	return keys


def _payment_tolerance(doc, direction: str, *, user: str | None = None) -> dict:
	from kamra.approval_policy import is_agent_origin

	prop = doc.property
	property_policy = {
		"amount": get_setting(prop, "settlement_difference_amount"),
		"pct": get_setting(prop, "settlement_difference_pct"),
		"gain_amount": get_setting(prop, "settlement_difference_gain_amount"),
		"gain_pct": get_setting(prop, "settlement_difference_gain_pct"),
		"loss_amount": get_setting(prop, "settlement_difference_loss_amount"),
		"loss_pct": get_setting(prop, "settlement_difference_loss_pct"),
	}
	role_limits = get_setting(prop, "settlement_difference_limits_by_role")
	customer_limits = get_setting(prop, "settlement_difference_customer_limits")
	user_roles = frappe.get_roles(user) if user else frappe.get_roles()
	customer_keys = _customer_keys(doc) if not _is_unset_tier_config(customer_limits) else ()
	return evaluate_payment_tolerance(
		_money(doc.payments_total),
		direction,
		property_policy=property_policy,
		role_limits=role_limits,
		user_roles=user_roles,
		is_agent=bool(is_agent_origin()) if not user else False,
		customer_limits=customer_limits,
		customer_keys=customer_keys,
	)


def _tolerance(doc, is_fx, *, direction: str = "loss", user: str | None = None):
	if is_fx:
		return _fx_tolerance(doc)
	return _payment_tolerance(doc, direction, user=user)["effective"]


def _destination_gl(doc, code, for_update):
	config = frappe.db.get_value("Transaction Code", code,
		["txn_type", "charge_type", "disabled", "property", "gl_code"], as_dict=True, for_update=for_update)
	if (config and not config.disabled and config.txn_type == "Non-Revenue" and config.charge_type == SETTLEMENT_CHARGE_TYPES[code]
			and config.property in (None, "", doc.property)):
		return (config.gl_code or "").strip()


def linked_differences(doc, payment):
	"""Active clearings attributed to this receipt, including older postings without explicit links."""
	for row in _active(doc):
		if is_settlement_charge(row):
			links = row.get("settlement_payment_rows")
			linked = payment.name in json.loads(links) if links else payment.creation <= row.creation
			if linked:
				yield row


def reconcile_linked_difference(doc, payment, replacement=None, *, reason=None):
	"""Keep the original clearing only when its replacement tender still qualifies."""
	reversal = None
	for row in linked_differences(doc, payment):
		if replacement:
			view = preview(doc, for_update=True, include_cleared=True)
			home = view["home_currency"]
			currency = payment.currency or home
			within_policy = (
				view.get("reason") == "translation_rounding"
				or abs(_money(row.total)) <= _money(view["tolerance"])
			)
			if (view["clearable"] and view["transaction_code"] == row.transaction_code
					and within_policy
					and currency == (replacement.currency or home)
					and _money(payment.amount) == _money(replacement.amount)
					and (currency == home or _money(payment.fx_amount) == _money(replacement.fx_amount))):
				links = row.get("settlement_payment_rows")
				receipts = json.loads(links) if links else [
					p.name for p in _active_payments(doc, home) if p.creation <= row.creation
				]
				row.db_set("settlement_payment_rows", json.dumps(
					[name for name in receipts if name != payment.name] + [replacement.name]))
				continue
		reversal = billing._void_charge_on_folio(doc, row.name, reason or _("Settlement payment reversed"),
			correction={"gl_code": row.gl_code})
	return reversal


def _format_tolerance_breakdown(tol_info: dict) -> dict:
	return {
		"direction": tol_info["direction"],
		"property": float(tol_info["property"]),
		"role": float(tol_info["role"]) if tol_info["role"] is not None else None,
		"customer": float(tol_info["customer"]) if tol_info["customer"] is not None else None,
		"effective": float(tol_info["effective"]),
		"binding_layer": tol_info["binding_layer"],
	}


def preview(doc, *, for_update=False, include_cleared=False, user=None):
	home = home_currency(doc.property)
	residual = _money(doc.balance)
	result = dict(
		folio=doc.name,
		modified=str(doc.modified),
		home_currency=home,
		residual=float(residual),
		kind="none",
		charge_type=None,
		transaction_code=None,
		gl_code=None,
		tolerance=0.0,
		clearable=False,
		foreign_currency=None,
		foreign_charges=None,
		foreign_payments=None,
		posting_rate=None,
		payment_rate=None,
		reason=None,
		reason_if_not_clearable=_(REFUSAL),
		fx_amount=0.0,
		payment_difference_amount=0.0,
		components=[],
		tolerance_breakdown=None,
		refusal=None,
	)
	if (not residual and not include_cleared) or doc.status == "Closed" or billing.invoiced(doc) or _split_payees(doc, for_update):
		result["refusal"] = build_refusal("KMR-SET-001", _(REFUSAL), stage="controller_validate", recoverable=False)
		return result
	active = _active(doc)
	charges = [c for c in active if not is_settlement_charge(c)]
	# Replacement reverses the previous posting. Test the full proposed
	# replacement against policy so successive small edits cannot accumulate.
	residual -= sum(_money(c.total) for c in active if is_settlement_charge(c))
	if not residual:
		result["refusal"] = build_refusal("KMR-SET-001", _(REFUSAL), stage="controller_validate", recoverable=False)
		return result
	payments = _active_payments(doc, home)
	foreign, fx_meta = _foreign_analysis(doc, charges, payments, home)
	is_fx_present = foreign is not None
	conversion_rounding = is_fx_present and not foreign and _conversion_rounding(doc, charges, payments, home, residual)
	foreign = conversion_rounding or foreign

	# Mixed or undocumented foreign tender cannot be decomposed safely; fail closed.
	if is_fx_present and not foreign:
		msg = _(
			"KMR-SET-001: Mixed currencies or charges without a single foreign contract rate "
			"cannot be cleared as an exchange difference. Settle or adjust the folio manually."
		)
		fx_tol = _fx_tolerance(doc)
		result.update(
			kind=CODES["9400"],
			transaction_code="9400",
			charge_type=SETTLEMENT_CHARGE_TYPES["9400"],
			gl_code=None,
			tolerance=float(fx_tol),
			clearable=False,
			reason=None,
			replacement_amount=float(-residual),
			reason_if_not_clearable=msg,
			refusal=build_refusal(
				"KMR-SET-001",
				msg,
				stage="controller_validate",
				recoverable=True,
				next_steps=[{
					"tool": "manual_settlement",
					"args": {"folio": doc.name},
					"label": "Settle manually with Finance",
					"reason": "Mixed currencies or undocumented foreign contract rate.",
					"effect": "Finance settles or adjusts the folio manually.",
				}],
			),
		)
		return result

	if conversion_rounding:
		fx_h, p_h = residual, Decimal(0)
		fx_material, payment_material, both_material, p_direction = True, False, False, None
	elif is_fx_present and fx_meta:
		tenders = []
		for p, p_q in zip(payments, fx_meta["payment_quote_rates"], strict=True):
			tenders.append({
				"currency": p.currency or home,
				"amount": p.amount,
				"fx_amount": p.fx_amount,
				"quoted_rate": p_q,
				"exchange_rate": _row_get(p, "exchange_rate"),
			})
		charges_home = sum((_money(c.total) for c in charges), Decimal(0))
		decomp = decompose_residual(
			charges_home,
			tenders,
			home,
			foreign_charges_exact=fx_meta["foreign_exact"],
			foreign_currency=fx_meta["currency"],
			n_charge_lines=fx_meta["n_lines"],
		)
		fx_h = decomp["fx_amount"]
		# Preserve exact identity against folio residual even if a prior adjustment existed.
		p_h = residual - fx_h
		fx_material = fx_h != 0
		payment_material = p_h != 0
		both_material = fx_material and payment_material
		p_direction = "loss" if p_h > 0 else ("gain" if p_h < 0 else None)
	else:
		fx_h = Decimal(0)
		p_h = residual
		fx_material = False
		payment_material = p_h != 0
		both_material = False
		p_direction = "loss" if p_h > 0 else ("gain" if p_h < 0 else None)

	components: list[dict] = []
	if fx_material:
		components.append({
			"kind": "fx",
			"transaction_code": "9400",
			"charge_type": SETTLEMENT_CHARGE_TYPES["9400"],
			"amount": float(fx_h),
			"replacement_amount": float(-fx_h),
		})
	if payment_material:
		components.append({
			"kind": "payment",
			"transaction_code": "9410",
			"charge_type": SETTLEMENT_CHARGE_TYPES["9410"],
			"amount": float(p_h),
			"replacement_amount": float(-p_h),
			"direction": p_direction,
		})

	result.update(foreign or {})
	result.update(
		fx_amount=float(fx_h),
		payment_difference_amount=float(p_h),
		components=components,
		replacement_amount=float(-residual),
	)

	# Both FX (9400) and commercial payment difference (9410) are material:
	# refuse fail-closed until ERP accepts two-leg clearing JEs. Never co-mingle into 9400.
	if both_material:
		msg = _(REFUSAL_BOTH)
		tol_info = _payment_tolerance(doc, p_direction or "loss", user=user)
		next_steps = []
		if p_h > 0:
			next_steps.append({
				"tool": "add_folio_payment",
				"args": {"folio": doc.name, "amount": float(p_h)},
				"label": "Collect commercial balance first",
				"reason": "Clears the payment difference (9410) so only the exchange difference (9400) remains.",
				"effect": "Reduces folio balance by the commercial payment difference.",
			})
		else:
			next_steps.append({
				"tool": "refund_folio_payment",
				"args": {"folio": doc.name, "amount": float(-p_h)},
				"label": "Refund commercial overpayment first",
				"reason": "Clears the payment difference (9410) so only the exchange difference (9400) remains.",
				"effect": "Refunds the commercial overpayment to the guest.",
			})
		next_steps.append({
			"tool": "manual_settlement",
			"args": {
				"folio": doc.name,
				"fx_code": "9400",
				"fx_amount": float(fx_h),
				"payment_difference_code": "9410",
				"payment_difference_amount": float(p_h),
			},
			"label": "Settle manually with Finance",
			"reason": "Both exchange (9400) and payment (9410) differences are material.",
			"effect": "Finance posts separate 9400 and 9410 entries.",
		})
		result.update(
			kind="none",
			transaction_code=None,
			charge_type=None,
			gl_code=None,
			tolerance=0.0,
			clearable=False,
			reason="both_components_material",
			reason_if_not_clearable=msg,
			tolerance_breakdown=_format_tolerance_breakdown(tol_info),
			refusal=build_refusal(
				"KMR-SET-004",
				msg,
				stage="controller_validate",
				recoverable=True,
				next_steps=next_steps,
			),
		)
		return result

	max_abs_residual = max(abs(residual), abs(_money(doc.balance)))
	if fx_material:
		code = "9400"
		tolerance = _fx_tolerance(doc)
		within_limit = tolerance > 0 and max_abs_residual <= tolerance
		is_rounding = bool(conversion_rounding)
		if fx_meta:
			single_rate = fx_meta["single_posting_rate"]
			if single_rate is not None and fx_meta["single_rate_match"] and fx_meta["fx_equal"]:
				is_rounding = max_abs_residual <= _translation_rounding_bound(
					single_rate, fx_meta["currency"], home, fx_meta["n_lines"]
				)
		eligible = is_rounding or within_limit
		tol_breakdown = {
			"direction": None,
			"property": float(tolerance),
			"role": None,
			"customer": None,
			"effective": float(tolerance),
			"binding_layer": "fx",
		}
		tol_info = None
	else:
		code = "9410"
		is_rounding = False
		tol_info = _payment_tolerance(doc, p_direction or "loss", user=user)
		tolerance = tol_info["effective"]
		eligible = tolerance > 0 and max_abs_residual <= tolerance
		tol_breakdown = _format_tolerance_breakdown(tol_info)

	gl = _destination_gl(doc, code, for_update) if eligible else None
	clearable = eligible and bool(gl)
	held_for_refund = False
	if clearable and doc.balance < 0:
		# A native refund request has already reserved this guest credit.
		from kamra.refunds import active_holds, native_ready
		if native_ready() and active_holds(doc.name, home, lock=for_update):
			clearable = False
			held_for_refund = True

	result.update(
		kind=CODES[code],
		transaction_code=code,
		charge_type=SETTLEMENT_CHARGE_TYPES[code],
		gl_code=gl,
		tolerance=float(tolerance),
		clearable=clearable,
		reason="translation_rounding" if is_rounding else None,
		tolerance_breakdown=tol_breakdown,
	)

	if clearable:
		result["reason_if_not_clearable"] = None
		result["refusal"] = None
	elif held_for_refund:
		result["reason_if_not_clearable"] = _(REFUSAL)
		result["refusal"] = build_refusal("KMR-SET-001", _(REFUSAL), stage="controller_validate", recoverable=False)
	elif not gl and eligible:
		if code == "9400":
			msg = _(
				"Not clearable: the ERP has no Exchange Difference posting (9400). "
				"Ask Finance to enable Exchange Difference (9400)."
			)
		else:
			msg = _("Settlement transaction code {0} needs Finance configuration.").format(code)
		result["reason_if_not_clearable"] = msg
		result["refusal"] = build_refusal(
			"KMR-SET-001",
			msg,
			stage="controller_validate",
			recoverable=True,
			next_steps=[{
				"tool": "configure_transaction_code",
				"args": {"transaction_code": code},
				"label": f"Ask Finance to configure {code}",
				"reason": f"Transaction code {code} has no active GL account mapping.",
				"effect": f"Enables settlement clearing for transaction code {code}.",
			}],
		)
	else:
		msg = _(REFUSAL)
		if code == "9410":
			next_steps = []
			if p_h > 0:
				next_steps.append({
					"tool": "add_folio_payment",
					"args": {"folio": doc.name, "amount": float(p_h)},
					"label": "Collect remaining balance",
					"reason": "Payment difference exceeds permitted tolerance.",
					"effect": "Collects the remaining balance on the folio.",
				})
				next_steps.append({
					"tool": "transfer_to_city_ledger",
					"args": {"folio": doc.name, "amount": float(p_h)},
					"label": "Transfer balance to City Ledger",
					"reason": "Move residual receivable to corporate/city ledger.",
					"effect": "Transfers open balance to City Ledger.",
				})
			else:
				next_steps.append({
					"tool": "refund_folio_payment",
					"args": {"folio": doc.name, "amount": float(-p_h)},
					"label": "Refund overpayment to guest",
					"reason": "Overpayment exceeds permitted gain tolerance.",
					"effect": "Refunds the excess payment to the guest.",
				})
			if tol_info and tol_info["binding_layer"] == "role" and tol_info["higher_roles"]:
				next_steps.append({
					"tool": "escalate_settlement_difference",
					"args": {
						"folio": doc.name,
						"transaction_code": "9410",
						"amount": float(p_h),
						"required_roles": list(tol_info["higher_roles"]),
					},
					"label": "Escalate to higher-limit role",
					"reason": "Payment difference exceeds your role tolerance ceiling.",
					"effect": "A higher-limit role reviews and clears the difference.",
				})
		else:
			next_steps = [{
				"tool": "manual_settlement",
				"args": {"folio": doc.name, "fx_code": "9400", "fx_amount": float(fx_h)},
				"label": "Review FX difference with Finance",
				"reason": "Exchange difference exceeds configured FX rate guard.",
				"effect": "Finance verifies the exchange rate and settles manually.",
			}]
		result["reason_if_not_clearable"] = msg
		result["refusal"] = build_refusal(
			"KMR-SET-001",
			msg,
			stage="controller_validate",
			recoverable=True,
			next_steps=next_steps,
		)
	return result


def clear(folio, key, expected_modified):
	from kamra.api import _lock_folio_scope
	from kamra.credit import _is_agent
	from kamra.savings import log_action

	if not key or not key.strip() or len(key) > 140:
		frappe.throw(_("A settlement attempt needs an idempotency key of up to 140 characters."))
	_lock_folio_scope(folios=[folio])
	doc = frappe.get_doc("Folio", folio, for_update=True)
	if doc.reservation:
		windows = frappe.db.get_values("Folio", filters={"reservation": doc.reservation, "name": ("!=", folio)},
			fieldname="name", pluck=True, order_by="name asc", for_update=True)
		if windows and frappe.db.get_value("Folio Charge", {"parent": ("in", windows),
				"idempotency_key": key, "transaction_code": ("in", list(SETTLEMENT_CHARGE_TYPES))}, "name", for_update=True):
			frappe.throw(_("This settlement attempt has already been used on another folio."))
	previous = [c for c in _active(doc) if is_settlement_charge(c)]
	for row in doc.charges:
		if is_settlement_charge(row) and row.idempotency_key == key:
			if row not in previous:
				frappe.throw(_("This settlement attempt has already been reversed."))
			return dict(folio=folio, balance=doc.balance, line=row.name, kind=CODES[row.transaction_code],
				transaction_code=row.transaction_code)
	if expected_modified is not None and str(doc.modified) != str(expected_modified):
		stale_msg = _("KMR-SET-002: Folio changed since preview; recompute before clearing.")
		_attach_refusal(build_refusal(
			"KMR-SET-002",
			stale_msg,
			stage="optimistic_lock_conflict",
			recoverable=True,
			next_steps=[{
				"tool": "settlement_difference_preview",
				"args": {"folio": folio},
				"label": "Refresh settlement preview",
				"reason": "Folio changed since the previous preview.",
				"effect": "Recomputes the current settlement residual and modified timestamp.",
			}],
		))
		frappe.throw(stale_msg)
	view = preview(doc, for_update=True)
	if not view["clearable"]:
		_attach_refusal(view.get("refusal"))
		frappe.throw(view["reason_if_not_clearable"])
	if _is_agent():
		return {**view, "requires_human_confirmation": True, "idempotency_key": key}
	for prior in previous:
		billing._void_charge_on_folio(doc, prior.name, _("Replaced by settlement difference clearing"),
			correction={"gl_code": prior.gl_code})
	date = get_business_date(doc.property)
	stay_date = max((str(c.stay_date) for c in _active(doc) if c.stay_date), default=date)
	amount = view["replacement_amount"]
	description = (
		_("{0} (translation rounding)").format(view["charge_type"])
		if view.get("reason") == "translation_rounding"
		else _("{0} within property tolerance {1} {2}").format(
			view["charge_type"], view["home_currency"], view["tolerance"])
	)
	line = doc.append("charges", dict(posting_date=date, stay_date=stay_date, reservation=doc.reservation,
		amount=amount, qty=1, rate=amount, gst_rate=0, auto_posted=1, idempotency_key=key,
		charge_type=view["charge_type"], transaction_code=view["transaction_code"], gl_code=view["gl_code"],
		settlement_payment_rows=json.dumps([p.name for p in _active_payments(doc, view["home_currency"])]),
		description=description))
	billing._recalculate(doc)
	if doc.balance:
		frappe.throw(_(REFUSAL))
	doc.save(ignore_permissions=True)
	record_charge_ledger(doc, line.as_dict(), business_date=date)
	log_action("settlement_difference_cleared", "Folio", folio, doc.property, rationale=line.description,
		before_snapshot={**view, "foreign_residual": (
			view["foreign_charges"] - view["foreign_payments"] if view["foreign_currency"] else None
		)}, after_snapshot=dict(line=line.name, balance=doc.balance, actor=frappe.session.user,
			business_date=date, stay_date=stay_date), strict=True)
	return dict(folio=folio, line=line.name, kind=view["kind"], transaction_code=line.transaction_code, balance=doc.balance)


def clear_conversion_rounding(folio, key):
	"""Clear what is left only because the last payment was converted, so the bill can close at once."""
	view = preview(frappe.get_doc("Folio", folio))
	if view["clearable"] and view["reason"] == "translation_rounding":
		clear(folio, f"{key or frappe.generate_hash(length=12)}:rounding", None)
