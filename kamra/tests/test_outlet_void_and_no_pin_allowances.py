"""Outlet POS charges on a hotel folio, and no-PIN four-eyes allowance decisions.

Site-less unit tests that run the real functions of `kamra.corrections`,
`kamra.folio`, `kamra.api`, `kamra.authz` and `kamra.approval_policy`:

A. A charge an outlet sent to the folio (`source_ref`) is never voided or
   corrected on the folio, and the refusal comes before any supervisor PIN is
   checked, so no attempt is burned.
B. `allowance_requests` tells the screen what `decide_allowance` will ask for:
   whether this user may decide the row, and whether it takes a PIN.
C. `allowance_voucher` says "Approved with PIN" only where a PIN was checked.
D. Both outlet refusals are translated in every backend language.
"""

from __future__ import annotations

import ast
import csv
import re
import sys
import unittest
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.test_p53_doa_floor_pin import (
	KAMRA,
	_base_site,
	_Dict,
	_Doc,
	_install_doa_floor_script,
	_load_api_functions,
	_load_module,
	_PermissionError,
	_ValidationError,
)

PROP = "Grand Kampala"
VOID_REFUSAL = (
	"Outlet POS charges can't be voided on the hotel folio. Return the check at the "
	"outlet point of sale, or post a folio allowance."
)
CORRECT_REFUSAL = (
	"Outlet POS charges can't be corrected on the hotel folio. Return the check at the "
	"outlet point of sale, or post a folio allowance."
)


def _module(name: str, **attrs) -> ModuleType:
	mod = ModuleType(name)
	vars(mod).update(attrs)
	return mod


def _functions(rel_path: str, names: tuple[str, ...], namespace: dict) -> dict:
	"""Execute the real top-level functions and constants of kamra/<rel_path>."""
	path = KAMRA / rel_path
	selected = []
	for node in ast.parse(path.read_text(encoding="utf-8")).body:
		if isinstance(node, ast.FunctionDef) and node.name in names:
			node.decorator_list = []
			selected.append(node)
		elif isinstance(node, ast.Assign) and {
			t.id for t in node.targets if isinstance(t, ast.Name)
		} & set(names):
			selected.append(node)
	ns = dict(namespace)
	exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), ns)
	return ns


@contextmanager
def _installed(modules: dict[str, ModuleType]):
	"""Serve `modules` to both `import kamra.x` and `from kamra import x`."""
	children = {
		name.split(".")[1]: mod for name, mod in modules.items()
		if name.startswith("kamra.") and name.count(".") == 1
	}
	with patch.dict(sys.modules, modules), patch.multiple(kamra, create=True, **children):
		yield


def _charge(name: str, **values) -> _Dict:
	return _Dict({
		"name": name, "parent": "FOL-001", "charge_type": "Food & Beverage", "description": "Dinner",
		"posting_date": "2026-11-24", "stay_date": "2026-11-24", "qty": 1, "rate": 40000.0,
		"amount": 40000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 40000.0, **values,
	})


class _Folio(_Dict):
	"""A folio document that records its lines and how often it was saved."""

	def append(self, field, row):
		self[field].append(_Dict({"name": f"REV-{len(self[field])}", **row}))

	def save(self, ignore_permissions=False):
		self["saves"] = (self.get("saves") or 0) + 1


def _folio(*charges) -> _Folio:
	return _Folio({
		"name": "FOL-001", "property": PROP, "status": "Open", "invoice_number": None,
		"reservation": "RES-001", "charges": list(charges), "payments": [],
	})


def _outcome(fn, *args, **kwargs) -> str:
	"""The refusal message, or "accepted" when the call went through."""
	try:
		fn(*args, **kwargs)
	except (_ValidationError, _PermissionError) as exc:
		return str(exc)
	return "accepted"


class TestOutletTransferVoid(unittest.TestCase):
	"""Part A: the outlet owns the sale, so the folio does not undo it."""

	def setUp(self):
		self.site = _base_site()
		_authz, self.mods = _load_module("kamra.authz", "authz.py", self.site)
		self.frappe = self.mods["frappe"]
		self.frappe._ = lambda text, *a, **kw: text
		self.outlet = _charge("CH-OUTLET", source_ref="POS-INV-0042")
		self.plain = _charge("CH-PLAIN", charge_type="Laundry", description="Shirts", source_ref=None)
		self.mods.update({
			"kamra.business_date": _module("kamra.business_date", get_business_date=lambda prop: "2026-11-25"),
			"kamra.package_folio": _module(
				"kamra.package_folio",
				parse_package_charge_key=lambda key: None,
				inclusive_bundle_sibling_rows=lambda charges, rows, **kw: ([], {}),
			),
			"kamra.packages": _module(
				"kamra.packages", folio_package_inclusion_maps=lambda doc: ("Inclusive", {}, {}, {})),
		})

	def test_row_correction_is_blocked_with_the_outlet_remedy(self):
		reversed_outlet = _charge("CH-RETURNED", source_ref="POS-INV-0043")
		doc = _folio(self.outlet, self.plain, reversed_outlet,
		             _charge("CH-REV", amount=-40000.0, reversal_of="CH-RETURNED"))
		ns = _functions("corrections.py", ("_block", "FISCAL", "JOURNAL"), {
			"frappe": self.frappe,
			"get_business_date": lambda prop: "2026-11-25",
			"_package_bundle_context": lambda _doc, row: ([row], False),
		})
		self.assertEqual(ns["_block"](doc, self.outlet, True, None), VOID_REFUSAL)
		self.assertEqual(ns["_block"](doc, self.plain, True, None), "")
		# a line that is already voided keeps saying so
		self.assertIn("already been voided", ns["_block"](doc, reversed_outlet, True, None))

	def test_void_charges_refuses_the_whole_batch_and_writes_nothing(self):
		logged = []
		self.mods.update({
			"kamra.ledger": _module(
				"kamra.ledger", _original_charge_entry=lambda *a: None, code_for_charge_type=lambda ct: "2000",
				record_charge_ledger=lambda *a, **kw: None),
			"kamra.localization": _module("kamra.localization", money_text=lambda prop, amount: f"UGX {amount}"),
			"kamra.savings": _module("kamra.savings", log_action=lambda *a, **kw: logged.append(a)),
			"kamra.webhooks": _module("kamra.webhooks", emit_charge_voided=lambda *a: None),
		})
		ns = _functions("folio.py", ("void_charges", "voided_rows", "_is_closed_or_invoiced"), {
			"frappe": self.frappe, "SHARE_CHARGE_FIELDS": (), "SETTLEMENT_CHARGE_TYPES": (),
			"_contract_fx_trail": lambda row: {}, "_recalculate": lambda folio: None,
			"settlement_balance": lambda folio: 0,
		})
		with _installed(self.mods):
			mixed = _folio(self.plain, self.outlet)
			self.assertEqual(_outcome(ns["void_charges"], mixed, ["CH-PLAIN", "CH-OUTLET"], "Wrong room"), VOID_REFUSAL)
			self.assertEqual([c.name for c in mixed.charges], ["CH-PLAIN", "CH-OUTLET"])
			self.assertIsNone(mixed.get("saves"))
			self.assertEqual(logged, [])

			hotel_only = _folio(self.plain)
			self.assertEqual(_outcome(ns["void_charges"], hotel_only, ["CH-PLAIN"], "Wrong room"), "accepted")
			self.assertEqual(hotel_only.charges[-1].reversal_of, "CH-PLAIN")
			self.assertEqual(hotel_only.saves, 1)

	def test_void_folio_charge_refuses_before_any_supervisor_pin_attempt(self):
		signoffs, reasons, voids = [], [], []
		self.site.tables["Folio Charge"] = [self.outlet, self.plain]
		self.site.meta_fields["Folio Charge"] = {"source_ref"}

		def signoff(*args, **kwargs):
			signoffs.append(kwargs["supervisor_pin"])
			return "gm@alpha.ug", None

		self.mods.update({
			# every line reads as an audited night, the path that takes a supervisor PIN
			"kamra.stay_window": _module(
				"kamra.stay_window", is_audited_night_charge=lambda row, bdate: "2026-11-24",
				verify_audited_void_signoff=signoff),
			"kamra.ledger": _module(
				"kamra.ledger", require_reason=lambda *a, **kw: reasons.append(a) or "Wrong room"),
			"kamra.folio": _module(
				"kamra.folio", _line_tax=lambda row, amount: Decimal(0), payment_savepoint=nullcontext,
				void_charge=lambda folio, row, *a, **kw: voids.append(row) or {"ok": True}),
		})
		ns = _load_api_functions(
			self.site, ("void_folio_charge",),
			extra_ns={
				"_pin_guard": lambda folio, pin: None, "_lock_folio_scope": lambda **kw: None,
				"_with_snapshot_retry": lambda fn: fn(),
			},
			extra_modules=self.mods,
		)
		self.site.tables["Folio"] = [_folio(self.outlet, self.plain)]
		void = ns["void_folio_charge"]
		with _installed(self.mods):
			signed = {"reason": "Wrong room", "supervisor_user": "gm@alpha.ug", "supervisor_pin": "0000"}
			self.assertEqual(_outcome(void, "FOL-001", "CH-OUTLET", **signed), VOID_REFUSAL)
			self.assertEqual((signoffs, reasons, voids), ([], [], []))
			self.assertEqual(_outcome(void, "FOL-001", "CH-PLAIN", **signed), "accepted")
			self.assertEqual((signoffs, voids), (["0000"], ["CH-PLAIN"]))

	def test_correct_folio_charge_refuses_before_the_reason_and_supervisor_check(self):
		folio = _folio(self.outlet, self.plain)
		self.site.tables["Folio"] = [folio]
		self.site.tables["Folio Charge"] = [self.outlet, self.plain]

		def reason_check(*args, **kwargs):
			raise _ValidationError("reached the reason and supervisor check")

		unused = {name: None for name in (
			"_original_charge_entry", "code_is_alcohol", "record_charge_ledger", "resolve_transaction_code")}
		self.mods.update({
			"kamra.ledger": _module("kamra.ledger", require_reason=reason_check, **unused),
			"kamra.folio": _module(
				"kamra.folio", settlement_balance=lambda doc: 0, void_pairs=lambda doc: set()),
		})
		ns = _load_api_functions(
			self.site, ("_correct_folio_charge_once", "_UNCORRECTABLE"),
			extra_ns={"_pin_guard": lambda folio, pin: None, "_lock_folio_scope": lambda **kw: None},
			extra_modules=self.mods,
		)
		correct = ns["_correct_folio_charge_once"]
		with _installed(self.mods):
			self.assertEqual(
				_outcome(correct, "FOL-001", "CH-OUTLET", reason="Wrong price", amount=30000), CORRECT_REFUSAL)
			self.assertEqual(
				_outcome(correct, "FOL-001", "CH-PLAIN", reason="Wrong price", amount=30000),
				"reached the reason and supervisor check")
		self.assertEqual(len(folio.charges), 2)


class TestNoPinAllowanceDecisions(unittest.TestCase):
	"""Part B: what the allowance list tells the screen matches the decision."""

	def _env(self, *, user="gm@alpha.ug", pin_on=False, workflow=False, doa=True, floor_max=50000.0, agent=False):
		site = _base_site(user=user, floor_max=floor_max)
		if doa:
			_install_doa_floor_script(site, [], floor_max=floor_max)
		if workflow:
			site.tables["Workflow"] = [
				{"name": "Allowance Request Approval", "document_type": "Allowance Request", "is_active": 1}]
		site.flags["kamra_agent_origin"] = agent
		authz, mods = _load_module("kamra.authz", "authz.py", site)
		settings = {
			"allowance_approval": "Hotel Admin or Finance", "allowance_approval_above": 0,
			"approval_pin_manager_resign": int(pin_on),
		}
		mods["kamra.settings"].get_setting = lambda prop, key, default=None: settings.get(key, default)
		self.waivers, self.posted = [], []

		def post(folio, amount, text, gst_rate, approver=None, requested_by=None, req=None, reason_code=None):
			self.posted.append((req.name, approver))
			req["serial"] = f"ALW-GK-26-{len(self.posted):05d}"

		mods.update({
			"kamra.authz": authz,
			"kamra.credit": _module("kamra.credit", _is_agent=lambda: False),
			"kamra.ledger": _module("kamra.ledger", _currency_places=lambda prop: 0),
			"kamra.localization": _module("kamra.localization", money_text=lambda prop, amount: f"UGX {amount}"),
			"kamra.refunds": _module("kamra.refunds", approvals=lambda prop, folio=None: []),
			"kamra.savings": _module("kamra.savings", log_action=lambda *a, **kw: self.waivers.append(kw)),
			"kamra.webhooks": _module("kamra.webhooks", emit_approval=lambda *a: None),
		})
		with _installed(mods):
			policy, _ = _load_module("kamra.approval_policy", "approval_policy.py", site, extra_modules=mods)
		mods["kamra.approval_policy"] = policy
		api = _load_api_functions(
			site,
			("allowance_requests", "decide_allowance", "_may_approve_allowance",
			 "_allowance_approver_roles", "_ALLOWANCE_APPROVERS"),
			extra_ns={
				"assert_property_access": lambda prop: None, "_post_allowance": post,
				"_pin_guard": lambda folio, pin: None,
			},
			extra_modules=mods,
		)
		return site, mods, api

	def _request(self, site, name, amount=30000.0, **values):
		site.tables["Allowance Request"].append(_Doc({
			"doctype": "Allowance Request", "name": name, "property": PROP, "folio": "FOL-001",
			"reservation": "RES-001", "amount": amount, "gst_rate": 0, "reason": "Service recovery",
			"status": "Pending", "requested_by": "desk@alpha.ug", "owner": "desk@alpha.ug",
			"requested_on": "2026-11-25 09:30:00", "serial": None, **values,
		}, store=site.tables))

	def _list(self, mods, api, **kwargs):
		with _installed(mods):
			out = api["allowance_requests"](PROP, **kwargs)
		return out, {r.name: r for r in out["requests"]}

	def _facts(self, row):
		return {key: row.get(key) for key in ("has_workflow", "pin_required", "pin_reason", "self_requested", "can_decide_row")}

	def test_no_pin_within_the_cap_and_pin_above_it_matches_the_decision(self):
		site, mods, api = self._env(pin_on=False, floor_max=50000.0)
		self._request(site, "ALW-IN", 50000.0)
		self._request(site, "ALW-OVER", 50001.0)
		out, rows = self._list(mods, api)

		self.assertEqual(self._facts(rows["ALW-IN"]), {
			"has_workflow": False, "pin_required": False, "pin_reason": "policy_off",
			"self_requested": False, "can_decide_row": True})
		self.assertEqual(self._facts(rows["ALW-OVER"]), {
			"has_workflow": False, "pin_required": True, "pin_reason": "doa_cap",
			"self_requested": False, "can_decide_row": True})
		self.assertEqual((out["can_decide"], out["has_workflow"], out["floor_override_max_amount"]), (True, False, 50000.0))

		# the decision agrees with both rows
		with _installed(mods):
			self.assertEqual(_outcome(api["decide_allowance"], "ALW-IN", approve=1), "accepted")
			self.assertNotEqual(_outcome(api["decide_allowance"], "ALW-OVER", approve=1), "accepted")
		self.assertEqual(self.posted, [("ALW-IN", "gm@alpha.ug")])
		self.assertEqual([w["action_type"] for w in self.waivers], ["approval_waived_by_policy"])

	def test_property_policy_on_still_asks_for_the_pin(self):
		site, mods, api = self._env(pin_on=True)
		self._request(site, "ALW-1")
		_out, rows = self._list(mods, api)
		self.assertEqual((rows["ALW-1"].pin_required, rows["ALW-1"].pin_reason), (True, "policy_on"))
		self.assertIs(rows["ALW-1"].can_decide_row, True)

	def test_maker_cannot_decide_own_request_by_requester_or_owner_in_any_case(self):
		site, mods, api = self._env()
		self._request(site, "ALW-ASKED", requested_by="GM@Alpha.ug")
		self._request(site, "ALW-OWNED", owner="GM@ALPHA.UG")
		self._request(site, "ALW-OTHER")
		out, rows = self._list(mods, api)
		self.assertEqual({n: (r.self_requested, r.can_decide_row) for n, r in rows.items()}, {
			"ALW-ASKED": (True, False), "ALW-OWNED": (True, False), "ALW-OTHER": (False, True)})
		self.assertTrue(out["can_decide"])
		with _installed(mods):
			for name in ("ALW-ASKED", "ALW-OWNED"):
				self.assertIn("HSP-DOA-SELF", _outcome(api["decide_allowance"], name, approve=1))
		self.assertEqual(self.posted, [])

	def test_active_workflow_needs_no_pin_even_above_the_cap(self):
		site, mods, api = self._env(user="finance@alpha.ug", workflow=True, pin_on=True)
		self._request(site, "ALW-WF", 900000.0)
		out, rows = self._list(mods, api)
		self.assertEqual(self._facts(rows["ALW-WF"]), {
			"has_workflow": True, "pin_required": False, "pin_reason": "not_needed",
			"self_requested": False, "can_decide_row": True})
		self.assertIs(out["has_workflow"], True)

	def test_administrator_is_not_a_named_approver_under_workflow_or_delegated_authority(self):
		for workflow, doa, allowed in ((True, False, False), (False, True, False), (False, False, True)):
			with self.subTest(workflow=workflow, doa=doa):
				site, mods, api = self._env(user="Administrator", workflow=workflow, doa=doa)
				self._request(site, "ALW-1")
				out, rows = self._list(mods, api)
				self.assertIs(out["can_decide"], allowed)
				self.assertIs(rows["ALW-1"].can_decide_row, allowed)

	def test_agent_origin_never_decides(self):
		site, mods, api = self._env(agent=True)
		self._request(site, "ALW-1")
		out, rows = self._list(mods, api)
		self.assertIs(out["can_decide"], False)
		self.assertIs(rows["ALW-1"].can_decide_row, False)
		self.assertEqual((rows["ALW-1"].pin_required, rows["ALW-1"].pin_reason), (True, "agent_origin"))

	def test_reject_asks_for_the_cashier_pin_only_when_the_decision_does(self):
		for user, setting, asks in (("gm@alpha.ug", 1, True), ("gm@alpha.ug", 0, False), ("Administrator", 1, False)):
			with self.subTest(user=user, setting=setting):
				site, mods, api = self._env(user=user, doa=False)
				site.tables["Property"][0]["require_cashier_pin"] = setting
				authz = mods["kamra.authz"]
				api["_pin_guard"] = lambda folio, pin, authz=authz: authz.require_cashier_pin(PROP, pin)
				self._request(site, "ALW-1")
				out, _rows = self._list(mods, api)
				self.assertIs(out.get("require_cashier_pin"), asks)
				# rejecting with a blank PIN is refused exactly where the list says so
				with _installed(mods):
					outcome = _outcome(api["decide_allowance"], "ALW-1", approve=0, note="Signed chit on file")
				self.assertEqual("PIN_REQUIRED" in outcome, asks, outcome)
				self.assertEqual(outcome == "accepted", not asks, outcome)

	def test_accounts_staff_who_see_only_refunds_still_learn_if_a_workflow_decides(self):
		for workflow in (True, False):
			with self.subTest(workflow=workflow):
				site, mods, api = self._env(user="desk@alpha.ug", workflow=workflow)
				site.tables["Has Role"] = [{"parent": "desk@alpha.ug", "parenttype": "User", "role": "Accounts User"}]
				self._request(site, "ALW-1")
				out, _rows = self._list(mods, api)
				self.assertEqual((out["requests"], out["can_decide"]), ([], False))
				self.assertIs(out.get("has_workflow"), workflow)

	def test_front_desk_and_decided_rows_offer_no_decision(self):
		site, mods, api = self._env(user="desk@alpha.ug")
		self._request(site, "ALW-WAITING", requested_by="duty@alpha.ug", owner="duty@alpha.ug")
		out, rows = self._list(mods, api)
		self.assertIs(out["can_decide"], False)
		self.assertIs(rows["ALW-WAITING"].can_decide_row, False)

		site, mods, api = self._env(pin_on=True)
		self._request(site, "ALW-DONE", status="Approved", decided_by="finance@alpha.ug")
		out, rows = self._list(mods, api, status="Approved")
		self.assertIs(out["can_decide"], True)
		self.assertEqual(self._facts(rows["ALW-DONE"]), {
			"has_workflow": False, "pin_required": False, "pin_reason": None,
			"self_requested": False, "can_decide_row": False})

	def _decide_then_print(self, *, pin_on=False, workflow=False, pin=None, **decision):
		"""Approve a request with the real decision, then read its voucher."""
		site, mods, api = self._env(pin_on=pin_on, workflow=workflow, doa=False)
		log = site.tables["Agent Action Log"] = []
		mods["kamra.savings"].log_action = lambda action_type, *args, **row: log.append(
			{"name": f"LOG-{len(log)}", "action_type": action_type, **row})
		checked = []

		def verify_supervisor(prop, supervisor, supplied, **kwargs):
			if supplied != "2468":
				raise _ValidationError("Wrong cashier PIN.")
			checked.append(supervisor)
			return supervisor

		def apply_workflow(doc, action):
			# as the framework does: move the state, then leave a Workflow comment
			doc.update(status="Approved", decided_by=site.session.user)
			site.tables.setdefault("Comment", []).append({
				"name": "COM-1", "comment_type": "Workflow", "reference_doctype": doc.doctype, "reference_name": doc.name})

		mods["kamra.authz"].verify_supervisor = verify_supervisor
		mods["frappe.model"] = _module("frappe.model")
		mods["frappe.model.workflow"] = _module("frappe.model.workflow", apply_workflow=apply_workflow)
		self._request(site, "ALW-1")
		with _installed(mods):
			self.assertEqual(_outcome(api["decide_allowance"], "ALW-1", approve=1, pin=pin, **decision), "accepted")
		return self._voucher(site, mods, "ALW-1"), checked

	def _voucher(self, site, mods, name):
		mods["frappe.utils"].get_fullname = lambda user: user
		site.tables.setdefault("Reservation", [{"name": "RES-001", "guest_name": "Amina", "room": None}])
		api = _load_api_functions(
			site, ("allowance_voucher", "_allowance_approver_roles", "_ALLOWANCE_APPROVERS"),
			extra_ns={"assert_property_access": lambda prop: None}, extra_modules=mods)
		with _installed(mods):
			return api["allowance_voucher"](name)

	def test_voucher_claims_a_pin_only_when_the_decision_checked_one(self):
		cases = {
			"policy asks for the PIN": (dict(pin_on=True, pin="2468"), True),
			"PIN typed though policy waives it": (dict(pin="2468"), True),
			"policy waives the PIN": ({}, False),
			"workflow decides": (dict(workflow=True), False),
		}
		for case, (decision, with_pin) in cases.items():
			with self.subTest(case=case):
				voucher, checked = self._decide_then_print(**decision)
				self.assertEqual(checked, ["gm@alpha.ug"] if with_pin else [])
				self.assertEqual((voucher["approved_by"], voucher["approved_with_pin"]), ("gm@alpha.ug", with_pin))

	def test_voucher_reads_the_record_of_allowances_decided_elsewhere(self):
		site, mods, _api = self._env()
		done = {"status": "Approved", "decided_on": "2026-11-25 10:00:00", "decided_by": "gm@alpha.ug"}
		for serial, values in enumerate((
			{"name": "ALW-DESK"},
			{"name": "ALW-OWN-WAIVED", "requested_by": "gm@alpha.ug"},
			{"name": "ALW-OWN-SIGNED", "requested_by": "gm@alpha.ug", "folio": "FOL-002"},
			{"name": "ALW-INBOX"},
			{"name": "ALW-NO-APPROVER", "decided_by": None},
		)):
			self._request(site, **{**done, "serial": f"SER-{serial}", **values})
		# post_allowance logs a manager's own waived allowance against the folio
		site.tables["Agent Action Log"] = [{
			"name": "LOG-1", "action_type": "approval_waived_by_policy", "reference_doctype": "Folio",
			"reference_name": "FOL-001", "approver": "gm@alpha.ug"}]
		# a decision saved straight from the inbox leaves a completed action, no comment
		site.tables["Workflow Action"] = [{
			"name": "WA-1", "reference_doctype": "Allowance Request", "reference_name": "ALW-INBOX", "status": "Completed"}]
		self.assertEqual(
			{r["name"]: self._voucher(site, mods, r["name"])["approved_with_pin"] for r in site.tables["Allowance Request"]},
			{"ALW-DESK": True, "ALW-OWN-WAIVED": False, "ALW-OWN-SIGNED": True, "ALW-INBOX": False, "ALW-NO-APPROVER": False})


class TestOutletRefusalTranslations(unittest.TestCase):
	"""Part D: staff read why the folio refuses in their own language."""

	def test_both_refusals_are_translated_in_every_language(self):
		catalogues = sorted((KAMRA / "translations").glob("*.csv"))
		self.assertEqual([path.stem for path in catalogues], ["ar", "de", "es", "fil", "fr", "id", "pt", "zh"])
		for path in catalogues:
			with path.open(encoding="utf-8", newline="") as handle:
				rows = [row for row in csv.reader(handle) if row]
			for message in (VOID_REFUSAL, CORRECT_REFUSAL):
				with self.subTest(locale=path.stem, message=message[:45]):
					found = [row[1].strip() for row in rows if row[0] == message]
					self.assertEqual(len(found), 1, "rows for the message")
					self.assertNotIn(found[0], ("", message))
					self.assertNotRegex(found[0], re.compile(r"(?<![a-z0-9])(?:kamra|frappe|erpnext|ury|sap)(?![a-z0-9])", re.I))


if __name__ == "__main__":
	unittest.main()
