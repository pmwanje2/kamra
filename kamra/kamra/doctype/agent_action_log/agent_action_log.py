# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

IMMUTABLE_ACTIONS = frozenset({"approval_waived_by_policy", "fixed_rate_set", "refund.workflow_decision"})


class AgentActionLog(Document):
	def _immutable(self):
		return self.action_type in IMMUTABLE_ACTIONS or bool(self.get("rate_request_key"))

	def validate(self):
		if self.is_new():
			if self._immutable() and not self.flags.ignore_permissions:
				frappe.throw(_("Approval records must be created by the approval workflow."), frappe.PermissionError)
			return
		old = self.get_doc_before_save()
		if self._immutable() or (old and old._immutable()):
			frappe.throw(_("Approval records can't be changed or deleted."))

	def before_rename(self, olddn, newdn, merge=False):
		self._prevent_immutable_change()

	def on_trash(self):
		self._prevent_immutable_change()

	def _prevent_immutable_change(self):
		if self._immutable():
			frappe.throw(_("Approval records can't be changed or deleted."))
