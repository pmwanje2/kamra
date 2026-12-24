"""Read-only, home-currency financial position of a reservation."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from functools import wraps
from threading import Lock

import frappe

from kamra import api, folio
from kamra.authz import require_roles
from kamra.fixed_charges import booked_upsell_totals
from kamra.folio import (
	_security_deposit_row_ids,
	_typed_advance_total,
	refunds_from_the_erp_form,
	without_cancelled_refunds,
)
from kamra.ledger import _money, round_money


def _receipts(reservation):
	names = frappe.get_all("Folio", filters={"reservation": reservation, "folio_type": "Guest"}, pluck="name")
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
	standing = without_cancelled_refunds(receipts)
	advance = _typed_advance_total(standing) - sum(refunds_from_the_erp_form(standing).values(), Decimal(0))
	return advance, received - advance, held


# Error Log uses MyISAM, outside the projection savepoint. Only discard logs
# from this execution context; other requests in the worker still log normally.
_in_projection = ContextVar("kamra_stay_projection", default=False)
_logger_lock = Lock()
_active_projections = 0


@contextmanager
def _suppress_projection_errors():
	global _active_projections
	with _logger_lock:
		if _active_projections == 0:
			original = frappe.log_error

			@wraps(original)
			def log_outside_projection(*args, **kwargs):
				if not _in_projection.get():
					return original(*args, **kwargs)

			frappe.log_error = log_outside_projection
		_active_projections += 1
		# Each overlapping caller must restore the same original logger, even
		# if the caller that installed the wrapper finishes first.
		restore = frappe.log_error
	token = _in_projection.set(True)
	try:
		yield
	finally:
		_in_projection.reset(token)
		with _logger_lock:
			_active_projections -= 1
			if _active_projections == 0:
				frappe.log_error = restore.__wrapped__


def _project_cost(res):
	"""Price unposted nights without retaining writes or transaction notifications."""
	db = frappe.db
	queues = (db.before_commit, db.after_commit, db.after_rollback)
	callbacks = [list(queue._functions) for queue in queues]
	had_log = hasattr(frappe.local, "_realtime_log")
	realtime = list(getattr(frappe.local, "_realtime_log", None) or [])
	savepoint = "kamra_stay_position"
	db.savepoint(savepoint)
	try:
		with _suppress_projection_errors():
			unposted = folio.post_remaining_nights(res)
			projected = api._guest_folio_sums([res.name]).get(res.name)
		if projected is not None:
			return projected.total, unposted
	except Exception:
		return None, None
	finally:
		db.rollback(save_point=savepoint)
		for queue, saved in zip(queues, callbacks, strict=True):
			queue._functions.clear()
			queue._functions.extend(saved)
		if had_log:
			frappe.local._realtime_log = realtime
		elif hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
	return None, None


def stay_position(reservation: str) -> dict:
	res = frappe.get_doc("Reservation", reservation)
	phase = {"Checked In": "in_house", "Checked Out": "departed",
	         "Cancelled": "ended", "No Show": "ended"}.get(res.status, "pre_arrival")
	advance, payments, held = _receipts(reservation)
	advance = round_money(advance, res.property)
	payments = round_money(payments, res.property)
	received = round_money(_money(advance) + _money(payments), res.property)
	posted = 0
	balance = None
	cost = None
	unavailable = 0
	unposted = None
	if phase != "pre_arrival":
		sums = api._guest_folio_sums([reservation]).get(reservation)
		posted = round_money(sums.total if sums else 0, res.property)
		if phase == "in_house":
			balance = round_money(_money(posted) - _money(received), res.property)
			cost, unposted = _project_cost(res)
			unavailable = int(cost is None)
		else:
			cost = posted
			balance = round_money(sums.due if sums else 0, res.property)

	if cost is None:
		warnings = {}
		extras = booked_upsell_totals([reservation], warnings=warnings)
		cost = _money(res.amount_after_tax) + extras.get(reservation, 0)
		if phase == "in_house":
			cost = max(_money(posted), cost)
		if reservation in warnings:
			unavailable = 1

	cost = round_money(cost, res.property)
	net = balance if phase in ("departed", "ended") else round_money(_money(cost) - _money(received), res.property)
	return {
		"phase": phase, "total_cost_of_stay": cost, "deposits_received": advance,
		"payments_received": payments, "received": received, "security_deposit_held": round_money(held, res.property),
		"unposted_nights": unposted, "posted_charges": posted, "posted_balance": balance, "estimated_balance_due": max(0, net),
		"credit": max(0, -net), "projection_unavailable": unavailable,
	}


@frappe.whitelist(methods=["GET"])
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def get_stay_position(reservation: str) -> dict:
	frappe.get_doc("Reservation", reservation).check_permission("read")
	return stay_position(reservation)
