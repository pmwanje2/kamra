# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

from kamra.business_date import get_business_date


class RoomBlock(Document):
	def load_from_db(self):
		# Break-share reads active blocks after locking inventory. Take locks in
		# the same order when Frappe loads an existing block for an update.
		if self.flags.for_update:
			from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
			lock_property_for_inventory(frappe.db.get_value("Room Block", self.name, "property"))
		return super().load_from_db()

	def validate(self):
		if getdate(self.to_date) <= getdate(self.from_date):
			frappe.throw(_("The block's 'To' date must be after its 'From' date."))
		self.validate_room_property()
		previous = self.get_doc_before_save()
		if previous and previous.block_status == "Active":
			open_day = getdate(get_business_date(previous.property))
			if getdate(previous.from_date) < open_day and (
				any(self.has_value_changed(field) for field in ("from_date", "room", "property", "reason"))
				or min(getdate(self.to_date), open_day) != min(getdate(previous.to_date), open_day)
			):
				frappe.throw(_("Room block changes cannot alter closed business dates."))
		if previous and previous.block_status == "Released":
			historical_fields = ("from_date", "to_date", "room", "property", "reason",
			                     "released_by", "released_on", "released_business_date")
			if any(self.has_value_changed(field) for field in historical_fields):
				frappe.throw(_("Inventory details of a released room block cannot be changed."))
		if previous and self.block_status == "Released" and previous.block_status != "Released":
			self.released_business_date = get_business_date(self.property)
			self.released_on = frappe.utils.now_datetime()
			self.released_by = frappe.session.user
		if previous and previous.block_status == "Released" and self.block_status != "Released":
			released = previous.released_business_date or previous.released_on
			if not released or getdate(released) < getdate(get_business_date(self.property)):
				frappe.throw(_("Create a new room block after the release date."))
		if self.block_status == "Active":
			from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
			lock_property_for_inventory(self.property)
			self.validate_no_reservation_clash()

	def release(self, *, ignore_permissions=False):
		if self.block_status == "Released":
			return False
		self.block_status = "Released"
		self.save(ignore_permissions=ignore_permissions)
		return True

	def validate_room_property(self):
		room_prop = frappe.db.get_value("Room", self.room, "property")
		if room_prop and room_prop != self.property:
			frappe.throw(_("Room {0} is not in {1}.").format(
				self.room, self.property))

	def validate_no_reservation_clash(self):
		"""Can't hold a room that's already sold for an overlapping night -
		move the guest first."""
		from kamra.reservation_state import LIVE_STATUSES
		from kamra.siu.availability import composite_room_conflict
		clash = frappe.db.sql(
			"""
			SELECT name, guest_name, check_in_date FROM `tabReservation`
			WHERE room = %(room)s
			  AND status IN %(live)s
			  AND check_in_date < %(to)s
			  AND GREATEST(check_out_date,
			               DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(from)s
			LIMIT 1 FOR UPDATE
			""",
			{"room": self.room, "live": LIVE_STATUSES, "from": self.from_date, "to": self.to_date},
			as_dict=True,
		)
		c = clash[0] if clash else None
		if not c:
			name = composite_room_conflict(self.property, self.room, self.from_date, self.to_date, for_update=True)
			if name:
				c = frappe.db.get_value("Reservation", name, ["name", "guest_name", "check_in_date"],
				                        as_dict=True, for_update=True)
		if c:
			frappe.throw(_(
				"Room is booked ({0}, {1}, arriving {2}) during this window. "
				"Move or cancel that stay before holding the room."
			).format(c.name, c.guest_name or "guest", c.check_in_date))
