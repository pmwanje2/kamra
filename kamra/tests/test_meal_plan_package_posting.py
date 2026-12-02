import frappe

from kamra import folio, packages
from kamra.ledger import ensure_default_transaction_codes, ledger_balances
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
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
		folio.post_room_night(res, d(0))
		folio.post_room_night(res, d(1))
		bill.reload()
		self.assertEqual(
			[(c.transaction_code, c.amount) for c in bill.charges],
			[("1000", 200), ("1100", 20), ("1000", 180), ("1400", 20)],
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
