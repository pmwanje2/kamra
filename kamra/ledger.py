"""Append-only folio ledger + city ledger + document helpers.

Folio Charge / Folio Payment remain the guest-facing projection; every
posting also writes a Folio Ledger Entry so voids become reversals and
the four Opera ledgers (Guest / Deposit / AR / Package) can be balanced."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from typing import Any

import frappe
from frappe.utils import cint, flt, getdate, now_datetime, nowdate

from kamra.authz import (
	INVOICE_CORRECTION_ROLES,
	PROFORMA_GENERATION_ROLES,
	require_roles,
	scrub_pin_arguments,
)
from kamra.business_date import get_business_date
from kamra.erp_books import erp_screens, kept_in_erp, receivables_source, refuse_kept_in_erp
from kamra.settlement_codes import SETTLEMENT_CHARGE_TYPES, is_settlement_charge

CHARGE_TYPE_TO_CODE = {
	"Room": ("1000", "Room Charge", "Rooms", "Room"),
	"Meal Plan": ("1100", "Meal Plan", "F&B", "Meal Plan"),
	"Food & Beverage": ("2000", "Food & Beverage", "F&B", "Food & Beverage"),
	"Minibar": ("2100", "Minibar", "F&B", "Minibar"),
	"Laundry": ("3000", "Laundry", "Other", "Laundry"),
	"Spa": ("3100", "Spa", "Other", "Spa"),
	"Taxi": ("3200", "Taxi", "Other", "Taxi"),
	"Early Check-in": ("1200", "Early Check-in", "Rooms", "Early Check-in"),
	"Late Checkout": ("1210", "Late Checkout", "Rooms", "Late Checkout"),
	# the charge for booked nights a guest leaving early did not use: earned
	# income, but not a night sold, so it stays out of room revenue (ADR,
	# RevPAR) and sits with other income
	"Early Departure": ("1220", "Early Departure", "Other", "Early Departure"),
	"Cleaning Fee": ("1300", "Cleaning Fee", "Rooms", "Cleaning Fee"),
	# extra beds in a let room - room revenue, so it lands in the Rooms group
	"Extra Guests": ("1320", "Extra Guests", "Rooms", "Extra Guests"),
	"Pet Charge": ("1330", "Pet Charge", "Rooms", "Pet Charge"),
	# collected for the municipality / city - a levy, not hotel revenue
	"Room Levy": ("1310", "Room Levy", "Levies", "Room Levy"),
	# a later rate change or correction on a night already charged: room
	# revenue, posted on the business date (folio.post_rate_lines)
	"Rate Adjustment": ("1010", "Room Rate Adjustment", "Rooms", "Rate Adjustment"),
	"Exchange Difference": ("9400", "Exchange Difference", "Non-Revenue", "Exchange Difference"),
	"Payment Difference": ("9410", "Payment Difference", "Non-Revenue", "Payment Difference"),
	"Outlet Tip": ("9300", "Outlet Tip", "Non-Revenue", "Outlet Tip"),
	"Discount": ("9000", "Discount", "Adjustment", "Discount"),
	"Misc": ("8000", "Miscellaneous", "Other", "Misc"),
	"Allowance": ("9100", "Allowance", "Adjustment", "Allowance"),
	# a balance carried over from the previous PMS at go-live (kamra.golive):
	# not revenue of the day - the old system already counted it
	"Opening Balance": ("8900", "Opening Balance (go-live)", "Opening Balance",
	                    "Opening Balance"),
}

# Extra revenue codes beyond the 1:1 charge-type defaults. Matches OPERA Cloud
# routing and transaction codes (and the Simphony-OPERA interface), where
# beverage/alcohol posts under its own transaction code so a food-only routing
# rule never captures liquor:
# https://docs.oracle.com/en/industries/hospitality/opera-cloud/25.5/ocsuh/t_admin_financial_transaction_management_managing_routing_codes.htm
# https://docs.oracle.com/en/industries/hospitality/simphony/19.7/simcg/c_opera_connection.htm
DEFAULT_BEVERAGE_CODE = "2010"
EXTRA_REVENUE_CODES = (
	("2010", "Beverage & Alcohol", "F&B", "Beverage", "Food & Beverage", 1),
)

PAYMENT_CODES = {
	"Payment": ("9001", "Payment", "Payment"),
	"Advance": ("9002", "Advance / Deposit", "Payment"),
	"Security Deposit": ("9003", "Security Deposit", "Payment"),
	"Refund": ("9004", "Refund", "Payment"),
}

PACKAGE_AND_FIXED_CODES = (
	("1400", "Package Allowance", "Package", "Package", "Allowance"),
	("1410", "Package Breakage", "Package", "Package", "Misc"),
	("3300", "Parking", "Revenue", "Other", "Misc"),
	("3400", "Resort Fee", "Revenue", "Other", "Misc"),
)


def _insert_shared_code(fields: dict) -> None:
	doc = frappe.get_doc({"doctype": "Transaction Code", "property": None, **fields})
	# A seeder can run under a cashier whose sole hotel is the default for new documents.
	dont_update = list(getattr(doc, "dont_update_if_missing", None) or ())
	if "property" not in dont_update:
		dont_update.append("property")
	doc.dont_update_if_missing = dont_update
	doc.insert(ignore_permissions=True)


def ensure_default_transaction_codes() -> None:
	for charge_type, (code, desc, group, _) in CHARGE_TYPE_TO_CODE.items():
		if frappe.db.exists("Transaction Code", code):
			continue
		_insert_shared_code({
			"code": code,
			"description": desc,
			"tax_exempt": int(group == "Non-Revenue"),
			"txn_type": "Non-Revenue" if group == "Non-Revenue" else "Adjustment" if charge_type in (
				"Discount", "Allowance", "Opening Balance")
			            else "Tax" if charge_type == "Room Levy" else "Revenue",
			"revenue_group": group,
			"subgroup": charge_type,
			"charge_type": charge_type,
			"is_alcohol": 0,
		})
	for code, desc, group, subgroup, charge_type, is_alc in EXTRA_REVENUE_CODES:
		if frappe.db.exists("Transaction Code", code):
			continue
		_insert_shared_code({
			"code": code,
			"description": desc,
			"txn_type": "Revenue",
			"revenue_group": group,
			"subgroup": subgroup,
			"charge_type": charge_type,
			"is_alcohol": is_alc,
		})
	for kind, (code, desc, group) in PAYMENT_CODES.items():
		if frappe.db.exists("Transaction Code", code):
			continue
		_insert_shared_code({
			"code": code,
			"description": desc,
			"txn_type": "Payment",
			"revenue_group": group,
			"subgroup": kind,
		})
	for code, desc, txn_type, group, charge_type in PACKAGE_AND_FIXED_CODES:
		if frappe.db.exists("Transaction Code", code):
			continue
		_insert_shared_code({
			"code": code,
			"description": desc,
			"txn_type": txn_type,
			"revenue_group": group,
			"subgroup": desc,
			"charge_type": charge_type,
			"is_alcohol": 0,
			"disabled": 0,
		})

	# install.ensure_code_masters runs after schema sync on every upgrade.
	if frappe.flags.in_migrate and not frappe.flags.in_patch:
		_backfill_payment_provenance()


def code_for_charge_type(charge_type: str) -> str | None:
	meta = CHARGE_TYPE_TO_CODE.get(charge_type)
	if not meta:
		return None
	code = meta[0]
	if not frappe.db.exists("Transaction Code", code):
		ensure_default_transaction_codes()
	return code if frappe.db.exists("Transaction Code", code) else None


def beverage_transaction_code(property: str | None = None, *, seed_defaults: bool = True) -> str:
	"""The property's configured transaction code for beverage / alcohol
	postings (default 2010), seeded on demand when missing."""
	configured = ""
	if property:
		from kamra.settings import get_setting
		configured = (get_setting(property, "beverage_transaction_code") or "").strip()
	code = configured or DEFAULT_BEVERAGE_CODE
	if seed_defaults and not frappe.db.exists("Transaction Code", code):
		ensure_default_transaction_codes()
	row = frappe.db.get_value("Transaction Code", code, ["disabled", "property"], as_dict=True)
	if row and not row.disabled and (not property or not row.property or row.property == property):
		return code
	if seed_defaults and not frappe.db.exists("Transaction Code", DEFAULT_BEVERAGE_CODE):
		ensure_default_transaction_codes()
	return DEFAULT_BEVERAGE_CODE


def code_is_alcohol(code: str | None) -> bool:
	"""True when `code` names a Transaction Code flagged is_alcohol=1."""
	return bool(code and cint(frappe.db.get_value("Transaction Code", code, "is_alcohol")))


def code_default_tax_rate(code: str | None) -> float | None:
	"""Configured default tax % on a Transaction Code (OPERA Generates),
	including an explicit 0% (`tax_exempt=1`), or None when unset. On ERP
	bridge sites (KMR-TAX-001), always 0.0 because ERPNext Tax Rule owns tax."""
	if not code:
		return None
	from kamra.erp_bridge import is_bridge_active
	if is_bridge_active():
		return 0.0
	row = frappe.db.get_value(
		"Transaction Code", code, ["default_tax_rate", "tax_exempt"], as_dict=True)
	if not row:
		return None
	if row.default_tax_rate is not None and float(row.default_tax_rate) > 0:
		return float(row.default_tax_rate)
	if cint(row.tax_exempt):
		return 0.0
	return None


def assert_transaction_code_property(code: str, code_property: str | None,
                                     property: str | None) -> None:
	"""A property may only use shared Transaction Codes (blank property) or
	its own property's codes."""
	if property and code_property and code_property != property:
		frappe.throw(
			frappe._("Transaction code {0} belongs to another property.").format(code))


def _ordinary_charge_code(code):
	if code in SETTLEMENT_CHARGE_TYPES:
		frappe.throw(frappe._("This transaction code is reserved for settlement differences."))
	return code


def resolve_transaction_code(charge_type: str, *,
                             transaction_code: str | None = None,
                             is_alcohol: int = 0,
                             property: str | None = None,
                             seed_defaults: bool = True) -> str | None:
	"""Transaction code for a charge posting: an explicit code wins (must be an
	enabled non-Payment code belonging to this property or shared); otherwise
	an alcohol line uses the property's configured beverage code (default 2010),
	and every other line uses the charge type's default code. Read-only callers
	set seed_defaults=False to require an existing enabled code."""
	code = (transaction_code or "").strip() or None
	tip_code = CHARGE_TYPE_TO_CODE["Outlet Tip"][0]
	if charge_type == "Outlet Tip":
		if cint(is_alcohol) or (code and code != tip_code):
			frappe.throw(frappe._("HSP-RC-TIP: Use the non-revenue outlet tip code."))
		code = tip_code
	elif code == tip_code:
		frappe.throw(frappe._("HSP-RC-TIP: This code is reserved for outlet tips."))
	if not code:
		if seed_defaults:
			code = beverage_transaction_code(property) if cint(is_alcohol) else code_for_charge_type(charge_type)
			return _ordinary_charge_code(code)
		if cint(is_alcohol):
			code = beverage_transaction_code(property, seed_defaults=False)
		else:
			default = CHARGE_TYPE_TO_CODE.get(charge_type)
			if not default:
				return None
			code = default[0]
	_ordinary_charge_code(code)
	if seed_defaults and code in (tip_code, DEFAULT_BEVERAGE_CODE) and not frappe.db.exists("Transaction Code", code):
		ensure_default_transaction_codes()
	row = frappe.db.get_value(
		"Transaction Code", code, ["disabled", "txn_type", "property"], as_dict=True)
	if not row or row.disabled or row.txn_type == "Payment":
		frappe.throw(
			frappe._("Transaction code {0} is not an enabled charge code.").format(code))
	if charge_type == "Outlet Tip" and row.txn_type != "Non-Revenue":
		frappe.throw(frappe._("HSP-RC-TIP: The outlet tip code must be non-revenue."))
	assert_transaction_code_property(code, row.property, property)
	return code


def payment_code_for(kind: str | None, mode: str | None) -> str | None:
	"""The Transaction Code a payment books to: a Payment code set up for
	its mode (Cash, Card, ...) when there is one, else the code of its kind."""
	if mode:
		code = frappe.db.get_value(
			"Transaction Code",
			{"txn_type": "Payment", "payment_mode": mode, "disabled": 0}, "name")
		if code:
			return code
	meta = PAYMENT_CODES.get(kind or "Payment")
	if not meta:
		return None
	if not frappe.db.exists("Transaction Code", meta[0]):
		ensure_default_transaction_codes()
	return meta[0] if frappe.db.exists("Transaction Code", meta[0]) else None


def gl_code_of(code: str | None) -> str | None:
	return (frappe.db.get_value("Transaction Code", code, "gl_code") or None) if code else None


def stamp_gl_codes(folio_doc) -> None:
	"""Give each newly posted charge and payment its Transaction Code and
	that code's GL code (#532). Lines already saved keep what they were
	posted with, so changing a code's GL later never rewrites history."""
	old = None if folio_doc.is_new() else folio_doc.get_doc_before_save()
	posted = {r.name for r in [*old.charges, *old.payments]} if old else set()
	for c in folio_doc.charges:
		if c.name in posted:
			continue
		if not c.transaction_code:
			c.transaction_code = (
				beverage_transaction_code(folio_doc.property) if cint(c.get("is_alcohol"))
				else code_for_charge_type(c.charge_type or "Misc"))
		if c.transaction_code in SETTLEMENT_CHARGE_TYPES and not is_settlement_charge(c):
			# A historical sale can use a code now reserved for clearing. Its
			# compensating void must reverse the account actually posted.
			if old and c is folio_doc.flags.get("kamra_pending_charge_void"):
				original = next((row for row in old.charges if row.name == c.reversal_of), None)
				if (original and original.transaction_code == c.transaction_code
						and original.charge_type == c.charge_type and _money(c.amount) == -_money(original.amount)):
					c.gl_code = original.gl_code
					continue
			_ordinary_charge_code(c.transaction_code)
		if not c.gl_code:
			c.gl_code = gl_code_of(c.transaction_code)
	for p in folio_doc.payments:
		if p.name in posted:
			continue
		if not p.transaction_code:
			p.transaction_code = payment_code_for(p.payment_kind, p.mode)
		if not p.gl_code:
			p.gl_code = gl_code_of(p.transaction_code)


def write_ledger_entry(
	*,
	property: str,
	folio: str,
	ledger: str,
	debit: float = 0,
	credit: float = 0,
	description: str | None = None,
	transaction_code: str | None = None,
	cashier: str | None = None,
	session: str | None = None,
	reversal_of: str | None = None,
	source_doctype: str | None = None,
	source_name: str | None = None,
	business_date: str | None = None,
) -> str:
	"""The one Folio Ledger Entry writer. `business_date` defaults to the
	property's current business date; only a backfill passes its own
	(and needs backdate permission or allow_past_transaction)."""
	from kamra.business_date import assert_transaction_date
	bd = assert_transaction_date(property, business_date, label="Business date")
	doc = frappe.get_doc({
		"doctype": "Folio Ledger Entry",
		"property": property,
		"folio": folio,
		"ledger": ledger,
		"business_date": bd,
		"transaction_code": transaction_code,
		"description": (description or "")[:140] or None,
		"debit": float(debit or 0),
		"credit": float(credit or 0),
		"cashier": cashier,
		"session": session,
		"reversal_of": reversal_of,
		"source_doctype": source_doctype,
		"source_name": source_name,
		"posted_by": frappe.session.user,
		"posted_at": now_datetime(),
	})
	doc.insert(ignore_permissions=True)
	return doc.name


def record_package_allowance(res, allowance, *, credit=0, debit=0, opening=0, breakage=False):
	"""Record the liability on the stay's guest folio under the caller's reservation lock."""
	if not (credit or debit):
		return
	folio = frappe.db.get_value("Folio", {"reservation": res.name, "folio_type": "Guest"}, "name",
	                           order_by="creation asc")
	source = {"source_doctype": "Reservation Package Allowance", "source_name": allowance}
	common = dict(property=res.property, folio=folio, ledger="Package", **source)
	# Pre-upgrade entitlements have no credit. Bring forward only their outstanding amount.
	if opening and not frappe.db.get_value("Folio Ledger Entry", {"ledger": "Package", **source},
	                                    "name", for_update=True):
		write_ledger_entry(**common, credit=opening, transaction_code="1400", description=frappe._("Opening package allowance"))
	write_ledger_entry(**common, credit=credit, debit=debit, transaction_code="1410" if breakage else "1400",
	                   description=frappe._("Package breakage") if breakage else frappe._("Package allowance"))


def record_charge_ledger(folio_doc, charge_row, session: str | None = None,
                         business_date: str | None = None,
                         reversal_of: str | None = None):
	code = charge_row.get("transaction_code") or code_for_charge_type(
		charge_row.get("charge_type") or "Misc")
	amt = float(charge_row.get("total") or charge_row.get("amount") or 0)
	# Charges debit the guest ledger (guest owes more)
	write_ledger_entry(
		property=folio_doc.property,
		folio=folio_doc.name,
		ledger="Guest",
		debit=amt if amt >= 0 else 0,
		credit=abs(amt) if amt < 0 else 0,
		description=charge_row.get("description") or charge_row.get("charge_type"),
		transaction_code=code,
		session=session,
		reversal_of=reversal_of,
		source_doctype="Folio Charge",
		source_name=charge_row.get("name"),
		business_date=business_date,
	)


def unsaved_charges(folio_doc) -> list:
	"""Charge rows appended since the folio was loaded (no name yet). Take
	this before save; after save the same row objects carry their names."""
	return [c for c in folio_doc.charges if not c.name]


def _currency_places(property: str | None) -> int:
	"""ISO 4217 decimal places of the property's currency (0 UGX, 2 USD, 3 KWD)."""
	if not property:
		return 2
	from kamra.pricing import _minor_unit, property_currency
	if getattr(frappe, "db", None) is not None and not callable(getattr(frappe.db, "sql", None)):
		prop = frappe.get_cached_doc("Property", property)
		curr = getattr(prop, "currency", None)
		if not curr:
			return 2
		return _minor_unit(curr)
	return _minor_unit(property_currency(property))


_FLOAT_DUST = Decimal("1e-9")


def _round_currency(value, places: int) -> float:
	"""Half-up round to `places` decimals using Decimal."""
	places = max(int(places), 0)
	val = float(_money(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))
	return 0.0 if val == 0 else val


def _fmt_currency(value, places: int) -> str:
	"""Format an amount with thousands grouping and exact currency decimals."""
	places = max(int(places), 0)
	return f"{_round_currency(value, places):,.{places}f}"


def _parse_currency_amount(amount, places: int) -> Decimal:
	"""Parse a positive amount to the currency's exact ISO 4217 minor unit.

	Absorbs IEEE-754 binary float subtraction dust (< 1e-9, e.g.
	11.944 - 11.943 == 0.0010000000000012221) while rejecting non-positive
	values and genuine sub-minor fractions (e.g. 0.0004 KWD or 0.4 UGX)."""
	from decimal import InvalidOperation

	unit = Decimal(1).scaleb(-places)
	try:
		value = Decimal(str(amount))
	except (InvalidOperation, TypeError, ValueError):
		value = None
	if value is None or not value.is_finite() or value <= 0:
		frappe.throw("Refund amount must be positive.")
	quantized = value.quantize(unit, rounding=ROUND_HALF_UP)
	if quantized <= 0 or abs(value - quantized) >= _FLOAT_DUST:
		if places == 0:
			frappe.throw("Enter a positive whole-unit refund amount.")
		frappe.throw(f"Enter a positive refund amount with at most {places} decimal places.")
	return quantized


def _settlement_places(currency_places: int, amount) -> int:
	"""Keep any booked fractional units when showing or settling a historic balance."""
	return max(currency_places, -_money(amount).normalize().as_tuple().exponent)


def _format_currency_amount(property: str | None, amount) -> str:
	"""Format an amount with the property currency symbol and exact ISO 4217
	decimal places (0 for UGX/JPY, 2 for INR/USD keeping .00, 3 for KWD)."""
	places = _currency_places(property)
	symbol = ""
	try:
		if property:
			from kamra.localization import pack_for
			prop = frappe.get_cached_doc("Property", property)
			symbol = pack_for(property).locale(prop).get("currency_symbol") or ""
	except Exception:
		symbol = ""
	try:
		value = float(amount or 0)
	except (TypeError, ValueError):
		return f"{symbol}{amount}"
	places = _settlement_places(places, value)
	return f"{'-' if value < 0 else ''}{symbol}{abs(value):,.{places}f}"


def sync_folio_rounding_ledger(folio_doc, session: str | None = None) -> None:
	"""Keep the Guest ledger equal to the folio's document-rounded total.

	Each Folio Charge posts its exact unrounded total to the Guest ledger, while
	`_recalculate` rounds an open, taxed folio's document total to the currency's
	ISO 4217 minor unit (e.g. whole UGX on tax-exclusive stays). When the two
	differ, post the delta under `Folio Rounding` so `folio_reconciliation`
	stays in balance. No-op on closed/invoiced folios or when totals match."""
	if not getattr(folio_doc, "name", None) or not getattr(folio_doc, "property", None):
		return
	if (
		folio_doc.get("status") == "Closed"
		or folio_doc.get("invoice_number")
		or folio_doc.get("sales_invoice")
	):
		return
	if not hasattr(frappe.db, "sql"):
		return
	raw_total = sum(Decimal(str(c.total or 0)) for c in (folio_doc.charges or []))
	target = Decimal(str(folio_doc.grand_total or 0)) - raw_total
	current_rows = frappe.db.sql(
		"""SELECT COALESCE(SUM(debit - credit), 0) FROM `tabFolio Ledger Entry`
		   WHERE folio = %s AND ledger = 'Guest' AND source_doctype = 'Folio Rounding'""",
		folio_doc.name,
	)
	current = Decimal(str((current_rows[0][0] if current_rows else 0) or 0))
	delta = (target - current).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
	if abs(delta) < Decimal("0.000001"):
		return
	try:
		write_ledger_entry(
			property=folio_doc.property,
			folio=folio_doc.name,
			ledger="Guest",
			debit=float(delta) if delta > 0 else 0,
			credit=float(-delta) if delta < 0 else 0,
			description="Currency rounding adjustment",
			session=session,
			source_doctype="Folio Rounding",
			source_name=folio_doc.name,
		)
	except Exception:
		frappe.log_error(title="ledger rounding write failed")


def ledger_charges(folio_doc, rows, session: str | None = None) -> None:
	"""Post saved charge rows to the Guest ledger through
	record_charge_ledger - the path for automatic postings (room nights,
	meal plans, levies, policy fees, cleaning fees, add-ons, POS). A row
	already on the ledger is skipped, so a caller can never double post.
	Rate adjustments must commit with their ledger entry. For other charges
	the backfill patch can pick up a logged failure."""
	posted_any = False
	failed_any = False
	for row in rows:
		if not row.name:
			continue
		if frappe.db.exists("Folio Ledger Entry", {
				"source_doctype": "Folio Charge", "source_name": row.name,
				"folio": folio_doc.name}):
			continue
		try:
			record_charge_ledger(folio_doc, row.as_dict(), session=session)
			posted_any = True
		except Exception:
			if row.get("charge_type") == "Rate Adjustment":
				raise
			failed_any = True
			frappe.log_error(title="ledger charge write failed")
	if posted_any and not failed_any:
		sync_folio_rounding_ledger(folio_doc, session=session)


def save_folio(folio_doc, session: str | None = None) -> None:
	"""Save (or insert) a folio and post any newly appended charge rows to
	the ledger."""
	new_rows = unsaved_charges(folio_doc)
	if folio_doc.is_new():
		folio_doc.insert(ignore_permissions=True)
	else:
		folio_doc.save(ignore_permissions=True)
	ledger_charges(folio_doc, new_rows, session=session)


SECURITY_DEPOSIT_REFUND_SOURCE = "Security Deposit Refund"
OPENING_DEPOSIT = "Opening deposit (prior system)"
VERIFIED_ADVANCE_PREFIX = "Verified advance receipt: "
UNVERIFIED_ADVANCE = "Unverified advance origin"
VERIFIED_PAYOUT = "Verified payment refund"


def _classify_historical_advance(entry_or_row, reservation, snapshot):
	"""Classify a legacy credit using the original receipt and any surviving desk retry key."""
	mode = (snapshot or {}).get("mode") or entry_or_row.get("mode") or ""
	desk_receipt = f"{VERIFIED_ADVANCE_PREFIX}{mode}"
	if entry_or_row.get("idempotency_key") or (snapshot or {}).get("idempotency_key"):
		return desk_receipt
	if snapshot is not None and snapshot.get("reference") != f"opening-deposit:{reservation}":
		return desk_receipt
	# A desk receipt could use the import's exact reference and tender without a retry key.
	return UNVERIFIED_ADVANCE


def posted_payment_snapshots(folio):
	"""Original child inserts in Frappe's version journal, keyed by their exact payment ID."""
	rows = {}
	for data in frappe.db.sql("""SELECT data FROM `tabVersion`
			WHERE ref_doctype='Folio' AND docname=%s AND JSON_VALID(data) ORDER BY creation, name""", folio, pluck=True):
		for field, row in (json.loads(data) or {}).get("added", []):
			if field == "payments" and row.get("name"):
				rows.setdefault(row["name"], row)
	return rows


def _backfill_payment_provenance():
	"""Freeze surviving posting evidence before old document versions are pruned."""
	from kamra.corrections import posted_payment_action

	entries = frappe.db.sql(
		"""
		SELECT e.name, e.folio, f.reservation, e.credit, e.description, e.source_name, e.posted_by, e.business_date,
		       fp.mode, fp.refund_of, fp.amount, fp.correction_signature, fp.reference, fp.idempotency_key
		FROM `tabFolio Ledger Entry` e JOIN `tabFolio Payment` fp ON fp.name=e.source_name AND fp.parent=e.folio
		JOIN `tabFolio` f ON f.name=e.folio
		WHERE e.source_doctype='Folio Payment' AND (
		    (e.credit>0 AND e.ledger='Deposit' AND IFNULL(e.session,'')=''
		     AND fp.payment_kind='Advance' AND IFNULL(fp.repost_of,'')='' AND IFNULL(fp.transfer_group_key,'')=''
		     AND e.description LIKE 'Advance %%')
		    OR (e.debit>0 AND IFNULL(e.reversal_of,'')='' AND LENGTH(fp.correction_signature)=64 AND IFNULL(e.description,'')!=%(payout)s)
		) ORDER BY e.folio, e.name""",
		{"payout": VERIFIED_PAYOUT},
		as_dict=True,
	)
	last_folio = None
	for entry in entries:
		if entry.folio != last_folio:
			snapshots = posted_payment_snapshots(entry.folio)
			last_folio = entry.folio
		snapshot = snapshots.get(entry.source_name)
		if entry.credit:
			marker = _classify_historical_advance(entry, entry.reservation, snapshot)
			if marker != entry.description:
				frappe.db.set_value("Folio Ledger Entry", entry.name, "description", marker[:140], update_modified=False)
		else:
			action = posted_payment_action(entry, (snapshot or {}).get("reference"))
			if action is None:
				# A drawerless debit can outlive its Version. The current reference
				# supplies a candidate only; the original request digest must match.
				action = posted_payment_action(entry, entry.reference)
			if action is None:
				# Some sites have pruned Versions. A till reference can supply a
				# candidate preimage. Only the debit's own fingerprint proves it.
				references = frappe.db.sql("""SELECT DISTINCT reference FROM `tabCashier Transaction`
					WHERE folio=%s AND business_date=%s AND posted_by=%s AND kind='Refund'
					  AND mode=%s AND amount=%s""",
					(entry.folio, entry.business_date, entry.posted_by, entry.mode, entry.amount), pluck=True)
				for reference in references:
					action = posted_payment_action(entry, reference)
					if action:
						break
			if action == "partial_refund":
				frappe.db.set_value("Folio Ledger Entry", entry.name, "description", VERIFIED_PAYOUT, update_modified=False)
			elif action == "reverse_payment":
				credit = original_payment_credit(entry.folio, entry.refund_of)
				if credit:
					frappe.db.set_value("Folio Ledger Entry", entry.name, "reversal_of", credit.name, update_modified=False)


def original_payment_credit(folio, payment):
	return frappe.db.get_value(
		"Folio Ledger Entry",
		{"folio": folio, "source_doctype": "Folio Payment", "source_name": payment, "credit": [">", 0]},
		["name", "session"], as_dict=True, order_by="creation asc",
	)


def record_payment_ledger(
	folio_doc,
	payment_row,
	session: str | None = None,
	ledger: str | None = None,
	*,
	security_deposit_refund: bool = False,
	ordinary_receipt: bool = False,
	opening_deposit: bool = False,
	description: str | None = None,
):
	"""ledger overrides where the row lands: a security-deposit refund is
	stored as a Refund row on the folio but releases the Deposit ledger
	(the liability), not the Guest ledger."""
	kind = payment_row.get("payment_kind") or "Payment"
	code = payment_row.get("transaction_code")
	if not code:
		code_meta = PAYMENT_CODES.get(kind)
		code = code_meta[0] if code_meta else None
		if code and not frappe.db.exists("Transaction Code", code):
			ensure_default_transaction_codes()
	amt = float(payment_row.get("amount") or 0)
	ledger = ledger or ("Deposit" if kind in ("Advance", "Security Deposit")
	                    else "Guest")
	if ledger == "Deposit" and kind == "Refund" and amt < 0:
		linked = payment_row.get("refund_of")
		if linked and not security_deposit_refund:
			if not _advance_refund_ledger(folio_doc, -_money(payment_row["amount"]), linked):
				from kamra.localization import money_text
				frappe.throw(frappe._("Only {0} of this payment is left to refund.").format(money_text(folio_doc.property, 0)))
		else:
			# Explicit historical and security returns can use security liability;
			# even those postings cannot spend more than this window actually holds.
			total = frappe.db.sql(
				"""SELECT COALESCE(SUM(credit - debit), 0) FROM `tabFolio Ledger Entry`
				   WHERE folio = %s AND ledger = 'Deposit' FOR UPDATE""", (folio_doc.name,),
			)[0][0]
			if -_money(payment_row["amount"]) > _money(total):
				from kamra.localization import money_text
				frappe.throw(frappe._("Only {0} is due back to the guest - can't refund more than that.").format(
					money_text(folio_doc.property, float(max(Decimal(0), _money(total))))))

	mode = payment_row.get("mode") or ""
	if amt > 0 and kind == "Advance":
		if opening_deposit and not ordinary_receipt:
			description = OPENING_DEPOSIT
		else:
			description = description or f"{VERIFIED_ADVANCE_PREFIX}{mode}"
	else:
		description = f"{kind} {mode}".strip()

	reversal_of = None
	signature = payment_row.get("correction_signature") or ""
	if amt < 0 and signature:
		from kamra.corrections import posted_payment_action
		action = posted_payment_action(frappe._dict(payment_row, posted_by=frappe.session.user), payment_row.get("reference"))
	else:
		action = None
	if action == "partial_refund":
		description = VERIFIED_PAYOUT
	if action in ("reverse_payment", "reclassify_tender"):
		credit = original_payment_credit(folio_doc.name, payment_row.get("refund_of"))
		if not credit:
			frappe.throw(frappe._("Reconcile the missing original payment credit before posting its reversal."))
		reversal_of = credit.name
		description = payment_row.get("reference") or description

	# Payments credit the ledger (reduce what guest owes / increase liability)
	write_ledger_entry(
		property=folio_doc.property,
		folio=folio_doc.name,
		ledger=ledger,
		debit=abs(amt) if amt < 0 else 0,
		credit=amt if amt >= 0 else 0,
		description=description,
		transaction_code=code,
		session=session,
		reversal_of=reversal_of,
		source_doctype=SECURITY_DEPOSIT_REFUND_SOURCE if security_deposit_refund else "Folio Payment",
		source_name=payment_row.get("name"),
	)
	if ledger == "Deposit":
		from kamra.folio import sync_deposit_payment_totals
		sync_deposit_payment_totals(folio_doc)


ADVANCE_APPLIED = "Advance applied to the stay"


def deposit_receipt_credits(payments) -> dict[str, Decimal]:
	"""Principal of each ordinary advance, including untyped receipts actually credited to Deposit."""
	credits = {}
	untyped = {}
	for row in payments:
		amount = _money(row.get("amount"))
		if amount <= 0 or not row.get("name") or row.get("mode") == "Company Credit":
			continue
		if row.get("payment_kind") == "Advance":
			credits[row.name] = amount
		elif row.get("payment_kind") in (None, "", "Payment"):
			untyped[row.name] = amount
	if untyped:
		for entry in frappe.get_all("Folio Ledger Entry", filters={
			"source_doctype": "Folio Payment", "source_name": ["in", list(untyped)],
			"ledger": "Deposit", "credit": [">", 0],
		}, fields=["source_name", "credit"]):
			name = entry.source_name
			credits[name] = min(untyped[name], credits.get(name, Decimal(0)) + _money(entry.credit))
	return credits


def _advance_refund_ledger(folio, amount, receipt=None):
	"""Validate a payout against the locked ordinary liability and its source receipt."""
	available, advances = _advance_deposit_balances(folio)
	if receipt:
		if receipt not in advances:
			return None
		available = min(available, advances[receipt])
	elif available <= 0:
		return None
	if _money(amount) > available:
		from kamra.localization import money_text
		frappe.throw(frappe._("Only {0} of this payment is left to refund.").format(
			money_text(folio.property, float(max(Decimal(0), available)))))
	return "Deposit"


def _advance_deposit_balances(folio) -> tuple[Decimal, dict[str, Decimal]]:
	"""Read the ordinary Deposit balance and the remaining amount per advance."""
	from kamra.folio import _legacy_security_deposit_refunded, _security_deposit_row_ids

	payments = folio.get("payments") or []
	sec_idx = _security_deposit_row_ids(folio)
	security_rows = {payments[i].name for i in sec_idx}
	credits = deposit_receipt_credits(p for i, p in enumerate(payments) if i not in sec_idx)
	advances = dict.fromkeys(credits, Decimal(0))
	if not advances:
		return Decimal(0), advances
	entries_by_payment = {p.payment_entry: p.name for p in payments if p.name in advances and p.get("payment_entry")}
	linked_rows = {}
	for payment in payments:
		receipt = payment.get("refund_of") or entries_by_payment.get(payment.get("reversal_of")) or payment.name
		transfer_key = payment.get("transfer_group_key") or ""
		if payment.get("transferred_to") and transfer_key.startswith("PT:"):
			receipt = transfer_key.split(":", 2)[1]
		if receipt in advances:
			linked_rows[payment.name] = receipt

	# Return the database's decimal text so the cap uses the exact posted amount.
	entries = frappe.db.sql(
		"""SELECT source_doctype, source_name, CONCAT(COALESCE(credit, 0) - COALESCE(debit, 0), '')
		   FROM `tabFolio Ledger Entry`
		   WHERE folio = %s AND ledger = 'Deposit' FOR UPDATE""",
		(folio.name,),
	)
	total = security = unlinked_debits = Decimal(0)
	for source_doctype, source_name, raw in entries:
		amount = _money(raw)
		total += amount
		if source_doctype in ("Security Deposit", SECURITY_DEPOSIT_REFUND_SOURCE) or (
			source_doctype == "Folio Payment" and source_name in security_rows
		):
			security += amount
		elif source_doctype == "Folio Payment":
			if source_name in linked_rows:
				advances[linked_rows[source_name]] += amount
			elif amount < 0:
				unlinked_debits -= amount
	# Legacy recorded refunds can only explain actual unlinked Deposit debits.
	security -= min(unlinked_debits, _legacy_security_deposit_refunded(folio, sec_idx))
	return total - max(security, 0), {name: min(net, credits[name]) for name, net in advances.items()}


def _transferable_advance(held: Decimal, available: Decimal, unit: Decimal) -> Decimal:
	return max(Decimal(0), min(held, available).quantize(unit, rounding=ROUND_DOWN))


def _advance_held(folio, payment_row: str) -> Decimal:
	"""Spendable Deposit funds for one advance on a locked folio."""
	available, advances = _advance_deposit_balances(folio)
	unit = Decimal(1).scaleb(-folio.precision("grand_total"))
	return _transferable_advance(advances.get(payment_row, Decimal(0)), available, unit)


def transfer_advances_to_guest(reservation: str,
                               business_date: str | None = None) -> float:
	"""An advance is a liability (Deposit ledger) only until the guest is in
	house. From check-in it pays the stay, so each Advance payment moves out
	of the Deposit ledger and credits the Guest ledger - the same two legs
	as a security deposit applied to the bill (deposit._transfer_to_guest).

	Idempotent per payment: only what is still held for that payment row
	moves, so calling it again (check-in, a later advance, check-out, the
	backfill patch) never moves money twice. Returns the amount moved.

	A group's bill (its Group folio) is the group's, not the room it is
	anchored to: its advances follow the group (transfer_group_advances), so
	a first room that cancelled or never arrived does not strand them."""
	from kamra.folio import lock_guest_deposit_windows
	lock_guest_deposit_windows(reservation)
	moved = _apply_advances(
		[f for f in frappe.get_all("Folio", filters={"reservation": reservation},
		                           fields=["name", "property", "folio_type"])
		 if f.folio_type != "Group"], business_date)
	group = frappe.db.get_value("Reservation", reservation, "group_booking")
	if group:
		moved += transfer_group_advances(group, business_date)
	return moved


def transfer_group_advances(group_booking: str,
                            business_date: str | None = None) -> float:
	"""Apply the advances on a group's bill once the group is in house - any
	of its rooms checked in (or since checked out), as OPERA's posting master
	is checked in with the group. Idempotent, as transfer_advances_to_guest.
	Returns the amount moved."""
	if not frappe.db.exists("Reservation", {
			"group_booking": group_booking,
			"status": ("in", ("Checked In", "Checked Out"))}):
		return 0.0
	return _apply_advances(
		frappe.get_all("Folio", filters={"group_booking": group_booking,
		                                 "folio_type": "Group"},
		               fields=["name", "property"]), business_date)


def _apply_advances(folios, business_date: str | None = None) -> float:
	"""Move what is still held of each Advance on these folios from the
	Deposit ledger to the Guest ledger."""
	code = PAYMENT_CODES["Advance"][0]
	if not frappe.db.exists("Transaction Code", code):
		ensure_default_transaction_codes()
	if not frappe.db.exists("Transaction Code", code):
		code = None
	posted = {}
	moved = Decimal(0)
	for name in sorted(f.name for f in folios):
		folio = frappe.get_doc("Folio", name, for_update=True)
		available, advances = _advance_deposit_balances(folio)
		if available <= 0:
			continue
		unit = Decimal(1).scaleb(-folio.precision("grand_total"))
		for row, balance in advances.items():
			held = _transferable_advance(balance, available, unit)
			if held <= 0:
				continue
			amount = float(held)
			for ledger, debit, credit in (("Deposit", amount, 0),
			                              ("Guest", 0, amount)):
				write_ledger_entry(
					property=folio.property, folio=folio.name, ledger=ledger,
					debit=debit, credit=credit, description=ADVANCE_APPLIED,
					transaction_code=code, source_doctype="Folio Payment",
					source_name=row, business_date=business_date)
			available -= held
			moved += held
			posted[name] = folio
	if posted:
		from kamra.folio import sync_deposit_payment_totals
		sync_deposit_payment_totals(*posted.values())
	return float(moved)


def _charge_ledger_net(folio: str, charge_row_name: str) -> float:
	return float(frappe.db.sql(
		"""SELECT COALESCE(SUM(debit - credit), 0) FROM `tabFolio Ledger Entry`
		   WHERE source_doctype = 'Folio Charge' AND source_name = %s
		     AND folio = %s""", (charge_row_name, folio))[0][0] or 0)


def _original_charge_entry(folio: str, charge_row_name: str):
	return frappe.db.get_value(
		"Folio Ledger Entry",
		{"source_doctype": "Folio Charge", "source_name": charge_row_name,
		 "folio": folio, "reversal_of": ["in", ["", None]]},
		["name", "debit", "credit", "transaction_code", "description", "ledger"],
		as_dict=True,
	)


def reverse_ledger_for_charge(property: str, folio: str, charge_row_name: str,
                              reason: str = "", amount: float | None = None,
                              prefix: str = "VOID", *, require_posting: bool = False) -> str | None:
	"""Post a reversal against a charge's ledger entry. By default it
	reverses what is still on the ledger for the line (a line partly split
	away only reverses its remainder); `amount` reverses part of it (a
	split). Returns None when there is nothing left to reverse."""
	orig = _original_charge_entry(folio, charge_row_name)
	net = _charge_ledger_net(folio, charge_row_name) if orig else 0
	if require_posting and not net:
		frappe.throw(frappe._("Reconcile the missing ledger posting before transferring this charge."))
	if not orig:
		return None
	if amount is not None:
		# a part of a debit line (or of a credit line, sign kept)
		net = abs(float(amount)) if net >= 0 else -abs(float(amount))
	places = max(_currency_places(property), 2)
	eps = 0.5 * (10 ** -places)
	net = _round_currency(net, max(places, 6))
	if abs(net) < eps:
		return None  # already fully reversed
	return write_ledger_entry(
		property=property,
		folio=folio,
		ledger=orig.ledger or "Guest",
		debit=-net if net < 0 else 0,
		credit=net if net > 0 else 0,
		description=f"{prefix}: {reason or orig.description or ''}"[:140],
		transaction_code=orig.transaction_code,
		reversal_of=orig.name,
		source_doctype="Folio Charge",
		source_name=charge_row_name,
	)


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin", "Night Auditor", "Kamra Agent")
def ledger_balances(property: str, business_date: str | None = None):
	"""Four-ledger trial balance for a property (optionally as-of a date)."""
	date = business_date or get_business_date(property)
	rows = frappe.db.sql(
		"""
		SELECT ledger,
		       COALESCE(SUM(debit), 0) AS debit,
		       COALESCE(SUM(credit), 0) AS credit
		FROM `tabFolio Ledger Entry`
		WHERE property = %(property)s AND business_date <= %(date)s
		GROUP BY ledger
		""",
		{"property": property, "date": date}, as_dict=True,
	)
	ledgers = {r.ledger: {
		"ledger": r.ledger,
		"debit": float(r.debit),
		"credit": float(r.credit),
		"balance": float(r.debit) - float(r.credit),
	} for r in rows}
	for name in ("Guest", "Deposit", "AR", "Package"):
		ledgers.setdefault(name, {
			"ledger": name, "debit": 0.0, "credit": 0.0, "balance": 0.0,
		})
	src = receivables_source(property, strict=False)
	if src.in_erp:
		# While the ERP keeps receivables, Folio Ledger Entry never sees ERP
		# receipts and cannot reconcile AR. Never report 0.00 or stale figures.
		ledgers["AR"] = {
			"ledger": "AR",
			"debit": None,
			"credit": None,
			"balance": None,
			"kept_in_erp": True,
			"unverified": src.unavailable,
		}
	total_debit = sum(v["debit"] for v in ledgers.values() if v["debit"] is not None)
	total_credit = sum(v["credit"] for v in ledgers.values() if v["credit"] is not None)
	# These four are subsidiary (control) ledgers, not a full double-entry
	# book: a charge debits Guest and its revenue side lives in the GL the
	# accounting export feeds, a payment credits Guest and the cash side is
	# the cashier's. So total debits exceed total credits by exactly what
	# guests owe - comparing the two flagged every hotel with an open bill.
	# The real test of these ledgers is that they agree with the bills they
	# summarise: each folio's Guest + Deposit postings net to its balance.
	recon = folio_reconciliation(property) if str(date) >= str(
		get_business_date(property)) else None
	return {
		"business_date": date,
		"ledgers": [ledgers[k] for k in ("Guest", "Deposit", "AR", "Package")],
		"total_debit": total_debit,
		"total_credit": total_credit,
		# true / false from the folio check; null for a past date, where
		# today's folio balances cannot be compared with the old ledger
		"in_balance": recon["in_balance"] if recon else None,
		"reconciliation": recon,
		"ar_kept_in_erp": src.in_erp,
		"ar_unverified": src.unavailable,
	}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin", "Night Auditor", "Kamra Agent")
def ledger_detail(property: str, ledger: str, business_date: str | None = None,
                  limit: int = 2000):
	"""The drill-down under a ledger card: every folio with a balance in that
	ledger as of the date (guest, booking, status, company), biggest first.
	For AR the company the bill is billed to comes with it."""
	if ledger not in ("Guest", "Deposit", "AR", "Package"):
		frappe.throw(frappe._("Unknown ledger {0}.").format(ledger))
	from kamra.authz import assert_property_access
	assert_property_access(property)
	if ledger == "AR":
		target = erp_screens().get("receivables")
		if target:
			refuse_kept_in_erp(target)
	date = business_date or get_business_date(property)
	limit = max(1, min(int(limit or 2000), 2000))
	places = max(_currency_places(property), 2)
	min_bal = 10 ** -places
	rows = frappe.db.sql(
		"""
		SELECT e.folio, SUM(e.debit) AS debit, SUM(e.credit) AS credit,
		       SUM(e.debit - e.credit) AS balance, MAX(e.business_date) AS last_date,
		       f.guest_name, f.folio_type, f.status AS folio_status, f.invoice_number,
		       r.name AS reservation, r.status AS stay_status, r.company
		FROM `tabFolio Ledger Entry` e
		LEFT JOIN `tabFolio` f ON f.name = e.folio
		LEFT JOIN `tabReservation` r ON r.name = f.reservation
		WHERE e.property = %(p)s AND e.ledger = %(l)s AND e.business_date <= %(d)s
		GROUP BY e.folio
		HAVING ABS(SUM(e.debit - e.credit)) >= %(min_bal)s
		ORDER BY ABS(SUM(e.debit - e.credit)) DESC
		LIMIT %(n)s
		""", {"p": property, "l": ledger, "d": date, "n": limit + 1, "min_bal": min_bal}, as_dict=True)
	truncated = len(rows) > limit
	rows = rows[:limit]
	return {"ledger": ledger, "business_date": str(date), "truncated": truncated, "rows": [{
		**r, "debit": _round_currency(r.debit, places), "credit": _round_currency(r.credit, places),
		"balance": _round_currency(r.balance, places), "last_date": str(r.last_date)}
		for r in rows]}


def folio_reconciliation(property: str, limit: int = 20) -> dict:
	"""Guest + Deposit ledger postings per folio against the folio's own
	balance less any held security deposit (held deposits sit on the Deposit
	ledger separately from folio.balance under OPERA/SAP). A folio whose
	ledger nets to something else is a genuine break."""
	from kamra.folio import security_deposit_held_on_folio

	places = max(_currency_places(property), 2)
	tol = 2 * (10 ** -places)
	sec_folios = set(frappe.get_all(
		"Folio Payment",
		filters={"parenttype": "Folio", "payment_kind": "Security Deposit"},
		pluck="parent",
	))
	if sec_folios:
		all_folios = frappe.db.sql(
			"""
			SELECT f.name AS folio, f.folio_type, f.status,
			       COALESCE(f.balance, 0) AS balance,
			       COALESCE(e.net, 0) AS ledger
			FROM `tabFolio` f
			LEFT JOIN (
				SELECT folio, SUM(debit - credit) AS net
				FROM `tabFolio Ledger Entry`
				WHERE property = %(p)s AND ledger IN ('Guest', 'Deposit')
				GROUP BY folio
			) e ON e.folio = f.name
			WHERE f.property = %(p)s
			ORDER BY f.creation DESC
			""", {"p": property, "tol": tol}, as_dict=True)
		rows = []
		folios_net = Decimal(0)
		tol_dec = Decimal(str(tol))
		for r in all_folios:
			held = Decimal(0)
			if r.folio in sec_folios:
				held = _money(security_deposit_held_on_folio(frappe.get_doc("Folio", r.folio)))
			expected = _money(r.balance) - held
			folios_net += expected
			if abs(expected - _money(r.ledger)) >= tol_dec:
				r["expected"] = expected
				rows.append(r)
	else:
		rows = frappe.db.sql(
			"""
			SELECT f.name AS folio, f.folio_type, f.status,
			       COALESCE(f.balance, 0) AS balance,
			       COALESCE(e.net, 0) AS ledger
			FROM `tabFolio` f
			LEFT JOIN (
				SELECT folio, SUM(debit - credit) AS net
				FROM `tabFolio Ledger Entry`
				WHERE property = %(p)s AND ledger IN ('Guest', 'Deposit')
				GROUP BY folio
			) e ON e.folio = f.name
			WHERE f.property = %(p)s
			  AND ABS(COALESCE(f.balance, 0) - COALESCE(e.net, 0)) >= %(tol)s
			ORDER BY f.creation DESC
			""", {"p": property, "tol": tol}, as_dict=True)
		for r in rows:
			r["expected"] = _money(r.balance)
		folios_net = _money(frappe.db.sql(
			"SELECT COALESCE(SUM(balance), 0) FROM `tabFolio` WHERE property = %s",
			property)[0][0] or 0)
	ledger_net = _money(frappe.db.sql(
		"""SELECT COALESCE(SUM(debit - credit), 0) FROM `tabFolio Ledger Entry`
		   WHERE property = %s AND ledger IN ('Guest', 'Deposit')""",
		property)[0][0] or 0)
	return {
		"in_balance": not rows,
		"ledger_net": _round_currency(ledger_net, places),
		"folios_net": _round_currency(folios_net, places),
		"difference": _round_currency(
			sum((r["expected"] - _money(r.ledger) for r in rows), Decimal(0)),
			places,
		),
		"folios_out": len(rows),
		"folios": [{"folio": r.folio, "folio_type": r.folio_type,
		            "status": r.status, "balance": _round_currency(r["expected"], places),
		            "ledger": _round_currency(r.ledger, places),
		            "difference": _round_currency(r["expected"] - _money(r.ledger), places)}
		           for r in rows[:limit]],
	}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Hotel Admin", "Night Auditor", "Kamra Agent")
def journal_by_transaction_code(property: str, business_date: str | None = None,
                                from_date: str | None = None, to_date: str | None = None):
	"""Ledger postings summed by transaction code: for one business date, or
	from_date to to_date (both inclusive) when a range is given."""
	date = business_date or get_business_date(property)
	start = getdate(from_date) if from_date else getdate(date)
	end = getdate(to_date) if to_date else getdate(date)
	if start > end:
		frappe.throw(frappe._("The start date is after the end date."))
	rows = frappe.db.sql(
		"""
		SELECT COALESCE(transaction_code, '—') AS transaction_code,
		       COALESCE(SUM(debit), 0) AS debit,
		       COALESCE(SUM(credit), 0) AS credit,
		       COUNT(*) AS entries
		FROM `tabFolio Ledger Entry`
		WHERE property = %(property)s AND business_date BETWEEN %(start)s AND %(end)s
		GROUP BY transaction_code
		ORDER BY transaction_code
		""",
		{"property": property, "start": start, "end": end}, as_dict=True,
	)
	for r in rows:
		r["description"] = frappe.db.get_value(
			"Transaction Code", r.transaction_code, "description") or ""
	return {"business_date": date, "from_date": str(start), "to_date": str(end), "rows": rows}


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin", "Kamra Agent")
def financial_activity(property: str, business_date: str | None = None,
                       user: str | None = None):
	date = business_date or get_business_date(property)
	filters: dict[str, Any] = {"property": property, "business_date": date}
	if user:
		filters["posted_by"] = user
	entries = frappe.get_all(
		"Folio Ledger Entry",
		filters=filters,
		fields=["name", "folio", "ledger", "transaction_code", "description",
		        "debit", "credit", "posted_by", "posted_at", "session"],
		order_by="posted_at desc",
		limit_page_length=500,
	)
	return {"business_date": date, "entries": entries}


# ── City ledger (AR) ─────────────────────────────────────────────────────────

def _lock_account(account: str) -> None:
	"""Hold this City Ledger Account row to the end of the transaction, so
	two posts on one account (payments, transfers, reversals) run one after
	the other. Read the account after this with locking reads
	(locked_account_figures): a plain read can still return the snapshot
	from before the wait."""
	frappe.db.get_value("City Ledger Account", account, "name", for_update=True)


def _account_places(account: str | None, property: str | None = None) -> int:
	prop = property or (frappe.db.get_value("City Ledger Account", account, "property") if account else None)
	return max(_currency_places(prop), 2)


def _sync_account_balance(account: str) -> float:
	"""Set the account's stored balance from its entries, under the lock.
	Adding to the stored figure loses an update when two posts overlap; the
	entries are the record."""
	rows = frappe.db.sql(
		"""SELECT debit, credit FROM `tabCity Ledger Entry`
		   WHERE account = %s FOR UPDATE""", account, as_dict=True)
	places = _account_places(account)
	balance = _round_currency(
		sum((_money(r.debit) - _money(r.credit) for r in rows), Decimal(0)),
		places,
	)
	frappe.db.set_value("City Ledger Account", account, "balance", balance)
	return balance


def _ar_account(property: str, company: str) -> str:
	name = frappe.db.get_value(
		"City Ledger Account",
		{"property": property, "company": company, "disabled": 0},
		"name",
	)
	if name:
		return name
	doc = frappe.get_doc({
		"doctype": "City Ledger Account",
		"property": property,
		"company": company,
		"account_number": f"AR-{company[:20]}",
		"credit_limit": 0,
		"balance": 0,
	})
	doc.insert(ignore_permissions=True)
	return doc.name


def _payee(folio) -> tuple[str | None, str | None]:
	"""(payee_type, payee_company) of a folio or a folio row that may not
	carry them (a get_all row with other fields)."""
	payee = folio.get("payee_type")
	if payee is None and folio.get("name"):
		row = frappe.db.get_value("Folio", folio.get("name"),
		                          ["payee_type", "payee_company"], as_dict=True) or {}
		return row.get("payee_type"), row.get("payee_company")
	return payee, folio.get("payee_company")


def company_payer_of(folio) -> str | None:
	"""The company that pays this folio on credit, or None when the guest
	pays it. A window's payee decides (OPERA: each window has its own payee;
	SAP: the payer): a Company payee with credit is the company's bill, any
	other payee the guest's - liquor and extras included. A folio from
	before windows, with no payee yet, keeps the old rule: only a Company
	folio (the stay's company), a group master (the group's company), or a
	standalone corporate event Account folio is the company's bill."""
	payee, payee_company = _payee(folio)
	if payee:
		company = payee_company if payee == "Company" else None
	else:
		kind = folio.get("folio_type") or "Guest"
		company = None
		if kind == "Company" and folio.get("reservation"):
			company = frappe.db.get_value(
				"Reservation", folio.get("reservation"), "company")
		elif kind == "Group" and folio.get("group_booking"):
			company = frappe.db.get_value(
				"Group Booking", folio.get("group_booking"), "company")
		elif kind == "Account" and folio.get("venue_booking") and not folio.get("reservation") and not folio.get("group_booking"):
			company = frappe.db.get_value(
				"Venue Booking", folio.get("venue_booking"), "company")
	if company and frappe.db.get_value(
			"Corporate Account", company, "credit_allowed"):
		return company
	return None


def effective_credit_days(account: str | None, property: str | None = None) -> int:
	"""The payment terms of a city ledger account. With "use property
	default" on (the default), the property's `default_credit_days`;
	otherwise its own credit_days as entered - 0 is due on the invoice date."""
	if account:
		row = frappe.db.get_value(
			"City Ledger Account", account,
			["credit_days", "use_default_credit_days", "property"], as_dict=True) or {}
		property = property or row.get("property")
		if row and not int(row.get("use_default_credit_days") or 0):
			return max(int(row.get("credit_days") or 0), 0)
	from kamra.settings import get_setting
	return max(int(get_setting(property, "default_credit_days") or 0), 0)


def due_date_for(account: str | None, invoice_date, property: str | None = None) -> str:
	"""Invoice date + the account's effective credit days."""
	from frappe.utils import add_days
	return str(add_days(invoice_date, effective_credit_days(account, property)))


def _transfer_company(folio, company: str | None = None) -> str | None:
	"""Who a city ledger transfer bills: the company asked for, else the
	window's payee company, else the stay's, else the group's, else the standalone event's."""
	if not company:
		payee, payee_company = _payee(folio)
		if payee == "Company":
			company = payee_company
	if not company and folio.get("reservation"):
		company = frappe.db.get_value("Reservation", folio.reservation, "company")
	if not company and folio.get("group_booking"):
		company = frappe.db.get_value(
			"Group Booking", folio.group_booking, "company")
	if not company and folio.get("venue_booking") and not folio.get("group_booking"):
		company = frappe.db.get_value(
			"Venue Booking", folio.venue_booking, "company")
	return company


def transfer_to_city_ledger(folio: str, company: str | None = None,
                            invoice_date: str | None = None,
                            credit_check: bool = True,
                            credit_override_reason: str | None = None,
                            account: str | None = None) -> dict:
	"""Move an unpaid folio balance to company AR at checkout.
	`invoice_date` dates the AR invoice when it is older than today - an
	unpaid bill carried over from the old system at go-live, so aging
	counts from when the company was really billed. The bill is due
	`invoice date + credit days` (the account's, else the property's).

	`credit_check` runs the property's credit control (kamra.credit) first:
	warn lets it through with a warning, block refuses unless Finance or a
	Hotel Admin overrides with a reason. Go-live passes False - those bills
	were already on credit in the old system - and checkout passes False
	because it has checked every company of the stay at once.

	`account` bills that exact City Ledger Account (it must be the
	company's) instead of the company's first open one."""
	# one transfer of a bill at a time: a second press waits here and then
	# reads what the first left (a locking read, not the request's snapshot)
	locked = float(frappe.db.get_value("Folio", folio, "balance", for_update=True) or 0)
	doc = frappe.get_doc("Folio", folio)
	balance = float(doc.balance or 0)
	places = _currency_places(doc.property)
	eps = 0.5 * (10 ** -places)
	if abs(locked - balance) > eps:
		frappe.throw(frappe._("This bill changed while it was being moved to the "
		                      "company's account. Try again."))
	from kamra.folio import settlement_balance
	balance = float(settlement_balance(doc))
	if balance <= eps:
		frappe.throw(frappe._("No balance to transfer to city ledger."))
	company = _transfer_company(doc, company)
	if not company:
		frappe.throw("A company is required for city ledger transfer.")
	if not frappe.db.get_value("Corporate Account", company, "credit_allowed"):
		frappe.throw(f"{company} is not allowed on city ledger (credit).")
	credit = None
	if credit_check:
		from kamra.credit import enforce_company_credit
		credit = enforce_company_credit(
			company, doc.property, balance,
			override_reason=credit_override_reason,
			context="city ledger transfer",
			reference_doctype="Folio", reference_name=doc.name,
			exclude_folios=[doc.name])
	if account and frappe.db.get_value(
			"City Ledger Account", account, ["property", "company"]) != (
			doc.property, company):
		frappe.throw(f"{account} is not {company}'s account at this property.")
	account = account or _ar_account(doc.property, company)
	_lock_account(account)
	bd = get_business_date(doc.property)
	inv_date = invoice_date or bd
	# Zero the guest folio with a Company Credit payment
	row = doc.append("payments", {
		"posting_date": bd,
		"payment_kind": "Payment",
		"mode": "Company Credit",
		"amount": balance,
		"reference": f"city-ledger:{account}",
	})
	from kamra.folio import _recalculate
	_recalculate(doc, payments_only=True)
	doc.save(ignore_permissions=True)

	# Two legs, like any transfer: the Company Credit payment credits the
	# guest ledger (the folio is settled) and the same amount debits AR.
	# Without the guest credit the debt sat in both ledgers at once.
	record_payment_ledger(doc, row.as_dict())
	write_ledger_entry(
		property=doc.property,
		folio=doc.name,
		ledger="AR",
		debit=balance,
		description=f"Transfer to city ledger {company}",
		transaction_code=PAYMENT_CODES["Payment"][0]
		                 if frappe.db.exists("Transaction Code",
		                                     PAYMENT_CODES["Payment"][0])
		                 else None,
		source_doctype="Folio",
		source_name=doc.name,
	)
	frappe.get_doc({
		"doctype": "City Ledger Entry",
		"account": account,
		"property": doc.property,
		"posting_date": inv_date,
		"kind": "Invoice",
		"folio": doc.name,
		"invoice_number": doc.invoice_number,
		"due_date": due_date_for(account, inv_date, doc.property),
		"debit": balance,
		"credit": 0,
		"reference": doc.name,
	}).insert(ignore_permissions=True)
	account_balance = _sync_account_balance(account)
	from kamra.webhooks import emit_ar
	emit_ar("ar.bill_created", doc.property, {
		"account": account, "company": company, "folio": doc.name,
		"folio_type": doc.get("folio_type"), "reservation": doc.get("reservation"),
		"invoice_date": str(inv_date),
		"due_date": str(due_date_for(account, inv_date, doc.property)),
		"amount": _round_currency(balance, places),
		"account_balance": _round_currency(account_balance, places)})
	# money the company already paid ahead (an unapplied credit) settles
	# this new bill straight away
	applied = apply_unapplied_credit(account, only_folio=doc.name)
	out = {"account": account, "amount": balance, "balance": account_balance,
	       "applied_from_credit": sum(r["amount"] for r in applied)}
	if credit and not credit.get("ok"):
		out["credit"] = credit
	return out


def reverse_city_ledger_transfer(folio: str, reason: str) -> float:
	"""Undo transfer_to_city_ledger for a folio whose checkout is being
	reinstated: the bill comes back to the stay and leaves the company's
	account. Refused once the company has paid any of it. Returns the
	amount brought back (0 when the folio was never billed on)."""
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	doc = frappe.get_doc("Folio", folio)
	places = max(_currency_places(doc.property), 2)
	min_bal = 0.9 * (10 ** -places)
	out = [p for p in doc.payments if p.mode == "Company Credit"
	       and (p.reference or "").startswith(("city-ledger:", "city-ledger-back:"))]
	net = _round_currency(sum((_money(p.amount) for p in out), Decimal(0)), places)
	if net <= min_bal:
		return 0
	account = out[0].reference.split(":", 1)[1]
	_lock_account(account)
	# company payments are applied to the bill on its ledger (as in
	# city_ledger_open_folios); a credit note lowers what is billed. Locking
	# reads: a payment that landed while this waited must count.
	paid = sum(float(r.credit or 0) - float(r.debit or 0) for r in frappe.db.sql(
		"""SELECT credit, debit FROM `tabFolio Ledger Entry`
		   WHERE folio = %s AND source_doctype = 'City Ledger Entry' FOR UPDATE""",
		doc.name, as_dict=True))
	billed = sum(float(r.debit or 0) - float(r.credit or 0) for r in frappe.db.sql(
		"""SELECT debit, credit FROM `tabCity Ledger Entry`
		   WHERE folio = %s AND account = %s AND kind != 'Payment' FOR UPDATE""",
		(doc.name, account), as_dict=True))
	if float(paid or 0) > min_bal:
		frappe.throw(frappe._("The company has already paid part of this bill (or money it "
		              "paid ahead was applied), so the checkout can't be undone. Finance "
		              "can correct it on the account."))
	if billed < net - min_bal:
		frappe.throw(frappe._("A credit note or adjustment already changed this bill on the "
		              "company's account, so the checkout can't be undone. Finance can "
		              "correct it on the account."))
	bd = get_business_date(doc.property)
	row = doc.append("payments", {
		"posting_date": bd, "payment_kind": "Payment", "mode": "Company Credit",
		"amount": -net, "reference": f"city-ledger-back:{account}",
	})
	from kamra.folio import _recalculate
	_recalculate(doc, payments_only=True)
	doc.save(ignore_permissions=True)
	record_payment_ledger(doc, row.as_dict())
	company = frappe.db.get_value("City Ledger Account", account, "company")
	write_ledger_entry(
		property=doc.property, folio=doc.name, ledger="AR", credit=net,
		description=f"Back from city ledger {company}",
		source_doctype="Folio", source_name=doc.name)
	frappe.get_doc({
		"doctype": "City Ledger Entry", "account": account,
		"property": doc.property, "posting_date": bd, "kind": "Credit Note",
		"folio": doc.name, "debit": 0, "credit": net, "reference": doc.name,
		"notes": f"Checkout reinstated: {reason}",
	}).insert(ignore_permissions=True)
	_sync_account_balance(account)
	return net


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Front Desk", "Kamra Agent")
def city_ledger_transfer(folio: str, company: str | None = None,
                         pin: str | None = None,
                         credit_override_reason: str | None = None):
	"""Move a folio's unpaid balance to the company's city ledger. Runs the
	property's credit control: over the credit limit or with overdue bills
	it warns, or refuses (CREDIT_BLOCKED) unless Finance or a Hotel Admin
	passes `credit_override_reason`. Agents can't override."""
	from kamra.authz import require_cashier_pin
	from kamra.receivables import assert_billable
	doc = frappe.get_doc("Folio", folio)
	require_cashier_pin(doc.property, pin)
	# the stay's company too, not only one passed in: a restricted account
	# takes no new bills either way
	company = _transfer_company(doc, company)
	if company:
		assert_billable(frappe.db.get_value(
			"City Ledger Account",
			{"property": doc.property, "company": company, "disabled": 0}, "name"))
	return transfer_to_city_ledger(
		folio, company, credit_override_reason=credit_override_reason)


# A company payment is one City Ledger Entry (kind Payment, no folio) that
# reduces the account. What it pays is recorded on the books: one AR credit
# per folio in Folio Ledger Entry, sourced to that City Ledger Entry. The
# part not applied to any folio stays on the account as unapplied credit
# (the AR ledger needs a folio, so it has no AR entry until it is applied).

def _payment_code() -> str | None:
	code = PAYMENT_CODES["Payment"][0]
	if not frappe.db.exists("Transaction Code", code):
		ensure_default_transaction_codes()
	return code if frappe.db.exists("Transaction Code", code) else None


def city_ledger_open_folios(account: str) -> list[dict]:
	"""Every folio billed to this account, oldest bill first: what was
	billed (transfers less credit notes), what company payments have
	cleared, and what is still owed."""
	billed = frappe.db.sql(
		"""
		SELECT folio,
		       MIN(CASE WHEN kind = 'Invoice'
		                 THEN COALESCE(invoice_date, posting_date) END) AS invoice_date,
		       MIN(CASE WHEN kind = 'Invoice' THEN due_date END) AS due_date,
		       MIN(posting_date) AS first_date,
		       MAX(CASE WHEN kind = 'Invoice' THEN invoice_number END) AS invoice_number,
		       MAX(disputed) AS disputed, MAX(dispute_note) AS dispute_note,
		       COALESCE(SUM(debit - credit), 0) AS billed
		FROM `tabCity Ledger Entry`
		WHERE account = %s AND IFNULL(folio, '') != '' AND kind != 'Payment'
		GROUP BY folio
		""",
		account, as_dict=True,
	)
	paid = dict(frappe.db.sql(
		"""
		SELECT e.folio, COALESCE(SUM(e.credit - e.debit), 0)
		FROM `tabFolio Ledger Entry` e
		JOIN `tabCity Ledger Entry` c ON c.name = e.source_name
		WHERE e.source_doctype = 'City Ledger Entry' AND c.account = %s
		GROUP BY e.folio
		""",
		account,
	))
	places = _account_places(account)
	out = []
	days = None
	for r in billed:
		p = _money(paid.get(r.folio))
		inv = str(r.invoice_date or r.first_date)
		due = r.due_date
		if not due:
			# a bill raised before due dates were recorded: invoice date +
			# the account's terms today (the backfill patch stores it)
			if days is None:
				days = effective_credit_days(account)
			from frappe.utils import add_days
			due = add_days(inv, days)
		billed_dec = _money(r.billed)
		out.append({
			"folio": r.folio,
			"invoice_number": r.invoice_number,
			"invoice_date": inv,
			"due_date": str(due),
			"billed": _round_currency(billed_dec, places),
			"paid": _round_currency(p, places),
			"outstanding": _round_currency(billed_dec - p, places),
			"disputed": int(r.disputed or 0),
			"dispute_note": r.dispute_note,
		})
	out.sort(key=lambda r: (r["invoice_date"], r["folio"]))
	return out


def locked_account_figures(account: str) -> dict:
	"""Open bills and the account balance from a locking read.

	The caller holds the City Ledger Account row. A plain SUM after that
	wait can still be the snapshot from the start of the request, so two
	transfers would each move the full amount. These reads are FOR UPDATE.
	"""
	places = _account_places(account)
	entries = frappe.db.sql(
		"""SELECT folio, kind, debit, credit, posting_date, invoice_date,
		          due_date, invoice_number, disputed, dispute_note
		   FROM `tabCity Ledger Entry`
		   WHERE account = %s
		   FOR UPDATE""",
		account, as_dict=True)
	applied = frappe.db.sql(
		"""SELECT e.folio, e.credit, e.debit
		   FROM `tabFolio Ledger Entry` e
		   JOIN `tabCity Ledger Entry` c ON c.name = e.source_name
		   WHERE e.source_doctype = 'City Ledger Entry' AND c.account = %s
		   FOR UPDATE""",
		account, as_dict=True)
	ar = _round_currency(
		sum((_money(e.debit) - _money(e.credit) for e in entries), Decimal(0)),
		places,
	)
	paid: dict[str, Decimal] = {}
	for row in applied:
		if not row.folio:
			continue
		paid[row.folio] = paid.get(row.folio, Decimal(0)) + _money(row.credit) - _money(row.debit)
	groups: dict[str, dict] = {}
	for e in entries:
		if not e.folio or e.kind == "Payment":
			continue
		g = groups.setdefault(e.folio, {
			"billed": Decimal(0), "invoice_date": None, "due": None,
			"first": None, "number": None, "disputed": 0, "note": None,
		})
		g["billed"] += _money(e.debit) - _money(e.credit)
		if e.disputed:
			g["disputed"], g["note"] = 1, g["note"] or e.dispute_note
		posted = str(e.posting_date)
		if g["first"] is None or posted < g["first"]:
			g["first"] = posted
		if e.kind == "Invoice":
			inv = str(e.invoice_date or e.posting_date)
			if g["invoice_date"] is None or inv < g["invoice_date"]:
				g["invoice_date"] = inv
			if e.due_date and (g["due"] is None or str(e.due_date) < str(g["due"])):
				g["due"] = str(e.due_date)
			number = e.invoice_number or ""
			if g["number"] is None or number > g["number"]:
				g["number"] = number
	days = None
	out = []
	for folio, g in groups.items():
		inv = g["invoice_date"] or g["first"]
		due = g["due"]
		if not due:
			if days is None:
				days = effective_credit_days(account)
			from frappe.utils import add_days
			due = str(add_days(inv, days))
		billed = _round_currency(g["billed"], places)
		settled = _round_currency(paid.get(folio, Decimal(0)), places)
		out.append({
			"folio": folio,
			"invoice_number": g["number"],
			"invoice_date": inv,
			"due_date": str(due),
			"billed": billed,
			"paid": settled,
			"outstanding": _round_currency(_money(billed) - _money(settled), places),
			"disputed": g["disputed"],
			"dispute_note": g["note"],
		})
	out.sort(key=lambda r: (r["invoice_date"], r["folio"]))
	outstanding = _round_currency(
		sum((_money(max(r["outstanding"], 0)) for r in out), Decimal(0)),
		places,
	)
	unapplied = _round_currency(max(_money(outstanding) - _money(ar), Decimal(0)), places)
	return {"open_items": out, "unapplied_credit": unapplied, "ar_balance": ar}


def _unapplied_payments(account: str) -> list[dict]:
	"""Company payments on this account with money not yet applied to a
	folio, oldest first. Locking reads: callers hold the account."""
	places = _account_places(account)
	eps = 0.5 * (10 ** -places)
	rows = frappe.db.sql(
		"""
		SELECT name, posting_date, reference, credit - debit AS amount
		FROM `tabCity Ledger Entry`
		WHERE account = %(account)s AND kind = 'Payment' AND IFNULL(folio, '') = ''
		  AND credit > 0
		  AND name NOT IN (SELECT reverses FROM `tabCity Ledger Entry`
		                   WHERE account = %(account)s AND IFNULL(reverses, '') != '')
		ORDER BY posting_date ASC, creation ASC
		FOR UPDATE
		""",
		{"account": account}, as_dict=True,
	)
	applied: dict[str, Decimal] = {}
	for e in frappe.db.sql(
			"""SELECT e.source_name, e.credit, e.debit
			   FROM `tabFolio Ledger Entry` e
			   JOIN `tabCity Ledger Entry` c ON c.name = e.source_name
			   WHERE e.source_doctype = 'City Ledger Entry' AND c.account = %s
			   FOR UPDATE""", account, as_dict=True):
		applied[e.source_name] = (applied.get(e.source_name, Decimal(0))
		                          + _money(e.credit) - _money(e.debit))
	out = []
	for r in rows:
		remaining = _round_currency(_money(r.amount) - applied.get(r.name, Decimal(0)), places)
		if remaining > eps:
			out.append({"name": r.name, "posting_date": str(r.posting_date),
			            "reference": r.reference, "remaining": remaining})
	return out


def _post_ar_credit(acc, payment: str, folio: str, amount: float,
                    reference: str | None = None,
                    business_date: str | None = None) -> str:
	places = max(_currency_places(acc.property), 2)
	return write_ledger_entry(
		property=acc.property,
		folio=folio,
		ledger="AR",
		credit=_round_currency(amount, places),
		description=f"City ledger payment {acc.company}"
		            + (f" · {reference}" if reference else ""),
		transaction_code=_payment_code(),
		source_doctype="City Ledger Entry",
		source_name=payment,
		business_date=business_date,
	)


def _allocation_plan(account: str, amount: float, allocations=None) -> list[dict]:
	"""[{folio, amount}] for a payment: oldest bill first by default, or
	the caller's explicit folios (each within what that folio still owes,
	all within the payment). Whatever is left stays unapplied. The caller
	holds the account (_lock_account); the bills come from a locking read."""
	places = _account_places(account)
	eps = 0.5 * (10 ** -places)
	open_items = {r["folio"]: r for r in locked_account_figures(account)["open_items"]
	              if r["outstanding"] > eps}
	if allocations in (None, "", []):
		plan, left = [], _round_currency(amount, places)
		for r in open_items.values():
			if left <= eps:
				break
			take = _round_currency(min(_money(left), _money(r["outstanding"])), places)
			plan.append({"folio": r["folio"], "amount": take})
			left = _round_currency(_money(left) - _money(take), places)
		return plan
	if isinstance(allocations, str):
		allocations = json.loads(allocations)
	plan, seen, total = [], set(), Decimal(0)
	for a in allocations or []:
		folio = (a or {}).get("folio")
		amt = _round_currency((a or {}).get("amount") or 0, places)
		if not amt:
			continue
		if folio in seen:
			frappe.throw(f"{folio} is listed twice.")
		seen.add(folio)
		item = open_items.get(folio)
		if not item:
			frappe.throw(f"{folio} has nothing open on this city ledger account.")
		if amt < 0:
			frappe.throw("Allocation amounts must be positive.")
		if amt > item["outstanding"] + eps:
			frappe.throw(f"{folio} owes {item['outstanding']:,.{places}f} - "
			             f"can't apply {amt:,.{places}f} to it.")
		total += _money(amt)
		plan.append({"folio": folio, "amount": amt})
	if float(total) > float(amount) + eps:
		frappe.throw(f"Allocations ({float(total):,.{places}f}) are more than the payment "
		             f"({float(amount):,.{places}f}).")
	return plan


def apply_unapplied_credit(account: str, only_folio: str | None = None,
                           backdate: bool = False) -> list[dict]:
	"""Apply money the company paid but that is not yet on any folio -
	oldest payment to oldest open bill. `only_folio` limits it to one bill
	(a fresh transfer); `backdate` dates each AR credit to the later of the
	payment and the bill (used by the backfill patch)."""
	_lock_account(account)
	acc = frappe.get_doc("City Ledger Account", account)
	places = max(_currency_places(acc.property), 2)
	eps = 0.5 * (10 ** -places)
	items = [r for r in locked_account_figures(account)["open_items"]
	         if r["outstanding"] > eps
	         and (not only_folio or r["folio"] == only_folio)]
	applied = []
	for p in _unapplied_payments(account):
		left = p["remaining"]
		for r in items:
			if left <= eps:
				break
			if r["outstanding"] <= eps:
				continue
			take = _round_currency(min(_money(left), _money(r["outstanding"])), places)
			bd = max(p["posting_date"], r["invoice_date"]) if backdate else None
			_post_ar_credit(acc, p["name"], r["folio"], take,
			                reference=p["reference"], business_date=bd)
			r["outstanding"] = _round_currency(_money(r["outstanding"]) - _money(take), places)
			left = _round_currency(_money(left) - _money(take), places)
			applied.append({"payment": p["name"], "folio": r["folio"],
			                "amount": take})
	return applied


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin", "Kamra Agent")
@kept_in_erp("receivables")
def city_ledger_settle(account: str, amount: float, mode: str = "Bank Transfer",
                       reference: str | None = None, allocations=None,
                       idempotency_key: str | None = None,
                       received_on: str | None = None, pin: str | None = None):
	"""Record a company's payment against its city ledger account and clear
	the AR it pays. By default it pays the oldest open bills first;
	`allocations` ([{folio, amount}]) names the folios instead. Any excess
	stays on the account as unapplied credit and settles the company's next
	bill. `received_on` is the date the money arrived (the business date
	when left out, never later).

	An AI agent's payment is not posted: it waits as a Company Payment
	Request ({"pending": True, ...}) until Finance confirms it with a PIN
	(decide_city_ledger_payment). With the property's "PIN on company
	payments" setting on, a desk payment asks for the user's PIN too.

	Pass idempotency_key (one per "Record payment" press): a retry with the
	same key returns the first result and posts nothing. Two payments on
	one account at once run one after the other, so they never both clear
	the same bill."""
	from kamra.credit import _is_agent
	if float(amount or 0) <= 0:
		frappe.throw("Amount must be positive.")
	key = (idempotency_key or "").strip()[:140] or None
	_lock_account(account)
	if key:
		first = _settled_with_key(key) or _requested_with_key(key)
		if first:
			if first["account"] != account:
				frappe.throw(frappe._("This payment was already recorded on {0}.").format(
					first["account"]))
			return first
	acc = frappe.get_doc("City Ledger Account", account)
	places = max(_currency_places(acc.property), 2)
	amount = _round_currency(amount, places)
	if amount <= 0:
		frappe.throw("Amount must be positive.")
	if acc.disabled:
		frappe.throw("This city ledger account is disabled.")
	received = _received_on(acc.property, received_on)
	plan = _allocation_plan(account, amount, allocations)
	if _is_agent():
		return _request_company_payment(acc, amount, mode, reference, plan, key, received)
	from kamra.settings import get_setting
	if int(get_setting(acc.property, "city_ledger_payment_pin") or 0):
		from kamra.authz import verify_supervisor
		verify_supervisor(acc.property, frappe.session.user, pin)
	return _post_company_payment(acc, amount, mode, reference, plan, key, received)


def _received_on(property: str, value) -> str:
	"""The date a company payment arrived: the business date by default,
	an earlier date when the bank credited it before it was entered."""
	from frappe.utils import getdate
	bd = get_business_date(property)
	if not value:
		return bd
	if getdate(value) > getdate(bd):
		frappe.throw(frappe._("The received date can't be after the business date ({0}).").format(bd))
	return str(getdate(value))


def _post_company_payment(acc, amount: float, mode: str, reference: str | None,
                          plan: list[dict], key: str | None, received: str,
                          note: str | None = None) -> dict:
	"""Post a company payment the caller has planned under the account
	lock: one City Ledger Entry and an AR credit per folio it clears."""
	bd = get_business_date(acc.property)
	ref = (reference or "").strip() or mode
	payment = frappe.get_doc({
		"doctype": "City Ledger Entry",
		"account": acc.name,
		"property": acc.property,
		"posting_date": bd,
		"received_on": received,
		"kind": "Payment",
		"debit": 0,
		"credit": amount,
		"reference": ref[:140],
		"notes": f"{mode}" + (f" · {reference}" if reference else ""),
		"idempotency_key": key,
	}).insert(ignore_permissions=True)
	for a in plan:
		_post_ar_credit(acc, payment.name, a["folio"], a["amount"], reference=ref)
	balance = _sync_account_balance(acc.name)
	places = max(_currency_places(acc.property), 2)
	applied_total = _round_currency(sum((_money(a["amount"]) for a in plan), Decimal(0)), places)
	from kamra.webhooks import emit_ar
	emit_ar("ar.payment_recorded", acc.property, {
		"account": acc.name, "company": acc.company, "payment": payment.name,
		"posting_date": str(bd), "mode": mode, "reference": reference or None,
		"amount": amount,
		"applied": [{"folio": a["folio"], "amount": _round_currency(a["amount"], places)}
		            for a in plan],
		"unapplied": _round_currency(_money(amount) - _money(applied_total), places),
		"account_balance": _round_currency(balance, places)})
	from kamra.savings import log_action
	log_action("city_ledger_settle", "City Ledger Account", acc.name,
	           acc.property,
	           rationale=f"{acc.company} paid {amount:,.{places}f} by {mode}"
	                     + (f" on {received}" if received != bd else "")
	                     + f"; applied {applied_total:,.{places}f} to {len(plan)} folio(s)"
	                     + (f"; {note}" if note else ""))
	return {
		"account": acc.name,
		"payment": payment.name,
		"balance": balance,
		"applied": plan,
		"unapplied": _round_currency(_money(amount) - _money(applied_total), places),
	}


def _request_company_payment(acc, amount: float, mode: str, reference: str | None,
                             plan: list[dict], key: str | None, received: str) -> dict:
	"""An agent's company payment: kept as a request, with the bills it
	would clear frozen, until Finance confirms it. Nothing touches the
	account or the books."""
	from kamra.api import agent_channel
	from kamra.savings import log_action
	req = frappe.get_doc({
		"doctype": "Company Payment Request",
		"property": acc.property, "account": acc.name, "company": acc.company,
		"amount": amount, "mode": mode, "reference": (reference or "").strip()[:140] or None,
		"received_on": received, "allocations": json.dumps(plan),
		"idempotency_key": key, "status": "Pending",
		"requested_by": frappe.session.user, "requested_on": now_datetime(),
		"channel": agent_channel() or "API",
	}).insert(ignore_permissions=True)
	log_action("city_ledger_payment_requested", "City Ledger Account", acc.name,
	           acc.property, approval_status="Pending",
	           rationale=f"{acc.company} paid {amount:,.2f} by {mode} (as reported, "
	                     f"{req.name}); waits for Finance to confirm")
	return _request_result(req)


def _request_result(req) -> dict:
	plan = json.loads(req.allocations or "[]")
	places = max(_currency_places(req.get("property")), 2)
	return {
		"pending": req.status == "Pending",
		"status": req.status,
		"request": req.name,
		"account": req.account,
		"amount": float(req.amount),
		"applied": plan,
		"unapplied": _round_currency(_money(req.amount) - sum((_money(a["amount"]) for a in plan), Decimal(0)), places),
		"payment": req.payment,
		"message": frappe._("Recorded for Finance to confirm. It does not change the "
		                    "account until a Finance user confirms it with their PIN.")
		           if req.status == "Pending" else None,
	}


def _requested_with_key(key: str) -> dict | None:
	name = frappe.db.get_value("Company Payment Request",
	                           {"idempotency_key": key}, "name")
	if not name:
		return None
	out = _request_result(frappe.get_doc("Company Payment Request", name))
	out["idempotent_replay"] = True
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin")
@kept_in_erp("receivables")
def decide_city_ledger_payment(request: str, approve: int = 1, note: str = "",
                               pin: str | None = None):
	"""Confirm or reject a company payment an agent recorded. Confirming
	needs the Finance user's own PIN every time and posts exactly what was
	proposed: the amount, mode, reference, received date and the bills it
	clears. If one of those bills was paid since, it is refused; reject it
	and record the payment again. A rejection needs a note. AI agents never
	decide."""
	from frappe.utils import cint

	from kamra.authz import assert_property_access, verify_supervisor
	from kamra.credit import _is_agent
	from kamra.savings import log_action
	if _is_agent():
		frappe.throw(frappe._("An AI agent can't confirm a company payment. Ask Finance."),
		             frappe.PermissionError)
	req = frappe.get_doc("Company Payment Request", request, for_update=True)
	assert_property_access(req.property)
	if req.status != "Pending":
		frappe.throw(frappe._("This payment was already {0}.").format(
			frappe._(req.status).lower()))
	me = frappe.session.user
	note = (note or "").strip()
	if cint(approve):
		if me == req.requested_by:
			frappe.throw(frappe._("You recorded this payment; another Finance user confirms it."),
			             frappe.PermissionError)
		verify_supervisor(req.property, me, pin)
		_lock_account(req.account)
		acc = frappe.get_doc("City Ledger Account", req.account)
		proposed = json.loads(req.allocations or "[]")
		# the same bills and amounts, checked against what they owe now
		plan = _allocation_plan(req.account, float(req.amount), proposed) if proposed else []
		out = _post_company_payment(
			acc, float(req.amount), req.mode or "Bank Transfer", req.reference, plan,
			req.idempotency_key, str(req.received_on or get_business_date(req.property)),
			note=f"confirmed {req.name} by {me}")
		req.update({"status": "Confirmed", "payment": out["payment"]})
	else:
		if not note:
			frappe.throw(frappe._("Say why the payment is rejected - it goes on the record."))
		req.status = "Rejected"
		out = {"account": req.account}
		log_action("city_ledger_payment_rejected", "City Ledger Account", req.account,
		           req.property, approver=me, approval_status="Rejected",
		           rationale=f"Rejected {req.name} ({float(req.amount):,.2f}): {note}")
	req.update({"decided_by": me, "decided_on": now_datetime(), "decision_note": note or None})
	req.flags.kamra_decision = True
	req.save(ignore_permissions=True)
	return {**out, "request": req.name, "status": req.status}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin")
@kept_in_erp("receivables")
def reverse_city_ledger_payment(payment: str, reason: str | None = None,
                                reason_code: str | None = None, pin: str | None = None):
	"""Undo a company payment: a bounced cheque, or money put on the wrong
	account. Posts the opposite AR leg for every bill the payment cleared
	(those bills are owed again, with their old due dates), takes back any
	credit it left unapplied, and logs the reason. A payment is reversed
	once; AI agents can't reverse."""
	from kamra.authz import assert_property_access, require_cashier_pin
	from kamra.credit import _is_agent
	from kamra.savings import log_action
	if _is_agent():
		frappe.throw(frappe._("An AI agent can't reverse a company payment. Ask Finance."),
		             frappe.PermissionError)
	row = frappe.db.get_value(
		"City Ledger Entry", payment,
		["account", "property", "kind", "folio", "credit", "debit", "reverses", "reference"],
		as_dict=True)
	if not row or row.kind != "Payment" or row.folio or row.reverses \
			or float(row.credit or 0) <= 0:
		frappe.throw(frappe._("{0} is not a company payment.").format(payment))
	assert_property_access(row.property)
	require_cashier_pin(row.property, pin)
	why = require_reason("Payment Reversal", reason_code, reason or "", property=row.property)
	if reason_code and (reason or "").strip():
		why = f"{reason_code}: {reason.strip()}"
	_lock_account(row.account)
	if frappe.db.sql("""SELECT name FROM `tabCity Ledger Entry`
	                    WHERE reverses = %s FOR UPDATE""", payment):
		frappe.throw(frappe._("This payment was already reversed."))
	acc = frappe.get_doc("City Ledger Account", row.account)
	places = max(_currency_places(acc.property), 2)
	eps = 0.5 * (10 ** -places)
	per_folio: dict[str, Decimal] = {}
	for e in frappe.db.sql(
			"""SELECT folio, credit, debit FROM `tabFolio Ledger Entry`
			   WHERE source_doctype = 'City Ledger Entry' AND source_name = %s
			   ORDER BY creation ASC FOR UPDATE""", payment, as_dict=True):
		per_folio[e.folio] = per_folio.get(e.folio, Decimal(0)) + _money(e.credit) - _money(e.debit)
	amount = _round_currency(_money(row.credit) - _money(row.debit), places)
	rev = frappe.get_doc({
		"doctype": "City Ledger Entry",
		"account": acc.name, "property": acc.property,
		"posting_date": get_business_date(acc.property),
		"kind": "Payment", "debit": amount, "credit": 0,
		"reference": f"Reversal {row.reference or payment}"[:140],
		"notes": f"Reversed {payment}: {why}", "reverses": payment,
	}).insert(ignore_permissions=True)
	reopened = []
	for folio, amt_dec in per_folio.items():
		amt = _round_currency(amt_dec, places)
		if amt <= eps:
			continue
		write_ledger_entry(
			property=acc.property, folio=folio, ledger="AR", debit=amt,
			description=f"City ledger payment reversed {acc.company} · {why}",
			transaction_code=_payment_code(),
			source_doctype="City Ledger Entry", source_name=rev.name)
		reopened.append({"folio": folio, "amount": amt})
	balance = _sync_account_balance(acc.name)
	log_action("city_ledger_payment_reversed", "City Ledger Account", acc.name,
	           acc.property,
	           rationale=f"Reversed {acc.company}'s payment {payment} of {amount:,.{places}f}: {why}")
	return {"account": acc.name, "payment": payment, "reversal": rev.name,
	        "amount": amount, "reopened": reopened, "balance": balance,
	        "unapplied_removed": _round_currency(
	            _money(amount) - sum((_money(r["amount"]) for r in reopened), Decimal(0)),
	            places,
	        )}


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin")
@kept_in_erp("receivables")
def set_city_ledger_dispute(account: str, folio: str, disputed: int = 1,
                            note: str | None = None):
	"""Mark a company bill as disputed (or clear it). A disputed bill gets no
	payment reminders and does not count towards the overdue credit block;
	it stays on the account, in aging and on statements, flagged."""
	from frappe.utils import cint

	from kamra.authz import assert_property_access
	from kamra.credit import _is_agent
	from kamra.savings import log_action
	if _is_agent():
		frappe.throw(frappe._("An AI agent can't put a bill in dispute. Ask Finance."),
		             frappe.PermissionError)
	acc = frappe.get_doc("City Ledger Account", account)
	assert_property_access(acc.property)
	note = (note or "").strip()
	flag = 1 if cint(disputed) else 0
	if flag and not note:
		frappe.throw(frappe._("Say what the company disputes - it shows on the bill."))
	names = frappe.get_all("City Ledger Entry", pluck="name", filters={
		"account": account, "folio": folio, "kind": ("!=", "Payment")})
	if not names:
		frappe.throw(frappe._("{0} is not billed on this account.").format(folio))
	for name in names:
		frappe.db.set_value("City Ledger Entry", name,
		                    {"disputed": flag, "dispute_note": note[:500] if flag else None})
	log_action("city_ledger_dispute" if flag else "city_ledger_dispute_cleared",
	           "Folio", folio, acc.property,
	           rationale=f"{acc.company}: " + (note or "dispute cleared"))
	return {"account": account, "folio": folio, "disputed": flag}




def _settled_with_key(key: str) -> dict | None:
	"""What city_ledger_settle returned the first time for this key, rebuilt
	from the books, or None when no payment carries it."""
	row = frappe.db.sql(
		"""SELECT name, account, credit - debit AS amount FROM `tabCity Ledger Entry`
		   WHERE idempotency_key = %s AND kind = 'Payment' LIMIT 1 FOR UPDATE""",
		key, as_dict=True)
	if not row:
		return None
	row = row[0]
	places = _account_places(row.account)
	per_folio: dict[str, Decimal] = {}
	for e in frappe.db.sql(
			"""SELECT folio, credit, debit FROM `tabFolio Ledger Entry`
			   WHERE source_doctype = 'City Ledger Entry' AND source_name = %s
			   ORDER BY creation ASC""", row.name, as_dict=True):
		per_folio[e.folio] = per_folio.get(e.folio, Decimal(0)) + _money(e.credit) - _money(e.debit)
	applied = [{"folio": f, "amount": _round_currency(a, places)} for f, a in per_folio.items()]
	return {
		"account": row.account,
		"payment": row.name,
		"balance": float(frappe.db.get_value("City Ledger Account", row.account, "balance",
		                                        for_update=True) or 0),
		"applied": applied,
		"unapplied": _round_currency(
			_money(row.amount) - sum((_money(a["amount"]) for a in applied), Decimal(0)),
			places,
		),
		"duplicate": True,
		"idempotent_replay": True,
	}


# Aging is by DUE date: a bill is "not due" until invoice date + the
# company's credit days, then 1-30 / 31-60 / 61-90 / 90+ days overdue.
# The older invoice-age keys (current / b30 / b60 / b90 / b90p, 30-day steps
# from the invoice date) are still returned for callers that read them.
DUE_BUCKETS = ("not_due", "d1_30", "d31_60", "d61_90", "d90p")
INVOICE_AGE_BUCKETS = ("current", "b30", "b60", "b90", "b90p")


def _netted(open_items: list[dict], unapplied: float, places: int = 2) -> list[tuple[dict, float]]:
	"""(bill, what it still counts for) oldest first, with money the company
	paid ahead (unapplied credit) netted off the oldest bills - so the
	buckets add up to the account balance."""
	eps = 0.5 * (10 ** -places)
	credit = max(float(unapplied), 0.0)
	eps = 0.5 * (10 ** -places)
	out = []
	for r in open_items:
		amt = float(r["outstanding"])
		if amt <= 0:
			continue
		if credit > 0:
			take = min(credit, amt)
			amt -= take
			credit -= take
		if amt <= eps:
			continue
		out.append((r, amt))
	return out


def aging_date(property: str | None) -> str:
	"""The day aging, reminders and the overdue check count from: the
	property's business date, so they agree with night audit around
	midnight."""
	return get_business_date(property)


def days_overdue(item: dict, today=None) -> int:
	from frappe.utils import date_diff, getdate
	return date_diff(getdate(today or nowdate()), item["due_date"])


def _due_bucket(overdue: int) -> str:
	return ("not_due" if overdue <= 0 else "d1_30" if overdue <= 30 else
	        "d31_60" if overdue <= 60 else "d61_90" if overdue <= 90 else "d90p")


def _age_buckets(open_items: list[dict], unapplied: float, today=None, places: int = 2) -> dict:
	"""Aging as of `today`: pass the property's business date, so it
	agrees with night audit around midnight. Disputed bills stay in their
	bucket and are also summed under `disputed`."""
	from frappe.utils import date_diff, getdate
	buckets = dict.fromkeys(DUE_BUCKETS + INVOICE_AGE_BUCKETS, Decimal(0))
	today = getdate(today or nowdate())
	oldest_due = None
	disputed = Decimal(0)
	for r, amt in _netted(open_items, unapplied, places=places):
		amt_dec = _money(amt)
		if r.get("disputed"):
			disputed += amt_dec
		late = days_overdue(r, today)
		buckets[_due_bucket(late)] += amt_dec
		if late > 0 and (oldest_due is None or r["due_date"] < oldest_due):
			oldest_due = r["due_date"]
		age = date_diff(today, r["invoice_date"])
		key = ("current" if age <= 30 else "b30" if age <= 60 else
		       "b60" if age <= 90 else "b90" if age <= 120 else "b90p")
		buckets[key] += amt_dec
	out = {k: _round_currency(v, places) for k, v in buckets.items()}
	out["overdue"] = _round_currency(sum((_money(out[k]) for k in DUE_BUCKETS[1:]), Decimal(0)), places)
	out["oldest_overdue_due_date"] = oldest_due
	out["disputed"] = _round_currency(disputed, places)
	return out


def overdue_past_grace(open_items: list[dict], unapplied: float,
                       grace_days: int = 0, today=None, places: int = 2) -> tuple[float, str | None]:
	"""What the company owes on bills more than `grace_days` past their due
	date (as of `today`, the business date), and the oldest such due date.
	A disputed bill doesn't count."""
	total, oldest = Decimal(0), None
	today = today or nowdate()
	for r, amt in _netted(open_items, unapplied, places=places):
		if r.get("disputed"):
			continue
		if days_overdue(r, today) > int(grace_days or 0):
			total += _money(amt)
			if oldest is None or r["due_date"] < oldest:
				oldest = r["due_date"]
	return _round_currency(total, places), oldest


def _account_position(account: str) -> dict:
	open_items = city_ledger_open_folios(account)
	property = frappe.db.get_value("City Ledger Account", account, "property")
	places = max(_currency_places(property), 2)
	row = frappe.db.sql(
		"""SELECT COALESCE(SUM(debit), 0) AS total_debit,
		          COALESCE(SUM(credit), 0) AS total_credit,
		          COALESCE(SUM(debit - credit), 0) AS balance
		   FROM `tabCity Ledger Entry` WHERE account = %s""",
		account, as_dict=True)[0]
	balance = _money(row.balance)
	outstanding = _round_currency(
		sum((_money(max(r["outstanding"], 0)) for r in open_items), Decimal(0)),
		places,
	)
	unapplied = _round_currency(max(_money(outstanding) - balance, Decimal(0)), places)
	return {
		"open_items": open_items,
		"open_balance": outstanding,
		"unapplied_credit": unapplied,
		"total_debit": _round_currency(row.total_debit, places),
		"total_credit": _round_currency(row.total_credit, places),
		"credit_days": effective_credit_days(account),
		**_age_buckets(open_items, unapplied, aging_date(property), places=places),
	}


def _erp_aging(property: str, rows: list[dict]) -> list[dict]:
	"""The aging rows of the same shape as _account_position, from the ERP's
	Customer receivables (open vouchers by Payment Ledger Entry)."""
	today = aging_date(property)
	places = _currency_places(property)
	out = []
	for r in rows:
		out.append({
			"name": r["account"], "company": r["company"],
			"account_number": r["account_number"],
			"balance": r["balance"], "credit_limit": r["credit_limit"],
			"open_balance": r["open_balance"],
			"unapplied_credit": r["unapplied_credit"],
			"credit_days": effective_credit_days(r["account"], property),
			**_age_buckets(r["open_items"], r["unapplied_credit"], today, places=places),
		})
	return out


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin", "Front Desk", "Night Auditor", "Kamra Agent")
def city_ledger_aging(property: str):
	"""Every company's AR at the property, aged by due date (not_due,
	d1_30, d31_60, d61_90, d90p and their sum `overdue`). The invoice-age
	keys (current, b30, b60, b90, b90p) are kept for older callers.

	While the ERP keeps the receivables these are its Customer receivables
	(a Payment Entry there is seen), never this app's City Ledger Entry rows."""
	places = max(_currency_places(property), 2)
	src = receivables_source(property)
	if src.in_erp:
		out = _erp_aging(property, src.rows)
	else:
		accounts = frappe.get_all(
			"City Ledger Account",
			filters={"property": property, "disabled": 0},
			fields=["name", "company", "account_number", "balance", "credit_limit"],
		)
		out = []
		for a in accounts:
			pos = _account_position(a.name)
			pos.pop("open_items")
			out.append({**a, **pos})
	totals = {
		k: _round_currency(sum((_money(a[k]) for a in out), Decimal(0)), places)
		for k in (*DUE_BUCKETS, "overdue", "disputed")
	}
	return {"accounts": out, "totals": totals}


def payment_bills(account: str, payments: list[str]) -> dict[str, list]:
	"""{payment: [{folio, invoice_number, guest_name, amount}]}: the bills each
	company payment cleared (the AR credits it posted per folio), so a bill
	paid in full and gone from the open list is still traceable."""
	out: dict[str, list] = {}
	if not payments:
		return out
	places = _account_places(account)
	eps = 0.5 * (10 ** -places)
	for r in frappe.db.sql(
			"""SELECT e.source_name AS payment, e.folio, f.guest_name,
			          SUM(e.credit - e.debit) AS amount,
			          (SELECT MAX(c.invoice_number) FROM `tabCity Ledger Entry` c
			           WHERE c.account = %(a)s AND c.folio = e.folio
			             AND c.kind = 'Invoice') AS invoice_number
			   FROM `tabFolio Ledger Entry` e
			   LEFT JOIN `tabFolio` f ON f.name = e.folio
			   WHERE e.source_doctype = 'City Ledger Entry'
			     AND e.source_name IN %(p)s
			   GROUP BY e.source_name, e.folio, f.guest_name
			   HAVING ABS(SUM(e.credit - e.debit)) > %(eps)s
			   ORDER BY MIN(e.creation)""",
			{"a": account, "p": tuple(payments), "eps": eps}, as_dict=True):
		out.setdefault(r.payment, []).append({
			"folio": r.folio, "invoice_number": r.invoice_number,
			"guest_name": r.guest_name, "amount": _round_currency(r.amount, places)})
	return out


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin", "Front Desk", "Kamra Agent")
@kept_in_erp("receivables")
def city_ledger_history(account: str):
	"""Everything that ever moved on one company's account, oldest first, with
	the running balance: each bill (and the guest it was for), credit note,
	adjustment and payment (with the bills it cleared)."""
	from kamra.authz import assert_property_access
	prop = frappe.db.get_value("City Ledger Account", account, "property")
	assert_property_access(prop)
	places = max(_currency_places(prop), 2)
	rows = frappe.db.sql(
		"""SELECT c.name, c.posting_date, c.kind, c.folio, c.invoice_number,
		          c.due_date, c.debit, c.credit, c.reference, c.notes,
		          f.guest_name, f.reservation
		   FROM `tabCity Ledger Entry` c LEFT JOIN `tabFolio` f ON f.name = c.folio
		   WHERE c.account = %s ORDER BY c.posting_date, c.creation""",
		account, as_dict=True)
	bills = payment_bills(account, [r.name for r in rows if r.kind == "Payment"])
	balance, out = Decimal(0), []
	for r in rows:
		balance = balance + _money(r.debit) - _money(r.credit)
		bal_val = _round_currency(balance, places)
		out.append({**r, "posting_date": str(r.posting_date),
		            "debit": float(r.debit or 0), "credit": float(r.credit or 0),
		            "balance": bal_val, "applied": bills.get(r.name, [])})
	return {"account": account, "entries": out, "balance": _round_currency(balance, places)}


@frappe.whitelist()
@require_roles("Finance", "Hotel Admin", "Front Desk", "Kamra Agent")
@kept_in_erp("receivables")
def city_ledger_account(account: str):
	"""One company's city ledger: balance, aging, each open bill (oldest
	first) and recent payments - what the payment screen needs."""
	from kamra.settings import get_setting
	acc = frappe.get_doc("City Ledger Account", account)
	places = max(_currency_places(acc.property), 2)
	eps = 0.5 * (10 ** -places)
	pos = _account_position(account)
	# every bill on the account, paid ones too, so the account page is the
	# one list of a company's invoices; the open ones drive the statement
	bills = pos.pop("open_items")
	for r in bills:
		f = frappe.db.get_value("Folio", r["folio"],
		                        ["guest_name", "reservation", "folio_type"],
		                        as_dict=True) or {}
		r.update({"guest_name": f.get("guest_name"),
		          "reservation": f.get("reservation"),
		          "folio_type": f.get("folio_type")})
	payments = frappe.get_all(
		"City Ledger Entry",
		filters={"account": account, "kind": "Payment"},
		fields=["name", "posting_date", "received_on", "credit", "debit",
		        "reference", "notes", "reverses"],
		order_by="posting_date desc, creation desc",
		limit_page_length=10,
	)
	paid_bills = payment_bills(account, [p.name for p in payments])
	reversed_ = set(frappe.get_all(
		"City Ledger Entry", pluck="reverses",
		filters={"account": account, "reverses": ("is", "set")}))
	places = _currency_places(acc.property)
	eps = 0.5 * (10 ** -places)
	for p in payments:
		p["applied"] = paid_bills.get(p.name, [])
		p["unapplied"] = _round_currency(
			_money(p.credit) - sum((_money(a["amount"]) for a in p["applied"]), Decimal(0)),
			places,
		)
		p["reversed"] = p.name in reversed_
	pending = frappe.get_all(
		"Company Payment Request",
		filters={"account": account, "status": "Pending"},
		fields=["name", "amount", "mode", "reference", "received_on",
		        "allocations", "requested_by", "requested_on", "channel"],
		order_by="requested_on asc")
	today = aging_date(acc.property)
	for r in bills:
		r["days_overdue"] = max(days_overdue(r, today), 0) if r["outstanding"] > eps else 0
	open_items = [r for r in bills if r["outstanding"] > eps]
	# rolling credit: what is owed and what in-house stays will owe use the
	# limit up, payments free it again (kamra.credit counts the same way)
	from kamra.credit import in_house_exposure
	in_house = in_house_exposure(acc.company, acc.property)
	limit = float(acc.credit_limit or 0)
	return {
		"in_house": in_house,
		"available_credit": _round_currency(_money(limit) - _money(acc.balance) - _money(in_house), places)
		                    if limit > 0 else None,
		"account": acc.name,
		"company": acc.company,
		"account_number": acc.account_number,
		"credit_limit": acc.credit_limit,
		"account_credit_days": int(acc.get("credit_days") or 0),
		"use_default_credit_days": bool(acc.get("use_default_credit_days")),
		"billing_address": acc.get("billing_address"),
		"restricted": bool(acc.get("restricted")),
		"restricted_reason": acc.get("restricted_reason"),
		"balance": float(acc.balance or 0),
		**pos,
		"open_items": open_items,
		"bills": bills,
		"payments": payments,
		"pending_payments": pending,
		"payment_pin_required": bool(int(get_setting(acc.property, "city_ledger_payment_pin") or 0)),
		"cashier_pin_required": bool(frappe.db.get_value(
			"Property", acc.property, "require_cashier_pin")),
	}


# ── Advance / Force bill ─────────────────────────────────────────────────────

_ADVANCE_BILL_ACTIVE_STATUSES = frozenset(("Confirmed", "Checked In", "Held", "Pending Payment"))
_RECOVERY_ELIGIBLE_STATUSES = frozenset(("Confirmed", "Checked In", "Held", "Pending Payment", "Checked Out"))


def _advance_bill_scope(res, nights: str = "entire", *, lock: bool = False) -> dict:
	"""Shared night selection for both advance_bill_preview and force_advance_bill (§14.4).

	Reads only; never opens a folio, posts charges, or emits webhooks.
	"""
	from frappe.utils import add_days, date_diff, getdate

	from kamra.folio import _posted_charge_folio

	if res.status not in _ADVANCE_BILL_ACTIVE_STATUSES:
		frappe.throw(frappe._("Advance bill only for active reservations."))

	ci = getdate(res.check_in_date)
	co = getdate(res.check_out_date)
	stay = max(date_diff(co, ci), 1)
	raw = "" if nights is None else str(nights).strip().lower()
	if raw in ("tonight", "1"):
		n = 1
		scope_label = "tonight" if raw == "tonight" else "1"
	elif raw in ("entire", "all", ""):
		n = stay
		scope_label = "entire"
	else:
		try:
			parsed = int(raw)
		except ValueError:
			frappe.throw(frappe._("Nights must be 'tonight', 'entire', or a positive number."))
		n = max(1, min(parsed, stay))
		scope_label = str(n)

	bd = getdate(get_business_date(res.property))
	start = ci if res.status != "Checked In" else max(ci, bd)
	shared = bool(res.get("share_group_id"))
	share_ineligible = shared and (not res.get("room") or res.status not in ("Checked In", "Checked Out", "Confirmed"))

	to_post: list[str] = []
	already_posted: list[str] = []
	previous_target: str | None = None

	for i in range(n):
		day = add_days(start, i)
		if getdate(day) >= co:
			break
		day_str = str(getdate(day))
		existing = _posted_charge_folio(res.name, "Room", day_str, lock=lock)
		if existing:
			previous_target = previous_target or existing
			already_posted.append(day_str)
			continue
		if share_ineligible:
			continue
		to_post.append(day_str)

	return {
		"to_post": to_post,
		"already_posted": already_posted,
		"previous_target": previous_target,
		"scope": scope_label,
		"requested_nights": n,
		"stay_nights": stay,
		"business_date": str(bd),
		"start": str(start),
		"check_in_date": str(ci),
		"check_out_date": str(co),
	}


def _advance_bill_nights(res, nights: str = "entire", *, lock: bool = False) -> list[str]:
	"""Return the exact chronological list of unposted stay dates for an advance bill."""
	return _advance_bill_scope(res, nights, lock=lock)["to_post"]


def _preview_resolve_target_folios(res, charge_type: str, amount: Decimal, day: str, *,
                                   gst_rate: float = 0.0, tax: Decimal | None = None,
                                   pending: list[tuple] | None = None) -> list[dict]:
	"""Pure read-only target folio resolution (never creates a folio or locks rows)."""
	from kamra import folio as folio_mod
	from kamra import routing as routing_mod

	def _ro_window(reservation=None, group_booking=None, window_no=1, for_update=False):
		fname = folio_mod.window_folio(
			reservation=reservation,
			group_booking=group_booking,
			window_no=window_no,
			for_update=False,
			existing_only=True,
		)
		if fname:
			return fname
		if group_booking:
			return f"__pending__:Group:{int(window_no or 1)}"
		return f"__pending__:Guest:{int(window_no or 1)}"

	parts = routing_mod.route(
		res,
		charge_type,
		float(amount),
		day,
		gst_rate=gst_rate,
		tax=float(tax) if tax is not None else None,
		pending=tuple(pending or ()),
		resolve_window=_ro_window,
		for_update=False,
	)
	if parts:
		return parts

	kind = folio_mod.legacy_billing_type(res, charge_type, for_update=False)
	fname = None
	if kind == "Group" and res.get("group_booking"):
		fname = folio_mod.window_folio(group_booking=res.group_booking, window_no=1, for_update=False, existing_only=True)
	elif kind == "Company":
		existing_co = folio_mod.existing_company_folio(res, for_update=False)
		if existing_co and not folio_mod._is_closed_or_invoiced(existing_co):
			fname = existing_co.name
	else:
		existing_g = folio_mod.existing_guest_window(res.name, for_update=False)
		if existing_g and not folio_mod._is_closed_or_invoiced(existing_g):
			fname = existing_g.name
	target_key = fname or f"__pending__:{kind}:{2 if kind == 'Company' else 1}"
	return [{"folio": target_key, "amount": float(amount), "routing_instruction": None}]


def _preview_folio_meta(target_key: str, res) -> dict:
	"""Read-only display metadata for an existing or not-yet-opened target folio."""
	if target_key.startswith("__pending__:"):
		_, kind, win_s = target_key.split(":", 2)
		payee = res.get("company") if kind == "Company" and res.get("company") else kind
		return {
			"folio": None,
			"folio_type": kind,
			"window_no": int(win_s),
			"payee": payee,
			"readable": True,
		}
	from kamra.stay_window import _can_read_folio, _payee_label

	if not _can_read_folio(target_key):
		return {
			"folio": None,
			"folio_type": None,
			"window_no": None,
			"payee": None,
			"readable": False,
		}
	row = frappe.db.get_value(
		"Folio",
		target_key,
		["name", "folio_type", "window_no", "payee_type", "payee_company", "payee_agent"],
		as_dict=True,
	) or frappe._dict(name=target_key, folio_type="Guest", window_no=1)
	return {
		"folio": target_key,
		"folio_type": row.get("folio_type") or "Guest",
		"window_no": cint(row.get("window_no") or 1),
		"payee": _payee_label(row),
		"readable": True,
	}


def _estimate_advance_bill_night(res, day: str, *, rounding_cache: dict, prop_doc, unit: Decimal,
                                 pending_routed: list[tuple]) -> list[dict]:
	"""Pure read-only estimate of all charge lines post_room_night will post for ``day``."""
	from kamra import folio as folio_mod
	from kamra.packages import active_package_for_reservation

	shared = bool(res.get("share_group_id"))
	pkg_doc = None if shared else active_package_for_reservation(res, day)
	lines: list[dict] = []
	room_gst = None

	share = None
	if shared:
		from kamra.shares import nightly_share

		share = nightly_share(
			res, day, lock=False, advance_bill=True, log_missing_fx=False, rounding_cache=rounding_cache,
		)
		if share is None:
			return []

	day_use = None if share else folio_mod._day_use_room_charge(res, day)
	current = None
	if share:
		night_rate, gst_rate = float(share["rate"]), float(share["gst"] or 0)
	elif day_use:
		night_rate, gst_rate = float(day_use[0]), float(day_use[1] or 0)
	else:
		current = (
			folio_mod.current_date_contract_night(res, day, log_missing=False)
			if hasattr(folio_mod, "current_date_contract_night")
			else None
		)
		if current:
			night_rate, gst_rate = float(current["rate"]), float(current["gst_rate"] or 0)
		else:
			night_rate = float(folio_mod._nightly_room_rate(res, day))
			gst_rate = float(folio_mod._nightly_gst(res, day) or 0)

	night_rate = float(folio_mod._posting_rate(night_rate, gst_rate, res.property))
	night_quote = {} if share else folio_mod._quoted_room_night(res, day)
	if share:
		sold_gross, components = None, {}
	else:
		night_rate, sold_gross, components = folio_mod._room_posting_budget(
			res, night_rate, gst_rate, night_quote, use_quote=not current and not day_use, package=pkg_doc,
		)

	def _emit(ct: str, net_val, tax_rate: float, explicit_tax: Decimal | None = None):
		net_dec = _money(net_val)
		if explicit_tax is not None:
			tax_dec = _money(explicit_tax)
		else:
			tax_dec = net_dec * _money(tax_rate) / Decimal(100)
		parts = _preview_resolve_target_folios(
			res, ct, net_dec, day, gst_rate=tax_rate, tax=explicit_tax, pending=pending_routed,
		)
		for part in parts:
			p_net = _money(part["amount"])
			if len(parts) > 1 and "gst_amount" in part:
				p_tax = _money(part["gst_amount"])
			elif len(parts) == 1:
				p_tax = tax_dec
			else:
				p_tax = p_net * _money(tax_rate) / Decimal(100)
			if part.get("routing_instruction") and hasattr(folio_mod, "routed_figure"):
				pending_routed.append((
					part["routing_instruction"],
					day,
					folio_mod.routed_figure(res.property, ct, float(p_net), float(p_tax)),
				))
			lines.append({
				"charge_type": ct,
				"target_key": part["folio"],
				"amount": p_net,
				"tax": p_tax,
				"total": p_net + p_tax,
			})

	if pkg_doc is not None:
		from kamra.packages import redeemed_by_element, split_package_night

		pkg_room_gst = float(night_quote.get("room_gst_rate", gst_rate) or 0)
		split = split_package_night(
			res,
			pkg_doc,
			night_rate,
			day,
			gst_rate=pkg_room_gst,
			redeemed=redeemed_by_element(res.name, day),
			sold_gross=sold_gross,
		)
		room_net = _money(split.get("room_net", night_rate))
		room_tax = _money(split["room_tax"]) if split.get("room_tax") is not None else None
		_emit("Room", room_net, pkg_room_gst, explicit_tax=room_tax)
		for el in split.get("elements") or ():
			el_amt = _money(el.get("amount"))
			if el_amt <= 0:
				continue
			el_gst = float(el.get("gst_rate") or 0)
			el_tax = _money(el["tax"]) if el.get("tax") is not None else None
			_emit(el.get("charge_type") or "Allowance", el_amt, el_gst, explicit_tax=el_tax)
		room_gst = gst_rate
		levy_gst_input = pkg_room_gst if components else gst_rate
	else:
		explicit_room_tax = None
		if share and share.get("tax") is not None:
			explicit_room_tax = _money(share["tax"])
		elif sold_gross is not None:
			explicit_room_tax = _money(sold_gross) - _money(night_rate)
		_emit("Room", night_rate, gst_rate, explicit_tax=explicit_room_tax)
		room_gst = gst_rate
		levy_gst_input = gst_rate

	# Room Levy (mirrors folio._post_room_levy read-only)
	frozen_levy = share.get("levy") if share else None
	included_levy = components.get("included") if components else None
	levy_explicit_tax = None
	if frozen_levy is not None:
		levy_amt = _money(frozen_levy.get("amounts", {}).get(res.name, 0))
		levy_gst = float(frozen_levy.get("gst") or 0)
		levy_explicit_tax = _money(frozen_levy.get("taxes", {}).get(res.name, 0))
	elif included_levy is not None:
		levy_amt = _money(included_levy[0])
		levy_explicit_tax = _money(included_levy[1])
		levy_gst = float(included_levy[2] if included_levy[2] is not None else levy_gst_input)
	else:
		pct = float(prop_doc.get("room_levy_percent") or 0)
		fixed = float(prop_doc.get("room_levy_per_night") or 0) if not share or share["lead"] == res.name else 0.0
		taxable = int(prop_doc.get("room_levy_taxable") if prop_doc.get("room_levy_taxable") is not None else 1)
		levy_gst = levy_gst_input if taxable else 0.0
		levy_amt = sum(folio_mod.room_levy_components(night_rate, pct, fixed, unit), Decimal(0))
		if not levy_gst:
			levy_amt = levy_amt.quantize(unit, rounding=ROUND_HALF_UP)
	if levy_amt > 0 and not folio_mod._charge_posted(res.name, "Room Levy", day):
		_emit("Room Levy", levy_amt, levy_gst, explicit_tax=levy_explicit_tax)

	# Extra Guests
	over_cap = float(res.get("over_capacity_charge") or 0)
	if over_cap > 0 and not folio_mod._charge_posted(res.name, "Extra Guests", day):
		_emit("Extra Guests", over_cap, float(room_gst or 0))

	# Meal Plan (non-package)
	if res.get("meal_plan") and not folio_mod._charge_posted(res.name, "Meal Plan", day):
		mp = frappe.get_doc("Meal Plan", res.meal_plan)
		locked = folio_mod.locked_night(res, day)
		if locked is not None:
			meal_amount = float(locked.meal_amount or 0)
		elif mp.get("package_elements"):
			meal_amount = 0.0
		else:
			meal_amount = (
				(res.adults or 1) * float(mp.price_per_adult or 0)
				+ (res.children or 0) * float(mp.price_per_child or 0)
			)
		meal_gst = float(folio_mod._fnb_gst(res.property) or 0)
		if meal_amount and not meal_gst:
			from kamra.pricing import property_currency, round_rate_amount

			meal_amount = float(round_rate_amount(meal_amount, 0, "Nearest", property_currency(res.property)))
		if meal_amount and not folio_mod._meal_plan_allowance_posted(res.name, day):
			_emit("Meal Plan", meal_amount, meal_gst)

	return lines


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent")
def advance_bill_preview(reservation: str, nights: str = "tonight"):
	"""Pure read-only preview of an advance bill: exact nights, estimated amount, and target folios.

	Uses the exact same night selector (_advance_bill_nights) as force_advance_bill.
	Never opens a folio, posts charges, takes write locks, rolls back a savepoint, or emits webhooks.
	"""
	from kamra.crs import assert_property_access

	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	scope = _advance_bill_scope(res, nights, lock=False)
	places = max(_currency_places(res.property), 2)
	unit = Decimal(10) ** -_currency_places(res.property)
	prop_doc = frappe.get_cached_doc("Property", res.property)

	rounding_cache: dict = {}
	pending_routed: list[tuple] = []
	folio_meta_cache: dict[str, dict] = {}
	by_target: dict[str, dict] = {}
	night_details: list[dict] = []
	total_est = Decimal(0)
	any_redacted = False

	def _meta(tkey: str) -> dict:
		if tkey not in folio_meta_cache:
			folio_meta_cache[tkey] = _preview_folio_meta(tkey, res)
		return folio_meta_cache[tkey]

	for day in scope["to_post"]:
		day_lines = _estimate_advance_bill_night(
			res, day, rounding_cache=rounding_cache, prop_doc=prop_doc, unit=unit, pending_routed=pending_routed,
		)
		if not day_lines:
			continue
		day_total = Decimal(0)
		day_redacted = False
		lines_out = []
		for ln in day_lines:
			meta = _meta(ln["target_key"])
			day_total += ln["total"]
			total_est += ln["total"]
			bucket = by_target.setdefault(
				ln["target_key"],
				{
					"folio": meta["folio"],
					"folio_type": meta["folio_type"],
					"window_no": meta["window_no"],
					"payee": meta["payee"],
					"readable": meta["readable"],
					"nights": [],
					"amount": Decimal(0),
				},
			)
			if day not in bucket["nights"]:
				bucket["nights"].append(day)
			bucket["amount"] += ln["total"]
			if not meta["readable"]:
				day_redacted = True
				any_redacted = True
				lines_out.append({"charge_type": ln["charge_type"], "redacted": True})
			else:
				lines_out.append({
					"charge_type": ln["charge_type"],
					"folio": meta["folio"],
					"folio_type": meta["folio_type"],
					"window_no": meta["window_no"],
					"payee": meta["payee"],
					"amount": _round_currency(ln["amount"], places),
					"tax": _round_currency(ln["tax"], places),
					"total": _round_currency(ln["total"], places),
				})
		primary_meta = _meta(day_lines[0]["target_key"])
		night_details.append({
			"date": day,
			"folio": primary_meta["folio"] if primary_meta["readable"] else None,
			"payee": primary_meta["payee"] if primary_meta["readable"] else None,
			"total": None if day_redacted else _round_currency(day_total, places),
			"lines": lines_out,
			**({"redacted": True} if day_redacted else {}),
		})

	target_folios_out = []
	for bucket in by_target.values():
		if not bucket["readable"]:
			target_folios_out.append({"nights": bucket["nights"], "redacted": True})
		else:
			target_folios_out.append({
				"folio": bucket["folio"],
				"folio_type": bucket["folio_type"],
				"window_no": bucket["window_no"],
				"payee": bucket["payee"],
				"nights": bucket["nights"],
				"amount": _round_currency(bucket["amount"], places),
			})

	return {
		"reservation": res.name,
		"property": res.property,
		"status": res.status,
		"check_in_date": scope["check_in_date"],
		"check_out_date": scope["check_out_date"],
		"business_date": scope["business_date"],
		"requested_scope": scope["scope"],
		"stay_nights": scope["stay_nights"],
		"nights": [n["date"] for n in night_details],
		"already_posted": scope["already_posted"],
		"night_details": night_details,
		"estimated_amount": None if any_redacted else _round_currency(total_est, places),
		"target_folios": target_folios_out,
		"require_cashier_pin": bool(cint(frappe.db.get_value("Property", res.property, "require_cashier_pin"))),
		**({"redacted": True} if any_redacted else {}),
	}


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Front Desk", "Finance", "Kamra Agent")
def force_advance_bill(reservation: str, nights: str = "entire",
                       pin: str | None = None):
	"""Post future room (+ meal) charges ahead of night audit.

	nights: 'tonight' | 'entire' | integer string of nights.
	Writes one strict Agent Action Log row recording nights, folio, amount,
	requested scope, stay dates, and balance before/after; log failure rolls
	back the entire posting. Idempotent retries post nothing and log nothing.
	"""
	from kamra.folio import advance_share_targets
	from kamra.shares import current_inventory_reads

	with current_inventory_reads():
		token = advance_share_targets.set(set())
		try:
			return _advance_bill_locked(reservation, nights, pin)
		finally:
			advance_share_targets.reset(token)


def _advance_bill_locked(reservation, nights, pin):
	from kamra.authz import require_cashier_pin
	from kamra.folio import (
		lock_room_night_group,
		open_folio,
		payment_savepoint,
		post_room_night,
		sales_invoice_field,
		settlement_balance,
	)

	# Reservation.load_from_db takes the property inventory lock before the
	# locking read, including when another transaction just added the first peer.
	res = frappe.get_doc("Reservation", reservation, for_update=True)
	# Validate PIN and status BEFORE entering the savepoint so failed PIN attempts persist.
	require_cashier_pin(res.property, pin)
	if res.status not in _ADVANCE_BILL_ACTIVE_STATUSES:
		frappe.throw(frappe._("Advance bill only for active reservations."))

	with payment_savepoint():
		lock_room_night_group(res)
		folio_name = open_folio(res)
		shared = bool(res.get("share_group_id"))
		scope = _advance_bill_scope(res, nights, lock=shared)

		# Snapshot balances of existing stay / group folios before posting for the strict audit log.
		folio_fields = ["name", "property", "balance", "grand_total", *sales_invoice_field()]
		balances_before: dict[str, float] = {}
		existing_folio_rows = frappe.get_all(
			"Folio",
			filters={"reservation": res.name, "status": "Open"},
			fields=folio_fields,
		) or []
		if res.get("group_booking"):
			existing_folio_rows.extend(
				frappe.get_all(
					"Folio",
					filters={"group_booking": res.group_booking, "folio_type": "Group", "status": "Open"},
					fields=folio_fields,
				) or []
			)
		for frow in existing_folio_rows:
			if frow and frow.get("name"):
				balances_before[frow["name"]] = settlement_balance(frow, for_update=shared)
		if folio_name and folio_name not in balances_before:
			fdoc = frappe.db.get_value("Folio", folio_name, folio_fields, as_dict=True, for_update=shared)
			if fdoc:
				balances_before[folio_name] = settlement_balance(fdoc, for_update=shared)

		def stay_lines():
			return frappe.db.get_values("Folio Charge", filters={
				"parenttype": "Folio", "reservation": res.name},
				fieldname=["name", "total", "parent", "charge_type"], order_by="creation asc, name asc",
				as_dict=True, for_update=shared)

		posted = []
		before = {r.name for r in stay_lines()}
		for day in scope["to_post"]:
			ok = post_room_night(res, day, advance_bill=True)
			if ok:
				posted.append(day)

		# post_room_night saved every folio it posted to; the bill shown is the
		# one the nights went to (the guest's, unless they route elsewhere)
		new = [r for r in stay_lines() if r.name not in before]
		places = max(_currency_places(res.property), 2)
		amount = _round_currency(sum((_money(r.total) for r in new), Decimal(0)), places)
		target = next((r.parent for r in new if r.charge_type == "Room"),
		              new[0].parent if new else scope["previous_target"] or folio_name)
		target_folio = frappe.db.get_value(
			"Folio", target, folio_fields,
			as_dict=True, for_update=shared,
		)
		balance_after = settlement_balance(target_folio, for_update=shared)

		# K3-01 / K3-02 / K3-04 (§9.3): Write ONE strict audit log row when nights actually posted;
		# idempotent retries with 0 newly posted nights log nothing.
		if posted:
			from kamra.savings import log_action

			balance_before = balances_before.get(target, 0.0)
			touched_folios = sorted({r.parent for r in new if r.get("parent")}) or [target]
			stay_dates = [scope["check_in_date"], scope["check_out_date"]]
			try:
				log_action(
					"force_advance_bill",
					"Reservation",
					res.name,
					res.property,
					rationale=(
						f"Advance-billed {len(posted)} night(s) ({', '.join(posted)}) "
						f"[scope={scope['scope']}] on folio {target} for {amount} "
						f"(stay {stay_dates[0]}->{stay_dates[1]}; "
						f"balance {balance_before} -> {balance_after})"
					),
					channel="MCP" if frappe.flags.get("kamra_agent_call") else "Desk",
					before_snapshot={
						"folio": target,
						"balance": balance_before,
						"stay_dates": stay_dates,
						"requested_scope": scope["scope"],
					},
					after_snapshot={
						"folio": target,
						"folios": touched_folios,
						"nights": posted,
						"amount": amount,
						"requested_scope": scope["scope"],
						"stay_dates": stay_dates,
						"balance_before": balance_before,
						"balance_after": balance_after,
					},
					strict=True,
				)
			except Exception as exc:
				from kamra.stay_window import _is_db_conflict

				if isinstance(exc, (frappe.ValidationError, frappe.PermissionError)) or _is_db_conflict(exc):
					raise
				log_err = getattr(frappe, "log_error", None)
				if callable(log_err):
					try:
						log_err(
							title=f"Advance bill audit log failure: {type(exc).__name__}",
							message=(
								f"Strict Agent Action Log insert failed for Reservation {res.name}: "
								f"{type(exc).__name__}"
							),
							defer_insert=True,
						)
					except Exception:
						pass
				frappe.throw(
					frappe._(
						"Could not record the advance-bill audit log. The posting was rolled back. Try again."
					),
					frappe.ValidationError,
				)

		return {
			"folio": target,
			"nights_posted": posted,
			"amount": amount,
			"balance": balance_after,
		}


@frappe.whitelist(methods=["POST"])
@scrub_pin_arguments
@require_roles("Front Desk", "Finance", "Hotel Admin", "Kamra Agent")
def reverse_unused_nights(
	reservation: str,
	confirm_reversal: str | None = None,
	reason: str | None = None,
	pin: str | None = None,
	supervisor_user: str | None = None,
	supervisor_pin: str | None = None,
	dry_run: int = 1,
):
	"""Recover standing auto-posted night charges outside a reservation's current stay window (§13.1).

	Runs stay_window.plan() against the stay's current [check_in_date, check_out_date), then
	stay_window.apply() when dry_run=0. Dry run by default (dry_run=1 writes nothing).
	Safe to repeat: a second run finds nothing. Enforces the §6 matrix (Front Desk for
	unconsumed nights; Finance or Hotel Admin with sign-off for audited nights; KMR-STAY-003
	for closed/invoiced folios; works for Checked Out stays with an Open folio).
	"""
	from kamra import stay_window
	from kamra.api import _with_snapshot_retry
	from kamra.authz import require_cashier_pin
	from kamra.crs import assert_property_access
	from kamra.folio import payment_savepoint

	res = frappe.get_doc("Reservation", reservation)
	assert_property_access(res.property)
	if res.status not in _RECOVERY_ELIGIBLE_STATUSES:
		frappe.throw(frappe._("Unused-night recovery only applies to active or checked-out reservations."))

	if cint(dry_run):
		p = stay_window.plan(
			res,
			res.check_in_date,
			res.check_out_date,
			lock=False,
			old_check_in=res.check_in_date,
			old_check_out=res.check_out_date,
			allow_credit_note_settlement=False,
		)
		redacted = stay_window.redact_plan_for_caller(p)
		return {
			"dry_run": True,
			"reservation": res.name,
			"reversed": False,
			"billed_nights": redacted,
			"audited_supervisors": list((redacted or {}).get("audited_supervisors") or []),
			"nights": [n["date"] for n in p["nights"]] if p else [],
			"credit_total": (redacted or {}).get("credit_total") if p else 0,
			"token": p["token"] if p else None,
			"blocked": (redacted or {}).get("blocked", []) if p else [],
			"reversals": [],
		}

	# Quick non-locking pre-check: if nothing is outside the stay window, return cleanly.
	pre_plan = stay_window.plan(
		res,
		res.check_in_date,
		res.check_out_date,
		lock=False,
		old_check_in=res.check_in_date,
		old_check_out=res.check_out_date,
		allow_credit_note_settlement=False,
		include_approvers=False,
	)
	if not pre_plan:
		return {
			"dry_run": False,
			"reservation": res.name,
			"reversed": False,
			"billed_nights": None,
			"nights": [],
			"credit_total": 0,
			"by_folio": [],
			"co_sharers": [],
			"reversals": [],
			"withdrawn_allowances": [],
			"approver": None,
		}

	# Check cashier PIN BEFORE entering snapshot retry / savepoint so failed PIN attempts persist.
	has_open_lines = any(
		not line.get("settled_elsewhere")
		for night in (pre_plan.get("nights") or [])
		for line in (night.get("lines") or [])
	)
	if not pre_plan.get("blocked") and has_open_lines:
		require_cashier_pin(res.property, pin)

	req = {
		"token": confirm_reversal,
		"reason": reason,
		"supervisor_user": supervisor_user,
		"supervisor_pin": supervisor_pin,
	}

	def _run():
		folios = stay_window.lock_stay_folios(
			reservation, prop=res.property, share_group=res.get("share_group_id"),
		)
		locked_res = frappe.get_doc("Reservation", reservation, for_update=True)
		if locked_res.status not in _RECOVERY_ELIGIBLE_STATUSES:
			frappe.throw(frappe._("Unused-night recovery only applies to active or checked-out reservations."))
		p = stay_window.plan(
			locked_res,
			locked_res.check_in_date,
			locked_res.check_out_date,
			lock=True,
			folios=folios,
			old_check_in=locked_res.check_in_date,
			old_check_out=locked_res.check_out_date,
			allow_credit_note_settlement=False,
			include_approvers=False,
		)
		if not p:
			return {
				"dry_run": False,
				"reservation": locked_res.name,
				"reversed": False,
				"billed_nights": None,
				"nights": [],
				"credit_total": 0,
				"by_folio": [],
				"co_sharers": [],
				"reversals": [],
				"withdrawn_allowances": [],
				"approver": None,
			}
		win = stay_window.window(locked_res.check_in_date, locked_res.check_out_date)
		staged = stay_window.verify_plan(
			locked_res,
			p,
			req,
			old_window=win,
			new_window=win,
			default_reason=frappe._("Unused billed night outside stay window reversed"),
			preview_tool="reverse_unused_nights",
			preview_args={"reservation": locked_res.name, "dry_run": 1},
		)
		with payment_savepoint():
			locked_res.flags.kamra_stay_reversal_plan = staged
			result = stay_window.apply(locked_res)
		redacted = stay_window.redact_plan_for_caller(p)
		return {
			"dry_run": False,
			"reservation": locked_res.name,
			"reversed": True,
			"billed_nights": redacted,
			"nights": result["nights"],
			"credit_total": (redacted or {}).get("credit_total"),
			"by_folio": (redacted or {}).get("by_folio", []),
			"co_sharers": (redacted or {}).get("co_sharers", []),
			"reversals": result["reversals"],
			"withdrawn_allowances": result["withdrawn_allowances"],
			"approver": result["approver"],
		}

	return _with_snapshot_retry(_run)


# ── Proforma + Credit Note ───────────────────────────────────────────────────

def _proforma_payments(folio, payments):
	from kamra.folio import _security_deposit_row_ids

	if not payments:
		return []
	doc = frappe.get_doc("Folio", folio["name"])
	security = {doc.payments[i].name for i in _security_deposit_row_ids(doc)}
	visible = {p.name: p for p in folio["payments"]}
	# Older bridge rows may carry the voucher or retry key as free text,
	# even when there is no visible Payment Entry link on the row.
	references = {p.get("reference_no") or p.reference for p in visible.values()} - {None, ""}
	internal = set()
	if references and frappe.db.exists("DocType", "Payment Entry"):
		for field in ("name", "kamra_idempotency_key"):
			if field == "name" or frappe.get_meta("Payment Entry").has_field(field):
				internal.update(frappe.get_all("Payment Entry", filters={field: ("in", list(references))},
					pluck=field, limit=0))
	rows = []
	for payment in payments:
		if payment["row"] in security:
			continue
		p = visible[payment["row"]]
		reference = p.get("reference_no") or p.reference
		if reference and (reference.startswith(("deposit:", "folio:")) or reference in internal or
			reference in (p.get("internal_number"), p.get("payment_entry"),
				p.get("idempotency_key"), p.get("kamra_idempotency_key"))):
			reference = None
		rows.append({
			**payment, "mode_label": p.mode, "reference": reference,
			"receipt_no": p.get("receipt_no") or p.get("payment_entry") or f"{doc.name}/{p.idx}",
		})
	if security:
		# Withheld deposits applied to the stay and historical allocations count
		# toward Less received. Only the unapplied security liability is excluded.
		applied = _money(folio["payments_total"]) - sum((_money(row["amount"]) for row in rows), Decimal(0))
		if applied:
			rows.append({"row": "deposit-allocation", "mode_label": frappe._("Deposit allocation"), "amount": float(applied)})
	return rows


def _proforma_tax(amount, property):
	from kamra.tax_display import estimate

	# A bridge can clear its messages internally. Give the estimate its own
	# message log and restore the caller's warnings on every exit path.
	previous = getattr(frappe.local, "message_log", None)
	if isinstance(previous, list):
		frappe.local.message_log = []
	try:
		return estimate(amount, property)
	except (frappe.ValidationError, frappe.PermissionError):
		return None
	finally:
		if isinstance(previous, list) and isinstance(getattr(frappe.local, "message_log", None), list):
			frappe.local.message_log = previous


@frappe.whitelist(methods=["POST"])
@require_roles(*PROFORMA_GENERATION_ROLES)
def generate_proforma(folio: str, notes: str | None = None,
                      include_projected: int = 1):
	"""A pro forma bill: an estimate, never an invoice. For a stay still in
	progress (Checked In, or Confirmed with a deposit folio) it adds the
	nights check-out will post as `projected_lines` (each projected: True)
	and an `estimate` of posted + projected - worked out by the writer
	check-out uses, in a savepoint that is always rolled back, so nothing
	is posted. include_projected=0 prints the posted folio only."""
	from kamra.api import folio_invoice
	inv = folio_invoice(folio)
	f = inv["folio"]
	settlement = _money(inv.get("settlement_balance", f.get("balance")))
	ledger_balance = _money(f.get("balance"))
	adjustment = settlement - ledger_balance
	inv["projected_lines"] = _projected_lines(f) if cint(include_projected) else []
	places = max(_currency_places(f.get("property")), 2)
	posted_dec = _money(f.get("grand_total"))
	ahead_dec = sum((_money(l["total"]) for l in inv["projected_lines"]), Decimal(0))
	est_grand_dec = posted_dec + ahead_dec
	if inv["projected_lines"] and f.get("property") and (f.get("charges") or not posted_dec):
		# Document-level rounding across posted + projected lines so the proforma
		# estimate agrees with the quote and the final check-out folio.
		from kamra.pricing import property_currency, round_rate_amount
		all_lines = [*(f.get("charges") or []), *inv["projected_lines"]]
		raw_base = sum((_money(l.get("amount")) for l in all_lines), Decimal(0))
		raw_tax = sum((_money(l.get("gst_amount")) for l in all_lines), Decimal(0))
		currency = property_currency(f.get("property"))
		rounded_ledger_estimate = (
			round_rate_amount(raw_base + raw_tax, 0, "Nearest", currency)
			if raw_tax
			else raw_base
		)
		# The printed total may already be the replacement invoice. Only the
		# incremental, unposted charges belong on top of that invoice.
		posted_ledger = ledger_balance + _money(f["payments_total"]) if "payments_total" in f else posted_dec
		ahead_dec = rounded_ledger_estimate - posted_ledger
		est_grand_dec = posted_dec + ahead_dec
	est_balance_dec = settlement + ahead_dec
	tax = _proforma_tax(est_grand_dec, f.get("property"))
	inv["tax_display"] = tax
	if tax and not tax.get("inclusive"):
		extra = _money(tax.get("tax_amount", tax.get("amount")))
		est_grand_dec += extra
		est_balance_dec += extra
	inv["estimate"] = {
		"posted_total": _round_currency(posted_dec, places),
		"projected_total": _round_currency(ahead_dec, places),
		"grand_total": _round_currency(est_grand_dec, places),
		"balance": _round_currency(est_balance_dec, places),
	}
	stay = inv.get("stay") or {}
	if cint(include_projected) and stay.get("reservation") and stay.get("reference_currency"):
		# the estimate in the contract currency, the projected nights at the rate they would post at
		from kamra.folio import reference_currency
		stay["reference_currency"] = reference_currency(
			frappe.get_doc("Reservation", stay["reservation"]), grand_total=inv["estimate"]["grand_total"],
			balance=est_balance_dec - adjustment, adjustment=adjustment,
			charges=[*(f.get("charges") or []), *inv["projected_lines"]],
			payments=f.get("payments") or [])
	inv["payments"] = _proforma_payments(f, inv.get("payments", []))
	doc = frappe.get_doc({
		"doctype": "Proforma Folio",
		"property": f.get("property"),
		"folio": folio,
		"reservation": f.get("reservation"),
		"generated_on": now_datetime(),
		"generated_by": frappe.session.user,
		"grand_total": inv["estimate"]["grand_total"],
		"balance": inv["estimate"]["balance"],
		"payload": json.dumps(inv, default=str),
		"notes": notes,
	})
	doc.insert(ignore_permissions=True)
	return {"proforma": doc.name, "issued_on": str(doc.generated_on)[:10], "invoice": inv}


def _projected_lines(f) -> list[dict]:
	"""The room nights (and their levies, extra guests) check-out would
	still post to this folio, as estimate lines. Posted inside a savepoint
	that is rolled back, with whatever the writes queued forgotten."""
	if f.get("status") != "Open" or not f.get("reservation"):
		return []
	res = frappe.get_doc("Reservation", f.get("reservation"))
	if res.status not in ("Checked In", "Confirmed"):
		return []
	from kamra.checkout import _NoTrace
	from kamra.folio import post_remaining_nights
	before = set(frappe.get_all("Folio Charge", filters={"parent": f.get("name")},
	                            pluck="name"))
	lines = []
	with _NoTrace("kamra_proforma_projection"):
		post_remaining_nights(res)
		for c in frappe.get_doc("Folio", f.get("name")).charges:
			if c.name in before:
				continue
			# A projection is dated for the expected service, as it is on
			# the guest's estimate. The simulated postings are rolled back.
			service_day = str(c.get("stay_date") or c.posting_date)
			lines.append({
				"posting_date": service_day, "stay_date": service_day, "charge_type": c.charge_type,
				"description": c.description, "qty": c.qty, "rate": c.rate,
				"amount": c.amount, "gst_rate": c.gst_rate,
				"gst_amount": c.gst_amount, "total": c.total, "projected": True,
				# the rate a Current Date night would post at (ACTUAL reference currency reads it)
				"contract_currency": c.get("contract_currency"), "contract_fx_rate": c.get("contract_fx_rate"),
				"contract_fx_date": str(c.contract_fx_date) if c.get("contract_fx_date") else None,
			})
	return sorted(lines, key=lambda l: (l["posting_date"], l["charge_type"]))


@frappe.whitelist(methods=["POST"])
@require_roles(*INVOICE_CORRECTION_ROLES)
def issue_credit_note(folio: str, amount: float, reason: str,
                      pin: str | None = None):
	"""Credit an issued invoice. Credit notes never add up to more than the
	invoice (OPERA's Credit Bill credits at most the bill). The folio and
	its credit notes are read under lock, the notes with a locking read, so
	a credit another desk committed meanwhile is counted (or, on MariaDB
	11.8 with innodb_snapshot_isolation, the request is refused with 1020
	and tried again) - never credited twice over."""
	from kamra.authz import require_cashier_pin
	doc = frappe.get_doc("Folio", folio)
	require_cashier_pin(doc.property, pin)
	from kamra.folio import bridge_invoice, invoiced, route_to_credit_and_rebill
	if not invoiced(doc):
		frappe.throw("Credit notes need a closed invoice as the original.")
	if float(amount) <= 0:
		frappe.throw("Amount must be positive.")
	if not (reason or "").strip():
		frappe.throw("A reason is required.")
	frappe.db.get_value("Folio", folio, "name", for_update=True)
	gross = Decimal(str(doc.grand_total or 0))
	left = gross - credited_total(folio, for_update=True)
	if Decimal(str(amount)) > left:
		from kamra.localization import money_text
		frappe.throw(frappe._("At most {0} can still be credited on invoice {1}.").format(
			money_text(doc.property, max(left, Decimal(0))),
			doc.invoice_number or bridge_invoice(doc)))
	if bridge_invoice(doc):
		# issued by the ERPNext bridge: its credit and re-bill corrects it
		return route_to_credit_and_rebill(doc, reason.strip(), float(amount))
	bd = get_business_date(doc.property)
	# the tax inside what is credited, in the invoice's own proportion, to
	# the currency's minor unit
	tax = (Decimal(str(amount)) * Decimal(str(doc.tax_total or 0)) / gross).quantize(
		minor_unit(doc.property), rounding=ROUND_HALF_UP) if gross else Decimal(0)
	# Sequential CN number
	count = frappe.db.count("Credit Note", {"property": doc.property}) + 1
	cn_number = f"CN-{doc.property[:6]}-{bd.replace('-', '')}-{count:04d}"
	cn = frappe.get_doc({
		"doctype": "Credit Note",
		"property": doc.property,
		"folio": folio,
		"original_invoice": doc.invoice_number,
		"credit_note_number": cn_number,
		"issue_date": bd,
		"amount": float(amount),
		"tax_amount": float(tax),
		"reason": reason.strip()[:500],
		"status": "Issued",
		"issued_by": frappe.session.user,
	})
	cn.insert(ignore_permissions=True)
	# Allowance on folio if still open; else AR credit
	if doc.status == "Open":
		doc.append("charges", {
			"posting_date": bd,
			"charge_type": "Allowance",
			"description": f"Credit note {cn_number}: {reason.strip()[:80]}",
			"qty": 1,
			"rate": -float(amount),
			"amount": -float(amount),
			"gst_rate": 0,
		})
		from kamra.folio import _recalculate
		_recalculate(doc)
		# the allowance line carries the Guest-ledger credit itself
		save_folio(doc)
	else:
		# AR credit on the account the bill was last invoiced to (an Account
		# folio has no stay; a transferred bill lives on the new account),
		# else the stay's company
		account = frappe.db.get_value(
			"City Ledger Entry", {"folio": folio, "kind": "Invoice"}, "account",
			order_by="creation desc")
		if not account and doc.get("reservation"):
			company = frappe.db.get_value(
				"Reservation", doc.reservation, "company")
			account = _ar_account(doc.property, company) if company else None
		if account:
			frappe.get_doc({
				"doctype": "City Ledger Entry",
				"account": account,
				"property": doc.property,
				"posting_date": bd,
				"kind": "Credit Note",
				"folio": folio,
				"invoice_number": cn_number,
				"debit": 0,
				"credit": float(amount),
				"reference": doc.invoice_number,
				"notes": reason.strip()[:200],
			}).insert(ignore_permissions=True)
			acc = frappe.get_doc("City Ledger Account", account)
			acc.balance = float(acc.balance or 0) - float(amount)
			acc.save(ignore_permissions=True)
		write_ledger_entry(
			property=doc.property,
			folio=folio,
			ledger="AR",
			credit=float(amount),
			description=f"Credit note {cn_number}",
			source_doctype="Credit Note",
			source_name=cn.name,
		)
	return {"credit_note": cn.name, "number": cn_number}


def credited_total(folio: str, for_update: bool = False) -> Decimal:
	"""What the issued credit notes on this folio's invoice add up to."""
	return Decimal(str(frappe.db.sql(
		"""SELECT COALESCE(SUM(amount), 0) FROM `tabCredit Note`
		   WHERE folio = %s AND status = 'Issued'""" + (" FOR UPDATE" if for_update else ""),
		folio)[0][0] or 0))


# ── Folio history / reprints / batch ─────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def record_folio_reprint(folio: str, document: str = "Guest Folio",
                         reason: str | None = None, internal_number: str | None = None):
	fdoc = frappe.get_doc("Folio", folio)
	fdoc.check_permission("read")
	invoice = None
	if fdoc.status == "Closed" and document not in ("Proforma", "Interim Folio"):
		from kamra.api import _resolve_billing_invoice
		from kamra.fiscal import assert_reprintable, fiscal_status
		from kamra.pricing import property_currency

		fiscal = fiscal_status(fdoc)
		assert_reprintable(fiscal)
		if fiscal and fiscal.get("sales_invoice"):
			prop = frappe.get_cached_doc("Property", fdoc.property)
			si = _resolve_billing_invoice(fdoc, prop, property_currency(fdoc.property), fiscal["sales_invoice"])[0]
			if si and si.name == fiscal["sales_invoice"]:
				invoice = si.name
	number = fdoc.invoice_number
	if internal_number and document in ("Proforma", "Credit Note"):
		doctype, field = ("Proforma Folio", "name") if document == "Proforma" else ("Credit Note", "credit_note_number")
		number = frappe.db.get_value(
			doctype, {"folio": fdoc.name, "property": fdoc.property, field: internal_number}, field
		)
		if not number:
			frappe.throw(frappe._("Unknown document."))
	return _insert_folio_reprint(fdoc.name, fdoc.property, number, invoice, document, reason)


def copy_legend(revision: int) -> str:
	return "ORIGINAL" if revision <= 1 else f"COPY {revision - 1}"


def _lock_print_history(folio):
	"""Ensure the transaction sees the latest prints without locking gaps in the audit table."""
	parent = frappe.db.sql("SELECT name FROM `tabFolio` WHERE name = %s FOR UPDATE", (folio,))
	if not parent:
		frappe.throw(frappe._("Folio not found."))
	key = "folio-print-" + hashlib.sha256(parent[0][0].encode()).hexdigest()
	# The version and the count use the same snapshot. A concurrent commit
	# either fails this compare-and-swap or raises a MariaDB snapshot conflict.
	seen = frappe.db.sql("SELECT current FROM `tabSeries` WHERE name = %s", (key,))
	if not seen:
		frappe.db.sql(
			"""INSERT INTO `tabSeries` (name, current) VALUES (%s, 0)
			   ON DUPLICATE KEY UPDATE name = VALUES(name)""", (key,),
		)
	frappe.db.sql(
		"UPDATE `tabSeries` SET current = current + 1 WHERE name = %s AND current = %s",
		(key, seen[0][0] if seen else 0),
	)
	if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
		raise frappe.TimestampMismatchError


def _insert_folio_reprint(folio, property, internal_number, verified_invoice, document, reason):
	internal_number = internal_number or folio
	try:
		_lock_print_history(folio)
		revision = 1 + frappe.db.sql(
			"""SELECT COUNT(*) FROM `tabFolio Reprint`
			   WHERE folio = %s AND reprint_of = %s
			     AND COALESCE(NULLIF(internal_number, ''), folio) = %s""",
			(folio, document, internal_number),
		)[0][0]
		doc = frappe.get_doc({
			"doctype": "Folio Reprint",
			"property": property,
			"folio": folio,
			"internal_number": internal_number,
			"invoice_number": verified_invoice or internal_number,
			"reprint_of": document,
			"printed_on": now_datetime(),
			"printed_by": frappe.session.user,
			"reason": reason,
			"revision": revision,
		}).insert(ignore_permissions=True)
	except Exception as exc:
		from kamra.api import _is_snapshot_conflict

		if not _is_snapshot_conflict(exc):
			raise
		frappe.throw(frappe._("The print station could not print.") + " " + frappe._("Try again"))
	return {"reprint": doc.name, "revision": revision, "legend": copy_legend(revision)}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent", scope={"reprint": "Folio Reprint"})
def folio_reprint_details(reprint: str) -> dict:
	"""Read a saved revision with the accounting reference visible to the current reader."""
	from kamra.api import _resolve_accounting_invoice
	from kamra.pricing import property_currency

	record = frappe.get_doc("Folio Reprint", reprint)
	record.check_permission("read")
	snapshot = record.invoice_number
	record.apply_fieldlevel_read_permissions()
	result = record.as_dict()
	result["sales_invoice"] = None
	if not snapshot:
		result["invoice_number"] = record.internal_number
	elif snapshot != record.internal_number:
		folio = frappe.get_doc("Folio", record.folio)
		if folio.property == record.property and folio.has_permission("read") and record.reprint_of != "Payment Receipt":
			prop = frappe.get_cached_doc("Property", folio.property)
			invoice, _root, _state = _resolve_accounting_invoice(
				folio, prop, property_currency(folio.property), candidate=snapshot, saved_revision=True,
			)
			result["sales_invoice"] = invoice.name if invoice else None
		if not result["sales_invoice"]:
			result["invoice_number"] = record.internal_number
	return result


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Hotel Admin", "Night Auditor", "Kamra Agent")
def folio_history(property: str, query: str | None = None,
                  status: str | None = None, from_date: str | None = None,
                  to_date: str | None = None):
	# Direct Receivables AR invoices (Account folios without a Venue Booking) live on Receivables;
	# stay folios and standalone event folios (Account folios with venue_booking) appear in Folio History.
	filters: list = [["property", "=", property]]
	or_filters: list = [["folio_type", "!=", "Account"], ["venue_booking", "is", "set"]]
	if status:
		filters.append(["status", "=", status])
	if from_date:  # by the day the bill was closed
		from kamra.business_date import report_range_end

		to = report_range_end(from_date, to_date)
		filters.append(["closed_on", "between", [from_date, f"{to} 23:59:59"]])
	hist_fields = [
		"name", "guest_name", "reservation", "venue_booking", "status", "folio_type",
		"window_no", "payee_type", "payee_company", "payee_agent",
		"bill_to_name", "invoice_number", "grand_total", "payments_total",
		"balance", "closed_on", "modified",
	]
	if frappe.db.has_column("Folio", "sales_invoice"):
		hist_fields.append("sales_invoice")
	rows = frappe.get_all(
		"Folio",
		filters=filters,
		or_filters=or_filters,
		fields=hist_fields,
		order_by="modified desc",
		limit_page_length=200,
	)
	# Apply the same projection before matching search terms and returning history.
	from kamra.api import _filter_folio_invoice_refs
	_filter_folio_invoice_refs([row for row in rows if row.get("sales_invoice")], property)
	if query:
		q = query.lower()
		rows = [r for r in rows if q in (r.guest_name or "").lower()
		        or q in (r.invoice_number or "").lower()
		        or q in (r.get("sales_invoice") or "").lower()
		        or q in (r.name or "").lower()
		        or q in (r.reservation or "").lower()
		        or q in (r.venue_booking or "").lower()]
	by_folio = {}
	if rows:
		for pay in frappe.get_all("Folio Payment", filters={"parenttype": "Folio", "parent": ["in", [r.name for r in rows]],
			"fx_amount": ["!=", 0]}, fields=["parent", "currency", "fx_amount", "exchange_rate", "exchange_rate_date"], order_by="idx"):
			by_folio.setdefault(pay.parent, []).append(pay)
	if rows:
		from kamra.localization import pack_for

		prop = frappe.get_cached_doc("Property", property)
		loc = pack_for(property).locale(prop)
		money = {
			"currency": loc.get("currency") or home_currency(property),
			"currency_symbol": loc.get("currency_symbol"),
			"locale": loc.get("locale"),
			"decimals": _currency_places(property),
		}
	# Older rows used one revision sequence across every document on a folio.
	# Each distinct guest invoice has one original, regardless of its stored revision.
	reprints = dict(frappe.db.sql(
		"""SELECT folio, COUNT(*) - COUNT(DISTINCT COALESCE(NULLIF(internal_number, ''), folio))
		   FROM `tabFolio Reprint`
		   WHERE folio IN %s AND reprint_of = 'Guest Folio'
		   GROUP BY folio""",
		([row.name for row in rows],),
	)) if rows else {}
	for r in rows:
		r["money"] = money
		r["fx_payments"] = by_folio.get(r.name, [])
		r["reprints"] = reprints.get(r.name, 0)
	return {"folios": rows}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def batch_post_charge(folios: str | list, charge_type: str, amount: float,
                      description: str | None = None, pin: str | None = None):
	"""Post the same charge to many folios (group / event)."""
	import json as _json
	if isinstance(folios, str):
		folios = _json.loads(folios)
	if not folios:
		frappe.throw("Pick at least one folio.")
	from kamra.api import _refuse_opening_balance
	_refuse_opening_balance(charge_type)
	from kamra.authz import require_cashier_pin
	prop = frappe.db.get_value("Folio", folios[0], "property")
	require_cashier_pin(prop, pin)
	bd = get_business_date(prop)
	code = code_for_charge_type(charge_type)
	posted = []
	for fn in folios:
		doc = frappe.get_doc("Folio", fn)
		if doc.status != "Open":
			continue
		row = {
			"posting_date": bd,
			"charge_type": charge_type,
			"transaction_code": code,
			"description": description or charge_type,
			"qty": 1,
			"rate": float(amount),
			"amount": float(amount),
			"gst_rate": 0,
		}
		doc.append("charges", row)
		from kamra.folio import _recalculate
		_recalculate(doc)
		doc.save(ignore_permissions=True)
		# last charge row
		charge = doc.charges[-1]
		try:
			from kamra.cashier import require_open_session
			sess = require_open_session(prop)
		except Exception:
			sess = None
		record_charge_ledger(doc, charge.as_dict(), session=sess)
		sync_folio_rounding_ledger(doc, session=sess)
		posted.append(fn)
	return {"posted": posted, "count": len(posted)}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def batch_print_folios(folios: str | list):
	import json as _json
	if isinstance(folios, str):
		folios = _json.loads(folios)
	from kamra.fiscal import assert_reprintable, fiscal_status
	for fn in folios:
		fdoc = frappe.get_doc("Folio", fn)
		fdoc.check_permission("read")
		if fdoc.status == "Closed":
			assert_reprintable(fiscal_status(fdoc))
	out = []
	for fn in folios:
		out.append(record_folio_reprint(fn, "Guest Folio", "batch print"))
	return {"reprints": out}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Night Auditor", "Kamra Agent")
def quick_checkout(reservation: str, pin: str | None = None):
	"""Check out and close the guest folio in one step. check_out settles the
	stay the one way: the stay's Company folio moves to the city ledger when
	the company has credit (a group's master bill is settled with the
	group), and the guest's
	own folio must already be paid - liquor and extras are never billed to
	the company."""
	from kamra.api import check_out, close_folio
	folio_name = frappe.db.get_value(
		"Folio", {"reservation": reservation, "folio_type": "Guest",
		          "status": "Open"}, "name")
	if not folio_name:
		frappe.throw("No open guest folio.")
	out = check_out(reservation)
	if folio_name in out.get("deferred_refund_folios", ()):
		# check_out admitted this credit under the locked pending-refund policy.
		return {**out, "deferred_folio": folio_name}
	close_folio(folio_name, pin=pin)
	return out


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Kamra Agent")
def group_checkout(group: str, pin: str | None = None, reservations=None):
	"""Quick-checkout every Checked In reservation on a group, or only the
	`reservations` picked on the rooming list."""
	if isinstance(reservations, str):
		reservations = json.loads(reservations) if reservations.strip() else []
	filters = {"group_booking": group, "status": "Checked In"}
	if reservations:
		filters["name"] = ("in", list(reservations))
	res_names = frappe.get_all("Reservation", filters=filters, pluck="name")
	results = []
	from kamra.folio import payment_savepoint
	for r in res_names:
		try:
			with payment_savepoint():
				departed = quick_checkout(r, pin=pin)
			results.append({"reservation": r, **departed})
		except Exception as e:
			results.append({"reservation": r, "error": str(e)})
	return {"results": results}


# ── FX desk ──────────────────────────────────────────────────────────────────

def _settlement_terms(rate, effective, window):
	from frappe.utils import add_days

	return {"rate": float(rate), "rate_type": "M", "rate_source": "Currency Exchange",
	        "rate_date": effective, "valid_through": str(add_days(effective, window - 1))}


def settlement_rate(property: str, currency: str, day) -> dict:
	"""The approved posting rate and its inclusive validity window."""
	from frappe import _
	from frappe.utils import add_days

	from kamra.pricing import posting_fx_rate, workflow_state_field

	quote = posting_fx_rate(property, currency, day)
	window = _settlement_window()
	if quote:
		rate, effective = quote
		return _settlement_terms(rate, effective, window)

	home = home_currency(property)
	# Pricing returns None for both missing and ambiguous rates. Diagnose the latter.
	if frappe.db.exists("DocType", "Currency Exchange"):
		as_of = min(getdate(day), getdate(get_business_date(property)))
		filters = {"from_currency": currency, "to_currency": home, "for_selling": 1,
		           "date": ["between", [str(add_days(as_of, 1 - window)), str(as_of)]]}
		state = workflow_state_field("Currency Exchange")
		if state:
			filters[state] = "Approved"
		rows = frappe.get_all("Currency Exchange", filters=filters, fields=["date"],
		                      order_by="date desc", limit_page_length=2)
		if len(rows) == 2 and rows[0].date == rows[1].date:
			frappe.throw(_("KMR-FX-002 / HSP-CASHIER-FX-RATE: Multiple approved {0}→{1} book rates on {2}. Ask Finance.").format(currency, home, rows[0].date))
	frappe.throw(_("KMR-FX-001 / HSP-CASHIER-FX-RATE: No approved {0}→{1} book rate valid on {2}; Finance publishes it in Currency Exchange.").format(currency, home, day))


def _tender_currencies(property: str, mode: str | None = None) -> set[str]:
	"""Currencies accepted for payment at `property` (optionally scoped to `mode`).

	Delegates directly to `kamra.localization._matrix_allows` and mirrors
	`kamra.cashier.authorized_posting_mode` so tenderability always agrees with posting.
	"""
	from kamra import localization as _loc
	from kamra.cashier import cashier_allowed_modes
	from kamra.settings import list_setting

	mode = (mode or "").strip() or None
	home = home_currency(property)
	allowed = cashier_allowed_modes(property)
	matrix = _loc.tender_modes(property)
	matrix_allows = getattr(_loc, "_matrix_allows", None)
	foreign_cash_mapping = getattr(_loc, "_foreign_cash_mapping", None)

	def _masters_helpers():
		from kamra import masters as _masters

		return (
			getattr(_masters, "disabled_payment_methods", lambda _p: set()),
			getattr(_masters, "is_system_payment_method", lambda _m, _p=None: False),
			getattr(_masters, "payment_tender_type", lambda _m, _p=None: None),
		)

	if matrix is None:
		fx = {
			code.strip().upper()
			for code in (list_setting(property, "fx_currencies") or ())
			if isinstance(code, str) and code.strip()
		}
		if not mode:
			return fx
		disabled_payment_methods, is_system_payment_method, payment_tender_type = _masters_helpers()
		disabled = disabled_payment_methods(property)
		if mode in disabled or (allowed is not None and mode not in allowed):
			return set()
		tender = payment_tender_type(mode, property)
		out = set()
		for code in {home} | fx:
			if matrix_allows is not None:
				if not matrix_allows(None, mode, code, tender, property=property, home=home):
					continue
			else:
				if code == home and tender == "Foreign Cash":
					continue
				if code != home and tender not in getattr(_loc, "FOREIGN_CURRENCY_TENDER_TYPES", ()):
					continue
			if code != home and tender == "Cash" and is_system_payment_method(mode, property) and foreign_cash_mapping:
				posted = foreign_cash_mapping(property, None)
				if posted is None or (allowed is not None and posted not in allowed):
					continue
			out.add(code)
		return out

	if matrix_allows is None and not mode:
		return {
			code.upper()
			for row in matrix
			if allowed is None or row["mode"] in allowed
			for code in row["currencies"]
		}

	disabled_payment_methods, is_system_payment_method, payment_tender_type = _masters_helpers()
	disabled = disabled_payment_methods(property)
	enabled_matrix = [row for row in matrix if row["mode"] not in disabled]
	all_codes = {code.upper() for row in enabled_matrix for code in row["currencies"]}

	def _mode_allows(candidate_mode: str, code: str) -> bool:
		if candidate_mode in disabled or (allowed is not None and candidate_mode not in allowed):
			return False
		tender = payment_tender_type(candidate_mode, property)
		if matrix_allows is not None:
			if not matrix_allows(enabled_matrix, candidate_mode, code, tender, property=property, home=home):
				return False
		elif not any(row["mode"] == candidate_mode and code in row["currencies"] for row in enabled_matrix):
			return False
		if code != home and tender == "Cash" and is_system_payment_method(candidate_mode, property) and foreign_cash_mapping:
			posted = foreign_cash_mapping(property, enabled_matrix)
			if posted is None or (allowed is not None and posted not in allowed):
				return False
		return True

	if mode:
		return {code for code in all_codes if _mode_allows(mode, code)}
	candidate_modes = list(dict.fromkeys([*(row["mode"] for row in enabled_matrix), *(allowed or ())]))
	return {
		code
		for candidate_mode in candidate_modes
		for code in all_codes
		if _mode_allows(candidate_mode, code)
	}


def _payment_fx_age(property: str, rate_date, business_date) -> dict:
	"""FX staleness metadata (`rate_date`, `age_days`, `stale`) matching K-RATE-GUARD."""
	from kamra.fx_staleness import fx_age_fields, non_negative_setting

	warning_days = int(non_negative_setting(property, "fx_stale_warning_days"))
	return fx_age_fields(rate_date, business_date, warning_days)


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent", "Night Auditor", "Revenue Manager")
def list_exchange_rates(property: str, currency: str | None = None):
	today = get_business_date(property)
	currency = (currency or "").strip().upper()
	filters = {"property": property, "disabled": 0}
	if currency:
		filters["currency"] = currency
	rows = frappe.get_all(
		"Exchange Rate",
		filters=filters,
		fields=["name", "currency", "rate_date", "buy_rate", "sell_rate",
		        "service_tax_pct", "max_exchange", "source", "set_by",
		        "market_rate"],
		order_by="currency asc, rate_date desc",
	)
	# Keep latest per currency
	seen = set()
	latest = []
	for r in rows:
		if r.currency in seen:
			continue
		seen.add(r.currency)
		latest.append(r)
	from kamra.pricing import _minor_unit, posting_fx_status

	home = home_currency(property)
	currencies = {currency} if currency else _posting_currencies(property, home, today, seen)
	pairs = sorted({c.upper() for c in currencies if c and len(c) == 3 and c.isascii() and c.isalpha()} - {home})
	posting = [posting_fx_status(property, code, today) for code in pairs]
	tenders = _tender_currencies(property)
	window = _settlement_window()
	settlement = [
		{
			**_settlement_terms(r["rate"], r["date"], window),
			**_payment_fx_age(property, r["date"], today),
			"currency": r["currency"],
			"currency_decimals": _minor_unit(r["currency"]),
			"settlement_rate": r["rate"],
			"tenderable": r["currency"] in tenders,
		}
		for r in posting if r["status"] == "Available"
	]
	return {"business_date": today, "rates": latest, "posting_rates": posting,
	        "settlement_rates": settlement, "tender_rates": settlement}


def _posting_currencies(property, home, today, seen):
	from kamra.pricing import saved_contract_tariff
	from kamra.settings import list_setting

	currencies = set(seen)
	if frappe.db.exists("DocType", "Currency Exchange"):
		currencies.update(frappe.get_all("Currency Exchange", filters={"to_currency": home, "for_selling": 1,
		                      "date": ["<=", today]}, distinct=True, pluck="from_currency"))
	currencies.update(list_setting(property, "fx_currencies"))
	fields = ["currency"]
	if frappe.db.exists("DocType", "Price List") and frappe.get_meta("Rate Plan").has_field("custom_tariff_price_list"):
		fields.append("custom_tariff_price_list")
	plans = frappe.get_all("Rate Plan", filters={"property": property, "disabled": 0}, fields=fields)
	currencies.update(plan.currency for plan in plans)
	lists = {plan.get("custom_tariff_price_list") for plan in plans if plan.get("custom_tariff_price_list")}
	if lists:
		currencies.update(frappe.get_all("Price List", filters={"name": ["in", list(lists)]}, pluck="currency"))
	stays = frappe.get_all("Reservation", filters={"property": property, "status": ["in", ["Confirmed", "Checked In"]],
	                       "contract_tariff": ["is", "set"]}, fields=["contract_tariff"])
	for stay in stays:
		terms = saved_contract_tariff(stay).get("tariff") or {}
		currencies.add(terms.get("currency"))
		currencies.update(night.get("currency") for night in terms.get("nights") or [])
	return currencies


_EXCHANGE_STORAGE_LIMIT = Decimal("1e12")  # DECIMAL(21,9) columns


def validate_exchange_terms(commission, limit):
	"""A zero limit means unlimited. A Buy must retain a positive net rate."""
	pct = _money(commission)
	if not pct.is_finite() or not 0 <= pct < 100:
		frappe.throw("Commission must be at least zero and less than 100%.")
	maximum = _money(limit)
	if not maximum.is_finite() or not 0 <= maximum < _EXCHANGE_STORAGE_LIMIT:
		frappe.throw(f"Transaction limit must be finite, at least zero and below {_EXCHANGE_STORAGE_LIMIT:,f}.")
	return pct


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin")
def upsert_exchange_rate(property: str, currency: str, buy_rate: float | None = None,
                         sell_rate: float | None = None, service_tax_pct: float | None = None,
                         max_exchange: float | None = None):
	"""Set the cash desk buy/sell rates for the business date. Rates are
	home-currency units per 1 foreign unit. A rate typed in here is Manual
	and wins over a fetched (Online) one for the same day: a later fetch
	leaves it alone."""
	currency = (currency or "").strip().upper()
	if len(currency) != 3 or not currency.isalpha():
		frappe.throw("Currency must be a 3-letter ISO code, e.g. USD.")
	if currency == home_currency(property):
		frappe.throw(f"{currency} is this hotel's own currency.")
	bd = get_business_date(property)
	existing = frappe.db.get_value(
		"Exchange Rate",
		{"property": property, "currency": currency, "rate_date": bd},
		"name",
	)
	if existing:
		doc = frappe.get_doc("Exchange Rate", existing)
	else:
		# A new business date requires both rates. Carry forward only the desk terms.
		previous = frappe.db.get_value(
			"Exchange Rate", {"property": property, "currency": currency, "rate_date": ["<", bd], "disabled": 0},
			["service_tax_pct", "max_exchange"], as_dict=True, order_by="rate_date desc",
		) or {}
		doc = frappe.get_doc({"doctype": "Exchange Rate", "property": property, "currency": currency,
		                      "rate_date": bd, **previous})
	for field, value in (("buy_rate", buy_rate), ("sell_rate", sell_rate),
	                     ("service_tax_pct", service_tax_pct), ("max_exchange", max_exchange)):
		if value is not None:
			doc.set(field, value)
	if not (flt(doc.buy_rate) > 0 and flt(doc.sell_rate) > 0):
		frappe.throw("Buy and sell rates must be above zero.")
	doc.update({"source": "Manual", "set_by": frappe.session.user, "market_rate": None})
	doc.save(ignore_permissions=True)
	return doc.as_dict()


# Online rates: ExchangeRate-API's free open endpoint. No key, HTTPS, covers
# INR, SAR, AED, USD and ~160 more. Terms (exchangerate-api.com/docs/free):
# free use, rates refresh once a day, rate limited (do not call more than
# about hourly), and a page showing the rates must credit "Rates By Exchange
# Rate API" with a link. Response shape:
#   {"result": "success", "base_code": "USD",
#    "time_last_update_utc": "Thu, 29 Oct 2026 00:02:31 +0000",
#    "rates": {"USD": 1, "UGX": 4048.218994, ...}}   # currency units per USD
# and on failure {"result": "error", "error-type": "unsupported-code"}.
# Swap the provider here; market_rates() is the only reader. A country
# pack whose bills must use an official rate (a central bank's daily
# quote) declares its own market_rates(home) with the same contract;
# _rates_source() picks it.
FX_RATES_URL = "https://open.er-api.com/v6/latest/{base}"
FX_TIMEOUT_S = 5
FX_MAX_BYTES = 256 * 1024  # the real reply is ~4 KB


def market_rates(home: str) -> tuple[dict, str | None]:
	"""Market mid rates as home-currency units per 1 foreign unit, and the
	provider's as-of time. Throws a plain message on any failure; never
	called from a request that takes a payment. The reply is untrusted:
	size-capped, its base must be USD, and a rate that isn't
	a finite positive number is dropped."""
	import math

	import requests
	try:
		if not (len(home) == 3 and home.isascii() and home.isalpha()):
			raise ValueError(f"home currency {home!r} is not an ISO code")
		home = home.upper()
		# A home-based quote can round USD to a tiny number (e.g. 0.000248
		# for UGX). Divide two USD-base rates instead of inverting that number.
		r = requests.get(FX_RATES_URL.format(base="USD"), timeout=FX_TIMEOUT_S,
		                 stream=True, allow_redirects=False)
		r.raise_for_status()
		body = r.raw.read(FX_MAX_BYTES + 1, decode_content=True)
		if len(body) > FX_MAX_BYTES:
			raise ValueError("reply too large")
		data = json.loads(body)
		if data.get("result") != "success":
			raise ValueError(data.get("error-type") or "no rates returned")
		if str(data.get("base_code") or "").upper() != "USD":
			raise ValueError(f"rates are for {data.get('base_code')}, not USD")
		rates = data.get("rates") or {}
		try:
			home_per_usd = float(rates.get(home) or 0)
		except (TypeError, ValueError, OverflowError):
			home_per_usd = 0
		if not math.isfinite(home_per_usd) or home_per_usd <= 0:
			raise ValueError(f"{home} has no valid USD-base rate")
		mids = {"USD": home_per_usd, home: 1.0}
		for c, v in rates.items():
			code = str(c).upper()
			if code in (home, "USD"):
				continue
			try:
				mid = home_per_usd / float(v)
			except (TypeError, ValueError, ZeroDivisionError, OverflowError):
				continue
			if math.isfinite(mid) and mid > 0:
				mids[code] = mid
	except Exception as e:
		frappe.throw(f"Could not fetch exchange rates ({type(e).__name__}: {e}). "
		             "Today's rates are unchanged; type them in on the Currency Desk.")
	return mids, data.get("time_last_update_utc")


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Hotel Admin")
def fetch_exchange_rates(property: str):
	"""Fetch today's market rates for the property's listed currencies
	(Settings, Finance, Exchange rates) and store them for the business
	date: buy = mid less the margin, sell = mid plus it. A Manual rate
	already set for today is kept."""
	return _fetch_rates(property)


def _fetch_rates(property: str, only_missing: bool = False) -> dict:
	from kamra.settings import get_setting, list_setting
	home = home_currency(property)
	wanted = [c.upper() for c in list_setting(property, "fx_currencies")
	          if len(c) == 3 and c.isalpha() and c.upper() != home]
	if not wanted:
		frappe.throw("No foreign currencies listed. Add them under Settings, "
		             "Finance, Exchange rates.")
	bd = get_business_date(property)
	existing = {r.currency: r for r in frappe.get_all(
		"Exchange Rate",
		filters={"property": property, "rate_date": bd, "currency": ["in", wanted]},
		fields=["name", "currency", "source"])}
	out = {"business_date": str(bd), "updated": [], "kept_manual": [],
	       "not_offered": [], "as_of": None}
	skip_key = f"kamra:fx_not_offered:{property}:{bd}"
	source = _rates_source(property)
	if only_missing:
		skipped = set(frappe.cache.get_value(skip_key) or ())
		wanted = [c for c in wanted if c not in existing and c not in skipped]
		if not wanted:
			return out
		mids, out["as_of"] = _market_rates_hourly(home, source)
	else:
		mids, out["as_of"] = source(home)
	margin = float(get_setting(property, "fx_margin_pct") or 0) / 100
	for cur in wanted:
		row = existing.get(cur)
		if row and (row.source or "Manual") == "Manual":
			out["kept_manual"].append(cur)
			continue
		mid = mids.get(cur)
		if not mid:
			out["not_offered"].append(cur)
			continue
		# 9 places: a weak currency (JPY, IDR) is a tiny rate against a strong home
		values = {"buy_rate": round(mid * (1 - margin), 9),
		          "sell_rate": round(mid * (1 + margin), 9),
		          "market_rate": round(mid, 9), "source": "Online",
		          "set_by": frappe.session.user}
		if row:
			doc = frappe.get_doc("Exchange Rate", row.name)
			doc.update(values)
			doc.save(ignore_permissions=True)
		else:
			# carry the desk's FX tax and per-transaction limit forward
			prev = frappe.db.get_value(
				"Exchange Rate", {"property": property, "currency": cur},
				["service_tax_pct", "max_exchange"], as_dict=True,
				order_by="rate_date desc") or {}
			frappe.get_doc({"doctype": "Exchange Rate", "property": property,
			                "currency": cur, "rate_date": bd,
			                "service_tax_pct": prev.get("service_tax_pct") or 0,
			                "max_exchange": prev.get("max_exchange"),
			                **values}).insert(ignore_permissions=True)
		out["updated"].append(cur)
	if only_missing and out["not_offered"]:
		# the provider lacks it: stop asking every hour until the date rolls
		frappe.cache.set_value(skip_key, sorted(skipped | set(out["not_offered"])),
		                       expires_in_sec=86400)
	return out


def _rates_source(property: str) -> Callable[[str], tuple[dict, str | None]]:
	"""Where the property's rates come from: its country pack's
	market_rates(home) when the pack declares one (an official source),
	else the open market feed above. Same contract either way."""
	from kamra.localization import pack_for
	return getattr(pack_for(property), "market_rates", None) or market_rates


def _market_rates_hourly(home: str, source: Callable[[str], tuple[dict, str | None]] = market_rates
                         ) -> tuple[dict, str | None]:
	"""market_rates for the scheduler: one provider call per source and
	home currency an hour, however many properties share it (the provider
	asks for no more than about hourly). A failure is not cached."""
	key = f"kamra:fx_market:{source.__module__}:{home}"
	hit = frappe.cache.get_value(key)
	if hit:
		return hit[0], hit[1]
	mids, as_of = source(home)
	frappe.cache.set_value(key, [mids, as_of], expires_in_sec=3600)
	return mids, as_of


def auto_fetch_exchange_rates():
	"""Hourly: for properties that turned on the daily fetch, fill in any
	listed currency with no rate yet for the business date. Runs again
	next hour if the provider was down, and after the night audit rolls
	the date."""
	from kamra.settings import get_setting
	for prop in frappe.get_all("Property", filters={"disabled": 0}, pluck="name"):
		if not get_setting(prop, "fx_auto_fetch"):
			continue
		try:
			_fetch_rates(prop, only_missing=True)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- one property's rates stand even if a later property fails
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Exchange rate fetch failed: {prop}",
			                 message=frappe.get_traceback())


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Kamra Agent")
def currency_calculator(property: str, currency: str, fx_amount: float | str,
                        direction: str = "Buy"):
	from kamra.pricing import _minor_unit

	currency = (currency or "").strip().upper()
	places = _minor_unit(currency)
	try:
		amount = _money(fx_amount)
	except InvalidOperation:
		frappe.throw("FX amount must be numeric.")
	if not amount.is_finite() or amount <= 0:
		frappe.throw("FX amount must be finite and above zero.")
	if amount >= _EXCHANGE_STORAGE_LIMIT:
		frappe.throw("FX amount exceeds the supported range.")
	if amount.quantize(Decimal(1).scaleb(-places)) != amount:
		frappe.throw(f"FX amount in {currency} allows at most {places} decimal places.")
	bd = get_business_date(property)
	# Cash exchange requires a desk rate published for the business date.
	rate_row = frappe.db.get_value(
		"Exchange Rate",
		{"property": property, "currency": currency, "rate_date": bd, "disabled": 0},
		["buy_rate", "sell_rate", "service_tax_pct", "max_exchange"], as_dict=True)
	if not rate_row:
		frappe.throw(f"No {currency} rate set for {bd}. Finance fetches "
		             "or types today's rate on the Currency Desk first.")
	if direction not in ("Buy", "Sell"):
		frappe.throw("Exchange direction must be Buy or Sell.")
	rate = _money(rate_row.buy_rate if direction == "Buy" else rate_row.sell_rate)
	fee_fraction = validate_exchange_terms(rate_row.service_tax_pct, rate_row.max_exchange) / 100
	unit = minor_unit(property)
	local = amount * rate
	gross = local.quantize(unit, rounding=ROUND_HALF_UP)
	commission = (local * fee_fraction).quantize(unit, rounding=ROUND_HALF_UP)
	# Settle the displayed gross and fee in whole minor units.
	sign = -1 if direction == "Buy" else 1
	total = gross + sign * commission
	net_rate = (rate * (1 + sign * fee_fraction)).quantize(Decimal("1e-9"), rounding=ROUND_HALF_UP)
	if max(gross, total, net_rate) >= _EXCHANGE_STORAGE_LIMIT:
		frappe.throw("FX amount exceeds the supported range.")
	return {
		"currency": currency,
		"direction": direction,
		"fx_amount": float(fx_amount),
		"exchange_rate": float(rate),
		"net_rate": float(net_rate),
		"local_amount": float(gross),
		"gross_local": float(gross),
		"service_tax": float(commission),
		"commission_amount": float(commission),
		"total": float(total),
		"max_exchange": rate_row.max_exchange,
	}


@frappe.whitelist(methods=["POST"])
@require_roles("Front Desk", "Finance", "Kamra Agent")
def post_exchange(property: str, currency: str, fx_amount: float | str,
                  direction: str = "Buy", folio: str | None = None,
                  guest: str | None = None, pin: str | None = None):
	from kamra.authz import require_cashier_pin
	from kamra.cashier import record_cashier_txn, require_open_session
	require_cashier_pin(property, pin)
	calc = currency_calculator(property, currency, fx_amount, direction)
	if calc.get("max_exchange") and _money(fx_amount) > _money(calc["max_exchange"]):
		frappe.throw("Exceeds per-transaction FX limit.")
	sess = require_open_session(property, till_only=True)
	if not sess or frappe.db.get_value("Cashier Session", sess, "status", for_update=True) != "Open":
		frappe.throw("NO_OPEN_SESSION: open your till before posting an exchange.")
	bd = get_business_date(property)
	txn = frappe.get_doc({
		"doctype": "Exchange Transaction",
		"property": property,
		"session": sess,
		"guest": guest,
		"folio": folio,
		"direction": direction,
		"currency": calc["currency"],
		"fx_amount": calc["fx_amount"],
		"exchange_rate": calc["exchange_rate"],
		"local_amount": calc["local_amount"],
		"service_tax": calc["service_tax"],
		"net_local": calc["total"],
		"net_rate": calc["net_rate"],
		"business_date": bd,
		"posted_by": frappe.session.user,
		"posted_at": now_datetime(),
	})
	txn.insert(ignore_permissions=True)
	# Buy foreign = hotel pays local cash out; Sell = hotel receives local cash
	amt = -calc["total"] if direction == "Buy" else calc["total"]
	record_cashier_txn(
		property, "Exchange", "Cash", amt,
		folio=folio, reference=txn.name,
		notes=f"{direction} {fx_amount} {currency} @ {calc['exchange_rate']}",
		session=sess, currency=calc["currency"],
		fx_amount=calc["fx_amount"] if direction == "Buy" else -calc["fx_amount"],
	)
	# ponytail: folio here is only a reference. Paying a bill in foreign
	# money is api.add_folio_payment(currency=...), the one payment writer.
	return {"transaction": txn.name, **calc}


def home_currency(property: str) -> str:
	"""The currency the hotel's books are kept in."""
	from kamra import localization as loc
	return (frappe.get_cached_value("Property", property, "currency")
	        or loc.default_currency(loc.pack_for(property)))


def minor_unit(property: str) -> Decimal:
	"""The smallest amount a bill in the hotel's currency states: 0.01 for a
	two-decimal currency, 1 for the Uganda shilling, 0.001 for KWD (ISO 4217, via babel)."""
	from babel.numbers import get_currency_precision
	return Decimal(1).scaleb(-get_currency_precision(home_currency(property)))


def currency_precision(property: str | None) -> int:
	"""ISO 4217 decimal places for the property's home currency (0 UGX, 2 USD/INR, 3 KWD)."""
	if not property:
		return 2
	from babel.numbers import get_currency_precision
	return get_currency_precision(home_currency(property))


def round_money(value, property: str | None = None, *, min_places: int = 0) -> float:
	"""Half-up round in Decimal to at least `min_places` and the currency's ISO 4217 places."""
	places = max(currency_precision(property), int(min_places or 0))
	unit = Decimal(1).scaleb(-places)
	return float(_money(value).quantize(unit, rounding=ROUND_HALF_UP))


def balance_eps(property: str | None = None) -> float:
	"""Sub-minor-unit settlement tolerance: 0.009 for <=2dp currencies, 0.0009 for 3dp (KWD)."""
	places = currency_precision(property)
	if places >= 3:
		return float(Decimal("0.9") * Decimal(1).scaleb(-places))
	return 0.009


def _money(value) -> Decimal:
	return Decimal(str(value or 0))


def round_cents(value, places: int | None = None, *,
                property: str | None = None, currency: str | None = None) -> float:
	"""Half up to the currency's minor unit (default 2 decimals), in Decimal
	(float round(2.345, 2) gives 2.34)."""
	if places is None:
		if currency:
			from kamra.pricing import _minor_unit
			places = _minor_unit(currency)
		elif property:
			places = _currency_places(property)
		else:
			places = 2
	val = float(_money(value).quantize(Decimal(1).scaleb(-max(int(places), 0)), rounding=ROUND_HALF_UP))
	return 0.0 if val == 0 else val


def fx_to_home(fx_amount, rate, digits=2, *, fx_places: int | None = None) -> float:
	"""Foreign money received -> home amount posted, using the site's flt() rounding rule."""
	val = float(flt(flt(fx_amount, fx_places) * flt(rate, 9), digits))
	return 0.0 if val == 0 else val


def home_to_fx(amount, rate, digits: int = 2) -> float:
	"""Home amount -> foreign amount shown to the guest. Rounded UP to the
	currency's minor unit so paying the shown figure always settles the bill;
	any extra is change, given back in home currency."""
	unit = Decimal(1).scaleb(-digits)
	return float((_money(amount) / _money(rate)).quantize(
		unit, rounding=ROUND_UP))


def _settlement_window() -> int:
	if not frappe.db.exists("DocType", "Accounts Settings") or not frappe.get_meta(
		"Accounts Settings").has_field("stale_days"):
		return 1
	return max(1, cint(frappe.db.get_single_value("Accounts Settings", "stale_days")))


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def payment_rate(property: str, currency: str, amount: float | None = None,
                 folio: str | None = None, reservation: str | None = None,
                 mode: str | None = None, for_refund: bool = False) -> dict:
	"""Resolve the Finance-published settlement rate for this property's open business day."""
	from babel.numbers import get_currency_precision
	from frappe.utils import add_days
	currency = (currency or "").strip().upper()
	mode = (mode or "").strip() or None
	home = home_currency(property)
	if currency == home:
		frappe.throw(f"{currency} is this hotel's own currency.")
	if amount is not None and currency not in _tender_currencies(property, mode=mode):
		if for_refund:
			if mode:
				frappe.throw(
					frappe._(
						"KMR-FX-003: {0} is not accepted as {1} at this property. "
						"Take a currency listed under Exchange rates, or record the refund in {2}. Nothing was refunded."
					).format(currency, mode, home)
				)
			frappe.throw(
				frappe._(
					"KMR-FX-003: {0} is not accepted for refunds at this property. "
					"Take a currency listed under Exchange rates, or record the refund in {1}. Nothing was refunded."
				).format(currency, home)
			)
		if mode:
			frappe.throw(
				frappe._(
					"KMR-FX-003: {0} is not accepted as {1} at this property. "
					"Take a currency listed under Exchange rates, or record the payment in {2}. Nothing was paid."
				).format(currency, mode, home)
			)
		frappe.throw(
			frappe._(
				"KMR-FX-003: {0} is not accepted for payment at this property. "
				"Take a currency listed under Exchange rates, or record the payment in {1}. Nothing was paid."
			).format(currency, home)
		)
	bd = get_business_date(property)
	terms = settlement_rate(property, currency, bd)
	window = _settlement_window()
	rows = frappe.get_all("Exchange Rate", filters={"property": property, "currency": currency,
		"rate_date": ["between", [add_days(bd, 1-window), bd]], "disabled": 0},
		fields=["max_exchange"], order_by="rate_date desc, creation desc", limit_page_length=1)
	max_exchange = rows[0].max_exchange if rows else 0
	rate = terms["rate"]
	fx_age = _payment_fx_age(property, terms.get("rate_date"), bd)
	out = {**terms, **fx_age, "currency": currency, "home_currency": home,
	       "max_exchange": max_exchange, "window_days": window}
	if amount is not None:
		try:
			fx_places = int(get_currency_precision(currency))
		except (KeyError, TypeError, ValueError):
			fx_places = 2
		raw = _money(amount)
		foreign = round_cents(raw, fx_places) if raw.is_finite() else 0
		if foreign <= 0 or (flt(max_exchange) > 0 and foreign > max_exchange):
			frappe.throw("HSP-CASHIER-FX-LIMIT: Enter a positive amount within the published exchange limit.")
		home_places = get_currency_precision(home)
		if reservation:
			from kamra.folio import existing_guest_window, reservation_advance_balance
			res = frappe.get_doc("Reservation", reservation)
			if folio or res.property != property:
				frappe.throw(frappe._("Not permitted"), frappe.PermissionError)
			balance = reservation_advance_balance(res, existing_guest_window(res.name))
			home_places = _settlement_places(home_places, balance)
		elif folio:
			from kamra.folio import settlement_balance
			doc = frappe.get_doc("Folio", folio)
			if doc.property != property:
				frappe.throw(frappe._("Not permitted"), frappe.PermissionError)
			home_places = _settlement_places(home_places, settlement_balance(doc))
		out["home_decimals"] = home_places
		out["fx_amount"] = foreign
		out["home_amount"] = fx_to_home(foreign, rate, home_places, fx_places=fx_places)
		# An opaque confirmation ties the preview to the exact terms, including a Finance rate change.
		out["quote_id"] = hashlib.sha256(json.dumps([property, bd, currency, foreign,
			terms["rate_date"], rate, home, out["home_amount"], terms["rate_type"],
			terms["rate_source"], terms["valid_through"]]).encode()).hexdigest()
	return out


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Night Auditor", "Kamra Agent")
def folio_in_currency(folio: str, currency: str):
	"""A folio's total and balance shown in another currency, at today's
	rate. Display only: the bill and tax invoice stay in home currency."""
	from babel.numbers import get_currency_precision
	doc = frappe.get_doc("Folio", folio)
	r = payment_rate(doc.property, currency)
	from kamra.folio import settlement_balance
	fx_digits = get_currency_precision(r["currency"])
	return {
		**r,
		"home_currency": home_currency(doc.property),
		"grand_total": home_to_fx(doc.grand_total, r["rate"], fx_digits),
		"balance": home_to_fx(settlement_balance(doc), r["rate"], fx_digits),
	}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Hotel Admin", "Kamra Agent")
def exchange_history(property: str, business_date: str | None = None):
	date = business_date or get_business_date(property)
	rows = frappe.get_all(
		"Exchange Transaction",
		filters={"property": property, "business_date": date},
		fields=["name", "direction", "currency", "fx_amount", "exchange_rate",
		        "local_amount", "service_tax", "net_local", "net_rate", "folio", "guest", "posted_by",
		        "posted_at"],
		order_by="posted_at desc",
	)
	# Rows predating net_local have a numeric default of zero.
	legacy = [r for r in rows if not r.net_rate and not r.net_local]
	if legacy:
		booked = _booked_exchange_amounts(property, [r.name for r in legacy])
		for r in legacy:
			r.net_local = booked.get(r.name)
	return {"business_date": date, "transactions": rows}


def _booked_exchange_amounts(property: str, references: list[str]) -> dict[str, float]:
	"""Net home amounts actually paid or received for legacy exchange receipts."""
	movements = frappe.get_all(
		"Cashier Transaction", filters={"property": property, "kind": "Exchange", "reference": ["in", references]},
		fields=["reference", "amount"], as_list=True,
	)
	return {reference: abs(amount) for reference, amount in movements}


# ── Reason codes ─────────────────────────────────────────────────────────────

DEFAULT_REASONS = [
	("VOID-GUEST", "Guest declined / changed mind", "Void", 0),
	("VOID-ERR", "Posting error", "Void", 0),
	("VOID-DUP", "Duplicate charge", "Void", 0),
	("ADJ-COMP", "Complimentary adjustment", "Adjust", 1),
	("ADJ-RATE", "Rate correction", "Adjust", 0),
	("RATE-PROMO", "Promotional rate change", "Rate Change", 0),
	("RATE-MGR", "Manager rate override", "Rate Change", 1),
	("REF-DEP", "Security deposit refund", "Refund", 0),
	("XT-CLOSED", "Card closed/expired", "Cross-tender refund", 1),
	("XT-FAILED", "Terminal refund failed", "Cross-tender refund", 1),
	("XT-ABSENT", "Guest has no card present", "Cross-tender refund", 1),
	("XT-MOBILE", "Mobile money requested by guest", "Cross-tender refund", 1),
	("REF-OVER", "Overpayment refund", "Refund", 0),
	("PO-VENDOR", "Vendor paid-out", "Paid Out", 0),
	("NC-MGMT", "Management NC", "NC", 1),
	("REV-BOUNCE", "Cheque bounced", "Payment Reversal", 0),
	("REV-ACCOUNT", "Posted to the wrong account", "Payment Reversal", 0),
	("REV-ERR", "Entered in error", "Payment Reversal", 0),
]


_REASON_SEED = object()  # Trusted server-only marker for inserts from DEFAULT_REASONS.


def ensure_default_reason_codes() -> None:
	for code, desc, cat, sup in DEFAULT_REASONS:
		if frappe.db.exists("Reason Code", code):
			continue
		doc = frappe.get_doc({
			"doctype": "Reason Code",
			"code": code,
			"description": desc,
			"category": cat,
			"requires_supervisor": sup,
		})
		doc.flags.kamra_seeding = _REASON_SEED
		doc.insert(ignore_permissions=True)


@frappe.whitelist()
# POS void reasons; Revenue Manager for the Rate Change codes set_agreed_rate takes
@require_roles("Front Desk", "Finance", "F&B Manager", "Kamra Agent", "Revenue Manager")
def list_reason_codes(category: str | None = None):
	ensure_default_reason_codes()
	filters: dict[str, Any] = {"disabled": 0}
	if category:
		filters["category"] = category
	return frappe.get_all(
		"Reason Code", filters=filters,
		fields=["name", "code", "description", "category", "requires_supervisor"],
		order_by="category asc, code asc",
	)


def require_reason(category: str, reason_code: str | None, free_text: str = "",
                   supervisor_pin: str | None = None, property: str | None = None):
	"""Validate a reason code; if it requires supervisor, check supervisor PIN."""
	ensure_default_reason_codes()
	if not reason_code and not (free_text or "").strip():
		frappe.throw("A reason code or reason text is required.")
	if reason_code and frappe.db.exists("Reason Code", reason_code):
		row = frappe.db.get_value(
			"Reason Code", reason_code,
			["category", "requires_supervisor", "disabled"], as_dict=True)
		if row.disabled:
			frappe.throw("That reason code is disabled.")
		if row.category != category:
			frappe.throw(f"Reason code is for {row.category}, not {category}.")
		if row.requires_supervisor:
			roles = set(frappe.get_roles())
			if not (roles & {"Hotel Admin", "Finance", "System Manager",
			                 "Administrator"}):
				frappe.throw("Supervisor role required for this reason.", frappe.PermissionError)
			pin_required = not property or bool(frappe.db.get_value(
				"Property", property, "require_cashier_pin"))
			if pin_required:
				if not supervisor_pin:
					frappe.throw("SUPERVISOR_PIN_REQUIRED: this reason needs approval.")
				from kamra.authz import require_cashier_pin
				if property:
					require_cashier_pin(property, supervisor_pin)
	return reason_code or free_text.strip()[:140]
