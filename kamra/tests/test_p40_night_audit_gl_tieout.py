"""RED->GREEN tests for PMS P0 P40: Night Audit & Audit Pack GL Control Tie-Out.

Verifies the thin kamra/night_audit.py consumer against the exact
`hospitality_kamra.control_tieout` contract from `hospitality-gl-tieout@1`:
- ORDER, STEPS, and PACK_FIGURE_SECTIONS registration
- Inert info check when the tie-out bridge script is absent
- Balanced 5-bucket tie-out across UGX (0dp), USD (2dp), KWD (3dp)
- Blocking variance detection across UGX (1), USD (0.05), KWD (0.002)
- Fail-closed Unverified handling (explicit status + bridge PermissionError/exception
  with message_log cleanup) blocking open_blockers and refusing eod_acknowledge
- build_pack persistence and _strip_figures redaction for Front Desk users
  (sees_figures() == False)
"""

from __future__ import annotations

import copy
import importlib
import json
import re
import sys
from types import SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness, ValidationError

FORBIDDEN_VENDOR_RE = re.compile(r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])", re.I)

FIVE_CONTROL_KEYS = (
	"guest_ledger",
	"guest_advance_received",
	"guest_ledger_clearing",
	"room_tax_revenue",
	"city_ledger_ar",
)


def _sample_tieout(
	*,
	property_name: str = "USD Hotel",
	company: str = "Demo Hotels LLC",
	currency: str = "USD",
	precision: int = 2,
	tolerance: float = 0.01,
	business_date: str = "2026-11-24",
	clearing_variance: float = 0.0,
) -> dict:
	clearing_status = "Balanced" if abs(clearing_variance) <= tolerance else "Variance"
	in_balance = clearing_status == "Balanced"
	controls = [
		{
			"key": "guest_ledger",
			"label": "Guest Ledger",
			"account": "Debtors - DH",
			"subledger_balance": 250.0,
			"gl_balance": 250.0,
			"ple_balance": 250.0,
			"variance": 0.0,
			"status": "Balanced",
		},
		{
			"key": "guest_advance_received",
			"label": "Guest Advance Received",
			"account": "Guest Advance Received - DH",
			"subledger_balance": 100.0,
			"gl_balance": 100.0,
			"ple_balance": 100.0,
			"variance": 0.0,
			"status": "Balanced",
		},
		{
			"key": "guest_ledger_clearing",
			"label": "Guest Ledger Clearing",
			"account": "Guest Ledger Clearing - DH",
			"subledger_balance": 50.0,
			"gl_balance": round(50.0 + clearing_variance, precision),
			"ple_balance": 0.0,
			"variance": clearing_variance,
			"status": clearing_status,
		},
		{
			"key": "room_tax_revenue",
			"label": "Room & Tax Revenue",
			"account": "",
			"subledger_balance": 200.0,
			"gl_balance": 200.0,
			"ple_balance": 0.0,
			"variance": 0.0,
			"status": "Balanced",
		},
		{
			"key": "city_ledger_ar",
			"label": "City Ledger AR",
			"account": "Debtors - DH",
			"subledger_balance": 500.0,
			"gl_balance": 500.0,
			"ple_balance": 500.0,
			"variance": 0.0,
			"status": "Balanced",
		},
	]
	return {
		"ok": True,
		"status": "Balanced" if in_balance else "Variance",
		"in_balance": in_balance,
		"property": property_name,
		"company": company,
		"currency": currency,
		"precision": precision,
		"tolerance": tolerance,
		"business_date": business_date,
		"total_variance": abs(clearing_variance),
		"controls": controls,
	}


class TestP40NightAuditGlTieout(RateMatrixHarness):
	modules = (
		"kamra.authz",
		"kamra.ledger",
		"kamra.settings",
		"kamra.night_audit",
		"kamra.folio",
	)

	def extra_modules(self):
		self.can_see_figures = True
		self.logged_actions: list[tuple] = []
		dashboards_mod = SimpleNamespace(sees_figures=lambda: self.can_see_figures)
		crs_mod = SimpleNamespace(assert_property_access=lambda prop: None)
		savings_mod = SimpleNamespace(
			log_action=lambda *args, **kwargs: self.logged_actions.append((args, kwargs))
		)
		reports_mod = SimpleNamespace(
			PROJECTED_KEYS=set(),
			_day_stats=lambda prop, bd, total_rooms: {"rooms_sold": 1, "occupancy_pct": 50.0},
			manager_flash=lambda prop, bd: {"today": {}, "mtd": {}, "movement": {}, "collections": {"modes": []}},
		)
		audit_report_mod = SimpleNamespace(build=lambda prop, bd: {"periods": [], "balances": []})
		return {
			"kamra.dashboards": dashboards_mod,
			"kamra.crs": crs_mod,
			"kamra.savings": savings_mod,
			"kamra.reports": reports_mod,
			"kamra.audit_report": audit_report_mod,
		}

	def setUp(self):
		self.tieout_handler = lambda form: None
		super().setUp()
		# The integration suites can import this helper before our Frappe stub is installed.
		access = patch.object(self.night_audit.audit_run_access, "frappe", self.frappe)
		access.start()
		self.addCleanup(access.stop)
		package_module = patch.object(kamra, "night_audit", self.night_audit, create=True)
		package_module.start()
		self.addCleanup(package_module.stop)
		self.roles = ["Finance", "Hotel Admin", "Night Auditor"]
		self.records["Has Role"] = [Doc(parenttype="User", parent=self.frappe.session.user, role="Finance")]
		self.add("User", self.frappe.session.user, enabled=1)
		self.authz.restricted_properties = lambda user=None: None
		self.frappe.local.message_log = []
		self.frappe.db.count = lambda doctype, filters=None: 10
		self.frappe.cache = lambda: SimpleNamespace(hget=lambda *_: None, hset=lambda *_: None)
		self.add("Property", "UGX Hotel", property_name="UGX Hotel", currency="UGX", business_date="2026-11-24")
		self.add("Property", "USD Hotel", property_name="USD Hotel", currency="USD", business_date="2026-11-24")
		self.add("Property", "KWD Hotel", property_name="KWD Hotel", currency="KWD", business_date="2026-11-24")

	def bridge_call(self, api_method, *, response_types=None, **form):
		self.bridge_calls.append((api_method, dict(form)))
		if api_method == "hotel_night_audit.control_tieout":
			return getattr(self, "gate", None)
		if api_method == "hospitality_kamra.control_tieout":
			return self.tieout_handler(form)
		if api_method in (
			"hospitality_kamra.erp_books",
			"hospitality_kamra.erp_receivables",
			"hospitality_kamra.open_outlet_checks",
		):
			return None
		return super().bridge_call(api_method, response_types=response_types, **form)

	def set_override_policy(self, enabled):
		self.records["Property Setting"] = [
			Doc(property="USD Hotel", setting_key="allow_na_gl_variance_override", value=str(enabled)),
		]

	def live_gl_checks(self, property, bd, *_):
		return [self.night_audit.check_gl_control_tieout(property, bd)]

	def unmatched_receipt(self):
		return dict(bucket_key="guest_advance_received", bucket_label="Guest Advance Received",
		            account="Advance Received - THI", voucher_type="Payment Entry",
		            voucher_no="ACC-PAY-2026-00024", posting_date="2026-12-15",
		            party_type="Customer", party="Benjamin", amount=300000, reason="unlinked_payment_entry")

	def test_unmatched_vouchers_preserve_variance_and_redact_all_locations(self):
		payload = dict(_sample_tieout(currency="UGX", precision=0, property_name="UGX Hotel"),
		               category="1b", status="Variance", in_balance=False, total_variance=300000)
		control = payload["controls"][1]
		control.update(status="Variance", gl_balance=300100, variance=300000)
		self.tieout_handler = lambda _: payload
		baseline, = self.live_gl_checks("UGX Hotel", "2026-11-24")
		evidence = dict(unmatched_vouchers=[self.unmatched_receipt()], unmatched_vouchers_truncated=True)
		control.update(evidence)
		payload.update(evidence)
		check, = self.live_gl_checks("UGX Hotel", "2026-11-24")
		self.assertFalse(check["unverified"])
		for field in ("count", "severity", "category", "approvable", "can_override_gl_variance"):
			self.assertEqual(check.get(field), baseline.get(field))
		check.update(evidence)
		for location in (check["summary"], check["summary"]["controls"][1], check["items"][0]):
			self.assertEqual(location["unmatched_vouchers"], evidence["unmatched_vouchers"])
		self.can_see_figures = False
		public = self.night_audit._redact_check_figures([check])
		self.assertNotRegex(json.dumps(public), "unmatched_vouchers|ACC-PAY-2026-00024|Benjamin|300000")
		self.assertIn("Benjamin", json.dumps(check))

	def test_unmatched_vouchers_fail_closed(self):
		voucher = self.unmatched_receipt()
		invalid = [None, {}, "bad", [None], [[]], [{}], [dict(voucher, voucher_no=f"PE-{i}") for i in range(26)]]
		for field in ("voucher_type", "voucher_no", "reason"):
			invalid.extend([dict(voucher, **{field: value})] for value in (None, " ", 42, [], {}))
		invalid.append([dict(voucher, reason="unexpected_reason")])
		for bad_date in ("2026-02-31", "2026-2-1", "not-a-date"):
			invalid.append([dict(voucher, posting_date=bad_date)])
		for field in ("bucket_key", "bucket_label", "account", "posting_date", "party_type", "party"):
			invalid.append([dict(voucher, **{field: 42})])
			invalid.append([dict(voucher, **{field: None})])
		for value in (None, True, "300000", float("inf"), float("nan"), 2**53-1, -(2**53-1)):
			invalid.append([dict(voucher, amount=value)])
		cases = [dict(unmatched_vouchers=value) for value in invalid]
		cases.extend(dict(unmatched_vouchers_truncated=value) for value in (None, 0, "true"))
		for per_control in (False, True):
			for fields in cases:
				with self.subTest(per_control=per_control, fields=fields):
					payload = _sample_tieout(precision=0)
					(payload["controls"][1] if per_control else payload).update(fields)
					self.tieout_handler = lambda _: payload
					check, = self.live_gl_checks("USD Hotel", "2026-11-24")
					self.assertTrue(check["unverified"])
					self.assertFalse(check["can_override_gl_variance"])

	def test_unmatched_vouchers_minor_units_and_optional_fields(self):
		payload = _sample_tieout(precision=2)
		item = dict(voucher_no="JV-1", voucher_type="Journal Entry", reason="manual_journal_entry", posting_date="")
		for amount, valid in ((0, True), (-90071992547409.9, True), (90071992547410, False)):
			payload["unmatched_vouchers"] = [dict(item, amount=amount)]
			self.assertEqual(self.night_audit._verified_gl_controls(payload), valid)

	def test_combined_close_gates(self):
		balanced = _sample_tieout()
		block = dict(_sample_tieout(clearing_variance=1), category="1b", approvable=True, fingerprint="v8", remedy="Check clearing")
		good = dict(status="Balanced", in_balance=True, evidence_verified=True, voucher_exceptions=[{"pos_invoice": "INV-1"}])
		parked = dict(status="Unverified", finance_mode="external-parked", zero_gl_ok=True)
		evidence = dict(status="Unverified", category="1a", remedy="Verify the posting")
		hard = dict(status="Variance", category="1b", fingerprint="v6", remedy="Correct the posting", voucher_exceptions=good["voucher_exceptions"])
		for g1, g2, blocked, unverified, approvable in (
			(None, None, False, False, False), (block, None, True, False, True),
			(None, parked, False, False, False), (balanced, good, False, False, False),
			(block, dict(hard, fingerprint="v8"), True, False, True),
			(balanced, evidence, True, True, False), (balanced, dict(good, evidence_verified=False), True, True, False),
			(balanced, hard, True, False, False), (balanced, dict(hard, category="2-hard"), True, False, False),
			(block, hard, True, False, False), (dict(evidence, reason="Missing ledger"), good, True, True, False),
		):
			with self.subTest(g1=g1 and g1["status"], g2=g2):
				self.tieout_handler = lambda _: g1
				self.gate = g2
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertEqual(bool(check["count"] or check["unverified"]), blocked)
				self.assertEqual(check["unverified"], unverified)
				self.assertEqual(bool(check.get("approvable")), approvable)
				if g2:
					self.assertEqual(check["summary"]["close_gate"]["status"], g2["status"])
				if g1 is None:
					self.assertEqual(check["severity"], "info")
				if g1 is block and g2 is hard:
					self.assertIn(block["remedy"], check["remedy"])
					self.assertIn(hard["remedy"], check["remedy"])

	def test_matching_fingerprint_cannot_approve_a_hard_close_gate(self):
		self.set_override_policy(1)
		self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=1), category="1b", approvable=True, fingerprint="same")
		for status, category, approvable in (("Unverified", "1a", True), ("Variance", "2-hard", True),
		                                    ("Variance", "1b", False), ("Balanced", "1b", True)):
			with self.subTest(status=status, category=category):
				self.gate = dict(status=status, category=category, approvable=approvable, fingerprint="same")
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertFalse(check["approvable"])
				self.assertFalse(check["can_override_gl_variance"])
				with self.assertRaises((ValidationError, self.frappe.PermissionError)):
					self.night_audit.validate_gl_variance_override("USD Hotel", check, "Controller reviewed")

	def test_installed_close_gate_without_message_fails_closed(self):
		# Use the actual transport, including its response-type validation and request cleanup.
		with patch.dict(sys.modules):
			del sys.modules["kamra.erp_bridge"]
			bridge = importlib.import_module("kamra.erp_bridge")
			for reply in (None, "unexpected"):
				with self.subTest(reply=reply):
					executed = []
					def execute():
						executed.append(True)
						if reply is not None:
							self.frappe.response["message"] = reply
					script = SimpleNamespace(execute_method=execute)
					with patch.object(bridge, "get_bridge_script", return_value=script), patch.object(
						self.night_audit, "_fetch_gl_control_tieout", return_value=_sample_tieout()
					):
						check, = self.live_gl_checks("USD Hotel", "2026-11-24")
					self.assertEqual(executed, [True])
					self.assertTrue(check["unverified"])
					self.assertEqual(self.night_audit.open_blockers([check]), [check])

	def test_restricted_check_suppresses_provider_free_text(self):
		private = "Review INV-451 for USD 411.50"
		self.tieout_handler = lambda _: dict(status="Unverified", reason=private, remedy=private)
		checks = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertIn(private, json.dumps(self.night_audit._redact_check_figures(checks)))
		self.can_see_figures = False
		check, = self.night_audit._redact_check_figures(checks)
		self.assertTrue(check["action"])
		self.assertNotRegex(json.dumps(check), r"INV-451|411[.]50")

	def test_restricted_failed_merge_keeps_its_selected_remedy(self):
		self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=1), category="2-hard", fingerprint="same", approvable=False)
		self.gate = dict(status="Variance", category="1b", approvable=True, fingerprint="same")
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertIn("Retry the failed POS merge", check["action"])
		self.can_see_figures = False
		view, = self.night_audit._redact_check_figures([check])
		self.assertEqual(view["action"], check["action"])
		self.assertEqual(view["action_key"], check["action_key"])

	def test_restricted_failed_merge_remedy_survives_unmatched_gate_fingerprints(self):
		self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=1), category="2-hard",
		                                     fingerprint="merge", approvable=False)
		self.can_see_figures = False
		for proof in ({"fingerprint": "other"}, {}):
			with self.subTest(proof=proof):
				self.gate = dict(status="Variance", category="1b", approvable=True, **proof)
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				view, = self.night_audit._redact_check_figures([check])
				self.assertFalse(view["approvable"])
				self.assertIn("Retry the failed POS merge", view["action"])
				self.assertIn("Retry the failed POS merge", view["action_key"])

	def test_restricted_saved_variance_rebuilds_both_action_fields(self):
		self.can_see_figures = False
		check = dict(key="gl_control_tieout", count=1, severity="block", action="USD 411.50",
		             action_key="INV-451", summary={"status": "Variance"})
		row, = self.night_audit._redact_check_figures([check])
		self.assertNotRegex(json.dumps(row), r"INV-451|411[.]50")
		self.assertIn("Reconcile", row["action"])

	def test_restricted_last_hold_omits_raw_rationale(self):
		row = Doc(creation="2026-11-24 23:00", rationale="Held for INV-451 USD 411.50")
		with patch.object(self.frappe, "get_all", return_value=[row]), patch.object(self.frappe.db, "get_value", return_value=None):
			self.assertEqual(self.night_audit._last_hold("USD Hotel")["detail"], row.rationale)
			self.can_see_figures = False
			hold = self.night_audit._last_hold("USD Hotel")
			self.assertEqual(hold["at"], row.creation)
			self.assertTrue(hold["detail"])
			self.assertNotRegex(hold["detail"], r"INV-451|411[.]50")

	def test_unverified_first_gate_keeps_both_remedies_and_permission_guidance(self):
		self.tieout_handler = lambda _: dict(status="Unverified", reason="Ledger unavailable", remedy="Check mapping")
		for code in (None, "HSP-TIEOUT-PERM-001"):
			with self.subTest(code=code):
				self.gate = dict(status="Unverified", category="1a", error_code=code, remedy="Check voucher evidence")
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])
				self.assertIn("Check mapping", check["remedy"])
				self.assertIn("Check voucher evidence", check["remedy"])
				if code:
					self.assertEqual(check["refusal_code"], code)
					self.assertIn("Finance or Night Auditor must run the close", check["action"])

	def test_close_gate_company_resolution(self):
		self.add("Property", "Gate Hotel", company="Property Co")
		self.gate = {"status": "Balanced", "in_balance": True, "evidence_verified": True}
		for supplied, field_exists, expected in (("Bridge Co", False, "Bridge Co"), (None, True, "Property Co"), (None, False, None)):
			with self.subTest(supplied=supplied, field_exists=field_exists):
				self.tieout_handler = lambda _: dict(_sample_tieout(), company=supplied)
				with patch.object(self.frappe, "get_meta", return_value=SimpleNamespace(has_field=lambda field: field_exists)):
					self.live_gl_checks("Gate Hotel", "2026-11-24")
				method, form = self.bridge_calls[-1]
				self.assertEqual(method, "hotel_night_audit.control_tieout")
				self.assertEqual(form["company"], expected)

	def test_redacts_close_gate_remedy_and_bills(self):
		self.tieout_handler = lambda _: _sample_tieout()
		self.gate = dict(status="Variance", category="1b", remedy="Fix INV-1", voucher_exceptions=[{"bill":"INV-1"}])
		checks = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.can_see_figures = False
		check, = self.night_audit._redact_check_figures(checks)
		self.assertEqual(check["summary"]["close_gate"], {"status":"Variance", "category":"1b"})
		self.assertNotIn("INV-1", json.dumps(check))

	def test_extra_settlement_row_is_verified(self):
		result = _sample_tieout()
		result["controls"].append(dict(result["controls"][0], key="settlement:cash", gl_balance=251, variance=1, status="Variance"))
		result.update(total_variance=1, status="Variance", in_balance=False)
		self.assertTrue(self.night_audit._verified_gl_controls(result))
		result["total_variance"] = 0
		self.assertFalse(self.night_audit._verified_gl_controls(result))

	def test_front_desk_permission_action(self):
		self.roles = ["Front Desk"]
		self.tieout_handler = lambda _: dict(status="Unverified", error_code="HSP-TIEOUT-PERM-001")
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertIn("Finance or Night Auditor must run the close", check["action"])

	def test_control_variance_sign(self):
		payload = _sample_tieout(clearing_variance=-50)
		row = payload["controls"][2]
		self.assertEqual((row["subledger_balance"], row["gl_balance"]), (50, 0))
		for variance, expected in ((-50, True), (50, False)):
			with self.subTest(variance=variance):
				row["variance"] = variance
				self.assertEqual(self.night_audit._verified_gl_controls(payload), expected)

	def siteops_payload(self, category):
		payload = _sample_tieout(currency="UGX", precision=0, tolerance=0, clearing_variance=-60000)
		payload["controls"][2].update(subledger_balance=226000, gl_balance=166000)
		item = dict(pos_invoice="INV-TEST-0001", amount=60000)
		if category == "2":
			payload.update(category="2", approvable=True, fingerprint="fp-cat2", reconciling_items=[
				dict(item, till="POS-OPE-TEST-0001", reason="open_till")])
		else:
			payload.update(category=category, fingerprint="fp-cat3", reconciliation="explained",
			               status="Balanced", in_balance=True, reconciled_timing=dict(
				               proof="P", fingerprint="fp-cat3", amount=60000, items=[
					               dict(item, reason="consolidated_after_as_of_date", consolidated_invoice="SI-1")]))
		self.tieout_handler = lambda _: payload
		return payload

	def test_siteops_category2_open_till_payload_is_verified(self):
		self.siteops_payload("2")
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertIs(check["unverified"], False)
		self.assertEqual(check["summary"]["status"], "Variance")
		self.assertEqual(check["category"], "2")

	def test_siteops_category3_explained_cutoff_is_verified(self):
		for category in (3, "3"):
			with self.subTest(category=category):
				self.siteops_payload(category)
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertIs(check["unverified"], False)
				self.assertEqual(check["count"], 0)
				self.assertEqual(check["action"], "The Guest Ledger Clearing difference is explained by post-cutoff consolidation.")

	def test_explained_cutoff_checks_supplied_variances(self):
		for field, values in (
			("unexplained_variance", (None, 100, 0.49, -0.49, False, float("nan"), 10**309, "0")),
			("timing_variance", (None, 1, 60000, True, float("inf"), 10**309, "-60000")),
		):
			for value in values:
				with self.subTest(field=field, value=value):
					payload = self.siteops_payload(3)
					payload[field] = value
					check, = self.live_gl_checks("USD Hotel", "2026-11-24")
					self.assertTrue(check["unverified"])

	def test_explained_cutoff_checks_invoice_amounts(self):
		for items in ([], [{}], [{"amount": 1}], [{"amount": True}], [{"amount": float("inf")}],
		              [{"amount": 10**309}], [{"amount": "60000"}]):
			with self.subTest(items=items):
				payload = self.siteops_payload(3)
				payload["reconciled_timing"]["items"] = items
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])

	def test_explained_cutoff_reconciles_in_currency_minor_units(self):
		payload = self.siteops_payload(3)
		payload["reconciled_timing"]["items"] = [{"amount": 20000.49}, {"amount": 40000.49}]
		for timing, unexplained in ((-60000.49, 0), (-60000.49, -0.0)):
			with self.subTest(timing=timing, unexplained=unexplained):
				payload.update(timing_variance=timing, unexplained_variance=unexplained)
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertFalse(check["unverified"])

	def test_explained_cutoff_invoice_minor_unit_range(self):
		limit = 2**53 - 1
		for places, amounts, valid in (
			(0, [9007199254740993, -9007199254740992, 60000], False),
			(0, [-limit + 1, limit, 59999], False),  # item outside range, totals inside
			(0, [limit - 1, 1, -(limit - 1), 59999], False),
			(0, [1 - limit, -1, limit - 1, 60001], False),
			(0, [limit - 1, 1 - limit, 60000], True),
			(2, [10**14, -(10**14), 60000], False),
		):
			with self.subTest(places=places, amounts=amounts):
				payload = self.siteops_payload(3)
				payload["precision"] = places
				payload["reconciled_timing"]["items"] = [{"amount": value} for value in amounts]
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertEqual(check["unverified"], not valid)

	def test_explained_cutoff_requires_object_items_when_present(self):
		for items in (None, {}, [None], [1], ["invoice"], [[]]):
			with self.subTest(items=items):
				payload = self.siteops_payload(3)
				payload["reconciled_timing"]["items"] = items
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])
		payload = self.siteops_payload(3)
		del payload["reconciled_timing"]["items"]
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertFalse(check["unverified"])

	def test_explained_cutoff_rejects_oversized_amount(self):
		payload = self.siteops_payload(3)
		payload["reconciled_timing"]["amount"] = 10**309
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertTrue(check["unverified"])

	def test_explained_cutoff_fingerprint_whitespace(self):
		for fingerprint, proof_fingerprint, valid in (
			("\ufeff", "\ufeff", False), ("\u0085", "\u0085", False),
			(" \u0085\ufeff\u001c", " \u0085\ufeff\u001c", False),
			("\u0085fp", "\u0085fp", True), ("\u0085fp", "fp", False),
		):
			with self.subTest(fingerprint=fingerprint, proof_fingerprint=proof_fingerprint):
				payload = self.siteops_payload(3)
				payload["fingerprint"] = fingerprint
				payload["reconciled_timing"]["fingerprint"] = proof_fingerprint
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertEqual(check["unverified"], not valid)

	def test_siteops_category3_rejects_invalid_evidence(self):
		for fields in ({"fingerprint": ""}, {"fingerprint": "other"}, {"proof": "X"},
		               {"amount": 59999}, {"amount": -60000}):
			with self.subTest(fields=fields):
				payload = self.siteops_payload(3)
				payload["reconciled_timing"].update(fields)
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])

	def test_siteops_category3_rejects_another_variance(self):
		payload = self.siteops_payload(3)
		payload["controls"][0].update(gl_balance=251, variance=1, status="Variance")
		payload["total_variance"] += 1
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertTrue(check["unverified"])

	def test_billion_scale_cent_variance(self):
		payload = _sample_tieout(currency="UGX", clearing_variance=-0.01)
		payload["controls"][2].update(subledger_balance=5_000_000_000.01, gl_balance=5_000_000_000)
		self.assertTrue(self.night_audit._verified_gl_controls(payload))

	def test_malformed_currency_with_explicit_precision(self):
		payload = dict(_sample_tieout(), precision=2)
		del payload["currency"]
		self.assertTrue(self.night_audit._verified_gl_controls(payload))
		for currency in (None, 123, "", " "):
			with self.subTest(currency=currency):
				payload = dict(_sample_tieout(), currency=currency, precision=2)
				self.assertFalse(self.night_audit._verified_gl_controls(payload))

	def test_failed_bridge_invalidates_balanced_controls(self):
		self.assertFalse(self.night_audit._verified_gl_controls(dict(_sample_tieout(), ok=False)))

	def test_total_must_match_controls_even_within_tolerance(self):
		self.assertFalse(self.night_audit._verified_gl_controls(dict(_sample_tieout(), total_variance=0.01)))

	def test_v8_timing_and_provider_veto_block_finance_override(self):
		self.set_override_policy(1)
		for kind, allowed in (("timing", True), ("mixed", False), ("unexplained", False)):
			with self.subTest(kind=kind):
				self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=42),
					variance_kind=kind, timing_variance=0 if kind == "unexplained" else 42,
					unexplained_variance=0 if kind == "timing" else 7, override_allowed=allowed)
				check = self.live_gl_checks("USD Hotel", "2026-11-24")[0]
				self.assertFalse(check["can_override_gl_variance"])
				with self.assertRaises(self.frappe.PermissionError):
					self.night_audit.validate_gl_variance_override("USD Hotel", check, "Controller reviewed")

	def test_cutoff_acknowledgement_survives_only_while_every_item_is_cutoff(self):
		self.roles = ["Finance"]
		self.records["Has Role"] = [Doc(parenttype="User", parent=self.frappe.session.user, role="Finance")]
		self.set_override_policy(1)
		note = "Reviewed the following day's consolidated invoice"
		draft = self.add("Night Audit Run", "DRAFT", acknowledgements=None, save=lambda **_: None)
		items = [{"reason": "consolidated_after_as_of_date", "pos_invoice": "POS-1", "sales_invoice": "SI-1",
		          "consolidated_posting_date": "2026-11-25"},
		         {"reason": "later_posting_date_unconsolidated", "till": "Pool", "pos_invoice": "POS-2"}]
		self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=42), variance_kind="timing",
			timing_variance=42, unexplained_variance=0, override_allowed=False, reconciling_items=items)
		checks = self.live_gl_checks("USD Hotel", "2026-11-24")
		self.assertTrue(checks[0]["can_override_gl_variance"])
		with patch.object(self.night_audit, "_draft", return_value=draft.name), patch.object(
			self.night_audit, "run_checks", return_value=checks
		):
			result = self.night_audit.eod_acknowledge("USD Hotel", "gl_control_tieout", note, checks[0].get("expected_evidence"), business_date="2026-11-24")
		def saved():
			return self.night_audit.draft_acknowledgements("USD Hotel", checks, draft.acknowledgements)
		self.assertEqual(saved(), result["acknowledgements"])
		for reason in ("open_till", "merge_queued", "merge_failed"):
			with self.subTest(reason=reason):
				items.append({"reason": reason, "till": "Bar"})
				self.assertEqual(saved(), [])
				with self.assertRaises(self.frappe.PermissionError):
					self.night_audit.validate_gl_variance_override("USD Hotel", checks[0], note)
				items.pop()

	def test_front_desk_receives_till_guidance_and_effective_override_without_figures(self):
		self.roles = ["Front Desk"]
		self.can_see_figures = False
		for reason, eligible in (("open_till", False), ("merge_queued", False),
		                         ("consolidated_after_as_of_date", True)):
			with self.subTest(reason=reason):
				item = {"till": "Pool", "outlet": "Bar", "reason": reason, "amount": 42,
				        "pos_invoice": "INV-17", "receipt_breakdown": {"cash": 42}}
				self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=42), variance_kind="timing",
					timing_variance=42, unexplained_variance=0, override_allowed=False, reconciling_items=[item])
				check, = self.night_audit._redact_check_figures(self.live_gl_checks("USD Hotel", "2026-11-24"))
				self.assertFalse(check["can_override_gl_variance"])
				self.assertEqual(check["summary"], {
					"status": "Variance", "variance_kind": "timing", "override_allowed": eligible,
					"reconciling_items": [{"till": "Pool", "outlet": "Bar", "reason": reason, "pos_invoice": "INV-17"}],
				})

	def test_eod_gl_variance_override_requires_policy_and_role(self):
		self.tieout_handler = lambda _: _sample_tieout(clearing_variance=0.05)
		reason = "Controller approved pending reconciliation"
		for role in ("Night Auditor", "Kamra Agent", "Front Desk", "Accounts Manager", "Finance", "Hotel Admin"):
			for enabled in (0, 1):
				with self.subTest(role=role, enabled=enabled):
					self.roles = [role]
					self.records["Has Role"] = [Doc(parenttype="User", parent=self.frappe.session.user, role=role)]
					self.set_override_policy(enabled)
					allowed = enabled == 1 and role in ("Finance", "Hotel Admin")
					draft = self.add("Night Audit Run", "DRAFT", acknowledgements=None, save=lambda **_: None)
					with (
						patch.object(self.night_audit, "_draft", return_value=draft.name),
						patch.object(self.night_audit, "run_checks", side_effect=self.live_gl_checks),
					):
						evidence = self.live_gl_checks("USD Hotel", "2026-11-24")[0].get("expected_evidence")
						if allowed:
							result = self.night_audit.eod_acknowledge("USD Hotel", "gl_control_tieout", reason, evidence, business_date="2026-11-24")
							self.assertEqual(result["acknowledgement"]["note"], reason)
							self.assertEqual(json.loads(draft.acknowledgements), result["acknowledgements"])
						else:
							with self.assertRaises(self.frappe.PermissionError):
								self.night_audit.eod_acknowledge("USD Hotel", "gl_control_tieout", reason, evidence, business_date="2026-11-24")
							self.assertIsNone(draft.acknowledgements)
					check = self.live_gl_checks("USD Hotel", "2026-11-24")[0]
					self.assertIs(check.get("can_override_gl_variance"), allowed)

	def test_manual_close_revalidates_drafted_and_inline_gl_overrides(self):
		self.tieout_handler = lambda _: _sample_tieout(clearing_variance=0.05)
		key = "gl_control_tieout"
		reason = "Controller approved pending reconciliation"
		cases = (
			(0, "Finance", True),
			(1, "Night Auditor", True),
			(0, "Hotel Admin", False),
			(1, "Kamra Agent", False),
		)
		for enabled, role, drafted in cases:
			with self.subTest(enabled=enabled, role=role, drafted=drafted):
				self.set_override_policy(enabled)
				self.roles = [role]
				draft = self.add("Night Audit Run", "DRAFT", acknowledgements=json.dumps([
					{"key": key, "by": self.frappe.session.user, "note": reason},
				] if drafted else []))

				def get_value(doctype, name, *args, **kwargs):
					if doctype == "Night Audit Run" and isinstance(name, dict) and name["status"] == "Draft":
						return draft.name
					return self.get_value(doctype, name, *args, **kwargs)

				with (
					patch.object(self.frappe.db, "get_value", side_effect=get_value),
					patch.object(self.night_audit, "run_checks", side_effect=self.live_gl_checks),
					patch.object(self.night_audit, "auto_extend_departures"),
					patch.object(self.folio, "audit_clock"),
					patch.object(self.folio, "nowdate", return_value="2026-11-24"),
					patch.object(self.frappe, "get_all", wraps=self.frappe.get_all) as get_all,
				):
					# Stop at the first posting query if the GL guard fails to block.
					def stop_before_posting(doctype, *args, **kwargs):
						if doctype == "Reservation":
							self.fail("Night audit reached posting with an unauthorized GL override")
						return self.get_all(doctype, *args, **kwargs)

					get_all.side_effect = stop_before_posting
					with self.assertRaisesRegex((ValidationError, self.frappe.PermissionError), "GL control tie-out"):
						self.folio.run_night_audit("USD Hotel", business_date="2026-11-24", mode="manual",
							acknowledge=[] if drafted else [key], note=reason)

	def test_unapproved_cutoff_requires_authorized_closing_user(self):
		self.set_override_policy(1)
		self.roles = ["Front Desk"]
		self.records["Has Role"] = []
		self._assert_cutoff_close_refused("Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed.")

	def test_cutoff_close_requires_assigned_finance_role_even_for_administrator(self):
		self.set_override_policy(1)
		self.frappe.session.user = "Administrator"
		self.roles = ["Administrator", "Finance"]
		self.records["Has Role"] = []
		self._assert_cutoff_close_refused("Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed.")

	def test_cutoff_close_explains_disabled_policy_to_assigned_finance_user(self):
		self.set_override_policy(0)
		self.roles = ["Finance"]
		self.records["Has Role"] = [Doc(parenttype="User", parent=self.frappe.session.user, role="Finance")]
		self._assert_cutoff_close_refused("Overriding an accounting GL control tie-out variance requires "
		                                  "Finance or Hotel Admin access and an enabled property policy.")

	def _assert_cutoff_close_refused(self, expected):
		key = "gl_control_tieout"
		note = "Reviewed the following day's cutoff"
		ack = {"key": key, "by": "finance@example.test", "note": note, "count": 1, "gl_variance_override": False}
		draft = self.add("Night Audit Run", "DRAFT", acknowledgements=json.dumps([ack]))
		self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=42), variance_kind="timing",
			override_allowed=False, reconciling_items=[{"reason": "consolidated_after_as_of_date",
			"pos_invoice": "POS-17", "sales_invoice": "SI-42", "consolidated_posting_date": "2026-11-25"}])

		def get_value(doctype, name, *args, **kwargs):
			if doctype == "Night Audit Run" and isinstance(name, dict) and name["status"] == "Draft":
				return draft.name
			return self.get_value(doctype, name, *args, **kwargs)

		def before_posting(doctype, *args, **kwargs):
			if doctype == "Reservation":
				self.fail("Cutoff close reached posting despite a denied override")
			return self.get_all(doctype, *args, **kwargs)

		with (
			patch.object(self.frappe, "get_all", side_effect=before_posting),
			patch.object(self.frappe, "get_roles", side_effect=lambda user=None: ["Finance"] if user == ack["by"] else self.roles),
			patch.object(self.frappe.db, "get_value", side_effect=get_value),
			patch.object(self.night_audit, "run_checks", side_effect=self.live_gl_checks),
			patch.object(self.night_audit, "auto_extend_departures"),
			patch.object(self.folio, "audit_clock"),
			patch.object(self.folio, "nowdate", return_value="2026-11-24"),
		):
			check, = self.live_gl_checks("USD Hotel", "2026-11-24")
			self.assertIs(check["can_override_gl_variance"], False)
			with self.assertRaisesRegex(self.frappe.PermissionError, "^" + re.escape(expected) + "$"):
				self.folio.run_night_audit("USD Hotel", business_date="2026-11-24", mode="manual", acknowledge=[key], note=note)

	def test_harness_restores_no_show_package_attribute_after_eod_state(self):
		previous_no_show = getattr(kamra, "no_show", None)
		sys.modules.pop("kamra.no_show", None)  # Exercise a fresh import inside the harness.
		self.add("Night Audit Run", "AUDIT", property="USD Hotel", status="Completed",
		         business_date="2026-11-24")
		with patch.object(self.night_audit, "stuck_business_date", return_value=None):
			self.night_audit._eod_state("USD Hotel", "AUDIT")
		self.assertIs(kamra.no_show.frappe, self.frappe)

		self.doCleanups()
		self.assertIs(getattr(kamra, "no_show", None), previous_no_show)

	def test_finished_timing_acknowledgements_respect_figure_visibility(self):
		safe = {"key": "gl_control_tieout_timing", "title": "POS clearing timing variance", "count": 1,
		        "by": "finance@example.test", "by_name": "Ari Chen", "at": "2026-11-25 02:00", "note": "Reviewed after cutoff"}
		full = dict(safe, timing_variance=42, currency="USD", sales_invoices=["SI-1"],
		            pos_invoices=["POS-1"], tills=["Pool"], extra_amount=42)
		pack = {"acknowledgements": [full], "prechecks": [
			{"key": "gl_control_tieout", "items": [], "count": 0, "severity": "block", "acknowledgement": full}]}
		self.add("Night Audit Run", "AUDIT", property="USD Hotel", status="Completed with Warnings",
		         business_date="2026-11-24", acknowledgements=json.dumps([full]), report_pack=json.dumps(pack))
		for figures in (False, True):
			expected = full if figures else safe
			self.can_see_figures = figures
			with self.subTest(figures=figures, response="pack"):
				view = self.night_audit._strip_figures(copy.deepcopy(pack))
				self.assertEqual(view["acknowledgements"], [expected])
				self.assertEqual(view["prechecks"][0]["acknowledgement"], expected)
			with self.subTest(figures=figures, response="session"), (
				patch.object(self.night_audit, "stuck_business_date", return_value=None)
			):
				view = self.night_audit._eod_state("USD Hotel", "AUDIT")
				self.assertEqual(view["acknowledgements"], [expected])
				self.assertEqual(view["checks"][0]["acknowledgement"], expected)

	def test_order_steps_and_pack_figure_sections_include_gl_control_tieout(self):
		self.assertIn("gl_control_tieout", self.night_audit.ORDER)
		folios_step = next(checks for key, _title, checks in self.night_audit.STEPS if key == "folios")
		self.assertIn("gl_control_tieout", folios_step)
		self.assertIn("gl_control_tieout", self.night_audit.PACK_FIGURE_SECTIONS)
		self.assertTrue(callable(getattr(self.night_audit, "check_gl_control_tieout", None)))

	def test_check_gl_control_tieout_is_inert_when_bridge_absent(self):
		self.tieout_handler = lambda form: None
		check = self.night_audit.check_gl_control_tieout("USD Hotel", "2026-11-24")
		self.assertEqual(check["key"], "gl_control_tieout")
		self.assertEqual(check["severity"], "info")
		self.assertEqual(check["count"], 0)
		self.assertEqual(check["items"], [])
		self.assertFalse(check.get("unverified"))
		self.assertIsNone(check.get("summary"))
		self.assertEqual(self.night_audit.open_blockers([check]), [])
		self.assertIn(
			("hospitality_kamra.control_tieout", {"property": "USD Hotel", "business_date": "2026-11-24"}),
			self.bridge_calls,
		)
		self.assertNotRegex(check["title"], FORBIDDEN_VENDOR_RE)
		self.assertNotRegex(check["action"], FORBIDDEN_VENDOR_RE)

	def test_check_gl_control_tieout_balanced_across_ugx_usd_kwd(self):
		cases = (
			("UGX Hotel", "UGX", 0, 0.0),
			("USD Hotel", "USD", 2, 0.01),
			("KWD Hotel", "KWD", 3, 0.001),
		)
		for prop, currency, precision, tolerance in cases:
			with self.subTest(currency=currency):
				payload = _sample_tieout(
					property_name=prop,
					currency=currency,
					precision=precision,
					tolerance=tolerance,
					clearing_variance=0.0,
				)
				self.tieout_handler = lambda _form, p=payload: p
				check = self.night_audit.check_gl_control_tieout(prop, "2026-11-24")
				self.assertEqual(check["key"], "gl_control_tieout")
				self.assertEqual(check["severity"], "block")
				self.assertEqual(check["count"], 0)
				self.assertEqual(check["items"], [])
				self.assertFalse(check.get("unverified"))
				self.assertEqual(self.night_audit.open_blockers([check]), [])
				self.assertIsInstance(check.get("summary"), dict)
				self.assertTrue(check["summary"]["in_balance"])
				self.assertEqual(check["summary"]["status"], "Balanced")
				self.assertEqual(
					tuple(c["key"] for c in check["summary"]["controls"]),
					FIVE_CONTROL_KEYS,
				)

	def test_check_gl_control_tieout_variance_blocks_night_audit_ugx_usd_kwd(self):
		cases = (
			("UGX Hotel", "UGX", 0, 0.0, 1.0),
			("USD Hotel", "USD", 2, 0.01, 0.05),
			("KWD Hotel", "KWD", 3, 0.001, 0.002),
		)
		for prop, currency, precision, tolerance, var_amt in cases:
			with self.subTest(currency=currency):
				payload = _sample_tieout(
					property_name=prop,
					currency=currency,
					precision=precision,
					tolerance=tolerance,
					clearing_variance=var_amt,
				)
				self.tieout_handler = lambda _form, p=payload: p
				check = self.night_audit.check_gl_control_tieout(prop, "2026-11-24")
				self.assertEqual(check["key"], "gl_control_tieout")
				self.assertEqual(check["severity"], "block")
				self.assertEqual(check["count"], 1)
				self.assertFalse(check.get("unverified"))
				self.assertEqual(check["items"][0]["key"], "guest_ledger_clearing")
				self.assertAlmostEqual(check["items"][0]["variance"], var_amt, places=precision)
				self.assertEqual(check["summary"]["status"], "Variance")
				self.assertFalse(check["summary"]["in_balance"])
				blockers = self.night_audit.open_blockers([check])
				self.assertEqual([b["key"] for b in blockers], ["gl_control_tieout"])
				self.assertNotRegex(check["title"], FORBIDDEN_VENDOR_RE)
				self.assertNotRegex(check["action"], FORBIDDEN_VENDOR_RE)

	def test_contradictory_gl_summary_blocks_close(self):
		for defect in ("missing", "duplicate", "arithmetic", "status", "total"):
			with self.subTest(defect=defect):
				payload = _sample_tieout()
				rows = payload["controls"]
				if defect == "missing":
					payload.update(controls=[dict(rows[0], subledger_balance=50, gl_balance=0,
					                             variance=-50, status="Variance")], total_variance=50)
				elif defect == "duplicate":
					rows[0]["key"] = rows[1]["key"]
				elif defect == "arithmetic":
					rows[0]["gl_balance"] += 50
				elif defect == "status":
					rows[0]["status"] = "Variance"
				else:
					payload["total_variance"] = 50
				self.tieout_handler = lambda _form: payload
				check = self.night_audit.check_gl_control_tieout("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])
				self.assertTrue(self.night_audit.open_blockers([check]))

	def test_check_gl_control_tieout_unverified_and_bridge_error_fail_closed(self):
		# 1. Explicit Unverified payload with empty controls[] must still block!
		unverified_payload = {
			"ok": False,
			"status": "Unverified",
			"in_balance": False,
			"error_code": "HSP-TIEOUT-UNVERIFIED",
			"reason": "Required control accounts are not configured on the company.",
			"property": "USD Hotel",
			"company": "Demo Hotels LLC",
			"currency": "USD",
			"precision": 2,
			"tolerance": 0.01,
			"business_date": "2026-11-24",
			"total_variance": 0.0,
			"controls": [],
		}
		self.tieout_handler = lambda _form: unverified_payload
		check = self.night_audit.check_gl_control_tieout("USD Hotel", "2026-11-24")
		self.assertEqual(check["severity"], "block")
		self.assertTrue(check.get("unverified"))
		self.assertEqual(check["count"], 0)
		self.assertEqual([b["key"] for b in self.night_audit.open_blockers([check])], ["gl_control_tieout"])
		self.assertEqual(check["summary"]["status"], "Unverified")

		# 2. Bridge raises PermissionError (e.g. Front Desk caller) -> fail closed & clean message_log
		self.frappe.local.message_log = ["keep-me"]

		def raise_perm(_form):
			self.frappe.local.message_log.append("[HSP-TIEOUT-PERM-001]: denied")
			raise self.frappe.PermissionError("[HSP-TIEOUT-PERM-001]: denied")

		self.tieout_handler = raise_perm
		perm_check = self.night_audit.check_gl_control_tieout("USD Hotel", "2026-11-24")
		self.assertEqual(perm_check["severity"], "block")
		self.assertTrue(perm_check.get("unverified"))
		self.assertIsNone(perm_check["summary"]["total_variance"])
		self.assertEqual([b["key"] for b in self.night_audit.open_blockers([perm_check])], ["gl_control_tieout"])
		self.assertEqual(self.frappe.local.message_log, ["keep-me"])
		self.assertNotRegex(perm_check["action"], FORBIDDEN_VENDOR_RE)

	def test_eod_acknowledge_refuses_unverified_tieout_and_short_variance_note(self):
		self.set_override_policy(1)
		# Unverified tie-out must never be overridden in eod_acknowledge
		unverified_check = {
			"key": "gl_control_tieout",
			"title": "Accounting GL control tie-out",
			"severity": "block",
			"count": 0,
			"items": [],
			"unverified": True,
			"action": "Configure control accounts.",
		}
		with patch.object(self.night_audit, "run_checks", return_value=[unverified_check]):
			with self.assertRaisesRegex(ValidationError, "unverified"):
				self.night_audit.eod_acknowledge(
					"USD Hotel",
					"gl_control_tieout",
					"Attempting to override unverified control tie-out",
					business_date="2026-11-24",
				)

		# Variance tie-out requires explanatory note of at least 10 chars
		variance_check = {
			"key": "gl_control_tieout",
			"title": "Accounting GL control tie-out",
			"severity": "block",
			"count": 1,
			"items": [{"key": "guest_ledger_clearing", "variance": 0.05}],
			"unverified": False,
			"action": "Reconcile variance.",
		}
		with patch.object(self.night_audit, "run_checks", return_value=[variance_check]):
			with self.assertRaisesRegex(ValidationError, "10"):
				self.night_audit.eod_acknowledge("USD Hotel", "gl_control_tieout", "too short", business_date="2026-11-24")

	def test_build_pack_persists_gl_control_tieout_and_strip_figures_redacts_for_front_desk(self):
		kwd_payload = _sample_tieout(
			property_name="KWD Hotel",
			currency="KWD",
			precision=3,
			tolerance=0.001,
			clearing_variance=0.002,
		)
		self.tieout_handler = lambda _form: kwd_payload
		gl_check = self.night_audit.check_gl_control_tieout("KWD Hotel", "2026-11-24")

		with (
			patch.object(self.night_audit, "_property_currency_meta", return_value=("KWD", "KD ")),
			patch.object(self.night_audit, "_in_house", return_value=[]),
			patch.object(self.night_audit, "_movement", return_value=[]),
			patch.object(self.night_audit, "check_high_balance", return_value={"key": "high_balance", "count": 0}),
			patch.object(self.night_audit, "check_credit_limit", return_value={"key": "credit_limit", "count": 0}),
			patch.object(self.night_audit, "check_overdue_ar", return_value={"key": "overdue_ar", "count": 0}),
			patch.object(self.night_audit, "check_pos_room_postings", return_value={"key": "pos_room_postings", "count": 0}),
			patch.object(self.night_audit, "check_rate_variance", return_value={"key": "rate_variance", "count": 0}),
			patch.object(self.night_audit, "_cashier_sessions", return_value=[]),
			patch.object(self.night_audit, "journal_by_cashier", return_value={"lines": [], "subtotals": []}),
			patch.object(self.night_audit, "_deposit_ledger", return_value={"items": [], "total": 0}),
			patch.object(self.night_audit, "_cancellations", return_value=[]),
			patch.object(self.night_audit, "no_show_credits", return_value=[]),
			patch.object(self.ledger, "journal_by_transaction_code", return_value={"rows": []}),
			patch.object(self.ledger, "ledger_balances", return_value={"ledgers": []}),
			patch.object(self.ledger, "city_ledger_aging", return_value={"accounts": []}),
		):
			pack = self.night_audit.build_pack(
				"KWD Hotel",
				"2026-11-24",
				checks=[gl_check],
				acknowledgements=[],
				summary={"notes": "Night close"},
				no_shows=[],
				held_late=[],
			)

		self.assertIn("gl_control_tieout", pack)
		self.assertEqual(pack["gl_control_tieout"]["currency"], "KWD")
		self.assertEqual(pack["gl_control_tieout"]["precision"], 3)
		self.assertEqual(len(pack["gl_control_tieout"]["controls"]), 5)

		# Finance / Night Auditor (sees_figures=True): keeps full tie-out section
		self.can_see_figures = True
		finance_pack = self.night_audit._strip_figures(copy.deepcopy(pack))
		self.assertIn("gl_control_tieout", finance_pack)
		self.assertNotIn("figures_hidden", finance_pack)

		# Front Desk (sees_figures=False): strips pack["gl_control_tieout"] AND redacts precheck figures!
		self.can_see_figures = False
		desk_pack = self.night_audit._strip_figures(copy.deepcopy(pack))
		self.assertTrue(desk_pack["figures_hidden"])
		self.assertNotIn("gl_control_tieout", desk_pack)
		precheck_gl = next(c for c in desk_pack["prechecks"] if c["key"] == "gl_control_tieout")
		self.assertIsNone(precheck_gl.get("summary"))
		for item in precheck_gl.get("items") or []:
			for money_key in ("subledger_balance", "gl_balance", "ple_balance", "variance"):
				self.assertNotIn(money_key, item)

	def test_categorized_bridge_and_evidence_reset(self):
		self.set_override_policy(1)
		prop, bd = "USD Hotel", "2026-11-24"
		fp = "f0123456789abcde"
		timing = {"amount": 42, "proof": "P", "fingerprint": fp, "items": [
			{"reason": "consolidated_after_as_of_date", "pos_invoice": "POS-1",
			 "consolidated_invoice": "SI-1", "amount": 42}]}
		for category in (3, "2", "2-hard", "1a", "1b"):
			with self.subTest(category=category):
				allowed = category in ("1b", "2")
				payload = dict(_sample_tieout(clearing_variance=-42 if category == 3 else 42),
					category=category, approvable=allowed, fingerprint=fp,
					remedy=None if category == 3 else "Review till Pool", override_allowed=False)
				if category == 3:
					payload.update(status="Balanced", in_balance=True, reconciliation="explained", reconciled_timing=timing)
				if category == "1a":
					payload["status"] = "Unverified"
				self.tieout_handler = lambda _: payload
				check, = self.live_gl_checks(prop, bd)
				self.assertEqual(check["category"], category)
				self.assertEqual(check["fingerprint"], fp)
				self.assertEqual(check["remedy"], payload["remedy"])
				self.assertIs(check["approvable"], allowed)
				self.assertIs(check["can_override_gl_variance"], allowed)
				if category == 3:
					self.assertEqual(check["reconciled_timing"], timing)
					self.assertFalse(self.night_audit.open_blockers([check]))
				if allowed:
					draft = self.add("Night Audit Run", "DRAFT", acknowledgements=None, save=lambda **_: None)
					with patch.object(self.night_audit, "_draft", return_value=draft.name), patch.object(
						self.night_audit, "run_checks", return_value=[check]
					):
						row = self.night_audit.eod_acknowledge(prop, check["key"], "Controller approved", expected_evidence=fp, business_date="2026-11-24")["acknowledgement"]
					self.assertEqual((row["category"], row["evidence"], row["auto"]), (category, fp, 0))
					self.assertEqual(self.logged_actions[-1][1]["after_snapshot"]["evidence"], fp)
					for change in ({"fingerprint": "new"}, {"approvable": False}, {"unverified": True}):
						self.assertFalse(self.night_audit.draft_acknowledgements(prop, [dict(check, **change)], draft.acknowledgements))

	def test_one_sided_approval_evidence_resets(self):
		for live, stored in (("current", None), (None, "prior"), ("", "prior"), ("current", "")):
			with self.subTest(live=live, stored=stored):
				self.assertTrue(self.night_audit._approval_evidence_changed({"fingerprint": live}, {"evidence": stored}))
		self.assertFalse(self.night_audit._approval_evidence_changed({}, {}))

	def test_effective_finance_roles_require_an_assignment(self):
		self.set_override_policy(1)
		self.roles = ["Administrator", "Finance"]
		self.records["Has Role"] = []
		self.tieout_handler = lambda _: dict(_sample_tieout(clearing_variance=1), category="2", approvable=True)
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		row = dict(key=check["key"], by=self.frappe.session.user, note="Reviewed by Finance", gl_variance_override=True)
		with self.subTest(stage="create"):
			self.assertFalse(check["can_override_gl_variance"])
		with self.subTest(stage="revalidate"):
			self.assertFalse(self.night_audit.draft_acknowledgements("USD Hotel", [check], json.dumps([row])))

	def test_legacy_approval_without_evidence_is_personal(self):
		self.set_override_policy(1)
		other = "finance2@example.test"
		self.records["Has Role"] = [Doc(parenttype="User", parent=other, role="Finance")]
		self.tieout_handler = lambda _: _sample_tieout(clearing_variance=1)
		check, = self.live_gl_checks("USD Hotel", "2026-11-24")
		raw = json.dumps([dict(key=check["key"], by=other, gl_variance_override=True, note="Reviewed GL totals")])
		self.assertFalse(self.night_audit.draft_acknowledgements("USD Hotel", [check], raw))

	def test_statusless_refusal_preserves_provider_code(self):
		for field in ("error_code", "refusal_code"):
			with self.subTest(field=field):
				self.tieout_handler = lambda _: {field: "HSP-NA-GL-004"}
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])
				self.assertEqual(check["refusal_code"], "HSP-NA-GL-004")

	def test_unverified_gl_tieout_marks_category_1a(self):
		for exc in (RuntimeError("bridge down"), self.frappe.PermissionError("[HSP-TIEOUT-PERM-001]: denied")):
			with self.subTest(exc=type(exc).__name__):
				def fail(_form, _exc=exc):
					raise _exc
				self.tieout_handler = fail
				check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				self.assertTrue(check["unverified"])
				self.assertEqual(check.get("category"), "1a")
				self.assertEqual(check["summary"].get("category"), "1a")

	def test_late_refusal_with_clean_recheck_uses_evidence_check_needed(self):
		row = {
			"key": "gl_control_tieout",
			"severity": "block",
			"count": 0,
			"unverified": False,
			"refusal_code": "HSP-TIEOUT-GATE-001",
		}
		summary = {"status": "Balanced", "in_balance": True}
		key, text = self.night_audit._restricted_gl_action(row, summary)
		self.assertEqual(key, "Evidence check needed")
		self.assertEqual(text, "Evidence check needed")
		self.assertNotIn("agree", text.lower())

	def test_close_gate_other_property_message_is_scoped_to_cross_property_1b(self):
		balanced = _sample_tieout(clearing_variance=0)
		variance = dict(_sample_tieout(clearing_variance=42), category="1b", fingerprint="fp-1", approvable=True)
		cases = [
			("open_till_cat2", balanced, {"status": "Variance", "category": "2", "remedy": "Close till"}, False),
			("differing_fp_1b", variance, {"status": "Variance", "category": "1b", "fingerprint": "fp-2", "voucher_exceptions": ["INV-1"], "remedy": "Check GL"}, False),
			("empty_vouchers_1b", balanced, {"status": "Variance", "category": "1b", "voucher_exceptions": [], "remedy": "External GL"}, False),
			("cross_property_1b", balanced, {"status": "Variance", "category": "1b", "voucher_exceptions": ["INV-9"], "remedy": "Wrong property"}, True),
		]
		for label, first, gate, expect_other_prop in cases:
			with self.subTest(case=label):
				self.tieout_handler = lambda _f, _first=first: _first
				with patch.object(self.night_audit, "_fetch_close_gate_tieout", return_value=gate):
					check, = self.live_gl_checks("USD Hotel", "2026-11-24")
				if expect_other_prop:
					self.assertIn("another property", check["action"])
				else:
					self.assertNotIn("another property", check["action"])
					self.assertEqual(check["action_key"], "Reconcile the control account variance in Accounting before closing the business date.")
				_, restricted = self.night_audit._restricted_gl_action(check, check["summary"])
				if expect_other_prop:
					self.assertIn("another property", restricted)
				else:
					self.assertNotIn("another property", restricted)
