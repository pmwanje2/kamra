"""Financial reports agree when a stay crosses a billing period."""

import frappe
from frappe.utils import add_days, getdate

from kamra import audit_report, books, custom_reports, revenue_basis, room_supply, rooms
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

NIGHTS = ("2026-12-31", "2027-01-01", "2027-01-02")
CLOSE = "2027-01-03"


class TestEarnedDayReports(AuditTestCase):
	def stay(self, prop=PROP_A, currency="USD", rate=101.25):
		make_property(prop, business_date=NIGHTS[0], currency=currency)
		rt = make_room_type(prop)
		room = make_room(prop, rt, "101")
		frappe.db.set_value("Room", room, "inventory_from_date", NIGHTS[0])
		res = make_reservation(prop, rt, NIGHTS[0], CLOSE, status="Checked In", room=room)
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		for night in NIGHTS:
			self.line(doc, "Room", rate, night, gst_amount=2)
		return doc

	def line(self, doc, kind, amount, night, billed=NIGHTS[0], **fields):
		row = doc.append(
			"charges", dict(charge_type=kind, posting_date=billed, stay_date=night, amount=amount, **fields)
		)
		row.db_insert()
		return row.name

	def test_books_by_period_and_property(self):
		self.stay()
		self.stay(PROP_B, "UGX", 407)
		for prop, rate in ((PROP_A, 101.25), (PROP_B, 407)):
			for start, end, nights, tax in ((NIGHTS[0], NIGHTS[0], 1, 6), (NIGHTS[1], CLOSE, 2, 0)):
				with self.subTest(property=prop, start=start):
					pnl = books.profit_and_loss(prop, start, end)
					rev = {r["key"]: r["amount"] for r in pnl["revenue"]}
					earned = revenue_basis.room_revenue(prop, start, end)["earned"]
					self.assertEqual(earned, nights * rate)
					self.assertEqual((rev["rooms"], pnl["tax_collected"]), (earned, tax))

	def test_contra_revenue_and_settlement(self):
		doc = self.stay()
		self.line(doc, "Discount", -8, NIGHTS[0])
		self.line(doc, "Room", -3, NIGHTS[0], transaction_code="9100")
		for kind, code in (("Advance", "9002"), ("Deposit", "9003"), ("Transfer", None), ("Misc", "8900")):
			self.line(doc, kind, 50, NIGHTS[0], transaction_code=code)
		period = audit_report._period(PROP_A, "Day", NIGHTS[0], NIGHTS[0], 1)
		rev = books._revenue(PROP_A, NIGHTS[0], NIGHTS[0])
		self.assertEqual(period["allowances"], -11)
		self.assertEqual((rev["rooms"], rev["allowances"], rev["other"]), (101.25, -11, 0))

	def test_room_revenue_per_night(self):
		self.stay()
		for night in NIGHTS:
			with self.subTest(night=night):
				row = rooms._compute_insights(PROP_A, 1, getdate(add_days(night, 1)), True)["rooms"][0]
				self.assertEqual((row["nights"], row["revenue"]), (1, 101.25))

	def test_post_close_reversal_and_adjustment(self):
		doc = self.stay()
		self.line(doc, "Room", -101.25, None, CLOSE, reversal_of=doc.charges[0].name)
		self.line(doc, "Rate Adjustment", 4, NIGHTS[1], CLOSE)
		for day, amount in ((NIGHTS[1], 101.25), (CLOSE, -97.25)):
			with self.subTest(day=day):
				self.assertEqual(books._revenue(PROP_A, day, day)["rooms"], amount)
				rows = custom_reports._fetch_contribution(PROP_A, day, day)
				self.assertEqual(sum(r["revenue"] for r in rows), amount)

	def test_custom_occupancy_and_room_insights_supply(self):
		self.stay()
		rt = make_room_type(PROP_A)
		for number, status, first in (
			("102", "Out of Order", NIGHTS[0]),
			("103", "Out of Service", NIGHTS[0]),
			("104", "Clean", CLOSE),
		):
			room = make_room(PROP_A, rt, number)
			frappe.db.set_value("Room", room, {"housekeeping_status": status, "inventory_from_date": first})
		day = NIGHTS[0]
		counts = room_supply.supply(PROP_A, day, day)
		self.assertEqual((counts["physical"], counts["ooo"], counts["oos"], counts["sellable"]), (3, 1, 1, 2))
		custom = custom_reports._fetch_occupancy_by_day(PROP_A, day, day)[0]
		with self.subTest(report="occupancy"):
			self.assertEqual(
				(custom["room_revenue"], custom["occupancy_pct"], custom["available_rooms"]), (101.25, 50, 2)
			)
		insights = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
		self.assertEqual(insights["summary"]["occupancy_pct"], 50)

	def test_contribution_on_service_night(self):
		self.stay()
		rows = custom_reports._fetch_contribution(PROP_A, NIGHTS[1], NIGHTS[1])
		self.assertEqual(
			[(r["room_nights"], r["revenue"], r["bookings"], r["share"]) for r in rows], [(1, 101.25, 1, 100)]
		)

	def test_folio_ledger_dates(self):
		self.stay()
		ds = custom_reports.DATASETS["folio_charges"]
		rows = custom_reports._fetch_folio_charges(PROP_A, NIGHTS[0], NIGHTS[0])
		self.assertEqual(ds["date_field"], "posting_date")
		self.assertCountEqual(
			[(str(r.posting_date), str(r.get("stay_date"))) for r in rows],
			[(NIGHTS[0], night) for night in NIGHTS],
		)
		self.assertIn(("stay_date", "Service Night"), [(c["id"], c["label"]) for c in ds["columns"]])
		self.assertEqual(custom_reports._fetch_folio_charges(PROP_A, NIGHTS[1], NIGHTS[1]), [])
