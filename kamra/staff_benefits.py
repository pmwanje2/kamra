"""Employee eligibility and policy adapters shared by reservations and folios."""
from decimal import Decimal, InvalidOperation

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


def record_room_benefit(doc, old):
	"""Check the net room benefit in property currency. A room policy is optional.
	Each installed policy must return approved=True and may set remaining_cap,
	including credit for the reservation being replaced."""
	from kamra.pricing import billable_children, billing_room_type, nightly_billing_room_types, quote
	employee(doc.staff_beneficiary)
	standard = quote(doc.property, billing_room_type(doc), doc.check_in_date, doc.check_out_date,
	                 adults=doc.adults, children=billable_children(doc), exclude_reservation=doc.name,
	                 billing_types_by_date=nightly_billing_room_types(doc))
	amount = max(Decimal(0), number(standard["room_total"]) -
	             sum(number(n.rate) for n in doc.night_rates))
	for policy in policy_results("kamra_staff_discount_policy_check", property=doc.property,
	                             staff_beneficiary=doc.staff_beneficiary, reservation=doc.name,
	                             amount=float(amount), previous_amount=old.get("staff_benefit_amount") if old else 0):
		check_limit(policy, amount)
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
	and optionally remaining_cap in property currency. Employee locking serializes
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


def charge_group(row, policy):
	group = ALIASES.get(row.charge_type, row.charge_type)
	code = row.get("transaction_code")
	if policy and policy["exclude_alcohol"] and (cint(row.get("is_alcohol")) or code == "2010"
			or (code and frappe.db.get_value("Transaction Code", code, "is_alcohol"))):
		return None
	if group == "Misc":
		if row.get("experience"):
			return "Experience"
		if code:
			return frappe.db.get_value("Transaction Code", code, "revenue_group")
	return group
