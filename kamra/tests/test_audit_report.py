"""The night audit report: day, month to date and year to date; food and
beverage apart; each outlet; banquets; balances brought and carried forward.
"""

from __future__ import annotations

import frappe

from unittest.mock import patch

from kamra import audit_pack_details, audit_report, pos
from kamra import folio as folio_mod
from kamra.tests import test_folio_leaks as leaks
from kamra.tests.test_payment_rate_window import BookRateFixture
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class AuditReportTestCase(BookRateFixture, AuditTestCase):
	properties = (PROP_A,)
	outlet = leaks.FolioLeaksTestCase.outlet

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from kamra.tests.bridge_fields import ensure_bridge_field
		ensure_bridge_field("Folio Charge", "source_ref")

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "101")
		make_room(PROP_A, self.rt, "102")

	def _legacy_banquet_receipt(self, booking, folio):
		from kamra.savings import log_action
		log_action("banquet_billed", "Venue Booking", booking.name, PROP_A,
		           rationale=f"1 line(s) of Test function posted to {folio}")

	def test_manual_event_prefix_is_room_revenue(self):
		from kamra import api, room_statistics
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Room", "EVT-group room", 100, gst_rate=0)
		booking = self._venue_booking()
		booking.db_set({"folio": folio, "posted_to_folio": 1, "taxable_amount": 700})
		api.add_folio_charge(folio, "Room", f"{booking.name} · Hall", 700, gst_rate=0)
		self._legacy_banquet_receipt(booking, folio)
		from kamra.patches.v48.backfill_venue_booking_on_charges import execute
		execute()
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertEqual(day["banquets"], 700)
		for figures in (room_statistics.posted_rooms(PROP_A, TODAY, TODAY),
		                day):
			self.assertEqual((figures["rooms_sold"], figures["room_revenue"]), (1, 100))

	def test_unposted_venue_name_on_manual_room_charge(self):
		from kamra import api, room_statistics
		_, folio = self._daily_folio()
		booking = self._venue_booking()
		api.add_folio_charge(folio, "Room", f"{booking.name} · Group", 100, gst_rate=0)
		for figures in (room_statistics.posted_rooms(PROP_A, TODAY, TODAY),
		                audit_report.build(PROP_A, TODAY)["periods"][0]):
			self.assertEqual((figures["rooms_sold"], figures["room_revenue"]), (1, 100))

	def test_new_room_moved_to_earlier_open_day(self):
		target = make_property("UT R26 Room Move", business_date=d(-1))
		room = frappe.get_doc("Room", self.room)
		room.property = target
		room.save()
		self.assertEqual(audit_report._room_nights(target, d(-1), d(-1)), 1)
		self.assertEqual(str(room.inventory_from_date), d(-1))

	def test_reactivating_released_block_after_close(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		block = api.create_room_block(PROP_A, self.room, TODAY, d(3), "Maintenance")["name"]
		api.release_room_block(block)
		advance_business_date(PROP_A)
		doc = frappe.get_doc("Room Block", block)
		doc.block_status = "Active"
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertEqual(day["room_summary"]["available_sellable"], 2)

	def test_first_legacy_status_change_keeps_creation_cutoff(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		stay = make_reservation(PROP_A, self.rt, TODAY, d(2))
		frappe.db.set_value("Reservation", stay.name, {"creation": d(1), "audit_status_history": None})
		advance_business_date(PROP_A)
		def confirmed():
			return audit_report.build(PROP_A, TODAY)["periods"][0]["room_summary"]["reservations_confirmed"]
		self.assertEqual(confirmed(), 0)
		api.cancel_reservation(stay.name, waive_fee=1)
		self.assertEqual(confirmed(), 0)

	def test_transfer_participants_cannot_merge(self):
		from kamra import api
		src, dst, third, first, _, _ = self._transfer_with_destination_snapshot()
		for participant in (src, dst):
			for old, new in ((participant, third), (third, participant)):
				with self.subTest(old=old, new=new):
					frappe.db.savepoint("before_merge")
					try:
						with self.assertRaisesRegex(frappe.ValidationError, "transfer"):
							frappe.rename_doc("Folio", old, new, merge=True)
						self.assertTrue(frappe.db.exists("Folio", old))
						replay = api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="K1")
						self.assertEqual(replay["idempotent_replay"], 1)
					finally:
						frappe.db.rollback(save_point="before_merge")

	def test_legacy_zero_transfer_with_route_delimiters(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute
		stay, src = self._daily_folio()
		dst = folio_mod.open_window(stay.name, window_no=2)
		first = self._append_transfer_line(src, 0)
		args = {"to_folio": dst, "idempotency_key": "zero", "reason": "Desk: correction"}
		result = api.transfer_folio_charges(src, [first], **args)
		child, = frappe.get_doc("Folio", dst).charges
		self._clear_legacy_transfer_fields(src, dst, first, child.name, old_key="zero")
		frappe.db.set_value("Agent Action Log", {"reference_name": dst, "transfer_group_key": "zero"},
		                    {"transfer_group_key": None, "after_snapshot": None})
		self.assertEqual(api.transfer_folio_charges(src, [first], **args), dict(result, idempotent_replay=1))
		src = frappe.rename_doc("Folio", src, src + ": Desk")
		dst = frappe.rename_doc("Folio", dst, dst + ": Cash")
		args["to_folio"] = dst
		for migrated in (False, True):
			if migrated:
				execute()
				execute()
			with self.subTest(migrated=migrated):
				self.assertEqual(api.transfer_folio_charges(src, [first], **args),
				                 dict(result, to_folio=dst, idempotent_replay=1))

	def test_inventory_and_transfer_validation_translations(self):
		import csv
		from pathlib import Path
		messages = ("A room with historical inventory cannot change property.",
		            "Folios with charge transfer history cannot be merged.",
		            "Create a new room block after the release date.")
		for lang in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			with self.subTest(lang=lang):
				path = Path(frappe.get_app_path("kamra", "translations", lang + ".csv"))
				with path.open(encoding="utf-8-sig", newline="") as stream:
					catalog = {row[0]: row[1] for row in csv.reader(stream) if len(row) >= 2}
				for message in messages:
					self.assertTrue(catalog.get(message), message)

	def test_room_property_move_preserves_prior_inventory(self):
		from kamra.business_date import advance_business_date
		target = make_property("UT R25 Property B", business_date=d(1))
		advance_business_date(PROP_A)
		def supply():
			return [audit_report._room_nights(prop, TODAY, TODAY) for prop in (PROP_A, target)]
		before = supply()
		room = frappe.get_doc("Room", self.room)
		room.property = target
		with self.assertRaises(frappe.ValidationError):
			room.save()
		self.assertEqual(supply(), before)

	def _check_renamed_transfer(self, rename, conflict):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute
		src, dst, third, first, second, child = self._transfer_with_destination_snapshot()
		if conflict:
			row = child.as_dict()
			row.update({"parent": third, "transfer_origin": frappe.as_json({"folio": src, "charge": second})})
			frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": third,
			                "data": frappe.as_json({"removed": [["charges", row]]})}).db_insert()
		if rename in ("source", "both"):
			src = frappe.rename_doc("Folio", src, src + "-renamed")
		if rename in ("destination", "both"):
			dst = frappe.rename_doc("Folio", dst, dst + "-renamed")
		for stage in ("live", "backfilled", "pruned"):
			if stage == "backfilled":
				execute()
				execute()
			elif stage == "pruned":
				frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [src, dst, third])})
				frappe.db.delete("Agent Action Log", {"reference_name": dst, "transfer_group_key": "K1"})
			with self.subTest(stage=stage):
				if conflict:
					with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
						api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="K1")
				else:
					result = api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="K1")
					self.assertEqual(result, {"ok": True, "moved": 1, "to_folio": dst, "idempotent_replay": 1})

	def test_rename_source_replay(self):
		self._check_renamed_transfer("source", False)

	def test_rename_source_conflict(self):
		self._check_renamed_transfer("source", True)

	def test_rename_destination_replay(self):
		self._check_renamed_transfer("destination", False)

	def test_rename_destination_conflict(self):
		self._check_renamed_transfer("destination", True)

	def test_rename_both_replay(self):
		self._check_renamed_transfer("both", False)

	def test_rename_both_conflict(self):
		self._check_renamed_transfer("both", True)

	def test_standalone_has_no_warning(self):
		with patch("kamra.erp_books.erp_pos_url", return_value=None), patch.object(
			audit_report, "_local_outlets", wraps=audit_report._local_outlets
		) as local:
			self.assertIsNone(audit_report._outlet_data(PROP_A, TODAY, TODAY).get("outlet_warning"))
			local.assert_called_once()

	def _daily_folio(self):
		from kamra.tests.audit_fixtures import guest_folio
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In", room=self.room)
		return res, guest_folio(res.name)

	def test_pms_sales_by_type(self):
		from kamra import api
		res, folio = self._daily_folio()
		booking = self._venue_booking()
		booking.db_set({"folio": folio, "posted_to_folio": 1})
		for kind, label in (("Room", "Night"), ("Laundry", "Desk"), ("Laundry", f"{booking.name} · Fee"), ("Laundry", "POS"),
		                    ("Late Checkout", "Late"), ("Early Check-in", "Early")):
			api.add_folio_charge(folio, kind, label, 10, gst_rate=0)
			if label == f"{booking.name} · Fee":
				self._legacy_banquet_receipt(booking, folio)
		frappe.db.set_value("Folio Charge", {"parent": folio, "description": "POS"}, "source_ref", "B")
		from kamra.patches.v48.backfill_venue_booking_on_charges import execute
		execute()
		with patch.object(audit_report, "_outlet_data", return_value={"folio_source_refs": ["B"]}):
			api.add_folio_charge(folio, "Room Levy", "Levy", 2, gst_rate=0)
			frappe.db.set_value("Folio Charge", {"parent": folio, "description": "Night"}, {"gst_amount": 1, "total": 11})
			room, = [r for r in audit_pack_details.pms_sales_by_type(PROP_A, TODAY, TODAY) if r["type"] == "room"]
			self.assertEqual(tuple(room[k] for k in ("net", "vat", "levy", "gross")), (10, 1, 2, 13))
			def amounts():
				return {r["type"]: r["gross"] for r in audit_pack_details.pms_sales_by_type(PROP_A, TODAY, TODAY)}
			self.assertEqual(amounts(), {"room": 13, "incidental": 10, "late_checkout": 10, "early_checkin": 10})
			for status, day_use, category in (("Checked In", 1, "day_use"), ("No Show", 0, "no_show"),
			                                  ("Cancelled", 0, "room")):
				frappe.db.set_value("Reservation", res.name, {"status": status, "is_day_use": day_use})
				self.assertEqual(amounts()[category], 13)

	def test_receipt_detail_fx(self):
		from kamra import api
		_, folio = self._daily_folio()
		self.publish(TODAY, 40, currency="USD")
		api.add_folio_payment(folio, "Cash", 2, currency="USD")
		api.add_folio_payment(folio, "Cash", 5)
		frappe.db.set_value("Folio Payment", {"parent": folio, "amount": 5}, "transfer_group_key", "transfer")
		detail = audit_pack_details.receipt_detail(PROP_A, TODAY)
		row, = detail["receipts"]
		self.assertEqual(tuple(row[k] for k in ("currency", "fx_amount", "exchange_rate", "home_amount")), ("USD", 2, 40, 80))
		self.assertTrue(row["posted_by"])
		self.assertTrue(row["posted_at"])
		self.assertEqual(detail["by_cashier_tender"][0]["home_amount"], 80)
		self.assertEqual(detail["by_tender_currency"][0]["fx_amount"], 2)

	def test_rack_variance(self):
		from kamra import api
		res, folio = self._daily_folio()
		frappe.db.set_value("Reservation Night Rate", {"parent": res.name, "stay_date": TODAY},
		                    {"base_rate": 421005.90, "rate": 272300})
		api.add_folio_charge(folio, "Room", "Night", 272300, gst_rate=0)
		row, = audit_pack_details.room_charges(PROP_A, TODAY)
		self.assertAlmostEqual(row["rack_variance_pct"], -0.3532, places=4)
		self.assertEqual(row["posting_variance"], 0)

		for rack, expected in ((100, -0.20), (0, None)):
			frappe.db.set_value("Reservation Night Rate", {"parent": res.name, "stay_date": TODAY},
			                    {"base_rate": rack, "rate": 80})
			row, = audit_pack_details.room_charges(PROP_A, TODAY)
			self.assertEqual(row["rack_variance_pct"], expected)

	def test_voided_early_checkin_keeps_sales_type(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Early Check-In Fee", 10, gst_rate=0)
		charge = frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Early Check-In Fee"})
		api.void_folio_charge(folio, charge, reason="Waived")
		rows = audit_pack_details.pms_sales_by_type(PROP_A, TODAY, TODAY)
		self.assertEqual({row["type"]: row["net"] for row in rows}, {"early_checkin": 0})

	def test_settlement_room_total_includes_adjustment(self):
		from kamra import api
		res, folio = self._daily_folio()
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)
		doc = frappe.get_doc("Folio", folio)
		doc.append("charges", {"posting_date": TODAY, "stay_date": TODAY, "charge_type": "Rate Adjustment",
		                       "reservation": res.name, "description": "Agreed rate", "qty": 1, "rate": 8, "amount": 8})
		doc.save(ignore_permissions=True)
		frappe.db.set_value("Reservation", res.name, {"status": "Checked Out", "check_out_business_date": TODAY})
		row, = [r for r in audit_pack_details.checked_out_settlements(PROP_A, TODAY) if r.name == folio]
		self.assertEqual(row.room_revenue, 108)
		self.assertEqual((row.room_revenue_base, row.adjustment), (100, 8))

	def _venue_booking(self):
		return frappe.get_doc({"doctype": "Venue Booking", "property": PROP_A,
		                     "status": "Confirmed", "event_date": TODAY}
		                    ).insert(ignore_permissions=True, ignore_mandatory=True)

	def test_the_day_split_by_source(self):
		outlet, dosa, gin = self.outlet()
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		folio_mod.post_remaining_nights(res)
		# a mixed bill paid at the outlet, and liquor charged to the room
		mixed = pos.create_order(outlet, [{"menu_item": dosa, "qty": 2},
		                                  {"menu_item": gin, "qty": 1}],
		                         table_no="T1", order_type="Dine In")
		pos.pay_order(mixed["order"], "Cash")
		room_bill = pos.create_order(outlet, [{"menu_item": gin, "qty": 1}],
		                             room=self.room, order_type="Room Service")
		pos.deliver_order(room_bill["order"])
		vb = self._venue_booking()
		# a function's totals as its quote left them
		vb.db_set({"fnb_spend": 5000, "venue_rental": 2000, "taxable_amount": 7500})
		r = audit_report.build(PROP_A, TODAY)
		day, mtd, ytd = r["periods"]
		self.assertEqual((day["food"], day["beverage"]), (400, 1000))
		self.assertEqual(day["banquets"], 7500)
		self.assertEqual(day["banquet"]["fnb"], 5000)
		bar = next(o for o in day["outlets"] if o["outlet"] == outlet)
		self.assertEqual((bar["bills"], bar["to_rooms"]), (2, 500))
		self.assertGreaterEqual(day["rooms_sold"], 1)
		self.assertGreater(day["room_revenue"], 0)
		# the room-charged gin is on the folio too, but counted once
		self.assertAlmostEqual(day["total_revenue"],
		                       day["room_revenue"] + 1400 + 7500
		                       + day["meal_plan_minibar"] + day["other"], 2)
		for per in (mtd, ytd):
			self.assertGreaterEqual(per["total_revenue"], day["total_revenue"])

	def test_year_starts_in_april_for_india(self):
		from datetime import date
		from kamra.localization import financial_year_start, pack_for
		self.assertEqual(financial_year_start(pack_for(PROP_A), "2027-02-10"), date(2026, 4, 1))
		self.assertEqual(financial_year_start(pack_for(PROP_A), "2026-05-10"), date(2026, 4, 1))

	def test_balances_carry_forward(self):
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		folio_mod.post_remaining_nights(res)
		guest = next(b for b in audit_report.build(PROP_A, TODAY)["balances"]
		             if b["ledger"] == "Guest")
		self.assertAlmostEqual(guest["carried_forward"],
		                       guest["brought_forward"] + guest["debit"] - guest["credit"], 2)
		self.assertGreater(guest["debit"], 0)

	def test_city_ledger_counts_unapplied_company_payments(self):
		acc = frappe.get_doc({"doctype": "City Ledger Account", "property": PROP_A,
		                      "company": "UT Co"}).insert(ignore_permissions=True,
		                                                  ignore_links=True)
		for day, kind, debit, credit in ((d(-1), "Invoice", 1000, 0), (TODAY, "Payment", 0, 400)):
			frappe.get_doc({"doctype": "City Ledger Entry", "account": acc.name,
			                "property": PROP_A, "posting_date": day, "kind": kind,
			                "debit": debit, "credit": credit}).insert(ignore_permissions=True)
		ar = next(b for b in audit_report.build(PROP_A, TODAY)["balances"]
		          if b["ledger"] == "AR")
		# the payment is on no folio yet, but the company owes 400 less
		self.assertEqual((ar["brought_forward"], ar["debit"], ar["credit"], ar["carried_forward"]),
		                 (1000, 0, 400, 600))

	def test_desk_and_banquet_folio_lines_count_once(self):
		from kamra import api
		from kamra.tests.audit_fixtures import ensure_user, guest_folio
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		folio = guest_folio(res.name)
		# F&B typed at the desk (no restaurant bill) counts; a function's line
		# posted to the folio is already in the banquet figures
		api.add_folio_charge(folio, "Food & Beverage", "UT room-service sandwich", 300,
		                     gst_rate=0)
		booking = self._venue_booking()
		booking.db_set({"folio": folio, "posted_to_folio": 1})
		api.add_folio_charge(folio, "Misc", f"{booking.name} · UT stage", 900, gst_rate=0)
		self._legacy_banquet_receipt(booking, folio)
		from kamra.patches.v48.backfill_venue_booking_on_charges import execute
		execute()
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertEqual(day["food"], 300)
		self.assertEqual(day["other"], 0)
		# a Revenue Manager can read it (the ledger step has a narrower gate)
		ensure_user("ut-rm-audit@kamra.local", ["Revenue Manager"])
		frappe.set_user("ut-rm-audit@kamra.local")  # nosemgrep: frappe-setuser -- test fixture
		try:
			self.assertTrue(audit_report.night_audit_report(PROP_A, TODAY)["balances"])
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture

	def test_departments_list_minor_departments_apart(self):
		from kamra import api
		from kamra.tests.audit_fixtures import guest_folio
		outlet, dosa, _gin = self.outlet()
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		folio_mod.post_remaining_nights(res)
		folio = guest_folio(res.name)
		api.add_folio_charge(folio, "Laundry", "UT shirts", 200, gst_rate=0)
		api.add_folio_charge(folio, "Spa", "UT massage", 300, gst_rate=0)
		bill = pos.create_order(outlet, [{"menu_item": dosa, "qty": 2}],
		                        table_no="T1", order_type="Dine In")
		pos.pay_order(bill["order"], "Cash")
		rows = {r["department"]: r["amount"]
		        for r in audit_report.departments(PROP_A, TODAY, TODAY)}
		self.assertEqual((rows["Laundry"], rows["Spa"]), (200, 300))
		self.assertGreater(rows["Rooms"], 0)
		self.assertEqual(len([k for k in rows if k not in ("Rooms", "Laundry", "Spa")]), 1)
		# the same money as the night audit report's day total
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertAlmostEqual(sum(rows.values()), day["total_revenue"], 2)

	def test_audit_pack_has_no_money_for_the_desk(self):
		import json

		from kamra import night_audit
		from kamra.tests.audit_fixtures import ensure_user
		pack = {"business_date": TODAY, "in_house": [], "journal": {"rows": []},
		        **{k: {"x": 1} for k in night_audit.PACK_FIGURE_SECTIONS},
		        "reports": [{"key": k, "title": t} for k, t in night_audit.REPORTS]}
		run = frappe.get_doc({
			"doctype": "Night Audit Run", "property": PROP_A, "business_date": TODAY,
			"status": "Completed", "report_pack": json.dumps(pack),
		}).insert(ignore_permissions=True).name
		ensure_user("ut-desk-pack@kamra.local", ["Front Desk"])
		frappe.set_user("ut-desk-pack@kamra.local")  # nosemgrep: frappe-setuser -- test fixture
		try:
			out = night_audit.night_audit_pack(run)["pack"]
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertTrue(out["figures_hidden"])
		self.assertNotIn("audit_report", out)
		self.assertNotIn("manager_flash", out)
		self.assertIn("in_house", out)
		self.assertNotIn("audit_report", {r["key"] for r in out["reports"]})
		self.assertIn("audit_report", night_audit.night_audit_pack(run)["pack"])

	def test_backfill_pos_business_date(self):
		from kamra.patches.v46.backfill_pos_order_business_date import execute
		outlet, dosa, _gin = self.outlet()
		make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In", room=self.room)
		to_room = pos.create_order(outlet, [{"menu_item": dosa, "qty": 1}],
		                           room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(to_room)
		paid = pos.create_order(outlet, [{"menu_item": dosa, "qty": 1}],
		                        table_no="T1", order_type="Dine In")["order"]
		pos.pay_order(paid, "Cash")
		for o in (to_room, paid):
			frappe.db.set_value("POS Order", o, {"business_date": None,
			                                     "modified": "2020-01-05 23:30:00"},
			                    update_modified=False)
		execute()
		self.assertEqual(str(frappe.db.get_value("POS Order", to_room, "business_date")), TODAY)
		self.assertEqual(str(frappe.db.get_value("POS Order", paid, "business_date")), "2020-01-05")

	def test_a_restaurant_bill_voided_on_the_folio_is_not_revenue(self):
		from kamra import folio as fm
		from kamra.tests.audit_fixtures import guest_folio
		outlet, dosa, _gin = self.outlet()
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		order = pos.create_order(outlet, [{"menu_item": dosa, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		before = audit_report.build(PROP_A, TODAY)["periods"][0]["food"]
		self.assertGreater(before, 0)
		folio = guest_folio(res.name)
		row = next(c.name for c in frappe.get_doc("Folio", folio).charges
		           if f"({order})" in (c.description or ""))
		fm.void_charge(folio, row, "UT no price agreed")
		self.assertEqual(audit_report.build(PROP_A, TODAY)["periods"][0]["food"], 0)

	def test_a_zero_tax_outlet_charges_no_tax_to_the_room(self):
		from kamra.tests.audit_fixtures import guest_folio
		outlet, dosa, _gin = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		order = pos.create_order(outlet, [{"menu_item": dosa, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		line = next(c for c in frappe.get_doc("Folio", guest_folio(res.name)).charges
		            if f"({order})" in (c.description or ""))
		self.assertEqual(float(line.gst_rate), 0)
		bill = pos.bill_data(order)
		self.assertEqual(bill["gst_rate"], 0)
		# and the printed bill carries no tax lines at all
		self.assertEqual(bill["tax_parts"], [])
		self.assertEqual(pos.bill_data(order)["gst_rate"], 0)

	def test_a_discount_is_not_other_income(self):
		from kamra import api
		from kamra.tests.audit_fixtures import guest_folio
		res = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                       room=self.room)
		folio = guest_folio(res.name)
		api.add_folio_charge(folio, "Laundry", "UT shirts", 200, gst_rate=0)
		folio_mod.post_allowance(folio, 500, "UT discount", gst_rate=0)
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertEqual(day["other"], 200)
		self.assertEqual(day["allowances"], -500)
		self.assertEqual(day["total_revenue"],
		                 day["room_revenue"] + day["food"] + day["beverage"] + day["banquets"]
		                 + day["meal_plan_minibar"] + day["other"] + day["allowances"])
		depts = {r["department"]: r["amount"] for r in audit_report.departments(PROP_A, TODAY, TODAY)}
		self.assertEqual(depts["Discounts and allowances"], -500)

	def test_balances_preserve_property_currency_precision_for_guest_deposit_and_ar(self):
		"""Guest, Deposit, and off-bridge AR ledger balances in audit_report must
		preserve 3dp KWD precision (never round(..., 2))."""
		from kamra import api, ledger
		from kamra.tests.audit_fixtures import guest_folio

		prop_kwd = "UT AuditReport KWD"
		make_property(
			prop_kwd, country="Kuwait", currency="KWD", business_date=TODAY,
			gst_rate_low=0, gst_rate_high=0,
		)
		self.addCleanup(frappe.clear_document_cache, "Property", prop_kwd)

		rt_kwd = make_room_type(prop_kwd, "KSTD-AR", base_price=12.345)
		room_kwd = make_room(prop_kwd, rt_kwd, "K-40")
		res = make_reservation(prop_kwd, rt_kwd, TODAY, d(2), status="Checked In", room=room_kwd)
		folio = guest_folio(res.name)
		api.add_folio_charge(folio, "Misc", "KWD spa", 12.345, gst_rate=0)
		ledger.write_ledger_entry(
			property=prop_kwd, folio=folio, ledger="Deposit",
			credit=5.125, description="KWD advance deposit", business_date=TODAY,
		)

		acc = frappe.get_doc({
			"doctype": "City Ledger Account", "property": prop_kwd, "company": "UT KWD Co",
		}).insert(ignore_permissions=True, ignore_links=True)
		for day, kind, debit, credit_amt in (
			(d(-1), "Invoice", 123.456, 0),
			(TODAY, "Payment", 0, 10.005),
		):
			frappe.get_doc({
				"doctype": "City Ledger Entry", "account": acc.name,
				"property": prop_kwd, "posting_date": day, "kind": kind,
				"debit": debit, "credit": credit_amt,
			}).insert(ignore_permissions=True)

		by_ledger = {b["ledger"]: b for b in audit_report.build(prop_kwd, TODAY)["balances"]}
		self.assertEqual(by_ledger["Guest"]["debit"], 12.345)
		self.assertEqual(by_ledger["Guest"]["carried_forward"], 12.345)
		self.assertEqual(by_ledger["Deposit"]["credit"], 5.125)
		self.assertEqual(by_ledger["Deposit"]["carried_forward"], -5.125)
		self.assertEqual(
			(
				by_ledger["AR"]["brought_forward"],
				by_ledger["AR"]["credit"],
				by_ledger["AR"]["carried_forward"],
			),
			(123.456, 10.005, 113.451),
		)

	def test_cashier_foreign_drawers_and_close_session_preserve_kwd_3dp(self):
		"""Real add_folio_payment + close_session foreign_counts + _fx_variance_home +
		session_summary must preserve 3dp KWD (12.345 / 12.343 / -0.002), never truncating
		to 2dp (12.35 / 12.34 / -0.01) or swallowing -0.002 variance as 0."""
		from kamra import api, cashier
		from kamra.settings import write_kv
		from kamra.tests.audit_fixtures import guest_folio

		# 1. USD property accepting foreign KWD cash (12.345 KWD paid, 12.343 counted -> -0.002 variance)
		prop_usd = "UT Cashier FX USD"
		make_property(
			prop_usd, country="United States", currency="USD", business_date=TODAY,
			gst_rate_low=0, gst_rate_high=0, require_cashier_pin=0,
		)
		write_kv(prop_usd, "use_cashier_tills", 1)
		self.addCleanup(frappe.clear_document_cache, "Property", prop_usd)

		frappe.db.delete("Exchange Rate", {"property": prop_usd, "currency": "KWD"})
		frappe.get_doc({
			"doctype": "Exchange Rate",
			"property": prop_usd,
			"currency": "KWD",
			"rate_date": TODAY,
			"buy_rate": 3.25,
			"sell_rate": 3.25,
			"disabled": 0,
		}).insert(ignore_permissions=True)

		self.publish(TODAY, 3.25, "KWD", property=prop_usd)
		rt_usd = make_room_type(prop_usd, "USTD-FX", base_price=100.0)
		room_usd = make_room(prop_usd, rt_usd, "U-50")
		res_usd = make_reservation(prop_usd, rt_usd, TODAY, d(2), status="Checked In", room=room_usd)
		folio_usd = guest_folio(res_usd.name)
		api.add_folio_charge(folio_usd, "Misc", "USD dinner", 50.0, gst_rate=0)

		sess_usd = cashier.open_session(prop_usd, opening_float=100.0)["name"]
		api.add_folio_payment(folio_usd, "Cash", 12.345, currency="KWD")
		closed_usd = cashier.close_session(
			sess_usd, counted_cash=100.0, foreign_counts={"KWD": 12.343},
		)
		kwd_drawer = next(
			(fd for fd in (closed_usd.get("foreign_drawers") or []) if fd["currency"] == "KWD"),
			None,
		)
		self.assertIsNotNone(kwd_drawer)
		self.assertEqual(kwd_drawer["receipts_fx"], 12.345)
		self.assertEqual(kwd_drawer["expected_fx"], 12.345)
		self.assertEqual(kwd_drawer["counted_fx"], 12.343)
		self.assertEqual(kwd_drawer["variance_fx"], -0.002)
		self.assertLess(cashier._fx_variance_home(kwd_drawer, prop_usd), 0.0)

		# 2. KWD home-currency till: 12.345 cash received, 12.344 counted -> -0.001 variance preserved
		prop_kwd = "UT Cashier Home KWD"
		make_property(
			prop_kwd, country="Kuwait", currency="KWD", business_date=TODAY,
			gst_rate_low=0, gst_rate_high=0, require_cashier_pin=0,
		)
		write_kv(prop_kwd, "use_cashier_tills", 1)
		self.addCleanup(frappe.clear_document_cache, "Property", prop_kwd)

		rt_kwd = make_room_type(prop_kwd, "KSTD-CSH", base_price=12.345)
		room_kwd = make_room(prop_kwd, rt_kwd, "K-51")
		res_kwd = make_reservation(prop_kwd, rt_kwd, TODAY, d(2), status="Checked In", room=room_kwd)
		folio_kwd = guest_folio(res_kwd.name)
		api.add_folio_charge(folio_kwd, "Misc", "KWD tea", 12.345, gst_rate=0)

		sess_kwd = cashier.open_session(prop_kwd, opening_float=0.0)["name"]
		api.add_folio_payment(folio_kwd, "Cash", 12.345)
		cashier.close_session(sess_kwd, counted_cash=12.344)
		summary_kwd = cashier.session_report(sess_kwd)
		cash_row = next(m for m in summary_kwd["by_method"] if m["mode"] == "Cash")
		self.assertEqual(cash_row["receipts"], 12.345)
		self.assertEqual(cash_row["system"], 12.345)
		self.assertEqual(cash_row["variance"], -0.001)

	def test_no_double_count(self):
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		self._daily_folio()
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                         room=self.room, order_type="Room Service")
		pos.deliver_order(order["order"])
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		revenue = day["revenue_summary"]
		self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["banquet_net"]), (0, 200, 0))
		self.assertEqual((day["transfers"]["pos_to_pms"], revenue["property_net"]), (200, 200))
		self.assertEqual(sum(r["net"] for r in day["usali_departments"]), revenue["property_net"])

	def test_outlet_identity(self):
		row = dict(outlet="S", name="S", usali_department="Food & Beverage", food=120,
		           beverage=0, other=0, total=120, tax=10, gross_total=130,
		           direct_payments=50, to_rooms=60, direct_bill=20, package_allowance_applied=40)
		for cash, expected in ((50, "Balanced"), (49, "Out of Balance")):
			summary = {"outlets": [dict(row, direct_payments=cash)], "folio_source_refs": []}
			period = audit_report._period(PROP_A, "Day", TODAY, TODAY, 2, outlet_data=summary)
			rec, = period["outlet_reconciliation"]
			self.assertEqual(rec["status"], expected)
			self.assertEqual(rec["difference"], rec["gross"] + rec["allowance"] - rec["direct_tenders"]
			                 - rec["room_postings"] - rec["house_postings"])
			self.assertEqual(rec["difference"], 50 - cash)

	def test_ledger_continuity_each_period(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		gross = float(frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Dinner"}, "total"))
		for period in audit_report.build(PROP_A, TODAY)["periods"]:
			rows = {r["ledger"]: r for r in period["ledger_continuity"]}
			self.assertEqual(set(rows), {"Guest", "Deposit", "City", "Package"})
			for row in rows.values():
				self.assertEqual((row["unexplained"], row["status"]), (0, "Balanced"))
				self.assertEqual(row["opening"] + sum(c["amount"] for c in row["components"]), row["closing"])
			self.assertEqual(rows["Guest"]["closing"], gross)
		# Break the charge link. The control balance still contains its debit.
		frappe.db.set_value("Folio Ledger Entry", {"folio": folio, "source_doctype": "Folio Charge"},
		                    "source_name", "missing-charge")
		for period in audit_report.build(PROP_A, TODAY)["periods"]:
			guest = next(r for r in period["ledger_continuity"] if r["ledger"] == "Guest")
			self.assertEqual((guest["status"], guest["unexplained"]), ("Out of Balance", gross))
		from types import SimpleNamespace
		src = SimpleNamespace(in_erp=True, unavailable=False, rows=[])
		with patch("kamra.erp_books.receivables_source", return_value=src):
			for payload in ({"movements": [{"reference": "Invoice", "amount": 12}]}, None, RuntimeError()):
				with patch("kamra.outlet_checks.receivables_movement", side_effect=[payload]) as provider:
					day = audit_report._period(PROP_A, "Day", TODAY, TODAY, 2)
					city = next(r for r in day["ledger_continuity"] if r["ledger"] == "City")
					provider.assert_called_once()
					self.assertEqual(city["source"], "erp")
					if isinstance(payload, dict):
						self.assertEqual(sum(c["amount"] for c in city["components"]), 12)
					else:
						self.assertEqual((city["status"], city["closing"]), ("Unverified", None))

	def test_period_nesting(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		for date, equal in (("2031-04-01", 3), ("2031-03-01", 2), (TODAY, 1)):
			periods = audit_report.build(PROP_A, date)["periods"]
			for p in periods[:equal]:
				self.assertEqual({k: v for k, v in p.items() if k != "label"},
				                 {k: v for k, v in periods[0].items() if k != "label"})
			nets = [p["revenue_summary"]["property_net"] for p in periods]
			self.assertEqual(nets, sorted(nets))

	def test_historical_rerun_is_deterministic(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		before = audit_report.build(PROP_A, TODAY)
		self.assertEqual(before["periods"][0]["revenue_summary"]["property_net"], 100)
		self.at(d(1), "kamra.folio", "kamra.business_date", "kamra.ledger")
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		api.add_folio_charge(folio, "Misc", "Breakfast", 50, gst_rate=0)
		self.assertEqual(audit_report.build(PROP_A, TODAY), before)

	def test_room_summary_usali(self):
		from kamra import api
		from kamra.settings import write_kv
		from kamra.tests.audit_fixtures import guest_folio
		write_kv(PROP_A, "rate_categories", "Standard\nInvited: complimentary, no ADR\nInternal: house use, no ADR")
		for room, category in ((self.room, "Invited"), (make_room(PROP_A, self.rt, "103"), "Internal")):
			res = make_reservation(PROP_A, self.rt, TODAY, d(1), status="Checked In", room=room)
			frappe.db.set_value("Reservation", res.name, {"source": "Walk-in", "children": 1, "rate_category": category})
			api.add_folio_charge(guest_folio(res.name), "Room", "Night", 100, gst_rate=0)
		for i, status in enumerate(("No Show", "Confirmed", "Held")):
			res = make_reservation(PROP_A, self.rt, d(5+i), d(6+i))
			frappe.db.set_value("Reservation", res.name, {"status": status, "check_in_date": TODAY,
			                    "check_out_date": d(1), "is_day_use": int(status == "Confirmed")})
		# Two sellable rooms share the 200 of revenue. USALI retains all three rooms.
		spare = frappe.db.get_value("Room", {"property": PROP_A, "room_number": "102"})
		frappe.db.set_value("Room", spare, "housekeeping_status", "Out of Order")
		day = audit_report._period(PROP_A, "Day", TODAY, TODAY, 3)
		room = day["room_summary"]
		for key, expected in dict(room_nights=3, ooo_nights=1, available_usali=3, available_sellable=2,
		                          sold=2, complimentary=1, house_use=1, walk_ins=2, no_shows=1,
		                          day_use=1, reservations_confirmed=1, reservations_unconfirmed=1,
		                          adults=4, children=2, avg_guests_per_room=3, trevpar=100).items():
			self.assertEqual(room[key], expected, key)

	def _guest_proof(self, day=TODAY, refs=()):
		return next(r for r in audit_report._balances(PROP_A, day, day, refs=refs) if r["ledger"] == "Guest")

	def test_source_charge_amount_explains_ledger(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		charge = {"folio": folio, "source_doctype": "Folio Charge"}
		self.assertEqual(float(frappe.db.get_value("Folio Ledger Entry", charge, "debit")), 105)
		frappe.db.set_value("Folio Ledger Entry", charge, "debit", 112)
		row = self._guest_proof()
		self.assertEqual(row["components"], [{"key": "charges_posted", "amount": 105}])
		self.assertEqual((row["closing"], row["unexplained"], row["status"]), (112, 7, "Out of Balance"))

	def test_source_payment_amount_explains_ledger(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		api.add_folio_payment(folio, "Cash", 20)
		frappe.db.set_value("Folio Ledger Entry", {"folio": folio, "source_doctype": "Folio Payment"}, "credit", 25)
		row = self._guest_proof()
		self.assertEqual((row["closing"], row["unexplained"], row["status"]), (80, -5, "Out of Balance"))

	def test_transfer_next_day_preserves_posting_proof(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		res, folio = self._daily_folio()
		api.add_folio_charge(folio, "Room", "Night", 35, gst_rate=0)
		before = self._guest_proof()
		advance_business_date(PROP_A)
		charge = frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Night"})
		window = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charge(folio, charge, window)
		self.assertEqual(self._guest_proof(), before)
		self.assertEqual(self._guest_proof(d(1))["unexplained"], 0)

	def test_cancellation_after_report_end_preserves_counts(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		stay = make_reservation(PROP_A, self.rt, TODAY, d(2))
		def counts():
			return [p["room_summary"]["reservations_confirmed"] for p in audit_report.build(PROP_A, TODAY)["periods"]]
		self.assertEqual(counts(), [1, 1, 1])
		advance_business_date(PROP_A)
		api.cancel_reservation(stay.name, waive_fee=1)
		self.assertEqual(counts(), [1, 1, 1])

	def test_undated_ooo_survives_business_date_roll(self):
		from kamra.business_date import advance_business_date
		frappe.db.set_value("Room", self.room, "housekeeping_status", "Out of Order")
		def inventory():
			return [(p["room_summary"]["ooo_nights"], p["room_summary"]["available_sellable"])
			        for p in audit_report.build(PROP_A, TODAY)["periods"]]
		before = inventory()
		self.assertEqual(before[0], (1, 1))
		advance_business_date(PROP_A)
		frappe.db.set_value("Room", self.room, "housekeeping_status", "Clean")
		self.assertEqual(inventory(), before)

	def test_desk_cannot_read_run_amount_or_pos_postings(self):
		import json
		from kamra import night_audit
		from kamra.tests.audit_fixtures import ensure_user
		pack = {"run": {"amount_posted": 100}, "pos_room_postings": [{"amount": 105}]}
		run = frappe.get_doc({"doctype": "Night Audit Run", "property": PROP_A, "business_date": TODAY,
		                      "status": "Completed", "amount_posted": 100, "report_pack": json.dumps(pack)}
		                     ).insert(ignore_permissions=True)
		ensure_user("ut-desk-pack@kamra.local", ["Front Desk"])
		frappe.set_user("ut-desk-pack@kamra.local")  # nosemgrep: frappe-setuser -- test fixture
		try:
			answer = night_audit.night_audit_pack(run.name)
			self.assertEqual(("amount_posted" in answer["run"], "amount_posted" in answer["pack"]["run"],
			                  "pos_room_postings" in answer["pack"]), (False, False, False))
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		self.assertEqual(night_audit.night_audit_pack(run.name)["run"]["amount_posted"], 100)

	def test_pos_charge_void_stays_in_pos_component(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		charge = frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Dinner"})
		frappe.db.set_value("Folio Charge", charge, "source_ref", "R1-POS")
		folio_mod.void_charge(folio, charge, "Incorrect bill")
		self.assertEqual(self._guest_proof(refs=("R1-POS",))["components"], [{"key": "pos_transfers", "amount": 0}])

	def test_outlet_difference_one_minor_unit(self):
		from kamra.manager_period import outlet_reconciliation
		for places, cash in ((2, 99.99), (0, 99), (3, 99.999)):
			with self.subTest(places=places):
				row, = outlet_reconciliation([dict(outlet="S", gross_total=100, direct_payments=cash, to_rooms=0)], places)
				self.assertEqual((row["difference"], row["status"]), (10**-places, "Out of Balance"))

	def test_default_category_counts_in_room_summary(self):
		from kamra import api
		from kamra.settings import write_kv
		write_kv(PROP_A, "rate_categories", "Invited: complimentary, no ADR\nInternal: house use, no ADR")
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)
		room = audit_report._period(PROP_A, "Day", TODAY, TODAY, 2)["room_summary"]
		self.assertEqual((room["sold"], room["complimentary"]), (1, 1))

	def test_off_sale_holds_reduce_sellable_supply_in_all_periods(self):
		from kamra import api

		def inventory():
			return [tuple(p["room_summary"][k] for k in ("available_sellable", "available_usali", "ooo_nights"))
			        for p in audit_report.build(PROP_A, TODAY)["periods"]]

		before = inventory()
		for reason in ("Owner", "House Use", "VIP Hold", "Other"):
			with self.subTest(reason=reason):
				hold = api.create_room_block(PROP_A, self.room, TODAY, d(2), reason)
				self.assertEqual(inventory(), [(sellable - 1, usali, ooo) for sellable, usali, ooo in before])
				api.release_room_block(hold["name"])
		# Adjacent long owner use must not extend a short maintenance interval into a USALI exclusion.
		api.create_room_block(PROP_A, self.room, TODAY, d(2), "Maintenance")
		api.create_room_block(PROP_A, self.room, d(1), d(220), "Owner")
		self.assertEqual(inventory(), [(sellable - 1, usali, ooo + 1) for sellable, usali, ooo in before])

	def test_after_midnight_maintenance_release_uses_open_business_date(self):
		from kamra import api
		from kamra.business_date import advance_business_date

		def sellable():
			return [p["room_summary"]["available_sellable"] for p in audit_report.build(PROP_A, TODAY)["periods"]]

		before = sellable()
		block = api.create_room_block(PROP_A, self.room, TODAY, d(2), "Maintenance")["name"]
		self.assertEqual(sellable(), [n - 1 for n in before])
		with patch("frappe.utils.now_datetime", return_value=frappe.utils.get_datetime(d(1) + " 00:30:00")):
			api.release_room_block(block)
		self.assertEqual(sellable(), before)
		advance_business_date(PROP_A)
		api.release_room_block(block)
		self.assertEqual(sellable(), before)
		# An older release only recorded its wall-clock timestamp.
		frappe.db.set_value("Room Block", block, "released_business_date", None)
		self.assertEqual(sellable(), [n - 1 for n in before])

	def test_usali_six_month_maintenance_boundary(self):
		from frappe.utils import add_months
		for offset, room in ((0, self.room), (1, make_room(PROP_A, self.rt, "103"))):
			end = str(frappe.utils.add_days(add_months(TODAY, 6), offset))
			frappe.get_doc({"doctype": "Room Block", "room": room, "property": PROP_A,
			                "reason": "Maintenance", "block_status": "Active", "from_date": TODAY, "to_date": end}).db_insert()
		room = audit_report._period(PROP_A, "Day", TODAY, TODAY, 3)["room_summary"]
		# Exactly six months remains in USALI inventory. One additional day removes
		# the second room. Neither blocked room is sellable on the reporting date.
		self.assertEqual((room["room_nights"], room["available_usali"], room["available_sellable"]), (3, 2, 1))

	def test_missing_charge_posting_explains_guest_variance(self):
		from kamra import api
		_, folio = self._daily_folio()
		with patch("kamra.ledger.record_charge_ledger", side_effect=RuntimeError("ledger unavailable")):
			api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		self.assertEqual(float(frappe.db.get_value("Folio Charge", {"parent": folio}, "total")), 105)
		for p in audit_report.build(PROP_A, TODAY)["periods"]:
			row = next(r for r in p["ledger_continuity"] if r["ledger"] == "Guest")
			self.assertEqual(row["components"], [{"key": "charges_posted", "amount": 105}])
			self.assertEqual((row["closing"], row["unexplained"], row["status"]), (0, -105, "Out of Balance"))

	def test_missing_payment_posting_explains_guest_variance(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		api.add_folio_payment(folio, "Cash", 20)
		frappe.db.delete("Folio Ledger Entry", {"folio": folio, "source_doctype": "Folio Payment"})
		row = self._guest_proof()
		self.assertIn({"key": "folio_payment_credit", "amount": -20}, row["components"])
		self.assertEqual((row["closing"], row["unexplained"], row["status"]), (105, 20, "Out of Balance"))

	def test_new_room_only_contributes_from_its_business_date(self):
		from kamra.business_date import advance_business_date

		def inventory(day):
			report = audit_report.build(PROP_A, day)
			return report["total_rooms"], [
				tuple(p["room_summary"][key] for key in ("room_nights", "available_usali", "available_sellable"))
				for p in report["periods"]]

		before = inventory(TODAY)
		self.assertEqual((before[0], before[1][0]), (2, (2, 2, 2)))
		advance_business_date(PROP_A)
		make_room(PROP_A, self.rt, "201")
		self.assertEqual(inventory(TODAY), before)
		count, (day, mtd, ytd) = inventory(d(1))
		self.assertEqual((count, day), (3, (3, 3, 3)))
		for current, previous in zip((mtd, ytd), before[1][1:]):
			self.assertEqual(current, tuple(n + 3 for n in previous))

	def test_later_cancellation_preserves_room_sales_type(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		stay = make_reservation(PROP_A, self.rt, TODAY, d(2))
		folio = folio_mod.open_window(stay.name, window_no=2)
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)

		def sales():
			return [{r["type"]: r["net"] for r in p["pms_sales_by_type"]}
			        for p in audit_report.build(PROP_A, TODAY)["periods"]]

		before = sales()
		self.assertEqual(before, [{"room": 100}] * 3)
		advance_business_date(PROP_A)
		api.cancel_reservation(stay.name, waive_fee=1)
		self.assertEqual(sales(), before)
		rows = audit_pack_details.pms_sales_by_type(PROP_A, TODAY, d(1))
		self.assertEqual({r["type"]: r["net"] for r in rows}, {"room": 100})

	def test_missing_posting_survives_attempted_window_transfer(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		stay, folio = self._daily_folio()
		with patch("kamra.ledger.record_charge_ledger", side_effect=RuntimeError("ledger unavailable")):
			api.add_folio_charge(folio, "Misc", "Dinner", 100, gst_rate=0)
		charge = frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Dinner"})
		before = self._guest_proof()
		self.assertEqual((before["unexplained"], before["status"]), (-105, "Out of Balance"))
		advance_business_date(PROP_A)
		window = folio_mod.open_window(stay.name, window_no=2)
		with self.assertRaises(frappe.ValidationError):
			folio_mod.transfer_charge(folio, charge, window)
		self.assertEqual(self._guest_proof(), before)
		self.assertTrue(frappe.db.exists("Folio Charge", {"parent": folio, "name": charge}))

	def test_next_day_split_reconciles_replacement_amounts(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		stay, folio = self._daily_folio()
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)
		charge = frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Night"})
		before = self._guest_proof()
		advance_business_date(PROP_A)
		window = folio_mod.open_window(stay.name, window_no=2)
		split = folio_mod.split_charge(folio, charge, window, percent=30)
		self.assertEqual(self._guest_proof(), before)
		row = self._guest_proof(d(1))
		self.assertEqual((row["opening"], row["closing"], row["unexplained"], row["status"]), (100, 100, 0, "Balanced"))
		frappe.db.set_value("Folio Ledger Entry", {"source_name": split["moved_row"]}, "debit", 32)
		row = self._guest_proof(d(1))
		self.assertEqual((row["closing"], row["unexplained"], row["status"]), (102, 2, "Out of Balance"))

	def test_usali_ratios_keep_short_term_maintenance_in_supply(self):
		from kamra import api
		_, folio = self._daily_folio()
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)
		blocked = frappe.db.get_value("Room", {"property": PROP_A, "room_number": "102"})
		self._maintenance(blocked, TODAY, d(1))
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		room = day["room_summary"]
		self.assertEqual((room["available_usali"], room["available_sellable"]), (2, 1))
		# Manager headline ratios use the single sellable room. USALI supply is reported separately.
		self.assertEqual((room["occupancy_pct"], room["revpar"], room["trevpar"]), (100, 100, 100))
		self.assertEqual((day["occupancy_pct"], day["revpar"], day["trevpar"]), (100, 100, 100))

	def _maintenance(self, room, start, end):
		frappe.get_doc({"doctype": "Room Block", "room": room, "property": PROP_A,
		                "reason": "Maintenance", "block_status": "Active", "from_date": start, "to_date": end}).db_insert()

	def _r4_run(self):
		import json
		summary = {"room_charges_posted": 2, "amount_posted": 100, "fixed_charges_amount": 105,
		           "package_elements_amount": 25, "package_breakage_total": 7, "future_amount": 11}
		pack = {"run": summary, "future_financial_section": {"total": 123},
		        "in_house": [{"reservation": "R1", "rate": 77, "balance": 105}]}
		return frappe.get_doc({"doctype": "Night Audit Run", "property": PROP_A, "business_date": TODAY,
		                       "status": "Completed", "amount_posted": 100, "report_pack": json.dumps(pack)}
		                      ).insert(ignore_permissions=True)

	def test_history_and_document_enforce_figure_roles(self):
		from frappe import client
		from kamra import night_audit
		from kamra.tests.audit_fixtures import ensure_user
		dt = "Night Audit Run"
		run = self._r4_run()
		financial = ("Finance", "Hotel Admin", "Night Auditor", "System Manager")
		accounts = ("Accounts Manager", "Accounts User")
		users = {role: ensure_user("ut-run-" + role.lower().replace(" ", "-") + "@kamra.local", [role])
		         for role in (*financial, *accounts, "Front Desk")}
		from kamra.install import ensure_staff_roles
		ensure_staff_roles()  # install/migrate with the optional accounts roles present
		try:
			for custom in (False, True):
				if custom:
					for role in users:
						frappe.get_doc({"doctype": "Custom DocPerm", "parent": dt, "parenttype": "DocType",
						                "parentfield": "permissions", "role": role, "permlevel": 0, "read": 1}).db_insert()
					frappe.clear_cache(doctype=dt)
				for role in (*financial, *accounts):
					with self.subTest(role=role, custom=custom):
						frappe.set_user(users[role])  # nosemgrep: frappe-setuser -- role matrix test
						doc = client.get(dt, run.name)
						self.assertEqual((doc["amount_posted"], doc["report_pack"]), (100, run.report_pack))
				frappe.set_user(users["Front Desk"])  # nosemgrep: frappe-setuser -- role matrix test
				history, = night_audit.night_audit_history(PROP_A, from_date=TODAY, to_date=TODAY)
				self.assertEqual((history["status"], history["has_pack"]), ("Completed", True))
				self.assertNotIn("amount_posted", history)
				for read in (frappe.get_doc, client.get):
					with self.subTest(read=read.__name__, custom=custom), self.assertRaises(frappe.PermissionError):
						read(dt, run.name)
				with self.subTest(read="list", custom=custom):
					self.assertFalse(frappe.get_list(dt, filters={"name": run.name}, fields=["name"]))
				with self.subTest(read="value", custom=custom):
					self.assertFalse(client.get_value(dt, "name", {"name": run.name}))
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore test user
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore test user
			frappe.db.delete("Custom DocPerm", {"parent": dt, "role": ("in", tuple(users))})
			frappe.clear_cache(doctype=dt)

	def test_audit_financial_readers_cannot_close_or_rebuild(self):
		from frappe.core.doctype.doctype.doctype import validate_permissions
		from kamra import api, night_audit
		from kamra.tests.audit_fixtures import ensure_user
		run = self._r4_run()
		meta = frappe.get_doc("DocType", "Night Audit Run")
		with self.subTest(schema="standard permissions"):
			validate_permissions(meta)
			grants = [p for p in meta.permissions if p.role == "Revenue Manager"]
			self.assertEqual([(p.permlevel, p.read, p.write, p.create) for p in grants], [(0, 1, 0, 0)])
		for role in ("Revenue Manager", "Owner Approver"):
			user = ensure_user("ut-read-" + role.lower().replace(" ", "-") + "@kamra.local", [role])
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- read-only audit persona
			try:
				with self.subTest(role=role, action="history"):
					row, = night_audit.night_audit_history(PROP_A, from_date=TODAY, to_date=TODAY)
					self.assertEqual(row["amount_posted"], 100)
				with self.subTest(role=role, action="pack"):
					answer = night_audit.night_audit_pack(run.name)
					self.assertEqual(answer["pack"]["run"]["fixed_charges_amount"], 105)
					self.assertFalse(answer["can_rebuild"])
				for fn, arg in ((api.run_night_audit, PROP_A), (night_audit.rebuild_audit_pack, run.name)):
					with self.assertRaises(frappe.PermissionError):
						fn(arg)
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore fixture user

	def test_desk_saved_pack_uses_operational_allowlists(self):
		from kamra import night_audit
		from kamra.tests.audit_fixtures import ensure_user
		run = self._r4_run()
		user = ensure_user("ut-view-desk@kamra.local", ["Front Desk"])
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- front desk pack reader
		try:
			answer = night_audit.night_audit_pack(run.name)
			self.assertEqual(answer["pack"]["run"], {"room_charges_posted": 2})
			self.assertNotIn("future_financial_section", answer["pack"])
			self.assertEqual(answer["pack"]["in_house"], [{"reservation": "R1"}])
			self.assertNotIn("amount_posted", answer["run"])
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore fixture user

	def test_desk_closes_existing_draft_with_operational_response(self):
		from kamra import api, night_audit
		from kamra.tests.audit_fixtures import ensure_user
		self._daily_folio()
		user = ensure_user("ut-close-desk@kamra.local", ["Front Desk"])
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- front desk close
		try:
			with patch.object(night_audit, "run_checks", return_value=[]):
				self.assertTrue(any(r["property"] == PROP_A for r in night_audit.eod_overview()))
				draft = night_audit.eod_session(PROP_A)["audit"]
				night_audit.eod_progress(PROP_A, notes="Desk handover")
				result = api.run_night_audit(PROP_A)
			self.assertEqual((result["audit"], result["status"], result["room_charges_posted"]), (draft, "Completed", 1))
			money = {"amount_posted", "fixed_charges_amount", "package_elements_amount", "package_breakage_total"}
			self.assertFalse(money.intersection(result))
			replay = api.run_night_audit(PROP_A, business_date=result["business_date"])
			self.assertTrue(replay["already_ran"])
			self.assertEqual(replay["audit"], draft)
			self.assertEqual(replay["room_charges_posted"], result["room_charges_posted"])
			self.assertFalse(money.intersection(replay))
			self.assertFalse(money.intersection(night_audit.night_audit_pack(draft)["pack"]["run"]))
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore fixture user
		self.assertTrue(money.issubset(night_audit.night_audit_pack(draft)["pack"]["run"]))

	def test_native_room_reconciliation_uses_linked_folio_principal(self):
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		stay, folio = self._daily_folio()
		bill = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                        room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(bill)
		charge, = frappe.get_doc("Folio", folio).charges
		self.assertEqual(charge.amount, 200)

		def settlement():
			row, = audit_report.build(PROP_A, TODAY)["periods"][0]["outlet_reconciliation"]
			return tuple(row[k] for k in ("gross", "room_postings", "difference", "status"))

		valid = (200, 200, 0, "Balanced")
		self.assertEqual(settlement(), valid)
		window = folio_mod.open_window(stay.name, window_no=2)
		folio_mod.transfer_charge(folio, charge.name, window)
		self.assertEqual(settlement(), valid)
		moved, = frappe.get_doc("Folio", window).charges
		parts = folio_mod.split_charge(window, moved.name, folio, percent=30)
		self.assertEqual(settlement(), valid)
		frappe.db.set_value("Folio Charge", parts["kept_row"], "amount", 130)
		self.assertEqual(settlement(), (200, 190, 10, "Out of Balance"))

	def test_eod_wizard_projects_live_and_closed_cashier_sessions(self):
		import json
		from kamra import cashier, night_audit
		from kamra.business_date import advance_business_date
		from kamra.tests.audit_fixtures import ensure_user
		run = self._r4_run()
		totals = {"expected_cash": 901, "counted_cash": 890, "variance": -11}
		saved = {"session": "CLOSED", "status": "Closed", **totals}
		run.db_set("report_pack", json.dumps({"cashier_sessions": [saved]}))
		advance_business_date(PROP_A)
		live = cashier.open_session(PROP_A)["name"]
		frappe.db.set_value("Cashier Session", live, {"status": "Closed", **totals})
		for role in ("Finance", "Front Desk"):
			user = ensure_user("ut-wizard-" + role.lower().replace(" ", "-") + "@kamra.local", [role])
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- exercise the wizard as the assigned role
			try:
				for audit, session in ((None, live), (run.name, "CLOSED")):
					with self.subTest(role=role, session=session):
						payload = night_audit.eod_session(PROP_A, audit)
						row, = [r for r in payload["sessions"] if r["session"] == session]
						self.assertEqual(row["status"], "Closed")
						self.assertEqual({k: row[k] for k in totals if k in row}, totals if role == "Finance" else {})
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore the fixture

	def test_rebuild_preserves_close_time_history(self):
		from kamra import night_audit
		run = self._r4_run()
		before, = night_audit.night_audit_history(PROP_A)
		self.assertEqual([before[k] for k in ("fixed_charges_amount", "package_elements_amount",
		                                      "package_breakage_total")], [105, 25, 7])
		night_audit.rebuild_audit_pack(run.name, rebuild_reason="Verify close totals")
		self.assertEqual(night_audit.night_audit_history(PROP_A), [before])

	def _assert_later_native_void(self, partial):
		from kamra.business_date import advance_business_date
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		stay, folio = self._daily_folio()
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		charge, = frappe.get_doc("Folio", folio).charges
		advance_business_date(PROP_A)
		if partial:
			second = folio_mod.open_window(stay.name, window_no=2)
			third = folio_mod.open_window(stay.name, window_no=3)
			parts = folio_mod.split_charge(folio, charge.name, second, percent=30)
			folio_mod.transfer_charge(second, parts["moved_row"], third)
			folio = third
			charge, = frappe.get_doc("Folio", folio).charges
		folio_mod.void_charge(folio, charge.name, "Returned order")
		day1 = audit_report.build(PROP_A, TODAY)["periods"][0]
		day2, mtd, _ = audit_report.build(PROP_A, d(1))["periods"]
		void = 60 if partial else 200
		for period, net in ((day1, 200), (day2, -void), (mtd, 200 - void)):
			with self.subTest(period=period["from_date"], to=period["to_date"]):
				row, = period["outlet_reconciliation"]
				self.assertEqual((row["gross"], row["room_postings"], row["difference"], row["status"]),
				                 (net, net, 0, "Balanced"))
				self.assertEqual(period["revenue_summary"]["pos_net"], net)

		from kamra import night_audit
		detail = night_audit._revenue_centres(PROP_A, d(1), [day2, mtd])
		for label, period in (("day", day2), ("mtd", mtd)):
			with self.subTest(detail=label):
				postings = detail[label]["room_postings"]
				self.assertEqual(sum(r["total"] for r in postings), period["outlet_reconciliation"][0]["room_postings"])

	def test_later_full_native_void_is_a_signed_daily_movement(self):
		self._assert_later_native_void(partial=False)

	def test_later_partial_native_void_after_split_and_transfer(self):
		self._assert_later_native_void(partial=True)

	def test_accounts_read_after_finance_only_custom_upgrade(self):
		from frappe import client
		from kamra.install import ensure_audit_accounts_reads
		from kamra.tests.audit_fixtures import ensure_user
		dt = "Night Audit Run"
		run = self._r4_run()
		roles = ("Accounts Manager", "Accounts User")
		users = [ensure_user(role.lower().replace(" ", "-") + "-upgrade@kamra.local", [role]) for role in roles]
		grant = frappe.get_doc({"doctype": "Custom DocPerm", "parent": dt, "parenttype": "DocType",
		                        "parentfield": "permissions", "role": "Finance", "read": 1, "print": 1})
		grant.db_insert()
		frappe.clear_cache(doctype=dt)
		try:
			self.assertEqual(frappe.get_all("Custom DocPerm", filters={"parent": dt}, pluck="role"), ["Finance"])
			ensure_audit_accounts_reads()
			ensure_audit_accounts_reads()
			for user in users:
				with self.subTest(user=user):
					frappe.set_user(user)  # nosemgrep: frappe-setuser -- single-role access check
					self.assertEqual(client.get(dt, run.name)["amount_posted"], 100)
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- inspect the effective matrix
			grants = frappe.get_all("Custom DocPerm", filters={"parent": dt}, fields=["role", "read", "write", "print"])
			self.assertCountEqual([(r.role, r.read, r.write, r.print) for r in grants],
			                      [("Finance", 1, 0, 1), *((r, 1, 0, 0) for r in roles)])
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore the fixture
			frappe.clear_cache(doctype=dt)

	def test_delivered_room_sale_without_matching_charge(self):
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		_, folio = self._daily_folio()
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		charge, = frappe.get_doc("Folio", folio).charges
		frappe.db.set_value("Folio Charge", charge.name, "description", "Lunch")
		for period in audit_report.build(PROP_A, TODAY)["periods"]:
			with self.subTest(period=period["label"]):
				row, = period["outlet_reconciliation"]
				self.assertEqual((row["gross"], row["room_postings"], row["difference"], row["status"]),
				                 (200, 0, 200, "Out of Balance"))
				revenue = period["revenue_summary"]
				self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (0, 200, 200))
				self.assertEqual(sum(r["net"] for r in period["usali_departments"]), 200)
				self.assertFalse(period["pms_sales_by_type"])

	def _deliver_tax_free_room_order(self):
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		_, folio = self._daily_folio()
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		charge, = frappe.get_doc("Folio", folio).charges
		return order, folio, charge

	def test_native_void_revenue_survives_edited_description(self):
		from kamra.business_date import advance_business_date

		_, folio, charge = self._deliver_tax_free_room_order()
		frappe.db.set_value("Folio Charge", charge.name, "description", "Lunch")
		advance_business_date(PROP_A)
		folio_mod.void_charge(folio, charge.name, "Returned lunch")
		sale_day = audit_report.build(PROP_A, TODAY)["periods"][0]
		void_day, mtd, ytd = audit_report.build(PROP_A, d(1))["periods"]
		for period, net in ((sale_day, 200), (void_day, -200), (mtd, 0), (ytd, 0)):
			with self.subTest(start=period["from_date"], end=period["to_date"]):
				revenue = period["revenue_summary"]
				self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (0, net, net))
				row, = period["outlet_reconciliation"]
				self.assertEqual((row["gross"], row["room_postings"], row["difference"]), (net, 0, net))
				self.assertEqual(row["status"], "Out of Balance" if net else "Balanced")

	def test_manual_charge_referencing_real_order_stays_pms_revenue(self):
		from kamra import api, night_audit

		order, folio, charge = self._deliver_tax_free_room_order()
		api.add_folio_charge(folio, "Laundry", f"Laundry ({order})", 30, gst_rate=0)
		laundry_total = frappe.db.get_value("Folio Charge", {"parent": folio, "charge_type": "Laundry"}, "total")
		for origin in (order, None):
			with self.subTest(origin=origin):
				frappe.db.set_value("Folio Charge", charge.name, "native_pos_order", origin)
				day = audit_report.build(PROP_A, TODAY)["periods"][0]
				revenue = day["revenue_summary"]
				self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (30, 200, 230))
				row, = day["outlet_reconciliation"]
				self.assertEqual((row["room_postings"], row["difference"], row["status"]), (200, 0, "Balanced"))
				postings, _ = night_audit._local_room_postings(PROP_A, TODAY)
				self.assertEqual([r["total"] for r in postings], [200])
				guest = next(r for r in day["ledger_continuity"] if r["ledger"] == "Guest")
				self.assertEqual({r["key"]: r["amount"] for r in guest["components"]},
				                 {"charges_posted": laundry_total, "pos_transfers": 200})

	def test_moved_room_and_laundry_charges_keep_their_ledger_origins(self):
		from kamra import api
		from kamra.business_date import advance_business_date

		order, folio, charge = self._deliver_tax_free_room_order()
		api.add_folio_charge(folio, "Laundry", f"Laundry ({order})", 30, gst_rate=0)
		laundry_total = frappe.db.get_value("Folio Charge", {"parent": folio, "charge_type": "Laundry"}, "total")
		frappe.db.set_value("Folio Charge", charge.name, "description", "Lunch")
		advance_business_date(PROP_A)
		for window in (2, 3):
			destination = folio_mod.open_window(charge.reservation, window_no=window)
			rows = frappe.get_all("Folio Charge", filters={"parent": folio}, pluck="name")
			folio_mod.transfer_charges(folio, rows, destination)
			folio = destination
		guest = self._guest_proof()
		self.assertEqual({r["key"]: r["amount"] for r in guest["components"]},
		                 {"charges_posted": laundry_total, "pos_transfers": 200})

	def _legacy_window_move(self, source, reservation, window):
		target = folio_mod.open_window(reservation, window_no=window)
		rows = frappe.get_all("Folio Charge", filters={"parent": source}, pluck="name")
		folio_mod.transfer_charges(source, rows, target)
		# Before K-2, a transfer reversal named the old child and target folio only.
		frappe.db.sql("""UPDATE `tabFolio Ledger Entry` SET transfer_target_charge=NULL,
			transfer_source_total=0, transfer_source_ref=NULL
			WHERE property=%s AND folio=%s AND source_name IN %s AND description=%s""",
			(PROP_A, source, tuple(rows), "TRANSFER: to " + target))
		return target

	def test_missing_transfer_debit_cannot_claim_later_pos_sale(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		from kamra.patches.v48.backfill_native_pos_order import execute

		res, folio = self._daily_folio()
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		api._post_folio_charge(folio, "Food & Beverage", "Manual meal", 200, tax=0)
		manual, = frappe.get_doc("Folio", folio).charges
		advance_business_date(PROP_A)
		with patch("kamra.ledger.record_charge_ledger", side_effect=RuntimeError("receiving write failed")):
			target = self._legacy_window_move(folio, res.name, 2)
		self.assertFalse(frappe.db.exists("Folio Ledger Entry", {"folio": target, "ledger": "Guest"}))
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		with patch.object(folio_mod, "routed_target", return_value=(target, None)):
			pos.deliver_order(order)
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [folio, target])})
		sale, = frappe.get_all("Folio Ledger Entry", filters={"folio": target, "ledger": "Guest"},
		                       fields=["transaction_code", "debit", "source_name"])
		self.assertEqual((sale.transaction_code, sale.debit), (manual.transaction_code, 200))
		# A legacy sale has its posting marker but no stored order link.
		frappe.db.set_value("Folio Charge", sale.source_name, "native_pos_order", None)
		execute()
		reversal = {"folio": folio, "source_name": manual.name, "description": "TRANSFER: to " + target}
		with self.subTest(check="unrelated debit"):
			self.assertFalse(frappe.db.get_value("Folio Ledger Entry", reversal, "transfer_target_charge"))
		self.assertEqual(self._guest_proof()["components"], [{"key": "charges_posted", "amount": 200}])

	def test_open_order_delivered_after_failed_manual_transfer(self):
		from datetime import timedelta
		from kamra import api
		from kamra.business_date import advance_business_date
		from kamra.kamra.doctype.pos_order.pos_order import _folio_charge_description
		from kamra.patches.v48.backfill_native_pos_order import execute

		res, first = self._daily_folio()
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		line, = frappe.get_doc("POS Order", order).items
		label = _folio_charge_description(outlet.split("-")[-1], f"{line.item_name} ×1", order)
		api._post_folio_charge(first, "Food & Beverage", label, 200, tax=0)
		manual, = frappe.get_doc("Folio", first).charges
		advance_business_date(PROP_A)
		with patch("kamra.ledger.record_charge_ledger", side_effect=RuntimeError("receiving write failed")):
			second = self._legacy_window_move(first, res.name, 2)
		self.assertFalse(frappe.db.exists("Folio Ledger Entry", {"ledger": "Guest", "folio": second}))
		rev = frappe.db.get_value("Folio Ledger Entry", {"folio": first, "source_name": manual.name,
			"description": "TRANSFER: to " + second}, ["name", "creation"], as_dict=True)
		delivered = rev.creation + timedelta(seconds=1)
		with patch("frappe.model.document.now", return_value=str(delivered)), patch.object(
			folio_mod, "routed_target", return_value=(second, None)):
			pos.deliver_order(order)
		sale, = frappe.get_all("Folio Ledger Entry", filters={"folio": second, "ledger": "Guest"},
		                       fields=["description", "transaction_code", "debit", "creation", "source_name"])
		self.assertEqual((sale.description, sale.transaction_code, sale.debit, sale.creation),
		                 (label, manual.transaction_code, 200, delivered))
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [first, second])})
		frappe.db.set_value("Folio Charge", sale.source_name, "native_pos_order", None)
		for stale in (False, True):
			if stale:
				frappe.db.set_value("Folio Ledger Entry", rev.name, {
					"transfer_target_charge": sale.source_name, "transfer_source_total": 200})
			execute()
			with self.subTest(stale=stale, check="transfer"):
				self.assertFalse(frappe.db.get_value("Folio Ledger Entry", rev.name, "transfer_target_charge"))
			with self.subTest(stale=stale, check="original day"):
				self.assertEqual(self._guest_proof()["components"], [{"key": "charges_posted", "amount": 200}])
			with self.subTest(stale=stale, check="revenue"):
				mtd = audit_report.build(PROP_A, d(1))["periods"][1]["revenue_summary"]
				self.assertEqual((mtd["pms_net"], mtd["pos_net"], mtd["property_net"]), (200, 200, 400))

	@staticmethod
	def _post_dinner_night(res, package):
		from kamra import packages
		from kamra.ledger import save_folio

		folios = {}
		result = packages.post_package_night_split(res, package, 0, 0, TODAY, folios=folios, room_desc="Room")
		for doc in folios.values():
			save_folio(doc)
		return result["elements_posted"]

	def _dinner_package(self):
		order, first, sale = self._deliver_tax_free_room_order()
		res = frappe.get_doc("Reservation", sale.reservation)
		package = frappe.get_doc({"doctype": "Holiday Package", "property": PROP_A,
			"package_name": "Dinner package", "room_type": self.rt, "start_date": TODAY,
			"end_date": d(1), "package_nights": 2, "price_2_pax": 200, "elements": [{
				"element_name": f"Dinner supplement ({order})", "element_type": "Meal",
				"transaction_code": sale.transaction_code, "allowance_basis": "Per Room Night",
				"unit_allowance": 30, "included_in_rate": 0}]}).insert(ignore_permissions=True)
		return res, package, first

	def _posted_dinner_package(self):
		res, package, first = self._dinner_package()
		self.assertEqual(self._post_dinner_night(res, package), 1)
		element, = [c for c in frappe.get_doc("Folio", first).charges if c.amount == 30]
		return res, package, first, element

	def test_package_element_with_order_marker_keeps_origin_after_move(self):
		from kamra import api
		from kamra.patches.v48.backfill_native_pos_order import execute

		res, package, first, element = self._posted_dinner_package()
		key = element.idempotency_key
		self.assertTrue(key.startswith("pkg:"))
		second = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charges(first, [element.name], second)
		moved, = frappe.get_doc("Folio", second).charges
		with self.subTest(check="unkeyed move"):
			self.assertEqual(moved.idempotency_key, key)
		third = folio_mod.open_window(res.name, window_no=3)
		args = {"to_folio": third, "idempotency_key": "r11-move-dinner"}
		api.transfer_folio_charges(second, [moved.name], **args)
		self.assertTrue(api.transfer_folio_charges(second, [moved.name], **args)["idempotent_replay"])
		moved, = frappe.get_doc("Folio", third).charges
		with self.subTest(check="keyed move"):
			self.assertEqual(moved.idempotency_key, key)
		for legacy in (False, True):
			if legacy:
				# Earlier moves discarded the package key and carried only the text and service date.
				frappe.db.set_value("Folio Charge", moved.name, {"idempotency_key": None, "native_pos_order": None})
			for migrated in (False, True):
				if migrated:
					execute()
				with self.subTest(legacy=legacy, migrated=migrated):
					self.assertFalse(frappe.db.get_value("Folio Charge", moved.name, "native_pos_order"))
					day = audit_report.build(PROP_A, TODAY)["periods"][0]
					revenue = day["revenue_summary"]
					self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (30, 200, 230))
					self.assertEqual(day["outlet_reconciliation"][0]["room_postings"], 200)

	def test_package_split_after_move_remains_posted(self):
		from kamra.patches.v48.backfill_native_pos_order import execute

		res, package, first, element = self._posted_dinner_package()
		second = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charges(first, [element.name], second)
		moved, = frappe.get_doc("Folio", second).charges
		parts = folio_mod.split_charge(second, moved.name, first, percent=50)
		self.assertEqual((parts["kept"], parts["moved"]), (15, 15))
		execute()
		self.assertEqual(self._post_dinner_night(res, package), 0)
		for row in (parts["moved_row"], parts["kept_row"]):
			self.assertFalse(frappe.db.get_value("Folio Charge", row, "native_pos_order"))
		revenue = audit_report.build(PROP_A, TODAY)["periods"][0]["revenue_summary"]
		self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (30, 200, 230))

	def test_legacy_package_move_prevents_reposting(self):
		from kamra.patches.v48.backfill_native_pos_order import execute

		res, package, first, element = self._posted_dinner_package()
		second = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charges(first, [element.name], second)
		moved, = frappe.get_doc("Folio", second).charges
		frappe.db.set_value("Folio Charge", moved.name, "idempotency_key", None)
		frappe.db.set_value("Folio Ledger Entry", {"source_name": element.name,
			"description": "TRANSFER: to " + second}, "transfer_target_charge", None)
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [first, second])})
		execute()
		self.assertEqual(self._post_dinner_night(res, package), 0)
		revenue = audit_report.build(PROP_A, TODAY)["periods"][0]["revenue_summary"]
		self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (30, 200, 230))
		# A second element with the same code, amount and service date is a separate entitlement.
		other = package.elements[0].as_dict()
		package.append("elements", {k: other[k] for k in (
			"element_type", "transaction_code", "allowance_basis", "unit_allowance", "included_in_rate")})
		package.elements[-1].element_name = "Lunch supplement"
		package.save(ignore_permissions=True)
		self.assertEqual(self._post_dinner_night(res, package), 1)
		self.assertEqual(self._post_dinner_night(res, package), 0)

	@staticmethod
	def _clear_legacy_transfer_fields(source, target, original, moved, old_key=None):
		# Remove the source-side batch record as well when modelling an old installation.
		if frappe.get_meta("Folio").has_field("charge_transfer_history"):
			frappe.db.set_value("Folio", source, "charge_transfer_history", None, update_modified=False)
		fields = {"idempotency_key": old_key, "transfer_group_key": None}
		if frappe.get_meta("Folio Charge").has_field("transfer_origin"):
			fields["transfer_origin"] = None
		frappe.db.set_value("Folio Charge", moved, fields)
		frappe.db.set_value("Folio Ledger Entry", {"folio": source, "source_name": original,
			"description": "TRANSFER: to " + target}, {"transfer_target_charge": None, "transfer_source_total": 0})

	def _assert_recovered_dinner(self, res, package, key, moved):
		from kamra.patches.v48.recover_package_posting_keys import recover_package_posting_keys

		for _ in range(2):
			recover_package_posting_keys()
		with self.subTest(check="recovered parts"):
			self.assertEqual([frappe.db.get_value("Folio Charge", row, "idempotency_key") for row in moved],
			                 [key] * len(moved))
		with self.subTest(check="night retry"):
			self.assertEqual(self._post_dinner_night(res, package), 0)
		revenue = audit_report.build(PROP_A, TODAY)["periods"][0]["revenue_summary"]
		self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (30, 200, 230))

	def test_package_recovery_and_exclusion_with_mixed_collations(self):
		from kamra.charge_transfer_receipts import _exclude_posting_keys
		from kamra.manager_period import STATUS_AT_POSTING
		from kamra.patches.v48.recover_package_posting_keys import recover_package_posting_keys

		res, _, source, element = self._posted_dinner_package()
		target = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charges(source, [element.name], target)
		moved, = frappe.get_doc("Folio", target).charges
		self._clear_legacy_transfer_fields(source, target, element.name, moved.name)
		frappe.db.set_value("Reservation", res.name, {"status": "No Show", "audit_status_history": "[]"})

		# Shadow only this session's fixture rows. Temporary-table creation and
		# removal preserve the test transaction, even if an assertion fails.
		tables = {
			"tabFolio": ("name", (source, target)),
			"tabFolio Charge": ("parent", (source, target)),
			"tabFolio Ledger Entry": ("folio", (source, target)),
			"tabVersion": ("docname", (source, target)),
			"tabReservation": ("name", (res.name,)),
			"tabReservation Package Allowance": ("reservation", (res.name,)),
		}
		collations = ("utf8mb4_unicode_ci", "utf8mb4_general_ci")
		original = frappe.db.sql("SELECT @@collation_connection")[0][0]
		try:
			for layout in collations:
				temporary = []
				try:
					for table, (field, values) in tables.items():
						columns = frappe.db.sql(f"SHOW FULL COLUMNS FROM `{table}`", as_dict=True)
						projection = []
						for column in columns:
							name = "`" + column.Field.replace("`", "``") + "`"
							if (column.Collation or "").startswith("utf8mb4_"):
								projection.append(f"{name} COLLATE {layout} AS {name}")
							else:
								projection.append(name)
						frappe.db._cursor.execute(
							f"CREATE TEMPORARY TABLE `{table}` (PRIMARY KEY (name)) "
							f"SELECT {', '.join(projection)} FROM `{table}` WHERE `{field}` IN %s", (values,)
						)
						temporary.append(table)
					for connection in collations:
						frappe.db.sql("SET SESSION collation_connection = %s", (connection,))
						with self.subTest(layout=layout, connection=connection, query="posting status"):
							status, actual = frappe.db.sql(
								"SELECT CASE " + STATUS_AT_POSTING + " WHEN 'No Show' THEN 1 ELSE 0 END, "
								"COLLATION(r.status) FROM `tabReservation` r "
								"CROSS JOIN (SELECT CURRENT_DATE AS posting_date) orig "
								"CROSS JOIN (SELECT CURRENT_DATE AS posting_date) fc WHERE r.name=%s", res.name
							)[0]
							self.assertEqual((status, actual), (1, layout))
						with self.subTest(layout=layout, connection=connection, query="package recovery"):
							frappe.db.set_value("Folio Charge", moved.name, "idempotency_key", None)
							recover_package_posting_keys()
							self.assertEqual(frappe.db.get_value("Folio Charge", moved.name, "idempotency_key"),
							                 element.idempotency_key)
							row = frappe._dict(charge=moved.name, src=source, legacy_key=element.idempotency_key)
							self.assertEqual(_exclude_posting_keys([row]), [])
				finally:
					for table in reversed(temporary):
						frappe.db._cursor.execute(f"DROP TEMPORARY TABLE `{table}`")
		finally:
			frappe.db.sql("SET SESSION collation_connection = %s", (original,))

	def test_legacy_moved_package_recovers_after_rename(self):
		res, package, first, element = self._posted_dinner_package()
		second = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charges(first, [element.name], second)
		moved, = frappe.get_doc("Folio", second).charges
		self._clear_legacy_transfer_fields(first, second, element.name, moved.name)
		package.package_name = "Renamed dinner package"
		package.save(ignore_permissions=True)
		self._assert_recovered_dinner(res, package, element.idempotency_key, [moved.name])

	def test_legacy_routed_package_recovers_both_moved_parts(self):
		from kamra.tests.test_routing_instructions import route

		res, package, first = self._dinner_package()
		second = folio_mod.open_window(res.name, window_no=2)
		route(["Food & Beverage"], reservation=res.name, target_type="Window", target_window=2,
		      limit_type="Amount", limit_value=15)
		self.assertEqual(self._post_dinner_night(res, package), 1)
		parts = frappe.get_all("Folio Charge", filters={"reservation": res.name, "amount": 15},
		                       fields=["name", "parent", "idempotency_key"], order_by="parent")
		self.assertEqual({row.parent for row in parts}, {first, second})
		key, = {row.idempotency_key for row in parts}
		third = folio_mod.open_window(res.name, window_no=3)
		moved = []
		for part in parts:
			folio_mod.transfer_charges(part.parent, [part.name], third)
			row, = [c for c in frappe.get_doc("Folio", third).charges if c.name not in moved]
			self._clear_legacy_transfer_fields(part.parent, third, part.name, row.name)
			moved.append(row.name)
		self._assert_recovered_dinner(res, package, key, moved)

	def test_legacy_package_moved_to_another_stay_keeps_original_allowance(self):
		from kamra import api, packages
		from kamra.patches.v48.recover_package_posting_keys import execute

		stay, package, first, element = self._posted_dinner_package()
		payer = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                         room=make_room(PROP_A, self.rt, "102"))
		other = frappe.copy_doc(package)
		other.package_name = "Payer's dinner package"
		other.elements[0].element_name = "Second dinner"
		other.insert(ignore_permissions=True)
		provision, = packages.split_package_night(payer, other, 0, TODAY)["elements"]
		packages._ensure_allowance_record(payer, other, provision, str(TODAY))
		target = api.transfer_folio_charges(first, [element.name], to_reservation=payer.name,
		                                    reason="Second stay pays for dinner")["to_folio"]
		moved, = frappe.get_doc("Folio", target).charges
		self.assertEqual(moved.reservation, payer.name)
		self._clear_legacy_transfer_fields(first, target, element.name, moved.name)
		execute()
		execute()
		self.assertEqual(frappe.db.get_value("Folio Charge", moved.name, "idempotency_key"), element.idempotency_key)
		self.assertEqual(self._post_dinner_night(stay, package), 0)
		self.assertEqual(self._post_dinner_night(payer, other), 1)
		self.assertEqual(self._post_dinner_night(payer, other), 0)

	def test_cross_stay_package_recovers_with_prefixed_transfer_key(self):
		from kamra import api
		from kamra.patches.v48 import backfill_charge_transfer_receipts, recover_package_posting_keys

		stay, package, source, dinner = self._posted_dinner_package()
		payer = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                         room=make_room(PROP_A, self.rt, "102"))
		retry = "pkg:move-A"
		args = {"to_reservation": payer.name, "reason": "Second stay pays for dinner", "idempotency_key": retry}
		original = api.transfer_folio_charges(source, [dinner.name], **args)
		target = original["to_folio"]
		moved, = frappe.get_doc("Folio", target).charges
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": target, "transfer_group_key": retry})
		frappe.db.set_value("Agent Action Log", receipt, {"transfer_group_key": None, "after_snapshot": None})
		self._clear_legacy_transfer_fields(source, target, dinner.name, moved.name, old_key=retry)
		# The original receiving child can answer a retry before migration.
		replayed = dict(original, idempotent_replay=1)
		self.assertEqual(api.transfer_folio_charges(source, [dinner.name], **args), replayed)
		for _ in range(2):
			recover_package_posting_keys.execute()
			backfill_charge_transfer_receipts.execute()
		moved.reload()
		with self.subTest(check="posting and transfer keys"):
			self.assertEqual((moved.idempotency_key, moved.transfer_group_key), (dinner.idempotency_key, retry))
		with self.subTest(check="original stay night retry"):
			self.assertEqual(self._post_dinner_night(stay, package), 0)
		second = folio_mod.open_window(payer.name, window_no=2)
		api.transfer_folio_charges(target, [moved.name], to_folio=second, idempotency_key="move-B")
		self.assertEqual(api.transfer_folio_charges(source, [dinner.name], **args), replayed)

	def test_package_posting_key_cannot_replay_an_unkeyed_move(self):
		from kamra import api

		stay, _, source, dinner = self._posted_dinner_package()
		second = folio_mod.open_window(stay.name, window_no=2)
		third = folio_mod.open_window(stay.name, window_no=3)
		api.transfer_folio_charges(source, [dinner.name], to_folio=second)
		moved, = frappe.get_doc("Folio", second).charges
		self.assertEqual(moved.idempotency_key, dinner.idempotency_key)
		self.assertFalse(moved.transfer_group_key)
		with self.assertRaisesRegex(frappe.ValidationError, f"Charge {dinner.name} not found on {source}"):
			api.transfer_folio_charges(source, [dinner.name], to_folio=third, idempotency_key=dinner.idempotency_key)

		# Explicitly supplying that same string on a later move creates a real retry key.
		args = {"to_folio": third, "idempotency_key": dinner.idempotency_key}
		result = api.transfer_folio_charges(second, [moved.name], **args)
		self.assertEqual(result["to_folio"], third)
		frappe.db.delete("Agent Action Log", {"reference_name": third, "transfer_group_key": dinner.idempotency_key})
		self.assertEqual(api.transfer_folio_charges(second, [moved.name], **args), dict(result, idempotent_replay=1))

	def test_legacy_voided_package_move_does_not_block_replacement(self):
		res, package, first, element = self._posted_dinner_package()
		second = folio_mod.open_window(res.name, window_no=2)
		folio_mod.transfer_charges(first, [element.name], second)
		voided, = frappe.get_doc("Folio", second).charges
		self._clear_legacy_transfer_fields(first, second, element.name, voided.name)
		folio_mod.void_charge(second, voided.name, "Replace this dinner")
		self.assertEqual(self._post_dinner_night(res, package), 1)
		replacement, = [c for c in frappe.get_doc("Folio", first).charges if c.amount == 30]
		folio_mod.transfer_charges(first, [replacement.name], second)
		standing, = [c for c in frappe.get_doc("Folio", second).charges if c.amount == 30 and c.name != voided.name]
		self._clear_legacy_transfer_fields(first, second, replacement.name, standing.name)
		self._assert_recovered_dinner(res, package, element.idempotency_key, [standing.name])
		self.assertFalse(frappe.db.get_value("Folio Charge", voided.name, "idempotency_key"))

	def _replay_legacy_room_charge_move(self, rate, key, *, auto_posted=False):
		from kamra import api
		from kamra.ledger import save_folio
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		res, first = self._daily_folio()
		doc = frappe.get_doc("Folio", first)
		charge = doc.append("charges", {"posting_date": TODAY, "charge_type": "Room", "description": "Room night",
		                                "reservation": res.name, "qty": 1, "rate": rate, "amount": rate,
		                                "auto_posted": int(auto_posted)})
		save_folio(doc)
		second = folio_mod.open_window(res.name, window_no=2)
		args = {"to_folio": second, "idempotency_key": key}
		original = api.transfer_folio_charges(first, [charge.name], **args)
		moved, = frappe.get_doc("Folio", second).charges
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": second, "transfer_group_key": key})
		frappe.db.set_value("Agent Action Log", receipt, {"transfer_group_key": None, "after_snapshot": None})
		self._clear_legacy_transfer_fields(first, second, charge.name, moved.name, key)
		if rate == 0:
			self.assertFalse(frappe.db.exists("Folio Ledger Entry", {"source_name": charge.name,
			                                                        "description": "TRANSFER: to " + second}))
		with self.subTest(check="legacy fallback before backfill"):
			self.assertEqual(api.transfer_folio_charges(first, [charge.name], **args),
			                 dict(original, idempotent_replay=1))
		execute()
		execute()
		with self.subTest(check="durable receipt"):
			self.assertEqual(frappe.db.get_value("Agent Action Log", receipt, "transfer_group_key"), key)
		third = folio_mod.open_window(res.name, window_no=3)
		api.transfer_folio_charges(second, [moved.name], to_folio=third, idempotency_key="move-B")
		self.assertEqual(api.transfer_folio_charges(first, [charge.name], **args), dict(original, idempotent_replay=1))

	def test_legacy_zero_rate_transfer_replays_after_next_move(self):
		self._replay_legacy_room_charge_move(0, "move-A")

	def test_legacy_transfer_retry_key_with_package_prefix_replays(self):
		self._replay_legacy_room_charge_move(30, "pkg:move-A")

	def test_auto_posted_transfer_with_unowned_package_shaped_retry_key(self):
		key = "pkg:batch:meal:stay"
		self.assertFalse(frappe.db.exists("Reservation Package Allowance", {"idempotency_key": key}))
		self._replay_legacy_room_charge_move(30, key, auto_posted=True)

	def test_transfer_retry_key_is_scoped_to_its_source_folio(self):
		from kamra import api

		stay, first = self._daily_folio()
		second, third, fourth = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3, 4)]
		requests = []
		for source, target in ((first, second), (third, fourth)):
			api.add_folio_charge(source, "Laundry", "Laundry", 30, gst_rate=0)
			row, = frappe.get_doc("Folio", source).charges
			args = {"to_folio": target, "idempotency_key": "retry-A"}
			result = api.transfer_folio_charges(source, [row.name], **args)
			self.assertEqual(result, {"ok": True, "moved": 1, "to_folio": target})
			self.assertFalse(frappe.get_doc("Folio", source).charges)
			self.assertEqual(len(frappe.get_doc("Folio", target).charges), 1)
			requests.append((source, row.name, args, result))
		for source, original, args, result in requests:
			target = result["to_folio"]
			moved, = frappe.get_doc("Folio", target).charges
			receipt = frappe.db.get_value("Agent Action Log", {"reference_name": target, "transfer_group_key": "retry-A"})
			# A modern exact replay is independent of the receipt.
			frappe.db.savepoint("scoped_replay")
			frappe.db.delete("Agent Action Log", {"name": receipt})
			self.assertEqual(api.transfer_folio_charges(source, [original], **args), dict(result, idempotent_replay=1))
			frappe.db.rollback(save_point="scoped_replay")
			# The older row needs the original batch audit to establish completeness.
			frappe.db.set_value("Agent Action Log", receipt, {"transfer_group_key": None, "after_snapshot": None})
			self._clear_legacy_transfer_fields(source, target, original, moved.name, old_key="retry-A")
			self.assertEqual(api.transfer_folio_charges(source, [original], **args), dict(result, idempotent_replay=1))
			frappe.db.delete("Agent Action Log", {"name": receipt})
			frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": target})
			with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
				api.transfer_folio_charges(source, [original], **args)

	def test_package_room_retry_without_allowance_on_service_night(self):
		from kamra import api, packages
		from kamra.ledger import save_folio
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		stay, package, source = self._dinner_package()
		package.elements[0].posting_rhythm = "Last Night"
		package.save(ignore_permissions=True)
		folios = {}
		packages.post_package_night_split(stay, package, 100, 0, TODAY, folios=folios, room_desc="Room")
		for doc in folios.values():
			save_folio(doc)
		room, = [c for c in frappe.get_doc("Folio", source).charges if c.charge_type == "Room"]
		self.assertFalse(frappe.db.exists("Reservation Package Allowance",
		                                  {"reservation": stay.name, "business_date": TODAY}))
		second = folio_mod.open_window(stay.name, window_no=2)
		third = folio_mod.open_window(stay.name, window_no=3)
		api.transfer_folio_charges(source, [room.name], to_folio=second)
		moved, = frappe.get_doc("Folio", second).charges
		self._clear_legacy_transfer_fields(source, second, room.name, moved.name, old_key=room.idempotency_key)
		for migrated in (False, True):
			if migrated:
				execute()
				execute()
			with self.subTest(migrated=migrated), self.assertRaisesRegex(frappe.ValidationError, "not found"):
				api.transfer_folio_charges(source, [room.name], to_folio=third, idempotency_key=room.idempotency_key)

	def test_other_stays_allowance_key_can_replay_cross_stay_transfer(self):
		from kamra import api
		from kamra.ledger import save_folio
		from kamra.tests.audit_fixtures import guest_folio
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		payer, _, target, dinner = self._posted_dinner_package()
		stay = make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                        room=make_room(PROP_A, self.rt, "102"))
		source = guest_folio(stay.name)
		doc = frappe.get_doc("Folio", source)
		charge = doc.append("charges", {"posting_date": TODAY, "charge_type": "Room", "description": "Room",
		                                "reservation": stay.name, "qty": 1, "rate": 30, "amount": 30, "auto_posted": 1})
		save_folio(doc)
		key = dinner.idempotency_key
		args = {"to_reservation": payer.name, "reason": "Second stay pays", "idempotency_key": key}
		original = api.transfer_folio_charges(source, [charge.name], **args)
		moved = frappe.db.get_value("Folio Charge", {"parent": target, "transfer_group_key": key})
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": target, "transfer_group_key": key})
		frappe.db.set_value("Agent Action Log", receipt, {"transfer_group_key": None, "after_snapshot": None})
		self._clear_legacy_transfer_fields(source, target, charge.name, moved, old_key=key)
		with self.subTest(check="legacy"):
			self.assertEqual(api.transfer_folio_charges(source, [charge.name], **args), dict(original, idempotent_replay=1))
		execute()
		execute()
		with self.subTest(check="backfill"):
			self.assertEqual(frappe.db.get_value("Agent Action Log", receipt, "transfer_group_key"), key)
		third = folio_mod.open_window(payer.name, window_no=2)
		api.transfer_folio_charges(target, [moved], to_folio=third, idempotency_key="move-again")
		self.assertEqual(api.transfer_folio_charges(source, [charge.name], **args), dict(original, idempotent_replay=1))

	def _append_transfer_line(self, source, rate):
		from kamra.ledger import save_folio

		doc = frappe.get_doc("Folio", source)
		row = doc.append("charges", {"posting_date": TODAY, "charge_type": "Laundry", "description": "Laundry",
		                             "qty": 1, "rate": rate, "amount": rate, "reservation": doc.reservation})
		save_folio(doc)
		return row.name

	def test_receipt_free_replay_skips_void_pairs(self):
		self._check_void_pair_replay(False)

	def test_receipt_free_replay_of_mixed_zero_and_nonzero_batch(self):
		self._check_void_pair_replay(True)

	def _check_void_pair_replay(self, include_zero):
		from kamra import api

		stay, source = self._daily_folio()
		target = folio_mod.open_window(stay.name, window_no=2)
		voided = self._append_transfer_line(source, 15)
		folio_mod.void_charge(source, voided, "No service")
		standing = self._append_transfer_line(source, 30)
		if include_zero:
			self._append_transfer_line(source, 0)
		selection = [c.name for c in frappe.get_doc("Folio", source).charges]
		args = {"to_folio": target, "idempotency_key": "mixed"}
		result = api.transfer_folio_charges(source, selection, **args)
		self.assertEqual(result["moved"], 2 if include_zero else 1)
		replay = dict(result, idempotent_replay=1)
		self.assertEqual(api.transfer_folio_charges(source, selection, **args), replay)
		frappe.db.delete("Agent Action Log", {"reference_name": target, "transfer_group_key": "mixed"})
		self.assertEqual(api.transfer_folio_charges(source, selection, **args), replay)
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(source, [standing, "missing-line"], **args)

	def test_zero_price_replay_keeps_source_and_selection_identity(self):
		from kamra import api

		stay, first = self._daily_folio()
		second, third, fourth = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3, 4)]
		requests = []
		for source, target in ((first, second), (third, fourth)):
			row = self._append_transfer_line(source, 0)
			args = {"to_folio": target, "idempotency_key": "zero"}
			result = api.transfer_folio_charges(source, [row], **args)
			self.assertEqual(result, {"ok": True, "moved": 1, "to_folio": target})
			requests.append((source, row, args, result))
			frappe.db.delete("Agent Action Log", {"reference_name": target, "transfer_group_key": "zero"})
		for source, row, args, result in requests:
			with self.subTest(source=source):
				self.assertEqual(api.transfer_folio_charges(source, [row], **args), dict(result, idempotent_replay=1))
			with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
				api.transfer_folio_charges(source, ["unknown-charge"], **args)

	def _check_transfer_retry_identity(self, rate, batch_size, *, legacy=False):
		from kamra import api

		stay, source = self._daily_folio()
		target = folio_mod.open_window(stay.name, window_no=2)
		other = folio_mod.open_window(stay.name, window_no=3)
		voided = self._append_transfer_line(source, 15)
		folio_mod.void_charge(source, voided, "No service")
		pair = sorted(folio_mod.void_pairs(frappe.get_doc("Folio", source)))
		moved = [self._append_transfer_line(source, rate) for _ in range(batch_size)]
		standing = self._append_transfer_line(source, rate)
		key = "retry-1"

		def transfer(rows, destination):
			return api.transfer_folio_charges(source, rows, to_folio=destination, idempotency_key=key)

		result = transfer(moved + pair, target)
		expected = {"ok": True, "moved": batch_size, "to_folio": target}
		self.assertEqual(result, expected)
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": target, "transfer_group_key": key})
		received = frappe.get_doc("Folio", target).charges
		if legacy:
			for old, new in zip(moved, received, strict=True):
				self._clear_legacy_transfer_fields(source, target, old, new.name, old_key=key)
			frappe.db.set_value("Agent Action Log", receipt, "after_snapshot",
			                    frappe.as_json({"from_folio": source, "moved": batch_size}))

		for receipt_present in (True, False):
			if not receipt_present:
				if legacy:
					# Pre-receipt installations still logged an unkeyed transfer audit event.
					frappe.db.set_value("Agent Action Log", receipt, {"transfer_group_key": None, "after_snapshot": None})
				else:
					frappe.db.delete("Agent Action Log", {"name": receipt})
			for rows in (moved, pair + list(reversed(moved))):
				with self.subTest(receipt=receipt_present, exact=rows):
					self.assertEqual(transfer(rows, target), dict(expected, idempotent_replay=1))

			conflicts = [("different charge", [standing], target), ("superset", moved + [standing], target),
			             ("different destination", moved, other)]
			if batch_size > 1:
				conflicts.append(("subset", moved[:1], target))
			for case, rows, destination in conflicts:
				with self.subTest(receipt=receipt_present, case=case):
					# Isolate each attempt: a bad retry on the RED implementation can move a real row.
					frappe.db.savepoint("retry_identity_case")
					try:
						with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
							transfer(rows, destination)
						self.assertEqual(frappe.db.get_value("Folio Charge", standing, "parent"), source)
						self.assertEqual({c.name for c in frappe.get_doc("Folio", target).charges},
						                 {c.name for c in received})
						self.assertFalse(frappe.get_doc("Folio", other).charges)
					finally:
						frappe.db.rollback(save_point="retry_identity_case")

	def test_single_transfer_retry_identity(self):
		self._check_transfer_retry_identity(30, 1)

	def test_zero_price_single_transfer_retry_identity(self):
		self._check_transfer_retry_identity(0, 1)

	def test_batch_transfer_retry_identity(self):
		self._check_transfer_retry_identity(30, 2)

	def test_zero_price_batch_transfer_retry_identity(self):
		self._check_transfer_retry_identity(0, 2)

	def test_legacy_batch_transfer_retry_identity(self):
		self._check_transfer_retry_identity(30, 2, legacy=True)

	def test_legacy_zero_price_transfer_retry_identity(self):
		self._check_transfer_retry_identity(0, 1, legacy=True)

	def test_legacy_zero_transfer_cannot_reuse_key_after_all_audits_are_pruned(self):
		from kamra import api

		stay, source = self._daily_folio()
		target = folio_mod.open_window(stay.name, window_no=2)
		first, second = [self._append_transfer_line(source, 0) for _ in range(2)]
		args = {"to_folio": target, "idempotency_key": "old-zero"}
		api.transfer_folio_charges(source, [first], **args)
		received, = frappe.get_doc("Folio", target).charges
		self._clear_legacy_transfer_fields(source, target, first, received.name, old_key="old-zero")
		frappe.db.delete("Agent Action Log", {"reference_name": target, "action_type": "transfer_charges"})
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [source, target])})
		# The old zero posting has no reversal to identify its receiving child.
		# Incomplete evidence must never authorize another standing charge.
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(source, [second], **args)
		self.assertEqual(frappe.db.get_value("Folio Charge", second, "parent"), source)

	def test_receipt_free_batch_identity_survives_one_onward_move(self):
		from kamra import api

		stay, source = self._daily_folio()
		target = folio_mod.open_window(stay.name, window_no=2)
		third = folio_mod.open_window(stay.name, window_no=3)
		originals = [self._append_transfer_line(source, rate) for rate in (0, 30)]
		args = {"to_folio": target, "idempotency_key": "mixed-batch"}
		result = api.transfer_folio_charges(source, originals, **args)
		zero = frappe.db.get_value("Folio Charge", {"parent": target, "amount": 0})
		api.transfer_folio_charges(target, [zero], to_folio=third, idempotency_key="onward")
		frappe.db.delete("Agent Action Log", {"reference_name": target, "transfer_group_key": "mixed-batch"})
		with self.subTest(case="exact original batch"):
			self.assertEqual(api.transfer_folio_charges(source, originals, **args), dict(result, idempotent_replay=1))
		with self.subTest(case="surviving subset"):
			with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
				api.transfer_folio_charges(source, originals[1:], **args)

	def _onward_transfer_fixture(self, rate, *, keyed_first=True):
		from kamra import api

		stay, source = self._daily_folio()
		second, third, fourth = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3, 4)]
		first, other = [self._append_transfer_line(source, rate) for _ in range(2)]
		api.transfer_folio_charges(source, [first], to_folio=second, idempotency_key="K1" if keyed_first else None)
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": second, "action_type": "transfer_charges"})
		for origin, destination, key in ((second, third, "onward" if rate else None),
		                                 (third, fourth, None if rate else "onward")):
			received, = frappe.get_doc("Folio", origin).charges
			api.transfer_folio_charges(origin, [received.name], to_folio=destination, idempotency_key=key)
		return source, second, third, first, other, receipt

	def _check_onward_replay(self, rate):
		from kamra import api

		src, dst, third, first, other, receipt = self._onward_transfer_fixture(rate)
		for state in ("present", "count only", "removed"):
			if state == "count only":
				frappe.db.set_value("Agent Action Log", receipt, "after_snapshot",
				                    frappe.as_json({"from_folio": src, "moved": 1}))
			elif state == "removed":
				frappe.db.delete("Agent Action Log", {"name": receipt})
			with self.subTest(state=state, case="original"):
				self.assertEqual(api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="K1"),
				                 {"ok": True, "moved": 1, "to_folio": dst, "idempotent_replay": 1})
			for selection, destination in (([other], dst), ([first, other], dst), ([first], third)):
				with self.subTest(state=state, selection=selection, destination=destination):
					frappe.db.savepoint("standing_retry")
					try:
						with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
							api.transfer_folio_charges(src, selection, to_folio=destination, idempotency_key="K1")
						self.assertEqual(frappe.db.get_value("Folio Charge", other, "parent"), src)
					finally:
						frappe.db.rollback(save_point="standing_retry")
			for other_key in ("K2", None):
				with self.subTest(state=state, separately_moved=other_key):
					frappe.db.savepoint("separate_move")
					try:
						api.transfer_folio_charges(src, [other], to_folio=dst, idempotency_key=other_key)
						with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
							api.transfer_folio_charges(src, [other], to_folio=dst, idempotency_key="K1")
					finally:
						frappe.db.rollback(save_point="separate_move")

	def test_transfer_identity_after_last_nonzero_receiver_moves_onward(self):
		self._check_onward_replay(30)

	def test_transfer_identity_after_last_zero_receiver_moves_onward(self):
		self._check_onward_replay(0)

	def test_legacy_count_only_receipt_requires_positive_key_evidence(self):
		from kamra import api

		# Model an old transfer whose only retained keyed record is a count.
		src, dst, _, first, other, receipt = self._onward_transfer_fixture(30, keyed_first=False)
		frappe.db.set_value("Agent Action Log", receipt, {
			"transfer_group_key": "K1", "after_snapshot": frappe.as_json({"from_folio": src, "moved": 1})})
		api.transfer_folio_charges(src, [other], to_folio=dst, idempotency_key="K2")
		for charge in (first, other):
			with self.subTest(charge=charge):
				with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
					api.transfer_folio_charges(src, [charge], to_folio=dst, idempotency_key="K1")

	def test_backfill_preserves_preupgrade_receiver_digest_after_onward_move(self):
		from kamra import api
		from kamra.charge_transfer_receipts import selection_digest
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		stay, src = self._daily_folio()
		dst, onward = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3)]
		first = self._append_transfer_line(src, 0)
		api.transfer_folio_charges(src, [first], to_folio=dst)
		received, = frappe.get_doc("Folio", dst).charges
		# R18 stores the full digest on the child, even if its audit receipt was pruned.
		frappe.db.set_value("Folio Charge", received.name, {
			"transfer_group_key": "old-key", "transfer_origin": frappe.as_json({
				"folio": src, "charge": first, "batch": selection_digest({first})})})
		frappe.db.delete("Agent Action Log", {"reference_name": dst, "action_type": "transfer_charges"})
		execute()
		execute()
		api.transfer_folio_charges(dst, [received.name], to_folio=onward)
		self.assertEqual(api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="old-key"),
		                 {"ok": True, "moved": 1, "to_folio": dst, "idempotent_replay": 1})

	def _preupgrade_onward_batch(self, size, *, digest, keep_added):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		stay, src = self._daily_folio()
		dst, onward = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3)]
		originals = [self._append_transfer_line(src, 30) for _ in range(size)]
		standing = self._append_transfer_line(src, 30)
		args = {"to_folio": dst, "idempotency_key": "old-batch"}
		result = api.transfer_folio_charges(src, originals, **args)
		frappe.db.set_value("Folio", src, "charge_transfer_history", None)
		added = []
		for row in frappe.get_doc("Folio", dst).charges:
			if not digest:
				origin = frappe.parse_json(row.transfer_origin)
				del origin["batch"]
				row.db_set("transfer_origin", frappe.as_json(origin))
			added.append(["charges", row.as_dict()])
		api.transfer_folio_charges(dst, [added[-1][1]["name"]], to_folio=onward)
		frappe.db.delete("Agent Action Log", {"reference_name": dst, "transfer_group_key": "old-batch"})
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": dst})
		if keep_added:
			frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": dst,
			                "data": frappe.as_json({"added": added, "removed": [], "row_changed": []})}).db_insert()
		for _ in range(2):
			execute()
		return src, args, originals, standing, dict(result, idempotent_replay=1)

	def test_added_version_recovers_key_after_only_receiver_moves_onward(self):
		from kamra import api

		src, args, originals, standing, replay = self._preupgrade_onward_batch(1, digest=True, keep_added=True)
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, [standing], **args)
		self.assertEqual(frappe.db.get_value("Folio Charge", standing, "parent"), src)
		self.assertEqual(api.transfer_folio_charges(src, originals, **args), replay)

	def test_predigest_added_version_proves_complete_batch(self):
		from kamra import api

		src, args, originals, _, replay = self._preupgrade_onward_batch(2, digest=False, keep_added=True)
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, originals[:1], **args)
		self.assertEqual(api.transfer_folio_charges(src, originals, **args), replay)

	def test_predigest_survivor_without_version_cannot_authorize_replay(self):
		from kamra import api

		src, args, originals, standing, _ = self._preupgrade_onward_batch(2, digest=False, keep_added=False)
		for selection in (originals[:1], originals, [standing]):
			with self.subTest(selection=selection):
				with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
					api.transfer_folio_charges(src, selection, **args)
		self.assertEqual(frappe.db.get_value("Folio Charge", standing, "parent"), src)

	def test_conflicting_added_and_removed_transfer_digests_reserve_key(self):
		from kamra import api
		from kamra.charge_transfer_receipts import selection_digest
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		src, args, originals, standing, _ = self._preupgrade_onward_batch(1, digest=True, keep_added=True)
		target = args["to_folio"]
		version = frappe.db.get_value("Version", {"ref_doctype": "Folio", "docname": target}, "data")
		removed = frappe.parse_json(version)["added"]
		origin = {"folio": src, "charge": standing, "batch": selection_digest([standing])}
		removed[0][1]["transfer_origin"] = frappe.as_json(origin)
		frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": target,
		                "data": frappe.as_json({"removed": removed})}).db_insert()
		for _ in range(2):
			execute()
		for selection in (originals, [standing]):
			with self.subTest(selection=selection):
				with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
					api.transfer_folio_charges(src, selection, **args)
		# Once proven, a conflict remains closed even after the contradictory snapshot is pruned.
		frappe.db.sql("""DELETE FROM `tabVersion` WHERE ref_doctype='Folio' AND docname=%s
		                 AND JSON_LENGTH(data,'$.removed')>0""", target)
		execute()
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, originals, **args)

	def test_removed_transfer_digest_cannot_drop_another_observed_member(self):
		from kamra import api
		from kamra.charge_transfer_receipts import selection_digest
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		src, args, originals, _, _ = self._preupgrade_onward_batch(2, digest=False, keep_added=True)
		dst = args["to_folio"]
		snapshot = frappe.db.get_value("Version", {"ref_doctype": "Folio", "docname": dst}, "data")
		first, second = frappe.parse_json(snapshot)["added"]
		onward = frappe.db.get_value("Folio", {"reservation": frappe.db.get_value("Folio", src, "reservation"),
		                                      "window_no": 3})
		api.transfer_folio_charges(dst, [first[1]["name"]], to_folio=onward)
		frappe.db.set_value("Folio", src, "charge_transfer_history", None)
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": dst})
		origin = frappe.parse_json(second[1]["transfer_origin"])
		origin["batch"] = selection_digest([origin["charge"]])
		second[1]["transfer_origin"] = frappe.as_json(origin)
		for row in (first, second):
			frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": dst,
			                "data": frappe.as_json({"removed": [row]})}).db_insert()
		for _ in range(2):
			execute()
		for selection in ([origin["charge"]], originals):
			with self.subTest(selection=selection):
				with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
					api.transfer_folio_charges(src, selection, **args)

	def test_legacy_null_transfer_stays_closed_after_conflicting_removal_pruned(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		src, args, originals, _, _ = self._preupgrade_onward_batch(1, digest=True, keep_added=True)
		# Legacy state after pruning the contradictory removal: the addition survives
		# but the old patch's null does not say why the key was reserved.
		key = args["idempotency_key"]
		frappe.db.set_value("Folio", src, "charge_transfer_history", frappe.as_json({key: None}))
		for _ in range(2):
			execute()
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, originals, **args)

	def test_unresolved_count_only_transfer_recovers_from_proven_addition(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		stay, src = self._daily_folio()
		dst, onward = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3)]
		first = self._append_transfer_line(src, 30)
		args = {"to_folio": dst, "idempotency_key": "K1"}
		api.transfer_folio_charges(src, [first], **args)
		received, = frappe.get_doc("Folio", dst).charges
		addition = frappe.as_json({"added": [["charges", received.as_dict()]]})
		api.transfer_folio_charges(dst, [received.name], to_folio=onward)
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": dst, "transfer_group_key": "K1"})
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": dst})
		frappe.db.set_value("Folio", src, "charge_transfer_history", None)
		frappe.db.set_value("Agent Action Log", receipt, "after_snapshot",
		                    frappe.as_json({"from_folio": src, "moved": 1}))
		execute()
		binding = frappe.parse_json(frappe.db.get_value("Folio", src, "charge_transfer_history"))["K1"]
		self.assertTrue(binding.get("unresolved"))
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, [first], **args)
		frappe.db.delete("Agent Action Log", {"name": receipt})
		frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": dst,
		                "data": addition}).db_insert()
		for _ in range(2):
			execute()
			self.assertEqual(api.transfer_folio_charges(src, [first], **args),
			                 {"ok": True, "moved": 1, "to_folio": dst, "idempotent_replay": 1})

	def test_duplicate_transfer_receipts_stay_conflicted_after_pruning(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		src, dst, _, first, _, receipt = self._onward_transfer_fixture(30)
		duplicate = frappe.copy_doc(frappe.get_doc("Agent Action Log", receipt))
		duplicate.after_snapshot = frappe.as_json({"from_folio": src, "moved": 1})
		duplicate.transfer_group_key = "K1"
		duplicate.db_insert()
		args = {"to_folio": dst, "idempotency_key": "K1"}
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, [first], **args)
		execute()
		execute()
		frappe.db.delete("Agent Action Log", {"name": ("in", [receipt, duplicate.name])})
		execute()
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, [first], **args)

	def _transfer_with_destination_snapshot(self):
		from kamra import api

		stay, src = self._daily_folio()
		dst, third = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3)]
		first, second = [self._append_transfer_line(src, 30) for _ in range(2)]
		api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="K1")
		child, = frappe.get_doc("Folio", dst).charges
		frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": dst,
		                "data": frappe.as_json({"added": [["charges", child.as_dict()]]})}).db_insert()
		return src, dst, third, first, second, child

	def test_snapshot_on_previous_destination_prevents_fresh_key_reuse(self):
		from kamra import api

		src, dst, third, first, second, child = self._transfer_with_destination_snapshot()
		api.transfer_folio_charges(dst, [child.name], to_folio=third)
		frappe.db.delete("Agent Action Log", {"reference_name": dst, "transfer_group_key": "K1"})
		frappe.db.set_value("Folio", src, "charge_transfer_history", None)
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, [second], to_folio=third, idempotency_key="K1")
		self.assertEqual(frappe.db.get_value("Folio Charge", second, "parent"), src)
		self.assertEqual(api.transfer_folio_charges(src, [first], to_folio=dst, idempotency_key="K1"),
		                 {"ok": True, "moved": 1, "to_folio": dst, "idempotent_replay": 1})

	def test_snapshot_on_other_destination_conflicts_with_receipt_and_source_history(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		src, dst, third, first, second, child = self._transfer_with_destination_snapshot()
		args = {"to_folio": dst, "idempotency_key": "K1"}
		self.assertEqual(api.transfer_folio_charges(src, [first], **args)["idempotent_replay"], 1)
		removed = child.as_dict()
		removed.update({"parent": third, "transfer_origin": frappe.as_json({"folio": src, "charge": second})})
		version = frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": third,
		                          "data": frappe.as_json({"removed": [["charges", removed]]})})
		version.db_insert()
		with self.subTest(stage="live"):
			with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
				api.transfer_folio_charges(src, [first], **args)
		execute()
		execute()
		frappe.db.delete("Version", {"name": version.name})
		with self.subTest(stage="after backfill and pruning"):
			with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
				api.transfer_folio_charges(src, [first], **args)

	def test_live_replay_rejects_replaced_backfilled_receipt(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		src, dst, _, first, _, receipt = self._onward_transfer_fixture(30)
		args = {"to_folio": dst, "idempotency_key": "K1"}
		execute()
		self.assertEqual(api.transfer_folio_charges(src, [first], **args)["idempotent_replay"], 1)
		replacement = frappe.copy_doc(frappe.get_doc("Agent Action Log", receipt))
		replacement.after_snapshot = frappe.as_json({"from_folio": src, "moved": 1})
		replacement.transfer_group_key = "K1"
		replacement.db_insert()
		frappe.db.delete("Agent Action Log", {"name": receipt})
		with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
			api.transfer_folio_charges(src, [first], **args)

	def test_receiver_snapshots_require_one_to_one_charge_mapping(self):
		from kamra import api
		from kamra.patches.v48.backfill_charge_transfer_receipts import execute

		stay, src = self._daily_folio()
		dst, onward = [folio_mod.open_window(stay.name, window_no=n) for n in (2, 3)]
		a, b, c = [self._append_transfer_line(src, 30) for _ in range(3)]
		args = {"to_folio": dst, "idempotency_key": "batch"}
		api.transfer_folio_charges(src, [a, b], **args)
		receivers = {frappe.parse_json(r.transfer_origin)["charge"]: r.name for r in frappe.get_doc("Folio", dst).charges}
		x, y = receivers[a], receivers[b]
		api.transfer_folio_charges(dst, [x, y], to_folio=onward)
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": dst, "transfer_group_key": "batch"})
		frappe.db.set_value("Agent Action Log", receipt, "after_snapshot", frappe.as_json({"from_folio": src, "moved": 2}))
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": dst})

		def snapshot(section, pairs):
			rows = [["charges", {"name": child, "transfer_group_key": "batch",
			                     "transfer_origin": frappe.as_json({"folio": src, "charge": original})}]
			        for child, original in pairs]
			frappe.get_doc({"doctype": "Version", "ref_doctype": "Folio", "docname": dst,
			                "data": frappe.as_json({section: rows})}).db_insert()

		for case, first_section, first_pairs, second_pair, bad_selection in (
			("one receiver names two originals", "removed", [(x, a)], (x, c), [a, c]),
			("one original names two receivers", "added", [(x, a), (y, b)], (y, a), [a, b]),
		):
			frappe.db.savepoint("receiver_evidence")
			try:
				snapshot(first_section, first_pairs)
				snapshot("removed", [second_pair])
				with self.subTest(case=case, stage="live"):
					with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
						api.transfer_folio_charges(src, [a, b], **args)
				# Simulate a pre-upgrade count-only receipt. Nothing else names the full batch.
				frappe.db.set_value("Folio", src, "charge_transfer_history", None)
				execute()
				execute()
				frappe.db.delete("Agent Action Log", {"name": receipt})
				frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": dst})
				with self.subTest(case=case, stage="after pruning"):
					with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
						api.transfer_folio_charges(src, bad_selection, **args)
			finally:
				frappe.db.rollback(save_point="receiver_evidence")

		# The two observations can also be separated by pruning between backfills.
		frappe.db.savepoint("pruned_receiver")
		try:
			frappe.db.set_value("Folio", src, "charge_transfer_history", None)
			snapshot("removed", [(x, a)])
			execute()
			frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": dst})
			snapshot("removed", [(x, c)])
			execute()
			frappe.db.delete("Agent Action Log", {"name": receipt})
			with self.assertRaisesRegex(frappe.ValidationError, "already belongs to a different transfer"):
				api.transfer_folio_charges(src, [a, c], **args)
		finally:
			frappe.db.rollback(save_point="pruned_receiver")

		# Seeing the same pair on arrival and departure corroborates the transfer.
		snapshot("added", [(x, a), (y, b)])
		snapshot("removed", [(x, a), (y, b)])
		execute()
		self.assertEqual(api.transfer_folio_charges(src, [a, b], **args)["idempotent_replay"], 1)

	def test_legacy_keyed_batch_replays_without_target_links(self):
		from kamra import api
		from kamra.patches.v48 import backfill_charge_transfer_receipts as receipts
		from kamra.patches.v48.recover_package_posting_keys import recover_package_posting_keys

		res, package, first, element = self._posted_dinner_package()
		sale, = [c for c in frappe.get_doc("Folio", first).charges if c.native_pos_order]
		request_rows = [element.name, sale.name]
		second = folio_mod.open_window(res.name, window_no=2)
		args = {"to_folio": second, "idempotency_key": "move-A"}
		result = api.transfer_folio_charges(first, request_rows, **args)
		receipt = frappe.db.get_value("Agent Action Log", {"reference_name": second, "transfer_group_key": "move-A"})
		dinner, posted = sorted(frappe.get_doc("Folio", second).charges, key=lambda row: row.amount)
		for old, new in zip(request_rows, [dinner.name, posted.name]):
			self._clear_legacy_transfer_fields(first, second, old, new, "move-A")
		for restore_package in (False, True):
			frappe.db.set_value("Agent Action Log", receipt, {"transfer_group_key": None, "after_snapshot": None})
			if restore_package:
				recover_package_posting_keys()
				self.assertEqual(frappe.db.get_value("Folio Charge", dinner.name, "transfer_group_key"), "move-A")
			receipts.execute()
			receipts.execute()
			with self.subTest(restore_package=restore_package):
				self.assertEqual(frappe.db.get_value("Agent Action Log", receipt, "transfer_group_key"), "move-A")
		third = folio_mod.open_window(res.name, window_no=3)
		api.transfer_folio_charges(second, [dinner.name, posted.name], to_folio=third, idempotency_key="move-B")
		self.assertEqual(api.transfer_folio_charges(first, request_rows, **args), dict(result, idempotent_replay=1))

	def test_edited_order_marker_recovers_legacy_transfer_link(self):
		from kamra.business_date import advance_business_date
		from kamra.patches.v48.backfill_native_pos_order import execute

		order, first, charge = self._deliver_tax_free_room_order()
		label = charge.description.split(": ", 1)[0] + f": Guest dinner ({order})"
		frappe.db.set_value("Folio Charge", charge.name, {"description": label, "native_pos_order": None})
		advance_business_date(PROP_A)
		second = self._legacy_window_move(first, charge.reservation, 2)
		moved, = frappe.get_doc("Folio", second).charges
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [first, second])})
		execute()
		self.assertEqual(frappe.db.get_value("Folio Ledger Entry", {"source_name": charge.name,
			"description": "TRANSFER: to " + second}, "transfer_target_charge"), moved.name)
		self.assertEqual({r["key"]: r["amount"] for r in self._guest_proof()["components"]}, {"pos_transfers": 200})

	def test_replay_first_package_transfer_after_second_move(self):
		from kamra import api

		res, package, first, element = self._posted_dinner_package()
		second = folio_mod.open_window(res.name, window_no=2)
		third = folio_mod.open_window(res.name, window_no=3)
		args = {"to_folio": second, "idempotency_key": "move-A"}
		result = api.transfer_folio_charges(first, [element.name], **args)
		moved, = frappe.get_doc("Folio", second).charges
		api.transfer_folio_charges(second, [moved.name], to_folio=third, idempotency_key="move-B")
		self.assertEqual(api.transfer_folio_charges(first, [element.name], **args), dict(result, idempotent_replay=1))
		final, = frappe.get_doc("Folio", third).charges
		self.assertEqual((final.amount, final.idempotency_key), (30, element.idempotency_key))

	def test_legacy_fixed_dinner_mentioning_order_stays_pms_after_move(self):
		from kamra.fixed_charges import post_fixed_charges_for_date, save_fixed_charge
		from kamra.patches.v48.backfill_native_pos_order import execute

		order, folio, sale = self._deliver_tax_free_room_order()
		res = frappe.get_doc("Reservation", sale.reservation)
		label = f"Dinner supplement ({order})"
		save_fixed_charge(res.name, {"transaction_code": sale.transaction_code, "description": label,
		                             "unit_price": 30, "frequency": "On Arrival"})
		self.assertEqual(post_fixed_charges_for_date(res, TODAY, trigger="arrival")["count"], 1)
		for window in (1, 2):
			if window == 2:
				folio = self._legacy_window_move(folio, res.name, window)
			fixed = frappe.db.get_value("Folio Charge", {"parent": folio, "description": label},
			                            ["name", "fixed_charge_key", "auto_posted"], as_dict=True)
			self.assertTrue(fixed.fixed_charge_key and fixed.auto_posted)
			for migrated in (False, True):
				if migrated:
					execute()
				with self.subTest(window=window, migrated=migrated):
					self.assertFalse(frappe.db.get_value("Folio Charge", fixed.name, "native_pos_order"))
					day = audit_report.build(PROP_A, TODAY)["periods"][0]
					revenue = day["revenue_summary"]
					self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (30, 200, 230))
					self.assertEqual(day["outlet_reconciliation"][0]["room_postings"], 200)

	def test_legacy_edited_transfer_then_split_recovers_all_parts(self):
		from kamra.patches.v48.backfill_native_pos_order import execute

		order, folio, charge = self._deliver_tax_free_room_order()
		frappe.db.set_value("Folio Charge", charge.name, {"description": "Lunch", "native_pos_order": None})
		target = self._legacy_window_move(folio, charge.reservation, 2)
		parent, = frappe.get_doc("Folio", target).charges
		folio_mod.split_charge(target, parent.name, folio, percent=50)
		for attempt in (1, 2):
			execute()
			parts = frappe.get_all("Folio Charge", filters={"split_of": parent.name},
			                       fields=["amount", "native_pos_order"])
			with self.subTest(attempt=attempt, check="origin"):
				self.assertEqual(sorted(p.amount for p in parts), [-200, 100, 100])
				self.assertEqual({p.native_pos_order for p in parts}, {order})
			with self.subTest(attempt=attempt, check="revenue"):
				revenue = audit_report.build(PROP_A, TODAY)["periods"][0]["revenue_summary"]
				self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (0, 200, 200))

	def test_backfill_edited_legacy_pos_across_two_windows(self):
		from kamra.business_date import advance_business_date
		from kamra.patches.v48.backfill_native_pos_order import execute

		order, folio, charge = self._deliver_tax_free_room_order()
		frappe.db.set_value("Folio Charge", charge.name, {"description": "Lunch", "native_pos_order": None})
		advance_business_date(PROP_A)
		second = self._legacy_window_move(folio, charge.reservation, 2)
		last = self._legacy_window_move(second, charge.reservation, 3)
		execute()
		execute()
		moved, = frappe.get_doc("Folio", last).charges
		with self.subTest(check="recovered order"):
			self.assertEqual(moved.native_pos_order, order)
		folio_mod.void_charge(last, moved.name, "Returned lunch")
		day1 = audit_report.build(PROP_A, TODAY)["periods"][0]
		day2, mtd, ytd = audit_report.build(PROP_A, d(1))["periods"]
		for period, net, movement in ((day1, 200, 200), (day2, -200, -200), (mtd, 0, 0), (ytd, 0, 0)):
			with self.subTest(period=period["label"], day=period["to_date"]):
				revenue = period["revenue_summary"]
				self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (0, net, net))
				guest = next(row for row in period["ledger_continuity"] if row["ledger"] == "Guest")
				self.assertEqual((guest["status"], guest["unexplained"]), ("Balanced", 0))
				self.assertEqual(guest["components"], [{"key": "pos_transfers", "amount": movement}])

	def test_preupgrade_move_separates_pos_from_manual_order_reference(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		from kamra.patches.v48.backfill_native_pos_order import execute

		order, folio, charge = self._deliver_tax_free_room_order()
		frappe.db.set_value("Folio Charge", charge.name, "native_pos_order", None)
		api.add_folio_charge(folio, "Laundry", f"Laundry ({order})", 200, gst_rate=0)
		advance_business_date(PROP_A)
		target = self._legacy_window_move(folio, charge.reservation, 2)
		execute()
		execute()
		self.assertFalse(frappe.db.get_value("Folio Charge", {"parent": target, "charge_type": "Laundry"},
		                                    "native_pos_order"))
		day1 = audit_report.build(PROP_A, TODAY)["periods"][0]
		day2, mtd, ytd = audit_report.build(PROP_A, d(1))["periods"]
		for period, net in ((day1, 200), (day2, 0), (mtd, 200), (ytd, 200)):
			with self.subTest(period=period["label"], day=period["to_date"]):
				revenue = period["revenue_summary"]
				self.assertEqual((revenue["pms_net"], revenue["pos_net"], revenue["property_net"]), (net, net, 2 * net))
				guest = next(row for row in period["ledger_continuity"] if row["ledger"] == "Guest")
				self.assertEqual({r["key"]: r["amount"] for r in guest["components"]},
				                 {"charges_posted": net, "pos_transfers": net})
				self.assertEqual(guest["unexplained"], 0)

	def test_legacy_backfill_leaves_indistinguishable_batch_unlinked(self):
		from kamra.patches.v48.backfill_native_pos_order import execute

		_, folio, charge = self._deliver_tax_free_room_order()
		outlet, item, _ = self.outlet()
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}],
		                         room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		for row in frappe.get_doc("Folio", folio).charges:
			frappe.db.set_value("Folio Charge", row.name, {"native_pos_order": None, "description": "Lunch"})
		target = self._legacy_window_move(folio, charge.reservation, 2)
		execute()
		self.assertFalse(any(c.native_pos_order for c in frappe.get_doc("Folio", target).charges))
		self.assertFalse(any(frappe.get_all("Folio Ledger Entry", filters={
			"folio": folio, "description": "TRANSFER: to " + target}, pluck="transfer_target_charge")))

	def test_upgrade_recovers_native_origin_from_posted_ledger(self):
		from kamra.patches.v48.backfill_native_pos_order import execute
		outlet, item, _ = self.outlet()
		_, folio = self._daily_folio()
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], room=self.room, order_type="Room Service")["order"]
		pos.deliver_order(order)
		charge, = frappe.get_doc("Folio", folio).charges
		frappe.db.set_value("Folio Charge", charge.name, {"description": "Lunch", "native_pos_order": None})
		execute()
		self.assertEqual(frappe.db.get_value("Folio Charge", charge.name, "native_pos_order"), order)
		period = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertEqual(period["revenue_summary"]["property_net"], 200)

	def test_settled_reprint_preserves_tax_after_outlet_rate_change(self):
		from kamra import cashier
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 5)
		cashier.open_session(PROP_A)
		def order():
			return pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")["order"]
		paid = order()
		pos.pay_order(paid, "Cash")
		open_bill = order()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 10)
		for name, rate, tax, gross in ((open_bill, 10, 20, 220), (paid, 5, 10, 210)):
			bill = pos.bill_data(name)
			self.assertEqual((bill["gst_rate"], sum(part["amount"] for part in bill["tax_parts"]),
			                  bill["cgst"] + bill["sgst"], bill["grand_total"]), (rate, tax, tax, gross))

	def test_released_room_block_preserves_historical_fields(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		block = api.create_room_block(PROP_A, self.room, TODAY, d(4), "Maintenance")["name"]
		advance_business_date(PROP_A)
		api.release_room_block(block)
		advance_business_date(PROP_A)
		for field, changed in (("from_date", d(1)), ("to_date", d(3)), ("reason", "Owner"),
		                       ("room", make_room(PROP_A, self.rt, "102")), ("released_on", TODAY),
		                       ("released_business_date", d(2))):
			with self.subTest(field=field):
				doc = frappe.get_doc("Room Block", block)
				doc.set(field, changed)
				with self.assertRaises(frappe.ValidationError):
					doc.save()
		day = audit_report.build(PROP_A, TODAY)["periods"][0]
		self.assertEqual(day["room_summary"]["available_sellable"], 1)

	def _legacy_pos_recovery_after_rename(self, rename_source, pre_upgrade=False, delayed=False):
		from datetime import timedelta
		from kamra import api
		from kamra.patches.v48.backfill_native_pos_order import execute
		order, source, charge = self._deliver_tax_free_room_order()
		frappe.db.set_value("Folio Charge", charge.name, {"description": "Desk lunch", "native_pos_order": None})
		target = folio_mod.open_window(charge.reservation, window_no=2)
		if not rename_source:
			target = frappe.rename_doc("Folio", target, target + ": Cash")
		api.transfer_folio_charges(source, [charge.name], to_folio=target, reason="Desk: move")
		moved, = frappe.get_doc("Folio", target).charges
		reversal = frappe.db.get_value("Folio Ledger Entry", {"source_name": charge.name,
		                              "description": "TRANSFER: to " + target}, ["name", "creation"], as_dict=True)
		frappe.db.set_value("Folio Ledger Entry", reversal.name, "transfer_target_charge", None)
		action = frappe.db.get_value("Agent Action Log", {"reference_name": target, "action_type": "transfer_charges"},
		                             ["name", "rationale"], as_dict=True)
		if rename_source:
			receipt = frappe.db.get_value("Agent Action Log", {"reference_name": order, "action_type": "post_pos_order"},
			                              ["name", "rationale"], as_dict=True)
			frappe.db.set_value("Agent Action Log", receipt.name, "after_snapshot", None)
			source = frappe.rename_doc("Folio", source, source + "-renamed")
			if pre_upgrade:
				# Older rename hooks left the delivery receipt at its original folio name.
				frappe.db.set_value("Agent Action Log", receipt.name, {"after_snapshot": None, "rationale": receipt.rationale})
			if delayed:
				frappe.db.set_value("Agent Action Log", action.name, "rationale", action.rationale)
				comment = frappe.db.get_value("Comment", {"reference_doctype": "Folio", "reference_name": source,
				                              "comment_type": "Edit", "content": ("like", "%<strong>%")})
				frappe.db.set_value("Comment", comment, "creation", reversal.creation + timedelta(seconds=7))
		if delayed or not rename_source:
			frappe.db.set_value("Folio Ledger Entry", {"source_name": moved.name}, "creation",
			                    reversal.creation + timedelta(seconds=5))
			frappe.db.set_value("Agent Action Log", {"reference_name": target, "action_type": "transfer_charges"},
			                    "creation", reversal.creation + timedelta(seconds=6))
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [source, target])})
		execute()
		self.assertEqual(frappe.db.get_value("Folio Charge", moved.name, "native_pos_order"), order)
		sales = audit_report.build(PROP_A, TODAY)["periods"][0]["revenue_summary"]
		self.assertEqual((sales["pms_net"], sales["pos_net"]), (0, 200))

	def test_legacy_pos_transfer_to_destination_with_colon(self):
		self._legacy_pos_recovery_after_rename(False)

	def test_legacy_pos_transfer_after_source_rename(self):
		self._legacy_pos_recovery_after_rename(True)

	def test_legacy_pos_transfer_after_pre_upgrade_source_rename(self):
		self._legacy_pos_recovery_after_rename(True, pre_upgrade=True)

	def test_delayed_transfer_after_preupgrade_source_rename(self):
		self._legacy_pos_recovery_after_rename(True, pre_upgrade=True, delayed=True)

	def test_active_block_preserves_closed_nights(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		name = api.create_room_block(PROP_A, self.room, TODAY, d(4), "Maintenance")["name"]
		advance_business_date(PROP_A)
		advance_business_date(PROP_A)
		for field, value in (("from_date", d(1)), ("to_date", d(1)), ("reason", "Owner"),
		                     ("room", make_room(PROP_A, self.rt, "102"))):
			with self.subTest(field=field), self.assertRaises(frappe.ValidationError):
				block = frappe.get_doc("Room Block", name)
				block.set(field, value)
				block.save()
		block = frappe.get_doc("Room Block", name)
		block.to_date = d(5)
		block.save()
		api.release_room_block(name)
		self.assertEqual(audit_report.build(PROP_A, TODAY)["periods"][0]["room_summary"]["available_sellable"], 1)

	def test_cleared_release_status_after_rollover(self):
		from kamra import api
		from kamra.business_date import advance_business_date
		name = api.create_room_block(PROP_A, self.room, TODAY, d(4), "Maintenance")["name"]
		api.release_room_block(name)
		advance_business_date(PROP_A)
		for status in ("", None):
			with self.subTest(status=status), self.assertRaises(frappe.ValidationError):
				block = frappe.get_doc("Room Block", name)
				block.block_status = status
				block.save()

	def _paid_cash_bill(self, price):
		from kamra import cashier
		outlet, item, _ = self.outlet()
		frappe.db.set_value("Menu Item", item, "price", price)
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 5)
		cashier.open_session(PROP_A)
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")["order"]
		pos.pay_order(order, "Cash")
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 10)
		return order

	def test_legacy_paid_bill_reads_receipt(self):
		order = self._paid_cash_bill(200)
		frappe.db.set_value("POS Order", order, "settled_bill_gross", 0)
		self.assertEqual(pos.bill_data(order)["grand_total"], 210)

	def test_rounded_bill_preserves_applied_rate(self):
		bill = pos.bill_data(self._paid_cash_bill(0.30))
		self.assertEqual((bill["grand_total"], bill["gst_rate"]), (0.32, 5))

	def test_closed_night_preserves_guest_counts(self):
		from kamra.business_date import advance_business_date
		res, _ = self._daily_folio()
		res.children = 1
		res.save()
		advance_business_date(PROP_A)
		res.adults, res.children = 1, 0
		res.save()
		for day, counts in ((TODAY, (2, 1)), (d(1), (1, 0))):
			room = audit_report.build(PROP_A, day)["periods"][0]["room_summary"]
			self.assertEqual((room["adults"], room["children"]), counts)

	def test_kwd_checkout_precision(self):
		from kamra import cashier
		make_property(PROP_A, country="Kuwait", currency="KWD", business_date=TODAY)
		outlet, item, _ = self.outlet()
		frappe.db.set_value("Menu Item", item, "price", 12.345)
		cashier.open_session(PROP_A)
		for rate, tax, gross in ((0, 0, 12.345), (5, 0.617, 12.962)):
			frappe.db.set_value("POS Outlet", outlet, "gst_rate", rate)
			order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")["order"]
			pos.pay_order(order, "Cash")
			with self.subTest(rate=rate):
				self.assertEqual(frappe.db.get_value("POS Order", order, "order_total"), 12.345)
				self.assertEqual(pos._bill_tax(frappe.get_doc("POS Order", order))[1], tax)
				self.assertEqual(pos.bill_data(order)["grand_total"], gross)
				self.assertEqual(frappe.db.get_value("POS Order", order, "settled_bill_gross"), gross)
				self.assertEqual(frappe.db.get_value("Cashier Transaction", {"pos_order": order}, "amount"), gross)
			period = audit_report.build(PROP_A, TODAY)["periods"][0]
			row, = period["outlet_reconciliation"]
			with self.subTest(reconciliation=rate):
				expected = gross if not rate else 25.307
				self.assertEqual((period["tax"], row["gross"], row["direct_tenders"], row["difference"]),
				                 (tax, expected, expected, 0))

	def test_packless_replay_uses_recorded_amounts_and_preserves_redaction(self):
		from kamra import api, night_audit
		from kamra.tests.audit_fixtures import ensure_user
		self._daily_folio()
		with (patch.object(night_audit, "build_pack", side_effect=RuntimeError("Pack unavailable")) as build,
		      patch.object(frappe, "log_error"),
		      patch("kamra.fixed_charges.post_fixed_charges_for_date", return_value={"count": 1, "amount": 35})):
			run = folio_mod.run_night_audit(PROP_A)
		self.assertEqual(build.call_count, 2)
		frappe.db.set_value("Night Audit Run", run["audit"], "package_elements_amount", 25)
		run["package_elements_amount"] = 25
		fields = ("fixed_charges_amount", "package_elements_amount", "package_breakage_total")
		for role in ("Finance", "Front Desk"):
			user = ensure_user("ut-replay-" + role.lower().replace(" ", "-") + "@kamra.local", [role])
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- exercise replay as the assigned role
			try:
				result = api.run_night_audit(PROP_A, run["business_date"])
				with self.subTest(role=role):
					self.assertEqual({k: result[k] for k in fields if k in result},
					                 {k: run[k] for k in fields} if role == "Finance" else {})
					self.assertNotIn("fixed_charges_posted", result)
					self.assertNotIn("package_elements_posted", result)
			finally:
				frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore the fixture

	def test_close_totals_rebuilt_without_pack_summary(self):
		import json
		from kamra import night_audit
		self._daily_folio()
		def package_night(res, date, room_posted, package_stats):
			package_stats.update(elements_posted=1, elements_amount=25)
			return False
		with patch.object(folio_mod, "post_room_night", side_effect=package_night), patch(
			"kamra.fixed_charges.post_fixed_charges_for_date", return_value={"count": 1, "amount": 105}
		), patch("kamra.packages.expire_daily_allowances", return_value={"count": 1, "breakage_amount": 7}):
			result = folio_mod.run_night_audit(PROP_A)
		fields = ("fixed_charges_amount", "package_elements_amount", "package_breakage_total")
		run = frappe.get_doc("Night Audit Run", result["audit"])
		self.assertEqual([result[k] for k in fields], [105, 25, 7])
		run.db_set("report_pack", json.dumps({"run": {"amount_posted": run.amount_posted}}))
		summary = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Verify close totals")["pack"]["run"]
		self.assertEqual([summary[k] for k in fields], [105, 25, 7])

	def test_rebuild_uses_persisted_close_totals_for_json_null(self):
		import json
		from kamra import night_audit

		run = self._r4_run()
		recorded = {"fixed_charges_amount": 105, "package_elements_amount": 25, "package_breakage_total": 7}
		run.db_set({"close_totals_recorded": 1, **recorded})
		for saved, expected in ((dict.fromkeys(recorded), recorded),
		                        (dict.fromkeys(recorded, 0), dict.fromkeys(recorded, 0)),
		                        (dict.fromkeys(recorded, "12.345"), dict.fromkeys(recorded, 12.345))):
			with self.subTest(saved=saved):
				run.db_set("report_pack", json.dumps({"run": saved}))
				summary = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Verify close totals")["pack"]["run"]
				self.assertEqual({key: summary[key] for key in recorded}, expected)

	def test_preupgrade_missing_close_totals_are_unknown(self):
		from kamra import night_audit
		run = self._r4_run()
		run.db_set("report_pack", '{"run":{"amount_posted":100}}')
		summary = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Verify close totals")["pack"]["run"]
		for key in ("fixed_charges_amount", "package_elements_amount", "package_breakage_total"):
			self.assertIsNone(summary[key])
			self.assertIsNone(night_audit.night_audit_history(PROP_A)[0][key])

	def test_history_uses_bound_static_sql(self):
		import ast
		import inspect
		from kamra import night_audit
		tree = ast.parse(inspect.getsource(inspect.unwrap(night_audit.night_audit_history)))
		formatted = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)
		             and any(isinstance(v, ast.Constant) and "SELECT" in str(v.value).upper() for v in n.values)]
		self.assertFalse(formatted, "History must not interpolate the SQL projection")

	def test_native_sale_tax_and_cashier_receipt_are_independent(self):
		from kamra import cashier
		outlet, item, _ = self.outlet()
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 0)
		cashier.open_session(PROP_A)
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")["order"]
		pos.pay_order(order, "Cash")
		receipt = frappe.db.get_value("Cashier Transaction", {"pos_order": order}, "name")
		self.assertEqual(frappe.db.get_value("Cashier Transaction", receipt, "amount"), 200)
		frappe.db.set_value("Cashier Transaction", receipt, "amount", 190)
		# A later change of outlet tax rate must not alter this sale's tax basis.
		frappe.db.set_value("POS Outlet", outlet, "gst_rate", 5)
		period = audit_report.build(PROP_A, TODAY)["periods"][0]
		row, = period["outlet_reconciliation"]
		self.assertEqual((period["tax"], row["gross"], row["direct_tenders"], row["difference"], row["status"]),
		                 (0, 200, 190, 10, "Out of Balance"))

	def test_same_day_cancellation_keeps_earned_room_revenue(self):
		from kamra import api
		stay = make_reservation(PROP_A, self.rt, TODAY, d(2))
		folio = folio_mod.open_window(stay.name, window_no=2)
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)
		api.cancel_reservation(stay.name, waive_fee=1)
		for p in audit_report.build(PROP_A, TODAY)["periods"]:
			self.assertEqual({r["type"]: r["net"] for r in p["pms_sales_by_type"]}, {"room": 100})
		fee = folio_mod.post_policy_fee(stay, "First Night", "Cancellation fee (First Night)")
		self.assertGreater(fee, 0)
		rows = audit_pack_details.pms_sales_by_type(PROP_A, TODAY, TODAY)
		self.assertEqual({r["type"]: r["net"] for r in rows}, {"room": 100, "cancellation": fee})

	def test_backdated_block_starts_when_new_room_enters_inventory(self):
		from kamra.business_date import advance_business_date
		def inventories(day):
			return [(r["room_summary"]["available_usali"], r["room_summary"]["available_sellable"])
			        for r in audit_report.build(PROP_A, day)["periods"]]
		before = inventories(TODAY)
		advance_business_date(PROP_A)
		room = make_room(PROP_A, self.rt, "301")
		self._maintenance(room, TODAY, d(260))
		self.assertEqual(inventories(TODAY), before)
		self.assertEqual(inventories(d(1))[0], (2, 2))

	def test_explicit_historical_inventory_opening(self):
		room = frappe.get_doc({"doctype": "Room", "room_number": "301", "property": PROP_A,
		                       "room_type": self.rt, "inventory_from_date": d(-3)}).insert(ignore_permissions=True)
		self.assertEqual(str(room.inventory_from_date), d(-3))
		self.assertEqual(audit_report.build(PROP_A, d(-3))["total_rooms"], 1)
		self.assertEqual(audit_report.build(PROP_A, d(-4))["total_rooms"], 0)

	def test_legacy_post_midnight_inventory_opening(self):
		from kamra.business_date import advance_business_date
		advance_business_date(PROP_A)
		frappe.db.set_value("Room", self.room, {"creation": d(1) + " 00:01:00", "inventory_from_date": None})
		frappe.get_doc({"doctype": "Night Audit Log", "property": PROP_A, "business_date": TODAY,
		                "status": "Closed", "finished_at": d(1) + " 01:00:00"}).db_insert()
		frappe.get_doc("Room", self.room).save(ignore_permissions=True)
		self.assertEqual(audit_report.build(PROP_A, TODAY)["total_rooms"], 2)

	def test_three_decimal_currency_in_room_ratios(self):
		from kamra import api
		from kamra.tests.audit_fixtures import guest_folio
		prop = "UT R3 Ratio KWD"
		make_property(prop, country="Kuwait", currency="KWD", business_date=TODAY, gst_rate_low=0, gst_rate_high=0)
		rt = make_room_type(prop, "KSTD", base_price=12.345)
		stay = make_reservation(prop, rt, TODAY, d(2), status="Checked In", room=make_room(prop, rt, "1"))
		api.add_folio_charge(guest_folio(stay.name), "Room", "Night", 12.345, gst_rate=0)
		day = audit_report.build(prop, TODAY)["periods"][0]
		for row in (day, day["room_summary"]):
			self.assertEqual(tuple(row[k] for k in ("adr", "revpar", "trevpar")), (12.345, 12.345, 12.345))
