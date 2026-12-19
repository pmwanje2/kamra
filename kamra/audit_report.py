"""The night audit report: the day, month to date and year to date, side
by side.

Where each number comes from, so nothing is counted twice:
- rooms, meal plans, minibar and other charges: posted folio charges
- food and beverage: the restaurant bills themselves (POS Order), paid at
  the outlet or charged to a room, split per item by Menu Item.is_alcohol,
  for each outlet. A bill charged to a room is also on the guest's folio
  (its line ends "(ORD-...)"), so those folio lines are left out; other
  F&B on folios (an outside POS, a desk posting) is counted as is.
- banquets: the functions held (Venue Booking, Confirmed or Completed) by
  event date: food and beverage spend, hall rent, the rest. A function's
  posted folio lines carry a link to the booking and are left out
  of the folio figures, so they count once.
- room revenue includes Room and Rate Adjustment except non-room package
  elements. ADR and RevPAR use the same revenue. A discount posted on its own line (a
  booking voucher: Discount, booked to the Adjustment group) is with the
  allowances; the room levy is a tax collected for someone else, not
  revenue
- brought forward / carried forward: the Guest, Advance deposit and City
  ledger (AR) balances before and after the day, with the day's movement

The year starts where the country pack says (India: 1 April, the
financial year); everywhere else on 1 January.
"""

from __future__ import annotations

from collections import defaultdict

import frappe
from frappe.utils import add_days, flt, getdate

from kamra import audit_pack_details
from kamra import revenue_basis as basis
from kamra.authz import require_roles

FOLIO_SKIP = ("Opening Balance", "Room Levy")
FNB_TYPES = ("Food & Beverage",)
LEDGERS = (("Guest", "Guest ledger"), ("Deposit", "Advance deposits"), ("AR", "City ledger"), ("Package", "Package ledger"))


# the folio's own lines in no other column: room revenue
# (room_statistics.ROOM_REVENUE_TYPES), meal plans and minibar, the
# allowances and discounts, food and beverage
NOT_OTHER = (*basis.ROOM_REVENUE_TYPES, *FNB_TYPES, "Discount", "Meal Plan", "Minibar", "Allowance")


def _exclude_refs(refs):
	# Standalone sites do not have the bridge's source_ref custom field.
	return (" AND IFNULL(fc.source_ref, '') NOT IN %(refs)s AND IFNULL(orig.source_ref, '') NOT IN %(refs)s "
	        if refs else "")


def _department_kind():
	"""Use the optional bridge department for otherwise unmapped package components."""
	if not frappe.get_meta("Transaction Code").has_field("parent_department"):
		return basis.REVENUE_KIND
	return """CASE WHEN (""" + basis.REVENUE_KIND + """) = 'Package'
		AND tc.parent_department IN ('F&B', 'Food & Beverage', 'Meal Plan', 'Minibar')
		THEN IF(tc.parent_department='F&B', 'Food & Beverage', tc.parent_department)
		ELSE """ + basis.REVENUE_KIND + """ END"""


def _folio(property: str, start, end, exclude_source_refs=(), *, folio_only=False) -> dict:
	from kamra import net_basis
	from kamra.ledger import _currency_places, _round_currency

	b = net_basis.for_property(property)
	# With the outlet provider offline, the folio is the only available source.
	origin = "" if folio_only else _folio_revenue_origin()
	kind = _department_kind()
	row = frappe.db.sql(
		"""
		SELECT
		  COALESCE(SUM(CASE WHEN """ + kind + """ IN ('Meal Plan', 'Minibar')
		        THEN """ + b.net + """ END), 0) AS meal_plan_minibar,
		  COALESCE(SUM(CASE WHEN """ + kind + """ IN %(fnb)s
		        AND COALESCE(fc.is_alcohol, 0) = 0 AND IFNULL(tc.is_alcohol, 0) = 0
		        THEN """ + b.net + """ END), 0) AS food,
		  COALESCE(SUM(CASE WHEN """ + kind + """ IN %(fnb)s
		        AND (fc.is_alcohol = 1 OR IFNULL(tc.is_alcohol, 0) = 1)
		        THEN """ + b.net + """ END), 0) AS beverage,
		  COALESCE(SUM(CASE WHEN """ + kind + """ IN ('Allowance', 'Discount')
		        THEN """ + b.net + """ END), 0) AS allowances,
		  COALESCE(SUM(CASE WHEN """ + kind + """ NOT IN %(not_other)s
		        AND fc.charge_type NOT IN %(skip)s
		        THEN """ + b.net + """ END), 0) AS other
		""" + _FOLIO_JOINS + b.joins + _EARNED_FILTER + origin + _exclude_refs(exclude_source_refs),
		{"p": property, "s": start, "e": end, "skip": FOLIO_SKIP, "fnb": FNB_TYPES,
		 "not_other": NOT_OTHER, "refs": tuple(exclude_source_refs), "order_pattern": _ORDER_PATTERN,
		 **b.params}, as_dict=True)[0]
	if b.mode == net_basis.STANDALONE:
		return {k: flt(v) for k, v in row.items()}
	places = _currency_places(property)
	return {k: _round_currency(flt(v), places) for k, v in row.items()}


# The greedy prefix selects the last eligible marker; \K returns only the key.
# Older reversals may carry a reason after it when the original line is unavailable.
_ORDER_PATTERN = r"(?s)^.*[(]\KORD-[^()[:space:]]+(?=[)](?:[[:space:]]*$| - ))"


# Restrict marker inference to the same auto-posted room-delivery rows as the
# native_pos_order backfill. A desk charge can mention any order on the guest's bill.
_NATIVE_MARKER = "REGEXP_SUBSTR(COALESCE(orig.description,fc.description), %(order_pattern)s)"
# The native writer prefixes the bill detail with the outlet label. An order
# suffix on an unlinked package/desk line alone is not delivery evidence.
_NATIVE_OUTLET_PREFIX = "CONCAT(SUBSTRING_INDEX(bill.outlet,'-',-1),': ')"


def _legacy_pos_charge():
	"""Only the native room-delivery writer may supply an order through its marker."""
	predicate = """fc.auto_posted=1 AND fc.charge_type='Food & Beverage'
		AND (fc.stay_date IS NULL OR (fc.corrects_row=fc.reversal_of AND NULLIF(fc.corrects_row,'') IS NOT NULL))
		AND IFNULL(fc.fixed_charge_key,'')='' AND IFNULL(fc.allowance_serial,'')=''
		AND IFNULL(fc.experience,'')='' AND (IFNULL(fc.corrects_row,'')='' OR IFNULL(fc.reversal_of,'')!='')
		AND IFNULL(fc.idempotency_key,'') NOT REGEXP '^(fc:|pkg:|import:|early-checkin:)'"""
	# source_ref is a bridge-owned custom field on integrated sites.
	if frappe.get_meta("Folio Charge").has_field("source_ref"):
		predicate += " AND IFNULL(fc.source_ref,'')=''"
	return predicate


def _legacy_pos_lineage():
	eligible = _legacy_pos_charge()
	return eligible + " AND (orig.name IS NULL OR (" + eligible.replace("fc.", "orig.") + "))"


def _native_bill_match():
	return """bill.name = COALESCE(NULLIF(fc.native_pos_order,''), NULLIF(orig.native_pos_order,''),
		""" + _NATIVE_MARKER + """)
		AND (IFNULL(fc.native_pos_order,'')!='' OR IFNULL(orig.native_pos_order,'')!=''
		     OR (bill.posted_to_folio=1 AND LOCATE(""" + _NATIVE_OUTLET_PREFIX + """, COALESCE(orig.description,fc.description))=1
		         AND """ + _legacy_pos_lineage() + """))"""


# outlet bills and banquets are counted from their own records, so the folio
# lines they post are left out here
_FOLIO_JOINS = """
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON fc.parent = f.name
		LEFT JOIN `tabFolio Charge` orig ON orig.name = fc.reversal_of
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
"""
_FOLIO_FILTER = """
		WHERE f.property = %(p)s AND fc.posting_date BETWEEN %(s)s AND %(e)s
		  AND fc.charge_type != 'Outlet Tip' AND IFNULL(tc.txn_type, '') != 'Non-Revenue'
"""

_OPERATING_FILTER = """ AND fc.charge_type != 'Outlet Tip'
	AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue','Payment') """
_EARNED_FILTER = (" WHERE f.property = %(p)s AND " + basis.EARNED_IN_PERIOD + _OPERATING_FILTER
                  + " AND IFNULL(fc.transaction_code,'') != '8900' ")


def _exclude_venue_postings():
	return " AND NULLIF(fc.venue_booking,'') IS NULL AND NULLIF(orig.venue_booking,'') IS NULL "


def _folio_revenue_origin():
	return """
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabPOS Order` bill
		      WHERE bill.property=f.property AND """ + _native_bill_match() + """)
""" + _exclude_venue_postings()


def departments(property: str, start, end) -> list[dict]:
	"""Revenue by operating department for a date range: rooms, each outlet,
	banquets, then each minor department (laundry, spa, taxi...) on its own
	line. Same figures as the night audit report, which sums the minor ones
	as "other"."""
	from kamra.ledger import _currency_places, _round_currency
	places = _currency_places(property)
	from kamra.room_statistics import posted_rooms
	summary = _outlet_data(property, start, end)
	refs = summary["folio_source_refs"]
	rooms = posted_rooms(property, start, end, exclude_source_refs=refs, audit_origin=True)
	tree, _ = _department_tree(property, start, end, refs, rooms, summary["outlets"], _banquets(property, start, end), places)
	rows = []
	for dept in tree:
		if dept["name"] == "Taxes & Levies":
			continue
		for row in dept["children"] or [dept]:
			label = {"Banquets & Catering": "Banquets", "Allowances & Discounts": "Discounts and allowances"}.get(
				row["name"], row["name"]) if not dept["children"] else row["name"]
			rows.append((label, row["net"]))
	return [{"department": frappe._(name), "amount": _round_currency(flt(amt), places)}
	        for name, amt in rows if name == "Rooms" or _round_currency(flt(amt), places)]


def _outlets(property: str, start, end) -> list[dict]:
	"""Each outlet's food and beverage sales (before tax, after discount)."""
	return _outlet_data(property, start, end)["outlets"]


def _outlet_data(property, start, end):
	from kamra.erp_books import erp_pos_url
	from kamra.outlet_checks import outlet_revenue_summary, outlet_warning, read_outlet_report

	if not erp_pos_url():
		return _local_outlets(property, start, end)
	cache = getattr(frappe.local, "audit_outlet_cache", None)
	if cache is None and getattr(frappe.local, "request", None) is not None:
		cache = frappe.local.audit_outlet_cache = {}
	span = (property, str(start), str(end))
	key = (getattr(getattr(frappe, "session", None), "user", None), *span)
	if cache is not None and key in cache:
		return cache[key]
	summary, warning = read_outlet_report(outlet_revenue_summary, *span)
	if summary is None:
		if warning and warning["reason"] == "outlet_permission_denied":
			warning = outlet_warning("outlet_provider_failed")
		summary = {"outlets": [], "folio_source_refs": [], "provider_missing": True,
		           "outlet_warning": warning or outlet_warning("outlet_provider_missing")}
	if cache is not None:
		cache[key] = summary
	return summary


# Reconciliation and posting detail verify the marker on signed folio rows.
# The stored order identifies revenue origin even when that marker is missing.
def _native_revenue_joins():
	return """
	FROM `tabFolio Charge` fc
	JOIN `tabFolio` f ON f.name = fc.parent AND f.property = %(p)s
	LEFT JOIN `tabFolio Charge` orig ON orig.name = fc.reversal_of AND orig.parent = fc.parent
	JOIN `tabPOS Order` bill ON bill.property = f.property AND bill.status = 'Delivered'
	  AND bill.nc = 0 AND bill.paid = 0
	  AND """ + _native_bill_match()


_SIGNED_POSTING_MATCH = "bill.name = " + _NATIVE_MARKER
# A same-day void cancels its original in the standing room-posting detail.
# Sales reconciliation below still needs both signed rows, including their tax.
_NATIVE_POSTING_MATCH = _SIGNED_POSTING_MATCH + """
	AND (orig.name IS NULL OR orig.posting_date != fc.posting_date)
	AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` v WHERE v.parent=fc.parent
	                AND v.reversal_of=fc.name AND v.posting_date=fc.posting_date)"""

_NATIVE_POSTING_PERIOD = """
	WHERE fc.parenttype = 'Folio' AND fc.posting_date >= %(start)s AND fc.posting_date <= %(end)s
"""


def _local_outlets(property, start, end):
	from kamra import net_basis
	from kamra.ledger import _currency_places, _round_currency
	places = _currency_places(property)
	b = net_basis.for_property(property)
	# A split posts its reversal and replacement parts on the original folio
	# date. Their principal and tax cancel the reallocation. Only a guest void
	# reduces sales, on the day it was posted. The original carries the bill
	# marker even when the reversal's description was truncated.
	rows = frappe.db.sql(
		"""
		WITH native_lines AS (
		    SELECT bill.name AS bill, """ + b.net + """ AS amount, """ + b.vat + """ AS gst_amount, orig.is_alcohol,
		           orig.name IS NOT NULL AND COALESCE(fc.split_of, '') != orig.name AS guest_void,
		           """ + _SIGNED_POSTING_MATCH + """ AS matched
		    """ + _native_revenue_joins() + b.joins + _NATIVE_POSTING_PERIOD + """
		), room_movements AS (
		    SELECT fc.bill AS bill, SUM(fc.gst_amount) AS revenue_tax,
		           SUM(IF(fc.matched, fc.gst_amount, 0)) AS tax,
		           SUM(IF(fc.matched, fc.amount, 0)) AS principal,
		           SUM(IF(fc.guest_void AND IFNULL(fc.is_alcohol,0)=0, fc.amount, 0)) AS food_voids,
		           SUM(IF(fc.guest_void AND fc.is_alcohol=1, fc.amount, 0)) AS beverage_voids,
		           SUM(IF(fc.guest_void, fc.gst_amount, 0)) AS void_tax
		    FROM native_lines fc GROUP BY fc.bill
		)
		SELECT o.outlet, o.name AS bill, o.discount_amount, o.paid, o.payment_mode, o.guests,
		       o.order_total, o.settled_bill_gross, o.non_till_payment, o.customer_name, o.room,
		       COALESCE(o.business_date, DATE(o.creation)) BETWEEN %(start)s AND %(end)s AS sold,
		       m.principal, m.tax, m.revenue_tax, m.void_tax, m.food_voids, m.beverage_voids,
		       COALESCE(SUM(CASE WHEN mi.is_alcohol = 1 OR IFNULL(tc.is_alcohol, 0) = 1 THEN i.amount END), 0) AS bev,
		       COALESCE(SUM(CASE WHEN IFNULL(mi.is_alcohol, 0) = 0 AND IFNULL(tc.is_alcohol, 0) = 0 THEN i.amount END), 0) AS food
		FROM `tabPOS Order` o
		JOIN `tabPOS Order Item` i ON i.parent = o.name AND i.voided = 0
		LEFT JOIN `tabMenu Item` mi ON mi.name = i.menu_item
		LEFT JOIN `tabTransaction Code` tc ON tc.name = mi.transaction_code
		LEFT JOIN room_movements m ON m.bill = o.name AND o.paid = 0
		WHERE o.property = %(p)s AND o.status = 'Delivered' AND o.nc = 0
		  AND (m.bill IS NOT NULL OR COALESCE(o.business_date, DATE(o.creation)) BETWEEN %(start)s AND %(end)s)
		GROUP BY o.name
		""", {"p": property, "start": start, "end": end, "order_pattern": _ORDER_PATTERN, **b.params}, as_dict=True)
	if not rows:
		return {"outlets": [], "folio_source_refs": [], "payments_by_mode": [], "direct_postings": [], "taxes_by_account": []}
	# A native cashier receipt stores what the till actually collected, including tax.
	receipts = dict(frappe.db.sql("""
		SELECT pos_order, SUM(amount) FROM `tabCashier Transaction`
		WHERE property=%(p)s AND business_date BETWEEN %(s)s AND %(e)s AND pos_order IS NOT NULL
		GROUP BY pos_order""", {"p": property, "s": start, "e": end}))
	payments = {}
	direct_postings = []
	from kamra.masters import payment_tender_types
	tenders = payment_tender_types(property, include_disabled=True)
	direct_bill_modes = {mode for mode, tender in tenders.items() if tender == "Company Credit"}
	config = {row.name: row for row in frappe.get_all(
		"POS Outlet", filters={"property": property, "name": ("in", sorted({r.outlet for r in rows}))},
		fields=["name", "outlet_name", "outlet_type", "gst_rate"], limit_page_length=0)}
	out: dict[str, dict] = {}
	for r in rows:
		gross = flt(r.food) + flt(r.bev)
		keep = 1 - (flt(r.discount_amount) / gross) if gross else 0
		o = out.setdefault(r.outlet, {"outlet": r.outlet, "bills": 0, "food": 0.0,
		                              "beverage": 0.0, "to_rooms": 0.0, "tax": 0.0, "other": 0.0,
		                              "covers": 0, "item_discount": 0.0, "order_discount": 0.0, "discounts": 0.0, "direct_payments": 0.0, "direct_bill": 0.0,
		                              "usali_department": "Food & Beverage"})
		net = flt(r.order_total)
		if r.paid:
			settled = flt(receipts.get(r.bill, r.non_till_payment))
			if r.settled_bill_gross or not net:
				tax = flt(r.settled_bill_gross) - net
			else:
				# Older bills lack a frozen gross. Use their printable tax basis.
				from kamra.pos import _bill_tax_at_rate
				tax = _bill_tax_at_rate(net, (config.get(r.outlet) or {}).get("gst_rate"), places=places)[1]
				o["tax_basis"] = "Printed bill"
				# Before checkout snapshots, the paid order was the only
				# payment record for sales accepted without a cashier session.
				if r.bill not in receipts:
					settled = net + tax
		else:
			settled = flt(r.principal) + flt(r.tax)
			if r.settled_bill_gross:
				sale_tax = flt(r.settled_bill_gross) - net if r.sold else 0
				tax = sale_tax + flt(r.void_tax)
			else:
				# Older room orders only retained the posted line taxes.
				tax = flt(r.revenue_tax)
		mode = r.payment_mode if r.paid else "Room Charge"
		direct_bill = bool(r.paid and mode in direct_bill_modes)
		key = (r.outlet, mode, not r.paid)
		payment = payments.setdefault(key, {"outlet": r.outlet, "mode": mode, "txns": 0, "amount": 0.0,
		                                    "is_room_charge": not r.paid, "is_direct_bill": direct_bill})
		payment["amount"] += settled
		payment["txns"] += int(r.sold)
		o["tax"] += tax
		if direct_bill:
			o["direct_bill"] += settled
			direct_postings.append({"outlet": r.outlet, "posting_type": "Direct bill", "reference": r.bill,
			                        "party": r.customer_name, "room": r.room, "folio": None, "amount": settled})
		elif r.paid:
			o["direct_payments"] += settled
		if r.sold:
			o["discounts"] += flt(r.discount_amount)
			o["covers"] += int(r.guests or 0)
			o["bills"] += 1
			o["food"] += flt(r.food) * keep
			o["beverage"] += flt(r.bev) * keep
		if not r.paid:
			o["food"] += flt(r.food_voids)
			o["beverage"] += flt(r.beverage_voids)
			o["to_rooms"] += flt(r.principal)
			o["room_postings"] = o.get("room_postings", 0) + settled
	for o in out.values():
		meta = config.get(o["outlet"]) or {}
		o["name"] = meta.get("outlet_name") or o["outlet"]
		kind = meta.get("outlet_type")
		if kind and kind not in ("Restaurant", "Room Service", "Bar"):
			o["usali_department"] = kind
			o["other"], o["food"], o["beverage"] = o["food"] + o["beverage"], 0., 0.
		o["total"] = o["food"] + o["beverage"] + o["other"]
		for k in ("food", "beverage", "other", "to_rooms", "total", "tax", "discounts", "direct_payments"):
			o[k] = _round_currency(o[k], places)
		o["order_discount"] = o["discounts"]
		o["gross_total"] = _round_currency(o["total"] + o["tax"], places)
	for row in [*payments.values(), *direct_postings]:
		row["outlet_name"] = out[row["outlet"]]["name"]
	return {"outlets": sorted(out.values(), key=lambda o: o["name"]), "folio_source_refs": [],
	        "payments_by_mode": list(payments.values()), "direct_postings": direct_postings,
	        "taxes_by_account": [{"account": None, "description": o["name"], "taxable_net": o["total"],
	                              "tax_amount": o["tax"]} for o in out.values() if o["tax"]]}


def _banquets(property: str, start, end) -> dict:
	row = frappe.db.sql(
		"""
		SELECT COUNT(*) AS functions, COALESCE(SUM(fnb_spend), 0) AS fnb,
		       COALESCE(SUM(venue_rental), 0) AS hall,
		       COALESCE(SUM(tax_amount), 0) AS tax, COALESCE(SUM(taxable_amount), 0) AS total
		FROM `tabVenue Booking`
		WHERE property = %(p)s AND status IN ('Confirmed', 'Completed')
		  AND event_date BETWEEN %(s)s AND %(e)s
		""", {"p": property, "s": start, "e": end}, as_dict=True)[0]
	fnb, hall, total = flt(row.fnb), flt(row.hall), flt(row.total)
	return {"functions": int(row.functions or 0), "fnb": fnb, "hall": hall,
	        "other": max(0.0, total - fnb - hall), "total": total, "tax": flt(row.tax)}


def _department_tree(property, start, end, refs, rooms, outlets, banquet, places):
	from kamra import net_basis
	from kamra.ledger import _round_currency
	b = net_basis.for_property(property)

	def line(name, net=0, tax=0, children=(), key=None, *, gross_exact=None):
		net_r = _round_currency(net, places)
		if gross_exact is not None and b.mode == net_basis.BRIDGE_INCLUSIVE:
			gross_r = _round_currency(gross_exact, places)
			tax_r = _round_currency(gross_r - net_r, places)
		else:
			tax_r = _round_currency(tax, places)
			gross_r = _round_currency(net_r + tax_r, places)
		return {"key": key or name, "name": name, "net": net_r,
		        "tax": tax_r, "gross": gross_r,
		        "children": list(children)}

	def parent(name, rows):
		return line(name, sum(r["net"] for r in rows), sum(r["tax"] for r in rows), rows)

	fnb, catering, others = [], [], []
	outlet_groups = {"Food & Beverage": fnb, "Banquets & Catering": catering}
	for o in outlets:
		target = outlet_groups.get(o["usali_department"], others)
		target.append(line(o["name"], o["total"], o["tax"], key="outlet:" + o["outlet"]))
	params = {"p": property, "s": start, "e": end, "refs": tuple(refs), "order_pattern": _ORDER_PATTERN, **b.params}
	# Bridged sites can attach a department directly to an adjustment code.
	department = "NULLIF(tc.parent_department,'')," if frappe.get_meta("Transaction Code").has_field("parent_department") else ""
	net_expr = b.net if b.mode == net_basis.STANDALONE else "IF(fc.charge_type='Room Levy', fc.amount, " + b.net + ")"
	vat_expr = b.vat if b.mode == net_basis.STANDALONE else "IF(fc.charge_type='Room Levy', IFNULL(fc.gst_amount,0), " + b.vat + ")"
	rows = frappe.db.sql("""
		SELECT """ + _department_kind() + """, fc.transaction_code, COALESCE(NULLIF(req.discount_group,''), src_tc.revenue_group,
		       """ + department + """ tc.revenue_group),
		       COALESCE(src.stay_date, src.posting_date, orig.stay_date, fc.stay_date)
		         < COALESCE(orig.posting_date,fc.posting_date) AS prior_day,
		       SUM(IF(""" + basis.EARNED_IN_PERIOD + """, """ + net_expr + """, 0)),
		       SUM(IF(""" + basis.BILLED_IN_PERIOD + """, """ + net_expr + """, 0)),
		       SUM(IF(""" + basis.EARNED_IN_PERIOD + """, """ + vat_expr + """, 0)),
		       SUM(IF(""" + basis.BILLED_IN_PERIOD + """, """ + vat_expr + """, 0))
		""" + _FOLIO_JOINS + """
		LEFT JOIN `tabFolio Charge` src ON src.name = IF(orig.name IS NULL, fc.corrects_row, orig.corrects_row)
		LEFT JOIN `tabAllowance Request` req ON req.serial=COALESCE(NULLIF(fc.allowance_serial,''),orig.allowance_serial)
		  AND req.property=f.property AND req.folio=f.name
		LEFT JOIN `tabTransaction Code` src_tc ON src_tc.name = src.transaction_code
		""" + b.joins + """
		WHERE f.property = %(p)s AND (""" + basis.EARNED_IN_PERIOD + """ OR """ + basis.BILLED_IN_PERIOD + ")"
		+ _OPERATING_FILTER + _folio_revenue_origin() + _exclude_refs(refs)
		+ " GROUP BY 1, 2, 3, 4 ORDER BY 1", params)
	breakdown = dict.fromkeys(
		("rooms", "fnb", "other", "unallocated", "prior_day_corrections", "closed_bill_credit_notes"),
		0.0,
	)
	by_kind = defaultdict(lambda: [0., 0.])
	movement = 0.
	# Opening imports are signed ledger balances regardless of the code's configured revenue group.
	opening = frappe.db.sql("""
		SELECT COALESCE(SUM(fc.amount + IFNULL(fc.gst_amount,0)),0)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
		WHERE f.property=%(p)s AND """ + basis.BILLED_IN_PERIOD + """
		  AND (fc.transaction_code='8900' OR fc.charge_type='Opening Balance')""", params)[0][0]
	unallocated = False
	for kind, code, group, prior_day, earned, billed, earned_tax, billed_tax in rows:
		if basis.balance_sheet_credit(kind, code):
			continue
		movement += (flt(billed) + flt(billed_tax)) - (flt(earned) + flt(earned_tax))
		bucket = basis.allowance_bucket(kind, code, group, prior_day)
		if bucket:
			breakdown[bucket] += flt(earned)
			unallocated |= bucket == "unallocated" and code == "9100"
			kind = "Allowance"
		by_kind[kind][0] += flt(earned)
		by_kind[kind][1] += flt(earned_tax)
	room_net_raw = room_tax = levy = allowances = allowance_tax = 0.
	for kind, (net, tax) in by_kind.items():
		if kind in basis.ROOM_REVENUE_TYPES:
			room_net_raw += net
			room_tax += tax
		elif kind in ("Allowance", "Discount"):
			allowances += net
			allowance_tax += tax
		elif kind == "Room Levy":
			levy += net + tax
		elif kind in ("Minibar", "Meal Plan"):
			fnb.append(line(kind, net, tax, gross_exact=net + tax))
		elif kind in FNB_TYPES:
			fnb.append(line("Food and beverage on folios", net, tax, gross_exact=net + tax))
		elif kind != "Opening Balance":
			others.append(line(kind, net, tax, gross_exact=net + tax))
	from kamra.credit_note_basis import closed_bill_allowances

	for cn in closed_bill_allowances(property, start, end):
		cn_net = flt(cn["net"])
		cn_vat = flt(cn["vat"])
		breakdown["closed_bill_credit_notes"] += cn_net
		allowances += cn_net
		allowance_tax += cn_vat
	if catering and banquet["functions"]:
		catering.append(line("Venue bookings", banquet["total"], banquet["tax"]))
	banquets = (parent("Banquets & Catering", catering) if catering else
	           line("Banquets & Catering", banquet["total"], banquet["tax"]))
	return [line("Rooms", rooms["room_revenue"], room_tax, gross_exact=room_net_raw + room_tax),
	        parent("Food & Beverage", fnb), banquets,
	        parent("Other Operated Departments", others),
	        line("Allowances & Discounts", allowances, allowance_tax, gross_exact=allowances + allowance_tax),
	        line("Taxes & Levies", 0, levy)], {
	            "deferral_movement": _round_currency(movement, places), "opening_balances": _round_currency(opening, places),
	            "allowance_breakdown": {k: _round_currency(v, places) for k, v in breakdown.items()},
	            "warnings": ["unallocated_9100"] if unallocated else []}


def _room_nights(property, start, end):
	from kamra.room_supply import supply

	return supply(property, start, end)["physical"]


def _legacy_collection_shape(c: dict, transfer_details: list[dict], start, summary: dict, places: int) -> dict:
	"""Adapt collection_basis.collections() into the keys read by _period and its consumers."""
	from kamra.ledger import _round_currency

	modes = [
		{
			"mode": row["mode"],
			"class": row["class"],
			"txns": row["txns"],
			"front_desk": _round_currency(row["front_desk"], places),
			"outlets": _round_currency(row["outlets"], places),
			"total": _round_currency(row["total"], places),
		}
		for row in c["modes"]
	]
	modes.sort(key=lambda r: (-r["total"], r["mode"]))
	transfers = [
		{
			**row,
			"amount": _round_currency(row["amount"], places),
			"internal_transfer": int(row.get("class") == "folio_transfer"),
		}
		for row in transfer_details
	]
	return {
		"date": start,
		"outlet_warning": summary.get("outlet_warning"),
		"modes": modes,
		"transfers": transfers,
		"source": "folio_and_outlets",
		"grand_total": _round_currency(c["total"], places),
		"opening_receipts": _round_currency(c["opening_receipts"], places),
		"warnings": list(c.get("warnings") or []),
	}


def _exclude_opening_receipts(property, start, end, collections, currencies, places, *, mutate_collections=True):
	"""Remove receipts imported at cutover from their original cash/tender buckets."""
	from kamra.corrections import posted_payment_action
	from kamra.ledger import (
		OPENING_DEPOSIT,
		UNVERIFIED_ADVANCE,
		VERIFIED_PAYOUT,
		_money,
		_round_currency,
		posted_payment_snapshots,
	)
	from kamra.pricing import _minor_unit, property_currency

	# Reposts and destination windows inherit the original receipt's source.
	# Transfer legs identify descendants but are internal ledger movements.
	rows = frappe.db.sql("""
		WITH RECURSIVE opening_receipts(name, parent, uncertain) AS (
		    SELECT e.source_name, e.folio, e.description=%(unverified)s
		    FROM `tabFolio Ledger Entry` e
		    WHERE e.property=%(p)s AND e.source_doctype='Folio Payment' AND e.credit>0
		      AND e.description IN (%(opening)s,%(unverified)s)
		    UNION DISTINCT
		    SELECT fp.name, fp.parent, r.uncertain FROM opening_receipts r JOIN `tabFolio Payment` fp
		      ON fp.parent=r.parent AND fp.repost_of=r.name
		    UNION DISTINCT
		    SELECT dest.name, dest.parent, r.uncertain FROM opening_receipts r
		    JOIN `tabFolio Payment` src ON src.parent=r.parent AND src.amount<0
		      AND SUBSTRING_INDEX(src.transfer_group_key, ':', 2)=CONCAT('PT:', r.name)
		    JOIN `tabFolio Payment` dest ON dest.transfer_group_key=src.transfer_group_key
		      AND dest.transferred_from=r.parent AND dest.parent=src.transferred_to AND dest.amount>0
		    JOIN `tabFolio` f ON f.name=dest.parent AND f.property=%(p)s
		), candidates(name, parent, uncertain) AS (
		    SELECT name, parent, uncertain FROM opening_receipts
		    UNION DISTINCT
		    SELECT fp.name, fp.parent, r.uncertain FROM opening_receipts r JOIN `tabFolio Payment` fp
		      ON fp.parent=r.parent AND fp.refund_of=r.name AND fp.amount<0
		)
		SELECT fp.name, fp.parent, fp.mode, COALESCE(NULLIF(fp.currency,''),%(home)s) AS currency,
		       fp.amount, COALESCE(NULLIF(fp.fx_amount,0),fp.amount) AS fx_amount,
		       fp.refund_of, fp.correction_signature, debit.posted_by, debit.description AS debit_description,
		       r.uncertain,
		       credit.name AS reversed_credit, EXISTS (
		           SELECT 1 FROM `tabFolio Payment` repost
		           WHERE repost.parent=fp.parent AND repost.repost_of=fp.refund_of
		             AND repost.idempotency_key=CONCAT(fp.idempotency_key, ':repost')
		       ) AS has_repost
		FROM candidates r JOIN `tabFolio Payment` fp ON fp.name=r.name
		LEFT JOIN `tabFolio Ledger Entry` debit ON debit.name=(
		    SELECT e.name FROM `tabFolio Ledger Entry` e
		    WHERE fp.amount<0 AND e.folio=fp.parent AND e.source_doctype='Folio Payment' AND e.source_name=fp.name AND e.debit>0
		    ORDER BY e.creation, e.name LIMIT 1
		)
		LEFT JOIN `tabFolio Ledger Entry` credit ON credit.name=debit.reversal_of
		  AND credit.folio=fp.parent AND credit.source_doctype='Folio Payment'
		  AND credit.source_name=fp.refund_of AND credit.credit>0
		WHERE fp.posting_date BETWEEN %(s)s AND %(e)s AND IFNULL(fp.transfer_group_key,'')=''
		""", {"p": property, "s": start, "e": end, "home": property_currency(property),
		      "opening": OPENING_DEPOSIT, "unverified": UNVERIFIED_ADVANCE}, as_dict=True)

	by_tender = defaultdict(list)
	unresolved = []
	snapshots = {}
	for row in rows:
		if row.uncertain:
			unresolved.append(row.name)
			continue
		if row.amount < 0 and row.refund_of and not (row.reversed_credit or row.has_repost):
			if row.debit_description == VERIFIED_PAYOUT:
				continue
			action = posted_payment_action(row, row.debit_description)
			if action is None and len(row.correction_signature or "") == 64:
				if row.parent not in snapshots:
					snapshots[row.parent] = posted_payment_snapshots(row.parent)
				posted_reference = snapshots[row.parent].get(row.name, {}).get("reference")
				action = posted_payment_action(row, posted_reference)
			if action is None:
				unresolved.append(row.name)
			if action not in ("reverse_payment", "reclassify_tender"):
				continue
		by_tender[row.mode, row.currency].append(row)
	modes = {r["mode"]: r for r in collections["modes"]}
	tenders = {(r["mode"], r["currency"]): r for r in currencies if r.get("source") != "outlets"}
	if by_tender:
		# A zero-net currency can still have receipts and refunds. Count desk rows
		# at the same grain as period_receipt_currencies before subtracting imports.
		for mode, currency, count in frappe.db.sql(
			"""
			SELECT fp.mode, COALESCE(NULLIF(fp.currency,''), %(home)s) AS currency, COUNT(*)
			FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
			WHERE f.property=%(p)s AND fp.posting_date BETWEEN %(s)s AND %(e)s
			  AND IFNULL(fp.transfer_group_key,'')=''
			GROUP BY fp.mode, COALESCE(NULLIF(fp.currency,''), %(home)s)
			""",
			{"p": property, "s": start, "e": end, "home": property_currency(property)},
		):
			if (mode, currency) in tenders:
				tenders[mode, currency]["txns"] = count
	total = _money(0)
	for (mode, currency), postings in by_tender.items():
		count = len(postings)
		amount = sum(_money(row.amount) for row in postings)
		fx = sum(_money(row.fx_amount) for row in postings)
		total += amount
		if mutate_collections and mode in modes:
			row = modes[mode]
			row["txns"] -= count
			row["front_desk"] = _round_currency(_money(row["front_desk"]) - amount, places)
			row["total"] = _round_currency(_money(row["front_desk"]) + _money(row["outlets"]), places)
		if (mode, currency) in tenders:
			row = tenders[mode, currency]
			row["txns"] -= count
			row["home_amount"] = _round_currency(_money(row["home_amount"]) - amount, places)
			row["fx_amount"] = _round_currency(_money(row["fx_amount"]) - fx, _minor_unit(currency))
	if by_tender:
		if mutate_collections:
			collections["modes"] = [r for r in modes.values() if r["txns"]]
			collections["grand_total"] = _round_currency(sum(r["total"] for r in collections["modes"]), places)
		currencies[:] = [r for r in currencies if r.get("txns", 0) > 0 or r["home_amount"] or r.get("fx_amount")]
	return _round_currency(total, places), sorted(unresolved)


def _build_period_taxes(sales: list[dict], tax_det: dict, taxes_by_account: list[dict], places: int) -> dict:
	"""Build period.taxes additively with posted/estimated split and fail-closed None on unresolved."""
	from decimal import Decimal

	from kamra.audit_tax_basis import _dec
	from kamra.ledger import _round_currency

	unresolved = any(
		r.get("tax_status") == "unresolved" or r.get("vat") is None
		for r in sales
	) or tax_det.get("status") == "unresolved"
	vat_pos = []
	for r in taxes_by_account or []:
		if not isinstance(r, dict):
			continue
		amt_dec = _dec(r.get("tax_amount"), Decimal(0)) or Decimal(0)
		vat_pos.append({
			"account": r.get("account") or r.get("description"),
			"amount": _round_currency(amt_dec, places),
		})
	vat_pos_total = _round_currency(
		sum((_dec(r.get("amount"), Decimal(0)) or Decimal(0) for r in vat_pos), Decimal(0)), places
	)
	levy = _round_currency(
		sum((_dec(r.get("levy"), Decimal(0)) or Decimal(0) for r in sales), Decimal(0)), places
	)
	vat_pms_posted = _round_currency(
		sum((_dec(r.get("posted_vat"), Decimal(0)) or Decimal(0) for r in sales), Decimal(0)), places
	)
	vat_pms_estimated = _round_currency(
		sum((_dec(r.get("estimated_vat"), Decimal(0)) or Decimal(0) for r in sales), Decimal(0)), places
	)
	vat_pms_unresolved_gross = _round_currency(
		sum((_dec(r.get("unresolved_gross"), Decimal(0)) or Decimal(0) for r in sales), Decimal(0)), places
	)
	if unresolved:
		vat_pms = None
		vat_total = None
	else:
		vat_pms = _round_currency(
			sum((_dec(r.get("vat"), Decimal(0)) or Decimal(0) for r in sales), Decimal(0)), places
		)
		vat_total = _round_currency(Decimal(str(vat_pms)) + Decimal(str(vat_pos_total)), places)
	return {
		"status": "unresolved" if unresolved else (tax_det.get("status") or "standalone"),
		"vat_pms": vat_pms,
		"vat_pms_posted": vat_pms_posted,
		"vat_pms_estimated": vat_pms_estimated,
		"vat_pms_unresolved_gross": vat_pms_unresolved_gross,
		"vat_pos": vat_pos,
		"vat_pos_total": vat_pos_total,
		"vat_total": vat_total,
		"levy": levy,
		"levy_label": tax_det.get("room_levy_label") or frappe._("Room levy"),
		"levy_taxable": int(tax_det.get("room_levy_taxable") or 0),
	}


def _period(property: str, label: str, start, end, total_rooms: int, *, outlet_data=None, balances_and_continuity=None) -> dict:
	from kamra.ledger import _currency_places, _round_currency
	from kamra.room_statistics import category_rules, posted_rooms, room_figures
	places = _currency_places(property)
	summary = outlet_data if outlet_data is not None else _outlet_data(property, start, end)
	outlets, refs = summary["outlets"], summary["folio_source_refs"]
	f = _folio(property, start, end, exclude_source_refs=refs)
	rules = category_rules(property)
	rooms = posted_rooms(property, start, end, rules, exclude_source_refs=refs, audit_origin=True)
	banq = _banquets(property, start, end)
	# the restaurants' bills, plus F&B posted on folios some other way
	fnb = [o for o in outlets if o["usali_department"] == "Food & Beverage"]
	food = sum(o["food"] for o in fnb) + f["food"]
	bev = sum(o["beverage"] for o in fnb) + f["beverage"]
	nights = rooms["rooms_sold"]
	from kamra.room_supply import supply

	counts = supply(property, start, end)
	available = counts["sellable"]
	inventory = dict(
		room_nights=counts["physical"],
		available_sellable=available,
		ooo_nights=counts["ooo"],
		available_usali=counts["usali"],
	)
	# ADR, RevPAR and occupancy as every report counts them, by the
	# property's rate categories (kamra.room_statistics)
	figures = room_figures(rules, room_revenue=rooms["room_revenue"], rooms_sold=nights,
	                       by_category=rooms["by_category"], occupancy_rooms=available, currency_places=places,
	                       day_use_revenue=rooms.get("day_use_revenue", 0))
	# discounts and allowances given after a charge (negative) get their own
	# column: inside "other" they made it negative and hid the other income
	tree, bridge = _department_tree(property, start, end, refs, rooms, outlets, banq, places)
	total = sum(row["net"] for row in tree)
	tax = sum(row["tax"] for row in tree)
	net_by_department = {row["name"]: row["net"] for row in tree}
	# Pass-throughs go into the settlement equation but not operating revenue.
	folio_pass = frappe.db.sql("""
		SELECT COALESCE(SUM(fc.amount + IFNULL(fc.gst_amount,0)),0)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabTransaction Code` tc ON tc.name=fc.transaction_code
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of
		WHERE f.property=%(p)s AND fc.posting_date BETWEEN %(s)s AND %(e)s
		  AND (fc.charge_type='Outlet Tip' OR tc.txn_type='Non-Revenue')
		  AND fc.charge_type NOT IN ('Room Levy','Opening Balance') AND IFNULL(fc.transaction_code,'') != '8900'
		""" + _exclude_refs(refs), {"p":property, "s":start, "e":end, "refs":tuple(refs)})[0][0]
	pass_through = flt(folio_pass) + sum(o.get(k, 0) for o in outlets for k in ("tips","service_charge","round_off"))
	from kamra import collection_basis
	from kamra.manager_period import outlet_reconciliation, room_summary
	sales, tax_det = audit_pack_details.pms_sales_by_type(
		property, start, end, refs=refs, include_folios=(label == "Day"), as_of_date=end, return_meta=True
	)
	transfer_details = []
	raw_collections = collection_basis.collections(
		property, start, end, outlet_payments=summary, transfer_details=transfer_details
	)
	collections = _legacy_collection_shape(raw_collections, transfer_details, start, summary, places)
	outlet_warn = summary.get("outlet_warning")
	for w in collections["warnings"]:
		if outlet_warn is not None and w == outlet_warn:
			continue
		msg = w.get("message") or (f"{w['reason']}: {w['mode']}" if w.get("mode") else w.get("reason"))
		if msg and msg not in bridge["warnings"]:
			bridge["warnings"].append(msg)
	pos_net = sum(o["total"] for o in outlets)
	reconciliation = outlet_reconciliation(outlets, places)
	trevpar = _round_currency(total / available, places) if available else 0
	balances, continuity = balances_and_continuity or _period_balances(property, start, end, refs)
	currencies = audit_pack_details.period_receipt_currencies(property, start, end, collections["modes"])
	_, unresolved = _exclude_opening_receipts(
		property, start, end, collections, currencies, places, mutate_collections=False
	)
	prior = collections["opening_receipts"]
	if unresolved:
		bridge["warnings"].append("opening_receipt_reconciliation_required")
	period = {
		"opening_receipts_to_reconcile": unresolved,
		**bridge, "prior_system_advances": prior, "billed_revenue": rooms["billed_revenue"], "deferral": rooms["deferral"],
		"outlet_warning": summary.get("outlet_warning"),
		"label": label, "from_date": str(start), "to_date": str(end),
		"rooms_sold": nights, "available_rooms": available,
		"trevpar": trevpar, "compare": None, "pms_sales_by_type": sales,
		"tax_determination": tax_det,
		"taxes": _build_period_taxes(sales, tax_det, summary.get("taxes_by_account", []), places),
		"transfers": {"pos_to_pms": _round_currency(sum(r["room_postings"] for r in reconciliation), places),
		              "pos_to_house": _round_currency(sum(r["house_postings"] for r in reconciliation), places),
		              "allowance_applied": _round_currency(-sum(r["allowance"] for r in reconciliation), places)},
		"revenue_summary": {"pms_net": _round_currency(total - pos_net - banq["total"], places),
		                    "pos_net": _round_currency(pos_net, places), "banquet_net": _round_currency(banq["total"], places),
		                    "closed_bill_credit_notes": bridge["allowance_breakdown"]["closed_bill_credit_notes"],
		                    "property_net": _round_currency(total, places), "property_tax": _round_currency(tax, places),
		                    "property_gross": _round_currency(total + tax, places)},
		"collections": {k: collections[k] for k in ("modes", "transfers", "grand_total")},
		"outlet_reconciliation": reconciliation,
		"room_summary": room_summary(property, start, end, inventory, rooms, rules, total, places),
		"ledger_continuity": continuity,
		"usali_departments": tree, "tax": _round_currency(tax, places),
		"gross_revenue": _round_currency(total + tax, places), "pass_through": _round_currency(pass_through, places),
		**{key: summary.get(key, []) for key in ("payments_by_mode", "taxes_by_account", "direct_postings")},
		# the room revenue ADR and RevPAR divide (kamra.room_statistics)
		"room_revenue": rooms["room_revenue"],
		# rooms_by_category, occupancy_pct, adr, revpar
		**figures,
		"food": _round_currency(food, places), "beverage": _round_currency(bev, places),
		"banquets": net_by_department["Banquets & Catering"], "meal_plan_minibar": f["meal_plan_minibar"],
		"other": net_by_department["Other Operated Departments"] + sum(o["other"] for o in fnb),
		"allowances": net_by_department["Allowances & Discounts"],
		"total_revenue": _round_currency(total, places),
		"outlets": outlets, "banquet": banq,
	}
	period["departmental_reconciliation"] = settlement_proof(period, balances, collections, places)
	period["collections"]["by_tender_currency"] = currencies
	return period


def settlement_proof(day, ledger_rows, collections, places):
	from kamra.ledger import _round_currency
	balances = {r["ledger"]: r for r in ledger_rows}
	p = day["pass_through"]
	# The close pack also calls this function with the flash's unadjusted collections.
	receipts = day.get("collections", collections)["grand_total"]
	bridge = {key: day.get(key, 0) for key in ("deferral_movement", "opening_balances", "prior_system_advances")}
	lhs = _round_currency(day["total_revenue"] + day["tax"] + p + bridge["deferral_movement"] + bridge["opening_balances"], places)
	transfers = [r for r in collections["transfers"] if r.get("is_direct_bill")]
	bridge_rows = [{"name": label, "side": side, "amount": bridge[key]}
	               for key, label, side in (
		               ("deferral_movement", "Deferral movement", "lhs"),
		               ("opening_balances", "Opening balances (TC 8900)", "lhs"),
		               ("prior_system_advances", "Prior-system advances", "rhs"))]
	result = {**bridge, "bridge_rows": bridge_rows, "departments": day["usali_departments"], "net": day["total_revenue"], "tax": day["tax"],
	          "gross": day["gross_revenue"], "pass_through": p, "payments": receipts,
	          "city_transfers": sum(r["amount"] for r in transfers if not r.get("outlet")),
	          "lhs": lhs, "rhs": None, "variance": None, "net_ledger_movement": None, "status": "Unverified"}
	# Standalone saved proofs also need the period's reconciliation evidence.
	for field in ("opening_receipts_to_reconcile", "warnings"):
		if day.get(field):
			result[field] = day[field]
	package = balances.get("Package")
	if package and all(package.get(k) is not None for k in ("brought_forward", "debit", "credit", "carried_forward")):
		# Entitlements are credit-positive. Their sale already debits Guest and earns revenue.
		result["package_entitlement"] = {"opening": -package["brought_forward"],
		                                 "movement": _round_currency(package["credit"] - package["debit"], places),
		                                 "closing": -package["carried_forward"]}
	if day.get("outlet_warning") or collections.get("outlet_warning") or any(
		key not in balances or balances[key].get("kept_in_erp") or balances[key].get("unverified")
		or balances[key]["debit"] is None or balances[key]["credit"] is None
		for key in ("Guest", "AR", "Deposit")
	):
		return result

	city_receipts = balances["AR"].get("city_receipts")
	write_offs = balances["AR"].get("write_offs")
	if city_receipts is None or write_offs is None:
		return result
	# Debtor increases are debit-positive. Deposits increase on credit.
	# A guest-to-city transfer is already in G and A.
	def movement(key):
		return balances[key]["debit"] - balances[key]["credit"]
	g, ar = movement("Guest"), movement("AR")
	d = -movement("Deposit")
	x = sum(r["amount"] for r in transfers if r.get("outlet"))
	c = receipts + flt(city_receipts)
	change = g + ar + x - d
	rhs = _round_currency(c + change + flt(write_offs) + bridge["prior_system_advances"], places)
	variance = _round_currency(lhs - rhs, places)
	return {**result, "city_receipts":flt(city_receipts), "write_offs":flt(write_offs),
	        "payments":_round_currency(c, places), "delta_g":g, "delta_a":ar, "delta_x":x, "delta_d":d,
	        "net_ledger_movement":_round_currency(change, places), "rhs":rhs, "variance":variance,
	        "status":"Balanced" if variance == 0 else "Out of Balance"}


def _balances(property, start, end=None, *, refs=()):
	"""The two-argument form preserves the original day balance sheet."""
	legacy, continuity = _period_balances(property, start, end or start, refs)
	return legacy if end is None else continuity


# Join the reversal that created the split parts, then its actual ledger posting.
# The unique child names identify the same operation across folio windows.
_SPLIT_POSTING = """
	LEFT JOIN `tabFolio Charge` split_void ON split_void.reversal_of=fc.split_of
		AND split_void.split_of=fc.split_of AND NULLIF(fc.split_of,'') IS NOT NULL
	LEFT JOIN `tabFolio Ledger Entry` split_post ON split_post.source_name=split_void.name
		AND split_post.folio=split_void.parent AND split_post.source_doctype='Folio Charge'
		AND split_post.property=%(p)s AND split_post.ledger='Guest' AND NULLIF(split_post.reversal_of,'') IS NOT NULL
"""


def _unposted_sources(params):
	"""Signed expected movement for persisted folio rows missing their source entry."""
	ref = "COALESCE(NULLIF(orig.source_ref,''),fc.source_ref) IN %(refs)s OR " if params["refs"] else ""
	return frappe.db.sql("""
		SELECT 'Guest' AS ledger,
		       IF(""" + ref + """ bill.name IS NOT NULL, 'pos_transfers','charges_posted') AS component,
		       SUM(COALESCE(NULLIF(fc.total,0),fc.amount)) AS amount
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name=fc.parent AND f.property=%(p)s
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		LEFT JOIN `tabPOS Order` bill ON bill.property=f.property AND """ + _native_bill_match() + """
		LEFT JOIN `tabFolio Ledger Entry` moved ON moved.property=f.property AND moved.transfer_target_charge=fc.name
		""" + _SPLIT_POSTING + """
		WHERE fc.parenttype='Folio' AND fc.docstatus!=2 AND f.docstatus!=2
		  AND COALESCE(moved.business_date,split_post.business_date,(
		      -- A failed receiving debit leaves the copied child dated to the original sale.
		      -- Date its missing movement only when the two windows have a unique matching line.
		      SELECT IF(COUNT(*)=1,MAX(sent.business_date),NULL)
		      FROM `tabFolio Ledger Entry` sent
		      JOIN `tabFolio Ledger Entry` old ON old.name=sent.reversal_of
		        AND old.property=sent.property AND old.folio=sent.folio AND old.source_name=sent.source_name
		        AND old.source_doctype=sent.source_doctype AND old.ledger=sent.ledger
		      WHERE sent.property=f.property AND sent.description=CONCAT('TRANSFER: to ',f.name)
		        AND sent.source_doctype='Folio Charge' AND sent.ledger='Guest'
		        AND IFNULL(sent.transfer_target_charge,'')='' AND old.business_date=fc.posting_date
		        AND old.transaction_code=fc.transaction_code AND old.description=fc.description
		        AND old.debit=sent.credit AND old.credit=sent.debit
		        AND old.debit-old.credit=COALESCE(NULLIF(fc.total,0),fc.amount)
		        AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` received
		            LEFT JOIN `tabFolio Charge` posted ON posted.name=received.source_name AND posted.parent=received.folio
		            WHERE (posted.name IS NULL OR posted.auto_posted=fc.auto_posted)
		              AND received.property=f.property AND received.folio=f.name AND received.ledger=sent.ledger
		              AND received.source_doctype=sent.source_doctype AND IFNULL(received.reversal_of,'')=''
		              AND received.business_date=sent.business_date AND received.creation>=sent.creation
		              AND received.transaction_code=old.transaction_code AND received.description=old.description
		              AND received.debit=old.debit AND received.credit=old.credit)
		        AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` other
		            WHERE other.parent=fc.parent AND other.name!=fc.name AND other.posting_date=fc.posting_date
		              AND other.auto_posted=fc.auto_posted
		              AND other.transaction_code=fc.transaction_code AND other.description=fc.description
		              AND COALESCE(NULLIF(other.total,0),other.amount)=COALESCE(NULLIF(fc.total,0),fc.amount))
		  ),fc.posting_date) BETWEEN %(s)s AND %(e)s
		  AND COALESCE(NULLIF(fc.total,0),fc.amount)!=0
		  AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` e
		      WHERE e.property=f.property AND e.folio=f.name AND e.source_doctype='Folio Charge'
		        AND e.source_name=fc.name AND e.ledger='Guest')
		  -- Older open-folio credit notes booked the allowance under the note itself.
		  AND NOT (fc.charge_type='Allowance' AND EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` cn
		      WHERE cn.property=f.property AND cn.folio=f.name AND cn.ledger='Guest' AND cn.source_doctype='Credit Note'
		        AND SUBSTRING_INDEX(fc.description, ':', 1)=cn.description AND cn.business_date=fc.posting_date))
		  -- A debit with a broken child link is already unexplained in the ledger-first
		  -- read. Treating its matching source as a second posting would cancel that variance.
		  AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` broken
		      WHERE broken.property=f.property AND broken.folio=f.name AND broken.ledger='Guest'
		        AND broken.source_doctype='Folio Charge' AND broken.business_date=fc.posting_date
		        AND broken.description=COALESCE(NULLIF(fc.description,''),fc.charge_type)
		        AND broken.debit-broken.credit=COALESCE(NULLIF(fc.total,0),fc.amount)
		        AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` linked
		                    WHERE linked.name=broken.source_name AND linked.parent=broken.folio)
		        AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` transfer_out
		                    WHERE transfer_out.reversal_of=broken.name AND transfer_out.property=f.property
		                      AND transfer_out.description LIKE 'TRANSFER: to %%')
		        AND NULLIF(broken.reversal_of,'') IS NULL)
		GROUP BY component

		UNION ALL

		SELECT COALESCE(opposite.ledger, CASE
		         WHEN fp.payment_kind IN ('Advance','Security Deposit') OR receipt.payment_kind='Security Deposit'
		         THEN 'Deposit' ELSE 'Guest' END) AS ledger,
		       CASE WHEN receipt.payment_kind='Security Deposit' AND fp.payment_kind='Refund'
		            THEN 'security_deposit_refund_debit'
		            WHEN fp.amount<0 THEN 'folio_payment_debit' ELSE 'folio_payment_credit' END AS component,
		       SUM(COALESCE(opposite.credit-opposite.debit, -fp.amount)) AS amount
		FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent AND f.property=%(p)s
		LEFT JOIN `tabFolio Payment` receipt ON receipt.name=fp.refund_of AND receipt.parent=fp.parent
		LEFT JOIN `tabFolio Payment` paired ON NULLIF(fp.transfer_group_key,'') IS NOT NULL
			AND paired.transfer_group_key=fp.transfer_group_key
			AND paired.parent=COALESCE(NULLIF(fp.transferred_from,''),fp.transferred_to)
		LEFT JOIN `tabFolio Ledger Entry` opposite ON opposite.property=f.property AND opposite.folio=paired.parent
			AND opposite.source_name=paired.name AND opposite.source_doctype='Folio Payment'
			AND opposite.description!=%(advance_applied)s
		WHERE fp.parenttype='Folio' AND fp.docstatus!=2 AND f.docstatus!=2 AND fp.amount!=0
		  AND fp.posting_date BETWEEN %(s)s AND %(e)s
		  AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` e
		      WHERE e.property=f.property AND e.folio=f.name AND e.source_name=fp.name
		        AND e.source_doctype IN ('Folio Payment','Security Deposit Refund')
		        AND COALESCE(e.description,'')!=%(advance_applied)s)
		GROUP BY 1, 2""", params)


def _period_balances(property, start, end, refs):
	from kamra.business_date import get_business_date
	from kamra.ledger import _currency_places, _round_currency
	from kamra.outlet_checks import read_outlet_report, receivables_movement

	places = _currency_places(property)
	params = {"p": property, "s": start, "e": end, "refs": tuple(refs), "order_pattern": _ORDER_PATTERN}
	def cumulative(bound):
		return dict(frappe.db.sql("""
			SELECT ledger, SUM(debit-credit) FROM `tabFolio Ledger Entry`
			WHERE property=%(p)s AND business_date """ + bound + " GROUP BY ledger", params))
	opening = cumulative("< %(s)s")
	closing = cumulative("<= %(e)s")
	# A transfer reversal archives the removed charge and identifies the new
	# child on the receiving window. Older moves have only the linked reversal.
	ref_condition = ("COALESCE(NULLIF(orig.source_ref,''), NULLIF(fc.source_ref,''), "
	                 "sent.transfer_source_ref, e.transfer_source_ref) IN %(refs)s OR ") if refs else ""
	from kamra.ledger import ADVANCE_APPLIED
	params["advance_applied"] = ADVANCE_APPLIED
	# A move deletes the source child. Trace the surviving POS child's native
	# origin back over recorded window moves, including multi-window transfers.
	movements = frappe.db.sql("""
		WITH RECURSIVE moved_pos(source_name) AS (
		    SELECT moved.source_name
		    """ + _native_revenue_joins() + """
		    JOIN `tabFolio Ledger Entry` moved ON moved.transfer_target_charge=fc.name AND moved.property=f.property
		    UNION DISTINCT
		    SELECT moved.source_name FROM `tabFolio Ledger Entry` moved
		    JOIN moved_pos child ON child.source_name=moved.transfer_target_charge
		    WHERE moved.property=%(p)s
		)
		SELECT e.ledger, CASE
		    WHEN e.source_doctype='Folio Charge' AND (""" + ref_condition + """ bill.name IS NOT NULL OR moved_pos.source_name IS NOT NULL)
		         THEN 'pos_transfers'
		    WHEN e.source_doctype='Folio Charge' THEN 'charges_posted'
		    ELSE COALESCE(NULLIF(e.source_doctype,''),'ledger_entry') END AS kind,
		    IF(e.credit != 0,'credit','debit') AS side, SUM(e.debit), SUM(e.credit),
		    SUM(CASE
		        WHEN e.source_doctype='Folio Charge' THEN CASE
		            WHEN fc.name IS NOT NULL AND (fc.posting_date=e.business_date OR
		                 IFNULL(e.reversal_of,'')!='' OR received.business_date=e.business_date OR
		                 split_post.business_date=e.business_date OR
		                 (fc.posting_date<e.business_date AND EXISTS (
		                      SELECT 1 FROM `tabFolio Ledger Entry` legacy
		                      WHERE legacy.property=e.property AND legacy.business_date=e.business_date
		                        AND legacy.source_doctype='Folio Charge' AND legacy.ledger=e.ledger
		                        AND NULLIF(legacy.transfer_target_charge,'') IS NULL
		                        AND NULLIF(legacy.reversal_of,'') IS NOT NULL
		                        AND legacy.description=CONCAT('TRANSFER: to ', e.folio)
		                        AND legacy.credit-legacy.debit=COALESCE(NULLIF(fc.total,0),fc.amount))))
		                THEN COALESCE(NULLIF(fc.total,0),fc.amount)
		            WHEN NULLIF(sent.transfer_target_charge,'') IS NOT NULL THEN sent.transfer_source_total
		            WHEN NULLIF(e.transfer_target_charge,'') IS NOT NULL THEN -e.transfer_source_total
		            WHEN sent.name IS NOT NULL THEN sent.credit-sent.debit
		            WHEN e.description LIKE 'TRANSFER: to %%' THEN prior.credit-prior.debit END
		        WHEN e.source_doctype IN ('Folio Payment','Security Deposit Refund') THEN CASE
		            WHEN fp.name IS NULL THEN NULL
		            WHEN e.description=%(advance_applied)s THEN e.debit-e.credit
		            WHEN IFNULL(fp.transfer_group_key,'')!='' AND partner.name IS NOT NULL
		                 THEN -fp.amount - (partner.debit-partner.credit)
		            ELSE -fp.amount END
		        ELSE e.debit-e.credit END)
		FROM `tabFolio Ledger Entry` e
		LEFT JOIN `tabFolio Charge` fc ON e.source_doctype='Folio Charge'
			AND fc.name=e.source_name AND fc.parent=e.folio
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		""" + _SPLIT_POSTING + """
		LEFT JOIN `tabFolio Ledger Entry` sent ON e.source_doctype='Folio Charge'
			AND sent.reversal_of=e.name AND sent.property=e.property AND sent.folio=e.folio
			AND sent.source_name=e.source_name AND sent.description LIKE 'TRANSFER: to %%'
		LEFT JOIN `tabFolio Ledger Entry` prior ON prior.name=e.reversal_of
			AND prior.property=e.property AND prior.folio=e.folio AND prior.source_name=e.source_name
		LEFT JOIN `tabFolio Ledger Entry` received ON received.property=e.property
			AND received.transfer_target_charge=e.source_name AND e.source_doctype='Folio Charge'
		LEFT JOIN `tabFolio Payment` fp ON fp.name=e.source_name AND fp.parent=e.folio
			AND e.source_doctype IN ('Folio Payment','Security Deposit Refund')
		LEFT JOIN `tabFolio Ledger Entry` partner ON IFNULL(fp.transfer_group_key,'')!=''
			AND partner.property=e.property AND partner.folio=e.folio AND partner.source_name=fp.name
			AND partner.source_doctype='Folio Payment' AND partner.ledger!=e.ledger
			AND partner.business_date=e.business_date AND partner.description=e.description
		LEFT JOIN `tabPOS Order` bill ON bill.property=e.property AND """ + _native_bill_match() + """
		LEFT JOIN moved_pos ON moved_pos.source_name=e.source_name AND e.source_doctype='Folio Charge'
		WHERE e.property=%(p)s AND e.business_date BETWEEN %(s)s AND %(e)s AND e.ledger!='AR'
		GROUP BY e.ledger, e.source_doctype, kind, side ORDER BY e.ledger, kind, side""", params)
	src, city = _city_period(property, start, end)
	city_details = {}
	if city is not None:
		before, after, local_movements = city
		opening["AR"], closing["AR"] = before["balance"], after["balance"]
		city_details = {k: after[k] for k in ("city_receipts", "write_offs")}
		movements += local_movements
	components = defaultdict(lambda: defaultdict(float))
	debits, credits = defaultdict(float), defaultdict(float)
	for ledger, kind, side, debit, credit, explained in movements:
		debits[ledger] += flt(debit)
		credits[ledger] += flt(credit)
		if explained is not None:
			key = kind.lower().replace(" ", "_")
			if kind not in ("charges_posted", "pos_transfers"):
				key += "_" + side
			components[ledger][key] += flt(explained)
	missing = set()
	for ledger, component, expected in _unposted_sources(params):
		components[ledger][component] += flt(expected)
		missing.add(ledger)
	legacy, proof = [], []
	for ledger, label in LEDGERS:
		is_erp = ledger == "AR" and src.in_erp
		op = _round_currency(opening.get(ledger, 0), places)
		cl = _round_currency(closing.get(ledger, 0), places)
		details = city_details if ledger == "AR" else {}
		debit, credit = _round_currency(debits[ledger], places), _round_currency(credits[ledger], places)
		legacy_closing = cl
		if is_erp:
			result = {}
			if not src.unavailable:
				payload, _ = read_outlet_report(receivables_movement, property, str(start), str(end), optional=True)
				result = payload or {}
			op, cl = result.get("opening"), result.get("closing")
			for row in result.get("movements", []):
				components[ledger][row["reference"]] += flt(row["amount"])
			debit = credit = None
			legacy_closing = cl
			if cl is None and not src.unavailable and getdate(end) == getdate(get_business_date(property)):
				legacy_closing = _round_currency(sum(flt(r["balance"]) for r in src.rows), places)
			details = {"kept_in_erp": True, "unverified": src.unavailable}
		lines = [{"key": k, "amount": _round_currency(v, places)} for k, v in sorted(components[ledger].items())]
		diff = None if op is None or cl is None else _round_currency(cl - op - sum(c["amount"] for c in lines), places)
		proof.append({"ledger": "City" if ledger == "AR" else ledger, "source": "erp" if is_erp else "kamra",
		              **({"reason": "posting_missing", "message": frappe._("Missing ledger posting")} if ledger in missing else {}),
		              "opening": op, "closing": cl, "components": lines, "unexplained": diff,
		              "status": "Unverified" if diff is None else "Out of Balance" if diff or ledger in missing else "Balanced"})
		legacy.append({"ledger": ledger, "label": label, "brought_forward": op, "carried_forward": legacy_closing,
		               "debit": debit, "credit": credit, **details})
	return legacy, proof


def _city_period(property, start, end):
	"""Resolve ownership before any local opening, closing or movement read."""
	from kamra.erp_books import receivables_source
	src = receivables_source(property, strict=False)
	if src.in_erp:
		return src, None
	before = _city_ledger(property, add_days(start, -1))
	after = _city_ledger(property, end, start)
	movements = frappe.db.sql("""
		SELECT 'AR', kind, IF(credit != 0,'credit','debit') AS side, SUM(debit), SUM(credit), SUM(debit-credit)
		FROM `tabCity Ledger Entry` WHERE property=%s AND posting_date BETWEEN %s AND %s
		GROUP BY kind, side ORDER BY kind, side""", (property, start, end))
	return src, (before, after, movements)


def _city_ledger(property: str, d, start=None) -> dict:
	# Cumulative asset balance and the day's settlement components share the
	# same read, behind _city_period's ownership check.
	debit, credit, receipts, write_offs = frappe.db.sql("""
		SELECT COALESCE(SUM(e.debit), 0), COALESCE(SUM(e.credit), 0),
		       COALESCE(SUM(CASE WHEN e.posting_date BETWEEN %(s)s AND %(d)s AND e.kind='Payment' THEN e.credit-e.debit END),0),
		       COALESCE(SUM(CASE WHEN e.posting_date BETWEEN %(s)s AND %(d)s AND e.kind='Credit Note' AND NOT EXISTS (
		           SELECT 1 FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
		           WHERE f.property=e.property AND fp.parent=e.folio AND fp.posting_date=e.posting_date
		             AND fp.reference=CONCAT('city-ledger-back:',e.account) AND fp.amount=e.debit-e.credit
		       ) AND NOT EXISTS (
		           SELECT 1 FROM `tabCredit Note` cn
		           WHERE cn.property=e.property AND cn.status='Issued'
		             AND cn.credit_note_number=e.invoice_number AND cn.issue_date=e.posting_date
		             AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` fc
		                             WHERE fc.parent=cn.folio AND fc.charge_type='Allowance'
		                               AND fc.description LIKE CONCAT('Credit note ', cn.credit_note_number, ':%%'))
		       ) THEN e.credit-e.debit END),0)
		FROM `tabCity Ledger Entry` e WHERE e.property=%(p)s AND e.posting_date<=%(d)s""",
		{"p": property, "d": str(d), "s": str(start or d)})[0]
	return {"debit": flt(debit), "credit": flt(credit), "balance": flt(debit) - flt(credit),
	        "city_receipts": flt(receipts), "write_offs": flt(write_offs)}


def build(property: str, d) -> dict:
	from kamra.localization import financial_year_start, pack_for
	d = getdate(d)
	total_rooms = _room_nights(property, d, d)
	day_outlets = _outlet_data(property, d, d)
	balances, continuity = _period_balances(property, d, d, day_outlets["folio_source_refs"])
	return {
		"business_date": str(d),
		"total_rooms": total_rooms,
		"periods": [
			_period(property, "Day", d, d, total_rooms, outlet_data=day_outlets, balances_and_continuity=(balances, continuity)),
			_period(property, "Month to date", d.replace(day=1), d, total_rooms),
			_period(property, "Year to date", financial_year_start(pack_for(property), d), d,
			        total_rooms),
		],
		"balances": balances,
	}


@frappe.whitelist()
@require_roles("Finance", "Revenue Manager", "Night Auditor", "Kamra Agent")
def night_audit_report(property: str, date: str | None = None):
	"""The night audit report for a business date (default: the last one
	closed): rooms, food and beverage separately, each outlet, banquets,
	meal plans and minibar, other income, for the day, month to date and
	year to date, plus each ledger's balance brought and carried forward."""
	from kamra.authz import assert_property_access
	from kamra.business_date import get_business_date
	assert_property_access(property)
	return build(property, date or add_days(get_business_date(property), -1))
