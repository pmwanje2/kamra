"""Recover the order on existing native POS charges before their descriptions change."""

import frappe

from kamra.audit_report import _ORDER_PATTERN


def execute():
	# A Guest ledger entry retains the description at posting even if the
	# folio has been edited. Fall back to the folio marker when available.
	frappe.db.sql("""
		UPDATE `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		LEFT JOIN `tabFolio Ledger Entry` posted ON posted.property=f.property AND posted.folio=f.name
		  AND posted.ledger='Guest' AND posted.source_doctype='Folio Charge'
		  AND posted.source_name=COALESCE(orig.name, fc.name) AND IFNULL(posted.reversal_of,'')=''
		JOIN `tabPOS Order` bill ON bill.property=f.property AND bill.posted_to_folio=1
		  AND bill.name=COALESCE(NULLIF(REGEXP_SUBSTR(posted.description, %(pattern)s),''),
		                         REGEXP_SUBSTR(COALESCE(orig.description,fc.description), %(pattern)s))
		SET fc.native_pos_order=bill.name
		WHERE fc.parenttype='Folio' AND fc.auto_posted=1 AND fc.charge_type='Food & Beverage'
		  AND IFNULL(fc.native_pos_order,'')=''""", {"pattern": _ORDER_PATTERN})
