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


def _merge_binding(previous, incoming):
	"""Combine independent constraints. Old JSON null means no usable proof was saved."""
	previous = previous or {}
	if previous.get("conflict") or incoming.get("conflict"):
		return {"conflict": True}
	binding = dict(previous)
	for field in ("to_folio", "batch", "moved"):
		value = incoming.get(field)
		if value is not None:
			if binding.get(field) not in (None, value):
				return {"conflict": True}
			binding[field] = value

	members = set(previous.get("members", ())).union(incoming.get("members", ()))
	if members:
		binding["members"] = sorted(members)
	count = binding.get("moved")
	if count is not None:
		if len(members) > count:
			return {"conflict": True}
		if len(members) == count:
			digest = selection_digest(members)
			if binding.get("batch") not in (None, digest):
				return {"conflict": True}
			binding["batch"] = digest
	return binding


def _backfill_source_history():
	"""Retain both whole-batch proof and every observed member before the evidence is pruned."""
	bindings = defaultdict(dict)

	def collect(source, key, **evidence):
		history = bindings[source]
		history[key] = _merge_binding(history.get(key), evidence)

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
		charges = data.get("charges")
		if charges is None:
			collect(source, key, to_folio=target, moved=data["moved"])
			count_only.append((property_name, source, key, receipt))
		elif len(charges) == len(set(charges)) == data["moved"]:
			collect(source, key, to_folio=target, moved=len(charges), members=charges)
		else:
			collect(source, key, conflict=True)

	for source, key, target, members, digest in receiver_batches():
		if target:
			collect(source, key, to_folio=target, members=members, batch=digest)
		else:
			collect(source, key, conflict=True)

	for property_name, source, key, receipt in count_only:
		binding = bindings[source][key]
		if binding.get("batch") or binding.get("conflict"):
			continue
		try:
			evidence = _historical_batch(property_name, source, key, count_receipt=receipt)
		except frappe.ValidationError:
			collect(source, key, conflict=True)
			continue
		if evidence:
			target, members, digest = evidence
			collect(source, key, to_folio=target, members=members, batch=digest)

	for source, found in bindings.items():
		raw = frappe.db.get_value("Folio", source, "charge_transfer_history", for_update=True)
		history = frappe.parse_json(raw) or {}
		merged = dict(history)
		for key, binding in found.items():
			merged[key] = _merge_binding(history.get(key), binding)
		if merged != history:
			frappe.db.set_value("Folio", source, "charge_transfer_history", frappe.as_json(merged), update_modified=False)
