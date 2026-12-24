"""K-S4 Round 1 regression tests: audited-night void gate on corrections + Finance/Hotel Admin approver lists.

Covers P2-1 and P3-3 with BOTH siteless unit tests (runs via
``python3 -m unittest kamra.tests.test_ks4_audited_void_corrections``)
and real Frappe v16 + MariaDB bench integration tests.
"""

from __future__ import annotations

import datetime as dt
import importlib
import sys
import unittest
from contextlib import contextmanager
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra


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


def _parse_date(val) -> dt.date:
	if isinstance(val, dt.datetime):
		return val.date()
	if isinstance(val, dt.date):
		return val
	return dt.date.fromisoformat(str(val)[:10])


def _add_days(val, days: int) -> dt.date:
	return _parse_date(val) + dt.timedelta(days=int(days))


@contextmanager
def _isolated_modules(stubs: dict[str, ModuleType], reload_names: tuple[str, ...]):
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


def _make_siteless_env(
	*,
	business_date: str = "2031-05-10",
	user: str = "desk@cedarridge.test",
	user_roles: dict[str, list[str]] | None = None,
	corrections_pin_on: bool = False,
	manager_resign_pin_on: bool = True,
	agent_origin: bool = False,
	doa_bridge_active: bool = False,
	can_read_folio: bool = True,
	charges: list[dict] | None = None,
):
	prop = "Cedar Ridge Hotel"
	roles_by_user = user_roles or {
		"desk@cedarridge.test": ["Front Desk"],
		"sysmgr@cedarridge.test": ["System Manager"],
		"finance@cedarridge.test": ["Finance"],
		"admin@cedarridge.test": ["Hotel Admin"],
		"agent@cedarridge.test": ["Kamra Agent"],
	}
	all_staff = [
		{"user": "sysmgr@cedarridge.test", "full_name": "Sam System", "roles": {"System Manager"}, "has_pin": True, "must_reset": False, "locked": False},
		{"user": "finance@cedarridge.test", "full_name": "Nadia Finance", "roles": {"Finance"}, "has_pin": True, "must_reset": False, "locked": False},
		{"user": "admin@cedarridge.test", "full_name": "Grace Admin", "roles": {"Hotel Admin"}, "has_pin": True, "must_reset": False, "locked": False},
	]
	charge_rows = [
		_AttrDict(c)
		for c in (
			charges
			or [
				{
					"name": "FC-AUD-08",
					"folio": "FOL-CR-1",
					"posting_date": "2031-05-08",
					"stay_date": "2031-05-08",
					"charge_type": "Room",
					"description": "Room 201 · 2031-05-08",
					"amount": 400000.0,
					"gst_rate": 0.0,
					"gst_amount": 0.0,
					"tax_as_posted": 0,
					"total": 400000.0,
					"auto_posted": 1,
					"idempotency_key": "room:RES-1:2031-05-08",
					"fixed_charge_key": "",
					"native_pos_order": "",
					"source_ref": "",
					"reversal_of": "",
					"folio_status": "Open",
					"folio_type": "Guest",
					"window_no": 1,
					"payee_type": "Guest",
					"folio_balance": 400000.0,
					"folio_grand_total": 400000.0,
				}
			]
		)
	]
	folio_doc = _AttrDict(
		name="FOL-CR-1",
		property=prop,
		status="Open",
		invoice_number="",
		sales_invoice="",
		reservation="RES-1",
		charges=charge_rows,
		payments=[],
		balance=sum(float(c.get("total") or 0) for c in charge_rows),
	)

	events = {
		"supervisors_for_calls": [],
		"verify_supervisor_calls": [],
		"void_charge_calls": [],
		"waivers": [],
		"savepoints": [],
	}

	frappe_mod = ModuleType("frappe")
	frappe_mod.ValidationError = _ValidationError
	frappe_mod.PermissionError = _PermissionError
	frappe_mod._ = lambda text: text
	frappe_mod._dict = _AttrDict
	frappe_mod.session = SimpleNamespace(user=user)
	frappe_mod.flags = _AttrDict(kamra_agent_origin=agent_origin)
	frappe_mod.local = SimpleNamespace(response={}, message_log=[], form_dict={})
	frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn)
	frappe_mod.get_roles = lambda u=None: list(roles_by_user.get(u or frappe_mod.session.user, []))
	frappe_mod.has_permission = lambda dt_name, ptype="read", doc=None: (can_read_folio if dt_name == "Folio" else True)
	frappe_mod.get_meta = lambda dt_name: SimpleNamespace(has_field=lambda f: False)
	frappe_mod.get_doc = lambda dt_name, name, **kw: folio_doc if dt_name == "Folio" else _AttrDict(name=name, property=prop)

	def _throw(msg, exc=None, title=None):
		raise (exc or _ValidationError)(msg)

	frappe_mod.throw = _throw

	def _db_get_value(dt_name, name, fieldname=None, as_dict=False, for_update=False):
		if dt_name == "Reservation" and fieldname == "status":
			return "Checked In"
		if dt_name == "Property" and fieldname == "require_cashier_pin":
			return 0
		return None

	def _db_sql(query, params=None, as_dict=False):
		if "SELECT DISTINCT" in query and "AS folio" in query:
			return [{"folio": "FOL-CR-1"}]
		return list(charge_rows)

	frappe_mod.db = SimpleNamespace(
		get_value=_db_get_value,
		exists=lambda dt_name, filters=None: False,
		sql=_db_sql,
	)

	utils_mod = ModuleType("frappe.utils")
	utils_mod.add_days = _add_days
	utils_mod.cint = lambda v: int(float(v or 0))
	utils_mod.flt = lambda v: float(v or 0)
	utils_mod.getdate = _parse_date
	utils_mod.nowdate = lambda: business_date
	frappe_mod.utils = utils_mod

	bd_mod = ModuleType("kamra.business_date")
	bd_mod.get_business_date = lambda p: business_date

	ledger_mod = ModuleType("kamra.ledger")
	ledger_mod._currency_places = lambda p: 0
	ledger_mod._money = lambda v: Decimal(str(v or 0))
	ledger_mod._parse_currency_amount = lambda v, places: Decimal(str(v or 0))
	ledger_mod._round_currency = lambda v, p: round(float(v), p) if p else round(float(v))
	ledger_mod._settlement_places = lambda p, amt: p
	ledger_mod._format_currency_amount = lambda p, amt: f"UGX {float(amt):,.0f}"
	ledger_mod.list_reason_codes = lambda cat: [
		_AttrDict(name="VOID-ERR", category=cat, description="Posting error", requires_supervisor=0),
	]
	ledger_mod.original_payment_credit = lambda f, row: None
	ledger_mod.require_reason = lambda cat, code, note, **kw: f"{code}: {note}"
	ledger_mod.home_currency = lambda p: "UGX"
	ledger_mod.record_payment_ledger = lambda *a, **kw: None

	folio_mod = ModuleType("kamra.folio")
	folio_mod.NOT_VOIDED = "1=1"
	folio_mod.sales_invoice_field = lambda: []
	folio_mod._line_tax = lambda c, amt: Decimal(str(c.get("gst_amount") or 0))
	folio_mod.settlement_balance = lambda d: float(d.get("balance") or 0)
	folio_mod._recalculate = lambda d: None
	folio_mod.reconcile_reservation_advance = lambda *a, **kw: None

	@contextmanager
	def _payment_savepoint():
		events["savepoints"].append("enter")
		yield

	folio_mod.payment_savepoint = _payment_savepoint

	def _void_charge(folio_name, charge_row, reason="", *, correction=None, approver=None, strict_log=False):
		events["void_charge_calls"].append(
			{
				"folio": folio_name,
				"charge_row": charge_row,
				"reason": reason,
				"correction": dict(correction or {}),
				"approver": approver,
				"strict_log": strict_log,
			}
		)
		return {"folio": folio_name, "reversal": f"REV-{charge_row}", "balance": 0}

	folio_mod.void_charge = _void_charge

	def _void_charges(*a, **kw):
		raise AssertionError("A room night without included elements must void as a single charge.")

	folio_mod.void_charges = _void_charges

	# These folios carry no package, so no charge belongs to an inclusive bundle.
	pkg_mod = ModuleType("kamra.packages")
	pkg_mod.folio_package_inclusion_maps = lambda doc, *a, **kw: ("Inclusive", {}, {}, {})

	pt_mod = ModuleType("kamra.payment_transfers")
	pt_mod._remaining_transferable = lambda d, r: Decimal(0)

	ap_mod = ModuleType("kamra.approval_policy")
	ap_mod.is_agent_origin = lambda: agent_origin

	def _gate(p, control, *, legacy_required, amount_home=None, company=None):
		if not legacy_required:
			return _AttrDict(control=control, required=False, waived=False, policy_state=None, reason="not_needed")
		if agent_origin:
			return _AttrDict(control=control, required=True, waived=False, policy_state=None, reason="agent_origin")
		on = manager_resign_pin_on if control == "manager_resign" else corrections_pin_on
		if on:
			return _AttrDict(control=control, required=True, waived=False, policy_state=None, reason="policy_on")
		return _AttrDict(control=control, required=False, waived=True, policy_state="pin_bypassed_by_property_policy", reason="policy_off")

	def _record_waiver(g, **kw):
		events["waivers"].append({"gate": g, **kw})
		return "AAL-WAIVER-1"

	ap_mod.gate = _gate
	ap_mod.record_waiver = _record_waiver

	authz_mod = ModuleType("kamra.authz")
	authz_mod.SUPERVISOR_ROLES = ("Finance", "Hotel Admin", "System Manager")
	authz_mod.require_cashier_pin = lambda p, pin: None
	authz_mod.doa_floor_bridge_active = lambda: doa_bridge_active

	def _supervisors_for(p, roles=authz_mod.SUPERVISOR_ROLES, exclude=None, *, include_pin_status=False, apply_floor_role_policy=True):
		events["supervisors_for_calls"].append(
			{
				"property": p,
				"roles": tuple(roles),
				"exclude": exclude,
				"include_pin_status": include_pin_status,
				"apply_floor_role_policy": apply_floor_role_policy,
			}
		)
		excl = set()
		if isinstance(exclude, str) and exclude:
			excl.add(exclude.casefold())
		elif exclude:
			excl.update(str(x).casefold() for x in exclude if x)
		role_set = set(roles)
		out = []
		for s in all_staff:
			if s["user"].casefold() in excl:
				continue
			if not (s["roles"] & role_set):
				continue
			row = {"user": s["user"], "full_name": s["full_name"]}
			if include_pin_status:
				row.update(has_pin=s["has_pin"], must_reset=s["must_reset"], locked=s["locked"])
			out.append(row)
		return out

	def _verify_supervisor(p, sup_user, sup_pin, roles=authz_mod.SUPERVISOR_ROLES, requester=None, **kw):
		events["verify_supervisor_calls"].append(
			{"property": p, "supervisor": sup_user, "pin": sup_pin, "roles": tuple(roles), "requester": requester}
		)
		if not sup_user:
			raise _PermissionError("SUPERVISOR_REQUIRED")
		if str(sup_pin) != "4321":
			raise _ValidationError("Wrong cashier PIN.")
		return sup_user

	authz_mod.supervisors_for = _supervisors_for
	authz_mod.verify_supervisor = _verify_supervisor

	api_mod = ModuleType("kamra.api")
	api_mod._refund_folio_payment = lambda *a, **kw: {}
	api_mod._lock_folio_scope = lambda *a, **kw: None

	cashier_mod = ModuleType("kamra.cashier")
	cashier_mod.authorized_posting_mode = lambda *a, **kw: None
	cashier_mod.record_cashier_txn = lambda *a, **kw: None
	cashier_mod.require_open_session = lambda *a, **kw: None

	loc_mod = ModuleType("kamra.localization")
	loc_mod.assert_payment_mode = lambda *a, **kw: None
	loc_mod.takes_currency = lambda *a: False

	pricing_mod = ModuleType("kamra.pricing")
	pricing_mod._minor_unit = lambda c: 0

	stubs = {
		"frappe": frappe_mod,
		"frappe.utils": utils_mod,
		"kamra.business_date": bd_mod,
		"kamra.ledger": ledger_mod,
		"kamra.folio": folio_mod,
		"kamra.packages": pkg_mod,
		"kamra.payment_transfers": pt_mod,
		"kamra.approval_policy": ap_mod,
		"kamra.authz": authz_mod,
		"kamra.api": api_mod,
		"kamra.cashier": cashier_mod,
		"kamra.localization": loc_mod,
		"kamra.pricing": pricing_mod,
	}
	return frappe_mod, folio_doc, events, stubs


class TestKS4AuditedVoidCorrectionsSiteless(unittest.TestCase):
	"""Siteless unit tests for P2-1 and P3-3."""

	def test_p2_1_correction_options_marks_audited_night_and_ignores_corrections_waiver(self):
		_, folio_doc, _, stubs = _make_siteless_env(
			user="desk@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=True,
		)
		with _isolated_modules(stubs, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			out = corr.options(folio_doc, "FC-AUD-08")

		self.assertTrue(out.get("audited_night"), "Audited room night must set audited_night=True")
		self.assertEqual(out.get("audited_night_date"), "2031-05-08")
		self.assertEqual(out.get("approval_control"), "manager_resign")
		self.assertFalse(out.get("approval_waived_by_policy"), "Generic corrections waiver must not waive manager_resign")
		self.assertTrue(out["requires_supervisor"])
		self.assertEqual(out["actions"][0]["requires"], ["supervisor_user", "supervisor_pin"])
		aud_users = {s["user"] for s in (out.get("audited_supervisors") or [])}
		self.assertEqual(aud_users, {"finance@cedarridge.test", "admin@cedarridge.test"})
		self.assertNotIn("sysmgr@cedarridge.test", aud_users)

	def test_p2_1_correction_options_same_day_night_not_audited(self):
		same_day_charge = {
			"name": "FC-TODAY-10",
			"folio": "FOL-CR-1",
			"posting_date": "2031-05-10",
			"stay_date": "2031-05-10",
			"charge_type": "Room",
			"description": "Room 201 · 2031-05-10",
			"amount": 400000.0,
			"gst_rate": 0.0,
			"gst_amount": 0.0,
			"tax_as_posted": 0,
			"total": 400000.0,
			"auto_posted": 1,
			"reversal_of": "",
		}
		_, folio_doc, _, stubs = _make_siteless_env(
			user="desk@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=True,
			charges=[same_day_charge],
		)
		with _isolated_modules(stubs, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			out = corr.options(folio_doc, "FC-TODAY-10")

		self.assertIs(out.get("audited_night"), False)
		self.assertIsNone(out.get("audited_night_date"))
		self.assertEqual(out.get("audited_supervisors"), [])
		self.assertEqual(out["actions"][0]["requires"], [])

	def test_p2_1_correct_refuses_desk_sysmgr_and_agent_on_audited_night_even_when_corrections_waived(self):
		# 1. Front Desk without supervisor -> KMR-STAY-002 (never bypassed by corrections waiver!)
		_, _, events, stubs = _make_siteless_env(
			user="desk@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=True,
		)
		with _isolated_modules(stubs, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-002"):
				corr.correct("FOL-CR-1", "FC-AUD-08", "void_charge", "VOID-ERR", "Desk try", "k-1", None, None, None, None, None)
		self.assertEqual(events["void_charge_calls"], [])

		# 2. Front Desk with System Manager-only supervisor + valid PIN -> KMR-STAY-002!
		_, _, events2, stubs2 = _make_siteless_env(
			user="desk@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=True,
		)
		with _isolated_modules(stubs2, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-002"):
				corr.correct(
					"FOL-CR-1", "FC-AUD-08", "void_charge", "VOID-ERR", "Sysmgr try", "k-2",
					None, "sysmgr@cedarridge.test", "4321", None, None,
				)
		self.assertEqual(events2["void_charge_calls"], [])

		# 3. Agent origin -> KMR-STAY-002!
		_, _, events3, stubs3 = _make_siteless_env(
			user="finance@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=False,
			agent_origin=True,
		)
		with _isolated_modules(stubs3, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-002"):
				corr.correct(
					"FOL-CR-1", "FC-AUD-08", "void_charge", "VOID-ERR", "Agent try", "k-3",
					None, "finance@cedarridge.test", "4321", None, None,
				)
		self.assertEqual(events3["void_charge_calls"], [])

		# 4. Finance with valid PIN -> allowed, passes approver + strict_log=True + correction_approved_by
		_, _, events4, stubs4 = _make_siteless_env(
			user="desk@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=True,
		)
		with _isolated_modules(stubs4, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			corr.correct(
				"FOL-CR-1", "FC-AUD-08", "void_charge", "VOID-ERR", "Finance approved", "k-4",
				None, "finance@cedarridge.test", "4321", None, None,
			)
		self.assertEqual(len(events4["void_charge_calls"]), 1)
		vc = events4["void_charge_calls"][0]
		self.assertEqual(vc["approver"], "finance@cedarridge.test")
		self.assertTrue(vc["strict_log"])
		self.assertEqual(vc["correction"]["correction_approved_by"], "finance@cedarridge.test")

	def test_p2_1_correct_audited_night_manager_resign_waived_records_waiver_for_finance_and_blocks_desk(self):
		# Front Desk still refused with KMR-STAY-002 even when manager_resign is OFF
		_, folio_doc, events_desk, stubs_desk = _make_siteless_env(
			user="desk@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=False,
		)
		with _isolated_modules(stubs_desk, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			opts = corr.options(folio_doc, "FC-AUD-08")
			self.assertEqual(opts["actions"][0]["requires"], ["supervisor_user", "supervisor_pin"])
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-002"):
				corr.correct("FOL-CR-1", "FC-AUD-08", "void_charge", "VOID-ERR", "Desk no pin", "k-w1", None, None, None, None, None)
		self.assertEqual(events_desk["void_charge_calls"], [])

		# Finance caller allowed without PIN when manager_resign is OFF -> waiver recorded + strict_log=True
		_, folio_doc_fin, events_fin, stubs_fin = _make_siteless_env(
			user="finance@cedarridge.test",
			corrections_pin_on=False,
			manager_resign_pin_on=False,
		)
		with _isolated_modules(stubs_fin, ("kamra.stay_window", "kamra.corrections")) as mods:
			corr = mods["kamra.corrections"]
			opts_fin = corr.options(folio_doc_fin, "FC-AUD-08")
			self.assertEqual(opts_fin["actions"][0]["requires"], [])
			self.assertTrue(opts_fin["approval_waived_by_policy"])
			corr.correct("FOL-CR-1", "FC-AUD-08", "void_charge", "VOID-ERR", "Finance waived", "k-w2", None, None, None, None, None)
		self.assertEqual(len(events_fin["waivers"]), 1)
		self.assertEqual(events_fin["waivers"][0]["gate"]["control"], "manager_resign")
		self.assertEqual(len(events_fin["void_charge_calls"]), 1)
		self.assertEqual(events_fin["void_charge_calls"][0]["approver"], "finance@cedarridge.test")
		self.assertTrue(events_fin["void_charge_calls"][0]["strict_log"])

	def test_p3_3_audited_approvers_for_and_plan_redaction(self):
		# Local mode (DoA bridge inactive): includes Finance caller, excludes System Manager-only
		_, _, events_local, stubs_local = _make_siteless_env(
			user="finance@cedarridge.test",
			doa_bridge_active=False,
		)
		with _isolated_modules(stubs_local, ("kamra.stay_window",)) as mods:
			sw = mods["kamra.stay_window"]
			self.assertTrue(hasattr(sw, "audited_approvers_for"), "stay_window.audited_approvers_for must exist")
			approvers = sw.audited_approvers_for("Cedar Ridge Hotel", caller="finance@cedarridge.test")
			self.assertEqual({a["user"] for a in approvers}, {"finance@cedarridge.test", "admin@cedarridge.test"})
			self.assertEqual(events_local["supervisors_for_calls"][-1]["roles"], ("Finance", "Hotel Admin"))
			self.assertFalse(events_local["supervisors_for_calls"][-1]["apply_floor_role_policy"])
			self.assertTrue(events_local["supervisors_for_calls"][-1]["include_pin_status"])

			res = _AttrDict(name="RES-1", property="Cedar Ridge Hotel", status="Checked In",
			                check_in_date="2031-05-08", check_out_date="2031-05-11")
			p = sw.plan(res, "2031-05-09", "2031-05-11")
			self.assertIsNotNone(p)
			self.assertEqual({a["user"] for a in (p.get("audited_supervisors") or [])},
			                 {"finance@cedarridge.test", "admin@cedarridge.test"})

		# DoA bridge active: excludes caller because DoA floor bridge forbids self-signoff
		_, _, events_doa, stubs_doa = _make_siteless_env(
			user="finance@cedarridge.test",
			doa_bridge_active=True,
		)
		with _isolated_modules(stubs_doa, ("kamra.stay_window",)) as mods:
			sw = mods["kamra.stay_window"]
			approvers_doa = sw.audited_approvers_for("Cedar Ridge Hotel", caller="finance@cedarridge.test")
			self.assertEqual({a["user"] for a in approvers_doa}, {"admin@cedarridge.test"})
			self.assertEqual(events_doa["supervisors_for_calls"][-1]["exclude"], "finance@cedarridge.test")

		# Redacted caller: redact_plan_for_caller must NOT leak audited_supervisors
		_, _, _, stubs_red = _make_siteless_env(
			user="desk@cedarridge.test",
			can_read_folio=False,
		)
		with _isolated_modules(stubs_red, ("kamra.stay_window",)) as mods:
			sw = mods["kamra.stay_window"]
			res = _AttrDict(name="RES-1", property="Cedar Ridge Hotel", status="Checked In",
			                check_in_date="2031-05-08", check_out_date="2031-05-11")
			p = sw.plan(res, "2031-05-09", "2031-05-11")
			red = sw.redact_plan_for_caller(p)
			self.assertTrue(red.get("redacted"))
			self.assertEqual(red.get("audited_supervisors") or [], [])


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
	PROP = "UT KS4 Audited Void Hotel"
	DESK = "ks4-r1-desk@cedarridge.test"
	SYSMGR = "ks4-r1-sysmgr@cedarridge.test"
	FINANCE = "ks4-r1-finance@cedarridge.test"
	ADMIN_USER = "ks4-r1-admin@cedarridge.test"
	_MODULES = ("kamra.folio", "kamra.business_date", "kamra.ledger", "kamra.checkout", "kamra.api")

	class TestKS4AuditedVoidCorrectionsBench(AuditTestCase):
		properties = (PROP,)

		def setUp(self):
			super().setUp()
			from kamra import authz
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
			self.room = make_room(PROP, self.rt, "301")
			self.room2 = make_room(PROP, self.rt, "302")
			for user, role in (
				(DESK, "Front Desk"),
				(SYSMGR, "System Manager"),
				(FINANCE, "Finance"),
				(ADMIN_USER, "Hotel Admin"),
			):
				ensure_user(user, [role])
				_bench_frappe.db.delete("Cashier PIN", {"name": user})
				_bench_frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": "4321"}).insert(ignore_permissions=True)
				with authz._pin_attempt_connection() as adb:
					adb.delete(authz._PIN_ATTEMPT_DOCTYPE, {"name": authz._pin_attempt_name(user, "pin")})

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

		def test_bench_p2_1_correct_folio_payment_enforces_audited_void_and_exposes_business_date(self):
			from kamra import api, authz
			from kamra import folio as folio_mod
			from kamra.settings import clear_cache, write_kv

			self._set_business_date(d(-1))
			res = make_reservation(PROP, self.rt, d(-1), d(2), status="Checked In", room=self.room)
			folio_mod.post_room_night(res, d(-1))
			folio_name = guest_folio(res.name)
			audited_row = _bench_frappe.db.get_value(
				"Folio Charge", {"parent": folio_name, "charge_type": "Room", "stay_date": d(-1)}, "name"
			)

			# Advance property business date to TODAY; waive generic corrections approval while keeping manager_resign ON
			self._set_business_date(TODAY)
			write_kv(PROP, "approval_pin_corrections", 0)
			write_kv(PROP, "approval_pin_manager_resign", 1)
			clear_cache(PROP)

			# folio_invoice must expose authoritative property business_date (not server nowdate/document.date)
			inv = self._as_user(DESK, api.folio_invoice, folio_name)
			self.assertEqual(inv.get("business_date"), TODAY)

			# payment_correction_options must report audited_night=True and Finance/Hotel Admin ONLY
			opts = self._as_user(DESK, api.payment_correction_options, folio_name, audited_row)
			self.assertTrue(opts.get("audited_night"))
			self.assertEqual(opts.get("audited_night_date"), d(-1))
			self.assertEqual(opts.get("approval_control"), "manager_resign")
			self.assertFalse(opts.get("approval_waived_by_policy"))
			self.assertEqual(opts["actions"][0]["requires"], ["supervisor_user", "supervisor_pin"])
			aud_users = {s["user"] for s in (opts.get("audited_supervisors") or [])}
			self.assertIn(FINANCE, aud_users)
			self.assertIn(ADMIN_USER, aud_users)
			self.assertNotIn(SYSMGR, aud_users)
			self.assertNotIn("Administrator", aud_users)

			# Front Desk without supervisor -> KMR-STAY-002 (NOT bypassed by waived corrections!)
			with self.assertRaisesRegex(_bench_frappe.ValidationError, "KMR-STAY-002"):
				self._as_user(
					DESK, api.correct_folio_payment, folio_name, audited_row,
					action_type="void_charge", reason_code="VOID-DUP", reason_note="Desk bypass attempt",
					idempotency_key="idem-1",
				)

			# Front Desk with System Manager-only supervisor + valid PIN -> KMR-STAY-002!
			with self.assertRaisesRegex(_bench_frappe.ValidationError, "KMR-STAY-002"):
				self._as_user(
					DESK, api.correct_folio_payment, folio_name, audited_row,
					action_type="void_charge", reason_code="VOID-DUP", reason_note="Sysmgr bypass attempt",
					idempotency_key="idem-2",
					supervisor_user=SYSMGR, supervisor_pin="4321",
				)

			# Wrong Finance supervisor PIN -> raises wrong PIN AND persists failed PIN attempt counter
			with self.assertRaises(_bench_frappe.ValidationError):
				self._as_user(
					DESK, api.correct_folio_payment, folio_name, audited_row,
					action_type="void_charge", reason_code="VOID-DUP", reason_note="Wrong pin attempt",
					idempotency_key="idem-3",
					supervisor_user=FINANCE, supervisor_pin="9999",
				)
			attempt_key = authz._pin_attempt_name(FINANCE, "pin")
			with authz._pin_attempt_connection() as adb:
				attempts = adb.get_value(authz._PIN_ATTEMPT_DOCTYPE, attempt_key, "attempts")
			self.assertGreaterEqual(int(attempts or 0), 1)

			# Valid Finance supervisor PIN -> voids audited night cleanly with correction_approved_by + strict log
			self._as_user(
				DESK, api.correct_folio_payment, folio_name, audited_row,
				action_type="void_charge", reason_code="VOID-DUP", reason_note="Finance signed audited void",
				idempotency_key="idem-4",
				supervisor_user=FINANCE, supervisor_pin="4321",
			)
			rev = _bench_frappe.db.get_value(
				"Folio Charge",
				{"parent": folio_name, "reversal_of": audited_row},
				["name", "correction_approved_by"],
				as_dict=True,
			)
			self.assertIsNotNone(rev)
			self.assertEqual(rev.correction_approved_by, FINANCE)
			logs = _bench_frappe.get_all(
				"Agent Action Log",
				filters={"action_type": "void_charge", "reference_name": folio_name, "approver": FINANCE},
				pluck="name",
			)
			self.assertGreaterEqual(len(logs), 1)

		def test_bench_p2_1_audited_void_manager_resign_waiver_via_correct_folio_payment(self):
			from kamra import api
			from kamra import folio as folio_mod
			from kamra.settings import clear_cache, write_kv

			self._set_business_date(d(-1))
			res = make_reservation(PROP, self.rt, d(-1), d(2), status="Checked In", room=self.room)
			folio_mod.post_room_night(res, d(-1))
			folio_name = guest_folio(res.name)
			audited_row = _bench_frappe.db.get_value(
				"Folio Charge", {"parent": folio_name, "charge_type": "Room", "stay_date": d(-1)}, "name"
			)

			self._set_business_date(TODAY)
			write_kv(PROP, "approval_pin_corrections", 0)
			write_kv(PROP, "approval_pin_manager_resign", 0)
			clear_cache(PROP)

			# Front Desk still refused with KMR-STAY-002 even when manager_resign is OFF
			opts_desk = self._as_user(DESK, api.payment_correction_options, folio_name, audited_row)
			self.assertEqual(opts_desk["actions"][0]["requires"], ["supervisor_user", "supervisor_pin"])
			with self.assertRaisesRegex(_bench_frappe.ValidationError, "KMR-STAY-002"):
				self._as_user(
					DESK, api.correct_folio_payment, folio_name, audited_row,
					action_type="void_charge", reason_code="VOID-DUP", reason_note="Desk waived attempt",
					idempotency_key="idem-5",
				)

			# Finance allowed without supervisor PIN -> records manager_resign waiver and voids cleanly
			opts_fin = self._as_user(FINANCE, api.payment_correction_options, folio_name, audited_row)
			self.assertEqual(opts_fin["actions"][0]["requires"], [])
			self.assertTrue(opts_fin["approval_waived_by_policy"])
			self._as_user(
				FINANCE, api.correct_folio_payment, folio_name, audited_row,
				action_type="void_charge", reason_code="VOID-DUP", reason_note="Finance waived audited void",
				idempotency_key="idem-6",
			)
			waiver_logs = _bench_frappe.get_all(
				"Agent Action Log",
				filters={"action_type": "approval_waived_by_policy", "reference_name": folio_name},
				pluck="name",
			)
			self.assertGreaterEqual(len(waiver_logs), 1)
			rev = _bench_frappe.db.get_value(
				"Folio Charge",
				{"parent": folio_name, "reversal_of": audited_row},
				["name", "correction_approved_by"],
				as_dict=True,
			)
			self.assertIsNotNone(rev)
			self.assertEqual(rev.correction_approved_by, FINANCE)

		def test_bench_p3_3_audited_supervisors_in_previews_exclude_system_manager(self):
			from kamra import api, ledger, stay_window
			from kamra import folio as folio_mod

			self._set_business_date(d(-2))
			out = api.create_group_with_rooming_list(
				PROP,
				"UT KS4 R1 Group",
				d(-2),
				d(1),
				[{"room_type": self.rt, "rooms_blocked": 2}],
				[
					{"room_type": self.rt, "guest_name": "Group Guest A"},
					{"room_type": self.rt, "guest_name": "Group Guest B"},
				],
			)
			gb_name = out["group_booking"]
			r1, r2 = out["created"][:2]
			_bench_frappe.db.set_value("Reservation", r1, {"room": self.room, "status": "Checked In"})
			_bench_frappe.db.set_value("Reservation", r2, {"room": self.room2, "status": "Checked In"})
			res1 = _bench_frappe.get_doc("Reservation", r1)
			folio_mod.post_room_night(res1, d(-2))
			self._set_business_date(d(-1))
			folio_mod.post_room_night(res1, d(-1))

			# Roll business date to TODAY so d(-1) is audited
			self._set_business_date(TODAY)

			# 1. stay_window.audited_approvers_for includes self (Finance) when DoA bridge off, excludes System Manager
			local_sups = {u["user"] for u in stay_window.audited_approvers_for(PROP, caller=FINANCE)}
			self.assertIn(FINANCE, local_sups)
			self.assertIn(ADMIN_USER, local_sups)
			self.assertNotIn(SYSMGR, local_sups)

			# 2. amend_stay_preview shortening check_out to d(-1) returns Finance/Hotel Admin ONLY in audited_supervisors
			apv = self._as_user(DESK, api.amend_stay_preview, r1, d(-2), d(-1))
			bn_users = {u["user"] for u in (apv["billed_nights"].get("audited_supervisors") or [])}
			self.assertIn(FINANCE, bn_users)
			self.assertIn(ADMIN_USER, bn_users)
			self.assertNotIn(SYSMGR, bn_users)

			# 3. group_amend_preview returns top-level audited_supervisors with Finance/Hotel Admin ONLY
			gpv = self._as_user(DESK, api.group_amend_preview, gb_name, d(-2), d(-1))
			self.assertTrue(gpv["has_audited"])
			grp_users = {u["user"] for u in (gpv.get("audited_supervisors") or [])}
			self.assertIn(FINANCE, grp_users)
			self.assertIn(ADMIN_USER, grp_users)
			self.assertNotIn(SYSMGR, grp_users)

			# 4. reverse_unused_nights(dry_run=1) for an audited orphan returns audited_supervisors
			_bench_frappe.db.set_value("Reservation", r1, "check_out_date", d(-1))
			dry = self._as_user(DESK, ledger.reverse_unused_nights, r1, dry_run=1)
			dry_users = {u["user"] for u in ((dry.get("billed_nights") or {}).get("audited_supervisors") or [])}
			self.assertIn(FINANCE, dry_users)
			self.assertIn(ADMIN_USER, dry_users)
			self.assertNotIn(SYSMGR, dry_users)


if __name__ == "__main__":
	unittest.main()
