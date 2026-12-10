"""Accounting dates for late postings and legacy advance billing."""

from decimal import Decimal

import frappe

from kamra import audit_report, folio, ledger
from kamra.revenue_basis import room_revenue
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

FIRST = "2026-12-01"
SECOND = "2026-12-02"
THIRD = "2026-12-03"


class TestDateNormalisation(AuditTestCase):
	def window(self, prop=PROP_A, currency="UGX"):
		make_property(prop, business_date=FIRST, currency=currency)
		rt = make_room_type(prop)
		res = make_reservation(
			prop, rt, FIRST, "2026-12-24", status="Checked In", room=make_room(prop, rt, "101")
		)
		return frappe.get_doc("Folio", guest_folio(res.name))

	def charge(self, doc, posted=THIRD, billed=FIRST, kind="Room", amount=100, **fields):
		row = doc.append(
			"charges",
			dict(
				posting_date=posted,
				amount=amount,
				total=fields.pop("total", amount),
				transaction_code=ledger.code_for_charge_type(kind),
				charge_type=kind,
				**fields,
			),
		)
		row.db_insert()
		if billed:
			ledger.record_charge_ledger(doc, row, business_date=billed)
		return row.name

	def snapshot(self, doc, doctype):
		key = "parent" if doctype == "Folio Charge" else "folio"
		return frappe.get_all(doctype, filters={key: doc.name}, fields=["*"], order_by="name")

	def test_late_post_keeps_closed_billing_and_uses_actual_service_night(self):
		doc = self.window()
		frappe.db.set_value("Property", PROP_A, "business_date", SECOND)
		before = room_revenue(PROP_A, FIRST, FIRST)["billed"]
		self.assertTrue(folio.post_room_night(frappe.get_doc("Reservation", doc.reservation), FIRST))
		row = frappe.db.get_value(
			"Folio Charge",
			{"parent": doc.name, "charge_type": "Room"},
			["name", "posting_date", "stay_date"],
			as_dict=True,
		)
		booked = frappe.db.get_value(
			"Folio Ledger Entry", {"folio": doc.name, "source_name": row.name}, "business_date"
		)
		self.assertEqual((str(row.stay_date), str(row.posting_date), str(booked)), (FIRST, SECOND, SECOND))
		self.assertEqual(room_revenue(PROP_A, FIRST, FIRST)["billed"], before)

	def test_rehearsal_selection_and_idempotency(self):
		doc = self.window()
		candidate = self.charge(doc)
		self.charge(doc, stay_date=THIRD)
		self.charge(doc, billed=THIRD)
		self.charge(doc, posted=SECOND, billed=THIRD)
		self.charge(doc, kind="Opening Balance")
		original = self.charge(doc)
		self.charge(doc, reversal_of=original, amount=-100)
		missing = self.charge(doc, billed=None)
		ambiguous = self.charge(doc)
		entry = frappe.get_doc("Folio Ledger Entry", {"source_name": ambiguous})
		duplicate = frappe.copy_doc(entry)
		duplicate.business_date = THIRD
		duplicate.db_insert()
		charges = self.snapshot(doc, "Folio Charge")
		entries = self.snapshot(doc, "Folio Ledger Entry")
		scope = {"hotel_property": PROP_A, "folio": doc.name}
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		preview = execute(dry_run=True, **scope)
		self.assertEqual(preview["updated"], 0)
		self.assertEqual(preview["candidate_count"], 1)
		self.assertEqual(
			preview["candidates"],
			[{"charge": candidate, "folio": doc.name, "old_posting_date": THIRD, "new_posting_date": FIRST}],
		)
		self.assertEqual({r["charge"] for r in preview["skipped"]}, {ambiguous, missing})
		self.assertEqual(self.snapshot(doc, "Folio Charge"), charges)
		result = execute(**scope)
		self.assertEqual(result["updated"], 1)
		self.assertEqual(result["candidates"], preview["candidates"])
		for row in self.snapshot(doc, "Folio Charge"):
			old = next(r for r in charges if r.name == row.name)
			if row.name == candidate:
				self.assertEqual((str(row.stay_date), str(row.posting_date)), (THIRD, FIRST))
			else:
				self.assertEqual(row, old)
		after = self.snapshot(doc, "Folio Charge")
		self.assertEqual(execute(**scope)["updated"], 0)
		self.assertEqual(self.snapshot(doc, "Folio Charge"), after)
		self.assertEqual(self.snapshot(doc, "Folio Ledger Entry"), entries)

	def test_23_nights_proof_and_property_isolation(self):
		docs = [self.window(), self.window(PROP_B, "USD")]
		for doc, rate in zip(docs, (100, 1.25), strict=True):
			for i in range(1, 24):
				self.charge(doc, posted=f"2026-12-{i:02}", amount=rate)
			frappe.db.set_value("Folio", doc.name, "balance", 23 * rate)
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		other = self.snapshot(docs[1], "Folio Charge")
		for doc, rate in zip(docs, (100, 1.25), strict=True):
			before = room_revenue(doc.property, FIRST, "2026-12-23")["billed"]
			balance = doc.reload().balance
			entries = self.snapshot(doc, "Folio Ledger Entry")
			self.assertEqual(execute(hotel_property=doc.property)["updated"], 22)
			period = room_revenue(doc.property, FIRST, "2026-12-10")
			self.assertEqual(
				(period["earned"], period["billed"], period["deferral"]["closing"]),
				(10 * rate, 23 * rate, 13 * rate),
			)
			self.assertEqual(period["billed"], before)
			self.assertEqual(doc.reload().balance, balance)
			self.assertEqual(self.snapshot(doc, "Folio Ledger Entry"), entries)
			proof = audit_report._period(doc.property, "Month to date", FIRST, "2026-12-10", 1)
			self.assertEqual(proof["departmental_reconciliation"]["variance"], 0)
			if doc.property == PROP_A:
				self.assertEqual(self.snapshot(docs[1], "Folio Charge"), other)

	def test_legacy_room_and_levy_balance_both_days(self):
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		doc = self.window(currency="USD")
		room = self.charge(doc, amount=100)
		levy = self.charge(doc, kind="Room Levy", amount=10)
		preview = execute(folio=doc.name, dry_run=True)
		result = execute(folio=doc.name)
		variances = [
			audit_report._period(PROP_A, "Day", day, day, 1)["departmental_reconciliation"]["variance"]
			for day in (FIRST, THIRD)
		]
		self.assertEqual(variances, [0, 0])
		self.assertEqual({c["charge"] for c in preview["candidates"]}, {room, levy})
		self.assertEqual(result["updated"], 2)

	def test_correction_history_excluded_from_rehearsal_and_apply(self):
		from kamra import api
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		doc = self.window()
		original = self.charge(doc, kind="Extra Guests", description="Extra guest", qty=1, rate=100)
		correction = api.correct_folio_charge(doc.name, original, reason="Correct guest fee", amount=80)
		entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": original})
		self.assertTrue(
			frappe.db.exists(
				"Folio Ledger Entry", {"source_name": correction["reversal"], "reversal_of": entry}
			)
		)
		self.assertEqual(frappe.db.get_value("Folio Charge", correction["repost"], "corrects_row"), original)

		# Older histories can retain just the child link or just the ledger link.
		child_only = self.charge(doc)
		self.charge(doc, corrects_row=child_only)
		ledger_only = self.charge(doc)
		reversing = self.charge(doc, amount=-100, stay_date=THIRD)
		frappe.db.set_value(
			"Folio Ledger Entry",
			{"source_name": reversing},
			"reversal_of",
			frappe.db.get_value("Folio Ledger Entry", {"source_name": ledger_only}),
		)

		rows = self.snapshot(doc, "Folio Charge")
		preview = execute(dry_run=True, folio=doc.name)
		result = execute(folio=doc.name)
		self.assertEqual(preview["candidates"], [])
		self.assertEqual(result["updated"], 0)
		self.assertEqual(self.snapshot(doc, "Folio Charge"), rows)

	def test_stale_folio_cannot_overwrite_repaired_dates(self):
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		doc = self.window()
		name = self.charge(doc, description="Legacy night", qty=1, rate=100)
		doc.reload()
		original_stamp = frappe.db.get_value("Folio Charge", name, "modified")
		execute(dry_run=True, folio=doc.name)
		self.assertEqual(str(frappe.db.get_value("Folio", doc.name, "modified")), str(doc.modified))
		self.assertEqual(execute(folio=doc.name)["updated"], 1)
		with self.assertRaises(frappe.TimestampMismatchError):
			doc.save()
		row = frappe.db.get_value(
			"Folio Charge", name, ["posting_date", "stay_date", "modified"], as_dict=True
		)
		self.assertEqual((str(row.posting_date), str(row.stay_date)), (FIRST, THIRD))
		self.assertGreater(row.modified, original_stamp)
		stamp = doc.reload().modified
		self.assertEqual(execute(folio=doc.name)["updated"], 0)
		self.assertEqual(stamp, doc.reload().modified)

	def moved_night(self):
		doc = self.window(currency="USD")
		row = self.charge(doc, qty=1, rate=100, description="Legacy night", reservation=doc.reservation)
		extra = folio.open_window(reservation=doc.reservation, window_no=2)
		frappe.db.set_value("Property", doc.property, "business_date", SECOND)
		return doc, row, extra

	def assert_unresolved(self, doc, rows, reason):
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		def proofs():
			return [
				audit_report._period(doc.property, "Day", day, day, 1)["departmental_reconciliation"][
					"variance"
				]
				for day in (FIRST, SECOND, THIRD)
			]

		before = proofs()
		dates = [
			frappe.db.get_value("Folio Charge", r, ["posting_date", "stay_date", "modified"]) for r in rows
		]
		preview = execute(hotel_property=doc.property, dry_run=True)
		applied = execute(hotel_property=doc.property)
		for summary in (preview, applied):
			self.assertEqual(summary["candidates"], [])
			self.assertEqual(summary["updated"], 0)
			self.assertTrue(
				{(r, reason) for r in rows} <= {(r["charge"], r["reason"]) for r in summary["skipped"]}
			)
		self.assertEqual(proofs(), before)
		self.assertEqual(
			[frappe.db.get_value("Folio Charge", r, ["posting_date", "stay_date", "modified"]) for r in rows],
			dates,
		)

	def test_transferred_legacy_night_requires_reconciliation(self):
		from kamra import api

		doc, original, extra = self.moved_night()
		api.transfer_folio_charge(doc.name, original, extra)
		target = frappe.db.get_value("Folio Charge", {"parent": extra, "charge_type": "Room"})
		self.assertTrue(frappe.db.exists("Folio Ledger Entry", {"transfer_target_charge": target}))
		self.assert_unresolved(doc, [target], "transfer")
		# On legacy transfers the source ledger reversal can be the sole surviving link.
		frappe.db.set_value("Folio Charge", target, {"transfer_origin": None, "transfer_group_key": None})
		self.assert_unresolved(doc, [target], "transfer")

	def test_split_legacy_night_requires_reconciliation(self):
		from kamra import api

		doc, original, extra = self.moved_night()
		split = api.split_folio_charge(doc.name, original, extra, amount=40)
		self.assertEqual((split["kept"], split["moved"]), (60, 40))
		parts = frappe.get_all("Folio Charge", filters={"split_of": original}, pluck="name")
		self.assertEqual(len(parts), 3)  # includes the split reversal
		self.assert_unresolved(doc, parts, "split")

	def test_contradictory_ledger_classification_requires_reconciliation(self):
		doc = self.window(currency="USD")
		levy = self.charge(doc, kind="Room Levy", amount=10)
		frappe.db.set_value("Folio Ledger Entry", {"source_name": levy}, "transaction_code", "9001")
		# The ledger cannot override an ineligible code on the charge either.
		other = self.charge(doc, kind="Room")
		frappe.db.set_value("Folio Charge", other, "transaction_code", "9001")
		self.assert_unresolved(doc, [levy, other], "transaction code conflict")

	def historical_move(self, kind, amount):
		# The old writer removed or reduced the source child in place. The only
		# trail was the source ledger reversal followed by the receiving debit.
		doc, source, extra = self.moved_night()
		description = "Legacy night"
		if kind == "SPLIT":
			frappe.db.set_value(
				"Folio Charge", source, {"rate": 100 - amount, "amount": 100 - amount, "total": 100 - amount}
			)
			description += " · split"
		else:
			frappe.db.delete("Folio Charge", {"name": source})
		reversal = ledger.reverse_ledger_for_charge(
			doc.property, doc.name, source, f"to {extra}", amount=amount, prefix=kind
		)
		self.assertTrue(reversal)
		target = frappe.get_doc("Folio", extra)
		child = self.charge(
			target,
			billed=SECOND,
			amount=amount,
			qty=1,
			rate=amount,
			description=description,
			reservation=doc.reservation,
		)
		return doc, target, child

	def assert_historical_move_unresolved(self, kind, amount):
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		doc, target, child = self.historical_move(kind, amount)
		move_day = audit_report._period(doc.property, "Day", SECOND, SECOND, 1)
		self.assertEqual(move_day["departmental_reconciliation"]["variance"], 0)
		self.assert_unresolved(doc, [child], "historical transfer or split")

		# A second indistinguishable destination debit is just as uncertain.
		# A different amount in the same folio is still eligible for repair.
		description = frappe.db.get_value("Folio Charge", child, "description")
		duplicate = self.charge(target, billed=SECOND, amount=amount, description=description)
		other = self.charge(target, billed=SECOND, amount=amount + 1, description=description)
		preview = execute(dry_run=True, folio=target.name)
		self.assertEqual([r["charge"] for r in preview["candidates"]], [other])
		self.assertEqual({r["charge"] for r in preview["skipped"]}, {child, duplicate})

	def test_historical_transfer_without_receipts_preserves_move_day_proof(self):
		self.assert_historical_move_unresolved("TRANSFER", 100)

	def test_historical_partial_split_without_lineage_preserves_move_day_proof(self):
		self.assert_historical_move_unresolved("SPLIT", 40)

	def taxed_charge(self, window, amount, billed):
		tax = Decimal("0.05")
		return self.charge(
			window,
			billed=billed,
			qty=1,
			rate=amount,
			amount=amount,
			gst_rate=5,
			gst_amount=amount * tax,
			total=amount * (1 + tax),
			description="Taxed night",
		)

	def daily_variances(self, doc):
		return [
			audit_report._period(doc.property, "Day", day, day, 1)["departmental_reconciliation"]["variance"]
			for day in (FIRST, SECOND, THIRD)
		]

	def assert_taxed_historical_move(self, kind, base, expected_reversal):
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		doc = self.window(currency="USD")
		target = frappe.get_doc("Folio", folio.open_window(reservation=doc.reservation, window_no=2))
		moved = Decimal(base)
		original = moved * 2 if kind == "SPLIT" else moved
		tax = Decimal("0.05")

		# The original folio and ledger agree on Dec 3. Only the move was entered on Dec 2.
		source = self.taxed_charge(doc, original, THIRD)
		source_entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": source})
		if kind == "TRANSFER":
			frappe.db.delete("Folio Charge", {"name": source})
		else:
			remainder = original - moved
			frappe.db.set_value(
				"Folio Charge",
				source,
				{
					"rate": remainder,
					"amount": remainder,
					"gst_amount": remainder * tax,
					"total": remainder * (1 + tax),
				},
			)
		gross = moved * (1 + tax)
		# Pre-lineage reverse_ledger_for_charge rounded its float net to two places.
		rounded = round(float(gross), 2)
		self.assertEqual(rounded, expected_reversal)
		ledger.write_ledger_entry(
			property=doc.property,
			folio=doc.name,
			ledger="Guest",
			credit=rounded,
			description=f"{kind}: to {target.name}",
			reversal_of=source_entry,
			transaction_code=ledger.code_for_charge_type("Room"),
			source_doctype="Folio Charge",
			source_name=source,
			business_date=SECOND,
		)
		child = self.taxed_charge(target, moved, SECOND)
		debit = frappe.db.get_value("Folio Ledger Entry", {"source_name": child}, "debit")
		self.assertEqual(Decimal(str(debit)), gross)
		self.assertNotEqual(float(debit), rounded)

		self.assertEqual(self.daily_variances(doc), [0, 0, 0])
		preview = execute(folio=target.name, dry_run=True)
		self.assertEqual(self.daily_variances(doc), [0, 0, 0])
		applied = execute(folio=target.name)
		self.assertEqual(self.daily_variances(doc), [0, 0, 0])
		for result in (preview, applied):
			self.assertEqual((result["candidate_count"], result["updated"]), (0, 0))
			self.assertEqual(result["skipped"], [{"charge": child, "reason": "historical transfer or split"}])
		# The adjacent cent belongs to a different charge even on the same window and move day.
		other = self.taxed_charge(target, moved + Decimal("0.01"), SECOND)
		self.assertEqual(
			[r["charge"] for r in execute(folio=target.name, dry_run=True)["candidates"]], [other]
		)

	def test_taxed_historical_transfer_rounds_destination_debit(self):
		self.assert_taxed_historical_move("TRANSFER", "95.24", 100.00)

	def test_taxed_historical_split_rounds_destination_debit(self):
		self.assert_taxed_historical_move("SPLIT", "95.24", 100.00)

	def test_taxed_historical_transfer_rounds_source_bound_up(self):
		self.assert_taxed_historical_move("TRANSFER", "95.16", 99.92)

	def test_historical_transfer_of_partially_split_taxed_charge(self):
		from kamra.patches.v48.normalise_blank_stay_date_charges import execute

		doc = self.window(currency="USD")
		split = frappe.get_doc("Folio", folio.open_window(reservation=doc.reservation, window_no=2))
		target = frappe.get_doc("Folio", folio.open_window(reservation=doc.reservation, window_no=3))
		source = self.taxed_charge(doc, Decimal("105.32"), THIRD)
		source_entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": source})

		def reverse(kind, destination, amount):
			ledger.write_ledger_entry(
				property=doc.property,
				folio=doc.name,
				ledger="Guest",
				credit=amount,
				description=f"{kind}: to {destination.name}",
				reversal_of=source_entry,
				transaction_code=ledger.code_for_charge_type("Room"),
				source_doctype="Folio Charge",
				source_name=source,
				business_date=SECOND,
			)

		# The first split debited 10.584 on its window but reversed only 10.58.
		reverse("SPLIT", split, 10.58)
		part = self.taxed_charge(split, Decimal("10.08"), SECOND)
		# The transfer cleared the remaining ledger balance: 110.586 - 10.58.
		balance = ledger._charge_ledger_net(doc.name, source)
		self.assertAlmostEqual(balance, 100.006, places=6)
		self.assertEqual(round(balance, 2), 100.01)
		reverse("TRANSFER", target, round(balance, 2))
		frappe.db.delete("Folio Charge", {"name": source})
		child = self.taxed_charge(target, Decimal("95.24"), SECOND)
		self.assertEqual(
			float(frappe.db.get_value("Folio Ledger Entry", {"source_name": child}, "debit")), 100.002
		)
		self.assertEqual(self.daily_variances(doc), [0, 0, 0])
		preview = execute(hotel_property=doc.property, dry_run=True)
		self.assertEqual(self.daily_variances(doc), [0, 0, 0])
		applied = execute(hotel_property=doc.property)
		self.assertEqual(self.daily_variances(doc), [0, 0, 0])
		for result in (preview, applied):
			self.assertEqual((result["candidate_count"], result["updated"]), (0, 0))
			self.assertEqual({r["charge"] for r in result["skipped"]}, {part, child})
		# This debit rounds to the named reversal too, but cannot be the remainder.
		other = self.taxed_charge(target, Decimal("95.25"), SECOND)
		self.assertEqual(
			[r["charge"] for r in execute(folio=target.name, dry_run=True)["candidates"]], [other]
		)
