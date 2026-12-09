"""Checkout adapter for SiteOps' governed native Payment Entry refund workflow."""

import json
import math
from decimal import Decimal

import frappe

ROLES = ("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
SCRIPT = "hospitality_kamra.correct_folio_payment"
LEGACY_WITHDRAW = "Withdraw Legacy Refund"
ACTIVE_STATES = ("Draft", "Pending Approval", "Refund Approved")
CLOSED_TILL = "KMR-RFD-003: Open your till to pay out cash, or refund to how the guest paid."


def bridge_site(doc):
	if any(p.get("payment_entry") for p in doc.payments):
		return True
	from kamra.erp_bridge import get_bridge_script, is_bridge_active

	return bool(get_bridge_script(SCRIPT) or is_bridge_active())


def guard_local(doc):
	# A linked receipt remains booked even if the integration was later disabled.
	if bridge_site(doc):
		frappe.throw(
			"KMR-RFD-001: On this hotel a refund is a refund request. Use Refund → Request refund. Nothing was paid out."
		)


def agent():
	return "Kamra Agent" in frappe.get_roles() or bool(frappe.flags.kamra_agent_call)


def interactive():
	return bool(
		not agent()
		and not frappe.flags.kamra_gate_bypass
		and frappe.session.user != "Guest"
		and frappe.session.sid not in (None, "", "Guest", frappe.session.user)
		and frappe.local.request
		and not frappe.get_request_header("Authorization")
	)


def require_interactive():
	if not interactive():
		frappe.throw("A signed-in cashier is required.", frappe.PermissionError)


def request_folio(folio):
	from kamra.folio import payment_folio_for_update

	return payment_folio_for_update(folio, lock_standalone=True)


def native_ready():
	from kamra.erp_bridge import get_bridge_script

	script = get_bridge_script(SCRIPT)
	if (
		not script
		or "guest_refund" not in (script.script or "")
		or not frappe.db.exists("DocType", "Payment Entry")
	):
		return False
	workflow_name = frappe.db.get_value("Workflow", {"document_type": "Payment Entry", "is_active": 1})
	return bool(
		workflow_name
		and all(
			frappe.get_meta("Payment Entry").has_field(field)
			for field in (
				"kamra_correction_lane",
				"kamra_cross_tender",
				"kamra_agent_origin",
				"kamra_refund_destination",
				"kamra_correction_row",
				"custom_refund_approved_amount",
			)
		)
	)


def request_policy(prop, *, foreign_currency=None):
	"""Allowed refund tenders, restricted to the given payout currency when known."""
	from kamra.cashier import filter_allowed_modes
	from kamra.ledger import home_currency
	from kamra.localization import _enabled_tender_matrix, foreign_cash_posting_mode, pack_for, payment_modes

	matrix = _enabled_tender_matrix(prop)
	if matrix is None:
		modes = payment_modes(pack_for(prop), prop)
	else:
		currencies = {row["mode"]: row["currencies"] for row in matrix}
		modes = [mode for mode, codes in currencies.items() if codes and (not foreign_currency or foreign_currency in codes)]
		fx = foreign_cash_posting_mode(prop)
		if fx:
			# SiteOps can group USD and other foreign notes under the home Cash method.
			codes = set(currencies.get(fx, currencies.get("Cash", []) if fx == "Foreign Cash" else []))
			codes.discard(home_currency(prop))
			modes = [mode for mode in modes if mode != fx]
			if codes and (not foreign_currency or foreign_currency in codes):
				modes.append(fx)
	return filter_allowed_modes(prop, modes), reason_codes()


def reason_codes():
	return frappe.get_all(
		"Reason Code",
		filters={"category": "Cross-tender refund", "disabled": 0},
		fields=["code", "description"],
		order_by="description",
	)


def approval_policy(prop):
	from kamra.authz import _property_company

	company = _property_company(prop)
	settings = {}
	if (
		company
		and frappe.db.exists("DocType", "Approval Limit")
		and frappe.db.exists("Approval Limit", company)
	):
		settings = frappe.get_doc("Approval Limit", company)
	return float(settings.get("front_desk_refund_limit") or 0), settings.get(
		"front_desk_refund_approver_role"
	) or "Accounts Manager"


def refund_cashier_roles():
	workflow_name = frappe.db.get_value("Workflow", {"document_type": "Payment Entry", "is_active": 1})
	bound = (
		frappe.get_all(
			"Workflow Transition",
			filters={
				"parenttype": "Workflow",
				"parent": workflow_name,
				"action": ["in", ["Refund Within Limit", "Pay Out Refund"]],
			},
			pluck="allowed",
		)
		if workflow_name
		else []
	)
	return {"Front Desk", "Cashier", "POS Cashier", "URY Cashier", *bound}


def doa_supports_refund_approver_role():
	from kamra.authz import _doa_floor_script

	script = _doa_floor_script()
	return script is None or "front_desk_refund_approver_role" in (script.script or "")


def refund_supervisors(prop, role):
	from kamra.authz import supervisors_for

	cashier_roles = refund_cashier_roles()
	if role in cashier_roles or not doa_supports_refund_approver_role():
		return []
	return [
		person
		for person in supervisors_for(prop, roles=(role,), apply_floor_role_policy=False)
		if role in frappe.get_roles(person["user"])
		and not cashier_roles.intersection(frappe.get_roles(person["user"]))
	]


def folio_balance(doc):
	from kamra.folio import settlement_balance

	return settlement_balance(doc)


def guard_request_pin(doc, pin):
	from kamra.api import _pin_guard

	if not interactive():
		if pin is not None:
			frappe.throw("A non-interactive request cannot supply a cashier PIN.", frappe.PermissionError)
		return 1
	_pin_guard(doc.name, pin)
	return 0


def draft_request(doc, args):
	from kamra.api import _booked_correction_script, _execute_correction_script
	from kamra.ledger import home_currency

	script = _booked_correction_script(doc, args["payment_row"], "correct_folio_payment")
	if not script or not native_ready():
		frappe.throw("Native refund requests are unavailable on this site.")
	result = _execute_correction_script(
		script,
		{
			**args,
			"row_name": args["payment_row"],
			"refund_amount": args["amount"],
			"reason_text": args["note"],
			"new_payment_mode": args["destination_mode"],
		},
	)
	pe, _ = locked_request(
		result.get("payment_entry") or result.get("name"), destination_mode=args["destination_mode"],
		allow_unrecorded=not result.get("idempotent_replay"),
	)
	if (
		pe.kamra_ref != doc.name
		or pe.kamra_correction_row != args["payment_row"]
		or pe.owner != frappe.session.user
		or home_amount(pe, home_currency(doc.property)) != Decimal(str(args["amount"]))
		or ((pe.docstatus or pe.workflow_state != "Draft") and not result.get("idempotent_replay"))
		or bool(pe.kamra_cross_tender) != bool(args["cross_tender"])
		or pe.kamra_correction_lane != args["lane"]
	):
		frappe.throw("KMR-RFD-002: Native refund does not match the original request.")
	if args["kamra_agent_origin"] and pe.get("kamra_agent_origin") not in (1, "1"):
		frappe.throw("The native request did not retain its agent origin.")
	if not result.get("idempotent_replay"):
		check_payout_tender(doc, pe, args["destination_mode"])
		check_reserved_credit(doc, pe)
		if not pe.get("kamra_refund_destination"):
			pe.db_set("kamra_refund_destination", args["destination_mode"], update_modified=False)
	return dict(
		payment_entry=pe.name,
		workflow_state=pe.workflow_state,
		lane=pe.kamra_correction_lane,
		needs_approval=not within_limit(pe, doc),
		cross_tender=int(pe.kamra_cross_tender or 0),
		idempotent_replay=int(result.get("idempotent_replay") or 0),
	)


def request(
	folio,
	payment_row,
	amount,
	reason_code,
	note="",
	idempotency_key="",
	destination_mode=None,
	lane="desk",
	pin=None,
):
	key = (idempotency_key or "").strip()
	try:
		amount = float(amount)
	except (TypeError, ValueError):
		frappe.throw("Enter a positive refund amount.")
	if (
		not key
		or len(key) > 100
		or not math.isfinite(amount)
		or amount <= 0
		or lane not in ("desk", "treasury")
		or not reason_code
	):
		frappe.throw("A request key, positive amount, reason and valid refund lane are required.")
	doc = request_folio(folio)
	if doc.get("status") == "Closed" and (lane != "treasury" or not frappe.db.exists("Payment Entry", {
		"kamra_ref": folio, "kamra_correction_row": payment_row, "kamra_correction_lane": "treasury",
		"workflow_state": "Rejected", "docstatus": 0, "kamra_correction_key": ["is", "set"],
	})):
		frappe.throw("A closed folio permits only replacement of a rejected treasury refund.")
	source = next((p for p in doc.payments if p.name == payment_row and p.get("payment_entry")), None)
	if not source or source.get("payment_kind") == "Security Deposit" or float(source.get("amount") or 0) < 0:
		frappe.throw("Choose a booked receipt on this folio.")
	mode = destination_mode or source.mode
	currency = None
	if mode == source.mode:
		currency = frappe.db.get_value("Payment Entry", source.payment_entry, "paid_to_account_currency")
	modes, reasons = request_policy(doc.property, foreign_currency=currency)
	cross = int(mode != source.mode)
	if mode not in modes or (cross and reason_code not in {r["code"] for r in reasons}):
		frappe.throw("Choose an enabled tender and a valid cross-tender refund reason.")
	origin = guard_request_pin(doc, pin)
	return draft_request(
		doc,
		dict(
			action="guest_refund",
			folio=folio,
			payment_row=payment_row,
			amount=amount,
			reason_code=reason_code,
			note=note,
			idempotency_key=key,
			destination_mode=mode,
			lane=lane,
			kamra_agent_origin=origin,
			cross_tender=cross,
		),
	)


def _hotel_tender(mode):
	if mode and frappe.get_meta("Mode of Payment").has_field("hotel_tender"):
		return frappe.db.get_value("Mode of Payment", mode, "hotel_tender")
	return None


def _matches_mode(prop, mode, tender):
	if mode == tender or _hotel_tender(mode) == tender:
		return True
	from kamra.masters import resolve_payment_method

	method = resolve_payment_method(tender, prop)
	return bool(method and method.get("mode_of_payment") == mode)


def _matches_original_tender(pe, source, prop, *, check_currency=True):
	"""Match the original tender. Only withdrawal may release a draft in the wrong currency."""
	mode = pe.mode_of_payment
	currency = payout_currency(pe)
	if mode == source.mode and not currency:
		return True
	receipt = frappe.db.get_value(
		"Payment Entry", source.payment_entry, ("mode_of_payment", "paid_to_account_currency"), as_dict=True
	) or {}
	if mode != receipt.get("mode_of_payment") and not _matches_mode(prop, mode, source.mode):
		return False
	receipt_currency = receipt.get("paid_to_account_currency")
	if check_currency and currency and receipt_currency and currency != receipt_currency:
		frappe.throw("The refund currency differs from the original receipt.", frappe.PermissionError)
	return True


def _payout_tender(doc, pe):
	"""Cashier policy and till rows use Kamra tender codes."""
	if pe.get("kamra_refund_destination"):
		return pe.kamra_refund_destination
	if pe.kamra_cross_tender:
		tender = _hotel_tender(pe.mode_of_payment)
		if tender:
			return tender
		from kamra.masters import effective_payment_methods

		matches = [m["code"] for m in effective_payment_methods(doc.property)
		           if m.get("mode_of_payment") == pe.mode_of_payment]
		return matches[0] if len(matches) == 1 else pe.mode_of_payment
	return next((row.mode for row in doc.payments if row.name == pe.kamra_correction_row), pe.mode_of_payment)


def locked_request(name, *, destination_mode=None, allow_unrecorded=False, for_withdrawal=False):
	from kamra.authz import _property_company, assert_property_access

	folio = frappe.db.get_value("Payment Entry", name, "kamra_ref")
	if not folio:
		frappe.throw("Choose a native folio refund request.")
	doc = request_folio(folio)
	assert_property_access(doc.property)
	pe = frappe.get_doc("Payment Entry", name, for_update=True)
	source = next(
		(p for p in doc.payments if p.name == pe.kamra_correction_row and p.get("payment_entry")), None
	)
	if (
		pe.kamra_ref != doc.name
		or pe.payment_type != "Pay"
		or not pe.kamra_correction_key
		or pe.party_type != "Customer"
		or pe.party != doc.get("customer")
		or not pe.company
		or pe.company != _property_company(doc.property)
		or pe.get("kamra_correction_lane") not in ("desk", "treasury")
		or not source
		or not pe.mode_of_payment
		or not source.mode
		or _matches_original_tender(
			pe, source, doc.property, check_currency=not for_withdrawal
		) != (not pe.kamra_cross_tender)
	):
		frappe.throw("Choose a governed refund for this folio.", frappe.PermissionError)
	recorded = pe.get("kamra_refund_destination")
	if not recorded and not allow_unrecorded and pe.docstatus == 0:
		frappe.throw("Withdraw this earlier refund draft and request it again to record its destination.")
	expected = recorded or destination_mode
	if expected and (
		(destination_mode and expected != destination_mode)
		or bool(pe.kamra_cross_tender) != (source.mode != expected)
		or (pe.kamra_cross_tender and not _matches_mode(doc.property, pe.mode_of_payment, expected))
	):
		frappe.throw("KMR-RFD-002: Native refund does not match the original request.")
	return pe, doc


def workflow(pe, action):
	from frappe.model.workflow import apply_workflow

	return apply_workflow(pe, action)


def approve(payment_entry, supervisor_user, supervisor_pin):
	require_interactive()
	pe, doc = locked_request(payment_entry)
	if not supervisor_user or supervisor_user.strip().casefold() == pe.owner.casefold():
		frappe.throw("An independent supervisor is required.", frappe.PermissionError)
	if pe.workflow_state == "Refund Approved":
		signer = _recorded_approver(pe, doc, "Approve Refund")
		if signer and signer.casefold() == supervisor_user.strip().casefold():
			return dict(workflow_state=pe.workflow_state, approved_amount=pe.custom_refund_approved_amount,
			            approver=signer)
	if supervisor_user.strip().casefold() == pe.modified_by.casefold():
		frappe.throw("An independent supervisor is required.", frappe.PermissionError)
	from kamra.authz import act_as, verify_supervisor

	_, role = approval_policy(doc.property)
	cashier_roles = refund_cashier_roles()
	if not doa_supports_refund_approver_role():
		frappe.throw("Send this refund to Approvals for release.", frappe.PermissionError)
	if role in cashier_roles or cashier_roles.intersection(frappe.get_roles(supervisor_user)):
		frappe.throw("A cashier cannot authorize a supervisor refund.", frappe.PermissionError)
	if pe.workflow_state != "Draft":
		frappe.throw("This request requires an independent desk approval.", frappe.PermissionError)
	approver = verify_supervisor(
		doc.property,
		supervisor_user,
		supervisor_pin,
		roles=(role,),
		requester=pe.owner,
		role_field="front_desk_refund_approver_role",
		max_amount_field=None,
		amount=abs(pe.base_paid_amount),
		document_owner=pe.owner,
		reference_doctype="Payment Entry",
		reference_name=pe.name,
		**({"signed_in_refund_approver": True} if supervisor_user == frappe.session.user else {}),
	)
	if (
		role not in frappe.get_roles(approver)
		or cashier_roles.intersection(frappe.get_roles(approver))
		or approver in (pe.owner, pe.modified_by)
		or pe.docstatus
		or pe.kamra_correction_lane != "desk"
	):
		frappe.throw("This request requires an independent desk approval.", frappe.PermissionError)
	with act_as(approver):
		pe = workflow(pe, "Approve Refund")
	if pe.workflow_state != "Refund Approved" or not pe.custom_refund_approved_amount:
		frappe.throw("The workflow did not stamp an approved refund amount.")
	_record_decision(pe, doc, "Approve Refund", approver)
	return dict(
		workflow_state=pe.workflow_state, approved_amount=pe.custom_refund_approved_amount, approver=approver
	)


def home_amount(pe, currency):
	if pe.get("base_paid_amount") is not None:
		return Decimal(str(pe.base_paid_amount))
	if pe.get("paid_to_account_currency") == currency and pe.get("received_amount") is not None:
		return Decimal(str(pe.received_amount))
	if pe.get("paid_amount") is not None:
		if pe.get("paid_from_account_currency") == currency:
			return Decimal(str(pe.paid_amount))
		rate = Decimal(str(pe.get("source_exchange_rate") or 0))
		if rate.is_finite() and rate > 0:
			return Decimal(str(pe.paid_amount)) * rate
	return None


def active_holds(folio, currency, *, lock=False, checkout_doc=None):
	"""Home-currency holds by receipt. None means an active hold has no verifiable value."""
	rows = frappe.db.get_values(
		"Payment Entry",
		{
			"kamra_ref": folio,
			"payment_type": "Pay",
			"docstatus": 0,
			"kamra_correction_key": ["is", "set"],
			"kamra_correction_row": ["is", "set"],
			"kamra_correction_lane": ["in", ["desk", "treasury"]],
			"workflow_state": ["in", ACTIVE_STATES],
		},
		[
			"kamra_correction_row",
			"base_paid_amount",
			*(["workflow_state", "owner", "kamra_correction_lane", "kamra_refund_destination",
			   "kamra_cross_tender", "kamra_agent_origin"] if checkout_doc else []),
			"paid_from_account_currency",
			"source_exchange_rate",
			"received_amount",
			"paid_to_account_currency",
			"paid_amount",
		],
		as_dict=True,
		for_update=lock,
	)
	holds = {}
	for row in rows:
		if checkout_doc and not governed_pending(row, checkout_doc):
			continue
		key = row.kamra_correction_row
		amount = home_amount(row, currency)
		total = holds.get(key, Decimal(0))
		holds[key] = total + amount if total is not None and amount is not None else None
	return holds


def remaining_refundable(doc, receipt, currency_places=None):
	"""Use the recorded precision, including for callers supplying the former currency_places argument."""
	from kamra.payment_transfers import _remaining_transferable

	return _remaining_transferable(doc, receipt)


def check_reserved_credit(doc, pe):
	"""A new charge or refund can change the available credit while approval is pending."""
	from kamra.ledger import home_currency

	holds = active_holds(doc.name, home_currency(doc.property), lock=True)
	if None in holds.values():
		frappe.throw("An existing refund has no verified home-currency amount.")
	source = next(p for p in doc.payments if p.name == pe.kamra_correction_row)
	remaining = remaining_refundable(doc, source)
	if sum(holds.values()) > Decimal(str(-folio_balance(doc))) or holds.get(source.name, 0) > remaining:
		frappe.throw("The request exceeds the available folio or receipt credit.")


def within_limit(pe, doc):
	from kamra.ledger import home_currency

	limit, _ = approval_policy(doc.property)
	return (
		pe.kamra_correction_lane == "desk"
		and not pe.kamra_cross_tender
		and not pe.get("kamra_agent_origin")
		and "Kamra Agent" not in frappe.get_roles(pe.owner)
		and 0 < (home_amount(pe, home_currency(doc.property)) or 0) <= Decimal(str(limit))
	)


def cash_session(doc, tender):
	from kamra.cashier import till_state
	from kamra.masters import payment_tender_type

	cash = payment_tender_type(tender, doc.property) in ("Cash", "Foreign Cash")
	return cash, till_state(doc.property)["session"] if cash else None


def payout_currency(pe):
	return pe.get("paid_from_account_currency") or pe.get("paid_to_account_currency")


def check_payout_tender(doc, pe, tender):
	currency = payout_currency(pe)
	if not currency:
		frappe.throw("The refund has no payout currency.")
	modes, _ = request_policy(doc.property, foreign_currency=currency)
	if tender not in modes:
		frappe.throw("The refund tender is unavailable to this cashier in the payout currency.")


def submit_payment(pe, doc, reference, action, tender):
	from kamra.business_date import get_business_date

	check_reserved_credit(doc, pe)
	check_payout_tender(doc, pe, tender)
	if doc.get("charges"):
		from kamra.settlement_difference import reconcile_linked_difference
		source = next(p for p in doc.payments if p.name == pe.kamra_correction_row)
		if reconcile_linked_difference(doc, source):
			check_reserved_credit(doc, pe)
	pe.reference_no = reference
	pe.posting_date = get_business_date(doc.property)
	pe.save()
	result = workflow(pe, action)
	if result.docstatus != 1:
		frappe.throw("The refund workflow did not submit the payment.")
	return result


def record_payout(doc, pe, session, tender):
	from kamra.cashier import record_cashier_txn
	from kamra.ledger import home_currency

	currency = payout_currency(pe)
	home = home_currency(doc.property)
	record_cashier_txn(
		doc.property,
		"Refund",
		tender,
		-float(home_amount(pe, home)),
		folio=doc.name,
		reference=pe.name,
		session=session,
		currency=currency,
		tender_validated=True,
		fx_amount=-float(pe.paid_amount) if currency != home else None,
	)


def payout(payment_entry, reference_no, pin=None):
	from kamra.api import _pin_guard

	require_interactive()
	pe, doc = locked_request(payment_entry)
	if pe.docstatus == 1:
		return dict(ok=True, already_submitted=1, payment_entry=pe.name)
	_pin_guard(doc.name, pin)
	if pe.docstatus or pe.kamra_correction_lane != "desk":
		frappe.throw("This refund is unavailable for desk payout.")
	tender = _payout_tender(doc, pe)
	cash, session = cash_session(doc, tender)
	if cash and not session:
		frappe.throw(CLOSED_TILL)
	ref = (reference_no or "").strip()
	if not ref:
		frappe.throw("Enter the terminal approval code or receipt reference.")
	if pe.workflow_state == "Refund Approved":
		if (
			not pe.get("custom_refund_approved_amount")
			or pe.custom_refund_approved_amount != pe.base_paid_amount
		):
			frappe.throw("The amount must match the supervisor approval.")
		action = "Pay Out Refund"
	elif pe.workflow_state == "Draft" and within_limit(pe, doc):
		action = "Refund Within Limit"
	else:
		frappe.throw("Supervisor approval is required.")
	if cash and frappe.db.get_value("Cashier Session", session, "status", for_update=True) != "Open":
		frappe.throw(CLOSED_TILL)
	frappe.db.savepoint("kamra_refund_payout")
	try:
		pe = submit_payment(pe, doc, ref, action, tender)
		if cash:
			record_payout(doc, pe, session, tender)
	except Exception:
		frappe.db.rollback(save_point="kamra_refund_payout")
		raise
	doc.reload()
	return dict(
		ok=True, payment_entry=pe.name, workflow_state=pe.workflow_state, folio_balance=folio_balance(doc)
	)


def release(payment_entry):
	require_interactive()
	pe, _ = locked_request(payment_entry)
	if pe.docstatus or pe.workflow_state != "Draft":
		frappe.throw("Only a draft can be sent for approval.")
	pe = workflow(pe, "Submit for Approval")
	return dict(payment_entry=pe.name, workflow_state=pe.workflow_state)


def _legacy_withdraw_action(pe, transitions):
	"""Use a permitted terminal workflow action on an unrecorded, approved draft."""
	if pe.workflow_state != "Refund Approved" or pe.get("kamra_refund_destination"):
		return None
	terminal_states = {"Rejected", "Withdrawn", "Cancelled"}
	edges = {edge.action: edge.next_state for edge in transitions}
	for action in (LEGACY_WITHDRAW, "Reject", "Withdraw", "Cancel", "Reject Refund", "Withdraw Refund", "Cancel Refund"):
		if edges.get(action) in terminal_states:
			return action
	return None


def withdraw(payment_entry, reason=""):
	pe, doc = locked_request(payment_entry, allow_unrecorded=True, for_withdrawal=True)
	if pe.owner != frappe.session.user or pe.docstatus:
		frappe.throw("Only the requester can withdraw a draft refund.", frappe.PermissionError)
	if pe.workflow_state == "Draft":
		frappe.delete_doc("Payment Entry", pe.name, ignore_permissions=True)
	elif pe.workflow_state == "Pending Approval":
		workflow(pe, "Reject")
	else:
		from frappe.model.workflow import get_transitions, has_approval_access

		if pe.workflow_state != "Refund Approved" or pe.get("kamra_refund_destination"):
			frappe.throw("This request cannot be withdrawn.")
		transitions = (t for t in get_transitions(pe) if has_approval_access(frappe.session.user, pe, t))
		action = _legacy_withdraw_action(pe, transitions)
		if not action:
			frappe.throw("No withdrawal transition is available to this requester.", frappe.PermissionError)
		result = workflow(pe, action)
		if result.docstatus or result.workflow_state not in ("Rejected", "Withdrawn", "Cancelled"):
			frappe.throw("The workflow did not withdraw this refund.")
	from html import escape

	doc.add_comment("Comment", "Refund request withdrawn: " + escape(pe.name) + " " + escape(reason or ""))
	return dict(ok=True)


def options(doc):
	if not frappe.has_permission("Folio", "read", doc=doc):
		frappe.throw("You do not have permission to read this folio.", frappe.PermissionError)

	from frappe.model.workflow import get_transitions, has_approval_access

	from kamra.authz import ADMIN, act_as
	from kamra.cashier import till_state
	from kamra.ledger import home_currency
	from kamra.masters import default_mode_for_tender, payment_tender_type
	from kamra.settings import get_setting

	prop = doc.property
	home = home_currency(prop)
	due = max(0, -Decimal(str(folio_balance(doc))))
	bridge = bridge_site(doc)
	ready = bridge and native_ready()
	roles = set(frappe.get_roles())
	reader = bool(roles.intersection(set(ROLES) | set(ADMIN)))
	desk = interactive() and bool(roles.intersection({"Front Desk", "Hotel Admin", *ADMIN}))
	limit, role = approval_policy(prop) if ready else (0, None)
	approvers = refund_supervisors(prop, role) if ready and reader else []
	modes, reasons = request_policy(prop)
	if not bridge:
		# Local checkout amounts are in the home currency.
		modes = [mode for mode in modes if payment_tender_type(mode, prop) != "Foreign Cash"]
	till = till_state(prop)
	session = till["session"]
	cash_enabled = bool(session) if bridge else till["open"]
	fields = [
		"name",
		"workflow_state",
		"paid_amount",
		"received_amount",
		"paid_to_account_currency",
		"base_paid_amount",
		"paid_from_account_currency",
		"source_exchange_rate",
		"mode_of_payment",
		"kamra_cross_tender",
		"kamra_correction_lane",
		"kamra_correction_row",
		"modified_by",
		"owner",
		"custom_refund_approved_amount",
	]
	candidates = (
		frappe.get_all(
			"Payment Entry",
			filters={
				"docstatus": 0,
				"kamra_correction_key": ["is", "set"],
				"kamra_ref": doc.name,
				"payment_type": "Pay",
				"kamra_correction_lane": ["in", ["desk", "treasury"]],
			},
			fields=[*fields, "kamra_refund_destination"],
		)
		if ready and reader
		else []
	)
	pending = []
	reserved = active_holds(doc.name, home) if ready and reader else {}
	actions = []

	def action(id, enabled, why="", *, pe=None, hidden=False):
		actions.append(
			dict(
				id=id,
				enabled=bool(enabled),
				hidden=hidden,
				why="" if enabled else why,
				folio=doc.name,
				payment_entry=pe,
			)
		)

	modes_by_currency = {}
	for pe in candidates:
		entry = frappe.get_doc("Payment Entry", pe.name)
		if not frappe.has_permission("Payment Entry", "read", doc=entry):
			continue
		pending.append(pe)
		pe["destination_tender"] = _payout_tender(doc, pe)
		amount_home = home_amount(pe, home)
		pe["home_amount"] = float(amount_home) if amount_home is not None else None
		allowed = [t for t in get_transitions(entry) if has_approval_access(frappe.session.user, entry, t)]
		transitions = {t.action for t in allowed}
		cash = payment_tender_type(pe["destination_tender"], prop) in ("Cash", "Foreign Cash")
		payable = (
			"Pay Out Refund" in transitions
			and pe.workflow_state == "Refund Approved"
			and pe.custom_refund_approved_amount == pe.base_paid_amount
			and (pe.base_paid_amount or 0) > 0
		) or (
			"Refund Within Limit" in transitions and pe.workflow_state == "Draft" and within_limit(entry, doc)
		)
		payout_reason = "no_open_till" if cash and not session else "approval_required"
		if payable:
			currency = payout_currency(pe)
			if currency and currency not in modes_by_currency:
				modes_by_currency[currency], _ = request_policy(prop, foreign_currency=currency)
			if pe["destination_tender"] not in modes_by_currency.get(currency, ()):
				payable = False
				payout_reason = "currency_unavailable"
		action(
			"pay_out_refund",
			desk and pe.get("kamra_refund_destination") and pe.kamra_correction_lane == "desk" and payable and (session or not cash),
			payout_reason, pe=pe.name,
		)
		eligible = [
			a
			for a in approvers
			if a["user"] not in (pe.owner, pe.modified_by) and role in frappe.get_roles(a["user"])
		]
		verified = []
		for candidate in eligible:
			with act_as(candidate["user"]):
				if entry.has_permission("read") and any(
					t.action == "Approve Refund" and has_approval_access(candidate["user"], entry, t)
					for t in get_transitions(entry)
				):
					verified.append(candidate)
		pe["approvers"] = verified
		action(
			"approve_refund",
			interactive()
			and verified
			and pe.get("kamra_refund_destination")
			and pe.kamra_correction_lane == "desk"
			and pe.workflow_state in ("Draft", "Pending Approval"),
			"supervisor_required",
			pe=pe.name,
		)
		action(
			"send_refund_for_release",
			interactive() and pe.get("kamra_refund_destination") and "Submit for Approval" in transitions,
			"unavailable",
			pe=pe.name,
		)
		action(
			"withdraw_refund",
			pe.owner == frappe.session.user
			and (
				pe.workflow_state == "Draft"
				or (pe.workflow_state == "Pending Approval" and "Reject" in transitions)
				or (_legacy_withdraw_action(pe, allowed) and entry.has_permission("write"))
			),
			"requester_only",
			pe=pe.name,
		)

	tenders = []
	for p in doc.payments:
		if p.amount <= 0 or p.payment_kind == "Security Deposit" or (bridge and not p.get("payment_entry")):
			continue
		left = remaining_refundable(doc, p)
		held = reserved.get(p.name, 0)
		tenders.append(
			dict(
				row=p.name,
				mode=p.mode,
				default_refund_mode=default_mode_for_tender(prop, "Cash")
				if not bridge and payment_tender_type(p.mode, prop) == "Foreign Cash"
				else p.mode,
				received=p.amount,
				refunded=float(Decimal(str(p.amount)) - left),
				reserved=float(held) if held is not None else None,
				refundable=float(max(0, left - held)) if held is not None else 0,
				payment_entry=p.get("payment_entry"),
				currency=home,
			)
		)
	available = 0 if None in reserved.values() else max(0, due - sum(reserved.values()))
	local_due = not bridge and reader and available > 0 and any(t["refundable"] > 0 for t in tenders)
	action(
		"refund_local",
		local_due and till["open"],
		"bridge_site" if bridge else ("no_open_till" if local_due else "unavailable"),
		hidden=bridge,
	)
	can_create = False
	if ready and reader:
		can_create = frappe.has_permission("Payment Entry", "create")
	closed_retry = doc.get("status") == "Closed"
	if closed_retry:
		retry_rows = {pe.kamra_correction_row for pe in pending
		              if pe.workflow_state == "Rejected" and pe.kamra_correction_lane == "treasury"}
		tenders = [t for t in tenders if t["row"] in retry_rows]
	can_request = bool(
		can_create
		and modes
		and available
		and any(t["refundable"] and (t["mode"] in modes or reasons) for t in tenders)
	)
	if ready:
		wf = frappe.db.get_value("Workflow", {"document_type": "Payment Entry", "is_active": 1})
		edges = frappe.get_all(
			"Workflow Transition", filters={"parent": wf, "state": "Draft"}, fields=["action", "allowed"]
		)
	else:
		edges = []
	desk_edge = any(e.action == "Refund Within Limit" and e.allowed in roles for e in edges)
	release_edge = any(e.action == "Submit for Approval" and e.allowed in roles for e in edges)
	for pe in pending:
		if pe.workflow_state == "Rejected":
			can_retry = can_request and pe["destination_tender"] in modes and any(
				t["row"] == pe.kamra_correction_row and t["refundable"] > 0 for t in tenders
			)
			action("retry_refund", can_retry, "credit_unavailable", pe=pe.name)
	action(
		"request_treasury_refund",
		can_request and interactive() and release_edge,
		"unavailable",
		hidden=not can_request,
	)
	action(
		"request_refund",
		can_request and (not closed_retry or (interactive() and release_edge)),
		"bridge_upgrade_required" if bridge and not ready else "unavailable",
		hidden=not bridge,
	)
	return dict(
		due=float(due),
		treasury_only=closed_retry,
		available=float(available),
		tenders=tenders,
		enabled_modes=modes,
		cross_tender_reasons=reasons,
		cash_modes=[m for m in modes if payment_tender_type(m, prop) in ("Cash", "Foreign Cash")],
		lanes=dict(
			L1=dict(
				enabled=bool(desk and desk_edge and limit > 0),
				limit=limit,
				why="" if desk and desk_edge and limit > 0 else "approval_required",
			),
			L2=dict(enabled=bool(ready and approvers), approver_role=role, approvers=approvers),
			L3=dict(enabled=bool(ready and release_edge)),
		),
		cash_payout=dict(enabled=cash_enabled, session=session, why="" if cash_enabled else "no_open_till"),
		can_checkout_with_pending_refund=bool(
			due and ready and reader and get_setting(prop, "checkout_with_pending_refund")
			and checkout_credit(doc, due, home) == due
		),
		checkout_with_pending_refund=int(get_setting(prop, "checkout_with_pending_refund") or 0),
		pending_requests=pending,
		actions=actions,
	)


def checkout_blocks(plan, guest_folios):
	credits = {item["folio"]: item["amount"] for item in plan if item["kind"] == "folio"}
	if not guest_folios and not credits:
		return {}
	from kamra.authz import ADMIN

	if not (set(ADMIN) | set(ROLES)).intersection(frappe.get_roles()):
		return {}
	# A later charge can exhaust a credit while its draft still needs withdrawal.
	other_folios = sorted(set(guest_folios).difference(credits))
	if other_folios and native_ready():
		pending_folios = frappe.get_all(
			"Payment Entry",
			filters={
				"docstatus": 0,
				"payment_type": "Pay",
				"kamra_ref": ["in", other_folios],
				"kamra_correction_key": ["is", "set"],
				"kamra_correction_lane": ["in", ["desk", "treasury"]],
			},
			pluck="kamra_ref",
			distinct=True,
		)
		credits.update(dict.fromkeys(pending_folios, 0))

	blocks = {}
	for folio, amount in credits.items():
		try:
			block = options(frappe.get_doc("Folio", folio))
		except frappe.PermissionError as exc:
			# Remove the handled denial from Frappe's messages for the checkout response.
			if getattr(exc, "__frappe_exc_id", None):
				frappe.clear_last_message()
			continue
		if not amount and not block["pending_requests"]:
			continue
		due = Decimal(str(block["due"]))
		held_credit = max(0, due - Decimal(str(block["available"])))
		projected_due = min(due, Decimal(str(amount)))
		block["due"] = float(projected_due)
		block["available"] = float(max(0, projected_due - held_credit))
		blocks[folio] = block
	return blocks

def governed_pending(pe, doc):
	if pe.workflow_state not in ACTIVE_STATES or not pe.get("kamra_refund_destination"):
		return False
	return pe.workflow_state != "Draft" or (
		pe.kamra_correction_lane == "desk" and not within_limit(pe, doc)
	)


def covered_credit(enabled, due, holds):
	if not int(enabled or 0) or any(v is None or not Decimal(v).is_finite() or v <= 0 for v in holds.values()):
		return Decimal(0)
	total = sum(holds.values())
	return total if total <= due else Decimal(0)


def checkout_credit(folio, due, currency, *, lock=False):
	"""Count only governed holds, and only if treasury can still release them."""
	governed = active_holds(folio.name, currency, lock=lock, checkout_doc=folio)
	if not governed:
		return Decimal(0)
	doc = folio if folio.get("payments") is not None else frappe.get_doc("Folio", folio.name)
	# Treasury checks every active reservation, including unpaid desk drafts.
	reserved = active_holds(doc.name, currency, lock=lock)
	sources = {p.name: p for p in doc.payments}
	if (any(v is None or not Decimal(v).is_finite() or v <= 0 for v in reserved.values())
	        or sum(reserved.values()) > due or any(
		key not in sources or value > remaining_refundable(doc, sources[key]) for key, value in reserved.items()
	)):
		if lock:
			frappe.throw(frappe._("Revise or replace the pending refund. It exceeds the available folio or receipt credit."))
		return Decimal(0)
	return covered_credit(True, due, governed)


def refund_overdue(created, now, hours):
	from datetime import timedelta

	return now - created > timedelta(hours=hours)


def pending_entries(prop, folio=None):
	if not native_ready():
		return []
	pe = frappe.qb.DocType("Payment Entry")
	f = frappe.qb.DocType("Folio")
	query = (frappe.qb.from_(pe).join(f).on(f.name == pe.kamra_ref)
		.select(pe.name, pe.kamra_ref, pe.creation, pe.workflow_state, pe.owner,
		        pe.kamra_refund_destination, pe.kamra_correction_lane, pe.kamra_cross_tender,
		        pe.kamra_agent_origin, pe.base_paid_amount, pe.paid_amount, pe.paid_from_account_currency)
		.where((f.property == prop) & (pe.docstatus == 0) & (pe.payment_type == "Pay")
		       & pe.workflow_state.isin(ACTIVE_STATES) & pe.kamra_correction_lane.isin(("desk", "treasury"))
		       & (pe.kamra_correction_key != "") & (pe.kamra_correction_row != "")))
	if folio:
		query = query.where(f.name == folio)
	return [row for row in query.orderby(pe.creation).run(as_dict=True)
	        if governed_pending(row, frappe._dict(property=prop))]


def inbox_transitions(pe, doc):
	if pe.owner == frappe.session.user or pe.docstatus or not interactive():
		return []
	from frappe.model.workflow import get_transitions, has_approval_access

	actions = []
	for edge in get_transitions(pe):
		if not has_approval_access(frappe.session.user, pe, edge):
			continue
		if edge.action == "Approve Refund" and pe.workflow_state == "Draft" and pe.kamra_correction_lane == "desk":
			_, role = approval_policy(doc.property)
			supervisors = {p["user"] for p in refund_supervisors(doc.property, role)}
			if pe.modified_by != frappe.session.user and frappe.session.user in supervisors:
				actions.append(edge)
		elif edge.next_state == "Rejected" or (pe.workflow_state == "Pending Approval"
		        and (edge.next_state == "Submitted"
		             or str(frappe.db.get_value("Workflow Document State", {
			             "parent": edge.parent, "state": edge.next_state}, "doc_status")) == "1")):
			actions.append(edge)
	return actions


def inbox_actions(pe, doc):
	return [edge.action for edge in inbox_transitions(pe, doc)]


def approvals(prop, folio=None):
	if not prop or not interactive():
		return []
	result = []
	for row in pending_entries(prop, folio):
		pe = frappe.get_doc("Payment Entry", row.name)
		doc = frappe.get_doc("Folio", row.kamra_ref)
		if not pe.has_permission("read") or doc.property != prop:
			continue
		actions = inbox_actions(pe, doc)
		if actions or (pe.workflow_state == "Refund Approved" and pe.owner != frappe.session.user
		               and frappe.session.user in {p["user"] for p in refund_supervisors(prop, approval_policy(prop)[1])}):
			result.append(dict(name=pe.name, folio=doc.name, workflow_state=pe.workflow_state,
			                   amount=pe.paid_amount, currency=pe.paid_from_account_currency,
			                   actions=actions, supervisor_user=frappe.session.user))
	return result


def _recorded_approver(pe, doc, action):
	"""Recover the signer of this session actor's committed transition."""
	actor = frappe.session.user
	record = frappe.db.get_value("Agent Action Log", {
		"action_type": "refund.workflow_decision", "reference_doctype": "Payment Entry",
		"reference_name": pe.name, "property": doc.property, "actor": actor,
		"rationale": action,
	}, ["after_snapshot", "approver"], as_dict=True, order_by="creation desc", for_update=True)
	if not record or record.after_snapshot != json.dumps(pe.workflow_state):
		return None
	# Older L2 decisions were recorded only when the supervisor was the session actor.
	signer = record.approver or actor
	return signer if signer != pe.owner else None


def _record_decision(pe, doc, action, approver=None):
	from kamra.savings import log_action

	log_action("refund.workflow_decision", "Payment Entry", pe.name, doc.property,
	           rationale=action, approver=approver, after_snapshot=json.dumps(pe.workflow_state), strict=True)


def decide_refund(payment_entry, action):
	require_interactive()
	pe, doc = locked_request(payment_entry)
	edge = next((edge for edge in inbox_transitions(pe, doc) if edge.action == action), None)
	if not edge and action != "Approve Refund" and _recorded_approver(pe, doc, action) == frappe.session.user:
		return dict(payment_entry=pe.name, workflow_state=pe.workflow_state)
	if not governed_pending(pe, doc) or action == "Approve Refund" or not edge:
		frappe.throw("An independent eligible approver is required.", frappe.PermissionError)
	if edge.next_state != "Rejected":
		check_reserved_credit(doc, pe)
	result = workflow(pe, action)
	_record_decision(result, doc, action)
	return dict(payment_entry=result.name, workflow_state=result.workflow_state)


def pending_status(doc):
	from kamra.ledger import home_currency

	status = []
	for row in pending_entries(doc.property, doc.name):
		role = approval_policy(doc.property)[1]
		if row.workflow_state == "Pending Approval":
			wf = frappe.db.get_value("Workflow", {"is_active": 1, "document_type": "Payment Entry"})
			roles = frappe.get_all("Workflow Transition", filters={"parent": wf, "state": row.workflow_state,
			                       "action": ["not in", ["Reject", "Withdraw"]]}, pluck="allowed", distinct=True)
			role = ", ".join(sorted(roles)) or role
		elif row.workflow_state == "Refund Approved":
			role = "Front Desk"
		status.append(dict(amount=row.base_paid_amount, currency=home_currency(doc.property), role=role))
	return status
