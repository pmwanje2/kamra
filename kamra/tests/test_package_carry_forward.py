"""Exercise package allowance expiry and consumption against a siteless SQL fixture."""

import importlib.util
import sqlite3
import sys
import unittest
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch


class Row(dict):
	__getattr__ = dict.__getitem__


class TestPackageCarryForward(unittest.TestCase):
	def setUp(self):
		self.res = Row(name="RES", status="Checked In", property="Hotel", meal_plan="Breakfast", check_out_date="2026-03-03")
		self.conn = sqlite3.connect(":memory:")
		self.addCleanup(self.conn.close)
		self.conn.execute("CREATE TABLE tabReservation (name TEXT)")
		self.conn.execute("""
			CREATE TABLE `tabReservation Package Allowance` (
				name TEXT, business_date TEXT, valid_until TEXT, consumption_date TEXT, consumption_day TEXT DEFAULT 'Same Day', allocated_amount REAL, consumed_amount REAL,
				status TEXT, breakage_amount REAL DEFAULT 0, settled_on TEXT, creation INTEGER,
				reservation TEXT DEFAULT 'RES', property TEXT DEFAULT 'Hotel', element_name TEXT,
				element_type TEXT DEFAULT 'Meal', transaction_code TEXT, charge_type TEXT,
				overage_amount REAL DEFAULT 0, consumed_refs TEXT
			)
		""")
		self.db = Mock(sql=self.sql, set_value=self.set_value)
		self.db.has_column.return_value = True
		self.db.get_value.return_value = "Carry Forward Within Stay"

		def decorator(*args, **kwargs):
			return lambda fn: fn

		modules = {
			"frappe": SimpleNamespace(db=self.db, whitelist=decorator, _=str),
			"frappe.utils": Mock(getdate=lambda value: date.fromisoformat(str(value))),
			"kamra.authz": Mock(assert_property_access=None, require_roles=decorator),
			"kamra.ledger": Mock(
				code_for_charge_type=None,
				home_currency=None,
				save_folio=None,
				minor_unit=lambda prop: Decimal("0.01"),
			),
			"kamra.pricing": Mock(),
			"kamra.business_date": Mock(),
			"kamra.folio": Mock(),
		}
		deps = patch.dict(sys.modules, modules)
		deps.start()
		self.addCleanup(deps.stop)
		spec = importlib.util.find_spec("kamra.packages")
		self.packages = importlib.util.module_from_spec(spec)
		spec.loader.exec_module(self.packages)
		self.packages._get_reservation_checked = lambda name, **kwargs: self.res
		self.add_row("B", "2026-03-01")

	def add_row(self, name, day):
		self.conn.execute(
			"""
			INSERT INTO `tabReservation Package Allowance`
			(name, business_date, allocated_amount, consumed_amount, status, creation)
			VALUES (?, ?, 10, 2, 'Open', (SELECT COUNT(*) FROM `tabReservation Package Allowance`))
		""",
			(name, day),
		)

	def sql(self, query, params, as_dict=False):
		query = query.replace("FOR UPDATE", "")
		if isinstance(params, str):
			query, params = query.replace("%s", "?"), (params,)
		else:
			for key in params:
				query = query.replace(f"%({key})s", f":{key}")
		cursor = self.conn.execute(query, params)
		return [Row(zip((col[0] for col in cursor.description), row, strict=True)) for row in cursor]

	def set_value(self, doctype, name, updates, update_modified=True):
		fields = ", ".join(f"{key} = ?" for key in updates)
		self.conn.execute(f"UPDATE `tab{doctype}` SET {fields} WHERE name = ?", (*updates.values(), name))

	def expire(self, day):
		return self.packages.expire_daily_allowances(self.res, day)

	def state(self):
		return self.conn.execute(
			"SELECT status, breakage_amount FROM `tabReservation Package Allowance` WHERE name='B'"
		).fetchone()

	def test_daily_defaults(self):
		for column, policy in [(True, "Forfeit Daily"), (True, ""), (True, None), (False, None)]:
			with self.subTest(column=column, policy=policy):
				self.db.has_column.return_value = column
				self.db.get_value.reset_mock()
				self.db.get_value.return_value = policy
				self.set_value("Reservation Package Allowance", "B", {"status": "Open", "breakage_amount": 0})
				self.assertEqual(self.expire("2026-03-02"), {"count": 1, "breakage_amount": 8.0})
				self.assertEqual(self.state(), ("Settled", 8))
				if not column:
					self.db.get_value.assert_not_called()

	def test_mid_stay(self):
		self.assertEqual(self.expire("2026-03-02"), {"count": 0, "breakage_amount": 0.0})
		self.assertEqual(self.state(), ("Open", 0))
		self.db.get_value.assert_called_once_with("Meal Plan", "Breakfast", "custom_carry_forward_policy")

	def test_departure(self):
		self.add_row("D", "2026-03-03")
		self.assertEqual(self.expire("2026-03-03"), {"count": 2, "breakage_amount": 16.0})
		self.assertEqual(self.state(), ("Settled", 8))
		self.assertEqual(self.expire("2026-03-04"), {"count": 0, "breakage_amount": 0.0})

	def consume(self, amount=12):
		self.add_row("A", "2026-03-01")
		self.add_row("C", "2026-03-02")
		result = self.packages.consume_package_allowance(
			"RES", amount=amount, business_date="2026-03-02", element_type="Meal"
		)
		self.assertEqual(result["remaining_allowance"], 12 if amount == 12 else 0)
		return [(row["name"], row["absorbed"]) for row in result["allowance_rows"]]

	def test_equal_expiry_and_service_date_use_creation_order(self):
		self.assertEqual(self.consume(), [("B", 8), ("A", 4)])

	def test_daily_only_matches_consumption_date(self):
		self.res.pop("meal_plan")
		self.assertEqual(self.consume(amount=8), [("C", 8)])
		self.db.get_value.assert_not_called()

	def test_explicit_expiry_precedes_checkout_fallback(self):
		self.set_value("Reservation Package Allowance", "B", {"valid_until": "2026-03-02"})
		self.assertEqual(self.consume(), [("B", 8), ("A", 4)])
