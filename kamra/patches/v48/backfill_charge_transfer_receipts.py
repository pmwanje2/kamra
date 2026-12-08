"""Preserve surviving pre-upgrade batch retry keys before the next window move."""

from collections import defaultdict

import frappe

from kamra.charge_transfer_receipts import _historical_batch, legacy_batches, selection_digest


def execute():
	for receipt, source, target, key, originals in legacy_batches():
		frappe.db.set_value("Agent Action Log", receipt, {
			"transfer_group_key": key,
			"after_snapshot": frappe.as_json({"from_folio": source, "moved": len(originals), "charges": sorted(originals)}),
		}, update_modified=False)
	_backfill_source_history()


def _backfill_source_history():
	"""Retain proven pre-upgrade batches before receivers or receipts are removed."""
	bindings = defaultdict(dict)

	def collect(source, key, target, digest):
		binding = {"to_folio": target, "batch": digest}
		history = bindings[source]
		# A reused historical key cannot identify either move unambiguously.
		history[key] = binding if history.get(key, binding) == binding else None

	count_only = []
	for property_name, source, key, target, receipt, snapshot in frappe.db.sql("""
		SELECT src.property, src.name, a.transfer_group_key, dst.name, a.name, a.after_snapshot
		FROM `tabAgent Action Log` a
		JOIN `tabFolio` dst ON dst.name=a.reference_name AND dst.property=a.property
		JOIN `tabFolio` src ON src.name=JSON_VALUE(a.after_snapshot,'$.from_folio') AND src.property=a.property
		WHERE a.action_type='transfer_charges' AND a.reference_doctype='Folio'
		  AND IFNULL(a.transfer_group_key,'')!=''
	"""):
		data = frappe.parse_json(snapshot)
		if data.get("charges") is None:
			count_only.append((property_name, source, key, target, receipt, data["moved"]))
		elif len(data["charges"]) == len(set(data["charges"])) == data["moved"]:
			collect(source, key, target, selection_digest(data["charges"]))
		else:
			bindings[source][key] = None

	# R18 also put the complete selection digest on each receiving child.
	# Its removal snapshot can still prove the move after the last child left.
	for source, key, target, digest in frappe.db.sql("""
		WITH receivers AS (
		    SELECT parent AS target, transfer_group_key AS retry_key, transfer_origin AS origin
		    FROM `tabFolio Charge` WHERE parenttype='Folio' AND IFNULL(transfer_group_key,'')!=''
		    UNION ALL
		    SELECT v.docname, gone.retry_key, gone.origin
		    FROM `tabVersion` v
		    JOIN JSON_TABLE(v.data,'$.removed[*][1]' COLUMNS (
		        retry_key VARCHAR(140) PATH '$.transfer_group_key', origin TEXT PATH '$.transfer_origin'
		    )) gone ON IFNULL(gone.retry_key,'')!=''
		    WHERE v.ref_doctype='Folio'
		)
		SELECT DISTINCT src.name, r.retry_key, dst.name, JSON_VALUE(r.origin,'$.batch')
		FROM receivers r JOIN `tabFolio` dst ON dst.name=r.target
		JOIN `tabFolio` src ON src.property=dst.property AND src.name=JSON_VALUE(r.origin,'$.folio')
		WHERE JSON_VALUE(r.origin,'$.batch') REGEXP '^[0-9a-f]{64}$'
	"""):
		collect(source, key, target, digest)

	# A count reserves a key but cannot prove which charge IDs to acknowledge.
	# Capture any remaining legacy evidence while the receiver still exists.
	reserved = defaultdict(set)
	for property_name, source, key, target, receipt, count in count_only:
		reserved[source].add(key)
		if key in bindings[source]:
			binding = bindings[source][key]
			if binding and binding["to_folio"] != target:
				bindings[source][key] = None
			continue
		try:
			evidence = _historical_batch(property_name, source, key, count_receipt=receipt)
		except frappe.ValidationError:
			bindings[source][key] = None
			continue
		if evidence:
			destination, originals, digest = evidence
			if destination == target and (digest or len(originals) == count):
				collect(source, key, target, digest or selection_digest(originals))
			else:
				bindings[source][key] = None

	for source, found in bindings.items():
		raw = frappe.db.get_value("Folio", source, "charge_transfer_history", for_update=True)
		history = frappe.parse_json(raw) or {}
		merged = dict(history)
		for key, binding in found.items():
			merged[key] = binding if history.get(key, binding) == binding else None
		for key in reserved[source]:
			merged.setdefault(key, None)
		if merged != history:
			frappe.db.set_value("Folio", source, "charge_transfer_history", frappe.as_json(merged), update_modified=False)
