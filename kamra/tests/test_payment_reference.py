"""One charge is recorded once.

The same card slip was typed in twice on one folio, 50 seconds apart. Each press
had its own retry key, so both were kept and a manager had to refund one. The
reference on the slip is what tells the desk it is the same money.
"""

import html
import threading
from unittest.mock import patch

import frappe

from kamra import api, cashier, crs, ledger
from kamra import folio as folio_mod
from kamra.payment_transfers import transfer_folio_payment
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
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
from kamra.tests.test_card_foreign_currency import CardForeignCurrencyCase

DUPLICATE, SHARED = "KMR-PAY-003", "KMR-PAY-004"
SPLIT = "One card slip for two rooms"


class TestReferenceRule(frappe.tests.UnitTestCase):
	"""The comparison itself: the ERP Payment Entry rule follows the same contract."""

	def setUp(self):
		super().setUp()
		from kamra import payment_reference
		self.rule = payment_reference

	def test_normalised_reference(self):
		for typed in ("AUTH 77", " auth  77 ", "Auth\t77", "aUTH 77\n"):
			self.assertEqual(self.rule.normalise_reference(typed), "auth 77")
		# only spaces and case: a dash or a leading zero makes another reference
		self.assertEqual(len({self.rule.normalise_reference(x) for x in ("AUTH-77", "AUTH 77", "AUTH77", "AUTH-077")}), 4)

	def test_what_is_not_a_reference(self):
		for typed in (None, "", "   ", "TO-CONFIRM", "to-confirm ", "No-Ref", "trip:ITN-1", "security-deposit:RES-1",
		              "opening-deposit:RES-1", "deposit:RES-1", "city-ledger:ACC-1", "city-ledger-back:ACC-1",
		              "Pre-authorization captured: HOLD-1"):
			self.assertEqual(self.rule.normalise_reference(typed), "", typed)
		self.assertEqual(self.rule.normalise_reference("retry-1", idempotency_key="retry-1"), "")

	def test_compare(self):
		old = self.rule.Receipt(folio="F1", mode="Card", reference="AUTH 77", currency="UGX", amount=74_000)
		for change, expected in (
			({}, "duplicate"),
			({"reference": " auth  77"}, "duplicate"),
			({"amount": 73_999}, "shared"),
			({"currency": "USD"}, "shared"),
			({"folio": "F2"}, "shared"),
			({"folio": "F2", "amount": 5}, "shared"),
			({"mode": "Bank Transfer"}, None),
			({"reference": "AUTH 78"}, None),
			({"reference": ""}, None),
		):
			self.assertEqual(self.rule.compare(old._replace(**change), old), expected, change)


class PaymentReferenceCase(CardForeignCurrencyCase):
	def pay(self, folio, amount=74_000, reference="AUTH 77", mode="Card", **kwargs):
		return api.add_folio_payment(folio, mode, amount, reference=reference, **kwargs)

	def refused(self, code, call, *args, **kwargs):
		"""The call is refused with `code` and leaves no money behind."""
		def counted():
			return [frappe.db.count(dt) for dt in ("Folio Payment", "Cashier Transaction", "Folio Ledger Entry")]

		before = counted()
		frappe.db.savepoint("ut_refused")
		with self.assertRaises(frappe.ValidationError) as raised:
			call(*args, **kwargs)
		frappe.db.rollback(save_point="ut_refused")
		self.assertIn(code, str(raised.exception))
		self.assertEqual(counted(), before)
		return str(raised.exception)

	def rows(self, folio):
		return frappe.get_doc("Folio", folio).payments

	def refund(self, folio, row, **kwargs):
		return api.refund_folio_payment(folio, reason="Typed twice", payment_row=row, **kwargs)

	def correct_method(self, folio, row, mode):
		boss = ensure_user("ut.payment.ref.sup@test.local", ["Finance"])
		if not frappe.db.exists("Cashier PIN", boss):
			frappe.get_doc({"doctype": "Cashier PIN", "user": boss, "pin": "8394"}).insert(ignore_permissions=True)
		return api.correct_folio_payment(
			folio, row, action_type="reclassify_tender", destination_mode=mode, reason_note="Typed wrong",
			reason_code=ledger.list_reason_codes("Payment Reversal")[0].code, idempotency_key="ref-1",
			supervisor_user=boss, supervisor_pin="8394")

	def charge(self, folio, amount=74_000):
		api.add_folio_charge(folio, "Misc", "Extras", amount, gst_rate=0)


class TestOneFolio(PaymentReferenceCase):
	def test_second_press_with_the_same_slip_is_refused(self):
		folio = self.folio()
		self.pay(folio, idempotency_key="press-1")
		first = self.last(folio)
		message = self.refused(DUPLICATE, self.pay, folio, idempotency_key="press-2")
		self.assertIn("AUTH 77", message)
		self.assertIn(folio, message)
		self.assertIn("74,000", message)
		self.assertIn(frappe.utils.format_datetime(first.creation), message)
		self.assertEqual(len(self.rows(folio)), 1)

	def test_a_network_retry_still_returns_the_first_payment(self):
		folio = self.folio()
		self.pay(folio, idempotency_key="press-1")
		self.assertEqual(self.pay(folio, idempotency_key="press-1")["idempotent_replay"], 1)
		self.assertEqual(len(self.rows(folio)), 1)

	def test_spaces_and_case_do_not_make_a_new_reference(self):
		folio = self.folio()
		self.pay(folio)
		self.refused(DUPLICATE, self.pay, folio, reference="  auth   77 ")
		self.pay(folio, reference="AUTH-77")
		self.assertEqual(self.last(folio).reference, "AUTH-77")

	def test_a_reason_does_not_allow_the_same_money_twice_on_one_bill(self):
		folio = self.folio()
		self.pay(folio)
		self.refused(DUPLICATE, self.pay, folio, shared_reference_reason=SPLIT)

	def test_another_method_or_no_reference_is_not_a_duplicate(self):
		folio = self.folio()
		self.pay(folio)
		self.pay(folio, mode="Bank Transfer")
		for _again in range(2):
			self.pay(folio, mode="Cash", reference="drawer")
			self.pay(folio, reference="TO-CONFIRM")
		self.assertEqual(len(self.rows(folio)), 6)

	def test_another_amount_needs_a_confirmed_split(self):
		folio = self.folio()
		self.pay(folio)
		message = self.refused(SHARED, self.pay, folio, 26_000)
		self.assertIn("AUTH 77", message)
		self.refused(SHARED, self.pay, folio, 26_000, shared_reference_reason="  ")
		self.pay(folio, 26_000, shared_reference_reason=f" {SPLIT} ")
		self.assertEqual([p.shared_reference_reason or None for p in self.rows(folio)], [None, SPLIT])

	def test_the_money_that_was_typed_is_compared(self):
		folio = self.folio()
		self.pay(folio, 20, currency="USD")
		self.refused(DUPLICATE, self.pay, folio, 20, currency="USD")
		self.refused(SHARED, self.pay, folio, 74_000)

	def test_the_three_kinds_of_receipt_share_one_rule(self):
		folio = self.folio()
		self.pay(folio, kind="Advance")
		self.refused(DUPLICATE, self.pay, folio)
		self.refused(DUPLICATE, self.pay, folio, kind="Security Deposit")


class TestFreedReference(PaymentReferenceCase):
	def test_a_refunded_payment_frees_its_reference(self):
		folio = self.folio()
		self.pay(folio)
		first = self.last(folio).name
		self.refund(folio, first, amount=70_000)
		self.refused(DUPLICATE, self.pay, folio)
		self.refund(folio, first)
		self.pay(folio)
		self.assertEqual(self.last(folio).amount, 74_000)

	def test_a_refund_without_a_receipt_frees_the_latest_payment_of_that_method(self):
		folio = self.folio()
		self.pay(folio, reference="AUTH 76")
		self.pay(folio)
		api.refund_folio_payment(folio, amount=74_000, mode="Card", reason="Typed twice")
		self.refused(DUPLICATE, self.pay, folio, reference="AUTH 76")
		self.pay(folio)

	def test_a_refund_without_a_receipt_does_not_touch_later_payments(self):
		folio = self.folio()
		self.pay(folio, reference="AUTH 76")
		api.refund_folio_payment(folio, amount=74_000, mode="Card", reason="Typed twice")
		self.pay(folio)
		self.refused(DUPLICATE, self.pay, folio)
		self.pay(folio, reference="AUTH 76")

	def test_a_returned_security_deposit_frees_its_own_reference_only(self):
		stay = self.stay()
		folio = guest_folio(stay.name)
		api.collect_security_deposit(stay.name, 74_000, "Card", reference="AUTH 70")
		self.pay(folio)
		api.refund_security_deposit(stay.name, amount=74_000, mode="Card")
		self.refused(DUPLICATE, self.pay, folio)
		self.pay(folio, reference="AUTH 70")

	def test_a_corrected_method_moves_the_reference_with_the_money(self):
		folio = self.folio()
		self.pay(folio)
		self.correct_method(folio, self.last(folio).name, "Bank Transfer")
		self.refused(DUPLICATE, self.pay, folio, mode="Bank Transfer")
		self.pay(folio)
		self.assertEqual(self.last(folio).mode, "Card")

	def test_moved_money_keeps_its_reference_on_the_bill_it_moved_to(self):
		stay = self.stay()
		folio = guest_folio(stay.name)
		other = folio_mod.open_window(reservation=stay.name)
		self.pay(folio)
		moved = transfer_folio_payment(folio, self.last(folio).name, other, reason="Wrong window")
		self.refused(DUPLICATE, self.pay, other)
		self.refused(SHARED, self.pay, folio)
		self.refund(other, moved["target_row"])
		self.pay(folio)


	def test_a_cancelled_refund_puts_the_payment_back(self):
		folio = self.folio()
		self.pay(folio)
		doc = frappe.get_doc("Folio", folio)
		row = dict(posting_date=TODAY, mode="Card", currency="UGX")
		doc.append("payments", {**row, "payment_kind": "Refund", "amount": -74_000, "refund_of": doc.payments[0].name,
		                        "payment_entry": "ACC-PAY-0009"})
		again = {**row, "payment_kind": "Payment", "amount": 74_000, "reference": "AUTH 77"}
		doc.append("payments", again)
		doc.run_method("before_validate")
		doc.payments.pop()
		doc.append("payments", {**row, "payment_kind": "Payment", "amount": 74_000, "reversal_of": "ACC-PAY-0009"})
		doc.append("payments", again)
		with self.assertRaisesRegex(frappe.ValidationError, DUPLICATE):
			doc.run_method("before_validate")


class TestOtherBills(PaymentReferenceCase):
	def test_another_bill_needs_a_confirmed_split(self):
		first, second = self.folio(), self.folio()
		self.pay(first)
		self.assertIn(first, self.refused(SHARED, self.pay, second))
		self.pay(second, shared_reference_reason=SPLIT)
		self.assertEqual(self.last(second).shared_reference_reason, SPLIT)

	def test_a_reference_with_html_characters_is_refused_by_its_name(self):
		for reference in ("A&B 77", "A<B 78", "A&B <C> 79", "A > B 80"):
			with self.subTest(reference=reference):
				first, second = self.folio(), self.folio()
				self.pay(first, reference=reference)
				frappe.clear_messages()
				self.refused(SHARED, self.pay, second, reference=reference)
				shown = html.unescape(frappe.message_log[-1]["message"])
				self.assertTrue(shown.startswith(f"{SHARED}: {reference} is already used: "), shown)
				self.pay(second, reference=reference, shared_reference_reason=SPLIT)
				self.assertEqual(self.last(second).shared_reference_reason, SPLIT)

	def test_another_hotel_or_an_old_slip_does_not_count(self):
		first, second = self.folio(), self.folio()
		self.pay(first)
		frappe.db.set_value("Folio Payment", self.last(first).name, "posting_date", d(-370))
		self.pay(second)
		make_property(PROP_B, country="Uganda", currency="UGX", business_date=TODAY, require_cashier_pin=0)
		rate = make_room_type(PROP_B, "UTC", base_price=100_000)
		stay = make_reservation(PROP_B, rate, d(0), d(2), status="Checked In", room=make_room(PROP_B, rate, "UTC1"))
		cashier.open_session(PROP_B, 0)
		self.pay(guest_folio(stay.name))

	def test_an_assistant_cannot_confirm_a_split(self):
		first, second = self.folio(), self.folio()
		self.pay(first)
		with patch("kamra.credit._is_agent", return_value=True):
			self.refused(SHARED, self.pay, second, shared_reference_reason=SPLIT)

	def test_one_request_may_split_one_charge_over_several_bills(self):
		first, second = self.folio(), self.folio()

		def pieces(key):
			return [dict(folio=f, mode="Card", amount=50_000, reference="AUTH 77", idempotency_key=f"{key}-{f}")
			        for f in (first, second)]

		api.add_folio_payments(pieces("a"))
		self.assertTrue(all(self.last(f).shared_reference_reason for f in (first, second)))
		self.refused(DUPLICATE, api.add_folio_payments, pieces("b"))

	def test_a_split_does_not_vouch_for_an_earlier_payment(self):
		first, second, third = self.folio(), self.folio(), self.folio()
		self.pay(first)
		pieces = [dict(folio=f, mode="Card", amount=50_000, reference="AUTH 77") for f in (second, third)]
		self.refused(SHARED, api.add_folio_payments, pieces)
		api.add_folio_payments([{**piece, "shared_reference_reason": SPLIT} for piece in pieces])
		self.assertEqual([self.last(f).shared_reference_reason for f in (second, third)], [SPLIT, SPLIT])

	def test_an_assistant_cannot_split_a_charge_by_itself(self):
		first, second = self.folio(), self.folio()
		pieces = [dict(folio=f, mode="Card", amount=50_000, reference="AUTH 77") for f in (first, second)]
		with patch("kamra.credit._is_agent", return_value=True):
			self.refused(SHARED, api.add_folio_payments, pieces)

	def test_one_request_cannot_repeat_a_line_on_one_bill(self):
		folio = self.folio()
		line = dict(folio=folio, mode="Card", amount=50_000, reference="AUTH 77")
		self.refused(DUPLICATE, api.add_folio_payments, [line, line])
		api.add_folio_payments([line])
		self.assertFalse(self.last(folio).shared_reference_reason)


class TestServerOwnedFields(PaymentReferenceCase):
	"""A direct save of the folio cannot write the confirmation or go around the rule."""

	def save(self, folio, row=0, **values):
		doc = frappe.get_doc("Folio", folio)
		doc.payments[row].update(values)
		doc.save()

	def add(self, folio, **values):
		doc = frappe.get_doc("Folio", folio)
		doc.append("payments", {"posting_date": TODAY, "payment_kind": "Payment", "mode": "Card", "amount": 74_000,
		                        "reference": "AUTH 77", "currency": "UGX", **values})
		doc.save()

	def test_a_saved_confirmation_stays_as_it_was_given(self):
		first, second = self.folio(), self.folio()
		self.pay(first)
		self.pay(second, shared_reference_reason=SPLIT)
		self.save(first, shared_reference_reason="Made up", reference_key="")
		self.save(second, shared_reference_reason="", reference_key="other")
		self.assertEqual([(row.reference_key, row.shared_reference_reason or None) for f in (first, second)
		                  for row in self.rows(f)], [("auth 77", None), ("auth 77", SPLIT)])

	def test_a_changed_reference_needs_its_own_confirmation(self):
		first, second = self.folio(), self.folio()
		self.pay(first)
		self.pay(first, reference="AUTH 78")
		self.pay(second, shared_reference_reason=SPLIT)
		self.refused(SHARED, self.save, second, reference="AUTH 78")
		self.save(second, reference="AUTH 78", shared_reference_reason="One slip for both")
		self.assertEqual(self.last(second).shared_reference_reason, "One slip for both")

	def test_a_line_cannot_claim_money_that_never_moved(self):
		folio, other = self.folio(), self.folio()
		self.pay(folio)
		self.pay(folio, 5_000, mode="Cash", reference="")
		slip, cash = (row.name for row in self.rows(folio))
		for source in (slip, cash):
			self.refused(DUPLICATE, self.add, folio, repost_of=source)
			self.refused(SHARED, self.add, other, transferred_from=folio, transfer_group_key=f"PT:{source}:made-up")


class TestEarlierPayments(PaymentReferenceCase):
	def test_payments_taken_before_this_rule_are_compared(self):
		from kamra.patches.v48 import backfill_payment_reference_key
		first, second = self.folio(), self.folio()
		self.pay(first)
		self.pay(first, 5_000, mode="Cash", reference="AUTH 78")
		frappe.db.sql("UPDATE `tabFolio Payment` SET reference_key = NULL WHERE parent = %s", first)
		backfill_payment_reference_key.execute()
		self.assertEqual([row.reference_key or None for row in self.rows(first)], ["auth 77", None])
		self.refused(SHARED, self.pay, second)
		self.pay(second, reference="AUTH 78")


class TestEveryWriter(PaymentReferenceCase):
	def setUp(self):
		super().setUp()
		self.pay(self.folio())

	def twice(self, call, last):
		"""Refused, then taken once the cashier confirms the split."""
		self.refused(SHARED, call)
		out = call(shared_reference_reason=SPLIT)
		self.assertEqual(last(out).shared_reference_reason, SPLIT)

	def test_booking_advance(self):
		res = self.stay(status="Confirmed")
		self.twice(lambda **kw: api.record_advance(res.name, 30_000, "Card", reference="AUTH 77", **kw),
		           lambda out: self.last(out["folio"]))

	def test_security_deposit(self):
		res = self.stay()
		self.twice(lambda **kw: api.collect_security_deposit(res.name, 30_000, "Card", reference="AUTH 77", **kw),
		           lambda out: self.last(guest_folio(res.name)))

	def test_walk_in(self):
		room = next(self.rooms)
		self.twice(lambda **kw: api.walk_in(
			PROP_A, self.rt, room, d(1), "UT Walk In", phone="+15550004112", payment_mode="Card", payment_amount=30_000,
			payment_reference="AUTH 77", defer_check_in=1, **kw),
			lambda out: self.last(guest_folio(out["reservation"])))

	def test_group_bill(self):
		gb = frappe.get_doc({
			"doctype": "Group Booking", "property": PROP_A, "group_name": "UT Ref Group",
			"check_in_date": d(0), "check_out_date": d(2), "master_pays": "Room only",
		}).insert(ignore_permissions=True)
		self.stay(group_booking=gb.name)
		bill = folio_mod.open_group_folio(gb.name)
		self.charge(bill, 100_000)
		self.twice(lambda **kw: api.settle_group_bill(gb.name, mode="Card", amount=30_000, reference="AUTH 77", **kw),
		           lambda out: self.last(bill))

	def test_a_row_copied_from_the_erp_payment(self):
		"""The bridge answers the desk's request itself and saves the row on the folio."""
		from kamra.payment_reference import split_reason
		folio = self.folio()

		def copy(shared_reference_reason=None):
			doc = frappe.get_doc("Folio", folio)
			doc.append("payments", dict(posting_date=TODAY, payment_kind="Payment", mode="Card", amount=30_000,
			                            reference="AUTH 77", currency="UGX", payment_entry="ACC-PAY-0002"))
			request = frappe._dict(cmd="kamra.api.add_folio_payment", folio=folio, reference="AUTH 77",
			                       shared_reference_reason=shared_reference_reason)
			with patch.object(frappe.local, "form_dict", request):
				self.assertEqual(split_reason(folio, "auth 77"), shared_reference_reason or "")
				doc.save()
		self.twice(copy, lambda out: self.last(folio))

	def test_a_payment_made_on_the_erp_desk_only_meets_the_one_bill_rule(self):
		"""That desk cannot answer the split question; the ERP rule covers it."""
		folio = self.folio()

		def copy(entry):
			doc = frappe.get_doc("Folio", folio)
			doc.append("payments", dict(posting_date=TODAY, payment_kind="Payment", mode="Card", amount=30_000,
			                            reference="AUTH 77", currency="UGX", payment_entry=entry))
			with patch.object(frappe.local, "form_dict", frappe._dict(cmd="run_doc_method")):
				doc.save()
		copy("ACC-PAY-0002")
		self.refused(DUPLICATE, copy, "ACC-PAY-0003")

	def test_the_saved_reason_can_be_read_back(self):
		from kamra.payment_reference import split_reason
		folio = self.folio()
		self.pay(folio, 30_000, shared_reference_reason=SPLIT)
		frappe.flags.pop("kamra_split_reasons", None)
		self.assertEqual(split_reason(folio, " Auth 77"), SPLIT)
		self.assertEqual(split_reason(folio, "AUTH 78"), "")


class TestTripAdvance(AuditTestCase):
	def test_one_advance_over_the_legs_is_one_charge(self):
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A)
		rt = make_room_type(PROP_A, "STD", base_price=1000)
		for number in ("101", "102"):
			make_room(PROP_A, rt, number)
		cashier.open_session(PROP_A, 0)
		legs = [{"property": PROP_A, "room_type": rt, "check_in_date": d(a), "check_out_date": d(b)}
		        for a, b in ((1, 3), (5, 7))]
		itn = crs.create_itinerary(legs=legs, guest_name="UT Traveller", phone="+15550004113")
		out = crs.record_trip_advance(itn["name"], itn["total"] - 100, mode="Card", reference="AUTH 77")
		rows = [frappe.get_doc("Folio", guest_folio(leg["reservation"])).payments[-1] for leg in out["legs"]]
		self.assertEqual((len(rows), sum(row.amount for row in rows)), (2, itn["total"] - 100))
		self.assertTrue(all(row.shared_reference_reason for row in rows))
		with self.assertRaisesRegex(frappe.ValidationError, SHARED):
			crs.record_trip_advance(itn["name"], 100, mode="Card", reference="AUTH 77")


class TestTwoTills(frappe.tests.IntegrationTestCase):
	"""Two real transactions with the same slip. Both open their read view first."""

	def race(self, *, same_folio):
		suffix = frappe.generate_hash(length=6)
		prop, site = f"UT Slip {suffix}", frappe.local.site
		make_property(prop, business_date=TODAY, currency="UGX", require_cashier_pin=0)
		rt = make_room_type(prop, f"R{suffix}", base_price=1000)
		folios = [guest_folio(make_reservation(
			prop, rt, d(-1), d(2), room=make_room(prop, rt, f"{n}{suffix[:3]}"), status="Checked In",
			guest=make_guest("Race", last_name=f"Guest{n}{suffix}")).name) for n in (1, 2)]
		if same_folio:
			folios = [folios[0]] * 2
		users = [ensure_user(f"ut.slip{n}.{suffix}@test.local", ["Front Desk", "Finance"]) for n in (1, 2)]
		for user in users:
			frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
			cashier.open_session(prop, 0)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- expose fixture to worker threads
		self.addCleanup(self.remove, prop)
		barrier, outcomes = threading.Barrier(2), []

		def record(folio, key):
			try:
				with patch("kamra.webhooks._enqueue"):
					api.add_folio_payment(folio, "Card", 600, reference="AUTH 77", idempotency_key=key)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit -- commit concurrent worker tx
				return "ok"
			except Exception as exc:
				frappe.db.rollback()
				return str(exc)

		def till(user, folio, key):
			frappe.init(site=site)
			frappe.connect()
			try:
				frappe.set_user(user)  # nosemgrep: frappe-setuser -- test fixture
				frappe.db.sql("SELECT COUNT(*) FROM `tabFolio Payment`")
				barrier.wait(timeout=15)
				outcome = record(folio, key)
				# a till whose folio moved meanwhile is told to press again
				outcomes.append(record(folio, key) if "another transaction" in outcome else outcome)
			finally:
				frappe.destroy()

		tills = [threading.Thread(target=till, args=(user, folio, f"{key}-{suffix}"))
		         for key, (user, folio) in enumerate(zip(users, folios, strict=True))]
		for thread in tills:
			thread.start()
		for thread in tills:
			thread.join(timeout=60)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- refresh snapshot before asserting
		kept = frappe.get_all("Folio Payment", filters={"parent": ["in", folios], "amount": [">", 0]}, pluck="name")
		return sorted(outcomes, key=lambda out: out != "ok"), kept

	def remove(self, prop):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test fixture
		for dt in ("Agent Action Log", "Cashier Transaction", "Folio Ledger Entry", "Folio", "Reservation",
		           "Cashier Session", "Room", "Room Type", "Property Setting"):
			for name in frappe.get_all(dt, filters={"property": prop}, pluck="name"):
				frappe.delete_doc(dt, name, force=True, ignore_permissions=True)
		frappe.delete_doc("Property", prop, force=True, ignore_permissions=True)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- commit concurrent test cleanup

	def test_two_bills(self):
		outcomes, kept = self.race(same_folio=False)
		self.assertEqual((outcomes[0], len(outcomes), len(kept)), ("ok", 2, 1), outcomes)
		self.assertIn(SHARED, outcomes[1])

	def test_double_click_on_one_bill(self):
		outcomes, kept = self.race(same_folio=True)
		self.assertEqual((outcomes[0], len(outcomes), len(kept)), ("ok", 2, 1), outcomes)
		self.assertIn(DUPLICATE, outcomes[1])
