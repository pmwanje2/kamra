"""Accounting export: hand closed invoices to the books. Kamra keeps the front
office; your ledger (Tally, Zoho, ERPNext, ...) keeps compliance. The tax
columns are shaped by the property's localization pack, so an India export
carries CGST/SGST and a VAT country carries a single Tax column - the core
never hardcodes it. This is the folio -> GL boundary, made downloadable and
entirely optional (IRN / live e-invoicing stays a per-country pack concern)."""

import frappe

from kamra.authz import require_roles
from kamra.erp_books import kept_in_erp


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin", "Kamra Agent")
@kept_in_erp("accounting_export")
def export_invoices(property: str, from_date: str, to_date: str):
	"""Every closed invoice in the window as accounting rows: one voucher per
	invoice, taxable value, tax split (pack-shaped), party and identifiers."""
	from kamra.api import folio_invoice
	from kamra.ledger import _round_currency
	from kamra.localization import default_currency, pack_for
	from kamra.pricing import _minor_unit

	prop = frappe.get_cached_doc("Property", property)
	ctx = pack_for(property).invoice_context(prop)
	components = [c for c, _ in ctx["split"]]  # ['cgst','sgst'] or ['tax']
	ratios = {c: float(r) for c, r in ctx["split"]}
	currency = prop.get("currency") or default_currency(pack_for(property))
	places = _minor_unit(currency)

	has_si = frappe.get_meta("Folio").has_field("sales_invoice")
	number_expr = "COALESCE(NULLIF(f.invoice_number, ''), f.sales_invoice)" if has_si else "f.invoice_number"
	names = [
		row[0]
		for row in frappe.db.sql(
			"""
			SELECT f.name
			FROM `tabFolio` f
			WHERE f.property = %(p)s
			  AND f.status = 'Closed'
			  AND IFNULL("""
			+ number_expr
			+ """, '') != ''
			  AND f.closed_on BETWEEN %(start)s AND %(end)s
			ORDER BY f.closed_on ASC
			""",
			{"p": property, "start": from_date + " 00:00:00", "end": to_date + " 23:59:59"},
		)
	]

	rows = []
	for fn in names:
		inv = folio_invoice(fn)
		f = inv["folio"]
		if (
			inv.get("tax_source") == "accounting_unavailable"
			and not f.get("invoice_number")
			and not (inv.get("document") or {}).get("is_final")
		):
			continue
		bt = inv.get("bill_to")
		lines = _lines_by_code(inv, components, ratios, places=places)
		if inv.get("tax_source") == "accounting":
			# Multi-tax accounting invoices (e.g. VAT + Tourism Levy on the
			# same net) share one taxable base across rows; never sum taxable
			# across rows and double-count the net base. Export SI totals
			# (excluding POS outlet transfers fiscalised on the POS invoice).
			transfers = float(inv.get("outlet_transfers_total") or 0)
			taxable = _round_currency(float(f.get("charges_total") or 0) - transfers, places)
			total_tax = _round_currency(sum(float(s["total_tax"]) for s in inv["tax_summary"]), places)
			grand_total = _round_currency(float(f.get("grand_total") or 0) - transfers, places)
		elif inv.get("tax_source") == "accounting_unavailable":
			taxable = _round_currency(float(f.get("charges_total") or 0), places)
			total_tax = 0.0
			grand_total = _round_currency(float(f.get("grand_total") or 0), places)
		else:
			taxable = _round_currency(sum(float(s["taxable"]) for s in inv["gst_summary"]), places)
			total_tax = _round_currency(sum(float(s["total_tax"]) for s in inv["gst_summary"]), places)
			grand_total = _round_currency(float(f.get("grand_total") or 0), places)
		codes = [ln["service_code"] for ln in lines if ln["service_code"]]
		gl_codes = list(dict.fromkeys(ln["gl_code"] for ln in lines if ln["gl_code"]))
		row = {
			"invoice_number": f.get("invoice_number") or f.get("sales_invoice") or (inv.get("document") or {}).get("number"),
			"date": str(f.get("closed_on"))[:10],
			"party": (bt["name"] if bt else f.get("guest_name")) or "Guest",
			"party_tax_id": (bt.get("gstin") if bt else "") or "",
			"place_of_supply": inv["property"].get("place_of_supply") or "",
			# every code the invoice carries (a stay with a dinner and a
			# laundry bag has three); `lines` splits the amounts by code
			"service_code": "; ".join(codes),
			# the GL account each line was posted with (#532); `lines`
			# splits the amounts by it
			"gl_code": "; ".join(gl_codes),
			"taxable": taxable,
			"total_tax": total_tax,
			"grand_total": grand_total,
			"lines": lines,
		}
		for c in components:
			row[c] = _round_currency(total_tax * ratios[c], places)
		rows.append(row)

	totals = {
		"invoices": len(rows),
		"taxable": _round_currency(sum(r["taxable"] for r in rows), places),
		"total_tax": _round_currency(sum(r["total_tax"] for r in rows), places),
		"grand_total": _round_currency(sum(r["grand_total"] for r in rows), places),
	}
	return {
		"rows": rows,
		"components": components,           # tax column keys, in order
		"tax_label": ctx["tax_label"],      # "GST" / "Tax"
		"tax_id_label": ctx["tax_id_label"],  # "GSTIN" / "Tax ID"
		"currency": currency,
		"totals": totals,
	}


def _lines_by_code(inv: dict, components: list, ratios: dict, *, places: int = 2) -> list[dict]:
	"""The invoice's charges grouped by the service code (SAC/HSN), GL code
	and tax rate each line carries, as the country pack codes each line
	(localization.service_code_for). A ledger import wants one item line per
	code and rate, not the accommodation code on everything. A line the pack
	leaves uncoded (India: a discount or allowance is not a supply) keeps an
	empty code."""
	from kamra.ledger import _round_currency

	exclude_transfers = inv.get("tax_source") == "accounting"
	groups: dict[tuple, dict] = {}
	for ln in inv.get("lines") or []:
		if exclude_transfers and ln.get("is_outlet_transfer"):
			continue
		code = ln.get("service_code") or ""
		gl = ln.get("gl_code") or ""
		rate = float(ln.get("gst_rate") or 0)
		g = groups.setdefault((code, gl, rate), {
			"service_code": code, "gl_code": gl, "rate": rate, "taxable": 0.0,
			"total_tax": 0.0, "heads": []})
		g["taxable"] += float(ln.get("amount") or 0)
		g["total_tax"] += float(ln.get("gst_amount") or 0)
		head = ln.get("charge_type") or "Other"
		if head not in g["heads"]:
			g["heads"].append(head)
	out = []
	for g in groups.values():
		g["taxable"] = _round_currency(g["taxable"], places)
		g["total_tax"] = _round_currency(g["total_tax"], places)
		for c in components:
			g[c] = _round_currency(g["total_tax"] * ratios[c], places)
		g["total"] = _round_currency(g["taxable"] + g["total_tax"], places)
		g["description"] = ", ".join(g.pop("heads"))
		out.append(g)
	return out
