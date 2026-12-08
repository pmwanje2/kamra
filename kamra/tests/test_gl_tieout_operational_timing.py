"""Operational guidance survives scheduling and monetary redaction."""
import csv
from pathlib import Path
from unittest.mock import patch
from kamra.tests.rate_matrix_harness import RateMatrixHarness
from kamra.tests import test_p40_night_audit_gl_tieout as p40

TILL = "Close the outlet till named below. Its bills then post to the general ledger and the control account balances."
MERGE = "Wait for the POS merge to finish, then reload End of Day."
POSTED = "Review the invoice posted after cutoff"
FAILED = "Retry the failed POS merge named below before closing the business date."
DEFAULT = "Reconcile the control account variance in Accounting before closing the business date."


class OperationalTiming(RateMatrixHarness):
	modules = p40.TestP40NightAuditGlTieout.modules
	extra_modules = p40.TestP40NightAuditGlTieout.extra_modules

	def test_action(self):
		for cat, reasons, action in [
			("2", ["merge_queued", "open_till"], TILL),
			("2", ["later_posting_date_unconsolidated"], TILL),
			("2", ["unconsolidated_closed_till"], MERGE),
			("2", ["consolidated_after_as_of_date"], POSTED),
			("2-hard", ["merge_failed"], FAILED),
			("1b", ["open_till"], DEFAULT), ("1a", [], DEFAULT), ("3", [], DEFAULT),
		]:
			with self.subTest(category=cat, reasons=reasons):
				self.assertEqual(self.night_audit._tieout_action({
					"category": cat, "reconciling_items": [{"reason": r} for r in reasons]}), (action, action))

	def test_legacy_timing_check_directs_staff_to_review_the_posted_invoice(self):
		summary = dict(p40._sample_tieout(clearing_variance=-50), variance_kind="timing",
		               reconciling_items=[{"reason": "consolidated_after_as_of_date", "pos_invoice": "POS-LATE"}])
		na = self.night_audit
		with patch.object(na, "_fetch_gl_control_tieout", return_value=summary), patch.object(na, "has_cutoff_close_role", return_value=False):
			check = na.check_gl_control_tieout("Hotel", "2026-01-03")
		self.assertEqual(check["action"], POSTED)
		self.assertIn(POSTED, na.blocker_summary([check]))
		self.assertEqual(na._tieout_action(dict(summary, category="1b")), (DEFAULT, DEFAULT))

	def test_till_action_key_is_independent_of_session_language(self):
		summary = dict(p40._sample_tieout(clearing_variance=-50), category="2",
		               reconciling_items=[{"reason": "open_till"}])
		na = self.night_audit
		french = "Fermez la caisse du point de vente indiquée ci-dessous."
		with patch.object(na, "_fetch_gl_control_tieout", return_value=summary), \
		     patch.object(na, "has_cutoff_close_role", return_value=False), \
		     patch.object(na, "_", side_effect=lambda text: french if text == TILL else text):
			check = na.check_gl_control_tieout("Hotel", "2026-01-03")
		self.assertEqual(check["action"], french)
		self.assertEqual(check.get("action_key"), TILL)

	def test_hold_action_and_redaction(self):
		item = dict(reason="open_till", pos_invoice="P1", pos_opening_entry="O1",
		            pos_closing_entry="C1", till="T1", outlet="Grill", amount=50)
		summary = dict(p40._sample_tieout(clearing_variance=-50), category="2",
		               variance_kind="timing", reconciling_items=[item])
		na = self.night_audit
		with patch.object(na, "_fetch_gl_control_tieout", return_value=summary), patch.object(na, "has_cutoff_close_role", return_value=False):
			check = na.check_gl_control_tieout("Hotel", "2026-01-03")
		self.assertIn(TILL, na.blocker_summary([check]))
		na.hold_and_alert("Hotel", "2026-01-03", [check])
		self.assertIn(TILL, self.logged_actions[0][1]["rationale"])
		self.can_see_figures = False
		self.assertEqual(na._redact_check_figures([check])[0]["summary"]["reconciling_items"],
		                 [{k: v for k, v in item.items() if k != "amount"}])

	def test_explained_cutoff_redaction_requires_proof_and_only_retains_operational_ids(self):
		self.can_see_figures = False
		summary = p40.TestP40NightAuditGlTieout.siteops_payload(self, 3)
		timing = summary["reconciled_timing"]
		timing["items"][0].update(pos_opening_entry="OPEN", pos_closing_entry="CLOSE", till="TILL", tax=91)
		check = dict(key="gl_control_tieout", summary=summary, reconciled_timing=timing, items=[])
		row, = self.night_audit._redact_check_figures([check])
		self.assertNotIn("reconciled_timing", row)
		self.assertEqual(row["summary"], {
			"status": "Balanced", "in_balance": True, "category": 3, "reconciliation": "explained",
			"figures_hidden": True, "reconciled_timing": {"proof": "P", "items": [{
				"pos_invoice": "INV-TEST-0001", "pos_opening_entry": "OPEN", "pos_closing_entry": "CLOSE", "till": "TILL"}]}})
		timing["amount"] += 1
		row, = self.night_audit._redact_check_figures([check])
		self.assertIsNone(row["summary"])

	def test_translations(self):
		for path in (Path(__file__).parents[1] / "translations").glob("*.csv"):
			with path.open(encoding="utf-8-sig") as source:
				rows = {row[0]:row[1] for row in csv.reader(source) if len(row) >= 2}
			for key in (TILL, MERGE, FAILED, POSTED):
				self.assertTrue(rows.get(key), (path, key))
				self.assertNotEqual(rows[key], key)
