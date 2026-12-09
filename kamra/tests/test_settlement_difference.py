"""Settlement differences are computed from posted amounts under property policy."""
from unittest.mock import patch

import frappe

from kamra import api, folio, ledger, settings
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	stocked_room_type,
)


class SettlementDifferenceTest(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		stay = make_reservation(PROP_A, stocked_room_type(PROP_A), d(-1), TODAY, status="Checked Out")
		self.bill = folio.open_folio(stay)
		self.stay = stay.name
		ledger.ensure_default_transaction_codes()
		for code in ("9400", "9410"):
			frappe.db.set_value("Transaction Code", code, "gl_code", "SET-" + code)

	def post(self, charge=1000, paid=999, fx=False):
		doc = frappe.get_doc("Folio", self.bill)
		doc.append("charges", dict(posting_date=d(-1), stay_date=d(-1), charge_type="Room",
			description="Room 107", amount=charge, rate=charge, qty=1,
			contract_currency="USD" if fx else None, contract_fx_rate=4198.45 if fx else None))
		doc.append("payments", dict(posting_date=TODAY, mode="Card", payment_kind="Advance",
			amount=paid, currency="USD" if fx else "UGX", fx_amount=99 if fx else paid,
			exchange_rate=4199 if fx else 1))
		folio._recalculate(doc)
		doc.save()

	def policy(self, amount=5, pct=1):
		settings.write_kv(PROP_A, "settlement_difference_amount", amount)
		settings.write_kv(PROP_A, "settlement_difference_pct", pct)

	def preview(self):
		return api.settlement_difference_preview(self.bill)

	def clear(self, key="desk-1", modified=None):
		return api.clear_settlement_difference(self.bill, key, modified)

	def assert_posted(self, kind, code, amount):
		view = self.preview()
		self.assertTrue(view["clearable"])
		self.assertEqual((view["kind"], view["transaction_code"]), (kind, code))
		result = self.clear(modified=view["modified"])
		self.assertEqual(result["balance"], 0)
		line = frappe.get_doc("Folio Charge", result["line"])
		self.assertEqual((line.amount, str(line.posting_date), line.auto_posted), (amount, str(TODAY), 1))
		entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": line.name},
			["debit", "credit", "transaction_code"], as_dict=True)
		self.assertEqual((entry.debit - entry.credit, entry.transaction_code), (amount, code))
		return result

	def test_room_107(self):
		self.post(415647, 415701, fx=True)
		settings.write_kv(PROP_A, "fx_difference_pct", 1)
		settings.write_kv(PROP_A, "fx_difference_amount", 54)
		view = self.preview()
		self.assertEqual((view["foreign_charges"], view["foreign_payments"]), (99, 99))
		self.assert_posted("fx", "9400", 54)

	def test_underpayment(self):
		self.post()
		self.policy()
		self.assert_posted("payment", "9410", -1)

	def test_overpayment(self):
		self.post(paid=1001)
		self.policy()
		self.assert_posted("payment", "9410", 1)

	def test_credit_reserved_for_refund_cannot_clear(self):
		self.post(paid=1001)
		self.policy()
		with (patch("kamra.refunds.native_ready", return_value=True),
				patch("kamra.refunds.active_holds", return_value={"receipt": 1}) as holds):
			self.assertFalse(self.preview()["clearable"])
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				self.clear()
			holds.assert_called_with(self.bill, "UGX", lock=True)

	def test_lower_limit(self):
		self.post(paid=990)
		for amount, pct in [(5, 10), (100, 0.1), (100, 0), (0, 10)]:
			self.policy(amount, pct)
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				self.clear()

	def test_zero_defaults(self):
		self.post()
		self.assertFalse(self.preview()["clearable"])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			self.clear()

	def test_stale(self):
		self.post()
		self.policy()
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-002"):
			self.clear(modified="earlier")

	def test_replay(self):
		self.post()
		self.policy()
		version = self.preview()["modified"]
		line = self.clear(modified=version)["line"]
		self.assertEqual(self.clear(modified=version)["line"], line)
		self.assertEqual(frappe.db.count("Folio Charge", {"parent": self.bill, "transaction_code": "9410"}), 1)

	def test_replacement(self):
		self.post()
		self.policy()
		first = self.clear()["line"]
		api.add_folio_payment(self.bill, "Cash", 3)
		next_line = self.clear("desk-2")
		self.assertEqual(next_line["balance"], 0)
		self.assertEqual(frappe.db.get_value("Folio Charge", next_line["line"], "amount"), 2)
		self.assertTrue(frappe.db.exists("Folio Charge", {"parent": self.bill, "reversal_of": first}))

	def test_manual_posting_refused(self):
		for charge_type in ("Exchange Difference", "Payment Difference"):
			with self.assertRaisesRegex(frappe.ValidationError, "settlement"):
				api.add_folio_charge(self.bill, charge_type, "Manual posting", 54)

	def test_fx_tolerance_never_falls_back_to_payment_policy(self):
		self.post(415647, 415701, fx=True)
		self.policy(1000, 5)
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertFalse(view["clearable"])

	def test_mixed_charge_currency_cannot_use_home_tolerance(self):
		self.post(415647, 415701, fx=True)
		api.add_folio_charge(self.bill, "Misc", "Local service", 1)
		self.policy(1000, 5)
		self.assertEqual(self.preview()["kind"], "fx")
		self.assertFalse(self.preview()["clearable"])

	def test_closed_folio(self):
		self.post()
		self.policy()
		frappe.db.set_value("Folio", self.bill, "status", "Closed")
		self.assertEqual(self.preview()["kind"], "none")
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			self.clear()

	def test_partial_foreign_tender(self):
		self.post(415647, 415600, fx=True)
		doc = frappe.get_doc("Folio", self.bill)
		doc.payments[0].fx_amount = 98.99
		doc.save()
		self.policy(100, 1)
		view = self.preview()
		self.assertEqual((view["kind"], view["transaction_code"], view["foreign_payments"]), ("fx", "9400", 98.99))
		self.assertFalse(view["clearable"])
		settings.write_kv(PROP_A, "fx_difference_pct", 1)
		settings.write_kv(PROP_A, "fx_difference_amount", 50)
		self.assert_posted("fx", "9400", -47)

	def test_fx_requires_both_caps(self):
		self.post(415647, 415701, fx=True)
		for amount, pct in [(0, 1), (100, 0), (53, 1), (100, 0.001)]:
			settings.write_kv(PROP_A, "fx_difference_amount", amount)
			settings.write_kv(PROP_A, "fx_difference_pct", pct)
			self.assertFalse(self.preview()["clearable"])
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				self.clear()

	def test_unavailable_code(self):
		self.post()
		self.policy()
		for config in ({"disabled": 1}, {"disabled": 0, "gl_code": " "}):
			frappe.db.set_value("Transaction Code", "9410", config)
			self.assertFalse(self.preview()["clearable"])
			with self.assertRaises(frappe.ValidationError):
				self.clear()

	def test_retired_key_cannot_post_again(self):
		self.test_replacement()
		api.add_folio_payment(self.bill, "Cash", 1)
		count = frappe.db.count("Folio Charge", {"parent": self.bill})
		try:
			self.clear("desk-1")
		except frappe.ValidationError:
			pass
		self.assertEqual(frappe.db.count("Folio Charge", {"parent": self.bill}), count)
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), -1)

	def test_cashier_confirmation(self):
		self.post()
		self.policy()
		with patch("kamra.authz.require_cashier_pin", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				self.clear()
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), 1)

	def test_non_finite_tolerances(self):
		for key in ("settlement_difference_amount", "settlement_difference_pct", "fx_difference_pct", "fx_difference_amount"):
			for value in ("NaN", "Infinity", "-Infinity"):
				with self.assertRaises(frappe.ValidationError):
					settings._validate(settings.SETTINGS[key][1], value)

	def test_corrupt_stored_tolerance_fails_closed(self):
		self.post()
		self.policy()
		settings.write_kv(PROP_A, "settlement_difference_amount", "NaN")
		self.assertFalse(self.preview()["clearable"])

	def test_checkout_shows_each_window(self):
		self.policy()
		self.post()
		first = self.bill
		self.bill = folio.open_window(reservation=self.stay)
		self.post(paid=1001)
		frappe.db.set_value("Reservation", self.stay, "status", "Checked In")
		with patch("kamra.folio.post_remaining_nights"):
			views = api.checkout_context(self.stay)["settlements"]
		self.assertEqual({v["folio"] for v in views if v["clearable"]}, {first, self.bill})

	def test_clearing_stays_on_original_window(self):
		self.post(paid=1004)
		self.policy()
		line = self.clear()["line"]
		other = folio.open_window(reservation=self.stay)
		with self.assertRaisesRegex(frappe.ValidationError, "settlement difference"):
			folio.transfer_charge(self.bill, line, other)
		with self.assertRaisesRegex(frappe.ValidationError, "settlement difference"):
			folio.split_charge(self.bill, line, other, amount=2)
		self.assertEqual(self.clear()["line"], line)
		self.assertEqual(frappe.db.get_value("Folio Charge", line, "parent"), self.bill)

	def test_key_used_on_another_window_cannot_clear_again(self):
		self.post()
		self.policy()
		self.clear()
		self.bill = folio.open_window(reservation=self.stay)
		self.post()
		self.assertTrue(self.preview()["clearable"])
		with self.assertRaisesRegex(frappe.ValidationError, "another folio"):
			self.clear()
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), 1)
		self.assertEqual(self.clear("window-two")["balance"], 0)

	def test_beverage_default_cannot_post_to_clearing(self):
		settings.write_kv(PROP_A, "beverage_transaction_code", "9410")
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			api.add_folio_charge(self.bill, "Food & Beverage", "Beverage", 10, is_alcohol=1)
		self.assertFalse(frappe.db.exists("Folio Charge", {"parent": self.bill}))

	def test_read_only_beverage_resolution_rejects_reserved_code(self):
		settings.write_kv(PROP_A, "beverage_transaction_code", "9400")
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			ledger.resolve_transaction_code("Food & Beverage", property=PROP_A, is_alcohol=1, seed_defaults=False)

	def test_new_ordinary_charge_cannot_stamp_a_reserved_outlet_code(self):
		doc = frappe.get_doc("Folio", self.bill)
		doc.append("charges", dict(posting_date=TODAY, charge_type="Food & Beverage", description="Outlet sale",
			amount=10, rate=10, qty=1, auto_posted=1, transaction_code="9410"))
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			doc.save()

	def test_void_historical_beverage_on_reserved_code(self):
		doc = frappe.get_doc("Folio", self.bill)
		sale = doc.append("charges", dict(posting_date=TODAY, charge_type="Food & Beverage", description="Bar sale",
			amount=100, rate=100, qty=1, gst_rate=10, is_alcohol=1, auto_posted=1))
		folio._recalculate(doc)
		doc.save()
		# This property previously used 9410 for beverages, with a different GL mapping.
		frappe.db.set_value("Folio Charge", sale.name, {"transaction_code": "9410", "gl_code": "BAR-GL"})
		sale.reload()
		ledger.record_charge_ledger(doc, sale.as_dict())

		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			api.add_folio_charge(self.bill, "Food & Beverage", "New sale", 100, transaction_code="9410")

		draft = frappe.get_doc("Folio", self.bill)
		draft.append("charges", dict(posting_date=TODAY, charge_type=sale.charge_type, description="Partial credit",
			transaction_code="9410", amount=-1, qty=1, rate=-1, reversal_of=sale.name))
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			draft.save()

		result = folio.void_charge(self.bill, sale.name, "Duplicate beverage sale")
		self.assertEqual(result["balance"], 0)
		void = frappe.get_doc("Folio Charge", result["reversal"])
		self.assertEqual((void.reversal_of, void.transaction_code, void.gl_code), (sale.name, "9410", "BAR-GL"))
		self.assertEqual((void.amount, void.gst_amount, void.total), (-100, -10, -110))
		original = ledger._original_charge_entry(self.bill, sale.name)
		entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": void.name},
			["credit", "reversal_of", "transaction_code"], as_dict=True)
		self.assertEqual((entry.credit, entry.reversal_of, entry.transaction_code), (original.debit, original.name, "9410"))
		with self.assertRaises(frappe.ValidationError):
			folio.void_charge(self.bill, sale.name, "Duplicate void")
