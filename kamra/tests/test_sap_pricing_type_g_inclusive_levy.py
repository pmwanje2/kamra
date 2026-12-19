"""RED -> GREEN tests for SAP S/4HANA SD Pricing Type G inclusive-levy redetermination.

When a reservation is booked under ``room_levy_inclusive = 1`` and the Property's
statutory room levy changes before future unposted nights are rendered (e.g. Uganda
Local Hotel Tax activated from 0 -> UGX 2,000/night mid-stay), ``_room_posting_budget``
keeps the guest's contracted gross tariff unchanged and redetermines the Room vs Room
Levy split using the live Property statutory levy as of the Date of Services Rendered.
"""

from __future__ import annotations

import ast
import json
import sys
import types
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

KAMRA = Path(__file__).resolve().parents[1]


def _install_frappe_stub():
	if "frappe" in sys.modules:
		return None

	class _Dict(dict):
		def __getattr__(self, key):
			try:
				return self[key]
			except KeyError as exc:
				raise AttributeError(key) from exc

		def __setattr__(self, key, value):
			self[key] = value

	frappe_mod = types.ModuleType("frappe")
	frappe_mod._ = lambda s: s
	frappe_mod._dict = _Dict
	frappe_mod.whitelist = lambda *a, **kw: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	frappe_mod.parse_json = lambda v: json.loads(v) if isinstance(v, str) else v
	frappe_mod.as_json = json.dumps
	frappe_mod.db = types.SimpleNamespace(get_value=lambda *a, **kw: None)
	frappe_mod.get_cached_doc = lambda *a, **kw: _Dict()
	frappe_mod.ValidationError = type("ValidationError", (Exception,), {})
	frappe_mod.PermissionError = type("PermissionError", (Exception,), {})

	utils_mod = types.ModuleType("frappe.utils")
	utils_mod.cint = lambda v: int(float(v or 0))
	utils_mod.flt = lambda v, p=None: round(float(v or 0), p) if p is not None else float(v or 0)
	utils_mod.getdate = lambda v=None: v
	utils_mod.nowdate = lambda: "2026-12-19"
	utils_mod.add_days = lambda d, n: d
	utils_mod.add_to_date = lambda d, **kw: d
	utils_mod.today = lambda: "2026-12-19"
	utils_mod.date_diff = lambda a, b: 0
	utils_mod.now_datetime = lambda: "2026-12-19 00:00:00"
	utils_mod.get_first_day = lambda d: d
	utils_mod.get_last_day = lambda d: d
	utils_mod.time_diff_in_hours = lambda a, b: 0.0
	frappe_mod.utils = utils_mod

	sys.modules["frappe"] = frappe_mod
	sys.modules["frappe.utils"] = utils_mod
	return frappe_mod


_install_frappe_stub()

import frappe

from kamra import folio, ledger


def _make_prop(**overrides):
	base = {
		"name": "PROP-UG",
		"currency": "UGX",
		"rates_include_tax": 1,
		"room_levy_inclusive": 1,
		"room_levy_per_night": 2000,
		"room_levy_percent": 0,
		"room_levy_taxable": 0,
		"room_levy_label": "Local Hotel Tax",
	}
	base.update(overrides)
	return frappe._dict(base)


def _make_res(snapshot: dict, property_name: str = "PROP-UG"):
	return frappe._dict(
		name="RES-2026-00178",
		property=property_name,
		quote_snapshot=json.dumps(snapshot),
	)


class TestSapPricingTypeGInclusiveLevy(unittest.TestCase):
	def _budget(self, res, prop, rate, gst, night_quote, *, use_quote=True, package=None, unit=Decimal("1")):
		with (
			patch.object(folio.frappe, "get_cached_doc", return_value=prop),
			patch.object(ledger, "minor_unit", return_value=unit),
		):
			return folio._room_posting_budget(
				res, rate, gst, night_quote, use_quote=use_quote, package=package
			)

	def test_legacy_zero_levy_snapshot_redetermines_when_statutory_lht_activates(self):
		"""Tankhill RES-2026-00178: booked with LHT=0, future night posts after LHT=2000."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 293892.0,
			"gst_rate": 0.0,
			"sold_room_gross": 293892.0,
			"room_gst_rate": 0.0,
			"room_net": 293892.0,
			"room_tax": 0.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"amount_after_tax": 4114488.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 293892.0, 0.0, night_quote)
		fee, fee_vat, levy_gst = components["included"]

		self.assertEqual(room, 291892.0)
		self.assertEqual(room_gross, 291892.0)
		self.assertEqual(fee, Decimal("2000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(levy_gst, 0)
		# Contracted gross price to guest is strictly unchanged.
		self.assertEqual(Decimal(str(room_gross)) + fee + fee_vat, Decimal("293892"))

	def test_recorded_statutory_levy_increase_redetermines_preserving_contracted_gross(self):
		"""Statutory LHT rises 2,000 -> 3,000 mid-stay: gross 398,853 stays unchanged."""
		night_quote = {
			"date": "2026-12-20",
			"rate": 336316.0,
			"gst_rate": 18.0,
			"sold_room_gross": 398853.0,
			"room_gst_rate": 18.0,
			"room_net": 336316.0,
			"room_tax": 60537.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"amount_after_tax": 398853.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=3000, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 336316.0, 18.0, night_quote)
		fee, fee_vat, levy_gst = components["included"]

		self.assertEqual(fee, Decimal("3000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(levy_gst, 0)
		self.assertEqual(room_gross, 395853.0)
		self.assertEqual(room, 335469.0)
		self.assertEqual(Decimal(str(room_gross)) + fee + fee_vat, Decimal("398853"))

	def test_recorded_statutory_levy_repeal_redetermines_to_zero_preserving_gross(self):
		"""Statutory LHT repealed 2,000 -> 0 mid-stay: full tariff flows to Room + VAT."""
		night_quote = {
			"date": "2026-12-21",
			"rate": 248000.0,
			"gst_rate": 0.0,
			"sold_room_gross": 250000.0,
			"room_gst_rate": 0.0,
			"room_net": 248000.0,
			"room_tax": 0.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"amount_after_tax": 250000.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=0, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 248000.0, 0.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(fee, Decimal("0"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(room, 250000.0)
		self.assertEqual(room_gross, 250000.0)

	def test_unchanged_statutory_levy_preserves_booked_rounding_and_voucher_split(self):
		"""When statutory levy parameters did not change, booked quote split is preserved verbatim."""
		# Deliberately differs by 1 shilling from naive inclusive_levy_night (OTA odd split / voucher)
		night_quote = {
			"date": "2026-12-19",
			"rate": 336315.0,
			"gst_rate": 18.0,
			"sold_room_gross": 398853.0,
			"room_gst_rate": 18.0,
			"room_net": 336315.0,
			"room_tax": 60538.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"amount_after_tax": 398853.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 336315.0, 18.0, night_quote)
		fee, fee_vat, levy_gst = components["included"]

		self.assertEqual(room, 336315.0)
		self.assertEqual(room_gross, 396853.0)
		self.assertEqual((fee, fee_vat, levy_gst), (Decimal("2000.0"), Decimal("0.0"), 0))

	def test_full_comp_or_100_percent_voucher_never_charges_levy_on_activation(self):
		"""100% comp / full-voucher stay (amount_after_tax == 0) must keep levy == 0."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 338011.0,
			"gst_rate": 18.0,
			"sold_room_gross": 398853.0,
			"room_gst_rate": 18.0,
			"room_net": 338011.0,
			"room_tax": 60842.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"voucher": "VCH-100",
			"voucher_discount": 338011.0,
			"amount_after_tax": 0.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 338011.0, 18.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(fee, Decimal("0.0"))
		self.assertEqual(fee_vat, Decimal("0.0"))
		self.assertEqual(room, 338011.0)
		self.assertEqual(room_gross, 398853.0)

	def test_low_tariff_clamps_levy_without_negative_room_rate(self):
		"""If contracted tariff < statutory fixed levy, levy caps at tariff and room == 0."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 1000.0,
			"gst_rate": 0.0,
			"sold_room_gross": 1000.0,
			"room_gst_rate": 0.0,
			"room_net": 1000.0,
			"room_tax": 0.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"amount_after_tax": 1000.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 1000.0, 0.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(room, 0.0)
		self.assertEqual(room_gross, 0.0)
		self.assertEqual(fee, Decimal("1000"))
		self.assertEqual(fee_vat, Decimal("0"))

	def test_exclusive_vat_property_conserves_pre_tax_total_on_levy_activation(self):
		"""rates_include_tax=0 + room_levy_inclusive=1: pre-tax Room + Levy == contracted base."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 100000.0,
			"gst_rate": 18.0,
			"room_gst_rate": 18.0,
			"room_net": 100000.0,
			"room_tax": 18000.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 0.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"amount_after_tax": 118000.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=0)

		room, room_gross, components = self._budget(res, prop, 100000.0, 18.0, night_quote)
		fee, fee_vat, levy_gst = components["included"]

		self.assertEqual(room, 98000.0)
		self.assertEqual(fee, Decimal("2000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(levy_gst, 0)
		self.assertEqual(Decimal(str(room)) + fee, Decimal("100000"))
		self.assertEqual(room_gross, 98000.0 + 17640.0)

	def test_taxable_flag_change_updates_levy_gst_rate_and_preserves_gross(self):
		"""Statutory room_levy_taxable flip 0 -> 1 updates levy_gst_rate and conserves gross."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 336316.0,
			"gst_rate": 18.0,
			"sold_room_gross": 398853.0,
			"room_gst_rate": 18.0,
			"room_net": 336316.0,
			"room_tax": 60537.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"amount_after_tax": 398853.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=1, rates_include_tax=1)

		_room, room_gross, components = self._budget(res, prop, 336316.0, 18.0, night_quote)
		fee, fee_vat, levy_gst = components["included"]

		self.assertEqual(levy_gst, 18.0)
		self.assertEqual(fee, Decimal("2000"))
		self.assertEqual(fee_vat, Decimal("360"))
		self.assertEqual(Decimal(str(room_gross)) + fee + fee_vat, Decimal("398853"))

	def test_partial_voucher_caps_redetermined_levy_at_payable_share(self):
		"""99.75% voucher leaving UGX 1,000 payable caps redetermined LHT at 1,000, not 2,000."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 400000.0,
			"gst_rate": 0.0,
			"sold_room_gross": 400000.0,
			"room_gst_rate": 0.0,
			"room_net": 400000.0,
			"room_tax": 0.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 0.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"voucher": "VCH-9975",
			"voucher_discount": 399000.0,
			"amount_after_tax": 1000.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)

		room, room_gross, components = self._budget(res, prop, 400000.0, 0.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(fee, Decimal("1000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(room, 399000.0)
		self.assertEqual(room_gross, 399000.0)
		# Room (399,000) + Levy (1,000) - Voucher (399,000) == 1,000 contracted payable!
		self.assertEqual(Decimal(str(room_gross)) + fee - Decimal("399000"), Decimal("1000"))

	def test_r2_exclusive_vat_partial_voucher_matches_pretax_dimensions(self):
		"""R1 P1-1: rates_include_tax=0 partial voucher uses pre-tax basis (no 1+VAT inflation)."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 100000.0,
			"gst_rate": 18.0,
			"room_gst_rate": 18.0,
			"room_net": 100000.0,
			"room_tax": 18000.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 0.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"room_tax_included": 0,
			"voucher": "VCH-99",
			"voucher_discount": 99000.0,
			"voucher_tax_amount": 17820.0,
			"amount_after_tax": 1180.0,
			"nightly": [night_quote],
		}
		res = _make_res(snapshot)
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=0)

		room, room_gross, components = self._budget(res, prop, 100000.0, 18.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(fee, Decimal("1000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(room, 99000.0)
		self.assertEqual(room_gross, 116820.0)
		# Room (116,820) + Levy (1,000) - Voucher (116,820) == 1,000 (exact pre-tax payable absorbed into non-taxable levy)
		self.assertEqual(Decimal(str(room_gross)) + fee - Decimal("116820"), Decimal("1000"))

	def test_r2_non_room_cleaning_fee_does_not_pollute_voucher_cap_or_comp_guard(self):
		"""R1 P1-2: cleaning_fee/pet_charge in amount_after_tax must not inflate room levy cap or bypass 100% comp."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 400000.0,
			"gst_rate": 0.0,
			"sold_room_gross": 400000.0,
			"room_gst_rate": 0.0,
			"room_net": 400000.0,
			"room_tax": 0.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		# Case A: 99.75% room voucher (1,000 room payable) + 100,000 cleaning fee -> cap LHT at 1,000
		snap_partial = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 0.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"voucher": "VCH-9975",
			"voucher_discount": 399000.0,
			"cleaning_fee": 100000.0,
			"amount_after_tax": 101000.0,
			"nightly": [night_quote],
		}
		prop = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)
		room, room_gross, comp_partial = self._budget(_make_res(snap_partial), prop, 400000.0, 0.0, night_quote)
		self.assertEqual(comp_partial["included"][0], Decimal("1000"))
		self.assertEqual((room, room_gross), (399000.0, 399000.0))

		# Case B: 100% room voucher (0 room payable) + 100,000 cleaning fee -> LHT stays 0 (both legacy & recorded)
		for extra_keys in ({}, {"room_levy_per_night": 0.0, "room_levy_percent": 0.0, "room_levy_taxable": 0}):
			snap_full = {
				"room_levy": 0.0,
				"room_levy_inclusive": 1,
				"voucher": "VCH-100",
				"voucher_discount": 400000.0,
				"cleaning_fee": 100000.0,
				"amount_after_tax": 100000.0,
				"nightly": [night_quote],
				**extra_keys,
			}
			_, _, comp_full = self._budget(_make_res(snap_full), prop, 400000.0, 0.0, night_quote)
			self.assertEqual(comp_full["included"][0], Decimal("0"))

	def test_r2_ota_booking_on_exclusive_vat_property_preserves_gross_and_redetermines(self):
		"""R1 P1-3: OTA sells tax-included gross even when Property.rates_include_tax=0; _channel_levy_quote records levy params."""
		night_quote = {
			"date": "2026-12-19",
			"rate": 338011.0,
			"gst_rate": 18.0,
			"sold_room_gross": 398853.0,
			"room_net": 338011.0,
			"room_tax": 60842.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		# Legacy OTA snapshot without room_tax_included on rates_include_tax=0 property
		snap_ota = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"amount_after_tax": 398853.0,
			"nightly": [night_quote],
			"line_items": [{"component": "accommodation", "amount": 338011.0, "tax_amount": 60842.0}],
		}
		prop_excl = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=0)
		room, room_gross, components = self._budget(_make_res(snap_ota), prop_excl, 338011.0, 18.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(fee, Decimal("2000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(room, 336316.0)
		self.assertEqual(room_gross, 396853.0)
		self.assertEqual(Decimal(str(room_gross)) + fee + fee_vat, Decimal("398853"))

		# Verify _channel_levy_quote persists statutory levy parameters + room_tax_included
		cm_src = (KAMRA / "channel_manager.py").read_text(encoding="utf-8")
		cm_tree = ast.parse(cm_src)
		cm_keys: set[str] = set()
		for node in ast.walk(cm_tree):
			if isinstance(node, ast.FunctionDef) and node.name == "_channel_levy_quote":
				for sub in ast.walk(node):
					if isinstance(sub, ast.Dict):
						str_keys = {
							k.value for k in sub.keys
							if isinstance(k, ast.Constant) and isinstance(k.value, str)
						}
						if "room_levy_inclusive" in str_keys:
							cm_keys |= str_keys
		self.assertTrue(
			{"room_levy_per_night", "room_levy_percent", "room_levy_taxable", "room_tax_included"} <= cm_keys,
			f"Missing statutory levy keys in _channel_levy_quote(): {cm_keys}",
		)

	def test_r2_missing_sold_room_gross_reconstructs_booked_tariff_including_levy(self):
		"""R1 P2-1: Missing sold_room_gross with booked levy_net > 0 must include booked levy when redetermining."""
		night_quote = {
			"date": "2026-12-20",
			"rate": 336316.0,
			"gst_rate": 18.0,
			"room_gst_rate": None,
			"room_net": 336316.0,
			"room_tax": 60537.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snapshot = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"room_tax_included": 1,
			"amount_after_tax": 398853.0,
			"nightly": [night_quote],
		}
		prop = _make_prop(room_levy_per_night=3000, room_levy_taxable=0, rates_include_tax=1)
		room, room_gross, components = self._budget(_make_res(snapshot), prop, 336316.0, 18.0, night_quote)
		fee, fee_vat, _ = components["included"]

		self.assertEqual(fee, Decimal("3000"))
		self.assertEqual(fee_vat, Decimal("0"))
		self.assertEqual(room_gross, 395853.0)
		self.assertEqual(room, 335469.0)
		self.assertEqual(Decimal(str(room_gross)) + fee + fee_vat, Decimal("398853"))

	def test_r2_exclusive_vat_taxable_flip_and_inclusive_toggle_preservation(self):
		"""R1 P2-2 + P3: Exclusive-VAT taxable flip conserves pre-tax base (100k -> +360 VAT); 1->0 mode toggle keeps booked split."""
		# Exclusive VAT taxable flip 0 -> 1
		nq_excl = {
			"date": "2026-12-19",
			"rate": 98000.0,
			"gst_rate": 18.0,
			"room_gst_rate": 18.0,
			"room_net": 98000.0,
			"room_tax": 17640.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snap_excl = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"room_tax_included": 0,
			"amount_after_tax": 117640.0,
			"nightly": [nq_excl],
		}
		prop_excl = _make_prop(room_levy_per_night=2000, room_levy_taxable=1, rates_include_tax=0)
		room, room_gross, comp = self._budget(_make_res(snap_excl), prop_excl, 98000.0, 18.0, nq_excl)
		fee, fee_vat, levy_gst = comp["included"]
		self.assertEqual((room, fee, fee_vat, levy_gst), (98000.0, Decimal("2000"), Decimal("360"), 18.0))
		self.assertEqual(Decimal(str(room_gross)) + fee + fee_vat, Decimal("118000"))

		# Mode toggle room_levy_inclusive 1 -> 0 with unchanged LHT preserves booked split verbatim
		nq_inc = {
			"date": "2026-12-19",
			"rate": 336315.0,
			"gst_rate": 18.0,
			"sold_room_gross": 398853.0,
			"room_gst_rate": 18.0,
			"room_net": 336315.0,
			"room_tax": 60538.0,
			"levy_net": 2000.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snap_inc = {
			"room_levy": 2000.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 2000.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"room_tax_included": 1,
			"amount_after_tax": 398853.0,
			"nightly": [nq_inc],
		}
		prop_toggled = _make_prop(room_levy_inclusive=0, room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)
		r2, rg2, c2 = self._budget(_make_res(snap_inc), prop_toggled, 336315.0, 18.0, nq_inc)
		self.assertEqual((r2, rg2, c2["included"]), (336315.0, 396853.0, (Decimal("2000.0"), Decimal("0.0"), 0)))

	def test_r3_meal_plan_with_partial_vouchers_and_fixed_exclusive_voucher(self):
		"""R2 P1/P2: post-voucher meal_plan.tax_amount must not skew payable_fraction or trigger comp guard."""
		nq = {
			"date": "2026-12-19",
			"rate": 100000.0,
			"gst_rate": 18.0,
			"sold_room_gross": 118000.0,
			"room_gst_rate": 18.0,
			"room_net": 100000.0,
			"room_tax": 18000.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		prop_inc = _make_prop(room_levy_per_night=2000, room_levy_taxable=0, rates_include_tax=1)

		# 99% voucher on room (100k+18k) + meal_plan (100k+18k): line_items.meal_plan.tax_amount is post-voucher (180)
		snap_99 = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 0.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"room_tax_included": 1,
			"meal_total": 100000.0,
			"voucher": "VCH-99-MP",
			"voucher_discount": 198000.0,
			"voucher_tax_amount": 35640.0,
			"amount_after_tax": 2360.0,
			"nightly": [nq],
			"line_items": [
				{"component": "accommodation", "amount": 100000.0, "tax_amount": 180.0, "is_tax_inclusive": True},
				{"component": "meal_plan", "amount": 100000.0, "tax_amount": 180.0},
			],
		}
		frac_99, payable_99 = folio._room_payable_fraction(snap_99, 1)
		self.assertEqual(frac_99, Decimal("0.01"))
		self.assertGreater(payable_99, Decimal("0"))
		_, _, comp_99 = self._budget(_make_res(snap_99), prop_inc, 100000.0, 18.0, nq)
		self.assertEqual(comp_99["included"][0], Decimal("1180"))

		# 50% voucher on room + meal_plan: exact 0.50 payable_fraction (not 0.480176)
		snap_50 = {
			**snap_99,
			"voucher": "VCH-50-MP",
			"voucher_discount": 100000.0,
			"voucher_tax_amount": 18000.0,
			"amount_after_tax": 118000.0,
			"line_items": [
				{"component": "accommodation", "amount": 100000.0, "tax_amount": 9000.0, "is_tax_inclusive": True},
				{"component": "meal_plan", "amount": 100000.0, "tax_amount": 9000.0},
			],
		}
		frac_50, _ = folio._room_payable_fraction(snap_50, 1)
		self.assertEqual(frac_50, Decimal("0.5"))

		# Fixed 10,000 voucher on rates_include_tax=0 (100k pre-tax @ 18% VAT -> amount_after_tax=106,200)
		nq_excl = {
			"date": "2026-12-19",
			"rate": 100000.0,
			"gst_rate": 18.0,
			"room_gst_rate": 18.0,
			"room_net": 100000.0,
			"room_tax": 18000.0,
			"levy_net": 0.0,
			"levy_tax": 0.0,
			"levy_gst_rate": 0,
		}
		snap_fixed = {
			"room_levy": 0.0,
			"room_levy_inclusive": 1,
			"room_levy_per_night": 0.0,
			"room_levy_percent": 0.0,
			"room_levy_taxable": 0,
			"room_tax_included": 0,
			"voucher": "VCH-FIX-10K",
			"voucher_discount": 10000.0,
			"voucher_tax_amount": 1800.0,
			"amount_after_tax": 106200.0,
			"nightly": [nq_excl],
		}
		frac_fixed, _ = folio._room_payable_fraction(snap_fixed, 0)
		self.assertEqual(frac_fixed, Decimal("0.9"))

	def test_quote_snapshot_records_statutory_levy_parameters_when_inclusive(self):
		"""pricing.quote() must persist booked statutory levy parameters for SAP Pricing Type G comparison."""
		src = (KAMRA / "pricing.py").read_text(encoding="utf-8")
		tree = ast.parse(src)
		keys_found: set[str] = set()
		for node in ast.walk(tree):
			if isinstance(node, ast.Dict):
				str_keys = {
					k.value for k in node.keys
					if isinstance(k, ast.Constant) and isinstance(k.value, str)
				}
				if "tariff_net_total" in str_keys and "room_levy_label" in str_keys:
					keys_found |= str_keys
		self.assertTrue(
			{"room_levy_per_night", "room_levy_percent", "room_levy_taxable"} <= keys_found,
			f"Missing statutory levy snapshot keys in pricing.quote(): {keys_found}",
		)


if __name__ == "__main__":
	unittest.main()
