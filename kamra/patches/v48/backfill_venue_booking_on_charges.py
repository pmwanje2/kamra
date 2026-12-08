"""Bind legacy venue postings and their descendants before a booking can be renamed."""

import frappe


def execute():
	# Use the folio the booking actually billed. Its original debit may survive
	# even when the child moved away or its description was subsequently edited.
	frappe.db.sql("""UPDATE `tabFolio Charge` charge
		JOIN (
		    WITH RECURSIVE postings AS (
		        SELECT c.name AS child, c.parent AS folio, c.description, c.creation
		        FROM `tabFolio Charge` c WHERE c.parenttype='Folio'
		        UNION ALL
		        SELECT source_name, folio, description, creation FROM `tabFolio Ledger Entry`
		        WHERE ledger='Guest' AND source_doctype='Folio Charge' AND NULLIF(reversal_of,'') IS NULL
		    ), edges AS (
		        SELECT c.split_of AS parent, c.name AS child FROM `tabFolio Charge` c WHERE NULLIF(c.split_of,'') IS NOT NULL
		        UNION ALL
		        SELECT c.reversal_of,c.name FROM `tabFolio Charge` c WHERE NULLIF(c.reversal_of,'') IS NOT NULL
		        UNION ALL
		        SELECT source_name,transfer_target_charge FROM `tabFolio Ledger Entry`
		        WHERE source_doctype='Folio Charge' AND NULLIF(transfer_target_charge,'') IS NOT NULL
		        UNION ALL
		        SELECT JSON_VALUE(c.transfer_origin,'$.charge'),c.name FROM `tabFolio Charge` c
		        WHERE NULLIF(c.transfer_origin,'') IS NOT NULL
		    ), lineage(child, booking, property) AS (
		        SELECT p.child,b.name,b.property FROM `tabVenue Booking` b
		        JOIN postings p ON p.folio=b.folio AND LOCATE(CONCAT(b.name,' · '),p.description)=1
		        WHERE b.posted_to_folio=1 AND NOT EXISTS (
		            SELECT 1 FROM `tabAgent Action Log` a WHERE a.reference_doctype='Venue Booking'
		              AND a.reference_name=b.name AND a.action_type='banquet_billed' AND a.creation<p.creation)
		        UNION DISTINCT
		        SELECT e.child,l.booking,l.property FROM lineage l JOIN edges e ON e.parent=l.child
		    )
		    SELECT child,property,MIN(booking) AS booking FROM lineage
		    GROUP BY child,property HAVING COUNT(DISTINCT booking)=1
		) origin ON origin.child=charge.name
		JOIN `tabFolio` f ON f.name=charge.parent AND f.property=origin.property
		SET charge.venue_booking=origin.booking WHERE NULLIF(charge.venue_booking,'') IS NULL""")
