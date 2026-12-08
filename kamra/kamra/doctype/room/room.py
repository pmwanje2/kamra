# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


def legacy_inventory_date(property, creation, *, window=None):
	"""Recover the open hotel night at creation, including the hours after midnight."""
	from datetime import timedelta
	from zoneinfo import ZoneInfo
	from frappe.utils import get_datetime, get_system_timezone
	from kamra.night_audit import audit_day_window

	created = get_datetime(creation)
	site_zone = ZoneInfo(get_system_timezone())
	zone = ZoneInfo(frappe.get_cached_value("Property", property, "timezone") or site_zone.key)
	day = created.replace(tzinfo=site_zone).astimezone(zone).date()
	start, end = (window or audit_day_window)(property, day)
	if created < start:
		return day - timedelta(days=1)
	if start < end <= created:
		return day + timedelta(days=1)
	return day


class Room(Document):
	def validate(self):
		# Room.floor stays the floor's name; make sure the Floor master has it
		from kamra.floors import ensure_floor
		self.floor = (self.floor or "").strip() or None
		if self.floor and (self.is_new() or self.has_value_changed("floor")):
			ensure_floor(self.property, self.floor)

		from kamra.business_date import get_business_date
		from frappe.utils import getdate

		previous = self.get_doc_before_save()
		if self.is_new():
			open_day = get_business_date(self.property)
			if self.inventory_from_date and getdate(self.inventory_from_date) != getdate(open_day):
				frappe.only_for(("System Manager", "Hotel Admin"))
			self.inventory_from_date = self.inventory_from_date or open_day
		elif previous:
			self.inventory_from_date = previous.inventory_from_date or legacy_inventory_date(previous.property, previous.creation)
			if previous.property != self.property:
				# Serialize the move with either property's business-date roll.
				opening = getdate(self.inventory_from_date)
				for prop in sorted((previous.property, self.property)):
					open_day = frappe.db.get_value("Property", prop, "business_date", for_update=True)
					open_day = getdate(open_day or get_business_date(prop))
					if opening < open_day:
						frappe.throw(frappe._("A room with historical inventory cannot change property."))
					if prop == self.property:
						self.inventory_from_date = open_day
		if self.is_new() or previous and previous.property != self.property:
			from kamra.arrival_rooms import backfill_property
			properties = {self.property}
			if previous:
				properties.add(previous.property)
			for prop in sorted(properties):
				backfill_property(prop, villas_only=True)
			if previous and frappe.db.sql("""
				SELECT 1 FROM `tabReservation Occupied Room` m
				JOIN `tabReservation` r ON r.name=m.parent
				WHERE m.room=%s AND r.status='Checked In' LIMIT 1 FOR UPDATE""", self.name):
				frappe.throw(frappe._("Room unavailable"))
		for field, default in {
			"hk_occupancy": None, "hk_reported_at": None, "hk_resolved_occupancy": None,
			"turndown_requested": 0, "turndown_status": "Not Required",
			"turndown_business_date": None,
		}.items():
			self.set(field, previous.get(field) if previous else default)

	def after_insert(self):
		# Keep Sellable Units in sync with physical inventory (ADR-001).
		try:
			from kamra.siu.units import ensure_individual_siu
			ensure_individual_siu(self.name)
		except Exception:
			frappe.log_error(title="Sellable Unit sync on Room insert")

	def on_update(self):
		from kamra.housekeeping import UNSERVICEABLE_ROOMS, retire_turndown_tasks
		if self.has_value_changed("housekeeping_status") and self.housekeeping_status in UNSERVICEABLE_ROOMS:
			retire_turndown_tasks(self.property, room=self.name)
		# Room.room_type drives the individual Sellable Unit's type (#548).
		if not self.has_value_changed("room_type"):
			return
		from kamra.siu.units import sync_individual_siu_room_type
		sync_individual_siu_room_type(self.name)
