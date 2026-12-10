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

	def test_operational_room_history_predates_inventory_stamp(self):
		doc = self.stay()
		stay = frappe.get_doc("Reservation", doc.reservation)
		# As in eval t363, historical stays establish that an imported room was in use.
		end = getdate(CLOSE)
		start = add_days(end, -30)
		make_reservation(
			PROP_A,
			stay.room_type,
			add_days(start, -5),
			add_days(start, -2),
			status="Checked Out",
			room=stay.room,
		)
		frappe.db.set_value("Room", stay.room, "inventory_from_date", end)
		frappe.get_doc(
			dict(
				doctype="Room Block",
				property=PROP_A,
				room=stay.room,
				reason="Maintenance",
				from_date=add_days(start, 2),
				to_date=add_days(start, 5),
				block_status="Active",
			)
		).insert()
		row = rooms._compute_insights(PROP_A, 30, end, True)["rooms"][0]
		self.assertEqual(
			(row["out_of_service_nights"], row["sellable_nights"], row["occupancy_pct"]),
			(3, 27, round(300 / 27, 1)),
		)

	def test_desk_discount_with_order_reference(self):
		doc = self.stay()
		self.line(doc, "Discount", -8, NIGHTS[0], description="Desk correction (ORD-123)")
		audit = audit_report._period(PROP_A, "Day", NIGHTS[0], NIGHTS[0], 1)
		self.assertEqual(audit["allowances"], -8)
		self.assertEqual(books._revenue(PROP_A, NIGHTS[0], NIGHTS[0])["allowances"], audit["allowances"])

	def test_performance_before_and_after_move(self):
		from kamra.savings import log_action

		doc = self.stay()
		stay = frappe.get_doc("Reservation", doc.reservation)
		old = stay.room
		new = make_room(PROP_A, stay.room_type, "102")
		frappe.db.set_value("Reservation", stay.name, "room", new)
		log_action(
			"room_move",
			"Reservation",
			stay.name,
			PROP_A,
			before_snapshot={"room": old, "assignment_since": NIGHTS[0]},
			after_snapshot={"room": new, "effective_date": NIGHTS[1]},
			strict=True,
		)
		for day, expected in zip(NIGHTS, (old, new, new), strict=True):
			with self.subTest(day=day):
				rows = rooms._compute_insights(PROP_A, 1, getdate(add_days(day, 1)), True)["rooms"]
				self.assertEqual(
					[(r["room"], r["nights"], r["revenue"]) for r in rows if r["nights"] or r["revenue"]],
					[(expected, 1, 101.25)],
				)

	def test_closed_outage_without_identified_room(self):
		self.stay()
		make_room(PROP_A, make_room_type(PROP_A), "102")
		frappe.db.set_value("Property", PROP_A, "business_date", CLOSE)
		frappe.get_doc(
			dict(
				doctype="Night Audit Run",
				property=PROP_A,
				business_date=NIGHTS[0],
				status="Completed",
				report_pack=frappe.as_json({"room_status": {"out_of_order": 1, "out_of_service": 0}}),
			)
		).insert()
		report = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
		unassigned = report["summary"].get("unattributed_ooo_nights", 0)
		self.assertEqual(sum(r["sellable_nights"] for r in report["rooms"]) - unassigned, 1)
		self.assertEqual(report["summary"]["occupancy_pct"], 100)

	def test_pack_and_comparison_weight_sellable_nights(self):
		self.stay()
		extra = make_room(PROP_A, make_room_type(PROP_A), "102")
		frappe.db.set_value("Room", extra, "inventory_from_date", NIGHTS[1])
		report = custom_reports._run_dataset(
			PROP_A,
			"occupancy_by_day",
			NIGHTS[0],
			NIGHTS[1],
			columns=["occupancy_pct", "revpar"],
			compare=True,
		)
		tiles = {r["label"]: r["value"] for r in custom_reports._pack_kpis([report])}
		comp = {r["metric"]: r["this_period"] for r in report["comparison"]["rows"]}
		self.assertEqual(tiles, {"Occ %": 66.7, "RevPAR": 67.5})
		self.assertEqual(comp, tiles)

	def test_contribution_distributes_commission_in_minor_units(self):
		doc = self.stay()
		for commission, expected in ((10, [3.34, 3.33, 3.33]), (30, [15, 15, 0])):
			if commission == 30:
				self.line(doc, "Room", -101.25, NIGHTS[2], CLOSE, reversal_of=doc.charges[2].name)
			frappe.db.set_value("Reservation", doc.reservation, "commission_amount", commission)
			with self.subTest(commission=commission):
				daily = [
					sum(r.commission for r in custom_reports._fetch_contribution(PROP_A, d, d))
					for d in NIGHTS
				]
				self.assertEqual(daily, expected)
				self.assertEqual(
					custom_reports._fetch_contribution(PROP_A, NIGHTS[0], CLOSE)[0].commission, commission
				)

	def test_shared_room_night_has_one_source_owner(self):
		doc = self.stay()
		stay = frappe.get_doc("Reservation", doc.reservation)
		room2 = make_room(PROP_A, stay.room_type, "102")
		other = make_reservation(PROP_A, stay.room_type, NIGHTS[0], CLOSE, status="Checked In", room=room2)
		frappe.db.set_value("Reservation", other.name, "source", "OTA")
		frappe.db.set_value("Folio Charge", doc.charges[0].name, "share_room", stay.room)
		self.line(
			frappe.get_doc("Folio", guest_folio(other.name)), "Room", 30, NIGHTS[0], share_room=stay.room
		)
		rows = custom_reports._fetch_contribution(PROP_A, NIGHTS[0], NIGHTS[0])
		self.assertEqual(len(rows), 2)
		self.assertEqual(sum(r.revenue for r in rows), 131.25)
		self.assertEqual(sum(r.room_nights for r in rows), 1)

	def test_history_excludes_contra_and_preserves_posted_zero(self):
		doc = self.stay()
		room = frappe.db.get_value("Reservation", doc.reservation, "room")
		originals = list(doc.charges)
		self.line(doc, "Room", -9, NIGHTS[0], transaction_code="9100")
		with self.subTest(stage="allowance"):
			self.assertEqual(rooms.room_history(room)["stays"][0]["revenue"], 303.75)
		for row in originals:
			self.line(doc, "Room", -101.25, row.stay_date, CLOSE, reversal_of=row.name)
		stay = rooms.room_history(room)["stays"][0]
		self.assertEqual((stay["revenue"], stay["revenue_source"]), (0, "posted"))

	def test_opening_code_carries_no_billed_tax(self):
		doc = self.stay()
		self.line(doc, "Misc", 100, NIGHTS[0], transaction_code="8900", gst_amount=5)
		self.assertEqual(books.tax_collected(PROP_A, NIGHTS[0], NIGHTS[0]), 6)

	def test_summary_counts_only_occupancy_in_canonical_inventory(self):
		self.stay()
		rt = make_room_type(PROP_A)
		early = make_room(PROP_A, rt, "102")
		make_reservation(PROP_A, rt, NIGHTS[0], CLOSE, status="Checked In", room=early)
		frappe.db.set_value("Room", early, "inventory_from_date", NIGHTS[1])
		for spare in (False, True):
			if spare:
				make_room(PROP_A, rt, "103")
			with self.subTest(spare=spare):
				report = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
				sellable = room_supply.supply(PROP_A, NIGHTS[0], NIGHTS[0])["sellable"]
				self.assertEqual(sum(r["nights"] for r in report["rooms"]), 2)
				self.assertEqual(report["summary"]["pre_inventory_sellable_nights"], 1)
				self.assertEqual(report["summary"]["sellable_nights"], sellable)
				self.assertEqual(report["summary"]["occupancy_pct"], 100 / sellable)

	def test_shared_source_uses_frozen_lead_after_primary_changes(self):
		doc = self.stay()
		stay = frappe.get_doc("Reservation", doc.reservation)
		other = make_reservation(
			PROP_A,
			stay.room_type,
			NIGHTS[0],
			CLOSE,
			status="Checked In",
			room=make_room(PROP_A, stay.room_type, "102"),
		)
		# Give the later reservation the frozen lead, so sorting by stay alone cannot pass.
		legacy, lead = sorted((stay.name, other.name))
		frappe.db.set_value("Reservation", lead, "source", "Manual")
		frappe.db.set_value("Reservation", legacy, "source", "OTA")
		other_doc = frappe.get_doc("Folio", guest_folio(other.name))
		for night, row in zip(NIGHTS[:2], doc.charges[:2], strict=True):
			markers = {
				"share_room": stay.room,
				"share_snapshot": frappe.as_json({"lead": lead}) if night == NIGHTS[0] else None,
			}
			frappe.db.set_value("Folio Charge", row.name, markers)
			self.line(other_doc, "Room", 30, night, **markers)
		for primary in (lead, legacy):
			for name in (lead, legacy):
				frappe.db.set_value("Reservation", name, "is_share_primary", int(name == primary))
			for day, owner in ((NIGHTS[0], "Manual"), (NIGHTS[1], "OTA")):
				with self.subTest(primary=primary, day=day):
					rows = custom_reports._fetch_contribution(PROP_A, day, day)
					self.assertEqual(
						{r.label: r.room_nights for r in rows},
						{"Manual": int(owner == "Manual"), "OTA": int(owner == "OTA")},
					)

	def test_daily_revpax_matches_one_day_period_at_currency_precision(self):
		self.stay()
		report = custom_reports._run_dataset(
			PROP_A, "occupancy_by_day", NIGHTS[0], NIGHTS[0], columns=["revpax"], compare=True
		)
		self.assertEqual(report["comparison"]["rows"][0]["this_period"], 50.63)
		self.assertEqual(report["rows"][0]["revpax"], 50.63)

	def test_custom_and_room_insights_occupancy_share_inventory_dates(self):
		self.stay()
		rt = make_room_type(PROP_A)
		early = make_room(PROP_A, rt, "102")
		stay = make_reservation(PROP_A, rt, NIGHTS[0], CLOSE, status="Checked In", room=early)
		self.line(frappe.get_doc("Folio", guest_folio(stay.name)), "Room", 30, NIGHTS[0])
		frappe.db.set_value("Room", early, "inventory_from_date", NIGHTS[1])
		for spare, expected in ((False, 100), (True, 50)):
			if spare:
				vacant = make_room(PROP_A, rt, "103")
				frappe.db.set_value("Room", vacant, "inventory_from_date", NIGHTS[0])
			for open_day in NIGHTS[:2]:
				frappe.db.set_value("Property", PROP_A, "business_date", open_day)
				with self.subTest(spare=spare, open_day=open_day):
					insights = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), False)
					row = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[0], NIGHTS[0])[0]
					self.assertEqual(insights["summary"]["occupancy_pct"], expected)
					self.assertEqual((row["rooms_occupied"], row["occupancy_pct"]), (1, expected))
					self.assertEqual(row["room_revenue"], 131.25)

	def test_due_out_occupancy_survives_future_room_opening(self):
		make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "101")
		make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], room=room, status="Checked In")
		frappe.db.set_value("Property", PROP_A, "business_date", NIGHTS[1])

		def occupancy():
			row = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[1], NIGHTS[1])[0]
			return row["rooms_occupied"], row["available_rooms"], row["occupancy_pct"]

		self.assertEqual(occupancy(), (1, 1, 100))
		vacant = make_room(PROP_A, rt, "102")
		frappe.db.set_value("Room", vacant, "inventory_from_date", CLOSE)
		self.assertEqual(occupancy(), (1, 1, 100))

	def full_rate_each_stays(self):
		from kamra import shares

		make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
		rt = make_room_type(PROP_A)
		stays = [
			make_reservation(PROP_A, rt, NIGHTS[0], CLOSE, room=make_room(PROP_A, rt, number))
			for number in ("101", "102")
		]
		secondary, primary = sorted(stays, key=lambda stay: stay.name)
		shares.combine_into_share(primary.name, secondary.name)
		shares.update_share_rate_mode(primary.name, "Full Rate Each")
		for stay, source in ((primary, "Manual"), (secondary, "OTA")):
			stay.reload()
			stay.source = source
			stay.status = "Checked In"
			stay.save()
		return secondary, primary

	def test_secondary_only_posting_credits_the_frozen_owner(self):
		from kamra import folio

		secondary, primary = self.full_rate_each_stays()
		self.assertTrue(folio.post_room_night(secondary.reload(), NIGHTS[0]))
		charge = frappe.db.get_value(
			"Folio Charge",
			{"reservation": secondary.name, "charge_type": "Room"},
			["amount", "share_snapshot"],
			as_dict=True,
		)
		self.assertEqual(frappe.parse_json(charge.share_snapshot)["room_night_owner"], primary.name)
		self.assertGreater(charge.amount, 0)
		rows = custom_reports._fetch_contribution(PROP_A, NIGHTS[0], NIGHTS[0])
		self.assertEqual(
			{r.label: (r.room_nights, r.revenue, r.bookings) for r in rows},
			{"Manual": (1, 0, 0), "OTA": (0, charge.amount, 1)},
		)

	def test_full_rate_each_uses_posted_primary_for_shared_night(self):
		from kamra import folio

		secondary, primary = self.full_rate_each_stays()
		# The secondary posts first and the primary reuses that frozen allocation.
		for stay in (secondary, primary):
			self.assertTrue(folio.post_room_night(stay.reload(), NIGHTS[0]))
			row = frappe.db.get_value(
				"Folio Charge",
				{"reservation": stay.name, "charge_type": "Room"},
				["amount", "share_snapshot"],
				as_dict=True,
			)
			self.assertGreater(row.amount, 0)
			self.assertEqual(frappe.parse_json(row.share_snapshot)["lead"], stay.name)
		for current in (primary, secondary):
			for stay in (secondary, primary):
				frappe.db.set_value(
					"Reservation", stay.name, "is_share_primary", int(stay.name == current.name)
				)
			with self.subTest(current=current.name):
				rows = custom_reports._fetch_contribution(PROP_A, NIGHTS[0], NIGHTS[0])
				self.assertEqual({r.label: r.room_nights for r in rows}, {"Manual": 1, "OTA": 0})

	def _log_room_move(self, reservation, before_room, after_room, effective_date=None):
		after = {"room": after_room}
		if effective_date is not None:
			after["effective_date"] = effective_date
		doc = frappe.get_doc(
			{
				"doctype": "Agent Action Log",
				"property": PROP_A,
				"action_type": "room_move",
				"reference_doctype": "Reservation",
				"reference_name": reservation,
				"before_snapshot": frappe.as_json({"room": before_room}),
				"after_snapshot": frappe.as_json(after),
			}
		)
		doc.db_insert()

	def test_custom_occupancy_keeps_blank_room_and_unreplayable_moved_stays(self):
		for case in ("blank_room", "moved_then_different_room", "dateless_move_log"):
			with self.subTest(case=case):
				self.tearDown()
				self.setUp()
				make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
				rt = make_room_type(PROP_A)
				r1, r2, r3 = (make_room(PROP_A, rt, n) for n in ("101", "102", "103"))
				for room in (r1, r2, r3):
					frappe.db.set_value("Room", room, "inventory_from_date", NIGHTS[0])
				stay_room = "" if case == "blank_room" else (r3 if case == "moved_then_different_room" else r2)
				res = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r1)
				frappe.db.set_value("Reservation", res.name, "room", stay_room)
				if case == "moved_then_different_room":
					self._log_room_move(res.name, r1, r2, effective_date=NIGHTS[0])
				elif case == "dateless_move_log":
					self._log_room_move(res.name, r1, r2, effective_date=None)

				open_row = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[0], NIGHTS[0])[0]
				self.assertEqual((open_row["rooms_occupied"], open_row["occupancy_pct"]), (1, 33.3))

				self.line(frappe.get_doc("Folio", guest_folio(res.name)), "Room", 1000, NIGHTS[0])
				frappe.db.set_value("Property", PROP_A, "business_date", NIGHTS[1])
				later = make_room(PROP_A, rt, "104")
				frappe.db.set_value("Room", later, "inventory_from_date", NIGHTS[1])
				closed_row = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[0], NIGHTS[0])[0]
				self.assertEqual((closed_row["rooms_occupied"], closed_row["occupancy_pct"]), (1, 33.3))

	def test_room_insights_preserves_unreplayable_moved_and_unattributed_stays(self):
		for case in ("moved_then_different_room", "dateless_move_log", "blank_room"):
			with self.subTest(case=case):
				self.tearDown()
				self.setUp()
				make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
				rt = make_room_type(PROP_A)
				r1, r2, r3 = (make_room(PROP_A, rt, n) for n in ("101", "102", "103"))
				for room in (r1, r2, r3):
					frappe.db.set_value("Room", room, "inventory_from_date", NIGHTS[0])
				stay_room = "" if case == "blank_room" else (r3 if case == "moved_then_different_room" else r2)
				res = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r1)
				frappe.db.set_value("Reservation", res.name, "room", stay_room)
				if case == "moved_then_different_room":
					self._log_room_move(res.name, r1, r2, effective_date=NIGHTS[0])
				elif case == "dateless_move_log":
					self._log_room_move(res.name, r1, r2, effective_date=None)
				self.line(frappe.get_doc("Folio", guest_folio(res.name)), "Room", 1000, NIGHTS[0])
				frappe.db.set_value("Property", PROP_A, "business_date", NIGHTS[1])

				insights = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
				earned = revenue_basis.room_revenue(PROP_A, NIGHTS[0], NIGHTS[0])["earned"]
				self.assertEqual(earned, 1000.0)
				self.assertEqual(insights["summary"]["room_nights"], 1)
				self.assertEqual(insights["summary"]["occupancy_pct"], 33.3)
				self.assertEqual(insights["summary"]["revenue"], earned)
				if case == "blank_room":
					self.assertEqual(insights["summary"]["unattributed_nights"], 1)
					self.assertEqual(insights["summary"]["unattributed_revenue"], 1000.0)
				else:
					by_room = {row["room"]: row for row in insights["rooms"]}
					self.assertEqual((by_room[stay_room]["nights"], by_room[stay_room]["revenue"]), (1, 1000.0))

	def test_room_insights_excludes_pre_inventory_imported_stays_without_room(self):
		"""P1-1: Imported past Checked Out stays with no room before rooms existed must not inflate occupancy."""
		from kamra import migrate

		make_property(PROP_A, business_date="2026-12-20", currency="USD")
		rt = make_room_type(PROP_A, "STD", base_price=100)
		rt_name = frappe.db.get_value("Room Type", rt, "room_type_name")
		for num in ("101", "102", "103", "104"):
			room = make_room(PROP_A, rt, num)
			frappe.db.set_value("Room", room, "inventory_from_date", "2026-12-15")

		# Import 10 five-night past Checked Out stays (50 room nights) with no room assigned, before 2026-12-15.
		rows = [
			"Guest Name,Mobile No,Room Type,Arrival Date,Departure Date,Adult,Child,Total Amount,Reservation Status,Business Source"
		]
		for i in range(10):
			rows.append(
				f"Imported Guest {i},+256700100{i:03d},{rt_name},2026-12-01,2026-12-06,1,0,500,Checked Out,Direct"
			)
		result = migrate.run_import(PROP_A, "\n".join(rows) + "\n", "auto")
		self.assertEqual(result["created"], 10, result)
		self.assertEqual(result["errors"], [], result)

		insights = rooms._compute_insights(PROP_A, 30, getdate("2026-12-20"), True)
		self.assertEqual(insights["summary"]["occupancy_pct"], 0.0)

	def test_room_insights_caps_staggered_setup_roomless_imports_by_daily_inventory(self):
		"""R7 P2-1: One early room plus later rooms and roomless past imports must not exceed daily inventory."""
		from kamra import migrate

		make_property(PROP_A, business_date="2026-12-18", currency="USD")
		rt = make_room_type(PROP_A, "STD", base_price=100)
		rt_name = frappe.db.get_value("Room Type", rt, "room_type_name")
		first = make_room(PROP_A, rt, "101")
		frappe.db.set_value("Room", first, "inventory_from_date", "2026-12-10")
		for idx in range(2, 21):
			room = make_room(PROP_A, rt, f"{100 + idx}")
			frappe.db.set_value("Room", room, "inventory_from_date", "2026-12-17")

		rows = [
			"Guest Name,Mobile No,Room Type,Arrival Date,Departure Date,Adult,Child,Total Amount,Reservation Status,Business Source"
		]
		for i in range(12):
			rows.append(
				f"Staggered Guest {i},+256700200{i:03d},{rt_name},2026-12-10,2026-12-17,1,0,700,Checked Out,Direct"
			)
		result = migrate.run_import(PROP_A, "\n".join(rows) + "\n", "auto")
		self.assertEqual(result["created"], 12, result)
		self.assertEqual(result["errors"], [], result)

		ins7 = rooms._compute_insights(PROP_A, 7, getdate("2026-12-18"), True)
		ins30 = rooms._compute_insights(PROP_A, 30, getdate("2026-12-18"), True)
		# 7-day window (Dec 11..17): 6*1 + 1*20 = 26 sellable nights; 6 occupied capped at 1/day -> 23.1% (never 276.9%).
		# 30-day window (Nov 18..Dec 17): 7*1 + 1*20 = 27 sellable nights; 7 occupied capped at 1/day -> 25.9% (never 311.1%).
		self.assertEqual(ins7["summary"]["occupancy_pct"], 23.1)
		self.assertEqual(ins30["summary"]["occupancy_pct"], 25.9)

	def test_room_insights_unreplayable_sharer_does_not_double_count_before_audit(self):
		"""R7 P3-1: A moved stay combined into a share must not double-count alongside a sharer with a known room."""
		make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
		rt = make_room_type(PROP_A)
		r1, r2, r3 = (make_room(PROP_A, rt, n) for n in ("101", "102", "103"))
		for room in (r1, r2, r3):
			frappe.db.set_value("Room", room, "inventory_from_date", NIGHTS[0])
		primary = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r2)
		sharer = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r1)
		frappe.db.set_value("Reservation", primary.name, {"share_group_id": "SG-R7", "is_share_primary": 1})
		frappe.db.set_value("Reservation", sharer.name, {"share_group_id": "SG-R7", "is_share_primary": 0, "room": r2})
		self._log_room_move(sharer.name, r1, r2, effective_date=None)

		insights = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
		self.assertEqual(insights["summary"]["room_nights"], 1)
		self.assertEqual(insights["summary"]["occupancy_pct"], 33.3)

	def test_custom_occupancy_unreplayable_move_collision_and_later_room(self):
		"""P2-1 / R7 P3-2: Unreplayable moves must not merge or drop stays (tested standalone without cancelling charges)."""
		make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
		rt = make_room_type(PROP_A)
		r1, r2, r3 = (make_room(PROP_A, rt, n) for n in ("101", "102", "103"))
		for room in (r1, r2, r3):
			frappe.db.set_value("Room", room, "inventory_from_date", NIGHTS[0])
		stay_a = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r2)
		stay_b = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r1)
		self.line(frappe.get_doc("Folio", guest_folio(stay_a.name)), "Room", 1000, NIGHTS[0])
		self.line(frappe.get_doc("Folio", guest_folio(stay_b.name)), "Room", 1000, NIGHTS[0])
		frappe.db.set_value("Reservation", stay_b.name, "room", r2)
		self._log_room_move(stay_b.name, r1, r2, effective_date=None)

		frappe.db.set_value("Property", PROP_A, "business_date", NIGHTS[1])
		later = make_room(PROP_A, rt, "104")
		frappe.db.set_value("Room", later, "inventory_from_date", NIGHTS[1])

		closed_row = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[0], NIGHTS[0])[0]
		self.assertEqual((closed_row["rooms_occupied"], closed_row["occupancy_pct"]), (2, 66.7))

		frappe.db.set_value("Reservation", stay_b.name, "room", later)
		closed_row_later = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[0], NIGHTS[0])[0]
		self.assertEqual((closed_row_later["rooms_occupied"], closed_row_later["occupancy_pct"]), (2, 66.7))

	def test_custom_occupancy_skips_unattributed_room_charge_and_pre_inventory_nights(self):
		"""R7 P3-2: Manual master-bill Room charge and pre-inventory unattributed/unreplayable nights are skipped."""
		make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
		rt = make_room_type(PROP_A)
		r1, r2 = (make_room(PROP_A, rt, n) for n in ("101", "102"))
		frappe.db.set_value("Room", r1, "inventory_from_date", NIGHTS[0])
		frappe.db.set_value("Room", r2, "inventory_from_date", NIGHTS[1])

		# Pre-inventory roomless stay & pre-inventory unreplayable move (night before r1 opened on NIGHTS[0])
		pre_night = str(add_days(getdate(NIGHTS[0]), -1))
		pre_roomless = make_reservation(PROP_A, rt, pre_night, NIGHTS[0], status="Checked In", room=r1)
		self.line(frappe.get_doc("Folio", guest_folio(pre_roomless.name)), "Room", 500, pre_night)
		frappe.db.set_value("Reservation", pre_roomless.name, {"room": "", "status": "Checked Out"})
		pre_moved = make_reservation(PROP_A, rt, pre_night, NIGHTS[0], status="Checked In", room=r1)
		self.line(frappe.get_doc("Folio", guest_folio(pre_moved.name)), "Room", 500, pre_night)
		self._log_room_move(pre_moved.name, r1, r2, effective_date=None)
		frappe.db.set_value("Reservation", pre_moved.name, {"room": r2, "status": "Checked Out"})

		stay_a = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r1)
		self.line(frappe.get_doc("Folio", guest_folio(stay_a.name)), "Room", 1000, NIGHTS[0])
		master = frappe.get_doc({
			"doctype": "Folio", "property": PROP_A, "folio_type": "Group", "status": "Open",
		}).insert(ignore_permissions=True)
		master.append("charges", {
			"posting_date": NIGHTS[0], "stay_date": NIGHTS[0], "charge_type": "Room",
			"description": "Unattributed room fee", "qty": 1, "rate": 250, "amount": 250,
			"gst_rate": 0, "auto_posted": 0,
		})
		master.save(ignore_permissions=True)

		frappe.db.set_value("Property", PROP_A, "business_date", NIGHTS[1])
		closed_row = custom_reports._fetch_occupancy_by_day(PROP_A, NIGHTS[0], NIGHTS[0])[0]
		self.assertEqual((closed_row["rooms_occupied"], closed_row["occupancy_pct"]), (1, 100.0))

		pre_row = custom_reports._fetch_occupancy_by_day(PROP_A, pre_night, pre_night)[0]
		self.assertEqual((pre_row["rooms_occupied"], pre_row["occupancy_pct"]), (0, 0.0))
		ins = rooms._compute_insights(PROP_A, 2, getdate(NIGHTS[1]), True)
		self.assertEqual(ins["summary"]["occupancy_pct"], 100.0)

	def test_room_insights_unreplayable_move_collision_and_later_room(self):
		"""P2-2: Room Insights keeps property room_nights and occupancy when unreplayable move collides or moves to newer room."""
		# P2-2a: collision with another guest in destination room r2
		make_property(PROP_A, business_date=NIGHTS[0], currency="USD")
		rt = make_room_type(PROP_A)
		r1, r2, r3 = (make_room(PROP_A, rt, n) for n in ("101", "102", "103"))
		for room in (r1, r2, r3):
			frappe.db.set_value("Room", room, "inventory_from_date", NIGHTS[0])
		stay_a = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r2)
		stay_b = make_reservation(PROP_A, rt, NIGHTS[0], NIGHTS[1], status="Checked In", room=r1)
		self.line(frappe.get_doc("Folio", guest_folio(stay_a.name)), "Room", 1000, NIGHTS[0])
		self.line(frappe.get_doc("Folio", guest_folio(stay_b.name)), "Room", 1000, NIGHTS[0])
		frappe.db.set_value("Reservation", stay_b.name, "room", r2)
		self._log_room_move(stay_b.name, r1, r2, effective_date=None)
		frappe.db.set_value("Property", PROP_A, "business_date", NIGHTS[1])

		ins_collision = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
		self.assertEqual(ins_collision["summary"]["room_nights"], 2)
		self.assertEqual(ins_collision["summary"]["occupancy_pct"], 66.7)
		self.assertEqual(ins_collision["summary"]["revenue"], 2000.0)

		# P2-2b: unreplayable move into a newly opened room (inventory_from_date > NIGHTS[0])
		later = make_room(PROP_A, rt, "104")
		frappe.db.set_value("Room", later, "inventory_from_date", NIGHTS[1])
		frappe.db.set_value("Reservation", stay_b.name, "room", later)
		ins_later = rooms._compute_insights(PROP_A, 1, getdate(NIGHTS[1]), True)
		self.assertEqual(ins_later["summary"]["room_nights"], 2)
		self.assertEqual(ins_later["summary"]["occupancy_pct"], 66.7)
		self.assertEqual(ins_later["summary"]["revenue"], 2000.0)
