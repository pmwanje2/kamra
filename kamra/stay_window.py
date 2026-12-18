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
import sys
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
_INACTIVE_SHARE_STATUSES = frozenset(("Cancelled", "No Show", "Checked Out"))
_NIGHTLY_FIXED_RE = re.compile(r":(\d{4}-\d{2}-\d{2})$")
_DEFAULT_NOT_VOIDED = (
	"(IFNULL(fc.reversal_of, '') = '' AND NOT EXISTS "
	"(SELECT 1 FROM `tabFolio Charge` v WHERE v.parent = fc.parent AND v.reversal_of = fc.name))"
)


def _fallback_line_tax(row, amt: Decimal) -> Decimal:
	if cint(row.get("tax_as_posted")):
		return _dec(row.get("gst_amount"))
	return amt * _dec(row.get("gst_rate")) / Decimal(100)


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


def is_pure_extension(old_in, old_out, new_in, new_out) -> bool:
	"""True when the new window fully covers the prior window (extension or unchanged dates).

	A pure extension cannot strand any stay night outside the new window.
	"""
	if not old_in or not old_out or not new_in or not new_out:
		return False
	old_w = window(old_in, old_out)
	new_w = window(new_in, new_out)
	return new_w[0] <= old_w[0] and new_w[1] >= old_w[1]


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
	# 1. Nightly fixed charge (fc:<res>:<row>:YYYY-MM-DD)
	m = _NIGHTLY_FIXED_RE.search(fc_key)
	if m:
		return getdate(m.group(1))
	# 2. Package element (pkg:*) with stay_date set — checked BEFORE _EXCLUDED_CHARGE_TYPES
	#    because stock package code 1400 carries charge_type == "Allowance" (ledger.py:77).
	if idem.startswith("pkg:") and row.get("stay_date"):
		return getdate(row.get("stay_date"))
	ct = row.get("charge_type") or ""
	if ct in _EXCLUDED_CHARGE_TYPES:
		return None
	# 3. Core nightly charge types
	if ct in _CORE_NIGHT_TYPES:
		night = row.get("stay_date") or row.get("posting_date")
		return getdate(night) if night else None
	# 4. Rate Adjustment pinned to a night
	if ct == "Rate Adjustment" and row.get("stay_date"):
		return getdate(row.get("stay_date"))
	return None


_SNAPSHOT_CONFLICT_CODES = frozenset({1020, 1205, 1213})


def _is_db_conflict(exc: Exception, _seen: set[int] | None = None) -> bool:
	"""True for MariaDB transaction-aborting errors (1020/1205/1213) or Frappe lock/timeout/timestamp errors."""
	if exc is None:
		return False
	if _seen is None:
		_seen = set()
	oid = id(exc)
	if oid in _seen:
		return False
	_seen.add(oid)
	for attr in ("QueryDeadlockError", "QueryTimeoutError", "TimestampMismatchError"):
		cls = getattr(frappe, attr, None)
		if isinstance(cls, type) and isinstance(exc, cls):
			return True
	args = getattr(exc, "args", ())
	if args:
		first = args[0]
		if isinstance(first, int) and first in _SNAPSHOT_CONFLICT_CODES:
			return True
		if isinstance(first, BaseException) and _is_db_conflict(first, _seen):
			return True
	cause = getattr(exc, "__cause__", None)
	if isinstance(cause, BaseException) and _is_db_conflict(cause, _seen):
		return True
	return "Record has changed since last read" in str(exc)


def is_audited_night_charge(row, business_date) -> date | None:
	"""Return the audited night date if ``row`` is a night charge whose stay_date AND
	posting_date are both strictly before ``business_date`` (§9.2 / F3), else None.

	Same-day postings (posting_date >= business_date, including late-posted past nights)
	and unconsumed future/today nights (stay_date >= business_date) return None so Front
	Desk can still correct same-day mistakes and unconsumed advance-billed nights.
	"""
	if not row:
		return None
	night = _classify_night_charge(row)
	if night is None:
		if not (row.get("native_pos_order") or row.get("source_ref")):
			ct = row.get("charge_type") or ""
			if ct in _CORE_NIGHT_TYPES:
				raw_night = row.get("stay_date") or row.get("posting_date")
				night = getdate(raw_night) if raw_night else None
			elif ct == "Rate Adjustment" and row.get("stay_date"):
				night = getdate(row.get("stay_date"))
	if night is None:
		return None
	posting = row.get("posting_date")
	if not posting:
		return None
	bd = getdate(business_date)
	if night < bd and getdate(posting) < bd:
		return night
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


def _discover_folios_for_reservations(res_names, *, prop: str | None = None, extra_folios=()) -> list[str]:
	"""Plain non-locking discovery of folios carrying lines for any reservation in res_names.

	Never takes FOR UPDATE locks on tabFolio Charge or unindexed columns so
	other hotels' transactions are never blocked.
	"""
	names = sorted({r for r in (res_names or ()) if r})
	if not names:
		return sorted({f for f in extra_folios if f})
	if len(names) == 1:
		res_name = names[0]
		if prop:
			rows = frappe.db.sql(
				"""
				SELECT DISTINCT fc.parent AS folio
				FROM `tabFolio Charge` fc
				JOIN `tabFolio` f ON f.name = fc.parent
				WHERE f.property = %(prop)s AND fc.reservation = %(res)s
				UNION
				SELECT name AS folio FROM `tabFolio` WHERE reservation = %(res)s
				""",
				{"res": res_name, "prop": prop},
				as_dict=True,
			)
		else:
			rows = frappe.db.sql(
				"""
				SELECT DISTINCT fc.parent AS folio
				FROM `tabFolio Charge` fc
				WHERE fc.reservation = %(res)s
				UNION
				SELECT name AS folio FROM `tabFolio` WHERE reservation = %(res)s
				""",
				{"res": res_name},
				as_dict=True,
			)
	else:
		if prop:
			rows = frappe.db.sql(
				"""
				SELECT DISTINCT fc.parent AS folio
				FROM `tabFolio Charge` fc
				JOIN `tabFolio` f ON f.name = fc.parent
				WHERE f.property = %(prop)s AND fc.reservation IN %(res_list)s
				UNION
				SELECT name AS folio FROM `tabFolio` WHERE reservation IN %(res_list)s
				""",
				{"res_list": tuple(names), "prop": prop},
				as_dict=True,
			)
		else:
			rows = frappe.db.sql(
				"""
				SELECT DISTINCT fc.parent AS folio
				FROM `tabFolio Charge` fc
				WHERE fc.reservation IN %(res_list)s
				UNION
				SELECT name AS folio FROM `tabFolio` WHERE reservation IN %(res_list)s
				""",
				{"res_list": tuple(names)},
				as_dict=True,
			)
	found: set[str] = set()
	for r in rows or ():
		fname = r.get("folio") if isinstance(r, dict) else (r[0] if isinstance(r, (tuple, list)) and r else None)
		if isinstance(fname, str) and fname:
			found.add(fname)
	return sorted(found | {f for f in extra_folios if f})


def _discover_stay_folios(res_name: str, *, prop: str | None = None, extra_folios=()) -> list[str]:
	return _discover_folios_for_reservations([res_name], prop=prop, extra_folios=extra_folios)


def _load_co_sharer_charges(
	peer_names: list[str],
	nights: set[date],
	*,
	folios=None,
	lock: bool = False,
	prop: str | None = None,
) -> list:
	"""Load standing auto-posted Room & Room Levy charges of co-sharers on ``nights``."""
	peers = sorted({p for p in (peer_names or ()) if p})
	if not peers or not nights:
		return []

	import kamra.folio as folio_mod

	not_voided = getattr(folio_mod, "NOT_VOIDED", _DEFAULT_NOT_VOIDED)
	sales_inv_fn = getattr(folio_mod, "sales_invoice_field", lambda: [])

	target_folios = (
		sorted({f for f in folios if f})
		if folios is not None
		else _discover_folios_for_reservations(peers, prop=prop)
	)
	if not target_folios:
		return []

	get_meta = getattr(frappe, "get_meta", None)
	has_source_ref = bool(get_meta and get_meta("Folio Charge").has_field("source_ref"))
	source_ref_col = "fc.source_ref" if has_source_ref else "NULL AS source_ref"
	sales_inv_col = "f.sales_invoice" if sales_inv_fn() else "NULL AS sales_invoice"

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
		WHERE fc.parent IN %(folios)s
		  AND (fc.reservation IN %(res_list)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation IN %(res_list)s))
		  AND fc.auto_posted = 1
		  AND (fc.charge_type IN ('Room', 'Room Levy')
		       OR (fc.charge_type = 'Rate Adjustment' AND fc.stay_date IS NOT NULL))
		  AND {not_voided}
		ORDER BY f.name ASC, fc.idx ASC, fc.name ASC
	""" + (" FOR UPDATE" if lock else "")
	rows = frappe.db.sql(sql, {"res_list": tuple(peers), "folios": tuple(target_folios)}, as_dict=True)
	out = []
	for row in rows or ():
		if not cint(row.get("auto_posted")):
			continue
		if row.get("native_pos_order") or row.get("source_ref"):
			continue
		ct = row.get("charge_type") or ""
		if ct in ("Room", "Room Levy"):
			night_val = row.get("stay_date") or row.get("posting_date")
		elif ct == "Rate Adjustment" and row.get("stay_date"):
			night_val = row.get("stay_date")
		else:
			continue
		if not night_val:
			continue
		if getdate(night_val) in nights:
			out.append(row)
	return out


def _load_stay_charges(res_name: str, *, folios=None, lock: bool = False, prop: str | None = None) -> list:
	"""Load live (NOT_VOIDED) folio charges belonging to res_name across its folios.

	Always scopes by indexed ``fc.parent IN %(folios)s`` so ``FOR UPDATE`` locks
	only this stay's folio rows, never scanning or locking other hotels' charges.
	"""
	import kamra.folio as folio_mod

	not_voided = getattr(folio_mod, "NOT_VOIDED", _DEFAULT_NOT_VOIDED)
	sales_inv_fn = getattr(folio_mod, "sales_invoice_field", lambda: [])

	target_folios = (
		sorted({f for f in folios if f})
		if folios is not None
		else _discover_stay_folios(res_name, prop=prop)
	)
	if not target_folios:
		return []

	get_meta = getattr(frappe, "get_meta", None)
	has_source_ref = bool(get_meta and get_meta("Folio Charge").has_field("source_ref"))
	source_ref_col = "fc.source_ref" if has_source_ref else "NULL AS source_ref"
	sales_inv_col = "f.sales_invoice" if sales_inv_fn() else "NULL AS sales_invoice"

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
		WHERE fc.parent IN %(folios)s
		  AND (fc.reservation = %(res)s
		       OR (IFNULL(fc.reservation, '') = '' AND f.reservation = %(res)s))
		  AND {not_voided}
		ORDER BY f.name ASC, fc.idx ASC, fc.name ASC
	""" + (" FOR UPDATE" if lock else "")
	return frappe.db.sql(sql, {"res": res_name, "folios": tuple(target_folios)}, as_dict=True)


def _share_member_names(res_name: str, *, prop: str | None = None, share_group: str | None = None) -> list[str]:
	if not share_group:
		res_info = frappe.db.get_value("Reservation", res_name, ["property", "share_group_id"], as_dict=True)
		if isinstance(res_info, dict):
			prop = prop or res_info.get("property")
			share_group = res_info.get("share_group_id")
	if not share_group or not prop:
		return [res_name]
	try:
		from kamra.shares import share_group_members
		members = share_group_members(frappe._dict(name=res_name, property=prop, share_group_id=share_group))
	except ImportError:
		members = []
	names = {res_name}
	for m in members or ():
		mname = m.get("name") if isinstance(m, dict) else getattr(m, "name", None)
		mstatus = (m.get("status") if isinstance(m, dict) else getattr(m, "status", "")) or ""
		if mname and mstatus not in _INACTIVE_SHARE_STATUSES:
			names.add(mname)
	return sorted(names)


def lock_stay_folios(
	res_name: str,
	*,
	prop: str | None = None,
	extra_folios=(),
	lock_inventory: bool = True,
	share_group: str | None = None,
) -> list[str]:
	"""Lock Reservation(s), Group Booking, and every Folio carrying lines of this stay
	(and co-sharers when shared) in canonical _lock_folio_scope order."""
	from kamra.api import _lock_folio_scope

	res_names = _share_member_names(res_name, prop=prop, share_group=share_group)
	if len(res_names) > 1 and lock_inventory and prop:
		try:
			from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
		except ImportError:
			lock_property_for_inventory = None
		if callable(lock_property_for_inventory):
			lock_property_for_inventory(prop)
	folios = _discover_folios_for_reservations(res_names, prop=prop, extra_folios=extra_folios)
	_lock_folio_scope(reservations=res_names, folios=folios, lock_groups=True)
	# Re-discover after acquiring Reservation lock(s) in case a concurrent writer
	# (e.g. force_advance_bill) opened a new folio right before our lock wait.
	after = _discover_folios_for_reservations(res_names, prop=prop, extra_folios=folios)
	if set(after) - set(folios):
		_lock_folio_scope(reservations=res_names, folios=after, lock_groups=True)
		return after
	return folios


def _build_token(res_name: str, win_start: date, win_end: date, bd_str: str,
                 entries: list[dict], *, overages: list[tuple[str, str]] = (),
                 reposts: list[tuple[str, str, str]] = (),
                 credit_notes: list[tuple[str, str, str]] = ()) -> str:
	"""Deterministic sha256 over reservation, window, business_date, affected lines,
	package overages, moved boundary add-ons, and ERP credit-note coverage."""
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
	if overages:
		payload["overages"] = sorted(list(pair) for pair in overages)
	if reposts:
		payload["reposts"] = sorted(list(triple) for triple in reposts)
	if credit_notes:
		payload["credit_notes"] = sorted(list(triple) for triple in credit_notes)
	raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
	return hashlib.sha256(raw).hexdigest()


def _other_stays_orphaned_gross_on_folio(
	folio_name: str,
	exclude_res_name: str,
	*,
	exclude_names=(),
	lock: bool = False,
	line_tax_fn=_fallback_line_tax,
) -> Decimal:
	"""Sum gross of standing night charges on ``folio_name`` belonging to OTHER reservations
	whose service night already lies outside that reservation's current stay window, or whose
	reservation is Cancelled or No Show (all standing night charges treated as orphaned,
	failing closed so one credit note on a shared folio cannot settle two stays).

	When ``lock=True``, locks only ``tabFolio Charge`` rows on this already-locked folio and
	reads ``tabReservation`` dates/status in a separate non-locking query so lock order
	(Property -> Reservations -> Group -> Folios) is never violated.
	"""
	if not folio_name:
		return Decimal(0)

	import kamra.folio as folio_mod

	not_voided = getattr(folio_mod, "NOT_VOIDED", _DEFAULT_NOT_VOIDED)
	get_meta = getattr(frappe, "get_meta", None)
	has_source_ref = bool(get_meta and get_meta("Folio Charge").has_field("source_ref"))
	source_ref_col = "fc.source_ref" if has_source_ref else "NULL AS source_ref"

	folio_res = frappe.db.get_value("Folio", folio_name, "reservation") or ""
	sql = f"""
		SELECT
			fc.name, fc.parent AS folio, fc.posting_date, fc.stay_date,
			fc.charge_type, fc.amount, fc.gst_rate, fc.gst_amount,
			fc.tax_as_posted, fc.total, fc.auto_posted,
			fc.idempotency_key, fc.fixed_charge_key,
			fc.native_pos_order, {source_ref_col},
			fc.reservation AS line_reservation
		FROM `tabFolio Charge` fc
		WHERE fc.parent = %(folio)s
		  AND fc.auto_posted = 1
		  AND {not_voided}
		ORDER BY fc.idx ASC, fc.name ASC
	""" + (" FOR UPDATE" if lock else "")
	rows = frappe.db.sql(sql, {"folio": folio_name}, as_dict=True)
	excluded = set(exclude_names or ())

	candidate_rows = []
	other_res_names: set[str] = set()
	for row in rows or ():
		if not isinstance(row, dict):
			continue
		if row.get("name") in excluded:
			continue
		other_res = row.get("line_reservation") or row.get("other_reservation") or folio_res
		if not other_res or other_res == exclude_res_name:
			continue
		candidate_rows.append((other_res, row))
		other_res_names.add(other_res)

	if not candidate_rows:
		return Decimal(0)

	res_rows = frappe.db.sql(
		"""
		SELECT name, check_in_date, check_out_date, status
		FROM `tabReservation`
		WHERE name IN %(names)s
		""",
		{"names": tuple(sorted(other_res_names))},
		as_dict=True,
	)
	res_meta = {
		r["name"]: r for r in (res_rows or ()) if isinstance(r, dict) and r.get("name")
	}

	total = Decimal(0)
	for other_res, row in candidate_rows:
		meta = res_meta.get(other_res)
		if not meta:
			continue
		night = _classify_night_charge(row)
		if night is None:
			continue
		status = (meta.get("status") or "").strip()
		if status not in ("Cancelled", "No Show"):
			other_in = meta.get("check_in_date")
			other_out = meta.get("check_out_date")
			if not other_in or not other_out:
				continue
			o_start, o_end = window(other_in, other_out)
			if o_start <= night < o_end:
				continue
		amt = _dec(row.get("amount"))
		total += amt + line_tax_fn(row, amt)
	return total


def _erp_credit_note_coverage(
	folio_row: dict,
	prop: str,
	required_gross: Decimal,
	unit: Decimal,
	*,
	lock: bool = False,
) -> dict:
	"""Check whether submitted ERPNext return credit notes cover ``required_gross`` (§6.2)."""
	sinv = folio_row.get("sales_invoice") or ""
	if not sinv or not frappe.db.exists("DocType", "Sales Invoice"):
		return {"covered": False, "credited_amount": Decimal(0), "credit_notes": [], "sales_invoice": None}

	import kamra.folio as folio_mod

	req_q = _quantize(required_gross, unit)

	can_read_sinv = False
	pos = None
	if frappe.has_permission("Sales Invoice", ptype="read"):
		can_read_sinv = True
		positions_fn = getattr(folio_mod, "credit_note_positions", None)
		if callable(positions_fn):
			positions = positions_fn(
				[folio_row],
				prop,
				read_note_numbers=True,
				for_update=lock,
				require_complete=lock,
			)
			if positions:
				pos = positions[0]

	if not pos:
		return {
			"covered": False,
			"credited_amount": Decimal(0),
			"credit_notes": [],
			"sales_invoice": sinv,
			"unreadable_credit_notes": not can_read_sinv,
		}

	credited = _quantize(_dec(pos.get("credited_amount")), unit)
	notes = [str(n) for n in (pos.get("credit_notes") or []) if n]
	covered = bool(notes and credited >= req_q and req_q > 0)
	return {
		"covered": covered,
		"credited_amount": credited,
		"credit_notes": sorted(notes),
		"sales_invoice": pos.get("sales_invoice") or sinv,
	}


def _money_out(val: Decimal, places: int):
	from kamra.ledger import _round_currency

	return _round_currency(val, places)


def audited_approvers_for(prop: str, *, caller: str | None = None) -> list[dict]:
	"""Return eligible Finance or Hotel Admin approvers for audited-night sign-off at ``prop``.

	Always uses roles=("Finance", "Hotel Admin") with apply_floor_role_policy=False so
	System Manager-only users and Administrator/Guest are never offered. Includes ``caller``
	when ``caller`` holds Finance or Hotel Admin unless the horizontal DoA floor bridge
	blocks self-signoff.
	"""
	if not prop:
		return []
	if "kamra.authz" not in sys.modules and not callable(getattr(frappe, "get_all", None)):
		return []
	try:
		from kamra import authz
	except ImportError:
		return []
	supervisors_fn = getattr(authz, "supervisors_for", None)
	if not callable(supervisors_fn):
		return []
	bridge_fn = getattr(authz, "doa_floor_bridge_active", None)
	bridge_active = bool(bridge_fn()) if callable(bridge_fn) else False
	effective_caller = caller if caller is not None else getattr(getattr(frappe, "session", None), "user", None)
	exclude = effective_caller if (bridge_active and effective_caller) else None
	return list(
		supervisors_fn(
			prop,
			roles=("Finance", "Hotel Admin"),
			exclude=exclude,
			include_pin_status=True,
			apply_floor_role_policy=False,
		)
		or []
	)


def plan(
	res,
	check_in,
	check_out,
	*,
	lock: bool = False,
	folios=None,
	old_check_in=None,
	old_check_out=None,
	allow_credit_note_settlement: bool = True,
	include_approvers: bool = True,
) -> dict | None:
	"""Night charges of this stay (and co-sharers on unconsumed shared nights)
	outside the new window, across every folio.

	Reads only. Returns None when there is nothing outside the window and no block.
	"""
	import kamra.folio as folio_mod
	from kamra.business_date import get_business_date
	from kamra.ledger import _currency_places, _format_currency_amount

	_line_tax = getattr(folio_mod, "_line_tax", _fallback_line_tax)
	open_line_target = getattr(folio_mod, "open_line_target", None)

	if isinstance(res, str):
		res = frappe.get_doc("Reservation", res, for_update=lock)
	win_start, win_end = window(check_in, check_out)
	bd = getdate(get_business_date(res.property))
	bd_str = str(bd)
	places = _currency_places(res.property)
	unit = Decimal(10) ** -places

	orig_in = old_check_in
	orig_out = old_check_out
	if not orig_in or not orig_out:
		prev_doc = res.get_doc_before_save() if hasattr(res, "get_doc_before_save") else None
		if prev_doc and prev_doc.get("check_in_date") and prev_doc.get("check_out_date"):
			orig_in = orig_in or prev_doc.check_in_date
			orig_out = orig_out or prev_doc.check_out_date
		else:
			orig_in = orig_in or res.get("check_in_date")
			orig_out = orig_out or res.get("check_out_date")
	old_win = window(orig_in, orig_out) if (orig_in and orig_out) else None

	all_rows = _load_stay_charges(res.name, folios=folios, lock=lock, prop=res.get("property"))
	entries: list[dict] = []
	manual_notices: list[dict] = []
	discount_notices: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
	blocked: list[dict] = []
	share_group = res.get("share_group_id") or ""

	# K2-05 (§8.2): Shared stay moving check-in later after nights have been posted is unsafe
	# because rounding carry flows chronologically across shared nights.
	if share_group and old_win and win_start > old_win[0]:
		try:
			from kamra.shares import has_posted_share_nights
		except ImportError:
			has_posted_share_nights = None
		if callable(has_posted_share_nights) and has_posted_share_nights(res, lock=lock):
			blocked.append({
				"code": "KMR-STAY-004",
				"reason": "shared_check_in_later",
				"folio": "",
				"night": str(old_win[0]),
				"amount": 0,
			})

	for row in all_rows:
		ct = row.get("charge_type") or ""
		idem = row.get("idempotency_key") or ""
		# Stock package code 1400 carries charge_type == "Allowance" — never misroute pkg: rows into discount notices.
		if ct in ("Discount", "Allowance") and not idem.startswith("pkg:"):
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
			or share_group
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
			"is_co_sharer": False,
			"co_sharer_reservation": "",
			"co_sharer_guest": "",
			"invoice_number": row.get("invoice_number") or "",
			"sales_invoice": row.get("sales_invoice") or "",
			"idempotency_key": idem,
			"folio_balance": _dec(row.get("folio_balance")),
			"folio_grand_total": _dec(row.get("folio_grand_total")),
			"settled_elsewhere": False,
		})

	# K2-01..K2-04 (§8.2): For each unconsumed shared night the leaver gives up, also
	# reverse co-sharers' advance-billed Room & Room Levy lines so night audit re-bills
	# the remaining sharer(s) at the new split. Closed co-sharer folios block KMR-STAY-004.
	co_sharer_summary: dict[tuple[str, str], dict] = {}
	if share_group:
		dropped_nights: set[date] = set()
		if old_win:
			cur = old_win[0]
			while cur < old_win[1]:
				if not (win_start <= cur < win_end):
					dropped_nights.add(cur)
				cur = getdate(add_days(cur, 1))
		shared_nights = {e["night_date"] for e in entries if e["shared"]} | dropped_nights
		unconsumed_shared = {d for d in shared_nights if d >= bd}
		if unconsumed_shared:
			try:
				from kamra.shares import share_group_members
			except ImportError:
				share_group_members = None
			peers = []
			peer_guest_by_res: dict[str, str] = {}
			if callable(share_group_members):
				for m in share_group_members(res, lock=lock) or ():
					mname = m.get("name") if isinstance(m, dict) else getattr(m, "name", None)
					mstatus = (m.get("status") if isinstance(m, dict) else getattr(m, "status", "")) or ""
					if mname and mname != res.name and mstatus not in _INACTIVE_SHARE_STATUSES:
						peers.append(mname)
						peer_guest_by_res[mname] = (
							(m.get("guest_name") if isinstance(m, dict) else getattr(m, "guest_name", "")) or ""
						)
			if peers:
				co_rows = _load_co_sharer_charges(
					peers, unconsumed_shared, folios=folios, lock=lock, prop=res.get("property"),
				)
				existing_names = {e["name"] for e in entries}
				for crow in co_rows:
					if crow.name in existing_names:
						continue
					night = getdate(crow.get("stay_date") or crow.get("posting_date"))
					amt = _dec(crow.get("amount"))
					tax = _line_tax(crow, amt)
					total = amt + tax
					closed = _is_folio_closed_or_invoiced(crow)
					co_res = crow.get("line_reservation") or crow.get("folio_reservation") or ""
					co_guest = crow.get("guest_name") or peer_guest_by_res.get(co_res) or co_res
					if closed:
						blocked.append({
							"code": "KMR-STAY-004",
							"reason": "co_sharer_closed_folio",
							"folio": crow.folio,
							"reservation": co_res,
							"guest_name": co_guest,
							"night": str(night),
							"line": crow.name,
							"amount": _money_out(_quantize(total, unit), places),
							"_amount_dec": total,
						})
						continue
					entries.append({
						"name": crow.name,
						"folio": crow.folio,
						"window_no": cint(crow.get("window_no") or 1),
						"payee": _payee_label(crow),
						"charge_type": crow.get("charge_type") or "",
						"night": str(night),
						"night_date": night,
						"state": "unconsumed",
						"amount": amt,
						"tax": tax,
						"total": total,
						"closed": False,
						"shared": True,
						"is_co_sharer": True,
						"co_sharer_reservation": co_res,
						"co_sharer_guest": co_guest,
						"invoice_number": crow.get("invoice_number") or "",
						"sales_invoice": crow.get("sales_invoice") or "",
						"idempotency_key": crow.get("idempotency_key") or "",
						"folio_balance": _dec(crow.get("folio_balance")),
						"folio_grand_total": _dec(crow.get("folio_grand_total")),
						"settled_elsewhere": False,
					})
					existing_names.add(crow.name)
					cs_bucket = co_sharer_summary.setdefault(
						(co_res, crow.folio),
						{
							"reservation": co_res,
							"guest_name": co_guest,
							"folio": crow.folio,
							"nights": set(),
							"credit": Decimal(0),
						},
					)
					cs_bucket["nights"].add(str(night))
					cs_bucket["credit"] += total

	if not entries and not blocked:
		return None

	# K2-14 / K2-15 (§6.2): Evaluate closed ERPNext-invoiced folios against submitted return credit notes.
	closed_entries_by_folio: dict[str, list[dict]] = defaultdict(list)
	for e in entries:
		if e["closed"]:
			closed_entries_by_folio[e["folio"]].append(e)

	credit_note_by_folio: dict[str, dict] = {}
	unreadable_erp_cn_folios: set[str] = set()
	erp_credit_shortfall_by_folio: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
	credit_note_token_triples: list[tuple[str, str, str]] = []
	has_settled_elsewhere = False
	for fname, f_entries in sorted(closed_entries_by_folio.items()):
		sample = f_entries[0]
		if not allow_credit_note_settlement or not sample.get("sales_invoice"):
			continue
		this_gross = sum((item["total"] for item in f_entries), Decimal(0))
		other_gross = _other_stays_orphaned_gross_on_folio(
			fname,
			res.name,
			exclude_names={item["name"] for item in f_entries},
			lock=lock,
			line_tax_fn=_line_tax,
		)
		req_gross = this_gross + other_gross
		folio_row = {
			"name": fname,
			"folio": fname,
			"sales_invoice": sample["sales_invoice"],
			"balance": float(sample["folio_balance"]),
			"grand_total": float(sample["folio_grand_total"]),
		}
		cov = _erp_credit_note_coverage(
			folio_row, res.property, req_gross, unit, lock=lock,
		)
		if cov["covered"]:
			has_settled_elsewhere = True
			credit_note_by_folio[fname] = cov
			for item in f_entries:
				item["settled_elsewhere"] = True
			for cn in cov["credit_notes"]:
				credit_note_token_triples.append((fname, cn, _dec_str(cov["credited_amount"])))
		elif cov.get("unreadable_credit_notes"):
			unreadable_erp_cn_folios.add(fname)
		else:
			req_q = _quantize(req_gross, unit)
			credited_q = _quantize(cov.get("credited_amount") or Decimal(0), unit)
			shortfall_q = max(Decimal(0), req_q - credited_q)
			erp_credit_shortfall_by_folio[fname] = (req_q, credited_q, shortfall_q)

	nights_map: dict[str, dict] = {}
	by_folio_map: dict[str, dict] = {}
	total_credit = Decimal(0)
	has_audited = False
	reversed_pkg_keys: list[str] = []

	for e in sorted(entries, key=lambda item: (item["night"], item["folio"], item["name"])):
		total_credit += e["total"]
		if e["state"] == "audited":
			has_audited = True
		if (
			not e["settled_elsewhere"]
			and not e["is_co_sharer"]
			and e["idempotency_key"].startswith("pkg:")
			and ":room:" not in e["idempotency_key"]
		):
			reversed_pkg_keys.append(e["idempotency_key"])

		night_bucket = nights_map.setdefault(
			e["night"],
			{"date": e["night"], "state": e["state"], "total": Decimal(0), "lines": []},
		)
		night_bucket["total"] += e["total"]
		line_out = {
			"name": e["name"],
			"folio": e["folio"],
			"window_no": e["window_no"],
			"payee": e["payee"],
			"charge_type": e["charge_type"],
			"total": _money_out(_quantize(e["total"], unit), places),
			"idempotency_key": e["idempotency_key"],
		}
		if e["is_co_sharer"]:
			line_out["is_co_sharer"] = True
			line_out["co_sharer_reservation"] = e["co_sharer_reservation"]
			line_out["co_sharer_guest"] = e["co_sharer_guest"]
		if e["settled_elsewhere"]:
			line_out["settled_elsewhere"] = True
		night_bucket["lines"].append(line_out)

		f_bucket = by_folio_map.setdefault(
			e["folio"],
			{
				"folio": e["folio"],
				"credit": Decimal(0),
				"overage": Decimal(0),
				"repost": Decimal(0),
				"delta_net": Decimal(0),
				"delta_tax": Decimal(0),
				"balance_before": e["folio_balance"],
				"rows": [],
				"settled_elsewhere": bool(e["settled_elsewhere"]),
			},
		)
		f_bucket["credit"] += e["total"]
		if not e["settled_elsewhere"]:
			f_bucket["delta_net"] -= e["amount"]
			f_bucket["delta_tax"] -= e["tax"]
		f_bucket["rows"].append(e["name"])

		if e["closed"] and not e["settled_elsewhere"]:
			block_entry = {
				"code": "KMR-STAY-003",
				"reason": "closed_folio",
				"folio": e["folio"],
				"invoice_number": e["invoice_number"] or e["sales_invoice"],
				"is_erp_invoice": bool(e["sales_invoice"]),
				"night": e["night"],
				"line": e["name"],
				"amount": _money_out(_quantize(e["total"], unit), places),
				"_amount_dec": e["total"],
			}
			if e["folio"] in unreadable_erp_cn_folios:
				block_entry["unreadable_credit_notes"] = True
			elif e["folio"] in erp_credit_shortfall_by_folio:
				req_q, credited_q, shortfall_q = erp_credit_shortfall_by_folio[e["folio"]]
				block_entry["required_credit"] = _money_out(req_q, places)
				block_entry["credited_amount"] = _money_out(credited_q, places)
				block_entry["credit_shortfall"] = _money_out(shortfall_q, places)
			blocked.append(block_entry)
		elif e["shared"] and e["state"] == "audited":
			blocked.append({
				"code": "KMR-STAY-004",
				"reason": "audited_shared_night",
				"folio": e["folio"],
				"night": e["night"],
				"line": e["name"],
				"amount": _money_out(_quantize(e["total"], unit), places),
			})

	# Account for moved boundary add-on packages (e.g. Last Night Fixed Per Stay add-on)
	# when the new boundary night already has a standing Room charge (R1 P2-2 / I4).
	# Compute BEFORE overage so moved Fixed Per Stay elements keep their allowance intact.
	repost_items: list[dict] = []
	repost_notices: list[dict] = []
	repost_token_triples: list[tuple[str, str, str]] = []
	total_repost = Decimal(0)
	if old_win:
		try:
			from kamra.packages import boundary_addon_repost_plan
		except ImportError:
			boundary_addon_repost_plan = None
		if callable(boundary_addon_repost_plan):
			repost_items = boundary_addon_repost_plan(
				res, old_win, (win_start, win_end), reversed_keys=reversed_pkg_keys
			)
	repost_key_set = {item["idempotency_key"] for item in repost_items}

	# Account for consumed package allowances that _adjust_provision(..., 0, void=True)
	# will post back onto the folio as outlet overage charges (R1 P2-1 / invariant I4).
	overage_notices: list[dict] = []
	overage_token_pairs: list[tuple[str, str]] = []
	total_overage = Decimal(0)
	pkg_folio_by_key = {e["idempotency_key"]: e["folio"] for e in entries if e["idempotency_key"]}
	for key in dict.fromkeys(reversed_pkg_keys):
		if key in repost_key_set:
			continue
		rpa = frappe.db.get_value(
			"Reservation Package Allowance",
			{"reservation": res.name, "idempotency_key": key},
			["name", "status", "consumed_amount", "element_name", "transaction_code", "charge_type"],
			as_dict=True,
		)
		if not rpa or rpa.get("status") in ("Settled", "Voided"):
			continue
		excess_net = _quantize(_dec(rpa.get("consumed_amount")), unit)
		if excess_net <= 0:
			continue
		tc = rpa.get("transaction_code")
		gst_rate = _dec(frappe.db.get_value("Transaction Code", tc, "default_tax_rate") or 0) if tc else Decimal(0)
		excess_tax_raw = excess_net * gst_rate / Decimal(100)
		excess_tax = _quantize(excess_tax_raw, unit)
		excess_gross = excess_net + excess_tax
		target = (
			open_line_target(res, rpa.get("charge_type") or "Misc")
			if callable(open_line_target)
			else pkg_folio_by_key.get(key)
		) or pkg_folio_by_key.get(key)
		if target:
			fb = by_folio_map.setdefault(
				target,
				{
					"folio": target,
					"credit": Decimal(0),
					"overage": Decimal(0),
					"repost": Decimal(0),
					"delta_net": Decimal(0),
					"delta_tax": Decimal(0),
					"balance_before": _dec(frappe.db.get_value("Folio", target, "balance") or 0),
					"rows": [],
					"settled_elsewhere": False,
				},
			)
			fb["overage"] += excess_gross
			fb["delta_net"] += excess_net
			fb["delta_tax"] += excess_tax_raw
		total_overage += excess_gross
		overage_token_pairs.append((key, _dec_str(excess_net)))
		overage_notices.append({
			"code": "package_allowance_overage",
			"folio": target,
			"element_name": rpa.get("element_name") or "",
			"amount": _money_out(excess_gross, places),
			"message": _(
				"Consumed package allowance ({0}: {1}) will be posted to the bill as an overage charge."
			).format(
				rpa.get("element_name") or "",
				_format_currency_amount(res.property, _money_out(excess_gross, places)),
			),
		})

	for item in repost_items:
		target = item["folio"]
		fb = by_folio_map.setdefault(
			target,
			{
				"folio": target,
				"credit": Decimal(0),
				"overage": Decimal(0),
				"repost": Decimal(0),
				"delta_net": Decimal(0),
				"delta_tax": Decimal(0),
				"balance_before": _dec(frappe.db.get_value("Folio", target, "balance") or 0),
				"rows": [],
				"settled_elsewhere": False,
			},
		)
		fb["repost"] += item["gross"]
		fb["delta_net"] += _dec(item["amount"])
		fb["delta_tax"] += _dec(item["amount"]) * _dec(item.get("gst_rate") or 0) / Decimal(100)
		total_repost += item["gross"]
		repost_token_triples.append((item["idempotency_key"], item["stay_date"], _dec_str(item["gross"])))
		repost_notices.append({
			"code": "package_boundary_reposted",
			"folio": target,
			"element_name": item["element_name"],
			"stay_date": item["stay_date"],
			"amount": _money_out(item["gross"], places),
			"message": _(
				"Package add-on ({0}: {1}) will move to {2} to match the shortened stay."
			).format(
				item["element_name"],
				_format_currency_amount(res.property, _money_out(item["gross"], places)),
				item["stay_date"],
			),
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

	charge_totals_fn = getattr(folio_mod, "_charge_totals", None)
	rounded_grand_fn = getattr(folio_mod, "_rounded_grand_total", None)
	closed_folios = {b["folio"] for b in blocked if b["code"] == "KMR-STAY-003"}
	by_folio_out = []
	for fname in sorted(by_folio_map):
		fb = by_folio_map[fname]
		credit_q = _quantize(fb["credit"], unit)
		overage_q = _quantize(fb["overage"], unit)
		repost_q = _quantize(fb["repost"], unit)
		bal_before = _quantize(fb["balance_before"], unit)
		if fb.get("settled_elsewhere"):
			bal_after = bal_before
		elif (
			fb["delta_tax"] != 0
			and fname not in closed_folios
			and callable(charge_totals_fn)
			and callable(rounded_grand_fn)
			and frappe.db.exists("Folio", fname)
		):
			fdoc = frappe.get_doc("Folio", fname)
			cur_charges, cur_tax = charge_totals_fn(fdoc.charges)
			before_grand = (
				_dec(fdoc.grand_total)
				if fdoc.get("grand_total") is not None
				else rounded_grand_fn(fdoc, cur_charges, cur_tax)
			)
			after_grand = rounded_grand_fn(fdoc, cur_charges + fb["delta_net"], cur_tax + fb["delta_tax"])
			bal_after = _quantize(bal_before + after_grand - before_grand, unit)
		else:
			bal_after = _quantize(bal_before - credit_q + overage_q + repost_q, unit)
		refund_due = max(Decimal(0), -bal_after)
		entry_out = {
			"folio": fname,
			"credit": _money_out(credit_q, places),
			"balance_before": _money_out(bal_before, places),
			"balance_after": _money_out(bal_after, places),
			"refund_due": _money_out(refund_due, places),
		}
		if overage_q:
			entry_out["overage"] = _money_out(overage_q, places)
		if repost_q:
			entry_out["repost"] = _money_out(repost_q, places)
		if fb.get("settled_elsewhere"):
			cov = credit_note_by_folio.get(fname) or {}
			entry_out["settled_elsewhere"] = True
			entry_out["credit_notes"] = list(cov.get("credit_notes") or [])
			entry_out["credited_amount"] = _money_out(_quantize(cov.get("credited_amount") or Decimal(0), unit), places)
		by_folio_out.append(entry_out)

	co_sharers_out = [
		{
			"reservation": cs["reservation"],
			"guest_name": cs["guest_name"],
			"folio": cs["folio"],
			"nights": sorted(cs["nights"]),
			"credit": _money_out(_quantize(cs["credit"], unit), places),
		}
		for _, cs in sorted(co_sharer_summary.items())
	]

	notices = list(manual_notices) + overage_notices + repost_notices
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
	token = _build_token(
		res.name,
		win_start,
		win_end,
		bd_str,
		entries,
		overages=overage_token_pairs,
		reposts=repost_token_triples,
		credit_notes=credit_note_token_triples,
	)

	blocked_public = [{k: v for k, v in b.items() if not k.startswith("_")} for b in blocked]
	reposted_public = [
		{
			"stay_date": item["stay_date"],
			"folio": item["folio"],
			"package": item["package"],
			"package_doctype": item["package_doctype"],
			"package_name": item["package_name"],
			"element_row": item["element_row"],
			"element_name": item["element_name"],
			"element_type": item["element_type"],
			"transaction_code": item["transaction_code"],
			"charge_type": item["charge_type"],
			"consumption_day": item["consumption_day"],
			"included_in_rate": item["included_in_rate"],
			"idempotency_key": item["idempotency_key"],
			"amount": _money_out(item["amount"], places),
			"gst_rate": item["gst_rate"],
			"tax": _money_out(item["tax"], places),
			"gross": _money_out(item["gross"], places),
		}
		for item in repost_items
	]

	needs_supervisor = has_audited or has_settled_elsewhere
	audited_supervisors = (
		audited_approvers_for(
			res.property,
			caller=getattr(getattr(frappe, "session", None), "user", None),
		)
		if (include_approvers and needs_supervisor and not blocked_public)
		else []
	)

	net_credit = total_credit - total_overage - total_repost
	return {
		"v": 1,
		"token": token,
		"business_date": bd_str,
		"nights": nights_out,
		"credit_total": _money_out(_quantize(total_credit, unit), places),
		"overage_total": _money_out(_quantize(total_overage, unit), places),
		"repost_total": _money_out(_quantize(total_repost, unit), places),
		"net_credit_total": _money_out(_quantize(net_credit, unit), places),
		"by_folio": by_folio_out,
		"co_sharers": co_sharers_out,
		"blocked": blocked_public,
		"reposted_packages": reposted_public,
		"requires": {
			"confirm": True,
			"cashier_pin": cashier_pin_req,
			"supervisor": needs_supervisor,
		},
		"audited_supervisors": audited_supervisors,
		"notices": notices,
	}


def _can_read_folio(folio_name: str) -> bool:
	try:
		if frappe.has_permission("Folio", "read", doc=folio_name):
			return True
		return False
	except Exception as exc:
		if _is_db_conflict(exc):
			raise
		return False


def redact_plan_for_caller(p: dict | None) -> dict | None:
	"""Strip folio names, invoice numbers, co-sharer identities, and amounts for any
	folio the caller cannot read (ADR-0058 neutral disclosure)."""
	if not p:
		return p
	folio_names = {fb["folio"] for fb in p.get("by_folio") or [] if fb.get("folio")}
	folio_names.update(b["folio"] for b in p.get("blocked") or [] if b.get("folio"))
	folio_names.update(n["folio"] for n in p.get("notices") or [] if n.get("folio"))
	folio_names.update(cs["folio"] for cs in p.get("co_sharers") or [] if cs.get("folio"))
	readable = {fname: _can_read_folio(fname) for fname in folio_names}
	if all(readable.values()):
		return p

	nights_out = []
	for night in p.get("nights") or []:
		lines_out = []
		any_hidden = False
		for line in night.get("lines") or []:
			fname = line.get("folio")
			if fname and not readable.get(fname, False):
				any_hidden = True
				lines_out.append({
					"charge_type": line.get("charge_type"),
					"redacted": True,
				})
			else:
				lines_out.append(dict(line))
		nights_out.append({
			"date": night.get("date"),
			"state": night.get("state"),
			"total": None if any_hidden else night.get("total"),
			"lines": lines_out,
		})

	by_folio_out = [
		dict(fb) if readable.get(fb.get("folio"), False) else {"redacted": True}
		for fb in (p.get("by_folio") or [])
	]
	co_sharers_out = [
		dict(cs) if readable.get(cs.get("folio"), False) else {"redacted": True}
		for cs in (p.get("co_sharers") or [])
	]
	blocked_out = []
	for b in p.get("blocked") or []:
		fname = b.get("folio")
		if not fname or readable.get(fname, False):
			blocked_out.append(dict(b))
		else:
			blocked_out.append({
				"code": b.get("code"),
				"reason": b.get("reason"),
				"night": b.get("night"),
				"redacted": True,
			})
	notices_out = []
	for n in p.get("notices") or []:
		fname = n.get("folio")
		if not fname or readable.get(fname, False):
			notices_out.append(dict(n))
		else:
			notices_out.append({"code": n.get("code"), "redacted": True})
	reposted_out = [
		dict(r) if readable.get(r.get("folio"), False) else {"stay_date": r.get("stay_date"), "redacted": True}
		for r in (p.get("reposted_packages") or [])
	]
	return {
		"v": p.get("v", 1),
		"token": p.get("token"),
		"business_date": p.get("business_date"),
		"nights": nights_out,
		"credit_total": None,
		"overage_total": None,
		"repost_total": None,
		"net_credit_total": None,
		"redacted": True,
		"by_folio": by_folio_out,
		"co_sharers": co_sharers_out,
		"blocked": blocked_out,
		"reposted_packages": reposted_out,
		"requires": dict(p.get("requires") or {}),
		"audited_supervisors": [],
		"notices": notices_out,
	}


def _can_sign_off_stay_window(user: str) -> bool:
	return bool({"Finance", "Hotel Admin"}.intersection(frappe.get_roles(user)))


def _verify_manager_signoff_core(
	prop: str,
	*,
	reference_doctype: str,
	reference_name: str,
	amount_home: float,
	action_label: str,
	audited_night_date: str,
	has_audited: bool,
	has_settled_elsewhere: bool,
	req: dict,
	reason_msg: str,
	pin_msg: str,
) -> tuple[str, dict | None]:
	"""Verify Finance or Hotel Admin sign-off through approval_policy.gate(manager_resign) (§9.1 / §9.2)."""
	from kamra import approval_policy

	if approval_policy.is_agent_origin():
		_throw_refusal(
			"KMR-STAY-002",
			_("Reversing an audited night requires a Finance or Hotel Admin user at the hotel screen."),
			stage="controller_validate",
			recoverable=False,
		)

	gate_fn = getattr(approval_policy, "gate", None)
	if callable(gate_fn):
		g = gate_fn(
			prop,
			"manager_resign",
			legacy_required=True,
			amount_home=amount_home,
		)
	else:
		g = frappe._dict(control="manager_resign", required=True, waived=False, policy_state=None, reason="policy_on")
	if g.reason == "agent_origin":
		_throw_refusal(
			"KMR-STAY-002",
			_("Reversing an audited night requires a Finance or Hotel Admin user at the hotel screen."),
			stage="controller_validate",
			recoverable=False,
		)

	sup_user = (req.get("supervisor_user") or "").strip() or None
	sup_pin = req.get("supervisor_pin")
	reason = (req.get("reason") or "").strip()

	caller = frappe.session.user
	if not reason:
		if has_audited and not (sup_user or sup_pin):
			_throw_refusal(
				"KMR-STAY-002",
				_("The night of {0} is already closed. A Finance or Hotel Admin user must sign this off.").format(
					audited_night_date
				),
				stage="controller_validate",
				recoverable=True,
			)
		if has_settled_elsewhere and not (sup_user or sup_pin):
			_throw_refusal(
				"KMR-STAY-002",
				_("This date change involves a credited closed invoice and must be signed off by Finance or Hotel Admin."),
				stage="controller_validate",
				recoverable=True,
			)
		_throw_refusal(
			"KMR-STAY-002",
			reason_msg,
			stage="controller_validate",
			recoverable=True,
		)

	if g.required or sup_user or sup_pin:
		if not _can_sign_off_stay_window(sup_user or caller):
			if has_audited:
				_throw_refusal(
					"KMR-STAY-002",
					_("The night of {0} is already closed. A Finance or Hotel Admin user must sign this off.").format(
						audited_night_date
					),
					stage="controller_validate",
					recoverable=True,
				)
			_throw_refusal(
				"KMR-STAY-002",
				_("This date change involves a credited closed invoice and must be signed off by Finance or Hotel Admin."),
				stage="controller_validate",
				recoverable=True,
			)
		if not sup_pin:
			_throw_refusal(
				"KMR-STAY-002",
				pin_msg,
				stage="controller_validate",
				recoverable=True,
			)
		from kamra.authz import verify_supervisor
		approver = verify_supervisor(
			prop,
			sup_user or caller,
			sup_pin,
			amount=amount_home,
			action=action_label,
			reference_doctype=reference_doctype,
			reference_name=reference_name,
			reason=reason,
		)
		if not _can_sign_off_stay_window(approver):
			_throw_refusal(
				"KMR-STAY-002",
				_("{0} cannot approve this. A Finance or Hotel Admin user must sign this off.").format(approver),
				stage="controller_validate",
				recoverable=True,
			)
		return approver, None

	# Policy waived (manager_resign OFF and no supervisor/PIN given): caller MUST STILL hold Finance or Hotel Admin!
	if not _can_sign_off_stay_window(caller):
		if has_audited:
			_throw_refusal(
				"KMR-STAY-002",
				_("The night of {0} is already closed. A Finance or Hotel Admin user must sign this off.").format(
					audited_night_date
				),
				stage="controller_validate",
				recoverable=True,
			)
		_throw_refusal(
			"KMR-STAY-002",
			_("This date change involves a credited closed invoice and must be signed off by Finance or Hotel Admin."),
			stage="controller_validate",
			recoverable=True,
		)
	waiver = {
		"gate": g,
		"action": action_label,
		"reason": reason,
		"amount": amount_home,
		"approver": caller,
	}
	return caller, waiver


def _verify_manager_signoff(
	doc,
	p: dict,
	req: dict,
	*,
	has_audited: bool,
	has_settled_elsewhere: bool,
	is_recovery: bool = False,
) -> tuple[str, dict | None]:
	"""Verify Finance or Hotel Admin sign-off through approval_policy.gate(manager_resign) (§9.1 / §6.2)."""
	audited_night = next((n for n in (p.get("nights") or []) if n.get("state") == "audited"), None)
	return _verify_manager_signoff_core(
		doc.property,
		reference_doctype="Reservation",
		reference_name=doc.name,
		amount_home=float(p.get("credit_total") or 0),
		action_label="stay_window_audited_reversal" if has_audited else "stay_window_credit_note_signoff",
		audited_night_date=audited_night["date"] if audited_night else "",
		has_audited=has_audited,
		has_settled_elsewhere=has_settled_elsewhere,
		req=req,
		reason_msg=(
			_("A reason is required to reverse an audited night. It goes on the record.")
			if is_recovery
			else _("A reason is required to sign off this date change. It goes on the record.")
		),
		pin_msg=(
			_("Supervisor PIN is required to reverse an audited night.")
			if is_recovery
			else _("Supervisor PIN is required to sign off this date change.")
		),
	)


def verify_audited_void_signoff(
	prop: str,
	folio_name: str,
	row,
	night_date: date,
	*,
	reason: str = "",
	supervisor_user: str | None = None,
	supervisor_pin: str | None = None,
	amount_home: float | None = None,
) -> tuple[str, dict | None]:
	"""Verify Finance or Hotel Admin sign-off for voiding an audited night charge (§9.2 / K3-08)."""
	import kamra.folio as folio_mod

	if amount_home is None:
		_line_tax = getattr(folio_mod, "_line_tax", _fallback_line_tax)
		amt = _dec(row.get("amount"))
		gross = float(abs(amt + _line_tax(row, amt)))
	else:
		gross = float(abs(_dec(amount_home)))
	return _verify_manager_signoff_core(
		prop,
		reference_doctype="Folio",
		reference_name=folio_name,
		amount_home=gross,
		action_label="void_audited_night_charge",
		audited_night_date=str(night_date),
		has_audited=True,
		has_settled_elsewhere=False,
		req={
			"reason": reason,
			"supervisor_user": supervisor_user,
			"supervisor_pin": supervisor_pin,
		},
		reason_msg=_("A reason is required to void an audited night. It goes on the record."),
		pin_msg=_("Supervisor PIN is required to void an audited night."),
	)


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


def verify_plan(
	doc,
	p: dict,
	req: dict,
	*,
	old_window: tuple[date, date],
	new_window: tuple[date, date],
	default_reason: str | None = None,
	preview_tool: str = "amend_stay_preview",
	preview_args: dict | None = None,
) -> dict:
	"""Validate blocks, audited sign-off, and confirmation token for ``p`` and return the staged plan."""
	from kamra.ledger import _format_currency_amount

	req = req or {}
	approver = req.get("approver")
	waiver = None
	is_recovery = old_window == new_window

	# Blocked folios (closed/invoiced KMR-STAY-003, or shared-room blocks KMR-STAY-004)
	if p["blocked"]:
		closed_blocks = [b for b in p["blocked"] if b["code"] == "KMR-STAY-003"]
		if closed_blocks:
			closed_block = closed_blocks[0]
			fname = closed_block["folio"]
			if _can_read_folio(fname):
				folio_blocks = [b for b in closed_blocks if b["folio"] == fname]
				# Sum ALL blocked lines on this closed/invoiced folio (R1 P1-4), not only the first line.
				folio_entry = next((fb for fb in p["by_folio"] if fb["folio"] == fname), None)
				folio_total = (
					folio_entry["credit"]
					if folio_entry is not None
					else sum((_dec(b["amount"]) for b in folio_blocks), Decimal(0))
				)
				dates_label = ", ".join(sorted({b["night"] for b in folio_blocks}))
				shortfall = next(
					(b["credit_shortfall"] for b in folio_blocks if b.get("credit_shortfall") is not None),
					None,
				)
				amt_text = _format_currency_amount(
					doc.property,
					shortfall if shortfall is not None and _dec(shortfall) > 0 else folio_total,
				)
				if any(b.get("unreadable_credit_notes") for b in folio_blocks) and closed_block.get("invoice_number"):
					msg = _(
						"The night of {0} is on invoice {1}, which is already issued. Finance must verify the credit note and make this change."
					).format(dates_label, closed_block["invoice_number"])
				elif closed_block.get("invoice_number"):
					if is_recovery:
						msg = _(
							"The night of {0} is on invoice {1}, which is already issued. Issue a credit note for {2} on that invoice instead."
						).format(dates_label, closed_block["invoice_number"], amt_text)
					else:
						msg = _(
							"The night of {0} is on invoice {1}, which is already issued. Credit {2} on that invoice first, then change the dates."
						).format(dates_label, closed_block["invoice_number"], amt_text)
				elif is_recovery:
					msg = _(
						"The night of {0} is on folio {1}, which is already closed. Reopen the folio or issue a credit note for {2} instead."
					).format(dates_label, fname, amt_text)
				else:
					msg = _(
						"The night of {0} is on folio {1}, which is already closed. Credit {2} first, then change the dates."
					).format(dates_label, fname, amt_text)
				_throw_refusal(
					"KMR-STAY-003",
					msg,
					stage="workflow_state",
					recoverable=True,
				)
			# Neutral denial when caller lacks read permission on the blocked folio (ADR-0058)
			_throw_refusal(
				"KMR-STAY-003",
				(
					_("A billed night outside the stay dates is on a closed or invoiced folio and cannot be reversed automatically.")
					if is_recovery
					else _("A billed night outside the new dates is on a closed or invoiced folio and cannot be changed automatically.")
				),
				stage="workflow_state",
				recoverable=False,
			)

		shared_block = p["blocked"][0]
		s_reason = shared_block.get("reason") or ""
		if s_reason == "shared_check_in_later":
			_throw_refusal(
				"KMR-STAY-004",
				_(
					"Cannot move check-in later on a shared room after nights have been posted. Break the share or adjust the shared bill first."
				),
				stage="workflow_state",
				recoverable=True,
			)
		if s_reason == "co_sharer_closed_folio":
			fname = shared_block.get("folio") or ""
			dates_label = ", ".join(
				sorted({b["night"] for b in p["blocked"] if b.get("reason") == "co_sharer_closed_folio" and b.get("folio") == fname})
			)
			if fname and _can_read_folio(fname):
				guest_label = shared_block.get("guest_name") or shared_block.get("reservation") or fname
				_throw_refusal(
					"KMR-STAY-004",
					_("{0} shares this room and their bill for {1} is closed. Correct that bill first.").format(
						guest_label, dates_label
					),
					stage="workflow_state",
					recoverable=True,
				)
			_throw_refusal(
				"KMR-STAY-004",
				_("A co-sharer's bill for {0} is closed. Correct that bill first.").format(dates_label),
				stage="workflow_state",
				recoverable=False,
			)
		if s_reason == "audited_shared_night":
			_throw_refusal(
				"KMR-STAY-004",
				_(
					"The night of {0} is an audited shared night and cannot be re-split automatically. Adjust the shared bills in Finance first."
				).format(shared_block["night"]),
				stage="workflow_state",
				recoverable=False,
			)
		_throw_refusal(
			"KMR-STAY-004",
			_(
				"The night of {0} is on a shared room bill and cannot be reversed automatically here. Adjust the shared bill first."
			).format(shared_block["night"]),
			stage="workflow_state",
			recoverable=True,
		)

	# Audited nights (§9.1) and ERPNext credit-note closed-folio sign-off (§6.2)
	has_audited = any(n["state"] == "audited" for n in p["nights"])
	has_settled_elsewhere = any(fb.get("settled_elsewhere") for fb in p["by_folio"])
	if has_audited or has_settled_elsewhere:
		approver, waiver = _verify_manager_signoff(
			doc,
			p,
			req,
			has_audited=has_audited,
			has_settled_elsewhere=has_settled_elsewhere,
			is_recovery=is_recovery,
		)

	next_args = (
		dict(preview_args)
		if preview_args is not None
		else {
			"reservation": doc.name,
			"check_in_date": str(getdate(doc.check_in_date)),
			"check_out_date": str(getdate(doc.check_out_date)),
		}
	)

	# Confirmation token check (KMR-STAY-001)
	given_token = (req.get("token") or "").strip()
	if not given_token:
		can_read_all = all(_can_read_folio(fb["folio"]) for fb in p["by_folio"])
		if can_read_all:
			dates_label = ", ".join(n["date"] for n in p["nights"])
			amt_text = _format_currency_amount(doc.property, p["credit_total"])
			msg = _("Billed nights to credit: {0} ({1}). Check the credit of {2}, then confirm.").format(
				len(p["nights"]), dates_label, amt_text
			)
		else:
			msg = (
				_("Billed nights fall outside the stay dates. Confirm the reversal before continuing.")
				if is_recovery
				else _("Billed nights fall outside the new dates. Confirm the date change before continuing.")
			)
		_throw_refusal(
			"KMR-STAY-001",
			msg,
			stage="controller_validate",
			recoverable=True,
			next_steps=[{
				"tool": preview_tool,
				"args": next_args,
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
				"tool": preview_tool,
				"args": next_args,
				"label": "Refresh preview",
			}],
		)

	settled_by_credit_notes = {
		fb["folio"]: list(fb.get("credit_notes") or [])
		for fb in p["by_folio"]
		if fb.get("settled_elsewhere")
	}
	all_credit_notes = sorted({cn for notes in settled_by_credit_notes.values() for cn in notes})
	return {
		"plan": p,
		"old_window": [str(old_window[0]), str(old_window[1])],
		"new_window": [str(new_window[0]), str(new_window[1])],
		"reason": (req.get("reason") or "").strip() or default_reason or _("Stay shortened: unused billed night reversed"),
		"approver": approver,
		"waiver": waiver,
		"credit_notes": all_credit_notes,
		"settled_by_credit_notes": settled_by_credit_notes,
	}


def guard(doc) -> None:
	"""Reservation.validate hook: enforce invariant I1 and stage verified plan on doc.flags."""
	# Always clear any prior staged reversal plan so re-saving with original dates never applies stale state (R1 P3-4).
	doc.flags.pop("kamra_stay_reversal_plan", None)
	if doc.is_new():
		return
	if doc.status not in _ACTIVE_STATUSES:
		return
	prev = doc.get_doc_before_save()
	if not prev or not prev.get("check_in_date") or not prev.get("check_out_date"):
		return
	if not doc.get("check_in_date") or not doc.get("check_out_date"):
		return
	# Pure extensions and unchanged windows cannot strand any existing stay night outside the new window (R1 P1-2 / R2 P2-A).
	if is_pure_extension(prev.check_in_date, prev.check_out_date, doc.check_in_date, doc.check_out_date):
		doc.flags.pop("kamra_stay_locked_folios", None)
		return
	old_win = window(prev.check_in_date, prev.check_out_date)
	new_win = window(doc.check_in_date, doc.check_out_date)

	# Always lock before re-planning on a date contraction/shift so concurrent
	# advance-bill or folio-close transactions serialize cleanly (I1 / K1-27).
	# Reuse folios already locked in this same transaction by _amend_dates (R2 P3-4).
	locked_folios = doc.flags.pop("kamra_stay_locked_folios", None)
	folios = (
		locked_folios
		if locked_folios is not None
		else lock_stay_folios(doc.name, prop=doc.get("property"), share_group=doc.get("share_group_id"))
	)
	p = plan(
		doc,
		doc.check_in_date,
		doc.check_out_date,
		lock=True,
		folios=folios,
		old_check_in=prev.check_in_date,
		old_check_out=prev.check_out_date,
		include_approvers=False,
	)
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

	doc.flags.kamra_stay_reversal_plan = verify_plan(
		doc,
		p,
		doc.flags.get("stay_reversal") or {},
		old_window=old_win,
		new_window=new_win,
	)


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
	waiver = staged.get("waiver")
	credit_notes = staged.get("credit_notes") or []
	settled_by_credit_notes = staged.get("settled_by_credit_notes") or {}

	rows_by_folio: dict[str, list[dict]] = defaultdict(list)
	for night in p["nights"]:
		for line in night["lines"]:
			if line.get("settled_elsewhere"):
				continue
			rows_by_folio[line["folio"]].append(line)

	reversal_pairs: list[dict] = []
	pkg_keys: list[str] = []

	# 1. Batch-void once per open folio in canonical folio-name order (closed ERP-credited folios stay untouched)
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
			if line.get("is_co_sharer"):
				continue
			key = line.get("idempotency_key") or ""
			if key.startswith("pkg:") and ":room:" not in key:
				pkg_keys.append(key)

	# 2. Withdraw package allowances tied to reversed pkg: element rows (§8.1),
	# skipping Fixed Per Stay add-ons that are moving intact to the new boundary night.
	repost_items = p.get("reposted_packages") or []
	repost_key_set = {item["idempotency_key"] for item in repost_items}
	withdrawn_allowances: list[str] = []
	for key in dict.fromkeys(pkg_keys):
		if key in repost_key_set:
			continue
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

	# 2b. Re-post any moved boundary add-on packages (e.g. Last Night Fixed Per Stay add-on)
	reposted_keys: list[str] = []
	if repost_items:
		from kamra.packages import repost_boundary_addon_elements

		reposted_keys = repost_boundary_addon_elements(doc, repost_items)

	# 2c. Record manager_resign policy waiver if sign-off PIN was waived by property policy (§9.1 / K2-13)
	waiver_log = None
	if waiver:
		from kamra import approval_policy

		waiver_log = approval_policy.record_waiver(
			waiver["gate"],
			property=doc.property,
			action=waiver["action"],
			reference_doctype="Reservation",
			reference_name=doc.name,
			reason_code=None,
			reason=waiver["reason"],
			amount=waiver["amount"],
			after={"approver": waiver["approver"], "credit_notes": credit_notes},
		)

	# 3. Strict audit log row (§9.3 / K1-26 / K2-11 / K2-14)
	nights_list = [n["date"] for n in p["nights"]]
	snapshot = {
		"old_window": staged["old_window"],
		"new_window": staged["new_window"],
		"business_date": p["business_date"],
		"token": p["token"],
		"nights": nights_list,
		"credit_total": p["credit_total"],
		"overage_total": p.get("overage_total", 0),
		"repost_total": p.get("repost_total", 0),
		"by_folio": p["by_folio"],
		"co_sharers": p.get("co_sharers") or [],
		"reversals": reversal_pairs,
		"withdrawn_allowances": withdrawn_allowances,
		"reposted_packages": reposted_keys,
		"credit_notes": credit_notes,
		"settled_by_credit_notes": settled_by_credit_notes,
	}
	if waiver_log:
		snapshot["waiver_log"] = waiver_log
	cn_suffix = f"; settled by credit note(s) {', '.join(credit_notes)}" if credit_notes else ""
	window_clause = (
		f"outside stay window {staged['new_window'][0]}..{staged['new_window'][1]}"
		if staged["old_window"] == staged["new_window"]
		else f"after stay window changed {staged['old_window'][0]}..{staged['old_window'][1]} -> "
		     f"{staged['new_window'][0]}..{staged['new_window'][1]}"
	)
	log_action(
		"stay_charges_reversed",
		"Reservation",
		doc.name,
		doc.property,
		rationale=(
			f"Reversed {len(nights_list)} unused billed night(s) "
			f"({', '.join(nights_list)}) {window_clause}; "
			f"credit {p['credit_total']}{cn_suffix}: {reason}"
		),
		approver=approver,
		after_snapshot=snapshot,
		strict=True,
	)

	result = {
		"nights": nights_list,
		"credit_total": p["credit_total"],
		"by_folio": p["by_folio"],
		"co_sharers": p.get("co_sharers") or [],
		"reversals": reversal_pairs,
		"withdrawn_allowances": withdrawn_allowances,
		"credit_notes": credit_notes,
		"approver": approver,
	}
	doc.flags.kamra_stay_reversal_result = result
	return result
