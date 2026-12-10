"""Move pre-upgrade GL hold evidence out of the shared activity fields."""

import frappe


def execute():
	last_name = ""
	while rows := frappe.get_all(
		"Agent Action Log",
		filters={"action_type": "night_audit_held", "private_hold_detail": ("is", "not set"),
		         "name": (">", last_name)},
		fields=["name", "rationale", "before_snapshot", "after_snapshot"],
		order_by="name", limit_page_length=200,
	):
		for row in rows:
			# Minimal fallback writes have no snapshot to identify the blocking check.
			if row.after_snapshot and not any(tag in row.after_snapshot for tag in ('"gl_control_tieout"', '"remedy"')):
				continue
			archive = {key: row.get(key) for key in ("rationale", "before_snapshot", "after_snapshot")}
			frappe.db.set_value("Agent Action Log", row.name, {
				"private_hold_detail": frappe.as_json(archive),
				"rationale": "The scheduled audit held the date. Clear the blockers and run End of Day, then print the pack.",
				"before_snapshot": None,
				"after_snapshot": None,
			}, update_modified=False)
		last_name = rows[-1].name
