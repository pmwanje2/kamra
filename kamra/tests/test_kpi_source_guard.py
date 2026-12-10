"""Reject independent posting-day room revenue and raw room-count KPI denominators."""

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Existing sites migrate with K-G2 (dashboard) and K-E2 (API). Match the
# individual statement as well as its owner so new queries are still checked.
LEGACY = {
	("api.py", "owner_briefing", 'rooms_total = frappe.db.count("Room", {"property": property})'),
	("api.py", "position_briefing", 'capacity = frappe.db.count("Room", {"property": property})'),
	("dashboards.py", "_sellable", 'return frappe.db.count("Room", {'),
	(
		"dashboards.py",
		"_property_summary",
		'total_rooms = frappe.db.count("Room", {"property": property}) or 0',
	),
}
ROOM_SUM = re.compile(r"sum\s*\([^)]*\bamount\b", re.I)
ROOM_FILTER = re.compile(r"charge_type\s*=\s*['\"]room['\"]", re.I)
BILL_DATE = re.compile(r"\bposting_date\s*(?:between|[=<>])", re.I)
COUNT = re.compile(
	r"""frappe\.db\.count\(\s*["']Room["']|count\(\s*(?:distinct\s+)?room\s*\)|count\(\*\)\s+from\s+`tabRoom`""",
	re.I,
)


def violations(path, source):
	lines = source.splitlines()
	errors = []
	for fn in ast.walk(ast.parse(source)):
		if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
			continue
		for node in ast.walk(fn):
			if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(".sql") and node.args:
				query = " ".join(
					x.value
					for x in ast.walk(node.args[0])
					if isinstance(x, ast.Constant) and isinstance(x.value, str)
				)
				if (
					ROOM_SUM.search(query)
					and ROOM_FILTER.search(query)
					and BILL_DATE.search(query.partition("WHERE")[2] or query.partition("where")[2])
					and not re.search(r"group by[^;]*stay_date", query, re.I | re.S)
				):
					errors.append((fn.name, node.lineno, "posting-day room revenue"))
			if not isinstance(node, (ast.Assign, ast.Return)) or node.value is None:
				continue
			expr = ast.unparse(node.value)
			if not COUNT.search(expr):
				continue
			names = (
				{t.id for t in node.targets if isinstance(t, ast.Name)}
				if isinstance(node, ast.Assign)
				else set()
			)
			uses = [
				ast.unparse(n.right)
				for n in ast.walk(fn)
				if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)
			]
			uses += [
				ast.unparse(n.value)
				for n in ast.walk(fn)
				if isinstance(n, ast.keyword) and n.arg in ("occupancy_rooms", "revpar_rooms")
			]
			if (
				names.intersection(uses)
				or any(COUNT.search(use) for use in uses)
				or fn.name in ("manager_flash", "budget_vs_actual", "_sellable")
			):
				if (path, fn.name, lines[node.lineno - 1].strip()) not in LEGACY:
					errors.append((fn.name, node.lineno, "raw room denominator"))
	return errors


class TestSourceGuard(unittest.TestCase):
	def test_new_violations(self):
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report():
	return db.sql("select sum(fc.amount) from charges fc where fc.charge_type='Room' and fc.posting_date between %s and %s")
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report():
	capacity = frappe.db.count("Room")
	return revenue / capacity
""",
			)
		)
		# P2-3: IN ('Room', 'Rate Adjustment') by posting_date, compound denominator, and occupancy_pct helper
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report():
	return db.sql("select sum(fc.amount) from `tabFolio Charge` fc where fc.charge_type IN ('Room', 'Rate Adjustment') and fc.posting_date >= %s and fc.posting_date < %s")
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold, days):
	total_rooms = frappe.db.count("Room", {"property": "P"})
	return sold / (total_rooms * days)
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold):
	total_rooms = frappe.db.count("Room", {"property": "P"})
	return occupancy_pct(sold, total_rooms)
""",
			)
		)

	def test_application(self):
		errors = []
		for p in ROOT.rglob("*.py"):
			rel = p.relative_to(ROOT)
			if "tests" in rel.parts or str(rel) in ("revenue_basis.py", "room_supply.py"):
				continue
			errors.extend((str(rel), *error) for error in violations(str(rel), p.read_text()))
		self.assertEqual(errors, [])
