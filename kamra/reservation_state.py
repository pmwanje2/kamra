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


def hold_expiry(minutes: int | None = None):
	from frappe.utils import add_to_date, now_datetime

	mins = int(minutes or DEFAULT_HOLD_MINUTES)
	if mins < MIN_HOLD_MINUTES:
		mins = MIN_HOLD_MINUTES
	return add_to_date(now_datetime(), minutes=mins)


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


def _parse_requested_datetime(requested):
	import datetime as dt

	from frappe.utils import get_datetime

	if isinstance(requested, dt.datetime):
		return requested
	raw = str(requested).strip()
	if "T" in raw:
		raw = raw.replace("T", " ")
	if raw.endswith("Z"):
		raw = raw[:-1]
	if len(raw) == 16:
		raw += ":00"
	return get_datetime(raw)


def desk_hold_expiry(property: str | None, requested=None, *, check_in_date=None):
	"""Compute and validate a desk Held booking's expiry datetime.

	Default is now + Property.hold_minutes (fallback DEFAULT_HOLD_MINUTES).
	Explicit overrides must lie in [now + 5 min, min(now + 10080 min, arrival_dt)],
	where arrival_dt = check_in_date + Property.checkin_time (or the default window
	for a same-day late hold whose arrival_dt <= now).
	"""
	import datetime as dt

	import frappe
	from frappe import _
	from frappe.utils import add_to_date, get_datetime, getdate, now_datetime

	now = get_datetime(now_datetime())
	prop = (
		frappe.db.get_value("Property", property, ["hold_minutes", "checkin_time"], as_dict=True) or {}
		if property
		else {}
	)
	default_mins = int(prop.get("hold_minutes") or DEFAULT_HOLD_MINUTES)
	default_mins = max(MIN_HOLD_MINUTES, min(MAX_HOLD_MINUTES, default_mins))
	default_dt = get_datetime(add_to_date(now, minutes=default_mins))

	if requested in (None, ""):
		return default_dt

	min_dt = get_datetime(add_to_date(now, minutes=MIN_HOLD_MINUTES))
	max_cap_dt = get_datetime(add_to_date(now, minutes=MAX_HOLD_MINUTES))

	arrival_dt = None
	if check_in_date:
		ci = getdate(check_in_date)
		h, m, s = _parse_time_hms(prop.get("checkin_time"))
		arrival_dt = dt.datetime(ci.year, ci.month, ci.day, h, m, s)

	if arrival_dt is not None and arrival_dt <= now:
		upper_cap, cap_source = default_dt, "default"
	elif arrival_dt is not None and arrival_dt < max_cap_dt:
		upper_cap, cap_source = arrival_dt, "arrival"
	else:
		upper_cap, cap_source = max_cap_dt, "max"

	fmt = lambda d: d.strftime("%Y-%m-%d %H:%M")  # noqa: E731
	try:
		req_dt = _parse_requested_datetime(requested)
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


def hold_money_held(res) -> tuple[bool, float]:
	"""Return (has_money, total_paid) when a hold carries advance or security deposit."""
	import frappe

	advance = float(res.get("advance_paid") or 0)
	sd_collected = 0.0
	if res.get("name") and frappe.db.exists("DocType", "Security Deposit"):
		sd_collected = float(
			frappe.db.get_value(
				"Security Deposit",
				{"reservation": res.name},
				"collected_amount",
			)
			or 0
		)
	total = advance + sd_collected
	return total > 0, total


def resolve_instant_status(
	*,
	advance_due: float,
	hold_minutes: int | None = None,
) -> tuple[str, object | None]:
	"""Instant-book initial status from payment terms.

	Pay-at-property (nothing due now) → Confirmed.
	Advance required → Pending Payment with hold expiry.
	"""
	if float(advance_due or 0) <= 0:
		return "Confirmed", None
	return "Pending Payment", hold_expiry(hold_minutes)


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


def _record_paid_hold_expiry_alert(doc, total_paid: float) -> None:
	"""Record a KMR-HOLD-006 alert/trace when an expired hold carries money."""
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
	now = get_datetime(now_datetime())
	rows = frappe.get_all(
		"Reservation",
		filters={
			"status": ("in", ["Held", "Pending Payment"]),
			"hold_expires_on": ("<", now),
		},
		pluck="name",
		limit=200,
	)
	expired = 0
	for name in rows:
		try:
			with current_locking_read():
				doc = frappe.get_doc("Reservation", name, for_update=True)
			# Re-check under the row lock in case another transaction confirmed,
			# extended, or cancelled this hold after candidate selection.
			if (
				doc.status not in ("Held", "Pending Payment")
				or not doc.get("hold_expires_on")
				or get_datetime(doc.hold_expires_on) >= now
			):
				continue
			has_money, total_paid = hold_money_held(doc)
			if has_money:
				_record_paid_hold_expiry_alert(doc, total_paid)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit -- per-hold transaction under MariaDB 11.8 snapshot isolation
				continue
			frappe.flags.kamra_status_transition = True
			frappe.flags.kamra_cancelling = True
			doc.status = "Cancelled"
			# cancellation_reason is a fixed list (reports group by it); the
			# specific cause goes in the free-text note
			doc.cancellation_reason = HOLD_EXPIRY_REASON
			doc.cancellation_note = HOLD_EXPIRY_NOTE
			doc.cancelled_on = now
			doc.hold_expires_on = None
			doc.save(ignore_permissions=True)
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
