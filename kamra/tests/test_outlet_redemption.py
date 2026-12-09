"""Transactional outlet redemption contract on a checked-in stay."""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_days

from kamra import packages
from kamra.ledger import ensure_default_transaction_codes
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	charges,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestOutletRedemption(AuditTestCase):
	properties = ("UT Outlet Redemption",)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		prop = make_property(self.properties[0], business_date=TODAY)
		rt = make_room_type(prop, "DLX")
		room = make_room(prop, rt, "101")
		ensure_default_transaction_codes()
		self.res = make_reservation(prop, rt, TODAY, add_days(TODAY, 2), status="Checked In", room=room)
		self.row = frappe.get_doc({
			"doctype": "Reservation Package Allowance", "reservation": self.res.name,
			"property": prop, "element_name": "Lunch", "business_date": TODAY,
			"transaction_code": "1400", "allocated_amount": 10, "status": "Open",
		}).insert(ignore_permissions=True)
		self.ref = f"sale/{self.res.name}"

	def lines(self, amount):
		return [{"row": self.row.name, "amount": amount}]

	def apply(self, amount=10):
		return packages.apply_outlet_redemption(self.res.name, json.dumps(self.lines(amount)), self.ref, TODAY, "Cafe")

	def reverse(self, amount=None):
		return packages.reverse_outlet_redemption(self.ref, self.lines(amount) if amount is not None else None)

	def entries(self):
		return frappe.get_all("Folio Ledger Entry", filters={"source_name": self.row.name, "ledger": "Package"},
			fields=["transaction_code", "debit", "credit"], as_list=True)

	def test_apply_writes_package_ledger_debit(self):
		self.apply(9.995)
		self.row.reload()
		self.assertEqual((self.row.consumed_amount, self.row.remaining_amount, self.row.status), (10, 0, "Consumed"))
		self.assertIn(("1400", 10, 0), self.entries())

	def test_apply_idempotent_per_source_ref(self):
		first = self.apply()
		entries = self.entries()
		self.assertEqual(first, self.apply())
		self.assertEqual(entries, self.entries())

	def test_conflicting_replay(self):
		self.apply(5)
		with self.assertRaisesRegex(frappe.ValidationError, "(?i)conflict"):
			self.apply(6)
		self.assertEqual(self.row.reload().consumed_amount, 5)

	def test_reverse_open_row_credits_back(self):
		self.apply()
		first = self.reverse()
		self.row.reload()
		self.assertEqual((self.row.consumed_amount, self.row.remaining_amount, self.row.status), (0, 10, "Open"))
		entries = self.entries()
		self.assertEqual(entries.count(("1400", 0, 10)), 2)  # opening balance and refund
		self.assertEqual(first, self.reverse())
		self.assertEqual(entries, self.entries())

	def test_reverse_settled_row_moves_to_breakage(self):
		self.apply(7)
		packages.settle_package_breakage(self.res.name, TODAY)
		self.reverse(4)
		self.row.reload()
		self.assertEqual((self.row.status, self.row.breakage_amount, self.row.remaining_amount), ("Settled", 7, 0))
		self.assertIn(("1410", 4, 0), self.entries())
		self.assertIn(("1400", 0, 4), self.entries())

	def test_partial_returns_are_capped_and_replayable(self):
		self.apply(7)
		self.assertEqual(self.reverse(2), self.reverse(2))
		self.assertEqual(self.row.reload().consumed_amount, 5)
		self.reverse(8)
		self.assertEqual(self.row.reload().remaining_amount, 10)
		entries = self.entries()
		self.reverse()
		self.assertEqual(self.entries(), entries)

	def test_requires_pos_integrator_and_outlet_lane(self):
		for fn in (packages.apply_outlet_redemption, packages.reverse_outlet_redemption):
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fn], ["POST"])
			self.assertTrue({"POS Integrator", "Hotel Admin", "Kamra Agent", "Front Desk"} <= fn._kamra_roles)
		with patch("frappe.get_roles", return_value=["Housekeeping"]):
			with self.assertRaises(frappe.PermissionError):
				self.apply()
			with self.assertRaises(frappe.PermissionError):
				self.reverse()

	def test_no_overage_posting(self):
		before = charges(self.res.name)
		with self.assertRaises(frappe.ValidationError):
			self.apply(11)
		self.assertEqual(before, charges(self.res.name))
		self.assertEqual(self.row.reload().consumed_amount, 0)
		self.assertFalse(self.entries())

	def test_reversing_an_expired_consumed_row_preserves_the_closed_window(self):
		self.apply()
		frappe.db.set_value("Property", self.res.property, "business_date", add_days(TODAY, 2))
		self.reverse(3)
		self.row.reload()
		self.assertEqual((self.row.status, self.row.remaining_amount, self.row.breakage_amount), ("Settled", 0, 3))
		self.assertIn(("1410", 3, 0), self.entries())

	def test_restricted_property_cannot_apply_or_reverse(self):
		self.apply(1)
		with patch("kamra.authz.restricted_properties", return_value={"Another Property"}):
			with self.assertRaises(frappe.PermissionError):
				self.apply(1)
			with self.assertRaises(frappe.PermissionError):
				self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 1)
