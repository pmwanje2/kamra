"""Recover the order on existing native POS charges before their descriptions change."""

import re
from collections import Counter, defaultdict
from html import unescape

import frappe

from kamra.audit_report import _NATIVE_OUTLET_PREFIX, _ORDER_PATTERN, _legacy_pos_charge, _legacy_pos_lineage


# post_pos_order is emitted after the room debits, in the delivery transaction.
_DELIVERY_LOG = """
	LEFT JOIN `tabAgent Action Log` delivery ON delivery.name=(
	    SELECT a.name FROM `tabAgent Action Log` a WHERE a.property=bill.property
	      AND a.reference_doctype='POS Order' AND a.reference_name=bill.name
	      AND a.action_type='post_pos_order' ORDER BY a.creation,a.name LIMIT 1)
	LEFT JOIN `tabVersion` delivered ON delivery.name IS NULL AND delivered.name=(
	    SELECT v.name FROM `tabVersion` v WHERE v.ref_doctype='POS Order' AND v.docname=bill.name
	      AND EXISTS (SELECT 1 FROM JSON_TABLE(v.data,'$.changed[*]' COLUMNS (
	          fieldname VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[0]',
	          value_after VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[2]'
	      )) AS change_row WHERE change_row.fieldname COLLATE utf8mb4_unicode_ci='status' AND change_row.value_after COLLATE utf8mb4_unicode_ci='Delivered')
	    ORDER BY v.creation,v.name LIMIT 1)
"""


def _folio_renames():
	"""Replay Frappe's dated rename comments for receipts predating structured destinations."""
	from frappe.translate import get_user_lang

	renames = defaultdict(lambda: defaultdict(list))
	template = "renamed from {0} to {1}"
	for prop, at, owner, content in frappe.db.sql("""SELECT f.property,c.creation,c.owner,c.content
			FROM `tabComment` c JOIN `tabFolio` f ON f.name=c.reference_name
			WHERE c.reference_doctype='Folio' AND c.comment_type='Edit' AND c.content LIKE '%<strong>%'
			ORDER BY c.creation,c.name"""):
		names = re.findall(r"<strong>([^<]+)</strong>", content)
		if len(names) != 2:
			continue
		# A merge also has two bold names. Require the framework's ordinary rename message.
		for pattern in (template, frappe._(template, lang=get_user_lang(owner))):
			old, new = names if pattern.find("{0}") < pattern.find("{1}") else reversed(names)
			if content == pattern.format(frappe.bold(old), frappe.bold(new)):
				renames[prop][unescape(old)].append((at, unescape(new)))
				break
	return renames


def _current_name(renames, name, since):
	while change := next((c for c in renames.get(name, ()) if c[0] > since), None):
		since, name = change
	return name


def _recover_delivery_renames(renames):
	if not renames:
		return
	for name, prop, at, rationale, raw in frappe.db.sql("""SELECT name,property,creation,rationale,after_snapshot
			FROM `tabAgent Action Log` WHERE action_type='post_pos_order' AND reference_doctype='POS Order'
			  AND property IN %s AND JSON_EXTRACT(after_snapshot,'$.folios') IS NULL""", (tuple(renames),)):
		detail, separator, targets = (rationale or "").rpartition(" → ")
		if not separator:
			continue
		original = targets.split(", ")
		folios = [_current_name(renames[prop], target, at) for target in original]
		if original != folios:
			snapshot = frappe.parse_json(raw) or {}
			snapshot["folios"] = folios
			frappe.db.set_value("Agent Action Log", name, {
				"after_snapshot": frappe.as_json(snapshot), "rationale": detail + separator + ", ".join(folios),
			}, update_modified=False)


def _dated_transfer_routes(renames):
	"""Resolve the source at the receipt date while preserving the original audit text."""
	from kamra.charge_transfer_receipts import _transfer_route

	routes = {}
	if renames:
		for name, prop, at, target, rationale in frappe.db.sql("""SELECT name, property, creation, reference_name, rationale
				FROM `tabAgent Action Log` WHERE reference_doctype='Folio'
				AND action_type IN ('transfer_charges','transfer_charge') AND property IN %s""", (tuple(renames),)):
			route = _transfer_route(rationale, target)
			if route:
				source = _current_name(renames[prop], route["source"], at)
				if source != route["source"]:
					routes[name] = rationale[:route.start("source")] + source + rationale[route.end("source"):]
	return routes


def execute():
	from kamra.patches.v48.recover_package_posting_keys import recover_package_posting_keys

	recover_package_posting_keys()
	renames = _folio_renames()
	_recover_delivery_renames(renames)
	routes = _dated_transfer_routes(renames)
	# An open order may already exist when a different charge moves. Its initial delivery cannot be that move.
	frappe.db.sql("""UPDATE `tabFolio Ledger Entry` rev
		JOIN `tabFolio Ledger Entry` dst ON dst.source_name=rev.transfer_target_charge
		  AND dst.property=rev.property AND dst.source_doctype='Folio Charge' AND dst.ledger='Guest'
		  AND rev.description=CONCAT('TRANSFER: to ',dst.folio) AND IFNULL(dst.reversal_of,'')=''
		JOIN `tabPOS Order` bill ON bill.property=dst.property AND bill.posted_to_folio=1
		  AND bill.name=REGEXP_SUBSTR(dst.description, %(pattern)s)
		JOIN `tabFolio Ledger Entry` src ON src.name=rev.reversal_of AND src.source_name=rev.source_name
		  AND src.property=rev.property AND src.folio=rev.folio
		""" + _DELIVERY_LOG + """
		SET rev.transfer_target_charge=NULL, rev.transfer_source_total=0
		WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest' AND IFNULL(rev.reversal_of,'')!=''
		  AND IFNULL(rev.transfer_source_ref,'')=''
		  AND (bill.creation>rev.creation OR bill.business_date>src.business_date
		       OR (COALESCE(delivery.creation,delivered.creation)>=rev.creation
		           AND dst.creation<=COALESCE(delivery.creation,delivered.creation))
		       OR (delivery.name IS NULL AND delivered.name IS NULL AND bill.modified>=rev.creation
		           AND EXISTS (
		               SELECT 1 FROM `tabFolio Charge` copy
		               WHERE copy.parent=dst.folio AND copy.name!=dst.source_name AND copy.auto_posted=0
		                 AND copy.description=src.description AND copy.transaction_code=src.transaction_code
		                 AND copy.posting_date=src.business_date AND COALESCE(NULLIF(copy.total,0),copy.amount)=src.debit-src.credit
		                 AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` e WHERE e.property=src.property
		                     AND e.folio=copy.parent AND e.ledger='Guest' AND e.source_doctype='Folio Charge'
		                     AND e.source_name=copy.name))))""", {"pattern": _ORDER_PATTERN})
	# Earlier runs could stamp a scheduled charge (or its void) from text.
	frappe.db.sql("""UPDATE `tabFolio Charge` fc
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		SET fc.native_pos_order=NULL
		WHERE fc.auto_posted=1 AND fc.charge_type='Food & Beverage'
		  AND IFNULL(fc.native_pos_order,'')!='' AND NOT (""" + _legacy_pos_lineage() + ")")
	# A Guest ledger entry retains the description at posting even if the
	# folio has been edited. Fall back to the folio marker when available.
	frappe.db.sql("""
		UPDATE `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name=fc.parent
		LEFT JOIN `tabFolio Charge` orig ON orig.name=fc.reversal_of AND orig.parent=fc.parent
		LEFT JOIN `tabFolio Ledger Entry` posted ON posted.property=f.property AND posted.folio=f.name
		  AND posted.ledger='Guest' AND posted.source_doctype='Folio Charge'
		  AND posted.source_name=COALESCE(orig.name, fc.name) AND IFNULL(posted.reversal_of,'')=''
		JOIN `tabPOS Order` bill ON bill.property=f.property AND bill.posted_to_folio=1
		  AND bill.name=COALESCE(
		      IF(LOCATE(""" + _NATIVE_OUTLET_PREFIX + """,posted.description)=1,
		         NULLIF(REGEXP_SUBSTR(posted.description, %(pattern)s),''),NULL),
		      IF(LOCATE(""" + _NATIVE_OUTLET_PREFIX + """,COALESCE(orig.description,fc.description))=1,
		         REGEXP_SUBSTR(COALESCE(orig.description,fc.description), %(pattern)s),NULL))
		SET fc.native_pos_order=bill.name
		WHERE fc.parenttype='Folio' AND """ + _legacy_pos_lineage() + """
		  AND IFNULL(fc.native_pos_order,'')=''""", {"pattern": _ORDER_PATTERN})

	# A split can precede or follow a move. Each pass only fills empty origins.
	while True:
		_recover_window_transfers(routes)
		frappe.db.sql("""UPDATE `tabFolio Charge` fc
			JOIN `tabFolio` f ON f.name=fc.parent
			JOIN `tabFolio Charge` parent ON parent.name=COALESCE(NULLIF(fc.reversal_of,''),fc.split_of)
			JOIN `tabFolio` home ON home.name=parent.parent AND home.property=f.property
			JOIN `tabPOS Order` bill ON bill.name=parent.native_pos_order AND bill.property=f.property
			  AND bill.posted_to_folio=1
			SET fc.native_pos_order=bill.name
			WHERE IFNULL(fc.native_pos_order,'')='' AND """ + _legacy_pos_charge())
		if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
			break


def _recover_window_transfers(routes):
	"""Reconstruct unambiguous transfer chains ending at an automatic POS charge."""
	# move_charges saves the receiving folio before posting its new debits. If
	# that version survives, reject later unrelated debits on the same window.
	edges = frappe.db.sql("""
		SELECT rev.name AS reversal, src.source_name AS old_charge, dst.source_name AS new_charge,
		       rev.transfer_target_charge AS recorded_target, src.debit-src.credit AS total,
		       CASE WHEN bill.business_date<=src.business_date
		            AND COALESCE(delivery.creation,delivered.creation)<rev.creation
		            AND src.creation<=COALESCE(delivery.creation,delivered.creation)
		            AND (delivery.name IS NULL OR
		                 COALESCE(JSON_CONTAINS(JSON_EXTRACT(delivery.after_snapshot,'$.folios'),JSON_QUOTE(src.folio)),
		                          FIND_IN_SET(src.folio, REPLACE(SUBSTRING_INDEX(delivery.rationale,' → ',-1),', ',','))))
		            -- A desk entry with identical text may predate the real delivery debit.
		            AND NOT EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` other
		                WHERE other.property=src.property AND other.folio=src.folio AND other.ledger=src.ledger
		                  AND other.source_doctype=src.source_doctype AND other.source_name!=src.source_name
		                  AND IFNULL(other.reversal_of,'')='' AND other.transaction_code=src.transaction_code
		                  AND other.description=src.description AND other.debit=src.debit AND other.credit=src.credit
		                  AND other.creation BETWEEN src.creation AND COALESCE(delivery.creation,delivered.creation))
		            THEN bill.name END AS original_order,
		       fc.name AS surviving_charge, fc.native_pos_order, fc.split_of,
		       JSON_CONTAINS(JSON_EXTRACT(saved.data, '$.added[*][1].name'),JSON_QUOTE(dst.source_name))
		         AND EXISTS (SELECT 1 FROM JSON_TABLE(removed.data, '$.removed[*][1]' COLUMNS (
		               child VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.name',
		               auto_posted INT PATH '$.auto_posted',
		               kind VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.charge_type',
		               description VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.description'
		           )) AS old WHERE old.child COLLATE utf8mb4_unicode_ci=src.source_name AND old.description COLLATE utf8mb4_unicode_ci=dst.description
		               AND old.auto_posted=1 AND old.kind COLLATE utf8mb4_unicode_ci='Food & Beverage') AS versioned
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio Ledger Entry` src ON src.name=rev.reversal_of
		  AND src.property=rev.property AND src.folio=rev.folio AND src.ledger=rev.ledger
		  AND src.source_doctype=rev.source_doctype AND src.source_name=rev.source_name
		  AND src.debit=rev.credit AND src.credit=rev.debit AND IFNULL(src.reversal_of,'')=''
		JOIN `tabFolio Ledger Entry` dst
		  ON dst.folio=SUBSTRING(rev.description, CHAR_LENGTH('TRANSFER: to ')+1)
		  AND dst.property=rev.property AND dst.ledger=rev.ledger AND dst.source_doctype=rev.source_doctype
		  AND dst.source_name!=src.source_name AND IFNULL(dst.reversal_of,'')=''
		  AND dst.debit=src.debit AND dst.credit=src.credit AND dst.transaction_code <=> src.transaction_code
		  AND dst.owner=rev.owner AND dst.business_date=rev.business_date AND dst.creation>=rev.creation
		  AND (IFNULL(rev.transfer_target_charge,'')='' OR rev.transfer_target_charge=dst.source_name)
		LEFT JOIN `tabVersion` saved ON saved.name=(
		    SELECT v.name FROM `tabVersion` v WHERE v.ref_doctype='Folio' AND v.docname=dst.folio
		      AND v.creation BETWEEN rev.creation AND dst.creation ORDER BY v.creation, v.name LIMIT 1)
		LEFT JOIN `tabVersion` removed ON removed.name=(
		    SELECT v.name FROM `tabVersion` v WHERE v.ref_doctype='Folio' AND v.docname=src.folio
		      AND v.creation BETWEEN rev.creation AND saved.creation ORDER BY v.creation, v.name LIMIT 1)
		LEFT JOIN (SELECT name, creation, action_type,
		                  COALESCE(JSON_VALUE(%(routes)s,CONCAT('$.',JSON_QUOTE(name))),rationale) AS rationale
		           FROM `tabAgent Action Log`) action ON saved.name IS NULL AND action.name=(
		    SELECT a.name FROM `tabAgent Action Log` a WHERE a.reference_doctype='Folio'
		      AND a.reference_name=dst.folio AND a.actor=rev.owner AND a.creation>=rev.creation
		      AND a.action_type IN ('transfer_charge','transfer_charges') ORDER BY a.creation,a.name LIMIT 1)
		LEFT JOIN `tabFolio Charge` fc ON fc.name=dst.source_name AND fc.parent=dst.folio
		  AND fc.parenttype='Folio' AND """ + _legacy_pos_charge() + """
		LEFT JOIN `tabPOS Order` bill ON bill.property=src.property AND bill.posted_to_folio=1
		  AND bill.name=REGEXP_SUBSTR(src.description, %(pattern)s) AND bill.creation<=src.creation
		  AND LOCATE(""" + _NATIVE_OUTLET_PREFIX + """,src.description)=1
		""" + _DELIVERY_LOG + """
		WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest'
		  AND rev.description LIKE 'TRANSFER: to %%'
		  AND (rev.transfer_target_charge=dst.source_name
		       OR (EXISTS (SELECT 1 FROM JSON_TABLE(removed.data, '$.removed[*][1]' COLUMNS (
		               child VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.name',
		               description VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.description'
		           )) AS old WHERE old.child COLLATE utf8mb4_unicode_ci=src.source_name AND old.description COLLATE utf8mb4_unicode_ci=dst.description)
		           AND JSON_CONTAINS(JSON_EXTRACT(saved.data, '$.added[*][1].name'),JSON_QUOTE(dst.source_name)))
		       OR (saved.name IS NULL
		           -- A new checkout always posts with its own order marker. A move copies the
		           -- line (possibly edited) and cannot introduce a different order here.
		           AND (NULLIF(REGEXP_SUBSTR(dst.description, %(pattern)s),'') IS NULL
		                OR (bill.name=REGEXP_SUBSTR(dst.description, %(pattern)s)
		                    AND (dst.description=src.description
		                         OR COALESCE(delivery.creation,delivered.creation)<rev.creation)))
		           AND (dst.description=src.description OR bill.name IS NOT NULL)
		           AND (dst.creation BETWEEN rev.creation AND rev.creation + INTERVAL 2 SECOND
		                OR (dst.creation<=action.creation AND (
		                    action.rationale=CONCAT('Moved charge ',src.source_name,' ',src.folio,' → ',dst.folio)
		                    OR (action.action_type='transfer_charges'
		                        AND action.rationale REGEXP '^Moved [0-9]+ charges '
		                        AND LOCATE(CONCAT(src.folio,' → ',dst.folio,': '),
		                            CONCAT(SUBSTR(action.rationale,LOCATE(' charges ',action.rationale)
		                                + CHAR_LENGTH(' charges ')),': '))=1))))))""", {"pattern": _ORDER_PATTERN, "routes": frappe.as_json(routes)}, as_dict=True)

	# Old reversals identify a destination window, not a child. Include *all*
	# competing postings in both counts, including manual rows and deleted hops.
	outgoing = Counter(e.old_charge for e in edges)
	incoming = Counter(e.new_charge for e in edges)
	previous = {e.new_charge: e for e in edges if outgoing[e.old_charge] == incoming[e.new_charge] == 1}
	for leaf in previous.values():
		if not leaf.surviving_charge:
			continue
		path = []
		seen = set()
		row = leaf.new_charge
		while row in previous and row not in seen:
			seen.add(row)
			edge = previous[row]
			path.append(edge)
			row = edge.old_charge
		if row in incoming:  # cycle or an ambiguous earlier transfer
			continue
		orders = {edge.original_order for edge in path if edge.original_order}
		if leaf.native_pos_order:
			# A matching receiving sale alone says nothing about the removed
			# source. Its split parent or a verified move can establish origin.
			if not orders and not (leaf.split_of or all(e.versioned for e in path)):
				continue
			orders.add(leaf.native_pos_order)
		if len(orders) != 1:
			continue
		order, = orders
		if not leaf.native_pos_order:
			frappe.db.set_value("Folio Charge", leaf.new_charge, "native_pos_order", order, update_modified=False)
		for edge in path:
			if not edge.recorded_target:
				frappe.db.set_value("Folio Ledger Entry", edge.reversal, {
					"transfer_target_charge": edge.new_charge, "transfer_source_total": edge.total,
				}, update_modified=False)
