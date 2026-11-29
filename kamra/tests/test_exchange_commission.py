import frappe

from kamra import cashier, ledger
from kamra.tests.audit_fixtures import AuditTestCase, PROP_A, TODAY, make_property


class ExchangeCommissionTests(AuditTestCase):
	def rate(self, home="UGX", buy=3650, sell=3750, fee=2):
		self.currency = "EUR" if home == "USD" else "USD"
		make_property(PROP_A, currency=home, business_date=TODAY)
		frappe.db.delete("Exchange Rate", {"property": PROP_A})
		frappe.get_doc({
			"doctype": "Exchange Rate", "property": PROP_A, "currency": self.currency,
			"rate_date": TODAY, "buy_rate": buy, "sell_rate": sell,
			"service_tax_pct": fee, "max_exchange": 100,
		}).insert()

	def check_quote(self, direction, gross, fee, net_rate, total, amount=100):
		q = ledger.currency_calculator(PROP_A, self.currency, amount, direction)
		self.assertEqual(q["total"], total)
		self.assertEqual((q["local_amount"], q["gross_local"]), (gross, gross))
		self.assertEqual((q["service_tax"], q["commission_amount"]), (fee, fee))
		self.assertEqual(q["net_rate"], net_rate)

	def test_buy(self):
		self.rate()
		self.check_quote("Buy", 365000, 7300, 3577, 357700)

	def test_sell(self):
		self.rate()
		self.check_quote("Sell", 375000, 7500, 3825, 382500)

	def test_zero_commission(self):
		self.rate(fee=0)
		self.check_quote("Buy", 365000, 0, 3650, 365000)
		self.check_quote("Sell", 375000, 0, 3750, 375000)

	def test_ugx_half_shilling_fee(self):
		self.rate(buy=3625, fee=2)
		self.check_quote("Buy", 3625, 73, 3552.5, 3552, amount=1)

	def test_usd_half_cent_fee(self):
		self.rate("USD", sell=2.25, fee=2)
		self.check_quote("Sell", 2.25, 0.05, 2.295, 2.30, amount=1)

	def test_kwd_half_fils_fee(self):
		self.rate("KWD", buy=2.225, fee=2)
		self.check_quote("Buy", 2.225, 0.045, 2.1805, 2.180, amount=1)

	def test_posted_net_and_cashier_sign(self):
		self.rate()
		session = cashier.open_session(PROP_A, 400000)["name"]
		for direction, gross, fee, signed in (
			("Buy", 365000, 7300, -357700), ("Sell", 375000, 7500, 382500)
		):
			q = ledger.post_exchange(PROP_A, self.currency, 100, direction)
			cash = frappe.db.get_value("Cashier Transaction", {"reference": q["transaction"]},
			                           ["session", "amount"])
			self.assertEqual(tuple(cash), (session, signed))
			txn = frappe.get_doc("Exchange Transaction", q["transaction"])
			self.assertEqual((txn.local_amount, txn.service_tax, txn.net_local),
			                 (gross, fee, abs(signed)))
			self.assertEqual(q["total"], txn.net_local)

	def test_limit_prevents_posting(self):
		self.rate()
		cashier.open_session(PROP_A, 400000)
		for direction in ("Buy", "Sell"):
			with self.assertRaisesRegex(frappe.ValidationError, "FX limit"):
				ledger.post_exchange(PROP_A, self.currency, 100.01, direction)
		self.assertFalse(frappe.db.exists("Exchange Transaction", {"property": PROP_A}))
		self.assertFalse(frappe.db.exists("Cashier Transaction", {"property": PROP_A, "kind": "Exchange"}))
