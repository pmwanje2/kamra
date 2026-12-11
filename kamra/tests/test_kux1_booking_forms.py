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
from datetime import datetime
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

	def _run_booking_options(self, room_types, plans, *, default_plan_name=None, tariff_items=None):
		def get_all(doctype, filters=None, fields=None, order_by=None, pluck=None, limit=None):
			if doctype == "Rate Plan":
				return [_AttrDict(p) for p in plans]
			if doctype == "Room Type":
				return [_AttrDict(rt) for rt in room_types]
			return []

		meta = SimpleNamespace(has_field=lambda field: field in ("custom_tariff_price_list", "currency", "bed_type"))
		frappe_stub = SimpleNamespace(
			ValidationError=_ValidationError,
			_=lambda s: s,
			session=SimpleNamespace(user="desk@hotel.test"),
			get_meta=lambda dt: meta,
			get_all=get_all,
			db=SimpleNamespace(has_column=lambda dt, col: True),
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
		if tariff_items is not None:
			class _Refused(Exception):
				pass

			pricing_mod.ContractRateRefused = _Refused

			def _contract_list_nightly(prop, rt_name, plan_name, night, adults, directory=None):
				if rt_name not in tariff_items:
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

		ns = {
			"frappe": frappe_stub,
			"_": lambda s: s,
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
			("_is_non_sleeping_room_type", "_default_booking_room_type", "booking_options"),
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
			return ns["booking_options"]("Tankhill Inn")

	def test_p2_01_default_room_type_skips_cheaper_conference_room(self):
		"""P2-01: Cheaper Conference Room stays first in room_types (#549), but default_room_type picks sleeping type."""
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
		plans = [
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
		out = self._run_booking_options(room_types, plans, default_plan_name="THI-BB")
		# #549 order invariant preserved
		self.assertEqual([rt["name"] for rt in out["room_types"]], ["THI-CONF", "THI-JS", "THI-DLX"])
		# P2-01: default_room_type must pick the sleeping room type, not Conference Room
		self.assertEqual(out.get("default_room_type"), "THI-JS")

	def test_p2_01_default_room_type_uses_default_plan_tariff_and_keeps_normal_fallback(self):
		"""P2-01: Uses default plan's tariffed sleeping room types when available, else cheapest sleeping type."""
		room_types = [
			{
				"name": "THI-CONF",
				"room_type_code": "CONF",
				"room_type_name": "Conference Room",
				"base_price": 300000,
				"adults_capacity": 30,
				"children_capacity": 0,
				"room_category": "Private",
				"bed_type": "",
				"max_extra_beds": 0,
			},
			{
				"name": "THI-UNPRICED",
				"room_type_code": "UNP",
				"room_type_name": "Garden Cottage",
				"base_price": 350000,
				"adults_capacity": 2,
				"children_capacity": 0,
				"room_category": "Villa",
				"bed_type": "King",
				"max_extra_beds": 0,
			},
			{
				"name": "THI-DLX",
				"room_type_code": "DLX",
				"room_type_name": "Deluxe",
				"base_price": 500000,
				"adults_capacity": 2,
				"children_capacity": 0,
				"room_category": "Private",
				"bed_type": "Queen",
				"max_extra_beds": 0,
			},
			{
				"name": "THI-JS",
				"room_type_code": "JS",
				"room_type_name": "Junior Suite",
				"base_price": 410000,
				"adults_capacity": 2,
				"children_capacity": 1,
				"room_category": "Private",
				"bed_type": "King",
				"max_extra_beds": 0,
			},
		]
		plans = [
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
		# Deluxe is cheaper on the default plan tariff (130 USD) than Junior Suite (150 USD),
		# and Garden Cottage has no tariff on the default plan.
		out = self._run_booking_options(
			room_types,
			plans,
			default_plan_name="THI-BB",
			tariff_items={"THI-CONF": ("USD", 100), "THI-DLX": ("USD", 130), "THI-JS": ("USD", 150)},
		)
		self.assertEqual(out.get("default_room_type"), "THI-DLX")

		# Normal hotel with only sleeping room types (no bed_type set, no tariffs) falls back cleanly
		simple = [
			{
				"name": "PROP-ALP",
				"room_type_code": "ALP",
				"room_type_name": "Alpha",
				"base_price": 1000,
				"adults_capacity": 2,
				"children_capacity": 0,
				"room_category": "Private",
				"bed_type": "",
				"max_extra_beds": 0,
			},
			{
				"name": "PROP-DLX",
				"room_type_code": "DLX",
				"room_type_name": "Deluxe",
				"base_price": 2500,
				"adults_capacity": 2,
				"children_capacity": 0,
				"room_category": "Private",
				"bed_type": "",
				"max_extra_beds": 0,
			},
		]
		out_simple = self._run_booking_options(simple, [], default_plan_name=None)
		self.assertEqual(out_simple.get("default_room_type"), "PROP-ALP")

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
				guest_updates.append((name, field, value))
			elif doctype == "Reservation":
				res_updates.append((name, field, value))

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
				guest_updates[-1],
				("GUEST-WI-1", {"id_type": "National ID", "id_number": "CM92041108X1"}, None),
			)
			res_reg = [v for name, field, v in res_updates if name == "RES-WI-1" and field == "precheckin_registration"]
			self.assertTrue(res_reg, "walk_in must persist ID details into Reservation.precheckin_registration")
			self.assertEqual(
				json.loads(res_reg[-1]),
				{"id_type": "National ID", "id_number": "CM92041108X1"},
			)
			self.assertIn(("RES-WI-1", "guest_ids", "done"), recorded_steps)

			# 2) Country-specific normalization (Aadhaar masking)
			guest_updates.clear()
			res_updates.clear()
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
				guest_updates[-1],
				("GUEST-WI-1", {"id_type": "Aadhaar", "id_number": "••••••••9012"}, None),
			)
			res_reg_masked = [
				v for name, field, v in res_updates if name == "RES-WI-1" and field == "precheckin_registration"
			]
			self.assertTrue(res_reg_masked)
			self.assertEqual(json.loads(res_reg_masked[-1])["id_number"], "••••••••9012")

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

		def test_p2_01_booking_options_default_room_type_skips_conference_room(self):
			opts = _kamra_api.booking_options(PROP_KUX1)
			self.assertEqual(
				[rt["name"] for rt in opts["room_types"]],
				[self.rt_conf, self.rt_suite, self.rt_deluxe],
			)
			self.assertEqual(opts.get("default_room_type"), self.rt_suite)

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
				email="grace@example.com",
				instructions=[{"department": "Front Desk", "instruction": "Awaiting director approval"}],
			)
			res = _real_frappe.get_doc("Reservation", out["reservation"])
			self.assertEqual(
				_real_frappe.db.get_value("Guest", res.guest, "email"),
				"grace@example.com",
			)
			traces = _kamra_api.stay_instructions(res.name)
			self.assertEqual(len(traces), 1)
			self.assertEqual(traces[0]["trace_date"], arrival)
			self.assertEqual(traces[0]["trace_status"], "Scheduled")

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
