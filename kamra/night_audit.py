"""Night audit checklist and the saved audit pack.

Before the night audit closes a business date the night auditor walks a
checklist: tills still open, restaurant bills not settled, guests due out who
are still in house, arrivals that will turn into no-shows, room nights posted
off the booked rate, outlet bills charged to rooms, folios owing a lot,
companies over their credit limit, and rooms whose board status disagrees with
the front office. `night_audit_precheck` answers that checklist, read-only.

Each check has a severity:

  block  open tills, open POS bills, departures still in house (each can be
         switched to a warning under Settings → Front Desk → Night audit
         checklist). A manual run refuses while a blocking check has open
         items, unless a supervisor acknowledges it with a reason.
  warn   listed, never stops the audit.
  info   for the auditor to eyeball (POS room postings), never stops it.

The scheduled run (night_audit_time, default 03:00) follows `na_auto_audit_with_blockers`: "Run and report
exceptions" (default - the date always rolls, the open items go in the pack)
or "Hold and alert" (the date is not rolled, Hotel Admin and Finance are
alerted).

Every Night Audit Run stores a JSON audit pack (`report_pack`): the manager's
flash, revenue by transaction code, ledger balances, occupancy / ADR / RevPAR,
the in-house list, departures, arrivals, no-shows with the policy outcome,
high balances, credit limits, POS room postings, rate variances, the cashier
sessions and the pre-check results with their acknowledgements.
`night_audit_pack` returns it; `rebuild_audit_pack` rebuilds a missing pack
so the desk can still print. `recover_stuck_business_date` advances the BD
when a Completed run exists for the current date but the roll did not stick
(restore / ops surgery) — money is never re-posted.

Money and the date roll still go only through `kamra.folio.run_night_audit`.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from html import escape, unescape
from types import NoneType

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime

from kamra import audit_run_access
from kamra.authz import require_roles
from kamra.labels import room_type_label
from kamra.outlet_checks import pack_outlet_cache

AUDIT_ROLES = ("Front Desk", "Finance", "Accounts Manager", "Night Auditor", "Hotel Admin", "Kamra Agent")
AUDIT_READ_ROLES = (*AUDIT_ROLES, *audit_run_access.READ_ONLY_ROLES)
GL_VARIANCE_OVERRIDE_ROLES = ("Finance", "Hotel Admin")
NA_OVERRIDE_ROLES = ("Night Auditor", "Finance", "Accounts Manager", "Hotel Admin")

RUN_AND_REPORT = "Run and report exceptions"
HOLD_AND_ALERT = "Hold and alert"

# check key -> the setting that makes it blocking (on by default)
BLOCKABLE = {
	"open_tills": "na_block_open_tills",
	"open_pos_bills": "na_block_open_pos",
	"departures_due": "na_block_departures",
	"charges_outside_stay": "na_block_charges_outside_stay",
}

ORDER = ("open_tills", "open_pos_bills", "departures_due", "arrivals_pending",
         "missing_posting_fx", "fx_expiry", "rate_variance", "zero_rate", "pos_room_postings", "high_balance",
         "departed_balances", "charges_outside_stay", "pending_refunds", "credit_limit", "overdue_ar", "gl_control_tieout",
         "room_status", "vacant_rooms")

GL_CONTROL_TIEOUT_METHOD = "hospitality_kamra.control_tieout"
CLOSE_GATE_TIEOUT_METHOD = "hotel_night_audit.control_tieout"
_TIEOUT_MONEY_KEYS = ("subledger_balance", "gl_balance", "ple_balance", "variance",
                      "timing_variance", "unexplained_variance", "receipt_breakdown", "reconciling_items",
                      "unmatched_vouchers", "unmatched_vouchers_truncated")
_UNMATCHED_VOUCHER_REASONS = frozenset((
	"unlinked_payment_entry",
	"manual_journal_entry",
	"voucher_amount_mismatch",
	"unlinked_gl_posting",
))
_UNMATCHED_VOUCHER_LIMIT = 25
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# The End of Day wizard, in Opera's order: (key, title, the checks it shows)
STEPS = (
	("prepare", "Prepare End of Day", ()),
	("arrivals", "Arrivals not checked in", ("arrivals_pending",)),
	("departures", "Departures not checked out", ("departures_due",)),
	("folios", "Open folios and high balances",
	 ("high_balance", "departed_balances", "charges_outside_stay", "pending_refunds", "credit_limit", "overdue_ar", "gl_control_tieout")),
	("outlets", "Outlets and room postings", ("open_pos_bills", "pos_room_postings")),
	("rates", "Rate check", ("missing_posting_fx", "fx_expiry", "rate_variance", "zero_rate")),
	("rooms", "Room status", ("room_status", "vacant_rooms")),
	("cashiers", "Cashier closure", ("open_tills",)),
	("notes", "Notes", ()),
	("run", "Post room and tax and roll the business date", ()),
	("reports", "Print final reports", ()),
	("finalize", "Finalize", ()),
)
STEP_KEYS = tuple(k for k, _t, _c in STEPS)
RUN_STEP = STEP_KEYS.index("run") + 1  # 1-based

# rows kept per list in a check and in the pack - a busy hotel's in-house
# list fits; a runaway query does not bloat the run record
MAX_ITEMS = 500

OPEN_POS = ("Placed", "Confirmed", "Preparing")

# a held audit's alert: one subject line, and a body someone reads on a phone
SUBJECT_MAX = 140
REASON_MAX = 300
REASONS_SHOWN = 3
# How the stock ledger words a shortage: a quantity, then links to the item and the warehouse.
_SHORTAGE = re.compile(
	r"[^<]*(?:<(?:strong|b)>[^<]*</(?:strong|b)>[^<]*)?"
	r"<a [^>]*/item/[^>]*>[^<]*</a>[^<]*<a [^>]*/warehouse/[^>]*>[^<]*</a>")


# --- small helpers -------------------------------------------------------------

def _raw(fn):
	"""The function under @whitelist / @require_roles: the audit has already
	checked who may run it, and the scheduler has no session roles."""
	return inspect.unwrap(fn)


def _setting(property: str, key: str):
	from kamra.settings import get_setting
	return get_setting(property, key)


def _room_no(room: str | None) -> str | None:
	if not room:
		return None
	return frappe.db.get_value("Room", room, "room_number") or room.split("-")[-1]


def _guest_folio(reservation: str) -> dict:
	from kamra.folio import project_settlement_balances
	row = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest"},
		["name", "property", "balance", "status"], as_dict=True)
	if row:
		project_settlement_balances([row], row.property)
	return row or {}


def _hold_item_digest(items: list) -> str:
	"""Stable document identities, independent of display order or changing till totals."""
	keys = ("source", "name", "session", "order", "bill", "reservation", "folio", "account",
	        "room_id", "outlet", "terminal", "currency", "pos_invoice", "key")
	rows = []
	for item in items:
		identity = {key: item[key] for key in keys if item.get(key) is not None}
		rows.append(json.dumps(identity or item, sort_keys=True, default=str))
	return hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()


def _legacy_gl_digest(gl: dict) -> str:
	"""Hash the accounting evidence independently of row order and amount formatting."""
	def canonical(key, value):
		if isinstance(value, dict):
			return {field: canonical(field, item) for field, item in value.items()}
		if isinstance(value, list):
			rows = (canonical(key, item) for item in value)
			return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, default=str))
		if key.endswith(("variance", "amount", "balance", "total")) and value is not None:
			try:
				number = Decimal(str(value))
			except InvalidOperation:
				return str(value)
			if number.is_finite():
				return str(number.normalize()) if number else "0"
		return value

	summary = gl.get("summary") or {}
	fields = {"category", "close_category", "variance_kind", "classification", "approvable", "override_allowed",
	          "reconciliation", "reconciled_timing", "reconciling_items", "reconciling_documents",
	          "components", "variance_components", "currency"}
	evidence = {key: value for key, value in summary.items()
	            if key in fields or key.endswith(("_variance", "_amount", "_total"))}
	evidence["controls"] = summary.get("controls") or gl.get("items") or []
	payload = json.dumps(canonical("", evidence), sort_keys=True, default=str)
	return hashlib.sha256(payload.encode()).hexdigest()


def _check(key: str, title: str, severity: str, items: list, action: str,
           resolve: str | None = None, **extra) -> dict:
	if len(items) > MAX_ITEMS:
		# The UI receives a sample. Changes beyond the sample also change a hold.
		extra["hold_item_digest"] = _hold_item_digest(items)
	return {
		"key": key,
		"title": title,
		"severity": severity,
		"count": len(items),
		"items": items[:MAX_ITEMS],
		"truncated": len(items) > MAX_ITEMS,
		"action": action,
		"resolve": resolve,
		**extra,
	}


def _severity(property: str, key: str) -> str:
	return "block" if cint(_setting(property, BLOCKABLE[key])) else "warn"


def _iso(v) -> str | None:
	return str(v) if v not in (None, "") else None


def _places(property: str | None) -> int:
	from kamra.ledger import _currency_places
	return max(_currency_places(property), 2)


def _r(value, places: int = 2) -> float:
	from kamra.ledger import _round_currency
	return _round_currency(value, places)


def _stay_cols(res, bd: str | None = None) -> dict:
	"""The columns Opera's arrival / departure lists show for a stay."""
	from kamra.folio import locked_night
	places = _places(res.property)
	rate = None
	night = locked_night(res, bd or res.check_in_date)
	if night is not None:
		rate = flt(night.rate)
	f = _guest_folio(res.name)
	nights = (getdate(res.check_out_date) - getdate(res.check_in_date)).days
	return {
		"reservation": res.name, "guest_name": res.guest_name,
		"check_in_date": _iso(res.check_in_date),
		"check_out_date": _iso(res.check_out_date),
		"nights": max(nights, 0),
		"room_type": room_type_label(res.room_type, res.property),
		"rate_plan": (res.get("rate_plan") or "").split("-")[-1] or None,
		"rate": rate,
		"room": _room_no(res.room),
		"folio": f.get("name"), "balance": _r(f.get("balance"), places),
		"adults": cint(res.adults), "children": cint(res.children),
		"source": res.get("channel") or res.get("source"),
		"company": res.get("company"),
	}


# --- the checks ------------------------------------------------------------------

def _read_open_outlets(reader, property: str, bd: str):
	"""Convert only failures from the optional outlet read into checklist warnings."""
	from kamra.outlet_checks import read_outlet_report

	return read_outlet_report(lambda: reader(property, business_date=bd), for_close=True)


def _outlet_check_result(check, warning):
	if warning:
		check.update(severity="block", unverified=True, action=warning["message"], outlet_warning=warning)
	return check


def check_open_tills(property: str, bd: str) -> dict:
	rows = frappe.db.sql(
		"""
		SELECT s.name, s.user, s.cashier, s.business_date, s.opened_at,
		       s.opening_float, s.terminal,
		       (SELECT COUNT(*) FROM `tabCashier Transaction` t
		        WHERE t.session = s.name) AS txns
		FROM `tabCashier Session` s
		WHERE s.property = %(p)s AND s.status = 'Open'
		  AND (s.business_date <= %(d)s OR s.business_date IS NULL)
		ORDER BY s.opened_at
		""", {"p": property, "d": bd}, as_dict=True)
	from kamra.cashier import _session_foreign_drawers, _txn_has_currency_cols, tills_required
	from kamra.ledger import home_currency
	from kamra.masters import client_tender_types, payment_tender_type
	from kamra.outlet_checks import open_outlet_tills

	sess_names = [r.name for r in rows]
	cash_by_sess: dict[str, float] = {}
	drawers_by_sess = _session_foreign_drawers(sess_names, property) if sess_names else {}
	if sess_names:
		home = home_currency(property)
		tender_map = client_tender_types(property)
		has_ccy = _txn_has_currency_cols()
		txn_fields = ["session", "mode", "amount", "kind"] + (["currency", "fx_amount"] if has_ccy else [])
		txns = frappe.get_all(
			"Cashier Transaction",
			filters={"session": ("in", sess_names), "kind": ("in", ["Payment", "Exchange", "Refund"])},
			fields=txn_fields,
			limit_page_length=0,
		)
		for t in txns:
			tt = tender_map.get(t.mode or "Other") or payment_tender_type(t.mode, property)
			if tt != "Cash":
				continue
			row_ccy = (t.get("currency") or "").strip().upper() if has_ccy else ""
			is_fx = bool(has_ccy and ((row_ccy and row_ccy != home) or float(t.get("fx_amount") or 0)))
			if is_fx and t.kind != "Exchange":
				continue
			cash_by_sess[t.session] = cash_by_sess.get(t.session, 0.0) + float(t.amount or 0)
	items = [{
		"session": r.name,
		"user": r.user,
		"user_name": frappe.db.get_value("User", r.user, "full_name") or r.user,
		"cashier_id": frappe.db.get_value("Cashier", r.cashier, "cashier_id"),
		"business_date": _iso(r.business_date),
		"opened_at": _iso(r.opened_at),
		"terminal": r.terminal,
		"opening_float": flt(r.opening_float),
		"transactions": cint(r.txns),
		"cash_taken": flt(cash_by_sess.get(r.name, 0.0)),
		"foreign_drawers": drawers_by_sess.get(r.name, []),
	} for r in rows]
	tills, warning = _read_open_outlets(open_outlet_tills, property, bd)
	for till in tills or []:
		if till["will_roll_forward"]:
			continue
		items.append({
			"session": till["session"], "user": till["user"], "user_name": till["user_name"],
			"cashier_id": None, "business_date": till["business_date"], "opened_at": till["opened_at"],
			"terminal": till["outlet"], "opening_float": till["opening_float"],
			"transactions": till["transactions"], "cash_taken": till["cash_taken"], "foreign_drawers": [],
			"source": "outlet", "outlet": till["outlet"],
		})
	severity = _severity(property, "open_tills")
	if not warning and not tills_required(property) and not any(i["transactions"] or i.get("source") == "outlet" for i in items):
		# tills are off here: an empty till holds no money to count. One that
		# took money still blocks, so none is dropped from the count.
		severity = "warn"
	check = _check(
		"open_tills", "Open cashier tills", severity,
		items, "Close each till under Finance → Cashier: count the cash and "
		       "record the variance.", "/cashier/sessions" if rows else None,
		front_desk_count=len(rows))
	return _outlet_check_result(check, warning)


def _local_pos_bills(property: str, bd: str) -> list[dict]:
	open_rows = frappe.get_all(
		"POS Order",
		filters={"property": property, "status": ("in", OPEN_POS)},
		fields=["name", "outlet", "status", "table_no", "room", "reservation",
		        "customer_name", "order_total", "kot_no", "kot_fired", "creation"],
		order_by="creation asc", limit_page_length=0)
	# served bills that were neither paid at the outlet, posted to a room nor
	# made complimentary - money nobody is holding
	served = frappe.db.sql(
		"""
		SELECT name, outlet, status, table_no, room, reservation, customer_name,
		       order_total, kot_no, creation
		FROM `tabPOS Order`
		WHERE property = %(p)s AND status = 'Delivered' AND IFNULL(paid, 0) = 0
		  AND IFNULL(posted_to_folio, 0) = 0 AND IFNULL(nc, 0) = 0
		  AND IFNULL(order_total, 0) > 0 AND DATE(creation) >= %(d)s
		ORDER BY creation
		""", {"p": property, "d": bd}, as_dict=True)
	items = []
	# an open bill nobody sent to the kitchen is named as such: it is cancelled
	# at the till with a reason, nothing to void
	for r, state in [(r, "open" if r.kot_fired else "open, not sent to kitchen")
	                 for r in open_rows] + \
			[(r, "served, not settled") for r in served]:
		items.append({
			"order": r.name,
			"bill_no": r.name,
			"kot_no": r.kot_no,
			"outlet": (r.outlet or "").split("-")[-1],
			"outlet_id": r.outlet,
			"table_no": r.table_no,
			"room": _room_no(r.room),
			"reservation": r.reservation,
			"guest_name": r.customer_name,
			"amount": flt(r.order_total),
			"status": r.status,
			"state": state,
			"opened_at": _iso(r.creation),
		})
	return items


def check_open_pos_bills(property: str, bd: str) -> dict:
	from kamra.erp_books import erp_pos_url

	items = [] if erp_pos_url() else _local_pos_bills(property, bd)
	# checks still open at outlets another point of sale runs
	# (kamra.outlet_checks); na_block_open_pos decides them the same way
	from kamra.outlet_checks import open_outlet_checks
	checks, warning = _read_open_outlets(open_outlet_checks, property, bd)
	for c in checks or []:
		items.append({
			"order": c["name"], "bill_no": c["name"], "kot_no": None,
			"outlet": c["outlet"], "outlet_id": None, "table_no": c["table"],
			"room": c["room"], "reservation": c["reservation"], "guest_name": None,
			"amount": c["amount"], "status": "Billed" if c["billed"] else "Open",
			"state": "served, not settled" if c["billed"] else "open",
			"opened_at": c["opened_at"],
		})
	places = _places(property)
	check = _check(
		"open_pos_bills", "Open restaurant bills",
		_severity(property, "open_pos_bills"), items,
		"Settle each bill at its outlet: take payment, charge it to an "
		"in-house room, mark it NC or cancel it.", "/pos",
		amount=_r(sum(i["amount"] for i in items), places))
	return _outlet_check_result(check, warning)


def check_departures_due(property: str, bd: str) -> dict:
	rows = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In",
		         "check_out_date": ("<=", bd)},
		fields=["name", "guest_name", "room", "check_in_date", "check_out_date"],
		order_by="check_out_date asc, name asc", limit_page_length=0)
	items = [_stay_cols(frappe.get_doc("Reservation", r.name)) for r in rows]
	if cint(_setting(property, "na_auto_extend")):
		# the run extends them one night itself (auto_extend_departures)
		return _check(
			"departures_due", "Departures still in house", "warn", items,
			"The audit extends each of these stays by one night and posts it. "
			"Check out anyone who has left before you run it.", "/")
	return _check(
		"departures_due", "Departures still in house",
		_severity(property, "departures_due"), items,
		"Check the guest out, or extend the stay if they are staying on. "
		"The audit does not post a night for a stay past its departure date.",
		"/")


def auto_extend_departures(property: str, bd: str) -> list[dict]:
	"""With na_auto_extend on: every stay still Checked In on or past its
	departure date gets one more night (departure = business date + 1)
	through the desk's own amend path, so availability, pricing and the
	audit trail are the same as pressing Extend stay. A stay that can't be
	extended (the room is booked) is left for the checklist."""
	if not cint(_setting(property, "na_auto_extend")):
		return []
	from frappe.utils import add_days

	from kamra.api import _amend_dates
	out = []
	for name in frappe.get_all(
		"Reservation", filters={"property": property, "status": "Checked In",
		                        "check_out_date": ("<=", bd)}, pluck="name",
		limit_page_length=0):
		doc = frappe.get_doc("Reservation", name)
		frappe.db.savepoint("na_auto_extend")
		try:
			# the audit is already role-gated; the night auditor may not
			# have write on Reservation
			doc.flags.ignore_permissions = True
			_amend_dates(doc, str(doc.check_in_date), add_days(bd, 1),
			             confirm_price=1, note="Extended one night by night audit")
			out.append({"reservation": name, "guest": doc.guest_name,
			            "room": _room_no(doc.room), "extended": True})
		except Exception as e:
			frappe.db.rollback(save_point="na_auto_extend")
			out.append({"reservation": name, "guest": doc.guest_name,
			            "room": _room_no(doc.room), "extended": False,
			            "error": frappe.utils.strip_html(str(e))[:200]})
	return out


def check_arrivals_pending(property: str, bd: str, run_at=None) -> dict:
	from kamra import no_show
	from kamra.folio import audit_clock, policy_fee
	pol = no_show.policy(property)
	run_at = run_at or audit_clock(property)
	names = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Confirmed",
		         "check_in_date": ("<=", bd)},
		order_by="check_in_date asc, name asc", pluck="name",
		limit_page_length=0)
	places = _places(property)
	items = []
	counts = {"no_show": 0, "hold": 0, "defer": 0}
	for name in names:
		res = frappe.get_doc("Reservation", name)
		o = no_show.audit_outcome(res, pol, bd, run_at)
		counts[o.outcome] += 1
		fee = 0.0
		if o.outcome == "no_show":
			if o.fee == "charge":
				fee = _r(policy_fee(res, pol.charge), places)
				label = f"No show - {pol.charge.lower()} fee"
			elif o.fee == "waived":
				label = f"No show - fee waived ({o.reason})"
			else:
				label = "No show - no fee"
		elif o.outcome == "hold":
			label = f"Held as a late arrival ({o.reason})"
		else:
			label = "Stays Due In until the next audit (one day later)"
		items.append({
			**_stay_cols(res),
			"eta": res.get("eta") or None,
			"outcome": o.outcome, "fee": o.fee, "fee_amount": fee,
			"policy": label,
		})
	return _check(
		"arrivals_pending", "Arrivals not checked in", "warn", items,
		"Check in guests who have arrived, flag Late arrival for those still "
		"coming, or cancel. Otherwise the no-show policy applies as shown.",
		"/", outcomes=counts)


def _expected_night(res, bd: str) -> tuple[float | None, str]:
	from kamra.folio import _nightly_room_rate, locked_night
	from kamra.shares import nightly_share_rate
	if res.get("share_group_id"):
		rate = nightly_share_rate(res, bd)
		if rate is not None:
			return float(rate), "shared nightly rate"
	locked = locked_night(res, bd)
	if locked is not None:
		return flt(locked.rate), "locked nightly rate"
	try:
		return flt(_nightly_room_rate(res, bd)), "reservation rate"
	except Exception:
		return None, "no rate"


def check_rate_variance(property: str, bd: str) -> dict:
	from kamra import revenue_basis as revenue
	from decimal import Decimal
	from kamra.ledger import _currency_places
	tol = flt(_setting(property, "na_rate_variance_tolerance"))
	rows = frappe.db.sql(
		"""
		SELECT COALESCE(NULLIF(fc.reservation, ''), f.reservation) AS reservation,
		       MIN(fc.parent) AS folio, SUM(fc.amount) AS posted,
		       COUNT(*) AS n_lines, MIN(IFNULL(fc.auto_posted, 0)) AS all_auto,
		       MAX(CASE WHEN fc.charge_type = 'Room' AND fc.idempotency_key LIKE 'pkg:%%' THEN 1 ELSE 0 END) AS has_pkg
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name
		LEFT JOIN `tabFolio Charge` orig ON orig.name = fc.reversal_of
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		WHERE f.property = %(p)s AND COALESCE(fc.stay_date, fc.posting_date) = %(d)s
		  AND """ + revenue.REVENUE_KIND + """ IN %(room_kinds)s
		  AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue', 'Payment')
		  AND IFNULL(fc.transaction_code, '') != '8900'
		  AND """ + revenue.AS_OF_DATE + """
		GROUP BY COALESCE(NULLIF(fc.reservation, ''), f.reservation)
		""", {"p": property, "d": bd, "room_kinds": revenue.ROOM_REVENUE_TYPES}, as_dict=True)
	from kamra.packages import included_package_amounts
	pkg_res = [r.reservation for r in rows if r.reservation and cint(r.get("has_pkg"))]
	pkg_map = included_package_amounts(property, bd, reservations=pkg_res)
	places = _currency_places(property)
	items = []
	for r in rows:
		if not r.reservation or not frappe.db.exists("Reservation", r.reservation):
			continue
		res = frappe.get_doc("Reservation", r.reservation)
		expected, basis = _expected_night(res, bd)
		if expected is None:
			continue
		extra_pkg = pkg_map.get((r.reservation, str(bd)), 0.0) if cint(r.get("has_pkg")) else 0.0
		posted = Decimal(str(r.posted or 0)) + Decimal(str(extra_pkg))
		diff = _r(posted - Decimal(str(expected)), places)
		if abs(diff) <= tol:
			continue
		items.append({
			"reservation": res.name, "guest_name": res.guest_name,
			"room": _room_no(res.room), "folio": r.folio,
			"posted": _r(posted, places), "expected": _r(expected, places),
			"difference": diff, "basis": basis, "lines": cint(r.n_lines),
			"manual": not cint(r.all_auto),
		})
	return _check(
		"rate_variance", "Room rate variances", "warn", items,
		"Compare with the booking: void and re-post a wrong room charge, or "
		"note why the rate was changed (a manual posting, a re-rate).",
		None, tolerance=tol)


def audit_day_window(property, day):
	"""Use actual rolls when known; otherwise convert the scheduled property cutoff to site time."""
	from datetime import datetime, time, timedelta
	from zoneinfo import ZoneInfo

	from frappe.utils import get_system_timezone

	prior = day - timedelta(days=1)
	closed = dict(frappe.db.sql("""
		SELECT business_date, MIN(finished_at) FROM `tabNight Audit Log`
		WHERE property=%s AND status='Closed' AND business_date IN (%s, %s)
		GROUP BY business_date""", (property, prior, day)))
	# Direct runs also roll the business date, even without the scheduler's run log.
	for closed_day, finished in frappe.db.sql("""
		SELECT business_date, MIN(modified) FROM `tabNight Audit Run`
		WHERE property=%s AND status IN ('Completed', 'Completed with Warnings')
		  AND business_date IN (%s, %s)
		GROUP BY business_date""", (property, prior, day)):
		closed.setdefault(closed_day, finished)
	site = ZoneInfo(get_system_timezone())
	zone = ZoneInfo(frappe.db.get_value("Property", property, "timezone") or site.key)
	at = time.fromisoformat(_setting(property, "night_audit_time") or "03:00")

	def cutoff(date):
		return datetime.combine(date, at, zone).astimezone(site).replace(tzinfo=None)

	start = closed.get(prior) or cutoff(day)
	end = closed.get(day) or cutoff(day + timedelta(days=1))
	open_day = frappe.db.get_value("Property", property, "business_date")
	if not closed.get(day) and open_day:
		if day > getdate(open_day):
			return start, start
		if day == getdate(open_day):
			end = max(end, now_datetime())
	return start, end


def approvals_waived(property: str, business_date: str) -> dict:
	from kamra.audit_pack_details import waiver_detail
	from kamra.pricing import property_currency

	day = getdate(business_date)
	start, end = audit_day_window(property, day)
	rows = frappe.db.sql("""
		SELECT actor, approver, creation, reference_doctype, reference_name, rationale,
		       before_snapshot, after_snapshot
		FROM `tabAgent Action Log`
		WHERE property=%s AND action_type='approval_waived_by_policy'
		  AND COALESCE(
		      COALESCE(NULLIF(JSON_VALUE(after_snapshot, '$.business_date'), ''),
		               NULLIF(JSON_VALUE(before_snapshot, '$.business_date'), '')) = %s,
		      creation >= %s AND creation < %s)
		ORDER BY creation DESC, name DESC""", (property, str(day), start, end), as_dict=True)
	home = property_currency(property)
	codes = sorted(frappe.get_all("Reason Code", pluck="name"), key=len, reverse=True) if rows else []
	items = [waiver_detail(row, home, codes) for row in rows]
	# A foreign waiver without a recorded conversion has an unknown home total.
	known = all(i["amount"] is None or i["amount_home"] is not None for i in items)
	total = _r(sum(flt(i["amount_home"]) for i in items), _places(property)) if known else None
	return {"title": _("Approvals waived by property policy"), "items": items,
	        "count": len(items), "total_amount_home": total}


def fixed_rate_variance(property: str, business_date: str) -> dict:
	from kamra.audit_pack_details import fixed_rate_detail
	from kamra.pricing import rates_include_tax

	rows = frappe.db.sql("""
		SELECT r.name AS reservation, r.room, r.guest_name AS guest, r.contract_tariff,
		       n.gst_rate, n.meal_amount, n.discount_reason,
		       log.actor, log.before_snapshot, log.after_snapshot,
		       n.rate AS fixed_rate_home, n.rate_code_amount AS published_rate_home
		FROM `tabReservation Night Rate` n JOIN `tabReservation` r ON r.name=n.parent
		LEFT JOIN `tabAgent Action Log` log ON log.name=(
		    SELECT a.name FROM `tabAgent Action Log` a WHERE a.property=r.property
		      AND a.reference_doctype='Reservation' AND a.reference_name=r.name
		      AND a.action_type='fixed_rate_set' AND a.creation < DATE_ADD(%(d)s, INTERVAL 1 DAY)
		    ORDER BY a.creation DESC, a.name DESC LIMIT 1)
		WHERE r.property=%(p)s AND n.stay_date=%(d)s AND r.check_in_date <= %(d)s
		  AND COALESCE(r.check_out_business_date, r.check_out_date) > %(d)s
		  AND r.status IN ('Checked In', 'Checked Out')
		  AND (n.fixed_rate=1 OR r.fixed_rate=1)
		  AND n.rate_code_amount > 0 AND n.rate IS NOT NULL
		ORDER BY r.name, n.idx""",
		{"p": property, "d": business_date}, as_dict=True)
	places = _places(property)
	inclusive = rates_include_tax(property)
	items = []
	for row in rows:
		item = fixed_rate_detail(row, places, inclusive)
		if item is not None:
			item["room"] = _room_no(row.room)
			items.append(item)
	items.sort(key=lambda i: abs(i["variance_home"]), reverse=True)
	return {"title": _("Fixed-rate variance against published rate"), "items": items, "count": len(items),
	        "total_variance_home": _r(sum(i["variance_home"] for i in items), places)}


def _local_room_postings(property: str, bd: str, end: str | None = None) -> tuple[list[dict], int]:
	from kamra import net_basis
	from kamra.audit_report import (
		_NATIVE_POSTING_MATCH,
		_NATIVE_POSTING_PERIOD,
		_ORDER_PATTERN,
		_native_revenue_joins,
	)
	b = net_basis.for_property(property)
	rows = frappe.db.sql("""
		SELECT bill.name AS bill_no, bill.name AS `order`, bill.kot_no, bill.table_no,
		       bill.outlet AS outlet_id, COALESCE(outlet.outlet_name, bill.outlet) AS outlet,
		       fc.parent AS folio, fc.amount, """ + b.net + """ AS net_amount, """ + b.vat + """ AS tax_amount,
		       fc.amount + IFNULL(fc.gst_amount,0) AS total, fc.posting_date AS posted_at,
		       COALESCE(NULLIF(fc.reservation,''), f.reservation) AS reservation,
		       COALESCE(r.guest_name,f.guest_name) AS guest_name,
		       COALESCE(room.room_number,SUBSTRING_INDEX(r.room,'-',-1)) AS room,
		       COALESCE(ordered.room_number,SUBSTRING_INDEX(bill.room,'-',-1)) AS bill_room,
		       (IFNULL(bill.room,'') != '' AND IFNULL(r.room,'') != '' AND bill.room != r.room) AS room_mismatch
		""" + _native_revenue_joins() + " AND " + _NATIVE_POSTING_MATCH + """
		LEFT JOIN `tabReservation` r ON r.name=COALESCE(NULLIF(fc.reservation,''), f.reservation) AND r.property=f.property
		LEFT JOIN `tabRoom` room ON room.name=r.room AND room.property=f.property
		LEFT JOIN `tabRoom` ordered ON ordered.name=bill.room AND ordered.property=f.property
		LEFT JOIN `tabPOS Outlet` outlet ON outlet.name=bill.outlet AND outlet.property=f.property
		""" + b.joins + _NATIVE_POSTING_PERIOD + """
		ORDER BY fc.posting_date, fc.creation, fc.name""",
		{"p": property, "start": bd, "end": end or bd, "order_pattern": _ORDER_PATTERN, **b.params}, as_dict=True)
	for row in rows:
		for field in ("amount", "net_amount", "tax_amount", "total"):
			row[field] = flt(row[field])
		row.posted_at = str(row.posted_at)
		row.room_mismatch = bool(row.room_mismatch)
	return rows, sum(row.room_mismatch for row in rows)


def _outlet_posting_item(row):
	return {**row, "order": row["name"], "bill_no": row["name"], "outlet_id": row["outlet"],
	        "outlet": row.get("outlet_name") or row["outlet"],
	        "total": row["amount"], "room_mismatch": row["mismatch"]}


def _room_posting_items(property: str, bd: str, pos_url: str | None):
	if pos_url:
		from kamra.outlet_checks import outlet_room_postings, read_outlet_report
		rows, warning = read_outlet_report(outlet_room_postings, property, bd)
		items = [_outlet_posting_item(r) for r in rows or []]
		mismatches = sum(i["room_mismatch"] for i in items)
	else:
		items, mismatches = _local_room_postings(property, bd)
		warning = None
	return items, mismatches, warning


def check_pos_room_postings(property: str, bd: str) -> dict:
	from kamra.erp_books import erp_pos_url

	pos_url = erp_pos_url()
	resolve = "/pos" if pos_url else "/pos-dashboard"
	items, mismatches, warning = _room_posting_items(property, bd, pos_url)
	if warning:
		return _check("pos_room_postings", "Outlet bills charged to rooms", "warn", [], warning["message"], resolve,
		              unverified=True, outlet_warning=warning, mismatches=None, amount=None)
	places = _places(property)
	return _check(
		"pos_room_postings", "Outlet bills charged to rooms",
		"warn" if mismatches else "info", items,
		"Eyeball each bill against the room and guest. A bill on the wrong "
		"room is moved with a folio transfer, not re-posted.", resolve,
		mismatches=mismatches,
		amount=_r(sum(i["total"] for i in items), places))


def check_high_balance(property: str) -> dict:
	places = _places(property)
	threshold = flt(_setting(property, "na_high_balance_threshold"))
	items = []
	if threshold > 0:
		rows = frappe.db.sql(
			"""
			SELECT f.name, f.folio_type, f.balance, f.reservation,
			       r.guest_name, r.room, r.check_out_date
			FROM `tabFolio` f
			LEFT JOIN `tabReservation` r ON r.name = f.reservation
			WHERE f.property = %(p)s AND f.status = 'Open'
			  AND (r.status = 'Checked In'
			       OR (f.folio_type = 'Group' AND IFNULL(f.reservation, '') = ''))
			""", {"p": property}, as_dict=True)
		from kamra.folio import project_settlement_balances
		project_settlement_balances(rows, property)
		rows = sorted((r for r in rows if r.balance > threshold), key=lambda r: r.balance, reverse=True)
		items = [{
			"folio": r.name, "folio_type": r.folio_type,
			"reservation": r.reservation, "guest_name": r.guest_name,
			"room": _room_no(r.room), "check_out_date": _iso(r.check_out_date),
			"balance": _r(r.balance, places),
		} for r in rows]
	return _check(
		"high_balance", "High balances in house", "warn", items,
		"Take a payment or an authorisation, or ask the guest to settle "
		"part of the bill.", None, threshold=threshold,
		enabled=threshold > 0)


def check_credit_limit(property: str) -> dict:
	from kamra.erp_books import RECEIVABLES_UNAVAILABLE_REASON, receivables_source
	from kamra.ledger import company_payer_of
	# the ERP's Customer receivables when it keeps them (its Payment Entry
	# receipts never reach this app's City Ledger), else the City Ledger
	places = _places(property)
	src = receivables_source(property, strict=False)
	if src.unavailable:
		return _check(
			"credit_limit", "Companies over their credit limit", "warn", [],
			f"{RECEIVABLES_UNAVAILABLE_REASON} Check company credit limits in "
			"the accounting system before billing more.", "/receivables",
			unverified=True)
	if src.in_erp:
		accounts = [a for a in src.rows if flt(a["credit_limit"]) > 0]
	else:
		accounts = frappe.get_all(
			"City Ledger Account",
			filters={"property": property, "disabled": 0, "credit_limit": (">", 0)},
			fields=["name", "company", "account_number", "credit_limit"])
	items = []
	if accounts:
		folios = frappe.db.sql(
			"""
			SELECT f.name, f.folio_type, f.reservation, f.group_booking,
			       f.balance, r.guest_name, r.room
			FROM `tabFolio` f
			LEFT JOIN `tabReservation` r ON r.name = f.reservation
			WHERE f.property = %(p)s AND f.status = 'Open'
			  AND f.folio_type != 'Account'
			  AND (r.status = 'Checked In'
			       OR (f.folio_type = 'Group' AND IFNULL(f.reservation, '') = ''))
			""", {"p": property}, as_dict=True)
		from kamra.folio import project_settlement_balances
		project_settlement_balances(folios, property)
		by_company: dict[str, list] = {}
		for f in folios:
			company = company_payer_of(f)
			if company:
				by_company.setdefault(company, []).append(f)
		for a in accounts:
			if src.in_erp:
				name, company, number = a["account"], a["company"], a["account_number"]
				limit = _r(a["credit_limit"], places)
				ar = _r(a["balance"], places)
			else:
				name, company, number = a.name, a.company, a.account_number
				limit = _r(a.credit_limit, places)
				ar = _r(frappe.db.sql(
					"""SELECT COALESCE(SUM(debit - credit), 0)
					   FROM `tabCity Ledger Entry` WHERE account = %s""", a.name)[0][0], places)
			mine = by_company.get(company) or []
			in_house = _r(sum(max(flt(f.balance), 0) for f in mine), places)
			exposure = _r(ar + in_house, places)
			if exposure <= limit:
				continue
			items.append({
				"account": name, "company": company,
				"account_number": number,
				"credit_limit": limit, "ar_balance": ar,
				"in_house": in_house, "exposure": exposure,
				"over_by": _r(exposure - limit, places),
				"folios": [{"folio": f.name, "reservation": f.reservation,
				            "guest_name": f.guest_name, "room": _room_no(f.room),
				            "balance": _r(f.balance, places)} for f in mine],
			})
	return _check(
		"credit_limit", "Companies over their credit limit", "warn", items,
		"Ask the company for a payment, or have Finance raise the limit "
		"before more is billed to them.", "/receivables", unverified=False)


def check_overdue_ar(property: str) -> dict:
	"""Companies with city ledger bills past their due date (invoice date +
	credit days), by company - what to chase before billing them more."""
	from kamra.erp_books import RECEIVABLES_UNAVAILABLE_REASON, receivables_source
	from kamra.ledger import (
		_account_position,
		_age_buckets,
		aging_date,
		effective_credit_days,
	)
	items = []
	places = _places(property)
	eps = 0.5 * (10 ** -places)
	src = receivables_source(property, strict=False)
	if src.unavailable:
		return _check(
			"overdue_ar", "Companies with overdue bills", "warn", [],
			f"{RECEIVABLES_UNAVAILABLE_REASON} Check overdue accounts in "
			"the accounting system before billing more.", "/receivables",
			total=None, unverified=True)
	if src.in_erp:
		today = aging_date(property)
		for a in src.rows:
			pos = _age_buckets(a["open_items"], a["unapplied_credit"], today, places=places)
			if pos["overdue"] <= eps:
				continue
			items.append({
				"account": a["account"], "company": a["company"],
				"account_number": a["account_number"],
				"credit_days": effective_credit_days(a["account"], property),
				"overdue": pos["overdue"], "d1_30": pos["d1_30"],
				"d31_60": pos["d31_60"], "d61_90": pos["d61_90"],
				"d90p": pos["d90p"],
				"oldest_due_date": pos["oldest_overdue_due_date"],
				"balance": _r(a["balance"], places),
			})
	else:
		for a in frappe.get_all(
				"City Ledger Account",
				filters={"property": property, "disabled": 0},
				fields=["name", "company", "account_number", "credit_limit"],
				limit_page_length=0):
			pos = _account_position(a.name)
			if pos["overdue"] <= eps:
				continue
			items.append({
				"account": a.name, "company": a.company,
				"account_number": a.account_number,
				"credit_days": pos["credit_days"],
				"overdue": pos["overdue"], "d1_30": pos["d1_30"],
				"d31_60": pos["d31_60"], "d61_90": pos["d61_90"],
				"d90p": pos["d90p"],
				"oldest_due_date": pos["oldest_overdue_due_date"],
				"balance": _r(pos["open_balance"] - pos["unapplied_credit"], places),
			})
	items.sort(key=lambda r: -r["overdue"])
	return _check(
		"overdue_ar", "Companies with overdue bills", "warn", items,
		"Chase the company for payment. Credit control (Settings, Finance) can "
		"warn or block more billing to a company with overdue bills.", "/receivables",
		total=_r(sum(r["overdue"] for r in items), places), unverified=False)


def _unverified_gl_tieout(property: str, bd: str, reason: str,
                          error_code: str = "HSP-TIEOUT-UNVERIFIED") -> dict:
	return {
		"ok": False,
		"status": "Unverified",
		"category": "1a",
		"in_balance": False,
		"error_code": error_code,
		"cause": "restricted" if error_code == "HSP-TIEOUT-PERM-001" else "unavailable",
		"reason": reason,
		"property": property,
		"business_date": bd,
		"total_variance": None,
		"controls": [],
	}


def _verified_gl_controls(result):
	from decimal import ROUND_HALF_UP, Decimal, localcontext
	from math import isfinite

	if result.get("ok") is False:
		return False

	def finite(value):
		try:
			return type(value) in (float, int) and isfinite(value)
		except OverflowError:
			return False

	required = {"guest_ledger", "guest_advance_received", "guest_ledger_clearing", "room_tax_revenue", "city_ledger_ar"}
	rows = result.get("controls")
	total = result.get("total_variance")
	tolerance = result.get("tolerance")
	if not (isinstance(rows, list) and finite(total)
	        and total >= 0 and finite(tolerance) and tolerance >= 0):
		return False
	currency = result.get("currency")
	if "currency" in result and (not isinstance(currency, str) or not currency.strip()):
		return False
	places = result.get("precision")
	if places is None:
		from kamra.pricing import _minor_unit
		places = _minor_unit(currency)
	if type(places) is not int or not 0 <= places <= 20:
		return False
	quantum = Decimal(1).scaleb(-places)

	def minor_units(value):
		amount = Decimal(str(value))
		with localcontext() as context:
			context.prec = max(context.prec, amount.adjusted() + places + 2)
			return int(amount.quantize(quantum, rounding=ROUND_HALF_UP).scaleb(places))

	def valid_vouchers(source):
		if "unmatched_vouchers_truncated" in source and not isinstance(source["unmatched_vouchers_truncated"], bool):
			return False
		vouchers = source.get("unmatched_vouchers", [])
		if not isinstance(vouchers, list) or len(vouchers) > _UNMATCHED_VOUCHER_LIMIT:
			return False
		for item in vouchers:
			if not isinstance(item, dict):
				return False
			for key in ("voucher_type", "voucher_no"):
				if not isinstance(item.get(key), str) or not item[key].strip():
					return False
			reason = item.get("reason")
			if not isinstance(reason, str) or reason not in _UNMATCHED_VOUCHER_REASONS:
				return False
			for key in ("bucket_key", "bucket_label", "account", "posting_date", "party_type", "party"):
				if key in item and not isinstance(item[key], str):
					return False
			posting_date = item.get("posting_date", "")
			if posting_date:
				if not _ISO_DATE_RE.match(posting_date):
					return False
				try:
					date.fromisoformat(posting_date)
				except ValueError:
					return False
			if not finite(item.get("amount")) or abs(minor_units(item["amount"])) >= 2**53 - 1:
				return False
		return True

	if not valid_vouchers(result):
		return False
	seen = set()
	absolute_total = 0
	clearing_units = 0
	other_balanced = True
	balanced = True
	for row in rows:
		if not isinstance(row, dict) or not valid_vouchers(row):
			return False
		if not all(finite(row.get(k)) for k in ("gl_balance", "subledger_balance", "variance")):
			return False
		key = row.get("key")
		if not isinstance(key, str) or not key.strip() or key in seen:
			return False
		seen.add(key)
		variance = row["variance"]
		units = minor_units(variance)
		if minor_units(row["gl_balance"]) - minor_units(row["subledger_balance"]) != units:
			return False
		within = abs(variance) <= tolerance
		if row.get("status") != ("Balanced" if within else "Variance"):
			return False
		if key == "guest_ledger_clearing":
			clearing_units = units
		else:
			other_balanced = other_balanced and within
		balanced = balanced and within
		absolute_total += abs(units)
	if not required.issubset(seen) or absolute_total != minor_units(total):
		return False
	category = result.get("category")
	if category in (3, "3") or result.get("reconciliation") == "explained":
		timing = result.get("reconciled_timing")
		fingerprint = result.get("fingerprint")
		if not (category in (3, "3") and result.get("reconciliation") == "explained"
		        and isinstance(timing, dict) and timing.get("proof") == "P"
		        and isinstance(fingerprint, str) and fingerprint.replace("\ufeff", "").strip()
		        and timing.get("fingerprint") == fingerprint and finite(timing.get("amount"))):
			return False
		amount_units = minor_units(timing["amount"])
		unexplained = result.get("unexplained_variance")
		if "unexplained_variance" in result and (not finite(unexplained) or unexplained != 0):
			return False
		timing_variance = result.get("timing_variance")
		if "timing_variance" in result and (not finite(timing_variance) or minor_units(timing_variance) != clearing_units):
			return False
		if "items" in timing:
			if not isinstance(timing["items"], list):
				return False
			# Keep invoice units and partial sums strictly below JavaScript MAX_SAFE_INTEGER in magnitude.
			unit_limit = 2**53 - 1
			item_total = 0
			for item in timing["items"]:
				if not isinstance(item, dict) or not finite(item.get("amount")):
					return False
				units = minor_units(item["amount"])
				item_total += units
				if abs(units) >= unit_limit or abs(item_total) >= unit_limit:
					return False
			if item_total != amount_units:
				return False
		return (clearing_units + amount_units == 0 and other_balanced
		        and result.get("in_balance") is True and result.get("status") == "Balanced")
	return ((balanced == (total <= tolerance))
	        and result.get("in_balance") is balanced
	        and result.get("status") == ("Balanced" if balanced else "Variance"))


def _call_tieout(method, property, bd, *, response_types=(dict, NoneType), **fields):
	"""Call an optional GL control tie-out bridge script.

	Returns None when the bridge script is absent or disabled (inert on non-ERP
	sites). On any runtime or permission failure, fails closed as Unverified
	without leaving raw bridge messages in frappe.local.message_log.
	"""
	from kamra import erp_bridge

	before_log = len(getattr(frappe.local, "message_log", None) or ())
	try:
		if method == CLOSE_GATE_TIEOUT_METHOD and not fields.get("company") and frappe.get_meta("Property").has_field("company"):
			fields["company"] = frappe.db.get_value("Property", property, "company")
		result = erp_bridge.bridge_call(
			method, response_types=response_types, property=property, business_date=bd, **fields)
	except Exception as exc:
		log = getattr(frappe.local, "message_log", None)
		if isinstance(log, list) and len(log) > before_log:
			del log[before_log:]
		if isinstance(exc, frappe.PermissionError):
			return _unverified_gl_tieout(
				property, bd,
				"Accounting GL control tie-out requires Finance, Night Auditor, or Hotel Admin access to verify.",
				error_code="HSP-TIEOUT-PERM-001",
			)
		return _unverified_gl_tieout(
			property, bd,
			"Accounting GL control tie-out could not be verified.",
		)
	if result is None:
		return None
	if not isinstance(result, dict):
		return _unverified_gl_tieout(
			property, bd,
			"Accounting GL control tie-out returned an unexpected response.",
		)
	return result


def _fetch_close_gate_tieout(property, bd, company):
	return _call_tieout(CLOSE_GATE_TIEOUT_METHOD, property, bd, company=company, response_types=(dict,))


def passes_gate(g2):
	return (
		g2.get("status") == "Balanced" and g2.get("in_balance") is True and g2.get("evidence_verified") is True
	) or (
		g2.get("status") == "Unverified" and g2.get("finance_mode") == "external-parked" and g2.get("zero_gl_ok") is True
	)


def _fetch_gl_control_tieout(property: str, bd: str) -> dict | None:
	result = _call_tieout(GL_CONTROL_TIEOUT_METHOD, property, bd)
	if result is None:
		return None
	status = str(result.get("status") or "").strip()
	if status not in ("Balanced", "Variance", "Unverified"):
		unverified = _unverified_gl_tieout(
			property, bd,
			str(result.get("reason") or "").strip()
			or "Accounting GL control tie-out could not be verified.",
		)
		unverified.update({key: result[key] for key in ("error_code", "refusal_code", "remedy", "fingerprint", "category")
		                   if result.get(key)})
		return unverified
	if status == "Unverified":
		return {**result, "total_variance": None}
	if not _verified_gl_controls(result):
		return _unverified_gl_tieout(property, bd, result.get("reason") or _("Accounting GL control rows and summary could not be reconciled."))
	return result


def has_cutoff_close_role(property: str, user: str | None = None) -> bool:
	from kamra.authz import enabled_at_property
	user = user or frappe.session.user
	# Administrator inherits all effective roles. Approval needs an actual assignment.
	assigned_candidates = set(GL_VARIANCE_OVERRIDE_ROLES).intersection(frappe.get_roles(user))
	return bool(assigned_candidates) and bool(frappe.db.exists("Has Role", {
		"parenttype": "User", "parent": user, "role": ("in", tuple(assigned_candidates)),
	})) and enabled_at_property(user, property)


def can_override_gl_variance(property: str, user: str | None = None) -> bool:
	return has_cutoff_close_role(property, user) and (
		_setting(property, "allow_na_gl_variance_override") == 1
	)


def is_cutoff_timing(summary: dict) -> bool:
	items = summary.get("reconciling_items")
	cutoff_reasons = ("consolidated_after_as_of_date", "later_posting_date_unconsolidated")
	return summary.get("variance_kind") == "timing" and isinstance(items, list) and bool(items) and all(
		isinstance(item, dict) and item.get("reason") in cutoff_reasons for item in items
	)


def _tieout_permits_override(summary: dict) -> bool:
	if summary.get("category") in ("1a", "2-hard") or any(
		isinstance(item, dict) and item.get("reason") == "merge_failed"
		for item in summary.get("reconciling_items") or []
	):
		return False
	if "approvable" in summary:
		return summary["approvable"] is True and summary.get("category") in ("1b", "2")
	if not any(key in summary for key in ("variance_kind", "timing_variance", "override_allowed")):
		return True  # Bridges before v8 only supplied control totals.
	return is_cutoff_timing(summary) or (
		summary.get("override_allowed") is True and summary.get("variance_kind") == "unexplained"
	)


def validate_gl_variance_override(property: str, check: dict, reason: str) -> None:
	action = gl_action_for_reader(check)
	if check.get("unverified"):
		message = _("Accounting GL control tie-out is unverified and cannot be overridden.")
		frappe.throw(f"{message} {action}")
	if not can_override_gl_variance(property):
		message = _("Overriding an accounting GL control tie-out variance requires Finance or Hotel Admin access and an enabled property policy.")
		frappe.throw(f"{message} {action}", frappe.PermissionError)
	if check.get("approvable") is False or check.get("can_override_gl_variance") is False or not _tieout_permits_override(check.get("summary") or {}):
		frappe.throw(action, frappe.PermissionError)
	if len(reason) < 10:
		frappe.throw(_("Give a reason of at least 10 characters for overriding an accounting GL control tie-out variance."))


_CLOSE_PERMISSION = "Finance or Night Auditor must run the close."
_RETRY_POS_MERGE = "Retry the failed POS merge named below before closing the business date."
_CLOSE_OUTLET_TILL = "Close the outlet till named below. Its bills then post to the general ledger and the control account balances."
_REVIEW_POSTED_INVOICE = "Review the invoice posted after cutoff"
_WAIT_FOR_POS_MERGE = "Wait for the POS merge to finish, then reload End of Day."


def _tieout_action(result: dict, close_gate=False, *, first_balanced=False) -> tuple[str, str]:
	"""Return the Desk translation key and the existing session-language action."""
	category = result.get("category")
	if close_gate:
		if result.get("status") != "Variance" or category == "1a":
			action = "Evidence check needed"
		elif category == "2-hard":
			action = _RETRY_POS_MERGE
		elif first_balanced and category == "1b" and result.get("voucher_exceptions"):
			action = "A bill is posted to another property. Correct the posting; it cannot be approved."
		else:
			action = "Reconcile the control account variance in Accounting before closing the business date."
		return action, _(action)
	reasons = {item.get("reason") for item in result.get("reconciling_items") or [] if isinstance(item, dict)}
	if category == "2-hard" or "merge_failed" in reasons:
		return _RETRY_POS_MERGE, _(_RETRY_POS_MERGE)
	if str(category) == "2" or (category is None and result.get("variance_kind") == "timing"):
		if reasons & {"open_till", "later_posting_date_unconsolidated"}:
			return _CLOSE_OUTLET_TILL, _(_CLOSE_OUTLET_TILL)
		outstanding = reasons - {"consolidated_after_as_of_date"}
		if reasons and not outstanding:
			return _REVIEW_POSTED_INVOICE, _(_REVIEW_POSTED_INVOICE)
		if outstanding and outstanding <= {"merge_queued", "unconsolidated_closed_till", "unconsolidated_clearing_tender"}:
			return _WAIT_FOR_POS_MERGE, _(_WAIT_FOR_POS_MERGE)
	action = "Reconcile the control account variance in Accounting before closing the business date."
	return action, action


def check_gl_control_tieout(property: str, bd: str) -> dict:
	"""Reconcile hotel control subledgers against live Accounting GL balances."""
	result = _fetch_gl_control_tieout(property, bd)
	check = _gl_control_check(property, result)
	gate = _fetch_close_gate_tieout(property, bd, (result or {}).get("company"))
	if gate is None:
		return check
	check["summary"] = {**(result or {}), "close_gate": {
		key: gate.get(key) for key in ("status", "category", "remedy", "voucher_exceptions")
	}}
	if passes_gate(gate):
		if result is None:
			check["summary"]["gate_only_decision"] = "external-parked" if gate.get("finance_mode") == "external-parked" and gate.get("status") == "Unverified" else "balanced"
			check["action"] = ("Accounting is kept in external books." if check["summary"]["gate_only_decision"] == "external-parked"
			                   else "Accounting GL control balances agree.")
		return check
	code = gate.get("refusal_code") or gate.get("error_code")
	if check["unverified"]:
		remedies = [check.get("remedy") or check["action"], gate.get("remedy") or gate.get("reason")]
		check["remedy"] = " · ".join(dict.fromkeys(r for r in remedies if r))
		if code == "HSP-TIEOUT-PERM-001":
			check.update(refusal_code=code, action=_CLOSE_PERMISSION, action_key=_CLOSE_PERMISSION)
		return check
	if (gate.get("status") == "Variance" and gate.get("category") in ("1b", "2", 2)
	        and gate.get("approvable", True) is True and code != "HSP-TIEOUT-PERM-001"
	        and check["count"] and check.get("fingerprint") and check["fingerprint"] == gate.get("fingerprint")):
		return check
	evidence = gate.get("status") != "Variance" or gate.get("category") == "1a"
	action_key, action = _tieout_action(
		gate, close_gate=True, first_balanced=(not check["count"] and not check["unverified"]))
	remedy = gate.get("remedy") or gate.get("reason") or action
	if check["count"]:
		remedy = f"{check.get('remedy') or check['action']} · {remedy}"
		if (check.get("category") == "2-hard" and gate.get("category") == "1b"
		        and gate.get("approvable") is True and not evidence):
			# The failed merge still needs repair even when the approval evidence differs.
			action_key, action = _tieout_action(result)
	check.update(severity="block", count=max(check["count"], int(not evidence)), unverified=evidence,
	             category=gate.get("category") or ("1a" if evidence else "1b"), action_key=action_key,
	             action=action, remedy=remedy, approvable=False, can_override_gl_variance=False)
	if code:
		check["refusal_code"] = code
		if code == "HSP-TIEOUT-PERM-001":
			check["action"] = check["action_key"] = _CLOSE_PERMISSION
	return check


def _gl_control_check(property, result):
	if result is None:
		return _check(
			"gl_control_tieout", "Accounting GL control tie-out", "info", [],
			"Accounting GL control tie-out is not enabled for this property.",
			None, unverified=False, summary=None, can_override_gl_variance=False)
	status = str(result.get("status") or "").strip()
	metadata = {k: result[k] for k in ("category", "remedy", "fingerprint", "reconciliation", "reconciled_timing")
	            if k in result}
	if code := result.get("refusal_code") or result.get("error_code"):
		metadata["refusal_code"] = code
	if "approvable" in result:
		metadata["approvable"] = False
	controls = [dict(row) for row in (result.get("controls") or []) if isinstance(row, dict)]
	if result.get("in_balance") is True and status == "Balanced":
		return _check(
			"gl_control_tieout", "Accounting GL control tie-out", "block", [],
			_("The Guest Ledger Clearing difference is explained by post-cutoff consolidation.")
			if result.get("reconciliation") == "explained" and result["reconciled_timing"]["amount"] != 0
			else "All five accounting GL control buckets agree within currency tolerance.",
			None, unverified=False, summary=result, can_override_gl_variance=False, **metadata)
	variances = [row for row in controls if row.get("status") != "Balanced"]
	if not variances and status == "Variance" and result.get("category") in ("1b", "2", "2-hard"):
		variances = [{"status": status, "category": result["category"]}]
	if status == "Unverified" or result.get("category") == "1a" or not variances:
		return _check(
			"gl_control_tieout", "Accounting GL control tie-out", "block", [],
			_CLOSE_PERMISSION if metadata.get("refusal_code") == "HSP-TIEOUT-PERM-001"
			else result.get("reason") or "Accounting GL control tie-out could not be verified. Configure control accounts and verify balances before closing.",
			None, unverified=True, summary=result, can_override_gl_variance=False, **metadata)
	eligible = _tieout_permits_override(result)
	if "approvable" in result:
		metadata["approvable"] = eligible
	fingerprint = result.get("fingerprint")
	if not isinstance(fingerprint, str) or not fingerprint.strip():
		metadata.pop("fingerprint", None)
		metadata["expected_evidence"] = _legacy_gl_digest({"summary": result})
	assigned = has_cutoff_close_role(property)
	policy_enabled = _setting(property, "allow_na_gl_variance_override") == 1
	can_override = eligible and assigned and policy_enabled
	action_key, action = _tieout_action(result)
	return _check(
		"gl_control_tieout", "Accounting GL control tie-out", "block", variances,
		action, None, action_key=action_key, unverified=False, summary=result,
		can_override_gl_variance=can_override, has_cutoff_close_role=assigned,
		gl_override_policy_enabled=policy_enabled, **metadata)


def _ack_metadata(ack: dict) -> dict:
	return {key: ack[key] for key in ("code", "key", "title", "count", "by", "by_name", "at", "note") if key in ack}


def _visible_acknowledgements(acks: list[dict]) -> list[dict]:
	from kamra.dashboards import sees_figures
	return acks if sees_figures() else [_ack_metadata(ack) for ack in acks]


def _restricted_gl_action(row, summary):
	"""Rebuild guidance from the decision, including for previously saved prechecks."""
	if row.get("refusal_code") == "HSP-TIEOUT-PERM-001":
		key = _CLOSE_PERMISSION
	elif row.get("unverified"):
		key = "Evidence check needed"
	elif row.get("severity") == "info":
		key = "Accounting GL control tie-out is not enabled for this property."
		if summary.get("close_gate"):
			key = ("Accounting is kept in external books." if summary["close_gate"].get("status") == "Unverified"
			       else "Accounting GL control balances agree.")
	elif row.get("count"):
		first_action = _tieout_action(summary)
		if row.get("action_key") == first_action[0]:
			return first_action
		gate = summary.get("close_gate") or {}
		if gate.get("status") == "Variance" and row.get("approvable") is False:
			return _tieout_action(
				gate, close_gate=True,
				first_balanced=(summary.get("in_balance") is True and summary.get("status") == "Balanced"))
		return first_action
	elif row.get("refusal_code"):
		key = "Evidence check needed"
	elif summary.get("reconciliation") == "explained":
		key = "The Guest Ledger Clearing difference is explained by post-cutoff consolidation."
	else:
		key = "All five accounting GL control buckets agree within currency tolerance."
	return key, _(key)


def gl_action_for_reader(check):
	from kamra.dashboards import sees_figures
	if sees_figures():
		return _(check["action"])
	return _restricted_gl_action(check, check.get("summary") or {})[1]


def _redact_check_figures(checks: list[dict] | None) -> list[dict]:
	"""Strip GL financial totals from prechecks when the user cannot see figures."""
	if not checks:
		return []
	from kamra.dashboards import sees_figures
	if sees_figures():
		return checks
	out = []
	for check in checks:
		row = dict(check)
		if isinstance(row.get("acknowledgement"), dict):
			row["acknowledgement"] = _ack_metadata(row["acknowledgement"])
		if row.get("key") == "gl_control_tieout":
			summary = row.get("summary") or {}
			row.pop("remedy", None)
			row["action_key"], row["action"] = _restricted_gl_action(row, summary)
			row.pop("reconciled_timing", None)
			row.pop("unmatched_vouchers", None)
			row.pop("unmatched_vouchers_truncated", None)
			row["summary"] = None
			if summary.get("category") in (3, "3") and _verified_gl_controls(summary):
				doc_fields = ("pos_invoice", "till", "pos_opening_entry", "pos_closing_entry")
				row["summary"] = {
					"status": "Balanced", "in_balance": True, "category": summary["category"],
					"reconciliation": "explained", "figures_hidden": True,
					"reconciled_timing": {"proof": "P", "items": [
						{k: item[k] for k in doc_fields if isinstance(item.get(k), str)}
						for item in summary["reconciled_timing"].get("items") or [] if isinstance(item, dict)
					]},
				}
				row["items"] = []
			elif summary.get("status") == "Variance" and (summary.get("variance_kind") or summary.get("category")):
				row["summary"] = {
					"status": "Variance",
					**{k: summary[k] for k in ("variance_kind", "category") if k in summary},
					"override_allowed": _tieout_permits_override(summary),
					"reconciling_items": [
						{k: item[k] for k in ("till", "outlet", "reason", "pos_invoice", "pos_opening_entry", "pos_closing_entry") if isinstance(item.get(k), str)}
						for item in summary.get("reconciling_items") or [] if isinstance(item, dict)
					],
				}
			if gate := summary.get("close_gate"):
				row["summary"] = {**(row["summary"] or {}), "close_gate": {k: gate.get(k) for k in ("status", "category")}}
			row["items"] = [
				{k: v for k, v in item.items() if k not in _TIEOUT_MONEY_KEYS}
				if isinstance(item, dict) else item
				for item in (row.get("items") or [])
			]
		out.append(row)
	return out


def check_room_status(property: str, business_date: str | None = None) -> dict:
	from kamra.business_date import get_business_date
	bd = getdate(business_date or get_business_date(property))
	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "housekeeping_status", "occupancy_status",
		        "os_oo_until", "os_oo_reason"],
		limit_page_length=0)
	in_house: dict[str, dict] = {}
	for r in frappe.get_all(
			"Reservation",
			filters={"property": property, "status": "Checked In",
			         "room": ("is", "set")},
			fields=["name", "room", "guest_name"], limit_page_length=0):
		in_house.setdefault(r.room, r)
	items = []
	for room in rooms:
		guest = in_house.get(room.name)
		issue = None
		if guest and room.occupancy_status != "Occupied":
			issue = "Guest in house, room board shows Vacant"
		elif not guest and room.occupancy_status == "Occupied":
			issue = "Room board shows Occupied, no guest in house"
		elif guest and room.housekeeping_status == "Out of Order":
			issue = "Out of order room has an in-house guest"
		elif (
			not guest
			and room.housekeeping_status == "Out of Service"
			and room.get("os_oo_until")
			and getdate(room.os_oo_until) < bd
		):
			issue = "Out of service return date passed"
		if not issue:
			continue
		items.append({
			"room": room.room_number, "room_id": room.name,
			"front_office": "Occupied" if guest else "Vacant",
			"room_board": room.occupancy_status or "Vacant",
			"housekeeping_status": room.housekeeping_status,
			"reservation": guest.name if guest else None,
			"guest_name": guest.guest_name if guest else None,
			"issue": issue,
		})
	items.sort(key=lambda i: (len(str(i["room"])), str(i["room"])))
	return _check(
		"room_status", "Room status discrepancies", "warn", items,
		"Walk the room: release a room left Occupied after check-out, or "
		"correct the board for a room that is in use.", "/housekeeping-board")


def check_departed_balances(property: str) -> dict:
	places = _places(property)
	min_bal = 0.9 * (10 ** -places)
	rows = frappe.db.sql(
		"""
		SELECT f.name, f.folio_type, f.balance, f.reservation,
		       r.guest_name, r.room, r.check_out_date
		FROM `tabFolio` f
		JOIN `tabReservation` r ON r.name = f.reservation
		WHERE f.property = %(p)s AND f.status = 'Open'
		  AND r.status = 'Checked Out'
		ORDER BY r.check_out_date DESC
		""", {"p": property}, as_dict=True)
	from kamra.folio import project_settlement_balances
	project_settlement_balances(rows, property)
	rows = [r for r in rows if abs(r.balance) > min_bal]
	items = [{
		"folio": r.name, "folio_type": r.folio_type,
		"reservation": r.reservation, "guest_name": r.guest_name,
		"room": _room_no(r.room), "check_out_date": _iso(r.check_out_date),
		"balance": _r(r.balance, places),
	} for r in rows]
	return _check(
		"departed_balances", "Balances on departed stays", "warn", items,
		"Collect, refund, move to the city ledger or write off with an "
		"allowance, then close the folio.", None)


def check_charges_outside_stay(property: str, bd: str) -> dict:
	"""Detect standing auto-posted night charges outside their stay's [check_in, check_out) window (§9.4 / §13.3).

	Ignores departure/arrival fixed charges, manual/outlet/pkgover lines, voided pairs,
	day-use charges on check_in_date, historical closed Checked Out stays, and closed
	ERPNext-invoiced folios already covered by a submitted credit note.
	"""
	from kamra import folio as folio_mod
	from kamra import stay_window

	# Static NOT_VOIDED predicate is inlined in the query below (Semgrep frappe-sql-format-injection).
	sales_inv_fn = getattr(folio_mod, "sales_invoice_field", lambda: [])
	_line_tax = getattr(folio_mod, "_line_tax", stay_window._fallback_line_tax)
	get_meta = getattr(frappe, "get_meta", None)
	has_source_ref = bool(get_meta and get_meta("Folio Charge").has_field("source_ref"))
	has_sales_inv = bool(sales_inv_fn())

	rows = frappe.db.sql(
		"""
		SELECT
			fc.name AS charge, fc.parent AS folio, fc.posting_date, fc.stay_date,
			fc.charge_type, fc.amount, fc.gst_rate, fc.gst_amount,
			fc.tax_as_posted, fc.total, fc.auto_posted,
			fc.idempotency_key, fc.fixed_charge_key,
			fc.native_pos_order,
			f.status AS folio_status, f.invoice_number,
			f.balance AS folio_balance, f.grand_total AS folio_grand_total,
			r.name AS reservation, r.status AS reservation_status,
			r.guest_name, r.room, r.check_in_date, r.check_out_date
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		JOIN `tabReservation` r ON r.name = COALESCE(NULLIF(fc.reservation, ''), f.reservation)
		WHERE f.property = %(p)s
		  AND fc.auto_posted = 1
		  AND IFNULL(fc.native_pos_order, '') = ''
		  AND (fc.charge_type IN ('Room', 'Room Levy', 'Extra Guests', 'Meal Plan', 'Rate Adjustment')
		       OR fc.idempotency_key LIKE 'pkg:%%'
		       OR fc.fixed_charge_key REGEXP ':[0-9]{4}-[0-9]{2}-[0-9]{2}$')
		  AND IFNULL(fc.reversal_of, '') = ''
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabFolio Charge` v
		      WHERE v.parent = fc.parent AND v.reversal_of = fc.name
		  )
		  AND (r.status IN ('Confirmed', 'Held', 'Pending Payment', 'Checked In')
		       OR (r.status = 'Checked Out' AND f.status = 'Open'))
		  AND (COALESCE(fc.stay_date, fc.posting_date) < r.check_in_date
		       OR COALESCE(fc.stay_date, fc.posting_date) >= GREATEST(r.check_out_date, r.check_in_date + INTERVAL 1 DAY))
		ORDER BY r.name ASC, COALESCE(fc.stay_date, fc.posting_date) ASC, fc.name ASC
		""",
		{"p": property},
		as_dict=True,
	)

	if rows and has_source_ref:
		charge_names = sorted({r.get("charge") for r in rows if isinstance(r, dict) and r.get("charge")})
		if charge_names:
			sr_map = {
				sr["name"]: sr.get("source_ref")
				for sr in (
					frappe.get_all(
						"Folio Charge",
						filters={"name": ["in", charge_names]},
						fields=["name", "source_ref"],
					)
					or ()
				)
			}
			for r in rows:
				if isinstance(r, dict) and not r.get("source_ref"):
					r["source_ref"] = sr_map.get(r.get("charge")) or ""
	if rows and has_sales_inv:
		folio_names = sorted({r.get("folio") for r in rows if isinstance(r, dict) and r.get("folio")})
		if folio_names:
			si_map = {
				si["name"]: si.get("sales_invoice")
				for si in (
					frappe.get_all(
						"Folio",
						filters={"name": ["in", folio_names]},
						fields=["name", "sales_invoice"],
					)
					or ()
				)
			}
			for r in rows:
				if isinstance(r, dict) and not r.get("sales_invoice"):
					r["sales_invoice"] = si_map.get(r.get("folio")) or ""

	places = _places(property)
	unit = Decimal(10) ** -places
	bd_date = getdate(bd)
	eligible_statuses = frozenset(("Confirmed", "Held", "Pending Payment", "Checked In", "Checked Out"))

	# Filter candidates with stay_window's canonical allow-list and stay window rules.
	candidates: list[tuple[dict, object, Decimal]] = []
	closed_sinv_gross: dict[str, tuple[dict, Decimal]] = {}
	for r in rows or ():
		if not isinstance(r, dict):
			continue
		res_status = (r.get("reservation_status") or "").strip()
		if res_status not in eligible_statuses:
			continue
		if res_status == "Checked Out" and (r.get("folio_status") or "") == "Closed":
			continue
		if not r.get("check_in_date") or not r.get("check_out_date"):
			continue
		night = stay_window._classify_night_charge(r)
		if night is None:
			continue
		win_start, win_end = stay_window.window(r.get("check_in_date"), r.get("check_out_date"))
		if win_start <= night < win_end:
			continue
		amt = Decimal(str(r.get("amount") or 0))
		gross = amt + _line_tax(r, amt)
		candidates.append((r, night, gross))
		if (r.get("folio_status") or "") == "Closed" and r.get("sales_invoice"):
			fname = r.get("folio")
			if fname:
				prev_row, prev_sum = closed_sinv_gross.get(fname, (r, Decimal(0)))
				closed_sinv_gross[fname] = (prev_row, prev_sum + gross)

	# Exclude closed ERPNext-invoiced folios already covered by a submitted credit note (§6.2).
	settled_closed_folios: set[str] = set()
	for fname, (sample, req_gross) in closed_sinv_gross.items():
		folio_row = {
			"name": fname,
			"folio": fname,
			"sales_invoice": sample.get("sales_invoice"),
			"balance": float(sample.get("folio_balance") or 0),
			"grand_total": float(sample.get("folio_grand_total") or 0),
		}
		cov = stay_window._erp_credit_note_coverage(folio_row, property, req_gross, unit, lock=False)
		if cov.get("covered"):
			settled_closed_folios.add(fname)

	items = []
	total_amount = Decimal(0)
	for r, night, gross in candidates:
		if r.get("folio") in settled_closed_folios:
			continue
		total_amount += gross
		items.append({
			"name": r.get("charge"),
			"charge": r.get("charge"),
			"folio": r.get("folio"),
			"folio_status": r.get("folio_status"),
			"invoice_number": r.get("invoice_number") or r.get("sales_invoice") or None,
			"reservation": r.get("reservation"),
			"reservation_status": r.get("reservation_status"),
			"guest_name": r.get("guest_name"),
			"room": _room_no(r.get("room")),
			"check_in_date": _iso(r.get("check_in_date")),
			"check_out_date": _iso(r.get("check_out_date")),
			"stay_date": str(night),
			"posting_date": _iso(r.get("posting_date")),
			"charge_type": r.get("charge_type"),
			"state": "audited" if night < bd_date else "unconsumed",
			"amount": _r(gross, places),
		})

	return _check(
		"charges_outside_stay",
		_("Billed nights outside the stay"),
		_severity(property, "charges_outside_stay"),
		items,
		_("Reverse unused billed nights on the folio before closing the business date."),
		"/billing",
		amount=_r(total_amount, places),
	)


def _in_house_names(property: str, bd: str) -> list[str]:
	return frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In",
		         "check_in_date": ("<=", bd), "check_out_date": (">", bd)},
		order_by="room asc", pluck="name", limit_page_length=0)


def check_missing_posting_fx(property: str, bd: str) -> dict:
	from urllib.parse import urlencode

	from kamra.pricing import contract_fx_context, posting_fx_status

	items = []
	available = {}
	for status, policy in (("Checked In", "Current Date"), ("Confirmed", "Fixed at Check In")):
		filters = {"property": property, "status": status, "check_in_date": ["<=", bd],
		           "contract_tariff": ["is", "set"]}
		if status == "Checked In":
			filters["check_out_date"] = [">", bd]
		rows = frappe.get_all("Reservation", filters=filters, fields=["name", "property", "agreed_rate", "contract_tariff", "rate_plan", "fixed_rate"])
		for row in rows:
			context = contract_fx_context(row, policy, bd)
			if context is None:
				continue
			currency = context.currency
			if currency not in available:
				available[currency] = posting_fx_status(property, currency, bd)
			if available[currency]["rate"] is None:
				items.append({"reservation": row.name, **available[currency]})
	missing = {row["currency"] for row in items}
	resolve = "/cashier/fx"
	if len(missing) == 1:
		resolve += "?" + urlencode({"currency": next(iter(missing))})
	return _check("missing_posting_fx", _("Missing posting FX"), "block", items,
	              _("Check the approved exchange rate and its effective date."), resolve)


def check_zero_rate(property: str, bd: str) -> dict:
	places = _places(property)
	min_rate = 0.5 * (10 ** -places)
	items = []
	for name in _in_house_names(property, bd):
		res = frappe.get_doc("Reservation", name)
		expected, basis = _expected_night(res, bd)
		if expected is None or expected > min_rate:
			continue
		items.append({**_stay_cols(res, bd), "rate": 0.0, "basis": basis})
	return _check(
		"zero_rate", "Zero-rate and complimentary rooms", "warn", items,
		"Confirm each complimentary stay was approved; otherwise correct "
		"the rate before the audit posts the night.", None)


def check_vacant_rooms(property: str) -> dict:
	occupied = set(frappe.get_all(
		"Reservation", filters={"property": property, "status": "Checked In",
		                        "room": ("is", "set")}, pluck="room",
		limit_page_length=0))
	rooms = frappe.get_all(
		"Room", filters={"property": property},
		fields=["name", "room_number", "room_type", "housekeeping_status",
		        "occupancy_status"], limit_page_length=0)
	items = [{
		"room": r.room_number, "room_id": r.name,
		"room_type": room_type_label(r.room_type, property),
		"housekeeping_status": r.housekeeping_status,
		"room_board": r.occupancy_status or "Vacant",
	} for r in rooms if r.name not in occupied]
	items.sort(key=lambda i: (len(str(i["room"])), str(i["room"])))
	return _check(
		"vacant_rooms", "Vacant rooms", "info", items,
		"Vacant rooms that are Dirty are cleaned before the next arrivals.",
		"/housekeeping-board")


def _fx_expiry_items(property: str, bd: str) -> list[dict]:
	from frappe.utils import add_days

	from kamra.ledger import _settlement_terms, _settlement_window, home_currency
	from kamra.localization import tender_modes
	from kamra.pricing import workflow_state_field
	from kamra.settings import list_setting

	if not frappe.db.exists("DocType", "Currency Exchange"):
		return []

	home = home_currency(property)
	matrix = tender_modes(property)
	if matrix is None:
		currencies = {code.upper() for code in list_setting(property, "fx_currencies")}
	else:
		currencies = {code for row in matrix for code in row["currencies"]}

	next_date = getdate(add_days(bd, 1))
	window = _settlement_window()
	filters = {"to_currency": home, "for_selling": 1, "date": ["<=", next_date]}
	state = workflow_state_field("Currency Exchange")
	if state:
		filters[state] = "Approved"

	items = []
	for currency in sorted(currencies - {home}):
		# Posting is capped at today's business date. For rollover, inspect the
		# same selling book through tomorrow, including pre-approved renewals.
		rows = frappe.get_all("Currency Exchange", filters={**filters, "from_currency": currency},
		                      fields=["date", "exchange_rate"], order_by="date desc", limit_page_length=2)
		expiry = None
		if rows and (len(rows) == 1 or rows[0].date != rows[1].date) and flt(rows[0].exchange_rate) > 0:
			expiry = _settlement_terms(rows[0].exchange_rate, rows[0].date, window)["valid_through"]
			if expiry is None or getdate(expiry) >= next_date:
				continue
		items.append({"currency": currency, "home_currency": home, "next_business_date": str(next_date),
		              "valid_through": expiry,
		              "message": _("Finance must approve a new {0}→{1} book rate before {2}").format(
		                  currency, home, next_date)})
	return items


def check_fx_expiry(property: str, bd: str) -> dict:
	from urllib.parse import urlencode

	title = _("Settlement book rates")
	before_log = len(getattr(frappe.local, "message_log", None) or ())
	try:
		items = _fx_expiry_items(property, bd)
	except Exception:
		# Discard messages from the optional lookup, preserving earlier checks.
		log = getattr(frappe.local, "message_log", None)
		if isinstance(log, list):
			del log[before_log:]
		return _check("fx_expiry", title, "info", [], _("Settlement book rates could not be verified."),
		              unverified=True)

	resolve = "/cashier/fx"
	if len(items) == 1:
		resolve += "?" + urlencode({"currency": items[0]["currency"]})
	return _check("fx_expiry", title, "warn", items,
	              _("Check the approved exchange rate and its effective date."), resolve)


def check_pending_refunds(property):
	from kamra.refunds import pending_entries, refund_overdue

	hours = int(_setting(property, "pending_refund_sla_hours") or 48)
	now = now_datetime()
	items = [dict(name=r.name, folio=r.kamra_ref) for r in pending_entries(property)
	         if refund_overdue(r.creation, now, hours)]
	return _check("pending_refunds", _("Overdue refund requests"), "block", items, _("Review refund requests."))


def run_checks(property: str, business_date: str | None = None,
               run_at=None) -> list[dict]:
	"""Every pre-check for the business date, in checklist order."""
	from kamra.business_date import ensure_business_date
	bd = str(getdate(business_date or ensure_business_date(property)))
	return [
		check_open_tills(property, bd),
		check_open_pos_bills(property, bd),
		check_departures_due(property, bd),
		check_arrivals_pending(property, bd, run_at),
		check_missing_posting_fx(property, bd),
		check_fx_expiry(property, bd),
		check_rate_variance(property, bd),
		check_zero_rate(property, bd),
		check_pos_room_postings(property, bd),
		check_high_balance(property),
		check_departed_balances(property),
		check_charges_outside_stay(property, bd),
		check_pending_refunds(property),
		check_credit_limit(property),
		check_overdue_ar(property),
		check_gl_control_tieout(property, bd),
		check_room_status(property, bd),
		check_vacant_rooms(property),
	]


def open_blockers(checks: list[dict]) -> list[dict]:
	return [c for c in checks if c["severity"] == "block" and (c["count"] or c.get("unverified"))]


def parse_keys(value) -> list[str]:
	"""acknowledge=[keys] as a list, a JSON list or a comma string."""
	if not value:
		return []
	if isinstance(value, str):
		value = value.strip()
		if value.startswith("["):
			try:
				value = json.loads(value)
			except ValueError:
				frappe.throw(_("acknowledge must be a list of check keys."))
		else:
			value = value.split(",")
	return [str(v).strip() for v in value if str(v).strip()]


def _unverified_outlet(check):
	return check["key"] in ("open_tills", "open_pos_bills") and check.get("unverified")


def blocker_requires_resolution(check: dict) -> bool:
	if check["key"] == "gl_control_tieout":
		return bool(check.get("unverified") or not check.get("can_override_gl_variance"))
	return bool(_unverified_outlet(check))


def _summary_gives_action(check: dict) -> bool:
	return blocker_requires_resolution(check) or check.get("category") in ("2", "2-hard")


def blocker_summary(blockers: list[dict]) -> str:
	def detail(check):
		if _summary_gives_action(check):
			return gl_action_for_reader(check) if check["key"] == "gl_control_tieout" else check["action"]
		return check["count"]

	return "; ".join(f"{check['title']}: {detail(check)}" for check in blockers)


def _open_till_sessions(check: dict) -> list[str]:
	return sorted({
		str(item.get("session")).strip()
		for item in (check.get("items") or [])
		if isinstance(item, dict) and str(item.get("session") or "").strip()
	})


def acknowledgement_rows(blockers: list[dict], keys: list[str], note: str,
                         by: str | None = None, auto: bool = False) -> list[dict]:
	for check in blockers:
		if check["key"] in keys and _unverified_outlet(check):
			frappe.throw(check["action"])
	at = str(now_datetime())
	by = by or frappe.session.user
	return [{
		"key": c["key"], "title": c["title"], "count": c["count"],
		"note": note, "by": by,
		"by_name": frappe.db.get_value("User", by, "full_name") or by,
		"at": at, "auto": 1 if auto else 0,
		**({"gl_variance_override": True, "category": c.get("category"), "evidence": _gl_approval_evidence(c)}
		   if c["key"] == "gl_control_tieout" and not auto else {}),
		**({"sessions": _open_till_sessions(c)}
		   if c["key"] == "open_tills" and not auto else {}),
	} for c in blockers if c["key"] in keys]


def _loads(raw, default):
	if not raw:
		return default
	try:
		return json.loads(raw)
	except ValueError:
		return default


def _gl_approval_evidence(check: dict) -> str | None:
	return check.get("fingerprint") or check.get("expected_evidence") or None


def _approval_evidence_changed(check: dict, row: dict) -> bool:
	return _gl_approval_evidence(check) != (row.get("evidence") or None)


def _has_na_override_role(user: str | None = None) -> bool:
	from kamra.authz import ADMIN
	return bool((set(NA_OVERRIDE_ROLES) | set(ADMIN)) & set(frappe.get_roles(user)))


def _user_is_agent(user: str | None = None) -> bool:
	if user is None:
		from kamra.approval_policy import is_agent_origin
		return is_agent_origin()
	return user != "Administrator" and "Kamra Agent" in frappe.get_roles(user)


def can_acknowledge_checks(user: str | None = None) -> bool:
	"""May `user` (default: current session) acknowledge a non-GL blocking check?"""
	return not _user_is_agent(user) and _has_na_override_role(user)


def _owns_open_till(property: str, check: dict, user: str | None = None) -> bool:
	actor_raw = user or frappe.session.user or ""
	actor = actor_raw.strip().casefold()
	if not actor:
		return False
	for item in check.get("items") or []:
		if isinstance(item, dict) and (item.get("user") or "").strip().casefold() == actor:
			return True
	if check.get("truncated"):
		return bool(frappe.db.exists("Cashier Session", {
			"property": property, "status": "Open", "user": actor_raw,
		}))
	return False


def validate_blocker_override(property: str, check: dict | None = None) -> None:
	"""Enforce Night Audit SoD for overriding non-GL blocking checks."""
	from kamra.approval_policy import is_agent_origin
	if is_agent_origin():
		frappe.throw(
			_("KMR-NA-004: Overriding a blocking End of Day check cannot be done by an automated assistant. "
			  "Ask a Night Auditor, Finance or Hotel Admin to review and acknowledge it at the hotel screen. "
			  "Nothing was changed."),
			frappe.PermissionError,
		)
	if not _has_na_override_role():
		frappe.throw(
			_("KMR-NA-001: Overriding a blocking End of Day check needs a Night Auditor, Finance or Hotel Admin. "
			  "Nothing was changed."),
			frappe.PermissionError,
		)
	if check and check.get("key") == "open_tills" and _owns_open_till(property, check):
		frappe.throw(
			_("KMR-NA-002: You can't acknowledge your own open till. Close it, or ask another night auditor."),
			frappe.PermissionError,
		)


def can_close_day(property: str, user: str | None = None) -> bool:
	"""May `user` close the business date for `property`?"""
	from kamra.authz import ADMIN
	roles = set(frappe.get_roles(user))
	if cint(_setting(property, "front_desk_may_close_day")):
		return bool(roles & (set(AUDIT_ROLES) | set(ADMIN)))
	return bool(roles & (set(NA_OVERRIDE_ROLES) | set(ADMIN) | {"Kamra Agent"}))


def assert_can_close_day(property: str) -> None:
	if not can_close_day(property):
		frappe.throw(
			_("KMR-NA-003: Closing the day needs a Night Auditor on this hotel."),
			frappe.PermissionError,
		)


def _annotate_check_permissions(property: str, checks: list[dict]) -> list[dict]:
	may_ack = can_acknowledge_checks()
	out = []
	for check in checks:
		row = dict(check)
		if row.get("key") != "gl_control_tieout":
			if row.get("key") == "open_tills":
				owns = _owns_open_till(property, row)
				row["owns_open_till"] = owns
				row["can_acknowledge"] = may_ack and not owns
			else:
				row["can_acknowledge"] = may_ack
		out.append(row)
	return out


def draft_acknowledgements(property: str, checks: list[dict], raw) -> list[dict]:
	"""Return draft acknowledgements that still apply to the live checks."""
	unverified_outlets = {c["key"] for c in checks if _unverified_outlet(c)}
	open_tills = next((c for c in checks if c["key"] == "open_tills"), None)
	gl = next((c for c in checks if c["key"] == "gl_control_tieout"), {})
	verified_variance = (gl.get("severity") == "block" and gl.get("count") and not gl.get("unverified")
	                     and gl.get("approvable") is not False and _tieout_permits_override(gl.get("summary") or {}))
	out = []
	for row in _loads(raw, []):
		if row["key"] in unverified_outlets:
			continue
		if row["key"] == "gl_control_tieout":
			if (
				verified_variance and row.get("gl_variance_override") is True
				and not _approval_evidence_changed(gl, row)
				and (row.get("evidence") or row.get("by") == frappe.session.user)
				and not row.get("auto") and row.get("by")
				and len((row.get("note") or "").strip()) >= 10
				and can_override_gl_variance(property, row["by"])
			):
				out.append(row)
			continue
		by = row.get("by")
		if by and not can_acknowledge_checks(by):
			continue
		if row["key"] == "open_tills" and open_tills:
			if by and _owns_open_till(property, open_tills, by):
				continue
			if open_tills.get("count"):
				acked_sessions = row.get("sessions")
				live_sessions = set(_open_till_sessions(open_tills))
				if (
					open_tills.get("truncated")
					or not isinstance(acked_sessions, list)
					or (live_sessions - {str(s).strip() for s in acked_sessions})
					or cint(open_tills.get("count")) > cint(row.get("count"))
				):
					continue
		out.append(row)
	return out


# --- endpoints -----------------------------------------------------------------

def _last_hold(property: str) -> dict | None:
	"""The latest scheduled run that held the audit, if no audit ran since."""
	row = frappe.get_all(
		"Agent Action Log",
		filters={"property": property, "action_type": "night_audit_held"},
		fields=["creation", "rationale"], order_by="creation desc", limit=1)
	if not row:
		return None
	last_run = frappe.db.get_value(
		"Night Audit Run", {"property": property, "status": ("!=", "Draft")},
		"creation", order_by="creation desc")
	if last_run and last_run > row[0].creation:
		return None
	from kamra.dashboards import sees_figures
	detail = row[0].rationale if sees_figures() else _("The scheduled audit held the date. Clear the blockers and run End of Day, then print the pack.")
	return {"at": str(row[0].creation), "detail": detail}


@frappe.whitelist()
@require_roles(*AUDIT_ROLES)
def night_audit_precheck(property: str):
	"""The night audit checklist for the property's current business date.
	Read-only. Each check: key, title, severity (block | warn | info),
	count, items (with reservation / folio / room / guest / amount /
	outlet and bill no where they apply) and a suggested action. A manual
	audit refuses while a blocking check has items, unless each one is
	acknowledged with a reason (run_night_audit acknowledge=[keys], note)."""
	from kamra import day_close_guard as dcg
	from kamra.business_date import get_business_date
	from kamra.crs import assert_property_access
	assert_property_access(property)
	if not frappe.db.exists("Property", property):
		frappe.throw(_("Unknown property."))
	bd = get_business_date(property)
	checks = _redact_check_figures(run_checks(property, bd))
	blockers = [c["key"] for c in open_blockers(checks)]
	close_ctx = dcg.build_close_context(property, business_date=bd)
	return {
		"property": property,
		"property_timezone": close_ctx["property_timezone"],
		"property_date": close_ctx["property_date"],
		"property_now": close_ctx["property_now"],
		"property_now_utc": close_ctx["property_now_utc"],
		"business_date": bd,
		"generated_at": str(now_datetime()),
		"checks": checks,
		"blockers": blockers,
		"can_run": not blockers,
		"can_close": can_close_day(property),
		"can_acknowledge": can_acknowledge_checks(),
		"already_ran": bool(frappe.db.exists(
			"Night Audit Run", {"property": property, "business_date": bd,
			                    "status": ("!=", "Draft")})),
		"auto_audit_with_blockers": _setting(property, "na_auto_audit_with_blockers"),
		"held": _last_hold(property),
		"last_closed_audit": close_ctx["last_closed_audit"],
		"close_window": close_ctx["close_window"],
	}


def _property_currency_meta(property: str) -> tuple[str | None, str]:
	from kamra.ledger import home_currency
	from kamra.localization import pack_for
	try:
		prop_doc = frappe.get_cached_doc("Property", property)
		loc = pack_for(property).locale(prop_doc)
		return (
			prop_doc.get("currency") or loc.get("currency") or home_currency(property),
			loc.get("currency_symbol", ""),
		)
	except Exception:
		return frappe.db.get_value("Property", property, "currency"), ""


_VALID_AUDIT_PRINT_ORIENTATIONS = ("landscape", "auto", "portrait")


def _default_audit_print_orientation(property_name: str | None) -> str:
	if not property_name:
		return "landscape"
	try:
		from kamra.settings import get_setting
		raw = (get_setting(property_name, "default_audit_print_orientation") or "").strip().lower()
	except Exception:
		raw = ""
	return raw if raw in _VALID_AUDIT_PRINT_ORIENTATIONS else "landscape"


@frappe.whitelist()
@require_roles(*AUDIT_READ_ROLES, scope={"audit": "Night Audit Run"})
def night_audit_pack(audit: str):
	"""The saved audit pack of one Night Audit Run. Missing packs answer
	has_pack: false with a message; rebuild_audit_pack can recreate them."""
	if not frappe.db.exists("Night Audit Run", audit):
		frappe.throw(_("Night audit run {0} not found.").format(audit),
		             frappe.DoesNotExistError)
	run = frappe.db.get_value(
		"Night Audit Run", audit,
		["name", "property", "business_date", "status", "room_charges_posted",
		 "amount_posted", "no_shows_flagged", "late_arrivals_held",
		 "no_show_fees_waived", "folios_opened", "run_trigger", "run_by",
		 "exceptions", "auditor_notes", "report_pack", "creation"], as_dict=True)
	from kamra.crs import assert_property_access
	assert_property_access(run.property)
	from kamra.dashboards import sees_figures
	raw = run.pop("report_pack", None)
	if not sees_figures():
		run = frappe._dict(_operational_fields(run, _DESK_RUN_FIELDS))
	can_rebuild = run.status != "Draft" and bool(set(frappe.get_roles()).intersection(rebuild_audit_pack._kamra_roles))
	default_orientation = _default_audit_print_orientation(run.property)
	run["business_date"] = _iso(run.business_date)
	run["creation"] = _iso(run.creation)
	pack = None
	if raw:
		try:
			pack = json.loads(raw)
		except ValueError:
			pack = None
	if not pack:
		return {"audit": audit, "run": run, "has_pack": False, "pack": None,
		        "can_rebuild": can_rebuild,
		        "default_print_orientation": default_orientation,
		        "message": _("No audit pack was saved for this run. Rebuild it "
		                     "to print the night's reports.")}
	if not pack.get("currency") or "currency_symbol" not in pack:
		currency, currency_symbol = _property_currency_meta(run.property)
		pack.setdefault("currency", currency)
		pack.setdefault("currency_symbol", currency_symbol)
	return {"audit": audit, "run": run, "has_pack": True, "pack": _strip_figures(pack),
	        "can_rebuild": can_rebuild,
	        "default_print_orientation": default_orientation}


def _pdf_escape(value) -> str:
	return frappe.utils.escape_html("" if value is None else str(value))


def _pdf_money(value, currency: str = "") -> str:
	if value is None or value == "":
		return "—"
	try:
		num = float(value)
	except (TypeError, ValueError):
		return _pdf_escape(value)
	cur = (currency or "").upper()
	zero_dec = cur in {
		"UGX", "KES", "TZS", "RWF", "BIF", "JPY", "KRW", "VND", "CLP", "XAF", "XOF",
	}
	three_dec = cur in {"BHD", "JOD", "KWD", "LYD", "OMR", "TND"}
	formatted = f"{num:,.0f}" if zero_dec else (f"{num:,.3f}" if three_dec else f"{num:,.2f}")
	prefix = f"{currency} " if currency else ""
	return _pdf_escape(f"{prefix}{formatted}")


def _pdf_table(
	title: str,
	headers: list[str],
	rows: list[list[str]],
	numeric_cols: set[int] | None = None,
	*,
	footer_row: list[str] | None = None,
	subtitle: str | None = None,
	footnote: str | None = None,
) -> str:
	if not rows:
		return ""
	numeric_cols = numeric_cols or set()
	ths = "".join(
		f'<th class="num">{_pdf_escape(h)}</th>' if i in numeric_cols else f"<th>{_pdf_escape(h)}</th>"
		for i, h in enumerate(headers)
	)
	trs = []
	for row in rows:
		tds = "".join(
			f'<td class="num">{c}</td>' if i in numeric_cols else f"<td>{c}</td>"
			for i, c in enumerate(row)
		)
		trs.append(f"<tr>{tds}</tr>")
	tfoot = ""
	if footer_row:
		ftds = "".join(
			f'<td class="num"><strong>{c}</strong></td>' if i in numeric_cols else f"<td><strong>{c}</strong></td>"
			for i, c in enumerate(footer_row)
		)
		tfoot = f"<tfoot><tr>{ftds}</tr></tfoot>"
	sub_html = f'<div class="meta">{_pdf_escape(subtitle)}</div>' if subtitle else ""
	foot_html = f'<div class="meta">{_pdf_escape(footnote)}</div>' if footnote else ""
	return (
		f"<h2>{_pdf_escape(title)}</h2>"
		f"{sub_html}"
		f"<table><thead><tr>{ths}</tr></thead><tbody>{''.join(trs)}</tbody>{tfoot}</table>"
		f"{foot_html}"
	)


def _render_audit_pack_pdf_html(audit: str, run: dict, pack: dict, orientation: str) -> str:
	page_size = "A4 portrait" if orientation == "portrait" else "A4 landscape"
	prop_name = pack.get("property_name") or run.get("property") or ""
	bdate = pack.get("business_date") or run.get("business_date") or ""
	currency = pack.get("currency") or ""
	figures_hidden = bool(pack.get("figures_hidden"))
	title = f"{_('Night Audit Pack')} — {prop_name} ({bdate})"
	meta = " · ".join(
		part for part in (audit, run.get("status"), bdate, currency) if part
	)
	parts: list[str] = []

	if not figures_hidden:
		stats = (pack.get("manager_flash") or {}).get("today") or pack.get("statistics") or {}
		kpis = [
			(_("Occupancy"), f"{stats.get('occupancy_pct', 0)}%"),
			(_("ADR"), _pdf_money(stats.get("adr"), currency)),
			(_("RevPAR"), _pdf_money(stats.get("revpar"), currency)),
			(_("Total revenue"), _pdf_money(stats.get("total_revenue"), currency)),
		]
		collections = (pack.get("manager_flash") or {}).get("collections") or {}
		if collections.get("grand_total") is not None:
			kpis.append((_("Collections"), _pdf_money(collections.get("grand_total"), currency)))
		kpi_cells = "".join(
			f'<td class="kpi"><div class="lbl">{_pdf_escape(lbl)}</div>'
			f'<div class="val">{_pdf_escape(val)}</div></td>'
			for lbl, val in kpis
		)
		parts.append(f'<table class="kpi-grid"><tbody><tr>{kpi_cells}</tr></tbody></table>')

		room_status = pack.get("room_status") or {}
		if isinstance(room_status, dict) and room_status:
			status_rows = [
				[_pdf_escape(k.replace("_", " ").title()), _pdf_escape(v)]
				for k, v in room_status.items()
				if not isinstance(v, (dict, list))
			]
			if status_rows:
				parts.append(_pdf_table(_("Room status"), [_("Metric"), _("Count")], status_rows, numeric_cols={1}))

		periods = (pack.get("audit_report") or {}).get("periods") or []
		for period in periods:
			label = period.get("label") or _("Period")
			depts = period.get("usali_departments") or []
			if depts:
				parts.append(_pdf_table(
					f"{_('Departmental revenue')} — {label}",
					[_("Department"), _("Net"), _("Tax"), _("Gross")],
					[
						[
							_pdf_escape(d.get("department") or d.get("name")),
							_pdf_money(d.get("net"), currency),
							_pdf_money(d.get("tax"), currency),
							_pdf_money(d.get("gross"), currency),
						]
						for d in depts
					],
					numeric_cols={1, 2, 3},
				))
			ledgers = period.get("ledger_continuity") or []
			if ledgers:
				parts.append(_pdf_table(
					f"{_('Ledger continuity')} — {label}",
					[_("Ledger"), _("Opening"), _("Closing"), _("Unexplained"), _("Status")],
					[
						[
							_pdf_escape(r.get("ledger") or r.get("name")),
							_pdf_money(r.get("opening"), currency),
							_pdf_money(r.get("closing"), currency),
							_pdf_money(r.get("unexplained"), currency),
							_pdf_escape(r.get("status") or ""),
						]
						for r in ledgers
					],
					numeric_cols={1, 2, 3},
				))
			outlet_rec = period.get("outlet_reconciliation") or []
			if outlet_rec:
				parts.append(_pdf_table(
					f"{_('Outlet reconciliation')} — {label}",
					[_("Outlet"), _("Gross"), _("Allowance"), _("Direct tenders"), _("Room postings"), _("House postings"), _("Difference"), _("Status")],
					[
						[
							_pdf_escape(o.get("outlet") or o.get("name")),
							_pdf_money(o.get("gross") if o.get("gross") is not None else o.get("pos_total"), currency),
							_pdf_money(o.get("allowance"), currency),
							_pdf_money(o.get("direct_tenders"), currency),
							_pdf_money(o.get("room_postings") if o.get("room_postings") is not None else o.get("folio_total"), currency),
							_pdf_money(o.get("house_postings"), currency),
							_pdf_money(o.get("difference") if o.get("difference") is not None else o.get("variance"), currency),
							_pdf_escape(o.get("status") or ""),
						]
						for o in outlet_rec
					],
					numeric_cols={1, 2, 3, 4, 5, 6},
				))

		pms_sales = pack.get("pms_sales_by_type") or []
		tax_det = pack.get("tax_determination") or {}
		if isinstance(pms_sales, list) and pms_sales:
			status_labels = {
				"posted": _("Posted"),
				"estimated": _("Estimated (Tax Rule)"),
				"mixed": _("Posted + Estimated"),
				"unresolved": _("Tax Unresolved"),
			}
			tax_status = tax_det.get("status") or ""
			sub_parts = []
			if tax_status in status_labels:
				sub_parts.append(f"{_('Status')}: {status_labels[tax_status]}")
			if tax_det.get("disclosure_text"):
				sub_parts.append(str(tax_det["disclosure_text"]))
			any_unres = tax_status == "unresolved" or any(
				s.get("tax_status") == "unresolved" or s.get("net") is None or s.get("vat") is None
				for s in pms_sales
			)
			from decimal import Decimal

			from kamra.audit_tax_basis import _dec

			total_net = None if any_unres else sum(
				(_dec(s.get("net"), Decimal(0)) or Decimal(0) for s in pms_sales), Decimal(0)
			)
			total_vat = None if any_unres else sum(
				(
					_dec(s.get("vat") if s.get("vat") is not None else s.get("tax"), Decimal(0)) or Decimal(0)
					for s in pms_sales
				),
				Decimal(0),
			)
			total_levy = sum((_dec(s.get("levy"), Decimal(0)) or Decimal(0) for s in pms_sales), Decimal(0))
			total_gross = sum((_dec(s.get("gross"), Decimal(0)) or Decimal(0) for s in pms_sales), Decimal(0))
			foot_notes = []
			if total_levy and not int(tax_det.get("room_levy_taxable") or 0):
				foot_notes.append(
					_("Local Hotel Tax (Room levy) is a non-VATable statutory pass-through excluded from the VAT base.")
				)
			if any_unres:
				foot_notes.append(
					_("Tax breakdown could not be determined for all PMS charges; Net and VAT are withheld.")
				)
			parts.append(_pdf_table(
				_("PMS sales by type"),
				[_("Type"), _("Net"), _("VAT"), _("Room levy"), _("Gross")],
				[
					[
						_pdf_escape(s.get("type") or s.get("label")),
						_pdf_money(s.get("net"), currency),
						_pdf_money(
							None
							if s.get("tax_status") == "unresolved" or (s.get("vat") is None and "vat" in s)
							else (s.get("vat") if s.get("vat") is not None else s.get("tax")),
							currency,
						),
						_pdf_money(s.get("levy"), currency),
						_pdf_money(s.get("gross"), currency),
					]
					for s in pms_sales
				],
				numeric_cols={1, 2, 3, 4},
				footer_row=[
					_pdf_escape(_("Total")),
					_pdf_money(total_net, currency),
					_pdf_money(total_vat, currency),
					_pdf_money(total_levy, currency),
					_pdf_money(total_gross, currency),
				],
				subtitle=" — ".join(sub_parts) if sub_parts else None,
				footnote=" ".join(foot_notes) if foot_notes else None,
			))

		tax_periods = [
			p for p in ((pack.get("audit_report") or {}).get("periods") or [])
			if isinstance(p, dict) and isinstance(p.get("taxes"), dict)
		]
		if tax_periods:
			tax_headers = [_("Measure")] + [str(p.get("label") or "") for p in tax_periods]
			tax_num_cols = set(range(1, len(tax_headers)))
			tax_rows = [
				[_pdf_escape(_("PMS VAT — Posted"))]
				+ [_pdf_money(p["taxes"].get("vat_pms_posted"), currency) for p in tax_periods],
				[_pdf_escape(_("PMS VAT — Estimated"))]
				+ [_pdf_money(p["taxes"].get("vat_pms_estimated"), currency) for p in tax_periods],
				[_pdf_escape(_("PMS VAT (Total)"))]
				+ [_pdf_money(p["taxes"].get("vat_pms"), currency) for p in tax_periods],
				[_pdf_escape(_("POS VAT"))]
				+ [_pdf_money(p["taxes"].get("vat_pos_total"), currency) for p in tax_periods],
				[_pdf_escape(_("Total Property VAT"))]
				+ [_pdf_money(p["taxes"].get("vat_total"), currency) for p in tax_periods],
				[_pdf_escape(_("Local Hotel Tax (Room levy)"))]
				+ [_pdf_money(p["taxes"].get("levy"), currency) for p in tax_periods],
			]
			parts.append(_pdf_table(_("Taxes & levies"), tax_headers, tax_rows, numeric_cols=tax_num_cols))

		modes = collections.get("modes") or []
		if modes:
			parts.append(_pdf_table(
				_("Collections by mode"),
				[_("Mode"), _("Front desk"), _("Outlets"), _("Txns"), _("Total")],
				[
					[
						_pdf_escape(m.get("mode")),
						_pdf_money(m.get("front_desk"), currency),
						_pdf_money(m.get("outlets"), currency),
						_pdf_escape(m.get("txns") if m.get("txns") is not None else "—"),
						_pdf_money(m.get("total") if m.get("total") is not None else m.get("amount"), currency),
					]
					for m in modes
				],
				numeric_cols={1, 2, 3, 4},
			))

		room_charges = list(pack.get("room_charges") or [])
		billed_ahead = list(pack.get("billed_ahead_room_charges") or pack.get("billed_ahead_charges") or [])
		if room_charges:
			parts.append(_pdf_table(
				_("Room charges posted"),
				[_("Room"), _("Guest"), _("Posted rate"), _("Adjustment"), _("Net"), _("Tax"), _("Total")],
				[
					[
						_pdf_escape(rc.get("room")),
						_pdf_escape(rc.get("guest_name") or rc.get("folio")),
						_pdf_money(rc.get("posted_rate") if rc.get("posted_rate") is not None else rc.get("standard_rate"), currency),
						_pdf_money(rc.get("adjustment"), currency),
						_pdf_money(rc.get("net"), currency),
						_pdf_money(rc.get("tax"), currency),
						_pdf_money(
							rc.get("total")
							if rc.get("total") is not None
							else (rc.get("gross") if rc.get("gross") is not None else rc.get("amount")),
							currency,
						),
					]
					for rc in room_charges
				],
				numeric_cols={2, 3, 4, 5, 6},
			))
		if billed_ahead:
			parts.append(_pdf_table(
				_("Billed-ahead room charges"),
				[_("Room"), _("Guest"), _("Stay date"), _("Net"), _("Tax"), _("Total"), _("Billed today")],
				[
					[
						_pdf_escape(rc.get("room")),
						_pdf_escape(rc.get("guest_name") or rc.get("folio")),
						_pdf_escape(rc.get("stay_date") or ""),
						_pdf_money(rc.get("net"), currency),
						_pdf_money(rc.get("tax"), currency),
						_pdf_money(
							rc.get("total")
							if rc.get("total") is not None
							else (rc.get("gross") if rc.get("gross") is not None else rc.get("amount")),
							currency,
						),
						_pdf_money(
							rc.get("billed_today")
							if rc.get("billed_today") is not None
							else (
								rc.get("total")
								if rc.get("total") is not None
								else (rc.get("gross") if rc.get("gross") is not None else rc.get("amount"))
							),
							currency,
						),
					]
					for rc in billed_ahead
				],
				numeric_cols={3, 4, 5, 6},
			))

		settlements = pack.get("checked_out_settlements") or []
		if settlements:
			parts.append(_pdf_table(
				_("Checked-out folios"),
				[_("Folio"), _("Room"), _("Guest"), _("Payment"), _("Balance")],
				[
					[
						_pdf_escape(s.get("name") or s.get("folio")),
						_pdf_escape(s.get("room")),
						_pdf_escape(s.get("guest_name")),
						_pdf_money(s.get("payment"), currency),
						_pdf_money(s.get("balance"), currency),
					]
					for s in settlements
				],
				numeric_cols={3, 4},
			))

		pos_audit = pack.get("pos_audit") or {}
		if isinstance(pos_audit, dict):
			pos_outlets = pos_audit.get("outlets") or []
			if pos_outlets:
				parts.append(_pdf_table(
					_("POS & Outlets"),
					[_("Outlet"), _("Net"), _("Tax"), _("Gross")],
					[
						[
							_pdf_escape(o.get("name") or o.get("outlet")),
							_pdf_money(o.get("total") if o.get("total") is not None else o.get("net"), currency),
							_pdf_money(o.get("tax"), currency),
							_pdf_money(o.get("gross_total") if o.get("gross_total") is not None else o.get("gross"), currency),
						]
						for o in pos_outlets
					],
					numeric_cols={1, 2, 3},
				))
			pos_modes = pos_audit.get("payments_by_mode") or []
			if pos_modes:
				parts.append(_pdf_table(
					_("Outlet payments by mode"),
					[_("Outlet"), _("Mode"), _("Amount")],
					[
						[
							_pdf_escape(pm.get("outlet")),
							_pdf_escape(pm.get("mode")),
							_pdf_money(pm.get("amount") if pm.get("amount") is not None else pm.get("total"), currency),
						]
						for pm in pos_modes
					],
					numeric_cols={2},
				))
			room_postings = pos_audit.get("room_postings") or []
			if room_postings:
				parts.append(_pdf_table(
					_("POS room postings"),
					[_("Folio"), _("Room"), _("Reference"), _("Amount")],
					[
						[
							_pdf_escape(rp.get("folio")),
							_pdf_escape(rp.get("room")),
							_pdf_escape(
								rp.get("bill_no")
								or rp.get("order")
								or rp.get("reference")
								or rp.get("name")
								or rp.get("invoice")
							),
							_pdf_money(
								rp.get("total") if rp.get("total") is not None else rp.get("amount"),
								currency,
							),
						]
						for rp in room_postings
					],
					numeric_cols={3},
				))
			mismatches = pos_audit.get("mismatches") or []
			if mismatches:
				parts.append(_pdf_table(
					_("POS reconciliation mismatches"),
					[_("Outlet"), _("Reference"), _("Folio"), _("Reason"), _("Difference")],
					[
						[
							_pdf_escape(mm.get("outlet") or ""),
							_pdf_escape(mm.get("reference") or ""),
							_pdf_escape(mm.get("folio") or ""),
							_pdf_escape(mm.get("reason") or mm.get("detail") or mm.get("message") or ""),
							_pdf_money(
								mm.get("difference") if mm.get("difference") is not None else mm.get("amount"),
								currency,
							),
						]
						if isinstance(mm, dict)
						else ["", "", "", _pdf_escape(mm), "—"]
						for mm in mismatches
					],
					numeric_cols={4},
				))
			till_rec = pos_audit.get("till_reconciliation") or []
			if till_rec:
				parts.append(_pdf_table(
					_("Till reconciliation"),
					[_("Outlet"), _("Mode"), _("Direct tenders"), _("Expected"), _("Difference")],
					[
						[
							_pdf_escape(t.get("outlet") or t.get("pos_profile") or t.get("name")),
							_pdf_escape(t.get("mode") or ""),
							_pdf_money(
								t.get("direct_tenders") if t.get("direct_tenders") is not None else t.get("counted"),
								currency,
							),
							_pdf_money(t.get("expected"), currency),
							_pdf_money(
								t.get("difference") if t.get("difference") is not None else t.get("variance"),
								currency,
							),
						]
						for t in till_rec
					],
					numeric_cols={2, 3, 4},
				))

		rev_centres = pack.get("revenue_centres") or {}
		if isinstance(rev_centres, dict):
			for period_key, period_label in (("day", _("Day")), ("mtd", _("MTD"))):
				bucket = rev_centres.get(period_key)
				outlets_rows = bucket.get("outlets") if isinstance(bucket, dict) else []
				if outlets_rows:
					parts.append(_pdf_table(
						f"{_('Revenue centres')} — {period_label}",
						[_("Centre"), _("Net"), _("Tax"), _("Gross")],
						[
							[
								_pdf_escape(rc.get("name") or rc.get("outlet") or rc.get("centre") or rc.get("department")),
								_pdf_money(rc.get("total") if rc.get("total") is not None else rc.get("net"), currency),
								_pdf_money(rc.get("tax"), currency),
								_pdf_money(rc.get("gross_total") if rc.get("gross_total") is not None else rc.get("gross"), currency),
							]
							for rc in outlets_rows
						],
						numeric_cols={1, 2, 3},
					))
		elif isinstance(rev_centres, list) and rev_centres:
			parts.append(_pdf_table(
				_("Revenue centres"),
				[_("Centre"), _("Net"), _("Tax"), _("Gross")],
				[
					[
						_pdf_escape(rc.get("name") or rc.get("outlet") or rc.get("centre") or rc.get("department")),
						_pdf_money(rc.get("total") if rc.get("total") is not None else rc.get("net"), currency),
						_pdf_money(rc.get("tax"), currency),
						_pdf_money(rc.get("gross_total") if rc.get("gross_total") is not None else rc.get("gross"), currency),
					]
					for rc in rev_centres
				],
				numeric_cols={1, 2, 3},
			))

		receipt_detail = pack.get("receipt_detail") or {}
		receipts = receipt_detail.get("receipts") if isinstance(receipt_detail, dict) else (receipt_detail if isinstance(receipt_detail, list) else [])
		if receipts:
			parts.append(_pdf_table(
				_("Receipt detail"),
				[_("Receipt"), _("Folio"), _("Mode"), _("Amount")],
				[
					[
						_pdf_escape(r.get("receipt") or r.get("name")),
						_pdf_escape(r.get("folio")),
						_pdf_escape(r.get("mode")),
						_pdf_money(r.get("home_amount") if r.get("home_amount") is not None else r.get("amount"), currency),
					]
					for r in receipts
				],
				numeric_cols={3},
			))

		dept_rec = pack.get("departmental_reconciliation") or {}
		if isinstance(dept_rec, dict) and dept_rec:
			parts.append(_pdf_table(
				_("Departmental reconciliation"),
				[_("Status"), _("Charges (LHS)"), _("Settlements (RHS)"), _("Variance")],
				[[
					_pdf_escape(dept_rec.get("status")),
					_pdf_money(dept_rec.get("lhs"), currency),
					_pdf_money(dept_rec.get("rhs"), currency),
					_pdf_money(dept_rec.get("variance"), currency),
				]],
				numeric_cols={1, 2, 3},
			))

		gl = pack.get("gl_control_tieout") or {}
		if gl:
			gl_cur = gl.get("currency") or currency
			parts.append(_pdf_table(
				_("GL control tie-out"),
				[_("Status"), _("Total variance")],
				[[_pdf_escape(gl.get("status")), _pdf_money(gl.get("total_variance"), gl_cur)]],
				numeric_cols={1},
			))
			gl_controls = gl.get("controls") or []
			if gl_controls:
				parts.append(_pdf_table(
					_("GL control accounts"),
					[_("Control"), _("PMS balance"), _("GL balance"), _("Variance")],
					[
						[
							_pdf_escape(c.get("label") or c.get("account")),
							_pdf_money(
								c.get("subledger_balance")
								if c.get("subledger_balance") is not None
								else c.get("pms_balance"),
								gl_cur,
							),
							_pdf_money(c.get("gl_balance"), gl_cur),
							_pdf_money(c.get("variance"), gl_cur),
						]
						for c in gl_controls
					],
					numeric_cols={1, 2, 3},
				))
			unmatched = gl.get("unmatched_vouchers") or []
			if unmatched:
				parts.append(_pdf_table(
					_("Unmatched GL vouchers"),
					[_("Voucher type"), _("Voucher"), _("Reason"), _("Amount")],
					[
						[
							_pdf_escape(v.get("voucher_type")),
							_pdf_escape(v.get("voucher_no")),
							_pdf_escape(v.get("reason")),
							_pdf_money(v.get("amount"), gl_cur),
						]
						for v in unmatched
					],
					numeric_cols={3},
				))

	# Operational sections (preserved for both Finance and Front Desk figures_hidden=True)
	prechecks = pack.get("prechecks") or []
	if isinstance(prechecks, list) and prechecks:
		parts.append(_pdf_table(
			_("Pre-checks"),
			[_("Check"), _("Severity"), _("Count")],
			[
				[
					_pdf_escape(p.get("title") or p.get("name") or p.get("label") or p.get("key")),
					_pdf_escape(p.get("severity") or p.get("status") or ""),
					_pdf_escape(p.get("count") if p.get("count") is not None else "—"),
				]
				for p in prechecks
				if isinstance(p, dict)
			],
			numeric_cols={2},
		))

	cashier_sessions = pack.get("cashier_sessions") or []
	if isinstance(cashier_sessions, list) and cashier_sessions:
		if figures_hidden:
			parts.append(_pdf_table(
				_("Cashier sessions"),
				[_("Cashier"), _("Outlet"), _("Status")],
				[
					[
						_pdf_escape(cs.get("cashier_id") or cs.get("user_name") or cs.get("user")),
						_pdf_escape(cs.get("outlet")),
						_pdf_escape(cs.get("status")),
					]
					for cs in cashier_sessions
				],
			))
		else:
			parts.append(_pdf_table(
				_("Cashier sessions"),
				[_("Cashier"), _("Outlet"), _("Status"), _("Expected"), _("Counted"), _("Variance")],
				[
					[
						_pdf_escape(cs.get("cashier_id") or cs.get("user_name") or cs.get("user")),
						_pdf_escape(cs.get("outlet")),
						_pdf_escape(cs.get("status")),
						_pdf_money(cs.get("expected_cash"), currency),
						_pdf_money(cs.get("counted_cash"), currency),
						_pdf_money(cs.get("variance"), currency),
					]
					for cs in cashier_sessions
				],
				numeric_cols={3, 4, 5},
			))

	journal_raw = pack.get("journal")
	journal_lines = (
		journal_raw.get("lines") if isinstance(journal_raw, dict)
		else (journal_raw if isinstance(journal_raw, list) else [])
	) or []
	if journal_lines:
		if figures_hidden:
			parts.append(_pdf_table(
				_("Cashier journal"),
				[_("Time"), _("Room"), _("Guest"), _("Folio"), _("Code"), _("Cashier")],
				[
					[
						_pdf_escape(j.get("time") or j.get("date") or ""),
						_pdf_escape(j.get("room") or ""),
						_pdf_escape(j.get("guest_name") or ""),
						_pdf_escape(j.get("folio") or ""),
						_pdf_escape(j.get("transaction_code") or ""),
						_pdf_escape(j.get("cashier") or j.get("user") or ""),
					]
					for j in journal_lines
					if isinstance(j, dict)
				],
			))
		else:
			has_dc = any(
				isinstance(j, dict) and (j.get("debit") is not None or j.get("credit") is not None)
				for j in journal_lines
			)
			if has_dc:
				parts.append(_pdf_table(
					_("Cashier journal"),
					[_("Time"), _("Room"), _("Guest"), _("Folio"), _("Code"), _("Cashier"), _("Debit"), _("Credit")],
					[
						[
							_pdf_escape(j.get("time") or j.get("date") or ""),
							_pdf_escape(j.get("room") or ""),
							_pdf_escape(j.get("guest_name") or ""),
							_pdf_escape(j.get("folio") or ""),
							_pdf_escape(j.get("transaction_code") or ""),
							_pdf_escape(j.get("cashier") or j.get("user") or ""),
							_pdf_money(j.get("debit"), currency),
							_pdf_money(j.get("credit"), currency),
						]
						for j in journal_lines
						if isinstance(j, dict)
					],
					numeric_cols={6, 7},
				))
			else:
				parts.append(_pdf_table(
					_("Cashier journal"),
					[_("Time"), _("Room"), _("Guest"), _("Folio"), _("Code"), _("Cashier"), _("Amount")],
					[
						[
							_pdf_escape(j.get("time") or j.get("date") or ""),
							_pdf_escape(j.get("room") or ""),
							_pdf_escape(j.get("guest_name") or ""),
							_pdf_escape(j.get("folio") or ""),
							_pdf_escape(j.get("transaction_code") or ""),
							_pdf_escape(j.get("cashier") or j.get("user") or ""),
							_pdf_money(j.get("amount") if j.get("amount") is not None else j.get("total"), currency),
						]
						for j in journal_lines
						if isinstance(j, dict)
					],
					numeric_cols={6},
				))

	no_shows = pack.get("no_shows") or []
	if no_shows:
		parts.append(_pdf_table(
			_("No-shows and cancellations"),
			[_("Reservation"), _("Guest"), _("Room type")],
			[
				[_pdf_escape(r.get("reservation")), _pdf_escape(r.get("guest_name")), _pdf_escape(r.get("room_type"))]
				for r in no_shows
			],
		))

	exceptions = pack.get("exceptions") or []
	if isinstance(exceptions, list) and exceptions:
		parts.append(_pdf_table(
			_("Exceptions"),
			[_("Type"), _("Detail")],
			[
				[_pdf_escape(e.get("kind") or e.get("code") or _("Exception")),
				 _pdf_escape(e.get("detail") or e.get("message") or e.get("reason") or e.get("title") or "")]
				if isinstance(e, dict) else [_("Exception"), _pdf_escape(e)]
				for e in exceptions
			],
		))

	notes = run.get("auditor_notes") or pack.get("notes")
	if notes:
		parts.append(f"<h2>{_pdf_escape(_('Auditor notes'))}</h2><p>{_pdf_escape(notes)}</p>")

	lang = getattr(frappe.local, "lang", "en") or "en"
	if not re.fullmatch(r"[a-z]{2,3}(-[A-Z]{2})?", str(lang)):
		lang = "en"
	rtl = lang.split("-", 1)[0] == "ar"
	align = "right" if rtl else "left"
	return (
		f'<!DOCTYPE html>\n<html lang="{lang}" dir="{"rtl" if rtl else "ltr"}">\n'
		f'<head><meta charset="utf-8"><title>{_pdf_escape(title)}</title>\n'
		"<style>\n"
		f"@page {{ size: {page_size}; margin: 10mm; }}\n"
		"body{font-family:system-ui,sans-serif;font-size:10px;color:#18181b;margin:0}\n"
		"h1{font-size:16px;margin:0 0 4px}\n"
		"h2{font-size:12px;margin:14px 0 6px;page-break-after:avoid;break-after:avoid}\n"
		".meta{color:#52525b;font-size:9px;margin-bottom:12px}\n"
		"table.kpi-grid{border-collapse:separate;border-spacing:6px 0;width:100%;margin:0 -6px 10px}\n"
		"td.kpi{border:1px solid #d4d4d8;padding:6px 10px;vertical-align:top}\n"
		".kpi .lbl{font-size:8px;text-transform:uppercase;letter-spacing:.04em;color:#52525b}\n"
		".kpi .val{font-size:13px;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}\n"
		"table{border-collapse:collapse;width:100%;margin-bottom:10px}\n"
		f"th,td{{border:1px solid #d4d4d8;padding:4px 6px;text-align:{align};overflow-wrap:break-word}}\n"
		"th{background:#f4f4f5;font-size:8.5px;text-transform:uppercase;letter-spacing:.03em}\n"
		"thead{display:table-header-group}\n"
		"tr{page-break-inside:avoid;break-inside:avoid}\n"
		"td.num,th.num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}\n"
		"</style></head>\n<body>\n"
		f"<h1>{_pdf_escape(title)}</h1>\n"
		f'<div class="meta">{_pdf_escape(meta)}</div>\n'
		f"{''.join(parts)}\n</body></html>"
	)


@frappe.whitelist(methods=["GET"])
@require_roles(*AUDIT_READ_ROLES, scope={"audit": "Night Audit Run"})
def download_audit_pack_pdf(audit: str, orientation: str | None = None):
	"""Stream the saved Night Audit Pack as an A4 PDF (Landscape by default)."""
	requested = (orientation or "").strip().lower()
	if requested and requested not in _VALID_AUDIT_PRINT_ORIENTATIONS:
		frappe.throw(
			_("Invalid print orientation '{0}'. Choose landscape, portrait, or auto.").format(orientation),
			frappe.ValidationError,
		)
	result = night_audit_pack(audit)
	if not result.get("has_pack") or not result.get("pack"):
		frappe.throw(
			result.get("message") or _("No audit pack was saved for this run."),
			frappe.ValidationError,
		)
	chosen = requested or result.get("default_print_orientation") or "landscape"
	effective = "portrait" if chosen == "portrait" else "landscape"
	html = _render_audit_pack_pdf_html(audit, result["run"], result["pack"], effective)
	from frappe.utils.pdf import get_pdf
	pdf_bytes = get_pdf(
		html,
		options={
			"orientation": "Portrait" if effective == "portrait" else "Landscape",
			"page-size": "A4",
			"margin-top": "10mm",
			"margin-right": "10mm",
			"margin-bottom": "10mm",
			"margin-left": "10mm",
		},
	)
	safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(audit or "night-audit-pack")).strip("._") or "night-audit-pack"
	frappe.local.response.update(filename=f"{safe_name}.pdf", filecontent=pdf_bytes, type="download")


# the money in a saved pack: the front desk runs End of Day but sees no
# revenue, ADR, RevPAR, collections or balances (kamra.dashboards.sees_figures);
# it keeps movement, prechecks, its cashier sessions and the journal
PACK_FIGURE_SECTIONS = ("approvals_waived", "fixed_rate_variance", "statistics", "manager_flash", "audit_report",
                        "revenue_by_transaction_code", "ledger_balances", "city_ledger",
                        "overdue_ar", "deposit_ledger", "gl_control_tieout", "revenue_centres",
                        "room_status", "room_charges", "checked_out_settlements", "departmental_reconciliation",
                        "cashier_collections_by_mode", "cashier_collections_by_user",
                        "pos_audit", "pos_room_postings", "receipt_detail", "pms_sales_by_type",
                        "tax_determination")
PACK_FIGURE_REPORTS = ("approvals_waived", "fixed_rate_variance", "audit_report", "manager_flash", "city_ledger", "deposit_ledger",
                       "trial_balance", "occupancy", "revenue_centres", "daily_audit", "pos_audit", "manager_report")


_DESK_RUN_FIELDS = (
	"name", "audit", "property", "business_date", "status", "trigger", "run_trigger", "run_by",
	"creation", "notes", "auditor_notes", "exceptions", "room_charges_posted", "fixed_charges_posted",
	"package_elements_posted", "package_breakage_count", "no_shows_flagged", "late_arrivals_held",
	"no_show_fees_waived", "folios_opened", "stays_extended",
)
_DESK_STAY_FIELDS = (
	"reservation", "guest_name", "room", "room_type", "check_in_date", "check_out_date",
	"status", "adults", "children", "company", "folio", "source", "outcome", "eta", "reason",
	"cancellation_number", "cancelled_on",
)


def _operational_fields(row, keys):
	return {key: row[key] for key in keys if key in row}


def _operational_rows(rows, keys):
	return [_operational_fields(row, keys) for row in rows or [] if isinstance(row, dict)]


def _visible_cashier_sessions(sessions):
	from kamra.dashboards import sees_figures
	if sees_figures():
		return sessions
	return _operational_rows(sessions, (
		"name", "session", "cashier", "cashier_id", "user", "user_name", "business_date",
		"status", "terminal", "outlet", "opened_at", "closed_at"))


def visible_close_result(result):
	from kamra.dashboards import sees_figures
	if not result or sees_figures():
		return result
	view = _operational_fields(result, (*_DESK_RUN_FIELDS, "already_ran", "has_pack", "next_business_date",
	                                  "acknowledged", "held", "skipped", "message", "blockers",
	                                  "closed_at_utc", "closed_at_property_local",
	                                  "early_close_override", "early_close_reason_code"))
	if "held_late_arrivals" in result:
		view["held_late_arrivals"] = _operational_rows(result["held_late_arrivals"], _DESK_STAY_FIELDS)
	return view


def _visible_reports() -> list[dict]:
	from kamra.dashboards import sees_figures
	allowed = None if sees_figures() else {"journal", "cashier_summary", "no_shows", "exceptions"}
	return [{"key": k, "title": t} for k, t in REPORTS if allowed is None or k in allowed]


def _strip_figures(pack: dict) -> dict:
	from kamra.dashboards import sees_figures
	if sees_figures():
		return pack
	view = _operational_fields(pack, ("version", "revision", "release", "property", "property_name", "legal_name", "city",
	                                 "currency", "currency_symbol", "business_date", "generated_at",
	                                 "generated_by", "rebuilt_at", "rebuilt_by", "prechecks_source", "prechecks_rebuilt_at", "notes",
	                                 "early_close_override"))
	if isinstance(pack.get("run"), dict):
		view["run"] = _operational_fields(pack["run"], _DESK_RUN_FIELDS)
	for key in ("in_house", "arrivals", "departures", "no_shows", "held_late_arrivals", "cancellations"):
		if key in pack:
			view[key] = _operational_rows(pack[key], _DESK_STAY_FIELDS)
	if "cashier_sessions" in pack:
		view["cashier_sessions"] = _visible_cashier_sessions(pack["cashier_sessions"])
	if isinstance(pack.get("journal"), dict):
		journal = pack["journal"]
		view["journal"] = {"business_date": journal.get("business_date"), "lines": _operational_rows(
			journal.get("lines"), ("date", "time", "room", "guest_name", "folio", "ledger", "transaction_code", "cashier"))}
	if "acknowledgements" in pack:
		view["acknowledgements"] = [_ack_metadata(ack) for ack in pack["acknowledgements"] or []]
	if "prechecks" in pack:
		view["prechecks"] = []
		for row in _redact_check_figures(pack.get("prechecks")):
			check = _operational_fields(row, ("key", "title", "severity", "count", "truncated", "action", "action_key", "resolve",
			                                  "exception", "acknowledgement", "unverified", "can_override_gl_variance"))
			check["items"] = _operational_rows(row.get("items"), (*_DESK_STAY_FIELDS, "name", "key", "ledger",
			                                                   "outlet", "bill", "till", "cashier"))
			if row.get("key") == "gl_control_tieout":
				check["summary"] = row.get("summary")
			view["prechecks"].append(check)
	view["reports"] = _visible_reports()
	view["figures_hidden"] = True
	return view


_CLOSE_TOTAL_FIELDS = ("fixed_charges_amount", "package_elements_amount", "package_breakage_total")


def _pack_summary_from_run(run) -> dict:
	return {
		**{field: flt(run.get(field)) if run.close_totals_recorded else None for field in _CLOSE_TOTAL_FIELDS},
		"audit": run.name,
		"status": run.status,
		"room_charges_posted": cint(run.room_charges_posted),
		"amount_posted": flt(run.amount_posted),
		"no_shows_flagged": cint(run.no_shows_flagged),
		"late_arrivals_held": cint(run.late_arrivals_held),
		"no_show_fees_waived": cint(run.no_show_fees_waived),
		"folios_opened": cint(run.folios_opened),
		"trigger": run.run_trigger,
		"run_by": run.run_by,
		"exceptions": cint(run.exceptions),
		"notes": run.auditor_notes,
	}


def _no_shows_for_pack(property: str, bd: str) -> list[dict]:
	rows = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "No Show", "check_in_date": bd},
		fields=["name", "guest_name", "room", "room_type", "source", "channel"],
		order_by="name asc", limit_page_length=MAX_ITEMS)
	return [{
		"reservation": r.name, "guest_name": r.guest_name,
		"room": _room_no(r.room), "room_type": room_type_label(r.room_type, property),
		"source": r.channel or r.source, "outcome": "no_show",
	} for r in rows]


@frappe.whitelist(methods=["POST"])
@require_roles(*AUDIT_ROLES, scope={"audit": "Night Audit Run"})
def rebuild_audit_pack(audit: str, rebuild_reason: str | None = None):
	"""Rebuild and save the printable audit pack for a completed run.
	Use when the automatic night left has_pack false, or to refresh the
	pack. Does not re-post charges or roll the business date."""
	if not frappe.db.exists("Night Audit Run", audit):
		frappe.throw(_("Night audit run {0} not found.").format(audit),
		             frappe.DoesNotExistError)
	reason = (rebuild_reason or "").strip()
	if not reason:
		frappe.throw(_("Enter a rebuild reason for the night audit pack."))
	# Serialize the snapshot read, attachment and replacement across concurrent requests.
	with audit_run_access._operation(audit):
		run = frappe.get_doc("Night Audit Run", audit, for_update=True)
	from kamra.crs import assert_property_access
	assert_property_access(run.property)
	if run.status == "Draft":
		frappe.throw(_("Finish End of Day before printing the audit pack."))
	bd = _iso(run.business_date)
	acks = []
	if run.acknowledgements:
		try:
			acks = json.loads(run.acknowledgements)
		except ValueError:
			acks = []
	# Prefer the original pack's prechecks / held_late when a partial JSON
	# still exists (failed save mid-write). Otherwise rebuild live sections
	# and mark prechecks as rebuilt so printers know they are not the night's
	# snapshot. Held late arrivals cannot be reconstructed after the fact.
	prior = _loads(run.report_pack, {})
	prior = prior if isinstance(prior, dict) else {}
	has_prechecks = isinstance(prior.get("prechecks"), list)
	checks = prior["prechecks"] if has_prechecks else run_checks(run.property, bd)
	held_late = list(prior.get("held_late_arrivals") or [])
	if not held_late and cint(run.late_arrivals_held):
		held_late = [{
			"reservation": None,
			"guest_name": None,
			"eta": None,
			"reason": _("({n} late arrival(s) held that night — list not "
			            "saved on the original pack)").format(
				n=cint(run.late_arrivals_held)),
		}]
	summary = _pack_summary_from_run(run)
	if isinstance(prior.get("run"), dict):
		for key, value in prior["run"].items():
			if key not in _CLOSE_TOTAL_FIELDS:
				summary[key] = value
			elif value is not None:
				summary[key] = flt(value)
	pack = build_pack(
		run.property, bd, checks=checks, acknowledgements=acks,
		summary=summary, no_shows=_no_shows_for_pack(run.property, bd),
		held_late=held_late, prior=prior)
	if run.report_pack:
		content = run.report_pack.encode("utf-8")
		digest = hashlib.sha256(content).hexdigest()
		revision = int(prior.get("revision", 1))
		archive = frappe.get_doc({
			"doctype": "File", "file_name": f"audit-r{revision}-{digest}.json",
			"attached_to_doctype": run.doctype, "attached_to_name": run.name,
			"is_private": 1, "content": content,
		}).insert(ignore_permissions=True)
		# File owners can read the raw snapshot even without figure access.
		# Frappe assigns the caller on insert. Keep access tied to the audit run.
		frappe.db.set_value("File", archive.name, "owner", "Administrator", update_modified=False)
		pack.update(revision=revision + 1, supersedes_sha256=digest, prior_revision_file=archive.file_url,
		            revision_history=[*prior.get("revision_history", []),
		                              {"revision": revision, "sha256": digest, "file_url": archive.file_url}])
	pack["rebuild_reason"] = reason
	pack["rebuilt_at"] = str(now_datetime())
	pack["rebuilt_by"] = frappe.session.user
	pack["prechecks_source"] = (
		(prior.get("prechecks_source") or "original") if has_prechecks else "live_rebuild")
	if pack["prechecks_source"] == "live_rebuild":
		pack["prechecks_rebuilt_at"] = ((prior.get("prechecks_rebuilt_at") or prior.get("rebuilt_at"))
		                               if has_prechecks else pack["rebuilt_at"])
	run.report_pack = json.dumps(pack, default=str)
	audit_run_access.save_for_operation(run)
	from kamra.savings import log_action
	log_action(
		"rebuild_audit_pack", "Night Audit Run", run.name, run.property,
		rationale=f"Rebuilt audit pack for {bd}: {reason}",
		channel="MCP" if frappe.flags.get("kamra_agent_call") else "Desk")
	return night_audit_pack(audit)


def _can_recover_business_date():
	return bool(recover_stuck_business_date._kamra_roles.intersection(frappe.get_roles()))


def stuck_business_date(property: str) -> dict | None:
	"""A Completed (or Warnings) run exists for the *current* business date —
	the roll did not stick after a successful audit. Returns the run, or None."""
	from kamra.business_date import get_business_date
	bd = get_business_date(property)
	row = frappe.db.get_value(
		"Night Audit Run",
		{"property": property, "business_date": bd, "status": ("!=", "Draft")},
		["name", "status", "business_date", "run_trigger"], as_dict=True)
	if not row:
		return None
	return {
		"audit": row.name, "status": row.status,
		"business_date": _iso(row.business_date),
		"run_trigger": row.run_trigger,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin", "Night Auditor", "Kamra Agent")
def recover_stuck_business_date(property: str, expected_business_date: str | None = None):
	"""Advance the business date when a completed audit exists for the
	current date but the roll did not stick. Never re-posts room nights."""
	from kamra import day_close_guard as dcg
	from kamra.business_date import advance_business_date
	from kamra.crs import assert_property_access
	assert_property_access(property)
	bd, _tz_name = dcg.assert_recover_cas(property, expected_business_date)
	stuck = stuck_business_date(property)
	if not stuck:
		frappe.throw(_("The business date is not stuck — no completed audit "
		               "for today's open date."))
	new_bd = advance_business_date(property, bd)
	from kamra.savings import log_action
	log_action(
		"night_audit_recover_bd", "Night Audit Run", stuck["audit"], property,
		rationale=f"Recovered stuck business date {bd} → {new_bd} "
		          f"(audit {stuck['audit']} already completed)",
		channel="MCP" if frappe.flags.get("kamra_agent_call") else "Desk",
		after_snapshot={"from": bd, "to": new_bd, "audit": stuck["audit"]})
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists recovery before returning
	return {"ok": True, "audit": stuck["audit"], "business_date": bd,
	        "next_business_date": new_bd}


@frappe.whitelist()
@require_roles(*AUDIT_READ_ROLES)
def night_audit_history(property: str, limit: int = 20, from_date: str | None = None,
                        to_date: str | None = None):
	"""Night Audit Runs of a property, newest first, with whether each has a
	saved audit pack. from_date/to_date narrow it to business dates in that
	range (a year of nights fits under the cap)."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	limit = max(1, min(cint(limit) or 20, 400))
	if from_date and to_date and getdate(from_date) > getdate(to_date):
		frappe.throw(frappe._("The start date is after the end date."))
	args = {"p": property, "n": limit,
	        "f": getdate(from_date) if from_date else None,
	        "t": getdate(to_date) if to_date else None}
	from kamra.dashboards import sees_figures
	args["figures"] = sees_figures()
	rows = frappe.db.sql(
		"""
		SELECT name, business_date, status, room_charges_posted,
		       CASE WHEN %(figures)s THEN amount_posted END AS amount_posted,
		       CASE WHEN %(figures)s AND close_totals_recorded THEN fixed_charges_amount END AS fixed_charges_amount,
		       CASE WHEN %(figures)s AND close_totals_recorded THEN package_elements_amount END AS package_elements_amount,
		       CASE WHEN %(figures)s AND close_totals_recorded THEN package_breakage_total END AS package_breakage_total,
		       CASE WHEN %(figures)s AND JSON_VALID(report_pack) THEN JSON_EXTRACT(report_pack,'$.run') END AS saved_summary,
		       no_shows_flagged, late_arrivals_held, folios_opened, run_trigger,
		       run_by, exceptions, creation,
		       (IFNULL(report_pack, '') != '') AS has_pack
		FROM `tabNight Audit Run`
		WHERE property = %(p)s AND status != 'Draft'
		  AND (%(f)s IS NULL OR business_date >= %(f)s)
		  AND (%(t)s IS NULL OR business_date <= %(t)s)
		ORDER BY business_date DESC, creation DESC
		LIMIT %(n)s
		""", args, as_dict=True)
	for r in rows:
		r["business_date"] = _iso(r.business_date)
		r["creation"] = _iso(r.creation)
		r["has_pack"] = bool(cint(r.has_pack))
		prior = _loads(r.pop("saved_summary"), {})
		if args["figures"] and isinstance(prior, dict):
			for field in _CLOSE_TOTAL_FIELDS:
				if prior.get(field) is not None:
					r[field] = flt(prior[field])
	if not args["figures"]:
		return [frappe._dict(_operational_fields(r, (*_DESK_RUN_FIELDS, "has_pack"))) for r in rows]
	return rows


# --- run log (scheduled and manual) -------------------------------------------

def _lock_for_review(property: str):
	from kamra.folio import current_locking_read
	# A plain read (including a metadata lookup) could open the view too early.
	with current_locking_read():
		frappe.db.sql("SELECT name FROM `tabProperty` WHERE name = %s FOR UPDATE", property)


def _rpc_method_name(path: str) -> str | None:
	for prefix in ("/api/method/", "/api/v1/method/"):
		if path.startswith(prefix):
			return path[len(prefix):].partition("/")[0] or None
	if path.startswith("/api/v2/method/"):
		method = path.removeprefix("/api/v2/method/").removesuffix("/")
		if method and "/" not in method:
			return method
	return None


def prepare_review_request():
	"""Refresh once at HTTP dispatch. Python callers own their outer transaction."""
	request = getattr(frappe.local, "request", None)
	if not request or request.method == "OPTIONS":
		return
	# Frappe dispatches form_dict.cmd before consulting the API URL.
	method = frappe.form_dict.get("cmd") or _rpc_method_name(request.path)
	if method == "kamra.night_audit.eod_acknowledge" and frappe.form_dict.get("key") == "gl_control_tieout":
		endpoint = eod_acknowledge
	elif method == "kamra.api.run_night_audit":
		from kamra.api import run_night_audit as endpoint
	else:
		return
	if request.method not in frappe.allowed_http_methods_for_whitelisted_func[endpoint]:
		return
	property = frappe.form_dict.get("property")
	if not isinstance(property, str) or not property or not endpoint._kamra_roles.intersection(frappe.get_roles()):
		return
	refresh_review_snapshot(property)


def refresh_review_snapshot(property: str):
	"""Check property access before committing the interactive request's earlier work."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	# A before_commit hook can enqueue an after_commit hook. Either can leave
	# work for the next commit, and after_commit SQL can open its snapshot.
	for _attempt in range(5):
		has_hooks = bool(frappe.db.before_commit._functions or frappe.db.after_commit._functions)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- preserve preamble writes and close callback snapshots before the review lock
		if not has_hooks:
			break
	else:
		raise frappe.TimestampMismatchError(
			_("End of Day changed in another session. Reload the night audit and try again."))
	_lock_for_review(property)


def record_run(property: str, trigger: str, fn):
	"""Run one night audit attempt (`fn`) and write a Night Audit Log row:
	Closed, Held, Skipped or Failed, with when, who and why. `fn` returning
	None means there was nothing to do, and nothing is logged. A failure is
	rolled back, logged, alerted to Hotel Admin (scheduled runs) and raised."""
	from kamra.business_date import get_business_date
	from kamra.dashboards import sees_figures
	started = now_datetime()
	message_count = len(frappe.local.message_log)
	public_refusal = None
	frappe.db.savepoint("kamra_na_run")
	try:
		out = fn()
	except Exception as e:
		frappe.db.rollback(save_point="kamra_na_run")
		code = re.search(r"\[(HSP-NA-GL-[A-Z0-9-]+|HSP-TIEOUT-GATE-001)\]", str(e))
		if trigger == "Scheduled" and isinstance(e, frappe.ValidationError) and code:
			bd = get_business_date(property)
			check = check_gl_control_tieout(property, bd)
			out = hold_and_alert(property, bd, [dict(check, refusal_code=code[1], action=frappe.utils.strip_html(str(e)))])
		else:
			refused = trigger == "Manual" and isinstance(e, (frappe.ValidationError, frappe.PermissionError))
			msg = frappe.utils.strip_html(str(e))[:1000] or type(e).__name__
			_write_log(property, trigger, get_business_date(property),
			           "Skipped" if refused else "Failed", msg, started)
			if not refused and trigger == "Scheduled":
				name = frappe.db.get_value("Property", property, "property_name") or property
				alert_staff(property, ("Hotel Admin",), f"Night audit failed - {name}",
				            f"{name}: the scheduled night audit failed: {msg}")
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the failure log must survive the caller's rollback
			if not (refused and code and not sees_figures()):
				raise
			del frappe.local.message_log[message_count:]
			public_refusal = (_("[HSP-NA-GL-003] The variance changed. Review it and approve the current fingerprint.")
			                  if code[1] == "HSP-NA-GL-003" else f"[{code[1]}] {_(_CLOSE_PERMISSION)}")

	# Raise outside the handler so neither the response messages nor the traceback include the provider text.
	if public_refusal:
		frappe.throw(public_refusal)
	if out is None:
		return None
	if out.get("held"):
		status, msg = "Held", out.get("message")
	elif out.get("already_ran"):
		status, msg = "Skipped", f"Already closed (audit {out.get('audit')})"
	elif out.get("skipped"):
		status, msg = "Skipped", out.get("message")
	else:
		status = "Closed"
		prefix = (
			f"[EARLY-CLOSE OVERRIDE: {out.get('early_close_reason_code')}] "
			if out.get("early_close_override") else ""
		)
		msg = (f"{prefix}Posted {out.get('room_charges_posted', 0)} room nights, flagged "
		       f"{out.get('no_shows_flagged', 0)} no-shows; business date is now "
		       f"{out.get('next_business_date')}")
	_write_log(property, trigger, out.get("business_date") or get_business_date(property),
	           status, msg, started, out.get("audit"), out.get("alert_fingerprint"))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- persists the run log with the run
	return out


def _write_log(property, trigger, business_date, status, message, started, audit=None, alert_fingerprint=None):
	from kamra.no_show import site_time_utc
	frappe.get_doc({
		"doctype": "Night Audit Log", "property": property,
		"business_date": business_date, "status": status, "run_trigger": trigger,
		"user": frappe.session.user, "started_at": started, "started_at_utc": site_time_utc(started).replace(tzinfo=None),
		"finished_at": now_datetime(), "message": message, "alert_fingerprint": alert_fingerprint,
		"audit": audit if audit and frappe.db.exists("Night Audit Run", audit) else None,
	}).insert(ignore_permissions=True)


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin", "Night Auditor")
def night_audit_schedule(property: str):
	"""The automatic night audit at a glance: on or off, the next run on the
	property clock (None = manual only), the business date and the last 30
	runs, scheduled and manual, from the Night Audit Log."""
	from kamra.business_date import get_business_date
	from kamra.crs import assert_property_access
	from kamra.folio import audit_clock
	assert_property_access(property)
	bd = get_business_date(property)
	now = audit_clock(property)
	runs = frappe.get_all(
		"Night Audit Log", filters={"property": property},
		fields=["business_date", "status", "run_trigger", "user", "started_at",
		        "finished_at", "message", "audit"],
		order_by="creation desc", limit=30)
	for r in runs:
		for k in ("business_date", "started_at", "finished_at"):
			r[k] = _iso(r[k])
	return {
		"auto": _setting(property, "night_audit_auto"),
		"time": _setting(property, "night_audit_time"),
		"grace_minutes": _setting(property, "night_audit_grace_minutes"),
		"timezone": frappe.db.get_value("Property", property, "timezone")
		            or frappe.utils.get_system_timezone(),
		"business_date": bd, "now": str(now.replace(microsecond=0)),
		"next_run": next_auto_run(property, bd, now), "runs": runs,
	}


def next_auto_run(property: str, bd, now) -> str | None:
	"""When the scheduler will next try to close the day, on the property
	clock `now`; None when the automatic audit is off (manual only)."""
	from datetime import timedelta, timezone
	from zoneinfo import ZoneInfo

	from frappe.utils import get_system_timezone

	from kamra.folio import _scheduled_retry_at, audit_due_at
	from kamra.no_show import property_timezone
	if not _setting(property, "night_audit_auto"):
		return None
	zone = property_timezone(property) or ZoneInfo(get_system_timezone())
	if getdate(bd) >= now.date():
		return str(audit_due_at(property, getdate(bd) + timedelta(days=1), zone))
	due = audit_due_at(property, now.date(), zone).replace(tzinfo=zone)
	retry = _scheduled_retry_at(property, bd, due)
	now_utc = now.replace(tzinfo=zone).astimezone(timezone.utc)
	next_tick = (now_utc + timedelta(minutes=15 - now.minute % 15)).replace(second=0, microsecond=0)
	while next_tick < retry:
		next_tick += timedelta(minutes=15)
	return str(next_tick.astimezone(zone).replace(tzinfo=None))


# --- scheduled hold ------------------------------------------------------------

def alert_staff(property: str, roles: tuple[str, ...], subject: str, body: str) -> bool:
	"""In-app notification (the bell) plus email to every enabled user holding
	one of `roles`. WhatsApp is deliberately not used here. Best effort: one
	recipient failing never stops the rest. Returns whether any channel accepted the alert."""
	if len(subject) > SUBJECT_MAX:
		subject = subject[:SUBJECT_MAX - 1] + "…"
	users = set(frappe.get_all("Has Role", filters={
		"role": ("in", list(roles)), "parenttype": "User"}, pluck="parent"))
	users = frappe.get_all("User", filters={
		"name": ("in", list(users) or [""]), "enabled": 1,
		"user_type": "System User"}, fields=["name", "email"])
	from kamra.authz import restricted_properties
	users = [u for u in users if (scope := restricted_properties(u.name)) is None or property in scope]
	delivered, can_email = False, True
	for u in users:
		try:
			frappe.get_doc({"doctype": "Notification Log", "for_user": u.name,
			                "type": "Alert", "subject": subject,
			                "email_content": body,
			                "document_type": "Property", "document_name": property,
			                }).insert(ignore_permissions=True)
			delivered = True
		except Exception:
			frappe.log_error(title=f"Night audit alert (in-app) failed: {u.name}")
		if u.email and can_email:
			try:
				if frappe.sendmail(recipients=[u.email], subject=subject, message=body, delayed=True):
					delivered = True
			except frappe.OutgoingEmailError:
				# no outgoing Email Account: the same for everyone, so say it once
				can_email = False
				frappe.log_error(title="Night audit alert not emailed: no outgoing Email Account")
			except Exception:
				frappe.log_error(title=f"Night audit alert (email) failed: {u.name}")
	# and the Kamra bell, for the finance team of this property
	from kamra.notifications import record
	bell_recorded = record(property, "finance", subject, doctype="Property", name=property,
	                       route="/end-of-day")
	return delivered or bell_recorded


def _saved_error_html(error) -> str:
	"""The message in a saved error, which may be a JSON list or a traceback."""
	text = str(error or "").strip()
	rows = _loads(text, None) if text.startswith("[") else None
	if isinstance(rows, list):
		text = "<br>".join(str(row) for row in rows)
	if "Traceback (most recent call last)" in text:
		# the frames are indented; the error itself starts its own line
		raised = re.search(r"^[\w.]+:\s+(.+)", text.rpartition("Traceback (")[2], re.M | re.S)
		text = raised[1] if raised else text.splitlines()[-1]
	return text


def _plain_text(html: str) -> str:
	html = re.sub(r"<(?:br|/p|/li|/div|/td|/tr|/h\d)\b[^>]*>", " ", html, flags=re.I)
	return " ".join(unescape(re.sub(r"<[^>]*>", "", html)).split())


def _failed_closings(blockers: list[dict]) -> list[dict]:
	"""The failed POS Closing Entry behind each open outlet till, whose
	`session` is its POS Opening Entry. `shortage` is the part of the reason
	anyone may read: the quantity, item and warehouse. Any other error can name
	a customer or an amount. Empty without the ERP's point of sale; a failed
	read is logged and never stops the hold."""
	tills = [i["session"] for c in blockers if c["key"] == "open_tills"
	         for i in c.get("items") or [] if i.get("source") == "outlet"]
	try:
		if not tills or not frappe.db.exists("DocType", "POS Closing Entry"):
			return []
		latest = {row.pos_opening_entry: row for row in frappe.get_all(
			"POS Closing Entry",
			filters={"pos_opening_entry": ("in", tills), "status": "Failed"},
			fields=["name", "pos_opening_entry", "error_message"],
			order_by="modified asc", limit_page_length=0)}
	except Exception:
		frappe.log_error(title="Night audit hold: failed POS closings not read")
		return []
	out = []
	for till in tills:
		if row := latest.get(till):
			html = _saved_error_html(row.error_message)
			shortage = _SHORTAGE.match(html)
			out.append({"till": till, "closing": row.name, "reason": _plain_text(html),
			            "shortage": _plain_text(shortage[0]) if shortage else ""})
	return out


def _first_few(values: list[str], sep: str) -> str:
	more = len(values) - REASONS_SHOWN
	return sep.join(values[:REASONS_SHOWN]) + (f" and {more} more" if more > 0 else "")


def _why_held(failed: list[dict], field: str) -> str:
	if not failed:
		return ""
	reasons = []
	for row in failed:
		text = row[field]
		if len(text) > REASON_MAX:
			text = text[:REASON_MAX - 1].rstrip() + "…"
		reasons.append(f"POS Closing Entry {row['closing']} failed" + (f": {text.rstrip('.')}" if text else ""))
	return f"Why: {_first_few(reasons, '; ')}. "


def _next_steps(blockers: list[dict], failed: list[dict]) -> str:
	"""What to do about each check the summary only counts. The GL tie-out
	brings its own action and remedy."""
	steps = []
	if failed:
		steps.append("Fix what the failed closing names (for a stock shortage, add the missing stock), "
		             f"then press Retry on POS Closing Entry {_first_few([f['closing'] for f in failed], ', ')}.")
	for check in blockers:
		if check["key"] == "gl_control_tieout" or _summary_gives_action(check):
			continue
		items = check.get("items") or []
		outlet = [i for i in items if check["key"] == "open_tills" and i.get("source") == "outlet"]
		if len(outlet) > len(failed):
			steps.append("Close outlet tills in the outlet POS.")
		if check.get("action") and (not items or len(items) > len(outlet)):
			steps.append(f"{check['action'].rstrip('.')}.")
	return f"Next step: {' '.join(steps)} " if steps else ""


def hold_and_alert(property: str, bd: str, blockers: list[dict]) -> dict:
	"""Scheduled run on "Hold and alert": leave the business date, write an
	Activity log row and notify Night Auditor, Finance and Hotel Admin what is
	open, why an outlet till could not close, and what to do next."""
	from kamra.savings import log_action
	summary = blocker_summary(blockers)
	gl = next((c for c in blockers if c["key"] == "gl_control_tieout"), {})
	details = {k: gl[k] for k in ("refusal_code", "category", "remedy", "fingerprint") if gl.get(k)}
	if details:
		summary += " · " + " · ".join(f"{key}: {value}" for key, value in details.items())
	states = [
		(c["key"], c["count"], bool(c.get("unverified")), c.get("hold_item_digest") or _hold_item_digest(c.get("items") or []))
		for c in blockers
	]
	state = [sorted(states), gl.get("fingerprint"), gl.get("category"), gl.get("refusal_code")]
	if gl and not gl.get("fingerprint"):
		state.append(gl.get("expected_evidence") or _legacy_gl_digest(gl))
	failed = _failed_closings(blockers)
	if failed:  # a reason that appears or changes is news; without one the saved marker stays valid
		state.append({"failed_closings": sorted([f["till"], f["closing"], f["reason"]] for f in failed)})
	fingerprint = hashlib.sha256(json.dumps(state).encode()).hexdigest()
	guidance = ("Resolve the checks and run the audit from End of Day."
	            if any(blocker_requires_resolution(c) for c in blockers)
	            else "Resolve or acknowledge the checks and run the audit from End of Day.")
	steps = _next_steps(blockers, failed)
	what = f"Night audit for {bd} was held - {summary}."
	next_up = f"The business date was not rolled. {steps}{guidance}"
	msg = f"{what} {_why_held(failed, 'reason')}{next_up}"
	# Front Desk reads the activity row, so it gets the shortage and no other error text.
	why = _why_held(failed, "shortage")
	public_message = f"{what} {why}{next_up}"
	if gl:
		_, action = _restricted_gl_action(gl, gl.get("summary") or {})
		public_message = f"Night audit for {bd} was held. {action} {why}{steps}{guidance}"
	log_action("night_audit_held", "Property", property, property,
	           rationale=public_message, agent_name="Night Audit", autonomy="Full",
	           channel="API",
	           after_snapshot={"business_date": bd,
	                           "blockers": [{"key": c["key"], "count": c["count"]}
	                                        for c in blockers]})
	previous = frappe.db.get_value("Night Audit Log", {
		"property": property, "business_date": bd, "run_trigger": "Scheduled",
		"status": "Held", "alert_fingerprint": ("is", "set")}, "alert_fingerprint", order_by="creation desc")
	if fingerprint != previous:
		try:
			name = frappe.db.get_value("Property", property, "property_name") or property
			delivered = alert_staff(property, ("Night Auditor", "Accounts Manager", *GL_VARIANCE_OVERRIDE_ROLES),
			                        f"Night audit held - {name}", escape(f"{name}: {msg}"))
			if not delivered:
				fingerprint = None
		except Exception:
			fingerprint = None
			frappe.log_error(title=f"Night audit hold alert failed: {property}")
	else:
		fingerprint = None  # Only an alerted run advances the saved state.
	return {"held": True, "business_date": bd, "alert_fingerprint": fingerprint,
	        "blockers": [{"key": c["key"], "title": c["title"],
	                      "count": c["count"]} for c in blockers],
	        "message": msg}


# --- the audit pack ------------------------------------------------------------

def _section(pack: dict, key: str, fn):
	try:
		pack[key] = fn()
	except Exception as e:
		pack.setdefault("errors", {})[key] = str(e)[:300]
		frappe.log_error(title=f"Night audit pack section failed: {key}")


def _in_house(property: str, bd: str) -> list[dict]:
	from kamra.folio import locked_night
	rows = frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In",
		         "check_in_date": ("<=", bd), "check_out_date": (">", bd)},
		fields=["name"], order_by="room asc", limit_page_length=0)
	places = _places(property)
	out = []
	for r in rows[:MAX_ITEMS]:
		res = frappe.get_doc("Reservation", r.name)
		locked = locked_night(res, bd)
		f = _guest_folio(res.name)
		out.append({
			"reservation": res.name, "guest_name": res.guest_name,
			"room": _room_no(res.room),
			"room_type": room_type_label(res.room_type, res.property),
			"check_in_date": _iso(res.check_in_date),
			"check_out_date": _iso(res.check_out_date),
			"adults": cint(res.adults), "children": cint(res.children),
			"rate": flt(locked.rate) if locked is not None else None,
			"company": res.company, "folio": f.get("name"),
			"balance": _r(f.get("balance"), places),
		})
	return out


def _movement(property: str, field: str, bd: str) -> list[dict]:
	rows = frappe.get_all(
		"Reservation",
		filters={"property": property, field: bd,
		         "status": ("not in", ("Waitlist", "Inquiry", "Quoted"))},
		fields=["name", "guest_name", "room", "room_type", "status",
		        "check_in_date", "check_out_date", "source", "channel"],
		order_by="name asc", limit_page_length=MAX_ITEMS)
	return [{
		"reservation": r.name, "guest_name": r.guest_name,
		"room": _room_no(r.room), "room_type": room_type_label(r.room_type, property),
		"status": r.status, "check_in_date": _iso(r.check_in_date),
		"check_out_date": _iso(r.check_out_date),
		"source": r.channel or r.source,
	} for r in rows]


def _cashier_sessions(property: str, bd: str, *, warnings=None) -> list[dict]:
	rows = frappe.db.sql(
		"""
		SELECT name, user, cashier, business_date, status, terminal, outlet,
		       opening_float, system_cash, system_card, system_upi, system_other,
		       paid_outs, drops, petty_cash, expected_cash, counted_cash,
		       variance, opened_at, closed_at, closed_by
		FROM `tabCashier Session`
		WHERE property = %(p)s
		  AND (business_date = %(d)s
		       OR (status = 'Open' AND (business_date <= %(d)s
		                                OR business_date IS NULL)))
		ORDER BY opened_at
		""", {"p": property, "d": bd}, as_dict=True)
	from kamra.cashier import _session_foreign_drawers
	drawers_by_sess = _session_foreign_drawers([r.name for r in rows], property) if rows else {}
	out = []
	for r in rows:
		closed = r.status == "Closed"
		out.append({
			"session": r.name, "user": r.user,
			"user_name": frappe.db.get_value("User", r.user, "full_name") or r.user,
			"cashier_id": frappe.db.get_value("Cashier", r.cashier, "cashier_id"),
			"business_date": _iso(r.business_date), "status": r.status,
			"terminal": r.terminal, "outlet": r.outlet, "opening_float": flt(r.opening_float),
			"cash": flt(r.system_cash), "card": flt(r.system_card),
			"upi": flt(r.system_upi), "other": flt(r.system_other),
			"paid_outs": flt(r.paid_outs), "drops": flt(r.drops),
			"petty_cash": flt(r.petty_cash),
			"expected_cash": flt(r.expected_cash),
			"counted_cash": flt(r.counted_cash) if closed else None,
			"variance": flt(r.variance) if closed else None,
			"foreign_drawers": drawers_by_sess.get(r.name, []),
			"opened_at": _iso(r.opened_at), "closed_at": _iso(r.closed_at),
		})
	from kamra.erp_books import erp_pos_url
	from kamra.outlet_checks import outlet_cashier_sessions, read_outlet_report
	if erp_pos_url():
		sessions, warning = read_outlet_report(outlet_cashier_sessions, property, bd)
		if warning and warnings is not None:
			warnings["cashier_warning"] = warning
		if sessions:
			out.extend(sessions)
			out.sort(key=lambda r: ((r["opened_at"] or "").replace("T", " "), r["session"]))
	return out


def _revenue_centres(property, bd, periods):
	from kamra.outlet_checks import outlet_room_postings_range, read_outlet_report
	bd = str(bd)
	day, mtd = periods[:2]
	keys = ("outlets", "payments_by_mode", "taxes_by_account", "direct_postings")
	result = {label: {"outlet_warning": period.get("outlet_warning"), **{k: period[k] for k in keys}} for label, period in (("day", day), ("mtd", mtd))}
	from kamra.erp_books import erp_pos_url
	pos_url = erp_pos_url()
	if not pos_url:
		rows, _ = _local_room_postings(property, mtd["from_date"], bd)
		result["day"]["room_postings"] = [r for r in rows if r["posted_at"] == bd]
		result["mtd"]["room_postings"] = rows
		return result
	day_items, _, warning = _room_posting_items(property, bd, pos_url)
	result["day"]["postings_warning"] = warning
	result["day"]["room_postings"] = day_items
	if mtd["from_date"] == bd:
		result["mtd"]["room_postings"] = day_items
		result["mtd"]["postings_warning"] = warning
	else:
		response, warning = read_outlet_report(outlet_room_postings_range, property, mtd["from_date"], bd)
		rows, verified = response if response is not None else ([], False)
		result["mtd"]["postings_warning"] = warning
		result["mtd"]["room_postings"] = [_outlet_posting_item(r) for r in rows]
		result["mtd"]["room_postings_unverified"] = not verified
	return result


def _departmental_reconciliation(pack):
	from kamra.audit_report import settlement_proof
	return settlement_proof(pack["audit_report"]["periods"][0], pack["audit_report"]["balances"],
	                        pack["manager_flash"]["collections"], _places(pack["property"]))


@pack_outlet_cache()
def build_pack(property: str, bd: str, *, checks: list[dict],
               acknowledgements: list[dict], summary: dict,
               no_shows: list[dict], held_late: list[dict], prior: dict | None = None,
               early_close_override: dict | None = None) -> dict:
	"""The audit pack saved on the Night Audit Run: what the night auditor
	prints. Built after the night's postings, before the date rolls. A
	section that fails is left out and named under `errors`; the audit
	itself never fails because of the pack."""
	from kamra import __version__, ledger, net_basis, reports
	basis = net_basis.for_property(property, refresh=True)
	prop = frappe.db.get_value(
		"Property", property, ["property_name", "currency", "legal_name",
		                       "city", "rates_include_tax"], as_dict=True) or {}
	acked = {a["key"]: a for a in acknowledgements}
	prechecks = []
	for c in checks:
		row = dict(c)
		row["acknowledgement"] = acked.get(c["key"])
		row["exception"] = c["severity"] == "block" and bool(c["count"] or c.get("unverified"))
		prechecks.append(row)
	currency, currency_symbol = _property_currency_meta(property)
	pack: dict = {
		"version": 3, "revision": 1, "supersedes_sha256": None, "revision_history": [],
		"prior_revision_file": None, "rebuild_reason": None, "rebuilt_at": None, "rebuilt_by": None,
		"release": frappe.conf.get("kamra_release") or __version__,
		"property": property,
		"property_name": prop.get("property_name") or property,
		"legal_name": prop.get("legal_name"),
		"city": prop.get("city"),
		"currency": prop.get("currency") or currency,
		"currency_symbol": currency_symbol,
		"revenue_basis": net_basis.describe(basis),
		"business_date": bd,
		"generated_at": str(now_datetime()),
		"generated_by": frappe.session.user,
		"run": summary,
		"prechecks": prechecks,
		"acknowledgements": acknowledgements,
		"no_shows": no_shows,
		"held_late_arrivals": held_late,
	}
	total_rooms = frappe.db.count("Room", {"property": property}) or 0
	# the closed date's posted figures; the daytime projection is not kept
	_section(pack, "statistics",
	         lambda: {**{k: v for k, v in reports._day_stats(property, bd, total_rooms).items()
	                     if k not in reports.PROJECTED_KEYS},
	                  "total_rooms": total_rooms})
	_section(pack, "manager_flash",
	         lambda: _raw(reports.manager_flash)(property, bd))
	from kamra import audit_report
	_section(pack, "audit_report", lambda: audit_report.build(property, bd))
	_section(pack, "revenue_by_transaction_code",
	         lambda: _raw(ledger.journal_by_transaction_code)(property, bd))
	_section(pack, "ledger_balances",
	         lambda: _raw(ledger.ledger_balances)(property, bd))
	def posted_gl_summary():
		check = check_gl_control_tieout(property, bd)
		summary = check["summary"]
		if summary and summary.get("close_gate") and (check["count"] or check["unverified"]):
			return {**summary, "blocked_category": check.get("category") or ("1a" if check["unverified"] else "1b")}
		return summary

	_section(pack, "gl_control_tieout", posted_gl_summary)
	if pack.get("gl_control_tieout") is None:
		def bridge_cause():
			if "gl_control_tieout" in pack.get("errors", {}):
				return "unavailable"
			disabled = frappe.db.get_value("Server Script", {"script_type": "API", "api_method": GL_CONTROL_TIEOUT_METHOD}, "disabled")
			if disabled is None:
				return "absent"
			return "disabled" if disabled else "unavailable"
		_section(pack, "gl_control_tieout_cause", bridge_cause)

	_section(pack, "in_house", lambda: _in_house(property, bd))
	_section(pack, "departures", lambda: _movement(property, "check_out_date", bd))
	_section(pack, "arrivals", lambda: _movement(property, "check_in_date", bd))
	_section(pack, "pos_room_postings", lambda: check_pos_room_postings(property, bd))
	_section(pack, "rate_variance", lambda: check_rate_variance(property, bd))
	_section(pack, "approvals_waived", lambda: approvals_waived(property, bd))
	_section(pack, "fixed_rate_variance", lambda: fixed_rate_variance(property, bd))
	_section(pack, "cashier_sessions", lambda: _cashier_sessions(property, bd, warnings=pack))
	_section(pack, "journal", lambda: journal_by_cashier(property, bd))
	_section(pack, "deposit_ledger", lambda: _deposit_ledger(property, bd))
	_section(pack, "cancellations", lambda: _cancellations(property, bd))
	live_sections = {
		"high_balance": lambda: check_high_balance(property),
		"credit_limit": lambda: check_credit_limit(property),
		"overdue_ar": lambda: check_overdue_ar(property),
		"city_ledger": lambda: _raw(ledger.city_ledger_aging)(property),
		"no_show_credits": lambda: no_show_credits(property),
	}
	if prior is None:
		for key, reader in live_sections.items():
			_section(pack, key, reader)
	else:
		carried = [key for key in live_sections if key in prior]
		pack.update({key: prior[key] for key in carried})
		original_errors = prior.get("errors") or {}
		for key in live_sections:
			if key in original_errors:
				pack.setdefault("errors", {})[key] = original_errors[key]
		original_status = prior.get("room_status") or {}
		if "out_of_service" in original_status:
			carried.append("room_status.out_of_service")
		if carried:
			pack.update(carried_over_sections=carried, carried_over_from_revision=prior.get("revision", 1),
			            basis_note="As at original close")
	from kamra import audit_pack_details as detail
	_section(pack, "revenue_centres", lambda: _revenue_centres(property, bd, pack["audit_report"]["periods"]))
	_section(pack, "pos_audit", lambda: detail.pos_audit(property, bd, pack))
	_section(pack, "receipt_detail", lambda: detail.receipt_detail(property, bd))
	def _pms_sales_and_tax():
		sales, tax_det = detail.pms_sales_by_type(
			property, bd, bd, include_folios=True, as_of_date=bd, return_meta=True
		)
		pack["tax_determination"] = tax_det
		return sales

	_section(pack, "pms_sales_by_type", _pms_sales_and_tax)
	_section(pack, "room_status", lambda: detail.room_status(
		property, bd, pack["statistics"], reports._out_of_service(property) if prior is None else None))
	if prior is not None:
		if "out_of_service" in original_status:
			pack.setdefault("room_status", {})["out_of_service"] = original_status["out_of_service"]
		elif "room_status" in pack:
			pack["room_status"].pop("out_of_service", None)
		# A prior room-status error is still relevant only if the close-time OOS count is missing.
		oos_error = original_errors.get("room_status.out_of_service", original_errors.get("room_status"))
		if original_status.get("out_of_service") is None and oos_error is not None:
			errors = pack.setdefault("errors", {})
			key = "room_status.out_of_service" if "room_status" in errors else "room_status"
			errors[key] = oos_error
	_section(pack, "room_charges", lambda: detail.room_charges(property, bd))
	_section(pack, "billed_ahead_room_charges", lambda: detail.room_charges(property, bd, billed_ahead=True))
	_section(pack, "checked_out_settlements", lambda: detail.checked_out_settlements(property, bd))
	_section(pack, "warnings", lambda: detail.pack_warnings(property, bd, pack, cint(prop.get("rates_include_tax"))))
	_section(pack, "departmental_reconciliation", lambda: _departmental_reconciliation(pack))
	_section(pack, "cashier_collections", lambda: detail.cashier_breakdown(
		property, bd, pack["cashier_sessions"], pack["manager_flash"]["collections"]))
	pack.update(pack.pop("cashier_collections", {}))
	pack["notes"] = summary.get("notes")
	override_block = early_close_override or (prior.get("early_close_override") if isinstance(prior, dict) else None)
	if override_block:
		pack["early_close_override"] = override_block
	pack["reports"] = [{"key": k, "title": t} for k, t in REPORTS]
	return pack


# The final reports the End of Day prints, in order. Each reads its section
# of the saved pack, so history shows exactly what was printed.
REPORTS = (
	("daily_audit", "Daily audit"),
	("pos_audit", "Outlet audit"),
	("manager_report", "Manager report"),
	("audit_report", "Night audit report"),
	("manager_flash", "Manager's flash"),
	("revenue_centres", "Revenue centres & outlets"),
	("journal", "Journal by cashier and transaction code"),
	("cashier_summary", "Cashier summary"),
	("guest_ledger", "Guest ledger detail"),
	("city_ledger", "City ledger / AR summary"),
	("deposit_ledger", "Deposit ledger balance"),
	("trial_balance", "Trial balance"),
	("occupancy", "Occupancy & revenue"),
	("no_shows", "No-shows and cancellations"),
	("rate_variance", "Rate variance"),
	("approvals_waived", "Approvals waived by property policy"),
	("fixed_rate_variance", "Fixed-rate variance against published rate"),
	("exceptions", "Pre-checks and exceptions"),
)


def journal_by_cashier(property: str, bd: str) -> dict:
	"""Every folio ledger posting of the business date - the night
	auditor's key report: time, room, guest, transaction code,
	description, debit, credit and the cashier who posted it, grouped by
	cashier and transaction code with subtotals."""
	places = _places(property)
	rows = frappe.db.sql(
		"""
		SELECT fle.name, fle.business_date, fle.posted_at, fle.folio,
		       fle.ledger, fle.transaction_code, fle.description,
		       fle.debit, fle.credit, fle.cashier, fle.posted_by,
		       f.guest_name, r.room, tc.description AS code_description,
		       c.cashier_id
		FROM `tabFolio Ledger Entry` fle
		LEFT JOIN `tabFolio` f ON f.name = fle.folio
		LEFT JOIN `tabReservation` r ON r.name = f.reservation
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fle.transaction_code
		LEFT JOIN `tabCashier` c ON c.name = fle.cashier
		WHERE fle.property = %(p)s AND fle.business_date = %(d)s
		ORDER BY COALESCE(c.cashier_id, fle.posted_by), fle.transaction_code,
		         fle.posted_at
		""", {"p": property, "d": bd}, as_dict=True)
	lines = []
	groups: dict = {}
	for r in rows[:MAX_ITEMS * 4]:
		cashier = r.cashier_id or r.posted_by or "-"
		line = {
			"date": _iso(r.business_date),
			"time": str(r.posted_at)[11:16] if r.posted_at else None,
			"room": _room_no(r.room), "guest_name": r.guest_name,
			"folio": r.folio, "ledger": r.ledger,
			"transaction_code": r.transaction_code,
			"code_description": r.code_description,
			"description": r.description,
			"debit": _r(r.debit, places), "credit": _r(r.credit, places),
			"cashier": cashier,
		}
		lines.append(line)
		g = groups.setdefault((cashier, r.transaction_code or "-"), {
			"cashier": cashier, "transaction_code": r.transaction_code or "-",
			"description": r.code_description or "", "entries": 0,
			"debit": 0.0, "credit": 0.0})
		g["entries"] += 1
		g["debit"] = _r(g["debit"] + line["debit"], places)
		g["credit"] = _r(g["credit"] + line["credit"], places)
	return {
		"business_date": bd, "lines": lines,
		"subtotals": list(groups.values()),
		"total_debit": _r(sum(x["debit"] for x in lines), places),
		"total_credit": _r(sum(x["credit"] for x in lines), places),
	}


def _deposit_ledger(property: str, bd: str) -> dict:
	places = _places(property)
	min_bal = 0.9 * (10 ** -places)
	rows = frappe.db.sql(
		"""
		SELECT fle.folio, SUM(fle.debit) AS debit, SUM(fle.credit) AS credit,
		       f.guest_name, f.reservation, r.room, r.status, r.check_in_date
		FROM `tabFolio Ledger Entry` fle
		LEFT JOIN `tabFolio` f ON f.name = fle.folio
		LEFT JOIN `tabReservation` r ON r.name = f.reservation
		WHERE fle.property = %(p)s AND fle.ledger = 'Deposit'
		  AND fle.business_date <= %(d)s
		GROUP BY fle.folio
		HAVING ABS(SUM(fle.debit) - SUM(fle.credit)) > %(min_bal)s
		""", {"p": property, "d": bd, "min_bal": min_bal}, as_dict=True)
	items = [{
		"folio": r.folio, "reservation": r.reservation,
		"guest_name": r.guest_name, "room": _room_no(r.room),
		"status": r.status, "check_in_date": _iso(r.check_in_date),
		"balance": _r(flt(r.debit) - flt(r.credit), places),
	} for r in rows]
	return {"items": items,
	        "total": _r(sum(i["balance"] for i in items), places)}


def _cancellations(property: str, bd: str) -> list[dict]:
	rows = frappe.db.sql(
		"""
		SELECT name, guest_name, room_type, check_in_date, check_out_date,
		       cancellation_number, cancellation_fee, cancellation_reason,
		       cancelled_on, source, channel
		FROM `tabReservation`
		WHERE property = %(p)s AND status = 'Cancelled'
		  AND DATE(cancelled_on) = %(d)s
		ORDER BY cancelled_on
		""", {"p": property, "d": bd}, as_dict=True)
	return [{
		"reservation": r.name, "guest_name": r.guest_name,
		"room_type": room_type_label(r.room_type, property),
		"check_in_date": _iso(r.check_in_date),
		"check_out_date": _iso(r.check_out_date),
		"cancellation_number": r.cancellation_number,
		"fee": flt(r.cancellation_fee), "reason": r.cancellation_reason,
		"source": r.channel or r.source, "cancelled_on": _iso(r.cancelled_on),
	} for r in rows]


# --- End of Day wizard ---------------------------------------------------------

def _insert_draft(doc) -> bool:
	"""False when the name is taken. Callers run this inside current_locking_read:
	a taken name is then 1062 (statement only), never 1020 (whole transaction)."""
	from kamra.folio import payment_savepoint
	mark = len(frappe.local.message_log)
	try:
		with payment_savepoint():
			doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		del frappe.local.message_log[mark:]  # db_insert's "already exists" msgprint
		return False
	return True


def _draft(property: str, bd: str, create: bool = False, *, accept_newer: bool = False) -> str | None:
	"""The Draft run for (property, bd). Creation serializes on the Property row
	(close locks it first). A draft committed after this snapshot began is refused
	unless accept_newer; that caller reads the run with a locking read."""
	from kamra.folio import current_locking_read
	filters = {"property": property, "business_date": bd, "status": "Draft"}
	name = frappe.db.get_value("Night Audit Run", filters, "name")
	if name and create and not accept_newer:
		visible_modified = frappe.db.get_value("Night Audit Run", name, "modified")
		with current_locking_read():
			current_modified = frappe.db.get_value("Night Audit Run", name, "modified", for_update=True)
		if current_modified is None or current_modified != visible_modified:
			raise frappe.TimestampMismatchError(
				_("End of Day changed in another session. Reload the night audit and try again."))
	if name or not create:
		return name
	doc = frappe.get_doc({
		"doctype": "Night Audit Run", "property": property,
		"business_date": bd, "status": "Draft", "eod_step": 1,
		"run_trigger": "Manual", "run_by": frappe.session.user,
		"log": "End of Day started.",
	})
	doc.set_new_name()
	with current_locking_read():
		_reviewed_business_date(property, str(bd))
		if _insert_draft(doc):
			return doc.name
		status = frappe.db.get_value("Night Audit Run", doc.name, "status", for_update=True)
	if status == "Draft" and accept_newer:
		return doc.name
	raise frappe.TimestampMismatchError(
		_("End of Day changed in another session. Reload the night audit and try again."))


def _step_rows(checks: list[dict], state: dict, acks: list[dict],
               ran: bool) -> list[dict]:
	by_key = {c["key"]: c for c in checks}
	acked = {a["key"] for a in acks}
	out = []
	for i, (key, title, keys) in enumerate(STEPS, start=1):
		mine = [by_key[k] for k in keys if k in by_key]
		blocking = [c for c in mine if c["severity"] == "block" and (c["count"] or c.get("unverified"))
		            and c["key"] not in acked]
		if ran and i <= RUN_STEP:
			status = "done"
		elif blocking:
			status = "blocked"
		else:
			status = state.get(key) or "pending"
		out.append({
			"index": i, "key": key, "title": title, "checks": list(keys),
			"status": status,
			"count": sum(c["count"] for c in mine if c["severity"] != "info"),
			"blocking": [c["key"] for c in blocking],
		})
	return out


def _eod_state(property: str, audit: str | None = None) -> dict:
	from kamra import day_close_guard as dcg
	from kamra.business_date import get_business_date
	prop = frappe.db.get_value(
		"Property", property,
		["property_name", "currency", "require_cashier_pin", "timezone"],
		as_dict=True) or {}
	# stuck_date: a completed audit exists for the *current* open BD — the
	# roll did not stick. Surface it so the wizard never looks "fully closed"
	# while the property is still on yesterday.
	stuck = stuck_business_date(property)
	currency, currency_symbol = _property_currency_meta(property)
	open_bd = get_business_date(property)
	close_ctx = dcg.build_close_context(property, business_date=open_bd, tz_name=prop.get("timezone"))
	base = {
		"property": property,
		"property_name": prop.get("property_name") or property,
		"property_timezone": close_ctx["property_timezone"],
		"property_date": close_ctx["property_date"],
		"currency": prop.get("currency") or currency,
		"currency_symbol": currency_symbol,
		"server_date": str(getdate()),
		"server_time": str(now_datetime())[:16],
		"property_now": close_ctx["property_now"],
		"property_now_utc": close_ctx["property_now_utc"],
		"require_cashier_pin": cint(prop.get("require_cashier_pin")),
		# hook: a property that turns on blind cashier counts hides the
		# expected cash from whoever counts the drawer
		"blind_count": 0,
		"high_balance_threshold": flt(_setting(property, "na_high_balance_threshold")),
		"auto_audit_with_blockers": _setting(property, "na_auto_audit_with_blockers"),
		"reports": _visible_reports(),
		"stuck_date": stuck,
		"open_business_date": open_bd,
		"can_recover": _can_recover_business_date(),
		"can_acknowledge": can_acknowledge_checks(),
		"can_close": can_close_day(property),
		"front_desk_may_close_day": cint(_setting(property, "front_desk_may_close_day")),
		"last_closed_audit": close_ctx["last_closed_audit"],
		"close_window": close_ctx["close_window"],
	}
	if audit:
		# a finished run: the wizard resumes at its reports
		run = frappe.db.get_value(
			"Night Audit Run", audit,
			["name", "property", "business_date", "status", "eod_step",
			 "eod_state", "auditor_notes", "acknowledgements", "report_pack"],
			as_dict=True)
		if not run or run.property != property:
			frappe.throw(_("Night audit run {0} not found.").format(audit),
			             frappe.DoesNotExistError)
		if run.status != "Draft":
			pack = _loads(run.report_pack, {})
			state = _loads(run.eod_state, {})
			acks = _visible_acknowledgements(_loads(run.acknowledgements, []))
			checks = _redact_check_figures(pack.get("prechecks") or [])
			return {**base, "business_date": _iso(run.business_date),
			        "audit": run.name, "ran": True, "status": run.status,
			        "current_step": max(cint(run.eod_step), RUN_STEP + 1),
			        "notes": run.auditor_notes, "acknowledgements": acks,
			        "checks": checks, "has_pack": bool(pack), "prechecks_source": pack.get("prechecks_source"),
			        "prechecks_rebuilt_at": pack.get("prechecks_rebuilt_at") or pack.get("rebuilt_at"),
			        "steps": _step_rows(checks, state, acks, True),
			        "sessions": _visible_cashier_sessions(pack.get("cashier_sessions") or []), "cashier_warning": pack.get("cashier_warning")}
	bd = get_business_date(property)
	done = frappe.db.get_value(
		"Night Audit Run", {"property": property, "business_date": bd,
		                    "status": ("!=", "Draft")}, "name")
	if done:
		return _eod_state(property, done)
	draft = _draft(property, bd, create=True, accept_newer=True)
	fields = ["eod_step", "eod_state", "auditor_notes", "acknowledgements"]
	run = frappe.db.get_value("Night Audit Run", draft, fields, as_dict=True)
	if not run:  # Committed after this snapshot began; _draft holds its lock.
		from kamra.folio import current_locking_read
		with current_locking_read():
			run = frappe.db.get_value("Night Audit Run", draft, fields, as_dict=True, for_update=True)
	checks = run_checks(property, bd)
	state = _loads(run.eod_state, {})
	acks = draft_acknowledgements(property, checks, run.acknowledgements)
	checks = _annotate_check_permissions(property, _redact_check_figures(checks))
	sessions = _cashier_sessions(property, bd, warnings=base)
	return {**base, "business_date": bd, "audit": draft, "ran": False,
	        "status": "Draft", "current_step": cint(run.eod_step) or 1,
	        "notes": run.auditor_notes, "acknowledgements": acks,
	        "checks": checks,
	        "blockers": [c["key"] for c in open_blockers(checks)
	                     if c["key"] not in {a["key"] for a in acks}],
	        "steps": _step_rows(checks, state, acks, False),
	        "sessions": _visible_cashier_sessions(sessions)}


@frappe.whitelist(methods=["POST"])
@require_roles(*AUDIT_ROLES)
def eod_session(property: str, audit: str | None = None):
	"""Open (or resume) End of Day for the property's current business date:
	the draft run that keeps the wizard's progress, every pre-check and
	the step list with each step's status (pending, done, blocked). With
	`audit`, a finished run is shown at its final reports."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	if not frappe.db.exists("Property", property):
		frappe.throw(_("Unknown property."))
	return _eod_state(property, audit)


def _reviewed_business_date(property: str, reviewed: str | None) -> str:
	from kamra.business_date import get_business_date
	if reviewed is None:
		return get_business_date(property)
	# Hold the same property lock as close until the draft write completes.
	from kamra.folio import current_locking_read
	with current_locking_read():
		open_date = frappe.db.get_value("Property", property, "business_date", for_update=True)
	current = str(open_date or get_business_date(property))
	if reviewed != current:
		frappe.throw(_("The business date has changed. Reload the night audit before saving."))
	return current


@frappe.whitelist(methods=["POST"])
@require_roles(*AUDIT_ROLES)
def eod_progress(property: str, step: int | None = None,
                 status: str | None = None, key: str | None = None,
                 notes: str | None = None, business_date: str | None = None):
	"""Save the wizard's place: the current step (1-based), a step's status
	(`key` + `status`: done | skipped | pending) and the manager notes.
	A blocked step cannot be marked done - acknowledge it first."""
	from kamra.crs import assert_property_access
	assert_property_access(property)
	if (key in ("run", "finalize") and status in ("done", "skipped")) or (
		step is not None and cint(step) >= RUN_STEP
	):
		assert_can_close_day(property)
	bd = _reviewed_business_date(property, business_date)
	draft = _draft(property, bd, create=True)
	doc = audit_run_access.load_for_operation(draft)
	state = _loads(doc.eod_state, {})
	if key:
		if key not in STEP_KEYS:
			frappe.throw(_("Unknown End of Day step: {0}").format(key))
		if status not in ("done", "skipped", "pending"):
			frappe.throw(_("Step status must be done, skipped or pending."))
		if status in ("done", "skipped"):
			checks = dict((k, c) for k, _t, c in STEPS)[key]
			live = {c["key"]: c for c in run_checks(property, bd)} if checks else {}
			acked = {a["key"] for a in draft_acknowledgements(
				property, list(live.values()), doc.acknowledgements)}
			blocking = [live[k] for k in checks if k in live
			            and live[k]["severity"] == "block" and (live[k]["count"] or live[k].get("unverified"))
			            and k not in acked]
			if blocking:
				frappe.throw(_("{0} still has open items - resolve them or "
				               "acknowledge with a reason.").format(
					blocking[0]["title"]))
		state[key] = status
		doc.eod_state = json.dumps(state)
	if step is not None:
		doc.eod_step = max(1, min(cint(step), RUN_STEP))
	if notes is not None:
		doc.auditor_notes = (notes or "").strip()[:5000] or None
	audit_run_access.save_for_operation(doc)
	return {"audit": doc.name, "current_step": doc.eod_step, "state": state,
	        "notes": doc.auditor_notes}


@frappe.whitelist(methods=["POST"])
@require_roles(*AUDIT_ROLES)
def eod_acknowledge(property: str, key: str, reason: str, expected_evidence: str | None = None,
                    business_date: str | None = None):
	"""Acknowledge a blocking check with a reason so End of Day can go on.
	Who and when are recorded on the run and in the Activity log."""
	from kamra.crs import assert_property_access
	from kamra.savings import log_action
	assert_property_access(property)
	if key != "gl_control_tieout":
		validate_blocker_override(property)
	reason = (reason or "").strip()
	if len(reason) < 3:
		frappe.throw(_("Give a reason for acknowledging this check."))
	if key == "gl_control_tieout" and not (business_date or "").strip():
		frappe.throw(_("Review the business date before approving the GL variance."))
	bd = _reviewed_business_date(property, business_date)
	check = next((c for c in run_checks(property, bd) if c["key"] == key), None)
	if not check:
		frappe.throw(_("Unknown check: {0}").format(key))
	if _unverified_outlet(check):
		frappe.throw(check["action"])
	if key == "gl_control_tieout":
		if (expected_evidence or None) != _gl_approval_evidence(check):
			frappe.throw(_("[HSP-NA-GL-003] The variance changed. Review it and approve the current fingerprint."))
		if check.get("unverified") or check["count"]:
			validate_gl_variance_override(property, check, reason)
	if check["severity"] != "block" or not check["count"]:
		frappe.throw(_("{0} is not blocking the audit - nothing to "
		               "acknowledge.").format(check["title"]))
	if key != "gl_control_tieout":
		validate_blocker_override(property, check)
	draft = _draft(property, bd, create=True)
	doc = audit_run_access.load_for_operation(draft)
	acks = [a for a in _loads(doc.acknowledgements, []) if a["key"] != key]
	row = acknowledgement_rows([check], [key], reason)[0]
	acks.append(row)
	doc.acknowledgements = json.dumps(acks)
	audit_run_access.save_for_operation(doc)
	log_action("night_audit_acknowledged", "Night Audit Run", doc.name, property,
	           rationale=f"{check['title']} ({check['count']}) acknowledged "
	                     f"for {bd}: {reason}",
	           channel="MCP" if frappe.flags.get("kamra_agent_call") else "Desk",
	           after_snapshot=row)
	return {"audit": doc.name, "acknowledgement": row, "acknowledgements": acks}


NO_SHOW_ROLES = ("Front Desk", "Night Auditor", "Hotel Admin", "Kamra Agent")


def _no_show_target(reservation: str):
	"""The arrival a desk no-show acts on, refused unless it is a Confirmed
	stay due on or before the business date. Returns (res, business date)."""
	from kamra.business_date import get_business_date
	res = frappe.get_doc("Reservation", reservation)
	bd = get_business_date(res.property)
	if res.status != "Confirmed":
		frappe.throw(_("Only a Confirmed arrival can be marked no-show "
		               "(this one is {0}).").format(res.status))
	if getdate(res.check_in_date) > getdate(bd):
		frappe.throw(_("This arrival is due on {0}, after the business date "
		             "{1}.").format(res.check_in_date, bd))
	return res, bd


def _credit_default(property: str) -> str:
	return (frappe.db.get_value("Property", property, "no_show_credit_default")
	        or "Refund")


@frappe.whitelist()
@require_roles(*NO_SHOW_ROLES)
def no_show_preview(reservation: str):
	"""What marking this arrival a no-show will do, for the confirm step on
	Today, the reservation and End of Day: the fee the policy posts (pre-tax
	and with tax, the same numbers apply_no_show posts) or why there is none,
	what is already paid, and the credit left for the guest afterwards with
	the property's default for it (refund or keep)."""
	from decimal import Decimal

	from kamra import no_show
	from kamra.folio import _room_gst, policy_fee
	res, _bd = _no_show_target(reservation)
	places = _places(res.property)
	pol = no_show.policy(res.property)
	d = no_show.fee_decision(res, pol)
	fee = _r(policy_fee(res, pol.charge), places) if d.fee == "charge" else 0.0
	fee_total = (
		_r(Decimal(str(fee)) * (Decimal(1) + Decimal(str(_room_gst(res) or 0)) / Decimal(100)), places)
		if fee else 0.0
	)
	from kamra.folio import project_settlement_balances
	guest = frappe.db.get_value(
		"Folio", {"reservation": res.name, "folio_type": "Guest",
		          "status": ("!=", "Closed")}, ["name", "balance"], as_dict=True)
	project_settlement_balances([guest] if guest else [], res.property)
	balance = flt(guest.balance) if guest else 0
	paid = _r(frappe.db.sql(
		"""SELECT COALESCE(SUM(fp.amount), 0) FROM `tabFolio Payment` fp
		   JOIN `tabFolio` f ON fp.parent = f.name
		   WHERE f.reservation = %s AND f.folio_type = 'Guest'""",
		res.name)[0][0] or 0, places)
	credit_after = _r(max(Decimal(0), -(Decimal(str(balance)) + Decimal(str(fee_total)))), places)
	return {
		"reservation": res.name, "guest_name": res.guest_name,
		"check_in_date": str(res.check_in_date),
		"fee": d.fee, "fee_reason": d.reason, "fee_basis": pol.charge,
		"fee_amount": fee, "fee_total": fee_total,
		"paid": paid,
		"credit_after": credit_after,
		"credit_default": _credit_default(res.property),
	}


@frappe.whitelist(methods=["POST"])
@require_roles(*NO_SHOW_ROLES)
def eod_mark_no_show(reservation: str, reason: str | None = None):
	"""Mark an arrival that did not come a No Show now - from Today, the
	reservation or End of Day - with the property's no-show fee policy
	applied exactly as the audit applies it (fee posted on the business
	date, or waived for an OTA booking). The room is free at once: the
	channels get a push and open desk screens refresh. `credit` is what the
	guest paid beyond the fee; settle it with settle_no_show_credit."""
	from kamra import no_show
	from kamra.folio import apply_no_show
	from kamra.savings import log_action
	res, bd = _no_show_target(reservation)
	pol = no_show.policy(res.property)
	ns = apply_no_show(res, pol, no_show.fee_decision(res, pol), bd)
	ns["credit_default"] = _credit_default(res.property)
	log_action("no_show", "Reservation", res.name, res.property,
	           rationale=f"{res.name} ({res.guest_name}) marked no-show at the "
	                     f"desk: {ns['outcome']}"
	                     + (f" - {reason.strip()}" if (reason or "").strip() else ""),
	           channel="MCP" if frappe.flags.get("kamra_agent_call") else "Desk",
	           after_snapshot=ns)
	return ns


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Hotel Admin", "Kamra Agent")
def settle_no_show_credit(reservation: str, action: str, reason: str,
                          mode: str | None = None, pin: str | None = None):
	"""A no-show paid more than its fee: refund the rest to the guest (the
	refund writer, so till and ledger move) or keep it as a forfeited
	deposit, with a reason. Same roles as a folio refund."""
	from kamra.folio import settle_no_show_credit as settle
	return settle(frappe.get_doc("Reservation", reservation), action, reason,
	              mode=mode, pin=pin)


def no_show_credits(property: str) -> list[dict]:
	"""No Shows whose guest folio still holds money for the guest - a refund
	or a forfeit decision for the morning (audit pack)."""
	places = _places(property)
	min_credit = 0.5 * (10 ** -places)
	from kamra.folio import project_settlement_balances, sales_invoice_field
	linked = sales_invoice_field()
	cutoff = " AND (f.balance < %s OR f.sales_invoice != '')" if linked else " AND f.balance < %s"
	rows = frappe.db.sql(
		"""SELECT r.name, f.name AS folio, r.guest_name, r.check_in_date, -f.balance AS credit
		   FROM `tabReservation` r
		   JOIN `tabFolio` f ON f.reservation = r.name AND f.folio_type = 'Guest'
		   WHERE r.property = %s AND r.status = 'No Show'
		     AND f.status != 'Closed'""" + cutoff + " ORDER BY r.check_in_date, r.name",
		(property, -min_credit), as_dict=True)
	if linked:
		folios = [frappe._dict(name=r.folio, balance=-r.credit) for r in rows]
		project_settlement_balances(folios, property)
		for row, bill in zip(rows, folios, strict=True):
			row.credit = -bill.balance
	default = _credit_default(property)
	return [{"reservation": r.name, "guest_name": r.guest_name,
	         "check_in_date": str(r.check_in_date), "credit": _r(r.credit, places),
	         "default": default} for r in rows if r.credit > min_credit][:MAX_ITEMS]


@frappe.whitelist()
@require_roles(*AUDIT_ROLES)
def eod_overview():
	"""Manage End of Day: one row per property the user can access - the
	business date, the property's local time, arrivals and departures
	pending, open cashiers and POS bills, and the number of blockers."""
	from kamra import day_close_guard as dcg
	from kamra.authz import restricted_properties
	from kamra.business_date import get_business_date
	from kamra.no_show import property_now
	allowed = restricted_properties()
	can_recover = _can_recover_business_date()
	props = frappe.get_all("Property", filters={"disabled": 0},
	                       fields=["name", "property_name"], order_by="property_name")
	out = []
	for p in props:
		if allowed is not None and p.name not in allowed:
			continue
		bd = get_business_date(p.name)
		now = property_now(p.name)
		close_ctx = dcg.build_close_context(p.name, business_date=bd)
		tills = check_open_tills(p.name, bd)
		pos = check_open_pos_bills(p.name, bd)
		deps = check_departures_due(p.name, bd)
		outside_stay = check_charges_outside_stay(p.name, bd)
		gl_tieout = check_gl_control_tieout(p.name, bd)
		arrivals = frappe.db.count("Reservation", {
			"property": p.name, "status": "Confirmed",
			"check_in_date": ("<=", bd)})
		blockers = open_blockers([tills, pos, deps, outside_stay, gl_tieout])
		draft = frappe.db.get_value(
			"Night Audit Run", {"property": p.name, "business_date": bd,
			                    "status": "Draft"}, ["name", "eod_step"],
			as_dict=True)
		last = frappe.db.get_value(
			"Night Audit Run", {"property": p.name, "status": ("!=", "Draft")},
			["name", "business_date", "status", "report_pack", "run_trigger"],
			as_dict=True, order_by="business_date desc")
		stuck = stuck_business_date(p.name)
		held = _last_hold(p.name)
		unverified = [{k: c[k] for k in ("key", "title", "severity", "unverified", "action", "outlet_warning")}
		              for c in (tills, pos) if _unverified_outlet(c)]
		out.append({
			**({"unverified_checks": unverified} if unverified else {}),
			"property": p.name, "property_name": p.property_name or p.name,
			"property_timezone": close_ctx["property_timezone"],
			"property_date": close_ctx["property_date"],
			"business_date": bd, "property_now": close_ctx["property_now"],
			"property_now_utc": close_ctx["property_now_utc"],
			"next_auto_run": next_auto_run(p.name, bd, now),
			"arrivals_pending": arrivals,
			"departures_pending": deps["count"],
			"open_cashiers": tills["count"],
			"open_pos_bills": pos["count"],
			"charges_outside_stay": outside_stay["count"],
			"blockers": len(blockers),
			"blocker_keys": [c["key"] for c in blockers],
			"draft_step": cint(draft.eod_step) if draft else None,
			"held": held,
			"stuck_date": stuck, "can_recover": can_recover,
			"can_close": can_close_day(p.name),
			"front_desk_may_close_day": cint(_setting(p.name, "front_desk_may_close_day")),
			"last_closed_audit": close_ctx["last_closed_audit"],
			"close_window": close_ctx["close_window"],
			"last_run": {"audit": last.name,
			             "business_date": _iso(last.business_date),
			             "status": last.status,
			             "run_trigger": last.run_trigger,
			             "has_pack": bool(last.report_pack)} if last else None,
		})
	return out
