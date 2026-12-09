"""Integration contracts for earned revenue, cutover balances and daily settlement."""
import json
from pathlib import Path

import frappe

from kamra import audit_report, ledger
from kamra.tests.audit_fixtures import (
	PROP_A, PROP_B, AuditTestCase, guest_folio, make_property, make_reservation,
	make_room, make_room_type,
)

D1, D2, D3 = "2026-12-01", "2026-12-02", "2026-12-03"


class TestRevenueBasis(AuditTestCase):
	def window(self, prop=PROP_A, currency="UGX"):
		make_property(prop, business_date=D1, currency=currency)
		rt = make_room_type(prop)
		res = make_reservation(prop, rt, D1, "2026-12-11", status="Checked In", room=make_room(prop, rt, "101"))
		return frappe.get_doc("Folio", guest_folio(res.name))

	def charge(self, doc, billed, earned, amount, kind="Room", tax=0, **fields):
		row = doc.append("charges", dict(posting_date=billed, stay_date=earned, amount=amount,
		                                 charge_type=kind, total=amount + tax, gst_amount=tax,
		                                 transaction_code=ledger.code_for_charge_type(kind), **fields))
		row.db_insert()
		ledger.record_charge_ledger(doc, row, business_date=billed)
		return row.name

	def test_december(self):
		from kamra.revenue_basis import room_revenue
		data = json.loads((Path(__file__).parent / "fixtures/december_revenue_golden.json").read_text())
		# Room charges as posted, independent of the fixture's expected daily totals.
		current = [290333, 290334, 320000, 630000, 321000, 690333, 290333, 1105981, 290387]
		for prop, golden in zip((PROP_A, PROP_B), data["properties"], strict=True):
			doc = self.window(prop, golden["currency"])
			ugx = golden["currency"] == "UGX"
			for i, amount in enumerate(current if ugx else [100, 200, 300] * 3, 1):
				day = f"2026-12-{i:02}"
				self.charge(doc, day, day, amount)
			if ugx:
				for bill, stay, amount in [(1, 2, 377861), (6, 7, 400000), (8, 9, 400000), (8, 10, 400000)]:
					self.charge(doc, f"2026-12-{bill:02}", f"2026-12-{stay:02}", amount)
			opening = 0
			for day in golden["daily"]:
				result = room_revenue(prop, day["date"], day["date"])
				self.assertEqual((result["earned"], result["billed"]), (day["earned"], day["billed"]))
				bridge = result["deferral"]
				self.assertEqual(bridge["opening"], opening)
				opening += day["deferral"]
				self.assertEqual(bridge["closing"], opening)
				self.assertEqual(bridge["billed_ahead"] - bridge["released"], day["deferral"])
			mtd = room_revenue(prop, D1, "2026-12-09")
			self.assertEqual((mtd["earned"], mtd["billed"], mtd["deferral"]["closing"]),
			                 tuple(golden["mtd"][k] for k in ("earned", "billed", "deferral")))

	def test_void_before_and_after_service(self):
		from kamra.revenue_basis import room_revenue
		doc = self.window()
		for void, rate in ((D2, 150), ("2026-12-04", 200)):
			source = self.charge(doc, D1, D3, rate)
			self.charge(doc, void, D3, -rate, reversal_of=source)
		for day, earned, closing in [(D1, 0, 350), (D2, 0, 200), (D3, 200, 0), ("2026-12-04", -200, 0)]:
			result = room_revenue(PROP_A, day, day)
			self.assertEqual((result["earned"], result["deferral"]["closing"]), (earned, closing))

	def test_cutover_and_advance_billing_proof(self):
		doc = self.window()
		for kind, amount in (("Room", 100), ("Room Levy", 4), ("Extra Guests", 10), ("Meal Plan", 20)):
			self.charge(doc, D1, D2, amount, kind, tax=2 if kind == "Room" else 0)
		self.charge(doc, D1, None, 45, "Opening Balance")
		row = doc.append("payments", dict(posting_date=D1, mode="Cash", payment_kind="Advance",
		                                  amount=33, reference="opening-deposit:test"))
		row.db_insert()
		ledger.record_payment_ledger(doc, row.as_dict())
		for day, revenue, tax, movement, lhs in [(D1, 0, 2, 134, 181), (D2, 130, 4, -134, 0)]:
			period = audit_report._period(PROP_A, "Day", day, day, 1)
			proof = period["departmental_reconciliation"]
			self.assertEqual((period["total_revenue"], period["tax"]), (revenue, tax))
			self.assertEqual((proof["deferral_movement"], proof["lhs"], proof["rhs"]), (movement, lhs, lhs))
			self.assertEqual(proof["opening_balances"], 45 if day == D1 else 0)
			self.assertEqual(proof["prior_system_advances"], 33 if day == D1 else 0)
			self.assertEqual((proof["variance"], period["collections"]["grand_total"]), (0, 0))

	def test_allowances(self):
		from kamra.revenue_basis import allowance_bucket
		for group, expected in (("Rooms", "rooms"), ("F&B", "fnb"), ("Other", "other"), ("Adjustment", "unallocated")):
			self.assertEqual(allowance_bucket("Allowance", "9100", group), expected)
		doc = self.window()
		self.charge(doc, D1, None, -10, "Allowance")
		period = audit_report._period(PROP_A, "Day", D1, D1, 1)
		self.assertEqual(period["allowance_breakdown"]["unallocated"], -10)
		self.assertIn("unallocated_9100", period["warnings"])
