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
		    ), receipts AS (
		        SELECT b.name AS booking,b.property,b.folio,a.creation AS billed_at,
		               CAST(SUBSTRING_INDEX(a.rationale,' ',1) AS UNSIGNED) AS line_count
		        FROM `tabVenue Booking` b JOIN `tabAgent Action Log` a ON a.property=b.property
		          AND a.reference_doctype='Venue Booking' AND a.reference_name=b.name AND a.action_type='banquet_billed'
		        WHERE b.posted_to_folio=1 AND a.rationale REGEXP '^[1-9][0-9]* line[(]s[)] of '
		    ), actions AS (
		        -- Billing holds the folio lock while posting each line, then logs its line count.
		        SELECT r.*,a.rationale,a.creation AS posted_at,
		               LAG(a.creation) OVER (PARTITION BY r.booking ORDER BY a.creation,a.name) AS prior_post,
		               ROW_NUMBER() OVER (PARTITION BY r.booking ORDER BY a.creation DESC,a.name DESC) AS line_rank
		        FROM receipts r JOIN `tabAgent Action Log` a ON a.reference_doctype='Folio'
		          AND a.reference_name=r.folio AND a.property=r.property AND a.action_type='post_charge'
		          AND a.creation<=r.billed_at
		    ), matches AS (
		        SELECT a.booking,a.property,a.folio,a.line_rank,a.line_count,a.prior_post,a.billed_at,MIN(p.child) AS child
		        FROM actions a JOIN postings p ON p.folio=a.folio AND p.creation<=a.posted_at
		          AND (a.prior_post IS NULL OR p.creation>a.prior_post)
		          AND LOCATE(CONCAT(a.booking,' · '),p.description)=1
		          AND LOCATE(CONCAT(': ',p.description,' '),a.rationale)>0
		        WHERE a.line_rank<=a.line_count
		        GROUP BY a.booking,a.property,a.folio,a.line_rank,a.line_count,a.prior_post,a.billed_at
		        HAVING COUNT(DISTINCT p.child)=1
		    ), boundaries AS (
		        SELECT booking,property,folio,billed_at,MAX(IF(line_rank=line_count,prior_post,NULL)) AS prior_post
		        FROM matches GROUP BY booking,property,folio,line_count,billed_at
		        HAVING COUNT(DISTINCT child)=line_count AND COUNT(*)=line_count
		    ), batches AS (
		        -- A missing post_charge log must not shift the batch back onto a matching desk charge.
		        SELECT b.* FROM boundaries b WHERE NOT EXISTS (
		            SELECT 1 FROM postings p WHERE p.folio=b.folio AND p.creation<=b.billed_at
		              AND (b.prior_post IS NULL OR p.creation>b.prior_post)
		              AND LOCATE(CONCAT(b.booking,' · '),p.description)=1
		              AND NOT EXISTS (SELECT 1 FROM matches m WHERE m.booking=b.booking AND m.child=p.child))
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
		    ), lineage(child, booking, property, billed) AS (
		        SELECT m.child,b.booking,b.property,1 FROM batches b JOIN matches m ON m.booking=b.booking
		        UNION DISTINCT
		        -- Repair links written by the previous prefix-only backfill before this verified batch.
		        SELECT p.child,b.booking,b.property,0 FROM batches b JOIN postings p ON p.folio=b.folio
		          AND p.creation<=b.prior_post AND LOCATE(CONCAT(b.booking,' · '),p.description)=1
		        UNION DISTINCT
		        SELECT e.child,l.booking,l.property,l.billed FROM lineage l JOIN edges e ON e.parent=l.child
		    )
		    SELECT child,property,MIN(booking) AS booking,MAX(billed) AS billed FROM lineage
		    GROUP BY child,property HAVING COUNT(DISTINCT booking)=1
		) origin ON origin.child=charge.name
		JOIN `tabFolio` f ON f.name=charge.parent AND f.property=origin.property
		SET charge.venue_booking=IF(origin.billed,origin.booking,NULL)
		WHERE (origin.billed AND NULLIF(charge.venue_booking,'') IS NULL)
		   OR (NOT origin.billed AND charge.venue_booking=origin.booking)""")
