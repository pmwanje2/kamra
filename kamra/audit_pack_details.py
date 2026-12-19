"""Property-scoped operational detail saved with the End of Day reports."""

import json
from collections import defaultdict
from math import isfinite

import frappe
from frappe import _
from frappe.utils import flt, getdate

from kamra.folio import STANDS_ON_ITS_DATE, project_settlement_balances


def _snapshot(value):
	if isinstance(value, str):
		try:
			value = json.loads(value)
		except ValueError:
			return {}
	return value if isinstance(value, dict) else {}


def _changed_value(snapshot, key, metadata):
	if key in snapshot:
		return snapshot[key]
	values = {k: v for k, v in snapshot.items() if k not in metadata}
	if len(values) == 1:
		return next(iter(values.values()))
	return values or None


def waiver_detail(row, home, codes):
	before = _snapshot(row.before_snapshot)
	after = _snapshot(row.after_snapshot)
	action, _, explanation = (row.rationale or "").partition(": ")
	code = after.get("reason_code") or before.get("reason_code")
	if not code:
		# Older logs only include the reason code as a prefix in the rationale.
		code = next((c for c in codes if explanation == c or explanation.startswith(c + " ")), None)
	reason = after.get("reason") or before.get("reason")
	if not reason:
		reason = explanation
		if code and (reason == code or reason.startswith(code + " ")):
			reason = reason[len(code):].lstrip()
	amount = after.get("amount")
	currency = after.get("currency") or home
	# In a fixed-rate booking snapshot, home_amount is the agreed price for one night.
	amount_home = amount if currency == home else after.get("amount_home")
	if amount_home is None and amount is not None and flt(after.get("fx_rate")) > 0:
		amount_home = flt(amount) * flt(after["fx_rate"])
	return {
		"user": row.actor or row.approver, "time": row.creation.strftime("%Y-%m-%d %H:%M"),
		"action": action, "reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
		"amount": amount, "currency": currency, "amount_home": amount_home,
		"reason_code": code,
		"reason": reason, "control": before.get("control"), "policy_state": before.get("policy_state"),
		"original_value": _changed_value(before, "original_value", {"control", "policy_state", "reason_code", "reason", "business_date"}),
		"overridden_value": _changed_value(after, "overridden_value",
		                                  {"amount", "currency", "amount_home", "home_amount", "fx_rate", "reason_code", "reason", "business_date"}),
	}


def fixed_rate_detail(row, places, inclusive):
	from kamra.ledger import _round_currency
	from kamra.pricing import _dec, entry_rate

	override = _snapshot(_snapshot(row.contract_tariff).get("agreed_override"))
	before = _snapshot(row.before_snapshot)
	after = _snapshot(row.after_snapshot)
	fixed = entry_rate(row.fixed_rate_home, row.gst_rate, inclusive, places)
	# Locking the net can lose half a unit at the night's precision. Gross up
	# that error on the same basis as the rate to bound the round trip.
	tolerance = 0
	if inclusive and row.gst_rate:
		half_net_unit = _dec("0.5").scaleb(-places)
		tolerance = entry_rate(half_net_unit, row.gst_rate, inclusive, places)
	# A meal-inclusive agreement records the whole quote. Include the locked meal
	# only when the recorded agreement reconciles with this particular night.
	if row.meal_amount and override.get("home_amount") is not None:
		with_meal = fixed + _dec(row.meal_amount)
		agreed = _dec(override["home_amount"])
		if abs(with_meal - agreed) <= tolerance:
			fixed = agreed
	diff = fixed - _dec(row.published_rate_home)
	variance = _round_currency(diff, places)
	if abs(_dec(variance)) <= tolerance:
		return None
	return {
		"reservation": row.reservation, "room": row.room, "guest": row.guest,
		"published_rate_home": flt(row.published_rate_home), "fixed_rate_home": float(fixed),
		"quote_currency": override.get("currency"), "quote_amount": override.get("amount"),
		"fx_rate": override.get("fx_rate"), "variance_home": variance,
		"variance_pct": round(float(100 * diff / _dec(row.published_rate_home)), 2),
		"user": override.get("set_by") or after.get("set_by") or row.actor or _("not recorded"),
		"reason_code": override.get("reason_code") or after.get("reason_code") or row.discount_reason,
		"policy_state": override.get("policy_state") or after.get("policy_state") or before.get("policy_state"),
	}


def room_status(property, bd, stats, os_rooms):
	stays = frappe.db.sql("""
		SELECT room, name, rate_plan, adults, children, check_in_date,
		       COALESCE(check_out_business_date, check_out_date) AS departure, status
		FROM `tabReservation` WHERE property=%(p)s AND status IN ('Checked In', 'Checked Out', 'Confirmed')
		AND check_in_date <= %(d)s AND COALESCE(check_out_business_date, check_out_date) >= %(d)s
		ORDER BY rate_plan, room, name""", {"p": property, "d": bd}, as_dict=True)
	rooms = defaultdict(set)
	pax = defaultdict(int)
	plans = defaultdict(lambda: {"adults": 0, "children": 0})
	occupied = set()
	for stay in stays:
		if stay.status == "Confirmed":
			if str(stay.departure) > bd or str(stay.check_in_date) == bd:
				rooms["reserved"].add(stay.room or stay.name)
			continue
		if stay.status == "Checked In" and str(stay.departure) == bd:
			rooms["due_out"].add(stay.room or stay.name)
		departed = stay.status == "Checked Out" and str(stay.departure) == bd
		groups = []
		if str(stay.check_in_date) == bd:
			groups.append("arrived")
		elif not departed and str(stay.departure) > bd:
			groups.append("stayover")
		if departed:
			groups.append("checked_out")
		if not departed and str(stay.departure) > bd:
			occupied.add(stay.room or stay.name)
			plan = plans[stay.rate_plan]
			for key in ("adults", "children"):
				plan[key] += stay[key] or 0
		for group in groups:
			rooms[group].add(stay.room or stay.name)
			for key in ("adults", "children"):
				pax[f"{group}_{key}"] += stay[key] or 0
	sellable = stats["available_rooms"]
	return {"total_rooms": stats["total_rooms"], "sellable": sellable, "occupied": len(occupied),
	        "due_out": len(rooms["due_out"]), "reserved": len(rooms["reserved"]),
	        "vacant": max(0, sellable - len(occupied)), "out_of_service": os_rooms,
	        "out_of_order": stats["total_rooms"] - sellable,
	        **{f"{g}_rooms": len(rooms[g]) for g in ("arrived", "stayover", "checked_out")},
	        **{f"{g}_{k}": pax[f"{g}_{k}"] for g in ("arrived", "stayover", "checked_out") for k in ("adults", "children")},
	        "pax_by_rate_plan": [{"rate_plan": plan, **counts} for plan, counts in plans.items()]}


def room_charges(property, bd, *, billed_ahead=False):
	"""Signed postings (including corrects_row pairs) and voids known at this close."""
	from kamra import net_basis
	from kamra import revenue_basis as basis
	from kamra.ledger import _currency_places, _round_currency

	b = net_basis.for_property(property)
	places = _currency_places(property)
	service_date = "COALESCE(fc.stay_date,fc.posting_date)"
	date_filter = (
		"fc.posting_date=%(d)s AND " + service_date + ">%(d)s"
		if billed_ahead
		else service_date + "=%(d)s"
	)
	rows = frappe.db.sql("""
		SELECT rc.stay_date, rc.folio, rc.reservation,
		       COALESCE(NULLIF(rm.room_number, ''), rc.room_id) AS room,
		       rc.room_id,
		       rc.guest_name,
		       COALESCE(NULLIF(u.full_name, ''), rc.checked_in_by_id) AS checked_in_by,
		       rc.checked_in_by_id,
		       rc.standard_rate, rc.booked_rate, rc.source, rc.company,
		       COALESCE(NULLIF(rp.rate_plan_name, ''), rc.rate_plan_id) AS rate_plan,
		       rc.rate_plan_id,
		       rc.rate_category, rc.rack_variance_pct, rc._room_amount, rc._has_pkg,
		       rc.posted_rate, rc.adjustment, rc.net, rc.tax, rc.total, rc.billed_today,
		       rc.has_untaxed_charge
		FROM (
			SELECT COALESCE(fc.stay_date,fc.posting_date) AS stay_date, GROUP_CONCAT(DISTINCT f.name) AS folio,
			       r.name AS reservation, COALESCE(NULLIF(MAX(fc.share_room),''),r.room) AS room_id,
			       r.room AS order_room,
			       r.guest_name, r.checked_in_by AS checked_in_by_id, n.base_rate AS standard_rate, n.rate AS booked_rate,
			       r.source, r.company, r.rate_plan AS rate_plan_id, r.rate_category,
			       ROUND((n.rate - n.base_rate) / NULLIF(n.base_rate, 0), 4) AS rack_variance_pct,
			       SUM(fc.amount) AS _room_amount,
			       MAX(CASE WHEN fc.charge_type = 'Room' AND fc.idempotency_key LIKE 'pkg:%%'
			                THEN 1 ELSE 0 END) AS _has_pkg,
			       SUM(IF(fc.charge_type='Room', fc.amount, 0)) AS posted_rate,
			       SUM(IF(fc.charge_type='Rate Adjustment', fc.amount, 0)) AS adjustment,
			       SUM(""" + b.net + """) AS net,
			       SUM(""" + b.vat + """) AS tax,
			       SUM(fc.total) AS total,
			       SUM(IF(fc.posting_date=%(d)s, fc.total, 0)) AS billed_today,
			       MAX(fc.amount != 0 AND (""" + b.vat + """)=0) AS has_untaxed_charge
			FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
			LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of
			LEFT JOIN `tabTransaction Code` tc ON tc.name=fc.transaction_code
			LEFT JOIN `tabReservation` r ON r.name=COALESCE(NULLIF(fc.reservation,''),f.reservation)
			  AND r.property=f.property
			LEFT JOIN `tabReservation Night Rate` n ON n.parent=r.name AND n.stay_date=COALESCE(fc.stay_date,fc.posting_date)
			""" + b.joins + """
			WHERE f.property=%(p)s AND """ + date_filter + """
			  AND """ + basis.REVENUE_KIND + """ IN %(room_kinds)s
			  AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue','Payment')
			  AND IFNULL(fc.transaction_code, '') != '8900'
			  AND """ + basis.AS_OF_DATE + """
			GROUP BY COALESCE(r.name,f.name), COALESCE(fc.stay_date,fc.posting_date)
		) rc
		LEFT JOIN `tabRoom` rm ON rm.name = rc.room_id
		LEFT JOIN `tabRate Plan` rp ON rp.name = rc.rate_plan_id
		LEFT JOIN `tabUser` u ON u.name = rc.checked_in_by_id
		ORDER BY rc.order_room, rc.stay_date""",
		{"p": property, "d": bd, "room_kinds": basis.ROOM_REVENUE_TYPES, **b.params}, as_dict=True)
	from decimal import ROUND_HALF_UP, Decimal

	from kamra.packages import included_package_amounts

	pkg_res = [r["reservation"] for r in rows if r["_has_pkg"] and r["reservation"]]
	pkg_map = included_package_amounts(property, bd, billed_ahead=billed_ahead,
	                                   reservations=pkg_res)
	for row in rows:
		key = (row["reservation"], str(row["stay_date"]))
		inc_pkg = Decimal(str(pkg_map.get(key, 0))) if row.pop("_has_pkg") else Decimal(0)
		room_amount = Decimal(str(row.pop("_room_amount") or 0))
		row["included_package"] = _round_currency(inc_pkg, places)
		row["posting_variance"] = row["variance_pct"] = None
		if row["booked_rate"] is not None:
			booked = Decimal(str(row["booked_rate"]))
			diff = room_amount + inc_pkg - booked
			row["posting_variance"] = _round_currency(diff, places)
			if booked:
				pct = (Decimal(100) * diff / booked).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
				row["variance_pct"] = float(pct) or 0.0
		if b.mode != net_basis.STANDALONE:
			row["net"] = _round_currency(flt(row.get("net")), places)
			row["tax"] = _round_currency(flt(row.get("tax")), places)
	return rows


def pack_warnings(property, bd, pack, inclusive):
	from kamra import net_basis
	from kamra.business_date import get_business_date

	warnings = []
	day = getdate(bd)
	day_count, mtd_count = frappe.db.sql("""
		SELECT COUNT(CASE WHEN fc.posting_date=%(day)s THEN 1 END), COUNT(*)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabTransaction Code` tc ON tc.name=fc.transaction_code
		WHERE f.property=%(p)s AND fc.posting_date BETWEEN %(start)s AND %(day)s
		  AND fc.transaction_code='9100' AND COALESCE(tc.revenue_group,'') IN ('','Adjustment')
		  AND """ + STANDS_ON_ITS_DATE, {"p": property, "start": day.replace(day=1), "day": day})[0]
	if mtd_count:
		warnings.append({"code": "unallocated_9100", "severity": "warning",
		                 "message": _("Allowance lines have no department mapping"),
		                 "day_count": day_count, "mtd_count": mtd_count})
	stats = pack.get("statistics", {})
	history_flags = [stats.get("history_complete"), stats.get("supply", {}).get("history_complete")]
	history_flags.extend(period.get("supply", {}).get("history_complete")
	                     for period in pack.get("audit_report", {}).get("periods", [])[:2])
	known_flags = [flag for flag in history_flags if flag is not None]
	history = all(known_flags) if known_flags else None
	if history is None and day < getdate(get_business_date(property)):
		covered = frappe.db.sql("""
			SELECT COUNT(DISTINCT b.room) FROM `tabRoom Block` b
			JOIN `tabRoom` r ON r.name=b.room AND r.property=b.property
			WHERE b.property=%(p)s AND b.reason='Maintenance'
			  AND COALESCE(r.inventory_from_date,DATE(r.creation))<=%(day)s
			  AND b.from_date<=%(day)s AND b.to_date>%(day)s
			  AND (b.block_status='Active' OR (b.block_status='Released'
			       AND COALESCE(b.released_business_date,DATE(b.released_on))>%(day)s))
			""", {"p": property, "day": day})[0][0]
		history = covered >= max(1, pack.get("room_status", {}).get("out_of_order", 0))
	if history is False:
		warnings.append({"code": "ooo_history_incomplete", "severity": "warning",
		                 "message": _("Out-of-order room supply history is incomplete")})
	if inclusive and any(row["has_untaxed_charge"] for key in ("room_charges", "billed_ahead_room_charges")
	                     for row in pack.get(key, [])):
		warnings.append({"code": "no_room_vat", "severity": "info", "message": _("No VAT set on room charges")})
	b = net_basis.for_property(property)
	for w in b.warnings:
		warnings.append(dict(w))
	for w in net_basis.missing_si_warnings(property, bd, bd, b):
		warnings.append(dict(w))
	if any(row.get("warning") == "KMR-COF-001" for row in pack.get("checked_out_settlements") or []):
		warnings.append({"code": "KMR-COF-001", "severity": "warning",
		                 "message": _("Checked-out folio totals do not reconcile")})
	tax_det = pack.get("tax_determination") or {}
	pms_rows = pack.get("pms_sales_by_type") or []
	if tax_det.get("status") == "unresolved" or any(r.get("tax_status") == "unresolved" for r in pms_rows if isinstance(r, dict)):
		error_codes = [c for c in (tax_det.get("error_codes") or []) if c]
		if not error_codes:
			error_codes = ["KMR-NA-TAX-001"]
		for code in error_codes:
			if not any(w.get("code") == code for w in warnings):
				warnings.append({
					"code": code,
					"severity": "warning",
					"message": _("Tax breakdown could not be determined for all PMS charges; Net and VAT are withheld."),
					"unresolved_count": int(tax_det.get("unresolved_count") or 0),
					"unresolved_gross": tax_det.get("unresolved_gross"),
				})
	return warnings


def checked_out_settlements(property, bd):
	from decimal import Decimal

	from kamra import audit_report, net_basis
	from kamra import revenue_basis as basis
	from kamra.ledger import _currency_places, _round_currency

	b = net_basis.for_property(property)
	places = _currency_places(property)
	has_si_field = frappe.get_meta("Folio").has_field("sales_invoice")
	si_expr = "f.sales_invoice" if has_si_field else "NULL"
	has_source_ref = frappe.get_meta("Folio Charge").has_field("source_ref")
	native_transfer = (
		"EXISTS (SELECT 1 FROM `tabPOS Order` bill WHERE bill.property=f.property AND "
		+ audit_report._native_bill_match()
		+ ")"
	)
	is_transfer = (
		"(IFNULL(fc.source_ref,'')!='' OR IFNULL(orig.source_ref,'')!='' OR " + native_transfer + ")"
		if has_source_ref
		else native_transfer
	)
	is_opening = "(fc.charge_type='Opening Balance' OR IFNULL(fc.transaction_code,'')='8900')"
	is_tip = "(fc.charge_type='Outlet Tip' OR IFNULL(fc.transaction_code,'')='9300')"
	is_levy = "(fc.charge_type='Room Levy')"
	is_nonrev = "(IFNULL(tc.txn_type,'') IN ('Non-Revenue','Payment'))"
	is_room = "(" + basis.REVENUE_KIND + " IN %(room_kinds)s)"
	is_discount = "(" + basis.REVENUE_KIND + "='Allowance' OR fc.charge_type IN ('Allowance','Discount'))"
	pms_rev_cond = (
		"fc.name IS NOT NULL AND NOT " + is_opening
		+ " AND NOT " + is_tip
		+ " AND NOT " + is_transfer
		+ " AND NOT " + is_levy
		+ " AND NOT " + is_nonrev
	)
	derived_vat = "COALESCE(SUM(CASE WHEN " + pms_rev_cond + " THEN " + b.vat + " ELSE 0 END), 0)"
	if b.mode == net_basis.STANDALONE:
		tax_expr = "COALESCE(f.tax_total, 0)"
	elif b.mode == net_basis.BRIDGE_UNDETERMINED:
		tax_expr = "0"
	elif b.joins:
		tax_expr = "CASE WHEN f.status='Closed' AND nb_si.name IS NOT NULL THEN COALESCE(f.tax_total, 0) ELSE " + derived_vat + " END"
	else:
		tax_expr = derived_vat

	rows = frappe.db.sql("""
		SELECT r.name AS reservation,
		       COALESCE(NULLIF(rm.room_number, ''), r.room) AS room,
		       r.room AS room_id,
		       r.guest_name, r.check_in_date AS arrival,
		       COALESCE(r.check_out_business_date,r.check_out_date) AS departure,
		       IFNULL(r.is_day_use, 0) AS is_day_use,
		       f.name,
		       COALESCE(NULLIF(f.invoice_number, ''), """ + si_expr + """) AS invoice_number,
		       COALESCE(f.grand_total, 0) AS total_charged,
		       """ + tax_expr + """ AS tax, f.balance, f.payments_total AS payment,
		       COALESCE(SUM(CASE WHEN """ + pms_rev_cond + " AND " + is_room + " THEN " + b.net + """ ELSE 0 END), 0) AS room_revenue,
		       COALESCE(SUM(CASE WHEN """ + pms_rev_cond + " AND " + is_room + " AND fc.charge_type='Room' THEN " + b.net + """ ELSE 0 END), 0) AS room_revenue_base,
		       COALESCE(SUM(CASE WHEN """ + pms_rev_cond + " AND " + is_room + " AND fc.charge_type='Rate Adjustment' THEN " + b.net + """ ELSE 0 END), 0) AS adjustment,
		       COALESCE(SUM(CASE WHEN """ + pms_rev_cond + " AND NOT " + is_room + " AND " + is_discount + " THEN " + b.net + """ ELSE 0 END), 0) AS discount,
		       COALESCE(SUM(CASE WHEN """ + pms_rev_cond + " AND NOT " + is_room + " AND NOT " + is_discount + " THEN " + b.net + """ ELSE 0 END), 0) AS extras,
		       COALESCE(SUM(CASE WHEN fc.name IS NOT NULL AND NOT """ + is_opening + " AND NOT " + is_tip + " AND NOT " + is_transfer + " AND " + is_levy + """ THEN fc.amount ELSE 0 END), 0) AS levy,
		       COALESCE(SUM(CASE WHEN fc.name IS NOT NULL AND NOT """ + is_opening + " AND NOT " + is_tip + " AND " + is_transfer + """ THEN fc.amount ELSE 0 END), 0) AS outlet_transfers,
		       COALESCE(SUM(CASE WHEN fc.name IS NOT NULL AND NOT """ + is_opening + " AND " + is_tip + """ THEN fc.amount ELSE 0 END), 0) AS tips,
		       COALESCE(SUM(CASE WHEN fc.name IS NOT NULL AND """ + is_opening + """ THEN fc.amount ELSE 0 END), 0) AS opening,
		       COALESCE(SUM(CASE WHEN fc.name IS NOT NULL AND NOT """ + is_opening + " AND NOT " + is_tip + " AND NOT " + is_transfer + " AND NOT " + is_levy + " AND " + is_nonrev + """ THEN fc.amount ELSE 0 END), 0) AS other
		FROM `tabReservation` r
		LEFT JOIN `tabRoom` rm ON rm.name = r.room
		LEFT JOIN `tabFolio` f ON f.reservation=r.name AND f.property=r.property
		  AND NOT (f.folio_type='Group' AND IFNULL(f.group_booking,'')!='')
		LEFT JOIN `tabFolio Charge` fc ON fc.parent=f.name
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of
		LEFT JOIN `tabTransaction Code` tc ON tc.name=fc.transaction_code
		""" + b.joins + """
		WHERE r.status='Checked Out' AND r.property=%(p)s AND COALESCE(r.check_out_business_date,r.check_out_date)=%(d)s
		GROUP BY r.name, f.name ORDER BY r.room, f.name""",
		{"p": property, "d": bd, "room_kinds": basis.ROOM_REVENUE_TYPES,
		 "order_pattern": audit_report._ORDER_PATTERN, **b.params}, as_dict=True)
	project_settlement_balances([r for r in rows if r.name], property)
	minor_unit = Decimal(1).scaleb(-places)
	half_unit = minor_unit / Decimal(2)
	component_fields = (
		"room_revenue", "discount", "extras", "levy", "tax",
		"outlet_transfers", "tips", "opening", "other",
	)
	money_fields = (
		"room_revenue", "room_revenue_base", "adjustment", "discount", "extras",
		"levy", "tax", "outlet_transfers", "tips", "opening", "other", "total_charged",
	)
	for row in rows:
		nights = (getdate(row.departure) - getdate(row.arrival)).days
		row["nights"] = nights
		row["stay_type"] = "day_use" if row.pop("is_day_use", 0) and nights == 0 else "overnight"
		raw_components_sum = sum((Decimal(str(row.get(k) or 0)) for k in component_fields), Decimal(0))
		raw_variance = Decimal(str(row.get("total_charged") or 0)) - raw_components_sum
		raw_room_eq_parts = abs(
			Decimal(str(row.get("room_revenue") or 0))
			- (Decimal(str(row.get("room_revenue_base") or 0)) + Decimal(str(row.get("adjustment") or 0)))
		) < half_unit
		for field in money_fields:
			row[field] = _round_currency(flt(row.get(field)), places)
		components_sum = sum((Decimal(str(row[k])) for k in component_fields), Decimal(0))
		residual = Decimal(str(row["total_charged"])) - components_sum
		if residual and abs(raw_variance) < half_unit:
			pms_buckets = [k for k in ("room_revenue", "extras", "discount") if Decimal(str(row[k])) != 0]
			if pms_buckets:
				dominant = max(pms_buckets, key=lambda k: abs(Decimal(str(row[k]))))
				row[dominant] = _round_currency(Decimal(str(row[dominant])) + residual, places)
				if dominant == "room_revenue" and raw_room_eq_parts:
					sub_buckets = [k for k in ("room_revenue_base", "adjustment") if Decimal(str(row[k])) != 0]
					if sub_buckets:
						sub_dom = max(sub_buckets, key=lambda k: abs(Decimal(str(row[k]))))
						sub_residual = Decimal(str(row["room_revenue"])) - (
							Decimal(str(row["room_revenue_base"])) + Decimal(str(row["adjustment"]))
						)
						row[sub_dom] = _round_currency(Decimal(str(row[sub_dom])) + sub_residual, places)
				components_sum += residual
		row["identity_variance"] = _round_currency(Decimal(str(row["total_charged"])) - components_sum, places)
		if abs(Decimal(str(row["identity_variance"]))) >= minor_unit:
			row["warning"] = "KMR-COF-001"
	return rows


def _desk_receipts(property, bd):
	from kamra.pricing import property_currency

	payments = frappe.db.sql("""
		SELECT fp.name AS receipt, fp.parent AS folio, fp.reference, fp.mode, fp.payment_kind, fp.posting_date,
		       posting.posted_by, posting.posted_at, posting.session, COALESCE(NULLIF(fp.currency,''),%s) AS currency,
		       fp.fx_amount, fp.exchange_rate, fp.amount AS home_amount
		FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
		LEFT JOIN `tabFolio Ledger Entry` posting ON posting.name=(
		    SELECT le.name FROM `tabFolio Ledger Entry` le WHERE le.property=f.property
		      AND le.folio=fp.parent AND le.source_name=fp.name
		      AND le.source_doctype IN ('Folio Payment','Security Deposit Refund')
		    ORDER BY le.creation, le.name LIMIT 1)
		WHERE f.property=%s AND fp.posting_date=%s AND IFNULL(fp.transfer_group_key,'')=''
		ORDER BY fp.creation, fp.name""", (property_currency(property), property, bd), as_dict=True)
	# Receipt references need not be unique. Consume each till posting just
	# once within the ledger-linked session, even for equal cash amounts.
	till_users = defaultdict(list)
	for session, folio, mode, amount, reference, actor in frappe.db.sql("""
		SELECT session, folio, mode, amount, reference, posted_by FROM `tabCashier Transaction`
		WHERE property=%s AND business_date=%s AND IFNULL(folio,'')!=''
		  AND IFNULL(pos_order,'')='' AND kind IN ('Payment','Refund')
		ORDER BY creation DESC, name DESC""", (property, bd)):
		till_users[(session, folio, mode, amount, reference or "")].append(actor)
	for payment in payments:
		actors = till_users[(payment.session, payment.folio, payment.mode, payment.home_amount, payment.reference or "")]
		payment.received_by = actors.pop() if actors else payment.posted_by
	return payments


def cashier_breakdown(property, bd, sessions, collections):
	"""Attribute posted collections to users; retain differences from expected shift tenders."""
	from kamra.collection_basis import _desk_rows
	from kamra.erp_books import erp_pos_url
	from kamra.ledger import _currency_places, _round_currency

	places = _currency_places(property)
	opening_names = {row.name for row in _desk_rows(property, bd, bd) if row.get("opening_original")}
	desk = [
		{"user": r.received_by, "mode": r.mode, "amount": r.home_amount}
		for r in _desk_receipts(property, bd)
		if r.receipt not in opening_names
	]
	native = frappe.db.sql("""
		SELECT posted_by AS user, outlet, mode, SUM(amount) AS amount FROM `tabCashier Transaction`
		WHERE property=%s AND business_date=%s AND IFNULL(pos_order,'')!='' AND kind IN ('Payment','Refund')
		GROUP BY posted_by, outlet, mode""", (property, bd), as_dict=True) if not erp_pos_url() else []
	internal = {(r.get("outlet"), r["mode"]) for r in collections["transfers"] if r.get("outlet") or r.get("is_direct_bill")}
	rows = [r for r in [*desk, *native] if (r.get("outlet"), r["mode"]) not in internal]
	for shift in sessions:
		if not shift.get("source"):
			continue
		modes = shift.get("payment_modes") or [
			{"mode": label, "expected": shift[k]} for k, label in
			(("cash", "Cash"), ("card", "Card"), ("upi", "Instant payments"), ("other", "Other")) if shift[k]]
		from kamra.masters import payment_tender_type
		# Older mode rows only report a shift-level cash opening. Deduct it once.
		opening = shift["opening_float"] if shift.get("payment_modes") else 0
		for mode in modes:
			if (shift["outlet"], mode["mode"]) in internal:
				continue
			cash_mode = payment_tender_type(mode["mode"], property) == "Cash"
			float_amount = mode.get("opening_amount")
			if float_amount is None:
				float_amount = opening if cash_mode else 0
			if cash_mode:
				opening = max(0, opening - float_amount)
			rows.append({"user": shift["user"], "mode": mode["mode"], "amount": mode["expected"] - float_amount})
	users, modes = defaultdict(float), defaultdict(float)
	for row in rows:
		users[row["user"]] += flt(row["amount"])
		modes[row["mode"]] += flt(row["amount"])
	posted = {m["mode"]: m["total"] for m in collections["modes"]}
	return {
		"cashier_collections_by_mode": [
			{"mode": mode, "amount": posted.get(mode, 0), "attributed": _round_currency(modes[mode], places),
			 "difference": _round_currency(posted.get(mode, 0) - modes[mode], places)}
			for mode in sorted(posted.keys() | modes.keys())],
		"cashier_collections_by_user": [{"user": user, "amount": _round_currency(total, places)}
		                               for user, total in users.items()],
	}


def pms_sales_by_type(
	property,
	start,
	end,
	*,
	refs=None,
	include_folios: bool = False,
	as_of_date=None,
	return_meta: bool = False,
):
	"""Net includes signed discounts and adjustments. Levy and VAT are separate.

	On ERP-bridged properties, queries ``hospitality_kamra.audit_tax_breakdown``
	for authoritative 3-tier per-charge tax determination (Tier 1a Sales Invoice ->
	Tier 1b HRR Journal Entry -> Tier 2 ERP Tax Rule + Item Tax Template), fails
	closed on unresolved lines (ADR-0058), conserves ``net + vat + levy == gross``
	in ``Decimal``, and includes closed-bill credit notes.
	"""
	from kamra import audit_report, audit_tax_basis, credit_note_basis, erp_bridge, net_basis
	from kamra import revenue_basis as basis
	from kamra.ledger import _currency_places, _round_currency
	from kamra.manager_period import STATUS_AT_POSTING

	if refs is None:
		refs = audit_report._outlet_data(property, start, end)["folio_source_refs"]
	places = _currency_places(property)
	is_allowance = basis.REVENUE_KIND + "='Allowance' OR fc.charge_type IN ('Allowance','Discount')"
	type_case = (
		"CASE "
		"WHEN " + is_allowance + " THEN 'allowance' "
		"WHEN fc.charge_type='Early Check-in' OR COALESCE(orig.description,fc.description)='Early Check-In Fee' THEN 'early_checkin' "
		"WHEN fc.charge_type='Late Checkout' THEN 'late_checkout' "
		"WHEN COALESCE(orig.description,fc.description) LIKE 'No-show charge (%%' THEN 'no_show' "
		"WHEN COALESCE(orig.description,fc.description) LIKE 'Cancellation fee (%%' THEN 'cancellation' "
		"WHEN " + basis.REVENUE_KIND + " IN ('Room','Rate Adjustment','Room Levy') THEN "
		"  CASE " + STATUS_AT_POSTING + " "
		"    WHEN 'No Show' THEN 'no_show' "
		"    ELSE IF(r.is_day_use=1,'day_use','room') END "
		"ELSE 'incidental' END"
	)

	if erp_bridge.is_bridge_active():
		as_of = str(as_of_date or end)
		raw_rows = frappe.db.sql(
			"""
			SELECT fc.name, fc.parent AS folio,
			       COALESCE(NULLIF(rm.room_number, ''), r.room, '') AS room,
			       COALESCE(NULLIF(r.guest_name, ''), f.guest_name, '') AS guest_name,
			       fc.posting_date, fc.charge_type,
			       """ + type_case + """ AS type,
			       fc.amount, IFNULL(fc.gst_amount, 0) AS gst_amount,
			       IF(""" + is_allowance + """, 1, 0) AS is_allowance,
			       IF(""" + basis.REVENUE_KIND + """='Rate Adjustment', 1, 0) AS is_rate_adjustment,
			       fc.reversal_of, fc.corrects_row,
			       orig.posting_date AS orig_posting_date
			""" + audit_report._FOLIO_JOINS + """
			LEFT JOIN `tabReservation` r ON r.property=f.property
			  AND r.name=COALESCE(NULLIF(fc.reservation,''), f.reservation)
			LEFT JOIN `tabRoom` rm ON rm.name=r.room
			""" + audit_report._EARNED_FILTER + audit_report._folio_revenue_origin() + audit_report._exclude_refs(refs) + """
			  AND fc.charge_type!='Opening Balance' AND IFNULL(fc.transaction_code,'')!='8900'
			ORDER BY fc.posting_date, fc.name""",
			{"p": property, "s": start, "e": end, "refs": tuple(refs), "order_pattern": audit_report._ORDER_PATTERN},
			as_dict=True,
		)
		prop = frappe.get_cached_doc("Property", property)
		levy_taxable = int(prop.get("room_levy_taxable") if prop.get("room_levy_taxable") is not None else 0)
		levy_label = prop.get("room_levy_label") or _("Room levy")
		breakdown = audit_tax_basis.fetch_tax_breakdown(
			property, as_of, [str(r["name"]) for r in raw_rows]
		)
		breakdown.setdefault("room_levy_taxable", levy_taxable)
		breakdown.setdefault("room_levy_label", levy_label)
		resolved = audit_tax_basis.resolve_charge_lines(
			raw_rows, breakdown, places, room_levy_taxable=levy_taxable
		)
		closed_cns = credit_note_basis.closed_bill_allowances(property, start, end)
		rows, meta = audit_tax_basis.aggregate_pms_sales_by_type(
			resolved, closed_cns, places, breakdown=breakdown, include_folios=include_folios
		)
		return (rows, meta) if return_meta else rows

	b = net_basis.for_property(property)
	vat_expr = (
		b.vat
		if b.mode == net_basis.STANDALONE
		else "IF(fc.charge_type='Room Levy', IFNULL(fc.gst_amount,0), " + b.vat + ")"
	)
	rows = frappe.db.sql("""
		SELECT """ + type_case + """ AS type,
		  SUM(IF(fc.charge_type='Room Levy', 0, """ + b.net + """)) AS net,
		  SUM(""" + vat_expr + """) AS vat,
		  SUM(IF(fc.charge_type='Room Levy', fc.amount, 0)) AS levy,
		  SUM(IF(""" + is_allowance + """, """ + b.net + """, 0)) AS discount,
		  SUM(IF(""" + basis.REVENUE_KIND + """='Rate Adjustment', """ + b.net + """, 0)) AS adjustment,
		  SUM(fc.amount + IFNULL(fc.gst_amount,0)) AS gross
		""" + audit_report._FOLIO_JOINS + """
		LEFT JOIN `tabReservation` r ON r.property=f.property
		  AND r.name=COALESCE(NULLIF(fc.reservation,''), f.reservation)
		""" + b.joins + audit_report._EARNED_FILTER + audit_report._folio_revenue_origin() + audit_report._exclude_refs(refs) + """
		  AND fc.charge_type!='Opening Balance' AND IFNULL(fc.transaction_code,'')!='8900'
		GROUP BY type ORDER BY type""",
		{"p": property, "s": start, "e": end, "refs": tuple(refs),
		 "order_pattern": audit_report._ORDER_PATTERN, **b.params}, as_dict=True)
	for row in rows:
		row["tax_status"] = "standalone"
		if b.mode != net_basis.STANDALONE:
			for col in ("net", "vat", "levy", "discount", "adjustment", "gross"):
				row[col] = _round_currency(flt(row.get(col)), places)
	closed_cns = credit_note_basis.closed_bill_allowances(property, start, end)
	if closed_cns:
		cn_net = _round_currency(sum(flt(c["net"]) for c in closed_cns), places)
		cn_vat = _round_currency(sum(flt(c["vat"]) for c in closed_cns), places)
		if cn_net or cn_vat:
			rows.append(frappe._dict({
				"type": "credit_note",
				"tax_status": "standalone",
				"net": cn_net,
				"vat": cn_vat,
				"levy": 0.0,
				"discount": cn_net,
				"adjustment": 0.0,
				"gross": _round_currency(cn_net + cn_vat, places),
			}))
			rows.sort(key=lambda r: r["type"])
	meta = {
		"version": 2,
		"as_of_date": str(as_of_date or end),
		"status": "standalone",
		"mode": "standalone",
		"property_template": None,
		"property_tax_label": None,
		"property_tax_rate": None,
		"inclusive": 0,
		"room_levy_taxable": 0,
		"room_levy_label": _("Room levy"),
		"posted_gross": 0.0,
		"estimated_gross": 0.0,
		"unresolved_gross": 0.0,
		"unresolved_count": 0,
		"error_codes": [],
		"disclosure_text": "",
	}
	return (rows, meta) if return_meta else rows


def period_receipt_currencies(property, start, end, collection_modes):
	from kamra.masters import payment_tender_types
	from kamra.pricing import property_currency
	modes = payment_tender_types(property, include_disabled=True)
	home = property_currency(property)
	rows = frappe.db.sql("""
		SELECT fp.mode, COALESCE(NULLIF(fp.currency,''),%s) AS currency,
		       SUM(COALESCE(NULLIF(fp.fx_amount,0), fp.amount)) AS fx_amount, SUM(fp.amount) AS home_amount
		FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
		WHERE f.property=%s AND fp.posting_date BETWEEN %s AND %s AND IFNULL(fp.transfer_group_key,'')=''
		GROUP BY fp.mode, COALESCE(NULLIF(fp.currency,''),%s)
		ORDER BY fp.mode, currency""", (home, property, start, end, home), as_dict=True)
	rows = [row for row in rows if modes.get(row.mode) != "Company Credit"]
	# Outlet summaries record home amounts, without the original tender currency.
	for mode in collection_modes:
		if mode["outlets"]:
			rows.append({"mode": mode["mode"], "currency": home, "home_amount": mode["outlets"],
			             "source": "outlets"})
	return rows


def _user_full_names(user_ids) -> dict[str, str]:
	ids = sorted({u for u in user_ids if u})
	if not ids:
		return {}
	return {
		name: full_name
		for name, full_name in frappe.db.sql(
			"SELECT name, full_name FROM `tabUser` WHERE name IN %s", (tuple(ids),)
		)
		if full_name
	}


def receipt_detail(property, bd):
	from decimal import Decimal
	from kamra.masters import payment_tender_type

	rows = _desk_receipts(property, bd)
	credit = {mode for mode in {r.mode for r in rows} if payment_tender_type(mode, property) == "Company Credit"}
	rows = [r for r in rows if r.mode not in credit]
	names = _user_full_names(u for r in rows for u in (r.posted_by, r.received_by))
	cashier, currency, tendered = defaultdict(Decimal), defaultdict(Decimal), defaultdict(Decimal)
	for row in rows:
		posted_id = row.posted_by
		received_id = row.received_by
		row["posted_by_id"] = posted_id
		row["received_by_id"] = received_id
		row["posted_by"] = names.get(posted_id) or posted_id
		row["received_by"] = names.get(received_id) or received_id
		amount = Decimal(str(row.home_amount))
		cashier[received_id, row.mode] += amount
		key = (row.mode, row.currency)
		currency[key] += amount
		tendered[key] += Decimal(str(row.fx_amount or amount))
	return {"receipts": rows,
	        "by_cashier_tender": [{"posted_by": names.get(user_id) or user_id, "posted_by_id": user_id,
	                               "mode": mode, "home_amount": float(total)}
	                              for (user_id, mode), total in cashier.items()],
	        "by_tender_currency": [{"mode": mode, "currency": curr, "fx_amount": float(tendered[mode, curr]),
	                                "home_amount": float(total)} for (mode, curr), total in currency.items()]}


_TILL_BUCKETS = {"cash": "Cash", "card": "Card", "upi": "Instant payments", "other": "Other"}


def _native_till_expectations(property, bd, sessions, transfers, category):
	"""Use the stored drawer totals. A shared desk till can also contain non-POS receipts."""
	from kamra.ledger import home_currency

	shifts = [s for s in sessions if s["status"] in ("Open", "Closed")]
	assigned_outlets = {s["session"]: s.get("outlet") for s in shifts if s.get("session")}
	home = home_currency(property)
	excluded = defaultdict(float)
	sale_outlets = defaultdict(set)
	pos = defaultdict(lambda: defaultdict(float))
	activity = frappe.db.sql("""
		SELECT t.session, COALESCE(NULLIF(o.outlet,''),t.outlet), t.mode, t.business_date=%(bd)s AS on_day,
		       IFNULL(t.pos_order,'')!='' AS is_pos, t.kind, t.currency, IFNULL(t.fx_amount,0)!=0 AS fx,
		       o.status='Delivered' AND o.paid=1 AND o.nc=0 AND
		       COALESCE(o.business_date,DATE(o.creation))=%(bd)s AS day_sale, SUM(t.amount)
		FROM `tabCashier Transaction` t LEFT JOIN `tabPOS Order` o
		  ON o.name=t.pos_order AND o.property=t.property
		WHERE t.property=%(p)s AND t.session IN %(sessions)s AND t.kind IN ('Payment','Refund','Exchange')
		GROUP BY t.session, COALESCE(NULLIF(o.outlet,''),t.outlet), t.mode, on_day, is_pos, t.kind, t.currency, fx, day_sale
		""", {"p": property, "bd": bd, "sessions": tuple(assigned_outlets)}) if assigned_outlets else []
	for session, outlet, mode, on_day, is_pos, kind, currency, fx, day_sale, amount in activity:
		outlet = outlet or assigned_outlets[session] or "Unassigned"
		if is_pos:
			sale_outlets[session].add(outlet)
		bucket = category(mode)
		# Foreign cash is held in its own drawer, outside native system_cash.
		if bucket == "Foreign Cash" or (bucket == "Cash" and kind != "Exchange" and (fx or currency not in (home, "", None))):
			continue
		if is_pos and on_day and (outlet, mode) not in transfers:
			# Only receipts for sales in the day summary can be allocated from its direct tenders.
			pos[session, bucket][outlet] += flt(amount) if day_sale else 0
		else:
			excluded[session, bucket] += flt(amount)

	for shift in shifts:
		session = shift.get("session")
		assigned = shift.get("outlet")
		if not any((session, bucket) in pos for bucket in _TILL_BUCKETS.values()) and (
				not assigned or str(shift.get("business_date", bd)) != str(bd)):
			continue
		outlets = sale_outlets[session]
		outlet = "Shared till" if len(outlets) > 1 else next(iter(outlets), assigned or "Unassigned")
		for field, bucket in _TILL_BUCKETS.items():
			amount = flt(shift.get(field)) - excluded[session, bucket]
			movement = pos.get((session, bucket), {})
			if amount or movement:
				yield session, outlet, bucket, amount, movement


def _till_reconciliation(property, bd, tenders, sessions, integrated, places, *, applicable=True):
	from functools import lru_cache
	from kamra.ledger import _round_currency
	from kamra.localization import instant_payment_modes, pack_for
	from kamra.masters import payment_tender_type

	instant = set(instant_payment_modes(pack_for(property), property))

	@lru_cache(maxsize=None)
	def category(mode):
		tender = payment_tender_type(mode, property)
		if tender in ("Cash", "Card", "Foreign Cash"):
			return tender
		return "Instant payments" if tender == "Instant" or mode in instant else "Other"

	aggregate = {s["outlet"] for s in sessions if not s.get("payment_modes")}
	def group(outlet, mode):
		return (outlet or "Unassigned", category(mode) if applicable and (not integrated or outlet in aggregate) else mode or "Other")

	direct, expected = defaultdict(float), defaultdict(float)
	transfers = set()
	for row in tenders:
		if row["is_room_charge"] or row["is_direct_bill"]:
			transfers.add((row["outlet"], row["mode"]))
		else:
			direct[group(row["outlet"], row["mode"])] += row["amount"]
	session_rows = []
	if integrated:
		for shift in sessions:
			outlet = shift["outlet"]
			modes = shift.get("payment_modes")
			if not modes:
				for field, bucket in _TILL_BUCKETS.items():
					if shift.get(field):
						expected[outlet, bucket] += shift[field]
				continue
			opening = shift.get("opening_float", 0)
			for row in modes:
				mode = row["mode"]
				if (outlet, mode) in transfers:
					continue
				cash = category(mode) == "Cash"
				float_amount = row.get("opening_amount", opening if cash else 0)
				expected[group(outlet, mode)] += row["expected"] - float_amount
				if cash:
					opening = max(0, opening - float_amount)
	elif applicable:
		for session, outlet, mode, amount, movement in _native_till_expectations(property, bd, sessions, transfers, category):
			collected = sum(movement.values())
			session_rows.append({"outlet": outlet, "session": session, "mode": mode,
			                    "mode_breakdown_unverified": True, "direct_tenders": _round_currency(collected, places),
			                    "expected": _round_currency(amount, places),
			                    "difference": _round_currency(collected - amount, places)})
			# Leave sales without a matching session in the outlet totals.
			for source, value in movement.items():
				key = (source, mode)
				direct[key] -= value
				if not _round_currency(direct[key], places):
					del direct[key]
	rows = [{"outlet": outlet, "mode": mode, "mode_breakdown_unverified": applicable and (not integrated or outlet in aggregate),
	         "direct_tenders": _round_currency(direct[outlet, mode], places),
	         "expected": _round_currency(expected[outlet, mode], places) if applicable else None,
	         "difference": _round_currency(direct[outlet, mode] - expected[outlet, mode], places) if applicable else None}
	        for outlet, mode in sorted(direct.keys() | expected.keys())]
	return rows + session_rows


def _native_bill_differences(property, bd, postings, places):
	"""A mixed native bill can legitimately post several transaction-code lines."""
	from kamra.ledger import _round_currency

	amounts = defaultdict(float)
	for row in postings:
		amounts[row["bill_no"]] += row["amount"]
	result = []
	for bill, outlet, amount in frappe.db.sql("""
		SELECT name, outlet, order_total FROM `tabPOS Order`
		WHERE property=%s AND COALESCE(business_date, DATE(creation))=%s
		  AND status='Delivered' AND paid=0 AND nc=0 AND IFNULL(reservation,'')!=''
		ORDER BY name""", (property, bd)):
		difference = _round_currency(flt(amount) - amounts[bill], places)
		if difference:
			result.append({"reference": bill, "outlet": outlet, "reason": "folio_mismatch",
			               "expected": flt(amount), "posted": amounts[bill], "difference": difference})
	return result


def _room_posting_mismatches(property, bd, summary, postings, integrated, places):
	from kamra.ledger import _round_currency
	from hashlib import sha256

	mismatches = []
	refs = set(summary["folio_source_refs"])
	candidates = set(refs)
	posted = defaultdict(list)
	if integrated:
		for row in postings:
			candidates.add(row.get("source_ref") or row["name"])
		if candidates and frappe.get_meta("Folio Charge").has_field("source_ref"):
			for ref, charge, folio, total in frappe.db.sql("""
				SELECT fc.source_ref, fc.name, fc.parent, fc.total FROM `tabFolio Charge` fc
				JOIN `tabFolio` f ON f.name=fc.parent WHERE f.property=%s AND fc.posting_date=%s
				  AND fc.source_ref IN %s AND """ + STANDS_ON_ITS_DATE, (property, bd, tuple(candidates))):
				posted[ref].append({"charge": charge, "folio": folio, "amount": flt(total)})

	by_outlet = defaultdict(float)
	for row in postings:
		key = row["name"] if integrated else row["bill_no"]
		amount = row["amount"]
		by_outlet[row["outlet"] if integrated else row["outlet_id"]] += amount
		if integrated:
			ref = row.get("source_ref") or key
			if ref not in posted and not row.get("source_ref"):
				hashed = "SALE-" + sha256(key.encode()).hexdigest()
				if hashed in refs or hashed in posted:
					ref = hashed
			matches = posted.pop(ref, [])
			refs.discard(ref)
			matched = (len(matches) == 1 and matches[0]["folio"] == row["folio"]
			           and not _round_currency(matches[0]["amount"] - amount, places))
			row["folio_charge"] = matches[0]["charge"] if matched else None
			if not matched or row["mismatch"]:
				mismatches.append({"reference": key, "folio": row["folio"], "amount": amount,
				                   "folio_charges": matches,
				                   "difference": _round_currency(amount - sum(m["amount"] for m in matches), places),
				                   "reason": "folio_mismatch"})
		elif row["room_mismatch"]:
			mismatches.append({"reference": key, "folio": row["folio"], "reason": "room_mismatch"})

	if not integrated:
		mismatches.extend(_native_bill_differences(property, bd, postings, places))
	for ref in sorted(refs):
		mismatches.append({"reference": ref, "reason": "posting_missing", "folio_charges": posted.get(ref, [])})
	# The provider reports only the guest overage in to_rooms.
	expected = {r["outlet"]: r["to_rooms"] for r in summary["outlets"]}
	for outlet in sorted(by_outlet.keys() | expected.keys()):
		difference = _round_currency(expected.get(outlet, 0) - by_outlet[outlet], places)
		if difference:
			mismatches.append({"outlet": outlet, "reference": None, "reason": "room_transfer_difference",
			                   "expected": expected.get(outlet, 0), "posted": by_outlet[outlet],
			                   "difference": difference})
	return mismatches


def pos_audit(property, bd, pack):
	from kamra import audit_report, outlet_checks
	from kamra.cashier import tills_required
	from kamra.erp_books import erp_pos_url
	from kamra.ledger import _currency_places, _round_currency

	integrated = bool(erp_pos_url())
	summary = audit_report._outlet_data(property, bd, bd)
	warnings = [summary["outlet_warning"]] if summary.get("outlet_warning") else []
	controls = None
	if integrated:
		def read(reader):
			rows, warning = outlet_checks.read_outlet_report(reader, property, bd)
			if rows is None:
				warnings.append(warning or outlet_checks.outlet_warning(reader.__name__ + "_missing"))
			return rows or []
		sessions = read(outlet_checks.outlet_cashier_sessions)
		postings = [dict(row) for row in read(outlet_checks.outlet_room_postings)]
		controls = outlet_checks.outlet_controls(property, bd, bd)
		if controls is None:
			controls = outlet_checks.outlet_warning("controls_provider_missing")
	else:
		sessions = pack["cashier_sessions"]
		postings = pack["revenue_centres"]["day"]["room_postings"]
	tenders = summary.get("payments_by_mode", [])
	places = _currency_places(property)
	applicable = integrated or bool(sessions) or tills_required(property)
	tills = _till_reconciliation(property, bd, tenders, sessions, integrated, places, applicable=applicable)
	variance = [r for r in tills if r["difference"]]
	mismatches = _room_posting_mismatches(property, bd, summary, postings, integrated, places)
	house = summary.get("direct_postings", [])
	parties = {r["party"] for r in house if r.get("party") and not r.get("customer_group")}
	groups = {}
	if parties and frappe.db.exists("DocType", "Customer"):
		groups = dict(frappe.get_all("Customer", filters={"name": ["in", list(parties)]},
		                             fields=["name", "customer_group"], as_list=True, limit_page_length=0))
	by_group = defaultdict(list)
	for row in house:
		by_group[row.get("customer_group") or groups.get(row.get("party")) or "Unclassified"].append(row)
	saved_sessions = pack.get("cashier_sessions") or sessions
	count_discrepancies = []
	for session in saved_sessions:
		if session.get("status") != "Closed":
			continue
		for mode in session.get("payment_modes") or []:
			if mode.get("counted") is None:
				continue
			difference = mode.get("difference")
			counted, expected = mode["counted"], mode.get("expected")
			if all(isinstance(value, (int, float)) and isfinite(value) for value in (counted, expected)):
				difference = counted - expected
			elif difference is None:
				continue
			difference = _round_currency(difference, places)
			if difference:
				count_discrepancies.append({**mode, "session": session.get("session"), "difference": difference})
	uncounted = [
		{"session": session.get("session"), "currency": drawer.get("currency")}
		for session in saved_sessions if session.get("status") == "Closed"
		for drawer in session.get("foreign_drawers") or []
		if flt(drawer.get("expected_fx")) and drawer.get("counted_fx") is None
	]

	def short_or_over(session):
		if session.get("status") != "Closed":
			return False
		counted, expected = session.get("counted_cash"), session.get("expected_cash")
		difference = flt(counted) - flt(expected) if counted is not None and expected is not None else 0
		return (difference != 0 or flt(session.get("variance")) != 0
		        or any(flt(d.get("variance_fx")) for d in session.get("foreign_drawers") or []))

	open_sessions = [s for s in saved_sessions if s["status"] == "Open"]
	open_outlets = {s["outlet"] for s in open_sessions if s.get("outlet")}
	closed_sessions = {s["session"] for s in saved_sessions if s.get("session") and s["status"] == "Closed"}
	def confirmed(row):
		if not open_sessions:
			return True
		if row.get("session"):
			return row["session"] in closed_sessions
		outlet = row.get("outlet")
		return integrated and outlet not in (None, "", "Unassigned") and outlet not in open_outlets

	confirmed_variance = any(confirmed(row) for row in variance)
	if count_discrepancies or confirmed_variance or any(short_or_over(s) for s in saved_sessions):
		status = "Out of Balance"
	elif uncounted:
		status = "Unverified"
	elif open_sessions:
		status = "Provisional"
	elif variance or mismatches:
		status = "Out of Balance"
	elif (warnings or pack.get("cashier_warning") or (controls and controls.get("status") == "Unverified")
	      or any(row.get("mode_breakdown_unverified") for row in tills)):
		status = "Unverified"
	else:
		status = "Balanced"
	return {"status": status, "integrated": integrated, "uncounted_foreign_drawers": uncounted, "warnings": warnings, "outlets": summary["outlets"], "payments_by_mode": tenders,
	        "till_reconciliation_applicable": applicable, "till_reconciliation": tills, "till_variance": variance + count_discrepancies, "room_postings": postings,
	        "mismatches": mismatches, "house_postings": dict(by_group), "controls": controls}
