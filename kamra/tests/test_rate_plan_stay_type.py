"""Rate Plan configuration and eligibility contracts."""
import json
import unittest
from pathlib import Path


class RatePlanSchemaTest(unittest.TestCase):
	def test_stay_type_and_permanent_controls(self):
		path = Path(__file__).resolve().parents[1] / "kamra/doctype/rate_plan/rate_plan.json"
		meta = json.loads(path.read_text())
		fields = {f["fieldname"]: f for f in meta["fields"]}
		self.assertIn("stay_type", fields)
		self.assertEqual(fields["stay_type"]["fieldtype"], "Select")
		self.assertEqual(fields["stay_type"]["default"], "Overnight")
		self.assertEqual(fields["stay_type"]["options"].splitlines(), [
			"Overnight", "Day Use", "Overnight and Day Use",
		])
		for name in ("min_stay_through", "max_stay_through"):
			self.assertIn(name, meta["field_order"])
			self.assertEqual(fields[name]["fieldtype"], "Int")
			self.assertEqual(int(fields[name]["default"]), 0)
