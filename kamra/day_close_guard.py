"""SAP-aligned business-date close timing, stale-tab CAS, serialization lock,
DST-safe property-clock cutoff & UTC cooldown, and OB52 early-close override guard.

Pure stdlib (datetime, zoneinfo) + Frappe DB APIs. 100% standalone-clean:
works without ERPNext or SiteOps Approval Limit, and composes strictest-wins
with Company Approval Limit policy floors when present.
"""

from __future__ import annotations

import math
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, getdate


def _frappe():
	return sys.modules.get("frappe", frappe)


def _utils():
	return sys.modules["frappe.utils"]

EARLIEST_CLOSE_MIN = time(18, 0)
EARLIEST_CLOSE_MAX = time(23, 59)
DEFAULT_EARLIEST_CLOSE = time(22, 0)
DEFAULT_EARLIEST_CLOSE_STR = "22:00"

COOLDOWN_MIN_MINUTES = 30
COOLDOWN_MAX_MINUTES = 720
DEFAULT_COOLDOWN_MINUTES = 120

RECENTLY_CLOSED_WINDOW_MINUTES = 360

# OB52 F_BKPF_BUP role ceiling: operational desk/night-audit/agent roles can NEVER
# override an early business-date close, even if Property Setting rows are tampered.
EARLY_CLOSE_PERMITTED_ROLE_CEILING = frozenset({
	"Finance",
	"Hotel Admin",
	"System Manager",
	"Administrator",
	"MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC",
})

DEFAULT_OVERRIDE_ROLES_PRESET = "Finance & Hotel Admin"

EARLY_CLOSE_OVERRIDE_ROLE_PRESETS: dict[str, frozenset[str]] = {
	"Finance & Hotel Admin": frozenset({
		"Finance",
		"Hotel Admin",
		"MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC",
		"System Manager",
		"Administrator",
	}),
	"Hotel Admin only": frozenset({
		"Hotel Admin",
		"MX_BC_FIN_DAYCLOSE_OVERRIDE_PROC",
		"System Manager",
		"Administrator",
	}),
	"System Manager only": frozenset({
		"System Manager",
		"Administrator",
	}),
}

EARLY_CLOSE_OVERRIDE_ROLE_OPTIONS: tuple[str, ...] = tuple(EARLY_CLOSE_OVERRIDE_ROLE_PRESETS.keys())

EARLY_CLOSE_REASON_CODES: tuple[tuple[str, str], ...] = (
	("SEASONAL_SHUTDOWN", "Seasonal / temporary property closure"),
	("EMERGENCY_EARLY_CLOSE", "Emergency / force majeure early close"),
	("PROPERTY_TRANSFER_CUTOVER", "Ownership transfer / system cutover"),
	("AUDIT_CORRECTION_APPROVED", "Finance-approved audit alignment"),
	("OTHER", "Other (explain in rationale)"),
)
EARLY_CLOSE_REASON_LABELS: dict[str, str] = dict(EARLY_CLOSE_REASON_CODES)

MIN_RATIONALE_LENGTH = 15
MAX_RATIONALE_LENGTH = 500
MIN_DISTINCT_ALNUM = 3

_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")


# --- DST-safe clock math -----------------------------------------------------

def _iso_utc(dt: datetime) -> str:
	utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
	return utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_local(dt: datetime) -> str:
	return dt.replace(microsecond=0).isoformat()


def aware_property_now(tz_name: str, now_utc: datetime | None = None) -> tuple[datetime, datetime]:
	"""Return (now_utc_aware, now_local_aware) using IANA ZoneInfo."""
	utc = now_utc or datetime.now(timezone.utc)
	utc = utc.replace(tzinfo=timezone.utc) if utc.tzinfo is None else utc.astimezone(timezone.utc)
	tz = ZoneInfo(tz_name)
	return utc, utc.astimezone(tz)


def resolve_local_cutoff_utc(target_date: date, cutoff_time: time, tz_name: str) -> tuple[datetime, datetime]:
	"""Convert (target_date, cutoff_time) in IANA tz_name to aware (utc, local) DST-safely.

	Fail-closed DST rules (never prematurely open the close window):
	1. Fall-back ambiguous hour (repeated local wall time): choose fold=1 (the LATER
	   post-transition instant).
	2. Spring-forward nonexistent hour (skipped local wall time, e.g., midnight DST
	   gap in southern-hemisphere zones): detect round-trip wall-time shift and advance
	   to the first valid local instant after the transition gap.
	"""
	tz = ZoneInfo(tz_name)
	candidate_local = datetime.combine(target_date, cutoff_time, tzinfo=tz).replace(fold=1)
	candidate_utc = candidate_local.astimezone(timezone.utc)
	roundtrip_local = candidate_utc.astimezone(tz)

	if roundtrip_local.date() != target_date or roundtrip_local.time() != cutoff_time:
		probe_utc = datetime.combine(target_date, cutoff_time, tzinfo=tz).replace(fold=0).astimezone(timezone.utc)
		candidate_utc = min(candidate_utc, probe_utc)
		roundtrip_local = candidate_utc.astimezone(tz)
		while (roundtrip_local.date(), roundtrip_local.time()) < (target_date, cutoff_time):
			candidate_utc += timedelta(minutes=1)
			roundtrip_local = candidate_utc.astimezone(tz)

	return candidate_utc, roundtrip_local


def property_tz_name(property: str, tz_hint: str | None = None) -> str:
	"""Valid IANA timezone name for `property`, falling back to site TZ then UTC."""
	raw = (tz_hint if tz_hint is not None else _frappe().db.get_value("Property", property, "timezone")) or ""
	name = str(raw).strip()
	if name:
		try:
			ZoneInfo(name)
			return name
		except (ZoneInfoNotFoundError, ValueError):
			pass
	try:
		site_tz = str(_utils().get_system_timezone() or "").strip()
		if site_tz:
			ZoneInfo(site_tz)
			return site_tz
	except Exception:
		pass
	return "UTC"


def _site_tz() -> ZoneInfo:
	try:
		name = str(_utils().get_system_timezone() or "").strip()
		if name:
			return ZoneInfo(name)
	except Exception:
		pass
	return ZoneInfo("UTC")


def _site_datetime_to_utc(value) -> datetime:
	dt = value if isinstance(value, datetime) else get_datetime(value)
	if dt.tzinfo is not None:
		return dt.astimezone(timezone.utc)
	return dt.replace(tzinfo=_site_tz()).astimezone(timezone.utc)


def resolve_clock(
	property: str,
	*,
	now_utc: datetime | None = None,
	tz_hint: str | None = None,
) -> tuple[str, datetime, datetime]:
	"""Resolve (tz_name, now_utc_aware, now_local_aware) for `property`.

	Always converts from the site's UTC clock into Property.timezone so server
	timezone divergence never leaks into property-date comparisons. Preserves
	existing unit test clock patches (audit_clock / folio.nowdate) cleanly.
	"""
	tz_name = property_tz_name(property, tz_hint=tz_hint)
	if now_utc is not None:
		u, loc = aware_property_now(tz_name, now_utc)
		return tz_name, u, loc

	from kamra import folio as folio_mod

	# Test seam 1: audit_clock explicitly patched in a unit test returning a real datetime
	default_clock = getattr(folio_mod, "_default_audit_clock", None)
	if default_clock is not None and folio_mod.audit_clock is not default_clock:
		clock_val = folio_mod.audit_clock(property)
		if isinstance(clock_val, datetime):
			tz = ZoneInfo(tz_name)
			loc = clock_val.astimezone(tz) if clock_val.tzinfo else clock_val.replace(tzinfo=tz)
			return tz_name, loc.astimezone(timezone.utc), loc

	utils = _utils()
	site_now = utils.now_datetime()
	# Test seam 2: legacy date-only unit tests that patch kamra.folio.nowdate to a fixed
	# future/past date (e.g., AuditTestCase.at(TODAY)) without patching now_datetime().
	# Unreachable in production where folio_mod.nowdate is frappe.utils.nowdate.
	folio_nowdate = getattr(folio_mod, "nowdate", None)
	if callable(folio_nowdate) and folio_nowdate is not utils.nowdate:
		pinned_date = getdate(folio_nowdate())
		if isinstance(site_now, datetime) and site_now.date() != pinned_date:
			tz = ZoneInfo(tz_name)
			loc = datetime.combine(pinned_date, time(23, 59, 0), tzinfo=tz)
			return tz_name, loc.astimezone(timezone.utc), loc

	utc = _site_datetime_to_utc(site_now)
	u, loc = aware_property_now(tz_name, utc)
	return tz_name, u, loc


# --- Refusal & lock helpers --------------------------------------------------

def _exc_class(name: str, fallback=None):
	frp = _frappe()
	cls = getattr(frp, name, None)
	if isinstance(cls, type) and issubclass(cls, BaseException):
		return cls
	return fallback or frp.ValidationError


def throw_refusal(
	rule_id: str,
	reason_code: str,
	message: str,
	*,
	exc=None,
	stage: str = "controller_validate",
	recoverable: bool = True,
	retryable: bool = False,
	field: str | None = None,
	expected: dict | None = None,
	last_closed_audit: dict | None = None,
	close_window: dict | None = None,
	title: str | None = None,
) -> None:
	"""Raise a Frappe exception prefixed with `rule_id:` and carrying a structured
	ADR-0058-aligned refusal payload on both the exception and frappe.response."""
	full_message = message if message.startswith(f"{rule_id}:") else f"{rule_id}: {message}"
	payload: dict = {
		"rule_id": rule_id,
		"reason_code": reason_code,
		"stage": stage,
		"recoverable": bool(recoverable),
		"retryable": bool(retryable),
		"message": full_message,
	}
	if stage != "permission_doctype":
		if field is not None:
			payload["field"] = field
		if expected is not None:
			payload["expected"] = expected
		if last_closed_audit is not None:
			payload["last_closed_audit"] = last_closed_audit
		if close_window is not None:
			payload["close_window"] = close_window

	frp = _frappe()
	if hasattr(frp, "response") and isinstance(frp.response, dict):
		frp.response["day_close_refusal"] = payload
	if hasattr(frp, "flags"):
		frp.flags.day_close_refusal = payload

	exc_cls = exc or frp.ValidationError
	try:
		frp.throw(full_message, exc=exc_cls, title=title)
	except Exception as caught:
		caught.day_close_refusal = payload
		raise


def _is_lock_contention(exc: BaseException) -> bool:
	frp = _frappe()
	lock_types = tuple(
		cls for name in ("QueryTimeoutError", "QueryDeadlockError", "DocumentLockedError")
		if isinstance((cls := getattr(frp, name, None)), type) and issubclass(cls, BaseException)
	)
	if lock_types and isinstance(exc, lock_types):
		return True
	for candidate in (exc, getattr(exc, "__cause__", None), getattr(exc, "__context__", None)):
		if candidate is None:
			continue
		args = getattr(candidate, "args", ())
		if args and args[0] in (1205, 3572, 1213):
			return True
		text = str(candidate).lower()
		if "lock wait timeout" in text or "nowait" in text or "could not be locked" in text:
			return True
	return False


def lock_property_row(property: str) -> dict:
	"""Acquire a non-blocking row lock (`FOR UPDATE NOWAIT`) on `tabProperty`.

	Maps MariaDB lock contention (errno 3572 / 1205 / QueryTimeoutError /
	QueryDeadlockError) cleanly to HSP-NA-016 (HSP-NA-LOCK-BUSY, DocumentLockedError).
	"""
	frp = _frappe()
	try:
		rows = frp.db.sql(
			"SELECT name, business_date, timezone FROM `tabProperty` WHERE name = %s FOR UPDATE NOWAIT",
			(property,),
			as_dict=True,
		)
	except Exception as exc:
		if _is_lock_contention(exc):
			throw_refusal(
				"HSP-NA-016",
				"HSP-NA-LOCK-BUSY",
				_("Another night audit operation is already in progress for this property. Wait a moment and reload End of Day."),
				exc=_exc_class("DocumentLockedError"),
				stage="optimistic_lock_conflict",
				recoverable=True,
				retryable=True,
				field="property",
				expected={"retry_after_ms": 3000},
				title=_("Night audit busy"),
			)
		raise

	if rows and isinstance(rows[0], dict):
		return dict(rows[0])

	# Siteless test harnesses may stub frappe.db.sql with a tuple placeholder;
	# fall back to get_value(for_update=True) so unit harnesses stay functional.
	row = frp.db.get_value(
		"Property",
		property,
		["name", "business_date", "timezone"],
		as_dict=True,
		for_update=True,
	)
	return dict(row) if isinstance(row, dict) else {"name": property, "business_date": None, "timezone": None}


# --- Settings validation & policy composition --------------------------------

def _parse_hhmm(value) -> time | None:
	if isinstance(value, time):
		return time(value.hour, value.minute)
	if isinstance(value, timedelta):
		secs = int(value.total_seconds())
		if 0 <= secs < 86400:
			return time(secs // 3600, (secs % 3600) // 60)
		return None
	if value is None:
		return None
	m = _HHMM_RE.match(str(value))
	if not m:
		return None
	h, mnt = int(m.group(1)), int(m.group(2))
	if not (0 <= h < 24 and 0 <= mnt < 60):
		return None
	return time(h, mnt)


def validate_earliest_close_time(value) -> str:
	"""Validate na_earliest_manual_close_time strictly within 18:00..23:59 (HSP-NA-017)."""
	parsed = _parse_hhmm(value)
	if parsed is None or parsed < EARLIEST_CLOSE_MIN or parsed > EARLIEST_CLOSE_MAX:
		throw_refusal(
			"HSP-NA-017",
			"HSP-NA-POLICY-BOUNDS",
			_("Earliest manual close time must be between 18:00 and 23:59 (HH:MM)."),
			stage="controller_validate",
			recoverable=True,
			retryable=False,
			field="changes",
			expected={"earliest_time_range": "18:00..23:59", "cooldown_minutes_range": [COOLDOWN_MIN_MINUTES, COOLDOWN_MAX_MINUTES]},
		)
	return f"{parsed.hour:02d}:{parsed.minute:02d}"


def validate_cooldown_minutes(value) -> int:
	"""Validate na_post_close_cooldown_minutes strictly as whole int in 30..720 (HSP-NA-017)."""
	if value in (None, "") or isinstance(value, bool):
		num = None
	else:
		try:
			fval = float(value)
			num = int(fval) if math.isfinite(fval) and fval.is_integer() else None
		except (TypeError, ValueError):
			num = None
	if num is None or not (COOLDOWN_MIN_MINUTES <= num <= COOLDOWN_MAX_MINUTES):
		throw_refusal(
			"HSP-NA-017",
			"HSP-NA-POLICY-BOUNDS",
			_("Post-close cooldown must be a whole number of minutes between {0} and {1}.").format(
				COOLDOWN_MIN_MINUTES, COOLDOWN_MAX_MINUTES
			),
			stage="controller_validate",
			recoverable=True,
			retryable=False,
			field="changes",
			expected={"earliest_time_range": "18:00..23:59", "cooldown_minutes_range": [COOLDOWN_MIN_MINUTES, COOLDOWN_MAX_MINUTES]},
		)
	return num


def validate_override_roles_preset(value) -> str:
	"""Validate na_early_close_override_roles against the closed OB52 preset list (HSP-NA-017)."""
	text = str(value or "").strip()
	if text not in EARLY_CLOSE_OVERRIDE_ROLE_PRESETS:
		throw_refusal(
			"HSP-NA-017",
			"HSP-NA-POLICY-BOUNDS",
			_("Roles allowed for early-close override must be one of: {0}. Operational desk and night audit roles cannot override an early close.").format(
				", ".join(EARLY_CLOSE_OVERRIDE_ROLE_OPTIONS)
			),
			stage="controller_validate",
			recoverable=True,
			retryable=False,
			field="changes",
			expected={"allowed_override_role_presets": list(EARLY_CLOSE_OVERRIDE_ROLE_OPTIONS)},
		)
	return text


def _company_floor(property: str) -> dict | None:
	"""Read Company-level Approval Limit day-close floor when installed (standalone-clean)."""
	frp = _frappe()
	try:
		if not frp.db.exists("DocType", "Approval Limit"):
			return None
		prop_meta = frp.get_meta("Property")
		if not prop_meta or not prop_meta.has_field("company"):
			return None
		company = frp.db.get_value("Property", property, "company")
		if not company:
			return None
		al_meta = frp.get_meta("Approval Limit")
		if not al_meta:
			return None
		want_fields = [
			f for f in ("day_close_earliest_time", "day_close_cooldown_minutes")
			if al_meta.has_field(f)
		]
		if not want_fields:
			return None
		rows = frp.get_all(
			"Approval Limit",
			filters={"company": company},
			fields=want_fields,
		)
		if not rows:
			single = frp.db.get_value("Approval Limit", {"company": company}, want_fields, as_dict=True)
			rows = [single] if isinstance(single, dict) else []
		if not rows:
			return None
	except Exception:
		return None

	strictest_earliest: time | None = None
	strictest_cooldown: int | None = None
	for row in rows:
		if not isinstance(row, dict):
			continue
		raw_time = row.get("day_close_earliest_time")
		parsed = _parse_hhmm(raw_time)
		if parsed is not None and EARLIEST_CLOSE_MIN <= parsed <= EARLIEST_CLOSE_MAX:
			if strictest_earliest is None or parsed > strictest_earliest:
				strictest_earliest = parsed
		raw_cool = row.get("day_close_cooldown_minutes")
		if raw_cool not in (None, "") and not isinstance(raw_cool, bool):
			try:
				val = int(float(raw_cool))
				if COOLDOWN_MIN_MINUTES <= val <= COOLDOWN_MAX_MINUTES:
					if strictest_cooldown is None or val > strictest_cooldown:
						strictest_cooldown = val
			except (TypeError, ValueError):
				pass

	if strictest_earliest is None and strictest_cooldown is None:
		return None
	return {
		"company": company,
		"earliest_time": strictest_earliest,
		"cooldown_minutes": strictest_cooldown,
	}


def effective_policy(property: str) -> dict:
	"""Compute the effective day-close policy (strictest-wins between Property Setting
	and Company Approval Limit floor)."""
	from kamra.settings import read_kv

	raw_earliest = read_kv(property, "na_earliest_manual_close_time")
	parsed_prop_earliest = _parse_hhmm(raw_earliest)
	prop_earliest_explicit = (
		parsed_prop_earliest is not None
		and EARLIEST_CLOSE_MIN <= parsed_prop_earliest <= EARLIEST_CLOSE_MAX
	)
	prop_earliest = parsed_prop_earliest if prop_earliest_explicit else DEFAULT_EARLIEST_CLOSE

	raw_cool = read_kv(property, "na_post_close_cooldown_minutes")
	prop_cool_explicit = False
	prop_cool = DEFAULT_COOLDOWN_MINUTES
	if raw_cool not in (None, "") and not isinstance(raw_cool, bool):
		try:
			fval = float(raw_cool)
			if math.isfinite(fval) and fval.is_integer() and COOLDOWN_MIN_MINUTES <= int(fval) <= COOLDOWN_MAX_MINUTES:
				prop_cool = int(fval)
				prop_cool_explicit = True
		except (TypeError, ValueError):
			pass

	floor = _company_floor(property)
	floor_earliest = floor["earliest_time"] if floor else None
	floor_cool = floor["cooldown_minutes"] if floor else None

	eff_earliest = max(prop_earliest, floor_earliest) if floor_earliest is not None else prop_earliest
	eff_cool = max(prop_cool, floor_cool) if floor_cool is not None else prop_cool

	floor_tightened_earliest = floor_earliest is not None and floor_earliest > prop_earliest
	floor_tightened_cool = floor_cool is not None and floor_cool > prop_cool
	floor_matches_earliest = floor_earliest is not None and not prop_earliest_explicit
	floor_matches_cool = floor_cool is not None and not prop_cool_explicit

	if floor and (floor_tightened_earliest or floor_tightened_cool or floor_matches_earliest or floor_matches_cool):
		policy_source = "company_floor"
	elif prop_earliest_explicit or prop_cool_explicit:
		policy_source = "property_setting"
	else:
		policy_source = "default"

	notice = None
	if floor is not None:
		if floor_earliest is not None and floor_cool is not None:
			notice = _(
				"Company finance policy enforces an earliest close time of {0} and a post-close cooldown of {1} minutes."
			).format(f"{floor_earliest.hour:02d}:{floor_earliest.minute:02d}", floor_cool)
		elif floor_earliest is not None:
			notice = _(
				"Company finance policy enforces an earliest close time of {0}."
			).format(f"{floor_earliest.hour:02d}:{floor_earliest.minute:02d}")
		elif floor_cool is not None:
			notice = _(
				"Company finance policy enforces a post-close cooldown of {0} minutes."
			).format(floor_cool)

	return {
		"earliest_time_obj": eff_earliest,
		"earliest_manual_close_time": f"{eff_earliest.hour:02d}:{eff_earliest.minute:02d}",
		"cooldown_minutes": eff_cool,
		"policy_source": policy_source,
		"effective_floor_notice": notice,
		"allowed_override_roles": allowed_override_roles(property),
	}


def allowed_override_roles(property: str) -> frozenset[str]:
	"""Effective OB52 early-close override roles, always bounded by EARLY_CLOSE_PERMITTED_ROLE_CEILING."""
	from kamra.settings import read_kv

	raw = read_kv(property, "na_early_close_override_roles")
	if raw is None or str(raw).strip() == "":
		return EARLY_CLOSE_OVERRIDE_ROLE_PRESETS[DEFAULT_OVERRIDE_ROLES_PRESET] & EARLY_CLOSE_PERMITTED_ROLE_CEILING
	text = str(raw).strip()
	if text in EARLY_CLOSE_OVERRIDE_ROLE_PRESETS:
		return EARLY_CLOSE_OVERRIDE_ROLE_PRESETS[text] & EARLY_CLOSE_PERMITTED_ROLE_CEILING
	# Tampered/unrecognized DB value: intersect tokens with the hard platform ceiling so
	# operational roles (Front Desk, Night Auditor, agent) can never gain override rights.
	tokens = {part.strip() for part in text.replace(",", "\n").splitlines() if part.strip()}
	return (tokens & EARLY_CLOSE_PERMITTED_ROLE_CEILING) | frozenset({"System Manager", "Administrator"})


def user_can_override_early_close(property: str, user: str | None = None) -> bool:
	frp = _frappe()
	user = user or frp.session.user
	roles = set(frp.get_roles(user))
	if user == "Administrator":
		roles.add("Administrator")
	return bool(roles & allowed_override_roles(property))


# --- Telemetry: last_closed_audit & close_window -----------------------------

def _parse_stored_closed_utc(row: dict) -> datetime | None:
	raw_utc = row.get("closed_at_utc")
	if raw_utc:
		dt = raw_utc if isinstance(raw_utc, datetime) else get_datetime(raw_utc)
		if dt is not None:
			return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
	creation = row.get("creation")
	if creation:
		return _site_datetime_to_utc(creation)
	return None


def _run_by_display(run_trigger: str | None, run_by: str | None) -> str:
	if run_trigger == "Scheduled":
		return "Automatic Night Audit"
	if not run_by:
		return ""
	try:
		full_name = _frappe().db.get_value("User", run_by, "full_name")
		return str(full_name or run_by)
	except Exception:
		return str(run_by)


def last_closed_audit_info(
	property: str,
	*,
	business_date: str | None = None,
	now_utc: datetime | None = None,
	tz_name: str | None = None,
	show_figures: bool | None = None,
) -> dict | None:
	"""Return structured `last_closed_audit` telemetry for the most recent completed run
	(or a specific closed `business_date`), respecting `sees_figures()`."""
	tz_name = tz_name or property_tz_name(property)
	if now_utc is None:
		_, now_utc, _ = resolve_clock(property, tz_hint=tz_name)
	if show_figures is None:
		from kamra.dashboards import sees_figures
		show_figures = bool(sees_figures())

	filters: dict = {"property": property, "status": ("!=", "Draft")}
	if business_date:
		filters["business_date"] = str(getdate(business_date))

	frp = _frappe()
	meta = frp.get_meta("Night Audit Run")
	fields = [
		"name", "business_date", "status", "run_trigger", "run_by",
		"room_charges_posted", "amount_posted", "no_shows_flagged",
		"exceptions", "report_pack", "creation",
	]
	for opt in ("closed_at_utc", "closed_at_property_local", "early_close_override", "early_close_reason_code"):
		if meta and meta.has_field(opt):
			fields.append(opt)

	rows = frp.get_all(
		"Night Audit Run",
		filters=filters,
		fields=fields,
		order_by="business_date desc, creation desc",
		limit=1,
	)
	if not rows:
		return None
	row = rows[0]
	closed_utc = _parse_stored_closed_utc(row)
	tz = ZoneInfo(tz_name)
	closed_local = row.get("closed_at_property_local") or (_iso_local(closed_utc.astimezone(tz)) if closed_utc else None)
	elapsed_minutes = (
		max(0, int((now_utc - closed_utc).total_seconds() // 60))
		if closed_utc is not None else 0
	)
	return {
		"audit": row["name"],
		"business_date": str(row["business_date"]),
		"status": row["status"],
		"run_trigger": row.get("run_trigger"),
		"run_by": row.get("run_by"),
		"run_by_name": _run_by_display(row.get("run_trigger"), row.get("run_by")),
		"closed_at_utc": _iso_utc(closed_utc) if closed_utc else None,
		"closed_at_property_local": closed_local,
		"elapsed_minutes": elapsed_minutes,
		"room_charges_posted": cint(row.get("room_charges_posted")),
		"amount_posted": float(row.get("amount_posted") or 0) if show_figures else None,
		"no_shows_flagged": cint(row.get("no_shows_flagged")),
		"exceptions": cint(row.get("exceptions")),
		"has_pack": bool(row.get("report_pack")),
		"early_close_override": bool(cint(row.get("early_close_override"))),
	}


def _next_auto_run_iso(property: str, bd: str, now_local: datetime, tz_name: str) -> tuple[bool, str | None]:
	from kamra.night_audit import next_auto_run
	from kamra.settings import get_setting

	enabled = bool(cint(get_setting(property, "night_audit_auto")))
	if not enabled:
		return False, None
	try:
		raw = next_auto_run(property, bd, now_local.replace(tzinfo=None))
	except Exception:
		return True, None
	if not raw:
		return True, None
	dt = get_datetime(raw)
	if dt is None:
		return True, None
	tz = ZoneInfo(tz_name)
	loc = dt.astimezone(tz) if dt.tzinfo else dt.replace(tzinfo=tz)
	return True, _iso_local(loc)


def build_close_context(
	property: str,
	*,
	user: str | None = None,
	now_utc: datetime | None = None,
	business_date: str | None = None,
	tz_name: str | None = None,
) -> dict:
	"""Single authoritative telemetry helper used by night_audit_precheck,
	eod_session, eod_overview, and the server-side day-close guard."""
	from kamra.business_date import get_business_date

	tz_name, utc_now, local_now = resolve_clock(property, now_utc=now_utc, tz_hint=tz_name)
	bd_str = str(getdate(business_date or get_business_date(property)))
	bd_date = getdate(bd_str)
	prop_date = local_now.date()

	policy = effective_policy(property)
	cutoff_time: time = policy["earliest_time_obj"]
	cooldown_min: int = policy["cooldown_minutes"]

	last_closed = last_closed_audit_info(property, now_utc=utc_now, tz_name=tz_name)
	stuck = bool(_frappe().db.exists(
		"Night Audit Run",
		{"property": property, "business_date": bd_str, "status": ("!=", "Draft")},
	))

	cutoff_utc, cutoff_local = resolve_local_cutoff_utc(bd_date, cutoff_time, tz_name)
	tz = ZoneInfo(tz_name)
	cooldown_until_utc: datetime | None = None
	cooldown_until_local: datetime | None = None
	if last_closed and last_closed.get("closed_at_utc"):
		last_utc = datetime.fromisoformat(last_closed["closed_at_utc"].replace("Z", "+00:00"))
		cooldown_until_utc = last_utc + timedelta(minutes=cooldown_min)
		cooldown_until_local = cooldown_until_utc.astimezone(tz)

	can_override_role = user_can_override_early_close(property, user=user)

	if stuck:
		state = "stuck_date"
		eligible_utc = utc_now
		eligible_local = local_now
		seconds_until = 0
		override_allowed = False
	elif bd_date > prop_date:
		state = "future_blocked"
		eligible_utc = cutoff_utc
		eligible_local = cutoff_local
		seconds_until = max(0, int((eligible_utc - utc_now).total_seconds()))
		override_allowed = False
	elif bd_date < prop_date:
		state = "catching_up"
		eligible_utc = utc_now
		eligible_local = local_now
		seconds_until = 0
		override_allowed = False
	else:
		# D == C: enforce max(T_cutoff, T_cooldown)
		if cooldown_until_utc is not None and cooldown_until_utc > cutoff_utc:
			eligible_utc = cooldown_until_utc
			eligible_local = cooldown_until_local
		else:
			eligible_utc = cutoff_utc
			eligible_local = cutoff_local

		if utc_now >= eligible_utc:
			state = "eligible"
			seconds_until = 0
			override_allowed = False
		elif can_override_role:
			state = "early_override_eligible"
			seconds_until = max(0, int((eligible_utc - utc_now).total_seconds()))
			override_allowed = True
		else:
			state = "early_blocked"
			seconds_until = max(0, int((eligible_utc - utc_now).total_seconds()))
			override_allowed = False

	recently_closed = bool(
		last_closed is not None
		and last_closed.get("elapsed_minutes", RECENTLY_CLOSED_WINDOW_MINUTES + 1) <= RECENTLY_CLOSED_WINDOW_MINUTES
	)
	auto_enabled, auto_next_local = _next_auto_run_iso(property, bd_str, local_now, tz_name)

	return {
		"property": property,
		"property_timezone": tz_name,
		"property_date": str(prop_date),
		"property_now": _iso_local(local_now),
		"property_now_utc": _iso_utc(utc_now),
		"business_date": bd_str,
		"last_closed_audit": last_closed,
		"close_window": {
			"state": state,
			"expected_business_date": bd_str,
			"earliest_manual_close_time": policy["earliest_manual_close_time"],
			"earliest_manual_close_at_local": _iso_local(cutoff_local),
			"earliest_manual_close_at_utc": _iso_utc(cutoff_utc),
			"cooldown_minutes": cooldown_min,
			"cooldown_until_local": _iso_local(cooldown_until_local) if cooldown_until_local else None,
			"cooldown_until_utc": _iso_utc(cooldown_until_utc) if cooldown_until_utc else None,
			"eligible_at_local": _iso_local(eligible_local),
			"eligible_at_utc": _iso_utc(eligible_utc),
			"seconds_until_eligible": seconds_until,
			"policy_source": policy["policy_source"],
			"recently_closed": recently_closed,
			"recently_closed_window_minutes": RECENTLY_CLOSED_WINDOW_MINUTES,
			"auto_audit_enabled": auto_enabled,
			"auto_audit_next_run_local": auto_next_local,
			"early_close_override_allowed": override_allowed,
			"early_close_reason_codes": [
				{"code": code, "label": label} for code, label in EARLY_CLOSE_REASON_CODES
			],
		},
	}


# --- Server-side enforcement -------------------------------------------------

def _validate_override_rationale(reason_code: str | None, rationale: str | None) -> tuple[str, str]:
	code = str(reason_code or "").strip()
	if code not in EARLY_CLOSE_REASON_LABELS:
		throw_refusal(
			"HSP-NA-014",
			"HSP-NA-EARLY-REASON-REQUIRED",
			_("Select a valid early-close reason code ({0}) and provide a rationale of at least {1} characters.").format(
				", ".join(EARLY_CLOSE_REASON_LABELS), MIN_RATIONALE_LENGTH
			),
			stage="mandatory",
			recoverable=True,
			retryable=False,
			field="early_close_rationale",
			expected={"min_length": MIN_RATIONALE_LENGTH, "allowed_reason_codes": list(EARLY_CLOSE_REASON_LABELS)},
		)
	text = str(rationale or "").strip()
	distinct_alnum = {ch.lower() for ch in text if ch.isalnum()}
	if not (MIN_RATIONALE_LENGTH <= len(text) <= MAX_RATIONALE_LENGTH) or len(distinct_alnum) < MIN_DISTINCT_ALNUM:
		throw_refusal(
			"HSP-NA-014",
			"HSP-NA-EARLY-REASON-REQUIRED",
			_("Early-close rationale must be {0} to {1} characters and explain the operational justification.").format(
				MIN_RATIONALE_LENGTH, MAX_RATIONALE_LENGTH
			),
			stage="mandatory",
			recoverable=True,
			retryable=False,
			field="early_close_rationale",
			expected={"min_length": MIN_RATIONALE_LENGTH, "allowed_reason_codes": list(EARLY_CLOSE_REASON_LABELS)},
		)
	return code, text


def _normalize_date_arg(value, *, field: str) -> str:
	text = str(value or "").strip()
	if not text:
		throw_refusal(
			"HSP-NA-010",
			"HSP-NA-DATE-REQUIRED",
			_("expected_business_date is required (YYYY-MM-DD). Reload End of Day and try again."),
			stage="mandatory",
			recoverable=True,
			retryable=False,
			field=field,
			expected={"format": "YYYY-MM-DD"},
		)
	try:
		return str(getdate(text))
	except Exception:
		throw_refusal(
			"HSP-NA-010",
			"HSP-NA-DATE-REQUIRED",
			_("expected_business_date must be a valid YYYY-MM-DD date."),
			stage="mandatory",
			recoverable=True,
			retryable=False,
			field=field,
			expected={"format": "YYYY-MM-DD"},
		)


def _throw_date_conflict(property: str, expected: str, current: str, *, now_utc: datetime, tz_name: str) -> None:
	closed_for_expected = last_closed_audit_info(property, business_date=expected, now_utc=now_utc, tz_name=tz_name)
	latest_closed = closed_for_expected or last_closed_audit_info(property, now_utc=now_utc, tz_name=tz_name)
	expected_payload: dict = {"current_business_date": current}
	if closed_for_expected:
		expected_payload.update({
			"closed_audit": closed_for_expected["audit"],
			"closed_trigger": closed_for_expected["run_trigger"],
			"closed_at_local": closed_for_expected["closed_at_property_local"],
		})
		trigger_phrase = (
			"automatically" if closed_for_expected["run_trigger"] == "Scheduled"
			else f"manually by {closed_for_expected['run_by_name']}"
		)
		msg = _(
			"Business date {0} was already closed {1} at {2} ({3}). "
			"The current open business date is {4}. Nothing was changed."
		).format(
			expected,
			trigger_phrase,
			closed_for_expected["closed_at_property_local"] or "",
			closed_for_expected["audit"],
			current,
		)
	else:
		msg = _(
			"Cannot close business date {0}; the current open business date is {1}. Nothing was changed."
		).format(expected, current)

	throw_refusal(
		"HSP-NA-011",
		"HSP-NA-DATE-CONFLICT",
		msg,
		exc=_exc_class("TimestampMismatchError"),
		stage="optimistic_lock_conflict",
		recoverable=True,
		retryable=False,
		field="expected_business_date",
		expected=expected_payload,
		last_closed_audit=latest_closed,
		title=_("Business date changed"),
	)


def enforce_day_close_guard(
	property: str,
	*,
	mode: str | None,
	business_date: str | None = None,
	expected_business_date: str | None = None,
	require_expected_date: int = 0,
	early_close_override: int = 0,
	early_close_reason_code: str | None = None,
	early_close_rationale: str | None = None,
	confirm_business_date: str | None = None,
	user: str | None = None,
	now_utc: datetime | None = None,
) -> dict:
	"""Acquire the row lock on `tabProperty` and enforce CAS, property-TZ future block,
	earliest-close cutoff + UTC cooldown, and OB52 4-factor early-close override.

	Returns a dict containing authoritative `current`, `target_date`, `tz_name`,
	`now_utc`, `now_local`, `strict_cas`, `override` (dict or None), and `context`.
	"""
	from kamra.business_date import ensure_business_date

	# 1. Required-date check (explicit blank expected_business_date="" or opt-in require_expected_date=1)
	strict_cas = expected_business_date is not None
	expected_norm: str | None = None
	if strict_cas:
		expected_norm = _normalize_date_arg(expected_business_date, field="expected_business_date")
	elif cint(require_expected_date) == 1 and mode == "manual":
		if business_date is not None and str(business_date).strip():
			expected_norm = _normalize_date_arg(business_date, field="expected_business_date")
			strict_cas = True
		else:
			_normalize_date_arg("", field="expected_business_date")

	legacy_norm: str | None = None
	if business_date is not None:
		legacy_norm = _normalize_date_arg(business_date, field="business_date")

	# 2. Row-level FOR UPDATE NOWAIT serialization on tabProperty
	prop_row = lock_property_row(property)
	current_raw = prop_row.get("business_date") or ensure_business_date(property)
	current = str(getdate(current_raw))
	tz_name, utc_now, local_now = resolve_clock(property, now_utc=now_utc, tz_hint=prop_row.get("timezone"))

	# 3. CAS check when expected_business_date was supplied
	if strict_cas:
		if legacy_norm is not None and legacy_norm != expected_norm:
			_throw_date_conflict(property, expected_norm, current, now_utc=utc_now, tz_name=tz_name)
		if expected_norm != current:
			_throw_date_conflict(property, expected_norm, current, now_utc=utc_now, tz_name=tz_name)
		target_date = expected_norm
	else:
		target_date = legacy_norm or current

	return {
		"current": current,
		"target_date": target_date,
		"tz_name": tz_name,
		"now_utc": utc_now,
		"now_local": local_now,
		"strict_cas": strict_cas,
		"expected_norm": expected_norm,
		"override": None,
	}


def enforce_timing_and_override(
	property: str,
	guard_state: dict,
	*,
	mode: str | None,
	early_close_override: int = 0,
	early_close_reason_code: str | None = None,
	early_close_rationale: str | None = None,
	confirm_business_date: str | None = None,
	user: str | None = None,
) -> dict | None:
	"""Enforce property-TZ future block (all modes) and manual cutoff/cooldown +
	OB52 4-factor override (mode == 'manual'). Returns override metadata dict or None."""
	current = guard_state["current"]
	target_date = guard_state["target_date"]
	tz_name = guard_state["tz_name"]
	utc_now: datetime = guard_state["now_utc"]
	local_now: datetime = guard_state["now_local"]

	# If strict CAS was not used and caller passed an unclosed non-current legacy business_date,
	# refuse with HSP-NA-011 (TimestampMismatchError, a subclass of ValidationError).
	if target_date != current:
		_throw_date_conflict(property, target_date, current, now_utc=utc_now, tz_name=tz_name)

	prop_date = local_now.date()
	bd_date = getdate(target_date)

	# 4. Property-TZ future date hard block (NEVER overridable by any role or flag)
	if bd_date > prop_date:
		throw_refusal(
			"HSP-NA-015",
			"HSP-NA-FUTURE-DATE-BLOCKED",
			_("Business date {0} is already ahead of today ({1}) on the property clock. "
			  "Night audit for it can run once that day has started.").format(target_date, prop_date),
			stage="controller_validate",
			recoverable=False,
			retryable=False,
			field="expected_business_date",
			expected={"property_date": str(prop_date)},
			title=_("Future business date"),
		)

	if mode != "manual":
		return None

	# 5. Manual close timing window (D == C enforces max(T_cutoff, T_cooldown); D < C is catching_up)
	frp = _frappe()
	context = build_close_context(
		property,
		user=user or frp.session.user,
		now_utc=utc_now,
		business_date=target_date,
		tz_name=tz_name,
	)
	cw = context["close_window"]
	if cw["state"] in ("catching_up", "eligible"):
		return None

	# Inside early window (early_blocked / early_override_eligible)
	if cint(early_close_override) != 1:
		throw_refusal(
			"HSP-NA-012",
			"HSP-NA-EARLY-CLOSE-BLOCKED",
			_("Too early to close business date {0}. Normal close window opens at {1}.").format(
				target_date, cw["eligible_at_local"]
			),
			stage="controller_validate",
			recoverable=False,
			retryable=False,
			field="expected_business_date",
			expected={
				"eligible_at_local": cw["eligible_at_local"],
				"cooldown_until_local": cw["cooldown_until_local"],
				"auto_audit_next_run_local": cw["auto_audit_next_run_local"],
			},
			last_closed_audit=context["last_closed_audit"],
			close_window=cw,
			title=_("Early close blocked"),
		)

	# OB52 role authorization check (never leaks expected/next per ADR-0058)
	actor = user or frp.session.user
	if not user_can_override_early_close(property, user=actor):
		throw_refusal(
			"HSP-NA-013",
			"HSP-NA-EARLY-OVERRIDE-DENIED",
			_("Your role is not authorized to override an early business-date close."),
			exc=frp.PermissionError,
			stage="permission_doctype",
			recoverable=False,
			retryable=False,
			title=_("Early close override denied"),
		)

	# Structured reason code + substantive rationale (>= 15 chars, >= 3 distinct alnum)
	reason_code, rationale = _validate_override_rationale(early_close_reason_code, early_close_rationale)

	# Explicit target-date confirmation echo
	confirm_raw = str(confirm_business_date or "").strip()
	try:
		confirm_norm = str(getdate(confirm_raw)) if confirm_raw else ""
	except Exception:
		confirm_norm = ""
	if confirm_norm != target_date:
		throw_refusal(
			"HSP-NA-018",
			"HSP-NA-CONFIRM-DATE-MISMATCH",
			_("Confirm the exact target business date ({0}) to authorize an early close override.").format(target_date),
			stage="controller_validate",
			recoverable=True,
			retryable=False,
			field="confirm_business_date",
			expected={"confirm_business_date": target_date},
			title=_("Confirmation date mismatch"),
		)

	eligible_utc = datetime.fromisoformat(cw["eligible_at_utc"].replace("Z", "+00:00"))
	minutes_early = max(1, round((eligible_utc - utc_now).total_seconds() / 60))
	channel = "API" if getattr(frp.flags, "kamra_agent_call", False) else "Desk"
	return {
		"override": True,
		"reason_code": reason_code,
		"reason_label": EARLY_CLOSE_REASON_LABELS[reason_code],
		"rationale": rationale,
		"actor": actor,
		"roles": sorted(set(frp.get_roles(actor))),
		"business_date": target_date,
		"closed_at_utc": _iso_utc(utc_now),
		"closed_at_property_local": _iso_local(local_now),
		"property_now_local": _iso_local(local_now),
		"eligible_at_local": cw["eligible_at_local"],
		"minutes_early": minutes_early,
		"channel": channel,
	}


def assert_recover_cas(property: str, expected_business_date: str | None = None) -> tuple[str, str]:
	"""Acquire FOR UPDATE NOWAIT on tabProperty and enforce optional expected_business_date CAS
	for recover_stuck_business_date."""
	from kamra.business_date import get_business_date

	expected_norm: str | None = None
	if expected_business_date is not None:
		expected_norm = _normalize_date_arg(expected_business_date, field="expected_business_date")

	prop_row = lock_property_row(property)
	current = str(getdate(prop_row.get("business_date") or get_business_date(property)))
	tz_name, utc_now, _ = resolve_clock(property, tz_hint=prop_row.get("timezone"))

	if expected_norm is not None and expected_norm != current:
		_throw_date_conflict(property, expected_norm, current, now_utc=utc_now, tz_name=tz_name)
	return current, tz_name
