from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

import frappe

from kamra import api, pricing
from kamra.ledger import ensure_default_transaction_codes
from kamra.tests.audit_fixtures import AuditTestCase, TODAY, d, ensure_user, make_property, make_room, make_room_type
from kamra.tests.test_agreed_rate import set_setting

PROP = "UT Fixed Rate Desk"


class TestBookingFixedRate(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP, country="Uganda", currency="UGX", business_date=d(0),
		              gst_rate_low=18, gst_rate_high=18, rates_include_tax=1)
		self.rt = make_room_type(PROP, base_price=250000)
		self.room = make_room(PROP, self.rt, "101")
		self.stay = dict(property=PROP, room_type=self.rt, check_in_date=d(1), check_out_date=d(4))
		self.fx = patch.object(pricing, "posting_fx_rate", return_value=(Decimal(3700), d(0)))
		self.fx.start()
		self.addCleanup(self.fx.stop)

	def quote(self, amount=60, currency="USD", basis="gross", **kwargs):
		return api.get_quote(**self.stay, fixed_rate_amount=amount, fixed_rate_basis=basis,
		                     fixed_rate_currency=currency, **kwargs)["fixed_rate"]

	def book(self, amount=60, **kwargs):
		result = api.create_booking(**self.stay, guest_name="Fixed Desk Guest", fixed_rate_amount=amount,
		                            fixed_rate_basis="gross", fixed_rate_currency="USD", **kwargs)
		return frappe.get_doc("Reservation", result["reservation"])

	def breakfast(self):
		ensure_default_transaction_codes()
		return frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Breakfast",
			"package_elements": [{"element_name": "Breakfast", "element_type": "Meal",
			                      "transaction_code": "1400", "allowance_basis": "Per Adult Night",
			                      "unit_allowance": 20000, "included_in_rate": 1, "tax_inclusive": 1}],
		}).insert().name

	def test_tankhill(self):
		plan = frappe.get_doc({"doctype": "Rate Plan", "property": PROP, "code": "BB",
		                       "rate_plan_name": "Bed and breakfast", "modifier_type": "Percent",
		                       "modifier_value": 0}).insert().name
		quote = self.quote(meal_plan=self.breakfast(), rate_plan=plan)
		self.assertEqual((quote["total_home"], quote["total_quote_currency"], quote["cut_pct"]),
		                 (666000, 180, 11.2))
		self.assertEqual(len(quote["nightly"]), 3)
		for n in quote["nightly"]:
			self.assertEqual((n["entry"], n["published"], n["meal_carved"]), (222000, 250000, 40000))
			# a new Uganda property has a 2,000 levy a night inside its prices:
			# 222,000 - 40,000 breakfast - 2,000 levy = 180,000 with 18% tax in it
			self.assertEqual((n["net"], n["tax"], n["levy"], n["levy_tax"]), (152542, 27458, 2000, 0))
			# the guest still pays the agreed price, no more
			self.assertEqual(sum(n[k] for k in ("net", "tax", "levy", "levy_tax", "meal_carved")), n["entry"])

	def test_net_and_boundary(self):
		self.assertEqual(self.quote(100000, "UGX", "net")["nightly"][0]["entry"], 118000)
		with patch.object(pricing, "room_gst_rate", side_effect=lambda p, rt, t: 10 if t < 115 else 5):
			# Slab oscillation around 108: 108 -> 118.8 -> 113.4.
			with self.assertRaisesRegex(frappe.ValidationError, "tax-slab boundary"):
				self.quote(108, "UGX", "net")

	def test_inclusive_levy_leaves_cleaning_separate(self):
		frappe.db.set_value("Property", PROP, {"room_levy_inclusive": 1, "room_levy_per_night": 1000,
		                                      "cleaning_fee": 5000, "cleaning_fee_taxable": 0})
		frappe.clear_document_cache("Property", PROP)
		q = api.get_quote(**self.stay, fixed_rate_amount=222000, fixed_rate_currency="UGX",
		                  fixed_rate_basis="gross")
		self.assertEqual(q["cleaning_fee"], 5000)
		n = q["fixed_rate"]["nightly"][0]
		self.assertGreater(n["levy"], 0)
		self.assertEqual(sum(n[k] for k in ("net", "tax", "levy", "levy_tax")), n["entry"])

	def test_package_guard(self):
		with self.assertRaisesRegex(frappe.ValidationError, "below the breakfast/package"):
			self.quote(40000, "UGX", meal_plan=self.breakfast())

	@contextmanager
	def exchange_rows(self, rows):
		"""Exercise the posting policy against ERPNext-shaped rows on standalone Frappe."""
		from kamra.tests.rate_matrix_harness import RateMatrixHarness

		self.fx.stop()
		get_all, get_value, exists = frappe.get_all, frappe.db.get_value, frappe.db.exists

		def select(doctype, filters=None, **kwargs):
			if doctype != "Currency Exchange":
				return get_all(doctype, filters=filters, **kwargs)
			predicates = dict(filters)
			date = predicates.get("date")
			if isinstance(date, list) and date[0] == "<=":
				predicates.pop("date")
				return [r for r in rows if r.date <= date[1] and RateMatrixHarness.matches(r, predicates)]
			return [r for r in rows if RateMatrixHarness.matches(r, predicates)]

		def value(dt, filters=None, fieldname="name", **kwargs):
			if dt == "Currency Exchange":
				return next((r[fieldname] for r in select(dt, filters)), None)
			return get_value(dt, filters, fieldname, **kwargs)

		with patch.object(frappe, "get_all", side_effect=select), patch.object(
			frappe.db, "exists", side_effect=lambda *a, **k: a == ("DocType", "Currency Exchange") or exists(*a, **k)
		), patch.object(frappe.db, "get_value", side_effect=value), patch.object(
			pricing, "workflow_state_field", return_value="workflow_state"
		), patch.object(pricing, "_fx_stale_window", return_value=2):
			yield

	def exchange(self, currency, date, state):
		return frappe._dict(name=f"UT-{currency}-{date}", from_currency=currency, to_currency="UGX",
		                    date=date, workflow_state=state, for_selling=1, exchange_rate=3700)

	def test_unusable_posting_rates(self):
		from kamra.fixed_rate import posting_terms
		with self.exchange_rows([self.exchange("EUR", d(-4), "Approved"), self.exchange("GBP", d(0), "Draft")]):
			for currency, status in (("USD", "Missing"), ("EUR", "Stale"), ("GBP", "Unapproved")):
				with self.subTest(currency=currency):
					self.assertEqual(pricing.posting_fx_status(PROP, currency, d(0))["status"], status)
					with self.assertRaisesRegex(frappe.ValidationError, f"No {currency} exchange rate is available"):
						posting_terms(PROP, currency, d(0), "UGX")

	def test_posting_source_is_the_approved_selling_row(self):
		from kamra.fixed_rate import posting_terms
		approved = self.exchange("USD", d(0), "Approved")
		draft = self.exchange("USD", d(0), "Draft")
		draft.name = "UT-draft"
		with self.exchange_rows([draft, approved]):
			self.assertEqual(posting_terms(PROP, "USD", d(0), "UGX"), (Decimal(3700), d(0), approved.name))

	def test_booking_snapshot_and_audit(self):
		doc = self.book(fixed_rate_reason_code="RATE-PROMO", fixed_rate_note="Desk quote")
		self.assertTrue(doc.fixed_rate and doc.auto_price)
		self.assertEqual(doc.agreed_rate, 222000)
		self.assertEqual([n.rate_code_amount for n in doc.night_rates], [250000] * 3)
		snap = pricing.saved_contract_tariff(doc)["agreed_override"]
		self.assertEqual((snap["currency"], snap["amount"], snap["basis"], snap["fx_rate"]),
		                 ("USD", 60, "gross", 3700))
		self.assertTrue({"fx_date", "fx_source", "home_amount", "published_home", "reason_code",
		                 "note", "set_by", "set_at", "policy_state"} <= snap.keys())
		self.assertIsNone(pricing.contract_fx_context(doc, "Fixed at Check In"))
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": doc.name,
		                                                      "action_type": "fixed_rate_set"}))

	def test_governed_cut(self):
		with patch.object(api, "_can_set_rate", return_value=False):
			set_setting(PROP, "approval_pin_rates", 1)
			self.assertTrue(self.quote()["needs_supervisor"])
			set_setting(PROP, "approval_pin_rates", 0)
			self.assertTrue(self.quote()["approval_waived_by_policy"])
			doc = self.book(fixed_rate_reason_code="RATE-PROMO")
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": doc.name,
		                                                      "action_type": "approval_waived_by_policy"}))

	def test_raise_limit_and_reason(self):
		with patch.object(api, "_can_set_rate", return_value=False):
			for limit, amount in ((0, 68), (10, 80)):
				set_setting(PROP, "desk_rate_raise_limit_pct", limit)
				with self.assertRaises(frappe.PermissionError):
					self.book(amount, fixed_rate_reason_code="RATE-PROMO")
			with self.assertRaises(frappe.ValidationError):
				self.book(70)
			self.assertEqual(self.book(70, fixed_rate_reason_code="RATE-PROMO").agreed_rate, 259000)

	def test_exclusivity(self):
		for other in ({"discount_value": 1}, {"night_prices": [{"date": d(1), "price": 100}]}):
			with self.subTest(other=other), self.assertRaisesRegex(
				frappe.ValidationError, "A fixed rate replaces discounts and typed prices; use one."
			):
				self.book(**other)

	def test_options_and_guest_search(self):
		options = api.booking_options(PROP)
		self.assertTrue({"salutations", "price_currencies", "desk_limit_pct", "desk_rate_raise_limit_pct",
		                 "rates_include_tax", "fixed_rate_reason_codes"} <= options.keys())
		salutation = frappe.get_doc({"doctype": "Salutation", "salutation": "UT Dr"}).insert().name
		doc = self.book(fixed_rate_reason_code="RATE-PROMO", salutation=salutation)
		self.assertEqual(doc.salutation, salutation)
		self.assertEqual(next(row.salutation for row in api.guest_search("Fixed Desk") if row.name == doc.guest),
		                 salutation)

	def test_available_third_currency(self):
		doc = self.book(fixed_rate_reason_code="RATE-PROMO")
		self.assertEqual(api.rate_override_preview(doc.name, 59, "EUR")["override_currency"], "EUR")
		with patch.object(pricing, "posting_fx_rate", return_value=None), self.assertRaises(frappe.ValidationError):
			api.rate_override_preview(doc.name, 59, "GBP")

	def test_memo(self):
		from kamra.fixed_rate import format_fixed_rate_memo
		ct = {"agreed_override": {"currency": "USD", "amount": 60, "fx_rate": 3700}}
		self.assertEqual(format_fixed_rate_memo(ct, "UGX"), "Quoted USD 60.00 @ 3,700")
		self.assertIsNone(format_fixed_rate_memo(ct, "USD"))

	def test_group_and_walk_in(self):
		common = dict(fixed_rate_amount=240000, fixed_rate_basis="gross", fixed_rate_currency="UGX")
		res = api.create_group_booking(PROP, "Fixed rooms", d(2), d(5),
		                               [{"room_type": self.rt, **common}], "Group guest",
		                               fixed_rate_reason_code="RATE-PROMO")
		self.assertEqual(frappe.db.get_value("Reservation", res["created"][0], "agreed_rate"), 240000)
		with patch("kamra.business_date.effective_walk_in_check_in", return_value=d(0)):
			res = api.walk_in(PROP, self.rt, self.room, d(1), "Walk in guest", defer_check_in=1,
			                  fixed_rate_reason_code="RATE-PROMO", **common)
		self.assertEqual(frappe.db.get_value("Reservation", res["reservation"], "agreed_rate"), 240000)

	def test_agent_contract(self):
		from kamra.mcp_tools import TOOLS
		booking = next(tool for tool in TOOLS if tool.name == "create_booking")
		self.assertFalse(any(key.startswith("fixed_rate") for key in booking.parameters))
		with patch("kamra.approval_policy.is_agent_origin", return_value=True), self.assertRaises(frappe.PermissionError):
			self.book(fixed_rate_reason_code="RATE-PROMO")

	def test_levy_preview_matches_booked_night_components(self):
		frappe.db.set_value("Property", PROP, {"room_levy_inclusive": 1, "room_levy_per_night": 1000})
		frappe.clear_document_cache("Property", PROP)
		preview = self.quote()["nightly"]
		doc = self.book(fixed_rate_reason_code="RATE-PROMO")
		booked = frappe.parse_json(doc.quote_snapshot)["nightly"]
		for row, saved in zip(preview, booked, strict=True):
			self.assertEqual((row["date"], row["net"], row["tax"]),
			                 (saved["date"], saved["room_net"], saved["room_tax"]))

	def test_half_cent_quote_is_rounded_before_conversion(self):
		from kamra.fixed_rate import format_fixed_rate_memo
		doc = self.book("60.005", fixed_rate_reason_code="RATE-PROMO")
		snapshot = pricing.saved_contract_tariff(doc)
		self.assertEqual(snapshot["agreed_override"]["amount"], 60.01)
		self.assertEqual(doc.agreed_rate, 222037)
		self.assertEqual(format_fixed_rate_memo(snapshot, "UGX"), "Quoted USD 60.01 @ 3,700")

	def test_contract_is_only_the_reference_for_a_fixed_quote(self):
		reference = pricing.quote_with_contract(**self.stay)
		reference.update(agreed_rate=250000, tariff={"nightly": 250000})
		with patch.object(pricing, "quote_with_contract", return_value=reference):
			quote = api.get_quote(**self.stay, fixed_rate_amount=60, fixed_rate_currency="USD")
		self.assertEqual(quote["agreed_rate"], 222000)
		self.assertEqual(quote["fixed_rate"]["nightly"][0]["published"], 250000)

	def test_each_fixed_night_is_audited(self):
		preview = self.quote()
		doc = self.book(fixed_rate_reason_code="RATE-PROMO")
		log = frappe.db.get_value("Agent Action Log", {"reference_name": doc.name, "action_type": "fixed_rate_set"},
		                          "after_snapshot")
		self.assertEqual(frappe.parse_json(log)["nightly"], preview["nightly"])

	def published_booking(self):
		return api.create_booking(**self.stay, guest_name="Existing Desk Guest")["reservation"]

	def test_desk_can_lower_above_card_when_raise_limit_zero(self):
		name = self.published_booking()
		api.set_agreed_rate(name, 300000, "RATE-PROMO", confirm_price=1)
		set_setting(PROP, "desk_rate_raise_limit_pct", 0)
		with patch.object(api, "_can_set_rate", return_value=False):
			result = api.set_agreed_rate(name, 280000, "RATE-PROMO", confirm_price=1)
		self.assertEqual(result["agreed_rate"], 280000)
		self.assertFalse(result["approver"])

	def test_privileged_eve_preview_and_commit(self):
		name = self.published_booking()
		with patch.dict(frappe.flags, kamra_agent_origin="eve"):
			with self.assertRaises(frappe.PermissionError):
				api.set_agreed_rate(name, 260000, "RATE-PROMO", confirm_price=1)
			preview = api.rate_override_preview(name, 260000)
			self.assertTrue(preview["agent"])
			self.assertFalse(preview["can_set_rate"])
			self.assertFalse(preview["raise_allowed"])

	def test_existing_stay_waiver_is_immutable(self):
		name = self.published_booking()
		set_setting(PROP, "approval_pin_rates", 0)
		with patch.object(api, "_can_set_rate", return_value=False):
			self.assertTrue(api.set_agreed_rate(name, 200000, "RATE-PROMO", confirm_price=1)["ok"])
		log = frappe.db.get_value("Agent Action Log", {"reference_name": name, "action_type": "approval_waived_by_policy"})
		self.assertTrue(log)
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Agent Action Log", log)

	def test_existing_stay_raise_limit_and_reason(self):
		name = self.published_booking()
		set_setting(PROP, "desk_rate_raise_limit_pct", 10)
		with patch.object(api, "_can_set_rate", return_value=False):
			with self.assertRaises(frappe.ValidationError):
				api.set_agreed_rate(name, 260000, "", confirm_price=1)
			self.assertTrue(api.set_agreed_rate(name, 275000, "RATE-PROMO", confirm_price=1)["ok"])
			with self.assertRaises(frappe.PermissionError):
				api.set_agreed_rate(name, 280000, "RATE-PROMO", confirm_price=1)

	def test_group_salutation_only_applies_to_booking_guest(self):
		make_room(PROP, self.rt, "102")
		title = frappe.get_doc({"doctype": "Salutation", "salutation": "UT Dr"}).insert().name
		out = api.create_group_booking(PROP, "Two guests", d(1), d(3),
			[{"room_type": self.rt}, {"room_type": self.rt, "guest_name": "Different Guest"}],
			"Booking Guest", salutation=title)
		first, other = (frappe.get_doc("Reservation", name) for name in out["created"])
		self.assertEqual(first.salutation, title)
		self.assertFalse(frappe.db.get_value("Guest", other.guest, "salutation"))

	def supervisor(self):
		user = "ut.fixed.super@test.local"
		ensure_user(user, ["Hotel Admin"])
		frappe.db.delete("Cashier PIN", {"name": user})
		frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": "4321"}).insert(ignore_permissions=True)
		return user

	def test_group_fixed_row_must_be_authorized(self):
		make_room(PROP, self.rt, "102")
		rooms = [{"room_type": self.rt}, {"room_type": self.rt, "fixed_rate_amount": 200000}]
		with patch.object(api, "_can_set_rate", return_value=False):
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				api.create_group_booking(PROP, "Denied group", d(1), d(3), rooms, "Guest",
				                         fixed_rate_reason_code="RATE-PROMO")
			self.assertFalse(frappe.db.exists("Group Booking", {"group_name": "Denied group"}))
			rooms[1].update(supervisor_user=self.supervisor(), supervisor_pin="4321")
			out = api.create_group_booking(PROP, "Signed group", d(1), d(3), rooms, "Guest",
			                               fixed_rate_reason_code="RATE-PROMO")
			self.assertEqual(len(out["created"]), 2)

	def test_supervisor_reason_within_desk_limit(self):
		set_setting(PROP, "rate_override_limit_pct", 50)
		kwargs = dict(fixed_rate_reason_code="RATE-MGR", fixed_rate_note="Special rate")
		with patch.object(api, "_can_set_rate", return_value=False):
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				self.book(**kwargs)
			set_setting(PROP, "approval_pin_rates", 0)
			doc = self.book(**kwargs)
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": doc.name,
		                                                      "action_type": "approval_waived_by_policy"}))

	def test_optional_booking_pin_must_verify(self):
		set_setting(PROP, "approval_pin_rates", 0)
		user = self.supervisor()
		with patch.object(api, "_can_set_rate", return_value=False):
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				self.book(fixed_rate_reason_code="RATE-PROMO", supervisor_user=user, supervisor_pin="0000")
			doc = self.book(fixed_rate_reason_code="RATE-PROMO", supervisor_user=user, supervisor_pin="4321")
		log = frappe.db.get_value("Agent Action Log", {"reference_name": doc.name, "action_type": "fixed_rate_set"}, "approver")
		self.assertEqual(log, user)

	def test_optional_existing_stay_pin_must_verify(self):
		name = self.published_booking()
		user = self.supervisor()
		set_setting(PROP, "approval_pin_rates", 0)
		with patch.object(api, "_can_set_rate", return_value=False):
			with self.assertRaises((frappe.PermissionError, frappe.ValidationError)):
				api.set_agreed_rate(name, 200000, "RATE-PROMO", confirm_price=1, supervisor=user, pin="0000")
			result = api.set_agreed_rate(name, 200000, "RATE-PROMO", confirm_price=1, supervisor=user, pin="4321")
			self.assertEqual(result["approver"], user)

	def test_booking_preview_offers_same_eligible_supervisors_as_existing_stay(self):
		approver = self.supervisor()
		name = self.published_booking()
		with patch.object(api, "_can_set_rate", return_value=False):
			expected = api.rate_override_preview(name, 222000)["supervisors"]
			quote = self.quote()
		self.assertTrue(quote["needs_supervisor"])
		self.assertIn(approver, [row["user"] for row in expected])
		self.assertEqual(quote["supervisors"], expected)

	def test_existing_stay_offers_same_posting_currencies_as_booking(self):
		name = self.published_booking()
		rates = [{"currency": "USD", "status": "Available", "rate": 3700, "date": d(0)},
		         {"currency": "EUR", "status": "Stale", "rate": None, "date": d(-3)},
		         {"currency": "GBP", "status": "Missing", "rate": None, "date": None}]
		with patch("kamra.ledger.list_exchange_rates", return_value={"posting_rates": rates, "business_date": d(0)}):
			expected = api.booking_options(PROP)["price_currencies"]
			preview = api.rate_override_preview(name, 222000)
		self.assertEqual(preview["price_currencies"], expected)
		self.assertEqual(
			preview["price_currencies"][1:],
			[
				{**rates[0], "rate_date": d(0), "age_days": 0, "stale": False},
				{**rates[1], "rate_date": d(-3), "age_days": 3, "stale": False},
				{**rates[2], "rate_date": None, "age_days": None, "stale": False},
			],
		)

	def test_group_room_terms_and_signatures(self):
		make_room(PROP, self.rt, "102")
		plans = [frappe.get_doc({"doctype": "Rate Plan", "property": PROP, "code": code,
		                         "rate_plan_name": code, "modifier_type": "Percent", "modifier_value": 0}
		                        ).insert().name for code in ("GROUP", "ROOM")]
		group_manager = self.supervisor()
		room_manager = "ut.fixed.room@test.local"
		ensure_user(room_manager, ["Hotel Admin"])
		frappe.get_doc({"doctype": "Cashier PIN", "user": room_manager, "pin": "2857"}).insert()
		row = dict(room_type=self.rt, fixed_rate_amount=200000)
		rooms = [{**row, "supervisor_user": group_manager, "supervisor_pin": "4321"},
		         {**row, "rate_plan": plans[1], "fixed_rate_reason_code": "RATE-MGR",
		               "fixed_rate_note": "Room terms", "supervisor_user": room_manager, "supervisor_pin": "2857"}]
		with patch.object(api, "_can_set_rate", return_value=False):
			out = api.create_group_booking(PROP, "Row terms", d(1), d(3), rooms, "Guest", rate_plan=plans[0],
			                               fixed_rate_reason_code="RATE-PROMO", fixed_rate_note="Group terms")
		docs = [frappe.get_doc("Reservation", name) for name in out["created"]]
		self.assertEqual([doc.rate_plan for doc in docs], plans)
		self.assertEqual([doc.status for doc in docs], ["Confirmed", "Confirmed"])
		snaps = [pricing.saved_contract_tariff(doc)["agreed_override"] for doc in docs]
		self.assertEqual([(s["reason_code"], s["note"]) for s in snaps],
		                 [("RATE-PROMO", "Group terms"), ("RATE-MGR", "Room terms")])
		self.assertEqual([frappe.db.get_value("Agent Action Log", {"reference_name": doc.name,
		                  "action_type": "fixed_rate_set"}, "approver") for doc in docs],
		                 [group_manager, room_manager])

	def test_group_refuses_wrong_row_pin_even_with_valid_group_pin(self):
		make_room(PROP, self.rt, "102")
		manager = self.supervisor()
		rooms = [{"room_type": self.rt}, {"room_type": self.rt, "fixed_rate_amount": 200000,
		                                  "supervisor_user": manager, "supervisor_pin": "0000"}]
		with patch.object(api, "_can_set_rate", return_value=False):
			with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
				api.create_group_booking(PROP, "Row refused", d(1), d(3), rooms, "Guest",
				                         fixed_rate_reason_code="RATE-PROMO", supervisor=manager, supervisor_pin="4321")
		self.assertFalse(frappe.db.exists("Group Booking", {"group_name": "Row refused"}))

	def test_group_hold(self):
		out = api.create_group_booking(PROP, "Group hold", d(1), d(3), [{"room_type": self.rt}], "Guest",
		                               status="Held")
		self.assertEqual(frappe.db.get_value("Reservation", out["created"][0], "status"), "Held")
		self.assertEqual(frappe.db.get_value("Group Booking", out["group_booking"], "status"), "Open")

	def test_group_refuses_invalid_status_before_writing(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Confirmed or Held"):
			api.create_group_booking(PROP, "Invalid status", d(1), d(3), [{"room_type": self.rt}], "Guest",
			                         status="Checked In")
		self.assertFalse(frappe.db.exists("Group Booking", {"group_name": "Invalid status"}))
