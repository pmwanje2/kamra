"""Role and property boundaries for the Night Auditor's desk and till reads."""

import frappe
from frappe.tests import IntegrationTestCase

from kamra import accounting, allocation, api, tape_queue
from kamra.tests.test_property_scope import _guest, _property, _record, _stay


class TestNightAuditorAccess(IntegrationTestCase):
	def test_read_and_pin_roles(self):
		for fn in (api.property_locale, api.cashier_pin_status, api.verify_cashier_pin,
		           api.reservation_detail, api.folio_invoice, api.reservation_folios):
			with self.subTest(endpoint=fn.__name__):
				self.assertIn("Night Auditor", fn._kamra_roles)

	def test_restricted_roles(self):
		for fn in (api.amend_stay, api.amend_stay_preview, api.move_room,
		           api.add_folio_charge, api.add_folio_payments, api.close_folio,
		           api.create_booking, allocation.apply_allocation, tape_queue.quick_assign_room,
		           api.set_housekeeping_status, api.refund_security_deposit, api.refund_folio_payment,
		           accounting.export_invoices, api.guests_with_stats, api.tape_chart,
		           api.availability_calendar):
			with self.subTest(endpoint=fn.__name__):
				self.assertNotIn("Night Auditor", fn._kamra_roles)

	def test_other_property_reads_denied(self):
		home = _property("TEST Auditor H1")
		other = _property("TEST Auditor H2")
		other_guest = _guest("AuditorScope")
		reservation = _stay(other_guest, other)
		home_guest = _guest("AuditorHome")
		home_stay = _stay(home_guest, home)
		home_folio = _record("Folio", home)
		frappe.db.set_value("Folio", home_folio, "guest", home_guest)
		for _ in range(5):
			stay = _stay(home_guest, other)
			frappe.db.set_value("Reservation", stay, "check_in_date", "2099-12-01")
			folio = _record("Folio", other)
			frappe.db.set_value("Folio", folio, "guest", home_guest)
		user = frappe.get_doc({
			"doctype": "User", "email": "night.auditor.scope@test.local",
			"first_name": "Auditor", "send_welcome_email": 0,
			"roles": [{"role": "Night Auditor"}],
		}).insert(ignore_permissions=True)
		frappe.get_doc({
			"doctype": "User Permission", "user": user.name,
			"allow": "Property", "for_value": home,
		}).insert(ignore_permissions=True)
		frappe.clear_cache(user=user.name)
		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user(user.name)  # nosemgrep: frappe-setuser -- restricted test persona
		for fn, record in ((api.reservation_detail, reservation), (api.folio_invoice, folio)):
			with self.subTest(endpoint=fn.__name__):
				with self.assertRaisesRegex(frappe.PermissionError, f"don't have access to {other}"):
					fn(record)

		self.assertEqual(api.linked_records("Reservation", home_stay)["guest"], home_guest)
		with self.assertRaisesRegex(frappe.PermissionError, f"don't have access to {other}"):
			api.linked_records("Reservation", reservation)

		with self.subTest(guest=other_guest):
			with self.assertRaisesRegex(frappe.PermissionError, "don't have access to this guest"):
				api.linked_records("Guest", other_guest)
		links = api.linked_records("Guest", home_guest)
		self.assertEqual([r.name for r in links["reservations"]], [home_stay])
		self.assertEqual([f.name for f in links["folios"]], [home_folio])


from kamra.tests.audit_fixtures import PROP_A, TODAY, YESTERDAY, AuditTestCase, ensure_user, make_property


class TestApprovedClose(AuditTestCase):
	def test_suzanne_executes_only_live_finance_approval(self):
		from unittest.mock import patch

		from kamra import folio, settings
		from kamra import night_audit as na

		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY)
		settings.write_kv(PROP_A, "allow_na_gl_variance_override", "1")
		settings.clear_cache(PROP_A)
		self.addCleanup(settings.clear_cache)
		finance = ensure_user("finance.k1@test.local", ["Finance"])
		suzanne = ensure_user("suzanne.k1@test.local", ["Night Auditor"])
		key = "gl_control_tieout"
		note = "Finance reviewed the invoice"
		payload = {"status": "Variance", "controls": [{"status": "Variance"}], "category": "2",
		           "approvable": True, "fingerprint": "0123456789abcdef", "variance_kind": "timing",
		           "reconciling_items": [{"reason": "later_posting_date_unconsolidated"}]}
		with patch.object(na, "_fetch_gl_control_tieout", return_value=payload), patch.object(
			na, "run_checks", side_effect=lambda prop, bd, *args: [na.check_gl_control_tieout(prop, bd)]
		):
			frappe.set_user(suzanne)  # nosemgrep: frappe-setuser -- test executor persona
			with self.assertRaises(frappe.PermissionError):
				na.eod_acknowledge(PROP_A, key, note, expected_evidence=payload["fingerprint"], business_date=YESTERDAY)
			with self.assertRaises(frappe.PermissionError):
				folio.run_night_audit(PROP_A, business_date=YESTERDAY, mode="manual", acknowledge=[key], note=note)
			frappe.set_user(finance)  # nosemgrep: frappe-setuser -- test approval persona
			na.eod_acknowledge(PROP_A, key, note, expected_evidence=payload["fingerprint"], business_date=YESTERDAY)
			frappe.set_user(suzanne)  # nosemgrep: frappe-setuser -- test executor persona
			payload["fingerprint"] = "fedcba9876543210"
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
				folio.run_night_audit(PROP_A, business_date=YESTERDAY, mode="manual", acknowledge=[key], note=note)
			payload["fingerprint"] = "0123456789abcdef"
			result = folio.run_night_audit(PROP_A, mode="manual")
			self.assertEqual(result["acknowledged"], [key])

	def test_alert_delivery_respects_recipient_property_scope(self):
		from unittest.mock import patch

		from kamra import night_audit

		users = [frappe._dict(name=n, email=n) for n in ("allowed", "other", "unrestricted")]
		scopes = {"allowed": {PROP_A}, "other": {"Property B"}, "unrestricted": None}
		with (
			patch.object(frappe, "get_all", side_effect=[[u.name for u in users], users]),
			patch("kamra.authz.restricted_properties", side_effect=scopes.get),
			patch.object(frappe, "get_doc") as notification,
			patch.object(frappe, "sendmail") as mail,
			patch("kamra.notifications.record"),
		):
			night_audit.alert_staff(PROP_A, ("Accounts Manager",), "Test", "Test")
		self.assertEqual({c.args[0]["for_user"] for c in notification.call_args_list}, {"allowed", "unrestricted"})
		self.assertEqual({c.kwargs["recipients"][0] for c in mail.call_args_list}, {"allowed", "unrestricted"})


class TestApprovalEvidence(AuditTestCase):
	def setUp(self):
		super().setUp()
		from unittest.mock import patch

		from kamra import night_audit, settings
		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY)
		settings.write_kv(PROP_A, "allow_na_gl_variance_override", "1")
		settings.clear_cache(PROP_A)
		self.addCleanup(settings.clear_cache)
		self.manager = ensure_user("accounts.r2@test.local", ["Accounts Manager"])
		self.approver = ensure_user("finance.r2@test.local", ["Finance"])
		self.payload = dict(status="Variance", category="2", approvable=True,
		                    fingerprint="current", controls=[{"status": "Variance", "variance": 999}])
		self._stack.enter_context(patch.object(night_audit, "_fetch_gl_control_tieout", return_value=self.payload))
		self._stack.enter_context(patch.object(night_audit, "run_checks", side_effect=lambda prop, bd, *args:
			[night_audit.check_gl_control_tieout(prop, bd)]))
		frappe.set_user(self.approver)  # nosemgrep: frappe-setuser -- assigned test approver

	def _front_desk_user(self):
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- create restricted test persona
		return ensure_user("close.desk@test.local", ["Front Desk"])

	def test_hold_activity_hides_voucher_details_from_front_desk(self):
		from unittest.mock import patch

		from kamra import agents_api, night_audit

		desk = self._front_desk_user()
		private = "Investigate USD 411.50 on INV-451"
		self.payload.update(status="Unverified", category="1a", reason=private, remedy=private)
		check = night_audit.check_gl_control_tieout(PROP_A, YESTERDAY)
		with patch.object(night_audit, "alert_staff", return_value=True):
			result = night_audit.hold_and_alert(PROP_A, YESTERDAY, [check])
		self.assertIn(private, result["message"])
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- inspect the shared activity and its underlying record
		row = agents_api.activity_feed(property=PROP_A, action_type="night_audit_held", limit=1)[0]
		detail = agents_api.activity_detail(row.name)
		doc = frappe.get_doc("Agent Action Log", row.name)
		doc.check_permission("read")
		for view in (row, detail, doc.as_dict()):
			with self.subTest(view=list(view)):
				self.assertNotRegex(frappe.as_json(view), r"INV-451|411[.]50")

	def test_existing_hold_keeps_original_evidence_private_after_upgrade(self):
		from kamra.patches.v48 import restrict_night_audit_hold_logs
		from kamra.savings import log_action

		desk = self._front_desk_user()
		private = "Investigate USD 411.50 on INV-451"
		name = log_action("night_audit_held", "Property", PROP_A, PROP_A, rationale=private,
		                  after_snapshot={"remedy": private}, strict=True)
		restrict_night_audit_hold_logs.execute()
		restrict_night_audit_hold_logs.execute()
		doc = frappe.get_doc("Agent Action Log", name)
		self.assertEqual(frappe.parse_json(doc.private_hold_detail)["rationale"], private)
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- check field-level read filtering of a historical hold
		doc.apply_fieldlevel_read_permissions()
		self.assertNotRegex(frappe.as_json(doc.as_dict()), r"INV-451|411[.]50")

	def test_restricted_approval_and_manual_close_use_safe_gl_refusal(self):
		from kamra import folio, night_audit

		desk = self._front_desk_user()
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- exercise both operator-facing refusal paths
		self.payload.update(status="Unverified", category="1a", reason="Review USD 411.50 on INV-451")
		for endpoint in ("approval", "close"):
			with self.subTest(endpoint=endpoint):
				with self.assertRaises(frappe.ValidationError) as caught:
					if endpoint == "approval":
						night_audit.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed evidence", "current", YESTERDAY)
					else:
						folio.run_night_audit(PROP_A, YESTERDAY, mode="manual")
				self.assertIn("Evidence check needed", str(caught.exception))
				self.assertNotRegex(str(caught.exception), r"INV-451|411[.]50")

	def test_late_manual_gl_refusal_hides_provider_details_from_front_desk(self):
		from unittest.mock import patch

		from kamra import folio

		desk = self._front_desk_user()
		frappe.set_user(desk)  # nosemgrep: frappe-setuser -- exercise the manual RPC as Front Desk
		for code in ("HSP-NA-GL-003", "HSP-TIEOUT-GATE-001"):
			def refuse(*args, **kwargs):
				frappe.throw(f"[{code}] Investigate USD 411.50 on INV-451")

			with self.subTest(code=code), patch.object(folio, "run_night_audit", side_effect=refuse):
				mark = len(frappe.local.message_log)
				try:
					with self.assertRaisesRegex(frappe.ValidationError, code) as caught:
						api.run_night_audit(PROP_A, YESTERDAY)
					self.assertNotRegex(str(caught.exception), r"INV-451|411[.]50")
					self.assertRegex(str(caught.exception), r"(?i)review|evidence|finance")
					self.assertNotRegex(frappe.as_json(frappe.local.message_log[mark:]), r"INV-451|411[.]50")
				finally:
					del frappe.local.message_log[mark:]

	def test_saved_pack_records_passing_second_gate_without_first_gate_figures(self):
		from unittest.mock import patch

		from kamra import night_audit

		for decision, gate in (
			("balanced", dict(status="Balanced", in_balance=True, evidence_verified=True, voucher_exceptions=["INV-451"])),
			("external-parked", dict(status="Unverified", finance_mode="external-parked", zero_gl_ok=True)),
		):
			with (self.subTest(decision=decision), patch.object(night_audit, "_fetch_gl_control_tieout", return_value=None),
			      patch.object(night_audit, "_fetch_close_gate_tieout", return_value=gate)):
				pack = night_audit.build_pack(PROP_A, YESTERDAY, checks=[], acknowledgements=[], summary={}, no_shows=[], held_late=[])
				summary = pack["gl_control_tieout"]
				self.assertEqual(summary.get("gate_only_decision"), decision)
				self.assertFalse(summary.get("controls"))
				self.assertEqual(summary["close_gate"]["voucher_exceptions"], gate.get("voucher_exceptions"))

	def test_changed_evidence_refuses_step_four_before_save(self):
		from kamra import night_audit as na
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the original total", expected_evidence="shown", business_date=YESTERDAY)
		self.assertFalse(na._draft(PROP_A, YESTERDAY))

	def test_fingerprinted_variance_requires_evidence(self):
		from kamra import night_audit as na
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the original total", business_date=YESTERDAY)
		self.assertFalse(na._draft(PROP_A, YESTERDAY))

	def test_legacy_step_four_approver_closes_using_saved_note(self):
		from kamra import folio
		from kamra import night_audit as na
		self.payload.pop("fingerprint")
		check = na.check_gl_control_tieout(PROP_A, YESTERDAY)
		saved = na.eod_acknowledge(PROP_A, check["key"], "Reviewed the clearing total", check.get("expected_evidence"), business_date=YESTERDAY)
		result = folio.run_night_audit(PROP_A, mode="manual")
		self.assertEqual(result["acknowledged"], ["gl_control_tieout"])
		rows = frappe.parse_json(frappe.db.get_value("Night Audit Run", result["audit"], "acknowledgements"))
		self.assertEqual(rows[0], saved["acknowledgement"])

	def _display_legacy_variance(self):
		from kamra import night_audit as na
		self.payload.pop("fingerprint")
		self.payload["controls"][0].update(key="clearing", variance=1)
		return na.check_gl_control_tieout(PROP_A, YESTERDAY).get("expected_evidence")

	def test_changed_legacy_variance_at_approval(self):
		from kamra import night_audit as na
		evidence = self._display_legacy_variance()
		self.payload["controls"][0]["variance"] = 999
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the clearing total", evidence, business_date=YESTERDAY)
		self.assertFalse(na._draft(PROP_A, YESTERDAY))

	def test_changed_legacy_variance_at_close(self):
		from kamra import folio
		from kamra import night_audit as na
		evidence = self._display_legacy_variance()
		na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the clearing total", evidence, business_date=YESTERDAY)
		self.payload["controls"][0]["variance"] = 999
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			folio.run_night_audit(PROP_A, mode="manual")
		self.assertTrue(na._draft(PROP_A, YESTERDAY))

	def _display_timing_evidence(self):
		from kamra import night_audit as na
		self.payload.pop("fingerprint")
		self.payload.update(variance_kind="timing", timing_variance=42, unexplained_variance=0,
		                    total_variance=42, reconciling_items=[
			                    {"pos_invoice": "POS-1", "amount": 42, "reason": "consolidated_after_as_of_date"}])
		self.payload["controls"][0].update(key="clearing", variance=42)
		return na.check_gl_control_tieout(PROP_A, YESTERDAY)["expected_evidence"]

	def test_legacy_reclassification_requires_review_at_submission(self):
		from kamra import night_audit as na
		evidence = self._display_timing_evidence()
		self.payload.update(variance_kind="unexplained", timing_variance=0,
		                    unexplained_variance=42, reconciling_items=[])
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the timing total", evidence, business_date=YESTERDAY)
		self.assertFalse(na._draft(PROP_A, YESTERDAY))

	def test_legacy_approval_is_bound_to_each_piece_of_evidence_at_close(self):
		from unittest.mock import patch

		from kamra import folio
		from kamra import night_audit as na
		evidence = self._display_timing_evidence()
		saved = na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the timing total", evidence, business_date=YESTERDAY)
		raw = frappe.as_json(saved["acknowledgements"])
		for change in ({"variance_kind": "mixed"}, {"category": "1b"}, {"timing_variance": 0},
		               {"unexplained_variance": 42}, {"cutoff_variance": 7},
		               {"reconciling_items": [dict(self.payload["reconciling_items"][0], pos_invoice="POS-2")]}):
			with self.subTest(change=change), patch.dict(self.payload, change):
				self.assertEqual(na.draft_acknowledgements(PROP_A, na.run_checks(PROP_A, YESTERDAY), raw), [])
		self.payload.update(variance_kind="unexplained", timing_variance=0, unexplained_variance=42, reconciling_items=[])
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			folio.run_night_audit(PROP_A, mode="manual")
		self.assertTrue(na._draft(PROP_A, YESTERDAY))

	def test_accounts_manager_reads_only_permitted_property_locale(self):
		from kamra.tests.audit_fixtures import PROP_B
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- configure test property permissions
		make_property(PROP_B)
		frappe.db.set_value("Property", PROP_A, {"currency": "KWD", "country": "Kuwait"})
		frappe.clear_document_cache("Property", PROP_A)
		frappe.get_doc({"doctype": "User Permission", "user": self.manager, "allow": "Property",
		                "for_value": PROP_A}).insert(ignore_permissions=True)
		frappe.clear_cache(user=self.manager)
		self.addCleanup(frappe.clear_cache, user=self.manager)
		frappe.set_user(self.manager)  # nosemgrep: frappe-setuser -- test scoped Accounts Manager
		locale = api.property_locale(PROP_A)
		self.assertEqual((locale["currency"], locale["decimals"]), ("KWD", 3))
		with self.assertRaises(frappe.PermissionError):
			api.property_locale(PROP_B)

	def test_accounts_manager_reads_history_and_pack_after_close(self):
		from kamra import folio
		from kamra import night_audit as na
		na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the clearing total", "current", business_date=YESTERDAY)
		audit = folio.run_night_audit(PROP_A, mode="manual")["audit"]
		frappe.set_user(self.manager)  # nosemgrep: frappe-setuser -- read as Accounts Manager after Finance closes
		with self.subTest(reader="history"):
			self.assertIn(audit, [row.name for row in na.night_audit_history(PROP_A)])
		with self.subTest(reader="pack"):
			result = na.night_audit_pack(audit)
			self.assertTrue(result["has_pack"])
			self.assertIn("gl_control_tieout", result["pack"])

	def test_category_two_exposes_disabled_property_policy(self):
		from kamra import night_audit as na
		from kamra import settings
		settings.write_kv(PROP_A, "allow_na_gl_variance_override", "0")
		settings.clear_cache(PROP_A)
		check = na.check_gl_control_tieout(PROP_A, YESTERDAY)
		self.assertTrue(check["approvable"])
		self.assertIs(check.get("gl_override_policy_enabled"), False)

	def _approve_then_switch_to_auditor(self):
		from kamra import night_audit as na
		na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the clearing total", "current", business_date=YESTERDAY)
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- maintain test personas
		return ensure_user("close.r3@test.local", ["Night Auditor"])

	def _assert_close_requires_new_approval(self, auditor):
		from kamra import folio
		frappe.set_user(auditor)  # nosemgrep: frappe-setuser -- close as another user
		with self.assertRaisesRegex(frappe.ValidationError, "Night audit is blocked"):
			folio.run_night_audit(PROP_A, mode="manual")

	def test_disabled_approver_at_close(self):
		auditor = self._approve_then_switch_to_auditor()
		frappe.db.set_value("User", self.approver, "enabled", 0)
		self._assert_close_requires_new_approval(auditor)

	def test_reassigned_approver_at_close(self):
		from kamra.tests.audit_fixtures import PROP_B
		auditor = self._approve_then_switch_to_auditor()
		make_property(PROP_B)
		frappe.get_doc({"doctype": "User Permission", "user": self.approver,
		                "allow": "Property", "for_value": PROP_B}).insert(ignore_permissions=True)
		frappe.clear_cache(user=self.approver)
		self.addCleanup(frappe.clear_cache, user=self.approver)
		self._assert_close_requires_new_approval(auditor)

	def test_accounts_manager_can_inspect_approval_figures(self):
		from kamra import night_audit as na
		frappe.set_user(self.manager)  # nosemgrep: frappe-setuser -- verify Accounts Manager read and approval boundaries
		check, = na._redact_check_figures(na.run_checks(PROP_A, YESTERDAY))
		self.assertEqual(check["summary"], self.payload)
		self.assertFalse(check["can_override_gl_variance"])
		with self.assertRaises(frappe.PermissionError):
			na.eod_acknowledge(PROP_A, check["key"], "Reviewed the clearing total", "current", business_date=YESTERDAY)

	def test_accounts_manager_reads_finance_hold_in_bell(self):
		from kamra import notifications
		frappe.set_user("Administrator")  # nosemgrep: frappe-setuser -- create a scheduler notice
		notifications.record(PROP_A, "finance", "GL hold", route="/end-of-day")
		frappe.set_user(self.manager)  # nosemgrep: frappe-setuser -- read as assigned manager
		response = notifications.bell(PROP_A)
		self.assertIn("finance", response["modules"])
		self.assertIn("GL hold", [item.subject for item in response["items"]])

	def test_failed_recipient_and_bell_writes_report_no_delivery(self):
		from unittest.mock import patch

		from kamra import night_audit as na
		user = frappe._dict(name=self.manager, email=self.manager)
		with (
			patch.object(frappe, "get_all", side_effect=[[self.manager], [user]]),
			patch("kamra.authz.restricted_properties", return_value=None),
			patch.object(frappe, "get_doc", side_effect=RuntimeError("queue unavailable")),
			patch.object(frappe, "sendmail", side_effect=RuntimeError("queue unavailable")),
			patch.object(frappe, "log_error"),
		):
			self.assertFalse(na.alert_staff(PROP_A, ("Accounts Manager",), "Held", "Review"))

	def test_bell_only_delivery_counts(self):
		from unittest.mock import patch

		from kamra import night_audit as na
		with patch.object(frappe, "get_all", return_value=[]):
			self.assertTrue(na.alert_staff(PROP_A, ("Accounts Manager",), "Held", "Review"))

	def test_gl_override_requires_a_reviewed_business_date(self):
		from kamra import night_audit as na

		for fields in ({}, {"business_date": " "}):
			with self.subTest(fields=fields), self.assertRaisesRegex(frappe.ValidationError, "business date"):
				na.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed the clearing total",
				                   expected_evidence="current", **fields)
		self.assertFalse(na._draft(PROP_A, YESTERDAY))

	def test_internal_review_lock_preserves_writes_before_savepoint(self):
		from unittest.mock import patch

		from kamra import night_audit
		from kamra.tests.test_invoice_corrections import _second_connection

		db = _second_connection()
		self.addCleanup(db.close)
		marker = frappe.generate_hash(length=16)
		with patch.object(frappe.local, "db", db), patch.object(frappe, "in_test", False):
			db.sql("INSERT INTO `tabToDo` (name) VALUES (%s)", marker)
			db.savepoint("after_marker")
			db.rollback(save_point="after_marker")
			self.assertEqual(db.transaction_writes, 0)
			night_audit._lock_for_review(marker)
			self.assertEqual(db.sql("SELECT name FROM `tabToDo` WHERE name=%s", marker), ((marker,),))

	def test_request_snapshot_is_renewed_before_property_lock(self):
		from unittest.mock import patch

		from frappe.utils import CallbackManager

		from kamra import night_audit

		def close():
			api.run_night_audit(PROP_A, TODAY)

		def approve():
			night_audit.eod_acknowledge(PROP_A, "gl_control_tieout", "Reviewed evidence", business_date=TODAY)

		sql = frappe.db.sql
		for endpoint, method in ((close, "kamra.api.run_night_audit"), (approve, "kamra.night_audit.eod_acknowledge")):
			events = []
			def trace(query, *args, **kwargs):
				statement = str(query).upper()
				if "SELECT" in statement and statement != "SELECT @@SESSION.INNODB_SNAPSHOT_ISOLATION":
					events.append("lock" if "TABPROPERTY" in statement and "FOR UPDATE" in statement else "read")
				return sql(query, *args, **kwargs)

			with (self.subTest(endpoint=endpoint.__name__), patch.object(frappe, "in_test", False),
			      patch.object(frappe.local, "request", frappe._dict(path=f"/api/method/{method}", method="POST"), create=True),
			      patch.object(frappe.local, "form_dict", frappe._dict(property=PROP_A, key="gl_control_tieout")),
			      patch.object(frappe.db, "sql", side_effect=trace),
			      patch.object(frappe.db, "before_commit", CallbackManager()),
			      patch.object(frappe.db, "after_commit", CallbackManager()),
			      patch.object(frappe.db, "commit", side_effect=lambda: events.append("commit"))):
				for hook in frappe.get_hooks("auth_hooks"):
					if hook.startswith("kamra.night_audit."):
						frappe.call(hook)
				self.assertEqual(events[-2:], ["commit", "lock"])
				with self.assertRaises(frappe.ValidationError):
					endpoint()

	def test_whitelisted_close_fingerprint_alias(self):
		args = dict(property=PROP_A, business_date=YESTERDAY, acknowledge=["gl_control_tieout"],
		            note="Reviewed the current evidence", gl_variance_fingerprint="current")
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			frappe.call(api.run_night_audit, **args, expected_evidence="different")
		self.payload.update(category="2-hard", approvable=False, fingerprint="changed")
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			frappe.call(api.run_night_audit, **args)
		self.payload.update(category="2", approvable=True, fingerprint="current")
		self.assertEqual(frappe.call(api.run_night_audit, **args)["acknowledged"], ["gl_control_tieout"])

	def test_inline_review_supersedes_stale_draft(self):
		from kamra import night_audit
		key = "gl_control_tieout"
		night_audit.eod_acknowledge(PROP_A, key, "Reviewed earlier evidence", "current", YESTERDAY)
		self.payload["fingerprint"] = "updated"
		note = "Reviewed the updated evidence"
		result = api.run_night_audit(PROP_A, YESTERDAY, acknowledge=[key], note=note, expected_evidence="updated")
		row, = frappe.parse_json(frappe.db.get_value("Night Audit Run", result["audit"], "acknowledgements"))
		self.assertEqual((row["by"], row["note"], row["evidence"]), (self.approver, note, "updated"))

	def test_inline_close_requires_matching_displayed_evidence(self):
		args = dict(property=PROP_A, business_date=YESTERDAY, acknowledge=["gl_control_tieout"],
		            note="Reviewed the clearing total")
		for fields in ({}, {"expected_evidence": "outdated"}):
			with self.subTest(fields=fields), self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
				api.run_night_audit(**args, **fields)
		self.assertFalse(frappe.db.exists("Night Audit Run", {"property": PROP_A, "status": "Completed"}))
		out = api.run_night_audit(**args, expected_evidence="current")
		self.assertEqual(out["acknowledged"], ["gl_control_tieout"])

	def test_inline_close_requires_reviewed_date_before_lock(self):
		from unittest.mock import patch

		from kamra import folio
		evidence = self._display_legacy_variance()
		for fields in ({}, {"business_date": " "}):
			with self.subTest(fields=fields), patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as read:
				with self.assertRaisesRegex(frappe.ValidationError, "Review the business date"):
					folio.run_night_audit(PROP_A, mode="manual", acknowledge=["gl_control_tieout"],
					                     note="Reviewed the clearing total", expected_evidence=evidence, **fields)
				self.assertFalse(any(call.kwargs.get("for_update") for call in read.call_args_list))

	def test_inline_close_rejects_review_from_previous_date(self):
		from kamra import folio
		from kamra import night_audit as na
		evidence = self._display_legacy_variance()
		frappe.db.set_value("Property", PROP_A, "business_date", TODAY)
		self.assertEqual(na.check_gl_control_tieout(PROP_A, TODAY)["expected_evidence"], evidence)
		with self.assertRaisesRegex(frappe.ValidationError, "business date has changed"):
			folio.run_night_audit(PROP_A, business_date=YESTERDAY, mode="manual", acknowledge=["gl_control_tieout"],
			                     note="Reviewed the clearing total", expected_evidence=evidence)

	def test_inline_close_reports_stale_evidence_after_hard_reclassification(self):
		from kamra import folio
		evidence = self._display_legacy_variance()
		self.payload.update(category="2-hard", approvable=False)
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			folio.run_night_audit(PROP_A, business_date=YESTERDAY, mode="manual", acknowledge=["gl_control_tieout"],
			                     note="Reviewed the clearing total", expected_evidence=evidence)


class TestReviewTransactions(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		from unittest.mock import patch

		from kamra.tests.test_invoice_corrections import _second_connection

		self.writer = _second_connection()
		self.addCleanup(self.writer.close)
		self.reader = _second_connection()
		self.prop = "Test Review " + frappe.generate_hash(length=12)
		self.marker = frappe.generate_hash(length=16)
		self.addCleanup(self._clean_committed_rows)
		self.addCleanup(self.reader.close)
		self.enterContext(patch.object(frappe.local, "db", self.reader))
		self.enterContext(patch.object(frappe, "in_test", False))
		self.writer.sql("INSERT INTO `tabProperty` (name, business_date) VALUES (%s, %s)", (self.prop, TODAY))
		self.writer.commit()
		self.reader.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
		self.reader.begin()

	def _clean_committed_rows(self):
		self.writer.sql("DELETE FROM `tabNight Audit Run` WHERE property=%s", self.prop)
		self.writer.sql("DELETE FROM `tabProperty` WHERE name=%s", self.prop)
		self.writer.sql("DELETE FROM `tabToDo` WHERE name=%s", self.marker)
		self.writer.commit()

	def test_draft_collision_preserves_pre_savepoint_marker(self):
		from unittest.mock import patch

		from kamra import night_audit

		self.reader.sql("INSERT INTO `tabToDo` (name) VALUES (%s)", self.marker)
		self.reader.savepoint("after_caller_write")
		self.reader.rollback(save_point="after_caller_write")
		self.assertIsNone(night_audit._draft(self.prop, TODAY))
		with patch.object(frappe.local, "db", self.writer):
			draft = night_audit._draft(self.prop, TODAY, create=True)
			self.writer.commit()

		check = dict(key="arrivals", title="Outstanding arrivals", count=1, severity="block")
		with patch.object(night_audit, "run_checks", return_value=[check]):
			try:
				result = night_audit.eod_acknowledge(self.prop, check["key"], "Reviewed arrivals", business_date=TODAY)
			except frappe.TimestampMismatchError:
				pass  # A retry is safe only while the caller still owns its transaction.
			else:
				self.assertEqual(result["audit"], draft)
		self.assertEqual(self.reader.sql("SELECT name FROM `tabToDo` WHERE name=%s", self.marker), ((self.marker,),))

	def test_post_cmd_refreshes_snapshot(self):
		from unittest.mock import patch

		from kamra import night_audit

		read = "SELECT name FROM `tabToDo` WHERE name=%s"
		self.assertEqual(self.reader.sql(read, self.marker), ())
		self.writer.sql("INSERT INTO `tabToDo` (name) VALUES (%s)", self.marker)
		self.writer.commit()
		self.assertEqual(self.reader.sql(read, self.marker), ())
		with (
			patch.object(frappe.local, "request", frappe._dict(path="/", method="POST"), create=True),
			patch.object(frappe.local, "form_dict", frappe._dict(cmd="kamra.api.run_night_audit", property=self.prop)),
		):
			night_audit.prepare_review_request()
		self.assertEqual(self.reader.sql(read, self.marker), ((self.marker,),))
