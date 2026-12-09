"""Exercise the desk orchestration with a draft-only native bridge and workflow."""

import importlib.util
import sys
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, patch


class Row(dict):
	def db_set(self, field, value, **kw):
		self[field] = value

	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


class RefundRouting(unittest.TestCase):
	def setUp(self):
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.db = Mock()
		self.db.get_value.return_value = "Open"
		self.user = Row(user="desk", sid="interactive-session")
		self.frappe = Row(
			session=self.user,
			db=self.db,
			PermissionError=PermissionError,
			flags=Row(),
			local=Row(request=True),
			get_request_header=lambda key: None,
			get_roles=lambda user=None: ["Front Desk"],
			get_all=lambda *args, **kwargs: [],
			throw=self.throw,
		)
		self.stack.enter_context(patch.dict(sys.modules, {"frappe": self.frappe, "kamra.api": Row(_pin_guard=Mock()),
			"kamra.masters": Row(resolve_payment_method=lambda code, prop: None)}))
		spec = importlib.util.find_spec("kamra.refunds")
		self.assertIsNotNone(spec, "the native refund routing module is missing")
		self.r = importlib.util.module_from_spec(spec)
		spec.loader.exec_module(self.r)
		self.pe = Row(
			name="PE",
			owner="desk",
			modified_by="desk",
			docstatus=0,
			paid_amount=5,
			paid_from_account_currency="USD",
			base_paid_amount=5,
			custom_refund_approved_amount=5,
			workflow_state="Refund Approved",
			mode_of_payment="Cash",
			kamra_ref="F",
			kamra_correction_lane="desk",
			kamra_cross_tender=0,
			received_amount=5,
		)
		self.folio = Row(
			name="F",
			property="Hotel",
			reload=Mock(),
			payments=[Row(name="ROW", mode="Cash", amount=10, payment_entry="RECEIPT")],
		)
		self.load_request = self.r.locked_request
		self.stub("locked_request", return_value=(self.pe, self.folio))

	@staticmethod
	def throw(message, exc=ValueError):
		raise exc(message)

	def stub(self, name, **kwargs):
		return self.stack.enter_context(patch.object(self.r, name, **kwargs))

	def test_bridge_local_guard_before_mutation(self):
		self.folio.save = Mock()
		with self.assertRaisesRegex(ValueError, "KMR-RFD-001"):
			self.r.guard_local(self.folio)
		self.folio.save.assert_not_called()
		self.assertEqual(len(self.folio.payments), 1)

	def setup_request(self):
		self.stub("request_folio", return_value=self.folio)
		self.stub("request_policy", return_value=(["Cash", "Card"], [dict(code="CLOSED")]))
		self.stub("guard_request_pin", return_value=0)
		drafts = {}

		def bridge(script, args):
			self.assertEqual(script, "Hotel Folio Payment Correction")
			self.assertEqual(args["action"], "guest_refund")
			self.assertEqual(args["payment_row"], args["row_name"])
			key = args["idempotency_key"]
			replay = key in drafts
			if not replay:
				drafts[key] = Row(
					self.pe,
					payment_type="Pay",
					docstatus=0,
					owner=self.user.user,
					mode_of_payment=args["destination_mode"],
					workflow_state="Draft",
					kamra_correction_key=key,
					kamra_correction_row=args["row_name"],
					kamra_cross_tender=args["cross_tender"],
					kamra_correction_lane=args["lane"],
				)
			self.r.locked_request.return_value = (drafts[key], self.folio)
			return dict(doctype="Payment Entry", name=drafts[key].name, idempotent_replay=replay)

		self.stub("native_ready", return_value=True)
		self.stub("approval_policy", return_value=(10, "Finance"))
		self.stub("active_holds", return_value={"ROW": 5})
		self.stub("folio_balance", return_value=-10)
		self.stack.enter_context(
			patch.dict(
				sys.modules,
				{
					"kamra.api": Row(
						_pin_guard=Mock(),
						_booked_correction_script=lambda *args: "Hotel Folio Payment Correction",
						_execute_correction_script=bridge,
					),
					"kamra.ledger": Row(home_currency=lambda prop: "USD", _currency_places=lambda prop: 2),
					"kamra.payment_transfers": Row(_remaining_transferable=lambda *args: 10),
				},
			)
		)
		return drafts

	def native_refund(self, tender, original_mode, refund_mode, *, currency="UGX", payout_currency=None,
	                  destination=None, hotel_field=True):
		self.setup_request()
		self.pe.pop("kamra_refund_destination", None)
		self.folio.payments[0].mode = tender
		self.folio.customer = "Guest"
		self.pe.update(payment_type="Pay", party_type="Customer", party="Guest", company="Co",
		               kamra_correction_key="key", kamra_correction_row="ROW", workflow_state="Draft",
		               mode_of_payment=refund_mode, paid_from_account_currency=payout_currency or currency,
		               kamra_cross_tender=int(destination is not None and destination != tender))
		original = Row(mode_of_payment=original_mode, paid_to_account_currency=currency)
		aliases = {"Cash USD": "Foreign Cash", "Cash EUR": "Foreign Cash", "Dollar Notes": "Foreign Cash",
		           "Credit Card": "Card", "MTN MoMo": "Mobile Money"}

		def get_value(dt, name, fields="name", **kwargs):
			if dt == "Cashier Session":
				return "Open"
			if dt == "Mode of Payment" and fields == "hotel_tender":
				self.assertTrue(hotel_field)
				return aliases.get(name)
			if dt == "Payment Entry" and name == "RECEIPT":
				if isinstance(fields, str):
					return original[fields]
				return original if kwargs.get("as_dict") else tuple(original[f] for f in fields)
			if dt == "Payment Entry" and name == "PE" and fields == "kamra_ref":
				return "F"
			return None

		self.db.get_value.side_effect = get_value
		self.frappe.get_meta = lambda dt: Row(has_field=lambda field: hotel_field and field == "hotel_tender")
		self.frappe.get_doc = lambda *a, **kw: self.pe
		self.stack.enter_context(patch.dict(sys.modules, {"kamra.authz": Row(
			assert_property_access=lambda prop: None, _property_company=lambda prop: "Co")}))
		sys.modules["kamra.api"]._execute_correction_script = lambda *args: {"name": self.pe.name}
		self.r.locked_request.side_effect = self.load_request
		self.r.request_policy.return_value = (["Cash", "Foreign Cash", "Card", "Mobile Money"], [{"code": "CLOSED"}])
		return lambda: self.r.request("F", "ROW", 5, "CLOSED", idempotency_key="key", destination_mode=destination)

	def test_original_foreign_cash_native_name(self):
		request = self.native_refund("Foreign Cash", "Cash USD", "Cash USD", currency="USD", hotel_field=False)
		self.assertFalse(request()["cross_tender"])
		self.assertEqual(self.load_request("PE")[0], self.pe)

	def test_original_card_and_mobile_native_names(self):
		for label, native in [("Card", "Credit Card"), ("Mobile Money", "MTN MoMo")]:
			with self.subTest(label=label):
				self.assertFalse(self.native_refund(label, native, native)()["cross_tender"])

	def test_equivalent_cash_alias_in_receipt_currency(self):
		request = self.native_refund("Foreign Cash", "Cash USD", "Dollar Notes", currency="USD")
		self.assertFalse(request()["cross_tender"])

	def test_cross_from_foreign_cash_to_home_cash(self):
		request = self.native_refund("Foreign Cash", "Cash USD", "Cash", currency="USD",
		                             payout_currency="UGX", destination="Cash")
		self.assertTrue(request()["cross_tender"])

	def test_cross_to_mobile_money_native_name(self):
		request = self.native_refund("Card", "Credit Card", "MTN MoMo", destination="Mobile Money")
		self.assertTrue(request()["cross_tender"])

	def test_cross_to_wrong_native_destination_refused(self):
		request = self.native_refund("Foreign Cash", "Cash USD", "Cash", destination="Card")
		with self.assertRaisesRegex(ValueError, "KMR-RFD-002"):
			request()

	def test_original_foreign_cash_refuses_currency_swap(self):
		request = self.native_refund("Foreign Cash", "Cash USD", "Cash EUR", currency="USD", payout_currency="EUR")
		with self.assertRaises(PermissionError):
			request()
		self.pe.kamra_cross_tender = 1
		with self.assertRaises(PermissionError):
			self.load_request("PE")

	def test_card_cannot_be_paid_out_as_original_cash(self):
		request = self.native_refund("Card", "Credit Card", "Cash")
		with self.assertRaises(PermissionError):
			request()

	def test_native_foreign_cash_payout_checks_till_and_records_kamra_tender(self):
		self.native_refund("Foreign Cash", "Cash USD", "Cash USD", currency="USD")()
		self.pe.save = Mock()
		self.pe.paid_amount = 1
		till = Mock()
		state = {"session": None}
		self.stack.enter_context(patch.dict(sys.modules, {
			"kamra.masters": Row(payment_tender_type=lambda mode, prop: mode),
			"kamra.cashier": Row(till_state=lambda prop: state, record_cashier_txn=till),
			"kamra.business_date": Row(get_business_date=lambda prop: "2026-12-09"),
		}))
		sys.modules["kamra.ledger"].home_currency = lambda prop: "UGX"
		with self.assertRaisesRegex(ValueError, "KMR-RFD-003"):
			self.r.payout("PE", "ref")
		state["session"] = "Till"
		self.stub("workflow", return_value=Row(self.pe, docstatus=1))
		self.assertTrue(self.r.payout("PE", "ref")["ok"])
		till.assert_called_once_with("Hotel", "Refund", "Foreign Cash", -5, folio="F", reference="PE",
		                             session="Till", currency="USD", tender_validated=True, fx_amount=-1)
		self.assertEqual(self.pe.mode_of_payment, "Cash USD")

	def test_token_requests_have_noninteractive_origin_and_refuse_pin(self):
		self.frappe.get_request_header = lambda name: "token credential"
		self.assertEqual(self.r.guard_request_pin(self.folio, None), 1)
		with self.assertRaises(PermissionError):
			self.r.guard_request_pin(self.folio, "1234")
		sys.modules["kamra.api"]._pin_guard.assert_not_called()

	def test_payout_checks_cashier_pin_before_till(self):
		guard = sys.modules["kamra.api"]._pin_guard
		guard.side_effect = PermissionError("PIN required")
		till = self.stub("cash_session", return_value=(False, None))
		with self.assertRaisesRegex(PermissionError, "PIN required"):
			self.r.payout("PE", "ref", pin="1234")
		guard.assert_called_once_with("F", "1234")
		till.assert_not_called()

	def test_siteops_grouped_foreign_notes(self):
		policy = self.r.request_policy
		self.native_refund("Foreign Cash", "Cash USD", "Cash USD", currency="USD")
		matrix = [{"mode": "Cash", "currencies": ["UGX", "USD"]}, {"mode": "Card", "currencies": ["UGX"]}]
		self.stub("reason_codes", return_value=[])
		with patch.dict(sys.modules, {
			"kamra.cashier": Row(filter_allowed_modes=lambda prop, modes: modes),
			"kamra.localization": Row(_enabled_tender_matrix=lambda prop: matrix, payment_modes=Mock(),
				pack_for=Mock(), foreign_cash_posting_mode=lambda prop: "Foreign Cash"),
			"kamra.ledger": Row(home_currency=lambda prop: "UGX"),
		}):
			self.assertIn("Foreign Cash", policy("Hotel")[0])
			self.assertIn("Foreign Cash", policy("Hotel", foreign_currency="USD")[0])
			self.assertNotIn("Foreign Cash", policy("Hotel", foreign_currency="EUR")[0])
			matrix[0]["currencies"] = ["UGX"]
			self.assertNotIn("Foreign Cash", policy("Hotel")[0])

	def setup_bank_matrix(self, source, destination, currency="EUR"):
		policy = self.r.request_policy
		request = self.native_refund(source, source, destination, currency=currency,
		                             payout_currency="EUR", destination=destination)
		self.r.request_policy.side_effect = policy
		self.stub("reason_codes", return_value=[dict(code="CLOSED")])
		self.stack.enter_context(patch.dict(sys.modules, {
			"kamra.cashier": Row(filter_allowed_modes=lambda prop, modes: modes),
			"kamra.localization": Row(_enabled_tender_matrix=lambda prop: [
				{"mode": "Bank Transfer", "currencies": ["UGX"]}, {"mode": "Card", "currencies": ["EUR"]}],
				payment_modes=Mock(), pack_for=Mock(), foreign_cash_posting_mode=lambda prop: None),
			"kamra.business_date": Row(get_business_date=lambda prop: "2026-12-09"),
		}))
		return request

	def test_original_bank_currency_checked_before_creating_request(self):
		request = self.setup_bank_matrix("Bank Transfer", "Bank Transfer")
		bridge = sys.modules["kamra.api"]._execute_correction_script = Mock(wraps=sys.modules["kamra.api"]._execute_correction_script)
		with self.assertRaises(ValueError):
			request()
		bridge.assert_not_called()

	def test_cross_tender_native_bank_currency_checked_on_creation(self):
		request = self.setup_bank_matrix("Card", "Bank Transfer", currency="UGX")
		with self.assertRaises(ValueError):
			request()
		self.assertFalse(self.pe.get("kamra_refund_destination"))

	def test_original_card_checks_fallback_payout_currency(self):
		request = self.native_refund("Card", "Credit Card", "Credit Card", currency="USD")
		self.pe.update(paid_from_account_currency="", paid_to_account_currency="EUR")
		with self.assertRaisesRegex(PermissionError, "currency differs"):
			request()
		self.assertFalse(self.pe.get("kamra_refund_destination"))

	def test_new_bank_request_without_currency_refused_before_credit_check(self):
		request = self.setup_bank_matrix("Card", "Bank Transfer")
		self.pe.update(paid_from_account_currency="", paid_to_account_currency="")
		check_credit = self.stub("check_reserved_credit")
		with self.assertRaisesRegex(ValueError, "no payout currency"):
			request()
		check_credit.assert_not_called()
		self.assertFalse(self.pe.get("kamra_refund_destination"))

	def test_home_amount_requires_a_home_value_or_conversion(self):
		entry = Row(base_paid_amount=None, paid_from_account_currency="EUR", paid_to_account_currency="EUR",
		            paid_amount=2, received_amount=3)
		for fields, expected in [
			({}, None), ({"source_exchange_rate": 0}, None), ({"source_exchange_rate": -1}, None),
			({"source_exchange_rate": 4000}, 8000), ({"base_paid_amount": 0}, 0),
			({"paid_from_account_currency": "UGX"}, 2), ({"paid_to_account_currency": "UGX"}, 3),
		]:
			with self.subTest(fields=fields):
				self.assertEqual(self.r.home_amount(Row(entry, **fields), "UGX"), expected)

	def test_payout_validates_actual_bank_currency_before_submission(self):
		self.setup_bank_matrix("Card", "Bank Transfer")
		self.stub("check_reserved_credit")
		self.pe.save = Mock()
		submit = self.stub("workflow", return_value=Row(docstatus=1))
		for paid_from, paid_to in [("EUR", "UGX"), (None, "EUR")]:
			with self.subTest(paid_from=paid_from, paid_to=paid_to):
				self.pe.update(paid_from_account_currency=paid_from, paid_to_account_currency=paid_to)
				with self.assertRaises(ValueError):
					self.r.submit_payment(self.pe, self.folio, "ref", "Pay Out Refund", "Bank Transfer")
		self.pe.save.assert_not_called()
		submit.assert_not_called()
		self.pe.update(paid_from_account_currency=None, paid_to_account_currency="UGX")
		self.assertEqual(self.r.submit_payment(self.pe, self.folio, "ref", "Pay Out Refund", "Bank Transfer").docstatus, 1)

	def test_doa_verifier_gates_refund_roster_and_approval(self):
		self.pe.workflow_state = "Draft"
		self.stub("approval_policy", return_value=(0, "Finance"))
		self.frappe.get_roles = lambda user=None: ["Finance"] if user else ["Front Desk"]
		authz = Row(supervisors_for=Mock(return_value=[{"user": "boss"}]), act_as=Mock(), verify_supervisor=Mock())
		with patch.dict(sys.modules, {"kamra.authz": authz}):
			authz._doa_floor_script = lambda: Row(script='fields = ("custom_floor_override_approver_roles",)')
			self.assertEqual(self.r.refund_supervisors("Hotel", "Finance"), [])
			with self.assertRaises(PermissionError):
				self.r.approve("PE", "boss", "1234")
			authz.verify_supervisor.assert_not_called()
			for verifier in [None, Row(script='fields = ("front_desk_refund_approver_role",)')]:
				authz._doa_floor_script = lambda: verifier
				self.assertEqual(self.r.refund_supervisors("Hotel", "Finance"), [{"user": "boss"}])

	def test_changed_cross_tender_draft_is_refused_on_reload(self):
		self.native_refund("Card", "Credit Card", "MTN MoMo", destination="Mobile Money")()
		self.pe.mode_of_payment = "Cash"
		with self.assertRaisesRegex(ValueError, "KMR-RFD-002"):
			self.load_request("PE")

	def test_scoped_explicit_payment_method_without_hotel_tender(self):
		request = self.native_refund("Cash", "Cash", "Credit Card", destination="Card", hotel_field=False)
		sys.modules["kamra.masters"].resolve_payment_method = lambda code, prop: (
			{"mode_of_payment": "Credit Card"} if (code, prop) == ("Card", "Hotel") else None)
		self.assertTrue(request()["cross_tender"])
		self.assertEqual(self.r._payout_tender(self.folio, self.pe), "Card")

	def test_checkout_reserved_tenths_match_native_twenty_cent_draft(self):
		from decimal import Decimal

		self.native_refund("Card", "Credit Card", "Credit Card", currency="USD")
		self.folio.payments[0].amount = 0.30
		self.r.folio_balance.return_value = -0.30
		self.r.active_holds.return_value = {"ROW": Decimal("0.10")}
		sys.modules["kamra.payment_transfers"]._remaining_transferable = lambda *args: Decimal("0.30")
		self.pe.update(base_paid_amount=0.20, paid_amount=0.20)
		self.frappe.has_permission = lambda *args, **kwargs: True
		self.frappe.get_doc = lambda dt, *args, **kwargs: self.folio if dt == "Folio" else self.pe
		self.stub("refund_supervisors", return_value=[])
		sys.modules["kamra.authz"].update(ADMIN=(), act_as=Mock())
		with patch.dict(sys.modules, {
			"frappe.model.workflow": Row(get_transitions=lambda entry: [], has_approval_access=Mock()),
			"kamra.cashier": Row(till_state=lambda prop: {"open":False, "session":None}),
			"kamra.settings": Row(get_setting=lambda *args: 0),
			"kamra.masters": Row(default_mode_for_tender=Mock(), payment_tender_type=lambda m,p:m),
		}):
			block = self.r.checkout_blocks([{"kind": "folio", "folio": "F", "amount": 0.30}], ["F"])["F"]
		for label, value in [("folio", block["available"]), ("receipt", block["tenders"][0]["refundable"])]:
			with self.subTest(label=label):
				self.assertEqual(value, 0.20)
		request = self.r.request("F", "ROW", block["available"], "REF-OVER", idempotency_key="twenty-cents")
		self.assertEqual(request["payment_entry"], "PE")

	def test_hidden_drafts_reserve_credit_without_disclosing_details(self):
		self.native_refund("Card", "Credit Card", "MTN MoMo", destination="Mobile Money")()
		self.r.active_holds.return_value = {"ROW": 8}
		hidden = Row(self.pe, name="private", paid_amount=3, base_paid_amount=3)
		self.frappe.get_all = lambda dt, **kw: [self.pe, hidden] if dt == "Payment Entry" else []
		self.frappe.has_permission = lambda dt, perm, doc=None: not doc or doc.name != "private"
		self.frappe.get_doc = lambda dt, name: Row(name=name, has_permission=lambda perm: name != "private")
		self.stub("refund_supervisors", return_value=[])
		with patch.dict(sys.modules, {
			"frappe.model.workflow": Row(get_transitions=lambda entry: [], has_approval_access=Mock()),
			"kamra.cashier": Row(till_state=lambda prop: {"open":False, "session":None}),
			"kamra.authz": Row(ADMIN=(), act_as=Mock()),
			"kamra.settings": Row(get_setting=lambda *args: 0),
			"kamra.masters": Row(default_mode_for_tender=Mock(), payment_tender_type=lambda m,p:m),
		}):
			block = self.r.options(self.folio)
		self.assertEqual([p["name"] for p in block["pending_requests"]], ["PE"])
		self.assertEqual(block["pending_requests"][0]["destination_tender"], "Mobile Money")
		self.assertEqual(block["available"], 2)
		self.assertFalse(any(a["payment_entry"] == "private" for a in block["actions"]))

	def test_original_tender_replay(self):
		drafts = self.setup_request()
		args = ("F", "ROW", 5, "REF-OVER")
		first = self.r.request(*args, idempotency_key="key")
		second = self.r.request(*args, idempotency_key="key")
		self.assertEqual(first["payment_entry"], second["payment_entry"])
		self.assertTrue(second["idempotent_replay"])
		self.assertFalse(first["needs_approval"])
		self.assertEqual(
			(drafts["key"].payment_type, drafts["key"].owner, drafts["key"].mode_of_payment),
			("Pay", "desk", "Cash"),
		)

	def test_cross_tender_reason_and_approval(self):
		self.setup_request()
		with self.assertRaises(ValueError):
			self.r.request("F", "ROW", 5, "REF-OVER", destination_mode="Card", idempotency_key="key")
		result = self.r.request("F", "ROW", 5, "CLOSED", destination_mode="Card", idempotency_key="key")
		self.assertTrue(result["needs_approval"] and result["cross_tender"])

	def test_replayed_amount_must_match(self):
		self.setup_request()
		self.r.request("F", "ROW", 5, "REF-OVER", idempotency_key="key")
		with self.assertRaisesRegex(ValueError, "KMR-RFD-002"):
			self.r.request("F", "ROW", 8, "REF-OVER", idempotency_key="key")

	def test_agent_draft_requires_persisted_origin(self):
		self.setup_request()
		self.r.guard_request_pin.return_value = 1
		with self.assertRaisesRegex(ValueError, "agent origin"):
			self.r.request("F", "ROW", 5, "REF-OVER", idempotency_key="key")

	def test_native_readiness_requires_origin_field(self):
		self.frappe.get_meta = lambda dt: Row(has_field=lambda field: field != "kamra_agent_origin")
		with patch.dict(sys.modules, {"kamra.erp_bridge": Row(get_bridge_script=lambda method: Row(script="guest_refund"))}):
			self.assertFalse(self.r.native_ready())

	def test_locked_request_accepts_property_custom_company(self):
		self.stub("request_folio", return_value=self.folio)
		self.pe.update(payment_type="Pay", party_type="Customer", party="Guest", company="Co",
		               kamra_correction_key="key", kamra_correction_row="ROW", kamra_refund_destination="Cash")
		self.folio.customer = "Guest"
		self.db.get_value.side_effect = lambda dt, name, field, **kw: {
			("Payment Entry", "kamra_ref"): "F", ("Property", "custom_company"): "Co",
		}.get((dt, field))
		self.frappe.get_doc = lambda *args, **kw: self.pe
		self.frappe.get_cached_value = self.db.get_value
		with patch.dict(sys.modules, {"kamra.authz": Row(assert_property_access=lambda prop: None,
		        _property_company=lambda prop: self.db.get_value("Property", prop, "custom_company"))}):
			self.assertEqual(self.load_request("PE"), (self.pe, self.folio))

	def test_pending_request_survives_zero_projected_credit(self):
		self.stub("native_ready", return_value=True)
		self.frappe.get_all = Mock(return_value=["F"])
		self.frappe.get_doc = Mock(return_value=self.folio)
		self.stub("options", return_value=dict(due=5, available=0, pending_requests=[self.pe], actions=[]))
		with patch.dict(sys.modules, {"kamra.authz": Row(ADMIN=())}):
			block = self.r.checkout_blocks([], ["F"])["F"]
		self.assertEqual((block["due"], block["available"], block["pending_requests"]), (0, 0, [self.pe]))

	def test_cashier_slot_cannot_supply_l2_role_or_supervisor(self):
		self.pe.workflow_state = "Draft"
		self.frappe.get_all = Mock(return_value=["Night Auditor"])
		self.stub("approval_policy", return_value=(0, "Night Auditor"))
		self.frappe.get_roles = lambda user=None: ["Night Auditor"]
		verify = Mock(return_value="supervisor")
		with patch.dict(sys.modules, {"kamra.authz": Row(_doa_floor_script=lambda: None, act_as=lambda user: ExitStack(), verify_supervisor=verify)}):
			with self.assertRaisesRegex(PermissionError, "cashier"):
				self.r.approve("PE", "supervisor", "1234")
		verify.assert_not_called()

	def test_l2_roster_excludes_cashier_slot(self):
		self.frappe.get_all = Mock(return_value=["Night Auditor"])
		with patch.dict(sys.modules, {"kamra.authz": Row(_doa_floor_script=lambda: None, supervisors_for=Mock(return_value=[{"user":"cashier"}]))}):
			self.assertEqual(self.r.refund_supervisors("Hotel", "Night Auditor"), [])

	def test_self_approval(self):
		with self.assertRaises(PermissionError):
			self.r.approve("PE", "desk", "1234")

	def test_agent_never_approves_or_pays(self):
		self.frappe.get_roles = lambda user=None: ["Front Desk", "Kamra Agent"]
		for fn, args in [(self.r.approve, ("PE", "boss", "1234")), (self.r.payout, ("PE", "ref"))]:
			with self.assertRaises(PermissionError):
				fn(*args)

	def use_decision_log(self):
		# The native fixture has no site database. Keep decision evidence across
		# calls just as the transaction's audit log does on a live site.
		records = []
		def log_decision(kind, dt, name, prop, **kwargs):
			records.append(dict(action_type=kind, reference_doctype=dt, reference_name=name,
			                    property=prop, actor=self.user.user, **kwargs))
		def lookup(dt, filters, field="name", **kwargs):
			if dt != "Agent Action Log":
				return "Open"
			for row in reversed(records):
				if all(row.get(k) == v for k, v in filters.items()):
					if kwargs.get("as_dict"):
						return Row({key: row.get(key) for key in field})
					return row.get(field)
			return None
		self.db.get_value.side_effect = lookup
		self.stack.enter_context(patch.dict(sys.modules, {"kamra.savings": Row(log_action=log_decision)}))

	def test_cashier_can_replay_only_the_matching_supervisor_decision(self):
		self.pe.workflow_state = "Draft"
		self.stub("approval_policy", return_value=(0, "Finance"))
		verify = Mock(return_value="supervisor")
		self.frappe.get_roles = lambda user=None: ["Finance"] if user == "supervisor" else ["Front Desk"]

		@contextmanager
		def act_as(user):
			with patch.dict(self.user, user=user):
				yield

		def approve_workflow(pe, action):
			self.assertEqual((self.user.user, action), ("supervisor", "Approve Refund"))
			pe.modified_by = self.user.user
			pe.workflow_state = "Refund Approved"
			pe.custom_refund_approved_amount = pe.base_paid_amount
			return pe

		self.stack.enter_context(
			patch.dict(sys.modules, {"kamra.authz": Row(_doa_floor_script=lambda: None, act_as=act_as, verify_supervisor=verify)})
		)
		self.use_decision_log()
		apply = self.stub("workflow", side_effect=approve_workflow)
		result = self.r.approve("PE", "supervisor", "1234")
		self.assertEqual(self.r.approve("PE", "supervisor", "1234"), result)
		self.user.user = "other cashier"
		with self.assertRaises(PermissionError):
			self.r.approve("PE", "supervisor", "1234")
		self.user.user = "desk"
		with self.assertRaises(PermissionError):
			self.r.approve("PE", "different supervisor", "1234")
		apply.assert_called_once()
		verify.assert_called_once_with(
			"Hotel", "supervisor", "1234", roles=("Finance",), requester="desk",
			role_field="front_desk_refund_approver_role", max_amount_field=None, amount=5,
			document_owner="desk", reference_doctype="Payment Entry", reference_name="PE",
		)
		self.assertEqual(result["approved_amount"], 5)
		self.assertEqual(self.user.user, "desk")

	def test_token_session_cannot_pay(self):
		self.frappe.get_request_header = lambda key: "token"
		with self.assertRaises(PermissionError):
			self.r.payout("PE", "ref")

	def test_closed_till_precedes_submit(self):
		self.stub("cash_session", return_value=(True, None))
		workflow = self.stub("submit_payment")
		with self.assertRaisesRegex(ValueError, "KMR-RFD-003"):
			self.r.payout("PE", "ref")
		workflow.assert_not_called()

	def test_cash_payout_and_retry(self):
		self.stub("cash_session", return_value=(True, "Till"))

		def submit(*_):
			self.pe.docstatus = 1
			return self.pe

		workflow = self.stub("submit_payment", side_effect=submit)
		till = Mock()
		self.pe.paid_from_account_currency = "USD"
		self.stack.enter_context(
			patch.dict(
				sys.modules,
				{
					"kamra.cashier": Row(record_cashier_txn=till),
					"kamra.ledger": Row(home_currency=lambda prop: "USD"),
				},
			)
		)
		self.stub("folio_balance", return_value=0)
		self.r.payout("PE", "ref")
		self.assertTrue(self.r.payout("PE", "ref")["already_submitted"])
		workflow.assert_called_once()
		till.assert_called_once_with(
			"Hotel",
			"Refund",
			"Cash",
			-5,
			folio="F",
			reference="PE",
			session="Till",
			currency="USD",
			tender_validated=True,
			fx_amount=None,
		)
		self.db.commit.assert_not_called()

	def test_till_failure_rolls_back_submitted_workflow(self):
		self.stub("cash_session", return_value=(True, "Till"))
		self.stub("submit_payment", return_value=self.pe)
		self.stub("record_payout", side_effect=ValueError("till write failed"))
		with self.assertRaisesRegex(ValueError, "till write failed"):
			self.r.payout("PE", "ref")
		self.db.rollback.assert_called_once_with(save_point="kamra_refund_payout")

	def test_owner_can_withdraw_currency_mismatched_draft_and_release_hold(self):
		active_holds = self.r.active_holds
		self.native_refund("Card", "Credit Card", "Credit Card", currency="USD")
		self.pe.update(paid_from_account_currency="", paid_to_account_currency="EUR")
		pending = [self.pe]
		self.db.get_values.side_effect = lambda *args, **kw: list(pending)
		self.frappe.delete_doc = Mock(side_effect=lambda *args, **kw: pending.clear())
		self.folio.add_comment = Mock()

		with self.assertRaisesRegex(PermissionError, "currency differs"):
			self.r.payout("PE", "ref")
		self.user.user = "another-cashier"
		with self.assertRaises(PermissionError):
			self.r.withdraw("PE")
		self.user.user = self.pe.owner
		self.pe.company = "Other company"
		with self.assertRaises(PermissionError):
			self.r.withdraw("PE")
		self.pe.company = "Co"
		self.frappe.delete_doc.assert_not_called()
		self.assertEqual(active_holds("F", "USD"), {"ROW": 5})
		self.assertTrue(self.r.withdraw("PE")["ok"])
		self.assertEqual(active_holds("F", "USD"), {})
		self.folio.add_comment.assert_called_once()

	def test_legacy_approved_withdrawal_releases_hold_and_retains_history(self):
		self.pe.kamra_correction_row = "ROW"
		self.folio.add_comment = Mock()
		self.frappe.delete_doc = Mock()
		self.db.get_values.side_effect = lambda dt, filters, *args, **kw: (
			[self.pe] if self.pe.workflow_state in filters["workflow_state"][1] else [])
		edge = Row(action="Reject", next_state="Rejected")
		self.stack.enter_context(patch.dict(sys.modules, {"frappe.model.workflow": Row(
			get_transitions=lambda entry: [edge], has_approval_access=lambda user, entry, transition: True)}))
		def reject(pe, action):
			self.assertEqual(action, "Reject")
			pe.workflow_state = "Rejected"
			return pe
		transition = self.stub("workflow", side_effect=reject)
		self.assertEqual(self.r.active_holds("F", "UGX"), {"ROW": 5})
		self.user.user = "another-cashier"
		with self.assertRaises(PermissionError):
			self.r.withdraw("PE")
		self.user.user = self.pe.owner
		self.pe.kamra_refund_destination = "Cash"
		with self.assertRaises(ValueError):
			self.r.withdraw("PE")
		transition.assert_not_called()
		self.pe.kamra_refund_destination = None
		self.assertTrue(self.r.withdraw("PE", "Replace earlier request")["ok"])
		self.assertEqual(self.r.active_holds("F", "UGX"), {})
		self.assertEqual((self.pe.workflow_state, self.pe.custom_refund_approved_amount), ("Rejected", 5))
		self.frappe.delete_doc.assert_not_called()
		self.folio.add_comment.assert_called_once()

	def test_withdraw_removes_reserved_draft(self):
		self.pe.workflow_state = "Draft"
		self.pe.kamra_correction_row = "ROW"
		pending = [self.pe]
		self.db.get_values.side_effect = lambda *args, **kw: list(pending)
		self.frappe.delete_doc = Mock(side_effect=lambda *args, **kw: pending.clear())
		self.assertEqual(self.r.active_holds("F", "USD"), {"ROW": 5})
		self.folio.add_comment = Mock()
		self.r.withdraw("PE")
		self.assertEqual(self.r.active_holds("F", "USD"), {})

class PendingRefundTests(unittest.TestCase):
	def setUp(self):
		self.fixture = RefundRouting()
		self.fixture.setUp()
		self.addCleanup(self.fixture.stack.close)
		self.r = self.fixture.r

		self.fixture.use_decision_log()

	def test_only_full_governed_credit_allows_checkout(self):
		from decimal import Decimal
		for enabled, amount, expected in ((1, 5, True), (1, 4, False), (0, 5, False)):
			with self.subTest(enabled=enabled, amount=amount):
				self.assertEqual(self.r.covered_credit(enabled, Decimal(5), {"row": Decimal(amount)}) == 5, expected)

	def test_sla_uses_exact_elapsed_hours(self):
		from datetime import datetime, timedelta
		now = datetime(2026, 12, 9, 15)
		for age, expected in ((47, False), (48, False), (49, True)):
			self.assertEqual(self.r.refund_overdue(now - timedelta(hours=age), now, 48), expected)

	def test_independent_l3_release_and_reject(self):
		f = self.fixture
		f.pe.workflow_state = "Pending Approval"
		f.pe.kamra_refund_destination = "Cash"
		f.stub("check_reserved_credit")
		f.user.user = "finance"
		edges = [Row(action="Release", next_state="Submitted"), Row(action="Reject", next_state="Rejected")]
		with patch.dict(sys.modules, {"frappe.model.workflow": Row(get_transitions=lambda pe: edges,
				has_approval_access=lambda *args: True)}):
			for action in ("Release", "Reject"):
				with patch.object(self.r, "workflow", return_value=f.pe) as apply:
					self.r.decide_refund("PE", action)
					apply.assert_called_once_with(f.pe, action)
			f.user.user = f.pe.owner
			with self.assertRaises(PermissionError):
				self.r.decide_refund("PE", "Release")

	def test_inbox_excludes_owner_and_l1(self):
		f = self.fixture
		f.pe.workflow_state = "Draft"
		f.pe.kamra_refund_destination = "Cash"
		with patch.object(self.r, "within_limit", return_value=True):
			self.assertFalse(self.r.governed_pending(f.pe, f.folio))
		with patch.object(self.r, "within_limit", return_value=False):
			self.assertTrue(self.r.governed_pending(f.pe, f.folio))
			self.assertFalse(self.r.inbox_actions(f.pe, f.folio))

	def test_pms_lists_only_independent_permitted_l2_requests(self):
		f = self.fixture
		f.user.user = "supervisor"
		f.pe.update(workflow_state="Draft", kamra_refund_destination="Cash", has_permission=lambda perm: True)
		f.folio.has_permission = lambda perm: True
		f.frappe.get_doc = lambda dt, name: f.pe if dt == "Payment Entry" else f.folio
		f.stub("pending_entries", return_value=[f.pe])
		f.stub("approval_policy", return_value=(0, "Finance"))
		f.stub("refund_supervisors", return_value=[{"user": "supervisor"}])
		edge = Row(action="Approve Refund", next_state="Refund Approved")
		with patch.dict(sys.modules, {"frappe.model.workflow": Row(get_transitions=lambda pe: [edge],
				has_approval_access=lambda *args: True)}):
			card, = self.r.approvals("Hotel")
			self.assertEqual(card["name"], "PE")
			self.assertIn("Approve Refund", card["actions"])
			f.user.user = f.pe.owner
			self.assertFalse(self.r.approvals("Hotel"))

	def test_matching_decision_replay_is_read_only(self):
		f = self.fixture
		f.user.user = "finance"
		f.pe.update(workflow_state="Pending Approval", kamra_refund_destination="Cash")
		edge = Row(action="Reject", next_state="Rejected")
		def reject(pe, action):
			pe.workflow_state = "Rejected"
			pe.modified_by = f.user.user
			return pe
		apply = f.stub("workflow", side_effect=reject)
		with patch.dict(sys.modules, {"frappe.model.workflow": Row(
			get_transitions=lambda pe: [edge] if pe.workflow_state == "Pending Approval" else [],
			has_approval_access=lambda *args: True)}):
			first = self.r.decide_refund("PE", "Reject")
			self.assertEqual(self.r.decide_refund("PE", "Reject"), first)
			with self.assertRaises(PermissionError):
				self.r.decide_refund("PE", "Release")
			f.user.user = "other"
			with self.assertRaises(PermissionError):
				self.r.decide_refund("PE", "Reject")
		apply.assert_called_once()
