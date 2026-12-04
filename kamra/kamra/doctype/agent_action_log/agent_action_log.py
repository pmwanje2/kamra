# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

IMMUTABLE_ACTIONS = frozenset({"approval_waived_by_policy", "fixed_rate_set"})


class AgentActionLog(Document):
	def validate(self):
		if self.is_new():
			return
		old = self.get_doc_before_save()
		if self.action_type in IMMUTABLE_ACTIONS or (old and old.action_type in IMMUTABLE_ACTIONS):
			frappe.throw(_("Approval records can't be changed or deleted."))

	def on_trash(self):
		if self.action_type in IMMUTABLE_ACTIONS:
			frappe.throw(_("Approval records can't be changed or deleted."))
