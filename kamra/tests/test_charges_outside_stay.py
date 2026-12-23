"""K-S3: Night-Audit orphan detection check (`charges_outside_stay`).

Covers K3-09 and K3-10 (siteless unit tests + MariaDB/Frappe bench integration tests):
- K3-09: check_charges_outside_stay lists standing auto-posted night charges outside
         [check_in_date, check_out_date) and ignores departure/arrival fixed charges,
         manual/outlet/pkgover charges, voided pairs, day-use charges, and historical closed stays.
- K3-10: na_block_charges_outside_stay=1 (default) blocks close and can be acknowledged by
         Night Auditor / Finance / Accounts Manager / Hotel Admin (K-NA-SOD refuses Front Desk
         with KMR-NA-001 and Kamra Agent with KMR-NA-004); setting=0 warns without blocking.
- Backend translations parity across all 8 CSV catalogues and white-label compliance.
"""

from __future__ import annotations

import ast
import csv
import datetime as dt
import importlib
import re
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import kamra

ROOT = Path(__file__).resolve().parents[2]
TRANSLATIONS_DIR = ROOT / "kamra" / "translations"
FORBIDDEN_VENDOR_RE = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|HUF|Tridz|BuildSuite)(?![a-z0-9])", re.I
)


class _AttrDict(dict):
	def __getattr__(self, key):
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		self[key] = value


def _parse_date(val) -> dt.date:
	if isinstance(val, dt.datetime):
		return val.date()
	if isinstance(val, dt.date):
		return val
	return dt.date.fromisoformat(str(val)[:10])


def _add_days(val, days: int) -> dt.date:
	return _parse_date(val) + dt.timedelta(days=int(days))


@contextmanager
def _isolated_kamra_modules(stubs: dict[str, ModuleType], reload_names: tuple[str, ...]):
	saved_sys = dict(sys.modules)
	saved_kamra = dict(kamra.__dict__)
	try:
		for name in reload_names:
			sys.modules.pop(name, None)
		for name, mod in stubs.items():
			sys.modules[name] = mod
			if name.startswith("kamra.") and "." not in name[6:]:
				setattr(kamra, name[6:], mod)
		loaded = {}
		for name in reload_names:
			mod = importlib.import_module(name)
			loaded[name] = mod
			if name.startswith("kamra.") and "." not in name[6:]:
				setattr(kamra, name[6:], mod)
		yield loaded
	finally:
		for key in list(sys.modules):
			if key not in saved_sys:
				sys.modules.pop(key, None)
		sys.modules.update(saved_sys)
		for key in list(kamra.__dict__):
			if key not in saved_kamra:
				delattr(kamra, key)
		for key, val in saved_kamra.items():
			setattr(kamra, key, val)


def _orphan_sql_row(**overrides):
	base = {
		"charge": "FC-ORPH-1",
		"folio": "FOLIO-CR-101",
		"folio_status": "Open",
		"invoice_number": "",
		"sales_invoice": "",
		"reservation": "RES-CR-101",
		"reservation_status": "Checked In",
		"guest_name": "Amara Osei",
		"room": "RM-201",
		"check_in_date": "2031-05-05",
		"check_out_date": "2031-05-10",
		"charge_type": "Room",
		"stay_date": "2031-05-10",
		"posting_date": "2031-05-08",
		"amount": 400000.0,
		"gst_rate": 0.0,
		"gst_amount": 0.0,
		"tax_as_posted": 0,
		"total": 400000.0,
		"auto_posted": 1,
		"idempotency_key": "",
		"fixed_charge_key": "",
		"native_pos_order": "",
		"source_ref": "",
		"reversal_of": "",
		"folio_balance": 400000.0,
		"folio_grand_total": 400000.0,
	}
	base.update(overrides)
	return _AttrDict(base)


class TestChargesOutsideStaySiteless(unittest.TestCase):
	def setUp(self):
		super().setUp()
		self._saved_sys_modules = dict(sys.modules)
		self._saved_kamra_attrs = dict(kamra.__dict__)

	def tearDown(self):
		for key in list(sys.modules):
			if key not in self._saved_sys_modules:
				sys.modules.pop(key, None)
		sys.modules.update(self._saved_sys_modules)
		for key in list(kamra.__dict__):
			if key not in self._saved_kamra_attrs:
				delattr(kamra, key)
		for key, val in self._saved_kamra_attrs.items():
			setattr(kamra, key, val)
		super().tearDown()

	def _load_night_audit(self, *, sql_rows=None, block_setting=1, user="auditor@cedarridge.test",
	                      roles=None, agent_origin=False):
		class _HarnessValError(Exception):
			pass

		class _HarnessPermError(Exception):
			pass

		sql_rows = list(sql_rows or [])
		roles = list(roles or ["Night Auditor"])
		captured_sql: list[str] = []

		frappe_mod = ModuleType("frappe")
		frappe_mod.ValidationError = _HarnessValError
		frappe_mod.PermissionError = _HarnessPermError
		frappe_mod.TimestampMismatchError = type("TimestampMismatchError", (Exception,), {})
		frappe_mod.DoesNotExistError = type("DoesNotExistError", (Exception,), {})
		frappe_mod.DuplicateEntryError = type("DuplicateEntryError", (Exception,), {})
		frappe_mod._ = lambda s: s
		frappe_mod._dict = _AttrDict
		frappe_mod.session = SimpleNamespace(user=user)
		frappe_mod.flags = _AttrDict(kamra_agent_call=agent_origin)
		frappe_mod.local = SimpleNamespace(response={}, message_log=[])
		frappe_mod.whitelist = lambda *a, **kw: (lambda fn: fn)
		frappe_mod.get_roles = lambda u=None: list(roles)
		frappe_mod.has_permission = lambda *a, **kw: True
		frappe_mod.get_meta = lambda dt_name: SimpleNamespace(has_field=lambda f: False)
		frappe_mod.throw = lambda msg, exc=None, title=None: (_ for _ in ()).throw((exc or _HarnessValError)(msg))
		frappe_mod.get_all = lambda *a, **kw: []

		def _sql(query, params=None, as_dict=False):
			captured_sql.append(query)
			if "tabFolio Charge" in query:
				return list(sql_rows)
			return []

		frappe_mod.db = SimpleNamespace(
			sql=_sql,
			get_value=lambda dt_name, name, field=None, as_dict=False, for_update=False: (
				"201" if dt_name == "Room" else (name if field == "full_name" else None)
			),
			exists=lambda *a, **kw: False,
			count=lambda *a, **kw: 0,
		)

		frappe_utils = ModuleType("frappe.utils")
		frappe_utils.add_days = _add_days
		frappe_utils.cint = lambda v: int(float(v or 0))
		frappe_utils.flt = lambda v: float(v or 0)
		frappe_utils.getdate = _parse_date
		frappe_utils.now_datetime = lambda: dt.datetime(2031, 5, 10, 23, 0, 0)
		frappe_utils.nowdate = lambda: "2031-05-10"

		audit_run_access = ModuleType("kamra.audit_run_access")
		audit_run_access.READ_ONLY_ROLES = ()
		audit_run_access.load_for_operation = lambda name: _AttrDict(name=name, acknowledgements="[]")
		audit_run_access.save_for_operation = lambda doc: None

		authz_mod = ModuleType("kamra.authz")
		authz_mod.ADMIN = ("System Manager", "Administrator", "Hotel Admin")
		authz_mod.require_roles = lambda *r, **kw: (lambda fn: fn)
		authz_mod.assert_property_access = lambda p: None

		labels_mod = ModuleType("kamra.labels")
		labels_mod.room_type_label = lambda rt, p=None: rt

		outlet_checks_mod = ModuleType("kamra.outlet_checks")
		outlet_checks_mod.pack_outlet_cache = lambda: (lambda fn: fn)

		settings_mod = ModuleType("kamra.settings")
		settings_mod.get_setting = lambda p, k, default=None: (
			block_setting if k == "na_block_charges_outside_stay" else default
		)

		ledger_mod = ModuleType("kamra.ledger")
		ledger_mod._currency_places = lambda p: 0
		ledger_mod._round_currency = lambda v, places=0: float(v)

		folio_mod = ModuleType("kamra.folio")
		folio_mod.NOT_VOIDED = (
			"(IFNULL(fc.reversal_of, '') = '' AND NOT EXISTS "
			"(SELECT 1 FROM `tabFolio Charge` v WHERE v.parent = fc.parent AND v.reversal_of = fc.name))"
		)
		folio_mod.sales_invoice_field = lambda: []
		folio_mod._line_tax = lambda r, amt: amt * 0

		ap_mod = ModuleType("kamra.approval_policy")
		ap_mod.is_agent_origin = lambda: bool(agent_origin or "Kamra Agent" in roles)
		ap_mod.GATES = ()

		crs_mod = ModuleType("kamra.crs")
		crs_mod.assert_property_access = lambda p: None

		savings_mod = ModuleType("kamra.savings")
		savings_mod.log_action = lambda *a, **kw: "LOG-1"

		bd_mod = ModuleType("kamra.business_date")
		bd_mod.get_business_date = lambda p: "2031-05-10"
		bd_mod.ensure_business_date = lambda p: "2031-05-10"

		stubs = {
			"frappe": frappe_mod,
			"frappe.utils": frappe_utils,
			"kamra.audit_run_access": audit_run_access,
			"kamra.authz": authz_mod,
			"kamra.labels": labels_mod,
			"kamra.outlet_checks": outlet_checks_mod,
			"kamra.settings": settings_mod,
			"kamra.ledger": ledger_mod,
			"kamra.folio": folio_mod,
			"kamra.approval_policy": ap_mod,
			"kamra.crs": crs_mod,
			"kamra.savings": savings_mod,
			"kamra.business_date": bd_mod,
		}
		return stubs, captured_sql

	# K3-09
	def test_k3_09_check_registration_and_orphan_filtering(self):
		# Mix of real orphans and lines that MUST be excluded
		rows = [
			# Included: standing auto-posted Room night outside [May 5, May 10)
			_orphan_sql_row(charge="FC-ROOM-OUT", charge_type="Room", stay_date="2031-05-10"),
			# Included: standing auto-posted Room Levy outside window
			_orphan_sql_row(charge="FC-LEVY-OUT", charge_type="Room Levy", stay_date="2031-05-10", amount=20000.0, total=20000.0),
			# Included: package element (even with charge_type='Allowance') outside window
			_orphan_sql_row(charge="FC-PKG-OUT", charge_type="Allowance", idempotency_key="pkg:RES-CR-101:EL-1:2031-05-10", stay_date="2031-05-10", amount=50000.0, total=50000.0),
			# Included: nightly fixed charge outside window
			_orphan_sql_row(charge="FC-FIX-OUT", charge_type="Misc", fixed_charge_key="fc:RES-CR-101:ROW-1:2031-05-10", stay_date="2031-05-10", amount=30000.0, total=30000.0),
			# Included: Checked Out stay with Open folio
			_orphan_sql_row(charge="FC-CO-OPEN", reservation="RES-CR-102", reservation_status="Checked Out", folio="FOLIO-CR-102", folio_status="Open", stay_date="2031-05-10"),
			# Excluded: departure fixed charge on check_out_date (F4)
			_orphan_sql_row(charge="FC-DEP", charge_type="Misc", fixed_charge_key="fc:RES-CR-101:ROW-2:departure", stay_date="2031-05-10"),
			# Excluded: arrival fixed charge
			_orphan_sql_row(charge="FC-ARR", charge_type="Misc", fixed_charge_key="fc:RES-CR-101:ROW-3:arrival", stay_date="2031-05-04"),
			# Excluded: manual charge (auto_posted=0)
			_orphan_sql_row(charge="FC-MANUAL", charge_type="Room", auto_posted=0, stay_date="2031-05-10"),
			# Excluded: outlet / POS charge
			_orphan_sql_row(charge="FC-POS", charge_type="Food & Beverage", native_pos_order="POS-001", stay_date="2031-05-10"),
			# Excluded: pkgover overage
			_orphan_sql_row(charge="FC-OVER", charge_type="Misc", idempotency_key="pkgover:RES-CR-101:EL-1:2031-05-10", stay_date="2031-05-10"),
			# Excluded: standing charge INSIDE stay window
			_orphan_sql_row(charge="FC-IN-WIN", charge_type="Room", stay_date="2031-05-09"),
			# Excluded: day-use stay (check_in == check_out) on check_in_date
			_orphan_sql_row(charge="FC-DAYUSE", check_in_date="2031-05-10", check_out_date="2031-05-10", stay_date="2031-05-10"),
			# Excluded: historical Checked Out stay with Closed folio
			_orphan_sql_row(charge="FC-HIST-CLOSED", reservation="RES-CR-103", reservation_status="Checked Out", folio="FOLIO-CR-103", folio_status="Closed", stay_date="2031-05-10"),
			# Excluded: Cancelled stay
			_orphan_sql_row(charge="FC-CANCELLED", reservation="RES-CR-104", reservation_status="Cancelled", stay_date="2031-05-10"),
		]
		stubs, captured_sql = self._load_night_audit(sql_rows=rows, block_setting=1)
		with _isolated_kamra_modules(stubs, ("kamra.stay_window", "kamra.night_audit")) as mods:
			na = mods["kamra.night_audit"]
			self.assertEqual(na.BLOCKABLE.get("charges_outside_stay"), "na_block_charges_outside_stay")
			self.assertIn("charges_outside_stay", na.ORDER)
			folios_step = next(checks for key, _title, checks in na.STEPS if key == "folios")
			self.assertIn("charges_outside_stay", folios_step)
			self.assertTrue(hasattr(na, "check_charges_outside_stay"))

			check = na.check_charges_outside_stay("Cedar Ridge Hotel", "2031-05-10")

		self.assertEqual(check["key"], "charges_outside_stay")
		self.assertEqual(check["severity"], "block")
		found = [item["charge"] for item in check["items"]]
		self.assertEqual(
			found,
			["FC-ROOM-OUT", "FC-LEVY-OUT", "FC-PKG-OUT", "FC-FIX-OUT", "FC-CO-OPEN"],
		)
		# Verify SQL itself enforces NOT_VOIDED and auto_posted=1
		self.assertTrue(any("reversal_of" in q and "auto_posted = 1" in q for q in captured_sql))

	# K3-10
	def test_k3_10_setting_on_blocks_and_acknowledges_setting_off_warns(self):
		# Verify setting registered in kamra/settings.py with default=1
		stubs_s, _ = self._load_night_audit()
		stubs_s.pop("kamra.settings", None)
		with _isolated_kamra_modules(stubs_s, ("kamra.settings",)) as mods:
			settings_mod = mods["kamra.settings"]
			pair = settings_mod.SETTINGS.get("na_block_charges_outside_stay")
			self.assertIsNotNone(pair, "na_block_charges_outside_stay must be registered in kamra/settings.py")
			_, entry = pair
			self.assertEqual(entry.type, "check")
			self.assertEqual(entry.default, 1)

		orphan = [_orphan_sql_row(charge="FC-ORPH-BLK")]

		# Setting ON -> severity == "block", included in open_blockers, Night Auditor can acknowledge
		stubs_on, _ = self._load_night_audit(sql_rows=orphan, block_setting=1, roles=["Night Auditor"])
		with _isolated_kamra_modules(stubs_on, ("kamra.stay_window", "kamra.night_audit")) as mods:
			na = mods["kamra.night_audit"]
			chk_on = na.check_charges_outside_stay("Cedar Ridge Hotel", "2031-05-10")
			self.assertEqual(chk_on["severity"], "block")
			self.assertEqual([c["key"] for c in na.open_blockers([chk_on])], ["charges_outside_stay"])
			# Night Auditor can acknowledge
			with (
				patch.object(na, "run_checks", return_value=[chk_on]),
				patch.object(na, "_reviewed_business_date", return_value="2031-05-10"),
				patch.object(na, "_draft", return_value="NAR-DRAFT-1"),
			):
				ack = na.eod_acknowledge("Cedar Ridge Hotel", "charges_outside_stay", "Finance notified to credit tomorrow", business_date="2031-05-10")
				self.assertEqual(ack["acknowledgement"]["key"], "charges_outside_stay")

		# Front Desk refused KMR-NA-001
		stubs_fd, _ = self._load_night_audit(sql_rows=orphan, block_setting=1, user="desk@cedarridge.test", roles=["Front Desk"])
		with _isolated_kamra_modules(stubs_fd, ("kamra.stay_window", "kamra.night_audit")) as mods:
			na = mods["kamra.night_audit"]
			with self.assertRaises(stubs_fd["frappe"].PermissionError) as ctx:
				na.eod_acknowledge("Cedar Ridge Hotel", "charges_outside_stay", "Trying desk override", business_date="2031-05-10")
			self.assertIn("KMR-NA-001", str(ctx.exception))

		# Kamra Agent refused KMR-NA-004
		stubs_ag, _ = self._load_night_audit(sql_rows=orphan, block_setting=1, user="agent@cedarridge.test", roles=["Kamra Agent"], agent_origin=True)
		with _isolated_kamra_modules(stubs_ag, ("kamra.stay_window", "kamra.night_audit")) as mods:
			na = mods["kamra.night_audit"]
			with self.assertRaises(stubs_ag["frappe"].PermissionError) as ctx:
				na.eod_acknowledge("Cedar Ridge Hotel", "charges_outside_stay", "Agent override attempt", business_date="2031-05-10")
			self.assertIn("KMR-NA-004", str(ctx.exception))

		# Setting OFF -> severity == "warn", NOT in open_blockers
		stubs_off, _ = self._load_night_audit(sql_rows=orphan, block_setting=0, roles=["Night Auditor"])
		with _isolated_kamra_modules(stubs_off, ("kamra.stay_window", "kamra.night_audit")) as mods:
			na = mods["kamra.night_audit"]
			chk_off = na.check_charges_outside_stay("Cedar Ridge Hotel", "2031-05-10")
			self.assertEqual(chk_off["severity"], "warn")
			self.assertEqual(chk_off["count"], 1)
			self.assertEqual(na.open_blockers([chk_off]), [])

	def test_p1_2_check_charges_outside_stay_uses_static_sql_no_format_injection(self):
		"""Semgrep frappe-sql-format-injection guard: check_charges_outside_stay must pass a static SQL literal."""
		src = (ROOT / "kamra" / "night_audit.py").read_text(encoding="utf-8")
		tree = ast.parse(src)
		fn = next(
			node for node in tree.body
			if isinstance(node, ast.FunctionDef) and node.name == "check_charges_outside_stay"
		)
		sql_calls = [
			node for node in ast.walk(fn)
			if isinstance(node, ast.Call)
			and isinstance(node.func, ast.Attribute)
			and node.func.attr == "sql"
		]
		self.assertTrue(sql_calls, "Expected at least one frappe.db.sql call in check_charges_outside_stay")
		for call in sql_calls:
			first_arg = call.args[0] if call.args else None
			self.assertIsInstance(
				first_arg,
				ast.Constant,
				"frappe.db.sql in check_charges_outside_stay must receive a static string literal (no f-string/.format)",
			)
			self.assertIsInstance(first_arg.value, str)
			# Ensure REGEXP uses single braces (not accidentally escaped double braces from an old f-string)
			self.assertNotIn("{{", first_arg.value)
			self.assertNotIn("}}", first_arg.value)

	def test_ks3_backend_translations_complete_and_white_label(self):
		required_strings = [
			"Billed nights outside the stay",
			"Reverse unused billed nights on the folio before closing the business date.",
			"Unused billed night outside stay window reversed",
			"Unused-night recovery only applies to active or checked-out reservations.",
			"Nights must be 'tonight', 'entire', or a positive number.",
			"Could not record the advance-bill audit log. The posting was rolled back. Try again.",
			"Could not record the void audit log. The void was rolled back. Try again.",
			"The night of {0} is on invoice {1}, which is already issued. Issue a credit note for {2} on that invoice instead.",
			"The night of {0} is on folio {1}, which is already closed. Reopen the folio or issue a credit note for {2} instead.",
			"A billed night outside the stay dates is on a closed or invoiced folio and cannot be reversed automatically.",
			"Billed nights fall outside the stay dates. Confirm the reversal before continuing.",
			"A reason is required to reverse an audited night. It goes on the record.",
			"Supervisor PIN is required to reverse an audited night.",
		]
		for lang in ("ar", "de", "es", "fil", "fr", "id", "pt", "zh"):
			csv_path = TRANSLATIONS_DIR / f"{lang}.csv"
			with csv_path.open(encoding="utf-8", newline="") as fh:
				catalogue = {row[0]: row[1] for row in csv.reader(fh) if len(row) >= 2}
			for src in required_strings:
				with self.subTest(lang=lang, source=src):
					self.assertTrue(src in catalogue, f"{lang}.csv missing translation for {src!r}")
					self.assertTrue(catalogue[src].strip())
					self.assertIsNone(FORBIDDEN_VENDOR_RE.search(catalogue[src]))


# ── Bench integration tests (Frappe + MariaDB CI) ────────────────────────────
try:
	import frappe as _bench_frappe

	from kamra.tests.audit_fixtures import (
		TODAY,
		AuditTestCase,
		d,
		ensure_user,
		guest_folio,
		make_property,
		make_reservation,
		make_room,
		make_room_type,
	)
except ImportError:
	_bench_frappe = None

if _bench_frappe is not None:
	PROP = "UT Cedar Ridge EOD Orphan Hotel"
	AUDITOR = "ks3-auditor@cedarridge.test"
	DESK = "ks3-eod-desk@cedarridge.test"
	_MODULES = ("kamra.folio", "kamra.business_date", "kamra.ledger")

	class TestChargesOutsideStayBench(AuditTestCase):
		properties = (PROP,)

		def setUp(self):
			super().setUp()
			from kamra.ledger import ensure_default_transaction_codes
			from kamra.settings import clear_cache, write_kv

			self.at(TODAY, *_MODULES)
			self._stack.enter_context(
				patch("kamra.kamra.doctype.reservation.reservation.today", return_value=TODAY)
			)
			ensure_default_transaction_codes()
			make_property(
				PROP,
				country="Uganda",
				currency="UGX",
				business_date=TODAY,
				company="Cedar Ridge EOD Ltd",
				gst_mode="Fixed",
				gst_rate_low=0,
				gst_rate_high=0,
				rates_include_tax=0,
				room_levy_per_night=0,
				room_levy_percent=0,
				require_cashier_pin=0,
			)
			self.addCleanup(clear_cache, PROP)
			write_kv(PROP, "use_cashier_tills", 0)
			write_kv(PROP, "na_block_open_tills", 0)
			write_kv(PROP, "na_block_open_pos", 0)
			write_kv(PROP, "na_block_departures", 0)
			write_kv(PROP, "na_block_charges_outside_stay", 1)
			clear_cache(PROP)
			self.rt = make_room_type(PROP, "STD", base_price=400000, adults_capacity=2)
			self.room = make_room(PROP, self.rt, "301")
			self.room2 = make_room(PROP, self.rt, "302")
			ensure_user(AUDITOR, ["Night Auditor"])
			ensure_user(DESK, ["Front Desk"])

		def _as_user(self, user: str, fn, *args, **kwargs):
			prev = _bench_frappe.session.user
			_bench_frappe.set_user(user)  # nosemgrep: frappe-setuser -- test helper switching user context
			try:
				return fn(*args, **kwargs)
			finally:
				_bench_frappe.set_user(prev)  # nosemgrep: frappe-setuser -- test helper restoring user context

		# K3-09
		def test_k3_09_check_lists_orphan_and_ignores_departure_and_void_pairs(self):
			from kamra import api, ledger, night_audit

			res = make_reservation(PROP, self.rt, d(-2), d(2), status="Checked In", room=self.room)
			ledger.force_advance_bill(res.name, nights="entire")
			folio_name = guest_folio(res.name)
			# Add a departure fixed charge on d(1) and a voided pair on d(1)
			fdoc = _bench_frappe.get_doc("Folio", folio_name)
			fdoc.append("charges", {
				"posting_date": TODAY, "stay_date": d(1), "charge_type": "Misc",
				"description": "Airport drop-off", "qty": 1, "rate": 50000, "amount": 50000,
				"gst_rate": 0, "auto_posted": 1, "reservation": res.name,
				"fixed_charge_key": f"fc:{res.name}:DEP-1:departure",
			})
			fdoc.save(ignore_permissions=True)

			# Shorten dates via direct DB write to create pre-existing orphan on d(1)
			_bench_frappe.db.set_value("Reservation", res.name, "check_out_date", d(1))

			chk = night_audit.check_charges_outside_stay(PROP, TODAY)
			self.assertEqual(chk["severity"], "block")
			self.assertEqual(chk["count"], 1)
			self.assertEqual(chk["items"][0]["charge_type"], "Room")
			self.assertEqual(chk["items"][0]["stay_date"], d(1))

			# Voiding that orphan removes it (void pair ignored)
			orphan_name = chk["items"][0]["charge"]
			api.void_folio_charge(folio_name, orphan_name, reason="Unused night reversed")
			chk_after = night_audit.check_charges_outside_stay(PROP, TODAY)
			self.assertEqual(chk_after["count"], 0)

		# K3-10
		def test_k3_10_setting_blocks_and_acknowledges_or_warns_when_off(self):
			from kamra import api, ledger, night_audit
			from kamra.settings import clear_cache, write_kv

			res = make_reservation(PROP, self.rt, d(-2), d(2), status="Checked In", room=self.room)
			ledger.force_advance_bill(res.name, nights="entire")
			_bench_frappe.db.set_value("Reservation", res.name, "check_out_date", d(1))

			# Setting ON -> blocks manual close
			with self.assertRaises(_bench_frappe.ValidationError):
				self._as_user(AUDITOR, api.run_night_audit, PROP)

			# Front Desk refused acknowledgement (KMR-NA-001)
			with self.assertRaisesRegex(_bench_frappe.PermissionError, "KMR-NA-001"):
				self._as_user(DESK, night_audit.eod_acknowledge, PROP, "charges_outside_stay", "Desk trying", business_date=TODAY)

			# Night Auditor can acknowledge
			ack = self._as_user(
				AUDITOR, night_audit.eod_acknowledge, PROP,
				"charges_outside_stay", "Reviewed with Finance", business_date=TODAY,
			)
			self.assertEqual(ack["acknowledgement"]["key"], "charges_outside_stay")

			# Setting OFF -> warns, does not block
			write_kv(PROP, "na_block_charges_outside_stay", 0)
			clear_cache(PROP)
			chk_off = night_audit.check_charges_outside_stay(PROP, TODAY)
			self.assertEqual(chk_off["severity"], "warn")
			self.assertEqual(chk_off["count"], 1)
			self.assertEqual(night_audit.open_blockers([chk_off]), [])


if __name__ == "__main__":
	unittest.main()
