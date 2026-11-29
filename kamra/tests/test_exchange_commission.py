import frappe

from kamra import cashier, ledger
from kamra.tests.audit_fixtures import PROP_A, TODAY, AuditTestCase, make_property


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

	def test_invalid_fx_amounts(self):
		self.rate()
		cashier.open_session(PROP_A, 400000)
		for amount in (-101, 0, float("nan"), float("inf"), float("-inf")):
			for method in (ledger.currency_calculator, ledger.post_exchange):
				with self.assertRaisesRegex(frappe.ValidationError, "FX amount"):
					method(PROP_A, self.currency, amount)
		self.assertFalse(frappe.db.exists("Exchange Transaction", {"property": PROP_A}))

	def test_fx_amount_matches_foreign_minor_unit(self):
		self.rate("KWD", sell=2)
		cashier.open_session(PROP_A, 10)
		for method in (ledger.currency_calculator, ledger.post_exchange):
			with self.assertRaisesRegex(frappe.ValidationError, "decimal places"):
				method(PROP_A, "USD", 0.001, "Sell")
		self.assertEqual(ledger.post_exchange(PROP_A, "USD", 0.01, "Sell")["total"], 0.020)

	def test_reject_invalid_commission_on_save(self):
		self.rate()
		for pct in (-2, 100, 101, float("nan"), float("inf"), float("-inf")):
			with self.assertRaisesRegex(frappe.ValidationError, "Commission"):
				ledger.upsert_exchange_rate(PROP_A, self.currency, 1, 2, service_tax_pct=pct)
		doc = frappe.get_doc("Exchange Rate", {"property": PROP_A})
		doc.service_tax_pct = 100
		with self.assertRaisesRegex(frappe.ValidationError, "Commission"):
			doc.save()

	def test_reject_bad_commission_in_legacy_row(self):
		self.rate()
		cashier.open_session(PROP_A, 400000)
		for pct in (-2, 100, 101):
			frappe.db.set_value("Exchange Rate", {"property": PROP_A}, "service_tax_pct", pct)
			for method in (ledger.currency_calculator, ledger.post_exchange):
				with self.assertRaisesRegex(frappe.ValidationError, "Commission"):
					method(PROP_A, self.currency, 1)

	def test_exchange_requires_open_till_even_for_administrator(self):
		self.rate()
		with self.assertRaisesRegex(frappe.ValidationError, "NO_OPEN_SESSION"):
			ledger.post_exchange(PROP_A, self.currency, 1)
		self.assertFalse(frappe.db.exists("Exchange Transaction", {"property": PROP_A}))

	def test_rate_update_preserves_omitted_controls(self):
		self.rate()
		for kwargs in ({}, {"service_tax_pct": None, "max_exchange": None}):
			row = ledger.upsert_exchange_rate(PROP_A, self.currency, 3660, 3760, **kwargs)
			self.assertEqual((row.service_tax_pct, row.max_exchange), (2, 100))
		row = ledger.upsert_exchange_rate(PROP_A, self.currency, 3660, 3760, 0, 0)
		self.assertEqual((row.service_tax_pct, row.max_exchange), (0, 0))

	def test_history_retains_quoted_net_rate(self):
		self.rate("KWD", buy=2.225)
		cashier.open_session(PROP_A, 10)
		q = ledger.post_exchange(PROP_A, self.currency, 1)
		ledger.upsert_exchange_rate(PROP_A, self.currency, 5, 6)
		row, = ledger.exchange_history(PROP_A)["transactions"]
		self.assertEqual((row.net_rate, row.net_local), (2.1805, 2.180))
		self.assertEqual(frappe.get_doc("Exchange Transaction", q["transaction"]).net_rate, row.net_rate)

	def test_exchange_print_uses_home_precision(self):
		self.rate("KWD", buy=2.225)
		cashier.open_session(PROP_A, 10)
		q = ledger.post_exchange(PROP_A, self.currency, 1)
		html = frappe.get_print("Exchange Transaction", q["transaction"], print_format="Standard")
		for amount in ("2.225", "0.045", "2.180"):
			self.assertIn(amount, html)

	def test_journal_records_both_currencies_and_drawer_counts_each_once(self):
		self.rate()
		session = cashier.open_session(PROP_A, 400000)["name"]
		for direction, cash, notes in (("Buy", -357700, 100), ("Sell", 382500, -100)):
			q = ledger.post_exchange(PROP_A, self.currency, 100, direction)
			rows = frappe.get_all("Cashier Transaction", filters={"session": session, "reference": q["transaction"]},
			                      fields=["amount", "currency", "fx_amount"], as_list=True)
			self.assertEqual([tuple(r) for r in rows], [(cash, "USD", notes)])
			if direction == "Buy":
				# A journal export alone must be sufficient to reconstruct this drawer.
				frappe.db.set_value("Exchange Transaction", q["transaction"], "fx_amount", 0)
				self.assertEqual(cashier.session_report(session)["foreign_drawers"][0]["expected_fx"], 100)
		closed = cashier.close_session(session, counted_cash=424800, foreign_counts={"USD": 0})
		self.assertEqual(closed["variance"], 0)
		drawer, = closed["foreign_drawers"]
		self.assertEqual((drawer["receipts_fx"], drawer["refunds_fx"], drawer["txns"], drawer["variance_fx"]),
		                 (100, 100, 2, 0))

	def test_mixed_journal_and_legacy_receipts(self):
		self.rate()
		session = cashier.open_session(PROP_A, 400000)["name"]
		old = ledger.post_exchange(PROP_A, self.currency, 100)
		frappe.db.set_value("Cashier Transaction", {"reference": old["transaction"]},
		                    {"currency": "UGX", "fx_amount": 0})
		ledger.post_exchange(PROP_A, self.currency, 50, "Sell")
		drawer, = cashier.session_report(session)["foreign_drawers"]
		self.assertEqual((drawer["expected_fx"], drawer["txns"]), (50, 2))

	def test_legacy_reprint_uses_booked_local_amount(self):
		self.rate()
		cashier.open_session(PROP_A, 400000)
		q = ledger.post_exchange(PROP_A, self.currency, 100)
		frappe.db.set_value("Exchange Transaction", q["transaction"], {"net_rate": 0, "net_local": 0})
		row, = ledger.exchange_history(PROP_A)["transactions"]
		self.assertEqual(row.net_local, 357700)
		html = frappe.get_print("Exchange Transaction", q["transaction"], print_format="Standard")
		self.assertIn("UGX 357,700", html)

	def test_quote_rejects_unpostable_fx_or_local_amount(self):
		self.rate()
		for amount in ("1e25", "1000000000000", "999999999999"):
			with self.assertRaisesRegex(frappe.ValidationError, "supported range"):
				ledger.currency_calculator(PROP_A, self.currency, amount)

	def test_buy_only_rate_update_preserves_concurrent_edits(self):
		self.rate()
		ledger.upsert_exchange_rate(PROP_A, self.currency, 3650, 3770, 4, 550)
		row = ledger.upsert_exchange_rate(PROP_A, self.currency, buy_rate=3660)
		self.assertEqual((row.buy_rate, row.sell_rate, row.service_tax_pct, row.max_exchange), (3660, 3770, 4, 550))

	def test_rate_limit_fits_storage_before_saving(self):
		self.rate()
		for maximum in (1e25, 1e12):
			with self.assertRaisesRegex(frappe.ValidationError, "Transaction limit"):
				ledger.upsert_exchange_rate(PROP_A, self.currency, max_exchange=maximum)
		self.assertEqual(frappe.db.get_value("Exchange Rate", {"property": PROP_A}, "max_exchange"), 100)
		row = ledger.upsert_exchange_rate(PROP_A, self.currency, max_exchange=999_999_999_999)
		self.assertEqual(row.max_exchange, 999_999_999_999)
