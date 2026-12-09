"""Resolve legacy keyed charge moves from their surviving batch evidence."""

import hashlib
import json
import re
from collections import defaultdict

import frappe

# Historical window moves can change the charge's payer more than once.
# Follow the same transfer evidence for entitlement recovery and receipt ownership.
LEGACY_TRANSFER_ORIGINS = """WITH RECURSIVE moves AS (
	    SELECT rev.property, rev.source_name AS old_charge,
	           COALESCE(NULLIF(rev.transfer_target_charge,''), dst.source_name) AS new_charge,
	           COALESCE((SELECT removed.reservation FROM `tabVersion` v
	               JOIN JSON_TABLE(v.data, '$.removed[*][1]' COLUMNS (
	                   child VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.name',
	                   reservation VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.reservation'
	               )) removed ON removed.child COLLATE utf8mb4_unicode_ci=rev.source_name
	               WHERE v.ref_doctype='Folio' AND v.docname=rev.folio AND v.creation>=rev.creation
	               ORDER BY v.creation,v.name LIMIT 1) COLLATE utf8mb4_unicode_ci, home.reservation) AS source_stay
	    FROM `tabFolio Ledger Entry` rev
	    JOIN `tabFolio` home ON home.name=rev.folio AND home.property=rev.property
	    JOIN `tabFolio Ledger Entry` src ON src.name=rev.reversal_of AND src.folio=rev.folio
	      AND src.property=rev.property AND src.source_name=rev.source_name
	    LEFT JOIN `tabFolio Ledger Entry` dst ON IFNULL(rev.transfer_target_charge,'')=''
	      AND dst.folio=SUBSTRING(rev.description,CHAR_LENGTH('TRANSFER: to ')+1)
	      AND dst.property=rev.property AND dst.source_doctype=rev.source_doctype AND dst.ledger=rev.ledger
	      AND IFNULL(dst.reversal_of,'')='' AND dst.business_date=rev.business_date AND dst.owner=rev.owner
	      AND dst.transaction_code=rev.transaction_code AND dst.debit=rev.credit AND dst.credit=rev.debit
	      AND dst.creation>=rev.creation AND dst.description=src.description
	      AND (dst.creation<=rev.creation + INTERVAL 2 SECOND OR EXISTS (
	          SELECT 1 FROM `tabVersion` v WHERE v.ref_doctype='Folio' AND v.docname=dst.folio
	            AND v.name=(SELECT first_save.name FROM `tabVersion` first_save
	                WHERE first_save.ref_doctype='Folio' AND first_save.docname=dst.folio
	                  AND first_save.creation BETWEEN rev.creation AND dst.creation
	                ORDER BY first_save.creation,first_save.name LIMIT 1)
	            AND v.owner=rev.owner AND JSON_CONTAINS(
	                JSON_EXTRACT(v.data,'$.added[*][1].name'),JSON_QUOTE(dst.source_name))))
	    WHERE rev.source_doctype='Folio Charge' AND rev.ledger='Guest' AND rev.description LIKE 'TRANSFER: to %%'
	), origins(property, charge, reservation, original_charge) AS (
	    SELECT m.property,m.new_charge,m.source_stay,m.old_charge FROM moves m
	    WHERE m.new_charge IS NOT NULL AND NOT EXISTS (SELECT 1 FROM moves prev WHERE prev.property=m.property AND prev.new_charge=m.old_charge)
	    UNION DISTINCT
	    SELECT m.property,m.new_charge,o.reservation,o.original_charge FROM origins o
	    JOIN moves m ON m.property=o.property AND m.old_charge=o.charge
	), origin_stays AS (
	    SELECT property,charge,MIN(reservation) AS reservation,
	       IF(COUNT(DISTINCT original_charge)=1, MIN(original_charge), NULL) AS original_charge
	    FROM origins GROUP BY property,charge
	    HAVING COUNT(*)=COUNT(reservation) AND COUNT(DISTINCT reservation)=1
	)"""


def _exclude_posting_keys(rows):
	"""A legacy caller key and a package posting key once shared a column.

	Only compare against the posting stay. Room postings mint one key per stay
	night even when no allowance is due or a later night uses another package.
	"""
	suspects = [(r.charge, r.src) for r in rows if (r.legacy_key or "").startswith("pkg:")]
	if not suspects:
		return rows
	owned = set(frappe.db.sql(LEGACY_TRANSFER_ORIGINS + """
		SELECT DISTINCT c.name, src.name
		FROM JSON_TABLE(%s,'$[*]' COLUMNS (
		    charge VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[0]',
		    source_folio VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[1]'
		)) input
		JOIN `tabFolio Charge` c ON c.name=input.charge COLLATE utf8mb4_unicode_ci AND c.auto_posted=1
		JOIN `tabFolio` f ON f.name=c.parent AND c.parenttype='Folio'
		JOIN `tabFolio` src ON src.name=input.source_folio COLLATE utf8mb4_unicode_ci AND src.property=f.property
		LEFT JOIN origin_stays o ON o.charge=c.name AND o.property=f.property
		JOIN `tabReservation` stay ON stay.property=f.property AND stay.name=COALESCE(o.reservation COLLATE utf8mb4_unicode_ci,src.reservation)
		WHERE (c.charge_type='Room' AND c.stay_date IS NOT NULL AND
		       c.idempotency_key=CONCAT('pkg:',stay.name,':room:',c.stay_date)
		       AND NOT EXISTS (SELECT 1 FROM `tabVersion` v
		           JOIN JSON_TABLE(v.data,'$.removed[*][1]' COLUMNS (
		               child VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.name',
		               posting_key VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.idempotency_key'
		           )) removed ON removed.child COLLATE utf8mb4_unicode_ci=o.original_charge
		           WHERE v.ref_doctype='Folio' AND IFNULL(removed.posting_key COLLATE utf8mb4_unicode_ci,'')!=c.idempotency_key))
		   OR EXISTS (SELECT 1 FROM `tabReservation Package Allowance` a
		       WHERE a.property=f.property AND a.reservation=stay.name AND a.idempotency_key=c.idempotency_key)
		""", (frappe.as_json(suspects),)))
	return [r for r in rows if not r.legacy_key or (r.charge, r.src) not in owned]


def legacy_batches(property_name=None, source_folio=None, targets=None, *, count_receipt=None):
	"""Yield complete batches for migration, or for a retry on one property and source."""
	# A transfer writes source reversals, saves the receiving children, posts
	# them to the destination ledger, then records one audit event for the batch.
	# A zero-price line has no reversal. Its arrival can still be dated by a
	# receiving Version or zero debit and corroborated at the source folio.
	rows = frappe.db.sql("""
		WITH candidates AS (
		    SELECT c.name,c.parent,f.property,c.amount,c.total,c.description,c.transaction_code,c.charge_type,
		           COALESCE(NULLIF(c.transfer_group_key,''),c.idempotency_key) AS retry_key,
		           IF(IFNULL(c.transfer_group_key,'')='' AND c.auto_posted=1,c.idempotency_key,NULL) AS legacy_key
		    FROM `tabFolio Charge` c JOIN `tabFolio` f ON f.name=c.parent AND c.parenttype='Folio'
		    WHERE (%(property)s IS NULL OR f.property=%(property)s)
		      AND (%(all_targets)s OR c.parent IN %(targets)s)
		      AND (IFNULL(c.transfer_group_key,'')!='' OR (IFNULL(c.transfer_origin,'')='' AND IFNULL(c.idempotency_key,'')!=''))
		), zero_arrivals AS (
		    SELECT c.*,saved.owner AS actor,saved.creation AS arrived
		    FROM candidates c JOIN `tabVersion` saved ON saved.ref_doctype='Folio' AND saved.docname=c.parent
		      AND JSON_CONTAINS(JSON_EXTRACT(saved.data,'$.added[*][1].name'),JSON_QUOTE(c.name))
		    WHERE c.amount=0 AND c.total=0
		    UNION ALL
		    SELECT c.*,posted.owner,posted.creation
		    FROM candidates c JOIN `tabFolio Ledger Entry` posted ON posted.source_name=c.name
		      AND posted.source_doctype='Folio Charge' AND posted.property=c.property AND posted.folio=c.parent
		      AND posted.ledger='Guest' AND IFNULL(posted.reversal_of,'')='' AND posted.debit=0 AND posted.credit=0
		    WHERE c.amount=0 AND c.total=0
		), zero_moves AS (
		    SELECT c.*, receipt.name AS receipt, receipt.rationale, receipt.creation AS logged, src.name AS src
		    FROM zero_arrivals c
		    JOIN `tabAgent Action Log` receipt ON receipt.name=(
		        SELECT action.name FROM `tabAgent Action Log` action
		        WHERE action.property=c.property AND action.actor=c.actor AND action.reference_doctype='Folio'
		          AND action.reference_name=c.parent AND action.action_type IN ('transfer_charges','transfer_charge')
		          AND action.creation>=c.arrived ORDER BY action.creation,action.name LIMIT 1)
		    JOIN `tabFolio` src ON src.property=c.property AND LOCATE(
		        CONCAT(src.name,' → ',c.parent,': '), CONCAT(SUBSTRING(receipt.rationale,
		            LOCATE(' charges ',receipt.rationale)+CHAR_LENGTH(' charges ')),': '))=1
		    WHERE receipt.action_type='transfer_charges' AND (%(source)s IS NULL OR src.name=%(source)s)
		      AND ((IFNULL(receipt.transfer_group_key,'')='' AND IFNULL(receipt.after_snapshot,'')='')
		        OR receipt.name=%(count_receipt)s)
		)
		SELECT DISTINCT receipt.name AS receipt, receipt.rationale, rev.folio AS src,
		       c.parent AS dst, c.name AS charge, c.retry_key, c.legacy_key, rev.source_name AS original
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio` target ON target.name=SUBSTRING(rev.description,CHAR_LENGTH('TRANSFER: to ')+1)
		  AND target.property=rev.property
		JOIN `tabAgent Action Log` receipt ON receipt.name=(
		    SELECT action.name FROM `tabAgent Action Log` action
		    WHERE action.property=rev.property AND action.actor=rev.owner AND action.reference_doctype='Folio'
		      AND action.reference_name=target.name AND action.action_type IN ('transfer_charges','transfer_charge')
		      AND action.creation>=rev.creation ORDER BY action.creation,action.name LIMIT 1)
		JOIN candidates c ON c.parent=target.name AND c.property=rev.property
		WHERE rev.source_doctype='Folio Charge' AND rev.description LIKE 'TRANSFER: to %%'
		  AND (%(source)s IS NULL OR rev.folio=%(source)s)
		  AND IFNULL(rev.reversal_of,'')!='' AND receipt.action_type='transfer_charges'
		  AND ((IFNULL(receipt.transfer_group_key,'')='' AND IFNULL(receipt.after_snapshot,'')='')
		        OR receipt.name=%(count_receipt)s)
		  AND (rev.transfer_target_charge=c.name OR (IFNULL(rev.transfer_target_charge,'')='' AND (
		      EXISTS (SELECT 1 FROM `tabFolio Ledger Entry` posted
		          WHERE posted.source_doctype='Folio Charge' AND posted.source_name=c.name
		            AND posted.property=rev.property AND posted.folio=target.name AND posted.owner=rev.owner
		            AND posted.ledger=rev.ledger AND IFNULL(posted.reversal_of,'')=''
		            AND posted.creation BETWEEN rev.creation AND receipt.creation)
		      OR EXISTS (SELECT 1 FROM `tabVersion` saved
		          WHERE saved.ref_doctype='Folio' AND saved.docname=target.name AND saved.owner=rev.owner
		            AND saved.creation BETWEEN rev.creation AND receipt.creation
		            AND JSON_CONTAINS(JSON_EXTRACT(saved.data,'$.added[*][1].name'),JSON_QUOTE(c.name))))))
		UNION
		SELECT z.receipt,z.rationale,z.src,z.parent,z.name,z.retry_key,z.legacy_key,removed.charge COLLATE utf8mb4_unicode_ci
		FROM zero_moves z
		JOIN `tabVersion` v ON v.name=(SELECT last_save.name FROM `tabVersion` last_save
		    WHERE last_save.ref_doctype='Folio' AND last_save.docname=z.src AND last_save.owner=z.actor
		      AND last_save.creation<=z.arrived ORDER BY last_save.creation DESC,last_save.name DESC LIMIT 1)
		JOIN JSON_TABLE(v.data,'$.removed[*][1]' COLUMNS (
		    charge VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.name',
		    kind VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.charge_type',
		    memo TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.description',
		    amount DECIMAL(21,9) PATH '$.amount', total DECIMAL(21,9) PATH '$.total'
		)) removed ON removed.amount=0 AND removed.total=0 AND removed.kind COLLATE utf8mb4_unicode_ci=z.charge_type
		  AND removed.memo COLLATE utf8mb4_unicode_ci=z.description
		UNION
		SELECT z.receipt,z.rationale,z.src,z.parent,z.name,z.retry_key,z.legacy_key,old.source_name
		FROM zero_moves z JOIN `tabFolio Ledger Entry` old ON old.property=z.property AND old.folio=z.src
		  AND old.source_doctype='Folio Charge' AND old.ledger='Guest' AND old.debit=0 AND old.credit=0
		  AND old.creation<=z.arrived AND old.transaction_code=z.transaction_code AND old.description=z.description
		WHERE z.arrived BETWEEN z.logged - INTERVAL 2 SECOND AND z.logged
		  AND NOT EXISTS (SELECT 1 FROM `tabFolio Charge` present WHERE present.name=old.source_name)
		""", {"property": property_name, "source": source_folio, "count_receipt": count_receipt,
		      "all_targets": targets is None, "targets": tuple(targets or ("",))}, as_dict=True)

	# Membership of the whole batch is enough. Two equal-valued rows need
	# no guessed one-to-one pairing with the individual reversals.
	batches = defaultdict(list)
	for row in _exclude_posting_keys(rows):
		batches[(row.receipt, row.src, row.dst)].append(row)
	for (receipt, source, target), parts in batches.items():
		keys = {p.retry_key for p in parts}
		moved = len({p.charge for p in parts})
		originals = {p.original for p in parts}
		if len(originals) != moved:
			continue
		summary = f"Moved {moved} charges {source} → {target}"
		if len(keys) == 1 and ((parts[0].rationale or "") + ": ").startswith(summary + ": "):
			yield receipt, source, target, keys.pop(), originals


def selection_digest(charge_rows):
	"""Order-independent identity for the whole standing batch on each receiving row."""
	encoded = json.dumps(sorted(charge_rows), separators=(",", ":")).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def receiver_mapping(pairs):
	"""Return a one-to-one child -> original map, allowing repeated observations of a pair."""
	pairs = set(pairs)
	mapping = dict(pairs)
	if (not all(mapping) or not all(mapping.values()) or len(mapping) != len(pairs)
	    or len(set(mapping.values())) != len(pairs)):
		return None
	return mapping


def receiver_batches(source=None, key=None):
	"""Resolve each source/key across every destination before checking the requested folio.

	One destination save adds the whole transfer. Removals and surviving
	children can identify individual members, but only their stored digest
	can identify the whole batch. row_changed contains edits, never arrivals.
	"""
	rows = frappe.db.sql("""
		WITH snapshots AS (
		    SELECT v.name AS event, v.docname AS target, p.*,
		           COUNT(*) OVER (PARTITION BY v.name,p.section_no) AS charge_count
		    FROM `tabVersion` v
		    JOIN `tabFolio` dst ON dst.name=v.docname
		    JOIN JSON_TABLE(JSON_ARRAY(JSON_QUERY(v.data,'$.added'),JSON_QUERY(v.data,'$.removed')),
		        '$[*]' COLUMNS (section_no FOR ORDINALITY, NESTED PATH '$[*]' COLUMNS (
		            fieldname VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[0]',
		            child VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[1].name',
		            retry_key VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[1].transfer_group_key',
		            origin TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[1].transfer_origin'
		        ))) p ON p.fieldname COLLATE utf8mb4_unicode_ci='charges'
		    WHERE v.ref_doctype='Folio' AND (%(source)s IS NULL OR dst.property=(
		        SELECT property FROM `tabFolio` WHERE name=%(source)s))
		), receivers AS (
		    SELECT parent AS target, name AS child, transfer_group_key AS retry_key, transfer_origin AS origin,
		           NULL AS addition, 0 AS charge_count
		    FROM `tabFolio Charge` WHERE parenttype='Folio' AND IFNULL(transfer_group_key,'')!=''
		      AND (%(key)s IS NULL OR transfer_group_key=%(key)s)
		    UNION ALL
		    SELECT target,child COLLATE utf8mb4_unicode_ci,retry_key COLLATE utf8mb4_unicode_ci,
		           origin COLLATE utf8mb4_unicode_ci,IF(section_no=1,event,NULL),charge_count FROM snapshots
		)
		SELECT src.name AS source,r.retry_key,r.target,r.child,r.addition,r.charge_count,
		       JSON_VALUE(r.origin,'$.charge') AS original,JSON_VALUE(r.origin,'$.batch') AS digest
		FROM receivers r JOIN `tabFolio` dst ON dst.name=r.target
		JOIN `tabFolio` src ON src.property=dst.property AND src.name=JSON_VALUE(r.origin,'$.folio') COLLATE utf8mb4_unicode_ci
		WHERE IFNULL(r.retry_key,'')!='' AND (%(key)s IS NULL OR r.retry_key=%(key)s)
		  AND (%(source)s IS NULL OR src.name=%(source)s)
	""", {"source": source, "key": key}, as_dict=True)
	batches = defaultdict(list)
	for row in rows:
		batches[row.source, row.retry_key].append(row)
	for (src, retry_key), parts in batches.items():
		destinations = {p.target for p in parts}
		originals = {p.original for p in parts}
		digests = {p.digest for p in parts if p.digest}
		additions = defaultdict(list)
		for part in parts:
			if part.addition:
				additions[part.addition].append(part)
		mapping = receiver_mapping((p.child, p.original) for p in parts)
		consistent = len(destinations) == 1 and mapping is not None
		for added in additions.values():
			# Count before filtering by source/key. An incomplete or mixed save
			# cannot upgrade a subset of its rows into a complete selection.
			members = {p.original for p in added}
			if len(added) == added[0].charge_count:
				if (members != originals or len(members) != len(added)
				    or len({p.child for p in added}) != len(added)):
					consistent = False
				if all(members):
					digests.add(selection_digest(members))
		target = next(iter(destinations)) if consistent and len(digests) <= 1 else None
		yield src, retry_key, target, mapping, next(iter(digests), None)


def _conflict():
	frappe.throw(frappe._("This retry key already belongs to a different transfer."))


def _historical_batch(property_name, source, key, *, count_receipt=None):
	"""Return verified destination, surviving original IDs and any whole-batch digest.

	None means there is no evidence for this source and key. A proven but
	inconsistent history is a conflict, never permission to start another move.
	"""
	# Restrict legacy evidence to the source key and candidate destination folios.
	params = {"property": property_name, "source": source, "key": key}
	rows = frappe.db.sql("""SELECT c.name AS charge,c.parent AS target,%(source)s AS src,
		       c.transfer_origin,c.amount,c.total,IF(IFNULL(c.transfer_group_key,'')='' AND c.auto_posted=1,c.idempotency_key,NULL) AS legacy_key
		FROM `tabFolio Charge` c JOIN `tabFolio` f ON f.name=c.parent AND f.property=%(property)s
		WHERE c.parenttype='Folio' AND c.parent!=%(source)s AND (c.transfer_group_key=%(key)s OR
		      (IFNULL(c.transfer_origin,'')='' AND IFNULL(c.transfer_group_key,'')='' AND c.idempotency_key=%(key)s))""", params, as_dict=True)
	candidates = _exclude_posting_keys(rows)
	edges = set()
	digests = set()
	legacy = []
	for row in candidates:
		origin = frappe.parse_json(row.transfer_origin)
		if not origin:
			legacy.append(row)
		elif origin["folio"] == source:
			edges.add((origin["charge"], row.charge, row.target))
			if origin.get("batch"):
				digests.add(origin["batch"])
	destinations = set()
	originals = set()
	if legacy:
		targets = {row.target for row in legacy}
		batches = [(target, members) for _, _, target, batch_key, members in
		           legacy_batches(property_name, source, targets, count_receipt=count_receipt) if batch_key == key]
		if batches:
			if len(batches) != 1 or edges:
				_conflict()
			destination, originals = batches[0]
			destinations.add(destination)
			digests.add(selection_digest(originals))
		else:
			edges.update(_legacy_ledger_edges(params, legacy))
			zero_rows = [row.charge for row in legacy if not row.amount and not row.total]
			if zero_rows and not count_receipt and _unresolved_zero_move(params, zero_rows):
				_conflict()
	destinations.update(target for _, _, target in edges)
	if len(destinations) > 1 or len(digests) > 1:
		_conflict()
	target = next(iter(destinations), None)
	pairs = {(child, original) for original, child, _ in edges}
	for _, _, saved_target, mapping, saved_digest in receiver_batches(source, key):
		if not saved_target or (target and saved_target != target):
			_conflict()
		target = saved_target
		pairs.update(mapping.items())
		if saved_digest:
			digests.add(saved_digest)
	if not target:
		return None
	mapping = receiver_mapping(pairs)
	if mapping is None or len(digests) > 1 or (not digests and not count_receipt):
		_conflict()
	originals.update(mapping.values())
	return target, originals, next(iter(digests), None)


def transfer_replay(src, selection, key, *, to_folio, to_reservation):
	"""Verify the selection and destination before replaying or allowing a new move."""
	receipts = frappe.db.sql("""SELECT name, reference_name, after_snapshot
		FROM `tabAgent Action Log`
		WHERE transfer_group_key=%s AND property=%s AND action_type='transfer_charges'
		  AND reference_doctype='Folio' AND JSON_VALUE(after_snapshot, '$.from_folio')=%s
		ORDER BY creation, name LIMIT 2""", (key, src.property, src.name))
	if len(receipts) > 1:
		_conflict()
	if receipts:
		receipt, target, snapshot = receipts[0]
		data = frappe.parse_json(snapshot)
		if len(selection) != int(data["moved"]) or selection.intersection(row.name for row in src.charges):
			_conflict()
		if data.get("charges") is not None and set(data["charges"]) != selection:
			_conflict()
	else:
		receipt, target, data = None, None, {}

	history = frappe.parse_json(src.charge_transfer_history) or {}
	if key in history:
		binding = history[key]
		# An ambiguous pre-upgrade key stays reserved and cannot authorize a move.
		if (not binding or binding.get("batch") != selection_digest(selection)
		    or not selection.issuperset(binding.get("members", ()))
		    or binding.get("moved", len(selection)) != len(selection)):
			_conflict()
		if receipt and binding.get("receipt") not in (None, receipt):
			_conflict()
		if target and target != binding["to_folio"]:
			_conflict()
		target = binding["to_folio"]
	# A saved batch or a named receipt is itself proof of membership. Check
	# any surviving receiver evidence against it before acknowledging the retry.
	if key in history or data.get("charges") is not None:
		known = (history.get(key) or {}).get("receivers", {})
		for _, _, saved_target, mapping, digest in receiver_batches(src.name, key):
			if (saved_target != target or not selection.issuperset(mapping.values())
			    or (digest and digest != selection_digest(selection))
			    or receiver_mapping(known.items() | mapping.items()) is None):
				_conflict()
	else:
		evidence = _historical_batch(src.property, src.name, key, count_receipt=receipt)
		if evidence is None:
			if receipts:
				_conflict()
			return None
		destination, originals, digest = evidence
		if target and target != destination:
			_conflict()
		if digest:
			if digest != selection_digest(selection) or not originals.issubset(selection):
				_conflict()
		elif originals != selection:
			_conflict()
		target = destination
	if to_folio:
		matches = target == to_folio
	else:
		# Validate indirect destinations without opening a new billing window
		# during a retry. The original destination may have closed since then.
		folio = frappe.db.get_value("Folio", {"property": src.property, "name": target},
		                            ["reservation", "folio_type", "payee_type", "payee_company"], as_dict=True)
		if to_reservation:
			matches = (folio and folio.reservation == to_reservation and to_reservation != src.reservation
			           and folio.folio_type == "Guest")
		else:
			company = src.reservation and frappe.db.get_value("Reservation", src.reservation, "company")
			matches = (folio and company and folio.reservation == src.reservation and (
				(folio.payee_type == "Company" and folio.payee_company == company)
				or (folio.folio_type == "Company" and not folio.payee_type)))
	if not matches:
		_conflict()
	return {"ok": True, "idempotent_replay": 1, "moved": len(selection), "to_folio": target}


def _unresolved_zero_move(params, candidates):
	"""A possible missing zero-price source proves neither a replay nor a fresh key.

	Old zero-price moves did not write reversals. Once the batch audit has been
	pruned, equal postings on two windows cannot identify a particular move.
	"""
	return frappe.db.sql("""SELECT 1
		FROM `tabFolio Charge` c
		JOIN `tabFolio Ledger Entry` dst ON dst.property=%(property)s AND dst.folio=c.parent
		  AND dst.ledger='Guest' AND dst.source_doctype='Folio Charge' AND dst.source_name=c.name
		  AND dst.debit=0 AND dst.credit=0
		JOIN `tabFolio Ledger Entry` old ON old.property=dst.property AND old.folio=%(source)s
		  AND old.ledger=dst.ledger AND old.source_doctype=dst.source_doctype AND old.debit=0 AND old.credit=0
		  AND old.creation<=dst.creation AND old.transaction_code=dst.transaction_code
		WHERE c.name IN %(candidates)s AND NOT EXISTS (
		    SELECT 1 FROM `tabFolio Charge` present WHERE present.name=old.source_name)
		LIMIT 1""", dict(params, candidates=tuple(candidates)))


def _legacy_ledger_edges(params, candidates):
	"""Use the transfer reversal when the original batch audit is no longer available."""
	params = dict(params, candidates=tuple(row.charge for row in candidates))
	return frappe.db.sql("""SELECT DISTINCT rev.source_name, c.name, c.parent
		FROM `tabFolio Ledger Entry` rev
		JOIN `tabFolio` f ON f.property=rev.property AND rev.description=CONCAT('TRANSFER: to ',f.name)
		JOIN `tabFolio Charge` c ON c.parent=f.name AND c.parenttype='Folio'
		WHERE rev.property=%(property)s AND rev.folio=%(source)s
		  AND rev.ledger='Guest' AND rev.source_doctype='Folio Charge' AND IFNULL(rev.reversal_of,'')!=''
		  AND c.name IN %(candidates)s
		  AND (rev.transfer_target_charge=c.name OR (IFNULL(rev.transfer_target_charge,'')='' AND EXISTS (
		      SELECT 1 FROM `tabFolio Ledger Entry` dst
		      JOIN `tabFolio Ledger Entry` original ON original.name=rev.reversal_of AND original.description=dst.description
		      WHERE dst.source_name=c.name AND dst.folio=f.name
		        AND dst.property=f.property AND dst.source_doctype=rev.source_doctype AND dst.ledger=rev.ledger
		        AND IFNULL(dst.reversal_of,'')='' AND dst.business_date=rev.business_date AND dst.owner=rev.owner
		        AND dst.transaction_code=rev.transaction_code AND dst.debit=rev.credit AND dst.credit=rev.debit
		        AND dst.creation BETWEEN rev.creation AND rev.creation + INTERVAL 2 SECOND)))""",
		params)


def rename_transfer_references(property_name, old, new):
	"""Frappe renames Link columns and Version.docname before after_rename.
	Move the embedded identities in the same transaction, leaving charge IDs,
	retry keys, free-text reasons and batch digests intact.
	"""
	params = {"property": property_name, "old": old, "new": new}
	frappe.db.sql("""UPDATE `tabFolio Charge` c JOIN `tabFolio` f ON f.name=c.parent
		SET c.transfer_origin=JSON_SET(c.transfer_origin,'$.folio',%(new)s)
		WHERE f.property=%(property)s AND c.parenttype='Folio'
		  AND JSON_VALUE(c.transfer_origin,'$.folio')=%(old)s""", params)
	frappe.db.sql("""UPDATE `tabAgent Action Log`
		SET after_snapshot=JSON_SET(after_snapshot,'$.from_folio',%(new)s)
		WHERE property=%(property)s AND reference_doctype='Folio' AND action_type='transfer_charges'
		  AND JSON_VALUE(after_snapshot,'$.from_folio')=%(old)s""", params)
	frappe.db.sql("""UPDATE `tabFolio Ledger Entry` SET description=CONCAT('TRANSFER: to ',%(new)s)
		WHERE property=%(property)s AND source_doctype='Folio Charge' AND IFNULL(reversal_of,'')!=''
		  AND description=CONCAT('TRANSFER: to ',%(old)s)""", params)

	for name, rationale, raw in frappe.db.sql("""SELECT name, rationale, after_snapshot FROM `tabAgent Action Log`
			WHERE property=%(property)s AND reference_doctype='POS Order' AND action_type='post_pos_order'
			  AND (LOCATE(%(old)s,rationale)>0 OR JSON_CONTAINS(JSON_EXTRACT(after_snapshot,'$.folios'),
			       JSON_QUOTE(%(old)s))) FOR UPDATE""", params):
		snapshot = frappe.parse_json(raw) or {}
		folios = snapshot.get("folios")
		if folios is None:
			_, separator, targets = (rationale or "").rpartition(" → ")
			folios = targets.split(", ") if separator else []
		if folios and old in folios:
			snapshot["folios"] = [new if target == old else target for target in folios]
			values = {"after_snapshot": frappe.as_json(snapshot)}
			suffix = " → " + ", ".join(folios)
			if (rationale or "").endswith(suffix):
				values["rationale"] = rationale.removesuffix(suffix) + " → " + ", ".join(snapshot["folios"])
			frappe.db.set_value("Agent Action Log", name, values, update_modified=False)

	for name, raw in frappe.db.sql("""SELECT name, charge_transfer_history FROM `tabFolio`
			WHERE property=%(property)s AND charge_transfer_history IS NOT NULL FOR UPDATE""", params):
		history = frappe.parse_json(raw) or {}
		bindings = [v for v in history.values() if v and v.get("to_folio") == old]
		for binding in bindings:
			binding["to_folio"] = new
		if bindings:
			frappe.db.set_value("Folio", name, "charge_transfer_history", frappe.as_json(history), update_modified=False)

	for name, rationale, target in frappe.db.sql("""SELECT name, rationale, reference_name FROM `tabAgent Action Log`
			WHERE property=%(property)s AND reference_doctype='Folio'
			  AND action_type IN ('transfer_charges','transfer_charge') AND LOCATE(%(old)s,rationale)>0 FOR UPDATE""", params):
		# Frappe has already renamed the dynamic destination link.
		saved_target = old if target == new else target
		route = _transfer_route(rationale, saved_target)
		if route and (route["source"] == old or saved_target == old):
			source = new if route["source"] == old else route["source"]
			frappe.db.set_value("Agent Action Log", name, "rationale",
			                    f"{route['prefix']}{source} → {target}{route['reason'] or ''}", update_modified=False)

	for name, raw in frappe.db.sql("""SELECT v.name, v.data FROM `tabVersion` v
			JOIN `tabFolio` f ON f.name=v.docname AND f.property=%(property)s
			WHERE v.ref_doctype='Folio' AND LOCATE('transfer_origin',v.data)>0 FOR UPDATE""", params):
		data = frappe.parse_json(raw)
		changed = False
		for section in ("added", "removed"):
			for field, row in data.get(section) or ():
				if field != "charges":
					continue
				origin = frappe.parse_json(row.get("transfer_origin"))
				if origin and origin.get("folio") == old:
					origin["folio"] = new
					row["transfer_origin"] = frappe.as_json(origin)
					changed = True
				if row.get("parent") == old:
					row["parent"] = new
					changed = True
		if changed:
			frappe.db.set_value("Version", name, "data", frappe.as_json(data), update_modified=False)


def _transfer_route(rationale, destination):
	"""Anchor the optional reason after the known destination, including punctuation in names."""
	if not destination:
		return None
	return re.fullmatch(r"(?P<prefix>Moved (?:[0-9]+ charges|charge \S+) )(?P<source>.+?) → "
	                    + re.escape(destination) + r"(?P<reason>: .*)?", rationale or "", re.DOTALL)


def guard_folio_merge(old, new):
	"""Merging deletes one parent and cannot retain its independent retry-key namespace."""
	names = tuple(sorted((old, new)))
	frappe.db.sql("SELECT name FROM `tabFolio` WHERE name IN %s ORDER BY name FOR UPDATE", (names,))
	def reject():
		frappe.throw(frappe._("Folios with charge transfer history cannot be merged."))

	# Check both endpoints even when the receipt or the receiving charge has been pruned.
	for query in (
		"""SELECT 1 FROM `tabFolio` WHERE name IN %(names)s AND JSON_LENGTH(charge_transfer_history)>0""",
		"""SELECT 1 FROM `tabFolio` f JOIN JSON_TABLE(f.charge_transfer_history,'$.*'
		   COLUMNS(target VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$.to_folio')) h WHERE h.target COLLATE utf8mb4_unicode_ci IN %(names)s""",
		"""SELECT 1 FROM `tabFolio Charge` WHERE parenttype='Folio' AND NULLIF(transfer_origin,'') IS NOT NULL
		   AND (parent IN %(names)s OR JSON_VALUE(transfer_origin,'$.folio') IN %(names)s)""",
		"""SELECT 1 FROM `tabFolio Ledger Entry` WHERE source_doctype='Folio Charge' AND NULLIF(reversal_of,'') IS NOT NULL
		   AND description LIKE 'TRANSFER: to %%' AND (folio IN %(names)s OR
		   SUBSTRING(description,CHAR_LENGTH('TRANSFER: to ')+1) IN %(names)s)""",
		"""SELECT 1 FROM `tabVersion` v JOIN JSON_TABLE(JSON_ARRAY(JSON_QUERY(v.data,'$.added'),
		   JSON_QUERY(v.data,'$.removed')), '$[*][*]' COLUMNS(fieldname VARCHAR(140) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[0]',
		   origin TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci PATH '$[1].transfer_origin')) snapshot WHERE v.ref_doctype='Folio'
		   AND snapshot.fieldname COLLATE utf8mb4_unicode_ci='charges' AND JSON_VALUE(snapshot.origin,'$.folio') IS NOT NULL
		   AND (v.docname IN %(names)s OR JSON_VALUE(snapshot.origin,'$.folio') COLLATE utf8mb4_unicode_ci IN %(names)s)""",
	):
		if frappe.db.sql(query + " LIMIT 1 FOR UPDATE", {"names": names}):
			reject()
	for target, source, rationale in frappe.db.sql("""SELECT reference_name, JSON_VALUE(after_snapshot,'$.from_folio'), rationale
			FROM `tabAgent Action Log` WHERE reference_doctype='Folio' AND action_type IN ('transfer_charges','transfer_charge')
			AND (reference_name IN %(names)s OR JSON_VALUE(after_snapshot,'$.from_folio') IN %(names)s
			     OR LOCATE(%(old)s,rationale)>0 OR LOCATE(%(new)s,rationale)>0) FOR UPDATE""",
			{"names": names, "old": old, "new": new}):
		if target in names or source in names:
			reject()
		route = _transfer_route(rationale, target)
		if route and route["source"] in names:
			reject()
