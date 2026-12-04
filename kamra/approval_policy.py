"""Property manager approval policy, evaluated after action-specific permission checks."""

import math
from dataclasses import dataclass

import frappe

from kamra import authz

GATES = {
	"rates": "approval_pin_rates",
	"comps": "approval_pin_comps",
	"allowances": "approval_pin_allowances",
	"corrections": "approval_pin_corrections",
	"restrictions": "approval_pin_restrictions",
	"manager_resign": "approval_pin_manager_resign",
}
POLICY_STATE = "pin_bypassed_by_property_policy"


@dataclass(frozen=True)
class Gate:
	control: str
	required: bool
	waived: bool
	policy_state: str | None
	reason: str


def is_agent_origin() -> bool:
	"""Restrictive only: agent origin may require an additional approval."""
	from kamra.credit import _is_agent

	return bool(_is_agent() or frappe.flags.get("kamra_agent_origin"))


def _waiver(property, control, amount_home, company):
	if amount_home is not None:
		amount_home = float(amount_home)
		cap = authz.floor_override_max_amount(property, company)
		if (authz.doa_floor_bridge_active() or cap is not None) and (
			cap is None or cap <= 0 or not math.isfinite(amount_home) or amount_home > cap
		):
			return Gate(control, True, False, None, "doa_cap")
	return Gate(control, False, True, POLICY_STATE, "policy_off")


def gate(property: str, control: str, *, legacy_required: bool,
         amount_home: float | None = None, company: str | None = None) -> Gate:
	from kamra.settings import get_setting

	key = GATES[control]
	if not legacy_required:
		return Gate(control, False, False, None, "not_needed")
	if is_agent_origin():
		return Gate(control, True, False, None, "agent_origin")
	if get_setting(property, key, 1):
		return Gate(control, True, False, None, "policy_on")
	return _waiver(property, control, amount_home, company)


def gate_existing(property: str, control: str, *, setting_on: bool, waive_when_off: bool = False,
                  amount_home: float | None = None, company: str | None = None) -> Gate:
	if is_agent_origin():
		return Gate(control, True, False, None, "agent_origin")
	if setting_on:
		return Gate(control, True, False, None, "policy_on")
	if not waive_when_off:
		return Gate(control, False, False, None, "not_needed")
	return _waiver(property, control, amount_home, company)


def record_waiver(g: Gate, *, property, action, reference_doctype, reference_name,
                  reason_code, reason, amount=None, currency=None, before=None, after=None) -> str:
	from kamra.savings import log_action

	if not g.waived:
		raise ValueError("A waiver record requires a waived approval.")
	return log_action(
		action_type="approval_waived_by_policy", property=property,
		reference_doctype=reference_doctype, reference_name=reference_name,
		rationale=f"{action}: {reason_code or ''} {reason or ''}".strip(),
		approval_status="Approved", approver=frappe.session.user,
		before_snapshot={**(before or {}), "policy_state": POLICY_STATE, "control": g.control},
		after_snapshot={**(after or {}), "amount": amount, "currency": currency}, strict=True,
	)
