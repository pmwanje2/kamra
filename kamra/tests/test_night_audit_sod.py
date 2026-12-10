"""RED->GREEN tests for Kamra K-NA-SOD (BUG-P1-06): Night Audit Segregation of Duties.

Covers Blueprint §7.2-§7.3 (N1-N7):
- Property.front_desk_may_close_day (Check, default 1) and kamra/settings.py registration
- N1: Front Desk-only refused eod_acknowledge & inline acknowledge with KMR-NA-001
- N2: Night Auditor owning any listed open till refused with KMR-NA-002 (and draft re-check)
- N3: Authorized roles (Night Auditor, Finance, Accounts Manager, Hotel Admin) not owning
      a listed open till can acknowledge and log the action
- N4: Agent origin (Kamra Agent role or MCP/agent flags) refused with KMR-NA-004 (white-label safe)
- N5: front_desk_may_close_day = 0 refuses Front Desk close (run_night_audit & eod_progress close step)
      with KMR-NA-003 while keeping view/prep open and keeping NA_OVERRIDE_ROLES + Kamra Agent allowed
- N6: front_desk_may_close_day = 1 (or unset) keeps Front Desk close backward-compatible
- Honest UI permission flags on eod_session / eod_overview / night_audit_precheck
- GL_VARIANCE_OVERRIDE_ROLES and gl_control_tieout untouched (#178 / #11862)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness, ValidationError

KAMRA_ROOT = Path(__file__).resolve().parents[1]
PROPERTY_JSON = KAMRA_ROOT / "kamra" / "doctype" / "property" / "property.json"
FORBIDDEN_VENDOR_RE = re.compile(r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])", re.I)


class TestNightAuditSoD(RateMatrixHarness):
	modules = (
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.credit",
		"kamra.ledger",
		"kamra.settings",
		"kamra.night_audit",
		"kamra.folio",
		"kamra.api",
	)

	def extra_modules(self):
		self.can_see_figures = True
		self.logged_actions: list[tuple] = []
		dashboards_mod = SimpleNamespace(sees_figures=lambda: self.can_see_figures)
		crs_mod = SimpleNamespace(assert_property_access=lambda prop: None)
		savings_mod = SimpleNamespace(
			log_action=lambda *args, **kwargs: self.logged_actions.append((args, kwargs))
		)
		no_show_mod = SimpleNamespace(
			property_now=lambda prop: "2026-11-24 23:00:00",
			site_time_utc=lambda dt: dt,
		)
		return {
			"kamra.dashboards": dashboards_mod,
			"kamra.crs": crs_mod,
			"kamra.savings": savings_mod,
			"kamra.no_show": no_show_mod,
		}

	def setUp(self):
		super().setUp()
		access = patch.object(self.night_audit.audit_run_access, "frappe", self.frappe)
		access.start()
		self.addCleanup(access.stop)
		for attr, mod in (
			("night_audit", self.night_audit),
			("folio", self.folio),
			("api", self.api),
			("settings", self.settings),
			("approval_policy", self.approval_policy),
			("credit", self.credit),
			("authz", self.authz),
		):
			p = patch.object(kamra, attr, mod, create=True)
			p.start()
			self.addCleanup(p.stop)

		self.user_roles: dict[str, list[str]] = {}
		self.frappe.get_roles = lambda user=None: list(
			self.user_roles.get(user or self.frappe.session.user, self.roles)
		)
		self.authz.restricted_properties = lambda user=None: None
		self.frappe.local.message_log = []
		self.frappe.db.count = lambda doctype, filters=None: 0
		self.frappe.db.savepoint = lambda name: None
		self.frappe.db.rollback = lambda save_point=None: None
		self.frappe.db.commit = lambda: None
		self.frappe.cache = lambda: SimpleNamespace(
			hget=lambda *_: None, hset=lambda *_: None, hdel=lambda *_: None, delete_key=lambda *_: None
		)
		self.frappe.qb = SimpleNamespace(
			get_query=lambda *args, **kwargs: SimpleNamespace(
				run=lambda **kw: self.fail("Night audit reached posting without SoD refusal")
			)
		)
		self.frappe.conf = {"kamra_white_label": "1", "kamra_product_name": "Maximus Hotel", "kamra_assistant_name": "Eve"}
		self.prop = "Tankhill Inn"
		self.bd = "2026-11-24"
		self.add(
			"Property",
			self.prop,
			property_name=self.prop,
			currency="UGX",
			business_date=self.bd,
			disabled=0,
			require_cashier_pin=0,
			front_desk_may_close_day=1,
		)
		self.records["Property"] = [self.docs[("Property", self.prop)]]

	def _as(self, user: str, roles: list[str]):
		self.frappe.session.user = user
		self.roles = list(roles)
		self.user_roles[user] = list(roles)

	def _make_draft(self, acknowledgements=None):
		draft = self.add(
			"Night Audit Run",
			f"AUDIT-{self.bd}-{self.prop}",
			property=self.prop,
			business_date=self.bd,
			status="Draft",
			eod_step=1,
			eod_state="{}",
			auditor_notes=None,
			acknowledgements=json.dumps(acknowledgements) if acknowledgements is not None else None,
			save=lambda **_: None,
		)
		return draft

	def _open_tills_check(self, items: list[dict], *, severity: str = "block", truncated: bool = False) -> dict:
		return {
			"key": "open_tills",
			"title": "Open cashier tills",
			"severity": severity,
			"count": len(items),
			"items": items,
			"action": "Close each till under Finance -> Cashier.",
			"truncated": truncated,
		}

	def _simple_blocker(self, key: str, title: str) -> dict:
		return {
			"key": key,
			"title": title,
			"severity": "block",
			"count": 1,
			"items": [{"name": "ITEM-1"}],
			"action": f"Resolve {title}.",
		}

	def _with_draft_db(self, draft):
		base_get_value = self.get_value

		def get_value(doctype, name, fieldname="name", as_dict=False, **kwargs):
			if doctype == "Night Audit Run" and isinstance(name, dict):
				if name.get("status") == "Draft" and name.get("property") == self.prop:
					return draft.name
				return None
			return base_get_value(doctype, name, fieldname, as_dict=as_dict, **kwargs)

		return patch.object(self.frappe.db, "get_value", side_effect=get_value)

	# --- Schema & Settings Governance -----------------------------------------

	def test_property_doctype_and_settings_register_front_desk_may_close_day(self):
		schema = json.loads(PROPERTY_JSON.read_text(encoding="utf-8"))
		self.assertIn("front_desk_may_close_day", schema["field_order"])
		field = next((f for f in schema["fields"] if f["fieldname"] == "front_desk_may_close_day"), None)
		self.assertIsNotNone(field, "Property DocType must define front_desk_may_close_day")
		self.assertEqual(field["fieldtype"], "Check")
		self.assertEqual(str(field.get("default")), "1")

		self.assertIn("front_desk_may_close_day", self.settings.SETTINGS)
		mod, spec = self.settings.SETTINGS["front_desk_may_close_day"]
		self.assertEqual(mod.id, "front-desk")
		self.assertEqual(spec.store, "property")
		self.assertEqual(spec.type, "check")
		self.assertEqual(spec.default, 1)

		# Default is 1 when unset; respects explicit 0 and 1.
		self.docs[("Property", self.prop)]["front_desk_may_close_day"] = None
		self.assertEqual(self.settings.get_setting(self.prop, "front_desk_may_close_day"), 1)
		self.docs[("Property", self.prop)]["front_desk_may_close_day"] = 0
		self.assertEqual(self.settings.get_setting(self.prop, "front_desk_may_close_day"), 0)
		self.docs[("Property", self.prop)]["front_desk_may_close_day"] = 1
		self.assertEqual(self.settings.get_setting(self.prop, "front_desk_may_close_day"), 1)

	def test_constants_and_gl_variance_override_roles_preserved(self):
		self.assertEqual(
			self.night_audit.NA_OVERRIDE_ROLES,
			("Night Auditor", "Finance", "Accounts Manager", "Hotel Admin"),
		)
		self.assertEqual(self.night_audit.GL_VARIANCE_OVERRIDE_ROLES, ("Finance", "Hotel Admin"))
		self.assertIn("Front Desk", self.night_audit.AUDIT_ROLES)

	# --- N1: Front Desk cannot acknowledge blocking checks --------------------

	def test_n1_front_desk_refused_eod_acknowledge_blocking_checks(self):
		self._as("winnie@tankhill.test", ["Front Desk"])
		draft = self._make_draft()
		checks = [
			self._open_tills_check([{"session": "CS-1", "user": "other@tankhill.test"}]),
			self._simple_blocker("open_pos_bills", "Open restaurant bills"),
			self._simple_blocker("departures_due", "Departures still in house"),
		]
		for check in checks:
			with (
				self.subTest(key=check["key"]),
				patch.object(self.night_audit, "_draft", return_value=draft.name),
				patch.object(self.night_audit, "run_checks", return_value=checks),
			):
				with self.assertRaises(self.frappe.PermissionError) as caught:
					self.night_audit.eod_acknowledge(self.prop, check["key"], "Overriding from desk")
				msg = str(caught.exception)
				self.assertIn("KMR-NA-001", msg)
				self.assertIn(
					"Overriding a blocking End of Day check needs a Night Auditor, Finance or Hotel Admin. Nothing was changed.",
					msg,
				)
				self.assertIsNone(draft.acknowledgements)
				self.assertEqual(self.logged_actions, [])

	def test_n1_front_desk_cannot_bypass_via_inline_run_night_audit_acknowledge(self):
		self._as("winnie@tankhill.test", ["Front Desk"])
		self.docs[("Property", self.prop)]["front_desk_may_close_day"] = 1
		draft = self._make_draft()
		check = self._open_tills_check([{"session": "CS-1", "user": "other@tankhill.test"}])
		with (
			self._with_draft_db(draft),
			patch.object(self.night_audit, "run_checks", return_value=[check]),
			patch.object(self.night_audit, "auto_extend_departures", return_value=[]),
			patch.object(self.folio, "audit_clock"),
			patch.object(self.folio, "nowdate", return_value=self.bd),
		):
			with self.assertRaises(self.frappe.PermissionError) as caught:
				self.api.run_night_audit(self.prop, self.bd, acknowledge=["open_tills"], note="Bypass attempt")
			self.assertIn("KMR-NA-001", str(caught.exception))

	# --- N2: Night Auditor cannot acknowledge own open till -------------------

	def test_n2_night_auditor_cannot_acknowledge_own_open_till(self):
		self._as("auditor@tankhill.test", ["Night Auditor"])
		draft = self._make_draft()
		cases = (
			("single own local till", [{"session": "CS-1", "user": "auditor@tankhill.test"}]),
			(
				"mixed tills including own",
				[
					{"session": "CS-1", "user": "cashier@tankhill.test"},
					{"session": "CS-2", "user": "AUDITOR@tankhill.test"},
				],
			),
			(
				"own outlet till",
				[{"session": "POS-1", "user": "auditor@tankhill.test", "source": "outlet", "outlet": "Bar"}],
			),
		)
		for label, items in cases:
			check = self._open_tills_check(items)
			with (
				self.subTest(case=label),
				patch.object(self.night_audit, "_draft", return_value=draft.name),
				patch.object(self.night_audit, "run_checks", return_value=[check]),
			):
				with self.assertRaises(self.frappe.PermissionError) as caught:
					self.night_audit.eod_acknowledge(self.prop, "open_tills", "Will count in the morning")
				msg = str(caught.exception)
				self.assertIn("KMR-NA-002", msg)
				self.assertIn(
					"You can't acknowledge your own open till. Close it, or ask another night auditor.",
					msg,
				)
				self.assertIsNone(draft.acknowledgements)
				self.assertEqual(self.logged_actions, [])

	def test_n2_own_open_till_also_refused_inline_and_invalidates_stale_draft_ack(self):
		self._as("auditor@tankhill.test", ["Night Auditor"])
		draft = self._make_draft()
		check = self._open_tills_check([{"session": "CS-1", "user": "auditor@tankhill.test"}])
		with (
			self._with_draft_db(draft),
			patch.object(self.night_audit, "run_checks", return_value=[check]),
			patch.object(self.night_audit, "auto_extend_departures", return_value=[]),
			patch.object(self.folio, "audit_clock"),
			patch.object(self.folio, "nowdate", return_value=self.bd),
		):
			with self.assertRaises(self.frappe.PermissionError) as caught:
				self.api.run_night_audit(self.prop, self.bd, acknowledge=["open_tills"], note="Inline own till")
			self.assertIn("KMR-NA-002", str(caught.exception))

		# Previously saved draft ack by auditor becomes invalid if auditor now owns an open till.
		stale = json.dumps([{"key": "open_tills", "by": "auditor@tankhill.test", "note": "Approved earlier"}])
		self.assertEqual(self.night_audit.draft_acknowledgements(self.prop, [check], stale), [])

	def test_open_tills_ack_invalidated_when_new_or_unreviewed_till_opens(self):
		# R1 P2-1: An open_tills acknowledgement covers only the till sessions reviewed at ack time.
		self._as("auditor@tankhill.test", ["Night Auditor"])
		initial_check = self._open_tills_check([{"session": "CS-1", "user": "cashier@tankhill.test"}])
		draft = self._make_draft()
		with (
			patch.object(self.night_audit, "_draft", return_value=draft.name),
			patch.object(self.night_audit, "run_checks", return_value=[initial_check]),
		):
			result = self.night_audit.eod_acknowledge(self.prop, "open_tills", "Reviewed cashier till CS-1")
		ack_row = result["acknowledgement"]
		self.assertEqual(ack_row.get("sessions"), ["CS-1"])

		# Same open till -> ack still applies.
		kept = self.night_audit.draft_acknowledgements(self.prop, [initial_check], draft.acknowledgements)
		self.assertEqual(len(kept), 1)

		# Front Desk opens a new till CS-2 after the Night Auditor's ack -> ack MUST be dropped.
		with_new_till = self._open_tills_check([
			{"session": "CS-1", "user": "cashier@tankhill.test"},
			{"session": "CS-2", "user": "winnie@tankhill.test"},
		])
		self.assertEqual(
			self.night_audit.draft_acknowledgements(self.prop, [with_new_till], draft.acknowledgements),
			[],
		)

		# CS-1 closed and a different till CS-2 opened (same count=1, different session) -> ack MUST be dropped.
		swapped_till = self._open_tills_check([{"session": "CS-2", "user": "winnie@tankhill.test"}])
		self.assertEqual(
			self.night_audit.draft_acknowledgements(self.prop, [swapped_till], draft.acknowledgements),
			[],
		)

		# Truncated open_tills list cannot prove all live tills were reviewed -> fail closed.
		truncated_check = {**initial_check, "truncated": True}
		self.assertEqual(
			self.night_audit.draft_acknowledgements(self.prop, [truncated_check], draft.acknowledgements),
			[],
		)

	# --- N3: Authorized roles not owning till can acknowledge & log -----------

	def test_n3_override_roles_not_owning_till_acknowledge_and_log(self):
		check = self._open_tills_check([{"session": "CS-1", "user": "cashier@tankhill.test"}])
		for role in ("Night Auditor", "Finance", "Accounts Manager", "Hotel Admin"):
			with self.subTest(role=role):
				self.logged_actions.clear()
				actor = f"{role.lower().replace(' ', '.')}@tankhill.test"
				self._as(actor, [role])
				draft = self._make_draft()
				with (
					patch.object(self.night_audit, "_draft", return_value=draft.name),
					patch.object(self.night_audit, "run_checks", return_value=[check]),
				):
					result = self.night_audit.eod_acknowledge(self.prop, "open_tills", "Drawer sealed by duty manager")
				self.assertEqual(result["acknowledgement"]["key"], "open_tills")
				self.assertEqual(result["acknowledgement"]["by"], actor)
				self.assertEqual(json.loads(draft.acknowledgements)[0]["key"], "open_tills")
				self.assertEqual(len(self.logged_actions), 1)
				self.assertEqual(self.logged_actions[0][0][0], "night_audit_acknowledged")

	# --- N4: Agent origin refused with KMR-NA-004 -----------------------------

	def test_n4_agent_origin_refused_with_kmr_na_004_and_no_vendor_leak(self):
		check = self._open_tills_check([{"session": "CS-1", "user": "cashier@tankhill.test"}])
		scenarios = (
			("Kamra Agent service user", "agent@tankhill.test", ["Kamra Agent"], {}),
			("Night Auditor over MCP", "auditor@tankhill.test", ["Night Auditor"], {"kamra_agent_call": "MCP"}),
			("Hotel Admin with agent origin flag", "admin@tankhill.test", ["Hotel Admin"], {"kamra_agent_origin": True}),
		)
		for label, user, roles, flags in scenarios:
			with self.subTest(scenario=label):
				self._as(user, roles)
				draft = self._make_draft()
				self.frappe.flags.clear()
				self.frappe.flags.update(flags)
				try:
					with (
						patch.object(self.night_audit, "_draft", return_value=draft.name),
						patch.object(self.night_audit, "run_checks", return_value=[check]),
					):
						with self.assertRaises(self.frappe.PermissionError) as caught:
							self.night_audit.eod_acknowledge(self.prop, "open_tills", "Automated override")
					msg = str(caught.exception)
					self.assertIn("KMR-NA-004", msg)
					self.assertIn("Nothing was changed.", msg)
					self.assertNotRegex(msg, FORBIDDEN_VENDOR_RE)
					self.assertIsNone(draft.acknowledgements)
				finally:
					self.frappe.flags.clear()

	def test_n4_agent_cannot_acknowledge_inline_via_run_night_audit(self):
		self._as("agent@tankhill.test", ["Kamra Agent"])
		draft = self._make_draft()
		check = self._open_tills_check([{"session": "CS-1", "user": "cashier@tankhill.test"}])
		with (
			self._with_draft_db(draft),
			patch.object(self.night_audit, "run_checks", return_value=[check]),
			patch.object(self.night_audit, "auto_extend_departures", return_value=[]),
			patch.object(self.folio, "audit_clock"),
			patch.object(self.folio, "nowdate", return_value=self.bd),
		):
			with self.assertRaises(self.frappe.PermissionError) as caught:
				self.api.run_night_audit(self.prop, self.bd, acknowledge=["open_tills"], note="Agent inline")
			self.assertIn("KMR-NA-004", str(caught.exception))

	# --- N5: front_desk_may_close_day = 0 -------------------------------------

	def test_n5_front_desk_may_close_day_off_refuses_front_desk_and_allows_close_roles(self):
		self.docs[("Property", self.prop)]["front_desk_may_close_day"] = 0
		self._as("winnie@tankhill.test", ["Front Desk"])

		with (
			patch.object(self.night_audit, "record_run", side_effect=lambda prop, trig, fn: fn()),
			patch.object(self.folio, "run_night_audit", return_value={"audit": "stub"}) as run_stub,
		):
			with self.assertRaises(self.frappe.PermissionError) as caught:
				self.api.run_night_audit(self.prop)
			msg = str(caught.exception)
			self.assertIn("KMR-NA-003", msg)
			self.assertIn("Closing the day needs a Night Auditor on this hotel.", msg)
			run_stub.assert_not_called()

		# Close step in eod_progress is also refused with KMR-NA-003; prep & notes stay allowed.
		draft = self._make_draft()
		with patch.object(self.night_audit, "_draft", return_value=draft.name):
			for kwargs in ({"key": "run", "status": "done"}, {"step": self.night_audit.RUN_STEP}):
				with self.subTest(progress=kwargs), self.assertRaises(self.frappe.PermissionError) as caught:
					self.night_audit.eod_progress(self.prop, **kwargs)
				self.assertIn("KMR-NA-003", str(caught.exception))
			ok = self.night_audit.eod_progress(self.prop, step=4, notes="Desk shift handover")
			self.assertEqual(ok["notes"], "Desk shift handover")

		# View endpoints remain open to Front Desk.
		with (
			patch.object(self.night_audit, "run_checks", return_value=[]),
			patch.object(self.night_audit, "_draft", return_value=draft.name),
			patch.object(self.night_audit, "_cashier_sessions", return_value=[]),
			patch.object(self.night_audit, "check_open_tills", return_value=self._open_tills_check([], severity="warn")),
			patch.object(self.night_audit, "check_open_pos_bills", return_value={"key": "open_pos_bills", "severity": "block", "count": 0, "items": []}),
			patch.object(self.night_audit, "check_departures_due", return_value={"key": "departures_due", "severity": "block", "count": 0, "items": []}),
			patch.object(self.night_audit, "check_gl_control_tieout", return_value={"key": "gl_control_tieout", "severity": "info", "count": 0, "items": []}),
			patch.object(self.night_audit, "next_auto_run", return_value=None),
			patch.object(self.night_audit, "_last_hold", return_value=None),
			patch.object(self.night_audit, "stuck_business_date", return_value=None),
			patch.object(self.night_audit, "_property_currency_meta", return_value=("UGX", "UGX ")),
			patch.object(self.night_audit, "_visible_reports", return_value=[]),
		):
			self.assertEqual(self.night_audit.night_audit_precheck(self.prop)["property"], self.prop)
			session = self.night_audit.eod_session(self.prop)
			self.assertIs(session["can_close"], False)
			self.assertIs(session["can_acknowledge"], False)
			self.assertEqual(session["front_desk_may_close_day"], 0)
			overview_row = self.night_audit.eod_overview()[0]
			self.assertIs(overview_row["can_close"], False)
			self.assertEqual(overview_row["front_desk_may_close_day"], 0)

		# NA_OVERRIDE_ROLES + Kamra Agent remain allowed to close when front_desk_may_close_day = 0.
		for role in ("Night Auditor", "Finance", "Accounts Manager", "Hotel Admin", "Kamra Agent"):
			with self.subTest(close_role=role):
				self._as(f"{role.lower().replace(' ', '.')}@tankhill.test", [role])
				with (
					patch.object(self.night_audit, "record_run", side_effect=lambda prop, trig, fn: fn()),
					patch.object(self.folio, "run_night_audit", return_value={"audit": "closed"}) as run_stub,
				):
					self.assertEqual(self.api.run_night_audit(self.prop), {"audit": "closed"})
					run_stub.assert_called_once()

	# --- N6: front_desk_may_close_day = 1 (or unset) back-compat --------------

	def test_n6_front_desk_may_close_day_on_or_unset_allows_front_desk_close(self):
		self._as("winnie@tankhill.test", ["Front Desk"])
		for value in (1, None):
			with self.subTest(setting=value):
				self.docs[("Property", self.prop)]["front_desk_may_close_day"] = value
				with (
					patch.object(self.night_audit, "record_run", side_effect=lambda prop, trig, fn: fn()),
					patch.object(self.folio, "run_night_audit", return_value={"audit": "closed"}) as run_stub,
				):
					self.assertEqual(self.api.run_night_audit(self.prop), {"audit": "closed"})
					run_stub.assert_called_once()

	# --- Honest UI permission flags on eod_session ----------------------------

	def test_eod_session_marks_per_check_acknowledge_and_own_till_flags(self):
		draft = self._make_draft()
		own_till = self._open_tills_check([{"session": "CS-1", "user": "auditor@tankhill.test"}])
		other_till = self._open_tills_check([{"session": "CS-2", "user": "cashier@tankhill.test"}])
		departures = self._simple_blocker("departures_due", "Departures still in house")

		common_patches = (
			patch.object(self.night_audit, "_draft", return_value=draft.name),
			patch.object(self.night_audit, "_cashier_sessions", return_value=[]),
			patch.object(self.night_audit, "stuck_business_date", return_value=None),
			patch.object(self.night_audit, "_property_currency_meta", return_value=("UGX", "UGX ")),
			patch.object(self.night_audit, "_visible_reports", return_value=[]),
		)

		self._as("auditor@tankhill.test", ["Night Auditor"])
		with (
			common_patches[0], common_patches[1], common_patches[2], common_patches[3], common_patches[4],
			patch.object(self.night_audit, "run_checks", return_value=[own_till, departures]),
		):
			state = self.night_audit.eod_session(self.prop)
		by_key = {c["key"]: c for c in state["checks"]}
		self.assertIs(state["can_acknowledge"], True)
		self.assertIs(state["can_close"], True)
		self.assertIs(by_key["open_tills"]["can_acknowledge"], False)
		self.assertIs(by_key["open_tills"]["owns_open_till"], True)
		self.assertIs(by_key["departures_due"]["can_acknowledge"], True)

		with (
			common_patches[0], common_patches[1], common_patches[2], common_patches[3], common_patches[4],
			patch.object(self.night_audit, "run_checks", return_value=[other_till, departures]),
		):
			state2 = self.night_audit.eod_session(self.prop)
		by_key2 = {c["key"]: c for c in state2["checks"]}
		self.assertIs(by_key2["open_tills"]["can_acknowledge"], True)
		self.assertIs(by_key2["open_tills"]["owns_open_till"], False)

	# --- GL control tie-out remains untouched (#178 / #11862) -----------------

	def test_gl_control_tieout_remains_owned_by_gl_validator(self):
		self._as("winnie@tankhill.test", ["Front Desk"])
		self.can_see_figures = False
		draft = self._make_draft()
		gl_check = {
			"key": "gl_control_tieout",
			"title": "Accounting GL control tie-out",
			"severity": "block",
			"count": 1,
			"unverified": True,
			"category": "1a",
			"fingerprint": "fp-1",
			"action": "Evidence check needed",
			"items": [],
			"summary": {"status": "Unverified", "category": "1a"},
		}
		with (
			patch.object(self.night_audit, "_draft", return_value=draft.name),
			patch.object(self.night_audit, "run_checks", return_value=[gl_check]),
		):
			with self.assertRaises(ValidationError) as caught:
				self.night_audit.eod_acknowledge(
					self.prop, "gl_control_tieout", "Reviewed evidence", expected_evidence="fp-1", business_date=self.bd
				)
			self.assertNotIn("KMR-NA-001", str(caught.exception))
			self.assertIn("unverified", str(caught.exception).lower())
