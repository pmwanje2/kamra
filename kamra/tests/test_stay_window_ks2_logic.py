"""Siteless unit tests for K-S2 shares, groups, OTA hold, audited sign-off, and ERP credit notes.

Runs directly via ``python3 -m unittest kamra.tests.test_stay_window_ks2_logic``
without requiring a Frappe bench.
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import importlib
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
	share_members=None,
	has_posted_share=False,
	business_date="2031-03-12",
	places=0,
	user="desk@harbourview.test",
	user_roles=None,
	can_read_folio=True,
	agent_origin=False,
	manager_resign_on=True,
	verify_supervisor_fn=None,
	credit_positions=None,
	has_sales_invoice=False,
):
	user_roles = user_roles or {"desk@harbourview.test": ["Front Desk"], "fin@harbourview.test": ["Finance"]}
	sql_rows_by_res = sql_rows_by_res or {}
	waivers = []
	logs = []
	voided_calls = []

	frappe = ModuleType("frappe")
	frappe.ValidationError = _ValidationError
	frappe.PermissionError = _PermissionError
	frappe.QueryDeadlockError = _DeadlockError
	frappe._ = lambda text: text
	frappe._dict = _AttrDict
	frappe.session = SimpleNamespace(user=user)
	frappe.flags = _AttrDict()
	frappe.local = SimpleNamespace(response={})

	def _throw(msg, exc=None, title=None):
		raise (exc or _ValidationError)(msg)

	frappe.throw = _throw
	if callable(can_read_folio):
		frappe.has_permission = lambda doctype, ptype="read", doc=None, user=None: (
			can_read_folio(doc) if doctype == "Folio" else True
		)
	else:
		frappe.has_permission = lambda doctype, ptype="read", doc=None, user=None: (
			can_read_folio if doctype == "Folio" else True
		)
	frappe.get_roles = lambda u=None: list(user_roles.get(u or frappe.session.user, []))
	frappe.get_meta = lambda dt: SimpleNamespace(
		has_field=lambda f: (dt == "Folio" and f == "sales_invoice" and has_sales_invoice)
	)
	frappe.get_doc = lambda dt, name, for_update=False: _AttrDict(
		doctype=dt, name=name, property="Crescent Bay", charges=[], grand_total=400000, balance=400000
	)

	def _sql(query, params=None, as_dict=False):
		params = params or {}
		if "SELECT DISTINCT fc.parent AS folio" in query:
			res_param = params.get("res")
			res_list = params.get("res_list") or ([res_param] if res_param else [])
			folios = set()
			for r in res_list:
				for row in sql_rows_by_res.get(r, []):
					folios.add(row["folio"])
			return [{"folio": f} for f in sorted(folios)]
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
	folio_mod.credit_note_positions = lambda folios, prop, read_note_numbers=True: [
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
	return frappe, modules, SimpleNamespace(waivers=waivers, logs=logs, voided_calls=voided_calls)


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
		frappe, modules, rec = _load_env(sql_rows_by_res=rows, share_members=members)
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
		frappe, modules, _ = _load_env(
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
		frappe_r, modules_r, _ = _load_env(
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
		frappe, modules, _ = _load_env(sql_rows_by_res={}, share_members=members, has_posted_share=True)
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
		frappe, modules, rec = _load_env(sql_rows_by_res=rows, user="desk@harbourview.test", manager_resign_on=True)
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
		frappe2, modules2, rec2 = _load_env(sql_rows_by_res=rows, user="fin@harbourview.test", manager_resign_on=False)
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
		frappe, modules, rec = _load_env(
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
		frappe2, modules2, _ = _load_env(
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


if __name__ == "__main__":
	unittest.main()
