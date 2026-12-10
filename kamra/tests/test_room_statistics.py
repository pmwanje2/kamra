"""ADR and accounting revenue for rooms billed before their service night."""
from kamra import folio, reports
from kamra.tests.audit_fixtures import (
	PROP_A,
	AuditTestCase,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestAdvanceBilledADR(AuditTestCase):
	def test_each_nights_rate_and_posted_revenue(self):
		first, second = "2026-11-26", "2026-11-27"
		make_property(PROP_A, business_date=first)
		rt = make_room_type(PROP_A, "STD", base_price=1000)
		res = make_reservation(PROP_A, rt, first, "2026-11-28", status="Checked In", room=make_room(PROP_A, rt, "101"))
		folio.post_remaining_nights(res)
		days = [reports._day_stats(PROP_A, day, 1) for day in (first, second)]
		# Each night earns its share of the advance bill.
		self.assertEqual([d["room_revenue"] for d in days], [1000, 1000])
		self.assertEqual([d["rooms_sold"] for d in days], [1, 1])
		self.assertEqual([d["adr"] for d in days], [1000, 1000])
