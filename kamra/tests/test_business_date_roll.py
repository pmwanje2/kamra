"""Business-date hook transaction boundaries, exercised without a running site."""

import sys
import unittest
from datetime import date
from itertools import count
from unittest.mock import Mock, patch

from kamra.tests.test_health_white_label import load


class TestBusinessDateRoll(unittest.TestCase):
	def setUp(self):
		self.state = {"Hotel": "2026-01-31"}
		self.snapshots = {}
		self.payload = dict(property="Hotel", closed_date="2026-01-31", business_date="2026-02-01")
		self.frappe = Mock()
		self.frappe.local.message_log = ["existing"]
		hashes = count()
		self.frappe.generate_hash.side_effect = lambda length: f"{next(hashes):0{length}x}"
		self.after_commit = []
		self.delivered = []
		self.frappe.publish_realtime.side_effect = self.publish
		db = self.frappe.db
		db._disable_transaction_control = 0
		db.after_commit.add.side_effect = self.after_commit.append
		db.commit.side_effect = self.commit
		db.get_value.side_effect = lambda dt, name, field: self.state[name]
		db.set_value.side_effect = lambda dt, name, field, value, **kw: self.state.update({name: str(value)})
		db.savepoint.side_effect = lambda name: self.snapshots.update({name: self.state.copy()})
		db.rollback.side_effect = self.rollback
		self.frappe.get_hooks.return_value = []
		deps = patch.dict(sys.modules, {
			"frappe": self.frappe,
			"frappe.utils": Mock(add_days=lambda *_: date(2026, 2, 1)),
			"kamra.housekeeping": Mock(),
		})
		deps.start()
		self.addCleanup(deps.stop)
		self.roll = load("business_date").advance_business_date

	def publish(self, event, payload, after_commit=False):
		if after_commit:
			self.after_commit.append(lambda: self.delivered.append((event, payload)))
		else:
			self.delivered.append((event, payload))

	def commit(self):
		if self.frappe.db._disable_transaction_control:
			return
		callbacks, self.after_commit = self.after_commit, []
		for callback in callbacks:
			callback()

	def rollback(self, *, save_point):
		self.state = self.snapshots[save_point].copy()

	def test_hook_observes_advanced_property(self):
		observed = []
		hook = Mock(side_effect=lambda **kw: observed.append(self.state["Hotel"]))
		self.frappe.get_hooks.return_value = ["outlet.roll"]
		self.frappe.get_attr.return_value = hook
		self.roll("Hotel")
		self.frappe.get_hooks.assert_called_once_with("kamra_after_business_date_roll")
		self.frappe.get_attr.assert_called_once_with("outlet.roll")
		hook.assert_called_once_with(**self.payload)
		self.assertEqual(observed, ["2026-02-01"])

	def test_failed_hook_rolls_back_only_its_own_writes(self):
		def fail(**kw):
			self.frappe.local.message_log.append("outlet failed")
			self.state["partial"] = True
			raise RuntimeError("outlet unavailable")

		hooks = {
			"outlet.first": lambda **kw: self.state.update(first=True),
			"outlet.fail": fail,
			"outlet.last": lambda **kw: self.state.update(last=True),
		}
		self.frappe.get_hooks.return_value = list(hooks)
		self.frappe.get_attr.side_effect = hooks.__getitem__
		self.roll("Hotel")
		self.frappe.db.rollback.assert_called_once()
		self.frappe.log_error.assert_called_once_with(title="Business date roll hook failed: outlet.fail")
		calls = [call[0] for call in self.frappe.mock_calls]
		self.assertLess(calls.index("db.rollback"), calls.index("log_error"))
		self.assertEqual(self.frappe.local.message_log, ["existing"])
		self.assertEqual(self.frappe.db._disable_transaction_control, 0)
		self.assertEqual(self.state, {"Hotel": "2026-02-01", "first": True, "last": True})

	def test_event_is_scheduled_after_commit(self):
		self.roll("Hotel")
		self.frappe.publish_realtime.assert_not_called()
		self.frappe.db.commit()
		self.assertEqual(self.delivered, [("kamra_business_date_rolled", self.payload)])

	def test_rolled_back_audit_does_not_broadcast_on_failure_log_commit(self):
		self.frappe.db.savepoint("kamra_na_run")
		self.roll("Hotel")
		self.frappe.db.rollback(save_point="kamra_na_run")
		self.frappe.db.commit()
		self.assertEqual(self.delivered, [])

	def test_hook_cannot_commit_and_restores_enclosing_guard(self):
		db = self.frappe.db
		db._disable_transaction_control = 1
		depths = []

		def try_commit(**kw):
			depths.append(db._disable_transaction_control)
			db.commit()

		self.frappe.get_hooks.return_value = ["outlet.commit"]
		self.frappe.get_attr.return_value = try_commit
		self.roll("Hotel")
		self.assertEqual(depths, [2])
		self.assertEqual(db._disable_transaction_control, 1)

	def test_nested_roll_uses_distinct_savepoint(self):
		self.frappe.get_hooks.return_value = ["outlet.roll"]
		self.frappe.get_attr.side_effect = [lambda **kw: self.roll("Hotel"), lambda **kw: None]
		self.roll("Hotel")
		names = [call.args[0] for call in self.frappe.db.savepoint.call_args_list]
		self.assertEqual(len(set(names)), 2)
