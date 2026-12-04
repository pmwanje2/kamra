"""Resolve per-room discounts and authorize the cuts on the inserted reservations."""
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


def approve_discounts(property, rooms, supervisor, pin):
	"""Authorize all inserted rooms together before their savepoint is released."""
	from kamra import approval_policy
	from kamra.api import _log_discount, _refuse_agent_rate, _verify_discount_supervisor

	plans = [doc.flags.kamra_discount_governance for doc, _, _ in rooms]
	total = float(sum(Decimal(str(plan["amount_home"])) for plan in plans))
	controls = {control for plan in plans for control in plan["controls"]}
	gates = {control: approval_policy.gate(property, control, amount_home=total,
		legacy_required=any(plan["controls"].get(control) for plan in plans)) for control in controls}

	agent = approval_policy.is_agent_origin()
	if agent and (supervisor or pin):
		_refuse_agent_rate(_("An AI agent can't use a supervisor's PIN."))
	required = any(g.required for g in gates.values())
	if required and not supervisor:
		deepest = max((plan for plan in plans if any(plan["controls"].values())),
		              key=lambda plan: plan["max_pct"])
		message = _("{0} needs a manager's sign-off.").format(deepest["signoff_reason"])
		if agent:
			_refuse_agent_rate(message)
		frappe.throw(message, frappe.PermissionError)
	approver = None
	if required or supervisor or pin:
		approver = _verify_discount_supervisor(property, supervisor, pin, amount_home=total,
		                                       requester=frappe.session.user)
	for doc, channel, note in rooms:
		plan = doc.flags.kamra_discount_governance
		plan["approver"] = approver
		for control in plan["controls"]:
			if not approver and gates[control].waived:
				approval_policy.record_waiver(gates[control], property=property, action="reservation_discount",
					reference_doctype="Reservation", reference_name=doc.name, reason_code=plan["reason_code"],
					reason=plan["dates"], amount=plan["amount_home"])
		_log_discount(doc, plan, channel=channel, note_text=note, strict=True)
