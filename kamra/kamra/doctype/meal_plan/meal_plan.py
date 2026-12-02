# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from kamra.kamra.doctype.holiday_package.holiday_package import validate_package_elements


class MealPlan(Document):
	def validate(self):
		elements = self.get("package_elements")
		if elements and (flt(self.price_per_adult) > 0 or flt(self.price_per_child) > 0):
			frappe.throw(_("Package elements replace flat meal plan charges. Set both adult and child prices to zero."))
		validate_package_elements(self.property, elements)
