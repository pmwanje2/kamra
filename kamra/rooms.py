"""Rooms - one place to see and manage every room.

The Rooms screen (/kamra/room-board) reads from here: a board of every
room with what is happening in it today, one room's full story (status,
current stay, the next weeks, who stayed, who cleaned, tickets, moves)
and per-room numbers (most used, least sold, revenue, out-of-order days,
cleaning time).

Everything here only reads. Changing a room goes through the writers that
already exist: set_housekeeping_status, create_room_block /
release_room_block, check_in / check_out and move_reservation.
"""

import json
from functools import cache, lru_cache

import frappe
from frappe import _
from frappe.utils import add_days, cint, date_diff, get_datetime, getdate, nowdate

from kamra import revenue_basis, room_supply
from kamra.api import HK_SUPERVISOR, _is_room_supervisor, _stay_balances
from kamra.authz import ADMIN, assert_property_access, require_roles
from kamra.floors import floors_for

# who may look at rooms: the desk, housekeeping supervisors, night audit,
# revenue, and the agent. Admins always pass.
BOARD_ROLES = ("Front Desk", HK_SUPERVISOR, "Night Auditor", "Revenue Manager", "Finance", "Kamra Agent")
# who may take a room out of service (the Room Blocks endpoints' gate)
_BLOCK_ROLES = {"Front Desk", "Kamra Agent", *ADMIN}
# who sees money on the room screens
_MONEY_ROLES = {"Front Desk", "Revenue Manager", "Finance", "Night Auditor", "Kamra Agent", *ADMIN}
_DESK_ROLES = {"Front Desk", "Kamra Agent", *ADMIN}

INSIGHT_WINDOWS = (7, 30, 90, 180, 365)
INSIGHTS_CACHE_SECONDS = 600
# a clean that took longer than this was left open, not worked on
_MAX_CLEAN_MINUTES = 8 * 60


def _roles() -> set:
	return set(frappe.get_roles())


def _can(roles: set) -> bool:
	mine = _roles()
	admin = frappe.session.user == "Administrator"
	return bool(admin or (mine & roles))


def _surname(name: str | None) -> str | None:
	parts = (name or "").strip().split()
	return parts[-1] if parts else None


def _user_names(users) -> dict:
	users = sorted({u for u in users if u})
	if not users:
		return {}
	return {
		u.name: u.full_name or u.name
		for u in frappe.get_all("User", filters={"name": ("in", users)}, fields=["name", "full_name"])
	}


def _room_or_404(room: str) -> dict:
	r = frappe.db.get_value(
		"Room",
		room,
		[
			"name",
			"property",
			"room_number",
			"room_type",
			"floor",
			"housekeeping_status",
			"occupancy_status",
			"os_oo_reason",
			"os_oo_until",
			"os_oo_set_by",
			"notes",
		],
		as_dict=True,
	)
	if not r:
		frappe.throw(_("Room {0} not found.").format(room), frappe.DoesNotExistError)
	assert_property_access(r.property)
	return r


# --- the board -----------------------------------------------------------------


def add_room_numbers(rows: list, property: str) -> list:
	"""Add display labels while keeping room links usable for writes."""
	rooms = {row.get("room") for row in rows if row.get("room")}
	numbers = (
		{
			r.name: r.room_number
			for r in frappe.get_all(
				"Room",
				filters={"property": property, "name": ("in", list(rooms))},
				fields=["name", "room_number"],
			)
		}
		if rooms
		else {}
	)
	for row in rows:
		room = row.get("room")
		row["room_number"] = (numbers.get(room) or room.removeprefix(f"{property}-")) if room else None
	return rows


@frappe.whitelist()
@require_roles(*BOARD_ROLES)
def rooms_board(property: str):
	"""Every room of the property as a tile: housekeeping status, who is in
	it, who arrives or leaves today, whether it is out of service, and its
	open housekeeping task. One call, a fixed number of queries."""
	assert_property_access(property)
	today = getdate(nowdate())
	rooms = frappe.get_all(
		"Room",
		filters={"property": property},
		fields=[
			"name",
			"room_number",
			"room_type",
			"floor",
			"housekeeping_status",
			"occupancy_status",
			"os_oo_reason",
			"os_oo_until",
		],
		order_by="room_number asc",
	)
	rt_names = {
		rt.name: rt.room_type_name
		for rt in frappe.get_all(
			"Room Type", filters={"property": property}, fields=["name", "room_type_name"]
		)
	}
	in_house = {}
	for stay in frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Checked In", "room": ("is", "set")},
		fields=[
			"name",
			"room",
			"guest_name",
			"check_in_date",
			"check_out_date",
			"is_day_use",
			"is_share_primary",
		],
	):
		current = in_house.get(stay.room)
		rank = (getdate(stay.check_out_date), cint(stay.is_share_primary), stay.name)
		if not current or rank > (
			getdate(current.check_out_date),
			cint(current.is_share_primary),
			current.name,
		):
			in_house[stay.room] = stay
	arrivals = {}
	for r in frappe.get_all(
		"Reservation",
		filters={"property": property, "status": "Confirmed", "room": ("is", "set"), "check_in_date": today},
		fields=["name", "room", "guest_name", "eta"],
		order_by="creation asc",
	):
		arrivals.setdefault(r.room, r)
	blocks = {}
	for b in frappe.get_all(
		"Room Block",
		filters={
			"property": property,
			"block_status": "Active",
			"from_date": ("<=", today),
			"to_date": (">", today),
		},
		fields=["name", "room", "reason", "from_date", "to_date", "note"],
		order_by="from_date asc",
	):
		blocks.setdefault(b.room, b)
	tasks = {}
	for t in frappe.get_all(
		"Housekeeping Task",
		filters={"property": property, "status": ("in", ["Pending", "In Progress"])},
		fields=["name", "room", "task_type", "status", "priority", "assigned_to_user", "due_by"],
		order_by="creation asc",
	):
		tasks.setdefault(t.room, t)
	names = _user_names(t.assigned_to_user for t in tasks.values())
	for r in rooms:
		r["room_type_name"] = rt_names.get(r.room_type, r.room_type)
		stay = in_house.get(r.name)
		r["stay"] = (
			{
				"reservation": stay.name,
				"guest_name": stay.guest_name,
				"surname": _surname(stay.guest_name),
				"check_in_date": str(stay.check_in_date),
				"check_out_date": str(stay.check_out_date),
				"departing_today": getdate(stay.check_out_date) <= today,
				"day_use": bool(stay.is_day_use),
			}
			if stay
			else None
		)
		arr = arrivals.get(r.name)
		r["arrival"] = (
			{
				"reservation": arr.name,
				"guest_name": arr.guest_name,
				"surname": _surname(arr.guest_name),
				"eta": str(arr.eta)[:5] if arr.eta else None,
			}
			if arr
			else None
		)
		blk = blocks.get(r.name)
		r["block"] = (
			{
				"name": blk.name,
				"reason": blk.reason,
				"from_date": str(blk.from_date),
				"to_date": str(blk.to_date),
				"note": blk.note,
			}
			if blk
			else None
		)
		t = tasks.get(r.name)
		r["task"] = (
			{
				"name": t.name,
				"type": t.task_type,
				"status": t.status,
				"priority": t.priority,
				"assignee": names.get(t.assigned_to_user) or t.assigned_to_user,
			}
			if t
			else None
		)
	return {
		"date": str(today),
		"rooms": rooms,
		"room_types": [
			{"name": k, "room_type_name": v} for k, v in sorted(rt_names.items(), key=lambda kv: kv[1] or "")
		],
		# the Floor master's order (name, sort_order); rooms[].floor is unchanged
		"floors": floors_for(property),
		"can": _permissions(),
	}


def _permissions() -> dict:
	return {
		"supervise": _is_room_supervisor(),
		"block": _can(_BLOCK_ROLES),
		"desk": _can(_DESK_ROLES),
		"money": _can(_MONEY_ROLES),
	}


# --- one room ------------------------------------------------------------------


@frappe.whitelist()
@require_roles(*BOARD_ROLES)
def room_detail(room: str):
	"""Everything about one room right now: what it is, its status, who is
	in it (with the balance), who arrives next, whether it is held out of
	service, and its open housekeeping work."""
	r = _room_or_404(room)
	today = getdate(nowdate())
	rt = (
		frappe.db.get_value(
			"Room Type",
			r.room_type,
			[
				"name",
				"room_type_name",
				"room_category",
				"description",
				"bed_type",
				"room_view",
				"amenities",
				"air_conditioning",
				"bathroom",
				"smoking_allowed",
				"kitchen",
				"adults_capacity",
				"children_capacity",
				"max_extra_beds",
				"image",
			],
			as_dict=True,
		)
		or {}
	)
	photos = []
	if rt.get("image"):
		photos.append(rt.get("image"))
	if rt:
		photos += [
			m.url
			for m in frappe.get_all(
				"Room Type Media",
				filters={"parent": rt.name, "parenttype": "Room Type"},
				fields=["url", "media_type"],
				order_by="idx asc",
			)
			if m.url and (m.media_type or "Image") == "Image"
		]
	stay = frappe.get_all(
		"Reservation",
		filters={"room": room, "status": "Checked In"},
		fields=[
			"name",
			"guest",
			"guest_name",
			"check_in_date",
			"check_out_date",
			"nights",
			"adults",
			"children",
			"is_day_use",
			"company",
		],
		order_by="check_in_date desc",
		limit=1,
	)
	stay = stay[0] if stay else None
	nxt = frappe.get_all(
		"Reservation",
		filters={"room": room, "status": "Confirmed", "check_in_date": (">=", today)},
		fields=[
			"name",
			"guest",
			"guest_name",
			"check_in_date",
			"check_out_date",
			"nights",
			"adults",
			"children",
			"eta",
		],
		order_by="check_in_date asc",
		limit=1,
	)
	nxt = nxt[0] if nxt else None
	can = _permissions()
	if stay:
		stay["check_in_date"] = str(stay.check_in_date)
		stay["check_out_date"] = str(stay.check_out_date)
		stay["departing_today"] = getdate(stay.check_out_date) <= today
		if can["money"]:
			m = _stay_balances([stay.name]).get(stay.name) or {}
			stay["total"] = m.get("total", 0.0)
			stay["paid"] = m.get("paid", 0.0)
			stay["balance_due"] = m.get("due", 0.0)
	if nxt:
		nxt["arriving_today"] = getdate(nxt.check_in_date) == today
		nxt["check_in_date"] = str(nxt.check_in_date)
		nxt["check_out_date"] = str(nxt.check_out_date)
		nxt["eta"] = str(nxt.eta)[:5] if nxt.eta else None
	blocks = frappe.get_all(
		"Room Block",
		filters={"room": room, "block_status": "Active", "to_date": (">", today)},
		fields=["name", "reason", "from_date", "to_date", "note"],
		order_by="from_date asc",
	)
	for b in blocks:
		b["current"] = getdate(b.from_date) <= today
		b["from_date"], b["to_date"] = str(b.from_date), str(b.to_date)
	tasks = frappe.get_all(
		"Housekeeping Task",
		filters={"room": room, "status": ("in", ["Pending", "In Progress"])},
		fields=["name", "task_type", "status", "priority", "assigned_to_user", "due_by", "notes"],
		order_by="creation asc",
	)
	names = _user_names(t.assigned_to_user for t in tasks)
	for t in tasks:
		t["assignee"] = names.get(t.assigned_to_user) or t.assigned_to_user
		t["due_by"] = str(t.due_by) if t.due_by else None
	return {
		"date": str(today),
		"room": {**r, "room_type_name": rt.get("room_type_name") or r.room_type},
		"room_type": {k: v for k, v in rt.items() if k != "image"},
		"photos": photos,
		"stay": stay,
		"next_arrival": nxt,
		"blocks": blocks,
		"tasks": tasks,
		"can": can,
	}


@frappe.whitelist()
@require_roles(*BOARD_ROLES)
def room_availability(room: str, start_date: str | None = None, days: int = 14):
	"""This room, night by night: booked (by whom), held out of service, or
	free. Same overlap rules as the tape chart and the block guard (the
	check-out night is free; a day-use stay holds its own date)."""
	r = _room_or_404(room)
	start = getdate(start_date or nowdate())
	days = max(1, min(cint(days) or 14, 31))
	end = add_days(start, days)
	res = frappe.db.sql(
		"""
		SELECT name, guest_name, status, check_in_date, check_out_date
		FROM `tabReservation`
		WHERE room = %(room)s AND status IN ('Confirmed', 'Checked In')
		  AND check_in_date < %(end)s
		  AND GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(start)s
		ORDER BY check_in_date
		""",
		{"room": room, "start": start, "end": end},
		as_dict=True,
	)
	blocks = frappe.get_all(
		"Room Block",
		filters={"room": room, "block_status": "Active", "from_date": ("<", end), "to_date": (">", start)},
		fields=["name", "reason", "from_date", "to_date", "note"],
	)
	cells = []
	for i in range(days):
		d = getdate(add_days(start, i))
		cell = {"date": str(d), "state": "free"}
		for b in res:
			last = max(getdate(b.check_out_date), getdate(add_days(b.check_in_date, 1)))
			if getdate(b.check_in_date) <= d < last:
				cell = {
					"date": str(d),
					"state": "booked",
					"reservation": b.name,
					"guest_name": b.guest_name,
					"status": b.status,
					"arrives": getdate(b.check_in_date) == d,
				}
				break
		else:
			for k in blocks:
				if getdate(k.from_date) <= d < getdate(k.to_date):
					cell = {
						"date": str(d),
						"state": "blocked",
						"block": k.name,
						"reason": k.reason,
						"note": k.note,
					}
					break
		cells.append(cell)
	summary = {s: sum(1 for c in cells if c["state"] == s) for s in ("free", "booked", "blocked")}
	return {
		"room": r.name,
		"room_number": r.room_number,
		"start": str(start),
		"days": days,
		"cells": cells,
		"summary": summary,
	}


# --- history -------------------------------------------------------------------


def _task_timeline(task_names: list) -> dict:
	"""Who started, finished and checked each housekeeping task, and when -
	read from the task's change log (Housekeeping Task tracks changes)."""
	if not task_names:
		return {}
	rows = frappe.db.sql(
		"""
		SELECT docname, owner, creation, data FROM `tabVersion`
		WHERE ref_doctype = 'Housekeeping Task' AND docname IN %(names)s
		ORDER BY creation ASC
		""",
		{"names": tuple(task_names)},
		as_dict=True,
	)
	out: dict = {}
	for v in rows:
		try:
			changed = (json.loads(v.data or "{}") or {}).get("changed") or []
		except (TypeError, ValueError):
			continue
		for row in changed:
			if not row or row[0] != "status" or len(row) < 3:
				continue
			new = row[2]
			t = out.setdefault(v.docname, {})
			key = {"In Progress": "started", "Done": "done", "Verified": "verified"}.get(new)
			if key and key not in t:
				t[key] = {"by": v.owner, "at": v.creation}
	return out


def _minutes(a, b) -> float | None:
	if not a or not b:
		return None
	mins = (get_datetime(b) - get_datetime(a)).total_seconds() / 60
	# under a minute is a tap-through, over the cap a task left open
	return round(mins, 1) if 1 <= mins <= _MAX_CLEAN_MINUTES else None


def _posted_room_revenue(reservations: list, property: str | None = None) -> dict:
	"""Room charges posted to folios, per reservation (pre-tax)."""
	if not reservations:
		return {}
	from kamra import net_basis
	from kamra.ledger import _currency_places, _round_currency

	prop = property or frappe.db.get_value("Reservation", reservations[0], "property")
	b = net_basis.for_property(prop) if prop else None
	net_expr = b.net if b else "fc.amount"
	joins = b.joins if b else ""
	extra_params = b.params if b else {}
	rows = frappe.db.sql(
		"""
		SELECT COALESCE(fc.reservation, f.reservation) AS res,
		       COALESCE(SUM("""
		+ net_expr
		+ """), 0) AS amount
		"""
		+ _room_postings(joins)
		+ """
		  AND COALESCE(fc.reservation, f.reservation) IN %(names)s
		GROUP BY res
		""",
		{"names": tuple(reservations), "types": revenue_basis.ROOM_REVENUE_TYPES, **extra_params},
		as_dict=True,
	)
	if b and b.mode != net_basis.STANDALONE:
		places = _currency_places(prop)
		return {r.res: _round_currency(float(r.amount or 0), places) for r in rows}
	return {r.res: float(r.amount or 0) for r in rows}


def _parse_move(rationale: str) -> tuple[str | None, str | None]:
	"""'<old> → <new> · ...' (move_reservation's log line) -> (old, new)."""
	head = (rationale or "").split(" · ")[0]
	if "→" not in head:
		return None, None
	old, new = (s.strip() for s in head.split("→", 1))
	return (old if old and old != "None" else None), (new or None)


@frappe.whitelist()
@require_roles(*BOARD_ROLES)
def room_history(room: str, limit: int = 15):
	"""Who stayed in this room lately (nights, room revenue), who cleaned
	and checked it and when, its service tickets, and the guests moved in
	or out of it."""
	r = _room_or_404(room)
	limit = max(1, min(cint(limit) or 15, 50))
	money = _can(_MONEY_ROLES)

	stays = frappe.get_all(
		"Reservation",
		filters={"room": room, "status": ("in", ["Checked In", "Checked Out"])},
		fields=[
			"name",
			"guest",
			"guest_name",
			"status",
			"check_in_date",
			"check_out_date",
			"nights",
			"adults",
			"children",
			"amount_before_tax",
			"room_assigned_by",
			"room_assigned_at",
			"checked_in_by",
		],
		order_by="check_in_date desc",
		limit=limit,
	)
	posted = _posted_room_revenue([s.name for s in stays], property=r.property) if money else {}
	for s in stays:
		s["check_in_date"] = str(s.check_in_date)
		s["check_out_date"] = str(s.check_out_date)
		if money:
			got = posted.get(s.name)
			# what the folio shows once nights are posted; the booked
			# room amount until then
			s["revenue"] = got if got is not None else float(s.amount_before_tax or 0)
			s["revenue_source"] = "posted" if got is not None else "booked"
		s.pop("amount_before_tax", None)

	tasks = frappe.get_all(
		"Housekeeping Task",
		filters={"room": room},
		fields=[
			"name",
			"task_type",
			"status",
			"priority",
			"assigned_to_user",
			"creation",
			"modified",
			"modified_by",
			"notes",
		],
		order_by="creation desc",
		limit=limit,
	)
	timeline = _task_timeline([t.name for t in tasks])
	status_log = frappe.get_all(
		"Agent Action Log",
		filters={"action_type": "room_status", "reference_doctype": "Room", "reference_name": room},
		fields=["actor", "creation", "rationale"],
		order_by="creation desc",
		limit=limit,
	)
	tickets = frappe.get_all(
		"Service Ticket",
		filters={"room": room},
		fields=[
			"name",
			"subject",
			"category",
			"priority",
			"status",
			"assigned_to_user",
			"creation",
			"resolved_on",
			"resolution_note",
		],
		order_by="creation desc",
		limit=limit,
	)
	move_rows = frappe.get_all(
		"Agent Action Log",
		filters={"action_type": "room_move", "property": r.property, "rationale": ("like", f"%{room}%")},
		fields=["actor", "creation", "rationale", "reference_name"],
		order_by="creation desc",
		limit=limit * 3,
	)
	moves = []
	for m in move_rows:
		old, new = _parse_move(m.rationale)
		if room not in (old, new) or old == new:
			continue
		moves.append(
			{
				"reservation": m.reference_name,
				"by": m.actor,
				"at": str(m.creation),
				"direction": "in" if new == room else "out",
				"other_room": old if new == room else new,
				"note": " · ".join(m.rationale.split(" · ")[1:]) or None,
			}
		)
		if len(moves) >= limit:
			break
	res_names = {m["reservation"] for m in moves}
	guests = (
		{
			x.name: x.guest_name
			for x in frappe.get_all(
				"Reservation", filters={"name": ("in", list(res_names))}, fields=["name", "guest_name"]
			)
		}
		if res_names
		else {}
	)
	other_rooms = {m["other_room"] for m in moves if m["other_room"]}
	numbers = (
		{
			x.name: x.room_number
			for x in frappe.get_all(
				"Room", filters={"name": ("in", list(other_rooms))}, fields=["name", "room_number"]
			)
		}
		if other_rooms
		else {}
	)
	for m in moves:
		m["guest_name"] = guests.get(m["reservation"])
		m["other_room_number"] = numbers.get(m["other_room"], m["other_room"])

	users = set()
	for s in stays:
		users |= {s.room_assigned_by, s.checked_in_by}
	for t in tasks:
		users.add(t.assigned_to_user)
		for ev in timeline.get(t.name, {}).values():
			users.add(ev["by"])
	users |= {x.actor for x in status_log} | {x.assigned_to_user for x in tickets}
	users |= {m["by"] for m in moves}
	names = _user_names(users)

	def who(u):
		return names.get(u) or u

	for s in stays:
		s["room_assigned_by_name"] = who(s.room_assigned_by)
		s["checked_in_by_name"] = who(s.checked_in_by)
		s["room_assigned_at"] = str(s.room_assigned_at) if s.room_assigned_at else None
	hk = []
	for t in tasks:
		tl = timeline.get(t.name, {})
		done = tl.get("done") or tl.get("verified")
		# no change log (an old task): the last person to touch a closed
		# task is the best record there is
		if not done and t.status in ("Done", "Verified"):
			done = {"by": t.modified_by, "at": t.modified}
		hk.append(
			{
				"task": t.name,
				"type": t.task_type,
				"status": t.status,
				"priority": t.priority,
				"assigned_to": who(t.assigned_to_user),
				"created": str(t.creation),
				"started_by": who(tl["started"]["by"]) if tl.get("started") else None,
				"started_at": str(tl["started"]["at"]) if tl.get("started") else None,
				"cleaned_by": who(done["by"]) if done else None,
				"cleaned_at": str(done["at"]) if done else None,
				"inspected_by": who(tl["verified"]["by"]) if tl.get("verified") else None,
				"inspected_at": str(tl["verified"]["at"]) if tl.get("verified") else None,
				"minutes": _minutes(
					tl.get("started", {}).get("at"), (tl.get("done") or tl.get("verified") or {}).get("at")
				),
				"notes": t.notes,
			}
		)
	return {
		"room": r.name,
		"room_number": r.room_number,
		"stays": stays,
		"housekeeping": hk,
		"status_changes": [
			{"by": who(x.actor), "at": str(x.creation), "change": x.rationale} for x in status_log
		],
		"tickets": [
			{
				**x,
				"assigned_to": who(x.assigned_to_user),
				"creation": str(x.creation),
				"resolved_on": str(x.resolved_on) if x.resolved_on else None,
			}
			for x in tickets
		],
		"moves": moves,
		"money": money,
	}


# --- insights ------------------------------------------------------------------


def _overlap(a_start, a_end, b_start, b_end) -> int:
	"""Nights two half-open date ranges share."""
	s = max(getdate(a_start), getdate(b_start))
	e = min(getdate(a_end), getdate(b_end))
	return max(0, date_diff(e, s))


@frappe.whitelist()
@require_roles(*BOARD_ROLES)
def room_insights(
	property: str, days: int = 30, refresh: int = 0, from_date: str | None = None, to_date: str | None = None
):
	"""Per-room numbers for the last `days` nights (7, 30, 90, 180 or 365,
	up to yesterday): room nights sold and occupancy, room revenue posted to
	folios, out-of-service nights, and how long cleans take. Cached for a
	few minutes (refresh=1 recomputes); one query per measure, never one
	per room."""
	assert_property_access(property)
	days = cint(days) or 30
	if days not in INSIGHT_WINDOWS:
		days = 30
	money = _can(_MONEY_ROLES)
	today = nowdate()
	if from_date:  # a picked range: nights from_date..to_date
		to_date = to_date or str(add_days(today, -1))
		days = date_diff(to_date, from_date) + 1
		if not 1 <= days <= max(INSIGHT_WINDOWS):
			frappe.throw(f"Pick a range of 1 to {max(INSIGHT_WINDOWS)} days.")
		today = str(add_days(to_date, 1))
	key = f"kamra_room_insights:{property}:{days}:{today}:{int(money)}"
	cached = None if cint(refresh) else frappe.cache().get_value(key)
	if cached:
		return cached
	# a picked range counts cleans up to its last day; presets include today's
	clean_to = to_date if from_date else nowdate()
	out = _compute_insights(property, days, getdate(today), money, clean_to)
	frappe.cache().set_value(key, out, expires_in_sec=INSIGHTS_CACHE_SECONDS)
	return out


def _room_postings(joins: str = ""):
	"""Room postings for reports that split canonical revenue by room or source."""
	from kamra.audit_report import _exclude_venue_postings

	return (
		"""
		FROM `tabFolio Charge` fc
		JOIN `tabFolio` f ON f.name = fc.parent
		LEFT JOIN `tabReservation` r ON r.name = COALESCE(fc.reservation, f.reservation)
		LEFT JOIN `tabFolio Charge` orig ON orig.name = fc.reversal_of
		LEFT JOIN `tabTransaction Code` tc ON tc.name = fc.transaction_code
		"""
		+ joins
		+ """
		WHERE """
		+ revenue_basis.REVENUE_KIND
		+ """ IN %(types)s
		  AND IFNULL(tc.txn_type, '') NOT IN ('Non-Revenue', 'Payment')
		  AND IFNULL(fc.transaction_code, '') != '8900'
		"""
		+ _exclude_venue_postings()
	)


def _earned_room_lines(joins: str = ""):
	return _room_postings(joins) + " AND f.property = %(p)s AND " + revenue_basis.EARNED_IN_PERIOD


def _pre_inventory_supply(property, first_days, start, end):
	"""Recover room-level operating history when imported stays predate the inventory stamp."""
	candidates = [room for room, first in first_days.items() if first > start]
	if not candidates:
		return {}
	# Only use check-in as evidence for the current physical room on unmoved stays.
	starts = frappe.db.sql(
		"""
		SELECT r.room, MIN(r.check_in_date) FROM `tabReservation` r
		WHERE r.property=%s AND r.room IN %s AND r.status IN ('Checked In', 'Checked Out')
		AND r.check_in_date < %s AND r.room_move_rate_cutoff IS NULL AND NOT EXISTS (
		  SELECT 1 FROM `tabAgent Action Log` a WHERE a.property=r.property AND a.action_type='room_move'
		  AND a.reference_doctype='Reservation' AND a.reference_name=r.name)
		GROUP BY r.room""",
		(property, candidates, end),
	)
	periods = {
		room: (max(start, day), min(end, first_days[room]))
		for room, day in starts
		if max(start, day) < min(end, first_days[room])
	}
	if not periods:
		return {}
	# Canonical block spans are already clipped to the inventory stamp. Recover only the earlier portion.
	off_sale = {room: set() for room in periods}
	ooo = {room: set() for room in periods}
	for room, lo, hi, reason in frappe.db.sql(
		"""
		SELECT room, from_date, IF(block_status='Released',
		       LEAST(to_date, COALESCE(released_business_date, DATE(released_on), to_date)), to_date), reason
		FROM `tabRoom Block` WHERE property=%s AND room IN %s AND block_status IN ('Active','Released')
		  AND from_date < %s AND to_date > %s""",
		(property, tuple(periods), end, start),
	):
		first, stop = periods[room]
		days = range(max(lo, first).toordinal(), min(hi, stop).toordinal())
		off_sale[room].update(days)
		if reason == "Maintenance":
			ooo[room].update(days)
	return {
		room: ((hi - lo).days - len(ooo[room]), len(off_sale[room])) for room, (lo, hi) in periods.items()
	}


def _compute_insights(property: str, days: int, today, money: bool, clean_to: str | None = None) -> dict:
	from kamra.business_date import get_business_date

	start = getdate(add_days(today, -days))
	end = today  # nights up to last night
	open_day = getdate(get_business_date(property))
	rt_rows = frappe.get_all(
		"Room Type", filters={"property": property}, fields=["name", "room_type_name", "disabled"]
	)
	rt_names = {rt.name: rt.room_type_name for rt in rt_rows}
	disabled_rts = {rt.name for rt in rt_rows if cint(rt.disabled)}
	rooms = frappe.get_all(
		"Room",
		filters={"property": property},
		fields=[
			"name",
			"room_number",
			"room_type",
			"floor",
			"inventory_from_date",
			"creation",
			"housekeeping_status",
		],
		order_by="room_number asc",
	)
	if start >= open_day and disabled_rts:
		rooms = [r for r in rooms if r.room_type not in disabled_rts]
	disabled_rooms = {r.name for r in rooms if r.room_type in disabled_rts}
	stats = {
		r.name: {
			"room": r.name,
			"room_number": r.room_number,
			"room_type_name": rt_names.get(r.room_type, r.room_type),
			"floor": r.floor,
			"nights": 0,
			"stays": 0,
			"revenue": 0.0,
			"out_of_service_nights": 0,
			"cleans": 0,
			"clean_minutes": [],
			"occupied_nights": 0,
		}
		for r in rooms
	}

	# nights actually stayed (in-house or departed): closed nights keep the
	# rate category stamped when they posted (OPERA End of Day), unposted
	# nights follow the stay's current category (kamra.room_statistics)
	from kamra.folio import STANDS_ON_ITS_DATE, _night_room_assignment
	from kamra.room_statistics import POSTED_CATEGORY, STAY_CATEGORY, category_rules

	rules = category_rules(property)
	# Most stays never move. Replay the assignment ledger only for a moved stay.
	moved = set(
		frappe.get_all(
			"Agent Action Log",
			filters={"property": property, "action_type": "room_move", "reference_doctype": "Reservation"},
			pluck="reference_name",
			distinct=True,
		)
	)

	@cache
	def assigned(stay, day, current, cutoff):
		if stay and (stay in moved or cutoff):
			hist = _night_room_assignment(frappe.get_cached_doc("Reservation", stay), str(day))[0]
			return (hist, True) if hist else (current, False)
		return (current, bool(current))

	posted_rooms = {}
	night_categories = {}
	known_property_nights = {}
	known_share_days = set()
	unreplayable_property_nights = {}
	room_stays = {}
	for name, date, stamped_room, category in frappe.db.sql(
		"""
			SELECT COALESCE(fc.reservation, f.reservation), COALESCE(fc.stay_date, fc.posting_date),
			       fc.share_room, """
		+ POSTED_CATEGORY
		+ """
			FROM `tabFolio Charge` fc
			JOIN `tabFolio` f ON fc.parent = f.name
			LEFT JOIN `tabReservation` r ON r.name = COALESCE(fc.reservation, f.reservation)
			WHERE f.property = %(p)s AND fc.charge_type = 'Room'
			  AND """
		+ STANDS_ON_ITS_DATE
		+ """
			  AND COALESCE(fc.stay_date, fc.posting_date) >= %(start)s AND COALESCE(fc.stay_date, fc.posting_date) < %(end)s
			ORDER BY fc.creation, fc.name
			""",
		{"p": property, "start": start, "end": end},
	):
		key = (name, date)
		if stamped_room or key not in posted_rooms:
			posted_rooms[key] = (stamped_room, category)
		if stamped_room in stats:
			night_categories.setdefault((stamped_room, date), category)
			known_property_nights.setdefault((stamped_room, date), category)
			room_stays.setdefault(stamped_room, set()).add(name)

	unattributed_night_categories = {}
	for s in frappe.db.sql(
		"SELECT r.name, r.room, r.share_group_id, r.check_in_date, r.check_out_date, r.room_move_rate_cutoff, "
		+ STAY_CATEGORY
		+ """ AS category
			FROM `tabReservation` r
			WHERE r.property = %(p)s
			  AND r.status IN ('Checked In', 'Checked Out')
			  AND r.check_in_date < %(end)s AND r.check_out_date > %(start)s
			ORDER BY r.is_share_primary DESC, r.check_in_date, r.name
			""",
		{"p": property, "start": start, "end": end},
		as_dict=True,
	):
		day = max(getdate(s.check_in_date), start)
		hi = min(getdate(s.check_out_date), end)
		while day < hi:
			stamped, category = posted_rooms.get((s.name, day), (None, s.category))
			if stamped:
				room, known = stamped, True
			else:
				room, known = assigned(s.name, day, s.room, s.room_move_rate_cutoff)
			share_key = (bool(s.share_group_id), s.share_group_id or s.name, day)
			if room in stats:
				night_categories.setdefault((room, day), category)
				room_stays.setdefault(room, set()).add(s.name)
				if known:
					known_property_nights.setdefault((room, day), category)
					if s.share_group_id:
						known_share_days.add((s.share_group_id, day))
				else:
					unreplayable_property_nights.setdefault(share_key, category)
			else:
				unattributed_night_categories.setdefault(share_key, category)
			day = getdate(add_days(day, 1))

	unreplayable_property_nights = {
		key: category
		for key, category in unreplayable_property_nights.items()
		if not (key[0] and (key[1], key[2]) in known_share_days)
	}
	unattributed_night_categories = {
		key: category
		for key, category in unattributed_night_categories.items()
		if not (key[0] and (key[1], key[2]) in known_share_days)
	}

	first_days = {r.name: getdate(r.inventory_from_date or r.creation) for r in rooms}
	first_inventory_day = min(first_days.values()) if first_days else None
	# Imported stays count in room history. Property occupancy uses the canonical inventory window.
	for (room, _day), category in night_categories.items():
		stats[room]["nights"] += 1
		if rules.counts("occupancy", category):
			stats[room]["occupied_nights"] += 1
	occupied_by_day = {}
	for (room, day), category in known_property_nights.items():
		if rules.counts("occupancy", category) and day >= first_days[room]:
			occupied_by_day[day] = occupied_by_day.get(day, 0) + 1
	for (_is_share, _key, day), category in unreplayable_property_nights.items():
		if rules.counts("occupancy", category) and first_inventory_day is not None and day >= first_inventory_day:
			occupied_by_day[day] = occupied_by_day.get(day, 0) + 1
	unattributed_nights = len(unattributed_night_categories)
	for (_is_share, _key, day), category in unattributed_night_categories.items():
		if rules.counts("occupancy", category) and first_inventory_day is not None and day >= first_inventory_day:
			occupied_by_day[day] = occupied_by_day.get(day, 0) + 1
	occupied_nights = sum(
		min(
			count,
			sum(
				1
				for rname, first in first_days.items()
				if first <= day and (day < open_day or rname not in disabled_rooms)
			),
		)
		for day, count in occupied_by_day.items()
	)
	for room, stays in room_stays.items():
		stats[room]["stays"] = len(stays)

	revenue_places = 0
	unattributed_revenue = 0.0
	if money:
		from kamra import net_basis
		from kamra.ledger import _currency_places

		b = net_basis.for_property(property)
		revenue_places = _currency_places(property)
		for x in frappe.db.sql(
			"""
				SELECT COALESCE(NULLIF(fc.share_room, ''), NULLIF(orig.share_room, '')) AS stamp,
				       r.name AS stay, r.room, r.room_move_rate_cutoff AS cutoff, """
			+ revenue_basis.SERVICE_DAY
			+ """ AS service_day, SUM("""
			+ b.net
			+ """) AS amount """
			+ _earned_room_lines(b.joins)
			+ " GROUP BY stamp, stay, r.room, cutoff, service_day",
			{"p": property, "s": start, "e": add_days(end, -1), "types": revenue_basis.ROOM_REVENUE_TYPES, **b.params},
			as_dict=True,
		):
			room = x.stamp or assigned(x.stay, x.service_day, x.room, x.cutoff)[0]
			amount = float(x.amount or 0)
			if room in stats:
				stats[room]["revenue"] += amount
			else:
				unattributed_revenue += amount

	# Historical packs can identify an outage count without identifying the rooms.
	# Use named maintenance spans for individual rooms and canonical supply for the summary.
	last = add_days(end, -1)
	off_sale, maintenance = room_supply._room_block_spans(property, last)
	live_blocked = {room for room, lo, hi in maintenance if lo <= open_day < hi}
	room_ends = {
		r.name: (min(end, open_day) if r.name in disabled_rooms else end)
		for r in rooms
	}
	for room in rooms:
		first = first_days[room.name]
		r_end = room_ends[room.name]
		live_ooo = (
			max(first, start) <= open_day < r_end
			and room.housekeeping_status == "Out of Order"
			and room.name not in live_blocked
		)
		stats[room.name]["sellable_nights"] = max(0, date_diff(r_end, max(first, start))) - int(live_ooo)
	for room, lo, hi in maintenance:
		if room in stats:
			stats[room]["sellable_nights"] -= _overlap(lo, hi, start, room_ends[room])
	for room, lo, hi in off_sale:
		if room in stats:
			stats[room]["out_of_service_nights"] += _overlap(lo, hi, start, room_ends[room])

	supply = room_supply.supply(property, start, last)
	unattributed_ooo = sum(r["sellable_nights"] for r in stats.values()) - supply["sellable"]
	early_supply = _pre_inventory_supply(property, first_days, start, end)
	for room, (sellable, blocked) in early_supply.items():
		stats[room]["sellable_nights"] += sellable
		stats[room]["out_of_service_nights"] += blocked

	# cleaning time: from In Progress to Done, out of the task change log
	tasks = frappe.get_all(
		"Housekeeping Task",
		filters={
			"property": property,
			"creation": ("between", [str(start), f"{clean_to or today} 23:59:59"]),
			"task_type": ("!=", "Inspection"),
			"status": ("in", ["Done", "Verified"]),
		},
		fields=["name", "room"],
	)
	timeline = _task_timeline([t.name for t in tasks])
	for t in tasks:
		row = stats.get(t.room)
		if not row:
			continue
		row["cleans"] += 1
		tl = timeline.get(t.name, {})
		mins = _minutes(
			(tl.get("started") or {}).get("at"), (tl.get("done") or tl.get("verified") or {}).get("at")
		)
		if mins is not None:
			row["clean_minutes"].append(mins)

	raw_total_revenue = sum(r["revenue"] for r in stats.values()) + unattributed_revenue
	all_minutes = []
	out_rooms = []
	for row in stats.values():
		sellable = row["sellable_nights"]
		occupied = row.pop("occupied_nights")
		row["occupancy_pct"] = round(100 * occupied / sellable, 1) if sellable else 0.0
		mins = row.pop("clean_minutes")
		all_minutes += mins
		row["avg_clean_minutes"] = round(sum(mins) / len(mins), 1) if mins else None
		row["revenue"] = round(row["revenue"], revenue_places) if money else None
		out_rooms.append(row)

	total_nights = len(known_property_nights) + len(unreplayable_property_nights) + unattributed_nights
	sellable = supply["sellable"]
	by_use = sorted(out_rooms, key=lambda r: (-r["nights"], r["room_number"] or ""))
	least = sorted(out_rooms, key=lambda r: (r["occupancy_pct"], r["nights"], r["room_number"] or ""))
	return {
		"property": property,
		"days": days,
		"from_date": str(start),
		"to_date": str(add_days(end, -1)),
		"money": money,
		"summary": {
			"rooms": len(out_rooms),
			"room_nights": total_nights,
			"unattributed_nights": unattributed_nights,
			"sellable_nights": sellable,
			"unattributed_ooo_nights": unattributed_ooo,
			"pre_inventory_sellable_nights": sum(v[0] for v in early_supply.values()),
			"occupancy_pct": round(100 * occupied_nights / sellable, 1) if sellable else 0.0,
			"revenue": round(raw_total_revenue, revenue_places) if money else None,
			"unattributed_revenue": round(unattributed_revenue, revenue_places) if money else None,
			"out_of_service_nights": sum(r["out_of_service_nights"] for r in out_rooms),
			"avg_clean_minutes": round(sum(all_minutes) / len(all_minutes), 1) if all_minutes else None,
			"timed_cleans": len(all_minutes),
		},
		"most_used": by_use[:5],
		"least_used": least[:5],
		"rooms": out_rooms,
	}


def property_inventory(property, *, for_update=True):
	"""Physical inventory for computing category and house sell limits under the property lock."""
	from collections import Counter

	rows = frappe.db.get_values("Room", {"property": property}, ["room_type"], for_update=for_update)
	return dict(Counter(row[0] for row in rows))


def nightly_sell_adjustments(property, start_date, end_date, *, for_update=True, exclude=None):
	from collections import defaultdict

	rows = frappe.db.sql(
		"""
		SELECT stay_date, room_type, adjustment FROM `tabRoom Sell Limit`
		WHERE property=%s AND stay_date BETWEEN %s AND %s AND name != %s
	"""
		+ (" FOR UPDATE" if for_update else ""),
		(property, start_date, end_date, exclude or ""),
		as_dict=True,
	)
	adjustments = defaultdict(dict)
	for row in rows:
		adjustments[str(row.stay_date)][row.room_type] = row.adjustment
	return adjustments


def withheld_rooms(property, *, for_update=False):
	"""Rooms withheld from individual distribution and from physical bundles."""
	return set(
		frappe.db.sql(
			"""
		SELECT r.room_type, r.name FROM `tabRoom` r
		LEFT JOIN `tabSellable Unit Room` member ON member.room=r.name
		LEFT JOIN `tabSellable Unit` u ON u.name=member.parent AND u.property=r.property
		  AND u.room_type=r.room_type AND u.unit_kind='individual'
		WHERE r.property=%s
		GROUP BY r.room_type, r.name, r.housekeeping_status
		HAVING r.housekeeping_status='Out of Service' OR MAX(u.is_active)=0
	"""
			+ (" FOR UPDATE" if for_update else ""),
			property,
		)
	)


def _unavailable_rooms_by_night(property, nights, excluded, *, for_update):
	"""Return rooms off sale for the whole window and dated blocks by night."""
	rows = frappe.db.sql(
		"""
		SELECT r.name, r.room_type, r.housekeeping_status, b.from_date, b.to_date
		FROM `tabRoom` r LEFT JOIN `tabRoom Block` b
		  ON b.room = r.name AND b.block_status = 'Active'
		  AND b.from_date <= %s AND b.to_date > %s
		WHERE r.property = %s AND (r.housekeeping_status = 'Out of Order' OR b.name IS NOT NULL)
	"""
		+ (" FOR UPDATE" if for_update else ""),
		(nights[-1], nights[0], property),
		as_dict=True,
	)
	standing = excluded.union((r.room_type, r.name) for r in rows if r.housekeeping_status == "Out of Order")
	blocked = {
		night: {
			(r.room_type, r.name) for r in rows if r.from_date and str(r.from_date) <= night < str(r.to_date)
		}
		for night in nights
	}
	return standing, blocked


def _bundle_inventory(property, member_types, *, for_update):
	"""Count saleable bundles and map group promises to their physical alternatives."""
	from collections import Counter, defaultdict

	suites = defaultdict(dict)
	active_units = set()
	whole_active = {}
	for unit, rt, kind, active, member in frappe.db.sql(
		"""
		SELECT u.name, u.room_type, u.unit_kind, u.is_active, m.room
		FROM `tabSellable Unit` u LEFT JOIN `tabSellable Unit Room` m ON m.parent=u.name
		WHERE u.property=%s AND u.unit_kind IN ('composite', 'whole_property')
		"""
		+ (" FOR UPDATE" if for_update else ""),
		property,
	):
		if kind == "whole_property":
			whole_active[rt] = whole_active.get(rt, False) or bool(active)
		else:
			rooms = suites[rt].setdefault(unit, set())
			if member in member_types:
				rooms.add(member)
			if active:
				active_units.add(unit)

	suite_counts = Counter()
	hold_options = {}
	for rt, units in suites.items():
		active = [rooms for unit, rooms in units.items() if unit in active_units and rooms]
		suite_counts[rt] = len(active)
		# Retiring the last suite takes it off sale. A previously confirmed
		# group still has a claim until it picks up or releases its block.
		hold_options[rt] = {frozenset(rooms) for rooms in active or units.values() if rooms}
	villa_types = set(
		frappe.db.get_values(
			"Room Type",
			{"property": property, "room_category": "Villa"},
			"name",
			pluck=True,
			for_update=for_update,
		)
	)
	members = frozenset(room for room, rt in member_types.items() if rt not in villa_types)
	villas = {}
	if members:
		# A villa with its own rooms or configured suites sells those units.
		for rt in villa_types.difference(member_types.values(), suites):
			hold_options[rt] = {members}
			if whole_active.get(rt, True):
				villas[rt] = members
	return suite_counts, villas, hold_options


def nightly_inventory_position(
	property,
	room_type,
	dates,
	*,
	exclude=None,
	group=None,
	for_update=False,
	for_distribution=False,
	occupied_unit=None,
):
	"""Category and house availability shared by booking enforcement and distribution."""
	from collections import Counter, defaultdict

	from kamra.kamra.doctype.reservation.reservation import InventoryRefused
	from kamra.sell_limits import effective_capacities
	from kamra.siu.availability import availability, composite_claims
	from kamra.siu.shared_capacity import nightly_offers

	if not dates:
		return {}
	member_types = dict(
		frappe.db.get_values("Room", {"property": property}, ["name", "room_type"], for_update=for_update)
	)
	physical = Counter(member_types.values())
	suite_counts, villas, hold_options = _bundle_inventory(property, member_types, for_update=for_update)
	composite_count = suite_counts[room_type]
	bundled_villa = room_type in villas
	bundle_count = composite_count or int(bundled_villa)
	excluded = withheld_rooms(property, for_update=for_update) if for_distribution or bundle_count else set()
	arrival_rooms = {r.name for r in occupied_unit[1]} if occupied_unit else set()
	if composite_count:
		units = availability(
			property,
			room_type=room_type,
			check_in_date=dates[0],
			check_out_date=add_days(dates[-1], 1),
			for_update=for_update,
			excluded_rooms={name for _, name in excluded},
			exclude_reservation=exclude,
			occupied_unit=occupied_unit,
		)
	elif bundled_villa:
		villa_members = arrival_rooms or villas[room_type]
	if bundle_count:
		physical[room_type] += bundle_count
	house, protected, default_pct = frappe.db.get_value(
		"Property",
		property,
		["house_overbooking_limit", "overbooking_protection", "overbooking_pct"],
		for_update=for_update,
	)
	house = int(house or 0)
	from kamra.group_blocks import block_hold_by_night

	bundle_types = hold_options.keys()
	held = {}
	for rt in sorted(physical.keys() | bundle_types):
		pickup = group if rt == room_type else None
		# One pickup spends one suite allocation. The group's other unpicked
		# suites still need their rooms and their share of the sell limits.
		bundle_pickup = bool(pickup and rt in bundle_types)
		held[rt] = block_hold_by_night(
			property,
			rt,
			dates,
			for_group=pickup,
			for_update=for_update,
			exclude_reservation=exclude if bundle_pickup else None,
			credit_one_pickup=bundle_pickup,
		)
	options = defaultdict(set)
	hold_excluded = excluded
	if bundle_count or any(any(held[rt].values()) for rt in bundle_types):
		for room, rt in member_types.items():
			options[rt].add(frozenset([room]))
		for rt, footprints in hold_options.items():
			options[rt].update(footprints)
		if not (for_distribution or bundle_count):
			hold_excluded = withheld_rooms(property, for_update=for_update)
	standing, blocked = _unavailable_rooms_by_night(property, dates, excluded, for_update=for_update)
	if occupied_unit and any(r.housekeeping_status == "Out of Service" for r in occupied_unit[1]):
		frappe.throw(_("Room unavailable"), exc=InventoryRefused)
	from kamra.shares import inventory_key

	adjustments = nightly_sell_adjustments(property, dates[0], dates[-1], for_update=for_update)
	defaults = {}
	if house > 0:
		for rt, pct in frappe.db.get_values(
			"Room Type", {"property": property}, ["name", "overbooking_pct"], for_update=for_update
		):
			defaults[rt] = int(physical.get(rt, 0) * float(pct or default_pct or 0) / 100)
	rows = frappe.db.sql(
		"""SELECT name, room, room_type, sellable_unit, share_group_id, check_in_date, check_out_date,
		          GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) AS departure
		   FROM `tabReservation`
		   WHERE property = %(property)s AND name != %(name)s
		     AND status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment')
		     AND check_in_date <= %(last)s
		     AND GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(first)s
		   """
		+ (" FOR UPDATE" if for_update else ""),
		{"property": property, "name": exclude or "new", "first": dates[0], "last": dates[-1]},
		as_dict=True,
	)
	claims = composite_claims(property, rows, for_update=for_update)
	positions = {}
	for d in dates:
		unavailable = standing | blocked[d]
		bookings = [row for row in rows if str(row.check_in_date) <= d < str(row.departure)]
		if arrival_rooms and (
			any(room in arrival_rooms for _, room in unavailable)
			or any(
				row.room in arrival_rooms or not arrival_rooms.isdisjoint(claims.get(row.name, ()))
				for row in bookings
			)
		):
			frappe.throw(_("Room unavailable"), exc=InventoryRefused)
		out = Counter(rt for rt, _ in unavailable)
		held_keys = {inventory_key(row) for row in bookings if row.room_type == room_type}
		member_sales = Counter(rt for row in bookings for rt in claims.get(row.name, {}).values())
		cnt = len(held_keys) + member_sales[room_type]
		hold = held.get(room_type, {}).get(d, 0)
		sellable = {rt: max(0, count - out[rt]) for rt, count in physical.items()}
		rooms = sellable.get(room_type, 0)
		try:
			limits = effective_capacities(sellable, adjustments[d], house, protected, defaults)
		except ValueError as exc:
			frappe.throw(_(str(exc)), exc=InventoryRefused)
		limit = limits.get(room_type, 0)
		house_sold = len({inventory_key(row) for row in bookings})
		house_sold += sum(len(claims[row.name]) - 1 for row in bookings if row.name in claims)
		# Flexible bundle holds are placed on disjoint rooms below. Charging
		# an extra house slot here would count the same promise twice.
		nightly_holds = {rt: nightly[d] for rt, nightly in held.items() if nightly.get(d)}
		house_held = sum(n for rt, n in nightly_holds.items() if rt not in bundle_types)
		house_free = sum(sellable.values()) - bundle_count + house - house_held - house_sold
		member_free = min(limit, rooms) - cnt - hold
		packing = None
		if bundle_count or nightly_holds.keys() & bundle_types:
			# A bundle needs actual rooms in every member category. An
			# overbooking allowance cannot stand in for a physical member.
			remaining = physical.copy()
			remaining[room_type] -= bundle_count
			remaining.subtract(rt for rt, room in unavailable | hold_excluded)
			remaining.update({rt: min(0, adjustment) for rt, adjustment in adjustments[d].items()})
			remaining.subtract(member_sales)
			remaining.subtract(
				rt
				for rt, key in {
					(row.room_type, inventory_key(row)) for row in bookings if row.name not in claims
				}
			)
			remaining.subtract({rt: n for rt, n in nightly_holds.items() if rt not in bundle_types})
			if bundle_count:
				member_free = remaining[room_type]
			if bundled_villa:
				targets = {frozenset(villa_members)}
				if any(room in villa_members for _, room in unavailable):
					rooms = limit = 0
					out[room_type] = 1
			elif composite_count:
				night = date_diff(d, dates[0])
				targets = {
					frozenset(r["name"] for r in unit["rooms"])
					for unit in units
					if unit["sellable_per_night"][night] and unit["rooms"]
				}
			else:
				targets = options[room_type]
			occupied = {room for _, room in unavailable | hold_excluded}
			deferred = set()
			for row in bookings:
				if row.room or row.name in claims:
					occupied.update(claims.get(row.name, ()))
					if row.room:
						occupied.add(row.room)
				else:
					deferred.add((row.room_type, inventory_key(row)))
			packing = nightly_offers(
				options,
				targets,
				nightly_holds,
				bundle_types,
				Counter(rt for rt, key in deferred),
				occupied,
				member_types,
				remaining,
				house_free - len(hold_excluded - unavailable),
				bundle=bool(bundle_count),
			)
			if packing:
				free = packing.maximum(max(0, limit - cnt - hold))
				limit = min(limit, cnt + hold + free)
		positions[d] = {
			"sold": cnt,
			"hold": hold,
			"rooms": rooms,
			"out": out[room_type],
			"limit": limit,
			"member_free": member_free,
			"held_keys": held_keys,
			"claimed_members": member_sales[room_type],
			"house_free": house_free,
			"packing": packing,
		}
	return positions
