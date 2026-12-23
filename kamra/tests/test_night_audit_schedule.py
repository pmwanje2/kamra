"""The per-property night audit schedule (#203): night_audit_auto,
night_audit_time and grace on the property clock, a 15 minute tick that
closes one business date at a time, and the Night Audit Log.

The site clock is pinned per tick (now_datetime) and the calendar with
TODAY from audit_fixtures, so the tests never depend on the wall clock."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_datetime, get_system_timezone

from kamra import folio as folio_mod
from kamra import night_audit as na_mod
from kamra import settings
from kamra.tests.audit_fixtures import (
	PROP_A,
	PROP_B,
	TODAY,
	YESTERDAY,
	AuditTestCase,
	charges,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class NightAuditScheduleTestCase(AuditTestCase):
	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"  # restored by AuditTestCase.tearDown
		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY)
		make_property(PROP_B, business_date=YESTERDAY)
		self.rt = make_room_type(PROP_A, "STD", base_price=1000)
		self.room = make_room(PROP_A, self.rt, "101")
		self.addCleanup(settings.clear_cache)
		self.calls: list[str] = []
		self.result: dict | None = None  # a canned run_night_audit result
		self.boom = False
		real = folio_mod.run_night_audit
		real_get_all = frappe.get_all

		def our_properties(doctype, *a, **kw):
			# the tick walks every property on the site; keep it to ours so
			# it never locks or audits a developer's seeded hotels
			rows = real_get_all(doctype, *a, **kw)
			if doctype == "Property" and kw.get("pluck") == "name":
				return [p for p in rows if p in (PROP_A, PROP_B)]
			return rows

		def only_ours(prop, business_date=None, **kw):
			self.calls.append(prop)
			if self.boom:
				raise RuntimeError("boom")
			if self.result is not None:
				return self.result
			return real(prop, business_date, **kw)

		self._stack.enter_context(
			patch.object(folio_mod, "run_night_audit", side_effect=only_ours))
		self._stack.enter_context(
			patch.object(frappe, "get_all", side_effect=our_properties))
		self.log_error = self._stack.enter_context(patch.object(frappe, "log_error"))
		self.alert = self._stack.enter_context(patch.object(na_mod, "alert_staff"))

	# helpers -------------------------------------------------------------

	def setting(self, key, value, prop=PROP_A):
		settings.write_kv(prop, key, value)
		settings.clear_cache(prop)

	def site_clock(self, hhmm: str):
		t = get_datetime(f"{TODAY} {hhmm}:00")
		stack = self._stack
		for target in ("frappe.utils.now_datetime", "kamra.folio.now_datetime",
		               "kamra.night_audit.now_datetime"):
			stack.enter_context(patch(target, return_value=t))

	def tick(self, hhmm: str):
		"""One scheduler tick at this site time."""
		t = get_datetime(f"{TODAY} {hhmm}:00")
		with patch("frappe.utils.now_datetime", return_value=t), \
		     patch.object(folio_mod, "now_datetime", return_value=t), \
		     patch.object(na_mod, "now_datetime", return_value=t):
			folio_mod.nightly_audit_all_properties()

	def bd(self, prop=PROP_A):
		return str(frappe.db.get_value("Property", prop, "business_date"))

	def closed(self, prop=PROP_A):
		return sorted(str(x) for x in frappe.get_all(
			"Night Audit Run", filters={"property": prop}, pluck="business_date"))

	def logs(self, prop=PROP_A):
		return frappe.get_all("Night Audit Log", filters={"property": prop},
		                      fields=["status", "run_trigger", "business_date",
		                              "message", "audit"],
		                      order_by="creation asc")

	# 10 - no settings rows: today's 03:00 behaviour
	def test_defaults_reproduce_the_0300_run(self):
		self.assertEqual(settings.get_setting(PROP_A, "night_audit_auto"), 1)
		self.assertEqual(settings.get_setting(PROP_A, "night_audit_time"), "03:00")
		self.assertEqual(settings.get_setting(PROP_A, "night_audit_grace_minutes"), 0)

	# 1 - closes once after 03:00 local and not before
	def test_default_closes_once_after_0300(self):
		res = make_reservation(PROP_A, self.rt, d(-2), d(2),
		                       status="Checked In", room=self.room)
		self.tick("02:45")
		self.assertEqual(self.closed(), [])
		self.assertEqual(self.logs(), [])
		self.tick("03:00")
		self.assertEqual(self.closed(), [YESTERDAY])
		self.assertEqual(self.bd(), TODAY)
		self.tick("03:15")
		self.tick("09:00")
		self.assertEqual(self.closed(), [YESTERDAY])
		self.assertEqual(len(charges(res.name, "Room")), 1)
		logs = self.logs()
		self.assertEqual([(r.status, r.run_trigger) for r in logs],
		                 [("Closed", "Scheduled")])
		self.assertEqual(str(logs[0].business_date), YESTERDAY)
		self.assertTrue(logs[0].audit)

	# 2 - auto off: the scheduler never closes it
	def test_auto_off_is_never_closed_by_the_scheduler(self):
		self.setting("night_audit_auto", 0)
		for t in ("03:00", "06:00", "23:45"):
			self.tick(t)
		self.assertNotIn(PROP_A, self.calls)
		self.assertEqual(self.bd(), YESTERDAY)
		# B, on the defaults, closed as usual
		self.assertEqual(self.bd(PROP_B), TODAY)

	# 3 - a custom time, and the grace delay
	def test_custom_time_and_grace(self):
		self.setting("night_audit_time", "05:30")
		self.setting("night_audit_grace_minutes", 30, PROP_B)
		for t in ("03:00", "03:15"):
			self.tick(t)
		self.assertEqual(self.bd(), YESTERDAY)
		self.assertEqual(self.bd(PROP_B), YESTERDAY)
		self.tick("03:30")
		self.tick("05:15")
		self.assertEqual(self.bd(), YESTERDAY)
		self.tick("05:30")
		self.assertEqual(self.bd(), TODAY)
		# B: the default 03:00 plus 30 minutes grace
		self.assertEqual(self.bd(PROP_B), TODAY)
		self.assertEqual(frappe.db.get_value("Night Audit Log", {"property": PROP_B},
		                                     "started_at"), get_datetime(f"{TODAY} 03:30:00"))

	# 4 - a second tick (or worker) never closes the day again; a held date
	# is tried once a day, not every 15 minutes
	def test_second_tick_does_not_close_again_or_re_alert(self):
		self.tick("03:00")
		self.tick("03:00")
		self.assertEqual(self.closed(), [YESTERDAY])
		self.assertEqual(self.calls.count(PROP_A), 1)
		# the lock: the row is taken FOR UPDATE before the run
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			frappe.db.set_value("Property", PROP_A, "business_date", YESTERDAY)
			frappe.db.delete("Night Audit Run", {"property": PROP_A})
			self.tick("03:15")
		self.assertTrue(any("FOR UPDATE" in str(c.args[0]) for c in sql.call_args_list))

	def test_held_date_is_retried_at_sixty_minutes(self):
		self.result = {"held": True, "business_date": YESTERDAY, "message": "held: open tills"}
		self.tick("03:00")
		self.tick("03:15")
		self.tick("03:59")
		self.assertEqual(self.calls.count(PROP_A), 1)
		self.tick("04:00")
		self.assertEqual([r.status for r in self.logs()], ["Held", "Held"])
		self.assertEqual(self.logs()[0].message, "held: open tills")

	# 5 - three days behind: one day per tick, never past today
	def test_catch_up_one_day_per_tick(self):
		res = make_reservation(PROP_A, self.rt, d(-5), d(2),
		                       status="Checked In", room=self.room)
		frappe.db.set_value("Property", PROP_A, "business_date", d(-3))
		self.tick("03:00")
		self.assertEqual(self.bd(), d(-2))
		self.tick("03:15")
		self.assertEqual(self.bd(), d(-1))
		self.tick("03:30")
		self.assertEqual(self.bd(), TODAY)
		self.tick("03:45")
		self.tick("23:45")
		self.assertEqual(self.bd(), TODAY)
		self.assertEqual(self.closed(), [d(-3), d(-2), YESTERDAY])
		self.assertEqual(len(charges(res.name, "Room")), 3)
		self.assertEqual([r.status for r in self.logs()], ["Closed"] * 3)

	def test_never_closes_today_or_later(self):
		frappe.db.set_value("Property", PROP_A, "business_date", TODAY)
		self.tick("23:45")
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		self.tick("23:45")
		self.assertNotIn(PROP_A, self.calls)
		self.assertEqual(self.closed(), [])

	# 7 - manual run with auto off, same guards, logged
	def test_manual_run_with_auto_off(self):
		from kamra import api
		self.setting("night_audit_auto", 0)
		self.site_clock("10:00")
		out = api.run_night_audit(PROP_A)
		self.assertEqual(out["business_date"], YESTERDAY)
		self.assertEqual(self.bd(), TODAY)
		# closing today immediately at 10:00 is refused by cutoff + cooldown
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-012"):
			api.run_night_audit(PROP_A)
		self.assertEqual(self.bd(), TODAY)
		# once the evening close window opens (22:00) and cooldown elapses, today may close
		self.site_clock("22:30")
		api.run_night_audit(PROP_A)
		self.assertEqual(self.bd(), d(1))
		with self.assertRaises(frappe.ValidationError):
			api.run_night_audit(PROP_A)
		self.assertEqual(self.bd(), d(1))
		self.assertEqual([(r.status, r.run_trigger) for r in self.logs()],
		                 [("Closed", "Manual"), ("Skipped", "Manual"),
		                  ("Closed", "Manual"), ("Skipped", "Manual")])
		self.assertIn("ahead of today", self.logs()[-1].message)

	# 8 - every run is logged; a failure alerts Hotel Admin, is not retried
	# every tick, and does not stop the other property
	def test_failure_is_logged_and_alerted(self):
		self.boom = True
		self.tick("03:00")
		self.tick("03:15")
		self.assertEqual(self.calls.count(PROP_A), 1)
		self.assertEqual(self.bd(), YESTERDAY)
		log = self.logs()
		self.assertEqual([r.status for r in log], ["Failed"])
		self.assertIn("boom", log[0].message)
		alerted = [c.args for c in self.alert.call_args_list if c.args[0] == PROP_A]
		self.assertEqual(len(alerted), 1)
		self.assertEqual(alerted[0][1], ("Hotel Admin",))
		titles = [c.kwargs.get("title") for c in self.log_error.call_args_list]
		self.assertIn(f"Night audit failed: {PROP_A}", titles)

	# 9 - two properties on different clocks close at their own 03:00
	def test_properties_close_on_their_own_clock(self):
		site = get_system_timezone()
		day = datetime.fromisoformat(f"{TODAY} 02:00")
		ahead = None
		for tz in ("Asia/Tokyo", "Asia/Kolkata", "Asia/Dubai", "Europe/Berlin",
		           "Europe/London", "America/Sao_Paulo", "America/New_York",
		           "America/Los_Angeles", "Pacific/Honolulu"):
			diff = (day.replace(tzinfo=ZoneInfo(site)).astimezone(ZoneInfo(tz))
			        .replace(tzinfo=None) - day)
			if timedelta(hours=1) <= diff <= timedelta(hours=6):
				ahead = tz
				break
		self.assertTrue(ahead, f"no test zone 1-6 h ahead of {site}")
		frappe.db.set_value("Property", PROP_B, "timezone", ahead)
		self.tick("02:00")  # B is past 03:00 on its clock, A is not
		self.assertEqual(self.bd(PROP_B), TODAY)
		self.assertEqual(self.bd(PROP_A), YESTERDAY)
		self.tick("03:00")
		self.assertEqual(self.bd(PROP_A), TODAY)

	# the settings page view
	def test_schedule_view(self):
		self.site_clock("01:00")
		out = na_mod.night_audit_schedule(PROP_A)
		self.assertEqual(out["next_run"], f"{TODAY} 03:00:00")
		self.assertEqual(out["business_date"], YESTERDAY)
		self.setting("night_audit_auto", 0)
		self.assertIsNone(na_mod.night_audit_schedule(PROP_A)["next_run"])

	# 11 - catch-up limit per property (night_audit_catch_up_days)
	def behind_alerts(self, prop=PROP_A):
		return [c.args for c in self.alert.call_args_list
		        if c.args[0] == prop and str(c.args[2]).startswith("Night audit behind")]

	def test_catch_up_limit_one_skips_two_days_behind(self):
		self.setting("night_audit_catch_up_days", 1)
		frappe.db.set_value("Property", PROP_A, "business_date", d(-2))
		self.tick("03:00")
		self.assertEqual(self.bd(), d(-2))
		self.assertEqual(self.closed(), [])
		logs = self.logs()
		self.assertEqual([(r.status, r.run_trigger) for r in logs], [("Skipped", "Scheduled")])
		self.assertIn("catches up 1 day on its own", logs[0].message)
		alerts = self.behind_alerts()
		self.assertEqual(len(alerts), 1)
		self.assertEqual(alerts[0][1], ("Hotel Admin", "Finance"))
		self.assertIn("catches up 1 day on its own", alerts[0][3])

	def test_catch_up_limit_five_runs_four_days_behind(self):
		self.setting("night_audit_catch_up_days", 5)
		frappe.db.set_value("Property", PROP_A, "business_date", d(-4))
		self.tick("03:00")
		self.assertEqual(self.bd(), d(-3))
		self.assertEqual(self.closed(), [d(-4)])
		self.assertEqual([r.status for r in self.logs()], ["Closed"])
		self.assertEqual(self.behind_alerts(), [])

	def test_catch_up_limit_unset_behaves_as_three(self):
		self.assertEqual(settings.get_setting(PROP_A, "night_audit_catch_up_days"), 3)
		frappe.db.set_value("Property", PROP_A, "business_date", d(-4))
		self.tick("03:00")
		self.assertEqual(self.bd(), d(-4))
		self.assertIn("catches up 3 days on its own", self.logs()[0].message)
		# property B, also unset, three days behind still closes
		frappe.db.set_value("Property", PROP_B, "business_date", d(-3))
		self.tick("03:15")
		self.assertEqual(self.bd(PROP_B), d(-2))

	def test_catch_up_limit_is_validated(self):
		for bad, word in ((0, "below"), (8, "above")):
			with self.assertRaisesRegex(frappe.ValidationError, f"Catch up at most can't be {word}"):
				settings.save_settings(PROP_A, "front-desk", {"night_audit_catch_up_days": bad})
		settings.save_settings(PROP_A, "front-desk", {"night_audit_catch_up_days": 7})
		self.assertEqual(settings.get_setting(PROP_A, "night_audit_catch_up_days"), 7)

	def test_catch_up_limit_editors(self):
		from kamra.tests.audit_fixtures import ensure_user
		rev = ensure_user("ut.na.revenue@example.com", ["Revenue Manager"])
		admin = ensure_user("ut.na.hoteladmin@example.com", ["Hotel Admin"])
		frappe.set_user(rev)  # nosemgrep: frappe-setuser -- acting as the persona
		with self.assertRaises(frappe.PermissionError):
			settings.save_settings(PROP_A, "front-desk", {"night_audit_catch_up_days": 1})
		frappe.set_user(admin)  # nosemgrep: frappe-setuser -- acting as the persona
		out = settings.save_settings(PROP_A, "front-desk", {"night_audit_catch_up_days": 1})
		self.assertEqual(out["changed"], ["night_audit_catch_up_days"])
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- restore
		self.assertEqual(settings.get_setting(PROP_A, "night_audit_catch_up_days"), 1)
		self.assertEqual(settings.SETTINGS["night_audit_catch_up_days"][1].store, "kv")

	# 12 - a stored limit that is not a whole number from 1 to 7 (written
	# around save_settings) stops the scheduled audit instead of guessing
	def test_invalid_catch_up_limit_stops_the_scheduled_audit(self):
		messages = set()
		for bad in (0, -1, 8, 99, "abc", True):
			with self.subTest(stored=bad):
				# a run left by an earlier value would read as a stuck date
				frappe.db.delete("Night Audit Run", {"property": PROP_A})
				frappe.db.delete("Night Audit Log", {"property": PROP_A})
				frappe.db.set_value("Property", PROP_A, "business_date", YESTERDAY)
				self.alert.reset_mock()
				self.setting("night_audit_catch_up_days", bad)
				self.tick("03:00")
				self.assertEqual(self.bd(), YESTERDAY)
				self.assertEqual(self.closed(), [])
				logs = self.logs()
				self.assertEqual([(r.status, r.run_trigger) for r in logs],
				                 [("Skipped", "Scheduled")])
				msg = logs[0].message
				# names the setting and where it is stored
				self.assertIn("Catch up at most (night_audit_catch_up_days)", msg)
				self.assertIn(f"Property Setting {PROP_A}::night_audit_catch_up_days", msg)
				messages.add(msg)
				alerts = [c.args for c in self.alert.call_args_list if c.args[0] == PROP_A]
				self.assertEqual(len(alerts), 1)
				self.assertEqual(alerts[0][1], ("Hotel Admin",))
				self.assertTrue(str(alerts[0][2]).startswith("Night audit stopped"))
				self.assertIn(msg, alerts[0][3])
				# the other property, on the default, still closed
				self.assertEqual(self.bd(PROP_B), TODAY)
		# one message for every bad value: the value itself is never in it
		self.assertEqual(len(messages), 1)

	def test_empty_catch_up_limit_behaves_as_three(self):
		self.setting("night_audit_catch_up_days", "")
		frappe.db.set_value("Property", PROP_A, "business_date", d(-3))
		self.tick("03:00")
		self.assertEqual(self.bd(), d(-2))
		frappe.db.set_value("Property", PROP_A, "business_date", d(-4))
		frappe.db.delete("Night Audit Log", {"property": PROP_A})
		self.tick("03:15")
		self.assertEqual(self.bd(), d(-4))
		self.assertIn("catches up 3 days on its own", self.logs()[0].message)

	def test_unset_catch_up_limit_falls_back_to_the_constant(self):
		self.assertEqual(settings.SETTINGS["night_audit_catch_up_days"][1].default,
		                 folio_mod.NIGHTLY_CATCH_UP_DAYS)
		with patch.object(folio_mod, "NIGHTLY_CATCH_UP_DAYS", 1):
			frappe.db.set_value("Property", PROP_A, "business_date", d(-2))
			self.tick("03:00")
		self.assertEqual(self.bd(), d(-2))
		self.assertIn("catches up 1 day on its own", self.logs()[0].message)

	def test_day_counts_are_singular_for_one(self):
		self.assertEqual(folio_mod._days(1), "1 day")
		self.assertEqual(folio_mod._days(2), "2 days")
		# the only way to be 1 day behind and over the limit: a limit of 0
		with patch.object(folio_mod, "NIGHTLY_CATCH_UP_DAYS", 0):
			self.tick("03:00")
		self.assertEqual(self.bd(), YESTERDAY)
		msg = self.logs()[0].message
		self.assertIn(", 1 day behind today", msg)
		self.assertIn("catches up 0 days on its own", msg)

	def test_scheduled_gl_refusals_alert_once_per_fingerprint(self):
		check = dict(key="gl_control_tieout", title="GL", action="Review", count=1,
		             category="2", remedy="Close Pool till", fingerprint="abcdef0123456789")
		with patch.object(na_mod, "check_gl_control_tieout", return_value=check):
			for code in ("HSP-NA-GL-003", "HSP-TIEOUT-GATE-001"):
				def refuse():
					frappe.throw(f"[{code}] Refused")
				for _ in range(2):
					out = na_mod.record_run(PROP_A, "Scheduled", refuse)
					self.assertTrue(out["held"])
					self.assertIn(code, out["message"])
				args = self.alert.call_args.args
				self.assertEqual(set(args[1]), {"Night Auditor", "Accounts Manager", "Finance", "Hotel Admin"})
				for field in (code, check["category"], check["fingerprint"], check["remedy"]):
					self.assertIn(field, args[-1])
				check["fingerprint"] = "fedcba9876543210"
		self.assertEqual(self.alert.call_count, 2)
		self.assertEqual([r.status for r in self.logs()], ["Held"] * 4)

	def test_hold_state_only_suppresses_consecutive_identical_blockers(self):
		till = dict(key="open_tills", title="Tills", action="Close till", count=1, items=[])
		gl = dict(key="gl_control_tieout", title="GL", action="Review", count=1, fingerprint="proof", category="2")
		for include_gl, session, expected in [
			(False, "A", 1), (False, "A", 1), (True, "A", 2), (True, "B", 3), (True, "A", 4)
		]:
			till["items"] = [{"session": session}]
			blockers = [till, gl] if include_gl else [till]
			na_mod.record_run(PROP_A, "Scheduled", lambda: na_mod.hold_and_alert(PROP_A, YESTERDAY, blockers))
			with self.subTest(include_gl=include_gl, session=session, expected=expected):
				self.assertEqual(self.alert.call_count, expected)

	def test_a_new_or_changed_closing_failure_alerts_again(self):
		till = dict(key="open_tills", title="Tills", action="Close till", count=1,
		            items=[{"session": "UT-OPE-1", "source": "outlet"}])
		failed = []
		exists, get_all = frappe.db.exists, frappe.get_all

		def has_pos(doctype, name=None, *args, **kwargs):
			return (doctype, name) == ("DocType", "POS Closing Entry") or exists(doctype, name, *args, **kwargs)

		def read(doctype, *args, **kwargs):
			return list(failed) if doctype == "POS Closing Entry" else get_all(doctype, *args, **kwargs)

		with patch.object(frappe.db, "exists", side_effect=has_pos), patch.object(frappe, "get_all", side_effect=read):
			for error, expected in ((None, 1), (None, 1), ("Flour is short", 2), ("Flour is short", 2), ("Sugar is short", 3)):
				failed[:] = [frappe._dict(name="UT-CLO-1", pos_opening_entry="UT-OPE-1", error_message=error)] if error else []
				na_mod.record_run(PROP_A, "Scheduled", lambda: na_mod.hold_and_alert(PROP_A, YESTERDAY, [till]))
				with self.subTest(error=error, expected=expected):
					self.assertEqual(self.alert.call_count, expected)
					self.assertIn(error or "Tills: 1", self.alert.call_args.args[-1])
		self.assertIn("Sugar is short", self.logs()[-1].message)

	def test_bridge_refusal_code_is_in_precheck_hold(self):
		payload = {"status": "Variance", "controls": [{"status": "Variance"}], "category": "2",
		           "approvable": True, "error_code": "HSP-NA-GL-004"}
		with patch.object(na_mod, "_fetch_gl_control_tieout", return_value=payload):
			check = na_mod.check_gl_control_tieout(PROP_A, YESTERDAY)
			result = na_mod.hold_and_alert(PROP_A, YESTERDAY, [check])
		self.assertIn(payload["error_code"], result["message"])
		self.assertIn(payload["error_code"], self.alert.call_args.args[-1])

	def test_close_gate_remedy_in_hold(self):
		with patch.object(na_mod, "_fetch_gl_control_tieout", return_value={"status":"Balanced", "in_balance":True}), patch.object(
			na_mod, "_fetch_close_gate_tieout", create=True, return_value={"status":"Unverified", "category":"1a", "remedy":"Verify the voucher"}
		):
			check = na_mod.check_gl_control_tieout(PROP_A, YESTERDAY)
			result = na_mod.hold_and_alert(PROP_A, YESTERDAY, [check])
		self.assertIn("Verify the voucher", result["message"])

	def test_closed_log_allows_recovery_without_reposting(self):
		self.tick("03:00")
		frappe.db.set_value("Property", PROP_A, "business_date", YESTERDAY)
		self.tick("03:15")
		self.assertEqual(self.bd(), TODAY)
		self.assertEqual(self.calls.count(PROP_A), 1)
		self.assertEqual(self.closed(), [YESTERDAY])

	def test_legacy_hold_tracks_control_and_total_amounts(self):
		summary = {"status": "Variance", "controls": [{"account": "Clearing", "key": "clearing", "status": "Variance", "variance": 1}], "total_variance": 1}
		with patch.object(na_mod, "_fetch_gl_control_tieout", return_value=summary):
			for value, total, expected in [(1, 1, 1), ("1.00", "1.0", 1), (999, 1, 2), (999, 999, 3)]:
				summary["controls"][0]["variance"] = value
				summary["total_variance"] = total
				check = na_mod.check_gl_control_tieout(PROP_A, YESTERDAY)
				na_mod.record_run(PROP_A, "Scheduled", lambda: na_mod.hold_and_alert(PROP_A, YESTERDAY, [check]))
				with self.subTest(value=value, total=total):
					self.assertEqual(self.alert.call_count, expected)

	def test_held_retry_crosses_midnight_before_daily_due_time(self):
		self.setting("night_audit_time", "23:45")
		self.result = {"held": True, "business_date": YESTERDAY}
		self.tick("23:45")
		with patch(__name__ + ".TODAY", d(1)):
			self.tick("00:30")
			self.assertEqual(self.calls.count(PROP_A), 1)
			self.tick("00:45")
		self.assertEqual(self.calls.count(PROP_A), 2)

	def test_midnight_grace_deadline_across_two_days_of_ticks(self):
		self.assert_midnight_schedule(30, "00:15")

	def test_last_quarter_hour_grace_across_two_days_of_ticks(self):
		self.assert_midnight_schedule(10, "00:00")

	def assert_midnight_schedule(self, grace, expected):
		self.setting("night_audit_time", "23:45")
		self.setting("night_audit_grace_minutes", grace)
		self.setting("night_audit_auto", 0, PROP_B)
		predicted = na_mod.next_auto_run(PROP_A, YESTERDAY, get_datetime(f"{YESTERDAY} 23:45:00"))
		for day in (TODAY, d(1)):
			with patch(__name__ + ".TODAY", day):
				for minute in range(0, 24 * 60, 15):
					self.tick(f"{minute // 60:02d}:{minute % 60:02d}")
		starts = frappe.get_all("Night Audit Log", filters={"property": PROP_A, "status": "Closed"},
		                        pluck="started_at", order_by="started_at")
		self.assertEqual(starts, [get_datetime(f"{day} {expected}:00") for day in (TODAY, d(1))])
		self.assertEqual(get_datetime(predicted), starts[0])

	def test_close_replay_logs_the_closed_business_date(self):
		self.tick("03:00")
		result = na_mod.record_run(PROP_A, "Manual", lambda: folio_mod.run_night_audit(PROP_A, YESTERDAY))
		self.assertTrue(result["already_ran"])
		log = next(row for row in self.logs() if row.status == "Skipped")
		self.assertEqual((str(log.business_date), log.audit), (YESTERDAY, result["audit"]))
		self.assertEqual(result["business_date"], YESTERDAY)
		self.assertEqual(self.bd(), TODAY)

	def test_late_manager_notes_leave_current_draft_intact(self):
		self.tick("03:00")
		na_mod.eod_progress(PROP_A, notes="Current notes")
		with self.assertRaises(frappe.ValidationError):
			na_mod.eod_progress(PROP_A, notes="Earlier notes", business_date=YESTERDAY)
		draft = na_mod._draft(PROP_A, TODAY)
		self.assertEqual(frappe.db.get_value("Night Audit Run", draft, "auditor_notes"), "Current notes")

	def test_next_run_shows_spilled_grace_for_current_and_overdue_dates(self):
		self.setting("night_audit_time", "23:45")
		self.setting("night_audit_grace_minutes", 30)
		now = get_datetime(f"{TODAY} 00:00:00")
		for bd, due_day in ((YESTERDAY, TODAY), (TODAY, d(1))):
			with self.subTest(bd=bd):
				self.assertEqual(na_mod.next_auto_run(PROP_A, bd, now), f"{due_day} 00:15:00")

	def test_held_retry_uses_creation_when_start_time_is_missing(self):
		self.result = {"held": True, "business_date": YESTERDAY}
		self.tick("03:00")
		log = frappe.db.get_value("Night Audit Log", {"property": PROP_A})
		frappe.db.set_value("Night Audit Log", log, {"started_at": None, "creation": f"{TODAY} 03:00:00"})
		now = get_datetime(f"{TODAY} 03:30:00")
		with patch.object(folio_mod, "now_datetime", return_value=now):
			self.assertEqual(na_mod.next_auto_run(PROP_A, YESTERDAY, now), f"{TODAY} 04:00:00")
		self.tick("03:45")
		self.assertEqual(self.calls.count(PROP_A), 1)
		self.tick("04:00")
		self.assertEqual(self.calls.count(PROP_A), 2)

	def test_next_auto_run_waits_for_day_to_be_eligible(self):
		now = get_datetime(f"{TODAY} 02:00:00")
		for offset in (0, 2):
			with self.subTest(offset=offset):
				self.assertEqual(na_mod.next_auto_run(PROP_A, d(offset), now), f"{d(offset + 1)} 03:00:00")

	def test_next_auto_run_shows_hourly_retry_after_midnight(self):
		self.setting("night_audit_time", "23:45")
		self.result = {"held": True, "business_date": YESTERDAY}
		self.tick("23:45")
		now = get_datetime(f"{d(1)} 00:15:00")
		with patch.object(folio_mod, "now_datetime", return_value=now):
			self.assertEqual(na_mod.next_auto_run(PROP_A, YESTERDAY, now), f"{d(1)} 00:45:00")

	def test_unsent_hold_marker_is_retried_until_delivery(self):
		block = dict(key="open_tills", title="Tills", action="Close till", count=1)
		self.alert.side_effect = [0, 1]
		for expected in (False, True, False):
			result = na_mod.record_run(PROP_A, "Scheduled", lambda: na_mod.hold_and_alert(PROP_A, YESTERDAY, [block]))
			self.assertEqual(bool(result["alert_fingerprint"]), expected)
		self.assertEqual(self.alert.call_count, 2)

	def test_gl_approval_refuses_a_previous_business_date(self):
		self.tick("03:00")
		draft = na_mod._draft(PROP_A, TODAY, create=True)
		before = frappe.db.get_value("Night Audit Run", draft, "acknowledgements")
		with self.assertRaisesRegex(frappe.ValidationError, "business date"):
			na_mod.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed yesterday", business_date=YESTERDAY)
		self.assertEqual(frappe.db.get_value("Night Audit Run", draft, "acknowledgements"), before)

	def test_replayed_close_returns_prior_figures_and_current_open_date(self):
		make_reservation(PROP_A, self.rt, d(-2), d(2), status="Checked In", room=self.room)
		first = folio_mod.run_night_audit(PROP_A, YESTERDAY)
		self.assertGreater(first["amount_posted"], 0)
		frappe.db.set_value("Property", PROP_A, "business_date", d(1))
		replay = folio_mod.run_night_audit(PROP_A, YESTERDAY)
		self.assertEqual(replay["next_business_date"], d(1))
		for key in ("audit", "business_date", "room_charges_posted", "amount_posted", "fixed_charges_posted",
		            "package_elements_posted", "no_shows_flagged"):
			self.assertEqual(replay[key], first[key], key)

	def test_wizard_session_reports_recovery_permission(self):
		for role, expected in (("Accounts Manager", False), ("Finance", True)):
			with self.subTest(role=role), patch.object(frappe, "get_roles", return_value=[role]):
				self.assertEqual(na_mod._eod_state(PROP_A)["can_recover"], expected)

	def test_spring_gap_daily_deadline_for_display_and_execution(self):
		day, bd = "2026-03-08", "2026-03-07"
		frappe.db.set_value("Property", PROP_A, {"business_date": bd, "timezone": "America/New_York"})
		self.setting("night_audit_time", "02:30")
		self.setting("night_audit_auto", 0, PROP_B)
		self.result = {"held": True, "business_date": bd}
		with patch(__name__ + ".TODAY", day), patch("frappe.utils.get_system_timezone", return_value="America/New_York"):
			for now in (get_datetime(bd + " 18:00:00"), get_datetime(day + " 01:45:00")):
				with self.subTest(now=now):
					self.assertEqual(na_mod.next_auto_run(PROP_A, bd, now), day + " 03:00:00")
			for tick in ("03:00", "03:15"):
				frappe.db.delete("Night Audit Log", {"property": PROP_A})
				self.calls.clear()
				self.tick(tick)
				with self.subTest(tick=tick):
					self.assertEqual(self.calls, [PROP_A])

	def test_held_retry_waits_sixty_elapsed_minutes_over_spring_forward(self):
		day, bd = "2026-03-08", "2026-03-07"
		frappe.db.set_value("Property", PROP_A, {"business_date": bd, "timezone": "America/New_York"})
		self.setting("night_audit_time", "01:45")
		self.setting("night_audit_auto", 0, PROP_B)
		self.result = {"held": True, "business_date": bd}
		with patch(__name__ + ".TODAY", day), patch("frappe.utils.get_system_timezone", return_value="America/New_York"):
			self.tick("01:45")
			self.assertEqual(self.calls.count(PROP_A), 1)
			now = get_datetime(day + " 01:45:00")
			with patch.object(folio_mod, "now_datetime", return_value=now), self.subTest(display=True):
				self.assertEqual(na_mod.next_auto_run(PROP_A, bd, now), day + " 03:45:00")
			for tick in ("03:00", "03:15", "03:30"):
				self.tick(tick)
				with self.subTest(tick=tick):
					self.assertEqual(self.calls.count(PROP_A), 1)
			self.tick("03:45")
			self.assertEqual(self.calls.count(PROP_A), 2)

	def test_held_retry_remembers_which_repeated_hour_was_logged(self):
		bd = "2026-10-31"
		frappe.db.set_value("Property", PROP_A, {"business_date": bd, "timezone": "America/New_York"})
		self.setting("night_audit_time", "00:00")
		now = datetime(2026, 11, 1, 1, 45, fold=1)
		with patch("frappe.utils.get_system_timezone", return_value="America/New_York"):
			for fold, expected in ((0, "02:00:00"), (1, "02:45:00")):
				frappe.db.delete("Night Audit Log", {"property": PROP_A})
				with patch.object(na_mod, "now_datetime", return_value=now.replace(fold=fold)):
					na_mod.record_run(PROP_A, "Scheduled", lambda: {"held": True, "business_date": bd})
				with patch.object(folio_mod, "now_datetime", return_value=now), self.subTest(fold=fold):
					self.assertEqual(na_mod.next_auto_run(PROP_A, bd, now), "2026-11-01 " + expected)
