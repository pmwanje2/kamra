"""An external outlet owns the sale, including the part transferred to a folio."""

from contextlib import ExitStack
from unittest.mock import patch

import frappe

from kamra import api, audit_report, cashier, night_audit, outlet_checks, reports
from kamra import audit_pack_details as detail
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	guest_folio,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)
from kamra.tests.bridge_fields import ensure_bridge_field

OUTLET = dict(outlet="GRILL", name="Grill", bills=3, food=100, beverage=50, to_rooms=40, total=150)


class OutletAuditBridgeTestCase(AuditTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_bridge_field("Folio Charge", "source_ref")

	def setUp(self):
		super().setUp()
		self.at(TODAY, "kamra.folio", "kamra.business_date", "kamra.ledger")
		make_property(PROP_A, business_date=TODAY)
		self.answers = {}
		stack = self.enterContext(ExitStack())
		stack.enter_context(patch("kamra.erp_books.erp_pos_url", return_value="/pos"))
		stack.enter_context(patch("kamra.erp_bridge.bridge_call", side_effect=self.provider))

	def provider(self, method, *, response_types, **form):
		if method not in self.answers:
			return None
		self.assertEqual(form["property"], PROP_A)
		if method.endswith("outlet_revenue_summary"):
			if not form["from_date"] <= TODAY <= form["to_date"]:
				return {"outlets": [], "folio_source_refs": []}
		else:
			self.assertEqual(form["business_date"], TODAY)
		return self.answers[method]

	def test_public_outlet_and_night_audit_rows_omit_join_keys(self):
		raw = {
			"outlets": [OUTLET],
			"payments_by_mode": [
				dict(
					outlet="GRILL",
					outlet_name="Grill",
					mode="Card",
					amount=77,
					txns=1,
					is_room_charge=False,
					is_direct_bill=False,
				)
			],
		}
		self.answers[outlet_checks.OUTLET_REVENUE] = raw
		report = audit_report.night_audit_report(PROP_A, TODAY)
		summaries = [outlet_checks.outlet_revenue_summary(PROP_A, TODAY, TODAY), *report["periods"]]
		with self.subTest(source="public normalizer"):
			summaries.append(outlet_checks.normalize_erp_outlet_summary(raw, 2))
		for i, summary in enumerate(summaries):
			for field in ("outlets", "payments_by_mode"):
				with self.subTest(summary=i, field=field):
					(row,) = summary[field]
					self.assertNotIn("outlet_key", row)

	def test_optional_discount_split(self):
		self.answers[outlet_checks.OUTLET_REVENUE] = {
			"outlets": [{**OUTLET, "discounts": 5, "item_discount": 2, "order_discount": 3}]
		}
		(row,) = outlet_checks.outlet_revenue_summary(PROP_A, TODAY, TODAY)["outlets"]
		self.assertEqual((row.get("item_discount"), row.get("order_discount")), (2, 3))

	def test_controls_visibility(self):
		with patch.object(outlet_checks, "_report", return_value={"controls": [], "detail": False}):
			self.assertIs(outlet_checks.outlet_controls(PROP_A, TODAY, TODAY).get("detail"), False)

	def test_period_settlement_evidence(self):
		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			for period in audit_report.build(PROP_A, TODAY)["periods"]:
				self.assertIn("by_tender_currency", period["collections"])
				for key in (
					"payments",
					"pass_through",
					"city_receipts",
					"write_offs",
					"delta_g",
					"package_entitlement",
				):
					self.assertIn(key, period["departmental_reconciliation"])

	def test_revenue(self):
		rt = make_room_type(PROP_A, "STD", base_price=1000)
		res = make_reservation(
			PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "101")
		)
		folio = guest_folio(res.name)
		for description, amount in (("desk", 12), ("transfer", 40)):
			api.add_folio_charge(folio, "Food & Beverage", description, amount, gst_rate=0)
		frappe.db.set_value(
			"Folio Charge", {"parent": folio, "description": "transfer"}, "source_ref", "CHECK-1"
		)
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [OUTLET],
			"folio_source_refs": ["CHECK-1"],
		}
		(outlet,) = audit_report._outlets(PROP_A, TODAY, TODAY)
		self.assertEqual({key: outlet[key] for key in OUTLET}, OUTLET)
		for p in audit_report.build(PROP_A, TODAY)["periods"]:
			self.assertEqual((p["food"], p["beverage"], p["total_revenue"]), (112, 50, 162))
		depts = {r["department"]: r["amount"] for r in audit_report.departments(PROP_A, TODAY, TODAY)}
		self.assertEqual(depts, {"Rooms": 0, "Grill": 150, "Food and beverage on folios": 12})
		flash = reports.manager_flash(PROP_A, TODAY)
		for stats in (flash["today"], flash["mtd"], reports._day_stats(PROP_A, TODAY, 1)):
			self.assertEqual(stats["total_revenue"], 162)

	def test_sessions(self):
		desk = cashier.open_session(PROP_A, opening_float=20)["name"]
		session = dict(
			session="SHIFT",
			outlet="GRILL",
			terminal="1",
			user="erp",
			user_name="Outlet cashier",
			business_date=TODAY,
			status="Closed",
			source="POS",
			opened_at="2000-01-01 10:00:00",
			closed_at=TODAY,
			opening_float=20,
			cash=10,
			card=5,
			upi=0,
			other=0,
			room_charge=40,
			paid_outs=0,
			drops=0,
			petty_cash=0,
			expected_cash=30,
			counted_cash=28,
			variance=-2,
		)
		session.update(
			outlet_name="Grill",
			cost_center="OPER",
			direct_bill=15,
			payment_modes=[{"mode": "Card", "expected": 5, "counted": 5, "difference": 0}],
		)
		self.answers["hospitality_kamra.outlet_cashier_sessions"] = {"sessions": [session]}
		rows = night_audit._cashier_sessions(PROP_A, TODAY)
		self.assertEqual([r["session"] for r in rows], ["SHIFT", desk])
		self.assertEqual(rows[0]["variance"], -2)
		self.assertEqual(rows[0]["payment_modes"], session["payment_modes"])
		self.assertEqual(rows[0]["cost_center"], "OPER")

	def test_postings(self):
		self.answers["hospitality_kamra.outlet_room_postings"] = {
			"postings": [
				dict(
					name="CHECK-1",
					outlet="Grill",
					room="101",
					reservation="R1",
					folio="F1",
					table_no=None,
					amount=40,
					posted_at=TODAY,
					mismatch=True,
					net_amount=35,
					tax_amount=5,
					allowance_applied=0,
					guest_name="Guest",
					outlet_name="Grill",
				)
			]
		}
		result = night_audit.check_pos_room_postings(PROP_A, TODAY)
		self.assertEqual((result["count"], result["amount"], result["mismatches"]), (1, 40, 1))
		self.assertEqual(result["items"][0]["bill_no"], "CHECK-1")
		self.assertEqual(result["items"][0]["tax_amount"], 5)

	def test_invalid_payloads(self):
		key = "hospitality_kamra.outlet_revenue_summary"
		for outlets in ([dict(OUTLET, total=42)], [OUTLET, OUTLET], [dict(OUTLET, food=float("nan"))]):
			self.answers[key] = {"outlets": outlets, "folio_source_refs": []}
			with self.assertRaises(ValueError):
				outlet_checks.outlet_revenue_summary(PROP_A, TODAY, TODAY)
		self.answers["hospitality_kamra.outlet_cashier_sessions"] = {"sessions": [None]}
		self.answers["hospitality_kamra.outlet_room_postings"] = {"postings": [{}]}
		with self.assertRaises(ValueError):
			outlet_checks.outlet_cashier_sessions(PROP_A, TODAY)
		with self.assertRaises(ValueError):
			outlet_checks.outlet_room_postings(PROP_A, TODAY)

	def test_absent_provider(self):
		self.assertEqual(audit_report._outlets(PROP_A, TODAY, TODAY), [])
		self.assertEqual(night_audit._cashier_sessions(PROP_A, TODAY), [])
		self.assertEqual(night_audit.check_pos_room_postings(PROP_A, TODAY)["count"], 0)

	def test_operated_departments_and_settlement_routes(self):
		rt = make_room_type(PROP_A, "STD")
		make_room(PROP_A, rt, "101")
		make_room(PROP_A, rt, "102")
		rows = [
			dict(OUTLET, tax=12, covers=3, discounts=8),
			dict(
				OUTLET,
				outlet="WELL",
				name="Wellness",
				usali_department="Spa",
				food=0,
				beverage=0,
				other=80,
				total=80,
				tax=5,
				to_rooms=0,
			),
		]

		def tender(mode, amount, room=False, direct=False):
			return dict(
				outlet="GRILL",
				outlet_name="Grill",
				mode=mode,
				amount=amount,
				txns=1,
				is_room_charge=room,
				is_direct_bill=direct,
			)

		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": rows,
			"payments_by_mode": [
				tender("Card", 50),
				tender("Room", 40, True),
				tender("Invoice", 60, direct=True),
			],
		}
		day = audit_report._period(PROP_A, "Day", TODAY, TODAY, 2)
		self.assertEqual(
			(day["total_revenue"], day["tax"], day["gross_revenue"], day["trevpar"]), (230, 17, 247, 115)
		)
		self.assertEqual(sum(r["net"] for r in day["usali_departments"]), 230)
		flash = reports.manager_flash(PROP_A, TODAY)
		self.assertEqual((flash["today"]["fnb_revenue"], flash["today"]["other_revenue"]), (150, 80))
		self.assertEqual(flash["collections"]["grand_total"], 50)
		self.assertEqual(sum(r["amount"] for r in flash["collections"]["transfers"]), 100)
		pack = night_audit.build_pack(
			PROP_A, TODAY, checks=[], acknowledgements=[], summary={}, no_shows=[], held_late=[]
		)
		for key in (
			"revenue_centres",
			"room_status",
			"room_charges",
			"checked_out_settlements",
			"departmental_reconciliation",
			"cashier_collections_by_mode",
			"cashier_collections_by_user",
		):
			self.assertIn(key, pack)
			self.assertIn(key, night_audit.PACK_FIGURE_SECTIONS)
		self.assertEqual(pack["revenue_centres"]["day"]["outlets"][1]["gross_total"], 85)

	def test_catering_outlet_keeps_its_usali_department(self):
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [dict(OUTLET, usali_department="Banquets & Catering", tax=15)]
		}
		period = audit_report._period(PROP_A, "Day", TODAY, TODAY, 1)
		departments = {row["name"]: row for row in period["usali_departments"]}
		catering = departments["Banquets & Catering"]
		self.assertEqual((catering["net"], catering["tax"], period["banquets"]), (150, 15, 150))
		self.assertEqual([r["name"] for r in catering["children"]], ["Grill"])
		self.assertEqual(departments["Other Operated Departments"]["net"], 0)

	def test_invalid_optional_breakdown(self):
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [OUTLET],
			"folio_source_refs": [],
			"taxes_by_account": [{}],
		}
		with self.assertRaises(ValueError):
			outlet_checks.outlet_revenue_summary(PROP_A, TODAY, TODAY)

	def test_native_spa_sale_and_desk_receipt_reconcile(self):
		from kamra import pos
		from kamra.tests.test_folio_leaks import FolioLeaksTestCase

		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			outlet, item, _ = FolioLeaksTestCase.outlet(self)
			frappe.db.set_value("POS Outlet", outlet, "outlet_type", "Spa")
			order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")
			pos.pay_order(order["order"], "Cash")
			rt = make_room_type(PROP_A, "STD", base_price=1000)
			res = make_reservation(
				PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "101")
			)
			api.add_folio_payment(guest_folio(res.name), "Cash", 20)
			p = audit_report._period(PROP_A, "Day", TODAY, TODAY, 1)
			self.assertEqual((p["outlets"][0]["other"], p["tax"], p["gross_revenue"]), (200, 10, 210))
			f = reports.manager_flash(PROP_A, TODAY)
			self.assertEqual(f["today"]["other_revenue"], 200)
			(mode,) = f["collections"]["modes"]
			self.assertEqual((mode["front_desk"], mode["outlets"], mode["total"]), (20, 210, 230))

	def test_duplicated_room_coded_folio_charge(self):
		rt = make_room_type(PROP_A, "STD", base_price=1000)
		res = make_reservation(
			PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "101")
		)
		folio = guest_folio(res.name)
		api.add_folio_charge(folio, "Room", "Transfer", 40)
		frappe.db.set_value(
			"Folio Charge", {"parent": folio, "description": "Transfer"}, "source_ref", "CHECK-1"
		)
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [OUTLET],
			"folio_source_refs": ["CHECK-1"],
		}
		p = audit_report._period(PROP_A, "Day", TODAY, TODAY, 1)
		self.assertEqual((p["rooms_sold"], p["room_revenue"], p["total_revenue"]), (0, 0, 150))
		self.assertEqual(reports._day_stats(PROP_A, TODAY, 1)["total_revenue"], 150)

	def test_operational_detail_uses_checkout_business_date(self):
		from kamra import audit_pack_details as detail

		rt = make_room_type(PROP_A, "STD", base_price=1000)
		present = make_reservation(
			PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "101")
		)
		leaving = make_reservation(
			PROP_A, rt, d(-2), d(1), status="Checked In", room=make_room(PROP_A, rt, "102")
		)
		folio = guest_folio(leaving.name)
		api.add_folio_charge(folio, "Room", "Night", 100, gst_rate=0)
		api.add_folio_charge(folio, "Laundry", "Laundry", 15, gst_rate=0)
		api.add_folio_payment(folio, "Cash", 20)
		frappe.db.set_value(
			"Reservation", leaving.name, {"status": "Checked Out", "check_out_business_date": TODAY}
		)
		rows = detail.checked_out_settlements(PROP_A, TODAY)
		(row,) = [r for r in rows if r.name == folio]
		self.assertEqual((row.nights, row.room_revenue, row.extras, row.payment), (2, 100, 15, 20))
		(charge,) = detail.room_charges(PROP_A, TODAY)
		self.assertEqual((charge.reservation, charge.posted_rate), (leaving.name, 100))
		status = detail.room_status(PROP_A, TODAY, {"total_rooms": 2, "available_rooms": 2}, 0)
		self.assertEqual(
			(status["occupied"], status["vacant"], status["arrived_rooms"], status["checked_out_rooms"]),
			(1, 1, 1, 1),
		)
		self.assertEqual(sum(r["adults"] for r in status["pax_by_rate_plan"]), present.adults)

	def test_package_overage(self):
		rt = make_room_type(PROP_A, "STD")
		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		api.add_folio_charge(guest_folio(stay.name), "Meal Plan", "Breakfast", 60, gst_rate=0)
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [dict(OUTLET, food=40, beverage=0, total=40, package_allowance_applied=60)]
		}
		day = audit_report._period(PROP_A, "Day", TODAY, TODAY, 1)
		self.assertEqual(day["outlets"][0]["package_allowance_applied"], 60)
		self.assertEqual(day["total_revenue"], 100)
		self.assertEqual(reports.manager_flash(PROP_A, TODAY)["today"]["fnb_revenue"], 100)

	def test_routed_sale_and_return(self):
		from hashlib import sha256

		refs = ["SALE-" + sha256(ticket.encode()).hexdigest() for ticket in ("check", "return")]
		rt = make_room_type(PROP_A, "STD")
		from kamra.folio import open_window

		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		for folio, ref, amount in (
			(open_window(reservation=stay.name), refs[0], 100),
			(open_window(reservation=stay.name), refs[1], -20),
			(guest_folio(stay.name), None, 7),
		):
			description = "Routed window" if ref else "Desk correction (ORD-external)"
			api.add_folio_charge(folio, "Food & Beverage", description, abs(amount), gst_rate=0)
			frappe.db.set_value(
				"Folio Charge",
				{"parent": folio, "description": description},
				{"source_ref": ref, "amount": amount},
			)
		self.answers["hospitality_kamra.outlet_revenue_summary"] = {
			"outlets": [dict(OUTLET, food=80, beverage=0, total=80)],
			"folio_source_refs": refs,
		}
		self.assertEqual(audit_report._period(PROP_A, "Day", TODAY, TODAY, 3)["total_revenue"], 87)
		self.assertEqual(reports.range_stats(PROP_A, TODAY, TODAY, 3)["total_revenue"], 87)

	def test_unmatched_transfer(self):
		self.answers["hospitality_kamra.outlet_room_postings"] = {
			"postings": [
				dict(
					name="UNMATCHED",
					outlet="GRILL",
					room=None,
					reservation=None,
					folio=None,
					table_no=None,
					amount=40,
					posted_at=TODAY,
					mismatch=False,
				)
			]
		}
		checks = night_audit.run_checks(PROP_A, TODAY)
		(check,) = [c for c in checks if c["key"] == "pos_room_postings"]
		self.assertEqual((check["severity"], check["mismatches"], check["amount"]), ("warn", 1, 40))
		self.assertTrue(check["items"][0]["room_mismatch"])
		self.assertNotIn(check, night_audit.open_blockers(checks))

	def test_dashboard_permission(self):
		from kamra import dashboards

		def denied(method, **kwargs):
			if method.endswith("outlet_revenue_summary"):
				raise frappe.PermissionError("Outlet report access denied")
			return None

		with patch("kamra.erp_bridge.bridge_call", side_effect=denied):
			flash = reports.manager_flash(PROP_A, TODAY)
			owner = dashboards.owner_snapshot(PROP_A, TODAY)
			span = reports.range_stats(PROP_A, TODAY, TODAY, 1)
			with patch("kamra.api.my_properties", return_value=[{"name": PROP_A, "business_date": TODAY}]):
				portfolio = dashboards.portfolio_dashboard(TODAY)
		for result in (flash, flash["collections"], span, owner, portfolio, portfolio["properties"][0]):
			self.assertEqual(result["outlet_warning"]["status"], "Unverified")

	def test_receiving_cashier(self):
		from kamra.audit_pack_details import cashier_breakdown

		rt = make_room_type(PROP_A, "STD")
		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		folio = guest_folio(stay.name)
		cashier.open_session(PROP_A)
		payment = api.add_folio_payment(folio, "Cash", 75)
		frappe.db.set_value("Folio Payment", payment["name"], "owner", "creator@example.org")
		frappe.db.set_value(
			"Cashier Transaction", {"folio": folio, "kind": "Payment"}, "posted_by", "cashier@example.org"
		)
		rows = cashier_breakdown(PROP_A, TODAY, [], reports._collection_summary(PROP_A, TODAY, TODAY))
		self.assertEqual(rows["cashier_collections_by_user"], [{"user": "cashier@example.org", "amount": 75}])

		daily = detail.receipt_detail(PROP_A, TODAY)
		(receipt,) = daily["receipts"]
		self.assertEqual(receipt["posted_by"], "Administrator")
		self.assertEqual(
			daily["by_cashier_tender"],
			[{"posted_by": "cashier@example.org", "posted_by_id": "cashier@example.org", "mode": "Cash", "home_amount": 75}],
		)

	def test_opening_float_attribution(self):
		from kamra.audit_pack_details import cashier_breakdown

		self.answers["hospitality_kamra.outlet_cashier_sessions"] = {
			"sessions": [
				dict(
					session="SHIFT",
					outlet="O",
					user="cashier",
					user_name="Cashier",
					business_date=TODAY,
					status="Closed",
					source="POS",
					opened_at=TODAY,
					closed_at=TODAY,
					terminal=None,
					cashier_id="C17",
					opening_float=20,
					cash=50,
					card=10,
					upi=0,
					other=0,
					room_charge=0,
					paid_outs=0,
					drops=0,
					petty_cash=0,
					expected_cash=70,
					counted_cash=70,
					variance=0,
					payment_modes=[
						dict(mode="Cash", expected=70, opening_amount=20, counted=70, difference=0),
						dict(mode="Card", expected=13, opening_amount=3, counted=13, difference=0),
					],
				)
			]
		}
		(shift,) = night_audit._cashier_sessions(PROP_A, TODAY)
		collections = {
			"modes": [{"mode": "Cash", "total": 50}, {"mode": "Card", "total": 10}],
			"transfers": [],
		}
		result = cashier_breakdown(PROP_A, TODAY, [shift], collections)
		self.assertEqual(result["cashier_collections_by_user"], [{"user": "cashier", "amount": 60}])
		self.assertEqual([r["difference"] for r in result["cashier_collections_by_mode"]], [0, 0])
		self.assertEqual(shift["cashier_id"], "C17")

	def test_revpar_supply(self):
		rt = make_room_type(PROP_A, "STD")
		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		frappe.db.set_value("Room", make_room(PROP_A, rt, "102"), "housekeeping_status", "Out of Order")
		api.add_folio_charge(guest_folio(stay.name), "Room", "Night", 100, gst_rate=0)
		day = audit_report._period(PROP_A, "Day", TODAY, TODAY, 2)
		flash = reports.manager_flash(PROP_A, TODAY)
		for row in (day, flash["today"]):
			self.assertEqual((row["revpar"], row["trevpar"]), (100, 100))
		self.assertEqual(flash["mtd"]["revpar"], round(flash["mtd"]["trevpar"]))

	def test_posting_outlet_label(self):
		self.answers["hospitality_kamra.outlet_room_postings"] = {
			"postings": [
				dict(
					name="B",
					outlet="ID-1",
					outlet_name="Lobby Grill",
					room="101",
					reservation="R",
					folio="F",
					table_no=None,
					amount=40,
					posted_at=TODAY,
					mismatch=False,
				)
			]
		}
		(row,) = night_audit.check_pos_room_postings(PROP_A, TODAY)["items"]
		self.assertEqual((row["outlet"], row["outlet_id"]), ("Lobby Grill", "ID-1"))

	def test_range_call_budget(self):
		calls = []

		def provider(method, **form):
			if method.endswith("outlet_revenue_summary"):
				calls.append((form["from_date"], form["to_date"], form.get("by_date")))
				net = 150 if form["from_date"] == TODAY else 200
				return {"outlets": [dict(OUTLET, food=net, beverage=0, total=net)]}
			return None

		with patch("kamra.erp_bridge.bridge_call", side_effect=provider):
			flash = reports.manager_flash(PROP_A, TODAY)
		# K-G1 requests one trailing split. Legacy providers get at most one fallback per day.
		self.assertEqual([pair[:2] for pair in calls if pair[2]], [(d(-13), TODAY)])
		self.assertLessEqual(len(calls), 17)
		self.assertEqual([r["date"] for r in flash["trend"]], [d(i) for i in range(-13, 1)])
		self.assertEqual((flash["today"]["total_revenue"], flash["mtd"]["total_revenue"]), (150, 200))
		self.assertEqual(flash["trend"][-1]["total_revenue"], 150)
		self.assertEqual(flash["trend"][-2]["total_revenue"], 200)

	def test_postings_call_budget(self):
		start = TODAY[:8] + "01"
		calls = []

		def provider(method, **form):
			calls.append(form)
			row = dict(
				name="D",
				outlet="O",
				room=None,
				reservation=None,
				folio="F",
				table_no=None,
				amount=10,
				posted_at=TODAY,
				mismatch=False,
			)
			if form.get("from_date") == start:
				return {
					"from_date": start,
					"to_date": TODAY,
					"postings": [row, dict(row, name="M", posted_at=start)],
				}
			return {"postings": [row]}

		periods = [
			dict(outlets=[], payments_by_mode=[], taxes_by_account=[], direct_postings=[], from_date=s)
			for s in (TODAY, start)
		]
		with patch("kamra.erp_bridge.bridge_call", side_effect=provider):
			sheet = night_audit._revenue_centres(PROP_A, TODAY, periods)
		self.assertEqual(len(calls), 2)
		self.assertEqual([r["bill_no"] for r in sheet["day"]["room_postings"]], ["D"])
		self.assertCountEqual([r["bill_no"] for r in sheet["mtd"]["room_postings"]], ["D", "M"])

	def test_package_ledger_movement(self):
		from kamra.ledger import write_ledger_entry

		rt = make_room_type(PROP_A, "STD")
		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		write_ledger_entry(property=PROP_A, folio=guest_folio(stay.name), ledger="Package", credit=35)
		row = {r["ledger"]: r for r in audit_report._balances(PROP_A, TODAY)}["Package"]
		self.assertEqual((row["brought_forward"], row["credit"], row["carried_forward"]), (0, 35, -35))

	def test_balancing_equation(self):
		# The city receipt and closed-invoice credit note reduce AR. Neither
		# appears as a payment or allowance on today's guest folios.
		acc = frappe.get_doc(
			{"doctype": "City Ledger Account", "property": PROP_A, "company": "UT Co"}
		).insert(ignore_permissions=True, ignore_links=True)
		for kind, amount in (("Payment", 10), ("Credit Note", 5)):
			frappe.get_doc(
				{
					"doctype": "City Ledger Entry",
					"account": acc.name,
					"property": PROP_A,
					"posting_date": TODAY,
					"kind": kind,
					"credit": amount,
					"invoice_number": "CN-1",
				}
			).insert(ignore_permissions=True)

		def balance(name, debit, credit):
			return {
				"ledger": name,
				"debit": debit,
				"credit": credit,
				"brought_forward": 0,
				"carried_forward": debit - credit,
			}

		day = {
			"total_revenue": 100,
			"tax": 10,
			"gross_revenue": 110,
			"pass_through": 5,
			"usali_departments": [],
		}
		balances = [
			balance("Guest", 80, 10),
			balance("AR", 30, 15),
			balance("Deposit", 0, 10),
			balance("Package", 0, 5),
		]
		ar = next(row for row in audit_report._balances(PROP_A, TODAY) if row["ledger"] == "AR")
		self.assertEqual((ar["city_receipts"], ar["write_offs"]), (10, 5))
		balances[1].update(city_receipts=ar["city_receipts"], write_offs=ar["write_offs"])
		# A later receipt must not change an equation using the frozen balances.
		frappe.get_doc(
			{
				"doctype": "City Ledger Entry",
				"account": acc.name,
				"property": PROP_A,
				"posting_date": TODAY,
				"kind": "Payment",
				"credit": 9,
			}
		).insert(ignore_permissions=True)
		pack = {
			"property": PROP_A,
			"business_date": TODAY,
			"audit_report": {"periods": [day], "balances": balances},
			"manager_flash": {
				"collections": {
					"grand_total": 21,
					"transfers": [
						{"outlet": "O", "is_direct_bill": True, "amount": 4},
						{"is_direct_bill": True, "amount": 30},
					],
				}
			},
		}

		def reconcile():
			return night_audit._departmental_reconciliation(pack)

		row = reconcile()
		self.assertEqual((row["lhs"], row["rhs"], row["variance"], row["status"]), (115, 115, 0, "Balanced"))
		self.assertEqual(
			(row["city_receipts"], row["write_offs"], row["delta_x"], row["city_transfers"]), (10, 5, 4, 30)
		)
		day["total_revenue"] += 1
		self.assertEqual((reconcile()["variance"], reconcile()["status"]), (1, "Out of Balance"))
		balances[1].update(kept_in_erp=True, debit=None, credit=None)
		row = reconcile()
		self.assertEqual((row["rhs"], row["variance"], row["status"]), (None, None, "Unverified"))

	def test_absent_folio_key(self):
		self.answers["hospitality_kamra.outlet_room_postings"] = {
			"postings": [
				dict(
					name="B",
					outlet="O",
					room=None,
					reservation=None,
					table_no=None,
					amount=5,
					posted_at=TODAY,
					mismatch=False,
				)
			]
		}
		result = night_audit.check_pos_room_postings(PROP_A, TODAY)
		self.assertEqual(result["mismatches"], 1)
		self.assertIsNone(result["items"][0]["folio"])

	def test_noncash_opening_before_cash(self):
		from kamra.audit_pack_details import cashier_breakdown

		shift = {
			"source": "POS",
			"user": "cashier",
			"outlet": "O",
			"opening_float": 20,
			"payment_modes": [
				{"mode": "Card", "expected": 13, "opening_amount": 3},
				{"mode": "Cash", "expected": 70},
			],
		}
		collections = {
			"modes": [{"mode": "Card", "total": 10}, {"mode": "Cash", "total": 50}],
			"transfers": [],
		}
		result = cashier_breakdown(PROP_A, TODAY, [shift], collections)
		self.assertEqual([r["difference"] for r in result["cashier_collections_by_mode"]], [0, 0])

	def test_range_without_echo(self):
		start = TODAY[:8] + "01"
		row = dict(
			name="D",
			outlet="O",
			room=None,
			reservation=None,
			folio="F",
			table_no=None,
			amount=10,
			posted_at=TODAY,
			mismatch=False,
		)
		self.answers["hospitality_kamra.outlet_room_postings"] = {"postings": [row]}
		periods = [
			dict(outlets=[], payments_by_mode=[], taxes_by_account=[], direct_postings=[], from_date=s)
			for s in (TODAY, start)
		]
		month = night_audit._revenue_centres(PROP_A, TODAY, periods)["mtd"]
		self.assertEqual([r["bill_no"] for r in month["room_postings"]], ["D"])
		self.assertTrue(month["room_postings_unverified"])

	def test_equal_receipts(self):
		from kamra.audit_pack_details import cashier_breakdown

		rt = make_room_type(PROP_A, "STD")
		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		folio = guest_folio(stay.name)
		cashier.open_session(PROP_A)
		for user in ("first", "second"):
			api.add_folio_payment(folio, "Cash", 75, reference=user)
			frappe.db.set_value("Cashier Transaction", {"folio": folio, "reference": user}, "posted_by", user)
		result = cashier_breakdown(PROP_A, TODAY, [], reports._collection_summary(PROP_A, TODAY, TODAY))
		self.assertCountEqual(
			result["cashier_collections_by_user"],
			[{"user": "first", "amount": 75}, {"user": "second", "amount": 75}],
		)

	def test_range_stats_supplied_inventory(self):
		rt = make_room_type(PROP_A, "STD")
		stay = make_reservation(
			PROP_A, rt, TODAY, d(2), room=make_room(PROP_A, rt, "101"), status="Checked In"
		)
		frappe.db.set_value("Room", make_room(PROP_A, rt, "102"), "housekeeping_status", "Out of Order")
		api.add_folio_charge(guest_folio(stay.name), "Room", "Night", 100, gst_rate=0)
		# K-G1 makes the property-night supply authoritative for all callers.
		from kamra.room_supply import supply

		self.assertEqual(supply(PROP_A, TODAY, TODAY)["sellable"], 1)
		for supplied in (1, 2):
			self.assertEqual(reports.range_stats(PROP_A, TODAY, TODAY, supplied)["revpar"], 100)

	def test_eod_outlet_permission(self):
		from kamra.outlet_checks import OUTLET_CASHIER_SESSIONS, OUTLET_REVENUE, OUTLET_ROOM_POSTINGS

		desk = cashier.open_session(PROP_A, opening_float=20)["name"]

		def denied(method, **kwargs):
			if method in {OUTLET_REVENUE, OUTLET_CASHIER_SESSIONS, OUTLET_ROOM_POSTINGS}:
				raise frappe.PermissionError("Denied outlet audit data")
			return None

		with patch("kamra.erp_bridge.bridge_call", side_effect=denied):
			checks = night_audit.run_checks(PROP_A, TODAY)
			pack = night_audit.build_pack(
				PROP_A, TODAY, checks=checks, acknowledgements=[], summary={}, no_shows=[], held_late=[]
			)
			state = night_audit._eod_state(PROP_A)
		posting = next(row for row in checks if row["key"] == "pos_room_postings")
		self.assertTrue(posting["unverified"])
		self.assertIsNone(posting["amount"])
		self.assertEqual(posting["severity"], "warn")
		self.assertEqual(pack["departmental_reconciliation"]["status"], "Unverified")
		self.assertEqual([r["session"] for r in pack["cashier_sessions"]], [desk])
		self.assertEqual([r["session"] for r in state["sessions"]], [desk])
		for warning in (
			posting["outlet_warning"],
			pack["cashier_warning"],
			state["cashier_warning"],
			*(p["outlet_warning"] for p in pack["audit_report"]["periods"]),
			*(s["postings_warning"] for s in pack["revenue_centres"].values()),
		):
			self.assertEqual(warning["status"], "Unverified")
			self.assertTrue(warning["message"])

	def test_two_night_entitlement(self):
		from kamra import folio, packages
		from kamra.ledger import ensure_default_transaction_codes
		from kamra.outlet_checks import OUTLET_REVENUE

		make_property(PROP_A, business_date=TODAY, gst_rate_low=0, gst_rate_high=0)
		ensure_default_transaction_codes()
		rt = make_room_type(PROP_A, base_price=200)
		plan = frappe.get_doc(
			{
				"doctype": "Meal Plan",
				"property": PROP_A,
				"code": "CP",
				"label": "Breakfast",
				"package_elements": [
					{
						"element_name": "Breakfast",
						"element_type": "Meal",
						"transaction_code": "1400",
						"allowance_basis": "Per Room Night",
						"unit_allowance": 60,
						"included_in_rate": 1,
						"consumption_day": "Next Day",
					}
				],
			}
		).insert()
		stay = make_reservation(
			PROP_A,
			rt,
			TODAY,
			d(2),
			status="Checked In",
			meal_plan=plan.name,
			room=make_room(PROP_A, rt, "101"),
		)
		with patch(
			"kamra.packages.post_package_night_split", wraps=packages.post_package_night_split
		) as split:
			folio.post_room_night(stay, TODAY)
			split.assert_called_once()

		def close(day):
			return night_audit._departmental_reconciliation(
				{
					"property": PROP_A,
					"business_date": day,
					"audit_report": {
						"periods": [audit_report._period(PROP_A, "Day", day, day, 1)],
						"balances": audit_report._balances(PROP_A, day),
					},
					"manager_flash": {"collections": reports._collection_summary(PROP_A, day, day)},
				}
			)

		# A confirmed zero-sales response is required for a balanced close.
		self.answers[OUTLET_REVENUE] = {"outlets": []}
		posting = close(TODAY)
		tomorrow = d(1)
		self.at(tomorrow, "kamra.folio", "kamra.business_date", "kamra.ledger")
		frappe.db.set_value("Property", PROP_A, "business_date", tomorrow)
		check = "BREAKFAST-1"
		used = packages.consume_package_allowance(
			stay.name, transaction_code="1400", amount=100, business_date=tomorrow, source_ref=check
		)
		self.assertEqual((used["absorbed"], used["guest_overage"]), (60, 40))
		# The external provider stamps the folio overage and reports that same source reference.
		frappe.db.set_value(
			"Folio Charge",
			{"parent": used["overage_folio"], "idempotency_key": f"pkgover:{stay.name}:{check}"},
			"source_ref",
			check,
		)

		def breakfast(method, **form):
			if method == OUTLET_REVENUE:
				self.assertEqual(
					(form["property"], form["from_date"], form["to_date"]), (PROP_A, tomorrow, tomorrow)
				)
				return {
					"outlets": [
						dict(
							OUTLET,
							bills=1,
							food=40,
							beverage=0,
							total=40,
							to_rooms=40,
							package_allowance_applied=60,
						)
					],
					"folio_source_refs": [check],
				}

		with patch("kamra.erp_bridge.bridge_call", side_effect=breakfast):
			consumption = close(tomorrow)

			summary = audit_report._outlet_data(PROP_A, tomorrow, tomorrow)
			posting_row = dict(
				name=check, outlet="GRILL", folio=used["overage_folio"], amount=40, mismatch=False
			)
			self.assertEqual(
				detail._room_posting_mismatches(PROP_A, tomorrow, summary, [posting_row], True, 2), []
			)
			self.assertTrue(posting_row["folio_charge"])

		entries = frappe.get_all(
			"Folio Ledger Entry",
			filters={"property": PROP_A, "ledger": "Package", "business_date": tomorrow},
			fields=["source_name", "debit", "credit"],
		)
		allowances = dict(
			frappe.get_all(
				"Reservation Package Allowance",
				filters={"reservation": stay.name},
				fields=["name", "business_date"],
				as_list=True,
			)
		)
		self.assertCountEqual(
			[(str(allowances[e.source_name]), e.debit, e.credit) for e in entries],
			[(TODAY, 60, 0), (tomorrow, 0, 60)],
		)
		for result, revenue, entitlement in ((posting, 200, (0, 60, 60)), (consumption, 40, (60, 0, 60))):
			with self.subTest(revenue=revenue):
				self.assertEqual((result["status"], result["variance"]), ("Balanced", 0))
				self.assertEqual((result["net"], result["delta_g"]), (revenue, revenue))
				memo = result["package_entitlement"]
				self.assertEqual((memo["opening"], memo["movement"], memo["closing"]), entitlement)

	def test_exact_native_order_reference(self):
		from kamra import pos
		from kamra.tests.test_folio_leaks import FolioLeaksTestCase

		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "101")
		stay = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In", room=room)
		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			outlet, item, _ = FolioLeaksTestCase.outlet(self)
			# Menu labels are free text. Only the marker appended by the POS identifies this sale.
			frappe.db.set_value("Menu Item", item, "item_name", "Breakfast (ORD-00005) - special")
			order = pos.create_order(
				outlet, [{"menu_item": item, "qty": 1}], room=room, order_type="Room Service"
			)["order"]
			pos.deliver_order(order)
			folio = guest_folio(stay.name)
			for ref in (order[:-1], order + "-missing"):
				api.add_folio_charge(folio, "Food & Beverage", f"Desk charge ({ref})", 7, gst_rate=0)
			with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
				period = audit_report._period(PROP_A, "Year to date", TODAY[:4] + "-01-01", TODAY, 1)
		self.assertEqual(period["outlets"][0]["to_rooms"], 200)
		(tax_query,) = [
			call for call in queries.call_args_list if "AS bill, SUM(fc.gst_amount)" in str(call.args[0])
		]
		self.assertIn("fc.posting_date >= %(start)s", tax_query.args[0])
		self.assertEqual((period["food"], period["total_revenue"]), (214, 214))
		for call in queries.call_args_list:
			query = str(call.args[0]).lower()
			if "tabpos order" in query and "tabfolio charge" in query:
				self.assertNotRegex(query, r"like\s+concat\(", "wildcard order join in period aggregation")

	def test_truncated_native_void(self):
		from kamra import pos
		from kamra.tests.test_folio_leaks import FolioLeaksTestCase

		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "101")
		stay = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In", room=room)
		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			outlet, item, _ = FolioLeaksTestCase.outlet(self)
			frappe.db.set_value("Menu Item", item, "item_name", "Breakfast " + "x" * 125)
			order = pos.create_order(
				outlet, [{"menu_item": item, "qty": 1}], room=room, order_type="Room Service"
			)["order"]
			pos.deliver_order(order)
			folio = guest_folio(stay.name)
			(charge,) = frappe.get_doc("Folio", folio).charges
			self.assertEqual(len(charge.description), 140)
			self.assertTrue(charge.description.endswith(f"({order})"))
			api.void_folio_charge(folio, charge.name, reason="Wrong guest")
			void = frappe.db.get_value("Folio Charge", {"reversal_of": charge.name}, "description")
			self.assertNotIn(f"({order})", void)
			period = audit_report._period(PROP_A, "Day", TODAY, TODAY, 1)
			self.assertEqual((period["food"], period["total_revenue"], period["tax"]), (0, 0, 0))

	def test_provider_message_log(self):
		from kamra.outlet_checks import read_outlet_report

		for provider_logs_error in (False, True):
			with (
				self.subTest(provider_logs_error=provider_logs_error),
				patch.object(frappe.local, "message_log", []),
			):
				frappe.msgprint("Existing audit notice")
				existing = list(frappe.local.message_log)

				def denied():
					if provider_logs_error:
						frappe.throw("Verification refused", frappe.PermissionError)
					raise frappe.PermissionError("Verification refused")

				result, warning = read_outlet_report(denied)
				self.assertIsNone(result)
				self.assertEqual(warning["status"], "Unverified")
				self.assertEqual(frappe.local.message_log, existing)

	def test_verification_warning_copy(self):
		from kamra.outlet_checks import read_outlet_report

		def refused():
			raise frappe.PermissionError("Property could not be verified")

		_, warning = read_outlet_report(refused)
		self.assertEqual(warning["status"], "Unverified")
		self.assertEqual(
			warning["message"], frappe._("Outlet verification unavailable. Figures shown are partial.")
		)

	def pack(self):
		return night_audit.build_pack(
			PROP_A, TODAY, checks=[], acknowledgements=[], summary={}, no_shows=[], held_late=[]
		)

	def test_absent_provider_is_unverified(self):
		pack = self.pack()
		for period in pack["audit_report"]["periods"]:
			self.assertEqual(period["outlet_warning"]["reason"], "outlet_provider_missing")
		self.assertEqual(pack["departmental_reconciliation"]["status"], "Unverified")
		self.assertEqual(pack["version"], 3)
		self.assertEqual(pack["pos_audit"]["controls"]["reason"], "controls_provider_missing")

	def test_provider_failure_keeps_pms(self):
		rt = make_room_type(PROP_A)
		stay = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "1"))
		api.add_folio_charge(guest_folio(stay.name), "Room", "Night", 25, gst_rate=0)
		for error in (frappe.ValidationError, ValueError, frappe.PermissionError, PermissionError):
			with (
				self.subTest(error=error),
				patch.object(outlet_checks, "outlet_revenue_summary", side_effect=error),
			):
				for period in self.pack()["audit_report"]["periods"]:
					self.assertEqual(period["room_revenue"], 25)
					self.assertEqual(period["outlet_warning"]["reason"], "outlet_provider_failed")

	def test_outlet_reads_are_memoised(self):
		with patch.object(
			outlet_checks, "outlet_revenue_summary", wraps=outlet_checks.outlet_revenue_summary
		) as read:
			self.pack()
		self.assertEqual(read.call_count, 3)
		self.assertEqual(len({str(c.args[1]) for c in read.call_args_list}), 3)

	def test_room_posting_one_to_one(self):
		rt = make_room_type(PROP_A)
		stay = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "1"))
		folio = guest_folio(stay.name)
		for ref, amount in (("MATCH", 20), ("SHORT", 9)):
			api.add_folio_charge(folio, "Food & Beverage", ref, amount, gst_rate=0)
			frappe.db.set_value("Folio Charge", {"parent": folio, "description": ref}, "source_ref", ref)
		self.answers[outlet_checks.OUTLET_REVENUE] = {
			"outlets": [dict(OUTLET, to_rooms=41, package_allowance_applied=5)],
			"folio_source_refs": ["MATCH", "SHORT"],
		}
		self.answers[outlet_checks.OUTLET_ROOM_POSTINGS] = {
			"postings": [
				dict(
					name=ref,
					outlet="GRILL",
					folio=folio,
					table_no=None,
					amount=amount,
					posted_at=TODAY,
					mismatch=False,
				)
				for ref, amount in (("MATCH", 21), ("SHORT", 10), ("MISSING", 10))
			]
		}
		result = self.pack()["pos_audit"]
		self.assertCountEqual([row["reference"] for row in result["mismatches"]], ["SHORT", "MISSING"])

	def test_till_reconciliation(self):
		self.answers[outlet_checks.OUTLET_REVENUE] = {
			"outlets": [OUTLET],
			"payments_by_mode": [
				dict(
					outlet="GRILL",
					outlet_name="Grill",
					mode="Cash",
					amount=15,
					txns=1,
					is_room_charge=False,
					is_direct_bill=False,
				)
			],
		}
		shift = dict(
			outlet="GRILL",
			status="Open",
			source="POS",
			user="erp",
			opening_float=0,
			payment_modes=[dict(mode="Cash", expected=10)],
		)
		closed = dict(shift, status="Closed", opened_at=TODAY, payment_modes=[dict(mode="Cash", expected=2)])
		with patch.object(
			outlet_checks, "outlet_cashier_sessions", return_value=[dict(shift, opened_at=TODAY), closed]
		):
			result = self.pack()["pos_audit"]
		self.assertEqual(result["status"], "Provisional")
		self.assertEqual(result["till_variance"][0]["difference"], 3)

	def test_outlet_only_period_records_base_currency_collections(self):
		self.answers[outlet_checks.OUTLET_REVENUE] = {
			"outlets": [OUTLET],
			"payments_by_mode": [
				dict(
					outlet="GRILL",
					outlet_name="Grill",
					mode="Card",
					amount=77,
					txns=1,
					is_room_charge=False,
					is_direct_bill=False,
				)
			],
		}
		pack = self.pack()
		for period in pack["audit_report"]["periods"]:
			rows = period["collections"]["by_tender_currency"]
			self.assertIn(
				("Card", pack["currency"], 77), [(r["mode"], r["currency"], r["home_amount"]) for r in rows]
			)

	def test_closed_till_shortage_and_unverified_card_in_saved_pos_summary(self):
		row = dict(outlet="GRILL", mode="Card", difference=0, mode_breakdown_unverified=True)
		pack = {"cashier_sessions": [dict(session="Till 1", status="Closed", variance=-7)]}
		with patch.object(detail, "_till_reconciliation", return_value=[row]):
			result = detail.pos_audit(PROP_A, TODAY, pack)
		self.assertEqual(result["status"], "Out of Balance")
		self.assertIs(result["integrated"], True)

	def test_closed_card_count_in_discrepancy_summary(self):
		mode = dict(mode="Card", expected=100, counted=93, difference=0)
		session = dict(session="B", status="Closed", expected_cash=10, counted_cash=10, payment_modes=[mode])
		row = dict(mode="Card", expected=100, direct_tenders=100, difference=0)
		with patch.object(detail, "_till_reconciliation", return_value=[row]):
			result = detail.pos_audit(PROP_A, TODAY, {"cashier_sessions": [session]})
		self.assertEqual(result["status"], "Out of Balance")
		self.assertIn(dict(mode, session="B", difference=-7), result["till_variance"])

	def test_open_lounge_does_not_mask_closed_grill_variance(self):
		sessions = [
			dict(session="A", outlet="GRILL", status="Closed"),
			dict(session="B", outlet="LOUNGE", status="Open"),
		]
		row = dict(outlet="GRILL", mode="Card", direct_tenders=100, expected=93, difference=7)
		with patch.object(detail, "_till_reconciliation", return_value=[row]):
			result = detail.pos_audit(PROP_A, TODAY, {"cashier_sessions": sessions})
		self.assertEqual(result["status"], "Out of Balance")
		self.assertEqual(result["till_variance"], [row])

	def test_open_front_desk_does_not_mask_closed_grill_variance(self):
		sessions = [
			dict(session="A", outlet="GRILL", status="Closed"),
			dict(session="B", outlet=None, status="Open"),
		]
		row = dict(outlet="GRILL", mode="Card", direct_tenders=100, expected=93, difference=7)
		with patch.object(detail, "_till_reconciliation", return_value=[row]):
			result = detail.pos_audit(PROP_A, TODAY, {"cashier_sessions": sessions})
		self.assertEqual(result["status"], "Out of Balance")
		self.assertEqual(result["till_variance"], [row])

	def test_uncounted_drawer_with_confirmed_tender_difference(self):
		session = dict(session="A", status="Closed", foreign_drawers=[dict(currency="EUR", expected_fx=20)])
		row = dict(session="B", mode="Card", difference=-7)
		with patch.object(detail, "_till_reconciliation", return_value=[row]):
			result = detail.pos_audit(PROP_A, TODAY, {"cashier_sessions": [session]})
		self.assertEqual(result["status"], "Out of Balance")
		self.assertEqual(result["uncounted_foreign_drawers"], [dict(session="A", currency="EUR")])

	def test_uncounted_foreign_drawer(self):
		session = dict(
			session="Till A",
			outlet="GRILL",
			status="Closed",
			expected_cash=100,
			counted_cash=100,
			variance=0,
			foreign_drawers=[dict(currency="EUR", expected_fx=100, counted_fx=None, variance_fx=None)],
		)
		pack = {"cashier_sessions": [session], "revenue_centres": {"day": {"room_postings": []}}}
		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			result = detail.pos_audit(PROP_A, TODAY, pack)
		self.assertEqual(result["status"], "Unverified")

	def test_physical_shortage_with_zero_saved_variance(self):
		session = dict(session="Till 1", status="Closed", expected_cash=100, counted_cash=93, variance=0)
		with patch.object(detail, "_till_reconciliation", return_value=[]):
			result = detail.pos_audit(PROP_A, TODAY, {"cashier_sessions": [session]})
		self.assertEqual(result["status"], "Out of Balance")

	def test_cache_rechecks_provider_after_user_switch(self):
		def read(*args):
			if frappe.session.user == "Guest":
				raise frappe.PermissionError
			return {"outlets": [OUTLET], "folio_source_refs": []}

		original_user = frappe.session.user
		with (
			outlet_checks.pack_outlet_cache(),
			patch.object(outlet_checks, "outlet_revenue_summary", side_effect=read) as provider,
		):
			self.assertEqual(audit_report._outlets(PROP_A, TODAY, TODAY), [OUTLET])
			try:
				frappe.set_user("Guest")  # nosemgrep: frappe-setuser -- exercise request cache isolation
				result = audit_report._outlet_data(PROP_A, TODAY, TODAY)
				self.assertEqual(result["outlets"], [])
				self.assertEqual(result["outlet_warning"]["reason"], "outlet_provider_failed")
				self.assertEqual(provider.call_count, 2)
			finally:
				frappe.set_user(original_user)  # nosemgrep: frappe-setuser -- restore the test session

	def test_voided_charge_does_not_match_room_transfer(self):
		rt = make_room_type(PROP_A)
		stay = make_reservation(PROP_A, rt, TODAY, d(2), status="Checked In", room=make_room(PROP_A, rt, "1"))
		folio = guest_folio(stay.name)
		api.add_folio_charge(folio, "Misc", "Room transfer", 40, gst_rate=0)
		charge = frappe.db.get_value("Folio Charge", {"parent": folio, "description": "Room transfer"})
		api.void_folio_charge(folio, charge, reason="Cancelled")
		# Outlet charges can no longer be voided on the hotel folio, but folios
		# still hold voids made while they could.
		frappe.db.set_value("Folio Charge", charge, "source_ref", "VOIDED")
		summary = dict(outlets=[OUTLET], folio_source_refs=["VOIDED"])
		row = dict(name="VOIDED", outlet="GRILL", folio=folio, amount=40, mismatch=False)
		(mismatch,) = detail._room_posting_mismatches(PROP_A, TODAY, summary, [row], True, 2)
		self.assertEqual(
			(mismatch["reference"], mismatch["difference"], mismatch["folio_charges"]), ("VOIDED", 40, [])
		)

	def _native_cash_sale(self):
		from kamra import pos
		from kamra.tests.test_folio_leaks import FolioLeaksTestCase

		outlet, item, _ = FolioLeaksTestCase.outlet(self)
		session = cashier.open_session(PROP_A)["name"]
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")["order"]
		pos.pay_order(order, "Cash")
		frappe.db.set_value("Cashier Transaction", {"pos_order": order}, "amount", 15)
		frappe.db.set_value("Cashier Session", session, {"system_cash": 20, "status": "Closed"})
		return outlet, session, order

	def test_native_till_uses_session_expectation(self):
		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			outlet, _, _ = self._native_cash_sale()
			(row,) = self.pack()["pos_audit"]["till_reconciliation"]
		self.assertEqual(
			(row["outlet"], row["direct_tenders"], row["expected"], row["difference"]), (outlet, 15, 20, -5)
		)

	def test_legacy_transaction_outlet_resolution(self):
		with patch("kamra.erp_books.erp_pos_url", return_value=None):
			outlet, _, order = self._native_cash_sale()
			frappe.db.set_value("Cashier Transaction", {"pos_order": order}, "outlet", None)
			(row,) = self.pack()["pos_audit"]["till_reconciliation"]
			self.assertEqual((row["outlet"], row["expected"]), (outlet, 20))
			frappe.db.set_value("Cashier Transaction", {"pos_order": order}, "pos_order", "MISSING")
			rows = self.pack()["pos_audit"]["till_reconciliation"]
			self.assertIn(("Unassigned", 20), [(r["outlet"], r["expected"]) for r in rows])

	def test_aggregate_session_matches_named_tender(self):
		tenders = [dict(outlet="GRILL", mode="Notes", amount=10, is_room_charge=False, is_direct_bill=False)]
		shifts = [dict(outlet="GRILL", status="Closed", cash=10)]
		with patch("kamra.masters.payment_tender_type", return_value="Cash"):
			rows = detail._till_reconciliation(PROP_A, TODAY, tenders, shifts, True, 2)
		(row,) = rows
		self.assertEqual(
			(row["mode"], row["direct_tenders"], row["expected"], row["difference"]), ("Cash", 10, 10, 0)
		)
		self.assertTrue(row["mode_breakdown_unverified"])

	def _cash_menu(self, label, price):
		outlet = (
			frappe.get_doc(
				{
					"doctype": "POS Outlet",
					"property": PROP_A,
					"outlet_name": label,
					"outlet_type": "Restaurant",
					"gst_rate": 0,
				}
			)
			.insert()
			.name
		)
		item = (
			frappe.get_doc(
				{
					"doctype": "Menu Item",
					"property": PROP_A,
					"outlet": outlet,
					"item_name": label + " lunch",
					"category": "Food",
					"price": price,
					"available": 1,
					"prep_station": "Kitchen",
				}
			)
			.insert()
			.name
		)
		return outlet, item

	def _sell_lunch(self, menu, mode="Cash"):
		from kamra import pos

		outlet, item = menu
		order = pos.create_order(outlet, [{"menu_item": item, "qty": 1}], table_no="T1")["order"]
		pos.pay_order(order, mode)

	@patch("kamra.erp_books.erp_pos_url", new=lambda: None)
	def test_grill_till_serves_only_cafe(self):
		grill, _ = self._cash_menu("Grill", 15)
		cafe = self._cash_menu("Café", 20)
		terminal = cashier.save_terminal(PROP_A, "Grill till", outlet=grill)["name"]
		session = cashier.open_session(PROP_A, cashier_terminal=terminal)["name"]
		self._sell_lunch(cafe)
		cashier.close_session(session, counted_cash=20)

		audit = self.pack()["pos_audit"]
		self.assertEqual(audit["status"], "Unverified")
		(row,) = audit["till_reconciliation"]
		self.assertEqual(
			(row["outlet"], row["direct_tenders"], row["expected"], row["difference"]), (cafe[0], 20, 20, 0)
		)

	@patch("kamra.erp_books.erp_pos_url", new=lambda: None)
	def test_shared_till_compares_each_session_once(self):
		grill = self._cash_menu("Grill", 15)
		cafe = self._cash_menu("Café", 20)
		terminal = cashier.save_terminal(PROP_A, "Grill till", outlet=grill[0])["name"]

		def close_shift():
			session = cashier.open_session(PROP_A, cashier_terminal=terminal)["name"]
			self._sell_lunch(cafe)
			self._sell_lunch(grill)
			cashier.close_session(session, counted_cash=35)
			return session

		first = close_shift()
		audit = self.pack()["pos_audit"]
		self.assertEqual(audit["status"], "Unverified")
		(row,) = audit["till_reconciliation"]
		self.assertEqual(
			(row["session"], row["direct_tenders"], row["expected"], row["difference"]), (first, 35, 35, 0)
		)
		self.assertCountEqual(
			[(t["outlet"], t["amount"]) for t in audit["payments_by_mode"]], [(cafe[0], 20), (grill[0], 15)]
		)

		frappe.db.set_value("Cashier Session", first, "system_cash", 40)
		audit = self.pack()["pos_audit"]
		self.assertEqual(audit["status"], "Out of Balance")
		(row,) = audit["till_variance"]
		self.assertEqual((row["session"], row["difference"]), (first, -5))

		# Equal and opposite session discrepancies must both remain visible.
		second = close_shift()
		frappe.db.set_value("Cashier Session", second, "system_cash", 30)
		variances = self.pack()["pos_audit"]["till_variance"]
		self.assertCountEqual(
			[(r["session"], r["difference"]) for r in variances], [(first, -5), (second, 5)]
		)

	def _two_grill_shifts(self, shared):
		grill = self._cash_menu("Grill", 15)
		cafe = self._cash_menu("Café", 20)
		terminal = cashier.save_terminal(PROP_A, "Grill till", outlet=grill[0])["name"]
		sessions = []
		for expected_cash in (25, 15):
			session = cashier.open_session(PROP_A, cashier_terminal=terminal)["name"]
			self._sell_lunch(cafe)
			if shared:
				self._sell_lunch(grill, "Card")
			cashier.close_session(session, counted_cash=20)
			frappe.db.set_value("Cashier Session", session, "system_cash", expected_cash)
			sessions.append(session)
		return sessions

	@patch("kamra.erp_books.erp_pos_url", new=lambda: None)
	def test_shared_till_mixed_tenders_keep_each_session_variance(self):
		first, second = self._two_grill_shifts(shared=True)
		audit = self.pack()["pos_audit"]
		self.assertEqual(audit["status"], "Out of Balance")
		self.assertCountEqual(
			[(r["session"], r["mode"], r["difference"]) for r in audit["till_variance"]],
			[(first, "Cash", -5), (second, "Cash", 5)],
		)
		self.assertCountEqual(
			[
				(r["session"], r["mode"], r["direct_tenders"], r["expected"])
				for r in audit["till_reconciliation"]
			],
			[
				(first, "Cash", 20, 25),
				(second, "Cash", 20, 15),
				(first, "Card", 15, 15),
				(second, "Card", 15, 15),
			],
		)

	@patch("kamra.erp_books.erp_pos_url", new=lambda: None)
	def test_single_outlet_till_keeps_each_session_variance(self):
		first, second = self._two_grill_shifts(shared=False)
		audit = self.pack()["pos_audit"]
		self.assertEqual(audit["status"], "Out of Balance")
		self.assertCountEqual(
			[(r["session"], r["difference"]) for r in audit["till_variance"]],
			[(first, -5), (second, 5)],
		)

	@patch("kamra.erp_books.erp_pos_url", new=lambda: None)
	def test_cash_sale_without_tills(self):
		from kamra import settings
		from kamra.tests.test_billing_approvals_split import set_setting

		self.addCleanup(settings.clear_cache, PROP_A)
		set_setting(PROP_A, "use_cashier_tills", 0)
		cafe = self._cash_menu("Café", 20)
		self._sell_lunch(cafe)
		audit = self.pack()["pos_audit"]
		self.assertEqual(audit["status"], "Balanced")
		self.assertFalse(audit["till_reconciliation_applicable"])
		self.assertEqual(audit["till_variance"], [])
		(row,) = audit["till_reconciliation"]
		self.assertEqual(
			(row["outlet"], row["direct_tenders"], row["expected"], row["difference"]),
			(cafe[0], 20, None, None),
		)

		set_setting(PROP_A, "use_cashier_tills", 1)
		audit = self.pack()["pos_audit"]
		self.assertTrue(audit["till_reconciliation_applicable"])
		self.assertEqual(audit["status"], "Out of Balance")
		self.assertEqual([r["difference"] for r in audit["till_variance"]], [20])
