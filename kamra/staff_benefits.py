"""Employee eligibility and policy adapters shared by reservations and folios."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_DOWN

import frappe
from frappe import _
from frappe.utils import cint


GROUPS = ("Room", "F&B", "Spa", "Laundry", "Minibar", "Experience")
ALIASES = {"Food & Beverage": "F&B"}


def refuse():
	frappe.throw(_("Staff discount policy refused this benefit."))


def employee(name):
	if not name or not frappe.db.exists("DocType", "Employee"):
		refuse()
	row = frappe.db.get_value("Employee", name, ["status", "user_id"], as_dict=True, for_update=True)
	if not row or row.status != "Active":
		refuse()
	return row


def policy_results(hook, **kwargs):
	from kamra.hook_values import hook_values
	return [frappe.get_attr(path)(**kwargs) for path in hook_values(hook)]


def number(value):
	try:
		n = Decimal(str(value))
	except (ValueError, InvalidOperation):
		refuse()
	if not n.is_finite() or n < 0:
		refuse()
	return n


def check_limit(policy, amount):
	if not isinstance(policy, dict) or policy.get("approved") is not True:
		refuse()
	if policy.get("remaining_cap") is not None and number(amount) > number(policy["remaining_cap"]):
		refuse()


def require_staff_supervisor(user):
	roles = set(frappe.get_roles(user)) if user else set()
	if user in (None, "Administrator", "Guest") or "Kamra Agent" in roles or not roles.intersection({"Hotel Admin", "Finance"}):
		refuse()


def _apply_room_policy(doc, beneficiary, amount, previous_amount):
	for policy in policy_results("kamra_staff_discount_policy_check", property=doc.property,
	                             staff_beneficiary=beneficiary, reservation=doc.name,
	                             amount=float(amount), previous_amount=previous_amount):
		check_limit(policy, amount)


def release_room_benefit(doc, old):
	"""Notify providers of the credit even when the former beneficiary is now ineligible."""
	if old and old.get("staff_beneficiary") and old.get("staff_benefit_amount"):
		policy_results("kamra_staff_discount_policy_check", property=doc.property, reservation=doc.name,
		               staff_beneficiary=old.staff_beneficiary, amount=0, previous_amount=old.staff_benefit_amount)


def record_room_benefit(doc, old):
	"""Check the net room benefit in property currency. A room policy is optional.
	Each installed policy must return approved=True and may set remaining_cap,
	including credit for the reservation being replaced."""
	from kamra.pricing import billable_children, billing_room_type, nightly_billing_room_types, quote
	employee(doc.staff_beneficiary)
	standard = quote(doc.property, billing_room_type(doc), doc.check_in_date, doc.check_out_date,
	                 adults=doc.adults, children=billable_children(doc), exclude_reservation=doc.name,
	                 billing_types_by_date=nightly_billing_room_types(doc))
	# The locked daily rates spread the whole tariff. The quote's room
	# component already excludes the levy, on both sides of this comparison.
	booked_room = sum(number(n.rate) for n in doc.night_rates)
	if standard.get("room_levy_inclusive") and doc.get("quote_snapshot"):
		snapshot = frappe.parse_json(doc.quote_snapshot)
		if snapshot.get("room_total") is not None:
			booked_room = number(snapshot["room_total"])
	amount = max(Decimal(0), number(standard["room_total"]) - booked_room)
	previous = 0
	if old and old.get("staff_beneficiary") == doc.staff_beneficiary:
		previous = old.get("staff_benefit_amount") or 0
	else:
		release_room_benefit(doc, old)
	_apply_room_policy(doc, doc.staff_beneficiary, amount, previous)
	doc.staff_benefit_amount = float(amount)


def scope(revenue_groups, charge_types):
	if revenue_groups is not None and charge_types is not None:
		refuse()
	raw = revenue_groups if revenue_groups is not None else charge_types
	if raw is None:
		return ("Room",)
	if isinstance(raw, str):
		raw = frappe.parse_json(raw) if raw.startswith("[") else [raw]
	if not isinstance(raw, (tuple, list)) or not raw or any(not isinstance(g, str) for g in raw):
		refuse()
	result = tuple(dict.fromkeys(ALIASES.get(g, g) for g in raw))
	if any(g not in GROUPS for g in result):
		refuse()
	return result


def folio_policy(doc, beneficiary, groups):
	"""One resolver returns approved, percentages keyed by group, exclude_alcohol
	and optionally remaining_cap in property currency, compared to the pre-tax net
	discount total. Employee locking serializes
	checks and writes for the same beneficiary within the posting transaction."""
	if not beneficiary:
		return None
	employee(beneficiary)
	policies = policy_results("kamra_resolve_staff_folio_discount", property=doc.property,
	                          folio=doc.name, staff_beneficiary=beneficiary, revenue_groups=list(groups))
	if len(policies) != 1:
		refuse()
	policy = policies[0]
	check_limit(policy, 0)
	if not isinstance(policy.get("percentages"), dict) or not isinstance(policy.get("exclude_alcohol"), bool):
		refuse()
	return policy


def adjustment_codes(prop, groups):
	codes = {}
	fields = ["name", "property", "charge_type", "revenue_group"]
	if frappe.get_meta("Transaction Code").has_field("parent_department"):
		fields.append("parent_department")
	rows = frappe.get_all("Transaction Code", filters={"txn_type": "Adjustment", "disabled": 0},
	                      fields=fields, order_by="name")
	for row in sorted(rows, key=lambda r: not bool(r.property)):
		if row.property and row.property != prop:
			continue
		for field in ("charge_type", "parent_department", "revenue_group"):
			group = ALIASES.get(row.get(field), row.get(field))
			if group in GROUPS:
				if group in groups and group != "Room":
					codes.setdefault(group, row.name)
				break
	return codes


def charge_group(row, policy, beverage_code=None):
	group = ALIASES.get(row.charge_type, row.charge_type)
	code = row.get("transaction_code")
	if policy and policy["exclude_alcohol"] and (cint(row.get("is_alcohol")) or code == "2010" or (code and code == beverage_code)
			or (code and frappe.db.get_value("Transaction Code", code, "is_alcohol"))):
		return None
	if group == "Misc":
		if row.get("experience"):
			return "Experience"
		if code:
			return frappe.db.get_value("Transaction Code", code, "revenue_group")
	return group


def available_discounts(doc, groups, policy, voided, approving_request, places):
	"""Reserve each pending amount once. Posted amounts follow live allowance
	lines by voucher serial, including split lines and partial voids. The folio
	writer holds the folio lock while checking and creating a request or posting."""
	used = defaultdict(Decimal)
	query = dict(fieldname=["name", "discount_group", "gst_rate", "amount", "serial", "staff_beneficiary"],
	             for_update=bool(doc.flags.for_update), as_dict=True)
	for req in frappe.db.get_values("Allowance Request", filters={"folio": doc.name, "status": "Pending"}, **query):
		if req.staff_beneficiary and req.name != approving_request:
			used[req.discount_group, float(req.gst_rate or 0)] += number(req.amount)

	posted = [c for c in doc.charges if c.get("allowance_serial") and c.charge_type == "Allowance"
	          and c.name not in voided and not c.get("reversal_of") and c.amount < 0]
	if posted:
		serials = list({c.allowance_serial for c in posted})
		by_serial = {r.serial: r.discount_group for r in frappe.db.get_values(
			"Allowance Request", filters={"serial": ("in", serials)}, **query
		) if r.staff_beneficiary}
		for c in posted:
			if c.allowance_serial in by_serial:
				used[by_serial[c.allowance_serial], float(c.gst_rate or 0)] += number(-c.amount)

	available = {}
	remaining = defaultdict(Decimal)
	for (group, tax), charges in groups.items():
		pct = number(policy["percentages"].get(group, 0))
		if pct > 100:
			refuse()
		ceiling = charges["base"] * pct / 100
		remaining[group] += ceiling
		available[group, tax] = max(Decimal(0), ceiling - used[group, tax])
	for (group, tax), amount in used.items():
		remaining[group] -= amount

	# A void or rate change can reduce a group's base in a different tax
	# bucket. Enforce the group ceiling as well as each tax bucket's limit.
	unit = Decimal(1).scaleb(-places)
	for key, amount in available.items():
		group, tax = key
		share = min(amount, max(Decimal(0), remaining[group]))
		available[key] = share.quantize(unit, rounding=ROUND_DOWN)
		remaining[group] -= available[key]
	return available
