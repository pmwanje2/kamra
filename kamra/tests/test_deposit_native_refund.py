# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""K-DEP-1 tests: fail-fast KMR-DEP-001 guard on bridged/governed deposit refunds.

Exercises the real kamra/deposit.py, kamra/refunds.py, kamra/erp_bridge.py, and
kamra/api.py:refund_security_deposit wrapper with a lightweight in-memory Frappe
store and a simulated SiteOps Deposit Waiver Fence (HSP-DEP-003), so it runs
both siteless (``python3 -m unittest``) and inside a Frappe bench.
"""

from __future__ import annotations

import ast
import datetime
import importlib.util
import re
import sys
import unittest
from contextlib import ExitStack
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]

EXPECTED_KMR_DEP_001 = (
	"KMR-DEP-001: On this hotel a deposit refund is a refund request. "
	"Use Deposit \u2192 Request refund; a second person approves it. Nothing was paid out."
)

FORBIDDEN_VENDOR = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)


def _mod(name: str, **attrs) -> ModuleType:
	m = ModuleType(name)
	vars(m).update(attrs)
	return m


class _ValidationError(Exception):
	pass


class _PermissionError(Exception):
	pass


class _Doc(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value

	def save(self, ignore_permissions: bool = False):
		if self._store is not None:
			self._store._save_doc(self)
		return self

	def as_dict(self) -> dict:
		return {k: v for k, v in self.items() if k != "_store"}


class _FakeSite:
	"""Minimal in-memory Frappe store with a Deposit Waiver Fence stub."""

	def __init__(self, *, bridge_scripts: set[str] | None = None):
		self.bridge_scripts: set[str] = set(bridge_scripts or ())
		self.properties: dict[str, dict] = {}
		self.reservations: dict[str, dict] = {}
		self.folios: dict[str, dict] = {}
		self.deposits: dict[str, dict] = {}
		self.till_transactions: list[dict] = []
		self.ledger_entries: list[dict] = []
		self.actions: list[dict] = []
		self.lock_events: list[tuple] = []
		self.savepoints: list[str] = []
		self.rolled_back_savepoints: list[str] = []
		self.released_savepoints: list[str] = []
		self.fence_calls: list[dict] = []
		self.folio_saves: list[str] = []
		self.refund_calls: list[dict] = []
		self.write_order: list[str] = []
		self.throw_calls: list[tuple[str, type | None, str | None]] = []
		self._seq = 0
		self._savepoint_snapshots: dict[str, tuple[dict, dict, list, list]] = {}

	def _next(self, prefix: str) -> str:
		self._seq += 1
		return f"{prefix}-{self._seq:04d}"

	def add_property(self, name: str = "Hotel-1", *, currency: str = "USD"):
		self.properties[name] = {
			"name": name,
			"currency": currency,
			"security_deposit_amount": 0.0,
		}

	def add_reservation(
		self,
		name: str = "RES-1",
		*,
		property: str = "Hotel-1",
		guest: str = "GUEST-1",
		status: str = "Checked In",
	):
		self.reservations[name] = {
			"doctype": "Reservation",
			"name": name,
			"property": property,
			"guest": guest,
			"status": status,
		}

	def add_folio(
		self,
		name: str = "FOL-1",
		*,
		reservation: str = "RES-1",
		property: str = "Hotel-1",
		status: str = "Open",
		payments: list[dict] | None = None,
	):
		rows = []
		for idx, row in enumerate(payments or (), start=1):
			entry = dict(row)
			entry.setdefault("name", f"{name}-PAY-{idx}")
			entry.setdefault("parent", name)
			entry.setdefault("idx", idx)
			entry.setdefault("posting_date", "2026-12-10")
			rows.append(_Doc(entry, _store=None))
		self.folios[name] = {
			"doctype": "Folio",
			"name": name,
			"reservation": reservation,
			"property": property,
			"folio_type": "Guest",
			"status": status,
			"balance": 0.0,
			"payments_total": sum(float(r.get("amount") or 0) for r in rows),
			"payments": rows,
			"charges": [],
		}

	def add_deposit(
		self,
		name: str = "DEP-1",
		*,
		reservation: str = "RES-1",
		property: str = "Hotel-1",
		collected_amount: float = 100.0,
		withheld_amount: float = 0.0,
		refunded_amount: float = 0.0,
		status: str = "Held",
	):
		self.deposits[name] = {
			"doctype": "Security Deposit",
			"name": name,
			"reservation": reservation,
			"property": property,
			"status": status,
			"method": "cash",
			"required_amount": collected_amount,
			"collected_amount": collected_amount,
			"withheld_amount": withheld_amount,
			"refunded_amount": refunded_amount,
			"balance": collected_amount - withheld_amount - refunded_amount,
			"reason": "",
			"refund_reference": "",
			"preauth_hold": None,
			"authorized_amount": 0.0,
			"gateway_auth_ref": None,
			"card_brand": None,
			"card_last4": None,
			"expires_on": None,
			"pending_capture_payment_entry": None,
		}

	def _is_bridged_environment(self) -> bool:
		if self.bridge_scripts & {
			"hospitality_kamra.correct_folio_payment",
			"hospitality_kamra.tax_basis",
			"hospitality_kamra.tender_modes",
		}:
			return True
		for folio in self.folios.values():
			if any(p.get("payment_entry") for p in folio.get("payments") or ()):
				return True
		return False

	def savepoint(self, name: str):
		self.savepoints.append(name)
		self._savepoint_snapshots[name] = (
			{k: dict(v) for k, v in self.deposits.items()},
			{
				k: {**v, "payments": [_Doc(dict(p), _store=None) for p in v["payments"]]}
				for k, v in self.folios.items()
			},
			list(self.till_transactions),
			list(self.ledger_entries),
		)

	def rollback(self, save_point: str | None = None):
		if save_point:
			self.rolled_back_savepoints.append(save_point)
			snap = self._savepoint_snapshots.get(save_point)
			if snap:
				self.deposits, self.folios, self.till_transactions, self.ledger_entries = snap

	def release_savepoint(self, name: str):
		self.released_savepoints.append(name)

	def _save_doc(self, doc: _Doc):
		dt = doc.get("doctype")
		if dt == "Security Deposit":
			self.write_order.append("dep.save")
			prev = self.deposits.get(doc["name"], {})
			prev_refunded = float(prev.get("refunded_amount") or 0)
			new_refunded = float(doc.get("refunded_amount") or 0)
			if self._is_bridged_environment():
				# Mirror SiteOps "Kamra ERP Deposit Waiver Fence" (Before Save):
				# refuses any refunded_amount change not backed by a native Pay PE.
				self.fence_calls.append(
					{
						"name": doc["name"],
						"prev_refunded": prev_refunded,
						"new_refunded": new_refunded,
					}
				)
				if new_refunded != prev_refunded:
					raise _ValidationError(
						"HSP-DEP-003: Deposit amount changes must be backed by this stay's native Folio Payments."
					)
			self.deposits[doc["name"]] = doc.as_dict()
		elif dt == "Folio":
			self.folio_saves.append(doc["name"])
			self.folios[doc["name"]] = doc.as_dict()

	def exists(self, dt: str, name=None) -> bool:
		if dt == "DocType":
			return name == "Security Deposit"
		if dt == "Security Deposit":
			return name in self.deposits
		return False

	def get_value(self, dt: str, filters, fieldname=None, as_dict=False, order_by=None, for_update=False, **kw):
		if dt == "Server Script":
			method = filters.get("api_method") if isinstance(filters, dict) else None
			if method in self.bridge_scripts and filters.get("disabled") == 0:
				return f"SCRIPT::{method}"
			return None
		if dt == "Property":
			prop = self.properties.get(filters) if isinstance(filters, str) else None
			return prop.get(fieldname) if prop else None
		if dt == "Folio Payment":
			parent = filters.get("parent") if isinstance(filters, dict) else None
			kind = filters.get("payment_kind") if isinstance(filters, dict) else None
			folio = self.folios.get(parent)
			if not folio:
				return None
			matches = [p for p in folio["payments"] if kind is None or p.get("payment_kind") == kind]
			if not matches:
				return None
			row = matches[-1] if (order_by or "").endswith("desc") else matches[0]
			return row.get(fieldname)
		table = {
			"Reservation": self.reservations,
			"Folio": self.folios,
			"Security Deposit": self.deposits,
		}.get(dt, {})
		row = self._find_one(table, filters)
		if row is None:
			return None
		if dt == "Security Deposit" and for_update:
			self.lock_events.append(("Security Deposit.get_value", row["name"], True))
		if isinstance(fieldname, list):
			data = {f: row.get(f) for f in fieldname}
			return _Doc(data, _store=None) if as_dict else tuple(data[f] for f in fieldname)
		if as_dict and isinstance(fieldname, str):
			return _Doc({fieldname: row.get(fieldname)}, _store=None)
		return row.get(fieldname)

	def _find_one(self, table: dict[str, dict], filters) -> dict | None:
		if isinstance(filters, str):
			return table.get(filters)
		if isinstance(filters, dict):
			for row in table.values():
				if all(row.get(k) == v for k, v in filters.items()):
					return row
		return None

	def get_doc(self, dt: str, name: str, for_update: bool = False):
		if dt == "Server Script":
			method = name.split("SCRIPT::", 1)[-1]
			return _Doc({"doctype": "Server Script", "name": name, "api_method": method, "script": ""}, _store=None)
		table = {
			"Reservation": self.reservations,
			"Folio": self.folios,
			"Security Deposit": self.deposits,
		}.get(dt, {})
		if name not in table:
			raise KeyError(f"{dt} {name} not found")
		if for_update:
			self.lock_events.append((dt, name, True))
		raw = dict(table[name])
		if dt == "Folio":
			raw["payments"] = [_Doc(dict(p), _store=None) for p in raw.get("payments") or ()]
		return _Doc(raw, _store=self)

	def get_all(self, dt: str, filters=None, fields=None, order_by=None, **kw):
		if dt == "Folio":
			res = (filters or {}).get("reservation")
			return [_Doc({"name": f["name"]}, _store=None) for f in self.folios.values() if f.get("reservation") == res]
		return []

	def refund_folio_payment(
		self,
		folio: str,
		amount: float,
		mode: str,
		reason: str,
		*,
		pin=None,
		ledger: str = "Guest",
		allow_closed: bool = False,
		security_deposit_refund: bool = False,
		tender_validated: bool = False,
	) -> dict:
		self.write_order.append("_refund_folio_payment")
		call_rec = {
			"folio": folio,
			"amount": amount,
			"mode": mode,
			"reason": reason,
			"pin": pin,
			"ledger": ledger,
			"allow_closed": allow_closed,
			"security_deposit_refund": security_deposit_refund,
			"tender_validated": tender_validated,
		}
		self.refund_calls.append(call_rec)
		f = self.folios[folio]
		row_name = self._next("FP-REF")
		row = _Doc(
			{
				"name": row_name,
				"parent": folio,
				"posting_date": "2026-12-10",
				"payment_kind": "Refund",
				"mode": mode,
				"amount": -float(amount),
				"reference": reason,
				"security_deposit_refund": security_deposit_refund,
			},
			_store=None,
		)
		f["payments"].append(row)
		self.folio_saves.append(folio)
		self.till_transactions.append({"folio": folio, "mode": mode, "amount": -float(amount), "kind": "Refund"})
		self.ledger_entries.append(
			{"folio": folio, "ledger": ledger, "debit": float(amount), "credit": 0.0, "description": reason}
		)
		return {"refund": row_name}


def _load_api_refund_wrapper(frappe_mod, require_roles_fn):
	"""Load the real refund_security_deposit function from kamra/api.py."""
	path = KAMRA / "api.py"
	tree = ast.parse(path.read_text(encoding="utf-8"))
	selected = [
		node
		for node in tree.body
		if isinstance(node, ast.FunctionDef) and node.name == "refund_security_deposit"
	]
	assert selected, "refund_security_deposit not found in kamra/api.py"
	ns = {"frappe": frappe_mod, "require_roles": require_roles_fn}
	exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), ns)
	return ns["refund_security_deposit"]


class TestDepositNativeRefundFailFast(unittest.TestCase):
	"""K-DEP-1: fail-fast KMR-DEP-001 on governed/bridged sites; local path intact."""

	def _build_env(self, *, bridge_scripts: set[str] | None = None):
		stack = ExitStack()
		self.addCleanup(stack.close)
		site = _FakeSite(bridge_scripts=bridge_scripts)
		site.add_property("Hotel-1", currency="USD")
		site.add_reservation("RES-1", property="Hotel-1", status="Checked In")

		def _throw(msg, exc=None, title=None):
			cls = exc or _ValidationError
			site.throw_calls.append((msg, cls, title))
			raise cls(msg)

		def _whitelist(*args, **kwargs):
			if args and callable(args[0]):
				return args[0]
			return lambda fn: fn

		def _require_roles(*roles, **kwargs):
			return lambda fn: fn

		def _flt(v=0, precision=None):
			val = float(v or 0)
			return round(val, int(precision)) if precision is not None else val

		frappe_mod = _mod(
			"frappe",
			_=lambda s: s,
			whitelist=_whitelist,
			ValidationError=_ValidationError,
			PermissionError=_PermissionError,
			throw=_throw,
			session=SimpleNamespace(user="desk@hotel.test"),
			flags=SimpleNamespace(),
			local=SimpleNamespace(form_dict={}, request=None),
			response={},
			_dict=dict,
			generate_hash=lambda length=8: "a" * length,
			db=SimpleNamespace(
				exists=site.exists,
				get_value=site.get_value,
				savepoint=site.savepoint,
				rollback=site.rollback,
				release_savepoint=site.release_savepoint,
			),
			get_doc=site.get_doc,
			get_cached_value=site.get_value,
			get_all=site.get_all,
			has_permission=lambda *a, **kw: True,
			get_meta=lambda dt: SimpleNamespace(has_field=lambda f: False),
		)
		frappe_utils = _mod(
			"frappe.utils",
			flt=_flt,
			get_datetime=datetime.datetime.fromisoformat,
			now_datetime=lambda: datetime.datetime(2026, 12, 10, 12, 0, 0),
			nowdate=lambda: "2026-12-10",
		)

		def _security_deposit_row_ids(window):
			return {
				idx
				for idx, p in enumerate(window.get("payments") or ())
				if p.get("payment_kind") == "Security Deposit"
				or (p.get("payment_kind") == "Refund" and p.get("security_deposit_refund"))
			}

		def _allocate_historical(windows, recorded: Decimal) -> dict[str, Decimal]:
			if recorded <= 0:
				return {}
			remaining = recorded
			out: dict[str, Decimal] = {}
			for window, sec_idx in windows:
				collected = sum(
					(
						Decimal(str(window["payments"][i]["amount"]))
						for i in sec_idx
						if window["payments"][i].get("payment_kind") == "Security Deposit"
					),
					Decimal(0),
				)
				take = min(remaining, collected)
				if take > 0:
					out[window["name"]] = take
					remaining -= take
			return out

		def _refundable_security(window, sec_idx, historical: Decimal) -> Decimal:
			total = sum(
				(Decimal(str(window["payments"][i]["amount"])) for i in sec_idx),
				Decimal(0),
			)
			return max(Decimal(0), total - historical)

		def _guest_security_windows(reservation, prop, *, for_update: bool = False):
			site.lock_events.append(("guest_security_windows", reservation, for_update))
			return sorted(
				name
				for name, f in site.folios.items()
				if f.get("reservation") == reservation
				and f.get("property") == prop
				and f.get("folio_type") == "Guest"
			)

		def _lock_guest_deposit_windows(reservation):
			site.lock_events.append(("lock_guest_deposit_windows", reservation, True))

		def _money(val) -> Decimal:
			return Decimal(str(val or 0))

		def _round_currency(val, places: int) -> float:
			unit = Decimal(1).scaleb(-places)
			return float(Decimal(str(val)).quantize(unit, rounding=ROUND_HALF_UP))

		def _parse_currency_amount(raw, places: int) -> Decimal:
			unit = Decimal(1).scaleb(-places)
			return Decimal(str(raw)).quantize(unit, rounding=ROUND_HALF_UP)

		folio_mod = _mod(
			"kamra.folio",
			_security_deposit_row_ids=_security_deposit_row_ids,
			allocate_historical_security_refunds=_allocate_historical,
			guest_security_windows=_guest_security_windows,
			lock_guest_deposit_windows=_lock_guest_deposit_windows,
			refundable_security_on_folio=_refundable_security,
		)
		ledger_mod = _mod(
			"kamra.ledger",
			_currency_places=lambda prop: 2,
			_fmt_currency=lambda amt, places: f"{float(amt):,.{places}f}",
			_money=_money,
			_parse_currency_amount=_parse_currency_amount,
			_round_currency=_round_currency,
		)
		loc_mod = _mod("kamra.localization", assert_payment_mode=lambda prop, mode, pack_only=False: None)
		savings_mod = _mod("kamra.savings", log_action=lambda *args, **kwargs: site.actions.append({"args": args, "kwargs": kwargs}))
		crs_mod = _mod("kamra.crs", assert_property_access=lambda prop: None)
		authz_mod = _mod("kamra.authz", require_roles=_require_roles)
		api_mod = _mod("kamra.api", _refund_folio_payment=site.refund_folio_payment)
		receipt_mod = _mod("kamra.receipt_voucher", receipt_voucher=lambda folio, p: (p.get("payment_entry"), bool(p.get("payment_entry"))))

		kamra_pkg = _mod("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]

		stubs = {
			"frappe": frappe_mod,
			"frappe.utils": frappe_utils,
			"kamra": kamra_pkg,
			"kamra.api": api_mod,
			"kamra.authz": authz_mod,
			"kamra.crs": crs_mod,
			"kamra.folio": folio_mod,
			"kamra.ledger": ledger_mod,
			"kamra.localization": loc_mod,
			"kamra.receipt_voucher": receipt_mod,
			"kamra.savings": savings_mod,
		}
		stack.enter_context(patch.dict(sys.modules, stubs))

		# Load real kamra/erp_bridge.py, kamra/refunds.py, and kamra/deposit.py under the stubs.
		for mod_name, rel_path in (
			("kamra.erp_bridge", KAMRA / "erp_bridge.py"),
			("kamra.refunds", KAMRA / "refunds.py"),
			("kamra.deposit", KAMRA / "deposit.py"),
		):
			spec = importlib.util.spec_from_file_location(mod_name, rel_path)
			loaded = importlib.util.module_from_spec(spec)
			sys.modules[mod_name] = loaded
			setattr(kamra_pkg, mod_name.split(".", 1)[1], loaded)
			spec.loader.exec_module(loaded)

		refund_security_deposit = _load_api_refund_wrapper(frappe_mod, _require_roles)
		api_mod.refund_security_deposit = refund_security_deposit

		return SimpleNamespace(
			site=site,
			frappe=frappe_mod,
			deposit=sys.modules["kamra.deposit"],
			refunds=sys.modules["kamra.refunds"],
			erp_bridge=sys.modules["kamra.erp_bridge"],
			refund_security_deposit=refund_security_deposit,
		)

	# --- D1: Bridged site fail-fast (linked payment_entry, correction script, is_bridge_active) ---

	def test_d1_bridged_payment_entry_refuses_kmr_dep_001_before_fence(self):
		"""D1: window row carries payment_entry (even with bridge scripts off) -> KMR-DEP-001, fence untouched."""
		env = self._build_env(bridge_scripts=set())
		env.site.add_folio(
			"FOL-1",
			payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "ACC-PAY-0001"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		with self.assertRaisesRegex(_ValidationError, re.escape(EXPECTED_KMR_DEP_001)):
			env.refund_security_deposit("RES-1", 100.0, mode="Cash")

		self.assertEqual(env.site.deposits["DEP-1"]["refunded_amount"], 0.0)
		self.assertEqual(env.site.deposits["DEP-1"]["balance"], 100.0)
		self.assertEqual(env.site.deposits["DEP-1"]["status"], "Held")
		self.assertEqual(len(env.site.folios["FOL-1"]["payments"]), 1)
		self.assertEqual(env.site.fence_calls, [], "Deposit Waiver Fence must not be reached on bridged sites")
		self.assertEqual(env.site.savepoints, [], "No savepoint should open before KMR-DEP-001 refusal")
		self.assertEqual(env.site.refund_calls, [])
		self.assertEqual(env.site.till_transactions, [])
		self.assertEqual(env.site.ledger_entries, [])
		self.assertEqual(env.site.actions, [])
		# Lock order invariant (§1.1): Reservation, guest windows, SD, then Folio windows locked before refusal.
		self.assertEqual(
			env.site.lock_events[:5],
			[
				("Reservation", "RES-1", True),
				("lock_guest_deposit_windows", "RES-1", True),
				("Security Deposit.get_value", "DEP-1", True),
				("Security Deposit", "DEP-1", True),
				("guest_security_windows", "RES-1", True),
			],
		)
		self.assertIn(("Folio", "FOL-1", True), env.site.lock_events)

	def test_d1_bridged_via_correction_script_refuses_kmr_dep_001(self):
		"""D1: bridge correction script enabled with unlinked row -> KMR-DEP-001, fence untouched."""
		env = self._build_env(bridge_scripts={"hospitality_kamra.correct_folio_payment"})
		env.site.add_folio(
			"FOL-1",
			payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": None}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		with self.assertRaisesRegex(_ValidationError, re.escape(EXPECTED_KMR_DEP_001)):
			env.deposit.refund_deposit("RES-1", 100.0, mode="Cash")

		self.assertEqual(env.site.deposits["DEP-1"]["refunded_amount"], 0.0)
		self.assertEqual(env.site.fence_calls, [])
		self.assertEqual(env.site.savepoints, [])
		self.assertEqual(env.site.refund_calls, [])
		self.assertEqual(len(env.site.folios["FOL-1"]["payments"]), 1)

	def test_d1_bridged_via_is_bridge_active_refuses_kmr_dep_001(self):
		"""D1: erp_bridge.is_bridge_active() True (tax_basis or tender_modes) -> KMR-DEP-001."""
		for script_method in ("hospitality_kamra.tax_basis", "hospitality_kamra.tender_modes"):
			with self.subTest(script_method=script_method):
				env = self._build_env(bridge_scripts={script_method})
				env.site.add_folio(
					"FOL-1",
					payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": None}],
				)
				env.site.add_deposit("DEP-1", collected_amount=100.0)

				with self.assertRaisesRegex(_ValidationError, re.escape(EXPECTED_KMR_DEP_001)):
					env.deposit.refund_deposit("RES-1", 100.0, mode="Cash")

				self.assertEqual(env.site.deposits["DEP-1"]["refunded_amount"], 0.0)
				self.assertEqual(env.site.fence_calls, [])
				self.assertEqual(env.site.savepoints, [])
				self.assertEqual(env.site.refund_calls, [])

	def test_d1_bridged_multi_window_second_window_linked_refuses_kmr_dep_001(self):
		"""D1: any linked window on the stay triggers KMR-DEP-001 even when targeting an unlinked window."""
		env = self._build_env(bridge_scripts=set())
		env.site.add_folio(
			"FOL-1",
			payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 60.0, "payment_entry": None}],
		)
		env.site.add_folio(
			"FOL-2",
			payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 40.0, "payment_entry": "ACC-PAY-0002"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		with self.assertRaisesRegex(_ValidationError, re.escape(EXPECTED_KMR_DEP_001)):
			env.deposit.refund_deposit("RES-1", 50.0, mode="Cash", folio="FOL-1")

		self.assertEqual(env.site.deposits["DEP-1"]["refunded_amount"], 0.0)
		self.assertEqual(env.site.fence_calls, [])
		self.assertEqual(env.site.savepoints, [])
		self.assertEqual(env.site.refund_calls, [])

	def test_d1_bridged_empty_windows_edge_case_never_sneaks_past(self):
		"""D1 edge case: active bridge with empty guest windows still raises KMR-DEP-001; non-bridged keeps original error."""
		bridged = self._build_env(bridge_scripts={"hospitality_kamra.tax_basis"})
		bridged.site.add_deposit("DEP-1", collected_amount=100.0)
		with self.assertRaisesRegex(_ValidationError, re.escape(EXPECTED_KMR_DEP_001)):
			bridged.deposit.refund_deposit("RES-1", 100.0, mode="Cash")
		self.assertEqual(bridged.site.fence_calls, [])
		self.assertEqual(bridged.site.savepoints, [])

		local = self._build_env(bridge_scripts=set())
		local.site.add_deposit("DEP-1", collected_amount=100.0)
		with self.assertRaisesRegex(_ValidationError, r"No guest folio for this stay\."):
			local.deposit.refund_deposit("RES-1", 100.0, mode="Cash")

	# --- D2: Non-bridged site regression guard ---

	def test_d2_non_bridged_local_refund_path_unchanged(self):
		"""D2: non-bridged site keeps local refund path, write order, till, ledger, and settled SD intact."""
		env = self._build_env(bridge_scripts=set())
		env.site.add_folio(
			"FOL-1",
			payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": None}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		state = env.refund_security_deposit("RES-1", 100.0, mode="Cash", note="Returned at desk")

		self.assertEqual(env.site.write_order, ["dep.save", "_refund_folio_payment"])
		self.assertEqual(env.site.deposits["DEP-1"]["refunded_amount"], 100.0)
		self.assertEqual(env.site.deposits["DEP-1"]["balance"], 0.0)
		self.assertEqual(env.site.deposits["DEP-1"]["status"], "Refunded")
		self.assertEqual(state["status"], "Refunded")
		self.assertEqual(state["held"], 0.0)
		self.assertEqual(state["refunded"], 100.0)
		self.assertEqual(len(state["rows"]), 1)
		self.assertEqual(state["rows"][0]["folio"], "FOL-1")
		self.assertEqual(state["rows"][0]["kind"], "Refund")
		self.assertEqual(len(env.site.folios["FOL-1"]["payments"]), 2)
		self.assertEqual(env.site.folios["FOL-1"]["payments"][-1]["payment_kind"], "Refund")
		self.assertEqual(env.site.folios["FOL-1"]["payments"][-1]["amount"], -100.0)
		self.assertEqual(len(env.site.till_transactions), 1)
		self.assertEqual(env.site.till_transactions[0]["amount"], -100.0)
		self.assertEqual(len(env.site.ledger_entries), 1)
		self.assertEqual(env.site.ledger_entries[0]["ledger"], "Deposit")
		self.assertEqual(env.site.ledger_entries[0]["debit"], 100.0)
		self.assertEqual(len(env.site.refund_calls), 1)
		self.assertEqual(env.site.refund_calls[0]["ledger"], "Deposit")
		self.assertTrue(env.site.refund_calls[0]["allow_closed"])
		self.assertTrue(env.site.refund_calls[0]["security_deposit_refund"])
		self.assertTrue(env.site.refund_calls[0]["tender_validated"])
		self.assertEqual(len(env.site.savepoints), 1)
		self.assertEqual(env.site.released_savepoints, env.site.savepoints)
		self.assertEqual(env.site.rolled_back_savepoints, [])
		self.assertEqual(len(env.site.actions), 1)

	# --- D3: Bridged site with closed folio window (allow_closed=True) ---

	def test_d3_bridged_closed_folio_window_refuses_kmr_dep_001_before_any_write(self):
		"""D3: bridged site with Closed guest folio refuses with KMR-DEP-001 before any write or fence call."""
		cases = (
			("linked_payment_entry", set(), "ACC-PAY-CLOSED"),
			("bridge_active_script", {"hospitality_kamra.tax_basis"}, None),
		)
		for label, scripts, payment_entry in cases:
			with self.subTest(case=label):
				env = self._build_env(bridge_scripts=scripts)
				env.site.add_folio(
					"FOL-CLOSED",
					status="Closed",
					payments=[
						{
							"payment_kind": "Security Deposit",
							"mode": "Cash",
							"amount": 100.0,
							"payment_entry": payment_entry,
						}
					],
				)
				env.site.add_deposit("DEP-1", collected_amount=100.0)

				with self.assertRaisesRegex(_ValidationError, re.escape(EXPECTED_KMR_DEP_001)):
					env.deposit.refund_deposit("RES-1", 100.0, mode="Cash")

				self.assertEqual(env.site.savepoints, [])
				self.assertEqual(env.site.fence_calls, [])
				self.assertEqual(env.site.folio_saves, [])
				self.assertEqual(env.site.refund_calls, [])
				self.assertEqual(env.site.write_order, [])
				self.assertEqual(env.site.deposits["DEP-1"]["refunded_amount"], 0.0)
				self.assertEqual(env.site.deposits["DEP-1"]["balance"], 100.0)
				self.assertEqual(len(env.site.folios["FOL-CLOSED"]["payments"]), 1)

	# --- ADR-0058 + KMR-RFD-001 parity + white-label contract ---

	def test_kmr_dep_001_mirrors_kmr_rfd_001_throw_shape_and_white_label(self):
		"""KMR-DEP-001 matches KMR-RFD-001's ValidationError + title shape and leaks no vendor names."""
		env = self._build_env(bridge_scripts={"hospitality_kamra.correct_folio_payment"})
		env.site.add_folio(
			"FOL-1",
			payments=[{"payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "ACC-PAY-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		with self.assertRaises(_ValidationError):
			env.refunds.guard_local(env.site.get_doc("Folio", "FOL-1"))
		rfd_msg, rfd_exc, rfd_title = env.site.throw_calls[-1]

		with self.assertRaises(_ValidationError):
			env.deposit.refund_deposit("RES-1", 100.0, mode="Cash")
		self.assertEqual(len(env.site.throw_calls), 2, "refund_deposit must refuse via frappe.throw before hitting the fence")
		dep_msg, dep_exc, dep_title = env.site.throw_calls[-1]

		self.assertIs(dep_exc, rfd_exc)
		self.assertEqual(dep_title, rfd_title)
		self.assertEqual(dep_msg, EXPECTED_KMR_DEP_001)
		self.assertIn("KMR-RFD-001", rfd_msg)
		self.assertIn("KMR-DEP-001", dep_msg)
		self.assertIsNone(FORBIDDEN_VENDOR.search(dep_msg), f"White-label leak in refusal: {dep_msg!r}")


if __name__ == "__main__":
	unittest.main()
