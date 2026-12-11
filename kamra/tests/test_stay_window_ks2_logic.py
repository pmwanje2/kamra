"""Siteless unit tests for K-S2 shares, groups, OTA hold, audited sign-off, and ERP credit notes.

Runs directly via ``python3 -m unittest kamra.tests.test_stay_window_ks2_logic``
without requiring a Frappe bench.
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import importlib
import inspect
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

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


class _DeadlockError(Exception):
	pass


def _parse_date(val) -> dt.date:
	if isinstance(val, dt.datetime):
		return val.date()
	if isinstance(val, dt.date):
		return val
	return dt.date.fromisoformat(str(val)[:10])


def _add_days(val, days: int) -> dt.date:
	return _parse_date(val) + dt.timedelta(days=int(days))


def _row(**overrides):
	base = {
		"name": "FC-001",
		"folio": "FOLIO-0001",
		"posting_date": "2031-03-10",
		"stay_date": "2031-03-12",
		"charge_type": "Room",
		"transaction_code": "1000",
		"description": "Room Night",
		"amount": 400000,
		"gst_rate": 0,
		"gst_amount": 0,
		"tax_as_posted": 0,
		"total": 400000,
		"auto_posted": 1,
		"idempotency_key": "",
		"fixed_charge_key": "",
		"native_pos_order": "",
		"source_ref": "",
		"share_room": "",
		"share_group": "",
		"share_snapshot": "",
		"line_reservation": "RES-001",
		"idx": 1,
		"folio_status": "Open",
		"folio_type": "Guest",
		"window_no": 1,
		"payee_type": "Guest",
		"payee_company": "",
		"payee_agent": "",
		"guest": "GUEST-1",
		"guest_name": "Nadia Mensah",
		"invoice_number": "",
		"sales_invoice": "",
		"folio_balance": 400000,
		"folio_grand_total": 400000,
		"folio_property": "Crescent Bay",
		"folio_reservation": "RES-001",
	}
	base.update(overrides)
	return _AttrDict(base)


def _load_env(
	*,
	sql_rows_by_res=None,
	other_folio_rows_by_folio=None,
	other_reservations=None,
	share_members=None,
	has_posted_share=False,
	business_date="2031-03-12",
	places=0,
	user="desk@harbourview.test",
	user_roles=None,
	can_read_folio=True,
	can_read_sales_invoice=True,
	agent_origin=False,
	manager_resign_on=True,
	verify_supervisor_fn=None,
	credit_positions=None,
	has_sales_invoice=False,
):
	user_roles = user_roles or {"desk@harbourview.test": ["Front Desk"], "fin@harbourview.test": ["Finance"]}
	sql_rows_by_res = sql_rows_by_res or {}
	other_folio_rows_by_folio = other_folio_rows_by_folio or {}
	other_reservations = dict(other_reservations or {})
	for rows_list in other_folio_rows_by_folio.values():
		for row in rows_list:
			rname = row.get("other_reservation") or row.get("line_reservation")
			if rname and rname not in other_reservations:
				other_reservations[rname] = {
					"name": rname,
					"check_in_date": row.get("other_check_in_date"),
					"check_out_date": row.get("other_check_out_date"),
					"status": row.get("other_status", "Checked In"),
				}
	waivers = []
	logs = []
	voided_calls = []
	credit_position_calls = []
	sql_queries = []
	log_errors = []

	frappe = ModuleType("frappe")
	frappe.ValidationError = _ValidationError
	frappe.PermissionError = _PermissionError
	frappe.QueryDeadlockError = _DeadlockError
	frappe._ = lambda text: text
	frappe._dict = _AttrDict
	frappe.session = SimpleNamespace(user=user)
	frappe.flags = _AttrDict()
	frappe.local = SimpleNamespace(response={})
	frappe.whitelist = lambda *a, **kw: (lambda fn: fn)
	frappe.clear_messages = lambda: None
	frappe.log_error = lambda *a, **kw: log_errors.append((a, kw))

	def _throw(msg, exc=None, title=None):
		raise (exc or _ValidationError)(msg)

	frappe.throw = _throw

	def _has_permission(doctype, ptype="read", doc=None, user=None):
		if doctype == "Folio":
			return can_read_folio(doc) if callable(can_read_folio) else bool(can_read_folio)
		if doctype == "Sales Invoice":
			return (
				can_read_sales_invoice(user)
				if callable(can_read_sales_invoice)
				else bool(can_read_sales_invoice)
			)
		return True

	frappe.has_permission = _has_permission
	frappe.get_roles = lambda u=None: list(user_roles.get(u or frappe.session.user, []))
	frappe.get_meta = lambda dt: SimpleNamespace(
		has_field=lambda f: (dt == "Folio" and f == "sales_invoice" and has_sales_invoice)
	)
	frappe.get_doc = lambda dt, name, for_update=False: _AttrDict(
		doctype=dt, name=name, property="Crescent Bay", charges=[], grand_total=400000, balance=400000
	)

	def _sql(query, params=None, as_dict=False):
		params = params or {}
		sql_queries.append((query, dict(params)))
		if "SELECT DISTINCT fc.parent AS folio" in query:
			res_param = params.get("res")
			res_list = params.get("res_list") or ([res_param] if res_param else [])
			folios = set()
			for r in res_list:
				for row in sql_rows_by_res.get(r, []):
					folios.add(row["folio"])
			return [{"folio": f} for f in sorted(folios)]
		if "FROM `tabReservation`" in query and "names" in params:
			wanted = set(params["names"] or ())
			return [
				dict(meta)
				for rname, meta in sorted(other_reservations.items())
				if rname in wanted
			]
		if "tabFolio Charge" in query and "folio" in params:
			exclude_res = params.get("exclude_res")
			out = []
			for row in other_folio_rows_by_folio.get(params["folio"], []):
				rname = row.get("other_reservation") or row.get("line_reservation")
				if exclude_res and rname == exclude_res:
					continue
				enriched = dict(row)
				if "line_reservation" not in enriched and rname:
					enriched["line_reservation"] = rname
				out.append(enriched)
			return out
		if "res_list" in params:
			out = []
			for r in params["res_list"]:
				out.extend(sql_rows_by_res.get(r, []))
			return out
		return list(sql_rows_by_res.get(params.get("res"), []))

	frappe.db = SimpleNamespace(
		sql=_sql,
		get_value=lambda dt, name, fn=None, as_dict=False, for_update=False: (
			0 if (dt == "Property" and fn == "require_cashier_pin") else None
		),
		exists=lambda dt, name=None: (dt == "DocType" and name == "Sales Invoice" and has_sales_invoice),
	)

	utils = ModuleType("frappe.utils")
	utils.add_days = _add_days
	utils.cint = lambda v: int(v or 0)
	utils.flt = lambda v: float(v or 0)
	utils.getdate = _parse_date
	utils.nowdate = lambda: business_date
	utils.date_diff = lambda a, b: (_parse_date(a) - _parse_date(b)).days
	frappe.utils = utils

	bd_mod = ModuleType("kamra.business_date")
	bd_mod.get_business_date = lambda prop: business_date

	ledger_mod = ModuleType("kamra.ledger")
	ledger_mod._currency_places = lambda prop: places
	ledger_mod._round_currency = lambda val, p: round(float(val), p) if p else round(float(val))
	ledger_mod._format_currency_amount = lambda prop, amt: f"UGX {float(amt):,.0f}"

	folio_mod = ModuleType("kamra.folio")
	folio_mod.NOT_VOIDED = "(IFNULL(fc.reversal_of, '') = '')"
	folio_mod.sales_invoice_field = lambda: (["sales_invoice"] if has_sales_invoice else [])
	folio_mod._line_tax = lambda c, amt: Decimal(str(c.get("gst_amount") or 0)) if c.get("tax_as_posted") else amt * Decimal(str(c.get("gst_rate") or 0)) / Decimal(100)

	def _void_charges(folio_doc, rows, reason, **kw):
		voided_calls.append((folio_doc.name, list(rows), reason))
		return {"reversals": [{"original": r, "reversal": f"REV-{r}"} for r in rows]}

	folio_mod.void_charges = _void_charges
	def _credit_note_positions(folios, prop, *, read_note_numbers=True, **kw):
		credit_position_calls.append({"read_note_numbers": read_note_numbers, **kw})
		return [
			(credit_positions or {}).get(f.get("name") or f.get("folio"), {
				"sales_invoice": f.get("sales_invoice"),
				"credited_amount": 0.0,
				"credit_notes": [],
				"settlement_balance": float(f.get("balance") or 0),
				"net_collectible_balance": float(f.get("balance") or 0),
				"credit_status": None,
			})
			for f in folios
		]

	folio_mod.credit_note_positions = _credit_note_positions

	ap_mod = ModuleType("kamra.approval_policy")
	ap_mod.is_agent_origin = lambda: agent_origin

	def _gate(prop, control, *, legacy_required=True, amount_home=None, company=None):
		if agent_origin:
			return SimpleNamespace(control=control, required=True, waived=False, policy_state=None, reason="agent_origin")
		if manager_resign_on:
			return SimpleNamespace(control=control, required=True, waived=False, policy_state=None, reason="policy_on")
		return SimpleNamespace(
			control=control, required=False, waived=True,
			policy_state="pin_bypassed_by_property_policy", reason="policy_off",
		)

	ap_mod.gate = _gate
	ap_mod.record_waiver = lambda g, **kw: waivers.append((g, kw)) or "LOG-WAIVER-1"

	authz_mod = ModuleType("kamra.authz")
	if verify_supervisor_fn is None:
		def _verify(prop, sup, pin, **kw):
			if pin != "4321":
				raise _ValidationError("Wrong PIN")
			return sup
		verify_supervisor_fn = _verify
	authz_mod.verify_supervisor = verify_supervisor_fn

	api_mod = ModuleType("kamra.api")
	api_mod._lock_folio_scope = lambda *args, **kwargs: None
	api_mod._can_approve_charged_nights = lambda u: bool({"Finance", "Hotel Admin"}.intersection(frappe.get_roles(u)))

	res_mod = ModuleType("kamra.kamra.doctype.reservation.reservation")
	res_mod.lock_property_for_inventory = lambda prop: None

	shares_mod = ModuleType("kamra.shares")
	shares_mod.share_group_members = lambda res, lock=False: list(share_members or [])
	shares_mod.has_posted_share_nights = lambda res, lock=False: bool(has_posted_share)

	pkg_mod = ModuleType("kamra.packages")
	pkg_mod._adjust_provision = lambda *a, **kw: None
	pkg_mod.boundary_addon_repost_plan = lambda *a, **kw: []

	savings_mod = ModuleType("kamra.savings")
	savings_mod.log_action = lambda *a, **kw: logs.append((a, kw)) or "LOG-1"

	modules = {
		"frappe": frappe,
		"frappe.utils": utils,
		"kamra.business_date": bd_mod,
		"kamra.ledger": ledger_mod,
		"kamra.folio": folio_mod,
		"kamra.approval_policy": ap_mod,
		"kamra.authz": authz_mod,
		"kamra.api": api_mod,
		"kamra.kamra.doctype.reservation.reservation": res_mod,
		"kamra.shares": shares_mod,
		"kamra.packages": pkg_mod,
		"kamra.savings": savings_mod,
	}
	sys.modules.pop("kamra.stay_window", None)
	return frappe, modules, SimpleNamespace(
		waivers=waivers,
		logs=logs,
		voided_calls=voided_calls,
		credit_position_calls=credit_position_calls,
		sql_queries=sql_queries,
		log_errors=log_errors,
	)


def _exec_module_functions(rel_path: str, names: set[str], namespace: dict) -> dict:
	path = ROOT / rel_path
	tree = ast.parse(path.read_text(encoding="utf-8"))
	selected = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
	ns = dict(namespace)
	exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), ns)
	return ns


class TestStayWindowKS2Logic(unittest.TestCase):
	def test_ks2_01_shared_unconsumed_night_reverses_co_sharer_and_is_not_blocked(self):
		rows = {
			"RES-A": [_row(name="FC-A", folio="FOLIO-A", stay_date="2031-03-14", amount=200000, total=200000,
			               line_reservation="RES-A", folio_reservation="RES-A", share_group="SG-1", share_room="201")],
			"RES-B": [_row(name="FC-B", folio="FOLIO-B", stay_date="2031-03-14", amount=200000, total=200000,
			               line_reservation="RES-B", folio_reservation="RES-B", guest_name="Kofi Boateng",
			               share_group="SG-1", share_room="201")],
		}
		members = [_AttrDict(name="RES-A", guest_name="Nadia Mensah"), _AttrDict(name="RES-B", guest_name="Kofi Boateng")]
		_, modules, _ = _load_env(sql_rows_by_res=rows, share_members=members)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(
				name="RES-A", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15", share_group_id="SG-1",
			)
			p = sw.plan(res, "2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15")
			self.assertIsNotNone(p)
			self.assertEqual(p["blocked"], [])
			self.assertEqual(p["credit_total"], 400000)
			self.assertEqual(len(p.get("co_sharers") or []), 1)
			self.assertEqual(p["co_sharers"][0]["reservation"], "RES-B")
			self.assertEqual(p["co_sharers"][0]["credit"], 200000)

	def test_ks2_04_co_sharer_closed_folio_blocks_kmr_stay_004_and_redacts_when_unreadable(self):
		rows = {
			"RES-A": [_row(name="FC-A", folio="FOLIO-A", stay_date="2031-03-14", amount=200000, total=200000,
			               line_reservation="RES-A", folio_reservation="RES-A", share_group="SG-1", share_room="201")],
			"RES-B": [_row(name="FC-B", folio="FOLIO-B", folio_status="Closed", stay_date="2031-03-14",
			               amount=200000, total=200000, line_reservation="RES-B", folio_reservation="RES-B",
			               guest_name="Secret Peer", share_group="SG-1", share_room="201")],
		}
		members = [_AttrDict(name="RES-A", guest_name="Nadia Mensah"), _AttrDict(name="RES-B", guest_name="Secret Peer")]
		_, modules, _ = _load_env(
			sql_rows_by_res=rows, share_members=members,
			can_read_folio=lambda f: f == "FOLIO-A",
		)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In", share_group_id="SG-1")
			doc = _AttrDict(
				name="RES-A", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14", share_group_id="SG-1",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False, get_doc_before_save=lambda: prev,
			)
			with self.assertRaises(_ValidationError) as ctx:
				sw.guard(doc)
			self.assertIn("KMR-STAY-004", str(ctx.exception))
			self.assertNotIn("Secret Peer", str(ctx.exception))
			self.assertNotIn("FOLIO-B", str(ctx.exception))

		# Readable co-sharer closed folio names the co-sharer guest and date (K2-04 / §9.5)
		_, modules_r, _ = _load_env(
			sql_rows_by_res=rows, share_members=members,
			can_read_folio=True,
		)
		with patch.dict(sys.modules, modules_r):
			sw_r = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In", share_group_id="SG-1")
			doc = _AttrDict(
				name="RES-A", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14", share_group_id="SG-1",
				flags=_AttrDict(stay_reversal_path=True),
				is_new=lambda: False, get_doc_before_save=lambda: prev,
			)
			with self.assertRaises(_ValidationError) as ctx_r:
				sw_r.guard(doc)
			self.assertIn("KMR-STAY-004", str(ctx_r.exception))
			self.assertIn("Secret Peer", str(ctx_r.exception))

	def test_ks2_05_shared_check_in_later_with_posted_nights_blocks_kmr_stay_004(self):
		members = [_AttrDict(name="RES-A", guest_name="Nadia Mensah"), _AttrDict(name="RES-B", guest_name="Kofi Boateng")]
		_, modules, _ = _load_env(sql_rows_by_res={}, share_members=members, has_posted_share=True)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(
				name="RES-A", property="Crescent Bay", status="Confirmed",
				check_in_date="2031-03-12", check_out_date="2031-03-15", share_group_id="SG-1",
			)
			p = sw.plan(res, "2031-03-13", "2031-03-15", old_check_in="2031-03-12", old_check_out="2031-03-15")
			self.assertIsNotNone(p)
			self.assertTrue(any(b["code"] == "KMR-STAY-004" for b in p["blocked"]))

	def test_ks2_11_and_13_audited_signoff_and_policy_off_waiver(self):
		rows = {"RES-001": [_row(name="FC-1", folio="FOLIO-1", stay_date="2031-03-11", amount=400000, total=400000)]}
		# 1. Finance PIN succeeds
		_, modules, rec = _load_env(sql_rows_by_res=rows, user="desk@harbourview.test", manager_resign_on=True)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-09", check_out_date="2031-03-12", status="Checked In")
			p = sw.plan(
				_AttrDict(name="RES-001", property="Crescent Bay", status="Checked In",
				          check_in_date="2031-03-09", check_out_date="2031-03-12"),
				"2031-03-09", "2031-03-11", old_check_in="2031-03-09", old_check_out="2031-03-12",
			)
			doc = _AttrDict(
				name="RES-001", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-09", check_out_date="2031-03-11",
				flags=_AttrDict(
					stay_reversal_path=True,
					stay_reversal={
						"token": p["token"],
						"reason": "Finance confirmed early checkout",
						"supervisor_user": "fin@harbourview.test",
						"supervisor_pin": "4321",
					},
				),
				is_new=lambda: False, get_doc_before_save=lambda: prev,
			)
			sw.guard(doc)
			sw.apply(doc)
			self.assertEqual(len(rec.voided_calls), 1)
			self.assertEqual(rec.logs[-1][1]["approver"], "fin@harbourview.test")

		# 2. Policy off: Finance signs without PIN -> waiver recorded
		_, modules2, rec2 = _load_env(sql_rows_by_res=rows, user="fin@harbourview.test", manager_resign_on=False)
		with patch.dict(sys.modules, modules2):
			sw2 = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-09", check_out_date="2031-03-12", status="Checked In")
			p2 = sw2.plan(
				_AttrDict(name="RES-001", property="Crescent Bay", status="Checked In",
				          check_in_date="2031-03-09", check_out_date="2031-03-12"),
				"2031-03-09", "2031-03-11", old_check_in="2031-03-09", old_check_out="2031-03-12",
			)
			doc2 = _AttrDict(
				name="RES-001", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-09", check_out_date="2031-03-11",
				flags=_AttrDict(
					stay_reversal_path=True,
					stay_reversal={"token": p2["token"], "reason": "Policy off Finance sign-off"},
				),
				is_new=lambda: False, get_doc_before_save=lambda: prev,
			)
			sw2.guard(doc2)
			sw2.apply(doc2)
			self.assertEqual(len(rec2.waivers), 1)
			self.assertEqual(rec2.waivers[0][0].control, "manager_resign")

	def test_ks2_14_and_15_erp_credit_note_evidence(self):
		rows = {
			"RES-001": [_row(
				name="FC-1", folio="FOLIO-CLOSED", folio_status="Closed",
				sales_invoice="ACC-SINV-1", stay_date="2031-03-14", amount=400000, total=400000,
			)]
		}
		# Covered by submitted credit note -> allowed with Finance sign-off, closed folio untouched!
		_, modules, rec = _load_env(
			sql_rows_by_res=rows, user="fin@harbourview.test", has_sales_invoice=True,
			credit_positions={"FOLIO-CLOSED": {
				"sales_invoice": "ACC-SINV-1", "credited_amount": 400000.0,
				"credit_notes": ["ACC-CN-99"], "settlement_balance": 0.0,
				"net_collectible_balance": 0.0, "credit_status": "Partially credited",
			}},
		)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In")
			p = sw.plan(
				_AttrDict(name="RES-001", property="Crescent Bay", status="Checked In",
				          check_in_date="2031-03-12", check_out_date="2031-03-15"),
				"2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15",
			)
			self.assertEqual(p["blocked"], [])
			self.assertTrue(p["requires"]["supervisor"])
			doc = _AttrDict(
				name="RES-001", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14",
				flags=_AttrDict(
					stay_reversal_path=True,
					stay_reversal={
						"token": p["token"],
						"reason": "Matched ACC-CN-99",
						"supervisor_user": "fin@harbourview.test",
						"supervisor_pin": "4321",
					},
				),
				is_new=lambda: False, get_doc_before_save=lambda: prev,
			)
			sw.guard(doc)
			sw.apply(doc)
			self.assertEqual(rec.voided_calls, [])
			self.assertIn("ACC-CN-99", rec.logs[-1][1]["rationale"])
			self.assertEqual(rec.logs[-1][1]["after_snapshot"]["credit_notes"], ["ACC-CN-99"])

		# Too small credit note -> blocked KMR-STAY-003
		_, modules2, _ = _load_env(
			sql_rows_by_res=rows, user="fin@harbourview.test", has_sales_invoice=True,
			credit_positions={"FOLIO-CLOSED": {
				"sales_invoice": "ACC-SINV-1", "credited_amount": 399999.0,
				"credit_notes": ["ACC-CN-SMALL"], "settlement_balance": 1.0,
				"net_collectible_balance": 1.0, "credit_status": "Partially credited",
			}},
		)
		with patch.dict(sys.modules, modules2):
			sw2 = importlib.import_module("kamra.stay_window")
			p2 = sw2.plan(
				_AttrDict(name="RES-001", property="Crescent Bay", status="Checked In",
				          check_in_date="2031-03-12", check_out_date="2031-03-15"),
				"2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15",
			)
			self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in p2["blocked"]))

	def test_ks2_source_contracts_group_each_room_and_ota_hold(self):
		api_src = (ROOT / "kamra" / "api.py").read_text(encoding="utf-8")
		tree = ast.parse(api_src)
		fns = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
		self.assertIn("group_amend_preview", fns)
		gad_args = {a.arg for a in fns["group_amend_dates"].args.args}
		self.assertIn("reversal_tokens", gad_args)

		each_room_src = ast.get_source_segment(api_src, fns["_each_room"])
		self.assertIn("_is_snapshot_conflict", each_room_src)

		cm_src = (ROOT / "kamra" / "channel_manager.py").read_text(encoding="utf-8")
		self.assertIn("stay_window", cm_src)

		shares_src = (ROOT / "kamra" / "shares.py").read_text(encoding="utf-8")
		self.assertIn("def share_group_members(", shares_src)
		self.assertIn("def has_posted_share_nights(", shares_src)

	def test_ks2_backend_translations_present_in_all_8_locales(self):
		expected = {
			"{0} shares this room and their bill for {1} is closed. Correct that bill first.",
			"A co-sharer's bill for {0} is closed. Correct that bill first.",
			"Cannot move check-in later on a shared room after nights have been posted. Break the share or adjust the shared bill first.",
			"The night of {0} is an audited shared night and cannot be re-split automatically. Adjust the shared bills in Finance first.",
			"Reversing an audited night requires a Finance or Hotel Admin user at the hotel screen.",
			"A reason is required to sign off this date change. It goes on the record.",
			"Supervisor PIN is required to sign off this date change.",
			"{0} cannot approve this. A Finance or Hotel Admin user must sign this off.",
			"This date change involves a credited closed invoice and must be signed off by Finance or Hotel Admin.",
		}
		for lang in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			csv_path = ROOT / "kamra" / "translations" / f"{lang}.csv"
			with csv_path.open("r", encoding="utf-8", newline="") as fh:
				entries = {row[0]: row[1] for row in csv.reader(fh) if len(row) >= 2}
			missing = sorted(expected - set(entries))
			self.assertEqual(missing, [], f"{lang}.csv missing K-S2 strings: {missing}")
			for src in expected:
				self.assertTrue(entries[src].strip(), f"{lang}.csv empty translation for {src!r}")

	def test_r1_p1_1_and_p3_2_finance_gate_in_amend_stay_not_shared_amend_dates(self):
		"""P1-1 + P3-2: shared _amend_dates must stay ungated for early_departure & auto_extend_departures;
		amend_stay must gate callers lacking Reservation write permission strictly inside the window."""
		frappe, modules, _ = _load_env(
			user="fin@harbourview.test",
			user_roles={"fin@harbourview.test": ["Finance"]},
		)
		can_write = {"value": False}

		def _has_perm(doctype, ptype="read", doc=None, user=None):
			if doctype == "Reservation" and ptype == "write":
				return can_write["value"]
			return True

		frappe.has_permission = _has_perm
		authz_mod = modules["kamra.authz"]
		authz_mod.ADMIN = ("System Manager", "Administrator", "Hotel Admin")
		authz_mod.role_label = lambda r: "Assistant" if r == "Kamra Agent" else r
		authz_mod.require_cashier_pin = lambda prop, pin: None
		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None
		modules["kamra.crs"] = crs_mod

		sw_plan_result = {"value": None}
		sw_stub = ModuleType("kamra.stay_window")
		sw_stub.is_pure_extension = lambda old_in, old_out, new_in, new_out: (
			_parse_date(new_in) <= _parse_date(old_in) and _parse_date(new_out) >= _parse_date(old_out)
		)
		sw_stub.plan = lambda *a, **kw: sw_plan_result["value"]
		sw_stub.lock_stay_folios = lambda *a, **kw: []
		modules["kamra.stay_window"] = sw_stub

		saved_calls = []

		def _make_doc(*, ignore_permissions=False):
			doc = _AttrDict(
				name="RES-FIN-1",
				property="Crescent Bay",
				status="Checked In",
				check_in_date="2031-03-10",
				check_out_date="2031-03-15",
				adults=2,
				children=0,
				rate_plan="BAR",
				nights=5,
				amount_after_tax=2000000,
				flags=_AttrDict(ignore_permissions=ignore_permissions),
			)
			doc.save = lambda ignore_permissions=False: saved_calls.append(bool(ignore_permissions))
			return doc

		current_doc = {"doc": _make_doc()}
		frappe.get_doc = lambda dt, name, **kw: current_doc["doc"]

		ns = _exec_module_functions(
			"kamra/api.py",
			{"amend_stay", "_amend_dates", "_party"},
			{
				"frappe": frappe,
				"_": frappe._,
				"cint": lambda v: int(v or 0),
				"getdate": _parse_date,
				"require_roles": lambda *roles: (lambda fn: fn),
				"_with_snapshot_retry": lambda fn: fn(),
				"_discount_sign_off": lambda *a, **kw: None,
				"_comp_sign_off": lambda *a, **kw: None,
				"_restriction_sign_off": lambda *a, **kw: None,
				"_require_price_confirmation": lambda *a, **kw: None,
				"_reprice_preview": lambda *a, **kw: {"changed": False},
				"_plan_change": lambda doc, rp, **kw: (
					{"rate_plan": rp} if rp and rp != doc.get("rate_plan") else {}
				),
				"_prepare_stay_extension": lambda *a, **kw: {
					"added_dates": [],
					"added_nights": [],
					"extension_rate_policy": None,
					"desk_agreed": None,
				},
			},
		)
		amend_stay_fn = ns["amend_stay"]
		amend_dates_fn = ns["_amend_dates"]

		with patch.dict(sys.modules, modules), patch.object(
			importlib.import_module("kamra"), "stay_window", sw_stub, create=True,
		):
			saved_calls.clear()
			sw_plan_result["value"] = None
			doc_early = _make_doc(ignore_permissions=True)
			amend_dates_fn(doc_early, "2031-03-10", "2031-03-12", confirm_price=1, note="early departure")
			self.assertEqual(saved_calls, [True])

			# 2. P1-1: Finance calling shared _amend_dates via auto_extend_departures (pure extension)
			saved_calls.clear()
			doc_ext = _make_doc(ignore_permissions=True)
			amend_dates_fn(doc_ext, "2031-03-10", "2031-03-16", confirm_price=1, note="Extended one night")
			self.assertEqual(saved_calls, [True])

			# 3. P3-2: Finance calling amend_stay with a date shift that extends checkout past orig_out,
			#    even when dropping an audited night (requires.supervisor=True), MUST be refused!
			sw_plan_result["value"] = {"nights": [], "blocked": [], "requires": {"supervisor": True}}
			current_doc["doc"] = _make_doc()
			with self.assertRaises(_PermissionError):
				amend_stay_fn("RES-FIN-1", "2031-03-12", "2031-03-17", confirm_price=1)

			# 4. P3-2: Finance calling amend_stay with a date shift that moves check-in earlier MUST be refused!
			current_doc["doc"] = _make_doc()
			with self.assertRaises(_PermissionError):
				amend_stay_fn("RES-FIN-1", "2031-03-09", "2031-03-14", confirm_price=1)

			# 5. Pure extension via amend_stay as Finance MUST be refused!
			current_doc["doc"] = _make_doc()
			with self.assertRaises(_PermissionError):
				amend_stay_fn("RES-FIN-1", "2031-03-10", "2031-03-16", confirm_price=1)

			# 6. staff_beneficiary, party, or plan via amend_stay as Finance MUST be refused!
			for extra_kw in (
				{"staff_beneficiary": "EMP-1"},
				{"adults": 3},
				{"rate_plan": "COMP"},
			):
				current_doc["doc"] = _make_doc()
				with self.assertRaises(_PermissionError):
					amend_stay_fn("RES-FIN-1", "2031-03-10", "2031-03-14", confirm_price=1, **extra_kw)

			# 7. Shortening strictly inside window WITHOUT Finance scope MUST be refused!
			sw_plan_result["value"] = {"nights": [], "blocked": [], "requires": {"supervisor": False}}
			current_doc["doc"] = _make_doc()
			with self.assertRaises(_PermissionError):
				amend_stay_fn("RES-FIN-1", "2031-03-10", "2031-03-14", confirm_price=1)

			# 8. Shortening strictly inside window WITH supervisor sign-off scope succeeds with ignore_permissions=True
			saved_calls.clear()
			sw_plan_result["value"] = {"nights": [], "blocked": [], "requires": {"supervisor": True}}
			current_doc["doc"] = _make_doc()
			amend_stay_fn("RES-FIN-1", "2031-03-10", "2031-03-14", confirm_price=1)
			self.assertEqual(saved_calls, [True])

			# 9. Caller WITH Reservation write permission (decided by has_permission, NOT role-name sets)
			#    succeeds on a pure extension with ignore_permissions=False
			can_write["value"] = True
			saved_calls.clear()
			current_doc["doc"] = _make_doc()
			amend_stay_fn("RES-FIN-1", "2031-03-10", "2031-03-16", confirm_price=1)
			self.assertEqual(saved_calls, [False])

		# 10. test_early_checkout_alerts must be registered in kamra/tests/ci_modules.d/
		ci_modules = set()
		for manifest in (ROOT / "kamra" / "tests" / "ci_modules.d").glob("*.txt"):
			for line in manifest.read_text(encoding="utf-8").splitlines():
				name = line.partition("#")[0].strip()
				if name:
					ci_modules.add(name)
		self.assertIn("test_early_checkout_alerts", ci_modules)

	def test_r1_p1_2_shared_closed_folio_credit_note_not_reused_across_stays(self):
		"""P1-2: One 400k credit note on a shared closed folio cannot cover two stays' 400k orphaned nights."""
		res1_row = _row(
			name="FC-R1-D2", folio="FOLIO-MASTER", folio_status="Closed", folio_type="Group",
			sales_invoice="ACC-SINV-M1", stay_date="2031-03-14", amount=400000, total=400000,
			line_reservation="RES-1", folio_reservation="",
		)
		res2_row = _row(
			name="FC-R2-D2", folio="FOLIO-MASTER", folio_status="Closed", folio_type="Group",
			sales_invoice="ACC-SINV-M1", stay_date="2031-03-14", amount=400000, total=400000,
			line_reservation="RES-2", folio_reservation="",
		)
		one_cn = {
			"FOLIO-MASTER": {
				"sales_invoice": "ACC-SINV-M1",
				"credited_amount": 400000.0,
				"credit_notes": ["ACC-CN-1"],
				"settlement_balance": 2000000.0,
				"net_collectible_balance": 2000000.0,
				"credit_status": "Partially credited",
			}
		}

		# Step 1: RES-1 shortens first while RES-2's night is still inside RES-2's window -> covered!
		other_before = {
			"FOLIO-MASTER": [
				_AttrDict(
					**res2_row,
					other_reservation="RES-2",
					other_check_in_date="2031-03-12",
					other_check_out_date="2031-03-15",
				)
			]
		}
		_, modules1, _ = _load_env(
			sql_rows_by_res={"RES-1": [res1_row], "RES-2": [res2_row]},
			other_folio_rows_by_folio=other_before,
			user="fin@harbourview.test",
			has_sales_invoice=True,
			credit_positions=one_cn,
		)
		with patch.dict(sys.modules, modules1):
			sw = importlib.import_module("kamra.stay_window")
			res1 = _AttrDict(
				name="RES-1", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			)
			p1 = sw.plan(res1, "2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15")
			self.assertEqual(p1["blocked"], [])
			self.assertTrue(p1["requires"]["supervisor"])

		# Step 2: RES-1 is now shortened in DB to [2031-03-12, 2031-03-14) so FC-R1-D2 is orphaned on FOLIO-MASTER.
		# RES-2 tries to shorten against the SAME single 400k credit note -> MUST be blocked KMR-STAY-003!
		other_after_res1 = {
			"FOLIO-MASTER": [
				_AttrDict(
					**res1_row,
					other_reservation="RES-1",
					other_check_in_date="2031-03-12",
					other_check_out_date="2031-03-14",
				)
			]
		}
		_, modules2, _ = _load_env(
			sql_rows_by_res={"RES-1": [res1_row], "RES-2": [res2_row]},
			other_folio_rows_by_folio=other_after_res1,
			user="fin@harbourview.test",
			has_sales_invoice=True,
			credit_positions=one_cn,
		)
		with patch.dict(sys.modules, modules2):
			sw2 = importlib.import_module("kamra.stay_window")
			prev2 = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In")
			res2 = _AttrDict(
				name="RES-2", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14",
				flags=_AttrDict(
					stay_reversal_path=True,
					stay_reversal={
						"token": "stale-or-valid",
						"reason": "Reuse credit note attempt",
						"supervisor_user": "fin@harbourview.test",
						"supervisor_pin": "4321",
					},
				),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev2,
			)
			p2 = sw2.plan(res2, "2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15")
			self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in p2["blocked"]))
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-003"):
				sw2.guard(res2)

		# Step 3: With a second credit note bringing total credited to 800k, RES-2 succeeds!
		two_cns = {
			"FOLIO-MASTER": {
				"sales_invoice": "ACC-SINV-M1",
				"credited_amount": 800000.0,
				"credit_notes": ["ACC-CN-1", "ACC-CN-2"],
				"settlement_balance": 1600000.0,
				"net_collectible_balance": 1600000.0,
				"credit_status": "Partially credited",
			}
		}
		_, modules3, _ = _load_env(
			sql_rows_by_res={"RES-1": [res1_row], "RES-2": [res2_row]},
			other_folio_rows_by_folio=other_after_res1,
			user="fin@harbourview.test",
			has_sales_invoice=True,
			credit_positions=two_cns,
		)
		with patch.dict(sys.modules, modules3):
			sw3 = importlib.import_module("kamra.stay_window")
			res2_ok = _AttrDict(
				name="RES-2", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			)
			p3 = sw3.plan(res2_ok, "2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15")
			self.assertEqual(p3["blocked"], [])
			self.assertTrue(p3["requires"]["supervisor"])

	def test_r1_p2_1_no_trusted_approver_or_session_user_swap(self):
		"""P2-1: Remove dead trusted_approver parameter and frappe.session.user mutation completely."""
		sw_src = (ROOT / "kamra" / "stay_window.py").read_text(encoding="utf-8")
		tree = ast.parse(sw_src)
		for node in ast.walk(tree):
			if isinstance(node, ast.Assign):
				for tgt in node.targets:
					self.assertNotEqual(ast.unparse(tgt), "frappe.session.user")

		rows = {
			"RES-001": [_row(
				name="FC-1", folio="FOLIO-CLOSED", folio_status="Closed",
				sales_invoice="ACC-SINV-1", stay_date="2031-03-14", amount=400000, total=400000,
			)]
		}
		frappe, modules, _ = _load_env(
			sql_rows_by_res=rows,
			user="desk@harbourview.test",
			can_read_sales_invoice=False,
			has_sales_invoice=True,
			credit_positions={"FOLIO-CLOSED": {
				"sales_invoice": "ACC-SINV-1", "credited_amount": 400000.0,
				"credit_notes": ["ACC-CN-99"], "settlement_balance": 0.0,
				"net_collectible_balance": 0.0, "credit_status": "Partially credited",
			}},
		)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			self.assertNotIn("trusted_approver", inspect.signature(sw.plan).parameters)
			self.assertNotIn("trusted_approver", inspect.signature(sw._erp_credit_note_coverage).parameters)
			prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14",
				flags=_AttrDict(
					stay_reversal_path=True,
					stay_reversal={
						"token": "tok",
						"reason": "Desk attempt with supervisor PIN",
						"supervisor_user": "fin@harbourview.test",
						"supervisor_pin": "4321",
					},
				),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaisesRegex(_ValidationError, "KMR-STAY-003"):
				sw.guard(doc)
			self.assertEqual(frappe.session.user, "desk@harbourview.test")

	def test_r1_p2_2_locked_replan_forwards_for_update_and_require_complete(self):
		"""P2-2: credit_note_positions accepts & forwards for_update/require_complete; lock=True sets both True."""
		rows = {
			"RES-001": [_row(
				name="FC-1", folio="FOLIO-CLOSED", folio_status="Closed",
				sales_invoice="ACC-SINV-1", stay_date="2031-03-14", amount=400000, total=400000,
			)]
		}
		_, modules, rec = _load_env(
			sql_rows_by_res=rows,
			user="fin@harbourview.test",
			has_sales_invoice=True,
			credit_positions={"FOLIO-CLOSED": {
				"sales_invoice": "ACC-SINV-1", "credited_amount": 400000.0,
				"credit_notes": ["ACC-CN-99"], "settlement_balance": 0.0,
				"net_collectible_balance": 0.0, "credit_status": "Partially credited",
			}},
		)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(
				name="RES-001", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			)
			sw.plan(res, "2031-03-12", "2031-03-14", lock=False, old_check_in="2031-03-12", old_check_out="2031-03-15")
			sw.plan(res, "2031-03-12", "2031-03-14", lock=True, old_check_in="2031-03-12", old_check_out="2031-03-15")

		self.assertEqual(len(rec.credit_position_calls), 2)
		self.assertEqual(rec.credit_position_calls[0].get("for_update"), False)
		self.assertEqual(rec.credit_position_calls[0].get("require_complete"), False)
		self.assertEqual(rec.credit_position_calls[1].get("for_update"), True)
		self.assertEqual(rec.credit_position_calls[1].get("require_complete"), True)

		# Also verify kamra.folio.credit_note_positions forwards for_update & require_complete to _credit_projections
		proj_calls = []

		def _stub_projections(folios, prop, *, read_note_numbers=True, for_update=False, require_complete=False):
			proj_calls.append((read_note_numbers, for_update, require_complete))
			return [({"credited_amount": 0.0}, None) for _ in folios]

		folio_ns = _exec_module_functions(
			"kamra/folio.py",
			{"credit_note_positions"},
			{"_credit_projections": _stub_projections},
		)
		cnp = folio_ns["credit_note_positions"]
		cnp([{"name": "F-1"}], "Crescent Bay")
		cnp([{"name": "F-1"}], "Crescent Bay", read_note_numbers=True, for_update=True, require_complete=True)
		self.assertEqual(proj_calls, [(True, False, False), (True, True, True)])

	def test_r1_p3_1_group_amend_preview_dedupes_co_sharers_and_isolates_room_errors(self):
		"""P3-1: group_amend_preview deduplicates co-sharer credit lines and isolates per-room errors."""
		frappe, modules, _ = _load_env()
		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None
		modules["kamra.crs"] = crs_mod

		gb_doc = _AttrDict(
			name="GB-1", property="Crescent Bay",
			check_in_date="2031-03-12", check_out_date="2031-03-15",
		)
		res_docs = {
			"RES-A": _AttrDict(
				name="RES-A", guest_name="Nadia", room="201",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			),
			"RES-B": _AttrDict(
				name="RES-B", guest_name="Kofi", room="201",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			),
			"RES-BAD": _AttrDict(
				name="RES-BAD", guest_name="Broken Tariff", room="202",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			),
		}
		frappe.get_doc = lambda dt, name, **kw: gb_doc if dt == "Group Booking" else res_docs[name]

		plan_by_res = {
			"RES-A": {
				"token": "tok-a",
				"nights": [{
					"date": "2031-03-14", "state": "unconsumed", "total": 400000,
					"lines": [
						{"name": "FC-A", "folio": "FOLIO-A", "total": 200000},
						{"name": "FC-B", "folio": "FOLIO-B", "total": 200000, "is_co_sharer": True},
					],
				}],
				"credit_total": 400000,
				"overage_total": 0,
				"repost_total": 0,
				"net_credit_total": 400000,
				"blocked": [],
				"requires": {"supervisor": False},
			},
			"RES-B": {
				"token": "tok-b",
				"nights": [{
					"date": "2031-03-14", "state": "unconsumed", "total": 400000,
					"lines": [
						{"name": "FC-B", "folio": "FOLIO-B", "total": 200000},
						{"name": "FC-A", "folio": "FOLIO-A", "total": 200000, "is_co_sharer": True},
					],
				}],
				"credit_total": 400000,
				"overage_total": 0,
				"repost_total": 0,
				"net_credit_total": 400000,
				"blocked": [],
				"requires": {"supervisor": False},
			},
		}

		sw_stub = ModuleType("kamra.stay_window")
		sw_stub.is_pure_extension = lambda *a, **kw: False
		sw_stub.redact_plan_for_caller = lambda p: p

		def _plan_stub(doc, *a, **kw):
			if doc.name == "RES-BAD":
				raise _ValidationError("Pricing tariff unavailable")
			return plan_by_res[doc.name]

		sw_stub.plan = _plan_stub
		modules["kamra.stay_window"] = sw_stub

		def _reprice_stub(doc, **kw):
			if doc.name == "RES-BAD":
				raise _ValidationError("No rate for room")
			return {"current_total": 1200000, "new_total": 800000}

		ns = _exec_module_functions(
			"kamra/api.py",
			{"group_amend_preview"},
			{
				"frappe": frappe,
				"_": frappe._,
				"getdate": _parse_date,
				"require_roles": lambda *roles: (lambda fn: fn),
				"_group_rooms": lambda gb, res, st: [_AttrDict(name=k) for k in ("RES-A", "RES-B", "RES-BAD")],
				"_group_room_target_dates": lambda r, oci, oco, nci, nco: (nci, nco),
				"_reprice_preview": _reprice_stub,
				"_is_snapshot_conflict": lambda exc: False,
			},
		)

		with patch.dict(sys.modules, modules), patch.object(
			importlib.import_module("kamra"), "stay_window", sw_stub, create=True,
		):
			pv = ns["group_amend_preview"]("GB-1", "2031-03-12", "2031-03-14")

		self.assertEqual(len(pv["rooms"]), 3)
		by_res = {row["reservation"]: row for row in pv["rooms"]}
		self.assertIn("Pricing tariff unavailable", by_res["RES-BAD"].get("error", ""))
		self.assertEqual(by_res["RES-A"]["token"], "tok-a")
		self.assertEqual(by_res["RES-B"]["token"], "tok-b")
		# Co-sharer lines FC-A (200k) + FC-B (200k) counted ONCE, not twice (400k, not 800k)
		self.assertEqual(pv["credit_total"], 400000)
		self.assertEqual(pv["net_credit_total"], 400000)

	def test_r1_p3_3_co_sharer_filters_inactive_statuses_and_includes_rate_adjustment(self):
		"""P3-3: Ignore Cancelled/No Show/Checked Out co-sharers; include co-sharer pinned Rate Adjustment lines."""
		rows = {
			"RES-A": [_row(
				name="FC-A", folio="FOLIO-A", stay_date="2031-03-14", amount=200000, total=200000,
				line_reservation="RES-A", folio_reservation="RES-A", share_group="SG-1", share_room="201",
			)],
			"RES-B": [
				_row(
					name="FC-B-ROOM", folio="FOLIO-B", stay_date="2031-03-14", charge_type="Room",
					amount=200000, total=200000, line_reservation="RES-B", folio_reservation="RES-B",
					guest_name="Kofi Boateng", share_group="SG-1", share_room="201",
				),
				_row(
					name="FC-B-ADJ-PINNED", folio="FOLIO-B", stay_date="2031-03-14", charge_type="Rate Adjustment",
					amount=-20000, total=-20000, auto_posted=1, line_reservation="RES-B", folio_reservation="RES-B",
					guest_name="Kofi Boateng", share_group="SG-1", share_room="201",
				),
				_row(
					name="FC-B-ADJ-UNPINNED", folio="FOLIO-B", stay_date="", posting_date="2031-03-14",
					charge_type="Rate Adjustment", amount=-5000, total=-5000, auto_posted=1,
					line_reservation="RES-B", folio_reservation="RES-B",
					guest_name="Kofi Boateng", share_group="SG-1", share_room="201",
				),
			],
			"RES-CANCELLED": [_row(
				name="FC-C", folio="FOLIO-C-CLOSED", folio_status="Closed", stay_date="2031-03-14",
				amount=200000, total=200000, line_reservation="RES-CANCELLED", folio_reservation="RES-CANCELLED",
				guest_name="Former Sharer", share_group="SG-1", share_room="201",
			)],
			"RES-NOSHOW": [_row(
				name="FC-NS", folio="FOLIO-NS-CLOSED", folio_status="Closed", stay_date="2031-03-14",
				amount=200000, total=200000, line_reservation="RES-NOSHOW", folio_reservation="RES-NOSHOW",
				guest_name="NoShow Sharer", share_group="SG-1", share_room="201",
			)],
			"RES-OUT": [_row(
				name="FC-OUT", folio="FOLIO-OUT-CLOSED", folio_status="Closed", stay_date="2031-03-14",
				amount=200000, total=200000, line_reservation="RES-OUT", folio_reservation="RES-OUT",
				guest_name="CheckedOut Sharer", share_group="SG-1", share_room="201",
			)],
		}
		members = [
			_AttrDict(name="RES-A", guest_name="Nadia Mensah", status="Checked In"),
			_AttrDict(name="RES-B", guest_name="Kofi Boateng", status="Checked In"),
			_AttrDict(name="RES-CANCELLED", guest_name="Former Sharer", status="Cancelled"),
			_AttrDict(name="RES-NOSHOW", guest_name="NoShow Sharer", status="No Show"),
			_AttrDict(name="RES-OUT", guest_name="CheckedOut Sharer", status="Checked Out"),
		]
		_, modules, _ = _load_env(sql_rows_by_res=rows, share_members=members)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res = _AttrDict(
				name="RES-A", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15", share_group_id="SG-1",
			)
			p = sw.plan(res, "2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15")
			self.assertIsNotNone(p)
			self.assertEqual(p["blocked"], [])
			line_names = [line["name"] for n in p["nights"] for line in n["lines"]]
			self.assertIn("FC-B-ROOM", line_names)
			self.assertIn("FC-B-ADJ-PINNED", line_names)
			self.assertNotIn("FC-B-ADJ-UNPINNED", line_names)
			self.assertEqual(len(p["co_sharers"]), 1)
			self.assertEqual(p["co_sharers"][0]["reservation"], "RES-B")
			self.assertEqual(p["co_sharers"][0]["credit"], 180000)
			self.assertEqual(p["credit_total"], 380000)

	def test_r2_p1_cancelled_and_no_show_sibling_nights_count_as_orphaned_on_shared_folio(self):
		"""R2 P1: Cancelled and No Show sibling standing nights on a shared closed folio count as orphaned."""
		res1_rows = [
			_AttrDict(
				**_row(
					name=f"FC-R1-D{idx}", folio="FOLIO-MASTER", folio_status="Closed",
					sales_invoice="ACC-SINV-M1", stay_date=f"2031-03-{12 + idx}",
					amount=400000, total=400000, line_reservation="RES-1", folio_reservation="",
				),
				other_reservation="RES-1",
				other_check_in_date="2031-03-12",
				other_check_out_date="2031-03-15",
			)
			for idx in range(3)
		]
		res2_row = _row(
			name="FC-R2-D2", folio="FOLIO-MASTER", folio_status="Closed",
			sales_invoice="ACC-SINV-M1", stay_date="2031-03-14",
			amount=400000, total=400000, line_reservation="RES-2", folio_reservation="",
		)
		cn_1200k = {
			"FOLIO-MASTER": {
				"sales_invoice": "ACC-SINV-M1",
				"credited_amount": 1200000.0,
				"credit_notes": ["ACC-CN-R1"],
				"settlement_balance": 1200000.0,
				"net_collectible_balance": 1200000.0,
				"credit_status": "Partially credited",
			}
		}
		cn_1600k = {
			"FOLIO-MASTER": {
				"sales_invoice": "ACC-SINV-M1",
				"credited_amount": 1600000.0,
				"credit_notes": ["ACC-CN-R1", "ACC-CN-R2"],
				"settlement_balance": 800000.0,
				"net_collectible_balance": 800000.0,
				"credit_status": "Partially credited",
			}
		}

		for sibling_status in ("Cancelled", "No Show"):
			with self.subTest(sibling_status=sibling_status):
				other_meta = {
					"RES-1": {
						"name": "RES-1",
						"check_in_date": "2031-03-12",
						"check_out_date": "2031-03-15",
						"status": sibling_status,
					}
				}
				_, modules_block, _ = _load_env(
					sql_rows_by_res={"RES-2": [res2_row]},
					other_folio_rows_by_folio={"FOLIO-MASTER": res1_rows},
					other_reservations=other_meta,
					user="fin@harbourview.test",
					has_sales_invoice=True,
					credit_positions=cn_1200k,
				)
				with patch.dict(sys.modules, modules_block):
					sw = importlib.import_module("kamra.stay_window")
					res2 = _AttrDict(
						name="RES-2", property="Crescent Bay", status="Checked In",
						check_in_date="2031-03-12", check_out_date="2031-03-15",
					)
					p_blocked = sw.plan(
						res2, "2031-03-12", "2031-03-14",
						old_check_in="2031-03-12", old_check_out="2031-03-15",
					)
					self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in p_blocked["blocked"]))

				_, modules_ok, _ = _load_env(
					sql_rows_by_res={"RES-2": [res2_row]},
					other_folio_rows_by_folio={"FOLIO-MASTER": res1_rows},
					other_reservations=other_meta,
					user="fin@harbourview.test",
					has_sales_invoice=True,
					credit_positions=cn_1600k,
				)
				with patch.dict(sys.modules, modules_ok):
					sw_ok = importlib.import_module("kamra.stay_window")
					res2_ok = _AttrDict(
						name="RES-2", property="Crescent Bay", status="Checked In",
						check_in_date="2031-03-12", check_out_date="2031-03-15",
					)
					p_ok = sw_ok.plan(
						res2_ok, "2031-03-12", "2031-03-14",
						old_check_in="2031-03-12", old_check_out="2031-03-15",
					)
					self.assertEqual(p_ok["blocked"], [])

	def test_r2_p3a_other_stays_orphaned_gross_does_not_lock_tab_reservation(self):
		"""R2 P3-a: lock=True locks only tabFolio Charge and reads tabReservation without FOR UPDATE."""
		res1_row = _AttrDict(
			**_row(
				name="FC-R1-D2", folio="FOLIO-MASTER", folio_status="Closed",
				sales_invoice="ACC-SINV-M1", stay_date="2031-03-14",
				amount=400000, total=400000, line_reservation="RES-1", folio_reservation="",
			),
			other_reservation="RES-1",
			other_check_in_date="2031-03-12",
			other_check_out_date="2031-03-14",
		)
		res2_row = _row(
			name="FC-R2-D2", folio="FOLIO-MASTER", folio_status="Closed",
			sales_invoice="ACC-SINV-M1", stay_date="2031-03-14",
			amount=400000, total=400000, line_reservation="RES-2", folio_reservation="",
		)
		_, modules, rec = _load_env(
			sql_rows_by_res={"RES-2": [res2_row]},
			other_folio_rows_by_folio={"FOLIO-MASTER": [res1_row]},
			other_reservations={
				"RES-1": {
					"name": "RES-1",
					"check_in_date": "2031-03-12",
					"check_out_date": "2031-03-14",
					"status": "Checked In",
				}
			},
			user="fin@harbourview.test",
			has_sales_invoice=True,
			credit_positions={"FOLIO-MASTER": {
				"sales_invoice": "ACC-SINV-M1", "credited_amount": 800000.0,
				"credit_notes": ["ACC-CN-1", "ACC-CN-2"], "settlement_balance": 0.0,
				"net_collectible_balance": 0.0, "credit_status": "Partially credited",
			}},
		)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			res2 = _AttrDict(
				name="RES-2", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			)
			sw.plan(
				res2, "2031-03-12", "2031-03-14", lock=True,
				old_check_in="2031-03-12", old_check_out="2031-03-15",
			)

		folio_queries = [q for q, p in rec.sql_queries if p.get("folio") == "FOLIO-MASTER"]
		self.assertTrue(folio_queries)
		for q in folio_queries:
			self.assertIn("FOR UPDATE", q)
			self.assertNotIn("tabReservation", q)
		res_queries = [q for q, _ in rec.sql_queries if "tabReservation" in q]
		self.assertTrue(res_queries)
		for q in res_queries:
			self.assertNotIn("FOR UPDATE", q)

	def test_r2_p3b_desk_on_closed_erp_invoice_told_finance_must_verify_credit_note(self):
		"""R2 P3-b: Front Desk lacking Sales Invoice read permission is told Finance must make the change."""
		rows = {
			"RES-001": [_row(
				name="FC-1", folio="FOLIO-CLOSED", folio_status="Closed",
				sales_invoice="ACC-SINV-1", stay_date="2031-03-14", amount=400000, total=400000,
			)]
		}
		_, modules, _ = _load_env(
			sql_rows_by_res=rows,
			user="desk@harbourview.test",
			can_read_folio=True,
			can_read_sales_invoice=False,
			has_sales_invoice=True,
			credit_positions={"FOLIO-CLOSED": {
				"sales_invoice": "ACC-SINV-1", "credited_amount": 400000.0,
				"credit_notes": ["ACC-CN-99"], "settlement_balance": 0.0,
				"net_collectible_balance": 0.0, "credit_status": "Partially credited",
			}},
		)
		with patch.dict(sys.modules, modules):
			sw = importlib.import_module("kamra.stay_window")
			prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In")
			doc = _AttrDict(
				name="RES-001", property="Crescent Bay", status="Checked In",
				check_in_date="2031-03-12", check_out_date="2031-03-14",
				flags=_AttrDict(
					stay_reversal_path=True,
					stay_reversal={
						"token": "tok",
						"reason": "Desk attempt with Finance PIN",
						"supervisor_user": "fin@harbourview.test",
						"supervisor_pin": "4321",
					},
				),
				is_new=lambda: False,
				get_doc_before_save=lambda: prev,
			)
			with self.assertRaises(_ValidationError) as ctx:
				sw.guard(doc)
			msg = str(ctx.exception)
			self.assertIn("KMR-STAY-003", msg)
			self.assertIn("Finance", msg)
			self.assertNotIn("Credit UGX 400,000 on that invoice first", msg)

	def test_r2_p3c_group_amend_preview_hides_unexpected_exception_and_logs_error(self):
		"""R2 P3-c: Unexpected non-ValidationError exceptions in group_amend_preview are logged and neutralized."""
		frappe, modules, rec = _load_env()
		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None
		modules["kamra.crs"] = crs_mod

		gb_doc = _AttrDict(
			name="GB-1", property="Crescent Bay",
			check_in_date="2031-03-12", check_out_date="2031-03-15",
		)
		res_docs = {
			"RES-CRASH": _AttrDict(
				name="RES-CRASH", guest_name="Internal Crash", room="203",
				check_in_date="2031-03-12", check_out_date="2031-03-15",
			),
		}
		frappe.get_doc = lambda dt, name, **kw: gb_doc if dt == "Group Booking" else res_docs[name]

		sw_stub = ModuleType("kamra.stay_window")
		sw_stub.is_pure_extension = lambda *a, **kw: False
		sw_stub.redact_plan_for_caller = lambda p: p

		def _boom(doc, *a, **kw):
			raise RuntimeError("SQL syntax near secret_internal_table")

		sw_stub.plan = _boom
		modules["kamra.stay_window"] = sw_stub

		ns = _exec_module_functions(
			"kamra/api.py",
			{"group_amend_preview"},
			{
				"frappe": frappe,
				"_": frappe._,
				"getdate": _parse_date,
				"require_roles": lambda *roles: (lambda fn: fn),
				"_group_rooms": lambda gb, res, st: [_AttrDict(name="RES-CRASH")],
				"_group_room_target_dates": lambda r, oci, oco, nci, nco: (nci, nco),
				"_reprice_preview": lambda doc, **kw: {"current_total": 1200000, "new_total": 800000},
				"_is_snapshot_conflict": lambda exc: False,
			},
		)
		with patch.dict(sys.modules, modules), patch.object(
			importlib.import_module("kamra"), "stay_window", sw_stub, create=True,
		):
			pv = ns["group_amend_preview"]("GB-1", "2031-03-12", "2031-03-14")

		err = pv["rooms"][0]["error"]
		self.assertNotIn("secret_internal_table", err)
		self.assertNotIn("SQL syntax", err)
		self.assertTrue(err)
		self.assertEqual(len(rec.log_errors), 1)
		self.assertTrue(rec.log_errors[0][1].get("defer_insert"))

	def test_r3_p2_1_finance_credit_guidance_reports_exact_shortfall_with_siblings(self):
		"""R3 P2-1: KMR-STAY-003 tells Finance the exact shortfall (required - credited) on a shared closed invoice."""
		res1_rows = [
			_AttrDict(
				**_row(
					name=f"FC-R1-D{idx}", folio="FOLIO-MASTER", folio_status="Closed",
					sales_invoice="ACC-SINV-M1", stay_date=f"2031-03-{12 + idx}",
					amount=400000, total=400000, line_reservation="RES-1", folio_reservation="",
				),
				other_reservation="RES-1",
				other_check_in_date="2031-03-12",
				other_check_out_date="2031-03-15",
			)
			for idx in range(3)
		]
		res2_row = _row(
			name="FC-R2-D2", folio="FOLIO-MASTER", folio_status="Closed",
			sales_invoice="ACC-SINV-M1", stay_date="2031-03-14",
			amount=400000, total=400000, line_reservation="RES-2", folio_reservation="",
		)
		other_meta = {
			"RES-1": {
				"name": "RES-1",
				"check_in_date": "2031-03-12",
				"check_out_date": "2031-03-15",
				"status": "Cancelled",
			}
		}

		for label, credited, expected_shortfall, expected_text in (
			("none_credited", 0.0, 1600000, "UGX 1,600,000"),
			("partial_credited", 1000000.0, 600000, "UGX 600,000"),
			("sibling_covered_only", 1200000.0, 400000, "UGX 400,000"),
		):
			with self.subTest(case=label):
				cpos = {
					"FOLIO-MASTER": {
						"sales_invoice": "ACC-SINV-M1",
						"credited_amount": credited,
						"credit_notes": (["ACC-CN-1"] if credited > 0 else []),
						"settlement_balance": 2400000.0 - credited,
						"net_collectible_balance": 2400000.0 - credited,
						"credit_status": ("Partially credited" if credited > 0 else None),
					}
				}
				_, modules, _ = _load_env(
					sql_rows_by_res={"RES-2": [res2_row]},
					other_folio_rows_by_folio={"FOLIO-MASTER": res1_rows},
					other_reservations=other_meta,
					user="fin@harbourview.test",
					has_sales_invoice=True,
					credit_positions=cpos,
				)
				with patch.dict(sys.modules, modules):
					sw = importlib.import_module("kamra.stay_window")
					prev = _AttrDict(check_in_date="2031-03-12", check_out_date="2031-03-15", status="Checked In")
					doc = _AttrDict(
						name="RES-2", property="Crescent Bay", status="Checked In",
						check_in_date="2031-03-12", check_out_date="2031-03-14",
						flags=_AttrDict(
							stay_reversal_path=True,
							stay_reversal={
								"token": "tok",
								"reason": "Finance shortfall check",
								"supervisor_user": "fin@harbourview.test",
								"supervisor_pin": "4321",
							},
						),
						is_new=lambda: False,
						get_doc_before_save=lambda: prev,
					)
					p = sw.plan(doc, "2031-03-12", "2031-03-14", old_check_in="2031-03-12", old_check_out="2031-03-15")
					blk = next(b for b in p["blocked"] if b["code"] == "KMR-STAY-003")
					self.assertEqual(blk.get("required_credit"), 1600000)
					self.assertEqual(blk.get("credited_amount"), int(credited))
					self.assertEqual(blk.get("credit_shortfall"), expected_shortfall)
					with self.assertRaises(_ValidationError) as ctx:
						sw.guard(doc)
					self.assertIn("KMR-STAY-003", str(ctx.exception))
					self.assertIn(expected_text, str(ctx.exception))


if __name__ == "__main__":
	unittest.main()
