"""Integration coverage for property-night inventory and its historical sources."""

import json
from datetime import date, timedelta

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

	def block(self, prop, room, start, end):
		frappe.get_doc({
			"doctype": "Room Block", "property": prop, "room": room, "reason": "Maintenance",
			"from_date": start, "to_date": end, "block_status": "Active",
		}).insert(ignore_permissions=True)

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
		for prop, physical, ooo in ((self.properties[0], 13, 3), (self.properties[1], 8, 1)):
			result = supply(prop, start, self.today)
			self.assertTrue(result["history_complete"])
			self.assertEqual(result["sellable"], 9 * (physical - ooo))
			self.assertEqual(result["days"][-1], dict(date=str(self.today), physical=physical, ooo=ooo,
				oos=1, sellable=physical - ooo, usali=physical, history_complete=True))
			self.assertEqual(len(result["days"]), 9)
			for key in ("physical", "ooo", "oos", "sellable", "usali"):
				self.assertEqual(result[key], sum(day[key] for day in result["days"]))

	def test_elapsed_consecutive_ooo(self):
		prop = self.properties[0]
		long, short = self.inventory(prop, 2, "UGX")
		yesterday = self.today - timedelta(days=1)
		tomorrow = self.today + timedelta(days=1)
		self.block(prop, long, self.today - timedelta(days=180), yesterday)
		self.block(prop, long, yesterday, tomorrow)
		self.block(prop, short, self.today - timedelta(days=9), tomorrow)
		days = supply(prop, yesterday, self.today)["days"]
		self.assertEqual([(d["sellable"], d["usali"]) for d in days], [(0, 2), (0, 1)])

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
