"""P12: OPERA Restrictions Matrix & Editable BAR Calendar.

Live Frappe v16 / MariaDB 11.8.9 integration tests (zero DB mocks):
- 4-level specificity precedence:
  (property, rate_plan, room_type, date)
    > (property, rate_plan, NULL, date)
    > (property, NULL, room_type, date)
    > (property, NULL, NULL, date)
- Enforcement of Stop-Sell, CTA, CTD, MinLOS (arrival + stay-through), and MaxLOS
  across Desk (create_booking), Walk-in (walk_in), Direct Booking (public_api.search_stay
  & public_api.book), with Waitlist and unchanged-stay edit exemptions.
- Atomic bulk_grid_update for BAR + Restrictions across UGX (0dp), USD (2dp), KWD (3dp)
  with weekday filters, rate_calendar() & rate_options() integration, audit logging,
  and ARI outbox enqueue.
- Role and multi-property User Permission isolation.
"""

from __future__ import annotations

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, nowdate

from kamra import api, public_api, rates
from kamra.restrictions import (
	StayRestrictionError,
	bulk_grid_update,
	bulk_set_restrictions,
	calendar_restrictions,
	evaluate_stay_restrictions,
	resolve_night_restrictions,
)
from kamra.settings import clear_cache, write_kv


def day(offset: int) -> str:
	return str(add_days(nowdate(), offset))


class RestrictionsMatrixTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.local.lang = "en"

	def tearDown(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore test user

	def _make_hotel(self, *, currency: str = "USD", country: str = "United States",
	                base_price: float = 120.0, tax: float = 0.0, with_channex: bool = False):
		if frappe.db.exists("Currency", currency):
			frappe.db.set_value("Currency", currency, "enabled", 1)
		tag = frappe.generate_hash(length=6).upper()
		prop = frappe.get_doc({
			"doctype": "Property",
			"property_name": f"TEST RST {currency} {tag}",
			"country": country,
			"currency": currency,
			"rates_include_tax": 0,
			"gst_rate_low": tax,
			"gst_rate_high": tax,
			"booking_engine_enabled": 1,
			"booking_mode": "Instant",
			"booking_payment_mode": "Pay at hotel",
			"business_date": nowdate(),
		}).insert(ignore_permissions=True).name
		write_kv(prop, "rate_plan_required", 0)
		clear_cache(prop)

		std = frappe.get_doc({
			"doctype": "Room Type",
			"property": prop,
			"room_type_code": f"STD{tag}",
			"room_type_name": "Standard",
			"base_price": base_price,
			"base_occupancy": 2,
			"adults_capacity": 2,
		}).insert(ignore_permissions=True).name

		dlx = frappe.get_doc({
			"doctype": "Room Type",
			"property": prop,
			"room_type_code": f"DLX{tag}",
			"room_type_name": "Deluxe",
			"base_price": base_price * 1.5,
			"base_occupancy": 2,
			"adults_capacity": 2,
		}).insert(ignore_permissions=True).name

		dlx_rooms = []
		for prefix, rt in (("S", std), ("D", dlx)):
			for i in range(3):
				room_doc = frappe.get_doc({
					"doctype": "Room",
					"property": prop,
					"room_type": rt,
					"room_number": f"{tag}-{prefix}{i + 1}",
					"housekeeping_status": "Clean",
				}).insert(ignore_permissions=True)
				if rt == dlx:
					dlx_rooms.append(room_doc.name)

		rp = frappe.get_doc({
			"doctype": "Rate Plan",
			"property": prop,
			"rate_plan_name": f"Corporate {tag}",
			"code": f"CRP{tag}",
			"modifier_type": "Percent",
			"modifier_value": -10,
		}).insert(ignore_permissions=True).name

		conn = None
		if with_channex:
			conn = frappe.get_doc({
				"doctype": "Channel Manager Connection",
				"property": prop,
				"provider": "Channex",
				"active": 1,
				"external_property_id": f"cx-{tag}",
				"webhook_secret": "rst-secret",
				"ari_batch_seconds": 0,
			}).insert(ignore_permissions=True)
			frappe.get_doc({
				"doctype": "Channel Room Mapping",
				"connection": conn.name,
				"room_type": std,
				"external_room_id": f"rt-std-{tag}",
				"external_rate_id": f"rp-std-{tag}",
				"external_currency": currency,
				"rate_plan": None,
			}).insert(ignore_permissions=True)
			frappe.db.delete("Channel ARI Outbox", {"connection": conn.name})

		return frappe._dict(
			property=prop, std=std, dlx=dlx, dlx_room=dlx_rooms[0],
			rate_plan=rp, conn=conn, tag=tag,
		)

	def _make_user(self, email: str, roles: list[str], allowed_property: str | None = None) -> str:
		if not frappe.db.exists("User", email):
			user = frappe.get_doc({
				"doctype": "User",
				"email": email,
				"first_name": email.split("@")[0],
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}).insert(ignore_permissions=True)
		else:
			user = frappe.get_doc("User", email)
			user.set("roles", [{"role": r} for r in roles])
			user.save(ignore_permissions=True)
		frappe.db.delete("User Permission", {"user": email, "allow": "Property"})
		if allowed_property:
			frappe.get_doc({
				"doctype": "User Permission",
				"user": email,
				"allow": "Property",
				"for_value": allowed_property,
				"apply_to_all_doctypes": 1,
			}).insert(ignore_permissions=True)
		return user.name

	def test_document_insert_enforces_resolved_plan_controls(self):
		h = self._make_hotel()
		write_kv(h.property, "rate_plan_required", 1)
		clear_cache(h.property)
		frappe.db.set_value("Rate Plan", h.rate_plan, {"is_default": 1, "min_stay_through": 14})
		guest = frappe.get_doc({"doctype": "Guest", "first_name": "Direct", "last_name": "Guest"}).insert()
		for code in ("min_stay_through", "stop_sell", "cta"):
			with self.subTest(code=code):
				if code != "min_stay_through":
					frappe.db.set_value("Rate Plan", h.rate_plan, "min_stay_through", 0)
					bulk_set_restrictions(h.property, day(4), day(4), rate_plan=h.rate_plan,
					                      stop_sell=int(code == "stop_sell"), cta=int(code == "cta"))
				ev = evaluate_stay_restrictions(h.property, h.std, day(4), day(5), h.rate_plan)
				self.assertEqual([v["code"] for v in ev["violations"]], [code])
				doc = frappe.get_doc({"doctype": "Reservation", "property": h.property, "guest": guest.name,
				                      "room_type": h.std, "status": "Confirmed", "adults": 1,
				                      "check_in_date": day(4), "check_out_date": day(5)})
				with self.assertRaises(StayRestrictionError):
					doc.insert()

	def test_tariff_on_base_requires_flat_billing_on_descendants(self):
		h = self._make_hotel()
		base = frappe.get_doc("Rate Plan", h.rate_plan)
		parent = base.name
		for code in ("CHILD", "GRANDCHILD"):
			child = frappe.copy_doc(base)
			child.update({"code": code, "rate_plan_name": code, "base_rate_plan": parent,
			              "billing_basis": "Block" if code == "GRANDCHILD" else "Nightly", "stay_type": "Day Use"})
			parent = child.insert().name
		base.custom_tariff_price_list = "Approved"
		with self.assertRaisesRegex(frappe.ValidationError, "flat"):
			base.validate_derived_plans()

	def test_new_non_tariff_requires_explicit_plan_governance(self):
		from unittest.mock import patch
		h = self._make_hotel()
		plan = frappe.copy_doc(frappe.get_doc("Rate Plan", h.rate_plan))
		plan.update({"code": "DAY", "rate_plan_name": "Day", "stay_type": "Day Use"})
		with patch("kamra.rates.all_active_plans_use_tariffs", return_value=True):
			with self.assertRaisesRegex(frappe.ValidationError, "Enable Rate Plan Required"):
				plan.insert()
			write_kv(h.property, "rate_plan_required", 1)
			clear_cache(h.property)
			plan.insert()

	def test_required_default_never_substitutes_a_promotion_or_signoff_plan(self):
		from kamra.pricing import resolve_booking_rate_plan
		from kamra.rate_plan_eligibility import RatePlanStayTypeError
		h = self._make_hotel()
		write_kv(h.property, "rate_plan_required", 1)
		clear_cache(h.property)
		frappe.db.set_value("Rate Plan", h.rate_plan, {"stay_type": "Day Use", "is_default": 1})
		other = frappe.copy_doc(frappe.get_doc("Rate Plan", h.rate_plan))
		other.update({"code": "PROMO", "rate_plan_name": "A promotion", "is_default": 0, "stay_type": "Overnight"})
		other.insert()
		args = (h.property, h.std, day(4), day(5))
		for signoff in (False, True):
			if signoff:
				frappe.db.set_value("Rate Plan", h.rate_plan, {"is_default": 0})
				frappe.db.set_value("Rate Plan", other.name, {"is_default": 1, "rate_category": "Complimentary"})
			with self.assertRaises(RatePlanStayTypeError):
				resolve_booking_rate_plan(*args)
			self.assertIsNone(api.booking_options(h.property)["default_plan_by_stay_type"]["overnight"])
			available = rates.rate_options(*args)
			self.assertIsNone(available["default_plan"])
			self.assertIsNone(available["pricing_plan"])
			self.assertEqual(resolve_booking_rate_plan(*args, rate_plan=other.name), other.name)

	def test_override_role_policy_restricts_editors_validates_roles_and_can_be_disabled(self):
		from kamra import settings
		from kamra.restrictions import restriction_authority, restriction_roles
		h = self._make_hotel()
		key = "restriction_override_roles"
		module, spec = settings.SETTINGS[key]
		self.assertFalse(settings.can_edit_setting(spec, {"Finance"}))
		self.assertTrue(settings.can_edit_setting(spec, {"Hotel Admin"}))
		for bad in ("All", "Guest", "Front Desk", "Desk User", "Nonexistent approval role"):
			with self.assertRaises(frappe.ValidationError):
				settings.save_settings(h.property, module.id, {key: bad})
		settings.save_settings(h.property, module.id, {key: "Revenue Manager"})
		self.assertEqual(restriction_roles(h.property), ("Revenue Manager",))
		settings.save_settings(h.property, module.id, {key: ""})
		self.assertEqual(settings._values(h.property, module)[key], "")
		self.assertEqual(restriction_authority(h.property), {
			"can_override_restrictions": False,
			"restriction_supervisors": [],
			"needs_supervisor": True,
			"supervisors": [],
			"approval_waived_by_policy": False,
			"policy_state": None,
		})

	def test_migration_without_billing_basis_preserves_configured_types(self):
		from unittest.mock import patch
		from kamra.patches.v48.rate_plan_stay_type import execute
		frappe.db._cursor.execute("create temporary table `tabRate Plan` (name varchar(40), stay_type varchar(40))")
		try:
			frappe.db.sql("insert into `tabRate Plan` values ('A', ''), ('B', 'Day Use')")
			with patch.object(frappe.db, "has_column", side_effect=lambda dt, col: col == "stay_type"):
				execute()
				execute()
			self.assertEqual(frappe.db.sql("select stay_type from `tabRate Plan` order by name"), (("Overnight and Day Use",), ("Day Use",)))
		finally:
			frappe.db._cursor.execute("drop temporary table `tabRate Plan`")

	def test_override_requires_review_of_every_current_violation(self):
		h = self._make_hotel()
		bulk_set_restrictions(h.property, day(4), day(4), cta=1)
		approved = [{"code": "cta", "date": day(4)}]
		args = dict(property=h.property, room_type=h.std, check_in_date=day(4), check_out_date=day(5),
		            rate_plan=h.rate_plan, guest_name="Date-specific approval", phone="+12025550129",
		            restriction_override_reason="Manager release")
		with self.assertRaises(StayRestrictionError):
			api.create_booking(**args)
		bulk_set_restrictions(h.property, day(4), day(4), cta=1, stop_sell=1)
		with self.assertRaises(StayRestrictionError):
			api.create_booking(**args, restriction_override_violations=approved)
		approved.append({"code": "stop_sell", "date": day(3)})
		with self.assertRaises(StayRestrictionError):
			api.create_booking(**args, restriction_override_violations=approved)
		approved.append({"code": "stop_sell", "date": day(4)})
		self.assertTrue(api.create_booking(**args, restriction_override_violations=approved)["reservation"])

	def test_request_stages_consumes_and_scrubs_restriction_pin(self):
		from unittest.mock import patch
		from werkzeug.wrappers import Request
		from kamra.authz import _PinSecret, prepare_pin_request, scrub_pin_arguments

		@scrub_pin_arguments
		def consume(restriction_supervisor_pin=None, keep=None):
			self.assertIsInstance(restriction_supervisor_pin, _PinSecret)
			self.assertEqual(keep, "note")
			return restriction_supervisor_pin.reveal()

		path = f"/api/method/{consume.__module__}.consume"
		payload = {"keep": "note", "restriction_supervisor_pin": "2468"}
		for params in ({"json": payload}, {"data": payload}):
			with self.subTest(media=next(iter(params))):
				request = Request.from_values(path=path, method="POST", **params)
				request.get_data()
				form = frappe._dict(request.get_json() if request.is_json else request.form)
				with patch.object(frappe.local, "request", request, create=True), patch.object(frappe.local, "form_dict", form):
					prepare_pin_request()
					self.assertNotIn("restriction_supervisor_pin", form)
					self.assertIsInstance(frappe.local.kamra_pin_arguments[1]["restriction_supervisor_pin"], _PinSecret)
					self.assertEqual(consume(**form), "2468")
					self.assertIsNone(frappe.local.kamra_pin_arguments)
					self.assertNotIn(b"2468", request.get_data())
					self.assertEqual(dict(request.get_json() if request.is_json else request.form), {"keep": "note"})

	def test_permanent_stay_range_is_consistent(self):
		h = self._make_hotel()
		plan = frappe.get_doc("Rate Plan", h.rate_plan)
		plan.min_stay_through, plan.max_stay_through = 4, 3
		with self.assertRaisesRegex(frappe.ValidationError, "maximum"):
			plan.save()
		plan.reload()
		for low, high in ((4, 4), (0, 3), (4, 0)):
			plan.min_stay_through, plan.max_stay_through = low, high
			plan.save()

	def test_day_use_applies_stop_sell_and_cta_only(self):
		h = self._make_hotel()
		arrival = day(5)
		bulk_set_restrictions(h.property, arrival, arrival, ctd=1, min_los=3, max_los=7)
		self.assertTrue(evaluate_stay_restrictions(h.property, h.std, arrival, arrival)["allowed"])
		bulk_set_restrictions(h.property, arrival, arrival, room_type=h.std, stop_sell=1, cta=1)
		result = evaluate_stay_restrictions(h.property, h.std, arrival, arrival)
		self.assertEqual({v["code"] for v in result["violations"]}, {"cta", "stop_sell"})

	def test_permanent_stay_through_controls(self):
		h = self._make_hotel()
		frappe.db.set_value("Rate Plan", h.rate_plan, {"min_stay_through": 14, "max_stay_through": 21})
		def violations(length):
			result = evaluate_stay_restrictions(h.property, h.std, day(5), day(5 + length), h.rate_plan)
			return {v["code"] for v in result["violations"]}
		self.assertEqual(violations(1), {"min_stay_through"})
		self.assertEqual(violations(22), {"max_stay_through"})
		self.assertFalse(violations(14))
		bulk_set_restrictions(h.property, day(5), day(5), min_los=5)
		self.assertEqual(violations(1), {"min_stay_through", "min_los"})

	def test_stay_type_patch_preserves_configured_plans(self):
		from kamra.patches.v48 import rate_plan_stay_type
		h = self._make_hotel()
		for basis, expected in (("Nightly", "Overnight and Day Use"), ("Hourly", "Day Use"), ("Block", "Day Use")):
			frappe.db.set_value("Rate Plan", h.rate_plan, {"billing_basis": basis, "stay_type": ""})
			rate_plan_stay_type.execute()
			self.assertEqual(frappe.db.get_value("Rate Plan", h.rate_plan, "stay_type"), expected)
		frappe.db.set_value("Rate Plan", h.rate_plan, {"billing_basis": "Nightly", "stay_type": "Day Use"})
		rate_plan_stay_type.execute()
		self.assertEqual(frappe.db.get_value("Rate Plan", h.rate_plan, "stay_type"), "Day Use")

	def test_dates_govern_quote_and_rate_pickers(self):
		h = self._make_hotel()
		frappe.db.set_value("Rate Plan", h.rate_plan, {"stay_type": "Day Use", "is_default": 1})
		day_plan = h.rate_plan
		night_plan = frappe.copy_doc(frappe.get_doc("Rate Plan", day_plan))
		night_plan.update({"code": "NIGHT", "rate_plan_name": "Night rate", "stay_type": "Overnight", "is_default": 0})
		night_plan.insert()
		options = api.booking_options(h.property)
		self.assertEqual(options["default_plan_by_stay_type"], {"day_use": day_plan, "overnight": None})
		for length, name, stay in ((0, day_plan, "Day Use"), (1, night_plan.name, "Overnight")):
			r = rates.rate_options(h.property, h.std, day(4), day(4 + length))
			self.assertEqual(r["stay_type"], stay)
			self.assertEqual([(p["name"], p["sellable"]) for p in r["plans"]], [(name, True)])
		with self.assertRaisesRegex(frappe.ValidationError, "day-use stays"):
			api.get_quote(h.property, h.std, day(4), day(5), rate_plan=day_plan)
		bulk_set_restrictions(h.property, day(4), day(4), rate_plan=night_plan.name, stop_sell=1)
		result = rates.rate_options(h.property, h.std, day(4), day(5))
		self.assertIsNone(result["default_plan"])
		self.assertEqual(result["closed_count"], 1)
		self.assertTrue(result["plans"][0]["available"])
		self.assertFalse(result["plans"][0]["sellable"])
		q = api.get_quote(h.property, h.std, day(4), day(5), rate_plan=night_plan.name)
		self.assertFalse(q["restriction"]["allowed"])

	def test_time_billing_requires_day_use_and_flat_tariffs(self):
		h = self._make_hotel()
		plan = frappe.get_doc("Rate Plan", h.rate_plan)
		for basis in ("Hourly", "Block"):
			plan.billing_basis = basis
			for stay in ("Overnight", "Overnight and Day Use"):
				plan.stay_type = stay
				with self.assertRaisesRegex(frappe.ValidationError, "Day Use"):
					plan.validate()
			plan.stay_type = "Day Use"
			plan.validate()
			plan.custom_tariff_price_list = "Approved"
			with self.assertRaisesRegex(frappe.ValidationError, "approved contract tariff"):
				plan.validate()
			plan.custom_tariff_price_list = None

	def test_amend_dates_rechecks_plan_and_day_use(self):
		h = self._make_hotel()
		key = api.create_booking(h.property, h.std, day(4), day(5), guest_name="Change dates", phone="+12025550144", rate_plan=h.rate_plan)["reservation"]
		with self.assertRaisesRegex(frappe.ValidationError, "overnight stays"):
			api.amend_stay(key, day(4), day(4), confirm_price=1)
		frappe.db.set_value("Rate Plan", h.rate_plan, "stay_type", "Overnight and Day Use")
		api.amend_stay(key, day(4), day(4), confirm_price=1)
		self.assertEqual(frappe.db.get_value("Reservation", key, "is_day_use"), 1)
		api.amend_stay(key, day(4), day(6), confirm_price=1)
		self.assertEqual(frappe.db.get_value("Reservation", key, "is_day_use"), 0)

	def test_manager_pin_override_records_all_violations(self):
		import json
		h = self._make_hotel()
		manager = self._make_user("rst-mgr@example.test", ["Revenue Manager"], h.property)
		desk = self._make_user("rst-clerk@example.test", ["Front Desk"], h.property)
		frappe.get_doc({"doctype": "Cashier PIN", "user": manager, "pin": "3462"}).insert(ignore_permissions=True)
		bulk_set_restrictions(h.property, day(4), day(4), stop_sell=1, cta=1)
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- permission boundary test
		options = rates.rate_options(h.property, h.std, day(4), day(5))
		self.assertFalse(options["can_override_restrictions"])
		self.assertIn(manager, [s["user"] for s in options["restriction_supervisors"]])
		args = dict(property=h.property, room_type=h.std, check_in_date=day(4), check_out_date=day(5),
		            guest_name="Manager approval", phone="+12025550144", rate_plan=h.rate_plan)
		with self.assertRaises(StayRestrictionError):
			api.create_booking(**args)
		args.update(restriction_override_reason="Group release", restriction_supervisor_user=manager,
		            restriction_override_violations=[{"code": code, "date": day(4)} for code in ("cta", "stop_sell")])
		with self.assertRaises(frappe.PermissionError):
			api.create_booking(**args, restriction_supervisor_pin="0000")
		key = api.create_booking(**args, restriction_supervisor_pin="3462")["reservation"]
		log = frappe.db.get_value("Agent Action Log", {"reference_name": key, "action_type": "stay_restriction_override"},
		                          ["approver", "rationale", "after_snapshot"], as_dict=True)
		self.assertEqual(log.approver, manager)
		self.assertIn("Group release", log.rationale)
		self.assertEqual({v["code"] for v in json.loads(log.after_snapshot)["violations"]}, {"cta", "stop_sell"})

	def test_stay_type_patch_can_add_column_before_model_sync(self):
		from unittest.mock import patch
		from kamra.patches.v48 import rate_plan_stay_type
		# Simulate pre-sync metadata; the real test site has the current schema.
		with patch.object(frappe.db, "has_column", return_value=False), patch("frappe.database.schema.add_column") as add:
			rate_plan_stay_type.execute()
		add.assert_called_once_with("Rate Plan", "stay_type", "Select")

	def test_booking_and_walkin_reject_day_plan_before_guest_or_folio(self):
		from kamra.rate_plan_eligibility import RatePlanStayTypeError
		h = self._make_hotel()
		frappe.db.set_value("Rate Plan", h.rate_plan, "stay_type", "Day Use")
		args = dict(property=h.property, room_type=h.dlx, check_out_date=day(1),
		            rate_plan=h.rate_plan, guest_name="Refused walk-in", phone="+12025550129")
		guests = frappe.db.count("Guest")
		folios = frappe.db.count("Folio")
		with self.assertRaises(RatePlanStayTypeError):
			api.create_booking(**args, check_in_date=day(0))
		with self.assertRaises(RatePlanStayTypeError):
			api.walk_in(**args, room=h.dlx_room)
		self.assertFalse(frappe.db.exists("Reservation", {"property": h.property}))
		self.assertEqual(frappe.db.count("Guest"), guests)
		self.assertEqual(frappe.db.count("Folio"), folios)

	def test_right_holder_requires_reason_and_audits_without_pin(self):
		h = self._make_hotel()
		bulk_set_restrictions(h.property, day(4), day(4), stop_sell=1)
		args = dict(property=h.property, room_type=h.std, check_in_date=day(4), check_out_date=day(5),
		            rate_plan=h.rate_plan, guest_name="Authorized stay", phone="+12025550130")
		with self.assertRaises(StayRestrictionError):
			api.create_booking(**args, restriction_override_reason="  ")
		key = api.create_booking(**args, restriction_override_reason="Released by revenue",
		                         restriction_override_violations=[{"code": "stop_sell", "date": day(4)}])["reservation"]
		self.assertEqual(frappe.db.get_value("Agent Action Log", {"reference_name": key,
			"action_type": "stay_restriction_override"}, "approver"), "Administrator")

	def test_conflicting_tariff_plan_is_logged_without_backfill(self):
		from unittest.mock import patch
		from kamra.patches.v48 import rate_plan_stay_type
		# A temporary table shadows the tenant's plans for this SQL migration fixture.
		frappe.db._cursor.execute("""create temporary table `tabRate Plan` (
			name varchar(140), stay_type varchar(140), billing_basis varchar(20), custom_tariff_price_list varchar(140))""")
		try:
			frappe.db.sql("insert into `tabRate Plan` values ('CONFLICT', '', 'Hourly', 'Approved')")
			with patch.object(frappe.db, "has_column", return_value=True), patch.object(frappe, "logger") as logger:
				rate_plan_stay_type.execute()
				rate_plan_stay_type.execute()
			self.assertEqual(frappe.db.count("Error Log", {"reference_doctype": "Rate Plan", "reference_name": "CONFLICT",
				"method": "Review tariff-linked time billing"}), 1)
			self.assertIn("CONFLICT", str(logger.return_value.warning.call_args))
			self.assertEqual(frappe.db.sql("select * from `tabRate Plan`")[0], ("CONFLICT", "", "Hourly", "Approved"))
		finally:
			frappe.db._cursor.execute("drop temporary table `tabRate Plan`")

	def test_unclassified_time_billing_cannot_leak_into_overnight_sales(self):
		from kamra.rate_plan_eligibility import plan_sells_stay
		for basis in ("Hourly", "Block"):
			self.assertFalse(plan_sells_stay({"stay_type": "", "billing_basis": basis}, 1))

	def test_foreign_plan_error_identifies_property_mismatch(self):
		from kamra.rate_plan_eligibility import assert_plan_sells_stay
		hotel = self._make_hotel()
		with self.assertRaisesRegex(frappe.ValidationError, "belongs to another property"):
			assert_plan_sells_stay("Different property", hotel.rate_plan, day(1), day(2))

	def test_specificity_precedence_and_cta_ctd_minlos_maxlos_stop_sell(self):
		h = self._make_hotel(currency="USD", base_price=150.0)
		d5, d6, d7, d8 = day(5), day(6), day(7), day(8)

		# 1. Specificity hierarchy on d5:
		# House: min_los=2, max_los=10
		bulk_set_restrictions(h.property, d5, d5, min_los=2, max_los=10, reason="House floor")
		# Room Type STD: min_los=3, cta=1
		bulk_set_restrictions(h.property, d5, d5, room_type=h.std, min_los=3, cta=1, reason="STD peak")
		# Rate Plan + Room Type (CORP, STD): min_los=1, max_los=5, ctd=1
		bulk_set_restrictions(
			h.property, d5, d5, room_type=h.std, rate_plan=h.rate_plan,
			min_los=1, max_los=5, ctd=1, reason="Corp override",
		)

		r_house = resolve_night_restrictions(h.property, d5, room_type=h.dlx, rate_plan=None)
		self.assertEqual(r_house["min_los"], 2)
		self.assertEqual(r_house["max_los"], 10)
		self.assertFalse(r_house["cta"])
		self.assertEqual(r_house["source_scope"], "property")

		r_rt = resolve_night_restrictions(h.property, d5, room_type=h.std, rate_plan=None)
		self.assertEqual(r_rt["min_los"], 3)
		self.assertEqual(r_rt["max_los"], 10)
		self.assertTrue(r_rt["cta"])
		self.assertEqual(r_rt["source_scope"], "room_type")

		r_plan_rt = resolve_night_restrictions(h.property, d5, room_type=h.std, rate_plan=h.rate_plan)
		self.assertEqual(r_plan_rt["min_los"], 1)
		self.assertEqual(r_plan_rt["max_los"], 5)
		self.assertTrue(r_plan_rt["cta"])
		self.assertTrue(r_plan_rt["ctd"])
		self.assertEqual(r_plan_rt["source_scope"], "rate_plan_room_type")

		# 2. CTA on d6 for STD: arriving ON d6 blocked; arriving d5 and staying over d6 allowed!
		bulk_set_restrictions(h.property, d5, d5, room_type=h.std, min_los=0, cta=0, reason="clear d5")
		bulk_set_restrictions(h.property, d5, d5, min_los=0, max_los=0, reason="clear house d5")
		bulk_set_restrictions(h.property, d6, d6, room_type=h.std, cta=1, reason="CTA event")

		ev_cta = evaluate_stay_restrictions(h.property, h.std, d6, d7)
		self.assertFalse(ev_cta["allowed"])
		self.assertEqual(ev_cta["violations"][0]["code"], "cta")

		with self.assertRaises(StayRestrictionError):
			api.create_booking(
				property=h.property, room_type=h.std, check_in_date=d6, check_out_date=d7,
				guest_name="CTA Desk", phone="+12025550101", adults=2,
			)

		with self.assertRaises(frappe.ValidationError):
			public_api.book(
				property=h.property, room_type=h.std, check_in_date=d6, check_out_date=d7,
				guest_name="CTA Web", phone="+12025550102", adults=2,
			)

		# Stay-over through CTA date d6 (arriving d5, departing d7) IS allowed
		stay_over = api.create_booking(
			property=h.property, room_type=h.std, check_in_date=d5, check_out_date=d7,
			guest_name="Stay Over", phone="+12025550103", adults=2,
		)
		self.assertTrue(stay_over["reservation"])

		# 3. CTD on d8 for DLX: checkout ON d8 blocked; checkout on d9 allowed!
		bulk_set_restrictions(h.property, d8, d8, room_type=h.dlx, ctd=1, reason="CTD Sunday")
		with self.assertRaises(StayRestrictionError):
			api.create_booking(
				property=h.property, room_type=h.dlx, check_in_date=d6, check_out_date=d8,
				guest_name="CTD Blocked", phone="+12025550104", adults=2,
			)
		ctd_ok = api.create_booking(
			property=h.property, room_type=h.dlx, check_in_date=d6, check_out_date=day(9),
			guest_name="CTD Ok", phone="+12025550105", adults=2,
		)
		self.assertTrue(ctd_ok["reservation"])

		# 4. MinLOS=3 & MaxLOS=5 on d10 for STD across Desk, public_api.search_stay, and public_api.book
		d10, d12, d13, d16 = day(10), day(12), day(13), day(16)
		bulk_set_restrictions(h.property, d10, d10, room_type=h.std, min_los=3, max_los=5, reason="Holiday LOS")

		# 2-night search -> available=False with restriction reason
		search_2n = public_api.search_stay(h.property, d10, d12, adults=2)
		std_row = next(r for r in search_2n if r["room_type"] == h.std)
		self.assertFalse(std_row["available"])
		self.assertIn("3", std_row["reason"])

		# 2-night Desk & Web booking blocked
		with self.assertRaises(StayRestrictionError):
			api.create_booking(
				property=h.property, room_type=h.std, check_in_date=d10, check_out_date=d12,
				guest_name="MinLOS Fail", phone="+12025550106", adults=2,
			)
		with self.assertRaises(frappe.ValidationError):
			public_api.book(
				property=h.property, room_type=h.std, check_in_date=d10, check_out_date=d12,
				guest_name="MinLOS Web", phone="+12025550107", adults=2,
			)

		# 6-night booking exceeds MaxLOS=5 -> blocked
		with self.assertRaises(StayRestrictionError):
			api.create_booking(
				property=h.property, room_type=h.std, check_in_date=d10, check_out_date=d16,
				guest_name="MaxLOS Fail", phone="+12025550108", adults=2,
			)

		# 3-night booking succeeds
		ok_3n = api.create_booking(
			property=h.property, room_type=h.std, check_in_date=d10, check_out_date=d13,
			guest_name="MinLOS Ok", phone="+12025550109", adults=2,
		)
		self.assertTrue(ok_3n["reservation"])

		# Walk-in on today blocked when today has MinLOS=3
		d0, d1 = day(0), day(1)
		bulk_set_restrictions(h.property, d0, d0, room_type=h.dlx, min_los=3, reason="Walkin MinLOS")
		with self.assertRaises(StayRestrictionError):
			api.walk_in(
				property=h.property, room_type=h.dlx, room=h.dlx_room, check_out_date=d1,
				guest_name="Walkin Blocked", phone="+12025550110", adults=2,
			)

		# 5. MinLOS Stay-Through on d20: 2-night stay arriving d19 (covering d20) blocked!
		d19, d20, d21 = day(19), day(20), day(21)
		bulk_set_restrictions(
			h.property, d20, d20, room_type=h.dlx, min_los=3, is_stay_through=1, reason="Peak NYE",
		)
		ev_thru = evaluate_stay_restrictions(h.property, h.dlx, d19, d21)
		self.assertFalse(ev_thru["allowed"])
		self.assertEqual(ev_thru["violations"][0]["code"], "min_los_through")

		# 6. Stop-Sell on d25: Confirmed Desk/Web blocked, Waitlist permitted, existing stay edits pass!
		d25, d26 = day(25), day(26)
		pre_existing = api.create_booking(
			property=h.property, room_type=h.std, check_in_date=d25, check_out_date=d26,
			guest_name="Existing Guest", phone="+12025550111", adults=2,
		)
		bulk_set_restrictions(h.property, d25, d25, room_type=h.std, stop_sell=1, reason="Full closeout")

		with self.assertRaises(StayRestrictionError):
			api.create_booking(
				property=h.property, room_type=h.std, check_in_date=d25, check_out_date=d26,
				guest_name="StopSell Blocked", phone="+12025550112", adults=2,
			)

		# Waitlist stays remain exempt
		waitlist = api.create_booking(
			property=h.property, room_type=h.std, check_in_date=d25, check_out_date=d26,
			guest_name="Waitlist Guest", phone="+12025550113", adults=2,
			waitlist=1, status="Waitlist", assign_room=0,
		)
		self.assertTrue(waitlist["reservation"])

		# Existing stay can still update notes without dates/room_type/rate_plan changing
		doc = frappe.get_doc("Reservation", pre_existing["reservation"])
		doc.special_requests = "Late arrival note after stop-sell"
		doc.save(ignore_permissions=True)
		self.assertEqual(doc.special_requests, "Late arrival note after stop-sell")

	def test_bulk_grid_update_precisions_0_2_3dp_and_weekdays(self):
		d3, d4, d5 = day(3), day(4), day(5)
		d3_wd = getdate(d3).strftime("%a").lower()

		cases = [
			("UGX", "Uganda", 250000, 350000.4, 350000.0),
			("USD", "United States", 100.00, 129.555, 129.56),
			("KWD", "Kuwait", 30.000, 45.1254, 45.125),
		]
		for currency, country, base_price, raw_new_rate, expected_rate in cases:
			with self.subTest(currency=currency):
				h = self._make_hotel(
					currency=currency, country=country, base_price=base_price, with_channex=True,
				)
				out = bulk_grid_update(
					property=h.property,
					rate_updates=[{
						"room_type": h.std,
						"start_date": d3,
						"end_date": d5,
						"days_of_week": [d3_wd],
						"rate": raw_new_rate,
					}],
					restriction_updates=[{
						"room_type": h.std,
						"start_date": d3,
						"end_date": d5,
						"days_of_week": [d3_wd],
						"min_los": 2,
						"max_los": 6,
						"cta": 1,
						"stop_sell": 0,
					}],
					reason=f"Grid edit {currency}",
				)
				self.assertTrue(out["ok"])
				self.assertEqual(out["rates_updated"], 1)
				self.assertEqual(out["restrictions_updated"], 1)
				self.assertTrue(out["ari_queued"])

				# rate_calendar returns exact quantized BAR and merged restrictions on d3 only
				cal = rates.rate_calendar(h.property, from_date=d3, days=3)
				self.assertTrue(cal["can_edit"])
				std_row = next(r for r in cal["room_types"] if r["room_type"] == h.std)
				n0, n1 = std_row["nights"][0], std_row["nights"][1]
				self.assertAlmostEqual(n0["rate"], expected_rate, places=3)
				self.assertTrue(n0.get("is_restricted"))
				self.assertEqual(n0.get("min_los"), 2)
				self.assertEqual(n0.get("max_los"), 6)
				self.assertTrue(n0.get("cta"))
				self.assertFalse(n1.get("is_restricted", False))

				# calendar_restrictions endpoint returns structured matrix
				mat = calendar_restrictions(h.property, from_date=d3, days=3, room_type=h.std)
				self.assertEqual(mat["cells"][h.std][d3]["min_los"], 2)
				self.assertTrue(mat["cells"][h.std][d3]["cta"])

				# rate_options flags restricted plan on d3->d4 (CTA + MinLOS=2)
				opts = rates.rate_options(h.property, h.std, d3, d4)
				rp_row = next(p for p in opts["plans"] if p["name"] == h.rate_plan)
				self.assertTrue(rp_row.get("restricted"))
				self.assertTrue(rp_row.get("restriction_reason"))

				# ARI outbox queued for restrictions
				queued = frappe.get_all(
					"Channel ARI Outbox",
					filters={"connection": h.conn.name, "kinds": "restrictions"},
					fields=["name", "status"],
				)
				self.assertGreaterEqual(len(queued), 1)

	def test_bulk_grid_update_refuses_unauthorized_and_other_property(self):
		h_a = self._make_hotel(currency="USD", base_price=120.0)
		h_b = self._make_hotel(currency="USD", base_price=140.0)
		d4 = day(4)

		fd_user = self._make_user(f"fd-{h_a.tag.lower()}@example.test", ["Front Desk"], h_a.property)
		rm_b_user = self._make_user(f"rm-{h_b.tag.lower()}@example.test", ["Revenue Manager"], h_b.property)

		# Front Desk cannot edit restrictions or BAR grid
		frappe.set_user(fd_user)  # nosemgrep: frappe-setuser -- permission boundary test
		with self.assertRaises(frappe.PermissionError):
			bulk_set_restrictions(h_a.property, d4, d4, room_type=h_a.std, stop_sell=1)
		with self.assertRaises(frappe.PermissionError):
			bulk_grid_update(h_a.property, rate_updates=[{"room_type": h_a.std, "date": d4, "rate": 200}])

		# Revenue Manager scoped to Property B cannot read or mutate Property A
		frappe.set_user(rm_b_user)  # nosemgrep: frappe-setuser -- permission boundary test
		with self.assertRaises(frappe.PermissionError):
			calendar_restrictions(h_a.property, d4, days=3)
		with self.assertRaises(frappe.PermissionError):
			bulk_set_restrictions(h_a.property, d4, d4, room_type=h_a.std, stop_sell=1)
		with self.assertRaises(frappe.PermissionError):
			bulk_grid_update(h_a.property, rate_updates=[{"room_type": h_a.std, "date": d4, "rate": 200}])

	def test_r2_p1_rate_plan_required_default_bar_grid_update_and_ota_sync(self):
		"""P1 #1: On #49 default properties (rate_plan_required=1), editing BAR on the
		default BAR plan updates nightly rates at exact 0/2/3dp and queues OTA ARI sync."""
		d3, d4 = day(3), day(4)
		cases = [
			("UGX", "Uganda", 250000, 350000.4, 350000.0),
			("USD", "United States", 100.00, 129.555, 129.56),
			("KWD", "Kuwait", 30.000, 48.3754, 48.375),
		]
		for currency, country, base_price, raw_rate, expected_rate in cases:
			with self.subTest(currency=currency):
				h = self._make_hotel(
					currency=currency, country=country, base_price=base_price, with_channex=True,
				)
				write_kv(h.property, "rate_plan_required", 1)
				clear_cache(h.property)
				bar_plan = frappe.get_doc({
					"doctype": "Rate Plan",
					"property": h.property,
					"rate_plan_name": "Best Available Rate",
					"code": f"BAR{h.tag}",
					"modifier_type": "Percent",
					"modifier_value": 0,
					"is_default": 1,
				}).insert(ignore_permissions=True).name

				cal_before = rates.rate_calendar(h.property, from_date=d3, days=2)
				self.assertTrue(cal_before["rate_plan_required"])
				self.assertEqual(cal_before["default_plan"], bar_plan)
				self.assertEqual(cal_before["rate_plan"]["name"], bar_plan)
				self.assertIsNone(cal_before["rate_plan"]["base_rate_plan"])

				out = bulk_grid_update(
					property=h.property,
					rate_updates=[{
						"room_type": h.std,
						"start_date": d3,
						"end_date": d4,
						"rate": raw_rate,
					}],
					restriction_updates=[],
					reason=f"R2 BAR edit {currency}",
				)
				self.assertTrue(out["ok"])
				self.assertEqual(out["rates_updated"], 2)
				self.assertTrue(out["ari_queued"])

				cal_after = rates.rate_calendar(h.property, from_date=d3, days=2)
				std_row = next(r for r in cal_after["room_types"] if r["room_type"] == h.std)
				for night in std_row["nights"]:
					self.assertAlmostEqual(night["rate"], expected_rate, places=3)

	def test_r2_p2_checked_in_checkout_amendment_allows_cta_and_held_stop_sell_but_enforces_new_nights(self):
		"""P2: Amending check-out on an already-Checked In stay whose check_in_date
		has not changed must NOT falsely reject CTA or Stop-Sell on already-held nights,
		while still enforcing Stop-Sell on newly added nights and CTD on new departure."""
		h = self._make_hotel(currency="USD", base_price=150.0)
		d0, d1, d2, d3, d4 = day(0), day(1), day(2), day(3), day(4)

		booking = api.create_booking(
			property=h.property, room_type=h.dlx, room=h.dlx_room,
			check_in_date=d0, check_out_date=d2,
			guest_name="InHouse Guest", phone="+12025550199", adults=2,
		)
		res_name = booking["reservation"]
		api.check_in(res_name, room=h.dlx_room)
		self.assertEqual(frappe.db.get_value("Reservation", res_name, "status"), "Checked In")

		# After check-in, close arrival date (CTA + Stop-Sell) and held night d1 (Stop-Sell)
		bulk_set_restrictions(h.property, d0, d0, room_type=h.dlx, cta=1, stop_sell=1, reason="Sold out today")
		bulk_set_restrictions(h.property, d1, d1, room_type=h.dlx, stop_sell=1, reason="Sold out tonight")

		# Extending check-out from d2 -> d3 (new night d2 is open, d3 has no CTD) MUST SUCCEED
		amended = api.amend_stay(res_name, d0, d3, confirm_price=1)
		self.assertTrue(amended["ok"])
		self.assertEqual(str(frappe.db.get_value("Reservation", res_name, "check_out_date")), d3)

		# Extending into a NEW night (d3) that has Stop-Sell=1 MUST STILL BE BLOCKED
		bulk_set_restrictions(h.property, d3, d3, room_type=h.dlx, stop_sell=1, reason="New night closed")
		with self.assertRaises(StayRestrictionError):
			api.amend_stay(res_name, d0, d4, confirm_price=1)

		# Clearing d3 Stop-Sell and setting CTD=1 on new departure d4 MUST STILL BE BLOCKED
		bulk_set_restrictions(h.property, d3, d3, room_type=h.dlx, stop_sell=0, reason="Open d3")
		bulk_set_restrictions(h.property, d4, d4, room_type=h.dlx, ctd=1, reason="No checkout d4")
		with self.assertRaises(StayRestrictionError):
			api.amend_stay(res_name, d0, d4, confirm_price=1)

	def test_r2_p2_scope_key_length_255_supports_long_composite_keys(self):
		"""P2: Rate Restriction.scope_key must have column length 255 so long
		property|date|room_type|rate_plan composite keys never truncate."""
		import json
		from pathlib import Path

		json_path = Path(frappe.get_app_path("kamra", "kamra", "doctype", "rate_restriction", "rate_restriction.json"))
		schema = json.loads(json_path.read_text(encoding="utf-8"))
		scope_field = next(f for f in schema["fields"] if f["fieldname"] == "scope_key")
		self.assertGreaterEqual(int(scope_field.get("length") or 0), 255)

		meta = frappe.get_meta("Rate Restriction")
		self.assertGreaterEqual(int(meta.get_field("scope_key").length or 0), 255)

		tag = frappe.generate_hash(length=6).upper()
		long_prop_name = f"GRAND INTERNATIONAL RESORT CENTER {tag}"
		prop = frappe.get_doc({
			"doctype": "Property",
			"property_name": long_prop_name,
			"country": "United States",
			"currency": "USD",
			"business_date": nowdate(),
		}).insert(ignore_permissions=True).name
		write_kv(prop, "rate_plan_required", 0)
		clear_cache(prop)

		rt = frappe.get_doc({
			"doctype": "Room Type",
			"property": prop,
			"room_type_code": f"PRESIDENTIAL-PENTHOUSE-{tag}",
			"room_type_name": "Presidential Oceanfront Penthouse Suite",
			"base_price": 500.0,
			"base_occupancy": 2,
			"adults_capacity": 4,
		}).insert(ignore_permissions=True).name
		rp = frappe.get_doc({
			"doctype": "Rate Plan",
			"property": prop,
			"rate_plan_name": "Executive Corporate Flexible Package Rate",
			"code": f"EXEC-CORP-FLEX-{tag}",
			"modifier_type": "Percent",
			"modifier_value": 0,
		}).insert(ignore_permissions=True).name

		d9 = day(9)
		expected_key = f"{prop}|{d9}|{rt}|{rp}"
		self.assertGreater(len(expected_key), 140)
		out = bulk_set_restrictions(prop, d9, d9, room_type=rt, rate_plan=rp, stop_sell=1, reason="Long key")
		self.assertEqual(out["updated"], 1)
		stored = frappe.db.get_value(
			"Rate Restriction",
			{"property": prop, "restriction_date": d9, "room_type": rt, "rate_plan": rp},
			"scope_key",
		)
		self.assertEqual(stored, expected_key)
