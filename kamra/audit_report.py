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
  lines posted to a folio start with its "EVT-..." name and are left out
  of the folio figures, so they count once.
- room revenue is Room and Rate Adjustment (kamra.room_statistics), the
  same revenue ADR and RevPAR divide; a discount posted on its own line (a
  booking voucher: Discount, booked to the Adjustment group) is with the
  allowances; the room levy is a tax collected for someone else, not
  revenue
- brought forward / carried forward: the Guest, Advance deposit and City
  ledger (AR) balances before and after the day, with the day's movement

The year starts where the country pack says (India: 1 April, the
financial year); everywhere else on 1 January.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_days, flt, getdate

from kamra.authz import require_roles
from kamra.folio import NOT_VOIDED

FOLIO_SKIP = ("Opening Balance", "Room Levy")
FNB_TYPES = ("Food & Beverage",)
LEDGERS = (("Guest", "Guest ledger"), ("Deposit", "Advance deposits"), ("AR", "City ledger"), ("Package", "Package ledger"))


# the folio's own lines in no other column: room revenue
# (room_statistics.ROOM_REVENUE_TYPES), meal plans and minibar, the
# allowances and discounts, food and beverage
NOT_OTHER = ("Room", "Rate Adjustment", "Discount", "Meal Plan", "Minibar", "Allowance")


def _exclude_refs(refs):
	# Standalone sites do not have the bridge's source_ref custom field.
	return " AND IFNULL(fc.source_ref, '') NOT IN %(refs)s " if refs else ""


def _folio(property: str, start, end, exclude_source_refs=()) -> dict:
	row = frappe.db.sql(
		"""
		SELECT
		  COALESCE(SUM(CASE WHEN fc.charge_type IN ('Meal Plan', 'Minibar')
		        THEN fc.amount END), 0) AS meal_plan_minibar,
		  COALESCE(SUM(CASE WHEN fc.charge_type IN %(fnb)s
		        AND fc.is_alcohol = 0 AND IFNULL(tc.is_alcohol, 0) = 0
		        THEN fc.amount END), 0) AS food,
		  COALESCE(SUM(CASE WHEN fc.charge_type IN %(fnb)s
		        AND (fc.is_alcohol = 1 OR IFNULL(tc.is_alcohol, 0) = 1)
		        THEN fc.amount END), 0) AS beverage,
		  COALESCE(SUM(CASE WHEN fc.charge_type IN ('Allowance', 'Discount')
		        THEN fc.amount END), 0) AS allowances,
		  COALESCE(SUM(CASE WHEN fc.charge_type NOT IN %(not_other)s
		        AND fc.charge_type NOT IN %(fnb)s AND fc.charge_type NOT IN %(skip)s
		        THEN fc.amount END), 0) AS other
		""" + _FOLIO_FROM + _exclude_refs(exclude_source_refs),
		{"p": property, "s": start, "e": end, "skip": FOLIO_SKIP, "fnb": FNB_TYPES,
		 "not_other": NOT_OTHER, "refs": tuple(exclude_source_refs), "order_pattern": _ORDER_PATTERN}, as_dict=True)[0]
	return {k: flt(v) for k, v in row.items()}


# The greedy prefix selects the last eligible marker; \K returns only the key.
# Older reversals may carry a reason after it when the original line is unavailable.
_ORDER_PATTERN = r"(?s)^.*[(]\KORD-[^()[:space:]]+(?=[)](?:[[:space:]]*$| - ))"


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
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabPOS Order` native_order
		      WHERE native_order.name = REGEXP_SUBSTR(COALESCE(orig.description, fc.description), %(order_pattern)s) AND native_order.property = f.property)
		  AND IFNULL(fc.description, '') NOT LIKE 'EVT-%%'
"""
_FOLIO_FROM = _FOLIO_JOINS + _FOLIO_FILTER


def departments(property: str, start, end) -> list[dict]:
	"""Revenue by operating department for a date range: rooms, each outlet,
	banquets, then each minor department (laundry, spa, taxi...) on its own
	line. Same figures as the night audit report, which sums the minor ones
	as "other"."""
	from kamra.ledger import _currency_places, _round_currency
	places = _currency_places(property)
	period = _period(property, "", start, end, 0)
	rows = []
	for dept in period["usali_departments"]:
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
	from kamra.outlet_checks import outlet_revenue_summary, read_outlet_report, outlet_warning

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


def _local_outlets(property, start, end):
	from kamra.ledger import _currency_places, _round_currency
	places = _currency_places(property)
	rows = frappe.db.sql(
		"""
		SELECT o.outlet, o.name AS bill, o.subtotal, o.discount_amount, o.paid, o.payment_mode, o.guests, o.order_total, o.customer_name, o.room,
		       COALESCE(SUM(CASE WHEN mi.is_alcohol = 1 OR IFNULL(tc.is_alcohol, 0) = 1 THEN i.amount END), 0) AS bev,
		       COALESCE(SUM(CASE WHEN IFNULL(mi.is_alcohol, 0) = 0 AND IFNULL(tc.is_alcohol, 0) = 0 THEN i.amount END), 0) AS food
		FROM `tabPOS Order` o
		JOIN `tabPOS Order Item` i ON i.parent = o.name AND i.voided = 0
		LEFT JOIN `tabMenu Item` mi ON mi.name = i.menu_item
		LEFT JOIN `tabTransaction Code` tc ON tc.name = mi.transaction_code
		WHERE o.property = %(p)s AND o.status = 'Delivered' AND o.nc = 0
		  AND COALESCE(o.business_date, DATE(o.creation)) BETWEEN %(s)s AND %(e)s
		GROUP BY o.name
		""", {"p": property, "s": start, "e": end}, as_dict=True)
	if not rows:
		return {"outlets": [], "folio_source_refs": [], "payments_by_mode": [], "direct_postings": [], "taxes_by_account": []}
	# a bill charged to a room is revenue only while its charge stands on a
	# folio: a void at the desk reverses the line (a transfer keeps the order
	# number in it) but leaves the order Delivered, so it counted as sold
	to_room = [r.bill for r in rows if not r.paid]
	room_tax = dict(frappe.db.sql("""
		SELECT REGEXP_SUBSTR(fc.description, %(order_pattern)s) AS bill, SUM(fc.gst_amount)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name = fc.parent
		WHERE f.property = %(p)s AND fc.parenttype = 'Folio'
		  AND fc.posting_date >= %(start)s AND """ + NOT_VOIDED + """
		GROUP BY bill HAVING bill IN %(b)s""",
		{"b": tuple(to_room), "p": property, "start": start, "order_pattern": _ORDER_PATTERN})) if to_room else {}
	# A native cashier receipt stores what the till actually collected, including tax.
	receipts = dict(frappe.db.sql("""
		SELECT pos_order, SUM(amount) FROM `tabCashier Transaction`
		WHERE property=%(p)s AND business_date BETWEEN %(s)s AND %(e)s AND pos_order IS NOT NULL
		GROUP BY pos_order""", {"p": property, "s": start, "e": end}))
	payments = {}
	direct_postings = []
	from kamra.masters import payment_tender_type
	direct_bill_modes = {mode for mode in {r.payment_mode for r in rows if r.paid}
	                     if payment_tender_type(mode, property) == "Company Credit"}
	config = {row.name: row for row in frappe.get_all(
		"POS Outlet", filters={"property": property, "name": ("in", sorted({r.outlet for r in rows}))},
		fields=["name", "outlet_name", "outlet_type", "gst_rate"], limit_page_length=0)}
	out: dict[str, dict] = {}
	for r in rows:
		if not r.paid and r.bill not in room_tax:
			continue
		gross = flt(r.food) + flt(r.bev)
		keep = 1 - (flt(r.discount_amount) / gross) if gross else 0
		o = out.setdefault(r.outlet, {"outlet": r.outlet, "bills": 0, "food": 0.0,
		                              "beverage": 0.0, "to_rooms": 0.0, "tax": 0.0, "other": 0.0,
		                              "covers": 0, "discounts": 0.0, "direct_payments": 0.0, "direct_bill": 0.0,
		                              "usali_department": "Food & Beverage"})
		net = flt(r.order_total)
		if not r.paid:
			tax = flt(room_tax.get(r.bill))
		elif r.bill in receipts:
			tax = flt(receipts[r.bill]) - net
		else:
			# Legacy paid bills without a till entry only retain the printable bill basis.
			from kamra.pos import _bill_tax_at_rate
			tax = _bill_tax_at_rate(net, (config.get(r.outlet) or {}).get("gst_rate"))[1]
			o["tax_basis"] = "Printed bill"
		mode = r.payment_mode if r.paid else "Room Charge"
		direct_bill = bool(r.paid and mode in direct_bill_modes)
		key = (r.outlet, mode, not r.paid)
		payment = payments.setdefault(key, {"outlet": r.outlet, "mode": mode, "txns": 0, "amount": 0.0,
		                                    "is_room_charge": not r.paid, "is_direct_bill": direct_bill})
		payment["amount"] += net + tax
		payment["txns"] += 1
		o["tax"] += tax
		if direct_bill:
			o["direct_bill"] += net + tax
			direct_postings.append({"outlet": r.outlet, "posting_type": "Direct bill", "reference": r.bill,
			                        "party": r.customer_name, "room": r.room, "folio": None, "amount": net + tax})
		elif r.paid:
			o["direct_payments"] += net + tax
		o["discounts"] += flt(r.discount_amount)
		o["covers"] += int(r.guests or 0)
		o["bills"] += 1
		o["food"] += flt(r.food) * keep
		o["beverage"] += flt(r.bev) * keep
		if not r.paid:
			o["to_rooms"] += gross * keep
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
	from kamra.ledger import _round_currency
	def line(name, net=0, tax=0, children=(), key=None):
		return {"key": key or name, "name": name, "net": _round_currency(net, places),
		        "tax": _round_currency(tax, places), "gross": _round_currency(net + tax, places),
		        "children": list(children)}

	def parent(name, rows):
		return line(name, sum(r["net"] for r in rows), sum(r["tax"] for r in rows), rows)

	fnb, catering, others = [], [], []
	outlet_groups = {"Food & Beverage": fnb, "Banquets & Catering": catering}
	for o in outlets:
		target = outlet_groups.get(o["usali_department"], others)
		target.append(line(o["name"], o["total"], o["tax"], key="outlet:" + o["outlet"]))
	folio = frappe.db.sql("SELECT fc.charge_type, SUM(fc.amount), SUM(fc.gst_amount)" + _FOLIO_FROM
	                      + _exclude_refs(refs) + " GROUP BY fc.charge_type ORDER BY fc.charge_type",
	                      {"p": property, "s": start, "e": end, "refs": tuple(refs), "order_pattern": _ORDER_PATTERN})
	room_tax = levy = allowances = allowance_tax = 0
	for kind, amount, tax in folio:
		net, tax = flt(amount), flt(tax)
		if kind in ("Room", "Rate Adjustment"):
			room_tax += tax
		elif kind in ("Allowance", "Discount"):
			allowances += net
			allowance_tax += tax
		elif kind == "Room Levy":
			levy += net + tax
		elif kind in ("Minibar", "Meal Plan"):
			fnb.append(line(kind, net, tax))
		elif kind in FNB_TYPES:
			fnb.append(line("Food and beverage on folios", net, tax))
		elif kind != "Opening Balance":
			others.append(line(kind, net, tax))
	if catering and banquet["functions"]:
		catering.append(line("Venue bookings", banquet["total"], banquet["tax"]))
	banquets = (parent("Banquets & Catering", catering) if catering else
	           line("Banquets & Catering", banquet["total"], banquet["tax"]))
	return [line("Rooms", rooms["room_revenue"], room_tax), parent("Food & Beverage", fnb), banquets,
	        parent("Other Operated Departments", others), line("Allowances & Discounts", allowances, allowance_tax),
	        line("Taxes & Levies", 0, levy)]


def _available_room_nights(property, start, end, inventory):
	from kamra.business_date import get_business_date
	from kamra.reports import _out_of_order

	if not inventory:
		return 0
	start, end = getdate(start), getdate(end)
	business = getdate(get_business_date(property))
	past_end = min(getdate(add_days(end, 1)), business)
	blocks = frappe.db.sql("""
		SELECT room, from_date, to_date FROM `tabRoom Block`
		WHERE property=%s AND block_status='Active' AND reason='Maintenance'
		  AND from_date < %s AND to_date > %s ORDER BY room, from_date""",
		(property, past_end, start)) if start < past_end else []
	excluded = 0
	last_end = {}
	for room, begins, ends in blocks:
		lo = max(start, begins, last_end.get(room, start))
		hi = min(past_end, ends)
		excluded += max(0, (hi - lo).days)
		last_end[room] = max(lo, hi)
	open_days = max(0, (end - max(start, business)).days + 1)
	if open_days:
		excluded += open_days * _out_of_order(property, str(business), True)
	return max(0, inventory * ((end - start).days + 1) - excluded)


def _period(property: str, label: str, start, end, total_rooms: int, *, outlet_data=None) -> dict:
	from kamra.ledger import _currency_places, _round_currency
	from kamra.room_statistics import category_rules, posted_rooms, room_figures
	places = _currency_places(property)
	summary = outlet_data or _outlet_data(property, start, end)
	outlets, refs = summary["outlets"], summary["folio_source_refs"]
	f = _folio(property, start, end, exclude_source_refs=refs)
	rules = category_rules(property)
	rooms = posted_rooms(property, start, end, rules, exclude_source_refs=refs)
	banq = _banquets(property, start, end)
	# the restaurants' bills, plus F&B posted on folios some other way
	fnb = [o for o in outlets if o["usali_department"] == "Food & Beverage"]
	food = sum(o["food"] for o in fnb) + f["food"]
	bev = sum(o["beverage"] for o in fnb) + f["beverage"]
	nights = rooms["rooms_sold"]
	available = _available_room_nights(property, start, end, total_rooms)
	# ADR, RevPAR and occupancy as every report counts them, by the
	# property's rate categories (kamra.room_statistics)
	figures = room_figures(rules, room_revenue=rooms["room_revenue"], rooms_sold=nights,
	                       by_category=rooms["by_category"], occupancy_rooms=available)
	# discounts and allowances given after a charge (negative) get their own
	# column: inside "other" they made it negative and hid the other income
	tree = _department_tree(property, start, end, refs, rooms, outlets, banq, places)
	total = sum(row["net"] for row in tree)
	tax = sum(row["tax"] for row in tree)
	net_by_department = {row["name"]: row["net"] for row in tree}
	# Pass-throughs go into the settlement equation but not operating revenue.
	folio_pass = frappe.db.sql("""
		SELECT COALESCE(SUM(fc.amount + IFNULL(fc.gst_amount,0)),0)
		FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabTransaction Code` tc ON tc.name=fc.transaction_code
		WHERE f.property=%(p)s AND fc.posting_date BETWEEN %(s)s AND %(e)s
		  AND (fc.charge_type='Outlet Tip' OR tc.txn_type='Non-Revenue')
		  AND fc.charge_type NOT IN ('Room Levy','Opening Balance')
		""" + _exclude_refs(refs), {"p":property, "s":start, "e":end, "refs":tuple(refs)})[0][0]
	pass_through = flt(folio_pass) + sum(o.get(k, 0) for o in outlets for k in ("tips","service_charge","round_off"))
	return {
		"outlet_warning": summary.get("outlet_warning"),
		"label": label, "from_date": str(start), "to_date": str(end),
		"rooms_sold": nights, "available_rooms": available,
		"trevpar": _round_currency(total / available, places) if available else 0,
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
		"allowances": f["allowances"],
		"total_revenue": _round_currency(total, places),
		"outlets": outlets, "banquet": banq,
	}


def _balances(property: str, d) -> list[dict]:
	from kamra.business_date import get_business_date
	from kamra.erp_books import receivables_source
	from kamra.ledger import _currency_places, _round_currency
	from kamra.ledger import ledger_balances as guarded
	from kamra.night_audit import _raw
	# the report's own role check has run; the ledger endpoint's is narrower
	ledger_balances = _raw(guarded)
	places = _currency_places(property)
	before = {r["ledger"]: r for r in ledger_balances(property, str(add_days(d, -1)))["ledgers"]}
	after = {r["ledger"]: r for r in ledger_balances(property, str(d))["ledgers"]}
	src = receivables_source(property, strict=False)
	if not src.in_erp:
		# the city ledger is what companies owe: City Ledger Entry, as the
		# Receivables screen and the credit limit check read it, so a company
		# payment not yet applied to a folio counts too
		before["AR"], after["AR"] = _city_ledger(property, add_days(d, -1)), _city_ledger(property, d)
	out = []
	for key, label in LEDGERS:
		if key == "AR" and src.in_erp:
			# While the ERP keeps receivables, never read stale City Ledger Entry.
			# Only the live balance for the current business date is known here.
			if src.unavailable:
				carried = None
			elif str(getdate(d)) == str(getdate(get_business_date(property))):
				carried = _round_currency(sum(flt(r["balance"]) for r in src.rows), places)
			else:
				carried = None
			out.append({
				"ledger": key, "label": label,
				"brought_forward": None, "debit": None, "credit": None,
				"carried_forward": carried,
				"kept_in_erp": True, "unverified": src.unavailable,
			})
		else:
			out.append({
				"ledger": key, "label": label,
				"brought_forward": _round_currency(before[key]["balance"], places),
				"debit": _round_currency(after[key]["debit"] - before[key]["debit"], places),
				"credit": _round_currency(after[key]["credit"] - before[key]["credit"], places),
				"carried_forward": _round_currency(after[key]["balance"], places),
				**({k: after[key][k] for k in ("city_receipts", "write_offs")} if key == "AR" else {}),
			})
	return out


def _city_ledger(property: str, d) -> dict:
	# Cumulative asset balance and the day's settlement components share the
	# same read, behind _balances' native-receivables ownership check.
	debit, credit, receipts, write_offs = frappe.db.sql("""
		SELECT COALESCE(SUM(e.debit), 0), COALESCE(SUM(e.credit), 0),
		       COALESCE(SUM(CASE WHEN e.posting_date=%(d)s AND e.kind='Payment' THEN e.credit-e.debit END),0),
		       COALESCE(SUM(CASE WHEN e.posting_date=%(d)s AND e.kind='Credit Note' AND NOT EXISTS (
		           SELECT 1 FROM `tabFolio Payment` fp JOIN `tabFolio` f ON f.name=fp.parent
		           WHERE f.property=e.property AND fp.parent=e.folio AND fp.posting_date=e.posting_date
		             AND fp.reference=CONCAT('city-ledger-back:',e.account) AND fp.amount=e.debit-e.credit
		       ) THEN e.credit-e.debit END),0)
		FROM `tabCity Ledger Entry` e WHERE e.property=%(p)s AND e.posting_date<=%(d)s""",
		{"p": property, "d": str(d)})[0]
	return {"debit": flt(debit), "credit": flt(credit), "balance": flt(debit) - flt(credit),
	        "city_receipts": flt(receipts), "write_offs": flt(write_offs)}


def build(property: str, d) -> dict:
	from kamra.localization import financial_year_start, pack_for
	d = getdate(d)
	total_rooms = frappe.db.count("Room", {"property": property}) or 0
	return {
		"business_date": str(d),
		"total_rooms": total_rooms,
		"periods": [
			_period(property, "Day", d, d, total_rooms),
			_period(property, "Month to date", d.replace(day=1), d, total_rooms),
			_period(property, "Year to date", financial_year_start(pack_for(property), d), d,
			        total_rooms),
		],
		"balances": _balances(property, d),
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
