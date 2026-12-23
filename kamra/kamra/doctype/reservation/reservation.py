# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, date_diff, flt, formatdate, getdate, now_datetime, today

from kamra.branding import product_name


class PublicBookingRefused(frappe.ValidationError):
	"""A staff restriction prevents public checkout."""


class InventoryRefused(frappe.ValidationError):
	"""No room left to sell: category sold out, room or villa already taken."""


# The SQL test for "a room type that is not a whole villa" (rt = Room Type).
# One definition shared by the villa <-> room lockout and the member-room
# fallback, so the two can never drift apart.
NON_VILLA_SQL = "(rt.room_category != 'Villa' OR rt.room_category IS NULL)"


# A locked night's price: what the folio bills for it, the price the desk
# typed for it (hand_price, which the next quote prices the night at) and its
# rate-code amount (what an agreed rate's or a discount's cut is measured
# from). Written only by the booking's own pricing (Reservation.validate),
# the channel manager and create_booking's typed nights.
LOCKED_NIGHT_COLUMNS = ("rate", "base_rate", "quoted_base_rate", "discount_amount", "gst_rate", "meal_amount",
                        "hand_price", "rate_code_amount")
# what a night is sold at: a change in any of them re-prices every night
# still to come, and a discounted stay takes the discount rules again
SOLD_LINKS = ("rate_plan", "room_type")
SOLD_FIGURES = ("agreed_rate",)
# the party: it re-prices the room too, unless the stay holds a fixed rate
# (OPERA keeps a Fixed Rate when the party changes)
PARTY_FIGURES = ("adults", "children", "extra_beds")
# the quote inputs a re-quote may change while the booked room nights stay as
# they are (Reservation.pinned_room_nights): a meal plan always, the party on
# a fixed-rate stay
ROOM_NEUTRAL_INPUTS = ("meal_plan",)
PARTY_INPUTS = ("adults", "children")
# the columns that say a locked night's price moved
NIGHT_PRICE_COLUMNS = ("rate", "base_rate", "discount_amount")
# what a night on the folio keeps from when it was charged, besides the rate
# and tax rate the folio holds (Reservation.hold_charged_nights)
CHARGED_NIGHT_HISTORY = ("base_rate", "quoted_base_rate", "discount_amount", "rate_code_amount")
# the quote inputs that are the desk's discount, not what is being sold
DISCOUNT_INPUT_KEYS = ("discount_type", "discount_value", "discount_currency", "night_discounts")
# an auto-priced stay's header totals: what its locked nights priced, written
# only by its own pricing (Reservation.guard_header_totals)
HEADER_TOTALS = ("amount_before_tax", "tax_amount", "amount_after_tax", "discount_amount")
# every column a locked night row carries
NIGHT_ROW_FIELDS = ("stay_date", "rate", "gst_rate", "meal_amount", "demand_premium_pct",
                    "hand_price", "rate_code_amount", "base_rate", "quoted_base_rate",
                    "discount_type", "discount_value", "discount_currency", "discount_amount",
                    "discount_reason", "fixed_rate")


def _amount_dec(value) -> Decimal:
	"""Exact finite Decimal for a monetary or numeric field (avoids float64 boundary drift)."""
	if isinstance(value, Decimal):
		return value if value.is_finite() else Decimal(0)
	if value in (None, ""):
		return Decimal(0)
	try:
		dec = Decimal(str(value).strip())
		if dec.is_finite():
			return dec
		return Decimal(0)
	except (InvalidOperation, ValueError):
		pass
	dec = Decimal(str(flt(value)))
	return dec if dec.is_finite() else Decimal(0)


def _amount_diff(a, b) -> Decimal:
	"""Exact absolute Decimal difference between two numeric field values."""
	return abs(_amount_dec(a) - _amount_dec(b))


def discount_inputs(doc) -> tuple[tuple, set]:
	"""A booking's discount as the desk set it: the stay's (type, value,
	currency, reason, fixed rate) and each night's own Daily Details entry."""
	stay = (doc.get("discount_type") or None, flt(doc.get("discount_value")),
	        doc.get("discount_currency") or None,
	        doc.get("discount_reason") or None, cint(doc.get("fixed_rate")))
	nights = {(str(getdate(r.stay_date)), r.get("discount_type") or None,
	           flt(r.get("discount_value")), r.get("discount_currency") or None,
	           r.get("discount_reason") or None, cint(r.get("fixed_rate")))
	          for r in doc.get("night_rates") or []
	          if r.get("discount_type") or cint(r.get("fixed_rate"))}
	return stay, nights


def night_entry_base(row, inclusive: bool, places: int = 2) -> float:
	"""A locked night's base before the desk's discount, on the basis the
	desk enters a discount (gross where the property's rates include tax):
	the night's net plus its discount."""
	from kamra.pricing import entry_rate
	return float(entry_rate(row.get("rate"), row.get("gst_rate"), inclusive, places)) \
		+ flt(row.get("discount_amount"))


def lock_property_for_inventory(property: str) -> None:
	"""One inventory decision at a time for this property.

	Category capacity and the villa/room lockout both re-read after this
	returns. A plain SELECT would keep the snapshot from before the wait
	and a second booking would sell a room the first one just took.
	"""
	if property:
		frappe.db.get_value("Property", property, "name", for_update=True)


def ota_live_key(property: str, ota_ref: str) -> str:
	"""Unique key for one live, non-group stay with this OTA reference.

	Group rooming lists share a reference on purpose, so they do not use
	this key. Longer than the field allows, the key is a hash of the same
	pair so the unique index still rejects a duplicate delivery.
	"""
	raw = f"{property}::{(ota_ref or '').strip()}"
	if len(raw) <= 140:
		return raw
	import hashlib
	return hashlib.sha256(raw.encode()).hexdigest()


def is_entire_place(room_type: str | None, *, for_update=False) -> bool:
	"""An entire-place (whole villa) stay: its room type is Villa-category,
	sold as one unit - the same test validate_villa_lockout uses."""
	if room_type and for_update:
		return frappe.db.get_value("Room Type", room_type, "room_category", for_update=True) == "Villa"
	return bool(room_type) and frappe.get_cached_value(
		"Room Type", room_type, "room_category") == "Villa"


def uses_member_rooms(property: str, room_type: str | None, *, for_update=False) -> bool:
	"""True when a whole-villa stay has no Room of its own to assign and
	instead takes the property's member rooms (the hybrid estate). A villa
	type with its own Room records checks in to one of them like any room."""
	return is_entire_place(room_type, for_update=for_update) and not frappe.db.get_value(
		"Room", {"property": property, "room_type": room_type}, "name", for_update=for_update)


def entire_place_rooms(property: str, room_type: str,
                       include_out_of_order: bool = False, *, for_update=False) -> list[dict]:
	"""The member rooms (name, room_number) a whole-villa stay occupies when
	its villa type has no rooms of its own: every non-villa room on the
	property, mirroring the villa <-> room lockout. Out of Order rooms are
	left out - they are not sold and must not be touched (check-out asks
	for them only to free one that went out of order mid-stay).

	Only safe when this is the property's ONLY Villa type: with two villa
	listings there is no telling which rooms belong to which, so it refuses
	and asks for the rooms to be set up under the villa type."""
	other_villas = frappe.db.count("Room Type", {
		"property": property, "room_category": "Villa",
		"name": ("!=", room_type)})
	if other_villas:
		frappe.throw(
			_("{0} has no rooms of its own and the property has other villa "
			  "types, so {product} can't tell which rooms it takes. Add Room "
			  "records under {0}, or assign a room before check-in.").format(
				room_type, product=product_name()),
			title=_("Villa has no rooms"))
	ooo = "" if include_out_of_order else \
		"AND COALESCE(r.housekeeping_status, '') != 'Out of Order'"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- interpolated text is the module constant NON_VILLA_SQL and a fixed clause; the property is bound
		f"""
		SELECT r.name, r.room_number FROM `tabRoom` r
		LEFT JOIN `tabRoom Type` rt ON rt.name = r.room_type
		WHERE r.property = %s
		  AND {NON_VILLA_SQL}
		  {ooo}
		ORDER BY r.room_number
		""" + (" FOR UPDATE" if for_update else ""), property, as_dict=True)


# Statuses that hold a room (kamra.reservation_state.LIVE_STATUSES), as SQL.
_LIVE_SQL = "('Confirmed', 'Checked In', 'Held', 'Pending Payment')"


def villa_lockout_bookings(property: str, room_type: str | None, check_in,
                           check_out, exclude: str | None = None,
                           limit: int | None = None,
                           for_update: bool = False) -> list[dict]:
	"""Live reservations on the OTHER side of the villa <-> room lockout that
	overlap [check_in, check_out): for a whole-villa type, any booked
	non-villa (member) room; for any other type, a booked whole villa.

	The one query behind both the write-time guard (validate_villa_lockout)
	and every availability read (desk, booking engine, ARI push), so what
	Kamra refuses to book and what it offers for sale can never disagree.
	A property with no villa type never matches (the join finds nothing)."""
	if not room_type:
		return []
	side = NON_VILLA_SQL if is_entire_place(room_type, for_update=for_update) \
		else "rt.room_category = 'Villa'"
	return frappe.db.sql(  # nosemgrep: frappe-sql-format-injection -- interpolated text is module constants (_LIVE_SQL, NON_VILLA_SQL) or a fixed clause; every value is bound
		f"""
		SELECT r.name, r.check_in_date, r.check_out_date FROM `tabReservation` r
		LEFT JOIN `tabRoom Type` rt ON r.room_type = rt.name
		WHERE r.property = %(property)s
		  AND r.name != %(name)s
		  AND r.status IN {_LIVE_SQL}
		  AND {side}
		  AND r.check_in_date < GREATEST(%(check_out)s, DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
		  AND GREATEST(r.check_out_date, DATE_ADD(r.check_in_date, INTERVAL 1 DAY)) > %(check_in)s
		ORDER BY r.check_in_date
		{"LIMIT %d" % int(limit) if limit else ""}
		{" FOR UPDATE" if for_update else ""}
		""",
		{
			"property": property,
			"name": exclude or "new",
			"check_in": check_in,
			"check_out": check_out,
		},
		as_dict=True,
	)


def villa_lockout_conflict(property: str, room_type: str | None, check_in,
                           check_out, exclude: str | None = None,
                           for_update: bool = False) -> str | None:
	"""The reservation that stops `room_type` selling for the stay under the
	villa <-> room lockout, or None when it is free to sell."""
	rows = villa_lockout_bookings(property, room_type, check_in, check_out,
	                              exclude=exclude, limit=1, for_update=for_update)
	return rows[0].name if rows else None


def villa_locked_nights(property: str, room_type: str | None, start,
                        end) -> set[str]:
	"""The nights in [start, end) on which `room_type` cannot sell because
	the other side of the villa <-> room lockout is booked."""
	from frappe.utils import add_days, getdate
	locked: set[str] = set()
	lo, hi = getdate(start), getdate(end)
	for b in villa_lockout_bookings(property, room_type, start, end):
		ci, co = getdate(b.check_in_date), getdate(b.check_out_date)
		co = max(co, getdate(add_days(ci, 1)))  # day-use holds its date
		d = max(ci, lo)
		while d < co and d < hi:
			locked.add(str(d))
			d = getdate(add_days(d, 1))
	return locked


class Reservation(Document):
	def load_doc_before_save(self, *, raise_exception=False):
		# Frappe's check_if_latest reads the old Reservation FOR UPDATE.
		# Order that lock after the Property lock, as public checkout does.
		properties = {self.property}
		if self.name and not self.is_new():
			properties.add(frappe.db.get_value("Reservation", self.name, "property"))
		for prop in sorted(p for p in properties if p):
			lock_property_for_inventory(prop)
		return super().load_doc_before_save(raise_exception=raise_exception)

	def get_formatted(self, fieldname, *args, **kwargs):
		# Frappe Version serializes Date changes through get_formatted. This
		# hidden billing boundary must survive later site/user format changes.
		if fieldname == "room_move_rate_cutoff" and self.get(fieldname):
			return getdate(self.get(fieldname)).isoformat()
		return super().get_formatted(fieldname, *args, **kwargs)

	def autoname(self):
		# RES-<year>-00001, the year being the property's financial year, so
		# the count restarts in April in India and in January elsewhere
		from frappe.model.naming import make_autoname

		from kamra.localization import financial_year, pack_for
		prefix = f"RES-{financial_year(pack_for(self.property), today())}-"
		# a year's counter is seeded once, after the highest number that year
		# already has. Plain reads: an INSERT ... SELECT would hold shared
		# locks on Reservation rows and deadlock two bookings saved at once.
		if not frappe.db.sql("SELECT 1 FROM `tabSeries` WHERE name = %s", prefix):
			top = frappe.db.sql(
				"""SELECT MAX(CAST(SUBSTRING(name, %s) AS UNSIGNED))
				   FROM `tabReservation` WHERE name LIKE %s""",
				(len(prefix) + 1, f"{prefix}%"))[0][0]
			frappe.db.sql("INSERT IGNORE INTO `tabSeries` (name, current) VALUES (%s, %s)",
			              (prefix, int(top or 0)))
		self.name = make_autoname(f"{prefix}.#####")

	def insert(self, *args, **kwargs):
		"""Insert, and report a taken OTA reference as DuplicateEntryError.

		The unique index on ota_live_key is what stops two deliveries of one
		OTA booking. Frappe turns that collision into UniqueValidationError
		inside db_insert, before the caller sees it. create_booking and the
		channel manager catch DuplicateEntryError and hand back the stay that
		won, so translate just this key."""
		try:
			return super().insert(*args, **kwargs)
		except frappe.UniqueValidationError as exc:
			if self.ota_live_key and "ota_live_key" in str(exc):
				raise frappe.DuplicateEntryError(self.ota_live_key) from exc
			raise

	def _sync_ota_live_key(self):
		"""Set the unique live-stay key, or clear it when this stay no
		longer claims the reference. An older duplicate left in place by
		the patch keeps a blank key so editing it is still possible."""
		ref = (self.ota_ref or "").strip()
		desired = None
		if ref and (self.status or "") != "Cancelled" and not self.group_booking:
			desired = ota_live_key(self.property, ref)
		if desired and self.name and not self.is_new():
			other = frappe.db.get_value("Reservation", {"ota_live_key": desired}, "name")
			if other and other != self.name:
				self.ota_live_key = None
				return
		self.ota_live_key = desired

	def after_insert(self):
		from kamra.precheckin_links import REVOKED_STATUSES, new_link_fields

		if self.status not in REVOKED_STATUSES:
			self.db_set(new_link_fields(self), update_modified=False)
		if self.voucher:
			from kamra.pricing import consume_voucher_use
			consume_voucher_use(self.voucher)
		# WhatsApp booking confirmation - enqueued so a booking never
		# waits on Meta; skipped entirely unless the property connected
		# its own number (Channel Provider Connection, Meta Business)
		if self.status == "Confirmed":
			from kamra import whatsapp
			if whatsapp.has_connection(self.property):
				frappe.enqueue(
					"kamra.whatsapp.notify_booking_confirmed",
					reservation=self.name, queue="short",
					enqueue_after_commit=True)
		# a room picked up from a group takes the group's routing instructions
		if self.get("group_booking"):
			from kamra.routing import copy_group_instructions
			copy_group_instructions(self)
		# ADR-009: open deposit liability when property policy requires one.
		try:
			from kamra.deposit import ensure_deposit_for_reservation
			ensure_deposit_for_reservation(self)
		except Exception:
			frappe.log_error(title="Security deposit ensure failed")

	def validate_type_capacity(self, requested_by_night=None, free_units_by_night=None):
		"""Room-type capacity with a controlled overbooking allowance.

		The room-level overlap guard below stops physical double-booking;
		this stops UNASSIGNED bookings quietly over-selling a category. The
		allowance (room type override, else property-wide, default 0%) is a
		revenue-management decision made in Settings - never implicit.
		"""
		# waitlisted / inquiry stays hold no inventory
		from kamra.reservation_state import holds_inventory

		if not holds_inventory(self.status):
			return
		before = None if self.is_new() else self.get_doc_before_save()
		assignment_changed = before and (before.room, before.sellable_unit) != (self.room, self.sellable_unit)
		if not self._takes_new_inventory() and not self.flags.share_operation and not assignment_changed:
			return
		group_pickup = self.group_booking and (
			not before or before.group_booking != self.group_booking or not holds_inventory(before.status))
		if group_pickup and frappe.db.get_value(
			"Group Booking", self.group_booking, "status", for_update=True
		) == "Cancelled":
			frappe.throw(_("Cannot pick up a room in cancelled group {0}.").format(self.group_booking))
		from kamra.group_blocks import group_nights, restored_pickup_nights

		dates = (group_nights(self.check_in_date, self.check_out_date) if requested_by_night is None
		         else sorted(requested_by_night))
		restored = set()
		probes = []
		if before and before.group_booking and self._takes_new_inventory():
			restored = restored_pickup_nights(before, self)
			same_type = (before.property, before.room_type) == (self.property, self.room_type)
			dropped = sorted(restored.difference(dates) if same_type else restored)
			if dropped:
				before._check_nightly_capacity(dropped, dict.fromkeys(dropped, 0), None, set(dropped), None)
				# A released night can restore a promise even outside the new stay.
				# Probe each consecutive span without adding a second reservation.
				first = last = dropped[0]
				for day in dropped[1:]:
					if date_diff(day, last) > 1:
						probes.append((first, last))
						first = day
					last = day
				probes.append((first, last))
			if not same_type:
				restored.clear()
		if requested_by_night is not None or restored:
			self._check_nightly_capacity(dates, requested_by_night, free_units_by_night, restored, self.group_booking)
		self._check_sell_limits(dates, requested_by_night, restored)

		if requested_by_night is None and (self._takes_new_inventory() or assignment_changed):
			from kamra.siu.shared_capacity import SearchBudget, SearchLimit, shared_capacity_windows

			stay = {"room_type": self.room_type, "group_booking": self.group_booking,
			        "share_group_id": self.share_group_id, "room": self.room, "sellable_unit": self.sellable_unit,
			        "check_in_date": self.check_in_date, "check_out_date": self.check_out_date}
			by_property = {self.property: [stay]}
			for first, last in probes:
				by_property.setdefault(before.property, []).append({
					"room_type": before.room_type, "check_in_date": first,
					"check_out_date": add_days(last, 1), "holds_only": True})
			budget = SearchBudget()
			try:
				for prop, lines in by_property.items():
					windows = shared_capacity_windows(prop, lines, exclude_reservation=self.name, budget=budget,
					                                  pending_swap=self.flags.pending_room_swap)
					if windows and not all(window.fits({0: self._physical_rooms()}) for window in windows):
						break
				else:
					return
			except SearchLimit:
				pass
			frappe.throw(_("There are not enough available rooms for the overlapping stays."),
			             exc=InventoryRefused)

	def _check_sell_limits(self, dates, requested_by_night, restored):
		frappe.db.get_value("Room Type", self.room_type, "name", for_update=True)
		occupied_unit = None
		if self.status == "Checked In" and self.occupied_members:
			members = self._composite_members(for_update=True)
			occupied_unit = (self.sellable_unit, members)
		before = set() if self.flags.share_operation else self._nights_held_before()
		new_nights = [d for d in dates if d not in before or d in restored]
		if new_nights and occupied_unit and {r.name for r in members} != {m.room for m in self.occupied_members}:
			frappe.throw(_("Room unavailable"), exc=InventoryRefused)
		from kamra.rooms import nightly_inventory_position
		from kamra.shares import inventory_key
		positions = nightly_inventory_position(self.property, self.room_type, new_nights,
			exclude=self.name, group=self.group_booking, for_update=True, occupied_unit=occupied_unit)
		if requested_by_night is None:
			self._select_composite(dates, occupied_unit, positions)
		for d, pos in positions.items():
			if requested_by_night is None and inventory_key(self) in pos["held_keys"]:
				continue
			if self.room and pos["packing"] and not pos["packing"].fits(0, {self.room}):
				frappe.throw(_("Room unavailable"), exc=InventoryRefused)
			cnt, hold, rooms, limit = (pos[k] for k in ("sold", "hold", "rooms", "limit"))
			demand = requested_by_night[d] if requested_by_night is not None else 1
			if cnt + hold + demand > limit:
				if hold:
					frappe.throw(
						_("{0} is sold out for {1}: {2} of {3} rooms sold and "
						  "{4} held for group blocks until their cutoff.").format(
							self.room_type, d, cnt, rooms, hold),
						title=_("Held for a group"), exc=InventoryRefused)
				if pos["out"]:
					frappe.throw(
						_("{0} is sold out for {1}: {2} of {3} sellable rooms sold "
						  "({4} out of order or blocked).").format(
							self.room_type, d, cnt, rooms, pos["out"]),
						title=_("Overbooking limit"), exc=InventoryRefused)
				frappe.throw(
					_("{0} is sold out for {1}: {2} of {3} rooms sold and "
					  "the sell limit is {4}.").format(
						self.room_type, d, cnt, rooms, limit),
					title=_("Overbooking limit"), exc=InventoryRefused)
			if pos["house_free"] < demand:
				frappe.throw(_("House overbooking limit reached."), exc=InventoryRefused)

	def _check_nightly_capacity(self, dates, requested_by_night, free_units_by_night, restored, group):
		from bisect import bisect_left

		# Serialize bookings of a category, even before a room is assigned.
		# The property lock in validate() is already held; this lock orders
		# category checks. The count below is a locking read so it sees a
		# booking that committed while this one waited.
		frappe.db.get_value("Room Type", self.room_type, "name", for_update=True)
		lock = bool(self.flags.share_operation)
		if lock:
			total = len(frappe.db.get_values("Room", {"room_type": self.room_type}, "name", for_update=True))
		else:
			total = frappe.db.count("Room", {"room_type": self.room_type})
		if not total or self.sellable_unit:
			filters = {"property": self.property, "room_type": self.room_type, "is_active": 1}
			if frappe.db.exists("Sellable Unit", {**filters, "unit_kind": "composite"}):
				total = frappe.db.count("Sellable Unit", filters)
		if not total and requested_by_night is None and not restored:
			return  # setup-time bookings before rooms exist
		virtual_villa = not total and uses_member_rooms(self.property, self.room_type)
		if virtual_villa:
			total = int(bool(entire_place_rooms(self.property, self.room_type)))
		pct = float(frappe.db.get_value(
			"Room Type", self.room_type, "overbooking_pct", for_update=lock) or 0)
		if not pct:
			# db read, not the document cache - enforcement must see the
			# committed value, not a stale cached doc
			pct = float(frappe.db.get_value(
				"Property", self.property, "overbooking_pct", for_update=lock) or 0)
		if requested_by_night is not None:
			pct = 0
		# Grandfather retained nights, except where releasing a pickup restores
		# supply owed to its group. Exclude the old row throughout this edit.
		held, out = {}, {}
		if restored or self._takes_new_inventory():
			from kamra.group_blocks import block_hold_by_night
			held = block_hold_by_night(self.property, self.room_type, dates,
			                           for_group=group, for_update=True, exclude_reservation=self.name,
			                           credit_one_pickup=bool(restored))
			before = self._nights_held_before()
			new_nights = [d for d in dates if d not in before or d in restored]
			if new_nights and self.sellable_unit and free_units_by_night is None:
				from kamra.siu.availability import availability
				units = availability(self.property, room_type=self.room_type, check_in_date=dates[0],
				                     check_out_date=str(add_days(dates[-1], 1)), exclude_reservation=self.name, for_update=True)
				free_units_by_night = {day: sum(u["sellable_per_night"][date_diff(day, dates[0])] for u in units)
				                       for day in new_nights}
			elif new_nights and not virtual_villa and total and free_units_by_night is None:
				out = self._rooms_out_of_sale(new_nights)
		# Count overlapping stays in one locking read, even for multi-year
		# reservations. Same-day stays consume their arrival night.
		bookings = frappe.db.sql(
			"""SELECT name, room, share_group_id, sellable_unit, check_in_date, check_out_date FROM `tabReservation`
			   WHERE room_type = %(rt)s AND name != %(name)s
			     AND status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment')
			     AND check_in_date <= %(last)s
			     AND GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(first)s
			   FOR UPDATE""", {"rt": self.room_type, "name": self.name or "new", "first": dates[0], "last": dates[-1]}, as_dict=True)
		from kamra.shares import inventory_key

		all_changes = [0] * (len(dates) + 1)
		deferred_changes = all_changes.copy()
		own_share_changes = all_changes.copy()
		previous_end = {}
		own_key = inventory_key(self)
		# Merge overlapping intervals for each shared room. Every other booking
		# has its own inventory key, including unassigned and composite stays.
		for row in sorted(bookings, key=lambda r: r.check_in_date):
			key = inventory_key(row)
			start, end = row.check_in_date, row.check_out_date
			left = max(previous_end.get(key, 0), bisect_left(dates, str(start)))
			right = bisect_left(dates, str(end if end > start else add_days(start, 1)))
			if left >= right:
				continue
			previous_end[key] = right
			all_changes[left] += 1
			all_changes[right] -= 1
			if not row.room and not row.sellable_unit:
				deferred_changes[left] += 1
				deferred_changes[right] -= 1
			if key == own_key:
				own_share_changes[left] += 1
				own_share_changes[right] -= 1
		sold = deferred = shared = 0
		for i, d in enumerate(dates):
			sold += all_changes[i]
			deferred += deferred_changes[i]
			shared += own_share_changes[i]
			if shared and d not in restored and requested_by_night is None:
				continue
			cnt = sold
			hold = held.get(d, 0)
			rooms = total - out.get(d, 0)
			if free_units_by_night is not None and d in free_units_by_night:
				# Unit availability already deducted every assigned stay and room block.
				rooms = free_units_by_night[d]
				cnt = deferred
			limit = int(rooms * (1 + pct / 100))
			demand = int(not shared) if requested_by_night is None else requested_by_night[d]
			if cnt + hold + demand > limit:
				if hold:
					frappe.throw(
						_("{0} is sold out for {1}: {2} of {3} rooms sold and "
						  "{4} held for group blocks until their cutoff.").format(
							self.room_type, d, cnt, rooms, hold),
						title=_("Held for a group"), exc=InventoryRefused)
				if out.get(d):
					frappe.throw(
						_("{0} is sold out for {1}: {2} of {3} sellable rooms sold "
						  "({4} out of order or blocked).").format(
							self.room_type, d, cnt, rooms, out[d]),
						title=_("Overbooking limit"), exc=InventoryRefused)
				frappe.throw(
					_("{0} is sold out for {1}: {2} of {3} rooms sold and "
					  "the overbooking allowance ({4}%) is used up.").format(
						self.room_type, d, cnt, rooms, pct),
					title=_("Overbooking limit"), exc=InventoryRefused)

	def _select_composite(self, dates, occupied_unit, positions):
		"""Pin an actual bundle for its entire stay under the property inventory lock."""
		from collections import Counter

		from kamra.rooms import nightly_inventory_position, withheld_rooms
		from kamra.siu.availability import availability
		if self.sellable_unit:
			unit = frappe.db.get_value("Sellable Unit", self.sellable_unit, ["unit_kind", "is_active"],
			                           as_dict=True, for_update=True)
			if not unit or (unit.unit_kind in ("composite", "whole_property") and not unit.is_active):
				frappe.throw(_("Room unavailable"), exc=InventoryRefused)
			if unit.unit_kind != "composite":
				return
		else:
			# Mixed categories can also be sold without selecting a bundle.
			filters = {"property": self.property, "room_type": self.room_type}
			if self.room or frappe.db.get_value("Room", filters, "name", for_update=True):
				return
			if not frappe.db.get_value("Sellable Unit", {**filters, "unit_kind": "composite"}, "name", for_update=True):
				return
		from frappe.utils import add_days
		candidates = availability(self.property, room_type=self.room_type, siu=self.sellable_unit,
			check_in_date=dates[0], check_out_date=add_days(dates[-1], 1),
			exclude_reservation=self.name, for_update=True, occupied_unit=occupied_unit,
			excluded_rooms={name for _, name in withheld_rooms(self.property, for_update=True)})
		nightly = [(p["packing"], max(0, p["limit"] - p["sold"] - p["hold"] - 1))
		          for p in positions.values() if p["packing"]]
		fallback = None
		budgets = {}
		for unit in candidates:
			if self.sellable_unit and not unit["sellable"]:
				frappe.throw(_("Room unavailable"), exc=InventoryRefused)
			if unit["unit_kind"] != "composite" or not unit["sellable"]:
				continue
			members = {r["name"] for r in unit["rooms"]}
			if self.room and self.room not in members:
				continue
			if any(not packing.fits(0, members) for packing, _ in nightly):
				continue
			counts = Counter(frappe.db.get_values("Room", {"name": ("in", members)}, "room_type",
			                                      pluck=True, for_update=True))
			for rt in counts:
				if rt not in budgets:
					positions = nightly_inventory_position(self.property, rt, dates, exclude=self.name,
						group=self.group_booking if rt == self.room_type else None,
						for_update=True, for_distribution=True).values()
					budgets[rt] = (min(p["member_free"] for p in positions),
					               min(p["house_free"] for p in positions))
			if any(budgets[rt][0] < n or budgets[rt][1] < len(members) for rt, n in counts.items()):
				continue
			# Prefer a placement that leaves the other advertised suites
			# available on every night. A multi-night stay can still fit
			# even if different placements maximize different nights.
			if self.sellable_unit or all(not left or packing.fits(left, members) for packing, left in nightly):
				self.sellable_unit = unit["siu"]
				return
			fallback = fallback or unit["siu"]
		if fallback:
			self.sellable_unit = fallback
			return
		frappe.throw(_("House overbooking limit reached."), exc=InventoryRefused)

	def _nights_held_before(self) -> set[str]:
		"""Retained nights keep their original inventory unless a group hold is restored."""
		from kamra.group_blocks import group_nights
		from kamra.reservation_state import holds_inventory
		old = None if self.is_new() else self.get_doc_before_save()
		if not old or old.room_type != self.room_type or not holds_inventory(old.status):
			return set()
		return set(group_nights(old.check_in_date, old.check_out_date))

	def _rooms_out_of_sale(self, dates: list[str]) -> dict[str, int]:
		"""Rooms of this type that can't be sold on each night: Out of Order,
		or held by an active Room Block. A stay already sitting in one of
		those rooms is still counted as sold, so this can over-count by one
		for a guest in house in a room marked Out of Order mid-stay; that
		errs on refusing a booking, never on overbooking."""
		rooms = frappe.get_all("Room", filters={"room_type": self.room_type},
		                       fields=["name", "housekeeping_status"])
		ooo = {r.name for r in rooms if r.housekeeping_status == "Out of Order"}
		blocks = frappe.get_all("Room Block", filters={
			"room": ("in", [r.name for r in rooms]),
			"block_status": "Active",
			"from_date": ("<=", dates[-1]), "to_date": (">", dates[0])},
			fields=["room", "from_date", "to_date"])
		# a block holds its nights [from_date, to_date)
		return {d: len(ooo | {b.room for b in blocks
		                      if str(b.from_date) <= d < str(b.to_date)})
		        for d in dates}

	def _takes_new_inventory(self) -> bool:
		"""True when this save starts holding rooms it did not hold before:
		a new live booking, one entering a live status, or a change of
		dates, room type, or group pickup."""
		from kamra.reservation_state import holds_inventory
		if self.is_new():
			return True
		old = self.get_doc_before_save()
		if not old or not holds_inventory(old.status):
			return True
		if old.status == "Checked In" and self.status == "Confirmed" and self.sellable_unit:
			return True
		if self.sellable_unit and (self.room != old.room or (self.status == "Checked In" and old.status != self.status)):
			return True
		return old.sellable_unit != self.sellable_unit or (str(old.check_in_date), str(old.check_out_date), old.room_type, old.group_booking or None) \
			!= (str(self.check_in_date), str(self.check_out_date), self.room_type, self.group_booking or None)

	def load_from_db(self):
		# A locking read may be followed by a save (including external callers).
		# Take the inventory lock before Frappe locks this row or its children.
		if self.flags.for_update:
			lock_property_for_inventory(frappe.db.get_value("Reservation", self.name, "property"))
		return super().load_from_db()

	def validate(self):
		# A ledger path that saves the booking sets flags.kamra_ledger_advance;
		# Frappe never fills doc.flags from a client payload.
		if self.is_new():
			self.legacy_advance_basis = None
			moved = flt(self.advance_paid) != 0
		else:
			before = self.get_doc_before_save()
			if before:
				self.legacy_advance_basis = before.get("legacy_advance_basis")
			moved = bool(before) and flt(before.advance_paid) != flt(self.advance_paid)
		if moved and not self.flags.get("kamra_ledger_advance"):
			from kamra.api import AdvancePaidIsLedgerOwned
			frappe.throw(_("Advance paid follows the payments on the folio; take a payment or refund there."),
			             AdvancePaidIsLedgerOwned)
		if self.meal_plan and (self.is_new() or self.has_value_changed("meal_plan") or self.has_value_changed("property")):
			if frappe.db.get_value("Meal Plan", self.meal_plan, "property") != self.property:
				frappe.throw(_("Choose a Meal Plan belonging to this property."))
		self.validate_in_house_room_change()
		self.validate_room_move_audit()
		self.guard_discount_inputs()
		self.guard_locked_nights()
		self.guard_fixed_charges()
		# Channel review flag and reason are owned by channel_manager (db_set)
		# and cleared only through clear_channel_review (role check + audit log).
		# Any insert with them set or save that changes them is refused.
		prev_doc = None if self.is_new() else self.get_doc_before_save()
		self.audit_status_history = prev_doc.get("audit_status_history") if prev_doc else None
		if not prev_doc or self.status != prev_doc.status:
			from kamra.business_date import get_business_date
			from kamra.reservation_state import audit_status_change
			self.audit_status_history = audit_status_change(self.audit_status_history, get_business_date(self.property),
			                                               prev_doc.status if prev_doc else None, self.status)
		self.audit_pax_history = prev_doc.audit_pax_history if prev_doc else None
		if prev_doc and (prev_doc.adults, prev_doc.children) != (self.adults, self.children):
			from kamra.business_date import get_business_date
			from kamra.reservation_state import audit_status_change
			self.audit_pax_history = audit_status_change(self.audit_pax_history, get_business_date(self.property),
			                                            [prev_doc.adults, prev_doc.children], [self.adults, self.children])
		# Arrival owns this snapshot, including during ordinary Desk/REST edits.
		self.set("occupied_members", prev_doc.get("occupied_members") if prev_doc else [])
		if prev_doc and prev_doc.status == "Checked In" and self.status == "Confirmed":
			self.set("occupied_members", [])
		if not self.flags.record_relocation:
			for field in ("walked", "relocated_property", "relocation_reason", "relocation_cost_minor",
			              "relocation_currency", "relocation_recovery_reference"):
				if (self.get(field) or None) != ((prev_doc.get(field) or None) if prev_doc else None):
					frappe.throw(_("Record relocations through the walk reservation action."))
		if prev_doc and prev_doc.get("precheckin_terms_version"):
			evidence = ("precheckin_on", "precheckin_consent_ip", "precheckin_consent",
			            "precheckin_signature", "precheckin_terms_version")
			if any(str(self.get(key) or "") != str(prev_doc.get(key) or "") for key in evidence):
				frappe.throw(_("Online registration evidence cannot be changed."))
		prev_review = 0 if not prev_doc else cint(prev_doc.get("channel_review_needed"))
		prev_reason = "" if not prev_doc else (prev_doc.get("channel_review_reason") or "")
		if cint(self.get("channel_review_needed")) != prev_review or (self.get("channel_review_reason") or "") != prev_reason:
			frappe.throw(
				_("Channel review status can only be cleared via the review action."),
				frappe.PermissionError,
			)
		# Before any other inventory lock, so villa vs room and category
		# capacity take this row in the same order as booking and accept.
		if self.property:
			lock_property_for_inventory(self.property)
		self._sync_ota_live_key()
		if self.get("booked_check_out_date") and getdate(self.check_out_date) \
				>= getdate(self.booked_check_out_date):
			# extended back to (or past) the booked date: no longer leaving early
			self.booked_check_out_date = None
			self.early_departure_reason = None
		self.validate_dates()
		self._check_out_only_through_check_out()
		self.validate_past_check_in()
		self.nights = date_diff(self.check_out_date, self.check_in_date)
		self.validate_minimum_nights()
		self.validate_status_transition()
		from kamra.precheckin_links import REVOKED_STATUSES
		if self.status in REVOKED_STATUSES:
			self.precheckin_token = None
			self.precheckin_token_expires_at = None
		self.validate_blacklist()
		self.validate_occupancy()
		self.default_occupant_nationality()
		from kamra.shares import validate_reservation
		validate_reservation(self)
		self.validate_room_belongs_to_type()
		self.validate_no_overlap()
		self.validate_itinerary_leg()
		self.validate_room_vacant()
		self.validate_villa_lockout()
		self.validate_room_serviceability()
		self.validate_type_capacity()
		self.validate_cancellation_path()
		self.validate_rate_plan()
		self.validate_meal_plan_policy()
		from kamra.restrictions import assert_stay_allowed
		assert_stay_allowed(self)
		self.capture_contract_tariff()
		self.guard_agreed_rate()
		self.keep_hand_set_nights()
		self.apply_pricing()
		self.govern_rate_category()
		self.validate_check_in_path()
		self.govern_discount()
		self.guard_rate_plan()
		from kamra import stay_window
		stay_window.guard(self)
		self.stamp_room_assignment()
		if self.status == "Checked In" and (not prev_doc or prev_doc.status == "Confirmed"):
			if not self.room or self._composite_members(for_update=True):
				self._record_arrival_rooms()

	def _record_arrival_rooms(self):
		# A block may have been created since confirmation. Check every physical
		# member under the inventory lock, including on the single night of a day-use stay.
		members = self._occupied_rooms(checking_in=False, for_update=True)
		if members:
			blocked = frappe.db.get_value("Room Block", {
				"property": self.property, "room": ("in", members), "block_status": "Active",
				"from_date": ("<", add_days(self.check_in_date, max(1, self.nights))),
				"to_date": (">", self.check_in_date),
			}, "room", for_update=True)
			if blocked:
				frappe.throw(_("Room {0} has an active block during this stay.").format(blocked),
				             title=_("Room unavailable"), exc=InventoryRefused)
		self.set("occupied_members", [{"room": room} for room in self._occupied_rooms(for_update=True)])

	def validate_check_in_path(self):
		if self.status != "Checked In" or self.flags.get("kamra_check_in") or self.flags.get("carried_forward"):
			return
		previous = self.get_doc_before_save()
		if previous and previous.status in ("Checked In", "Checked Out"):
			return
		from kamra.checkin import assert_arrival_date_ready, assert_room_ready, early_checkin_fee
		if not (self.flags.get("ignore_validate") or self.flags.get("allow_past_check_in")):
			assert_arrival_date_ready(self)
			assert_room_ready(self, self.room)
		if early_checkin_fee(self, checking_in=True)["amount"]:
			frappe.throw(_("Use guided check-in when an early check-in fee applies."))

	def validate_in_house_room_change(self):
		previous = self.get_doc_before_save()
		if (previous and previous.status == "Checked In"
				and (self.room, self.room_type) != (previous.room, previous.room_type)
				and not (self.flags.get("kamra_room_move") or self.flags.get("kamra_swap_reservation"))):
			frappe.throw(_("Use Move Room to change a checked-in reservation's room."))

	def validate_room_move_audit(self):
		previous = None if self.is_new() else self.get_doc_before_save()
		original = previous.get("original_room_type") if previous else None
		if original or not self.flags.get("kamra_room_move_audit"):
			self.original_room_type = original or (previous.room_type if previous else self.room_type)
		if not self.flags.get("kamra_room_move_audit"):
			for key in ("room_type_to_charge", "room_move_rate_cutoff", "room_move_night_types", "upgrade_type",
			            "upgrade_reason", "upgrade_approved_by", "early_checkin_waived_reason"):
				self.set(key, (previous.get(key) if previous else None)
				         or ("None" if key == "upgrade_type" else None))

	def guard_rate_plan(self):
		"""An existing stay's rate plan changes only through the governed path
		(amend_stay, which previews and confirms the new price and checks any
		comp or discount sign-off), the channel manager's foreign-contract
		stamp/clear (flags.kamra_channel_tariff), or a channel-manager /
		import writer (night_rates_writer). Frappe never fills doc.flags from
		a REST payload, so a plain save or frappe.client.set_value on
		rate_plan is refused. Runs after govern_discount so a plan refusing a
		discount still raises its ValidationError."""
		if (self.is_new()
				or self.flags.get("kamra_rate_plan_change")
				or self.flags.get("kamra_channel_tariff")
				or self.night_rates_writer()):
			return
		old = self.get_doc_before_save()
		if old and (old.get("rate_plan") or "") != (self.get("rate_plan") or ""):
			frappe.throw(
				_("A stay's rate plan changes only through Amend stay, which shows "
				  "the new price and checks any required sign-off."),
				frappe.PermissionError, title=_("Rate plan"))

	def default_occupant_nationality(self):
		"""An occupant added without a nationality takes the property
		country's own (the pack's DEFAULT_NATIONALITY), never a fixed one.
		Rows already on file, and a nationality the desk typed, are kept."""
		new_rows = [o for o in self.get("occupants") or []
		            if o.is_new() and not (o.nationality or "").strip()]
		if not new_rows or not self.property:
			return
		from kamra.localization import default_nationality, pack_for
		nationality = default_nationality(pack_for(self.property))
		for o in new_rows:
			o.nationality = nationality or None

	def _physical_rooms(self):
		if self.occupied_members:
			return sorted(m.room for m in self.occupied_members)
		rooms = {self.room} if self.room else set()
		if self.sellable_unit:
			rooms.update(frappe.get_all("Sellable Unit Room", {"parent": self.sellable_unit}, pluck="room"))
		return sorted(rooms)

	def validate_room_serviceability(self):
		"""Check every room being handed over, including the other side of a connecting unit."""
		from kamra.reservation_state import holds_inventory
		if not holds_inventory(self.status) or not (self.room or self.sellable_unit):
			return
		before = self.get_doc_before_save()
		if (before and before.status == "Checked In" and before.room == self.room
				and before.sellable_unit == self.sellable_unit):
			return
		rooms = self._physical_rooms()
		unavailable = frappe.db.get_value("Room", {"name": ("in", rooms),
		                                  "housekeeping_status": ("in", ("Out of Order", "Out of Service"))},
		                                  ["room_number", "housekeeping_status"], for_update=True)
		if unavailable:
			number, status = unavailable
			frappe.throw(_("Room {0} is currently {1} and cannot be assigned.").format(number, _(status)),
			             title=_("Room unavailable"))
		if self.sellable_unit:
			end = max(getdate(self.check_out_date), getdate(add_days(self.check_in_date, 1)))
			blocked = frappe.db.get_value("Room Block", {"room": ("in", rooms), "block_status": "Active",
			                              "from_date": ("<", end), "to_date": (">", self.check_in_date)}, "room", for_update=True)
			if blocked:
				frappe.throw(_("Room {0} is blocked for the selected dates.").format(blocked),
				             title=_("Room unavailable"))

	def stamp_room_assignment(self):
		"""Who put the guest in this room, and when. Every writer that
		changes the room (booking, allocator, check-in, room move, upgrade)
		goes through this save, so the record follows the room: a later move
		is stamped with whoever made it."""
		old = None if self.is_new() else self.get_doc_before_save()
		if self.room and self.room != (old.room if old else None):
			self.room_assigned_by = frappe.session.user
			self.room_assigned_at = now_datetime()

	def validate_meal_plan_policy(self):
		"""Preserve booked terms when a later policy change is unrelated to this save."""
		if not self.property or not self.rate_plan or self.status in ("Cancelled", "No Show", "Checked Out"):
			return
		if self.is_new():
			if self.flags.get("kamra_migration_import"):
				return
		elif not (self.has_value_changed("rate_plan") or self.has_value_changed("meal_plan")):
			return
		from kamra.rate_plan_eligibility import resolve_plan_meal_plan

		self.meal_plan = resolve_plan_meal_plan(self.property, self.rate_plan, self.meal_plan, strict=True)

	def validate_rate_plan(self):
		"""Enforce property-level rate_plan_required and rate-plan ownership/status
		on every write path (including direct DocType and REST POST/PUT).

		Legacy reservations saved before rate_plan_required was enabled keep
		their blank rate_plan when edited without changing it (never repriced);
		new stays without a plan, clearing an existing stay's rate_plan, or
		assigning a foreign-property or disabled rate_plan are refused."""
		if not self.property:
			return
		from kamra.pricing import billable_children, resolve_booking_rate_plan
		from kamra.rates import effective_rate_plan_required

		enforce = effective_rate_plan_required(self.property)
		new_plan = (self.get("rate_plan") or "").strip() or None
		if self.is_new():
			if not new_plan and self.flags.get("kamra_migration_import"):
				return
			has_agreed = bool(self.group_booking and flt(self.agreed_rate) > 0)
			check_avail = (
				bool(cint(self.get("auto_price")))
				and not has_agreed
				and not self.flags.get("kamra_channel_tariff")
			)
			resolved = resolve_booking_rate_plan(
				self.property,
				self.room_type,
				self.check_in_date,
				self.check_out_date,
				rate_plan=new_plan,
				company=self.get("company"),
				group_booking=self.get("group_booking"), travel_agent=self.get("travel_agent"),
				reservation=None,
				adults=int(self.adults or 2),
				children=billable_children(self),
				extra_beds=cint(self.get("extra_beds") or 0),
				check_availability=check_avail,
				check_stay_type=not self.flags.kamra_ota_restriction_override and self.status not in ("Cancelled", "No Show", "Checked Out"),
				required=enforce,
			)
			if resolved:
				self.rate_plan = resolved
			return

		old = self.get_doc_before_save()
		old_plan = ((old.get("rate_plan") or "").strip() or None) if old else None
		if new_plan == old_plan:
			return
		if old_plan and not new_plan:
			if enforce:
				frappe.throw(
					_("A rate plan is required for this property and cannot be cleared from an existing reservation.")
				)
			return
		if new_plan:
			check_avail = (
				bool(cint(self.get("auto_price")))
				and not self.flags.get("kamra_channel_tariff")
			)
			resolve_booking_rate_plan(
				self.property,
				self.room_type,
				self.check_in_date,
				self.check_out_date,
				rate_plan=new_plan,
				company=self.get("company"),
				group_booking=self.get("group_booking"), travel_agent=self.get("travel_agent"),
				reservation=self.get("name"),
				adults=int(self.adults or 2),
				children=billable_children(self),
				extra_beds=cint(self.get("extra_beds") or 0),
				check_availability=check_avail,
				check_stay_type=not self.flags.kamra_ota_restriction_override and self.status not in ("Cancelled", "No Show", "Checked Out"),
				required=enforce,
			)

	def keeps_employee_benefit(self, old, rows) -> bool:
		"""Whether the existing employee-benefit sign-off covers this stay and its nightly rates."""
		def dated_rates(nights):
			return [(getdate(n.get("stay_date")), n.get("rate")) for n in nights]

		return (
			bool(old.get("staff_beneficiary"))
			and all(getdate(self.get(k)) == getdate(old.get(k)) for k in ("check_in_date", "check_out_date"))
			and all(self.get(k) == old.get(k) for k in ("adults", "children", "room_type", "staff_beneficiary"))
			and dated_rates(rows) == dated_rates(old.night_rates)
		)

	def govern_rate_category(self, old=None):
		"""The stay's rate category is its plan's when the stay is put on the
		plan (booked, or moved to it), and stays as it was booked: a plan's
		category changed later re-classifies no stay (OPERA: a rate code
		change reaches no reservation already booked; End of Day statistics
		stay as the night closed). Only putting the stay on a plan writes it,
		so a save that keeps the plan and writes the category (a REST PUT) is
		refused.

		A stay booked on a plan whose category needs a sign-off (OPERA's
		Complimentary and House Use), or moved to one, is signed off by
		another supervisor with their PIN (OPERA's comp authorizer;
		kamra.api.comp_rate_governance). The governed writers (create_booking,
		walk_in, amend_stay) hand it over in flags.kamra_comp_supervisor
		({user, pin}), else the discount's flags.kamra_discount_supervisor:
		one manager whose roles cover both signs both. Frappe never fills
		doc.flags from a REST payload, so a plain save or PUT that puts a stay
		on such a plan is refused. An employee-benefit stay needs fresh
		approval if its benefit changes. The approver is logged by on_update."""
		from kamra.room_statistics import category_rules, rate_category
		from kamra.staff_benefits import record_room_benefit, release_room_benefit
		if old is None and not self.is_new():
			old = self.get_doc_before_save()
		if old is not None and (old.get("rate_plan") or "") == (self.get("rate_plan") or ""):
			if (self.get("rate_category") or "") != (old.get("rate_category") or ""):
				frappe.throw(_("A stay's rate category is its rate plan's when it was booked. It "
				               "changes only when the stay moves to another plan."),
				             frappe.PermissionError, title=_("Rate category"))
			if self.rate_category not in category_rules(self.property).require_employee_beneficiary:
				release_room_benefit(self, old)
				self.staff_beneficiary = None
				self.staff_benefit_amount = 0
				return
			if self.keeps_employee_benefit(old, self.night_rates):
				self.staff_benefit_amount = old.get("staff_benefit_amount")
				return
		else:
			self.rate_category = rate_category(self.property, self.get("rate_plan"))
		if self.rate_category in category_rules(self.property).require_employee_beneficiary:
			record_room_benefit(self, old)
		else:
			release_room_benefit(self, old)
			self.staff_benefit_amount = 0
			self.staff_beneficiary = None
		if not self.get("rate_plan"):
			return
		from kamra.api import comp_rate_governance
		sign = (self.flags.get("kamra_comp_supervisor")
		        or self.flags.get("kamra_discount_supervisor") or {})
		gov = comp_rate_governance(self.property, self.rate_plan, check=True, booked_category=self.rate_category, reservation=self,
		                           staff_beneficiary=self.get("staff_beneficiary"),
		                           supervisor_user=sign.get("user"),
		                           supervisor_pin=sign.get("pin"))
		if gov.get("approver") or gov["approval_waived_by_policy"]:
			self.flags.kamra_comp_governance = gov

	def log_comp_sign_off(self):
		"""Write pending discount waivers and the rate category audit after the stay has a name. The approver stays in
		flags.kamra_comp_approver for the action's own row (amend_stay)."""
		from kamra.approval_policy import record_waiver
		discount = self.flags.get("kamra_discount_governance") or {}
		for decision, details in discount.pop("_pending_waivers", ()):
			record_waiver(decision, property=self.property, action="reservation_discount",
				reference_doctype="Reservation", reference_name=self.name, **details)
		gov = self.flags.pop("kamra_comp_governance", None)
		if not gov:
			return
		self.flags.kamra_comp_approver = gov["approver"]
		if gov["approval_waived_by_policy"]:
			g = self.flags.pop("kamra_comp_waiver")
			record_waiver(g, property=self.property, action="comp_rate_sign_off",
				reference_doctype="Reservation", reference_name=self.name, reason_code=self.rate_category,
				reason=self.rate_plan, after={"approver": gov["approver"]})
		from kamra.savings import log_action
		action = "comp_rate_sign_off" if gov["approver"] else "rate_category_assignment"
		log_action(action, "Reservation", self.name, self.property,
		           rationale=f"{gov['rate_category']} rate plan {self.rate_plan}: "
		                     f"{gov['approver'] or gov['policy_state'] or 'category sign-off disabled'}",
		           approver=gov["approver"], after_snapshot={"policy_state": gov["policy_state"]})

	def sync_agreed_fields(self):
		"""Derive read-only agreed_* fields strictly from the authoritative contract_tariff snapshot."""
		from kamra.fixed_rate import stamp_agreed_fields
		raw = self.get("contract_tariff")
		if isinstance(raw, str):
			try:
				snap = frappe.parse_json(raw)
			except Exception:
				snap = None
		else:
			snap = raw
		terms = None
		if isinstance(snap, dict):
			terms = snap.get("agreed_override") or snap.get("desk_agreed") or None
		stamp_agreed_fields(self, terms)

	def capture_contract_tariff(self):
		"""Freeze the read resolver's reference at booking, not on later reads.
		The one exception is a contract locked at check-in, whose exchange
		rate check-in has just converted again (pricing.relock_contract_fx_at_check_in;
		kamra_fx_checkin_relock is the tariff resolver's flag for a stay it priced).
		An OTA booking in its rate plan's currency brings its own snapshot, the
		OTA's price converted at booking (kamra_channel_tariff, channel_manager).
		New dates price the nights the contract never priced (reprice_contract_nights)."""
		self._capture_contract_tariff()
		self.sync_agreed_fields()

	def _capture_contract_tariff(self):
		if self.flags.get("kamra_channel_tariff"):
			return
		if not self.is_new():
			if (self.flags.get("kamra_contract_relocked") or self.flags.get("kamra_fx_checkin_relock")
					or self.flags.get("kamra_restore_contract_rate")):
				return
			previous = self.get_doc_before_save()
			prev_snap = previous.get("contract_tariff") if previous else None
			if self.flags.get("kamra_agreed_rate_override"):
				cur_snap = frappe.parse_json(self.contract_tariff) if isinstance(self.contract_tariff, str) else self.contract_tariff
				prev_parsed = frappe.parse_json(prev_snap) if isinstance(prev_snap, str) else (prev_snap or {})
				if isinstance(cur_snap, dict) and "agreed_override" in cur_snap and isinstance(prev_parsed, dict):
					base = {k: v for k, v in prev_parsed.items() if k != "desk_agreed"}
					self.contract_tariff = {**base, "agreed_override": cur_snap["agreed_override"]}
					return
			desk_update = self.flags.get("kamra_desk_agreed_update")
			if isinstance(desk_update, dict):
				prev_parsed = frappe.parse_json(prev_snap) if isinstance(prev_snap, str) else (prev_snap or {})
				if not isinstance(prev_parsed, dict):
					prev_parsed = {}
				if desk_update.get("clear"):
					cleaned = {k: v for k, v in prev_parsed.items() if k != "desk_agreed"}
					self.contract_tariff = cleaned or None
				elif isinstance(desk_update.get("terms"), dict):
					base = {k: v for k, v in prev_parsed.items() if k != "agreed_override"}
					self.contract_tariff = {**base, "desk_agreed": desk_update["terms"]}
				if previous:
					self.reprice_contract_nights(previous.get("check_in_date"), previous.get("check_out_date"),
						booked_agreed_rate=previous.get("agreed_rate"))
				return
			self.contract_tariff = prev_snap
			if previous:
				self.reprice_contract_nights(previous.get("check_in_date"), previous.get("check_out_date"),
					booked_agreed_rate=previous.get("agreed_rate"))
			return
		self.contract_tariff = None
		if not cint(self.auto_price) or (self.group_booking and flt(self.agreed_rate) > 0):
			return  # external or block totals already set the room price
		from kamra.pricing import billable_children, contract_rate
		resolved = contract_rate(self.property, self.room_type, self.rate_plan, self.check_in_date,
			self.check_out_date, self.adults, billable_children(self), self.get("extra_beds"), company=self.get("company"),
			group_booking=self.get("group_booking"), reservation=None)
		if not resolved:
			return
		agreed_rate, tariff = resolved
		# A site's Before Validate writer may already have set the rate. Refuse
		# a disagreement rather than store a reference to a different price.
		if flt(self.agreed_rate) and flt(self.agreed_rate) != agreed_rate:
			frappe.throw(_("The contract rate changed. Refresh the quote before booking."))
		self.agreed_rate = agreed_rate
		# Freeze the booked pricing company at the top level of contract_tariff
		# (keeping contract_tariff["tariff"] unchanged) so change_stay_company
		# keeps the booked rate across later date extensions (OPERA Linked Profiles).
		self.contract_tariff = {
			"tariff": tariff,
			"agreed_rate": agreed_rate,
			"company": self.get("company") or None,
		}

	def reprice_contract_nights(self, booked_check_in, booked_check_out, booked_agreed_rate=None):
		"""The contract for the stay's new dates, from the ones it was priced
		for (pricing.contract_tariff_for_new_dates): an added night is
		resolved at its own tariff, or the new dates are refused; the save and
		the amendment previews both run it, so they agree."""
		from kamra.pricing import contract_tariff_for_new_dates
		snapshot = contract_tariff_for_new_dates(self, booked_check_in, booked_check_out,
			booked_agreed_rate=booked_agreed_rate)
		if snapshot is not None:
			self.contract_tariff = snapshot
			if snapshot.get("agreed_rate") is not None:
				self.agreed_rate = snapshot["agreed_rate"]
				self.flags.kamra_contract_repriced = True

	def validate_minimum_nights(self):
		"""Property.minimum_nights is a hard floor for overnight stays."""
		if self.status in ("Cancelled", "No Show", "Checked Out", "Inquiry", "Quoted"):
			return
		# day-use is nights == 0; min nights applies to overnight only
		nights = date_diff(self.check_out_date, self.check_in_date)
		if nights <= 0:
			return
		min_n = cint(frappe.db.get_value(
			"Property", self.property, "minimum_nights") or 1)
		if min_n > 1 and nights < min_n:
			frappe.throw(
				_("This property requires a stay of at least {0} nights.").format(
					min_n),
				title=_("Minimum stay"),
			)

		# Peak dates can ask for longer than the property's own floor - a
		# two-night minimum over New Year, say - and the rule lives on the
		# Season that already prices those nights.
		from kamra.pricing import billing_room_type, nightly_billing_room_types, stay_season_rules

		rules = stay_season_rules(self.property, self.check_in_date,
		                          self.check_out_date, billing_room_type(self),
		                          billing_types_by_date=nightly_billing_room_types(self) if self.get("room_move_rate_cutoff") else None)
		if rules["minimum_nights"] > nights:
			frappe.throw(
				_("{0} needs a stay of at least {1} nights.").format(
					rules["season"] or _("These dates"),
					rules["minimum_nights"]),
				title=_("Minimum stay"),
			)


	def validate_status_transition(self):
		if self.is_new():
			return
		old = self.get_doc_before_save()
		if not old:
			return
		from kamra.reservation_state import assert_transition
		assert_transition(old.status, self.status)
	def validate_cancellation_path(self):
		"""Cancellations must go through cancel_reservation so the
		property's cancellation policy is applied (or knowingly waived) —
		flipping the status field would silently skip the fee."""
		if self.is_new() or frappe.flags.kamra_cancelling:
			return
		old = self.get_doc_before_save()
		if old and old.status != "Cancelled" and self.status == "Cancelled":
			frappe.throw(_(
				"Use the Cancel action (or the cancel_reservation API) so "
				"the cancellation policy is applied."))

	def validate_occupancy(self):
		"""A room only sleeps so many. Checked when the party or room type
		changes — legacy over-capacity stays can still check out."""
		if not self.room_type:
			return
		old = None if self.is_new() else self.get_doc_before_save()
		if old and (
			cint(old.adults), cint(old.children), cint(old.get("over_capacity_guests")),
			cint(old.get("infants")), old.room_type,
		) == (cint(self.adults), cint(self.children),
		      cint(self.get("over_capacity_guests")), cint(self.get("infants")),
		      self.room_type):
			return
		adults = cint(self.adults)
		# infants stay free and sleep with their parents - they take no bed
		children = max(0, cint(self.children) - cint(self.get("infants")))
		extra = max(0, cint(self.get("over_capacity_guests")))
		if adults < 1:
			frappe.throw(_("A stay needs at least one adult."),
				title=_("Room capacity"))
		cap = frappe.db.get_value(
			"Room Type", self.room_type,
			["adults_capacity", "children_capacity", "room_type_name",
			 "max_extra_beds", "max_total_occupants"],
			as_dict=True,
		) or frappe._dict()
		cap_a, cap_c = cint(cap.adults_capacity), cint(cap.children_capacity)

		# A room can take a few more than it sleeps comfortably, by
		# arrangement - a family with one more child, a group happy to share.
		# The desk books them as extra guests on top of a full room; older
		# bookings and API callers may still count them inside adults or
		# children (with over_capacity_guests then naming those same people,
		# so the two are never added). Either way it is a decision someone
		# signs their name to, so it needs a reason and stops at the extra
		# beds the room type allows.
		from kamra.pricing import capacity_overflow
		above, beds = capacity_overflow(cap, adults, children, extra)
		stated = (self.get("over_capacity_reason") or "").strip()
		allowance = beds if stated else 0
		if beds and above and not stated:
			frappe.throw(_(
				"{0} sleeps {1}. Up to {2} more can be booked by arrangement "
				"- give a reason on the booking to record who agreed it."
			).format(cap.room_type_name or self.room_type, cap_a, beds),
				title=_("Over room capacity"))

		over = []
		if above > allowance:
			if extra:
				over.append(_("{0} extra guests (max {1})").format(above, allowance))
			if cap_a and adults > cap_a + allowance:
				over.append(_("{0} adults (max {1})").format(
					adults, cap_a + allowance))
			if cap_c and children > cap_c + allowance:
				over.append(_("{0} children (max {1})").format(
					children, cap_c + allowance))
			if not over:
				over.append(_("{0} guests above what it sleeps (max {1})").format(
					above, allowance))
		if over:
			frappe.throw(_(
				"{0} can't sleep {1}. Reduce the party, pick a bigger room "
				"type, or book additional rooms — use a Group Booking for "
				"large parties."
			).format(cap.room_type_name or self.room_type, " {} ".format(_("and")).join(over)),
				title=_("Over room capacity"))

	def validate_dates(self):
		diff = date_diff(self.check_out_date, self.check_in_date)
		if diff < 0:
			frappe.throw(_("Check-out cannot be before check-in."))
		self.is_day_use = int(diff == 0)
		if self.status in ("Cancelled", "No Show", "Checked Out") or self.flags.kamra_ota_restriction_override:
			return
		if self.is_new() or any(self.has_value_changed(k) for k in ("rate_plan", "check_in_date", "check_out_date")):
			from kamra.rate_plan_eligibility import assert_plan_sells_stay
			assert_plan_sells_stay(self.property, self.rate_plan, self.check_in_date, self.check_out_date)

	def validate_past_check_in(self):
		"""Check-in cannot be before calendar today for sellable stays.

		- New bookings with a past check-in are rejected.
		- Edits that *change* check-in to a past date are rejected (so desk
		  cannot quietly backdate Confirmed / Held / Checked In stays).
		- Saving an in-house stay without changing dates stays allowed —
		  arrival already happened, the nights are historical.
		- Cancelled / No Show are exempt (not inventoriable).
		- Walk-in catch-up, seeding, and imports set flags.allow_past_check_in
		  (or ignore_validate on history import).
		"""
		if self.flags.get("allow_past_check_in"):
			return
		if self.status in ("Cancelled", "No Show"):
			return
		if date_diff(today(), self.check_in_date) <= 0:
			return
		if not self.is_new():
			old = self.get_doc_before_save()
			if old and date_diff(old.check_in_date, self.check_in_date) == 0:
				return
		frappe.throw(
			_("Check-in {0} has already passed. Pick today or a later date.")
			.format(formatdate(self.check_in_date)),
			title=_("Check-in date is in the past"),
		)

	def validate_blacklist(self):
		if not self.guest or not self.is_new():
			return
		# a Hotel Admin confirmed this one guest, with a reason (api._blacklist_gate)
		if frappe.flags.get("kamra_blacklist_override") == self.guest:
			return
		flagged, reason = frappe.db.get_value(
			"Guest", self.guest, ["blacklisted", "blacklist_reason"]
		) or (0, None)
		if flagged:
			if self.source == "Website":
				# The Guest record retains the reason for authorised staff.
				raise PublicBookingRefused(_("Unable to complete the online reservation. Please contact the property."))
			frappe.throw(
				_("Guest {0} is blacklisted{1}. Remove the flag on the guest "
				  "profile to book.").format(
					self.guest_name or self.guest,
					f" — {reason}" if reason else "",
				),
				title=_("Blacklisted guest"),
			)

	def quote_inputs(self) -> dict:
		"""What the pricing engine needs to price this stay as it stands."""
		voucher_code = None
		if self.voucher:
			voucher_code = frappe.db.get_value(
				"Discount Voucher", self.voucher, "voucher_code"
			)
		# Deduct free children under free_child_age from billing
		from kamra.pricing import billable_children, billing_room_type
		charged_children = billable_children(self)
		inputs = {
			"property": self.property,
			"room_type": billing_room_type(self),
			"check_in_date": str(self.check_in_date),
			"check_out_date": str(self.check_out_date),
			"adults": int(self.adults or 0),
			"children": charged_children,
			"meal_plan": self.meal_plan or None,
			"rate_plan": self.rate_plan or None,
			"voucher_code": voucher_code,
			"over_capacity_charge": float(self.get("over_capacity_charge") or 0),
		}
		# only when there are pets, so the rate-lock key of every booking
		# made before pets existed stays the same and nothing re-prices
		if cint(self.get("pets")) > 0:
			inputs["pets"] = cint(self.get("pets"))
		# same rule: only when set, so existing rate-lock keys stay put
		if flt(self.get("agreed_rate")) > 0:
			inputs["agreed_rate"] = flt(self.get("agreed_rate"))
			# a contract over a tariff change: each night's own rate, only
			# then - a one-rate contract keeps its rate-lock key
			from kamra.pricing import contract_night_rates
			nights = contract_night_rates(self)
			if nights:
				inputs["agreed_nights"] = nights
		# nights the desk priced by hand: only when there are some, so every
		# other booking's rate-lock key stays the same
		hand = self.hand_set_prices()
		if hand:
			inputs["night_prices"] = hand
		# the desk's discount, the same way: only when there is one
		if self.get("discount_type") and flt(self.get("discount_value")) > 0:
			inputs["discount_type"] = self.discount_type
			inputs["discount_value"] = flt(self.discount_value)
			if self.get("discount_currency"):
				inputs["discount_currency"] = self.get("discount_currency")
		nights = self.night_discount_inputs()
		if nights:
			inputs["night_discounts"] = nights
		# Day-use times only enter the lock key when the stay is same-day:
		# overnight ETA/ETD is display-only and must not re-price.
		if cint(self.get("is_day_use")) or (
				self.check_in_date and self.check_out_date
				and getdate(self.check_in_date) == getdate(self.check_out_date)):
			from kamra.day_use import format_hhmm
			if self.get("planned_check_in_time"):
				inputs["check_in_time"] = format_hhmm(self.planned_check_in_time)
			if self.get("planned_check_out_time"):
				inputs["check_out_time"] = format_hhmm(self.planned_check_out_time)
		return inputs

	def hand_set_prices(self) -> list[dict]:
		"""The nights the desk priced by hand that are still inside the stay,
		as the {date, price} list the quote takes (price as the desk typed it)."""
		if not self.check_in_date or not self.check_out_date:
			return []
		first, last = getdate(self.check_in_date), getdate(self.check_out_date)
		rows = [{"date": str(getdate(r.stay_date)), "price": flt(r.hand_price)}
		        for r in self.get("night_rates") or []
		        if flt(r.get("hand_price")) > 0
		        and first <= getdate(r.stay_date) < last]
		return sorted(rows, key=lambda r: r["date"])

	def night_discount_inputs(self) -> list[dict]:
		"""The nights with a discount of their own (Daily Details) still inside
		the stay, as the quote takes them. A night row with no discount type
		follows the stay's discount; its base / discount / rate columns are
		what the quote worked out, never an input."""
		if not self.check_in_date or not self.check_out_date:
			return []
		first = getdate(self.check_in_date)
		last = max(getdate(self.check_out_date), getdate(add_days(first, 1)))
		initial = self.flags.get("kamra_initial_night_discounts")
		if self.is_new() and initial and not self.get("night_rates"):
			# Daily Details given at booking (create_booking, walk_in) ride on
			# flags, so the insert carries no night rows until this save locks
			# them: a Before Validate writer (hospitality-tariffs' tariff
			# resolver, HSP-TARIFF-007) sees a booking that is not priced yet
			return sorted((dict(n) for n in initial if first <= getdate(n["date"]) < last),
			              key=lambda n: n["date"])
		rows = [{"date": str(getdate(r.stay_date)), "discount_type": r.discount_type,
		         "discount_value": flt(r.get("discount_value")),
		         **({"discount_currency": r.get("discount_currency")} if r.get("discount_currency") else {}),
		         "discount_reason": r.get("discount_reason") or None,
		         "fixed_rate": cint(r.get("fixed_rate"))}
		        for r in self.get("night_rates") or []
		        if (r.get("discount_type") or cint(r.get("fixed_rate")))
		        and first <= getdate(r.stay_date) < last]
		return sorted(rows, key=lambda r: r["date"])

	def guard_discount_inputs(self):
		"""A discount is granted only through the governed actions
		(create_booking, walk_in, set_reservation_discount), which check the
		reason, the desk's limit and any supervisor sign-off and then set
		flags.kamra_reservation_discount. Frappe never fills doc.flags from a
		client payload, so a discount written straight onto the booking - its
		own fields or a night row's - is refused. set_agreed_rate may mark the
		stay a fixed rate. A night that drops out of the stay takes its
		discount with it."""
		if self.flags.get("kamra_reservation_discount"):
			return
		old = None if self.is_new() else self.get_doc_before_save()
		(stay_was, nights_were) = discount_inputs(old) if old else ((None, 0.0, None, None, 0), set())
		stay, nights = discount_inputs(self)
		if self.flags.get("kamra_agreed_rate_override"):
			stay, stay_was = stay[:-1], stay_was[:-1]
		# a Daily Details night leaves the booking only with its date (a
		# shorter stay); clearing or changing one inside the stay is a new
		# discount like any other
		first, last = self.stay_window()
		dropped = [n for n in nights_were - nights
		           if first and first <= getdate(n[0]) < last]
		if stay != stay_was or not nights <= nights_were or dropped:
			if self.flags.get("kamra_room_move"):
				affected = {n[0] for n in dropped} | {n[0] for n in nights - nights_were}
				if stay != stay_was:
					affected.update(self.stay_nights())
				dates = ", ".join(sorted(affected)) or _("a night")
				frappe.throw(
					_(
						"KMR-MOVE-001: This move would change the stay's discount or fixed rate on {0}. "
						"Choose Complimentary to keep the current price, or set a new rate (Revenue Manager/Hotel Admin). "
						"Nothing was moved."
					).format(dates),
					frappe.PermissionError,
					title=_("Discount"),
				)
			frappe.throw(_("A discount is given on the booking screen, with a reason, and "
			               "signed off by a supervisor when it needs one."),
			             frappe.PermissionError, title=_("Discount"))

	def guard_locked_nights(self):
		"""A locked night's price (rate, base, discount, tax rate, meals and
		the price the desk typed) is what the folio bills, and only the
		booking's own pricing writes it: this save's apply_pricing (after this
		check), or the channel manager (flags.kamra_night_rates_writer). The
		fields are read-only on the form, but read_only is not enforced on a
		REST PUT, so a night row that arrives changed, added inside the stay
		or taken out of it is refused against what was saved.

		A new booking carries night rows, or is priced by hand (auto_price
		off), only from a writer that checked it: create_booking's typed
		nights (after _check_night_prices: flags.kamra_night_prices_writer),
		an OTA total, the channel manager or an import (night_rates_writer).
		Any other insert (REST POST) is refused: its nights are priced by this
		save, never by the caller. An existing stay's pricing is turned off
		(auto_price 1 to 0) only by those same writers."""
		if self.is_new():
			if self.night_rates_writer() or self.flags.get("kamra_night_prices_writer"):
				return
			days = sorted({str(getdate(r.stay_date)) for r in self.get("night_rates") or []
			               if r.get("stay_date")})
			if self.get("night_rates"):
				self.refuse_locked_nights(days or [_("a night")])
			if not cint(self.get("auto_price")):
				self.refuse_hand_price()
			return
		if self.night_rates_writer():
			return
		old = self.get_doc_before_save()
		if not old:
			return
		if cint(old.get("auto_price")) and not cint(self.get("auto_price")):
			self.refuse_hand_price()

		def by_date(doc):
			out: dict = {}
			for r in doc.get("night_rates") or []:
				out.setdefault(str(getdate(r.stay_date)), []).append(r)
			return out
		was, now = by_date(old), by_date(self)
		first, last = self.stay_window()

		def inside(day):
			return bool(first) and first <= getdate(day) < last

		night_tol = min(self._amount_tolerance(), Decimal("0.005"))
		tampered = []
		for day, rows in now.items():
			before = was.get(day) or []
			if len(rows) > max(len(before), 1):
				tampered.append(day)  # a second row for a night
				continue
			if not before:
				# a governed discount may add an unpriced row the save prices
				if not (self.flags.get("kamra_reservation_discount")
				        and not any(flt(rows[0].get(c)) for c in LOCKED_NIGHT_COLUMNS)):
					tampered.append(day)
				continue
			if any(_amount_diff(rows[0].get(c), before[0].get(c)) >= (
			           Decimal("1e-6") if c == "quoted_base_rate" else night_tol)
			       for c in LOCKED_NIGHT_COLUMNS):
				tampered.append(day)
		tampered += [day for day in was if day not in now and inside(day)]
		if tampered:
			self.refuse_locked_nights(tampered)

	def guard_fixed_charges(self):
		"""Recurring fixed charges are governed exclusively by kamra.fixed_charges.*
		endpoints (which validate prices, closed-stay status, soft-deactivation of
		posted rows, and audit logging). Frappe never populates doc.flags from a REST
		payload, so direct POST/PUT mutations to fixed_charges are refused unless an
		explicit server writer sets flags.kamra_fixed_charges_writer."""
		if self.flags.get("kamra_fixed_charges_writer"):
			return

		def _row_sig(row) -> tuple:
			return (
				row.get("name") or "",
				(row.get("transaction_code") or "").strip(),
				(row.get("charge_type") or "").strip(),
				(row.get("description") or "").strip(),
				round(flt(row.get("qty")), 6),
				round(flt(row.get("unit_price")), 6),
				(row.get("currency") or "").strip().upper(),
				cint(row.get("booked_at_checkout")),
				round(flt(row.get("booked_tax_rate")), 6),
				(row.get("frequency") or "").strip(),
				cint(row.get("stay_day_n") or 0),
				(row.get("day_of_week") or "").strip(),
				str(getdate(row.get("start_date"))) if row.get("start_date") else "",
				str(getdate(row.get("end_date"))) if row.get("end_date") else "",
				cint(row.get("window_no") or 1),
				(row.get("supplement") or "").strip(),
				1 if cint(row.get("active")) else 0,
				str(getdate(row.get("last_posted_business_date"))) if row.get("last_posted_business_date") else "",
				cint(row.get("post_count") or 0),
			)

		if self.is_new():
			if self.get("fixed_charges"):
				frappe.throw(
					_("Fixed charges can only be added through the Fixed Charges actions."),
					frappe.PermissionError,
					title=_("Fixed charges"),
				)
			return

		old = self.get_doc_before_save()
		if not old:
			return
		was = [_row_sig(r) for r in (old.get("fixed_charges") or [])]
		now = [_row_sig(r) for r in (self.get("fixed_charges") or [])]
		if was != now:
			frappe.throw(
				_("Fixed charges can only be edited or removed through the Fixed Charges actions."),
				frappe.PermissionError,
				title=_("Fixed charges"),
			)

	def night_rates_writer(self) -> bool:
		"""This save writes the stay's locked nights besides its own pricing:
		the channel manager or one of Kamra's imports
		(flags.kamra_night_rates_writer), or Frappe's own Data Import, which
		the server runs with frappe.flags.in_import set (Document.insert then
		skips the DocType's defaults, auto_price among them). Frappe resets
		frappe.flags for every request and fills neither from a payload."""
		return bool(self.flags.get("kamra_night_rates_writer") or frappe.flags.get("in_import"))

	@staticmethod
	def refuse_hand_price():
		frappe.throw(_("A booking is priced by hand only from the booking screen (nightly "
		               "prices or an OTA total), the channel manager or an import."),
		             frappe.PermissionError, title=_("Locked night rate"))

	def _amount_tolerance(self) -> Decimal:
		"""Half the property currency's minor unit as an exact Decimal
		(0.0005 for 3dp KWD, 0.005 for 2dp USD, 0.5 for 0dp UGX): absorbs
		sub-unit float noise while catching any single minor-unit tamper.
		Always resolves selling_currency from the property, never transient
		client-supplied self.get('currency')."""
		from kamra.pricing import _minor_unit, selling_currency
		is_new = getattr(self, "is_new", None)
		getter = getattr(self, "get_doc_before_save", None)
		old = None if (callable(is_new) and is_new()) else (getter() if callable(getter) else None)
		prop = (old.get("property") if old else None) or self.get("property")
		currency = selling_currency(prop) if prop else None
		places = _minor_unit(currency)
		return Decimal("0.5") * (Decimal(10) ** -places)

	def guard_header_totals(self):
		"""An auto-priced stay's header totals (HEADER_TOTALS) are what its
		locked nights priced, and only the booking's own pricing writes them:
		apply_pricing when it re-prices. The fields are read-only on the form,
		but read_only is not enforced on a REST PUT, so a save that keeps the
		locked nights and writes a total is refused, as a locked night is
		(guard_locked_nights). The channel manager and the imports keep their
		writer flag (night_rates_writer)."""
		if self.night_rates_writer():
			return
		old = self.get_doc_before_save()
		if not old:
			return
		tol = self._amount_tolerance()
		changed = [self.meta.get_label(f) for f in HEADER_TOTALS
		           if _amount_diff(old.get(f), self.get(f)) >= tol]
		if changed:
			frappe.throw(_("{0} follows the stay's locked nights. It changes only through the "
			               "booking's own pricing (amend the stay, move the room, an agreed rate "
			               "or a discount).").format(", ".join(_(c) for c in changed)),
			             frappe.PermissionError, title=_("Locked night rate"))

	def guard_lock_key(self, key):
		"""The rate-lock key is written by the booking's own pricing: a save
		that rewrites it to anything but the key of what the stay holds now
		(key) would re-quote the locked nights from today's rate card. read_only
		is not enforced on a REST PUT, so that save is refused, as a locked
		night is (guard_locked_nights). A rate correction
		(flags.correct_charged_nights), the channel manager and the imports
		(night_rates_writer) clear it to re-quote."""
		if self.is_new() or self.night_rates_writer() or self.flags.get("correct_charged_nights"):
			return
		old = self.get_doc_before_save()
		if not old:
			return
		now = self.get("rate_lock_key") or None
		if now in ((old.get("rate_lock_key") or None), key):
			return
		frappe.throw(_("The stay's rate lock changes only through the booking's own pricing "
		               "(amend the stay, move the room, an agreed rate or a discount)."),
		             frappe.PermissionError, title=_("Locked night rate"))

	@staticmethod
	def refuse_locked_nights(days):
		frappe.throw(_("The locked rate of {0} is changed only by the booking's own pricing "
		               "(amend the stay, move the room, an agreed rate or a discount).").format(
			", ".join(sorted(set(days)))),
			frappe.PermissionError, title=_("Locked night rate"))

	def guard_agreed_rate(self):
		"""An agreed rate (OPERA's rate override, a Fixed Rate) is set,
		changed or cleared only by its writers: set_agreed_rate and a room
		move (flags.kamra_agreed_rate_override, after the desk's limit and any
		supervisor's sign-off), a group pickup (create_booking, the same flag),
		the channel manager's foreign-contract stamp/clear
		(flags.kamra_channel_tariff) and a contract tariff
		(capture_contract_tariff, check-in FX relock or multi-rate contract
		reprice, just before this). The field is read-only on the form, but
		read_only is not enforced on a REST PUT or POST, so any other change is
		refused."""
		if (self.flags.get("kamra_agreed_rate_override")
				or self.flags.get("kamra_contract_relocked")
				or self.flags.get("kamra_fx_checkin_relock")
				or self.flags.get("kamra_contract_repriced")
				or self.flags.get("kamra_restore_contract_rate")
				or self.flags.get("kamra_channel_tariff")):
			return
		if self.is_new():
			changed = _amount_dec(self.get("agreed_rate")) > 0 and not self.get("contract_tariff")
		else:
			old = self.get_doc_before_save()
			old_rate = _amount_dec(old.get("agreed_rate")) if old else Decimal(0)
			new_rate = _amount_dec(self.get("agreed_rate"))
			tol = self._amount_tolerance()
			changed = bool(old) and (
				(old_rate > 0) != (new_rate > 0)
				or abs(old_rate - new_rate) >= tol
			)
		if changed:
			frappe.throw(_("An agreed rate is set with Agreed rate on the reservation: a Rate Change "
			               "reason, the desk's limit and a supervisor's sign-off when it needs one."),
			             frappe.PermissionError, title=_("Agreed rate"))

	def agreed_rate_overrides(self) -> bool:
		"""The stay's agreed rate overrides its rate code (set_agreed_rate, a
		custom-rate room move). A contract tariff's or a group block's rate is
		the stay's rate code itself, so it is not an override."""
		rate = _amount_dec(self.get("agreed_rate"))
		if rate <= 0:
			return False
		tol = min(self._amount_tolerance(), Decimal("0.005"))
		tariff = self.get("contract_tariff")
		if isinstance(tariff, str):
			try:
				tariff = frappe.parse_json(tariff)
			except Exception:
				tariff = None
		if isinstance(tariff, dict) and abs(_amount_dec(tariff.get("agreed_rate")) - rate) < tol:
			return False
		if self.get("group_booking"):
			from kamra.group_blocks import group_rate
			if abs(_amount_dec(group_rate(self.group_booking, self.room_type)) - rate) < tol:
				return False
		return True

	def restore_contract_discount_base(self, snapshot: dict) -> None:
		"""Replace a foreign fixed override with the stay's frozen tariff."""
		from kamra.fixed_rate import stamp_agreed_fields
		self.agreed_rate = snapshot["agreed_rate"]
		self.contract_tariff = {key: value for key, value in snapshot.items() if key != "agreed_override"}
		stamp_agreed_fields(self, self.contract_tariff.get("desk_agreed"))
		self.fixed_rate = 0
		self.flags.kamra_restore_contract_rate = True

	def holds_manager_fixed_rate(self) -> bool:
		"""A manager's fixed-rate override of the discount (a plan that takes
		none), which a re-price of the stay keeps. A fixed rate that is only an
		agreed rate set by hand never waives a plan's Discount eligible flag."""
		return bool(cint(self.get("fixed_rate"))) and not self.agreed_rate_overrides()

	def stored(self):
		"""The booking as it is saved: the document before this save, or for a
		preview (nothing saved yet) the stored record. None for a new one."""
		getter = getattr(self, "get_doc_before_save", None)
		old = getter() if callable(getter) else None
		if old is not None or self.is_new() or not self.get("name"):
			return old
		if self.flags.get("kamra_stored") is None:
			self.flags.kamra_stored = frappe.get_doc("Reservation", self.name)
		return self.flags.kamra_stored

	def rate_code_amounts(self) -> dict[str, float]:
		"""Each night's rate-code amount while an agreed rate overrides the
		rate code ({date: amount}, on the desk's basis); empty when the stay
		sells at its rate code, whose amount is the night's own base. A night
		keeps the amount it was booked with while its room type and rate plan
		stay; a night new to the stay, or one moved to another room type or
		plan, takes its rate-code amount now (card_entry_bases)."""
		if not self.agreed_rate_overrides():
			return {}
		from kamra.pricing import night_rate_places, rates_include_tax
		places = night_rate_places(self.property)
		out: dict[str, float] = {}
		old = self.stored()
		if old and old.room_type == self.room_type and \
				(old.get("rate_plan") or None) == (self.get("rate_plan") or None):
			inclusive = rates_include_tax(self.property)
			overrode = old.agreed_rate_overrides() if callable(getattr(old, "agreed_rate_overrides", None)) else False
			for r in old.get("night_rates") or []:
				amount = flt(r.get("rate_code_amount"))
				if not amount and not overrode:
					# a night locked before rate-code amounts were kept: its
					# base was the rate code's
					amount = night_entry_base(r, inclusive, places)
				if amount > 0:
					out[str(getdate(r.stay_date))] = round(amount, places)
		missing = [day for day in self.stay_nights() if day not in out]
		if missing:
			card = self.card_entry_bases()
			out.update({day: card[day] for day in missing if day in card})
		return out

	def card_entry_bases(self) -> dict[str, float]:
		"""Each night's rate-code amount now: the stay priced without its
		agreed rate, typed nights or the desk's discount (the contract tariff
		when the stay carries one, else the rate card, season, demand and rate
		plan), on the desk's basis."""
		from kamra.pricing import (
			entry_rate,
			night_rate_places,
			nightly_billing_room_types,
			quote,
			rates_include_tax,
			saved_contract_tariff,
		)
		inputs = {k: v for k, v in self.quote_inputs().items()
		          if k not in ("agreed_rate", "agreed_nights", "night_prices", *DISCOUNT_INPUT_KEYS)}
		snapshot = saved_contract_tariff(self)
		if snapshot and flt(snapshot.get("agreed_rate")) > 0:
			tariff = snapshot.get("tariff") or {}
			own = {str(n["date"]): flt(n["agreed_rate"]) for n in tariff.get("nights") or [] if n.get("date")}
			places = night_rate_places(self.property)
			return {day: round(own.get(day, flt(snapshot["agreed_rate"])), places)
			        for day in self.stay_nights()}
		q = quote(**inputs, billing_types_by_date=nightly_billing_room_types(self), check_voucher_limits=False,
		          exclude_reservation=None if self.is_new() else self.name)
		nightly = q.get("nightly") or []
		plan_free = sum(float(n["rate"]) for n in nightly)
		factor = float(q.get("tariff_net_total", q.get("room_total")) or 0) / plan_free if plan_free else 1.0
		inclusive = rates_include_tax(self.property)
		places = night_rate_places(self.property)
		return {str(n["date"]): round(float(entry_rate(
			float(n["planned_rate"]) if "planned_rate" in n else float(n["rate"]) * factor,
			n.get("gst_rate"), inclusive, places)), places)
		        for n in nightly}

	def pinned_room_nights(self, inputs: dict) -> dict | None:
		"""The booked room nights a re-quote keeps as they are ({date: row}),
		or None when the room is priced again. OPERA keeps a booked room rate
		when a meal plan is added or changed, and keeps a Fixed Rate when the
		party changes: only the meals, the voucher, the fees, the levy and the
		tax around the room are priced again (pricing.quote locked_nights).
		Only for an auto-priced stay whose every night is locked under the
		inputs it holds, with the same dates, when nothing else that is sold
		changed (room type, rate plan, agreed rate, the discount, a voucher,
		extra guests, pets) and the caller did not ask for a re-quote by
		clearing or replacing the lock (correct_charged_nights)."""
		if self.is_new() or not cint(self.get("auto_price")) or self.flags.get("correct_charged_nights"):
			return None
		old = self.stored()
		if (not old or not cint(old.get("auto_price")) or not old.get("night_rates")
				or not callable(getattr(old, "lock_is_current", None))
				or not old.lock_is_current()
				or (self.get("rate_lock_key") or None) != (old.get("rate_lock_key") or None)):
			return None
		if cint(self.get("is_day_use")) or self.stay_window() != old.stay_window():
			return None
		was = old.quote_inputs()
		changed = {k for k in set(inputs) | set(was) if inputs.get(k) != was.get(k)}
		allowed = set(ROOM_NEUTRAL_INPUTS) | (set(PARTY_INPUTS) if cint(self.get("fixed_rate")) else set())
		if not changed or not changed <= allowed:
			return None
		rows = {str(getdate(r.stay_date)): {f: r.get(f) for f in NIGHT_ROW_FIELDS}
		        for r in old.night_rates}
		if not set(self.stay_nights()) <= set(rows):
			return None
		return rows

	def stay_window(self) -> tuple:
		"""(first night, the day after the last night) - a day-use stay
		bills one night, its check-in date. (None, None) without dates."""
		if not self.check_in_date or not self.check_out_date:
			return None, None
		first = getdate(self.check_in_date)
		return first, max(getdate(self.check_out_date), getdate(add_days(first, 1)))

	def stay_nights(self) -> list[str]:
		first, last = self.stay_window()
		if not first:
			return []
		return [str(add_days(first, i)) for i in range(date_diff(last, first))]

	def nights_cover_stay(self) -> bool:
		"""Every night of the stay has its locked row."""
		dates = {str(getdate(r.stay_date)) for r in self.get("night_rates") or []}
		nights = self.stay_nights()
		return bool(nights) and set(nights) <= dates

	def govern_discount(self):
		"""The discount rules (kamra.api.discount_governance) on the nights
		this save just locked, when a governed action put a discount on the
		booking - so the reason, the desk's limit and any sign-off are
		checked against exactly what the folio will bill."""
		if self.flags.get("kamra_discount_context"):
			from kamra.api import govern_reservation_discount
			govern_reservation_discount(self)
			return
		self.regovern_repriced_discount()

	def has_discount(self) -> bool:
		if self.get("discount_type") and flt(self.get("discount_value")) > 0:
			return True
		return any(r.get("discount_type") and flt(r.get("discount_value")) > 0
		           for r in self.get("night_rates") or [])

	def regovern_repriced_discount(self):
		"""A discounted stay this save re-priced (amend_stay, move_reservation
		or a direct edit) takes the discount rules again on the nights
		judged_nights names. A plan that takes no discount, a cut over the
		desk's limit or under the rate floor, or a night at no charge is
		refused unless a supervisor signs it off (flags.kamra_discount_supervisor);
		a shorter stay adds nothing.

		An agreed rate never stacks on a discount: set_agreed_rate and a
		custom-rate room move replace it (OPERA's Fixed Rate), and their own
		cut is measured from each night's rate-code amount, as every discount
		is (kamra.api.discount_governance). So neither a chain of agreed rates
		nor an agreed rate and a discount together step around the desk's
		limit or the full-comp sign-off."""
		if (self.is_new() or not self.flags.get("kamra_repriced") or not self.has_discount()
				or self.flags.get("kamra_contract_relocked")
				or self.flags.get("kamra_fx_checkin_relock")):
			return
		old = self.get_doc_before_save()
		if not old:
			return
		judged = self.judged_nights(old, self.night_rates)
		if not judged:
			return
		from kamra.api import govern_repriced_discount
		govern_repriced_discount(self, judged)

	def judged_nights(self, old, rows) -> set[str]:
		"""The nights a re-price of this stay (from `old`, the stay as saved,
		to `rows`, the nights it now locks) takes the discount rules on: every
		night when what is sold moved (rate plan, room type, agreed rate, or
		the party on a stay without a fixed rate), else each night added or
		whose locked price changed (ignoring exact tax-inclusive last-night
		net-rounding remainder redistribution when the night's exact quoted
		base rate, tax rate, demand tier and discount terms are unchanged).
		The save and the previews use it alike."""
		import json
		from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal

		from kamra.ledger import minor_unit
		from kamra.pricing import (
			_dec,
			billing_room_type,
			booked_levy_inclusive,
			contract_night_tariff,
			discount_night,
			entry_rate,
			night_rate_places,
			nightly_billing_room_types,
			quote,
			rates_include_tax,
			room_gst_rate,
			saved_contract_tariff,
			sold_night_gross,
		)

		was = {str(getdate(r.get("stay_date"))): r for r in old.get("night_rates") or []}
		now = {str(getdate(r.get("stay_date"))): r for r in rows or []}
		party = () if cint(self.get("fixed_rate")) else PARTY_FIGURES
		tol = min(self._amount_tolerance(), Decimal("0.005"))
		moved = any(str(old.get(f) or "") != str(self.get(f) or "") for f in SOLD_LINKS) or any(
			_amount_diff(old.get(f), self.get(f)) >= tol for f in (*SOLD_FIGURES, *party))
		if moved:
			return set(now)

		inclusive = rates_include_tax(self.property)
		places = night_rate_places(self.property)
		unit_dec = Decimal(1).scaleb(-places)
		unit = float(unit_dec)
		tol = 0.5 * unit
		q_tol = Decimal("1e-6")
		unrounded_tol = min(unit * 0.05, 1e-4)
		# The one price a discount on this stay comes off: the exact gross, where
		# pricing.quote freezes it before any discount (a rate plan, an agreed rate,
		# a levy inside the price), else the gross of the night's locked net.
		sells_exact = bool(self.get("rate_plan") or flt(self.get("agreed_rate")) > 0
		                   or booked_levy_inclusive(old.get("quote_snapshot")))
		old_last = max(was) if was else None
		now_last = max(now) if now else None

		def _eff_disc(doc_obj, row):
			home_cur = frappe.get_cached_doc("Property", self.property).currency or ""
			if row.get("discount_type"):
				val = flt(row.get("discount_value"))
				cur = (row.get("discount_currency") or home_cur) if row.get("discount_type") == "Amount" else None
				return (row.get("discount_type"), val, cur) if val > 0 else (None, 0.0, None)
			if doc_obj.get("discount_type") and flt(doc_obj.get("discount_value")) > 0:
				cur = (doc_obj.get("discount_currency") or home_cur) if doc_obj.get("discount_type") == "Amount" else None
				return doc_obj.get("discount_type"), flt(doc_obj.get("discount_value")), cur
			return None, 0.0, None

		def _undiscounted_nets(doc_obj) -> tuple[dict[str, Decimal], dict[str, Decimal]] | None:
			if not doc_obj or not doc_obj.get("room_type"):
				return None
			inputs = {
				k: v for k, v in doc_obj.quote_inputs().items()
				if k not in (*DISCOUNT_INPUT_KEYS, "voucher_code", "meal_plan", "pets")
			}
			tariff_obj = None
			if flt(doc_obj.get("agreed_rate")) > 0 and not doc_obj.agreed_rate_overrides():
				tariff_obj = saved_contract_tariff(doc_obj).get("tariff") or None
			q_base = quote(
				**inputs,
				billing_types_by_date=nightly_billing_room_types(doc_obj),
				check_voucher_limits=False,
				exclude_reservation=None if doc_obj.is_new() else doc_obj.name,
				**({"contract_tariff": tariff_obj} if tariff_obj else {}),
			)
			nightly = q_base.get("nightly") or []
			plan_free = sum((_dec(n["rate"]) for n in nightly), Decimal(0))
			room_total = _dec(q_base.get("tariff_net_total", q_base.get("room_total")))
			factor = room_total / plan_free if plan_free else Decimal(1)
			nets: dict[str, Decimal] = {}
			gsts: dict[str, Decimal] = {}
			for n in nightly:
				day_key = str(n["date"])
				nets[day_key] = _dec(n["planned_rate"]) if "planned_rate" in n else _dec(n["rate"]) * factor
				gsts[day_key] = _dec(n.get("gst_rate"))
			return nets, gsts

		cache: dict[str, object] = {}

		def _get_now_nets():
			if "now_nets" not in cache:
				cache["now_nets"] = _undiscounted_nets(self)
			return cache["now_nets"]

		def _get_old_nets():
			if "old_nets" not in cache:
				cache["old_nets"] = _undiscounted_nets(old)
			return cache["old_nets"]

		room_types = nightly_billing_room_types(self)
		default_room_type = billing_room_type(self)

		def _get_tariff():
			if "tariff" not in cache:
				cache["tariff"] = (
					saved_contract_tariff(self).get("tariff") or None
					if flt(self.get("agreed_rate")) > 0 and not self.agreed_rate_overrides()
					else None
				)
			return cache["tariff"]

		def _get_old_snapshot() -> dict | None:
			if "old_snap" not in cache:
				raw_snap = old.get("quote_snapshot")
				snap = None
				if raw_snap:
					try:
						parsed = json.loads(raw_snap) if isinstance(raw_snap, str) else raw_snap
						if isinstance(parsed, dict):
							snap = parsed
					except (TypeError, ValueError):
						snap = None
				cache["old_snap"] = snap
			return cache["old_snap"]

		def _get_old_orig_room_total() -> float | None:
			"""Legacy fallback for reservations locked before quoted_base_rate
			existed: reconstruct the pre-discount unrounded room total from
			amount_before_tax and quote_snapshot (handling meal plan, fixed_rate,
			room levy, over-capacity, voucher and charged nights)."""
			if "orig_room_total" not in cache:
				orig = None
				snap = _get_old_snapshot()
				if isinstance(snap, dict) and old.get("amount_before_tax") is not None and not snap.get("package"):
					prop_doc = frappe.get_cached_doc("Property", self.property)
					levy_pct = flt(prop_doc.get("room_levy_percent"))
					voucher_disc = flt(snap.get("voucher_discount"))
					delta_room = sum(
						flt(row.get("rate")) - (flt(row.get("base_rate")) or flt(row.get("rate")))
						for row in was.values()
					)
					if snap.get("tariff_net_total") is not None:
						orig = flt(snap["tariff_net_total"]) - delta_room
					elif not levy_pct:
						non_room = (
							flt(snap.get("meal_total"))
							+ flt(snap.get("cleaning_fee"))
							+ flt(snap.get("pet_charge"))
							+ flt(snap.get("over_capacity_total"))
							+ flt(snap.get("room_levy"))
							- voucher_disc
						)
						orig = flt(old.get("amount_before_tax")) - non_room - delta_room
					elif not voucher_disc:
						levy_fixed = flt(prop_doc.get("room_levy_per_night")) * max(len(was), 1)
						fixed_non_room = (
							flt(snap.get("meal_total"))
							+ flt(snap.get("cleaning_fee"))
							+ flt(snap.get("pet_charge"))
							+ flt(snap.get("over_capacity_total"))
							+ levy_fixed
						)
						orig = (flt(old.get("amount_before_tax")) - fixed_non_room) / (1.0 + levy_pct / 100.0) - delta_room
				cache["orig_room_total"] = orig
			return cache["orig_room_total"]

		def _matches_quantized_remainder(raw_rem: Decimal, actual_base: float) -> bool:
			expected = float(raw_rem.quantize(unit_dec, rounding=ROUND_HALF_UP))
			if abs(actual_base - expected) < tol:
				return True
			# Guard against 1e-9 quantization dust flipping an exact half-unit tie
			lo = float((raw_rem - q_tol).quantize(unit_dec, rounding=ROUND_HALF_UP))
			hi = float((raw_rem + q_tol).quantize(unit_dec, rounding=ROUND_HALF_UP))
			return abs(actual_base - lo) < tol or abs(actual_base - hi) < tol

		def _matches_quoted_remainder(night_map: dict, boundary_base: float) -> bool:
			dates = sorted(night_map)
			if len(dates) < 2:
				return False
			q_total = Decimal(0)
			prev_sum = Decimal(0)
			for idx, d_key in enumerate(dates):
				row_obj = night_map[d_key]
				q_raw = flt(row_obj.get("quoted_base_rate"))
				if q_raw <= 0:
					return False
				q_dec = _dec(q_raw)
				q_total += q_dec
				if idx < len(dates) - 1:
					b_val = flt(row_obj.get("base_rate")) or flt(row_obj.get("rate"))
					unadj = float(q_dec.quantize(unit_dec, rounding=ROUND_HALF_UP))
					if abs(b_val - unadj) >= tol:
						return False
					prev_sum += _dec(b_val)
			return _matches_quantized_remainder(q_total - prev_sum, boundary_base)

		def _night_moved(day: str, r) -> bool:
			if day not in was:
				return True
			prev = was[day]
			if not any(abs(flt(r.get(c)) - flt(prev.get(c))) >= tol for c in NIGHT_PRICE_COLUMNS):
				return False
			# On tax-inclusive stays, quote_night_rows lets the last night absorb
			# the stay-level net-rounding remainder while _discount_nights rounds
			# each night independently. Compare exact per-night quoted_base_rate
			# directly (with exact Decimal ROUND_HALF_UP fallback for legacy rows)
			# and accept only an exact remainder shift with identical tax rate,
			# demand tier, discount terms, and derived rate/discount figures.
			if not inclusive:
				return True
			gst = flt(r.get("gst_rate"))
			if abs(gst - flt(prev.get("gst_rate"))) >= 0.005:
				return True
			if abs(flt(r.get("demand_premium_pct")) - flt(prev.get("demand_premium_pct"))) >= 0.005:
				return True
			old_disc = _eff_disc(old, prev)
			new_disc = _eff_disc(self, r)
			if old_disc[0] != new_disc[0] or abs(old_disc[1] - new_disc[1]) >= tol or old_disc[2] != new_disc[2]:
				return True

			old_base = flt(prev.get("base_rate")) or flt(prev.get("rate"))
			new_base = flt(r.get("base_rate")) or flt(r.get("rate"))
			old_boundary = day == old_last and len(was) >= 2
			now_boundary = day == now_last and len(now) >= 2
			old_q_raw = flt(prev.get("quoted_base_rate"))
			new_q_raw = flt(r.get("quoted_base_rate"))
			kind, val, disc_cur = new_disc
			rt_doc = frappe.get_cached_doc("Room Type", room_types.get(day, default_room_type))
			over_cap = _dec(self.get("over_capacity_charge"))

			if old_q_raw > 0 and new_q_raw > 0:
				# Authoritative path: exact per-night pre-remainder taxable rate
				old_q = _dec(old_q_raw)
				new_q = _dec(new_q_raw)
				if abs(old_q - new_q) >= q_tol:
					return True
				if not (old_boundary or now_boundary) and abs(old_base - new_base) >= tol:
					return True
				unadj_base = float(new_q.quantize(unit_dec, rounding=ROUND_HALF_UP))
				old_is_unadj = abs(old_base - unadj_base) < tol
				new_is_unadj = abs(new_base - unadj_base) < tol
				old_rem_ok = old_boundary and _matches_quoted_remainder(was, old_base)
				now_rem_ok = now_boundary and _matches_quoted_remainder(now, new_base)
				base_ok = (
					(old_is_unadj and new_is_unadj)
					or (new_is_unadj and old_rem_ok)
					or (old_is_unadj and now_rem_ok)
					or (old_rem_ok and now_rem_ok)
				)
				if not base_ok:
					return True
				if kind and val > 0:
					r_entry = entry_rate(r.get("rate"), r.get("gst_rate"), True, places) + _dec(r.get("discount_amount"))
					base_gst = room_gst_rate(self.property, rt_doc, r_entry + over_cap)
				else:
					base_gst = _dec(r.get("gst_rate"))
				if base_gst <= 0:
					return True
				exact_net = new_q
			else:
				# Legacy path: rows saved before quoted_base_rate existed
				now_nets = _get_now_nets()
				if not now_nets or day not in now_nets[0]:
					return True
				u_now, gst_now = now_nets
				base_gst = gst_now[day]
				if base_gst <= 0:
					return True
				exact_net = u_day = u_now[day]
				unadj_up = float(u_day.quantize(unit_dec, rounding=ROUND_HALF_UP))
				unadj_even = float(u_day.quantize(unit_dec, rounding=ROUND_HALF_EVEN))

				def _legacy_u_was() -> dict[str, Decimal] | None:
					out: dict[str, Decimal] = {}
					for d_key in sorted(was):
						if d_key in u_now:
							out[d_key] = u_now[d_key]
						else:
							old_nets = _get_old_nets()
							if not old_nets or d_key not in old_nets[0]:
								return None
							out[d_key] = old_nets[0][d_key]
					return out

				snap = _get_old_snapshot()
				old_had_remainder = (
					not old.has_discount()
					or not isinstance(snap, dict)
					or bool(snap.get("rediscounted_at"))
				)

				def _matches_old_remainder() -> bool:
					if not old_boundary or not old_had_remainder:
						return False
					u_was = _legacy_u_was()
					if not u_was:
						return False
					was_dates = sorted(was)
					was_prev_sum = Decimal(0)
					for d_key in was_dates[:-1]:
						prev_b = flt(was[d_key].get("base_rate")) or flt(was[d_key].get("rate"))
						exp_up = float(u_was[d_key].quantize(unit_dec, rounding=ROUND_HALF_UP))
						exp_even = float(u_was[d_key].quantize(unit_dec, rounding=ROUND_HALF_EVEN))
						if abs(prev_b - exp_up) >= tol and abs(prev_b - exp_even) >= tol:
							return False
						if d_key in now:
							now_b = flt(now[d_key].get("base_rate")) or flt(now[d_key].get("rate"))
							if abs(now_b - exp_up) >= tol:
								return False
						was_prev_sum += _dec(prev_b)
					was_room_total_dec = sum(u_was.values(), Decimal(0))
					rem_up = float((was_room_total_dec - was_prev_sum).quantize(unit_dec, rounding=ROUND_HALF_UP))
					rem_even = float((was_room_total_dec - was_prev_sum).quantize(unit_dec, rounding=ROUND_HALF_EVEN))
					if abs(old_base - rem_up) >= tol and abs(old_base - rem_even) >= tol:
						return False
					orig_room_total = _get_old_orig_room_total()
					if orig_room_total is None or abs(orig_room_total - float(was_room_total_dec)) >= unrounded_tol:
						return False
					return True

				def _matches_now_remainder() -> bool:
					if not now_boundary:
						return False
					now_dates = sorted(now)
					if any(d_key not in u_now for d_key in now_dates):
						return False
					now_prev_sum = Decimal(0)
					for d_key in now_dates[:-1]:
						now_b = flt(now[d_key].get("base_rate")) or flt(now[d_key].get("rate"))
						if abs(now_b - float(u_now[d_key].quantize(unit_dec, rounding=ROUND_HALF_UP))) >= tol:
							return False
						now_prev_sum += _dec(now_b)
					now_room_total_dec = sum((u_now[d_key] for d_key in now_dates), Decimal(0))
					expected_now_last = float((now_room_total_dec - now_prev_sum).quantize(unit_dec, rounding=ROUND_HALF_UP))
					return abs(new_base - expected_now_last) < tol

				def _matches_legacy_half_tie() -> bool:
					is_tie = abs(u_day - (u_day.quantize(unit_dec, rounding=ROUND_HALF_UP) - unit_dec / Decimal(2))) < Decimal("1e-9")
					if not is_tie or abs(old_base - unadj_even) >= tol or abs(new_base - unadj_up) >= tol:
						return False
					u_was = _legacy_u_was()
					if not u_was:
						return False
					was_room_total = float(sum(u_was.values(), Decimal(0)))
					orig_room_total = _get_old_orig_room_total()
					return orig_room_total is not None and abs(orig_room_total - was_room_total) < unrounded_tol

				old_is_unadj = abs(old_base - unadj_up) < tol or abs(old_base - unadj_even) < tol
				new_is_unadj = abs(new_base - unadj_up) < tol
				base_ok = (
					(new_is_unadj and _matches_old_remainder())
					or (old_is_unadj and _matches_now_remainder())
					or (_matches_old_remainder() and _matches_now_remainder())
					or _matches_legacy_half_tie()
				)
				if not base_ok:
					return True

			if kind and val > 0:
				tariff_night = contract_night_tariff(_get_tariff(), day, allow_stepped=True)
				plan_step = _dec(frappe.db.get_value("Rate Plan", self.get("rate_plan"), "rounding_step")) if self.get("rate_plan") else Decimal(0)
				sold = sold_night_gross(exact_net, base_gst, minor_unit(self.property))

				def _discounted_from(row_obj, b_dec: Decimal, entry: Decimal) -> bool:
					try:
						exp_net, exp_gst, exp_off = discount_night(
							self.property, rt_doc, b_dec, base_gst, entry,
							kind, _dec(val), True, over_cap, day,
							tariff_night=tariff_night,
							discount_currency=disc_cur,
							plan_rounding_step=plan_step,
						)
					except frappe.ValidationError:
						return False
					return (
						abs(flt(row_obj.get("rate")) - float(exp_net)) < tol
						and abs(flt(row_obj.get("discount_amount")) - float(exp_off)) < tol
						and abs(flt(row_obj.get("gst_rate")) - float(exp_gst)) < 0.005
					)

				old_dec, new_dec = _dec(old_base), _dec(new_base)
				old_locked = entry_rate(old_dec, base_gst, True, places)
				new_locked = entry_rate(new_dec, base_gst, True, places)
				if not _discounted_from(r, new_dec, sold if sells_exact else new_locked):
					return True
				if not _discounted_from(prev, old_dec, sold if sells_exact else old_locked):
					# A night saved before quotes discounted the exact gross moves to it
					# once, never back: the rounding only, not a fraction of the currency.
					if not (sells_exact and abs(sold - old_locked) <= unit_dec
					        and _discounted_from(prev, old_dec, old_locked)):
						return True
			else:
				if abs(flt(prev.get("rate")) - old_base) >= tol or abs(flt(r.get("rate")) - new_base) >= tol:
					return True
				if abs(flt(prev.get("discount_amount"))) >= tol or abs(flt(r.get("discount_amount"))) >= tol:
					return True
			return False

		return {day for day, r in now.items() if _night_moved(day, r)}

	def keep_hand_set_nights(self):
		"""Prices the nights a desk typed (night_rates rows carrying a
		hand_price, auto_price off): on the first save, quoted with those
		nights; after a date, room-type or party change, the typed nights
		still in the stay are kept and Kamra prices the others. With none
		left the booking goes back to auto pricing."""
		if self.flags.get("manual_agreed_rate") and self.flags.get("kamra_agreed_rate_override"):
			self.set("night_rates", self.flags.kamra_repriced_rows)
			self.rate_lock_key = self.rate_lock_key_for(self.quote_inputs())
			return
		if self.get("auto_price") or not self.room_type:
			return
		if not any(flt(r.get("hand_price")) > 0 for r in self.get("night_rates") or []):
			return  # priced by hand as a whole (OTA total, desk amount)
		inputs = self.quote_inputs()
		key = self.rate_lock_key_for(inputs)
		if self.get("rate_lock_key") == key:
			return
		if not inputs.get("night_prices"):
			if self.is_new():
				frappe.throw(_("None of the nights with a typed price is in this stay."))
			self.auto_price = 1  # apply_pricing re-quotes and re-locks it
			return
		self.apply_quote(self.requote(), key)

	@staticmethod
	def rate_lock_key_for(inputs: dict) -> str:
		import hashlib
		import json
		raw = json.dumps(inputs, sort_keys=True, default=str)
		return hashlib.sha1(raw.encode()).hexdigest()[:20]  # nosec B324 -- change detector, not security

	def requote(self, check_voucher_limits: bool = False) -> dict:
		"""Price the stay as it stands now, without counting this booking
		in the house's occupancy. Used by the save path and the amendment
		previews, so a preview and the save that follows agree."""
		from kamra.pricing import nightly_billing_room_types, property_currency, quote, saved_contract_tariff
		inputs = self.quote_inputs()
		pinned = self.pinned_room_nights(inputs)
		# a re-quote that keeps the booked room nights re-prices no night
		self.flags.kamra_room_pinned = bool(pinned)
		if not self.flags.get("correct_charged_nights"):
			cutoff = self.get("room_move_rate_cutoff")
			if not cutoff and self.get("upgrade_type") == "Paid" and not self.get("contract_tariff"):
				# Older rack-rate moves have no recorded cutoff. Extending such
				# a stay must keep the elapsed nights at their saved rates.
				old = self.stored()
				if old and self.stay_window() != old.stay_window():
					from kamra.business_date import get_business_date
					cutoff = get_business_date(self.property)
			if cutoff:
				# The child row holds the locked money. Its quote holds the
				# package and component tax actually sold for this night.
				try:
					snapshot = frappe.parse_json(self.get("quote_snapshot") or "{}")
				except ValueError:
					snapshot = {}
				snapshot = snapshot if isinstance(snapshot, dict) else {}
				quoted = {n["date"]: n for n in snapshot.get("nightly") or [] if n.get("date")}
				cutoff_date = getdate(cutoff).isoformat()
				pinned = dict(pinned or {})
				for row in self.get("night_rates") or []:
					day = str(getdate(row.stay_date))
					if day >= cutoff_date:
						continue
					night = quoted.get(day, {})
					package_id = night.get("package_id")
					if "package_id" not in night and night.get("package"):
						package_id = (snapshot.get("package") or {}).get("name")
					pinned[day] = {
						**row.as_dict(), "package_id": package_id,
						**{k: night[k] for k in ("package", "room_gst_rate", "package_tax", "sold_room_gross") if k in night},
					}
		if pinned:
			old = self.stored()
			if old and old.meal_plan != self.meal_plan:
				# Keep the booked room price. The meal amount belongs to the old plan.
				for night in pinned.values():
					night.pop("meal_amount", None)
		tariff = None
		if flt(self.get("agreed_rate")) > 0 and not self.agreed_rate_overrides():
			tariff = saved_contract_tariff(self).get("tariff") or None
		# Legacy persisted DB rows with blank discount_currency strictly evaluate as property_currency
		# (rate_lock_key uses raw quote_inputs() without injecting it, preserving existing keys).
		quote_kw = dict(inputs)
		if not self.is_new():
			home = property_currency(self.property)
			if quote_kw.get("discount_type") == "Amount" and not quote_kw.get("discount_currency"):
				quote_kw["discount_currency"] = home
			if quote_kw.get("night_discounts"):
				quote_kw["night_discounts"] = [
					{**n, "discount_currency": home}
					if n.get("discount_type") == "Amount" and not n.get("discount_currency")
					else n
					for n in quote_kw["night_discounts"]
				]
		return quote(**quote_kw, billing_types_by_date=nightly_billing_room_types(self),
		             check_voucher_limits=check_voucher_limits,
		             exclude_reservation=None if self.is_new() else self.name,
		             **({"locked_nights": pinned} if pinned else {}),
		             **({"contract_tariff": tariff} if tariff else {}))

	def apply_pricing(self):
		"""Price the booking from the engine while auto_price is on, and lock
		the confirmed nightly rates (`night_rates`).

		Once the stay has its rates, a save that does not change what is
		being sold (dates, room type, party, meal / rate plan, voucher)
		keeps them: later rate, season or demand changes never re-price a
		confirmed booking. Changing what is sold re-quotes and re-locks;
		the desk endpoints (amend_stay, move_reservation) show that price
		and ask for confirmation first. Turn auto_price off to hold manually
		negotiated amounts."""
		if not getattr(self, "auto_price", 0) or not self.room_type:
			return
		inputs = self.quote_inputs()
		key = self.rate_lock_key_for(inputs)
		self.guard_lock_key(key)
		if (not self.is_new() and self.get("night_rates")
				and self.get("rate_lock_key") == key
				and not self.has_value_changed("auto_price") and not self.flags.get("post_rate_difference")):
			self.guard_header_totals()
			self._apply_commission()
			return
		if self.discount_changes_only(inputs):
			# OPERA keeps a booked rate: a discount given, changed or taken
			# off comes off each locked night's booked base, never today's card
			self.apply_rediscount(self.rediscount_locked_nights(), key)
			self.flags.pop("kamra_restore_contract_rate", None)
			return

		q = self.requote(
			# the voucher's dates and use limit apply when it is first
			# attached; a saved booking keeps its discount on later edits
			check_voucher_limits=bool(
				self.is_new() or self.has_value_changed("voucher")),
		)
		self.apply_quote(q, key)
		self.flags.pop("kamra_restore_contract_rate", None)
		self.flags.kamra_repriced = not self.flags.get("kamra_room_pinned")

	@classmethod
	def sold_key(cls, inputs: dict) -> str:
		"""The lock key of what is being sold, the desk's discount left out."""
		return cls.rate_lock_key_for({k: v for k, v in inputs.items()
		                              if k not in DISCOUNT_INPUT_KEYS})

	def lock_is_current(self) -> bool:
		"""The locked nights were priced from exactly what the booking holds
		now (its rate-lock key matches its quote inputs)."""
		return bool(self.get("rate_lock_key")) and \
			self.get("rate_lock_key") == self.rate_lock_key_for(self.quote_inputs())

	def discount_changes_only(self, inputs: dict) -> bool:
		"""This save changes the desk's discount and nothing else that is
		sold (dates, room type, party, meal / rate plan, voucher, agreed
		rate), on a stay whose every night is locked for what it held."""
		if (self.is_new() or self.has_value_changed("auto_price")
				or self.flags.get("correct_charged_nights") or not self.nights_cover_stay()):
			return False
		old = self.get_doc_before_save()
		# a caller that cleared or replaced the lock asks for a re-quote
		if (not old or not old.lock_is_current()
				or self.get("rate_lock_key") != old.get("rate_lock_key")):
			return False
		return (bool(self.flags.get("kamra_restore_contract_rate"))
		        or self.sold_key(inputs) == self.sold_key(old.quote_inputs()))

	def rediscount_locked_nights(self) -> dict:
		"""The stay's discount as it now stands, on the nights already locked:
		each night still to come keeps its booked base (and its meals) and
		takes the discount off it (pricing.discount_night, the same as at
		booking); a night on the folio keeps what it holds. Meals, cleaning,
		pets and the voucher stay at their booked price; the room's tax, the
		extra guests' tax and the levy follow the new room rate. Returns the
		rows, the totals and the quote snapshot the save writes, so a preview
		(kamra.api.discount_preview) is exactly what the save persists.
		Nothing is written."""
		import json
		from decimal import ROUND_HALF_UP, Decimal

		from kamra.folio import charged_nights
		from kamra.pricing import (
			_dec,
			billing_room_type,
			contract_night_tariff,
			discount_night,
			effective_rate_currency,
			entry_rate,
			night_rate_places,
			nightly_billing_room_types,
			normalize_discounts,
			property_currency,
			rates_include_tax,
			room_gst_rate,
			round_rate_amount,
			saved_contract_tariff,
		)
		tariff = (saved_contract_tariff(self).get("tariff")
		          if flt(self.get("agreed_rate")) > 0 and not self.agreed_rate_overrides() else None)
		rate_cur = effective_rate_currency(self.property, contract_tariff=tariff, rate_plan=self.get("rate_plan"))
		disc = normalize_discounts(
			self.get("discount_type"), self.get("discount_value"),
			self.night_discount_inputs(),
			self.check_in_date, self.check_out_date,
			property=self.property,
			discount_currency=self.get("discount_currency"),
			rate_currency=rate_cur,
			inherit_stay_currency=False,
		)
		try:
			snap = json.loads(self.quote_snapshot) if self.get("quote_snapshot") else {}
		except (TypeError, ValueError):
			snap = {}
		snap = snap if isinstance(snap, dict) else {}
		quoted = {n["date"]: n for n in snap.get("nightly") or [] if n.get("date")}
		charged = charged_nights(self.name)
		if disc:
			from kamra.packages import reservation_package_id
			from kamra.pricing import validate_package_discount

			validate_package_discount(disc, (day for day in self.stay_nights()
			                          if day not in charged and reservation_package_id(self, day, snapshot=snap)))
		stay = (disc or {}).get("stay")
		stay_cur = (disc or {}).get("stay_currency")
		own = (disc or {}).get("nights") or {}
		inclusive = rates_include_tax(self.property)
		places = night_rate_places(self.property)
		unit = Decimal(1).scaleb(-places)
		plan_step = _dec(frappe.db.get_value("Rate Plan", self.rate_plan, "rounding_step")) if self.get("rate_plan") else Decimal(0)
		room_types = nightly_billing_room_types(self)
		default_room_type = billing_room_type(self)
		over_cap = _dec(self.get("over_capacity_charge"))
		prop = frappe.get_cached_doc("Property", self.property)
		levy_pct = _dec(prop.get("room_levy_percent")) / Decimal(100)
		levy_taxed = cint(prop.get("room_levy_taxable")
		                  if prop.get("room_levy_taxable") is not None else 1)

		restored_bases = self.card_entry_bases() if self.flags.get("kamra_restore_contract_rate") else {}
		rows, effective = [], {}
		d_room = d_tax = d_oc_tax = d_levy = d_levy_tax = Decimal(0)
		for r in sorted(self.get("night_rates") or [], key=lambda r: getdate(r.stay_date)):
			row = {f: r.get(f) for f in NIGHT_ROW_FIELDS}
			day = str(getdate(r.stay_date))
			row["stay_date"] = day
			rows.append(row)
			mine = own.get(day)
			if mine:
				kind, value = mine["type"], mine["value"]
				eff_cur = mine.get("currency") if kind == "Amount" else None
			else:
				kind, value = stay or (None, Decimal(0))
				eff_cur = stay_cur if kind == "Amount" else None
			effective[day] = (kind, float(value), "night" if mine else ("stay" if kind else None), eff_cur)
			if day in charged:
				continue  # on the folio: it keeps what it holds
			rate, gst, off = _dec(r.rate), _dec(r.gst_rate), _dec(r.discount_amount)
			base = _dec(r.base_rate) if flt(r.get("base_rate")) else rate
			# the night's booked base on the desk's basis, and its tax rate
			night = quoted.get(day, {})
			sold_gross = night.get("sold_room_gross") if inclusive else None
			entry = (_dec(sold_gross) if sold_gross is not None else entry_rate(rate, gst, inclusive, places)) + off
			rt = frappe.get_cached_doc("Room Type", room_types.get(day, default_room_type))
			base_gst = room_gst_rate(self.property, rt, entry + over_cap) if off else gst
			if day in restored_bases:
				entry = _dec(restored_bases[day])
				base_gst = room_gst_rate(self.property, rt, entry + over_cap)
				base = (entry / (Decimal(1) + base_gst / Decimal(100))).quantize(
					unit, rounding=ROUND_HALF_UP) if inclusive else entry
				row["quoted_base_rate"] = float(base)
			net, new_gst, new_off = discount_night(
				self.property, rt, base, base_gst, entry,
				kind, value, inclusive, over_cap, day,
				tariff_night=contract_night_tariff(tariff, day, allow_stepped=True),
				discount_currency=eff_cur,
				plan_rounding_step=plan_step,
			)
			row.update(rate=float(net), gst_rate=float(new_gst), base_rate=float(base),
			           discount_amount=float(new_off))
			# The desk edits the locked tariff. Compare the posted components
			# on each side so a fully discounted night also releases its levy.
			if cint(snap.get("room_levy_inclusive")):
				from kamra.ledger import minor_unit
				from kamra.pricing import inclusive_levy_night
				unit_home = minor_unit(self.property)
				old = inclusive_levy_night(entry - off, gst, prop, unit_home)
				new = inclusive_levy_night(entry - new_off, new_gst, prop, unit_home)
				d_room += new[0] - old[0]
				d_tax += new[1] - old[1]
				d_levy += new[2] - old[2]
				d_levy_tax += new[3] - old[3]
				night.update(room_net=float(new[0]), room_tax=float(new[1]), levy_net=float(new[2]), levy_tax=float(new[3]))
				if inclusive:
					night["sold_room_gross"] = float(entry - new_off)
				d_oc_tax += over_cap * (new_gst - gst) / 100
				continue
			d_room += net - rate
			if inclusive and (sold_gross is not None or new_off):
				old_tax = _dec(sold_gross) - rate if sold_gross is not None else rate * gst / Decimal(100)
				gross = entry - new_off
				d_tax += (gross - net) - old_tax
				night["sold_room_gross"] = float(gross)
			else:
				d_tax += (net * new_gst - rate * gst) / Decimal(100)
			# The folio posts the extra bed at its agreed net even on inclusive stays.
			d_oc_tax += over_cap * (new_gst - gst) / Decimal(100)
			if levy_pct:
				d_levy += (net - rate) * levy_pct
				if levy_taxed:
					d_levy_tax += (net * new_gst - rate * gst) * levy_pct / Decimal(100)

		voucher = self.booked_voucher_discount(snap)
		currency = property_currency(self.property)
		raw_before = _dec(self.amount_before_tax) + d_room + d_levy
		snap_items = snap.get("line_items") if isinstance(snap.get("line_items"), list) else None
		if snap_items and not voucher:
			base_tax = sum((_dec(li.get("tax_amount")) for li in snap_items), Decimal(0))
		else:
			base_tax = _dec(self.tax_amount)
		raw_tax = base_tax + d_tax + d_oc_tax + d_levy_tax
		if raw_tax:
			after_dec = round_rate_amount(raw_before + raw_tax, 0, "Nearest", currency)
			tax_dec = after_dec - raw_before
			before_dec = raw_before
		else:
			before_dec = raw_before
			after_dec = raw_before
			tax_dec = Decimal(0)
		before, tax, after = float(before_dec), float(tax_dec), float(after_dec)
		base_total = sum(
			flt(quoted.get(r["stay_date"], {}).get("sold_room_gross", entry_rate(r["rate"], r["gst_rate"], inclusive, places)))
			+ flt(r["discount_amount"]) for r in rows
		)
		off_total = round(sum(flt(r["discount_amount"]) for r in rows), places)
		snap.update(self._rediscounted_snapshot(
			snap, rows, effective, voucher, off_total, round(base_total, places),
			places=places,
			room=float(d_room), room_tax=float(d_tax), over_cap=0,
			over_cap_tax=float(d_oc_tax), levy=float(d_levy), levy_tax=float(d_levy_tax),
			before=before, tax=tax, after=after))
		return {"rows": rows, "amount_before_tax": before, "tax_amount": tax,
		        "amount_after_tax": after, "voucher_discount": voucher,
		        "discount_total": off_total, "snapshot": snap}

	def booked_voucher_discount(self, snap: dict | None = None) -> float:
		"""The voucher part of the booking's discount, as it was priced."""
		from kamra.folio import voucher_discount
		from kamra.pricing import night_rate_places
		if snap and "voucher_discount" in snap:
			return round(max(flt(snap.get("voucher_discount")), 0), night_rate_places(self.property))
		return voucher_discount(self)

	@staticmethod
	def _rediscounted_snapshot(snap: dict, rows: list, effective: dict, voucher: float,
	                           off_total: float, base_total: float, places: int = 2, **d) -> dict:
		"""The booking's quote snapshot after an in-place discount change: the
		nights, the room line and the totals follow it; every other line
		(meals, cleaning, pets) is the booked one."""
		nightly = {str(n.get("date")): dict(n) for n in snap.get("nightly") or []}
		out_nights = []
		for r in rows:
			kind, value, source, eff_cur = effective[r["stay_date"]]
			n = nightly.get(r["stay_date"], {"date": r["stay_date"]})
			n.update(rate=flt(r["rate"]), gst_rate=flt(r["gst_rate"]), base_rate=flt(r["base_rate"]),
			         quoted_base_rate=flt(r.get("quoted_base_rate")),
			         discount_type=kind, discount_value=value, discount_currency=eff_cur,
			         discount_source=source, discount_amount=flt(r["discount_amount"]))
			out_nights.append(n)
		old_off = flt(snap.get("reservation_discount_total"))
		lines = [dict(li) for li in snap.get("line_items") or []]
		for li in lines:
			if li.get("component") == "accommodation":
				li["amount"] = round(flt(li.get("amount")) + d["room"], places)
				li["tax_amount"] = round(flt(li.get("tax_amount")) + d["room_tax"], places)
				li["base_amount"], li["reservation_discount"] = base_total, off_total
			elif li.get("component") == "over_capacity":
				li["amount"] = round(flt(li.get("amount")) + d["over_cap"], places)
				li["tax_amount"] = round(flt(li.get("tax_amount")) + d["over_cap_tax"], places)
			elif li.get("component") == "room_levy":
				li["amount"] = round(flt(li.get("amount")) + d["levy"], places)
				li["tax_amount"] = round(flt(li.get("tax_amount")) + d["levy_tax"], places)
		totals = dict(snap.get("totals") or {})
		totals.update(
			subtotal=round(flt(totals.get("subtotal")) + d["room"] + d["over_cap"] + d["levy"]
			               + off_total - old_off, places),
			discount=round(voucher + off_total, places), tax=d["tax"], total=d["after"])
		return {
			"nightly": out_nights, "line_items": lines, "totals": totals,
			**({"tariff_net_total": sum(flt(r["rate"]) for r in rows)} if snap.get("room_levy_inclusive") else {}),
			"room_total": round(flt(snap.get("room_total")) + d["room"], places),
			"over_capacity_total": round(flt(snap.get("over_capacity_total")) + d["over_cap"], places),
			"room_levy": round(flt(snap.get("room_levy")) + d["levy"], places),
			"room_base_total": base_total, "reservation_discount_total": off_total,
			"voucher_discount": voucher, "discount": round(voucher + off_total, places),
			"amount_before_tax": d["before"], "tax_amount": d["tax"], "amount_after_tax": d["after"],
			# when the discount was last changed on the booked nights
			"rediscounted_at": str(now_datetime()),
		}

	def apply_rediscount(self, plan: dict, key: str | None):
		"""Put an in-place discount change on the booking: its nights, its
		totals and its snapshot (rediscount_locked_nights)."""
		import json

		from kamra.pricing import night_rate_places
		places = night_rate_places(self.property)
		self.set("night_rates", plan["rows"])
		self.amount_before_tax = plan["amount_before_tax"]
		self.tax_amount = plan["tax_amount"]
		self.amount_after_tax = plan["amount_after_tax"]
		self.discount_amount = round(plan["voucher_discount"] + plan["discount_total"], places)
		if hasattr(self, "quote_snapshot"):
			snap = dict(plan["snapshot"])
			snap["idempotency_key"] = getattr(self, "idempotency_key", None)
			self.quote_snapshot = json.dumps(snap, default=str)
		self.flags.rate_change_lines = []
		self.rate_lock_key = key
		self._apply_commission()

	def apply_quote(self, q: dict, key: str | None):
		"""Put a quote on the booking: its amounts, the immutable snapshot and
		the locked nightly rates, under the lock key of the inputs it priced."""
		from kamra.pricing import night_rate_places
		places = night_rate_places(self.property)
		self.amount_before_tax = q["amount_before_tax"]
		self.tax_amount = q["tax_amount"]
		self.amount_after_tax = q["amount_after_tax"]
		# Persist immutable quote snapshot (ADR-008).
		if hasattr(self, "quote_snapshot"):
			import json
			snap = dict(q)
			snap["idempotency_key"] = getattr(self, "idempotency_key", None)
			self.quote_snapshot = json.dumps(snap, default=str)
		# nights already charged keep what the folio holds for them (or
		# get their adjustment lines): the totals follow the same nights
		d_base, d_tax = self.set_night_rates(q)
		if d_base or d_tax:
			from decimal import Decimal

			from kamra.pricing import property_currency, round_rate_amount
			base_dec = Decimal(str(self.amount_before_tax or 0)) + Decimal(str(d_base))
			tax_dec = Decimal(str(self.tax_amount or 0)) + Decimal(str(d_tax))
			currency = property_currency(self.property)
			if tax_dec:
				total_dec = round_rate_amount(base_dec + tax_dec, 0, "Nearest", currency)
				tax_dec = total_dec - base_dec
			else:
				total_dec = base_dec
			self.amount_before_tax = float(base_dec)
			self.tax_amount = float(tax_dec)
			self.amount_after_tax = float(total_dec)
		# the booking's discount is its nights' (charged ones as the folio
		# holds them) plus the voucher - never the quote's, which may count a
		# discount a billed night never got
		voucher = q.get("voucher_discount")
		if voucher is None:
			voucher = flt(q.get("discount")) - flt(q.get("reservation_discount_total"))
		self.discount_amount = round(flt(voucher) + sum(
			flt(r.get("discount_amount")) for r in self.get("night_rates") or []), places)
		self.rate_lock_key = key
		self._apply_commission()

	def set_night_rates(self, q: dict) -> tuple[float, float]:
		"""Lock the quote's nights on the booking - the rates the folio bills.

		Nights already charged to the folio are held by the property's
		rate-change policy (hold_charged_nights); returns what that changes
		in the quote's totals (before tax, tax). Lines it decides to post
		wait in flags until on_update."""
		rows = self.quote_night_rows(q)
		hold = self.hold_charged_nights(
			rows, correct=bool(self.flags.get("correct_charged_nights")))
		self.flags.rate_change_lines = hold["lines"]
		self.set("night_rates", rows)
		return hold["base"], hold["tax"]

	def quote_night_rows(self, q: dict) -> list[dict]:
		"""The quote's nights as night-rate rows.

		A rate plan works on the stay total, so each night carries its share
		of the planned total (same spread as pricing.plan_stay_nights) - or,
		when the plan rounds, the night's own rounded price (planned_rate) -
		and the last night absorbs rounding so the nights add up to the
		quote's room total exactly - to the currency's decimals, never fewer
		than two (pricing.night_rate_places)."""
		from decimal import ROUND_HALF_UP, Decimal

		from kamra.pricing import _dec, entry_rate, night_rate_places, rates_include_tax

		places = night_rate_places(self.property)
		unit = Decimal(1).scaleb(-places)
		q9 = Decimal("0.000000001")
		nightly = q.get("nightly") or []
		plan_free = sum((_dec(n["rate"]) for n in nightly), Decimal(0))
		room_total = _dec(q.get("tariff_net_total", q.get("room_total")))
		factor = room_total / plan_free if plan_free else Decimal(1)
		meal = 0.0
		if self.meal_plan:
			mp = frappe.db.get_value(
				"Meal Plan", self.meal_plan,
				["price_per_adult", "price_per_child"], as_dict=True) or {}
			meal = ((self.adults or 1) * float(mp.get("price_per_adult") or 0)
			        + (self.children or 0) * float(mp.get("price_per_child") or 0))
		inclusive = rates_include_tax(self.property)
		# what each night's cut is measured from: under an agreed rate that
		# overrides the rate code, the rate code's amount; else the night's
		# own base before the desk's discount
		codes = self.rate_code_amounts() if flt(self.get("agreed_rate")) > 0 else {}
		rows, running = [], Decimal(0)
		for i, n in enumerate(nightly):
			if q.get("reservation_discount_total") or q.get("rediscounted_at"):
				# Older snapshots can retain the plan price from before the desk discount.
				raw_rate = _dec(n["rate"])
			else:
				raw_rate = _dec(n["planned_rate"]) if "planned_rate" in n else _dec(n["rate"]) * factor
			rate_dec = raw_rate.quantize(unit, rounding=ROUND_HALF_UP)
			# a zero-priced room's spread nights carry planned_rate: they absorb too
			if i == len(nightly) - 1 and (plan_free or "planned_rate" in n):
				rate_dec = (room_total - running).quantize(unit, rounding=ROUND_HALF_UP)
			running += rate_dec
			rate = float(rate_dec)
			# gross, discount and net side by side (the discounted quote's
			# nights are already at night_rate_places, so the discount is exact)
			off = float(_dec(n.get("discount_amount")).quantize(unit, rounding=ROUND_HALF_UP))
			own = n.get("night_discount") or {}
			code = codes.get(str(n["date"]))
			if code is None:
				code = flt(n.get("rate_code_amount")) or (
					float(entry_rate(rate_dec, n.get("gst_rate"), inclusive, places)) + off)
			base_dec = (
				_dec(n.get("base_rate") or rate_dec).quantize(unit, rounding=ROUND_HALF_UP)
				if off else rate_dec
			)
			quoted_base = (
				float(_dec(n["quoted_base_rate"]).quantize(q9, rounding=ROUND_HALF_UP))
				if n.get("quoted_base_rate") is not None
				else float(raw_rate.quantize(q9, rounding=ROUND_HALF_UP))
			)
			rows.append({
				"stay_date": n["date"],
				**({"levy_components": n} if "levy_net" in n else {}),
				**({"sold_room_gross": n["sold_room_gross"]} if "sold_room_gross" in n else {}),
				"rate": rate,
				"gst_rate": float(n.get("gst_rate") or 0),
				"meal_amount": n.get("locked_meal_amount", meal),
				"demand_premium_pct": float(n.get("demand_premium_pct") or 0),
				# what the desk typed for the night (0: Kamra priced it)
				"hand_price": float(n.get("typed_price") or 0),
				"rate_code_amount": float(_dec(code).quantize(unit, rounding=ROUND_HALF_UP)),
				# the night's base before tax (on a tax-inclusive slab the
				# discount is on the gross, so the base is the quote's own)
				"base_rate": float(base_dec),
				"quoted_base_rate": quoted_base,
				"discount_amount": off,
				# the night's own Daily Details discount; blank follows the stay
				"discount_type": own.get("discount_type"),
				"discount_value": float(own.get("discount_value") or 0),
				"discount_currency": own.get("discount_currency"),
				"discount_reason": own.get("discount_reason"),
				"fixed_rate": cint(own.get("fixed_rate")),
			})
		return rows

	def posted_agreed_entry(self, charged):
		"""Translate a foreign agreed price at this room night's original posting rate."""
		currency = self.flags.get("rate_override_currency")
		if not currency or currency != charged.get("contract_currency") or flt(charged.get("contract_fx_rate")) <= 0:
			return None
		from decimal import Decimal

		from kamra.pricing import property_currency, round_rate_amount
		entry = Decimal(str(self.flags.rate_override_amount)) * Decimal(str(charged["contract_fx_rate"]))
		return float(round_rate_amount(entry, 0, "Nearest", property_currency(self.property)))

	def hold_charged_nights(self, rows: list[dict], correct: bool = False) -> dict:
		"""Apply the property's rate-change policy to the nights already
		charged (kamra.settings charged_night_rate_change). Nobody changes
		the rate of a night on the folio in place:

		- Keep charged nights (default): the night keeps what the folio
		  holds; only nights still to come take the new rate.
		- Credit the difference: a lower new rate is credited per night
		  (one Rate Adjustment line, taxed like the night); a higher one is
		  kept, as with Keep.
		- Post the difference today: a signed adjustment for each changed night,
		  with the original service date and the current business date.
		- Correct back-dated rates: as Keep, except inside the dedicated
		  correction (correct=True), which reverses each changed night and
		  posts it again at the new rate.

		Mutates `rows` so each charged night carries what the folio will
		hold for it; a night it keeps is history (OPERA's posted Daily
		Details): it keeps the base, discount and rate-code amount it was
		charged with. Returns {base, tax} - the change against the quote's
		totals - plus `lines` to post and `nights` for a preview."""
		out = {"base": 0.0, "tax": 0.0, "lines": [], "nights": [],
		       "policy": None}
		if self.is_new() or not rows:
			return out
		from kamra.folio import charged_nights
		charged = charged_nights(self.name)
		move_cutoff = self.flags.get("kamra_move_cutoff")
		if not charged and not move_cutoff:
			return out
		# the nights as they are locked now, before this quote replaces them
		held = {str(getdate(r.stay_date)): r for r in self.get("night_rates") or []
		        if r.get("stay_date")}
		from kamra.settings import get_setting
		policy = "Keep charged nights" if move_cutoff else get_setting(
			self.property, "charged_night_rate_change")
		post_today = policy == "Post the difference today" and self.flags.get("post_rate_difference")
		out["policy"] = policy
		from kamra.pricing import entry_rate, night_rate_places, rates_include_tax
		inclusive = rates_include_tax(self.property)
		places = night_rate_places(self.property)
		tol = 10 ** -places
		prop = frappe.get_cached_doc("Property", self.property)
		levy_pct = flt(prop.get("room_levy_percent")) / 100
		levy_fixed = flt(prop.get("room_levy_per_night"))
		levy_taxed = cint(prop.get("room_levy_taxable")
		                  if prop.get("room_levy_taxable") is not None else 1)
		for row in rows:
			night = str(row["stay_date"])
			c = charged.get(night)
			was = held.get(night)
			if not c and move_cutoff and night < move_cutoff and was is not None:
				base, gst = flt(was.rate), flt(was.gst_rate)
				levy = base * levy_pct + levy_fixed
				c = {"base": base, "gst_rate": gst, "levy_base": levy,
				     "levy_tax": levy * gst / 100 if levy_taxed else 0}
			if not c:
				continue
			parts = row.get("levy_components")
			new = flt(parts["room_net"] if parts else row["rate"])
			new_gst = flt(row["gst_rate"])
			base, gst = c["base"], c["gst_rate"]
			quoted_net = new
			posted_entry = self.posted_agreed_entry(c) if post_today else None
			quoted_gross = row.get("sold_room_gross")
			target_tax = parts["room_tax"] if parts else None
			if post_today and parts:
				# The levy (and its VAT) stays on the closed night. The Room
				# adjustment carries the rest of the agreed desk price.
				from decimal import ROUND_HALF_UP

				from kamra.ledger import minor_unit
				from kamra.pricing import _dec

				quoted_room = _dec(new) + (_dec(target_tax) if inclusive else 0)
				retained = _dec(c["levy_base"]) + (_dec(c["levy_tax"]) if inclusive else 0)
				entry = (_dec(posted_entry) if posted_entry is not None else
				         quoted_room + _dec(parts["levy_net"]) + (_dec(parts["levy_tax"]) if inclusive else 0))
				room_entry = entry - retained
				if room_entry != quoted_room:
					if inclusive:
						room_rate = gst if posted_entry is not None else new_gst
						unit = minor_unit(self.property)
						net = (room_entry / (1 + _dec(room_rate) / 100)).quantize(unit, rounding=ROUND_HALF_UP)
						new, target_tax = float(net), float(room_entry - net)
					else:
						new = float(room_entry)
			elif posted_entry is not None and not self.flags.get("manual_agreed_rate"):
				new = round(posted_entry / (1 + gst / 100 if inclusive else 1), places)
			changed = round(new - base, places) != 0 if post_today else abs(new - base) >= tol
			tax_delta = None
			if post_today and inclusive and (quoted_gross is not None or posted_entry is not None or parts):
				if not parts:
					target_tax = (posted_entry if posted_entry is not None else quoted_gross) - new
				if posted_entry is None or self.flags.get("manual_agreed_rate"):
					gst = new_gst
				tax_delta = round(target_tax - c["tax"], places)
				changed = changed or bool(tax_delta)
			changed = changed or (correct and abs(new_gst - gst) >= 0.01)
			action = "kept" if changed else "same"
			# A share night is a posted allocation, not this reservation's room quote.
			if changed and correct and not c.get("shared"):
				out["lines"] += [
					{"night": night, "folio": c["folio"], "amount": -base,
					 "gst_rate": gst,
					 "description": f"Rate correction: night of {night} reversed at {base:,.2f}"},
					{"night": night, "folio": c["folio"], "amount": round(new, places),
					 "gst_rate": new_gst,
					 "description": f"Rate correction: night of {night} at {new:,.2f}"},
				]
				base, gst, action = new, new_gst, "corrected"
			elif changed and not c.get("shared") and (post_today or (policy == "Credit the difference" and new < base)):
				out["lines"].append(
					{"night": night, "folio": c["folio"],
					 "amount": round(new - base, places), "gst_rate": gst,
					 "description": f"Rate change: night of {night} {base:,.2f} to {new:,.2f}"})
				if post_today:
					line = out["lines"][-1]
					line["requires_rate_reason"] = True
					if posted_entry is not None:
						line.update({k: c[k] for k in ("contract_currency", "contract_fx_rate", "contract_fx_date")})
					if tax_delta is not None:
						line.update(tax_as_posted=1, gst_amount=tax_delta)
				action = "adjust_today" if post_today else "credited"
				base = new
			# the folio's levy for the night stays as posted
			# ponytail: the quote taxes its levy at the stay's average rate;
			# a per-night levy rate here can differ by a rounding paisa
			levy_new = parts["levy_net"] if parts else quoted_net * levy_pct + levy_fixed
			out["base"] += (base - quoted_net) + (c["levy_base"] - levy_new)
			if action == "adjust_today" and tax_delta is not None:
				quoted_tax = parts["room_tax"] if parts else (
					quoted_gross - quoted_net if quoted_gross is not None else quoted_net * new_gst / 100)
				quoted_levy_tax = parts["levy_tax"] if parts else levy_new * new_gst / 100 if levy_taxed else 0
				out["tax"] += c["tax"] + tax_delta - quoted_tax + c["levy_tax"] - quoted_levy_tax
			elif parts:
				room_tax = c.get("tax", parts["room_tax"]) + (base - c["base"]) * gst / 100
				out["tax"] += room_tax - parts["room_tax"] + c["levy_tax"] - parts["levy_tax"]
			else:
				out["tax"] += (base * gst - quoted_net * new_gst) / 100 + c["levy_tax"] - (
					levy_new * new_gst / 100 if levy_taxed else 0)
			if action != "same" or self.flags.get("manual_agreed_rate"):
				out["nights"].append({"date": night, "charged": c["base"],
				                      "new": round(new, places), "delta": round(new - c["base"], places), "action": action,
				                      **({"fx_rate": c["contract_fx_rate"]} if posted_entry is not None else {})})
			# the night's base on the desk's basis, before the folio's figure
			# replaces the quote's
			entry = flt(entry_rate(new, new_gst, inclusive, places)) + flt(row.get("discount_amount"))
			if parts:
				if action == "adjust_today":
					row["rate"] = round(base + c["levy_base"], places)
				elif action == "kept" and was is not None:
					row["rate"], row["gst_rate"] = was.rate, was.gst_rate
			else:
				row["rate"], row["gst_rate"] = round(base, places), gst
			was = held.get(night)
			if action in ("kept", "same") and was is not None and flt(was.get("base_rate")):
				# kept as charged: its base, discount and rate-code amount as
				# billed (a row locked before base_rate existed is worked out below)
				for f in CHARGED_NIGHT_HISTORY:
					if f in row:
						row[f] = flt(was.get(f))
			elif "base_rate" in row:
				# what the folio holds for the night, against the night's base
				off = round(max(entry - flt(entry_rate(row["rate"], gst, inclusive, places)), 0), places)
				row["discount_amount"] = off
				if not inclusive or not off:
					row["base_rate"] = round(row["rate"] + (off if not inclusive else 0), places)
		out["base"], out["tax"] = round(out["base"], places), round(out["tax"], places)
		return out

	def _apply_commission(self):
		if getattr(self, "travel_agent", None):
			pct = frappe.db.get_value(
				"Travel Agent", self.travel_agent, "commission_pct") or 0
			self.commission_amount = float(self.amount_before_tax or 0) * float(pct) / 100
		# ponytail: an OTA booking's commission is set once at booking
		# (channel_manager.set_ota_commission) and kept; a re-price does not
		# rescale it. Store the % on the stay if that ever matters.
		elif not self.get("channel"):
			self.commission_amount = 0

	def unit_for_room(self, room):
		"""Keep a unit move within the booked product, including cross-type member rooms."""
		if not self.sellable_unit:
			return None
		unit = frappe.db.get_value("Sellable Unit", self.sellable_unit,
		                           ["property", "room_type", "unit_kind", "is_active"], as_dict=True)
		before = self.get_doc_before_save()
		changed = self.is_new() or (before and before.sellable_unit != self.sellable_unit)
		if (not unit or unit.property != self.property or unit.room_type != self.room_type
				or (changed and not unit.is_active)):
			frappe.throw(_("The sellable unit does not match the booked room type."))
		if room and frappe.db.get_value("Room", room, "property") != self.property:
			frappe.throw(_("Room {0} is not in this property.").format(room))
		if not room or frappe.db.exists("Sellable Unit Room", {"parent": self.sellable_unit, "room": room}):
			return self.sellable_unit
		if before and before.sellable_unit != self.sellable_unit:
			frappe.throw(_("Select a room in the booked unit."))
		candidates = frappe.db.sql(
			"""SELECT DISTINCT u.name FROM `tabSellable Unit` u
			   JOIN `tabSellable Unit Room` m ON m.parent = u.name
			   WHERE m.room = %s AND u.property = %s AND u.room_type = %s
			     AND u.unit_kind = %s AND u.is_active = 1""",
			(room, self.property, self.room_type, unit.unit_kind))
		if self.is_new() or len(candidates) != 1:
			frappe.throw(_("Select a room in a compatible sellable unit."))
		return candidates[0][0]

	def validate_room_belongs_to_type(self):
		if self.sellable_unit:
			self.sellable_unit = self.unit_for_room(self.room)
			return
		if not self.room:
			return
		room_type = frappe.db.get_value("Room", self.room, "room_type", for_update=bool(self.flags.share_operation))
		if room_type != self.room_type:
			if any(member.name == self.room for member in self._composite_members()):
				return
			# help the user by naming the rooms they CAN move to: rooms of the
			# reservation's own type that are free for these dates
			from kamra.api import _available_rooms_raw
			free = [
				r.room_number for r in _available_rooms_raw(
					self.property, self.room_type,
					self.check_in_date, self.check_out_date)
				if r.name != self.room
			]
			if free:
				hint = " " + _("Free {0} rooms for these dates: {1}.").format(
					self.room_type, ", ".join(free))
			else:
				hint = " " + _("No {0} rooms are free for these dates.").format(
					self.room_type)
			frappe.throw(
				_("Room {0} belongs to {1}, not {2}.").format(
					self.room, room_type, self.room_type
				) + hint
			)

	def validate_no_overlap(self):
		"""A physical room can hold one booking or share group per night.

		This check is the seed of Kamra's no-overbooking guarantee: it runs
		on every insert/update, regardless of whether a human or an AI agent
		created the booking.
		"""
		if not (self.room or self.sellable_unit) or self.status in (
			"Cancelled", "No Show", "Checked Out", "Waitlist",
			"Inquiry", "Quoted", "Requested",
		):
			return
		# serialize concurrent bookings for the same room: the row lock
		# makes the second transaction wait, and the locking read below
		# then sees the first one's committed reservation — check-then-
		# insert alone would let two simultaneous requests both pass
		rooms = self._physical_rooms()
		if not rooms:
			return
		frappe.db.sql("SELECT name FROM `tabRoom` WHERE name IN %s ORDER BY name FOR UPDATE", (rooms,))
		conflict = self._conflicting_stay(rooms)

		if conflict:
			frappe.throw(
				_("Room {0} is already booked ({1}) for these dates.").format(
					self.room or self.sellable_unit, conflict.name
				),
				title=_("Double booking blocked"),
				exc=InventoryRefused,
			)

	def _conflicting_stay(self, rooms):
		"""Nightly sale and physical handover use the same occupied room footprint."""
		from kamra.reservation_state import LIVE_STATUSES
		rows = frappe.db.sql(
			"""
			SELECT name, guest_name FROM `tabReservation`
			WHERE property = %(property)s
			  AND (room IN %(rooms)s OR EXISTS (
			    SELECT 1 FROM `tabReservation Occupied Room` p WHERE p.parent=`tabReservation`.name AND p.room IN %(rooms)s)
			    OR (NOT EXISTS (SELECT 1 FROM `tabReservation Occupied Room` p WHERE p.parent=`tabReservation`.name)
			        AND sellable_unit IN (SELECT parent FROM `tabSellable Unit Room` WHERE room IN %(rooms)s)))
			  AND name NOT IN (%(name)s, %(pending)s) AND status IN %(statuses)s
			  AND NOT (%(share)s != '' AND IFNULL(share_group_id, '') = %(share)s AND room <=> %(room)s)
			  AND check_in_date < GREATEST(%(check_out)s, DATE_ADD(%(check_in)s, INTERVAL 1 DAY))
			  AND GREATEST(check_out_date, DATE_ADD(check_in_date, INTERVAL 1 DAY)) > %(check_in)s
			LIMIT 1 FOR UPDATE
			""", {"property": self.property, "rooms": rooms, "name": self.name or "new",
			      "check_in": self.check_in_date, "check_out": self.check_out_date,
			      "pending": self.flags.get("kamra_swap_reservation") or "",
			      "share": self.share_group_id or "", "room": self.room,
			      "statuses": LIVE_STATUSES},
			as_dict=True)
		return rows[0] if rows else None

	def validate_itinerary_leg(self):
		"""A leg of an itinerary can't overlap another live leg of the same
		trip - the guest can't sleep in two hotels on one night. Runs on
		every save, so amend_stay on one leg is held to it too.

		The link itself is kamra.crs's alone (it sets it with db.set_value
		when it books a leg): a save that adds, moves or drops it, from
		/api/resource say, is refused."""
		previous = None if self.is_new() else self.get_doc_before_save()
		if (self.get("itinerary") or None) != ((previous and previous.get("itinerary")) or None):
			frappe.throw(_("A stay joins or leaves a trip only through the "
			               "trip itself."), frappe.PermissionError)
		from kamra.reservation_state import holds_inventory
		if self.get("itinerary") and holds_inventory(self.status):
			from kamra.crs import assert_leg_fits
			assert_leg_fits(self.itinerary, self.check_in_date,
			                self.check_out_date, self.name, self.property)

	def validate_room_vacant(self):
		"""One guest in a room at a time. The night-based overlap guard lets a
		new stay start on another stay's departure date - right for bookings,
		since the departing guest will be gone by then - but a guest still
		Checked In has not gone. Checking in (or moving in-house) to a room
		whose occupant has not checked out yet is refused until they do."""
		before = self.get_doc_before_save()
		reversing = bool(self.status == "Confirmed" and before and before.status == "Checked In")
		if reversing:
			# The release uses the original rooms. The reconfirmed booking claims
			# the current members. Check both under the property inventory lock.
			rooms = set(before._occupied_rooms(checking_in=False, for_update=True))
			rooms.update(self._occupied_rooms(checking_in=False, for_update=True))
		else:
			if self.status != "Checked In" or (before and before.status == "Checked In"
					and before.room == self.room and before.sellable_unit == self.sellable_unit):
				return
			rooms = self._occupied_rooms(for_update=True)
		if not rooms:
			return
		occupant = frappe.db.sql(
			"""
			SELECT b.name, b.guest_name, b.room FROM `tabReservation` b
			WHERE b.property=%(property)s AND b.name NOT IN (%(name)s, %(swap)s)
			  AND (b.room IN %(rooms)s OR EXISTS (
			      SELECT 1 FROM `tabReservation Occupied Room` p WHERE p.parent=b.name AND p.room IN %(rooms)s)
			      OR (NOT EXISTS (SELECT 1 FROM `tabReservation Occupied Room` p WHERE p.parent=b.name) AND EXISTS (
			      SELECT 1 FROM `tabSellable Unit Room` m
			      JOIN `tabSellable Unit` u ON u.name=m.parent AND u.unit_kind='composite'
			      WHERE u.property=b.property AND u.name=b.sellable_unit AND m.room IN %(rooms)s)))
			  AND (%(share)s = '' OR IFNULL(b.share_group_id, '') != %(share)s)
			  AND status = 'Checked In'
			LIMIT 1
			FOR UPDATE
			""",
			{"rooms": tuple(rooms), "property": self.property, "name": self.name or "new",
			 "share": self.get("share_group_id") or "", "swap": self.flags.get("kamra_swap_reservation") or ""},
			as_dict=True,
		)
		if occupant:
			occupant = occupant[0]
			room = occupant.room if occupant.room in rooms else self.room
			room_no = (frappe.db.get_value("Room", room, "room_number") or room) if room else self.sellable_unit or self.room_type
			frappe.throw(
				_("Room {0} is still occupied by {1} ({2}). Check them out "
				  "first, or choose another room.").format(
					room_no or self.sellable_unit, occupant.guest_name or occupant.name,
					occupant.name),
				title=_("Room still occupied"),
				exc=InventoryRefused,
			)

	def validate_villa_lockout(self):
		if self.status in (
			"Cancelled", "No Show", "Checked Out", "Waitlist",
			"Inquiry", "Quoted", "Requested",
		) or not self.room_type:
			return

		conflict = villa_lockout_conflict(
			self.property, self.room_type, self.check_in_date,
			self.check_out_date, exclude=self.name, for_update=True)
		if not conflict:
			return
		if is_entire_place(self.room_type):
			frappe.throw(
				_("This property cannot be booked as an Entire Villa for these dates because an individual room is already booked at {0} under Reservation {1}.").format(
					self.property, conflict
				),
				title=_("Double Booking Blocked"),
				exc=InventoryRefused,
			)
		frappe.throw(
			_("This room cannot be booked for these dates because the Entire Villa is already booked at {0} under Reservation {1}.").format(
				self.property, conflict
			),
			title=_("Double Booking Blocked"),
			exc=InventoryRefused,
		)

	def _check_out_only_through_check_out(self):
		"""A stay becomes Checked Out only through kamra.api.check_out, which
		refuses while the bill is unpaid or laundry / a restaurant bill is
		still open. A status edit (Desk form, REST) would skip all of it."""
		previous = self.get_doc_before_save()
		if (previous and previous.status != "Checked Out"
				and self.status == "Checked Out" and not self.flags.kamra_check_out):
			frappe.throw(_("Use Check out to check a guest out: it makes sure every "
			               "bill is cleared first."), title=_("Check out"))

	def on_update(self):
		sign = self.flags.pop("kamra_restriction_approved", None)
		if sign:
			from kamra.savings import log_action
			approver, reason, violations = sign
			log_action("stay_restriction_override", "Reservation", self.name, self.property,
			           rationale=reason, approver=approver, after_snapshot={"violations": violations}, strict=True)
		self.log_comp_sign_off()
		lines = self.flags.pop("rate_change_lines", None)
		if lines:
			from kamra.folio import post_rate_lines
			audit = self.flags.get("rate_adjustment_audit")
			if not audit and any(line.get("requires_rate_reason") for line in lines):
				frappe.throw(_("Use Change rate and select a Rate Change reason to post the difference today."))
			if audit:
				for line in lines:
					line["description"] += f" · {audit}"
			post_rate_lines(self, lines)
		from kamra import stay_window
		stay_window.apply(self)
		previous = self.get_doc_before_save()
		old_status = previous.status if previous else None
		if self.status == old_status:
			if self.status == "Checked In" and any(self.has_value_changed(field) for field in (
				"adults", "children", "meal_plan", "check_out_date", "check_in_date",
				"rate_plan", "agreed_rate", "room_type", "share_group_id",
			)):
				from kamra.business_date import get_business_date
				from kamra.folio import refresh_allowances
				from kamra.packages import _carries_forward_within_stay, void_unsold_provisional
				if self.has_value_changed("check_in_date"):
					void_unsold_provisional(self, through=add_days(self.check_in_date, -1))
				if self.has_value_changed("check_out_date") and _carries_forward_within_stay(self):
					frappe.db.set_value("Reservation Package Allowance",
						{"reservation": self.name, "status": ("in", ["Open", "Consumed"])},
						"valid_until", self.check_out_date)
				refresh_allowances(self, max(getdate(self.check_in_date), getdate(get_business_date(self.property))))
			return
		if self.status == "Cancelled" or (old_status == "Checked In" and self.status == "Confirmed"):
			from kamra.packages import void_unsold_provisional
			void_unsold_provisional(self)
		if self.status == "Checked In" and old_status == "Checked Out":
			self.handle_reinstate()
		elif self.status == "Checked In":
			self.handle_check_in()
		elif previous and self.status == "Checked Out":
			# Importing a departed stay is not a checkout transition.
			self.handle_check_out()
		elif self.status == "Confirmed" and old_status in (
			"Held", "Pending Payment", "Requested", "Waitlist",
		):
			self._notify_confirmed()

	def _notify_confirmed(self):
		from kamra import whatsapp
		if whatsapp.has_connection(self.property):
			frappe.enqueue(
				"kamra.whatsapp.notify_booking_confirmed",
				reservation=self.name, queue="short",
				enqueue_after_commit=True,
			)
	def _composite_members(self, *, for_update=False):
		if self.get("occupied_members"):
			return frappe.db.sql("""SELECT name, room_number, housekeeping_status, 1 AS is_active
				FROM `tabRoom` WHERE property=%s AND name IN %s ORDER BY name"""
				+ (" FOR UPDATE" if for_update else ""),
				(self.property, tuple(m.room for m in self.occupied_members)), as_dict=True)
		if not self.sellable_unit:
			return []
		return frappe.db.sql("""
			SELECT r.name, r.room_number, r.housekeeping_status, u.is_active
			FROM `tabSellable Unit` u JOIN `tabSellable Unit Room` m ON m.parent=u.name
			JOIN `tabRoom` r ON r.name=m.room AND r.property=u.property
			WHERE u.name=%s AND u.property=%s AND u.room_type=%s AND u.unit_kind='composite'
			ORDER BY m.idx""" + (" FOR UPDATE" if for_update else ""),
			(self.sellable_unit, self.property, self.room_type), as_dict=True)

	def _occupied_rooms(self, checking_in=True, *, for_update=False) -> list[str]:
		"""Resolve the physical rooms held by an individual stay, pinned suite or entire villa."""
		members = self._composite_members(for_update=checking_in or for_update)
		if members:
			for member in members:
				if checking_in and not member.is_active:
					frappe.throw(_("House overbooking limit reached."), exc=InventoryRefused)
				if checking_in and member.housekeeping_status in ("Out of Order", "Out of Service"):
					frappe.throw(_("Room {0} is currently {1} and cannot be assigned.").format(
						member.room_number, _(member.housekeeping_status)), title=_("Room unavailable"))
			return [r.name for r in members]
		if self.room:
			return [self.room]
		if uses_member_rooms(self.property, self.room_type, for_update=for_update):
			return [r.name for r in entire_place_rooms(
				self.property, self.room_type,
				include_out_of_order=not checking_in, for_update=for_update)]
		if checking_in:
			frappe.throw(_("Assign a room before check-in."))
		return []

	def _mark_rooms_occupied(self, rooms):
		"""Keep the current stay's housekeeping requests while a co-sharer is in house."""
		from kamra.housekeeping import clear_stay_room_state
		from kamra.shares import other_sharer_in_house
		for room in rooms:
			if not other_sharer_in_house(self, room):
				clear_stay_room_state(self.property, room)
			frappe.db.set_value("Room", room, "occupancy_status", "Occupied")

	def handle_check_in(self):
		rooms = self._occupied_rooms()
		at = now_datetime()
		self.db_set({"actual_check_in": at, "checked_in_at": at,
		             "checked_in_by": frappe.session.user},
		            update_modified=False)
		# everyone on the register so far arrived with the guest; someone
		# added later gets their own time (api.update_occupants)
		for occ in self.get("occupants") or []:
			if not occ.get("arrived_at"):
				occ.db_set("arrived_at", at, update_modified=False)
		self._mark_rooms_occupied(rooms)
		from kamra.business_date import get_business_date
		from kamra.folio import open_folio, provision_allowances

		open_folio(self)
		day = max(getdate(self.check_in_date), getdate(get_business_date(self.property)))
		if day < getdate(self.check_out_date) or (self.is_day_use and day == getdate(self.check_out_date)):
			provision_allowances(self, day)
		# the advance stops being a deposit the moment the guest is in house:
		# it pays the stay, so it moves to the Guest ledger
		from kamra.ledger import transfer_advances_to_guest
		transfer_advances_to_guest(self.name)
		self.log_action("check_in", minutes_saved=10)

	def handle_reinstate(self):
		"""Back in house after a checkout undone the same day: the rooms are
		occupied again and the checkout clean is dropped. The folios stay as they are (kamra.api.reinstate_checkout
		reopened them)."""
		self.db_set({"actual_check_out": None, "check_out_business_date": None},
		            update_modified=False)
		# occupied again; it stays Dirty (the guest used it) for the next service
		self._mark_rooms_occupied(self._occupied_rooms(checking_in=False))
		for task in frappe.get_all("Housekeeping Task", pluck="name", filters={
				"reservation": self.name, "task_type": "Checkout Clean",
				"status": ("in", ["Pending", "In Progress"])}):
			frappe.delete_doc("Housekeeping Task", task, ignore_permissions=True)

	def handle_check_out(self):
		from kamra.business_date import get_business_date
		self.db_set({"actual_check_out": now_datetime(),
		             "check_out_business_date": get_business_date(self.property)},
		            update_modified=False)
		from kamra.folio import post_remaining_nights
		from kamra.ledger import transfer_advances_to_guest

		post_remaining_nights(self)
		# a no-op unless an advance reached the stay some other way
		transfer_advances_to_guest(self.name)
		from kamra.housekeeping import clear_stay_room_state
		from kamra.shares import other_sharer_in_house
		self.flags.checkout_key_rooms = self._occupied_rooms(checking_in=False)
		for room in self.flags.checkout_key_rooms:
			if other_sharer_in_house(self, room):
				continue
			clear_stay_room_state(self.property, room)
			hk, occ = frappe.db.get_value(
				"Room", room, ["housekeeping_status", "occupancy_status"]) or (None, None)
			if hk in ("Out of Order", "Out of Service"):
				# out of order / out of service: never flipped to Dirty, no checkout clean.
				# Only one that entered OS/OO mid-stay is freed back to Vacant.
				if occ == "Occupied":
					frappe.db.set_value("Room", room, "occupancy_status", "Vacant")
				continue
			frappe.db.set_value(
				"Room",
				room,
				{"occupancy_status": "Vacant", "housekeeping_status": "Dirty"},
			)
			task = frappe.get_doc(
				{
					"doctype": "Housekeeping Task",
					"property": self.property,
					"room": room,
					"task_type": "Checkout Clean",
					"priority": "High",
					"status": "Pending",
					"reservation": self.name,
				}
			)
			task.insert(ignore_permissions=True)
		self.log_action("check_out", minutes_saved=12)

	def log_action(self, action_type, minutes_saved=0):
		from kamra.business_date import get_business_date
		from kamra.savings import log_action

		log_action(
			action_type=action_type,
			reference_doctype="Reservation",
			reference_name=self.name,
			property=self.property,
			minutes_saved=minutes_saved if self.source == "AI Agent" else 0,
			after_snapshot={"room": self.room, "effective_date": str(get_business_date(self.property))}
			if action_type == "check_in" else None,
			rationale=f"Reservation {self.name} moved to {self.status}",
		)
