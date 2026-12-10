"""Stay-window billing invariant: no standing night charge outside [check_in, check_out).

Enforced on the Reservation controller (validate -> guard, on_update -> apply)
so every writer of stay dates — Amend stay, Early departure, Group amend, OTA
modifications, and direct Desk/REST saves — obeys the same rule.

Preview (plan) and posting (guard/apply) compute the exact same deterministic
plan and sha256 confirmation token over (reservation, window, business_date,
affected lines).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate

NIGHT_CHARGE_TYPES = ("Room", "Room Levy", "Extra Guests", "Meal Plan", "Rate Adjustment")
_CORE_NIGHT_TYPES = frozenset(("Room", "Room Levy", "Extra Guests", "Meal Plan"))
_EXCLUDED_CHARGE_TYPES = frozenset(("Allowance", "Discount", "Early Departure", "Opening Balance"))
_ACTIVE_STATUSES = frozenset(("Confirmed", "Held", "Pending Payment", "Checked In"))
_NIGHTLY_FIXED_RE = re.compile(r":(\d{4}-\d{2}-\d{2})$")


class StayWindowError(frappe.ValidationError):
	"""Refusal carrying ADR-0058 additive siteops.refusal/v2 metadata."""


def _dec(val) -> Decimal:
	if val is None or val == "":
		return Decimal(0)
	return Decimal(str(val))


def _quantize(val: Decimal, unit: Decimal) -> Decimal:
	return _dec(val).quantize(unit, rounding=ROUND_HALF_UP)


def _dec_str(val: Decimal) -> str:
	norm = val.normalize()
	return format(norm, "f")


def window(check_in, check_out) -> tuple[date, date]:
	"""Billable stay window [start, end), matching folio.billable_stay_dates.

	Day-use stays (check_in == check_out) span [check_in, check_in + 1).
	"""
	start = getdate(check_in)
	end = getdate(check_out)
	if start == end:
		end = getdate(add_days(start, 1))
	return start, end


def _classify_night_charge(row) -> date | None:
	"""Strict allow-list (§3.1): return the service night date if row is a night charge, else None."""
	if not cint(row.get("auto_posted")):
		return None
	if row.get("native_pos_order") or row.get("source_ref"):
		return None
	idem = row.get("idempotency_key") or ""
	if idem.startswith("pkgover:"):
		return None
	fc_key = row.get("fixed_charge_key") or ""
	if fc_key.endswith((":arrival", ":departure")):
		return None
	ct = row.get("charge_type") or ""
	if ct in _EXCLUDED_CHARGE_TYPES:
		return None

	# 1. Nightly fixed charge (fc:<res>:<row>:YYYY-MM-DD)
	m = _NIGHTLY_FIXED_RE.search(fc_key)
	if m:
		return getdate(m.group(1))
	# 2. Package element (pkg:*) with stay_date set
	if idem.startswith("pkg:") and row.get("stay_date"):
		return getdate(row.get("stay_date"))
	# 3. Core nightly charge types
	if ct in _CORE_NIGHT_TYPES:
		night = row.get("stay_date") or row.get("posting_date")
		return getdate(night) if night else None
	# 4. Rate Adjustment pinned to a night
	if ct == "Rate Adjustment" and row.get("stay_date"):
		return getdate(row.get("stay_date"))
	return None


def _is_folio_closed_or_invoiced(row) -> bool:
	return bool(
		row.get("folio_status") == "Closed"
		or row.get("invoice_number")
		or row.get("sales_invoice")
	)


def _payee_label(row) -> str:
	ptype = row.get("payee_type") or ""
	if ptype == "Company" or row.get("folio_type") == "Company":
		return row.get("payee_company") or "Company"
	if ptype == "Travel Agent":
		return row.get("payee_agent") or "Travel Agent"
	if row.get("folio_type") == "Group":
		return "Group"
	return "Guest"


def _load_stay_charges(res_name: str, *, lock: bool = False) -> list:
	"""Load live (NOT_VOIDED) folio charges belonging to res_name across every folio.

	Uses an OR predicate rather than COALESCE(NULLIF(...)) so MariaDB can use
	the reservation index on tabFolio Charge and tabFolio (§3.3).
	"""
	from kamra.folio import NOT_VOIDED, sales_invoice_field

	get_meta = getattr(frappe, "get_meta", None)
	has_source_ref = bool(get_meta and get_meta("Folio Charge").has_field("source_ref"))
	source_ref_col = "fc.source_ref" if has_source_ref else "NULL AS source_ref"
	sales_inv_col = "f.sales_invoice" if sales_invoice_field() else "NULL AS sales_invoice"

	sql = f"""
		SELECT
			fc.name, fc.parent AS folio, fc.posting_date, fc.stay_date,
			fc.charge_type, fc.transaction_code, fc.description,
			fc.amount, fc.gst_rate, fc.gst_amount, fc.tax_as_posted, fc.total,
			fc.auto_posted, fc.idempotency_key, fc.fixed_charge_key,
			fc.native_pos_order, {source_ref_col},
			fc.share_room, fc.share_group, fc.share_snapshot,
			fc.reservation AS line_reservation, fc.idx,
			f.status AS folio_status, f.folio_type, f.window_no,
			f.payee_type, f.payee_company, f.payee_agent,
			f.guest, f.guest_name, f.invoice_number, {sales_inv_col},
			f.balance AS folio_balance, f.grand_total AS folio_grand_total,
			f.property AS folio_property, f.reservation AS folio_reservation
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		WHERE (fc.reservation = %(res)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s))
		  AND {NOT_VOIDED}
		ORDER BY f.name ASC, fc.idx ASC, fc.name ASC
	""" + (" FOR UPDATE" if lock else "")
	return frappe.db.sql(sql, {"res": res_name}, as_dict=True)


def lock_stay_folios(res_name: str, *, extra_folios=()) -> list[str]:
	"""Lock Reservation, Group Booking, and every Folio carrying lines of this stay
	in canonical _lock_folio_scope order (Property -> Reservation -> Group -> Folio)."""
	from kamra.api import _lock_folio_scope

	rows = frappe.db.sql(
		"""
		SELECT DISTINCT fc.parent AS folio
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		WHERE fc.reservation = %(res)s
		   OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s)
		UNION
		SELECT name AS folio FROM `tabFolio` WHERE reservation = %(res)s
		""",
		{"res": res_name},
		as_dict=True,
	)
	folios = sorted({r["folio"] for r in rows if r.get("folio")} | {f for f in extra_folios if f})
	_lock_folio_scope(reservations=[res_name], folios=folios, lock_groups=True)
	return folios


def _build_token(res_name: str, win_start: date, win_end: date, bd_str: str, entries: list[dict]) -> str:
	"""Deterministic sha256 over reservation, window, business_date and each affected line."""
	rows_sig = [
		[
			e["folio"],
			e["name"],
			e["night"],
			_dec_str(e["amount"]),
			_dec_str(e["tax"]),
			1 if e["closed"] else 0,
		]
		for e in sorted(entries, key=lambda item: (item["folio"], item["name"]))
	]
	payload = {
		"v": 1,
		"reservation": res_name,
		"window": [str(win_start), str(win_end)],
		"business_date": bd_str,
		"rows": rows_sig,
	}
	raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
	return hashlib.sha256(raw).hexdigest()


def _money_out(val: Decimal, places: int):
	from kamra.ledger import _round_currency

	return _round_currency(val, places)


def plan(res, check_in, check_out, *, lock: bool = False) -> dict | None:
	"""Night charges of this stay outside the new window, across every folio.

	Reads only. Returns None when there is nothing outside the window.
	"""
	from kamra.business_date import get_business_date
	from kamra.folio import _line_tax
	from kamra.ledger import _currency_places

	if isinstance(res, str):
		res = frappe.get_doc("Reservation", res, for_update=lock)
	win_start, win_end = window(check_in, check_out)
	bd = getdate(get_business_date(res.property))
	bd_str = str(bd)
	places = _currency_places(res.property)
	unit = Decimal(10) ** -places

	all_rows = _load_stay_charges(res.name, lock=lock)
	entries: list[dict] = []
	manual_notices: list[dict] = []
	discount_notices: dict[tuple[str, str], Decimal] = defaultdict(Decimal)

	for row in all_rows:
		ct = row.get("charge_type") or ""
		if ct in ("Discount", "Allowance"):
			amt = _dec(row.get("amount"))
			tax = _line_tax(row, amt)
			discount_notices[(row.folio, ct)] += amt + tax
			continue

		if not cint(row.get("auto_posted")) and row.get("stay_date"):
			manual_night = getdate(row.get("stay_date"))
			if manual_night < win_start or manual_night >= win_end:
				amt = _dec(row.get("amount"))
				tax = _line_tax(row, amt)
				manual_notices.append({
					"code": "manual_charge_outside_stay",
					"folio": row.folio,
					"charge": row.name,
					"charge_type": ct,
					"stay_date": str(manual_night),
					"total": _money_out(_quantize(amt + tax, unit), places),
					"message": _(
						"A manually posted charge ({0}) falls outside the new stay dates and will not be reversed automatically."
					).format(ct),
				})
			continue

		night = _classify_night_charge(row)
		if night is None:
			continue
		if win_start <= night < win_end:
			continue

		amt = _dec(row.get("amount"))
		tax = _line_tax(row, amt)
		total = amt + tax
		closed = _is_folio_closed_or_invoiced(row)
		shared = bool(
			row.get("share_room")
			or row.get("share_group")
			or row.get("share_snapshot")
			or res.get("share_group_id")
		)
		entries.append({
			"name": row.name,
			"folio": row.folio,
			"window_no": cint(row.get("window_no") or 1),
			"payee": _payee_label(row),
			"charge_type": ct,
			"night": str(night),
			"night_date": night,
			"state": "audited" if night < bd else "unconsumed",
			"amount": amt,
			"tax": tax,
			"total": total,
			"closed": closed,
			"shared": shared,
			"invoice_number": row.get("invoice_number") or "",
			"sales_invoice": row.get("sales_invoice") or "",
			"idempotency_key": row.get("idempotency_key") or "",
			"folio_balance": _dec(row.get("folio_balance")),
		})

	if not entries:
		return None

	nights_map: dict[str, dict] = {}
	by_folio_map: dict[str, dict] = {}
	blocked: list[dict] = []
	total_credit = Decimal(0)
	has_audited = False

	for e in sorted(entries, key=lambda item: (item["night"], item["folio"], item["name"])):
		total_credit += e["total"]
		if e["state"] == "audited":
			has_audited = True

		night_bucket = nights_map.setdefault(
			e["night"],
			{"date": e["night"], "state": e["state"], "total": Decimal(0), "lines": []},
		)
		night_bucket["total"] += e["total"]
		night_bucket["lines"].append({
			"name": e["name"],
			"folio": e["folio"],
			"window_no": e["window_no"],
			"payee": e["payee"],
			"charge_type": e["charge_type"],
			"total": _money_out(_quantize(e["total"], unit), places),
			"idempotency_key": e["idempotency_key"],
		})

		f_bucket = by_folio_map.setdefault(
			e["folio"],
			{
				"folio": e["folio"],
				"credit": Decimal(0),
				"balance_before": e["folio_balance"],
				"rows": [],
			},
		)
		f_bucket["credit"] += e["total"]
		f_bucket["rows"].append(e["name"])

		if e["closed"]:
			blocked.append({
				"code": "KMR-STAY-003",
				"reason": "closed_folio",
				"folio": e["folio"],
				"invoice_number": e["invoice_number"] or e["sales_invoice"],
				"is_erp_invoice": bool(e["sales_invoice"]),
				"night": e["night"],
				"line": e["name"],
				"amount": _money_out(_quantize(e["total"], unit), places),
			})
		elif e["shared"]:
			blocked.append({
				"code": "KMR-STAY-004",
				"reason": "shared_night",
				"folio": e["folio"],
				"night": e["night"],
				"line": e["name"],
				"amount": _money_out(_quantize(e["total"], unit), places),
			})

	nights_out = [
		{
			"date": n["date"],
			"state": n["state"],
			"total": _money_out(_quantize(n["total"], unit), places),
			"lines": n["lines"],
		}
		for n in nights_map.values()
	]

	by_folio_out = []
	for fname in sorted(by_folio_map):
		fb = by_folio_map[fname]
		credit_q = _quantize(fb["credit"], unit)
		bal_before = _quantize(fb["balance_before"], unit)
		bal_after = _quantize(bal_before - credit_q, unit)
		refund_due = max(Decimal(0), -bal_after)
		by_folio_out.append({
			"folio": fname,
			"credit": _money_out(credit_q, places),
			"balance_before": _money_out(bal_before, places),
			"balance_after": _money_out(bal_after, places),
			"refund_due": _money_out(refund_due, places),
		})

	notices = list(manual_notices)
	for (fname, ct), dtotal in sorted(discount_notices.items()):
		notices.append({
			"code": "review_discount_or_allowance",
			"folio": fname,
			"charge_type": ct,
			"total": _money_out(_quantize(dtotal, unit), places),
			"message": _(
				"This folio has a Discount or Allowance ({0}) that may have been given for the longer stay. Review it after changing the dates."
			).format(ct),
		})

	cashier_pin_req = bool(cint(frappe.db.get_value("Property", res.property, "require_cashier_pin")))
	token = _build_token(res.name, win_start, win_end, bd_str, entries)

	return {
		"v": 1,
		"token": token,
		"business_date": bd_str,
		"nights": nights_out,
		"credit_total": _money_out(_quantize(total_credit, unit), places),
		"by_folio": by_folio_out,
		"blocked": blocked,
		"requires": {
			"confirm": True,
			"cashier_pin": cashier_pin_req,
			"supervisor": has_audited,
		},
		"notices": notices,
	}


def _can_read_folio(folio_name: str) -> bool:
	try:
		return bool(frappe.has_permission("Folio", "read", doc=folio_name))
	except Exception:
		return False


def _throw_refusal(code: str, message: str, *, stage: str, recoverable: bool,
                   next_steps: list[dict] | None = None):
	"""Raise StayWindowError with additive ADR-0058 siteops.refusal/v2 payload."""
	payload = {
		"v": 2,
		"code": code,
		"message": message,
		"stage": stage,
		"recoverable": bool(recoverable),
	}
	if recoverable and next_steps:
		bounded = []
		for step in next_steps[:8]:
			args = step.get("args") if isinstance(step.get("args"), dict) else {}
			if len(json.dumps(args, separators=(",", ":")).encode("utf-8")) > 2048:
				bounded = []
				break
			clean = {"tool": str(step["tool"]), "args": args}
			for key in ("label", "reason", "effect"):
				if step.get(key):
					clean[key] = str(step[key])[:140]
			bounded.append(clean)
		if bounded:
			payload["next"] = bounded

	resp = getattr(frappe.local, "response", None)
	if isinstance(resp, dict):
		resp["refusal"] = payload
	frappe.throw(f"{code}: {message}", exc=StayWindowError, title=_("Billed nights"))


def guard(doc) -> None:
	"""Reservation.validate hook: enforce invariant I1 and stage verified plan on doc.flags."""
	if doc.is_new():
		return
	if doc.status not in _ACTIVE_STATUSES:
		return
	prev = doc.get_doc_before_save()
	if not prev or not prev.get("check_in_date") or not prev.get("check_out_date"):
		return
	if not doc.get("check_in_date") or not doc.get("check_out_date"):
		return
	old_win = window(prev.check_in_date, prev.check_out_date)
	new_win = window(doc.check_in_date, doc.check_out_date)
	if old_win == new_win:
		return

	# Always lock before re-planning on a date change so concurrent advance-bill
	# or folio-close transactions serialize cleanly (I1 / K1-27).
	lock_stay_folios(doc.name)
	p = plan(doc, doc.check_in_date, doc.check_out_date, lock=True)
	if not p:
		return

	# Direct Desk / REST save bypassing governed Amend stay / Early departure
	if not doc.flags.get("stay_reversal_path"):
		_throw_refusal(
			"KMR-STAY-005",
			_("Use Amend stay to change dates on a stay with billed nights."),
			stage="controller_validate",
			recoverable=True,
			next_steps=[{
				"tool": "amend_stay_preview",
				"args": {
					"reservation": doc.name,
					"check_in_date": str(getdate(doc.check_in_date)),
					"check_out_date": str(getdate(doc.check_out_date)),
				},
				"label": "Preview date change",
			}],
		)

	from kamra.ledger import _format_currency_amount

	# Blocked folios (closed/invoiced KMR-STAY-003, or shared nights KMR-STAY-004 in K-S1)
	if p["blocked"]:
		closed_block = next((b for b in p["blocked"] if b["code"] == "KMR-STAY-003"), None)
		if closed_block:
			fname = closed_block["folio"]
			if _can_read_folio(fname):
				amt_text = _format_currency_amount(doc.property, closed_block["amount"])
				if closed_block.get("invoice_number"):
					msg = _(
						"The night of {0} is on invoice {1}, which is already issued. Credit {2} on that invoice first, then change the dates."
					).format(closed_block["night"], closed_block["invoice_number"], amt_text)
				else:
					msg = _(
						"The night of {0} is on folio {1}, which is already closed. Credit {2} first, then change the dates."
					).format(closed_block["night"], fname, amt_text)
				_throw_refusal(
					"KMR-STAY-003",
					msg,
					stage="workflow_state",
					recoverable=True,
					next_steps=[{
						"tool": "issue_credit_note",
						"args": {"folio": fname, "amount": closed_block["amount"]},
						"label": "Issue credit note",
					}],
				)
			# Neutral denial when caller lacks read permission on the blocked folio (ADR-0058)
			_throw_refusal(
				"KMR-STAY-003",
				_("A billed night outside the new dates is on a closed or invoiced folio and cannot be changed automatically."),
				stage="workflow_state",
				recoverable=False,
			)

		shared_block = p["blocked"][0]
		_throw_refusal(
			"KMR-STAY-004",
			_(
				"The night of {0} is on a shared room bill and cannot be reversed automatically here. Adjust the shared bill first."
			).format(shared_block["night"]),
			stage="workflow_state",
			recoverable=True,
		)

	# Audited nights (K-S1 refuses; K-S2 adds governed Finance/Hotel Admin sign-off)
	audited_night = next((n for n in p["nights"] if n["state"] == "audited"), None)
	if audited_night:
		from kamra.approval_policy import is_agent_origin

		agent = bool(is_agent_origin())
		_throw_refusal(
			"KMR-STAY-002",
			_("The night of {0} is already closed. A Finance or Hotel Admin user must sign this off.").format(
				audited_night["date"]
			),
			stage="controller_validate",
			recoverable=not agent,
		)

	# Confirmation token check (KMR-STAY-001)
	req = doc.flags.get("stay_reversal") or {}
	given_token = (req.get("token") or "").strip()
	if not given_token:
		dates_label = ", ".join(n["date"] for n in p["nights"])
		amt_text = _format_currency_amount(doc.property, p["credit_total"])
		_throw_refusal(
			"KMR-STAY-001",
			_("Billed nights to credit: {0} ({1}). Check the credit of {2}, then confirm.").format(
				len(p["nights"]), dates_label, amt_text
			),
			stage="controller_validate",
			recoverable=True,
			next_steps=[{
				"tool": "amend_stay_preview",
				"args": {
					"reservation": doc.name,
					"check_in_date": str(getdate(doc.check_in_date)),
					"check_out_date": str(getdate(doc.check_out_date)),
				},
				"label": "Preview billed nights",
			}],
		)

	if given_token != p["token"]:
		_throw_refusal(
			"KMR-STAY-001",
			_("The bill changed. Check the credit again before you confirm."),
			stage="optimistic_lock_conflict",
			recoverable=True,
			next_steps=[{
				"tool": "amend_stay_preview",
				"args": {
					"reservation": doc.name,
					"check_in_date": str(getdate(doc.check_in_date)),
					"check_out_date": str(getdate(doc.check_out_date)),
				},
				"label": "Refresh preview",
			}],
		)

	doc.flags.kamra_stay_reversal_plan = {
		"plan": p,
		"old_window": [str(old_win[0]), str(old_win[1])],
		"new_window": [str(new_win[0]), str(new_win[1])],
		"reason": (req.get("reason") or "").strip() or _("Stay shortened: unused billed night reversed"),
		"approver": req.get("approver"),
	}


def apply(doc) -> dict | None:
	"""Reservation.on_update hook: post the exact reversal plan verified by guard()."""
	staged = doc.flags.pop("kamra_stay_reversal_plan", None)
	if not staged:
		return None

	from kamra.folio import void_charges
	from kamra.packages import _adjust_provision
	from kamra.savings import log_action

	p = staged["plan"]
	reason = staged["reason"]
	approver = staged.get("approver")

	rows_by_folio: dict[str, list[dict]] = defaultdict(list)
	for night in p["nights"]:
		for line in night["lines"]:
			rows_by_folio[line["folio"]].append(line)

	reversal_pairs: list[dict] = []
	pkg_keys: list[str] = []

	# 1. Batch-void once per folio in canonical folio-name order
	for fname in sorted(rows_by_folio):
		lines = rows_by_folio[fname]
		folio_doc = frappe.get_doc("Folio", fname, for_update=True)
		res_batch = void_charges(folio_doc, [line["name"] for line in lines], reason)
		for item in res_batch["reversals"]:
			reversal_pairs.append({
				"folio": fname,
				"original": item["original"],
				"reversal": item["reversal"],
			})
		for line in lines:
			key = line.get("idempotency_key") or ""
			if key.startswith("pkg:") and ":room:" not in key:
				pkg_keys.append(key)

	# 2. Withdraw package allowances tied to reversed pkg: element rows (§8.1)
	withdrawn_allowances: list[str] = []
	for key in dict.fromkeys(pkg_keys):
		row_name = frappe.db.get_value(
			"Reservation Package Allowance",
			{"reservation": doc.name, "idempotency_key": key},
			"name",
			for_update=True,
		)
		if not row_name:
			continue
		allowance = frappe.get_doc("Reservation Package Allowance", row_name, for_update=True)
		if allowance.status == "Settled":
			continue
		_adjust_provision(doc, allowance, 0, void=True)
		withdrawn_allowances.append(allowance.name)

	# 3. Strict audit log row (§9.3 / K1-26)
	nights_list = [n["date"] for n in p["nights"]]
	snapshot = {
		"old_window": staged["old_window"],
		"new_window": staged["new_window"],
		"business_date": p["business_date"],
		"token": p["token"],
		"nights": nights_list,
		"credit_total": p["credit_total"],
		"by_folio": p["by_folio"],
		"reversals": reversal_pairs,
		"withdrawn_allowances": withdrawn_allowances,
	}
	log_action(
		"stay_charges_reversed",
		"Reservation",
		doc.name,
		doc.property,
		rationale=(
			f"Reversed {len(nights_list)} unused billed night(s) "
			f"({', '.join(nights_list)}) after stay window changed "
			f"{staged['old_window'][0]}..{staged['old_window'][1]} -> "
			f"{staged['new_window'][0]}..{staged['new_window'][1]}; "
			f"credit {p['credit_total']}: {reason}"
		),
		approver=approver,
		after_snapshot=snapshot,
		strict=True,
	)

	result = {
		"nights": nights_list,
		"credit_total": p["credit_total"],
		"by_folio": p["by_folio"],
		"reversals": reversal_pairs,
		"withdrawn_allowances": withdrawn_allowances,
	}
	doc.flags.kamra_stay_reversal_result = result
	return result
