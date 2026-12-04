import json
import unittest
from pathlib import Path


class TestGuestSalutation(unittest.TestCase):
	def test_guest_and_reservation_fields(self):
		root = Path(__file__).resolve().parents[1] / "kamra" / "doctype"
		def schema(name):
			return json.loads((root / name / (name + ".json")).read_text())

		guest = schema("guest")
		order = guest["field_order"]
		self.assertEqual(order[order.index("first_name") - 1], "salutation")
		field = next(f for f in guest["fields"] if f["fieldname"] == "salutation")
		self.assertEqual((field["fieldtype"], field["options"]), ("Link", "Salutation"))
		res = schema("reservation")
		field = next(f for f in res["fields"] if f["fieldname"] == "salutation")
		self.assertEqual((field["fieldtype"], field["read_only"], field["fetch_from"]),
		                 ("Data", 1, "guest.salutation"))
