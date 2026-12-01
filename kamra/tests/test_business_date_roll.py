"""Business-date hook transaction boundaries, exercised without a running site."""

import sys
import unittest
from datetime import date
from unittest.mock import Mock, patch

from kamra.tests.test_health_white_label import load


class TestBusinessDateRoll(unittest.TestCase):
	def setUp(self):
		self.state = {"Hotel": "2026-01-31"}
		self.snapshots = {}
		self.payload = dict(property="Hotel", closed_date="2026-01-31", business_date="2026-02-01")
		self.frappe = Mock()
		db = self.frappe.db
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
		self.assertEqual(self.state, {"Hotel": "2026-02-01", "first": True, "last": True})

	def test_event_is_scheduled_after_commit(self):
		self.roll("Hotel")
		self.frappe.publish_realtime.assert_called_once_with("kamra_business_date_rolled", self.payload, after_commit=True)
