"""Settlement differences are computed from posted amounts under property policy."""
import frappe

from kamra import api, folio, settings
from kamra.tests.audit_fixtures import (
	PROP_A, TODAY, AuditTestCase, d, make_property, make_reservation, stocked_room_type,
)


class SettlementDifferenceTest(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		stay = make_reservation(PROP_A, stocked_room_type(PROP_A), d(-1), TODAY, status="Checked Out")
		self.bill = folio.open_folio(stay)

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

	def test_mixed_charge_currency_is_payment_difference(self):
		self.post(415647, 415701, fx=True)
		api.add_folio_charge(self.bill, "Misc", "Local service", 1)
		self.assertEqual(self.preview()["kind"], "payment")

	def test_closed_folio(self):
		self.post()
		self.policy()
		frappe.db.set_value("Folio", self.bill, "status", "Closed")
		self.assertEqual(self.preview()["kind"], "none")
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			self.clear()
