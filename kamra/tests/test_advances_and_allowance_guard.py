"""Earned allowance limits and migrated guest advances on live folios."""
from unittest.mock import patch

import frappe

from kamra import api, golive
from kamra.tests.audit_fixtures import (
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
from kamra.tests.test_billing_approvals_split import set_setting


class TestGuestAdvances(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at()
		make_property(PROP_A, business_date=TODAY)
		set_setting(PROP_A, "use_cashier_tills", 0)
		set_setting(PROP_A, "allowance_approval", "Off")
		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "201")
		self.stay = make_reservation(PROP_A, rt, TODAY, d(3), status="Checked In", room=room)
		self.folio = guest_folio(self.stay.name)

	def charges(self):
		for date in (TODAY, d(1)):
			api.add_folio_charge(self.folio, "Laundry", "Laundry", 100, gst_rate=0)
			name = frappe.get_doc("Folio", self.folio).charges[-1].name
			frappe.db.set_value("Folio Charge", name, "stay_date", date)

	def test_future_service_cannot_be_written_off_even_at_zero_balance(self):
		self.charges()
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
			api.post_allowance(self.folio, 200, "Guest recovery")

	def test_total_active_allowances_can_equal_earned_amount(self):
		self.charges()
		api.post_allowance(self.folio, 100, "Guest recovery")
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
			api.post_allowance(self.folio, 1, "Guest recovery")

	def evidence(self):
		from frappe.utils.file_manager import save_file
		return save_file("receipt.txt", frappe.generate_hash().encode(), "Reservation", self.stay.name, is_private=1)

	def deposit_csv(self, amounts, evidence):
		return "Type,Reservation,Amount,Mode,Evidence\n" + "".join(
			f"Deposit,{self.stay.name},{amount},Prior-system advance,{evidence}\n" for amount in amounts
		)

	def test_tax_change_cannot_hide_a_larger_principal(self):
		make_property(PROP_A, business_date=TODAY, currency="UGX")
		api.add_folio_charge(self.folio, "Laundry", "Laundry", 100, gst_rate=18)
		api.post_allowance(self.folio, 100, "Recovery", gst_rate=18)
		doc = frappe.get_doc("Folio", self.folio)
		row = next(row for row in doc.charges if row.charge_type == "Allowance")
		row.amount = row.rate = -110
		row.gst_rate = 0
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
			doc.save()

	def test_opening_transaction_code_cannot_fund_allowance(self):
		from kamra.ledger import code_for_charge_type
		api.add_folio_charge(self.folio, "Misc", "Carried over", 100, gst_rate=0)
		row = frappe.get_doc("Folio", self.folio).charges[-1]
		frappe.db.set_value("Folio Charge", row.name, "transaction_code", code_for_charge_type("Opening Balance"))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-ALW-011"):
			api.post_allowance(self.folio, 100, "Recovery")

	def test_kwd_deposit_keeps_each_fils(self):
		make_property(PROP_A, business_date=TODAY, currency="KWD")
		evidence = self.evidence().file_url
		for amount in ("1.234", "0.001"):
			with self.subTest(amount=amount):
				result = golive.preview_opening(PROP_A, self.deposit_csv([amount], evidence))
				self.assertEqual(result["sample"][0]["amount"], float(amount))
		result = golive.run_opening(PROP_A, self.deposit_csv(["1.234", "0.001"], evidence))
		self.assertEqual(result["errors"], [])
		self.assertEqual(result["totals"]["deposit"], 1.235)
		self.assertEqual(frappe.get_doc("Folio", self.folio).payments[-1].amount, 1.235)

	def test_ugx_subunit_cannot_post_zero(self):
		make_property(PROP_A, business_date=TODAY, currency="UGX")
		csv = self.deposit_csv(["0.01"], self.evidence().name)
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)
		self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)

	def test_exponent_is_not_a_decimal_deposit(self):
		csv = self.deposit_csv(["1e3"], self.evidence().name)
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)
		self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)

	def test_invalid_sibling_prevents_partial_post_and_allows_retry(self):
		file = self.evidence()
		csv = self.deposit_csv(["25", "unreadable"], file.name)
		self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)
		result = golive.run_opening(PROP_A, self.deposit_csv(["25", "5"], file.name))
		self.assertEqual((result["posted"]["deposit"], result["totals"]["deposit"]), (1, 30))

	def test_evidence_must_be_an_accessible_file(self):
		csv = self.deposit_csv(["25"], "unverified-text")
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)
		self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)

	def test_evidence_from_another_readable_stay_is_ineligible(self):
		from frappe.utils.file_manager import save_file
		room = make_room(PROP_A, self.stay.room_type, "202")
		other = make_reservation(PROP_A, self.stay.room_type, TODAY, d(3), status="Checked In", room=room)
		self.assertTrue(other.has_permission("read"))
		self.assertTrue(self.stay.has_permission("read"))
		for doctype, name in (("Reservation", other.name), ("Folio", guest_folio(other.name))):
			with self.subTest(doctype=doctype):
				file = save_file("receipt.txt", frappe.generate_hash().encode(), doctype, name, is_private=1)
				self.assertTrue(file.has_permission("read"))
				csv = self.deposit_csv(["25"], file.name)
				self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)
				self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)
				self.assertFalse(frappe.db.exists("File", {"file_url": file.file_url,
					"attached_to_doctype": "Folio", "attached_to_name": self.folio}))

	def test_unattached_evidence_requires_ownership(self):
		from frappe.utils.file_manager import save_file
		file = save_file("receipt.txt", frappe.generate_hash().encode(), None, None, is_private=1)
		csv = self.deposit_csv(["25"], file.name)
		self.assertEqual(file.owner, frappe.session.user)
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 1)
		file.db_set("owner", "Guest")
		self.assertTrue(file.has_permission("read"))
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)

	def test_ordinary_deposit_accepts_grouping_and_currency(self):
		make_property(PROP_A, business_date=TODAY, currency="SAR")
		stay = make_reservation(PROP_A, self.stay.room_type, d(4), d(6))
		csv = "Type,Reservation,Amount\n" + "".join(
			f'Deposit,{stay.name},"{amount}"\n' for amount in ("1,250.50", "SAR 300", "20 SAR")
		)
		preview = golive.preview_opening(PROP_A, csv)
		self.assertEqual(preview["issues"], [])
		self.assertEqual(preview["sample"][0]["amount"], 1570.5)
		result = golive.run_opening(PROP_A, csv)
		self.assertEqual(result["errors"], [])
		self.assertEqual((result["posted"]["deposit"], result["totals"]["deposit"]), (1, 1570.5))

	def test_ordinary_deposit_rejects_malformed_amounts(self):
		stay = make_reservation(PROP_A, self.stay.room_type, d(4), d(6))
		for amount in ("1e3", "1E3", "12,50.50", "1.2.3", "SAR 1e3", "SAR 25 SAR", "oops 25"):
			with self.subTest(amount=amount):
				csv = f'Type,Reservation,Amount\nDeposit,{stay.name},"{amount}"\n'
				self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)
				self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)

	def test_unreadable_file_is_rejected(self):
		from frappe.core.doctype.file.file import File
		csv = self.deposit_csv(["25"], self.evidence().name)
		with patch.object(File, "has_permission", return_value=False):
			self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 0)
			self.assertEqual(golive.run_opening(PROP_A, csv)["posted"]["deposit"], 0)

	def test_system_manager_alone_cannot_import_historical_advance(self):
		csv = self.deposit_csv(["25"], self.evidence().name)
		with patch("frappe.get_roles", return_value=["System Manager"]):
			for endpoint in (golive.preview_opening, golive.run_opening):
				with self.subTest(endpoint=endpoint.__name__), self.assertRaises(frappe.PermissionError):
					endpoint(PROP_A, csv)

	def test_in_house_deposit_moves_once(self):
		file = self.evidence()
		csv = self.deposit_csv(["80"], file.file_url)
		self.assertEqual(golive.preview_opening(PROP_A, csv)["ok"], 1)
		first = golive.run_opening(PROP_A, csv)
		self.assertEqual(first["errors"], [])
		self.assertEqual(first["posted"]["deposit"], 1)
		self.assertEqual(golive.run_opening(PROP_A, csv)["already_posted"], 1)
		rows = frappe.get_doc("Folio", self.folio).payments
		self.assertEqual([(r.reference, r.mode) for r in rows],
		                 [("opening-deposit:" + self.stay.name, "Prior-system advance")])
		entries = frappe.get_all("Folio Ledger Entry", filters={"source_name": rows[0].name},
		                         fields=["ledger", "credit", "debit"])
		self.assertCountEqual([(e.ledger, e.credit, e.debit) for e in entries],
		                      [("Deposit", 80, 0), ("Deposit", 0, 80), ("Guest", 80, 0)])
		self.assertTrue(frappe.db.exists("File", {"file_url": file.file_url, "attached_to_doctype": "Folio",
		                                         "attached_to_name": self.folio}))
