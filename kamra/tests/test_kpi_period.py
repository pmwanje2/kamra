"""Contract coverage across the period engine, flash, budget and audit pack."""

import json
from pathlib import Path
from unittest.mock import patch

import frappe

from kamra import audit_report, reports
from kamra.room_supply import supply
from kamra.tests import test_revenue_basis_and_proof as basis
from kamra.tests.audit_fixtures import PROP_A, PROP_B, AuditTestCase, make_room, make_room_type

FIXTURES = Path(__file__).parent / "fixtures"


class TestPeriod(AuditTestCase):
	window = basis.TestRevenueBasis.window
	charge = basis.TestRevenueBasis.charge

	def test_golden_rooms(self):
		from kamra.kpi import period

		payload = json.loads((FIXTURES / "period_payload.v1.json").read_text())
		properties = json.loads((FIXTURES / "december_revenue_golden.json").read_text())["properties"]
		for prop, golden in zip((PROP_A, PROP_B), properties, strict=True):
			doc = self.window(prop, golden["currency"])
			start, end = golden["daily"][0]["date"], golden["daily"][-1]["date"]
			for i in range(1, golden["supply"]["sellable"]):
				make_room(prop, make_room_type(prop), str(101 + i))
			for row in golden["daily"]:
				for i in range(row["rooms"]):
					net, rem = divmod(row["earned"], row["rooms"])
					self.charge(doc, row["date"], row["date"], net + int(i < rem), share_room=str(i))
			if golden["mtd"]["deferral"]:
				self.charge(doc, end, "2026-12-10", golden["mtd"]["deferral"])
			frappe.db.set_value("Property", prop, "business_date", "2026-12-11")
			result = period(prop, start, end, id="mtd")
			self.assertEqual(set(result), set(payload))
			for key in ("rooms", "supply", "allowances", "collections"):
				self.assertEqual(set(result[key]), set(payload[key]))
			days = [period(prop, row["date"], row["date"]) for row in golden["daily"]]
			rooms = result["rooms"]
			for key in ("sold", "earned", "billed"):
				self.assertEqual(rooms[key], golden["mtd"]["rooms" if key == "sold" else key])
				self.assertEqual(sum(p["rooms"][key] for p in days), rooms[key])
			for p in [result, *days]:
				r = p["rooms"]
				self.assertEqual(
					r["earned"] + r["deferral"]["closing"] - r["deferral"]["opening"], r["billed"]
				)
				n = p["supply"]["sellable"]
				unit = 1 if golden["currency"] == "UGX" else 0.01
				self.assertAlmostEqual(r["revpar"] * n, r["earned"], delta=n * unit / 2)
				self.assertAlmostEqual(
					r["occupancy_pct"] / 100 * r["adr"], r["revpar"], delta=r["adr"] * 0.0005 + unit
				)
				self.assertEqual(p["total_revenue"], r["earned"])
				self.assertEqual(p["trevpar"], r["revpar"])

	def test_elapsed_budget_and_audit_supply(self):
		from kamra.kpi import period

		doc = self.window(currency="KWD")
		self.charge(doc, basis.D1, basis.D1, 1.234)
		self.charge(doc, basis.D1, basis.D3, 500)
		self.charge(doc, basis.D1, None, 400, "Opening Balance")
		frappe.db.set_value("Property", PROP_A, "business_date", basis.D2)
		p = period(PROP_A, basis.D1, basis.D1)
		self.assertEqual((p["total_revenue"], p["rooms"]["adr"]), (1.234, 1.234))
		budget = reports.budget_vs_actual(PROP_A, basis.D1[:7])
		self.assertEqual(budget["elapsed_room_nights"], p["supply"]["sellable"])
		self.assertEqual(budget["rows"][0]["actual"], 1.234)
		audit = audit_report._period(PROP_A, "Day", basis.D1, basis.D1, 90)
		self.assertEqual(audit["available_rooms"], supply(PROP_A, basis.D1, basis.D1)["sellable"])
		self.assertEqual(reports.range_stats(PROP_A, basis.D1, basis.D1, 90)["revpar"], p["rooms"]["revpar"])

	def test_trend_failure_is_local(self):
		from kamra.kpi import period

		self.window()

		def provider(method, **params):
			if method.endswith("outlet_revenue_summary"):
				if params["from_date"] == params["to_date"] == "2026-11-29":
					raise ValueError("register unavailable")
				return {"outlets": []}

		with (
			patch("kamra.erp_books.erp_pos_url", return_value="/pos"),
			patch("kamra.erp_bridge.bridge_call", side_effect=provider),
		):
			flash = reports.manager_flash(PROP_A, basis.D1)
			self.assertEqual(flash["periods"]["today"], period(PROP_A, basis.D1, basis.D1))
		rows = flash["trend"]
		self.assertEqual(len(rows), 14)
		self.assertEqual([r["date"] for r in rows if r["total_revenue"] is None], ["2026-11-29"])
		self.assertIn("register unavailable", str(rows[-3]))

	def test_outlets_and_collections(self):
		from kamra.kpi import period

		doc = self.window()
		for kind in ("Advance", "Opening Balance", "Transfer"):
			self.charge(doc, basis.D1, None, 100, kind)
		fixture = json.loads((FIXTURES / "period_payload.v1.json").read_text())
		outlet = fixture["outlets"][0]

		def provider(method, **params):
			if method.endswith("outlet_revenue_summary"):
				if params["from_date"] == basis.D2:
					return {"outlets": []}
				return {
					"outlets": [
						{
							**outlet,
							"total": outlet["net"],
							"gross_total": outlet["gross"],
							"beverage": outlet["non_alcoholic_beverage"] + outlet["alcohol"],
						}
					],
					"payments_by_mode": [
						{
							**t,
							"outlet": outlet["outlet"],
							"is_direct_bill": t["class"] == "direct_bill",
							"is_room_charge": t["class"] == "room_charge",
						}
						for t in outlet["tenders"]
					],
				}

		with (
			patch("kamra.erp_books.erp_pos_url", return_value="/pos"),
			patch("kamra.erp_bridge.bridge_call", side_effect=provider),
		):
			span = period(PROP_A, basis.D1, basis.D2)
			days = [period(PROP_A, day, day) for day in (basis.D1, basis.D2)]
		self.assertEqual(set(span["outlets"][0]), set(outlet))
		self.assertEqual(span["total_revenue"], outlet["net"])
		self.assertEqual(span["collections"]["total"], fixture["collections"]["total"])
		self.assertEqual(sum(p["collections"]["total"] for p in days), span["collections"]["total"])
		self.assertEqual(sum(p["total_revenue"] for p in days), span["total_revenue"])
		for row in span["departments"] + span["outlets"]:
			self.assertEqual(row["net"] + row["tax"], row["gross"])
