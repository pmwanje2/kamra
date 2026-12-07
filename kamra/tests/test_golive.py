# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""Go-live import parsing, role gates, opening fees and balance reconciliation."""

import unittest
from decimal import Decimal
from unittest.mock import patch

import frappe

from kamra import api, folio, golive, migrate
from kamra.tests.audit_fixtures import (
	PROP_A, TODAY, AuditTestCase, d, make_property, make_reservation, make_room, make_room_type,
)


class TestAmounts(unittest.TestCase):
	def test_formats(self):
		self.assertEqual(golive._amount("12,600.00"), 12600.0)
		self.assertEqual(golive._amount("(2,000)"), -2000.0)
		self.assertEqual(golive._amount("-450.5"), -450.5)
		self.assertEqual(golive._amount("SAR 300"), 300.0)
		self.assertEqual(golive._amount("0"), 0.0)
		self.assertIsNone(golive._amount("  "))

	def test_garbage_is_refused(self):
		with self.assertRaises(ValueError):
			golive._amount("n/a")
		with self.assertRaises(ValueError):
			golive._amount("1.2.3")


class TestCompaniesFile(unittest.TestCase):
	def test_credit_terms_and_issues(self):
		csv = ("Company,GSTIN,Credit Limit,Credit Allowed\n"
		       "Acme,29AAA,\"50,000\",\n"      # a limit implies credit
		       "Cash Co,,,No\n"
		       "acme,,,Yes\n"                  # listed twice
		       "Bad Co,,-5,\n")
		_h, mapping, rows, issues = golive._normalize_companies(csv)
		self.assertEqual(mapping["tax_id"], "GSTIN")
		self.assertEqual([r["company_name"] for r in rows], ["Acme", "Cash Co"])
		self.assertTrue(rows[0]["credit_allowed"])
		self.assertEqual(rows[0]["credit_limit"], 50000)
		self.assertFalse(rows[1]["credit_allowed"])
		self.assertEqual([i["row"] for i in issues], [3, 4])

	def test_credit_days_column(self):
		csv = ("Company Name,Credit Limit,Payment Terms\n"
		       "Acme,10000,Net 45\n"
		       "Beta,5000,\n"                   # blank = property default
		       "Gamma,5000,30 days\n"
		       "Cash Terms,5000,0\n"            # due on receipt
		       "COD Co,5000,On receipt\n"
		       "Delta,5000,forever\n")
		_h, mapping, rows, issues = golive._normalize_companies(csv)
		self.assertEqual(mapping["credit_days"], "Payment Terms")
		self.assertEqual([(r["company_name"], r["credit_days"]) for r in rows],
		                 [("Acme", 45), ("Beta", None), ("Gamma", 30),
		                  ("Cash Terms", 0), ("COD Co", 0)])
		self.assertEqual([i["row"] for i in issues], [6])
		self.assertIn("Credit Days", golive.TEMPLATES["companies"][1])

	def test_missing_name_column(self):
		_h, _m, rows, issues = golive._normalize_companies("Phone\n123\n")
		self.assertEqual(rows, [])
		self.assertIn("Company Name", issues[0]["error"])


class TestKeys(unittest.TestCase):
	def test_import_key_is_stable(self):
		row = {"guest_name": "A", "room_type": "P-DLX",
		       "check_in": "2026-10-01", "check_out": "2026-10-03"}
		self.assertEqual(migrate.import_key(row), migrate.import_key(dict(row)))
		self.assertTrue(migrate.import_key(row).startswith("import:auto:"))
		self.assertEqual(migrate.import_key({**row, "reservation_no": "R-9"}),
		                 "import:R-9")

	def test_ar_key_by_invoice(self):
		a = {"company": "Acme Ltd", "invoice_no": "INV-1", "amount": 10}
		b = {"company": "ACME LTD", "invoice_no": "INV-1", "amount": 99}
		c = {"company": "Acme Ltd", "invoice_no": "INV-2", "amount": 10}
		self.assertEqual(golive._ar_key(a), golive._ar_key(b))
		self.assertNotEqual(golive._ar_key(a), golive._ar_key(c))


class TestRoleGate(unittest.TestCase):
	def test_finance_only(self):
		for fn in (golive.run_opening, golive.preview_opening,
		           golive.run_companies, golive.preview_companies,
		           golive.reconcile, golive.csv_template):
			self.assertEqual(
				fn._kamra_roles,
				{"Finance", "Hotel Admin", "System Manager", "Administrator"},
				fn.__name__)

	def test_front_desk_refused(self):
		with patch("frappe.get_roles", return_value=["Front Desk"]):
			with self.assertRaises(frappe.PermissionError):
				golive.run_opening("P", "Type,Amount\nIn-house,1\n")


class TestOpeningFees(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A, business_date=TODAY, cleaning_fee=750, pets_allowed=1,
		              pet_charge=300, pet_charge_basis="Per stay")
		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "101")
		self.stay = make_reservation(PROP_A, rt, TODAY, d(2), room=room, pets=1,
		                             idempotency_key="import:OLD-1")

	def test_carried_forward_stay_reconciles_without_arrival_fees(self):
		# The booking import checks in a guest already in house at cutover.
		self.stay.flags.carried_forward = True
		self.stay.status = "Checked In"
		self.stay.save()
		doc = frappe.get_doc("Folio", {"reservation": self.stay.name, "folio_type": "Guest"})
		self.assertEqual([row.charge_type for row in doc.charges], [])

		opening = "Type,Reservation No,Amount\nIn-house,OLD-1,12600\n"
		first = golive.run_opening(PROP_A, opening)
		self.assertEqual(first["errors"], [])
		self.assertEqual(first["posted"]["in_house"], 1)
		self.assertEqual(golive.run_opening(PROP_A, opening)["already_posted"], 1)
		self.assertTrue(golive.reconcile(PROP_A, opening_csv=opening)["ready"])

		# A later open has a fresh Reservation document; the opening balance remains the only debit.
		folio.open_folio(frappe.get_doc("Reservation", self.stay.name))
		doc.reload()
		self.assertEqual([(row.charge_type, row.amount) for row in doc.charges],
		                 [("Opening Balance", 12600)])
		self.assertEqual(doc.balance, 12600)
		self.assertEqual(frappe.get_all("Folio Ledger Entry",
			filters={"folio": doc.name, "ledger": "Guest"}, pluck="debit"), [12600])

	def test_transferred_opening_balance_still_identifies_carried_forward_stay(self):
		make_room(PROP_A, self.stay.room_type, "102")
		bookings = ("Reservation No,Guest Name,Phone,Room Type,Room,Check In,Check Out,Total Amount,Status\n"
		            f"OLD-2,Window Transfer,+917000022802,{self.stay.room_type},102,{d(-1)},{d(2)},15000,In House\n")
		imported = migrate.run_import(PROP_A, bookings)
		self.assertEqual(imported["errors"], [])
		stay = frappe.get_doc("Reservation", imported["reservations"][0])
		stay.db_set("pets", 1)  # The bookings CSV has no pet-count column.
		opening = "Type,Reservation No,Amount\nIn-house,OLD-2,12600\n"
		self.assertEqual(golive.run_opening(PROP_A, opening)["posted"]["in_house"], 1)
		window = folio.existing_guest_window(stay.name)
		guest = frappe.get_doc("Folio", window.name)
		self.assertEqual([(c.charge_type, c.amount) for c in guest.charges], [("Opening Balance", 12600)])
		extra = frappe.get_doc("Folio", folio.open_window(reservation=stay.name, window_no=2))
		self.assertEqual(extra.folio_type, "Extra")
		api.transfer_folio_charge(guest.name, guest.charges[0].name, extra.name)

		preview = folio.reservation_advance_balance(stay, window)
		folio.open_folio(stay)
		guest.reload()
		extra.reload()
		self.assertEqual((preview, guest.balance, guest.balance + extra.balance), (0, 0, 12600))
		self.assertEqual(guest.charges, [])
		self.assertTrue(golive.reconcile(PROP_A, opening_csv=opening)["ready"])
		self.assertEqual(golive.run_opening(PROP_A, opening)["already_posted"], 1)

		# Voiding the amount on a later day does not change the original cutover date.
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		folio.void_charge(extra.name, extra.charges[0].name, "Correct legacy balance")
		self.assertEqual(str(folio.carried_forward_until(stay.name)), TODAY)
		self.assertEqual(folio.reservation_advance_balance(stay, window), 0)
		self.assertEqual(golive.run_opening(PROP_A, opening)["already_posted"], 1)

	def test_caller_ar_key_does_not_duplicate_room_matched_opening_balance(self):
		self.stay.idempotency_key = "opening-ar:partner-4711"
		self.stay.flags.carried_forward = True
		self.stay.status = "Checked In"
		self.stay.save()
		opening = "Type,Room,Amount\nIn-house,101,12600\n"
		first = golive.run_opening(PROP_A, opening)
		self.assertEqual(first["errors"], [])
		self.assertEqual(first["posted"]["in_house"], 1)
		retry = golive.run_opening(PROP_A, opening)
		doc = frappe.get_doc("Folio", folio.existing_guest_window(self.stay.name).name)
		self.assertEqual((retry["already_posted"], retry["posted"]["in_house"], doc.balance), (1, 0, 12600))
		self.assertTrue(golive.reconcile(PROP_A, opening_csv=opening)["ready"])

		# Neither an AR-shaped key nor the import channel alone identifies a synthetic invoice.
		self.stay.db_set("idempotency_key", "opening-ar:" + "a" * 20)
		self.assertEqual(golive.run_opening(PROP_A, opening)["already_posted"], 1)
		self.stay.db_set({"idempotency_key": "opening-ar:partner-4711", "channel": golive.CHANNEL})
		self.assertEqual(golive.run_opening(PROP_A, opening)["already_posted"], 1)

	def test_moved_pet_fee_is_not_posted_again_on_guest_window(self):
		self.stay.quote_snapshot = {"line_items": [
			{"component": "cleaning_fee", "amount": 10, "tax_amount": 2},
			{"component": "pet_charge", "amount": 20, "tax_amount": 4},
		]}
		guest = frappe.get_doc("Folio", folio.open_folio(self.stay))
		self.assertEqual(guest.balance, 36)
		pet = next(c for c in guest.charges if c.charge_type == "Pet Charge")
		# Older automatic fees may identify their stay only through their source folio.
		frappe.db.set_value("Folio Charge", pet.name, "reservation", None)
		extra = frappe.get_doc("Folio", folio.open_window(reservation=self.stay.name, window_no=2))
		api.transfer_folio_charge(guest.name, pet.name, extra.name)
		extra.reload()
		self.assertEqual((guest.reload().balance, extra.balance), (12, 24))
		preview = folio.reservation_advance_balance(self.stay, folio.existing_guest_window(self.stay.name))
		folio.open_folio(self.stay)
		self.assertEqual((preview, guest.reload().balance + extra.balance), (12, 36))
		self.assertEqual(extra.charges[0].reservation, self.stay.name)

	def test_regular_arrival_previews_and_posts_both_quoted_fees_once(self):
		self.stay.quote_snapshot = {"line_items": [
			{"component": "cleaning_fee", "amount": 10, "tax_amount": 2},
			{"component": "pet_charge", "amount": 20, "tax_amount": 4},
		]}
		preview = folio.reservation_advance_balance(self.stay, None)
		self.assertIsNone(folio.existing_guest_window(self.stay.name))
		name = folio.open_folio(self.stay)
		self.assertEqual(folio.open_folio(self.stay), name)
		doc = frappe.get_doc("Folio", name)
		self.assertCountEqual([row.charge_type for row in doc.charges], ["Cleaning Fee", "Pet Charge"])
		self.assertEqual((preview, doc.balance), (36, 36))

	def test_cross_stay_opening_balance_transfer_keeps_original_import_idempotent(self):
		room = make_room(PROP_A, self.stay.room_type, "102")
		payer = make_reservation(PROP_A, self.stay.room_type, TODAY, d(2), room=room)
		for stay in (self.stay, payer):
			stay.flags.carried_forward = True
			stay.status = "Checked In"
			stay.save()
		opening = "Type,Room,Amount\nIn-house,101,12600\n"
		self.assertEqual(golive.run_opening(PROP_A, opening)["posted"]["in_house"], 1)
		guest = frappe.get_doc("Folio", folio.existing_guest_window(self.stay.name).name)
		charge = guest.charges[0]
		# Legacy imports carry the reservation only on their guest window.
		frappe.db.set_value("Folio Charge", charge.name, "reservation", None)
		moved = api.transfer_folio_charges(guest.name, [charge.name], to_reservation=payer.name,
		                                  reason="Second room is paying")
		retry = golive.run_opening(PROP_A, opening)
		target = frappe.get_doc("Folio", moved["to_folio"])
		self.assertEqual((retry["already_posted"], guest.reload().balance + target.balance,
		                  target.charges[0].reservation), (1, 12600, self.stay.name))

	def test_scheduled_pet_and_cleaning_do_not_replace_quoted_stay_fees(self):
		from kamra import fixed_charges
		from kamra.tests.test_p29_fixed_charges import _ensure_txn_code

		self.stay.db_set("pets", 0)
		for code, fee, description in (("8131", "Pet Charge", "Grooming"),
		                               ("8132", "Cleaning Fee", "Laundry service")):
			_ensure_txn_code(code, description, fee, PROP_A)
			fixed_charges.save_fixed_charge(self.stay.name, {
				"transaction_code": code, "charge_type": fee, "description": description,
				"unit_price": 5, "frequency": "On Arrival", "window_no": 2,
			})
		posted = fixed_charges.post_fixed_charges_for_date(self.stay, TODAY, trigger="arrival")
		self.assertEqual((posted["count"], posted["amount"]), (2, 10))
		extra = frappe.get_doc("Folio", {"reservation": self.stay.name, "window_no": 2})
		self.stay.db_set("pets", 1)
		self.stay.quote_snapshot = {"line_items": [
			{"component": "cleaning_fee", "amount": 10, "tax_amount": 2},
			{"component": "pet_charge", "amount": 20, "tax_amount": 4},
		]}
		self.assertEqual(folio.reservation_advance_balance(self.stay, None), 36)
		guest = frappe.get_doc("Folio", folio.open_folio(self.stay))
		self.assertCountEqual([(c.charge_type, c.total) for c in guest.charges],
		                      [("Cleaning Fee", 12), ("Pet Charge", 24)])
		pet = next(c for c in guest.charges if c.charge_type == "Pet Charge")
		api.transfer_folio_charge(guest.name, pet.name, extra.name)
		folio.open_folio(self.stay)
		self.assertEqual((guest.reload().balance, extra.reload().balance), (12, 34))

	def test_transferred_grooming_charge_keeps_its_schedule_and_transfer_retry(self):
		from kamra import fixed_charges
		from kamra.tests.test_p29_fixed_charges import _ensure_txn_code

		self.stay.db_set("pets", 0)
		code = _ensure_txn_code("8131", "Grooming", "Pet Charge", PROP_A)
		fixed_charges.save_fixed_charge(self.stay.name, {
			"transaction_code": code, "unit_price": 5, "frequency": "On Arrival", "window_no": 2,
		})
		guest = frappe.get_doc("Folio", folio.open_folio(self.stay))
		extra = frappe.get_doc("Folio", {"reservation": self.stay.name, "window_no": 2})
		ids = [extra.charges[0].name]
		for _ in range(2):
			api.transfer_folio_charges(extra.name, ids, to_folio=guest.name,
			                          idempotency_key="move-grooming")
		self.stay.db_set("pets", 1)
		self.stay.quote_snapshot = {"line_items": [{"component": "pet_charge", "amount": 20, "tax_amount": 4}]}
		window = folio.existing_guest_window(self.stay.name)
		before = guest.reload().balance
		self.assertEqual(folio.reservation_advance_balance(self.stay, window), before + 24)
		folio.open_folio(self.stay)
		self.assertEqual((guest.reload().balance, extra.reload().balance), (before + 24, 0))

	def _legacy_grooming_transfer(self, currency="INR"):
		from kamra import fixed_charges
		from kamra.tests.test_p29_fixed_charges import _ensure_txn_code

		frappe.db.set_value("Property", PROP_A, "cleaning_fee", 0)
		frappe.clear_document_cache("Property", PROP_A)
		self.stay.quote_snapshot = {"line_items": []}
		self.stay.db_set("pets", 0)
		code = _ensure_txn_code("8131", "Grooming", "Pet Charge", PROP_A)
		fixed_charges.save_fixed_charge(self.stay.name, {
			"transaction_code": code, "currency": currency, "unit_price": 5,
			"frequency": "On Arrival", "window_no": 2,
		})
		guest = frappe.get_doc("Folio", folio.open_folio(self.stay))
		extra = frappe.get_doc("Folio", {"reservation": self.stay.name, "window_no": 2})
		charge = extra.charges[0]
		key = charge.idempotency_key
		self.assertTrue(key.startswith("fc:"))
		# From here on only the pre-upgrade transfer evidence is available.
		frappe.db.set_value("Folio Charge", charge.name, "fixed_charge_key", None)
		api.transfer_folio_charges(extra.name, [charge.name], to_folio=guest.name,
		                          idempotency_key="grooming-to-guest")
		moved = guest.reload().charges[0]
		self.assertFalse(moved.fixed_charge_key)
		self.assertEqual(moved.idempotency_key, "grooming-to-guest")
		return guest, extra, key

	def _quote_new_pet(self):
		self.stay.db_set("pets", 1)
		self.stay.quote_snapshot = {"line_items": [{"component": "pet_charge", "amount": 20, "tax_amount": 4}]}
		return folio.reservation_advance_balance(self.stay, folio.existing_guest_window(self.stay.name))

	def test_backfill_recovers_grooming_transfer_before_upgrade(self):
		from kamra.patches.v48.backfill_fixed_charge_key import execute

		guest, extra, key = self._legacy_grooming_transfer()
		execute()
		execute()
		row = guest.reload().charges[0]
		self.assertEqual((row.fixed_charge_key, row.idempotency_key), (key, "grooming-to-guest"))
		self.assertEqual(self._quote_new_pet(), 29)
		folio.open_folio(self.stay)
		self.assertEqual((guest.reload().balance, extra.reload().balance), (29, 0))

	def test_backfill_follows_grooming_transfer_to_another_stay(self):
		from kamra.patches.v48.backfill_fixed_charge_key import execute

		guest, extra, key = self._legacy_grooming_transfer()
		room = make_room(PROP_A, self.stay.room_type, "102")
		payer = make_reservation(PROP_A, self.stay.room_type, TODAY, d(2), room=room, status="Checked In")
		ids = [guest.charges[0].name]
		args = {"to_reservation": payer.name, "reason": "Second room pays for grooming",
		        "idempotency_key": "grooming-to-payer"}
		result = api.transfer_folio_charges(guest.name, ids, **args)
		target = frappe.get_doc("Folio", result["to_folio"])
		self.assertFalse(target.charges[0].fixed_charge_key)
		execute()
		execute()
		row = target.reload().charges[0]
		self.assertEqual((row.fixed_charge_key, row.idempotency_key), (key, "grooming-to-payer"))
		self.assertTrue(api.transfer_folio_charges(guest.name, ids, **args)["idempotent_replay"])
		self.assertEqual(self._quote_new_pet(), 24)
		folio.open_folio(self.stay)
		self.assertEqual((guest.reload().balance, extra.reload().balance, target.balance), (24, 0, 5))

	def test_backfill_recovers_transferred_foreign_grooming_without_versions(self):
		from kamra.patches.v48.backfill_fixed_charge_key import execute

		with patch("kamra.pricing.posting_fx_rate", return_value=(Decimal("2"), TODAY)):
			guest, extra, key = self._legacy_grooming_transfer(currency="EUR")
		row = guest.charges[0]
		self.assertEqual((row.contract_currency, row.contract_fx_rate, row.rate, guest.balance),
		                 ("EUR", 2, 10, 10))
		frappe.db.delete("Version", {"ref_doctype": "Folio", "docname": ("in", [extra.name, guest.name])})
		# Inconsistent FX evidence cannot identify the original posting.
		frappe.db.set_value("Folio Charge", row.name, "contract_fx_rate", 3)
		execute()
		self.assertFalse(guest.reload().charges[0].fixed_charge_key)
		frappe.db.set_value("Folio Charge", row.name, "contract_fx_rate", 2)

		execute()
		execute()
		row = guest.reload().charges[0]
		self.assertEqual((row.fixed_charge_key, row.idempotency_key), (key, "grooming-to-guest"))
		self.assertEqual(self._quote_new_pet(), 34)
		folio.open_folio(self.stay)
		self.assertEqual((guest.reload().balance, extra.reload().balance), (34, 0))
