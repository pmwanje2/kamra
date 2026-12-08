"""Stamp pre-existing rooms with their opening business date once, at upgrade."""

from functools import lru_cache

import frappe


def execute():
	from kamra.kamra.doctype.room.room import legacy_inventory_date
	from kamra.night_audit import audit_day_window

	window = lru_cache(maxsize=256)(audit_day_window)
	rooms = frappe.get_all("Room", filters={"inventory_from_date": ["is", "not set"]},
	                       fields=["name", "property", "creation"], order_by="property, creation")
	for room in rooms:
		day = legacy_inventory_date(room.property, room.creation, window=window)
		frappe.db.set_value("Room", room.name, "inventory_from_date", day, update_modified=False)

	# A room imported after its first occupied night can already carry a later
	# opening stamp. Only use the physical room recorded on the original night.
	# A reservation's current assignment may have changed since that posting.
	frappe.db.sql("""
		UPDATE `tabRoom` r
		JOIN (
			SELECT room.name, MIN(fc.stay_date) AS first_night
			FROM `tabFolio Charge` fc JOIN `tabFolio` f ON f.name=fc.parent
			JOIN `tabRoom` room ON room.property=f.property AND (
				room.name=NULLIF(fc.share_room,'') OR
				(NULLIF(fc.share_room,'') IS NULL AND
				 SUBSTRING_INDEX(fc.description, ' · ', 1)=CONCAT('Room ', room.room_number)))
			WHERE fc.parenttype='Folio' AND fc.auto_posted=1 AND fc.charge_type='Room'
			  AND fc.docstatus!=2 AND f.docstatus!=2 AND fc.stay_date<room.inventory_from_date
			  AND NULLIF(fc.reversal_of,'') IS NULL AND NULLIF(fc.split_of,'') IS NULL
			GROUP BY room.name
		) posted ON posted.name=r.name
		SET r.inventory_from_date=posted.first_night
		WHERE r.inventory_from_date>posted.first_night""")
