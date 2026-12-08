"""Access to the raw financial snapshot behind the End of Day endpoints."""

from contextlib import contextmanager
from contextvars import ContextVar

import frappe

READ_ONLY_ROLES = ("Revenue Manager", "Owner Approver", "Accounts Manager", "Accounts User")
_editing = ContextVar("audit_run_being_edited", default=None)


def desk_only(user=None):
	from kamra.dashboards import FIGURE_ROLES

	roles = set(frappe.get_roles(user))
	return "Front Desk" in roles and roles.isdisjoint(FIGURE_ROLES)


def query_conditions(user=None, doctype=None):
	if not desk_only(user):
		return ""
	# Frappe normally combines row filters with an OR for shared documents.
	# A share must not grant access to this financial snapshot.
	from frappe.share import get_shared

	if get_shared("Night Audit Run", user):
		raise frappe.PermissionError
	return "1=0"


def has_permission(doc, ptype=None, user=None, debug=False):
	return not desk_only(user)


def check_load(name):
	if _editing.get() != (frappe.session.user, name) and desk_only():
		raise frappe.PermissionError


@contextmanager
def _operation(name):
	# A validated EOD operation needs this specific document, including the
	# framework's internal before-save read. Public document/list permissions
	# still apply independently.
	token = _editing.set((frappe.session.user, name))
	try:
		yield
	finally:
		_editing.reset(token)


def load_for_operation(name):
	with _operation(name):
		return frappe.get_doc("Night Audit Run", name)


def save_for_operation(run):
	with _operation(run.name):
		run.save(ignore_permissions=True)
