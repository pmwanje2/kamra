"""Inclusive room levy across quoting, night posting, settlement and shared rooms."""

from decimal import Decimal
from unittest.mock import patch

import frappe

from kamra import api, folio, ledger, reports, settings, shares
from kamra.pricing import quote
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class InclusiveLevyTest(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		self.configure()
		self.rt = make_room_type(PROP_A, "LHT", base_price=398853)
		self.room = make_room(PROP_A, self.rt, "101")

	def configure(self, **overrides):
		values = dict(country="Uganda", currency="UGX", business_date=TODAY, gst_rate_low=18,
		              rates_include_tax=1, room_levy_taxable=0, room_levy_per_night=2000,
		              room_levy_inclusive=1, room_levy_label="Local Hotel Tax")
		make_property(PROP_A, **(values | overrides))

	def quote(self, nights=1, **options):
		return quote(PROP_A, self.rt, d(0), d(nights), 2, 0, **options)

	def test_tankhill_charge_and_settlement(self):
		q = self.quote()
		self.assertEqual((q["amount_after_tax"], q["room_levy"], q["tax_amount"]), (398853, 2000, 60537))
		self.assertEqual(q["room_levy_inclusive"], 1)
		res = make_reservation(PROP_A, self.rt, d(0), d(1), status="Checked In", room=self.room)
		folio.post_room_night(res, d(0))
		rows = frappe.get_all("Folio Charge", filters={"reservation": res.name},
		                      fields=["charge_type", "amount", "gst_amount"])
		self.assertEqual({r.charge_type: (r.amount, r.gst_amount) for r in rows},
		                 {"Room": (336316, 60537), "Room Levy": (2000, 0)})
		api.add_folio_payment(guest_folio(res.name), "Cash", 398853)
		self.assertEqual(api.checkout_context(res.name)["collect"], [])
		self.assertEqual(frappe.db.get_value("Folio", guest_folio(res.name), "balance"), 0)

	def test_three_nights(self):
		q = self.quote(3)
		self.assertEqual((q["amount_after_tax"], q["room_levy"], q["tax_amount"]), (1196559, 6000, 181611))

	def test_comp_and_low_tariff_cap(self):
		q = self.quote(night_prices=[{"date": d(0), "price": "1000"}])
		self.assertEqual((q["room_levy"], q["amount_after_tax"], q["tax_amount"]), (1000, 1000, 0))
		q = self.quote(discount_type="Percent", discount_value=100)
		self.assertEqual((q["amount_after_tax"], q["room_levy"]), (0, 0))

	def test_taxable_percentage_plus_fixed(self):
		self.configure(room_levy_percent=10, room_levy_taxable=1)
		# 10000 room + 3000 levy, both at 18% = 15340.
		for inclusive, tariff in [(1, 15340), (0, 13000)]:
			self.configure(room_levy_percent=10, room_levy_taxable=1, rates_include_tax=inclusive)
			q = self.quote(night_prices=[{"date": d(0), "price": tariff}])
			self.assertEqual((q["room_total"], q["room_levy"], q["tax_amount"], q["amount_after_tax"]),
			                 (10000, 3000, 2340, 15340))

	def test_additive_remains_default(self):
		self.configure(room_levy_inclusive=0)
		self.assertEqual(self.quote()["amount_after_tax"], 400853)
		field = frappe.get_meta("Property").get_field("room_levy_inclusive")
		self.assertIsNotNone(field)
		self.assertEqual(str(field.default), "0")

	def test_group(self):
		q = api.group_price_preview(PROP_A, d(0), d(2), [{"room_type": self.rt, "rooms_blocked": 2}])
		self.assertEqual((q["total"], q["levy"]), (4 * 398853, 8000))

	def test_shares(self):
		rates, taxes, levy, _ = shares._night_charges(PROP_A, Decimal(398853) / Decimal("1.18"),
			18, "Split Equal", [("lead", True, 0), ("second", False, 0)], "lead", {}, False)
		self.assertEqual(sum(rates.values()) + sum(taxes.values()) + sum(map(Decimal, levy["amounts"].values()))
		                 + sum(map(Decimal, levy["taxes"].values())), 398853)
		self.assertEqual(Decimal(levy["amounts"]["lead"]), 2000)

	def stay(self, nights=1, **fields):
		return make_reservation(PROP_A, self.rt, d(0), d(nights), room=self.room,
		                        status="Checked In", **fields)

	def bill(self, res):
		return frappe.get_doc("Folio", guest_folio(res.name))

	def assert_booked_mode(self, inclusive, expected):
		self.configure(room_levy_inclusive=inclusive)
		res = self.stay()
		self.configure(room_levy_inclusive=1 - inclusive)
		folio.post_room_night(res, d(0))
		self.assertEqual(self.bill(res).grand_total, expected)
		q = res.requote()
		self.assertEqual((q["room_levy_inclusive"], q["amount_after_tax"]), (inclusive, expected))

	def test_additive_booking_keeps_its_mode(self):
		self.assert_booked_mode(0, 400853)

	def test_inclusive_booking_keeps_its_mode(self):
		self.assert_booked_mode(1, 398853)

	def test_manager_flash_before_and_after_posting(self):
		res = self.stay()
		expected = {"projected_room_revenue": 336316, "projected_adr": 336316, "projected_revpar": 336316}
		self.assertEqual(reports._projected_room_revenue(PROP_A, d(0), 1), expected)
		folio.post_room_night(res, d(0))
		self.assertEqual(reports._projected_room_revenue(PROP_A, d(0), 1), expected)

	def test_real_finance_settings_schema(self):
		schema = settings.settings_schema(PROP_A)
		finance = next(m for m in schema["modules"] if m["id"] == "finance")
		spec = next(s for sec in finance["sections"] for s in sec["settings"] if s["key"] == "room_levy_inclusive")
		self.assertEqual((spec["type"], spec["label"], finance["values"][spec["key"]]),
		                 ("check", "Room levy included in tariff", 1))
		self.assertRegex(spec["hint"], "(?i)(deduct|subtract|take|carve).*tariff")
		self.assertIn("add", spec["hint"].lower())

	def test_closed_date_group_uses_inclusive_card(self):
		with patch("kamra.pricing.quote_with_contract", side_effect=frappe.ValidationError("Closed to arrival")):
			q = api.group_price_preview(PROP_A, d(0), d(2), [{"room_type": self.rt, "rooms_blocked": 2}])
		self.assertEqual(q.get("rates_include_tax"), 1)
		self.assertEqual((q["before_tax"], q["tax"], q["levy"], q["total"]),
		                 (4 * 336316, 4 * 60537, 8000, 4 * 398853))

	def test_usd_contract_tax_uses_carved_room(self):
		q = self.quote(3, agreed_rate=398853, contract_tariff={
			"currency": "USD", "property_currency": "UGX", "nightly": 95, "fx_rate": 4198.45})
		summary = q["contract_summary"]
		self.assertEqual((summary["room_after_tax_total"], summary["room_tax_amount"], summary["home_extras_total"]),
		                 (285, 43.26, 0))

	def share_bills(self, mode):
		lead = make_reservation(PROP_A, self.rt, d(0), d(1), room=self.room)
		self.assertEqual(lead.card_entry_bases()[d(0)], 398853)
		second = shares.create_share_reservation(lead.name, make_guest("Second payer"))["reservation"]
		shares.update_share_rate_mode(lead.name, mode)
		self.configure(room_levy_inclusive=0)
		bills = []
		for name in (second, lead.name):
			ledger.force_advance_bill(name, "tonight")
			bills.append(frappe.get_doc("Folio", guest_folio(name)))
		return bills

	def test_equal_shared_folios_conserve_booked_tariff(self):
		bills = self.share_bills("Split Equal")
		self.assertEqual(sum(b.grand_total for b in bills), 398853)
		self.assertEqual(sum(b.tax_total for b in bills), 60537)
		self.assertEqual(sum(c.amount for c in bills[1].charges if c.charge_type == "Room Levy"), 2000)

	def test_full_rate_each_posts_one_tariff_per_payer(self):
		for b in self.share_bills("Full Rate Each"):
			self.assertEqual((b.grand_total, b.tax_total), (398853, 60537))
			self.assertEqual([c.amount for c in b.charges if c.charge_type == "Room Levy"], [2000])

	def check_voucher(self, kind, value, total, levy):
		voucher = frappe.get_doc(dict(doctype="Discount Voucher", property=PROP_A, voucher_code="R2TEST",
		                              discount_type=kind, value=value)).insert()
		q = self.quote(voucher_code="R2TEST")
		res = self.stay(voucher=voucher.name)
		folio.post_room_night(res, d(0))
		bill = self.bill(res)
		self.assertEqual((q["amount_after_tax"], bill.grand_total), (total, total))
		self.assertEqual(sum(c.amount for c in bill.charges if c.charge_type == "Room Levy"), levy)
		self.assertEqual(bill.tax_total, q["tax_amount"])
		credit, = [c for c in bill.charges if c.charge_type == "Discount"]
		self.assertEqual((credit.tax_as_posted, credit.gst_amount), (1, -q["voucher_tax_amount"]))

	def test_half_voucher(self):
		self.check_voucher("Percent", 50, 199427, 2000)

	def test_fixed_voucher(self):
		self.check_voucher("Amount", 10000, 387053, 2000)

	def test_full_voucher(self):
		self.check_voucher("Percent", 100, 0, 0)

	def check_breakfast(self, holiday):
		ledger.ensure_default_transaction_codes()
		element = dict(element_name="Breakfast", element_type="Meal", transaction_code="1100",
		               charge_type="Meal Plan", allowance_basis="Per Room Night", unit_allowance=33000,
		               gst_rate=5, posting_rhythm="Every Night", included_in_rate=1)
		opts = {}
		if holiday:
			frappe.get_doc(dict(doctype="Holiday Package", property=PROP_A, package_name="Breakfast night",
			                    room_type=self.rt, start_date=d(0), end_date=d(1), package_nights=1,
			                    price_2_pax=398853, elements=[element])).insert()
		else:
			opts["meal_plan"] = frappe.get_doc(dict(doctype="Meal Plan", property=PROP_A, code="CP",
			                                      label="Breakfast", package_elements=[element])).insert().name
		q = self.quote(**opts)
		res = self.stay(**opts)
		projected = reports._projected_room_revenue(PROP_A, d(0), 1)["projected_room_revenue"]
		folio.post_room_night(res, d(0))
		bill = self.bill(res)
		self.assertEqual((q["amount_after_tax"], bill.grand_total, q["tax_amount"], bill.tax_total),
		                 (398853, 398853, 56901, 56901))
		room, = [c for c in bill.charges if c.charge_type == "Room"]
		self.assertEqual((room.amount, projected), (306952, 306952))

	def test_holiday_breakfast(self):
		self.check_breakfast(True)

	def test_meal_plan_breakfast_after_merge(self):
		self.check_breakfast(False)

	def test_rediscount_remaining_nights_after_posting(self):
		from kamra.tests.test_reservation_discounts import GM, ensure_user
		ledger.ensure_default_reason_codes()
		ensure_user(GM, ["Hotel Admin"])
		frappe.get_doc(dict(doctype="Cashier PIN", user=GM, pin="4321")).insert()
		res = self.stay(3)
		folio.post_room_night(res, d(0))
		self.configure(room_levy_inclusive=0)
		for day, pct, total in [(1, 50, 797707), (2, 100, 598280)]:
			api.set_reservation_discount(res.name, discount_type="Percent", discount_value=pct,
			                             reason_code="ADJ-RATE", supervisor_user=GM, supervisor_pin="4321")
			res.reload()
			self.assertEqual(res.amount_after_tax, total)
			folio.post_room_night(res, d(day))
		bill = self.bill(res)
		self.assertEqual(bill.grand_total, 598280)
		self.assertEqual(sorted(c.amount for c in bill.charges if c.charge_type == "Room Levy"), [2000, 2000])

	def test_charged_night_comparison_does_not_restore_the_levy(self):
		res = self.stay(2)
		folio.post_room_night(res, d(0))
		q = res.requote()
		hold = res.hold_charged_nights(res.quote_night_rows(q), correct=True)
		self.assertEqual((hold["base"], hold["tax"], hold["lines"]), (0, 0, []))

	def test_extension_keeps_legacy_tariff_rounding_remainder(self):
		old = self.stay(2)
		res = frappe.get_doc("Reservation", old.name)
		res.check_out_date = d(3)
		rows = res.quote_night_rows(res.requote())
		for row in old.night_rates:
			row.quoted_base_rate = 0  # legacy daily detail
		self.assertNotEqual(old.night_rates[1].rate, rows[1]["rate"])
		self.assertEqual(res.judged_nights(old, rows), {d(2)})

	def test_changed_tariff_keeps_charged_room_and_vat(self):
		res = self.stay(2)
		folio.post_room_night(res, d(0))
		q = self.quote(2, agreed_rate=500000)
		rows = res.quote_night_rows(q)
		hold = res.hold_charged_nights(rows)
		self.assertEqual(hold["base"] + hold["tax"], 398853 - 500000)
		self.assertEqual(rows[0]["rate"], res.night_rates[0].rate)

	def test_legacy_additive_snapshot_after_toggle(self):
		self.configure(room_levy_inclusive=0)
		res = self.stay()
		snapshot = frappe.parse_json(res.quote_snapshot)
		snapshot.pop("room_levy_inclusive")
		res.db_set("quote_snapshot", frappe.as_json(snapshot))
		self.configure(room_levy_inclusive=1)
		folio.post_room_night(res, d(0))
		self.assertEqual(self.bill(res).grand_total, 400853)
