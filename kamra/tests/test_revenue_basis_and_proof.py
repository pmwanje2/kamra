"""Integration contracts for earned revenue, cutover balances and daily settlement."""
import hashlib
import json
from pathlib import Path

import frappe

from kamra import audit_report, ledger
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	AuditTestCase,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

D1, D2, D3 = "2026-12-01", "2026-12-02", "2026-12-03"


class TestRevenueBasis(AuditTestCase):
	def window(self, prop=PROP_A, currency="UGX"):
		make_property(prop, business_date=D1, currency=currency)
		rt = make_room_type(prop)
		res = make_reservation(prop, rt, D1, "2026-12-11", status="Checked In", room=make_room(prop, rt, "101"))
		return frappe.get_doc("Folio", guest_folio(res.name))

	def charge(self, doc, billed, earned, amount, kind="Room", tax=0, **fields):
		row = doc.append("charges", dict(posting_date=billed, stay_date=earned, amount=amount,
		                                 charge_type=kind, total=amount + tax, gst_amount=tax,
		                                 transaction_code=fields.pop("transaction_code", ledger.code_for_charge_type(kind)), **fields))
		row.db_insert()
		ledger.record_charge_ledger(doc, row, business_date=billed)
		return row.name

	def test_december(self):
		from kamra.revenue_basis import daily_room_revenue, room_revenue
		data = json.loads((Path(__file__).parent / "fixtures/december_revenue_golden.json").read_text())
		# Room charges as posted, independent of the fixture's expected daily totals.
		current = [290333, 290334, 320000, 630000, 321000, 690333, 290333, 1105981, 290387]
		for prop, golden in zip((PROP_A, PROP_B), data["properties"], strict=True):
			doc = self.window(prop, golden["currency"])
			ugx = golden["currency"] == "UGX"
			for i, amount in enumerate(current if ugx else [100, 200, 300] * 3, 1):
				day = f"2026-12-{i:02}"
				# The current-night portion can represent several distinct rooms.
				count = ([1, 1, 1, 2, 1, 2, 1, 3, 1] if ugx else [1, 2, 3] * 3)[i - 1]
				rate, remainder = divmod(amount, count)
				for room in range(count):
					self.charge(doc, day, day, rate + (room < remainder), share_room=f"current-{room}")
			if ugx:
				for bill, stay, amount in [(1, 2, 377861), (6, 7, 400000), (8, 9, 400000), (8, 10, 400000)]:
					self.charge(doc, f"2026-12-{bill:02}", f"2026-12-{stay:02}", amount)
			daily = daily_room_revenue(prop, D1, "2026-12-09")
			opening = 0
			for day in golden["daily"]:
				result = daily[day["date"]]
				self.assertEqual(sum(r[1] for r in result["categories"]), day["rooms"])
				self.assertEqual((result["earned"], result["billed"]), (day["earned"], day["billed"]))
				bridge = result["deferral"]
				self.assertEqual(bridge["opening"], opening)
				opening += day["deferral"]
				self.assertEqual(bridge["closing"], opening)
				self.assertEqual(bridge["billed_ahead"] - bridge["released"], day["deferral"])
			mtd = room_revenue(prop, D1, "2026-12-09")
			self.assertEqual((mtd["earned"], mtd["billed"], mtd["deferral"]["closing"]),
			                 tuple(golden["mtd"][k] for k in ("earned", "billed", "deferral")))

	def test_void_before_and_after_service(self):
		from kamra.revenue_basis import room_revenue
		doc = self.window()
		for void, rate in ((D2, 150), ("2026-12-04", 200)):
			source = self.charge(doc, D1, D3, rate)
			self.charge(doc, void, D3, -rate, reversal_of=source)
		for day, earned, closing in [(D1, 0, 350), (D2, 0, 200), (D3, 200, 0), ("2026-12-04", -200, 0)]:
			result = room_revenue(PROP_A, day, day)
			self.assertEqual((result["earned"], result["deferral"]["closing"]), (earned, closing))

	def test_cutover_and_advance_billing_proof(self):
		doc = self.window()
		for kind, amount in (("Room", 100), ("Room Levy", 4), ("Extra Guests", 10), ("Meal Plan", 20)):
			self.charge(doc, D1, D2, amount, kind, tax=2 if kind == "Room" else 0)
		self.charge(doc, D1, None, 45, "Opening Balance")
		for mode, amount, reference in (("Cash", 33, f"opening-deposit:{doc.reservation}"), ("Prior-system advance", 7, None)):
			row = doc.append("payments", dict(posting_date=D1, mode=mode, payment_kind="Advance",
			                                  amount=amount, reference=reference))
			row.db_insert()
			ledger.record_payment_ledger(doc, row.as_dict(), opening_deposit=True)
		# K-FIGURES-1 (§7.3 #3): department tax is earned (aligned with earned revenue), so
		# the billed-ahead room tax (2) defers from D1 (movement 136, tax 0) to D2 (movement -136, tax 6).
		for day, revenue, tax, movement, lhs in [(D1, 0, 0, 136, 181), (D2, 130, 6, -136, 0)]:
			period = audit_report._period(PROP_A, "Day", day, day, 1)
			proof = period["departmental_reconciliation"]
			self.assertEqual((period["total_revenue"], period["tax"]), (revenue, tax))
			self.assertEqual((proof["deferral_movement"], proof["lhs"], proof["rhs"]), (movement, lhs, lhs))
			self.assertEqual(proof["opening_balances"], 45 if day == D1 else 0)
			self.assertEqual(proof["prior_system_advances"], 40 if day == D1 else 0)
			self.assertEqual((proof["variance"], period["collections"]["grand_total"]), (0, 0))
		period = audit_report._period(PROP_A, "Month to date", D1, D2, 1)
		proof = period["departmental_reconciliation"]
		self.assertEqual((proof["lhs"], proof["rhs"], proof["variance"]), (181, 181, 0))
		self.assertEqual([(r["side"], r["amount"]) for r in proof["bridge_rows"]],
		                 [("lhs", 0), ("lhs", 45), ("rhs", 40)])

	def test_allowances(self):
		from kamra.revenue_basis import allowance_bucket, balance_sheet_credit
		for group, expected in (("Rooms", "rooms"), ("F&B", "fnb"), ("Other", "other"), ("Adjustment", "unallocated")):
			self.assertEqual(allowance_bucket("Allowance", "9100", group), expected)
		doc = self.window()
		for kind, code in (("Advance", "9002"), ("Security Deposit", "9003"), ("Transfer", None), ("Misc", "8900")):
			self.assertIsNotNone(balance_sheet_credit(kind, code))
		for kind in ("Room", "Food & Beverage", "Laundry"):
			target = self.charge(doc, D1, D1, 50, kind)
			self.charge(doc, D1, None, -5, "Allowance", corrects_row=target)
		self.charge(doc, D1, "2026-11-30", -3, "Allowance")
		self.charge(doc, D1, None, -10, "Allowance")
		period = audit_report._period(PROP_A, "Day", D1, D1, 1)
		self.assertEqual(period["allowance_breakdown"], {"rooms": -5, "fnb": -5, "other": -5,
		                                                 "unallocated": -10, "prior_day_corrections": -3,
		                                                 "closed_bill_credit_notes": 0})
		self.assertIn("unallocated_9100", period["warnings"])

	def period(self, start, end=None):
		return audit_report._period(PROP_A, "Day", start, end or start, 1)

	def test_blank_stay_date_on_void_inherits_service_night(self):
		from kamra.revenue_basis import earned_day
		doc = self.window()
		room = self.charge(doc, D1, D3, 150)
		void = self.charge(doc, D2, None, -150, reversal_of=room)
		days = [self.period(day) for day in (D1, D2, D3)]
		self.assertEqual([p["room_revenue"] for p in days], [0, 0, 0])
		self.assertEqual([p["deferral"]["closing"] for p in days], [150, 0, 0])
		self.assertEqual([p["departmental_reconciliation"]["variance"] for p in days], [0, 0, 0])
		self.assertEqual(str(earned_day(frappe.get_doc("Folio Charge", void).as_dict())), D3)

	def test_opening_deposit_bookkeeping_reversal(self):
		doc = self.window()
		ledger.ensure_default_reason_codes()
		original = doc.append("payments", dict(posting_date=D1, mode="Cash", payment_kind="Advance",
		                                      reference=f"opening-deposit:{doc.reservation}", amount=33))
		original.db_insert()
		ledger.record_payment_ledger(doc, original.as_dict(), opening_deposit=True)
		frappe.db.set_value("Property", PROP_A, "business_date", D2)
		frappe.clear_document_cache("Property", PROP_A)
		# Older correction writers committed the action in this fingerprint on the debit.
		signature = hashlib.sha256(json.dumps([original.name, "reverse_payment", "REV-ERR",
		                           "duplicate cutover", None, None, frappe.session.user]).encode()).hexdigest()
		reversal = doc.append("payments", dict(correction_signature=signature, posting_date=D2, mode="Cash", payment_kind="Refund",
		                                      reference="REV-ERR: duplicate cutover", refund_of=original.name,
		                                      amount=-33))
		reversal.db_insert()
		ledger.record_payment_ledger(doc, reversal.as_dict(), ledger="Deposit")
		from kamra.savings import log_action
		log_action("reverse_payment", "Folio", doc.name, PROP_A,
		           rationale=f"{original.name}: 33.0 Cash ({reversal.reference})")
		for start, end, expected in ((D2, D2, -33), (D1, D1, 33), (D1, D2, 0)):
			p = self.period(start, end)
			self.assertEqual((p["prior_system_advances"], p["collections"]["grand_total"]), (expected, 0))
			self.assertEqual(p["collections"]["by_tender_currency"], [])
			self.assertEqual(p["departmental_reconciliation"]["variance"], 0)

	def test_room_typed_9100_only_posts_to_allowances(self):
		doc = self.window()
		self.charge(doc, D1, D1, -10, transaction_code="9100")
		p = self.period(D1)
		self.assertEqual((p["room_revenue"], p["rooms_sold"], p["billed_revenue"]), (0, 0, 0))
		self.assertEqual((p["allowances"], p["allowance_breakdown"]["unallocated"]), (-10, -10))
		proof = p["departmental_reconciliation"]
		self.assertEqual((proof["lhs"], proof["rhs"], proof["variance"]), (-10, -10, 0))

	def test_non_revenue_opening_code_remains_in_proof(self):
		doc = self.window()
		self.charge(doc, D1, None, 45, "Opening Balance")
		frappe.db.set_value("Transaction Code", "8900", "txn_type", "Non-Revenue")
		p = self.period(D1)
		proof = p["departmental_reconciliation"]
		self.assertEqual((proof["opening_balances"], proof["lhs"], proof["rhs"], proof["variance"]), (45, 45, 45, 0))
		self.assertEqual((p["total_revenue"], p["pass_through"]), (0, 0))

	def test_allowance_void_retains_department(self):
		doc = self.window()
		target = self.charge(doc, D1, D1, 50)
		allowance = self.charge(doc, D1, None, -5, "Allowance", corrects_row=target)
		self.charge(doc, D1, None, 5, "Allowance", reversal_of=allowance)
		p = self.period(D1)
		self.assertEqual(p["allowance_breakdown"], dict.fromkeys(p["allowance_breakdown"], 0))
		self.assertNotIn("unallocated_9100", p["warnings"])
		self.assertEqual(p["departmental_reconciliation"]["variance"], 0)

	def test_provider_outage_flash_earns_meal_plan_on_service_day(self):
		from unittest.mock import patch

		from kamra import reports
		doc = self.window()
		self.charge(doc, D1, D2, 20, "Meal Plan")
		summary = {"outlets": [], "folio_source_refs": [], "provider_missing": True,
		           "outlet_warning": {"status": "Unverified"}}
		with patch.object(reports, "_dashboard_outlets", return_value=summary):
			for day, expected in ((D1, 0), (D2, 20)):
				flash = reports._day_stats(PROP_A, day, 1)
				p = self.period(day)
				self.assertEqual((flash["fnb_revenue"], p["meal_plan_minibar"]), (expected, expected))
				self.assertEqual(reports.range_stats(PROP_A, day, day, 1)["total_revenue"], expected)
				self.assertEqual(p["departmental_reconciliation"]["variance"], 0)

	def imported_cash_deposit(self):
		from kamra import cashier, golive
		from kamra.tests.audit_fixtures import ensure_user, stocked_room_type

		make_property(PROP_A, business_date=D1, currency="KWD", require_cashier_pin=0)
		res = make_reservation(PROP_A, stocked_room_type(PROP_A), D2, "2026-12-05")
		golive._post_deposit(PROP_A, {"reservation": res.name, "amount": 33.123, "mode": "Cash", "evidence": []}, D1)
		folio = guest_folio(res.name)
		original = frappe.db.get_value("Folio Payment", {"parent": folio, "payment_kind": "Advance"})
		cashier.open_session(PROP_A, 0)
		supervisor = ensure_user("ka1-manager@example.test", ["Finance"])
		frappe.get_doc(dict(doctype="Cashier PIN", user=supervisor, pin="8394")).insert()
		return folio, original, supervisor

	def test_reclassifying_opening_deposit_keeps_cutover_attribution(self):
		from kamra import api
		folio, original, supervisor = self.imported_cash_deposit()
		row = original
		for mode in ("Bank Transfer", "Cash"):
			result = api.correct_folio_payment(
				folio, row, action_type="reclassify_tender", reason_code="REV-ACCOUNT",
				reason_note="Correct imported tender", destination_mode=mode, idempotency_key="cutover-" + mode,
				supervisor_user=supervisor, supervisor_pin="8394",
			)
			row = result["repost"]
			p = self.period(D1)
			self.assertEqual((p["prior_system_advances"], p["collections"]["grand_total"]), (33.123, 0))
			self.assertEqual(p["collections"]["by_tender_currency"], [])
			self.assertEqual(p["departmental_reconciliation"]["variance"], 0)

		# A malformed historical link back to a later repost cannot count a receipt twice.
		frappe.db.set_value("Folio Payment", original, "repost_of", row)
		p = self.period(D1)
		self.assertEqual((p["prior_system_advances"], p["collections"]["grand_total"]), (33.123, 0))

	def test_editing_reason_category_preserves_historical_collections(self):
		from kamra import api
		folio, original, supervisor = self.imported_cash_deposit()
		reason = frappe.get_doc(dict(doctype="Reason Code", code="UT-TENDER", description="Incorrect tender",
		                             category="Payment Reversal")).insert()
		api.correct_folio_payment(
			folio, original, action_type="reclassify_tender", reason_code=reason.name,
			reason_note="Correct imported tender", destination_mode="Bank Transfer", idempotency_key="cutover-bank",
			supervisor_user=supervisor, supervisor_pin="8394",
		)

		def historical_amounts():
			p = self.period(D1)
			return (p["prior_system_advances"], p["collections"]["grand_total"],
			        p["departmental_reconciliation"]["variance"])

		self.assertEqual(historical_amounts(), (33.123, 0, 0))
		reason.category = "Refund"
		reason.save()
		self.assertEqual(frappe.db.count("Folio Payment", {"parent": folio}), 3)
		self.assertEqual(historical_amounts(), (33.123, 0, 0))

	def test_payout_and_standalone_reversal_keep_their_posted_actions(self):
		from kamra import api
		folio, original, supervisor = self.imported_cash_deposit()
		reason = frappe.get_doc(dict(doctype="Reason Code", code="UT-RETURN", description="Deposit return",
		                             category="Refund")).insert()
		params = dict(reason_code=reason.name, reason_note="Return deposit",
		              supervisor_user=supervisor, supervisor_pin="8394")
		api.correct_folio_payment(folio, original, action_type="partial_refund", refund_amount=10,
		                          idempotency_key="cutover-payout", **params)
		reason.category = "Payment Reversal"
		reason.save()
		api.correct_folio_payment(folio, original, action_type="reverse_payment",
		                          idempotency_key="cutover-undo", **params)
		for category in ("Payment Reversal", "Refund"):
			reason.category = category
			reason.save()
			p = self.period(D1)
			self.assertEqual((p["prior_system_advances"], p["collections"]["grand_total"],
			                  p["departmental_reconciliation"]["variance"]), (10, -10, 0))

	def test_editing_reversal_rationale_preserves_historical_collections(self):
		from kamra import api
		from kamra.authz import act_as
		from kamra.tests.audit_fixtures import ensure_user

		folio, original, supervisor = self.imported_cash_deposit()
		approval = dict(supervisor_user=supervisor, supervisor_pin="8394")
		api.correct_folio_payment(folio, original, action_type="partial_refund", refund_amount=10,
		                          reason_code="REF-OVER", reason_note="Return cash to guest",
		                          idempotency_key="cutover-paid", **approval)
		api.correct_folio_payment(folio, original, action_type="reverse_payment",
		                          reason_code="REV-ERR", reason_note="Correct imported balance",
		                          idempotency_key="cutover-reverse", **approval)

		def historical_amounts():
			p = self.period(D1)
			return (p["collections"]["grand_total"], p["prior_system_advances"],
			        p["departmental_reconciliation"]["variance"])

		self.assertEqual(historical_amounts(), (-10, 10, 0))
		log_name = frappe.db.get_value("Agent Action Log", {
			"reference_doctype": "Folio", "reference_name": folio, "action_type": "reverse_payment",
		})
		with act_as(ensure_user("ka1-hotel-admin@example.test", ["Hotel Admin"])):
			log = frappe.get_doc("Agent Action Log", log_name)
			log.rationale = "Opening paperwork checked by Finance."
			log.save()

		self.assertEqual(frappe.db.count("Folio Payment", {"parent": folio}), 3)
		self.assertEqual(historical_amounts(), (-10, 10, 0))

	def test_truncated_reference_preserves_posted_reversal_and_retry(self):
		from kamra import api

		folio, original, supervisor = self.imported_cash_deposit()
		note = "Checked the imported deposit. " * 10
		params = dict(action_type="reverse_payment", reason_code="REV-ERR", reason_note=note,
		              idempotency_key="long-reversal", supervisor_user=supervisor, supervisor_pin="8394")
		debit = api.correct_folio_payment(folio, original, **params)["reversal"]
		self.assertEqual(api.correct_folio_payment(folio, original, **params)["reversal"], debit)
		self.assertEqual(len(frappe.db.get_value("Folio Payment", debit, "reference")), 140)
		entry = {"folio": folio, "source_doctype": "Folio Payment"}
		credit = frappe.db.get_value("Folio Ledger Entry", {**entry, "source_name": original})
		self.assertEqual(frappe.db.get_value("Folio Ledger Entry", {**entry, "source_name": debit}, "reversal_of"), credit)
		period = self.period(D1)
		self.assertEqual((period["prior_system_advances"], period["collections"]["grand_total"],
		                  period["departmental_reconciliation"]["variance"]), (0, 0, 0))
		self.assertEqual(period["opening_receipts_to_reconcile"], [])

	def test_legacy_truncated_debit_is_flagged_for_reconciliation(self):
		from kamra import api

		folio, original, supervisor = self.imported_cash_deposit()
		note = "Opening paperwork reviewed by Finance. " * 8
		params = dict(action_type="reverse_payment", reason_code="REV-ERR", reason_note=note,
		              idempotency_key="old-reversal", supervisor_user=supervisor, supervisor_pin="8394")
		debit = api.correct_folio_payment(folio, original, **params)["reversal"]
		# Restore the pre-marker persisted representation, including its original request fingerprint.
		legacy = hashlib.sha256(json.dumps([original, "reverse_payment", "REV-ERR", note,
		                                    None, None, frappe.session.user]).encode()).hexdigest()
		frappe.db.set_value("Folio Payment", debit, "correction_signature", legacy)
		frappe.db.set_value("Folio Ledger Entry", {"folio": folio, "source_name": debit}, "reversal_of", None)
		self.assertEqual(api.correct_folio_payment(folio, original, **params)["reversal"], debit)
		for edit in (False, True):
			if edit:
				log = frappe.get_doc("Agent Action Log", {"reference_name": folio, "action_type": "reverse_payment"})
				log.rationale = "Reviewed."
				log.save()
			period = self.period(D1)
			self.assertIn("opening_receipt_reconciliation_required", period["warnings"])
			self.assertEqual(period["opening_receipts_to_reconcile"], [debit])
			self.assertEqual((period["prior_system_advances"], period["collections"]["grand_total"],
			                  period["departmental_reconciliation"]["variance"]), (33.123, -33.123, 0))

	def test_mixed_currency_cutover_exclusion_preserves_minor_units(self):
		doc = self.window(currency="KWD")
		for kind, reference, currency, fx, home in (
			("Advance", f"opening-deposit:{doc.reservation}", "USD", 100, 33.001),
			("Payment", "USD receipt", "USD", 3.24, 1.001),
			("Payment", "EUR receipt", "EUR", 9.10, 3.007),
		):
			row = doc.append("payments", dict(posting_date=D1, mode="Cash", payment_kind=kind,
			                                  reference=reference, currency=currency, fx_amount=fx, amount=home))
			row.db_insert()
			ledger.record_payment_ledger(doc, row.as_dict(), opening_deposit=kind == "Advance")
		p = self.period(D1)
		self.assertEqual((p["prior_system_advances"], p["collections"]["grand_total"]), (33.001, 4.008))
		self.assertEqual(p["departmental_reconciliation"]["variance"], 0)
		self.assertEqual({r["currency"]: (float(r["fx_amount"]), float(r["home_amount"]))
		                  for r in p["collections"]["by_tender_currency"]},
		                 {"USD": (3.24, 1.001), "EUR": (9.10, 3.007)})
