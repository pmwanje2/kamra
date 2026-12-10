# Copyright (c) 2026, HeyKoala and contributors
# For license information, please see license.txt

"""K-FX-CLEAR (BUG-MC-P0-03) tests: package-element contract FX inheritance,
mathematical SAP KDF/OBA1 translation_rounding clearing via 9400, and
ADR-0058 KMR-SET-003 checkout refusals.

Exercises the real kamra/packages.py, kamra/settlement_difference.py,
kamra/folio.py, kamra/checkout.py, and kamra/api.py (_assert_settled /
check_out) sitelessly (``python3 -m unittest``) and inside a Frappe bench.
"""

from __future__ import annotations

import csv
import json
import re
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra
from kamra.tests.rate_matrix_harness import Doc, RateMatrixHarness

ROOT = Path(__file__).resolve().parents[2]
TRANSLATIONS_DIR = ROOT / "kamra" / "translations"
LOCALES = ("ar", "de", "es", "fil", "fr", "id", "pt", "zh")
FORBIDDEN_VENDOR = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])"
	r"|kamrapms\.com|github\.com/Kamra|HeyKoala"
	r"|IndianRupee|BadgeIndianRupee|CurrencyRupee|\u20b9",
	re.I,
)

NEW_TRANSLATION_KEYS = (
	"KMR-SET-001: Mixed currencies or charges without a single foreign contract rate "
	"cannot be cleared as an exchange difference. Settle or adjust the folio manually.",
	"Not clearable: the ERP has no Exchange Difference posting (9400). "
	"Ask Finance to enable Exchange Difference (9400).",
	"{0} (translation rounding)",
	"KMR-SET-003: {0} is still owed from exchange rounding. Use Clear {0} & continue "
	"on the check-out sheet (posts to Exchange Difference 9400), then check out. "
	"The stay is still checked in.",
	"KMR-SET-003: {0} is still owed from exchange rounding, but the ERP has no "
	"Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
	"(9400), then use Clear {0} & continue on the check-out sheet. "
	"The stay is still checked in.",
	"KMR-SET-003: The guest is owed {0} from exchange rounding. Use Clear {0} & continue "
	"on the check-out sheet (posts to Exchange Difference 9400), then check out. "
	"The stay is still checked in.",
	"KMR-SET-003: The guest is owed {0} from exchange rounding, but the ERP has no "
	"Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
	"(9400), then use Clear {0} & continue on the check-out sheet. "
	"The stay is still checked in.",
	"KMR-SET-003: {0} is still owed from an exchange-rate difference. Use Clear {0} & continue "
	"on the check-out sheet (posts to Exchange Difference 9400), then check out. "
	"The stay is still checked in.",
	"KMR-SET-003: {0} is still owed from an exchange-rate difference, but the ERP has no "
	"Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
	"(9400), then use Clear {0} & continue on the check-out sheet. "
	"The stay is still checked in.",
	"KMR-SET-003: The guest is owed {0} from an exchange-rate difference. Use Clear {0} & continue "
	"on the check-out sheet (posts to Exchange Difference 9400), then check out. "
	"The stay is still checked in.",
	"KMR-SET-003: The guest is owed {0} from an exchange-rate difference, but the ERP has no "
	"Exchange Difference posting (9400). Ask Finance to enable Exchange Difference "
	"(9400), then use Clear {0} & continue on the check-out sheet. "
	"The stay is still checked in.",
)


class _ChildRow(Doc):
	def db_set(self, field, value):
		self[field] = value

	def as_dict(self):
		return dict(self)


class _StorableDoc(Doc):
	def __init__(self, store, *args, **kwargs):
		super().__init__(*args, **kwargs)
		object.__setattr__(self, "_store", store)

	def append(self, field, row):
		items = self.setdefault(field, [])
		entry = _ChildRow(dict(row))
		entry.setdefault("parent", self.get("name"))
		entry.setdefault("idx", len(items) + 1)
		items.append(entry)
		return entry

	def save(self, ignore_permissions: bool = False):
		store = object.__getattribute__(self, "_store")
		store._save_doc(self)
		return self

	def as_dict(self):
		return dict(self)


def _stub(name: str, **attrs) -> ModuleType:
	mod = ModuleType(name)
	vars(mod).update(attrs)
	return mod


class TestCheckoutRoundingDifference(RateMatrixHarness):
	modules = (
		"kamra.pricing",
		"kamra.authz",
		"kamra.ledger",
		"kamra.settings",
		"kamra.folio",
		"kamra.packages",
		"kamra.settlement_difference",
		"kamra.checkout",
		"kamra.api",
	)

	def extra_modules(self) -> dict:
		self.is_agent = False
		self.logged_actions: list[tuple] = []
		self.native_refund_ready = False
		self.refund_holds: dict = {}

		localization = _stub(
			"kamra.localization",
			default_currency=lambda pack: "UGX",
			setting_default=lambda prop, key: None,
			pack_for=lambda prop: SimpleNamespace(
				calculate_room_tax=lambda *a, **kw: 0,
				locale=lambda p: {"currency": "UGX", "currency_symbol": "UGX "},
			),
		)
		credit = _stub(
			"kamra.credit",
			_is_agent=lambda: self.is_agent,
			enforce_company_credit=lambda *a, **kw: {"ok": True},
		)
		refunds = _stub(
			"kamra.refunds",
			native_ready=lambda: self.native_refund_ready,
			active_holds=lambda folio, home, lock=False: dict(self.refund_holds),
			checkout_credit=lambda *a, **kw: Decimal(0),
		)
		savings = _stub(
			"kamra.savings",
			log_action=lambda *a, **kw: self.logged_actions.append((a, kw)),
		)
		deposit = _stub(
			"kamra.deposit",
			has_checkout_card_hold=lambda doc: False,
			deposit_state=lambda res: {"held": 0.0, "folio": None},
		)
		traces = _stub(
			"kamra.traces",
			assert_no_blocking_alerts=lambda *a, **kw: None,
		)
		res_mod = _stub(
			"kamra.kamra.doctype.reservation.reservation",
			lock_property_for_inventory=lambda prop: None,
		)
		return {
			"kamra.localization": localization,
			"kamra.credit": credit,
			"kamra.refunds": refunds,
			"kamra.savings": savings,
			"kamra.deposit": deposit,
			"kamra.traces": traces,
			"kamra.kamra.doctype.reservation.reservation": res_mod,
		}

	def setUp(self):
		super().setUp()
		for attr, mod in (
			("pricing", self.pricing),
			("authz", self.authz),
			("ledger", self.ledger),
			("settings", self.settings),
			("folio", self.folio),
			("packages", self.packages),
			("settlement_difference", self.settlement_difference),
			("checkout", self.checkout),
			("api", self.api),
		):
			p = patch.object(kamra, attr, mod, create=True)
			p.start()
			self.addCleanup(p.stop)

		self._seq = 0
		self.settings_map: dict[tuple[str, str], object] = {}
		self.ledger_entries: list[dict] = []
		self.roles = ["Front Desk", "Hotel Admin"]
		self.authz.restricted_properties = lambda user=None: None
		self.frappe.get_cached_value = self.get_value
		self.frappe.db.get_values = self._get_values
		self.frappe.db.set_value = self._set_value
		self.frappe.db.sql = self._sql
		self.frappe.qb = SimpleNamespace(
			get_query=lambda *a, **kw: SimpleNamespace(run=lambda **rkw: []),
		)

		self.settings.get_setting = self._get_setting
		self.settlement_difference.get_setting = self._get_setting
		self.settlement_difference.record_charge_ledger = self._record_charge_ledger
		self.api._scrub_stay_ids = lambda doc: None
		self.api._pin_guard = lambda folio, pin=None, *, property=None: None
		self.checkout.assert_no_open_bills = lambda doc: None
		self.checkout.early_departure_plan = lambda doc: None
		self.ledger.company_payer_of = lambda f: None

		self.prop = "Tankhill Inn"
		self.bd = "2026-12-03"
		self.add(
			"Property",
			self.prop,
			property_name=self.prop,
			currency="UGX",
			business_date=self.bd,
			disabled=0,
			rates_include_tax=0,
			require_cashier_pin=0,
		)
		self.records["Property"] = [self.docs[("Property", self.prop)]]
		self._enable_9400()
		self._enable_9410()

	def _next_id(self, prefix: str) -> str:
		self._seq += 1
		return f"{prefix}-{self._seq:04d}"

	def _get_setting(self, prop: str, key: str):
		return self.settings_map.get((prop, key), 0)

	def _set_setting(self, key: str, value):
		self.settings_map[(self.prop, key)] = value

	def _enable_9400(self, *, gl_code: str = "EXCH-DIFF-9400", disabled: int = 0):
		self.add(
			"Transaction Code",
			"9400",
			txn_type="Non-Revenue",
			charge_type="Exchange Difference",
			disabled=disabled,
			property=None,
			gl_code=gl_code,
		)

	def _remove_9400(self):
		self.docs.pop(("Transaction Code", "9400"), None)

	def _enable_9410(self, *, gl_code: str = "PAY-DIFF-9410", disabled: int = 0):
		self.add(
			"Transaction Code",
			"9410",
			txn_type="Non-Revenue",
			charge_type="Payment Difference",
			disabled=disabled,
			property=None,
			gl_code=gl_code,
		)

	def _record_charge_ledger(self, folio_doc, row, business_date=None):
		self.ledger_entries.append({"folio": folio_doc.name, "row": dict(row), "business_date": business_date})

	def _save_doc(self, doc):
		if doc.get("doctype") == "Folio":
			for idx, row in enumerate(doc.get("charges") or (), start=1):
				if not row.get("name"):
					row["name"] = self._next_id("FC")
				if not row.get("creation"):
					row["creation"] = f"2026-12-03 10:00:{idx:02d}"
				row["parent"] = doc.name
			for idx, row in enumerate(doc.get("payments") or (), start=1):
				if not row.get("name"):
					row["name"] = self._next_id("FP")
				if not row.get("creation"):
					row["creation"] = f"2026-12-03 10:00:{idx:02d}"
				row["parent"] = doc.name
			doc["modified"] = f"2026-12-03 10:01:{self._seq:02d}"
			self.docs[("Folio", doc.name)] = doc
			self.records["Folio"] = [d for (dt, _), d in self.docs.items() if dt == "Folio"]
			self.records["Folio Charge"] = [
				c for d in self.records["Folio"] for c in (d.get("charges") or ())
			]
		elif doc.get("doctype") == "Reservation":
			self.docs[("Reservation", doc.name)] = doc
			self.records["Reservation"] = [d for (dt, _), d in self.docs.items() if dt == "Reservation"]

	def _sql(self, query, values=None, as_dict=False):
		return []

	def _set_value(self, doctype, name, field, value=None):
		doc = self.docs.get((doctype, name))
		if doc is None:
			return
		if isinstance(field, dict):
			doc.update(field)
		else:
			doc[field] = value

	def _get_values(self, doctype, filters=None, fieldname="name", order_by=None, as_dict=False, pluck=None, for_update=False):
		rows = []
		for row in self.records.get(doctype, []):
			ok = True
			for key, wanted in (filters or {}).items():
				val = row.get(key)
				if isinstance(wanted, (list, tuple)) and len(wanted) == 2:
					op, operand = wanted
					if op == "!=" and val == operand:
						ok = False
					elif op == "in" and val not in operand:
						ok = False
				elif val != wanted:
					ok = False
			if ok:
				rows.append(row)
		if pluck:
			return [r.get(pluck) for r in rows]
		if isinstance(fieldname, (list, tuple)):
			if as_dict:
				return [Doc({f: r.get(f) for f in fieldname}) for r in rows]
			return [tuple(r.get(f) for f in fieldname) for r in rows]
		return [r.get(fieldname) for r in rows]

	def _make_contract_stay(self, name: str = "RES-KFX-1", *, rate: float = 4198.45, currency: str = "USD"):
		contract = {
			"tariff": {
				"is_tariff": 1,
				"currency": currency,
				"property_currency": "UGX",
				"nightly": 185.50,
				"fx_rate": rate,
				"fx_date": "2026-12-01",
				"fx_stale": 0,
				"agreed_rate": 778812,
			},
			"fx_lock_policy": "Fixed at Reservation",
			"agreed_rate": 778812,
		}
		res = _StorableDoc(
			self,
			doctype="Reservation",
			name=name,
			property=self.prop,
			guest="GUEST-1",
			guest_name="Grace Namono",
			status="Checked In",
			room="RM-101",
			room_type="DLX",
			check_in_date="2026-12-01",
			check_out_date="2026-12-03",
			adults=2,
			children=0,
			auto_price=1,
			fixed_rate=0,
			is_day_use=0,
			agreed_rate=778812,
			contract_tariff=json.dumps(contract),
			flags=Doc(),
		)
		self._save_doc(res)
		return res

	def _make_folio(self, name: str = "FOL-KFX-1", reservation: str = "RES-KFX-1", *, charges=(), payments=()):
		doc = _StorableDoc(
			self,
			doctype="Folio",
			name=name,
			property=self.prop,
			reservation=reservation,
			folio_type="Guest",
			payee_type="Guest",
			guest="GUEST-1",
			status="Open",
			modified="2026-12-03 09:00:00",
			charges=[],
			payments=[],
			flags=Doc(),
		)
		for row in charges:
			doc.append("charges", row)
		for row in payments:
			doc.append("payments", row)
		self.folio._recalculate(doc)
		self._save_doc(doc)
		return doc

	def _tankhill_two_night_folio(
		self,
		*,
		stamp_elements: bool = True,
		payment_amount: float = 1557625,
		payment_fx_amount: float = 371.00,
		payment_rate: float = 4198.45,
		extra_payments: tuple = (),
		room_night_amount: float = 702812,
	):
		res = self._make_contract_stay()
		fx_stamp = {
			"contract_currency": "USD",
			"contract_fx_rate": 4198.45,
			"contract_fx_date": "2026-12-01",
			"contract_fx_stale": 0,
		}
		charges = []
		for day in ("2026-12-01", "2026-12-02"):
			charges.append({
				"posting_date": day,
				"stay_date": day,
				"reservation": res.name,
				"charge_type": "Room",
				"transaction_code": "1000",
				"idempotency_key": f"pkg:{res.name}:room:{day}",
				"description": "Room 101 · Bed & Breakfast",
				"qty": 1,
				"rate": room_night_amount,
				"amount": room_night_amount,
				"gst_rate": 0,
				"auto_posted": 1,
				**fx_stamp,
			})
			charges.append({
				"posting_date": day,
				"stay_date": day,
				"reservation": res.name,
				"charge_type": "Meal Plan",
				"transaction_code": "2100",
				"idempotency_key": f"pkg:{res.name}:EL-BFAST:{day}",
				"description": "Bed & Breakfast · Breakfast",
				"qty": 1,
				"rate": 76000,
				"amount": 76000,
				"gst_rate": 0,
				"auto_posted": 1,
				**(fx_stamp if stamp_elements else {}),
			})
		payments = [
			{
				"posting_date": self.bd,
				"mode": "Foreign Cash",
				"payment_kind": "Payment",
				"currency": "USD",
				"fx_amount": payment_fx_amount,
				"exchange_rate": payment_rate,
				"amount": payment_amount,
			},
			*extra_payments,
		]
		return res, self._make_folio(reservation=res.name, charges=charges, payments=payments)

	# ------------------------------------------------------------------
	# Test 1: Two nights USD 185.50 + UGX 76,000 breakfast, residual -1, tolerances 0
	# ------------------------------------------------------------------
	def test_1_two_nights_usd_breakfast_translation_rounding_zero_tolerance(self):
		_res, bill = self._tankhill_two_night_folio(stamp_elements=True)
		self.assertEqual(bill.grand_total, 1557624.0)
		self.assertEqual(bill.payments_total, 1557625.0)
		self.assertEqual(bill.balance, -1.0)

		view = self.settlement_difference.preview(bill)
		self.assertEqual(view["kind"], "fx")
		self.assertEqual(view["reason"], "translation_rounding")
		self.assertEqual(view["transaction_code"], "9400")
		self.assertEqual(view["residual"], -1.0)
		self.assertEqual(view["tolerance"], 0.0)
		self.assertEqual(view["foreign_currency"], "USD")
		self.assertEqual(view["foreign_charges"], 371.0)
		self.assertEqual(view["foreign_payments"], 371.0)
		self.assertTrue(view["clearable"])
		self.assertIsNone(view["reason_if_not_clearable"])

		cleared = self.settlement_difference.clear(bill.name, "kfx-clear-1", view["modified"])
		self.assertEqual(cleared["balance"], 0.0)
		self.assertEqual(cleared["transaction_code"], "9400")
		self.assertEqual(cleared["kind"], "fx")
		posted = next(c for c in bill.charges if c.name == cleared["line"])
		self.assertEqual((posted.transaction_code, posted.amount, posted.auto_posted), ("9400", 1.0, 1))
		self.assertEqual(len(self.ledger_entries), 1)
		self.assertEqual(self.ledger_entries[0]["row"]["transaction_code"], "9400")

	# ------------------------------------------------------------------
	# Test 1b: repost_boundary_addon_elements stamps contract FX (room night -> stay fallback)
	# ------------------------------------------------------------------
	def test_1b_repost_boundary_addon_elements_stamps_contract_fx(self):
		res = self._make_contract_stay("RES-REPOST-1")
		item = {
			"idempotency_key": f"pkg:{res.name}:EL-BFAST:stay:2026-12-02",
			"stay_date": "2026-12-02",
			"charge_type": "Meal Plan",
			"transaction_code": "2100",
			"package": "PKG-BB",
			"package_name": "Bed & Breakfast",
			"package_doctype": "Holiday Package",
			"element_row": "EL-BFAST",
			"element_name": "Breakfast",
			"element_type": "Meal",
			"amount": 76000,
			"gst_rate": 0,
		}

		# (a) Standing room line on stay_date supplies its stamped contract FX
		appended_room: list[dict] = []
		room_row = [{
			"contract_currency": "USD",
			"contract_fx_rate": 4198.45,
			"contract_fx_date": "2026-12-01",
			"contract_fx_stale": 0,
		}]
		with (
			patch.object(self.frappe.db, "sql", return_value=room_row),
			patch.object(self.folio, "_append_charge", side_effect=lambda folios, r, ct, line: appended_room.append(dict(line))),
			patch.object(self.folio, "save_folios", lambda folios: None),
			patch.object(self.packages, "_charge_key_standing", return_value=False),
			patch.object(self.packages, "_ensure_allowance_record", return_value="RPA-1"),
			patch.object(self.frappe.db, "get_value", return_value=None),
		):
			keys = self.packages.repost_boundary_addon_elements(res, [item])
		self.assertEqual(keys, [item["idempotency_key"]])
		self.assertEqual(len(appended_room), 1)
		self.assertEqual(appended_room[0].get("contract_currency"), "USD")
		self.assertEqual(appended_room[0].get("contract_fx_rate"), 4198.45)
		self.assertEqual(appended_room[0].get("contract_fx_date"), "2026-12-01")
		self.assertEqual(appended_room[0].get("contract_fx_stale"), 0)

		# (b) No standing room line on stay_date falls back to contract_posting_fx(res)
		appended_fb: list[dict] = []
		with (
			patch.object(self.frappe.db, "sql", return_value=[]),
			patch.object(self.folio, "_append_charge", side_effect=lambda folios, r, ct, line: appended_fb.append(dict(line))),
			patch.object(self.folio, "save_folios", lambda folios: None),
			patch.object(self.packages, "_charge_key_standing", return_value=False),
			patch.object(self.packages, "_ensure_allowance_record", return_value="RPA-2"),
			patch.object(self.frappe.db, "get_value", return_value=None),
		):
			self.packages.repost_boundary_addon_elements(res, [item])
		self.assertEqual(len(appended_fb), 1)
		self.assertEqual(appended_fb[0].get("contract_currency"), "USD")
		self.assertEqual(appended_fb[0].get("contract_fx_rate"), 4198.45)
		self.assertEqual(appended_fb[0].get("contract_fx_date"), "2026-12-01")

		# (c) Day-use and share stays leave contract FX unstamped
		for extra in ({"is_day_use": 1}, {"share_group_id": "SG-1"}):
			appended_skip: list[dict] = []
			res_skip = self._make_contract_stay(f"RES-REPOST-{next(iter(extra))}")
			for k, v in extra.items():
				res_skip[k] = v
			with (
				patch.object(self.folio, "_append_charge", side_effect=lambda folios, r, ct, line: appended_skip.append(dict(line))),
				patch.object(self.folio, "save_folios", lambda folios: None),
				patch.object(self.packages, "_charge_key_standing", return_value=False),
				patch.object(self.packages, "_ensure_allowance_record", return_value="RPA-3"),
				patch.object(self.frappe.db, "get_value", return_value=None),
			):
				self.packages.repost_boundary_addon_elements(res_skip, [item])
			self.assertIsNone(appended_skip[0].get("contract_currency"))

	# ------------------------------------------------------------------
	# Test 2: Newly posted package element carries room night's contract FX
	# ------------------------------------------------------------------
	def test_2_package_element_carries_room_night_contract_fx(self):
		res = self._make_contract_stay()
		bill = self._make_folio(reservation=res.name)
		pkg = Doc(
			doctype="Holiday Package",
			name="PKG-BB",
			package_name="Bed & Breakfast",
			folio_display_mode="Inclusive",
			elements=[
				Doc(
					name="EL-BFAST",
					element_name="Breakfast",
					element_type="Meal",
					transaction_code="2100",
					charge_type="Meal Plan",
					allowance_basis="Per Room Night",
					posting_rhythm="Every Night",
					unit_allowance=76000,
					included_in_rate=1,
					gst_rate=0,
				),
			],
		)
		fx_posted = {
			"contract_currency": "USD",
			"contract_fx_rate": 4198.45,
			"contract_fx_date": "2026-12-01",
			"contract_fx_stale": 0,
		}
		appended: list[tuple[str, dict]] = []

		def capture_append(folios, reservation, charge_type, line):
			appended.append((charge_type, dict(line)))
			bill.append("charges", line)

		with (
			patch.object(self.folio, "_append_charge", side_effect=capture_append),
			patch.object(self.folio, "_charge_posted", return_value=False),
			patch.object(self.packages, "_charge_key_standing", return_value=False),
			patch.object(self.packages, "redeemed_by_element", return_value={}),
			patch.object(self.packages, "_ensure_allowance_record", return_value="RPA-1"),
		):
			self.packages.post_package_night_split(
				res,
				pkg,
				778812,
				0,
				"2026-12-01",
				folios={bill.name: bill},
				room_desc="Room 101",
				fx_posted=fx_posted,
			)

		self.assertEqual(len(appended), 2)
		room_line = next(line for ct, line in appended if ct == "Room")
		elem_line = next(line for ct, line in appended if ct == "Meal Plan")
		self.assertEqual(room_line["amount"], 702812.0)
		self.assertEqual(elem_line["amount"], 76000.0)
		for field in ("contract_currency", "contract_fx_rate", "contract_fx_date", "contract_fx_stale"):
			self.assertEqual(elem_line.get(field), room_line.get(field), f"Mismatch on {field}")
		self.assertEqual(
			(elem_line["contract_currency"], elem_line["contract_fx_rate"], elem_line["contract_fx_date"]),
			("USD", 4198.45, "2026-12-01"),
		)

		# Home-currency stay (no fx_posted) must leave element unstamped
		appended.clear()
		bill_home = self._make_folio("FOL-HOME-1", reservation=res.name)
		with (
			patch.object(self.folio, "_append_charge", side_effect=capture_append),
			patch.object(self.folio, "_charge_posted", return_value=False),
			patch.object(self.packages, "_charge_key_standing", return_value=False),
			patch.object(self.packages, "redeemed_by_element", return_value={}),
			patch.object(self.packages, "_ensure_allowance_record", return_value="RPA-2"),
		):
			self.packages.post_package_night_split(
				res,
				pkg,
				778812,
				0,
				"2026-12-02",
				folios={bill_home.name: bill_home},
				room_desc="Room 101",
				fx_posted={},
			)
		elem_home = next(line for ct, line in appended if ct == "Meal Plan")
		self.assertNotIn("contract_currency", elem_home)
		self.assertNotIn("contract_fx_rate", elem_home)

	# ------------------------------------------------------------------
	# Test 3: Legacy unstamped package element inherits contract FX in _foreign
	# ------------------------------------------------------------------
	def test_3_legacy_package_element_inherits_contract_fx_in_foreign(self):
		res, bill = self._tankhill_two_night_folio(stamp_elements=False)
		elem_rows = [c for c in bill.charges if c.charge_type == "Meal Plan"]
		self.assertTrue(elem_rows)
		for row in elem_rows:
			self.assertIsNone(row.get("contract_currency"))
			self.assertTrue(row.idempotency_key.startswith(f"pkg:{res.name}:EL-BFAST:"))

		foreign = self.settlement_difference._foreign(
			bill,
			self.settlement_difference._active(bill),
			self.settlement_difference._active_payments(bill, "UGX"),
			"UGX",
		)
		self.assertEqual(foreign["foreign_currency"], "USD")
		self.assertEqual(foreign["foreign_charges"], 371.0)
		self.assertEqual(foreign["foreign_payments"], 371.0)
		self.assertEqual(foreign["posting_rate"], 4198.45)
		self.assertEqual(foreign["payment_rate"], 4198.45)

		view = self.settlement_difference.preview(bill)
		self.assertEqual(view["kind"], "fx")
		self.assertEqual(view["reason"], "translation_rounding")
		self.assertEqual(view["residual"], -1.0)
		self.assertTrue(view["clearable"])

		# A manual unstamped Misc line (not pkg:<res>:<el>:<date>) must NOT inherit contract FX
		bill.append(
			"charges",
			{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"reservation": res.name,
				"charge_type": "Misc",
				"description": "Minibar",
				"qty": 1,
				"rate": 10000,
				"amount": 10000,
				"gst_rate": 0,
				"auto_posted": 0,
			},
		)
		self.folio._recalculate(bill)
		self.assertEqual(
			self.settlement_difference._foreign(
				bill,
				self.settlement_difference._active(bill),
				self.settlement_difference._active_payments(bill, "UGX"),
				"UGX",
			),
			{},
		)

	# ------------------------------------------------------------------
	# Test 4: Genuine rate movement / over-bound residual stays governed by K2 tolerances
	# ------------------------------------------------------------------
	def test_4_genuine_rate_movement_and_over_bound_not_translation_rounding(self):
		# (a) Rate movement leaving -500 UGX (payment rate differs from contract rate)
		_res_a, bill_a = self._tankhill_two_night_folio(
			payment_amount=1558124,
			payment_fx_amount=371.00,
			payment_rate=4199.795148248,
		)
		view_a = self.settlement_difference.preview(bill_a)
		self.assertEqual(view_a["kind"], "fx")
		self.assertEqual(view_a["residual"], -500.0)
		self.assertIsNone(view_a["reason"])
		self.assertFalse(view_a["clearable"])

		# (b) Small rate movement leaving -11 UGX (below bound, but payment rate != contract rate)
		_res_b, bill_b = self._tankhill_two_night_folio(
			payment_amount=1557635,
			payment_fx_amount=371.00,
			payment_rate=4198.48,
		)
		view_b = self.settlement_difference.preview(bill_b)
		self.assertEqual(view_b["kind"], "fx")
		self.assertIsNone(view_b["reason"])
		self.assertFalse(view_b["clearable"])

		# (c) Same stated rate, but residual -500 UGX exceeds mathematical rounding bound (~23.49 UGX)
		_res_c, bill_c = self._tankhill_two_night_folio(
			payment_amount=1558124,
			payment_fx_amount=371.00,
			payment_rate=4198.45,
		)
		view_c = self.settlement_difference.preview(bill_c)
		self.assertEqual(view_c["kind"], "fx")
		self.assertIsNone(view_c["reason"])
		self.assertFalse(view_c["clearable"])

		# (d) Still governed by K2 tolerances when explicitly configured
		self._set_setting("fx_difference_amount", 500)
		self._set_setting("fx_difference_pct", 1)
		view_a_tol = self.settlement_difference.preview(bill_a)
		self.assertTrue(view_a_tol["clearable"])
		self.assertIsNone(view_a_tol["reason"])

	# ------------------------------------------------------------------
	# Test 5: Mixed tender (USD 300 + UGX remainder) stays {} with explanatory reason
	# ------------------------------------------------------------------
	def test_5_mixed_tender_stays_empty_with_explanatory_reason(self):
		_res, bill = self._tankhill_two_night_folio(
			payment_fx_amount=300.00,
			payment_amount=1259535,
			payment_rate=4198.45,
			extra_payments=(
				{
					"posting_date": self.bd,
					"mode": "Cash",
					"payment_kind": "Payment",
					"currency": "UGX",
					"fx_amount": 298090,
					"exchange_rate": 1,
					"amount": 298090,
				},
			),
		)
		self.assertEqual(bill.balance, -1.0)
		foreign = self.settlement_difference._foreign(
			bill,
			self.settlement_difference._active(bill),
			self.settlement_difference._active_payments(bill, "UGX"),
			"UGX",
		)
		self.assertEqual(foreign, {})

		view = self.settlement_difference.preview(bill)
		self.assertEqual(view["kind"], "fx")
		self.assertIsNone(view["foreign_currency"])
		self.assertIsNone(view["reason"])
		self.assertFalse(view["clearable"])
		self.assertIn("KMR-SET-001", view["reason_if_not_clearable"])
		self.assertIn("Mixed currencies", view["reason_if_not_clearable"])

	# ------------------------------------------------------------------
	# Test 6: Checkout with auto_clear_fx_difference_at_checkout = 1 posts 9400 and succeeds
	# ------------------------------------------------------------------
	def test_6_checkout_auto_clear_on_posts_9400_and_succeeds(self):
		self._set_setting("auto_clear_fx_difference_at_checkout", 1)
		res, bill = self._tankhill_two_night_folio(stamp_elements=True)
		self.assertEqual(bill.balance, -1.0)

		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			out = self.api.check_out(res.name)

		self.assertTrue(out["ok"])
		self.assertEqual(res.status, "Checked Out")
		self.assertEqual(bill.balance, 0.0)
		lines_9400 = [c for c in bill.charges if c.get("transaction_code") == "9400"]
		self.assertEqual(len(lines_9400), 1)
		self.assertEqual(lines_9400[0].amount, 1.0)
		self.assertEqual(lines_9400[0].charge_type, "Exchange Difference")

		# Debit residual (+1 UGX) also auto-clears cleanly via 9400
		res_pos, bill_pos = self._tankhill_two_night_folio(
			stamp_elements=True,
			room_night_amount=702813,
			payment_amount=1557625,
		)
		self.assertEqual(bill_pos.balance, 1.0)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			out_pos = self.api.check_out(res_pos.name)
		self.assertTrue(out_pos["ok"])
		self.assertEqual(bill_pos.balance, 0.0)
		lines_pos_9400 = [c for c in bill_pos.charges if c.get("transaction_code") == "9400"]
		self.assertEqual(len(lines_pos_9400), 1)
		self.assertEqual(lines_pos_9400[0].amount, -1.0)

	# ------------------------------------------------------------------
	# Test 7: Checkout with auto_clear_fx_difference_at_checkout = 0 refuses with KMR-SET-003
	# ------------------------------------------------------------------
	def test_7_checkout_auto_clear_off_refuses_with_kmr_set_003(self):
		self._set_setting("auto_clear_fx_difference_at_checkout", 0)
		res, bill = self._tankhill_two_night_folio(stamp_elements=True)
		self.assertEqual(bill.balance, -1.0)

		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx:
				self.api.check_out(res.name)
		msg = str(ctx.exception)
		self.assertIn("KMR-SET-003", msg)
		self.assertIn("The guest is owed UGX 1 from exchange rounding", msg)
		self.assertIn("Clear UGX 1 & continue on the check-out sheet", msg)
		self.assertIn("The stay is still checked in.", msg)
		self.assertNotIn("Folio \u2192 Settlement difference", msg)
		self.assertIn("9400", msg)
		self.assertEqual(res.status, "Checked In")
		self.assertEqual(bill.balance, -1.0)

		# Debit residual (+1 UGX) uses owed polarity with KMR-SET-003
		res_pos, bill_pos = self._tankhill_two_night_folio(
			stamp_elements=True,
			room_night_amount=702813,
			payment_amount=1557625,
		)
		self.assertEqual(bill_pos.balance, 1.0)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_pos:
				self.api.check_out(res_pos.name)
		msg_pos = str(ctx_pos.exception)
		self.assertIn("KMR-SET-003", msg_pos)
		self.assertIn("UGX 1 is still owed from exchange rounding", msg_pos)
		self.assertIn("Clear UGX 1 & continue on the check-out sheet", msg_pos)
		self.assertIn("The stay is still checked in.", msg_pos)
		self.assertNotIn("Folio \u2192 Settlement difference", msg_pos)
		self.assertIn("9400", msg_pos)

		# Genuine rate movement inside configured FX tolerance (NOT translation_rounding)
		# must say "from an exchange-rate difference", never "from exchange rounding"
		self._set_setting("fx_difference_amount", 1000)
		self._set_setting("fx_difference_pct", 1)
		res_fx_ref, _bill_fx_ref = self._tankhill_two_night_folio(
			stamp_elements=True,
			payment_amount=1558200,
			payment_rate=4200.0,
		)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_fx_ref:
				self.api.check_out(res_fx_ref.name)
		msg_fx_ref = str(ctx_fx_ref.exception)
		self.assertIn("KMR-SET-003", msg_fx_ref)
		self.assertIn("The guest is owed UGX 576 from an exchange-rate difference", msg_fx_ref)
		self.assertNotIn("from exchange rounding", msg_fx_ref)
		self.assertIn("Clear UGX 576 & continue on the check-out sheet", msg_fx_ref)
		self.assertIn("The stay is still checked in.", msg_fx_ref)

		res_fx_owed, _bill_fx_owed = self._tankhill_two_night_folio(
			stamp_elements=True,
			payment_amount=1557048,
			payment_rate=4196.894878706,
		)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_fx_owed:
				self.api.check_out(res_fx_owed.name)
		msg_fx_owed = str(ctx_fx_owed.exception)
		self.assertIn("KMR-SET-003", msg_fx_owed)
		self.assertIn("UGX 576 is still owed from an exchange-rate difference", msg_fx_owed)
		self.assertNotIn("from exchange rounding", msg_fx_owed)
		self.assertIn("Clear UGX 576 & continue on the check-out sheet", msg_fx_owed)
		self.assertIn("The stay is still checked in.", msg_fx_owed)
		self._set_setting("fx_difference_amount", 0)
		self._set_setting("fx_difference_pct", 0)

		# Genuine non-FX balance due keeps existing generic checkout refusal intact
		res_dom = self._make_contract_stay("RES-DOM-1")
		self._make_folio(
			"FOL-DOM-1",
			reservation=res_dom.name,
			charges=[{
				"posting_date": self.bd,
				"stay_date": self.bd,
				"reservation": res_dom.name,
				"charge_type": "Room",
				"description": "Room 101",
				"qty": 1,
				"rate": 50000,
				"amount": 50000,
				"gst_rate": 0,
			}],
			payments=[],
		)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_dom:
				self.api.check_out(res_dom.name)
		msg_dom = str(ctx_dom.exception)
		self.assertNotIn("KMR-SET-003", msg_dom)
		self.assertIn("Cannot check out: UGX 50,000 is still owed.", msg_dom)

	# ------------------------------------------------------------------
	# Test 8: Checkout when no 9400 Transaction Code exists (Tankhill pre-S-SET-CARRY)
	# ------------------------------------------------------------------
	def test_8_checkout_missing_9400_refuses_with_kmr_set_003_finance_next_step(self):
		self._remove_9400()
		for auto_clear in (0, 1):
			with self.subTest(auto_clear=auto_clear):
				self._set_setting("auto_clear_fx_difference_at_checkout", auto_clear)
				res, bill = self._tankhill_two_night_folio(stamp_elements=True)

				view = self.settlement_difference.preview(bill)
				self.assertEqual(view["kind"], "fx")
				self.assertEqual(view["reason"], "translation_rounding")
				self.assertFalse(view["clearable"])
				self.assertIsNone(view["gl_code"])
				self.assertIn("Exchange Difference", view["reason_if_not_clearable"])
				self.assertIn("9400", view["reason_if_not_clearable"])
				self.assertIn("Finance", view["reason_if_not_clearable"])

				with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
					with self.assertRaises(self.frappe.ValidationError) as ctx:
						self.api.check_out(res.name)
				msg = str(ctx.exception)
				self.assertIn("KMR-SET-003", msg)
				self.assertIn("The guest is owed UGX 1 from exchange rounding", msg)
				self.assertIn("Exchange Difference posting (9400)", msg)
				self.assertIn("Ask Finance to enable Exchange Difference (9400)", msg)
				self.assertIn("Clear UGX 1 & continue on the check-out sheet", msg)
				self.assertIn("The stay is still checked in.", msg)
				self.assertNotIn("Folio \u2192 Settlement difference", msg)
				self.assertEqual(res.status, "Checked In")

		# Also verify debit polarity when 9400 is missing
		self._set_setting("auto_clear_fx_difference_at_checkout", 1)
		res_pos, _bill_pos = self._tankhill_two_night_folio(
			stamp_elements=True,
			room_night_amount=702813,
			payment_amount=1557625,
		)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_pos:
				self.api.check_out(res_pos.name)
		msg_pos = str(ctx_pos.exception)
		self.assertIn("KMR-SET-003", msg_pos)
		self.assertIn("UGX 1 is still owed from exchange rounding", msg_pos)
		self.assertIn("Exchange Difference posting (9400)", msg_pos)
		self.assertIn("Ask Finance to enable Exchange Difference (9400)", msg_pos)
		self.assertIn("Clear UGX 1 & continue on the check-out sheet", msg_pos)
		self.assertIn("The stay is still checked in.", msg_pos)
		self.assertNotIn("Folio \u2192 Settlement difference", msg_pos)

		# Genuine rate movement inside configured FX tolerance when 9400 is missing
		self._set_setting("fx_difference_amount", 1000)
		self._set_setting("fx_difference_pct", 1)
		res_fx_ref, _ = self._tankhill_two_night_folio(
			stamp_elements=True,
			payment_amount=1558200,
			payment_rate=4200.0,
		)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_fx_ref:
				self.api.check_out(res_fx_ref.name)
		msg_fx_ref = str(ctx_fx_ref.exception)
		self.assertIn("KMR-SET-003", msg_fx_ref)
		self.assertIn("The guest is owed UGX 576 from an exchange-rate difference", msg_fx_ref)
		self.assertNotIn("from exchange rounding", msg_fx_ref)
		self.assertIn("Ask Finance to enable Exchange Difference (9400)", msg_fx_ref)
		self.assertIn("Clear UGX 576 & continue on the check-out sheet", msg_fx_ref)
		self.assertIn("The stay is still checked in.", msg_fx_ref)

		res_fx_owed, _ = self._tankhill_two_night_folio(
			stamp_elements=True,
			payment_amount=1557048,
			payment_rate=4196.894878706,
		)
		with patch.object(self.folio, "post_remaining_nights", lambda d: 0):
			with self.assertRaises(self.frappe.ValidationError) as ctx_fx_owed:
				self.api.check_out(res_fx_owed.name)
		msg_fx_owed = str(ctx_fx_owed.exception)
		self.assertIn("KMR-SET-003", msg_fx_owed)
		self.assertIn("UGX 576 is still owed from an exchange-rate difference", msg_fx_owed)
		self.assertNotIn("from exchange rounding", msg_fx_owed)
		self.assertIn("Ask Finance to enable Exchange Difference (9400)", msg_fx_owed)
		self.assertIn("Clear UGX 576 & continue on the check-out sheet", msg_fx_owed)
		self.assertIn("The stay is still checked in.", msg_fx_owed)
		self._set_setting("fx_difference_amount", 0)
		self._set_setting("fx_difference_pct", 0)

	# ------------------------------------------------------------------
	# Test 9: reconcile_linked_difference keeps translation_rounding clearing at tolerance 0
	# ------------------------------------------------------------------
	def test_9_reconcile_linked_difference_preserves_translation_rounding_clearing(self):
		_res, bill = self._tankhill_two_night_folio(stamp_elements=True)
		view = self.settlement_difference.preview(bill)
		self.assertTrue(view["clearable"])
		cleared = self.settlement_difference.clear(bill.name, "kfx-recon-1", view["modified"])
		orig_payment = bill.payments[0]
		replacement = _ChildRow({
			"name": "FP-REPL-1",
			"posting_date": self.bd,
			"mode": "Card",
			"payment_kind": "Payment",
			"currency": "USD",
			"fx_amount": 371.00,
			"exchange_rate": 4198.45,
			"amount": 1557625,
		})
		reversal = self.settlement_difference.reconcile_linked_difference(
			bill, orig_payment, replacement=replacement
		)
		self.assertIsNone(reversal)
		clearing_line = next(c for c in bill.charges if c.name == cleared["line"])
		self.assertEqual(json.loads(clearing_line.settlement_payment_rows), ["FP-REPL-1"])

	# ------------------------------------------------------------------
	# Test 10: All 8 backend translation CSVs cover new K-FX-CLEAR / KMR-SET-003 strings
	# ------------------------------------------------------------------
	def test_10_translations_cover_all_8_locales_and_stay_white_label_clean(self):
		for lang in LOCALES:
			path = TRANSLATIONS_DIR / f"{lang}.csv"
			self.assertTrue(path.is_file(), f"Missing {path}")
			with path.open(encoding="utf-8", newline="") as handle:
				rows = [row for row in csv.reader(handle) if row]
			for lineno, row in enumerate(rows, 1):
				self.assertEqual(len(row), 2, f"{lang}.csv:{lineno} must have exactly 2 columns")
			messages = {row[0]: row[1] for row in rows}
			for key in NEW_TRANSLATION_KEYS:
				with self.subTest(locale=lang, key=key):
					translated = messages.get(key, "")
					self.assertTrue(translated.strip(), f"Missing {lang} translation for {key!r}")
					self.assertEqual(
						re.findall(r"\{[^{}]*\}", translated),
						re.findall(r"\{[^{}]*\}", key),
					)
					self.assertIsNone(
						FORBIDDEN_VENDOR.search(translated),
						f"Vendor leak in {lang}.csv for {key!r}: {translated!r}",
					)


if __name__ == "__main__":
	import unittest
	unittest.main()
