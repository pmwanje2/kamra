"""Siteless RED->GREEN contract tests for K-E2 (owner_briefing canonical KPI alignment)."""

from __future__ import annotations

import datetime
from decimal import ROUND_HALF_UP, Decimal
from inspect import unwrap
from types import ModuleType, SimpleNamespace

from kamra.tests.rate_matrix_harness import PermissionDenied, RateMatrixHarness, ValidationError, getdate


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
	transfers: list | None = None,
	paid_rooms: int | None = None,
	adr_revenue: float | None = None,
	revpar_revenue: float | None = None,
	rooms_by_category: dict | None = None,
	projected: dict | None = None,
	outlet_warning: dict | None = None,
	warnings: list | None = None,
) -> tuple[dict, dict]:
	sellable = max(0, physical - ooo)
	places = _minor_unit(currency)
	paid = sold if paid_rooms is None else paid_rooms
	adr_rev = earned if adr_revenue is None else adr_revenue
	revpar_rev = earned if revpar_revenue is None else revpar_revenue
	alw = allowances or {
		"rooms": 0,
		"fnb": 0,
		"other": 0,
		"unallocated": 0,
		"prior_day_corrections": 0,
	}
	total_rev = _round_currency(
		Decimal(str(earned)) + Decimal(str(fnb)) + sum((Decimal(str(v)) for v in alw.values()), Decimal(0)),
		places,
	)
	adr = _round_currency(Decimal(str(adr_rev)) / Decimal(paid), places) if paid else 0.0
	revpar = _round_currency(Decimal(str(revpar_rev)) / Decimal(sellable), places) if sellable else 0.0
	trevpar = _round_currency(Decimal(str(total_rev)) / Decimal(sellable), places) if sellable else 0.0
	col_total = _round_currency(Decimal(str(front_desk_col)) + Decimal(str(outlet_col)), places)
	diff = _round_currency(Decimal(str(billed)) - Decimal(str(earned)), places)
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
			"earned": _round_currency(earned, places),
			"billed": _round_currency(billed, places),
			"deferral": {
				"opening": 0.0,
				"billed_ahead": max(0.0, diff),
				"released": max(0.0, -diff),
				"closing": diff,
			},
			"occupancy_pct": _occupancy_pct(occupied, sellable),
			"adr": adr,
			"revpar": revpar,
		},
		"departments": [
			{
				"key": "rooms",
				"name": "Rooms",
				"net": _round_currency(earned, places),
				"tax": 0.0,
				"gross": _round_currency(earned, places),
				"children": [],
			},
			{
				"key": "fnb",
				"name": "Food & Beverage",
				"net": _round_currency(fnb, places),
				"tax": 0.0,
				"gross": _round_currency(fnb, places),
				"children": [],
			},
		],
		"outlets": [],
		"allowances": alw,
		"total_revenue": total_rev,
		"trevpar": trevpar,
		"collections": {
			"front_desk": _round_currency(front_desk_col, places),
			"outlets": _round_currency(outlet_col, places),
			"total": col_total,
			"opening_receipts": _round_currency(opening_receipts, places),
			"transfers": list(transfers or []),
		},
		"projected": projected,
		"warnings": list(warnings or []),
	}
	details = {
		"paid_rooms": paid,
		"adr_revenue": adr_rev,
		"revpar_revenue": revpar_rev,
		"rooms_by_category": dict(rooms_by_category or {"Complimentary": 0, "House Use": 0}),
		"outlet_warning": outlet_warning,
		"receipts": {
			"front_desk": _round_currency(front_desk_col, places),
			"outlets": _round_currency(outlet_col, places),
			"total": col_total,
			"opening_receipts": _round_currency(opening_receipts, places),
			"modes": (
				[
					{
						"mode": "Cash",
						"class": "cash",
						"front_desk": _round_currency(front_desk_col, places),
						"outlets": _round_currency(outlet_col, places),
						"txns": 2,
						"total": col_total,
					}
				]
				if col_total
				else []
			),
			"transfers": list(transfers or []),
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
		"rooms_by_category": details.get("rooms_by_category", {}),
		"occupancy_pct": r["occupancy_pct"],
		"adr": r["adr"],
		"revpar": r["revpar"],
	}


def _user_permission_stubs(user_perms: dict[str, dict]):
	up_mod = _stub(
		"frappe.core.doctype.user_permission.user_permission",
		get_user_permissions=lambda user: user_perms.get(user, {}),
	)
	up_pkg = _stub("frappe.core.doctype.user_permission", user_permission=up_mod)
	doctype_pkg = _stub("frappe.core.doctype", user_permission=up_pkg)
	core_pkg = _stub("frappe.core", doctype=doctype_pkg)
	return {
		"frappe.core": core_pkg,
		"frappe.core.doctype": doctype_pkg,
		"frappe.core.doctype.user_permission": up_pkg,
		"frappe.core.doctype.user_permission.user_permission": up_mod,
	}


class TestKE2OwnerBriefingSiteless(RateMatrixHarness):
	modules = ("kamra.authz", "kamra.dashboards", "kamra.api")

	def extra_modules(self):
		self.period_table: dict[tuple[str, str, str], tuple[dict, dict]] = {}
		self.period_calls: list[tuple[str, str, str, str]] = []
		self.period_outlet_calls: list[tuple[str, str, str, str, dict | None]] = []
		self.sales_calls: list[tuple[str, str, str, bool]] = []
		self.sales_override: dict | None = None
		self.supply_table: dict[tuple[str, str, str], dict] = {}
		self.collection_table: dict[tuple[str, str, str], dict] = {}
		self.fy_month_day: dict[str, tuple[int, int]] = {}
		self.user_perms: dict[str, dict] = {}
		self.count_room_calls: list[dict] = []
		self.cash_summary_called = False
		self.exceptions_table: dict[tuple[str, str], dict] = {}
		self.minutes_table: dict[tuple[str, str], float] = {}
		self.audit_runs: dict[tuple[str, str], dict] = {}
		self.reservation_counts: dict[tuple[str, str, str], int] = {}
		self.availability_calls: list[tuple[str, str, int]] = []

		def fake_sales(prop, start, end, *, by_date=False):
			s, e = str(getdate(start)), str(getdate(end))
			self.sales_calls.append((prop, s, e, bool(by_date)))
			if self.sales_override is not None:
				return self.sales_override
			rows = []
			cur = getdate(s)
			last = getdate(e)
			while cur <= last:
				rows.append(
					{
						"date": str(cur),
						"available": True,
						"outlets": [],
						"postings": [],
						"warnings": [],
						"_source": {"outlets": [], "payments_by_mode": []},
					}
				)
				cur = cur + datetime.timedelta(days=1)
			return {
				"outlets": [],
				"postings": [],
				"warnings": [],
				"_source": {"outlets": [], "payments_by_mode": []},
				"by_date": rows,
			}

		def fake_period(prop, start, end, *, id="day", outlet_data=None, details=None):
			key = (prop, str(getdate(start)), str(getdate(end)))
			self.period_calls.append((*key, id))
			self.period_outlet_calls.append((*key, id, outlet_data))
			p, info = self.period_table[key]
			out = {**p, "id": id}
			if details is not None:
				details.update(info)
			return out

		def fake_supply(prop, start, end):
			return self.supply_table[(prop, str(getdate(start)), str(getdate(end)))]

		def fake_collections(prop, start, end, outlet_payments=None, *, transfer_details=None):
			return self.collection_table[(prop, str(getdate(start)), str(getdate(end)))]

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
					"arrivals": 2,
					"departures": 1,
					"departures_overdue": 0,
					"checked_out": 0,
					"in_house": 3,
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

		def fake_fy_start(pack, d):
			d = getdate(d)
			m, day = pack.FINANCIAL_YEAR_START
			start = datetime.date(d.year, m, day)
			return start if start <= d else datetime.date(d.year - 1, m, day)

		return {
			**_user_permission_stubs(self.user_perms),
			"kamra.ownership": _stub(
				"kamra.ownership",
				local_only=lambda guard: (lambda fn: fn),
				require_local_fiscal=lambda: None,
				require_local_tax=lambda: None,
			),
			"kamra.labels": _stub(
				"kamra.labels",
				meal_plan_label=lambda code, prop=None: code,
				room_type_label=lambda rt, prop=None: rt,
			),
			"kamra.install": _stub("kamra.install", AGENT_EMAIL="agent@example.test"),
			"kamra.audit_run_access": _stub(
				"kamra.audit_run_access",
				READ_ONLY_ROLES=("Revenue Manager", "Owner Approver", "Accounts Manager", "Accounts User"),
			),
			"kamra.crs": _stub("kamra.crs", assert_property_access=lambda prop: self.authz.assert_property_access(prop)),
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
				departure_counts=lambda prop, s, e: {"departures": 1, "departures_overdue": 0, "checked_out": 1},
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
			"kamra.folio": _stub(
				"kamra.folio",
				sales_invoice_field=lambda: None,
				credit_note_positions=lambda *a, **kw: [],
			),
			"kamra.night_audit": _stub(
				"kamra.night_audit",
				AUDIT_ROLES=("Night Auditor", "Finance"),
				night_audit_history=lambda prop, n: [],
				approvals_waived=lambda prop, day: {"count": 0, "total_amount_home": 0, "items": []},
				fixed_rate_variance=lambda prop, day: {"count": 0, "total_variance_home": 0, "items": []},
			),
			"kamra.room_supply": _stub("kamra.room_supply", supply=fake_supply),
			"kamra.collection_basis": _stub("kamra.collection_basis", collections=fake_collections),
			"kamra.kpi": _stub("kamra.kpi", period=fake_period, sales=fake_sales),
			"kamra.room_statistics": _stub(
				"kamra.room_statistics",
				occupancy_pct=_occupancy_pct,
				category_rules=lambda prop: SimpleNamespace(out_of={}, categories=("Standard",), default="Standard"),
				counted_occupied=lambda rules, occ, by: occ,
				in_house_by_category=lambda rules, prop, day=None: {"Standard": 2},
				posted_rooms=lambda prop, s, e, rules=None: {
					"rooms_sold": 3,
					"room_revenue": 1905981,
					"by_category": {"Standard": {"rooms": 3, "revenue": 1905981, "occupied": 3}},
				},
				room_figures=lambda rules, **kw: {
					"rooms_by_category": {},
					"occupancy_pct": _occupancy_pct(kw.get("rooms_sold", 0), kw.get("occupancy_rooms", 0)),
					"adr": round(kw["room_revenue"] / kw["rooms_sold"], 0) if kw.get("rooms_sold") else 0,
					"revpar": round(kw["room_revenue"] / kw["occupancy_rooms"], 0) if kw.get("occupancy_rooms") else 0,
				},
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
			"kamra.reservation_state": _stub(
				"kamra.reservation_state",
				LIVE_STATUSES=("Confirmed", "Checked In"),
				AGENT_DUPLICATE_WINDOW_MINUTES=30,
			),
			"kamra.group_blocks": _stub("kamra.group_blocks", _holding_groups=lambda *a: [], _unpicked=lambda *a: 0),
			"kamra.reports": _stub(
				"kamra.reports",
				_stats=fake_stats,
				_day_stats=lambda prop, day, total_rooms: fake_stats(prop, day, day)[1],
				manager_flash=fake_manager_flash,
				range_stats=lambda prop, s, e, n: {**fake_stats(prop, s, e)[1], "period": fake_stats(prop, s, e)[0]},
				movement_counts=lambda prop, s, e: {
					"arrivals": 2,
					"departures": 1,
					"departures_overdue": 0,
					"checked_out": 0,
					"in_house": 3,
					"no_shows": 0,
				},
			),
		}

	def setUp(self):
		super().setUp()
		self.roles = ["Hotel Admin"]
		self.frappe.conf = {}
		self.frappe.clear_last_message = lambda: None
		self.frappe.has_permission = lambda *a, **kw: False
		self.dashboards.FORECAST_DAYS = 2

		orig_get_value = self.get_value

		def get_value(doctype, name, fieldname="name", as_dict=False, **kwargs):
			if doctype == "Night Audit Run" and isinstance(name, dict):
				return self.audit_runs.get((name.get("property"), str(name.get("business_date"))))
			return orig_get_value(doctype, name, fieldname, as_dict=as_dict, **kwargs)

		def db_count(doctype, filters=None):
			filters = dict(filters or {})
			if doctype == "Room":
				self.count_room_calls.append(filters)
				return 999
			if doctype == "Reservation":
				prop = filters.get("property")
				if "check_in_date" in filters:
					status = filters.get("status")
					if status == "Confirmed":
						return self.reservation_counts.get((prop, "arrivals_due", str(filters["check_in_date"])),
						                                   self.reservation_counts.get((prop, "arrivals", str(filters["check_in_date"])), 0))
					return self.reservation_counts.get((prop, "arrivals", str(filters["check_in_date"])), 0)
				if "check_out_date" in filters:
					return self.reservation_counts.get((prop, "departures", str(filters["check_out_date"])), 0)
			return 0

		def db_sql(query, params=None, **kwargs):
			params = params or {}
			if "tabAgent Action Log" in query:
				return [(self.minutes_table.get((params.get("property"), str(params.get("date"))), 0),)]
			if "tabFolio Ledger Entry" in query:
				return [(0.0,)]
			if "tabFolio" in query:
				return [(0.0, 0)]
			return [(0,)]

		self.frappe.db.get_value = get_value
		self.frappe.db.count = db_count
		self.frappe.db.sql = db_sql

		def fake_cash_summary(*args, **kwargs):
			self.cash_summary_called = True
			raise AssertionError("owner_briefing must not call kamra.api.cash_summary")

		def fake_avail(prop, start_date=None, days=14):
			self.availability_calls.append((prop, str(start_date), int(days)))
			base = getdate(start_date)
			cells = [{"date": str(base + datetime.timedelta(days=i)), "available": 7 - (i % 3)} for i in range(int(days))]
			return {"room_types": [{"room_type": "STD", "cells": cells}]}

		def fake_exceptions(prop, day, *, include_items=False):
			return self.exceptions_table.get(
				(prop, str(day)),
				{
					"business_date": str(day),
					"approvals_waived": 1,
					"approvals_waived_amount_home": 50000.0,
					"fixed_rate_variance_count": 0,
					"fixed_rate_variance_home": 0.0,
				},
			)

		self.api.cash_summary = fake_cash_summary
		self.api.availability_calendar = fake_avail
		self.dashboards.owner_exceptions = fake_exceptions

	def _seed_harbour_dec9(self):
		prop = "Harbour View"
		self.add("Property", prop, property_name=prop, currency="UGX", business_date="2026-12-09")
		self.fy_month_day[prop] = (1, 1)
		self.supply_table[(prop, "2026-12-09", "2026-12-09")] = {"physical": 13, "ooo": 3, "oos": 1, "sellable": 10}
		self.supply_table[(prop, "2026-12-08", "2026-12-08")] = {"physical": 13, "ooo": 3, "oos": 1, "sellable": 10}
		self.reservation_counts[(prop, "arrivals", "2026-12-09")] = 4
		self.reservation_counts[(prop, "arrivals_due", "2026-12-09")] = 2
		self.reservation_counts[(prop, "departures", "2026-12-09")] = 2
		self.minutes_table[(prop, "2026-12-08")] = 42.5
		self.audit_runs[(prop, "2026-12-08")] = {
			"name": "AUDIT-2026-12-08",
			"room_charges_posted": 3,
			"no_shows_flagged": 1,
		}
		self.records["Service Ticket"] = [
			{"property": prop, "status": "Open", "name": "TKT-1", "subject": "AC check", "priority": "High", "due_by": None}
		]

		# Open day Dec 9: 2 in-house over 10 sellable (13 physical - 3 OOO, 1 OOS kept) -> 20.0%
		today_p = _make_period(
			prop,
			"2026-12-09",
			"2026-12-09",
			id="day",
			currency="UGX",
			open_day="2026-12-09",
			physical=13,
			ooo=3,
			oos=1,
			sold=2,
			occupied=2,
			earned=690387,
			billed=290387,
			fnb=205085,
			front_desk_col=0,
			outlet_col=30000,
			opening_receipts=6677666,
			projected={"projected_room_revenue": 690387, "projected_adr": 345194, "projected_revpar": 69039},
		)
		# Closed day Dec 8: 3 sold over 10 sellable, earned 1,105,981 (800,000 billed ahead deferred!),
		# Grill 842,160 net, allowance -50,000, collections 677,750 outlet + 200,000 desk (cutover & direct bill excluded)
		yest_p = _make_period(
			prop,
			"2026-12-08",
			"2026-12-08",
			id="day",
			currency="UGX",
			open_day="2026-12-09",
			physical=13,
			ooo=3,
			oos=1,
			sold=3,
			occupied=3,
			earned=1105981,
			billed=1905981,
			fnb=842160,
			allowances={"rooms": -50000, "fnb": 0, "other": 0, "unallocated": 0, "prior_day_corrections": 0},
			front_desk_col=200000,
			outlet_col=677750,
			opening_receipts=600000,
			transfers=[{"mode": "Direct Bill", "amount": 256000}],
			rooms_by_category={"Complimentary": 1, "House Use": 0},
		)
		dec7_p = _make_period(
			prop,
			"2026-12-07",
			"2026-12-07",
			id="day",
			currency="UGX",
			open_day="2026-12-09",
			physical=13,
			ooo=3,
			oos=0,
			sold=2,
			occupied=2,
			earned=690333,
			billed=290333,
		)
		mtd_9 = _make_period(
			prop,
			"2026-12-01",
			"2026-12-09",
			id="mtd",
			currency="UGX",
			open_day="2026-12-09",
			physical=117,
			ooo=27,
			oos=9,
			sold=16,
			occupied=16,
			earned=5406562,
			billed=5806562,
			fnb=4001479,
			front_desk_col=1200000,
			outlet_col=707750,
		)
		ytd_9 = _make_period(
			prop,
			"2026-01-01",
			"2026-12-09",
			id="ytd",
			currency="UGX",
			open_day="2026-12-09",
			physical=4000,
			ooo=300,
			oos=20,
			sold=1200,
			occupied=1200,
			earned=420000000,
			billed=420400000,
			fnb=150000000,
			front_desk_col=350000000,
			outlet_col=120000000,
		)
		mtd_8 = _make_period(
			prop,
			"2026-12-01",
			"2026-12-08",
			id="mtd",
			currency="UGX",
			open_day="2026-12-09",
			physical=104,
			ooo=24,
			oos=8,
			sold=14,
			occupied=14,
			earned=4716175,
			billed=5516175,
			fnb=3796394,
			front_desk_col=1200000,
			outlet_col=677750,
		)
		ytd_8 = _make_period(
			prop,
			"2026-01-01",
			"2026-12-08",
			id="ytd",
			currency="UGX",
			open_day="2026-12-09",
			physical=3987,
			ooo=297,
			oos=19,
			sold=1198,
			occupied=1198,
			earned=419309613,
			billed=420109613,
			fnb=149794915,
			front_desk_col=350000000,
			outlet_col=119970000,
		)

		self.period_table[(prop, "2026-12-09", "2026-12-09")] = today_p
		self.period_table[(prop, "2026-12-08", "2026-12-08")] = yest_p
		self.period_table[(prop, "2026-12-07", "2026-12-07")] = dec7_p
		self.period_table[(prop, "2026-12-01", "2026-12-09")] = mtd_9
		self.period_table[(prop, "2026-01-01", "2026-12-09")] = ytd_9
		self.period_table[(prop, "2026-12-01", "2026-12-08")] = mtd_8
		self.period_table[(prop, "2026-01-01", "2026-12-08")] = ytd_8
		self.collection_table[(prop, "2026-12-09", "2026-12-09")] = today_p[1]["receipts"]
		self.collection_table[(prop, "2026-12-08", "2026-12-08")] = yest_p[1]["receipts"]
		return prop, today_p[0], yest_p[0], mtd_9[0], ytd_9[0], dec7_p[0], mtd_8[0], ytd_8[0]

	def test_owner_briefing_matches_kpi_period_dashboard_owner_snapshot_and_flash(self):
		prop, today_p, yest_p, mtd_9, ytd_9, dec7_p, mtd_8, ytd_8 = self._seed_harbour_dec9()

		brief = self.api.owner_briefing(prop, "2026-12-09")
		dash = self.dashboards.property_dashboard(prop, "2026-12-09")
		owner = self.dashboards.owner_snapshot(prop, "2026-12-09")
		flash = self.dashboards.property_dashboard(prop, "2026-12-08")

		# Zero raw COUNT(Room) and zero cash_summary calls
		self.assertEqual(self.count_room_calls, [])
		self.assertFalse(self.cash_summary_called)

		# Exact canonical Period v1 equality across Today, Yesterday, MTD and YTD
		self.assertEqual(brief["periods"]["day"], today_p)
		self.assertEqual(brief["periods"]["today"], today_p)
		self.assertEqual(brief["periods"]["yesterday"], yest_p)
		self.assertEqual(brief["periods"]["mtd"], mtd_9)
		self.assertEqual(brief["periods"]["ytd"], ytd_9)
		self.assertEqual(brief["periods"]["day"], dash["periods"]["day"])
		self.assertEqual(brief["periods"]["today"], owner["periods"]["today"])
		self.assertEqual(brief["periods"]["mtd"], dash["periods"]["mtd"])
		self.assertEqual(brief["periods"]["ytd"], owner["periods"]["ytd"])
		self.assertEqual(brief["periods"]["yesterday"], flash["periods"]["day"])

		# Headline fields align with canonical day period (OOO excluded, OOS kept -> 10 sellable, 20.0%)
		self.assertEqual(brief["date"], "2026-12-09")
		self.assertEqual(brief["currency"], "UGX")
		self.assertEqual(brief["rooms_total"], 13)
		self.assertEqual(brief["sellable"], 10)
		self.assertEqual(brief["available_rooms"], 10)
		self.assertEqual(brief["ooo_rooms"], 3)
		self.assertEqual(brief["os_rooms"], 1)
		self.assertEqual(brief["rooms_occupied"], 2)
		self.assertEqual(brief["occupancy_pct"], 20.0)
		self.assertEqual(brief["room_revenue_today"], 690387.0)
		self.assertEqual(brief["revenue_today"], 895472.0)
		self.assertEqual(brief["adr"], today_p["rooms"]["adr"])
		self.assertEqual(brief["revpar"], today_p["rooms"]["revpar"])
		self.assertEqual(brief["trevpar"], today_p["trevpar"])
		self.assertEqual(brief["allowances_today"], 0.0)
		self.assertEqual(brief["collections_today"], 30000.0)
		self.assertEqual(brief["collections"], today_p["collections"])
		self.assertEqual(brief["collections"]["opening_receipts"], 6677666.0)
		self.assertEqual(brief["arrivals_today"], 4)
		self.assertEqual(brief["arrivals_due"], 2)
		self.assertEqual(brief["departures_today"], 2)
		self.assertEqual(brief["departures_due"], 1)
		self.assertEqual(len(brief["open_tickets"]), 1)
		self.assertEqual(len(brief["next_7_days_availability"]), 7)
		self.assertEqual(self.availability_calls[-1], (prop, "2026-12-09", 7))

		# Yesterday section aligns with canonical closed Dec 8 period (earned not billed, allowances, outlets, collections)
		y = brief["yesterday"]
		self.assertEqual(y["date"], "2026-12-08")
		self.assertEqual(y["room_revenue"], 1105981.0)
		self.assertEqual(y["billed_room_revenue"], 1905981.0)
		self.assertEqual(y["deferral"]["closing"], 800000.0)
		self.assertEqual(y["rooms_sold"], 3)
		self.assertEqual(y["rooms_occupied"], 3)
		self.assertEqual(y["sellable"], 10)
		self.assertEqual(y["occupancy_pct"], 30.0)
		self.assertEqual(y["adr"], yest_p["rooms"]["adr"])
		self.assertEqual(y["revpar"], yest_p["rooms"]["revpar"])
		self.assertEqual(y["trevpar"], yest_p["trevpar"])
		self.assertEqual(y["total_revenue"], 1898141.0)
		self.assertEqual(y["allowances"], yest_p["allowances"])
		self.assertEqual(y["allowances_total"], -50000.0)
		self.assertEqual(y["collections"], yest_p["collections"])
		self.assertEqual(y["collections"]["total"], 877750.0)
		self.assertEqual(y["collections"]["opening_receipts"], 600000.0)
		self.assertEqual(y["rooms_by_category"], {"Complimentary": 1, "House Use": 0})
		self.assertEqual(y["night_audit"]["name"], "AUDIT-2026-12-08")
		self.assertEqual(y["agent_minutes_saved"], 42.5)
		self.assertEqual(y["exceptions"]["approvals_waived"], 1)
		self.assertNotIn("approvals_waived", brief)

		# Closed historical date query aligns identically
		brief_closed = self.api.owner_briefing(prop, "2026-12-08")
		self.assertEqual(brief_closed["periods"]["day"], yest_p)
		self.assertEqual(brief_closed["periods"]["yesterday"], dec7_p)
		self.assertEqual(brief_closed["periods"]["mtd"], mtd_8)
		self.assertEqual(brief_closed["periods"]["ytd"], ytd_8)
		self.assertEqual(brief_closed["occupancy_pct"], 30.0)
		self.assertEqual(brief_closed["room_revenue_today"], 1105981.0)

	def test_default_date_uses_business_date_and_month_fy_boundaries(self):
		prop, today_p, yest_p, mtd_9, ytd_9, *_ = self._seed_harbour_dec9()

		# Omitted date resolves to Property.business_date ("2026-12-09"), never wall clock nowdate ("2026-11-23")
		brief = self.api.owner_briefing(prop)
		self.assertEqual(brief["date"], "2026-12-09")
		self.assertEqual(brief["periods"]["day"], today_p)
		self.assertEqual(brief["periods"]["yesterday"], yest_p)
		self.assertEqual(brief["periods"]["mtd"], mtd_9)
		self.assertEqual(brief["periods"]["ytd"], ytd_9)

		# First of month reuses day period for MTD and crosses into prior month for yesterday
		self.period_calls.clear()
		nov30 = _make_period(prop, "2026-11-30", "2026-11-30", id="day", currency="UGX", open_day="2026-12-09",
		                     physical=13, ooo=3, oos=0, sold=1, occupied=1, earned=300000, billed=300000)
		dec01 = _make_period(prop, "2026-12-01", "2026-12-01", id="day", currency="UGX", open_day="2026-12-09",
		                     physical=13, ooo=3, oos=0, sold=1, occupied=1, earned=290333, billed=668194)
		ytd_01 = _make_period(prop, "2026-01-01", "2026-12-01", id="ytd", currency="UGX", open_day="2026-12-09",
		                      physical=3900, ooo=290, oos=0, sold=1100, occupied=1100, earned=390000000, billed=390377861)
		self.period_table[(prop, "2026-11-30", "2026-11-30")] = nov30
		self.period_table[(prop, "2026-12-01", "2026-12-01")] = dec01
		self.period_table[(prop, "2026-01-01", "2026-12-01")] = ytd_01
		first_day = self.api.owner_briefing(prop, "2026-12-01")
		self.assertEqual(first_day["periods"]["mtd"], {**dec01[0], "id": "mtd"})
		self.assertEqual(first_day["periods"]["yesterday"], nov30[0])
		self.assertEqual(
			[(s, e, pid) for _, s, e, pid in self.period_calls],
			[
				("2026-12-01", "2026-12-01", "day"),
				("2026-11-30", "2026-11-30", "day"),
				("2026-01-01", "2026-12-01", "ytd"),
			],
		)

		# India financial year (April 1): April 15 reuses MTD as YTD; Feb 15 starts YTD at prior April 1
		ind = "Jaipur Palace"
		self.add("Property", ind, property_name=ind, currency="INR", business_date="2026-04-15")
		self.fy_month_day[ind] = (4, 1)
		apr15 = _make_period(ind, "2026-04-15", "2026-04-15", id="day", currency="INR", open_day="2026-04-15",
		                     physical=10, ooo=0, oos=0, sold=2, occupied=2, earned=8000.0, billed=8000.0)
		apr14 = _make_period(ind, "2026-04-14", "2026-04-14", id="day", currency="INR", open_day="2026-04-15",
		                     physical=10, ooo=0, oos=0, sold=3, occupied=3, earned=12000.0, billed=12000.0)
		apr_mtd = _make_period(ind, "2026-04-01", "2026-04-15", id="mtd", currency="INR", open_day="2026-04-15",
		                       physical=150, ooo=0, oos=0, sold=40, occupied=40, earned=160000.0, billed=160000.0)
		self.period_table[(ind, "2026-04-15", "2026-04-15")] = apr15
		self.period_table[(ind, "2026-04-14", "2026-04-14")] = apr14
		self.period_table[(ind, "2026-04-01", "2026-04-15")] = apr_mtd
		self.period_calls.clear()
		apr_brief = self.api.owner_briefing(ind, "2026-04-15")
		self.assertEqual(apr_brief["periods"]["ytd"], {**apr_mtd[0], "id": "ytd"})
		self.assertEqual(apr_brief["periods"]["ytd"]["from_date"], "2026-04-01")
		self.assertEqual(len(self.period_calls), 3)

		feb15 = _make_period(ind, "2026-02-15", "2026-02-15", id="day", currency="INR", open_day="2026-04-15",
		                     physical=10, ooo=0, oos=0, sold=1, occupied=1, earned=4000.0, billed=4000.0)
		feb14 = _make_period(ind, "2026-02-14", "2026-02-14", id="day", currency="INR", open_day="2026-04-15",
		                     physical=10, ooo=0, oos=0, sold=1, occupied=1, earned=4000.0, billed=4000.0)
		feb_mtd = _make_period(ind, "2026-02-01", "2026-02-15", id="mtd", currency="INR", open_day="2026-04-15",
		                       physical=150, ooo=0, oos=0, sold=15, occupied=15, earned=60000.0, billed=60000.0)
		feb_ytd = _make_period(ind, "2025-04-01", "2026-02-15", id="ytd", currency="INR", open_day="2026-04-15",
		                       physical=3210, ooo=0, oos=0, sold=500, occupied=500, earned=2000000.0, billed=2000000.0)
		self.period_table[(ind, "2026-02-15", "2026-02-15")] = feb15
		self.period_table[(ind, "2026-02-14", "2026-02-14")] = feb14
		self.period_table[(ind, "2026-02-01", "2026-02-15")] = feb_mtd
		self.period_table[(ind, "2025-04-01", "2026-02-15")] = feb_ytd
		feb_brief = self.api.owner_briefing(ind, "2026-02-15")
		self.assertEqual(feb_brief["periods"]["ytd"]["from_date"], "2025-04-01")

	def test_currency_minor_unit_precision_and_property_isolation(self):
		# USD (2dp) and KWD (3dp) alongside UGX (0dp): exact precision, zero cross-property mixing
		self._seed_harbour_dec9()
		for prop, currency, earned, fnb, alw_rooms, alw_fnb, col_desk, col_out in (
			("Alpine USD", "USD", 300.75, 120.50, -10.10, -5.20, 200.05, 150.20),
			("Gulf KWD", "KWD", 100.375, 25.125, -1.125, -0.375, 50.125, 40.250),
		):
			self.add("Property", prop, property_name=prop, currency=currency, business_date="2026-12-09")
			self.fy_month_day[prop] = (1, 1)
			alw = {"rooms": alw_rooms, "fnb": alw_fnb, "other": 0, "unallocated": 0, "prior_day_corrections": 0}
			day = _make_period(
				prop, "2026-12-09", "2026-12-09", id="day", currency=currency, open_day="2026-12-09",
				physical=5, ooo=1, oos=1, sold=3, occupied=3, earned=earned, billed=earned,
				fnb=fnb, allowances=alw, front_desk_col=col_desk, outlet_col=col_out,
			)
			yest = _make_period(
				prop, "2026-12-08", "2026-12-08", id="day", currency=currency, open_day="2026-12-09",
				physical=5, ooo=1, oos=1, sold=3, occupied=3, earned=earned, billed=earned,
				fnb=fnb, allowances=alw, front_desk_col=col_desk, outlet_col=col_out,
			)
			mtd = _make_period(
				prop, "2026-12-01", "2026-12-09", id="mtd", currency=currency, open_day="2026-12-09",
				physical=45, ooo=9, oos=9, sold=10, occupied=10, earned=earned, billed=earned,
			)
			ytd = _make_period(
				prop, "2026-01-01", "2026-12-09", id="ytd", currency=currency, open_day="2026-12-09",
				physical=100, ooo=10, oos=10, sold=20, occupied=20, earned=earned, billed=earned,
			)
			self.period_table[(prop, "2026-12-09", "2026-12-09")] = day
			self.period_table[(prop, "2026-12-08", "2026-12-08")] = yest
			self.period_table[(prop, "2026-12-01", "2026-12-09")] = mtd
			self.period_table[(prop, "2026-01-01", "2026-12-09")] = ytd

		usd = self.api.owner_briefing("Alpine USD", "2026-12-09")
		self.assertEqual(usd["currency"], "USD")
		self.assertEqual(usd["yesterday"]["adr"], 100.25)
		self.assertEqual(usd["yesterday"]["revpar"], 75.19)
		self.assertEqual(usd["yesterday"]["allowances_total"], -15.3)
		self.assertEqual(usd["allowances_today"], -15.3)
		self.assertEqual(usd["yesterday"]["total_revenue"], 405.95)
		self.assertEqual(usd["yesterday"]["trevpar"], 101.49)
		self.assertEqual(usd["yesterday"]["collections"]["total"], 350.25)

		kwd = self.api.owner_briefing("Gulf KWD", "2026-12-09")
		self.assertEqual(kwd["currency"], "KWD")
		self.assertEqual(kwd["yesterday"]["adr"], 33.458)
		self.assertEqual(kwd["yesterday"]["revpar"], 25.094)
		self.assertEqual(kwd["yesterday"]["allowances_total"], -1.5)
		self.assertEqual(kwd["yesterday"]["total_revenue"], 124.0)
		self.assertEqual(kwd["yesterday"]["trevpar"], 31.0)
		self.assertEqual(kwd["yesterday"]["collections"]["total"], 90.375)

		ugx = self.api.owner_briefing("Harbour View", "2026-12-09")
		self.assertEqual(ugx["currency"], "UGX")
		self.assertEqual(ugx["yesterday"]["adr"], 368660.0)
		self.assertEqual(ugx["yesterday"]["revpar"], 110598.0)

	def test_zero_sellable_rooms_and_outlet_warning_propagation(self):
		prop = "Closed Wing"
		self.add("Property", prop, property_name=prop, currency="USD", business_date="2026-12-09")
		self.fy_month_day[prop] = (1, 1)
		warn = {"reason": "outlet_provider_failed", "message": "Outlet sales unavailable."}
		zero_day = _make_period(
			prop, "2026-12-09", "2026-12-09", id="day", currency="USD", open_day="2026-12-09",
			physical=5, ooo=5, oos=0, sold=0, occupied=0, earned=0.0, billed=0.0,
			outlet_warning=warn, warnings=["Outlet sales unavailable."],
		)
		zero_yest = _make_period(
			prop, "2026-12-08", "2026-12-08", id="day", currency="USD", open_day="2026-12-09",
			physical=5, ooo=5, oos=0, sold=0, occupied=0, earned=0.0, billed=0.0,
			outlet_warning=warn, warnings=["Outlet sales unavailable."],
		)
		zero_mtd = _make_period(
			prop, "2026-12-01", "2026-12-09", id="mtd", currency="USD", open_day="2026-12-09",
			physical=45, ooo=45, oos=0, sold=0, occupied=0, earned=0.0, billed=0.0,
		)
		zero_ytd = _make_period(
			prop, "2026-01-01", "2026-12-09", id="ytd", currency="USD", open_day="2026-12-09",
			physical=100, ooo=100, oos=0, sold=0, occupied=0, earned=0.0, billed=0.0,
		)
		self.period_table[(prop, "2026-12-09", "2026-12-09")] = zero_day
		self.period_table[(prop, "2026-12-08", "2026-12-08")] = zero_yest
		self.period_table[(prop, "2026-12-01", "2026-12-09")] = zero_mtd
		self.period_table[(prop, "2026-01-01", "2026-12-09")] = zero_ytd

		out = self.api.owner_briefing(prop, "2026-12-09")
		self.assertEqual(out["rooms_total"], 5)
		self.assertEqual(out["sellable"], 0)
		self.assertEqual(out["occupancy_pct"], 0.0)
		self.assertEqual(out["revpar"], 0.0)
		self.assertEqual(out["trevpar"], 0.0)
		self.assertEqual(out["outlet_warning"], warn)
		self.assertEqual(out["yesterday"]["outlet_warning"], warn)
		self.assertEqual(out["periods"]["day"]["warnings"], ["Outlet sales unavailable."])

	def test_rbac_and_property_scope_authorization(self):
		prop, *_ = self._seed_harbour_dec9()
		self.assertEqual(self.api.owner_briefing._kamra_roles, set(self.authz.ADMIN))

		for disallowed in ("Front Desk", "Finance", "Revenue Manager", "Night Auditor"):
			self.roles = [disallowed]
			with self.subTest(role=disallowed), self.assertRaises(PermissionDenied):
				self.api.owner_briefing(prop, "2026-12-09")

		for allowed in ("Hotel Admin", "System Manager", "Administrator"):
			self.roles = [allowed]
			with self.subTest(role=allowed):
				self.assertEqual(self.api.owner_briefing(prop, "2026-12-09")["date"], "2026-12-09")

		# Property-restricted Hotel Admin: allowed on assigned property, refused on another (both direct and unwrap)
		self.roles = ["Hotel Admin"]
		self.frappe.session.user = "scoped-gm@example.test"
		self.user_perms["scoped-gm@example.test"] = {"Property": [{"doc": prop}]}
		self.assertEqual(self.api.owner_briefing(prop, "2026-12-09")["date"], "2026-12-09")
		with self.assertRaises(PermissionDenied):
			self.api.owner_briefing("Other Hotel", "2026-12-09")
		with self.assertRaises(PermissionDenied):
			unwrap(self.api.owner_briefing)("Other Hotel", "2026-12-09")

		# Blank property rejected cleanly
		self.user_perms.clear()
		with self.assertRaises(ValidationError):
			self.api.owner_briefing("   ", "2026-12-09")

	def test_owner_briefing_passes_14_day_outlet_span_lineage_and_falls_back_when_unavailable(self):
		self._seed_harbour_dec9()
		prop = "Harbour View"
		self.sales_calls.clear()
		self.period_outlet_calls.clear()
		self.sales_override = {
			"outlets": [],
			"postings": ["CHECK-SPAN-DEC8"],
			"warnings": [],
			"_source": {"outlets": [], "payments_by_mode": []},
			"by_date": [
				{
					"date": "2026-12-08",
					"available": True,
					"outlets": [],
					"postings": ["CHECK-YEST"],
					"warnings": [],
					"_source": {"outlets": [], "payments_by_mode": []},
				},
				{
					"date": "2026-12-09",
					"available": True,
					"outlets": [],
					"postings": ["CHECK-TODAY"],
					"warnings": [],
					"_source": {"outlets": [], "payments_by_mode": []},
				},
			],
		}
		self.api.owner_briefing(prop, "2026-12-09")
		self.assertEqual(self.sales_calls, [(prop, "2026-11-26", "2026-12-09", True)])
		today_call = next(c for c in self.period_outlet_calls if c[1] == "2026-12-09" and c[2] == "2026-12-09")
		yest_call = next(c for c in self.period_outlet_calls if c[1] == "2026-12-08" and c[2] == "2026-12-08")
		self.assertIsNotNone(today_call[4])
		self.assertEqual(today_call[4]["postings"], ["CHECK-SPAN-DEC8", "CHECK-TODAY"])
		self.assertIsNotNone(yest_call[4])
		self.assertEqual(yest_call[4]["postings"], ["CHECK-SPAN-DEC8", "CHECK-YEST"])

		# When a daily outlet slice is unavailable, fall back to outlet_data=None (matching manager_flash)
		self.period_outlet_calls.clear()
		self.sales_override = {
			"outlets": [],
			"postings": ["CHECK-SPAN-DEC8"],
			"warnings": [],
			"_source": {"outlets": [], "payments_by_mode": []},
			"by_date": [
				{"date": "2026-12-08", "available": False, "reason": "bridge timeout", "outlets": [], "postings": []},
				{"date": "2026-12-09", "available": False, "reason": "bridge timeout", "outlets": [], "postings": []},
			],
		}
		self.api.owner_briefing(prop, "2026-12-09")
		today_fb = next(c for c in self.period_outlet_calls if c[1] == "2026-12-09" and c[2] == "2026-12-09")
		yest_fb = next(c for c in self.period_outlet_calls if c[1] == "2026-12-08" and c[2] == "2026-12-08")
		self.assertIsNone(today_fb[4])
		self.assertIsNone(yest_fb[4])


class TestKE2OwnerBriefingRealKpiComposition(RateMatrixHarness):
	"""Runs real kamra.kpi.period + kamra.room_statistics + kamra.api.owner_briefing together sitelessly."""

	modules = ("kamra.authz", "kamra.room_statistics", "kamra.kpi", "kamra.api")

	def extra_modules(self):
		self.supply_calls: list[tuple[str, str, str]] = []
		self.collection_calls: list[tuple[str, str, str]] = []
		self.revenue_calls: list[tuple[str, str, str]] = []
		self.user_perms: dict[str, dict] = {}
		self.cross_day_folio_fnb: dict[str, list[tuple[str, float]]] = {}
		self.dec8_postings: list[str] = []

		def fake_supply(prop, start, end):
			s, e = str(getdate(start)), str(getdate(end))
			self.supply_calls.append((prop, s, e))
			days = (getdate(e) - getdate(s)).days + 1
			return {
				"physical": 13 * days,
				"ooo": 3 * days,
				"oos": 1 * days,
				"sellable": 10 * days,
				"usali": 13 * days,
				"history_complete": True,
				"days": [],
			}

		def fake_room_revenue(prop, start, end, exclude_source_refs=(), audit_origin=False):
			s, e = str(getdate(start)), str(getdate(end))
			self.revenue_calls.append((prop, s, e))
			if s == e == "2026-12-08":
				return {
					"categories": [("Standard", 3, 1105981.0)],
					"earned": 1105981.0,
					"billed": 1905981.0,
					"deferral": {"opening": 0.0, "billed_ahead": 800000.0, "released": 0.0, "closing": 800000.0},
				}
			return {
				"categories": [("Standard", 2, 690387.0)],
				"earned": 690387.0,
				"billed": 290387.0,
				"deferral": {"opening": 800000.0, "billed_ahead": 0.0, "released": 400000.0, "closing": 400000.0},
			}

		def fake_outlet_sales(prop, start, end, *, by_date=False, reader=None, include_source=False):
			s, e = str(getdate(start)), str(getdate(end))

			def _day_snapshot(day_key):
				if day_key == "2026-12-08":
					outlets = [
						{
							"outlet": "Main Grill",
							"food": 498939.0,
							"non_alcoholic_beverage": 305085.0,
							"alcohol": 38136.0,
							"other": 0.0,
							"unclassified": 0.0,
							"bills": 27,
							"covers": 27,
							"average_check": 31191.0,
							"item_discount": 60250.0,
							"order_discount": 30000.0,
							"net": 842160.0,
							"tax": 151590.0,
							"gross": 993750.0,
							"tenders": [
								{"mode": "Cash", "class": "cash", "amount": 677750.0, "txns": 18},
								{"mode": "Room Charge", "class": "room_charge", "amount": 60000.0, "txns": 3},
								{"mode": "Direct Bill", "class": "direct_bill", "amount": 256000.0, "txns": 6},
							],
						}
					]
					postings = list(self.dec8_postings)
				else:
					outlets = []
					postings = []
				return {
					"date": day_key,
					"available": True,
					"outlets": outlets,
					"postings": postings,
					"warnings": [],
					"_source": {"outlets": outlets, "payments_by_mode": []},
				}

			includes_dec8 = s <= "2026-12-08" <= e
			dec8_snap = _day_snapshot("2026-12-08") if includes_dec8 else _day_snapshot("2026-12-09")
			result = {
				"outlets": dec8_snap["outlets"] if includes_dec8 else [],
				"postings": list(self.dec8_postings) if includes_dec8 else [],
				"warnings": [],
				"_source": {"outlets": dec8_snap["outlets"] if includes_dec8 else [], "payments_by_mode": []},
			}
			if by_date:
				rows = []
				cur = getdate(s)
				last = getdate(e)
				while cur <= last:
					rows.append(_day_snapshot(str(cur)))
					cur = cur + datetime.timedelta(days=1)
				result["by_date"] = rows
			return result

		def fake_department_tree(prop, start, end, refs, room, outlets, banquets, places):
			s, e = str(getdate(start)), str(getdate(end))
			excluded = set(refs or ())
			folio_fnb = sum(
				amt
				for day_key, lines in self.cross_day_folio_fnb.items()
				if s <= day_key <= e
				for ref, amt in lines
				if ref not in excluded
			)
			fnb_net = sum(o["net"] for o in outlets) + folio_fnb
			fnb_tax = sum(o["tax"] for o in outlets)
			tree = [
				{"name": "Rooms", "net": room["room_revenue"], "tax": 0.0, "gross": room["room_revenue"], "children": []},
				{"name": "Food & Beverage", "net": fnb_net, "tax": fnb_tax, "gross": fnb_net + fnb_tax, "children": []},
				{"name": "Banquets & Catering", "net": 0.0, "tax": 0.0, "gross": 0.0, "children": []},
				{"name": "Other Operated Departments", "net": 0.0, "tax": 0.0, "gross": 0.0, "children": []},
			]
			alw_rooms = -50000.0 if s == e == "2026-12-08" else 0.0
			bridge = {
				"allowance_breakdown": {
					"rooms": alw_rooms,
					"fnb": 0.0,
					"other": 0.0,
					"unallocated": 0.0,
					"prior_day_corrections": 0.0,
				},
				"warnings": [],
			}
			return tree, bridge

		def fake_collections(prop, start, end, outlet_payments=None, *, transfer_details=None):
			s, e = str(getdate(start)), str(getdate(end))
			self.collection_calls.append((prop, s, e))
			if s == e == "2026-12-08":
				return {
					"front_desk": 200000.0,
					"outlets": 677750.0,
					"total": 877750.0,
					"opening_receipts": 6677666.0,
					"transfers": [{"mode": "Direct Bill", "amount": 256000.0}],
					"warnings": [],
				}
			return {
				"front_desk": 0.0,
				"outlets": 30000.0,
				"total": 30000.0,
				"opening_receipts": 0.0,
				"transfers": [],
				"warnings": [],
			}

		return {
			**_user_permission_stubs(self.user_perms),
			"kamra.ownership": _stub(
				"kamra.ownership",
				local_only=lambda guard: (lambda fn: fn),
				require_local_fiscal=lambda: None,
				require_local_tax=lambda: None,
			),
			"kamra.labels": _stub(
				"kamra.labels",
				meal_plan_label=lambda code, prop=None: code,
				room_type_label=lambda rt, prop=None: rt,
			),
			"kamra.install": _stub("kamra.install", AGENT_EMAIL="agent@example.test"),
			"kamra.revenue_basis": _stub(
				"kamra.revenue_basis",
				ROOM_REVENUE_TYPES=("Room", "Rate Adjustment"),
				room_revenue=fake_room_revenue,
			),
			"kamra.room_supply": _stub("kamra.room_supply", supply=fake_supply),
			"kamra.outlet_sales": _stub("kamra.outlet_sales", sales=fake_outlet_sales),
			"kamra.outlet_checks": _stub(
				"kamra.outlet_checks",
				outlet_revenue_summary=lambda *a, **kw: {"outlets": [], "payments_by_mode": []},
				outlet_warning=lambda reason: {"reason": reason},
			),
			"kamra.erp_books": _stub("kamra.erp_books", erp_pos_url=lambda: "/pos"),
			"kamra.audit_report": _stub(
				"kamra.audit_report",
				_department_tree=fake_department_tree,
				_banquets=lambda *a: [],
				_local_outlets=lambda *a: {"outlets": [], "payments_by_mode": []},
				_outlet_data=lambda *a: {"outlets": [], "payments_by_mode": []},
			),
			"kamra.collection_basis": _stub("kamra.collection_basis", collections=fake_collections),
			"kamra.settings": _stub(
				"kamra.settings",
				SETTINGS={
					"rate_categories": (None, SimpleNamespace(default="Standard\nComplimentary: sign-off, no ADR\nHouse Use: sign-off, no ADR")),
					"rate_category_approvers": (None, SimpleNamespace(default="Hotel Admin\nFinance")),
				},
				get_setting=lambda prop, key, default=None: default,
				parse_list=lambda raw: [line.strip() for line in str(raw or "").splitlines() if line.strip()],
			),
			"kamra.ledger": _stub(
				"kamra.ledger",
				_currency_places=lambda prop: _minor_unit(self.docs[("Property", prop)]["currency"]),
				_money=lambda v: Decimal(str(v or 0)),
				_round_currency=_round_currency,
			),
			"kamra.pricing": _stub(
				"kamra.pricing",
				_minor_unit=_minor_unit,
				property_currency=lambda prop: self.docs[("Property", prop)]["currency"],
			),
			"kamra.localization": _stub(
				"kamra.localization",
				pack_for=lambda prop: SimpleNamespace(FINANCIAL_YEAR_START=(1, 1)),
				financial_year_start=lambda pack, d: datetime.date(getdate(d).year, 1, 1),
				default_currency=lambda pack: "UGX",
				setting_default=lambda prop, key: None,
			),
			"kamra.reports": _stub(
				"kamra.reports",
				_projected_room_revenue=lambda prop, d, sellable: {
					"projected_room_revenue": 690387.0,
					"projected_adr": 345194.0,
					"projected_revpar": 69039.0,
				},
			),
			"kamra.dashboards": _stub(
				"kamra.dashboards",
				owner_exceptions=lambda prop, day: {
					"business_date": str(day),
					"approvals_waived": 0,
					"approvals_waived_amount_home": 0.0,
					"fixed_rate_variance_count": 0,
					"fixed_rate_variance_home": 0.0,
				},
			),
			"kamra.movements": _stub(
				"kamra.movements",
				departure_counts=lambda prop, s, e: {
					"departures": 0,
					"departures_overdue": 0,
					"checked_out": 0,
				},
			),
		}

	def setUp(self):
		super().setUp()
		self.roles = ["Hotel Admin"]
		self.frappe.conf = {}
		self.add("Property", "Real KPI Hotel", property_name="Real KPI Hotel", currency="UGX", business_date="2026-12-09")

		def db_sql(query, params=None, **kwargs):
			if "tabReservation" in query:
				return [("101", None, "Standard"), ("102", None, "Standard")]
			return [(0,)]

		self.frappe.db.sql = db_sql
		self.frappe.db.count = lambda doctype, filters=None: 0
		self.api.availability_calendar = lambda prop, start_date=None, days=14: {"room_types": []}

	def test_owner_briefing_composes_real_kpi_period_supply_revenue_and_collections(self):
		prop = "Real KPI Hotel"
		canon_today = self.kpi.period(prop, "2026-12-09", "2026-12-09", id="day")
		canon_yest = self.kpi.period(prop, "2026-12-08", "2026-12-08", id="day")
		canon_mtd = self.kpi.period(prop, "2026-12-01", "2026-12-09", id="mtd")
		canon_ytd = self.kpi.period(prop, "2026-01-01", "2026-12-09", id="ytd")
		self.supply_calls.clear()
		self.collection_calls.clear()
		self.revenue_calls.clear()

		brief = self.api.owner_briefing(prop, "2026-12-09")

		# Real kpi.period delegated through room_supply, revenue_basis and collection_basis
		self.assertIn((prop, "2026-12-09", "2026-12-09"), self.supply_calls)
		self.assertIn((prop, "2026-12-08", "2026-12-08"), self.supply_calls)
		self.assertIn((prop, "2026-12-08", "2026-12-08"), self.revenue_calls)
		self.assertIn((prop, "2026-12-08", "2026-12-08"), self.collection_calls)

		self.assertEqual(brief["periods"]["day"], canon_today)
		self.assertEqual(brief["periods"]["today"], canon_today)
		self.assertEqual(brief["periods"]["yesterday"], canon_yest)
		self.assertEqual(brief["periods"]["mtd"], canon_mtd)
		self.assertEqual(brief["periods"]["ytd"], canon_ytd)

		# 2 occupied / 10 sellable (OOO excluded, OOS kept) = 20.0%
		self.assertEqual(brief["rooms_total"], 13)
		self.assertEqual(brief["sellable"], 10)
		self.assertEqual(brief["occupancy_pct"], 20.0)
		# Yesterday earned = 1,105,981 (+800k deferred), Grill 842,160, allowance -50k -> total 1,898,141
		self.assertEqual(brief["yesterday"]["room_revenue"], 1105981.0)
		self.assertEqual(brief["yesterday"]["billed_room_revenue"], 1905981.0)
		self.assertEqual(brief["yesterday"]["deferral"]["closing"], 800000.0)
		self.assertEqual(brief["yesterday"]["total_revenue"], 1898141.0)
		self.assertEqual(brief["yesterday"]["adr"], 368660.0)
		self.assertEqual(brief["yesterday"]["revpar"], 110598.0)
		self.assertEqual(brief["yesterday"]["trevpar"], 189814.0)
		self.assertEqual(brief["yesterday"]["collections"]["total"], 877750.0)
		self.assertEqual(brief["yesterday"]["collections"]["opening_receipts"], 6677666.0)

	def test_cross_day_outlet_room_charge_excluded_from_today_via_14_day_span_lineage(self):
		"""A Dec 8 Grill bill (CHECK-X) room-charged on Dec 9 must not double-count into today's F&B."""
		prop = "Real KPI Hotel"
		self.dec8_postings = ["CHECK-X"]
		self.cross_day_folio_fnb = {"2026-12-09": [("CHECK-X", 100000.0)]}

		brief = self.api.owner_briefing(prop, "2026-12-09")
		today_fnb = next(d for d in brief["periods"]["today"]["departments"] if d["key"] == "fnb")
		self.assertEqual(today_fnb["net"], 0.0)
		self.assertEqual(brief["revenue_today"], 690387.0)
		self.assertEqual(brief["trevpar"], 69039.0)
