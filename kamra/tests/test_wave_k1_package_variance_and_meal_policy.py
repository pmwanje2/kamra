"""Wave K1. Exercise the production queries sitelessly and the booking lifecycle on Bench."""
import ast
from collections import defaultdict
from contextlib import nullcontext
import os
import re
import sqlite3
import sys
import unittest
from decimal import ROUND_HALF_UP, Decimal
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import kamra
from kamra import net_basis

ROOT = Path(__file__).parents[1]
DAY = "2026-12-10"


class Row(dict):
	__getattr__ = dict.get


@cache
def parsed(path):
	return ast.parse(path.read_text())


def load(module, names, **context):
	"""Load selected definitions without importing the Frappe application."""
	path = ROOT / (module + ".py")
	tree = ast.Module(body=parsed(path).body, type_ignores=[])
	tree.body = [node for node in tree.body if getattr(node, "name", "") in names or (
		isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") in names)]
	exec(compile(tree, str(path), "exec"), context)
	return SimpleNamespace(**{key: context[key] for key in names if key in context})


class MariaFixture:
	"""Run the same cases against a local MariaDB test schema using temporary tables only."""
	def __init__(self, socket):
		import pymysql

		self.connection = pymysql.connect(unix_socket=socket, user="root", database="test")
		self.cursor = self.connection.cursor()

	def execute(self, query, args=None):
		self.cursor.execute(query.replace("?", "%s"), args)

	def executescript(self, script):
		for statement in script.split(";"):
			if statement.strip():
				self.execute(statement.replace("CREATE TABLE", "CREATE TEMPORARY TABLE"))

	def sql(self, query, params, as_dict):
		self.cursor.execute(query, params)
		keys = [column[0] for column in self.cursor.description]
		return [Row(zip(keys, row)) if as_dict else row for row in self.cursor.fetchall()]


class PackageAudit(unittest.TestCase):
	def test_shared_helper_and_parameterized_sql(self):
		self.assertTrue(hasattr(load("packages", ["included_package_amounts"]), "included_package_amounts"))
		for module, function in (("packages", "included_package_amounts"), ("night_audit", "check_rate_variance"),
		                         ("audit_pack_details", "room_charges")):
			tree = ast.parse((ROOT / (module + ".py")).read_text())
			body = next(node for node in tree.body if getattr(node, "name", "") == function)
			self.assertIn("included_package_amounts", ast.unparse(body))
			for call in ast.walk(body):
				if isinstance(call, ast.Call) and ast.unparse(call.func) == "frappe.db.sql":
					self.assertNotIsInstance(call.args[0], ast.JoinedStr)

	def sql(self, query, params, as_dict=False):
		if isinstance(self.db, MariaFixture):
			return self.db.sql(query, params, as_dict)
		# Translate MariaDB parameter markers and ordered result syntax to SQLite.
		query = re.sub(r"%\((\w+)\)s", r":\1", query.replace("%%", "%"))
		values = dict(params)
		for key, value in params.items():
			if isinstance(value, (list, tuple, set)):
				markers = []
				for index, item in enumerate(value):
					name = key + str(index)
					values[name] = item
					markers.append(":" + name)
				query = query.replace(":" + key, "(" + ",".join(markers) + ")")
				del values[key]
		rows = self.db.execute(query, values)
		return [Row(r) if as_dict else tuple(r) for r in rows]

	def setUp(self):
		if socket := os.environ.get("KAMRA_TEST_MARIADB_SOCKET"):
			self.db = MariaFixture(socket)
			self.addCleanup(self.db.connection.close)
		else:
			self.db = sqlite3.connect(":memory:")
			self.addCleanup(self.db.close)
			self.db.row_factory = sqlite3.Row
			self.db.create_function("GREATEST", 2, max)
			self.db.create_function("CONCAT", -1, lambda *args: "".join(args) if None not in args else None)
			self.db.create_function("IF", 3, lambda cond, a, b: a if cond else b)
			self.db.create_function("SUBSTRING_INDEX", 3, lambda s, sep, n: sep.join(
				s.split(sep)[:n] if n > 0 else s.split(sep)[n:]) if s else None)
		self.db.executescript("""
			CREATE TABLE tabFolio(name VARCHAR(100), property VARCHAR(100), reservation VARCHAR(100));
			INSERT INTO tabFolio VALUES ('company','p','r'), ('guest','p','r');
			CREATE TABLE `tabFolio Charge`(name VARCHAR(100), parent VARCHAR(100), reservation VARCHAR(100),
				posting_date VARCHAR(100), stay_date VARCHAR(100), charge_type VARCHAR(100),
				amount DECIMAL(20,6), gst_amount DECIMAL(20,6), total DECIMAL(20,6),
				idempotency_key VARCHAR(100), transaction_code VARCHAR(100), reversal_of VARCHAR(100),
				share_room VARCHAR(100), auto_posted INT, rate_category VARCHAR(100),
				corrects_row VARCHAR(100), allowance_serial VARCHAR(100), description VARCHAR(100),
				is_alcohol INT);
			CREATE TABLE `tabAllowance Request`(serial VARCHAR(100), property VARCHAR(100), folio VARCHAR(100),
				discount_group VARCHAR(100));
			CREATE TABLE `tabTransaction Code`(name VARCHAR(100), txn_type VARCHAR(100), revenue_group VARCHAR(100),
				parent_department VARCHAR(100), is_alcohol INT);
			CREATE TABLE `tabReservation Package Allowance`(idempotency_key VARCHAR(100), package_element VARCHAR(100), included_in_rate INT);
			CREATE TABLE `tabPackage Element`(name VARCHAR(100), included_in_rate INT);
			INSERT INTO `tabPackage Element` VALUES ('board',1), ('extra',0), ('other',1);
			CREATE TABLE tabReservation(name VARCHAR(100), property VARCHAR(100), room VARCHAR(100),
				guest_name VARCHAR(100), checked_in_by VARCHAR(100), source VARCHAR(100),
				company VARCHAR(100), rate_plan VARCHAR(100), rate_category VARCHAR(100),
				is_day_use INT, check_out_business_date VARCHAR(100), check_out_date VARCHAR(100),
				check_in_date VARCHAR(100));
			INSERT INTO tabReservation(name,property) VALUES ('r','p');
			CREATE TABLE `tabReservation Night Rate`(parent VARCHAR(100), stay_date VARCHAR(100), rate DECIMAL(20,6),
				base_rate DECIMAL(20,6));
			CREATE TABLE tabRoom(name VARCHAR(100), room_number VARCHAR(100));
			CREATE TABLE `tabRate Plan`(name VARCHAR(100), rate_plan_name VARCHAR(100));
			CREATE TABLE tabUser(name VARCHAR(100), full_name VARCHAR(100));
		""")
		self.places = 2
		self.mode = net_basis.STANDALONE
		self.date = DAY
		frappe = SimpleNamespace(db=SimpleNamespace(sql=self.sql, exists=lambda *_: True),
		                         get_meta=lambda _: Row(has_field=lambda field: field == "parent_department"),
		                         get_doc=lambda *_: Row(name="r"))
		context = dict(frappe=frappe, Decimal=Decimal, flt=float, cint=int)
		packages = load("packages", ["included_package_amounts"], **context)
		self.packages = packages
		self.details = load("audit_pack_details", ["room_charges", "pms_sales_by_type"], **context)
		self.audit = load("night_audit", ["check_rate_variance", "_places", "_r"], **context,
		                   _setting=lambda *_: 0,
		                   _expected_night=lambda *_: (self.booked, "locked"),
		                   _room_no=str, _check=lambda a, b, c, items, *args, **kw: items)
		ledger = load("ledger", ["_round_currency", "_money"], Decimal=Decimal, ROUND_HALF_UP=ROUND_HALF_UP)
		ledger._currency_places = lambda _: self.places
		basis = load("revenue_basis", [
			"REVENUE_KIND", "ROOM_REVENUE_TYPES", "_package_element", "PACKAGE_ELEMENT", "AS_OF_DATE", "SERVICE_DAY", "EARNED_DAY",
			"BILLED_DAY", "BILLED_IN_PERIOD", "EARNED_IN_PERIOD", "DAY_USE_STAY", "_category_postings",
			"room_revenue", "balance_sheet_credit", "allowance_bucket",
		], **context)
		report = load("audit_report", [
			"_department_tree", "_department_kind", "_FOLIO_JOINS", "_OPERATING_FILTER", "_EARNED_FILTER", "_exclude_refs",
			"_ORDER_PATTERN", "FNB_TYPES", "NOT_OTHER", "FOLIO_SKIP", "_folio",
		], basis=basis, defaultdict=defaultdict, _folio_revenue_origin=lambda: "", **context)
		# No outlet, venue, status changes or closed bills in these folios.
		report._folio_revenue_origin = report._exclude_venue_postings = lambda: ""
		modules = dict(packages=packages, ledger=ledger, folio=load("folio", ["STANDS_ON_ITS_DATE"]),
		               revenue_basis=basis, audit_report=report, room_statistics=load("room_statistics", ["POSTED_CATEGORY"]),
		               manager_period=SimpleNamespace(STATUS_AT_POSTING="'Checked In'"),
		               credit_note_basis=SimpleNamespace(closed_bill_allowances=lambda *_: []))
		for mock in (patch.dict(sys.modules, {"kamra." + k: v for k, v in modules.items()}),
		             patch.multiple(kamra, create=True, **modules),
		             patch.object(net_basis, "_si_join_capabilities", return_value=(False, False)),
		             patch.object(net_basis, "for_property", lambda _: net_basis._build_basis(self.mode, 18, self.places))):
			mock.start()
			self.addCleanup(mock.stop)

	def charge(self, key, amount, kind="Meal Plan", tax=0, reversal=None, posted=DAY):
		parent = "company" if kind == "Room" else "guest"
		self.db.execute("INSERT INTO `tabFolio Charge` (name,parent,reservation,posting_date,stay_date,charge_type, "
		                "amount,gst_amount,total,idempotency_key,reversal_of,auto_posted) VALUES (?,?,?,?,?,?,?,?,?,?,?,1)",
		                (key, parent, "", posted, self.date, kind, amount, tax, amount+tax,
		                 "pkg:r:" + key + ":" + self.date if key and not reversal else None, reversal))

	def pack(self, booked, ahead=False):
		self.booked = booked
		self.db.execute("INSERT INTO `tabReservation Night Rate` VALUES ('r',?,?,?)", (self.date, booked, booked))
		row, = self.details.room_charges("p", DAY, billed_ahead=ahead)
		self.assertNotIn("_has_pkg", row)
		self.assertNotIn("_room_amount", row)
		return row

	def parity(self, booked, diff=0):
		row = self.pack(booked)
		self.assertEqual(row.posting_variance, diff)
		items = self.audit.check_rate_variance("p", DAY)
		self.assertEqual([i["difference"] for i in items], [diff] if diff else [])
		return row

	def reconcile(self, fnb=0, other=0, difference=0):
		row = self.parity(100, difference)
		self.assertEqual((row.net, row.tax), (90, 18))
		rooms = kamra.revenue_basis.room_revenue("p", DAY, DAY, audit_origin=True)
		self.assertEqual((rooms["earned"], rooms["earned_vat"]), (90, 18))
		tree, _ = kamra.audit_report._department_tree(
			"p", DAY, DAY, (), {"room_revenue": rooms["earned"]}, [], {"total": 0, "tax": 0}, self.places)
		totals = {r["name"]: (r["net"], r["tax"]) for r in tree}
		self.assertEqual(totals["Rooms"], (90, 18))
		self.assertEqual(totals["Food & Beverage"], (fnb, fnb / 5))
		self.assertEqual(totals["Other Operated Departments"], (other, other / 5))

	def test_reduced_room_and_meal(self):
		self.charge("room", 90, "Room", 18)
		self.charge("board", 10, tax=2)
		self.reconcile(fnb=10)

	def test_unkeyed_offset_and_meal(self):
		self.charge("room", 100, "Room", 20)
		self.charge("", -10, "Rate Adjustment", -2)
		self.charge("board", 10, tax=2)
		self.reconcile(fnb=10)

	def test_package_offset_and_meal(self):
		self.charge("room", 100, "Room", 20)
		self.charge("other", -10, "Rate Adjustment", -2)
		self.charge("board", 10, tax=2)
		self.reconcile(fnb=10)

	def test_unmatched_package_offset(self):
		self.charge("room", 100, "Room", 20)
		self.charge("offset", -10, "Rate Adjustment", -2)
		self.reconcile(difference=-10)

	def test_positive_component(self):
		self.charge("room", 90, "Room", 18)
		self.charge("board", 10, "Rate Adjustment", 2)
		self.reconcile(other=10)

	def test_void_positive_component(self):
		self.charge("room", 90, "Room", 18)
		self.charge("board", 10, "Rate Adjustment", 2)
		self.charge("void", -10, "Rate Adjustment", -2, reversal="board")
		self.reconcile(difference=-10)

	def test_void_negative_offset(self):
		self.charge("room", 90, "Room", 18)
		self.charge("other", -10, "Rate Adjustment", -2)
		self.charge("void", 10, "Rate Adjustment", 2, reversal="other")
		self.reconcile(difference=-10)

	def test_later_adjustment_does_not_change_close(self):
		self.charge("room", 90, "Room", 18)
		self.charge("board", 10, tax=2)
		self.charge("", -5, "Rate Adjustment", -1, posted="2026-12-11")
		self.parity(100)

	def test_later_package_does_not_change_close(self):
		self.charge("room", 100, "Room", 20)
		self.charge("other", 7, posted="2026-12-12")
		self.parity(100)

	def test_ugx_minor_unit(self):
		self.places = 0
		self.charge("room", 100000, "Room")
		self.parity(100000.36)

	def test_ugx_rounds_the_difference_once(self):
		self.places = 0
		self.charge("room", 100000.51, "Room")
		self.parity(100000.36)

	def test_parent_department_package_food(self):
		self.charge("room", 90, "Room", 18)
		self.charge("board", 10, "Rate Adjustment", 2)
		self.db.execute("INSERT INTO `tabTransaction Code` (name,parent_department) VALUES ('b','F&B')")
		self.db.execute("UPDATE `tabFolio Charge` SET transaction_code='b', is_alcohol=0 WHERE name='board'")
		self.reconcile(fnb=10)
		f = kamra.audit_report._folio("p", DAY, DAY)
		self.assertEqual((f["food"], f["beverage"], f["other"]), (10, 0, 0))

	def test_null_alcohol_package_food(self):
		self.charge("room", 90, "Room", 18)
		self.charge("board", 10, "Food & Beverage", 2)
		self.reconcile(fnb=10)
		f = kamra.audit_report._folio("p", DAY, DAY)
		self.assertEqual((f["food"], f["beverage"], f["other"]), (10, 0, 0))

	def test_exclusive_cross_folio_add_on_and_later_void(self):
		self.charge("room", 100, "Room", 18)
		self.charge("board", 20)
		self.charge("extra", 30)
		self.charge("void", -20, reversal="board", posted="2026-12-11")
		r = self.parity(120)
		self.assertEqual((r.included_package, r.net, r.tax, r.total, r.billed_today), (20, 100, 18, 118, 118))
		self.assertEqual(self.packages.included_package_amounts("p", DAY, reservations=[]), {})

	def test_standalone_inclusive_adjustment(self):
		self.charge("room", 90, "Room", 16.2)
		self.charge("board", 10)
		self.charge("", -5, "Rate Adjustment")
		r = self.parity(100, -5)
		self.assertEqual((r.posted_rate, r.adjustment, r.posting_variance, r.variance_pct), (90, -5, -5, -5))

	def test_included_adjustment_is_package_revenue_only(self):
		self.charge("room", 90, "Room")
		self.charge("board", 10, "Rate Adjustment", 2)
		r = self.parity(100)
		self.assertEqual((r.included_package, r.posted_rate, r.adjustment), (10, 90, 0))
		self.assertEqual((r.net, r.tax, r.total, r.billed_today), (90, 0, 90, 90))

	def assert_departments(self, pack, department):
		rooms = kamra.revenue_basis.room_revenue("p", DAY, DAY, audit_origin=True)
		tree, _ = kamra.audit_report._department_tree(
			"p", DAY, DAY, (), {"room_revenue": rooms["earned"]}, [],
			{"total": 0, "tax": 0}, self.places)
		totals = {row["name"]: (row["net"], row["tax"]) for row in tree}
		self.assertEqual(totals["Rooms"], (pack.net, pack.tax))
		self.assertEqual(rooms["earned_vat"], pack.tax)
		self.assertEqual(totals[department], (10, 2))
		self.assertEqual(sum(row["net"] for row in tree), pack.net + 10)
		self.assertEqual(sum(row["tax"] for row in tree), pack.tax + 2)
		sales = self.details.pms_sales_by_type("p", DAY, DAY, refs=())
		self.assertEqual({r.type: (r.net, r.vat, r.adjustment) for r in sales},
		                 {"room": (pack.net, pack.tax, pack.adjustment), "incidental": (10, 2, 0)})

	def test_package_adjustment_reconciles_across_reports(self):
		self.charge("room", 90, "Room")
		self.charge("board", 10, "Rate Adjustment", 2)
		pack = self.parity(100)
		self.assertEqual((pack.net, pack.tax), (90, 0))
		self.assert_departments(pack, "Other Operated Departments")

	def test_manual_adjustment_stays_in_rooms_with_mapped_package(self):
		self.charge("room", 90, "Room", 18)
		self.charge("", -5, "Rate Adjustment", -1)
		self.charge("board", 10, "Rate Adjustment", 2)
		self.db.execute("INSERT INTO `tabTransaction Code` (name,txn_type,revenue_group) VALUES ('board', 'Revenue', 'Meal Plan')")
		self.db.execute("UPDATE `tabFolio Charge` SET transaction_code='board' WHERE name='board'")
		pack = self.parity(100, -5)
		self.assertEqual((pack.net, pack.tax), (85, 17))
		self.assert_departments(pack, "Food & Beverage")

	def test_add_on_adjustment_is_not_room_revenue(self):
		self.charge("room", 100, "Room")
		self.charge("extra", 30, "Rate Adjustment")
		self.assertEqual(self.parity(100).total, 100)

	def test_package_adjustment_alone_cannot_activate_inclusions(self):
		self.charge("", 100, "Room")
		self.charge("board", 10, "Rate Adjustment")
		self.assertEqual(self.parity(100).included_package, 0)

	def test_variance_percentage_half_up(self):
		self.charge("", 33, "Room")
		self.assertEqual(self.parity(32, 1).variance_pct, 3.13)

	def test_kmr_tax_001_ugx_bridge_inclusive(self):
		self.places, self.mode = 0, net_basis.BRIDGE_INCLUSIVE
		self.charge("room", 118000, "Room")
		self.charge("board", 22000)
		r = self.parity(140000)
		self.assertEqual((r.net, r.tax, r.total), (100000, 18000, 118000))

	def test_kwd_three_places_multi_element(self):
		self.places = 3
		self.charge("room", 80, "Room")
		self.charge("board", 10.001)
		self.charge("other", 10.002)
		self.assertEqual(self.parity(100, 0.003).included_package, 20.003)

	def test_orphan_element_is_ignored(self):
		self.charge("", 100, "Room")
		self.charge("board", 20)
		self.assertEqual(self.parity(100).included_package, 0.0)

	def test_billed_ahead_allowance_snapshot(self):
		self.date = "2026-12-11"
		self.charge("room", 100, "Room")
		self.charge("extra", 20)
		self.db.execute("INSERT INTO `tabReservation Package Allowance` VALUES ('pkg:r:extra:2026-12-11','extra',1)")
		self.assertEqual(self.pack(120, True).posting_variance, 0)


class Policy(unittest.TestCase):
	def test_resolution(self):
		names = ["MEAL_PLAN_GUEST_CHOICE", "MEAL_PLAN_FIXED", "MEAL_PLAN_ROOM_ONLY", "MEAL_PLAN_POLICIES",
		         "RatePlanMealPlanError", "plan_meal_policy", "resolve_plan_meal_plan"]
		def throw(msg, exc=ValueError):
			raise exc(msg)
		plan = Row(name="plan", property="p")
		meal = Row(property="p", disabled=0)
		frappe = SimpleNamespace(db=SimpleNamespace(get_value=lambda *a, **kw: meal), ValidationError=ValueError, throw=throw, get_doc=lambda *_: plan,
		                         get_meta=lambda *_: Row(has_field=lambda _: True))
		policy = load("rate_plan_eligibility", names, frappe=frappe, _=str, cint=int)
		resolve = policy.resolve_plan_meal_plan
		self.assertEqual(resolve("p", "plan", "selected"), "selected")
		with self.assertRaises(ValueError):
			resolve("other", "plan", None)
		for rule, expected in (("Room Only", None), ("Fixed Meal Plan", "included")):
			plan.update(meal_plan_policy=rule, default_meal_plan=expected)
			self.assertEqual(resolve("p", plan, None), expected)
			self.assertEqual(resolve("p", plan, expected), expected)
			self.assertEqual(resolve("p", plan, "selected", strict=False), expected)
			with self.assertRaises(policy.RatePlanMealPlanError):
				resolve("p", plan, "selected")
		for meal in (Row(property="p", disabled="1"), Row(property="other", disabled=0), None):
			with self.subTest(meal=meal), self.assertRaises(policy.RatePlanMealPlanError):
				resolve("p", plan, "included")
		plan["default_meal_plan"] = None
		with self.assertRaises(policy.RatePlanMealPlanError):
			resolve("p", plan, None)

	def test_group_room_overrides_apply_to_weights_and_creation(self):
		def decorator(*args):
			return lambda fn: fn
		group = Row(name="group")
		frappe = SimpleNamespace(whitelist=decorator, get_doc=lambda _: Mock(insert=lambda **kw: group))
		quote = Mock(return_value={"amount_after_tax": 100})
		create = Mock(return_value={"reservation": "r"})
		api = load("api", ["create_group_booking"], frappe=frappe, require_roles=decorator,
		           _refuse_taken_ota_ref=Mock(), get_quote=quote, _create_booking=create,
		           nullcontext=nullcontext, cint=int)
		modules = {
			"kamra.fixed_rate": SimpleNamespace(group_room_inputs=lambda rows: rows),
			"kamra.group_discounts": SimpleNamespace(room_discounts=lambda rows, **kw: [{} for _ in rows],
			                                        approve_discounts=Mock()),
			"kamra.folio": SimpleNamespace(COMPANY_BILLING_DEFAULTS=(), payment_savepoint=nullcontext),
			"kamra.booking_refs": SimpleNamespace(resolve_rate_plan=lambda p, v: v, resolve_meal_plan=lambda p, v: v),
			"kamra.pricing": SimpleNamespace(resolve_group_rate_plan=lambda p, **kw: "guest"),
			"kamra.ledger": SimpleNamespace(_currency_places=lambda p: 2, _round_currency=round),
			"kamra.rate_plan_eligibility": SimpleNamespace(resolve_plan_meal_plan=lambda p, plan, meal:
			                                              "included" if plan == "fixed" else meal or None),
		}
		rooms = [dict(room_type="rt", rate_plan="only", meal_plan=v) for v in ("", None)]
		rooms.extend([dict(room_type="rt"), dict(room_type="rt", rate_plan="fixed", meal_plan=None)])
		with patch.dict(sys.modules, modules):
			api.create_group_booking("p", "group", DAY, "2026-12-11", rooms, "Guest",
			                         meal_plan="breakfast", booked_via="OTA", ota_total=400)
		for fn in (quote, create):
			with self.subTest(fn=fn):
				self.assertEqual([(c.kwargs["rate_plan"], c.kwargs["meal_plan"]) for c in fn.call_args_list],
				                 [("only", None), ("only", None), ("guest", "breakfast"), ("fixed", "included")])



try:
	import frappe
except ImportError:
	frappe = None

if frappe:
	from kamra import api, rates
	from kamra.rate_plan_eligibility import RatePlanMealPlanError
	from kamra.tests.audit_fixtures import TODAY, AuditTestCase, d, make_property, make_reservation, make_room, make_room_type
else:
	AuditTestCase = unittest.TestCase


@unittest.skipUnless(frappe, "Requires a Bench site")
class BookingPolicy(AuditTestCase):
	properties = ("UT K1",)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		self.prop = make_property(self.properties[0], business_date=d(0))
		self.rt = make_room_type(self.prop, "STD", base_price=100)
		self.room = make_room(self.prop, self.rt, "101")
		self.meal = frappe.get_doc(dict(doctype="Meal Plan", property=self.prop,
			code=frappe.get_all("Meal Plan Code", pluck="name", limit=1)[0], price_per_adult=10)).insert()
		self.plan = frappe.get_doc(dict(doctype="Rate Plan", property=self.prop, rate_plan_name="Flexible", code="K1A",
			stay_type="Overnight and Day Use", meal_plan_policy="Room Only")).insert()
		self.args = dict(property=self.prop, room_type=self.rt, check_in_date=d(0), check_out_date=d(1),
		                 rate_plan=self.plan.name)

	def test_validation_and_cross_midnight_grandfathering(self):
		with self.assertRaises(RatePlanMealPlanError):
			make_reservation(self.prop, self.rt, d(0), d(1), rate_plan=self.plan.name,
			                 meal_plan=self.meal.name, is_day_use=0, check_in_time="23:30", check_out_time="02:00")
		doc = make_reservation(self.prop, self.rt, d(0), d(1), rate_plan=self.plan.name)
		self.plan.meal_plan_policy = "Fixed Meal Plan"
		with self.assertRaises(RatePlanMealPlanError):
			self.plan.validate()
		self.plan.default_meal_plan = self.meal.name
		self.plan.save()
		doc.save()
		self.assertFalse(doc.reload().meal_plan)

	def test_strict_booking_paths(self):
		args = dict(self.args, meal_plan=self.meal.name)
		with self.assertRaises(RatePlanMealPlanError):
			api.get_quote(**args)
		with self.assertRaises(RatePlanMealPlanError):
			api.create_booking(**args, guest_name="Test Guest")
		with self.assertRaises(RatePlanMealPlanError):
			api.walk_in(self.prop, self.rt, self.room, d(1), "Test Guest",
			            meal_plan=self.meal.name, rate_plan=self.plan.name)

	def test_fixed_group_options_and_amendment(self):
		fixed = frappe.copy_doc(self.plan)
		fixed.update(dict(rate_plan_name="Inclusive", code="K1B", meal_plan_policy="Fixed Meal Plan", default_meal_plan=self.meal.name))
		fixed.insert()
		rows = rates.rate_options(self.prop, self.rt, d(0), d(1))["plans"]
		self.assertEqual(next(p for p in rows if p["name"] == fixed.name)["default_meal_plan"], self.meal.name)
		api.create_group_booking(self.prop, "Test group", d(0), d(1), [{"room_type": self.rt}],
		                         "Test Guest", rate_plan=fixed.name)
		res = frappe.db.get_value("Reservation", {"property": self.prop, "rate_plan": fixed.name})
		self.assertEqual(frappe.db.get_value("Reservation", res, "meal_plan"), self.meal.name)
		api.amend_stay(res, d(0), d(1), rate_plan=self.plan.name, confirm_price=1)
		self.assertFalse(frappe.db.get_value("Reservation", res, "meal_plan"))
