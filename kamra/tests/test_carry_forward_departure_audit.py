"""A departure acknowledged during Night Audit still closes its carried allowances."""

from unittest.mock import patch

import frappe

from kamra import folio
from kamra.ledger import ensure_default_transaction_codes
from kamra.settings import get_setting
from kamra.tests.audit_fixtures import (
	PROP_A,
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


class TestCarryForwardDepartureAudit(AuditTestCase):
	def test_acknowledged_departure_settles_unused_allowances_without_posting_room(self):
		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY)
		ensure_default_transaction_codes()
		self.assertFalse(get_setting(PROP_A, "na_auto_extend"))
		rt = make_room_type(PROP_A)
		res = make_reservation(
			PROP_A, rt, d(-3), YESTERDAY, status="Checked In", room=make_room(PROP_A, rt, "101")
		)
		for day in (d(-2), YESTERDAY):
			frappe.get_doc(
				{
					"doctype": "Reservation Package Allowance",
					"reservation": res.name,
					"property": PROP_A,
					"business_date": day,
					"element_name": "Breakfast",
					"transaction_code": "1100",
					"allocated_amount": 12,
					"consumed_amount": 4,
				}
			).insert(ignore_permissions=True)

		with patch("kamra.packages._carries_forward_within_stay", return_value=True):
			result = folio.run_night_audit(
				PROP_A, mode="manual", acknowledge=["departures_due"], note="Desk confirmed departure"
			)

		self.assertIn("departures_due", result["acknowledged"])
		self.assertEqual(str(result["next_business_date"]), TODAY)
		self.assertEqual(result["room_charges_posted"], 0)
		self.assertEqual(charges(res.name, "Room"), [])
		rows = frappe.get_all(
			"Reservation Package Allowance",
			filters={"reservation": res.name},
			fields=["status", "settled_on", "breakage_amount"],
		)
		self.assertEqual(
			[(row.status, str(row.settled_on), row.breakage_amount) for row in rows],
			[("Settled", YESTERDAY, 8)] * 2,
		)
		self.assertEqual((result["package_breakage_count"], result["package_breakage_total"]), (2, 16))
