"""Property-currency receipts by posting date, including outlet-only days."""

from unittest.mock import patch

import frappe

from kamra.collection_basis import collections
from kamra.tests.audit_fixtures import PROP_A, PROP_B, TODAY, AuditTestCase, d, make_property


def tender(mode, amount, txns=1, **fields):
	return {"mode": mode, "amount": amount, "txns": txns, **fields}


class TestCollectionBasis(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.enterContext(patch("kamra.erp_books.erp_pos_url", return_value="https://pos.invalid"))
		self.folios = {}
		for prop, currency in ((PROP_A, "UGX"), (PROP_B, "USD")):
			make_property(prop, currency=currency)
			folio = frappe.get_doc(
				{"doctype": "Folio", "name": frappe.generate_hash(length=12), "property": prop}
			)
			folio.db_insert()
			self.folios[prop] = folio.name

	def receipt(self, mode, amount, prop=PROP_A, day=TODAY, **fields):
		frappe.get_doc(
			{
				"doctype": "Folio Payment",
				"parenttype": "Folio",
				"parentfield": "payments",
				"parent": self.folios[prop],
				"posting_date": day,
				"mode": mode,
				"amount": amount,
				**fields,
			}
		).db_insert()

	def test_outlet_only_day(self):
		data = collections(PROP_A, TODAY, TODAY, [tender("Cash", 30000)])
		self.assertEqual((data["front_desk"], data["outlets"], data["total"]), (0, 30000, 30000))
		self.assertEqual(
			data["modes"],
			[{"mode": "Cash", "class": "cash", "front_desk": 0, "outlets": 30000, "total": 30000, "txns": 1}],
		)

	def test_opening_receipts(self):
		self.receipt("Prior-system advance", 6677666, reference="opening-deposit:RES-1")
		data = collections(PROP_A, TODAY, TODAY, [])
		self.assertEqual((data["front_desk"], data["total"], data["opening_receipts"]), (0, 0, 6677666))
		self.receipt("Cash", 3, reference="opening-deposit:RES-2")
		self.receipt("Prior-system advance", 7)
		data = collections(PROP_A, TODAY, TODAY, [])
		self.assertEqual((data["total"], data["opening_receipts"]), (0, 6677676))

	def test_outlet_summary(self):
		summary = {
			"payments_by_mode": [
				tender("Cash", 677750, 18),
				tender("Room Charge", 60000),
				tender("Direct Bill", 256000),
			],
			"outlets": [
				{
					"direct_payments": 677750,
					"to_rooms": 60000,
					"direct_bill": 256000,
					"package_allowance_applied": 38000,
				}
			],
		}
		with patch("kamra.outlet_checks.outlet_revenue_summary", return_value=summary) as hook:
			data = collections(PROP_A, TODAY, TODAY)
		hook.assert_called_once_with(PROP_A, TODAY, TODAY)
		self.assertEqual((data["outlets"], data["total"]), (677750, 677750))
		self.assertEqual(
			{r["mode"]: r["amount"] for r in data["transfers"]},
			{"Room Charge": 60000, "Direct Bill": 256000, "Package Allowance": 38000},
		)

	def test_transfer_markers(self):
		for fields in (
			{"reference": "city-ledger:AR"},
			{"reference": "city-ledger-back:AR"},
			{"transferred_from": self.folios[PROP_B]},
			{"transferred_to": self.folios[PROP_B]},
		):
			self.receipt("Cash", 10, **fields)
		self.receipt("Company Credit", 20)
		data = collections(PROP_A, TODAY, TODAY, [tender("Package Allowance", 5)])
		self.assertEqual(data["total"], 0)
		self.assertEqual(sum(r["amount"] for r in data["transfers"]), 65)

	def test_range_and_property_currency(self):
		self.receipt("Card", 9000)
		self.receipt("Cash", 600, day=d(1))
		self.receipt("Cash", 750, day=d(1), reference="opening-deposit:DEP")
		self.receipt("Foreign Cash", 18.75, prop=PROP_B, currency="EUR", fx_amount=15)
		days = {TODAY: 1200, d(1): 1500}

		def provider(prop, start, end):
			return {
				"payments_by_mode": [
					tender("Mobile Money", v)
					for day, v in days.items()
					if prop == PROP_A and start <= day <= end
				]
			}

		with patch("kamra.outlet_checks.outlet_revenue_summary", side_effect=provider):
			whole = collections(PROP_A, TODAY, d(1))
			daily = [collections(PROP_A, day, day) for day in days]
			other = collections(PROP_B, TODAY, d(1))
		for key, expected in (
			("front_desk", 9600),
			("outlets", 2700),
			("total", 12300),
			("opening_receipts", 750),
		):
			self.assertEqual(whole[key], expected)
			self.assertEqual(sum(row[key] for row in daily), expected)
		self.assertEqual(other["total"], 18.75)

	def test_unavailable_outlets(self):
		self.receipt("Bank Transfer", 50)
		for hook in ({"return_value": None}, {"side_effect": ValueError("invalid provider summary")}):
			with patch("kamra.outlet_checks.outlet_revenue_summary", **hook):
				data = collections(PROP_A, TODAY, TODAY)
			self.assertEqual(data["total"], 50)
			self.assertTrue(data["warnings"])
