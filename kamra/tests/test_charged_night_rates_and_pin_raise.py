"""Governed adjustment of charged walk-in nights and desk raise sign-off."""
from decimal import Decimal
from unittest.mock import patch

import frappe

from kamra import api, folio
from kamra.tests import test_agreed_rate as fixtures
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, charges, d, ensure_user, make_reservation


class GovernedRateTest(AuditTestCase):
	properties = (PROP_A,)
	as_user = fixtures.AgreedRateTestCase.as_user
	as_agent = fixtures.AgreedRateTestCase.as_agent

	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import TODAY, make_property, make_room, make_room_type
		self.at(TODAY, "kamra.business_date", "kamra.folio", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY, currency="USD")
		rt = make_room_type(PROP_A, "K4", base_price=99)
		self.res = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                            room=make_room(PROP_A, rt, "107"), auto_price=1)
		folio.post_room_night(self.res, d(-1))
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 0)
		for user, role in [(fixtures.DESK, "Front Desk"), (fixtures.GM, "Hotel Admin"),
		                   (fixtures.REVENUE, "Revenue Manager"), (fixtures.SELF, "Finance")]:
			ensure_user(user, [role])
			frappe.db.delete("Cashier PIN", {"name": user})
			frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": "4321"}).insert(ignore_permissions=True)
		fixtures.set_setting(PROP_A, "charged_night_rate_change", "Post the difference today")

	def revision(self, stay=None):
		return str(frappe.db.get_value("Reservation", stay or self.res.name, "modified"))

	def apply(self, rate, approver=None):
		return self.as_user(fixtures.DESK, api.set_agreed_rate, self.res.name, rate, "RATE-PROMO",
		                    expected_modified=self.revision(), confirm_price=1, supervisor=approver, pin="4321" if approver else None)

	def test_signed_differences(self):
		pv = self.as_user(fixtures.DESK, api.rate_override_preview, self.res.name, 105)
		night, = pv["charged_nights"]["nights"]
		self.assertEqual((night["charged"], night["new"], night["delta"], night["action"]),
		                 (99, 105, 6, "adjust_today"))
		self.apply(105, fixtures.REVENUE)
		self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 95, "RATE-PROMO",
		             confirm_price=1, expected_modified=self.revision())
		rows = charges(self.res.name, "Rate Adjustment")
		self.assertEqual(sorted(r.amount for r in rows), [-10, 6])
		for r in rows:
			self.assertEqual((str(r.posting_date), str(r.stay_date)), (d(0), d(-1)))
			self.assertIn("RATE-PROMO", r.description)
			fields = frappe.db.get_value("Folio Charge", {"parent": r.parent, "description": r.description},
			                             ["auto_posted", "transaction_code"])
			self.assertEqual(tuple(fields), (1, "1010"))
		self.assertIn(fixtures.REVENUE, next(r.description for r in rows if r.amount > 0))
		self.assertEqual(charges(self.res.name, "Room")[0].amount, 99)

	def test_fx_difference_posts_once_on_a_hand_priced_stay(self):
		from kamra.tests.audit_fixtures import TODAY, make_property, make_room, make_room_type
		make_property(PROP_A, business_date=TODAY, currency="UGX")
		fx = Decimal("4199")
		rt = make_room_type(PROP_A, "K4FX", base_price=99 * int(fx))
		stay = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                        room=make_room(PROP_A, rt, "108"), auto_price=1)
		folio.post_room_night(stay, d(-1))
		frappe.db.set_value("Reservation", stay.name, "auto_price", 0)
		frappe.db.set_value("Folio Charge", {"reservation": stay.name, "charge_type": "Room"},
		                    {"contract_currency": "USD", "contract_fx_rate": float(fx)})
		with patch("kamra.fixed_rate.posting_terms", return_value=(Decimal("4000"), TODAY, "Test")):
			for choice in ("keep", "post_difference", "post_difference"):
				self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 105, "RATE-PROMO",
				             expected_modified=self.revision(stay.name), confirm_price=1, override_currency="USD", charged_nights=choice)
				lines = charges(stay.name, "Rate Adjustment")
				self.assertEqual([r.amount for r in lines], [] if choice == "keep" else [25194])

	def test_keep(self):
		fixtures.set_setting(PROP_A, "charged_night_rate_change", "Keep charged nights")
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 1)
		self.apply(105, fixtures.GM)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))
		log = frappe.db.get_value("Agent Action Log", {"reference_name": self.res.name, "action_type": "rate_override"},
		                          ["approver", "rationale"], as_dict=True)
		self.assertEqual(log.approver, fixtures.GM)
		self.assertIn("RATE-PROMO", log.rationale)

	def test_auto_priced_and_manual_without_locked_rows(self):
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 1)
		self.apply(105, fixtures.GM)
		self.assertEqual([r.amount for r in charges(self.res.name, "Rate Adjustment")], [6])
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 0)
		frappe.db.delete("Reservation Night Rate", {"parent": self.res.name})
		self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 95, "RATE-PROMO",
		             confirm_price=1, expected_modified=self.revision())
		self.assertEqual(sorted(r.amount for r in charges(self.res.name, "Rate Adjustment")), [-10, 6])

	def test_posting_requires_rate_change_reason(self):
		fixtures.set_setting(PROP_A, "agreed_rate_reason_categories", "Rate Change\nAdjust")
		with self.assertRaises(frappe.ValidationError):
			self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 105, "ADJ-RATE",
			             confirm_price=1, expected_modified=self.revision())
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))

	def test_missing_approval(self):
		with self.assertRaisesRegex(frappe.PermissionError, "KMR-RATE-001"):
			self.apply(105)

	def test_wrong_approver(self):
		for user in [fixtures.DESK, fixtures.SELF]:
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				self.apply(105, user)

	def test_background_session_cannot_approve_raise(self):
		with patch.dict(frappe.flags, in_job=True), self.assertRaises(frappe.PermissionError):
			self.apply(105, fixtures.GM)

	def test_agent_cannot_raise(self):
		for credentials in [{}, {"supervisor": fixtures.GM, "pin": "4321"}]:
			with self.subTest(credentials=bool(credentials)), self.assertRaises(frappe.PermissionError):
				self.as_agent(fixtures.DESK, api.set_agreed_rate, self.res.name, 105, "RATE-PROMO",
				              confirm_price=1, **credentials)

	def test_paid_folio_credit_requires_distinct_approval(self):
		from kamra.tests.audit_fixtures import guest_folio, post_legacy_advance
		window = frappe.get_doc("Folio", guest_folio(self.res.name))
		post_legacy_advance(window, window.balance)
		fixtures.set_setting(PROP_A, "rate_override_limit_pct", 50)
		with self.assertRaises(frappe.PermissionError):
			self.apply(95)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))
		self.apply(95, fixtures.GM)
		self.assertEqual(window.reload().balance, -4)

	def test_mixed_raise_still_checks_company_discount_authority(self):
		frappe.db.set_value("Reservation Night Rate", {"parent": self.res.name, "stay_date": d(0)},
		                    "rate_code_amount", 150)
		fixtures.set_setting(PROP_A, "rate_override_limit_pct", 5)
		with patch("kamra.api._verify_discount_supervisor", side_effect=frappe.PermissionError) as verify:
			with self.assertRaises(frappe.PermissionError):
				self.apply(105, fixtures.GM)
			self.assertEqual(verify.call_args.kwargs["amount_home"], 45)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))

	def test_partial_manual_header_matches_locked_nights(self):
		frappe.db.delete("Reservation Night Rate", {"parent": self.res.name})
		frappe.db.set_value("Reservation", self.res.name, {"amount_before_tax": 300, "amount_after_tax": 300})
		result = self.apply(110, fixtures.GM)
		self.assertEqual([r["rate"] for r in result["nights"]], [110, 110])
		self.assertEqual(result["amount_after_tax"], 220)

	def test_manual_future_night_posts_exact_tax_inclusive_gross(self):
		from kamra.tests.audit_fixtures import TODAY, make_property
		make_property(PROP_A, business_date=TODAY, currency="USD", rates_include_tax=1)
		frappe.db.set_value("Reservation Night Rate", {"parent": self.res.name, "stay_date": d(0)}, "gst_rate", 18)
		self.apply(99.02, fixtures.GM)
		stay = self.res.reload()
		night = folio._quoted_room_night(stay, d(0))
		self.assertEqual(night.get("sold_room_gross"), 99.02)
		self.assertEqual(next(r.hand_price for r in stay.night_rates if str(r.stay_date) == d(0)), 99.02)
		folio.post_room_night(stay, d(0))
		total = frappe.db.get_value("Folio Charge", {"reservation": stay.name, "charge_type": "Room",
		                                           "stay_date": d(0)}, "total")
		self.assertEqual(total, 99.02)

	def test_failed_ledger_insert_rolls_back_agreed_rate(self):
		with patch("kamra.ledger.record_charge_ledger", side_effect=frappe.ValidationError("ledger unavailable")):
			with self.assertRaisesRegex(frappe.ValidationError, "ledger unavailable"):
				self.apply(105, fixtures.GM)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))
		self.assertEqual(self.res.reload().amount_after_tax, 198)

	def test_stale_preview_cannot_overwrite_subsequent_rate(self):
		preview = api.rate_override_preview(self.res.name, 105)
		self.apply(105, fixtures.GM)
		self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 95, "RATE-PROMO",
		             confirm_price=1, expected_modified=self.revision())
		with self.assertRaises(frappe.TimestampMismatchError):
			self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 105, "RATE-PROMO",
			             confirm_price=1, expected_modified=preview["expected_modified"])
		self.assertEqual(sorted(r.amount for r in charges(self.res.name, "Rate Adjustment")), [-10, 6])

	def test_amendment_keeps_charged_night(self):
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 1)
		frappe.db.set_value("Room Type", self.res.room_type, "base_price", 120)
		preview = api.amend_stay_preview(self.res.name, d(-1), d(2))
		api.amend_stay(self.res.name, d(-1), d(2), confirm_price=1)
		self.assertEqual(self.res.reload().amount_after_tax, preview["new_amount"])
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))

	def test_legacy_credit_accepts_adjust_reason(self):
		fixtures.set_setting(PROP_A, "charged_night_rate_change", "Credit the difference")
		fixtures.set_setting(PROP_A, "agreed_rate_reason_categories", "Adjust")
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 1)
		self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 95, "ADJ-RATE", confirm_price=1)
		self.assertEqual([r.amount for r in charges(self.res.name, "Rate Adjustment")], [-4])

	def test_manual_future_night_refreshes_inclusive_levy_components(self):
		from kamra.tests.audit_fixtures import TODAY, make_property
		make_property(PROP_A, business_date=TODAY, currency="USD", rates_include_tax=1,
		              room_levy_percent=10, room_levy_taxable=1)
		snap = frappe.parse_json(self.res.quote_snapshot)
		snap["room_levy_inclusive"] = 1
		frappe.db.set_value("Reservation", self.res.name, "quote_snapshot", frappe.as_json(snap))
		self.apply(110, fixtures.GM)
		night = folio._quoted_room_night(self.res.reload(), d(0))
		self.assertEqual((night.get("room_net"), night.get("levy_net")), (100, 10))

	def test_unversioned_charged_adjustment_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 105, "RATE-PROMO", confirm_price=1)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))
		self.assertEqual(self.res.reload().amount_after_tax, 198)

	def test_keyed_retry_returns_original_result_and_preserves_later_change(self):
		def submit(rate, key):
			return self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, rate, "RATE-PROMO",
			                    confirm_price=1, idempotency_key=key)
		first = submit(105, "first")
		submit(95, "second")
		self.assertEqual(submit(105, "first"), first)
		with self.assertRaises(frappe.ValidationError):
			submit(110, "first")
		self.assertEqual(sorted(r.amount for r in charges(self.res.name, "Rate Adjustment")), [-10, 6])
		self.assertEqual(self.res.reload().agreed_rate, 95)
		self.assertEqual(frappe.db.count("Agent Action Log", {"reference_name": self.res.name,
		                                                     "action_type": "rate_override"}), 2)

	def manual_breakfast_stay(self):
		from kamra.tests.audit_fixtures import make_room, make_room_type
		meal = frappe.get_doc({"doctype": "Meal Plan", "property": PROP_A, "label": "Breakfast",
		                       "code": "CP", "price_per_adult": 15}).insert()
		rt = make_room_type(PROP_A, "K4BF", base_price=100, tax_percent=18)
		with patch("kamra.folio._fnb_gst", return_value=0):
			stay = make_reservation(PROP_A, rt, d(0), d(2), status="Checked In", adults=1,
			                        room=make_room(PROP_A, rt, "109"), meal_plan=meal.name)
		self.assertEqual((stay.amount_before_tax, stay.tax_amount), (230, 36))
		frappe.db.delete("Reservation Night Rate", {"parent": stay.name})
		frappe.db.set_value("Reservation", stay.name, "auto_price", 0)
		# The confirmed allocation survives a later meal plan price change.
		frappe.db.set_value("Meal Plan", meal.name, "price_per_adult", 20)
		self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 110, "RATE-PROMO", confirm_price=1)
		return stay.reload()

	def test_materialized_manual_nights_keep_booked_breakfast(self):
		stay = self.manual_breakfast_stay()
		self.assertEqual([r.meal_amount for r in stay.night_rates], [15, 15])
		with patch("kamra.folio._fnb_gst", return_value=0):
			folio.post_room_night(stay, d(0))
		self.assertEqual([r.amount for r in charges(stay.name, "Meal Plan")], [15])

	def test_manual_room_tax_excludes_untaxed_breakfast(self):
		stay = self.manual_breakfast_stay()
		self.assertEqual([r.gst_rate for r in stay.night_rates], [18, 18])
		self.assertEqual((stay.amount_before_tax, stay.tax_amount, stay.amount_after_tax), (250, 39.60, 289.60))

	def test_positive_limit_never_authorizes_raise_from_zero(self):
		from kamra.tests.audit_fixtures import make_room
		stay = make_reservation(PROP_A, self.res.room_type, d(2), d(4), auto_price=1,
		                        room=make_room(PROP_A, self.res.room_type, "110"))
		frappe.db.set_value("Reservation", stay.name, {"auto_price": 0, "amount_before_tax": 0, "amount_after_tax": 0})
		frappe.db.set_value("Reservation Night Rate", {"parent": stay.name}, {"rate": 0, "rate_code_amount": 0})
		fixtures.set_setting(PROP_A, "desk_rate_raise_limit_pct", 25)
		pv = self.as_user(fixtures.DESK, api.rate_override_preview, stay.name, 10)
		self.assertTrue(pv["needs_raise_approval"])
		with self.assertRaisesRegex(frappe.PermissionError, "KMR-RATE-001"):
			self.as_user(fixtures.DESK, api.set_agreed_rate, stay.name, 10, "RATE-PROMO", confirm_price=1)
		self.as_user(fixtures.DESK, api.set_agreed_rate, stay.name, 10, "RATE-PROMO", supervisor=fixtures.GM,
		             pin="4321", confirm_price=1)

	def test_auto_charged_night_posts_exact_inclusive_gross(self):
		from kamra.tests.audit_fixtures import TODAY, make_property, make_room, make_room_type
		make_property(PROP_A, business_date=TODAY, currency="USD", rates_include_tax=1)
		rt = make_room_type(PROP_A, "K4TAX", base_price=97, tax_percent=18)
		stay = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                        room=make_room(PROP_A, rt, "111"), auto_price=1)
		folio.post_room_night(stay, d(-1))
		self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 99.02, "RATE-PROMO",
		             expected_modified=self.revision(stay.name), confirm_price=1)
		rows = frappe.get_all("Folio Charge", filters={"reservation": stay.name, "stay_date": d(-1)},
		                      fields=["charge_type", "total", "tax_as_posted"])
		self.assertEqual(sorted((r.charge_type, round(r.total, 2)) for r in rows), [("Rate Adjustment", 2.02), ("Room", 97)])
		self.assertEqual(round(sum(r.total for r in rows), 2), 99.02)
		self.assertEqual(next(r.tax_as_posted for r in rows if r.charge_type == "Rate Adjustment"), 1)

	def routed_room_night(self, limit, kind="Amount", *, base_price=100, tax_percent=0):
		from kamra.tests.audit_fixtures import guest_folio, make_room, make_room_type
		from kamra.tests.test_routing_instructions import route

		rt = make_room_type(PROP_A, "CAP", base_price=base_price, tax_percent=tax_percent)
		stay = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In", room=make_room(PROP_A, rt, "117"))
		guest = guest_folio(stay.name)
		payer = folio.open_window(reservation=stay.name, payee_type="Guest")
		route(["Room"], reservation=stay.name, target_type="Window", target_window=2,
		      limit_type=kind, limit_value=limit, per_day=int(kind == "Amount"))
		folio.post_room_night(stay, d(-1))
		return stay, payer, guest

	def test_raise_respects_original_room_routing_cap(self):
		stay, payer, guest = self.routed_room_night(70)

		def balances():
			return tuple(frappe.db.get_value("Folio", name, "balance") for name in (payer, guest))

		self.assertEqual(balances(), (70, 30))
		self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 110, "RATE-PROMO",
		             expected_modified=self.revision(stay.name), confirm_price=1)
		self.assertEqual(balances(), (70, 40))
		self.assertEqual([(r.parent, r.amount) for r in charges(stay.name, "Rate Adjustment")], [(guest, 10)])

	def test_partial_cap_is_consumed_once_across_raises(self):
		stay, payer, guest = self.routed_room_night(105)
		for rate in (110, 120):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)
		self.assertEqual(frappe.db.get_value("Folio", payer, "balance"), 105)
		self.assertEqual(frappe.db.get_value("Folio", guest, "balance"), 15)

	def breakfast_without_locked_rates(self, *, elements=False):
		from kamra.tests.audit_fixtures import make_room, make_room_type

		meal = {"package_elements": [{"element_name": "Breakfast", "element_type": "Meal",
		         "transaction_code": "1400", "allowance_basis": "Per Adult Night", "unit_allowance": 15,
		         "included_in_rate": 0, "gst_rate": 5}]} if elements else {"price_per_adult": 15}
		mp = frappe.get_doc({"doctype": "Meal Plan", "property": PROP_A, "code": "CP", **meal}).insert()
		rt = make_room_type(PROP_A, "K4BREAK", base_price=100)
		stay = make_reservation(PROP_A, rt, d(0), d(2), status="Checked In", adults=1,
		                        room=make_room(PROP_A, rt, "118"), meal_plan=mp.name)
		frappe.db.delete("Reservation Night Rate", {"parent": stay.name})
		frappe.db.set_value("Reservation", stay.name, "auto_price", 0)
		return stay

	def check_missing_meal_snapshot(self, *, elements=False):
		with patch("kamra.folio._fnb_gst", return_value=5):
			stay = self.breakfast_without_locked_rates(elements=elements)
			quoted = api.rate_override_preview(stay.name, 110)
			self.assertEqual(quoted["new_amount"], 251.50)
			frappe.db.set_value("Reservation", stay.name, "quote_snapshot", None)
			preview = api.rate_override_preview(stay.name, 110)
			saved = self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 110, "RATE-PROMO", confirm_price=1)
			self.assertEqual((preview["new_amount"], saved["amount_after_tax"]), (251.50, 251.50))
			folio.post_remaining_nights(stay.reload())
			from kamra.tests.audit_fixtures import guest_folio
			self.assertEqual(frappe.db.get_value("Folio", guest_folio(stay.name), "grand_total"), 251.50)

	def test_snapshotless_manual_header_keeps_breakfast_and_tax(self):
		self.check_missing_meal_snapshot()

	def test_snapshotless_manual_header_keeps_package_addon_and_tax(self):
		self.check_missing_meal_snapshot(elements=True)

	def test_room_only_raise_within_limit_needs_no_discount_signoff(self):
		stay = self.breakfast_without_locked_rates()
		fixtures.set_setting(PROP_A, "desk_rate_raise_limit_pct", 15)
		fixtures.set_setting(PROP_A, "rate_override_limit_pct", 0)
		preview = self.as_user(fixtures.DESK, api.rate_override_preview, stay.name, 110)
		self.assertEqual((preview["current_nightly"], preview["raise_pct"], preview["reduction_pct"]), (100, 10, 0))
		self.assertEqual([n["previous_rate"] for n in preview["nights"]], [100, 100])
		self.assertFalse(preview["needs_supervisor"] or preview["needs_raise_approval"])
		self.as_user(fixtures.DESK, api.set_agreed_rate, stay.name, 110, "RATE-PROMO", confirm_price=1)

	def test_capped_decrease_unwinds_overflow_before_payer(self):
		from kamra.routing import used

		stay, payer, guest = self.routed_room_night(70)
		instruction = frappe.db.get_value("Routing Instruction", {"reservation": stay.name}, "name")
		for rate, expected in ((110, (70, 40)), (100, (70, 30)), (60, (60, 0)), (105, (70, 35))):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)
			self.assertEqual(tuple(frappe.db.get_value("Folio", name, "balance") for name in (payer, guest)),
			                 expected)
			self.assertEqual(used(instruction, d(-1)), expected[0])

	def test_capped_decrease_checks_credit_on_guest_window(self):
		from kamra.tests.audit_fixtures import post_legacy_advance

		stay, payer, guest = self.routed_room_night(70)
		post_legacy_advance(frappe.get_doc("Folio", guest), 30)
		preview = api.rate_override_preview(stay.name, 90)
		self.assertTrue(preview["needs_credit_approval"])
		self.assertEqual(preview["credit_amount"], 10)
		with self.assertRaises(frappe.PermissionError):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 90, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)
		self.assertEqual(frappe.db.get_value("Folio", payer, "balance"), 70)

	def test_manual_holiday_package_addons_match_posted_folio(self):
		from kamra.tests.audit_fixtures import guest_folio, make_room, make_room_type

		rt = make_room_type(PROP_A, "K4HOL", base_price=100)
		package = frappe.get_doc({
			"doctype": "Holiday Package", "property": PROP_A, "package_name": "K4 breakfast",
			"room_type": rt, "start_date": d(0), "end_date": d(1), "package_nights": 2, "price_2_pax": 200,
			"elements": [{"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
			              "allowance_basis": "Per Room Night", "unit_allowance": 15, "gst_rate": 5,
			              "included_in_rate": 0}],
		}).insert()
		stay = make_reservation(PROP_A, rt, d(0), d(2), status="Checked In", room=make_room(PROP_A, rt, "119"))
		self.assertEqual([n["package_id"] for n in frappe.parse_json(stay.quote_snapshot)["nightly"]], [package.name] * 2)
		frappe.db.set_value("Reservation", stay.name, "auto_price", 0)
		preview = api.rate_override_preview(stay.name, 110)
		self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 110, "RATE-PROMO", confirm_price=1)
		folio.post_remaining_nights(stay.reload())
		total = frappe.db.get_value("Folio", guest_folio(stay.name), "grand_total")
		self.assertEqual(total, 251.50)
		self.assertEqual((preview["new_amount"], stay.amount_after_tax), (total, total))
		self.assertEqual(api.rate_override_preview(stay.name, 110)["new_amount"], total)

	def test_posted_levy_inclusive_rate_is_not_a_raise(self):
		from kamra.tests.audit_fixtures import TODAY, make_property, make_room, make_room_type

		make_property(PROP_A, business_date=TODAY, currency="USD", room_levy_per_night=10, room_levy_inclusive=1)
		rt = make_room_type(PROP_A, "LEVY100", base_price=100)
		stay = make_reservation(PROP_A, rt, d(-1), d(0), status="Checked In", room=make_room(PROP_A, rt, "120"))
		folio.post_room_night(stay, d(-1))
		frappe.db.set_value("Reservation", stay.name, "auto_price", 0)
		self.assertEqual((charges(stay.name, "Room")[0].amount, charges(stay.name, "Room Levy")[0].amount), (90, 10))
		pv = self.as_user(fixtures.DESK, api.rate_override_preview, stay.name, 100)
		self.assertEqual((pv["current_nightly"], pv["raise_pct"], pv["needs_raise_approval"]), (100, 0, False))
		self.as_user(fixtures.DESK, api.set_agreed_rate, stay.name, 100, "RATE-PROMO", confirm_price=1)
		self.assertFalse(charges(stay.name, "Rate Adjustment"))
		fixtures.set_setting(PROP_A, "desk_rate_raise_limit_pct", 10)
		pv = self.as_user(fixtures.DESK, api.rate_override_preview, stay.name, 110)
		self.assertEqual((pv["raise_pct"], pv["needs_raise_approval"]), (10, False))

	def test_percent_routed_refund_round_trips_both_windows(self):
		from kamra.routing import used

		stay, payer, guest = self.routed_room_night(70, "Percent")
		instruction = frappe.db.get_value("Routing Instruction", {"reservation": stay.name}, "name")
		def balances():
			return tuple(frappe.db.get_value("Folio", name, "balance") for name in (payer, guest))

		self.assertEqual(balances(), (70, 30))
		for rate, expected in ((110, (77, 33)), (100, (70, 30)), (100.05, (70.04, 30.01)), (100, (70, 30))):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)
			self.assertEqual(balances(), expected)
			self.assertEqual(float(used(instruction, d(-1))), expected[0])

	def test_percent_routed_refund_requires_approval_on_paid_guest_window(self):
		from kamra.tests.audit_fixtures import post_legacy_advance

		stay, payer, guest = self.routed_room_night(70, "Percent")
		post_legacy_advance(frappe.get_doc("Folio", guest), 30)
		pv = api.rate_override_preview(stay.name, 90)
		self.assertEqual((pv["needs_credit_approval"], pv["credit_amount"]), (True, 3))
		def save(**approval):
			self.as_user(fixtures.DESK, api.set_agreed_rate, stay.name, 90, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1, **approval)

		with self.assertRaises(frappe.PermissionError):
			save()
		self.assertFalse(charges(stay.name, "Rate Adjustment"))
		save(supervisor=fixtures.GM, pin="4321")
		self.assertEqual(tuple(frappe.db.get_value("Folio", name, "balance") for name in (payer, guest)), (63, -3))

	def check_posted_percent_levy(self, *, auto_price, taxable=False):
		from kamra.tests.audit_fixtures import TODAY, guest_folio, make_property, make_room, make_room_type

		make_property(PROP_A, business_date=TODAY, currency="USD", rates_include_tax=int(taxable),
		              room_levy_percent=10, room_levy_taxable=1, room_levy_inclusive=1)
		rt = make_room_type(PROP_A, "LEVY10P", base_price=110, tax_percent=18 if taxable else 0)
		stay = make_reservation(PROP_A, rt, d(-1), d(0), status="Checked In", room=make_room(PROP_A, rt, "121"))
		folio.post_room_night(stay, d(-1))
		frappe.db.set_value("Reservation", stay.name, "auto_price", auto_price)
		window = guest_folio(stay.name)
		self.assertEqual(frappe.db.get_value("Folio", window, "grand_total"), 110)
		def lines(kind):
			return frappe.get_all("Folio Charge", filters={"reservation": stay.name, "charge_type": kind},
			                      fields=["name", "amount", "total"])

		levy, = lines("Room Levy")
		target = 121.02 if taxable else 121
		preview = api.rate_override_preview(stay.name, target)
		self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, target, "RATE-PROMO",
		             expected_modified=self.revision(stay.name), confirm_price=1)
		self.assertEqual((preview["new_amount"], stay.reload().amount_after_tax,
		                  frappe.db.get_value("Folio", window, "grand_total")), (target,) * 3)
		self.assertEqual(lines("Room Levy"), [levy])
		if not taxable:
			self.assertEqual(levy.amount, 10)
		adjustment, = lines("Rate Adjustment")
		self.assertEqual(round(adjustment.total, 2), round(target - 110, 2))

	def test_manual_posted_percent_levy_keeps_agreed_price(self):
		self.check_posted_percent_levy(auto_price=0)

	def test_auto_posted_percent_levy_keeps_agreed_price(self):
		self.check_posted_percent_levy(auto_price=1)

	def test_manual_posted_taxable_percent_levy_keeps_agreed_gross(self):
		self.check_posted_percent_levy(auto_price=0, taxable=True)

	def test_refund_reverses_two_payer_cents_on_a_settled_guest_window(self):
		from kamra.tests.audit_fixtures import post_legacy_advance

		stay, payer, guest = self.routed_room_night(70, "Percent")
		def balances():
			return tuple(frappe.db.get_value("Folio", name, "balance") for name in (payer, guest))

		self.assertEqual(balances(), (70, 30))
		post_legacy_advance(frappe.get_doc("Folio", guest), 30)
		for rate, expected in ((100.01, (70.01, 0)), (100.02, (70.02, 0))):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)
			self.assertEqual(balances(), expected)
		self.assertEqual([(r.parent, r.amount) for r in charges(stay.name, "Rate Adjustment")],
		                 [(payer, 0.01), (payer, 0.01)])

		preview = self.as_user(fixtures.DESK, api.rate_override_preview, stay.name, 100)
		# Exercise the actual posting even if a regression incorrectly requests a PIN.
		approval = {"supervisor": fixtures.GM, "pin": "4321"} if preview["needs_credit_approval"] else {}
		self.as_user(fixtures.DESK, api.set_agreed_rate, stay.name, 100, "RATE-PROMO",
		             expected_modified=preview["expected_modified"], confirm_price=1, **approval)
		self.assertEqual((preview["needs_credit_approval"], preview["credit_amount"], balances()),
		                 (False, 0, (70, 0)))
		refunds = [r for r in charges(stay.name, "Rate Adjustment") if r.amount < 0]
		self.assertEqual(sum(r.amount for r in refunds), -0.02)
		self.assertEqual({r.parent for r in refunds}, {payer})

		# Undo only the most recent five-cent raise, then unwind the older two.
		for rate, expected in ((100.02, (70.01, .01)), (100.04, (70.02, .02)),
		                       (100.09, (70.06, .03)), (100.04, (70.02, .02)), (100, (70, 0))):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)
			self.assertEqual(balances(), expected)

	def test_refund_reverses_posted_tax_on_each_routed_window(self):
		stay, payer, guest = self.routed_room_night(70, "Percent", tax_percent=10)

		def change(rate):
			self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
			             expected_modified=self.revision(stay.name), confirm_price=1)

		def totals():
			return [frappe.db.get_value("Folio", name, ["balance", "tax_total"]) for name in (payer, guest)]

		def adjustments():
			rows = frappe.get_all("Folio Charge", filters={"reservation": stay.name, "charge_type": "Rate Adjustment"},
			                      fields=["parent", "amount", "gst_amount"])
			return [sorted((r.amount, r.gst_amount) for r in rows if r.parent == name) for name in (payer, guest)]

		original = [(77, 7), (33, 3)]
		self.assertEqual(totals(), original)
		change(100.04)
		change(100.08)
		self.assertEqual(adjustments(), [[(.03, 0)] * 2, [(.01, 0)] * 2])
		self.assertEqual(totals(), [(77.06, 7), (33.02, 3)])
		change(100)
		self.assertEqual(totals(), original)
		self.assertEqual(adjustments(), [[(-.06, 0), (.03, 0), (.03, 0)], [(-.02, 0), (.01, 0), (.01, 0)]])

		# This raise leaves the rounding cent of GST on the guest window.
		# Two partial refunds must return that same cent exactly once.
		change(100.06)
		self.assertEqual(totals(), [(77.04, 7), (33.03, 3.01)])
		change(100.03)
		change(100)
		self.assertEqual(totals(), original)

	def test_inclusive_partial_refund_returns_gst_to_the_window_that_paid_it(self):
		from kamra.tests.audit_fixtures import TODAY, make_property

		make_property(PROP_A, business_date=TODAY, currency="USD", rates_include_tax=1)
		stay, payer, guest = self.routed_room_night(70, "Percent", base_price=110, tax_percent=10)

		def window_totals():
			return tuple(frappe.db.get_value("Folio", name, ["charges_total", "tax_total"]) for name in (payer, guest))

		original = ((70, 7), (30, 3))
		self.assertEqual(window_totals(), original)
		# At 110.06 only the guest has refundable GST. At 110.08 only the
		# payer has it and both windows also owe a partial base refund.
		for peak, raised in (
			(110.06, ((70.04, 7), (30.01, 3.01))),
			(110.08, ((70.05, 7.01), (30.02, 3))),
		):
			observed = []
			for rate in (peak, 110.05, 110):
				self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, rate, "RATE-PROMO",
				             expected_modified=self.revision(stay.name), confirm_price=1)
				observed.append(window_totals())
			self.assertEqual(observed, [raised, ((70.04, 7), (30.01, 3)), original], peak)
