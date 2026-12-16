"""Billing, service and deferral dates for signed folio lines."""
from datetime import timedelta

import frappe
from frappe.utils import getdate

ROOM_REVENUE_TYPES = ("Room", "Rate Adjustment")
BILLED_DAY = "fc.posting_date"
AS_OF_DATE = """fc.posting_date <= %(d)s AND IFNULL(fc.reversal_of, '') = ''
	AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` v WHERE v.parent = fc.parent
	                AND v.reversal_of = fc.name AND v.posting_date <= %(d)s)"""


def _package_element(alias):
	# A negative rate adjustment reduces the room price, even with a package key.
	return f"""(IFNULL({alias}.idempotency_key, '') LIKE 'pkg:%%'
	            AND {alias}.idempotency_key NOT LIKE 'pkg:%%:room:%%'
	            AND {alias}.charge_type != 'Room'
	            AND ({alias}.charge_type != 'Rate Adjustment' OR {alias}.amount > 0))"""


PACKAGE_ELEMENT = _package_element("fc")
# Voids copy the type and code but omit the key and invert the sign. Classify
# the original posting while summing the current row's signed net and tax.
REVENUE_KIND = """CASE WHEN fc.transaction_code = '9100' THEN 'Allowance'
                     WHEN fc.charge_type = 'Rate Adjustment' AND IF(orig.name IS NULL,
                       """ + PACKAGE_ELEMENT + ", " + _package_element("orig") + """) THEN
                       CASE WHEN tc.revenue_group IN ('Meal Plan', 'Minibar') THEN tc.revenue_group
                            WHEN tc.revenue_group IN ('F&B', 'Food & Beverage') THEN 'Food & Beverage'
                            ELSE 'Package' END
                     ELSE fc.charge_type END"""
SERVICE_DAY = "COALESCE(fc.stay_date, orig.stay_date, orig.posting_date, fc.posting_date)"
# Date-only queries do not join Transaction Code.
EARNED_DAY = ("CASE WHEN fc.charge_type = 'Room' AND IFNULL(fc.transaction_code, '') != '9100'"
              " AND IFNULL(fc.reversal_of, '') = '' THEN " + SERVICE_DAY
              + " ELSE GREATEST(" + SERVICE_DAY + ", fc.posting_date) END")
BILLED_IN_PERIOD = BILLED_DAY + " BETWEEN %(s)s AND %(e)s"
EARNED_IN_PERIOD = "(" + EARNED_DAY + ") BETWEEN %(s)s AND %(e)s"
# USALI 12th Ed day-use stay: flagged day-use whose checkout did not roll past check-in.
# An overstay converted to an overnight stay no longer matches.
DAY_USE_STAY = "(IFNULL(r.is_day_use,0)=1 AND COALESCE(r.check_out_business_date, r.check_out_date) <= r.check_in_date)"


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


def _category_postings(property, start, end, exclude_source_refs, audit_origin, *, basis=None):
	from kamra import net_basis
	from kamra.folio import STANDS_ON_ITS_DATE
	from kamra.room_statistics import POSTED_CATEGORY
	b = basis or net_basis.for_property(property)
	# The physical room is stamped when a share posts, so breaking the share
	# or moving the guest later never changes a closed night's room count.
	key = """CONCAT(CASE WHEN IFNULL(fc.share_room, '') != ''
	                     THEN CONCAT('room:', fc.share_room)
	                     ELSE CONCAT('stay:', COALESCE(fc.reservation, f.reservation))
	                END, '|', COALESCE(fc.stay_date, fc.posting_date))"""
	# The integration owns this optional custom field only on bridged sites.
	exclude = " AND IFNULL(fc.source_ref, '') NOT IN %(refs)s " if exclude_source_refs else ""
	params = {"p": property, "s": str(start), "e": str(end), "types": ROOM_REVENUE_TYPES,
	          "refs": tuple(exclude_source_refs), **b.params}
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
			        AND NOT COALESCE(""" + DAY_USE_STAY + """, 0)
			        THEN """ + key + """ END),
			  SUM(IF(""" + EARNED_IN_PERIOD + """, """ + b.net + """, 0)),
			  SUM(IF(""" + BILLED_IN_PERIOD + """, """ + b.net + """, 0)),
			  SUM((""" + b.net + """) * ((fc.posting_date < %(s)s) - ((""" + EARNED_DAY + """) < %(s)s))),
			  SUM(IF(""" + BILLED_IN_PERIOD + """ AND NOT (""" + EARNED_IN_PERIOD + """), """ + b.net + """, 0)),
			  SUM(IF(""" + EARNED_IN_PERIOD + """ AND NOT (""" + BILLED_IN_PERIOD + """), """ + b.net + """, 0)),
			  SUM(IF(""" + EARNED_IN_PERIOD + """, """ + b.vat + """, 0)) AS earned_vat,
			  COUNT(DISTINCT CASE WHEN COALESCE(fc.stay_date, fc.posting_date) BETWEEN %(s)s AND %(e)s
			        AND fc.charge_type = 'Room' AND """ + STANDS_ON_ITS_DATE + """
			        AND """ + DAY_USE_STAY + """
			        THEN """ + key + """ END) AS day_use_rooms,
			  SUM(IF(""" + EARNED_IN_PERIOD + """ AND """ + DAY_USE_STAY + """, """ + b.net + """, 0)) AS day_use_revenue
			FROM `tabFolio Charge` fc
			JOIN `tabFolio` f ON fc.parent = f.name
			LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
			LEFT JOIN `tabReservation` r ON r.name = COALESCE(fc.reservation, f.reservation)
			LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of
			""" + b.joins + """
			WHERE f.property = %(p)s AND (fc.posting_date BETWEEN %(s)s AND %(e)s
			       OR (fc.posting_date < %(s)s AND """ + SERVICE_DAY + """ >= %(s)s)
			       OR (fc.posting_date > %(e)s AND """ + SERVICE_DAY + """ <= %(e)s))
			  AND """ + REVENUE_KIND + """ IN %(types)s AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue','Payment')
			  AND IFNULL(fc.transaction_code,'') != '8900'
			""" + exclude + """ GROUP BY """ + POSTED_CATEGORY + """
			""",
			params)


def room_revenue(property_name, start_date, end_date, *, exclude_source_refs=(), audit_origin=False):
	from kamra import net_basis
	from kamra.ledger import _currency_places, _round_currency

	b = net_basis.for_property(property_name)
	rows = _category_postings(property_name, start_date, end_date, exclude_source_refs, audit_origin, basis=b)
	earned, billed, opening, ahead, released, earned_vat = (sum((row[i] or 0) for row in rows) for i in range(2, 8))
	day_use_rooms = sum(int(row[8] or 0) for row in rows)
	day_use_revenue = sum((row[9] or 0) for row in rows)
	if b.mode == net_basis.STANDALONE:
		return {"earned": float(earned), "billed": float(billed), "earned_vat": float(earned_vat),
		        "day_use_rooms": int(day_use_rooms), "day_use_revenue": float(day_use_revenue),
		        "deferral": {"opening": float(opening), "billed_ahead": float(ahead),
		                     "released": float(released), "closing": float(opening + ahead - released)},
		        "categories": [(category, rooms, float(net or 0)) for category, rooms, net, *_ in rows],
		        "day_use_by_category": [
		            (row[0], int(row[8] or 0), float(row[9] or 0)) for row in rows if row[8] or row[9]
		        ]}
	places = _currency_places(property_name)
	opening_r = _round_currency(opening, places)
	ahead_r = _round_currency(ahead, places)
	released_r = _round_currency(released, places)
	return {"earned": _round_currency(earned, places), "billed": _round_currency(billed, places),
	        "earned_vat": _round_currency(earned_vat, places),
	        "day_use_rooms": int(day_use_rooms), "day_use_revenue": _round_currency(day_use_revenue, places),
	        "deferral": {"opening": opening_r, "billed_ahead": ahead_r,
	                     "released": released_r, "closing": _round_currency(opening_r + ahead_r - released_r, places)},
	        "categories": [(category, rooms, _round_currency(net or 0, places)) for category, rooms, net, *_ in rows],
	        "day_use_by_category": [
	            (row[0], int(row[8] or 0), _round_currency(row[9] or 0, places)) for row in rows if row[8] or row[9]
	        ]}


def daily_room_revenue(property_name, start_date, end_date):
	day, end = getdate(start_date), getdate(end_date)
	daily = {}
	while day <= end:
		daily[str(day)] = room_revenue(property_name, day, day)
		day += timedelta(days=1)
	return daily
