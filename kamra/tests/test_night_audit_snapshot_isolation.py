"""End-of-day dispatch and two-tab transactions on MariaDB in both snapshot modes."""

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days

from kamra import night_audit as audit
from kamra.kamra.doctype.night_audit_run.night_audit_run import NightAuditRun
from kamra.tests.audit_fixtures import TODAY
from kamra.tests.test_invoice_corrections import _second_connection


class SnapshotScenarios:
	def setUp(self):
		super().setUp()
		self.reader = _second_connection()
		self.writer = _second_connection()
		self.addCleanup(self.writer.close)
		self.addCleanup(self.reader.close)
		self.enterContext(patch.object(frappe.local, "db", self.reader))
		self.enterContext(patch.object(frappe, "in_test", False))
		self.enterContext(patch.object(frappe.local, "message_log", []))
		check = dict(key="arrivals", title="Outstanding arrivals", count=1, severity="block")
		self.enterContext(patch.object(audit, "run_checks", return_value=[check]))
		for db in (self.reader, self.writer):
			self.assertTrue(db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"))
			db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
			db.sql("SET SESSION innodb_snapshot_isolation = %s", (self.mode,))
			self.assertEqual(db.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0], self.mode)
		self.prop = "Test EOD " + frappe.generate_hash(length=12)
		self.marker = frappe.generate_hash(length=16)
		self.fresh = frappe.generate_hash(length=16)
		self.writer.sql("INSERT INTO `tabProperty` (name, business_date) VALUES (%s, %s)", (self.prop, TODAY))
		self.writer.commit()
		self.reader.begin()

	def tearDown(self):
		try:
			self.reader.rollback()
			self.writer.rollback()
			self.writer.sql("DELETE FROM `tabNight Audit Run` WHERE property=%s", self.prop)
			self.writer.sql("DELETE FROM `tabProperty` WHERE name=%s", self.prop)
			self.writer.sql("DELETE FROM `tabToDo` WHERE name IN (%s, %s)", (self.marker, self.fresh))
			self.writer.commit()
		finally:
			super().tearDown()

	def _todo(self, db, name):
		return db.sql("SELECT description FROM `tabToDo` WHERE name=%s", name)

	def _marker(self, hidden=False, draft=None):
		self.reader.sql("INSERT INTO `tabToDo` (name, description) VALUES (%s, 'original')", self.marker)
		self.reader.savepoint("caller_outer")
		if hidden:
			self.reader.savepoint("after_marker")
			self.reader.rollback(save_point="after_marker")
		self.assertEqual(self.reader.transaction_writes, 0 if hidden else 1)
		self.assertEqual(audit._draft(self.prop, TODAY), draft)

	def _assert_intact(self, writes):
		self.assertEqual(self.reader.transaction_writes, writes)
		self.assertEqual(self.reader.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0], self.mode)
		self.assertNotIn("already exists", str(frappe.local.message_log).lower())
		self.assertEqual(self._todo(self.reader, self.marker), (("original",),))
		self.reader.rollback(save_point="caller_outer")
		self.assertEqual(self._todo(self.reader, self.marker), (("original",),))

	def _assert_locked(self, locked=True):
		query = "SELECT name FROM `tabProperty` WHERE name=%s FOR UPDATE NOWAIT"
		try:
			if locked:
				with self.assertRaises(frappe.QueryTimeoutError) as caught:
					self.writer.sql(query, self.prop)
				self.assertEqual(caught.exception.__cause__.args[0], 1205)
			else:
				self.assertEqual(self.writer.sql(query, self.prop), ((self.prop,),))
		finally:
			self.writer.rollback()

	def _dispatch(self, path="/api/method/kamra.api.run_night_audit", http_method="POST", **fields):
		with (
			patch.object(frappe.local, "request", frappe._dict(path=path, method=http_method), create=True),
			patch.object(frappe.local, "form_dict", frappe._dict(property=self.prop, **fields)),
		):
			audit.prepare_review_request()

	def test_hidden_preamble_write_survives_and_property_is_locked(self):
		self._marker(hidden=True)
		self._dispatch()
		self.assertEqual(self._todo(self.writer, self.marker), (("original",),))
		self._assert_locked()

	def test_get_on_post_only_acknowledgement_preserves_transaction(self):
		self._marker()
		self._dispatch("/api/method/kamra.night_audit.eod_acknowledge",
		               http_method="GET", key="gl_control_tieout")
		self.assertFalse(self._todo(self.writer, self.marker))
		self._assert_locked(False)
		self._assert_intact(1)

	def test_counted_write_and_fresh_snapshot(self):
		self._marker()
		self.assertFalse(self._todo(self.reader, self.fresh))
		self.writer.sql("INSERT INTO `tabToDo` (name) VALUES (%s)", self.fresh)
		self.writer.commit()
		self._dispatch()
		self.assertTrue(self._todo(self.reader, self.fresh))
		self._assert_locked()

	def test_preamble_after_commit(self):
		calls = []
		self.reader.after_commit.add(lambda: calls.append("committed"))
		self._dispatch()
		self.assertEqual(calls, ["committed"])

	def test_after_commit_snapshot_sees_changed_gl_evidence(self):
		key = "gl_control_tieout"
		self.writer.sql("INSERT INTO `tabToDo` (name, description) VALUES (%s, 'old')", self.fresh)
		self.writer.commit()

		def evidence():
			return self._todo(self.reader, self.fresh)[0][0]

		def after_commit():
			self.assertEqual(evidence(), "old")
			self.writer.sql("UPDATE `tabToDo` SET description='new' WHERE name=%s", self.fresh)
			self.writer.commit()

		self.reader.after_commit.add(after_commit)
		self._dispatch("/api/method/kamra.night_audit.eod_acknowledge", key=key)
		observed = []

		def checks(*args):
			observed.append(evidence())
			return [dict(key=key, title="GL variance", count=1, severity="block", action="Review variance", fingerprint=observed[-1])]

		with patch.object(audit, "run_checks", checks), patch.object(audit, "can_override_gl_variance", return_value=True):
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
				audit.eod_acknowledge(self.prop, key, "Reviewed GL variance", expected_evidence="old",
				                      business_date=TODAY)
		self.assertEqual(observed, ["new"])

	def _gl_review(self):
		# Stand in for the optional ERP bridge with a two-session InnoDB GL.
		table = f"`test_gl_{self.fresh}`"
		self.writer.sql(f"CREATE TABLE {table} (debit INT NOT NULL) ENGINE=InnoDB")

		def drop_ledger():
			self.reader.rollback()
			self.writer.rollback()
			self.writer.sql(f"DROP TABLE {table}")

		self.addCleanup(drop_ledger)
		self.writer.sql(f"INSERT INTO {table} VALUES (10)")
		self.writer.commit()

		def tieout(property, bd):
			total = self.reader.sql(f"SELECT SUM(debit) FROM {table}")[0][0]
			return dict(status="Variance", category="2", approvable=True,
			            fingerprint=str(int(total)), controls=[dict(status="Variance", variance=int(total))])

		self.enterContext(patch.object(audit, "_fetch_gl_control_tieout", tieout))
		self.enterContext(patch.object(audit, "run_checks", side_effect=lambda prop, bd, *args:
			[audit.check_gl_control_tieout(prop, bd)]))
		self.enterContext(patch("kamra.folio.nowdate", return_value=TODAY))
		args = dict(business_date=TODAY, acknowledge=["gl_control_tieout"],
		            expected_evidence="10", note="Reviewed the ledger balance")

		def post_entry():
			self.writer.sql(f"INSERT INTO {table} VALUES (5)")
			self.writer.commit()

		return args, post_entry

	def _multi_segment_review(self, prefix, acknowledge):
		from kamra import api
		args, post_entry = self._gl_review()
		self.assertEqual(audit.check_gl_control_tieout(self.prop, TODAY)["fingerprint"], "10")
		post_entry()
		if acknowledge:
			self._dispatch(prefix + "kamra.night_audit.eod_acknowledge/method/extra", key="gl_control_tieout")
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
				audit.eod_acknowledge(self.prop, "gl_control_tieout", args["note"], "10", TODAY)
		else:
			self._dispatch(prefix + "kamra.api.run_night_audit/method/extra")
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
				api.run_night_audit(self.prop, **args)

	def test_v1_close_with_path_suffix(self):
		self._multi_segment_review("/api/v1/method/", False)

	def test_unversioned_close_with_path_suffix(self):
		self._multi_segment_review("/api/method/", False)

	def test_v1_acknowledge_with_path_suffix(self):
		self._multi_segment_review("/api/v1/method/", True)

	def test_unversioned_acknowledge_with_path_suffix(self):
		self._multi_segment_review("/api/method/", True)

	def test_mcp_close_after_policy_read(self):
		from kamra import mcp_http
		args, post_entry = self._gl_review()
		policy = mcp_http.property_policy

		def read_policy(property):
			result = policy(property)
			post_entry()
			return result

		with patch.object(mcp_http, "property_policy", read_policy):
			result = mcp_http._tools_call(dict(name="run_night_audit", arguments=args),
			                              frappe._dict(property=self.prop, user=frappe.session.user))
		self.assertTrue(result["isError"])
		self.assertIn("[HSP-NA-GL-003]", result["content"][0]["text"])
		self.assertEqual(str(self.reader.get_value("Property", self.prop, "business_date")), TODAY)

	def test_assistant_close_after_precheck_preserves_turn_write(self):
		from kamra import assistant
		args, post_entry = self._gl_review()
		assistant._settings(self.prop)
		precheck = audit.night_audit_precheck(self.prop)
		self.assertEqual(precheck["checks"][0]["fingerprint"], "10")
		self._marker()
		post_entry()
		with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
			assistant._run_tool("run_night_audit", args, self.prop)
		self.assertEqual(self._todo(self.writer, self.marker), (("original",),))

	def _visible_draft_changed(self):
		with patch.object(frappe.local, "db", self.writer):
			name = audit.eod_session(self.prop)["audit"]
			self.writer.commit()
		self._marker(draft=name)
		self.assertEqual(self._other_tab(), name)

	def test_progress_after_visible_draft_changed(self):
		self._visible_draft_changed()
		with self.assertRaises(frappe.TimestampMismatchError):
			audit.eod_progress(self.prop, step=2, business_date=TODAY)
		self._assert_intact(1)

	def test_ack_after_visible_draft_changed(self):
		self._visible_draft_changed()
		with self.assertRaises(frappe.TimestampMismatchError):
			audit.eod_acknowledge(self.prop, "arrivals", "Reviewed arrivals", business_date=TODAY)
		self._assert_intact(1)

	def test_dispatch_gates_commit_and_lock(self):
		close = "kamra.api.run_night_audit"
		ack = "/api/method/kamra.night_audit.eod_acknowledge"
		for path, fields, roles, accepted in (
			("/api/method/" + close, {}, ["Night Auditor"], True),
			("/api/v2/method/" + close, {}, ["Night Auditor"], True),
			("/", {"cmd": close}, ["Night Auditor"], True),
			(ack, {"key": "gl_control_tieout"}, ["Night Auditor"], True),
			(ack, {"key": "arrivals"}, ["Night Auditor"], False),
			("/api/method/kamra.api.property_locale", {}, ["Night Auditor"], False),
			("/api/method/" + close, {}, [], False),
		):
			with self.subTest(path=path, fields=fields, roles=roles), patch.object(frappe, "get_roles", return_value=roles):
				calls = []
				self.reader.after_commit.add(lambda: calls.append("committed"))
				try:
					self._dispatch(path, **fields)
					self._assert_locked(accepted)
					self.assertEqual(bool(calls), accepted)
				finally:
					self.reader.rollback()

	def _other_tab(self):
		with patch.object(frappe.local, "db", self.writer):
			name = audit.eod_session(self.prop)["audit"]
			audit.eod_progress(self.prop, step=3, notes="from tab B", business_date=TODAY)
			self.writer.commit()
		return name

	def _ack_collision(self, hidden):
		self._marker(hidden)
		name = self._other_tab()
		query = "SELECT acknowledgements FROM `tabNight Audit Run` WHERE name=%s"
		before = self.writer.sql(query, name)
		self.assertEqual(len(before), 1)
		with self.assertRaises(frappe.TimestampMismatchError):
			audit.eod_acknowledge(self.prop, "arrivals", "Reviewed arrivals", business_date=TODAY)
		self._assert_intact(0 if hidden else 1)
		self.writer.rollback()
		self.assertEqual(self.writer.sql(query, name), before)

	def test_ack_collision(self):
		self._ack_collision(False)

	def test_ack_collision_after_savepoint_rollback(self):
		self._ack_collision(True)

	def test_progress_collision(self):
		self._marker()
		name = self._other_tab()
		with self.assertRaises(frappe.TimestampMismatchError):
			audit.eod_progress(self.prop, step=2, business_date=TODAY)
		self._assert_intact(1)
		self.assertEqual(self.writer.sql("SELECT eod_step FROM `tabNight Audit Run` WHERE name=%s", name), ((3,),))

	def test_two_tabs_resume_committed_progress(self):
		self._marker()
		name = self._other_tab()
		result = audit.eod_session(self.prop)
		self.assertEqual((result["audit"], result["status"], result["current_step"], result["notes"]),
		                 (name, "Draft", 3, "from tab B"))
		self._assert_intact(1)

	def test_first_tab_holds_property_lock_until_commit(self):
		audit.eod_session(self.prop)
		self._assert_locked()
		self.reader.commit()
		self._assert_locked(False)

	def _roll_date(self):
		self._marker()
		self.writer.sql("UPDATE `tabProperty` SET business_date=%s WHERE name=%s", (add_days(TODAY, 1), self.prop))
		self.writer.commit()

	def _assert_closed_date_intact(self):
		self.assertFalse(self.reader.sql("SELECT name FROM `tabNight Audit Run` WHERE property=%s AND business_date=%s",
		                                 (self.prop, TODAY)))
		self._assert_intact(1)

	def test_progress_after_date_roll(self):
		self._roll_date()
		with self.assertRaisesRegex(frappe.ValidationError, "business date has changed"):
			audit.eod_progress(self.prop, step=2, business_date=TODAY)
		self._assert_closed_date_intact()

	def test_open_after_date_roll(self):
		self._roll_date()
		with self.assertRaisesRegex(frappe.ValidationError, "business date has changed"):
			audit.eod_session(self.prop)
		self._assert_closed_date_intact()

	def test_failed_insert_restores_savepoint(self):
		self._marker()
		def fail_insert(*args, **kwargs):
			self.reader.sql("UPDATE `tabToDo` SET description='changed' WHERE name=%s", self.marker)
			raise frappe.ValidationError("insert refused")

		with patch.object(NightAuditRun, "db_insert", fail_insert), self.assertRaisesRegex(frappe.ValidationError, "insert refused"):
			audit.eod_session(self.prop)
		self._assert_intact(1)


class TestSnapshotOff(SnapshotScenarios, IntegrationTestCase):
	mode = 0


class TestSnapshotOn(SnapshotScenarios, IntegrationTestCase):
	mode = 1
