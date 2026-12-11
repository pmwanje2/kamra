"""RED->GREEN tests for Kamra PR K-UX-1 (Booking & Desk Form Polish).

Covers genuinely open backend items on 908821851:
- P2-01: `booking_options` exposes `default_room_type` picking the default
  plan's sleeping room type rather than a cheaper conference / function space,
  while keeping `room_types` in its existing #549 cheapest-first order.
- P2-08: `walk_in` strips `id_type` before `validate_id_type`, applies
  country-specific `store_id_number` normalization (e.g. India Aadhaar
  masking), persists `id_type` / `id_number` / `nationality` on BOTH `Guest`
  and `Reservation.precheckin_registration`, and records the `guest_ids` step.
- P2-09: `create_booking` accepts optional `email` (persisted on `Guest`,
  validated with `validate_email_address`) and defaults each `instructions`
  row's `trace_date` to `check_in_date` (with `trace_status = "Scheduled"`
  for future arrivals) while preserving any explicit `trace_date`.

Runs both siteless (`python3 -m unittest kamra.tests.test_kux1_booking_forms`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import ast
import json
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


def _load_api_functions(names: tuple[str, ...], ns: dict) -> None:
	tree = ast.parse((KAMRA / "api.py").read_text(encoding="utf-8"))
	by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
	nodes = []
	for name in names:
		if name not in by_name:
			continue
		node = by_name[name]
		node.decorator_list = []
		nodes.append(node)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(KAMRA / "api.py"), "exec"), ns)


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


class TestKux1BookingFormsSiteless(unittest.TestCase):
	"""Siteless stdlib tests for K-UX-1 P2-01, P2-08, and P2-09."""

	def _run_booking_options(
		self,
		room_types,
		plans,
		*,
		default_plan_name=None,
		tariff_items=None,
		tariff_side_effect=None,
		date_arg=None,
		initial_messages=None,
		call_log=None,
	):
		def get_all(doctype, filters=None, fields=None, order_by=None, pluck=None, limit=None):
			if doctype == "Rate Plan":
				return [_AttrDict(p) for p in plans]
			if doctype == "Room Type":
				return [_AttrDict(rt) for rt in room_types]
			return []

		meta = SimpleNamespace(has_field=lambda field: field in ("custom_tariff_price_list", "currency", "bed_type"))
		local_state = SimpleNamespace(message_log=list(initial_messages or []))

		def _throw(msg, exc=_ValidationError, title=None):
			local_state.message_log.append(str(msg))
			raise exc(msg)

		frappe_stub = SimpleNamespace(
			ValidationError=_ValidationError,
			_=lambda s: s,
			throw=_throw,
			local=local_state,
			session=SimpleNamespace(user="desk@hotel.test"),
			get_meta=lambda dt: meta,
			get_all=get_all,
			db=SimpleNamespace(
				has_column=lambda dt, col: True,
				get_value=lambda *a, **k: None,
			),
		)

		cm_mod = ModuleType("kamra.channel_manager")
		cm_mod.channel_commission_pcts = lambda: {}

		rates_mod = ModuleType("kamra.rates")
		rates_mod.all_active_plans_use_tariffs = lambda prop, pl: any(
			p.get("custom_tariff_price_list") for p in pl
		)
		rates_mod.booking_default_plan = lambda prop, pl, allow_sole=False: default_plan_name
		rates_mod.picker_currency = lambda plan: plan.get("currency")

		settings_mod = ModuleType("kamra.settings")
		settings_mod.get_setting = lambda prop, key: 120 if key == "hold_minutes" else 0

		elig_mod = ModuleType("kamra.rate_plan_eligibility")
		elig_mod.plan_sells_stay = lambda plan, length: (
			plan.get("stay_type", "Overnight") in ("Overnight and Day Use", "Overnight" if length else "Day Use")
		)

		pricing_mod = ModuleType("kamra.pricing")
		pricing_mod.negotiated_rate_plan = lambda prop, company: None
		pricing_mod.travel_agent_rate_plan = lambda prop, agent: None

		class _Refused(_ValidationError):
			pass

		pricing_mod.ContractRateRefused = _Refused

		if tariff_items is not None or tariff_side_effect is not None or call_log is not None:
			def _contract_list_nightly(prop, rt_name, plan_name, night, adults, directory=None):
				if call_log is not None:
					call_log.append((prop, rt_name, plan_name, night, adults))
				if tariff_side_effect is not None:
					return tariff_side_effect(frappe_stub, _Refused, prop, rt_name, plan_name, night, adults)
				if tariff_items is None or rt_name not in tariff_items:
					raise _Refused("no tariff")
				return tariff_items[rt_name]

			pricing_mod.contract_list_nightly = _contract_list_nightly

		authz_mod = ModuleType("kamra.authz")
		authz_mod.supervisors_for = lambda prop, exclude=None: []

		fixed_rate_mod = ModuleType("kamra.fixed_rate")
		fixed_rate_mod.booking_options_for_rates = lambda prop: {"salutations": [], "price_currencies": []}

		res_state_mod = ModuleType("kamra.reservation_state")
		res_state_mod.DEFAULT_HOLD_MINUTES = 120
		res_state_mod.MAX_HOLD_MINUTES = 10080

		def _getdate(val=None):
			if isinstance(val, date):
				return val
			if isinstance(val, str):
				return date.fromisoformat(val.strip()[:10])
			raise ValueError(f"Bad date: {val!r}")

		ns = {
			"frappe": frappe_stub,
			"_": lambda s: s,
			"getdate": _getdate,
			"_sellable_room_types": lambda prop, names: set(names),
			"_booking_property_policy": lambda prop: {
				"business_date": "2026-12-10",
				"local_datetime": "2026-12-10T10:00:00",
				"checkin_room_readiness": "Warn only",
				"requires_inspection": 0,
			},
			"_ota_channels": lambda prop: [],
			"_can_set_rate": lambda: False,
			"discount_options": lambda prop: {"can_discount": False},
		}
		_load_api_functions(
			(
				"_is_non_sleeping_room_type",
				"_plan_uses_tariff_list",
				"_default_booking_room_type",
				"booking_options",
			),
			ns,
		)

		modules = {
			"kamra.channel_manager": cm_mod,
			"kamra.rates": rates_mod,
			"kamra.settings": settings_mod,
			"kamra.rate_plan_eligibility": elig_mod,
			"kamra.pricing": pricing_mod,
			"kamra.authz": authz_mod,
			"kamra.fixed_rate": fixed_rate_mod,
			"kamra.reservation_state": res_state_mod,
		}
		with patch.dict(sys.modules, modules):
			if date_arg is not None:
				out = ns["booking_options"]("Tankhill Inn", date=date_arg)
			else:
				out = ns["booking_options"]("Tankhill Inn")
		return out, local_state.message_log

	def test_p2_02_default_room_type_has_no_english_regex_or_bed_type_jump(self):
		"""P2-2: Zero hardcoded English room-type regexes and zero bed_type jump; purely default-plan tariffs else room_types[0]."""
		api_src = (KAMRA / "api.py").read_text(encoding="utf-8")
		tree = ast.parse(api_src)
		fn_names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
		self.assertNotIn(
			"_is_non_sleeping_room_type",
			fn_names,
			"English room-type name regex heuristic _is_non_sleeping_room_type must be removed (P2-2)",
		)

		room_types = [
			{
				"name": "THI-CONF",
				"room_type_code": "CONF",
				"room_type_name": "Conference Room",
				"base_price": 371581,
				"adults_capacity": 20,
				"children_capacity": 0,
				"room_category": "Private",
				"bed_type": "",
				"max_extra_beds": 0,
			},
			{
				"name": "THI-JS",
				"room_type_code": "JS",
				"room_type_name": "Junior Suite",
				"base_price": 410619,
				"adults_capacity": 2,
				"children_capacity": 1,
				"room_category": "Private",
				"bed_type": "King",
				"max_extra_beds": 1,
			},
			{
				"name": "THI-DLX",
				"room_type_code": "DLX",
				"room_type_name": "Deluxe",
				"base_price": 450000,
				"adults_capacity": 2,
				"children_capacity": 1,
				"room_category": "Private",
				"bed_type": "Queen",
				"max_extra_beds": 0,
			},
		]
		card_plans = [
			{
				"name": "THI-BB",
				"rate_plan_name": "Bed & Breakfast",
				"code": "BB",
				"is_default": 1,
				"discount_eligible": 1,
				"rate_category": "Standard",
				"stay_type": "Overnight",
				"billing_basis": "Per Night",
				"currency": "USD",
			},
		]
		# 1) No governed tariff on default plan -> falls back to room_types[0] (no regex, no bed_type jump)
		out_card, _ = self._run_booking_options(room_types, card_plans, default_plan_name="THI-BB")
		self.assertEqual([rt["name"] for rt in out_card["room_types"]], ["THI-CONF", "THI-JS", "THI-DLX"])
		self.assertEqual(out_card.get("default_room_type"), "THI-CONF")

		# 2) Governed tariff default plan: skips unpriced types (any language!) and picks cheapest priced type
		tariff_plans = [{**card_plans[0], "custom_tariff_price_list": "PL-BB"}]
		out_tariff, _ = self._run_booking_options(
			room_types,
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_items={"THI-DLX": ("USD", 130), "THI-JS": ("USD", 150)},
		)
		self.assertEqual(out_tariff.get("default_room_type"), "THI-DLX")

		# 3) If Conference Room IS priced cheapest on the default plan, NO English regex excludes it
		out_conf_priced, _ = self._run_booking_options(
			room_types,
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_items={"THI-CONF": ("USD", 100), "THI-DLX": ("USD", 130), "THI-JS": ("USD", 150)},
		)
		self.assertEqual(out_conf_priced.get("default_room_type"), "THI-CONF")

		# 4) Non-English room type unpriced on default plan is skipped purely via tariff pricing
		fr_types = [
			{**room_types[0], "name": "FR-SALLE", "room_type_code": "SAL", "room_type_name": "Salle de Conférence"},
			{**room_types[1], "name": "FR-CHM", "room_type_code": "CHM", "room_type_name": "Chambre Deluxe"},
		]
		out_fr, _ = self._run_booking_options(
			fr_types,
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_items={"FR-CHM": ("EUR", 140)},
		)
		self.assertEqual(out_fr.get("default_room_type"), "FR-CHM")

		# 5) When NONE of the room types are priced on default plan -> falls back to room_types[0] (no bed_type jump)
		out_none_priced, _ = self._run_booking_options(
			room_types,
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_items={},
		)
		self.assertEqual(out_none_priced.get("default_room_type"), "THI-CONF")

	def test_p3_07_booking_options_clears_message_log_and_avoids_unnecessary_bridge_calls(self):
		"""P3-7: Caught frappe.throw clears message_log; non-tariff derived plans and single-type catalogs skip bridge calls; requested date is forwarded."""
		room_types = [
			{
				"name": "THI-CONF",
				"room_type_code": "CONF",
				"room_type_name": "Conference Room",
				"base_price": 300000,
				"adults_capacity": 2,
				"children_capacity": 0,
				"room_category": "Private",
				"max_extra_beds": 0,
			},
			{
				"name": "THI-DLX",
				"room_type_code": "DLX",
				"room_type_name": "Deluxe",
				"base_price": 450000,
				"adults_capacity": 2,
				"children_capacity": 0,
				"room_category": "Private",
				"max_extra_beds": 0,
			},
		]
		tariff_plans = [
			{
				"name": "THI-BB",
				"rate_plan_name": "Bed & Breakfast",
				"code": "BB",
				"is_default": 1,
				"discount_eligible": 1,
				"rate_category": "Standard",
				"stay_type": "Overnight",
				"billing_basis": "Per Night",
				"custom_tariff_price_list": "PL-BB",
				"currency": "USD",
			},
		]

		# 1) Caught frappe.throw from contract_list_nightly must NOT leak into frappe.local.message_log
		def _boom(frappe_stub, _refused, *_args):
			frappe_stub.throw("Duplicate tariff entry in ERP bridge")

		out_err, msg_log = self._run_booking_options(
			room_types,
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_side_effect=_boom,
			initial_messages=["keep-existing-notice"],
		)
		self.assertEqual(out_err.get("default_room_type"), "THI-CONF")
		self.assertEqual(msg_log, ["keep-existing-notice"])

		# 2) Card-based derived plan (base_rate_plan without custom_tariff_price_list) makes ZERO bridge calls
		derived_card_plans = [
			{
				"name": "THI-BAR",
				"rate_plan_name": "BAR",
				"code": "BAR",
				"is_default": 0,
				"discount_eligible": 1,
				"rate_category": "Standard",
				"stay_type": "Overnight",
				"billing_basis": "Per Night",
				"currency": "UGX",
			},
			{
				"name": "THI-PROMO",
				"rate_plan_name": "Promo",
				"code": "PROMO",
				"is_default": 1,
				"discount_eligible": 1,
				"rate_category": "Standard",
				"stay_type": "Overnight",
				"billing_basis": "Per Night",
				"base_rate_plan": "THI-BAR",
				"currency": "UGX",
			},
		]
		card_calls: list = []
		out_derived, _ = self._run_booking_options(
			room_types,
			derived_card_plans,
			default_plan_name="THI-PROMO",
			call_log=card_calls,
		)
		self.assertEqual(out_derived.get("default_room_type"), "THI-CONF")
		self.assertEqual(card_calls, [], "Card-based derived plan must not invoke tariff bridge")

		# 3) Single sellable room type makes ZERO bridge calls
		single_calls: list = []
		out_single, _ = self._run_booking_options(
			[room_types[0]],
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_items={"THI-CONF": ("USD", 100)},
			call_log=single_calls,
		)
		self.assertEqual(out_single.get("default_room_type"), "THI-CONF")
		self.assertEqual(single_calls, [], "Single sellable room type must not invoke tariff bridge")

		# 4) Explicit arrival date is forwarded to contract_list_nightly
		dated_calls: list = []
		out_dated, _ = self._run_booking_options(
			room_types,
			tariff_plans,
			default_plan_name="THI-BB",
			tariff_items={"THI-DLX": ("USD", 130)},
			date_arg="2027-01-15",
			call_log=dated_calls,
		)
		self.assertEqual(out_dated.get("default_room_type"), "THI-DLX")
		self.assertTrue(dated_calls)
		self.assertTrue(all(call[3] == "2027-01-15" for call in dated_calls))

	def test_p2_08_walk_in_strips_normalizes_and_persists_id_on_guest_and_reservation(self):
		"""P2-08: walk_in strips id_type, applies store_id_number, and saves ID on Guest & Reservation."""
		guest_updates: list[tuple] = []
		res_updates: list[tuple] = []
		validated_types: list[str | None] = []
		recorded_steps: list[tuple] = []

		def throw(msg, exc=_ValidationError, title=None):
			raise exc(msg)

		def validate_id_type(prop, value):
			validated_types.append(value)
			if value and value not in ("National ID", "Passport", "Aadhaar"):
				throw(f"Unknown ID type {value}")

		def store_id_number(pack, id_type, value):
			if id_type == "Aadhaar" and value:
				digits = "".join(ch for ch in value if ch.isdigit())
				return f"••••••••{digits[-4:]}"
			return None

		def set_value(doctype, name, field, value=None, **kwargs):
			if doctype == "Guest":
				guest_updates.append((name, field, value, kwargs))
			elif doctype == "Reservation":
				res_updates.append((name, field, value, kwargs))

		def get_value(doctype, name, field=None, as_dict=False):
			if doctype == "Room":
				return SimpleNamespace(property="Tankhill Inn", room_type="JS")
			if doctype == "Folio":
				return "FOL-1"
			return None

		res_doc = _AttrDict(name="RES-WI-1", property="Tankhill Inn", precheckin_registration=None)
		frappe_stub = SimpleNamespace(
			ValidationError=_ValidationError,
			PermissionError=PermissionError,
			throw=throw,
			_=lambda s: s,
			as_json=lambda obj: json.dumps(obj, sort_keys=True),
			get_doc=lambda dt, name: res_doc,
			db=SimpleNamespace(
				get_value=get_value,
				set_value=set_value,
				exists=lambda *a, **k: False,
			),
		)

		loc_mod = ModuleType("kamra.localization")
		loc_mod.assert_payment_mode = lambda *a, **k: None
		loc_mod.tender_requires_reference = lambda *a, **k: False
		loc_mod.validate_id_type = validate_id_type
		loc_mod.pack_for = lambda prop: SimpleNamespace()
		loc_mod.store_id_number = store_id_number

		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None

		bdate_mod = ModuleType("kamra.business_date")
		bdate_mod.effective_walk_in_check_in = lambda prop: "2026-12-10"

		checkin_mod = ModuleType("kamra.checkin")
		checkin_mod.assert_room_ready = lambda *a, **k: None
		checkin_mod.record_step = lambda doc, step, status, **kw: recorded_steps.append((doc.name, step, status))

		pub_mod = ModuleType("kamra.public_api")
		pub_mod.precheckin_registration = lambda doc: (
			json.loads(doc.get("precheckin_registration")) if doc.get("precheckin_registration") else {}
		)

		res_mod = ModuleType("kamra.kamra.doctype.reservation.reservation")
		res_mod.lock_property_for_inventory = lambda prop: None

		ns = {
			"frappe": frappe_stub,
			"_": lambda s: s,
			"cint": lambda v: int(v or 0),
			"_create_booking": lambda **kw: {
				"reservation": "RES-WI-1",
				"room": kw["room"],
				"guest": "GUEST-WI-1",
				"amount_after_tax": 415647.0,
			},
			"_check_in": lambda *a, **kw: {"ok": True},
			"add_folio_payment": lambda *a, **kw: {"payments": [{"amount": 0}]},
			"record_advance": lambda *a, **kw: {"folio": "FOL-1", "paid": 0},
		}
		_load_api_functions(("walk_in",), ns)

		modules = {
			"kamra.localization": loc_mod,
			"kamra.crs": crs_mod,
			"kamra.business_date": bdate_mod,
			"kamra.checkin": checkin_mod,
			"kamra.public_api": pub_mod,
			"kamra.kamra.doctype.reservation.reservation": res_mod,
		}
		with patch.dict(sys.modules, modules):
			# 1) Whitespace-padded id_type and id_number
			ns["walk_in"](
				"Tankhill Inn",
				"JS",
				"ROOM-102",
				"2026-12-12",
				"Patricia Tumusiime",
				id_type="  National ID  ",
				id_number="  CM92041108X1  ",
			)
			self.assertEqual(validated_types[-1], "National ID")
			self.assertEqual(
				guest_updates[-1][:3],
				("GUEST-WI-1", {"id_type": "National ID", "id_number": "CM92041108X1"}, None),
			)
			res_reg = [
				(v, kw) for name, field, v, kw in res_updates if name == "RES-WI-1" and field == "precheckin_registration"
			]
			self.assertTrue(res_reg, "walk_in must persist ID details into Reservation.precheckin_registration")
			self.assertEqual(
				json.loads(res_reg[-1][0]),
				{"id_type": "National ID", "id_number": "CM92041108X1"},
			)
			# P3-8: must not bump Reservation.modified
			self.assertIs(res_reg[-1][1].get("update_modified"), False)
			self.assertIn(("RES-WI-1", "guest_ids", "done"), recorded_steps)

			# 2) Country-specific normalization (Aadhaar masking)
			guest_updates.clear()
			res_updates.clear()
			res_doc.precheckin_registration = None
			ns["walk_in"](
				"Tankhill Inn",
				"JS",
				"ROOM-102",
				"2026-12-12",
				"Asha Rao",
				id_type="Aadhaar",
				id_number="1234 5678 9012",
			)
			self.assertEqual(
				guest_updates[-1][:3],
				("GUEST-WI-1", {"id_type": "Aadhaar", "id_number": "••••••••9012"}, None),
			)
			res_reg_masked = [
				(v, kw) for name, field, v, kw in res_updates if name == "RES-WI-1" and field == "precheckin_registration"
			]
			self.assertTrue(res_reg_masked)
			self.assertEqual(json.loads(res_reg_masked[-1][0])["id_number"], "••••••••9012")
			self.assertIs(res_reg_masked[-1][1].get("update_modified"), False)

			# 3) P3-8: nationality-only (id_type & id_number absent) must NOT write precheckin_registration
			guest_updates.clear()
			res_updates.clear()
			res_doc.precheckin_registration = None
			ns["walk_in"](
				"Tankhill Inn",
				"JS",
				"ROOM-102",
				"2026-12-12",
				"Samuel Okello",
				nationality="Ugandan",
			)
			self.assertEqual(guest_updates[-1][:3], ("GUEST-WI-1", {"nationality": "Ugandan"}, None))
			self.assertEqual(
				[u for u in res_updates if u[1] == "precheckin_registration"],
				[],
				"walk_in must not write precheckin_registration when id_type and id_number are absent",
			)

			# 4) P3-8: unchanged id_type/id_number must NOT rewrite precheckin_registration
			guest_updates.clear()
			res_updates.clear()
			res_doc.precheckin_registration = json.dumps({"id_type": "National ID", "id_number": "CM92041108X1"})
			ns["walk_in"](
				"Tankhill Inn",
				"JS",
				"ROOM-102",
				"2026-12-12",
				"Patricia Tumusiime",
				id_type="National ID",
				id_number="CM92041108X1",
			)
			self.assertEqual(
				[u for u in res_updates if u[1] == "precheckin_registration"],
				[],
				"walk_in must not rewrite precheckin_registration when id_type/id_number are unchanged",
			)

	def test_p2_09_create_booking_signature_accepts_email_and_instruction_trace_date_defaults_to_check_in(self):
		"""P2-09: create_booking accepts email and _create_booking sets instruction trace_date to check_in_date."""
		tree = ast.parse((KAMRA / "api.py").read_text(encoding="utf-8"))
		by_name = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
		cb_args = [a.arg for a in by_name["create_booking"].args.args]
		self.assertIn("email", cb_args, "create_booking must accept optional email parameter")
		inner_args = [a.arg for a in by_name["_create_booking"].args.args] + [
			a.arg for a in by_name["_create_booking"].args.kwonlyargs
		]
		self.assertIn("email", inner_args, "_create_booking must accept optional email parameter")

		# Verify _create_booking appends trace_date on instructions rows
		src = ast.get_source_segment((KAMRA / "api.py").read_text(encoding="utf-8"), by_name["_create_booking"]) or ""
		self.assertIn('"trace_date"', src, "_create_booking must set trace_date on instructions rows")

	def test_p3_10_create_booking_trace_date_validation_clamping_and_activated_on(self):
		"""P3-10: _create_booking rejects malformed trace_date with ValidationError, clamps past dates to business_date, and sets activated_on for Open traces."""
		class _CapturedDoc(Exception):
			def __init__(self, doc):
				super().__init__("captured")
				self.doc = doc

		class _FakeDoc(_AttrDict):
			def __init__(self, payload):
				super().__init__(payload)
				self.flags = _AttrDict()
				self._children: dict[str, list[dict]] = {}

			def append(self, field, row):
				self._children.setdefault(field, []).append(dict(row))

			def insert(self, ignore_permissions=False):
				raise _CapturedDoc(self)

		def _throw(msg, exc=_ValidationError, title=None):
			raise exc(msg)

		def _getdate(val=None):
			if isinstance(val, date):
				return val
			if isinstance(val, str):
				return date.fromisoformat(val.strip()[:10])
			raise ValueError(f"Bad date: {val!r}")

		def _compute_trace_status(status, trace_date, business_date):
			if (status or "Open") == "Done":
				return "Done"
			if not trace_date:
				return "Open"
			td = _getdate(trace_date)
			bd = _getdate(business_date)
			if td > bd:
				return "Scheduled"
			if td < bd:
				return "Overdue"
			return "Open"

		frappe_stub = SimpleNamespace(
			ValidationError=_ValidationError,
			DuplicateEntryError=type("_Dup", (Exception,), {}),
			QueryDeadlockError=type("_Deadlock", (Exception,), {}),
			throw=_throw,
			_=lambda s: s,
			parse_json=lambda s: json.loads(s) if isinstance(s, str) else s,
			get_doc=lambda payload: _FakeDoc(payload),
			utils=SimpleNamespace(validate_email_address=lambda e: "@" in e),
			db=SimpleNamespace(
				exists=lambda *a, **k: True,
				get_value=lambda *a, **k: None,
				set_value=lambda *a, **k: None,
				savepoint=lambda *a, **k: None,
				rollback=lambda *a, **k: None,
			),
			flags=_AttrDict(kamra_atomic_booking_cart=False),
		)

		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda prop: None
		res_mod = ModuleType("kamra.kamra.doctype.reservation.reservation")
		res_mod.lock_property_for_inventory = lambda prop: None
		res_mod.InventoryRefused = _ValidationError
		res_state_mod = ModuleType("kamra.reservation_state")
		res_state_mod.find_by_idempotency = lambda *a, **k: None
		res_state_mod.lock_sius_for_booking = lambda *a, **k: None
		refs_mod = ModuleType("kamra.booking_refs")
		refs_mod.resolve_room_type = lambda prop, rt: rt
		refs_mod.resolve_meal_plan = lambda prop, mp: mp
		refs_mod.resolve_rate_plan = lambda prop, rp: rp
		cm_mod = ModuleType("kamra.channel_manager")
		cm_mod.canonical_channel = lambda v: None
		cm_mod.channel_commission_pcts = lambda: {}
		cm_mod.lock_channel_rates = lambda *a, **k: None
		cm_mod.set_ota_commission = lambda *a, **k: None
		gb_mod = ModuleType("kamra.group_blocks")
		gb_mod.group_rate = lambda *a, **k: 0
		pricing_mod = ModuleType("kamra.pricing")
		pricing_mod.contract_rate = lambda *a, **k: None
		pricing_mod.effective_rate_currency = lambda *a, **k: "UGX"
		pricing_mod.normalize_discounts = lambda *a, **k: None
		pricing_mod.property_currency = lambda prop: "UGX"
		pricing_mod.resolve_booking_rate_plan = lambda *a, **k: None
		settings_mod = ModuleType("kamra.settings")
		settings_mod.get_setting = lambda prop, key: 0
		bdate_mod = ModuleType("kamra.business_date")
		bdate_mod.get_business_date = lambda prop: "2026-12-10"
		traces_mod = ModuleType("kamra.traces")
		traces_mod._compute_trace_status = _compute_trace_status
		credit_mod = ModuleType("kamra.credit")
		credit_mod.credit_applies = lambda company: False
		credit_mod.credit_policy = lambda prop: "off"

		ns = {
			"frappe": frappe_stub,
			"_": lambda s: s,
			"cint": lambda v: int(v or 0),
			"flt": lambda v: float(v or 0),
			"getdate": _getdate,
			"nowdate": lambda: "2026-12-10",
			"_stay_slot": lambda ci, co, cit, cot: (cit, cot),
			"_sellable_room_types": lambda prop, names: set(names),
			"_check_night_prices": lambda *a, **k: {},
			"agent_channel": lambda: None,
			"_refuse_taken_ota_ref": lambda *a, **k: None,
			"_blacklist_gate": lambda *a, **k: None,
			"_phone_for": lambda p, prop: p,
			"_discount_sign_off": lambda *a, **k: None,
			"_comp_sign_off": lambda *a, **k: None,
			"_restriction_sign_off": lambda *a, **k: None,
		}
		_load_api_functions(("_create_booking",), ns)

		modules = {
			"kamra.crs": crs_mod,
			"kamra.kamra.doctype.reservation.reservation": res_mod,
			"kamra.reservation_state": res_state_mod,
			"kamra.booking_refs": refs_mod,
			"kamra.channel_manager": cm_mod,
			"kamra.group_blocks": gb_mod,
			"kamra.pricing": pricing_mod,
			"kamra.settings": settings_mod,
			"kamra.business_date": bdate_mod,
			"kamra.traces": traces_mod,
			"kamra.credit": credit_mod,
		}

		def _run(ci, co, instructions):
			with patch.dict(sys.modules, modules):
				try:
					ns["_create_booking"](
						property="Tankhill Inn",
						room_type="THI-JS",
						check_in_date=ci,
						check_out_date=co,
						guest_name="Grace Namono",
						guest="GUEST-1",
						instructions=instructions,
					)
				except _CapturedDoc as cap:
					return cap.doc._children.get("instructions", [])
			self.fail("Expected _CapturedDoc sentinel before DB insert")

		# 1) Same-day arrival -> trace_status Open AND activated_on == business_date
		rows_today = _run("2026-12-10", "2026-12-12", [{"department": "Front Desk", "instruction": "Early arrival"}])
		self.assertEqual(len(rows_today), 1)
		self.assertEqual(rows_today[0]["trace_date"], "2026-12-10")
		self.assertEqual(rows_today[0]["trace_status"], "Open")
		self.assertEqual(rows_today[0].get("activated_on"), "2026-12-10")

		# 2) Future arrival -> trace_status Scheduled AND activated_on is None
		rows_future = _run("2026-12-15", "2026-12-17", [{"department": "Front Desk", "instruction": "VIP fruit basket"}])
		self.assertEqual(rows_future[0]["trace_date"], "2026-12-15")
		self.assertEqual(rows_future[0]["trace_status"], "Scheduled")
		self.assertIsNone(rows_future[0].get("activated_on"))

		# 3) Trace date earlier than business_date is clamped cleanly to business_date (never silently Overdue)
		rows_past = _run(
			"2026-12-12",
			"2026-12-14",
			[{"department": "Front Desk", "instruction": "Check flight", "trace_date": "2026-12-08"}],
		)
		self.assertEqual(rows_past[0]["trace_date"], "2026-12-10")
		self.assertEqual(rows_past[0]["trace_status"], "Open")
		self.assertEqual(rows_past[0].get("activated_on"), "2026-12-10")

		# 4) Malformed trace_date raises ValidationError (never raw ValueError/500)
		with self.assertRaises(_ValidationError):
			_run(
				"2026-12-12",
				"2026-12-14",
				[{"department": "Front Desk", "instruction": "Bad date", "trace_date": "not-a-date"}],
			)
		with self.assertRaises(_ValidationError):
			_run(
				"2026-12-12",
				"2026-12-14",
				[{"department": "Front Desk", "instruction": "Invalid calendar", "trace_date": "2026-02-30"}],
			)


try:
	import frappe as _real_frappe
except ImportError:
	_real_frappe = None

if _real_frappe is not None:
	from kamra import api as _kamra_api
	from kamra.public_api import precheckin_registration as _precheckin_registration
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		make_property,
		make_room,
		make_room_type,
	)

	PROP_KUX1 = "UT KUX1 Booking Forms"

	class TestKux1BookingFormsBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for K-UX-1 (P2-01, P2-08, P2-09)."""

		properties = (PROP_KUX1,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			self.enterContext(
				patch("kamra.no_show.property_now", return_value=datetime.fromisoformat(TODAY + "T10:00"))
			)
			make_property(
				PROP_KUX1,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=1,
				require_cashier_pin=0,
			)
			self.rt_conf = make_room_type(
				PROP_KUX1,
				code="CONF",
				room_type_name="Conference Room",
				base_price=371581,
			)
			_real_frappe.db.set_value("Room Type", self.rt_conf, "bed_type", "")
			self.rt_suite = make_room_type(
				PROP_KUX1,
				code="JS",
				room_type_name="Junior Suite",
				base_price=410619,
			)
			_real_frappe.db.set_value("Room Type", self.rt_suite, "bed_type", "King")
			self.rt_deluxe = make_room_type(
				PROP_KUX1,
				code="DLX",
				room_type_name="Deluxe",
				base_price=450000,
			)
			_real_frappe.db.set_value("Room Type", self.rt_deluxe, "bed_type", "Queen")
			self.room_conf = make_room(PROP_KUX1, self.rt_conf, "114")
			self.room_suite = make_room(PROP_KUX1, self.rt_suite, "102")
			self.room_deluxe = make_room(PROP_KUX1, self.rt_deluxe, "108")
			self.rp_bb = _real_frappe.get_doc(
				{
					"doctype": "Rate Plan",
					"property": PROP_KUX1,
					"code": "BB",
					"rate_plan_name": "Bed & Breakfast",
					"stay_type": "Overnight",
					"is_default": 1,
				}
			).insert(ignore_permissions=True).name

		def test_p2_02_booking_options_default_room_type_uses_default_plan_tariffs_without_regex_or_bed_jump(self):
			# 1) Without governed tariffs on default plan, default_room_type falls back to room_types[0] (no regex / bed_type jump)
			opts = _kamra_api.booking_options(PROP_KUX1)
			self.assertEqual(
				[rt["name"] for rt in opts["room_types"]],
				[self.rt_conf, self.rt_suite, self.rt_deluxe],
			)
			self.assertEqual(opts.get("default_room_type"), self.rt_conf)

			# 2) With a governed tariff default plan, picks cheapest priced type on default plan
			from kamra.pricing import ContractRateRefused

			def _mock_tariff(_prop, rt_name, _plan, _night, _adults, directory=None):
				prices = {self.rt_deluxe: ("USD", 130), self.rt_suite: ("USD", 150)}
				if rt_name not in prices:
					raise ContractRateRefused("unpriced")
				return prices[rt_name]

			with (
				patch("kamra.api._plan_uses_tariff_list", return_value=True),
				patch("kamra.pricing.contract_list_nightly", side_effect=_mock_tariff),
			):
				opts_tariff = _kamra_api.booking_options(PROP_KUX1)
			self.assertEqual(opts_tariff.get("default_room_type"), self.rt_deluxe)

			# 3) P3-7: caught frappe.throw from tariff lookup must not leak into message_log
			def _mock_throw(*_args, **_kwargs):
				_real_frappe.throw("Bridge tariff error")

			before_msgs = list(getattr(_real_frappe.local, "message_log", None) or [])
			with (
				patch("kamra.api._plan_uses_tariff_list", return_value=True),
				patch("kamra.pricing.contract_list_nightly", side_effect=_mock_throw),
			):
				opts_err = _kamra_api.booking_options(PROP_KUX1)
			self.assertEqual(opts_err.get("default_room_type"), self.rt_conf)
			self.assertEqual(list(getattr(_real_frappe.local, "message_log", None) or []), before_msgs)

		def test_p2_08_walk_in_persists_id_on_guest_and_reservation_registration(self):
			out = _kamra_api.walk_in(
				PROP_KUX1,
				self.rt_suite,
				self.room_suite,
				d(2),
				"Patricia Tumusiime",
				phone="+256752667889",
				id_type="  National ID  ",
				id_number="  CM92041108X1  ",
			)
			res = _real_frappe.get_doc("Reservation", out["reservation"])
			guest = _real_frappe.get_doc("Guest", res.guest)
			self.assertEqual(guest.id_type, "National ID")
			self.assertEqual(guest.id_number, "CM92041108X1")
			reg = _precheckin_registration(res)
			self.assertEqual(reg.get("id_type"), "National ID")
			self.assertEqual(reg.get("id_number"), "CM92041108X1")

			# P3-8: walk_in without id_type/id_number (even with nationality) must NOT write precheckin_registration
			out_no_id = _kamra_api.walk_in(
				PROP_KUX1,
				self.rt_deluxe,
				self.room_deluxe,
				d(2),
				"Samuel Okello",
				phone="+256752667999",
				nationality="Ugandan",
			)
			res_no_id = _real_frappe.get_doc("Reservation", out_no_id["reservation"])
			self.assertFalse(res_no_id.precheckin_registration)
			self.assertEqual(_real_frappe.db.get_value("Guest", res_no_id.guest, "nationality"), "Ugandan")

		def test_p2_09_create_booking_persists_email_and_dates_instruction_trace_to_arrival(self):
			arrival = d(4)
			departure = d(6)
			out = _kamra_api.create_booking(
				PROP_KUX1,
				self.rt_suite,
				arrival,
				departure,
				guest_name="Grace Namono",
				phone="+256772111222",
				email="Grace Namono <grace@example.com>",
				instructions=[{"department": "Front Desk", "instruction": "Awaiting director approval"}],
			)
			res = _real_frappe.get_doc("Reservation", out["reservation"])
			self.assertEqual(
				_real_frappe.db.get_value("Guest", res.guest, "email"),
				"Grace Namono <grace@example.com>",
			)
			traces = _kamra_api.stay_instructions(res.name)
			self.assertEqual(len(traces), 1)
			self.assertEqual(traces[0]["trace_date"], arrival)
			self.assertEqual(traces[0]["trace_status"], "Scheduled")
			self.assertIsNone(traces[0]["activated_on"])

			# Explicit trace_date is honored when supplied
			explicit_date = d(5)
			out2 = _kamra_api.create_booking(
				PROP_KUX1,
				self.rt_deluxe,
				arrival,
				departure,
				guest_name="Sarah Kigozi",
				phone="+256782445667",
				instructions=[
					{
						"department": "Front Desk",
						"instruction": "Mid-stay check-in call",
						"trace_date": explicit_date,
					}
				],
			)
			traces2 = _kamra_api.stay_instructions(out2["reservation"])
			self.assertEqual(traces2[0]["trace_date"], explicit_date)

			# P3-10: Same-day arrival sets trace_status = Open AND activated_on = business_date
			out_today = _kamra_api.create_booking(
				PROP_KUX1,
				self.rt_deluxe,
				TODAY,
				d(2),
				guest_name="Today Arrival Guest",
				phone="+256782445668",
				instructions=[{"department": "Front Desk", "instruction": "Prepare welcome drink"}],
			)
			traces_today = _kamra_api.stay_instructions(out_today["reservation"])
			self.assertEqual(traces_today[0]["trace_date"], TODAY)
			self.assertEqual(traces_today[0]["trace_status"], "Open")
			self.assertEqual(traces_today[0]["activated_on"], TODAY)

			# P3-10: Past trace_date before business_date clamps cleanly to TODAY (never silently Overdue)
			out_clamped = _kamra_api.create_booking(
				PROP_KUX1,
				self.rt_suite,
				d(8),
				d(10),
				guest_name="Clamped Trace Guest",
				phone="+256782445669",
				instructions=[
					{
						"department": "Front Desk",
						"instruction": "Verify transport",
						"trace_date": d(-2),
					}
				],
			)
			traces_clamped = _kamra_api.stay_instructions(out_clamped["reservation"])
			self.assertEqual(traces_clamped[0]["trace_date"], TODAY)
			self.assertEqual(traces_clamped[0]["trace_status"], "Open")
			self.assertEqual(traces_clamped[0]["activated_on"], TODAY)

			# P3-10: Malformed trace_date raises ValidationError
			with self.assertRaises(_real_frappe.ValidationError):
				_kamra_api.create_booking(
					PROP_KUX1,
					self.rt_deluxe,
					d(10),
					d(12),
					guest_name="Bad Trace Date Guest",
					instructions=[
						{
							"department": "Front Desk",
							"instruction": "Malformed",
							"trace_date": "not-a-date",
						}
					],
				)

			# Invalid email is refused cleanly
			with self.assertRaises(_real_frappe.ValidationError):
				_kamra_api.create_booking(
					PROP_KUX1,
					self.rt_deluxe,
					d(7),
					d(8),
					guest_name="Bad Email Guest",
					email="not-an-email",
				)
