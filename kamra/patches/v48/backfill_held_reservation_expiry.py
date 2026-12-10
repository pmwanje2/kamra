# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""OD-3 migration patch: give legacy NULL-expiry Held stays a finite hold window.

Never auto-cancels any reservation. Idempotent: rows that already carry
hold_expires_on are left untouched.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_to_date

from kamra.reservation_state import DEFAULT_HOLD_MINUTES, MAX_HOLD_MINUTES, MIN_HOLD_MINUTES, hold_now


def execute():
	if not frappe.db.has_column("Reservation", "hold_expires_on"):
		return
	prop_minutes: dict[str, int] = {}
	prop_now_cache: dict[str, object] = {}
	last_name = ""
	while rows := frappe.get_all(
		"Reservation",
		filters={
			"status": "Held",
			"hold_expires_on": ("is", "not set"),
			"name": (">", last_name),
		},
		fields=["name", "property"],
		order_by="name",
		limit_page_length=200,
	):
		for row in rows:
			prop = row.get("property") or ""
			if prop not in prop_minutes:
				raw = frappe.db.get_value("Property", prop, "hold_minutes") if prop else None
				mins = int(raw or DEFAULT_HOLD_MINUTES)
				prop_minutes[prop] = max(MIN_HOLD_MINUTES, min(MAX_HOLD_MINUTES, mins))
				prop_now_cache[prop] = hold_now(prop or None)
			expiry = add_to_date(prop_now_cache[prop], minutes=prop_minutes[prop])
			frappe.db.set_value(
				"Reservation",
				row["name"],
				"hold_expires_on",
				expiry,
				update_modified=False,
			)
		last_name = rows[-1]["name"]
