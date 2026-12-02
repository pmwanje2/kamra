# Copyright (c) 2026, Contributors
# For license information, please see license.txt

from frappe.model.document import Document
from frappe.utils import add_days


class ReservationPackageAllowance(Document):
	def validate(self):
		self.consumption_day = self.consumption_day or "Same Day"
		self.consumption_date = add_days(self.business_date, int(self.consumption_day == "Next Day"))
