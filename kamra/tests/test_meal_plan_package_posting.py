from unittest.mock import patch

import frappe

from kamra import folio, packages
from kamra.ledger import ensure_default_transaction_codes, ledger_balances
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Breakfast Package"


class TestMealPlanPackagePosting(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP, business_date=d(0), gst_mode="Fixed", gst_rate_low=0, gst_rate_high=0)
		self.rt = make_room_type(PROP, "DLX", base_price=200)
		self.room = make_room(PROP, self.rt, "101")
		ensure_default_transaction_codes()

	def plan(self, **fields):
		return frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Breakfast",
			"package_elements": [{
				"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Adult Night", "unit_allowance": 10, "included_in_rate": 1,
			}], **fields,
		})

	def post(self, plan):
		plan.insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room,
		                       meal_plan=plan.name, adults=2)
		self.assertFalse(res.agreed_rate)
		folio.post_room_night(res, d(0))
		return res, frappe.get_doc("Folio", guest_folio(res.name))

	def test_flat_prices_conflict_with_included_breakfast(self):
		for field in ("price_per_adult", "price_per_child"):
			with self.subTest(field=field), self.assertRaisesRegex(frappe.ValidationError, "(?i)flat"):
				self.plan(**{field: 10}).insert(ignore_permissions=True)

	def test_flat_breakfast(self):
		_, bill = self.post(self.plan(package_elements=[], price_per_adult=10))
		self.assertEqual([(c.charge_type, c.amount) for c in bill.charges], [("Room", 200), ("Meal Plan", 20)])

	def test_switch_to_elements_preserves_posted_nights(self):
		plan = self.plan(package_elements=[], price_per_adult=10)
		res, bill = self.post(plan)
		plan.price_per_adult = 0
		plan.append("package_elements", self.plan().package_elements[0].as_dict())
		plan.save()
		self.assertEqual([row.meal_amount for row in res.reload().night_rates], [20, 20])
		folio.post_room_night(res, d(0))
		folio.post_room_night(res, d(1))
		bill.reload()
		self.assertEqual(
			[(c.transaction_code, c.amount) for c in bill.charges],
			[("1000", 200), ("1100", 20), ("1000", 200), ("1100", 20)],
		)

	def test_included_breakfast_and_package_ledger(self):
		res, bill = self.post(self.plan())
		folio.post_room_night(res, d(0))
		bill.reload()
		self.assertEqual([(c.transaction_code, c.amount) for c in bill.charges], [("1000", 180), ("1400", 20)])
		rows = frappe.get_all("Reservation Package Allowance", filters={"reservation": res.name},
		                      fields=["name", "allocated_amount", "business_date"])
		self.assertEqual([(r.allocated_amount, str(r.business_date)) for r in rows], [(20, str(d(0)))])

		def entries():
			return sorted(tuple(row) for row in frappe.get_all("Folio Ledger Entry", filters={
				"folio": bill.name, "ledger": "Package", "source_name": rows[0].name,
			}, fields=["debit", "credit"], as_list=True))

		self.assertEqual(entries(), [(0, 20)])
		trial = ledger_balances(PROP, d(0))
		self.assertTrue(trial["in_balance"])
		self.assertEqual(next(row["balance"] for row in trial["ledgers"] if row["ledger"] == "Package"), -20)
		packages.consume_package_allowance(res.name, transaction_code="1400", amount=8, business_date=d(0))
		self.assertEqual(entries(), [(0, 20), (8, 0)])
		packages.expire_daily_allowances(res, d(1))
		packages.settle_package_breakage(res.name)
		self.assertEqual(entries(), [(0, 20), (8, 0), (12, 0)])
		trial = ledger_balances(PROP, d(1))
		self.assertEqual(next(row["balance"] for row in trial["ledgers"] if row["ledger"] == "Package"), 0)

	def test_holiday_elements_take_precedence_at_night_audit(self):
		plan = self.plan().insert()
		holiday = frappe.get_doc({
			"doctype": "Holiday Package", "property": PROP, "package_name": "Spa weekend",
			"room_type": self.rt, "start_date": d(0), "end_date": d(1), "package_nights": 2,
			"price_2_pax": 600, "elements": [{
				"element_name": "Spa", "element_type": "Spa", "transaction_code": "3100",
				"allowance_basis": "Per Room Night", "unit_allowance": 30, "included_in_rate": 1,
			}],
		}).insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room, meal_plan=plan.name)
		folio.run_night_audit(PROP, d(0))
		rows = frappe.get_all("Reservation Package Allowance", filters={"reservation": res.name},
		                      fields=["holiday_package", "element_name", "allocated_amount", "business_date"], order_by="business_date")
		self.assertEqual([(str(r.business_date), r.holiday_package, r.element_name, r.allocated_amount) for r in rows],
		                 [(d(0), holiday.name, "Spa", 30), (d(1), holiday.name, "Spa", 30)])
		self.assertTrue(packages.package_folio_view(guest_folio(res.name))["lines"])

	def test_cross_property_assignment_refused_on_save(self):
		other = make_property("UT Other Breakfast")
		other_plan = self.plan(property=other).insert()
		with self.assertRaisesRegex(frappe.ValidationError, "(?i)property"):
			make_reservation(PROP, self.rt, d(0), d(2), meal_plan=other_plan.name)

	def test_legacy_foreign_plan_ignored_at_posting(self):
		other = make_property("UT Other Breakfast")
		other_plan = self.plan(property=other).insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room)
		res.db_set("meal_plan", other_plan.name)
		folio.post_room_night(res, d(0))
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual([(r.transaction_code, r.amount) for r in bill.charges], [("1000", 200)])

	def test_shared_stay_skips_meal_plan_elements(self):
		plan = self.plan().insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room, meal_plan=plan.name)
		res.db_set({"share_group_id": "UT-SHARE", "share_rate_mode": "Split Equal", "is_share_primary": 1})
		folio.post_room_night(res, d(0))
		self.assertEqual(frappe.db.get_value("Reservation Package Allowance", {"reservation": res.name},
		                                     ["status", "allocated_amount"]), ("Voided", 0))
		self.assertIsNone(packages.active_package_for_reservation(res, d(0)))
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual([(r.transaction_code, r.amount) for r in bill.charges], [("1000", 200)])

	def test_switch_from_elements_to_flat_at_checkout(self):
		res, bill = self.post(self.plan())
		res.meal_plan = self.plan(code="AP", package_elements=[], price_per_adult=10).insert().name
		res.save()
		folio.post_remaining_nights(res)
		bill.reload()
		self.assertEqual([(r.transaction_code, r.amount) for r in bill.charges],
		                 [("1000", 180), ("1400", 20), ("1000", 200), ("1100", 20)])

	def test_legacy_allowance_redeemed_and_settled_on_open_date(self):
		res, bill = self.post(self.plan())
		row = frappe.db.get_value("Reservation Package Allowance", {"reservation": res.name})
		# Simulate a partially redeemed allowance from before the Package ledger existed.
		frappe.db.delete("Folio Ledger Entry", {"ledger": "Package", "source_name": row})
		frappe.db.set_value("Reservation Package Allowance", row, "consumed_amount", 5)
		frappe.db.set_value("Property", PROP, "business_date", d(1))
		with patch("kamra.business_date.can_backdate", return_value=False):
			packages.consume_package_allowance(res.name, transaction_code="1400", amount=8, business_date=d(0))
			packages.settle_package_breakage(res.name, business_date=d(0))
		rows = frappe.get_all("Folio Ledger Entry", filters={"folio": bill.name, "ledger": "Package"},
		                      fields=["business_date", "debit", "credit"])
		self.assertEqual(sorted((str(r.business_date), r.debit, r.credit) for r in rows),
		                 [(d(1), 0, 15), (d(1), 7, 0), (d(1), 8, 0)])
		trial = ledger_balances(PROP, d(1))
		self.assertEqual(next(r["balance"] for r in trial["ledgers"] if r["ledger"] == "Package"), 0)

	def check_quote(self, *, inclusive, addon):
		frappe.db.set_value("Property", PROP, "rates_include_tax", inclusive)
		plan = self.plan()
		element = plan.package_elements[0]
		element.gst_rate = 10
		element.included_in_rate = int(not addon)
		res, bill = self.post(plan)
		folio.post_room_night(res, d(1))
		bill.reload()
		expected = 444 if addon else 400 if inclusive else 404
		self.assertEqual((res.amount_after_tax, bill.grand_total), (expected, expected))

	def test_quote_includes_mixed_element_tax(self):
		self.check_quote(inclusive=False, addon=False)

	def test_quote_keeps_inclusive_sold_gross(self):
		self.check_quote(inclusive=True, addon=False)

	def test_quote_includes_addon_with_tax(self):
		self.check_quote(inclusive=False, addon=True)

	def test_legacy_breakfast_charge_without_allowance_is_not_posted_twice(self):
		res, bill = self.post(self.plan())
		frappe.db.delete("Reservation Package Allowance", {"reservation": res.name})
		res.meal_plan = self.plan(code="AP", package_elements=[], price_per_adult=10).insert().name
		res.save()
		folio.post_remaining_nights(res)
		bill.reload()
		self.assertEqual([r.transaction_code for r in bill.charges if str(r.stay_date) == d(0)], ["1000", "1400"])

	def test_meal_elements_allow_share_assignment(self):
		from kamra.shares import _check_eligible

		plan = self.plan().insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), room=self.room, meal_plan=plan.name)
		_check_eligible(res)

	def test_holiday_spa_and_sold_flat_meal_both_post(self):
		plan = self.plan(code="AP", package_elements=[], price_per_adult=10).insert()
		frappe.get_doc({
			"doctype": "Holiday Package", "property": PROP, "package_name": "Spa weekend",
			"room_type": self.rt, "start_date": d(0), "end_date": d(1), "package_nights": 2,
			"price_2_pax": 400, "elements": [{
				"element_name": "Spa", "element_type": "Spa", "transaction_code": "3100",
				"allowance_basis": "Per Room Night", "unit_allowance": 30, "included_in_rate": 1,
			}],
		}).insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room, meal_plan=plan.name)
		folio.post_remaining_nights(res)
		folio.post_remaining_nights(res)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		for day in (d(0), d(1)):
			self.assertEqual(
				[(c.transaction_code, c.amount) for c in bill.charges if str(c.stay_date) == day],
				[("1000", 170), ("3100", 30), ("1100", 20)],
			)
		self.assertEqual(bill.grand_total, res.amount_after_tax)

	def test_desk_change_from_flat_to_element_meal_plan(self):
		old = self.plan(code="AP", package_elements=[], price_per_adult=10).insert()
		new = self.plan().insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room, meal_plan=old.name)
		self.assertEqual([row.meal_amount for row in res.night_rates], [20, 20])
		res.meal_plan = new.name
		res.save()
		folio.post_remaining_nights(res)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual([row.meal_amount for row in res.reload().night_rates], [0, 0])
		self.assertEqual((res.amount_after_tax, bill.grand_total), (400, 400))
		for day in (d(0), d(1)):
			self.assertEqual(
				[(c.transaction_code, c.amount) for c in bill.charges if str(c.stay_date) == day],
				[("1000", 180), ("1400", 20)],
			)
		rows = frappe.get_all("Reservation Package Allowance", filters={"reservation": res.name},
		                      fields=["business_date", "meal_plan", "allocated_amount"], order_by="business_date")
		self.assertEqual([(str(r.business_date), r.meal_plan, r.allocated_amount) for r in rows],
		                 [(d(0), new.name, 20), (d(1), new.name, 20)])

	def test_unrelated_allowance_code_does_not_cover_flat_meal(self):
		plan = self.plan(package_elements=[], price_per_adult=10).insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Checked In", room=self.room, meal_plan=plan.name)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		bill.append("charges", {"reservation": res.name, "posting_date": d(0), "stay_date": d(0),
		                        "charge_type": "Allowance", "transaction_code": "1400", "description": "Spa credit",
		                        "qty": 1, "rate": 12, "amount": 12})
		bill.save()
		folio.post_room_night(res, d(0))
		self.assertEqual([c.amount for c in bill.reload().charges if c.transaction_code == "1100"], [20])

	def advance_stay(self):
		plan = self.plan().insert()
		res = make_reservation(PROP, self.rt, d(0), d(2), status="Confirmed", adults=2)
		for day in (d(0), d(1)):
			folio.post_room_night(res, day, advance_bill=True)
		res.db_set("meal_plan", plan.name)
		return res

	def test_reconcile_preview_lists_missing_rows_for_advance_posted_stay(self):
		res = self.advance_stay()
		diff = packages.reconcile_package_allowances(res.name)
		self.assertEqual([(r["night_date"], r["amount"]) for r in diff["missing"]], [(d(0), 20), (d(1), 20)])
		self.assertFalse(diff["requires_approval"])
		self.assertFalse(frappe.db.exists("Reservation Package Allowance", {"reservation": res.name}))

	def test_reconcile_apply_idempotent(self):
		res = self.advance_stay()
		for _ in range(2):
			self.apply_preview(res)
		self.assertEqual(packages.reconcile_package_allowances(res.name)["missing"], [])
		res.db_set("adults", 3)
		self.assertEqual([r["amount"] for r in packages.reconcile_package_allowances(res.name)["adjusted"]], [30, 30])
		self.apply_preview(res)
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(len(summary["rows"]), 2)
		self.assertEqual(summary["ledger_tie"]["ledger_balance"], 60)
		self.assertEqual([(r.transaction_code, r.amount) for r in
			frappe.get_doc("Folio", guest_folio(res.name)).charges], [("1000", 200), ("1000", 200)])

	def test_reconcile_past_nights_requires_second_approver(self):
		res = self.advance_stay()
		frappe.db.set_value("Property", PROP, "business_date", d(1))
		self.assertTrue(packages.reconcile_package_allowances(res.name)["requires_approval"])
		with self.assertRaises(frappe.PermissionError):
			self.apply_preview(res, frappe.session.user, "1234")
		self.assertFalse(frappe.db.exists("Reservation Package Allowance", {"reservation": res.name}))
		supervisor = ensure_user("allowance-supervisor@example.com", ["Hotel Admin"])
		frappe.get_doc({"doctype": "Cashier PIN", "user": supervisor, "pin": "2857"}).insert(ignore_permissions=True)
		self.apply_preview(res, supervisor, "2857")
		self.assertEqual(packages.package_allowance_summary(res.name)["total_allocated"], 40)
		self.assertTrue(frappe.db.exists("Agent Action Log", {"reference_name": res.name, "approver": supervisor,
		                                                     "action_type": "reconcile_package_allowances"}))

	def test_role_refusal(self):
		res = self.advance_stay()
		with patch("frappe.get_roles", return_value=["Front Desk"]), self.assertRaises(frappe.PermissionError):
			packages.reconcile_package_allowances(res.name, "apply")

	def test_package_allowance_summary_ledger_tie(self):
		res, _ = self.post(self.plan())
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["ledger_tie"], dict(in_sync=True, ledger_balance=20, rows_remaining=20, variance=0))
		row = summary["rows"][0]
		self.assertEqual((row.element, str(row.night_date), row.remaining_amount, row.source_refs),
		                 ("Breakfast", d(0), 20, []))
		frappe.db.delete("Folio Ledger Entry", {"ledger": "Package", "source_name": row.name})
		self.assertEqual(packages.package_allowance_summary(res.name)["ledger_tie"],
		                 dict(in_sync=False, ledger_balance=0, rows_remaining=20, variance=-20))

	def apply_preview(self, res, *approval):
		diff = packages.reconcile_package_allowances(res.name)
		return packages.reconcile_package_allowances(res.name, "apply", *approval, preview_digest=diff["preview_digest"])

	def test_reconcile_fixed_stay_floor_follows_element_across_dates(self):
		res = self.advance_stay()
		element = frappe.get_doc("Meal Plan", res.meal_plan).package_elements[0]
		element.db_set("allowance_basis", "Fixed Per Stay")
		self.apply_preview(res)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name})
		self.assertTrue(row.idempotency_key.endswith(":stay"))
		self.assertEqual(row.allocated_amount, 10)
		row.db_set("consumed_amount", 8)
		from kamra.ledger import record_package_allowance
		record_package_allowance(res, row.name, debit=8)
		element.db_set({"posting_rhythm": "Last Night", "unit_allowance": 5})
		self.apply_preview(res)
		row.reload()
		self.assertEqual((row.allocated_amount, row.consumed_amount, row.status), (8, 8, "Consumed"))
		self.assertTrue(packages.package_allowance_summary(res.name)["ledger_tie"]["in_sync"])

	def test_reconcile_addon_needs_standing_element_sale(self):
		res = self.advance_stay()
		element = frappe.get_doc("Meal Plan", res.meal_plan).package_elements[0]
		element.db_set("included_in_rate", 0)
		self.apply_preview(res)
		self.assertEqual(packages.package_allowance_summary(res.name)["total_allocated"], 0)

	def test_reconcile_backfills_a_separately_sold_addon(self):
		plan = self.plan()
		plan.package_elements[0].included_in_rate = 0
		paid, bill = self.post(plan)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": paid.name})
		self.assertTrue(any(c.idempotency_key == row.idempotency_key for c in bill.charges))
		frappe.db.delete("Folio Ledger Entry", {"ledger": "Package", "source_name": row.name})
		frappe.db.delete("Reservation Package Allowance", {"name": row.name})
		self.apply_preview(paid)
		summary = packages.package_allowance_summary(paid.name)
		self.assertEqual(summary["total_allocated"], 20)
		self.assertTrue(summary["ledger_tie"]["in_sync"])

	def test_reconcile_plan_switch_preserves_single_open_entitlement(self):
		res = self.advance_stay()
		self.apply_preview(res)
		res.db_set("meal_plan", self.plan(code="AP").insert().name)
		diff = self.apply_preview(res)
		self.assertEqual(len(diff["orphan"]), 2)
		self.assertEqual(diff["missing"], [])
		rows = packages.package_allowance_summary(res.name)["rows"]
		self.assertEqual([str(r.business_date) for r in rows if r.status == "Open"], [d(0), d(1)])

	def test_reconcile_terminal_stay_cannot_grant(self):
		res = self.advance_stay()
		for status in ("Checked Out", "Cancelled", "No Show"):
			with self.subTest(status=status):
				res.db_set("status", status)
				with self.assertRaises(frappe.ValidationError):
					self.apply_preview(res)
				self.assertFalse(frappe.db.exists("Reservation Package Allowance", {"reservation": res.name}))

	def test_reconcile_recognizes_sale_even_when_amount_matches(self):
		res = self.advance_stay()
		self.apply_preview(res)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name, "business_date": d(0)})
		row.db_set("reconciled_sale", 0)
		entries = {"ledger": "Package", "source_name": row.name}
		count = frappe.db.count("Folio Ledger Entry", entries)
		self.apply_preview(res)
		packages.void_unsold_provisional(res, day=d(0))
		row.reload()
		self.assertEqual((row.reconciled_sale, row.status, row.allocated_amount), (1, "Open", 20))
		self.assertEqual(frappe.db.count("Folio Ledger Entry", entries), count)

	def test_reconcile_requires_current_preview(self):
		res = self.advance_stay()
		first = packages.reconcile_package_allowances(res.name)["preview_digest"]
		self.assertEqual(packages.reconcile_package_allowances(res.name)["preview_digest"], first)
		res.db_set("adults", 3)
		for digest in (first, None):
			with self.assertRaises(frappe.TimestampMismatchError) as conflict:
				packages.reconcile_package_allowances(res.name, "apply", preview_digest=digest)
			self.assertEqual(conflict.exception.http_status_code, 409)
		self.assertFalse(frappe.db.exists("Reservation Package Allowance", {"reservation": res.name}))
		self.apply_preview(res)
		self.assertEqual(packages.package_allowance_summary(res.name)["total_allocated"], 60)

	def test_reconcile_ledger_ties_each_source(self):
		res = self.advance_stay()
		self.apply_preview(res)
		first, second = packages.package_allowance_summary(res.name)["rows"]
		entry = frappe.db.get_value("Folio Ledger Entry", {"ledger": "Package", "source_name": second.name})
		frappe.db.set_value("Folio Ledger Entry", entry, "source_name", first.name)
		summary = packages.package_allowance_summary(res.name)
		self.assertFalse(summary["ledger_tie"]["in_sync"])
		self.assertEqual([(r.ledger_balance, r.variance) for r in summary["rows"]], [(40, 20), (0, -20)])
		frappe.db.set_value("Folio Ledger Entry", entry, "source_name", "legacy")
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["unmatched_ledger"][0]["source_name"], "legacy")
		self.assertEqual(summary["unmatched_ledger"][0]["ledger_balance"], 20)
		self.assertFalse(summary["ledger_tie"]["in_sync"])

	def test_reconcile_plan_switch_keeps_redeemed_meal_slots(self):
		from kamra.ledger import record_package_allowance

		res = self.advance_stay()
		self.apply_preview(res)
		rows = packages.package_allowance_summary(res.name)["rows"]
		# Both credits were spent. The second night has since been settled
		# and its legacy allowance names only the element type.
		for row, status, label in zip(rows, ("Consumed", "Settled"), ("Breakfast", "Meal"), strict=True):
			frappe.db.set_value("Reservation Package Allowance", row.name,
				{"consumed_amount": 20, "status": status, "element_name": label})
			record_package_allowance(res, row.name, debit=20)
		res.db_set("meal_plan", self.plan(code="AP").insert().name)
		diff = self.apply_preview(res)
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["total_remaining"], 0)
		self.assertEqual([r.name for r in summary["rows"]], [r.name for r in rows])
		self.assertEqual(diff["missing"], [])
		self.assertTrue(summary["ledger_tie"]["in_sync"])

	def test_reconcile_plan_switch_grants_dinner_alongside_existing_breakfast(self):
		res = self.advance_stay()
		self.apply_preview(res)
		breakfasts = packages.package_allowance_summary(res.name)["rows"]
		frappe.db.set_value("Reservation Package Allowance", breakfasts[1].name,
			"element_name", "Bed and BREAKFAST Daily Allowance")
		plan = self.plan(code="AP")
		plan.append("package_elements", {"element_name": "Dinner", "element_type": "Meal",
			"transaction_code": "1400", "allowance_basis": "Per Adult Night", "unit_allowance": 15,
			"included_in_rate": 1})
		res.db_set("meal_plan", plan.insert().name)

		diff = self.apply_preview(res)
		self.assertEqual([(r["night_date"], r["element"], r["amount"]) for r in diff["missing"]],
		                 [(d(0), "Dinner", 30), (d(1), "Dinner", 30)])
		self.assertEqual({r["name"] for r in diff["orphan"]}, {r.name for r in breakfasts})
		self.assertEqual(self.apply_preview(res)["missing"], [])
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual([(str(r.business_date), r.element_name) for r in summary["rows"] if r.meal_plan == plan.name],
		                 [(d(0), "Dinner"), (d(1), "Dinner")])
		self.assertEqual(summary["total_remaining"], 100)
		self.assertTrue(summary["ledger_tie"]["in_sync"])

	def switch_to_meal(self, res, label, unit=10):
		plan = self.plan(code="AP")
		plan.package_elements[0].element_name = label
		plan.package_elements[0].unit_allowance = unit
		res.db_set("meal_plan", plan.insert().name)

	def test_reconcile_buffet_with_drinks_does_not_duplicate_breakfast(self):
		from kamra.ledger import record_package_allowance

		res = self.advance_stay()
		frappe.get_doc("Meal Plan", res.meal_plan).package_elements[0].db_set(
			"element_name", "Morning buffet with tea and coffee")
		self.apply_preview(res)
		for row in packages.package_allowance_summary(res.name)["rows"]:
			frappe.db.set_value("Reservation Package Allowance", row.name, "consumed_amount", 8)
			record_package_allowance(res, row.name, debit=8)
		self.switch_to_meal(res, "Breakfast")
		diff = self.apply_preview(res)
		self.assertEqual(diff["missing"], [])
		self.assertEqual(packages.package_allowance_summary(res.name)["total_remaining"], 24)

	def test_reconcile_dinner_reserves_retained_included_breakfast(self):
		res = self.advance_stay()
		self.apply_preview(res)
		self.switch_to_meal(res, "Dinner", unit=100)
		diff = self.apply_preview(res)
		self.assertEqual([(r["night_date"], r["amount"]) for r in diff["missing"]],
		                 [(d(0), 180), (d(1), 180)])
		self.assertEqual([r["requested_amount"] for r in diff["missing"]], [200, 200])
		self.assertEqual(self.apply_preview(res)["adjusted"], [])
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["total_allocated"], 400)
		self.assertTrue(summary["ledger_tie"]["in_sync"])

	def test_reconcile_releases_open_credit_when_room_sale_voided(self):
		from kamra.ledger import record_package_allowance

		res = self.advance_stay()
		self.apply_preview(res)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		second = packages.package_allowance_summary(res.name)["rows"][1]
		frappe.db.set_value("Reservation Package Allowance", second.name, "consumed_amount", 8)
		record_package_allowance(res, second.name, debit=8)
		for i, spent in enumerate((0, 8)):
			charge = next(c for c in bill.charges if str(c.stay_date) == d(i) and c.charge_type == "Room")
			folio.void_charge(bill.name, charge.name, "Correct advance room sale")
			diff = self.apply_preview(res)
			self.assertEqual([(r["night_date"], r["previous_amount"], r["amount"]) for r in diff["adjusted"]],
			                 [(d(i), 20, spent)])
			summary = packages.package_allowance_summary(res.name)
			self.assertTrue(summary["ledger_tie"]["in_sync"])
			self.assertEqual(summary["total_remaining"], 12 if i == 0 else 0)
			self.assertEqual(self.apply_preview(res)["adjusted"], [])
		self.assertEqual([(r.status, r.allocated_amount) for r in summary["rows"]],
		                 [("Voided", 0), ("Consumed", 8)])

	def test_reconcile_localized_dinner_and_unidentified_meal(self):
		res = self.advance_stay()
		self.apply_preview(res)
		self.switch_to_meal(res, "Dîner")
		plan = frappe.get_doc("Meal Plan", res.meal_plan)
		plan.append("package_elements", {"element_name": "Menu maison", "element_type": "Meal",
			"transaction_code": "1400", "allowance_basis": "Per Adult Night", "unit_allowance": 10,
			"included_in_rate": 1})
		plan.save()
		diff = self.apply_preview(res)
		self.assertEqual([(r["night_date"], r["element"]) for r in diff["missing"]],
		                 [(d(0), "Dîner"), (d(1), "Dîner")])
		self.assertEqual([(r["night_date"], r["element"]) for r in diff["resolution"]],
		                 [(d(0), "Menu maison"), (d(1), "Menu maison")])
		self.assertEqual(packages.package_allowance_summary(res.name)["total_remaining"], 80)

	def test_reconcile_retained_breakfast_after_lower_room_replacement(self):
		from kamra.ledger import record_package_allowance

		res = self.advance_stay()
		self.apply_preview(res)
		self.switch_to_meal(res, "Dinner", unit=100)
		self.apply_preview(res)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		breakfasts = [r for r in packages.package_allowance_summary(res.name)["rows"] if r.element == "Breakfast"]
		# The second night has already spent more than its corrected room price.
		frappe.db.set_value("Reservation Package Allowance", breakfasts[1].name, "consumed_amount", 12)
		record_package_allowance(res, breakfasts[1].name, debit=12)
		plan = res.meal_plan
		res.db_set("meal_plan", None)
		for charge in bill.charges:
			self.assertEqual((charge.charge_type, charge.amount), ("Room", 200))
			folio.void_charge(bill.name, charge.name, "Correct the sold room price")
			with patch.object(folio, "_overnight_rate", return_value=(10, 0, None)):
				self.assertTrue(folio.post_room_night(res, charge.stay_date, advance_bill=True))
		res.db_set("meal_plan", plan)
		self.assertEqual([c.amount for c in bill.reload().charges if c.amount == 10], [10, 10])
		diff = self.apply_preview(res)
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual([(r.allocated_amount, r.remaining_amount) for r in summary["rows"] if r.element == "Breakfast"],
		                 [(10, 10), (12, 0)])
		self.assertEqual({(r["night_date"], r["element"], r["amount"]) for r in diff["adjusted"]},
		                 {(d(0), "Breakfast", 10), (d(1), "Breakfast", 12),
		                  (d(0), "Dinner", 0), (d(1), "Dinner", 0)})
		self.assertEqual(summary["total_remaining"], 10)
		self.assertTrue(summary["ledger_tie"]["in_sync"])
		self.assertEqual(self.apply_preview(res)["adjusted"], [])

	def test_reconcile_voided_ordinary_split_releases_backed_credit(self):
		res, bill = self.post(self.plan())
		self.assertEqual(sorted(c.amount for c in bill.charges), [20, 180])
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name})
		self.assertFalse(row.reconciled_sale)
		# An included breakfast can't leave the folio without its room night, so
		# the bundle is reversed in one void.
		with self.assertRaisesRegex(frappe.ValidationError, "included package elements together"):
			folio.void_charge(bill.name, bill.charges[0].name, "Reverse half the package sale")
		bill.reload()
		folio.void_charges(bill, [c.name for c in bill.charges], "Reverse the original package sale")
		diff = self.apply_preview(res)
		self.assertEqual((row.reload().allocated_amount, row.status), (0, "Voided"))
		self.assertEqual([(r["previous_amount"], r["amount"]) for r in diff["adjusted"]], [(20, 0)])
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["total_remaining"], 0)
		self.assertTrue(summary["ledger_tie"]["in_sync"])
		# A different night's provisional breakfast has never had a sale to void.
		folio.provision_allowances(res, d(1))
		self.assertEqual(self.apply_preview(res)["adjusted"], [])
		self.assertEqual(packages.package_allowance_summary(res.name)["total_remaining"], 20)

	def test_reconcile_addon_repricing_capped_at_own_sale(self):
		plan = self.plan()
		plan.package_elements[0].included_in_rate = 0
		res, bill = self.post(plan)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name})
		self.assertEqual([c.amount for c in bill.charges if c.idempotency_key == row.idempotency_key], [20])
		plan.package_elements[0].db_set("unit_allowance", 100)
		diff = self.apply_preview(res)
		self.assertEqual(row.reload().allocated_amount, 20)
		self.assertEqual(diff["adjusted"], [])
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["total_remaining"], 20)
		self.assertTrue(summary["ledger_tie"]["in_sync"])

	def test_reconcile_active_breakfast_preserves_spend_above_corrected_rate(self):
		from kamra.ledger import record_package_allowance

		res = self.advance_stay()
		self.apply_preview(res)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name, "business_date": d(0)})
		self.assertEqual(row.allocated_amount, 20)
		row.db_set("consumed_amount", 12)
		record_package_allowance(res, row.name, debit=12)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		charge = next(c for c in bill.charges if str(c.stay_date) == d(0))
		self.assertEqual(charge.amount, 200)
		folio.void_charge(bill.name, charge.name, "Correct the booked room rate")
		plan = res.meal_plan
		res.db_set("meal_plan", None)
		night = folio.locked_night(res, d(0))
		if night:
			night.db_set("rate", 10)
		else:
			res.db_set("agreed_rate", 10)
		self.assertTrue(folio.post_room_night(res, d(0), advance_bill=True))
		res.db_set("meal_plan", plan)
		self.assertEqual(bill.reload().charges[-1].amount, 10)
		diff = packages.reconcile_package_allowances(res.name)
		first = next(r for r in diff["adjusted"] if r["night_date"] == d(0))
		self.assertEqual((first["previous_amount"], first["amount"]), (20, 12))
		self.assertEqual(row.reload().allocated_amount, 20)
		packages.reconcile_package_allowances(res.name, "apply", preview_digest=diff["preview_digest"])
		self.assertEqual((row.reload().allocated_amount, row.consumed_amount, row.status), (12, 12, "Consumed"))
		self.assertTrue(packages.package_allowance_summary(res.name)["ledger_tie"]["in_sync"])
		self.assertEqual(self.apply_preview(res)["adjusted"], [])

	def test_reconcile_missing_addon_after_inclusion_edit_uses_only_element_sale(self):
		plan = self.plan()
		element = plan.package_elements[0]
		element.included_in_rate = 0
		res, bill = self.post(plan)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name})
		charge = next(c for c in bill.charges if c.idempotency_key == row.idempotency_key)
		self.assertEqual(charge.amount, 20)
		frappe.db.delete("Folio Ledger Entry", {"ledger": "Package", "source_name": row.name})
		frappe.db.delete("Reservation Package Allowance", {"name": row.name})
		element.db_set({"included_in_rate": 1, "unit_allowance": 100})

		diff = packages.reconcile_package_allowances(res.name)
		self.assertEqual([r["amount"] for r in diff["missing"]], [20])
		packages.reconcile_package_allowances(res.name, "apply", preview_digest=diff["preview_digest"])
		restored = frappe.get_doc("Reservation Package Allowance", {"idempotency_key": charge.idempotency_key})
		self.assertEqual((restored.allocated_amount, restored.included_in_rate), (20, 0))
		self.assertEqual(self.apply_preview(res)["adjusted"], [])
		self.assertTrue(packages.package_allowance_summary(res.name)["ledger_tie"]["in_sync"])
		folio.void_charge(bill.name, charge.name, "Reverse the separately billed breakfast")
		self.apply_preview(res)
		self.assertEqual(restored.reload().allocated_amount, 0)

	def check_basis_change_backfill(self, *, sold_basis, sold_rhythm, sold_unit, edited_basis, expected_days):
		plan = self.plan()
		element = plan.package_elements[0]
		element.update({"allowance_basis": sold_basis, "posting_rhythm": sold_rhythm,
		                "unit_allowance": sold_unit, "included_in_rate": 0})
		res, bill = self.post(plan)
		self.assertTrue(folio.post_room_night(res, d(1)))
		source = f"pkg:{res.name}:{element.name}:"
		charges = [c for c in bill.reload().charges if (c.idempotency_key or "").startswith(source)]
		self.assertEqual([(str(c.stay_date), c.amount) for c in charges], [(day, 20) for day in expected_days])
		for charge in charges:
			row = frappe.get_doc("Reservation Package Allowance", {"idempotency_key": charge.idempotency_key})
			frappe.db.delete("Folio Ledger Entry", {"ledger": "Package", "source_name": row.name})
			frappe.db.delete("Reservation Package Allowance", {"name": row.name})
		element.db_set({"allowance_basis": edited_basis, "posting_rhythm": "Every Night",
		                "included_in_rate": 1, "unit_allowance": 100})

		preview = packages.reconcile_package_allowances(res.name)
		self.assertEqual([(r["night_date"], r["amount"]) for r in preview["missing"]],
		                 [(day, 20) for day in expected_days])
		packages.reconcile_package_allowances(res.name, "apply", preview_digest=preview["preview_digest"])
		keys = [c.idempotency_key for c in charges]
		rows = frappe.get_all("Reservation Package Allowance", filters={"reservation": res.name},
			fields=["name", "idempotency_key", "included_in_rate", "allocated_amount"], order_by="business_date")
		self.assertEqual([(r.idempotency_key, r.included_in_rate, r.allocated_amount) for r in rows],
		                 [(key, 0, 20) for key in keys])
		entries = {"ledger": "Package", "source_name": ("in", [r.name for r in rows])}
		self.assertEqual(frappe.db.count("Folio Ledger Entry", entries), len(keys))
		repeat = self.apply_preview(res)
		self.assertEqual((repeat["missing"], repeat["adjusted"], repeat["orphan"]), ([], [], []))
		self.assertEqual(frappe.db.count("Folio Ledger Entry", entries), len(keys))
		summary = packages.package_allowance_summary(res.name)
		self.assertEqual(summary["total_remaining"], 20 * len(keys))
		self.assertTrue(summary["ledger_tie"]["in_sync"])

	def test_reconcile_stay_addon_edited_to_nightly_uses_stay_sale_once(self):
		self.check_basis_change_backfill(sold_basis="Fixed Per Stay", sold_rhythm="Last Night", sold_unit=20,
			edited_basis="Per Adult Night", expected_days=[d(1)])

	def test_reconcile_nightly_addon_edited_to_fixed_restores_each_sold_night(self):
		self.check_basis_change_backfill(sold_basis="Per Adult Night", sold_rhythm="Every Night", sold_unit=10,
			edited_basis="Fixed Per Stay", expected_days=[d(0), d(1)])

	def test_reconcile_preserves_original_inclusion_through_plan_edits(self):
		plan = self.plan()
		res, bill = self.post(plan)
		row = frappe.get_doc("Reservation Package Allowance", {"reservation": res.name})
		sale_key = row.idempotency_key
		original = packages.package_folio_view(bill.name, display_mode="Inclusive")["lines"]
		self.assertEqual([(line["bundled"], line["amount"]) for line in original], [(True, 200)])
		self.assertEqual(sorted(line["amount"] for line in original[0]["breakdown"]), [20, 180])

		element = plan.package_elements[0]
		element.db_set({"included_in_rate": 0, "unit_allowance": 5})
		self.apply_preview(res)
		row.reload()
		self.assertEqual((row.allocated_amount, row.idempotency_key, row.included_in_rate), (10, sale_key, 1))
		self.assertEqual(packages.package_folio_view(bill.name, display_mode="Inclusive")["lines"], original)

		element.db_set({"included_in_rate": 1, "unit_allowance": 100})
		preview = packages.reconcile_package_allowances(res.name)
		self.assertEqual([(r["previous_amount"], r["amount"]) for r in preview["adjusted"]], [(10, 200)])
		packages.reconcile_package_allowances(res.name, "apply", preview_digest=preview["preview_digest"])
		self.assertEqual(row.reload().allocated_amount, 200)
		self.assertTrue(packages.package_allowance_summary(res.name)["ledger_tie"]["in_sync"])
		self.assertEqual(packages.package_folio_view(bill.name, display_mode="Inclusive")["lines"], original)

	def test_reconcile_reserves_redeemed_room_proceeds_after_breakfast_becomes_separate(self):
		plan = self.plan()
		res, bill = self.post(plan)
		self.assertEqual([(c.charge_type, c.amount) for c in bill.charges], [("Room", 180), ("Allowance", 20)])
		breakfast = plan.package_elements[0]
		breakfast.db_set("unit_allowance", 100)
		self.apply_preview(res)
		row, = packages.package_allowance_summary(res.name)["rows"]
		self.assertEqual(row.allocated_amount, 200)
		packages.apply_outlet_redemption(res.name, [{"row": row.name, "amount": 160}],
		                                 f"breakfast/{res.name}", str(row.consumption_date), "Cafe")

		breakfast.update({"included_in_rate": 0, "unit_allowance": 5})
		plan.append("package_elements", {"element_name": "Dinner", "element_type": "Meal",
			"transaction_code": "1400", "allowance_basis": "Per Adult Night", "unit_allowance": 90,
			"included_in_rate": 1})
		plan.save()
		preview = packages.reconcile_package_allowances(res.name)
		packages.reconcile_package_allowances(res.name, "apply", preview_digest=preview["preview_digest"])
		summary = packages.package_allowance_summary(res.name)

		with self.subTest("preview"):
			self.assertEqual([(r["element"], r["amount"]) for r in preview["adjusted"]], [("Breakfast", 160)])
			self.assertEqual([(r["element"], r["amount"]) for r in preview["missing"]], [("Dinner", 40)])
		with self.subTest("applied"):
			self.assertEqual((summary["total_allocated"], summary["total_consumed"], summary["total_remaining"]),
			                 (200, 160, 40))
			self.assertEqual({r.element: r.remaining_amount for r in summary["rows"]}, {"Breakfast": 0, "Dinner": 40})
			self.assertTrue(summary["ledger_tie"]["in_sync"])

	def test_reconcile_redeemed_stay_sale_remains_funded_after_switch_to_nightly(self):
		plan = self.plan()
		breakfast = plan.package_elements[0]
		breakfast.update({"allowance_basis": "Fixed Per Stay", "unit_allowance": 20})
		res, bill = self.post(plan)
		room, sale = bill.charges
		self.assertEqual((room.amount, sale.amount, sale.idempotency_key), (180, 20, f"pkg:{res.name}:{breakfast.name}:stay"))
		breakfast.db_set("unit_allowance", 200)
		self.apply_preview(res)
		row = frappe.get_doc("Reservation Package Allowance", {"idempotency_key": sale.idempotency_key})
		self.assertEqual(row.allocated_amount, 200)
		packages.apply_outlet_redemption(res.name, [{"row": row.name, "amount": 160}],
		                                 f"breakfast/{res.name}", str(row.consumption_date), "Cafe")

		breakfast.update({"allowance_basis": "Per Adult Night", "unit_allowance": 80})
		plan.append("package_elements", {"element_name": "Dinner", "element_type": "Meal",
			"transaction_code": "1400", "allowance_basis": "Per Adult Night", "unit_allowance": 90,
			"included_in_rate": 1})
		plan.save()

		for cycle in range(1, 4):
			preview = packages.reconcile_package_allowances(res.name)
			packages.reconcile_package_allowances(res.name, "apply", preview_digest=preview["preview_digest"])
			summary = packages.package_allowance_summary(res.name)
			entry_count = frappe.db.count("Folio Ledger Entry", {"ledger": "Package", "folio": bill.name})
			if cycle == 1:
				first_entry_count = entry_count
			with self.subTest(cycle=cycle):
				self.assertEqual((summary["total_allocated"], summary["total_consumed"], summary["total_remaining"]),
				                 (200, 160, 40))
				self.assertEqual({r.element: r.remaining_amount for r in summary["rows"]}, {"Breakfast": 0, "Dinner": 40})
				self.assertTrue(summary["ledger_tie"]["in_sync"])
				self.assertEqual((row.reload().idempotency_key, row.included_in_rate), (sale.idempotency_key, 1))
				if cycle == 1:
					self.assertEqual([(r["element"], r["amount"]) for r in preview["missing"]], [("Dinner", 40)])
					self.assertEqual([(r["element"], r["amount"]) for r in preview["adjusted"]], [("Breakfast", 160)])
				else:
					self.assertEqual((preview["missing"], preview["adjusted"], preview["orphan"], preview["resolution"]),
					                 ([], [], [], []))
					self.assertEqual(entry_count, first_entry_count)
