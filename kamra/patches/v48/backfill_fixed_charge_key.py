# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe


def execute():
	"""Recover the scheduled posting key from the original fixed-charge writer."""
	frappe.db.sql("""
		UPDATE `tabFolio Charge` fc
		JOIN `tabReservation Fixed Charge` schedule
		  ON schedule.name = SUBSTRING_INDEX(SUBSTRING_INDEX(fc.idempotency_key, ':', -2), ':', 1)
		SET fc.fixed_charge_key = fc.idempotency_key
		WHERE fc.auto_posted = 1 AND IFNULL(fc.fixed_charge_key, '') = ''
		  AND fc.idempotency_key LIKE 'fc:%'
		  AND fc.idempotency_key = CONCAT('fc:', schedule.parent, ':', schedule.name, ':',
		      SUBSTRING_INDEX(fc.idempotency_key, ':', -1))
		  AND SUBSTRING_INDEX(fc.idempotency_key, ':', -1) REGEXP '^(arrival|departure|[0-9]{4}-[0-9]{2}-[0-9]{2})$'
	""")
