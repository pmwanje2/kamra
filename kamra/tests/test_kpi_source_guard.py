"""Reject independent posting-day room revenue and raw room-count KPI denominators."""

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Legacy sites pending follow-up PRs:
# - api.py position_briefing: overbooking capacity denominator (tracked outside K-E2)
# - rooms.py _compute_insights: Room Insights legacy query (tracked under Room Insights follow-up)
# Match the individual statement as well as its owner so new queries are still checked.
LEGACY = {
	("api.py", "position_briefing", 'capacity = frappe.db.count("Room", {"property": property})'),
	("rooms.py", "_compute_insights", "for x in frappe.db.sql("),
}
ROOM_SUM = re.compile(r"sum\s*\([^)]*\bamount\b", re.I)
ROOM_FILTER = re.compile(r"charge_type\s*(?:=\s*['\"]room['\"]|\bin\s*\([^)]*['\"]room['\"])", re.I)
BILL_DATE = re.compile(r"\bposting_date\s*(?:between|[=<>])", re.I)
COUNT = re.compile(
	r"""frappe\.db\.count\(\s*["']Room["']|count\(\s*(?:distinct\s+)?room\s*\)|count\(\*\)\s+from\s+`tabRoom`""",
	re.I,
)
DENOM_HELPERS = {"occupancy_pct", "pct_of"}
CASH_SUMMARY_NAMES = {"cash_summary", "cash_summary_v2"}
CANONICAL_KPI_FUNCTIONS = {"manager_flash", "budget_vs_actual", "_sellable", "owner_briefing"}


def _is_canonical_kpi_owner(path: str, fn_name: str) -> bool:
	return (
		path == "dashboards.py"
		or fn_name in CANONICAL_KPI_FUNCTIONS
		or fn_name.startswith("_owner_briefing")
	)


def _denom_nodes(fn):
	nodes = []
	for n in ast.walk(fn):
		if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
			nodes.append(n.right)
		elif isinstance(n, ast.keyword) and n.arg in ("occupancy_rooms", "revpar_rooms"):
			nodes.append(n.value)
		elif isinstance(n, ast.Call):
			callee = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None)
			if callee in DENOM_HELPERS:
				nodes.extend(n.args[1:])
				nodes.extend(kw.value for kw in n.keywords)
	return nodes


def violations(path, source):
	lines = source.splitlines()
	errors = []
	for fn in ast.walk(ast.parse(source)):
		if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
			continue
		denom_nodes = _denom_nodes(fn)
		denom_names = {
			ident.id
			for denom in denom_nodes
			for ident in ast.walk(denom)
			if isinstance(ident, ast.Name)
		}
		def target_names(target):
			if isinstance(target, ast.Name):
				return {target.id}
			if isinstance(target, ast.Starred):
				return target_names(target.value)
			if isinstance(target, (ast.Tuple, ast.List)):
				out = set()
				for elt in target.elts:
					out.update(target_names(elt))
				return out
			return set()

		def assign_lhs(stmt):
			if isinstance(stmt, ast.Assign):
				out = set()
				for t in stmt.targets:
					out.update(target_names(t))
				return out
			if isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
				return target_names(stmt.target)
			return set()

		denom_exprs = [ast.unparse(denom) for denom in denom_nodes]
		assigns = [
			n for n in ast.walk(fn)
			if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and n.value is not None
		]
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
					if (path, fn.name, lines[node.lineno - 1].strip()) not in LEGACY:
						errors.append((fn.name, node.lineno, "posting-day room revenue"))
			if _is_canonical_kpi_owner(path, fn.name):
				if isinstance(node, ast.Call):
					callee = (
						node.func.attr
						if isinstance(node.func, ast.Attribute)
						else getattr(node.func, "id", None)
					)
					if callee in CASH_SUMMARY_NAMES:
						errors.append((fn.name, node.lineno, "cash_summary in KPI consumer"))
				elif isinstance(node, ast.ImportFrom) and any(
					alias.name in CASH_SUMMARY_NAMES for alias in node.names
				):
					errors.append((fn.name, node.lineno, "cash_summary in KPI consumer"))
			if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return)) or node.value is None:
				continue
			expr = ast.unparse(node.value)
			if not COUNT.search(expr):
				continue
			names = assign_lhs(node)
			# Propagate aliases (e.g. nights = total_rooms * days, m: int = ..., m, k = ...)
			changed = bool(names)
			while changed:
				changed = False
				for assign in assigns:
					rhs_names = {ident.id for ident in ast.walk(assign.value) if isinstance(ident, ast.Name)}
					if rhs_names.intersection(names):
						lhs = assign_lhs(assign)
						if not lhs.issubset(names):
							names.update(lhs)
							changed = True
			if (
				names.intersection(denom_names)
				or any(COUNT.search(use) for use in denom_exprs)
				or _is_canonical_kpi_owner(path, fn.name)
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
		# R2 P3-2: denominator passed through an intermediate variable
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold, days):
	nights = 0
	for _day in days:
		nights += frappe.db.count("Room", {"property": "P"})
	return sold / nights
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold, days):
	total_rooms = frappe.db.count("Room", {"property": "P"})
	k, *m = 1, total_rooms * days
	return sold / m[0]
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold, days):
	total_rooms = frappe.db.count("Room", {"property": "P"})
	m: int = total_rooms * days
	return sold / m
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold, days):
	total_rooms = frappe.db.count("Room", {"property": "P"})
	m, k = total_rooms * days, 1
	return sold / m
""",
			)
		)
		self.assertTrue(
			violations(
				"consumer.py",
				"""def report(sold, days):
	total_rooms = frappe.db.count("Room", {"property": "P"})
	nights = total_rooms * days
	return sold / nights
""",
			)
		)
		# K-G2: dashboards.py forbids both posting-date room revenue and COUNT(Room) supply
		self.assertTrue(
			violations(
				"dashboards.py",
				"""def _property_summary(property):
	total_rooms = frappe.db.count("Room", {"property": property}) or 0
	return {"total_rooms": total_rooms}
""",
			)
		)
		self.assertTrue(
			violations(
				"dashboards.py",
				"""def property_dashboard(property):
	return frappe.db.sql("SELECT SUM(fc.amount) FROM `tabFolio Charge` fc WHERE fc.charge_type = 'Room' AND fc.posting_date BETWEEN %s AND %s")
""",
			)
		)
		self.assertTrue(
			violations(
				"dashboards.py",
				"""def portfolio_dashboard():
	n = frappe.db.sql("SELECT COUNT(*) FROM `tabRoom` WHERE property=%s")[0][0]
	return n
""",
			)
		)
		# K-E2: owner_briefing is no longer in LEGACY and forbids COUNT(Room), cash_summary and posting_date room revenue
		self.assertFalse(any(owner == "owner_briefing" for _path, owner, _stmt in LEGACY))
		self.assertTrue(
			violations(
				"api.py",
				"""def owner_briefing(property, date=None):
	rooms_total = frappe.db.count("Room", {"property": property})
	return {"rooms_total": rooms_total}
""",
			)
		)
		self.assertTrue(
			violations(
				"api.py",
				"""def owner_briefing(property, date=None):
	n = frappe.db.sql("SELECT COUNT(*) FROM `tabRoom` WHERE property=%s")[0][0]
	return {"rooms_total": n}
""",
			)
		)
		self.assertTrue(
			violations(
				"api.py",
				"""def owner_briefing(property, date=None):
	return {"collections": cash_summary(property, date)}
""",
			)
		)
		self.assertTrue(
			violations(
				"api.py",
				"""def owner_briefing(property, date=None):
	from kamra.cashier import cash_summary_v2 as till
	return {"collections": till(property, date)}
""",
			)
		)
		self.assertTrue(
			violations(
				"api.py",
				"""def owner_briefing(property, date=None):
	return frappe.db.sql("SELECT SUM(fc.amount) FROM `tabFolio Charge` fc WHERE fc.charge_type = 'Room' AND fc.posting_date BETWEEN %s AND %s")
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
