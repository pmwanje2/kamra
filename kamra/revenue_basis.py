"""Billing, service and deferral dates for signed folio lines."""
from datetime import timedelta

import frappe
from frappe.utils import getdate

ROOM_REVENUE_TYPES = ("Room", "Rate Adjustment")
BILLED_DAY = "fc.posting_date"
# TC 9100 always posts an allowance, even on a legacy row carrying a Room label.
REVENUE_KIND = "CASE WHEN fc.transaction_code = '9100' THEN 'Allowance' ELSE fc.charge_type END"
SERVICE_DAY = "COALESCE(fc.stay_date, orig.stay_date, orig.posting_date, fc.posting_date)"
EARNED_DAY = ("CASE WHEN " + REVENUE_KIND + " = 'Room' AND IFNULL(fc.reversal_of, '') = '' THEN " + SERVICE_DAY
              + " ELSE GREATEST(" + SERVICE_DAY + ", fc.posting_date) END")
BILLED_IN_PERIOD = BILLED_DAY + " BETWEEN %(s)s AND %(e)s"
EARNED_IN_PERIOD = "(" + EARNED_DAY + ") BETWEEN %(s)s AND %(e)s"


def billed_day(line):
	return getdate(line["posting_date"])


def earned_day(line):
	billed = billed_day(line)
	stay = line.get("stay_date")
	if not stay and line.get("reversal_of"):
		original = frappe.db.get_value("Folio Charge", line["reversal_of"], ["stay_date", "posting_date"])
		if original:
			stay = original[0] or original[1]
	stay = getdate(stay) if stay else billed
	if line["charge_type"] == "Room" and line.get("transaction_code") != "9100" and not line.get("reversal_of"):
		return stay
	return max(billed, stay)


def balance_sheet_credit(kind, code):
	"""Identify cutover and settlement codes that carry no operating revenue."""
	if code == "8900" or kind == "Opening Balance":
		return "opening_balance"
	if code in ("9001", "9002", "9003", "9004") or kind in ("Advance", "Security Deposit", "Deposit", "Transfer"):
		return "settlement"
	return None


def allowance_bucket(kind, code, group, prior_day=False):
	"""Classify signed allowances separately from receipts and carried balances."""
	if balance_sheet_credit(kind, code) or (code != "9100" and kind not in ("Allowance", "Discount")):
		return None
	if prior_day:
		return "prior_day_corrections"
	if group in ("Rooms", "Room"):
		return "rooms"
	if group in ("F&B", "Food & Beverage", "Minibar", "Meal Plan"):
		return "fnb"
	if group and group not in ("Allowance", "Discount", "Adjustment"):
		return "other"
	return "unallocated"


def _category_postings(property, start, end, exclude_source_refs, audit_origin):
	from kamra.folio import STANDS_ON_ITS_DATE
	from kamra.room_statistics import POSTED_CATEGORY
	# The physical room is stamped when a share posts, so breaking the share
	# or moving the guest later never changes a closed night's room count.
	key = """CONCAT(CASE WHEN IFNULL(fc.share_room, '') != ''
	                     THEN CONCAT('room:', fc.share_room)
	                     ELSE CONCAT('stay:', COALESCE(fc.reservation, f.reservation))
	                END, '|', COALESCE(fc.stay_date, fc.posting_date))"""
	# The integration owns this optional custom field only on bridged sites.
	exclude = " AND IFNULL(fc.source_ref, '') NOT IN %(refs)s " if exclude_source_refs else ""
	params = {"p": property, "s": str(start), "e": str(end), "types": ROOM_REVENUE_TYPES,
	          "refs": tuple(exclude_source_refs)}
	from kamra.audit_report import _exclude_venue_postings
	if audit_origin:
		from kamra.audit_report import _ORDER_PATTERN, _exclude_refs, _folio_revenue_origin
		exclude = _folio_revenue_origin() + _exclude_refs(exclude_source_refs)
		params["order_pattern"] = _ORDER_PATTERN
	else:
		exclude += _exclude_venue_postings()
	return frappe.db.sql(
			"""
			SELECT """ + POSTED_CATEGORY + """,
			  COUNT(DISTINCT CASE WHEN COALESCE(fc.stay_date, fc.posting_date) BETWEEN %(s)s AND %(e)s
			        AND fc.charge_type = 'Room' AND """ + STANDS_ON_ITS_DATE + """
			        THEN """ + key + """ END),
			  SUM(IF(""" + EARNED_IN_PERIOD + """, fc.amount, 0)),
			  SUM(IF(""" + BILLED_IN_PERIOD + """, fc.amount, 0)),
			  SUM(fc.amount * ((fc.posting_date < %(s)s) - ((""" + EARNED_DAY + """) < %(s)s))),
			  SUM(IF(""" + BILLED_IN_PERIOD + """ AND NOT (""" + EARNED_IN_PERIOD + """), fc.amount, 0)),
			  SUM(IF(""" + EARNED_IN_PERIOD + """ AND NOT (""" + BILLED_IN_PERIOD + """), fc.amount, 0))
			FROM `tabFolio Charge` fc
			JOIN `tabFolio` f ON fc.parent = f.name
			LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
			LEFT JOIN `tabReservation` r ON r.name = COALESCE(fc.reservation, f.reservation)
			LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of
			WHERE f.property = %(p)s AND (fc.posting_date BETWEEN %(s)s AND %(e)s
			       OR (fc.posting_date < %(s)s AND """ + SERVICE_DAY + """ >= %(s)s)
			       OR (fc.posting_date > %(e)s AND """ + SERVICE_DAY + """ <= %(e)s))
			  AND """ + REVENUE_KIND + """ IN %(types)s AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue','Payment')
			  AND IFNULL(fc.transaction_code,'') != '8900'
			""" + exclude + """ GROUP BY """ + POSTED_CATEGORY + """
			""",
			params)


def room_revenue(property_name, start_date, end_date, *, exclude_source_refs=(), audit_origin=False):
	rows = _category_postings(property_name, start_date, end_date, exclude_source_refs, audit_origin)
	earned, billed, opening, ahead, released = (sum(row[i] for row in rows) for i in range(2, 7))
	return {"earned": float(earned), "billed": float(billed),
	        "deferral": {"opening": float(opening), "billed_ahead": float(ahead),
	                     "released": float(released), "closing": float(opening + ahead - released)},
	        "categories": [(category, rooms, float(net)) for category, rooms, net, *_ in rows]}


def daily_room_revenue(property_name, start_date, end_date):
	day, end = getdate(start_date), getdate(end_date)
	daily = {}
	while day <= end:
		daily[str(day)] = room_revenue(property_name, day, day)
		day += timedelta(days=1)
	return daily
