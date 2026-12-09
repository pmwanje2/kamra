"""Property-currency collections by posting date across the desk and POS."""

from collections import defaultdict
from decimal import Decimal

import frappe

from kamra.masters import payment_tender_types

_DIRECT = {
	"cash",
	"card",
	"mobile_money",
	"bank_transfer",
	"cheque",
	"foreign_cash",
	"direct_payments",
}
_TRANSFERS = {
	"room_charge": "Room Charge",
	"company_credit": "Company Credit",
	"direct_bill": "Direct Bill",
	"folio_transfer": "Folio Transfer",
	"package_allowance": "Package Allowance",
}


def _key(value):
	return "_".join((value or "").strip().lower().replace("-", " ").split())


def _classification(row, tenders, desk):
	mode = row.get("mode") or ""
	key = _key(mode)
	ref = (row.get("reference") or "").lower()
	if desk and (key == "prior_system_advance" or ref.startswith("opening-deposit:")):
		return None
	if row.get("transferred_from") or row.get("transferred_to") or row.get("transfer_group_key"):
		return "folio_transfer"
	if ref.startswith(("city-ledger:", "city-ledger-back:")) or row.get("is_direct_bill"):
		return "direct_bill"
	if row.get("is_room_charge"):
		return "room_charge"
	kind = _key(row.get("class"))
	tender = _key(tenders.get(mode))
	for candidate in (key, kind, tender):
		if candidate in _TRANSFERS:
			return candidate
	result = tender or kind or key
	return "mobile_money" if result in ("instant", "upi") else result


def _outlet_rows(summary, tenders):
	if not isinstance(summary, dict):
		yield from summary
		return

	# Older providers may supply settlement totals without mode detail. Prefer
	# the tender rows for each outlet and category (including signed reversals).
	covered = set()
	for row in summary.get("payments_by_mode", []):
		kind = _classification(row, tenders, False)
		category = kind if kind in _TRANSFERS else "direct_payments"
		covered.add((row.get("outlet"), category))
		yield row
	for outlet in summary.get("outlets", []):
		for field, kind, mode in (
			("direct_payments", "direct_payments", "Direct Payments"),
			("to_rooms", "room_charge", "Room Charge"),
			("direct_bill", "direct_bill", "Direct Bill"),
			("package_allowance_applied", "package_allowance", "Package Allowance"),
		):
			if outlet.get(field) and (outlet.get("outlet"), kind) not in covered:
				yield {"mode": mode, "amount": outlet[field], "txns": 0}


def collections(property_name, start_date, end_date, outlet_payments=None):
	"""Return signed receipts, opening advances and transfers for an inclusive period.

	outlet_payments accepts payments_by_mode rows or a full outlet revenue summary.
	Amounts are already expressed in the property's ledger currency.
	"""
	from kamra.audit_report import _outlet_data
	from kamra.outlet_checks import outlet_warning, read_outlet_report

	warnings = []
	if outlet_payments is None:
		outlet_payments, warning = read_outlet_report(
			_outlet_data, property_name, start_date, end_date, optional=True
		)
		if outlet_payments is None:
			warnings.append(warning or outlet_warning("outlet_provider_missing"))
			outlet_payments = []
	if isinstance(outlet_payments, dict) and outlet_payments.get("outlet_warning"):
		warnings.append(outlet_payments["outlet_warning"])

	desk = frappe.db.sql(
		"""
		SELECT p.mode, p.amount, p.reference, p.transferred_from, p.transferred_to, p.transfer_group_key
		FROM `tabFolio Payment` p JOIN `tabFolio` f ON f.name = p.parent
		WHERE p.parenttype = 'Folio' AND f.property = %s AND p.posting_date BETWEEN %s AND %s
		""",
		(property_name, start_date, end_date),
		as_dict=True,
	)
	tenders = payment_tender_types(property_name, include_disabled=True)
	modes, transfers = {}, {}
	totals = defaultdict(Decimal)
	unknown = set()
	for source, rows in (("front_desk", desk), ("outlets", _outlet_rows(outlet_payments, tenders))):
		for row in rows:
			kind = _classification(row, tenders, source == "front_desk")
			amount = Decimal(str(row["amount"]))
			txns = row.get("txns", 1)
			if kind is None:
				totals["opening_receipts"] += amount
			elif kind in _TRANSFERS:
				slot = transfers.setdefault(
					kind,
					{
						"mode": _TRANSFERS[kind],
						"class": kind,
						"amount": Decimal(0),
						"txns": 0,
					},
				)
				slot["amount"] += amount
				slot["txns"] += txns
			elif kind in _DIRECT and (kind != "direct_payments" or source == "outlets"):
				mode = row["mode"]
				slot = modes.setdefault(
					(mode, kind),
					{
						"mode": mode,
						"class": kind,
						"front_desk": Decimal(0),
						"outlets": Decimal(0),
						"txns": 0,
					},
				)
				slot[source] += amount
				slot["txns"] += txns
				totals[source] += amount
			else:
				unknown.add(row.get("mode") or "(missing)")
	for mode in sorted(unknown):
		warnings.append({"reason": "unclassified_payment_mode", "mode": mode})
	mode_rows = []
	for key in sorted(modes):
		row = modes[key]
		mode_rows.append(
			{
				**row,
				"front_desk": float(row["front_desk"]),
				"outlets": float(row["outlets"]),
				"total": float(row["front_desk"] + row["outlets"]),
			}
		)
	return {
		"front_desk": float(totals["front_desk"]),
		"outlets": float(totals["outlets"]),
		"total": float(totals["front_desk"] + totals["outlets"]),
		"opening_receipts": float(totals["opening_receipts"]),
		"modes": mode_rows,
		"transfers": [{**r, "amount": float(r["amount"])} for _, r in sorted(transfers.items())],
		"warnings": warnings,
	}
