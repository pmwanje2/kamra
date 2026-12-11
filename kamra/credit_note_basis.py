"""Closed-bill credit notes and ERP credit/rebill allowances for revenue reporting."""

from __future__ import annotations

try:
	import frappe
	from frappe.utils import flt
except ImportError:  # pragma: no cover - siteless unit tests
	frappe = None

	def flt(val):
		return float(val or 0)


# SQL from `tabCredit Note` cn: the period's issued credit notes on closed
# bills (on an open bill a credit note is an Allowance line, counted there).
CLOSED_BILL_CREDIT_NOTES = """
		   WHERE cn.property = %(p)s AND cn.status = 'Issued'
		     AND cn.issue_date BETWEEN %(s)s AND %(e)s
		     AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` fc
		                     WHERE fc.parent = cn.folio AND fc.charge_type = 'Allowance'
		                       AND fc.description LIKE CONCAT('Credit note ', cn.credit_note_number, ':%%'))"""


def _si_has_column(column: str) -> bool:
	if frappe is None or not frappe.db.table_exists("Sales Invoice"):
		return False
	if frappe.db.exists("DocType", "Sales Invoice"):
		if not frappe.get_meta("Sales Invoice").has_field(column):
			return False
	return bool(frappe.db.has_column("Sales Invoice", column))


def closed_bill_allowances(property: str, start, end) -> list[dict]:
	"""Return closed-bill credit note and ERP rebill allowances on [start, end].

	Each row is ``{"source": "kamra"|"erp", "document": str, "date": str,
	"net": float, "vat": float}``. Returns/credit notes carry negative net/vat;
	ERP rebills carry positive net/vat so credit-and-rebill pairs net cleanly.
	"""
	if frappe is None:
		return []

	params = {"p": property, "s": str(start), "e": str(end)}
	rows: list[dict] = []

	kamra_rows = frappe.db.sql(
		"""
		SELECT cn.name, cn.credit_note_number, cn.issue_date,
		       cn.amount, IFNULL(cn.tax_amount, 0) AS tax_amount
		FROM `tabCredit Note` cn
		"""
		+ CLOSED_BILL_CREDIT_NOTES
		+ " ORDER BY cn.issue_date, cn.name",
		params,
		as_dict=True,
	)
	for r in kamra_rows:
		tax = flt(r.tax_amount)
		rows.append(
			{
				"source": "kamra",
				"document": r.credit_note_number or r.name,
				"date": str(r.issue_date),
				"net": -(flt(r.amount) - tax),
				"vat": -tax,
			}
		)

	from kamra import erp_bridge

	if not erp_bridge.is_bridge_active() or not _si_has_column("kamra_ref"):
		return rows

	erp_returns = frappe.db.sql(
		"""
		SELECT cn.name, cn.posting_date, cn.net_total, cn.total_taxes_and_charges
		FROM `tabSales Invoice` cn
		JOIN `tabSales Invoice` o ON o.name = cn.return_against
		JOIN `tabFolio` f ON f.name = o.kamra_ref AND f.property = %(p)s
		WHERE cn.is_return = 1 AND cn.docstatus = 1
		  AND cn.posting_date BETWEEN %(s)s AND %(e)s
		ORDER BY cn.posting_date, cn.name
		""",
		params,
		as_dict=True,
	)
	for r in erp_returns:
		rows.append(
			{
				"source": "erp",
				"document": r.name,
				"date": str(r.posting_date),
				"net": flt(r.net_total),
				"vat": flt(r.total_taxes_and_charges),
			}
		)

	if _si_has_column("kamra_rebill_of"):
		erp_rebills = frappe.db.sql(
			"""
			SELECT rb.name, rb.posting_date, rb.net_total, rb.total_taxes_and_charges
			FROM `tabSales Invoice` rb
			JOIN `tabSales Invoice` o ON o.name = rb.kamra_rebill_of
			LEFT JOIN `tabSales Invoice` o2 ON o2.name = o.return_against
			JOIN `tabFolio` f
			  ON f.name = COALESCE(NULLIF(o.kamra_ref, ''), NULLIF(o2.kamra_ref, ''), NULLIF(rb.kamra_ref, ''))
			 AND f.property = %(p)s
			WHERE IFNULL(rb.kamra_rebill_of, '') != '' AND IFNULL(rb.is_return, 0) = 0
			  AND rb.docstatus = 1 AND rb.posting_date BETWEEN %(s)s AND %(e)s
			ORDER BY rb.posting_date, rb.name
			""",
			params,
			as_dict=True,
		)
		for r in erp_rebills:
			rows.append(
				{
					"source": "erp",
					"document": r.name,
					"date": str(r.posting_date),
					"net": flt(r.net_total),
					"vat": flt(r.total_taxes_and_charges),
				}
			)

	return rows
