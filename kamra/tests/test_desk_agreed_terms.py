"""RED->GREEN tests for Kamra PR K-DESK-AGREED: P1-01 (persist desk_agreed) & P2-03 (read-only agreed_* fields).

Covers §9.1, §9.2, and §9.4 of the Custom Rates & Multi-Currency blueprint:
- Desk lowers a published contract room (e.g. UGX 629,768 -> EUR 100.00 excl. @ 4,545.45):
  - Keeps discount route (fixed_rate=0, agreed_rate=published, per-night discounts).
  - Persists contract_tariff["desk_agreed"] with currency, amount, basis, home_amount,
    fx_rate, fx_date, fx_source, reason_code, note, set_by, set_at.
  - Does NOT write "agreed_override" on the desk-discount branch.
  - Populates the 5 read-only Reservation fields: agreed_currency, agreed_amount,
    agreed_basis, agreed_fx_rate, agreed_fx_date.
  - Never touches SiteOps custom_tariff_currency / custom_fx_rate / custom_fx_date.
- Manager books a fixed rate (USD 130.00 gross @ 4,198.45):
  - Populates all 5 agreed_* fields from agreed_override.
  - Never touches custom_tariff_*.
- Reservation schema defines all 5 read-only agreed_* fields; NONE of them are added to
  PRICE_DETERMINATION_GUARDED_FIELDS / PRICE_DETERMINATION_FIELDS.
- Contract re-lock / date reprice / FX relock preserve desk_agreed; explicit manual
  rate override or explicit discount wipe supersedes/clears desk_agreed.

Runs both siteless (`python3 -m unittest kamra.tests.test_desk_agreed_terms`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import ast
import json
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness

ROOT = Path(__file__).resolve().parents[2]
RESERVATION_JSON = ROOT / "kamra" / "kamra" / "doctype" / "reservation" / "reservation.json"

AGREED_FIELD_NAMES = (
	"agreed_currency",
	"agreed_amount",
	"agreed_basis",
	"agreed_fx_rate",
	"agreed_fx_date",
)

DESK_AGREED_REQUIRED_KEYS = {
	"currency",
	"amount",
	"basis",
	"home_amount",
	"fx_rate",
	"fx_date",
	"fx_source",
	"reason_code",
	"note",
	"set_by",
	"set_at",
}


class TestDeskAgreedTermsSiteless(RateMatrixHarness):
	modules = (
		"kamra.settings",
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.pricing",
		"kamra.fixed_rate",
	)

	def extra_modules(self):
		self.can_set_rate_flag = False
		self.discount_calls: list[dict] = []

		erp_bridge = ModuleType("kamra.erp_bridge")
		erp_bridge.erp_determines_tax = lambda: False
		erp_bridge.is_bridge_active = lambda: False
		erp_bridge.get_bridge_script = lambda method: None
		erp_bridge.bridge_call = self.bridge_call

		api_stub = ModuleType("kamra.api")
		api_stub.agent_channel = lambda: None
		api_stub._can_set_rate = lambda: bool(self.can_set_rate_flag)
		api_stub.desk_limit_pct = lambda prop: 30.0
		api_stub.agreed_rate_reason_categories = lambda prop: ["Rate Change", "Discount"]
		api_stub.rate_plan_discount_eligible = lambda plan, require=False: True

		def _fake_set_discount_inputs(doc, disc, reason_code, fixed_rate, **kwargs):
			self.discount_calls.append(
				{"doc": doc, "disc": disc, "reason_code": reason_code, "fixed_rate": fixed_rate, **kwargs}
			)
			doc.discount_reason = reason_code
			doc.flags.kamra_reservation_discount = True

		api_stub._set_discount_inputs = _fake_set_discount_inputs
		api_stub._verify_discount_supervisor = (
			lambda prop, supervisor, pin, amount_home=0.0, requester=None: self.authz.verify_supervisor(
				prop, supervisor, pin, requester=requester
			)
		)

		ledger_stub = ModuleType("kamra.ledger")
		ledger_stub.ensure_default_reason_codes = lambda: None
		ledger_stub.list_exchange_rates = lambda prop: {
			"business_date": "2026-12-10",
			"posting_rates": [
				{"currency": "EUR", "rate": 4545.45, "status": "Available", "date": "2026-12-10"},
				{"currency": "USD", "rate": 4198.45, "status": "Available", "date": "2026-12-10"},
			],
		}

		packages_stub = ModuleType("kamra.packages")
		packages_stub.meal_element_package = lambda doc, prop: None
		packages_stub.split_package_night = lambda *args, **kwargs: {"elements": [], "room_net": Decimal(0)}

		self._extra_stubs = {
			"kamra.erp_bridge": erp_bridge,
			"kamra.api": api_stub,
			"kamra.ledger": ledger_stub,
			"kamra.packages": packages_stub,
		}
		return self._extra_stubs

	def load(self, name):
		for key, mod in getattr(self, "_extra_stubs", {}).items():
			if key.startswith("kamra.") and key.count(".") == 1:
				setattr(kamra, key.split(".", 1)[1], mod)
		mod = super().load(name)
		if name.startswith("kamra.") and name.count(".") == 1:
			setattr(kamra, name.split(".", 1)[1], mod)
		return mod

	def setUp(self):
		super().setUp()
		for attr, mod in (
			("settings", self.settings),
			("authz", self.authz),
			("approval_policy", self.approval_policy),
			("pricing", self.pricing),
			("fixed_rate", self.fixed_rate),
			("erp_bridge", self._extra_stubs["kamra.erp_bridge"]),
			("api", self._extra_stubs["kamra.api"]),
			("ledger", self._extra_stubs["kamra.ledger"]),
			("packages", self._extra_stubs["kamra.packages"]),
		):
			p = patch.object(kamra, attr, mod, create=True)
			p.start()
			self.addCleanup(p.stop)

		self.prop = "Tankhill Inn"
		self.add(
			"Property",
			self.prop,
			property_name=self.prop,
			currency="UGX",
			business_date="2026-12-10",
			rates_include_tax=0,
			gst_rate_low=0,
			gst_rate_high=0,
		)
		self.rt = "STD"
		self.add("Room Type", self.rt, property=self.prop, base_price=629768)
		self.plan = "BAR-UGX"
		self.add(
			"Rate Plan",
			self.plan,
			property=self.prop,
			code="BAR",
			rate_plan_name="BAR UGX",
			currency="UGX",
			modifier_type="Percent",
			modifier_value=0,
			discount_eligible=1,
			fx_lock_policy="Fixed at Check In",
		)
		self.frappe.session.user = "desk@tankhill.local"

	def test_reservation_schema_defines_five_readonly_agreed_fields(self):
		schema = json.loads(RESERVATION_JSON.read_text(encoding="utf-8"))
		field_order = schema["field_order"]
		by_name = {f["fieldname"]: f for f in schema["fields"]}

		for fname in AGREED_FIELD_NAMES:
			self.assertIn(fname, field_order, f"{fname} missing from field_order")
			self.assertIn(fname, by_name, f"{fname} missing from fields")
			self.assertEqual(by_name[fname].get("read_only"), 1, f"{fname} must be read_only: 1")

		self.assertEqual(by_name["agreed_currency"]["fieldtype"], "Link")
		self.assertEqual(by_name["agreed_currency"].get("options"), "Currency")

		self.assertEqual(by_name["agreed_amount"]["fieldtype"], "Currency")
		self.assertEqual(by_name["agreed_amount"].get("options"), "agreed_currency")

		self.assertEqual(by_name["agreed_basis"]["fieldtype"], "Select")
		self.assertEqual(by_name["agreed_basis"].get("options"), "\ngross\nnet")

		self.assertEqual(by_name["agreed_fx_rate"]["fieldtype"], "Float")
		self.assertEqual(str(by_name["agreed_fx_rate"].get("precision")), "9")

		self.assertEqual(by_name["agreed_fx_date"]["fieldtype"], "Date")

	def test_agreed_fields_not_in_price_determination_guarded_fields(self):
		guarded = {name for name, _kind in self.pricing.PRICE_DETERMINATION_GUARDED_FIELDS}
		all_price_fields = set(self.pricing.PRICE_DETERMINATION_FIELDS)
		for fname in AGREED_FIELD_NAMES:
			self.assertNotIn(fname, guarded)
			self.assertNotIn(fname, all_price_fields)

	def test_desk_lower_persists_desk_agreed_and_agreed_fields_without_custom_tariff(self):
		self.can_set_rate_flag = False
		doc = Doc(
			doctype="Reservation",
			property=self.prop,
			room_type=self.rt,
			rate_plan=self.plan,
			check_in_date="2026-12-11",
			check_out_date="2026-12-13",
			company=None,
			flags=SimpleNamespace(),
		)
		plan = {
			"currency": "EUR",
			"amount": 100.0,
			"basis": "net",
			"fx_rate": 4545.45,
			"fx_date": "2026-12-10",
			"fx_source": "CE-EUR-2026-12-10",
			"home_currency": "UGX",
			"policy_state": None,
			"cut_pct": 27.82,
			"raise_pct": 0.0,
			"raise_limit_pct": 0.0,
			"nightly": [
				{"date": "2026-12-11", "entry": 454545.0, "published": 629768.0},
				{"date": "2026-12-12", "entry": 454545.0, "published": 629768.0},
			],
		}
		card = {
			"tariff": {"currency": "UGX", "nightly": 629768, "fx_rate": 1, "agreed_rate": 629768},
			"published_agreed_rate": 629768.0,
		}

		terms = self.fixed_rate.stamp(doc, plan, card, "RATE-PROMO", "Corporate quote")

		# Discount route preserved
		self.assertEqual(doc.fixed_rate, 0)
		self.assertEqual(doc.agreed_rate, 629768.0)
		self.assertEqual(len(self.discount_calls), 1)
		self.assertEqual(self.discount_calls[0]["reason_code"], "RATE-PROMO")

		# P1-01: desk_agreed persisted alongside tariff snapshot, without agreed_override
		self.assertIsInstance(doc.contract_tariff, dict)
		self.assertIn("desk_agreed", doc.contract_tariff)
		self.assertNotIn("agreed_override", doc.contract_tariff)
		self.assertEqual(doc.contract_tariff["tariff"], card["tariff"])
		desk_agreed = doc.contract_tariff["desk_agreed"]
		self.assertTrue(DESK_AGREED_REQUIRED_KEYS <= set(desk_agreed.keys()))
		self.assertEqual(desk_agreed["currency"], "EUR")
		self.assertEqual(desk_agreed["amount"], 100.0)
		self.assertEqual(desk_agreed["basis"], "net")
		self.assertEqual(desk_agreed["home_amount"], 454545.0)
		self.assertEqual(desk_agreed["fx_rate"], 4545.45)
		self.assertEqual(desk_agreed["fx_date"], "2026-12-10")
		self.assertEqual(desk_agreed["fx_source"], "CE-EUR-2026-12-10")
		self.assertEqual(desk_agreed["reason_code"], "RATE-PROMO")
		self.assertEqual(desk_agreed["note"], "Corporate quote")
		self.assertEqual(desk_agreed["set_by"], "desk@tankhill.local")
		self.assertTrue(desk_agreed["set_at"])
		self.assertEqual(desk_agreed, terms)

		# P2-03: 5 read-only agreed_* fields populated; custom_tariff_* untouched
		self.assertEqual(doc.agreed_currency, "EUR")
		self.assertEqual(doc.agreed_amount, 100.0)
		self.assertEqual(doc.agreed_basis, "net")
		self.assertEqual(doc.agreed_fx_rate, 4545.45)
		self.assertEqual(doc.agreed_fx_date, "2026-12-10")
		self.assertIsNone(doc.get("custom_tariff_currency"))
		self.assertIsNone(doc.get("custom_fx_rate"))
		self.assertIsNone(doc.get("custom_fx_date"))

	def test_manager_fixed_rate_populates_agreed_fields_from_agreed_override(self):
		self.can_set_rate_flag = True
		self.frappe.session.user = "gm@tankhill.local"
		doc = Doc(
			doctype="Reservation",
			property=self.prop,
			room_type=self.rt,
			rate_plan=self.plan,
			check_in_date="2026-12-11",
			check_out_date="2026-12-13",
			company=None,
			flags=SimpleNamespace(),
		)
		plan = {
			"currency": "USD",
			"amount": 130.0,
			"basis": "gross",
			"fx_rate": 4198.45,
			"fx_date": "2026-12-10",
			"fx_source": "CE-USD-2026-12-10",
			"home_currency": "UGX",
			"policy_state": None,
			"cut_pct": 13.33,
			"raise_pct": 0.0,
			"raise_limit_pct": 0.0,
			"nightly": [
				{"date": "2026-12-11", "entry": 545799.0, "published": 629768.0},
				{"date": "2026-12-12", "entry": 545799.0, "published": 629768.0},
			],
		}
		card = {
			"tariff": {"currency": "UGX", "nightly": 629768, "fx_rate": 1, "agreed_rate": 629768},
			"published_agreed_rate": 629768.0,
		}

		self.fixed_rate.stamp(doc, plan, card, "RATE-MGR", "GM fixed USD")

		self.assertEqual(doc.fixed_rate, 1)
		self.assertEqual(doc.agreed_rate, 545799.0)
		self.assertIn("agreed_override", doc.contract_tariff)
		self.assertNotIn("desk_agreed", doc.contract_tariff)

		# P2-03: 5 read-only agreed_* fields populated; custom_tariff_* untouched
		self.assertEqual(doc.agreed_currency, "USD")
		self.assertEqual(doc.agreed_amount, 130.0)
		self.assertEqual(doc.agreed_basis, "gross")
		self.assertEqual(doc.agreed_fx_rate, 4198.45)
		self.assertEqual(doc.agreed_fx_date, "2026-12-10")
		self.assertIsNone(doc.get("custom_tariff_currency"))
		self.assertIsNone(doc.get("custom_fx_rate"))
		self.assertIsNone(doc.get("custom_fx_date"))

	def test_format_fixed_rate_memo_supports_desk_agreed(self):
		ct = {"desk_agreed": {"currency": "EUR", "amount": 100.0, "fx_rate": 4545.45}}
		self.assertEqual(
			self.fixed_rate.format_fixed_rate_memo(ct, "UGX"),
			"Quoted EUR 100.00 @ 4,545.45",
		)

	def test_contract_date_reprice_and_fx_relock_preserve_desk_agreed(self):
		desk_agreed = {
			"currency": "EUR",
			"amount": 100.0,
			"basis": "net",
			"home_amount": 454545.0,
			"fx_rate": 4545.45,
			"fx_date": "2026-12-10",
			"fx_source": "CE-EUR",
			"reason_code": "RATE-PROMO",
			"note": "Stay terms",
			"set_by": "desk@tankhill.local",
			"set_at": "2026-12-10 10:00:00",
		}
		# 1. contract_tariff_for_new_dates preserves desk_agreed when night 3 has a different tariff
		res_ext = Doc(
			doctype="Reservation",
			name="RES-EXT-1",
			property=self.prop,
			room_type=self.rt,
			rate_plan=self.plan,
			adults=2,
			children=0,
			auto_price=1,
			fixed_rate=0,
			agreed_rate=629768.0,
			check_in_date="2026-12-11",
			check_out_date="2026-12-14",
			contract_tariff={
				"tariff": {"currency": "UGX", "nightly": 629768.0, "fx_rate": 1, "fx_date": "2026-12-10"},
				"agreed_rate": 629768.0,
				"company": None,
				"desk_agreed": desk_agreed,
			},
			flags=SimpleNamespace(),
		)
		with patch.object(
			self.pricing,
			"contract_rate",
			return_value=(
				800000.0,
				{
					"currency": "UGX",
					"nightly": 800000.0,
					"fx_rate": 1,
					"nights": [{"date": "2026-12-13", "nightly": 800000.0, "agreed_rate": 800000.0}],
				},
			),
		):
			updated = self.pricing.contract_tariff_for_new_dates(res_ext, "2026-12-11", "2026-12-13")
		self.assertIsNotNone(updated)
		self.assertEqual(updated.get("desk_agreed"), desk_agreed)

		# 2. relock_contract_fx_at_check_in preserves desk_agreed
		usd_plan = "BAR-USD"
		self.add(
			"Rate Plan",
			usd_plan,
			property=self.prop,
			code="BAR-USD",
			rate_plan_name="BAR USD",
			currency="USD",
			modifier_type="Percent",
			modifier_value=0,
			discount_eligible=1,
			fx_lock_policy="Fixed at Check In",
			rounding_step=0,
			rounding_mode="Nearest",
		)
		res_fx = Doc(
			doctype="Reservation",
			name="RES-FX-1",
			property=self.prop,
			room_type=self.rt,
			rate_plan=usd_plan,
			auto_price=1,
			fixed_rate=0,
			agreed_rate=629768.0,
			contract_tariff={
				"tariff": {
					"currency": "USD",
					"property_currency": "UGX",
					"nightly": 150.0,
					"fx_rate": 4198.45,
					"fx_date": "2026-12-09",
				},
				"agreed_rate": 629768.0,
				"fx_lock_policy": "Fixed at Check In",
				"desk_agreed": desk_agreed,
			},
			flags=SimpleNamespace(),
		)
		with patch.object(
			self.pricing, "posting_fx_rate", return_value=(Decimal("4250.00"), "2026-12-10")
		):
			relocked = self.pricing.relock_contract_fx_at_check_in(res_fx)
		self.assertTrue(relocked)
		self.assertEqual(res_fx.contract_tariff.get("desk_agreed"), desk_agreed)

	def test_capture_contract_tariff_syncs_agreed_fields_on_relock_channel_and_forgery(self):
		"""P2-2 & P3-6 siteless: capture_contract_tariff must always sync/clear agreed_* from contract_tariff."""
		res_path = ROOT / "kamra" / "kamra" / "doctype" / "reservation" / "reservation.py"
		tree = ast.parse(res_path.read_text(encoding="utf-8"))
		wanted_methods = {"capture_contract_tariff", "_capture_contract_tariff", "sync_agreed_fields"}
		cls_nodes = []
		for node in tree.body:
			if isinstance(node, ast.ClassDef) and node.name == "Reservation":
				methods = [
					item
					for item in node.body
					if isinstance(item, ast.FunctionDef) and item.name in wanted_methods
				]
				cls_nodes.append(
					ast.ClassDef(
						name="Reservation",
						bases=[],
						keywords=[],
						body=methods,
						decorator_list=[],
					)
				)
		ns = {
			"frappe": self.frappe,
			"_": lambda s: s,
			"cint": lambda v: int(float(v or 0)),
			"flt": lambda v: float(v or 0.0),
		}
		exec(compile(ast.fix_missing_locations(ast.Module(body=cls_nodes, type_ignores=[])), str(res_path), "exec"), ns)
		ResCls = ns["Reservation"]

		def _make_stub(before_snap, current_snap, *, flags=None, is_new=False, forged=None):
			stub = ResCls()
			stub._is_new = is_new
			stub._before = Doc(contract_tariff=before_snap, check_in_date="2026-12-11", check_out_date="2026-12-13", agreed_rate=629768.0) if not is_new else None
			stub.contract_tariff = current_snap
			stub.auto_price = 1
			stub.group_booking = None
			stub.agreed_rate = 629768.0
			stub.agreed_currency = (forged or {}).get("agreed_currency")
			stub.agreed_amount = (forged or {}).get("agreed_amount", 0)
			stub.agreed_basis = (forged or {}).get("agreed_basis")
			stub.agreed_fx_rate = (forged or {}).get("agreed_fx_rate", 0)
			stub.agreed_fx_date = (forged or {}).get("agreed_fx_date")
			stub.flags = Doc(**(flags or {}))
			stub.is_new = lambda: stub._is_new
			stub.get_doc_before_save = lambda: stub._before
			stub.get = lambda key, default=None: getattr(stub, key, default)
			stub.reprice_contract_nights = lambda *a, **kw: None
			return stub

		stale = {
			"agreed_currency": "EUR",
			"agreed_amount": 100.0,
			"agreed_basis": "net",
			"agreed_fx_rate": 4545.45,
			"agreed_fx_date": "2026-12-10",
		}
		# 1. Room move destination relock (kamra_contract_relocked) drops desk_agreed -> clears agreed_*
		moved = _make_stub(
			{"tariff": {"currency": "UGX", "nightly": 629768}, "desk_agreed": {"currency": "EUR", "amount": 100.0}},
			{"tariff": {"currency": "UGX", "nightly": 800000}, "agreed_rate": 800000},
			flags={"kamra_contract_relocked": True},
			forged=stale,
		)
		moved.capture_contract_tariff()
		self.assertIsNone(moved.agreed_currency)
		self.assertEqual(moved.agreed_amount, 0)
		self.assertIsNone(moved.agreed_basis)
		self.assertEqual(moved.agreed_fx_rate, 0)
		self.assertIsNone(moved.agreed_fx_date)

		# 2. OTA channel re-stamp (kamra_channel_tariff) without desk_agreed/agreed_override -> clears agreed_*
		ota = _make_stub(
			{"tariff": {"currency": "UGX", "nightly": 629768}, "desk_agreed": {"currency": "EUR", "amount": 100.0}},
			{"tariff": {"currency": "USD", "nightly": 150, "source": "channel"}, "agreed_rate": 629768},
			flags={"kamra_channel_tariff": True},
			forged=stale,
		)
		ota.capture_contract_tariff()
		self.assertIsNone(ota.agreed_currency)
		self.assertEqual(ota.agreed_amount, 0)

		# 3. P3-6: Plain save forging agreed_* on a non-agreed stay -> cleared
		forged_plain = _make_stub(
			{"tariff": {"currency": "UGX", "nightly": 629768}, "agreed_rate": 629768},
			{"tariff": {"currency": "UGX", "nightly": 629768}, "agreed_rate": 629768},
			forged={"agreed_currency": "USD", "agreed_amount": 1.0, "agreed_basis": "net", "agreed_fx_rate": 100.0, "agreed_fx_date": "2026-12-10"},
		)
		forged_plain.capture_contract_tariff()
		self.assertIsNone(forged_plain.agreed_currency)
		self.assertEqual(forged_plain.agreed_amount, 0)

		# 4. P3-6: Plain save forging agreed_* on a desk-agreed stay -> reverted to persisted desk_agreed
		real_terms = {
			"currency": "EUR",
			"amount": 100.0,
			"basis": "net",
			"fx_rate": 4545.45,
			"fx_date": "2026-12-10",
		}
		forged_existing = _make_stub(
			{"tariff": {"currency": "UGX", "nightly": 629768}, "desk_agreed": real_terms},
			{"tariff": {"currency": "UGX", "nightly": 629768}, "desk_agreed": {"currency": "USD", "amount": 1.0}},
			forged={"agreed_currency": "USD", "agreed_amount": 1.0, "agreed_basis": "gross", "agreed_fx_rate": 99.0, "agreed_fx_date": "2026-01-01"},
		)
		forged_existing.capture_contract_tariff()
		self.assertEqual(forged_existing.agreed_currency, "EUR")
		self.assertEqual(forged_existing.agreed_amount, 100.0)
		self.assertEqual(forged_existing.agreed_basis, "net")
		self.assertEqual(forged_existing.agreed_fx_rate, 4545.45)
		self.assertEqual(forged_existing.agreed_fx_date, "2026-12-10")


try:
	import frappe as _real_frappe

	from kamra import api as _kamra_api
	from kamra import channel_manager as _kamra_channel_manager
	from kamra import folio as _kamra_folio
	from kamra import pricing as _kamra_pricing
	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		ensure_user,
		make_property,
		make_room,
		make_room_type,
	)
	from kamra.tests.test_agreed_rate import DESK, GM, set_setting
except ImportError:
	_real_frappe = None


if _real_frappe is not None:
	PROP_TERMS = "UT Desk Agreed Terms"

	class TestDeskAgreedTermsBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for P1-01 & P2-03."""

		properties = (PROP_TERMS,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			make_property(
				PROP_TERMS,
				country="Uganda",
				currency="UGX",
				business_date=d(0),
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=0,
			)
			self.rt = make_room_type(PROP_TERMS, base_price=629768)
			self.room = make_room(PROP_TERMS, self.rt, "301")
			self.plan = _real_frappe.get_doc(
				{
					"doctype": "Rate Plan",
					"property": PROP_TERMS,
					"code": "BAR-TERMS",
					"rate_plan_name": "BAR Terms",
					"modifier_type": "Percent",
					"modifier_value": 0,
					"discount_eligible": 1,
				}
			).insert().name
			self.stay = dict(
				property=PROP_TERMS,
				room_type=self.rt,
				rate_plan=self.plan,
				check_in_date=d(1),
				check_out_date=d(3),
			)
			ensure_user(DESK, ["Front Desk"])
			ensure_user(GM, ["Hotel Admin"])
			set_setting(PROP_TERMS, "rate_override_limit_pct", 30)
			set_setting(PROP_TERMS, "approval_pin_rates", 1)

			self._contract_patch = patch.object(
				_kamra_pricing,
				"contract_rate",
				return_value=(
					629768.0,
					{"currency": "UGX", "nightly": 629768.0, "fx_rate": 1, "agreed_rate": 629768.0},
				),
			)
			self._contract_patch.start()
			self.addCleanup(self._contract_patch.stop)

			def _fx_rate(prop, cur, day=None):
				if cur == "EUR":
					return (Decimal("4545.45"), d(0))
				if cur == "USD":
					return (Decimal("4198.45"), d(0))
				return (Decimal(1), d(0))

			self._fx_patch = patch.object(_kamra_pricing, "posting_fx_rate", side_effect=_fx_rate)
			self._fx_patch.start()
			self.addCleanup(self._fx_patch.stop)

		def _as_user(self, user, fn, *args, **kwargs):
			prev = _real_frappe.session.user
			_real_frappe.set_user(user)  # nosemgrep: frappe-setuser -- test persona
			try:
				return fn(*args, **kwargs)
			finally:
				_real_frappe.set_user(prev)  # nosemgrep: frappe-setuser -- restore

		def test_desk_lower_persists_desk_agreed_agreed_fields_detail_and_folio(self):
			out = self._as_user(
				DESK,
				_kamra_api.create_booking,
				**self.stay,
				guest_name="Desk Agreed EUR Guest",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_note="Email agreement",
			)
			doc = _real_frappe.get_doc("Reservation", out["reservation"])

			# Discount route intact
			self.assertEqual(doc.fixed_rate, 0)
			self.assertEqual(doc.agreed_rate, 629768.0)
			self.assertEqual(doc.discount_reason, "RATE-PROMO")
			self.assertEqual([n.discount_amount for n in doc.night_rates], [175223.0, 175223.0])

			# P1-01: desk_agreed persisted in contract_tariff
			snap = _kamra_pricing.saved_contract_tariff(doc)
			self.assertNotIn("agreed_override", snap)
			self.assertIn("desk_agreed", snap)
			da = snap["desk_agreed"]
			self.assertTrue(DESK_AGREED_REQUIRED_KEYS <= set(da.keys()))
			self.assertEqual(da["currency"], "EUR")
			self.assertEqual(da["amount"], 100.0)
			self.assertEqual(da["basis"], "net")
			self.assertEqual(da["home_amount"], 454545.0)
			self.assertEqual(da["fx_rate"], 4545.45)
			self.assertEqual(da["fx_date"], d(0))
			self.assertEqual(da["reason_code"], "RATE-PROMO")
			self.assertEqual(da["note"], "Email agreement")
			self.assertEqual(da["set_by"], DESK)

			# P2-03: read-only agreed_* fields populated; custom_tariff_* untouched
			self.assertEqual(doc.agreed_currency, "EUR")
			self.assertEqual(doc.agreed_amount, 100.0)
			self.assertEqual(doc.agreed_basis, "net")
			self.assertAlmostEqual(doc.agreed_fx_rate, 4545.45, places=6)
			self.assertEqual(str(doc.agreed_fx_date), d(0))
			self.assertIsNone(doc.get("custom_tariff_currency"))
			self.assertIsNone(doc.get("custom_fx_rate"))
			self.assertIsNone(doc.get("custom_fx_date"))

			# Exposed on reservation_detail and folio_invoice
			detail = _kamra_api.reservation_detail(doc.name)
			self.assertNotIn("agreed_override", detail)
			self.assertEqual(detail["desk_agreed"]["currency"], "EUR")
			self.assertEqual(detail["desk_agreed"]["amount"], 100.0)
			self.assertEqual(detail["agreed_currency"], "EUR")
			self.assertEqual(detail["agreed_amount"], 100.0)
			self.assertEqual(detail["agreed_basis"], "net")

			folio_name = _kamra_folio.open_folio(doc)
			inv = _kamra_api.folio_invoice(folio_name)
			self.assertEqual(inv["stay"]["desk_agreed"]["currency"], "EUR")
			self.assertEqual(inv["stay"]["desk_agreed"]["amount"], 100.0)
			self.assertEqual(inv["stay"]["agreed_currency"], "EUR")
			self.assertEqual(inv["stay"]["agreed_amount"], 100.0)
			self.assertEqual(inv["stay"]["agreed_basis"], "net")

		def test_manager_fixed_rate_populates_agreed_fields_and_leaves_custom_tariff_null(self):
			out = self._as_user(
				GM,
				_kamra_api.create_booking,
				**self.stay,
				guest_name="Manager Fixed USD Guest",
				fixed_rate_amount=130,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-MGR",
				fixed_rate_note="GM fixed rate",
			)
			doc = _real_frappe.get_doc("Reservation", out["reservation"])

			self.assertEqual(doc.fixed_rate, 1)
			self.assertEqual(doc.agreed_rate, 545799.0)
			snap = _kamra_pricing.saved_contract_tariff(doc)
			self.assertIn("agreed_override", snap)
			self.assertNotIn("desk_agreed", snap)

			# P2-03: populated from agreed_override
			self.assertEqual(doc.agreed_currency, "USD")
			self.assertEqual(doc.agreed_amount, 130.0)
			self.assertEqual(doc.agreed_basis, "gross")
			self.assertAlmostEqual(doc.agreed_fx_rate, 4198.45, places=6)
			self.assertEqual(str(doc.agreed_fx_date), d(0))
			self.assertIsNone(doc.get("custom_tariff_currency"))
			self.assertIsNone(doc.get("custom_fx_rate"))
			self.assertIsNone(doc.get("custom_fx_date"))

		def test_desk_agreed_preserved_on_unrelated_save_and_cleared_on_wipe_or_manual_override(self):
			out = self._as_user(
				DESK,
				_kamra_api.create_booking,
				**self.stay,
				guest_name="Lifecycle Guest",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_note="Initial desk quote",
			)
			res_name = out["reservation"]

			# Unrelated save preserves desk_agreed and agreed_*
			doc = _real_frappe.get_doc("Reservation", res_name)
			doc.special_requests = "Late arrival note"
			doc.save(ignore_permissions=True)
			doc.reload()
			self.assertIn("desk_agreed", _kamra_pricing.saved_contract_tariff(doc))
			self.assertEqual(doc.agreed_currency, "EUR")
			self.assertEqual(doc.agreed_amount, 100.0)

			# Explicit discount wipe removes desk_agreed and clears agreed_*
			self._as_user(
				GM,
				_kamra_api.set_reservation_discount,
				res_name,
				discount_type=None,
				discount_value=0,
				confirm_price=1,
			)
			doc.reload()
			self.assertNotIn("desk_agreed", _kamra_pricing.saved_contract_tariff(doc))
			self.assertFalse(doc.agreed_currency)
			self.assertEqual(float(doc.agreed_amount or 0), 0.0)

			# Book a second desk-agreed stay and supersede with manager manual set_agreed_rate
			out2 = self._as_user(
				DESK,
				_kamra_api.create_booking,
				property=PROP_TERMS,
				room_type=self.rt,
				rate_plan=self.plan,
				check_in_date=d(5),
				check_out_date=d(7),
				guest_name="Superseded Guest",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_note="Desk initial",
			)
			self._as_user(
				GM,
				_kamra_api.set_agreed_rate,
				out2["reservation"],
				130,
				"RATE-MGR",
				reason="GM takeover",
				confirm_price=1,
				override_currency="USD",
			)
			doc2 = _real_frappe.get_doc("Reservation", out2["reservation"])
			snap2 = _kamra_pricing.saved_contract_tariff(doc2)
			self.assertNotIn("desk_agreed", snap2)
			self.assertIn("agreed_override", snap2)
			self.assertEqual(doc2.agreed_currency, "USD")
			self.assertEqual(doc2.agreed_amount, 130.0)

		def test_destination_room_move_and_ota_restamp_clear_agreed_fields(self):
			"""P2-2: Room move at destination rate (desk-agreed & manager fixed) and OTA re-stamp clear agreed_*."""
			rt_dlx = make_room_type(PROP_TERMS, "DLX", base_price=800000)
			room_dlx1 = make_room(PROP_TERMS, rt_dlx, "302")
			room_dlx2 = make_room(PROP_TERMS, rt_dlx, "303")
			room_std2 = make_room(PROP_TERMS, self.rt, "304")
			room_std3 = make_room(PROP_TERMS, self.rt, "305")

			def _tiered_contract(_prop, rt, _plan, _ci, _co, *args, **kwargs):
				if rt == rt_dlx:
					return (800000.0, {"currency": "UGX", "nightly": 800000.0, "fx_rate": 1, "agreed_rate": 800000.0})
				return (629768.0, {"currency": "UGX", "nightly": 629768.0, "fx_rate": 1, "agreed_rate": 629768.0})

			with patch.object(_kamra_pricing, "contract_rate", side_effect=_tiered_contract):
				# 1. Desk-agreed EUR 100 stay moved to Deluxe at destination rate clears agreed_*
				out_desk = self._as_user(
					DESK,
					_kamra_api.create_booking,
					**self.stay,
					room=self.room,
					guest_name="Move Desk Agreed Guest",
					fixed_rate_amount=100,
					fixed_rate_currency="EUR",
					fixed_rate_basis="net",
					fixed_rate_reason_code="RATE-PROMO",
					fixed_rate_note="Initial desk quote",
				)
				desk_doc = _real_frappe.get_doc("Reservation", out_desk["reservation"])
				self.assertEqual(desk_doc.agreed_currency, "EUR")
				self.assertEqual(desk_doc.agreed_amount, 100.0)

				self._as_user(
					GM,
					_kamra_api.move_reservation,
					desk_doc.name,
					room_dlx1,
					rate_mode="destination",
					upgrade_type="Paid",
					confirm_price=1,
					reason="Paid upgrade to Deluxe",
				)
				desk_doc.reload()
				self.assertNotIn("desk_agreed", _kamra_pricing.saved_contract_tariff(desk_doc))
				self.assertFalse(desk_doc.agreed_currency)
				self.assertEqual(float(desk_doc.agreed_amount or 0), 0.0)
				self.assertFalse(desk_doc.agreed_basis)
				self.assertEqual(float(desk_doc.agreed_fx_rate or 0), 0.0)
				self.assertFalse(desk_doc.agreed_fx_date)
				detail = _kamra_api.reservation_detail(desk_doc.name)
				self.assertNotIn("desk_agreed", detail)
				self.assertNotIn("agreed_currency", detail)

				# 2. Manager fixed-rate USD 130 stay moved to Deluxe at destination rate clears agreed_*
				out_mgr = self._as_user(
					GM,
					_kamra_api.create_booking,
					property=PROP_TERMS,
					room_type=self.rt,
					room=room_std2,
					rate_plan=self.plan,
					check_in_date=d(5),
					check_out_date=d(7),
					guest_name="Move Manager Fixed Guest",
					fixed_rate_amount=130,
					fixed_rate_currency="USD",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-MGR",
					fixed_rate_note="GM fixed rate",
				)
				mgr_doc = _real_frappe.get_doc("Reservation", out_mgr["reservation"])
				self.assertEqual(mgr_doc.agreed_currency, "USD")
				self.assertEqual(mgr_doc.agreed_amount, 130.0)

				self._as_user(
					GM,
					_kamra_api.move_reservation,
					mgr_doc.name,
					room_dlx2,
					rate_mode="destination",
					upgrade_type="Paid",
					confirm_price=1,
					reason="Paid upgrade to Deluxe",
				)
				mgr_doc.reload()
				self.assertNotIn("agreed_override", _kamra_pricing.saved_contract_tariff(mgr_doc))
				self.assertFalse(mgr_doc.agreed_currency)
				self.assertEqual(float(mgr_doc.agreed_amount or 0), 0.0)
				self.assertFalse(mgr_doc.agreed_basis)
				self.assertEqual(float(mgr_doc.agreed_fx_rate or 0), 0.0)
				self.assertFalse(mgr_doc.agreed_fx_date)

				# 3. OTA channel contract re-stamp clears stale agreed_*
				out_ota = self._as_user(
					DESK,
					_kamra_api.create_booking,
					property=PROP_TERMS,
					room_type=self.rt,
					room=room_std3,
					rate_plan=self.plan,
					check_in_date=d(9),
					check_out_date=d(11),
					guest_name="OTA Restamp Guest",
					fixed_rate_amount=100,
					fixed_rate_currency="EUR",
					fixed_rate_basis="net",
					fixed_rate_reason_code="RATE-PROMO",
					fixed_rate_note="Desk quote before OTA restamp",
				)
				ota_doc = _real_frappe.get_doc("Reservation", out_ota["reservation"])
				self.assertEqual(ota_doc.agreed_currency, "EUR")
				_kamra_channel_manager._stamp_channel_contract(
					ota_doc,
					{
						"rate_plan": self.plan,
						"agreed_rate": 629768.0,
						"snapshot": {
							"tariff": {
								"currency": "USD",
								"nightly": 150.0,
								"fx_rate": 4198.45,
								"fx_date": d(0),
								"property_currency": "UGX",
								"source": "channel",
							},
							"agreed_rate": 629768.0,
						},
					},
				)
				ota_doc.save(ignore_permissions=True)
				ota_doc.reload()
				self.assertFalse(ota_doc.agreed_currency)
				self.assertEqual(float(ota_doc.agreed_amount or 0), 0.0)
				self.assertFalse(ota_doc.agreed_basis)
				self.assertEqual(float(ota_doc.agreed_fx_rate or 0), 0.0)
				self.assertFalse(ota_doc.agreed_fx_date)

		def test_relowering_desk_agreed_stay_preserves_published_home(self):
			"""P2-3: Re-lowering a desk-agreed stay via set_agreed_rate keeps published_home = rate_code_amount."""
			out = self._as_user(
				DESK,
				_kamra_api.create_booking,
				**self.stay,
				guest_name="Relower Desk Guest",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_note="First desk quote",
			)
			res_name = out["reservation"]
			initial = _real_frappe.get_doc("Reservation", res_name)
			init_da = _kamra_pricing.saved_contract_tariff(initial)["desk_agreed"]
			self.assertEqual(init_da["home_amount"], 454545.0)
			self.assertEqual(init_da["published_home"], 629768.0)

			# Re-lower from UGX 454,545 -> UGX 450,000 (28.55% off published 629,768, within 30% desk limit)
			res = self._as_user(
				DESK,
				_kamra_api.set_agreed_rate,
				res_name,
				450000,
				"RATE-PROMO",
				reason="Second desk lower",
				confirm_price=1,
			)
			self.assertEqual(res["applied_as"], "discount")

			updated = _real_frappe.get_doc("Reservation", res_name)
			da = _kamra_pricing.saved_contract_tariff(updated)["desk_agreed"]
			self.assertEqual(updated.fixed_rate, 0)
			self.assertEqual(da["home_amount"], 450000.0)
			self.assertEqual(
				da["published_home"],
				629768.0,
				"Re-lowering must preserve original published rate_code_amount, not billed 454,545",
			)
			self.assertEqual(updated.agreed_currency, "UGX")
			self.assertEqual(updated.agreed_amount, 450000.0)

		def test_front_desk_doc_save_cannot_forge_agreed_fields(self):
			"""P3-6: Direct Front Desk doc.save() attempting to forge agreed_* fields is stripped/reverted."""
			# 1. Non-agreed booking: forging agreed_currency="USD", agreed_amount=1 cannot persist
			out_plain = self._as_user(
				DESK,
				_kamra_api.create_booking,
				**self.stay,
				guest_name="Plain Forgery Target",
			)
			plain_name = out_plain["reservation"]

			def _forge_plain():
				d_plain = _real_frappe.get_doc("Reservation", plain_name)
				d_plain.agreed_currency = "USD"
				d_plain.agreed_amount = 1
				d_plain.agreed_basis = "net"
				d_plain.agreed_fx_rate = 3700
				d_plain.agreed_fx_date = d(0)
				d_plain.save()

			self._as_user(DESK, _forge_plain)
			reloaded = _real_frappe.get_doc("Reservation", plain_name)
			self.assertFalse(reloaded.agreed_currency)
			self.assertEqual(float(reloaded.agreed_amount or 0), 0.0)
			self.assertFalse(reloaded.agreed_basis)
			self.assertEqual(float(reloaded.agreed_fx_rate or 0), 0.0)
			self.assertFalse(reloaded.agreed_fx_date)

			# 2. Desk-agreed EUR 100 booking: forging agreed_currency="USD", agreed_amount=1 reverts to EUR 100
			out_agreed = self._as_user(
				DESK,
				_kamra_api.create_booking,
				property=PROP_TERMS,
				room_type=self.rt,
				rate_plan=self.plan,
				check_in_date=d(5),
				check_out_date=d(7),
				guest_name="Agreed Forgery Target",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_note="Real desk quote",
			)
			agreed_name = out_agreed["reservation"]

			def _forge_agreed():
				d_agreed = _real_frappe.get_doc("Reservation", agreed_name)
				d_agreed.agreed_currency = "USD"
				d_agreed.agreed_amount = 1
				d_agreed.agreed_basis = "gross"
				d_agreed.agreed_fx_rate = 100
				d_agreed.agreed_fx_date = d(1)
				d_agreed.save()

			self._as_user(DESK, _forge_agreed)
			reloaded2 = _real_frappe.get_doc("Reservation", agreed_name)
			self.assertEqual(reloaded2.agreed_currency, "EUR")
			self.assertEqual(reloaded2.agreed_amount, 100.0)
			self.assertEqual(reloaded2.agreed_basis, "net")
			self.assertAlmostEqual(reloaded2.agreed_fx_rate, 4545.45, places=6)
			self.assertEqual(str(reloaded2.agreed_fx_date), d(0))

		def test_no_contract_destination_room_move_clears_fixed_foreign_agreed_fields(self):
			"""R2 P2: Destination-rate move on a no-contract fixed USD stay clears agreed_override and agreed_*."""
			dlx_rt = make_room_type(PROP_TERMS, code="DLX-NC", base_price=800000)
			room_std = make_room(PROP_TERMS, self.rt, "401")
			room_dlx = make_room(PROP_TERMS, dlx_rt, "402")

			with patch.object(_kamra_pricing, "contract_rate", return_value=None):
				out_mgr = self._as_user(
					GM,
					_kamra_api.create_booking,
					property=PROP_TERMS,
					room_type=self.rt,
					room=room_std,
					rate_plan=self.plan,
					check_in_date=d(1),
					check_out_date=d(3),
					guest_name="No-Contract Move Fixed USD Guest",
					fixed_rate_amount=130,
					fixed_rate_currency="USD",
					fixed_rate_basis="gross",
					fixed_rate_reason_code="RATE-MGR",
					fixed_rate_note="GM no-contract fixed USD",
				)
				mgr_doc = _real_frappe.get_doc("Reservation", out_mgr["reservation"])
				self.assertNotIn("tariff", _kamra_pricing.saved_contract_tariff(mgr_doc))
				self.assertEqual(mgr_doc.agreed_currency, "USD")
				self.assertEqual(mgr_doc.agreed_amount, 130.0)
				before_detail = _kamra_api.reservation_detail(mgr_doc.name)
				self.assertEqual(before_detail.get("pricing_basis"), "fixed_foreign")

				self._as_user(
					GM,
					_kamra_api.move_reservation,
					mgr_doc.name,
					room_dlx,
					rate_mode="destination",
					upgrade_type="Paid",
					confirm_price=1,
					reason="Paid upgrade to Deluxe (no contract)",
				)
				mgr_doc.reload()
				self.assertNotIn("agreed_override", _kamra_pricing.saved_contract_tariff(mgr_doc))
				self.assertFalse(mgr_doc.agreed_currency)
				self.assertEqual(float(mgr_doc.agreed_amount or 0), 0.0)
				self.assertFalse(mgr_doc.agreed_basis)
				self.assertEqual(float(mgr_doc.agreed_fx_rate or 0), 0.0)
				self.assertFalse(mgr_doc.agreed_fx_date)
				after_detail = _kamra_api.reservation_detail(mgr_doc.name)
				self.assertNotEqual(after_detail.get("pricing_basis"), "fixed_foreign")
				self.assertNotIn("agreed_currency", after_detail)

		def test_no_contract_manager_home_override_persists_agreed_fields_and_fixed_home(self):
			"""R2 P3: Manager home-currency set_agreed_rate on a no-contract stay persists agreed_override & fixed_home."""
			with patch.object(_kamra_pricing, "contract_rate", return_value=None):
				out = self._as_user(
					GM,
					_kamra_api.create_booking,
					property=PROP_TERMS,
					room_type=self.rt,
					rate_plan=self.plan,
					check_in_date=d(5),
					check_out_date=d(7),
					guest_name="No-Contract Manager Home Override Guest",
				)
				res_name = out["reservation"]
				self._as_user(
					GM,
					_kamra_api.set_agreed_rate,
					res_name,
					500000,
					"RATE-MGR",
					reason="GM home fixed rate (no contract)",
					confirm_price=1,
				)
				doc = _real_frappe.get_doc("Reservation", res_name)
				ov = _kamra_pricing.saved_contract_tariff(doc).get("agreed_override") or {}
				self.assertEqual(ov.get("currency"), "UGX")
				self.assertEqual(float(ov.get("amount") or 0), 500000.0)
				self.assertEqual(doc.agreed_currency, "UGX")
				self.assertEqual(float(doc.agreed_amount or 0), 500000.0)
				detail = _kamra_api.reservation_detail(res_name)
				self.assertEqual(detail.get("pricing_basis"), "fixed_home")
