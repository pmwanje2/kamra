"""A card is taken in every currency the hotel has a card settlement account for.

OPERA and SAP post a payment method through its own account, so the account's
currency decides what the card terminal may charge. The bridge reports those
currencies in the tender matrix.
"""

import json
from datetime import datetime
from itertools import count
from pathlib import Path
from unittest.mock import patch

import frappe

from kamra import api, audit_pack_details, cashier, ledger, localization, refunds
from kamra import folio as folio_mod
from kamra.kamra.doctype.folio import folio as folio_controller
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
from kamra.tests.test_configurable_masters import add_code
from kamra.tests.test_payment_rate_window import BookRateFixture

CARD_USD = [
	{"mode": "Cash", "currencies": ["UGX", "USD"]},
	{"mode": "Card", "currencies": ["UGX", "USD"]},
	{"mode": "Bank Transfer", "currencies": ["UGX", "USD"]},
	{"mode": "Mobile Money", "currencies": ["UGX"]},
]
CARD_HOME = [{**row, "currencies": ["UGX"]} if row["mode"] == "Card" else row for row in CARD_USD]


class CardForeignCurrencyCase(BookRateFixture, AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, country="Uganda", currency="UGX", business_date=TODAY, require_cashier_pin=0,
		              security_deposit_amount=100_000)
		self.rt = make_room_type(PROP_A, "UTC", base_price=100_000)
		self.rooms = (make_room(PROP_A, self.rt, f"UTC{n}") for n in count(1))
		self.publish(TODAY, 3700, "USD")
		self.session = cashier.open_session(PROP_A, 0)["name"]
		self.matrix(CARD_USD)

	def matrix(self, rows):
		self.enterContext(patch.object(localization, "tender_modes", return_value=rows))

	def stay(self, **fields):
		return make_reservation(PROP_A, self.rt, d(0), d(2), **{"status": "Checked In", "room": next(self.rooms), **fields})

	def folio(self, **fields):
		return guest_folio(self.stay(**fields).name)

	def group(self):
		gb = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP_A, "group_name": "UT Card Group",
			"check_in_date": d(0), "check_out_date": d(2), "master_pays": "Room only",
		}).insert(ignore_permissions=True)
		self.stay(group_booking=gb.name)
		return gb.name

	def last(self, folio):
		return frappe.get_doc("Folio", folio).payments[-1]

	def assert_card_usd(self, row, fx=20, home=74_000):
		self.assertEqual(
			(row.mode, row.currency, float(row.fx_amount or 0), float(row.amount), float(row.exchange_rate or 0)),
			("Card", "USD", fx, home, 3700))


class TestTakeCardInForeignCurrency(CardForeignCurrencyCase):
	def test_payment_posts_the_card_currency_at_the_published_rate(self):
		folio = self.folio()
		quote = ledger.payment_rate(PROP_A, "USD", 20, folio=folio, mode="Card")
		api.add_folio_payment(folio, "Card", 20, reference="AUTH-1", currency="USD", quote_id=quote["quote_id"])
		self.assert_card_usd(self.last(folio))
		txn = frappe.get_last_doc("Cashier Transaction", {"session": self.session})
		self.assertEqual((txn.mode, txn.currency, float(txn.fx_amount), float(txn.amount)), ("Card", "USD", 20, 74_000))
		totals = cashier._recompute_session_totals(self.session, persist=False)
		self.assertEqual((totals["card"], totals["expected_cash"], totals["foreign_cash"]), (74_000, 0, 0))
		self.assertFalse(cashier.session_report(self.session).get("foreign_drawers"))

	def test_advance_is_taken_in_the_card_currency(self):
		res = self.stay(status="Confirmed")
		paid = api.record_advance(res.name, 20, "Card", reference="AUTH-2", currency="USD")
		row = self.last(paid["folio"])
		self.assert_card_usd(row)
		self.assertEqual((row.payment_kind, paid["paid"]), ("Advance", 74_000))

	def test_split_payment_takes_a_card_currency_and_honours_its_quote(self):
		folio = self.folio()
		quote = ledger.payment_rate(PROP_A, "USD", 20, folio=folio, mode="Card")["quote_id"]
		rows = [dict(folio=folio, mode="Mobile Money", amount=5000, reference="MM-1"),
		        dict(folio=folio, mode="Card", amount=20, currency="USD", reference="AUTH-3", quote_id="stale")]
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-CASHIER-FX-RATE"):
			api.add_folio_payments(rows)
		self.assertFalse(frappe.get_doc("Folio", folio).payments)
		rows[1]["quote_id"] = quote
		out = api.add_folio_payments(rows)
		self.assertEqual(out["posted"], 2)
		self.assert_card_usd(self.last(folio))

	def test_group_bill_is_settled_in_the_card_currency(self):
		gb = self.group()
		bill = folio_mod.open_group_folio(gb)
		api.add_folio_charge(bill, "Room", "Group night", 100_000, gst_rate=0)
		quote = ledger.payment_rate(PROP_A, "USD", 20, folio=bill, mode="Card")["quote_id"]
		out = api.settle_group_bill(gb, mode="Card", amount=20, currency="USD", quote_id=quote, reference="AUTH-4")
		self.assert_card_usd(self.last(bill))
		self.assertFalse(out["closed"])
		with self.assertRaisesRegex(frappe.ValidationError, "amount"):
			api.settle_group_bill(gb, mode="Card", currency="USD", reference="AUTH-5")

	def test_security_deposit_keeps_the_currency_only_where_its_refund_can(self):
		folio = self.folio()
		stay = frappe.db.get_value("Folio", folio, "reservation")
		rates = {"siteops_fx.get_rate_by_type": frappe._dict(name="Typed rates")}
		# the ERP must refund a deposit itself, and price both ways of it
		for refund_ready, scripts in ((False, rates), (True, {})):
			with patch("kamra.refunds.native_ready_deposit", return_value=refund_ready), \
			     patch("kamra.erp_bridge.get_bridge_script", side_effect=scripts.get):
				self.assertFalse(api.security_deposit(stay)["foreign_currency"])
				with self.assertRaisesRegex(frappe.ValidationError, "refunded in that currency"):
					api.collect_security_deposit(stay, 20, mode="Card", reference="AUTH-6", currency="USD")
		self.assertFalse(frappe.get_doc("Folio", folio).payments)
		with patch("kamra.refunds.native_ready_deposit", return_value=True), \
		     patch("kamra.erp_bridge.get_bridge_script", side_effect=rates.get):
			self.assertTrue(api.security_deposit(stay)["foreign_currency"])
			api.collect_security_deposit(stay, 20, mode="Card", reference="AUTH-6", currency="USD")
		self.assert_card_usd(self.last(folio))
		self.assertEqual(float(frappe.db.get_value("Security Deposit", {"reservation": stay}, "collected_amount")), 74_000)

	def test_day_totals_keep_each_card_currency_apart(self):
		folio = self.folio()
		api.add_folio_payment(folio, "Card", 20, reference="AUTH-7", currency="USD")
		api.add_folio_payment(folio, "Card", 5, reference="AUTH-8", currency="USD")
		api.add_folio_payment(folio, "Card", 30_000, reference="AUTH-9")
		rows = {(r["mode"], r["currency"]): (r["fx_amount"], r["home_amount"])
		        for r in audit_pack_details.receipt_detail(PROP_A, TODAY)["by_tender_currency"]}
		self.assertEqual(rows, {("Card", "USD"): (25, 92_500), ("Card", "UGX"): (30_000, 30_000)})


class TestCardWithoutASettlementAccount(CardForeignCurrencyCase):
	def test_refusal_says_what_is_missing_and_who_sets_it_up(self):
		folio = self.folio()
		self.matrix(CARD_HOME)
		with self.assertRaises(frappe.ValidationError) as refused:
			api.add_folio_payment(folio, "Card", 20, reference="AUTH-1", currency="USD")
		message = str(refused.exception)
		for part in ("KMR-FX-004", "Card", "settlement account in USD", "Finance", "Payment Methods", "UGX",
		             "Nothing was recorded"):
			self.assertIn(part, message)
		self.assertFalse(frappe.get_doc("Folio", folio).payments)

	def test_a_property_without_a_posting_matrix_charges_cards_in_its_own_currency(self):
		folio = self.folio()
		self.matrix(None)
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-FX-004.*UGX"):
			api.add_folio_payment(folio, "Card", 20, reference="AUTH-1", currency="USD")

	def test_the_matrix_opens_a_foreign_currency_for_cards_only(self):
		self.matrix([{**row, "currencies": ["UGX", "USD"]} for row in CARD_USD])
		self.assertEqual(ledger._tender_currencies(PROP_A, mode="Card"), {"UGX", "USD"})
		self.assertEqual(ledger._tender_currencies(PROP_A, mode="Mobile Money"), {"UGX"})

	def test_refusal_names_the_card_method_that_takes_the_currency(self):
		add_code("Payment Method", "UT Card USD", property=PROP_A, tender_type="Card")
		folio = self.folio()
		self.matrix([*CARD_HOME, {"mode": "UT Card USD", "currencies": ["USD"]}])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-FX-004.*UT Card USD"):
			api.add_folio_payment(folio, "Card", 20, reference="AUTH-1", currency="USD")
		api.add_folio_payment(folio, "UT Card USD", 20, reference="AUTH-1", currency="USD")
		self.assertEqual((self.last(folio).currency, float(self.last(folio).fx_amount)), ("USD", 20))


class TestReturnCardMoney(CardForeignCurrencyCase):
	"""The ERP pays a card refund out of the account the receipt went to, so Kamra must offer it that card."""

	def test_a_refund_request_may_go_back_to_the_card_in_its_own_currency(self):
		self.assertIn("Card", refunds.request_policy(PROP_A, foreign_currency="USD")[0])
		self.matrix(CARD_HOME)
		self.assertNotIn("Card", refunds.request_policy(PROP_A, foreign_currency="USD")[0])


class TestForeignPaymentRounding(CardForeignCurrencyCase):
	"""USD 63.59 at 3,700 posts UGX 235,283: a card cannot pay UGX 235,280 to the shilling."""

	def setUp(self):
		super().setUp()
		ledger.ensure_default_transaction_codes()
		frappe.db.set_value("Transaction Code", "9400", "gl_code", "SET-9400")

	def bill(self, amount, *paid):
		folio = self.folio()
		api.add_folio_charge(folio, "Misc", "Stay", amount, gst_rate=0)
		for n, (mode, money, currency) in enumerate(paid):
			api.add_folio_payment(folio, mode, money, reference=f"{folio}-{n}", currency=currency)
		return folio, api.settlement_difference_preview(folio)

	def test_the_nearest_card_amount_settles_the_bill(self):
		for due, usd, left in ((235_280, 63.59, -3), (235_250, 63.58, 4)):
			folio, view = self.bill(due, ("Card", usd, "USD"))
			self.assertEqual((view["residual"], view["reason"], view["transaction_code"], view["clearable"]),
			                 (left, "translation_rounding", "9400", True))
			self.assertEqual((view["foreign_currency"], view["foreign_charges"], view["foreign_payments"]), ("USD", usd, usd))
			self.assertEqual(api.clear_settlement_difference(folio, f"round-{due}")["balance"], 0)

	def test_the_rest_of_a_bill_paid_partly_in_the_hotel_currency(self):
		_folio, view = self.bill(335_280, ("Cash", 100_000, None), ("Card", 63.59, "USD"))
		self.assertEqual((view["residual"], view["reason"], view["clearable"]), (-3, "translation_rounding", True))

	def test_one_cent_off_is_not_rounding(self):
		for usd in (63.58, 63.6):
			_folio, view = self.bill(235_280, ("Card", usd, "USD"))
			self.assertFalse(view["clearable"])
			self.assertIsNone(view["reason"])

	def test_the_limit_is_half_the_smallest_unit_at_the_rate_used(self):
		"""Half a cent at 3,700 is UGX 18.5. A larger difference is money and stays on the bill."""
		for due, left in ((235_301, 18), (235_265, -18), (235_302, 19), (235_264, -19)):
			folio, view = self.bill(due, ("Card", 63.59, "USD"))
			self.assertEqual((view["residual"], view["clearable"]), (left, abs(left) <= 18.5))
			if abs(left) > 18.5:
				with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
					api.clear_settlement_difference(folio, f"round-{due}")
				self.assertEqual(frappe.get_doc("Folio", folio).balance, left)

	def test_each_card_payment_has_its_own_limit(self):
		"""A stay that pays by card twice may leave half a cent twice. Together that is the most that is ever cleared."""
		folio, view = self.bill(235_295, ("Card", 63.59, "USD"))
		self.assertEqual(api.clear_settlement_difference(folio, "first")["balance"], 0)
		api.add_folio_charge(folio, "Misc", "Second night", 235_295, gst_rate=0)
		api.add_folio_payment(folio, "Card", 63.59, reference=f"{folio}-second", currency="USD")
		self.assertEqual(frappe.get_doc("Folio", folio).balance, 12)
		view = api.settlement_difference_preview(folio)
		self.assertEqual((view["reason"], view["clearable"]), ("translation_rounding", True))
		self.assertEqual(api.clear_settlement_difference(folio, "second")["balance"], 0)
		api.add_folio_charge(folio, "Misc", "Water", 15, gst_rate=0)
		self.assertFalse(api.settlement_difference_preview(folio)["clearable"])
		self.assertEqual(frappe.get_doc("Folio", folio).balance, 15)

	def test_the_amount_on_screen_is_the_amount_charged_and_saved(self):
		"""Bill, preview, server check and receipt agree to the cent. The screens' tests read the same table.
		The digits come from the currency: none for yen, three for dinar."""
		self.matrix([{"mode": "Card", "currencies": ["UGX", "USD", "EUR", "JPY", "KWD"]}])
		for row in json.loads((Path(__file__).parent / "fixtures/card_amounts.json").read_text()):
			with self.subTest(**row):
				self.book_rows.clear()
				self.publish(TODAY, row["rate"], row["currency"])
				folio, _view = self.bill(row["due"])
				self.assertEqual(ledger.folio_in_currency(folio, row["currency"])["balance"], row["amount"])
				quote = ledger.payment_rate(PROP_A, row["currency"], row["amount"], folio=folio, mode="Card")
				self.assertEqual((quote["fx_amount"], quote["home_amount"]), (row["amount"], row["posted"]))
				api.add_folio_payment(folio, "Card", row["amount"], reference=folio, currency=row["currency"],
				                      quote_id=quote["quote_id"])
				paid = self.last(folio)
				self.assertEqual((float(paid.fx_amount), float(paid.amount)), (row["amount"], row["posted"]))
				view = api.settlement_difference_preview(folio)
				self.assertEqual((view["residual"], view["reason"], view["clearable"]),
				                 (row["due"] - row["posted"], "translation_rounding", True))
				self.assertEqual(api.clear_settlement_difference(folio, "round")["balance"], 0)

	def test_a_group_bill_closes_after_its_rounding_is_cleared(self):
		"""The ERP takes a clearing line from the clearing action only, so the payment must not write one itself."""
		gb = self.group()
		bill = folio_mod.open_group_folio(gb)
		api.add_folio_charge(bill, "Room", "Group night", 235_280, gst_rate=0)
		for _attempt in range(2):  # the payment, then a repeat after a lost answer
			out = api.settle_group_bill(gb, mode="Card", amount=63.59, currency="USD", reference="AUTH-4", idempotency_key="g1")
			left = out["difference"]
			self.assertEqual((out["closed"], left["residual"], left["reason"], left["clearable"]),
			                 (False, -3, "translation_rounding", True))
		doc = frappe.get_doc("Folio", bill)
		self.assertEqual((len(doc.payments), [c.transaction_code for c in doc.charges if c.transaction_code == "9400"]), (1, []))
		api.clear_settlement_difference(bill, "g1:rounding", left["modified"])
		done = api.settle_group_bill(gb, window_no=out["window_no"])
		self.assertEqual((done["closed"], done["balance"]), (True, 0))

	def test_a_group_bill_with_money_left_on_it_reports_no_rounding(self):
		gb = self.group()
		api.add_folio_charge(folio_mod.open_group_folio(gb), "Room", "Group night", 235_280, gst_rate=0)
		out = api.settle_group_bill(gb, mode="Card", amount=63.58, currency="USD", reference="AUTH-5")
		self.assertEqual((out["closed"], out["difference"]), (False, None))


class TestCardRoundingUnderTheERPFence(CardForeignCurrencyCase):
	"""A bridged hotel's ERP refuses a clearing line from any action but the clearing one."""

	def setUp(self):
		super().setUp()
		ledger.ensure_default_transaction_codes()
		frappe.db.set_value("Transaction Code", "9400", "gl_code", "SET-9400")

		def fence(doc, *_args):
			old = doc.get_doc_before_save()
			known = {row.name for row in old.charges} if old else set()
			if frappe.form_dict.get("cmd") != "kamra.api.clear_settlement_difference" and any(
					row.transaction_code == "9400" and row.name not in known for row in doc.charges):
				frappe.throw("HSP-SET-001")
		self.enterContext(patch.object(folio_controller.Folio, "before_save", fence, create=True))

	def desk(self, action, *args, **fields):
		with patch.object(frappe.local, "form_dict", frappe._dict(cmd=f"kamra.api.{action}")):
			return getattr(api, action)(*args, **fields)

	def clear_the_rest(self, folio, usd, left):
		doc = frappe.get_doc("Folio", folio)
		self.assertEqual([(p.mode, p.currency, float(p.fx_amount)) for p in doc.payments], [("Card", "USD", usd)])
		self.assertEqual((doc.balance, [c.name for c in doc.charges if c.transaction_code == "9400"]), (left, []))
		view = self.desk("settlement_difference_preview", folio)
		self.assertEqual((view["residual"], view["reason"], view["clearable"]), (left, "translation_rounding", True))
		self.assertEqual(self.desk("clear_settlement_difference", folio, f"{folio}:rounding", view["modified"])["balance"], 0)
		doc.reload()
		self.assertEqual((doc.balance, [(c.charge_type, c.total) for c in doc.charges if c.transaction_code == "9400"]),
		                 (0, [("Exchange Difference", -left)]))

	def test_a_group_bill(self):
		for due, usd, left in ((235_250, 63.58, 4), (235_280, 63.59, -3)):
			gb = self.group()
			bill = folio_mod.open_group_folio(gb)
			api.add_folio_charge(bill, "Room", "Group night", due, gst_rate=0)
			out = self.desk("settle_group_bill", gb, mode="Card", amount=usd, currency="USD", reference=f"AUTH-{due}")
			self.assertFalse(out["closed"])
			self.clear_the_rest(bill, usd, left)
			self.assertTrue(self.desk("settle_group_bill", gb, window_no=out["window_no"])["closed"])

	def test_a_walk_in(self):
		frappe.db.set_value("Property", PROP_A, "rates_include_tax", 1)
		self.at(TODAY, "kamra.api")
		self.enterContext(patch("kamra.no_show.property_now", return_value=datetime.fromisoformat(f"{TODAY} 14:00")))
		self.enterContext(patch("kamra.kamra.doctype.reservation.reservation.today", return_value=TODAY))
		for due, usd, left in ((100_050, 27.04, 2), (100_000, 27.03, -11)):
			frappe.db.set_value("Room Type", self.rt, "base_price", due)
			res = self.desk("walk_in", PROP_A, self.rt, next(self.rooms), d(1), "Guest One", payment_mode="Card",
			                payment_amount=usd, currency="USD", payment_reference=f"AUTH-{due}")["reservation"]
			folio = guest_folio(res)
			folio_mod.post_room_night(frappe.get_doc("Reservation", res), TODAY)
			self.clear_the_rest(folio, usd, left)

	def test_a_booking_deposit(self):
		for due, usd, left in ((235_250, 63.58, 4), (235_280, 63.59, -3)):
			res = self.stay(status="Confirmed")
			folio = self.desk("record_advance", res.name, usd, "Card", currency="USD", reference=f"AUTH-{due}")["folio"]
			api.add_folio_charge(folio, "Misc", "Stay", due, gst_rate=0)
			self.clear_the_rest(folio, usd, left)
