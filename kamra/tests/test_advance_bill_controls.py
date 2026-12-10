"""K-S3: Advance Bill log & preview, recovery endpoint reverse_unused_nights, and audited-night void gate.

Covers K3-01..K3-08 (siteless unit tests + MariaDB/Frappe bench integration tests):
- K3-01: force_advance_bill writes ONE strict Agent Action Log row (nights, folio, amount, scope, stay dates, balances)
- K3-02: audit log insert failure rolls back the advance-bill posting atomically
- K3-03: shared _advance_bill_nights(res, nights) & pure read-only advance_bill_preview match force_advance_bill
         across tonight, N, entire; pre-arrival, in-house, and partially posted stays (zero writes/webhooks)
- K3-04: idempotent retry posts nothing and logs no new nights
- K3-05: reverse_unused_nights dry_run=1 writes nothing; dry_run=0 reverses orphan; second run finds nothing
- K3-06: reverse_unused_nights works for Checked Out stays whose folio is still Open
- K3-07: reverse_unused_nights enforces §6 matrix (audited sign-off, agent refusal, closed folio KMR-STAY-003)
- K3-08: void_folio_charge enforces §6 audited-night gate (Front Desk refused for audited night, allowed for
         same-day / late-posted today / unconsumed / non-night; Finance/Hotel Admin allowed with sign-off;
         agent origin refused; MariaDB 1020/1213/1205 errors never swallowed)
"""

from __future__ import annotations

import datetime as dt
import importlib
import sys
import unittest
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra

ROOT = Path(__file__).resolve().parents[2]


class _AttrDict(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value


class _ValidationError(Exception):
	pass


class _PermissionError(Exception):
	pass


class _QueryDeadlockError(Exception):
	pass


class _QueryTimeoutError(Exception):
	pass


class _TimestampMismatchError(Exception):
	pass


def _parse_date(val) -> dt.date:
	if isinstance(val, dt.datetime):
		return val.date()
	if isinstance(val, dt.date):
		return val
	return dt.date.fromisoformat(str(val)[:10])


def _add_days(val, days: int) -> dt.date:
	return _parse_date(val) + dt.timedelta(days=int(days))


def _date_diff(a, b) -> int:
	return (_parse_date(a) - _parse_date(b)).days


def _cint(val) -> int:
	try:
		return int(float(val or 0))
	except (TypeError, ValueError):
		return 0


def _flt(val) -> float:
	try:
		return float(val or 0)
	except (TypeError, ValueError):
		return 0.0


@contextmanager
def _isolated_kamra_modules(stubs: dict[str, ModuleType], reload_names: tuple[str, ...]):
	"""Import target kamra modules against stubbed dependencies and restore sys.modules + kamra.* cleanly."""
	saved_sys = dict(sys.modules)
	saved_kamra = dict(kamra.__dict__)
	try:
		for name in reload_names:
			sys.modules.pop(name, None)
		for name, mod in stubs.items():
			sys.modules[name] = mod
			if name.startswith("kamra.") and "." not in name[6:]:
				setattr(kamra, name[6:], mod)
		loaded = {}
		for name in reload_names:
			mod = importlib.import_module(name)
			loaded[name] = mod
			if name.startswith("kamra.") and "." not in name[6:]:
				setattr(kamra, name[6:], mod)
		yield loaded
	finally:
		for key in list(sys.modules):
			if key not in saved_sys:
				sys.modules.pop(key, None)
		sys.modules.update(saved_sys)
		for key in list(kamra.__dict__):
			if key not in saved_kamra:
				delattr(kamra, key)
		for key, val in saved_kamra.items():
			setattr(kamra, key, val)


def _charge_row(**overrides):
	base = {
		"name": "FC-001",
		"folio": "FOLIO-CR-001",
		"parent": "FOLIO-CR-001",
		"posting_date": "2031-05-08",
		"stay_date": "2031-05-10",
		"charge_type": "Room",
		"transaction_code": "1000",
		"description": "Room 204 · Standard",
		"amount": 400000.0,
		"gst_rate": 0.0,
		"gst_amount": 0.0,
		"tax_as_posted": 0,
		"total": 400000.0,
		"auto_posted": 1,
		"idempotency_key": "",
		"fixed_charge_key": "",
		"native_pos_order": "",
		"source_ref": "",
		"share_room": "",
		"share_group": "",
		"share_snapshot": "",
		"line_reservation": "RES-CR-001",
		"reservation": "RES-CR-001",
		"idx": 1,
		"folio_status": "Open",
		"folio_type": "Guest",
		"window_no": 1,
		"payee_type": "Guest",
		"payee_company": "",
		"payee_agent": "",
		"guest": "GUEST-CR-1",
		"guest_name": "Amara Osei",
		"invoice_number": "",
		"sales_invoice": "",
		"folio_balance": 400000.0,
		"folio_grand_total": 400000.0,
		"folio_property": "Cedar Ridge Hotel",
		"folio_reservation": "RES-CR-001",
	}
	base.update(overrides)
	return _AttrDict(base)


def _make_ledger_env(
	*,
	reservation=None,
	business_date="2031-05-10",
	posted_nights: dict[str, str] | None = None,
	folio_charges: list[dict] | None = None,
	folios: dict[str, dict] | None = None,
	nightly_rate=400000.0,
	gst_rate=0.0,
	meal_amount=0.0,
	meal_gst=0.0,
	levy_percent=0.0,
	levy_per_night=0.0,
	require_cashier_pin=0,
	currency="UGX",
	user="desk@cedarridge.test",
	user_roles=None,
	agent_origin=False,
	manager_resign_on=True,
	can_read_folio=True,
	log_error_on_action: str | None = None,
	routing_parts=None,
	legacy_billing="Guest",
):
	"""Build an isolated siteless environment for kamra.ledger + kamra.stay_window."""
	prop = "Cedar Ridge Hotel"
	res = _AttrDict(
		doctype="Reservation",
		name="RES-CR-001",
		property=prop,
		guest="GUEST-CR-1",
		guest_name="Amara Osei",
		status="Checked In",
		room="RM-204",
		room_type="STD",
		check_in_date="2031-05-08",
		check_out_date="2031-05-12",
		adults=2,
		children=0,
		agreed_rate=nightly_rate,
		meal_plan=None,
		over_capacity_charge=0,
		over_capacity_guests=0,
		share_group_id=None,
		group_booking=None,
		company=None,
		flags=_AttrDict(),
	)
	if reservation:
		res.update(reservation)

	posted_map: dict[str, str] = dict(posted_nights or {})
	charges_store: list[_AttrDict] = [_AttrDict(c) for c in (folio_charges or [])]
	folios_store: dict[str, _AttrDict] = {
		k: _AttrDict(v)
		for k, v in (
			folios
			or {
				"FOLIO-CR-001": {
					"name": "FOLIO-CR-001",
					"property": prop,
					"reservation": res.name,
					"folio_type": "Guest",
					"window_no": 1,
					"payee_type": "Guest",
					"payee_company": "",
					"payee_agent": "",
					"status": "Open",
					"invoice_number": "",
					"sales_invoice": "",
					"balance": sum(float(c.get("total") or 0) for c in charges_store),
					"grand_total": sum(float(c.get("total") or 0) for c in charges_store),
					"guest": res.guest,
					"guest_name": res.guest_name,
				}
			}
		).items()
	}

	user_roles = user_roles or {
		"desk@cedarridge.test": ["Front Desk"],
		"finance@cedarridge.test": ["Finance"],
		"admin@cedarridge.test": ["Hotel Admin"],
		"agent@cedarridge.test": ["Kamra Agent"],
	}
	events = {
		"open_folio_calls": [],
		"post_room_night_calls": [],
		"save_folio_calls": [],
		"void_charges_calls": [],
		"log_actions": [],
		"waivers": [],
		"pin_checks": [],
		"supervisor_checks": [],
		"lock_calls": [],
		"savepoints": [],
		"rollbacks": [],
		"webhooks": [],
	}

	frappe_mod = ModuleType("frappe")
	frappe_mod.ValidationError = _ValidationError
	frappe_mod.PermissionError = _PermissionError
	frappe_mod.QueryDeadlockError = _QueryDeadlockError
	frappe_mod.QueryTimeoutError = _QueryTimeoutError
	frappe_mod.TimestampMismatchError = _TimestampMismatchError
	frappe_mod._ = lambda text: text
	frappe_mod._dict = _AttrDict
	frappe_mod.session = SimpleNamespace(user=user)
	frappe_mod.flags = _AttrDict(kamra_agent_call=agent_origin)
	frappe_mod.local = SimpleNamespace(response={}, message_log=[], form_dict={})
	frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn)
	frappe_mod.clear_messages = lambda: None
	frappe_mod.generate_hash = lambda length=8: "abcd1234"[:length]
	frappe_mod.log_error = lambda *a, **kw: None

	def _throw(msg, exc=None, title=None):
		raise (exc or _ValidationError)(msg)

	frappe_mod.throw = _throw
	frappe_mod.get_roles = lambda u=None: list(user_roles.get(u or frappe_mod.session.user, []))

	def _has_perm(dt_name, ptype="read", doc=None, user=None):
		if dt_name == "Folio":
			if callable(can_read_folio):
				return can_read_folio(doc)
			return bool(can_read_folio)
		return True

	frappe_mod.has_permission = _has_perm
	frappe_mod.get_meta = lambda dt_name: SimpleNamespace(has_field=lambda f: False)

	def _get_doc(dt_name, name=None, for_update=False):
		if dt_name == "Reservation" and name == res.name:
			return res
		if dt_name == "Folio" and name in folios_store:
			f = folios_store[name]
			f.charges = [c for c in charges_store if c.get("parent") == name or c.get("folio") == name]
			return f
		if dt_name == "Meal Plan" and name:
			return _AttrDict(name=name, code=name, label="Half Board", price_per_adult=meal_amount / max(res.adults or 1, 1), price_per_child=0)
		return _AttrDict(doctype=dt_name, name=name, property=prop, charges=[])

	frappe_mod.get_doc = _get_doc
	frappe_mod.get_cached_doc = lambda dt_name, name: _AttrDict(
		name=name,
		currency=currency,
		room_levy_percent=levy_percent,
		room_levy_per_night=levy_per_night,
		room_levy_taxable=1,
		rates_include_tax=0,
	)

	def _get_value(dt_name, filters, fieldname=None, as_dict=False, for_update=False, order_by=None):
		if dt_name == "Property" and fieldname == "require_cashier_pin":
			return require_cashier_pin
		if dt_name == "Property" and fieldname == "currency":
			return currency
		if dt_name == "Reservation" and filters == res.name:
			if isinstance(fieldname, list):
				return _AttrDict({k: res.get(k) for k in fieldname})
			return res.get(fieldname)
		if dt_name == "Folio":
			if isinstance(filters, str) and filters in folios_store:
				f = folios_store[filters]
				if isinstance(fieldname, list):
					return _AttrDict({k: f.get(k) for k in fieldname})
				return f.get(fieldname)
			if isinstance(filters, dict):
				for f in folios_store.values():
					match = True
					for k, v in filters.items():
						if isinstance(v, tuple) and v[0] == "is" and v[1] == "not set":
							if f.get(k):
								match = False
						elif f.get(k) != v:
							match = False
					if match:
						if isinstance(fieldname, list):
							return _AttrDict({k: f.get(k) for k in fieldname})
						return f.get(fieldname)
		return None

	def _get_values(dt_name, filters=None, fieldname=None, order_by=None, as_dict=False, for_update=False, pluck=False):
		if dt_name == "Folio Charge":
			res_filter = (filters or {}).get("reservation")
			rows = [c for c in charges_store if not res_filter or c.get("reservation") == res_filter]
			if as_dict:
				return [_AttrDict({k: c.get(k) for k in (fieldname or c.keys())}) for c in rows]
			return rows
		return []

	def _sql(query, params=None, as_dict=False):
		if "SELECT DISTINCT fc.parent AS folio" in query:
			return [_AttrDict(folio=fname) for fname in sorted(folios_store)]
		if "FROM `tabFolio Charge` fc" in query:
			voided_origs = {c.get("reversal_of") for c in charges_store if c.get("reversal_of")}
			out = []
			for c in charges_store:
				if c.get("reversal_of") or c.get("name") in voided_origs:
					continue
				fname = c.get("parent") or c.get("folio")
				f = folios_store.get(fname, {})
				out.append(
					_AttrDict(
						**{
							**c,
							"folio": fname,
							"line_reservation": c.get("reservation") or res.name,
							"folio_status": f.get("status", "Open"),
							"folio_type": f.get("folio_type", "Guest"),
							"window_no": f.get("window_no", 1),
							"payee_type": f.get("payee_type", "Guest"),
							"payee_company": f.get("payee_company", ""),
							"payee_agent": f.get("payee_agent", ""),
							"guest": f.get("guest", res.guest),
							"guest_name": f.get("guest_name", res.guest_name),
							"invoice_number": f.get("invoice_number", ""),
							"sales_invoice": f.get("sales_invoice", ""),
							"folio_balance": f.get("balance", 0.0),
							"folio_grand_total": f.get("grand_total", 0.0),
							"folio_property": f.get("property", prop),
							"folio_reservation": f.get("reservation", res.name),
						}
					)
				)
			return out
		return []

	# Transactional savepoint backing for rollback tests (K3-02)
	snapshots: dict[str, tuple] = {}

	def _savepoint(name):
		events["savepoints"].append(name)
		snapshots[name] = (
			dict(posted_map),
			[_AttrDict(dict(c)) for c in charges_store],
			{k: _AttrDict(dict(v)) for k, v in folios_store.items()},
		)

	def _rollback(save_point=None):
		events["rollbacks"].append(save_point)
		if save_point and save_point in snapshots:
			pm, cs, fs = snapshots[save_point]
			posted_map.clear()
			posted_map.update(pm)
			charges_store[:] = cs
			folios_store.clear()
			folios_store.update(fs)

	frappe_mod.db = SimpleNamespace(
		get_value=_get_value,
		get_values=_get_values,
		sql=_sql,
		exists=lambda dt_name, name=None: (dt_name == "Folio" and name in folios_store)
		or (dt_name == "Reservation" and name == res.name),
		savepoint=_savepoint,
		rollback=_rollback,
		release_savepoint=lambda name: snapshots.pop(name, None),
		transaction_writes=0,
		before_commit=SimpleNamespace(_functions=[]),
		after_commit=SimpleNamespace(_functions=[]),
		before_rollback=SimpleNamespace(_functions=[]),
		after_rollback=SimpleNamespace(_functions=[]),
		db_type="sqlite",
	)
	frappe_mod.get_all = lambda *a, **kw: []

	frappe_utils = ModuleType("frappe.utils")
	frappe_utils.add_days = _add_days
	frappe_utils.cint = _cint
	frappe_utils.date_diff = _date_diff
	frappe_utils.flt = _flt
	frappe_utils.getdate = _parse_date
	frappe_utils.now_datetime = lambda: dt.datetime(2031, 5, 10, 12, 0, 0)
	frappe_utils.nowdate = lambda: business_date

	# Stub kamra dependencies
	authz_mod = ModuleType("kamra.authz")
	authz_mod.INVOICE_CORRECTION_ROLES = ("Finance", "Hotel Admin", "Kamra Agent")
	authz_mod.PROFORMA_GENERATION_ROLES = ("Front Desk", "Finance", "Kamra Agent")
	authz_mod.require_roles = lambda *roles, **kw: (lambda fn: fn)
	authz_mod.scrub_pin_arguments = lambda fn: fn

	def _req_pin(p, pin):
		events["pin_checks"].append((p, pin))
		if require_cashier_pin and not pin:
			frappe_mod.throw("Cashier PIN required.")

	def _verify_sup(p, sup_user, sup_pin, **kw):
		events["supervisor_checks"].append((p, sup_user, sup_pin, kw))
		if sup_pin != "4321":
			frappe_mod.throw("Invalid supervisor PIN.")
		return sup_user

	authz_mod.require_cashier_pin = _req_pin
	authz_mod.verify_supervisor = _verify_sup
	authz_mod.assert_property_access = lambda p: None

	crs_mod = ModuleType("kamra.crs")
	crs_mod.assert_property_access = lambda p: None

	bd_mod = ModuleType("kamra.business_date")
	bd_mod.get_business_date = lambda p: business_date

	erp_books_mod = ModuleType("kamra.erp_books")
	erp_books_mod.erp_screens = lambda: False
	erp_books_mod.kept_in_erp = lambda *a, **kw: (lambda fn: fn)
	erp_books_mod.receivables_source = lambda *a, **kw: "local"
	erp_books_mod.refuse_kept_in_erp = lambda *a, **kw: None

	sc_mod = ModuleType("kamra.settlement_codes")
	sc_mod.SETTLEMENT_CHARGE_TYPES = frozenset()
	sc_mod.is_settlement_charge = lambda *a, **kw: False

	shares_mod = ModuleType("kamra.shares")

	@contextmanager
	def _curr_inv():
		yield

	shares_mod.current_inventory_reads = _curr_inv
	shares_mod.share_group_members = lambda *a, **kw: []
	shares_mod.has_posted_share_nights = lambda *a, **kw: False

	ap_mod = ModuleType("kamra.approval_policy")
	ap_mod.is_agent_origin = lambda: bool(agent_origin or "Kamra Agent" in frappe_mod.get_roles())

	def _gate(p, control, legacy_required=True, amount_home=0):
		if ap_mod.is_agent_origin():
			return _AttrDict(control=control, required=True, waived=False, reason="agent_origin")
		if manager_resign_on:
			return _AttrDict(control=control, required=True, waived=False, reason="policy_on")
		return _AttrDict(control=control, required=False, waived=True, reason="policy_off")

	ap_mod.gate = _gate

	def _rec_waiver(g, **kw):
		events["waivers"].append((g, kw))
		return "WAIVER-001"

	ap_mod.record_waiver = _rec_waiver

	savings_mod = ModuleType("kamra.savings")

	def _log_action(action_type, *args, **kwargs):
		if log_error_on_action and action_type == log_error_on_action:
			raise RuntimeError(f"Simulated log failure on {action_type}")
		events["log_actions"].append((action_type, args, kwargs))
		return f"LOG-{len(events['log_actions'])}"

	savings_mod.log_action = _log_action

	from contextvars import ContextVar

	folio_mod = ModuleType("kamra.folio")
	folio_mod.advance_share_targets = ContextVar("advance_share_targets", default=None)
	folio_mod.NOT_VOIDED = (
		"(IFNULL(fc.reversal_of, '') = '' AND NOT EXISTS "
		"(SELECT 1 FROM `tabFolio Charge` v WHERE v.parent = fc.parent AND v.reversal_of = fc.name))"
	)
	folio_mod.sales_invoice_field = lambda: []
	folio_mod.lock_room_night_group = lambda r: None

	@contextmanager
	def _payment_savepoint():
		pt = "sp_test"
		frappe_mod.db.savepoint(pt)
		try:
			yield
		except Exception:
			frappe_mod.db.rollback(save_point=pt)
			raise
		finally:
			frappe_mod.db.release_savepoint(pt)

	folio_mod.payment_savepoint = _payment_savepoint

	def _open_folio(r, prearrival=False):
		events["open_folio_calls"].append(r.name)
		return "FOLIO-CR-001"

	folio_mod.open_folio = _open_folio
	folio_mod.existing_guest_window = lambda rname, for_update=False: (
		folios_store.get("FOLIO-CR-001") if "FOLIO-CR-001" in folios_store else None
	)
	folio_mod.existing_company_folio = lambda r, for_update=False: None
	folio_mod.window_folio = lambda reservation=None, group_booking=None, window_no=1, for_update=False, existing_only=False: (
		"FOLIO-CR-001" if "FOLIO-CR-001" in folios_store else None
	)
	folio_mod.legacy_billing_type = lambda r, ct, tc=None, for_update=False: legacy_billing
	folio_mod._is_closed_or_invoiced = lambda f: bool(
		f.get("status") == "Closed" or f.get("invoice_number") or f.get("sales_invoice")
	)
	folio_mod._posted_charge_folio = lambda rname, ct, day, lock=False: (
		posted_map.get(str(day)) if ct == "Room" else None
	)
	folio_mod._charge_posted = lambda rname, ct, day, lock=False: bool(
		ct == "Room" and str(day) in posted_map
	)
	folio_mod._meal_plan_allowance_posted = lambda rname, day: False
	folio_mod._day_use_room_charge = lambda r, day: None
	folio_mod._overnight_rate = lambda r, day: (nightly_rate, gst_rate, None)
	folio_mod._nightly_room_rate = lambda r, day: nightly_rate
	folio_mod._nightly_gst = lambda r, day: gst_rate
	folio_mod._posting_rate = lambda rate, gst, p: rate
	folio_mod._quoted_room_night = lambda r, day: {}
	folio_mod._room_posting_budget = lambda r, rate, gst, quote, use_quote=True, package=None: (rate, None, {})
	folio_mod._fnb_gst = lambda p: meal_gst
	folio_mod.locked_night = lambda r, day: None
	folio_mod.room_levy_components = lambda base, pct, fixed, unit: (
		Decimal(str(base)) * Decimal(str(pct)) / Decimal(100),
		Decimal(str(fixed)),
	)
	folio_mod._line_tax = lambda row, amt: (
		Decimal(str(row.get("gst_amount") or 0))
		if _cint(row.get("tax_as_posted"))
		else amt * Decimal(str(row.get("gst_rate") or 0)) / Decimal(100)
	)
	folio_mod.settlement_balance = lambda f, for_update=False: float((f or {}).get("balance") or 0.0)

	def _post_room_night(r, day, advance_bill=False):
		events["post_room_night_calls"].append((r.name, str(day), advance_bill))
		if str(day) in posted_map:
			return False
		target = (routing_parts[0]["folio"] if routing_parts else "FOLIO-CR-001")
		tax = round(nightly_rate * gst_rate / 100.0, 2)
		gross = nightly_rate + tax
		row_name = f"FC-ADV-{len(charges_store) + 1}"
		charges_store.append(
			_charge_row(
				name=row_name,
				parent=target,
				folio=target,
				posting_date=business_date,
				stay_date=str(day),
				amount=nightly_rate,
				gst_rate=gst_rate,
				gst_amount=tax,
				total=gross,
				reservation=r.name,
			)
		)
		posted_map[str(day)] = target
		if target in folios_store:
			folios_store[target]["balance"] = float(folios_store[target].get("balance") or 0) + gross
			folios_store[target]["grand_total"] = float(folios_store[target].get("grand_total") or 0) + gross
		events["webhooks"].append(("folio.posted", target, str(day)))
		return True

	folio_mod.post_room_night = _post_room_night

	def _void_charges(fdoc, rows, reason, **kw):
		events["void_charges_calls"].append((fdoc.name, list(rows), reason, kw))
		reversals = []
		for rname in rows:
			orig = next((c for c in charges_store if c.name == rname), None)
			rev_name = f"REV-{rname}"
			charges_store.append(
				_charge_row(
					name=rev_name,
					parent=fdoc.name,
					folio=fdoc.name,
					posting_date=business_date,
					stay_date=orig.stay_date if orig else business_date,
					amount=-(orig.amount if orig else 0),
					total=-(orig.total if orig else 0),
					reversal_of=rname,
				)
			)
			if orig and fdoc.name in folios_store:
				folios_store[fdoc.name]["balance"] -= float(orig.total or 0)
			reversals.append({"original": rname, "reversal": rev_name, "removed": {}})
		return {"folio": fdoc.name, "reversals": reversals, "balance": folios_store[fdoc.name]["balance"]}

	folio_mod.void_charges = _void_charges

	routing_mod = ModuleType("kamra.routing")
	routing_mod.route = lambda *a, **kw: routing_parts

	pkg_mod = ModuleType("kamra.packages")
	pkg_mod.active_package_for_reservation = lambda r, day: None
	pkg_mod._adjust_provision = lambda *a, **kw: None
	pkg_mod.boundary_addon_repost_plan = lambda *a, **kw: []

	api_mod = ModuleType("kamra.api")
	api_mod._lock_folio_scope = lambda reservations=(), folios=(), lock_groups=False: events["lock_calls"].append(
		(list(reservations), list(folios), lock_groups)
	)
	api_mod._with_snapshot_retry = lambda fn, **kw: fn()

	babel_mod = ModuleType("babel")
	babel_numbers = ModuleType("babel.numbers")
	babel_numbers.get_currency_precision = lambda ccy: {"UGX": 0, "USD": 2, "KWD": 3}.get(ccy, 2)

	pricing_mod = ModuleType("kamra.pricing")
	pricing_mod._minor_unit = lambda ccy: {"UGX": 0, "USD": 2, "KWD": 3}.get(ccy, 2)
	pricing_mod.property_currency = lambda p: currency
	pricing_mod.round_rate_amount = lambda amt, *a, **kw: Decimal(str(amt))

	loc_mod = ModuleType("kamra.localization")
	loc_mod.pack_for = lambda p: SimpleNamespace(
		locale=lambda prop_doc=None: {"currency_symbol": f"{currency} "}
	)
	loc_mod.money_text = lambda p, amt: f"{currency} {float(amt or 0):,.0f}"

	stubs = {
		"babel": babel_mod,
		"babel.numbers": babel_numbers,
		"frappe": frappe_mod,
		"frappe.utils": frappe_utils,
		"kamra.authz": authz_mod,
		"kamra.crs": crs_mod,
		"kamra.business_date": bd_mod,
		"kamra.erp_books": erp_books_mod,
		"kamra.settlement_codes": sc_mod,
		"kamra.shares": shares_mod,
		"kamra.approval_policy": ap_mod,
		"kamra.savings": savings_mod,
		"kamra.folio": folio_mod,
		"kamra.routing": routing_mod,
		"kamra.packages": pkg_mod,
		"kamra.pricing": pricing_mod,
		"kamra.localization": loc_mod,
		"kamra.api": api_mod,
	}
	return res, stubs, events, charges_store, folios_store


class TestAdvanceBillControlsSiteless(unittest.TestCase):
	def setUp(self):
		super().setUp()
		self._saved_sys_modules = dict(sys.modules)
		self._saved_kamra_attrs = dict(kamra.__dict__)

	def tearDown(self):
		for key in list(sys.modules):
			if key not in self._saved_sys_modules:
				sys.modules.pop(key, None)
		sys.modules.update(self._saved_sys_modules)
		for key in list(kamra.__dict__):
			if key not in self._saved_kamra_attrs:
				delattr(kamra, key)
		for key, val in self._saved_kamra_attrs.items():
			setattr(kamra, key, val)
		super().tearDown()
	# K3-01
	def test_k3_01_force_advance_bill_writes_strict_audit_log(self):
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-08", "check_out_date": "2031-05-12", "status": "Checked In"},
			business_date="2031-05-10",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			out = ledger.force_advance_bill(res.name, nights="entire")

		self.assertEqual(out["nights_posted"], ["2031-05-10", "2031-05-11"])
		adv_logs = [entry for entry in events["log_actions"] if entry[0] == "force_advance_bill"]
		self.assertEqual(len(adv_logs), 1, "force_advance_bill must write exactly ONE Agent Action Log row")
		action_type, _args, kwargs = adv_logs[0]
		self.assertEqual(action_type, "force_advance_bill")
		self.assertTrue(kwargs.get("strict"), "force_advance_bill audit log must use strict=True")
		snap = kwargs.get("after_snapshot") or {}
		self.assertEqual(snap.get("nights"), ["2031-05-10", "2031-05-11"])
		self.assertEqual(snap.get("folio"), "FOLIO-CR-001")
		self.assertEqual(snap.get("amount"), 800000.0)
		self.assertEqual(snap.get("requested_scope"), "entire")
		self.assertEqual(snap.get("stay_dates"), ["2031-05-08", "2031-05-12"])
		self.assertEqual(snap.get("balance_before"), 0.0)
		self.assertEqual(snap.get("balance_after"), 800000.0)

	# K3-02
	def test_k3_02_force_advance_bill_log_failure_rolls_back_posting(self):
		res, stubs, events, charges_store, folios_store = _make_ledger_env(
			reservation={"check_in_date": "2031-05-08", "check_out_date": "2031-05-11", "status": "Checked In"},
			business_date="2031-05-10",
			log_error_on_action="force_advance_bill",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			with self.assertRaises(_ValidationError) as ctx:
				ledger.force_advance_bill(res.name, nights="tonight")

		msg = str(ctx.exception)
		self.assertNotIn("KMR-PIN-500", msg)
		self.assertNotIn("PIN operation", msg)
		self.assertIn("audit log", msg.lower())
		self.assertIn("rolled back", msg.lower())
		self.assertEqual(charges_store, [], "Failed strict audit log must roll back posted folio charges")
		self.assertEqual(folios_store["FOLIO-CR-001"]["balance"], 0.0)
		self.assertTrue(events["rollbacks"], "Expected savepoint rollback on strict log failure")

	# K3-03
	def test_k3_03_shared_advance_bill_nights_and_non_mutating_preview(self):
		cases = (
			("pre_arrival_tonight", "Confirmed", "2031-05-12", "2031-05-15", "2031-05-10", {}, "tonight", ["2031-05-12"]),
			("pre_arrival_2", "Confirmed", "2031-05-12", "2031-05-15", "2031-05-10", {}, "2", ["2031-05-12", "2031-05-13"]),
			("pre_arrival_entire", "Confirmed", "2031-05-12", "2031-05-15", "2031-05-10", {}, "entire", ["2031-05-12", "2031-05-13", "2031-05-14"]),
			("in_house_tonight", "Checked In", "2031-05-08", "2031-05-13", "2031-05-10", {}, "tonight", ["2031-05-10"]),
			("in_house_2", "Checked In", "2031-05-08", "2031-05-13", "2031-05-10", {}, "2", ["2031-05-10", "2031-05-11"]),
			("in_house_entire", "Checked In", "2031-05-08", "2031-05-13", "2031-05-10", {}, "entire", ["2031-05-10", "2031-05-11", "2031-05-12"]),
			("partial_posted_tonight", "Checked In", "2031-05-08", "2031-05-13", "2031-05-10", {"2031-05-10": "FOLIO-CR-001"}, "tonight", []),
			("partial_posted_2", "Checked In", "2031-05-08", "2031-05-13", "2031-05-10", {"2031-05-10": "FOLIO-CR-001"}, "2", ["2031-05-11"]),
			("partial_posted_entire", "Checked In", "2031-05-08", "2031-05-13", "2031-05-10", {"2031-05-10": "FOLIO-CR-001"}, "entire", ["2031-05-11", "2031-05-12"]),
		)
		for label, status, ci, co, bd, already, scope, expected in cases:
			with self.subTest(case=label):
				res, stubs, events, _, _ = _make_ledger_env(
					reservation={"status": status, "check_in_date": ci, "check_out_date": co},
					business_date=bd,
					posted_nights=already,
				)
				with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
					ledger = mods["kamra.ledger"]
					self.assertTrue(hasattr(ledger, "_advance_bill_nights"), "Missing shared _advance_bill_nights(res, nights)")
					self.assertTrue(hasattr(ledger, "advance_bill_preview"), "Missing advance_bill_preview endpoint")

					selected = ledger._advance_bill_nights(res, scope)
					self.assertEqual(selected, expected)

					preview = ledger.advance_bill_preview(res.name, nights=scope)
					self.assertEqual(preview["nights"], expected)
					self.assertEqual(preview["estimated_amount"], 400000.0 * len(expected))
					# Pure read-only: zero folio opens, zero postings, zero webhooks, zero savepoints/rollbacks, zero logs!
					self.assertEqual(events["open_folio_calls"], [])
					self.assertEqual(events["post_room_night_calls"], [])
					self.assertEqual(events["webhooks"], [])
					self.assertEqual(events["savepoints"], [])
					self.assertEqual(events["rollbacks"], [])
					self.assertEqual(events["log_actions"], [])

					# Posting must select the exact same nights as preview
					posted = ledger.force_advance_bill(res.name, nights=scope)
					self.assertEqual(posted["nights_posted"], preview["nights"])
					self.assertEqual(posted["amount"], preview["estimated_amount"])

	# K3-04
	def test_k3_04_idempotent_retry_posts_nothing_and_logs_nothing(self):
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-08", "check_out_date": "2031-05-12", "status": "Checked In"},
			business_date="2031-05-10",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			first = ledger.force_advance_bill(res.name, nights="entire")
			self.assertEqual(first["nights_posted"], ["2031-05-10", "2031-05-11"])
			self.assertEqual(len([e for e in events["log_actions"] if e[0] == "force_advance_bill"]), 1)

			retry = ledger.force_advance_bill(res.name, nights="entire")
			self.assertEqual(retry["nights_posted"], [])
			self.assertEqual(retry["amount"], 0.0)
			self.assertEqual(
				len([e for e in events["log_actions"] if e[0] == "force_advance_bill"]),
				1,
				"Idempotent retry must not log new advance-bill nights",
			)

	# K3-05
	def test_k3_05_reverse_unused_nights_dry_run_execute_and_repeat(self):
		orphan = _charge_row(name="FC-ORPHAN-10", stay_date="2031-05-10", posting_date="2031-05-08", amount=400000.0, total=400000.0)
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-10", "status": "Checked In"},
			business_date="2031-05-10",
			folio_charges=[orphan],
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			self.assertTrue(hasattr(ledger, "reverse_unused_nights"), "Missing reverse_unused_nights endpoint")

			# Default dry_run=1 writes nothing
			dry = ledger.reverse_unused_nights(res.name)
			self.assertTrue(dry["dry_run"])
			self.assertFalse(dry["reversed"])
			self.assertEqual(dry["nights"], ["2031-05-10"])
			self.assertEqual(dry["credit_total"], 400000)
			self.assertTrue(dry["token"])
			self.assertEqual(events["void_charges_calls"], [])
			self.assertEqual(events["log_actions"], [])

			# Missing confirmation token refuses KMR-STAY-001
			with self.assertRaises(_ValidationError) as ctx:
				ledger.reverse_unused_nights(res.name, dry_run=0)
			self.assertIn("KMR-STAY-001", str(ctx.exception))
			self.assertEqual(events["void_charges_calls"], [])

			# Execute with valid token
			done = ledger.reverse_unused_nights(res.name, confirm_reversal=dry["token"], reason="Stay shortened", dry_run=0)
			self.assertFalse(done["dry_run"])
			self.assertTrue(done["reversed"])
			self.assertEqual(done["nights"], ["2031-05-10"])
			self.assertEqual(len(done["reversals"]), 1)
			self.assertEqual(len(events["void_charges_calls"]), 1)
			rev_logs = [e for e in events["log_actions"] if e[0] == "stay_charges_reversed"]
			self.assertEqual(len(rev_logs), 1)
			self.assertTrue(rev_logs[0][2].get("strict"))

			# Second run finds nothing and writes nothing
			again = ledger.reverse_unused_nights(res.name, confirm_reversal=dry["token"], reason="Retry", dry_run=0)
			self.assertFalse(again["reversed"])
			self.assertEqual(again["nights"], [])
			self.assertEqual(again["reversals"], [])
			self.assertEqual(len(events["void_charges_calls"]), 1)

	# K3-06
	def test_k3_06_reverse_unused_nights_checked_out_stay_with_open_folio(self):
		orphan = _charge_row(name="FC-CO-10", stay_date="2031-05-10", posting_date="2031-05-08", amount=400000.0, total=400000.0)
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-10", "status": "Checked Out"},
			business_date="2031-05-10",
			folio_charges=[orphan],
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			dry = ledger.reverse_unused_nights(res.name)
			self.assertEqual(dry["nights"], ["2031-05-10"])
			done = ledger.reverse_unused_nights(res.name, confirm_reversal=dry["token"], reason="Post-checkout orphan cleanup", dry_run=0)
			self.assertTrue(done["reversed"])
			self.assertEqual(done["nights"], ["2031-05-10"])
			self.assertEqual(len(events["void_charges_calls"]), 1)

	# K3-07
	def test_k3_07_reverse_unused_nights_matrix_audited_agent_and_closed_folio(self):
		# 1. Audited night + Front Desk -> KMR-STAY-002
		audited_orphan = _charge_row(name="FC-AUD-09", stay_date="2031-05-09", posting_date="2031-05-08")
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-09", "status": "Checked In"},
			business_date="2031-05-10",
			folio_charges=[audited_orphan],
			user="desk@cedarridge.test",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			tok = ledger.reverse_unused_nights(res.name)["token"]
			with self.assertRaises(_ValidationError) as ctx:
				ledger.reverse_unused_nights(res.name, confirm_reversal=tok, reason="Desk attempt", dry_run=0)
			self.assertIn("KMR-STAY-002", str(ctx.exception))
			self.assertEqual(events["void_charges_calls"], [])

		# 2. Audited night + Kamra Agent -> KMR-STAY-002 (non-recoverable)
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-09", "status": "Checked In"},
			business_date="2031-05-10",
			folio_charges=[audited_orphan],
			user="agent@cedarridge.test",
			agent_origin=True,
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			tok = ledger.reverse_unused_nights(res.name)["token"]
			with self.assertRaises(_ValidationError) as ctx:
				ledger.reverse_unused_nights(
					res.name, confirm_reversal=tok, reason="Agent attempt",
					supervisor_user="finance@cedarridge.test", supervisor_pin="4321", dry_run=0,
				)
			self.assertIn("KMR-STAY-002", str(ctx.exception))
			self.assertFalse(stubs["frappe"].local.response["refusal"]["recoverable"])

		# 3. Audited night + Finance with reason + supervisor PIN -> allowed
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-09", "status": "Checked In"},
			business_date="2031-05-10",
			folio_charges=[audited_orphan],
			user="finance@cedarridge.test",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			tok = ledger.reverse_unused_nights(res.name)["token"]
			done = ledger.reverse_unused_nights(
				res.name, confirm_reversal=tok, reason="Finance audited cleanup",
				supervisor_user="finance@cedarridge.test", supervisor_pin="4321", dry_run=0,
			)
			self.assertTrue(done["reversed"])
			self.assertEqual(done["approver"], "finance@cedarridge.test")

		# 4a. Closed / invoiced folio -> KMR-STAY-003 with accurate recovery wording (no "change the dates")
		closed_orphan = _charge_row(name="FC-CL-10", stay_date="2031-05-10", posting_date="2031-05-08")
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-10", "status": "Checked Out"},
			business_date="2031-05-10",
			folio_charges=[closed_orphan],
			folios={
				"FOLIO-CR-001": {
					"name": "FOLIO-CR-001",
					"property": "Cedar Ridge Hotel",
					"reservation": "RES-CR-001",
					"folio_type": "Guest",
					"window_no": 1,
					"status": "Closed",
					"invoice_number": "INV-CR-2031-009",
					"sales_invoice": "",
					"balance": 0.0,
					"grand_total": 400000.0,
					"guest": "GUEST-CR-1",
					"guest_name": "Amara Osei",
				}
			},
			user="finance@cedarridge.test",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			tok = ledger.reverse_unused_nights(res.name)["token"]
			with self.assertRaises(_ValidationError) as ctx:
				ledger.reverse_unused_nights(
					res.name, confirm_reversal=tok, reason="Try closed",
					supervisor_user="finance@cedarridge.test", supervisor_pin="4321", dry_run=0,
				)
			msg = str(ctx.exception)
			self.assertIn("KMR-STAY-003", msg)
			self.assertNotIn("change the dates", msg.lower())
			self.assertNotIn("new dates", msg.lower())
			self.assertIn("credit note", msg.lower())
			self.assertEqual(events["void_charges_calls"], [])

		# 4b. Closed folio without invoice_number -> KMR-STAY-003 without "change the dates"
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-10", "status": "Checked Out"},
			business_date="2031-05-10",
			folio_charges=[closed_orphan],
			folios={
				"FOLIO-CR-001": {
					"name": "FOLIO-CR-001",
					"property": "Cedar Ridge Hotel",
					"reservation": "RES-CR-001",
					"folio_type": "Guest",
					"window_no": 1,
					"status": "Closed",
					"invoice_number": "",
					"sales_invoice": "",
					"balance": 0.0,
					"grand_total": 400000.0,
					"guest": "GUEST-CR-1",
					"guest_name": "Amara Osei",
				}
			},
			user="finance@cedarridge.test",
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			tok = ledger.reverse_unused_nights(res.name)["token"]
			with self.assertRaises(_ValidationError) as ctx:
				ledger.reverse_unused_nights(
					res.name, confirm_reversal=tok, reason="Try closed no invoice",
					supervisor_user="finance@cedarridge.test", supervisor_pin="4321", dry_run=0,
				)
			msg = str(ctx.exception)
			self.assertIn("KMR-STAY-003", msg)
			self.assertNotIn("change the dates", msg.lower())
			self.assertNotIn("new dates", msg.lower())
			self.assertEqual(events["void_charges_calls"], [])

		# 4c. Closed folio caller cannot read -> neutral KMR-STAY-003 without folio/invoice or "new dates"
		res, stubs, events, _, _ = _make_ledger_env(
			reservation={"check_in_date": "2031-05-05", "check_out_date": "2031-05-10", "status": "Checked Out"},
			business_date="2031-05-10",
			folio_charges=[closed_orphan],
			folios={
				"FOLIO-CR-001": {
					"name": "FOLIO-CR-001",
					"property": "Cedar Ridge Hotel",
					"reservation": "RES-CR-001",
					"folio_type": "Guest",
					"window_no": 1,
					"status": "Closed",
					"invoice_number": "INV-CR-2031-009",
					"sales_invoice": "",
					"balance": 0.0,
					"grand_total": 400000.0,
					"guest": "GUEST-CR-1",
					"guest_name": "Amara Osei",
				}
			},
			user="desk@cedarridge.test",
			can_read_folio=False,
		)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.ledger")) as mods:
			ledger = mods["kamra.ledger"]
			tok = ledger.reverse_unused_nights(res.name)["token"]
			with self.assertRaises(_ValidationError) as ctx:
				ledger.reverse_unused_nights(
					res.name, confirm_reversal=tok, reason="Try unreadable closed", dry_run=0,
				)
			msg = str(ctx.exception)
			self.assertIn("KMR-STAY-003", msg)
			self.assertNotIn("INV-CR-2031-009", msg)
			self.assertNotIn("FOLIO-CR-001", msg)
			self.assertNotIn("change the dates", msg.lower())
			self.assertNotIn("new dates", msg.lower())

	# K3-08
	def test_k3_08_void_folio_charge_audited_night_gate(self):
		"""Front Desk refused for audited night (stay_date < bd AND posting_date < bd),
		allowed for night posted today (incl. late-posted today) or unconsumed future night;
		Finance / Hotel Admin allowed with sign-off; agent refused."""
		from kamra.tests.rate_matrix_harness import RateMatrixHarness  # verify import path works

		self.assertIsNotNone(RateMatrixHarness)

		def run_void(*, row_overrides, user, roles, agent=False, manager_resign=True, reason="Wrong posting",
		             supervisor_user=None, supervisor_pin=None, db_err=None):
			row = _charge_row(**row_overrides)
			void_calls = []
			waivers = []
			prop = "Cedar Ridge Hotel"
			bd = "2031-05-10"

			frappe_mod = ModuleType("frappe")
			frappe_mod.ValidationError = _ValidationError
			frappe_mod.PermissionError = _PermissionError
			frappe_mod.QueryDeadlockError = _QueryDeadlockError
			frappe_mod.QueryTimeoutError = _QueryTimeoutError
			frappe_mod.TimestampMismatchError = _TimestampMismatchError
			frappe_mod._ = lambda s: s
			frappe_mod._dict = _AttrDict
			frappe_mod.session = SimpleNamespace(user=user)
			frappe_mod.flags = _AttrDict(kamra_agent_call=agent)
			frappe_mod.local = SimpleNamespace(response={}, message_log=[], form_dict={})
			frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn)
			frappe_mod.clear_messages = lambda: None
			frappe_mod.has_permission = lambda *a, **kw: True
			frappe_mod.get_meta = lambda dt_name: SimpleNamespace(has_field=lambda f: False)
			role_map = {
				"desk@cedarridge.test": ["Front Desk"],
				"finance@cedarridge.test": ["Finance"],
				"admin@cedarridge.test": ["Hotel Admin"],
				"agent@cedarridge.test": ["Kamra Agent"],
			}
			role_map[user] = list(roles)
			frappe_mod.get_roles = lambda u=None: list(role_map.get(u or frappe_mod.session.user, []))

			def _throw(msg, exc=None, title=None):
				raise (exc or _ValidationError)(msg)

			frappe_mod.throw = _throw

			def _get_value(dt_name, filters, fieldname=None, as_dict=False, for_update=False):
				if db_err is not None and dt_name == "Folio Charge":
					raise db_err
				if dt_name == "Folio" and filters == row.folio:
					if fieldname == "property":
						return prop
					if isinstance(fieldname, list):
						return _AttrDict(property=prop, reservation=row.reservation)
					return prop
				if dt_name == "Folio Charge":
					if isinstance(filters, dict) and filters.get("name") == row.name and filters.get("parent") == row.folio:
						return _AttrDict(row)
					if filters == row.name:
						return _AttrDict(row) if as_dict else row.get(fieldname)
				return None

			frappe_mod.db = SimpleNamespace(
				get_value=_get_value,
				sql=lambda *a, **kw: [],
				exists=lambda *a, **kw: False,
				db_type="sqlite",
			)
			frappe_mod.get_all = lambda *a, **kw: []

			frappe_utils = ModuleType("frappe.utils")
			frappe_utils.add_days = _add_days
			frappe_utils.cint = _cint
			frappe_utils.flt = _flt
			frappe_utils.get_datetime = lambda v: v
			frappe_utils.getdate = _parse_date
			frappe_utils.now_datetime = lambda: dt.datetime(2031, 5, 10, 12, 0)
			frappe_utils.nowdate = lambda: bd

			authz_mod = ModuleType("kamra.authz")
			authz_mod.PROFORMA_DELIVERY_ROLES = ("Front Desk",)
			authz_mod.proforma_capabilities = lambda: {}
			authz_mod.act_as = lambda u: None
			authz_mod.assert_property_access = lambda p: None
			authz_mod.require_it_admin = lambda fn: fn
			authz_mod.require_roles = lambda *r, **kw: (lambda fn: fn)
			authz_mod.scrub_pin_arguments = lambda fn: fn
			authz_mod.require_cashier_pin = lambda p, pin: None

			def _verify_sup(p, sup_u, sup_p, **kw):
				if sup_p != "4321":
					frappe_mod.throw("Invalid supervisor PIN.")
				return sup_u

			authz_mod.verify_supervisor = _verify_sup

			ownership_mod = ModuleType("kamra.ownership")
			ownership_mod.local_only = lambda fn: fn
			ownership_mod.require_local_fiscal = lambda fn: fn
			ownership_mod.require_local_tax = lambda fn: fn

			labels_mod = ModuleType("kamra.labels")
			labels_mod.meal_plan_label = lambda *a, **kw: ""
			labels_mod.room_type_label = lambda *a, **kw: ""

			branding_mod = ModuleType("kamra.branding")
			branding_mod.product_name = lambda: "Hotel"
			branding_mod.public_url = lambda *a, **kw: ""

			install_mod = ModuleType("kamra.install")
			install_mod.AGENT_EMAIL = "agent@cedarridge.test"

			bd_mod = ModuleType("kamra.business_date")
			bd_mod.get_business_date = lambda p: bd

			ledger_mod = ModuleType("kamra.ledger")
			ledger_mod.require_reason = lambda cat, code, text="", supervisor_pin=None, property=None: (
				code or text.strip() or frappe_mod.throw("A reason code or reason text is required.")
			)
			ledger_mod._currency_places = lambda p: 0
			ledger_mod._round_currency = lambda v, places=0: float(v)
			ledger_mod._format_currency_amount = lambda p, v: f"UGX {int(v):,}"

			folio_mod = ModuleType("kamra.folio")

			def _void_charge(fname, crow, rsn, **kw):
				void_calls.append((fname, crow, rsn, kw))
				return {"folio": fname, "reversal": "REV-1", "balance": 0.0}

			folio_mod.void_charge = _void_charge
			folio_mod.payment_savepoint = contextmanager(lambda: (yield))
			folio_mod._line_tax = lambda r, amt: Decimal(0)

			ap_mod = ModuleType("kamra.approval_policy")
			ap_mod.is_agent_origin = lambda: bool(agent or "Kamra Agent" in frappe_mod.get_roles())

			def _gate(p, control, legacy_required=True, amount_home=0):
				if ap_mod.is_agent_origin():
					return _AttrDict(control=control, required=True, waived=False, reason="agent_origin")
				if manager_resign:
					return _AttrDict(control=control, required=True, waived=False, reason="policy_on")
				return _AttrDict(control=control, required=False, waived=True, reason="policy_off")

			ap_mod.gate = _gate
			ap_mod.record_waiver = lambda g, **kw: waivers.append((g, kw)) or "WAIVER-V1"

			stubs = {
				"frappe": frappe_mod,
				"frappe.utils": frappe_utils,
				"kamra.authz": authz_mod,
				"kamra.ownership": ownership_mod,
				"kamra.labels": labels_mod,
				"kamra.branding": branding_mod,
				"kamra.install": install_mod,
				"kamra.business_date": bd_mod,
				"kamra.ledger": ledger_mod,
				"kamra.folio": folio_mod,
				"kamra.approval_policy": ap_mod,
			}
			with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.api")) as mods:
				api_mod = mods["kamra.api"]
				out = api_mod.void_folio_charge(
					row.folio,
					row.name,
					reason=reason,
					supervisor_pin=supervisor_pin,
					**({"supervisor_user": supervisor_user} if supervisor_user is not None else {}),
				)
				return out, void_calls, waivers, frappe_mod.local.response

		# 1. Audited night (stay_date < bd AND posting_date < bd) + Front Desk -> REFUSED KMR-STAY-002
		with self.assertRaises(_ValidationError) as ctx:
			run_void(
				row_overrides={"stay_date": "2031-05-09", "posting_date": "2031-05-09"},
				user="desk@cedarridge.test",
				roles=["Front Desk"],
			)
		self.assertIn("KMR-STAY-002", str(ctx.exception))

		# 2. Audited night + Kamra Agent -> REFUSED KMR-STAY-002 even with Finance supervisor PIN
		with self.assertRaises(_ValidationError) as ctx:
			run_void(
				row_overrides={"stay_date": "2031-05-09", "posting_date": "2031-05-09"},
				user="agent@cedarridge.test",
				roles=["Kamra Agent"],
				agent=True,
				supervisor_user="finance@cedarridge.test",
				supervisor_pin="4321",
			)
		self.assertIn("KMR-STAY-002", str(ctx.exception))

		# 3. Audited night + Finance with reason & supervisor PIN -> ALLOWED
		_out, calls, _, _ = run_void(
			row_overrides={"stay_date": "2031-05-09", "posting_date": "2031-05-09"},
			user="finance@cedarridge.test",
			roles=["Finance"],
			reason="Audited night correction",
			supervisor_user="finance@cedarridge.test",
			supervisor_pin="4321",
		)
		self.assertEqual(len(calls), 1)
		self.assertEqual(calls[0][3].get("approver"), "finance@cedarridge.test")
		self.assertTrue(calls[0][3].get("strict_log"))

		# 4. Audited night + Finance with manager_resign policy OFF -> ALLOWED + waiver logged
		_out, calls, waivers, _ = run_void(
			row_overrides={"stay_date": "2031-05-09", "posting_date": "2031-05-09"},
			user="finance@cedarridge.test",
			roles=["Finance"],
			manager_resign=False,
			reason="Policy waived audited void",
		)
		self.assertEqual(len(calls), 1)
		self.assertEqual(len(waivers), 1)

		# 5. Night posted TODAY (stay_date == bd, posting_date == bd) + Front Desk -> ALLOWED
		_out, calls, _, _ = run_void(
			row_overrides={"stay_date": "2031-05-10", "posting_date": "2031-05-10"},
			user="desk@cedarridge.test",
			roles=["Front Desk"],
		)
		self.assertEqual(len(calls), 1)

		# 6. Late-posted past night posted TODAY (stay_date < bd, posting_date == bd) + Front Desk -> ALLOWED (§9.2)
		_out, calls, _, _ = run_void(
			row_overrides={"stay_date": "2031-05-09", "posting_date": "2031-05-10"},
			user="desk@cedarridge.test",
			roles=["Front Desk"],
		)
		self.assertEqual(len(calls), 1)

		# 7. Advance-billed future night posted yesterday (stay_date >= bd, posting_date < bd) + Front Desk -> ALLOWED
		_out, calls, _, _ = run_void(
			row_overrides={"stay_date": "2031-05-11", "posting_date": "2031-05-08"},
			user="desk@cedarridge.test",
			roles=["Front Desk"],
		)
		self.assertEqual(len(calls), 1)

		# 8. Non-night charge posted yesterday (Laundry) + Front Desk -> ALLOWED
		_out, calls, _, _ = run_void(
			row_overrides={"charge_type": "Laundry", "stay_date": "2031-05-09", "posting_date": "2031-05-09", "auto_posted": 0},
			user="desk@cedarridge.test",
			roles=["Front Desk"],
		)
		self.assertEqual(len(calls), 1)

		# 9. MariaDB transaction-aborting errors (1020 / 1213 / 1205) must propagate, never be swallowed
		for code, msg in ((1020, "Record has changed since last read"), (1213, "Deadlock"), (1205, "Lock wait timeout")):
			with self.subTest(mariadb_error=code):
				with self.assertRaises(Exception) as ctx:
					run_void(
						row_overrides={"stay_date": "2031-05-09", "posting_date": "2031-05-09"},
						user="desk@cedarridge.test",
						roles=["Front Desk"],
						db_err=RuntimeError(code, msg),
					)
				self.assertEqual(ctx.exception.args[0], code)

	def test_can_read_folio_never_swallows_snapshot_conflicts(self):
		class _SimulatedOperationalError(Exception):
			pass

		cases = (
			("mariadb_1020", RuntimeError(1020, "Record has changed since last read")),
			("mariadb_1213", RuntimeError(1213, "Deadlock")),
			("mariadb_1205", RuntimeError(1205, "Lock wait timeout")),
			("query_timeout_nested_1205", _QueryTimeoutError(_SimulatedOperationalError(1205, "Lock wait timeout exceeded"))),
			("nested_wrapper_1205", RuntimeError(_SimulatedOperationalError(1205, "Lock wait timeout exceeded"))),
			("nested_wrapper_1213", RuntimeError(_SimulatedOperationalError(1213, "Deadlock found"))),
		)
		for label, err in cases:
			with self.subTest(conflict=label):
				_, stubs, _, _, _ = _make_ledger_env()

				def _boom(dt_name, ptype="read", doc=None, user=None, _err=err):
					raise _err

				stubs["frappe"].has_permission = _boom
				with _isolated_kamra_modules(stubs, ("kamra.stay_window",)) as mods:
					sw = mods["kamra.stay_window"]
					self.assertTrue(sw._is_db_conflict(err), f"_is_db_conflict missed {label}: {err!r}")
					with self.assertRaises(type(err)) as ctx:
						sw._can_read_folio("FOLIO-CR-001")
					self.assertIs(ctx.exception, err)


# ── Bench integration tests (Frappe + MariaDB CI) ────────────────────────────
try:
	import frappe as _bench_frappe

	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		ensure_user,
		guest_folio,
		make_property,
		make_reservation,
		make_room,
		make_room_type,
	)
except ImportError:
	_bench_frappe = None

if _bench_frappe is not None:
	PROP = "UT Cedar Ridge Controls Hotel"
	DESK = "ks3-desk@cedarridge.test"
	FINANCE = "ks3-finance@cedarridge.test"
	ADMIN_USER = "ks3-admin@cedarridge.test"
	AGENT = "ks3-agent@cedarridge.test"
	_MODULES = ("kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkout")

	class TestAdvanceBillControlsBench(AuditTestCase):
		properties = (PROP,)

		def setUp(self):
			super().setUp()
			from kamra.ledger import ensure_default_transaction_codes
			from kamra.settings import clear_cache, write_kv

			self.at(TODAY, *_MODULES)
			self._stack.enter_context(
				patch("kamra.kamra.doctype.reservation.reservation.today", return_value=TODAY)
			)
			ensure_default_transaction_codes()
			make_property(
				PROP,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				company="Cedar Ridge Hospitality Ltd",
				gst_mode="Fixed",
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=0,
				room_levy_percent=0,
				require_cashier_pin=0,
			)
			self.addCleanup(clear_cache, PROP)
			write_kv(PROP, "use_cashier_tills", 0)
			write_kv(PROP, "approval_pin_manager_resign", 1)
			clear_cache(PROP)
			self.rt = make_room_type(PROP, "STD", base_price=400000, adults_capacity=2)
			self.room = make_room(PROP, self.rt, "201")
			self.room2 = make_room(PROP, self.rt, "202")
			for user, role in (
				(DESK, "Front Desk"),
				(FINANCE, "Finance"),
				(ADMIN_USER, "Hotel Admin"),
				(AGENT, "Kamra Agent"),
			):
				ensure_user(user, [role])
				_bench_frappe.db.delete("Cashier PIN", {"name": user})
				_bench_frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": "4321"}).insert(ignore_permissions=True)

		def _as_user(self, user: str, fn, *args, **kwargs):
			prev = _bench_frappe.session.user
			_bench_frappe.set_user(user)  # nosemgrep: frappe-setuser -- test helper switching user context
			try:
				return fn(*args, **kwargs)
			finally:
				_bench_frappe.set_user(prev)  # nosemgrep: frappe-setuser -- test helper restoring user context

		def _set_business_date(self, day: str):
			_bench_frappe.db.set_value("Property", PROP, "business_date", day)
			_bench_frappe.clear_document_cache("Property", PROP)
			self.at(day, *_MODULES)
			self._stack.enter_context(
				patch("kamra.kamra.doctype.reservation.reservation.today", return_value=day)
			)

		# K3-01 + K3-04
		def test_k3_01_and_04_advance_bill_strict_log_and_idempotent_retry(self):
			from kamra import ledger

			res = make_reservation(PROP, self.rt, TODAY, d(3), status="Checked In", room=self.room)
			out = ledger.force_advance_bill(res.name, nights="entire")
			self.assertEqual(out["nights_posted"], [TODAY, d(1), d(2)])
			logs = _bench_frappe.get_all(
				"Agent Action Log",
				filters={"action_type": "force_advance_bill", "reference_name": res.name},
				fields=["name", "after_snapshot"],
			)
			self.assertEqual(len(logs), 1)
			snap = _bench_frappe.parse_json(logs[0].after_snapshot)
			self.assertEqual(snap["nights"], [TODAY, d(1), d(2)])
			self.assertEqual(snap["folio"], out["folio"])
			self.assertEqual(snap["amount"], out["amount"])

			# Retry posts nothing and creates no second log row
			retry = ledger.force_advance_bill(res.name, nights="entire")
			self.assertEqual(retry["nights_posted"], [])
			logs_after = _bench_frappe.get_all(
				"Agent Action Log",
				filters={"action_type": "force_advance_bill", "reference_name": res.name},
				pluck="name",
			)
			self.assertEqual(len(logs_after), 1)

		# K3-02 + P3-2
		def test_k3_02_advance_bill_log_failure_rolls_back(self):
			from kamra import ledger, savings

			res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room)
			real_insert = savings._insert

			def fail_adv(row):
				if row.get("action_type") == "force_advance_bill":
					raise RuntimeError("Simulated advance bill log failure")
				return real_insert(row)

			# Even when a PIN is present on form_dict, it must stay scrubbed while the
			# caller receives an accurate non-PIN operational error and full rollback.
			_bench_frappe.local.form_dict["pin"] = "4321"
			with patch("kamra.savings._insert", side_effect=fail_adv):
				with self.assertRaises(_bench_frappe.ValidationError) as ctx:
					ledger.force_advance_bill(res.name, nights="tonight", pin="4321")

			msg = str(ctx.exception)
			self.assertNotIn("KMR-PIN-500", msg)
			self.assertNotIn("PIN operation", msg)
			self.assertIn("audit log", msg.lower())
			self.assertIn("rolled back", msg.lower())
			self.assertNotIn("pin", _bench_frappe.local.form_dict)
			self.assertEqual(
				_bench_frappe.db.count("Folio Charge", {"reservation": res.name, "charge_type": "Room"}),
				0,
			)

		# K3-03
		def test_k3_03_preview_matches_posted_across_scopes_and_states(self):
			from kamra import folio as folio_mod
			from kamra import ledger

			# Pre-arrival
			pre = make_reservation(PROP, self.rt, d(2), d(5), status="Confirmed", room=self.room2)
			for scope in ("tonight", "2", "entire"):
				prev = ledger.advance_bill_preview(pre.name, nights=scope)
				self.assertEqual(prev["nights"], ledger._advance_bill_nights(pre, scope))
				self.assertFalse(guest_folio(pre.name), "Preview must not open a folio")

			# In-house with one night already posted
			stay = make_reservation(PROP, self.rt, TODAY, d(3), status="Checked In", room=self.room)
			folio_mod.post_room_night(stay, TODAY)
			p_tonight = ledger.advance_bill_preview(stay.name, nights="tonight")
			self.assertEqual(p_tonight["nights"], [])
			p_entire = ledger.advance_bill_preview(stay.name, nights="entire")
			self.assertEqual(p_entire["nights"], [d(1), d(2)])
			posted = ledger.force_advance_bill(stay.name, nights="entire")
			self.assertEqual(posted["nights_posted"], p_entire["nights"])
			self.assertEqual(posted["amount"], p_entire["estimated_amount"])

		# K3-05 + K3-06 + K3-07
		def test_k3_05_06_07_reverse_unused_nights_recovery(self):
			from kamra import ledger

			res = make_reservation(PROP, self.rt, d(-2), d(1), status="Checked In", room=self.room)
			ledger.force_advance_bill(res.name, nights="entire")
			# Simulate pre-K-S1 orphan via direct DB update (bypasses controller)
			_bench_frappe.db.set_value("Reservation", res.name, "check_out_date", TODAY)

			dry = self._as_user(DESK, ledger.reverse_unused_nights, res.name)
			self.assertTrue(dry["dry_run"])
			self.assertEqual(dry["nights"], [TODAY])
			done = self._as_user(
				DESK, ledger.reverse_unused_nights, res.name,
				confirm_reversal=dry["token"], reason="Fix orphan", dry_run=0,
			)
			self.assertTrue(done["reversed"])
			self.assertEqual(done["nights"], [TODAY])
			again = self._as_user(DESK, ledger.reverse_unused_nights, res.name, dry_run=0)
			self.assertFalse(again["reversed"])

			# K3-06: Checked Out stay with Open folio
			res2 = make_reservation(PROP, self.rt, d(-2), d(1), status="Checked In", room=self.room2)
			ledger.force_advance_bill(res2.name, nights="entire")
			_bench_frappe.db.set_value("Reservation", res2.name, {"check_out_date": TODAY, "status": "Checked Out"})
			dry2 = self._as_user(DESK, ledger.reverse_unused_nights, res2.name)
			self.assertEqual(dry2["nights"], [TODAY])
			done2 = self._as_user(
				DESK, ledger.reverse_unused_nights, res2.name,
				confirm_reversal=dry2["token"], reason="Checked out open folio cleanup", dry_run=0,
			)
			self.assertTrue(done2["reversed"])

			# K3-07 + P3-3: Closed folio refuses KMR-STAY-003 with accurate recovery wording (no "change the dates")
			res3 = make_reservation(PROP, self.rt, d(-2), d(1), status="Checked In", room=self.room2)
			ledger.force_advance_bill(res3.name, nights="entire")
			f3 = guest_folio(res3.name)
			_bench_frappe.db.set_value("Reservation", res3.name, {"check_out_date": TODAY, "status": "Checked Out"})
			_bench_frappe.db.set_value("Folio", f3, {"status": "Closed", "invoice_number": "INV-CR-CLOSED-01"})
			dry3 = self._as_user(FINANCE, ledger.reverse_unused_nights, res3.name)
			with self.assertRaises(_bench_frappe.ValidationError) as ctx3:
				self._as_user(
					FINANCE, ledger.reverse_unused_nights, res3.name,
					confirm_reversal=dry3["token"], reason="Try closed", dry_run=0,
				)
			msg3 = str(ctx3.exception)
			self.assertIn("KMR-STAY-003", msg3)
			self.assertNotIn("change the dates", msg3.lower())
			self.assertNotIn("new dates", msg3.lower())

		# K3-08
		def test_k3_08_void_folio_charge_audited_night_gate(self):
			from kamra import api
			from kamra import folio as folio_mod

			self._set_business_date(d(-1))
			res = make_reservation(PROP, self.rt, d(-1), d(2), status="Checked In", room=self.room)
			folio_mod.post_room_night(res, d(-1))
			folio_name = guest_folio(res.name)
			audited_row = _bench_frappe.db.get_value(
				"Folio Charge", {"parent": folio_name, "charge_type": "Room", "stay_date": d(-1)}, "name"
			)

			# Advance business date to TODAY -> yesterday's night is audited
			self._set_business_date(TODAY)
			folio_mod.post_room_night(res, TODAY)
			today_row = _bench_frappe.db.get_value(
				"Folio Charge", {"parent": folio_name, "charge_type": "Room", "stay_date": TODAY}, "name"
			)

			# Front Desk allowed on today's night
			self._as_user(DESK, api.void_folio_charge, folio_name, today_row, reason="Same-day correction")

			# Front Desk refused on audited night
			with self.assertRaisesRegex(_bench_frappe.ValidationError, "KMR-STAY-002"):
				self._as_user(DESK, api.void_folio_charge, folio_name, audited_row, reason="Desk void audited")

			# Finance allowed with reason + supervisor PIN
			self._as_user(
				FINANCE,
				api.void_folio_charge,
				folio_name,
				audited_row,
				reason="Finance audited correction",
				supervisor_user=FINANCE,
				supervisor_pin="4321",
			)

		# P3-2: Audited void strict-log failure must roll back cleanly without KMR-PIN-500
		def test_k3_08_audited_void_strict_log_failure_rolls_back_without_pin_500(self):
			from kamra import api, savings
			from kamra import folio as folio_mod

			self._set_business_date(d(-1))
			res = make_reservation(PROP, self.rt, d(-1), d(2), status="Checked In", room=self.room)
			folio_mod.post_room_night(res, d(-1))
			folio_name = guest_folio(res.name)
			audited_row = _bench_frappe.db.get_value(
				"Folio Charge", {"parent": folio_name, "charge_type": "Room", "stay_date": d(-1)}, "name"
			)
			self._set_business_date(TODAY)

			real_insert = savings._insert

			def fail_void_log(row):
				if row.get("action_type") == "void_charge":
					raise RuntimeError("Simulated audited void log failure")
				return real_insert(row)

			_bench_frappe.local.form_dict["supervisor_pin"] = "4321"
			with patch("kamra.savings._insert", side_effect=fail_void_log):
				with self.assertRaises(_bench_frappe.ValidationError) as ctx:
					self._as_user(
						FINANCE,
						api.void_folio_charge,
						folio_name,
						audited_row,
						reason="Finance audited void",
						supervisor_user=FINANCE,
						supervisor_pin="4321",
					)
			msg = str(ctx.exception)
			self.assertNotIn("KMR-PIN-500", msg)
			self.assertNotIn("PIN operation", msg)
			self.assertIn("audit log", msg.lower())
			self.assertIn("rolled back", msg.lower())
			self.assertNotIn("supervisor_pin", _bench_frappe.local.form_dict)
			self.assertEqual(
				_bench_frappe.db.count("Folio Charge", {"parent": folio_name, "reversal_of": audited_row}),
				0,
			)

		# P3-1: Real Frappe 16 QueryTimeoutError(pymysql.err.OperationalError(1205, ...))
		def test_p3_1_is_db_conflict_handles_real_frappe_query_timeout_error(self):
			import pymysql
			from kamra import api, stay_window

			err = _bench_frappe.QueryTimeoutError(
				pymysql.err.OperationalError(1205, "Lock wait timeout exceeded; try restarting transaction")
			)
			self.assertTrue(stay_window._is_db_conflict(err))
			self.assertTrue(api._is_snapshot_conflict(err))
			with patch.object(_bench_frappe, "has_permission", side_effect=err):
				with self.assertRaises(_bench_frappe.QueryTimeoutError):
					stay_window._can_read_folio("FOLIO-ANY")


if __name__ == "__main__":
	unittest.main()
