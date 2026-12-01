"""Check the shipped role matrix without a Frappe site."""

import json
import unittest
from pathlib import Path


class ReasonCodeDocPermTest(unittest.TestCase):
	def test_posting_roles_have_read_access_only(self):
		path = Path(__file__).resolve().parents[1] / "kamra/doctype/reason_code/reason_code.json"
		rows = json.loads(path.read_text())["permissions"]
		for role in ("Front Desk", "Kamra Agent"):
			with self.subTest(role=role):
				grants = {k for row in rows if row["role"] == role for k, v in row.items() if v == 1}
				self.assertEqual(grants, {"read", "print", "email", "report"})
