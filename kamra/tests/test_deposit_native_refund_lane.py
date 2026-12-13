# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""K-DEP-2 tests: native security-deposit refund request & checkout routing.

Exercises the real kamra/refunds.py, kamra/deposit.py, kamra/checkout.py,
kamra/erp_bridge.py, and kamra/api.py deposit refund wrappers under a
lightweight in-memory Frappe store (runs both siteless via
``python3 -m unittest`` and inside a Frappe bench).

Covers architecture spec §2.5 (D4-D10), OD-6 (checkout deferral rules),
OD-7 (approval_policy & within_limit reuse), KMR-DEP-002 / KMR-DEP-003,
options deposit group, checkout_blocks deposit_refund kind, deposit_state
refund_lane, and legacy/K-DEP-1 fallback preservation.
"""

from __future__ import annotations

import ast
import csv
import datetime
import importlib.util
import re
import sys
import unittest
from contextlib import ExitStack, contextmanager
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

KAMRA = Path(__file__).resolve().parents[1]

FORBIDDEN_VENDOR = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)

REQUIRED_PE_FIELDS = {
	"kamra_correction_lane",
	"kamra_cross_tender",
	"kamra_agent_origin",
	"kamra_refund_destination",
	"kamra_correction_row",
	"custom_refund_approved_amount",
	"kamra_payment_kind",
}


def _mod(name: str, **attrs) -> ModuleType:
	m = ModuleType(name)
	vars(m).update(attrs)
	return m


class _ValidationError(Exception):
	pass


class _PermissionError(Exception):
	pass


class _QueryDeadlockError(Exception):
	pass


class _DoesNotExistError(Exception):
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

	def db_set(self, field, value, update_modified: bool = True):
		self[field] = value
		if self._store is not None and self.get("doctype") == "Payment Entry":
			self._store.payment_entries[self["name"]][field] = value

	def has_permission(self, perm: str = "read") -> bool:
		return True

	def reload(self):
		if self._store is not None and self.get("doctype") == "Folio":
			fresh = self._store.folios[self["name"]]
			self.update(fresh)
		return self

	def add_comment(self, comment_type: str, text: str):
		if self._store is not None:
			self._store.comments.append((self.get("name"), comment_type, text))

	def as_dict(self) -> dict:
		return {k: v for k, v in self.items() if k != "_store"}


class _FakeHooks:
	def __init__(self):
		self._functions = []


class _FakeDepositNativeSite:
	"""In-memory Frappe store supporting K-DEP-2 governed deposit refunds & checkout."""

	def __init__(
		self,
		*,
		script_body: str = "",
		workflow_active: bool = True,
		pe_fields: set[str] | None = None,
		bridge_scripts: set[str] | None = None,
		approval_limit: float = 75.0,
		approver_role: str = "Accounts Manager",
		till_open: bool = True,
		till_session: str | None = "TILL-1",
		checkout_with_pending_refund: int = 0,
		user: str = "desk@hotel.test",
		roles: list[str] | None = None,
		interactive_session: bool = True,
		has_payment_entry_doctype: bool = True,
	):
		self.script_body = script_body
		self.workflow_active = workflow_active
		self.pe_fields = set(REQUIRED_PE_FIELDS if pe_fields is None else pe_fields)
		self.bridge_scripts = set(bridge_scripts or ())
		self.approval_limit = approval_limit
		self.approver_role = approver_role
		self.till_open = till_open
		self.till_session = till_session
		self.checkout_with_pending_refund = checkout_with_pending_refund
		self.user = user
		self.roles = list(roles or ["Front Desk"])
		self.roles_by_user: dict[str, list[str]] = {
			"desk@hotel.test": list(self.roles),
			"manager@hotel.test": [approver_role],
		}
		self.interactive_session = interactive_session
		self.has_payment_entry_doctype = has_payment_entry_doctype

		self.properties: dict[str, dict] = {}
		self.reservations: dict[str, dict] = {}
		self.folios: dict[str, dict] = {}
		self.deposits: dict[str, dict] = {}
		self.payment_entries: dict[str, dict] = {}
		self.reason_codes: list[dict] = [
			{"code": "CLOSED", "description": "Original card closed or expired"},
			{"code": "GUEST-REQ", "description": "Guest requested alternate tender"},
		]
		self.enabled_modes: list[str] = ["Cash", "Card", "Bank Transfer"]
		self.workflow_transitions: list[dict] = [
			{"parent": "Payment Entry Refund Workflow", "parenttype": "Workflow", "state": "Draft", "action": "Refund Within Limit", "allowed": "Front Desk", "next_state": "Submitted"},
			{"parent": "Payment Entry Refund Workflow", "parenttype": "Workflow", "state": "Draft", "action": "Approve Refund", "allowed": approver_role, "next_state": "Refund Approved"},
			{"parent": "Payment Entry Refund Workflow", "parenttype": "Workflow", "state": "Draft", "action": "Submit for Approval", "allowed": "Front Desk", "next_state": "Pending Approval"},
			{"parent": "Payment Entry Refund Workflow", "parenttype": "Workflow", "state": "Pending Approval", "action": "Release", "allowed": approver_role, "next_state": "Submitted"},
			{"parent": "Payment Entry Refund Workflow", "parenttype": "Workflow", "state": "Pending Approval", "action": "Reject", "allowed": approver_role, "next_state": "Rejected"},
			{"parent": "Payment Entry Refund Workflow", "parenttype": "Workflow", "state": "Refund Approved", "action": "Pay Out Refund", "allowed": "Front Desk", "next_state": "Submitted"},
		]

		self.lock_events: list[tuple] = []
		self.bridge_calls: list[tuple[str, dict]] = []
		self.fence_calls: list[dict] = []
		self.throw_calls: list[tuple[str, type | None, str | None]] = []
		self.actions: list[dict] = []
		self.comments: list[tuple] = []
		self.refund_calls: list[dict] = []
		self.savepoints: list[str] = []
		self.rolled_back_savepoints: list[str] = []
		self.released_savepoints: list[str] = []
		self.after_commit = _FakeHooks()
		self.before_commit = _FakeHooks()
		self._seq = 0
		self._savepoint_snapshots: dict[str, tuple] = {}
		self.override_bridge_pe_row: str | None = None

	def _next(self, prefix: str) -> str:
		self._seq += 1
		return f"{prefix}-{self._seq:04d}"

	def add_property(self, name: str = "Hotel-1", *, currency: str = "USD", company: str = "Hotel Co"):
		self.properties[name] = {
			"name": name,
			"currency": currency,
			"custom_company": company,
			"security_deposit_amount": 100.0,
			"require_cashier_pin": 0,
		}

	def add_reservation(
		self,
		name: str = "RES-1",
		*,
		property: str = "Hotel-1",
		guest: str = "GUEST-1",
		guest_name: str = "Alex Guest",
		status: str = "Checked In",
		check_in_date: str = "2026-12-10",
		check_out_date: str = "2026-12-12",
		room: str = "ROOM-101",
		room_type: str = "Deluxe",
	):
		self.reservations[name] = {
			"doctype": "Reservation",
			"name": name,
			"property": property,
			"guest": guest,
			"guest_name": guest_name,
			"status": status,
			"check_in_date": check_in_date,
			"check_out_date": check_out_date,
			"room": room,
			"room_type": room_type,
			"adults": 2,
			"children": 0,
			"company": None,
			"group_booking": None,
		}

	def add_folio(
		self,
		name: str = "FOL-1",
		*,
		reservation: str = "RES-1",
		property: str = "Hotel-1",
		customer: str = "CUST-1",
		status: str = "Open",
		balance: float = 0.0,
		payments: list[dict] | None = None,
		charges: list[dict] | None = None,
	):
		rows = []
		for idx, row in enumerate(payments or (), start=1):
			entry = dict(row)
			entry.setdefault("name", f"{name}-PAY-{idx}")
			entry.setdefault("parent", name)
			entry.setdefault("idx", idx)
			entry.setdefault("posting_date", "2026-12-10")
			rows.append(_Doc(entry, _store=None))
			pe_name = entry.get("payment_entry")
			if pe_name and pe_name not in self.payment_entries:
				self.payment_entries[pe_name] = {
					"doctype": "Payment Entry",
					"name": pe_name,
					"payment_type": "Receive",
					"docstatus": 1,
					"company": self.properties.get(property, {}).get("custom_company", "Hotel Co"),
					"party_type": "Customer",
					"party": customer,
					"mode_of_payment": entry.get("mode", "Cash"),
					"paid_amount": float(entry.get("amount") or 0),
					"base_paid_amount": float(entry.get("amount") or 0),
					"received_amount": float(entry.get("amount") or 0),
					"paid_from_account_currency": self.properties.get(property, {}).get("currency", "USD"),
					"paid_to_account_currency": self.properties.get(property, {}).get("currency", "USD"),
					"kamra_ref": name,
					"kamra_payment_kind": entry.get("payment_kind") or "Payment",
				}
		self.folios[name] = {
			"doctype": "Folio",
			"name": name,
			"reservation": reservation,
			"property": property,
			"customer": customer,
			"folio_type": "Guest",
			"status": status,
			"invoice_number": None,
			"sales_invoice": None,
			"balance": float(balance),
			"grand_total": 0.0,
			"payments_total": sum(
				float(r.get("amount") or 0) for r in rows if r.get("payment_kind") != "Security Deposit"
			),
			"payments": rows,
			"charges": list(charges or ()),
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
			"method": "payment",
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

	def add_draft_deposit_pe(
		self,
		name: str = "ACC-PAY-DRF-1",
		*,
		folio: str = "FOL-1",
		source_row: str = "FOL-1-PAY-1",
		amount: float = 60.0,
		destination_mode: str = "Cash",
		workflow_state: str = "Draft",
		lane: str = "desk",
		cross_tender: int = 0,
		idempotency_key: str = "existing-dep-key",
		owner: str | None = None,
		currency: str = "USD",
		kamra_payment_kind: str = "Security Deposit",
		docstatus: int = 0,
	) -> dict:
		fdoc = self.folios[folio]
		prop = self.properties.get(fdoc["property"], {})
		pe = {
			"doctype": "Payment Entry",
			"name": name,
			"payment_type": "Pay",
			"docstatus": docstatus,
			"owner": owner or self.user,
			"modified_by": owner or self.user,
			"company": prop.get("custom_company", "Hotel Co"),
			"party_type": "Customer",
			"party": fdoc["customer"],
			"mode_of_payment": destination_mode,
			"paid_amount": float(amount),
			"base_paid_amount": float(amount),
			"received_amount": float(amount),
			"paid_from_account_currency": currency,
			"paid_to_account_currency": currency,
			"source_exchange_rate": 1.0,
			"workflow_state": workflow_state,
			"custom_refund_approved_amount": float(amount) if workflow_state == "Refund Approved" else 0.0,
			"kamra_ref": folio,
			"kamra_payment_kind": kamra_payment_kind,
			"kamra_correction_row": source_row,
			"kamra_correction_key": idempotency_key,
			"kamra_correction_lane": lane,
			"kamra_cross_tender": int(cross_tender),
			"kamra_refund_destination": destination_mode,
			"kamra_agent_origin": 0,
			"creation": datetime.datetime(2026, 12, 10, 12, 0, 0),
		}
		self.payment_entries[name] = pe
		return pe

	def simulate_payment_copy_submit(
		self,
		*,
		deposit_name: str = "DEP-1",
		folio: str = "FOL-1",
		source_row: str = "FOL-1-PAY-1",
		amount: float = 100.0,
		mode: str = "Cash",
		pe_name: str = "ACC-PAY-SUBMITTED-1",
	):
		"""Simulate SiteOps Payment Copy on submit of a Security Deposit Pay PE (D8)."""
		fdoc = self.folios[folio]
		prop = self.properties.get(fdoc["property"], {})
		self.payment_entries[pe_name] = {
			"doctype": "Payment Entry",
			"name": pe_name,
			"payment_type": "Pay",
			"docstatus": 1,
			"owner": self.user,
			"modified_by": self.user,
			"company": prop.get("custom_company", "Hotel Co"),
			"party_type": "Customer",
			"party": fdoc["customer"],
			"mode_of_payment": mode,
			"paid_amount": float(amount),
			"base_paid_amount": float(amount),
			"received_amount": float(amount),
			"paid_from_account_currency": prop.get("currency", "USD"),
			"paid_to_account_currency": prop.get("currency", "USD"),
			"workflow_state": "Submitted",
			"kamra_ref": folio,
			"kamra_payment_kind": "Security Deposit",
			"kamra_correction_row": source_row,
			"kamra_correction_key": f"submitted-{pe_name}",
			"kamra_correction_lane": "desk",
			"kamra_cross_tender": 0,
			"kamra_refund_destination": mode,
		}
		fdoc["payments"].append(
			_Doc(
				{
					"name": self._next("FP-REF"),
					"parent": folio,
					"idx": len(fdoc["payments"]) + 1,
					"posting_date": "2026-12-10",
					"payment_kind": "Refund",
					"mode": mode,
					"amount": -float(amount),
					"refund_of": source_row,
					"payment_entry": pe_name,
					"security_deposit_refund": True,
				},
				_store=None,
			)
		)
		dep = self.deposits[deposit_name]
		dep["refunded_amount"] = float(dep["refunded_amount"]) + float(amount)
		dep["balance"] = max(
			0.0,
			float(dep["collected_amount"]) - float(dep["withheld_amount"]) - float(dep["refunded_amount"]),
		)
		if dep["balance"] <= 0:
			dep["status"] = "Refunded"

	def execute_bridge(self, script, args, approver=None):
		self.bridge_calls.append((script.api_method if hasattr(script, "api_method") else str(script), dict(args)))
		key = args["idempotency_key"]
		for existing in self.payment_entries.values():
			if existing.get("kamra_correction_key") == key and existing.get("kamra_ref") == args["folio"]:
				return {"doctype": "Payment Entry", "name": existing["name"], "idempotent_replay": 1}
		pe_name = self._next("ACC-PAY-DEP")
		fdoc = self.folios[args["folio"]]
		prop = self.properties.get(fdoc["property"], {})
		cur = prop.get("currency", "USD")
		row_name = self.override_bridge_pe_row if self.override_bridge_pe_row is not None else args["payment_row"]
		pe = {
			"doctype": "Payment Entry",
			"name": pe_name,
			"payment_type": "Pay",
			"docstatus": 0,
			"owner": self.user,
			"modified_by": self.user,
			"company": prop.get("custom_company", "Hotel Co"),
			"party_type": "Customer",
			"party": fdoc["customer"],
			"mode_of_payment": args["destination_mode"],
			"paid_amount": float(args["amount"]),
			"base_paid_amount": float(args["amount"]),
			"received_amount": float(args["amount"]),
			"paid_from_account_currency": cur,
			"paid_to_account_currency": cur,
			"source_exchange_rate": 1.0,
			"workflow_state": "Draft",
			"custom_refund_approved_amount": 0.0,
			"kamra_ref": args["folio"],
			"kamra_payment_kind": "Security Deposit" if args.get("action") == "deposit_refund" else "Refund",
			"kamra_correction_row": row_name,
			"kamra_correction_key": key,
			"kamra_correction_lane": args["lane"],
			"kamra_cross_tender": int(args["cross_tender"]),
			"kamra_agent_origin": int(args.get("kamra_agent_origin") or 0),
			"creation": datetime.datetime(2026, 12, 10, 12, 5, 0),
		}
		self.payment_entries[pe_name] = pe
		return {"doctype": "Payment Entry", "name": pe_name, "idempotent_replay": 0}

	def savepoint(self, name: str):
		self.savepoints.append(name)
		self._savepoint_snapshots[name] = (
			{k: dict(v) for k, v in self.deposits.items()},
			{
				k: {**v, "payments": [_Doc(dict(p), _store=None) for p in v["payments"]]}
				for k, v in self.folios.items()
			},
			{k: dict(v) for k, v in self.payment_entries.items()},
		)

	def rollback(self, save_point: str | None = None):
		if save_point:
			self.rolled_back_savepoints.append(save_point)
			snap = self._savepoint_snapshots.get(save_point)
			if snap:
				self.deposits, self.folios, self.payment_entries = snap

	def release_savepoint(self, name: str):
		self.released_savepoints.append(name)

	def _save_doc(self, doc: _Doc):
		dt = doc.get("doctype")
		if dt == "Security Deposit":
			self.deposits[doc["name"]] = doc.as_dict()
		elif dt == "Folio":
			self.folios[doc["name"]] = doc.as_dict()
		elif dt == "Payment Entry":
			self.payment_entries[doc["name"]] = doc.as_dict()

	def _matches(self, row: dict, filters) -> bool:
		if not filters:
			return True
		if isinstance(filters, str):
			return row.get("name") == filters
		for key, expected in filters.items():
			val = row.get(key)
			if isinstance(expected, (list, tuple)) and len(expected) == 2:
				op, operand = expected
				if op == "in":
					if val not in operand:
						return False
				elif op == "not in":
					if val in operand:
						return False
				elif op == "is":
					if operand == "set" and not val:
						return False
					if operand == "not set" and val:
						return False
				elif op == "!=":
					if val == operand:
						return False
				elif op == "like":
					prefix = str(operand).rstrip("%")
					if not str(val or "").startswith(prefix):
						return False
			else:
				if val != expected:
					return False
		return True

	def exists(self, dt: str, name=None) -> bool:
		if dt == "DocType":
			allowed = {"Security Deposit", "Approval Limit"}
			if self.has_payment_entry_doctype:
				allowed.add("Payment Entry")
			return name in allowed
		if dt == "Folio":
			return name in self.folios
		if dt == "Approval Limit":
			return name in {p.get("custom_company") for p in self.properties.values()}
		if dt == "Security Deposit":
			return name in self.deposits
		if dt == "Payment Entry":
			if isinstance(name, dict):
				return any(self._matches(r, name) for r in self.payment_entries.values())
			return name in self.payment_entries
		return False

	def get_value(self, dt: str, filters, fieldname=None, as_dict=False, order_by=None, for_update=False, **kw):
		if dt == "Server Script":
			method = filters.get("api_method") if isinstance(filters, dict) else None
			if method in self.bridge_scripts and filters.get("disabled") == 0:
				return f"SCRIPT::{method}"
			return None
		if dt == "Workflow":
			if self.workflow_active and isinstance(filters, dict) and filters.get("document_type") == "Payment Entry":
				return "Payment Entry Refund Workflow"
			return None
		if dt == "Property":
			prop = self.properties.get(filters) if isinstance(filters, str) else None
			if not prop:
				return None
			if isinstance(fieldname, (list, tuple)):
				data = {f: prop.get(f) for f in fieldname}
				return _Doc(data, _store=None) if as_dict else tuple(data[f] for f in fieldname)
			return prop.get(fieldname)
		if dt == "Room":
			return _Doc({"name": filters, "room_number": "101", "housekeeping_status": "Clean"}, _store=None)
		if dt == "Room Type":
			return "Deluxe Room"
		if dt == "Guest":
			return 0
		if dt == "Folio Payment":
			parent = filters.get("parent") if isinstance(filters, dict) else None
			kind = filters.get("payment_kind") if isinstance(filters, dict) else None
			fdoc = self.folios.get(parent)
			if not fdoc:
				return None
			matches = [p for p in fdoc["payments"] if kind is None or p.get("payment_kind") == kind]
			if not matches:
				return None
			row = matches[-1] if (order_by or "").endswith("desc") else matches[0]
			return row.get(fieldname)
		table = {
			"Reservation": self.reservations,
			"Folio": self.folios,
			"Security Deposit": self.deposits,
			"Payment Entry": self.payment_entries,
		}.get(dt, {})
		row = next((r for r in table.values() if self._matches(r, filters)), None)
		if row is None:
			return None
		if for_update:
			self.lock_events.append((f"{dt}.get_value", row["name"], True))
		if fieldname is None:
			return row["name"]
		if isinstance(fieldname, (list, tuple)):
			data = {f: row.get(f) for f in fieldname}
			return _Doc(data, _store=None) if as_dict else tuple(data[f] for f in fieldname)
		if as_dict and isinstance(fieldname, str):
			return _Doc({fieldname: row.get(fieldname)}, _store=None)
		return row.get(fieldname)

	def get_values(self, dt: str, filters=None, fieldname=None, as_dict=False, pluck=False, for_update=False, **kw):
		if dt == "Payment Entry":
			if for_update:
				self.lock_events.append(("Payment Entry.get_values", (filters or {}).get("kamra_ref"), True))
			rows = [r for r in self.payment_entries.values() if self._matches(r, filters)]
			if pluck:
				return [r.get(fieldname) for r in rows]
			if as_dict:
				fields = fieldname if isinstance(fieldname, (list, tuple)) else [fieldname]
				return [_Doc({f: r.get(f) for f in fields}, _store=None) for r in rows]
			return rows
		if dt == "Folio":
			rows = [r for r in self.folios.values() if self._matches(r, filters)]
			if pluck:
				return [r.get(fieldname) for r in rows]
			return [_Doc(dict(r), _store=None) for r in rows]
		return []

	def get_all(self, dt: str, filters=None, fields=None, pluck=None, distinct=False, order_by=None, **kw):
		if dt == "Reason Code":
			return [dict(r) for r in self.reason_codes]
		if dt == "Workflow Transition":
			matches = [t for t in self.workflow_transitions if self._matches(t, filters)]
			if pluck:
				vals = [t.get(pluck) for t in matches]
				return list(dict.fromkeys(vals)) if distinct else vals
			return [_Doc(dict(t), _store=None) for t in matches]
		if dt == "Payment Entry":
			matches = [r for r in self.payment_entries.values() if self._matches(r, filters)]
			if pluck:
				vals = [r.get(pluck) for r in matches]
				return list(dict.fromkeys(vals)) if distinct else vals
			return [_Doc({f: r.get(f) for f in (fields or r.keys())}, _store=None) for r in matches]
		if dt == "Folio":
			matches = [r for r in self.folios.values() if self._matches(r, filters)]
			if pluck:
				vals = [r.get(pluck) for r in matches]
				return list(dict.fromkeys(vals)) if distinct else vals
			return [_Doc({f: r.get(f) for f in (fields or r.keys())}, _store=None) for r in matches]
		return []

	def get_doc(self, dt: str, name: str, for_update: bool = False):
		if dt == "Server Script":
			method = name.split("SCRIPT::", 1)[-1]
			return _Doc(
				{"doctype": "Server Script", "name": name, "api_method": method, "script": self.script_body},
				_store=None,
			)
		if dt == "Approval Limit":
			return _Doc(
				{
					"doctype": "Approval Limit",
					"name": name,
					"front_desk_refund_limit": self.approval_limit,
					"front_desk_refund_approver_role": self.approver_role,
				},
				_store=None,
			)
		table = {
			"Reservation": self.reservations,
			"Folio": self.folios,
			"Security Deposit": self.deposits,
			"Payment Entry": self.payment_entries,
			"Property": self.properties,
		}.get(dt, {})
		if name not in table:
			raise KeyError(f"{dt} {name} not found")
		if for_update:
			self.lock_events.append((dt, name, True))
		raw = dict(table[name])
		if dt == "Folio":
			raw["payments"] = [_Doc(dict(p), _store=None) for p in raw.get("payments") or ()]
		return _Doc(raw, _store=self)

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
		self.refund_calls.append(
			{
				"folio": folio,
				"amount": amount,
				"mode": mode,
				"reason": reason,
				"ledger": ledger,
				"security_deposit_refund": security_deposit_refund,
			}
		)
		fdoc = self.folios[folio]
		row_name = self._next("FP-REF")
		fdoc["payments"].append(
			_Doc(
				{
					"name": row_name,
					"parent": folio,
					"posting_date": "2026-12-10",
					"payment_kind": "Refund",
					"mode": mode,
					"amount": -float(amount),
					"security_deposit_refund": security_deposit_refund,
				},
				_store=None,
			)
		)
		return {"refund": row_name}


_API_TREE_CACHE = None


def _api_func_defs() -> dict[str, ast.FunctionDef]:
	global _API_TREE_CACHE
	if _API_TREE_CACHE is None:
		path = KAMRA / "api.py"
		tree = ast.parse(path.read_text(encoding="utf-8"))
		_API_TREE_CACHE = {
			node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
		}
	return _API_TREE_CACHE


def _load_api_wrappers(frappe_mod, require_roles_fn, names: set[str]) -> dict:
	"""AST-extract real api.py wrappers without importing bench-only top-level deps."""
	path = KAMRA / "api.py"
	defs = _api_func_defs()
	selected = [defs[name] for name in names if name in defs]
	ns = {"frappe": frappe_mod, "require_roles": require_roles_fn}
	exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), ns)
	return {name: ns[name] for name in names if name in ns}


class TestDepositNativeRefundLane(unittest.TestCase):
	"""K-DEP-2: native security-deposit refund request & checkout routing."""

	def _build_env(
		self,
		*,
		script_body: str = "action == 'guest_refund' or action == 'deposit_refund'",
		workflow_active: bool = True,
		pe_fields: set[str] | None = None,
		bridge_scripts: set[str] | None = None,
		approval_limit: float = 75.0,
		approver_role: str = "Accounts Manager",
		till_open: bool = True,
		till_session: str | None = "TILL-1",
		checkout_with_pending_refund: int = 0,
		roles: list[str] | None = None,
		interactive_session: bool = True,
		has_payment_entry_doctype: bool = True,
	):
		stack = ExitStack()
		self.addCleanup(stack.close)
		scripts = {"hospitality_kamra.correct_folio_payment"} if bridge_scripts is None else set(bridge_scripts)
		site = _FakeDepositNativeSite(
			script_body=script_body,
			workflow_active=workflow_active,
			pe_fields=pe_fields,
			bridge_scripts=scripts,
			approval_limit=approval_limit,
			approver_role=approver_role,
			till_open=till_open,
			till_session=till_session,
			checkout_with_pending_refund=checkout_with_pending_refund,
			roles=roles,
			interactive_session=interactive_session,
			has_payment_entry_doctype=has_payment_entry_doctype,
		)
		site.add_property("Hotel-1", currency="USD", company="Hotel Co")
		site.add_reservation("RES-1", property="Hotel-1", status="Checked In")

		def _throw(msg, exc=None, title=None):
			cls = exc or _ValidationError
			site.throw_calls.append((msg, cls, title))
			raise cls(msg)

		def _whitelist(*args, **kwargs):
			if args and callable(args[0]):
				return args[0]
			return lambda fn: fn

		def _require_roles(*r, **kw):
			return lambda fn: fn

		def _flt(v=0, precision=None):
			val = float(v or 0)
			return round(val, int(precision)) if precision is not None else val

		def _get_meta(dt: str):
			if dt == "Payment Entry":
				if not site.has_payment_entry_doctype:
					raise _DoesNotExistError("DocType Payment Entry not found")
				return SimpleNamespace(has_field=lambda field: field in site.pe_fields)
			return SimpleNamespace(has_field=lambda field: False)

		def _get_roles(user=None):
			if user is None:
				return list(site.roles)
			return list(site.roles_by_user.get(user, []))

		@contextmanager
		def _act_as(target_user):
			prev = site.user
			prev_roles = list(site.roles)
			site.user = target_user
			site.roles = list(site.roles_by_user.get(target_user, []))
			try:
				yield
			finally:
				site.user = prev
				site.roles = prev_roles

		frappe_mod = _mod(
			"frappe",
			_=lambda s: s,
			whitelist=_whitelist,
			ValidationError=_ValidationError,
			PermissionError=_PermissionError,
			QueryDeadlockError=_QueryDeadlockError,
			DoesNotExistError=_DoesNotExistError,
			throw=_throw,
			clear_last_message=lambda: None,
			session=SimpleNamespace(user=site.user, sid="interactive-sid"),
			flags=SimpleNamespace(kamra_agent_call=False, kamra_gate_bypass=False),
			local=SimpleNamespace(form_dict={}, request=True, message_log=[]),
			response={},
			_dict=lambda *a, **kw: _Doc(*a, **kw, _store=None),
			get_request_header=lambda key: None,
			get_roles=_get_roles,
			generate_hash=lambda length=8: (site._next("rnd").replace("-", "") + "0" * length)[:length],
			db=SimpleNamespace(
				exists=site.exists,
				get_value=site.get_value,
				get_values=site.get_values,
				savepoint=site.savepoint,
				rollback=site.rollback,
				release_savepoint=site.release_savepoint,
				after_commit=site.after_commit,
				before_commit=site.before_commit,
			),
			get_doc=site.get_doc,
			get_cached_doc=site.get_doc,
			get_cached_value=site.get_value,
			get_all=site.get_all,
			has_permission=lambda *a, **kw: True,
			get_meta=_get_meta,
		)
		# Keep session.user synced with site.user
		class _SessionProxy:
			@property
			def user(self):
				return site.user

			@user.setter
			def user(self, val):
				site.user = val

			@property
			def sid(self):
				return "interactive-sid" if site.interactive_session else ""

		frappe_mod.session = _SessionProxy()

		frappe_utils = _mod(
			"frappe.utils",
			flt=_flt,
			getdate=lambda d: datetime.date.fromisoformat(str(d)[:10]),
			nowdate=lambda: "2026-12-12",
			add_days=lambda d, n: str(datetime.date.fromisoformat(str(d)[:10]) + datetime.timedelta(days=int(n))),
			date_diff=lambda a, b: (datetime.date.fromisoformat(str(a)[:10]) - datetime.date.fromisoformat(str(b)[:10])).days,
			get_datetime=datetime.datetime.fromisoformat,
			now_datetime=lambda: datetime.datetime(2026, 12, 12, 10, 0, 0),
		)

		workflow_mod = _mod(
			"frappe.model.workflow",
			get_transitions=lambda entry: [
				_Doc(dict(t), _store=None)
				for t in site.workflow_transitions
				if t["state"] == entry.get("workflow_state")
			],
			has_approval_access=lambda user, entry, transition: transition.allowed in _get_roles(user),
			apply_workflow=lambda pe, action: pe,
		)
		frappe_model = _mod("frappe.model", workflow=workflow_mod)

		def _security_deposit_row_ids(window):
			return {
				idx
				for idx, p in enumerate(window.get("payments") or ())
				if p.get("payment_kind") == "Security Deposit"
				or (p.get("payment_kind") == "Refund" and p.get("security_deposit_refund"))
				or (p.get("payment_entry") and site.payment_entries.get(p["payment_entry"], {}).get("kamra_payment_kind") == "Security Deposit")
			}

		def _allocate_historical(windows, recorded: Decimal) -> dict[str, Decimal]:
			if recorded <= 0:
				return {}
			remaining = recorded
			out: dict[str, Decimal] = {}
			for window, sec_idx in windows:
				identified = sum(
					(-Decimal(str(window["payments"][i]["amount"])) for i in sec_idx if window["payments"][i].get("payment_kind") == "Refund"),
					Decimal(0),
				)
				remaining -= identified
				if remaining <= 0:
					break
				collected = sum(
					(Decimal(str(window["payments"][i]["amount"])) for i in sec_idx if window["payments"][i].get("payment_kind") == "Security Deposit"),
					Decimal(0),
				)
				take = min(remaining, max(Decimal(0), collected - identified))
				if take > 0:
					out[window["name"]] = take
					remaining -= take
			return out

		def _refundable_security(window, sec_idx, historical: Decimal) -> Decimal:
			total = sum((Decimal(str(window["payments"][i]["amount"])) for i in sec_idx), Decimal(0))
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

		def _remaining_transferable(src_doc, orig, places=None) -> Decimal:
			orig_amt = Decimal(str(orig.get("amount") or 0))
			deductions = Decimal(0)
			for p in src_doc.get("payments") or ():
				if p.name == orig.name:
					continue
				amt = Decimal(str(p.get("amount") or 0))
				if p.get("refund_of") == orig.name and amt < 0:
					deductions += amt
			return max(orig_amt + deductions, Decimal(0))

		def _money(val) -> Decimal:
			return Decimal(str(val or 0))

		def _round_currency(val, places: int) -> float:
			unit = Decimal(1).scaleb(-places)
			return float(Decimal(str(val or 0)).quantize(unit, rounding=ROUND_HALF_UP))

		def _parse_currency_amount(raw, places: int) -> Decimal:
			unit = Decimal(1).scaleb(-places)
			return Decimal(str(raw)).quantize(unit, rounding=ROUND_HALF_UP)

		def _booked_correction_script(doc, row_name, method):
			row = next((p for p in doc.payments if p.name == row_name), None)
			if row and row.get("payment_entry"):
				return sys.modules["kamra.erp_bridge"].get_bridge_script("hospitality_kamra." + method)
			return None

		folio_mod = _mod(
			"kamra.folio",
			_security_deposit_row_ids=_security_deposit_row_ids,
			_legacy_security_deposit_refunded=lambda folio, sec_idx: Decimal(0),
			_nightly_gst=lambda res, d: 0.0,
			_nightly_room_rate=lambda res, d: 0.0,
			allocate_historical_security_refunds=_allocate_historical,
			guest_security_windows=_guest_security_windows,
			lock_guest_deposit_windows=_lock_guest_deposit_windows,
			refundable_security_on_folio=_refundable_security,
			payment_folio_for_update=lambda name, lock_standalone=True: site.get_doc("Folio", name, for_update=True),
			settlement_balance=lambda doc, for_update=False: float(doc.get("balance") or 0),
			project_settlement_balances=lambda rows, prop: None,
			post_remaining_nights=lambda res: None,
			billing_rule_rows=lambda company: [],
		)
		ledger_mod = _mod(
			"kamra.ledger",
			home_currency=lambda prop: site.properties.get(prop, {}).get("currency", "USD"),
			_currency_places=lambda prop: 2,
			_settlement_places=lambda places, amt: places,
			_fmt_currency=lambda amt, places: f"{float(amt):,.{places}f}",
			_money=_money,
			_parse_currency_amount=_parse_currency_amount,
			_round_currency=_round_currency,
			company_payer_of=lambda f: None,
		)
		loc_mod = _mod(
			"kamra.localization",
			assert_payment_mode=lambda prop, mode, pack_only=False: None,
			_enabled_tender_matrix=lambda prop: [{"mode": m, "currencies": ["USD"]} for m in site.enabled_modes],
			foreign_cash_posting_mode=lambda prop: None,
			pack_for=lambda prop: SimpleNamespace(
				locale=lambda p: {"currency": "USD", "currency_symbol": "$", "symbol": "$", "decimals": 2, "tax_label": "VAT"}
			),
			payment_modes=lambda pack, prop: list(site.enabled_modes),
			folio_payment_modes=lambda prop, cur: list(site.enabled_modes),
			outlet_payment_modes=lambda pack, prop: list(site.enabled_modes),
			postable_modes=lambda prop, cur, modes: list(modes),
		)
		masters_mod = _mod(
			"kamra.masters",
			payment_tender_type=lambda mode, prop: "Cash" if mode == "Cash" else mode,
			default_mode_for_tender=lambda prop, tender: tender,
			resolve_payment_method=lambda code, prop: {"mode_of_payment": code},
			effective_payment_methods=lambda prop: [{"code": m, "mode_of_payment": m} for m in site.enabled_modes],
		)
		cashier_mod = _mod(
			"kamra.cashier",
			filter_allowed_modes=lambda prop, modes: list(modes),
			till_state=lambda prop: {
				"open": site.till_open,
				"session": site.till_session if site.till_open else None,
				"can_open": True,
				"who_can_open": ["Front Desk"],
			},
			record_cashier_txn=Mock(),
		)
		authz_mod = _mod(
			"kamra.authz",
			ADMIN=("System Manager", "Administrator"),
			require_roles=_require_roles,
			assert_property_access=lambda prop: None,
			_property_company=lambda prop: site.properties.get(prop, {}).get("custom_company", "Hotel Co"),
			_doa_floor_script=lambda: None,
			supervisors_for=lambda prop, roles=(), apply_floor_role_policy=False: [
				{"user": "manager@hotel.test", "full_name": "Finance Manager"}
			],
			act_as=_act_as,
		)
		settings_mod = _mod(
			"kamra.settings",
			get_setting=lambda prop, key: site.checkout_with_pending_refund if key == "checkout_with_pending_refund" else 0,
		)
		savings_mod = _mod(
			"kamra.savings",
			log_action=lambda *args, **kwargs: site.actions.append({"args": args, "kwargs": kwargs}),
		)
		crs_mod = _mod("kamra.crs", assert_property_access=lambda prop: None)
		receipt_mod = _mod(
			"kamra.receipt_voucher",
			receipt_voucher=lambda folio, p: (p.get("payment_entry"), bool(p.get("payment_entry"))),
		)
		transfers_mod = _mod("kamra.payment_transfers", _remaining_transferable=_remaining_transferable)
		business_date_mod = _mod("kamra.business_date", get_business_date=lambda prop: "2026-12-12")
		fiscal_mod = _mod(
			"kamra.fiscal",
			fiscal_status=lambda doc, reader_lookup=None: {},
			is_final=lambda fiscal: False,
			lookup_fiscal_reader=lambda prop: None,
		)
		traces_mod = _mod(
			"kamra.traces",
			can_override_blocking_alert=lambda: False,
			check_point_alerts=lambda *a, **kw: [],
		)
		sop_mod = _mod("kamra.sop", group_for_charge=lambda ct, desc="": ct or "Extras")
		no_show_mod = _mod(
			"kamra.no_show",
			property_now=lambda prop: datetime.datetime(2026, 12, 12, 10, 0, 0),
		)
		erp_books_mod = _mod("kamra.erp_books", erp_pos_url=lambda: None)
		laundry_mod = _mod("kamra.laundry", LAUNDRY_ROLES=("Front Desk", "Housekeeping"))
		pos_mod = _mod("kamra.pos", POS_ROLES=("Front Desk", "POS Cashier"), _bill_tax=lambda o, places: (0.0, 0.0))
		outlet_checks_mod = _mod("kamra.outlet_checks", open_outlet_checks=lambda *a, **kw: [])
		diff_mod = _mod(
			"kamra.settlement_difference",
			preview=lambda doc: {"clearable": False, "folio": doc.name},
			reconcile_linked_difference=lambda doc, src: False,
		)
		reservation_state_mod = _mod(
			"kamra.reservation_state",
			resolve_paid_hold_expiry_alerts_if_unfunded=lambda *a, **kw: None,
		)
		api_mod = _mod(
			"kamra.api",
			_pin_guard=Mock(),
			_booked_correction_script=_booked_correction_script,
			_execute_correction_script=site.execute_bridge,
			_refund_folio_payment=site.refund_folio_payment,
			_invoice_has_vat=lambda si, label: False,
			_resolve_billing_invoice=lambda doc, prop, cur, reader: (None, None, None),
		)

		kamra_pkg = _mod("kamra")
		kamra_pkg.__path__ = [str(KAMRA)]

		stubs = {
			"frappe": frappe_mod,
			"frappe.utils": frappe_utils,
			"frappe.model": frappe_model,
			"frappe.model.workflow": workflow_mod,
			"kamra": kamra_pkg,
			"kamra.api": api_mod,
			"kamra.authz": authz_mod,
			"kamra.business_date": business_date_mod,
			"kamra.cashier": cashier_mod,
			"kamra.crs": crs_mod,
			"kamra.erp_books": erp_books_mod,
			"kamra.fiscal": fiscal_mod,
			"kamra.folio": folio_mod,
			"kamra.laundry": laundry_mod,
			"kamra.ledger": ledger_mod,
			"kamra.localization": loc_mod,
			"kamra.masters": masters_mod,
			"kamra.no_show": no_show_mod,
			"kamra.outlet_checks": outlet_checks_mod,
			"kamra.payment_transfers": transfers_mod,
			"kamra.pos": pos_mod,
			"kamra.receipt_voucher": receipt_mod,
			"kamra.reservation_state": reservation_state_mod,
			"kamra.savings": savings_mod,
			"kamra.settings": settings_mod,
			"kamra.settlement_difference": diff_mod,
			"kamra.sop": sop_mod,
			"kamra.traces": traces_mod,
		}
		stack.enter_context(patch.dict(sys.modules, stubs))

		for mod_name, rel_path in (
			("kamra.erp_bridge", KAMRA / "erp_bridge.py"),
			("kamra.refunds", KAMRA / "refunds.py"),
			("kamra.deposit", KAMRA / "deposit.py"),
			("kamra.checkout", KAMRA / "checkout.py"),
		):
			spec = importlib.util.spec_from_file_location(mod_name, rel_path)
			loaded = importlib.util.module_from_spec(spec)
			sys.modules[mod_name] = loaded
			setattr(kamra_pkg, mod_name.split(".", 1)[1], loaded)
			spec.loader.exec_module(loaded)

		wrappers = _load_api_wrappers(
			frappe_mod,
			_require_roles,
			{"refund_security_deposit", "request_security_deposit_refund"},
		)
		for wname, fn in wrappers.items():
			setattr(api_mod, wname, fn)

		return SimpleNamespace(
			site=site,
			frappe=frappe_mod,
			refunds=sys.modules["kamra.refunds"],
			deposit=sys.modules["kamra.deposit"],
			checkout=sys.modules["kamra.checkout"],
			erp_bridge=sys.modules["kamra.erp_bridge"],
			api=api_mod,
			wrappers=wrappers,
		)

	# --- native_ready_deposit() ---

	def test_native_ready_deposit_true_when_native_ready_and_deposit_refund_present(self):
		env = self._build_env(script_body="if action == 'guest_refund': ...\nelif action == 'deposit_refund': ...")
		self.assertTrue(env.refunds.native_ready())
		self.assertTrue(env.refunds.native_ready_deposit())

	def test_native_ready_deposit_false_when_deposit_refund_absent_from_script(self):
		"""Fail-closed / backwards-compatible before SiteOps S-DEP is deployed."""
		env = self._build_env(script_body="if action == 'guest_refund': ...")
		self.assertTrue(env.refunds.native_ready())
		self.assertFalse(env.refunds.native_ready_deposit())

	def test_native_ready_deposit_false_when_native_ready_false(self):
		env = self._build_env(
			script_body="if action == 'guest_refund' or action == 'deposit_refund': ...",
			workflow_active=False,
		)
		self.assertFalse(env.refunds.native_ready())
		self.assertFalse(env.refunds.native_ready_deposit())

	# --- D4: Native deposit refund request via governed bridge lane ---

	def test_d4_bridged_native_ready_requests_deposit_refund_via_draft_request(self):
		"""D4: bridged + native_ready_deposit -> bridge called with action='deposit_refund', source_row, amount, key."""
		env = self._build_env(approval_limit=75.0)
		env.site.add_folio(
			"FOL-1",
			payments=[
				{
					"name": "SD-ROW-1",
					"payment_kind": "Security Deposit",
					"mode": "Cash",
					"amount": 100.0,
					"payment_entry": "ACC-PAY-SD1",
				}
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		result = env.wrappers["request_security_deposit_refund"](
			"RES-1",
			60.0,
			destination_mode="Cash",
			reason_code="REF-DEP",
			note="Checkout return",
			idempotency_key="dep-key-1",
		)

		self.assertEqual(len(env.site.bridge_calls), 1)
		script_method, args = env.site.bridge_calls[0]
		self.assertEqual(script_method, "hospitality_kamra.correct_folio_payment")
		self.assertEqual(args["action"], "deposit_refund")
		self.assertEqual(args["source_row"], "SD-ROW-1")
		self.assertEqual(args["payment_row"], "SD-ROW-1")
		self.assertEqual(args["row_name"], "SD-ROW-1")
		self.assertEqual(args["amount"], 60.0)
		self.assertEqual(args["idempotency_key"], "dep-key-1")
		self.assertEqual(args["reservation"], "RES-1")
		self.assertEqual(result["lane"], "desk")
		self.assertFalse(result["needs_approval"])
		self.assertEqual(result["cross_tender"], 0)
		self.assertEqual(result["idempotent_replay"], 0)
		pe = env.site.payment_entries[result["payment_entry"]]
		self.assertEqual(pe["kamra_refund_destination"], "Cash")
		self.assertEqual(pe["kamra_correction_row"], "SD-ROW-1")

		# Lock order invariant (§1.1): Reservation -> guest windows -> Folio -> Security Deposit -> draft PEs
		lock_kinds = [ev[0] for ev in env.site.lock_events]
		self.assertLess(lock_kinds.index("Reservation"), lock_kinds.index("lock_guest_deposit_windows"))
		self.assertLess(lock_kinds.index("lock_guest_deposit_windows"), lock_kinds.index("Folio"))
		self.assertLess(lock_kinds.index("Folio"), lock_kinds.index("Security Deposit"))

		# Regular guest refund lane (:269) MUST continue to refuse Security Deposit rows.
		with self.assertRaisesRegex(_ValidationError, r"Choose a booked receipt on this folio\."):
			env.refunds.request("FOL-1", "SD-ROW-1", 60.0, "REF-OVER", idempotency_key="guest-lane-refusal")

	def test_d4_selects_newest_deposit_receipt_and_allows_idempotent_replay(self):
		"""Multiple deposit receipts: newest-first selection + idempotent replay with same key."""
		env = self._build_env(approval_limit=75.0)
		env.site.add_folio(
			"FOL-1",
			payments=[
				{"name": "SD-OLD", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 40.0, "payment_entry": "PE-SD-1"},
				{"name": "SD-NEW", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 60.0, "payment_entry": "PE-SD-2"},
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		first = env.refunds.request_deposit_refund("RES-1", 60.0, destination_mode="Cash", idempotency_key="dep-replay-1")
		self.assertEqual(env.site.bridge_calls[-1][1]["source_row"], "SD-NEW")
		second = env.refunds.request_deposit_refund("RES-1", 60.0, destination_mode="Cash", idempotency_key="dep-replay-1")
		self.assertEqual(second["payment_entry"], first["payment_entry"])
		self.assertEqual(second["idempotent_replay"], 1)

	def test_d4_kmr_rfd_002_applies_to_mismatched_deposit_draft_row(self):
		"""draft_request's KMR-RFD-002 kamra_correction_row check catches tampered drafts."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			payments=[
				{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"},
				{"name": "SD-ROW-2", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 50.0, "payment_entry": "PE-SD-2"},
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=150.0)
		env.site.override_bridge_pe_row = "SD-ROW-1"

		with self.assertRaisesRegex(_ValidationError, r"KMR-RFD-002"):
			env.refunds.request_deposit_refund(
				"RES-1", 50.0, destination_mode="Cash", idempotency_key="tamper-key", source_row="SD-ROW-2"
			)

	# --- D5: KMR-DEP-003 (over remaining held cap & wrong source row) ---

	def test_d5_pending_draft_cap_raises_kmr_dep_003_with_no_bridge_call(self):
		"""D5: pending 60 of 100, request 50 -> KMR-DEP-003, zero bridge call."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)
		env.site.add_draft_deposit_pe("PE-OPEN-60", folio="FOL-1", source_row="SD-ROW-1", amount=60.0)

		with self.assertRaisesRegex(_ValidationError, r"KMR-DEP-003") as ctx:
			env.refunds.request_deposit_refund("RES-1", 50.0, destination_mode="Cash", idempotency_key="over-cap-key")

		msg = str(ctx.exception)
		self.assertIn("40.00", msg)
		self.assertIn("60.00", msg)
		self.assertIn("Nothing was paid out.", msg)
		self.assertIsNone(FORBIDDEN_VENDOR.search(msg))
		self.assertEqual(env.site.bridge_calls, [])

	def test_d5_withheld_amount_reduces_free_cap_raises_kmr_dep_003(self):
		"""Collected 100, withheld 30 -> free 70; requesting 80 raises KMR-DEP-003."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0, withheld_amount=30.0)

		with self.assertRaisesRegex(_ValidationError, r"KMR-DEP-003"):
			env.refunds.request_deposit_refund("RES-1", 80.0, destination_mode="Cash", idempotency_key="withheld-cap-key")

		self.assertEqual(env.site.bridge_calls, [])

	def test_d5_wrong_source_row_raises_kmr_dep_003(self):
		"""Non-Security-Deposit source_row or missing row raises KMR-DEP-003 without calling bridge."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			payments=[
				{"name": "PAY-REG-1", "payment_kind": "Payment", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-REG-1"},
				{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"},
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		for bad_row in ("PAY-REG-1", "NON-EXISTENT-ROW"):
			with self.subTest(source_row=bad_row):
				with self.assertRaisesRegex(_ValidationError, r"KMR-DEP-003"):
					env.refunds.request_deposit_refund(
						"RES-1", 50.0, destination_mode="Cash", idempotency_key=f"bad-{bad_row}", source_row=bad_row
					)
				self.assertEqual(env.site.bridge_calls, [])

	# --- D6: KMR-DEP-002 when native_ready_deposit() is False ---

	def test_d6_not_native_ready_deposit_raises_kmr_dep_002(self):
		"""D6 / P3-1: native_ready_deposit() False -> structured ADR-0058 KMR-DEP-002 with clear staff-facing wording."""
		env = self._build_env(script_body="if action == 'guest_refund': ...")
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		with self.assertRaisesRegex(_ValidationError, r"KMR-DEP-002") as ctx:
			env.refunds.request_deposit_refund("RES-1", 60.0, destination_mode="Cash", idempotency_key="not-ready-key")

		msg = str(ctx.exception)
		self.assertIn("Nothing was paid out.", msg)
		for jargon in ("native", "non-bridged", "legacy"):
			self.assertNotIn(jargon, msg.lower(), f"KMR-DEP-002 must not expose internal jargon {jargon!r}")
		self.assertIsNone(FORBIDDEN_VENDOR.search(msg))
		self.assertEqual(env.site.bridge_calls, [])

	# --- OD-7: Approval policy & within_limit reuse ---

	def test_od7_deposit_refund_reuses_approval_policy_and_within_limit(self):
		"""OD-7: within_limit / approval_policy govern desk <= limit, > limit, cross-tender, and treasury."""
		env = self._build_env(approval_limit=75.0, approver_role="Accounts Manager")
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 200.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=200.0)

		# 1. Within limit, same tender, desk lane -> needs_approval False
		r_in = env.refunds.request_deposit_refund("RES-1", 50.0, destination_mode="Card", idempotency_key="od7-in")
		self.assertFalse(r_in["needs_approval"])
		self.assertEqual(r_in["cross_tender"], 0)

		# Clear open draft to isolate next cap check
		env.site.payment_entries.pop(r_in["payment_entry"])

		# 2. Over limit (80 > 75), same tender, desk lane -> needs_approval True
		r_over = env.refunds.request_deposit_refund("RES-1", 80.0, destination_mode="Card", idempotency_key="od7-over")
		self.assertTrue(r_over["needs_approval"])
		env.site.payment_entries.pop(r_over["payment_entry"])

		# 3. Within limit (40 <= 75), cross-tender (Card -> Cash) -> requires reason & needs_approval True
		with self.assertRaises(_ValidationError):
			env.refunds.request_deposit_refund(
				"RES-1", 40.0, destination_mode="Cash", reason_code="REF-DEP", idempotency_key="od7-cross-bad"
			)
		r_cross = env.refunds.request_deposit_refund(
			"RES-1", 40.0, destination_mode="Cash", reason_code="CLOSED", idempotency_key="od7-cross-ok"
		)
		self.assertTrue(r_cross["needs_approval"])
		self.assertEqual(r_cross["cross_tender"], 1)
		env.site.payment_entries.pop(r_cross["payment_entry"])

		# 4. Treasury lane (40 <= 75) -> needs_approval True
		r_treas = env.refunds.request_deposit_refund(
			"RES-1", 40.0, destination_mode="Card", idempotency_key="od7-treas", lane="treasury"
		)
		self.assertTrue(r_treas["needs_approval"])
		self.assertEqual(r_treas["lane"], "treasury")

	# --- kamra/api.py role gating & refund_security_deposit routing ---

	def test_api_request_security_deposit_refund_role_gate_and_routing(self):
		"""request_security_deposit_refund shares exact roles with refund_security_deposit; refund_security_deposit routes cleanly."""
		defs = _api_func_defs()
		self.assertIn("request_security_deposit_refund", defs)
		self.assertIn("refund_security_deposit", defs)

		def _extract_roles(fn_node):
			for dec in fn_node.decorator_list:
				if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) and dec.func.id == "require_roles":
					return tuple(arg.value for arg in dec.args if isinstance(arg, ast.Constant))
			return ()

		self.assertEqual(
			_extract_roles(defs["request_security_deposit_refund"]),
			("Front Desk", "Finance", "Hotel Admin"),
		)
		self.assertEqual(
			_extract_roles(defs["request_security_deposit_refund"]),
			_extract_roles(defs["refund_security_deposit"]),
		)

		# Native ready -> refund_security_deposit routes through governed deposit refund lane
		env_native = self._build_env()
		env_native.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env_native.site.add_deposit("DEP-1", collected_amount=100.0)
		res_native = env_native.wrappers["refund_security_deposit"]("RES-1", 60.0, mode="Cash", note="Native route")
		self.assertIn("payment_entry", res_native)
		self.assertEqual(env_native.site.bridge_calls[0][1]["action"], "deposit_refund")

		# Bridged but NOT native_ready_deposit -> K-DEP-1 guard (KMR-DEP-001) remains intact
		env_kdep1 = self._build_env(script_body="if action == 'guest_refund': ...")
		env_kdep1.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env_kdep1.site.add_deposit("DEP-1", collected_amount=100.0)
		with self.assertRaisesRegex(_ValidationError, r"KMR-DEP-001"):
			env_kdep1.wrappers["refund_security_deposit"]("RES-1", 60.0, mode="Cash")

		# Non-bridged -> legacy local path remains intact
		env_local = self._build_env(script_body="", bridge_scripts=set())
		env_local.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": None}],
		)
		env_local.site.add_deposit("DEP-1", collected_amount=100.0)
		state_local = env_local.wrappers["refund_security_deposit"]("RES-1", 100.0, mode="Cash", note="Legacy")
		self.assertEqual(state_local["status"], "Refunded")
		self.assertEqual(state_local["refund_lane"], "legacy")
		self.assertEqual(len(env_local.site.refund_calls), 1)

	# --- deposit_state refund_lane ---

	def test_deposit_state_exposes_refund_lane_native_and_legacy(self):
		env_native = self._build_env()
		env_native.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env_native.site.add_deposit("DEP-1", collected_amount=100.0)
		st_native = env_native.deposit.deposit_state("RES-1")
		self.assertEqual(st_native["refund_lane"], "native")

		env_legacy = self._build_env(script_body="if action == 'guest_refund': ...")
		env_legacy.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env_legacy.site.add_deposit("DEP-1", collected_amount=100.0)
		st_legacy = env_legacy.deposit.deposit_state("RES-1")
		self.assertEqual(st_legacy["refund_lane"], "legacy")

	# --- options() deposit group & checkout_blocks() deposit_refund kind ---

	def test_options_adds_deposit_group_when_native_ready_and_keeps_legacy_when_false(self):
		env = self._build_env(approval_limit=75.0)
		env.site.add_folio(
			"FOL-1",
			payments=[
				{"name": "PAY-1", "payment_kind": "Payment", "mode": "Cash", "amount": 50.0, "payment_entry": "PE-PAY-1"},
				{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"},
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		opt = env.refunds.options(env.site.get_doc("Folio", "FOL-1"))
		# Guest folio tenders STILL exclude Security Deposit rows (:838 preserved)
		self.assertEqual([t["row"] for t in opt["tenders"]], ["PAY-1"])
		# Deposit group populated
		dep_group = opt.get("deposit")
		self.assertIsNotNone(dep_group)
		self.assertEqual(dep_group["kind"], "deposit_refund")
		self.assertEqual(dep_group["due"], 100.0)
		self.assertEqual(dep_group["available"], 100.0)
		self.assertEqual([t["row"] for t in dep_group["tenders"]], ["SD-ROW-1"])
		self.assertEqual(dep_group["lanes"]["L1"]["limit"], 75.0)
		self.assertTrue(any(a["id"] == "request_deposit_refund" and a["enabled"] for a in dep_group["actions"]))
		self.assertFalse(any(a["id"] == "refund_local" for a in dep_group["actions"]))

		# When native_ready_deposit() is False -> legacy behavior preserved (no deposit group)
		env_legacy = self._build_env(script_body="if action == 'guest_refund': ...")
		env_legacy.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env_legacy.site.add_deposit("DEP-1", collected_amount=100.0)
		opt_legacy = env_legacy.refunds.options(env_legacy.site.get_doc("Folio", "FOL-1"))
		self.assertIsNone(opt_legacy.get("deposit"))
		self.assertEqual(opt_legacy["tenders"], [])

	def test_checkout_blocks_maps_deposit_draft_pe_to_deposit_refund_kind_not_folio(self):
		"""Pending deposit-refund draft PE maps to kind 'deposit_refund', never 'folio'."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)
		env.site.add_draft_deposit_pe(
			"PE-DEP-DRF",
			folio="FOL-1",
			source_row="SD-ROW-1",
			amount=60.0,
			destination_mode="Card",
			workflow_state="Pending Approval",
			lane="treasury",
		)

		blocks = env.refunds.checkout_blocks([], ["FOL-1"])
		self.assertNotIn("FOL-1", blocks, "Deposit draft PE must not create a folio refund block")
		dep_blocks = [b for b in blocks.values() if b.get("kind") == "deposit_refund"]
		self.assertEqual(len(dep_blocks), 1)
		self.assertEqual([p["name"] for p in dep_blocks[0]["pending_requests"]], ["PE-DEP-DRF"])

	# --- D7, OD-6 negative, D8, D9, D10: Checkout settlement & routing ---

	def test_d7_checkout_bridged_held_deposit_blocks_with_deposit_refund_and_no_refund_local(self):
		"""D7: bridged, SD held 100, no request -> deposit_refund blocker, request lane actions, no refund_local."""
		env = self._build_env(till_open=False, till_session=None)
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		ctx = env.checkout.checkout_context("RES-1")
		codes = [b["code"] for b in ctx["blockers"]]
		self.assertIn("deposit_refund", codes)
		self.assertNotIn("refund", codes)
		self.assertNotIn("till_closed", codes, "Bridged deposit refund request does not require open cash till")
		dep_blocker = next(b for b in ctx["blockers"] if b["code"] == "deposit_refund")
		self.assertIn("100.00", dep_blocker["message"])
		self.assertFalse(ctx["settled"])
		self.assertFalse(ctx["can_checkout_with_pending_refund"])
		self.assertFalse(ctx["actions"]["can_checkout"])
		self.assertTrue(ctx["actions"]["can_refund_deposit"])

		dep_blocks = [b for b in ctx["refund"].values() if b.get("kind") == "deposit_refund"]
		self.assertEqual(len(dep_blocks), 1)
		self.assertTrue(any(a["id"] == "request_deposit_refund" and a["enabled"] for a in ctx["refund_actions"]))
		self.assertFalse(any(a["id"] == "refund_local" for a in ctx["refund_actions"]))

	def test_od6_unapproved_desk_draft_still_blocks_checkout(self):
		"""OD-6: unapproved desk draft (within or over limit) must NOT clear checkout even when deferral is enabled."""
		for amount, limit in ((60.0, 75.0), (100.0, 75.0)):
			with self.subTest(amount=amount, limit=limit):
				env = self._build_env(approval_limit=limit, checkout_with_pending_refund=1)
				env.site.add_folio(
					"FOL-1",
					balance=0.0,
					payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": amount, "payment_entry": "PE-SD-1"}],
				)
				env.site.add_deposit("DEP-1", collected_amount=amount)
				env.site.add_draft_deposit_pe(
					"PE-UNAPPROVED-DESK",
					folio="FOL-1",
					source_row="SD-ROW-1",
					amount=amount,
					destination_mode="Cash",
					workflow_state="Draft",
					lane="desk",
				)
				pos = env.checkout.settlement_position("RES-1")
				self.assertEqual(pos["unreserved_refund"], amount)
				ctx = env.checkout.checkout_context("RES-1")
				self.assertFalse(ctx["settled"])
				self.assertFalse(ctx["can_checkout_with_pending_refund"])
				self.assertIn("deposit_refund", [b["code"] for b in ctx["blockers"]])

	def test_d8_checkout_after_simulated_payment_copy_proceeds(self):
		"""D8: after simulated Payment Copy refunds the full 100 deposit, no deposit blocker and checkout proceeds."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)
		env.site.simulate_payment_copy_submit(deposit_name="DEP-1", folio="FOL-1", source_row="SD-ROW-1", amount=100.0)

		ctx = env.checkout.checkout_context("RES-1")
		codes = [b["code"] for b in ctx["blockers"]]
		self.assertNotIn("deposit_refund", codes)
		self.assertNotIn("refund", codes)
		self.assertTrue(ctx["settled"])
		self.assertTrue(ctx["actions"]["can_checkout"])
		self.assertFalse(ctx["actions"]["can_refund_deposit"])

	def test_d9_checkout_with_approved_or_treasury_deposit_request_proceeds_od6(self):
		"""D9 / OD-6 / P2-2: approved desk or submitted treasury clears checkout (with setting enabled); unsubmitted treasury Draft STILL blocks."""
		clearing_cases = (
			("desk_approved", "Refund Approved", "desk"),
			("treasury_submitted", "Pending Approval", "treasury"),
			("treasury_approved_unpaid", "Refund Approved", "treasury"),
		)
		for label, wf_state, lane in clearing_cases:
			with self.subTest(case=label):
				env = self._build_env(checkout_with_pending_refund=1)
				env.site.add_folio(
					"FOL-1",
					balance=0.0,
					payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
				)
				env.site.add_deposit("DEP-1", collected_amount=100.0)
				env.site.add_draft_deposit_pe(
					f"PE-{label}",
					folio="FOL-1",
					source_row="SD-ROW-1",
					amount=100.0,
					destination_mode="Card",
					workflow_state=wf_state,
					lane=lane,
				)

				pos = env.checkout.settlement_position("RES-1")
				self.assertEqual(pos["refund_due"], 100.0)
				self.assertEqual(pos["unreserved_refund"], 0.0)

				ctx = env.checkout.checkout_context("RES-1")
				codes = [b["code"] for b in ctx["blockers"]]
				self.assertNotIn("deposit_refund", codes)
				self.assertNotIn("refund", codes)
				self.assertTrue(ctx["settled"])
				self.assertTrue(ctx["can_checkout_with_pending_refund"])
				self.assertTrue(ctx["actions"]["can_checkout"])
				self.assertFalse(env.deposit.deposit_state("RES-1")["blocks_checkout"])

		with self.subTest(case="treasury_draft_still_blocks"):
			env = self._build_env(checkout_with_pending_refund=1)
			env.site.add_folio(
				"FOL-1",
				balance=0.0,
				payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
			)
			env.site.add_deposit("DEP-1", collected_amount=100.0)
			env.site.add_draft_deposit_pe(
				"PE-treasury_draft",
				folio="FOL-1",
				source_row="SD-ROW-1",
				amount=100.0,
				destination_mode="Card",
				workflow_state="Draft",
				lane="treasury",
			)

			pos = env.checkout.settlement_position("RES-1")
			self.assertEqual(pos["refund_due"], 100.0)
			self.assertEqual(pos["unreserved_refund"], 100.0)
			ctx = env.checkout.checkout_context("RES-1")
			self.assertIn("deposit_refund", [b["code"] for b in ctx["blockers"]])
			self.assertFalse(ctx["settled"])
			self.assertFalse(ctx["can_checkout_with_pending_refund"])
			self.assertFalse(ctx["actions"]["can_checkout"])
			self.assertTrue(env.deposit.deposit_state("RES-1")["blocks_checkout"])

	def test_d10_non_bridged_site_keeps_local_deposit_checkout_regression(self):
		"""D10: non-bridged site keeps legacy local deposit refund path and blocker at checkout."""
		env = self._build_env(script_body="", bridge_scripts=set(), till_open=True)
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": None}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		ctx = env.checkout.checkout_context("RES-1")
		codes = [b["code"] for b in ctx["blockers"]]
		self.assertIn("refund", codes)
		self.assertNotIn("deposit_refund", codes)
		self.assertFalse(any(b.get("kind") == "deposit_refund" for b in ctx["refund"].values()))
		dep_plan = [r for r in ctx["refunds"] if r["kind"] == "deposit"]
		self.assertEqual(len(dep_plan), 1)
		self.assertFalse(dep_plan[0].get("native"))
		self.assertTrue(ctx["actions"]["can_refund_deposit"])
		self.assertEqual(ctx["deposit"]["refund_lane"], "legacy")

	def test_pending_status_tags_deposit_refund_kind(self):
		"""Post-checkout pending_status identifies deposit_refund vs folio entries."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		dep_pe = _Doc(
			env.site.add_draft_deposit_pe(
				"PE-DEP-PEND",
				folio="FOL-1",
				source_row="SD-ROW-1",
				amount=100.0,
				destination_mode="Card",
				workflow_state="Pending Approval",
				lane="treasury",
			),
			_store=None,
		)
		folio_pe = _Doc(
			env.site.add_draft_deposit_pe(
				"PE-FOL-PEND",
				folio="FOL-1",
				source_row="PAY-1",
				amount=25.0,
				destination_mode="Card",
				workflow_state="Pending Approval",
				lane="treasury",
				kamra_payment_kind="Refund",
			),
			_store=None,
		)
		fdoc = env.site.get_doc("Folio", "FOL-1")
		with patch.object(env.refunds, "pending_entries", return_value=[dep_pe, folio_pe]):
			rows = env.refunds.pending_status(fdoc)
		self.assertEqual(len(rows), 2)
		self.assertEqual(rows[0]["kind"], "deposit_refund")
		self.assertEqual(rows[0]["lane"], "treasury")
		self.assertEqual(rows[1]["kind"], "folio")

	# --- Opus 5.5 Round 1 Closure Tests (P1-1, P1-2, P2-1, P2-2, P3-1..5) ---

	def test_p1_1_standalone_hotel_without_payment_entry_doctype_does_not_crash(self):
		"""P1-1: standalone hotel where Payment Entry DocType does not exist and get_meta raises DoesNotExistError."""
		env = self._build_env(
			script_body="",
			bridge_scripts=set(),
			workflow_active=False,
			pe_fields=set(),
			has_payment_entry_doctype=False,
		)
		env.site.add_folio(
			"FOL-1",
			balance=-25.0,
			payments=[
				{"name": "PAY-1", "payment_kind": "Payment", "mode": "Cash", "amount": 50.0, "payment_entry": None},
				{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": None},
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		self.assertFalse(env.refunds._pe_has_payment_kind())
		self.assertFalse(env.refunds.native_ready())
		self.assertFalse(env.refunds.native_ready_deposit())

		fdoc = env.site.get_doc("Folio", "FOL-1")
		opt = env.refunds.options(fdoc)
		self.assertIsNone(opt.get("deposit"))
		self.assertEqual([t["row"] for t in opt["tenders"]], ["PAY-1"])

		blocks = env.refunds.checkout_blocks([{"kind": "folio", "folio": "FOL-1", "amount": 25.0}], ["FOL-1"])
		self.assertIn("FOL-1", blocks)

		dep_st = env.deposit.deposit_state("RES-1")
		self.assertEqual(dep_st["refund_lane"], "legacy")
		self.assertEqual(dep_st["held"], 100.0)

		pos = env.checkout.settlement_position("RES-1")
		self.assertEqual(pos["deposit_refund_due"], 100.0)
		self.assertEqual(pos["folio_refund_due"], 25.0)

		ctx = env.checkout.checkout_context("RES-1")
		self.assertIn("refund", [b["code"] for b in ctx["blockers"]])

		# native_ready_deposit() must safely handle bridge script objects without a .script attribute
		with patch.object(env.refunds, "native_ready", return_value=True), patch.object(
			env.erp_bridge, "get_bridge_script", return_value=object()
		):
			self.assertFalse(env.refunds.native_ready_deposit())

		# _pe_has_payment_kind() must NOT return True when get_meta is absent/non-callable
		env_pe = self._build_env()
		env_pe.frappe.get_meta = None
		self.assertFalse(env_pe.refunds._pe_has_payment_kind())

	def test_p1_1_checkout_context_survives_rolled_back_preview_folio(self):
		"""P1-1 / eval harness t343: a transient folio created inside _NoTrace and rolled back must not crash checkout_context."""
		env = self._build_env(
			script_body="",
			bridge_scripts=set(),
			workflow_active=False,
			pe_fields=set(),
			has_payment_entry_doctype=False,
		)

		def _post_remaining_nights(res):
			env.site.add_folio(
				"FOL-PREVIEW",
				status="Open",
				balance=120.0,
				payments=[],
				charges=[
					_Doc(
						{
							"name": "FC-PREVIEW-1",
							"charge_type": "Room",
							"description": "Room night",
							"posting_date": "2026-12-12",
							"amount": 120.0,
							"gst_amount": 0.0,
						},
						_store=None,
					)
				],
			)

		with patch.object(sys.modules["kamra.folio"], "post_remaining_nights", side_effect=_post_remaining_nights):
			ctx = env.checkout.checkout_context("RES-1")
		self.assertEqual(ctx["totals"]["owed"], 120.0)
		self.assertNotIn("FOL-PREVIEW", env.site.folios)

	def test_p1_2_settlement_position_compatible_with_minimal_refunds_stub(self):
		"""P1-2: settlement_position works even when kamra.refunds stub omits deposit helpers."""
		env = self._build_env(script_body="", bridge_scripts=set())
		env.site.add_folio("FOL-1", balance=0.0, payments=[])
		minimal_refunds = _mod(
			"kamra.refunds",
			native_ready=lambda: False,
			checkout_credit=lambda *a, **kw: Decimal(0),
		)
		with patch.dict(sys.modules, {"kamra.refunds": minimal_refunds}), patch.object(
			sys.modules["kamra"], "refunds", minimal_refunds
		):
			pos = env.checkout.settlement_position("RES-1")
		self.assertEqual(pos["owed"], 0.0)
		self.assertEqual(pos["refund_due"], 0.0)

	def test_p2_1_multi_receipt_deposit_refund_allocates_newest_first_and_pinned_cap_names_receipt(self):
		"""P2-1: 40 + 60 = 100 across two receipts allocates newest-first (60 + 40), replays idempotently, and pinned excess names the receipt."""
		env = self._build_env(approval_limit=75.0)
		env.site.add_folio(
			"FOL-1",
			payments=[
				{"name": "SD-OLD", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 40.0, "payment_entry": "PE-SD-1"},
				{"name": "SD-NEW", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 60.0, "payment_entry": "PE-SD-2"},
			],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		# options() lists deposit tenders newest-first
		opt = env.refunds.options(env.site.get_doc("Folio", "FOL-1"))
		self.assertEqual([t["row"] for t in opt["deposit"]["tenders"]], ["SD-NEW", "SD-OLD"])

		# Unpinned 100 allocates 60 from SD-NEW then 40 from SD-OLD
		res = env.refunds.request_deposit_refund(
			"RES-1", 100.0, destination_mode="Cash", idempotency_key="multi-dep-100"
		)
		self.assertEqual(len(env.site.bridge_calls), 2)
		self.assertEqual(env.site.bridge_calls[0][1]["source_row"], "SD-NEW")
		self.assertEqual(env.site.bridge_calls[0][1]["amount"], 60.0)
		self.assertEqual(env.site.bridge_calls[1][1]["source_row"], "SD-OLD")
		self.assertEqual(env.site.bridge_calls[1][1]["amount"], 40.0)
		self.assertEqual(res["amount"], 100.0)
		self.assertEqual(len(res["drafts"]), 2)
		self.assertEqual(len(set(res["payment_entries"])), 2)
		self.assertEqual(res["drafts"][0]["source_row"], "SD-NEW")
		self.assertEqual(res["drafts"][1]["source_row"], "SD-OLD")
		self.assertEqual(res["idempotent_replay"], 0)

		# Network retry with same idempotency_key replays both drafts with zero duplicates
		replay = env.refunds.request_deposit_refund(
			"RES-1", 100.0, destination_mode="Cash", idempotency_key="multi-dep-100"
		)
		self.assertEqual(replay["payment_entries"], res["payment_entries"])
		self.assertEqual(replay["idempotent_replay"], 1)
		self.assertEqual(len([p for p in env.site.payment_entries.values() if p.get("payment_type") == "Pay"]), 2)

		# Pinned receipt cap: requesting 70 pinned to 40 receipt raises KMR-DEP-003 referencing that receipt's 40.00 balance
		env_pin = self._build_env(approval_limit=75.0)
		env_pin.site.add_folio(
			"FOL-1",
			payments=[
				{"name": "SD-OLD", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 40.0, "payment_entry": "PE-SD-1"},
				{"name": "SD-NEW", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 60.0, "payment_entry": "PE-SD-2"},
			],
		)
		env_pin.site.add_deposit("DEP-1", collected_amount=100.0)
		with self.assertRaisesRegex(_ValidationError, r"KMR-DEP-003") as ctx:
			env_pin.refunds.request_deposit_refund(
				"RES-1", 70.0, destination_mode="Cash", idempotency_key="pin-over-40", source_row="SD-OLD"
			)
		msg = str(ctx.exception)
		self.assertIn("40.00", msg)
		self.assertIn("SD-OLD", msg)
		self.assertIn("Nothing was paid out.", msg)
		self.assertEqual(env_pin.site.bridge_calls, [])

		# Currency precision rounding: 33.3333 on 2-decimal USD rounds cleanly to 33.33
		r_round = env_pin.refunds.request_deposit_refund(
			"RES-1", 33.3333, destination_mode="Cash", idempotency_key="round-dep-key"
		)
		self.assertEqual(env_pin.site.bridge_calls[-1][1]["amount"], 33.33)
		self.assertEqual(r_round["amount"], 33.33)

	def test_p2_2_treasury_lane_requires_submit_for_approval_permission(self):
		"""P2-2: lane='treasury' refuses callers who cannot submit for treasury approval."""
		env = self._build_env(roles=["Finance"])
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)
		with self.assertRaises(_PermissionError):
			env.refunds.request_deposit_refund(
				"RES-1", 50.0, destination_mode="Card", idempotency_key="treasury-denied", lane="treasury"
			)
		self.assertEqual(env.site.bridge_calls, [])

		# Non-interactive caller also refused on treasury lane
		env_ni = self._build_env(roles=["Front Desk"], interactive_session=False)
		env_ni.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env_ni.site.add_deposit("DEP-1", collected_amount=100.0)
		with self.assertRaises(_PermissionError):
			env_ni.refunds.request_deposit_refund(
				"RES-1", 50.0, destination_mode="Card", idempotency_key="treasury-ni", lane="treasury"
			)
		self.assertEqual(env_ni.site.bridge_calls, [])

	def test_p3_1_kmr_dep_messages_translated_across_all_8_locales_and_jargon_free(self):
		"""P3-1: KMR-DEP-002/003 and treasury permission strings are wrapped in _(), jargon-free, and translated in all 8 locales."""
		source = (KAMRA / "refunds.py").read_text(encoding="utf-8")
		for phrase in ("native deposit refund", "non-bridged", "legacy deposit refund path"):
			self.assertNotIn(phrase, source.lower(), f"kamra/refunds.py must not retain internal jargon {phrase!r}")

		required_messages = (
			"KMR-DEP-002: Deposit refund requests are not yet enabled for this property's accounting setup. "
			"Use the standard deposit refund action if available, or ask your administrator to enable deposit refund requests. "
			"Nothing was paid out.",
			"KMR-DEP-003: Select a held security-deposit receipt on this stay with funds available to refund. "
			"Nothing was paid out.",
			"KMR-DEP-003: Only {0} of the security deposit is still available to refund ({1} is already requested). "
			"Lower the amount. Nothing was paid out.",
			"KMR-DEP-003: Only {0} remains available on security-deposit receipt {1}. "
			"Lower the amount or leave the receipt unselected to refund across all held receipts. Nothing was paid out.",
			"KMR-DEP-003: The deposit refund request exceeds the remaining balance on this security-deposit receipt. "
			"Lower the amount. Nothing was paid out.",
			"KMR-DEP-003: The deposit refund request exceeds the remaining held security deposit. "
			"Lower the amount. Nothing was paid out.",
			"Your role cannot submit deposit refunds for treasury approval.",
		)
		placeholder_re = re.compile(r"\{[^{}]*\}")
		trans_dir = KAMRA / "translations"
		for lang in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			csv_path = trans_dir / f"{lang}.csv"
			with csv_path.open(encoding="utf-8", newline="") as fh:
				rows = {row[0]: row[1] for row in csv.reader(fh) if len(row) >= 2}
			for msg in required_messages:
				with self.subTest(lang=lang, msg=msg[:40]):
					translated = rows.get(msg, "")
					self.assertTrue(translated.strip(), f"{lang}.csv missing translation for: {msg!r}")
					self.assertEqual(
						sorted(placeholder_re.findall(msg)),
						sorted(placeholder_re.findall(translated)),
						f"{lang}.csv placeholder mismatch for: {msg!r}",
					)
					self.assertIsNone(FORBIDDEN_VENDOR.search(translated), f"{lang}.csv brand leak in: {translated!r}")

	def test_p3_2_bridged_pre_s_dep_preserves_legacy_checkout_blocker(self):
		"""P3-2: bridged site BEFORE S-DEP (native_ready True, native_ready_deposit False) keeps backwards-compatible refund blocker."""
		env = self._build_env(script_body="if action == 'guest_refund': ...", till_open=True)
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		self.assertTrue(env.refunds.native_ready())
		self.assertFalse(env.refunds.native_ready_deposit())

		ctx = env.checkout.checkout_context("RES-1")
		codes = [b["code"] for b in ctx["blockers"]]
		self.assertNotIn("deposit_refund", codes, "Pre-S-DEP site must not emit unactionable deposit_refund blocker")
		self.assertIn("refund", codes)
		self.assertEqual(ctx["deposit"]["refund_lane"], "legacy")
		self.assertTrue(ctx["actions"]["can_refund_deposit"])

	def test_p3_3_deposit_state_does_not_swallow_unexpected_options_errors_and_checkout_calls_options_once(self):
		"""P3-3: deposit_state handles PermissionError narrowly (never swallows unexpected RuntimeError) and checkout_context calls options() once."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		with patch.object(env.refunds, "options", side_effect=RuntimeError("unexpected options bug")):
			with self.assertRaisesRegex(RuntimeError, "unexpected options bug"):
				env.deposit.deposit_state("RES-1")

		with patch.object(env.refunds, "options", side_effect=_PermissionError("no read access")):
			st = env.deposit.deposit_state("RES-1")
			self.assertIsNone(st["refund_options"])

		real_options = env.refunds.options
		call_count = 0

		def _counting_options(doc):
			nonlocal call_count
			call_count += 1
			return real_options(doc)

		with patch.object(env.refunds, "options", side_effect=_counting_options):
			env.checkout.checkout_context("RES-1")
		self.assertEqual(call_count, 1, "checkout_context must not invoke refunds.options() twice for the same folio")

	def test_p3_4_api_refund_security_deposit_native_lane_is_idempotent_on_retry(self):
		"""P3-4: refund_security_deposit without idempotency_key uses a deterministic key so retries replay instead of duplicating drafts."""
		env = self._build_env()
		env.site.add_folio(
			"FOL-1",
			payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=100.0)

		first = env.wrappers["refund_security_deposit"]("RES-1", 60.0, mode="Cash", note="Retryable")
		second = env.wrappers["refund_security_deposit"]("RES-1", 60.0, mode="Cash", note="Retryable")
		self.assertEqual(first["idempotent_replay"], 0)
		self.assertEqual(second["idempotent_replay"], 1)
		self.assertEqual(second["payment_entry"], first["payment_entry"])
		self.assertEqual(
			env.site.bridge_calls[0][1]["idempotency_key"],
			env.site.bridge_calls[1][1]["idempotency_key"],
		)
		pay_pes = [p for p in env.site.payment_entries.values() if p.get("payment_type") == "Pay"]
		self.assertEqual(len(pay_pes), 1)

		# Explicit idempotency_key is respected verbatim
		third = env.wrappers["refund_security_deposit"](
			"RES-1", 40.0, mode="Cash", note="Remaining", idempotency_key="caller-explicit-key"
		)
		self.assertEqual(env.site.bridge_calls[-1][1]["idempotency_key"], "caller-explicit-key")
		self.assertNotEqual(third["payment_entry"], first["payment_entry"])

	def test_p3_5_checkout_with_pending_refund_setting_governs_deposit_deferral(self):
		"""P3-5: checkout_with_pending_refund=0 keeps checkout blocked even with submitted/approved pending deposit refunds; =1 allows departure."""
		for label, wf_state, lane in (
			("treasury_submitted", "Pending Approval", "treasury"),
			("desk_approved", "Refund Approved", "desk"),
		):
			with self.subTest(case=label):
				env = self._build_env(checkout_with_pending_refund=0)
				env.site.add_folio(
					"FOL-1",
					balance=0.0,
					payments=[{"name": "SD-ROW-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 100.0, "payment_entry": "PE-SD-1"}],
				)
				env.site.add_deposit("DEP-1", collected_amount=100.0)
				env.site.add_draft_deposit_pe(
					f"PE-SET-{label}",
					folio="FOL-1",
					source_row="SD-ROW-1",
					amount=100.0,
					destination_mode="Card",
					workflow_state=wf_state,
					lane=lane,
				)

				pos_off = env.checkout.settlement_position("RES-1")
				self.assertEqual(pos_off["unreserved_refund"], 100.0)
				ctx_off = env.checkout.checkout_context("RES-1")
				self.assertFalse(ctx_off["settled"])
				self.assertFalse(ctx_off["can_checkout_with_pending_refund"])
				self.assertFalse(ctx_off["actions"]["can_checkout"])
				self.assertIn("deposit_refund", [b["code"] for b in ctx_off["blockers"]])
				self.assertTrue(env.deposit.deposit_state("RES-1")["blocks_checkout"])
				self.assertFalse(
					env.refunds.options(env.site.get_doc("Folio", "FOL-1"))["deposit"]["can_checkout_with_pending_refund"]
				)

				env.site.checkout_with_pending_refund = 1
				pos_on = env.checkout.settlement_position("RES-1")
				self.assertEqual(pos_on["unreserved_refund"], 0.0)
				ctx_on = env.checkout.checkout_context("RES-1")
				self.assertTrue(ctx_on["settled"])
				self.assertTrue(ctx_on["can_checkout_with_pending_refund"])
				self.assertTrue(ctx_on["actions"]["can_checkout"])
				self.assertFalse(env.deposit.deposit_state("RES-1")["blocks_checkout"])
				self.assertTrue(
					env.refunds.options(env.site.get_doc("Folio", "FOL-1"))["deposit"]["can_checkout_with_pending_refund"]
				)

	def test_r2_p1_fractional_unreserved_refund_and_deposit_emit_blockers_in_whole_unit_currency(self):
		"""R2 P1: whole-unit currency (UGX, places=0, eps=0.5) must still emit refund & deposit_refund blockers for 0 < unreserved < eps."""
		with self.subTest("folio_fraction_ugx"):
			env = self._build_env(checkout_with_pending_refund=1)
			env.site.properties["Hotel-1"]["currency"] = "UGX"
			env.site.add_folio(
				"FOL-1",
				balance=-1.0,
				payments=[{"name": "FP-1", "payment_kind": "Payment", "mode": "Cash", "amount": 100.0, "payment_entry": "PE-1"}],
			)
			ledger_mod = sys.modules["kamra.ledger"]
			with (
				patch.object(ledger_mod, "_currency_places", return_value=0),
				patch.object(
					ledger_mod,
					"_settlement_places",
					side_effect=lambda places, amt: 2 if (places == 0 and round(float(amt), 2) != round(float(amt), 0)) else places,
				),
				patch.object(env.refunds, "active_holds", return_value={"FP-1": Decimal("0.68")}),
			):
				ctx = env.checkout.checkout_context("RES-1")
				self.assertFalse(ctx["settled"])
				block = next((b for b in ctx["blockers"] if b["code"] == "refund"), None)
				self.assertIsNotNone(block, f"expected refund blocker in {ctx['blockers']}")
				self.assertAlmostEqual(block["amount"], 0.32, places=2)
				self.assertIn("0.32", block["message"])

		with self.subTest("deposit_fraction_ugx"):
			env = self._build_env(checkout_with_pending_refund=1)
			env.site.properties["Hotel-1"]["currency"] = "UGX"
			env.site.add_folio(
				"FOL-1",
				balance=0.0,
				payments=[{"name": "SD-1", "payment_kind": "Security Deposit", "mode": "Cash", "amount": 1.0, "payment_entry": "PE-SD-1"}],
			)
			env.site.add_deposit("DEP-1", collected_amount=1.0)
			env.site.add_draft_deposit_pe(
				"PE-DEP-PART",
				folio="FOL-1",
				source_row="SD-1",
				amount=0.68,
				destination_mode="Cash",
				workflow_state="Refund Approved",
				lane="desk",
			)
			ledger_mod = sys.modules["kamra.ledger"]
			with (
				patch.object(ledger_mod, "_currency_places", return_value=0),
				patch.object(
					ledger_mod,
					"_settlement_places",
					side_effect=lambda places, amt: 2 if (places == 0 and round(float(amt), 2) != round(float(amt), 0)) else places,
				),
			):
				ctx = env.checkout.checkout_context("RES-1")
				self.assertFalse(ctx["settled"])
				block = next((b for b in ctx["blockers"] if b["code"] == "deposit_refund"), None)
				self.assertIsNotNone(block, f"expected deposit_refund blocker in {ctx['blockers']}")
				self.assertAlmostEqual(block["amount"], 0.32, places=2)
				self.assertIn("0.32", block["message"])

	def test_r2_p3_5_pending_entries_includes_over_limit_desk_deposit_draft(self):
		"""R2 P3-5: pending_entries surfaces over-limit desk deposit Drafts for approvals/overdue while OD-6 still blocks checkout."""
		env = self._build_env(approval_limit=75.0, checkout_with_pending_refund=1)
		env.site.add_folio(
			"FOL-1",
			balance=0.0,
			payments=[{"name": "SD-1", "payment_kind": "Security Deposit", "mode": "Card", "amount": 200.0, "payment_entry": "PE-SD-1"}],
		)
		env.site.add_deposit("DEP-1", collected_amount=200.0)
		_d = env.refunds.frappe._dict
		rows = [
			_d(
				name="PE-DESK-OVER",
				kamra_ref="FOL-1",
				workflow_state="Draft",
				kamra_correction_lane="desk",
				kamra_refund_destination="Card",
				kamra_payment_kind="Security Deposit",
				base_paid_amount=120.0,
				paid_amount=120.0,
				paid_from_account_currency="USD",
				kamra_cross_tender=0,
				kamra_agent_origin=0,
				owner="desk@example.test",
				creation="2026-12-13 00:00:00",
			),
			_d(
				name="PE-DESK-UNDER",
				kamra_ref="FOL-1",
				workflow_state="Draft",
				kamra_correction_lane="desk",
				kamra_refund_destination="Card",
				kamra_payment_kind="Security Deposit",
				base_paid_amount=50.0,
				paid_amount=50.0,
				paid_from_account_currency="USD",
				kamra_cross_tender=0,
				kamra_agent_origin=0,
				owner="desk@example.test",
				creation="2026-12-13 00:00:00",
			),
			_d(
				name="PE-TREAS-DRAFT",
				kamra_ref="FOL-1",
				workflow_state="Draft",
				kamra_correction_lane="treasury",
				kamra_refund_destination="Bank Transfer",
				kamra_payment_kind="Security Deposit",
				base_paid_amount=120.0,
				paid_amount=120.0,
				paid_from_account_currency="USD",
				kamra_cross_tender=0,
				kamra_agent_origin=0,
				owner="desk@example.test",
				creation="2026-12-13 00:00:00",
			),
			_d(
				name="PE-TREAS-PEND",
				kamra_ref="FOL-1",
				workflow_state="Pending Approval",
				kamra_correction_lane="treasury",
				kamra_refund_destination="Bank Transfer",
				kamra_payment_kind="Security Deposit",
				base_paid_amount=120.0,
				paid_amount=120.0,
				paid_from_account_currency="USD",
				kamra_cross_tender=0,
				kamra_agent_origin=0,
				owner="desk@example.test",
				creation="2026-12-13 00:00:00",
			),
			_d(
				name="PE-DESK-APPR",
				kamra_ref="FOL-1",
				workflow_state="Refund Approved",
				kamra_correction_lane="desk",
				kamra_refund_destination="Card",
				kamra_payment_kind="Security Deposit",
				base_paid_amount=120.0,
				paid_amount=120.0,
				paid_from_account_currency="USD",
				kamra_cross_tender=0,
				kamra_agent_origin=0,
				owner="desk@example.test",
				creation="2026-12-13 00:00:00",
			),
		]

		class _FakeCol:
			def __eq__(self, _other):
				return self

			def __ne__(self, _other):
				return self

			def __and__(self, _other):
				return self

			def isin(self, _vals):
				return self

		class _FakeDocType:
			def __getattr__(self, _name):
				return _FakeCol()

		class _FakeQuery:
			def join(self, *_a, **_kw):
				return self

			def on(self, *_a, **_kw):
				return self

			def select(self, *_a, **_kw):
				return self

			def where(self, *_a, **_kw):
				return self

			def orderby(self, *_a, **_kw):
				return self

			def run(self, **_kw):
				return list(rows)

		fake_qb = SimpleNamespace(DocType=lambda _dt: _FakeDocType(), from_=lambda _t: _FakeQuery())
		with patch.object(env.refunds.frappe, "qb", fake_qb, create=True):
			names = [r.name for r in env.refunds.pending_entries("Hotel-1")]
		self.assertEqual(names, ["PE-DESK-OVER", "PE-TREAS-PEND", "PE-DESK-APPR"])
		self.assertFalse(env.refunds.deposit_checkout_governed(rows[0]))
		self.assertFalse(env.refunds.deposit_checkout_governed(rows[2]))
		self.assertTrue(env.refunds.deposit_checkout_governed(rows[3]))
		self.assertTrue(env.refunds.deposit_checkout_governed(rows[4]))


if __name__ == "__main__":
	unittest.main()
