# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""What stands between a stay and its check-out.

`settlement_position` is the one place that decides what the guest owes,
what the guest is owed, and what moves to the city ledger. check_out's
guard (kamra.api._assert_settled) refuses on it; `checkout_context` shows
the desk the same numbers before anything is pressed, with a plan to clear
them through the existing writers only (add_folio_payment,
refund_security_deposit, refund_folio_payment, close_folio, the POS and
laundry endpoints, add_folio_charge for a late check-out fee).

checkout_context writes nothing. check_out posts any night not yet on the
folio before judging the balance, so the context does the same inside a
savepoint it always rolls back (as kamra.credit.checkout_credit_preview
does), and drops the after-commit work (realtime pushes, queued jobs) and
browser messages those rolled-back writes left, so opening the check-out
sheet is safe to repeat and leaves no trace.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import cache

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, nowdate

OPEN_POS_STATUSES = ("Placed", "Confirmed", "Preparing")
OPEN_LAUNDRY_STATUSES = ("Requested", "Collected", "In Process", "Ready")


def _places(property: str | None) -> int:
	from kamra.ledger import _currency_places
	return _currency_places(property)


def _eps(places: int) -> float:
	return 0.5 * (10 ** -places)


def _r(value, places: int) -> float:
	from kamra.ledger import _round_currency
	return _round_currency(value, places)


def _fmt_money(value: float, places: int) -> str:
	return f"{flt(value):,.{places}f}"


def settlement_position(reservation: str, *, lock_refunds=False) -> dict:
	"""Every folio of the stay, sorted into the guest's side and the
	company's. The group's master bill is left out, even where it is
	anchored to this stay: as OPERA's posting master it stays open until
	the group settles it (settle_group_bill), and a member's check-out
	settles only that member's own folios. Only the stay's Company folio
	goes to the city ledger; anything else with money on it is the guest's
	to settle. Closed folios count too: a bill closed with money on it is
	still owed.

	owed            what the guest still has to pay
	refund_due      what the guest is owed back
	to_city_ledger  [(folio, company, balance)] check-out will move
	"""
	from kamra import refunds as refunds_mod
	from kamra.folio import project_settlement_balances, settlement_balance
	from kamra.ledger import _money, company_payer_of, home_currency
	from kamra.settings import get_setting

	checkout_credit = refunds_mod.checkout_credit
	native_ready = refunds_mod.native_ready
	native_ready_deposit = getattr(refunds_mod, "native_ready_deposit", None)
	checkout_deposit_credit = getattr(refunds_mod, "checkout_deposit_credit", None)

	res_prop = frappe.db.get_value("Reservation", reservation, "property")
	folio_rows = frappe.get_all(
		"Folio", filters={"reservation": reservation},
		fields=["name", "balance", "folio_type", "group_booking",
		        "reservation", "property", "status", "invoice_number",
		        "grand_total", "payments_total"],
		order_by="creation asc",
	)
	if not res_prop and folio_rows:
		res_prop = folio_rows[0].get("property")
	project_settlement_balances(folio_rows, res_prop)
	res_places = _places(res_prop)
	res_eps = _eps(res_places)
	owed = Decimal(0)
	folio_refund = Decimal(0)
	folio_pending = Decimal(0)
	defer_setting = bool(get_setting(res_prop, "checkout_with_pending_refund"))
	defer_refunds = defer_setting and native_ready()
	refund_currency = home_currency(res_prop) if defer_refunds else None
	dep_native = bool(callable(native_ready_deposit) and native_ready_deposit())
	defer_deposit = bool(defer_setting and dep_native and callable(checkout_deposit_credit))
	to_city_ledger: list[tuple[str, str, float]] = []
	folios = []
	guest_docs = []
	for f in folio_rows:
		if f.folio_type == "Group" and f.group_booking:
			# the group's bill stays open past the departure of the room it is
			# anchored to and is settled with the group, not this stay
			continue
		# The bridge projection is already rounded. Unlinked legacy folios can
		# carry real fractional debt even in a whole-unit property currency.
		refund_doc = f
		balance = float(f.balance or 0)
		lock_folio = bool(lock_refunds and (refund_currency or (defer_deposit and f.folio_type == "Guest")))
		if lock_folio:
			refund_doc = frappe.get_doc("Folio", f.name, for_update=True)
			balance = float(settlement_balance(refund_doc, for_update=True) or 0)
		if defer_deposit and f.folio_type == "Guest":
			guest_docs.append(refund_doc)
		payer = company_payer_of(f) if balance > 0 else None
		if payer:
			to_city_ledger.append((f.name, payer, balance))
		elif balance > 0:
			owed += _money(balance)
		elif balance < 0:
			folio_refund -= _money(balance)
		if refund_currency and (balance < 0 or f.folio_type not in ("Group", "Company")):
			folio_pending += checkout_credit(refund_doc, max(0, _money(-balance)), refund_currency, lock=lock_refunds)

		folios.append({**f, "balance": balance, "city_ledger_company": payer})
	deposit_refund = Decimal(0)
	deposit_pending = Decimal(0)
	if frappe.db.exists("DocType", "Security Deposit"):
		dep_held = _r(
			flt(
				frappe.db.get_value(
					"Security Deposit",
					{"reservation": reservation},
					"balance",
					for_update=bool(lock_refunds and defer_deposit),
				)
			),
			res_places,
		)
		if dep_held > res_eps:
			deposit_refund = _money(dep_held)
			if defer_deposit:
				deposit_pending = checkout_deposit_credit(
					reservation,
					deposit_refund,
					res_prop,
					lock=lock_refunds,
					folios=guest_docs or None,
				)
	refund = folio_refund + deposit_refund
	pending_refund = folio_pending + deposit_pending
	return {
		"owed": float(owed),
		"refund_due": float(refund),
		"unreserved_refund": float(refund - pending_refund),
		"folio_refund_due": float(folio_refund),
		"unreserved_folio_refund": float(folio_refund - folio_pending),
		"deposit_refund_due": float(deposit_refund),
		"unreserved_deposit_refund": float(deposit_refund - deposit_pending),
		"to_city_ledger": to_city_ledger,
		"folios": folios,
	}


def outstanding_amounts(position: dict) -> tuple[float, float]:
	"""Amounts still to collect and refund before departure, after eligible holds."""
	return position["owed"], position.get("unreserved_refund", position["refund_due"])


def _plain(msg) -> str:
	"""A server message without its HTML."""
	return re.sub(r"<[^>]+>", "", str(msg or "")).strip()


class _NoTrace:
	"""Roll back to a savepoint and forget what the rolled-back writes
	queued: after-commit callbacks (realtime, enqueue_after_commit), the
	realtime log and any message a caught refusal left for the browser."""

	def __init__(self, name: str):
		self.name = name

	def __enter__(self):
		db = frappe.db
		self._after = list(db.after_commit._functions)
		self._before = list(db.before_commit._functions)
		self._had_rt = hasattr(frappe.local, "_realtime_log")
		self._rt = list(getattr(frappe.local, "_realtime_log", None) or [])
		self._msgs = len(getattr(frappe.local, "message_log", None) or [])
		db.savepoint(self.name)
		return self

	def __exit__(self, *exc):
		db = frappe.db
		lost = False
		try:
			db.rollback(save_point=self.name)
		except Exception:
			# the savepoint is gone: the database already rolled the whole
			# transaction back (a deadlock with another request). Nothing of
			# ours is left to undo, but what was read since is not the
			# snapshot we meant to show: start clean and say so.
			db.rollback()
			lost = True
		db.after_commit._functions.clear()
		db.after_commit._functions.extend(self._after)
		db.before_commit._functions.clear()
		db.before_commit._functions.extend(self._before)
		if self._had_rt:
			frappe.local._realtime_log = self._rt
		elif hasattr(frappe.local, "_realtime_log"):
			del frappe.local._realtime_log
		log = getattr(frappe.local, "message_log", None)
		if log is not None:
			del log[self._msgs:]
		if lost:
			raise SnapshotLost(self.name)
		return False


class SnapshotLost(Exception):
	"""The database dropped the transaction under a _NoTrace block."""


def _modes(property: str) -> list[str]:
	from kamra.ledger import home_currency
	from kamra.localization import folio_payment_modes
	return folio_payment_modes(property, home_currency(property))


def _outlet_modes(property: str) -> list[str]:
	"""What pos.pay_order accepts here."""
	from kamra.cashier import filter_allowed_modes
	from kamra.ledger import home_currency
	from kamra.localization import outlet_payment_modes, pack_for, postable_modes
	modes = filter_allowed_modes(property, outlet_payment_modes(pack_for(property), property))
	return postable_modes(property, home_currency(property), modes)


def _main_mode(payments, modes: list[str]) -> str | None:
	"""The mode most of the money came in by (what a refund goes back by).
	A security deposit goes back through its own refund, by its own mode."""
	by_mode: dict[str, float] = {}
	for p in payments:
		if flt(p.amount) > 0 and p.mode in modes and \
				p.payment_kind != "Security Deposit":
			by_mode[p.mode] = by_mode.get(p.mode, 0.0) + flt(p.amount)
	return max(by_mode, key=by_mode.get) if by_mode else None


def _fallback_mode(modes: list[str]) -> str | None:
	return "Cash" if "Cash" in modes else (modes[0] if modes else None)


def _till(property: str) -> dict:
	"""The caller's till (kamra.cashier.till_state): open, or not needed at
	this property, or closed with whether this user may open it here."""
	from kamra.cashier import till_state
	return till_state(property)


# who check_out lets through (kamra.api.check_out), admins aside
CHECKOUT_ROLES = ("Front Desk", "Night Auditor", "Kamra Agent")


def _can_check_out() -> bool:
	from kamra.authz import ADMIN
	return frappe.session.user == "Administrator" or bool(
		(set(CHECKOUT_ROLES) | set(ADMIN)) & set(frappe.get_roles()))


def _companions(res) -> list[dict]:
	if not res.get("group_booking"):
		return []
	out = []
	for m in frappe.get_all(
			"Reservation",
			filters={"group_booking": res.group_booking, "status": "Checked In",
			         "name": ("!=", res.name)},
			fields=["name", "guest_name", "room", "check_out_date"],
			order_by="room asc"):
		out.append({
			"name": m.name, "guest_name": m.guest_name,
			"room_number": frappe.db.get_value("Room", m.room, "room_number")
			if m.room else None,
			"check_out_date": str(m.check_out_date)})
	return out


def _has_role(roles) -> bool:
	from kamra.authz import ADMIN
	return frappe.session.user == "Administrator" or bool(
		(set(roles) | set(ADMIN)) & set(frappe.get_roles()))


def _pending_bills(res, modes: list[str]) -> list[dict]:
	"""Bills for this stay that are not on its folio yet: restaurant and
	room-service orders still open, laundry not delivered, and checks still
	open at an outlet another point of sale runs (kamra.outlet_checks). Each
	says what the desk can do about it, through the bill's own endpoints:

	  POS order   post to the room (pos.deliver_order) or pay at the outlet
	              (pos.pay_order)
	  laundry     a bag still at the laundry moves on to Ready
	              (laundry.laundry_status), then is handed back and billed
	              (laundry.return_items + deliver_laundry); a pickup that
	              was only requested has nothing to bill yet

	A billable one stops the check-out (assert_no_open_bills): left open, it
	was billed to the departed stay later and never collected."""
	from kamra.erp_books import erp_pos_url
	from kamra.laundry import LAUNDRY_ROLES
	from kamra.pos import POS_ROLES, _bill_tax
	places = _places(res.property)
	out = []
	if not erp_pos_url() and frappe.db.exists("DocType", "POS Order"):
		can_pos = _has_role(POS_ROLES)
		for o in frappe.get_all(
				"POS Order",
				filters={"reservation": res.name,
				         "status": ("in", OPEN_POS_STATUSES),
				         "posted_to_folio": 0, "paid": 0},
				fields=["name", "outlet", "status", "order_total", "nc"],
				order_by="creation asc"):
			out.append({
				"kind": "pos", "name": o.name,
				"label": (frappe.db.get_value("POS Outlet", o.outlet, "outlet_name")
				          if o.outlet else None) or _("Restaurant"),
				"status": o.status,
				"amount": _r(flt(o.order_total) + _bill_tax(o, places)[1], places),
				"complimentary": bool(o.nc),
				"can_act": can_pos,
				"can_post_to_room": can_pos,
				"can_mark_ready": False,
				"billable": not o.nc,
				"pay_modes": [] if (o.nc or not can_pos)
				else _outlet_modes(res.property),
				"hint": _("Not on the bill yet. Post it to the room, or the guest pays "
				          "for it at the outlet."),
				"act_roles": list(POS_ROLES[:2])})
	if frappe.db.exists("DocType", "Laundry Order"):
		can_laundry = _has_role(LAUNDRY_ROLES)
		for o in frappe.get_all(
				"Laundry Order",
				filters={"reservation": res.name, "order_type": "Guest",
				         "status": ("in", OPEN_LAUNDRY_STATUSES)},
				fields=["name", "status", "total", "complimentary"],
				order_by="creation asc"):
			items = frappe.get_all(
				"Laundry Order Item", filters={"parent": o.name},
				fields=["name", "item_name", "qty", "returned_qty"],
				order_by="idx asc") if o.status != "Requested" else []
			missing = sum(max(int(flt(i.qty)) - int(flt(i.returned_qty)), 0)
			              for i in items)
			if o.status == "Requested":
				hint = _("Pickup requested, nothing collected yet: there is nothing "
				         "to bill.")
			elif o.status == "Ready":
				hint = _("Back from the laundry. Hand it to the guest and post it "
				         "to the room.")
			else:
				hint = _("Still at the laundry ({0}). It can be billed once it is "
				         "back: when the bag is at the desk, mark it ready, then "
				         "post it to the room.").format(_(o.status))
			out.append({
				"kind": "laundry", "name": o.name, "label": _("Laundry"),
				"status": o.status, "amount": _r(o.total, places),
				"complimentary": bool(o.complimentary),
				"can_act": can_laundry,
				# delivery bills the stay; a bag still being washed can't go
				"can_post_to_room": can_laundry and o.status == "Ready",
				"can_mark_ready": can_laundry and o.status in ("Collected", "In Process"),
				"billable": o.status != "Requested" and not o.complimentary
				and flt(o.total) > 0,
				"pieces_missing": missing,
				"items": [{"row": i.name, "item_name": i.item_name,
				           "qty": int(flt(i.qty))} for i in items],
				"pay_modes": [],
				"hint": hint,
				"act_roles": ["Front Desk", "Housekeeping"]})
	from kamra.outlet_checks import open_outlet_checks
	for c in open_outlet_checks(res.property, reservation=res.name, room=res.get("room")) or []:
		# a check open at an outlet another point of sale runs: settled
		# there (charged to the room, paid or voided), never from here
		out.append({
			"kind": "outlet", "name": c["name"],
			"label": c["outlet"] or _("Restaurant"),
			"status": "Billed" if c["billed"] else "Open",
			"amount": c["amount"], "complimentary": False,
			"can_act": True, "can_post_to_room": False, "can_mark_ready": False,
			"billable": True, "pay_modes": [],
			"hint": _("Still open at the outlet. Settle it there before check-out: "
			          "charge it to the room, take payment or void it."),
			"act_roles": []})
	return out


def _open_bills_message(bills: list[dict]) -> str:
	items = ", ".join(f"{_(b['label'])} {b['name']} ({_(b['status'])})"
	                  for b in bills)
	if bills and all(b.get("kind") == "outlet" for b in bills):
		return _("{0} bill(s) for this stay are still open at the outlet: {1}. "
		         "Settle them at the outlet before check-out.").format(
			len(bills), items)
	return _("{0} bill(s) for this stay are not on the guest's bill yet: {1}. "
	         "Post them to the room or settle them before check-out.").format(
		len(bills), items)


def _card_hold_message() -> str:
	return _("Before check-out: capture any damage from the card hold or release the card hold.")


def assert_no_active_card_hold(res) -> None:
	from kamra.authz import assert_property_access
	from kamra.deposit import has_checkout_card_hold

	assert_property_access(res.property)
	if has_checkout_card_hold(res):
		frappe.throw(_card_hold_message())


def assert_no_open_bills(res) -> None:
	"""Refuse a check-out while laundry or a restaurant bill for the stay is
	still open: the one write path, so the desk, the agent and REST all stop."""
	open_bills = [b for b in _pending_bills(res, []) if b["billable"]]
	if open_bills:
		frappe.throw(_open_bills_message(open_bills), title=_("Bills still open"))


def _late_checkout(res, prop, folio_rows) -> dict | None:
	"""Is the guest leaving after the property's check-out time? The dialog
	offers a Late Checkout charge line. The property's rule
	(late_checkout_fee_mode: None / Fixed / Percent of Night, with
	late_checkout_fee_value) gives `suggested_fee`; with None the desk
	enters the fee. `night_rate` (the stay's last room night) lets the
	screen ask for a confirmation when a fee is more than one night."""
	if res.status != "Checked In" or res.get("is_day_use"):
		return None
	cutoff = prop.get("checkout_time")
	if not cutoff:
		return None
	from kamra.no_show import property_now
	now = property_now(res.property)
	due_date = getdate(res.check_out_date)
	cutoff_s = str(cutoff)[:5]
	late = now.date() > due_date or (
		now.date() == due_date and now.strftime("%H:%M") > cutoff_s)
	if not late and not res.get("late_checkout"):
		return None
	names = [f["folio"] for f in folio_rows]
	charged = bool(names) and bool(frappe.db.exists(
		"Folio Charge", {"parent": ("in", names), "charge_type": "Late Checkout"}))
	room_rate = frappe.db.sql(
		"""SELECT gst_rate, amount FROM `tabFolio Charge`
		   WHERE parent IN %(folios)s AND charge_type = 'Room'
		   ORDER BY COALESCE(stay_date, posting_date) DESC, idx DESC
		   LIMIT 1""",
		{"folios": tuple(names)}, as_dict=True,
	) if names else []
	night_rate = flt(room_rate[0].amount) if room_rate else 0.0
	if not night_rate:
		from kamra.folio import _nightly_room_rate
		night_rate = flt(_nightly_room_rate(res, add_days(res.check_out_date, -1)))
	places = _places(res.property)
	mode = prop.get("late_checkout_fee_mode") or "None"
	value = flt(prop.get("late_checkout_fee_value"))
	suggested = None
	if mode == "Fixed" and value > 0:
		suggested = _r(value, places)
	elif mode == "Percent of Night" and value > 0 and night_rate:
		suggested = _r(night_rate * value / 100, places)
	guest = next((f["folio"] for f in folio_rows
	              if f["folio_type"] == "Guest" and f["status"] == "Open"), None)
	return {"checkout_time": cutoff_s, "now": now.strftime("%H:%M"),
	        "late": late, "requested": bool(res.get("late_checkout")),
	        "already_charged": charged, "folio": guest,
	        "tax_rate": flt(room_rate[0].gst_rate) if room_rate else 0.0,
	        "fee_mode": mode, "fee_value": value,
	        "night_rate": _r(night_rate, places), "suggested_fee": suggested}


def checkout_context(reservation: str) -> dict:
	"""checkout_context below, tried a second time when another request
	deadlocked it (the database then drops the whole transaction, savepoint
	included); the desk sees the bill, not a server error."""
	for attempt in (1, 2):
		try:
			return _checkout_context(reservation)
		except (SnapshotLost, frappe.QueryDeadlockError):
			frappe.db.rollback()
			if attempt == 2:
				raise
	return {}


def _checkout_context(reservation: str) -> dict:
	"""Everything the guided check-out needs, computed without changing
	anything (see the module docstring): folios with their lines and
	invoices, pending bills, a late check-out, the money plan (collect /
	refund, a held deposit through its own path), the city-ledger moves and
	their credit check, and every refusal check-out would give (`blockers`,
	each tied to the step it belongs to)."""
	from kamra.authz import assert_property_access
	from kamra.ledger import _money, _settlement_places, home_currency
	from kamra.localization import pack_for
	from kamra.sop import group_for_charge

	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	prop = frappe.get_cached_doc("Property", res.property)
	places = _places(res.property)
	pack = pack_for(res.property)
	loc = pack.locale(prop)
	symbol = loc.get("currency_symbol", "")
	currency = home_currency(res.property) or loc.get("currency") or prop.get("currency") or ""
	modes = _modes(res.property)
	in_house = res.status == "Checked In"
	blockers: list[dict] = []
	notices: list[dict] = []
	groups: dict[str, dict] = {}

	# What is already on the folio today (before the remaining-nights
	# preview). Front desk often sees ~4k on Folio View vs ~7k here - the
	# gap is usually an unposted room night that check-out will add.
	posted_charge_names: set[str] = set()
	posted_charges = 0.0
	for f0 in frappe.get_all(
			"Folio", filters={"reservation": res.name},
			fields=["name", "grand_total", "folio_type"]):
		# the group's bill anchored to this stay is the group's: shown for
		# reference below, never counted as this stay's
		if f0.folio_type != "Group":
			posted_charges += flt(f0.grand_total)
		for n in frappe.get_all(
				"Folio Charge", filters={"parent": f0.name}, pluck="name"):
			posted_charge_names.add(n)
	posted_charges = _r(posted_charges, places)
	folio_rows: list[dict] = []
	will_post_lines: list[dict] = []
	early = early_departure_plan(res)
	if res.get("booked_check_out_date") and in_house:
		# already shortened: the step shows what was done
		early = {"applied": True, "booked_check_out": str(res.booked_check_out_date),
		         "new_check_out": str(res.check_out_date),
		         "reason": res.get("early_departure_reason") or ""}
	elif early and early["policy"] != "All Nights":
		blockers.append({
			"code": "early_departure", "step": "early",
			"message": _("Leaving {0} night(s) early: shorten the stay before "
			             "settling the bill.").format(early["unused_nights"])})

	with _NoTrace("kamra_checkout_ctx"):
		nights_error = None
		if in_house:
			from kamra.folio import post_remaining_nights
			frappe.db.savepoint("kamra_checkout_nights")
			try:
				post_remaining_nights(res)
			except frappe.QueryDeadlockError:
				raise  # not the folio's fault: try the whole context again
			except Exception as e:
				frappe.db.rollback(save_point="kamra_checkout_nights")
				nights_error = _plain(e) or _("The remaining nights could not be posted.")
		pos = settlement_position(res.name)
		for row in pos["folios"]:
			places = _settlement_places(places, row["balance"])
		display_places = places
		eps = _eps(places)
		folio_rows = []
		will_post_lines = []
		display = list(pos["folios"])
		if res.get("group_booking"):
			# the group's master bill, shown for reference: it belongs to the
			# group and is settled with the group, not by this stay
			seen = {f["name"] for f in display}
			masters = frappe.get_all(
					"Folio", filters={"property": res.property, "group_booking": res.group_booking,
					                  "folio_type": "Group"},
					fields=["name", "balance", "folio_type", "status",
					        "invoice_number", "grand_total", "payments_total",
					        "reservation", "group_booking"])
			from kamra.folio import project_settlement_balances
			project_settlement_balances(masters, res.property)
			for m in masters:
				if m.name not in seen:
					display.append({**m, "balance": _r(m.balance, places),
					                "city_ledger_company": None, "_group_only": True})
		from kamra.folio import _legacy_security_deposit_refunded, _security_deposit_row_ids
		from kamra.fiscal import fiscal_status, is_final, lookup_fiscal_reader
		reader_lookup = cache(lookup_fiscal_reader)
		for f in display:
			doc = frappe.get_doc("Folio", f["name"])
			sec_idx = _security_deposit_row_ids(doc)
			receipt_credit = sum(_money(p.amount) for idx, p in enumerate(doc.payments) if idx not in sec_idx)
			receipt_credit += _legacy_security_deposit_refunded(doc, sec_idx)
			lines = []
			for c in doc.charges or []:
				grp = group_for_charge(c.charge_type, c.description or "")
				posts_at = c.name not in posted_charge_names
				line = {"name": c.name, "charge_type": c.charge_type,
				        "description": c.description,
				        "posting_date": str(c.posting_date or ""),
				        "amount": flt(c.amount), "gst_amount": flt(c.gst_amount),
				        "is_alcohol": 1 if c.get("is_alcohol") else 0,
				        "group": grp, "folio": doc.name,
				        "folio_type": doc.folio_type or "Guest",
				        "posts_at_checkout": posts_at}
				lines.append(line)
				if posts_at and not f.get("_group_only"):
					will_post_lines.append(line)
				if not f.get("_group_only"):
					g = groups.setdefault(grp, {"group": grp, "amount": 0.0,
					                            "count": 0, "lines": []})
					g["amount"] = _r(g["amount"] + line["amount"] + line["gst_amount"], places)
					g["count"] += 1
					g["lines"].append(line)
			company = f.get("city_ledger_company")
			fiscal = fiscal_status(doc, reader_lookup=reader_lookup) or {}
			can_read = frappe.has_permission("Folio", "read", doc)
			si = None
			invoice_state = None
			reader_invoice = fiscal.get("sales_invoice")
			if can_read and (doc.get("sales_invoice") or reader_invoice):
				from kamra.api import _invoice_has_vat, _resolve_billing_invoice
				si, _source_invoice, invoice_state = _resolve_billing_invoice(doc, prop, currency, reader_invoice)
			matches = bool(si and si.name == reader_invoice)
			final = matches and is_final(fiscal)
			state = fiscal.get("state")
			if fiscal and ((reader_invoice and not matches) or invoice_state == "wrong_customer"):
				state = "unverified"
			folio_rows.append({
				"folio": doc.name, "name": doc.name,
				"folio_type": doc.folio_type or "Guest",
				"status": doc.status or "Open",
				"invoice_number": doc.invoice_number,
				"sales_invoice": si.name if si else None,
				"fiscal_state": state,
				"fiscal_fdn": fiscal.get("fdn") if matches and state == "fiscalised" else None,
				"accounting_invoice_resolved": si is not None,
				"fiscal_is_final": final,
				"fiscal_sandbox": matches and bool(fiscal.get("sandbox")),
				"fiscal_tax_invoice": final and (fiscal.get("state") == "fiscalised" or _invoice_has_vat(si, loc.get("tax_label"))),
				"receipts": [dict(folio=doc.name, payment=p.name, kind=p.get("payment_kind") or "Payment")
				             for p in doc.payments if p.name and p.mode != "Company Credit"] if can_read else [],
				"receipt_details": {
					p.name: {"mode": p.mode, "amount": abs(flt(p.amount))}
					for p in doc.payments if p.name and p.mode != "Company Credit"
				} if can_read else {},
				"balance": f["balance"],
				"grand_total": _r(doc.grand_total, places),
				"paid_total": _r(doc.payments_total, places),
				"refundable": float(max(receipt_credit, 0)),
				"city_ledger_company": company,
				"city_ledger_company_name": (
					frappe.db.get_value("Corporate Account", company, "company_name")
					if company else None),
				"can_city_ledger": bool(company),
				"side": "group" if f.get("_group_only")
				else ("company" if company else "guest"),
				"has_charges": bool(doc.charges),
				"main_mode": _main_mode(doc.payments, modes),
				"charges": lines,
			})
		import inspect

		from kamra.deposit import deposit_state
		if "include_refund_options" in inspect.signature(deposit_state).parameters:
			deposit = deposit_state(res, include_refund_options=False)
		else:
			deposit = deposit_state(res)
		credit = None
		if in_house and not nights_error and pos["to_city_ledger"]:
			from kamra.credit import (_for_ui, can_override,
			                          checkout_credit_checks, credit_policy)
			checks = [_for_ui(c) for c in checkout_credit_checks(res.name)]
			credit = {"policy": credit_policy(res.property), "checks": checks,
			          "ok": all(c["ok"] for c in checks),
			          "blocked": any(c["blocked"] for c in checks),
			          "can_override": not any(c.get("credit_hold") for c in checks) and can_override()}
		late = _late_checkout(res, prop, folio_rows) if not nights_error else None

	pending = _pending_bills(res, modes) if in_house else []
	own = [f for f in folio_rows if f["side"] != "group"]

	if not in_house:
		blockers.append({
			"code": "not_in_house", "step": "review",
			"message": _("This stay is {0}, so there is nothing to check out.")
			.format(_(res.status))})
	if deposit.get("blocks_checkout_card_hold"):
		blockers.append({
			"code": "active_card_hold", "step": "review",
			"message": _card_hold_message(),
		})
	if nights_error:
		closed = [f for f in own if f["status"] == "Closed" and f["side"] == "guest"]
		msg = _("Check-out posts the remaining nights first, and that failed: {0}"
		        ).format(nights_error)
		if closed:
			msg += " " + _("The folio was invoiced before every night was posted. "
			               "Open it and cancel the invoice, then check out.")
		blockers.append({"code": "nights_not_posted", "step": "review",
		                 "folio": closed[0]["folio"] if closed else None,
		                 "message": msg})

	# --- the money plan: guest side only, through the existing writers ------
	from kamra.refunds import checkout_blocks

	collect: list[dict] = []
	refunds: list[dict] = []
	held = _r(deposit.get("held"), places)
	dep_folio = deposit.get("folio")
	dep_native = deposit.get("refund_lane") == "native"
	dep_plan_item = None
	if held > eps and dep_folio:
		dep_row = next((f for f in own if f["folio"] == dep_folio), None)
		dep_plan_item = {
			"kind": "deposit", "folio": dep_folio,
			"folio_type": dep_row["folio_type"] if dep_row else "Guest",
			"amount": held,
			"source": "security_deposit",
			"mode": _deposit_mode(dep_folio, modes)
			or (dep_row["main_mode"] if dep_row else None)
			or _fallback_mode(modes),
		}
		if dep_native:
			dep_plan_item["native"] = True
		refunds.append(dep_plan_item)
	for f in own:
		if f["side"] != "guest":
			continue
		if f["balance"] > eps:
			collect.append({"folio": f["folio"], "folio_type": f["folio_type"],
			                "amount": f["balance"],
			                "invoiced": f["status"] == "Closed"})
		elif f["balance"] < -eps:
			due = _r(-f["balance"], places)
			if f["status"] == "Closed":
				blockers.append({
					"code": "refund_on_invoiced_folio", "step": "settle",
					"folio": f["folio"],
					"message": _("{0}{1} is owed back on folio {2}, which is "
					             "already invoiced ({3}). A refund needs the invoice "
					             "cancelled first: open the folio.").format(
						symbol, _fmt_money(due, display_places), f["folio"], f["invoice_number"] or "")})
				continue
			avail = f["refundable"]
			amount = min(due, avail)
			if amount > 0:
				refunds.append({
					"kind": "folio", "folio": f["folio"],
					"folio_type": f["folio_type"], "amount": amount,
					"source": "overpayment",
					"mode": f["main_mode"] or _fallback_mode(modes)})
			if _money(due) - _money(amount) > _money(eps):
				blockers.append({
					"code": "refund_exceeds_collected", "step": "settle",
					"folio": f["folio"],
					"message": _("Folio {0} shows {1}{2} in the guest's "
					             "favour but only {1}{3} was collected on it, "
					             "so it can't all be refunded. Open the folio and "
					             "correct it (move a charge or a payment).").format(
						f["folio"], symbol, _fmt_money(due, display_places),
						_fmt_money(max(avail, 0.0), display_places))})
	companions = _companions(res)
	if res.get("group_booking"):
		notices.append({
			"code": "group",
			"message": _("Part of a group. This checks out this room only; {0} "
			             "other room(s) of the group are still in house.")
			.format(len(companions))})

	refund = checkout_blocks(refunds, [f["folio"] for f in own if f["side"] == "guest"])
	dep_block = refund.get(f"deposit:{dep_folio}") if (dep_native and dep_folio) else None
	if dep_plan_item is not None and dep_block:
		dep_plan_item["lane"] = "native"
		dep_plan_item["actions"] = dep_block.get("actions", [])
	refund_actions = [a for block in refund.values() for a in block["actions"]]
	needs_pin = bool(prop.get("require_cashier_pin"))
	till = _till(res.property)
	till_open = till["open"]
	money_due = bool(
		collect
		or any(r["kind"] == "deposit" and not r.get("native") for r in refunds)
		or any(
			a["id"] == "refund_local" and (a["enabled"] or a.get("why") == "no_open_till")
			for a in refund_actions
		)
	)
	if money_due and not till_open:
		blockers.append({
			"code": "till_closed", "step": "settle",
			"message": _("Your till is closed. Open it here to take or give back "
			             "money.") if till["can_open"] else
			_("Taking or giving back money needs an open till, and your role can't "
			  "open one. Ask {0} to settle the bill.").format(
				", ".join(_(r) for r in till["who_can_open"]))})
	can_check_out = _can_check_out()
	if in_house and not can_check_out:
		blockers.append({
			"code": "role_cannot_check_out", "step": "confirm",
			"message": _("Your role can settle the bill but not check the guest out. "
			             "Ask Front Desk or a Hotel Admin to press Check out.")})
	if credit and credit["blocked"]:
		blockers.append({
			"code": "credit_blocked", "step": "company",
			"message": _("Company credit is blocked: {0}").format(
				"; ".join(r for c in credit["checks"] if c["blocked"]
				          for r in c["reasons"])),
			"can_override": credit["can_override"]})
	open_bills = [b for b in pending if b["billable"]]
	if open_bills:
		blockers.append({
			"code": "pending_bills", "step": "review",
			"message": _open_bills_message(open_bills)})
	from kamra.traces import can_override_blocking_alert, check_point_alerts
	co_alerts = check_point_alerts("Check-Out", res.property, reservation=res.name, guest=res.guest)
	blocking_co = [a for a in co_alerts if a.get("severity") == "Blocking" and not a.get("synthetic")]
	if blocking_co:
		blockers.append({
			"code": "blocking_alert", "step": "review",
			"message": _("Resolve blocking check-out alert: {0}").format(
				"; ".join(a["message"] for a in blocking_co)),
			"can_override": can_override_blocking_alert()})

	owed, refund_to_settle = outstanding_amounts(pos)
	settled = not (owed or refund_to_settle)
	hard = [b for b in blockers if b["code"] != "credit_blocked"]
	credit_stuck = bool(credit and credit["blocked"] and not credit["can_override"])
	city_total = _r(sum(b for _f, _c, b in pos["to_city_ledger"]), places)
	company_name = frappe.db.get_value(
		"Corporate Account", res.company, "company_name") if res.get("company") else None
	from kamra.folio import billing_rule_rows
	billing_rules = billing_rule_rows(res.company) if res.get("company") else []
	room = frappe.db.get_value(
		"Room", res.room, ["name", "room_number", "housekeeping_status"],
		as_dict=True) if res.room else None
	for b in blockers:
		b.setdefault("amount", 0)
	if owed:
		blockers.append({"code": "owed", "step": "settle", "amount": owed,
		                 "message": _("Collect {0} before departure.")
		                 .format(f"{symbol}{_fmt_money(owed, display_places)}")})
	unreserved_dep = pos.get("unreserved_deposit_refund", 0.0)
	unreserved_folio = pos.get("unreserved_folio_refund", max(0.0, refund_to_settle - unreserved_dep))
	if unreserved_dep > eps and dep_native:
		dep_places = _settlement_places(display_places, unreserved_dep)
		blockers.append({
			"code": "deposit_refund",
			"step": "settle",
			"amount": unreserved_dep,
			"folio": dep_folio,
			"message": _("Request the deposit refund ({0}) before departure.")
			.format(f"{symbol}{_fmt_money(unreserved_dep, dep_places)}"),
		})
	folio_refund_to_settle = unreserved_folio if dep_native else refund_to_settle
	if folio_refund_to_settle > eps:
		refund_places = _settlement_places(display_places, folio_refund_to_settle)
		blockers.append({"code": "refund", "step": "settle", "amount": folio_refund_to_settle,
		                 "message": _("Refund {0} before departure.")
		                 .format(f"{symbol}{_fmt_money(folio_refund_to_settle, refund_places)}")})

	checkout_charges = _r(sum(f["grand_total"] for f in own), places)
	will_post = _r(sum(
		flt(l["amount"]) + flt(l["gst_amount"]) for l in will_post_lines), places)
	pending_not_on_folio = _r(sum(
		flt(b["amount"]) for b in pending if b.get("billable")), places)
	# Plain split for the desk: Folio View shows on_folio_now; this sheet
	# shows at_checkout (after remaining nights). Pending restaurant /
	# laundry is separate until posted or settled at the outlet.
	bill_split = {
		"on_folio_now": posted_charges,
		"at_checkout": checkout_charges,
		"will_post": will_post,
		"will_post_lines": [
			{"charge_type": l["charge_type"], "description": l["description"],
			 "posting_date": l["posting_date"], "amount": l["amount"],
			 "gst_amount": l["gst_amount"], "folio": l["folio"],
			 "folio_type": l["folio_type"], "group": l["group"]}
			for l in will_post_lines
		],
		"pending_not_on_folio": pending_not_on_folio,
		"guest_pays": owed,
		"company_pays": city_total,
		"company": res.company,
		"company_name": company_name,
		"rules": billing_rules,
		"explained": will_post > eps or pending_not_on_folio > eps
		             or bool(res.company) or city_total > eps,
	}

	# The projection above may contain unposted nights. Offer a clearing
	# action only for a version and balance that actually exist in the DB.
	from kamra.settlement_difference import preview
	projected = {line["folio"] for line in will_post_lines}
	guest_folios = [f for f in own if f["side"] == "guest"]
	candidates = [f for f in guest_folios if f["balance"]] or guest_folios
	settlements = [preview(frappe.get_doc("Folio", f["folio"])) for f in candidates
		if not nights_error and f["folio"] not in projected]

	return {
		"settlements": settlements,
		"settlement": next((v for v in settlements if v["clearable"]), settlements[0] if settlements else None),
		"reservation": {
			"name": res.name, "status": res.status, "guest": res.guest,
			"guest_name": res.guest_name, "company": res.company,
			"company_name": company_name,
			"group_booking": res.get("group_booking"),
			"room": res.room, "room_number": room.room_number if room else None,
			"room_type": res.room_type,
			"room_type_name": frappe.db.get_value(
				"Room Type", res.room_type, "room_type_name"),
			"check_in_date": str(res.check_in_date),
			"check_out_date": str(res.check_out_date),
			"adults": res.adults, "children": res.children,
			"vip": frappe.db.get_value("Guest", res.guest, "vip") if res.guest else 0,
		},
		"room": room,
		"currency": currency,
		"currency_symbol": symbol,
		"currency_decimals": display_places,
		"payment_modes": modes,
		"property": res.property,
		"pin_required": needs_pin,
		"till_open": till_open,
		"till": till,
		"folios": folio_rows,
		"groups": groups,
		"bill_split": bill_split,
		"totals": {
			"charges": checkout_charges,
			"paid": _r(sum(f["paid_total"] for f in own), places),
			"balance": _r(sum(f["balance"] for f in own), places),
			"owed": owed, "refund_due": pos["refund_due"],
			"city_ledger_eligible": city_total,
			"to_city_ledger": city_total,
		},
		"billing": {"company": res.company, "company_name": company_name,
		            "credit_allowed": bool(pos["to_city_ledger"]),
		            "rules": billing_rules},
		"city_ledger": [{"folio": f, "company": c, "amount": b,
		                 "company_name": frappe.db.get_value(
			                 "Corporate Account", c, "company_name") or c}
		                for f, c, b in pos["to_city_ledger"]],
		"credit": credit,
		"deposit": {
			"name": deposit.get("name"), "status": deposit.get("status"),
			"held": held, "folio": dep_folio,
			"refund_lane": deposit.get("refund_lane", "legacy"),
			"collected_amount": flt(deposit.get("collected")),
			"withheld_amount": flt(deposit.get("withheld")),
			"refunded_amount": flt(deposit.get("refunded")),
			"balance": held,
		} if deposit.get("name") else None,
		"collect": collect,
		"refunds": refunds,
		"refund": refund,
		"refund_actions": refund_actions,
		"pending_bills": pending,
		"late_checkout": late,
		"early_departure": early,
		"companions": companions,
		"blockers": blockers,
		"notices": notices,
		"alerts": co_alerts,
		"settled": settled,
		"can_checkout_with_pending_refund": bool(in_house and settled and can_check_out and pos["refund_due"] > 0 and not refund_to_settle),
		"actions": {
			"can_checkout": in_house and settled and not hard and not credit_stuck,
			"can_check_out_role": can_check_out,
			"can_collect": bool(collect),
			"can_refund": bool(refunds),
			"can_city_ledger": bool(pos["to_city_ledger"]),
			"can_refund_deposit": (
				bool(dep_block and any(a["id"] == "request_deposit_refund" and a["enabled"] for a in dep_block.get("actions", ())))
				if dep_native
				else (held > eps and bool(dep_folio))
			),
			"can_withhold_deposit": held > eps and in_house,
		},
	}


def _deposit_mode(folio: str, modes: list[str]) -> str | None:
	from kamra.deposit import _last_mode
	mode = _last_mode(folio)
	return mode if mode in modes else None


# --- leaving early -------------------------------------------------------------

EARLY_FEES = ("None", "One Night", "All Nights")


def early_departure_plan(res) -> dict | None:
	"""A guest in house checking out before the booked date: the nights they
	won't use and what the property's early-departure charge
	(settings: early_departure_fee) makes of them. None when the stay is
	not leaving early. Reads only.

	The stay is shortened to the business date (never below one night), so
	check-out posts only the nights stayed; the charge, if any, is the
	room rate of the first unused night or of all of them, one line per
	tax rate: each night is taxed as its room charge would have been (an
	Indian slab follows the night's tariff)."""
	if res.status != "Checked In" or res.get("is_day_use"):
		return None
	from frappe.utils import add_days, date_diff

	from kamra.business_date import get_business_date
	from kamra.folio import _nightly_gst, _nightly_room_rate
	from kamra.settings import get_setting

	booked_out = getdate(res.check_out_date)
	# the calendar too: leaving in the morning before the night audit has
	# rolled the business date, last night was slept, not unused
	new_out = max(getdate(get_business_date(res.property)), getdate(nowdate()),
	              getdate(add_days(res.check_in_date, 1)))
	if new_out >= booked_out:
		return None
	places = _places(res.property)
	unused = [getdate(add_days(new_out, i))
	          for i in range(date_diff(booked_out, new_out))]
	rates = [_r(_nightly_room_rate(res, d), places) for d in unused]
	taxes = [flt(_nightly_gst(res, d)) for d in unused]
	by_tax = {}
	for rate, tax in zip(rates, taxes):
		line = by_tax.setdefault(tax, {"nights": 0, "amount": 0.0, "tax_rate": tax})
		line["nights"] += 1
		line["amount"] = _r(line["amount"] + rate, places)
	policy = get_setting(res.property, "early_departure_fee")
	if policy not in EARLY_FEES:
		policy = "All Nights"
	from decimal import Decimal

	from kamra import stay_window
	from kamra.credit import can_override
	from kamra.ledger import _money
	raw_billed = stay_window.plan(res, str(res.check_in_date), str(new_out))
	billed_nights = stay_window.redact_plan_for_caller(raw_billed)
	redacted = bool((billed_nights or {}).get("redacted"))
	credit = _money(
		(raw_billed or {}).get("net_credit_total")
		if (raw_billed or {}).get("net_credit_total") is not None
		else ((raw_billed or {}).get("credit_total") or 0)
	)
	fees_map = {"None": 0.0, "One Night": rates[0], "All Nights": _r(sum(rates), places)}
	lines_map = {
		"None": [],
		"One Night": [{"nights": 1, "amount": rates[0], "tax_rate": taxes[0]}],
		"All Nights": list(by_tax.values()),
	}
	net_by_fee = {}
	for fee_key in EARLY_FEES:
		fee_net = _money(fees_map[fee_key])
		fee_gross = sum(
			(_money(l["amount"]) * (Decimal(1) + _money(l["tax_rate"]) / Decimal(100)) for l in lines_map[fee_key]),
			Decimal(0),
		)
		net_by_fee[fee_key] = {
			"credit": None if redacted else _r(float(credit), places),
			"fee": _r(float(fee_net), places),
			"fee_gross": _r(float(fee_gross), places),
			"net_change": None if redacted else _r(float(fee_gross - credit), places),
		}
	return {
		"booked_check_out": str(booked_out),
		"new_check_out": str(new_out),
		"unused_nights": len(unused),
		"policy": policy,
		"fees": fees_map,
		"lines": lines_map,
		"billed_nights": billed_nights,
		"net_by_fee": net_by_fee,
		"can_override": can_override(),
	}


def apply_early_departure(reservation: str, reason: str,
                          fee: str | None = None, *, pin: str | None = None,
                          confirm_reversal: str | None = None) -> dict:
	"""Shorten a stay that is leaving early and post its early-departure
	charge. The stay goes through the amend path (api._amend_dates), so
	availability, the channel manager, unused advance-billed night reversals
	and the price all follow; the booked date and the reason stay on the
	reservation for the Early departures report. `fee` other than the
	property's policy is Finance's or a Hotel Admin's call
	(kamra.credit.can_override), never an agent's."""
	from kamra import stay_window

	# locked: two clicks at once must not shorten and charge twice; the
	# second waits, then finds the stay already shortened and stops
	stay_window.lock_stay_folios(reservation)
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	plan = early_departure_plan(res)
	if not plan:
		frappe.throw(_("This stay is not leaving before its booked date."))
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Give a reason for the early departure."))
	fee = fee or plan["policy"]
	if fee not in EARLY_FEES:
		frappe.throw(_("The early departure charge must be one of: {0}.").format(
			", ".join(EARLY_FEES)))
	if fee != plan["policy"] and not plan["can_override"]:
		frappe.throw(_("Only Finance or a Hotel Admin can change the early departure "
		               "charge from the property's policy ({0}).").format(_(plan["policy"])),
		             frappe.PermissionError)
	amount = plan["fees"][fee]
	sw_plan = plan.get("billed_nights")
	reversal_token = confirm_reversal if confirm_reversal is not None else (sw_plan["token"] if sw_plan else None)
	from kamra.api import _amend_dates
	note = (f"early departure, {plan['unused_nights']} night(s) unused, "
	        f"charge {fee}" + (f" (policy {plan['policy']})" if fee != plan["policy"] else "")
	        + f": {reason}")
	# the guest has agreed to leave: the desk confirmed the shorter stay.
	# Role-gated by the caller; Finance has no Reservation DocPerm.
	res.flags.ignore_permissions = True
	amend_out = _amend_dates(
		res, str(res.check_in_date), plan["new_check_out"],
		confirm_price=1, note=note[:500],
		confirm_reversal=reversal_token, pin=pin,
		reversal_reason=f"Early departure: {reason}",
	)
	frappe.db.set_value("Reservation", res.name, {
		"booked_check_out_date": res.get("booked_check_out_date") or plan["booked_check_out"],
		"early_departure_reason": reason[:500]}, update_modified=False)
	if amount > _eps(_places(res.property)):
		from kamra.business_date import get_business_date
		from kamra.folio import _recalculate, target_folio
		from kamra.ledger import code_for_charge_type, save_folio
		# the charge stands in for room nights: it bills where the room does
		# (a company that pays the room pays it), as check-out would have
		# billed those nights
		folio = frappe.get_doc("Folio", target_folio(res, "Room"), for_update=True)
		# its own charge type, not Room: a Room line is a posted night
		# (deduped by date, counted in room nights and ADR); the rate rides
		# on the line, so each slab bills exactly
		for line in plan["lines"][fee]:
			folio.append("charges", {
				"posting_date": get_business_date(res.property),
				"charge_type": "Early Departure",
				"transaction_code": code_for_charge_type("Early Departure"),
				"reservation": res.name,
				"description": _("Early departure: {0} of {1} unused night(s) at {2}% tax").format(
					line["nights"], plan["unused_nights"], f"{line['tax_rate']:g}"),
				"qty": 1, "rate": line["amount"], "amount": line["amount"],
				"gst_rate": line["tax_rate"], "auto_posted": 1,
			})
		_recalculate(folio)
		save_folio(folio)
	out = {"ok": True, "reservation": res.name,
	       "check_out_date": plan["new_check_out"],
	       "booked_check_out": plan["booked_check_out"],
	       "unused_nights": plan["unused_nights"],
	       "fee": fee, "amount": amount}
	if amend_out.get("reversed_nights"):
		out["reversed_nights"] = amend_out["reversed_nights"]
		out["reversed_credit"] = amend_out["reversed_credit"]
	return out
