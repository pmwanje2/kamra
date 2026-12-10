"""Accounting dates for late postings and legacy advance billing."""

import frappe

from kamra import audit_report, folio, ledger
from kamra.revenue_basis import room_revenue
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	AuditTestCase,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

FIRST = "2026-12-01"
SECOND = "2026-12-02"
THIRD = "2026-12-03"


class TestDateNormalisation(AuditTestCase):
	def window(self, prop=PROP_A, currency="UGX"):
		make_property(prop, business_date=FIRST, currency=currency)
		rt = make_room_type(prop)
		res = make_reservation(
			prop, rt, FIRST, "2026-12-24", status="Checked In", room=make_room(prop, rt, "101")
		)
		return frappe.get_doc("Folio", guest_folio(res.name))

	def charge(self, doc, posted=THIRD, billed=FIRST, kind="Room", amount=100, **fields):
		row = doc.append(
			"charges",
			dict(
				posting_date=posted,
				amount=amount,
				total=amount,
				transaction_code=ledger.code_for_charge_type(kind),
				charge_type=kind,
				**fields,
			),
		)
		row.db_insert()
		if billed:
			ledger.record_charge_ledger(doc, row, business_date=billed)
		return row.name

	def snapshot(self, doc, doctype):
		key = "parent" if doctype == "Folio Charge" else "folio"
		return frappe.get_all(doctype, filters={key: doc.name}, fields=["*"], order_by="name")

	def test_late_post_keeps_closed_billing_and_uses_actual_service_night(self):
		doc = self.window()
		frappe.db.set_value("Property", PROP_A, "business_date", SECOND)
		before = room_revenue(PROP_A, FIRST, FIRST)["billed"]
		self.assertTrue(folio.post_room_night(frappe.get_doc("Reservation", doc.reservation), FIRST))
		row = frappe.db.get_value(
			"Folio Charge",
			{"parent": doc.name, "charge_type": "Room"},
			["name", "posting_date", "stay_date"],
			as_dict=True,
		)
		booked = frappe.db.get_value(
			"Folio Ledger Entry", {"folio": doc.name, "source_name": row.name}, "business_date"
		)
		self.assertEqual((str(row.stay_date), str(row.posting_date), str(booked)), (FIRST, SECOND, SECOND))
		self.assertEqual(room_revenue(PROP_A, FIRST, FIRST)["billed"], before)

	def test_rehearsal_selection_and_idempotency(self):
		doc = self.window()
		candidate = self.charge(doc)
		self.charge(doc, stay_date=THIRD)
		self.charge(doc, billed=THIRD)
		self.charge(doc, posted=SECOND, billed=THIRD)
		self.charge(doc, kind="Opening Balance")
		original = self.charge(doc)
		self.charge(doc, reversal_of=original, amount=-100)
		missing = self.charge(doc, billed=None)
		ambiguous = self.charge(doc)
		entry = frappe.get_doc("Folio Ledger Entry", {"source_name": ambiguous})
		duplicate = frappe.copy_doc(entry)
		duplicate.business_date = THIRD
		duplicate.db_insert()
		charges = self.snapshot(doc, "Folio Charge")
		entries = self.snapshot(doc, "Folio Ledger Entry")
		scope = {"hotel_property": PROP_A, "folio": doc.name}
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		preview = execute(dry_run=True, **scope)
		self.assertEqual(preview["updated"], 0)
		self.assertEqual(preview["candidate_count"], 1)
		self.assertEqual(
			preview["candidates"],
			[{"charge": candidate, "folio": doc.name, "old_posting_date": THIRD, "new_posting_date": FIRST}],
		)
		self.assertEqual({r["charge"] for r in preview["skipped"]}, {ambiguous, missing})
		self.assertEqual(self.snapshot(doc, "Folio Charge"), charges)
		result = execute(**scope)
		self.assertEqual(result["updated"], 1)
		self.assertEqual(result["candidates"], preview["candidates"])
		for row in self.snapshot(doc, "Folio Charge"):
			old = next(r for r in charges if r.name == row.name)
			if row.name == candidate:
				self.assertEqual((str(row.stay_date), str(row.posting_date)), (THIRD, FIRST))
			else:
				self.assertEqual(row, old)
		after = self.snapshot(doc, "Folio Charge")
		self.assertEqual(execute(**scope)["updated"], 0)
		self.assertEqual(self.snapshot(doc, "Folio Charge"), after)
		self.assertEqual(self.snapshot(doc, "Folio Ledger Entry"), entries)

	def test_23_nights_proof_and_property_isolation(self):
		docs = [self.window(), self.window(PROP_B, "USD")]
		for doc, rate in zip(docs, (100, 1.25), strict=True):
			for i in range(1, 24):
				self.charge(doc, posted=f"2026-12-{i:02}", amount=rate)
			frappe.db.set_value("Folio", doc.name, "balance", 23 * rate)
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		other = self.snapshot(docs[1], "Folio Charge")
		for doc, rate in zip(docs, (100, 1.25), strict=True):
			before = room_revenue(doc.property, FIRST, "2026-12-23")["billed"]
			balance = doc.reload().balance
			entries = self.snapshot(doc, "Folio Ledger Entry")
			self.assertEqual(execute(hotel_property=doc.property)["updated"], 22)
			period = room_revenue(doc.property, FIRST, "2026-12-10")
			self.assertEqual(
				(period["earned"], period["billed"], period["deferral"]["closing"]),
				(10 * rate, 23 * rate, 13 * rate),
			)
			self.assertEqual(period["billed"], before)
			self.assertEqual(doc.reload().balance, balance)
			self.assertEqual(self.snapshot(doc, "Folio Ledger Entry"), entries)
			proof = audit_report._period(doc.property, "Month to date", FIRST, "2026-12-10", 1)
			self.assertEqual(proof["departmental_reconciliation"]["variance"], 0)
			if doc.property == PROP_A:
				self.assertEqual(self.snapshot(docs[1], "Folio Charge"), other)
