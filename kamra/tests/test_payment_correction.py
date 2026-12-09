from unittest.mock import patch

import frappe

from kamra import api, cashier
from kamra.tests.test_payment_rate_window import BookRateFixture
from kamra.tests.audit_fixtures import (
	stocked_room_type,
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class CorrectionTests(BookRateFixture, AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A, business_date=TODAY, require_cashier_pin=0)
		rt = make_room_type(PROP_A)
		self.res = make_reservation(
			PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "101")
		)
		self.folio = guest_folio(self.res.name)
		self.session = cashier.open_session(PROP_A, 0)["name"]
		self.row = api.add_folio_payment(self.folio, "Cash", 100)["payments"][-1]["name"]

	def supervisor(self, user="k2-supervisor@example.test"):
		frappe.get_doc(
			dict(
				doctype="User",
				email=user,
				first_name="Test",
				send_welcome_email=0,
				roles=[dict(role="Finance")],
			)
		).insert()
		frappe.get_doc(dict(doctype="Cashier PIN", user=user, pin="8394")).insert()
		return user

	def options(self, row=None):
		return api.payment_correction_options(self.folio, row or self.row)

	def submit(self, action, code, key, **kw):
		return api.correct_folio_payment(
			self.folio,
			self.row,
			action_type=action,
			reason_code=code,
			reason_note="Correction at counter",
			idempotency_key=key,
			**kw,
		)

	def test_reversing_receipt_reverses_its_settlement_difference(self):
		from kamra import ledger, settings
		ledger.ensure_default_transaction_codes()
		frappe.db.set_value("Transaction Code", "9410", "gl_code", "PAY-DIFF")
		settings.write_kv(PROP_A, "settlement_difference_amount", 5)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)
		api.add_folio_charge(self.folio, "Misc", "Stay", 99)
		line = api.clear_settlement_difference(self.folio, "clear-first")["line"]
		result = self.submit("reverse_payment", "REV-ERR", "reverse-first",
			supervisor_user=self.supervisor(), supervisor_pin="8394")
		self.assertEqual(result["balance"], 99)
		self.assertTrue(frappe.db.exists("Folio Charge", {"parent": self.folio, "reversal_of": line}))

	def test_reversing_later_receipt_preserves_earlier_clearing(self):
		from kamra import ledger, settings
		ledger.ensure_default_transaction_codes()
		frappe.db.set_value("Transaction Code", "9410", "gl_code", "PAY-DIFF")
		settings.write_kv(PROP_A, "settlement_difference_amount", 5)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)
		api.add_folio_charge(self.folio, "Misc", "Stay", 99)
		line = api.clear_settlement_difference(self.folio, "early-clear")["line"]
		self.row = api.add_folio_payment(self.folio, "Cash", 2)["payments"][-1]["name"]
		result = self.submit("reverse_payment", "REV-ERR", "reverse-later",
			supervisor_user=self.supervisor(), supervisor_pin="8394")
		self.assertEqual(result["balance"], 0)
		self.assertFalse(frappe.db.exists("Folio Charge", {"parent": self.folio, "reversal_of": line}))

	def cleared_payment(self, charge=99):
		from kamra import ledger, settings
		ledger.ensure_default_transaction_codes()
		frappe.db.set_value("Transaction Code", "9410", "gl_code", "PAY-DIFF")
		settings.write_kv(PROP_A, "settlement_difference_amount", 5)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)
		api.add_folio_charge(self.folio, "Misc", "Stay", charge)
		return api.clear_settlement_difference(self.folio, "linked-clear")["line"]

	def test_linked_refund_uses_credit_after_clearing_reversal(self):
		line = self.cleared_payment(charge=101)
		api.add_folio_payment(self.folio, "Cash", 2)
		approval = dict(supervisor_user=self.supervisor(), supervisor_pin="8394")
		with self.assertRaises(frappe.ValidationError):
			self.submit("partial_refund", "REF-OVER", "two", refund_amount=2, **approval)
		self.assertFalse(frappe.db.exists("Folio Charge", {"reversal_of": line}))
		self.assertEqual(frappe.db.get_value("Folio", self.folio, "balance"), -2)
		self.assertFalse(frappe.db.exists("Folio Payment", {"refund_of": self.row}))
		self.assertEqual(self.options()["refund_cap"], 1)
		result = self.submit("partial_refund", "REF-OVER", "one", refund_amount=1, **approval)
		self.assertEqual(result["balance"], 0)
		self.assertTrue(frappe.db.exists("Folio Charge", {"reversal_of": line}))

	def test_direct_linked_refund_uses_reconciled_credit(self):
		line = self.cleared_payment(charge=101)
		api.add_folio_payment(self.folio, "Cash", 2)
		with self.assertRaises(frappe.ValidationError):
			api.refund_folio_payment(self.folio, amount=2, reason="Guest credit", payment_row=self.row)
		self.assertFalse(frappe.db.exists("Folio Charge", {"reversal_of": line}))
		result = api.refund_folio_payment(self.folio, amount=1, reason="Guest credit", payment_row=self.row)
		self.assertEqual(result["balance"], 0)

	def test_transferring_linked_receipt_reopens_original_bill(self):
		from kamra.folio import open_window
		from kamra.payment_transfers import transfer_folio_payment

		line = self.cleared_payment()
		dest = open_window(reservation=self.res.name)
		for _ in range(2):
			result = transfer_folio_payment(self.folio, self.row, dest, "Move receipt", idempotency_key="move")
			self.assertEqual((result["from_balance"], result["to_balance"]), (99, -100))
		self.assertEqual(frappe.db.count("Folio Charge", {"reversal_of": line}), 1)
		self.assertEqual(frappe.db.get_value("Folio", self.folio, "payments_total"), 0)

	def test_same_value_reclassification_relinks_clearing(self):
		line = self.cleared_payment()
		approval = dict(supervisor_user=self.supervisor(), supervisor_pin="8394")
		result = self.submit("reclassify_tender", "REV-ACCOUNT", "change-mode", destination_mode="Card", **approval)
		self.assertEqual(result["balance"], 0)
		self.row = result["repost"]
		self.assertEqual(frappe.parse_json(frappe.db.get_value("Folio Charge", line, "settlement_payment_rows")), [self.row])
		self.assertFalse(frappe.db.exists("Folio Charge", {"reversal_of": line}))
		self.assertEqual(self.submit("reverse_payment", "REV-ERR", "undo-card", **approval)["balance"], 99)
		self.assertTrue(frappe.db.exists("Folio Charge", {"reversal_of": line}))

	def test_partial_refund_of_linked_receipt_reverses_clearing(self):
		line = self.cleared_payment()
		api.add_folio_payment(self.folio, "Cash", 2)
		result = self.submit("partial_refund", "REF-OVER", "refund-one", refund_amount=1,
			supervisor_user=self.supervisor(), supervisor_pin="8394")
		self.assertEqual(result["balance"], -2)
		self.assertTrue(frappe.db.exists("Folio Charge", {"reversal_of": line}))

	def test_reclassification_reverses_clearing_when_policy_disabled(self):
		line = self.cleared_payment()
		frappe.db.set_value("Transaction Code", "9410", "disabled", 1)
		result = self.submit("reclassify_tender", "REV-ACCOUNT", "change-mode", destination_mode="Card",
			supervisor_user=self.supervisor(), supervisor_pin="8394")
		self.assertEqual(result["balance"], -1)
		self.assertTrue(frappe.db.exists("Folio Charge", {"reversal_of": line}))

	def test_reclassify_replays_once_and_keeps_drawer_and_balance(self):
		self.assertTrue(self.options()["can_reclassify"])
		before = frappe.db.get_value("Folio", self.folio, "balance")
		user = self.supervisor()
		receipts = []
		for _ in range(2):
			receipts.append(
				self.submit(
					"reclassify_tender",
					"REV-ACCOUNT",
					"one",
					destination_mode="Card",
					supervisor_user=user,
					supervisor_pin="8394",
				)
			)
		self.assertEqual(receipts[0]["repost"], receipts[1].get("repost"))
		doc = frappe.get_doc("Folio", self.folio)
		self.assertEqual(doc.balance, before)
		self.assertEqual(
			[(r.mode, r.amount) for r in doc.payments], [("Cash", 100), ("Cash", -100), ("Card", 100)]
		)
		self.assertEqual(doc.payments[1].refund_of, self.row)
		self.assertEqual(doc.payments[2].repost_of, self.row)
		self.assertNotEqual(doc.payments[1].idempotency_key, doc.payments[2].idempotency_key)
		self.assertFalse(self.options()["can_reverse"])
		self.assertFalse(self.options(doc.payments[1].name)["can_reclassify"])
		self.assertEqual(
			sum(
				frappe.get_all(
					"Cashier Transaction", {"session": self.session, "mode": "Cash"}, pluck="amount"
				)
			),
			0,
		)

	def test_refund_preserves_historical_fractional_cap_and_replays(self):
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		api.add_folio_charge(self.folio, "Misc", "Booked charge", 100)
		charge = frappe.get_doc("Folio", self.folio).charges[-1]
		frappe.db.set_value("Folio Charge", charge.name, {"amount": 99.75, "total": 99.75})
		frappe.db.set_value("Folio", self.folio, {"grand_total": 99.75, "charges_total": 99.75, "balance": -0.25})
		self.assertEqual(self.options()["refund_cap"], 0.25)
		args = dict(refund_amount=0.25, supervisor_user=self.supervisor(), supervisor_pin="8394")
		first = self.submit("partial_refund", "REF-OVER", "historic", **args)
		replay = self.submit("partial_refund", "REF-OVER", "historic", **args)
		self.assertEqual(first["refund"], replay["refund"])
		self.assertEqual(frappe.get_doc("Folio", self.folio).balance, 0)

	def test_refund_cap_and_named_approval(self):
		args = dict(refund_amount=25, supervisor_user="Administrator", supervisor_pin="1234")
		with self.assertRaisesRegex(frappe.PermissionError, "SUPERVISOR_SELF_APPROVAL"):
			self.submit("partial_refund", "REF-OVER", "two", **args)
		user = self.supervisor()
		args.update(supervisor_user=user)
		with self.assertRaises(frappe.ValidationError):
			self.submit("partial_refund", "REF-OVER", "two", **args)
		args.update(supervisor_pin="8394")
		self.submit("partial_refund", "REF-OVER", "two", **args)
		args.update(refund_amount=76)
		with self.assertRaises(frappe.ValidationError):
			self.submit("partial_refund", "REF-OVER", "three", **args)
		self.assertEqual(self.options()["residual"], 75)

	def test_closed_audited_and_role_denial(self):
		with patch("frappe.get_roles", return_value=["Housekeeping"]):
			with self.assertRaises(frappe.PermissionError):
				self.options()
			with self.assertRaises(frappe.PermissionError):
				self.submit("reverse_payment", "REV-ERR", "no")
		frappe.db.set_value("Folio", self.folio, "status", "Closed")
		self.assertIn("Credit Note", self.options()["blocked_reason"])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-CN-001"):
			self.submit("reverse_payment", "REV-ERR", "no")

	def test_foreign_drawer_reclassification_moves_original_home_value(self):
		self.publish(TODAY, 43, "EUR")
		p = api.add_folio_payment(self.folio, "Cash", 3, currency="EUR")["payments"][-1]
		self.row = p["name"]
		self.submit(
			"reclassify_tender",
			"REV-ACCOUNT",
			"fx-fix",
			destination_mode="Bank Transfer",
			supervisor_user=self.supervisor(),
			supervisor_pin="8394",
		)
		totals = cashier._recompute_session_totals(self.session)
		self.assertEqual((totals["foreign_cash"], totals["other"]), (0, 129))

	def test_reclassified_advance_transfers_only_once_at_checkin(self):
		from kamra import ledger

		res = make_reservation(PROP_A, stocked_room_type(PROP_A, "ADV"), d(1), d(3))
		self.folio = api.record_advance(res.name, 500)["folio"]
		self.row = frappe.get_doc("Folio", self.folio).payments[0].name
		self.submit(
			"reclassify_tender",
			"REV-ACCOUNT",
			"adv-fix",
			destination_mode="Bank Transfer",
			supervisor_user=self.supervisor(),
			supervisor_pin="8394",
		)
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "advance_paid"), 500)
		self.assertEqual(ledger.transfer_advances_to_guest(res.name), 500)
		self.assertEqual(ledger.transfer_advances_to_guest(res.name), 0)

	def test_void_reason_without_supervisor_and_closed_till_guidance(self):
		api._post_folio_charge(self.folio, "Misc", "Duplicate", 55)
		row = frappe.get_doc("Folio", self.folio).charges[-1].name
		params = dict(
			folio=self.folio,
			payment_row=row,
			action="void_charge",
			reason_code="VOID-DUP",
			reason="Double charge",
			idempotency_key="void",
		)
		self.assertTrue(self.options(row)["can_void"])
		api.correct_folio_payment(**params)
		self.assertEqual(api.correct_folio_payment(**params)["idempotent_replay"], 1)
		self.assertFalse(self.options(row)["can_void"])
		frappe.db.set_value("Cashier Session", self.session, "status", "Closed")
		self.assertIn(
			"Journal Entry",
			next(b["reason"] for b in self.options()["blocked"] if b["id"] == "reverse_payment"),
		)

	def test_bookkeeping_reclass_is_not_announced_as_money_paid_to_guest(self):
		user = self.supervisor()
		with patch("kamra.webhooks.emit_payment") as emit:
			self.submit(
				"reclassify_tender",
				"REV-ACCOUNT",
				"mode",
				destination_mode="Card",
				supervisor_user=user,
				supervisor_pin="8394",
			)
			self.assertNotIn("folio.refunded", [call.args[0] for call in emit.call_args_list])

	def test_foreign_to_domestic_repost_carries_home_tender(self):
		from kamra import ledger

		self.publish(TODAY, 43, "EUR")
		self.row = api.add_folio_payment(self.folio, "Cash", 3, currency="EUR")["payments"][-1]["name"]
		self.submit(
			"reclassify_tender",
			"REV-ACCOUNT",
			"card-fix",
			destination_mode="Card",
			supervisor_user=self.supervisor(),
			supervisor_pin="8394",
		)
		p = frappe.get_doc("Folio", self.folio).payments[-1]
		self.assertEqual((p.amount, p.currency, p.fx_amount or 0), (129, ledger.home_currency(PROP_A), 0))

	def test_requester_with_other_drawer_corrects_original_drawer(self):
		approver = self.supervisor()
		operator = self.supervisor("different-cashier@example.test")
		with self.set_user(operator):
			other = cashier.open_session(PROP_A, 0)["name"]
			r = self.submit(
				"reclassify_tender",
				"REV-ACCOUNT",
				"other",
				destination_mode="Card",
				supervisor_user=approver,
				supervisor_pin="8394",
			)
		self.assertFalse(frappe.db.exists("Cashier Transaction", {"session": other, "folio": self.folio}))
		for name in [r["reversal"], r["repost"]]:
			self.assertEqual(
				frappe.db.get_value("Folio Ledger Entry", {"source_name": name}, "session"), self.session
			)
		totals = cashier._recompute_session_totals(self.session)
		self.assertEqual((totals["cash"], totals["card"]), (0, 100))

	def test_prior_receipt_guides_journal_but_refunds_credit_on_current_day(self):
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		frappe.db.set_value("Cashier Session", self.session, "status", "Closed")
		current = cashier.open_session(PROP_A, 0)["name"]
		opts = self.options()
		self.assertEqual([a["id"] for a in opts["actions"]], ["partial_refund"])
		for action in ("reverse_payment", "reclassify_tender"):
			with self.assertRaisesRegex(frappe.ValidationError, "Journal Entry"):
				self.submit(action, "REV-ACCOUNT", "stop")
		refund = self.submit(
			"partial_refund",
			"REF-OVER",
			"refund",
			refund_amount=25,
			supervisor_user=self.supervisor(),
			supervisor_pin="8394",
		)["refund"]
		self.assertEqual(str(frappe.db.get_value("Folio Payment", refund, "posting_date")), d(1))
		self.assertEqual(
			frappe.db.get_value("Folio Ledger Entry", {"source_name": refund}, "session"), current
		)

	def test_prior_charge_needs_supervisor_and_voids_today(self):
		api._post_folio_charge(self.folio, "Misc", "Duplicate", 55)
		self.row = frappe.get_doc("Folio", self.folio).charges[-1].name
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		self.assertTrue(self.options()["can_void"])
		with self.assertRaises(frappe.PermissionError):
			self.submit("void_charge", "VOID-DUP", "prior-charge")
		self.submit(
			"void_charge",
			"VOID-DUP",
			"prior-charge",
			supervisor_user=self.supervisor(),
			supervisor_pin="8394",
		)
		self.assertEqual(str(frappe.get_doc("Folio", self.folio).charges[-1].posting_date), d(1))

	def test_fx_cash_refunds_check_both_modes_before_conversion(self):
		self.publish(TODAY, 43, "USD")
		row = api.add_folio_payment(self.folio, "Bank Transfer", 4, currency="USD")["payments"][-1]["name"]
		for link in (row, None):
			for allowed in (["Cash"], ["Foreign Cash"]):
				with (
					self.subTest(linked=bool(link), allowed=allowed),
					patch.object(cashier, "_agent_bypass", return_value=False),
					patch.object(cashier, "cashier_allowed_modes", return_value=allowed),
					patch("kamra.ledger.fx_to_home", side_effect=frappe.ValidationError("converted before permission")),
					patch("kamra.ledger.payment_rate", side_effect=frappe.ValidationError("quoted before permission")),
					self.assertRaises(frappe.PermissionError),
				):
					api.refund_folio_payment(self.folio, 1, "Cash", "Return notes", payment_row=link, currency="USD")
		self.assertEqual(len(frappe.get_doc("Folio", self.folio).payments), 2)

	def test_fx_cash_refunds_post_resolved_notes_and_keep_linked_rate(self):
		self.publish(TODAY, 43, "USD")
		row = api.add_folio_payment(self.folio, "Bank Transfer", 4, currency="USD")["payments"][-1]["name"]
		self.book_rows.clear()
		self.publish(TODAY, 50, "USD")
		for link, rate in ((row, 43), (None, 50)):
			with self.subTest(linked=bool(link)):
				result = api.refund_folio_payment(self.folio, 1, "Cash", "Return notes", payment_row=link, currency="USD")
				refund = frappe.get_doc("Folio Payment", result["refund"])
				self.assertEqual((refund.mode, refund.currency, refund.fx_amount, refund.exchange_rate, refund.amount),
				                 ("Foreign Cash", "USD", -1, rate, -rate))
				till = frappe.db.get_value("Cashier Transaction", {"folio": self.folio, "kind": "Refund", "amount": -rate},
				                           ["mode", "currency", "fx_amount"])
				self.assertEqual(till, ("Foreign Cash", "USD", -1))

	def test_fx_reclassification_checks_destination_before_reversal(self):
		self.publish(TODAY, 43, "USD")
		self.row = api.add_folio_payment(self.folio, "Bank Transfer", 3, currency="USD")["payments"][-1]["name"]
		supervisor = self.supervisor()
		for destination in ("Foreign Cash", "Cash"):
			with (
				self.subTest(destination=destination),
				patch.object(cashier, "_agent_bypass", return_value=False),
				patch.object(cashier, "cashier_allowed_modes", return_value=["Cash", "Bank Transfer"]),
				patch("kamra.api._refund_folio_payment", side_effect=frappe.ValidationError("started reversal before permission")),
				self.assertRaises(frappe.PermissionError),
			):
				self.submit("reclassify_tender", "REV-ACCOUNT", "restricted", destination_mode=destination,
				            supervisor_user=supervisor, supervisor_pin="8394")
		result = self.submit("reclassify_tender", "REV-ACCOUNT", "permitted", destination_mode="Cash",
		                     supervisor_user=supervisor, supervisor_pin="8394")
		p = frappe.get_doc("Folio Payment", result["repost"])
		self.assertEqual((p.mode, p.currency, p.fx_amount, p.amount), ("Foreign Cash", "USD", 3, 129))

	def test_foreign_wire_to_foreign_cash_preserves_notes(self):
		self.publish(TODAY, 43, "EUR")
		self.row = api.add_folio_payment(self.folio, "Bank Transfer", 3, currency="EUR")["payments"][-1][
			"name"
		]
		self.submit(
			"reclassify_tender",
			"REV-ACCOUNT",
			"notes",
			destination_mode="Foreign Cash",
			supervisor_user=self.supervisor(),
			supervisor_pin="8394",
		)
		p = frappe.get_doc("Folio", self.folio).payments[-1]
		self.assertEqual((p.mode, p.currency, p.fx_amount, p.amount), ("Foreign Cash", "EUR", 3, 129))
		totals = cashier._recompute_session_totals(self.session)
		self.assertEqual((totals["foreign_cash"], totals["other"]), (129, 0))

	def test_options_offer_named_eligible_supervisors(self):
		user = self.supervisor()
		self.assertIn(user, [s["user"] for s in self.options().get("supervisors", [])])

	def test_governed_prior_advance_refund_has_audit_record(self):
		res = make_reservation(PROP_A, stocked_room_type(PROP_A, "ADV"), d(1), d(3))
		self.folio = api.record_advance(res.name, 500)["folio"]
		self.row = frappe.get_doc("Folio", self.folio).payments[0].name
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		with patch("kamra.savings.log_action") as log:
			self.submit(
				"partial_refund",
				"REF-OVER",
				"payback",
				refund_amount=50,
				supervisor_user=self.supervisor(),
				supervisor_pin="8394",
			)
		self.assertIn("folio_refund", [c.args[0] for c in log.call_args_list])
		self.assertEqual(frappe.db.get_value("Reservation", res.name, "advance_paid"), 450)

	def test_finance_without_till_corrects_sessionless_bank_payment(self):
		frappe.db.set_value("Cashier Session", self.session, "status", "Closed")
		self.row = api.add_folio_payment(self.folio, "Bank Transfer", 100)["payments"][-1]["name"]
		approver = self.supervisor()
		operator = self.supervisor("no-drawer@example.test")
		with self.set_user(operator):
			r = self.submit(
				"reverse_payment", "REV-ERR", "bank", supervisor_user=approver, supervisor_pin="8394"
			)
		self.assertFalse(frappe.db.get_value("Folio Ledger Entry", {"source_name": r["reversal"]}, "session"))

	def booked(self):
		# The accounting bridge supplies this custom field; standalone Kamra has no ERP app.
		get_doc = frappe.get_doc

		def marked(*args, **kw):
			doc = get_doc(*args, **kw)
			if doc.doctype == "Folio" and doc.name == self.folio:
				next(p for p in doc.payments if p.name == self.row).payment_entry = "TEST-PE"
			return doc

		return patch.object(frappe, "get_doc", side_effect=marked)

	def install_bridge_script(self, method, code=None, disabled=0):
		api_method = f"hospitality_kamra.{method}"
		return frappe.get_doc(
			dict(
				doctype="Server Script",
				name=api_method,
				api_method=api_method,
				script_type="API",
				disabled=disabled,
				script=code
				or (
					f'context = frappe.call("kamra.api.erp_correction_context", api_method="{api_method}")\n'
					'frappe.response["message"] = dict(actor=frappe.session.user, context=context, args=dict(frappe.form_dict))'
				),
			)
		).insert()

	def test_standalone_and_disabled_scripts_preserve_erp_guidance(self):
		with self.booked():
			self.assertIn("ERP-booked", self.options()["blocked_reason"])
			self.install_bridge_script("payment_correction_options", disabled=1)
			self.install_bridge_script("correct_folio_payment", disabled=1)
			self.assertIn("ERP-booked", self.options()["blocked_reason"])
			with self.assertRaisesRegex(frappe.ValidationError, "ERP-booked"):
				self.submit("reverse_payment", "REV-ERR", "native")

	def test_erp_refund_replay_preserves_later_clearing(self):
		from kamra import refunds

		prior_line = self.cleared_payment(charge=101)
		api.add_folio_payment(self.folio, "Cash", 2)
		pe = frappe._dict(name="PE-REFUND", docstatus=0, kamra_correction_lane="desk",
			workflow_state="Refund Approved", custom_refund_approved_amount=2, base_paid_amount=2,
			kamra_correction_row=self.row, kamra_refund_destination="Cash", save=lambda: None)

		def submit(entry, _action):
			# Standalone Bench has no ERP Payment Entry workflow. Model its folio posting.
			api._refund_folio_payment(self.folio, entry.base_paid_amount, "Cash", "Return overpayment", refund_of=self.row)
			entry.docstatus = 1
			return entry

		with (self.booked(), patch.object(refunds, "require_interactive"),
				patch.object(refunds, "locked_request", side_effect=lambda name: (pe, frappe.get_doc("Folio", self.folio))),
				patch.object(refunds, "cash_session", return_value=(False, None)),
				patch.object(refunds, "check_payout_tender"),
				patch.object(refunds, "active_holds", side_effect=lambda *a, **kw: {self.row: pe.base_paid_amount}),
				patch.object(refunds, "workflow", side_effect=submit) as workflow):
			with self.assertRaisesRegex(frappe.ValidationError, "exceeds the available"):
				refunds.payout(pe.name, "voucher")
			self.assertFalse(frappe.db.exists("Folio Charge", {"reversal_of": prior_line}))
			pe.custom_refund_approved_amount = pe.base_paid_amount = 1
			self.assertEqual(refunds.payout(pe.name, "voucher")["folio_balance"], 0)
			self.assertTrue(frappe.db.exists("Folio Charge", {"reversal_of": prior_line}))
			api.add_folio_payment(self.folio, "Cash", 1)
			cleared = api.clear_settlement_difference(self.folio, "after-refund")
			self.assertEqual(cleared["balance"], 0)
			self.assertTrue(refunds.payout(pe.name, "voucher")["already_submitted"])

		workflow.assert_called_once()
		self.assertEqual(frappe.db.get_value("Folio", self.folio, "balance"), 0)
		self.assertFalse(frappe.db.exists("Folio Charge", {"reversal_of": cleared["line"]}))
		self.assertEqual(frappe.db.count("Folio Payment", {"refund_of": self.row}), 1)

	def test_unbooked_receipt_on_bridge_cannot_use_either_local_refund_route(self):
		self.install_bridge_script("correct_folio_payment", 'frappe.throw("unexpected bridge execution")')
		before = frappe.db.count("Folio Payment", {"parent": self.folio})
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-RFD-001"):
			api.refund_folio_payment(self.folio, 10, "Cash", "Return overpayment", payment_row=self.row)
		supervisor = self.supervisor()
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-RFD-001"):
			self.submit("partial_refund", "REF-OVER", "local-refund", refund_amount=10,
			            supervisor_user=supervisor, supervisor_pin="8394")
		self.assertEqual(frappe.db.count("Folio Payment", {"parent": self.folio}), before)

	def test_local_charge_correction_ignores_payment_script(self):
		self.install_bridge_script("correct_folio_payment", 'frappe.throw("unexpected bridge execution")')
		api._post_folio_charge(self.folio, "Misc", "Mistake", 5)
		self.row = frappe.get_doc("Folio", self.folio).charges[-1].name
		self.submit("void_charge", "VOID-DUP", "local-charge")
		self.assertFalse(self.options()["can_void"])

	def test_checkout_permissions_default_and_opt_in_contract(self):
		legacy = api.checkout_context(self.res.name)
		modern = api.checkout_context(self.res.name, capability_contract=1)
		self.assertIsInstance(legacy["actions"]["can_check_out_role"], bool)
		self.assertEqual(legacy["actions"], modern["checkout_permissions"])
		self.assertEqual(legacy["refund_actions"], modern["actions"])

	def test_booked_checkout_refuses_legacy_refund_before_any_ledger_write(self):
		before = frappe.get_doc("Folio", self.folio)
		till_count = frappe.db.count("Cashier Transaction", {"folio": self.folio})
		with self.booked(), self.assertRaisesRegex(frappe.ValidationError, "KMR-RFD-001"):
			api.refund_folio_payment(self.folio, 5, "Cash", "Checkout overpayment")
		after = frappe.get_doc("Folio", self.folio)
		self.assertEqual([p.name for p in after.payments], [p.name for p in before.payments])
		self.assertEqual(after.balance, before.balance)
		self.assertEqual(frappe.db.count("Cashier Transaction", {"folio": self.folio}), till_count)

	def test_refund_options_preserves_fractional_receipt_credit_for_writer(self):
		# A historical payment/refund pair can predate today's whole-unit currency policy.
		api.refund_folio_payment(self.folio, 99.68, reason="Partial return", payment_row=self.row)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		options = api.refund_options(self.folio)
		tender = next(t for t in options["tenders"] if t["row"] == self.row)
		self.assertEqual(tender["refundable"], 0.32)
		result = api.refund_folio_payment(self.folio, tender["refundable"], reason="Return remaining credit",
		                                  payment_row=self.row)
		self.assertEqual(result["balance"], 0)

	def test_refund_caps_keep_three_decimal_recorded_remainders_in_ugx(self):
		make_property(PROP_A, currency="KWD", business_date=TODAY)
		second = api.add_folio_payment(self.folio, "Cash", 100)["payments"][-1]["name"]
		for row, returned in [(self.row, 99.674), (second, 99.996)]:
			api.refund_folio_payment(self.folio, returned, reason="Partial return", payment_row=row)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		options = api.refund_options(self.folio)
		self.assertEqual(options["due"], 0.33)
		with self.subTest("receipt balances"):
			self.assertEqual({t["row"]: t["refundable"] for t in options["tenders"]},
			                 {self.row: 0.326, second: 0.004})
		with self.subTest("governed receipt caps"):
			self.assertEqual([self.options(row)["refund_cap"] for row in (self.row, second)], [0.326, 0.004])
		with self.assertRaises(frappe.ValidationError):
			api.refund_folio_payment(self.folio, 0.33, reason="Exceeds receipt", payment_row=self.row)
		for row, due, balance in [(self.row, 0.326, -0.004), (second, 0.004, 0)]:
			result = api.refund_folio_payment(self.folio, due, reason="Clear receipt", payment_row=row)
			self.assertEqual(result["balance"], balance)

	def test_checkout_blocks_unreserved_fraction_after_pending_refund(self):
		from decimal import Decimal

		from kamra.folio import post_remaining_nights
		from kamra.settings import write_kv

		make_property(PROP_A, currency="UGX", business_date=TODAY)
		write_kv(PROP_A, "checkout_with_pending_refund", 1)
		post_remaining_nights(self.res)
		balance = frappe.get_doc("Folio", self.folio).balance
		api.add_folio_payment(self.folio, "Cash", balance + 1)
		with patch("kamra.refunds.native_ready", return_value=True), patch(
			"kamra.refunds.active_holds", return_value={self.row: Decimal("0.68")}
		) as holds:
			with self.assertRaisesRegex(frappe.ValidationError, "guest is owed"):
				api._assert_settled(self.res)
			ctx = api.checkout_context(self.res.name, capability_contract=1)
			self.assertEqual(ctx["totals"]["refund_due"], 1)
			self.assertFalse(ctx["settled"])
			block = next(b for b in ctx["blockers"] if b["code"] == "refund")
			self.assertEqual(block["amount"], 0.32)
			self.assertIn("0.32", block["message"])
			with self.subTest("partially reserved SOP"):
				self.assertEqual(ctx["sop"]["next_tip"], block["message"])
			holds.return_value = {self.row: Decimal("1")}
			covered = api.checkout_context(self.res.name)
			self.assertTrue(covered["settled"])
			with self.subTest("fully reserved SOP"):
				step = next(s for s in covered["sop"]["steps"] if s["step_key"] == "collect_settle")
				self.assertEqual(step["state"], "done")
				self.assertNotIn("Refund", step["tip"])
				self.assertNotIn("Refund", covered["sop"]["next_tip"] or "")
			api._assert_settled(self.res)

	def test_later_charge_invalidates_checkout_hold(self):
		from decimal import Decimal

		from kamra.folio import post_remaining_nights
		from kamra.settings import write_kv

		post_remaining_nights(self.res)
		balance = frappe.get_doc("Folio", self.folio).balance
		api.add_folio_payment(self.folio, "Cash", balance + 10)
		write_kv(PROP_A, "checkout_with_pending_refund", 1)
		with patch("kamra.refunds.native_ready", return_value=True), patch(
			"kamra.refunds.active_holds", return_value={self.row: Decimal("10")}
		):
			api.add_folio_charge(self.folio, "Misc", "Late charge", 2)
			with self.assertRaisesRegex(frappe.ValidationError, "(?i)revise|replace"):
				api.check_out(self.res.name)
			self.assertEqual(frappe.db.get_value("Reservation", self.res.name, "status"), "Checked In")

	def test_hold_must_fit_original_receipt_even_if_folio_covers_it(self):
		from decimal import Decimal

		from kamra.folio import post_remaining_nights
		from kamra.settings import write_kv

		post_remaining_nights(self.res)
		balance = frappe.get_doc("Folio", self.folio).balance
		api.add_folio_payment(self.folio, "Cash", balance + 101)
		write_kv(PROP_A, "checkout_with_pending_refund", 1)
		with patch("kamra.refunds.native_ready", return_value=True), patch(
			"kamra.refunds.active_holds", return_value={self.row: Decimal("101")}
		):
			with self.assertRaisesRegex(frappe.ValidationError, "(?i)revise|replace"):
				api.check_out(self.res.name)

	def test_accounts_manager_discovers_only_assigned_hotels_in_a_fresh_session(self):
		from kamra.authz import act_as
		from kamra.tests.audit_fixtures import PROP_B, ensure_user

		make_property(PROP_B)
		user = ensure_user("k5-property-selector@example.test", ["Accounts Manager"])
		assignment = frappe.get_doc(dict(doctype="User Permission", user=user, allow="Property", for_value=PROP_A)).insert()
		with act_as(user):
			self.assertEqual([row.name for row in api.my_properties()], [PROP_A])
			self.assertFalse(frappe.has_permission("Folio", "write", doc=self.folio))
		assignment.delete()
		with act_as(user):
			self.assertEqual(api.my_properties(), [])

	def test_revenue_and_accounts_manager_view_depends_on_this_folios_refund(self):
		from kamra import ledger
		from kamra.authz import act_as
		from kamra.tests.audit_fixtures import ensure_user

		issued = ledger.generate_proforma(self.folio)["proforma"]
		user = ensure_user("k5-combined-manager@example.test", ["Accounts Manager", "Revenue Manager"])
		frappe.get_doc(dict(doctype="User Permission", user=user, allow="Property", for_value=PROP_A)).insert()
		with act_as(user), patch("kamra.refunds.approvals", return_value=[]) as approvals:
			with self.assertRaises(frappe.PermissionError):
				api.folio_invoice(self.folio)
			self.assertEqual(api.folio_invoice(self.folio, allow_proforma_fallback=True),
			                 {"view": "issued_proforma"})
			self.assertEqual(api.latest_folio_proforma(self.folio)["proforma"], issued)
			approvals.return_value = [{"name": "PE-eligible"}]
			self.assertEqual(api.folio_invoice(self.folio, allow_proforma_fallback=True)["folio"]["name"],
			                 self.folio)
			approvals.assert_called_with(PROP_A, self.folio)

	def test_accounts_manager_can_read_assigned_refund_folio_without_write(self):
		from unittest.mock import Mock

		from kamra.authz import act_as
		from kamra.tests.audit_fixtures import ensure_user

		user = ensure_user("k5-review-manager@example.test", ["Accounts Manager"])
		frappe.get_doc(dict(doctype="User Permission", user=user, allow="Property", for_value=PROP_A)).insert()
		pe = frappe._dict(name="PE-review", kamra_ref=self.folio, paid_amount=12.5,
			paid_from_account_currency="EUR", workflow_state="Pending Approval", has_permission=lambda perm: True)
		original = frappe.get_doc
		def native_pe(dt, *args, **kwargs):
			return pe if dt == "Payment Entry" and args == (pe.name,) else original(dt, *args, **kwargs)
		entries = Mock(return_value=[pe])
		with act_as(user), patch("kamra.refunds.interactive", return_value=True), patch(
			"kamra.refunds.pending_entries", entries
		), patch("kamra.refunds.inbox_actions", return_value=["Release"]), patch("frappe.get_doc", native_pe):
			self.assertFalse(frappe.has_permission("Folio", "write", doc=self.folio))
			self.assertEqual([r["name"] for r in api.allowance_requests(PROP_A)["refunds"]], [pe.name])
			self.assertEqual(api.folio_invoice(self.folio)["folio"]["name"], self.folio)
			with self.assertRaises(frappe.PermissionError):
				api.allowance_requests("Different hotel")

	def test_pending_checkout_rechecks_setting_and_complete_reservation(self):
		from decimal import Decimal

		from kamra.folio import post_remaining_nights
		from kamra.settings import write_kv

		post_remaining_nights(self.res)
		balance = frappe.get_doc("Folio", self.folio).balance
		api.add_folio_payment(self.folio, "Cash", balance + 10)
		with patch("kamra.refunds.native_ready", return_value=True), patch(
			"kamra.refunds.active_holds", return_value={self.row: Decimal("10")}
		) as holds:
			write_kv(PROP_A, "checkout_with_pending_refund", 0)
			with self.assertRaisesRegex(frappe.ValidationError, "guest is owed"):
				api.check_out(self.res.name)
			write_kv(PROP_A, "checkout_with_pending_refund", 1)
			holds.return_value = {self.row: Decimal("9.99")}
			with self.assertRaisesRegex(frappe.ValidationError, "guest is owed"):
				api.check_out(self.res.name)
			holds.return_value = {self.row: Decimal("10")}
			self.assertTrue(api.checkout_context(self.res.name)["can_checkout_with_pending_refund"])
			self.assertTrue(api.check_out(self.res.name)["ok"])

	def test_refund_cannot_exceed_exact_folio_credit(self):
		make_property(PROP_A, currency="KWD", business_date=TODAY)
		api.add_folio_charge(self.folio, "Misc", "Room extra", 100)
		funded = api.add_folio_payment(self.folio, "Cash", 100)["payments"][-1]["name"]
		api.refund_folio_payment(self.folio, 99.674, reason="Partial return", payment_row=self.row)
		make_property(PROP_A, currency="USD", business_date=TODAY)
		options = api.refund_options(self.folio)
		self.assertEqual(options["due"], 0.326)
		self.assertEqual(next(t["refundable"] for t in options["tenders"] if t["row"] == funded), 100)

		for row in (funded, None):
			with self.subTest(payment_row=row):
				frappe.db.savepoint("before_refund")
				try:
					with self.assertRaisesRegex(frappe.ValidationError, "0.326 .*due back"):
						api.refund_folio_payment(self.folio, 0.33, "Cash", "Return credit", payment_row=row)
					self.assertEqual(frappe.db.get_value("Folio", self.folio, "balance"), -0.326)
				finally:
					frappe.db.rollback(save_point="before_refund")
		result = api.refund_folio_payment(self.folio, 0.326, "Cash", "Clear credit", payment_row=funded)
		self.assertEqual(result["balance"], 0)

	def test_refund_exact_historical_receipt_remainder_in_two_decimal_currency(self):
		make_property(PROP_A, currency="KWD", business_date=TODAY)
		api.add_folio_payment(self.folio, "Cash", 1)
		api.refund_folio_payment(self.folio, 99.674, reason="Partial return", payment_row=self.row)
		make_property(PROP_A, currency="USD", business_date=TODAY)
		options = api.refund_options(self.folio)
		remaining = next(t["refundable"] for t in options["tenders"] if t["row"] == self.row)
		self.assertEqual(remaining, 0.326)
		for invalid in (0.325, 0.33):
			with self.assertRaises(frappe.ValidationError):
				api.refund_folio_payment(self.folio, invalid, reason="Partial return", payment_row=self.row)
		result = api.refund_folio_payment(self.folio, remaining, reason="Clear receipt", payment_row=self.row)
		self.assertEqual(result["balance"], -1)

	def test_refund_cash_policy_without_cashier_tills(self):
		from kamra.settings import write_kv
		from kamra.tests.audit_fixtures import ensure_user

		write_kv(PROP_A, "use_cashier_tills", 0)
		with self.set_user(ensure_user("refund-local@example.test", ["Front Desk"])):
			options = api.refund_options(self.folio)
			self.assertTrue(next(a["enabled"] for a in options["actions"] if a["id"] == "refund_local"))
			self.assertFalse(options["cash_payout"]["session"])
			self.assertTrue(options["cash_payout"]["enabled"])
			self.assertEqual(options["cash_payout"]["why"], "")
			with self.booked():
				bridge = api.refund_options(self.folio)
				self.assertFalse(bridge["cash_payout"]["enabled"])
				self.assertEqual(bridge["cash_payout"]["why"], "no_open_till")

	def test_refund_full_fractional_remainder_of_each_receipt(self):
		second = api.add_folio_payment(self.folio, "Cash", 100)["payments"][-1]["name"]
		for row in (self.row, second):
			api.refund_folio_payment(self.folio, 99.68, reason="Partial return", payment_row=row)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		self.assertEqual(api.refund_options(self.folio)["due"], 0.64)
		with self.assertRaises(frappe.ValidationError):
			api.refund_folio_payment(self.folio, 0.16, reason="Partial fraction", payment_row=self.row)
		for row, balance in ((self.row, -0.32), (second, 0)):
			options = api.refund_options(self.folio)
			amount = next(t["refundable"] for t in options["tenders"] if t["row"] == row)
			self.assertEqual(amount, 0.32)
			result = api.refund_folio_payment(self.folio, amount, reason="Clear receipt", payment_row=row)
			self.assertEqual(result["balance"], balance)
			after = api.refund_options(self.folio)
			self.assertEqual(next(t["refundable"] for t in after["tenders"] if t["row"] == row), 0)

	def test_checkout_refund_only_requires_till_for_local_refund(self):
		from kamra.tests.audit_fixtures import ensure_user

		api.add_folio_payment(self.folio, "Cash", 10000)
		desk = ensure_user("refund-till@example.test", ["Front Desk"])
		with self.set_user(desk):
			def context():
				return api.checkout_context(self.res.name, capability_contract=1)

			closed = context()
			self.assertFalse(closed["till_open"])
			self.assertFalse(closed["collect"])
			self.assertEqual([r["kind"] for r in closed["refunds"]], ["folio"])
			self.assertIn("till_closed", [b["code"] for b in closed["blockers"]])
			with self.booked():
				bridge = context()
				self.assertNotIn("till_closed", [b["code"] for b in bridge["blockers"]])
			cashier.open_session(PROP_A, 0)
			opened = context()
			self.assertTrue(opened["till_open"])
			self.assertNotIn("till_closed", [b["code"] for b in opened["blockers"]])

	def test_checkout_refund_blocks_skip_only_unreadable_credited_folio(self):
		from kamra.refunds import checkout_blocks

		other = api.open_folio_window(reservation=self.res.name)["folio"]
		api.add_folio_payment(other, "Cash", 20)
		plan = [{"kind": "folio", "folio": self.folio, "amount": 100},
		        {"kind": "folio", "folio": other, "amount": 20}]
		original = frappe.has_permission

		def permitted(doctype, ptype="read", doc=None, **kw):
			if doctype == "Folio" and ptype == "read" and getattr(doc, "name", doc) == self.folio:
				return False
			return original(doctype, ptype, doc, **kw)

		with patch.object(frappe, "has_permission", side_effect=permitted):
			with self.assertRaises(frappe.PermissionError):
				api.refund_options(self.folio)
			blocks = checkout_blocks(plan, [self.folio, other])
		self.assertEqual(list(blocks), [other])
		self.assertEqual(blocks[other]["available"], 20)

	def test_refund_options_requires_document_read_before_returning_receipts(self):
		from kamra.tests.audit_fixtures import ensure_user
		desk = ensure_user("refund-scope@example.test", ["Front Desk"])
		original = frappe.has_permission
		def allowed(doctype, *args, **kwargs):
			if doctype == "Folio":
				return False
			return original(doctype, *args, **kwargs)
		with self.set_user(desk), patch.object(frappe, "has_permission", side_effect=allowed):
			with self.assertRaises(frappe.PermissionError):
				api.refund_options(self.folio)

	def test_legacy_bridge_hides_local_action_and_disables_unavailable_workflow(self):
		with self.booked():
			options = api.refund_options(self.folio)
		actions = {a["id"]: a for a in options["actions"]}
		self.assertTrue(actions["refund_local"]["hidden"])
		self.assertFalse(actions["refund_local"]["enabled"])
		self.assertFalse(actions["request_refund"]["enabled"])
		self.assertEqual(actions["request_refund"]["why"], "bridge_upgrade_required")
		self.assertEqual(options["tenders"][0]["row"], self.row)

	def test_booked_dispatch_binds_actor_and_isolates_arguments(self):
		from kamra.tests.audit_fixtures import ensure_user

		desk = ensure_user("bridge-desk@example.test", ["Front Desk"])
		sup = self.supervisor()
		self.install_bridge_script("payment_correction_options")
		self.install_bridge_script("correct_folio_payment")
		with (
			self.booked(),
			self.set_user(desk),
			patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True),
		):
			outer = frappe.local.form_dict
			read = self.options()
			self.assertEqual(read.get("args"), {"folio": self.folio, "row_name": self.row})
			self.assertEqual(read["actor"], desk)
			for approved in (False, True):
				kw = dict(supervisor_user=sup.upper(), supervisor_pin="8394") if approved else {}
				r = self.submit("reverse_payment", "REV-ERR", "key", **kw)
				self.assertEqual(r["actor"], sup if approved else desk)
				self.assertEqual(r["context"], {"requester": desk, "approver": sup if approved else None})
				self.assertEqual(
					r["args"],
					dict(
						folio=self.folio,
						row_name=self.row,
						action="reverse_payment",
						reason_code="REV-ERR",
						reason_text="Correction at counter",
						new_payment_mode=None,
						refund_amount=None,
						supervisor=sup if approved else None,
						idempotency_key="key",
					),
				)
				self.assertIs(frappe.local.form_dict, outer)
				self.assertEqual(frappe.session.user, desk)
				self.assertNotIn("kamra_erp_correction_authorized", frappe.flags)
			with self.assertRaisesRegex(frappe.ValidationError, "Wrong cashier PIN"):
				self.submit("reverse_payment", "REV-ERR", "bad", supervisor_user=sup, supervisor_pin="0000")

	def test_script_exception_restores_request_and_authority(self):
		from kamra.tests.audit_fixtures import ensure_user

		desk = ensure_user("bridge-desk@example.test", ["Front Desk"])
		sup = self.supervisor()
		self.install_bridge_script(
			"correct_folio_payment",
			'frappe.response["message"] = "temporary"\nfrappe.throw("bridge refused")',
		)
		with (
			self.booked(),
			self.set_user(desk),
			patch.dict(frappe.response, message="previous"),
			patch.dict(frappe.flags, kamra_erp_correction_requester="previous"),
			patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True),
		):
			outer = frappe.local.form_dict
			with self.assertRaisesRegex(frappe.ValidationError, "bridge refused"):
				self.submit(
					"reverse_payment", "REV-ERR", "failed", supervisor_user=sup, supervisor_pin="8394"
				)
			self.assertIs(frappe.local.form_dict, outer)
			self.assertEqual(frappe.response.message, "previous")
			self.assertEqual(frappe.session.user, desk)
			self.assertEqual(frappe.flags.kamra_erp_correction_requester, "previous")
			self.assertNotIn("kamra_erp_correction_approver", frappe.flags)
			self.assertNotIn("kamra_erp_correction_authorized", frappe.flags)

	def test_bridge_requires_native_dispatch_and_action_is_post_only(self):
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func[api.correct_folio_payment], ["POST"]
		)
		self.assertTrue(
			callable(getattr(api, "erp_correction_context", None)),
			"Server Script needs a guarded context reader",
		)
		script = self.install_bridge_script("correct_folio_payment")
		with (
			patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True),
			self.assertRaises(frappe.PermissionError),
		):
			script.execute_method()


class BridgeSupervisorTests(AuditTestCase):
	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import PROP_B, ensure_user

		self.home = make_property(PROP_A)
		self.other = make_property(PROP_B)
		self.desk = ensure_user("k2b-desk@example.test", ["Front Desk"])
		self.approver = ensure_user("k2b-approver@example.test", ["Finance"])
		self.housekeeping = ensure_user("k2b-housekeeping@example.test", ["Housekeeping"])
		for user in (self.desk, self.approver):
			frappe.get_doc(
				dict(doctype="User Permission", user=user, allow="Property", for_value=self.home)
			).insert()
			frappe.clear_cache(user=user)
		frappe.get_doc(dict(doctype="Cashier PIN", user=self.approver, pin="8394")).insert()
		from kamra.authz import _pin_attempt_connection, _pin_attempt_name

		self.attempt_name = _pin_attempt_name(self.approver, "pin")

		def clear_attempts():
			with _pin_attempt_connection() as db:
				db.delete("Cashier PIN Attempt", self.attempt_name)

		clear_attempts()
		self.addCleanup(clear_attempts)

	def bridge(self, endpoint, prop, **kwargs):
		from frappe.utils.safe_exec import safe_exec

		from kamra import authz

		method = getattr(authz, endpoint, None)
		self.assertIn(method, frappe.whitelisted, f"Server Scripts need whitelisted kamra.authz.{endpoint}")
		local = dict(method=f"kamra.authz.{endpoint}", prop=prop, **kwargs)
		args = "property=prop"
		if endpoint == "verify_supervisor_approval":
			args += ", supervisor=supervisor, pin=pin"
		if "requester" in kwargs:
			args += ", requester=requester"
		with patch("frappe.utils.safe_exec.is_safe_exec_enabled", return_value=True):
			safe_exec(f"result = frappe.call(method, {args})", _locals=local)
		return local["result"]

	def test_front_desk_lists_and_verifies_named_approver(self):
		with self.set_user(self.desk):
			self.assertIn(self.approver, [r["user"] for r in self.bridge("list_supervisors", self.home)])
			result = self.bridge(
				"verify_supervisor_approval", self.home, supervisor=self.approver, pin="8394"
			)
			self.assertEqual(result, {"supervisor": self.approver})

	def test_requester_is_session_owned_and_excluded(self):
		with self.set_user(self.approver):
			self.assertNotIn(self.approver, [r["user"] for r in self.bridge("list_supervisors", self.home)])
			with self.assertRaisesRegex(frappe.PermissionError, "SUPERVISOR_SELF_APPROVAL"):
				self.bridge(
					"verify_supervisor_approval",
					self.home,
					supervisor=self.approver,
					pin="8394",
					requester=self.desk,
				)

	def test_unauthorized_calls_do_not_attempt_a_pin(self):
		for user, prop in [
			(self.housekeeping, self.home),
			(self.desk, self.other),
			(self.desk, ""),
			("Guest", self.home),
		]:
			with self.subTest(user=user, prop=prop), self.set_user(user):
				with self.assertRaises(frappe.PermissionError):
					self.bridge("list_supervisors", prop)
				with self.assertRaises(frappe.PermissionError):
					self.bridge("verify_supervisor_approval", prop, supervisor=self.approver, pin="0000")
		self.assertFalse(frappe.db.exists("Cashier PIN Attempt", self.attempt_name))

	def test_wrong_attempts_survive_request_rollback_and_lock_correct_pin(self):
		with self.set_user(self.desk), patch("kamra.authz._pin_policy", return_value=(2, 15)):
			from kamra.authz import _pin_attempt_connection

			for count, message in ((1, "Wrong cashier PIN"), (2, "PIN_LOCKED")):
				frappe.db.savepoint("bad_supervisor_pin")
				with self.assertRaisesRegex(frappe.ValidationError, message):
					self.bridge("verify_supervisor_approval", self.home, supervisor=self.approver, pin="0000")
				frappe.db.rollback(save_point="bad_supervisor_pin")
				with _pin_attempt_connection() as db:
					self.assertEqual(db.get_value("Cashier PIN Attempt", self.attempt_name, "attempts"), count)
			with self.assertRaisesRegex(frappe.ValidationError, "PIN_LOCKED"):
				self.bridge("verify_supervisor_approval", self.home, supervisor=self.approver, pin="8394")

	def test_case_variant_self_approval_is_denied(self):
		with (
			self.set_user(self.approver),
			self.assertRaisesRegex(frappe.PermissionError, "SUPERVISOR_SELF_APPROVAL"),
		):
			self.bridge("verify_supervisor_approval", self.home, supervisor=self.approver.upper(), pin="8394")

	def test_case_variants_share_rollback_resistant_lock(self):
		with self.set_user(self.desk), patch("kamra.authz._pin_policy", return_value=(2, 15)):
			for name, message in ((self.approver.upper(), "Wrong cashier PIN"), (self.approver, "PIN_LOCKED")):
				frappe.db.savepoint("failed_pin")
				with self.assertRaisesRegex(frappe.ValidationError, message):
					self.bridge("verify_supervisor_approval", self.home, supervisor=name, pin="0000")
				frappe.db.rollback(save_point="failed_pin")
			with self.assertRaisesRegex(frappe.ValidationError, "PIN_LOCKED"):
				self.bridge(
					"verify_supervisor_approval", self.home, supervisor=self.approver.title(), pin="8394"
				)

	def test_canonical_property_and_optional_inputs(self):
		from kamra import authz

		self.assertIn(self.approver, [u["user"] for u in authz.list_supervisors(self.home.upper())])
		with self.assertRaisesRegex(frappe.PermissionError, "SUPERVISOR_REQUIRED"):
			authz.verify_supervisor_approval(self.home)
		with self.assertRaisesRegex(frappe.ValidationError, "SUPERVISOR_PIN_REQUIRED"):
			authz.verify_supervisor_approval(self.home, self.approver)
