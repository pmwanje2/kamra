"""Resolve per-room discounts and authorize the group before creating reservations."""
from dataclasses import dataclass
from decimal import Decimal

import frappe
from frappe import _
from frappe.utils import cint


def room_discounts(rooms, *, discount_type, discount_value, discount_reason, discount_currency,
                   discount_note, night_discounts, ota_total):
	default = dict(discount_type=discount_type, discount_value=discount_value,
	               discount_reason=discount_reason, discount_currency=discount_currency,
	               discount_note=discount_note, night_discounts=night_discounts)
	resolved = []
	for row in rooms:
		terms = {key: row.get(key, value) for key, value in default.items()}
		if "discount_type" in row:
			# A room's stay-wide price replaces the default nightly schedule.
			terms["night_discounts"] = row.get("night_discounts")
			if terms["discount_type"] != discount_type:
				terms["discount_currency"] = row.get("discount_currency")
		if not terms["discount_type"] and not terms["night_discounts"]:
			resolved.append({})
			continue
		if float(ota_total or 0) > 0:
			frappe.throw(_("The OTA total already sets the price; it can't take a desk discount."))
		nights = terms["night_discounts"]
		if isinstance(nights, str):
			nights = frappe.parse_json(nights)
		fixed_night = isinstance(nights, list) and any(
			isinstance(n, dict) and cint(n.get("fixed_rate")) for n in nights
		)
		fixed = row.get("fixed_rate")
		if (
			fixed_night or row.get("fixed_rate_amount") is not None or isinstance(fixed, dict)
			or cint(fixed) or row.get("agreed_rate") is not None or row.get("night_prices")
		):
			frappe.throw(_("A fixed rate replaces discounts and typed prices; use one."),
			             title=_("Apply to all rooms") if "discount_type" not in row else _("Discount"))
		resolved.append(terms)
	return resolved


@dataclass
class RoomPlan:
	amount_home: float
	max_cut_pct: float
	controls: dict[str, bool]


def approve_discounts(property, lines, discounts, arrival, departure, rate_plan, meal_plan,
                     company, travel_agent, supervisor, pin):
	"""Price every discounted room before any reservation is written. Each control
	sees the full booking amount, and a single supervisor signs for the group."""
	from kamra import approval_policy
	from kamra.api import _verify_discount_supervisor, discount_governance
	from kamra.booking_refs import resolve_meal_plan, resolve_rate_plan, resolve_room_type
	from kamra.pricing import quote_with_contract, resolve_booking_rate_plan

	plans = []
	for row, terms in zip(lines, discounts, strict=True):
		if not terms:
			continue
		rt = resolve_room_type(property, row["room_type"])
		adults, children = int(row.get("adults", 2)), int(row.get("children", 0))
		rp = resolve_booking_rate_plan(property, rt, arrival, departure,
			rate_plan=resolve_rate_plan(property, row.get("rate_plan") or rate_plan),
			company=company, travel_agent=travel_agent, adults=adults, children=children)
		quote = quote_with_contract(property, rt, arrival, departure, adults, children,
			resolve_meal_plan(property, row.get("meal_plan") or meal_plan), rp,
			company=company, travel_agent=travel_agent, discount_type=terms["discount_type"],
			discount_value=terms["discount_value"], discount_currency=terms["discount_currency"],
			night_discounts=terms["night_discounts"])
		plan = discount_governance(property, rt, rp, quote["nightly"], reason_code=terms["discount_reason"],
		                           check=True, group_plan_only=True)
		plans.append((terms, plan))

	total = float(sum(Decimal(str(plan.amount_home)) for _, plan in plans))
	max_pct = max(plan.max_cut_pct for _, plan in plans)
	controls = {control for _, plan in plans for control in plan.controls}
	gates = {control: approval_policy.gate(property, control, amount_home=total,
		legacy_required=any(plan.controls.get(control) for _, plan in plans)) for control in controls}
	required = any(g.required for g in gates.values())
	approver = None
	if approval_policy.is_agent_origin() and (required or supervisor or pin):
		frappe.throw(_("An AI agent can't use a supervisor's PIN."), frappe.PermissionError)
	if required and not supervisor:
		frappe.throw(_("A group discount of up to {0}% needs a manager's sign-off.").format(f"{max_pct:g}"),
		             frappe.PermissionError)
	if required or supervisor or pin:
		approver = _verify_discount_supervisor(property, supervisor, pin, amount_home=total,
		                                       requester=frappe.session.user)
	for terms, plan in plans:
		terms["_group_approval"] = {"plan": plan, "gates": gates, "approver": approver}
