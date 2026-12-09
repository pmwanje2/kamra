# Copyright (c) 2026, Contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import add_days


class ReservationPackageAllowance(Document):
	def validate(self):
		self.consumption_day = self.consumption_day or "Default"
		self.consumption_date = add_days(self.business_date, int(self.consumption_day == "Next Day"))
		if not self.valid_until:
			from kamra.packages import allowance_valid_until

			res = frappe.db.get_value("Reservation", self.reservation, ["check_out_date", "meal_plan"], as_dict=True)
			self.valid_until = allowance_valid_until(self, res)

	@property
	def remaining_amount(self):
		from decimal import Decimal

		if self.status != "Open":
			return Decimal(0)
		return max(Decimal(0), Decimal(str(self.allocated_amount or 0)) - Decimal(str(self.consumed_amount or 0)))
