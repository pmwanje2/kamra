"""K-S2: Stay-window shares, groups, and OTA hold integration tests (K2-01..K2-10).

Covers shared-room co-sharer reversals across all four share rate modes, primary
departure lead handoff, co-sharer closed folio KMR-STAY-004, shared check-in
moved later refusal, group_amend_preview, group_amend_dates per-room reversal
tokens, Group Master Folio reversals, _each_room deadlock propagation, and OTA
modify hold on advance-billed stays.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, channel_manager, ledger, shares
from kamra import folio as folio_mod
from kamra.ledger import ensure_default_transaction_codes
from kamra.settings import clear_cache, write_kv
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Crescent Bay Hotel"
_MODULES = (
	"kamra.folio",
	"kamra.business_date",
	"kamra.ledger",
	"kamra.checkout",
)


def _standing_charges(folio_name: str, *, stay_date: str | None = None, charge_type: str | None = None):
	doc = frappe.get_doc("Folio", folio_name)
	voided = folio_mod.voided_rows(doc)
	rows = []
	for c in doc.charges:
		if c.reversal_of or c.name in voided:
			continue
		if stay_date and str(c.stay_date) != str(stay_date):
			continue
		if charge_type and c.charge_type != charge_type:
			continue
		rows.append(c)
	return rows


class TestStayWindowSharesAndGroups(AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, *_MODULES)
		self._stack.enter_context(
			patch("kamra.kamra.doctype.reservation.reservation.today", return_value=TODAY)
		)
		ensure_default_transaction_codes()
		make_property(
			PROP,
			country="Uganda",
			currency="UGX",
			business_date=TODAY,
			gst_mode="Fixed",
			gst_rate_low=0,
			gst_rate_high=0,
			rates_include_tax=0,
			room_levy_percent=0,
			require_cashier_pin=0,
		)
		self.addCleanup(clear_cache, PROP)
		write_kv(PROP, "use_cashier_tills", 0)
		clear_cache(PROP)
		self.rt = make_room_type(PROP, "DLX", base_price=400000, adults_capacity=4)
		self.room = make_room(PROP, self.rt, "201")
		self.room2 = make_room(PROP, self.rt, "202")
		self.room3 = make_room(PROP, self.rt, "203")

	def _set_business_date(self, day: str):
		frappe.db.set_value("Property", PROP, "business_date", day)
		frappe.clear_document_cache("Property", PROP)
		self.at(day, *_MODULES)
		self._stack.enter_context(
			patch("kamra.kamra.doctype.reservation.reservation.today", return_value=day)
		)

	def _make_shared_pair(self, *, mode: str = "Split Equal", custom_rates=None, check_in=None, check_out=None):
		ci = check_in or TODAY
		co = check_out or d(3)
		res_a = make_reservation(
			PROP, self.rt, ci, co, status="Confirmed", room=self.room,
			guest=make_guest("Nadia", last_name="Mensah"), adults=1,
		)
		res_b_name = shares.create_share_reservation(
			res_a.name, guest=make_guest("Kofi", last_name="Boateng"),
			check_in_date=ci, check_out_date=co,
		)["reservation"]
		res_a.reload()
		res_b = frappe.get_doc("Reservation", res_b_name)
		if mode != "Split Equal":
			rates_arg = None
			if mode == "Custom":
				rates_arg = {res_a.name: custom_rates[0], res_b.name: custom_rates[1]}
			shares.update_share_rate_mode(res_a.name, mode, custom_rates=rates_arg)
			res_a.reload()
			res_b.reload()
		api.check_in(res_a.name)
		api.check_in(res_b.name)
		res_a.reload()
		res_b.reload()
		return res_a, res_b

	# K2-01
	def test_k2_01_sharer_leaves_early_reverses_both_and_rebills_remaining_in_full(self):
		res_a, res_b = self._make_shared_pair(mode="Split Equal")
		ledger.force_advance_bill(res_a.name, nights="entire")
		ledger.force_advance_bill(res_b.name, nights="entire")

		fa = guest_folio(res_a.name)
		fb = guest_folio(res_b.name)
		self.assertEqual(flt(_standing_charges(fa, stay_date=d(2), charge_type="Room")[0].amount), 200000.0)
		self.assertEqual(flt(_standing_charges(fb, stay_date=d(2), charge_type="Room")[0].amount), 200000.0)

		pv = api.amend_stay_preview(res_a.name, TODAY, d(2))
		bn = pv["billed_nights"]
		self.assertIsNotNone(bn)
		self.assertEqual(bn["blocked"], [])
		self.assertTrue(any(cs["reservation"] == res_b.name for cs in bn.get("co_sharers") or []))
		self.assertEqual(bn["credit_total"], 400000)

		api.amend_stay(res_a.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])
		# Both A's and B's advance-billed lines for d(2) are reversed
		self.assertEqual(_standing_charges(fa, stay_date=d(2)), [])
		self.assertEqual(_standing_charges(fb, stay_date=d(2)), [])

		# Night audit on d(2) re-posts B at the full room rate (400,000)
		self._set_business_date(d(2))
		res_b.reload()
		folio_mod.post_room_night(res_b, d(2))
		b_d2 = _standing_charges(fb, stay_date=d(2), charge_type="Room")
		self.assertEqual(len(b_d2), 1)
		self.assertEqual(flt(b_d2[0].amount), 400000.0)

	# K2-02
	def test_k2_02_custom_primary_pays_and_full_rate_each_with_odd_cents(self):
		make_property(
			PROP,
			country="United States",
			currency="USD",
			business_date=TODAY,
			gst_mode="Fixed",
			gst_rate_low=0,
			gst_rate_high=0,
			rates_include_tax=0,
			room_levy_percent=0,
			require_cashier_pin=0,
		)
		rt_odd = make_room_type(PROP, "ODD", base_price=100.01, adults_capacity=4)

		cases = [
			("Custom", (60.01, 40.02), Decimal("40.02")),
			("Primary Pays", None, Decimal("100.01")),
			("Full Rate Each", None, Decimal("100.01")),
		]
		rooms = [
			make_room(PROP, rt_odd, "301"),
			make_room(PROP, rt_odd, "302"),
			make_room(PROP, rt_odd, "303"),
		]
		for (mode, custom_rates, expected_b), rm in zip(cases, rooms, strict=True):
			with self.subTest(mode=mode):
				self._set_business_date(TODAY)
				res_a = make_reservation(
					PROP, rt_odd, TODAY, d(3), status="Confirmed", room=rm,
					guest=make_guest(f"Lead {mode}", last_name="Odd"), adults=1,
				)
				res_b_name = shares.create_share_reservation(
					res_a.name, guest=make_guest(f"Peer {mode}", last_name="Odd"),
					check_in_date=TODAY, check_out_date=d(3),
				)["reservation"]
				rates_arg = {res_a.name: custom_rates[0], res_b_name: custom_rates[1]} if custom_rates else None
				shares.update_share_rate_mode(res_a.name, mode, custom_rates=rates_arg)
				api.check_in(res_a.name)
				api.check_in(res_b_name)
				res_a.reload()
				res_b = frappe.get_doc("Reservation", res_b_name)

				ledger.force_advance_bill(res_a.name, nights="entire")
				ledger.force_advance_bill(res_b.name, nights="entire")

				bn = api.amend_stay_preview(res_a.name, TODAY, d(2))["billed_nights"]
				self.assertIsNotNone(bn)
				self.assertEqual(bn["blocked"], [])
				api.amend_stay(res_a.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])

				self.assertEqual(_standing_charges(guest_folio(res_a.name), stay_date=d(2)), [])
				self.assertEqual(_standing_charges(guest_folio(res_b.name), stay_date=d(2)), [])

				self._set_business_date(d(2))
				res_b.reload()
				folio_mod.post_room_night(res_b, d(2))
				b_room = _standing_charges(guest_folio(res_b.name), stay_date=d(2), charge_type="Room")
				self.assertEqual(len(b_room), 1)
				self.assertEqual(Decimal(str(b_room[0].amount)).quantize(Decimal("0.01")), expected_b)

	# K2-03
	def test_k2_03_primary_sharer_leaves_new_lead_billed_correctly(self):
		res_a = make_reservation(
			PROP, self.rt, TODAY, d(3), status="Confirmed", room=self.room,
			guest=make_guest("Primary", last_name="Sharer"), adults=1,
		)
		res_b_name = shares.create_share_reservation(
			res_a.name, guest=make_guest("Second", last_name="Sharer"),
			check_in_date=TODAY, check_out_date=d(3),
		)["reservation"]
		res_c_name = shares.create_share_reservation(
			res_a.name, guest=make_guest("Third", last_name="Sharer"),
			check_in_date=TODAY, check_out_date=d(3),
		)["reservation"]
		shares.update_share_rate_mode(res_a.name, "Primary Pays")
		for rname in (res_a.name, res_b_name, res_c_name):
			api.check_in(rname)
			ledger.force_advance_bill(rname, nights="entire")

		# Before A leaves, A paid 400k on d(2) and B/C had 0 lines
		self.assertEqual(flt(_standing_charges(guest_folio(res_a.name), stay_date=d(2), charge_type="Room")[0].amount), 400000.0)
		self.assertEqual(flt(_standing_charges(guest_folio(res_b_name), stay_date=d(2), charge_type="Room")[0].amount), 0.0)

		bn = api.amend_stay_preview(res_a.name, TODAY, d(2))["billed_nights"]
		self.assertEqual(bn["blocked"], [])
		api.amend_stay(res_a.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])

		# Night audit on d(2): B is now the new lead and pays 400,000; C pays 0
		self._set_business_date(d(2))
		res_b = frappe.get_doc("Reservation", res_b_name)
		res_c = frappe.get_doc("Reservation", res_c_name)
		folio_mod.post_room_night(res_b, d(2))
		folio_mod.post_room_night(res_c, d(2))
		self.assertEqual(flt(_standing_charges(guest_folio(res_b.name), stay_date=d(2), charge_type="Room")[0].amount), 400000.0)
		self.assertEqual(flt(_standing_charges(guest_folio(res_c.name), stay_date=d(2), charge_type="Room")[0].amount), 0.0)

	# K2-04
	def test_k2_04_co_sharer_closed_folio_refuses_kmr_stay_004_leaving_a_unchanged(self):
		res_a, res_b = self._make_shared_pair(mode="Split Equal")
		ledger.force_advance_bill(res_a.name, nights="entire")
		ledger.force_advance_bill(res_b.name, nights="entire")

		fa = guest_folio(res_a.name)
		fb = guest_folio(res_b.name)
		frappe.db.set_value("Folio", fb, "status", "Closed")
		a_count_before = len(frappe.get_doc("Folio", fa).charges)

		pv = api.amend_stay_preview(res_a.name, TODAY, d(2))
		bn = pv["billed_nights"]
		self.assertTrue(any(b["code"] == "KMR-STAY-004" and b["folio"] == fb for b in bn["blocked"]))

		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-004"):
			api.amend_stay(res_a.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])

		res_a.reload()
		self.assertEqual(str(res_a.check_out_date), d(3))
		self.assertEqual(len(frappe.get_doc("Folio", fa).charges), a_count_before)

	# K2-05
	def test_k2_05_shared_stay_check_in_later_with_posted_nights_refused(self):
		res_a = make_reservation(
			PROP, self.rt, d(2), d(5), status="Confirmed", room=self.room,
			guest=make_guest("LateIn", last_name="Lead"), adults=1,
		)
		res_b_name = shares.create_share_reservation(
			res_a.name, guest=make_guest("LateIn", last_name="Peer"),
			check_in_date=d(2), check_out_date=d(5),
		)["reservation"]
		ledger.force_advance_bill(res_a.name, nights="entire")
		ledger.force_advance_bill(res_b_name, nights="entire")

		pv = api.amend_stay_preview(res_a.name, d(3), d(5))
		bn = pv["billed_nights"]
		self.assertIsNotNone(bn)
		self.assertTrue(any(b["code"] == "KMR-STAY-004" for b in bn["blocked"]))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-004"):
			api.amend_stay(res_a.name, d(3), d(5), confirm_price=1, confirm_reversal=bn["token"])
		res_a.reload()
		self.assertEqual(str(res_a.check_in_date), d(2))

	def _make_group_with_two_rooms(self, *, route_to_master: bool = False):
		out = api.create_group_with_rooming_list(
			PROP,
			"UT Summit Group",
			TODAY,
			d(3),
			[{"room_type": self.rt, "rooms_blocked": 2}],
			[
				{"room_type": self.rt, "guest_name": "Group Guest One"},
				{"room_type": self.rt, "guest_name": "Group Guest Two"},
			],
		)
		gb_name = out["group_booking"]
		r1, r2 = out["created"][:2]
		frappe.db.set_value("Reservation", r1, "room", self.room)
		frappe.db.set_value("Reservation", r2, "room", self.room2)
		master_folio = None
		if route_to_master:
			master_folio = folio_mod.open_group_folio(frappe.get_doc("Group Booking", gb_name))
			for rname in (r1, r2):
				frappe.get_doc({
					"doctype": "Routing Instruction",
					"property": PROP,
					"reservation": rname,
					"target_type": "Group",
					"target_group_booking": gb_name,
					"codes": [{"charge_type": "Room"}],
				}).insert(ignore_permissions=True)
		return gb_name, r1, r2, master_folio

	# K2-06
	def test_k2_06_group_amend_preview_totals_and_read_only(self):
		gb_name, r1, r2, _ = self._make_group_with_two_rooms()
		ledger.force_advance_bill(r1, nights="entire")
		ledger.force_advance_bill(r2, nights="entire")

		f1_before = len(frappe.get_doc("Folio", guest_folio(r1)).charges)
		f2_before = len(frappe.get_doc("Folio", guest_folio(r2)).charges)

		pv = api.group_amend_preview(gb_name, TODAY, d(2))
		self.assertEqual(pv["group_booking"], gb_name)
		self.assertEqual(len(pv["rooms"]), 2)
		self.assertEqual(pv["credit_total"], 800000)
		by_res = {row["reservation"]: row for row in pv["rooms"]}
		self.assertEqual(by_res[r1]["credit_total"], 400000)
		self.assertEqual(by_res[r2]["credit_total"], 400000)
		self.assertTrue(by_res[r1]["token"])
		self.assertTrue(by_res[r2]["token"])

		# Strictly read-only: nothing written
		self.assertEqual(len(frappe.get_doc("Folio", guest_folio(r1)).charges), f1_before)
		self.assertEqual(len(frappe.get_doc("Folio", guest_folio(r2)).charges), f2_before)
		self.assertEqual(str(frappe.db.get_value("Group Booking", gb_name, "check_out_date")), d(3))

	# K2-07
	def test_k2_07_group_amend_missing_token_errors_one_room_group_dates_unchanged(self):
		gb_name, r1, r2, _ = self._make_group_with_two_rooms()
		ledger.force_advance_bill(r1, nights="entire")
		ledger.force_advance_bill(r2, nights="entire")

		pv = api.group_amend_preview(gb_name, TODAY, d(2))
		tokens = {row["reservation"]: row["token"] for row in pv["rooms"]}

		# Pass token ONLY for r1; omit r2
		out = api.group_amend_dates(
			gb_name, TODAY, d(2), confirm_price=1,
			reversal_tokens={r1: tokens[r1]},
		)
		res_map = {row["reservation"]: row for row in out["results"]}
		self.assertEqual(res_map[r1].get("amended"), 1)
		self.assertIn("KMR-STAY-001", res_map[r2].get("error", ""))

		# r1 moved and reversed; r2 did not move; group dates did NOT move
		self.assertEqual(str(frappe.db.get_value("Reservation", r1, "check_out_date")), d(2))
		self.assertEqual(str(frappe.db.get_value("Reservation", r2, "check_out_date")), d(3))
		self.assertEqual(str(frappe.db.get_value("Group Booking", gb_name, "check_out_date")), d(3))

	# K2-08
	def test_k2_08_group_master_folio_nights_reverse_on_master(self):
		gb_name, r1, r2, master = self._make_group_with_two_rooms(route_to_master=True)
		ledger.force_advance_bill(r1, nights="entire")
		ledger.force_advance_bill(r2, nights="entire")

		self.assertEqual(len(_standing_charges(master, stay_date=d(2), charge_type="Room")), 2)
		pv = api.group_amend_preview(gb_name, TODAY, d(2))
		tokens = {row["reservation"]: row["token"] for row in pv["rooms"]}

		out = api.group_amend_dates(
			gb_name, TODAY, d(2), confirm_price=1, reversal_tokens=tokens,
		)
		self.assertTrue(all(row.get("amended") == 1 for row in out["results"]))
		self.assertEqual(_standing_charges(master, stay_date=d(2), charge_type="Room"), [])
		self.assertEqual(str(frappe.db.get_value("Group Booking", gb_name, "check_out_date")), d(2))

	# K2-09
	def test_k2_09_each_room_reraises_deadlock_instead_of_swallowing(self):
		rows = [frappe._dict(name="RES-1"), frappe._dict(name="RES-2")]

		def boom(r):
			if r.name == "RES-1":
				return {"amended": 1}
			raise frappe.QueryDeadlockError("Deadlock found when trying to get lock")

		with self.assertRaises(frappe.QueryDeadlockError):
			api._each_room(rows, boom)

	# K2-10
	def test_k2_10_ota_shorten_on_prepaid_stay_held_for_review_without_moving_money(self):
		ref = "UT-KS2-OTA-" + frappe.generate_hash(length=8)
		conn = frappe.get_doc({
			"doctype": "Channel Manager Connection",
			"property": PROP,
			"provider": "AioSell",
			"active": 1,
			"external_property_id": "ut-ks2-" + frappe.generate_hash(length=6),
		}).insert(ignore_permissions=True)
		frappe.get_doc({
			"doctype": "Channel Room Mapping",
			"connection": conn.name,
			"room_type": self.rt,
			"external_room_id": "ut-ks2-dlx",
		}).insert(ignore_permissions=True)

		res = make_reservation(
			PROP, self.rt, d(2), d(5), status="Confirmed", room=self.room,
			guest=make_guest("Ota", last_name="Prepaid"),
			ota_ref=ref, source="OTA", channel="Booking.com",
		)
		ledger.force_advance_bill(res.name, nights="entire")
		f_name = guest_folio(res.name)
		charges_before = len(frappe.get_doc("Folio", f_name).charges)
		balance_before = flt(frappe.get_doc("Folio", f_name).balance)

		out = channel_manager._apply_event(conn, {
			"event": "modify",
			"ota_ref": ref,
			"channel": "Booking.com",
			"room_type_external_id": "ut-ks2-dlx",
			"check_in": d(2),
			"check_out": d(4),
			"adults": 2,
			"children": 0,
			"total": 800000,
		})
		self.assertEqual(out["result"], "held_for_review")
		self.assertEqual(out["reservation"], res.name)

		res.reload()
		self.assertEqual(str(res.check_out_date), d(5))
		self.assertEqual(int(res.channel_review_needed), 1)
		self.assertIn(d(4), res.special_requests or "")
		self.assertEqual(len(frappe.get_doc("Folio", f_name).charges), charges_before)
		self.assertEqual(flt(frappe.get_doc("Folio", f_name).balance), balance_before)
