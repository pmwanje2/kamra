"""An approved discount stays on its nights when the stay's dates change.

A property that sells tax-inclusive rates with the hotel tax inside the price
bills each night at an exact whole-shilling price. The discount was taken off
that price, but the check that asks "did this night's price move?"
(Reservation.judged_nights) and the re-quote rebuilt the price from the night's
rounded net. At 18% the two differ by 0.01:

- 500,000 is 423,728.81 net, or 423,728.82 on the last night, which takes the
  stay's rounding remainder: 423,728.82 x 1.18 = 500,000.01.
- 200,000 is 169,491.53 net on every night: 169,491.53 x 1.18 = 200,000.01.

So an unchanged night looked re-priced. An OTA date change then dropped its
approved discount, and the desk was asked to sign it off a second time.

The matrix: room tax 0% and 18%; a hotel tax of 0 and 2,000, inside the price
and on top of it; a percent, an amount and a full comp discount; dates changed
by the OTA and at the desk; longer and shorter stays."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext

import frappe
import frappe.handler
from frappe.utils import flt

from kamra import api, folio
from kamra.pricing import discount_night, entry_rate
from kamra.tests.audit_fixtures import TODAY, d, make_property, make_reservation, make_room, make_room_type
from kamra.tests.test_channel_webhook_query_args import guest_request
from kamra.tests.test_reservation_discounts import DESK, GM, set_setting
from kamra.tests.test_reservation_discounts_r2 import PROMO
from kamra.tests.test_reservation_discounts_r4 import RoundFourTestCase

PROP = "UT Levy Extend"
SECRET = "levy-extend-secret"
SIGNED = dict(supervisor_user=GM, supervisor_pin="4321")
# 500,000 drifts on the stay's last night only, 200,000 on every night
LAST_NIGHT_PRICE, EVERY_NIGHT_PRICE = 500000, 200000
# each one is over the desk's 15% limit, so a night it is new to needs a sign-off
DISCOUNTS = (("Percent", 25), ("Amount", 80000), ("Percent", 100))


def cut(price: int, kind: str, value: float) -> float:
	return price * value / 100 if kind == "Percent" else value


class DiscountExtendCase(RoundFourTestCase):
	properties = (*RoundFourTestCase.properties, PROP)
	room_no = 0

	def configure(
		self, vat: float, levy: float, inside: int, price: float = LAST_NIGHT_PRICE, tax_inside: int = 1
	) -> None:
		"""A UGX hotel: room tax `vat` inside the rate, a fixed hotel tax a night."""
		self.vat, self.levy, self.inside, self.price = vat, levy, inside, price
		make_property(
			PROP,
			business_date=TODAY,
			country="Uganda",
			currency="UGX",
			gst_mode="Fixed",
			gst_rate_low=vat,
			gst_rate_high=vat,
			rates_include_tax=tax_inside,
			room_levy_per_night=levy,
			room_levy_inclusive=inside,
			room_levy_taxable=0,
		)
		set_setting(PROP, "rate_override_limit_pct", 15)
		self.levy_rt = make_room_type(PROP, "DLX", base_price=price, tax_percent=vat)
		self.set_price(price)
		frappe.db.set_value("Room Type", self.levy_rt, "tax_percent", vat)
		frappe.clear_document_cache("Room Type", self.levy_rt)
		if frappe.db.exists("Channel Manager Connection", {"property": PROP}):
			return
		self.conn = (
			frappe.get_doc(
				{
					"doctype": "Channel Manager Connection",
					"property": PROP,
					"provider": "AioSell",
					"active": 1,
					"external_property_id": "ut-levy-extend",
					"webhook_secret": SECRET,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
		frappe.get_doc(
			{
				"doctype": "Channel Room Mapping",
				"connection": self.conn,
				"room_type": self.levy_rt,
				"external_room_id": "dlx",
			}
		).insert(ignore_permissions=True)

	def set_price(self, price: float) -> None:
		frappe.db.set_value("Room Type", self.levy_rt, "base_price", price)
		frappe.clear_document_cache("Room Type", self.levy_rt)

	def ten_off(self) -> str:
		"""A rate plan at 10% under the rate card."""
		return (
			frappe.db.get_value("Rate Plan", {"property": PROP, "code": "LVTEN"})
			or frappe.get_doc(
				{
					"doctype": "Rate Plan",
					"property": PROP,
					"rate_plan_name": "UT Ten Off",
					"code": "LVTEN",
					"modifier_type": "Percent",
					"modifier_value": -10,
					"discount_eligible": 1,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)

	@contextmanager
	def season(self, first: int, last: int, kind: str, value: float):
		"""The rate card moved by a season on the nights first to last."""
		season = frappe.get_doc(
			{
				"doctype": "Season",
				"property": PROP,
				"season_name": "UT Levy Season",
				"room_type": self.levy_rt,
				"start_date": d(first),
				"end_date": d(last),
				"adjustment_type": kind,
				"adjustment_value": value,
				"priority": 10,
			}
		).insert(ignore_permissions=True)
		try:
			yield
		finally:
			frappe.delete_doc("Season", season.name, force=True, ignore_permissions=True)

	def booked(self, first: int, last: int, kind: str, value: float, *, own_nights=False, **fields) -> str:
		"""A stay with a discount a supervisor signed off, on the whole stay or
		night by night (own_nights: Daily Details)."""
		self.room_no += 1
		ref = f"OTA-LEVY-{frappe.generate_hash(length=8)}"
		name = make_reservation(
			PROP,
			self.levy_rt,
			d(first),
			d(last),
			room=make_room(PROP, self.levy_rt, f"L{self.room_no}"),
			source="OTA",
			channel="Booking.com",
			ota_ref=ref,
			auto_price=1,
			**fields,
		).name
		terms = dict(discount_type=kind, discount_value=value)
		if own_nights:
			terms = {"night_discounts": [{"date": d(n), **terms} for n in range(first, last)]}
		self.discount(name, **terms, **PROMO, **SIGNED)
		return name

	def ota_dates(self, name: str, first: int, last: int) -> None:
		"""The OTA changes the dates and sends no total."""
		payload = {
			"action": "modify",
			"hotelCode": "ut-levy-extend",
			"channel": "Booking.com",
			"bookingId": self.doc(name).ota_ref,
			"checkin": d(first),
			"checkout": d(last),
			"amount": {"currency": "UGX"},
			"rooms": [{"roomCode": "dlx", "occupancy": {"adults": 2, "children": 0}, "prices": []}],
		}
		with guest_request({"connection": self.conn}, payload, secret=SECRET):
			out = frappe.handler.execute_cmd("kamra.channel_manager.webhook")
		self.assertEqual(out["results"][0]["result"], "modified")

	def desk_dates(self, name: str, first: int, last: int, **kw) -> None:
		self.as_user(DESK, api.amend_stay, name, d(first), d(last), confirm_price=1, **kw)

	def repriced(self, name: str, first: int, last: int):
		"""(the stay as saved, the stay on its new dates, the nights it would lock)."""
		old, new = self.doc(name), self.doc(name)
		new.check_in_date, new.check_out_date = d(first), d(last)
		new.flags.kamra_stored = old
		return old, new, new.quote_night_rows(new.requote())

	def judged(self, name: str, first: int, last: int) -> set[str]:
		old, new, rows = self.repriced(name, first, last)
		return new.judged_nights(old, rows)

	def assert_bill(self, name: str, cuts: dict[int, float], price: float | None = None) -> None:
		"""Each night's discount, and the total to the shilling."""
		price = price or self.price
		doc = self.doc(name)
		self.assertEqual([str(r.stay_date) for r in doc.night_rates], [d(n) for n in cuts])
		# with the hotel tax on top, a night discounted from its locked net may
		# carry a hundredth; inside the price, the price sold is exact
		slack = 0.011 if self.vat and not self.inside else 0.001
		for row, off in zip(doc.night_rates, cuts.values(), strict=True):
			self.assertAlmostEqual(flt(row.discount_amount), off, delta=slack, msg=str(row.stay_date))
			self.assertAlmostEqual(
				flt(row.rate), (price - off) / (1 + self.vat / 100), delta=0.011, msg=str(row.stay_date)
			)
		on_top = 0 if self.inside else self.levy * len(cuts)
		self.assertAlmostEqual(
			flt(doc.amount_after_tax), sum(price - off for off in cuts.values()) + on_top, places=2
		)


class DateChangeMatrixTests(DiscountExtendCase):
	"""Every tax, levy and discount shape, for each way the dates change."""

	def check_ota(self, kind, value):
		off = cut(self.price, kind, value)
		with self.subTest(by="OTA", change="one night more"):
			name = self.booked(5, 7, kind, value)
			self.assertEqual(self.judged(name, 5, 8), {d(7)})
			self.ota_dates(name, 5, 8)
			self.assert_bill(name, {5: off, 6: off, 7: 0})
			notes = self.doc(name).special_requests or ""
			self.assertIn(f"kept approved desk discount on {d(5)}, {d(6)}", notes)
			self.assertIn(f"added night(s) {d(7)} priced without unapproved discount", notes)
		for change, first, last in (("leaves earlier", 5, 7), ("arrives later", 6, 8)):
			with self.subTest(by="OTA", change=change):
				name = self.booked(5, 8, kind, value)
				self.assertEqual(self.judged(name, first, last), set())
				self.ota_dates(name, first, last)
				self.assert_bill(name, dict.fromkeys(range(first, last), off))
				self.assertFalse(self.doc(name).channel_review_needed)

	def check_desk(self, kind, value):
		off = cut(self.price, kind, value)
		with self.subTest(by="desk", change="one night more, discount on the stay"):
			name = self.booked(5, 7, kind, value)
			self.assertEqual(self.judged(name, 5, 8), {d(7)})
			with self.assertRaises(frappe.PermissionError):
				self.desk_dates(name, 5, 8)
			self.assert_bill(name, {5: off, 6: off})
			self.desk_dates(name, 5, 8, **SIGNED)
			self.assert_bill(name, {5: off, 6: off, 7: off})
		with self.subTest(by="desk", change="one night more, discount on its own nights"):
			name = self.booked(5, 7, kind, value, own_nights=True)
			pv = self.as_user(DESK, api.amend_stay_preview, name, d(5), d(8))
			self.assertFalse(pv["needs_supervisor"])
			self.desk_dates(name, 5, 8)
			self.assert_bill(name, {5: off, 6: off, 7: 0})
		for change, first, last in (("leaves earlier", 5, 7), ("arrives later", 6, 8)):
			with self.subTest(by="desk", change=change):
				name = self.booked(5, 8, kind, value)
				pv = self.as_user(DESK, api.amend_stay_preview, name, d(first), d(last))
				self.assertFalse(pv["needs_supervisor"])
				self.desk_dates(name, first, last)
				self.assert_bill(name, dict.fromkeys(range(first, last), off))

	def check(self, vat, levy, inside, price=LAST_NIGHT_PRICE):
		self.configure(vat, levy, inside, price)
		for kind, value in DISCOUNTS:
			with self.subTest(discount=(kind, value)):
				self.check_ota(kind, value)
				self.check_desk(kind, value)

	def test_untaxed_room_hotel_tax_inside(self):
		self.check(0, 2000, 1)

	def test_untaxed_room_hotel_tax_on_top(self):
		self.check(0, 2000, 0)

	def test_untaxed_room_no_hotel_tax(self):
		for inside in (1, 0):
			with self.subTest(inside=inside):
				self.check(0, 0, inside)

	def test_18pct_room_hotel_tax_inside(self):
		self.check(18, 2000, 1)

	def test_18pct_room_hotel_tax_inside_price_drifting_every_night(self):
		self.check(18, 2000, 1, EVERY_NIGHT_PRICE)

	def test_18pct_room_hotel_tax_on_top(self):
		self.check(18, 2000, 0)

	def test_18pct_room_no_hotel_tax_inside(self):
		self.check(18, 0, 1)

	def test_18pct_room_no_hotel_tax_on_top(self):
		self.check(18, 0, 0)


class RepeatedAndLockedStayTests(DiscountExtendCase):
	def test_a_second_extension_keeps_the_first_approval(self):
		for price in (LAST_NIGHT_PRICE, EVERY_NIGHT_PRICE):
			self.configure(18, 2000, 1, price)
			for kind, value in DISCOUNTS:
				with self.subTest(price=price, discount=(kind, value)):
					off = cut(price, kind, value)
					name = self.booked(5, 7, kind, value)
					self.ota_dates(name, 5, 8)
					self.ota_dates(name, 5, 9)
					self.assert_bill(name, {5: off, 6: off, 7: 0, 8: 0})
					self.ota_dates(name, 5, 7)
					self.assert_bill(name, {5: off, 6: off})

	def test_a_rate_plan_stay_keeps_its_discount(self):
		"""A rate plan sells at an exact price too, wherever the hotel tax is:
		450,000 is 381,355.93 net, 381,355.94 on the last of three nights."""
		for inside in (1, 0):
			self.configure(18, 2000, inside)
			plan = self.ten_off()
			for kind, value in DISCOUNTS:
				off = cut(450000, kind, value)
				with self.subTest(inside=inside, discount=(kind, value), change="one night more"):
					name = self.booked(5, 8, kind, value, rate_plan=plan)
					self.ota_dates(name, 5, 9)
					self.assert_bill(name, {5: off, 6: off, 7: off, 8: 0}, price=450000)
				with self.subTest(inside=inside, discount=(kind, value), change="arrives later"):
					name = self.booked(5, 8, kind, value, rate_plan=plan)
					self.ota_dates(name, 6, 8)
					self.assert_bill(name, {6: off, 7: off}, price=450000)

	def test_a_discount_saved_from_the_rounded_net_is_still_the_approved_one(self):
		"""A stay booked with its discount before this fix holds 50,000.01 off
		each 200,000 night, on the night's own net (no remainder)."""
		self.configure(18, 2000, 1, EVERY_NIGHT_PRICE)
		for change, first, last, cuts in (
			("one night more", 5, 9, {5: 50000, 6: 50000, 7: 50000, 8: 0}),
			("arrives later", 6, 8, {6: 50000, 7: 50000}),
		):
			with self.subTest(change=change):
				name = self.booked(5, 8, "Percent", 25)
				for row in self.doc(name).night_rates:
					frappe.db.set_value(
						"Reservation Night Rate",
						row.name,
						{"base_rate": 169491.53, "discount_amount": 50000.01},
					)
				self.ota_dates(name, first, last)
				self.assert_bill(name, cuts)

	def test_nights_on_the_folio_never_change(self):
		for vat, price in ((0, LAST_NIGHT_PRICE), (18, LAST_NIGHT_PRICE), (18, EVERY_NIGHT_PRICE)):
			self.configure(vat, 2000, 1, price)
			for kind, value in DISCOUNTS:
				for change, last, cuts in (("one night more", 3, 2), ("leaves earlier", 1, 1)):
					with self.subTest(vat=vat, price=price, discount=(kind, value), change=change):
						off = cut(price, kind, value)
						name = self.booked(0, 2, kind, value, own_nights=True)
						stay = self.doc(name)
						stay.status = "Checked In"
						stay.save(ignore_permissions=True)
						folio.post_room_night(stay, d(0))
						lines, night = self.folio_lines(name), self.night(name, 0)
						self.assertTrue(lines)

						self.desk_dates(name, 0, last)

						self.assertEqual(self.folio_lines(name), lines)
						self.assertEqual(self.night(name, 0), night)
						expected = [off] * cuts + [0] * (last - cuts)
						self.assert_bill(name, dict(enumerate(expected)))
						for n in range(1, last):
							folio.post_room_night(self.doc(name), d(n))
						self.assertAlmostEqual(
							sum(amount + tax for _name, _kind, amount, tax in self.folio_lines(name)),
							sum(price - x for x in expected),
							places=2,
						)

	def folio_lines(self, name: str) -> list[tuple]:
		folios = frappe.get_all("Folio", filters={"reservation": name}, pluck="name")
		return [
			(c.name, c.charge_type, flt(c.amount), flt(c.gst_amount))
			for c in frappe.get_all(
				"Folio Charge",
				filters={"parent": ("in", folios)},
				order_by="creation, idx",
				fields=["name", "charge_type", "amount", "gst_amount"],
			)
		]

	def night(self, name: str, n: int) -> tuple:
		row = self.doc(name).night_rates[n]
		return tuple(flt(row.get(f)) for f in ("rate", "gst_rate", "base_rate", "discount_amount"))


class OneShillingTests(DiscountExtendCase):
	"""The check stays exact: one shilling of real change is still caught."""

	def check(self, probe) -> None:
		for vat, price in ((0, LAST_NIGHT_PRICE), (18, LAST_NIGHT_PRICE), (18, EVERY_NIGHT_PRICE)):
			for kind, value in DISCOUNTS:
				with self.subTest(vat=vat, price=price, discount=(kind, value)):
					self.configure(vat, 2000, 1, price)
					probe(price, kind, value)

	def test_a_rate_card_one_shilling_up_or_down_judges_every_night(self):
		def probe(price, kind, value):
			for step in (1, -1):
				self.set_price(price)
				name = self.booked(5, 7, kind, value)
				self.set_price(price + step)
				self.assertEqual(self.judged(name, 5, 8), {d(5), d(6), d(7)})
				self.assertEqual(self.judged(name, 6, 7), {d(6)})
				# as before: the approval was for the old price
				self.ota_dates(name, 5, 8)
				self.assert_bill(name, {5: 0, 6: 0, 7: 0}, price=price + step)

		self.check(probe)

	def test_one_shilling_on_one_night_judges_that_night(self):
		def probe(_price, kind, value):
			for n in (5, 6):
				name = self.booked(5, 7, kind, value)
				with self.season(n, n, "Amount", 1):
					self.assertEqual(self.judged(name, 5, 8), {d(n), d(7)})

		self.check(probe)

	def test_a_discount_off_the_approved_one_is_judged(self):
		def probe(_price, kind, value):
			name = self.booked(5, 7, kind, value)
			for step in (1, -1, 0.02, -0.02):
				for i in (0, 1):
					old, new, rows = self.repriced(name, 5, 8)
					rows[i]["discount_amount"] = flt(rows[i]["discount_amount"]) + step
					self.assertIn(rows[i]["stay_date"], new.judged_nights(old, rows), (step, "new"))
					old, new, rows = self.repriced(name, 5, 8)
					old.night_rates[i].discount_amount = flt(old.night_rates[i].discount_amount) + step
					self.assertIn(rows[i]["stay_date"], new.judged_nights(old, rows), (step, "saved"))

		self.check(probe)


class OnePriceRuleTests(DiscountExtendCase):
	"""Every night of a stay takes its discount off one price, by one rule.

	With the hotel tax inside the price, or on a rate plan, that is the whole
	shilling the night sells at. On any other stay it is the gross of the night's
	own rounded net, which may hold a fraction of a shilling. The rule belongs to
	the stay: a night may not take whichever of the two is better."""

	def exact(self, row) -> int:
		"""The whole-shilling price the night sells at, from its exact net."""
		return int(flt(row.get("quoted_base_rate")) * (1 + self.vat / 100) + 0.5)

	def rounded(self, row) -> float:
		"""The gross of the night's own rounded net."""
		return float(entry_rate(row.get("base_rate"), self.vat, True, 2))

	def take_off(self, row, price: float, kind: str, value: float) -> float:
		"""Rewrite a night as its discount taken off `price`; how far the discount moved."""
		room = frappe.get_cached_doc("Room Type", self.levy_rt)
		net, gst, off = discount_night(PROP, room, row.get("base_rate"), self.vat, price, kind, value, True)
		moved = float(off) - flt(row.get("discount_amount"))
		row.update({"rate": float(net), "gst_rate": float(gst), "discount_amount": float(off)})
		return moved

	def assert_judged(self, name: str, change, *expected: int, msg=None) -> None:
		"""One night more, with `change(saved nights, new nights)` made to the
		nights first: exactly the `expected` ones and the night added are judged."""
		old, new, rows = self.repriced(name, 5, 8)
		change(old.night_rates, rows)
		self.assertEqual(new.judged_nights(old, rows), {d(7), *(d(n) for n in expected)}, msg)

	def assert_exact_to_a_hundredth(self, name: str, steps=(0.02, -0.02, 1, -1)) -> None:
		"""A discount off by a step, on either side of the date change, is judged."""
		for step in steps:
			for i in (0, 1):
				for side in (0, 1):

					def shift(*sides, i=i, side=side, step=step):
						row = sides[side][i]
						row.update({"discount_amount": flt(row.get("discount_amount")) + step})

					self.assert_judged(name, shift, 5 + i, msg=(step, i, ("saved", "new")[side]))

	def discounts(self, **shape):
		"""A two-night stay for each discount."""
		for kind, value in DISCOUNTS:
			name = self.booked(5, 7, kind, value, **shape)
			with self.subTest(discount=(kind, value)):
				self.assert_judged(name, lambda _was, _now: None)
			yield name, kind, value

	def test_a_fraction_of_a_shilling_is_not_rounded_away(self):
		"""Hotel tax on top, no rate plan: 200,000.51 is not 200,001. Half a
		shilling a night is a real change of price."""
		for card, pct in ((200000.49, 0), (200000.51, 0), (198051, 1)):  # 198,051 + 1% = 200,031.51
			self.configure(18, 2000, 0, card)
			with self.season(5, 8, "Percent", pct) if pct else nullcontext():
				for name, kind, value in self.discounts():
					for side in (0, 1):
						with self.subTest(card=card, discount=(kind, value), rounded=("saved", "new")[side]):

							def whole(*sides, side=side, kind=kind, value=value):
								for row in sides[side]:
									moved = self.take_off(row, self.exact(row), kind, value)
									self.assertGreater(abs(moved), 0.48)

							self.assert_judged(name, whole, 5, 6)
					with self.subTest(card=card, discount=(kind, value), off_by="0.02 and 1"):
						self.assert_exact_to_a_hundredth(name)

	def test_a_fraction_with_the_hotel_tax_inside_sells_at_the_whole_shilling(self):
		"""Both sides take the discount off 200,001, so it stays. A discount saved
		off 200,000.51 is half a shilling away from it, so it is judged."""
		self.configure(18, 2000, 1, 200000.51)
		for name, kind, value in self.discounts():
			with self.subTest(discount=(kind, value), saved="off the rounded net"):

				def fraction(was, _now, kind=kind, value=value):
					for row in was:
						self.take_off(row, self.rounded(row), kind, value)

				self.assert_judged(name, fraction, 5, 6)

	def test_the_exact_price_never_goes_back_to_the_rounded_net(self):
		"""The old rounding (200,000.01) may move to the exact price, never back."""
		for shape, inside, card in (("hotel tax inside", 1, 200000), ("rate plan", 0, 400000)):
			self.configure(18, 2000, inside, card)
			plan = {} if inside else {"rate_plan": self.ten_off()}
			for name, kind, value in self.discounts(**plan):
				for nights in ((0, 1), (0,), (1,)):
					with self.subTest(shape=shape, discount=(kind, value), back_on=nights):

						def back(_was, now, nights=nights, kind=kind, value=value):
							for i in nights:
								self.assertAlmostEqual(
									self.take_off(now[i], self.rounded(now[i]), kind, value), 0.01, places=6
								)

						self.assert_judged(name, back, *(5 + i for i in nights))

	def test_a_stay_on_its_rounded_nets_takes_no_exact_night(self):
		"""The other way round: hotel tax on top, no rate plan."""
		self.configure(18, 2000, 0, EVERY_NIGHT_PRICE)
		for name, kind, value in self.discounts():
			for nights in ((0, 1), (0,), (1,)):
				with self.subTest(discount=(kind, value), exact_on=nights):

					def exact(_was, now, nights=nights, kind=kind, value=value):
						for i in nights:
							self.assertAlmostEqual(
								self.take_off(now[i], self.exact(now[i]), kind, value), -0.01, places=6
							)

					self.assert_judged(name, exact, *(5 + i for i in nights))

	def test_nights_saved_both_ways_move_to_the_exact_price(self):
		"""A stay booked with one night's discount before the fix, and given the
		other night's later: one saved 0.01 off, one exact. Both are the approved
		discount, and every new night is exact."""
		self.configure(18, 2000, 1, EVERY_NIGHT_PRICE)
		for name, kind, value in self.discounts():
			with self.subTest(discount=(kind, value)):

				def one_old(was, _now, kind=kind, value=value):
					self.take_off(was[0], self.rounded(was[0]), kind, value)

				self.assert_judged(name, one_old)

	def test_an_agreed_rate_is_judged_only_where_the_discount_moves(self):
		"""Hotel tax on top: a discount given on an agreed rate comes off the whole
		shilling, and a date change prices it off the rounded net again. At
		450,000 that is the same price; at 180,000.51 it was 180,001."""
		self.configure(18, 2000, 0)
		for rate, moves in ((450000, 0), (180000.51, 3)):
			for kind, value in DISCOUNTS:
				with self.subTest(rate=rate, discount=(kind, value)):
					self.room_no += 1
					room = make_room(PROP, self.levy_rt, f"L{self.room_no}")
					name = make_reservation(PROP, self.levy_rt, d(5), d(8), room=room, auto_price=1).name
					self.agree(name, rate, **SIGNED)
					self.discount(name, discount_type=kind, discount_value=value, **PROMO, **SIGNED)
					old, new, rows = self.repriced(name, 5, 9)
					moved = {
						row["stay_date"]
						for was, row in zip(old.night_rates, rows, strict=False)
						if abs(flt(was.discount_amount) - flt(row["discount_amount"])) > 0.011
					}
					self.assertEqual(len(moved), moves)
					self.assertEqual(new.judged_nights(old, rows), {*moved, d(8)})

	def test_a_rate_plan_with_the_hotel_tax_on_top_is_exact_to_a_hundredth(self):
		self.configure(18, 2000, 0, 400000)
		for name, kind, value in self.discounts(rate_plan=self.ten_off()):
			with self.subTest(discount=(kind, value)):
				self.assert_exact_to_a_hundredth(name)

	def test_rates_without_tax_need_no_help(self):
		"""Tax added on top of the rate: nothing is rounded into the price, and a
		hundredth is a change of price."""
		for inside in (1, 0):
			for card in (EVERY_NIGHT_PRICE, 200000.51):
				self.configure(18, 2000, inside, card, tax_inside=0)
				for name, kind, value in self.discounts():
					with self.subTest(inside=inside, card=card, discount=(kind, value)):
						saved = [(r.rate, r.base_rate, r.discount_amount) for r in self.doc(name).night_rates]
						self.assertEqual(self.judged(name, 6, 7), set())
						self.assert_exact_to_a_hundredth(name, (0.01, -0.01, 0.02, -0.02, 1, -1))
						self.ota_dates(name, 5, 8)
						rows = self.doc(name).night_rates
						self.assertEqual([(r.rate, r.base_rate, r.discount_amount) for r in rows[:2]], saved)
						self.assertEqual(flt(rows[2].discount_amount), 0)

	def test_one_other_change_on_a_night_whose_base_stands_is_judged(self):
		"""A middle night saved 0.01 off by the old rounding is let through with
		the same base. Its rate, its tax rate, its demand premium and the base
		itself are each still checked."""
		one, both = ((0,), (1,)), ((0, 1),)  # the saved night, the new one
		changes = (
			("rate", (1, -1, 0.02, -0.02), one),
			("gst_rate", (-2, 0.01), one),
			("demand_premium_pct", (5,), one),
			("base_rate", (1, -1, 0.02, -0.02), both),
		)
		cases = [(field, step, on) for field, steps, sides in changes for step in steps for on in sides]
		self.configure(18, 2000, 1, EVERY_NIGHT_PRICE)
		for kind, value in DISCOUNTS:
			name = self.booked(5, 8, kind, value)
			for field, step, on in (("rate", 0, ()), *cases):
				with self.subTest(discount=(kind, value), field=field, step=step, on=on):
					old, new, rows = self.repriced(name, 5, 9)
					night = (old.night_rates[1], rows[1])
					self.take_off(night[0], self.rounded(night[0]), kind, value)
					self.assertEqual(night[0].base_rate, night[1]["base_rate"])
					for side in on:
						night[side].update({field: flt(night[side].get(field)) + step})
					self.assertEqual(d(6) in new.judged_nights(old, rows), bool(on))

	def test_a_last_night_whose_base_moved_is_judged(self):
		"""The last night's base may hold the stay's rounding remainder and nothing
		else, though its discount and rate stand."""
		for inside, card in ((1, LAST_NIGHT_PRICE), (1, EVERY_NIGHT_PRICE), (0, 400000)):
			self.configure(18, 2000, inside, card)
			for name, kind, value in self.discounts(**({} if inside else {"rate_plan": self.ten_off()})):
				for step in (1, -1, 0.02, -0.02):
					for side in (0, 1):
						with self.subTest(card=card, discount=(kind, value), step=step, on=side):

							def move(*sides, side=side, step=step):
								row = sides[side][1]
								row.update({"base_rate": flt(row.get("base_rate")) + step})

							self.assert_judged(name, move, 6)
