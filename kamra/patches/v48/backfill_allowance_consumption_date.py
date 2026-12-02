import frappe


def execute():
	allowance = frappe.qb.DocType("Reservation Package Allowance")
	(frappe.qb.update(allowance)
		.set(allowance.consumption_day, "Same Day")
		.set(allowance.consumption_date, allowance.business_date)
		.where(allowance.consumption_date.isnull())
	).run()
