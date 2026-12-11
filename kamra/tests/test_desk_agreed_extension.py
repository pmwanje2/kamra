"""RED->GREEN tests for Kamra PR K-DESK-AGREED: P1-03 (extending a desk-agreed stay) & OD-5.

Covers §9.3, §9.4, §1.2, §1.3 (KMR-RATE-004), and §12.2 (OD-5) of the Custom Rates &
Multi-Currency blueprint:
- Property setting `extension_rate_policy` in `kamra.settings` with options
  ("Carry agreed price", "Current rate") and default "Carry agreed price".
- `amend_stay_preview`:
  - Never silent: returns per-added-night breakdown (`date`, `basis` "agreed" vs "current",
    `published_rate`, `applied_rate`, `discount`, `currency`), `extension_rate_policy`, and
    `desk_agreed` summary.
  - Exposes supervisor PIN requirement (`needs_supervisor`, `discount_governance`,
    `supervisors`) when Carry policy added night exceeds desk limit or hits a floor /
    supervisor reason.
- `_amend_dates` / `amend_stay`:
  - Policy "Carry agreed price" (default):
    - Added night discount = max(0, published_home(d) - agreed_home) at desk_agreed.fx_rate;
      original reason_code carried; governed through `_set_discount_inputs`.
    - When published <= agreed, night bills at published (discount = 0; guest never pays
      more than agreed).
    - When an added night's implied discount exceeds `rate_override_limit_pct` without a
      valid supervisor PIN, refuses with ADR-0058 code `KMR-RATE-004` and changes nothing.
    - With a valid supervisor PIN, saves cleanly and records the approver audit trail.
  - Policy "Current rate":
    - Added nights bill at published tariff, itemized in preview, `confirm_price=1` mandatory.
  - Manager `fixed_rate=1` stay extension behavior preserved.

Runs both siteless (`python3 -m unittest kamra.tests.test_desk_agreed_extension`)
and inside a real Frappe v16 + MariaDB 11.8.9 bench (`bench run-tests`).
"""

from __future__ import annotations

import re
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import RateMatrixHarness, ValidationError

FORBIDDEN_VENDOR_RE = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)


class TestDeskAgreedExtensionSiteless(RateMatrixHarness):
	modules = (
		"kamra.settings",
		"kamra.authz",
		"kamra.approval_policy",
		"kamra.pricing",
		"kamra.fixed_rate",
	)

	def extra_modules(self):
		erp_bridge = ModuleType("kamra.erp_bridge")
		erp_bridge.erp_determines_tax = lambda: False
		erp_bridge.is_bridge_active = lambda: False
		erp_bridge.get_bridge_script = lambda method: None
		erp_bridge.bridge_call = self.bridge_call

		api_stub = ModuleType("kamra.api")
		api_stub.agent_channel = lambda: None
		api_stub._can_set_rate = lambda: False
		api_stub.desk_limit_pct = lambda prop: 15.0
		api_stub.agreed_rate_reason_categories = lambda prop: ["Rate Change", "Discount"]
		api_stub.rate_plan_discount_eligible = lambda plan, require=False: True

		ledger_stub = ModuleType("kamra.ledger")
		ledger_stub.ensure_default_reason_codes = lambda: None
		ledger_stub.list_exchange_rates = lambda prop: {"business_date": "2026-12-10", "posting_rates": []}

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
		self.frappe.cache = lambda: SimpleNamespace(
			hget=lambda *a, **k: None,
			hset=lambda *a, **k: None,
			hdel=lambda *a, **k: None,
		)
		self.add(
			"Property",
			self.prop,
			property_name=self.prop,
			currency="UGX",
			business_date="2026-12-10",
		)

	def test_extension_rate_policy_registered_in_settings(self):
		self.assertIn("extension_rate_policy", self.settings.SETTINGS)
		mod, spec = self.settings.SETTINGS["extension_rate_policy"]
		self.assertEqual(spec.type, "select")
		self.assertEqual(spec.store, "kv")
		self.assertEqual(spec.default, "Carry agreed price")
		self.assertEqual(spec.options, ("Carry agreed price", "Current rate"))
		self.assertEqual(self.settings.get_setting(self.prop, "extension_rate_policy"), "Carry agreed price")

		# Validate accepted options & reject unknown value
		self.assertEqual(self.settings._validate(spec, "Carry agreed price"), "Carry agreed price")
		self.assertEqual(self.settings._validate(spec, "Current rate"), "Current rate")
		with self.assertRaises(ValidationError):
			self.settings._validate(spec, "Invalid policy")

		# Must NOT disturb finance -> manager_approvals pinned section keys
		finance = self.settings.BY_ID["finance"]
		mgr_sec = next(sec for sec in finance.sections if sec.id == "manager_approvals")
		self.assertNotIn("extension_rate_policy", [s.key for s in mgr_sec.settings])

		# Hint copy must stay vendor-neutral
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(spec.label or ""))
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(spec.hint or ""))

	def test_kmr_rate_004_message_helper_exact_copy(self):
		msg = self.fixed_rate.format_extension_limit_refusal(
			date="2026-12-13",
			currency="EUR",
			amount=100.0,
			cut_pct=43.18,
			limit_pct=30.0,
		)
		self.assertEqual(
			msg,
			"KMR-RATE-004: Night 2026-12-13's published price rose; keeping the agreed EUR 100.00 "
			"is a 43.18% cut, over the desk's 30%. A manager signs it off with their PIN, or "
			"price the added night at the current rate. Nothing was changed.",
		)
		self.assertIsNone(FORBIDDEN_VENDOR_RE.search(msg))


try:
	import frappe as _real_frappe

	from kamra import api as _kamra_api
	from kamra import pricing as _kamra_pricing
	from kamra import settings as _kamra_settings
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
	PROP_EXT = "UT Desk Agreed Extension"

	class TestDeskAgreedExtensionBench(AuditTestCase):
		"""Real Frappe v16 + MariaDB 11.8.9 bench tests for P1-03 & KMR-RATE-004."""

		properties = (PROP_EXT,)

		def setUp(self):
			super().setUp()
			self.at(TODAY)
			make_property(
				PROP_EXT,
				country="Uganda",
				currency="UGX",
				business_date=d(0),
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=0,
			)
			self.rt = make_room_type(PROP_EXT, base_price=629768)
			self.room = make_room(PROP_EXT, self.rt, "401")
			self.plan = _real_frappe.get_doc(
				{
					"doctype": "Rate Plan",
					"property": PROP_EXT,
					"code": "BAR-EXT",
					"rate_plan_name": "BAR Extension",
					"modifier_type": "Percent",
					"modifier_value": 0,
					"discount_eligible": 1,
				}
			).insert().name
			ensure_user(DESK, ["Front Desk"])
			ensure_user(GM, ["Hotel Admin"])
			_real_frappe.db.delete("Cashier PIN", {"name": GM})
			_real_frappe.get_doc({"doctype": "Cashier PIN", "user": GM, "pin": "4321"}).insert(
				ignore_permissions=True
			)
			set_setting(PROP_EXT, "rate_override_limit_pct", 30)
			set_setting(PROP_EXT, "approval_pin_rates", 1)
			_kamra_settings.clear_cache(PROP_EXT)

			self.night_tariffs: dict[str, float] = {
				d(1): 629768.0,
				d(2): 629768.0,
				d(3): 629768.0,
				d(4): 629768.0,
			}

			def _contract_rate(prop, rt, plan, ci, co, *args, **kwargs):
				days = _kamra_pricing._stay_nights(ci, co)
				nights = []
				for day in days:
					rate = float(self.night_tariffs.get(day, 629768.0))
					nights.append({"date": day, "nightly": rate, "agreed_rate": rate, "item_price": None})
				first_rate = nights[0]["agreed_rate"]
				return (
					first_rate,
					{
						"currency": "UGX",
						"nightly": first_rate,
						"fx_rate": 1,
						"fx_date": d(0),
						"agreed_rate": first_rate,
						"nights": nights,
					},
				)

			self._contract_patch = patch.object(_kamra_pricing, "contract_rate", side_effect=_contract_rate)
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

		def _book_desk_eur_100(self, *, reason_code="RATE-PROMO", note="Matched email quote",
		                       supervisor_user=None, supervisor_pin=None):
			kwargs = dict(
				property=PROP_EXT,
				room_type=self.rt,
				rate_plan=self.plan,
				check_in_date=d(1),
				check_out_date=d(3),
				guest_name="Desk Agreed Ext Guest",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code=reason_code,
				fixed_rate_note=note,
			)
			if supervisor_user:
				kwargs["supervisor_user"] = supervisor_user
				kwargs["supervisor_pin"] = supervisor_pin
			out = self._as_user(DESK, _kamra_api.create_booking, **kwargs)
			return out["reservation"]

		def test_carry_policy_extends_2n_to_3n_within_desk_limit(self):
			res_name = self._book_desk_eur_100()

			preview = self._as_user(DESK, _kamra_api.amend_stay_preview, res_name, d(1), d(4))
			self.assertEqual(preview["extension_rate_policy"], "Carry agreed price")
			self.assertTrue(preview["needs_confirmation"])
			self.assertFalse(preview["needs_supervisor"])
			self.assertEqual(preview["desk_agreed"]["currency"], "EUR")
			self.assertEqual(preview["desk_agreed"]["amount"], 100.0)
			self.assertEqual(
				preview["added_nights"],
				[
					{
						"date": d(3),
						"basis": "agreed",
						"published_rate": 629768.0,
						"applied_rate": 454545.0,
						"discount": 175223.0,
						"currency": "UGX",
					}
				],
			)
			self.assertEqual(preview["new_amount"], 454545.0 * 3)

			# confirm_price=0 must refuse
			with self.assertRaises(_kamra_api.PriceConfirmationRequired):
				self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=0)

			# confirm_price=1 saves cleanly with carried discount and reason
			result = self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=1)
			self.assertTrue(result["ok"])
			self.assertEqual(result["nights"], 3)

			doc = _real_frappe.get_doc("Reservation", res_name)
			self.assertEqual(doc.nights, 3)
			self.assertEqual(doc.amount_after_tax, 454545.0 * 3)
			night3 = next(r for r in doc.night_rates if str(r.stay_date) == d(3))
			self.assertEqual(night3.rate, 454545.0)
			self.assertEqual(night3.discount_amount, 175223.0)
			self.assertEqual(night3.discount_reason, "RATE-PROMO")
			self.assertIn("desk_agreed", _kamra_pricing.saved_contract_tariff(doc))

		def test_carry_policy_bills_published_when_published_at_or_below_agreed(self):
			self.night_tariffs[d(3)] = 400000.0  # lower than agreed UGX 454,545
			res_name = self._book_desk_eur_100()

			preview = self._as_user(DESK, _kamra_api.amend_stay_preview, res_name, d(1), d(4))
			self.assertEqual(
				preview["added_nights"],
				[
					{
						"date": d(3),
						"basis": "current",
						"published_rate": 400000.0,
						"applied_rate": 400000.0,
						"discount": 0.0,
						"currency": "UGX",
					}
				],
			)
			self.assertFalse(preview["needs_supervisor"])
			self.assertEqual(preview["new_amount"], 454545.0 * 2 + 400000.0)

			self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=1)
			doc = _real_frappe.get_doc("Reservation", res_name)
			night3 = next(r for r in doc.night_rates if str(r.stay_date) == d(3))
			self.assertEqual(night3.rate, 400000.0)
			self.assertEqual(float(night3.discount_amount or 0), 0.0)

		def test_carry_policy_refuses_kmr_rate_004_over_limit_and_allows_with_valid_pin(self):
			self.night_tariffs[d(3)] = 800000.0  # keeping 454,545 is a 43.18% cut > 30% desk limit
			res_name = self._book_desk_eur_100()

			preview = self._as_user(DESK, _kamra_api.amend_stay_preview, res_name, d(1), d(4))
			self.assertTrue(preview["needs_supervisor"])
			self.assertEqual(preview["discount_governance"]["refusal_code"], "KMR-RATE-004")
			self.assertIn("KMR-RATE-004", preview["discount_governance"]["refusal_message"])
			self.assertIn(GM, [s["user"] for s in preview["supervisors"]])
			self.assertEqual(preview["added_nights"][0]["basis"], "agreed")
			self.assertEqual(preview["added_nights"][0]["published_rate"], 800000.0)
			self.assertEqual(preview["added_nights"][0]["applied_rate"], 454545.0)
			self.assertEqual(preview["added_nights"][0]["discount"], 345455.0)

			# Without supervisor PIN -> refuses with exact KMR-RATE-004 message and changes nothing
			with self.assertRaises(_real_frappe.PermissionError) as ctx:
				self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=1)
			msg = str(ctx.exception)
			self.assertIn("KMR-RATE-004:", msg)
			self.assertIn(d(3), msg)
			self.assertIn("EUR 100.00", msg)
			self.assertIn("43.18%", msg)
			self.assertIn("30%", msg)
			self.assertIn("Nothing was changed.", msg)

			unchanged = _real_frappe.get_doc("Reservation", res_name)
			self.assertEqual(unchanged.nights, 2)
			self.assertEqual(str(unchanged.check_out_date), d(3))

			# With valid supervisor PIN -> saves cleanly and records approver audit trail
			res = self._as_user(
				DESK,
				_kamra_api.amend_stay,
				res_name,
				d(1),
				d(4),
				confirm_price=1,
				supervisor_user=GM,
				supervisor_pin="4321",
			)
			self.assertTrue(res["ok"])
			saved = _real_frappe.get_doc("Reservation", res_name)
			self.assertEqual(saved.nights, 3)
			night3 = next(r for r in saved.night_rates if str(r.stay_date) == d(3))
			self.assertEqual(night3.rate, 454545.0)
			self.assertEqual(night3.discount_amount, 345455.0)

			log = _real_frappe.db.get_value(
				"Agent Action Log",
				{"reference_name": res_name, "action_type": "amend_stay"},
				["approver", "rationale"],
				as_dict=True,
				order_by="creation desc",
			)
			self.assertIsNotNone(log)
			self.assertEqual(log.approver, GM)
			self.assertIn(GM, log.rationale or "")

		def test_carry_policy_requires_supervisor_on_rate_floor_breach(self):
			set_setting(PROP_EXT, "rate_override_limit_pct", 50)
			res_name = self._book_desk_eur_100()
			# Install a Rate Guardrail floor above agreed UGX 454,545 before extension
			rail = _real_frappe.get_doc(
				{
					"doctype": "Rate Guardrail",
					"property": PROP_EXT,
					"room_type": self.rt,
					"floor_price": 500000,
					"ceiling_price": 2000000,
					"disabled": 0,
				}
			).insert(ignore_permissions=True)
			self.addCleanup(
				lambda: _real_frappe.db.exists("Rate Guardrail", rail.name)
				and _real_frappe.delete_doc("Rate Guardrail", rail.name, force=True, ignore_permissions=True)
			)

			preview = self._as_user(DESK, _kamra_api.amend_stay_preview, res_name, d(1), d(4))
			self.assertTrue(preview["needs_supervisor"])
			self.assertIn(d(3), preview["discount_governance"]["floor_breach"])

			with self.assertRaises(_real_frappe.PermissionError):
				self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=1)

			self._as_user(
				DESK,
				_kamra_api.amend_stay,
				res_name,
				d(1),
				d(4),
				confirm_price=1,
				supervisor_user=GM,
				supervisor_pin="4321",
			)
			self.assertEqual(_real_frappe.db.get_value("Reservation", res_name, "nights"), 3)

		def test_current_rate_policy_itemizes_preview_and_requires_confirm_price(self):
			res_name = self._book_desk_eur_100()
			set_setting(PROP_EXT, "extension_rate_policy", "Current rate")

			preview = self._as_user(DESK, _kamra_api.amend_stay_preview, res_name, d(1), d(4))
			self.assertEqual(preview["extension_rate_policy"], "Current rate")
			self.assertTrue(preview["needs_confirmation"])
			self.assertFalse(preview["needs_supervisor"])
			self.assertEqual(
				preview["added_nights"],
				[
					{
						"date": d(3),
						"basis": "current",
						"published_rate": 629768.0,
						"applied_rate": 629768.0,
						"discount": 0.0,
						"currency": "UGX",
					}
				],
			)
			self.assertEqual(preview["new_amount"], 454545.0 * 2 + 629768.0)

			with self.assertRaises(_kamra_api.PriceConfirmationRequired):
				self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=0)

			self._as_user(DESK, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=1)
			doc = _real_frappe.get_doc("Reservation", res_name)
			self.assertEqual(doc.nights, 3)
			night1 = next(r for r in doc.night_rates if str(r.stay_date) == d(1))
			night3 = next(r for r in doc.night_rates if str(r.stay_date) == d(3))
			self.assertEqual(night1.rate, 454545.0)
			self.assertEqual(night1.discount_amount, 175223.0)
			self.assertEqual(night3.rate, 629768.0)
			self.assertEqual(float(night3.discount_amount or 0), 0.0)

		def test_manager_fixed_rate_extension_behavior_preserved(self):
			out = self._as_user(
				GM,
				_kamra_api.create_booking,
				property=PROP_EXT,
				room_type=self.rt,
				rate_plan=self.plan,
				check_in_date=d(1),
				check_out_date=d(3),
				guest_name="Manager Fixed Ext Guest",
				fixed_rate_amount=130,
				fixed_rate_currency="USD",
				fixed_rate_basis="gross",
				fixed_rate_reason_code="RATE-MGR",
				fixed_rate_note="GM fixed rate",
			)
			res_name = out["reservation"]

			preview = self._as_user(GM, _kamra_api.amend_stay_preview, res_name, d(1), d(4))
			self.assertTrue(preview["needs_confirmation"])
			self.assertEqual(preview["new_amount"], 545799.0 * 3)
			self.assertEqual(preview["added_nights"][0]["date"], d(3))
			self.assertEqual(preview["added_nights"][0]["basis"], "agreed")
			self.assertEqual(preview["added_nights"][0]["applied_rate"], 545799.0)

			self._as_user(GM, _kamra_api.amend_stay, res_name, d(1), d(4), confirm_price=1)
			doc = _real_frappe.get_doc("Reservation", res_name)
			self.assertEqual(doc.fixed_rate, 1)
			self.assertEqual(doc.agreed_rate, 545799.0)
			self.assertEqual(doc.nights, 3)
			self.assertEqual([n.rate for n in doc.night_rates], [545799.0] * 3)
			self.assertEqual(doc.agreed_currency, "USD")
			self.assertEqual(doc.agreed_amount, 130.0)

		def test_set_reservation_discount_reason_only_preserves_desk_agreed_while_change_or_wipe_clears(self):
			"""P3-8: Reason-only / identical-amount set_reservation_discount keeps desk_agreed; changing amount or wiping clears it."""
			if not _real_frappe.db.exists("Reason Code", "RATE-CORP-R1"):
				rc = _real_frappe.get_doc(
					{
						"doctype": "Reason Code",
						"code": "RATE-CORP-R1",
						"description": "Corporate desk adjustment",
						"category": "Rate Change",
						"requires_supervisor": 0,
					}
				).insert(ignore_permissions=True)
				self.addCleanup(
					lambda: _real_frappe.db.exists("Reason Code", rc.name)
					and _real_frappe.delete_doc("Reason Code", rc.name, force=True, ignore_permissions=True)
				)

			res_name = self._book_desk_eur_100(reason_code="RATE-PROMO", note="Original note")
			same_nights = [
				{"date": d(1), "discount_type": "Amount", "discount_value": 175223.0, "discount_currency": "UGX"},
				{"date": d(2), "discount_type": "Amount", "discount_value": 175223.0, "discount_currency": "UGX"},
			]

			# 1. Reason-only edit with identical per-night discount amounts preserves desk_agreed and updates reason/note
			self._as_user(
				DESK,
				_kamra_api.set_reservation_discount,
				res_name,
				reason_code="RATE-CORP-R1",
				night_discounts=same_nights,
				discount_note="Updated reason note",
				confirm_price=1,
			)
			doc = _real_frappe.get_doc("Reservation", res_name)
			snap = _kamra_pricing.saved_contract_tariff(doc)
			self.assertIn("desk_agreed", snap, "Reason-only edit must preserve desk_agreed")
			self.assertEqual(snap["desk_agreed"]["currency"], "EUR")
			self.assertEqual(snap["desk_agreed"]["amount"], 100.0)
			self.assertEqual(snap["desk_agreed"]["home_amount"], 454545.0)
			self.assertEqual(snap["desk_agreed"]["reason_code"], "RATE-CORP-R1")
			self.assertEqual(snap["desk_agreed"]["note"], "Updated reason note")
			self.assertEqual(doc.agreed_currency, "EUR")
			self.assertEqual(doc.agreed_amount, 100.0)

			# 2. Re-saving identical amounts with same reason and discount_note=None preserves desk_agreed & note
			self._as_user(
				DESK,
				_kamra_api.set_reservation_discount,
				res_name,
				reason_code="RATE-CORP-R1",
				night_discounts=same_nights,
				confirm_price=1,
			)
			doc.reload()
			snap2 = _kamra_pricing.saved_contract_tariff(doc)
			self.assertIn("desk_agreed", snap2)
			self.assertEqual(snap2["desk_agreed"]["note"], "Updated reason note")
			self.assertEqual(doc.agreed_currency, "EUR")

			# 3. Changing a night's discount amount clears desk_agreed and agreed_*
			changed_nights = [
				{"date": d(1), "discount_type": "Amount", "discount_value": 100000.0, "discount_currency": "UGX"},
				{"date": d(2), "discount_type": "Amount", "discount_value": 175223.0, "discount_currency": "UGX"},
			]
			self._as_user(
				DESK,
				_kamra_api.set_reservation_discount,
				res_name,
				reason_code="RATE-CORP-R1",
				night_discounts=changed_nights,
				confirm_price=1,
			)
			doc.reload()
			self.assertNotIn("desk_agreed", _kamra_pricing.saved_contract_tariff(doc))
			self.assertFalse(doc.agreed_currency)
			self.assertEqual(float(doc.agreed_amount or 0), 0.0)

			# 4. Wiping all discounts to 0 clears desk_agreed and agreed_*
			out_wipe = self._as_user(
				DESK,
				_kamra_api.create_booking,
				property=PROP_EXT,
				room_type=self.rt,
				rate_plan=self.plan,
				check_in_date=d(6),
				check_out_date=d(8),
				guest_name="Desk Wipe Guest",
				fixed_rate_amount=100,
				fixed_rate_currency="EUR",
				fixed_rate_basis="net",
				fixed_rate_reason_code="RATE-PROMO",
				fixed_rate_note="Wipe test",
			)
			self._as_user(
				GM,
				_kamra_api.set_reservation_discount,
				out_wipe["reservation"],
				discount_type=None,
				discount_value=0,
				confirm_price=1,
			)
			wiped = _real_frappe.get_doc("Reservation", out_wipe["reservation"])
			self.assertNotIn("desk_agreed", _kamra_pricing.saved_contract_tariff(wiped))
			self.assertFalse(wiped.agreed_currency)
			self.assertEqual(float(wiped.agreed_amount or 0), 0.0)
