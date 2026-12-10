"""Property-governed clearing of open guest ledger differences."""
import json
from decimal import Decimal

import frappe
from frappe import _

from kamra import folio as billing
from kamra.business_date import get_business_date
from kamra.ledger import _money, home_currency, record_charge_ledger
from kamra.pricing import rate_quantum, round_rate_amount
from kamra.settings import get_setting
from kamra.settlement_codes import SETTLEMENT_CHARGE_TYPES, is_settlement_charge

CODES = {"9400": "fx", "9410": "payment"}
RATE_QUANTUM = Decimal("0.000000001")
REFUSAL = "KMR-SET-001: No clearable settlement difference within this property's tolerance."


def _is_legacy_package_element(row, reservation) -> bool:
	"""True for auto-posted package element keys `pkg:<res>:<element>:<date|stay>` (not `:room:`)."""
	if not reservation:
		return False
	key = (row.get("idempotency_key") if hasattr(row, "get") else getattr(row, "idempotency_key", None)) or ""
	prefix = f"pkg:{reservation}:"
	if not key.startswith(prefix):
		return False
	tail = key[len(prefix):]
	if ":" not in tail:
		return False
	element, suffix = tail.rsplit(":", 1)
	return bool(element) and element != "room" and bool(suffix)


def _translation_rounding_bound(rate: Decimal, foreign_currency: str, home: str, n_lines: int) -> Decimal:
	"""Worst-case home residual from per-line home rounding plus foreign minor-unit rounding."""
	return (
		Decimal("0.5") * rate * rate_quantum(currency=foreign_currency)
		+ Decimal(n_lines + 1) * Decimal("0.5") * rate_quantum(currency=home)
	)


def _active(doc):
	voided = billing.void_pairs(doc)
	return [c for c in doc.charges if c.name not in voided]


def _split_payees(doc, for_update):
	if doc.folio_type == "Group" and doc.group_booking:
		scope = billing._window_key(group_booking=doc.group_booking)
	elif doc.reservation:
		scope = billing._window_key(reservation=doc.reservation)
	else:
		return False
	fields = ["folio_type", "payee_type", "payee_company", "payee_agent", "guest", "bill_to_name"]
	if for_update:
		rows = frappe.db.get_values("Folio", filters=scope, fieldname=fields, order_by="name asc",
			as_dict=True, for_update=True)
	else:
		rows = frappe.get_all("Folio", filters=scope, fields=fields)
	return len({(r.payee_type or ("Company" if r.folio_type == "Company" else "Guest"),
		r.payee_company, r.payee_agent, r.guest, r.bill_to_name or "") for r in rows}) > 1


def _active_payments(doc, home):
	security = billing._security_deposit_row_ids(doc)
	payments = [row for idx, row in enumerate(doc.payments) if idx not in security]
	originals = {row.name: row for row in payments}
	reversed_rows = set()
	for row in payments:
		source = originals.get(row.refund_of)
		if (source and source.name not in reversed_rows and _money(row.amount) == -_money(source.amount)
				and (row.currency or home) == (source.currency or home)
				and abs(_money(row.fx_amount)) == abs(_money(source.fx_amount))):
			reversed_rows.update((source.name, row.name))
	return [row for row in payments if row.name not in reversed_rows]


def _foreign_analysis(doc, charges, payments, home):
	"""Use each posting's FX evidence. Legacy contract room and package-element lines may lack a stamp."""
	if not any(p.currency and p.currency != home for p in payments):
		return None, None
	# Mixed or undocumented FX tender cannot be valued in a single reference
	# currency. Never use a domestic payment tolerance for that position.
	if not charges:
		return {}, None
	currency = payments[0].currency
	if not currency or currency == home or any(
		p.currency != currency or not p.fx_amount for p in payments
	):
		return {}, None
	if sum(_money(p.amount) for p in payments) != _money(doc.payments_total):
		return {}, None  # e.g. a held security deposit is outside the bill
	contract = None
	foreign = Decimal(0)
	rates = set()
	for row in charges:
		cur, rate = row.contract_currency, _money(row.contract_fx_rate)
		legacy_contract_line = (
			row.auto_posted
			and doc.reservation
			and not row.share_snapshot
			and not row.transfer_origin
			and (row.charge_type == "Room" or _is_legacy_package_element(row, doc.reservation))
		)
		if not cur and legacy_contract_line:
			if contract is None:
				stay = frappe.get_doc("Reservation", doc.reservation)
				contract = {} if stay.is_day_use else billing.contract_posting_fx(stay)
			cur, rate = contract.get("contract_currency"), _money(contract.get("contract_fx_rate"))
		if cur != currency or not rate.is_finite() or rate <= 0:
			return {}, None
		foreign += _money(row.total) / rate
		rates.add(rate)
	tendered = sum(abs(_money(p.fx_amount)).copy_sign(_money(p.amount)) for p in payments)
	charges_x = round_rate_amount(foreign, 0, currency=currency)
	paid_x = round_rate_amount(tendered, 0, currency=currency)
	charge_rates_9dp = {r.quantize(RATE_QUANTUM) for r in rates}
	single_posting_rate = next(iter(charge_rates_9dp)) if len(charge_rates_9dp) == 1 else None
	payment_rates_9dp = set()
	stated_payment_rates = []
	for p in payments:
		fx_signed = abs(_money(p.fx_amount)).copy_sign(_money(p.amount))
		stated = _money(p.get("exchange_rate") if hasattr(p, "get") else getattr(p, "exchange_rate", None))
		if stated.is_finite() and stated > 0:
			stated_payment_rates.append(stated)
			payment_rates_9dp.add(stated.quantize(RATE_QUANTUM))
		elif fx_signed:
			payment_rates_9dp.add((_money(p.amount) / fx_signed).quantize(RATE_QUANTUM))
		else:
			payment_rates_9dp.add(Decimal(0))
	posting_rate = None
	if len(rates) == 1:
		posting_rate = float(next(iter(rates)))
	elif single_posting_rate is not None:
		posting_rate = float(single_posting_rate)
	elif foreign:
		posting_rate = float(sum(_money(c.total) for c in charges) / foreign)
	if len(stated_payment_rates) == len(payments) and len(payment_rates_9dp) == 1:
		payment_rate = float(next(iter(payment_rates_9dp)))
	else:
		payment_rate = float(_money(doc.payments_total) / tendered) if tendered else None
	single_rate_match = single_posting_rate is not None and payment_rates_9dp == {single_posting_rate}
	foreign_dict = dict(
		foreign_currency=currency,
		foreign_charges=float(charges_x),
		foreign_payments=float(paid_x),
		posting_rate=posting_rate,
		payment_rate=payment_rate,
	)
	rounding_info = (
		single_posting_rate,
		single_rate_match,
		bool(tendered > 0 and charges_x == paid_x),
		currency,
		len(charges),
	)
	return foreign_dict, rounding_info


def _foreign(doc, charges, payments, home):
	"""Use each posting's FX evidence. Legacy contract room and package-element lines may lack a stamp."""
	return _foreign_analysis(doc, charges, payments, home)[0]


def _tolerance(doc, is_fx):
	prefix = "fx_difference" if is_fx else "settlement_difference"
	amount = _money(get_setting(doc.property, prefix + "_amount"))
	pct = _money(get_setting(doc.property, prefix + "_pct"))
	if not (amount.is_finite() and pct.is_finite()) or min(amount, pct) <= 0:
		return Decimal(0)
	return min(amount, max(Decimal(0), _money(doc.payments_total)) * pct / 100)


def _destination_gl(doc, code, for_update):
	config = frappe.db.get_value("Transaction Code", code,
		["txn_type", "charge_type", "disabled", "property", "gl_code"], as_dict=True, for_update=for_update)
	if (config and not config.disabled and config.txn_type == "Non-Revenue" and config.charge_type == SETTLEMENT_CHARGE_TYPES[code]
			and config.property in (None, "", doc.property)):
		return (config.gl_code or "").strip()


def linked_differences(doc, payment):
	"""Active clearings attributed to this receipt, including older postings without explicit links."""
	for row in _active(doc):
		if is_settlement_charge(row):
			links = row.get("settlement_payment_rows")
			linked = payment.name in json.loads(links) if links else payment.creation <= row.creation
			if linked:
				yield row


def reconcile_linked_difference(doc, payment, replacement=None, *, reason=None):
	"""Keep the original clearing only when its replacement tender still qualifies."""
	reversal = None
	for row in linked_differences(doc, payment):
		if replacement:
			view = preview(doc, for_update=True, include_cleared=True)
			home = view["home_currency"]
			currency = payment.currency or home
			within_policy = (
				view.get("reason") == "translation_rounding"
				or abs(_money(row.total)) <= _money(view["tolerance"])
			)
			if (view["clearable"] and view["transaction_code"] == row.transaction_code
					and within_policy
					and currency == (replacement.currency or home)
					and _money(payment.amount) == _money(replacement.amount)
					and (currency == home or _money(payment.fx_amount) == _money(replacement.fx_amount))):
				links = row.get("settlement_payment_rows")
				receipts = json.loads(links) if links else [
					p.name for p in _active_payments(doc, home) if p.creation <= row.creation
				]
				row.db_set("settlement_payment_rows", json.dumps(
					[name for name in receipts if name != payment.name] + [replacement.name]))
				continue
		reversal = billing._void_charge_on_folio(doc, row.name, reason or _("Settlement payment reversed"),
			correction={"gl_code": row.gl_code})
	return reversal


def preview(doc, *, for_update=False, include_cleared=False):
	home = home_currency(doc.property)
	residual = _money(doc.balance)
	result = dict(folio=doc.name, modified=str(doc.modified), home_currency=home, residual=float(residual),
		kind="none", charge_type=None, transaction_code=None, tolerance=0.0, clearable=False,
		foreign_currency=None, foreign_charges=None, foreign_payments=None, posting_rate=None, payment_rate=None,
		reason=None, reason_if_not_clearable=_(REFUSAL))
	if (not residual and not include_cleared) or doc.status == "Closed" or billing.invoiced(doc) or _split_payees(doc, for_update):
		return result
	active = _active(doc)
	charges = [c for c in active if not is_settlement_charge(c)]
	# Replacement reverses the previous posting. Test the full proposed
	# replacement against policy so successive small edits cannot accumulate.
	residual -= sum(_money(c.total) for c in active if is_settlement_charge(c))
	foreign, rounding_info = _foreign_analysis(doc, charges, _active_payments(doc, home), home)
	is_fx = foreign is not None
	code = "9400" if is_fx else "9410"
	tolerance = _tolerance(doc, is_fx)
	max_abs_residual = max(abs(residual), abs(_money(doc.balance)))
	within_limit = tolerance > 0 and max_abs_residual <= tolerance
	is_rounding = False
	if foreign and rounding_info:
		single_rate, rates_match, fx_equal, fx_cur, n_lines = rounding_info
		if single_rate is not None and rates_match and fx_equal:
			is_rounding = max_abs_residual <= _translation_rounding_bound(single_rate, fx_cur, home, n_lines)
	eligible = is_rounding or (within_limit and (not is_fx or bool(foreign)))
	gl = _destination_gl(doc, code, for_update) if eligible else None
	clearable = eligible and bool(gl)
	held_for_refund = False
	if clearable and doc.balance < 0:
		# A native refund request has already reserved this guest credit.
		from kamra.refunds import active_holds, native_ready
		if native_ready() and active_holds(doc.name, home, lock=for_update):
			clearable = False
			held_for_refund = True
	result.update(foreign or {})
	result.update(
		kind=CODES[code],
		transaction_code=code,
		charge_type=SETTLEMENT_CHARGE_TYPES[code],
		gl_code=gl,
		tolerance=float(tolerance),
		clearable=clearable,
		reason="translation_rounding" if is_rounding else None,
		replacement_amount=float(-residual),
	)
	if clearable:
		result["reason_if_not_clearable"] = None
	elif held_for_refund:
		result["reason_if_not_clearable"] = _(REFUSAL)
	elif is_fx and not foreign:
		result["reason_if_not_clearable"] = _(
			"KMR-SET-001: Mixed currencies or charges without a single foreign contract rate "
			"cannot be cleared as an exchange difference. Settle or adjust the folio manually."
		)
	elif not gl and eligible:
		if code == "9400":
			result["reason_if_not_clearable"] = _(
				"Not clearable: the ERP has no Exchange Difference posting (9400). "
				"Ask Finance to enable Exchange Difference (9400)."
			)
		else:
			result["reason_if_not_clearable"] = _("Settlement transaction code {0} needs Finance configuration.").format(code)
	return result


def clear(folio, key, expected_modified):
	from kamra.api import _lock_folio_scope
	from kamra.credit import _is_agent
	from kamra.savings import log_action

	if not key or not key.strip() or len(key) > 140:
		frappe.throw(_("A settlement attempt needs an idempotency key of up to 140 characters."))
	_lock_folio_scope(folios=[folio])
	doc = frappe.get_doc("Folio", folio, for_update=True)
	if doc.reservation:
		windows = frappe.db.get_values("Folio", filters={"reservation": doc.reservation, "name": ("!=", folio)},
			fieldname="name", pluck=True, order_by="name asc", for_update=True)
		if windows and frappe.db.get_value("Folio Charge", {"parent": ("in", windows),
				"idempotency_key": key, "transaction_code": ("in", list(SETTLEMENT_CHARGE_TYPES))}, "name", for_update=True):
			frappe.throw(_("This settlement attempt has already been used on another folio."))
	previous = [c for c in _active(doc) if is_settlement_charge(c)]
	for row in doc.charges:
		if is_settlement_charge(row) and row.idempotency_key == key:
			if row not in previous:
				frappe.throw(_("This settlement attempt has already been reversed."))
			return dict(folio=folio, balance=doc.balance, line=row.name, kind=CODES[row.transaction_code],
				transaction_code=row.transaction_code)
	if expected_modified is not None and str(doc.modified) != str(expected_modified):
		frappe.throw(_("KMR-SET-002: Folio changed since preview; recompute before clearing."))
	view = preview(doc, for_update=True)
	if not view["clearable"]:
		frappe.throw(view["reason_if_not_clearable"])
	if _is_agent():
		return {**view, "requires_human_confirmation": True, "idempotency_key": key}
	for prior in previous:
		billing._void_charge_on_folio(doc, prior.name, _("Replaced by settlement difference clearing"),
			correction={"gl_code": prior.gl_code})
	date = get_business_date(doc.property)
	stay_date = max((str(c.stay_date) for c in _active(doc) if c.stay_date), default=date)
	amount = view["replacement_amount"]
	description = (
		_("{0} (translation rounding)").format(view["charge_type"])
		if view.get("reason") == "translation_rounding"
		else _("{0} within property tolerance {1} {2}").format(
			view["charge_type"], view["home_currency"], view["tolerance"])
	)
	line = doc.append("charges", dict(posting_date=date, stay_date=stay_date, reservation=doc.reservation,
		amount=amount, qty=1, rate=amount, gst_rate=0, auto_posted=1, idempotency_key=key,
		charge_type=view["charge_type"], transaction_code=view["transaction_code"], gl_code=view["gl_code"],
		settlement_payment_rows=json.dumps([p.name for p in _active_payments(doc, view["home_currency"])]),
		description=description))
	billing._recalculate(doc)
	if doc.balance:
		frappe.throw(_(REFUSAL))
	doc.save(ignore_permissions=True)
	record_charge_ledger(doc, line.as_dict(), business_date=date)
	log_action("settlement_difference_cleared", "Folio", folio, doc.property, rationale=line.description,
		before_snapshot={**view, "foreign_residual": (
			view["foreign_charges"] - view["foreign_payments"] if view["foreign_currency"] else None
		)}, after_snapshot=dict(line=line.name, balance=doc.balance, actor=frappe.session.user,
			business_date=date, stay_date=stay_date), strict=True)
	return dict(folio=folio, line=line.name, kind=view["kind"], transaction_code=line.transaction_code, balance=doc.balance)
