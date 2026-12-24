"""A card is taken in every currency the hotel has a card settlement account for.

OPERA and SAP post a payment method through its own account, so the account's
currency decides what the card terminal may charge. The bridge reports those
currencies in the tender matrix.
"""

from unittest.mock import patch

import frappe

from kamra import api, audit_pack_details, cashier, ledger, localization
from kamra import folio as folio_mod
from kamra.tests.audit_fixtures import (
	PROP_A,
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
		self.rooms = iter([make_room(PROP_A, self.rt, f"UTC{n}") for n in range(1, 4)])
		self.publish(TODAY, 3700, "USD")
		self.session = cashier.open_session(PROP_A, 0)["name"]
		self.matrix(CARD_USD)

	def matrix(self, rows):
		self.enterContext(patch.object(localization, "tender_modes", return_value=rows))

	def stay(self, **fields):
		return make_reservation(PROP_A, self.rt, d(0), d(2), **{"status": "Checked In", "room": next(self.rooms), **fields})

	def folio(self, **fields):
		return guest_folio(self.stay(**fields).name)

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
		gb = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP_A, "group_name": "UT Card Group",
			"check_in_date": d(0), "check_out_date": d(2), "master_pays": "Room only",
		}).insert(ignore_permissions=True)
		self.stay(group_booking=gb.name)
		bill = folio_mod.open_group_folio(gb.name)
		api.add_folio_charge(bill, "Room", "Group night", 100_000, gst_rate=0)
		quote = ledger.payment_rate(PROP_A, "USD", 20, folio=bill, mode="Card")["quote_id"]
		out = api.settle_group_bill(gb.name, mode="Card", amount=20, currency="USD", quote_id=quote, reference="AUTH-4")
		self.assert_card_usd(self.last(bill))
		self.assertFalse(out["closed"])
		with self.assertRaisesRegex(frappe.ValidationError, "amount"):
			api.settle_group_bill(gb.name, mode="Card", currency="USD", reference="AUTH-5")

	def test_security_deposit_keeps_the_currency_only_where_its_refund_can(self):
		folio = self.folio()
		stay = frappe.db.get_value("Folio", folio, "reservation")
		with patch("kamra.refunds.native_ready_deposit", return_value=False):
			with self.assertRaisesRegex(frappe.ValidationError, "refunded in that currency"):
				api.collect_security_deposit(stay, 20, mode="Card", reference="AUTH-6", currency="USD")
		self.assertFalse(frappe.get_doc("Folio", folio).payments)
		with patch("kamra.refunds.native_ready_deposit", return_value=True):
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


class TestReturnCardMoney(CardForeignCurrencyCase):
	def paid(self, **kwargs):
		folio = self.folio()
		api.add_folio_payment(folio, "Card", 20, reference="AUTH-1", currency="USD", **kwargs)
		return folio, self.last(folio).name

	def test_refund_goes_back_to_the_card_in_its_own_currency(self):
		folio, row = self.paid()
		api.refund_folio_payment(folio, amount=5, currency="USD", reason="Early leave", payment_row=row)
		self.assert_card_usd(self.last(folio), -5, -18_500)
		# the money screen names the receipt and a home amount only
		api.refund_folio_payment(folio, amount=18_500, mode="Card", reason="Early leave", payment_row=row)
		self.assert_card_usd(self.last(folio), -5, -18_500)
		api.refund_folio_payment(folio, reason="Rest", payment_row=row)
		self.assert_card_usd(self.last(folio), -10, -37_000)
		doc = frappe.get_doc("Folio", folio)
		self.assertEqual((sum(p.fx_amount for p in doc.payments), sum(p.amount for p in doc.payments)), (0, 0))

	def test_a_receipt_is_refundable_after_its_account_was_switched_off(self):
		folio, row = self.paid()
		self.matrix(CARD_HOME)
		api.refund_folio_payment(folio, amount=20, currency="USD", reason="Cancelled", payment_row=row)
		self.assert_card_usd(self.last(folio), -20, -74_000)

	def correct(self, folio, row, key, **kwargs):
		boss = ensure_user("ut.card.fx.sup@test.local", ["Finance"])
		if not frappe.db.exists("Cashier PIN", boss):
			frappe.get_doc({"doctype": "Cashier PIN", "user": boss, "pin": "8394"}).insert(ignore_permissions=True)
		category = "Refund" if kwargs["action_type"] == "partial_refund" else "Payment Reversal"
		return api.correct_folio_payment(folio, row, reason_code=ledger.list_reason_codes(category)[0].code,
		                                 reason_note="Typed wrong", idempotency_key=key, supervisor_user=boss, supervisor_pin="8394", **kwargs)

	def test_correction_keeps_the_currency_the_card_was_charged_in(self):
		folio = self.folio()
		api.add_folio_payment(folio, "Bank Transfer", 20, reference="WIRE-1", currency="USD")
		self.correct(folio, self.last(folio).name, "fx-card-1", action_type="reclassify_tender", destination_mode="Card")
		self.assert_card_usd(self.last(folio))
		self.correct(folio, self.last(folio).name, "fx-card-2", action_type="reclassify_tender",
		             destination_mode="Bank Transfer")
		row = self.last(folio)
		self.assertEqual((row.mode, row.currency, float(row.fx_amount)), ("Bank Transfer", "USD", 20))

	def test_correction_to_a_card_without_that_account_uses_the_hotel_currency(self):
		folio = self.folio()
		api.add_folio_payment(folio, "Bank Transfer", 20, reference="WIRE-1", currency="USD")
		self.matrix(CARD_HOME)
		self.correct(folio, self.last(folio).name, "fx-card-3", action_type="reclassify_tender", destination_mode="Card")
		row = self.last(folio)
		self.assertEqual((row.mode, row.currency, float(row.fx_amount or 0), float(row.amount)), ("Card", "UGX", 0, 74_000))

	def test_partial_refund_correction_returns_the_card_currency(self):
		folio, row = self.paid()
		self.correct(folio, row, "fx-card-4", action_type="partial_refund", refund_amount=18_500)
		self.assert_card_usd(self.last(folio), -5, -18_500)
