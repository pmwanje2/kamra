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
	"payment_link",
	"direct_payments",
	"other",
	"ota_prepaid",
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


def _is_opening(mode, reference):
	return _key(mode) == "prior_system_advance" or (reference or "").lower().startswith("opening-deposit:")


def _classification(row, tenders):
	mode = row.get("mode") or ""
	if row.get("opening_original", _is_opening(mode, row.get("reference"))):
		return None
	if row.get("transferred_from") or row.get("transferred_to") or row.get("transfer_group_key"):
		return "folio_transfer"
	return _underlying_tender(row, tenders)


def _underlying_tender(row, tenders, *, ignore_transfer_class=False):
	mode = row.get("mode") or ""
	key = _key(mode)
	ref = (row.get("reference") or "").lower()
	if row.get("_explicit_direct_payment"):
		kind = _key(row.get("class"))
		tender = _key(tenders.get(mode))
		result = next((c for c in (tender, kind) if c and c not in _TRANSFERS), "other")
		return "mobile_money" if result in ("instant", "upi") else result
	if ref.startswith(("city-ledger:", "city-ledger-back:")) or row.get("is_direct_bill"):
		return "direct_bill"
	if row.get("is_room_charge"):
		return "room_charge"
	kind = _key(row.get("class"))
	if ignore_transfer_class and kind == "folio_transfer":
		kind = ""
	tender = _key(tenders.get(mode))
	for candidate in (key, kind, tender):
		if candidate in _TRANSFERS:
			return candidate
	result = tender or kind or key
	return "mobile_money" if result in ("instant", "upi") else result


def _is_explicit_outlet_direct_payment(
	row, kind, outlet_by_key, other_direct, false_direct_bill, explicit_direct_bill, places, round_fn
):
	"""Honour explicit is_direct_bill=False when the outlet's direct_payments
	aggregate explains the row (including days with unpaid credit sales in direct_bill),
	or when direct_bill is already accounted for by explicit is_direct_bill=True rows."""
	if kind not in ("company_credit", "direct_bill"):
		return False
	if "is_direct_bill" not in row or row.get("is_direct_bill"):
		return False
	matches = row.get("outlet_matches", [row.get("outlet")])
	if not matches:
		return False
	for m in matches:
		outlet = outlet_by_key.get(m)
		if not outlet:
			return False
		defaulted = outlet.get("defaulted_amount_fields", ())
		dp_explains = False
		if "direct_payments" in outlet and "direct_payments" not in defaulted:
			unexplained_dp = Decimal(str(outlet["direct_payments"])) - other_direct[m]
			cand = false_direct_bill[m] if len(matches) == 1 else Decimal(str(row["amount"]))
			if cand > 0 and round_fn(unexplained_dp - cand, places) >= 0:
				dp_explains = True
			elif cand < 0 and round_fn(unexplained_dp - cand, places) <= 0:
				dp_explains = True
		db_covered = (
			"direct_bill" in outlet
			and "direct_bill" not in defaulted
			and Decimal(str(outlet["direct_bill"])) == explicit_direct_bill[m]
		)
		if not (dp_explains or db_covered):
			return False
	return True


def _opening_credits(names):
	"""Resolve each credit's posted origin, including ancestors outside the report dates."""
	from kamra.ledger import OPENING_DEPOSIT

	if not names:
		return set()
	rows = frappe.db.sql(
		"""
		WITH RECURSIVE sources(receipt, name, parent) AS (
			SELECT name, name, parent FROM `tabFolio Payment` WHERE name IN %(names)s
			UNION DISTINCT
			SELECT s.receipt, orig.name, orig.parent FROM sources s
			JOIN `tabFolio Payment` p ON p.name=s.name
			JOIN `tabFolio Payment` orig ON orig.name=p.repost_of AND orig.parent=s.parent
			UNION DISTINCT
			SELECT s.receipt, orig.name, orig.parent FROM sources s
			JOIN `tabFolio Payment` dest ON dest.name=s.name AND dest.amount>0
			JOIN `tabFolio Payment` src ON src.transfer_group_key=dest.transfer_group_key
				AND src.parent=dest.transferred_from AND src.transferred_to=s.parent AND src.amount<0
			JOIN `tabFolio Payment` orig ON orig.parent=src.parent
				AND SUBSTRING_INDEX(src.transfer_group_key, ':', 2)=CONCAT('PT:', orig.name)
			JOIN `tabFolio` f ON f.name=src.parent
			JOIN `tabFolio` target ON target.name=s.parent AND target.property=f.property
		)
		SELECT s.receipt, p.mode, p.reference, e.name, e.description
		FROM sources s JOIN `tabFolio Payment` p ON p.name=s.name
		LEFT JOIN `tabFolio Ledger Entry` e ON e.folio=s.parent AND e.source_doctype='Folio Payment'
			AND e.source_name=s.name AND e.credit>0
		""",
		{"names": tuple(names)},
	)
	# Legacy and ERP receipts can predate the payment ledger.
	return {
		receipt
		for receipt, mode, ref, entry, description in rows
		if description == OPENING_DEPOSIT or (not entry and _is_opening(mode, ref))
	}


def _opening_debit(row, snapshots):
	from kamra.corrections import posted_payment_action
	from kamra.ledger import VERIFIED_PAYOUT, posted_payment_snapshots

	if row.reversed_credit or row.has_repost:
		return True
	if row.debit_description == VERIFIED_PAYOUT:
		return False
	action = posted_payment_action(row, row.debit_description)
	if action is None and len(row.correction_signature or "") == 64:
		if row.parent not in snapshots:
			snapshots[row.parent] = posted_payment_snapshots(row.parent)
		action = posted_payment_action(row, snapshots[row.parent].get(row.name, {}).get("reference"))
	if action is None:
		# Older unjournaled corrections have only the link to the original receipt.
		return not row.debit_entry and not row.correction_signature
	return action in ("reverse_payment", "reclassify_tender")


def _desk_rows(property_name, start, end):
	from frappe.query_builder.functions import Coalesce, Concat

	payment = frappe.qb.DocType("Folio Payment")
	folio = frappe.qb.DocType("Folio")
	original = payment.as_("original")
	debit = frappe.qb.DocType("Folio Ledger Entry").as_("debit")
	credit = frappe.qb.DocType("Folio Ledger Entry").as_("credit")
	repost = payment.as_("repost")
	link = original.name == payment.refund_of
	meta = frappe.get_meta("Folio Payment")
	for field in ("reversal_of", "reverses_payment"):
		if meta.has_field(field):
			target = payment[field]
			reversal = original.name == target
			if meta.has_field("payment_entry"):
				reversal |= original.payment_entry == target
			link |= (Coalesce(payment.refund_of, "") == "") & (Coalesce(target, "") != "") & reversal

	rows = (
		frappe.qb.from_(payment)
		.left_join(original)
		.on(
			(payment.amount < 0)
			& (original.amount > 0)
			& (original.parent == payment.parent)
			& (original.parenttype == "Folio")
			& link
		)
		.left_join(debit)
		.on(
			(payment.amount < 0)
			& (debit.folio == payment.parent)
			& (debit.source_doctype == "Folio Payment")
			& (debit.source_name == payment.name)
			& (debit.debit > 0)
		)
		.left_join(credit)
		.on(
			(credit.name == debit.reversal_of)
			& (credit.folio == payment.parent)
			& (credit.source_doctype == "Folio Payment")
			& (credit.source_name == payment.refund_of)
			& (credit.credit > 0)
		)
		.left_join(repost)
		.on(
			(payment.amount < 0)
			& (repost.parent == payment.parent)
			& (repost.repost_of == payment.refund_of)
			& (repost.idempotency_key == Concat(payment.idempotency_key, ":repost"))
		)
		.join(folio)
		.on(folio.name == payment.parent)
		.select(
			payment.mode,
			payment.amount,
			payment.reference,
			payment.transferred_from,
			payment.transferred_to,
			payment.transfer_group_key,
			payment.name,
			payment.parent,
			payment.refund_of,
			payment.correction_signature,
			original.name.as_("original_name"),
			debit.name.as_("debit_entry"),
			debit.posted_by,
			debit.description.as_("debit_description"),
			credit.name.as_("reversed_credit"),
			repost.name.as_("has_repost"),
		)
		.where(
			(payment.parenttype == "Folio")
			& (folio.property == property_name)
			& payment.posting_date.between(start, end)
		)
		.run(as_dict=True)
	)
	opening = _opening_credits({row.name if row.amount > 0 else row.original_name for row in rows} - {None})
	snapshots = {}
	# A linked ERP entry may cover multiple positive rows. Count its correction once.
	postings = {}
	for row in rows:
		posting = postings.setdefault(row.name, row)
		if row.amount > 0:
			posting["opening_original"] = row.name in opening and not row.transfer_group_key
		elif row.original_name:
			posting["opening_original"] = bool(posting.get("opening_original")) or (
				row.original_name in opening and _opening_debit(row, snapshots)
			)
	return postings.values()


_OUTLET_TOTALS = (
	("direct_payments", "direct_payments", "Direct Payments"),
	("to_rooms", "room_charge", "Room Charge"),
	("direct_bill", "direct_bill", "Direct Bill"),
	("package_allowance_applied", "package_allowance", "Package Allowance"),
)


def _outlet_summary(property_name, start, end):
	from kamra import outlet_checks
	from kamra.audit_report import _local_outlets
	from kamra.erp_books import erp_pos_url

	if not erp_pos_url():
		return _local_outlets(property_name, start, end)
	# Settlement-only providers can omit the sales fields required by the revenue report.
	raw = outlet_checks._report(
		outlet_checks.OUTLET_REVENUE, "outlets", property_name, from_date=str(start), to_date=str(end)
	)
	if raw is None:
		return None
	raw = outlet_checks._canonical_outlets(raw)
	places = outlet_checks._places(property_name)
	payments = outlet_checks._lines(
		raw,
		"payments_by_mode",
		places,
		text=("outlet", "mode"),
		amounts=("amount",),
		counts=("txns",),
		flags=("is_room_charge", "is_direct_bill"),
	)
	for row, payment in zip(raw.get("payments_by_mode", []), payments, strict=True):
		payment["outlet_matches"] = row["outlet_matches"]
		outlet_checks._copy_payment_classification(row, payment)
	outlets = []
	for row in raw["outlets"]:
		amounts = {
			field: outlet_checks._amount(row, field, places) for field, _, _ in _OUTLET_TOTALS if field in row
		}
		defaulted = row.get("defaulted_amount_fields", ())
		if not isinstance(defaulted, (list, tuple)) or not all(
			isinstance(field, str) and field.strip() for field in defaulted
		):
			raise outlet_checks.InvalidOutletResponse("Invalid defaulted amount fields.")
		for field in ("conflicting_profiles", "defaulted_amount_fields"):
			if field in row:
				amounts[field] = row[field]
		if "room_postings" in row:
			amounts["room_postings"] = outlet_checks._amount(row, "room_postings", places)
		outlets.append(
			{"outlet": outlet_checks._text_value(row, "outlet"), "outlet_key": row["outlet_key"], **amounts}
		)
	return {**raw, "payments_by_mode": payments, "outlets": outlets}


def _outlet_rows(summary, tenders, property_name, warnings):
	from kamra.ledger import _currency_places, _round_currency
	from kamra.outlet_checks import outlet_warning

	if not isinstance(summary, dict):
		yield from summary
		return

	# Older providers may supply settlement totals without mode detail. Prefer
	# the tender rows for each outlet and category (including signed reversals).
	places = _currency_places(property_name)
	outlets = summary.get("outlets", [])
	labels = {row["outlet_key"]: row["outlet"] for row in outlets if "outlet_key" in row}
	outlet_by_key = {row.get("outlet_key", row.get("outlet")): row for row in outlets}
	other_direct = defaultdict(Decimal)
	false_direct_bill = defaultdict(Decimal)
	explicit_direct_bill = defaultdict(Decimal)
	for row in summary.get("payments_by_mode", []):
		matches = row.get("outlet_matches", [row.get("outlet")])
		if len(matches) != 1:
			continue
		m = matches[0]
		amt = Decimal(str(row["amount"]))
		row_kind = _underlying_tender(row, tenders, ignore_transfer_class=True)
		if row.get("is_direct_bill"):
			explicit_direct_bill[m] += amt
		elif row_kind in ("company_credit", "direct_bill") and "is_direct_bill" in row:
			false_direct_bill[m] += amt
		elif row_kind not in _TRANSFERS or ("is_direct_bill" in row and not row.get("is_room_charge")):
			other_direct[m] += amt
	covered = defaultdict(Decimal)
	uncertain = set()
	for row in summary.get("payments_by_mode", []):
		# Provider aggregates group opening deposits and folio transfers by their original tender.
		kind = _underlying_tender(row, tenders, ignore_transfer_class=True)
		if _is_explicit_outlet_direct_payment(
			row, kind, outlet_by_key, other_direct, false_direct_bill, explicit_direct_bill, places, _round_currency
		):
			row = {**row, "_explicit_direct_payment": True}
			category = "direct_payments"
		else:
			category = kind if kind in _TRANSFERS else "direct_payments"
			if kind == "company_credit":
				category = "direct_bill"
		# Opening and unknown tenders also explain provider totals. They must
		# never come back into collections through the aggregate fallback.
		matches = row.get("outlet_matches", [row.get("outlet")])
		if len(matches) == 1:
			covered[matches[0], category] += Decimal(str(row["amount"]))
		elif matches:
			# The receipt is known. A residual for any candidate could count it twice.
			uncertain.update((key, category) for key in matches)
			warning = {
				"status": "Unverified",
				"reason": "ambiguous_outlet",
				"message": frappe._(
					"Receipt matches multiple outlets. The receipt is included, but the category total is partial."
				),
				"outlet": row["outlet"],
				"category": category,
				"candidates": sorted(labels[key] for key in matches),
			}
			if warning not in warnings:
				warnings.append(warning)
		yield row
	for outlet in outlets:
		if outlet.get("conflicting_profiles"):
			warnings.append(
				dict(
					outlet_warning("conflicting_outlet_profiles"),
					outlet=outlet["outlet"],
					profiles=outlet["conflicting_profiles"],
				)
			)
		key = outlet.get("outlet_key", outlet.get("outlet"))
		for field, kind, mode in _OUTLET_TOTALS:
			# Native room postings include tax, as do the tender rows.
			if kind == "room_charge" and "room_postings" in outlet:
				field = "room_postings"
			if (key, kind) in uncertain:
				continue
			if field not in outlet or field in outlet.get("defaulted_amount_fields", ()):
				continue
			amount = Decimal(str(outlet[field]))
			amount = _round_currency(amount - covered[key, kind], places)
			if amount:
				yield {"outlet": outlet.get("outlet"), "mode": mode, "amount": amount, "txns": 0}


def collections(property_name, start_date, end_date, outlet_payments=None, *, transfer_details=None):
	"""Return signed receipts, opening advances and transfers for an inclusive period.

	outlet_payments accepts payments_by_mode rows or a full outlet revenue summary.
	Amounts are already expressed in the property's ledger currency.
	"""
	from kamra.outlet_checks import _canonical_outlets, outlet_warning, read_outlet_report

	warnings = []
	if outlet_payments is None:
		outlet_payments, warning = read_outlet_report(
			_outlet_summary, property_name, start_date, end_date, optional=True
		)
		if outlet_payments is None:
			warnings.append(warning or outlet_warning("outlet_provider_missing"))
			outlet_payments = []
	elif isinstance(outlet_payments, dict):
		outlet_payments = _canonical_outlets(outlet_payments)
	if isinstance(outlet_payments, dict):
		warning = outlet_payments.get("outlet_warning")
		if outlet_payments.get("available") is False:
			warning = {
				**(warning or outlet_warning("outlet_provider_failed")),
				"provider_reason": outlet_payments.get("reason") or "provider reported day unavailable",
			}
		if warning:
			warnings.append(warning)

	desk = _desk_rows(property_name, start_date, end_date)
	tenders = payment_tender_types(property_name, include_disabled=True)
	modes, transfers, detailed_transfers = {}, {}, {}
	totals = defaultdict(Decimal)
	unknown = set()
	for source, rows in (
		("front_desk", desk),
		("outlets", _outlet_rows(outlet_payments, tenders, property_name, warnings)),
	):
		for row in rows:
			kind = _classification(row, tenders)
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
				if transfer_details is not None:
					outlet_name = row.get("outlet") if source == "outlets" else None
					row_mode = row.get("mode") or _TRANSFERS[kind]
					is_direct_bill = kind in ("direct_bill", "company_credit")
					detail = detailed_transfers.setdefault(
						(source, outlet_name or "", row_mode, kind, is_direct_bill),
						{
							"mode": row_mode,
							"class": kind,
							"amount": Decimal(0),
							"txns": 0,
							"is_direct_bill": is_direct_bill,
							"is_room_charge": kind == "room_charge",
							**({"outlet": outlet_name} if outlet_name else {}),
						},
					)
					detail["amount"] += amount
					detail["txns"] += txns
			else:
				mode = row.get("mode") or "(missing)"
				if kind not in _DIRECT or (kind == "direct_payments" and source != "outlets"):
					unknown.add(mode)
					kind = "other"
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
	if transfer_details is not None:
		transfer_details.extend(
			{**r, "amount": float(r["amount"])} for _, r in sorted(detailed_transfers.items())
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
