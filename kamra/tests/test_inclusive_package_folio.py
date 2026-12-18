"""SAP S/4HANA + Oracle OPERA Cloud Inclusive Package Folio & Bundle-Atomic Guard tests.

Runs sitelessly via `python3 -m unittest kamra.tests.test_inclusive_package_folio`.
"""
from __future__ import annotations

import ast
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Row(dict):
	__getattr__ = dict.get


def _tankhill_folio_lines():
	"""Exact mirror of live tankhill.local FOLIO-2026-02896 (3 B&B nights @ 293,892 + POS 80,000)."""
	rows = []
	for idx, day in enumerate(("2026-12-15", "2026-12-16", "2026-12-17"), start=1):
		rows.append({
			"row": f"ch-room-{idx}",
			"posting_date": day,
			"stay_date": day,
			"charge_type": "Room",
			"transaction_code": "1000",
			"description": "Room 104 · Junior Suite · Bed and Breakfast",
			"qty": 1,
			"rate": 255892.0,
			"amount": 255892.0,
			"gst_rate": 0.0,
			"gst_amount": 0.0,
			"total": 255892.0,
			"reservation": "RES-2026-00104",
			"idempotency_key": f"pkg:RES-2026-00104:room:{day}",
			"auto_posted": 1,
		})
		rows.append({
			"row": f"ch-meal-{idx}",
			"posting_date": day,
			"stay_date": day,
			"charge_type": "Meal Plan",
			"transaction_code": "1100",
			"description": "Bed and Breakfast · Breakfast",
			"qty": 1,
			"rate": 38000.0,
			"amount": 38000.0,
			"gst_rate": 0.0,
			"gst_amount": 0.0,
			"total": 38000.0,
			"reservation": "RES-2026-00104",
			"idempotency_key": f"pkg:RES-2026-00104:el-bf:{day}",
			"auto_posted": 1,
		})
	rows.insert(4, {
		"row": "ch-pos-1",
		"posting_date": "2026-12-17",
		"stay_date": "2026-12-17",
		"charge_type": "Food & Beverage",
		"transaction_code": "2000",
		"description": "Outlet transfer (POS THI00248)",
		"qty": 1,
		"rate": 80000.0,
		"amount": 80000.0,
		"gst_rate": 0.0,
		"gst_amount": 0.0,
		"total": 80000.0,
		"reservation": "RES-2026-00104",
		"idempotency_key": "",
		"source_ref": "THI00248",
		"auto_posted": 0,
	})
	return rows


class TestInclusivePackageFolioProjection(unittest.TestCase):
	def test_parse_package_charge_key_recognizes_pkg_and_ignores_overages_and_legacy(self):
		from kamra.package_folio import parse_package_charge_key

		self.assertEqual(
			parse_package_charge_key("pkg:RES-2026-00104:room:2026-12-15"),
			("RES-2026-00104", "room", "2026-12-15"),
		)
		self.assertEqual(
			parse_package_charge_key("pkg:RES-2026-00104:el-spa:stay"),
			("RES-2026-00104", "el-spa", "stay"),
		)
		self.assertIsNone(parse_package_charge_key("pkgover:RES-2026-00104:THI00248"))
		self.assertIsNone(parse_package_charge_key(""))
		self.assertIsNone(parse_package_charge_key(None))

	def test_inclusive_mode_collapses_tankhill_bb_nights_and_summary(self):
		from kamra.package_folio import build_commercial_folio_projection

		raw = _tankhill_folio_lines()
		proj = build_commercial_folio_projection(
			raw,
			display_mode="Inclusive",
			allowance_included={
				"pkg:RES-2026-00104:el-bf:2026-12-15": 1,
				"pkg:RES-2026-00104:el-bf:2026-12-16": 1,
				"pkg:RES-2026-00104:el-bf:2026-12-17": 1,
			},
			unit=Decimal("1"),
		)
		self.assertEqual(proj["display_mode"], "Inclusive")
		self.assertTrue(proj["has_inclusive_packages"])
		lines = proj["commercial_lines"]
		# 3 bundled B&B nights + 1 POS outlet transfer = 4 commercial rows (0 standalone Meal Plan rows!)
		self.assertEqual(len(lines), 4)
		self.assertFalse(any(line["charge_type"] == "Meal Plan" for line in lines))

		night1 = lines[0]
		self.assertTrue(night1["bundled"])
		self.assertEqual(night1["row"], "ch-room-1")
		self.assertEqual(night1["bundle_key"], "bundle:RES-2026-00104:2026-12-15")
		self.assertEqual(night1["bundle_rows"], ["ch-room-1", "ch-meal-1"])
		self.assertEqual(night1["charge_type"], "Room")
		# Must use the room's crisp stay description, NEVER "Package Stay — Package (date)"
		self.assertEqual(night1["description"], "Room 104 · Junior Suite · Bed and Breakfast")
		self.assertEqual(night1["included_elements"], ["Breakfast"])
		self.assertEqual(night1["amount"], 293892.0)
		self.assertEqual(night1["total"], 293892.0)
		self.assertEqual(len(night1["breakdown"]), 2)
		self.assertEqual([b["total"] for b in night1["breakdown"]], [255892.0, 38000.0])

		# Exact shilling reconciliation
		self.assertEqual(sum(line["total"] for line in lines), 961676.0)

		# Commercial summary rolls Meal Plan into Room (no confusing Meal Plan head)
		heads = {h["head"]: h for h in proj["commercial_summary_by_head"]}
		self.assertEqual(set(heads), {"Room", "Food & Beverage"})
		self.assertEqual(heads["Room"]["lines"], 3)
		self.assertEqual(heads["Room"]["total"], 881676.0)
		self.assertEqual(heads["Food & Beverage"]["lines"], 1)
		self.assertEqual(heads["Food & Beverage"]["total"], 80000.0)

	def test_separate_addon_itemized_mode_keeps_rows_visible_with_bundle_metadata(self):
		from kamra.package_folio import build_commercial_folio_projection

		raw = _tankhill_folio_lines()
		proj = build_commercial_folio_projection(
			raw,
			display_mode="Separate Add-on",
			allowance_included={
				"pkg:RES-2026-00104:el-bf:2026-12-15": 1,
				"pkg:RES-2026-00104:el-bf:2026-12-16": 1,
				"pkg:RES-2026-00104:el-bf:2026-12-17": 1,
			},
			unit=Decimal("1"),
		)
		self.assertEqual(proj["display_mode"], "Separate Add-on")
		self.assertTrue(proj["has_inclusive_packages"])
		self.assertEqual(len(proj["commercial_lines"]), 7)
		meal1 = next(ln for ln in proj["commercial_lines"] if ln["row"] == "ch-meal-1")
		self.assertFalse(meal1["bundled"])
		self.assertEqual(meal1["bundle_key"], "bundle:RES-2026-00104:2026-12-15")
		self.assertEqual(meal1["bundle_rows"], ["ch-room-1", "ch-meal-1"])
		self.assertTrue(meal1["package_included_child"])
		heads = {h["head"]: h for h in proj["commercial_summary_by_head"]}
		self.assertEqual(set(heads), {"Room", "Meal Plan", "Food & Beverage"})
		self.assertEqual(heads["Meal Plan"]["total"], 114000.0)

	def test_split_vat_multi_rate_bundle_preserves_distinct_rates_and_exact_totals(self):
		from kamra.package_folio import build_commercial_folio_projection

		raw = [
			{
				"row": "r-de-1", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Room", "transaction_code": "1000",
				"description": "Room 201 · Deluxe · Bed and Breakfast",
				"qty": 1, "rate": 100.0, "amount": 100.0, "gst_rate": 7.0, "gst_amount": 7.0, "total": 107.0,
				"idempotency_key": "pkg:RES-DE:room:2026-12-15",
			},
			{
				"row": "m-de-1", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Meal Plan", "transaction_code": "1100",
				"description": "Bed and Breakfast · Breakfast",
				"qty": 1, "rate": 20.0, "amount": 20.0, "gst_rate": 19.0, "gst_amount": 3.8, "total": 23.8,
				"idempotency_key": "pkg:RES-DE:el-bf:2026-12-15",
			},
		]
		proj = build_commercial_folio_projection(raw, display_mode="Inclusive", unit=Decimal("0.01"))
		self.assertEqual(len(proj["commercial_lines"]), 1)
		bundle = proj["commercial_lines"][0]
		self.assertIsNone(bundle["gst_rate"])
		self.assertEqual(bundle["gst_rates"], [7.0, 19.0])
		self.assertEqual(bundle["amount"], 120.0)
		self.assertEqual(bundle["gst_amount"], 10.8)
		self.assertEqual(bundle["total"], 130.8)

	def test_edge_cases_orphan_child_separate_addon_overage_fixed_per_stay_and_voided(self):
		from kamra.package_folio import build_commercial_folio_projection

		raw = [
			# Orphan routed child (Room went to Company folio; Meal Plan stayed on Guest folio)
			{
				"row": "orphan-meal", "posting_date": "2026-12-14", "stay_date": "2026-12-14",
				"charge_type": "Meal Plan", "transaction_code": "1100",
				"description": "Bed and Breakfast · Breakfast",
				"qty": 1, "rate": 38000.0, "amount": 38000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 38000.0,
				"idempotency_key": "pkg:RES-ORPHAN:el-bf:2026-12-14",
			},
			# Live bundled night with Fixed Per Stay included spa + Separate Add-on dinner (included_in_rate=0) + overage
			{
				"row": "n1-room", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Room", "transaction_code": "1000",
				"description": "Room 101 · Suite · Honeymoon Package",
				"qty": 1, "rate": 400000.0, "amount": 400000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 400000.0,
				"idempotency_key": "pkg:RES-PKG:room:2026-12-15",
			},
			{
				"row": "n1-spa", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Spa", "transaction_code": "3100",
				"description": "Honeymoon Package · Couples Spa",
				"qty": 1, "rate": 100000.0, "amount": 100000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 100000.0,
				"idempotency_key": "pkg:RES-PKG:el-spa:stay",
			},
			{
				"row": "n1-addon", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Food & Beverage", "transaction_code": "2000",
				"description": "Honeymoon Package · Gala Dinner",
				"qty": 1, "rate": 75000.0, "amount": 75000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 75000.0,
				"idempotency_key": "pkg:RES-PKG:el-dinner:2026-12-15",
			},
			{
				"row": "n1-over", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Food & Beverage", "transaction_code": "2000",
				"description": "Breakfast overage",
				"qty": 1, "rate": 12000.0, "amount": 12000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 12000.0,
				"idempotency_key": "pkgover:RES-PKG:POS-1",
			},
			# Voided pair must never bundle with live rows
			{
				"row": "v-room", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Room", "transaction_code": "1000", "description": "Voided Room",
				"qty": 1, "rate": 200000.0, "amount": 200000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": 200000.0,
				"idempotency_key": "pkg:RES-PKG:room:2026-12-15",
			},
			{
				"row": "v-room-rev", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Room", "transaction_code": "1000", "description": "VOID: Voided Room",
				"qty": 1, "rate": -200000.0, "amount": -200000.0, "gst_rate": 0.0, "gst_amount": 0.0, "total": -200000.0,
				"reversal_of": "v-room", "idempotency_key": "",
			},
		]
		proj = build_commercial_folio_projection(
			raw,
			display_mode="Inclusive",
			allowance_included={
				"pkg:RES-ORPHAN:el-bf:2026-12-14": 1,
				"pkg:RES-PKG:el-spa:stay": 1,
				"pkg:RES-PKG:el-dinner:2026-12-15": 0,
			},
			include_voided=True,
			unit=Decimal("1"),
		)
		by_row = {ln["row"]: ln for ln in proj["commercial_lines"]}
		# Orphan child stays unbundled Meal Plan
		self.assertFalse(by_row["orphan-meal"]["bundled"])
		self.assertEqual(by_row["orphan-meal"]["charge_type"], "Meal Plan")
		# Live bundle combines Room + Fixed Per Stay included Spa ONLY (500,000)
		self.assertTrue(by_row["n1-room"]["bundled"])
		self.assertEqual(by_row["n1-room"]["total"], 500000.0)
		self.assertEqual(by_row["n1-room"]["bundle_rows"], ["n1-room", "n1-spa"])
		self.assertEqual(by_row["n1-room"]["included_elements"], ["Couples Spa"])
		self.assertNotIn("n1-spa", by_row)
		# Separate Add-on & Overage & Voided rows stay unbundled
		self.assertIn("n1-addon", by_row)
		self.assertFalse(by_row["n1-addon"]["bundled"])
		self.assertIn("n1-over", by_row)
		self.assertIn("v-room", by_row)
		self.assertIn("v-room-rev", by_row)


class TestBundleAtomicControls(unittest.TestCase):
	def test_inclusive_bundle_sibling_rows_detects_partial_selection(self):
		from kamra.package_folio import inclusive_bundle_sibling_rows

		charges = [Row({**r, "name": r["row"]}) for r in _tankhill_folio_lines()]
		included = {
			"pkg:RES-2026-00104:el-bf:2026-12-15": 1,
			"pkg:RES-2026-00104:el-bf:2026-12-16": 1,
			"pkg:RES-2026-00104:el-bf:2026-12-17": 1,
		}
		# Selecting only Meal Plan -> missing Room sibling
		missing, bundles = inclusive_bundle_sibling_rows(charges, ["ch-meal-1"], allowance_included=included)
		self.assertEqual(missing, ["ch-room-1"])
		self.assertEqual(bundles["ch-meal-1"], ["ch-room-1", "ch-meal-1"])

		# Selecting only Room -> missing Meal Plan sibling
		missing_r, _ = inclusive_bundle_sibling_rows(charges, ["ch-room-1"], allowance_included=included)
		self.assertEqual(missing_r, ["ch-meal-1"])

		# Selecting both -> clean (no missing siblings)
		missing_both, _ = inclusive_bundle_sibling_rows(charges, ["ch-room-1", "ch-meal-1"], allowance_included=included)
		self.assertEqual(missing_both, [])

		# Separate Add-on element (included_in_rate=0) can move independently
		missing_addon, _ = inclusive_bundle_sibling_rows(
			charges,
			["ch-meal-1"],
			allowance_included={**included, "pkg:RES-2026-00104:el-bf:2026-12-15": 0},
		)
		self.assertEqual(missing_addon, [])

	def test_backend_modules_wire_inclusive_projection_and_bundle_atomic_guards(self):
		# Verify wiring across api.py, folio.py, corrections.py, ledger.py, packages.py
		api_src = (ROOT / "api.py").read_text()
		folio_src = (ROOT / "folio.py").read_text()
		corr_src = (ROOT / "corrections.py").read_text()
		ledger_src = (ROOT / "ledger.py").read_text()
		pkg_src = (ROOT / "packages.py").read_text()

		# api.py: _UNCORRECTABLE blocks Meal Plan, folio_invoice exposes commercial projection, _proforma_pdf uses it
		tree = ast.parse(api_src)
		uncorrectable = None
		for node in tree.body:
			if isinstance(node, ast.Assign) and any(
				isinstance(t, ast.Name) and t.id == "_UNCORRECTABLE" for t in node.targets
			):
				uncorrectable = ast.literal_eval(node.value)
		self.assertIsNotNone(uncorrectable)
		self.assertIn("Meal Plan", uncorrectable)
		self.assertIn('"commercial_lines"', api_src)
		self.assertIn('"commercial_summary_by_head"', api_src)
		self.assertIn('"package_display_mode"', api_src)
		self.assertIn('"has_inclusive_packages"', api_src)
		self.assertIn("commercial_projected_lines", api_src)

		# folio.py: move_charges, _split_line, and void_charges enforce bundle atomicity
		self.assertIn("inclusive_bundle_sibling_rows", folio_src)
		self.assertIn("allow_partial_package", folio_src)

		# corrections.py: blocks child element void & voids full room bundle via void_charges
		self.assertIn("inclusive_bundle_sibling_rows", corr_src)
		self.assertIn("void_charges", corr_src)

		# ledger.py: _projected_lines preserves idempotency_key & generate_proforma attaches commercial_projected_lines
		self.assertIn('"idempotency_key": c.get("idempotency_key")', ledger_src)
		self.assertIn("commercial_projected_lines", ledger_src)

		# packages.py: package_folio_view delegates to build_commercial_folio_projection
		self.assertIn("build_commercial_folio_projection", pkg_src)

	def test_r2_audited_void_doa_bundle_amount_void_folio_charge_and_hp_element_cache(self):
		"""Close Hydrogen R1 P1/P2/P3 findings:
		- P1: verify_audited_void_signoff accepts explicit amount_home & corrections/api pass full bundle gross
		- P2 #1: folio_package_inclusion_maps populates element_included even when hp_cache hits
		- P2 #2: api.void_folio_charge refuses child rows and expands bundled room rows via void_charges
		- P3: backend refusal strings match kamra/translations/*.csv verbatim, and summary residual folds cleanly
		"""
		import csv
		import inspect
		from kamra import package_folio

		stay_src = (ROOT / "stay_window.py").read_text()
		corr_src = (ROOT / "corrections.py").read_text()
		api_src = (ROOT / "api.py").read_text()
		folio_src = (ROOT / "folio.py").read_text()
		pkg_src = (ROOT / "packages.py").read_text()

		# P1: verify_audited_void_signoff must accept amount_home and corrections.py must pass full bundle gross
		self.assertIn("amount_home: float | None = None", stay_src)
		self.assertIn("amount_home=bundle_amount_home", corr_src)
		self.assertIn("amount_home=bundle_amount_home", api_src)

		# P2 #1: Holiday Package lookup in folio_package_inclusion_maps must not skip element_included population
		self.assertIn("hp_elements_cache", pkg_src)
		self.assertIn('"Package Element"', pkg_src)

		# P2 #2: api.void_folio_charge must inspect bundle context, block included children, and void full bundle
		self.assertIn("_package_bundle_context", api_src)
		self.assertIn("void_charges(", api_src)

		# P3 #1: Refusal strings in folio.py & corrections.py must match kamra/translations/fr.csv verbatim
		with (ROOT / "translations/fr.csv").open("r", encoding="utf-8", newline="") as fh:
			fr_keys = {row[0] for row in csv.reader(fh) if row}
		split_msg = "Package night lines can't be split apart. Move the full room night together or adjust the stay's rate."
		child_void_msg = "Included package elements can't be voided on their own. Void the parent room night instead so the bundle stays intact."
		self.assertIn(split_msg, fr_keys)
		self.assertIn(child_void_msg, fr_keys)
		self.assertIn(split_msg, folio_src)
		self.assertIn(f'frappe._("{child_void_msg}")', corr_src)
		self.assertIn(child_void_msg, api_src)

		# P3 #2: build_commercial_folio_projection supports target_charges/target_tax minor-unit residual folding
		sig = inspect.signature(package_folio.build_commercial_folio_projection)
		self.assertIn("target_charges", sig.parameters)
		self.assertIn("target_tax", sig.parameters)
		raw_sub = [
			{
				"row": "r1", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Room", "transaction_code": "1000",
				"description": "Room 104 · Junior Suite · Bed and Breakfast",
				"qty": 1, "rate": 216857.63, "amount": 216857.63, "gst_rate": 18.0,
				"gst_amount": 39034.37, "total": 255892.0,
				"idempotency_key": "pkg:RES-1:room:2026-12-15",
			},
			{
				"row": "m1", "posting_date": "2026-12-15", "stay_date": "2026-12-15",
				"charge_type": "Meal Plan", "transaction_code": "1100",
				"description": "Bed and Breakfast · Breakfast",
				"qty": 1, "rate": 32203.39, "amount": 32203.39, "gst_rate": 18.0,
				"gst_amount": 5796.61, "total": 38000.0,
				"idempotency_key": "pkg:RES-1:el-bf:2026-12-15",
			},
		]
		proj = package_folio.build_commercial_folio_projection(
			raw_sub,
			display_mode="Inclusive",
			allowance_included={"pkg:RES-1:el-bf:2026-12-15": 1},
			unit=Decimal("1"),
			target_charges=Decimal("249061"),
			target_tax=Decimal("44831"),
		)
		room_head = proj["commercial_summary_by_head"][0]
		self.assertEqual(room_head["amount"], 249061.0)
		self.assertEqual(room_head["tax"], 44831.0)
		self.assertEqual(room_head["total"], 293892.0)


if __name__ == "__main__":
	unittest.main()
