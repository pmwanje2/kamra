import frappe


def execute():
	allowance = frappe.qb.DocType("Reservation Package Allowance")
	(frappe.qb.update(allowance)
		.set(allowance.consumption_day, "Default")
		.set(allowance.consumption_date, allowance.business_date)
		.where(allowance.consumption_date.isnull())
	).run()

	# Sites that ran the original patch already have dates. Rows predating that
	# patch could not have been configured explicitly as Same Day.
	first_run = frappe.db.get_value("Patch Log", {"patch": __name__, "skipped": 0}, "creation")
	if first_run:
		(frappe.qb.update(allowance)
			.set(allowance.consumption_day, "Default")
			.where((allowance.creation < first_run) & (allowance.consumption_day == "Same Day"))
		).run()
		element = frappe.qb.DocType("Package Element")
		(frappe.qb.update(element)
			.set(element.consumption_day, "Default")
			.where((element.modified < first_run) & (element.consumption_day == "Same Day"))
		).run()
