"""Siteless RED->GREEN contract tests for K-G2 (dashboards & portfolio canonical alignment)."""

from __future__ import annotations

import datetime
from decimal import ROUND_HALF_UP, Decimal
from types import ModuleType, SimpleNamespace

from kamra.tests.rate_matrix_harness import RateMatrixHarness, getdate


def _stub(name: str, **attrs) -> ModuleType:
	mod = ModuleType(name)
	for key, val in attrs.items():
		setattr(mod, key, val)
	return mod


def _minor_unit(currency: str | None) -> int:
	return {"UGX": 0, "JPY": 0, "KWD": 3}.get(currency or "", 2)


def _round_currency(amount, places: int) -> float:
	q = Decimal(1).scaleb(-places)
	val = float(Decimal(str(amount or 0)).quantize(q, rounding=ROUND_HALF_UP))
	return 0.0 if val == 0 else val


def _occupancy_pct(occupied: int, sellable: int) -> float:
	return round(100 * occupied / sellable, 1) if sellable else 0.0


def _make_period(
	prop: str,
	start: str,
	end: str,
	*,
	id: str,
	currency: str,
	open_day: str,
	physical: int,
	ooo: int,
	oos: int,
	sold: int,
	occupied: int,
	earned: float,
	billed: float,
	fnb: float = 0.0,
	allowances: dict | None = None,
	front_desk_col: float = 0.0,
	outlet_col: float = 0.0,
	opening_receipts: float = 0.0,
	paid_rooms: int | None = None,
	adr_revenue: float | None = None,
	revpar_revenue: float | None = None,
	outlet_warning: dict | None = None,
) -> tuple[dict, dict]:
	sellable = max(0, physical - ooo)
	places = _minor_unit(currency)
	paid = sold if paid_rooms is None else paid_rooms
	adr_rev = earned if adr_revenue is None else adr_revenue
	revpar_rev = earned if revpar_revenue is None else revpar_revenue
	alw = allowances or {"rooms": 0, "fnb": 0, "other": 0, "unallocated": 0, "prior_day_corrections": 0}
	total_rev = _round_currency(earned + fnb + sum(alw.values()), places)
	adr = _round_currency(adr_rev / paid, places) if paid else 0.0
	revpar = _round_currency(revpar_rev / sellable, places) if sellable else 0.0
	trevpar = _round_currency(total_rev / sellable, places) if sellable else 0.0
	col_total = _round_currency(front_desk_col + outlet_col, places)
	payload = {
		"id": id,
		"from_date": str(start),
		"to_date": str(end),
		"status": "closed" if str(end) < str(open_day) else "open",
		"currency": currency,
		"supply": {
			"physical": physical,
			"ooo": ooo,
			"oos": oos,
			"sellable": sellable,
			"usali": physical,
			"history_complete": True,
		},
		"rooms": {
			"sold": sold,
			"occupied": occupied,
			"earned": earned,
			"billed": billed,
			"deferral": {
				"opening": 0.0,
				"billed_ahead": max(0.0, billed - earned),
				"released": max(0.0, earned - billed),
				"closing": billed - earned,
			},
			"occupancy_pct": _occupancy_pct(occupied, sellable),
			"adr": adr,
			"revpar": revpar,
		},
		"departments": [
			{"key": "rooms", "name": "Rooms", "net": earned, "tax": 0.0, "gross": earned, "children": []},
			{"key": "fnb", "name": "Food & Beverage", "net": fnb, "tax": 0.0, "gross": fnb, "children": []},
		],
		"outlets": [],
		"allowances": alw,
		"total_revenue": total_rev,
		"trevpar": trevpar,
		"collections": {
			"front_desk": front_desk_col,
			"outlets": outlet_col,
			"total": col_total,
			"opening_receipts": opening_receipts,
			"transfers": [],
		},
		"projected": None,
		"warnings": [],
	}
	details = {
		"paid_rooms": paid,
		"adr_revenue": adr_rev,
		"revpar_revenue": revpar_rev,
		"outlet_warning": outlet_warning,
		"receipts": {
			"front_desk": front_desk_col,
			"outlets": outlet_col,
			"total": col_total,
			"opening_receipts": opening_receipts,
			"modes": (
				[
					{
						"mode": "Cash",
						"class": "cash",
						"front_desk": front_desk_col,
						"outlets": outlet_col,
						"txns": 2,
						"total": col_total,
					}
				]
				if col_total
				else []
			),
			"transfers": [],
			"warnings": [],
		},
	}
	return payload, details


def _stats_from_period(p: dict, details: dict) -> dict:
	r = p["rooms"]
	return {
		"date": p["to_date"],
		"rooms_sold": r["sold"],
		"rooms_occupied": r["occupied"],
		"available_rooms": p["supply"]["sellable"],
		"occupancy_basis": "in_house" if p["status"] == "open" else "posted",
		"pax": r["occupied"],
		"revpax": p["total_revenue"],
		"room_revenue": r["earned"],
		"fnb_revenue": p["departments"][1]["net"],
		"other_revenue": 0.0,
		"allowances": sum(p["allowances"].values()),
		"total_revenue": p["total_revenue"],
		"trevpar": p["trevpar"],
		"outlet_warning": details.get("outlet_warning"),
		"rooms_by_category": {},
		"occupancy_pct": r["occupancy_pct"],
		"adr": r["adr"],
		"revpar": r["revpar"],
	}


class TestKG2DashboardsSiteless(RateMatrixHarness):
	modules = ("kamra.dashboards",)

	def extra_modules(self):
		self.period_table: dict[tuple[str, str, str], tuple[dict, dict]] = {}
		self.supply_table: dict[tuple[str, str, str], dict] = {}
		self.collection_table: dict[tuple[str, str, str], dict] = {}
		self.my_props: list[dict] = []
		self.open_balances: dict[str, tuple[float, int]] = {}
		self.deposit_balances: dict[str, float] = {}
		self.count_room_calls: list[dict] = []
		self.cash_summary_called = False
		self.fy_month_day: dict[str, tuple[int, int]] = {}

		def fake_period(prop, start, end, *, id="day", outlet_data=None, details=None):
			key = (prop, str(getdate(start)), str(getdate(end)))
			p, info = self.period_table[key]
			out = {**p, "id": id}
			if details is not None:
				details.update(info)
			return out

		def fake_supply(prop, start, end):
			return self.supply_table[(prop, str(getdate(start)), str(getdate(end)))]

		def fake_collections(prop, start, end, outlet_payments=None, *, transfer_details=None):
			return self.collection_table[(prop, str(getdate(start)), str(getdate(end)))]

		def fake_cash_summary(*args, **kwargs):
			self.cash_summary_called = True
			raise AssertionError("dashboards must not call kamra.api.cash_summary")

		def fake_stats(prop, lower, upper, *, id="day", outlet_data=None):
			info: dict = {}
			p = fake_period(prop, lower, upper, id=id, details=info)
			return p, _stats_from_period(p, info), info

		def fake_manager_flash(prop, date=None, from_date=None):
			bd = self.docs[("Property", prop)]["business_date"]
			d = str(getdate(date or bd))
			s = str(getdate(from_date or d))
			month_start = str(getdate(d).replace(day=1))
			day_p, day_stats, day_info = fake_stats(prop, s, d, id="day")
			mtd_p, mtd_stats, _ = fake_stats(prop, month_start, d, id="mtd")
			receipts = day_info["receipts"]
			return {
				"date": d,
				"report_date": d,
				"business_date": bd,
				"basis": "actual" if d < bd else "projected",
				"from_date": s,
				"outlet_warning": day_info.get("outlet_warning"),
				"total_rooms": day_p["supply"]["physical"],
				"sellable": day_p["supply"]["sellable"],
				"available_rooms": day_p["supply"]["sellable"],
				"os_rooms": day_p["supply"]["oos"],
				"periods": {"today": day_p, "mtd": mtd_p},
				"today": day_stats,
				"mtd": mtd_stats,
				"movement": {
					"arrivals": 1,
					"departures": 0,
					"departures_overdue": 0,
					"checked_out": 0,
					"in_house": 2,
					"no_shows": 0,
				},
				"collections": {
					**receipts,
					"date": s,
					"source": "folio_and_outlets",
					"grand_total": receipts["total"],
					"outlet_warning": day_info.get("outlet_warning"),
				},
				"trend": [day_stats],
				"outlook": [],
			}

		def fake_range_stats(prop, start, end, total_rooms):
			p, stats, _ = fake_stats(prop, start, end)
			return {**stats, "period": p}

		def fake_fy_start(pack, d):
			d = getdate(d)
			m, day = pack.FINANCIAL_YEAR_START
			start = datetime.date(d.year, m, day)
			return start if start <= d else datetime.date(d.year - 1, m, day)

		return {
			"kamra.audit_run_access": _stub(
				"kamra.audit_run_access",
				READ_ONLY_ROLES=("Revenue Manager", "Owner Approver", "Accounts Manager", "Accounts User"),
			),
			"kamra.authz": _stub(
				"kamra.authz",
				ADMIN=("System Manager", "Administrator", "Hotel Admin"),
				require_roles=lambda *roles, **kw: (lambda fn: fn),
			),
			"kamra.crs": _stub("kamra.crs", assert_property_access=lambda prop: None),
			"kamra.movements": _stub(
				"kamra.movements",
				report_dates=lambda prop, day=None: {
					"date": str(getdate(day or self.docs[("Property", prop)]["business_date"])),
					"report_date": str(getdate(day or self.docs[("Property", prop)]["business_date"])),
					"business_date": str(self.docs[("Property", prop)]["business_date"]),
					"basis": (
						"actual"
						if str(getdate(day or self.docs[("Property", prop)]["business_date"]))
						< str(self.docs[("Property", prop)]["business_date"])
						else "projected"
					),
				},
				departure_counts=lambda prop, s, e: {"departures": 0, "departures_overdue": 0, "checked_out": 0},
			),
			"kamra.localization": _stub(
				"kamra.localization",
				pack_for=lambda prop: SimpleNamespace(
					FINANCIAL_YEAR_START=self.fy_month_day.get(prop, (1, 1))
				),
				financial_year_start=fake_fy_start,
				default_currency=lambda pack: "USD",
				setting_default=lambda prop, key: None,
			),
			"kamra.pricing": _stub(
				"kamra.pricing",
				_minor_unit=_minor_unit,
				property_currency=lambda prop: self.docs[("Property", prop)]["currency"],
				workflow_state_field=lambda dt: None,
			),
			"kamra.ledger": _stub(
				"kamra.ledger",
				DUE_BUCKETS=("current", "overdue"),
				city_ledger_aging=lambda prop: {"totals": {"current": 0.0, "overdue": 0.0}},
				_currency_places=lambda prop: _minor_unit(self.docs[("Property", prop)]["currency"]),
				_money=lambda v: Decimal(str(v or 0)),
				_round_currency=_round_currency,
			),
			"kamra.folio": _stub("kamra.folio", sales_invoice_field=lambda: None, credit_note_positions=lambda *a, **kw: []),
			"kamra.night_audit": _stub(
				"kamra.night_audit",
				AUDIT_ROLES=("Night Auditor", "Finance"),
				night_audit_history=lambda prop, n: [],
				approvals_waived=lambda prop, day: {"count": 0, "total_amount_home": 0, "items": []},
				fixed_rate_variance=lambda prop, day: {"count": 0, "total_variance_home": 0, "items": []},
			),
			"kamra.room_supply": _stub("kamra.room_supply", supply=fake_supply),
			"kamra.collection_basis": _stub("kamra.collection_basis", collections=fake_collections),
			"kamra.kpi": _stub("kamra.kpi", period=fake_period),
			"kamra.room_statistics": _stub(
				"kamra.room_statistics",
				occupancy_pct=_occupancy_pct,
				category_rules=lambda prop: SimpleNamespace(out_of={}),
				counted_occupied=lambda rules, occ, by: occ,
				in_house_by_category=lambda rules, prop: {},
				booked_by_night=lambda *a, **kw: {},
				forecast_nights=lambda prop, start, days, *, rules=None: [
					{
						"date": (day := str(getdate(start) + datetime.timedelta(days=i))),
						"sold": 0,
						"sellable": (
							self.supply_table.get((prop, day, day))
							or self.supply_table.get((prop, str(start), str(start)))
							or {"sellable": 0}
						)["sellable"],
						"occupancy_pct": 0.0,
						"day_use_rooms": 0,
					}
					for i in range(int(days or 0))
				],
			),
			"kamra.reservation_state": _stub("kamra.reservation_state", LIVE_STATUSES=("Confirmed", "Checked In")),
			"kamra.group_blocks": _stub("kamra.group_blocks", _holding_groups=lambda *a: [], _unpicked=lambda *a: 0),
			"kamra.reports": _stub(
				"kamra.reports",
				_stats=fake_stats,
				_day_stats=lambda prop, day, total_rooms: fake_stats(prop, day, day)[1],
				manager_flash=fake_manager_flash,
				range_stats=fake_range_stats,
				movement_counts=lambda prop, s, e: {
					"arrivals": 1,
					"departures": 0,
					"departures_overdue": 0,
					"checked_out": 0,
					"in_house": 2,
					"no_shows": 0,
				},
			),
			"kamra.api": _stub(
				"kamra.api",
				cash_summary=fake_cash_summary,
				my_properties=lambda: list(self.my_props),
			),
		}

	def setUp(self):
		super().setUp()
		self.roles = ["Finance"]

		def add_years(value, years):
			d = getdate(value)
			try:
				return d.replace(year=d.year + int(years))
			except ValueError:
				return d.replace(year=d.year + int(years), day=28)

		self.utils.add_years = add_years
		self.dashboards.add_years = add_years
		self.frappe.clear_last_message = lambda: None
		self.frappe.has_permission = lambda *a, **kw: False

		def db_count(doctype, filters=None):
			if doctype == "Room":
				self.count_room_calls.append(dict(filters or {}))
				return 999
			return 0

		def db_sql(query, params=None, **kwargs):
			if "tabFolio Ledger Entry" in query:
				return [(self.deposit_balances.get((params or {}).get("p"), 0.0),)]
			if "tabFolio" in query:
				return [self.open_balances.get((params or {}).get("p"), (0.0, 0))]
			return [(0, 0)]

		self.frappe.db.count = db_count
		self.frappe.db.sql = db_sql
		self.dashboards.FORECAST_DAYS = 2

	def _seed_single_property(self):
		self.add("Property", "Hotel A", property_name="Hotel A", currency="USD", business_date="2026-12-09")
		self.my_props = [{"name": "Hotel A", "business_date": "2026-12-09"}]
		self.open_balances["Hotel A"] = (150.25, 2)
		self.deposit_balances["Hotel A"] = 450.50
		self.supply_table[("Hotel A", "2026-12-09", "2026-12-09")] = {"physical": 13, "ooo": 3, "oos": 1, "sellable": 10}
		self.supply_table[("Hotel A", "2026-12-08", "2026-12-08")] = {"physical": 13, "ooo": 3, "oos": 0, "sellable": 10}

		day = _make_period(
			"Hotel A",
			"2026-12-08",
			"2026-12-08",
			id="day",
			currency="USD",
			open_day="2026-12-09",
			physical=13,
			ooo=3,
			oos=0,
			sold=3,
			occupied=3,
			earned=300.75,
			billed=700.75,
			fnb=120.50,
			allowances={"rooms": -20.0, "fnb": 0, "other": 0, "unallocated": 0, "prior_day_corrections": 0},
			front_desk_col=200.0,
			outlet_col=150.25,
			opening_receipts=500.0,
		)
		mtd = _make_period(
			"Hotel A",
			"2026-12-01",
			"2026-12-08",
			id="mtd",
			currency="USD",
			open_day="2026-12-09",
			physical=104,
			ooo=24,
			oos=0,
			sold=16,
			occupied=16,
			earned=1800.0,
			billed=2200.0,
			fnb=400.0,
			front_desk_col=1000.0,
			outlet_col=500.0,
		)
		ytd = _make_period(
			"Hotel A",
			"2026-01-01",
			"2026-12-08",
			id="ytd",
			currency="USD",
			open_day="2026-12-09",
			physical=1000,
			ooo=100,
			oos=0,
			sold=450,
			occupied=450,
			earned=54000.0,
			billed=54400.0,
			fnb=12000.0,
			front_desk_col=40000.0,
			outlet_col=15000.0,
		)
		custom = _make_period(
			"Hotel A",
			"2026-12-05",
			"2026-12-08",
			id="day",
			currency="USD",
			open_day="2026-12-09",
			physical=52,
			ooo=12,
			oos=0,
			sold=8,
			occupied=8,
			earned=900.0,
			billed=1300.0,
			fnb=250.0,
			front_desk_col=600.0,
			outlet_col=250.0,
		)
		self.period_table[("Hotel A", "2026-12-08", "2026-12-08")] = day
		self.period_table[("Hotel A", "2026-12-01", "2026-12-08")] = mtd
		self.period_table[("Hotel A", "2026-01-01", "2026-12-08")] = ytd
		self.period_table[("Hotel A", "2026-12-05", "2026-12-08")] = custom
		self.collection_table[("Hotel A", "2026-12-08", "2026-12-08")] = day[1]["receipts"]
		return day[0], mtd[0], ytd[0], custom[0]

	def test_sellable_and_finance_slice_use_canonical_modules(self):
		self._seed_single_property()
		self.assertEqual(self.dashboards._sellable("Hotel A"), 10)
		self.assertEqual(self.count_room_calls, [])

		fin = self.dashboards._finance_slice("Hotel A", "2026-12-08")
		self.assertFalse(self.cash_summary_called)
		self.assertEqual(fin["collections_today"], 350.25)
		self.assertEqual(fin["collections_front_desk"], 200.0)
		self.assertEqual(fin["collections_outlets"], 150.25)
		self.assertEqual(fin["opening_receipts"], 500.0)
		self.assertEqual(fin["outstanding"], 150.25)
		self.assertEqual(fin["open_folios"], 2)

	def test_dashboard_owner_flash_portfolio_equality(self):
		day, mtd, ytd, custom = self._seed_single_property()
		dash = self.dashboards.property_dashboard("Hotel A", "2026-12-08")
		owner = self.dashboards.owner_snapshot("Hotel A", "2026-12-08")
		port = self.dashboards.portfolio_dashboard("2026-12-08")

		self.assertEqual(self.count_room_calls, [])
		self.assertFalse(self.cash_summary_called)
		for surface in (dash, owner, port["properties"][0]):
			self.assertEqual(surface["periods"]["day"], day)
			self.assertEqual(surface["periods"]["today"], day)
			self.assertEqual(surface["periods"]["mtd"], mtd)
			self.assertEqual(surface["periods"]["ytd"], ytd)
			self.assertEqual(surface["currency"], "USD")
		# Exact USD precision preserved on property_dashboard (no round(..., 0))
		self.assertEqual(dash["revenue_today"], 401.25)
		self.assertEqual(dash["room_revenue_today"], 300.75)
		self.assertEqual(dash["allowances_today"], -20.0)
		self.assertEqual(dash["collections_today"], 350.25)
		self.assertEqual(dash["trevpar"], 40.13)
		self.assertEqual(dash["statistics"]["mtd_revenue"], 2200.0)
		self.assertEqual(owner["advances_held"], 450.50)
		self.assertEqual(owner["deferred_revenue"], 400.0)

		# Custom range alignment across property_dashboard, owner_snapshot and portfolio_dashboard
		dash_rng = self.dashboards.property_dashboard("Hotel A", "2026-12-08", from_date="2026-12-05")
		owner_rng = self.dashboards.owner_snapshot("Hotel A", "2026-12-08", from_date="2026-12-05")
		port_rng = self.dashboards.portfolio_dashboard("2026-12-08", from_date="2026-12-05")
		self.assertEqual(dash_rng["periods"]["day"], custom)
		self.assertEqual(owner_rng["periods"]["day"], custom)
		self.assertEqual(port_rng["properties"][0]["periods"]["day"], custom)

	def test_portfolio_ratio_of_sums_and_category_exclusions(self):
		self.add("Property", "P1", property_name="P1", currency="USD", business_date="2026-12-09")
		self.add("Property", "P2", property_name="P2", currency="USD", business_date="2026-12-09")
		self.my_props = [
			{"name": "P1", "business_date": "2026-12-09"},
			{"name": "P2", "business_date": "2026-12-09"},
			{"name": "P1", "business_date": "2026-12-09"},
		]
		self.open_balances = {"P1": (10.5, 1), "P2": (20.4, 1)}
		# P1: 2 sellable, 2 sold (1 comp excluded from ADR -> paid_rooms=1), earned=$100, total=$120
		# P2: 10 sellable, 4 sold (paid_rooms=4), earned=$1000, total=$1200
		# Ratio-of-sums: Occ=6/12=50.0%, ADR=1100/5=220.0, RevPAR=1100/12=91.67, TRevPAR=1320/12=110.0
		p1 = _make_period(
			"P1",
			"2026-12-08",
			"2026-12-08",
			id="day",
			currency="USD",
			open_day="2026-12-09",
			physical=3,
			ooo=1,
			oos=0,
			sold=2,
			occupied=2,
			paid_rooms=1,
			earned=100.0,
			billed=100.0,
			fnb=20.0,
			front_desk_col=80.5,
			outlet_col=39.5,
		)
		p2 = _make_period(
			"P2",
			"2026-12-08",
			"2026-12-08",
			id="day",
			currency="USD",
			open_day="2026-12-09",
			physical=10,
			ooo=0,
			oos=0,
			sold=4,
			occupied=4,
			paid_rooms=4,
			earned=1000.0,
			billed=1000.0,
			fnb=200.0,
			front_desk_col=900.0,
			outlet_col=300.0,
		)
		for prop, entry in (("P1", p1), ("P2", p2)):
			self.period_table[(prop, "2026-12-08", "2026-12-08")] = entry
			self.period_table[(prop, "2026-12-01", "2026-12-08")] = entry
			self.period_table[(prop, "2026-01-01", "2026-12-08")] = entry

		out = self.dashboards.portfolio_dashboard("2026-12-08")
		self.assertEqual(len(out["properties"]), 2)
		self.assertFalse(out["mixed_currencies"])
		self.assertEqual(out["totals"]["sellable"], 12)
		self.assertEqual(out["totals"]["occupancy_pct"], 50.0)
		self.assertEqual(out["totals"]["adr"], 220.0)
		self.assertEqual(out["totals"]["revpar"], 91.67)
		self.assertEqual(out["totals"]["trevpar"], 110.0)
		self.assertEqual(out["totals"]["total_revenue"], 1320.0)
		self.assertEqual(out["totals"]["collections"], 1320.0)
		# Legacy whole-unit row sum invariant (eval_harness t324)
		for key in ("revenue_today", "collections_today", "outstanding"):
			self.assertEqual(out["totals"][key], sum(r[key] for r in out["properties"]))
			self.assertEqual(out["by_currency"]["USD"][key], out["totals"][key])

	def test_mixed_currency_portfolio_segregates_currencies(self):
		self.add("Property", "UG", property_name="UG", currency="UGX", business_date="2026-12-09")
		self.add("Property", "KW", property_name="KW", currency="KWD", business_date="2026-12-09")
		self.my_props = [
			{"name": "UG", "business_date": "2026-12-09"},
			{"name": "KW", "business_date": "2026-12-09"},
		]
		self.open_balances = {"UG": (10000.0, 1), "KW": (25.5, 1)}
		ug = _make_period(
			"UG",
			"2026-12-08",
			"2026-12-08",
			id="day",
			currency="UGX",
			open_day="2026-12-09",
			physical=2,
			ooo=0,
			oos=0,
			sold=1,
			occupied=1,
			earned=400000.0,
			billed=400000.0,
			front_desk_col=400000.0,
		)
		kw = _make_period(
			"KW",
			"2026-12-08",
			"2026-12-08",
			id="day",
			currency="KWD",
			open_day="2026-12-09",
			physical=3,
			ooo=0,
			oos=0,
			sold=1,
			occupied=1,
			earned=500.0,
			billed=500.0,
			front_desk_col=500.0,
		)
		for prop, entry in (("UG", ug), ("KW", kw)):
			self.period_table[(prop, "2026-12-08", "2026-12-08")] = entry
			self.period_table[(prop, "2026-12-01", "2026-12-08")] = entry
			self.period_table[(prop, "2026-01-01", "2026-12-08")] = entry

		out = self.dashboards.portfolio_dashboard("2026-12-08")
		self.assertTrue(out["mixed_currencies"])
		self.assertTrue(out["totals"]["mixed_currencies"])
		self.assertIsNone(out["totals"]["currency"])
		for key in (
			"revenue_today",
			"collections_today",
			"outstanding",
			"total_revenue",
			"collections",
			"earned_room_revenue",
			"adr",
			"revpar",
			"trevpar",
		):
			self.assertIsNone(out["totals"][key], key)
		self.assertEqual((out["totals"]["properties"], out["totals"]["sellable"]), (2, 5))
		self.assertEqual(out["totals"]["occupancy_pct"], 40.0)
		self.assertEqual(set(out["by_currency"]), {"UGX", "KWD"})
		self.assertEqual(out["by_currency"]["UGX"]["revpar"], 200000.0)
		self.assertEqual(out["by_currency"]["KWD"]["revpar"], 166.667)

	def test_front_desk_redaction_excludes_periods_and_money(self):
		self._seed_single_property()
		self.roles = ["Front Desk"]
		out = self.dashboards.property_dashboard("Hotel A", "2026-12-08", with_comparison=1)
		self.assertTrue(out["figures_hidden"])
		self.assertIn("periods", self.dashboards.FIGURE_KEYS)
		self.assertIn("trend", self.dashboards.FIGURE_KEYS)
		self.assertIn("currency", self.dashboards.FIGURE_KEYS)
		self.assertIn("allowances_today", self.dashboards.FIGURE_KEYS)
		for key in self.dashboards.FIGURE_KEYS:
			self.assertNotIn(key, out, key)
		self.assertEqual(out["occupancy_now"]["sellable"], 10)
		self.assertEqual(self.count_room_calls, [])

	def test_property_dashboard_comparison_and_owner_period_shortcuts(self):
		day, mtd, ytd, _ = self._seed_single_property()
		# Last-year entries for comparison(with_comparison=1)
		for s, e, pid in (
			("2025-12-08", "2025-12-08", "day"),
			("2025-12-01", "2025-12-08", "mtd"),
			("2025-01-01", "2025-12-08", "ytd"),
			("2025-12-08", "2026-03-07", "day"),
		):
			self.period_table[("Hotel A", s, e)] = _make_period(
				"Hotel A",
				s,
				e,
				id=pid,
				currency="USD",
				open_day="2026-12-09",
				physical=10,
				ooo=0,
				oos=0,
				sold=2,
				occupied=2,
				earned=200.0,
				billed=200.0,
			)
		# Open day Dec 9 for owner_snapshot(period='month' / 'ytd')
		dec9 = _make_period(
			"Hotel A",
			"2026-12-09",
			"2026-12-09",
			id="day",
			currency="USD",
			open_day="2026-12-09",
			physical=13,
			ooo=3,
			oos=1,
			sold=0,
			occupied=2,
			earned=0.0,
			billed=0.0,
		)
		mtd9 = _make_period(
			"Hotel A",
			"2026-12-01",
			"2026-12-09",
			id="mtd",
			currency="USD",
			open_day="2026-12-09",
			physical=117,
			ooo=27,
			oos=1,
			sold=16,
			occupied=18,
			earned=1800.0,
			billed=2200.0,
		)
		ytd9 = _make_period(
			"Hotel A",
			"2026-01-01",
			"2026-12-09",
			id="ytd",
			currency="USD",
			open_day="2026-12-09",
			physical=1013,
			ooo=103,
			oos=1,
			sold=450,
			occupied=452,
			earned=54000.0,
			billed=54400.0,
		)
		self.period_table[("Hotel A", "2026-12-09", "2026-12-09")] = dec9
		self.period_table[("Hotel A", "2026-12-01", "2026-12-09")] = mtd9
		self.period_table[("Hotel A", "2026-01-01", "2026-12-09")] = ytd9

		dash = self.dashboards.property_dashboard("Hotel A", "2026-12-08", with_comparison=1)
		cmp_by_id = {p["id"]: p for p in dash["comparison"]["periods"]}
		self.assertEqual(cmp_by_id["today"]["this_year"]["period"], day)
		self.assertEqual(cmp_by_id["mtd"]["this_year"]["period"], mtd)
		self.assertEqual(cmp_by_id["ytd"]["this_year"]["period"], ytd)
		self.assertEqual(self.count_room_calls, [])

		yest = self.dashboards.owner_snapshot("Hotel A", period="yesterday")
		self.assertEqual(yest["periods"]["day"], day)
		self.assertEqual(yest["periods"]["day"]["status"], "closed")
		self.assertEqual(yest["periods"]["mtd"], mtd)
		self.assertEqual(yest["periods"]["ytd"], ytd)

		month = self.dashboards.owner_snapshot("Hotel A", period="month")
		self.assertEqual(month["from_date"], "2026-12-01")
		self.assertEqual(month["periods"]["mtd"], mtd9[0])
		self.assertEqual(month["periods"]["ytd"], ytd9[0])

		ytd_snap = self.dashboards.owner_snapshot("Hotel A", period="ytd")
		self.assertEqual(ytd_snap["periods"]["day"], dec9[0])
		self.assertEqual(ytd_snap["periods"]["day"]["status"], "open")
		self.assertEqual(ytd_snap["periods"]["ytd"], ytd9[0])

	def test_portfolio_period_selection_empty_and_outlet_warning(self):
		_, mtd, ytd, _ = self._seed_single_property()
		warn = {"status": "Unverified", "message": "POS unavailable"}
		day_p, day_d = self.period_table[("Hotel A", "2026-12-08", "2026-12-08")]
		self.period_table[("Hotel A", "2026-12-08", "2026-12-08")] = (day_p, {**day_d, "outlet_warning": warn})

		out_day = self.dashboards.portfolio_dashboard("2026-12-08")
		self.assertEqual(out_day["outlet_warning"], warn)
		self.assertEqual(out_day["properties"][0]["outlet_warning"], warn)

		out_mtd = self.dashboards.portfolio_dashboard("2026-12-08", period="mtd")
		self.assertEqual(out_mtd["period"], "mtd")
		self.assertEqual(out_mtd["totals"]["sellable"], mtd["supply"]["sellable"])
		self.assertEqual(out_mtd["totals"]["total_revenue"], mtd["total_revenue"])
		self.assertEqual(out_mtd["totals"]["adr"], mtd["rooms"]["adr"])
		self.assertEqual(out_mtd["totals"]["revpar"], mtd["rooms"]["revpar"])

		out_ytd = self.dashboards.portfolio_dashboard("2026-12-08", period="ytd")
		self.assertEqual(out_ytd["period"], "ytd")
		self.assertEqual(out_ytd["totals"]["sellable"], ytd["supply"]["sellable"])
		self.assertEqual(out_ytd["totals"]["total_revenue"], ytd["total_revenue"])

		self.my_props = []
		empty = self.dashboards.portfolio_dashboard("2026-12-08")
		self.assertFalse(empty["mixed_currencies"])
		self.assertEqual(empty["by_currency"], {})
		self.assertEqual(empty["totals"]["properties"], 0)
		self.assertEqual(empty["totals"]["revenue_today"], 0)
		self.assertIsNone(empty["totals"]["currency"])

	def test_portfolio_dashboard_enforces_92_day_range_limit(self):
		self._seed_single_property()
		long_day = _make_period(
			"Hotel A",
			"2025-12-01",
			"2026-12-08",
			id="day",
			currency="USD",
			open_day="2026-12-09",
			physical=3730,
			ooo=0,
			oos=0,
			sold=100,
			occupied=100,
			earned=10000.0,
			billed=10000.0,
		)
		self.period_table[("Hotel A", "2025-12-01", "2026-12-08")] = long_day
		with self.assertRaisesRegex(self.frappe.ValidationError, "92 days or less"):
			self.dashboards.portfolio_dashboard("2026-12-08", from_date="2025-12-01")

		with self.assertRaisesRegex(self.frappe.ValidationError, "before the start date"):
			self.dashboards.portfolio_dashboard("2026-12-01", from_date="2026-12-08")
