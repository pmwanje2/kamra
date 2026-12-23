"""What a held night audit tells staff about an outlet till that cannot close.

A till whose POS Closing Entry failed in the background (say, a stock shortage
on a bundle ingredient) stays open and holds the scheduled audit. The reason
is saved on the closing entry; the alert has to carry it with the next step,
and alert again when that reason appears or changes.

Site-free. Also runs without a bench:
python3 -m unittest kamra.tests.test_night_audit_held_alert
"""

from __future__ import annotations

import hashlib
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness

PROP = "UT Hold Hotel"
BD = "2026-12-01"
OUTLET_STEP = "Close outlet tills in the outlet POS."
LOCAL_STEP = "Close each till under Finance"
# as the stock ledger words a shortage, with its desk links
SHORTAGE = (
	'<strong>3.0</strong> units of <a href="/desk/item/UT-FLOUR" style="font-weight: bold;">Item '
	'UT-FLOUR: Flour</a> needed in <a href="/desk/warehouse/UT%20Kitchen" style="font-weight: bold;">'
	'Warehouse UT Kitchen</a> on 2026-12-01 22:10:00 for <a href="/desk/sales-invoice/UT-INV-1">'
	"Sales Invoice UT-INV-1</a> to complete this transaction.")
SHORTAGE_CORE = "3.0 units of Item UT-FLOUR: Flour needed in Warehouse UT Kitchen"
CREDIT = "Credit limit has been crossed for customer <b>UT Guest Company</b> (1200.00/1000.00)"


class OutgoingEmailError(Exception):
	pass


class UnexpectedResponseType(TypeError):
	pass


def closing(n, error=SHORTAGE, status="Failed", **fields):
	return Doc(name=f"UT-CLO-{n}", pos_opening_entry=f"UT-OPE-{n}", status=status,
	           error_message=error, **fields)


def local_till(session="UT-LOCAL"):
	return {"session": session, "user_name": "UT Cashier"}


class HeldAlertCase(RateMatrixHarness):
	modules = ("kamra.authz", "kamra.ledger", "kamra.settings", "kamra.cashier", "kamra.night_audit")

	def extra_modules(self):
		self.logged_actions: list[tuple] = []
		self.bell = MagicMock(return_value=True)
		return {
			"kamra.dashboards": SimpleNamespace(sees_figures=lambda: True),
			"kamra.savings": SimpleNamespace(
				log_action=lambda *args, **kwargs: self.logged_actions.append((args, kwargs))),
			"kamra.notifications": SimpleNamespace(record=self.bell),
			"kamra.masters": SimpleNamespace(
				client_tender_types=lambda prop: {}, payment_tender_type=lambda mode, prop: mode),
		}

	def setUp(self):
		super().setUp()
		self.na = self.night_audit
		bridge = sys.modules["kamra.erp_bridge"]
		bridge.UnexpectedResponseType = UnexpectedResponseType
		attr = patch.object(kamra, "erp_bridge", bridge, create=True)
		attr.start()
		self.addCleanup(attr.stop)
		self.authz.restricted_properties = lambda user=None: None
		self.open_tills: list[dict] = []
		self.alert_marker = None  # the last alerted Night Audit Log fingerprint
		self.property_name = PROP
		self.inserted: list[dict] = []
		users = [f"ut{n}@example.test" for n in (1, 2, 3)]
		self.records.update({
			"POS Closing Entry": [],
			"Has Role": [Doc(parent=u, parenttype="User", role="Finance") for u in users],
			"User": [Doc(name=u, email=u, enabled=1, user_type="System User") for u in users]})
		self.frappe.OutgoingEmailError = OutgoingEmailError
		self.frappe.sendmail = MagicMock(return_value=True)
		self.frappe.local.message_log = []
		self.frappe.cache = lambda: SimpleNamespace(hget=lambda *_: None, hset=lambda *_: None)  # setting defaults
		self.frappe.get_doc = lambda payload: SimpleNamespace(
			insert=lambda **kwargs: self.inserted.append(payload))
		self.frappe.db.sql = lambda *args, **kwargs: []  # no till of the hotel's own is open
		self.frappe.db.get_value = lambda doctype, *args, **kwargs: {
			"Night Audit Log": self.alert_marker, "Property": self.property_name}.get(doctype)

	def bridge_call(self, api_method, **form):
		if api_method == "hospitality_kamra.open_outlet_tills":
			return {"tills": self.open_tills}
		return super().bridge_call(api_method, **form)

	def tills_check(self, *numbers):
		"""The real check over the outlet provider's own row shape."""
		self.open_tills = [{
			"session": f"UT-OPE-{n}", "outlet": "UT Bar", "user": "ut@example.test",
			"user_name": "UT Cashier", "business_date": BD, "opened_at": f"{BD}T09:00:00",
			"opening_float": 0.0, "transactions": 2, "cash_taken": 10.0, "will_roll_forward": False,
		} for n in numbers]
		check = self.na.check_open_tills(PROP, BD)
		self.assertEqual((check["count"], check["severity"]), (len(numbers), "block"))
		return check

	def hold(self, *blockers):
		out = self.na.hold_and_alert(PROP, BD, list(blockers))
		# a run log row keeps the marker only when the alert went out
		self.alert_marker = out["alert_fingerprint"] or self.alert_marker
		return out["message"]

	def activity(self):
		return self.logged_actions[-1][1]["rationale"]

	def notifications(self):
		return [n for n in self.inserted if n["doctype"] == "Notification Log"]

	def closings(self, *rows):
		self.records["POS Closing Entry"] = list(rows)


class HeldReasonTest(HeldAlertCase):
	def test_reason_and_next_step_reach_every_channel(self):
		self.closings(closing(1))
		msg = self.hold(self.tills_check(1))
		note = self.notifications()[0]
		self.assertEqual(note["type"], "Alert")
		for where, text in (("run log", msg), ("activity", self.activity()),
		                    ("notification", note["email_content"]),
		                    ("email", self.frappe.sendmail.call_args.kwargs["message"])):
			with self.subTest(where):
				self.assertIn(f"POS Closing Entry UT-CLO-1 failed: {SHORTAGE_CORE}", text)
				self.assertIn("Next step:", text)
				self.assertIn("press Retry on POS Closing Entry UT-CLO-1", text)
				self.assertIn("End of Day", text)
				self.assertNotIn(OUTLET_STEP, text)
				self.assertNotRegex(text, r"href|</?(?:a|strong)\b")

	def test_the_subject_stays_short(self):
		self.closings(closing(1))
		self.property_name = "UT Long Name " * 12
		self.hold(self.tills_check(1))
		subjects = [n["subject"] for n in self.notifications()]
		self.assertEqual(len(subjects), 3)
		for subject in subjects:
			self.assertLessEqual(len(subject), 140)
			self.assertTrue(subject.startswith("Night audit held - UT Long Name"))
			self.assertNotIn("units of", subject)

	def test_only_a_failed_closing_of_an_open_till_counts(self):
		self.closings(closing(1, "earlier error", status="Submitted"), closing(9, "another till"))
		msg = self.hold(self.tills_check(1))
		self.assertNotIn("earlier error", msg)
		self.assertNotIn("another till", msg)
		self.assertIn(f"Next step: {OUTLET_STEP}", msg)

	def test_the_latest_failure_of_a_till_wins(self):
		retried = closing(1, "second try")
		retried.name = "UT-CLO-1-1"
		self.closings(closing(1, "first try"), retried)  # oldest first, as read
		msg = self.hold(self.tills_check(1))
		self.assertIn("UT-CLO-1-1 failed: second try", msg)
		self.assertNotIn("first try", msg)

	def test_a_failure_without_a_saved_error_is_still_named(self):
		self.closings(closing(1, None))
		msg = self.hold(self.tills_check(1))
		self.assertIn("POS Closing Entry UT-CLO-1 failed.", msg)
		self.assertNotIn("None", msg)

	def test_many_failures_are_summed_up(self):
		self.closings(*(closing(n, f"error {n}") for n in range(1, 6)))
		msg = self.hold(self.tills_check(1, 2, 3, 4, 5))
		self.assertIn("error 3", msg)
		self.assertNotIn("error 4", msg)
		self.assertIn("UT-CLO-3 and 2 more", msg)


class NextStepTest(HeldAlertCase):
	def test_each_kind_of_open_till_gets_its_own_step(self):
		self.closings(closing(1))
		check = self.tills_check(1, 2)
		check["items"].append(local_till())
		msg = self.hold(check)
		for step in ("press Retry on POS Closing Entry UT-CLO-1", OUTLET_STEP, LOCAL_STEP):
			self.assertIn(step, msg)

	def test_the_hotels_own_till_keeps_the_checks_action(self):
		check = self.tills_check()
		check.update(count=1, items=[local_till()])
		msg = self.hold(check)
		self.assertIn(f"Next step: {LOCAL_STEP}", msg)
		self.assertNotIn(OUTLET_STEP, msg)

	def test_other_checks_give_their_action_and_no_guest_name(self):
		msg = self.hold(self.tills_check(1), {
			"key": "departures_due", "title": "Departures still in house", "count": 1,
			"action": "Check out or extend each stay.",
			"items": [{"reservation": "UT-RES-1", "guest_name": "UT Guest"}]})
		self.assertIn("Departures still in house: 1", msg)
		self.assertIn("Check out or extend each stay.", msg)
		self.assertNotIn("UT Guest", msg)
		self.assertNotIn("UT Cashier", msg)

	def test_a_site_without_the_erp_pos_is_never_asked(self):
		del self.records["POS Closing Entry"]
		msg = self.hold(self.tills_check(1))
		self.assertIn(f"Next step: {OUTLET_STEP}", msg)
		self.assertEqual(self.logged, [])

	def test_a_failing_lookup_never_stops_the_hold(self):
		read = self.frappe.get_all

		def broken(doctype, *args, **kwargs):
			if doctype == "POS Closing Entry":
				raise RuntimeError("no such column")
			return read(doctype, *args, **kwargs)

		check = self.tills_check(1)
		self.frappe.get_all = broken
		msg = self.hold(check)
		self.assertIn(f"Next step: {OUTLET_STEP}", msg)
		self.assertEqual(len(self.notifications()), 3)
		self.assertEqual(len(self.logged), 1)


class ActivityPrivacyTest(HeldAlertCase):
	"""Front Desk reads the activity row, but not the run log or the alert."""

	def test_activity_keeps_other_errors_to_the_run_log(self):
		self.closings(closing(1, CREDIT))
		msg = self.hold(self.tills_check(1))
		self.assertIn("UT Guest Company (1200.00/1000.00)", msg)
		self.assertIn("UT Guest Company (1200.00/1000.00)", self.notifications()[0]["email_content"])
		self.assertIn("POS Closing Entry UT-CLO-1 failed", self.activity())
		self.assertIn("press Retry on POS Closing Entry UT-CLO-1", self.activity())
		self.assertNotRegex(self.activity(), r"UT Guest Company|1200")

	def test_activity_leaves_out_what_was_saved_beside_a_shortage(self):
		self.closings(closing(1, json.dumps(["UT Guest Company is over its limit.", SHORTAGE])))
		msg = self.hold(self.tills_check(1))
		self.assertIn(f"UT Guest Company is over its limit. {SHORTAGE_CORE}", msg)
		self.assertIn("POS Closing Entry UT-CLO-1 failed", self.activity())
		self.assertNotIn("UT Guest Company", self.activity())

	def test_activity_shortage_leaves_out_the_voucher(self):
		self.closings(closing(1))
		msg = self.hold(self.tills_check(1))
		self.assertIn("UT-INV-1", msg)
		self.assertIn(SHORTAGE_CORE, self.activity())
		self.assertNotIn("UT-INV-1", self.activity())

	def test_a_gl_blocker_does_not_hide_the_till_reason(self):
		self.closings(closing(1))
		private = "Investigate 411.50 on UT-INV-451"
		self.hold(self.tills_check(1), {
			"key": "gl_control_tieout", "title": "GL", "count": 1, "items": [], "unverified": True,
			"action": private, "remedy": private})
		self.assertIn(SHORTAGE_CORE, self.activity())
		self.assertIn("press Retry on POS Closing Entry UT-CLO-1", self.activity())
		self.assertNotRegex(self.activity(), r"UT-INV-451|411[.]50")


class RepeatAlertTest(HeldAlertCase):
	def alerts_after(self, *rows):
		self.closings(*rows)
		self.hold(self.tills_check(1))
		return self.bell.call_count

	def test_a_new_or_changed_reason_alerts_again(self):
		long = "x" * 5000
		for label, rows, expected in (
			("held, no failure yet", [], 1),
			("still no failure", [], 1),
			("the closing fails", [closing(1)], 2),
			("the same failure", [closing(1)], 2),
			("the quantity changes", [closing(1, SHORTAGE.replace("3.0", "5.0"))], 3),
			("another error", [closing(1, long + " Flour")], 4),
			("a change past the shown text", [closing(1, long + " Sugar")], 5),
			("the same again", [closing(1, long + " Sugar")], 5),
		):
			with self.subTest(label):
				self.assertEqual(self.alerts_after(*rows), expected)
		self.assertIn("x" * 50, self.notifications()[-1]["email_content"])

	def test_failures_in_another_order_are_the_same_state(self):
		check = self.tills_check(1, 2)
		self.closings(closing(1, "a"), closing(2, "b"))
		self.hold(check)
		self.hold({**check, "items": check["items"][::-1]})
		self.assertEqual(self.bell.call_count, 1)

	def test_a_hold_without_a_failure_keeps_its_saved_marker(self):
		"""An upgrade must not repeat the alert of every audit already held."""
		check = self.tills_check(1)
		state = [[("open_tills", 1, False, self.na._hold_item_digest(check["items"]))], None, None, None]
		self.alert_marker = hashlib.sha256(json.dumps(state).encode()).hexdigest()
		self.hold(check)
		self.bell.assert_not_called()


class ReadableReasonTest(HeldAlertCase):
	def reason(self, error):
		self.closings(closing(1, error))
		return self.hold(self.tills_check(1))

	def test_a_traceback_is_cut_to_its_error(self):
		msg = self.reason(
			"Traceback (most recent call last):\n"
			'  File "apps/stock_ledger.py", line 7, in <module>\n'
			"    self.raise_exceptions()\n"
			f"stock.stock_ledger.NegativeStockError: {SHORTAGE}\n")
		for text in (msg, self.activity()):
			self.assertIn(f"failed: {SHORTAGE_CORE}", text)
			for noise in ("Traceback", "stock_ledger", "NegativeStockError", "raise_exceptions"):
				self.assertNotIn(noise, text)

	def test_a_saved_list_reads_as_sentences(self):
		msg = self.reason('["Row 1: <b>Flour</b> is short.", "Row 2: Sugar is short."]')
		self.assertIn("failed: Row 1: Flour is short. Row 2: Sugar is short.", msg)

	def test_line_breaks_do_not_join_words(self):
		self.assertIn("Flour is short Sugar is short", self.reason("Flour is short<br>Sugar is short"))

	def test_a_long_error_is_capped(self):
		msg = self.reason(SHORTAGE + " more" * 2000)
		self.assertIn(SHORTAGE_CORE, msg)
		self.assertIn("…", msg)
		self.assertLess(len(msg), 900)

	def test_the_notification_body_is_escaped(self):
		msg = self.reason("Item &lt;img src=x onerror=alert(1)&gt; &amp; Co is short")
		self.assertIn("Item <img src=x onerror=alert(1)> & Co is short", msg)  # plain text
		for body in (self.notifications()[0]["email_content"],
		             self.frappe.sendmail.call_args.kwargs["message"]):
			self.assertNotIn("<img", body)
			self.assertIn("&lt;img src=x onerror=alert(1)&gt; &amp; Co is short", body)


class NoOutgoingEmailTest(HeldAlertCase):
	def test_a_missing_email_account_is_logged_once(self):
		self.frappe.sendmail.side_effect = OutgoingEmailError("set up an Email Account")
		self.hold(self.tills_check(1))
		self.assertEqual(self.frappe.sendmail.call_count, 1)
		self.assertEqual(len(self.logged), 1)
		self.assertEqual(len(self.notifications()), 3)
		self.bell.assert_called_once()
		self.assertTrue(self.alert_marker)  # the in-app alert counts as delivered

	def test_one_bad_recipient_does_not_stop_the_others(self):
		self.frappe.sendmail.side_effect = [ValueError("bad address"), True, True]
		self.hold(self.tills_check(1))
		self.assertEqual(self.frappe.sendmail.call_count, 3)
		self.assertEqual(len(self.logged), 1)
