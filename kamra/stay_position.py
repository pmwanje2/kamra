"""Read-only, home-currency financial position of a reservation."""

from collections import defaultdict
from decimal import Decimal

import frappe

from kamra import api, folio
from kamra.authz import require_roles
from kamra.folio import _security_deposit_row_ids, _typed_advance_total
from kamra.ledger import _money, round_money


def _receipts(reservation):
	names = frappe.get_all("Folio", filters={"reservation": reservation}, pluck="name")
	rows = frappe.get_all("Folio Payment", filters={"parent": ("in", names), "parenttype": "Folio"},
	                      fields=["*"]) if names else []
	by_folio = defaultdict(list)
	for row in rows:
		by_folio[row.parent].append(row)

	security_ids = set()
	for name, payments in by_folio.items():
		folio = frappe._dict(name=name, payments=payments)
		security_ids.update(payments[i].name for i in _security_deposit_row_ids(folio))
	receipts = [row for row in rows if row.name not in security_ids and row.refund_of not in security_ids]
	received = sum((_money(row.amount) for row in receipts), Decimal(0))
	held = sum((_money(row.amount) for row in rows), Decimal(0)) - received
	advance = _typed_advance_total(receipts)
	return advance, received - advance, held


def _project_cost(res, fallback):
	"""Price unposted nights without retaining writes or transaction notifications."""
	db = frappe.db
	queues = (db.before_commit, db.after_commit, db.after_rollback)
	callbacks = [list(queue._functions) for queue in queues]
	had_log = hasattr(frappe.local, "_realtime_log")
	realtime = list(getattr(frappe.local, "_realtime_log", None) or [])
	savepoint = "kamra_stay_position"
	db.savepoint(savepoint)
	try:
		folio.post_remaining_nights(res)
		projected = api._guest_folio_sums([res.name]).get(res.name)
		if projected is not None:
			return projected.total, 0
	except Exception:
		return fallback, 1
	finally:
		db.rollback(save_point=savepoint)
		for queue, saved in zip(queues, callbacks, strict=True):
			queue._functions.clear()
			queue._functions.extend(saved)
		if had_log:
			frappe.local._realtime_log = realtime
		elif hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
	return fallback, 1


def stay_position(reservation: str) -> dict:
	res = frappe.get_doc("Reservation", reservation)
	phase = {"Checked In": "in_house", "Checked Out": "departed"}.get(res.status, "pre_arrival")
	advance, payments, held = _receipts(reservation)
	advance = round_money(advance, res.property)
	payments = round_money(payments, res.property)
	received = round_money(_money(advance) + _money(payments), res.property)
	posted = 0
	cost = res.amount_after_tax
	unavailable = 0
	balance = None
	if phase != "pre_arrival":
		sums = api._guest_folio_sums([reservation]).get(reservation)
		posted = round_money(sums.total if sums else 0, res.property)
		balance = round_money(_money(posted) - _money(received), res.property)
		cost = posted
		if phase == "in_house":
			cost, unavailable = _project_cost(res, max(_money(posted), _money(res.amount_after_tax)))
	cost = round_money(cost, res.property)
	net = round_money(_money(cost) - _money(received), res.property)
	return {
		"phase": phase, "total_cost_of_stay": cost, "deposits_received": advance,
		"payments_received": payments, "received": received, "security_deposit_held": round_money(held, res.property),
		"posted_charges": posted, "posted_balance": balance, "estimated_balance_due": max(0, net),
		"credit": max(0, -net), "projection_unavailable": unavailable,
	}


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def get_stay_position(reservation: str) -> dict:
	frappe.get_doc("Reservation", reservation).check_permission("read")
	return stay_position(reservation)
