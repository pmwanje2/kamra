"""OPERA folio corrections. Fiscal documents stay with the accounting bridge."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

import frappe

from kamra.business_date import get_business_date
from kamra.ledger import (
	_currency_places,
	_money,
	_parse_currency_amount,
	_round_currency,
	_settlement_places,
	list_reason_codes,
	original_payment_credit,
)

LABELS = {
	"void_charge": "Void charge",
	"reverse_payment": "Reverse payment",
	"reclassify_tender": "Correct payment mode",
	"partial_refund": "Refund part of payment",
}
FISCAL = (
	"KMR-CN-001: Ask Finance for a Credit Note against the original invoice and a linked refund or rebill."
)
JOURNAL = "Ask Finance to reclassify the tender by Journal Entry; the original receipt stays on file."


def _row(doc, name):
	for field in ("charges", "payments"):
		for row in doc.get(field):
			if row.name == name:
				return row, field == "charges"
	frappe.throw("Select a line on this folio.")


def _request_fingerprint(name, action, code, note, amount, destination, actor):
	return hashlib.sha256(json.dumps([name, action, code, note, amount, destination, actor]).encode()).hexdigest()


def posted_payment_action(row, posted_reference=None):
	"""Read the action on the debit, or verify a pre-marker request against its stored hash."""
	signature = row.correction_signature or ""
	action, separator, digest = signature.partition(":")
	if separator:
		if action in ("reverse_payment", "reclassify_tender", "partial_refund") and len(digest) == 64:
			return action
		return None
	code, separator, note = (posted_reference or "").partition(": ")
	if len(signature) != 64 or not separator or not row.posted_by:
		return None
	# Old requests hashed the unabridged note. A mismatch (including truncation)
	# is inconclusive, so only a verified fingerprint establishes the action.
	for action, amount in (("reverse_payment", None), ("partial_refund", -float(row.amount))):
		for destination in (None, ""):
			if signature == _request_fingerprint(row.refund_of, action, code, note, amount, destination, row.posted_by):
				return action
	return None


def _package_bundle_context(doc, row):
	"""Return `(bundle_rows, is_included_child)` for a charge row on `doc`."""
	from kamra.package_folio import inclusive_bundle_sibling_rows, parse_package_charge_key
	from kamra.packages import folio_package_inclusion_maps

	_mode, allow_inc, el_inc, _pkg_names = folio_package_inclusion_maps(doc)
	_missing, touched = inclusive_bundle_sibling_rows(
		doc.charges, [row.name], allowance_included=allow_inc, element_included=el_inc,
	)
	bnames = touched.get(row.name) or [row.name]
	parsed = parse_package_charge_key(row.get("idempotency_key") or "")
	is_child = bool(len(bnames) > 1 and parsed and parsed[1] != "room")
	by_name = {c.name: c for c in doc.charges}
	return [by_name[n] for n in bnames if n in by_name], is_child


def _block(doc, row, charge, entry):
	if (
		doc.status != "Open"
		or doc.invoice_number
		or doc.get("sales_invoice")
		or (
			doc.reservation and frappe.db.get_value("Reservation", doc.reservation, "status") == "Checked Out"
		)
	):
		return FISCAL
	if str(row.posting_date) > str(get_business_date(doc.property)):
		return "Ask Finance to review the future posting date."
	if charge:
		if row.get("reversal_of") or any(c.get("reversal_of") == row.name for c in doc.charges):
			return "This charge is a reversal or has already been voided."
		if row.get("source_ref"):
			return frappe._(
				"Outlet POS charges can't be voided on the hotel folio. Return the check at the outlet point of sale, or post a folio allowance."
			)
		_bundle_rows, is_included_child = _package_bundle_context(doc, row)
		if is_included_child:
			return frappe._("Included package elements can't be voided on their own. Void the parent room night instead so the bundle stays intact.")
	elif row.get("payment_entry") or row.get("reversal_of"):
		return "ERP-booked receipt. Ask Finance to review the Payment Entry and its allocations. " + JOURNAL
	elif row.payment_kind == "Security Deposit":
		return "Return a security deposit through the stay's deposit record."
	elif row.payment_kind == "Refund" or row.amount <= 0:
		return "A reversal cannot itself be reversed here."
	elif not entry:
		return "Ask Finance to reconcile this payment with its missing ledger entry."
	return ""


def options(doc, name):
	from kamra import stay_window
	from kamra.authz import supervisors_for

	row, charge = _row(doc, name)
	entry = None if charge else original_payment_credit(doc.name, row.name)
	out = _options(doc, row, charge, entry, _open_original_session(doc, entry))
	needs_sup = any(a["requires"] or any(c.requires_approval for c in a["reason_codes"]) for a in out["actions"])
	if out.get("audited_night"):
		audited_sups = (
			stay_window.audited_approvers_for(doc.property, caller=frappe.session.user)
			if out["actions"]
			else []
		)
		out["audited_supervisors"] = audited_sups
		out["supervisors"] = audited_sups if needs_sup else []
	else:
		out["audited_supervisors"] = []
		out["supervisors"] = (
			supervisors_for(doc.property, exclude=frappe.session.user, include_pin_status=True)
			if needs_sup
			else []
		)
	return out


def receipt_fx_share(doc, row, home_amount, left):
	"""The foreign money that returning `home_amount` of this receipt gives back, at the receipt's own rate.

	Returning everything that is left gives back all the foreign money that is left."""
	from kamra.pricing import _minor_unit

	home, places = _money(home_amount), _minor_unit(row.currency)
	refunds = [p for p in doc.payments if p.get("refund_of") == row.name]
	fx_left = _money(row.fx_amount) + sum((_money(p.fx_amount) for p in refunds), Decimal(0))
	only_same_currency = (
		all(p.currency == row.currency and p.fx_amount for p in refunds)
		and _money(row.amount) + sum((_money(p.amount) for p in refunds), Decimal(0)) == _money(left))
	if only_same_currency and home == _money(left):
		share = fx_left
	else:
		share = min(fx_left, _money(_round_currency(_money(row.fx_amount) * home / _money(row.amount), places)))
	if share <= 0:
		frappe.throw(frappe._("Refund amount must be positive."))
	return dict(currency=row.currency, exchange_rate=row.exchange_rate,
	            exchange_rate_date=row.exchange_rate_date, fx_amount=-float(share))


def _open_original_session(doc, entry, *, lock=False):
	if (
		entry
		and entry.session
		and frappe.db.get_value(
			"Cashier Session", {"name": entry.session, "property": doc.property}, "status", for_update=lock
		)
		== "Open"
	):
		return entry.session


def _prior_posting(doc, row):
	return str(row.posting_date) < str(get_business_date(doc.property)) or frappe.db.exists(
		"Night Audit Run",
		{
			"property": doc.property,
			"business_date": row.posting_date,
			"status": ["in", ["Completed", "Completed with Warnings"]],
		},
	)


def _options(doc, row, charge, entry, session, refund_amount=None):
	from kamra import approval_policy, stay_window
	from kamra.folio import settlement_balance
	from kamra.payment_transfers import _remaining_transferable

	balance = settlement_balance(doc)
	blocked = _block(doc, row, charge, entry)
	bundle_rows = _package_bundle_context(doc, row)[0] if charge else [row]
	prior = any(_prior_posting(doc, r) for r in bundle_rows) if charge else _prior_posting(doc, row)
	audited_night = (
		next(
			(
				d for d in (stay_window.is_audited_night_charge(r, get_business_date(doc.property)) for r in bundle_rows)
				if d is not None
			),
			None,
		)
		if charge
		else None
	)
	residual = Decimal(0) if charge else _remaining_transferable(doc, row)
	places = max(_settlement_places(_currency_places(doc.property), balance),
	             _settlement_places(2, row.amount), _settlement_places(2, residual))
	eps = 0.5 * (10 ** -places)
	if not charge and not blocked and residual <= eps:
		blocked = "This payment is already reversed in full."
	credit = -_money(balance)
	if not charge and credit > 0 and doc.charges:
		from kamra.settlement_difference import linked_differences
		# A refund must fit the guest credit both before and after cancelling its clearing.
		credit = min(credit, credit + sum(_money(c.total) for c in linked_differences(doc, row)))
	refund_cap = float(min(residual, max(Decimal(0), credit)))
	actions, denied = [], []
	for action in ["void_charge"] if charge else ["reverse_payment", "reclassify_tender", "partial_refund"]:
		why = blocked or (
			"There is no guest credit to return."
			if action == "partial_refund" and refund_cap <= eps
			else ""
		)
		if (
			not why
			and action in ("reverse_payment", "reclassify_tender")
			and (prior or (entry.session and not session))
		):
			why = JOURNAL
		if why:
			denied.append(dict(id=action, reason=why))
		else:
			category = "Void" if charge else "Refund" if action == "partial_refund" else "Payment Reversal"
			codes = list_reason_codes(category)
			amount_home = (
				sum(abs(r.amount + (r.gst_amount or 0)) for r in bundle_rows)
				if charge
				else float(residual)
			)
			if action == "partial_refund":
				amount_home = refund_cap if refund_amount is None else refund_amount
			if charge and audited_night is not None:
				g = approval_policy.gate(
					doc.property,
					"manager_resign",
					legacy_required=True,
					amount_home=amount_home,
				)
				needs_signoff = bool(g.required or not stay_window._can_sign_off_stay_window(frappe.session.user))
				waived_effective = bool(g.waived and not needs_signoff)
				for c in codes:
					c.requires_approval = needs_signoff
				actions.append(
					dict(
						id=action,
						label=LABELS[action],
						requires=["supervisor_user", "supervisor_pin"] if needs_signoff else [],
						approval_waived_by_policy=waived_effective,
						approval_control=g.control,
						policy_state=g.policy_state if waived_effective else None,
						reason_codes=codes,
					)
				)
			else:
				always = not charge or prior
				g = approval_policy.gate(doc.property, "corrections",
					legacy_required=bool(always or any(c.requires_supervisor for c in codes)), amount_home=amount_home)
				for c in codes:
					c.requires_approval = bool(g.required and (always or c.requires_supervisor))
				actions.append(
					dict(
						id=action,
						label=LABELS[action],
						requires=["supervisor_user", "supervisor_pin"] if always and g.required else [],
						approval_waived_by_policy=g.waived, approval_control=g.control, policy_state=g.policy_state,
						reason_codes=codes,
					)
				)
	ids = {a["id"] for a in actions}
	return dict(
		actions=actions,
		blocked=denied,
		can_void="void_charge" in ids,
		can_reverse="reverse_payment" in ids,
		can_reclassify="reclassify_tender" in ids,
		requires_supervisor=any(a["requires"] for a in actions),
		blocked_reason=blocked or (denied[0]["reason"] if denied and not actions else ""),
		residual=float(residual),
		refund_cap=refund_cap, refund_decimals=_settlement_places(_currency_places(doc.property), refund_cap),
		audited_night=bool(audited_night is not None),
		audited_night_date=str(audited_night) if audited_night is not None else None,
		approval_control="manager_resign" if (charge and audited_night is not None) else "corrections",
		approval_waived_by_policy=any(a["approval_waived_by_policy"] for a in actions),
		policy_state=next((a["policy_state"] for a in actions if a["policy_state"]), None),
	)


def correct(folio, name, action, code, note, key, pin, supervisor_user, supervisor_pin, amount, destination):
	from kamra.api import _refund_folio_payment
	from kamra.authz import require_cashier_pin, verify_supervisor
	from kamra.cashier import authorized_posting_mode, record_cashier_txn, require_open_session
	from kamra.folio import _recalculate, reconcile_reservation_advance, settlement_balance, void_charge, void_charges
	from kamra.ledger import home_currency, record_payment_ledger
	from kamra.localization import assert_payment_mode, takes_currency
	from kamra.pricing import _minor_unit

	if action not in LABELS or not key or len(key) > 100 or not code or not (note or "").strip():
		frappe.throw("Choose a correction and reason, enter a note, and provide a retry key.")
	if action != "partial_refund" and amount is not None:
		frappe.throw("Only a partial refund takes an amount.")
	if destination and action != "reclassify_tender":
		frappe.throw("Only a tender correction takes a destination mode.")
	doc = frappe.get_doc("Folio", folio, for_update=True)
	require_cashier_pin(doc.property, pin)
	row, charge = _row(doc, name)
	prior = next((p for p in [*doc.payments, *doc.charges] if p.get("idempotency_key") == key), None)
	if not prior:
		entry = None if charge else original_payment_credit(doc.name, row.name)
		session = _open_original_session(doc, entry, lock=True)
		opts = _options(doc, row, charge, entry, session, refund_amount=amount)
	if action == "partial_refund":
		# After a successful payout the credit may be exhausted. Validate a retry
		# against the booked refund so it can still match the original signature.
		places = _settlement_places(_currency_places(doc.property), prior.amount) if prior else opts["refund_decimals"]
		amount = float(_parse_currency_amount(amount, places))
	digest = _request_fingerprint(name, action, code, note, amount, destination, frappe.session.user)
	# Persist the action with the existing retry digest on this exact payment.
	signature = digest if charge else f"{action}:{digest}"
	if prior:
		if prior.get("correction_signature") not in (digest, signature):
			frappe.throw("This retry key belongs to another request.")
		result = dict(ok=True, idempotent_replay=1, balance=settlement_balance(doc))
		result["refund" if action == "partial_refund" else "reversal"] = prior.name
		if action == "reclassify_tender":
			result["repost"] = next(
				p.name for p in doc.payments if p.repost_of == name and p.idempotency_key == key + ":repost"
			)
		return result
	allowed = next((a for a in opts["actions"] if a["id"] == action), None)
	if not allowed:
		frappe.throw(
			next(
				(b["reason"] for b in opts["blocked"] if b["id"] == action),
				"Correction unavailable on this row.",
			)
		)
	reason = next((c for c in allowed["reason_codes"] if c.name == code), None)
	if not reason:
		frappe.throw("Choose an enabled reason for this action.")
	from kamra import approval_policy, stay_window
	from kamra.folio import payment_savepoint

	why = f"{code}: {note.strip()}"
	bundle_rows = _package_bundle_context(doc, row)[0] if charge else [row]
	bundle_row_names = [r.name for r in bundle_rows]
	audited_night = (
		next(
			(
				d for d in (stay_window.is_audited_night_charge(r, get_business_date(doc.property)) for r in bundle_rows)
				if d is not None
			),
			None,
		)
		if charge
		else None
	)

	def _exec_void(metadata, *, approver=None, strict_log=False):
		if len(bundle_row_names) > 1:
			out = void_charges(
				doc, bundle_row_names, why, correction=metadata,
				approver=approver, strict_log=strict_log,
			)
			first = out["reversals"][0]
			return {**out, "removed": first["removed"], "reversal": first["reversal"]}
		return void_charge(folio, name, why, correction=metadata, approver=approver, strict_log=strict_log)

	from kamra.folio import _line_tax

	bundle_amount_home = (
		float(
			sum(
				abs(Decimal(str(r.get("amount") or 0)) + _line_tax(r, Decimal(str(r.get("amount") or 0))))
				for r in bundle_rows
			)
		)
		if charge
		else amount or opts["residual"]
	)

	if charge and audited_night is not None:
		# Verify audited-night sign-off (manager_resign gate, Finance/Hotel Admin ONLY,
		# agent refused with KMR-STAY-002) BEFORE entering a savepoint so wrong supervisor
		# PIN attempts persist and are never rolled back.
		approved, audited_waiver = stay_window.verify_audited_void_signoff(
			doc.property,
			folio,
			row,
			audited_night,
			reason=why,
			supervisor_user=supervisor_user,
			supervisor_pin=supervisor_pin,
			amount_home=bundle_amount_home,
		)
		metadata = dict(idempotency_key=key, correction_signature=signature, correction_approved_by=approved)
		with payment_savepoint():
			if audited_waiver:
				approval_policy.record_waiver(
					audited_waiver["gate"],
					property=doc.property,
					action=audited_waiver["action"],
					reference_doctype="Folio",
					reference_name=doc.name,
					reason_code=code,
					reason=why,
					amount=audited_waiver["amount"],
					after={"row": name, "approver": audited_waiver["approver"], "stay_date": str(audited_night)},
				)
			return _exec_void(metadata, approver=approved, strict_log=True)

	amount_home = bundle_amount_home
	g = approval_policy.gate(doc.property, "corrections",
		legacy_required=bool(not charge or reason.requires_supervisor or any(_prior_posting(doc, r) for r in bundle_rows)),
		amount_home=amount_home)
	if g.reason == "agent_origin" or ((supervisor_user or supervisor_pin) and approval_policy.is_agent_origin()):
		frappe.throw(frappe._("This folio correction needs a manager at the hotel screen."), frappe.PermissionError)
	if action == "partial_refund" and _money(amount) > _money(opts["refund_cap"]):
		frappe.throw("Amount exceeds the remaining refundable balance.")
	approved = None
	if g.required or supervisor_user or supervisor_pin:
		approved = verify_supervisor(
			doc.property, supervisor_user, supervisor_pin, requester=frappe.session.user
		)
	elif g.waived:
		if reason.requires_supervisor:
			from kamra.ledger import require_reason
			require_reason(reason.category, code, note, supervisor_pin=pin, property=doc.property)
		approval_policy.record_waiver(g, property=doc.property, action=action, reference_doctype="Folio",
			reference_name=doc.name, reason_code=code, reason=note, amount=amount_home,
			after={"row": name, "approver": approved})
	metadata = dict(idempotency_key=key, correction_signature=signature, correction_approved_by=approved)
	if charge:
		return _exec_void(metadata)
	amount = amount or opts["residual"]
	repost = action == "reclassify_tender"
	from kamra.masters import default_mode_for_tender, payment_tender_type
	dest_tender = None
	row_tender = payment_tender_type(row.mode, doc.property)
	if repost:
		requested = destination
		if destination:
			destination = authorized_posting_mode(doc.property, destination, foreign=bool(row.fx_amount))
			dest_tender = payment_tender_type(destination, doc.property)
		if not destination or destination == row.mode or (not row.fx_amount and dest_tender == "Foreign Cash"):
			frappe.throw("Choose a different valid destination tender.")
		# Foreign notes, a wire, or a card with an account in that currency keep the original FX snapshot.
		keeps_fx = bool(row.fx_amount) and (
			dest_tender in ("Foreign Cash", "Bank Transfer")
			or (dest_tender == "Card" and takes_currency(doc.property, destination, row.currency)))
		currency = row.currency if keeps_fx else home_currency(doc.property)
		assert_payment_mode(doc.property, requested, currency, pack_only=True)
		if any(p.get("idempotency_key") == key + ":repost" for p in doc.payments):
			frappe.throw("Repost retry key already used.")
	# Partial refunds pay out home money, except to a card, which returns the currency it charged.
	# Bookkeeping reversals negate the original tender.
	is_refund = action == "partial_refund"
	mode = default_mode_for_tender(doc.property, "Cash") if is_refund and row_tender == "Foreign Cash" else row.mode
	fx = {}
	if row.fx_amount and is_refund and row_tender == "Card":
		fx = receipt_fx_share(doc, row, amount, opts["residual"])
	elif row.fx_amount and not is_refund:
		fx_places = _minor_unit(row.currency)
		fx = dict(
			currency=row.currency,
			exchange_rate=row.exchange_rate,
			exchange_rate_date=row.exchange_rate_date,
			fx_amount=-_round_currency(_money(row.fx_amount) * _money(amount) / _money(row.amount), fx_places),
		)
	# A pre-arrival advance is still a liability; an in-house advance has moved to Guest.
	from kamra.api import _prearrival_advance_refund_ledger
	advance = _prearrival_advance_refund_ledger(doc, amount, name) == "Deposit"
	# Drawerless bank entries stay drawerless. A cash payout or cash repost
	# needs a live drawer even when the original shift has closed.
	cash_tenders = ("Cash", "Foreign Cash")
	refund_session = session or (require_open_session(doc.property) if payment_tender_type(mode, doc.property) in cash_tenders else None)
	repost_session = session or (require_open_session(doc.property) if dest_tender in cash_tenders else None)
	result = _refund_folio_payment(
		folio,
		amount,
		mode,
		why,
		pin=pin,
		refund_of=name,
		ledger="Deposit" if advance else "Guest",
		correction={**metadata, **fx},
		bookkeeping_action=None if is_refund else action,
		refund_places=opts["refund_decimals"] if is_refund else None,
		session=refund_session,
		reconcile_advance=not repost,
	)
	if repost:
		doc.reload()
		if not keeps_fx:
			fx = {"currency": home_currency(doc.property)}
		elif fx:
			fx["fx_amount"] *= -1
		doc.append(
			"payments",
			dict(
				payment_kind=row.payment_kind,
				posting_date=get_business_date(doc.property),
				mode=destination,
				amount=amount,
				reference=why[:140],
				repost_of=name,
				idempotency_key=key + ":repost",
				correction_approved_by=approved,
				**fx,
			),
		)
		_recalculate(doc)
		doc.save()
		pay = doc.payments[-1]
		from kamra.settlement_difference import reconcile_linked_difference
		reconcile_linked_difference(doc, row, pay)
		record_payment_ledger(
			doc, pay.as_dict(), session=repost_session, ledger="Deposit" if advance else "Guest"
		)
		if repost_session:
			fx_d = _minor_unit(pay.get("currency"))
			fx_note = (
				f"{pay.currency} {float(pay.fx_amount):,.{fx_d}f} @ {pay.exchange_rate}"
				if float(pay.get("fx_amount") or 0) else None
			)
			record_cashier_txn(
				doc.property,
				"Payment",
				destination,
				amount,
				folio=folio,
				reference=why,
				notes=fx_note,
				session=repost_session,
				tender_validated=True,
				currency=pay.get("currency"),
				fx_amount=float(pay.get("fx_amount") or 0),
			)
		if doc.reservation:
			reconcile_reservation_advance(doc.reservation, doc.property, changed_folio=doc)
		result.update(repost=pay.name, balance=settlement_balance(doc))
	return result
