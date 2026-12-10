"""Property-currency receipts by posting date, including outlet-only days."""

from unittest.mock import patch

import frappe

from kamra.collection_basis import collections
from kamra.tests.audit_fixtures import PROP_A, PROP_B, TODAY, AuditTestCase, d, make_property


def tender(mode, amount, txns=1, **fields):
	return {
		"outlet": "bar",
		"outlet_name": "Bar",
		"mode": mode,
		"amount": amount,
		"txns": txns,
		"is_room_charge": False,
		"is_direct_bill": False,
		**fields,
	}


class TestCollectionBasis(AuditTestCase):
	def setUp(self):
		super().setUp()
		self.enterContext(patch("kamra.erp_books.erp_pos_url", return_value="https://pos.invalid"))
		self.folios = {}
		for prop, currency in ((PROP_A, "UGX"), (PROP_B, "USD")):
			make_property(prop, currency=currency)
			folio = frappe.get_doc(
				{"doctype": "Folio", "name": frappe.generate_hash(length=12), "property": prop}
			)
			folio.db_insert()
			self.folios[prop] = folio.name

	def receipt(self, mode, amount, prop=PROP_A, day=TODAY, **fields):
		row = frappe.get_doc(
			{
				"doctype": "Folio Payment",
				"parenttype": "Folio",
				"parentfield": "payments",
				"parent": self.folios[prop],
				"posting_date": day,
				"mode": mode,
				"amount": amount,
				**fields,
			}
		)
		row.db_insert()
		return row.name

	def test_outlet_only_day(self):
		data = collections(PROP_A, TODAY, TODAY, [tender("Cash", 30000)])
		self.assertEqual((data["front_desk"], data["outlets"], data["total"]), (0, 30000, 30000))
		self.assertEqual(
			data["modes"],
			[{"mode": "Cash", "class": "cash", "front_desk": 0, "outlets": 30000, "total": 30000, "txns": 1}],
		)

	def test_opening_receipts(self):
		self.receipt("Prior-system advance", 6677666, reference="opening-deposit:RES-1")
		data = collections(PROP_A, TODAY, TODAY, [])
		self.assertEqual((data["front_desk"], data["total"], data["opening_receipts"]), (0, 0, 6677666))
		self.receipt("Cash", 3, reference="opening-deposit:RES-2")
		self.receipt("Prior-system advance", 7)
		data = collections(PROP_A, TODAY, TODAY, [])
		self.assertEqual((data["total"], data["opening_receipts"]), (0, 6677676))

	def test_outlet_summary(self):
		summary = {
			"payments_by_mode": [
				tender("Cash", 677750, 18),
				tender("Room Charge", 60000),
				tender("Direct Bill", 256000),
			],
			"outlets": [
				{
					"outlet": "bar",
					"name": "Bar",
					"food": 0,
					"beverage": 0,
					"total": 0,
					"bills": 0,
					"direct_payments": 677750,
					"to_rooms": 60000,
					"direct_bill": 256000,
					"package_allowance_applied": 38000,
				}
			],
		}
		with patch("kamra.erp_bridge.bridge_call", return_value=summary) as hook:
			data = collections(PROP_A, TODAY, TODAY)
		hook.assert_called_once_with(
			"hospitality_kamra.outlet_revenue_summary",
			response_types=(dict,),
			property=PROP_A,
			from_date=TODAY,
			to_date=TODAY,
		)
		self.assertEqual((data["outlets"], data["total"]), (677750, 677750))
		self.assertEqual(
			{r["mode"]: r["amount"] for r in data["transfers"]},
			{"Room Charge": 60000, "Direct Bill": 256000, "Package Allowance": 38000},
		)

	def normalized_collection_reports(self, payment, **aggregate):
		outlet = {"outlet": "bar", "name": "Bar", "bills": 1, "food": 0, "beverage": 0, "total": 0}
		raw = {"outlets": [{**outlet, **aggregate}], "payments_by_mode": [payment]}
		return self.bridge_and_summary_reports(raw)

	def bridge_and_summary_reports(self, raw):
		from kamra.outlet_checks import outlet_revenue_summary

		with patch("kamra.erp_bridge.bridge_call", return_value=raw):
			full_summary = outlet_revenue_summary(PROP_A, TODAY, TODAY)
			from_hook = collections(PROP_A, TODAY, TODAY)
		return from_hook, collections(PROP_A, TODAY, TODAY, full_summary)

	def test_canonical_outlet_card_receipt_counted_once(self):
		outlet = {
			"outlet": "Bar",
			"outlet_id": "B1",
			"name": "Bar",
			"bills": 1,
			"food": 0,
			"beverage": 0,
			"total": 0,
			"direct_payments": 77,
		}
		for identity in ({"outlet": "B1"}, {"outlet": "Bar"}, {"outlet": "Terminal", "pos_profile": "B1"}):
			raw = {"outlets": [outlet], "payments_by_mode": [tender("Card", 77, **identity)]}
			bridge, normalized = self.bridge_and_summary_reports(raw)
			direct = collections(PROP_A, TODAY, TODAY, raw)
			for path, data in (("bridge", bridge), ("normalized", normalized), ("raw", direct)):
				with self.subTest(path=path, identity=identity):
					self.assertEqual((data["outlets"], data["total"]), (77, 77))
					self.assertEqual([(r["mode"], r["txns"]) for r in data["modes"]], [("Card", 1)])
					self.assertEqual(data["warnings"], [])

	def assert_one_outlet_receipt(self, raw):
		bridge, normalized = self.bridge_and_summary_reports(raw)
		for path, data in (("bridge", bridge), ("normalized", normalized)):
			with self.subTest(path=path):
				self.assertEqual((data["outlets"], data["total"]), (77, 77))
				self.assertEqual(
					[(row["mode"], row["total"], row["txns"]) for row in data["modes"]], [("Card", 77, 1)]
				)
				self.assertEqual(data["warnings"], [])

	def test_payment_identifies_label_only_aggregate(self):
		outlet = {
			"outlet": "Bar",
			"name": "Bar",
			"bills": 1,
			"food": 0,
			"beverage": 0,
			"total": 0,
			"direct_payments": 77,
		}
		for identity in ({"outlet": "Bar", "outlet_id": "B1"}, {"outlet": "B1", "outlet_name": "Bar"}):
			with self.subTest(identity=identity):
				self.assert_one_outlet_receipt(
					{"outlets": [outlet], "payments_by_mode": [tender("Card", 77, **identity)]}
				)

	def test_outlet_label_cannot_redirect_another_outlets_receipt(self):
		base = {"bills": 1, "food": 0, "beverage": 0, "total": 0}
		self.assert_one_outlet_receipt(
			{
				"outlets": [
					{**base, "outlet": "Bar", "outlet_id": "B1", "name": "Bar", "direct_payments": 77},
					{**base, "outlet": "B1", "outlet_id": "C2", "name": "B1"},
				],
				"payments_by_mode": [tender("Card", 77, outlet="B1", outlet_name="Bar")],
			}
		)

	def test_outlet_identity_candidates(self):
		from kamra.outlet_checks import outlet_revenue_summary

		base = {"bills": 1, "food": 0, "beverage": 0, "total": 0}
		bar = {**base, "outlet": "Bar", "name": "Bar", "outlet_id": "B1"}
		cafe = {**base, "outlet": "B1", "name": "Cafe", "outlet_id": "C2"}
		legacy = {**base, "outlet": "B1", "name": "Bar", "direct_payments": 77}
		unnamed = tender("Card", 99, outlet="Bar")
		del unnamed["outlet_name"]
		for case, outlets, receipt, expected in (
			(
				"A",
				[bar, dict(cafe, direct_payments=77)],
				tender("Card", 77, outlet="B1", outlet_name="Cafe"),
				77,
			),
			("B", [dict(bar, outlet_id="Bar", direct_payments=77), dict(bar, outlet_id="C2")], unnamed, 99),
			("C", [legacy, cafe], tender("Card", 77, outlet="B1", outlet_name="Bar"), 77),
			("D", [dict(cafe, direct_payments=77)], tender("Card", 99, outlet="B1", outlet_name="Bar"), 176),
		):
			raw = {"outlets": outlets, "payments_by_mode": [receipt]}
			for path in ("bridge", "normalized"):
				with (
					self.subTest(case=case, path=path),
					patch("kamra.erp_bridge.bridge_call", return_value=raw),
				):
					summary = outlet_revenue_summary(PROP_A, TODAY, TODAY) if path == "normalized" else None
					data = collections(PROP_A, TODAY, TODAY, summary)
					self.assertEqual((data["outlets"], data["total"]), (expected, expected))
					(card,) = [r for r in data["modes"] if r["mode"] == "Card"]
					self.assertEqual((card["total"], card["txns"]), (receipt["amount"], 1))
					if case == "B":
						self.assertIn("ambiguous", str(data["warnings"]).lower())
					else:
						self.assertEqual(data["warnings"], [])

	def assert_outlet_settlements(self, outlets, receipts, total, card_total=0):
		from kamra.outlet_checks import outlet_revenue_summary

		base = {"bills": 1, "food": 0, "beverage": 0, "total": 0}
		raw = {"outlets": [{**base, **row} for row in outlets], "payments_by_mode": receipts}
		for path in ("bridge", "normalized"):
			with self.subTest(path=path), patch("kamra.erp_bridge.bridge_call", return_value=raw):
				summary = outlet_revenue_summary(PROP_A, TODAY, TODAY) if path == "normalized" else None
				data = collections(PROP_A, TODAY, TODAY, summary)
				self.assertEqual((data["outlets"], data["total"]), (total, total))
				self.assertEqual(data["warnings"], [])
				cards = [row for row in data["modes"] if row["mode"] == "Card"]
				self.assertEqual(sum(row["outlets"] for row in cards), card_total)
				self.assertEqual(sum(row["txns"] for row in cards), len(receipts))

	def test_receipt_key_is_outlet_display_name(self):
		self.assert_outlet_settlements(
			[dict(outlet="Terminal 1", name="Bar", outlet_id="B1", direct_payments=77)],
			[tender("Card", 77, outlet="Bar", outlet_name="Bar")],
			77,
			77,
		)

	def test_explicit_receipt_identifies_other_terminal_receipts(self):
		outlets = [dict(outlet="Bar", name="Bar", outlet_id="B1", direct_payments=77)]
		explicit = tender("Card", 40, outlet="Terminal", outlet_name="Bar", outlet_id="B1")
		legacy = tender("Card", 37, outlet="Terminal", outlet_name="Bar")
		for receipts in ([explicit, legacy], [legacy, explicit]):
			with self.subTest(first_amount=receipts[0]["amount"]):
				self.assert_outlet_settlements(outlets, receipts, 77, 77)

		# A caller can supply additional mode detail alongside a normalized summary.
		from kamra.outlet_checks import outlet_revenue_summary

		raw = {
			"outlets": [dict(outlets[0], bills=1, food=0, beverage=0, total=0)],
			"payments_by_mode": [explicit],
		}
		with patch("kamra.erp_bridge.bridge_call", return_value=raw):
			summary = outlet_revenue_summary(PROP_A, TODAY, TODAY)
		summary["payments_by_mode"].append(legacy)
		self.assertEqual(collections(PROP_A, TODAY, TODAY, summary)["total"], 77)

	def test_legacy_aggregate_prefers_explicit_receipt_profile(self):
		outlets = [dict(outlet="Bar", name="Bar", direct_payments=77)]
		explicit = tender("Card", 40, outlet="Terminal", outlet_name="Bar", outlet_id="B1")
		legacy = tender("Card", 37, outlet="Terminal", outlet_name="Bar")
		for receipts in ([explicit, legacy], [legacy, explicit]):
			with self.subTest(first_amount=receipts[0]["amount"]):
				self.assert_outlet_settlements(outlets, receipts, 77, 77)

	def test_second_terminal_names_promoted_legacy_outlet(self):
		outlet = dict(outlet="Bar", name="Bar", direct_payments=77, bills=2, food=77, beverage=0, total=77)
		rows = [
			tender("Card", 40, outlet="T1", outlet_name="Bar", outlet_id="B1"),
			tender("Card", 37, outlet="T2", outlet_name="Bar"),
		]
		named_rows = [dict(row) for row in rows]
		for row in named_rows:
			row["name"] = row.pop("outlet_name")
		for receipts in (rows, rows[::-1], named_rows):
			raw = dict(outlets=[outlet], payments_by_mode=receipts)
			bridge, normalized = self.bridge_and_summary_reports(raw)
			direct = collections(PROP_A, TODAY, TODAY, raw)
			for path, data in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
				with self.subTest(path=path, first=receipts[0]["outlet"]):
					self.assertEqual((data["outlets"], data["total"]), (77, 77))
					self.assertEqual([(r["mode"], r["txns"]) for r in data["modes"]], [("Card", 2)])

	def test_unidentified_terminal_settles_explicit_outlet(self):
		bar = dict(
			outlet="Bar",
			outlet_id="B1",
			name="Bar",
			direct_payments=77,
			bills=2,
			food=77,
			beverage=0,
			total=77,
		)
		rows = [
			tender("Card", 40, outlet="T1", outlet_name="Bar", outlet_id="B1"),
			tender("Card", 37, outlet="T2", outlet_name="Bar"),
		]
		for ambiguous in (False, True):
			outlets = [bar, dict(bar, outlet="Annex", outlet_id="B2")] if ambiguous else [bar]
			raw = dict(outlets=outlets, payments_by_mode=rows)
			bridge, normalized = self.bridge_and_summary_reports(raw)
			direct = collections(PROP_A, TODAY, TODAY, raw)
			for path, data in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
				with self.subTest(path=path, ambiguous=ambiguous):
					self.assertEqual((data["outlets"], data["total"]), (77, 77))
					self.assertEqual([(r["mode"], r["txns"]) for r in data["modes"]], [("Card", 2)])
					self.assertEqual(
						[w["reason"] for w in data["warnings"]], ["ambiguous_outlet"] if ambiguous else []
					)

	def test_shared_terminal_uses_receipt_name_when_its_profile_alias_conflicts(self):
		bar = dict(
			outlet="Bar",
			outlet_id="B1",
			name="Bar",
			direct_payments=40,
			bills=1,
			food=40,
			beverage=0,
			total=40,
		)
		cafe = dict(bar, outlet="Cafe", outlet_id="C1", name="Cafe", direct_payments=37, food=37, total=37)
		rows = [
			tender("Card", 40, outlet="Terminal 1", outlet_name="Bar", outlet_id="B1"),
			tender("Card", 37, outlet="Terminal 1", outlet_name="Cafe"),
		]
		for ambiguous in (False, True):
			outlets = [bar, cafe, dict(cafe, outlet_id="C2")] if ambiguous else [bar, cafe]
			for receipts in (rows, rows[::-1]):
				raw = dict(outlets=outlets, payments_by_mode=receipts)
				bridge, normalized = self.bridge_and_summary_reports(raw)
				for path, data in (
					("raw", collections(PROP_A, TODAY, TODAY, raw)),
					("bridge", bridge),
					("normalized", normalized),
				):
					with self.subTest(path=path, ambiguous=ambiguous, first=receipts[0]["amount"]):
						self.assertEqual((data["outlets"], data["total"]), (77, 77))
						self.assertEqual([(r["mode"], r["txns"]) for r in data["modes"]], [("Card", 2)])
						self.assertEqual(
							[w["reason"] for w in data["warnings"]], ["ambiguous_outlet"] if ambiguous else []
						)

	def test_unnamed_shared_terminal_receipt_preserves_all_outlet_candidates(self):
		bar = dict(outlet="Bar", outlet_id="B1", name="Bar", bills=1, food=40, beverage=0, total=40)
		cafe = dict(bar, outlet="Cafe", outlet_id="C1", name="Cafe", food=50, total=50, direct_payments=50)
		named = tender("Card", 37, outlet="Terminal 1", outlet_name="Cafe")
		explicit = tender("Card", 40, outlet="Terminal 1", outlet_name="Bar", outlet_id="B1")
		unnamed = tender("Card", 13, outlet="Terminal 1")
		del unnamed["outlet_name"]

		from kamra.outlet_checks import outlet_revenue_summary

		for aggregate in (bar, {k: v for k, v in bar.items() if k != "name"}):
			for rows in ([explicit, named, unnamed], [unnamed, named, explicit]):
				raw = dict(outlets=[aggregate, cafe], payments_by_mode=rows)
				for path in ("raw", "bridge", "normalized"):
					with (
						self.subTest(path=path, bar_name=aggregate.get("name"), first=rows[0]["amount"]),
						patch("kamra.erp_bridge.bridge_call", return_value=raw),
					):
						summary = raw if path == "raw" else None
						if path == "normalized":
							summary = outlet_revenue_summary(PROP_A, TODAY, TODAY)
						data = collections(PROP_A, TODAY, TODAY, summary)
						self.assertEqual((data["outlets"], data["total"]), (90, 90))
						self.assertEqual(
							[(r["mode"], r["total"], r["txns"]) for r in data["modes"]], [("Card", 90, 3)]
						)
						self.assertEqual(
							[(w["reason"], w["candidates"]) for w in data["warnings"]],
							[("ambiguous_outlet", ["B1", "C1"])],
						)

	def test_explicit_receipt_identifies_legacy_aggregate_by_display_name(self):
		self.assert_outlet_settlements(
			[dict(outlet="Terminal 1", name="Bar", direct_payments=77)],
			[tender("Card", 77, outlet="Bar", outlet_name="Bar", outlet_id="B1")],
			77,
			77,
		)

	def test_unrelated_legacy_label_does_not_reserve_profile_id(self):
		bar = dict(outlet="Bar", name="Bar", direct_payments=77)
		cafe = dict(outlet="B1", name="Cafe")
		receipt = tender("Card", 77, outlet="Bar", outlet_name="Bar", outlet_id="B1")
		for outlets in ([bar, cafe], [cafe, bar]):
			with self.subTest(first=outlets[0]["name"]):
				self.assert_outlet_settlements(outlets, [receipt], 77, 77)
		self.assert_outlet_settlements([bar, dict(cafe, direct_payments=50)], [receipt], 127, 77)

		followup = tender("Card", 37, outlet="B1", outlet_id="B1")
		del followup["outlet_name"]
		for receipts in ([dict(receipt, amount=40), followup], [followup, dict(receipt, amount=40)]):
			with self.subTest(first_amount=receipts[0]["amount"]):
				self.assert_outlet_settlements([bar, cafe], receipts, 77, 77)

	def test_conflicting_receipt_profiles_cover_legacy_aggregate(self):
		from kamra.outlet_checks import outlet_revenue_summary

		outlet = dict(outlet="Bar", name="Bar", direct_payments=77, bills=2, food=77, beverage=0, total=77)
		rows = [
			tender("Card", amount, outlet="Bar", outlet_name="Bar", outlet_id=profile)
			for amount, profile in [(40, "B1"), (37, "B2")]
		]
		for receipts in (rows, rows[::-1]):
			raw = dict(outlets=[outlet], payments_by_mode=receipts)
			for path in ("raw", "bridge", "normalized"):
				with (
					self.subTest(path=path, first=receipts[0]["amount"]),
					patch("kamra.erp_bridge.bridge_call", return_value=raw),
				):
					summary = raw if path == "raw" else None
					if path == "normalized":
						summary = outlet_revenue_summary(PROP_A, TODAY, TODAY)
					data = collections(PROP_A, TODAY, TODAY, summary)
					self.assertEqual((data["outlets"], data["total"]), (77, 77))
					self.assertEqual([(r["mode"], r["txns"]) for r in data["modes"]], [("Card", 2)])

	def test_refund_uses_original_opening_mode_normalization(self):
		for i, mode in enumerate(("Prior System Advance", " PRIOR--SYSTEM   advance ")):
			day = d(i * 2)
			original = self.receipt(mode, 100, day=day)
			self.receipt("Cash", -100, day=d(i * 2 + 1), refund_of=original, reference="Correction")
			with self.subTest(mode=mode):
				period = collections(PROP_A, day, d(i * 2 + 1), [])
				self.assertEqual(
					(period["front_desk"], period["opening_receipts"], period["total"]), (0, 0, 0)
				)
				refund = collections(PROP_A, d(i * 2 + 1), d(i * 2 + 1), [])
				self.assertEqual((refund["front_desk"], refund["opening_receipts"]), (0, -100))

	def test_legacy_label_and_explicit_profile_with_same_text(self):
		legacy = dict(outlet="Bar", name="Bar", direct_payments=77)
		cafe = dict(outlet="Kitchen", name="Cafe", outlet_id="Bar")
		spa = dict(outlet="Spa", name="Spa", outlet_id="S3", direct_payments=50)
		self.assert_outlet_settlements([legacy, dict(cafe, direct_payments=99), spa], [], 226)
		self.assert_outlet_settlements(
			[legacy, cafe, spa],
			[tender("Card", 99, outlet="Kitchen", outlet_id="Bar", outlet_name="Cafe")],
			226,
			99,
		)

	def test_provider_tender_class_without_local_mapping(self):
		for path, data in zip(
			("bridge", "normalized"),
			self.normalized_collection_reports(tender("Visa Terminal", 77, **{"class": "card"})),
			strict=True,
		):
			with self.subTest(path=path):
				self.assertEqual((data["outlets"], data["total"], data["warnings"]), (77, 77, []))
				self.assertEqual(
					[(r["mode"], r["class"]) for r in data["modes"]], [("Visa Terminal", "card")]
				)

	def test_offline_outlet_reason_in_partial_report(self):
		self.receipt("Bank Transfer", 50)
		raw = {"available": False, "reason": "offline", "outlets": []}
		bridge, normalized = self.bridge_and_summary_reports(raw)
		for path, data in (
			("bridge", bridge),
			("normalized", normalized),
			("raw", collections(PROP_A, TODAY, TODAY, raw)),
		):
			with self.subTest(path=path):
				self.assertEqual((data["front_desk"], data["outlets"], data["total"]), (50, 0, 50))
				self.assertTrue(data["warnings"])
				(warning,) = data["warnings"]
				self.assertEqual(warning["status"], "Unverified")
				self.assertIn("partial", warning["message"].lower())
				self.assertIn("offline", warning.values())

	def test_normalized_summary_distinguishes_missing_and_zero_aggregate(self):
		from_hook, full = self.normalized_collection_reports(tender("Card", 77))
		self.assertEqual(from_hook["total"], 77)
		self.assertEqual((full["outlets"], full["total"]), (77, 77))
		self.assertEqual([row["mode"] for row in full["modes"]], ["Card"])
		self.assertEqual(full, from_hook)

		from_hook, full = self.normalized_collection_reports(tender("Card", -77), direct_payments=0)
		self.assertEqual(full["total"], 0)
		self.assertEqual(
			{row["mode"]: row["total"] for row in full["modes"]}, {"Card": -77, "Direct Payments": 77}
		)
		self.assertEqual(full, from_hook)

	def test_normalized_summary_preserves_opening_reference(self):
		from_hook, full = self.normalized_collection_reports(
			tender("Cash", 25, reference="opening-deposit:X"), direct_payments=25
		)
		self.assertEqual((full["outlets"], full["total"], full["opening_receipts"]), (0, 0, 25))
		self.assertEqual(full, from_hook)

	def test_opening_deposit_covers_its_underlying_provider_aggregate(self):
		outlet = dict(outlet="bar", name="Bar", bills=1, food=0, beverage=0, total=0, direct_payments=0)
		for mode, field in (
			("Direct Bill", "direct_bill"),
			("Company Credit", "direct_bill"),
			("Room Charge", "to_rooms"),
			("Package Allowance", "package_allowance_applied"),
			("Cash", "direct_payments"),
		):
			raw = {
				"outlets": [{**outlet, field: 77}],
				"payments_by_mode": [tender(mode, 77, reference="opening-deposit:X")],
			}
			direct = collections(PROP_A, TODAY, TODAY, raw)
			bridge, normalized = self.bridge_and_summary_reports(raw)
			for path, report in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
				with self.subTest(path=path, mode=mode):
					self.assertEqual(
						(report["total"], report["opening_receipts"], report["transfers"]), (0, 77, [])
					)
					self.assertEqual(report["warnings"], [])

	def test_defaulted_aggregates_survive_bridge_and_repeated_normalization(self):
		from kamra.outlet_checks import normalize_erp_outlet_summary

		outlet = dict(outlet="bar", name="Bar", bills=1, food=0, beverage=0, total=0)
		for amounts, expected in (({}, 77), ({"direct_payments": 0}, 0)):
			raw = {"outlets": [{**outlet, **amounts}], "payments_by_mode": [tender("Cash", 77)]}
			once = normalize_erp_outlet_summary(raw, 0)
			twice = normalize_erp_outlet_summary(once, 0)
			with patch("kamra.erp_bridge.bridge_call", return_value=once):
				bridge = collections(PROP_A, TODAY, TODAY)
			repeated = collections(PROP_A, TODAY, TODAY, twice)
			for path, report in (("bridge", bridge), ("repeated", repeated)):
				with self.subTest(path=path, amounts=amounts):
					self.assertEqual((report["outlets"], report["total"]), (expected, expected))
					self.assertEqual(report["warnings"], [])
			with self.subTest(path="metadata", amounts=amounts):
				self.assertEqual(
					twice["outlets"][0].get("defaulted_amount_fields"),
					once["outlets"][0]["defaulted_amount_fields"],
				)

	def test_outlet_transfer_markers_survive_both_normalizations(self):
		for marker in ("transfer_group_key", "transferred_from", "transferred_to"):
			payment = tender("Card", 77, **{marker: "TRANSFER-1"})
			expected = collections(PROP_A, TODAY, TODAY, [payment])
			self.assertEqual((expected["outlets"], expected["total"]), (0, 0))
			self.assertEqual(
				expected["transfers"],
				[{"class": "folio_transfer", "mode": "Folio Transfer", "amount": 77, "txns": 1}],
			)
			bridge, normalized = self.normalized_collection_reports(payment)
			for path, result in (("bridge", bridge), ("normalized", normalized)):
				with self.subTest(marker=marker, path=path):
					self.assertEqual(result, expected)

	def test_folio_transfer_explains_direct_aggregate_by_underlying_tender(self):
		outlet = dict(outlet="bar", name="Bar", bills=1, food=0, beverage=0, total=0)
		for marker in ("transfer_group_key", "transferred_from", "transferred_to"):
			for mode, amount, aggregate, collected in (
				("Card", 77, 77, 0),
				("Card", -77, -67, 10),
				("Room Charge", 77, 10, 10),
			):
				raw = {
					"outlets": [dict(outlet, direct_payments=aggregate)],
					"payments_by_mode": [tender(mode, amount, **{marker: "TRANSFER-1"})],
				}
				direct = collections(PROP_A, TODAY, TODAY, raw)
				bridge, normalized = self.bridge_and_summary_reports(raw)
				for path, result in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
					with self.subTest(path=path, marker=marker, mode=mode, amount=amount):
						self.assertEqual((result["outlets"], result["total"]), (collected, collected))
						self.assertEqual(
							[(t["class"], t["amount"]) for t in result["transfers"]],
							[("folio_transfer", amount)],
						)

	def test_marked_transfer_covers_its_provider_aggregate(self):
		outlet = dict(outlet="bar", name="Bar", bills=1, food=0, beverage=0, total=0)
		for mode, field in (
			("Card", "direct_payments"),
			("Voucher", "direct_payments"),
			("Other", "direct_payments"),
			("Room Charge", "to_rooms"),
			("Direct Bill", "direct_bill"),
			("Company Credit", "direct_bill"),
			("Package Allowance", "package_allowance_applied"),
		):
			raw = {
				"outlets": [{**outlet, field: 77}],
				"payments_by_mode": [tender(mode, 77, transfer_group_key="TRANSFER-1")],
			}
			direct = collections(PROP_A, TODAY, TODAY, raw)
			bridge, normalized = self.bridge_and_summary_reports(raw)
			for path, result in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
				with self.subTest(path=path, mode=mode):
					self.assertEqual((result["outlets"], result["total"]), (0, 0))
					self.assertEqual(
						result["transfers"],
						[{"mode": "Folio Transfer", "class": "folio_transfer", "amount": 77, "txns": 1}],
					)
					self.assertEqual(result["warnings"], [])

	def test_transfer_class_is_not_the_underlying_tender(self):
		outlet = dict(outlet="bar", name="Bar", bills=1, food=0, beverage=0, total=0)
		for mode, provider_class, field in (
			("Cash", "folio_transfer", "direct_payments"),
			("Corporate terminal", "Folio Transfer", "direct_bill"),
			("Outlet entitlement", "package_allowance", "package_allowance_applied"),
		):
			raw = {
				"outlets": [{**outlet, field: 77}],
				"payments_by_mode": [tender(mode, 77, transfer_group_key="T", **{"class": provider_class})],
			}
			with patch(
				"kamra.collection_basis.payment_tender_types",
				return_value={"Corporate terminal": "direct_bill"},
			):
				direct = collections(PROP_A, TODAY, TODAY, raw)
				bridge, normalized = self.bridge_and_summary_reports(raw)
			for path, result in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
				with self.subTest(path=path, mode=mode):
					self.assertEqual((result["outlets"], result["total"]), (0, 0))
					self.assertEqual(
						result["transfers"],
						[{"mode": "Folio Transfer", "class": "folio_transfer", "amount": 77, "txns": 1}],
					)
					self.assertEqual(result["warnings"], [])

	def test_partial_transfer_aggregate_aliases(self):
		outlet = dict(outlet="bar", name="Bar", bills=1, food=0, beverage=0, total=0)
		for mode, canonical, alias in (
			("Direct Bill", "direct_bill", "to_company"),
			("Package Allowance", "package_allowance_applied", "package_allowance"),
		):
			for amounts in ({alias: 100}, {canonical: 100}, {canonical: 100, alias: 120}):
				raw = {
					"outlets": [{**outlet, **amounts}],
					"payments_by_mode": [tender(mode, 77, transfer_group_key="T")],
				}
				direct = collections(PROP_A, TODAY, TODAY, raw)
				bridge, normalized = self.bridge_and_summary_reports(raw)
				for path, result in (("raw", direct), ("bridge", bridge), ("normalized", normalized)):
					with self.subTest(path=path, amounts=amounts):
						self.assertEqual((result["outlets"], result["total"]), (0, 0))
						self.assertCountEqual(
							[(r["mode"], r["amount"], r["txns"]) for r in result["transfers"]],
							[("Folio Transfer", 77, 1), (mode, 23, 0)],
						)
						self.assertEqual(result["warnings"], [])

	def test_transfer_markers(self):
		for fields in (
			{"reference": "city-ledger:AR"},
			{"reference": "city-ledger-back:AR"},
			{"transferred_from": self.folios[PROP_B]},
			{"transferred_to": self.folios[PROP_B]},
		):
			self.receipt("Cash", 10, **fields)
		self.receipt("Company Credit", 20)
		data = collections(PROP_A, TODAY, TODAY, [tender("Package Allowance", 5)])
		self.assertEqual(data["total"], 0)
		self.assertEqual(sum(r["amount"] for r in data["transfers"]), 65)

	def test_range_and_property_currency(self):
		self.receipt("Card", 9000)
		self.receipt("Cash", 600, day=d(1))
		self.receipt("Cash", 750, day=d(1), reference="opening-deposit:DEP")
		self.receipt("Foreign Cash", 18.75, prop=PROP_B, currency="EUR", fx_amount=15)
		days = {TODAY: 1200, d(1): 1500}

		def provider(method, *, property, from_date, to_date, response_types):
			return {
				"outlets": [],
				"payments_by_mode": [
					tender("Mobile Money", v)
					for day, v in days.items()
					if property == PROP_A and from_date <= day <= to_date
				],
			}

		with patch("kamra.erp_bridge.bridge_call", side_effect=provider):
			whole = collections(PROP_A, TODAY, d(1))
			daily = [collections(PROP_A, day, day) for day in days]
			other = collections(PROP_B, TODAY, d(1))
		for key, expected in (
			("front_desk", 9600),
			("outlets", 2700),
			("total", 12300),
			("opening_receipts", 750),
		):
			self.assertEqual(whole[key], expected)
			self.assertEqual(sum(row[key] for row in daily), expected)
		self.assertEqual(other["total"], 18.75)

	def test_invalid_defaulted_fields_preserve_desk_receipts(self):
		self.receipt("Cash", 42)
		for invalid in (None, "direct_payments", {"direct_payments": True}, [None]):
			raw = {"outlets": [{"outlet": "bar", "direct_payments": 0, "defaulted_amount_fields": invalid}]}
			with self.subTest(metadata=invalid), patch("kamra.erp_bridge.bridge_call", return_value=raw):
				report = collections(PROP_A, TODAY, TODAY)
				self.assertEqual((report["front_desk"], report["total"]), (42, 42))
				self.assertEqual([w["reason"] for w in report["warnings"]], ["outlet_provider_failed"])

	def test_unavailable_outlets(self):
		self.receipt("Bank Transfer", 50)
		for hook in ({"return_value": None}, {"side_effect": ValueError("invalid provider summary")}):
			with patch("kamra.erp_bridge.bridge_call", **hook):
				data = collections(PROP_A, TODAY, TODAY)
			self.assertEqual(data["total"], 50)
			self.assertTrue(data["warnings"])

	def test_opening_correction_on_later_day(self):
		original = self.receipt("Cash", 100, reference="opening-deposit:X")
		self.receipt("Cash", -100, day=d(1), refund_of=original, reference="Correct imported advance")
		day = collections(PROP_A, d(1), d(1), [])
		self.assertEqual((day["front_desk"], day["total"], day["opening_receipts"]), (0, 0, -100))
		period = collections(PROP_A, TODAY, d(1), [])
		self.assertEqual((period["front_desk"], period["opening_receipts"]), (0, 0))
		regular = self.receipt("Cash", 40)
		self.receipt("Cash", -15, day=d(1), refund_of=regular)
		self.assertEqual(collections(PROP_A, d(1), d(1), [])["front_desk"], -15)

	def test_outlet_openings_from_bridge(self):
		rows = [
			tender("Cash", 25, reference="opening-deposit:X"),
			tender("Prior-system advance", 15),
		]
		summary = {
			"payments_by_mode": rows,
			"outlets": [
				{
					"outlet": "bar",
					"name": "Bar",
					"bills": 2,
					"food": 0,
					"beverage": 0,
					"total": 0,
					"direct_payments": 40,
				}
			],
		}
		with patch("kamra.erp_bridge.bridge_call", return_value=summary):
			for source in (None, rows):
				with self.subTest(source=source):
					data = collections(PROP_A, TODAY, TODAY, source)
					self.assertEqual((data["outlets"], data["total"], data["opening_receipts"]), (0, 0, 40))

	def test_settled_payment_link(self):
		self.receipt("Payment Link", 50)
		data = collections(PROP_A, TODAY, TODAY, [])
		self.assertEqual((data["front_desk"], data["total"], data["warnings"]), (50, 50, []))

	def partial_outlet_periods(self, field, mode, first, second):
		def report(aggregate, detail):
			return {
				"outlets": [{"outlet": "bar", field: aggregate}],
				"payments_by_mode": detail,
			}

		detail = [tender(mode, second, outlet="bar")]
		return (
			collections(PROP_A, TODAY, TODAY, report(first, [])),
			collections(PROP_A, d(1), d(1), report(second, detail)),
			collections(PROP_A, TODAY, d(1), report(first + second, detail)),
		)

	def test_partial_outlet_detail_across_days(self):
		day_one, day_two, period = self.partial_outlet_periods("direct_payments", "Cash", 10, 20)
		self.assertEqual((day_one["outlets"], day_two["outlets"]), (10, 20))
		self.assertEqual(period["total"], day_one["total"] + day_two["total"])
		self.assertEqual(
			{row["mode"]: row["outlets"] for row in period["modes"]}, {"Cash": 20, "Direct Payments": 10}
		)

	def test_outlet_refund_residual_across_days(self):
		day_one, day_two, period = self.partial_outlet_periods("direct_payments", "Cash", -10, 20)
		self.assertEqual((day_one["total"], day_two["total"]), (-10, 20))
		self.assertEqual(period["total"], day_one["total"] + day_two["total"])
		self.assertEqual(period["outlets"], 10)
		self.assertEqual(
			{row["mode"]: row["outlets"] for row in period["modes"]}, {"Cash": 20, "Direct Payments": -10}
		)

	def test_partial_direct_bill_transfers_across_days(self):
		periods = self.partial_outlet_periods("direct_bill", "Company Credit", 10, 60)
		first, second, combined = [sum(row["amount"] for row in data["transfers"]) for data in periods]
		self.assertEqual((first, second), (10, 60))
		self.assertEqual(combined, first + second)
		self.assertEqual([data["total"] for data in periods], [0, 0, 0])
		self.assertEqual(
			{row["mode"]: row["amount"] for row in periods[-1]["transfers"]},
			{"Company Credit": 60, "Direct Bill": 10},
		)

	def test_kwd_settlement_residuals(self):
		make_property(PROP_B, currency="KWD")
		summary = {
			"outlets": [{"outlet": "bar", "direct_payments": 1.001, "direct_bill": 0.999}],
			"payments_by_mode": [tender("Cash", 1), tender("Company Credit", 1)],
		}
		data = collections(PROP_B, TODAY, TODAY, summary)
		self.assertEqual(
			(data["total"], sum(row["amount"] for row in data["transfers"])),
			(1.001, 0.999),
		)

	def test_partial_room_and_package_transfers_across_days(self):
		for field, mode in (("to_rooms", "Room Charge"), ("package_allowance_applied", "Package Allowance")):
			for adjustment in (10, -10):
				with self.subTest(field=field, adjustment=adjustment):
					periods = self.partial_outlet_periods(field, mode, adjustment, 60)
					first, second, combined = [data["transfers"][0]["amount"] for data in periods]
					self.assertEqual((first, second), (adjustment, 60))
					self.assertEqual(combined, first + second)
					self.assertEqual([data["total"] for data in periods], [0, 0, 0])

	def test_room_charge_residual_uses_gross_postings_when_available(self):
		summary = {
			"outlets": [{"outlet": "bar", "to_rooms": 60, "room_postings": 70}],
			"payments_by_mode": [tender("Room Charge", 60)],
		}
		with patch("kamra.erp_bridge.bridge_call", return_value=summary):
			for source in (summary, None):
				with self.subTest(source=source):
					data = collections(PROP_A, TODAY, TODAY, source)
					self.assertEqual([row["amount"] for row in data["transfers"]], [70])
					self.assertEqual(data["total"], 0)

	def test_company_credit_already_covers_direct_bill(self):
		summary = {
			"payments_by_mode": [tender("Company Credit", 60, outlet="bar")],
			"outlets": [{"outlet": "bar", "direct_bill": 60}],
		}
		data = collections(PROP_A, TODAY, TODAY, summary)
		self.assertEqual((data["total"], sum(row["amount"] for row in data["transfers"])), (0, 60))


class TestDeskOpeningCorrections(AuditTestCase):
	def setUp(self):
		super().setUp()
		from kamra.tests.test_revenue_basis_and_proof import TestRevenueBasis

		self.folio, self.original, supervisor = TestRevenueBasis.imported_cash_deposit(self)
		self.approval = {"supervisor_user": supervisor, "supervisor_pin": "8394"}

	def assert_opening_and_collected(self, opening, collected):
		from kamra.audit_report import _period
		from kamra.tests.test_revenue_basis_and_proof import D1

		proof = _period(PROP_A, "Day", D1, D1, 1)
		expected = (proof["prior_system_advances"], proof["collections"]["grand_total"])
		self.assertEqual(expected, (opening, collected))
		report = collections(PROP_A, D1, D1, [])
		self.assertEqual((report["opening_receipts"], report["front_desk"]), expected)
		self.assertEqual(report["total"], collected)

	def test_successive_opening_reposts_match_revenue_proof(self):
		from kamra.api import correct_folio_payment

		source = self.original
		for mode in ("Bank Transfer", "Cash"):
			source = correct_folio_payment(
				self.folio,
				source,
				action_type="reclassify_tender",
				reason_code="REV-ACCOUNT",
				reason_note="Correct imported tender",
				destination_mode=mode,
				idempotency_key="cutover-" + mode,
				**self.approval,
			)["repost"]
			with self.subTest(mode=mode):
				self.assert_opening_and_collected(33.123, 0)

	def test_partial_payout_and_bookkeeping_reversal_match_revenue_proof(self):
		from kamra.api import correct_folio_payment

		correct_folio_payment(
			self.folio,
			self.original,
			action_type="partial_refund",
			refund_amount=10,
			reason_code="REF-OVER",
			reason_note="Return cash",
			idempotency_key="payout",
			**self.approval,
		)
		with self.subTest(action="payout"):
			self.assert_opening_and_collected(33.123, -10)
		correct_folio_payment(
			self.folio,
			self.original,
			action_type="reverse_payment",
			reason_code="REV-ERR",
			reason_note="Correct imported balance",
			idempotency_key="reverse",
			**self.approval,
		)
		self.assert_opening_and_collected(10, -10)


class TestBridgeOpeningReversal(AuditTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		from frappe.custom.doctype.custom_field.custom_field import create_custom_field

		for fieldname in ("payment_entry", "reversal_of"):
			if not frappe.get_meta("Folio Payment").has_field(fieldname):
				field = create_custom_field(
					"Folio Payment", {"fieldname": fieldname, "label": fieldname, "fieldtype": "Data"}
				)
				cls.addClassCleanup(frappe.delete_doc, "Custom Field", field.name, force=True)

	def test_erp_reversal_resolves_prior_payment_entry(self):
		make_property(PROP_A, currency="USD")
		folio = frappe.get_doc(
			{"doctype": "Folio", "name": frappe.generate_hash(length=12), "property": PROP_A}
		)
		folio.db_insert()
		for day, amount, fields in [
			(TODAY, 100, {"payment_entry": "PE-X", "mode": "Prior-system advance"}),
			(d(1), -100, {"reversal_of": "PE-X", "mode": "Cash", "reference": "Correction"}),
		]:
			frappe.get_doc(
				{
					"doctype": "Folio Payment",
					"parenttype": "Folio",
					"parentfield": "payments",
					"parent": folio.name,
					"posting_date": day,
					"amount": amount,
					**fields,
				}
			).db_insert()
		data = collections(PROP_A, d(1), d(1), [])
		self.assertEqual((data["front_desk"], data["opening_receipts"]), (0, -100))
