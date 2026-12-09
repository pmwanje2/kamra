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

		def test_card_overpayment_waits_for_a_distinct_manager(self):
			folio = self.folio
			api.add_folio_payment(folio, "Card", 54, reference="Card receipt 107")
			self.assertEqual(billing.bal(folio), -54)
			frappe.set_user(billing.DESK)  # nosemgrep: frappe-setuser -- test fixture
			result = api.post_allowance(folio, 54, "Card discrepancy")
			self.assertEqual(billing.bal(folio), -54)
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
			# UGX 82.6 rounds to 83. Subtracting a separately rounded 82.4
			# would leave 1. The updated raw total of 0.2 rounds to zero.
			folio = self.folio
			api.add_folio_charge(folio, "Laundry", "Laundry", 70, gst_rate=18)
			self.assertEqual(billing.bal(folio), 83)
			preview = api.preview_allowance(folio, 80, gst_rate=3)
			self.assertEqual(preview["balance_after"], 0)
			api.post_allowance(folio, 80, "Correction", gst_rate=3)
			self.assertEqual(billing.bal(folio), 0)
