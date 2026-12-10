"""The Rate Calendar as a rate query: by rate plan and customer, priced by the quote.

OPERA Cloud's Rate Query and SAP's pricing analysis show the sellable price
per date for a rate code (or a customer's negotiated one), from the same
condition records a booking uses. Here every cell under a plan is a real
`pricing.quote_with_contract`, the path a booking prices through; with no
plan the calendar stays the card (BAR) view it was."""

from __future__ import annotations

from types import ModuleType
from unittest.mock import patch

from kamra.tests.rate_matrix_harness import PermissionDenied, RateMatrixHarness, ValidationError

STD, DLX = "Test Hotel-STD", "Test Hotel-DLX"
DATES = ["2026-12-01", "2026-12-02"]
REFUSAL = "HSP-TARIFF-004: No approved tariff for this date."


class RateCalendarPlansTest(RateMatrixHarness):
	modules = ("kamra.pricing", "kamra.authz", "kamra.rates")

	def extra_modules(self):
		folio = ModuleType("kamra.folio")
		folio._fnb_gst = lambda property: 5
		return {"kamra.folio": folio}

	def setUp(self):
		super().setUp()
		self.authz.restricted_properties = lambda user=None: None
		self.records["Room Type"] = [
			self.add("Room Type", STD, property="Test Hotel", disabled=0, room_type_code="STD",
			         room_type_name="Standard", base_price=100000, base_occupancy=2, adults_capacity=3,
			         extra_adult_price=20000, child_price=10000),
		]
		self.records["Rate Plan"] = []
		self.rate_plan("CONTRACT", rate_plan_name="Corporate tariff", currency="USD", is_default=1,
		               rounding_step=1000, fx_lock_policy="Fixed at Check In")
		self.rate_plan("CORP", rate_plan_name="Corporate card", modifier_type="Percent", modifier_value=-10)
		self.rate_plan("OLD", rate_plan_name="Retired", disabled=1)
		self.add("Rate Plan", "SISTER", property="Sister Hotel", rate_plan_name="Sister", code="SIS", disabled=0)
		self.add("Corporate Account", "ACME", company_name="Acme Ltd", negotiated_rate_plan="CONTRACT")
		# 130 USD at 3,648.2 = 474,266 UGX; the plan's 1,000 step makes it 474,000
		self.tariffs["CONTRACT"] = self.tariff(fx_rate=3648.2, agreed_rate=474266)
		self.permission_checks = []
		self.frappe.has_permission = self.has_permission
		self.denied = set()
		p = self.pricing
		rules = {"no_small_group": False, "minimum_nights": 0, "season": None, "non_refundable": False,
		         "full_payment": False, "is_holiday": False, "holiday": None, "advance_percent": 0,
		         "advance_season": None}
		for name, value in (
			("small_group_allows_stay", lambda *args: True), ("stay_season_rules", lambda *args, **kw: rules),
			("long_stay_rule", lambda *args: None), ("active_holiday_package", lambda *args: None),
			("season_adjust", lambda property, date, base, room_type=None: base),
			("forecast_occupancy", lambda *args, **kw: 0), ("demand_adjust", lambda *args, **kw: (args[3], None)),
			("advance_percent", lambda *args: (0.0, None)), ("active_season", lambda *args, **kw: None),
			("package_covering_date", lambda *args, **kw: None),
		):
			patcher = patch.object(p, name, value)
			patcher.start()
			self.addCleanup(patcher.stop)

	def rate_plan(self, name, **fields):
		doc = self.plan(name, **{"disabled": 0, "is_default": 0, **fields})
		self.records["Rate Plan"].append(doc)
		return doc

	def has_permission(self, doctype, ptype="read", doc=None, throw=False, **kwargs):
		self.permission_checks.append((doctype, ptype, doc, throw))
		if doctype in self.denied:
			raise PermissionDenied(f"No permission for {doctype}")
		return True

	def calendar(self, **kwargs):
		return self.rates.rate_calendar("Test Hotel", from_date=DATES[0], days=len(DATES), **kwargs)

	def cells(self, result, room_type=STD):
		row, = [row for row in result["room_types"] if row["room_type"] == room_type]
		return row["nights"]

	def test_without_a_plan_the_calendar_is_the_card_view_it_was(self):
		result = self.calendar()
		doc = self.docs["Room Type", STD]
		self.assertEqual(self.cells(result), [
			self.rates.explain_night("Test Hotel", doc, self.utils.getdate(d), 2, 0, occupancy=0, small_ok=True)
			for d in DATES])
		self.assertEqual(self.tariff_forms(), [])
		self.assertEqual([plan["name"] for plan in result["rate_plans"]], ["CONTRACT", "CORP"])
		self.assertEqual(result["default_plan"], "CONTRACT")
		self.assertEqual(result["property_currency"], "UGX")
		self.assertIsNone(result["rate_plan"])
		self.assertIsNone(result["company"])
		self.assertEqual(self.permission_checks, [])

	def test_a_contract_plan_prices_each_cell_through_the_contract_quote(self):
		agreed, snapshot = self.pricing.contract_rate("Test Hotel", STD, "CONTRACT", DATES[0], DATES[1], 2, 1)
		self.assertEqual(agreed, 474000)
		self.bridge_calls.clear()
		result = self.calendar(rate_plan="CONTRACT", adults=2, children=1)
		for night in self.cells(result):
			with self.subTest(date=night["date"]):
				self.assertEqual((night["rate"], night["bar"], night["after_season"]), (agreed, agreed, agreed))
				self.assertEqual(night["contract"], snapshot)
				self.assertEqual(night["source"], "contract")
				self.assertIs(night["available"], True)
				self.assertEqual((night["season"], night["demand"], night["package"]), (None, None, None))
				self.assertEqual(night["occupancy"], 0)
		forms = self.tariff_forms()
		self.assertEqual([(f["room_type"], f["check_in"], f["check_out"]) for f in forms],
		                 [(STD, "2026-12-01", "2026-12-02"), (STD, "2026-12-02", "2026-12-03")])
		for form in forms:
			self.assertEqual((form["rate_plan"], form["adults"], form["children"], form["pricing_event"]),
			                 ("CONTRACT", 2, 1, "reservation"))
			self.assertNotIn("company", form)

	def test_a_room_type_without_a_tariff_on_the_plan_is_priced_from_the_card(self):
		self.records["Room Type"].append(self.add(
			"Room Type", DLX, property="Test Hotel", disabled=0, room_type_code="DLX", room_type_name="Deluxe",
			base_price=150000, base_occupancy=2, adults_capacity=2))
		self.tariffs["CORP"] = lambda form: self.tariff() if form["room_type"] == DLX else {"is_tariff": 0}
		result = self.calendar(rate_plan="CORP")
		for night in self.cells(result):
			with self.subTest(date=night["date"]):
				self.assertEqual(night["rate"], 90000)
				self.assertEqual(night["source"], "card")
				self.assertIsNone(night["contract"])
				self.assertIs(night["available"], True)
				# the card layers stay on the cell
				self.assertEqual((night["card_rate"], night["bar"], night["after_season"]), (100000, 100000, 100000))
				self.assertIn("season", night)
		self.assertEqual({night["source"] for night in self.cells(result, DLX)}, {"contract"})

	def test_a_card_priced_cell_in_a_tax_inclusive_house_is_on_the_gross_basis(self):
		self.docs["Property", "Test Hotel"].rates_include_tax = 1
		self.room_tax = 18
		result = self.calendar(rate_plan="CORP")
		self.assertTrue(result["tax_inclusive"])
		for night in self.cells(result):
			with self.subTest(date=night["date"]):
				# 100,000 gross less 10%, as the BAR cells show the card: gross, whole shillings
				self.assertEqual(night["rate"], 90000)
				self.assertEqual(night["source"], "card")
		bar = self.cells(self.calendar())
		self.assertEqual([night["rate"] for night in bar], [100000, 100000])

	def test_a_derived_plan_on_its_base_contract_names_the_base(self):
		self.rate_plan("CON-NR", rate_plan_name="Contract non-refundable", base_rate_plan="CONTRACT",
		               modifier_type="Percent", modifier_value=-10, rounding_step=1000)
		night = self.cells(self.calendar(rate_plan="CON-NR"))[0]
		self.assertEqual(night["source"], "contract")
		self.assertEqual(night["contract"]["derived_from"], "CONTRACT")
		self.assertEqual(night["contract"]["nightly"], 117)
		# 117 USD x 3,648.2 = 426,839.4, to the derived plan's 1,000 step
		self.assertEqual(night["rate"], 427000)

	def test_a_resolver_refusal_closes_only_that_cell(self):
		self.tariffs["CONTRACT"] = lambda form: (
			{"refusal": REFUSAL} if form["check_in"] == DATES[1] else self.tariff(fx_rate=3648.2, agreed_rate=474266))
		first, second = self.cells(self.calendar(rate_plan="CONTRACT"))
		self.assertEqual((first["available"], first["rate"], first["source"]), (True, 474000, "contract"))
		self.assertEqual(second, {"date": DATES[1], "available": False, "refusal": REFUSAL, "rate": None,
		                          "contract": None, "occupancy": 0})

	def test_a_customer_alone_prices_on_its_negotiated_plan(self):
		result = self.calendar(company="ACME")
		self.assertEqual(self.permission_checks, [("Corporate Account", "read", "ACME", True)])
		self.assertEqual(result["rate_plan"]["name"], "CONTRACT")
		self.assertEqual(result["company"], "ACME")
		self.assertEqual({night["rate"] for night in self.cells(result)}, {474000})
		forms = self.tariff_forms()
		self.assertEqual(len(forms), len(DATES))
		self.assertEqual({form["company"] for form in forms}, {"ACME"})

	def test_a_customer_the_user_cannot_read_is_refused_before_any_price(self):
		self.denied.add("Corporate Account")
		for kwargs in ({"company": "ACME"}, {"company": "ACME", "rate_plan": "CONTRACT"}):
			with self.subTest(kwargs=kwargs), self.assertRaises(PermissionDenied):
				self.calendar(**kwargs)
		self.assertEqual(self.tariff_forms(), [])

	def test_a_disabled_or_foreign_plan_is_refused(self):
		for plan in ("OLD", "SISTER", "MISSING"):
			with self.subTest(plan=plan), self.assertRaises(ValidationError):
				self.calendar(rate_plan=plan)
		self.assertEqual(self.tariff_forms(), [])

	def test_the_response_names_the_plan_and_its_policy(self):
		self.rate_plan("CON-NR", rate_plan_name="Contract non-refundable", code="CNR", base_rate_plan="CONTRACT",
		               rounding_step=500, rounding_mode="Down", fx_lock_policy=None)
		expected = {
			"CONTRACT": {"name": "CONTRACT", "label": "Corporate tariff", "code": "CONTRACT", "currency": "USD",
			             "fx_lock_policy": "Fixed at Check In", "rounding_step": 1000, "rounding_mode": "Nearest",
			             "base_rate_plan": None, "is_default": True, "rate_category": None},
			"CON-NR": {"name": "CON-NR", "label": "Contract non-refundable", "code": "CNR", "currency": None,
			           "fx_lock_policy": "Fixed at Reservation", "rounding_step": 500, "rounding_mode": "Down",
			           "base_rate_plan": "CONTRACT", "is_default": False, "rate_category": None},
		}
		for name, policy in expected.items():
			with self.subTest(plan=name):
				self.assertEqual(self.calendar(rate_plan=name)["rate_plan"], policy)
		listed = {plan["name"]: plan for plan in self.calendar()["rate_plans"]}
		self.assertEqual(listed["CON-NR"], expected["CON-NR"])

	def test_uganda_pack_room_levy_does_not_leak_into_card_or_contract_calendar_cells(self):
		"""Merge pin (#34 + #44): Uganda country pack room levy (Local Hotel Tax)
		appends after accommodation in quote(), so rate_calendar's card-fallback
		cell keeps the accommodation gross rate and contract cells stay on contract_local_amount."""
		import sys

		pack = sys.modules["kamra.localization"].pack_for("Test Hotel")
		pack.ROOM_LEVY_LABEL = "Local Hotel Tax"
		self.addCleanup(delattr, pack, "ROOM_LEVY_LABEL")
		self.docs["Property", "Test Hotel"].update(
			country="Uganda", rates_include_tax=1, room_levy_per_night=2000, room_levy_label="",
		)
		self.room_tax = 18
		self.records["Room Type"].append(self.add(
			"Room Type", DLX, property="Test Hotel", disabled=0, room_type_code="DLX", room_type_name="Deluxe",
			base_price=150000, base_occupancy=2, adults_capacity=2))
		self.tariffs["CORP"] = lambda form: (
			self.tariff(fx_rate=3648.2, agreed_rate=474266) if form["room_type"] == DLX else {"is_tariff": 0}
		)
		self.docs["Rate Plan", "CORP"].update(rounding_step=1000, rounding_mode="Nearest")
		result = self.calendar(rate_plan="CORP")
		# STD has no tariff -> card fallback: 100,000 gross - 10% = 90,000 (no +2,000 Uganda room levy)
		self.assertEqual({n["rate"] for n in self.cells(result, STD)}, {90000})
		self.assertEqual({n["source"] for n in self.cells(result, STD)}, {"card"})
		# DLX has USD contract tariff -> rounded via contract_local_amount to 474,000
		self.assertEqual({n["rate"] for n in self.cells(result, DLX)}, {474000})
		self.assertEqual({n["source"] for n in self.cells(result, DLX)}, {"contract"})

	def test_opens_on_tariff_default_plan_unless_default_is_card_or_card_explicitly_chosen(self):
		self.docs["Rate Plan", "CONTRACT"].custom_tariff_price_list = "Tank Hill Contract USD"
		# No rate_plan argument -> opens on the default tariff plan (CONTRACT), not Card rate
		opened = self.calendar()
		self.assertEqual(opened["rate_plan"]["name"], "CONTRACT")
		self.assertIs(opened["rate_plan"]["is_tariff"], True)
		self.assertEqual({n["rate"] for n in self.cells(opened)}, {474000})
		by_name = {p["name"]: p for p in opened["rate_plans"]}
		self.assertIs(by_name["CONTRACT"]["is_tariff"], True)
		self.assertIs(by_name["CORP"]["is_tariff"], False)

		# Explicit empty string rate_plan="" -> Card rate (BAR) view
		card = self.calendar(rate_plan="")
		self.assertIsNone(card["rate_plan"])
		self.assertEqual({n["rate"] for n in self.cells(card)}, {100000})

		# Derived default plan (base CONTRACT, -50%) -> also tariff-priced, so calendar opens on it
		self.rate_plan("HALF", rate_plan_name="Half Price USD (-50%)", base_rate_plan="CONTRACT",
		               modifier_type="Percent", modifier_value=-50, rounding_step=1000, is_default=1)
		self.docs["Rate Plan", "CONTRACT"].is_default = 0
		derived = self.calendar()
		self.assertEqual(derived["rate_plan"]["name"], "HALF")
		self.assertIs(derived["rate_plan"]["is_tariff"], True)
		# 65 USD x 3,648.2 = 237,133 -> rounded to 1,000 = 237,000
		self.assertEqual({n["rate"] for n in self.cells(derived)}, {237000})

		# Card-priced default plan (no tariff price list) -> opens on Card rate view
		self.docs["Rate Plan", "HALF"].is_default = 0
		self.docs["Rate Plan", "CORP"].is_default = 1
		card_default = self.calendar()
		self.assertIsNone(card_default["rate_plan"])

	def test_room_types_carry_room_count_and_sellable_flag(self):
		self.records["Room Type"].append(self.add(
			"Room Type", DLX, property="Test Hotel", disabled=0, room_type_code="DLX", room_type_name="Deluxe",
			base_price=150000, base_occupancy=2, adults_capacity=2))
		self.records["Room"] = [
			self.add("Room", "STD-101", property="Test Hotel", room_type=STD),
			self.add("Room", "STD-102", property="Test Hotel", room_type=STD),
		]
		result = self.calendar()
		by_rt = {row["room_type"]: row for row in result["room_types"]}
		self.assertEqual(by_rt[STD]["room_count"], 2)
		self.assertIs(by_rt[STD]["sellable"], True)
		self.assertEqual(by_rt[DLX]["room_count"], 0)
		self.assertIs(by_rt[DLX]["sellable"], False)

	def test_rate_calendar_counts_active_siu_villa_as_sellable(self):
		vla = "Test Hotel-VLA"
		self.records["Room Type"].extend([
			self.add("Room Type", DLX, property="Test Hotel", disabled=0, room_type_code="DLX",
			         room_type_name="Deluxe", base_price=150000, base_occupancy=2, adults_capacity=2),
			self.add("Room Type", vla, property="Test Hotel", disabled=0, room_type_code="VLA",
			         room_type_name="Garden Villa", room_category="Villa", base_price=500000,
			         base_occupancy=2, adults_capacity=6),
		])
		self.records["Room"] = [
			self.add("Room", "STD-101", property="Test Hotel", room_type=STD),
			self.add("Room", "STD-102", property="Test Hotel", room_type=STD),
		]
		self.records["Sellable Unit"] = [
			self.add("Sellable Unit", "SIU-VLA-1", property="Test Hotel", room_type=vla,
			         unit_kind="whole_property", is_active=1),
			self.add("Sellable Unit", "SIU-STD-1", property="Test Hotel", room_type=STD,
			         unit_kind="individual", is_active=1),
			self.add("Sellable Unit", "SIU-STD-2", property="Test Hotel", room_type=STD,
			         unit_kind="individual", is_active=1),
		]
		result = self.calendar()
		by_rt = {row["room_type"]: row for row in result["room_types"]}
		self.assertEqual(by_rt[vla]["room_count"], 1)
		self.assertIs(by_rt[vla]["sellable"], True)
		self.assertEqual(by_rt[STD]["room_count"], 2)
		self.assertIs(by_rt[STD]["sellable"], True)
		self.assertEqual(by_rt[DLX]["room_count"], 0)
		self.assertIs(by_rt[DLX]["sellable"], False)


class AvailabilityCalendarParityTest(RateMatrixHarness):
	"""K-CAL (BUG-P1-05): availability_calendar quotes the booking default plan
	through the quote engine (never Room Type shelf base_price) and counts all
	LIVE_STATUSES (including Held and Pending Payment) against availability."""

	modules = ("kamra.pricing", "kamra.authz", "kamra.rates", "kamra.reservation_state", "kamra.api")

	def extra_modules(self):
		folio = ModuleType("kamra.folio")
		folio._fnb_gst = lambda property: 5
		group_blocks = ModuleType("kamra.group_blocks")
		group_blocks.block_hold_by_night = lambda property, room_type, dates: {}
		reservation = ModuleType("kamra.kamra.doctype.reservation.reservation")
		reservation.villa_locked_nights = lambda property, room_type, start, end: set()
		reservation.is_entire_place = lambda *args, **kwargs: False
		reservation.lock_property_for_inventory = lambda *args, **kwargs: None
		reservation_pkg = ModuleType("kamra.kamra.doctype.reservation")
		reservation_pkg.reservation = reservation
		doctype_pkg = ModuleType("kamra.kamra.doctype")
		doctype_pkg.reservation = reservation_pkg
		kamra_inner = ModuleType("kamra.kamra")
		kamra_inner.doctype = doctype_pkg
		siu_avail = ModuleType("kamra.siu.availability")
		siu_avail.has_active_sius = lambda property, room_type: room_type in self.siu_caps
		siu_avail.capacity_by_night = lambda property, room_type, start, end: list(self.siu_caps.get(room_type, []))
		siu_pkg = ModuleType("kamra.siu")
		siu_pkg.availability = siu_avail
		return {
			"kamra.folio": folio,
			"kamra.group_blocks": group_blocks,
			"kamra.kamra": kamra_inner,
			"kamra.kamra.doctype": doctype_pkg,
			"kamra.kamra.doctype.reservation": reservation_pkg,
			"kamra.kamra.doctype.reservation.reservation": reservation,
			"kamra.siu": siu_pkg,
			"kamra.siu.availability": siu_avail,
		}

	@staticmethod
	def matches(row, filters) -> bool:
		for key, wanted in (filters or {}).items():
			value = row.get(key)
			if isinstance(wanted, (list, tuple)) and wanted:
				op = wanted[0]
				arg = wanted[1]
				if op == "between":
					low, high = arg
					if value is None or not str(low) <= str(value) <= str(high):
						return False
				elif op == "in":
					if value not in arg:
						return False
				elif op == "<":
					if value is None or not str(value) < str(arg):
						return False
				elif op == ">":
					if value is None or not str(value) > str(arg):
						return False
				elif op == "<=":
					if value is None or not str(value) <= str(arg):
						return False
				elif op == ">=":
					if value is None or not str(value) >= str(arg):
						return False
				elif value != wanted:
					return False
			elif value != wanted:
				return False
		return True

	def setUp(self):
		import sys
		from types import SimpleNamespace

		from kamra.tests.rate_matrix_harness import PRECISION

		self.siu_caps: dict[str, list[int]] = {}
		super().setUp()
		sys.modules["kamra.localization"]._minor_unit_for_currency = lambda c: PRECISION.get(c, 2)
		self.frappe.cache = lambda: SimpleNamespace(
			hget=lambda *args, **kwargs: None,
			hset=lambda *args, **kwargs: None,
			hdel=lambda *args, **kwargs: None,
		)
		self.roles = ["Front Desk"]
		self.authz.restricted_properties = lambda user=None: None
		self.frappe.db.count = lambda doctype, filters=None: len(self.get_all(doctype, filters=filters))
		self.get_all_queries: list[str] = []
		orig_get_all = self.frappe.get_all

		def tracking_get_all(doctype, *args, **kwargs):
			self.get_all_queries.append(doctype)
			return orig_get_all(doctype, *args, **kwargs)

		self.frappe.get_all = tracking_get_all
		self.records["Room Type"] = [
			self.add("Room Type", STD, property="Test Hotel", disabled=0, room_type_code="STD",
			         room_type_name="Standard", base_price=100000, base_occupancy=2, adults_capacity=3,
			         extra_adult_price=20000, child_price=10000),
			self.add("Room Type", DLX, property="Test Hotel", disabled=0, room_type_code="DLX",
			         room_type_name="Deluxe", base_price=150000, base_occupancy=2, adults_capacity=2),
		]
		self.records["Room"] = [
			self.add("Room", "STD-101", property="Test Hotel", room_type=STD),
			self.add("Room", "STD-102", property="Test Hotel", room_type=STD),
			self.add("Room", "STD-103", property="Test Hotel", room_type=STD),
			self.add("Room", "DLX-201", property="Test Hotel", room_type=DLX),
			self.add("Room", "DLX-202", property="Test Hotel", room_type=DLX),
		]
		self.records["Rate Plan"] = []
		self.records["Reservation"] = []
		self.rate_plan("CONTRACT", rate_plan_name="Corporate tariff", currency="USD", is_default=1,
		               rounding_step=1000, fx_lock_policy="Fixed at Check In",
		               custom_tariff_price_list="Contract USD")
		self.rate_plan("CORP", rate_plan_name="Corporate card", modifier_type="Percent", modifier_value=-10)
		self.tariffs["CONTRACT"] = self._contract_tariff
		p = self.pricing
		rules = {"no_small_group": False, "minimum_nights": 0, "season": None, "non_refundable": False,
		         "full_payment": False, "is_holiday": False, "holiday": None, "advance_percent": 0,
		         "advance_season": None}
		for name, value in (
			("small_group_allows_stay", lambda *args: True), ("stay_season_rules", lambda *args, **kw: rules),
			("long_stay_rule", lambda *args: None), ("active_holiday_package", lambda *args: None),
			("season_adjust", lambda property, date, base, room_type=None: base),
			("forecast_occupancy", lambda *args, **kw: 0), ("demand_adjust", lambda *args, **kw: (args[3], None)),
			("advance_percent", lambda *args: (0.0, None)), ("active_season", lambda *args, **kw: None),
			("package_covering_date", lambda *args, **kw: None),
		):
			patcher = patch.object(p, name, value)
			patcher.start()
			self.addCleanup(patcher.stop)
		disc_patch = patch.object(self.api, "discount_options", lambda prop: {})
		disc_patch.start()
		self.addCleanup(disc_patch.stop)

	def _contract_tariff(self, form):
		rt, day = form["room_type"], form["check_in"]
		if rt == STD and day == DATES[0]:
			# 130 USD x 3648.2 = 474,266 -> step 1000 => 474,000
			return self.tariff(nightly=130, fx_rate=3648.2, agreed_rate=474266)
		if rt == STD and day == DATES[1]:
			# 150 USD x 3648.2 = 547,230 -> step 1000 => 547,000
			return self.tariff(nightly=150, fx_rate=3648.2, agreed_rate=547230)
		if rt == DLX and day == DATES[0]:
			# 200 USD x 3648.2 = 729,640 -> step 1000 => 730,000
			return self.tariff(nightly=200, fx_rate=3648.2, agreed_rate=729640)
		return {"refusal": REFUSAL}

	def rate_plan(self, name, **fields):
		doc = self.plan(name, **{"disabled": 0, "is_default": 0, **fields})
		self.records["Rate Plan"].append(doc)
		return doc

	def add_reservation(self, name, *, room_type=STD, status="Confirmed", check_in=DATES[0],
	                    check_out=DATES[1], room=None, share_group_id=None):
		doc = self.add(
			"Reservation", name, property="Test Hotel", room_type=room_type, status=status,
			check_in_date=check_in, check_out_date=check_out, room=room, share_group_id=share_group_id,
		)
		self.records["Reservation"].append(doc)
		return doc

	def row_for(self, cal, room_type=STD):
		row, = [r for r in cal["room_types"] if r["room_type"] == room_type]
		return row

	def test_default_plan_tariff_matches_rate_options_not_shelf_base_price(self):
		cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		std_row = self.row_for(cal, STD)
		dlx_row = self.row_for(cal, DLX)

		# Each priced cell must equal rate_options(...) for the default plan on that date,
		# never the Room Type shelf base_price (100,000 / 150,000).
		for rt_name, idx, expected in ((STD, 0, 474000.0), (STD, 1, 547000.0), (DLX, 0, 730000.0)):
			day = DATES[idx]
			next_day = str(self.utils.add_days(day, 1))
			opts = self.rates.rate_options("Test Hotel", rt_name, day, next_day, 2, 0, rate_plan="CONTRACT")
			plan_entry = next(p for p in opts["plans"] if p["name"] == "CONTRACT")
			cell = self.row_for(cal, rt_name)["cells"][idx]
			with self.subTest(room_type=rt_name, date=day):
				self.assertEqual(cell["rate"], expected)
				self.assertEqual(cell["rate"], plan_entry["agreed_rate"])
				self.assertEqual(cell["rate"], opts["nights"][0]["rate"])

		# Refused tariff date must yield rate=None and "No public rate", never shelf base_price (150,000).
		refused_cell = dlx_row["cells"][1]
		self.assertIsNone(refused_cell["rate"])
		self.assertEqual(refused_cell["rate_label"], "No public rate")

		self.assertEqual(cal["rate_plan"], "CONTRACT")
		self.assertEqual(cal["rate_plan_label"], "Corporate tariff")
		self.assertEqual(std_row["rate_plan"], "CONTRACT")
		self.assertEqual(std_row["rate_plan_label"], "Corporate tariff")
		self.assertEqual(dlx_row["rate_plan"], "CONTRACT")

	def test_card_default_plan_quotes_modifier_without_room_levy_leak(self):
		import sys

		self.docs["Rate Plan", "CONTRACT"].is_default = 0
		self.docs["Rate Plan", "CORP"].is_default = 1
		self.records["Rate Plan"] = [
			self.docs["Rate Plan", "CONTRACT"],
			self.docs["Rate Plan", "CORP"],
		]
		pack = sys.modules["kamra.localization"].pack_for("Test Hotel")
		pack.ROOM_LEVY_LABEL = "Local Hotel Tax"
		self.addCleanup(delattr, pack, "ROOM_LEVY_LABEL")
		self.docs["Property", "Test Hotel"].update(
			country="Uganda", rates_include_tax=1, room_levy_per_night=2000, room_levy_label="",
		)
		self.room_tax = 18

		cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		std_row = self.row_for(cal, STD)
		# 100,000 gross less 10% = 90,000 (not shelf 100,000, and no +2,000 Uganda room levy)
		self.assertEqual([c["rate"] for c in std_row["cells"]], [90000.0, 90000.0])
		self.assertEqual(std_row["rate_plan"], "CORP")

	def test_no_default_public_plan_returns_none_rate_never_shelf_base_price(self):
		cases = [
			("no_active_plans", []),
			("no_default_flag", [
				self.plan("P1", disabled=0, is_default=0),
				self.plan("P2", disabled=0, is_default=0),
			]),
			("sign_off_default", [
				self.plan("COMP", disabled=0, is_default=1, rate_category="Complimentary"),
			]),
			("day_use_only_default", [
				self.plan("DAY", disabled=0, is_default=1, stay_type="Day Use"),
			]),
		]
		for label, plans in cases:
			with self.subTest(case=label):
				self.records["Rate Plan"] = plans
				self.bridge_calls.clear()
				cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
				for row in cal["room_types"]:
					for cell in row["cells"]:
						self.assertIsNone(cell["rate"])
						self.assertEqual(cell["rate_label"], "No public rate")
					self.assertIsNone(row["rate_plan"])
				self.assertIsNone(cal["rate_plan"])
				self.assertIsNone(cal["rate_plan_label"])
				self.assertEqual(self.tariff_forms(), [])

	def test_held_and_pending_payment_bookings_reduce_available_like_live_statuses(self):
		# 3 STD rooms; add one Held and one Pending Payment on DATES[0] -> 1 left on DATES[0], 3 left on DATES[1].
		# Non-live statuses (Cancelled, Inquiry, Waitlist, Checked Out) must not reduce availability.
		self.add_reservation("RES-HELD", status="Held", check_in=DATES[0], check_out=DATES[1])
		self.add_reservation("RES-PEND", status="Pending Payment", check_in=DATES[0], check_out=DATES[1])
		self.add_reservation("RES-CANC", status="Cancelled", check_in=DATES[0], check_out=DATES[1])
		self.add_reservation("RES-INQ", status="Inquiry", check_in=DATES[0], check_out=DATES[1])
		self.add_reservation("RES-WAIT", status="Waitlist", check_in=DATES[0], check_out=DATES[1])
		self.add_reservation("RES-OUT", status="Checked Out", check_in=DATES[0], check_out=DATES[1])
		# On DATES[1]: one Confirmed + two sharers in the same room => 2 rooms taken => 1 left.
		self.add_reservation("RES-CONF", status="Confirmed", check_in=DATES[1], check_out="2026-12-03")
		self.add_reservation("RES-SH1", status="Checked In", check_in=DATES[1], check_out="2026-12-03",
		                     room="STD-101", share_group_id="SH-1")
		self.add_reservation("RES-SH2", status="Held", check_in=DATES[1], check_out="2026-12-03",
		                     room="STD-101", share_group_id="SH-1")

		cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		std_cells = self.row_for(cal, STD)["cells"]
		self.assertEqual([c["available"] for c in std_cells], [1, 1])

	def test_memoises_quotes_per_plan_room_type_date_and_bounds_queries(self):
		emp = "Test Hotel-EMP"
		self.records["Room Type"].append(self.add(
			"Room Type", emp, property="Test Hotel", disabled=0, room_type_code="EMP",
			room_type_name="Empty", base_price=50000, base_occupancy=2, adults_capacity=2,
		))
		self.bridge_calls.clear()
		self.get_all_queries.clear()
		cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		# Empty room type skipped; 2 sellable room types x 2 dates = exactly 4 bridge calls.
		self.assertEqual([r["room_type"] for r in cal["room_types"]], [STD, DLX])
		self.assertEqual(len(self.tariff_forms()), 4)
		# Rate Plan queried at most once for the whole calendar grid (not N*M times).
		self.assertLessEqual(self.get_all_queries.count("Rate Plan"), 1)

		# Direct memoisation contract on quote_plan_night_rate: repeat (plan, rt, date) hits cache.
		cache: dict = {}
		self.bridge_calls.clear()
		first = self.rates.quote_plan_night_rate("Test Hotel", STD, DATES[0], "CONTRACT", cache=cache)
		second = self.rates.quote_plan_night_rate("Test Hotel", STD, DATES[0], "CONTRACT", cache=cache)
		other_rt = self.rates.quote_plan_night_rate("Test Hotel", DLX, DATES[0], "CONTRACT", cache=cache)
		refused_1 = self.rates.quote_plan_night_rate("Test Hotel", DLX, DATES[1], "CONTRACT", cache=cache)
		refused_2 = self.rates.quote_plan_night_rate("Test Hotel", DLX, DATES[1], "CONTRACT", cache=cache)
		self.assertEqual((first, second, other_rt), (474000.0, 474000.0, 730000.0))
		self.assertIsNone(refused_1)
		self.assertIsNone(refused_2)
		# Only 3 distinct (plan, room_type, date) keys -> exactly 3 bridge calls (refusal also cached).
		self.assertEqual(len(self.tariff_forms()), 3)

	def test_siu_branch_uses_quoted_default_plan_and_no_public_rate(self):
		self.siu_caps[STD] = [2, 1]
		cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		std_row = self.row_for(cal, STD)
		self.assertEqual([c["available"] for c in std_row["cells"]], [2, 1])
		self.assertEqual([c["rate"] for c in std_row["cells"]], [474000.0, 547000.0])
		self.assertEqual(std_row["rate_plan"], "CONTRACT")

		self.records["Rate Plan"] = []
		cal_none = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		std_none = self.row_for(cal_none, STD)
		self.assertEqual([c["rate"] for c in std_none["cells"]], [None, None])
		self.assertEqual([c["rate_label"] for c in std_none["cells"]], ["No public rate", "No public rate"])
		self.assertIsNone(std_none["rate_plan"])

	def test_sole_active_tariff_plan_resolves_as_default_like_booking_options(self):
		# Sole active tariff plan (even without is_default=1): all_active_plans_use_tariffs=True
		# sets allow_sole=True, matching booking_options and rate_options.
		sole = self.plan("CONTRACT", rate_plan_name="Sole tariff", currency="USD", is_default=0,
		                 disabled=0, rounding_step=1000, custom_tariff_price_list="Contract USD")
		self.records["Rate Plan"] = [sole]
		cal = self.api.availability_calendar("Test Hotel", DATES[0], len(DATES))
		self.assertEqual(cal["rate_plan"], "CONTRACT")
		std_row = self.row_for(cal, STD)
		self.assertEqual(std_row["rate_plan"], "CONTRACT")
		self.assertEqual([c["rate"] for c in std_row["cells"]], [474000.0, 547000.0])

	def test_single_occupancy_room_quotes_one_adult_not_unbookable_two(self):
		# P2-1: room type with adults_capacity=1 must quote 1 adult (54,000), not unbookable 2 adults (72,000).
		sgl = "Test Hotel-SGL"
		self.records["Room Type"].append(self.add(
			"Room Type", sgl, property="Test Hotel", disabled=0, room_type_code="SGL",
			room_type_name="Single", base_price=80000, single_occupancy_price=60000,
			base_occupancy=2, adults_capacity=1,
		))
		self.records["Room"].append(self.add(
			"Room", "SGL-101", property="Test Hotel", room_type=sgl, status="Available",
		))
		self.docs["Rate Plan", "CONTRACT"].is_default = 0
		self.docs["Rate Plan", "CORP"].is_default = 1
		self.records["Rate Plan"] = [
			self.docs["Rate Plan", "CONTRACT"],
			self.docs["Rate Plan", "CORP"],
		]
		cal = self.api.availability_calendar("Test Hotel", DATES[0], 1)
		sgl_row = self.row_for(cal, sgl)
		self.assertEqual(sgl_row["cells"][0]["rate"], 54000.0)
		# Cache key must also distinguish adults=1 vs adults=2 when a cache is reused across callers.
		cache: dict = {}
		r1 = self.rates.quote_plan_night_rate("Test Hotel", sgl, DATES[0], "CORP", adults=1, cache=cache)
		r2 = self.rates.quote_plan_night_rate("Test Hotel", sgl, DATES[0], "CORP", adults=2, cache=cache)
		self.assertEqual((r1, r2), (54000.0, 72000.0))

	def test_levy_inclusive_pricing_matches_amount_after_tax_and_tariff_net_total(self):
		# P2-2: pin both tax-inclusive and tax-exclusive paths of the room_levy_inclusive branch.
		self.docs["Rate Plan", "CONTRACT"].is_default = 0
		self.docs["Rate Plan", "CORP"].is_default = 1
		self.records["Rate Plan"] = [
			self.docs["Rate Plan", "CONTRACT"],
			self.docs["Rate Plan", "CORP"],
		]
		self.room_tax = 18
		for tax_inclusive, expected_key in ((1, "amount_after_tax"), (0, "tariff_net_total")):
			with self.subTest(rates_include_tax=tax_inclusive):
				self.docs[("Property", "Test Hotel")].update(
					country="Uganda",
					rates_include_tax=tax_inclusive,
					room_levy_inclusive=1,
					room_levy_per_night=2000,
					room_levy_label="",
				)
				direct = self.pricing.quote_with_contract(
					"Test Hotel", STD, DATES[0], DATES[1], 2, 0, rate_plan="CORP", check_voucher_limits=False,
				)
				self.assertTrue(direct.get("room_levy_inclusive"))
				expected = float(self.pricing.round_rate_amount(direct[expected_key], 0, currency="UGX"))
				cal = self.api.availability_calendar("Test Hotel", DATES[0], 1)
				actual = self.row_for(cal, STD)["cells"][0]["rate"]
				self.assertEqual(actual, expected)
				self.assertEqual(actual, 90000.0)
				# Ensure this differs from the non-levy-inclusive formula so reverting the branch fails.
				acc = direct["line_items"][0]
				non_levy = float(self.pricing.round_rate_amount(
					acc["amount"] + (acc["tax_amount"] if tax_inclusive else 0), 0, currency="UGX",
				))
				self.assertNotEqual(actual, non_levy)

