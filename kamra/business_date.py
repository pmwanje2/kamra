"""Front-office business date.

Opera advances the business date only after night audit, so a 01:00 charge
still posts to yesterday until the audit rolls the day. Every money and
revenue posting should use get_business_date(property), not nowdate().

Past dates (before the open business date) need an explicit backdate
permission — Finance / Hotel Admin / System Manager — or
frappe.flags.allow_past_transaction for night audit, go-live, and seeds."""

from __future__ import annotations

from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import add_days, getdate, nowdate

# Who may post / save a transaction dated before the open business date.
BACKDATE_ROLES = (
	"Finance",
	"Hotel Admin",
	"System Manager",
	"Administrator",
)


def get_business_date(property: str) -> str:
	"""Current business date for a property; falls back to calendar today."""
	if not property:
		return nowdate()
	bd = frappe.db.get_value("Property", property, "business_date")
	return str(bd) if bd else nowdate()


def effective_walk_in_check_in(property: str) -> str:
	"""Resolve arrival under the property lock so EOD cannot roll during booking."""
	from kamra.no_show import property_now

	open_day = frappe.db.get_value("Property", property, "business_date", for_update=True)
	now = property_now(property)
	today = now.date()
	if open_day and now.hour < 6 and getdate(open_day) == today - timedelta(days=1):
		return str(open_day)
	return str(today)


def night_charge_dates(property: str, stay_date) -> dict:
	"""Identify the service night and cap its posting at the open business date."""
	night = getdate(stay_date)
	return {"stay_date": str(night), "posting_date": str(min(night, getdate(get_business_date(property))))}


def ensure_business_date(property: str) -> str:
	"""Seed business_date if blank, then return it."""
	bd = frappe.db.get_value("Property", property, "business_date")
	if not bd:
		bd = nowdate()
		frappe.db.set_value("Property", property, "business_date", bd,
		                    update_modified=False)
	return str(bd)


def advance_business_date(property: str, from_date: str | None = None) -> str:
	"""Roll the business date forward by one day after a successful night audit."""
	current = from_date or get_business_date(property)
	nxt = add_days(current, 1)
	# At close, give live-only maintenance a dated record before the board rolls.
	# A room already covered by a dated block needs no additional record.
	frappe.db.sql("""
		INSERT INTO `tabRoom Block`
			(name, creation, modified, owner, modified_by, docstatus, idx,
			 property, room, reason, block_status, from_date, to_date)
		SELECT SHA2(CONCAT('audit-ooo:', r.name, ':', %(day)s), 256), NOW(), NOW(),
		       %(user)s, %(user)s, 0, 0, r.property, r.name, 'Maintenance', 'Active', %(day)s, %(next)s
		FROM `tabRoom` r WHERE r.property=%(p)s AND r.housekeeping_status='Out of Order'
		  AND NOT EXISTS (SELECT 1 FROM `tabRoom Block` b WHERE b.property=r.property AND b.room=r.name
		      AND b.reason='Maintenance' AND b.block_status='Active' AND b.from_date<=%(day)s AND b.to_date>%(day)s)
		ON DUPLICATE KEY UPDATE name=VALUES(name)""",
		{"day": current, "next": nxt, "p": property, "user": frappe.session.user})
	frappe.db.set_value("Property", property, "business_date", nxt,
	                    update_modified=False)
	from kamra.folio import provision_allowances
	for name in frappe.get_all("Reservation", filters={
		"property": property, "status": "Checked In", "check_in_date": ("<=", nxt), "check_out_date": (">", nxt),
	}, pluck="name", order_by="name"):
		provision_allowances(frappe.get_doc("Reservation", name, for_update=True), nxt)
	payload = {"property": property, "closed_date": str(current), "business_date": str(nxt)}
	for path in frappe.get_hooks("kamra_after_business_date_roll") or []:
		savepoint = f"kamra_bd_roll_{frappe.generate_hash(length=8)}"
		frappe.db.savepoint(savepoint)
		message_count = len(frappe.local.message_log)
		frappe.db._disable_transaction_control += 1
		try:
			frappe.get_attr(path)(**payload)
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			del frappe.local.message_log[message_count:]
			frappe.log_error(title=f"Business date roll hook failed: {path}")
		finally:
			frappe.db._disable_transaction_control -= 1

	def publish_if_rolled():
		# A failed audit can roll back to its savepoint, then commit its failure log.
		persisted_date = frappe.db.get_value("Property", property, "business_date")
		if str(persisted_date) == payload["business_date"]:
			frappe.publish_realtime(  # nosemgrep: frappe-realtime-pick-room -- property business-date rollover broadcast (property ID and business dates only, no guest PII) consumed by POS and PMS terminals
				"kamra_business_date_rolled", payload
			)

	frappe.db.after_commit.add(publish_if_rolled)
	from kamra.housekeeping import retire_turndown_tasks
	retire_turndown_tasks(property, before=nxt)
	return str(nxt)


def can_backdate(user: str | None = None) -> bool:
	"""True when this user (or a system flag) may use a past business date."""
	if frappe.flags.get("allow_past_transaction"):
		return True
	roles = set(frappe.get_roles(user or frappe.session.user))
	return bool(roles & set(BACKDATE_ROLES))


def assert_transaction_date(
	property: str,
	date: str | None = None,
	*,
	label: str | None = None,
) -> str:
	"""Resolve a transaction date; refuse past business dates without permission.

	Returns the date to use (caller date, or the open business date when omitted).
	"""
	bd = get_business_date(property)
	resolved = str(getdate(date)) if date else bd
	if getdate(resolved) < getdate(bd) and not can_backdate():
		frappe.throw(
			_("{0} {1} is before the business date ({2}). "
			  "Only Finance or Hotel Admin can use a past date.")
			.format(_(label or "Date"), resolved, bd),
			title=_("Past date not allowed"),
		)
	return resolved


MAX_REPORT_DAYS = 92


def report_range_end(start, end=None) -> str:
	"""The last day of a report's date range: `end`, or `start` for a
	one-day report. Refuses a backwards or longer-than-92-day range."""
	from frappe.utils import date_diff

	end = str(end or start)
	span = date_diff(end, start)
	if span < 0:
		frappe.throw("The end date is before the start date.")
	if span >= MAX_REPORT_DAYS:
		frappe.throw(f"Pick a range of {MAX_REPORT_DAYS} days or less.")
	return end
