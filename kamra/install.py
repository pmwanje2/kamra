import frappe

AGENT_EMAIL = "agent@kamra.local"
AGENT_ROLE = "Kamra Agent"


# business roles a hotel assigns to staff that no doctype perm creates
STAFF_ROLES = ("Housekeeping Supervisor", "Night Auditor", "F&B Manager",
               # service account of a third-party POS (kamra.pos_interface)
               "POS Integrator")


def after_install():
	from kamra.setup_guard import close_frappe_setup_wizard
	close_frappe_setup_wizard()
	set_site_home_and_favicon()
	ensure_agent_identity()
	ensure_staff_roles()
	ensure_mcp_roles()
	ensure_user_fields()
	ensure_refund_destination_field()
	ensure_code_masters()
	ensure_folio_window_index()


def after_migrate():
	# Frappe's wizard stays shut on sites made before this existed too
	from kamra.setup_guard import close_frappe_setup_wizard
	close_frappe_setup_wizard()
	# heals sites that were installed before the agent identity existed here
	ensure_agent_identity()
	ensure_staff_roles()
	ensure_mcp_roles()
	ensure_user_fields()
	ensure_refund_destination_field()
	ensure_code_masters()
	ensure_folio_window_index()


def ensure_folio_window_index():
	# Match open_folio's filters and mixed sort directions so locking reads
	# stop at the first window of the requested reservation.
	if frappe.db.db_type == "mariadb":
		frappe.db.add_index("Folio", ["reservation", "folio_type", "window_no", "status DESC", "creation DESC"],
		                    index_name="idx_folio_reservation_window")


def ensure_code_masters():
	"""Seed the Market / Origin / Cancellation Reason / Payment Method /
	Meal Plan Code / Payer Type / Check-in Request masters and default
	Transaction Codes (missing rows only; a hotel's edits are kept)."""
	from kamra.ledger import ensure_default_reason_codes, ensure_default_transaction_codes
	from kamra.masters import ensure_masters
	ensure_masters()
	ensure_default_reason_codes()
	ensure_default_transaction_codes()


def ensure_refund_destination_field():
	if frappe.db.exists("DocType", "Payment Entry"):
		from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

		create_custom_fields({"Payment Entry": [{
			"fieldname": "kamra_refund_destination", "label": "Requested refund tender", "fieldtype": "Data",
			"read_only": 1, "set_only_once": 1, "no_copy": 1, "permlevel": 1,
		}]}, update=True)

		ensure_legacy_refund_withdrawal()


def ensure_legacy_refund_withdrawal():
	"""Give owners of pre-destination requests a native, audited withdrawal edge."""
	from kamra.refunds import ACTIVE_STATES, LEGACY_WITHDRAW

	meta = frappe.get_meta("Payment Entry")
	links = ("kamra_ref", "kamra_correction_key", "kamra_correction_row", "kamra_correction_lane", "workflow_state")
	if not all(meta.has_field(field) for field in links):
		return
	if not frappe.db.exists("Payment Entry", {
		"docstatus": 0, "payment_type": "Pay", "party_type": "Customer", "kamra_ref": ["is", "set"],
		"kamra_correction_key": ["is", "set"], "kamra_correction_row": ["is", "set"],
		"kamra_correction_lane": ["in", ["desk", "treasury"]], "workflow_state": ["in", ACTIVE_STATES],
		"kamra_refund_destination": ["is", "not set"],
	}):
		return
	name = frappe.db.get_value("Workflow", {"document_type": "Payment Entry", "is_active": 1})
	if not name:
		return
	wf = frappe.get_doc("Workflow", name)
	draft_states = {s.state for s in wf.states if str(s.doc_status) == "0"}
	if wf.workflow_state_field != "workflow_state" or not {"Refund Approved", "Rejected"} <= draft_states:
		return
	actions = {t.action for t in wf.transitions if t.state == "Refund Approved"}
	if "Pay Out Refund" not in actions or LEGACY_WITHDRAW in actions:
		return
	if not frappe.db.exists("Workflow Action Master", LEGACY_WITHDRAW):
		frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": LEGACY_WITHDRAW}).insert()
	wf.append("transitions", {
		"state": "Refund Approved", "action": LEGACY_WITHDRAW, "next_state": "Rejected",
		"allowed": "Desk User", "allow_self_approval": 1,
		"condition": "doc.owner == frappe.session.user and doc.docstatus == 0 and doc.payment_type == 'Pay' "
		             "and doc.party_type == 'Customer' and doc.kamra_ref and doc.kamra_correction_key "
		             "and doc.kamra_correction_row and doc.kamra_correction_lane in ('desk', 'treasury') "
		             "and not doc.kamra_refund_destination",
	})
	wf.save()


def ensure_user_fields():
	"""A job title on the staff member's User (Frappe has none), set by a
	Hotel Admin in Staff & access and printed on allowance vouchers. Level 1
	(System Manager only in the desk) so nobody retitles themselves from
	their own profile."""
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
	create_custom_fields({"User": [{
		"fieldname": "kamra_job_title", "label": "Job Title", "fieldtype": "Data",
		"insert_after": "last_name", "permlevel": 1,
	}]}, update=True)


def ensure_mcp_roles():
	from kamra.mcp_access import ensure_roles

	ensure_roles()


def ensure_staff_roles():
	"""Create Kamra staff roles and install grants for roles present on this site."""
	for role in STAFF_ROLES:
		if not frappe.db.exists("Role", role):
			frappe.get_doc({
				"doctype": "Role", "role_name": role, "desk_access": 0,
			}).insert(ignore_permissions=True)
	_mirror_custom_perms("Housekeeping", "Housekeeping Supervisor")
	ensure_audit_accounts_reads()


def ensure_audit_accounts_reads():
	"""Grant optional accounts roles read access in the active permission matrix."""
	roles = frappe.get_all("Role", filters={"name": ("in", ("Accounts Manager", "Accounts User"))}, pluck="name")
	if not roles:
		return
	doctype = "Night Audit Run"
	meta = frappe.get_doc("DocType", doctype)
	existing = {p.role for p in meta.permissions if not p.permlevel}
	missing = set(roles) - existing
	for role in sorted(missing):
		meta.append("permissions", {"role": role, "read": 1}).db_insert()
	custom = frappe.get_all("Custom DocPerm", filters={"parent": doctype}, fields=["role", "permlevel", "read"])
	custom_missing = set(roles) - {p.role for p in custom if p.permlevel == 0 and p.read} if custom else set()
	for role in sorted(custom_missing):
		frappe.get_doc({"doctype": "Custom DocPerm", "parent": doctype, "parenttype": "DocType",
		                "parentfield": "permissions", "role": role, "permlevel": 0, "read": 1}).db_insert()
	if missing or custom_missing:
		frappe.clear_cache(doctype=doctype)


def _mirror_custom_perms(from_role: str, to_role: str):
	"""Where a site already carries Custom DocPerms for a doctype, those
	replace the standard perms from the JSON - so a role added to the JSON
	stays locked out there. Give the new role the same custom grants the
	role it extends has, once; an admin's later edits are left alone."""
	flags = ("read", "write", "create", "delete", "submit", "cancel",
	         "amend", "report", "export", "print", "email", "share",
	         "if_owner", "permlevel")
	for cp in frappe.get_all("Custom DocPerm", filters={"role": from_role},
	                         fields=["parent", *flags]):
		if frappe.db.exists("Custom DocPerm", {"parent": cp.parent,
		                                       "role": to_role,
		                                       "permlevel": cp.permlevel}):
			continue
		frappe.get_doc({"doctype": "Custom DocPerm", "parent": cp.parent,
		                "parenttype": "DocType", "parentfield": "permissions",
		                "role": to_role,
		                **{f: cp.get(f) for f in flags}}).insert(
			ignore_permissions=True)
		frappe.clear_cache(doctype=cp.parent)


def ensure_agent_identity():
	"""The governed writer for guest bookings, OTA webhooks and automations.

	Only the Role and the User - never a DocPerm. Kamra Agent's grants ship
	in the doctype JSON as standard perms. seed_rbac_v2.ensure_agent_user()
	writes custom DocPerms, and in Frappe ANY custom perm on a doctype
	replaces ALL its standard perms, so running that at install silently
	revoked every other role's access to Property. No API key either: the
	MCP server and the seed scripts mint their own when they need one.
	"""
	if not frappe.db.exists("Role", AGENT_ROLE):
		frappe.get_doc({
			"doctype": "Role", "role_name": AGENT_ROLE, "desk_access": 0,
		}).insert(ignore_permissions=True)

	if not frappe.db.exists("User", AGENT_EMAIL):
		user = frappe.get_doc({
			"doctype": "User",
			"email": AGENT_EMAIL,
			"first_name": "Kamra",
			"last_name": "Agent",
			"enabled": 1,
			"user_type": "System User",
			"send_welcome_email": 0,
			"roles": [{"role": AGENT_ROLE}],
		})
		user.flags.no_welcome_mail = True
		user.insert(ignore_permissions=True)
	else:
		user = frappe.get_doc("User", AGENT_EMAIL)
		dirty = False
		if not user.enabled:
			user.enabled = 1
			dirty = True
		if AGENT_ROLE not in {r.role for r in user.roles}:
			user.append("roles", {"role": AGENT_ROLE})
			dirty = True
		if dirty:
			user.save(ignore_permissions=True)


def set_site_home_and_favicon():
	"""A fresh site shows Frappe's favicon and Desk until Website Settings
	carries ours. Point home at /kamra (WordPress-style: product, not Desk).
	Never overrides a hotelier's custom favicon or home page."""
	ws = frappe.get_doc("Website Settings")
	changed = False
	if not ws.favicon:
		ws.favicon = "/assets/kamra/kamra-mark.svg"
		changed = True
	if (ws.home_page or "").strip() in ("", "login", "me", "index"):
		ws.home_page = "kamra"
		changed = True
	if changed:
		ws.flags.ignore_mandatory = True
		ws.save(ignore_permissions=True)


# Back-compat for patches that import the old name.
set_site_favicon = set_site_home_and_favicon
