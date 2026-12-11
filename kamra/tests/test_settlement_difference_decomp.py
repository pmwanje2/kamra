"""Frappe v16 bench integration tests for PR-A3 (K-SET-DECOMP):
SAP OBA1/KDF vs OBA3/OBA4/OBXL residual decomposition, separate gain/loss
tolerances, lowest-of customer/role/property ceilings, and fail-closed
siteops.refusal/v2 refusals.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import frappe

from kamra import api, folio, ledger, settings
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	make_guest,
	make_property,
	make_reservation,
	stocked_room_type,
)


class SettlementDifferenceDecompBenchTest(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.at(TODAY)
		make_property(PROP_A, currency="UGX", business_date=TODAY)
		self.room_type = stocked_room_type(PROP_A, inventory=4)
		self.stay = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out")
		self.bill = folio.open_folio(self.stay)
		ledger.ensure_default_transaction_codes()
		for code in ("9400", "9410"):
			frappe.db.set_value("Transaction Code", code, "gl_code", "SET-" + code)

	def _post_folio(
		self,
		folio_name: str,
		*,
		charge: float,
		paid: float,
		contract_currency: str | None = None,
		contract_fx_rate: float | None = None,
		payment_currency: str = "UGX",
		fx_amount: float | None = None,
		exchange_rate: float = 1,
		payment_kind: str = "Payment",
	):
		doc = frappe.get_doc("Folio", folio_name)
		doc.append("charges", dict(
			posting_date=d(-1),
			stay_date=d(-1),
			charge_type="Room",
			description="Suite 201",
			amount=charge,
			rate=charge,
			qty=1,
			contract_currency=contract_currency,
			contract_fx_rate=contract_fx_rate,
		))
		doc.append("payments", dict(
			posting_date=TODAY,
			mode="Foreign Cash" if payment_currency != "UGX" else "Cash",
			payment_kind=payment_kind,
			amount=paid,
			currency=payment_currency,
			fx_amount=fx_amount if fx_amount is not None else paid,
			exchange_rate=exchange_rate,
		))
		folio._recalculate(doc)
		doc.save()
		return doc

	def test_worked_example_a2_decomposes_and_refuses_single_line_clear_on_bench(self):
		"""§A2 worked example: 1,000,000 UGX @ 3,700, 270 USD @ GL 3,698 = 998,460 -> P_H=1,000 (9410), FX_H=540 (9400)."""
		self._post_folio(
			self.bill,
			charge=1000000,
			paid=998460,
			contract_currency="USD",
			contract_fx_rate=3700,
			payment_currency="USD",
			fx_amount=270,
			exchange_rate=3698,
		)
		settings.write_kv(PROP_A, "fx_difference_amount", 5000)
		settings.write_kv(PROP_A, "fx_difference_pct", 5)
		settings.write_kv(PROP_A, "settlement_difference_amount", 5000)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)

		view = api.settlement_difference_preview(self.bill)
		self.assertEqual(view["residual"], 1540.0)
		self.assertEqual(view["fx_amount"], 540.0)
		self.assertEqual(view["payment_difference_amount"], 1000.0)
		self.assertEqual(view["kind"], "none")
		self.assertIsNone(view["transaction_code"])
		self.assertFalse(view["clearable"])
		self.assertEqual(view["reason"], "both_components_material")
		self.assertEqual(view["refusal"]["v"], 2)
		self.assertEqual(view["refusal"]["code"], "KMR-SET-004")
		self.assertEqual(view["refusal"]["stage"], "controller_validate")
		self.assertTrue(view["refusal"]["recoverable"])
		next_tools = [step["tool"] for step in view["refusal"]["next"]]
		self.assertIn("add_folio_payment", next_tools)
		self.assertIn("manual_settlement", next_tools)

		frappe.local.response.pop("refusal", None)
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-004"):
			api.clear_settlement_difference(self.bill, "a2-bench-1", view["modified"])
		self.assertEqual(frappe.local.response.get("refusal", {}).get("code"), "KMR-SET-004")
		self.assertEqual(
			frappe.db.count("Folio Charge", {"parent": self.bill, "transaction_code": ("in", ["9400", "9410"])}),
			0,
		)
		self.assertEqual(frappe.db.get_value("Folio", self.bill, "balance"), 1540.0)

		# Auto-clear at checkout must NEVER silently co-mingle both components into 9400
		frappe.db.set_value("Reservation", self.stay.name, "status", "Checked In")
		settings.write_kv(PROP_A, "auto_clear_fx_difference_at_checkout", 1)
		with patch("kamra.folio.post_remaining_nights", return_value=0):
			with self.assertRaises(frappe.ValidationError) as ctx:
				api._assert_settled(frappe.get_doc("Reservation", self.stay.name))
		self.assertNotIn("Exchange Difference posting (9400)", str(ctx.exception))
		self.assertEqual(
			frappe.db.count("Folio Charge", {"parent": self.bill, "transaction_code": ("in", ["9400", "9410"])}),
			0,
		)

	def test_pure_fx_and_pure_commercial_foreign_folios_route_to_separate_codes(self):
		# (a) Pure FX (999,000 UGX = 270 USD @ 3700; paid 270 USD @ 3698 = 998,460) -> 9400 only
		self._post_folio(
			self.bill,
			charge=999000,
			paid=998460,
			contract_currency="USD",
			contract_fx_rate=3700,
			payment_currency="USD",
			fx_amount=270,
			exchange_rate=3698,
		)
		settings.write_kv(PROP_A, "fx_difference_amount", 1000)
		settings.write_kv(PROP_A, "fx_difference_pct", 1)
		settings.write_kv(PROP_A, "settlement_difference_amount", 0)
		settings.write_kv(PROP_A, "settlement_difference_pct", 0)

		fx_view = api.settlement_difference_preview(self.bill)
		self.assertTrue(fx_view["clearable"])
		self.assertEqual((fx_view["kind"], fx_view["transaction_code"]), ("fx", "9400"))
		self.assertEqual((fx_view["fx_amount"], fx_view["payment_difference_amount"]), (540.0, 0.0))
		res_fx = api.clear_settlement_difference(self.bill, "pure-fx-1", fx_view["modified"])
		self.assertEqual((res_fx["transaction_code"], res_fx["balance"]), ("9400", 0))

		# (b) Pure commercial shortfall on USD folio (1,000,000 UGX @ 3700; paid 270 USD @ 3700 = 999,000) -> 9410 only
		stay_comm = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out")
		bill_comm = folio.open_folio(stay_comm)
		self._post_folio(
			bill_comm,
			charge=1000000,
			paid=999000,
			contract_currency="USD",
			contract_fx_rate=3700,
			payment_currency="USD",
			fx_amount=270,
			exchange_rate=3700,
		)
		# Even with fx_difference generous, commercial shortfall must NOT clear under 9400
		comm_blocked = api.settlement_difference_preview(bill_comm)
		self.assertEqual((comm_blocked["kind"], comm_blocked["transaction_code"]), ("payment", "9410"))
		self.assertEqual((comm_blocked["fx_amount"], comm_blocked["payment_difference_amount"]), (0.0, 1000.0))
		self.assertFalse(comm_blocked["clearable"])

		# Enable payment loss tolerance -> posts 9410 (-1000)
		settings.write_kv(PROP_A, "settlement_difference_loss_amount", 1000)
		settings.write_kv(PROP_A, "settlement_difference_loss_pct", 1)
		comm_ok = api.settlement_difference_preview(bill_comm)
		self.assertTrue(comm_ok["clearable"])
		res_comm = api.clear_settlement_difference(bill_comm, "pure-comm-1", comm_ok["modified"])
		self.assertEqual((res_comm["transaction_code"], res_comm["balance"]), ("9410", 0))
		self.assertEqual(frappe.db.get_value("Folio Charge", res_comm["line"], "amount"), -1000)

	def test_separate_gain_and_loss_tolerances_on_bench(self):
		settings.write_kv(PROP_A, "settlement_difference_loss_amount", 1000)
		settings.write_kv(PROP_A, "settlement_difference_loss_pct", 1)
		settings.write_kv(PROP_A, "settlement_difference_gain_amount", 200)
		settings.write_kv(PROP_A, "settlement_difference_gain_pct", 0.5)

		# Underpayment +800 (loss) <= 1000 -> clears via 9410
		self._post_folio(self.bill, charge=200000, paid=199200)
		v_loss = api.settlement_difference_preview(self.bill)
		self.assertTrue(v_loss["clearable"])
		self.assertEqual(v_loss["tolerance"], 1000.0)
		self.assertEqual(v_loss["tolerance_breakdown"]["direction"], "loss")
		self.assertEqual(api.clear_settlement_difference(self.bill, "loss-800", v_loss["modified"])["balance"], 0)

		# Overpayment -800 (gain) > 200 -> refused fail-closed with refund next step
		stay_over = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out")
		bill_over = folio.open_folio(stay_over)
		self._post_folio(bill_over, charge=200000, paid=200800)
		v_gain_blocked = api.settlement_difference_preview(bill_over)
		self.assertFalse(v_gain_blocked["clearable"])
		self.assertEqual(v_gain_blocked["tolerance"], 200.0)
		self.assertEqual(v_gain_blocked["tolerance_breakdown"]["direction"], "gain")
		self.assertEqual(v_gain_blocked["refusal"]["code"], "KMR-SET-001")
		self.assertIn("refund_folio_payment", [s["tool"] for s in v_gain_blocked["refusal"]["next"]])
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
			api.clear_settlement_difference(bill_over, "gain-800", v_gain_blocked["modified"])

		# Explicit 0 on loss overrides symmetric property tolerance (never falls back to symmetric)
		stay_zero = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out")
		bill_zero = folio.open_folio(stay_zero)
		self._post_folio(bill_zero, charge=200000, paid=199900)
		settings.write_kv(PROP_A, "settlement_difference_amount", 5000)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)
		settings.write_kv(PROP_A, "settlement_difference_loss_amount", 0)
		v_zero = api.settlement_difference_preview(bill_zero)
		self.assertFalse(v_zero["clearable"])
		self.assertEqual(v_zero["tolerance"], 0.0)

	def test_oba4_role_ceiling_and_oba3_customer_lowest_of_on_bench(self):
		cashier = ensure_user("cashier.oba4@example.test", ["Front Desk"])
		night_auditor = ensure_user("auditor.oba4@example.test", ["Front Desk", "Night Auditor"])
		finance = ensure_user("finance.oba4@example.test", ["Finance"])

		settings.write_kv(PROP_A, "settlement_difference_amount", 5000)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)
		settings.write_kv(
			PROP_A,
			"settlement_difference_limits_by_role",
			"Front Desk: 500, 1%\nNight Auditor: 1500, 2%\nFinance: 5000, 5%",
		)

		self._post_folio(self.bill, charge=200000, paid=199000)  # +1,000 shortfall

		prev_user = frappe.session.user
		try:
			# Front Desk (500 ceiling) -> refused with escalation next[]
			frappe.set_user(cashier)  # nosemgrep: frappe-setuser -- test OBA4/OBA3 user role context
			v_fd = api.settlement_difference_preview(self.bill)
			self.assertFalse(v_fd["clearable"])
			self.assertEqual(v_fd["tolerance"], 500.0)
			self.assertEqual(v_fd["tolerance_breakdown"]["binding_layer"], "role")
			self.assertIn("escalate_settlement_difference", [s["tool"] for s in v_fd["refusal"]["next"]])
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				api.clear_settlement_difference(self.bill, "oba4-fd", v_fd["modified"])

			# Night Auditor (1,500 ceiling) -> allowed to clear +1,000
			frappe.set_user(night_auditor)  # nosemgrep: frappe-setuser -- test OBA4/OBA3 user role context
			v_na = api.settlement_difference_preview(self.bill)
			self.assertTrue(v_na["clearable"])
			self.assertEqual(v_na["tolerance"], 1500.0)
			cleared = api.clear_settlement_difference(self.bill, "oba4-na", v_na["modified"])
			self.assertEqual((cleared["transaction_code"], cleared["balance"]), ("9410", 0))

			# OBA3 customer/group limit (Company: 400, 1%) caps even Finance (5,000) via lowest-of
			frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- test OBA4/OBA3 user role context
			settings.write_kv(
				PROP_A,
				"settlement_difference_customer_limits",
				json.dumps({"Company": {"loss_amount": 400, "loss_pct": 1}, "VIP": {"amount": 2500, "pct": 2}}),
			)
			vip_guest = make_guest("VIP Guest", guest_category="VIP")
			corp_name = "OBA3 Test Corp"
			if not frappe.db.exists("Corporate Account", corp_name):
				frappe.get_doc({
					"doctype": "Corporate Account",
					"company_name": corp_name,
					"credit_allowed": 1,
				}).insert(ignore_permissions=True)
			stay_co = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out", guest=vip_guest)
			bill_co = folio.open_folio(stay_co)
			frappe.db.set_value("Folio", bill_co, {
				"folio_type": "Company",
				"payee_type": "Company",
				"payee_company": corp_name,
				"payee_agent": None,
			})
			self._post_folio(bill_co, charge=200000, paid=199400)  # +600 shortfall

			frappe.set_user(finance)  # nosemgrep: frappe-setuser -- test OBA4/OBA3 user role context
			v_co = api.settlement_difference_preview(bill_co)
			self.assertFalse(v_co["clearable"])
			self.assertEqual(v_co["tolerance"], 400.0)
			self.assertEqual(v_co["tolerance_breakdown"]["binding_layer"], "customer")
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-SET-001"):
				api.clear_settlement_difference(bill_co, "oba3-co", v_co["modified"])
		finally:
			frappe.set_user(prev_user)  # nosemgrep: frappe-setuser -- test OBA4/OBA3 user role context

	def test_corrupt_oba4_and_gain_loss_settings_fail_closed_on_bench(self):
		self._post_folio(self.bill, charge=200000, paid=199900)
		settings.write_kv(PROP_A, "settlement_difference_amount", 5000)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)

		for bad in ("Front Desk: NaN", "not_valid_tier"):
			with self.subTest(bad=bad):
				settings.write_kv(PROP_A, "settlement_difference_limits_by_role", bad)
				self.assertFalse(api.settlement_difference_preview(self.bill)["clearable"])

		settings.write_kv(PROP_A, "settlement_difference_limits_by_role", "")
		settings.write_kv(PROP_A, "settlement_difference_loss_amount", "NaN")
		self.assertFalse(api.settlement_difference_preview(self.bill)["clearable"])

	def test_r1_prefixed_oba3_dict_validation_and_negative_credit_folio_on_bench(self):
		role_spec = settings.SETTINGS["settlement_difference_limits_by_role"][1]
		cust_spec = settings.SETTINGS["settlement_difference_customer_limits"][1]

		# [P3-2] Booleans are rejected by settings._validate
		for bad_bool in (False, True):
			with self.assertRaises(frappe.ValidationError):
				settings._validate(role_spec, bad_bool)
			with self.assertRaises(frappe.ValidationError):
				settings._validate(cust_spec, bad_bool)

		# [P2-1] Dict inputs persist canonical JSON (not single-quoted repr) and enforce cleanly
		corp_name = "OBA3 Prefixed Corp"
		if not frappe.db.exists("Corporate Account", corp_name):
			frappe.get_doc({
				"doctype": "Corporate Account",
				"company_name": corp_name,
				"credit_allowed": 1,
			}).insert(ignore_permissions=True)

		role_json = settings._validate(role_spec, {"Front Desk": {"amount": 500, "pct": 1}})
		self.assertEqual(json.loads(role_json), {"Front Desk": {"amount": 500, "pct": 1}})
		cust_json = settings._validate(cust_spec, {f"company:{corp_name}": {"loss_amount": 400, "loss_pct": 1}})
		self.assertEqual(json.loads(cust_json), {f"company:{corp_name}": {"loss_amount": 400, "loss_pct": 1}})

		settings.write_kv(PROP_A, "settlement_difference_amount", 5000)
		settings.write_kv(PROP_A, "settlement_difference_pct", 5)
		settings.write_kv(PROP_A, "settlement_difference_customer_limits", cust_json)

		stay_co = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out")
		bill_co = folio.open_folio(stay_co)
		frappe.db.set_value("Folio", bill_co, {
			"folio_type": "Company",
			"payee_type": "Company",
			"payee_company": corp_name,
			"payee_agent": None,
		})
		self._post_folio(bill_co, charge=200000, paid=199400)  # +600 shortfall > 400 OBA3 cap
		v_dict = api.settlement_difference_preview(bill_co)
		self.assertFalse(v_dict["clearable"])
		self.assertEqual(v_dict["tolerance"], 400.0)
		self.assertEqual(v_dict["tolerance_breakdown"]["binding_layer"], "customer")

		# [P2-2] Prefixed _customer_keys() entries in multiline text parse and enforce OBA3 cap
		prefixed_cfg = settings._validate(
			cust_spec,
			f"company:{corp_name}: 400, 1%\nagent:OTA-1: 200, 0.5%\nguest_category:VIP: 300, 1%",
		)
		settings.write_kv(PROP_A, "settlement_difference_customer_limits", prefixed_cfg)
		v_text = api.settlement_difference_preview(bill_co)
		self.assertFalse(v_text["clearable"])
		self.assertEqual(v_text["tolerance"], 400.0)
		self.assertEqual(v_text["tolerance_breakdown"]["binding_layer"], "customer")

		# [P3-1] Negative-net credit/refund folio translation rounding classifies as 9400 (FX), not 9410
		settings.write_kv(PROP_A, "fx_difference_amount", 0)
		settings.write_kv(PROP_A, "fx_difference_pct", 0)
		settings.write_kv(PROP_A, "settlement_difference_amount", 0)
		settings.write_kv(PROP_A, "settlement_difference_pct", 0)
		settings.write_kv(PROP_A, "settlement_difference_customer_limits", "")

		stay_cr = make_reservation(PROP_A, self.room_type, d(-1), TODAY, status="Checked Out")
		bill_cr = folio.open_folio(stay_cr)
		self._post_folio(
			bill_cr,
			charge=-1557624,
			paid=-1557625,
			contract_currency="USD",
			contract_fx_rate=4198.45,
			payment_currency="USD",
			fx_amount=371,
			exchange_rate=4198.45,
			payment_kind="Refund",
		)
		v_cr = api.settlement_difference_preview(bill_cr)
		self.assertTrue(v_cr["clearable"])
		self.assertEqual((v_cr["kind"], v_cr["transaction_code"]), ("fx", "9400"))
		self.assertEqual((v_cr["fx_amount"], v_cr["payment_difference_amount"]), (1.0, 0.0))
		self.assertEqual(v_cr["reason"], "translation_rounding")
		res_cr = api.clear_settlement_difference(bill_cr, "r1-neg-credit-1", v_cr["modified"])
		self.assertEqual((res_cr["transaction_code"], res_cr["balance"]), ("9400", 0))
