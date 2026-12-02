"""Reservation identity at the hospitality-tariffs@15 resolver boundary."""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from kamra import api
from kamra.tests.audit_fixtures import AuditTestCase, make_property, make_room, make_room_type


class TestTariffReservationContext(AuditTestCase):
	properties = ("UT Tariff Reservation Context",)

	def setUp(self):
		super().setUp()
		self.property = make_property(self.properties[0])
		self.room_type = make_room_type(self.property)
		self.room = make_room(self.property, self.room_type, "101")
		self.plan = frappe.get_doc({
			"doctype": "Rate Plan", "property": self.property, "rate_plan_name": "Published",
			"code": "BAR", "modifier_type": "Percent", "modifier_value": 0,
		}).insert().name
		self.start = nowdate()
		self.end = str(add_days(self.start, 1))
		self.forms = []

	def tariff_bridge(self, method, **form):
		if method != "hospitality_tariffs.tariff_rate":
			return None
		self.forms.append(form)
		if form.get("reservation") and not frappe.db.exists("Reservation", form["reservation"]):
			frappe.throw("No tariff can be quoted for that room type and rate plan.", frappe.PermissionError)
		if form["rate_plan"] != self.plan:
			return None
		return {"tariff": {"is_tariff": 1, "currency": "INR", "agreed_rate": 1000, "nightly": 1000,
		                   "fx_rate": 1, "fx_date": self.start}}

	def book(self):
		return api.create_booking(self.property, self.room_type, self.start, self.end,
		                          "Tariff Guest", rate_plan=self.plan)["reservation"]

	def test_create_booking(self):
		with patch("kamra.erp_bridge.bridge_call", self.tariff_bridge):
			name = self.book()
		self.assertTrue(frappe.db.exists("Reservation", name))
		self.assertTrue(self.forms)

	def test_walk_in(self):
		with patch("kamra.erp_bridge.bridge_call", self.tariff_bridge):
			result = api.walk_in(self.property, self.room_type, self.room, self.end, "Walk-in Guest",
			                     rate_plan=self.plan, defer_check_in=1)
		self.assertTrue(frappe.db.exists("Reservation", result["reservation"]))
		self.assertTrue(self.forms)

	def test_capture_after_name_assignment(self):
		doc = frappe.new_doc("Reservation")
		doc.update({
			"name": "UT-PENDING-TARIFF", "property": self.property,
			"room_type": self.room_type, "rate_plan": self.plan, "check_in_date": self.start,
			"check_out_date": self.end, "auto_price": 1, "adults": 2,
		})
		self.assertTrue(doc.is_new())
		with patch("kamra.erp_bridge.bridge_call", self.tariff_bridge):
			doc.capture_contract_tariff()
		self.assertEqual(doc.contract_tariff["agreed_rate"], 1000)

	def test_saved_plan_edit_quotes_with_reservation(self):
		name = self.book()
		plan = frappe.get_doc({
			"doctype": "Rate Plan", "property": self.property, "rate_plan_name": "Flexible",
			"code": "FLEX", "modifier_type": "Percent", "modifier_value": 0,
		}).insert().name
		with patch("kamra.erp_bridge.bridge_call", self.tariff_bridge):
			api.amend_stay(name, self.start, self.end, rate_plan=plan, confirm_price=1)
		contexts = [form.get("reservation") for form in self.forms if form["rate_plan"] == plan]
		self.assertTrue(contexts)
		self.assertEqual(set(contexts), {name})
