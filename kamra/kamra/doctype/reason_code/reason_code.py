# Copyright (c) 2026, Kamra and contributors
# For license information, please see license.txt

from html import escape

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


def require_governance_role():
	if frappe.flags.in_install or frappe.flags.in_migrate or frappe.session.user == "Administrator":
		return
	if not {"Hotel Admin", "Finance", "System Manager"}.intersection(frappe.get_roles()):
		frappe.throw(_("You do not have permission to maintain Reason Codes."), frappe.PermissionError)


class ReasonCode(Document):
	def validate(self):
		from kamra.ledger import _REASON_SEED

		if self.is_new() and self.flags.kamra_seeding is _REASON_SEED:
			return
		require_governance_role()

	def on_trash(self):
		require_governance_role()
		# Frappe deletes timeline comments directly when it deletes their parent.
		if frappe.db.exists("Comment", {"reference_doctype": self.doctype,
		                                "reference_name": self.name, "comment_type": "Info"}):
			frappe.throw(_("Disable this Reason Code to preserve its audit history."))

	def on_update(self):
		before = self.get_doc_before_save()
		if not before:
			return
		for field in ("requires_supervisor", "disabled"):
			old, new = cint(before.get(field)), cint(self.get(field))
			if old != new:
				self.add_comment("Info", _("{0} changed {1}: {2} → {3}").format(
					escape(frappe.session.user), field, old, new,
				))


def protect_audit_comment(doc, method):
	previous = doc if method == "on_trash" else doc.get_doc_before_save()
	if previous and previous.reference_doctype == "Reason Code" and previous.comment_type == "Info":
		frappe.throw(_("Reason Code audit comments are read-only."), frappe.PermissionError)
