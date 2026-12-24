# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Let the payments of the last months take part in the one-charge rule (KMR-PAY-003, KMR-PAY-004)."""

import frappe
from frappe.utils import add_months, nowdate

from kamra.payment_reference import MONTHS, reference_key


def execute():
	# oldest first: a moved or corrected receipt takes the reference of the receipt it came from
	for row in frappe.db.sql("""
		SELECT p.*, f.property FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		WHERE p.parenttype = 'Folio' AND p.amount > 0 AND p.posting_date >= %s
		  AND IFNULL(p.reference, '') != '' AND IFNULL(p.reference_key, '') = ''
		ORDER BY p.creation, p.name
	""", add_months(nowdate(), -MONTHS), as_dict=True):
		if key := reference_key(row, row.property):
			frappe.db.set_value("Folio Payment", row.name, "reference_key", key, update_modified=False)
