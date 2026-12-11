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
	if not frappe or not frappe.db.table_exists("Sales Invoice"):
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
	if not frappe:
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

	has_rebill = _si_has_column("kamra_rebill_of")
	if has_rebill:
		erp_returns = frappe.db.sql(
			"""
			WITH RECURSIVE chain AS (
				SELECT cn.name AS root_doc,
				       cn.posting_date,
				       cn.net_total,
				       cn.total_taxes_and_charges,
				       cn.kamra_ref AS cur_ref,
				       cn.return_against AS cur_return_against,
				       cn.kamra_rebill_of AS cur_rebill_of,
				       0 AS depth,
				       CAST(CONCAT('|', cn.name, '|') AS CHAR(4096)) AS visited
				FROM `tabSales Invoice` cn
				WHERE cn.is_return = 1
				  AND cn.docstatus = 1
				  AND cn.posting_date BETWEEN %(s)s AND %(e)s
				UNION ALL
				SELECT c.root_doc,
				       c.posting_date,
				       c.net_total,
				       c.total_taxes_and_charges,
				       p.kamra_ref AS cur_ref,
				       p.return_against AS cur_return_against,
				       p.kamra_rebill_of AS cur_rebill_of,
				       c.depth + 1 AS depth,
				       CONCAT(c.visited, p.name, '|') AS visited
				FROM chain c
				JOIN `tabSales Invoice` p
				  ON p.name IN (NULLIF(c.cur_return_against, ''), NULLIF(c.cur_rebill_of, ''))
				WHERE c.depth < 16
				  AND LOCATE(CONCAT('|', p.name, '|'), c.visited) = 0
			)
			SELECT DISTINCT c.root_doc AS name,
			                c.posting_date,
			                c.net_total,
			                c.total_taxes_and_charges
			FROM chain c
			JOIN `tabFolio` f
			  ON f.name = NULLIF(c.cur_ref, '')
			 AND f.property = %(p)s
			ORDER BY c.posting_date, c.root_doc
			""",
			params,
			as_dict=True,
		)
	else:
		erp_returns = frappe.db.sql(
			"""
			WITH RECURSIVE chain AS (
				SELECT cn.name AS root_doc,
				       cn.posting_date,
				       cn.net_total,
				       cn.total_taxes_and_charges,
				       cn.kamra_ref AS cur_ref,
				       cn.return_against AS cur_return_against,
				       0 AS depth,
				       CAST(CONCAT('|', cn.name, '|') AS CHAR(4096)) AS visited
				FROM `tabSales Invoice` cn
				WHERE cn.is_return = 1
				  AND cn.docstatus = 1
				  AND cn.posting_date BETWEEN %(s)s AND %(e)s
				UNION ALL
				SELECT c.root_doc,
				       c.posting_date,
				       c.net_total,
				       c.total_taxes_and_charges,
				       p.kamra_ref AS cur_ref,
				       p.return_against AS cur_return_against,
				       c.depth + 1 AS depth,
				       CONCAT(c.visited, p.name, '|') AS visited
				FROM chain c
				JOIN `tabSales Invoice` p
				  ON p.name = NULLIF(c.cur_return_against, '')
				WHERE c.depth < 16
				  AND LOCATE(CONCAT('|', p.name, '|'), c.visited) = 0
			)
			SELECT DISTINCT c.root_doc AS name,
			                c.posting_date,
			                c.net_total,
			                c.total_taxes_and_charges
			FROM chain c
			JOIN `tabFolio` f
			  ON f.name = NULLIF(c.cur_ref, '')
			 AND f.property = %(p)s
			ORDER BY c.posting_date, c.root_doc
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

	if has_rebill:
		erp_rebills = frappe.db.sql(
			"""
			WITH RECURSIVE chain AS (
				SELECT rb.name AS root_doc,
				       rb.posting_date,
				       rb.net_total,
				       rb.total_taxes_and_charges,
				       rb.kamra_ref AS cur_ref,
				       rb.return_against AS cur_return_against,
				       rb.kamra_rebill_of AS cur_rebill_of,
				       0 AS depth,
				       CAST(CONCAT('|', rb.name, '|') AS CHAR(4096)) AS visited
				FROM `tabSales Invoice` rb
				JOIN `tabSales Invoice` o ON o.name = rb.kamra_rebill_of
				WHERE IFNULL(rb.kamra_rebill_of, '') != ''
				  AND IFNULL(rb.is_return, 0) = 0
				  AND rb.docstatus = 1
				  AND rb.posting_date BETWEEN %(s)s AND %(e)s
				  AND (
				      (o.is_return = 1 AND o.docstatus = 1)
				      OR EXISTS (
				          SELECT 1
				          FROM `tabSales Invoice` ret
				          WHERE ret.return_against = o.name
				            AND ret.is_return = 1
				            AND ret.docstatus = 1
				      )
				  )
				UNION ALL
				SELECT c.root_doc,
				       c.posting_date,
				       c.net_total,
				       c.total_taxes_and_charges,
				       p.kamra_ref AS cur_ref,
				       p.return_against AS cur_return_against,
				       p.kamra_rebill_of AS cur_rebill_of,
				       c.depth + 1 AS depth,
				       CONCAT(c.visited, p.name, '|') AS visited
				FROM chain c
				JOIN `tabSales Invoice` p
				  ON p.name IN (NULLIF(c.cur_return_against, ''), NULLIF(c.cur_rebill_of, ''))
				WHERE c.depth < 16
				  AND LOCATE(CONCAT('|', p.name, '|'), c.visited) = 0
			)
			SELECT DISTINCT c.root_doc AS name,
			                c.posting_date,
			                c.net_total,
			                c.total_taxes_and_charges
			FROM chain c
			JOIN `tabFolio` f
			  ON f.name = NULLIF(c.cur_ref, '')
			 AND f.property = %(p)s
			ORDER BY c.posting_date, c.root_doc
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
