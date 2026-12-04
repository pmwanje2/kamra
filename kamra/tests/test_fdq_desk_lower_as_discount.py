"""Desk tariff lowers must reach Before Validate as governed discounts."""
from contextlib import contextmanager
from unittest.mock import patch

import frappe

from kamra import api, pricing
from kamra.tests.audit_fixtures import (
	AuditTestCase, TODAY, d, ensure_user, make_property, make_reservation, make_room, make_room_type,
)
from kamra.tests.test_agreed_rate import DESK, GM, REVENUE, set_setting

PROP = "UT Desk Tariff Lower"


def discount_fence(doc, old):
	"""Desk discount branches of the v16 tariff fence, at Before Validate."""
	if not doc.flags.get("kamra_reservation_discount") or not doc.discount_reason:
		raise AssertionError("HSP-TARIFF-007: ungoverned manual price")
	if old is None:
		if any(n.rate or n.hand_price for n in doc.night_rates):
			raise AssertionError("HSP-TARIFF-007: locked nights on insert")
	else:
		protected = ("agreed_rate", "auto_price", "fixed_rate", "rate_plan", "contract_tariff")
		other_changed = any(old.get(k) != doc.get(k) for k in protected)
		def prices(stay):
			return [(str(n.stay_date), n.rate, n.hand_price) for n in stay.night_rates]
		if other_changed or prices(old) != prices(doc):
			raise AssertionError("HSP-TARIFF-007: protected price changed")


def observe(doc, method):
	if frappe.flags.ops3_check_fence:
		discount_fence(doc, doc.get_doc_before_save())
	frappe.flags.ops3_observed.append(doc.flags.get("kamra_rate_authority"))


class TestDeskTariffLower(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP, business_date=d(0))
		self.rt = make_room_type(PROP, base_price=1000)
		self.room = make_room(PROP, self.rt, "101")
		self.plan = frappe.get_doc(dict(doctype="Rate Plan", property=PROP, code="BAR",
			rate_plan_name="Desk tariff", modifier_type="Percent", modifier_value=0,
			discount_eligible=1)).insert().name
		self.stay = dict(property=PROP, room_type=self.rt, rate_plan=self.plan,
			check_in_date=d(2), check_out_date=d(4))
		contract = patch.object(pricing, "contract_rate", return_value=(1000, {
			"currency": "INR", "nightly": 1000, "fx_rate": 1, "agreed_rate": 1000}))
		contract.start()
		self.addCleanup(contract.stop)
		ensure_user(DESK, ["Front Desk"])
		ensure_user(REVENUE, ["Revenue Manager"])
		ensure_user(GM, ["Hotel Admin"])
		set_setting(PROP, "rate_override_limit_pct", 20)
		set_setting(PROP, "approval_pin_rates", 1)

	@contextmanager
	def acting(self, user, fence=False):
		hooks = frappe.get_doc_hooks().get("Reservation", {})
		events = {**hooks, "before_validate": [*hooks.get("before_validate", []), f"{__name__}.observe"]}
		with patch.dict(frappe.get_doc_hooks(), Reservation=events), patch.dict(
			frappe.flags, ops3_check_fence=fence, ops3_observed=[]
		):
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- test persona
			try:
				yield frappe.flags.ops3_observed
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore

	def existing(self):
		return make_reservation(PROP, self.rt, d(2), d(4), rate_plan=self.plan, room=self.room)

	def check_discount(self, doc):
		self.assertEqual((doc.agreed_rate, doc.fixed_rate, doc.discount_reason), (1000, 0, "RATE-PROMO"))
		self.assertEqual([(n.rate, n.discount_amount) for n in doc.night_rates], [(900, 100)] * 2)

	def authority(self, route, direction="lower", pct=10, limit=20, approver=None):
		return dict(route=route, direction=direction, pct=pct, limit_pct=limit,
			approver=approver, reason_code="RATE-PROMO")

	def test_existing_desk_lower_passes_fence(self):
		doc = self.existing()
		with self.acting(DESK, fence=True) as flags:
			out = api.set_agreed_rate(doc.name, 900, "RATE-PROMO", confirm_price=1)
		self.check_discount(doc.reload())
		self.assertEqual(out["applied_as"], "discount")
		self.assertEqual(flags, [None])

	def test_over_limit_needs_verified_supervisor(self):
		doc = self.existing()
		frappe.db.delete("Cashier PIN", {"name": GM})
		frappe.get_doc(dict(doctype="Cashier PIN", user=GM, pin="4321")).insert(ignore_permissions=True)
		with self.acting(DESK) as flags:
			with self.assertRaises(frappe.PermissionError):
				api.set_agreed_rate(doc.name, 700, "RATE-PROMO", confirm_price=1)
			out = api.set_agreed_rate(doc.name, 700, "RATE-PROMO", confirm_price=1, supervisor=GM, pin="4321")
		self.assertEqual(out["approver"], GM)
		self.assertEqual(flags, [None])
		self.assertEqual(doc.reload().agreed_rate, 1000)

	def test_manager_fixed_rate(self):
		doc = self.existing()
		with self.acting(REVENUE) as flags:
			api.set_agreed_rate(doc.name, 900, "RATE-PROMO", confirm_price=1)
		self.assertEqual((doc.reload().agreed_rate, doc.fixed_rate), (900, 1))
		self.assertEqual(flags, [self.authority("set_agreed_rate")])

	def test_desk_raise_authority(self):
		set_setting(PROP, "desk_rate_raise_limit_pct", 15)
		doc = self.existing()
		with self.acting(DESK) as flags:
			api.set_agreed_rate(doc.name, 1100, "RATE-PROMO", confirm_price=1)
		self.assertEqual((doc.reload().agreed_rate, doc.fixed_rate), (1100, 1))
		self.assertEqual(flags, [self.authority("set_agreed_rate", "raise", limit=15)])

	def test_booking_lower_passes_fence(self):
		with self.acting(DESK, fence=True) as flags:
			out = api.create_booking(**self.stay, guest_name="Desk guest", fixed_rate_amount=900,
				fixed_rate_reason_code="RATE-PROMO")
		self.check_discount(frappe.get_doc("Reservation", out["reservation"]))
		self.assertEqual(flags, [None])

	def test_quote_reason_gate_and_waiver(self):
		from kamra.ledger import ensure_default_reason_codes
		ensure_default_reason_codes()
		for enabled in (1, 0):
			set_setting(PROP, "approval_pin_rates", enabled)
			with self.subTest(enabled=enabled), self.acting(DESK):
				q = api.get_quote(**self.stay, fixed_rate_amount=900, fixed_rate_reason_code="RATE-MGR")
				self.assertIs(q["fixed_rate"]["needs_supervisor"], bool(enabled))
				self.assertIs(q["fixed_rate"]["approval_waived_by_policy"], not enabled)

	def test_waived_cut_saves_the_governed_nights(self):
		set_setting(PROP, "approval_pin_rates", 0)
		doc = self.existing()
		with self.acting(DESK, fence=True) as flags:
			out = api.set_agreed_rate(doc.name, 700, "RATE-PROMO", confirm_price=1)
		self.assertEqual(out["applied_as"], "discount")
		self.assertEqual((doc.reload().agreed_rate, doc.fixed_rate), (1000, 0))
		self.assertEqual([(n.rate, n.discount_amount) for n in doc.night_rates], [(700, 300)] * 2)
		self.assertEqual(flags, [None])
		self.assertTrue(frappe.db.exists("Agent Action Log", dict(
			action_type="approval_waived_by_policy", reference_name=doc.name)))

	def test_manager_reason_preview_by_role_and_policy(self):
		from kamra.ledger import ensure_default_reason_codes
		ensure_default_reason_codes()
		frappe.db.delete("Cashier PIN", {"name": GM})
		frappe.get_doc(dict(doctype="Cashier PIN", user=GM, pin="4321")).insert(ignore_permissions=True)
		for user, enabled, required, waived in ((DESK, 1, True, False), (DESK, 0, False, True),
		                                      (REVENUE, 0, False, False), (REVENUE, 1, False, False)):
			set_setting(PROP, "approval_pin_rates", enabled)
			with self.subTest(user=user, enabled=enabled), self.acting(user):
				preview = api.get_quote(**self.stay, fixed_rate_amount=900,
					fixed_rate_reason_code="RATE-MGR")["fixed_rate_preview"]
				self.assertIs(preview["needs_supervisor"], required)
				self.assertIs(preview["approval_waived_by_policy"], waived)
				if required:
					self.assertIn(GM, [row["user"] for row in preview["supervisors"]])
				if waived:
					self.assertEqual(preview["policy_state"], "pin_bypassed_by_property_policy")

	def test_plain_bar_booking_is_fixed(self):
		with patch.object(pricing, "contract_rate", return_value=None), self.acting(DESK) as flags:
			out = api.create_booking(**self.stay, guest_name="Plain BAR", fixed_rate_amount=900,
				fixed_rate_reason_code="RATE-PROMO")
		doc = frappe.get_doc("Reservation", out["reservation"])
		self.assertEqual((doc.fixed_rate, doc.agreed_rate), (1, 900))
		self.assertEqual(flags, [self.authority("booking_fixed_rate")])

	def test_plain_bar_existing_stay_is_fixed(self):
		with patch.object(pricing, "contract_rate", return_value=None):
			doc = self.existing()
			with self.acting(DESK) as flags:
				out = api.set_agreed_rate(doc.name, 900, "RATE-PROMO", confirm_price=1)
		self.assertEqual(out["applied_as"], "fixed_rate")
		self.assertEqual((doc.reload().fixed_rate, doc.agreed_rate), (1, 900))
		self.assertEqual(flags, [self.authority("set_agreed_rate")])

	def test_booking_discount_detail_preserves_tariff_and_audit(self):
		with self.acting(DESK):
			out = api.create_booking(**self.stay, guest_name="Tariff audit", fixed_rate_amount=900,
				fixed_rate_reason_code="RATE-PROMO", fixed_rate_note="Repeat guest")
			detail = api.reservation_detail(out["reservation"])
		self.assertNotEqual(detail.get("pricing_basis"), "fixed_home")
		self.assertNotIn("agreed_override", detail)
		doc = frappe.get_doc("Reservation", out["reservation"])
		snapshot = pricing.saved_contract_tariff(doc)
		self.assertNotIn("agreed_override", snapshot)
		self.assertEqual(snapshot["tariff"]["nightly"], 1000)
		after = frappe.parse_json(frappe.db.get_value("Agent Action Log", dict(
			action_type="fixed_rate_set", reference_name=doc.name), "after_snapshot"))
		self.assertEqual((after["home_amount"], after["reason_code"], after["note"]),
		                 (900, "RATE-PROMO", "Repeat guest"))

	def test_quote_refuses_ineligible_tariff_discount(self):
		frappe.db.set_value("Rate Plan", self.plan, "discount_eligible", 0)
		with self.acting(DESK), self.assertRaisesRegex(frappe.ValidationError, "can't be discounted at the desk"):
			api.get_quote(**self.stay, fixed_rate_amount=900, fixed_rate_reason_code="RATE-PROMO")
		with self.acting(REVENUE):
			preview = api.get_quote(**self.stay, fixed_rate_amount=900)["fixed_rate_preview"]
		self.assertFalse(preview["needs_supervisor"])

	def test_over_limit_refusal_names_largest_nightly_cut(self):
		nights = [dict(date=d(2), nightly=1000, agreed_rate=1000),
		          dict(date=d(3), nightly=1200, agreed_rate=1200)]
		tariff = dict(currency="INR", fx_rate=1, nightly=1000, agreed_rate=1000, nights=nights)
		with patch.object(pricing, "contract_rate", return_value=(1000, tariff)):
			doc = self.existing()
			self.assertEqual([n.rate for n in doc.night_rates], [1000, 1200])
			with self.acting(DESK), self.assertRaisesRegex(frappe.PermissionError, "cut of 25%"):
				api.set_agreed_rate(doc.name, 900, "RATE-PROMO", confirm_price=1)

	def test_within_limit_reason_refusal_does_not_claim_cut_exceeds_limit(self):
		doc = self.existing()
		with self.acting(DESK), self.assertRaises(frappe.PermissionError) as refused:
			api.set_agreed_rate(doc.name, 900, "RATE-MGR", confirm_price=1)
		self.assertNotIn("over the front desk's limit", str(refused.exception))

	def test_booking_tariff_lower_records_only_discount_waiver(self):
		set_setting(PROP, "approval_pin_rates", 0)
		with self.acting(DESK, fence=True):
			out = api.create_booking(**self.stay, guest_name="Waived desk discount",
				fixed_rate_amount=700, fixed_rate_reason_code="RATE-PROMO")
		waivers = frappe.get_all("Agent Action Log", filters={
			"action_type": "approval_waived_by_policy", "reference_doctype": "Reservation",
			"reference_name": out["reservation"],
		}, pluck="rationale")
		self.assertEqual(waivers, [f"reservation_discount: RATE-PROMO {d(2)}, {d(3)}"])
