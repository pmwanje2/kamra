import json
import unittest
from pathlib import Path


class TestMealPlanPackageSchema(unittest.TestCase):
	def test_package_element_child_table(self):
		path = Path(__file__).parents[1] / "kamra/doctype/meal_plan/meal_plan.json"
		meta = json.loads(path.read_text())
		self.assertIn("package_elements", meta["field_order"])
		field = next(f for f in meta["fields"] if f["fieldname"] == "package_elements")
		self.assertEqual((field["fieldtype"], field["options"]), ("Table", "Package Element"))
