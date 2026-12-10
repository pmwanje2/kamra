"""Credit creation must take the approvals path even below the amount threshold."""
import sys
import unittest
from unittest.mock import patch

from kamra.tests import test_p53_doa_floor_pin as floor


class AllowanceCreditGuard(unittest.TestCase):
	def setUp(self):
		self.site = floor._base_site(user="gm@alpha.ug")
		self.api, modules, self.posted, *_ = floor.TestP53AllowanceConvergence()._build_api_env(self.site)
		modules["kamra.settings"].get_setting = lambda prop, key, default=None: {
			"allowance_approval": "Hotel Admin or Finance",
			"allowance_approval_above": 100000,
		}.get(key, default)
		modules["kamra.authz"].doa_floor_bridge_active = lambda: False
		self.modules = modules
		self.enterContext(patch.dict(sys.modules, modules))

	def post(self, balance, amount):
		self.site.tables["Folio"][0]["balance"] = balance
		return self.api["post_allowance"]("FOL-001", amount, reason="Guest recovery")

	def assert_pending(self, balance, amount):
		result = self.post(balance, amount)
		self.assertEqual(self.posted, [], f"Unexpected immediate credit taking {balance} to {balance - amount}")
		self.assertTrue(result["pending"])
		self.assertEqual(result["code"], "KMR-ALW-010")
		self.assertEqual((result["balance_now"], result["balance_after"]), (balance, balance - amount))
		return result["request"]

	def test_pending_retry_returns_the_original_request(self):
		self.site.tables["Folio"][0]["balance"] = 0
		params = dict(reason="Recovery", idempotency_key="submission-one")
		first = self.api["post_allowance"]("FOL-001", 20, **params)
		second = self.api["post_allowance"]("FOL-001", 20, **params)
		self.assertEqual(first, second)
		self.assertEqual(len(self.site.tables["Allowance Request"]), 1)

	def test_room_107(self):
		self.assert_pending(-54, 54)

	def test_new_credit(self):
		self.assert_pending(100, 200)

	def test_positive_remainder(self):
		self.assertFalse(self.post(100, 50).get("pending"))
		self.assertEqual([row["amount"] for row in self.posted], [50])

	def test_four_eyes(self):
		request = self.assert_pending(100, 200)
		with self.assertRaisesRegex(self.site.PermissionError, "own allowance"):
			self.api["decide_allowance"](request)
		self.assertFalse(self.posted)
		self.site.set_user("finance@alpha.ug")
		self.api["decide_allowance"](request)
		self.assertEqual([(r["amount"], r["approver"]) for r in self.posted], [(200, "finance@alpha.ug")])

	def test_decision_locks_folio_before_allowance_request(self):
		request = self.assert_pending(0, 20)
		self.site.set_user("finance@alpha.ug")
		frappe_module = self.modules["frappe"]
		with patch.object(frappe_module, "get_doc", wraps=frappe_module.get_doc) as reads:
			self.api["decide_allowance"](request)
		locked = [call.args[:2] for call in reads.call_args_list if call.kwargs.get("for_update")]
		self.assertEqual(locked[:2], [("Folio", "FOL-001"), ("Allowance Request", request)])

	def test_agent_preview(self):
		self.modules["kamra.credit"]._is_agent = lambda: True
		self.assert_pending(-54, 54)


# Exercise the real folio and ledger writer when running inside Bench.
try:
	import frappe
except ModuleNotFoundError:
	frappe = None

if frappe is not None:
	from kamra import api
	from kamra.tests import audit_fixtures as fixtures
	from kamra.tests import test_billing_approvals_split as billing

	class Room107LedgerTest(fixtures.AuditTestCase):
		def setUp(self):
			super().setUp()
			prop = fixtures.PROP_A
			self.at(fixtures.TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
			fixtures.make_property(prop, business_date=fixtures.TODAY, country="Uganda", currency="UGX")
			billing.set_setting(prop, "use_cashier_tills", 0)
			billing.set_setting(prop, "allowance_approval", "Hotel Admin")
			billing.set_setting(prop, "allowance_approval_above", 100000)
			rt = fixtures.make_room_type(prop, "STD", base_price=1000)
			room = fixtures.make_room(prop, rt, "107")
			stay = fixtures.make_reservation(prop, rt, fixtures.d(-1), fixtures.d(1), status="Checked In", room=room)
			self.folio = fixtures.guest_folio(stay.name)
			fixtures.ensure_user(billing.DESK, ["Front Desk"])
			fixtures.ensure_user(billing.GM, ["Hotel Admin"])
			billing.set_pin(billing.GM, "2468")

		def post_paid_charge(self, folio, amount):
			api.add_folio_charge(folio, "Misc", "Earned service", amount, gst_rate=0)
			api.add_folio_payment(folio, "Card", amount, reference="Paid service")

		def test_card_overpayment_waits_for_a_distinct_manager(self):
			folio = self.folio
			self.post_paid_charge(folio, 54)
			api.add_folio_payment(folio, "Card", 54, reference="Card receipt 107")
			self.assertEqual(billing.bal(folio), -54)
			frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
			result = api.post_allowance(folio, 54, "Card discrepancy")
			self.assertEqual(billing.bal(folio), -54)
			self.assertTrue(result["pending"])
			self.assertEqual(result["code"], "KMR-ALW-010")
			frappe.set_user(billing.GM)  # nosemgrep: frappe-setuser -- test fixture
			api.decide_allowance(result["request"], approve=1, pin="2468")
			self.assertEqual(billing.bal(folio), -108)
			self.assertEqual(billing.ledger_net(folio), -108)

		def test_tax_reversal_requires_approval_before_posting(self):
			folio = self.folio
			api.add_folio_charge(folio, "Laundry", "Laundry", 105, gst_rate=0)
			frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
			result = api.post_allowance(folio, 100, "Service recovery", gst_rate=10)
			self.assertEqual(billing.bal(folio), 105)
			preview = api.preview_allowance(folio, 100, gst_rate=10)
			self.assertEqual((preview["balance_now"], preview["balance_after"]), (105, -5))
			self.assertTrue(result["pending"])
			self.assertEqual((result["code"], result["balance_after"]), ("KMR-ALW-010", -5))
			frappe.set_user(billing.GM)  # nosemgrep: frappe-setuser -- test fixture
			api.decide_allowance(result["request"], approve=1, pin="2468")
			self.assertEqual(billing.bal(folio), -5)
			self.assertEqual(billing.ledger_net(folio), -5)

		def test_preview_rounds_the_new_document_total(self):
			# Before the matching payment of 10, 92.6 rounds to 93. After
			# the allowance of 82.4, 10.2 rounds to 10 and the bill is paid.
			folio = self.folio
			self.post_paid_charge(folio, 10)
			api.add_folio_charge(folio, "Laundry", "Laundry", 70, gst_rate=18)
			self.assertEqual(billing.bal(folio), 83)
			preview = api.preview_allowance(folio, 80, gst_rate=3)
			self.assertEqual(preview["balance_after"], 0)
			api.post_allowance(folio, 80, "Correction", gst_rate=3)
			self.assertEqual(billing.bal(folio), 0)

		def test_delayed_retry_returns_manager_decision(self):
			billing.set_setting(fixtures.PROP_A, "allowance_approval_above", 1)
			api.add_folio_charge(self.folio, "Room", "Room night", 100, gst_rate=0)
			for approve, status in ((1, "Approved"), (0, "Rejected")):
				params = dict(reason="Recovery", idempotency_key=f"submission-{approve}")
				for post in (api.post_allowance, api.post_discount):
					with self.subTest(status=status, endpoint=post.__name__):
						frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
						response = post(self.folio, 10, **params)
						first = response.get("results", [response])[0]
						self.assertTrue(first["pending"])
						frappe.set_user(billing.GM)  # nosemgrep: frappe-setuser -- test fixture
						decision = api.decide_allowance(first["request"], approve=approve, pin="2468", note="Reviewed")
						frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
						count = frappe.db.count("Allowance Request", {"folio": self.folio})
						before = billing.bal(self.folio)
						replay = post(self.folio, 10, **params)
						self.assertEqual(frappe.db.count("Allowance Request", {"folio": self.folio}), count)
						self.assertEqual(billing.bal(self.folio), before)
						self.assertFalse(replay["pending"])
						result = replay.get("results", [replay])[0]
						self.assertEqual(result["request"], first["request"])
						self.assertEqual(result["status"], status)
						self.assertEqual(result.get("serial"), decision.get("serial"))

		def test_new_closed_folio_refuses_credit(self):
			for kind in ("Allowance", "Discount"):
				with self.subTest(kind=kind):
					doc = frappe.get_doc({
						"doctype": "Folio", "property": fixtures.PROP_A, "status": "Closed",
						"payments": [{"payment_kind": "Payment", "mode": "Cash", "amount": 10,
						              "posting_date": fixtures.TODAY}],
						"charges": [{"charge_type": "Misc", "description": "Earned service", "qty": 1,
						             "rate": 10, "amount": 10, "posting_date": fixtures.TODAY},
						            {"charge_type": kind, "description": "Adjustment", "qty": 1,
						             "rate": -10, "amount": -10, "posting_date": fixtures.TODAY}],
					})
					with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-010"):
						doc.insert()

		def test_immediate_post_retries_keep_vouchers_and_balance(self):
			api.add_folio_charge(self.folio, "Room", "First night", 100, gst_rate=0)
			api.add_folio_charge(self.folio, "Room", "Second night", 100, gst_rate=18)
			for post, expected_lines in ((api.post_allowance, 1), (api.post_discount, 2)):
				with self.subTest(endpoint=post.__name__):
					params = dict(reason="Recovery", idempotency_key="same-key-across-endpoints")
					first = post(self.folio, 10, **params)
					self.assertFalse(first.get("pending"))
					serials = [r["serial"] for r in first.get("results", [first])]
					self.assertEqual(len(set(serials)), expected_lines)
					count = frappe.db.count("Allowance Request", {"folio": self.folio})
					balance = billing.bal(self.folio)
					replay = post(self.folio, 10, **params)
					self.assertEqual([r["serial"] for r in replay.get("results", [replay])], serials)
					self.assertEqual(frappe.db.count("Allowance Request", {"folio": self.folio}), count)
					self.assertEqual(billing.bal(self.folio), balance)
					for serial in serials:
						self.assertEqual(frappe.db.get_value("Allowance Request", {"serial": serial},
						                                     "idempotency_key"), params["idempotency_key"])

		def test_pending_replay_projects_stored_amount_and_tax(self):
			api.add_folio_charge(self.folio, "Misc", "Stay charge", 100, gst_rate=0)
			self.post_paid_charge(self.folio, 100)
			self.assertEqual(billing.bal(self.folio), 100)
			params = dict(reason="Recovery", idempotency_key="stored-impact")
			first = api.post_allowance(self.folio, 200, gst_rate=10, **params)
			self.assertTrue(first["pending"])
			api.add_folio_charge(self.folio, "Misc", "Extra charge", 20, gst_rate=0)
			replay = api.post_allowance(self.folio, 5, gst_rate=0, **params)
			self.assertEqual(replay["request"], first["request"])
			self.assertEqual((replay["balance_now"], replay["balance_after"]), (120, -100))
			self.assertEqual(replay["code"], "KMR-ALW-010")
			self.assertEqual(frappe.db.count("Allowance Request", {"folio": self.folio}), 1)

		def test_pending_discount_retry_after_payment(self):
			billing.set_setting(fixtures.PROP_A, "allowance_approval_above", 1)
			api.add_folio_charge(self.folio, "Room", "Room night", 500, gst_rate=0)
			frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
			params = dict(kind="Amount", reason="Recovery", idempotency_key="discount-after-payment")
			first = api.post_discount(self.folio, 20, **params)["results"][0]
			self.assertTrue(first["pending"])
			self.assertEqual((first["balance_now"], first["balance_after"]), (500, 480))
			self.assertNotIn("code", first)

			api.add_folio_payment(self.folio, "Card", 500, reference="Settled by card")
			replay = api.post_discount(self.folio, 5, **params)["results"][0]
			self.assertEqual((replay["balance_now"], replay["balance_after"]), (0, -20))
			self.assertEqual(replay["code"], "KMR-ALW-010")
			self.assertTrue(replay["pending"])
			self.assertEqual(replay["request"], first["request"])
			self.assertEqual(replay.get("serial"), first.get("serial"))
			self.assertEqual(frappe.db.count("Allowance Request", {"folio": self.folio}), 1)
			self.assertEqual(billing.bal(self.folio), 0)

		def test_booking_voucher_cannot_be_increased_on_the_folio(self):
			prop = fixtures.PROP_A
			rt = fixtures.make_room_type(prop, "VCH", base_price=1000)
			room = fixtures.make_room(prop, rt, "108")
			voucher = frappe.get_doc(dict(doctype="Discount Voucher", property=prop,
			                              voucher_code="BOOK20", discount_type="Amount", value=20)).insert()
			stay = fixtures.make_reservation(prop, rt, fixtures.d(0), fixtures.d(1), status="Checked In",
			                                 room=room, voucher=voucher.name)
			doc = frappe.get_doc("Folio", fixtures.guest_folio(stay.name))
			discount, = [row for row in doc.charges if row.charge_type == "Discount"]
			self.assertEqual(stay.status, "Checked In")
			self.assertEqual([row.charge_type for row in doc.charges], ["Discount"])
			self.assertLess(doc.balance, 0)
			discount.rate = discount.amount = discount.amount - 10
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
				doc.save()

			# With earned principal available, increasing the discount still
			# deepens an existing credit and requires a distinct approver.
			self.post_paid_charge(doc.name, 100)
			doc.reload()
			discount, = [row for row in doc.charges if row.charge_type == "Discount"]
			discount.rate = discount.amount = discount.amount - 10
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-010"):
				doc.save()
