"""Settlement differences are computed from posted amounts under property policy."""
from unittest.mock import patch

import frappe

from kamra import api, folio, ledger, settings
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	stocked_room_type,
)


class SettlementDifferenceTest(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		stay = make_reservation(PROP_A, stocked_room_type(PROP_A), d(-1), TODAY, status="Checked Out")
		self.bill = folio.open_folio(stay)
		self.stay = stay.name
		ledger.ensure_default_transaction_codes()
		for code in ("9400", "9410"):
			frappe.db.set_value("Transaction Code", code, "gl_code", "SET-" + code)

	def post(self, charge=1000, paid=999, fx=False):
		doc = frappe.get_doc("Folio", self.bill)
		doc.append("charges", dict(posting_date=d(-1), stay_date=d(-1), charge_type="Room",
			description="Room 107", amount=charge, rate=charge, qty=1,
			contract_currency="USD" if fx else None, contract_fx_rate=4198.45 if fx else None))
		doc.append("payments", dict(posting_date=TODAY, mode="Card", payment_kind="Advance",
			amount=paid, currency="USD" if fx else "UGX", fx_amount=99 if fx else paid,
			exchange_rate=4199 if fx else 1))
		folio._recalculate(doc)
		doc.save()

	def policy(self, amount=5, pct=1):
		settings.write_kv(PROP_A, "settlement_difference_amount", amount)
		settings.write_kv(PROP_A, "settlement_difference_pct", pct)

	def preview(self):
		return api.settlement_difference_preview(self.bill)

	def clear(self, key="desk-1", modified=None):
		return api.clear_settlement_difference(self.bill, key, modified)

	def assert_posted(self, kind, code, amount):
		view = self.preview()
		self.assertTrue(view["clearable"])
		self.assertEqual((view["kind"], view["transaction_code"]), (kind, code))
		result = self.clear(modified=view["modified"])
		self.assertEqual(result["balance"], 0)
		line = frappe.get_doc("Folio Charge", result["line"])
		self.assertEqual((line.amount, str(line.posting_date), line.auto_posted), (amount, str(TODAY), 1))
		entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": line.name},
			["debit", "credit", "transaction_code"], as_dict=True)
		self.assertEqual((entry.debit - entry.credit, entry.transaction_code), (amount, code))
		return result

	def test_room_107(self):
		self.post(415647, 415701, fx=True)
		settings.write_kv(PROP_A, "fx_difference_pct", 1)
		settings.write_kv(PROP_A, "fx_difference_amount", 54)
		view = self.preview()
		self.assertEqual((view["foreign_charges"], view["foreign_payments"]), (99, 99))
		self.assert_posted("fx", "9400", 54)

	def test_underpayment(self):
		self.post()
		self.policy()
		self.assert_posted("payment", "9410", -1)

	def test_overpayment(self):
		self.post(paid=1001)
		self.policy()
		self.assert_posted("payment", "9410", 1)

	def test_credit_reserved_for_refund_cannot_clear(self):
		self.post(paid=1001)
		self.policy()
		with (patch("kamra.refunds.native_ready", return_value=True),
				patch("kamra.refunds.active_holds", return_value={"receipt": 1}) as holds):
			self.assertFalse(self.preview()["clearable"])
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				self.clear()
			holds.assert_called_with(self.bill, "UGX", lock=True)

	def test_lower_limit(self):
		self.post(paid=990)
		for amount, pct in [(5, 10), (100, 0.1), (100, 0), (0, 10)]:
			self.policy(amount, pct)
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				self.clear()

	def test_zero_defaults(self):
		self.post()
		self.assertFalse(self.preview()["clearable"])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			self.clear()

	def test_stale(self):
		self.post()
		self.policy()
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-002"):
			self.clear(modified="earlier")

	def test_replay(self):
		self.post()
		self.policy()
		version = self.preview()["modified"]
		line = self.clear(modified=version)["line"]
		self.assertEqual(self.clear(modified=version)["line"], line)
		self.assertEqual(frappe.db.count("Folio Charge", {"parent": self.bill, "transaction_code": "9410"}), 1)

	def test_replacement(self):
		self.post()
		self.policy()
		first = self.clear()["line"]
		api.add_folio_payment(self.bill, "Cash", 3)
		next_line = self.clear("desk-2")
		self.assertEqual(next_line["balance"], 0)
		self.assertEqual(frappe.db.get_value("Folio Charge", next_line["line"], "amount"), 2)
		self.assertTrue(frappe.db.exists("Folio Charge", {"parent": self.bill, "reversal_of": first}))

	def test_manual_posting_refused(self):
		for charge_type in ("Exchange Difference", "Payment Difference"):
			with self.assertRaisesRegex(frappe.ValidationError, "settlement"):
				api.add_folio_charge(self.bill, charge_type, "Manual posting", 54)

	def test_fx_tolerance_never_falls_back_to_payment_policy(self):
		self.post(415647, 415701, fx=True)
		self.policy(1000, 5)
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertFalse(view["clearable"])

	def test_mixed_charge_currency_cannot_use_home_tolerance(self):
		self.post(415647, 415701, fx=True)
		api.add_folio_charge(self.bill, "Misc", "Local service", 1)
		self.policy(1000, 5)
		self.assertEqual(self.preview()["kind"], "fx")
		self.assertFalse(self.preview()["clearable"])

	def test_closed_folio(self):
		self.post()
		self.policy()
		frappe.db.set_value("Folio", self.bill, "status", "Closed")
		self.assertEqual(self.preview()["kind"], "none")
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			self.clear()

	def test_partial_foreign_tender(self):
		# Guest was billed 99.00 USD (415,647 UGX @ 4198.45) and tendered 98.99 USD posted at 415,600 UGX:
		# P_H = 415,647 - round(98.99 * 4198.45) = 42 UGX (9410) and FX_H = 415,605 - 415,600 = 5 UGX (9400).
		# SAP OBA1/OBA3 separation must NEVER silently co-mingle both into a single 9400 line.
		self.post(415647, 415600, fx=True)
		doc = frappe.get_doc("Folio", self.bill)
		doc.payments[0].fx_amount = 98.99
		doc.save()
		self.policy(100, 1)
		settings.write_kv(PROP_A, "fx_difference_pct", 1)
		settings.write_kv(PROP_A, "fx_difference_amount", 50)
		view = self.preview()
		self.assertEqual(view["foreign_payments"], 98.99)
		self.assertEqual((view["fx_amount"], view["payment_difference_amount"]), (5.0, 42.0))
		self.assertEqual((view["kind"], view["transaction_code"]), ("none", None))
		self.assertFalse(view["clearable"])
		self.assertEqual(view["reason"], "both_components_material")
		self.assertEqual(view["refusal"]["code"], "KMR-SET-004")
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-004"):
			self.clear()

	def test_fx_requires_both_caps(self):
		self.post(415647, 415701, fx=True)
		for amount, pct in [(0, 1), (100, 0), (53, 1), (100, 0.001)]:
			settings.write_kv(PROP_A, "fx_difference_amount", amount)
			settings.write_kv(PROP_A, "fx_difference_pct", pct)
			self.assertFalse(self.preview()["clearable"])
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				self.clear()

	def test_unavailable_code(self):
		self.post()
		self.policy()
		for config in ({"disabled": 1}, {"disabled": 0, "gl_code": " "}):
			frappe.db.set_value("Transaction Code", "9410", config)
			self.assertFalse(self.preview()["clearable"])
			with self.assertRaises(frappe.ValidationError):
				self.clear()

	def test_retired_key_cannot_post_again(self):
		self.test_replacement()
		api.add_folio_payment(self.bill, "Cash", 1)
		count = frappe.db.count("Folio Charge", {"parent": self.bill})
		try:
			self.clear("desk-1")
		except frappe.ValidationError:
			pass
		self.assertEqual(frappe.db.count("Folio Charge", {"parent": self.bill}), count)
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), -1)

	def test_cashier_confirmation(self):
		self.post()
		self.policy()
		with patch("kamra.authz.require_cashier_pin", side_effect=frappe.PermissionError):
			with self.assertRaises(frappe.PermissionError):
				self.clear()
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), 1)

	def test_non_finite_tolerances(self):
		for key in ("settlement_difference_amount", "settlement_difference_pct", "fx_difference_pct", "fx_difference_amount"):
			for value in ("NaN", "Infinity", "-Infinity"):
				with self.assertRaises(frappe.ValidationError):
					settings._validate(settings.SETTINGS[key][1], value)

	def test_corrupt_stored_tolerance_fails_closed(self):
		self.post()
		self.policy()
		settings.write_kv(PROP_A, "settlement_difference_amount", "NaN")
		self.assertFalse(self.preview()["clearable"])

	def test_checkout_shows_each_window(self):
		self.policy()
		self.post()
		first = self.bill
		self.bill = folio.open_window(reservation=self.stay)
		self.post(paid=1001)
		frappe.db.set_value("Reservation", self.stay, "status", "Checked In")
		with patch("kamra.folio.post_remaining_nights"):
			views = api.checkout_context(self.stay)["settlements"]
		self.assertEqual({v["folio"] for v in views if v["clearable"]}, {first, self.bill})

	def test_clearing_stays_on_original_window(self):
		self.post(paid=1004)
		self.policy()
		line = self.clear()["line"]
		other = folio.open_window(reservation=self.stay)
		with self.assertRaisesRegex(frappe.ValidationError, "settlement difference"):
			folio.transfer_charge(self.bill, line, other)
		with self.assertRaisesRegex(frappe.ValidationError, "settlement difference"):
			folio.split_charge(self.bill, line, other, amount=2)
		self.assertEqual(self.clear()["line"], line)
		self.assertEqual(frappe.db.get_value("Folio Charge", line, "parent"), self.bill)

	def test_key_used_on_another_window_cannot_clear_again(self):
		self.post()
		self.policy()
		self.clear()
		self.bill = folio.open_window(reservation=self.stay)
		self.post()
		self.assertTrue(self.preview()["clearable"])
		with self.assertRaisesRegex(frappe.ValidationError, "another folio"):
			self.clear()
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), 1)
		self.assertEqual(self.clear("window-two")["balance"], 0)

	def test_beverage_default_cannot_post_to_clearing(self):
		settings.write_kv(PROP_A, "beverage_transaction_code", "9410")
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			api.add_folio_charge(self.bill, "Food & Beverage", "Beverage", 10, is_alcohol=1)
		self.assertFalse(frappe.db.exists("Folio Charge", {"parent": self.bill}))

	def test_read_only_beverage_resolution_rejects_reserved_code(self):
		settings.write_kv(PROP_A, "beverage_transaction_code", "9400")
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			ledger.resolve_transaction_code("Food & Beverage", property=PROP_A, is_alcohol=1, seed_defaults=False)

	def test_new_ordinary_charge_cannot_stamp_a_reserved_outlet_code(self):
		doc = frappe.get_doc("Folio", self.bill)
		doc.append("charges", dict(posting_date=TODAY, charge_type="Food & Beverage", description="Outlet sale",
			amount=10, rate=10, qty=1, auto_posted=1, transaction_code="9410"))
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			doc.save()

	def test_void_historical_beverage_on_reserved_code(self):
		doc = frappe.get_doc("Folio", self.bill)
		sale = doc.append("charges", dict(posting_date=TODAY, charge_type="Food & Beverage", description="Bar sale",
			amount=100, rate=100, qty=1, gst_rate=10, is_alcohol=1, auto_posted=1))
		folio._recalculate(doc)
		doc.save()
		# This property previously used 9410 for beverages, with a different GL mapping.
		frappe.db.set_value("Folio Charge", sale.name, {"transaction_code": "9410", "gl_code": "BAR-GL"})
		sale.reload()
		ledger.record_charge_ledger(doc, sale.as_dict())

		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			api.add_folio_charge(self.bill, "Food & Beverage", "New sale", 100, transaction_code="9410")

		draft = frappe.get_doc("Folio", self.bill)
		draft.append("charges", dict(posting_date=TODAY, charge_type=sale.charge_type, description="Partial credit",
			transaction_code="9410", amount=-1, qty=1, rate=-1, reversal_of=sale.name))
		with self.assertRaisesRegex(frappe.ValidationError, "reserved for settlement differences"):
			draft.save()

		result = folio.void_charge(self.bill, sale.name, "Duplicate beverage sale")
		self.assertEqual(result["balance"], 0)
		void = frappe.get_doc("Folio Charge", result["reversal"])
		self.assertEqual((void.reversal_of, void.transaction_code, void.gl_code), (sale.name, "9410", "BAR-GL"))
		self.assertEqual((void.amount, void.gst_amount, void.total), (-100, -10, -110))
		original = ledger._original_charge_entry(self.bill, sale.name)
		entry = frappe.db.get_value("Folio Ledger Entry", {"source_name": void.name},
			["credit", "reversal_of", "transaction_code"], as_dict=True)
		self.assertEqual((entry.credit, entry.reversal_of, entry.transaction_code), (original.debit, original.name, "9410"))
		with self.assertRaises(frappe.ValidationError):
			folio.void_charge(self.bill, sale.name, "Duplicate void")

	def _post_tankhill_two_nights(
		self,
		*,
		stamp_elements=True,
		payment_amount=1557625,
		payment_fx=371.0,
		payment_rate=4198.45,
		extra_payments=(),
	):
		import json

		stay = frappe.get_doc("Reservation", self.stay)
		stay.db_set(
			"contract_tariff",
			json.dumps({
				"tariff": {
					"is_tariff": 1,
					"currency": "USD",
					"property_currency": "UGX",
					"nightly": 185.50,
					"fx_rate": 4198.45,
					"fx_date": str(d(-2)),
					"fx_stale": 0,
					"agreed_rate": 778812,
				},
				"fx_lock_policy": "Fixed at Reservation",
				"agreed_rate": 778812,
			}),
		)
		fx_fields = (
			{"contract_currency": "USD", "contract_fx_rate": 4198.45, "contract_fx_date": str(d(-2))}
			if stamp_elements
			else {}
		)
		doc = frappe.get_doc("Folio", self.bill)
		for day in (d(-2), d(-1)):
			doc.append(
				"charges",
				dict(
					posting_date=day,
					stay_date=day,
					reservation=self.stay,
					charge_type="Room",
					idempotency_key=f"pkg:{self.stay}:room:{day}",
					description="Room 101 · Bed & Breakfast",
					amount=702812,
					rate=702812,
					qty=1,
					auto_posted=1,
					contract_currency="USD",
					contract_fx_rate=4198.45,
					contract_fx_date=str(d(-2)),
				),
			)
			doc.append(
				"charges",
				dict(
					posting_date=day,
					stay_date=day,
					reservation=self.stay,
					charge_type="Meal Plan",
					idempotency_key=f"pkg:{self.stay}:EL-BFAST:{day}",
					description="Bed & Breakfast · Breakfast",
					amount=76000,
					rate=76000,
					qty=1,
					auto_posted=1,
					**fx_fields,
				),
			)
		doc.append(
			"payments",
			dict(
				posting_date=TODAY,
				mode="Foreign Cash",
				payment_kind="Payment",
				amount=payment_amount,
				currency="USD",
				fx_amount=payment_fx,
				exchange_rate=payment_rate,
			),
		)
		for extra in extra_payments:
			doc.append("payments", extra)
		folio._recalculate(doc)
		doc.save()

	def test_translation_rounding_with_breakfast_package_clears_at_zero_tolerance(self):
		self._post_tankhill_two_nights(stamp_elements=True)
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertEqual(view["reason"], "translation_rounding")
		self.assertEqual(view["residual"], -1)
		self.assertEqual(view["tolerance"], 0.0)
		self.assertTrue(view["clearable"])
		self.assert_posted("fx", "9400", 1)

	def test_package_element_stamps_contract_fx_from_room_night(self):
		from kamra import packages

		stay = frappe.get_doc("Reservation", self.stay)
		package = frappe.get_doc({
			"doctype": "Holiday Package",
			"property": PROP_A,
			"package_name": "K-FX-CLEAR B&B",
			"room_type": stay.room_type,
			"start_date": d(-2),
			"end_date": TODAY,
			"package_nights": 2,
			"price_2_pax": 778812,
			"elements": [{
				"element_name": "Breakfast",
				"element_type": "Meal",
				"transaction_code": ledger.code_for_charge_type("Meal Plan") or "2100",
				"allowance_basis": "Per Room Night",
				"unit_allowance": 76000,
				"included_in_rate": 1,
			}],
		}).insert(ignore_permissions=True)
		folios = {}
		packages.post_package_night_split(
			stay,
			package,
			778812,
			0,
			d(-1),
			folios=folios,
			room_desc="Room 101",
			fx_posted={
				"contract_currency": "USD",
				"contract_fx_rate": 4198.45,
				"contract_fx_date": str(d(-1)),
				"contract_fx_stale": 0,
			},
		)
		folio.save_folios(folios)
		doc = frappe.get_doc("Folio", self.bill)
		elem = next(c for c in doc.charges if c.idempotency_key and ":room:" not in c.idempotency_key)
		self.assertEqual((elem.contract_currency, float(elem.contract_fx_rate), str(elem.contract_fx_date)),
			("USD", 4198.45, str(d(-1))))

	def test_legacy_package_element_inherits_contract_fx_in_foreign(self):
		self._post_tankhill_two_nights(stamp_elements=False)
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertEqual(view["reason"], "translation_rounding")
		self.assertEqual((view["foreign_currency"], view["foreign_charges"], view["foreign_payments"]),
			("USD", 371.0, 371.0))
		self.assertTrue(view["clearable"])

	def test_genuine_rate_movement_not_classified_as_translation_rounding(self):
		self._post_tankhill_two_nights(
			stamp_elements=True,
			payment_amount=1558124,
			payment_fx=371.0,
			payment_rate=4199.795148248,
		)
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertIsNone(view["reason"])
		self.assertFalse(view["clearable"])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			self.clear()

	def test_mixed_tender_stays_unclassified_with_explanatory_reason(self):
		self._post_tankhill_two_nights(
			stamp_elements=True,
			payment_amount=1259535,
			payment_fx=300.0,
			payment_rate=4198.45,
			extra_payments=(
				dict(
					posting_date=TODAY,
					mode="Cash",
					payment_kind="Payment",
					amount=298090,
					currency="UGX",
					fx_amount=298090,
					exchange_rate=1,
				),
			),
		)
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertIsNone(view["foreign_currency"])
		self.assertIsNone(view["reason"])
		self.assertFalse(view["clearable"])
		self.assertIn("Mixed currencies", view["reason_if_not_clearable"])

	def test_translation_rounding_without_9400_gl_explains_finance_action(self):
		self._post_tankhill_two_nights(stamp_elements=True)
		frappe.db.set_value("Transaction Code", "9400", "gl_code", "")
		view = self.preview()
		self.assertEqual(view["kind"], "fx")
		self.assertEqual(view["reason"], "translation_rounding")
		self.assertFalse(view["clearable"])
		self.assertIn("Exchange Difference", view["reason_if_not_clearable"])
		self.assertIn("9400", view["reason_if_not_clearable"])
		self.assertIn("Finance", view["reason_if_not_clearable"])

	def test_repost_boundary_addon_elements_stamps_contract_fx_on_bench(self):
		import json

		from kamra import packages

		stay = frappe.get_doc("Reservation", self.stay)
		stay.db_set(
			"contract_tariff",
			json.dumps({
				"tariff": {
					"is_tariff": 1,
					"currency": "USD",
					"property_currency": "UGX",
					"nightly": 185.50,
					"fx_rate": 4198.45,
					"fx_date": str(d(-2)),
					"fx_stale": 0,
					"agreed_rate": 778812,
				},
				"fx_lock_policy": "Fixed at Reservation",
				"agreed_rate": 778812,
			}),
		)
		package = frappe.get_doc({
			"doctype": "Holiday Package",
			"property": PROP_A,
			"package_name": "K-FX-CLEAR Boundary Repost",
			"room_type": stay.room_type,
			"start_date": d(-2),
			"end_date": TODAY,
			"package_nights": 2,
			"price_2_pax": 778812,
			"elements": [{
				"element_name": "Spa Credit",
				"element_type": "Spa",
				"transaction_code": ledger.code_for_charge_type("Meal Plan") or "2100",
				"allowance_basis": "Per Room Night",
				"unit_allowance": 76000,
				"included_in_rate": 0,
			}],
		}).insert(ignore_permissions=True)

		doc = frappe.get_doc("Folio", self.bill)
		doc.append(
			"charges",
			dict(
				posting_date=d(-1),
				stay_date=d(-1),
				reservation=self.stay,
				charge_type="Room",
				idempotency_key=f"pkg:{self.stay}:room:{d(-1)}",
				description="Room 101 · Boundary",
				amount=702812,
				rate=702812,
				qty=1,
				auto_posted=1,
				contract_currency="USD",
				contract_fx_rate=4205.0,
				contract_fx_date=str(d(-1)),
			),
		)
		folio._recalculate(doc)
		doc.save()

		el = package.elements[0]
		key_room = f"pkg:{self.stay}:{el.name}:stay:{d(-1)}"
		key_fallback = f"pkg:{self.stay}:{el.name}:stay:{d(-2)}"
		posted = packages.repost_boundary_addon_elements(
			frappe.get_doc("Reservation", self.stay),
			[
				{
					"idempotency_key": key_room,
					"stay_date": str(d(-1)),
					"charge_type": "Meal Plan",
					"transaction_code": el.transaction_code,
					"package": package.name,
					"package_name": package.package_name,
					"package_doctype": "Holiday Package",
					"element_row": el.name,
					"element_name": el.element_name,
					"element_type": el.element_type,
					"amount": 76000,
					"gst_rate": 0,
				},
				{
					"idempotency_key": key_fallback,
					"stay_date": str(d(-2)),
					"charge_type": "Meal Plan",
					"transaction_code": el.transaction_code,
					"package": package.name,
					"package_name": package.package_name,
					"package_doctype": "Holiday Package",
					"element_row": el.name,
					"element_name": el.element_name,
					"element_type": el.element_type,
					"amount": 76000,
					"gst_rate": 0,
				},
			],
		)
		self.assertEqual(posted, [key_room, key_fallback])
		reloaded = frappe.get_doc("Folio", self.bill)
		by_key = {c.idempotency_key: c for c in reloaded.charges}
		self.assertEqual(
			(by_key[key_room].contract_currency, float(by_key[key_room].contract_fx_rate), str(by_key[key_room].contract_fx_date)),
			("USD", 4205.0, str(d(-1))),
		)
		self.assertEqual(
			(by_key[key_fallback].contract_currency, float(by_key[key_fallback].contract_fx_rate), str(by_key[key_fallback].contract_fx_date)),
			("USD", 4198.45, str(d(-2))),
		)

	def test_checkout_assert_settled_autoclear_and_kmr_set_003_on_bench(self):
		# (a) auto_clear=0 refuses translation_rounding with KMR-SET-003 + check-out sheet wording
		self._post_tankhill_two_nights(stamp_elements=True)
		settings.write_kv(PROP_A, "auto_clear_fx_difference_at_checkout", 0)
		stay = frappe.get_doc("Reservation", self.stay)
		with patch("kamra.folio.post_remaining_nights", return_value=0):
			with self.assertRaises(frappe.ValidationError) as ctx_off:
				api._assert_settled(stay)
		msg_off = str(ctx_off.exception)
		self.assertIn("KMR-SET-003", msg_off)
		self.assertIn("from exchange rounding", msg_off)
		self.assertIn("Clear Sh1 & continue on the check-out sheet", msg_off)
		self.assertIn("The stay is still checked in.", msg_off)
		self.assertNotIn("Folio \u2192 Settlement difference", msg_off)

		# (b) missing 9400 GL code refuses with Finance action even when auto_clear=1
		frappe.db.set_value("Transaction Code", "9400", "gl_code", "")
		settings.write_kv(PROP_A, "auto_clear_fx_difference_at_checkout", 1)
		with patch("kamra.folio.post_remaining_nights", return_value=0):
			with self.assertRaises(frappe.ValidationError) as ctx_no_gl:
				api._assert_settled(stay)
		msg_no_gl = str(ctx_no_gl.exception)
		self.assertIn("KMR-SET-003", msg_no_gl)
		self.assertIn("Ask Finance to enable Exchange Difference (9400)", msg_no_gl)
		self.assertIn("The stay is still checked in.", msg_no_gl)

		# (c) restoring 9400 GL + auto_clear=1 posts 9400 line (+1) and settles to 0
		frappe.db.set_value("Transaction Code", "9400", "gl_code", "SET-9400")
		with patch("kamra.folio.post_remaining_nights", return_value=0):
			api._assert_settled(stay)
		reloaded = frappe.get_doc("Folio", self.bill)
		self.assertEqual(float(reloaded.balance), 0.0)
		lines_9400 = [c for c in reloaded.charges if c.transaction_code == "9400"]
		self.assertEqual(len(lines_9400), 1)
		self.assertEqual(float(lines_9400[0].amount), 1.0)

	def test_checkout_assert_settled_rate_movement_and_domestic_refusals_on_bench(self):
		# Genuine FX rate movement inside configured tolerance says exchange-rate difference, not rounding
		self._post_tankhill_two_nights(
			stamp_elements=True,
			payment_amount=1558200,
			payment_fx=371.0,
			payment_rate=4200.0,
		)
		settings.write_kv(PROP_A, "fx_difference_amount", 1000)
		settings.write_kv(PROP_A, "fx_difference_pct", 1)
		settings.write_kv(PROP_A, "auto_clear_fx_difference_at_checkout", 0)
		stay = frappe.get_doc("Reservation", self.stay)
		with patch("kamra.folio.post_remaining_nights", return_value=0):
			with self.assertRaises(frappe.ValidationError) as ctx_fx:
				api._assert_settled(stay)
		msg_fx = str(ctx_fx.exception)
		self.assertIn("KMR-SET-003", msg_fx)
		self.assertIn("from an exchange-rate difference", msg_fx)
		self.assertNotIn("from exchange rounding", msg_fx)
		self.assertIn("Clear Sh576 & continue on the check-out sheet", msg_fx)
		self.assertIn("The stay is still checked in.", msg_fx)

		# Genuine non-FX credit stays generic without KMR-SET-003
		stay_dom = make_reservation(PROP_A, stocked_room_type(PROP_A), d(-1), TODAY, status="Checked Out")
		bill_dom = folio.open_folio(stay_dom)
		doc_dom = frappe.get_doc("Folio", bill_dom)
		doc_dom.append("charges", dict(posting_date=d(-1), stay_date=d(-1), charge_type="Room",
			description="Room 102", amount=50000, rate=50000, qty=1))
		doc_dom.append("payments", dict(posting_date=TODAY, mode="Cash", payment_kind="Payment",
			amount=60000, currency="UGX", fx_amount=60000, exchange_rate=1))
		folio._recalculate(doc_dom)
		doc_dom.save()
		with patch("kamra.folio.post_remaining_nights", return_value=0):
			with self.assertRaises(frappe.ValidationError) as ctx_dom:
				api._assert_settled(frappe.get_doc("Reservation", stay_dom.name))
		self.assertNotIn("KMR-SET-003", str(ctx_dom.exception))
		self.assertIn("Cannot check out: the guest is owed", str(ctx_dom.exception))
