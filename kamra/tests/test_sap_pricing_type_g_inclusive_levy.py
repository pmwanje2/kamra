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

import frappe  # noqa: E402
from kamra import folio, ledger  # noqa: E402, F401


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
			patch("kamra.ledger.minor_unit", return_value=unit),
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

		room, room_gross, components = self._budget(res, prop, 336316.0, 18.0, night_quote)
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
