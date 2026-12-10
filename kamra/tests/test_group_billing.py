"""A group with a main room that pays.

The main room (Group Booking.master_reservation) carries what `master_pays`
covers for every room on one group bill, with no company needed. A room can
opt out (pays_own_charges), liquor routes like any line, the main guest can leave
while the bill stays open, and settle_group_bill closes it. A company group
without a main room bills the company on a group bill anchored to its first
room: OPERA's posting master. That bill is the group's, not the first room's:
the room's own check-out, reinstatement, no-show or check-out sheet leaves it
and its advances alone, and only the group's own settlement closes it.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from werkzeug.wrappers import Request

from kamra import api, ledger
from kamra import folio as folio_mod
from kamra.checkout import settlement_position
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

COMPANY = "UT Group Billing Corp"


class GroupBillingTestCase(AuditTestCase):
	properties = (PROP_A,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.rooms = [make_room(PROP_A, self.rt, n) for n in ("101", "102", "103")]

	def group(self, company=None, master=True, pays="Room only", status="Checked In"):
		gb = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP_A,
			"group_name": "UT Sharma Wedding", "company": company,
			"check_in_date": d(-1), "check_out_date": d(2),
			"status": "Confirmed"}).insert(ignore_permissions=True)
		stays = [make_reservation(PROP_A, self.rt, d(-1), TODAY if i == 0 else d(2),
		                          status=status, room=room,
		                          group_booking=gb.name)
		         for i, room in enumerate(self.rooms)]
		if master:
			gb.db_set({"master_reservation": stays[0].name, "master_pays": pays})
		return gb, stays

	def test_group_checkout_keeps_pending_refund_folio_open(self):
		from decimal import Decimal

		from kamra.settings import write_kv
		from kamra.tests.audit_fixtures import guest_folio

		gb, (res, _, _) = self.group(master=False)
		folio_mod.post_remaining_nights(res)
		bill = guest_folio(res.name)
		balance = frappe.get_doc("Folio", bill).balance
		row = api.add_folio_payment(bill, "Cash", balance + 10)["payments"][-1]["name"]
		write_kv(PROP_A, "checkout_with_pending_refund", 1)
		with patch("kamra.refunds.native_ready", return_value=True), patch(
			"kamra.refunds.active_holds", return_value={row: Decimal("10")}
		):
			result, = ledger.group_checkout(gb.name, reservations=[res.name])["results"]
		self.assertTrue(result.get("ok"), result)
		self.assertEqual(result["deferred_folio"], bill)
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "status"), "Checked Out")
		self.assertEqual(frappe.db.get_value("Folio", bill, "status"), "Open")

	def test_pos_group_master_locks_group_before_folios(self):
		from kamra.pos_interface import pos_post_room_charge
		from kamra.tests.test_routing_instructions import route

		group, stays = self.group()
		bill = folio_mod.open_group_folio(group.name)
		route(["Food & Beverage"], reservation=stays[1].name, target_type="Group Master")
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			posted = pos_post_room_charge(PROP_A, "UT-lock-order", 20, "Dinner", reservation=stays[1].name)
		self.assertEqual(posted["folio"], bill)
		locks = [str(call.args[0]).lower() for call in sql.call_args_list
		         if call.args and "for update" in str(call.args[0]).lower()]
		group_lock = next(i for i, query in enumerate(locks) if "`tabgroup booking`" in query)
		folio_lock = next(i for i, query in enumerate(locks) if "`tabfolio`" in query)
		self.assertLess(group_lock, folio_lock)

	def test_shared_stay_charge_locks_group_before_folios(self):
		group, stays = self.group()
		bill = folio_mod.open_group_folio(group.name)
		stays[1].db_set("share_group_id", "UT-SHARED")
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			posted = self.post(stays[1], "Room", "Shared room night")
		self.assertEqual(posted["folio"], bill)
		locks = [str(call.args[0]).lower() for call in sql.call_args_list
		         if call.args and "for update" in str(call.args[0]).lower()]
		group_lock = next(i for i, query in enumerate(locks) if "`tabgroup booking`" in query)
		folio_lock = next(i for i, query in enumerate(locks) if "`tabfolio`" in query)
		self.assertLess(group_lock, folio_lock)

	def test_extending_shared_advance_bill_locks_group_before_folio_and_charge(self):
		group, (_, stay, _) = self.group()
		stay.db_set({"share_group_id": "UT-SHARED", "share_rate_mode": "Split Equal", "is_share_primary": 1})
		bill = folio_mod.open_group_folio(group.name)
		first = ledger.force_advance_bill(stay.name, "tonight")
		self.assertEqual((first["folio"], first["nights_posted"]), (bill, [TODAY]))
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			extended = ledger.force_advance_bill(stay.name, "entire")
		self.assertEqual((extended["folio"], extended["nights_posted"]), (bill, [d(1)]))
		locks = [str(call.args[0]).lower() for call in sql.call_args_list
		         if call.args and "for update" in str(call.args[0]).lower()]
		group_lock = next(i for i, query in enumerate(locks) if "`tabgroup booking`" in query)
		folio_lock = next(i for i, query in enumerate(locks)
		                  if "`tabfolio`" in query or "`tabfolio charge`" in query)
		self.assertLess(group_lock, folio_lock, locks)

	def test_legacy_group_settlement_does_not_lock_lead_after_group(self):
		group, (lead, stay, _) = self.group()
		bill = self.post(stay, "Room", "Legacy group night")["folio"]
		frappe.db.set_value("Folio", bill, "reservation", lead.name)
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			settled = api.settle_group_bill(group.name, mode="Cash")
		self.assertTrue(settled["closed"])
		locks = [str(call.args[0]).lower() for call in sql.call_args_list
		         if call.args and "for update" in str(call.args[0]).lower()]
		group_lock = next(i for i, query in enumerate(locks) if "`tabgroup booking`" in query)
		self.assertFalse(any("`tabproperty`" in query or "`tabreservation`" in query
		                     for query in locks[group_lock + 1:]), locks)

	def post(self, res, charge_type, desc, amount=1000, alcohol=0):
		return api.post_stay_charge(res.name, charge_type, desc, amount,
		                            is_alcohol=alcohol)

	def test_main_room_pays_room_guest_pays_extras(self):
		_r1, r2 = self.group()[1][:2]
		room = self.post(r2, "Room", "UT R2 night")
		self.assertEqual(room["folio_type"], "Group")
		# the posting master has no stay of its own (OPERA PM), not the main room's
		self.assertIsNone(frappe.db.get_value("Folio", room["folio"], "reservation"))
		self.assertEqual(self.post(r2, "Minibar", "UT R2 minibar", 200)["folio_type"],
		                 "Guest")

	def test_room_that_pays_its_own_keeps_its_room_charge(self):
		r3 = self.group()[1][2]
		api.set_pays_own_charges(r3.name, 1)
		self.assertEqual(self.post(r3, "Room", "UT R3 night")["folio_type"], "Guest")

	def test_liquor_routes_like_any_line(self):
		r2 = self.group(pays="Everything")[1][1]
		self.assertEqual(self.post(r2, "Food & Beverage", "UT lunch", 500)["folio_type"],
		                 "Group")
		self.assertEqual(self.post(r2, "Food & Beverage", "UT whisky", 800, 1)["folio_type"],
		                 "Group")

	def test_main_guest_leaves_and_the_bill_stays_open(self):
		r1, r2 = self.group()[1][:2]
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		self.assertNotIn(bill, [f["name"] for f in settlement_position(r1.name)["folios"]])
		api.check_out(r1.name)
		self.assertEqual(frappe.db.get_value("Reservation", r1.name, "status"),
		                 "Checked Out")
		self.assertEqual(frappe.db.get_value("Folio", bill, "status"), "Open")
		self.assertEqual(self.post(r2, "Room", "UT R2 late night")["folio"], bill)

	def test_partial_collection_retry_returns_first_receipt(self):
		gb, (_, res, _) = self.group()
		bill = self.post(res, "Room", "Night")["folio"]
		attempt = dict(mode="Cash", amount=100, idempotency_key="group-attempt")
		first = api.settle_group_bill(gb.name, **attempt)
		replay = api.settle_group_bill(gb.name, **attempt)
		doc = frappe.get_doc("Folio", bill)
		self.assertEqual((len(doc.payments), doc.balance, replay["balance"]), (1, 900, 900))
		self.assertEqual(first["rows"], [dict(folio=bill, payment=doc.payments[0].name, kind="Payment")])
		self.assertEqual(replay, first)

	def test_legacy_group_receipt_uses_its_own_balance(self):
		from kamra.receipts import payment_receipt

		group, (lead, stay, _) = self.group()
		bill = self.post(stay, "Room", "Group night", amount=1000)["folio"]
		frappe.db.set_value("Folio", bill, "reservation", lead.name)
		settled = api.settle_group_bill(group.name, mode="Cash", amount=100)
		running = payment_receipt(bill, settled["rows"][0]["payment"])["running"]
		self.assertEqual((running["stay_total"], running["paid_to_date"], running["balance_due"]),
		                 (1000, 100, 900))

	def test_corporate_reservation_guest_window_receipt(self):
		from kamra.receipts import payment_receipt

		stay = make_reservation(PROP_A, self.rt, TODAY, d(1), status="Checked In",
			room=self.rooms[0], company=_corp())
		window = folio_mod.open_window(reservation=stay.name, window_no=2, payee_type="Guest")
		payment = api.add_folio_payment(window, "Cash", 20)["payments"][-1]["name"]
		party = payment_receipt(window, payment)["party"]
		self.assertTrue(party["guest_name"])
		self.assertEqual(party["bill_to"], party["guest_name"])
		frappe.db.set_value("Folio", window, "bill_to_name", "Events Department")
		self.assertEqual(payment_receipt(window, payment)["party"]["bill_to"], "Events Department")

	def test_company_group_receipt_names_the_billed_party(self):
		from kamra.receipts import payment_receipt

		group, (_, stay, _) = self.group(company=_corp(), master=False)
		bill = self.post(stay, "Room", "Company night")["folio"]
		doc = frappe.get_doc("Folio", bill)
		self.assertFalse(doc.reservation)
		self.assertFalse(doc.bill_to_name)
		self.assertEqual(doc.payee_company, COMPANY)
		settled = api.settle_group_bill(group.name, mode="Cash", amount=100)
		payment = settled["rows"][0]["payment"]
		self.assertEqual(payment_receipt(bill, payment)["party"]["bill_to"], COMPANY)
		frappe.db.set_value("Folio", bill, "bill_to_name", "Events Department")
		self.assertEqual(payment_receipt(bill, payment)["party"]["bill_to"], "Events Department")

	def test_city_transfer_has_no_payment_receipt(self):
		from kamra import receipts
		gb, (_, res, _) = self.group(company=_corp())
		bill = self.post(res, "Room", "Night", amount=800)["folio"]
		api.settle_group_bill(gb.name, to_city_ledger=1)
		row = frappe.db.get_value("Folio Payment", {"parent": bill, "mode": "Company Credit"})
		self.assertTrue(row)
		with self.subTest(surface="group history"):
			self.assertNotIn(dict(folio=bill, payment=row), api.group_detail(gb.name)["receipts"])
		for action in (receipts.payment_receipt, receipts.record_receipt_print):
			with self.subTest(action=action.__name__), self.assertRaises(frappe.ValidationError):
				action(bill, row)

	def test_settle_group_bill_closes_it(self):
		gb, (_r1, r2, _r3) = self.group()
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		out = api.settle_group_bill(gb.name, mode="Cash")
		self.assertTrue(out["closed"])
		self.assertEqual(out["balance"], 0)
		self.assertEqual(frappe.db.get_value("Folio", bill, "status"), "Closed")
		self.assertTrue(out["invoice_number"])
		self.assertIn("still in house", out["warning"])

	def test_cash_group_settlement_returns_new_row_and_keeps_bill_receipts(self):
		gb, (_r1, r2, _r3) = self.group()
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		received = api.add_folio_payment(bill, "Cash", 1020)["payments"][-1]
		api.refund_folio_payment(bill, amount=10, reason="Guest request", payment_row=received["name"])
		self.post(r2, "Room", "UT second night")
		out = api.settle_group_bill(gb.name, mode="Cash")
		payments = frappe.get_doc("Folio", bill).payments
		links = [dict(folio=bill, payment=p.name) for p in payments]
		self.assertEqual(out.get("rows"), [dict(**links[-1], kind="Payment")])
		self.assertEqual(api.group_detail(gb.name)["receipts"], links)

	def test_reopened_group_includes_legacy_payments(self):
		gb, (_, res, _) = self.group()
		bill = self.post(res, "Room", "Legacy receipt")["folio"]
		row = api.add_folio_payment(bill, "Cash", 20)["payments"][-1]
		for blank in ("", None):
			with self.subTest(blank=blank):
				frappe.db.set_value("Folio Payment", row["name"], "payment_kind", blank)
				self.assertIn(dict(folio=bill, payment=row["name"]), api.group_detail(gb.name)["receipts"])

	def test_company_group_settles_to_the_city_ledger(self):
		gb, (_r1, r2, _r3) = self.group(company=_corp())
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		out = api.settle_group_bill(gb.name, to_city_ledger=1)
		self.assertTrue(out["closed"])
		self.assertTrue(frappe.db.exists("City Ledger Entry",
		                                 {"folio": bill, "kind": "Invoice"}))

	def test_company_group_bill_stays_open_when_the_first_room_leaves(self):
		gb, (r1, r2, _r3) = self.group(company=_corp(), master=False)
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		# the group's bill, with no stay of its own
		self.assertEqual(frappe.db.get_value("Folio", bill, ["folio_type", "reservation"]),
		                 ("Group", None))
		position = settlement_position(r1.name)
		self.assertNotIn(bill, [f for f, _c, _b in position["to_city_ledger"]])
		self.assertNotIn(bill, [f["name"] for f in position["folios"]])
		api.check_out(r1.name)
		self.assertEqual(frappe.db.get_value("Folio", bill, "status"), "Open")
		self.assertFalse(frappe.db.exists("City Ledger Entry", {"folio": bill}))
		self.assertEqual(self.post(r2, "Room", "UT R2 next night")["folio"], bill)
		# the group settles it, with the group
		self.assertTrue(api.settle_group_bill(gb.name, to_city_ledger=1)["closed"])

	def test_advance_bill_counts_the_nights_routed_to_the_group(self):
		gb, (_r1, r2, _r3) = self.group(company=_corp(), master=False)
		out = ledger.force_advance_bill(r2.name, "entire")
		self.assertEqual(out["nights_posted"], [TODAY, d(1)])
		bill = frappe.db.get_value("Folio", {"group_booking": gb.name, "folio_type": "Group"})
		routed = [c for c in frappe.get_doc("Folio", bill).charges if c.reservation == r2.name]
		self.assertCountEqual(
			[(str(c.stay_date), str(c.posting_date)) for c in routed if c.charge_type == "Room"],
			[(TODAY, TODAY), (d(1), TODAY)],
		)
		self.assertGreater(out["amount"], 0)
		self.assertAlmostEqual(out["amount"], sum(c.total for c in routed), 2)
		# pressed again, nothing posts and nothing is counted twice
		again = ledger.force_advance_bill(r2.name, "entire")
		self.assertEqual((again["nights_posted"], again["amount"]), ([], 0))

	def test_group_advance_follows_the_group_not_the_first_room(self):
		gb, (r1, r2, _r3) = self.group(company=_corp(), master=False, status="Confirmed")
		bill = folio_mod.open_group_folio(gb.name)
		self.assertIsNone(frappe.db.get_value("Folio", bill, "reservation"))
		api.add_folio_payment(bill, "Cash", 500, kind="Advance")
		own = folio_mod.open_folio(r1)
		api.add_folio_payment(own, "Cash", 300, kind="Advance")
		detail = api.group_detail(gb.name)
		self.assertEqual(detail["receipts"], [{"folio": bill, "payment": frappe.db.get_value("Folio Payment", {"parent": bill})}])
		self.assertEqual((_held(bill), _held(own)), (500, 300))
		# the first room never arrives; another room of the group does
		_check_in(r2)
		self.assertEqual(_held(bill), 0)
		self.assertEqual(_applied(bill), 500)
		# the first room's own advance waits for that room
		self.assertEqual(_held(own), 300)

	def test_group_advance_taken_while_the_group_is_in_house_applies_at_once(self):
		gb, (_r1, r2, _r3) = self.group(company=_corp(), master=False, status="Confirmed")
		_check_in(r2)
		bill = folio_mod.open_group_folio(gb.name)
		self.assertIsNone(frappe.db.get_value("Folio", bill, "reservation"))
		api.add_folio_payment(bill, "Cash", 500, kind="Advance")
		self.assertEqual((_held(bill), _applied(bill)), (0, 500))

	def test_advance_bill_returns_the_bill_the_nights_went_to(self):
		gb, (_r1, r2, _r3) = self.group(company=_corp(), master=False)
		own = folio_mod.open_folio(r2)
		stamp = frappe.db.get_value("Folio", own, "modified")
		out = ledger.force_advance_bill(r2.name, "entire")
		bill = frappe.db.get_value("Folio", {"group_booking": gb.name, "folio_type": "Group"})
		self.assertEqual(out["folio"], bill)
		self.assertEqual(out["balance"], frappe.db.get_value("Folio", bill, "balance"))
		# nothing landed on the guest's own bill, and it is not saved again
		self.assertEqual(frappe.db.get_value("Folio", own, "modified"), stamp)

	def test_a_first_room_that_never_arrives_leaves_the_group_advance_held(self):
		gb, (r1, _r2, _r3) = self.group(company=_corp(), master=False, status="Confirmed")
		bill = folio_mod.open_group_folio(gb.name)
		# a posting master from before K1 still carries its first room
		# (the window backfill leaves reservation as it was)
		frappe.db.set_value("Folio", bill, "reservation", r1.name)
		api.add_folio_payment(bill, "Cash", 5000, kind="Advance")
		# the first room's no-show or cancellation fee applies that room's own
		# advances; the group's stay held while no room of it is in house
		ledger.transfer_advances_to_guest(r1.name)
		folio_mod.post_policy_fee(frappe.get_doc("Reservation", r1.name), "First Night",
		                          "No-show charge (UT)")
		self.assertEqual((_held(bill), _applied(bill)), (5000, 0))

	def test_reinstating_the_first_room_leaves_the_settled_group_bill(self):
		gb, (r1, r2, _r3) = self.group(company=_corp(), master=False)
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		api.check_out(r1.name)
		self.assertTrue(api.settle_group_bill(gb.name, to_city_ledger=1)["closed"])
		number = frappe.db.get_value("Folio", bill, "invoice_number")
		self.assertTrue(number)
		api.reinstate_checkout(r1.name, "UT checked out the wrong room")
		self.assertEqual(frappe.db.get_value("Folio", bill, ["status", "invoice_number"]),
		                 ("Closed", number))
		self.assertFalse(frappe.db.exists("Cancelled Invoice", {"folio": bill}))
		self.assertTrue(frappe.db.exists("City Ledger Entry", {"folio": bill, "kind": "Invoice"}))

	def test_the_first_rooms_check_out_sheet_leaves_the_group_bill_out(self):
		_gb, (r1, r2, _r3) = self.group(company=_corp(), master=False)
		bill = self.post(r2, "Room", "UT R2 night", amount=5000)["folio"]
		# a posting master from before K1 still carries its first room
		# (the window backfill leaves reservation as it was)
		frappe.db.set_value("Folio", bill, "reservation", r1.name)
		ctx = api.checkout_context(r1.name)
		self.assertEqual(ctx["bill_split"]["on_folio_now"], 0)

	def test_the_first_rooms_check_in_reverses_whatever_the_group_bill_holds(self):
		gb = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP_A, "group_name": "UT Offsite",
			"company": _corp(), "check_in_date": TODAY, "check_out_date": d(2),
			"status": "Confirmed"}).insert(ignore_permissions=True)
		r1, r2 = (make_reservation(PROP_A, self.rt, TODAY, d(2), status="Checked In",
		                           room=room, group_booking=gb.name)
		          for room in self.rooms[:2])
		bill = self.post(r2, "Room", "UT R2 night")["folio"]
		# a posting master from before K1 still carries its first room
		# (the window backfill leaves reservation as it was)
		frappe.db.set_value("Folio", bill, "reservation", r1.name)
		self.assertIsNone(api._reverse_check_in_blocker(frappe.get_doc("Reservation", r1.name)))

	def test_plain_group_without_main_room_routes_nothing(self):
		r2 = self.group(master=False)[1][1]
		self.assertEqual(self.post(r2, "Room", "UT R2 night")["folio_type"], "Guest")

	def test_create_group_booking_sets_the_main_room(self):
		out = api.create_group_booking(
			PROP_A, "UT Corporate Offsite", d(10), d(12),
			[{"room_type": self.rt, "count": 2, "guest_name": "UT Guest of group"}],
			guest_name="UT Lead", phone="+91 90000 55501",
			group_type="Wedding", master_index=1)
		self.assertEqual(len(out["created"]), 2, out["skipped"])
		self.assertEqual(out["master_reservation"], out["created"][1])
		gb = frappe.db.get_value("Group Booking", out["group_booking"],
		                         ["master_pays", "group_type"], as_dict=True)
		self.assertEqual((gb.master_pays, gb.group_type), ("Room only", "Wedding"))

	def test_r7_multi_window_group_master_detail_and_settle_target_windows_accurately(self):
		"""Multi-window Group Master (Windows 2-8): group_detail deterministically selects
		primary Window 1 when Window 2 is Closed or Window 3 is Open, and settle_group_bill
		honours explicit window_no without picking Window 2/3 by accident."""
		from kamra import settings

		make_property(PROP_A, business_date=TODAY, country="Kuwait", currency="KWD",
		              gst_rate_low=0, gst_rate_high=0)
		settings.clear_cache(PROP_A)
		rt_kwd = make_room_type(PROP_A, "KWDG", base_price=50.125)
		gb = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP_A,
			"group_name": "UT Multi-Window KWD Group",
			"check_in_date": d(-1), "check_out_date": d(2),
			"status": "Confirmed",
		}).insert(ignore_permissions=True)
		make_reservation(PROP_A, rt_kwd, d(-1), d(2), status="Checked In",
		                 room=make_room(PROP_A, rt_kwd, "409"), group_booking=gb.name)

		# Window 1 Open with 100.125 KWD
		w1 = folio_mod.open_group_folio(gb.name)
		api.add_folio_charge(w1, "Room", "UT W1 Room", 100.125, gst_rate=0)

		# Window 2 opened later and Closed with 0.0
		w2 = folio_mod.open_window(group_booking=gb.name, window_no=2)
		api.add_folio_charge(w2, "Food & Beverage", "UT W2 Coffee", 10.0, gst_rate=0)
		api.add_folio_payment(w2, "Cash", 10.0)
		folio_mod.close_folio(w2)

		detail_w2_closed = api.group_detail(gb.name)
		self.assertEqual(detail_w2_closed["master_folio"], w1)
		self.assertEqual(detail_w2_closed["master_folio_status"], "Open")
		self.assertEqual(detail_w2_closed["master_folio_balance"], 100.125)

		# Window 3 opened later and left Open with 1.000 KWD
		w3 = folio_mod.open_window(group_booking=gb.name, window_no=3)
		api.add_folio_charge(w3, "Misc", "UT W3 Fee", 1.0, gst_rate=0)

		detail_w3_open = api.group_detail(gb.name)
		self.assertEqual(detail_w3_open["master_folio"], w1)
		self.assertEqual(detail_w3_open["master_folio_status"], "Open")
		self.assertEqual(detail_w3_open["master_folio_balance"], 100.125)

		# Settling closed Window 2 explicitly refuses and leaves W1 & W3 untouched
		with self.assertRaises(frappe.ValidationError):
			api.settle_group_bill(gb.name, mode="Cash", window_no=2)
		self.assertEqual(frappe.db.get_value("Folio", w1, "status"), "Open")
		self.assertEqual(frappe.db.get_value("Folio", w3, "status"), "Open")

		# Settling Window 3 explicitly closes ONLY Window 3; Window 1 stays Open at 100.125 KWD
		out_w3 = api.settle_group_bill(gb.name, mode="Cash", window_no=3)
		self.assertEqual(out_w3["folio"], w3)
		self.assertTrue(out_w3["closed"])
		self.assertEqual(out_w3["balance"], 0.0)
		self.assertEqual(frappe.db.get_value("Folio", w1, "status"), "Open")
		self.assertAlmostEqual(float(frappe.db.get_value("Folio", w1, "balance")), 100.125, places=3)

		# Open Window 4 with 5.125 KWD; default settle_group_bill (no window_no) settles Window 1 first
		w4 = folio_mod.open_window(group_booking=gb.name, window_no=4)
		api.add_folio_charge(w4, "Misc", "UT W4 Fee", 5.125, gst_rate=0)
		out_w1 = api.settle_group_bill(gb.name, mode="Cash")
		self.assertEqual(out_w1["folio"], w1)
		self.assertTrue(out_w1["closed"])
		self.assertEqual(out_w1["balance"], 0.0)
		self.assertEqual(frappe.db.get_value("Folio", w4, "status"), "Open")

		# After W1 closes, group_detail surfaces remaining open Window 4 (5.125 KWD)
		detail_w4_only = api.group_detail(gb.name)
		self.assertEqual(detail_w4_only["master_folio"], w4)
		self.assertEqual(detail_w4_only["master_folio_status"], "Open")
		self.assertEqual(detail_w4_only["master_folio_balance"], 5.125)

		# Explicit window_no=1 now refuses; window_no=4 closes Window 4
		with self.assertRaises(frappe.ValidationError):
			api.settle_group_bill(gb.name, mode="Cash", window_no=1)
		out_w4 = api.settle_group_bill(gb.name, mode="Cash", window_no=4)
		self.assertEqual(out_w4["folio"], w4)
		self.assertTrue(out_w4["closed"])
		self.assertEqual(out_w4["balance"], 0.0)

		detail_all_closed = api.group_detail(gb.name)
		self.assertEqual(detail_all_closed["master_folio_status"], "Closed")
		self.assertEqual(detail_all_closed["master_folio_balance"], 0.0)


def _commit_group_payment(site, group, attempt, *, create_first_window=False):
	frappe.init(site=site)
	try:
		frappe.connect()
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- independent test cashier
		if create_first_window:
			first_window = folio_mod.open_group_folio(group)
			api.add_folio_charge(first_window, "Room", "Night", 1000, gst_rate=0)
		first = api.settle_group_bill(group, **attempt) if attempt is not None else first_window
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- publish the winner's receipt
		return first
	finally:
		frappe.destroy()


class TestGroupReplay(IntegrationTestCase):
	def test_replay_finds_window_one_when_snapshot_selects_window_two(self):
		from kamra.tests.test_advance_3dp_precision_r12 import receipt_fixture

		with receipt_fixture("USD") as (_, _, second_window):
			from kamra.authz import resolve_property_for_pos_profile
			make_property("UT replay " + frappe.generate_hash(length=8))
			self.assertIsNone(resolve_property_for_pos_profile(None))
			group = frappe.get_doc({
				"doctype": "Group Booking", "property": frappe.db.get_value("Folio", second_window, "property"),
				"group_name": "Window replay", "check_in_date": TODAY, "check_out_date": d(2),
				"status": "Confirmed",
			}).insert()
			frappe.db.set_value("Folio", second_window, {
				"folio_type": "Group", "group_booking": group.name, "window_no": 2,
			})
			api.add_folio_charge(second_window, "Room", "Night", 1000, gst_rate=0)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- publish the test folios
			frappe.db.sql("INSERT INTO `tabToDo` (name, description) VALUES (%s, %s)", (second_window, "caller"))
			self.assertEqual(api._select_group_folio(group.name, open_only=True).name, second_window)
			attempt = dict(mode="Cash", amount=100, idempotency_key="window-replay")
			# Window 1 and its receipt become visible together after our snapshot.
			with ThreadPoolExecutor(1) as worker:
				first = worker.submit(
					_commit_group_payment, frappe.local.site, group.name, attempt, create_first_window=True,
				).result(timeout=30)
			first_window = first["rows"][0]["folio"]
			self.assertNotEqual(first_window, second_window)
			self.assertIsNone(frappe.db.get_value("Folio", first_window, "property"))
			with patch.object(frappe.local, "form_dict", frappe._dict()), \
					patch.object(api, "add_folio_payment", side_effect=frappe.ValidationError("unexpected payment")) as writer:
				try:
					replay = api.settle_group_bill(group.name, **attempt)
				finally:
					writer.assert_not_called()
			self.assertEqual(replay, first)
			self.assertEqual(frappe.db.get_value("ToDo", second_window, "description"), "caller")

	def test_fresh_settlement_rejects_new_preferred_window(self):
		from kamra.tests.test_advance_3dp_precision_r12 import receipt_fixture

		with receipt_fixture("USD") as (_, _, second_window):
			group = frappe.get_doc({
				"doctype": "Group Booking", "property": frappe.db.get_value("Folio", second_window, "property"),
				"group_name": "Window replay", "check_in_date": TODAY, "check_out_date": d(2),
				"status": "Confirmed",
			}).insert()
			frappe.db.set_value("Folio", second_window, {
				"folio_type": "Group", "group_booking": group.name, "window_no": 2,
			})
			api.add_folio_charge(second_window, "Room", "Night", 1000, gst_rate=0)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- publish the test folios
			frappe.db.sql("INSERT INTO `tabToDo` (name, description) VALUES (%s, %s)", (second_window, "caller"))
			self.assertEqual(api._select_group_folio(group.name, open_only=True).name, second_window)
			frappe.db.savepoint("caller")
			with ThreadPoolExecutor(1) as worker:
				first_window = worker.submit(
					_commit_group_payment, frappe.local.site, group.name, None, create_first_window=True,
				).result(timeout=30)
			self.assertIsNone(frappe.db.get_value("Folio", first_window, "name"))
			with self.assertRaises(frappe.TimestampMismatchError):
				api.settle_group_bill(group.name, mode="Cash", amount=100, idempotency_key="fresh-window")
			self.assertEqual(frappe.db.count("Folio Payment", {"parent": second_window}), 0)
			frappe.db.rollback(save_point="caller")
			self.assertEqual(frappe.db.get_value("ToDo", second_window, "description"), "caller")

	def test_v1_replay_preserves_pre_savepoint_insert(self):
		self._replay(v1=True)

	def test_v2_replay_with_existing_snapshot(self):
		self._replay(v1=False)

	def _replay(self, *, v1):
		from kamra.tests.test_advance_3dp_precision_r12 import receipt_fixture

		with receipt_fixture("USD") as (_, bill, _):
			doc = frappe.get_doc("Folio", bill)
			group = frappe.get_doc({
				"doctype": "Group Booking", "property": doc.property, "group_name": "Replay",
				"check_in_date": TODAY, "check_out_date": d(2), "status": "Confirmed",
			}).insert()
			doc.update({"folio_type": "Group", "group_booking": group.name})
			doc.append("charges", {"posting_date": TODAY, "charge_type": "Room",
			                       "description": "Night", "qty": 1, "amount": 1000, "gst_rate": 0})
			folio_mod._recalculate(doc)
			doc.save()
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- publish the test bill
			self.assertEqual(frappe.db.sql("SELECT @@tx_isolation")[0][0], "REPEATABLE-READ")
			if v1:
				frappe.db.sql("INSERT INTO `tabToDo` (name, description) VALUES (%s, %s)", (bill, "caller"))
				frappe.db.savepoint("caller")
				frappe.db.rollback(save_point="caller")
			self.assertEqual(frappe.db.get_value("Folio", bill, "balance"), 1000)
			attempt = dict(mode="Cash", amount=100, idempotency_key="same-key")
			with ThreadPoolExecutor(1) as worker:
				first = worker.submit(_commit_group_payment, frappe.local.site, group.name, attempt).result(timeout=30)
			self.assertEqual(frappe.db.count("Folio Payment", {"parent": bill}), 0)
			method = "kamra.api.settle_group_bill"
			path = "/api/method/" if v1 else "/api/v2/method/"
			request = Request.from_values(path=path + method, method="POST")
			with patch.object(frappe.local, "request", request, create=True), \
					patch.object(frappe.local, "form_dict", frappe._dict(cmd=method) if v1 else frappe._dict()):
				replay = api.settle_group_bill(group.name, **attempt)
			self.assertEqual(replay, first)
			self.assertEqual(replay["balance"], 900)
			with folio_mod.current_locking_read():
				payments = frappe.db.sql("SELECT name FROM `tabFolio Payment` WHERE parent=%s FOR UPDATE", bill)
			self.assertEqual(list(payments), [(first["rows"][0]["payment"],)])
			if v1:
				self.assertEqual(frappe.db.get_value("ToDo", bill, "description"), "caller")
				frappe.db.release_savepoint("caller")


def _check_in(res):
	doc = frappe.get_doc("Reservation", res.name)
	doc.flags.allow_past_check_in = True
	doc.status = "Checked In"
	doc.save(ignore_permissions=True)


def _ledger_sum(folio, ledger_name, description=None):
	filters = "AND description = %(d)s" if description else ""
	return round(float(frappe.db.sql(
		f"""SELECT COALESCE(SUM(credit - debit), 0) FROM `tabFolio Ledger Entry`
		    WHERE folio = %(f)s AND ledger = %(l)s {filters}""",
		{"f": folio, "l": ledger_name, "d": description})[0][0]), 2)


def _held(folio):
	"""What of the folio's advances still sits in the Deposit ledger."""
	return _ledger_sum(folio, "Deposit")


def _applied(folio):
	"""Advances moved to the Guest ledger to pay the stay."""
	return _ledger_sum(folio, "Guest", ledger.ADVANCE_APPLIED)


def _corp():
	if frappe.db.exists("Corporate Account", COMPANY):
		doc = frappe.get_doc("Corporate Account", COMPANY)
	else:
		doc = frappe.get_doc({"doctype": "Corporate Account", "company_name": COMPANY})
	doc.credit_allowed = 1
	doc.set("billing_rules", [{"charge_type": "Room", "pay_by": "Company"}])
	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)
	return doc.name
