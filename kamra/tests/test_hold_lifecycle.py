# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Tests for K-HOLD (BUG-P0-01: Complete OPERA Held Reservation Lifecycle).

Covers H1-H14 from the remediation blueprint (§3.4), Property / settings
registration, booking_options hold limits, lock ordering (§1.1), MariaDB 11.8
snapshot-isolation safety (§1.2), white-label role labels, and the OD-3
backfill patch.

Runs both standalone (`python3 -m unittest kamra.tests.test_hold_lifecycle`)
and inside a live Frappe v16 bench (`bench run-tests --module kamra.tests.test_hold_lifecycle`).
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import json
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
KAMRA = ROOT / "kamra"

try:
	import frappe
	from frappe.utils import add_to_date, get_datetime, now_datetime

	from kamra.tests.audit_fixtures import (
		PROP_A,
		TODAY,
		AuditTestCase,
		d,
		ensure_user,
		make_property,
		make_reservation,
		make_room,
		make_room_type,
	)

	_HAS_FRAPPE = True
except ModuleNotFoundError:
	_HAS_FRAPPE = False


class _AttrDict(dict):
	def __getattr__(self, key):
		return self.get(key)

	def __setattr__(self, key, value):
		self[key] = value


class _ValidationError(Exception):
	pass


class _PermissionError(Exception):
	pass


class _DoesNotExistError(Exception):
	pass


class _DuplicateEntryError(Exception):
	pass


class _QueryDeadlockError(Exception):
	pass


class _TimestampMismatchError(Exception):
	pass


def _parse_date(value) -> dt.date:
	if isinstance(value, dt.datetime):
		return value.date()
	if isinstance(value, dt.date):
		return value
	return dt.date.fromisoformat(str(value)[:10])


def _parse_datetime(value) -> dt.datetime:
	if isinstance(value, dt.datetime):
		return value
	if isinstance(value, dt.date):
		return dt.datetime(value.year, value.month, value.day)
	raw = str(value).strip().replace("T", " ")
	if raw.endswith("Z"):
		raw = raw[:-1]
	if len(raw) == 10:
		raw += " 00:00:00"
	elif len(raw) == 16:
		raw += ":00"
	return dt.datetime.fromisoformat(raw)


def _add_days(value, days: int) -> str:
	return (_parse_date(value) + dt.timedelta(days=int(days))).isoformat()


def _add_to_date(value, *, days=0, hours=0, minutes=0, seconds=0, as_string=False):
	base = _parse_datetime(value)
	res = base + dt.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
	return res.strftime("%Y-%m-%d %H:%M:%S") if as_string else res


class _FakeDoc(_AttrDict):
	def __init__(self, data: dict, store: dict):
		super().__init__(data)
		object.__setattr__(self, "_store", store)
		self.flags = _AttrDict()

	def save(self, ignore_permissions=False):
		hooks = self._store.get("on_save")
		if hooks:
			hooks(self)
		doctype = self.get("doctype")
		if doctype == "Reservation" and self.get("name"):
			self._store["reservations"][self["name"]] = dict(self)
		elif doctype == "Guest Alert" and self.get("name"):
			for idx, alert in enumerate(self._store["alerts"]):
				if alert.get("name") == self["name"]:
					self._store["alerts"][idx] = dict(self)
					break
		return self

	def insert(self, ignore_permissions=False):
		doctype = self.get("doctype")
		if doctype == "Reservation":
			seq = self._store["seq"].get("RES", 0) + 1
			self._store["seq"]["RES"] = seq
			self["name"] = self.get("name") or f"RES-2026-{seq:05d}"
			self["nights"] = max(0, (_parse_date(self["check_out_date"]) - _parse_date(self["check_in_date"])).days)
			self["amount_after_tax"] = float(self.get("amount_after_tax") or 1000.0)
			self["discount_amount"] = float(self.get("discount_amount") or 0.0)
			self._store["reservations"][self["name"]] = dict(self)
		elif doctype == "Guest Alert":
			seq = self._store["seq"].get("ALT", 0) + 1
			self._store["seq"]["ALT"] = seq
			self["name"] = self.get("name") or f"ALT-{seq:05d}"
			self._store["alerts"].append(dict(self))
		elif doctype == "Group Booking":
			seq = self._store["seq"].get("GRP", 0) + 1
			self._store["seq"]["GRP"] = seq
			self["name"] = self.get("name") or f"GRP-{seq:05d}"
			self._store["groups"][self["name"]] = dict(self)
		return self

	def reload(self):
		if self.get("doctype") == "Reservation" and self.get("name") in self._store["reservations"]:
			self.update(self._store["reservations"][self["name"]])
		return self

	def as_dict(self):
		return {k: v for k, v in self.items() if k != "flags"}

	def has_permission(self, ptype="read"):
		return True

	def _composite_members(self):
		return []


def _build_siteless_env(*, now: dt.datetime, roles=("Front Desk",), white_label=False):
	"""Build an isolated in-memory Frappe stub executing real Kamra code."""
	clock = {"now": now}
	store = {
		"properties": {
			"PROP-1": {
				"name": "PROP-1",
				"property_name": "Harbour View",
				"hold_minutes": 120,
				"checkin_time": "14:00:00",
				"checkout_time": "11:00:00",
				"confirm_hold_on_advance": 1,
				"hold_release_fee_policy": "No fee",
				"free_cancel_days": 7,
				"cancellation_fee": "First Night",
				"no_show_charge": "First Night",
				"deposit_pct": 25,
				"security_deposit_amount": 500,
				"currency": "USD",
				"country": "United States",
				"business_date": now.date().isoformat(),
				"hourly_view_start": "06:00:00",
				"hourly_view_end": "23:00:00",
				"sell_message": "",
			}
		},
		"reservations": {},
		"security_deposits": {},
		"alerts": [],
		"action_logs": [],
		"error_logs": [],
		"groups": {},
		"locks": [],
		"commits": 0,
		"rollbacks": 0,
		"savepoints": [],
		"current_locking_reads": 0,
		"policy_fees_posted": [],
		"ensured_deposits": [],
		"seq": {},
		"rooms": [
			_AttrDict(
				name="RM-101",
				room_number="101",
				room_type="RT-STD",
				property="PROP-1",
				housekeeping_status="Inspected",
				occupancy_status="Vacant",
				floor="1",
			),
			_AttrDict(
				name="RM-102",
				room_number="102",
				room_type="RT-STD",
				property="PROP-1",
				housekeeping_status="Inspected",
				occupancy_status="Vacant",
				floor="1",
			),
		],
		"room_types": [
			_AttrDict(
				name="RT-STD",
				room_type_code="STD",
				room_type_name="Standard",
				base_price=200.0,
				adults_capacity=2,
				children_capacity=1,
				room_category="Private",
				max_extra_beds=0,
			)
		],
		"kv": {},
		"on_save": None,
		"on_before_lock_reservation": None,
	}

	frappe_mod = ModuleType("frappe")
	frappe_mod._ = lambda s: s
	frappe_mod._dict = _AttrDict
	frappe_mod.ValidationError = _ValidationError
	frappe_mod.PermissionError = _PermissionError
	frappe_mod.DoesNotExistError = _DoesNotExistError
	frappe_mod.DuplicateEntryError = _DuplicateEntryError
	frappe_mod.QueryDeadlockError = _QueryDeadlockError
	frappe_mod.TimestampMismatchError = _TimestampMismatchError
	frappe_mod.session = SimpleNamespace(user="desk@harbour.test")
	frappe_mod.flags = _AttrDict()
	frappe_mod.local = SimpleNamespace(response={}, message_log=[])
	frappe_mod.conf = {
		"kamra_white_label": "1" if white_label else "0",
		"kamra_product_name": "Maximus Hotel" if white_label else "Kamra",
		"kamra_assistant_name": "Eve" if white_label else "Kamra Agent",
	}
	frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn) if not a or not callable(a[0]) else a[0]
	frappe_mod.get_roles = lambda user=None: list(roles)
	frappe_mod.clear_messages = lambda: None
	frappe_mod.clear_cache = lambda *a, **kw: None
	frappe_mod.parse_json = lambda v: json.loads(v) if isinstance(v, str) else v
	frappe_mod.as_json = lambda v: json.dumps(v)

	def _throw(msg, exc=None, title=None):
		raise (exc or _ValidationError)(str(msg))

	frappe_mod.throw = _throw

	def _log_error(title="", message="", reference_doctype=None, reference_name=None, defer_insert=False):
		store["error_logs"].append({
			"title": title,
			"message": message,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"defer_insert": defer_insert,
		})

	frappe_mod.log_error = _log_error

	cache_store: dict = {}

	class _Cache:
		def hget(self, key, field):
			return cache_store.get((key, field))

		def hset(self, key, field, val):
			cache_store[(key, field)] = val

		def hdel(self, key, field):
			cache_store.pop((key, field), None)

		def delete_key(self, key):
			for k in [k for k in cache_store if k[0] == key]:
				cache_store.pop(k, None)

	frappe_mod.cache = lambda: _Cache()

	def _matches(row: dict, filters) -> bool:
		if not filters:
			return True
		for field, cond in filters.items():
			val = row.get(field)
			if isinstance(cond, tuple) and len(cond) == 2:
				op, target = cond
				op_l = str(op).lower()
				if op_l == "in":
					if val not in target:
						return False
				elif op_l == "not in":
					if val in target:
						return False
				elif op_l == "!=":
					if val == target:
						return False
				elif op_l == "<":
					if isinstance(target, (int, float)):
						if float(val or 0) >= float(target):
							return False
					elif val is None or _parse_datetime(val) >= _parse_datetime(target):
						return False
				elif op_l == "<=":
					if isinstance(target, (int, float)):
						if float(val or 0) > float(target):
							return False
					elif val is None or str(val)[:10] > str(target)[:10]:
						return False
				elif op_l == ">=":
					if isinstance(target, (int, float)):
						if float(val or 0) < float(target):
							return False
					elif val is None or str(val)[:10] < str(target)[:10]:
						return False
				elif op_l == ">":
					if isinstance(target, (int, float)):
						if float(val or 0) <= float(target):
							return False
					elif val is None or str(val) <= str(target):
						return False
				elif op_l == "is":
					if target == "set" and not val:
						return False
					if target == "not set" and val not in (None, ""):
						return False
			else:
				if val != cond:
					return False
		return True

	def _get_value(doctype, name_or_filters, fieldname=None, as_dict=False, for_update=False, order_by=None):
		if for_update:
			store["locks"].append((doctype, name_or_filters))
		if doctype == "Property":
			prop = store["properties"].get(name_or_filters)
			if not prop:
				return None
			if isinstance(fieldname, (list, tuple)):
				return _AttrDict({k: prop.get(k) for k in fieldname}) if as_dict else tuple(prop.get(k) for k in fieldname)
			return prop.get(fieldname)
		if doctype == "Reservation":
			if isinstance(name_or_filters, dict):
				row = next((r for r in store["reservations"].values() if _matches(r, name_or_filters)), None)
			else:
				row = store["reservations"].get(name_or_filters)
			if not row:
				return None
			if isinstance(fieldname, (list, tuple)):
				return _AttrDict({k: row.get(k) for k in fieldname}) if as_dict else tuple(row.get(k) for k in fieldname)
			return row.get(fieldname)
		if doctype == "Security Deposit":
			if isinstance(name_or_filters, dict):
				res_name = name_or_filters.get("reservation")
				sd = store["security_deposits"].get(res_name)
			else:
				sd = next((s for s in store["security_deposits"].values() if s.get("name") == name_or_filters), None)
			if not sd:
				return None
			if isinstance(fieldname, (list, tuple)):
				return _AttrDict({k: sd.get(k) for k in fieldname}) if as_dict else tuple(sd.get(k) for k in fieldname)
			return sd.get(fieldname)
		if doctype == "Room":
			rm = next((r for r in store["rooms"] if r.name == name_or_filters), None)
			if not rm:
				return None
			return rm.get(fieldname)
		if doctype == "Room Type":
			rt = next((r for r in store["room_types"] if r.name == name_or_filters), None)
			if not rt:
				return None
			return rt.get(fieldname)
		return None

	def _set_value(doctype, name, fieldname, val=None, update_modified=True):
		updates = fieldname if isinstance(fieldname, dict) else {fieldname: val}
		if doctype == "Reservation" and name in store["reservations"]:
			store["reservations"][name].update(updates)
		elif doctype == "Property" and name in store["properties"]:
			store["properties"][name].update(updates)

	def _exists(doctype, name_or_filters=None):
		if doctype == "DocType":
			return name_or_filters in {"Security Deposit", "Guest Alert", "Reservation", "Property"}
		if doctype == "Property":
			return name_or_filters in store["properties"]
		if doctype == "Guest":
			return True
		if doctype == "Room":
			return bool(store["rooms"])
		if doctype == "Guest Alert" and isinstance(name_or_filters, dict):
			return any(_matches(a, name_or_filters) for a in store["alerts"])
		return False

	def _get_doc(arg1, name=None, for_update=False):
		if isinstance(arg1, dict):
			return _FakeDoc(dict(arg1), store)
		if arg1 == "Reservation":
			if for_update:
				hook = store.get("on_before_lock_reservation")
				if hook:
					hook(name)
				store["locks"].append(("Reservation", name))
			row = store["reservations"].get(name)
			if not row:
				raise _DoesNotExistError(f"Reservation {name} not found")
			return _FakeDoc({"doctype": "Reservation", **row}, store)
		if arg1 == "Property":
			prop = store["properties"].get(name)
			if not prop:
				raise _DoesNotExistError(f"Property {name} not found")
			return _FakeDoc({"doctype": "Property", **prop}, store)
		if arg1 == "Guest Alert":
			alert = next((a for a in store["alerts"] if a.get("name") == name), None)
			if not alert:
				raise _DoesNotExistError(f"Guest Alert {name} not found")
			return _FakeDoc({"doctype": "Guest Alert", **alert}, store)
		raise _DoesNotExistError(f"{arg1} {name} not found")

	def _get_all(doctype, filters=None, fields=None, pluck=None, order_by=None, limit=None, limit_page_length=None, distinct=False):
		if doctype == "Reservation":
			rows = [dict(r) for r in store["reservations"].values() if _matches(r, filters)]
			if order_by == "name":
				rows.sort(key=lambda r: r.get("name") or "")
			elif order_by and "hold_expires_on" in order_by.lower():
				rows.sort(
					key=lambda r: (
						_parse_datetime(r["hold_expires_on"]) if r.get("hold_expires_on") else dt.datetime.max,
						r.get("name") or "",
					)
				)
		elif doctype == "Property":
			rows = [dict(p) for p in store["properties"].values() if _matches(p, filters)]
		elif doctype == "Guest Alert":
			rows = [dict(a) for a in store["alerts"] if _matches(a, filters)]
		elif doctype == "Security Deposit":
			rows = [dict(s) for s in store["security_deposits"].values() if _matches(s, filters)]
		elif doctype == "Room":
			rows = [dict(r) for r in store["rooms"] if _matches(r, filters)]
		elif doctype == "Room Type":
			rows = [dict(r) for r in store["room_types"] if _matches(r, filters)]
		elif doctype == "Property Setting":
			rows = [{"key": k, "value": v} for k, v in store["kv"].items()]
		else:
			rows = []
		if limit:
			rows = rows[:limit]
		elif limit_page_length:
			rows = rows[:limit_page_length]
		if pluck:
			return [r.get(pluck) for r in rows]
		if fields:
			return [_AttrDict({f: r.get(f) for f in fields}) for r in rows]
		return [_AttrDict(r) for r in rows]

	def _commit():
		store["commits"] += 1

	def _rollback(save_point=None):
		if save_point:
			store["savepoints"].append(("rollback", save_point))
		else:
			store["rollbacks"] += 1

	def _savepoint(name):
		store["savepoints"].append(("create", name))

	frappe_mod.db = SimpleNamespace(
		get_value=_get_value,
		get_values=lambda *a, **kw: [],
		set_value=_set_value,
		exists=_exists,
		has_column=lambda dt_name, col: True,
		commit=_commit,
		rollback=_rollback,
		savepoint=_savepoint,
		sql=lambda *a, **kw: [],
		count=lambda *a, **kw: 0,
	)
	frappe_mod.get_doc = _get_doc
	frappe_mod.get_cached_doc = _get_doc
	frappe_mod.get_cached_value = _get_value
	frappe_mod.get_all = _get_all
	frappe_mod.get_meta = lambda dt_name: SimpleNamespace(has_field=lambda f: False, get_field=lambda f: None)
	frappe_mod.delete_doc = lambda *a, **kw: None

	utils_mod = ModuleType("frappe.utils")
	utils_mod.now_datetime = lambda: clock["now"]
	utils_mod.nowdate = lambda: clock["now"].date().isoformat()
	utils_mod.today = lambda: clock["now"].date().isoformat()
	utils_mod.get_system_timezone = lambda: store.get("system_timezone", "UTC")
	utils_mod.getdate = _parse_date
	utils_mod.get_datetime = _parse_datetime
	utils_mod.add_days = _add_days
	utils_mod.add_to_date = _add_to_date
	utils_mod.date_diff = lambda a, b: (_parse_date(a) - _parse_date(b)).days
	utils_mod.cint = lambda v: int(v or 0)
	utils_mod.flt = lambda v: float(v or 0)
	frappe_mod.utils = utils_mod

	naming_mod = ModuleType("frappe.model.naming")

	def _make_autoname(pattern):
		seq = store["seq"].get("CXL", 0) + 1
		store["seq"]["CXL"] = seq
		return f"CXL-2026-{seq:05d}"

	naming_mod.make_autoname = _make_autoname

	model_mod = ModuleType("frappe.model")
	model_mod.naming = naming_mod

	# Stub heavy kamra submodules that depend on real Frappe Document subclasses
	res_doc_mod = ModuleType("kamra.kamra.doctype.reservation.reservation")

	def _lock_prop(prop):
		store["locks"].append(("Property", prop))

	res_doc_mod.lock_property_for_inventory = _lock_prop
	res_doc_mod.uses_member_rooms = lambda prop, rt: False
	res_doc_mod.InventoryRefused = _ValidationError

	folio_mod = ModuleType("kamra.folio")

	@contextmanager
	def _current_locking_read():
		store["current_locking_reads"] += 1
		yield

	folio_mod.current_locking_read = _current_locking_read
	folio_mod.COMPANY_BILLING_DEFAULTS = {"Room only": [], "Room and F&B": []}

	@contextmanager
	def _payment_savepoint():
		yield

	folio_mod.payment_savepoint = _payment_savepoint
	folio_mod.policy_fee = lambda res, basis: 200.0 if basis != "None" else 0.0
	folio_mod.percent_fee = lambda res, pct: round(float(res.get("amount_after_tax") or 1000.0) * pct / 100.0, 2)

	def _post_policy_fee(res, basis, desc, pct=None):
		fee = 200.0 if pct is None else round(float(res.get("amount_after_tax") or 1000.0) * pct / 100.0, 2)
		store["policy_fees_posted"].append((res.name, basis, fee))
		return fee

	folio_mod.post_policy_fee = _post_policy_fee
	folio_mod.room_assignment_start = lambda doc, room: str(doc.check_in_date)

	deposit_mod = ModuleType("kamra.deposit")

	def _ensure_deposit(res, amount=0):
		res_name = res if isinstance(res, str) else res.name
		store["ensured_deposits"].append(res_name)
		if res_name not in store["security_deposits"]:
			store["security_deposits"][res_name] = {
				"name": f"SD-{res_name}",
				"reservation": res_name,
				"status": "Required",
				"required_amount": 500.0,
				"collected_amount": 0.0,
				"balance": 0.0,
			}
		return store["security_deposits"][res_name]["name"]

	def _dep_state(res):
		res_name = res if isinstance(res, str) else res.name
		sd = store["security_deposits"].get(res_name)
		return {
			"name": sd["name"] if sd else None,
			"status": sd["status"] if sd else "Required",
			"required": sd["required_amount"] if sd else 500.0,
			"collected": sd["collected_amount"] if sd else 0.0,
			"balance": sd["balance"] if sd else 0.0,
		}

	deposit_mod.ensure_deposit_for_reservation = _ensure_deposit
	deposit_mod.deposit_state = _dep_state

	savings_mod = ModuleType("kamra.savings")

	def _log_action(action_type, reference_doctype=None, reference_name=None, property=None, **kw):
		store["action_logs"].append({
			"action_type": action_type,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"property": property,
			**kw,
		})
		return f"AAL-{len(store['action_logs'])}"

	savings_mod.log_action = _log_action

	crs_mod = ModuleType("kamra.crs")
	crs_mod.assert_property_access = lambda prop: None

	authz_mod = ModuleType("kamra.authz")
	authz_mod.ADMIN = ("Hotel Admin", "System Manager", "Administrator")
	authz_mod.PROFORMA_DELIVERY_ROLES = ("Front Desk",)
	authz_mod.proforma_capabilities = lambda *a, **kw: {}
	authz_mod.act_as = lambda *a, **kw: nullcontext()
	authz_mod.assert_property_access = lambda prop: None
	authz_mod.require_it_admin = lambda fn: fn
	authz_mod.scrub_pin_arguments = lambda fn: fn
	authz_mod.supervisors_for = lambda *a, **kw: []

	def _require_roles(*req_roles, scope=None, reject_blank_property=False):
		allowed = set(req_roles) | set(authz_mod.ADMIN)

		def deco(fn):
			def wrapped(*args, **kwargs):
				from kamra.branding import role_label

				if not (allowed & set(frappe_mod.get_roles())):
					frappe_mod.throw(
						f"Not permitted - needs one of: {', '.join(role_label(r) for r in sorted(req_roles))}.",
						frappe_mod.PermissionError,
					)
				return fn(*args, **kwargs)

			wrapped._kamra_roles = allowed
			wrapped.__name__ = fn.__name__
			return wrapped

		return deco

	authz_mod.require_roles = _require_roles

	ownership_mod = ModuleType("kamra.ownership")
	ownership_mod.local_only = lambda *a, **kw: (lambda fn: fn)
	ownership_mod.require_local_fiscal = lambda *a, **kw: None
	ownership_mod.require_local_tax = lambda *a, **kw: None

	labels_mod = ModuleType("kamra.labels")
	labels_mod.meal_plan_label = lambda *a, **kw: ""
	labels_mod.room_type_label = lambda *a, **kw: ""

	install_mod = ModuleType("kamra.install")
	install_mod.AGENT_EMAIL = "agent@test.local"

	approval_mod = ModuleType("kamra.approval_policy")
	approval_mod.GATES = {}

	loc_mod = ModuleType("kamra.localization")
	loc_mod.money_text = lambda prop, amt: f"USD {float(amt):,.2f}"
	loc_mod.resolve_country = lambda prop, d=None: "United States"
	loc_mod.setting_default = lambda prop, key: None

	masters_mod = ModuleType("kamra.masters")
	masters_mod.CANCELLATION = "Cancellation Reason"
	masters_mod.OTHER_REASON = "Other"
	masters_mod.enabled_codes = lambda kind: {"Guest request", "Other", "No show"}

	pricing_mod = ModuleType("kamra.pricing")
	pricing_mod.billing_room_type = lambda res: res.get("room_type")
	pricing_mod.nightly_billing_room_types = lambda res: {}
	pricing_mod.stay_season_rules = lambda *a, **kw: {"non_refundable": False, "season": None}
	pricing_mod.property_currency = lambda prop: "USD"
	pricing_mod.effective_rate_currency = lambda prop, **kw: "USD"
	pricing_mod.contract_rate = lambda *a, **kw: None
	pricing_mod.normalize_discounts = lambda *a, **kw: None
	pricing_mod.resolve_booking_rate_plan = lambda prop, rt, ci, co, **kw: kw.get("rate_plan")
	pricing_mod.resolve_group_rate_plan = lambda prop, **kw: kw.get("rate_plan")
	pricing_mod.booking_advance_amount = lambda total, pct, cur: round(float(total or 0) * float(pct or 0) / 100.0, 2)
	pricing_mod._minor_unit = lambda cur: 2
	pricing_mod.forecast_sold_rooms = lambda *a, **kw: 0
	pricing_mod.forecast_occupancy = lambda *a, **kw: 0.0
	pricing_mod.demand_tier = lambda *a, **kw: {"premium_pct": 0, "min_rate": 0}
	pricing_mod.negotiated_rate_plan = lambda *a, **kw: None
	pricing_mod.travel_agent_rate_plan = lambda *a, **kw: None
	pricing_mod.house_position = lambda *a, **kw: []

	day_use_mod = ModuleType("kamra.day_use")
	day_use_mod.format_hhmm = lambda v: str(v)[:5] if v else ""

	stay_window_mod = ModuleType("kamra.stay_window")
	stay_window_mod.is_pure_extension = lambda *a, **kw: True
	stay_window_mod.plan = lambda *a, **kw: None

	from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

	no_show_mod = ModuleType("kamra.no_show")

	def _prop_tz(prop):
		tz_name = ((store["properties"].get(prop) or {}).get("timezone") or "").strip()
		if not tz_name:
			return None
		try:
			return ZoneInfo(tz_name)
		except (ZoneInfoNotFoundError, ValueError):
			return None

	def _prop_now(prop):
		zone = _prop_tz(prop)
		if zone is None:
			return clock["now"]
		sys_zone = ZoneInfo(store.get("system_timezone", "UTC"))
		return clock["now"].replace(tzinfo=sys_zone).astimezone(zone).replace(tzinfo=None)

	no_show_mod.property_timezone = _prop_tz
	no_show_mod.property_now = _prop_now

	channel_mod = ModuleType("kamra.channel_manager")
	channel_mod.OTA_CHANNELS = []
	channel_mod.channel_commission_pcts = lambda: {}
	channel_mod.canonical_channel = lambda v: v or None
	channel_mod.lock_channel_rates = lambda *a, **kw: None
	channel_mod.set_ota_commission = lambda *a, **kw: None

	rates_mod = ModuleType("kamra.rates")
	rates_mod.all_active_plans_use_tariffs = lambda prop, plans: False
	rates_mod.booking_default_plan = lambda prop, plans, **kw: None
	rates_mod.picker_currency = lambda plan: "USD"

	rpe_mod = ModuleType("kamra.rate_plan_eligibility")
	rpe_mod.plan_sells_stay = lambda p, length: True

	fixed_rate_mod = ModuleType("kamra.fixed_rate")
	fixed_rate_mod.booking_options_for_rates = lambda prop: {}
	fixed_rate_mod.group_room_inputs = lambda rooms: rooms if isinstance(rooms, list) else json.loads(rooms)

	siu_avail_mod = ModuleType("kamra.siu.availability")
	siu_avail_mod.has_active_sius = lambda prop, rt: False
	siu_mod = ModuleType("kamra.siu")
	siu_mod.availability = siu_avail_mod

	booking_refs_mod = ModuleType("kamra.booking_refs")
	booking_refs_mod.resolve_room_type = lambda prop, rt: rt
	booking_refs_mod.resolve_meal_plan = lambda prop, mp: mp
	booking_refs_mod.resolve_rate_plan = lambda prop, rp: rp

	group_blocks_mod = ModuleType("kamra.group_blocks")
	group_blocks_mod.group_rate = lambda gb, rt: 0

	group_discounts_mod = ModuleType("kamra.group_discounts")
	group_discounts_mod.room_discounts = lambda lines, **kw: [{} for _ in lines]
	group_discounts_mod.approve_discounts = lambda *a, **kw: None

	credit_mod = ModuleType("kamra.credit")
	credit_mod.credit_applies = lambda company: False
	credit_mod.credit_policy = lambda prop: "off"

	phone_mod = ModuleType("kamra.phone")
	phone_mod.matching = lambda phone, prop: phone

	room_stats_mod = ModuleType("kamra.room_statistics")
	room_stats_mod.forecast_nights = lambda prop, start, days, *, rules=None: [
		{
			"date": str(utils_mod.add_days(start, i)),
			"sold": 0,
			"sellable": len(
				[
					r
					for r in (
						store.get("rooms", {}).values()
						if isinstance(store.get("rooms"), dict)
						else (store.get("rooms") or [])
					)
					if r.get("property") == prop
				]
			),
			"occupancy_pct": 0.0,
			"day_use_rooms": 0,
		}
		for i in range(int(days or 0))
	]

	# Contextlib helper needed by authz stub
	from contextlib import nullcontext

	modules = {
		"frappe": frappe_mod,
		"frappe.utils": utils_mod,
		"frappe.model": model_mod,
		"frappe.model.naming": naming_mod,
		"kamra.kamra.doctype.reservation.reservation": res_doc_mod,
		"kamra.folio": folio_mod,
		"kamra.deposit": deposit_mod,
		"kamra.savings": savings_mod,
		"kamra.crs": crs_mod,
		"kamra.authz": authz_mod,
		"kamra.ownership": ownership_mod,
		"kamra.labels": labels_mod,
		"kamra.install": install_mod,
		"kamra.approval_policy": approval_mod,
		"kamra.localization": loc_mod,
		"kamra.masters": masters_mod,
		"kamra.pricing": pricing_mod,
		"kamra.day_use": day_use_mod,
		"kamra.stay_window": stay_window_mod,
		"kamra.no_show": no_show_mod,
		"kamra.channel_manager": channel_mod,
		"kamra.rates": rates_mod,
		"kamra.rate_plan_eligibility": rpe_mod,
		"kamra.fixed_rate": fixed_rate_mod,
		"kamra.siu": siu_mod,
		"kamra.siu.availability": siu_avail_mod,
		"kamra.booking_refs": booking_refs_mod,
		"kamra.group_blocks": group_blocks_mod,
		"kamra.group_discounts": group_discounts_mod,
		"kamra.credit": credit_mod,
		"kamra.phone": phone_mod,
		"kamra.room_statistics": room_stats_mod,
	}
	return frappe_mod, store, clock, modules


if not _HAS_FRAPPE:

	class TestHoldLifecycleSiteless(unittest.TestCase):
		"""Siteless tests executing real Kamra modules for K-HOLD (H1-H14 + settings + patch)."""

		def tearDown(self):
			import kamra as _kamra_pkg

			for sub in (
				"api", "reservation_state", "folio", "deposit", "savings", "crs",
				"authz", "ownership", "labels", "install", "approval_policy",
				"localization", "masters", "pricing", "day_use", "checkin",
				"fixed_rate", "rate_calendar",
			):
				if f"kamra.{sub}" not in sys.modules and hasattr(_kamra_pkg, sub):
					delattr(_kamra_pkg, sub)

		FROZEN = dt.datetime(2026, 12, 10, 10, 0, 0)

		def _load(self, *, now=None, roles=("Front Desk",), white_label=False):
			frappe_mod, store, clock, modules = _build_siteless_env(
				now=now or self.FROZEN,
				roles=roles,
				white_label=white_label,
			)
			for mod_name in (
				"kamra.branding",
				"kamra.reservation_state",
				"kamra.settings",
				"kamra.api",
				"kamra.patches.v48.backfill_held_reservation_expiry",
			):
				sys.modules.pop(mod_name, None)
			return frappe_mod, store, clock, modules

		def _seed_res(self, store, name="RES-HOLD-1", **overrides):
			row = {
				"name": name,
				"property": "PROP-1",
				"guest": "GUEST-1",
				"guest_name": "Ada Lovelace",
				"room_type": "RT-STD",
				"room": "RM-101",
				"status": "Held",
				"check_in_date": "2026-12-15",
				"check_out_date": "2026-12-17",
				"is_day_use": 0,
				"adults": 2,
				"children": 0,
				"amount_after_tax": 1000.0,
				"advance_paid": 0.0,
				"hold_expires_on": dt.datetime(2026, 12, 10, 12, 0, 0),
			}
			row.update(overrides)
			store["reservations"][name] = row
			return row

		def test_property_schema_and_settings_register_hold_controls(self):
			"""Property DocType and settings.py expose confirm_hold_on_advance & hold_release_fee_policy."""
			schema = json.loads((KAMRA / "kamra/doctype/property/property.json").read_text())
			fields = {f["fieldname"]: f for f in schema["fields"]}
			self.assertIn("confirm_hold_on_advance", fields)
			self.assertEqual(fields["confirm_hold_on_advance"]["fieldtype"], "Check")
			self.assertEqual(str(fields["confirm_hold_on_advance"].get("default")), "1")
			self.assertIn("hold_release_fee_policy", fields)
			self.assertEqual(fields["hold_release_fee_policy"]["fieldtype"], "Select")
			self.assertEqual(
				fields["hold_release_fee_policy"]["options"],
				"No fee\nApply cancellation policy",
			)
			self.assertEqual(fields["hold_release_fee_policy"].get("default"), "No fee")

			_, _, _, modules = self._load()
			with patch.dict(sys.modules, modules):
				settings = importlib.import_module("kamra.settings")
				self.assertIn("confirm_hold_on_advance", settings.SETTINGS)
				self.assertIn("hold_release_fee_policy", settings.SETTINGS)
				mod_c, spec_c = settings.SETTINGS["confirm_hold_on_advance"]
				self.assertEqual(mod_c.id, "front-desk")
				self.assertEqual(spec_c.store, "property")
				self.assertEqual(spec_c.default, 1)
				mod_p, spec_p = settings.SETTINGS["hold_release_fee_policy"]
				self.assertEqual(mod_p.id, "front-desk")
				self.assertEqual(spec_p.store, "property")
				self.assertEqual(spec_p.default, "No fee")
				self.assertEqual(spec_p.options, ("No fee", "Apply cancellation policy"))

		def test_h1_desk_create_booking_held_defaults_expiry_from_hold_minutes(self):
			"""H1: Desk create_booking Held with no expiry sets hold_expires_on = now + hold_minutes."""
			_, store, _, modules = self._load()
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				with (
					patch.object(api, "_resolve_row_guest", return_value=("GUEST-1", False)),
					patch.object(api, "_blacklist_gate"),
					patch.object(api, "_check_night_prices", return_value=None),
					patch.object(api, "_stay_slot", return_value=(None, None)),
					patch.object(api, "_refuse_taken_ota_ref"),
					patch.object(api, "_sellable_room_types", return_value={"RT-STD"}),
					patch.object(api, "available_rooms", return_value=[{"name": "RM-101"}]),
					patch.object(api, "_phone_for", return_value=None),
					patch.object(api, "_discount_sign_off"),
					patch.object(api, "_comp_sign_off"),
					patch.object(api, "_restriction_sign_off"),
					patch.object(api, "agent_channel", return_value=None),
				):
					out = api.create_booking(
						property="PROP-1",
						room_type="RT-STD",
						check_in_date="2026-12-15",
						check_out_date="2026-12-17",
						guest_name="Ada Lovelace",
						status="Held",
					)
				saved = store["reservations"][out["reservation"]]
				self.assertEqual(saved["status"], "Held")
				self.assertIsNotNone(saved["hold_expires_on"], "Desk Held booking must default hold_expires_on")
				self.assertEqual(
					_parse_datetime(saved["hold_expires_on"]),
					self.FROZEN + dt.timedelta(minutes=120),
				)

		def test_h2_desk_hold_expiry_bounds_and_codes(self):
			"""H2: Past expiry or after arrival raises KMR-HOLD-001; over 7-day max raises KMR-HOLD-005."""
			_, store, _, modules = self._load()
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				# Default = now + 120 min
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", None, check_in_date="2026-12-15"),
					self.FROZEN + dt.timedelta(minutes=120),
				)
				# Past / below 5-minute floor -> KMR-HOLD-001
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					rs.desk_hold_expiry("PROP-1", "2026-12-10 09:50:00", check_in_date="2026-12-15")
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					rs.desk_hold_expiry("PROP-1", "2026-12-10 10:03:00", check_in_date="2026-12-15")
				# After arrival (check_in 2026-12-12 14:00) -> KMR-HOLD-001
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					rs.desk_hold_expiry("PROP-1", "2026-12-12 15:00:00", check_in_date="2026-12-12")
				# Beyond 10080-minute (168h) property max when arrival is further out -> KMR-HOLD-005
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-005.*168"):
					rs.desk_hold_expiry("PROP-1", "2026-12-20 12:00:00", check_in_date="2026-12-25")
				# Same-day late hold (arrival_dt < now + 5m): cap is 23:59 of check_in_date
				store["properties"]["PROP-1"]["checkin_time"] = "09:00:00"
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", "2026-12-10 11:30:00", check_in_date="2026-12-10"),
					dt.datetime(2026, 12, 10, 11, 30, 0),
				)
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", "2026-12-10 23:59:00", check_in_date="2026-12-10"),
					dt.datetime(2026, 12, 10, 23, 59, 0),
				)
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					rs.desk_hold_expiry("PROP-1", "2026-12-11 00:30:00", check_in_date="2026-12-10")

		def test_h3_expire_holds_cancels_expired_commits_per_hold_and_keeps_live(self):
			"""H3: expire_holds cancels expired holds using per-hold commit + locking read, leaves live holds untouched."""
			_, store, _, modules = self._load()
			self._seed_res(store, "RES-EXP-1", hold_expires_on=self.FROZEN - dt.timedelta(minutes=5))
			self._seed_res(store, "RES-LIVE-1", hold_expires_on=self.FROZEN + dt.timedelta(minutes=30))
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 1)
				self.assertEqual(store["reservations"]["RES-EXP-1"]["status"], "Cancelled")
				self.assertIsNone(store["reservations"]["RES-EXP-1"]["hold_expires_on"])
				self.assertEqual(store["reservations"]["RES-LIVE-1"]["status"], "Held")
				self.assertGreaterEqual(store["current_locking_reads"], 1)
				self.assertIn(("Reservation", "RES-EXP-1"), store["locks"])
				# Transaction per row (commit per hold, NOT savepoint per row per §1.2)
				self.assertEqual(store["commits"], 1)
				self.assertEqual(store["savepoints"], [])

		def test_h4_expire_holds_skips_when_confirmed_concurrently_before_lock(self):
			"""H4: Candidate confirmed by another transaction before FOR UPDATE lock is NOT cancelled."""
			_, store, _, modules = self._load()
			self._seed_res(store, "RES-RACE-1", hold_expires_on=self.FROZEN - dt.timedelta(minutes=5))

			def _concurrent_confirm(res_name):
				if res_name == "RES-RACE-1":
					store["reservations"][res_name]["status"] = "Confirmed"
					store["reservations"][res_name]["hold_expires_on"] = None

			store["on_before_lock_reservation"] = _concurrent_confirm
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 0)
				self.assertEqual(store["reservations"]["RES-RACE-1"]["status"], "Confirmed")

		def test_h5_expire_holds_skips_money_held_and_records_kmr_hold_006(self):
			"""H5: Expired hold with advance_paid > 0 or collected SD is never auto-cancelled; logs KMR-HOLD-006."""
			_, store, _, modules = self._load()
			self._seed_res(
				store,
				"RES-ADV-1",
				advance_paid=250.0,
				hold_expires_on=self.FROZEN - dt.timedelta(minutes=10),
			)
			self._seed_res(
				store,
				"RES-SD-1",
				advance_paid=0.0,
				hold_expires_on=self.FROZEN - dt.timedelta(minutes=10),
			)
			store["security_deposits"]["RES-SD-1"] = {
				"name": "SD-1",
				"reservation": "RES-SD-1",
				"collected_amount": 500.0,
				"balance": 500.0,
			}
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 0)
				self.assertEqual(store["reservations"]["RES-ADV-1"]["status"], "Held")
				self.assertEqual(store["reservations"]["RES-SD-1"]["status"], "Held")
				codes = {a.get("alert_code") for a in store["alerts"]}
				self.assertIn("KMR-HOLD-006", codes)
				alerted_res = {a.get("reservation") for a in store["alerts"] if a.get("alert_code") == "KMR-HOLD-006"}
				self.assertEqual(alerted_res, {"RES-ADV-1", "RES-SD-1"})

		def test_h6_and_h7_confirm_pending_reservation_lock_order_expiry_and_deposit_state(self):
			"""H6 & H7: Expired hold refuses with KMR-HOLD-002; non-held refuses with KMR-HOLD-004; valid confirms with lock order + deposit_state."""
			_, store, _, modules = self._load()
			self._seed_res(store, "RES-EXP", hold_expires_on=self.FROZEN - dt.timedelta(minutes=1))
			self._seed_res(store, "RES-CONF", status="Confirmed", hold_expires_on=None)
			self._seed_res(store, "RES-OK", hold_expires_on=self.FROZEN + dt.timedelta(minutes=60))
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				# H6: expired hold
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-002"):
					api.confirm_pending_reservation("RES-EXP")
				self.assertEqual(store["reservations"]["RES-EXP"]["status"], "Held")

				# Non-held status -> KMR-HOLD-004
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-004"):
					api.confirm_pending_reservation("RES-CONF")

				# H7: valid hold confirms without payment, clears expiry, ensures SD, returns deposit_state
				store["locks"].clear()
				out = api.confirm_pending_reservation("RES-OK")
				self.assertEqual(out["status"], "Confirmed")
				self.assertEqual(store["reservations"]["RES-OK"]["status"], "Confirmed")
				self.assertIsNone(store["reservations"]["RES-OK"]["hold_expires_on"])
				self.assertIn("RES-OK", store["ensured_deposits"])
				self.assertIn("deposit_state", out)
				self.assertEqual(out["deposit_state"]["status"], "Required")
				# §1.1 lock order: Property lock strictly before Reservation FOR UPDATE
				self.assertEqual(
					store["locks"][:2],
					[("Property", "PROP-1"), ("Reservation", "RES-OK")],
				)

		def test_h8_and_h9_cancel_reservation_on_held_fee_policy_and_money_guard(self):
			"""H8 & H9: Held release charges 0 by default (policy fee if configured); refuses money-held with KMR-HOLD-003."""
			_, store, _, modules = self._load()
			self._seed_res(
				store,
				"RES-FREE",
				check_in_date="2026-12-11",  # inside 7-day cancel window
				check_out_date="2026-12-13",
			)
			self._seed_res(
				store,
				"RES-PAID",
				advance_paid=150.0,
				check_in_date="2026-12-11",
				check_out_date="2026-12-13",
			)
			self._seed_res(
				store,
				"RES-POLICY",
				check_in_date="2026-12-11",
				check_out_date="2026-12-13",
			)
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				# H8: No fee by default even inside cancellation window
				store["locks"].clear()
				res_free = api.cancel_reservation("RES-FREE", reason="Guest request")
				self.assertEqual(res_free["fee"], 0.0)
				self.assertTrue(res_free["cancellation_number"].startswith("CXL-"))
				self.assertEqual(store["reservations"]["RES-FREE"]["status"], "Cancelled")
				self.assertIsNone(store["reservations"]["RES-FREE"]["hold_expires_on"])
				self.assertEqual(store["policy_fees_posted"], [])
				self.assertEqual(
					store["locks"][:2],
					[("Property", "PROP-1"), ("Reservation", "RES-FREE")],
				)

				# H9: Held with advance paid -> KMR-HOLD-003
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-003"):
					api.cancel_reservation("RES-PAID", reason="Guest request")
				self.assertEqual(store["reservations"]["RES-PAID"]["status"], "Held")

				# Configured "Apply cancellation policy" posts cancellation fee
				store["properties"]["PROP-1"]["hold_release_fee_policy"] = "Apply cancellation policy"
				res_pol = api.cancel_reservation("RES-POLICY", reason="Guest request")
				self.assertGreater(res_pol["fee"], 0.0)
				self.assertEqual(len(store["policy_fees_posted"]), 1)

		def test_h10_amend_and_move_allow_held_and_pending_payment(self):
			"""H10: _amend_dates and _move_reservation admit Held and Pending Payment stays."""
			_, store, _, modules = self._load()
			self._seed_res(store, "RES-AMEND", status="Held")
			self._seed_res(store, "RES-MOVE", status="Pending Payment")
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				doc = _FakeDoc({"doctype": "Reservation", **store["reservations"]["RES-AMEND"]}, store)
				_ext_stub = {"added_dates": [], "added_nights": [], "extension_rate_policy": None, "desk_agreed": None}
				with (
					patch.object(
						api,
						"_reprice_preview",
						return_value={"needs_confirmation": False, "difference": 0, "current_amount": 1000, "new_amount": 1000},
					),
					patch.object(api, "_prepare_stay_extension", return_value=_ext_stub),
				):
					out = api._amend_dates(doc, "2026-12-16", "2026-12-18", confirm_price=1)
				self.assertTrue(out["ok"])

				# Overlap guard on save still rejects conflicts
				def _raise_overlap(saved_doc):
					raise _ValidationError("Room RM-101 is already booked for these dates.")

				store["on_save"] = _raise_overlap
				with (
					patch.object(
						api,
						"_reprice_preview",
						return_value={"needs_confirmation": False, "difference": 0, "current_amount": 1000, "new_amount": 1000},
					),
					patch.object(api, "_prepare_stay_extension", return_value=_ext_stub),
					self.assertRaisesRegex(_ValidationError, "already booked"),
				):
					api._amend_dates(doc, "2026-12-17", "2026-12-19", confirm_price=1)
				store["on_save"] = None

				# _move_reservation allows Pending Payment (same-room no-op proves status gate passed)
				target = _AttrDict(name="RM-101", room_type="RT-STD")
				with patch.object(api, "_room_move_target", return_value=target):
					mv = api._move_reservation("RES-MOVE", "RM-101", "", 0, "destination", None, None, None, None)
				self.assertTrue(mv["ok"])

		def test_h11_extend_hold_updates_within_cap_and_enforces_codes_and_white_label_role(self):
			"""H11: extend_hold validates cap (KMR-HOLD-001/005), expired (002), status (004), lock order, white-label role."""
			_, store, _, modules = self._load()
			self._seed_res(store, "RES-EXT", check_in_date="2026-12-25", check_out_date="2026-12-27")
			self._seed_res(store, "RES-SHORT", check_in_date="2026-12-12", check_out_date="2026-12-14")
			self._seed_res(store, "RES-EXP", hold_expires_on=self.FROZEN - dt.timedelta(minutes=5))
			self._seed_res(store, "RES-CONF", status="Confirmed", hold_expires_on=None)
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				store["locks"].clear()
				out = api.extend_hold("RES-EXT", "2026-12-11 18:00:00")
				self.assertEqual(out["reservation"], "RES-EXT")
				self.assertEqual(_parse_datetime(out["hold_expires_on"]), dt.datetime(2026, 12, 11, 18, 0, 0))
				self.assertEqual(
					store["locks"][:2],
					[("Property", "PROP-1"), ("Reservation", "RES-EXT")],
				)
				self.assertTrue(any(log["action_type"] == "extend_hold" for log in store["action_logs"]))

				# Beyond arrival -> KMR-HOLD-001
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					api.extend_hold("RES-SHORT", "2026-12-12 18:00:00")
				# Beyond property 168h max -> KMR-HOLD-005
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-005"):
					api.extend_hold("RES-EXT", "2026-12-20 12:00:00")
				# Expired hold -> KMR-HOLD-002
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-002"):
					api.extend_hold("RES-EXP", "2026-12-10 15:00:00")
				# Non-held -> KMR-HOLD-004
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-004"):
					api.extend_hold("RES-CONF", "2026-12-10 15:00:00")

			# Role refusal on white-labelled site never leaks literal "Kamra Agent"
			_, _, _, wl_modules = self._load(roles=("Housekeeping",), white_label=True)
			with patch.dict(sys.modules, wl_modules):
				api_wl = importlib.import_module("kamra.api")
				with self.assertRaises(_PermissionError) as ctx:
					api_wl.extend_hold("RES-EXT", "2026-12-11 18:00:00")
				self.assertNotIn("Kamra Agent", str(ctx.exception))
				self.assertIn("Eve (service)", str(ctx.exception))

		def test_h12_tape_chart_and_hourly_include_held_and_pending_payment_with_expiry(self):
			"""H12: tape_chart and tape_chart_hourly query LIVE_STATUSES and return hold_expires_on."""
			_, store, _, modules = self._load()
			self._seed_res(
				store,
				"RES-H",
				status="Held",
				room="RM-101",
				check_in_date="2026-12-10",
				check_out_date="2026-12-12",
				hold_expires_on="2026-12-10 14:00:00",
			)
			self._seed_res(
				store,
				"RES-PP",
				status="Pending Payment",
				room="RM-102",
				check_in_date="2026-12-10",
				check_out_date="2026-12-12",
				hold_expires_on="2026-12-10 13:30:00",
			)
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				chart = api.tape_chart("PROP-1", start_date="2026-12-10", days=7)
				by_name = {b["name"]: b for r in chart["rooms"] for b in r["bookings"]}
				self.assertIn("RES-H", by_name)
				self.assertIn("RES-PP", by_name)
				self.assertEqual(by_name["RES-H"]["hold_expires_on"], "2026-12-10 14:00:00")
				self.assertEqual(by_name["RES-PP"]["hold_expires_on"], "2026-12-10 13:30:00")

				hourly = api.tape_chart_hourly("PROP-1", date="2026-12-10")
				h_by_name = {b["name"]: b for r in hourly["rooms"] for b in r["bookings"]}
				self.assertIn("RES-H", h_by_name)
				self.assertIn("RES-PP", h_by_name)
				self.assertEqual(h_by_name["RES-H"]["hold_expires_on"], "2026-12-10 14:00:00")

		def test_h13_held_cannot_transition_directly_to_checked_in(self):
			"""H13: Regression guard — Held -> Checked In remains refused by assert_transition."""
			_, _, _, modules = self._load()
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				with self.assertRaisesRegex(_ValidationError, "Cannot move reservation from Held to Checked In"):
					rs.assert_transition("Held", "Checked In")

		def test_h14_confirm_status_honours_confirm_hold_on_advance_setting(self):
			"""H14: confirm_hold_on_advance=0 leaves Held as Held while Pending Payment still confirms."""
			_, store, _, modules = self._load()
			store["properties"]["PROP-1"]["confirm_hold_on_advance"] = 0
			self._seed_res(store, "RES-H", status="Held")
			self._seed_res(store, "RES-PP", status="Pending Payment")
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				held_doc = _FakeDoc({"doctype": "Reservation", **store["reservations"]["RES-H"]}, store)
				api._confirm_status(held_doc)
				self.assertEqual(store["reservations"]["RES-H"]["status"], "Held")

				pp_doc = _FakeDoc({"doctype": "Reservation", **store["reservations"]["RES-PP"]}, store)
				api._confirm_status(pp_doc)
				self.assertEqual(store["reservations"]["RES-PP"]["status"], "Confirmed")

				# With setting ON (default=1), Held confirms on advance
				store["properties"]["PROP-1"]["confirm_hold_on_advance"] = 1
				api._confirm_status(held_doc)
				self.assertEqual(store["reservations"]["RES-H"]["status"], "Confirmed")

		def test_booking_options_exposes_hold_minutes_and_max(self):
			"""booking_options returns hold_minutes and hold_max_minutes for the booking UI."""
			_, store, _, modules = self._load()
			store["properties"]["PROP-1"]["hold_minutes"] = 180
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				with patch.object(api, "discount_options", return_value={}):
					opts = api.booking_options("PROP-1")
				self.assertEqual(opts["hold_minutes"], 180)
				self.assertEqual(opts["hold_max_minutes"], 10080)

		def test_od3_backfill_patch_sets_expiry_never_cancels_and_is_idempotent(self):
			"""OD-3 migration patch sets hold_expires_on for NULL Held rows, never cancels, and is registered."""
			patches_txt = (KAMRA / "patches.txt").read_text()
			self.assertIn("kamra.patches.v48.backfill_held_reservation_expiry", patches_txt)

			_, store, _, modules = self._load()
			self._seed_res(store, "RES-NULL-1", status="Held", hold_expires_on=None)
			existing_exp = self.FROZEN + dt.timedelta(hours=5)
			self._seed_res(store, "RES-SET-1", status="Held", hold_expires_on=existing_exp)
			with patch.dict(sys.modules, modules):
				patch_mod = importlib.import_module("kamra.patches.v48.backfill_held_reservation_expiry")
				patch_mod.execute()
				self.assertEqual(store["reservations"]["RES-NULL-1"]["status"], "Held")
				self.assertEqual(
					_parse_datetime(store["reservations"]["RES-NULL-1"]["hold_expires_on"]),
					self.FROZEN + dt.timedelta(minutes=120),
				)
				self.assertEqual(store["reservations"]["RES-SET-1"]["hold_expires_on"], existing_exp)
				# Idempotent second run does not overwrite existing expiries
				first_exp = store["reservations"]["RES-NULL-1"]["hold_expires_on"]
				patch_mod.execute()
				self.assertEqual(store["reservations"]["RES-NULL-1"]["hold_expires_on"], first_exp)

		def test_p1_1_expired_hold_with_money_allows_confirm_extend_and_record_advance_unpaid_wording(self):
			"""P1-1: Expired hold carrying net money allows confirm & extend (and record_advance flow); unpaid refuses with accurate KMR-HOLD-002."""
			_, store, _, modules = self._load()
			past = self.FROZEN - dt.timedelta(minutes=15)
			self._seed_res(store, "RES-PAID-CONF", status="Held", advance_paid=250.0, hold_expires_on=past)
			self._seed_res(store, "RES-SD-CONF", status="Pending Payment", advance_paid=0.0, hold_expires_on=past)
			store["security_deposits"]["RES-SD-CONF"] = {
				"name": "SD-CONF",
				"reservation": "RES-SD-CONF",
				"status": "Collected",
				"required_amount": 500.0,
				"collected_amount": 500.0,
				"refunded_amount": 0.0,
				"withheld_amount": 0.0,
				"balance": 500.0,
			}
			self._seed_res(store, "RES-PAID-EXT", status="Held", advance_paid=200.0, hold_expires_on=past)
			self._seed_res(store, "RES-UNPAID-EXP", status="Held", advance_paid=0.0, hold_expires_on=past)
			self._seed_res(store, "RES-ADV-FLOW", status="Held", advance_paid=0.0, hold_expires_on=past)

			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				# (a) Expired + advance paid -> confirm succeeds
				out_adv = api.confirm_pending_reservation("RES-PAID-CONF")
				self.assertEqual(out_adv["status"], "Confirmed")
				self.assertEqual(store["reservations"]["RES-PAID-CONF"]["status"], "Confirmed")
				self.assertIsNone(store["reservations"]["RES-PAID-CONF"]["hold_expires_on"])

				# (a2) Expired Pending Payment + active security deposit -> confirm succeeds
				out_sd = api.confirm_pending_reservation("RES-SD-CONF")
				self.assertEqual(out_sd["status"], "Confirmed")
				self.assertEqual(store["reservations"]["RES-SD-CONF"]["status"], "Confirmed")

				# (b) Expired + money held -> extend_hold succeeds
				out_ext = api.extend_hold("RES-PAID-EXT", "2026-12-11 18:00:00")
				self.assertEqual(out_ext["reservation"], "RES-PAID-EXT")
				self.assertEqual(_parse_datetime(out_ext["hold_expires_on"]), dt.datetime(2026, 12, 11, 18, 0, 0))

				# (c) Unpaid + expired -> still refuses with KMR-HOLD-002 and accurate wording (never claims "was released")
				with self.assertRaises(_ValidationError) as ctx_confirm:
					api.confirm_pending_reservation("RES-UNPAID-EXP")
				self.assertIn("KMR-HOLD-002", str(ctx_confirm.exception))
				self.assertNotIn("was released", str(ctx_confirm.exception).lower())
				self.assertIn("awaiting release", str(ctx_confirm.exception).lower())

				with self.assertRaises(_ValidationError) as ctx_extend:
					api.extend_hold("RES-UNPAID-EXP", "2026-12-11 18:00:00")
				self.assertIn("KMR-HOLD-002", str(ctx_extend.exception))
				self.assertNotIn("was released", str(ctx_extend.exception).lower())
				self.assertIn("awaiting release", str(ctx_extend.exception).lower())

				# (d) Governed record_advance sequence on expired-but-still-Held booking:
				# advance payment lands (setting advance_paid > 0), then confirm_pending_reservation runs and succeeds.
				store["reservations"]["RES-ADV-FLOW"]["advance_paid"] = 300.0
				out_flow = api.confirm_pending_reservation("RES-ADV-FLOW")
				self.assertEqual(out_flow["status"], "Confirmed")
				self.assertIsNone(store["reservations"]["RES-ADV-FLOW"]["hold_expires_on"])

		def test_p1_2_refunded_security_deposit_does_not_block_release_or_expiry(self):
			"""P1-2: Fully refunded Security Deposit (balance=0) counts as 0 money held; release and expire_holds both succeed."""
			_, store, _, modules = self._load()
			past = self.FROZEN - dt.timedelta(minutes=20)
			self._seed_res(store, "RES-SD-REF-REL", status="Held", advance_paid=0.0, hold_expires_on=self.FROZEN + dt.timedelta(minutes=60))
			store["security_deposits"]["RES-SD-REF-REL"] = {
				"name": "SD-REF-1",
				"reservation": "RES-SD-REF-REL",
				"collected_amount": 500.0,
				"refunded_amount": 500.0,
				"withheld_amount": 0.0,
				"balance": 0.0,
			}
			self._seed_res(store, "RES-SD-REF-EXP", status="Held", advance_paid=0.0, hold_expires_on=past)
			store["security_deposits"]["RES-SD-REF-EXP"] = {
				"name": "SD-REF-2",
				"reservation": "RES-SD-REF-EXP",
				"collected_amount": 500.0,
				"refunded_amount": 500.0,
				"withheld_amount": 0.0,
				"balance": 0.0,
			}
			self._seed_res(store, "RES-SD-PARTIAL", status="Held", advance_paid=0.0, hold_expires_on=self.FROZEN + dt.timedelta(minutes=60))
			store["security_deposits"]["RES-SD-PARTIAL"] = {
				"name": "SD-PART-1",
				"reservation": "RES-SD-PARTIAL",
				"collected_amount": 500.0,
				"refunded_amount": 200.0,
				"withheld_amount": 0.0,
				"balance": 300.0,
			}
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				api = importlib.import_module("kamra.api")

				doc_ref = _FakeDoc({"doctype": "Reservation", **store["reservations"]["RES-SD-REF-REL"]}, store)
				self.assertEqual(rs.hold_money_held(doc_ref), (False, 0.0))

				doc_partial = _FakeDoc({"doctype": "Reservation", **store["reservations"]["RES-SD-PARTIAL"]}, store)
				self.assertEqual(rs.hold_money_held(doc_partial), (True, 300.0))

				# Release succeeds after full refund (no KMR-HOLD-003 deadlock)
				cxl = api.cancel_reservation("RES-SD-REF-REL", reason="Guest request")
				self.assertEqual(cxl["fee"], 0.0)
				self.assertEqual(store["reservations"]["RES-SD-REF-REL"]["status"], "Cancelled")

				# expire_holds expires it cleanly instead of raising KMR-HOLD-006
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 1)
				self.assertEqual(store["reservations"]["RES-SD-REF-EXP"]["status"], "Cancelled")
				self.assertEqual(store["alerts"], [])

		def test_p2_1_same_day_and_near_arrival_hold_expiry_defaults_and_caps(self):
			"""P2-1: Same-day arrival clamps both default and explicit expiry; within 5m of arrival caps at 23:59 (or max(23:59, now+5m))."""
			_, store, clock, modules = self._load()
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				# (a) 10:00 with 11:00 check-in and 120m default -> default & explicit UI default both resolve to 11:00
				store["properties"]["PROP-1"]["checkin_time"] = "11:00:00"
				store["properties"]["PROP-1"]["hold_minutes"] = 120
				omitted_11 = rs.desk_hold_expiry("PROP-1", None, check_in_date="2026-12-10")
				self.assertEqual(omitted_11, dt.datetime(2026, 12, 10, 11, 0, 0))
				explicit_11 = rs.desk_hold_expiry("PROP-1", "2026-12-10 11:00:00", check_in_date="2026-12-10")
				self.assertEqual(explicit_11, omitted_11)
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					rs.desk_hold_expiry("PROP-1", "2026-12-10 12:00:00", check_in_date="2026-12-10")

				# (b) 10:00 with 10:03 check-in (within 5 min of arrival, same-day hold) -> valid window up to 23:59
				store["properties"]["PROP-1"]["checkin_time"] = "10:03:00"
				omitted_near = rs.desk_hold_expiry("PROP-1", None, check_in_date="2026-12-10")
				self.assertEqual(omitted_near, dt.datetime(2026, 12, 10, 12, 0, 0))
				explicit_near = rs.desk_hold_expiry("PROP-1", "2026-12-10 12:00:00", check_in_date="2026-12-10")
				self.assertEqual(explicit_near, omitted_near)
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", "2026-12-10 23:59:00", check_in_date="2026-12-10"),
					dt.datetime(2026, 12, 10, 23, 59, 0),
				)
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
					rs.desk_hold_expiry("PROP-1", "2026-12-11 00:05:00", check_in_date="2026-12-10")

				# (c) Late-night 23:57 same-day hold -> upper cap is max(23:59, now + 5m) = 00:02 next day
				clock["now"] = dt.datetime(2026, 12, 10, 23, 57, 0)
				store["properties"]["PROP-1"]["checkin_time"] = "14:00:00"
				omitted_late = rs.desk_hold_expiry("PROP-1", None, check_in_date="2026-12-10")
				self.assertEqual(omitted_late, dt.datetime(2026, 12, 11, 0, 2, 0))
				explicit_late = rs.desk_hold_expiry("PROP-1", "2026-12-11 00:02:00", check_in_date="2026-12-10")
				self.assertEqual(explicit_late, omitted_late)

		def test_p3_1_expire_holds_rollback_hygiene_ordering_and_no_starvation(self):
			"""P3-1: expire_holds rolls back after candidate selection & on skip paths, orders ASC, and avoids money-held starvation."""
			# (a) Rollback hygiene on candidate selection + skip path
			_, store, _, modules = self._load()
			self._seed_res(store, "RES-SKIP-1", hold_expires_on=self.FROZEN - dt.timedelta(minutes=5))

			def _confirm_before_lock(name):
				if name == "RES-SKIP-1":
					store["reservations"][name]["status"] = "Confirmed"
					store["reservations"][name]["hold_expires_on"] = None

			store["on_before_lock_reservation"] = _confirm_before_lock
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 0)
				# 1 rollback right after candidate selection + 1 before continue on skip path
				self.assertGreaterEqual(store["rollbacks"], 2)

			# (b) Deterministic hold_expires_on ASC ordering
			_, store2, _, modules2 = self._load()
			self._seed_res(store2, "RES-MID", hold_expires_on=self.FROZEN - dt.timedelta(minutes=30))
			self._seed_res(store2, "RES-NEWEST", hold_expires_on=self.FROZEN - dt.timedelta(minutes=10))
			self._seed_res(store2, "RES-OLDEST", hold_expires_on=self.FROZEN - dt.timedelta(minutes=60))
			with patch.dict(sys.modules, modules2):
				rs2 = importlib.import_module("kamra.reservation_state")
				out2 = rs2.expire_holds()
				self.assertEqual(out2["expired"], 3)
				locked_names = [name for dt_name, name in store2["locks"] if dt_name == "Reservation"]
				self.assertEqual(locked_names, ["RES-OLDEST", "RES-MID", "RES-NEWEST"])

			# (c) No starvation: 205 stuck money-held holds (with older expiry & KMR-HOLD-006 alerts) cannot starve 3 unpaid expiries
			_, store3, _, modules3 = self._load()
			for idx in range(205):
				rname = f"RES-STUCK-{idx:03d}"
				self._seed_res(
					store3,
					rname,
					advance_paid=100.0,
					hold_expires_on=self.FROZEN - dt.timedelta(hours=10) + dt.timedelta(seconds=idx),
				)
				store3["alerts"].append({
					"name": f"ALT-STUCK-{idx:03d}",
					"reservation": rname,
					"alert_code": "KMR-HOLD-006",
					"status": "Active",
				})
			for idx in range(3):
				self._seed_res(
					store3,
					f"RES-UNPAID-{idx}",
					advance_paid=0.0,
					hold_expires_on=self.FROZEN - dt.timedelta(minutes=5 - idx),
				)
			with patch.dict(sys.modules, modules3):
				rs3 = importlib.import_module("kamra.reservation_state")
				out3 = rs3.expire_holds()
				self.assertEqual(out3["expired"], 3)
				for idx in range(3):
					self.assertEqual(store3["reservations"][f"RES-UNPAID-{idx}"]["status"], "Cancelled")

		def test_p3_2_timezone_and_iso_offset_handling(self):
			"""P3-2: Normalize ISO offsets / Z to property naive local time, reject invalid with KMR-HOLD-001 (never TypeError), align clocks."""
			# Site clock = UTC 07:00; Property timezone = Africa/Kampala (UTC+3) -> Property local now = 10:00
			_, store, _, modules = self._load(now=dt.datetime(2026, 12, 10, 7, 0, 0))
			store["system_timezone"] = "UTC"
			store["properties"]["PROP-1"]["timezone"] = "Africa/Kampala"
			store["properties"]["PROP-1"]["hold_minutes"] = 120
			store["properties"]["PROP-1"]["checkin_time"] = "14:00:00"
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				api = importlib.import_module("kamra.api")
				# Default uses property local clock (10:00 + 2h = 12:00), not site UTC (07:00 + 2h = 09:00)
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", None, check_in_date="2026-12-15"),
					dt.datetime(2026, 12, 10, 12, 0, 0),
				)
				# ISO with explicit offset (+05:00 -> 14:30+05:00 = 09:30Z = 12:30 Kampala)
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", "2026-12-10T14:30:00+05:00", check_in_date="2026-12-15"),
					dt.datetime(2026, 12, 10, 12, 30, 0),
				)
				# ISO with trailing Z (08:30Z = 11:30 Kampala)
				self.assertEqual(
					rs.desk_hold_expiry("PROP-1", "2026-12-10T08:30:00Z", check_in_date="2026-12-15"),
					dt.datetime(2026, 12, 10, 11, 30, 0),
				)
				# Unparseable values raise KMR-HOLD-001 ValidationError, never TypeError
				for bad in ("not-a-date", "2026-12-10T10:00:00+99:99", 12345):
					with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
						rs.desk_hold_expiry("PROP-1", bad, check_in_date="2026-12-15")

				# Property clock alignment in confirm_pending_reservation & expire_holds:
				# 09:30 Kampala is EXPIRED (local now is 10:00) even though site UTC is 07:00
				self._seed_res(store, "RES-TZ-EXP", status="Held", hold_expires_on="2026-12-10 09:30:00")
				self._seed_res(store, "RES-TZ-LIVE", status="Held", hold_expires_on="2026-12-10 10:30:00")
				with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-002"):
					api.confirm_pending_reservation("RES-TZ-EXP")
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 1)
				self.assertEqual(store["reservations"]["RES-TZ-EXP"]["status"], "Cancelled")
				self.assertEqual(store["reservations"]["RES-TZ-LIVE"]["status"], "Held")

		def test_p3_4_create_group_booking_held_and_validation(self):
			"""P3-4: create_group_booking with status=Held sets expiry (default & explicit) and fails fast on invalid expiry."""
			_, store, _, modules = self._load()
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				with (
					patch.object(api, "_resolve_row_guest", return_value=("GUEST-1", False)),
					patch.object(api, "_blacklist_gate"),
					patch.object(api, "_check_night_prices", return_value=None),
					patch.object(api, "_stay_slot", return_value=(None, None)),
					patch.object(api, "_refuse_taken_ota_ref"),
					patch.object(api, "_sellable_room_types", return_value={"RT-STD"}),
					patch.object(api, "available_rooms", return_value=[{"name": "RM-101"}, {"name": "RM-102"}]),
					patch.object(api, "_phone_for", return_value=None),
					patch.object(api, "_discount_sign_off"),
					patch.object(api, "_comp_sign_off"),
					patch.object(api, "_restriction_sign_off"),
					patch.object(api, "agent_channel", return_value=None),
				):
					# Explicit hold expiry creates Open group and stamps all rooms
					out = api.create_group_booking(
						property="PROP-1",
						group_name="Summit Hold",
						check_in_date="2026-12-15",
						check_out_date="2026-12-17",
						guest_name="Ada Lovelace",
						rooms=[{"room_type": "RT-STD", "count": 2}],
						status="Held",
						hold_expires_on="2026-12-12 16:00:00",
					)
					self.assertEqual(len(out["created"]), 2)
					grp = store["groups"][out["group_booking"]]
					self.assertEqual(grp["status"], "Open")
					for rname in out["created"]:
						self.assertEqual(store["reservations"][rname]["status"], "Held")
						self.assertEqual(
							_parse_datetime(store["reservations"][rname]["hold_expires_on"]),
							dt.datetime(2026, 12, 12, 16, 0, 0),
						)

					# Omitted hold expiry defaults cleanly via desk_hold_expiry (clamped on same-day arrival)
					store["properties"]["PROP-1"]["checkin_time"] = "11:00:00"
					out_def = api.create_group_booking(
						property="PROP-1",
						group_name="Default Hold",
						check_in_date="2026-12-10",
						check_out_date="2026-12-12",
						guest_name="Grace Hopper",
						rooms=[{"room_type": "RT-STD", "count": 2}],
						status="Held",
					)
					self.assertEqual(len(out_def["created"]), 2)
					for rname in out_def["created"]:
						self.assertEqual(
							_parse_datetime(store["reservations"][rname]["hold_expires_on"]),
							dt.datetime(2026, 12, 10, 11, 0, 0),
						)

					# Invalid expiry refuses before creating any Group Booking row
					before_groups = len(store["groups"])
					with self.assertRaisesRegex(_ValidationError, "KMR-HOLD-001"):
						api.create_group_booking(
							property="PROP-1",
							group_name="Bad Hold",
							check_in_date="2026-12-15",
							check_out_date="2026-12-17",
							guest_name="Bad Guest",
							rooms=[{"room_type": "RT-STD", "count": 2}],
							status="Held",
							hold_expires_on="2026-12-10 09:00:00",
						)
					self.assertEqual(len(store["groups"]), before_groups)

		def test_p2_a_online_hold_expiry_uses_property_clock(self):
			"""P2-A: Online Pending Payment hold_expires_on uses property clock (not site clock).

			Reproduces Asia/Kolkata site (19:38) vs Asia/Tokyo property (23:08):
			a fresh 120-minute online hold must expire at 01:08 next day (Tokyo local),
			not 21:38 (site clock), so expire_holds() does not immediately cancel it
			and desk confirm succeeds without KMR-HOLD-002.
			"""
			_, store, _, modules = self._load(now=dt.datetime(2026, 12, 10, 19, 38, 0))
			store["system_timezone"] = "Asia/Kolkata"
			store["properties"]["PROP-TYO"] = {
				**store["properties"]["PROP-1"],
				"name": "PROP-TYO",
				"timezone": "Asia/Tokyo",
				"hold_minutes": 120,
			}
			store["properties"]["PROP-NO-TZ"] = {
				**store["properties"]["PROP-1"],
				"name": "PROP-NO-TZ",
				"timezone": "",
				"hold_minutes": 120,
			}
			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				api = importlib.import_module("kamra.api")

				# Tokyo local time is 23:08; +120 min is 2026-12-11 01:08:00
				status, expiry = rs.resolve_instant_status(
					advance_due=500.0,
					hold_minutes=120,
					property="PROP-TYO",
				)
				self.assertEqual(status, "Pending Payment")
				self.assertEqual(_parse_datetime(expiry), dt.datetime(2026, 12, 11, 1, 8, 0))
				self.assertEqual(
					_parse_datetime(rs.hold_expiry(120, property="PROP-TYO")),
					dt.datetime(2026, 12, 11, 1, 8, 0),
				)

				# Fallback to site clock only when property is None or has no timezone
				self.assertEqual(
					_parse_datetime(rs.hold_expiry(120, property=None)),
					dt.datetime(2026, 12, 10, 21, 38, 0),
				)
				self.assertEqual(
					_parse_datetime(rs.hold_expiry(120, property="PROP-NO-TZ")),
					dt.datetime(2026, 12, 10, 21, 38, 0),
				)

				# Fresh online hold must survive expire_holds() and confirm cleanly
				self._seed_res(
					store,
					"RES-TYO-ONLINE",
					property="PROP-TYO",
					status="Pending Payment",
					advance_paid=0.0,
					hold_expires_on=expiry,
				)
				out = rs.expire_holds()
				self.assertEqual(out["expired"], 0)
				self.assertEqual(store["reservations"]["RES-TYO-ONLINE"]["status"], "Pending Payment")

				conf = api.confirm_pending_reservation("RES-TYO-ONLINE")
				self.assertEqual(conf["status"], "Confirmed")
				self.assertIsNone(store["reservations"]["RES-TYO-ONLINE"]["hold_expires_on"])

			# Both booking-engine and direct-cart callers must pass property= to resolve_instant_status
			for rel_path in ("public_api.py", "direct_booking_cart.py"):
				tree = ast.parse((KAMRA / rel_path).read_text())
				calls = [
					node
					for node in ast.walk(tree)
					if isinstance(node, ast.Call)
					and isinstance(node.func, ast.Name)
					and node.func.id == "resolve_instant_status"
				]
				self.assertTrue(calls, f"Expected resolve_instant_status call in {rel_path}")
				for call in calls:
					self.assertTrue(
						any(kw.arg == "property" for kw in call.keywords),
						f"{rel_path}:{call.lineno} must pass property= to resolve_instant_status",
					)

		def test_p3_2_kmr_hold_006_alert_lifecycle_and_open_hold_scoping(self):
			"""P3-2: KMR-HOLD-006 alerts resolve on confirm/extend/cancel/refund and skip list ignores closed stays."""
			frappe_mod, store, _, modules = self._load()

			def _add_alert(res_name: str, alert_name: str):
				store["alerts"].append({
					"name": alert_name,
					"property": "PROP-1",
					"scope": "Reservation",
					"reservation": res_name,
					"guest": "GUEST-1",
					"trigger_area": "Reservation",
					"severity": "Warning",
					"alert_code": "KMR-HOLD-006",
					"display_mode": "Until Resolved",
					"status": "Active",
					"message": "KMR-HOLD-006: Hold expired with USD 200.00 paid.",
				})

			def _alert_status(alert_name: str) -> str:
				return next(a["status"] for a in store["alerts"] if a["name"] == alert_name)

			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				api = importlib.import_module("kamra.api")

				# (a) _alerted_money_held_reservations includes ONLY open Held/Pending Payment holds
				self._seed_res(store, "RES-OPEN-H", status="Held", advance_paid=200.0)
				_add_alert("RES-OPEN-H", "ALT-OPEN-H")

				self._seed_res(store, "RES-OPEN-PP", status="Pending Payment", advance_paid=0.0)
				store["security_deposits"]["RES-OPEN-PP"] = {
					"name": "SD-OPEN-PP",
					"reservation": "RES-OPEN-PP",
					"collected_amount": 500.0,
					"withheld_amount": 0.0,
					"refunded_amount": 0.0,
					"balance": 500.0,
				}
				_add_alert("RES-OPEN-PP", "ALT-OPEN-PP")

				self._seed_res(store, "RES-CONF-STALE", status="Confirmed", advance_paid=200.0)
				store["security_deposits"]["RES-CONF-STALE"] = {
					"name": "SD-CONF-STALE",
					"reservation": "RES-CONF-STALE",
					"collected_amount": 500.0,
					"withheld_amount": 0.0,
					"refunded_amount": 0.0,
					"balance": 500.0,
				}
				_add_alert("RES-CONF-STALE", "ALT-CONF-STALE")

				self._seed_res(store, "RES-CXL-STALE", status="Cancelled", advance_paid=200.0)
				_add_alert("RES-CXL-STALE", "ALT-CXL-STALE")

				self.assertEqual(
					rs._alerted_money_held_reservations(),
					{"RES-OPEN-H", "RES-OPEN-PP"},
				)

				# (b) confirm_pending_reservation resolves active KMR-HOLD-006 alert
				self._seed_res(
					store,
					"RES-CONFIRM-ALT",
					status="Held",
					advance_paid=200.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				_add_alert("RES-CONFIRM-ALT", "ALT-CONFIRM")
				conf = api.confirm_pending_reservation("RES-CONFIRM-ALT")
				self.assertEqual(conf["status"], "Confirmed")
				self.assertEqual(_alert_status("ALT-CONFIRM"), "Resolved")
				conf_alert = next(a for a in store["alerts"] if a["name"] == "ALT-CONFIRM")
				self.assertTrue(conf_alert.get("resolved_by"))
				self.assertIsNotNone(conf_alert.get("resolved_at"))

				# (c) _confirm_status auto-confirm on advance resolves active KMR-HOLD-006 alert
				self._seed_res(store, "RES-AUTOCONF-ALT", status="Held", advance_paid=200.0)
				_add_alert("RES-AUTOCONF-ALT", "ALT-AUTOCONF")
				api._confirm_status(frappe_mod.get_doc("Reservation", "RES-AUTOCONF-ALT"))
				self.assertEqual(store["reservations"]["RES-AUTOCONF-ALT"]["status"], "Confirmed")
				self.assertEqual(_alert_status("ALT-AUTOCONF"), "Resolved")

				# (d) extend_hold resolves active KMR-HOLD-006 alert
				self._seed_res(
					store,
					"RES-EXTEND-ALT",
					status="Held",
					advance_paid=200.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				_add_alert("RES-EXTEND-ALT", "ALT-EXTEND")
				ext = api.extend_hold("RES-EXTEND-ALT", "2026-12-10 16:00:00")
				self.assertEqual(ext["reservation"], "RES-EXTEND-ALT")
				self.assertEqual(_alert_status("ALT-EXTEND"), "Resolved")

				# (e) cancel_reservation / release hold resolves active KMR-HOLD-006 alert
				self._seed_res(
					store,
					"RES-CANCEL-ALT",
					status="Held",
					advance_paid=0.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 14, 0, 0),
				)
				_add_alert("RES-CANCEL-ALT", "ALT-CANCEL")
				api.cancel_reservation("RES-CANCEL-ALT", reason="Guest request")
				self.assertEqual(store["reservations"]["RES-CANCEL-ALT"]["status"], "Cancelled")
				self.assertEqual(_alert_status("ALT-CANCEL"), "Resolved")

				# (f) Refund resolution helper keeps alert active while funds remain, resolves once net funds == 0
				self._seed_res(
					store,
					"RES-REFUND-ALT",
					status="Held",
					advance_paid=0.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				store["security_deposits"]["RES-REFUND-ALT"] = {
					"name": "SD-REFUND-ALT",
					"reservation": "RES-REFUND-ALT",
					"collected_amount": 500.0,
					"withheld_amount": 0.0,
					"refunded_amount": 0.0,
					"balance": 500.0,
				}
				_add_alert("RES-REFUND-ALT", "ALT-REFUND")
				rs.resolve_paid_hold_expiry_alerts_if_unfunded("RES-REFUND-ALT", note="Advance refunded")
				self.assertEqual(_alert_status("ALT-REFUND"), "Active")
				store["security_deposits"]["RES-REFUND-ALT"].update({"refunded_amount": 500.0, "balance": 0.0})
				rs.resolve_paid_hold_expiry_alerts_if_unfunded("RES-REFUND-ALT", note="Security deposit refunded")
				self.assertEqual(_alert_status("ALT-REFUND"), "Resolved")

				# (g) expire_holds resolves lingering KMR-HOLD-006 alert when auto-cancelling an unfunded hold
				self._seed_res(
					store,
					"RES-EXP-ALT",
					status="Held",
					advance_paid=0.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				_add_alert("RES-EXP-ALT", "ALT-EXP")
				out = rs.expire_holds()
				self.assertGreaterEqual(out["expired"], 1)
				self.assertEqual(store["reservations"]["RES-EXP-ALT"]["status"], "Cancelled")
				self.assertEqual(_alert_status("ALT-EXP"), "Resolved")

			# Verify refund call sites wire alert resolution
			for rel_path, fn_name in (
				("api.py", "_refund_folio_payment"),
				("deposit.py", "refund_deposit"),
				("folio.py", "reconcile_reservation_advance"),
			):
				tree = ast.parse((KAMRA / rel_path).read_text())
				fn = next(
					(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == fn_name),
					None,
				)
				self.assertIsNotNone(fn, f"Missing {fn_name} in {rel_path}")
				called = {
					n.func.id
					for n in ast.walk(fn)
					if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
				}
				self.assertIn(
					"resolve_paid_hold_expiry_alerts_if_unfunded",
					called,
					f"{rel_path}:{fn_name} must call resolve_paid_hold_expiry_alerts_if_unfunded",
				)

		def test_p3_6_confirm_pending_reservation_survives_deposit_sync_failure(self):
			"""P3-6: Display-only deposit errors in confirm_pending_reservation must not roll back confirm."""
			_, store, _, modules = self._load()
			with patch.dict(sys.modules, modules):
				api = importlib.import_module("kamra.api")
				deposit_mod = sys.modules["kamra.deposit"]

				self._seed_res(
					store,
					"RES-DEP-ERR-1",
					status="Held",
					advance_paid=200.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 12, 0, 0),
				)
				with patch.object(
					deposit_mod,
					"ensure_deposit_for_reservation",
					side_effect=RuntimeError("deposit policy exploded"),
				):
					out = api.confirm_pending_reservation("RES-DEP-ERR-1")
				self.assertEqual(out["reservation"], "RES-DEP-ERR-1")
				self.assertEqual(out["status"], "Confirmed")
				self.assertIsNone(out["deposit_state"])
				self.assertEqual(store["reservations"]["RES-DEP-ERR-1"]["status"], "Confirmed")
				self.assertIsNone(store["reservations"]["RES-DEP-ERR-1"]["hold_expires_on"])
				self.assertTrue(
					any(
						e.get("reference_name") == "RES-DEP-ERR-1" and e.get("defer_insert") is True
						for e in store["error_logs"]
					),
					f"Expected deferred error log for RES-DEP-ERR-1, got {store['error_logs']}",
				)

				self._seed_res(
					store,
					"RES-DEP-ERR-2",
					status="Held",
					hold_expires_on=dt.datetime(2026, 12, 10, 12, 0, 0),
				)
				with patch.object(
					deposit_mod,
					"deposit_state",
					side_effect=RuntimeError("deposit_state exploded"),
				):
					out2 = api.confirm_pending_reservation("RES-DEP-ERR-2")
				self.assertEqual(out2["reservation"], "RES-DEP-ERR-2")
				self.assertEqual(out2["status"], "Confirmed")
				self.assertIsNone(out2["deposit_state"])
				self.assertTrue(
					any(
						e.get("reference_name") == "RES-DEP-ERR-2" and e.get("defer_insert") is True
						for e in store["error_logs"]
					),
					f"Expected deferred error log for RES-DEP-ERR-2, got {store['error_logs']}",
				)


		def test_r3_p1_tx_aborting_db_errors_propagate_on_alert_and_deposit_sync(self):
			"""R3 P1: MariaDB 1020 / 1213 / QueryDeadlockError must NEVER be swallowed inside money/status transactions."""
			class OperationalError(Exception):
				pass

			class QueryDeadlockError(Exception):
				pass

			frappe_mod, store, _, modules = self._load()

			def _add_alert(res_name: str, alert_name: str):
				store["alerts"].append({
					"name": alert_name,
					"property": "PROP-1",
					"scope": "Reservation",
					"reservation": res_name,
					"guest": "GUEST-1",
					"trigger_area": "Reservation",
					"severity": "Warning",
					"alert_code": "KMR-HOLD-006",
					"display_mode": "Until Resolved",
					"status": "Active",
					"message": "KMR-HOLD-006: Hold expired with USD 200.00 paid.",
				})

			with patch.dict(sys.modules, modules):
				rs = importlib.import_module("kamra.reservation_state")
				api = importlib.import_module("kamra.api")

				self._seed_res(
					store,
					"RES-1020",
					status="Held",
					advance_paid=0.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				_add_alert("RES-1020", "ALT-1020")

				orig_get_doc = frappe_mod.get_doc

				def _make_failing_get_doc(exc_to_raise):
					def _wrapped(doctype, name=None, **kwargs):
						doc = orig_get_doc(doctype, name, **kwargs)
						if doctype == "Guest Alert":
							def _boom(ignore_permissions=False):
								raise exc_to_raise
							object.__setattr__(doc, 'save', _boom)
						return doc
					return _wrapped

				for exc in (
					OperationalError(1020, "Record has changed since last read in table 'tabGuest Alert'"),
					OperationalError(1213, "Deadlock found when trying to get lock"),
					QueryDeadlockError("deadlock"),
				):
					with patch.object(frappe_mod, "get_doc", side_effect=_make_failing_get_doc(exc)):
						with self.assertRaises(type(exc)):
							rs.resolve_paid_hold_expiry_alerts("RES-1020", note="Refunded")
						with self.assertRaises(type(exc)):
							rs.resolve_paid_hold_expiry_alerts_if_unfunded("RES-1020", note="Refunded")

				# Outer query 1020 also propagates (never returns 0 silently)
				err_1020 = OperationalError(1020, "Record has changed since last read in table 'tabGuest Alert'")
				with patch.object(frappe_mod, "get_all", side_effect=err_1020):
					with self.assertRaises(OperationalError):
						rs.resolve_paid_hold_expiry_alerts("RES-1020", note="Refunded")

				# confirm_pending_reservation propagates 1020 from alert resolution AND from deposit sync
				self._seed_res(
					store,
					"RES-CONF-1020",
					status="Held",
					advance_paid=200.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				_add_alert("RES-CONF-1020", "ALT-CONF-1020")
				with patch.object(frappe_mod, "get_doc", side_effect=_make_failing_get_doc(err_1020)):
					with self.assertRaises(OperationalError):
						api.confirm_pending_reservation("RES-CONF-1020")

				self._seed_res(
					store,
					"RES-DEP-1020",
					status="Held",
					advance_paid=0.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 14, 0, 0),
				)
				dep_mod = modules["kamra.deposit"]
				with patch.object(dep_mod, "ensure_deposit_for_reservation", side_effect=err_1020):
					with self.assertRaises(OperationalError):
						api.confirm_pending_reservation("RES-DEP-1020")

				# expire_holds must NOT overcount expired when alert resolution hits 1020 (rolls back candidate)
				self._seed_res(
					store,
					"RES-EXP-1020",
					status="Held",
					advance_paid=0.0,
					hold_expires_on=dt.datetime(2026, 12, 10, 9, 0, 0),
				)
				_add_alert("RES-EXP-1020", "ALT-EXP-1020")
				store["reservations"]["RES-1020"]["status"] = "Cancelled"
				store["reservations"]["RES-CONF-1020"]["status"] = "Confirmed"
				with patch.object(frappe_mod, "get_doc", side_effect=_make_failing_get_doc(err_1020)):
					out = rs.expire_holds()
				self.assertEqual(out["expired"], 0)

				# Non-aborting RuntimeError in alert save is still caught and logged with defer_insert=True
				with patch.object(frappe_mod, "get_doc", side_effect=_make_failing_get_doc(RuntimeError("minor"))):
					self.assertEqual(rs.resolve_paid_hold_expiry_alerts("RES-EXP-1020", note="Minor"), 0)


if _HAS_FRAPPE:

	class TestHoldLifecycleIntegration(AuditTestCase):
		"""Live Frappe + MariaDB integration tests for K-HOLD (H1-H14)."""

		properties = (PROP_A,)

		def setUp(self):
			super().setUp()
			self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.api")
			make_property(
				PROP_A,
				business_date=TODAY,
				hold_minutes=120,
				free_cancel_days=7,
				cancellation_fee="First Night",
				security_deposit_amount=500,
				confirm_hold_on_advance=1,
				hold_release_fee_policy="No fee",
			)
			self.rt = make_room_type(PROP_A, "STD", base_price=1000)
			self.r1 = make_room(PROP_A, self.rt, "101")
			self.r2 = make_room(PROP_A, self.rt, "102")
			self.desk = ensure_user("ut.khold.desk@test.local", ["Front Desk"])
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- desk persona

		def test_h1_h2_create_booking_held_expiry(self):
			from kamra import api

			frozen = get_datetime(f"{TODAY} 10:00:00")
			with patch("frappe.utils.now_datetime", return_value=frozen):
				out = api.create_booking(
					property=PROP_A,
					room_type=self.rt,
					check_in_date=d(5),
					check_out_date=d(7),
					guest_name="UT Hold Guest",
					status="Held",
				)
				exp = frappe.db.get_value("Reservation", out["reservation"], "hold_expires_on")
				self.assertEqual(get_datetime(exp), add_to_date(frozen, minutes=120))

				with self.assertRaisesRegex(frappe.ValidationError, "KMR-HOLD-001"):
					api.create_booking(
						property=PROP_A,
						room_type=self.rt,
						check_in_date=d(2),
						check_out_date=d(4),
						guest_name="UT Late Hold",
						status="Held",
						hold_expires_on=f"{d(3)} 12:00:00",
					)

		def test_h3_h4_h5_expire_holds_locked_and_money_safe(self):
			from kamra.reservation_state import expire_holds

			lapsed = make_reservation(PROP_A, self.rt, d(5), d(7), status="Held", room=self.r1)
			paid = make_reservation(PROP_A, self.rt, d(8), d(10), status="Held", room=self.r2)
			past = add_to_date(now_datetime(), minutes=-15)
			frappe.db.set_value("Reservation", lapsed.name, "hold_expires_on", past)
			frappe.db.set_value("Reservation", paid.name, {"hold_expires_on": past, "advance_paid": 200})
			with patch.object(frappe.local.db, "rollback") as rb:
				out = expire_holds()
			self.assertGreaterEqual(rb.call_count, 1)
			self.assertGreaterEqual(out["expired"], 1)
			self.assertEqual(frappe.db.get_value("Reservation", lapsed.name, "status"), "Cancelled")
			self.assertEqual(frappe.db.get_value("Reservation", paid.name, "status"), "Held")
			self.assertTrue(
				frappe.db.exists("Guest Alert", {"reservation": paid.name, "alert_code": "KMR-HOLD-006"})
			)
			# P3-2: Confirming the alerted paid hold resolves its KMR-HOLD-006 alert
			from kamra import api

			conf_paid = api.confirm_pending_reservation(paid.name)
			self.assertEqual(conf_paid["status"], "Confirmed")
			self.assertFalse(
				frappe.db.exists(
					"Guest Alert",
					{"reservation": paid.name, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")},
				)
			)

		def test_r1_fixes_money_held_expired_refunded_sd_and_same_day_clamp(self):
			from kamra import api
			from kamra.reservation_state import desk_hold_expiry, expire_holds, hold_money_held

			# P1-1: Expired hold with advance paid can be confirmed and extended
			paid_exp_conf = make_reservation(PROP_A, self.rt, d(5), d(7), status="Held", room=self.r1)
			paid_exp_ext = make_reservation(PROP_A, self.rt, d(8), d(10), status="Held", room=self.r2)
			past = add_to_date(now_datetime(), minutes=-20)
			frappe.db.set_value("Reservation", paid_exp_conf.name, {"hold_expires_on": past, "advance_paid": 150})
			frappe.db.set_value("Reservation", paid_exp_ext.name, {"hold_expires_on": past, "advance_paid": 150})
			conf = api.confirm_pending_reservation(paid_exp_conf.name)
			self.assertEqual(conf["status"], "Confirmed")
			new_exp = add_to_date(now_datetime(), minutes=180)
			ext = api.extend_hold(paid_exp_ext.name, str(new_exp))
			self.assertEqual(ext["reservation"], paid_exp_ext.name)

			# P1-2: Refunded Security Deposit (balance=0) allows release and expire_holds
			# Reuse the Security Deposit auto-created by Reservation.after_insert (unique on reservation)
			sd_res = make_reservation(PROP_A, self.rt, d(12), d(14), status="Held", room=self.r1)
			frappe.db.set_value("Reservation", sd_res.name, "hold_expires_on", past)
			sd_name = frappe.db.get_value("Security Deposit", {"reservation": sd_res.name}, "name")
			if sd_name:
				sd_doc = frappe.get_doc("Security Deposit", sd_name)
			else:
				sd_doc = frappe.get_doc({
					"doctype": "Security Deposit",
					"reservation": sd_res.name,
					"property": PROP_A,
					"guest": sd_res.guest,
					"required_amount": 500,
				})
			sd_doc.status = "Refunded"
			sd_doc.required_amount = 500
			sd_doc.collected_amount = 500
			sd_doc.refunded_amount = 500
			sd_doc.withheld_amount = 0
			sd_doc.balance = 0
			if sd_name:
				sd_doc.save(ignore_permissions=True)
			else:
				sd_doc.insert(ignore_permissions=True)
			self.assertEqual(hold_money_held(frappe.get_doc("Reservation", sd_res.name)), (False, 0.0))
			with patch.object(frappe.local.db, "rollback"):
				out = expire_holds()
			self.assertGreaterEqual(out["expired"], 1)
			self.assertEqual(frappe.db.get_value("Reservation", sd_res.name, "status"), "Cancelled")

			# P2-1: Same-day arrival clamps default and explicit expiry identically
			frozen = get_datetime(f"{TODAY} 10:00:00")
			frappe.db.set_value("Property", PROP_A, {"checkin_time": "11:00:00", "hold_minutes": 120})
			with patch("frappe.utils.now_datetime", return_value=frozen):
				omitted = desk_hold_expiry(PROP_A, None, check_in_date=TODAY)
				self.assertEqual(omitted, get_datetime(f"{TODAY} 11:00:00"))
				explicit = desk_hold_expiry(PROP_A, f"{TODAY} 11:00:00", check_in_date=TODAY)
				self.assertEqual(explicit, omitted)

			# P2-A: Online hold expiry aligns with property timezone (Asia/Tokyo vs Asia/Kolkata site)
			from kamra.reservation_state import resolve_instant_status

			frappe.db.set_value("Property", PROP_A, "timezone", "Asia/Tokyo")
			try:
				with (
					patch("frappe.utils.get_system_timezone", return_value="Asia/Kolkata"),
					patch("frappe.utils.now_datetime", return_value=get_datetime(f"{TODAY} 19:38:00")),
				):
					st, exp = resolve_instant_status(advance_due=500, hold_minutes=120, property=PROP_A)
					self.assertEqual(st, "Pending Payment")
					self.assertEqual(get_datetime(exp), get_datetime(f"{d(1)} 01:08:00"))
			finally:
				frappe.db.set_value("Property", PROP_A, "timezone", None)

			# P3-6: confirm_pending_reservation survives display-only deposit sync failure
			dep_err_res = make_reservation(PROP_A, self.rt, d(12), d(14), status="Held", room=self.r2)
			frappe.db.set_value("Reservation", dep_err_res.name, "hold_expires_on", add_to_date(now_datetime(), minutes=60))
			with (
				patch("kamra.deposit.ensure_deposit_for_reservation", side_effect=RuntimeError("boom")),
				patch.object(frappe, "log_error") as mock_log,
			):
				conf_err = api.confirm_pending_reservation(dep_err_res.name)
			self.assertEqual(conf_err["status"], "Confirmed")
			self.assertIsNone(conf_err["deposit_state"])
			mock_log.assert_called_once()
			self.assertIs(mock_log.call_args.kwargs.get("defer_insert"), True)

		def test_h6_h7_h8_h9_h10_h11_h12_h13_h14_lifecycle(self):
			from kamra import api

			# H6 & H7: confirm_pending_reservation
			exp_res = make_reservation(PROP_A, self.rt, d(5), d(7), status="Held", room=self.r1)
			frappe.db.set_value("Reservation", exp_res.name, "hold_expires_on", add_to_date(now_datetime(), minutes=-5))
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-HOLD-002"):
				api.confirm_pending_reservation(exp_res.name)

			live_res = make_reservation(PROP_A, self.rt, d(10), d(12), status="Held", room=self.r1)
			frappe.db.set_value("Reservation", live_res.name, "hold_expires_on", add_to_date(now_datetime(), minutes=60))

			# H12: tape_chart includes Held with hold_expires_on
			chart = api.tape_chart(PROP_A, start_date=d(10), days=5)
			found = {b["name"]: b for r in chart["rooms"] for b in r["bookings"]}
			self.assertIn(live_res.name, found)
			self.assertIsNotNone(found[live_res.name]["hold_expires_on"])

			# H11: extend_hold
			new_exp = add_to_date(now_datetime(), minutes=240)
			ext = api.extend_hold(live_res.name, str(new_exp))
			self.assertEqual(ext["reservation"], live_res.name)

			# H10: amend_stay on Held
			am = api.amend_stay(live_res.name, d(10), d(13), confirm_price=1)
			self.assertTrue(am["ok"])

			# H13: check_in on Held still refused with explicit transition error
			with self.assertRaisesRegex(frappe.ValidationError, r"Cannot move reservation from Held to Checked In"):
				api.check_in(live_res.name)

			# H7: confirm valid Held
			conf = api.confirm_pending_reservation(live_res.name)
			self.assertEqual(conf["status"], "Confirmed")
			self.assertIn("deposit_state", conf)

			# H8: cancel Held free inside window
			free_hold = make_reservation(PROP_A, self.rt, d(1), d(2), status="Held", room=self.r2)
			frappe.db.set_value("Reservation", free_hold.name, "hold_expires_on", add_to_date(now_datetime(), minutes=60))
			cxl = api.cancel_reservation(free_hold.name, reason="Guest request")
			self.assertEqual(cxl["fee"], 0.0)
			self.assertTrue(cxl["cancellation_number"])

			# H9: cancel Held with advance refused with KMR-HOLD-003
			paid_hold = make_reservation(PROP_A, self.rt, d(15), d(17), status="Held", room=self.r2)
			frappe.db.set_value(
				"Reservation",
				paid_hold.name,
				{"hold_expires_on": add_to_date(now_datetime(), minutes=60), "advance_paid": 100},
			)
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-HOLD-003"):
				api.cancel_reservation(paid_hold.name, reason="Guest request")

			# H14: confirm_hold_on_advance = 0 keeps Held
			frappe.db.set_value("Property", PROP_A, "confirm_hold_on_advance", 0)
			held_doc = frappe.get_doc("Reservation", paid_hold.name)
			api._confirm_status(held_doc)
			self.assertEqual(frappe.db.get_value("Reservation", paid_hold.name, "status"), "Held")

		def test_r3_p1_tx_aborting_error_propagates_and_alert_resolution_paths(self):
			from kamra import api
			from kamra.reservation_state import expire_holds

			prev_user = frappe.session.user
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- refund setup
			self.addCleanup(frappe.set_user, prev_user)

			frappe.db.set_value("Property", PROP_A, "confirm_hold_on_advance", 0)
			past = add_to_date(now_datetime(), minutes=-20)

			# (a) Alert resolution on extend_hold (bench)
			ext_res = make_reservation(PROP_A, self.rt, d(20), d(22), status="Held", room=self.r1)
			frappe.db.set_value("Reservation", ext_res.name, {"hold_expires_on": past, "advance_paid": 100})
			with patch.object(frappe.local.db, "rollback"):
				expire_holds()
			self.assertTrue(
				frappe.db.exists("Guest Alert", {"reservation": ext_res.name, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")})
			)
			api.extend_hold(ext_res.name, str(add_to_date(now_datetime(), minutes=180)))
			self.assertFalse(
				frappe.db.exists("Guest Alert", {"reservation": ext_res.name, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")})
			)

			# (b) Alert resolution on cancel_reservation (bench)
			cxl_res = make_reservation(PROP_A, self.rt, d(23), d(25), status="Held", room=self.r1)
			frappe.db.set_value("Reservation", cxl_res.name, {"hold_expires_on": past, "advance_paid": 100})
			with patch.object(frappe.local.db, "rollback"):
				expire_holds()
			frappe.db.set_value("Reservation", cxl_res.name, "advance_paid", 0)
			api.cancel_reservation(cxl_res.name, reason="Guest request")
			self.assertFalse(
				frappe.db.exists("Guest Alert", {"reservation": cxl_res.name, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")})
			)

			# (c) Real refund_folio_payment: MariaDB 1020 on Guest Alert.save MUST propagate (never return ok)
			ref_res = make_reservation(PROP_A, self.rt, d(26), d(28), status="Held", room=self.r2)
			adv = api.record_advance(ref_res.name, 100)
			folio_name = adv["folio"]
			frappe.db.set_value("Reservation", ref_res.name, "hold_expires_on", past)
			with patch.object(frappe.local.db, "rollback"):
				expire_holds()
			alert_name = frappe.db.get_value(
				"Guest Alert",
				{"reservation": ref_res.name, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")},
				"name",
			)
			self.assertTrue(alert_name)
			alert_cls = frappe.get_doc("Guest Alert", alert_name).__class__
			err_1020 = frappe.QueryDeadlockError(
				1020, "Record has changed since last read in table 'tabGuest Alert'"
			)
			frappe.db.savepoint("ut_khold_1020_refund")
			try:
				with patch.object(alert_cls, "save", side_effect=err_1020):
					with self.assertRaises(frappe.QueryDeadlockError):
						api.refund_folio_payment(folio_name, 100, "Cash", "Guest refund")
			finally:
				frappe.db.rollback(save_point="ut_khold_1020_refund")

			# Without error, full refund resolves the KMR-HOLD-006 alert cleanly
			res_ok = api.refund_folio_payment(folio_name, 100, "Cash", "Guest refund")
			self.assertTrue(res_ok.get("ok"))
			self.assertFalse(
				frappe.db.exists("Guest Alert", {"reservation": ref_res.name, "alert_code": "KMR-HOLD-006", "status": ("!=", "Resolved")})
			)

			# (d) confirm_pending_reservation propagates MariaDB 1020 from deposit sync
			dep_1020_res = make_reservation(PROP_A, self.rt, d(29), d(31), status="Held", room=self.r2)
			frappe.db.set_value("Reservation", dep_1020_res.name, "hold_expires_on", add_to_date(now_datetime(), minutes=60))
			frappe.db.savepoint("ut_khold_1020_dep")
			try:
				with patch("kamra.deposit.ensure_deposit_for_reservation", side_effect=err_1020):
					with self.assertRaises(frappe.QueryDeadlockError):
						api.confirm_pending_reservation(dep_1020_res.name)
			finally:
				frappe.db.rollback(save_point="ut_khold_1020_dep")
