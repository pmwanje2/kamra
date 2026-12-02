"""Inclusive room levy across quoting, night posting, settlement and shared rooms."""

from decimal import Decimal

import frappe

from kamra import api, folio, shares
from kamra.pricing import quote
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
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
