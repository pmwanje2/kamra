"""Classify legacy plans before model sync assigns the new Overnight default."""
import frappe


def execute():
	if not frappe.db.table_exists("Rate Plan"):
		return
	if not frappe.db.has_column("Rate Plan", "stay_type"):
		from frappe.database.schema import add_column
		add_column("Rate Plan", "stay_type", "Select")
	if not frappe.db.has_column("Rate Plan", "billing_basis"):
		frappe.db.sql("""update `tabRate Plan` set stay_type = 'Overnight and Day Use'
		                 where coalesce(stay_type, '') = ''""")
		return
	eligible = ""
	if frappe.db.has_column("Rate Plan", "custom_tariff_price_list"):
		eligible = " and not (coalesce(billing_basis, '') in ('Hourly', 'Block') and coalesce(custom_tariff_price_list, '') <> '')"
		for (name,) in frappe.db.sql("""
			select name from `tabRate Plan` where billing_basis in ('Hourly', 'Block')
			and coalesce(custom_tariff_price_list, '') <> ''
		"""):
			frappe.logger("kamra").warning("Review tariff-linked time billing on Rate Plan %s", name)
			title = "Review tariff-linked time billing"
			if frappe.db.table_exists("Error Log") and not frappe.db.exists("Error Log", {
				"method": title, "reference_doctype": "Rate Plan", "reference_name": name,
			}):
				frappe.log_error(title, "Review the contract tariff and choose flat billing or remove the price list.",
				                 reference_doctype="Rate Plan", reference_name=name)
	frappe.db.sql("""
		update `tabRate Plan` set stay_type = case
			when billing_basis in ('Hourly', 'Block') then 'Day Use'
			else 'Overnight and Day Use' end
		where coalesce(stay_type, '') = ''
	""" + eligible)
