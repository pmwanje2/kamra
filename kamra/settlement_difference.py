"""Property-governed clearing of open guest ledger differences."""
import json
from decimal import Decimal

import frappe
from frappe import _

from kamra import folio as billing
from kamra.business_date import get_business_date
from kamra.ledger import _money, home_currency, record_charge_ledger
from kamra.pricing import round_rate_amount
from kamra.settings import get_setting
from kamra.settlement_codes import SETTLEMENT_CHARGE_TYPES, is_settlement_charge

CODES = {"9400": "fx", "9410": "payment"}
REFUSAL = "KMR-SET-001: No clearable settlement difference within this property's tolerance."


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


def _foreign(doc, charges, payments, home):
	"""Use each posting's FX evidence. Legacy contract room nights may lack a stamp."""
	if not any(p.currency and p.currency != home for p in payments):
		return None
	# Mixed or undocumented FX tender cannot be valued in a single reference
	# currency. Never use a domestic payment tolerance for that position.
	if not charges:
		return {}
	currency = payments[0].currency
	if not currency or currency == home or any(
		p.currency != currency or not p.fx_amount for p in payments
	):
		return {}
	if sum(_money(p.amount) for p in payments) != _money(doc.payments_total):
		return {}  # e.g. a held security deposit is outside the bill
	contract = None
	foreign = Decimal(0)
	rates = set()
	for row in charges:
		cur, rate = row.contract_currency, _money(row.contract_fx_rate)
		if not cur and row.charge_type == "Room" and row.auto_posted and doc.reservation and not row.share_snapshot and not row.transfer_origin:
			if contract is None:
				stay = frappe.get_doc("Reservation", doc.reservation)
				contract = {} if stay.is_day_use else billing.contract_posting_fx(stay)
			cur, rate = contract.get("contract_currency"), _money(contract.get("contract_fx_rate"))
		if cur != currency or rate <= 0:
			return {}
		foreign += _money(row.total) / rate
		rates.add(rate)
	tendered = sum(abs(_money(p.fx_amount)).copy_sign(_money(p.amount)) for p in payments)
	charges_x = round_rate_amount(foreign, 0, currency=currency)
	paid_x = round_rate_amount(tendered, 0, currency=currency)
	posting_rate = None
	if len(rates) == 1:
		posting_rate = float(rates.pop())
	elif foreign:
		posting_rate = float(sum(_money(c.total) for c in charges) / foreign)
	return dict(foreign_currency=currency, foreign_charges=float(charges_x), foreign_payments=float(paid_x),
		posting_rate=posting_rate, payment_rate=float(_money(doc.payments_total) / tendered) if tendered else None)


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
			if (view["clearable"] and view["transaction_code"] == row.transaction_code
					and abs(_money(row.total)) <= _money(view["tolerance"])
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
		reason_if_not_clearable=_(REFUSAL))
	if (not residual and not include_cleared) or doc.status == "Closed" or billing.invoiced(doc) or _split_payees(doc, for_update):
		return result
	active = _active(doc)
	charges = [c for c in active if not is_settlement_charge(c)]
	# Replacement reverses the previous posting. Test the full proposed
	# replacement against policy so successive small edits cannot accumulate.
	residual -= sum(_money(c.total) for c in active if is_settlement_charge(c))
	foreign = _foreign(doc, charges, _active_payments(doc, home), home)
	is_fx = foreign is not None
	code = "9400" if is_fx else "9410"
	tolerance = _tolerance(doc, is_fx)
	within_limit = tolerance > 0 and max(abs(residual), abs(_money(doc.balance))) <= tolerance
	gl = _destination_gl(doc, code, for_update) if within_limit else None
	clearable = within_limit and bool(gl) and (not is_fx or bool(foreign))
	if clearable and doc.balance < 0:
		# A native refund request has already reserved this guest credit.
		from kamra.refunds import active_holds, native_ready
		if native_ready() and active_holds(doc.name, home, lock=for_update):
			clearable = False
	result.update(foreign or {})
	result.update(kind=CODES[code], transaction_code=code, charge_type=SETTLEMENT_CHARGE_TYPES[code], gl_code=gl,
		tolerance=float(tolerance), clearable=clearable, replacement_amount=float(-residual))
	if clearable:
		result["reason_if_not_clearable"] = None
	elif not gl and within_limit:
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
	line = doc.append("charges", dict(posting_date=date, stay_date=stay_date, reservation=doc.reservation,
		amount=amount, qty=1, rate=amount, gst_rate=0, auto_posted=1, idempotency_key=key,
		charge_type=view["charge_type"], transaction_code=view["transaction_code"], gl_code=view["gl_code"],
		settlement_payment_rows=json.dumps([p.name for p in _active_payments(doc, view["home_currency"])]),
		description=_("{0} within property tolerance {1} {2}").format(
			view["charge_type"], view["home_currency"], view["tolerance"])))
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
