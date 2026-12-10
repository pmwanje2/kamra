"""K-CHECKIN: Room readiness (BUG-P1-02) and arrival-date (BUG-P1-07) check-in guards.

Covers Blueprint §5.1-§5.3 test matrix C1-C9 plus group check-in, walk-in
supervisor override, Property/settings registration, and 8-locale UI translations.

Runs both siteless (`python3 -m unittest kamra.tests.test_checkin_guards`) and
inside a live Frappe v16 bench (`bench run-tests --module kamra.tests.test_checkin_guards`).
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import json
import re
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
KAMRA_DIR = ROOT / "kamra"
LOCALES_DIR = ROOT / "frontend" / "src" / "i18n" / "locales"
CATALOG_CSV = ROOT / "frontend" / "src" / "i18n" / "catalog.csv"
BACKEND_TRANSLATIONS_DIR = KAMRA_DIR / "translations"

BACKEND_ROOM_STATUS_KEYS = (
	"Dirty",
	"Clean",
	"Inspected",
	"Clean or Inspected",
	"Pickup",
	"Ready",
)

CATALOG_LANG_COLUMNS = (
	"arabic",
	"spanish",
	"portuguese",
	"chinese",
	"french",
	"german",
	"filipino",
	"indonesian",
)

EXPECTED_LOCALE_FILES = (
	"ar.json",
	"de.json",
	"es.json",
	"fil.json",
	"fr.json",
	"id.json",
	"pt.json",
	"zh-CN.json",
)

NEW_UI_KEYS = (
	"Needs supervisor",
	"Dirty room override reason",
	"Supervisor approval to check into a room that isn't ready",
	"Supervisor approval and reason are required for a room that isn't ready.",
	"Room {room} is {status}. Housekeeping must mark it {required}, or a supervisor can approve handing it over now.",
	"Room {room} is {status}. A supervisor PIN and reason will be needed to check in.",
	"This booking arrives on {date}. Move the arrival to today with Amend Stay before checking in.",
	"Move the arrival to today with Amend Stay before checking in.",
	"Complete the supervisor approval and reason for the unready room.",
	"Clean or Inspected",
	"Room readiness at check-in",
	"Warn only",
	"Require ready",
	"Clean",
	"Inspected",
	"Dirty",
	"Pickup",
	"Ready",
)

try:
	import frappe

	from kamra import api, authz, checkin, settings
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


def _placeholders(text: str) -> list[str]:
	return sorted(set(re.findall(r"\{(\w+)\}", text)))


class TestCheckinGuardsContract(unittest.TestCase):
	"""Siteless schema, registry, code-contract, and 8-locale checks."""

	def test_property_doctype_declares_checkin_room_readiness(self):
		prop_json = json.loads(
			(KAMRA_DIR / "kamra" / "doctype" / "property" / "property.json").read_text(encoding="utf-8")
		)
		self.assertIn("checkin_room_readiness", prop_json["field_order"])
		field = next(
			(f for f in prop_json["fields"] if f.get("fieldname") == "checkin_room_readiness"),
			None,
		)
		self.assertIsNotNone(field, "Property DocType missing checkin_room_readiness field")
		self.assertEqual(field["fieldtype"], "Select")
		self.assertEqual(field["options"], "Warn only\nRequire ready")
		self.assertEqual(field["default"], "Warn only")

	def test_settings_registry_exposes_checkin_room_readiness(self):
		source = (KAMRA_DIR / "settings.py").read_text(encoding="utf-8")
		tree = ast.parse(source)
		found = None
		for node in ast.walk(tree):
			if (
				isinstance(node, ast.Call)
				and isinstance(node.func, ast.Name)
				and node.func.id == "S"
				and node.args
				and isinstance(node.args[0], ast.Constant)
				and node.args[0].value == "checkin_room_readiness"
			):
				found = node
				break
		self.assertIsNotNone(found, "kamra/settings.py must register checkin_room_readiness")
		# Must be Select with Warn only / Require ready options and Warn only default
		call_src = ast.unparse(found)
		self.assertIn("'Warn only'", call_src)
		self.assertIn("'Require ready'", call_src)

	def test_checkin_module_defines_readiness_and_arrival_helpers(self):
		tree = ast.parse((KAMRA_DIR / "checkin.py").read_text(encoding="utf-8"))
		defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
		self.assertIn("assert_room_ready", defs)
		self.assertIn("assert_arrival_date_ready", defs)
		fn = defs["assert_room_ready"]
		pos = [a.arg for a in fn.args.args]
		kw = [a.arg for a in fn.args.kwonlyargs]
		self.assertEqual(pos[:2], ["res", "room"])
		for name in ("supervisor_user", "supervisor_pin", "reason"):
			self.assertIn(name, kw)

	def test_authz_scrubs_dirty_room_supervisor_pin(self):
		source = (KAMRA_DIR / "authz.py").read_text(encoding="utf-8")
		self.assertIn('"dirty_room_supervisor_pin"', source)
		self.assertIn('"dirty_room_pin_secret"', source)

	def test_all_eight_frontend_locales_have_checkin_guard_translations(self):
		for filename in EXPECTED_LOCALE_FILES:
			data = json.loads((LOCALES_DIR / filename).read_text(encoding="utf-8"))
			missing = [k for k in NEW_UI_KEYS if k not in data or not isinstance(data[k], str) or not data[k].strip()]
			self.assertEqual(missing, [], f"{filename} missing/blank keys: {missing}")
			for key in NEW_UI_KEYS:
				if key in data and isinstance(data[key], str):
					with self.subTest(locale=filename, key=key):
						self.assertEqual(
							_placeholders(data[key]),
							_placeholders(key),
							f"{filename} placeholder mismatch for {key!r}",
						)

	def test_backend_translations_cover_room_status_words(self):
		csv_files = sorted(BACKEND_TRANSLATIONS_DIR.glob("*.csv"))
		self.assertEqual(len(csv_files), 8)
		for path in csv_files:
			with path.open("r", encoding="utf-8", newline="") as handle:
				rows = list(csv.reader(handle))
			bad = [(idx + 1, len(row)) for idx, row in enumerate(rows) if len(row) != 2]
			self.assertEqual(bad, [], f"{path.name} has non-2-column rows: {bad}")
			mapping = {row[0]: row[1] for row in rows}
			missing = [k for k in BACKEND_ROOM_STATUS_KEYS if not (mapping.get(k) or "").strip()]
			self.assertEqual(missing, [], f"{path.name} missing room status keys: {missing}")

	def test_frontend_i18n_catalog_preserves_checkin_guard_strings(self):
		with CATALOG_CSV.open("r", encoding="utf-8-sig", newline="") as handle:
			rows = {row["key"]: row for row in csv.DictReader(handle)}
		missing_keys = [key for key in NEW_UI_KEYS if key not in rows]
		self.assertEqual(missing_keys, [], f"catalog.csv missing keys: {missing_keys}")
		for key in NEW_UI_KEYS:
			row = rows[key]
			for col in CATALOG_LANG_COLUMNS:
				val = (row.get(col) or "").strip()
				with self.subTest(key=key, column=col):
					self.assertTrue(val, f"catalog.csv missing {col} translation for {key!r}")
					self.assertEqual(
						_placeholders(val),
						_placeholders(key),
						f"catalog.csv {col} placeholder mismatch for {key!r}",
					)


if not _HAS_FRAPPE:
	from kamra.tests.rate_matrix_harness import Doc, PermissionDenied, RateMatrixHarness, ValidationError

	class TestCheckinGuardsOffline(RateMatrixHarness):
		"""Siteless behavioral tests exercising real kamra.checkin, kamra.api,
		kamra.settings, kamra.approval_policy, and kamra.business_date (C1-C9 + group)."""

		modules = (
			"kamra.settings",
			"kamra.approval_policy",
			"kamra.authz",
			"kamra.kamra.doctype.reservation.reservation",
			"kamra.checkin",
			"kamra.api",
		)

		def extra_modules(self):
			traces = ModuleType("kamra.traces")
			traces.assert_no_blocking_alerts = lambda *a, **kw: None
			traces.check_point_alerts = lambda *a, **kw: []

			pricing = ModuleType("kamra.pricing")
			pricing.relock_contract_fx_at_check_in = lambda doc: False
			pricing.property_currency = lambda prop: "UGX"
			pricing.negotiated_rate_plan = lambda prop, company: None
			pricing.travel_agent_rate_plan = lambda prop, agent: None

			savings = ModuleType("kamra.savings")
			self.action_logs = []

			def _log_action(*args, **kwargs):
				self.action_logs.append((args, kwargs))
				return f"LOG-{len(self.action_logs)}"

			savings.log_action = _log_action

			credit = ModuleType("kamra.credit")
			self.agent_origin = False
			credit._is_agent = lambda: self.agent_origin

			no_show = ModuleType("kamra.no_show")
			self.local_clock = dt.datetime(2026, 12, 10, 14, 30)
			no_show.property_now = lambda prop: self.local_clock
			no_show._as_time = lambda v: None

			guest_docs = ModuleType("kamra.guest_documents")
			guest_docs.id_status = lambda *a, **kw: "none"
			guest_docs.used_stays_count = lambda *a, **kw: 0

			self.lock_calls = []

			turnover = ModuleType("kamra.turnover")
			turnover.get_turnover_profile = self._get_turnover_profile

			sop = ModuleType("kamra.sop")
			sop.CHECKIN_ALWAYS_REQUIRED = frozenset({"assign_room"})
			sop.evaluate_checkin_step = lambda step, ctx: {
				**step,
				"relevant": 1,
				"state": "done"
				if (ctx.get("room") or {}).get("room")
				or (ctx.get("room") or {}).get("room_number")
				or (ctx.get("room") or {}).get("entire_place")
				else "todo",
				"tip": "",
			}

			ledger = ModuleType("kamra.ledger")
			ledger._currency_places = lambda prop: 0
			ledger._round_currency = lambda v, p=0: round(float(v), p)
			ledger.home_currency = lambda prop: "UGX"
			ledger.minor_unit = lambda currency: 1
			ledger.save_folio = lambda doc: doc
			ledger.ensure_default_reason_codes = lambda: None

			folio = ModuleType("kamra.folio")
			folio._nightly_room_rate = lambda res, day: 100000

			deposit = ModuleType("kamra.deposit")
			deposit.deposit_satisfied = lambda res: True
			deposit.deposit_state = lambda res: {"required": 0, "status": "None", "held": 0, "due": 0}

			door_lock = ModuleType("kamra.door_lock")
			door_lock.get_adapter = lambda prop: SimpleNamespace(key="manual", label="Manual")

			cashier = ModuleType("kamra.cashier")
			cashier.till_state = lambda prop: {"open": True}
			cashier.require_open_session = lambda prop: None

			pub = ModuleType("kamra.public_api")
			pub.precheckin_registration = lambda res: {}

			crs = ModuleType("kamra.crs")
			crs.assert_property_access = lambda prop: None

			channel_mgr = ModuleType("kamra.channel_manager")
			channel_mgr.channel_commission_pcts = lambda: {}
			channel_mgr.OTA_CHANNELS = []

			rates = ModuleType("kamra.rates")
			rates.all_active_plans_use_tariffs = lambda prop, plans: False
			rates.booking_default_plan = lambda prop, plans, allow_sole=False: None
			rates.picker_currency = lambda plan: "UGX"

			rpe = ModuleType("kamra.rate_plan_eligibility")
			rpe.plan_sells_stay = lambda plan, length: True

			fixed_rate = ModuleType("kamra.fixed_rate")
			fixed_rate.booking_options_for_rates = lambda prop: {}

			siu_avail = ModuleType("kamra.siu.availability")
			siu_avail.has_active_sius = lambda prop, rt, **kw: False
			siu_pkg = ModuleType("kamra.siu")
			siu_pkg.availability = siu_avail

			alloc = ModuleType("kamra.allocation")
			alloc.suggest_allocation = lambda prop, day: {"proposals": []}
			alloc.apply_allocation = lambda prop, pairs: None

			return {
				"kamra.traces": traces,
				"kamra.pricing": pricing,
				"kamra.savings": savings,
				"kamra.credit": credit,
				"kamra.no_show": no_show,
				"kamra.guest_documents": guest_docs,
				"kamra.turnover": turnover,
				"kamra.sop": sop,
				"kamra.ledger": ledger,
				"kamra.folio": folio,
				"kamra.deposit": deposit,
				"kamra.door_lock": door_lock,
				"kamra.cashier": cashier,
				"kamra.public_api": pub,
				"kamra.crs": crs,
				"kamra.channel_manager": channel_mgr,
				"kamra.rates": rates,
				"kamra.rate_plan_eligibility": rpe,
				"kamra.fixed_rate": fixed_rate,
				"kamra.siu": siu_pkg,
				"kamra.siu.availability": siu_avail,
				"kamra.allocation": alloc,
			}

		def _get_turnover_profile(self, prop: str):
			for row in self.records.get("Turnover Profile", []):
				if row.get("property") == prop and row.get("is_default"):
					return dict(row)
			for row in self.records.get("Turnover Profile", []):
				if row.get("property") == prop:
					return dict(row)
			return None

		def setUp(self):
			super().setUp()
			self.roles = ["Front Desk"]
			self.authz.restricted_properties = lambda user=None: None
			self.frappe.session.user = "desk@hotel.test"
			self.business_date_str = "2026-12-10"
			self.created_bookings = []
			self.verify_calls = []

			# Wire real Reservation module's lock & villa helpers for siteless tests
			self.reservation.lock_property_for_inventory = lambda prop: self.lock_calls.append(prop)
			self.reservation.entire_place_rooms = lambda *a, **kw: []
			self.reservation.uses_member_rooms = lambda *a, **kw: False
			self.reservation.villa_lockout_conflict = lambda *a, **kw: False

			# Enhance in-memory DB stub with dict-filter get_value, set_value, savepoint, cache
			self._cache = {}
			self.frappe.cache = lambda: SimpleNamespace(
				hget=lambda k, f: self._cache.get((k, f)),
				hset=lambda k, f, v: self._cache.__setitem__((k, f), v),
				hdel=lambda k, f: self._cache.pop((k, f), None),
				delete_key=lambda k: self._cache.clear(),
			)
			self.frappe.local.message_log = []
			self.frappe.clear_messages = lambda: self.frappe.local.message_log.clear()
			self.frappe.db.savepoint = lambda name: None
			self.frappe.db.rollback = lambda save_point=None: None
			self.frappe.db.has_column = lambda dt_name, col: False
			self.frappe.db.set_value = self._set_value
			self.frappe.db.get_value = self._get_value_ext
			self.frappe.db.exists = self._exists_ext
			self.frappe.get_all = self._get_all_ext

			# Localization helpers needed by booking_options / walk_in / checkin_flow
			loc_mod = __import__("sys").modules["kamra.localization"]
			loc_mod.assert_payment_mode = lambda *a, **kw: None
			loc_mod.validate_id_type = lambda *a, **kw: None
			loc_mod.resolve_country = lambda prop, d: "Uganda"
			loc_mod.front_desk_vocabulary = lambda pack, prop: {"id_types": ["Passport"]}
			loc_mod.pack_for = lambda prop: SimpleNamespace(
				calculate_room_tax=lambda *a: 0,
				locale=lambda p: {"currency": "UGX", "currency_symbol": "UGX"},
			)

			# Seed property, room type, rooms, and supervisor
			self.prop = self.add(
				"Property",
				"Grand Hotel",
				currency="UGX",
				business_date=self.business_date_str,
				checkin_time="14:00:00",
				checkout_time="11:00:00",
				checkin_room_readiness="Warn only",
				early_checkin_fee_type="Disabled",
				early_checkin_fee_value=0,
				early_checkin_waiver_approval=0,
			)
			self.rt = self.add("Room Type", "STD", property="Grand Hotel", room_type_name="Standard", base_price=200000)
			self.records["Room Type"] = [self.rt]
			guest = self.add("Guest", "GUEST-1", full_name="Amina Kato", phone="+256700000001")
			guest.as_dict = lambda: dict(guest)
			self.room_clean = self.add(
				"Room", "Grand Hotel-101", property="Grand Hotel", room_type="STD",
				room_number="101", housekeeping_status="Clean", occupancy_status="Vacant",
			)
			self.room_dirty = self.add(
				"Room", "Grand Hotel-102", property="Grand Hotel", room_type="STD",
				room_number="102", housekeeping_status="Dirty", occupancy_status="Vacant",
			)
			self.room_inspected = self.add(
				"Room", "Grand Hotel-103", property="Grand Hotel", room_type="STD",
				room_number="103", housekeeping_status="Inspected", occupancy_status="Vacant",
			)
			self.room_ready = self.add(
				"Room", "Grand Hotel-104", property="Grand Hotel", room_type="STD",
				room_number="104", housekeeping_status="Ready", occupancy_status="Vacant",
			)
			self.room_pickup = self.add(
				"Room", "Grand Hotel-105", property="Grand Hotel", room_type="STD",
				room_number="105", housekeeping_status="Pickup", occupancy_status="Vacant",
			)
			self.records["Room"] = [
				self.room_clean, self.room_dirty, self.room_inspected, self.room_ready, self.room_pickup,
			]
			self.records["Turnover Profile"] = []
			self.records["Property Setting"] = []
			self.records["Reservation"] = []
			self.records["Sellable Unit Room"] = []

			# Wire lightweight checkin helpers so checkin_flow / check_in run cleanly
			self.checkin.checkin_steps = lambda prop: [{"step_key": "assign_room", "title": "Room", "is_blocking": 1, "sequence": 10}]
			self.checkin.after_check_in = lambda doc: None
			self.checkin._billing = lambda res: {
				"payer": "Guest", "source": "Direct", "channel": None, "ota_ref": None,
				"pay_at_hotel": 1, "company": None, "company_name": None, "billing_rules": [],
				"group_booking": None, "group_name": None, "stay_total": 200000,
				"advance_paid": 0, "credit": 0, "projection_unavailable": 0, "balance_due": 200000,
				"options": ["Guest"],
			}
			self.checkin._ids = lambda res, guest: {"ok": True, "missing": [], "online": False, "occupants": []}
			self.checkin._deposit = lambda res: {
				"applies": False, "satisfied": True,
				"security": {"required": 0, "status": "None", "held": 0, "due": 0},
				"advance": {"can_take": False, "due": 0},
				"security_due": 0.0, "advance_due": 0.0,
			}
			self.checkin._records = lambda res: {}
			self.checkin.request_presets = lambda: {}

			# Fake verify_supervisor checking valid PIN ("4821") and self-approval
			def _verify_supervisor(prop, sup, pin, **kwargs):
				raw = pin.reveal() if hasattr(pin, "reveal") else pin
				self.verify_calls.append({"property": prop, "supervisor": sup, "pin": raw, **kwargs})
				if not sup:
					self.frappe.throw("SUPERVISOR_REQUIRED: pick the supervisor who approves this.", PermissionDenied)
				if sup == self.frappe.session.user:
					self.frappe.throw("SUPERVISOR_SELF_APPROVAL: cannot self-approve", PermissionDenied)
				if not raw:
					self.frappe.throw("SUPERVISOR_PIN_REQUIRED: enter supervisor PIN.")
				if raw != "4821":
					self.frappe.throw("Wrong cashier PIN.")
				return sup

			self.authz.verify_supervisor = _verify_supervisor
			self.authz.supervisors_for = lambda prop, exclude=None: [
				{"user": "gm@hotel.test", "full_name": "Duty Manager"}
			]

		def _set_value(self, doctype, name, fieldname, value=None, **kwargs):
			doc = self.docs.get((doctype, name))
			if doc is not None:
				if isinstance(fieldname, dict):
					doc.update(fieldname)
				else:
					doc[fieldname] = value

		def _get_value_ext(self, doctype, name, fieldname="name", as_dict=False, **kwargs):
			if isinstance(name, dict):
				rows = self.records.get(doctype, [])
				doc = next((r for r in rows if self.matches(r, name)), None)
			else:
				doc = self.docs.get((doctype, name))
			if doc is None:
				return None
			if isinstance(fieldname, (list, tuple)):
				values = Doc({field: doc.get(field) for field in fieldname})
				return values if as_dict else tuple(values.values())
			return doc.get(fieldname)

		def _exists_ext(self, doctype, name=None):
			if doctype == "DocType":
				return name in ("Turnover Profile", "Currency Exchange", "Accounts Settings") or name in self.records
			if isinstance(name, dict):
				return any(self.matches(r, name) for r in self.records.get(doctype, []))
			return (doctype, name) in self.docs

		def _get_all_ext(self, doctype, filters=None, fields=None, pluck=None, **kwargs):
			rows = self.records.get(doctype, [])
			matched = []
			for row in rows:
				ok = True
				for key, wanted in (filters or {}).items():
					val = row.get(key)
					if isinstance(wanted, (list, tuple)) and wanted:
						op, target = wanted[0], wanted[1]
						if op == "<=":
							if str(val) > str(target):
								ok = False
						elif op == "in":
							if val not in target:
								ok = False
						elif op == "between":
							if not (str(target[0]) <= str(val) <= str(target[1])):
								ok = False
						elif val != wanted:
							ok = False
					elif val != wanted:
						ok = False
				if ok:
					matched.append(Doc(row))
			return [r.get(pluck) for r in matched] if pluck else matched

		def _set_requires_inspection(self, enabled: int):
			tp = self.add(
				"Turnover Profile",
				"TP-DEFAULT",
				property="Grand Hotel",
				is_default=1,
				requires_inspection=enabled,
			)
			self.records["Turnover Profile"] = [tp]
			self.settings.clear_cache("Grand Hotel")

		def _make_stay(self, name="RES-001", *, room="Grand Hotel-102", check_in_date="2026-12-10",
		               check_out_date="2026-12-12", status="Confirmed", agreed_rate=200000,
		               group_booking=None, sellable_unit=None):
			saved_snapshots = []
			stay = self.add(
				"Reservation",
				name,
				property="Grand Hotel",
				room_type="STD",
				room=room,
				guest="GUEST-1",
				guest_name="Amina Kato",
				check_in_date=check_in_date,
				check_out_date=check_out_date,
				nights=2,
				adults=2,
				children=0,
				status=status,
				agreed_rate=agreed_rate,
				group_booking=group_booking,
				source="Direct",
				sellable_unit=sellable_unit,
				occupied_members=[],
			)
			stay._composite_members = lambda for_update=False: []
			stay._physical_rooms = lambda: self.reservation.Reservation._physical_rooms(stay)

			def _save():
				saved_snapshots.append(Doc(status=stay.status, room=stay.room, agreed_rate=stay.agreed_rate))

			stay.save = _save
			stay._saved = saved_snapshots
			self.records["Reservation"].append(stay)
			return stay

		def test_c1_require_ready_dirty_room_refuses_with_kmr_chk_001(self):
			self.prop.checkin_room_readiness = "Require ready"
			stay = self._make_stay("RES-C1", room=self.room_dirty.name)
			with self.assertRaises(ValidationError) as ctx:
				self.api.check_in(stay.name)
			msg = str(ctx.exception)
			self.assertIn("KMR-CHK-001", msg)
			self.assertIn("102", msg)
			self.assertIn("Dirty", msg)
			self.assertIn("Nothing was changed", msg)
			self.assertEqual(stay.status, "Confirmed")
			self.assertEqual(stay._saved, [])

			# Pickup is also not ready
			stay_pickup = self._make_stay("RES-C1B", room=self.room_pickup.name)
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-001"):
				self.api.check_in(stay_pickup.name)
			self.assertEqual(stay_pickup.status, "Confirmed")

		def test_c2_require_ready_with_inspection_refuses_clean_room_allows_inspected(self):
			self.prop.checkin_room_readiness = "Require ready"
			self._set_requires_inspection(1)
			stay_clean = self._make_stay("RES-C2-CLEAN", room=self.room_clean.name)
			with self.assertRaises(ValidationError) as ctx:
				self.api.check_in(stay_clean.name)
			msg = str(ctx.exception)
			self.assertIn("KMR-CHK-001", msg)
			self.assertIn("101", msg)
			self.assertIn("Clean", msg)
			self.assertIn("Inspected", msg)
			self.assertEqual(stay_clean.status, "Confirmed")

			# Inspected and Ready rooms succeed
			stay_insp = self._make_stay("RES-C2-INSP", room=self.room_inspected.name)
			out = self.api.check_in(stay_insp.name)
			self.assertTrue(out["ok"])
			self.assertEqual(stay_insp.status, "Checked In")

			stay_ready = self._make_stay("RES-C2-READY", room=self.room_ready.name)
			out_ready = self.api.check_in(stay_ready.name)
			self.assertTrue(out_ready["ok"])
			self.assertEqual(stay_ready.status, "Checked In")

		def test_c3_dirty_room_supervisor_override_with_pin_and_reason(self):
			self.prop.checkin_room_readiness = "Require ready"
			stay = self._make_stay("RES-C3", room=self.room_dirty.name)

			# Blank reason with valid supervisor PIN is still refused
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-001"):
				self.api.check_in(
					stay.name,
					dirty_room_supervisor_user="gm@hotel.test",
					dirty_room_supervisor_pin="4821",
					dirty_room_reason="   ",
				)
			self.assertEqual(stay.status, "Confirmed")

			# Wrong PIN is refused
			with self.assertRaisesRegex(ValidationError, "Wrong cashier PIN"):
				self.api.check_in(
					stay.name,
					dirty_room_supervisor_user="gm@hotel.test",
					dirty_room_supervisor_pin="0000",
					dirty_room_reason="VIP guest insisted",
				)
			self.assertEqual(stay.status, "Confirmed")

			# Valid supervisor PIN + non-empty reason succeeds and logs override
			self.verify_calls.clear()
			self.action_logs.clear()
			out = self.api.check_in(
				stay.name,
				dirty_room_supervisor_user="gm@hotel.test",
				dirty_room_supervisor_pin="4821",
				dirty_room_reason="VIP guest arrived early and approved",
			)
			self.assertTrue(out["ok"])
			self.assertEqual(stay.status, "Checked In")
			self.assertEqual(len(self.verify_calls), 1)
			self.assertEqual(self.verify_calls[0]["action"], "dirty_room_checkin")
			self.assertEqual(self.verify_calls[0]["supervisor"], "gm@hotel.test")
			override_logs = [
				(args, kw) for args, kw in self.action_logs
				if (args and args[0] == "dirty_room_checkin_override") or kw.get("action_type") == "dirty_room_checkin_override"
			]
			self.assertEqual(len(override_logs), 1, self.action_logs)
			_, kw = override_logs[0]
			self.assertEqual(kw.get("approver"), "gm@hotel.test")
			self.assertIn("VIP guest arrived early and approved", kw.get("rationale", ""))

		def test_c4_dirty_room_agent_origin_refused_with_kmr_chk_003(self):
			self.prop.checkin_room_readiness = "Require ready"
			self.agent_origin = True
			stay = self._make_stay("RES-C4", room=self.room_dirty.name)
			with self.assertRaises(PermissionDenied) as ctx:
				self.api.check_in(stay.name)
			msg = str(ctx.exception)
			self.assertIn("KMR-CHK-003", msg)
			self.assertIn("Handing over a room that isn't ready needs a supervisor at the hotel screen.", msg)
			self.assertEqual(stay.status, "Confirmed")
			self.assertEqual(self.verify_calls, [])

			# Even with supervisor credentials supplied, agent origin is still refused with KMR-CHK-003
			with self.assertRaises(PermissionDenied) as ctx2:
				self.api.check_in(
					stay.name,
					dirty_room_supervisor_user="gm@hotel.test",
					dirty_room_supervisor_pin="4821",
					dirty_room_reason="Agent attempting override",
				)
			self.assertIn("KMR-CHK-003", str(ctx2.exception))
			self.assertEqual(self.verify_calls, [])

		def test_c5_warn_only_preserves_existing_dirty_checkin(self):
			self.prop.checkin_room_readiness = "Warn only"
			stay = self._make_stay("RES-C5", room=self.room_dirty.name)
			out = self.api.check_in(stay.name)
			self.assertTrue(out["ok"])
			self.assertEqual(stay.status, "Checked In")

		def test_c6_walk_in_dirty_room_under_require_ready_creates_no_reservation(self):
			self.prop.checkin_room_readiness = "Require ready"
			self.local_clock = dt.datetime(2026, 12, 10, 15, 0)
			booked_calls = []

			def _fake_create_booking(**kwargs):
				booked_calls.append(kwargs)
				stay = self._make_stay(
					f"RES-WI-{len(booked_calls)}",
					room=kwargs["room"],
					check_in_date=kwargs["check_in_date"],
					check_out_date=kwargs["check_out_date"],
				)
				return {"reservation": stay.name, "room": kwargs["room"], "guest": "GUEST-WI"}

			self.checkin.record_step = lambda *a, **kw: None
			with patch.object(self.api, "_create_booking", side_effect=_fake_create_booking):
				self.lock_calls.clear()
				with self.assertRaises(ValidationError) as ctx:
					self.api.walk_in(
						"Grand Hotel", "STD", self.room_dirty.name, "2026-12-11", "Walk-In Guest",
					)
				self.assertIn("KMR-CHK-001", str(ctx.exception))
				self.assertEqual(booked_calls, [], "No reservation may be created for unready walk-in room")
				self.assertIn("Grand Hotel", self.lock_calls)

				# With supervisor override + reason, walk-in creates reservation, verifies ONCE, and logs override
				self.verify_calls.clear()
				self.action_logs.clear()
				out = self.api.walk_in(
					"Grand Hotel", "STD", self.room_dirty.name, "2026-12-11", "Walk-In VIP",
					dirty_room_reason="Supervisor cleared dirty walk-in",
					dirty_room_supervisor_user="gm@hotel.test",
					dirty_room_supervisor_pin="4821",
				)
				self.assertEqual(len(booked_calls), 1)
				self.assertEqual(len(self.verify_calls), 1)
				self.assertEqual(self.docs["Reservation", out["reservation"]].status, "Checked In")
				override_logs = [
					(args, kw) for args, kw in self.action_logs
					if (args and args[0] == "dirty_room_checkin_override") or kw.get("action_type") == "dirty_room_checkin_override"
				]
				self.assertEqual(len(override_logs), 1)

				# Daytime walk-in when EOD is still open on yesterday (clean room) is NOT blocked by KMR-CHK-002
				self.local_clock = dt.datetime(2026, 12, 11, 15, 0)
				out_daytime = self.api.walk_in(
					"Grand Hotel", "STD", self.room_clean.name, "2026-12-12", "Daytime Walk-In",
				)
				self.assertEqual(self.docs["Reservation", out_daytime["reservation"]].status, "Checked In")

		def test_c7_future_arrival_date_refused_with_kmr_chk_002(self):
			stay = self._make_stay("RES-C7", room=self.room_clean.name, check_in_date="2026-12-21", check_out_date="2026-12-23")
			with self.assertRaises(ValidationError) as ctx:
				self.api.check_in(stay.name)
			msg = str(ctx.exception)
			self.assertIn("KMR-CHK-002", msg)
			self.assertIn("2026-12-21", msg)
			self.assertIn("Amend Stay", msg)
			self.assertIn("Nothing was changed", msg)
			self.assertEqual(stay.status, "Confirmed")

			# OD-10: no early window — even business_date + 1 is refused
			stay_tomorrow = self._make_stay("RES-C7B", room=self.room_clean.name, check_in_date="2026-12-11", check_out_date="2026-12-12")
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-002"):
				self.api.check_in(stay_tomorrow.name)
			self.assertEqual(stay_tomorrow.status, "Confirmed")

		def test_c8_arrival_equals_business_date_after_midnight_before_eod_allowed(self):
			# Wall-clock is 01:30 on 2026-12-11, but EOD has not run -> business_date is still 2026-12-10
			self.local_clock = dt.datetime(2026, 12, 11, 1, 30)
			self.prop.business_date = "2026-12-10"
			self.utils.nowdate = lambda: "2026-12-11"

			stay_bd = self._make_stay("RES-C8-BD", room=self.room_clean.name, check_in_date="2026-12-10", check_out_date="2026-12-11")
			out = self.api.check_in(stay_bd.name)
			self.assertTrue(out["ok"])
			self.assertEqual(stay_bd.status, "Checked In")

			# Calendar today (2026-12-11) is still FUTURE relative to open business date (2026-12-10)
			stay_cal = self._make_stay("RES-C8-CAL", room=self.room_inspected.name, check_in_date="2026-12-11", check_out_date="2026-12-12")
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-002"):
				self.api.check_in(stay_cal.name)
			self.assertEqual(stay_cal.status, "Confirmed")

		def test_c9_amend_arrival_to_today_then_check_in_allowed(self):
			stay = self._make_stay(
				"RES-C9",
				room=self.room_clean.name,
				check_in_date="2026-12-21",
				check_out_date="2026-12-23",
				agreed_rate=200000,
			)
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-002"):
				self.api.check_in(stay.name)
			# Amend stay arrival to business date with re-checked price
			stay.check_in_date = "2026-12-10"
			stay.agreed_rate = 250000
			out = self.api.check_in(stay.name)
			self.assertTrue(out["ok"])
			self.assertEqual(stay.status, "Checked In")
			self.assertEqual(stay.agreed_rate, 250000)

		def test_group_check_in_enforces_room_readiness_and_arrival_guards(self):
			self.prop.checkin_room_readiness = "Require ready"
			gb = self.add("Group Booking", "GRP-1", property="Grand Hotel")
			clean_stay = self._make_stay("RES-G1", room=self.room_clean.name, check_in_date="2026-12-10", group_booking=gb.name)
			dirty_stay = self._make_stay("RES-G2", room=self.room_dirty.name, check_in_date="2026-12-10", group_booking=gb.name)
			future_stay = self._make_stay("RES-G3", room=self.room_inspected.name, check_in_date="2026-12-15", group_booking=gb.name)

			out = self.api.group_check_in(gb.name)
			self.assertEqual([x["reservation"] for x in out["checked_in"]], [clean_stay.name])
			self.assertEqual(len(out["skipped"]), 1)
			self.assertEqual(out["skipped"][0]["reservation"], dirty_stay.name)
			self.assertIn("KMR-CHK-001", out["skipped"][0]["reason"])
			self.assertEqual(clean_stay.status, "Checked In")
			self.assertEqual(dirty_stay.status, "Confirmed")
			self.assertEqual(future_stay.status, "Confirmed")

			# Explicit future reservation passed to group_check_in cannot bypass KMR-CHK-002
			out_future = self.api.group_check_in(gb.name, reservations=[future_stay.name])
			self.assertEqual(out_future["checked_in"], [])
			self.assertEqual(future_stay.status, "Confirmed")

		def test_booking_options_and_checkin_flow_expose_readiness_policy(self):
			self.prop.checkin_room_readiness = "Require ready"
			self._set_requires_inspection(1)
			self.records["Rate Plan"] = []
			self.records["Meal Plan"] = []
			self.records["Corporate Account"] = []
			self.records["Travel Agent"] = []
			self.records["Experience"] = []
			self.records["Reason Code"] = []
			self.records["Reservation"] = []

			opts = self.api.booking_options("Grand Hotel")
			self.assertEqual(opts["property"]["checkin_room_readiness"], "Require ready")
			self.assertEqual(opts["property"]["requires_inspection"], 1)
			self.assertEqual(opts["checkin_room_readiness"], "Require ready")
			self.assertTrue(opts["requires_inspection"])
			self.assertEqual(opts["room_readiness_supervisors"], [{"user": "gm@hotel.test", "full_name": "Duty Manager"}])

			stay = self._make_stay("RES-FLOW", room=self.room_clean.name)
			guest = self.add("Guest", "GUEST-1", full_name="Amina Kato", phone="+256700000001")
			guest.as_dict = lambda: dict(guest)
			flow = self.checkin.checkin_flow(stay.name)
			self.assertEqual(flow["business_date"], "2026-12-10")
			self.assertEqual(flow["room_readiness"]["policy"], "Require ready")
			self.assertTrue(flow["room_readiness"]["requires_inspection"])
			self.assertTrue(flow["room_readiness"]["needs_supervisor"])
			self.assertEqual(flow["room_readiness"]["required_label"], "Inspected")
			self.assertEqual(flow["room_readiness"]["supervisors"], [{"user": "gm@hotel.test", "full_name": "Duty Manager"}])

		def test_p1_2_frontdesk_eval_desk_stay_aligns_and_restores_business_date(self):
			eval_stub = ModuleType("kamra.scripts.eval_harness")
			eval_stub.P = "Grand Hotel"
			scripts_pkg = ModuleType("kamra.scripts")
			scripts_pkg.__path__ = [str(KAMRA_DIR / "scripts")]
			scripts_pkg.eval_harness = eval_stub
			with patch.dict(sys.modules, {"kamra.scripts": scripts_pkg, "kamra.scripts.eval_harness": eval_stub}):
				fd_eval = self.load("kamra.scripts.frontdesk_eval")

			fd_eval.RT = "STD"
			checked_out = []
			orig_bd = self.prop.business_date

			def _fake_book(guest_name, phone, ci, co, **kw):
				stay = self._make_stay("RES-FD4", room=self.room_clean.name, check_in_date=ci, check_out_date=co)
				return {"reservation": stay.name}

			with (
				patch.object(fd_eval, "_book", side_effect=_fake_book),
				patch.object(self.api, "check_out", side_effect=lambda name: checked_out.append(name)),
				patch.object(self.frappe, "set_user", lambda user: None),
			):
				with fd_eval._desk_stay("FD Minibar", "+91 71000 00004", "2032-02-01", "2032-02-02") as res_name:
					self.assertEqual(self.docs["Reservation", res_name].status, "Checked In")
					# Property.business_date must already be restored before the journey body runs
					self.assertEqual(self.prop.business_date, orig_bd)
			self.assertEqual(checked_out, ["RES-FD4"])
			self.assertEqual(self.prop.business_date, orig_bd)

		def test_p1_3_direct_save_validate_check_in_path_enforces_guards_and_exemptions(self):
			self.prop.checkin_room_readiness = "Require ready"
			validate_path = self.reservation.Reservation.validate_check_in_path

			# Direct Confirmed -> Checked In on a Dirty room as Front Desk -> KMR-CHK-001 (no override)
			stay_dirty = self._make_stay("RES-DIRECT-DIRTY", room=self.room_dirty.name, status="Checked In")
			stay_dirty._doc_before_save = Doc(status="Confirmed")
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-001"):
				validate_path(stay_dirty)

			# Direct Confirmed -> Checked In on a Dirty room as Kamra Agent -> KMR-CHK-003
			self.agent_origin = True
			try:
				with self.assertRaisesRegex(PermissionDenied, "KMR-CHK-003"):
					validate_path(stay_dirty)
			finally:
				self.agent_origin = False

			# Direct Confirmed -> Checked In on a future arrival -> KMR-CHK-002
			stay_future = self._make_stay(
				"RES-DIRECT-FUTURE", room=self.room_clean.name, check_in_date="2026-12-21",
				check_out_date="2026-12-23", status="Checked In",
			)
			stay_future._doc_before_save = Doc(status="Confirmed")
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-002"):
				validate_path(stay_future)

			# Genuine exemptions must still succeed:
			# 1. Same-day checkout reinstatement (previous.status == "Checked Out")
			stay_reinstate = self._make_stay("RES-DIRECT-REINSTATE", room=self.room_dirty.name, status="Checked In")
			stay_reinstate._doc_before_save = Doc(status="Checked Out")
			validate_path(stay_reinstate)

			# 2. Go-live / migration carried-forward import
			stay_golive = self._make_stay("RES-DIRECT-GOLIVE", room=self.room_dirty.name, status="Checked In")
			stay_golive._doc_before_save = Doc(status="Confirmed")
			stay_golive.flags.carried_forward = True
			validate_path(stay_golive)

			# 3. Historical / seeder allow_past_check_in and ignore_validate flags
			for flag_name in ("allow_past_check_in", "ignore_validate"):
				stay_flag = self._make_stay(
					f"RES-DIRECT-{flag_name}", room=self.room_dirty.name,
					check_in_date="2026-12-21", check_out_date="2026-12-23", status="Checked In",
				)
				stay_flag._doc_before_save = Doc(status="Confirmed")
				stay_flag.flags[flag_name] = True
				validate_path(stay_flag)

			# 4. Already Checked In save (e.g. note edit)
			stay_inhouse = self._make_stay(
				"RES-DIRECT-INHOUSE", room=self.room_dirty.name,
				check_in_date="2026-12-21", check_out_date="2026-12-23", status="Checked In",
			)
			stay_inhouse._doc_before_save = Doc(status="Checked In")
			validate_path(stay_inhouse)

		def test_p2_1_composite_connecting_room_checks_every_physical_member(self):
			self.prop.checkin_room_readiness = "Require ready"
			self.records["Sellable Unit Room"] = [
				Doc(parent="SU-CONNECT-1", room=self.room_clean.name),
				Doc(parent="SU-CONNECT-1", room=self.room_dirty.name),
				Doc(parent="SU-CONNECT-2", room=self.room_dirty.name),
				Doc(parent="SU-CONNECT-2", room=self.room_pickup.name),
			]

			# Primary room is Clean (101), but connecting member 102 is Dirty
			stay = self._make_stay(
				"RES-COMP-1", room=self.room_clean.name, sellable_unit="SU-CONNECT-1",
			)
			with self.assertRaises(ValidationError) as ctx:
				self.api.check_in(stay.name)
			msg = str(ctx.exception)
			self.assertIn("KMR-CHK-001", msg)
			self.assertIn("102", msg)
			self.assertEqual(stay.status, "Confirmed")

			# Agent origin on composite room with Dirty member -> KMR-CHK-003
			self.agent_origin = True
			try:
				with self.assertRaisesRegex(PermissionDenied, "KMR-CHK-003"):
					self.api.check_in(stay.name)
			finally:
				self.agent_origin = False

			# Direct save on composite room with Dirty member -> KMR-CHK-001 naming 102
			stay_direct = self._make_stay(
				"RES-COMP-DIRECT", room=self.room_clean.name, sellable_unit="SU-CONNECT-1", status="Checked In",
			)
			stay_direct._doc_before_save = Doc(status="Confirmed")
			with self.assertRaises(ValidationError) as ctx_dir:
				self.reservation.Reservation.validate_check_in_path(stay_direct)
			self.assertIn("KMR-CHK-001", str(ctx_dir.exception))
			self.assertIn("102", str(ctx_dir.exception))

			# Multiple unready members (room=None, sellable_unit has 102 Dirty + 105 Pickup) names BOTH
			stay_two = self._make_stay("RES-COMP-2", room=None, sellable_unit="SU-CONNECT-2")
			stay_two._composite_members = lambda for_update=False: [
				Doc(name=self.room_dirty.name, room_number="102"),
				Doc(name=self.room_pickup.name, room_number="105"),
			]
			with self.assertRaises(ValidationError) as ctx2:
				self.api.check_in(stay_two.name)
			self.assertIn("KMR-CHK-001", str(ctx2.exception))
			self.assertIn("102", str(ctx2.exception))
			self.assertIn("105", str(ctx2.exception))

			# Supervisor override with explicit credentials allows composite check-in
			self.verify_calls.clear()
			self.action_logs.clear()
			out = self.api.check_in(
				stay.name,
				dirty_room_supervisor_user="gm@hotel.test",
				dirty_room_supervisor_pin="4821",
				dirty_room_reason="Supervisor cleared connecting room 102",
			)
			self.assertTrue(out["ok"])
			self.assertEqual(stay.status, "Checked In")
			self.assertEqual(len(self.verify_calls), 1)

			# Single-room stay moving off Dirty 102 onto Clean 101 via check_in(..., room=101) succeeds
			stay_swap = self._make_stay("RES-SWAP-CLEAN", room=self.room_dirty.name)
			out_swap = self.api.check_in(stay_swap.name, room=self.room_clean.name)
			self.assertTrue(out_swap["ok"])
			self.assertEqual(stay_swap.status, "Checked In")

		def test_p3_1_discount_and_waiver_pin_cannot_silently_approve_dirty_room(self):
			self.prop.checkin_room_readiness = "Require ready"
			self.local_clock = dt.datetime(2026, 12, 10, 15, 0)
			booked_calls = []

			def _fake_create_booking(**kwargs):
				booked_calls.append(kwargs)
				stay = self._make_stay("RES-WI-REUSE", room=kwargs["room"])
				return {"reservation": stay.name, "room": kwargs["room"], "guest": "GUEST-1"}

			# 1. walk_in: discount supervisor_user/supervisor_pin MUST NOT approve dirty room
			self.verify_calls.clear()
			with patch.object(self.api, "_create_booking", side_effect=_fake_create_booking):
				with self.assertRaisesRegex(ValidationError, "KMR-CHK-001"):
					self.api.walk_in(
						"Grand Hotel", "STD", self.room_dirty.name, "2026-12-11", "Walk-In Discount Reuse",
						supervisor_user="gm@hotel.test",
						supervisor_pin="4821",
						dirty_room_reason="Tried reusing discount PIN",
					)
			self.assertEqual(booked_calls, [])
			self.assertEqual(self.verify_calls, [])

			# 2. check_in: early-checkin waiver supervisor_user/supervisor_pin MUST NOT approve dirty room
			stay = self._make_stay("RES-CHK-REUSE", room=self.room_dirty.name)
			self.verify_calls.clear()
			with self.assertRaisesRegex(ValidationError, "KMR-CHK-001"):
				self.api.check_in(
					stay.name,
					waive_early_checkin_reason="VIP waiver",
					supervisor_user="gm@hotel.test",
					supervisor_pin="4821",
					dirty_room_reason="Tried reusing waiver PIN",
				)
			self.assertEqual(stay.status, "Confirmed")
			self.assertEqual(self.verify_calls, [])


if _HAS_FRAPPE:

	class TestCheckinGuards(AuditTestCase):
		"""Live Frappe + MariaDB integration tests for Blueprint §5.3 C1-C9 and group check-in."""

		properties = (PROP_A,)

		def setUp(self):
			super().setUp()
			self.at(TODAY, "kamra.api", "kamra.business_date", "kamra.folio", "kamra.ledger")
			self._stack.enter_context(
				patch("kamra.no_show.property_now", return_value=dt.datetime(2031, 3, 12, 15, 0))
			)
			self._stack.enter_context(
				patch("kamra.kamra.doctype.reservation.reservation.today", return_value=TODAY)
			)
			make_property(PROP_A, business_date=TODAY, currency="UGX")
			frappe.db.set_value("Property", PROP_A, "checkin_room_readiness", "Warn only")
			frappe.clear_document_cache("Property", PROP_A)
			self.rt = make_room_type(PROP_A, "STD", base_price=200000)
			self.clean_room = make_room(PROP_A, self.rt, "101")
			self.dirty_room = make_room(PROP_A, self.rt, "102")
			self.inspected_room = make_room(PROP_A, self.rt, "103")
			frappe.db.set_value(
				"Room", self.clean_room, {"housekeeping_status": "Clean", "occupancy_status": "Vacant"}
			)
			frappe.db.set_value(
				"Room", self.dirty_room, {"housekeeping_status": "Dirty", "occupancy_status": "Vacant"}
			)
			frappe.db.set_value(
				"Room", self.inspected_room, {"housekeeping_status": "Inspected", "occupancy_status": "Vacant"}
			)
			self.desk = ensure_user("kcheckin.desk@test.local", ["Front Desk"])
			self.manager = ensure_user("kcheckin.manager@test.local", ["Hotel Admin"])
			self.agent = ensure_user("kcheckin.agent@test.local", ["Kamra Agent"])
			authz._save_cashier_pin_hash(self.manager, authz.hash_cashier_pin("4821"))
			for user in (self.desk, self.manager, self.agent):
				frappe.db.delete("User Permission", {"user": user, "allow": "Property"})
				frappe.get_doc(
					doctype="User Permission", user=user, allow="Property", for_value=PROP_A
				).insert(ignore_permissions=True)
				frappe.clear_cache(user=user)
			settings.clear_cache(PROP_A)

		def _set_readiness(self, mode: str, requires_inspection: int = 0):
			frappe.db.set_value("Property", PROP_A, "checkin_room_readiness", mode)
			frappe.clear_document_cache("Property", PROP_A)
			tp_name = frappe.db.get_value("Turnover Profile", {"property": PROP_A, "is_default": 1}, "name")
			if tp_name:
				frappe.db.set_value("Turnover Profile", tp_name, "requires_inspection", requires_inspection)
				frappe.clear_document_cache("Turnover Profile", tp_name)
			else:
				tp = frappe.get_doc({
					"doctype": "Turnover Profile",
					"property": PROP_A,
					"profile_name": "Default",
					"is_default": 1,
					"requires_inspection": requires_inspection,
				}).insert(ignore_permissions=True)
				frappe.clear_document_cache("Turnover Profile", tp.name)
			settings.clear_cache(PROP_A)

		def test_c1_dirty_room_refused_under_require_ready(self):
			self._set_readiness("Require ready", 0)
			stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.dirty_room)
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				api.check_in(stay.name)
			self.assertEqual(stay.reload().status, "Confirmed")

		def test_c2_clean_room_refused_when_inspection_required(self):
			self._set_readiness("Require ready", 1)
			stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.clean_room)
			insp_stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.inspected_room)
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				api.check_in(stay.name)
			self.assertEqual(stay.reload().status, "Confirmed")

			api.check_in(insp_stay.name)
			self.assertEqual(insp_stay.reload().status, "Checked In")

		def test_c3_dirty_room_supervisor_override_logs_action(self):
			self._set_readiness("Require ready", 0)
			stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.dirty_room)
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			api.check_in(
				stay.name,
				dirty_room_supervisor_user=self.manager,
				dirty_room_supervisor_pin="4821",
				dirty_room_reason="VIP guest agreed to early room handover",
			)
			self.assertEqual(stay.reload().status, "Checked In")
			self.assertTrue(
				frappe.db.exists(
					"Agent Action Log",
					{
						"action_type": "dirty_room_checkin_override",
						"reference_doctype": "Reservation",
						"reference_name": stay.name,
						"approver": self.manager,
					},
				)
			)

		def test_c4_agent_origin_refused_with_kmr_chk_003(self):
			self._set_readiness("Require ready", 0)
			stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.dirty_room)
			with patch.dict(frappe.flags, kamra_agent_origin=True):
				with self.assertRaisesRegex(frappe.PermissionError, "KMR-CHK-003"):
					api.check_in(
						stay.name,
						dirty_room_supervisor_user=self.manager,
						dirty_room_supervisor_pin="4821",
						dirty_room_reason="Agent override attempt",
					)
			self.assertEqual(stay.reload().status, "Confirmed")

		def test_c5_warn_only_allows_dirty_room(self):
			self._set_readiness("Warn only", 0)
			stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.dirty_room)
			api.check_in(stay.name)
			self.assertEqual(stay.reload().status, "Checked In")

		def test_c6_walk_in_dirty_room_creates_no_reservation(self):
			self._set_readiness("Require ready", 0)
			before = frappe.db.count("Reservation", {"property": PROP_A, "room": self.dirty_room})
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				api.walk_in(PROP_A, self.rt, self.dirty_room, d(1), "Dirty Walk-In Guest")
			self.assertEqual(frappe.db.count("Reservation", {"property": PROP_A, "room": self.dirty_room}), before)

		def test_c7_future_arrival_refused_with_kmr_chk_002(self):
			stay = make_reservation(PROP_A, self.rt, d(11), d(13), room=self.clean_room)
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-002"):
				api.check_in(stay.name)
			self.assertEqual(stay.reload().status, "Confirmed")

		def test_c8_arrival_on_business_date_after_midnight_before_eod_allowed(self):
			with patch("kamra.no_show.property_now", return_value=dt.datetime(2031, 3, 13, 1, 30)):
				stay = make_reservation(PROP_A, self.rt, TODAY, d(1), room=self.clean_room)
				api.check_in(stay.name)
				self.assertEqual(stay.reload().status, "Checked In")

		def test_c9_amend_arrival_to_today_then_check_in(self):
			stay = make_reservation(PROP_A, self.rt, d(11), d(13), room=self.clean_room, auto_price=1)
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-002"):
				api.check_in(stay.name)
			api.amend_stay(stay.name, TODAY, d(2), confirm_price=1)
			api.check_in(stay.name)
			self.assertEqual(stay.reload().status, "Checked In")

		def test_group_check_in_skips_dirty_room_under_require_ready(self):
			self._set_readiness("Require ready", 0)
			gb = frappe.get_doc({
				"doctype": "Group Booking",
				"property": PROP_A,
				"group_name": "UT Guard Group",
				"check_in_date": TODAY,
				"check_out_date": d(2),
				"status": "Confirmed",
			}).insert(ignore_permissions=True)
			clean_stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.clean_room, group_booking=gb.name)
			dirty_stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.dirty_room, group_booking=gb.name)
			out = api.group_check_in(gb.name)
			self.assertEqual([x["reservation"] for x in out["checked_in"]], [clean_stay.name])
			self.assertEqual(len(out["skipped"]), 1)
			self.assertIn("KMR-CHK-001", out["skipped"][0]["reason"])
			self.assertEqual(dirty_stay.reload().status, "Confirmed")

		def test_p1_3_direct_save_and_set_value_enforces_guards_and_keeps_exemptions(self):
			import frappe.client

			self._set_readiness("Require ready", 0)
			dirty_stay = make_reservation(PROP_A, self.rt, TODAY, d(2), room=self.dirty_room)
			future_stay = make_reservation(PROP_A, self.rt, d(5), d(7), room=self.clean_room)

			# Front Desk direct doc.save() & frappe.client.set_value on Dirty room -> KMR-CHK-001
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			doc = frappe.get_doc("Reservation", dirty_stay.name)
			doc.status = "Checked In"
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				doc.save()
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				frappe.client.set_value("Reservation", dirty_stay.name, "status", "Checked In")
			self.assertEqual(dirty_stay.reload().status, "Confirmed")

			# Front Desk direct doc.save() & set_value on future arrival -> KMR-CHK-002
			fdoc = frappe.get_doc("Reservation", future_stay.name)
			fdoc.status = "Checked In"
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-002"):
				fdoc.save()
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-002"):
				frappe.client.set_value("Reservation", future_stay.name, "status", "Checked In")
			self.assertEqual(future_stay.reload().status, "Confirmed")

			# Kamra Agent direct doc.save() & set_value on Dirty room -> KMR-CHK-003
			frappe.set_user(self.agent)  # nosemgrep: frappe-setuser -- test persona
			adoc = frappe.get_doc("Reservation", dirty_stay.name)
			adoc.status = "Checked In"
			with self.assertRaisesRegex(frappe.PermissionError, "KMR-CHK-003"):
				adoc.save()
			with self.assertRaisesRegex(frappe.PermissionError, "KMR-CHK-003"):
				frappe.client.set_value("Reservation", dirty_stay.name, "status", "Checked In")
			self.assertEqual(dirty_stay.reload().status, "Confirmed")

			# Go-live carried-forward import on Dirty room still succeeds
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
			gl_doc = frappe.get_doc("Reservation", dirty_stay.name)
			gl_doc.flags.carried_forward = True
			gl_doc.status = "Checked In"
			gl_doc.save(ignore_permissions=True)
			self.assertEqual(dirty_stay.reload().status, "Checked In")

			# Same-day checkout reinstatement under Require ready (after checkout marks room Dirty) still succeeds
			reinst_stay = make_reservation(PROP_A, self.rt, d(-1), d(1), status="Checked In", room=self.clean_room)
			with patch.dict(frappe.flags, allow_unsettled_checkout=True):
				api.check_out(reinst_stay.name)
			self.assertEqual(frappe.db.get_value("Room", self.clean_room, "housekeeping_status"), "Dirty")
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			out = api.reinstate_checkout(reinst_stay.name, "Checked out by mistake")
			self.assertTrue(out["ok"])
			self.assertEqual(reinst_stay.reload().status, "Checked In")

		def test_p2_1_composite_unit_with_dirty_member_refused(self):
			self._set_readiness("Require ready", 0)
			family = make_room_type(PROP_A, "FAM", base_price=350000)
			unit = frappe.get_doc({
				"doctype": "Sellable Unit",
				"property": PROP_A,
				"room_type": family,
				"unit_name": "Connecting 101-102",
				"unit_kind": "composite",
				"is_active": 1,
				"physical_rooms": [{"room": self.clean_room}, {"room": self.dirty_room}],
			}).insert(ignore_permissions=True)
			stay = make_reservation(PROP_A, family, TODAY, d(2), sellable_unit=unit.name)

			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			with self.assertRaises(frappe.ValidationError) as ctx:
				api.check_in(stay.name)
			self.assertIn("KMR-CHK-001", str(ctx.exception))
			self.assertIn("102", str(ctx.exception))

			# Direct save on composite stay also refuses with KMR-CHK-001
			doc = frappe.get_doc("Reservation", stay.name)
			doc.status = "Checked In"
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				doc.save()

			# Kamra Agent on composite stay with Dirty member -> KMR-CHK-003
			frappe.set_user(self.agent)  # nosemgrep: frappe-setuser -- test persona
			with self.assertRaisesRegex(frappe.PermissionError, "KMR-CHK-003"):
				api.check_in(stay.name)

			# Explicit supervisor override allows composite check-in
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			api.check_in(
				stay.name,
				dirty_room_supervisor_user=self.manager,
				dirty_room_supervisor_pin="4821",
				dirty_room_reason="Supervisor cleared connecting room 102",
			)
			self.assertEqual(stay.reload().status, "Checked In")

		def test_p3_1_walk_in_discount_pin_cannot_silently_approve_dirty_room(self):
			self._set_readiness("Require ready", 0)
			before = frappe.db.count("Reservation", {"property": PROP_A, "room": self.dirty_room})
			frappe.set_user(self.desk)  # nosemgrep: frappe-setuser -- test persona
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-CHK-001"):
				api.walk_in(
					PROP_A,
					self.rt,
					self.dirty_room,
					d(1),
					"Discount Reuse Walk-In",
					supervisor_user=self.manager,
					supervisor_pin="4821",
					dirty_room_reason="Tried reusing discount PIN",
				)
			self.assertEqual(frappe.db.count("Reservation", {"property": PROP_A, "room": self.dirty_room}), before)
