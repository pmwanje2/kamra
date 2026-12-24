"""Checkout adapter for SiteOps' governed native Payment Entry refund workflow."""

import hashlib
import json
import math
from decimal import Decimal

import frappe

ROLES = ("Front Desk", "Hotel Admin", "Finance", "Kamra Agent")
SCRIPT = "hospitality_kamra.correct_folio_payment"
LEGACY_WITHDRAW = "Withdraw Legacy Refund"
ACTIVE_STATES = ("Draft", "Pending Approval", "Refund Approved")
CLOSED_TILL = "KMR-RFD-003: Open your till to pay out cash, or refund to how the guest paid."


def _kmr_dep_002_message() -> str:
	return frappe._(
		"KMR-DEP-002: Deposit refund requests are not yet enabled for this property's accounting setup. "
		"Use the standard deposit refund action if available, or ask your administrator to enable deposit refund requests. "
		"Nothing was paid out."
	)


def _kmr_dep_003_source_message() -> str:
	return frappe._(
		"KMR-DEP-003: Select a held security-deposit receipt on this stay with funds available to refund. "
		"Nothing was paid out."
	)


def _script_text(script) -> str:
	if not script:
		return ""
	if isinstance(script, dict):
		return script.get("script") or ""
	return getattr(script, "script", "") or ""


def _chunk_key_prefix(key: str) -> str:
	if len(key) <= 90:
		return f"{key}:"
	digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
	return f"m-{digest}:"


def _chunk_idempotency_key(key: str, idx: int, total: int) -> str:
	if total <= 1:
		return key
	return f"{_chunk_key_prefix(key)}{idx}"


def _matches_excluded_key(row_key: str | None, exclude_key: str | None) -> bool:
	if not exclude_key or not row_key:
		return False
	if row_key == exclude_key:
		return True
	prefix = _chunk_key_prefix(exclude_key)
	return row_key.startswith(prefix) and row_key[len(prefix):].isdigit()


def deterministic_deposit_refund_key(
	reservation=None,
	folio=None,
	source_row=None,
	amount=None,
	destination_mode=None,
	reason_code=None,
	lane="desk",
) -> str:
	"""Deterministic idempotency key for legacy refund_security_deposit callers routed to the governed lane."""
	if amount is None:
		norm_amt = "full"
	else:
		try:
			norm_amt = f"{float(amount):.6f}"
		except (TypeError, ValueError):
			norm_amt = str(amount)
	payload = "|".join(
		[
			str(reservation or "").strip(),
			str(folio or "").strip(),
			str(source_row or "").strip(),
			norm_amt,
			str(destination_mode or "").strip(),
			str(reason_code or "").strip(),
			str(lane or "desk").strip(),
		]
	)
	digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
	return f"dep-rfd-{digest}"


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
		or "guest_refund" not in _script_text(script)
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


def native_ready_deposit():
	if not native_ready():
		return False
	from kamra.erp_bridge import get_bridge_script

	script = get_bridge_script(SCRIPT)
	return bool(script and "deposit_refund" in _script_text(script))


def foreign_deposit_ready():
	"""A deposit in another currency needs the ERP to refund it, and its typed rates to price both ways."""
	from kamra.erp_bridge import get_bridge_script

	return native_ready_deposit() and get_bridge_script("siteops_fx.get_rate_by_type") is not None


def _pe_has_payment_kind():
	if not frappe.db.exists("DocType", "Payment Entry"):
		return False
	get_meta = getattr(frappe, "get_meta", None)
	if not callable(get_meta):
		return False
	not_found = getattr(frappe, "DoesNotExistError", None)
	try:
		meta = get_meta("Payment Entry")
	except Exception as exc:
		if isinstance(not_found, type) and isinstance(exc, not_found):
			return False
		raise
	return bool(meta and meta.has_field("kamra_payment_kind"))


def _is_deposit_pe(pe, doc=None):
	if pe.get("kamra_payment_kind") == "Security Deposit":
		return True
	if doc is not None and pe.get("kamra_correction_row"):
		source = next((p for p in (doc.get("payments") or ()) if p.name == pe.kamra_correction_row), None)
		if source and source.get("payment_kind") == "Security Deposit":
			return True
	return False


def deposit_checkout_governed(pe):
	"""OD-6: deposit refund clears checkout only once approved (Refund Approved)
	or already submitted for approval (Pending Approval) — never while an
	unsubmitted desk or treasury Draft sits outside any approver queue."""
	if pe.workflow_state not in ACTIVE_STATES or not pe.get("kamra_refund_destination"):
		return False
	return pe.workflow_state in ("Refund Approved", "Pending Approval")


def _can_submit_treasury_refund() -> bool:
	if not interactive():
		return False
	wf = frappe.db.get_value("Workflow", {"document_type": "Payment Entry", "is_active": 1})
	if not wf:
		return False
	edges = frappe.get_all(
		"Workflow Transition",
		filters={"parent": wf, "state": "Draft", "action": "Submit for Approval"},
		fields=["action", "allowed"],
	)
	roles = set(frappe.get_roles())
	return any(e.get("allowed") in roles for e in edges)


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

	is_deposit = args.get("action") == "deposit_refund"
	script = _booked_correction_script(doc, args["payment_row"], "correct_folio_payment")
	if is_deposit:
		if not script or not native_ready_deposit():
			frappe.throw(_kmr_dep_002_message(), frappe.ValidationError)
	elif not script or not native_ready():
		frappe.throw("Native refund requests are unavailable on this site.")
	payload = {
		**args,
		"row_name": args["payment_row"],
		"refund_amount": args["amount"],
		"reason_text": args["note"],
		"new_payment_mode": args["destination_mode"],
	}
	if is_deposit:
		payload.setdefault("source_row", args["payment_row"])
		if doc.get("reservation"):
			payload.setdefault("reservation", doc.reservation)
	result = _execute_correction_script(script, payload)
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
		or (is_deposit and _pe_has_payment_kind() and pe.get("kamra_payment_kind") != "Security Deposit")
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


def _deposit_held_balance(dep) -> Decimal:
	collected = Decimal(str(dep.get("collected_amount") or 0))
	refunded = Decimal(str(dep.get("refunded_amount") or 0))
	withheld = Decimal(str(dep.get("withheld_amount") or 0))
	held = max(Decimal(0), collected - refunded - withheld)
	if dep.get("balance") is not None:
		held = min(held, max(Decimal(0), Decimal(str(dep.balance))))
	return held


def request_deposit_refund(
	reservation,
	amount=None,
	destination_mode=None,
	reason_code=None,
	note="",
	pin=None,
	idempotency_key="",
	*,
	lane="desk",
	source_row=None,
	folio=None,
):
	"""Request a governed security-deposit refund through the correction bridge."""
	if not native_ready_deposit():
		frappe.throw(_kmr_dep_002_message(), frappe.ValidationError)
	key = (idempotency_key or "").strip()
	if not key or len(key) > 100 or lane not in ("desk", "treasury"):
		frappe.throw("A request key, positive amount, reason and valid refund lane are required.")
	if lane == "treasury" and not _can_submit_treasury_refund():
		frappe.throw(
			frappe._("Your role cannot submit deposit refunds for treasury approval."),
			frappe.PermissionError,
		)
	amount_val = None
	if amount is not None:
		try:
			amount_val = float(amount)
		except (TypeError, ValueError):
			frappe.throw("Enter a positive refund amount.")
		if not math.isfinite(amount_val) or amount_val <= 0:
			frappe.throw("Enter a positive refund amount.")

	if not reservation and folio:
		reservation = frappe.db.get_value("Folio", folio, "reservation")
	if not reservation:
		frappe.throw(_kmr_dep_003_source_message(), frappe.ValidationError)

	from frappe.utils import flt

	from kamra.authz import assert_property_access
	from kamra.folio import (
		_security_deposit_row_ids,
		allocate_historical_security_refunds,
		guest_security_windows,
		lock_guest_deposit_windows,
		refundable_security_on_folio,
	)
	from kamra.ledger import _currency_places, _fmt_currency, home_currency

	# Lock order (§1.1): Reservation -> guest deposit windows -> Folios -> Security Deposit -> draft PEs.
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	assert_property_access(res.property)
	lock_guest_deposit_windows(res.name)
	window_names = guest_security_windows(res.name, res.property, for_update=True)
	if not window_names or (folio and folio not in window_names):
		frappe.throw(_kmr_dep_003_source_message(), frappe.ValidationError)
	windows = []
	for wname in window_names:
		wdoc = frappe.get_doc("Folio", wname, for_update=True)
		windows.append((wdoc, _security_deposit_row_ids(wdoc)))

	dep_name = frappe.db.get_value("Security Deposit", {"reservation": res.name}, "name", for_update=True)
	if not dep_name:
		frappe.throw(_kmr_dep_003_source_message(), frappe.ValidationError)
	dep = frappe.get_doc("Security Deposit", dep_name, for_update=True)

	home = home_currency(res.property)
	rplaces = _currency_places(res.property)
	dep_holds_by_window = {}
	total_open_drafts = Decimal(0)
	for wdoc, _ in windows:
		holds = active_holds(wdoc.name, home, lock=True, deposit=True, doc=wdoc, exclude_key=key)
		if None in holds.values():
			frappe.throw("An existing refund has no verified home-currency amount.")
		dep_holds_by_window[wdoc.name] = holds
		total_open_drafts += sum(holds.values(), Decimal(0))

	held = _deposit_held_balance(dep)
	free_held = max(Decimal(0), held - total_open_drafts)
	amt = (
		Decimal(str(flt(free_held, rplaces)))
		if amount_val is None
		else Decimal(str(flt(amount_val, rplaces)))
	)
	if amt <= 0:
		frappe.throw("Enter a positive refund amount.")
	if amt > free_held:
		frappe.throw(
			frappe._(
				"KMR-DEP-003: Only {0} of the security deposit is still available to refund "
				"({1} is already requested). Lower the amount. Nothing was paid out."
			).format(_fmt_currency(free_held, rplaces), _fmt_currency(total_open_drafts, rplaces)),
			frappe.ValidationError,
		)

	historical = allocate_historical_security_refunds(windows, Decimal(str(dep.get("refunded_amount") or 0)))
	win_remaining = {}
	candidates = []
	for wdoc, sec_idx in reversed(windows):
		if folio and wdoc.name != folio:
			continue
		win_avail = refundable_security_on_folio(wdoc, sec_idx, historical.get(wdoc.name, Decimal(0)))
		win_holds = dep_holds_by_window.get(wdoc.name, {})
		win_free = max(Decimal(0), win_avail - sum(win_holds.values(), Decimal(0)))
		win_remaining[wdoc.name] = win_free
		for p in reversed(wdoc.get("payments") or ()):
			if (
				p.get("payment_kind") != "Security Deposit"
				or Decimal(str(p.get("amount") or 0)) <= 0
				or not p.get("payment_entry")
			):
				continue
			row_rem = remaining_refundable(wdoc, p)
			row_held = win_holds.get(p.name, Decimal(0))
			row_free = max(Decimal(0), min(row_rem - row_held, win_free))
			candidates.append((wdoc, p, row_free))

	allocations = []
	if source_row:
		match = next((c for c in candidates if c[1].name == source_row), None)
		if not match:
			frappe.throw(_kmr_dep_003_source_message(), frappe.ValidationError)
		target_doc, source, row_free = match
		if amt > row_free:
			frappe.throw(
				frappe._(
					"KMR-DEP-003: Only {0} remains available on security-deposit receipt {1}. "
					"Lower the amount or leave the receipt unselected to refund across all held receipts. "
					"Nothing was paid out."
				).format(_fmt_currency(row_free, rplaces), source.name),
				frappe.ValidationError,
			)
		allocations.append((target_doc, source, amt))
	else:
		if not candidates:
			frappe.throw(_kmr_dep_003_source_message(), frappe.ValidationError)
		remaining = amt
		for target_doc, source, row_free in candidates:
			if remaining <= 0:
				break
			w_left = win_remaining.get(target_doc.name, Decimal(0))
			avail_chunk = min(row_free, w_left)
			take = Decimal(str(flt(min(remaining, avail_chunk), rplaces)))
			if take <= 0:
				continue
			allocations.append((target_doc, source, take))
			win_remaining[target_doc.name] = max(Decimal(0), w_left - take)
			remaining -= take
		if remaining > 0:
			allocatable = amt - remaining
			frappe.throw(
				frappe._(
					"KMR-DEP-003: Only {0} of the security deposit is still available to refund "
					"({1} is already requested). Lower the amount. Nothing was paid out."
				).format(_fmt_currency(allocatable, rplaces), _fmt_currency(total_open_drafts, rplaces)),
				frappe.ValidationError,
			)

	prepared = []
	for target_doc, source, chunk_amt in allocations:
		mode = destination_mode or source.mode
		currency = None
		if mode == source.mode:
			currency = frappe.db.get_value("Payment Entry", source.payment_entry, "paid_to_account_currency")
		modes, reasons = request_policy(target_doc.property, foreign_currency=currency)
		cross = int(mode != source.mode)
		code = (reason_code or "").strip() or ("" if cross else "REF-DEP")
		if mode not in modes or (cross and code not in {r["code"] for r in reasons}):
			frappe.throw("Choose an enabled tender and a valid cross-tender refund reason.")
		prepared.append((target_doc, source, chunk_amt, mode, cross, code))

	origin = guard_request_pin(prepared[0][0], pin)
	total_chunks = len(prepared)
	savepoint = f"dep_rfd_{frappe.generate_hash(length=8)}" if total_chunks > 1 else None
	if savepoint:
		frappe.db.savepoint(savepoint)
	drafts = []
	try:
		for idx, (target_doc, source, chunk_amt, mode, cross, code) in enumerate(prepared, start=1):
			chunk_key = _chunk_idempotency_key(key, idx, total_chunks)
			chunk_amount = flt(chunk_amt, rplaces)
			result = draft_request(
				target_doc,
				dict(
					action="deposit_refund",
					folio=target_doc.name,
					reservation=res.name,
					payment_row=source.name,
					source_row=source.name,
					amount=chunk_amount,
					reason_code=code,
					note=note or "",
					idempotency_key=chunk_key,
					destination_mode=mode,
					lane=lane,
					kamra_agent_origin=origin,
					cross_tender=cross,
				),
			)
			result["kind"] = "deposit_refund"
			result["folio"] = target_doc.name
			result["source_row"] = source.name
			result["amount"] = chunk_amount
			drafts.append(result)
	except Exception:
		if savepoint:
			frappe.db.rollback(save_point=savepoint)
		raise
	if savepoint:
		frappe.db.release_savepoint(savepoint)

	first = drafts[0]
	return dict(
		payment_entry=first["payment_entry"],
		workflow_state=first["workflow_state"],
		lane=first["lane"],
		needs_approval=any(d["needs_approval"] for d in drafts),
		cross_tender=int(any(d["cross_tender"] for d in drafts)),
		idempotent_replay=int(all(d["idempotent_replay"] for d in drafts)),
		kind="deposit_refund",
		folio=first["folio"],
		source_row=first["source_row"],
		amount=flt(amt, rplaces),
		payment_entries=[d["payment_entry"] for d in drafts],
		drafts=drafts,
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


def active_holds(folio, currency, *, lock=False, checkout_doc=None, deposit=False, doc=None, exclude_key=None):
	"""Home-currency holds by receipt. None means an active hold has no verifiable value."""
	fields = [
		"kamra_correction_row",
		"base_paid_amount",
		*(["workflow_state", "owner", "kamra_correction_lane", "kamra_refund_destination",
		   "kamra_cross_tender", "kamra_agent_origin"] if checkout_doc else []),
		*(["kamra_payment_kind"] if _pe_has_payment_kind() else []),
		*(["kamra_correction_key"] if exclude_key else []),
		"paid_from_account_currency",
		"source_exchange_rate",
		"received_amount",
		"paid_to_account_currency",
		"paid_amount",
	]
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
		fields,
		as_dict=True,
		for_update=lock,
	)
	holds = {}
	ref_doc = doc or checkout_doc
	for row in rows:
		if _matches_excluded_key(row.get("kamra_correction_key"), exclude_key):
			continue
		is_dep = _is_deposit_pe(row, ref_doc)
		if deposit != is_dep:
			continue
		if checkout_doc:
			if deposit:
				if not deposit_checkout_governed(row):
					continue
			elif not governed_pending(row, checkout_doc):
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

	home = home_currency(doc.property)
	if _is_deposit_pe(pe, doc):
		holds = active_holds(doc.name, home, lock=True, deposit=True, doc=doc)
		if None in holds.values():
			frappe.throw("An existing refund has no verified home-currency amount.")
		source = next((p for p in doc.payments if p.name == pe.kamra_correction_row), None)
		if not source or source.get("payment_kind") != "Security Deposit":
			frappe.throw(_kmr_dep_003_source_message(), frappe.ValidationError)
		remaining = remaining_refundable(doc, source)
		if holds.get(source.name, Decimal(0)) > remaining:
			frappe.throw(
				frappe._(
					"KMR-DEP-003: The deposit refund request exceeds the remaining balance on this security-deposit receipt. "
					"Lower the amount. Nothing was paid out."
				),
				frappe.ValidationError,
			)
		if doc.get("reservation") and frappe.db.exists("DocType", "Security Deposit"):
			dep = frappe.db.get_value(
				"Security Deposit",
				{"reservation": doc.reservation},
				["collected_amount", "refunded_amount", "withheld_amount", "balance"],
				as_dict=True,
				for_update=True,
			)
			if dep and sum(holds.values(), Decimal(0)) > _deposit_held_balance(dep):
				frappe.throw(
					frappe._(
						"KMR-DEP-003: The deposit refund request exceeds the remaining held security deposit. "
						"Lower the amount. Nothing was paid out."
					),
					frappe.ValidationError,
				)
		return
	holds = active_holds(doc.name, home, lock=True, doc=doc)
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
	if doc.get("charges") and not _is_deposit_pe(pe, doc):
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
	deposit_ready = bridge and native_ready_deposit()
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
	candidates = []
	if ready and reader:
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
			*(["kamra_payment_kind"] if _pe_has_payment_kind() else []),
		]
		candidates = frappe.get_all(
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
	pending = []
	dep_pending = []
	reserved = active_holds(doc.name, home, doc=doc) if ready and reader else {}
	actions = []
	dep_actions = []

	def _record_action(target, id, enabled, why="", *, pe=None, hidden=False, kind=None):
		entry_dict = dict(
			id=id,
			enabled=bool(enabled),
			hidden=hidden,
			why="" if enabled else why,
			folio=doc.name,
			payment_entry=pe,
		)
		if kind:
			entry_dict["kind"] = kind
		target.append(entry_dict)

	def action(id, enabled, why="", *, pe=None, hidden=False):
		_record_action(actions, id, enabled, why, pe=pe, hidden=hidden)

	def dep_action(id, enabled, why="", *, pe=None, hidden=False):
		_record_action(dep_actions, id, enabled, why, pe=pe, hidden=hidden, kind="deposit_refund")

	modes_by_currency = {}
	for pe in candidates:
		entry = frappe.get_doc("Payment Entry", pe.name)
		if not frappe.has_permission("Payment Entry", "read", doc=entry):
			continue
		is_dep = _is_deposit_pe(pe, doc)
		if is_dep and not deposit_ready:
			continue
		(dep_pending if is_dep else pending).append(pe)
		emit = dep_action if is_dep else action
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
		emit(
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
		emit(
			"approve_refund",
			interactive()
			and verified
			and pe.get("kamra_refund_destination")
			and pe.kamra_correction_lane == "desk"
			and pe.workflow_state in ("Draft", "Pending Approval"),
			"supervisor_required",
			pe=pe.name,
		)
		emit(
			"send_refund_for_release",
			interactive() and pe.get("kamra_refund_destination") and "Submit for Approval" in transitions,
			"unavailable",
			pe=pe.name,
		)
		emit(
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
	lanes = dict(
		L1=dict(
			enabled=bool(desk and desk_edge and limit > 0),
			limit=limit,
			why="" if desk and desk_edge and limit > 0 else "approval_required",
		),
		L2=dict(enabled=bool(ready and approvers), approver_role=role, approvers=approvers),
		L3=dict(enabled=bool(ready and release_edge)),
	)
	cash_payout = dict(enabled=cash_enabled, session=session, why="" if cash_enabled else "no_open_till")
	cash_modes = [m for m in modes if payment_tender_type(m, prop) in ("Cash", "Foreign Cash")]

	deposit_group = None
	if deposit_ready:
		dep_reserved = active_holds(doc.name, home, deposit=True, doc=doc) if reader else {}
		dep_due = Decimal(0)
		if doc.get("reservation") and frappe.db.exists("DocType", "Security Deposit"):
			dep_row = frappe.db.get_value(
				"Security Deposit",
				{"reservation": doc.reservation},
				["collected_amount", "refunded_amount", "withheld_amount", "balance"],
				as_dict=True,
			)
			if dep_row:
				dep_due = _deposit_held_balance(dep_row)
		dep_tenders = []
		for p in reversed(doc.payments):
			if p.amount <= 0 or p.get("payment_kind") != "Security Deposit" or not p.get("payment_entry"):
				continue
			left = remaining_refundable(doc, p)
			held_row = dep_reserved.get(p.name, 0)
			dep_tenders.append(
				dict(
					row=p.name,
					mode=p.mode,
					default_refund_mode=p.mode,
					received=p.amount,
					refunded=float(Decimal(str(p.amount)) - left),
					reserved=float(held_row) if held_row is not None else None,
					refundable=float(max(0, left - held_row)) if held_row is not None else 0,
					payment_entry=p.get("payment_entry"),
					currency=home,
				)
			)
		dep_available = (
			Decimal(0)
			if None in dep_reserved.values()
			else max(Decimal(0), dep_due - sum(dep_reserved.values(), Decimal(0)))
		)
		dep_actor = bool(roles.intersection({"Front Desk", "Finance", "Hotel Admin", *ADMIN}))
		can_request_deposit = bool(
			can_create
			and dep_actor
			and modes
			and dep_available > 0
			and any(t["refundable"] > 0 and (t["mode"] in modes or reasons) for t in dep_tenders)
		)
		for pe in dep_pending:
			if pe.workflow_state == "Rejected":
				can_retry_dep = can_request_deposit and pe["destination_tender"] in modes and any(
					t["row"] == pe.kamra_correction_row and t["refundable"] > 0 for t in dep_tenders
				)
				dep_action("retry_refund", can_retry_dep, "credit_unavailable", pe=pe.name)
		dep_action(
			"request_deposit_treasury_refund",
			can_request_deposit and interactive() and release_edge,
			"unavailable",
			hidden=not can_request_deposit,
		)
		dep_action(
			"request_deposit_refund",
			can_request_deposit,
			"unavailable",
		)
		deposit_group = dict(
			kind="deposit_refund",
			folio=doc.name,
			reservation=doc.get("reservation"),
			due=float(dep_due),
			available=float(dep_available),
			tenders=dep_tenders,
			enabled_modes=modes,
			cross_tender_reasons=reasons,
			cash_modes=cash_modes,
			lanes=lanes,
			cash_payout=cash_payout,
			can_checkout_with_pending_refund=bool(
				dep_due
				and reader
				and doc.get("reservation")
				and get_setting(prop, "checkout_with_pending_refund")
				and checkout_deposit_credit(doc.reservation, dep_due, prop, folios=[doc]) == dep_due
			),
			pending_requests=dep_pending,
			actions=dep_actions,
		)

	return dict(
		due=float(due),
		treasury_only=closed_retry,
		available=float(available),
		tenders=tenders,
		enabled_modes=modes,
		cross_tender_reasons=reasons,
		cash_modes=cash_modes,
		lanes=lanes,
		cash_payout=cash_payout,
		can_checkout_with_pending_refund=bool(
			due and ready and reader and get_setting(prop, "checkout_with_pending_refund")
			and checkout_credit(doc, due, home) == due
		),
		checkout_with_pending_refund=int(get_setting(prop, "checkout_with_pending_refund") or 0),
		pending_requests=pending,
		actions=actions,
		deposit=deposit_group,
	)


def checkout_blocks(plan, guest_folios):
	credits = {item["folio"]: item["amount"] for item in plan if item["kind"] == "folio"}
	dep_credits = {item["folio"]: item["amount"] for item in plan if item["kind"] == "deposit"}
	if not guest_folios and not credits and not dep_credits:
		return {}
	from kamra.authz import ADMIN

	if not (set(ADMIN) | set(ROLES)).intersection(frappe.get_roles()):
		return {}
	# A later charge can exhaust a credit while its draft still needs withdrawal.
	pending_folios = set()
	other_folios = sorted(set(guest_folios).difference(credits))
	if other_folios and native_ready():
		pending_folios = set(
			frappe.get_all(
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
		)

	dep_ready = native_ready_deposit()
	target_folios = list(
		dict.fromkeys(
			[
				*credits.keys(),
				*(dep_credits.keys() if dep_ready else ()),
				*sorted(pending_folios),
			]
		)
	)
	blocks = {}
	for folio in target_folios:
		try:
			block = options(frappe.get_doc("Folio", folio))
		except frappe.PermissionError as exc:
			# Remove the handled denial from Frappe's messages for the checkout response.
			if getattr(exc, "__frappe_exc_id", None):
				frappe.clear_last_message()
			continue
		amount = credits.get(folio, 0)
		if amount or block.get("pending_requests"):
			due = Decimal(str(block["due"]))
			held_credit = max(0, due - Decimal(str(block["available"])))
			projected_due = min(due, Decimal(str(amount)))
			block["due"] = float(projected_due)
			block["available"] = float(max(0, projected_due - held_credit))
			blocks[folio] = block
		dep_block = block.get("deposit") if dep_ready else None
		dep_amount = dep_credits.get(folio, 0)
		if dep_block and (dep_amount or dep_block.get("pending_requests")):
			dep_due = Decimal(str(dep_block["due"]))
			dep_held = max(0, dep_due - Decimal(str(dep_block["available"])))
			projected_dep = min(dep_due, Decimal(str(dep_amount))) if dep_amount else dep_due
			dep_block = {
				**dep_block,
				"kind": "deposit_refund",
				"folio": folio,
				"due": float(projected_dep),
				"available": float(max(0, projected_dep - dep_held)),
			}
			blocks[f"deposit:{folio}"] = dep_block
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


def checkout_deposit_credit(reservation, due, prop, *, lock=False, folios=None):
	"""OD-6: count deposit refund holds that are Refund Approved or Pending Approval (never unsubmitted Drafts)."""
	if not reservation or not due or due <= 0 or not native_ready_deposit():
		return Decimal(0)
	from kamra.folio import guest_security_windows
	from kamra.ledger import home_currency

	currency = home_currency(prop)
	if folios is None:
		names = guest_security_windows(reservation, prop, for_update=lock)
		docs = [frappe.get_doc("Folio", name, for_update=lock) for name in names]
	else:
		docs = [
			f if f.get("payments") is not None else frappe.get_doc("Folio", f.name, for_update=lock)
			for f in folios
		]
	if not docs:
		return Decimal(0)

	governed_total = Decimal(0)
	reserved_total = Decimal(0)
	for doc in docs:
		governed = active_holds(doc.name, currency, lock=lock, checkout_doc=doc, deposit=True, doc=doc)
		reserved = active_holds(doc.name, currency, lock=lock, deposit=True, doc=doc)
		if any(v is None or not Decimal(v).is_finite() or v <= 0 for v in reserved.values()):
			if lock:
				frappe.throw(
					frappe._("Revise or replace the pending deposit refund. It exceeds the available deposit.")
				)
			return Decimal(0)
		sources = {
			p.name: p for p in (doc.get("payments") or ()) if p.get("payment_kind") == "Security Deposit"
		}
		if any(
			key not in sources or value > remaining_refundable(doc, sources[key])
			for key, value in reserved.items()
		):
			if lock:
				frappe.throw(
					frappe._("Revise or replace the pending deposit refund. It exceeds the available deposit.")
				)
			return Decimal(0)
		reserved_total += sum(reserved.values(), Decimal(0))
		governed_total += sum(governed.values(), Decimal(0))
	if reserved_total > due:
		if lock:
			frappe.throw(
				frappe._("Revise or replace the pending deposit refund. It exceeds the available deposit.")
			)
		return Decimal(0)
	return governed_total if governed_total <= due else Decimal(0)


def refund_overdue(created, now, hours):
	from datetime import timedelta

	return now - created > timedelta(hours=hours)


def pending_entries(prop, folio=None):
	if not native_ready():
		return []
	pe = frappe.qb.DocType("Payment Entry")
	f = frappe.qb.DocType("Folio")
	cols = [
		pe.name, pe.kamra_ref, pe.creation, pe.workflow_state, pe.owner,
		pe.kamra_refund_destination, pe.kamra_correction_lane, pe.kamra_cross_tender,
		pe.kamra_agent_origin, pe.base_paid_amount, pe.paid_amount, pe.paid_from_account_currency,
	]
	if _pe_has_payment_kind():
		cols.append(pe.kamra_payment_kind)
	query = (frappe.qb.from_(pe).join(f).on(f.name == pe.kamra_ref)
		.select(*cols)
		.where((f.property == prop) & (pe.docstatus == 0) & (pe.payment_type == "Pay")
		       & pe.workflow_state.isin(ACTIVE_STATES) & pe.kamra_correction_lane.isin(("desk", "treasury"))
		       & (pe.kamra_correction_key != "") & (pe.kamra_correction_row != "")))
	if folio:
		query = query.where(f.name == folio)
	prop_doc = frappe._dict(property=prop)
	return [
		row for row in query.orderby(pe.creation).run(as_dict=True)
		if governed_pending(row, prop_doc)
	]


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
		status.append(
			dict(
				amount=row.base_paid_amount,
				currency=home_currency(doc.property),
				role=role,
				kind="deposit_refund" if _is_deposit_pe(row, doc) else "folio",
				workflow_state=row.workflow_state,
				lane=row.get("kamra_correction_lane"),
			)
		)
	return status
