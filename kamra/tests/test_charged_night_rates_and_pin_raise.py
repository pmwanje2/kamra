"""Governed adjustment of charged walk-in nights and desk raise sign-off."""
from decimal import Decimal
from unittest.mock import patch

import frappe

from kamra import api, folio
from kamra.tests import test_agreed_rate as fixtures
from kamra.tests.audit_fixtures import PROP_A, AuditTestCase, charges, d, ensure_user, make_reservation


class GovernedRateTest(AuditTestCase):
	properties = (PROP_A,)
	as_user = fixtures.AgreedRateTestCase.as_user
	as_agent = fixtures.AgreedRateTestCase.as_agent

	def setUp(self):
		super().setUp()
		from kamra.tests.audit_fixtures import TODAY, make_property, make_room, make_room_type
		self.at(TODAY, "kamra.business_date", "kamra.folio", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY, currency="USD")
		rt = make_room_type(PROP_A, "K4", base_price=99)
		self.res = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                            room=make_room(PROP_A, rt, "107"), auto_price=1)
		folio.post_room_night(self.res, d(-1))
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 0)
		for user, role in [(fixtures.DESK, "Front Desk"), (fixtures.GM, "Hotel Admin"),
		                   (fixtures.REVENUE, "Revenue Manager"), (fixtures.SELF, "Finance")]:
			ensure_user(user, [role])
			frappe.db.delete("Cashier PIN", {"name": user})
			frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": "4321"}).insert(ignore_permissions=True)
		fixtures.set_setting(PROP_A, "charged_night_rate_change", "Post the difference today")

	def apply(self, rate, approver=None):
		return self.as_user(fixtures.DESK, api.set_agreed_rate, self.res.name, rate, "RATE-PROMO",
		                    confirm_price=1, supervisor=approver, pin="4321" if approver else None)

	def test_signed_differences(self):
		pv = self.as_user(fixtures.DESK, api.rate_override_preview, self.res.name, 105)
		night, = pv["charged_nights"]["nights"]
		self.assertEqual((night["charged"], night["new"], night["delta"], night["action"]),
		                 (99, 105, 6, "adjust_today"))
		self.apply(105, fixtures.REVENUE)
		self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 95, "RATE-PROMO", confirm_price=1)
		rows = charges(self.res.name, "Rate Adjustment")
		self.assertEqual(sorted(r.amount for r in rows), [-10, 6])
		for r in rows:
			self.assertEqual((str(r.posting_date), str(r.stay_date)), (d(0), d(-1)))
			self.assertIn("RATE-PROMO", r.description)
			fields = frappe.db.get_value("Folio Charge", {"parent": r.parent, "description": r.description},
			                             ["auto_posted", "transaction_code"])
			self.assertEqual(tuple(fields), (1, "1010"))
		self.assertIn(fixtures.REVENUE, next(r.description for r in rows if r.amount > 0))
		self.assertEqual(charges(self.res.name, "Room")[0].amount, 99)

	def test_fx_difference_posts_once_on_a_hand_priced_stay(self):
		from kamra.tests.audit_fixtures import TODAY, make_property, make_room, make_room_type
		make_property(PROP_A, business_date=TODAY, currency="UGX")
		fx = Decimal("4199")
		rt = make_room_type(PROP_A, "K4FX", base_price=99 * int(fx))
		stay = make_reservation(PROP_A, rt, d(-1), d(1), status="Checked In",
		                        room=make_room(PROP_A, rt, "108"), auto_price=1)
		folio.post_room_night(stay, d(-1))
		frappe.db.set_value("Reservation", stay.name, "auto_price", 0)
		with patch("kamra.fixed_rate.posting_terms", return_value=(fx, TODAY, "Test")):
			for choice in ("keep", "post_difference", "post_difference"):
				self.as_user(fixtures.GM, api.set_agreed_rate, stay.name, 105, "RATE-PROMO",
				             confirm_price=1, override_currency="USD", charged_nights=choice)
				lines = charges(stay.name, "Rate Adjustment")
				self.assertEqual([r.amount for r in lines], [] if choice == "keep" else [25194])

	def test_keep(self):
		fixtures.set_setting(PROP_A, "charged_night_rate_change", "Keep charged nights")
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 1)
		self.apply(105, fixtures.GM)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))
		log = frappe.db.get_value("Agent Action Log", {"reference_name": self.res.name, "action_type": "rate_override"},
		                          ["approver", "rationale"], as_dict=True)
		self.assertEqual(log.approver, fixtures.GM)
		self.assertIn("RATE-PROMO", log.rationale)

	def test_auto_priced_and_manual_without_locked_rows(self):
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 1)
		self.apply(105, fixtures.GM)
		self.assertEqual([r.amount for r in charges(self.res.name, "Rate Adjustment")], [6])
		frappe.db.set_value("Reservation", self.res.name, "auto_price", 0)
		frappe.db.delete("Reservation Night Rate", {"parent": self.res.name})
		self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 95, "RATE-PROMO", confirm_price=1)
		self.assertEqual(sorted(r.amount for r in charges(self.res.name, "Rate Adjustment")), [-10, 6])

	def test_posting_requires_rate_change_reason(self):
		fixtures.set_setting(PROP_A, "agreed_rate_reason_categories", "Rate Change\nAdjust")
		with self.assertRaises(frappe.ValidationError):
			self.as_user(fixtures.GM, api.set_agreed_rate, self.res.name, 105, "ADJ-RATE", confirm_price=1)
		self.assertFalse(charges(self.res.name, "Rate Adjustment"))

	def test_missing_approval(self):
		with self.assertRaisesRegex(frappe.PermissionError, "KMR-RATE-001"):
			self.apply(105)

	def test_wrong_approver(self):
		for user in [fixtures.DESK, fixtures.SELF]:
			with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
				self.apply(105, user)

	def test_background_session_cannot_approve_raise(self):
		with patch.dict(frappe.flags, in_job=True), self.assertRaises(frappe.PermissionError):
			self.apply(105, fixtures.GM)

	def test_agent_cannot_raise(self):
		for credentials in [{}, {"supervisor": fixtures.GM, "pin": "4321"}]:
			with self.subTest(credentials=bool(credentials)), self.assertRaises(frappe.PermissionError):
				self.as_agent(fixtures.DESK, api.set_agreed_rate, self.res.name, 105, "RATE-PROMO",
				              confirm_price=1, **credentials)
