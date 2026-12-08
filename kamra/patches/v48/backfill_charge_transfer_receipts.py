"""Preserve surviving pre-upgrade batch retry keys before the next window move."""

from collections import defaultdict

import frappe

from kamra.charge_transfer_receipts import _historical_batch, legacy_batches, receiver_batches, selection_digest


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

	receipt_members = {}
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
			receipt_members[source, key] = set(data["charges"])
			collect(source, key, target, selection_digest(data["charges"]))
		else:
			bindings[source][key] = None

	reserved = defaultdict(set)
	receivers = {}
	for source, key, target, members, digest in receiver_batches():
		reserved[source].add(key)
		receivers[source, key] = target, members
		history = bindings[source]
		if not target or not members.issubset(receipt_members.get((source, key), members)):
			history[key] = None
		elif key in history and history[key] and history[key]["to_folio"] != target:
			history[key] = None
		elif digest:
			collect(source, key, target, digest)

	# A count reserves a key but cannot prove which charge IDs to acknowledge.
	# Capture any remaining legacy evidence while the receiver still exists.
	for property_name, source, key, target, receipt, count in count_only:
		reserved[source].add(key)
		if (source, key) in receivers:
			destination, members = receivers[source, key]
			if destination != target or len(members) > count:
				bindings[source][key] = None
				continue
			if len(members) == count:
				collect(source, key, target, selection_digest(members))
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
			binding = merged.setdefault(key, None)
			observed = receivers.get((source, key))
			if binding and observed and observed[0] != binding["to_folio"]:
				merged[key] = None
		if merged != history:
			frappe.db.set_value("Folio", source, "charge_transfer_history", frappe.as_json(merged), update_modified=False)
