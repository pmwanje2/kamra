"""Contract tests at the ERP revenue-summary boundary."""

import csv
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from kamra.outlet_sales import sales

DAY = "2026-12-08"
END = "2026-12-09"
GOLD = json.loads((Path(__file__).parent / "fixtures/december_revenue_golden.json").read_text())[
	"properties"
][0]["outlets"][0]


def report():
	row = {
		key: GOLD[key]
		for key in (
			"food",
			"non_alcoholic_beverage",
			"alcohol",
			"other",
			"unclassified",
			"bills",
			"covers",
			"item_discount",
			"order_discount",
			"tax",
		)
	}
	row.update(
		outlet="GRILL",
		name=GOLD["outlet"],
		total=GOLD["net"],
		gross_total=GOLD["gross"],
		beverage=row["alcohol"] + row["non_alcoholic_beverage"],
	)
	return {
		"outlets": [row],
		"folio_source_refs": ["ROOM-60K"],
		"payments_by_mode": [
			dict(
				outlet="GRILL",
				outlet_name="Main Grill",
				mode=t["mode"],
				txns=t["txns"],
				amount=t["amount"],
				is_direct_bill=t["class"] == "direct_bill",
				is_room_charge=t["class"] == "room_charge",
			)
			for t in GOLD["tenders"]
		],
	}


class TestOutletSales(TestCase):
	def setUp(self):
		self.enterContext(patch("kamra.outlet_checks._places", return_value=0))
		self.provider = self.enterContext(patch("kamra.erp_bridge.bridge_call"))

	def test_golden(self):
		self.provider.return_value = report()
		(row,) = sales("Hotel", DAY, DAY)["outlets"]
		for key in GOLD.keys() - {"date"}:
			self.assertEqual(row[key], GOLD[key], key)
		self.assertEqual(row["unreconciled_balance"], 0)
		self.assertEqual(row["average_check_per_cover"], 31191)

	def test_unnamed_outlet_displays_provider_label_or_id(self):
		for provider_label in ("Bar", "B1"):
			with self.subTest(provider_label=provider_label):
				payload = report()
				raw = payload["outlets"][0]
				raw.pop("name")
				raw.update(outlet=provider_label, outlet_id="B1")
				payload["payments_by_mode"] = []
				self.provider.return_value = payload
				(row,) = sales("Hotel", DAY, DAY)["outlets"]
				self.assertEqual(row["outlet_id"], "B1")
				self.assertEqual(row["outlet"], provider_label)

	def test_daily_nameless_aggregate_reconciles_like_the_range(self):
		tender = dict(mode="Card", amount=77, txns=1)
		for name in ({}, {"name": ""}):
			for identity in ({"outlet": "B1"}, {"outlet": "B1", "outlet_id": "B1"}):
				with self.subTest(name=name, identity=identity):
					raw = dict(outlet="B1", outlet_id="B1", food=77, beverage=0, bills=1, total=77, **name)
					receipt = dict(
						identity, outlet_name="Bar", is_room_charge=False, is_direct_bill=False, **tender
					)
					day = {"outlets": [raw], "payments_by_mode": [receipt]}
					self.provider.return_value = dict(day, by_date={DAY: day})
					(expected,) = sales("Hotel", DAY, DAY)["outlets"]
					self.assertEqual(expected["tenders"], [dict(tender, **{"class": "card"})])
					self.assertEqual((expected["outlet"], expected["unreconciled_balance"]), ("B1", 0))
					result = sales("Hotel", DAY, DAY, by_date=True)
					for snapshot in (result["by_date"][0], result):
						(row,) = snapshot["outlets"]
						self.assertEqual(row["tenders"], expected["tenders"])
						self.assertEqual((row["outlet"], row["unreconciled_balance"]), ("B1", 0))

	def test_native_day_preserves_nameless_legacy_provider_label(self):
		row = dict(
			outlet="Terminal 1", outlet_id="B1", legacy_outlet=True, food=77, beverage=0, bills=1, total=77
		)
		card = dict(
			outlet="Terminal 1", mode="Card", amount=77, txns=1, is_room_charge=False, is_direct_bill=False
		)
		day = {"outlets": [row], "payments_by_mode": [card]}
		self.provider.return_value = dict(day, by_date={DAY: day})
		(expected,) = sales("Hotel", DAY, DAY)["outlets"]
		self.assertEqual([t["amount"] for t in expected["tenders"]], [77])
		self.assertEqual(expected["unreconciled_balance"], 0)
		(daily,) = sales("Hotel", DAY, DAY, by_date=True)["by_date"][0]["outlets"]
		self.assertEqual(daily, expected)

	def test_flat_dated_single_identifier_row_matches_range(self):
		for identifier in ("outlet", "outlet_id", "pos_profile"):
			with self.subTest(identifier=identifier):
				row = {identifier: "B1", "food": 77, "beverage": 0, "bills": 1, "total": 77}
				self.provider.return_value = {"outlets": [row], "by_date": [dict(row, date=DAY)]}
				(expected,) = sales("Hotel", DAY, DAY)["outlets"]
				self.assertEqual((expected["outlet"], expected["gross"]), ("B1", 77))
				(day,) = sales("Hotel", DAY, DAY, by_date=True)["by_date"]
				self.assertTrue(day["available"], day.get("reason"))
				self.assertEqual(day["outlets"], [expected])

	def test_reconciliation_warnings_in_every_backend_language(self):
		warnings = (
			"Receipt matches multiple outlets. The receipt is included, but the category total is partial.",
			"Some tenders could not be assigned to a single outlet. They are included in the report total.",
		)
		for path in (Path(__file__).resolve().parents[1] / "translations").glob("*.csv"):
			with path.open(encoding="utf-8", newline="") as stream:
				messages = {row[0]: row[1] for row in csv.reader(stream)}
			for warning in warnings:
				with self.subTest(locale=path.stem, warning=warning):
					self.assertTrue(messages.get(warning))
					self.assertNotEqual(messages[warning], warning)

	def test_aliases_and_partial_settlement(self):
		payload = report()
		row = payload["outlets"][0]
		row.update(covers=0, unclassified=125, unreconciled_balance=125)
		row["total"] += 125
		row["gross_total"] += 125
		self.provider.return_value = payload
		singular = sales("Hotel", DAY, DAY)["outlets"][0]
		for key in ("item_discount", "order_discount"):
			row[key + "s"] = row.pop(key)
		self.assertEqual(sales("Hotel", DAY, DAY)["outlets"][0], singular)
		self.assertEqual(singular["unclassified"], 125)
		self.assertIsNone(singular["average_check_per_cover"])
		self.assertEqual(
			sum(t["amount"] for t in singular["tenders"]) + singular["unreconciled_balance"],
			singular["gross"],
		)

	def test_native_and_legacy_split(self):
		empty = {"outlets": []}
		for native in (True, False):
			with self.subTest(native=native):
				payload = report()
				payload["folio_source_refs"] *= 2
				if native:
					payload["by_date"] = [dict(date=DAY, **report()), dict(date=END, **empty)]
				self.provider.side_effect = [payload, dict(report(), folio_source_refs=["DAY-REF"]), empty]
				self.provider.reset_mock()
				result = sales("Hotel", DAY, END, by_date=True)
				self.assertEqual(self.provider.call_count, 1 if native else 3)
				self.assertEqual(result["postings"], ["ROOM-60K"])
				days = result["by_date"]
				self.assertEqual([d["date"] for d in days], [DAY, END])
				for key in (
					"food",
					"non_alcoholic_beverage",
					"alcohol",
					"other",
					"unclassified",
					"item_discount",
					"order_discount",
					"net",
					"tax",
					"gross",
				):
					self.assertEqual(sum(d["totals"][key] for d in days), result["totals"][key])
				self.assertEqual(days[0]["tenders"], result["tenders"])
				self.assertEqual(days[1]["tenders"], [])

	def test_flat_native_rows_and_changed_range(self):
		payload = report()
		day = dict(GOLD)
		day["food"] += 1
		day["net"] += 1
		day["gross"] += 1
		day["unreconciled_balance"] = 1
		payload["by_date"] = [day]
		self.provider.return_value = payload
		result = sales("Hotel", DAY, END, by_date=True)
		self.provider.assert_called_once()
		self.assertEqual(result["totals"]["gross"], day["gross"])
		self.assertEqual(result["tenders"], GOLD["tenders"])
		self.assertTrue(result["warnings"])

	def test_tender_classes(self):
		payload = report()
		base = payload["payments_by_mode"][0]
		for mode in ("Mobile Money", "Card", "Package Allowance", "Voucher"):
			payload["payments_by_mode"].append(dict(base, mode=mode))
		self.provider.return_value = payload
		result = sales("Hotel", DAY, DAY)
		self.assertEqual(
			{row["class"] for row in result["tenders"]},
			{"cash", "card", "mobile_money", "room_charge", "direct_bill", "package_allowance", "other"},
		)

	def test_partial_failure(self):
		self.provider.side_effect = [report(), {"outlets": []}, ValueError("POS offline"), report()]
		result = sales("Hotel", "2026-12-07", END, by_date=True)
		self.assertEqual([d["available"] for d in result["by_date"]], [True, False, True])
		self.assertIn("Outlet sales unavailable: POS offline", result["by_date"][1]["warnings"])
		self.assertEqual(result["by_date"][2]["totals"]["gross"], GOLD["gross"])

	def test_fallback_limit(self):
		self.provider.return_value = {"outlets": []}
		result = sales("Hotel", "2026-11-30", "2026-12-31", by_date=True)
		self.assertEqual(self.provider.call_count, 32)
		self.assertEqual(len(result["by_date"]), 31)
		self.assertTrue(result["warnings"])

	def test_omitted_balance_is_derived_from_tenders(self):
		payload = report()
		payload["payments_by_mode"].pop()
		self.provider.return_value = payload
		result = sales("Hotel", DAY, DAY)
		(row,) = result["outlets"]
		self.assertEqual(row["unreconciled_balance"], 256000)
		self.assertEqual(sum(t["amount"] for t in row["tenders"]) + row["unreconciled_balance"], row["gross"])

	def test_explicit_mismatched_balance_warns_without_hiding_sales(self):
		payload = report()
		payload["outlets"][0]["unreconciled_balance"] = 123
		self.provider.return_value = payload
		result = sales("Hotel", DAY, DAY, by_date=True)
		(day,) = result["by_date"]
		self.assertTrue(day["available"])
		self.assertEqual(day["outlets"][0]["unreconciled_balance"], 123)
		for warnings in (result["warnings"], day["warnings"]):
			self.assertTrue(any("GRILL" in warning and "balance" in warning.lower() for warning in warnings))

	def test_unavailable_legacy_day_keeps_range_gross(self):
		self.provider.side_effect = [
			report(),
			{"available": False, "reason": "offline", "outlets": []},
			{"outlets": []},
		]
		result = sales("Hotel", DAY, END, by_date=True)
		failed, empty = result["by_date"]
		self.assertFalse(failed["available"])
		self.assertEqual(failed["reason"], "offline")
		self.assertIn("Outlet sales unavailable: offline", failed["warnings"])
		self.assertTrue(empty["available"])
		self.assertEqual(result["totals"]["gross"], GOLD["gross"])

	def test_partial_daily_coverage_reconciles(self):
		full = report()
		full["outlets"].append(dict(full["outlets"][0], outlet="TERRACE", name="Terrace"))
		full["payments_by_mode"] += [
			dict(p, outlet="TERRACE", outlet_name="Terrace") for p in full["payments_by_mode"]
		]
		self.provider.side_effect = [full, report(), ValueError("offline")]
		result = sales("Hotel", DAY, END, by_date=True)
		self.assertEqual(result["totals"]["gross"], 1987500)
		self.assertEqual(result["covered_totals"]["gross"], 993750)
		self.assertEqual(result["unattributed_gap"]["gross"], 993750)
		for key, amount in result["totals"].items():
			self.assertEqual(amount, result["covered_totals"][key] + result["unattributed_gap"][key])
		self.assertEqual(result["by_date"][1]["outlets"], [])

	def test_recovered_daily_tax_accounts(self):
		day = report()
		vat = dict(account="Output VAT", description="VAT", taxable_net=GOLD["net"], tax_amount=GOLD["tax"])
		day["taxes_by_account"] = [vat]
		self.provider.side_effect = [ValueError("range unavailable"), day, day]
		result = sales("Hotel", DAY, END, by_date=True)
		self.assertEqual(result["totals"]["tax"], 2 * GOLD["tax"])
		self.assertEqual(
			result["taxes"], [dict(vat, taxable_net=2 * GOLD["net"], tax_amount=2 * GOLD["tax"])]
		)

	def test_legacy_label_and_profile_id_keep_separate_sales_tenders(self):
		outlets, payments = [], []
		for identity, name, amount in (
			({"outlet": "Bar"}, "Bar", 77),
			({"outlet": "Kitchen", "outlet_id": "Bar"}, "Cafe", 99),
			({"outlet": "Spa", "outlet_id": "S3"}, "Spa", 50),
		):
			outlets.append(dict(identity, name=name, food=amount, beverage=0, bills=1, total=amount))
			payments.append(
				dict(
					identity,
					outlet_name=name,
					mode="Card",
					amount=amount,
					txns=1,
					is_room_charge=False,
					is_direct_bill=False,
				)
			)
		nested = [dict(row, tenders=[dict(mode="Card", amount=row["total"], txns=1)]) for row in outlets]
		for receipts in (payments, list(reversed(payments))):
			for source in ("range", "daily", "nested daily"):
				with self.subTest(first=receipts[0]["outlet"], source=source):
					payload = {"outlets": outlets, "payments_by_mode": receipts}
					if source == "nested daily":
						payload["by_date"] = {DAY: {"outlets": nested}}
					self.provider.return_value = payload
					result = sales("Hotel", DAY, DAY, by_date=source != "range")
					for snapshot in [result, *result.get("by_date", [])]:
						(card,) = snapshot["tenders"]
						self.assertEqual((card["amount"], card["txns"]), (226, 3))
						self.assertEqual(
							{
								row["outlet"]: [(t["amount"], t["txns"]) for t in row["tenders"]]
								for row in snapshot["outlets"]
							},
							{"Bar": [(77, 1)], "Cafe": [(99, 1)], "Spa": [(50, 1)]},
						)

	def test_saved_period_outlet_rows_preserve_legacy_identity(self):
		expected = json.loads((Path(__file__).parent / "fixtures/shared_outlet_sales.json").read_text())
		outlets, payments = [], []
		for row in expected:
			identity = (
				{"outlet": "Bar"} if row["outlet"] == "Bar" else {"outlet": "Kitchen", "outlet_id": "Bar"}
			)
			outlets.append(
				dict(
					identity,
					name=row["outlet"],
					food=row["net"],
					beverage=0,
					total=row["net"],
					bills=1,
					covers=1,
				)
			)
			payments.append(
				dict(
					identity,
					outlet_name=row["outlet"],
					mode="Card",
					amount=row["net"],
					txns=1,
					is_room_charge=False,
					is_direct_bill=False,
				)
			)
		self.provider.return_value = dict(outlets=outlets, payments_by_mode=payments)
		fields = set(expected[0]) | {"outlet_key"}
		for split in (False, True):
			report = sales("Hotel", DAY, DAY, by_date=split)
			for snapshot in [report, *report.get("by_date", [])]:
				with self.subTest(split=split, date=snapshot.get("date")):
					self.assertEqual(
						[{k: v for k, v in r.items() if k in fields} for r in snapshot["outlets"]], expected
					)

	def test_roll_up_combines_receipt_confirmed_and_declared_profile(self):
		def report_for(amount, bills, *, declared):
			row = dict(outlet="B1", name="Bar", food=amount, beverage=0, bills=bills, total=amount)
			if declared:
				row["outlet_id"] = "B1"
			payment = dict(
				outlet="Terminal",
				outlet_name="Bar",
				outlet_id="B1",
				mode="Card",
				amount=amount,
				txns=bills,
				is_room_charge=False,
				is_direct_bill=False,
			)
			return dict(outlets=[row], payments_by_mode=[payment])

		first = report_for(40, 1, declared=False)
		second = report_for(37, 1, declared=True)
		for native in (False, True):
			with self.subTest(native=native):
				full = report_for(77, 2, declared=True)
				if native:
					full["by_date"] = {DAY: first, END: second}
				self.provider.side_effect = [full, first, second]
				result = sales("Hotel", DAY, END, by_date=True)
				self.assertEqual(
					[(r["outlet_id"], r["outlet"], r["net"], r["bills"]) for r in result["outlets"]],
					[("B1", "Bar", 77, 2)],
				)
				(card,) = result["outlets"][0]["tenders"]
				self.assertEqual((card["amount"], card["txns"]), (77, 2))
				self.assertEqual(result["warnings"], [])

	def test_span_links_day_without_profile_evidence_to_declared_profile(self):
		for reverse in (False, True):
			with self.subTest(reverse=reverse):
				days = []
				for amount, explicit in [(40, False), (37, True)]:
					identity = {"outlet": "B1"}
					if explicit:
						identity["outlet_id"] = "B1"
					days.append(
						dict(
							outlets=[
								dict(identity, name="Bar", total=amount, food=amount, beverage=0, bills=1)
							],
							payments_by_mode=[
								dict(
									identity,
									outlet_name="Bar",
									amount=amount,
									mode="Card",
									txns=1,
									is_room_charge=False,
									is_direct_bill=False,
								)
							],
						)
					)
				if reverse:
					days.reverse()
				full = dict(
					outlets=[
						dict(outlet="B1", outlet_id="B1", name="Bar", total=77, food=77, beverage=0, bills=2)
					],
					payments_by_mode=[p for day in days for p in day["payments_by_mode"]],
				)
				self.provider.side_effect = [full, *days]
				result = sales("Hotel", DAY, END, by_date=True)
				self.assertEqual(
					[(r["outlet"], r["outlet_id"], r["net"], r["bills"]) for r in result["outlets"]],
					[("Bar", "B1", 77, 2)],
				)
				(card,) = result["outlets"][0]["tenders"]
				self.assertEqual((card["amount"], card["txns"]), (77, 2))

	def test_roll_up_legacy_label_to_later_profile(self):
		def outlet(amount, **identity):
			return dict(outlet="Bar", name="Bar", food=amount, beverage=0, total=amount, bills=1, **identity)

		legacy = outlet(40)
		profile = outlet(37, outlet_id="B1")
		for first, second in ((legacy, profile), (profile, legacy)):
			with self.subTest(first=first["total"]):
				self.provider.return_value = dict(
					outlets=[outlet(77, outlet_id="B1")],
					by_date={DAY: {"outlets": [first]}, END: {"outlets": [second]}},
				)
				result = sales("Hotel", DAY, END, by_date=True)
				self.assertEqual(
					[(r["outlet_id"], r["outlet"], r["net"]) for r in result["outlets"]],
					[("B1", "Bar", 77)],
				)

	def test_roll_up_preserves_same_day_legacy_outlets_matching_one_profile(self):
		def outlet(label, amount, bills=1, **identity):
			return dict(
				outlet=label, name="Bar", food=amount, beverage=0, total=amount, bills=bills, **identity
			)

		def breakdown(report):
			return sorted(
				(bool(r.get("legacy_outlet")), r["outlet_id"], r["outlet"], r["net"], r["bills"])
				for r in report["outlets"]
			)

		profile_day = [outlet("Lobby", 10, outlet_id="B1")]
		legacy_day = [outlet("Lobby", 20), outlet("B1", 30)]
		for rows in (legacy_day, list(reversed(legacy_day))):
			for first, second in ((profile_day, rows), (rows, profile_day)):
				with self.subTest(first=first, second=second):
					self.provider.return_value = dict(
						outlets=[outlet("Lobby", 30, 2, outlet_id="B1"), outlet("B1", 30)],
						by_date={DAY: {"outlets": first}, END: {"outlets": second}},
					)
					full = sales("Hotel", DAY, END)
					self.assertEqual(
						breakdown(full), [(False, "B1", "Bar", 30, 2), (True, "B1", "Bar", 30, 1)]
					)
					daily = sales("Hotel", DAY, END, by_date=True)
					self.assertEqual(breakdown(daily), breakdown(full))
					self.assertEqual(daily["totals"], full["totals"])

	def test_saved_summary_tenders_share_the_matched_outlets_legacy_flag(self):
		from kamra.outlet_checks import normalize_erp_outlet_summary

		outlets = [
			dict(outlet="Bar", name="Bar", food=77, beverage=0, total=77, bills=1),
			dict(outlet="Kitchen", name="Cafe", outlet_id="Bar", food=99, beverage=0, total=99, bills=1),
		]
		payments = [
			dict(
				outlet=r["outlet"],
				outlet_name=r["name"],
				mode="Card",
				amount=r["total"],
				txns=1,
				is_room_charge=False,
				is_direct_bill=False,
			)
			for r in outlets
		]
		saved = normalize_erp_outlet_summary(dict(outlets=outlets, payments_by_mode=payments), 2)
		for row in saved["outlets"] + saved["payments_by_mode"]:
			self.assertNotIn("outlet_key", row)

		def identity(row):
			return row["outlet"], bool(row.get("legacy_outlet"))

		self.assertEqual(
			{
				r["name"]: [p["amount"] for p in saved["payments_by_mode"] if identity(p) == identity(r)]
				for r in saved["outlets"]
			},
			{"Bar": [77], "Cafe": [99]},
		)

	def test_unassigned_tender_warning_is_translated(self):
		message = (
			"Some tenders could not be assigned to a single outlet. They are included in the report total."
		)
		payload = report()
		payload["payments_by_mode"] = [
			dict(payload["payments_by_mode"][0], outlet="UNKNOWN", outlet_name="Unknown")
		]
		self.provider.return_value = payload
		with patch("frappe._", side_effect=lambda text: "translated warning" if text == message else text):
			result = sales("Hotel", DAY, DAY)
		with self.subTest(check="warning"):
			self.assertIn("translated warning", result["warnings"])
		with self.subTest(check="catalog"):
			with (Path(__file__).resolve().parents[1] / "translations/fr.csv").open(
				newline="", encoding="utf-8"
			) as file:
				catalog = {row[0]: row[1] for row in csv.reader(file)}
			self.assertTrue(catalog.get(message))
			self.assertNotEqual(catalog[message], message)

	def test_sales_omits_internal_outlet_key(self):
		self.provider.return_value = report()
		for by_date in (False, True):
			result = sales("Hotel", DAY, DAY, by_date=by_date)
			for snapshot in [result, *result.get("by_date", [])]:
				with self.subTest(by_date=by_date, date=snapshot.get("date")):
					(row,) = snapshot["outlets"]
					self.assertEqual((row["outlet_id"], row["outlet"]), ("GRILL", GOLD["outlet"]))
					self.assertNotIn("outlet_key", row)

	def test_roll_up_distinguishes_provider_ids_with_same_display_name(self):
		day = report()
		day["outlets"].append(dict(day["outlets"][0], outlet="GRILL-2"))
		day["payments_by_mode"] += [dict(p, outlet="GRILL-2") for p in day["payments_by_mode"]]
		self.provider.side_effect = [day, day, {"outlets": []}]
		result = sales("Hotel", DAY, END, by_date=True)
		for rows in (result["outlets"], result["by_date"][0]["outlets"]):
			self.assertEqual(len(rows), 2)
			self.assertEqual({r["outlet_id"] for r in rows}, {"GRILL", "GRILL-2"})
			self.assertEqual({r["outlet"] for r in rows}, {GOLD["outlet"]})
			for row in rows:
				self.assertEqual(row["tenders"], GOLD["tenders"])

	def test_serialized_legacy_daily_row_keeps_provider_label(self):
		payload = report()
		payload["by_date"] = [dict(GOLD, outlet_id="GRILL", legacy_outlet=True)]
		self.provider.return_value = payload
		result = sales("Hotel", DAY, END, by_date=True)
		for snapshot in (result, result["by_date"][0]):
			(row,) = snapshot["outlets"]
			self.assertEqual(
				(row["outlet_id"], row["outlet"], row.get("legacy_outlet")), ("GRILL", GOLD["outlet"], True)
			)
			self.assertEqual(row["tenders"], GOLD["tenders"])

	def test_native_rows_with_explicit_ids_keep_their_own_tenders(self):
		payload = report()
		payload["by_date"] = [dict(GOLD, outlet_id="GRILL"), dict(GOLD, pos_profile="GRILL-2")]
		self.provider.return_value = payload
		result = sales("Hotel", DAY, END, by_date=True)
		self.provider.assert_called_once()
		self.assertTrue(result["by_date"][0]["available"])
		for rows in (result["outlets"], result["by_date"][0]["outlets"]):
			self.assertEqual({row["outlet_id"] for row in rows}, {"GRILL", "GRILL-2"})
			self.assertTrue(all(row["tenders"] == GOLD["tenders"] for row in rows))

	def test_explicit_balance_tolerance_is_one_cent(self):
		with patch("kamra.outlet_checks._places", return_value=2):
			payload = report()
			self.provider.return_value = payload
			for balance, warn in ((0.01, False), (0.02, True), (-0.02, True)):
				with self.subTest(balance=balance):
					payload["outlets"][0]["unreconciled_balance"] = balance
					result = sales("Hotel", DAY, DAY)
					self.assertEqual(bool(result["warnings"]), warn)

	def test_derived_balance_keeps_three_place_currency_precision(self):
		payload = report()
		payload["payments_by_mode"][0]["amount"] -= 0.001
		self.provider.return_value = payload
		with patch("kamra.outlet_checks._places", return_value=3):
			result = sales("Hotel", DAY, DAY)
		(row,) = result["outlets"]
		self.assertEqual(row["unreconciled_balance"], 0.001)
		self.assertEqual(result["totals"]["unreconciled_balance"], 0.001)

	def test_complete_daily_split_updates_range_vat_breakdown(self):
		snapshot = report()
		vat = dict(account="Output VAT", description="VAT", taxable_net=GOLD["net"], tax_amount=GOLD["tax"])
		snapshot["taxes_by_account"] = [vat]
		self.provider.side_effect = [snapshot, snapshot, snapshot]
		result = sales("Hotel", DAY, END, by_date=True)
		self.assertEqual(result["totals"]["tax"], 303180)
		(account,) = result["taxes"]
		self.assertEqual(account["tax_amount"], result["totals"]["tax"])
		self.assertEqual(account["taxable_net"], result["totals"]["net"])
		self.assertEqual(account["account"], "Output VAT")

	def test_daily_vat_with_one_missing_account_breakdown(self):
		first, second = report(), report()
		vat = dict(account="Output VAT", description="VAT", taxable_net=GOLD["net"], tax_amount=151590)
		first["taxes_by_account"] = [vat]
		range_vat = dict(vat, taxable_net=2 * GOLD["net"], tax_amount=303180)
		for has_range_detail in (True, False):
			with self.subTest(has_range_detail=has_range_detail):
				full = report()
				row = full["outlets"][0]
				for key in row.keys() - {"outlet", "name"}:
					row[key] *= 2
				for payment in full["payments_by_mode"]:
					payment["amount"] *= 2
					payment["txns"] *= 2
				if has_range_detail:
					full["taxes_by_account"] = [range_vat]
				self.provider.side_effect = [full, first, second]
				result = sales("Hotel", DAY, END, by_date=True)
				self.assertTrue(all(day["available"] for day in result["by_date"]))
				self.assertEqual([day["totals"]["tax"] for day in result["by_date"]], [151590, 151590])
				self.assertEqual(result["totals"]["tax"], 303180)
				if has_range_detail:
					self.assertEqual(result["taxes"], [range_vat])
				else:
					self.assertEqual(result["taxes"], [vat])
					self.assertTrue(any("VAT" in w and "151590" in w for w in result["warnings"]))
