import frappe


def execute():
	if frappe.db.has_column("Meal Plan", "custom_carry_forward_policy"):
		frappe.db.sql("""
			UPDATE `tabReservation Package Allowance` a
			JOIN tabReservation r ON r.name = a.reservation
			JOIN `tabMeal Plan` m ON m.name = r.meal_plan
			SET a.valid_until = r.check_out_date
			WHERE a.valid_until IS NULL AND m.custom_carry_forward_policy = 'Carry Forward Within Stay'
		""")
	frappe.db.sql("""
		UPDATE `tabReservation Package Allowance`
		SET valid_until = CASE
			WHEN consumption_day = 'Same Day' THEN COALESCE(consumption_date, business_date)
			WHEN consumption_day = 'Next Day' THEN COALESCE(consumption_date, DATE_ADD(business_date, INTERVAL 1 DAY))
			ELSE DATE_ADD(business_date, INTERVAL 1 DAY) END
		WHERE valid_until IS NULL
	""")
