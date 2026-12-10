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

	def test_closed_period_status_matches_frozen_ui_contract(self):
		"""P1-1: Period.status emits 'closed' on audited dates and 'open' on open/future dates."""
		from kamra.kpi import period

		self.window(currency="UGX")
		frappe.db.set_value("Property", PROP_A, "business_date", basis.D2)
		self.assertEqual(period(PROP_A, basis.D1, basis.D1)["status"], "closed")
		self.assertEqual(period(PROP_A, basis.D2, basis.D2)["status"], "open")

	def test_pack_reconciliation_and_cashier_breakdown_preserve_outlet_direct_bill(self):
		"""P1-2: Flash collections transfer rows keep is_direct_bill & outlet so the pack balances."""
		from kamra import audit_pack_details, night_audit

		self.window(currency="UGX")
		raw = {
			"outlets": [{
				"outlet": "Main Grill", "name": "Main Grill", "bills": 24, "covers": 24,
				"food": 842160, "beverage": 0, "alcohol": 0, "other": 0, "unclassified": 0,
				"item_discount": 0, "order_discount": 0, "total": 842160, "tax": 151590, "gross_total": 993750,
				"direct_payments": 737750, "direct_bill": 256000, "to_rooms": 0,
			}],
			"payments_by_mode": [
				{"outlet": "Main Grill", "mode": "Cash", "amount": 737750, "txns": 18,
				 "is_direct_bill": False, "is_room_charge": False},
				{"outlet": "Main Grill", "mode": "Direct Bill", "amount": 256000, "txns": 6,
				 "is_direct_bill": True, "is_room_charge": False},
			],
		}

		def provider(method, **params):
			if method.endswith("outlet_revenue_summary"):
				return raw if params["from_date"] <= basis.D1 <= params["to_date"] else {"outlets": [], "payments_by_mode": []}
			if method.endswith("outlet_cashier_sessions"):
				return [{"outlet": "Main Grill", "user": "cashier@example.com", "source": "pos",
				         "opening_float": 0, "payment_modes": [
					         {"mode": "Cash", "expected": 737750},
					         {"mode": "Direct Bill", "expected": 256000},
				         ]}]
			return None

		with (
			patch("kamra.erp_books.erp_pos_url", return_value="/pos"),
			patch("kamra.erp_bridge.bridge_call", side_effect=provider),
		):
			flash = reports.manager_flash(PROP_A, basis.D1)
			report = audit_report.build(PROP_A, basis.D1)
			pack = {
				"property": PROP_A,
				"audit_report": report,
				"manager_flash": flash,
			}
			proof = night_audit._departmental_reconciliation(pack)
			self.assertEqual(proof["status"], "Balanced")
			self.assertEqual(proof["variance"], 0)
			breakdown = audit_pack_details.cashier_breakdown(
				PROP_A,
				basis.D1,
				[{"outlet": "Main Grill", "user": "cashier@example.com", "source": "pos",
				  "opening_float": 0, "payment_modes": [
					  {"mode": "Cash", "expected": 737750},
					  {"mode": "Direct Bill", "expected": 256000},
				  ]}],
				flash["collections"],
			)
			by_mode = {row["mode"]: row for row in breakdown["cashier_collections_by_mode"]}
			self.assertNotIn("Direct Bill", by_mode)
			self.assertEqual(by_mode["Cash"]["difference"], 0)

	def test_ordinary_advances_and_seeded_other_and_ota_prepaid_count_in_collections(self):
		"""P1-3 & P2-2: Normal guest advances (+ refunds) and Other / OTA Prepaid count in collections."""
		from kamra.collection_basis import collections

		doc = self.window(currency="USD")
		# Advance of 500 cash -> must count as 500
		p1 = doc.append("payments", {"posting_date": basis.D1, "mode": "Cash", "payment_kind": "Advance", "amount": 500})
		p1.db_insert()
		c1 = collections(PROP_A, basis.D1, basis.D1, [])
		self.assertEqual((c1["front_desk"], c1["total"]), (500.0, 500.0))

		# Partial refund of 200 cash -> must net to 300, NOT -200
		p2 = doc.append("payments", {"posting_date": basis.D1, "mode": "Cash", "payment_kind": "Refund",
		                             "refund_of": p1.name, "amount": -200})
		p2.db_insert()
		c2 = collections(PROP_A, basis.D1, basis.D1, [])
		self.assertEqual((c2["front_desk"], c2["total"]), (300.0, 300.0))

		# Seeded Other and OTA Prepaid modes must be direct collections with zero warnings
		p3 = doc.append("payments", {"posting_date": basis.D1, "mode": "Other", "payment_kind": "Payment", "amount": 120})
		p3.db_insert()
		p4 = doc.append("payments", {"posting_date": basis.D1, "mode": "OTA Prepaid", "payment_kind": "Payment", "amount": 80})
		p4.db_insert()
		c3 = collections(PROP_A, basis.D1, basis.D1, [])
		self.assertEqual((c3["front_desk"], c3["total"]), (500.0, 500.0))
		self.assertEqual(c3["warnings"], [])

	def test_forecast_occupancy_revpax_precision_and_clean_outlet_message_log(self):
		"""P3-1, P3-2 & P3-3: forecast_occupancy uses sellable, revpax uses currency minor unit, outlet errors clear message_log."""
		from kamra import outlet_sales, pricing

		doc = self.window(currency="KWD")
		rt = make_room_type(PROP_A)
		r2 = make_room(PROP_A, rt, "102")
		frappe.db.set_value("Room", r2, "housekeeping_status", "Out of Order")
		# 1 reservation in 2 physical rooms with 1 OOO -> 1 / 1 sellable = 100.0% (not 50.0%)
		self.assertEqual(pricing.forecast_occupancy(PROP_A, basis.D1), 100.0)

		# P3-2: KWD 3dp revpax = 1.234 / 2 adults = 0.617 (not rounded to 1)
		self.charge(doc, basis.D1, basis.D1, 1.234)
		frappe.db.set_value("Property", PROP_A, "business_date", basis.D2)
		flash = reports.manager_flash(PROP_A, basis.D1)
		self.assertEqual(flash["today"]["revpax"], 0.617)

		# P3-3: swallowed provider error must not leak messages into frappe.local.message_log
		frappe.local.message_log = ["existing-caller-msg"]

		def failing_reader(*args, **kwargs):
			frappe.local.message_log.append("stale-provider-error")
			raise RuntimeError("bridge down")

		res = outlet_sales.sales(PROP_A, basis.D1, basis.D2, by_date=True, reader=failing_reader)
		self.assertIn("reason", res)
		self.assertEqual(frappe.local.message_log, ["existing-caller-msg"])
