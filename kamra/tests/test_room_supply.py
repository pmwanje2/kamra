"""Integration coverage for property-night inventory and its historical sources."""

import json
from datetime import date, timedelta
from unittest.mock import patch

import frappe

from kamra.room_supply import supply
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type


class TestRoomSupply(AuditTestCase):
	properties = ("Harbour View Inn", "Alpine Lodge")
	today = date(2026, 12, 9)

	def inventory(self, prop, count, currency):
		make_property(prop, currency=currency, business_date=self.today)
		room_type = make_room_type(prop, "STD")
		rooms = [make_room(prop, room_type, str(i + 100)) for i in range(count)]
		for room in rooms:
			frappe.db.set_value("Room", room, "inventory_from_date", date(2026, 1, 1))
		return rooms

	def block(self, prop, room, start, end, reason="Maintenance"):
		frappe.get_doc({
			"doctype": "Room Block", "property": prop, "room": room, "reason": reason,
			"from_date": start, "to_date": end, "block_status": "Active",
		}).insert(ignore_permissions=True)

	def save_pack(self, prop, day, pack):
		return frappe.get_doc({
			"doctype": "Night Audit Run", "property": prop, "business_date": day,
			"status": "Completed", "report_pack": json.dumps(pack),
		}).insert(ignore_permissions=True)

	def test_closed_day_with_unknown_block_and_live_ooo_overlap(self):
		prop = self.properties[0]
		blocked, live = self.inventory(prop, 2, "UGX")
		tomorrow = self.today + timedelta(days=1)
		self.block(prop, blocked, self.today, tomorrow)
		frappe.db.set_value("Room", live, "housekeeping_status", "Out of Order")
		open_day = supply(prop, self.today, self.today)
		self.assertEqual((open_day["ooo"], open_day["sellable"], open_day["history_complete"]), (2, 0, True))

		# Model a legacy close that did not persist the live-only OOO room as a block.
		frappe.db.set_value("Property", prop, "business_date", tomorrow)
		for evidence in ("no pack", "room status only"):
			with self.subTest(evidence=evidence):
				if evidence == "room status only":
					self.save_pack(prop, self.today, {"room_status": {"out_of_order": 1, "out_of_service": 0}})
				closed = supply(prop, self.today, self.today)
				self.assertEqual((closed["ooo"], closed["sellable"]), (1, 1))
				self.assertEqual((closed["history_complete"], closed["days"][0]["history_complete"]),
				                 (False, False))

	def test_rebuild_preserves_incomplete_supply(self):
		from kamra.night_audit import rebuild_audit_pack

		prop = self.properties[0]
		blocked, live = self.inventory(prop, 2, "UGX")
		yesterday = self.today - timedelta(days=1)
		self.block(prop, blocked, yesterday, self.today)
		frappe.db.set_value("Room", live, "housekeeping_status", "Out of Order")
		run = self.save_pack(prop, yesterday, {"room_status": {"out_of_order": 1, "out_of_service": 0}})
		before = supply(prop, yesterday, yesterday)
		self.assertEqual((before["ooo"], before["sellable"], before["history_complete"]), (1, 1, False))
		pack = rebuild_audit_pack(run.name, rebuild_reason="Re-check historical room supply")["pack"]
		self.assertEqual(supply(prop, yesterday, yesterday), before)
		self.assertIs(pack["audit_report"]["periods"][0]["room_summary"]["history_complete"], False)

	def test_rebuild_preserves_complete_supply(self):
		from kamra.night_audit import rebuild_audit_pack

		prop = self.properties[0]
		self.inventory(prop, 2, "UGX")
		yesterday = self.today - timedelta(days=1)
		run = self.save_pack(prop, yesterday, {"room_status": {"out_of_order": 1, "out_of_service": 1}})
		before = supply(prop, yesterday, yesterday)
		self.assertTrue(before["history_complete"])
		rebuild_audit_pack(run.name, rebuild_reason="Re-check historical room supply")
		self.assertEqual(supply(prop, yesterday, yesterday), before)

	def test_partial_rebuild_preserves_saved_supply(self):
		from kamra.night_audit import rebuild_audit_pack

		prop = self.properties[0]
		self.inventory(prop, 2, "UGX")
		yesterday = self.today - timedelta(days=1)
		run = self.save_pack(prop, yesterday, {"room_status": {"out_of_order": 1, "out_of_service": 1}})
		before = supply(prop, yesterday, yesterday)
		self.assertEqual((before["ooo"], before["oos"], before["sellable"], before["history_complete"]),
		                 (1, 1, 1, True))
		# Document._save disables tracked changes in tests. Exercise production audit-run saves.
		with patch.object(frappe, "in_test", False), patch(
			"kamra.audit_report.build", side_effect=RuntimeError("optional report unavailable")
		):
			for attempt in range(2):
				with self.subTest(rebuild=attempt + 1):
					pack = rebuild_audit_pack(run.name, rebuild_reason="Re-check historical room supply")["pack"]
					self.assertIn("audit_report", pack["errors"])
					self.assertEqual(supply(prop, yesterday, yesterday), before)

	def test_closed_availability_preserves_owner_hold_overlap(self):
		from kamra import audit_report

		for prop, same_room in zip(self.properties, (True, False), strict=True):
			with self.subTest(same_room=same_room):
				held, other = self.inventory(prop, 2, "UGX")
				tomorrow = self.today + timedelta(days=1)
				self.block(prop, held, self.today, tomorrow, "Owner")
				frappe.db.set_value("Room", held if same_room else other, "housekeeping_status", "Out of Order")
				report = audit_report.build(prop, self.today)
				expected = 1 if same_room else 0
				self.assertEqual(report["periods"][0]["room_summary"]["available_sellable"], expected)
				self.save_pack(prop, self.today, {
					"room_status": {"out_of_order": 1, "out_of_service": 0}, "audit_report": report,
				})
				# Legacy close without a per-room maintenance block for the live outage.
				frappe.db.set_value("Property", prop, "business_date", tomorrow)
				frappe.db.set_value("Room", held if same_room else other, "housekeeping_status", "Clean")
				closed = audit_report.build(prop, self.today)["periods"][0]["room_summary"]
				self.assertEqual((closed["physical_minus_ooo"], closed["available_sellable"]), (1, expected))

	def test_saved_estimate_is_incomplete(self):
		prop = self.properties[0]
		self.inventory(prop, 2, "UGX")
		for offset, summary, flags in (
			(1, {"ooo_nights": 1, "history_complete": False}, {}),
			(2, {"ooo_nights": 1}, {"rebuilt_at": str(self.today)}),
		):
			day = self.today - timedelta(days=offset)
			self.save_pack(prop, day, {**flags, "room_status": {"out_of_order": 1, "out_of_service": 0},
			                          "audit_report": {"periods": [{"room_summary": summary}]}})
			with self.subTest(day=day):
				counts = supply(prop, day, day)
				self.assertEqual((counts["ooo"], counts["sellable"], counts["history_complete"]), (1, 1, False))

	def test_manager_availability_includes_saved_outages_across_nights(self):
		from kamra import audit_report

		prop = self.properties[0]
		room, _ = self.inventory(prop, 2, "UGX")
		first = self.today - timedelta(days=2)
		second = first + timedelta(days=1)
		self.save_pack(prop, first, {"room_status": {"out_of_order": 1, "out_of_service": 0}})
		self.block(prop, room, second, self.today, "Owner")
		for end, sellable, available in ((first, 1, 1), (second, 3, 2)):
			with self.subTest(end=end):
				row = audit_report._period(prop, "Period", first, end, 2)["room_summary"]
				self.assertEqual((row["ooo_nights"], row["physical_minus_ooo"], row["available_sellable"]),
				                 (1, sellable, available))

	def test_property_nights(self):
		start = self.today.replace(day=1)
		for prop, currency, physical, ooo in (
			(self.properties[0], "UGX", 13, 3), (self.properties[1], "USD", 8, 1),
		):
			rooms = self.inventory(prop, physical, currency)
			for room in rooms[:ooo]:
				self.block(prop, room, start, self.today + timedelta(days=1))
			frappe.db.set_value("Room", rooms[0], "housekeeping_status", "Out of Order")
			frappe.db.set_value("Room", rooms[-1], "housekeeping_status", "Out of Service")
			for offset in range((self.today - start).days):
				self.save_pack(prop, start + timedelta(days=offset), {
					"room_status": {"out_of_order": 1, "out_of_service": 0},
					"audit_report": {"periods": [{"room_summary": {"ooo_nights": ooo}}]},
				})
		for prop, physical, ooo in ((self.properties[0], 13, 3), (self.properties[1], 8, 1)):
			result = supply(prop, start, self.today)
			self.assertTrue(result["history_complete"])
			self.assertEqual(result["sellable"], 9 * (physical - ooo))
			self.assertEqual(result["days"][-1], dict(date=str(self.today), physical=physical, ooo=ooo,
				oos=1, sellable=physical - ooo, usali=physical, history_complete=True))
			self.assertEqual(len(result["days"]), 9)
			for key in ("physical", "ooo", "oos", "sellable", "usali"):
				self.assertEqual(result[key], sum(day[key] for day in result["days"]))

	def test_scheduled_six_calendar_months(self):
		prop = self.properties[0]
		short, exact, long = self.inventory(prop, 3, "UGX")
		start = date(2026, 3, 1)
		self.block(prop, short, start, date(2026, 8, 29))
		self.block(prop, exact, start, date(2026, 9, 1))
		self.block(prop, long, start, date(2026, 9, 2))
		for day, sellable in ((start, 0), (date(2026, 8, 28), 0), (date(2026, 9, 1), 2)):
			with self.subTest(day=day):
				counts = supply(prop, day, day)
				self.assertEqual((counts["sellable"], counts["usali"]), (sellable, 2))

	def test_manager_holds_preserve_off_sale_availability(self):
		from kamra import audit_report

		prop = self.properties[0]
		room, _ = self.inventory(prop, 2, "UGX")
		for index, reason in enumerate(("Owner", "House Use", "VIP Hold", "Other")):
			day = self.today + timedelta(days=index)
			self.block(prop, room, day, day + timedelta(days=1), reason)
			with self.subTest(reason=reason):
				period = audit_report._period(prop, "Day", day, day, 2)
				row = period["room_summary"]
				self.assertEqual(period["available_rooms"], 1)
				self.assertEqual(row["available_sellable"], period["available_rooms"])
				self.assertEqual(row["physical_minus_ooo"], 2)

	def test_history_requires_relevant_evidence(self):
		prop = self.properties[0]
		room, _ = self.inventory(prop, 2, "UGX")
		for offset, pack, ooo, oos in (
			(1, {"room_status": {"out_of_order": 1}}, 1, 0),
			(2, {"audit_report": {"periods": [{"room_summary": {"ooo_nights": 1}}]}}, 1, 0),
			(3, {"room_status": {"out_of_service": 1}}, 0, 1),
			(4, None, 0, 0),
		):
			day = self.today - timedelta(days=offset)
			if pack is None:
				self.block(prop, room, day, day + timedelta(days=1), "Owner")
			else:
				frappe.get_doc({
					"doctype": "Night Audit Run", "property": prop, "business_date": day,
					"status": "Completed", "report_pack": json.dumps(pack),
				}).insert(ignore_permissions=True)
			with self.subTest(day=day):
				row = supply(prop, day, day)
				self.assertEqual((row["ooo"], row["oos"], row["history_complete"]), (ooo, oos, False))
				self.assertFalse(row["days"][0]["history_complete"])

	def test_missing_history_and_saved_counts(self):
		prop = self.properties[0]
		room, _ = self.inventory(prop, 2, "UGX")
		frappe.db.set_value("Room", room, "housekeeping_status", "Out of Order")
		yesterday = self.today - timedelta(days=1)
		frappe.get_doc({
			"doctype": "Night Audit Run", "property": prop, "business_date": yesterday,
			"status": "Completed", "report_pack": json.dumps({"room_status": {
				"out_of_order": 1, "out_of_service": 1,
			}}),
		}).insert(ignore_permissions=True)
		result = supply(prop, yesterday - timedelta(days=1), self.today)
		self.assertFalse(result["history_complete"])
		self.assertEqual([(d["ooo"], d["oos"], d["history_complete"]) for d in result["days"]],
			[(0, 0, False), (1, 1, True), (1, 0, True)])

	def test_manager_headlines_use_sellable_nights(self):
		from kamra.manager_period import room_summary
		from kamra.room_statistics import category_rules

		prop = self.properties[0]
		room, _ = self.inventory(prop, 2, "UGX")
		frappe.db.set_value("Room", room, "housekeeping_status", "Out of Order")
		rooms = {"rooms_sold": 1, "room_revenue": 100, "by_category": {}}
		row = room_summary(prop, self.today, self.today, {}, rooms, category_rules(prop), 140, 0)
		self.assertEqual((row["available_sellable"], row["available_usali"]), (1, 2))
		self.assertEqual((row["occupancy_pct"], row["revpar"], row["trevpar"]), (100, 100, 140))
