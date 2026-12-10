# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Reservation status machine (ADR-006) and inventory-live statuses.

Hotel desk bookings stay on Confirmed+. STR / Instant public bookings may use
Held and Pending Payment. Request-to-Book is stubbed via Property.booking_mode.
"""

from __future__ import annotations

# Statuses that consume sellable inventory (must stay in sync with
# kamra.siu.availability.LIVE_STATUSES).
LIVE_STATUSES = ("Confirmed", "Checked In", "Held", "Pending Payment")

# A group cannot close while it still has prospective, live or completed stays.
GROUP_CLOSE_BLOCKING_STATUSES = (*LIVE_STATUSES, "Checked Out", "Waitlist", "Requested", "Inquiry", "Quoted")

# How long an identical agent booking (no idempotency_key) counts as a retry
# of the first one. Lives here, not in api.py, so the frappe-free MCP
# registry can quote it in the tool docs.
AGENT_DUPLICATE_WINDOW_MINUTES = 10

NON_INVENTORY = (
	"Waitlist",
	"Inquiry",
	"Quoted",
	"Requested",
	"Cancelled",
	"No Show",
	"Checked Out",
)

# Allowed transitions. Missing edge = forbidden (except no-op same status).
# Cancelled / No Show are terminal from live states via dedicated APIs.
TRANSITIONS: dict[str, frozenset[str]] = {
	"Inquiry": frozenset({"Quoted", "Cancelled"}),
	"Quoted": frozenset({"Requested", "Held", "Pending Payment", "Confirmed", "Cancelled"}),
	"Requested": frozenset({"Held", "Pending Payment", "Confirmed", "Cancelled"}),
	"Held": frozenset({"Pending Payment", "Confirmed", "Cancelled"}),
	"Pending Payment": frozenset({"Confirmed", "Cancelled"}),
	"Waitlist": frozenset({"Confirmed", "Held", "Pending Payment", "Cancelled"}),
	"Confirmed": frozenset({"Checked In", "Cancelled", "No Show"}),
	"Checked In": frozenset({"Checked Out", "Cancelled"}),
	# reinstate_checkout only (same business day); it owns the transition
	"Checked Out": frozenset(),
	"Cancelled": frozenset(),
	"No Show": frozenset(),
}

DEFAULT_HOLD_MINUTES = 120
MIN_HOLD_MINUTES = 5
MAX_HOLD_MINUTES = 10080
MAX_HOLD_HOURS = MAX_HOLD_MINUTES // 60


def audit_status_change(history, day, previous, status):
	"""Keep the state before the first change of each business day (blank before insert)."""
	import json
	events = json.loads(history or "[]")
	day = str(day)
	if events and events[-1]["day"] == day:
		events[-1]["after"] = status
	else:
		events.append({"day": day, "before": previous or "", "after": status})
	return json.dumps(events, separators=(",", ":"))


def holds_inventory(status: str | None) -> bool:
	return (status or "") in LIVE_STATUSES


def assert_transition(old_status: str | None, new_status: str | None):
	"""Raise if moving between statuses is not allowed.

	Bypassed when ``frappe.flags.kamra_status_transition`` is set (APIs that
	own the transition) or during cancel via ``kamra_cancelling``.
	"""
	import frappe
	from frappe import _

	if frappe.flags.kamra_status_transition or frappe.flags.kamra_cancelling:
		return
	old = old_status or ""
	new = new_status or ""
	if not old or old == new:
		return
	allowed = TRANSITIONS.get(old)
	if allowed is None:
		return
	if new not in allowed:
		frappe.throw(
			_("Cannot move reservation from {0} to {1}.").format(old, new),
			title=_("Invalid status change"),
		)


def hold_expiry(minutes: int | None = None, property: str | None = None):
	from frappe.utils import add_to_date

	mins = int(minutes or DEFAULT_HOLD_MINUTES)
	if mins < MIN_HOLD_MINUTES:
		mins = MIN_HOLD_MINUTES
	return add_to_date(hold_now(property), minutes=mins)


def _parse_time_hms(val) -> tuple[int, int, int]:
	import datetime as dt

	if isinstance(val, dt.timedelta):
		secs = int(val.total_seconds()) % 86400
		return secs // 3600, (secs % 3600) // 60, secs % 60
	if isinstance(val, dt.time):
		return val.hour, val.minute, val.second
	raw = str(val or "").strip()
	if raw:
		parts = raw.split(":")
		try:
			h = int(parts[0])
			m = int(parts[1]) if len(parts) > 1 else 0
			s = int(parts[2].split(".")[0]) if len(parts) > 2 else 0
			if 0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60:
				return h, m, s
		except (ValueError, IndexError):
			pass
	return 14, 0, 0


def _resolve_hold_zone(property: str | None):
	import datetime as dt
	from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

	from frappe.utils import get_system_timezone

	if property:
		from kamra.no_show import property_timezone

		zone = property_timezone(property)
		if zone is not None:
			return zone
	try:
		tz_name = (get_system_timezone() or "").strip()
		return ZoneInfo(tz_name) if tz_name else dt.timezone.utc
	except (ZoneInfoNotFoundError, ValueError, AttributeError):
		return dt.timezone.utc


def hold_now(property: str | None):
	"""Naive wall-clock datetime aligned to the property's timezone when configured."""
	from frappe.utils import get_datetime, now_datetime

	if property:
		from kamra.no_show import property_now

		return get_datetime(property_now(property))
	return get_datetime(now_datetime())


def _parse_requested_datetime(requested, property: str | None = None):
	import datetime as dt

	from frappe.utils import get_datetime

	parsed = None
	if isinstance(requested, dt.datetime):
		parsed = requested
	elif isinstance(requested, str):
		raw = requested.strip()
		if not raw:
			raise ValueError("Empty hold expiry")
		try:
			parsed = dt.datetime.fromisoformat(raw)
		except ValueError:
			# Do not silently pass malformed explicit-offset / Z strings to permissive parsers.
			if any(ch in raw for ch in ("Z", "z", "+")) or (len(raw) > 10 and "-" in raw[10:]):
				raise
			candidate = raw.replace("T", " ")
			if len(candidate) == 16:
				candidate += ":00"
			parsed = get_datetime(candidate)
	else:
		raise ValueError("Invalid hold expiry type")

	if not isinstance(parsed, dt.datetime):
		raise ValueError("Invalid hold expiry")
	if parsed.tzinfo is not None:
		zone = _resolve_hold_zone(property)
		parsed = parsed.astimezone(zone).replace(tzinfo=None)
	return parsed


def desk_hold_expiry(property: str | None, requested=None, *, check_in_date=None):
	"""Compute and validate a desk Held booking's expiry datetime.

	Default is min(now + Property.hold_minutes, upper_cap) in property local time.
	Explicit overrides must lie in [now + 5 min, upper_cap], where:
	- arrival_dt = check_in_date + Property.checkin_time
	- if arrival_dt >= now + 5 min: upper_cap = min(arrival_dt, now + 10080 min)
	- if arrival_dt < now + 5 min (same-day near/late arrival):
	  upper_cap = min(now + 10080 min, max(23:59 on check_in_date, now + 5 min)).
	"""
	import datetime as dt

	import frappe
	from frappe import _
	from frappe.utils import add_to_date, get_datetime, getdate

	now = hold_now(property)
	prop = (
		frappe.db.get_value("Property", property, ["hold_minutes", "checkin_time"], as_dict=True) or {}
		if property
		else {}
	)
	default_mins = int(prop.get("hold_minutes") or DEFAULT_HOLD_MINUTES)
	default_mins = max(MIN_HOLD_MINUTES, min(MAX_HOLD_MINUTES, default_mins))
	raw_default_dt = get_datetime(add_to_date(now, minutes=default_mins))
	min_dt = get_datetime(add_to_date(now, minutes=MIN_HOLD_MINUTES))
	max_cap_dt = get_datetime(add_to_date(now, minutes=MAX_HOLD_MINUTES))

	arrival_dt = None
	end_of_arrival_day = None
	if check_in_date:
		ci = getdate(check_in_date)
		h, m, s = _parse_time_hms(prop.get("checkin_time"))
		arrival_dt = dt.datetime(ci.year, ci.month, ci.day, h, m, s)
		end_of_arrival_day = dt.datetime(ci.year, ci.month, ci.day, 23, 59, 0)

	if arrival_dt is not None and arrival_dt < min_dt:
		upper_cap = min(max_cap_dt, max(end_of_arrival_day, min_dt))
		cap_source = "arrival"
	elif arrival_dt is not None and arrival_dt < max_cap_dt:
		upper_cap, cap_source = arrival_dt, "arrival"
	else:
		upper_cap, cap_source = max_cap_dt, "max"

	default_dt = min(raw_default_dt, upper_cap)
	if requested in (None, ""):
		return default_dt

	fmt = lambda d: d.strftime("%Y-%m-%d %H:%M")  # noqa: E731
	try:
		req_dt = _parse_requested_datetime(requested, property)
	except Exception:
		frappe.throw(
			_("KMR-HOLD-001: Pick a hold end after {0} and no later than {1}.").format(
				fmt(min_dt), fmt(upper_cap)
			),
			title=_("Invalid hold expiry"),
		)

	if req_dt < min_dt:
		frappe.throw(
			_("KMR-HOLD-001: Pick a hold end after {0} and no later than {1}.").format(
				fmt(min_dt), fmt(upper_cap)
			),
			title=_("Invalid hold expiry"),
		)
	if req_dt > upper_cap:
		if cap_source == "max":
			frappe.throw(
				_("KMR-HOLD-005: A hold can last at most {0} hours. Confirm the booking instead.").format(
					MAX_HOLD_HOURS
				),
				title=_("Hold limit exceeded"),
			)
		frappe.throw(
			_("KMR-HOLD-001: Pick a hold end after {0} and no later than {1}.").format(
				fmt(min_dt), fmt(upper_cap)
			),
			title=_("Invalid hold expiry"),
		)
	return req_dt


def _security_deposit_held_amount(sd) -> float:
	"""Return net refundable security deposit balance (0 once refunded or withheld)."""
	if not sd:
		return 0.0
	collected = float(sd.get("collected_amount") or 0)
	withheld = float(sd.get("withheld_amount") or 0)
	refunded = float(sd.get("refunded_amount") or 0)
	has_bal = sd.get("balance") is not None
	bal = max(0.0, float(sd.get("balance") or 0)) if has_bal else None
	if withheld > 0 or refunded > 0:
		net = max(0.0, collected - withheld - refunded)
		held = min(bal, net) if bal is not None else net
	else:
		held = bal if bal is not None else max(0.0, collected)
	return round(max(0.0, held), 6)


def hold_money_held(res) -> tuple[bool, float]:
	"""Return (has_money, total_paid) when a hold carries net advance or security deposit."""
	import frappe

	advance = max(0.0, float(res.get("advance_paid") or 0))
	sd_held = 0.0
	if res.get("name") and frappe.db.exists("DocType", "Security Deposit"):
		sd = frappe.db.get_value(
			"Security Deposit",
			{"reservation": res.name},
			["balance", "collected_amount", "withheld_amount", "refunded_amount"],
			as_dict=True,
		)
		sd_held = _security_deposit_held_amount(sd)
	total = round(advance + sd_held, 6)
	return total > 0, total


def resolve_instant_status(
	*,
	advance_due: float,
	hold_minutes: int | None = None,
	property: str | None = None,
) -> tuple[str, object | None]:
	"""Instant-book initial status from payment terms.

	Pay-at-property (nothing due now) → Confirmed.
	Advance required → Pending Payment with hold expiry (property local time when configured).
	"""
	if float(advance_due or 0) <= 0:
		return "Confirmed", None
	return "Pending Payment", hold_expiry(hold_minutes, property=property)


def lock_sius_for_booking(property: str, room_type: str) -> list[str]:
	"""Row-lock Sellable Units for this room type's competition group (ADR-007).

	Lock order: whole_property SIUs first, then individual/composite, by name,
	to avoid deadlocks across concurrent hybrid bookings.
	"""
	import frappe

	if not frappe.db.exists("DocType", "Sellable Unit"):
		return []
	units = frappe.get_all(
		"Sellable Unit",
		filters={"property": property, "room_type": room_type, "is_active": 1},
		fields=["name", "unit_kind", "competition_group"],
	)
	if not units:
		return []
	groups = list({u.competition_group for u in units if u.competition_group})
	siblings = frappe.get_all(
		"Sellable Unit",
		filters={"competition_group": ("in", groups), "is_active": 1}
		if groups
		else {"name": ("in", [u.name for u in units])},
		fields=["name", "unit_kind"],
	)
	# whole_property before individual/composite; then name for stability
	kind_rank = {"whole_property": 0, "composite": 1, "individual": 2}
	ordered = sorted(
		siblings,
		key=lambda r: (kind_rank.get(r.unit_kind, 9), r.name),
	)
	locked = []
	for row in ordered:
		frappe.db.get_value("Sellable Unit", row.name, "name", for_update=True)
		locked.append(row.name)
	return locked


def find_by_idempotency(property: str, key: str) -> str | None:
	import frappe

	if not key or not frappe.db.has_column("Reservation", "idempotency_key"):
		return None
	return frappe.db.get_value(
		"Reservation",
		{"property": property, "idempotency_key": key},
		"name",
	)


# What expire_holds records on a lapsed hold: an allowed cancellation_reason
# option plus the specific cause in the note.
HOLD_EXPIRY_REASON = "Other"
HOLD_EXPIRY_NOTE = "Hold / payment window expired"


def _record_paid_hold_expiry_alert(doc, total_paid: float) -> bool:
	"""Record a KMR-HOLD-006 alert/trace when an expired hold carries money.

	Returns True if a new alert/action log was written, False when already alerted.
	"""
	import frappe
	from frappe import _

	from kamra.localization import money_text
	from kamra.savings import log_action

	amount_label = money_text(doc.property, total_paid)
	message = _(
		"KMR-HOLD-006: Hold expired with {0} paid. Confirm the booking or refund the payment before releasing. Nothing was changed."
	).format(amount_label)
	already_alerted = False
	if frappe.db.exists("DocType", "Guest Alert"):
		already_alerted = bool(
			frappe.db.exists(
				"Guest Alert",
				{
					"reservation": doc.name,
					"alert_code": "KMR-HOLD-006",
					"status": ("!=", "Resolved"),
				},
			)
		)
		if not already_alerted:
			frappe.get_doc({
				"doctype": "Guest Alert",
				"property": doc.property,
				"scope": "Reservation",
				"reservation": doc.name,
				"guest": doc.get("guest"),
				"trigger_area": "Reservation",
				"severity": "Warning",
				"alert_code": "KMR-HOLD-006",
				"display_mode": "Until Resolved",
				"status": "Active",
				"message": message,
			}).insert(ignore_permissions=True)
	if not already_alerted:
		log_action(
			"hold_expiry_skipped",
			"Reservation",
			doc.name,
			doc.property,
			rationale=message,
		)
		return True
	return False


_TX_ABORTING_DB_ERRNOS = frozenset({
	1020,  # ER_CHECKREAD (MariaDB 11.8+ innodb_snapshot_isolation conflict — aborts active tx)
	1205,  # ER_LOCK_WAIT_TIMEOUT
	1213,  # ER_LOCK_DEADLOCK
	1305,  # ER_SP_DOES_NOT_EXIST (savepoint lost after transaction abort)
})


def is_tx_aborting_db_error(exc: BaseException) -> bool:
	"""Return True when exc signals a DB-level transaction abort/deadlock that must propagate."""
	import frappe

	db = getattr(frappe, "db", None)
	is_deadlocked = getattr(db, "is_deadlocked", None)
	is_timedout = getattr(db, "is_timedout", None)
	seen: set[int] = set()
	cur: BaseException | None = exc
	while cur is not None and id(cur) not in seen:
		seen.add(id(cur))
		if type(cur).__name__ in ("QueryDeadlockError", "QueryTimeoutError"):
			return True
		if callable(is_deadlocked):
			try:
				if is_deadlocked(cur):
					return True
			except Exception:
				pass
		if callable(is_timedout):
			try:
				if is_timedout(cur):
					return True
			except Exception:
				pass
		args = getattr(cur, "args", ())
		if args and isinstance(args[0], int) and args[0] in _TX_ABORTING_DB_ERRNOS:
			return True
		msg = str(cur)
		if "1020" in msg and "Record has changed since last read" in msg:
			return True
		if "1213" in msg and "Deadlock" in msg:
			return True
		cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
	return False


def resolve_paid_hold_expiry_alerts(reservation: str | None, note: str | None = None) -> int:
	"""Resolve active KMR-HOLD-006 alerts for a reservation (logs non-aborting errors; propagates DB aborts/deadlocks)."""
	if not reservation:
		return 0
	import frappe
	from frappe.utils import now_datetime

	try:
		if not frappe.db.exists("DocType", "Guest Alert"):
			return 0
		names = frappe.get_all(
			"Guest Alert",
			filters={
				"reservation": reservation,
				"alert_code": "KMR-HOLD-006",
				"status": ("!=", "Resolved"),
			},
			pluck="name",
			limit_page_length=0,
		)
		if not names:
			return 0
		now = now_datetime()
		user = getattr(getattr(frappe, "session", None), "user", None) or "Administrator"
		clean_note = (note or "").strip()[:500]
		resolved = 0
		for name in names:
			try:
				doc = frappe.get_doc("Guest Alert", name)
				doc.status = "Resolved"
				doc.resolved_by = user
				doc.resolved_at = now
				if clean_note:
					doc.resolution_note = clean_note
				doc.save(ignore_permissions=True)
				resolved += 1
			except Exception as exc:
				if is_tx_aborting_db_error(exc):
					raise
				frappe.log_error(
					title=f"Failed to resolve KMR-HOLD-006 alert {name}",
					reference_doctype="Reservation",
					reference_name=reservation,
					defer_insert=True,
				)
		return resolved
	except Exception as exc:
		if is_tx_aborting_db_error(exc):
			raise
		frappe.log_error(
			title=f"Failed to query KMR-HOLD-006 alerts for {reservation}",
			reference_doctype="Reservation",
			reference_name=reservation,
			defer_insert=True,
		)
		return 0


def resolve_paid_hold_expiry_alerts_if_unfunded(reservation: str | None, note: str | None = None) -> int:
	"""Resolve active KMR-HOLD-006 alerts once a hold carries 0 net money (or is no longer open)."""
	if not reservation:
		return 0
	import frappe

	try:
		if not frappe.db.exists("DocType", "Guest Alert"):
			return 0
		if not frappe.db.exists(
			"Guest Alert",
			{"reservation": reservation, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")},
		):
			return 0
		res = frappe.db.get_value(
			"Reservation",
			reservation,
			["name", "status", "advance_paid"],
			as_dict=True,
		)
		if not res or res.get("status") not in ("Held", "Pending Payment"):
			return resolve_paid_hold_expiry_alerts(reservation, note=note)
		has_money, _total = hold_money_held(res)
		if has_money:
			return 0
		return resolve_paid_hold_expiry_alerts(reservation, note=note)
	except Exception as exc:
		if is_tx_aborting_db_error(exc):
			raise
		frappe.log_error(
			title=f"Failed to check KMR-HOLD-006 refund cleanup for {reservation}",
			reference_doctype="Reservation",
			reference_name=reservation,
			defer_insert=True,
		)
		return 0


def _alerted_money_held_reservations() -> set[str]:
	"""Open Held/Pending Payment reservations carrying an active KMR-HOLD-006 alert AND still holding money.

	Excluded from candidate selection so permanently stuck paid holds cannot starve
	the limit=200 batch; restricted to open holds so confirmed/cancelled stays never
	bloat the NOT IN list, and if a hold's advance/deposit is later refunded to 0 it
	drops out of this set and becomes eligible for expiry again.
	"""
	import frappe

	if not frappe.db.exists("DocType", "Guest Alert"):
		return set()
	alerted = list(
		dict.fromkeys(
			n
			for n in frappe.get_all(
				"Guest Alert",
				filters={"alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")},
				pluck="reservation",
				limit_page_length=0,
			)
			if n
		)
	)
	if not alerted:
		return set()
	open_holds = frappe.get_all(
		"Reservation",
		filters={"name": ("in", alerted), "status": ("in", ["Held", "Pending Payment"])},
		fields=["name", "advance_paid"],
		limit_page_length=0,
	)
	if not open_holds:
		return set()
	open_names = [row["name"] for row in open_holds if row.get("name")]
	adv_paid = {row["name"] for row in open_holds if float(row.get("advance_paid") or 0) > 0}
	sd_paid: set[str] = set()
	if open_names and frappe.db.exists("DocType", "Security Deposit"):
		for sd in frappe.get_all(
			"Security Deposit",
			filters={"reservation": ("in", open_names)},
			fields=["reservation", "balance", "collected_amount", "withheld_amount", "refunded_amount"],
			limit_page_length=0,
		):
			if _security_deposit_held_amount(sd) > 0 and sd.get("reservation"):
				sd_paid.add(sd["reservation"])
	return adv_paid | sd_paid


def _select_expired_hold_candidates(site_now, *, limit: int = 200) -> list[str]:
	"""Select up to `limit` expired holds deterministically without starvation.

	Unpaid holds (advance_paid <= 0) are selected before unalerted paid holds,
	both ordered by hold_expires_on ASC, name ASC. Already-alerted holds that
	still carry money are excluded so they never crowd out the batch. Properties
	with a configured timezone use their own property-local clock cutoff.
	"""
	import frappe
	from frappe.utils import get_datetime

	skip_names = sorted(_alerted_money_held_reservations())

	tz_props = frappe.get_all(
		"Property",
		filters={"timezone": ("is", "set")},
		fields=["name", "timezone"],
		limit_page_length=0,
	)
	tz_cutoffs = {p["name"]: hold_now(p["name"]) for p in tz_props if (p.get("timezone") or "").strip()}

	def _query_bucket(extra_filters: dict, cap: int) -> list[str]:
		if cap <= 0:
			return []
		base_filters: dict = {
			"status": ("in", ["Held", "Pending Payment"]),
			**extra_filters,
		}
		if skip_names:
			base_filters["name"] = ("not in", skip_names)

		if not tz_cutoffs:
			return frappe.get_all(
				"Reservation",
				filters={**base_filters, "hold_expires_on": ("<", site_now)},
				pluck="name",
				order_by="hold_expires_on asc, name asc",
				limit=cap,
			)

		# Mix of timezone-configured properties and default-clock properties:
		# query each cutoff accurately so a far-ahead timezone never misses expiries
		# and a behind-UTC timezone never crowds out the batch with live holds.
		collected: list[tuple[object, str]] = []
		tz_names = sorted(tz_cutoffs)
		for prop_name, prop_cutoff in tz_cutoffs.items():
			for row in frappe.get_all(
				"Reservation",
				filters={**base_filters, "property": prop_name, "hold_expires_on": ("<", prop_cutoff)},
				fields=["name", "hold_expires_on"],
				order_by="hold_expires_on asc, name asc",
				limit=cap,
			):
				collected.append((get_datetime(row["hold_expires_on"]), row["name"]))
		for row in frappe.get_all(
			"Reservation",
			filters={**base_filters, "property": ("not in", tz_names), "hold_expires_on": ("<", site_now)},
			fields=["name", "hold_expires_on"],
			order_by="hold_expires_on asc, name asc",
			limit=cap,
		):
			collected.append((get_datetime(row["hold_expires_on"]), row["name"]))
		collected.sort(key=lambda pair: (pair[0], pair[1]))
		return [name for _, name in collected[:cap]]

	unpaid = _query_bucket({"advance_paid": ("<=", 0)}, limit)
	if len(unpaid) >= limit:
		return unpaid[:limit]
	paid = _query_bucket({"advance_paid": (">", 0)}, limit - len(unpaid))
	seen = set(unpaid)
	return unpaid + [name for name in paid if name not in seen]


def expire_holds() -> dict:
	"""Release Held / Pending Payment reservations past hold_expires_on.

	Uses one transaction per hold (commit per row, full rollback on failure)
	rather than a savepoint per row: under MariaDB 11.8's default snapshot
	isolation, ER_CHECKREAD (1020) rolls back the entire transaction and
	destroys any savepoint, which would silently undo earlier releases in the
	batch. Each candidate is re-read FOR UPDATE inside current_locking_read()
	so concurrent confirm/extend/payment transitions are never overwritten.
	"""
	import frappe
	from frappe.utils import get_datetime, now_datetime

	from kamra.folio import current_locking_read

	if not frappe.db.has_column("Reservation", "hold_expires_on"):
		return {"expired": 0}
	site_now = get_datetime(now_datetime())
	rows = _select_expired_hold_candidates(site_now, limit=200)
	# Close the read-only candidate-selection snapshot before locking individual
	# rows so each hold begins in a fresh transaction (MariaDB 11.8 safety).
	frappe.db.rollback()
	if not rows:
		return {"expired": 0}
	expired = 0
	for name in rows:
		try:
			with current_locking_read():
				doc = frappe.get_doc("Reservation", name, for_update=True)
			# Re-check under the row lock in case another transaction confirmed,
			# extended, or cancelled this hold after candidate selection.
			res_now = hold_now(doc.property)
			if (
				doc.status not in ("Held", "Pending Payment")
				or not doc.get("hold_expires_on")
				or get_datetime(doc.hold_expires_on) >= res_now
			):
				frappe.db.rollback()
				continue
			has_money, total_paid = hold_money_held(doc)
			if has_money:
				if _record_paid_hold_expiry_alert(doc, total_paid):
					frappe.db.commit()  # nosemgrep: frappe-manual-commit -- per-hold transaction under MariaDB 11.8 snapshot isolation
				else:
					frappe.db.rollback()
				continue
			frappe.flags.kamra_status_transition = True
			frappe.flags.kamra_cancelling = True
			doc.status = "Cancelled"
			# cancellation_reason is a fixed list (reports group by it); the
			# specific cause goes in the free-text note
			doc.cancellation_reason = HOLD_EXPIRY_REASON
			doc.cancellation_note = HOLD_EXPIRY_NOTE
			doc.cancelled_on = get_datetime(now_datetime())
			doc.hold_expires_on = None
			doc.save(ignore_permissions=True)
			resolve_paid_hold_expiry_alerts(doc.name, note="Hold expired and released")
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- per-hold transaction under MariaDB 11.8 snapshot isolation; savepoints cannot recover ER_CHECKREAD (1020)
			expired += 1
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title=f"Hold expiry failed for {name}",
				reference_doctype="Reservation",
				reference_name=name,
			)
		finally:
			frappe.flags.kamra_status_transition = False
			frappe.flags.kamra_cancelling = False
	return {"expired": expired}
