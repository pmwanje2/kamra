"""Read-time net-of-VAT derivation for KMR-TAX-001 ERP-bridged properties.

Folio lines on ERP-bridged sites store gross VAT-inclusive amounts with
gst_rate=0 and gst_amount=0 (HSP-TAX-001). Write paths and Folio totals stay
unchanged; reporting reads derive net revenue and VAT from:
  1. exact Sales Invoice Item line ratio (sii.net_amount / sii.amount)
  2. Sales Invoice folio ratio (nb_si.net_total / (nb_si.net_total + nb_si.total_taxes_and_charges))
  3. open-folio flat VAT rate from hospitality_kamra.tax_basis

On standalone properties (not is_bridge_active()), NetBasis returns the
existing SQL expressions byte-identically with no extra joins.
"""

from __future__ import annotations

from dataclasses import dataclass

try:
	import frappe
	from frappe import _
	from frappe.utils import cint
except ImportError:  # pragma: no cover - siteless import without Frappe
	frappe = None

	def _(text: str) -> str:
		return text

	def cint(value) -> int:
		try:
			return int(value or 0)
		except (TypeError, ValueError):
			return 0

STANDALONE, BRIDGE_INCLUSIVE, BRIDGE_EXCLUSIVE, BRIDGE_UNDETERMINED = (
	"standalone",
	"bridge_inclusive",
	"bridge_exclusive",
	"bridge_undetermined",
)

CACHE_TTL = 24 * 60 * 60
CACHE_KEY_PREFIX = "kamra:net_basis:"

_NB_JOIN = " LEFT JOIN `tabSales Invoice` nb_si ON nb_si.name = f.sales_invoice AND nb_si.docstatus = 1 "

_KMR_NET_001_MSG = "Revenue is shown including tax because the ERP tax basis could not be read."
_KMR_NET_002_MSG = "The folio's sales invoice is missing or cancelled; VAT is estimated at the property rate."


@dataclass(frozen=True)
class NetBasis:
	mode: str
	rate: float | None
	joins: str
	net: str
	vat: str
	params: dict
	label: str
	warnings: tuple[dict, ...]


def _si_join_capabilities() -> tuple[bool, bool]:
	"""Return (has_si_join, has_sii_source_ref) guarded for standalone and Frappe-only sites (T14)."""
	has_si = bool(
		frappe.get_meta("Folio").has_field("sales_invoice")
		and frappe.db.table_exists("Sales Invoice")
	)
	has_sii_ref = bool(
		has_si
		and frappe.db.table_exists("Sales Invoice Item")
		and frappe.db.has_column("Sales Invoice Item", "source_ref")
	)
	return has_si, has_sii_ref


def _build_basis(mode: str, rate: float | None, places: int) -> NetBasis:
	if mode == STANDALONE:
		return NetBasis(
			mode=STANDALONE,
			rate=None,
			joins="",
			net="fc.amount",
			vat="IFNULL(fc.gst_amount,0)",
			params={"nb_rate": 0.0, "nb_places": places},
			label="as_posted",
			warnings=(),
		)
	if mode == BRIDGE_UNDETERMINED:
		return NetBasis(
			mode=BRIDGE_UNDETERMINED,
			rate=None,
			joins="",
			net="fc.amount",
			vat="0",
			params={"nb_rate": 0.0, "nb_places": places},
			label="gross_incl_tax",
			warnings=(
				{
					"code": "KMR-NET-001",
					"severity": "warning",
					"message": _(_KMR_NET_001_MSG),
				},
			),
		)

	has_si, has_sii_ref = _si_join_capabilities()
	joins = _NB_JOIN if has_si else ""
	nb_rate = float(rate or 0.0)
	params = {"nb_rate": nb_rate, "nb_places": places}

	if mode == BRIDGE_INCLUSIVE:
		if has_si and has_sii_ref:
			ratio = (
				"COALESCE("
				"(SELECT SUM(sii.net_amount) / NULLIF(SUM(sii.amount), 0) "
				"FROM `tabSales Invoice Item` sii "
				"WHERE sii.parent = nb_si.name AND sii.source_ref = fc.name), "
				"nb_si.net_total / NULLIF(nb_si.net_total + nb_si.total_taxes_and_charges, 0), "
				"(100 / (100 + %(nb_rate)s)))"
			)
		elif has_si:
			ratio = (
				"COALESCE("
				"nb_si.net_total / NULLIF(nb_si.net_total + nb_si.total_taxes_and_charges, 0), "
				"(100 / (100 + %(nb_rate)s)))"
			)
		else:
			ratio = "(100 / (100 + %(nb_rate)s))"
		return NetBasis(
			mode=BRIDGE_INCLUSIVE,
			rate=nb_rate,
			joins=joins,
			net="(fc.amount * " + ratio + ")",
			vat="(fc.amount - (fc.amount * " + ratio + "))",
			params=params,
			label="net_of_vat",
			warnings=(),
		)

	# BRIDGE_EXCLUSIVE
	if has_si:
		vat_ratio = "COALESCE(nb_si.total_taxes_and_charges / NULLIF(nb_si.net_total, 0), (%(nb_rate)s / 100))"
	else:
		vat_ratio = "(%(nb_rate)s / 100)"
	return NetBasis(
		mode=BRIDGE_EXCLUSIVE,
		rate=nb_rate,
		joins=joins,
		net="fc.amount",
		vat="(fc.amount * " + vat_ratio + ")",
		params=params,
		label="net_of_vat",
		warnings=(),
	)


def for_property(property: str, *, refresh: bool = False) -> NetBasis:
	"""Resolve read-time NetBasis for a property, memoised per request and cached 24h."""
	from kamra.erp_bridge import is_bridge_active
	from kamra.ledger import _currency_places

	places = _currency_places(property)
	if not is_bridge_active():
		return _build_basis(STANDALONE, None, places)

	from kamra.pricing import tax_basis

	memo = getattr(frappe.local, "net_basis_cache", None)
	if memo is None and getattr(frappe.local, "request", None) is not None:
		memo = frappe.local.net_basis_cache = {}
	user = getattr(getattr(frappe, "session", None), "user", None)
	memo_key = (user, property)
	if not refresh and memo is not None and memo_key in memo:
		return memo[memo_key]

	cache_key = CACHE_KEY_PREFIX + property
	before_log = len(getattr(frappe.local, "message_log", None) or ())
	mode = BRIDGE_UNDETERMINED
	rate: float | None = None

	try:
		tb = tax_basis(property)
	except (frappe.PermissionError, PermissionError):
		log = getattr(frappe.local, "message_log", None)
		if isinstance(log, list) and len(log) > before_log:
			del log[before_log:]
		cached = frappe.cache().get_value(cache_key)
		if (
			isinstance(cached, dict)
			and cached.get("mode") in (BRIDGE_INCLUSIVE, BRIDGE_EXCLUSIVE)
			and cached.get("rate") is not None
		):
			mode = cached["mode"]
			rate = float(cached["rate"])
	except Exception:
		log = getattr(frappe.local, "message_log", None)
		if isinstance(log, list) and len(log) > before_log:
			del log[before_log:]
		if refresh:
			frappe.cache().delete_value(cache_key)
	else:
		if isinstance(tb, dict) and cint(tb.get("determined")):
			rate = float(tb.get("rate") or 0.0)
			mode = BRIDGE_INCLUSIVE if cint(tb.get("inclusive")) else BRIDGE_EXCLUSIVE
			frappe.cache().set_value(cache_key, {"mode": mode, "rate": rate}, expires_in_sec=CACHE_TTL)
		elif refresh:
			frappe.cache().delete_value(cache_key)

	basis = _build_basis(mode, rate, places)
	if memo is not None:
		memo[memo_key] = basis
	return basis


def describe(b: NetBasis) -> dict:
	"""Additive disclosure payload for KPI periods and Audit Packs."""
	return {"mode": b.mode, "label": b.label, "vat_rate": b.rate}


def missing_si_warnings(property: str, start, end, b: NetBasis | None = None) -> list[dict]:
	"""Emit KMR-NET-002 when a bridged folio names a cancelled or missing Sales Invoice."""
	b = b or for_property(property)
	if b.mode not in (BRIDGE_INCLUSIVE, BRIDGE_EXCLUSIVE):
		return []
	has_si, _has_sii_ref = _si_join_capabilities()
	if not has_si:
		return []
	from kamra.revenue_basis import BILLED_IN_PERIOD, EARNED_IN_PERIOD

	rows = frappe.db.sql(
		"""
		SELECT DISTINCT f.name
		FROM `tabFolio` f
		LEFT JOIN `tabSales Invoice` nb_si ON nb_si.name = f.sales_invoice AND nb_si.docstatus = 1
		LEFT JOIN `tabFolio Charge` fc ON fc.parent = f.name
		LEFT JOIN `tabFolio Charge` orig ON orig.name = fc.reversal_of
		LEFT JOIN `tabReservation` r ON r.name = f.reservation AND r.property = f.property
		WHERE f.property = %(p)s
		  AND IFNULL(f.sales_invoice, '') != ''
		  AND nb_si.name IS NULL
		  AND (
		    (fc.name IS NOT NULL AND ("""
		+ BILLED_IN_PERIOD
		+ """ OR """
		+ EARNED_IN_PERIOD
		+ """))
		    OR (r.status = 'Checked Out'
		        AND COALESCE(r.check_out_business_date, r.check_out_date) BETWEEN %(s)s AND %(e)s)
		  )
		ORDER BY f.name
		""",
		{"p": property, "s": str(start), "e": str(end)},
	)
	if not rows:
		return []
	return [
		{
			"code": "KMR-NET-002",
			"severity": "warning",
			"message": _(_KMR_NET_002_MSG),
			"folios": [r[0] for r in rows],
		}
	]
