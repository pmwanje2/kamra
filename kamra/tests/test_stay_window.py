"""K-S1: Stay-window billing invariant, batch void, package sync, and early departure.

Covers K1-01 through K1-28 from the advance-bill & stay-shortening blueprint.
All dates are pinned through ``self.at`` (``TODAY = 2031-03-12``) and all test
identities are fictional.
"""

from __future__ import annotations

import threading
import uuid
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, flt, getdate

from kamra import api, fixed_charges, ledger, packages
from kamra import folio as folio_mod
from kamra.ledger import ensure_default_transaction_codes
from kamra.settings import clear_cache, write_kv
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	guest_folio,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP = "UT Harbour View Lodge"
_MODULES = (
	"kamra.folio",
	"kamra.business_date",
	"kamra.ledger",
	"kamra.checkout",
)


def _ensure_txn_code(code: str, description: str, charge_type: str):
	if frappe.db.exists("Transaction Code", code):
		return code
	frappe.get_doc({
		"doctype": "Transaction Code",
		"code": code,
		"description": description,
		"txn_type": "Revenue",
		"revenue_group": "Other",
		"subgroup": charge_type,
		"charge_type": charge_type,
		"disabled": 0,
	}).insert(ignore_permissions=True)
	return code


class TestStayWindowCore(AuditTestCase):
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
			room_levy_per_night=0,
			room_levy_inclusive=0,
			room_levy_percent=0,
			require_cashier_pin=0,
		)
		self.addCleanup(clear_cache, PROP)
		write_kv(PROP, "use_cashier_tills", 0)
		clear_cache(PROP)
		self.rt = make_room_type(PROP, "JRS", base_price=400000, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "106")
		self.room2 = make_room(PROP, self.rt, "107")

	def setting(self, key: str, value):
		write_kv(PROP, key, value)
		clear_cache(PROP)

	def _set_business_date(self, day: str):
		frappe.db.set_value("Property", PROP, "business_date", day)
		frappe.clear_document_cache("Property", PROP)
		self.at(day, *_MODULES)
		self._stack.enter_context(
			patch("kamra.kamra.doctype.reservation.reservation.today", return_value=day)
		)

	def _make_incident_stay(self):
		"""K1-01 incident fixture: 5->8, extend to 11 on day 8, advance-bill entire, roll to day 10."""
		# Stay starts 5 days before TODAY (d(-5)) -> initially booked to d(-2) (3 nights)
		self._set_business_date(d(-5))
		res = make_reservation(
			PROP, self.rt, d(-5), d(-2), status="Checked In", room=self.room,
			guest=make_guest("Amara", last_name="Osei"),
		)
		for offset in (-5, -4, -3):
			self._set_business_date(d(offset))
			folio_mod.post_room_night(res, d(offset))
		# Day -2 (Dec 8): extend to d(1) (6 nights total), then advance-bill entire stay (nights -2, -1, 0)
		self._set_business_date(d(-2))
		api.amend_stay(res.name, d(-5), d(1), confirm_price=1)
		ledger.force_advance_bill(res.name, nights="entire")
		# Roll business date to d(0) (Dec 10 — the checkout day, night d(0) is unconsumed!)
		self._set_business_date(TODAY)
		res.reload()
		return res, guest_folio(res.name)

	# K1-01
	def test_k1_01_incident_replay_extend_advance_bill_shorten(self):
		res, folio_name = self._make_incident_stay()
		preview = api.amend_stay_preview(res.name, d(-5), TODAY)
		bn = preview.get("billed_nights")
		self.assertIsNotNone(bn)
		self.assertEqual([n["date"] for n in bn["nights"]], [TODAY])
		self.assertEqual(bn["credit_total"], 400000)

		api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=bn["token"])
		doc = frappe.get_doc("Folio", folio_name)
		night0_lines = [c for c in doc.charges if str(c.stay_date) == TODAY]
		originals = [c for c in night0_lines if not c.reversal_of]
		reversals = [c for c in night0_lines if c.reversal_of]
		self.assertEqual(len(originals), 1)
		self.assertEqual(len(reversals), 1)
		self.assertEqual(reversals[0].reversal_of, originals[0].name)
		self.assertEqual(flt(reversals[0].amount), -flt(originals[0].amount))
		self.assertEqual(str(reversals[0].posting_date), TODAY)
		self.assertEqual(flt(doc.grand_total), 2000000.0)

	# K1-02
	def test_k1_02_original_rows_are_byte_identical_before_and_after(self):
		res, folio_name = self._make_incident_stay()
		before_rows = {
			c.name: (
				str(c.posting_date), str(c.stay_date), c.charge_type, c.transaction_code,
				c.description, flt(c.qty), flt(c.rate), flt(c.amount), flt(c.gst_rate),
				flt(c.gst_amount), flt(c.total), c.auto_posted, c.idempotency_key,
				c.fixed_charge_key, c.reversal_of,
			)
			for c in frappe.get_doc("Folio", folio_name).charges
		}
		bn = api.amend_stay_preview(res.name, d(-5), TODAY)["billed_nights"]
		api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=bn["token"])
		after_doc = frappe.get_doc("Folio", folio_name)
		after_rows = {
			c.name: (
				str(c.posting_date), str(c.stay_date), c.charge_type, c.transaction_code,
				c.description, flt(c.qty), flt(c.rate), flt(c.amount), flt(c.gst_rate),
				flt(c.gst_amount), flt(c.total), c.auto_posted, c.idempotency_key,
				c.fixed_charge_key, c.reversal_of,
			)
			for c in after_doc.charges
			if c.name in before_rows
		}
		self.assertEqual(after_rows, before_rows)
		self.assertEqual(len(after_doc.charges), len(before_rows) + 1)

	# K1-03
	def test_k1_03_preview_matches_posted_credit_and_by_folio(self):
		res, folio_name = self._make_incident_stay()
		preview = api.amend_stay_preview(res.name, d(-5), TODAY)
		bn = preview["billed_nights"]
		self.assertEqual(bn["v"], 1)
		self.assertEqual(bn["business_date"], TODAY)
		self.assertEqual(bn["by_folio"][0]["folio"], folio_name)
		self.assertEqual(bn["by_folio"][0]["credit"], 400000)
		self.assertEqual(bn["by_folio"][0]["balance_before"], 2400000)
		self.assertEqual(bn["by_folio"][0]["balance_after"], 2000000)
		out = api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=bn["token"])
		self.assertEqual(out["reversed_credit"], bn["credit_total"])
		self.assertEqual(flt(frappe.get_doc("Folio", folio_name).balance), bn["by_folio"][0]["balance_after"])

	# K1-04
	def test_k1_04_missing_token_refuses_kmr_stay_001_atomically(self):
		res, folio_name = self._make_incident_stay()
		charges_before = len(frappe.get_doc("Folio", folio_name).charges)
		ledger_before = frappe.db.count("Folio Ledger Entry", {"folio": folio_name})
		log_before = frappe.db.count("Agent Action Log", {"reference_name": res.name})
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-001"):
			api.amend_stay(res.name, d(-5), TODAY, confirm_price=1)
		res.reload()
		self.assertEqual(str(res.check_out_date), d(1))
		self.assertEqual(len(frappe.get_doc("Folio", folio_name).charges), charges_before)
		self.assertEqual(frappe.db.count("Folio Ledger Entry", {"folio": folio_name}), ledger_before)
		self.assertEqual(frappe.db.count("Agent Action Log", {"reference_name": res.name}), log_before)

	# K1-05
	def test_k1_05_stale_token_refused_on_new_line_or_business_date_roll(self):
		res, folio_name = self._make_incident_stay()
		token = api.amend_stay_preview(res.name, d(-5), TODAY)["billed_nights"]["token"]
		# Stale because a new night charge was posted after preview
		folio = frappe.get_doc("Folio", folio_name)
		folio.append("charges", {
			"posting_date": TODAY, "stay_date": TODAY, "charge_type": "Room Levy",
			"transaction_code": ledger.code_for_charge_type("Room Levy"),
			"reservation": res.name, "description": "Late levy",
			"qty": 1, "rate": 10000, "amount": 10000, "gst_rate": 0, "auto_posted": 1,
		})
		folio_mod._recalculate(folio)
		folio.save(ignore_permissions=True)
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-001"):
			api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=token)

		# Fresh token invalidated when business date rolls (and becomes audited!)
		res2 = make_reservation(PROP, self.rt, TODAY, d(3), status="Checked In", room=self.room2)
		ledger.force_advance_bill(res2.name, nights="entire")
		token2 = api.amend_stay_preview(res2.name, TODAY, d(2))["billed_nights"]["token"]
		self._set_business_date(d(1))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-001"):
			api.amend_stay(res2.name, TODAY, d(2), confirm_price=1, confirm_reversal=token2)

	# K1-06
	def test_k1_06_manually_priced_stay_preview_and_reversal(self):
		res = make_reservation(
			PROP, self.rt, TODAY, d(3), status="Checked In", room=self.room,
		)
		frappe.db.set_value("Reservation", res.name, "auto_price", 0)
		res.reload()
		ledger.force_advance_bill(res.name, nights="entire")
		preview = api.amend_stay_preview(res.name, TODAY, d(2))
		self.assertFalse(preview["needs_confirmation"])
		bn = preview.get("billed_nights")
		self.assertIsNotNone(bn)
		self.assertEqual([n["date"] for n in bn["nights"]], [d(2)])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-001"):
			api.amend_stay(res.name, TODAY, d(2))
		api.amend_stay(res.name, TODAY, d(2), confirm_reversal=bn["token"])
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		standing_d2 = [c for c in doc.charges if str(c.stay_date) == d(2) and not c.reversal_of
		               and c.name not in folio_mod.voided_rows(doc)]
		self.assertEqual(standing_d2, [])

	# K1-07
	def test_k1_07_confirmed_prearrival_stay_reverses_advance_billed_night(self):
		res = make_reservation(PROP, self.rt, d(2), d(5), status="Confirmed", room=self.room)
		ledger.force_advance_bill(res.name, nights="entire")
		bn = api.amend_stay_preview(res.name, d(2), d(4))["billed_nights"]
		self.assertEqual([n["date"] for n in bn["nights"]], [d(4)])
		api.amend_stay(res.name, d(2), d(4), confirm_price=1, confirm_reversal=bn["token"])
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual(flt(doc.grand_total), 800000.0)

	# K1-08
	def test_k1_08_levy_extra_guests_meal_plan_rate_adjustment_and_package_reverse(self):
		make_property(PROP, country="Uganda", currency="UGX", business_date=TODAY,
		              gst_mode="Fixed", gst_rate_low=0, gst_rate_high=0, room_levy_percent=5)
		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "MAP", "label": "Half Board",
			"package_elements": [{
				"element_name": "Dinner", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Adult Night", "unit_allowance": 30000, "included_in_rate": 1,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       meal_plan=mp.name, adults=2)
		ledger.force_advance_bill(res.name, nights="entire")
		# Also append auto_posted Extra Guests, Meal Plan, and Rate Adjustment lines on d(1)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		for ct, amt in (("Extra Guests", 50000), ("Meal Plan", 25000), ("Rate Adjustment", -15000)):
			bill.append("charges", {
				"posting_date": TODAY, "stay_date": d(1), "charge_type": ct,
				"transaction_code": ledger.code_for_charge_type(ct), "reservation": res.name,
				"description": f"Night {d(1)} {ct}", "qty": 1, "rate": amt, "amount": amt,
				"gst_rate": 0, "auto_posted": 1,
			})
		folio_mod._recalculate(bill)
		bill.save(ignore_permissions=True)

		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		line_types = {line["charge_type"] for n in bn["nights"] for line in n["lines"]}
		self.assertTrue({"Room", "Room Levy", "Extra Guests", "Meal Plan", "Rate Adjustment"}.issubset(line_types))
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
		bill.reload()
		voided = folio_mod.voided_rows(bill)
		remaining_d1 = [
			c.charge_type for c in bill.charges
			if str(c.stay_date) == d(1) and not c.reversal_of and c.name not in voided
		]
		self.assertEqual(remaining_d1, [])

	# K1-09
	def test_k1_09_nightly_fixed_charge_reverses_arrival_and_departure_stay(self):
		_ensure_txn_code("3300", "Parking", "Misc")
		_ensure_txn_code("3400", "Airport Transfer", "Taxi")
		res = make_reservation(PROP, self.rt, TODAY, d(3), status="Confirmed", room=self.room)
		fixed_charges.save_fixed_charge(res.name, {
			"transaction_code": "3300", "charge_type": "Misc", "description": "Nightly Parking",
			"qty": 1, "unit_price": 20000, "frequency": "Daily",
			"start_date": TODAY, "end_date": d(2), "window_no": 1,
		})
		fixed_charges.save_fixed_charge(res.name, {
			"transaction_code": "3400", "charge_type": "Taxi", "description": "Arrival Pickup",
			"qty": 1, "unit_price": 50000, "frequency": "On Arrival",
			"start_date": TODAY, "end_date": d(3), "window_no": 1,
		})
		fixed_charges.save_fixed_charge(res.name, {
			"transaction_code": "3400", "charge_type": "Taxi", "description": "Departure Dropoff",
			"qty": 1, "unit_price": 55000, "frequency": "On Departure",
			"start_date": TODAY, "end_date": d(3), "window_no": 1,
		})
		res.reload()
		res.status = "Checked In"
		res.save(ignore_permissions=True)
		ledger.force_advance_bill(res.name, nights="entire")
		# Post departure fixed charge explicitly (stay_date = d(3), outside [TODAY, d(2)))
		fixed_charges.post_departure_fixed_charges(res)

		bn = api.amend_stay_preview(res.name, TODAY, d(2))["billed_nights"]
		api.amend_stay(res.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		voided = folio_mod.voided_rows(bill)
		fc_keys_standing = {
			c.fixed_charge_key for c in bill.charges
			if c.fixed_charge_key and not c.reversal_of and c.name not in voided
		}
		self.assertTrue(any(k.endswith(":arrival") for k in fc_keys_standing))
		self.assertTrue(any(k.endswith(":departure") for k in fc_keys_standing))
		self.assertFalse(any(k.endswith(f":{d(2)}") for k in fc_keys_standing))

	# K1-10 (Guard test — labelled per blueprint §14.2)
	def test_k1_10_guard_outlet_minibar_pkgover_and_early_departure_stay(self):
		"""Guard test: non-night charges (outlet, minibar, pkgover:, Early Departure, manual) stay untouched."""
		res = make_reservation(PROP, self.rt, TODAY, d(3), status="Checked In", room=self.room)
		ledger.force_advance_bill(res.name, nights="entire")
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		guarded = []
		for payload in (
			{"charge_type": "Minibar", "description": "Water", "amount": 5000, "auto_posted": 1, "stay_date": d(2)},
			{"charge_type": "Food & Beverage", "description": "Pkg overage", "amount": 12000, "auto_posted": 1,
			 "stay_date": d(2), "idempotency_key": f"pkgover:{res.name}:001"},
			{"charge_type": "Early Departure", "description": "Prior fee", "amount": 100000, "auto_posted": 1,
			 "stay_date": d(2)},
			{"charge_type": "Room", "description": "Manual room adj", "amount": 15000, "auto_posted": 0,
			 "stay_date": d(2)},
		):
			bill.append("charges", {
				"posting_date": TODAY, "transaction_code": ledger.code_for_charge_type(payload["charge_type"]),
				"reservation": res.name, "qty": 1, "rate": payload["amount"], "gst_rate": 0, **payload,
			})
			guarded.append(bill.charges[-1].description)
		folio_mod._recalculate(bill)
		bill.save(ignore_permissions=True)

		bn = api.amend_stay_preview(res.name, TODAY, d(2))["billed_nights"]
		# Manual line outside window should be surfaced as a notice, NOT reversed
		self.assertTrue(any(n["code"] == "manual_charge_outside_stay" for n in bn["notices"]))
		api.amend_stay(res.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])
		bill.reload()
		voided = folio_mod.voided_rows(bill)
		standing_descs = {c.description for c in bill.charges if not c.reversal_of and c.name not in voided}
		for desc in guarded:
			self.assertIn(desc, standing_descs)

	# K1-11
	def test_k1_11_package_allowance_withdrawn_and_zero_breakage(self):
		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Bed & Breakfast",
			"package_elements": [{
				"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Adult Night", "unit_allowance": 25000, "included_in_rate": 1,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       meal_plan=mp.name, adults=2)
		ledger.force_advance_bill(res.name, nights="entire")
		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])

		rpa = frappe.db.get_value(
			"Reservation Package Allowance",
			{"reservation": res.name, "business_date": d(1)},
			["status", "allocated_amount"], as_dict=True,
		)
		self.assertEqual(rpa.status, "Voided")
		self.assertEqual(flt(rpa.allocated_amount), 0.0)
		brk = packages.settle_package_breakage(res.name, business_date=d(1))
		# Only TODAY's allowance (if any) may settle; d(1) was voided and must not settle as breakage
		d1_after = frappe.db.get_value(
			"Reservation Package Allowance",
			{"reservation": res.name, "business_date": d(1)},
			["status", "breakage_amount"], as_dict=True,
		)
		self.assertEqual(d1_after.status, "Voided")
		self.assertEqual(flt(d1_after.breakage_amount), 0.0)
		self.assertLessEqual(brk["breakage_total"], 50000.0)

	# K1-12
	def test_k1_12_shorten_then_extend_again_rebills_room_meal_and_allowance_once(self):
		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Bed & Breakfast",
			"package_elements": [{
				"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Adult Night", "unit_allowance": 25000, "included_in_rate": 1,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       meal_plan=mp.name, adults=2)
		ledger.force_advance_bill(res.name, nights="entire")
		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])

		# Re-extend back to d(2) and advance-bill again
		api.amend_stay(res.name, TODAY, d(2), confirm_price=1)
		out = ledger.force_advance_bill(res.name, nights="entire")
		self.assertIn(d(1), out["nights_posted"])
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		voided = folio_mod.voided_rows(bill)
		standing_d1 = [c for c in bill.charges if str(c.stay_date) == d(1) and not c.reversal_of and c.name not in voided]
		self.assertEqual(sorted(c.transaction_code for c in standing_d1), ["1000", "1400"])
		rpa = frappe.db.get_value(
			"Reservation Package Allowance",
			{"reservation": res.name, "business_date": d(1)},
			["status", "allocated_amount"], as_dict=True,
		)
		self.assertEqual(rpa.status, "Open")
		self.assertEqual(flt(rpa.allocated_amount), 50000.0)

	# K1-13
	def test_k1_13_check_in_moves_later_fixed_per_stay_moves_to_next_night(self):
		holiday = frappe.get_doc({
			"doctype": "Holiday Package", "property": PROP, "package_name": "Welcome Spa",
			"room_type": self.rt, "start_date": TODAY, "end_date": d(5), "package_nights": 2,
			"price_2_pax": 800000, "elements": [{
				"element_name": "Welcome Massage", "element_type": "Spa", "transaction_code": "3100",
				"allowance_basis": "Fixed Per Stay", "unit_allowance": 60000, "included_in_rate": 1,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, d(1), d(4), status="Confirmed", room=self.room)
		ledger.force_advance_bill(res.name, nights="1")
		# Move check-in later from d(1) to d(2) -> reverses d(1) including Fixed Per Stay element
		bn = api.amend_stay_preview(res.name, d(2), d(4))["billed_nights"]
		self.assertEqual([n["date"] for n in bn["nights"]], [d(1)])
		api.amend_stay(res.name, d(2), d(4), confirm_price=1, confirm_reversal=bn["token"])
		# Now re-bill / post d(2) — Fixed Per Stay element must be picked up on d(2)
		res.reload()
		folio_mod.post_room_night(res, d(2), advance_bill=True)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		voided = folio_mod.voided_rows(bill)
		standing_spa = [
			c for c in bill.charges
			if c.transaction_code == "3100" and not c.reversal_of and c.name not in voided
		]
		self.assertEqual(len(standing_spa), 1)
		self.assertEqual(str(standing_spa[0].stay_date), d(2))
		self.assertEqual(holiday.name, holiday.name)

	# K1-14
	def test_k1_14_early_departure_three_policies_one_and_two_nights_no_double_charge(self):
		# Exact §7 table: UGX 400,000/night, booked d(-5)->d(1) (6 nights), nights -2,-1,0 advance-billed
		cases = [
			# (leave_offset, policy, expected_total)
			(0, "None", 2000000.0),
			(0, "One Night", 2400000.0),
			(0, "All Nights", 2400000.0),
			(-1, "None", 1600000.0),
			(-1, "One Night", 2000000.0),
			(-1, "All Nights", 2400000.0),
		]
		for idx, (leave_offset, policy, expected_total) in enumerate(cases):
			with self.subTest(leave_offset=leave_offset, policy=policy):
				self.setting("early_departure_fee", policy)
				rm = make_room(PROP, self.rt, f"30{idx}")
				self._set_business_date(d(-5))
				res = make_reservation(PROP, self.rt, d(-5), d(-2), status="Checked In", room=rm)
				for off in (-5, -4, -3):
					self._set_business_date(d(off))
					folio_mod.post_room_night(res, d(off))
				self._set_business_date(d(-2))
				api.amend_stay(res.name, d(-5), d(1), confirm_price=1)
				ledger.force_advance_bill(res.name, nights="entire")
				self._set_business_date(d(leave_offset))
				res.reload()

				from kamra.checkout import early_departure_plan
				ed_plan = early_departure_plan(res)
				self.assertIsNotNone(ed_plan["billed_nights"])
				self.assertIn(policy, ed_plan["net_by_fee"])
				api.early_departure(res.name, "Travel plan changed")
				bill = frappe.get_doc("Folio", guest_folio(res.name))
				self.assertEqual(flt(bill.grand_total), expected_total)

	# K1-15
	def test_k1_15_early_departure_mixed_tax_rates_net_correct(self):
		make_property(PROP, country="India", currency="INR", business_date=TODAY, gst_mode="Slab")
		rt = make_room_type(PROP, "LUX", base_price=7000)
		frappe.get_doc({
			"doctype": "Season", "property": PROP, "season_name": "Peak Slab",
			"room_type": rt, "start_date": d(2), "end_date": d(2),
			"adjustment_type": "Absolute", "adjustment_value": 9000,
		}).insert(ignore_permissions=True)
		rm = make_room(PROP, rt, "401")
		res = make_reservation(PROP, rt, d(-1), d(3), status="Checked In", room=rm)
		folio_mod.post_room_night(res, d(-1))
		ledger.force_advance_bill(res.name, nights="entire")
		self.setting("early_departure_fee", "All Nights")
		from kamra.checkout import early_departure_plan
		ed = early_departure_plan(res)
		self.assertAlmostEqual(ed["net_by_fee"]["All Nights"]["net_change"], 0.0, places=2)
		api.early_departure(res.name, "Flight moved")
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		# Total = night d(-1) (7000 + 5% = 7350) + All Nights fee (14000*1.05 + 9000*1.18 = 14700 + 10620 = 25320) = 32670
		self.assertAlmostEqual(flt(bill.grand_total), 32670.0, places=2)

	# K1-16
	def test_k1_16_company_routed_and_70_30_split_reverse_on_own_folios(self):
		corp_name = "UT Meridian Advisory"
		if not frappe.db.exists("Corporate Account", corp_name):
			frappe.get_doc({
				"doctype": "Corporate Account", "company_name": corp_name, "credit_allowed": 1,
				"billing_rules": [{"charge_type": "Room", "pay_by": "Company"}],
			}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       company=corp_name, booking_type="Corporate")
		ledger.force_advance_bill(res.name, nights="entire")
		comp_folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Company"})
		g_folio = guest_folio(res.name)
		# Split d(1) room line 70/30 between Company folio and Guest folio
		comp_doc = frappe.get_doc("Folio", comp_folio)
		d1_row = next(c for c in comp_doc.charges if str(c.stay_date) == d(1) and c.charge_type == "Room")
		folio_mod.split_charge(comp_folio, d1_row.name, g_folio, percent=30)

		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		self.assertEqual({f["folio"] for f in bn["by_folio"]}, {comp_folio, g_folio})
		self.assertEqual(bn["credit_total"], 400000)
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
		self.assertEqual(flt(frappe.get_doc("Folio", g_folio).grand_total), 0.0)
		self.assertEqual(flt(frappe.get_doc("Folio", comp_folio).grand_total), 400000.0)

	# K1-17
	def test_k1_17_one_folio_open_one_closed_refuses_kmr_stay_003_atomically(self):
		corp_name = "UT Closed Folio Corp"
		if not frappe.db.exists("Corporate Account", corp_name):
			frappe.get_doc({
				"doctype": "Corporate Account", "company_name": corp_name, "credit_allowed": 1,
				"billing_rules": [{"charge_type": "Room", "pay_by": "Company"}],
			}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       company=corp_name, booking_type="Corporate")
		ledger.force_advance_bill(res.name, nights="entire")
		comp_folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Company"})
		g_folio = guest_folio(res.name)
		comp_doc = frappe.get_doc("Folio", comp_folio)
		d1_row = next(c for c in comp_doc.charges if str(c.stay_date) == d(1) and c.charge_type == "Room")
		folio_mod.split_charge(comp_folio, d1_row.name, g_folio, percent=30)
		# Close company folio (mark paid + Closed + invoice_number)
		frappe.db.set_value("Folio", comp_folio, {"status": "Closed", "invoice_number": "INV-UT-001"})

		g_before = len(frappe.get_doc("Folio", g_folio).charges)
		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in bn["blocked"]))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-003"):
			api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
		# Nothing written on the open guest folio either
		self.assertEqual(len(frappe.get_doc("Folio", g_folio).charges), g_before)
		self.assertEqual(str(res.reload().check_out_date), d(2))

	# K1-18
	def test_k1_18_open_folio_with_invoice_refuses_kmr_stay_003(self):
		res, folio_name = self._make_incident_stay()
		frappe.db.set_value("Folio", folio_name, "invoice_number", "INV-OPEN-001")
		bn = api.amend_stay_preview(res.name, d(-5), TODAY)["billed_nights"]
		self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in bn["blocked"]))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-003"):
			api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=bn["token"])
		# void_charges also guards _is_closed_or_invoiced on open-but-invoiced folios
		bill = frappe.get_doc("Folio", folio_name)
		with self.assertRaises(frappe.ValidationError):
			folio_mod.void_charges(bill, [bill.charges[0].name], "Should refuse invoiced")

	# K1-19
	def test_k1_19_audited_night_refuses_kmr_stay_002_both_directions(self):
		res, _ = self._make_incident_stay()
		# Direction 1: backdated check-out excludes audited night d(-1)
		bn1 = api.amend_stay_preview(res.name, d(-5), d(-1))["billed_nights"]
		self.assertTrue(any(n["state"] == "audited" for n in bn1["nights"]))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-002"):
			api.amend_stay(res.name, d(-5), d(-1), confirm_price=1, confirm_reversal=bn1["token"])

		# Direction 2: check-in moved to TODAY excludes audited nights d(-5)..d(-1)
		bn2 = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		self.assertTrue(any(n["state"] == "audited" for n in bn2["nights"]))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-002"):
			api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn2["token"])

	# K1-20 (Guard test for §3.2 — NOT_VOIDED vs STANDS_ON_ITS_DATE)
	def test_k1_20_guard_night_voided_after_its_date_is_not_credited_twice(self):
		"""Guard test: a night voided after its service date stays out of plan() (NOT_VOIDED)."""
		res, folio_name = self._make_incident_stay()
		bill = frappe.get_doc("Folio", folio_name)
		night_minus1 = next(c for c in bill.charges if str(c.stay_date) == d(-1) and not c.reversal_of)
		# Void night d(-1) today (posting_date = TODAY > stay_date = d(-1))
		folio_mod.void_charge(folio_name, night_minus1.name, "Already adjusted")
		# Check plan when shortening to d(-1): night d(-1) MUST NOT appear again!
		bn = api.amend_stay_preview(res.name, d(-5), d(-1))["billed_nights"]
		self.assertEqual([n["date"] for n in bn["nights"]], [TODAY])

	# K1-21
	def test_k1_21_tax_as_posted_ugx_usd_kwd_pair_nets_to_zero(self):
		specs = [
			("UT Tax UGX", "Uganda", "UGX", 0, 18, 400000, 72000),
			("UT Tax USD", "United States", "USD", 2, 12.5, 199.95, 24.99),
			("UT Tax KWD", "Kuwait", "KWD", 3, 5, 123.456, 6.173),
		]
		for prop_name, country, curr, places, tax_rate, amt, tax_amt in specs:
			with self.subTest(currency=curr):
				make_property(prop_name, country=country, currency=curr, business_date=TODAY,
				              gst_mode="Fixed", gst_rate_low=tax_rate, gst_rate_high=tax_rate)
				self.addCleanup(frappe.clear_document_cache, "Property", prop_name)
				rt = make_room_type(prop_name, "STD", base_price=amt)
				rm = make_room(prop_name, rt, "101")
				res = make_reservation(prop_name, rt, TODAY, d(2), status="Checked In", room=rm)
				bill = frappe.get_doc("Folio", guest_folio(res.name))
				bill.append("charges", {
					"posting_date": TODAY, "stay_date": d(1), "charge_type": "Room",
					"transaction_code": ledger.code_for_charge_type("Room"), "reservation": res.name,
					"description": "Split taxed night", "qty": 1, "rate": amt, "amount": amt,
					"gst_rate": tax_rate, "tax_as_posted": 1, "gst_amount": tax_amt, "auto_posted": 1,
				})
				folio_mod._recalculate(bill)
				bill.save(ignore_permissions=True)

				bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
				api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
				bill.reload()
				self.assertEqual(round(flt(bill.charges_total), places), 0)
				self.assertEqual(round(flt(bill.tax_total), places), 0)
				self.assertEqual(round(flt(bill.grand_total), places), 0)

	# K1-22
	def test_k1_22_contract_currency_night_reverses_at_posted_rate_with_fx_fields(self):
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room)
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		bill.append("charges", {
			"posting_date": TODAY, "stay_date": d(1), "charge_type": "Room",
			"transaction_code": ledger.code_for_charge_type("Room"), "reservation": res.name,
			"description": "USD contract night", "qty": 1, "rate": 370000, "amount": 370000,
			"gst_rate": 0, "auto_posted": 1,
			"contract_currency": "USD", "contract_fx_rate": 3700.0,
			"contract_fx_date": TODAY, "contract_fx_stale": 0,
		})
		folio_mod._recalculate(bill)
		bill.save(ignore_permissions=True)
		orig = bill.charges[-1]

		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
		bill.reload()
		rev = next(c for c in bill.charges if c.reversal_of == orig.name)
		self.assertEqual(rev.contract_currency, "USD")
		self.assertEqual(flt(rev.contract_fx_rate), 3700.0)
		self.assertEqual(str(rev.contract_fx_date), TODAY)
		self.assertEqual(rev.contract_fx_stale, 0)
		self.assertEqual(flt(rev.amount), -370000.0)

	# K1-23
	def test_k1_23_direct_doc_save_with_new_dates_refuses_kmr_stay_005(self):
		res, _ = self._make_incident_stay()
		res.check_out_date = TODAY
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-005"):
			res.save(ignore_permissions=True)
		self.assertEqual(str(res.reload().check_out_date), d(1))

	# K1-24 (Guard test — day-use stay)
	def test_k1_24_guard_day_use_stay_charge_never_out_of_window(self):
		"""Guard test: day-use stay check_in == check_out has window [d, d+1), so its charge is in window."""
		from kamra import stay_window
		res = make_reservation(PROP, self.rt, TODAY, TODAY, status="Checked In", room=self.room, is_day_use=1)
		folio_mod.post_room_night(res, TODAY)
		self.assertEqual(stay_window.window(TODAY, TODAY), (getdate(TODAY), getdate(d(1))))
		self.assertIsNone(stay_window.plan(res, TODAY, TODAY))

	# K1-25
	def test_k1_25_statistics_reversed_on_service_date_not_sold_and_zero_earned(self):
		res, _ = self._make_incident_stay()
		from kamra.reports import _day_stats
		before = _day_stats(PROP, TODAY, 10)
		self.assertGreaterEqual(before["rooms_sold"], 1)
		bn = api.amend_stay_preview(res.name, d(-5), TODAY)["billed_nights"]
		api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=bn["token"])
		after = _day_stats(PROP, TODAY, 10)
		self.assertEqual(after["rooms_sold"], before["rooms_sold"] - 1)
		self.assertEqual(after["room_revenue"], before["room_revenue"] - 400000)

	# K1-26
	def test_k1_26_log_insert_failure_rolls_back_everything(self):
		res, folio_name = self._make_incident_stay()
		bn = api.amend_stay_preview(res.name, d(-5), TODAY)["billed_nights"]
		charges_before = len(frappe.get_doc("Folio", folio_name).charges)

		from kamra import savings
		real_insert = savings._insert

		def fail_on_stay_log(row):
			if row.get("action_type") == "stay_charges_reversed":
				raise RuntimeError("Simulated audit log failure")
			return real_insert(row)

		with patch("kamra.savings._insert", side_effect=fail_on_stay_log):
			frappe.db.savepoint("k1_26_atomic")
			try:
				with self.assertRaises((RuntimeError, frappe.ValidationError)):
					api.amend_stay(res.name, d(-5), TODAY, confirm_price=1, confirm_reversal=bn["token"])
			finally:
				frappe.db.rollback(save_point="k1_26_atomic")

		self.assertEqual(str(res.reload().check_out_date), d(1))
		self.assertEqual(len(frappe.get_doc("Folio", folio_name).charges), charges_before)

	# K1-28
	def test_k1_28_batch_30_nights_x_3_lines_one_save_per_folio_90_reversals(self):
		make_property(PROP, country="Uganda", currency="UGX", business_date=TODAY,
		              gst_mode="Fixed", gst_rate_low=0, gst_rate_high=0, room_levy_percent=5)
		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Daily Meal",
			"price_per_adult": 10000,
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(31), status="Checked In", room=self.room,
		                       meal_plan=mp.name, adults=2)
		ledger.force_advance_bill(res.name, nights="entire")
		folio_name = guest_folio(res.name)
		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		self.assertEqual(len(bn["nights"]), 30)
		self.assertEqual(sum(len(n["lines"]) for n in bn["nights"]), 90)

		from frappe.model.document import Document
		orig_save = Document.save
		folio_saves = []

		def count_folio_saves(self_doc, *args, **kwargs):
			if self_doc.doctype == "Folio" and self_doc.name == folio_name:
				folio_saves.append(self_doc.name)
			return orig_save(self_doc, *args, **kwargs)

		with patch.object(Document, "save", count_folio_saves):
			api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])

		self.assertEqual(len(folio_saves), 1)
		bill = frappe.get_doc("Folio", folio_name)
		reversals = [c for c in bill.charges if c.reversal_of]
		self.assertEqual(len(reversals), 90)

	def test_k1_r1_early_departure_with_package_code_1400_no_overcharge(self):
		"""R1 P1-1: Early departure reverses package element lines (code 1400 / Allowance) across all 3 policies."""
		from kamra.checkout import early_departure_plan

		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Bed & Breakfast",
			"package_elements": [{
				"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Adult Night", "unit_allowance": 25000, "included_in_rate": 0,
			}],
		}).insert(ignore_permissions=True)
		for idx, (policy, expected) in enumerate(
			(("None", 450000.0), ("One Night", 850000.0), ("All Nights", 1250000.0)), start=1
		):
			with self.subTest(policy=policy):
				self.setting("early_departure_fee", policy)
				self._set_business_date(d(-1))
				rm = make_room(PROP, self.rt, f"ED{idx}")
				res = make_reservation(PROP, self.rt, d(-1), d(2), status="Checked In", room=rm,
				                       meal_plan=mp.name, adults=2)
				ledger.force_advance_bill(res.name, nights="entire")
				self._set_business_date(TODAY)
				res.reload()
				ed_plan = early_departure_plan(res)
				token = ed_plan["billed_nights"]["token"]
				api.early_departure(res.name, "Guest leaving early", confirm_reversal=token)
				doc = frappe.get_doc("Folio", guest_folio(res.name))
				self.assertEqual(flt(doc.grand_total), expected)

	def test_k1_r1_preview_includes_consumed_package_overage(self):
		"""R1 P2-1: Partly consumed allowance on a reversed night adjusts preview balance_after to match posted."""
		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Bed & Breakfast",
			"package_elements": [{
				"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Adult Night", "unit_allowance": 25000, "included_in_rate": 0,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       meal_plan=mp.name, adults=2)
		ledger.force_advance_bill(res.name, nights="entire")
		rpa_name = frappe.db.get_value("Reservation Package Allowance",
		                               {"reservation": res.name, "business_date": d(1)}, "name")
		frappe.db.set_value("Reservation Package Allowance", rpa_name, "consumed_amount", 30000)

		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		self.assertEqual(bn["overage_total"], 30000.0)
		self.assertEqual(bn["by_folio"][0]["balance_after"], 480000.0)
		self.assertTrue(any(n["code"] == "package_allowance_overage" for n in bn["notices"]))
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual(flt(doc.balance), bn["by_folio"][0]["balance_after"])

	def test_k1_r1_last_night_fixed_addon_reposted_when_shortening(self):
		"""R1 P2-2: Shortening an advance-billed stay preserves a Last Night Fixed Per Stay add-on on the new last night."""
		frappe.get_doc({
			"doctype": "Holiday Package", "property": PROP, "package_name": "Farewell Dinner",
			"room_type": self.rt, "start_date": TODAY, "end_date": d(5), "package_nights": 2,
			"price_2_pax": 800000, "elements": [{
				"element_name": "Farewell Dinner", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Fixed Per Stay", "posting_rhythm": "Last Night",
				"unit_allowance": 90000, "included_in_rate": 0,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(3), status="Checked In", room=self.room)
		ledger.force_advance_bill(res.name, nights="entire")
		self.assertEqual(flt(frappe.get_doc("Folio", guest_folio(res.name)).grand_total), 1290000.0)
		bn = api.amend_stay_preview(res.name, TODAY, d(2))["billed_nights"]
		self.assertEqual(bn["by_folio"][0]["balance_after"], 890000.0)
		api.amend_stay(res.name, TODAY, d(2), confirm_price=1, confirm_reversal=bn["token"])
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual(flt(doc.grand_total), 890000.0)

	def test_k1_r1_kmr_stay_003_sums_all_blocked_lines_on_closed_folio(self):
		"""R1 P1-4: KMR-STAY-003 sums ALL blocked lines on the closed folio rather than only the first line."""
		make_property(PROP, country="Uganda", currency="UGX", business_date=TODAY,
		              gst_mode="Fixed", gst_rate_low=0, gst_rate_high=0, room_levy_percent=5)
		corp = "UT Sum Corp"
		frappe.get_doc({
			"doctype": "Corporate Account", "company_name": corp, "credit_allowed": 1,
			"billing_rules": [
				{"charge_type": "Room", "pay_by": "Company"},
				{"charge_type": "Room Levy", "pay_by": "Company"},
			],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(4), status="Checked In", room=self.room,
		                       company=corp, booking_type="Corporate")
		ledger.force_advance_bill(res.name, nights="entire")
		comp_folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Company"})
		frappe.db.set_value("Folio", comp_folio, {"status": "Closed", "invoice_number": "INV-SUM-01"})

		with self.assertRaises(frappe.ValidationError) as ctx:
			api.amend_stay(res.name, TODAY, d(1), confirm_price=1)
		msg = str(ctx.exception)
		self.assertIn("KMR-STAY-003", msg)
		self.assertIn("1,260,000", msg)

	def test_k1_r2_pure_extension_with_pre_ks1_orphan_no_phantom_credit_or_pin(self):
		"""R2 P2-A: Extending a stay that has a pre-K-S1 orphan night shows no phantom credit and needs no PIN/locks."""
		from kamra import night_audit

		self._set_business_date(d(-1))
		res = make_reservation(PROP, self.rt, d(-1), d(1), status="Checked In", room=self.room)
		ledger.force_advance_bill(res.name, nights="entire")
		# Inject a pre-K-S1 orphan billed night outside the stay window (d(4))
		bill = frappe.get_doc("Folio", guest_folio(res.name))
		bill.append("charges", {
			"posting_date": d(-1), "stay_date": d(4), "charge_type": "Room",
			"transaction_code": "1000", "description": "Pre-KS1 orphan night",
			"qty": 1, "rate": 400000, "amount": 400000, "gst_rate": 0,
			"auto_posted": 1, "reservation": res.name,
		})
		bill.save(ignore_permissions=True)
		charges_before = len(bill.reload().charges)

		self._set_business_date(TODAY)
		frappe.db.set_value("Property", PROP, "require_cashier_pin", 1)
		frappe.clear_document_cache("Property", PROP)

		# R3 P3-3: run as Front Desk (non-Administrator, no PIN configured) so require_cashier_pin would fire on regression
		desk = ensure_user("ut-ks1-r3-desk@kamra.local", ["Front Desk"])
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- test non-admin Front Desk extension
		try:
			pv = api.amend_stay_preview(res.name, d(-1), d(2))
			self.assertIsNone(pv["billed_nights"])
			api.amend_stay(res.name, d(-1), d(2), confirm_price=1)
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore
		self.assertEqual(len(frappe.get_doc("Folio", bill.name).charges), charges_before)

		# Also verify night_audit.auto_extend_departures extends without PIN error on a due-out orphan stay
		self.setting("na_auto_extend", 1)
		self._set_business_date(d(2))
		auditor = ensure_user("ut-ks1-r2-auditor@kamra.local", ["Night Auditor"])
		frappe.set_user(auditor)  # nosemgrep: frappe-setuser -- test night auditor auto-extend
		try:
			out = night_audit.auto_extend_departures(PROP, d(2))
		finally:
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore
		row = next(r for r in out if r["reservation"] == res.name)
		self.assertTrue(row.get("extended"), row)
		self.assertEqual(str(res.reload().check_out_date), d(3))

	def test_k1_r2_fractional_tax_preview_matches_posted_balance_exact(self):
		"""R2 P3-1: Preview balance_after matches posted folio balance to the minor unit with fractional tax."""
		mp = frappe.get_doc({
			"doctype": "Meal Plan", "property": PROP, "code": "CP", "label": "Taxed Breakfast",
			"package_elements": [{
				"element_name": "Breakfast", "element_type": "Meal", "transaction_code": "1400",
				"allowance_basis": "Per Room Night", "unit_allowance": 25035, "gst_rate": 18,
				"included_in_rate": 0,
			}],
		}).insert(ignore_permissions=True)
		res = make_reservation(PROP, self.rt, TODAY, d(2), status="Checked In", room=self.room,
		                       meal_plan=mp.name, adults=1)
		ledger.force_advance_bill(res.name, nights="entire")
		bn = api.amend_stay_preview(res.name, TODAY, d(1))["billed_nights"]
		self.assertEqual(bn["by_folio"][0]["balance_after"], 429541)
		api.amend_stay(res.name, TODAY, d(1), confirm_price=1, confirm_reversal=bn["token"])
		doc = frappe.get_doc("Folio", guest_folio(res.name))
		self.assertEqual(flt(doc.balance), bn["by_folio"][0]["balance_after"])


class TestStayWindowConcurrency(IntegrationTestCase):
	"""K1-27: Real two-connection races — amend vs advance-bill, and amend vs folio close."""

	def _cleanup_prop(self, prop_name: str):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		for dt in ("Agent Action Log", "Folio Ledger Entry", "Folio", "Reservation",
		           "Room", "Room Type", "Property Setting"):
			for name in frappe.get_all(dt, filters={"property": prop_name}, pluck="name"):
				frappe.delete_doc(dt, name, force=True, ignore_permissions=True)
		if frappe.db.exists("Property", prop_name):
			frappe.delete_doc("Property", prop_name, force=True, ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- commit concurrent test cleanup

	def test_k1_27_concurrent_amend_vs_advance_bill_and_folio_close_preserve_invariant(self):
		from kamra import stay_window

		site = frappe.local.site
		suffix = uuid.uuid4().hex[:8]
		prop_name = f"UT Race Lodge {suffix}"
		make_property(prop_name, country="Uganda", currency="UGX", business_date=TODAY,
		              gst_mode="Fixed", gst_rate_low=0, gst_rate_high=0, require_cashier_pin=0)
		write_kv(prop_name, "use_cashier_tills", 0)
		clear_cache(prop_name)
		rt = make_room_type(prop_name, f"R{suffix[:3]}", base_price=400000)
		rm1 = make_room(prop_name, rt, f"5{suffix[:3]}")
		rm2 = make_room(prop_name, rt, f"6{suffix[:3]}")

		# Scenario A: amend shorten vs force_advance_bill (both directions: A1 random race, A2 amend-first!)
		res_a = make_reservation(prop_name, rt, TODAY, d(3), status="Checked In", room=rm1,
		                         guest=make_guest("Bina", last_name=f"Patel{suffix}"))
		rm3 = make_room(prop_name, rt, f"7{suffix[:3]}")
		res_a2 = make_reservation(prop_name, rt, TODAY, d(3), status="Checked In", room=rm3,
		                          guest=make_guest("Dara", last_name=f"Mensah{suffix}"))
		# Scenario B: amend shorten (with token for d(2)) vs close_folio (on a Company folio)
		corp = f"UT Race Corp {suffix}"
		frappe.get_doc({
			"doctype": "Corporate Account", "company_name": corp, "credit_allowed": 1,
			"billing_rules": [{"charge_type": "Room", "pay_by": "Company"}],
		}).insert(ignore_permissions=True)
		res_b = make_reservation(prop_name, rt, TODAY, d(3), status="Checked In", room=rm2,
		                         guest=make_guest("Kofi", last_name=f"Mensah{suffix}"),
		                         company=corp, booking_type="Corporate")
		with patch("kamra.folio.nowdate", return_value=TODAY), \
		     patch("kamra.business_date.nowdate", return_value=TODAY), \
		     patch("kamra.ledger.nowdate", return_value=TODAY):
			ledger.force_advance_bill(res_b.name, nights="entire")
		comp_b = frappe.db.get_value("Folio", {"reservation": res_b.name, "folio_type": "Company"})
		# Settle comp_b so close_folio can succeed if it wins the lock
		comp_doc = frappe.get_doc("Folio", comp_b)
		comp_doc.append("payments", {"posting_date": TODAY, "mode": "Cash", "amount": comp_doc.grand_total})
		folio_mod._recalculate(comp_doc, payments_only=True)
		comp_doc.save(ignore_permissions=True)
		token_b = api.amend_stay_preview(res_b.name, TODAY, d(2))["billed_nights"]["token"]
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- expose fixture to worker threads

		try:
			# --- Race A: amend shorten vs advance bill ---
			barrier_a = threading.Barrier(2)
			outcomes_a = []
			lock_a = threading.Lock()

			def run_a(kind: str):
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
					frappe.db.sql("SELECT check_out_date FROM `tabReservation` WHERE name=%s", (res_a.name,))
					barrier_a.wait(timeout=15)
					with patch("kamra.folio.nowdate", return_value=TODAY), \
					     patch("kamra.business_date.nowdate", return_value=TODAY), \
					     patch("kamra.ledger.nowdate", return_value=TODAY), \
					     patch("kamra.webhooks._enqueue"):
						if kind == "amend":
							api.amend_stay(res_a.name, TODAY, d(2), confirm_price=1)
						else:
							ledger.force_advance_bill(res_a.name, nights="entire")
					frappe.db.commit()  # nosemgrep: frappe-manual-commit -- commit worker tx
					with lock_a:
						outcomes_a.append((kind, "ok", ""))
				except Exception as exc:
					frappe.db.rollback()
					with lock_a:
						outcomes_a.append((kind, "err", str(exc)))
				finally:
					frappe.destroy()

			t1 = threading.Thread(target=run_a, args=("amend",))
			t2 = threading.Thread(target=run_a, args=("advance",))
			t1.start()
			t2.start()
			t1.join(timeout=30)
			t2.join(timeout=30)

			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- refresh snapshot
			res_a.reload()
			# Final committed state MUST satisfy I1 (zero out-of-window night charges!)
			self.assertIsNone(
				stay_window.plan(res_a, res_a.check_in_date, res_a.check_out_date),
				f"Invariant I1 violated after Race A: {outcomes_a}",
			)

			# --- Race A2 (R1 P2-4): amend acquires lock FIRST while advance_bill waits ---
			amend_locked = threading.Event()
			outcomes_a2 = []
			lock_a2 = threading.Lock()

			def run_a2(kind: str):
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
					frappe.db.sql("SELECT check_out_date FROM `tabReservation` WHERE name=%s", (res_a2.name,))
					with patch("kamra.folio.nowdate", return_value=TODAY), \
					     patch("kamra.business_date.nowdate", return_value=TODAY), \
					     patch("kamra.ledger.nowdate", return_value=TODAY), \
					     patch("kamra.webhooks._enqueue"):
						if kind == "amend":
							real_lock = stay_window.lock_stay_folios

							def signal_after_lock(*a, **kw):
								out = real_lock(*a, **kw)
								amend_locked.set()
								return out

							with patch.object(stay_window, "lock_stay_folios", side_effect=signal_after_lock):
								api.amend_stay(res_a2.name, TODAY, d(2), confirm_price=1)
						else:
							amend_locked.wait(timeout=15)
							ledger.force_advance_bill(res_a2.name, nights="entire")
					frappe.db.commit()  # nosemgrep: frappe-manual-commit -- commit worker tx
					with lock_a2:
						outcomes_a2.append((kind, "ok", ""))
				except Exception as exc:
					frappe.db.rollback()
					with lock_a2:
						outcomes_a2.append((kind, "err", str(exc)))
				finally:
					frappe.destroy()

			t1b = threading.Thread(target=run_a2, args=("amend",))
			t2b = threading.Thread(target=run_a2, args=("advance",))
			t1b.start()
			t2b.start()
			t1b.join(timeout=30)
			t2b.join(timeout=30)

			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- refresh snapshot
			res_a2.reload()
			self.assertEqual(str(res_a2.check_out_date), d(2), f"Amend-first did not win Race A2: {outcomes_a2}")
			self.assertIsNone(
				stay_window.plan(res_a2, res_a2.check_in_date, res_a2.check_out_date),
				f"Invariant I1 violated after Race A2 (amend-first): {outcomes_a2}",
			)

			# --- Race B: amend shorten vs close_folio ---
			barrier_b = threading.Barrier(2)
			outcomes_b = []
			lock_b = threading.Lock()

			def run_b(kind: str):
				frappe.init(site=site)
				frappe.connect()
				try:
					frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
					frappe.db.sql("SELECT status FROM `tabFolio` WHERE name=%s", (comp_b,))
					barrier_b.wait(timeout=15)
					with patch("kamra.folio.nowdate", return_value=TODAY), \
					     patch("kamra.business_date.nowdate", return_value=TODAY), \
					     patch("kamra.ledger.nowdate", return_value=TODAY), \
					     patch("kamra.webhooks._enqueue"):
						if kind == "amend":
							api.amend_stay(res_b.name, TODAY, d(2), confirm_price=1, confirm_reversal=token_b)
						else:
							folio_mod.close_folio(comp_b)
					frappe.db.commit()  # nosemgrep: frappe-manual-commit -- commit worker tx
					with lock_b:
						outcomes_b.append((kind, "ok", ""))
				except Exception as exc:
					frappe.db.rollback()
					with lock_b:
						outcomes_b.append((kind, "err", str(exc)))
				finally:
					frappe.destroy()

			t3 = threading.Thread(target=run_b, args=("amend",))
			t4 = threading.Thread(target=run_b, args=("close",))
			t3.start()
			t4.start()
			t3.join(timeout=30)
			t4.join(timeout=30)

			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- refresh snapshot
			res_b.reload()
			self.assertIsNone(
				stay_window.plan(res_b, res_b.check_in_date, res_b.check_out_date),
				f"Invariant I1 violated after Race B: {outcomes_b}",
			)
		finally:
			self._cleanup_prop(prop_name)
			if frappe.db.exists("Corporate Account", corp):
				frappe.delete_doc("Corporate Account", corp, force=True, ignore_permissions=True)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit -- cleanup corporate account
