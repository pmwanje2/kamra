"""RED->GREEN tests for Kamra K-DAYCLOSE-1: SAP-aligned Business-Date Close Timing,
Stale-Tab CAS, FOR UPDATE NOWAIT serialization, DST-safe property-clock cutoff & UTC
cooldown, OB52 privileged 4-factor early-close override, telemetry & settings bounds.
"""

from __future__ import annotations

import json
import re
from contextlib import ExitStack
from datetime import date, datetime, time, timezone
from unittest.mock import patch

import frappe
from frappe.utils import get_datetime

from kamra import api, settings
from kamra import folio as folio_mod
from kamra import night_audit as na_mod
from kamra.ledger import ensure_default_transaction_codes
from kamra.tests.audit_fixtures import (
	AuditTestCase,
	charges,
	ensure_role,
	ensure_user,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)

PROP_DC = "UT DayClose Hotel"
PROP_AUCK = "UT Auckland DayClose"
FORBIDDEN_VENDOR_RE = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])",
	re.I,
)


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
	return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _refusal_of(exc: BaseException) -> dict:
	return getattr(exc, "day_close_refusal", None) or frappe.response.get("day_close_refusal") or {}


class DayCloseGuardTestCase(AuditTestCase):
	properties = (PROP_DC, PROP_AUCK)

	def setUp(self):
		super().setUp()
		frappe.local.lang = "en"
		ensure_default_transaction_codes()
		self._clock_stack: ExitStack | None = None
		self.addCleanup(self._stop_clock)
		self.addCleanup(settings.clear_cache)

		make_property(
			PROP_DC,
			country="Uganda",
			currency="UGX",
			timezone="Africa/Kampala",
			business_date="2026-12-11",
			gst_mode="Fixed",
			gst_rate_low=0,
			gst_rate_high=0,
			rates_include_tax=0,
		)
		frappe.db.delete("Property Setting", {"property": PROP_DC})
		settings.clear_cache(PROP_DC)
		self.rt = make_room_type(PROP_DC, "STD", base_price=150000)
		self.room = make_room(PROP_DC, self.rt, "201")

		self.front_desk = ensure_user("ut.dc.desk@example.test", ["Front Desk"])
		self.night_auditor = ensure_user("ut.dc.auditor@example.test", ["Night Auditor"])
		self.agent_user = ensure_user("ut.dc.agent@example.test", ["Kamra Agent"])
		self.finance_user = ensure_user("ut.dc.finance@example.test", ["Finance"])
		self.hotel_admin = ensure_user("ut.dc.admin@example.test", ["Hotel Admin"])
		self.sys_mgr = ensure_user("ut.dc.sysmgr@example.test", ["System Manager"])
		ensure_role("MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC")
		self.ob52_user = ensure_user(
			"ut.dc.ob52@example.test",
			["Night Auditor", "MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC"],
		)

	def _stop_clock(self):
		if self._clock_stack is not None:
			self._clock_stack.close()
			self._clock_stack = None

	def at_utc(self, instant: datetime, *, site_tz: str = "UTC"):
		"""Pin the site clock to an exact UTC instant (defaulting site TZ to UTC)."""
		self._stop_clock()
		stack = ExitStack()
		self._clock_stack = stack
		from zoneinfo import ZoneInfo

		site_local = instant.astimezone(ZoneInfo(site_tz)).replace(tzinfo=None)
		site_date = str(site_local.date())
		for target in (
			"frappe.utils.now_datetime",
			"kamra.folio.now_datetime",
			"kamra.night_audit.now_datetime",
		):
			stack.enter_context(patch(target, return_value=site_local))
		for target in ("kamra.folio.nowdate", "kamra.business_date.nowdate", "frappe.utils.nowdate"):
			stack.enter_context(patch(target, return_value=site_date))
		stack.enter_context(patch("frappe.utils.get_system_timezone", return_value=site_tz))
		return instant

	def as_user(self, user: str):
		class _Ctx:
			def __enter__(self_inner):
				self_inner.prev = frappe.session.user
				frappe.set_user(user)  # nosemgrep: frappe-setuser -- test persona
				return user

			def __exit__(self_inner, *exc):
				frappe.set_user(self_inner.prev)  # nosemgrep: frappe-setuser -- restore test persona

		return _Ctx()

	def bd(self, prop: str = PROP_DC) -> str:
		return str(frappe.db.get_value("Property", prop, "business_date"))

	def set_bd(self, value: str, prop: str = PROP_DC):
		frappe.db.set_value("Property", prop, "business_date", value)
		frappe.clear_document_cache("Property", prop)

	def kv(self, key: str, value, prop: str = PROP_DC):
		settings.write_kv(prop, key, value)
		settings.clear_cache(prop)

	# --- 1. Tankhill 03:05 EAT incident replay ------------------------------

	def test_tankhill_0305_eat_replay_blocks_stale_cas_and_early_fresh_close(self):
		"""Scheduled close of 2026-12-11 at 03:00:55 EAT rolls BD -> 2026-12-12.
		At 03:05:18 EAT:
		- Stale tab passing expected_business_date='2026-12-11' refuses HSP-NA-011
		  (HSP-NA-DATE-CONFLICT, TimestampMismatchError) carrying last_closed_audit.
		- Fresh tab passing expected_business_date='2026-12-12' refuses HSP-NA-012
		  (HSP-NA-EARLY-CLOSE-BLOCKED, recoverable=False).
		- Legacy caller omitting expected_business_date ALSO refuses HSP-NA-012.
		Zero room nights or breakage posted for 2026-12-12; BD stays 2026-12-12.
		"""
		res = make_reservation(PROP_DC, self.rt, "2026-12-10", "2026-12-14", status="Checked In", room=self.room)
		# Seed a daily package allowance for 2026-12-12 to prove zero breakage on 2026-12-12
		alw = frappe.get_doc({
			"doctype": "Reservation Package Allowance",
			"reservation": res.name,
			"property": PROP_DC,
			"business_date": "2026-12-12",
			"element_name": "Breakfast",
			"transaction_code": "1100",
			"allocated_amount": 38000,
			"consumed_amount": 0,
		}).insert(ignore_permissions=True)

		# 03:00:55 EAT = 00:00:55 UTC: scheduled close of 2026-12-11
		self.at_utc(_utc(2026, 12, 12, 0, 0, 55))
		sched = folio_mod.run_night_audit(PROP_DC, expected_business_date="2026-12-11", mode="scheduled")
		self.assertEqual(sched["business_date"], "2026-12-11")
		self.assertEqual(sched["next_business_date"], "2026-12-12")
		self.assertEqual(self.bd(), "2026-12-12")

		run_doc = frappe.get_doc("Night Audit Run", sched["audit"])
		self.assertEqual(get_datetime(run_doc.closed_at_utc), datetime(2026, 12, 12, 0, 0, 55))
		self.assertEqual(run_doc.closed_at_property_local, "2026-12-12T03:00:55+03:00")

		# 03:05:18 EAT = 00:05:18 UTC: Night Auditor tries to close
		self.at_utc(_utc(2026, 12, 12, 0, 5, 18))
		with self.as_user(self.night_auditor):
			# (a) Stale tab expecting 2026-12-11 -> HSP-NA-011 / TimestampMismatchError
			with self.assertRaises(frappe.TimestampMismatchError) as stale_err:
				api.run_night_audit(PROP_DC, expected_business_date="2026-12-11")
			self.assertIn("HSP-NA-011", str(stale_err.exception))
			self.assertNotRegex(str(stale_err.exception), FORBIDDEN_VENDOR_RE)
			refusal = _refusal_of(stale_err.exception)
			self.assertEqual(refusal.get("reason_code"), "HSP-NA-DATE-CONFLICT")
			self.assertEqual(refusal.get("stage"), "optimistic_lock_conflict")
			self.assertEqual(refusal["expected"]["current_business_date"], "2026-12-12")
			self.assertEqual(refusal["last_closed_audit"]["audit"], sched["audit"])
			self.assertEqual(refusal["last_closed_audit"]["run_trigger"], "Scheduled")

			# (b) Fresh tab expecting 2026-12-12 -> HSP-NA-012 / early blocked
			with self.assertRaises(frappe.ValidationError) as early_err:
				api.run_night_audit(PROP_DC, expected_business_date="2026-12-12")
			self.assertIn("HSP-NA-012", str(early_err.exception))
			self.assertNotRegex(str(early_err.exception), FORBIDDEN_VENDOR_RE)
			early_refusal = _refusal_of(early_err.exception)
			self.assertEqual(early_refusal.get("reason_code"), "HSP-NA-EARLY-CLOSE-BLOCKED")
			self.assertIs(early_refusal.get("recoverable"), False)
			self.assertEqual(early_refusal["expected"]["eligible_at_local"], "2026-12-12T22:00:00+03:00")

			# (c) Legacy v1 caller omitting expected_business_date -> STILL blocked HSP-NA-012
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-012"):
				api.run_night_audit(PROP_DC)

		# Zero postings for 2026-12-12, zero breakage settled, BD unchanged
		self.assertEqual(self.bd(), "2026-12-12")
		self.assertEqual(frappe.db.count("Night Audit Run", {"property": PROP_DC, "status": ("!=", "Draft")}), 1)
		room_charges = charges(res.name, "Room")
		self.assertEqual([str(c.posting_date) for c in room_charges], ["2026-12-11"])
		alw.reload()
		self.assertNotEqual(alw.status, "Settled")
		self.assertEqual(float(alw.breakage_amount or 0), 0.0)

	# --- 2. Timezone & DST edge cases ---------------------------------------

	def test_timezone_and_dst_cutoff_and_cooldown_math(self):
		"""Verify aware_property_now and resolve_local_cutoff_utc across Africa/Kampala,
		UTC, America/New_York (spring-forward & fall-back fold=1), America/Asuncion
		(midnight DST gap), and Pacific/Auckland (UTC+13 vs UTC server)."""
		from kamra import day_close_guard as guard

		# Africa/Kampala (UTC+3)
		u, loc = guard.aware_property_now("Africa/Kampala", _utc(2026, 12, 12, 0, 5, 18))
		self.assertEqual(u.isoformat(), "2026-12-12T00:05:18+00:00")
		self.assertEqual(loc.isoformat(), "2026-12-12T03:05:18+03:00")

		# UTC
		u_cut, l_cut = guard.resolve_local_cutoff_utc(date(2026, 12, 12), time(22, 0), "UTC")
		self.assertEqual(u_cut, _utc(2026, 12, 12, 22, 0))
		self.assertEqual(l_cut.isoformat(), "2026-12-12T22:00:00+00:00")

		# America/New_York fall-back (2026-11-01 01:30 occurs twice: EDT 05:30Z and EST 06:30Z).
		# Fail-closed rule: fold=1 chooses the LATER instant (06:30Z = 01:30-05:00).
		fb_utc, fb_loc = guard.resolve_local_cutoff_utc(date(2026, 11, 1), time(1, 30), "America/New_York")
		self.assertEqual(fb_utc, _utc(2026, 11, 1, 6, 30))
		self.assertEqual(fb_loc.isoformat(), "2026-11-01T01:30:00-05:00")
		self.assertEqual(fb_loc.fold, 1)

		# America/New_York spring-forward (2026-03-08 02:00..02:59 does not exist).
		# Nonexistent 02:30 advances to first valid post-gap instant (03:00 EDT = 07:00Z).
		sf_utc, sf_loc = guard.resolve_local_cutoff_utc(date(2026, 3, 8), time(2, 30), "America/New_York")
		self.assertEqual(sf_utc, _utc(2026, 3, 8, 7, 0))
		self.assertEqual(sf_loc.isoformat(), "2026-03-08T03:00:00-04:00")

		# America/Asuncion midnight DST spring-forward gap (2024-10-06 00:00..00:59 skipped -> 01:00-03:00 = 04:00Z)
		asu_utc, asu_loc = guard.resolve_local_cutoff_utc(date(2024, 10, 6), time(0, 0), "America/Asuncion")
		self.assertEqual(asu_utc, _utc(2024, 10, 6, 4, 0))
		self.assertEqual(asu_loc.isoformat(), "2024-10-06T01:00:00-03:00")

		# UTC cooldown across America/New_York fall-back: closed at 05:30Z (01:30 EDT),
		# 90 real minutes later is 07:00Z (02:00 EST) -> STILL inside 120-min cooldown!
		# 120 real minutes later is 07:30Z (02:30 EST) -> cooldown elapsed!
		ny_prop = make_property(
			PROP_AUCK,
			country="United States",
			currency="USD",
			timezone="America/New_York",
			business_date="2026-11-01",
		)
		frappe.get_doc({
			"doctype": "Night Audit Run",
			"property": ny_prop,
			"business_date": "2026-10-31",
			"status": "Completed",
			"run_trigger": "Manual",
			"closed_at_utc": datetime(2026, 11, 1, 5, 30, 0),
			"closed_at_property_local": "2026-11-01T01:30:00-04:00",
		}).insert(ignore_permissions=True)
		ctx_90 = guard.build_close_context(ny_prop, now_utc=_utc(2026, 11, 1, 7, 0))
		self.assertEqual(ctx_90["last_closed_audit"]["elapsed_minutes"], 90)
		self.assertEqual(ctx_90["close_window"]["cooldown_until_utc"], "2026-11-01T07:30:00Z")

	def test_pacific_auckland_vs_utc_server_never_leaks_server_nowdate(self):
		"""At 2026-12-12 20:00 UTC, server nowdate() is 2026-12-12, while Pacific/Auckland
		(UTC+13) is already 2026-12-13 09:00+13:00.
		- Closing 2026-12-12 must succeed as catching_up (D < C_property).
		- Closing 2026-12-13 must refuse HSP-NA-012 (D == C_property, 09:00 < 22:00).
		- Closing 2026-12-14 must refuse HSP-NA-015 (D > C_property, future).
		"""
		make_property(
			PROP_AUCK,
			country="New Zealand",
			currency="NZD",
			timezone="Pacific/Auckland",
			business_date="2026-12-12",
		)
		self.at_utc(_utc(2026, 12, 12, 20, 0, 0), site_tz="UTC")

		pre = na_mod.night_audit_precheck(PROP_AUCK)
		self.assertEqual(pre["property_timezone"], "Pacific/Auckland")
		self.assertEqual(pre["property_date"], "2026-12-13")
		self.assertEqual(pre["close_window"]["state"], "catching_up")

		# Closing 2026-12-12 succeeds (catching_up on Auckland clock, even though server date == 2026-12-12!)
		res = api.run_night_audit(PROP_AUCK, expected_business_date="2026-12-12")
		self.assertEqual(res["business_date"], "2026-12-12")
		self.assertEqual(res["next_business_date"], "2026-12-13")

		# Closing 2026-12-13 at 09:00+13:00 is early_blocked (NOT future_blocked, proving server date did not leak!)
		with self.assertRaises(frappe.ValidationError) as err_early:
			api.run_night_audit(PROP_AUCK, expected_business_date="2026-12-13")
		self.assertIn("HSP-NA-012", str(err_early.exception))

		# 2026-12-14 is future on Auckland clock -> HSP-NA-015
		self.set_bd("2026-12-14", PROP_AUCK)
		with self.assertRaises(frappe.ValidationError) as err_future:
			api.run_night_audit(PROP_AUCK, expected_business_date="2026-12-14")
		self.assertIn("HSP-NA-015", str(err_future.exception))

	# --- 3. Multi-day catch-up & late-night double-click proof --------------

	def test_three_day_catch_up_unblocked_then_fourth_click_blocked_by_cutoff_and_cooldown(self):
		"""3-day catch-up (C-3, C-2, C-1) succeeds back-to-back with zero cooldown friction.
		Immediate 4th click (D = C) at 10:02 EAT is blocked (HSP-NA-012).
		Late-night catch-up finishing C-1 at 22:15 EAT STILL blocks accidental 4th click
		on D = C at 22:16 EAT via the 120-min UTC cooldown!"""
		self.set_bd("2026-12-09")

		# 10:00 EAT = 07:00 UTC on 2026-12-12
		self.at_utc(_utc(2026, 12, 12, 7, 0, 0))
		with self.as_user(self.night_auditor):
			r1 = api.run_night_audit(PROP_DC, expected_business_date="2026-12-09")
			self.assertEqual(r1["next_business_date"], "2026-12-10")
			self.at_utc(_utc(2026, 12, 12, 7, 0, 30))
			r2 = api.run_night_audit(PROP_DC, expected_business_date="2026-12-10")
			self.assertEqual(r2["next_business_date"], "2026-12-11")
			self.at_utc(_utc(2026, 12, 12, 7, 1, 0))
			r3 = api.run_night_audit(PROP_DC, expected_business_date="2026-12-11")
			self.assertEqual(r3["next_business_date"], "2026-12-12")

			# Accidental 4th click at 10:02 EAT on D = C -> blocked by cutoff AND cooldown
			self.at_utc(_utc(2026, 12, 12, 7, 2, 0))
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-012"):
				api.run_night_audit(PROP_DC, expected_business_date="2026-12-12")

		# Late-night catch-up proof: reset to 2026-12-11, close it at 22:15 EAT (19:15 UTC)
		frappe.db.delete("Night Audit Run", {"property": PROP_DC, "business_date": "2026-12-11"})
		self.set_bd("2026-12-11")
		self.at_utc(_utc(2026, 12, 12, 19, 15, 0))
		with self.as_user(self.night_auditor):
			r_late = api.run_night_audit(PROP_DC, expected_business_date="2026-12-11")
			self.assertEqual(r_late["next_business_date"], "2026-12-12")

			# 1 minute later (22:16 EAT = 19:16 UTC): past 22:00 cutoff, STILL caught by 120-min cooldown!
			self.at_utc(_utc(2026, 12, 12, 19, 16, 0))
			with self.assertRaises(frappe.ValidationError) as cooldown_err:
				api.run_night_audit(PROP_DC, expected_business_date="2026-12-12")
			self.assertIn("HSP-NA-012", str(cooldown_err.exception))
			ref = _refusal_of(cooldown_err.exception)
			self.assertEqual(ref["expected"]["cooldown_until_local"], "2026-12-13T00:15:00+03:00")
			self.assertEqual(ref["expected"]["eligible_at_local"], "2026-12-13T00:15:00+03:00")
			self.assertEqual(self.bd(), "2026-12-12")

	# --- 4. Future date hard block ------------------------------------------

	def test_future_date_hard_block_even_with_override_and_sys_manager(self):
		"""D > C refuses HSP-NA-015 even when System Manager passes full 4-factor override."""
		self.set_bd("2026-12-13")
		self.at_utc(_utc(2026, 12, 12, 20, 0, 0))  # 23:00 EAT on 2026-12-12

		with self.as_user(self.sys_mgr):
			pre = na_mod.night_audit_precheck(PROP_DC)
			self.assertEqual(pre["close_window"]["state"], "future_blocked")
			self.assertIs(pre["close_window"]["early_close_override_allowed"], False)

			with self.assertRaises(frappe.ValidationError) as err:
				api.run_night_audit(
					PROP_DC,
					expected_business_date="2026-12-13",
					early_close_override=1,
					early_close_reason_code="EMERGENCY_EARLY_CLOSE",
					early_close_rationale="Emergency early close attempt for future date",
					confirm_business_date="2026-12-13",
				)
			self.assertIn("HSP-NA-015", str(err.exception))
			ref = _refusal_of(err.exception)
			self.assertEqual(ref.get("reason_code"), "HSP-NA-FUTURE-DATE-BLOCKED")
			self.assertIs(ref.get("recoverable"), False)
			self.assertEqual(self.bd(), "2026-12-13")

	# --- 5. OB52 role ceiling & 4-factor early-close override ---------------

	def test_ob52_role_ceiling_denies_operational_roles_even_if_setting_tampered(self):
		"""Front Desk, Night Auditor, Kamra Agent are always denied early_close_override=1
		with HSP-NA-013 (PermissionError, expected/next stripped), even if Property Setting
		is directly tampered in DB."""
		self.set_bd("2026-12-12")
		self.at_utc(_utc(2026, 12, 12, 7, 0, 0))  # 10:00 EAT

		# Directly tamper KV row to attempt granting operational roles override access
		self.kv("na_early_close_override_roles", "Front Desk, Night Auditor, Kamra Agent")

		for user in (self.front_desk, self.night_auditor, self.agent_user):
			with self.subTest(user=user), self.as_user(user):
				with self.assertRaises(frappe.PermissionError) as err:
					api.run_night_audit(
						PROP_DC,
						expected_business_date="2026-12-12",
						early_close_override=1,
						early_close_reason_code="SEASONAL_SHUTDOWN",
						early_close_rationale="Attempting unauthorized operational early close",
						confirm_business_date="2026-12-12",
					)
				self.assertIn("HSP-NA-013", str(err.exception))
				self.assertNotRegex(str(err.exception), FORBIDDEN_VENDOR_RE)
				ref = _refusal_of(err.exception)
				self.assertEqual(ref.get("reason_code"), "HSP-NA-EARLY-OVERRIDE-DENIED")
				self.assertEqual(ref.get("stage"), "permission_doctype")
				self.assertIs(ref.get("recoverable"), False)
				self.assertNotIn("expected", ref)
				self.assertNotIn("next", ref)

	def test_four_factor_override_validation_and_full_audit_side_effects(self):
		"""Finance / Hotel Admin fail on invalid reason/rationale (HSP-NA-014) or mismatched
		confirm_business_date (HSP-NA-018); succeed with all 4 factors and persist all
		override fields, Agent Action Log, Night Audit Log prefix, report_pack block,
		and leadership alert_staff()."""
		self.set_bd("2026-12-12")
		self.at_utc(_utc(2026, 12, 12, 7, 0, 0))  # 10:00 EAT (12h early vs 22:00 EAT)

		with self.as_user(self.finance_user):
			# Missing / invalid reason code -> HSP-NA-014
			for bad_code in (None, "", "NOT_A_REAL_CODE"):
				with self.subTest(bad_code=bad_code):
					with self.assertRaises(frappe.ValidationError) as err:
						api.run_night_audit(
							PROP_DC,
							expected_business_date="2026-12-12",
							early_close_override=1,
							early_close_reason_code=bad_code,
							early_close_rationale="Planned seasonal closure approved by GM",
							confirm_business_date="2026-12-12",
						)
					self.assertIn("HSP-NA-014", str(err.exception))

			# Short or junk rationale -> HSP-NA-014
			for bad_rat in ("", "too short", "aaaaaaaaaaaaaaa", "...............", "1111111111111111"):
				with self.subTest(bad_rat=bad_rat):
					with self.assertRaises(frappe.ValidationError) as err:
						api.run_night_audit(
							PROP_DC,
							expected_business_date="2026-12-12",
							early_close_override=1,
							early_close_reason_code="SEASONAL_SHUTDOWN",
							early_close_rationale=bad_rat,
							confirm_business_date="2026-12-12",
						)
					self.assertIn("HSP-NA-014", str(err.exception))

			# Missing or mismatched confirm_business_date -> HSP-NA-018
			for bad_confirm in (None, "", "2026-12-11", "2026-12-13"):
				with self.subTest(bad_confirm=bad_confirm):
					with self.assertRaises(frappe.ValidationError) as err:
						api.run_night_audit(
							PROP_DC,
							expected_business_date="2026-12-12",
							early_close_override=1,
							early_close_reason_code="SEASONAL_SHUTDOWN",
							early_close_rationale="Planned seasonal closure approved by GM",
							confirm_business_date=bad_confirm,
						)
					self.assertIn("HSP-NA-018", str(err.exception))
					self.assertEqual(_refusal_of(err.exception).get("reason_code"), "HSP-NA-CONFIRM-DATE-MISMATCH")

			# Valid 4-factor override succeeds!
			rationale = "Approved seasonal maintenance shutdown per GM memo #44"
			with patch.object(na_mod, "alert_staff", return_value=True) as alert_mock:
				out = api.run_night_audit(
					PROP_DC,
					expected_business_date="2026-12-12",
					early_close_override=1,
					early_close_reason_code="SEASONAL_SHUTDOWN",
					early_close_rationale=rationale,
					confirm_business_date="2026-12-12",
				)

		self.assertEqual(out["business_date"], "2026-12-12")
		self.assertEqual(out["next_business_date"], "2026-12-13")
		self.assertEqual(self.bd(), "2026-12-13")

		# 1. Night Audit Run fields persisted
		run = frappe.get_doc("Night Audit Run", out["audit"])
		self.assertEqual(get_datetime(run.closed_at_utc), datetime(2026, 12, 12, 7, 0, 0))
		self.assertEqual(run.closed_at_property_local, "2026-12-12T10:00:00+03:00")
		self.assertEqual(int(run.early_close_override), 1)
		self.assertEqual(run.early_close_reason_code, "SEASONAL_SHUTDOWN")
		self.assertEqual(run.early_close_rationale, rationale)

		# 2. Agent Action Log row recorded
		action_logs = frappe.get_all(
			"Agent Action Log",
			filters={
				"property": PROP_DC,
				"action_type": "night_audit_early_override",
				"reference_name": run.name,
			},
			fields=["actor", "rationale", "after_snapshot"],
		)
		self.assertEqual(len(action_logs), 1)
		self.assertEqual(action_logs[0].actor, self.finance_user)
		self.assertIn("SEASONAL_SHUTDOWN", action_logs[0].rationale)
		snap = json.loads(action_logs[0].after_snapshot)
		self.assertEqual(snap["reason_code"], "SEASONAL_SHUTDOWN")
		self.assertEqual(snap["minutes_early"], 720)

		# 3. Night Audit Log message prefixed
		na_logs = frappe.get_all(
			"Night Audit Log",
			filters={"property": PROP_DC, "audit": run.name},
			fields=["status", "message"],
		)
		self.assertEqual(len(na_logs), 1)
		self.assertEqual(na_logs[0].status, "Closed")
		self.assertTrue(
			na_logs[0].message.startswith("[EARLY-CLOSE OVERRIDE: SEASONAL_SHUTDOWN]"),
			na_logs[0].message,
		)

		# 4. Saved report_pack embeds early_close_override block
		pack = json.loads(run.report_pack)
		self.assertTrue(pack["early_close_override"]["override"])
		self.assertEqual(pack["early_close_override"]["reason_code"], "SEASONAL_SHUTDOWN")
		self.assertEqual(pack["early_close_override"]["rationale"], rationale)
		self.assertEqual(pack["early_close_override"]["actor"], self.finance_user)
		self.assertEqual(pack["early_close_override"]["minutes_early"], 720)

		# 5. Leadership alert_staff() invoked with Hotel Admin, Finance, Owner Approver
		alert_mock.assert_called_once()
		alert_prop, alert_roles, alert_subj, alert_body = alert_mock.call_args.args
		self.assertEqual(alert_prop, PROP_DC)
		self.assertEqual(set(alert_roles), {"Hotel Admin", "Finance", "Owner Approver"})
		self.assertNotRegex(alert_subj, FORBIDDEN_VENDOR_RE)
		self.assertNotRegex(alert_body, FORBIDDEN_VENDOR_RE)
		self.assertIn("SEASONAL_SHUTDOWN", alert_body)
		self.assertIn(rationale, alert_body)
		self.assertIn(self.finance_user, alert_body)

	def test_override_role_presets_and_ob52_catalog_role(self):
		"""Preset narrowing works strictly; MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC grants override."""
		self.set_bd("2026-12-12")
		self.at_utc(_utc(2026, 12, 12, 7, 0, 0))
		self.kv("na_early_close_override_roles", "Hotel Admin only")

		# Finance is denied when preset is Hotel Admin only
		with self.as_user(self.finance_user), self.assertRaisesRegex(frappe.PermissionError, "HSP-NA-013"):
			api.run_night_audit(
				PROP_DC,
				expected_business_date="2026-12-12",
				early_close_override=1,
				early_close_reason_code="EMERGENCY_EARLY_CLOSE",
				early_close_rationale="Emergency early close by finance under admin-only preset",
				confirm_business_date="2026-12-12",
			)

		# Holder of OB52 catalog role MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC is authorized
		with self.as_user(self.ob52_user), patch.object(na_mod, "alert_staff", return_value=True):
			out = api.run_night_audit(
				PROP_DC,
				expected_business_date="2026-12-12",
				early_close_override=1,
				early_close_reason_code="EMERGENCY_EARLY_CLOSE",
				early_close_rationale="Emergency cutover authorized by OB52 business catalog role",
				confirm_business_date="2026-12-12",
			)
		self.assertEqual(out["next_business_date"], "2026-12-13")

	# --- 6. Required expected_business_date & V1 transition safeguard -------

	def test_required_expected_business_date_and_v1_transition_safeguard(self):
		"""Explicit blank expected_business_date='' or require_expected_date=1 refuses HSP-NA-010,
		while legacy v1 caller omitting expected_business_date succeeds in eligible window."""
		self.set_bd("2026-12-12")
		self.at_utc(_utc(2026, 12, 12, 19, 30, 0))  # 22:30 EAT (eligible)

		with self.as_user(self.night_auditor):
			with self.assertRaises(frappe.ValidationError) as blank_err:
				api.run_night_audit(PROP_DC, expected_business_date="")
			self.assertIn("HSP-NA-010", str(blank_err.exception))
			self.assertEqual(_refusal_of(blank_err.exception).get("reason_code"), "HSP-NA-DATE-REQUIRED")
			self.assertEqual(_refusal_of(blank_err.exception).get("stage"), "mandatory")

			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-010"):
				api.run_night_audit(PROP_DC, require_expected_date=1)

			# Legacy v1 caller omitting expected_business_date succeeds during eligible evening window
			out = api.run_night_audit(PROP_DC)
			self.assertEqual(out["business_date"], "2026-12-12")
			self.assertEqual(out["next_business_date"], "2026-12-13")

	def test_legacy_business_date_blank_or_malformed_refuses_hsp_na_010(self):
		"""Explicit blank or malformed legacy business_date fails closed with HSP-NA-010
		instead of silently falling back to current or raising raw ValueError."""
		self.set_bd("2026-12-12")
		self.at_utc(_utc(2026, 12, 12, 19, 30, 0))  # 22:30 EAT (eligible)

		with self.as_user(self.night_auditor):
			for bad_date in ("", "   ", "not-a-date", "2026-99-99"):
				with self.subTest(bad_date=bad_date):
					with self.assertRaises(frappe.ValidationError) as err:
						api.run_night_audit(PROP_DC, business_date=bad_date)
					self.assertIn("HSP-NA-010", str(err.exception))
					ref = _refusal_of(err.exception)
					self.assertEqual(ref.get("reason_code"), "HSP-NA-DATE-REQUIRED")
					self.assertEqual(ref.get("stage"), "mandatory")
					self.assertEqual(ref.get("field"), "business_date")
			self.assertEqual(self.bd(), "2026-12-12")

	def test_effective_floor_notice_uses_complete_localized_templates(self):
		"""effective_floor_notice translates complete sentences for all floor combinations
		without interpolating untranslated English fragments into {0}."""
		from kamra import day_close_guard as guard

		seen_templates: list[str] = []

		def fake_translate(msg: str) -> str:
			seen_templates.append(msg)
			placeholders = [f"{{{i}}}" for i in range(msg.count("{"))]
			return "TR::" + " | ".join(placeholders)

		cases = (
			({"earliest_time": time(22, 30), "cooldown_minutes": 180}, ("22:30", "180")),
			({"earliest_time": time(22, 30), "cooldown_minutes": None}, ("22:30",)),
			({"earliest_time": None, "cooldown_minutes": 180}, ("180",)),
		)
		for floor_val, expected_tokens in cases:
			seen_templates.clear()
			with (
				patch.object(guard, "_company_floor", return_value=floor_val),
				patch.object(guard, "_", side_effect=fake_translate),
			):
				pol = guard.effective_policy(PROP_DC)
			notice = pol.get("effective_floor_notice") or ""
			self.assertEqual(len(seen_templates), 1, f"Expected a single translated sentence, got: {seen_templates!r}")
			self.assertEqual(notice, "TR::" + " | ".join(expected_tokens))
			# Must NOT use the generic single-{0} template with English fragments interpolated into {0}
			self.assertNotIn("Company finance policy enforces at least {0}.", seen_templates)
			self.assertNotIn("min cooldown", notice)
			self.assertNotIn(" and ", notice)

	# --- 7. Lock serialization (FOR UPDATE NOWAIT -> HSP-NA-016) ------------

	def test_lock_contention_maps_to_hsp_na_016_document_locked_error(self):
		"""FOR UPDATE NOWAIT lock contention (errno 3572 or 1205 / QueryTimeoutError)
		maps cleanly to HSP-NA-016 (HSP-NA-LOCK-BUSY, DocumentLockedError, retryable=True)."""
		self.at_utc(_utc(2026, 12, 12, 7, 0, 0))
		real_sql = frappe.db.sql
		seen_nowait = []

		def raise_lock(query, *args, **kwargs):
			if "tabProperty" in str(query) and "FOR UPDATE NOWAIT" in str(query).upper():
				seen_nowait.append(str(query))
				err = frappe.QueryTimeoutError("Lock wait timeout exceeded; try restarting transaction")
				err.__cause__ = Exception(3572, "Statement aborted because lock(s) could not be acquired immediately and NOWAIT is set.")
				raise err
			return real_sql(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", side_effect=raise_lock):
			with self.assertRaises(frappe.DocumentLockedError) as err:
				api.run_night_audit(PROP_DC, expected_business_date="2026-12-11")
		self.assertTrue(seen_nowait, "Expected FOR UPDATE NOWAIT query on tabProperty")
		self.assertIn("HSP-NA-016", str(err.exception))
		ref = _refusal_of(err.exception)
		self.assertEqual(ref.get("reason_code"), "HSP-NA-LOCK-BUSY")
		self.assertEqual(ref.get("stage"), "optimistic_lock_conflict")
		self.assertIs(ref.get("retryable"), True)
		self.assertEqual(ref["expected"]["retry_after_ms"], 3000)

	# --- 8. Telemetry contract & sees_figures() privacy ---------------------

	def test_telemetry_contract_across_precheck_session_overview_and_sees_figures(self):
		"""night_audit_precheck, eod_session, and eod_overview all emit identical
		last_closed_audit & close_window telemetry, hiding amount_posted for Front Desk."""
		make_reservation(PROP_DC, self.rt, "2026-12-10", "2026-12-14", status="Checked In", room=self.room)
		self.at_utc(_utc(2026, 12, 12, 0, 0, 55))  # 03:00:55 EAT
		sched = folio_mod.run_night_audit(PROP_DC, expected_business_date="2026-12-11", mode="scheduled")
		self.assertGreater(float(sched["amount_posted"]), 0)

		self.at_utc(_utc(2026, 12, 12, 0, 5, 18))  # 03:05:18 EAT

		# Finance sees amount_posted and early_override_eligible
		with self.as_user(self.finance_user):
			pre_fin = na_mod.night_audit_precheck(PROP_DC)
			ses_fin = na_mod.eod_session(PROP_DC)
			ov_fin = next(r for r in na_mod.eod_overview() if r["property"] == PROP_DC)

		for label, payload in (("precheck", pre_fin), ("eod_session", ses_fin), ("eod_overview", ov_fin)):
			with self.subTest(role="Finance", surface=label):
				self.assertEqual(payload["property_timezone"], "Africa/Kampala")
				self.assertEqual(payload["property_date"], "2026-12-12")
				self.assertEqual(payload["property_now"], "2026-12-12T03:05:18+03:00")
				self.assertEqual(payload["property_now_utc"], "2026-12-12T00:05:18Z")
				lca = payload["last_closed_audit"]
				self.assertEqual(lca["audit"], sched["audit"])
				self.assertEqual(lca["business_date"], "2026-12-11")
				self.assertEqual(lca["run_trigger"], "Scheduled")
				self.assertEqual(lca["run_by_name"], "Automatic Night Audit")
				self.assertEqual(lca["closed_at_utc"], "2026-12-12T00:00:55Z")
				self.assertEqual(lca["closed_at_property_local"], "2026-12-12T03:00:55+03:00")
				self.assertEqual(lca["elapsed_minutes"], 4)
				self.assertEqual(lca["room_charges_posted"], 1)
				self.assertEqual(lca["amount_posted"], float(sched["amount_posted"]))
				self.assertIs(lca["has_pack"], True)
				self.assertIs(lca["early_close_override"], False)

				cw = payload["close_window"]
				self.assertEqual(cw["state"], "early_override_eligible")
				self.assertEqual(cw["expected_business_date"], "2026-12-12")
				self.assertEqual(cw["earliest_manual_close_time"], "22:00")
				self.assertEqual(cw["earliest_manual_close_at_local"], "2026-12-12T22:00:00+03:00")
				self.assertEqual(cw["cooldown_minutes"], 120)
				self.assertEqual(cw["cooldown_until_local"], "2026-12-12T05:00:55+03:00")
				self.assertEqual(cw["eligible_at_local"], "2026-12-12T22:00:00+03:00")
				self.assertEqual(cw["seconds_until_eligible"], 68082)
				self.assertIs(cw["recently_closed"], True)
				self.assertEqual(cw["recently_closed_window_minutes"], 360)
				self.assertIs(cw["auto_audit_enabled"], True)
				self.assertEqual(cw["auto_audit_next_run_local"], "2026-12-13T03:00:00+03:00")
				self.assertIs(cw["early_close_override_allowed"], True)
				self.assertEqual(
					[r["code"] for r in cw["early_close_reason_codes"]],
					[
						"SEASONAL_SHUTDOWN",
						"EMERGENCY_EARLY_CLOSE",
						"PROPERTY_TRANSFER_CUTOVER",
						"AUDIT_CORRECTION_APPROVED",
						"OTHER",
					],
				)

		# Front Desk sees amount_posted=None and early_blocked (no override allowed)
		with self.as_user(self.front_desk):
			pre_fd = na_mod.night_audit_precheck(PROP_DC)
			ses_fd = na_mod.eod_session(PROP_DC)
			ov_fd = next(r for r in na_mod.eod_overview() if r["property"] == PROP_DC)

		for label, payload in (("precheck", pre_fd), ("eod_session", ses_fd), ("eod_overview", ov_fd)):
			with self.subTest(role="Front Desk", surface=label):
				self.assertIsNone(payload["last_closed_audit"]["amount_posted"])
				self.assertEqual(payload["last_closed_audit"]["room_charges_posted"], 1)
				self.assertEqual(payload["close_window"]["state"], "early_blocked")
				self.assertIs(payload["close_window"]["early_close_override_allowed"], False)

	def test_legacy_pre_migration_row_without_closed_at_utc_falls_back_to_creation(self):
		"""Pre-migration Night Audit Run rows with NULL closed_at_utc fall back to creation in site TZ."""
		from kamra import day_close_guard as guard

		run = frappe.get_doc({
			"doctype": "Night Audit Run",
			"property": PROP_DC,
			"business_date": "2026-12-11",
			"status": "Completed",
			"run_trigger": "Scheduled",
		}).insert(ignore_permissions=True)
		frappe.db.set_value(
			"Night Audit Run",
			run.name,
			{"creation": "2026-12-12 00:00:55", "closed_at_utc": None, "closed_at_property_local": None},
			update_modified=False,
		)
		self.set_bd("2026-12-12")
		self.at_utc(_utc(2026, 12, 12, 0, 5, 18), site_tz="UTC")

		ctx = guard.build_close_context(PROP_DC)
		self.assertEqual(ctx["last_closed_audit"]["closed_at_utc"], "2026-12-12T00:00:55Z")
		self.assertEqual(ctx["last_closed_audit"]["closed_at_property_local"], "2026-12-12T03:00:55+03:00")
		self.assertEqual(ctx["last_closed_audit"]["elapsed_minutes"], 4)

	# --- 9. Standalone vs SiteOps strictest-wins ----------------------------

	def test_standalone_and_siteops_approval_limit_strictest_wins(self):
		"""Works standalone when Approval Limit DocType is absent; composes strictest-wins
		with Approval Limit day_close_earliest_time & day_close_cooldown_minutes when present,
		and exposes effective_floor_notice in settings_schema."""
		from kamra import day_close_guard as guard

		# Standalone (Approval Limit DocType absent on standalone Kamra bench)
		self.assertFalse(frappe.db.exists("DocType", "Approval Limit"))
		self.kv("na_earliest_manual_close_time", "20:00")
		self.kv("na_post_close_cooldown_minutes", 60)
		pol_standalone = guard.effective_policy(PROP_DC)
		self.assertEqual(pol_standalone["earliest_manual_close_time"], "20:00")
		self.assertEqual(pol_standalone["cooldown_minutes"], 60)
		self.assertEqual(pol_standalone["policy_source"], "property_setting")
		self.assertIsNone(pol_standalone.get("effective_floor_notice"))

		# Mock SiteOps Approval Limit with stricter 22:30 / 180 min
		real_exists = frappe.db.exists
		real_get_value = frappe.db.get_value
		real_get_meta = frappe.get_meta
		real_get_all = frappe.get_all

		class _FakeMeta:
			def __init__(self, fields):
				self._fields = set(fields)

			def has_field(self, name):
				return name in self._fields

		def fake_exists(doctype, name=None, *args, **kwargs):
			if doctype == "DocType" and name == "Approval Limit":
				return True
			return real_exists(doctype, name, *args, **kwargs)

		def fake_get_meta(doctype, *args, **kwargs):
			if doctype == "Property":
				real = real_get_meta(doctype, *args, **kwargs)

				class _PropMeta:
					def has_field(self_m, field):
						return field == "company" or real.has_field(field)

					def __getattr__(self_m, attr):
						return getattr(real, attr)

				return _PropMeta()
			if doctype == "Approval Limit":
				return _FakeMeta({"company", "day_close_earliest_time", "day_close_cooldown_minutes"})
			return real_get_meta(doctype, *args, **kwargs)

		def fake_get_value(doctype, filters=None, fieldname=None, *args, **kwargs):
			if doctype == "Property" and filters == PROP_DC and fieldname == "company":
				return "Acme Hotels Ltd"
			if doctype == "Approval Limit":
				return frappe._dict(
					day_close_earliest_time="22:30",
					day_close_cooldown_minutes=180,
				)
			return real_get_value(doctype, filters, fieldname, *args, **kwargs)

		def fake_get_all(doctype, *args, **kwargs):
			if doctype == "Approval Limit":
				return [frappe._dict(day_close_earliest_time="22:30", day_close_cooldown_minutes=180)]
			return real_get_all(doctype, *args, **kwargs)

		with (
			patch.object(frappe.db, "exists", side_effect=fake_exists),
			patch.object(frappe, "get_meta", side_effect=fake_get_meta),
			patch.object(frappe.db, "get_value", side_effect=fake_get_value),
			patch.object(frappe, "get_all", side_effect=fake_get_all),
		):
			pol_floor = guard.effective_policy(PROP_DC)
			self.assertEqual(pol_floor["earliest_manual_close_time"], "22:30")
			self.assertEqual(pol_floor["cooldown_minutes"], 180)
			self.assertEqual(pol_floor["policy_source"], "company_floor")
			self.assertIn("22:30", pol_floor["effective_floor_notice"])
			self.assertIn("180", pol_floor["effective_floor_notice"])

			# At 22:15 EAT on 2026-12-12, property setting (20:00) would allow it,
			# but company floor (22:30) MUST block with HSP-NA-012!
			self.set_bd("2026-12-12")
			self.at_utc(_utc(2026, 12, 12, 19, 15, 0))
			with self.as_user(self.night_auditor), self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-012"):
				api.run_night_audit(PROP_DC, expected_business_date="2026-12-12")

			# settings_schema surfaces effective_floor_notice on front-desk nightaudit section
			with self.as_user(self.hotel_admin):
				schema = settings.settings_schema(PROP_DC)
			fd_mod = next(m for m in schema["modules"] if m["id"] == "front-desk")
			na_sec = next(s for s in fd_mod["sections"] if s["id"] == "nightaudit")
			self.assertIn("22:30", na_sec.get("effective_floor_notice") or "")
			self.assertIn("180", na_sec.get("effective_floor_notice") or "")

			# When property setting is STRICTER (23:15, 240) than company floor (22:30, 180), property wins
			self.kv("na_earliest_manual_close_time", "23:15")
			self.kv("na_post_close_cooldown_minutes", 240)
			pol_stricter = guard.effective_policy(PROP_DC)
			self.assertEqual(pol_stricter["earliest_manual_close_time"], "23:15")
			self.assertEqual(pol_stricter["cooldown_minutes"], 240)
			self.assertEqual(pol_stricter["policy_source"], "property_setting")

	# --- 10. Property Setting bounds (HSP-NA-017) ---------------------------

	def test_save_settings_enforces_day_close_bounds_hsp_na_017(self):
		"""save_settings rejects out-of-bounds earliest time, cooldown, and override roles
		with HSP-NA-017, and accepts valid bounded values."""
		with self.as_user(self.hotel_admin):
			for bad_time in ("17:59", "03:00", "25:00", "not-a-time", ""):
				with self.subTest(bad_time=bad_time), self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-017"):
					settings.save_settings(PROP_DC, "front-desk", {"na_earliest_manual_close_time": bad_time})

			for bad_cool in (0, 29, 721, 90.5, "abc", ""):
				with self.subTest(bad_cool=bad_cool), self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-017"):
					settings.save_settings(PROP_DC, "front-desk", {"na_post_close_cooldown_minutes": bad_cool})

			for bad_roles in ("Front Desk", "Night Auditor", "Kamra Agent", "All", ""):
				with self.subTest(bad_roles=bad_roles), self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-017"):
					settings.save_settings(PROP_DC, "front-desk", {"na_early_close_override_roles": bad_roles})

			saved = settings.save_settings(PROP_DC, "front-desk", {
				"na_earliest_manual_close_time": "21:30",
				"na_post_close_cooldown_minutes": 180,
				"na_early_close_override_roles": "Hotel Admin only",
			})
			self.assertTrue(saved["ok"])
			self.assertEqual(settings.get_setting(PROP_DC, "na_earliest_manual_close_time"), "21:30")
			self.assertEqual(settings.get_setting(PROP_DC, "na_post_close_cooldown_minutes"), 180)
			self.assertEqual(settings.get_setting(PROP_DC, "na_early_close_override_roles"), "Hotel Admin only")

	# --- 11. Scheduled auto-audit unaffected --------------------------------

	def test_scheduled_auto_audit_runs_cleanly_and_writes_utc_and_local_timestamps(self):
		"""nightly_audit_all_properties (mode='scheduled', D < C) runs cleanly and records
		closed_at_utc and closed_at_property_local."""
		self.at_utc(_utc(2026, 12, 12, 0, 15, 0))  # 03:15 EAT
		real_get_all = frappe.get_all

		def only_dc(doctype, *args, **kwargs):
			rows = real_get_all(doctype, *args, **kwargs)
			if doctype == "Property" and kwargs.get("pluck") == "name":
				return [p for p in rows if p == PROP_DC]
			return rows

		with patch.object(frappe, "get_all", side_effect=only_dc):
			folio_mod.nightly_audit_all_properties()

		self.assertEqual(self.bd(), "2026-12-12")
		run = frappe.get_doc("Night Audit Run", f"AUDIT-2026-12-11-{PROP_DC}")
		self.assertEqual(run.run_trigger, "Scheduled")
		self.assertEqual(get_datetime(run.closed_at_utc), datetime(2026, 12, 12, 0, 15, 0))
		self.assertEqual(run.closed_at_property_local, "2026-12-12T03:15:00+03:00")

	# --- 12. recover_stuck_business_date CAS + FOR UPDATE -------------------

	def test_recover_stuck_business_date_enforces_cas_and_for_update(self):
		"""recover_stuck_business_date acquires FOR UPDATE and enforces optional
		expected_business_date CAS (HSP-NA-010 on blank, HSP-NA-011 on mismatch)."""
		self.at_utc(_utc(2026, 12, 12, 0, 5, 0))
		out = folio_mod.run_night_audit(PROP_DC, expected_business_date="2026-12-11", mode="scheduled")
		# Simulate stuck date: BD stayed on 2026-12-11 after Completed audit
		self.set_bd("2026-12-11")

		with self.as_user(self.hotel_admin):
			# Blank expected_business_date -> HSP-NA-010
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-010"):
				na_mod.recover_stuck_business_date(PROP_DC, expected_business_date="")

			# Mismatched expected_business_date -> HSP-NA-011 (TimestampMismatchError)
			with self.assertRaisesRegex(frappe.TimestampMismatchError, "HSP-NA-011"):
				na_mod.recover_stuck_business_date(PROP_DC, expected_business_date="2026-12-10")
			self.assertEqual(self.bd(), "2026-12-11")

			# Matching expected_business_date acquires FOR UPDATE and recovers cleanly
			with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql_spy:
				rec = na_mod.recover_stuck_business_date(PROP_DC, expected_business_date="2026-12-11")
			self.assertTrue(
				any("tabProperty" in str(c.args[0]) and "FOR UPDATE" in str(c.args[0]).upper()
				    for c in sql_spy.call_args_list),
				"recover_stuck_business_date must acquire FOR UPDATE on tabProperty",
			)
			self.assertTrue(rec["ok"])
			self.assertEqual(rec["audit"], out["audit"])
			self.assertEqual(rec["business_date"], "2026-12-11")
			self.assertEqual(rec["next_business_date"], "2026-12-12")
			self.assertEqual(self.bd(), "2026-12-12")
