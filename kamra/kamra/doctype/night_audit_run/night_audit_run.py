# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class NightAuditRun(Document):
	def load_from_db(self):
		from kamra.audit_run_access import check_load
		check_load(self.name)
		return super().load_from_db()
