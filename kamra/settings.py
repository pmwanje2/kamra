"""Settings hub - one registry for everything a property configures.

Each module (Front Desk, Housekeeping, F&B, ...) owns a page of settings.
A setting lives in one of three stores:

  property  - a field on the Property doc (identity, policies, tax slabs)
  kv        - a Property Setting row, for knobs that used to be constants
              (HK SLA minutes, PIN lockout, banquet margins, ...)
  turnover  - the property's default Turnover Profile

Code reads a value with `get_setting(property, key)`; the UI reads the
schema with `settings_schema` and writes with `save_settings`, which
checks the module's editor roles, validates against the registry and
logs every change to the Activity log. Nothing else should write these.
"""

import json
import math
from dataclasses import dataclass, field

import frappe
from frappe import _

from kamra.approval_policy import GATES
from kamra.authz import ADMIN, assert_property_access, require_roles

MANAGER_APPROVAL_HINT = (
	"Off: staff who may do this act without a second person's PIN. A reason is still required, "
	"the action is logged as approved by property policy, and it appears in the Night Audit and "
	"the owner's exceptions. AI agents always need approval."
)

CACHE_KEY = "kamra_settings"
# write_kv saves the Property Setting document, so its events, a site's own
# Before Save rule and Version history see every settings write.
WRITE_KV_RUNS_DOCUMENT_EVENTS = True


@dataclass(frozen=True)
class S:
	key: str
	label: str
	type: str = "text"  # text|number|time|check|select|textarea|image|email
	default: object = None
	store: str = "kv"  # property|kv|turnover
	hint: str = ""
	options: tuple = ()
	options_source: str = ""  # countries|timezones - filled by the client
	min: float | None = None
	max: float | None = None
	unit: str = ""  # shown after a number input: min, %, days, x
	# the roles that may change this one setting (admins always may), when
	# it is narrower than its page's editors; None: the page's editors
	editors: tuple | None = None


@dataclass(frozen=True)
class Section:
	id: str
	title: str
	description: str
	settings: tuple


@dataclass(frozen=True)
class Module:
	id: str  # = the app slug in enabled_modules where one exists
	title: str
	description: str
	editors: tuple  # roles that may change it (admins always may)
	sections: tuple = ()
	group: str = "modules"  # organisation|modules
	toggle: bool = False  # can be switched off in enabled_modules
	related: tuple = field(default_factory=tuple)  # (label, route)


P = "property"
SLA_HINT = "Minutes from creation until the task counts as overdue."

MODULES: tuple[Module, ...] = (
	# --- organisation ------------------------------------------------------
	Module(
		"general", "Property", "Identity, location and contact details - printed on invoices and the GRC.",
		editors=("Hotel Admin",), group="organisation",
		sections=(
			Section("identity", "Identity", "", (
				S("property_name", "Property name", store=P),
				S("legal_name", "Legal name", store=P, hint="As registered - printed on invoices."),
				S("short_code", "Short code", store=P,
				  hint="2 to 6 letters or digits in allowance voucher numbers (ALW-SR-26-00001). Changing it starts a new voucher series. Invoice numbers keep their own series."),
				S("property_kind", "Property kind", "select", store=P, options=("Hotel", "Short Term Rental")),
				S("logo_url", "Logo", "image", store=P, hint="Square, 512px+ - PNG or SVG with transparency looks best."),
			)),
			Section("location", "Location & locale", "Country selects the tax and invoicing pack.", (
				S("country", "Country", "select", store=P, options_source="countries",
				  hint="Tax labels, ID types, payment methods and the guest phone code follow it."),
				S("currency", "Currency", store=P, hint="ISO code, e.g. SAR, AED, USD."),
				S("timezone", "Time zone", "select", store=P, options_source="timezones",
				  hint="Hotel local clock for the night audit and timestamps."),
				S("booking_language", "Default language", "select", "", P, options_source="languages",
				  hint="Guest page default language. Leave blank to follow the browser."),
				S("locale", "Number format (locale)", "select", "", P, options_source="locales",
				  hint="Number formatting locale, e.g. en-UG, en-GB, en-US. Leave blank to follow the country pack."),
				S("date_format", "Date format", "select", "",
				  options=("dd-mm-yyyy", "dd/mm/yyyy", "yyyy-mm-dd", "mm-dd-yyyy", "mm/dd/yyyy"),
				  hint="How dates appear on front-desk screens. Leave blank for the site default."),
				S("address_line", "Address", store=P),
				S("city", "City", store=P),
				S("state", "State / region", store=P),
				S("pincode", "Postal code", store=P),
			)),
			Section("contact", "Contact & registration", "", (
				S("phone", "Phone", store=P),
				S("email", "Email", "email", store=P),
				S("website", "Website", store=P),
				S("gstin", "Tax registration number", store=P, hint="GSTIN, VAT or TRN - printed on invoices."),
				S("invoice_footer", "Invoice footer", "textarea", store=P,
				  hint="Your own lines at the foot of every invoice - e.g. company registration, bank name and account details."),
			)),
		),
	),
	Module(
		"policies", "Stay policies", "Times, minimum stay and the money rules quoted at booking and enforced by cancel and the night audit.",
		editors=("Hotel Admin", "Revenue Manager"), group="organisation",
		sections=(
			Section("times", "Check-in & check-out", "", (
				S("checkin_time", "Check-in time", "time", "14:00", P),
				S("checkout_time", "Check-out time", "time", "11:00", P),
				S("early_checkin_fee_type", "Early Check-In Fee Policy", "select", "Disabled", P,
				  options=("Disabled", "Fixed", "Percentage")),
				S("early_checkin_cutoff", "Early Check-In Window Start", "time", "", P),
				S("early_checkin_fee_value", "Early Check-In Fee Value", "number", 0, P, min=0),
				S("early_checkin_waiver_approval", "Require Early Check-In Waiver Approval", "check", 0, P),
				S("complimentary_upgrade_approval", "Require Complimentary Upgrade Approval", "check", 0, P),
				S("checkin_room_readiness", "Room readiness at check-in", "select", "Warn only", P,
				  options=("Warn only", "Require ready"),
				  hint="Warn only: desk sees the room's housekeeping status and can proceed. "
				       "Require ready: room must be Clean or Inspected (Inspected when inspection is enabled), "
				       "or a supervisor approves handing it over with their PIN and a reason. AI agents cannot override."),
				S("late_checkout_fee_mode", "Late check-out fee", "select", "None", P,
				  options=("None", "Fixed", "Percent of Night"),
				  hint="The Late check-out step starts on this fee. Percent of Night is a % of the last room night."),
				S("late_checkout_fee_value", "Late check-out fee value", "number", 0, P, min=0,
				  hint="An amount for Fixed, a % for Percent of Night."),
				S("minimum_nights", "Minimum stay", "number", 1, P, min=1, max=60, unit="nights"),
			)),
			Section("cancellation", "Cancellation & no-show", "", (
				S("free_cancel_days", "Free cancellation until", "number", 1, P, min=0, max=365, unit="days before",
				  hint="Cancellations earlier than this are always free."),
				S("cancellation_fee", "Late cancellation fee", "select", "First Night", P, options=("None", "First Night", "Full Stay")),
				S("no_show_charge", "No-show charge", "select", "First Night", P, options=("None", "First Night", "Full Stay"),
				  hint="Posted automatically by the night audit."),
				S("early_departure_fee", "Early departure charge", "select", "All Nights",
				  options=("None", "One Night", "All Nights"),
				  hint="A guest checking out before the booked date: the stay is shortened and the unused "
				       "nights are charged at none, one or all of them. Finance or a Hotel Admin can "
				       "change it for one stay, with a reason."),
				S("day_use_overstay", "Day-use overstay", "select", "Next hour",
				  options=("Next hour", "Next block", "Full day"),
				  hint="When a day-use guest stays past the planned checkout time: bill the next hour, "
				       "the next block on a block plan, or switch to a full daily rate."),
			)),
			Section("deposits", "Deposits", "", (
				S("deposit_pct", "Deposit expected at booking", "number", 0, P, min=0, max=100, unit="%"),
				S("security_deposit_amount", "Security deposit", "number", 0, P, min=0),
			)),
			Section("rate_changes", "Rate changes in house",
			        "Nights already charged to the folio are never re-priced in place.", (
				S("charged_night_rate_change", "When a stay's rate changes after nights are charged", "select",
				  "Keep charged nights",
				  options=("Keep charged nights", "Credit the difference", "Correct back-dated rates", "Post the difference today"),
				  hint="Keep charged nights: charged nights keep their rate, only the nights still to come take "
				       "the new one; give any difference back as an allowance. Credit the difference: when the "
				       "new rate is lower, {product} posts a credit for each charged night, dated today. Correct "
				       "back-dated rates: as Keep, plus Finance or a Hotel Admin can correct charged nights to "
				       "the current rate with a reason and their PIN; each night is reversed and posted again. "
				       "Post the difference today: Change rate posts the signed difference on today's business date."),
				S("extension_rate_policy", "When a desk-agreed stay is extended", "select",
				  "Carry agreed price",
				  options=("Carry agreed price", "Current rate"),
				  hint="Carry agreed price: added nights keep the agreed nightly price (never above the published rate) "
				       "and are checked against the front desk's discount limit; a deeper cut needs a manager's PIN. "
				       "Current rate: added nights bill at the current published tariff and are shown for confirmation."),
			)),
		),
	),
	Module(
		"privacy", "Privacy & data", "How long guest data is kept and who guests contact about it.",
		editors=("Hotel Admin",), group="organisation",
		sections=(
			Section("retention", "Retention", "", (
				S("id_retention", "Guest ID retention", "select", "Verify & Discard", P, options=("Store", "Verify & Discard"),
				  hint="Verify & Discard masks ID numbers to the last 4 digits and deletes ID photos at checkout."),
				S("guest_retention_months", "Erase guest data after", "number", 36, P, min=0, unit="months",
				  hint="Guests with no stay for this long are erased; bills stay for the books. 0 keeps them."),
				S("message_retention_days", "Clear message text after", "number", 90, P, min=0, unit="days",
				  hint="WhatsApp and AI chat text is cleared nightly; who, when and delivery status stay. 0 keeps them."),
			)),
			Section("contact", "Grievance contact", "", (
				S("privacy_contact", "Privacy contact", store=P,
				  hint="Email or phone for access, correction or erasure requests - shown on booking and check-in pages."),
			)),
		),
	),
	# --- modules -----------------------------------------------------------
	Module(
		"front-desk", "Front Desk", "Arrivals, holds, no-shows and the day view.",
		editors=("Hotel Admin",),
		related=(("Rooms", "/rooms"), ("Room types", "/room-types")),
		sections=(
			Section("arrivals", "Arrivals", "Getting guests checked in before they reach the desk.", (
				S("auto_send_checkin_links", "Send pre-check-in links automatically", "check", 0, P,
				  hint="Guests arriving soon get their online check-in link each morning."),
				S("prearrival_horizon_days", "Send links this far ahead", "number", 2, min=1, max=14, unit="days"),
				S("require_precheckin_for_access", "Require pre-check-in before access details", "check", 0, P),
				S("access_instructions", "Access instructions", "textarea", store=P,
				  hint="Door codes, parking, Wi-Fi. Released only after payment, deposit and (if set) pre-check-in."),
			)),
			Section("door_locks", "Door locks", "How room keys are issued at check-in and cancelled at check-out.", (
				S("door_lock_adapter", "Door lock system", "select", "manual",
				  options=("manual", "simulator", "fias_edge", "webhook_bridge"),
				  hint="Manual: staff encode key cards at the lock's own encoder. Lock vendor "
				       "connectors plug in here (see the integrations docs)."),

				S("door_lock_endpoint", "HTTPS bridge endpoint"),
				S("door_lock_encoder", "Encoder ID"),
				S("door_lock_secret", "Bridge authorization secret", "password", "", P),
			)),
			Section("guest_info", "Guest info at check-in",
			        "Shown to the desk in the check-in steps, to tell the guest, print or send on WhatsApp.", (
				S("guest_wifi_name", "Wi-Fi name"),
				S("guest_wifi_password", "Wi-Fi password",
				  hint="Shown to the desk and given to guests. Never written to the activity log."),
				S("breakfast_hours", "Breakfast times", hint="For example: 7:00 to 10:30, ground floor restaurant."),
				S("emergency_number", "Emergency number", hint="Reception or duty manager, day and night."),
				S("guest_info_note", "Anything else for guests", "textarea",
				  hint="Pool hours, parking, quiet hours. Keep it short."),
			)),
			Section("guest_alerts", "Guest alerts", "Messages the guest gets on WhatsApp during the stay.", (
				S("room_charge_whatsapp", "WhatsApp the guest when a charge is posted to the room", "check", 0,
				  hint="Restaurant, laundry, minibar and desk charges, with the running balance. Needs the "
				       "room charge template on the WhatsApp connection. At most one message per bill "
				       "every 10 minutes; room nights and company bills never send one."),
			)),
			Section("room_at_booking", "Room at booking",
			        "Whether a new reservation takes a specific room straight away.", (
				S("assign_room_on_booking", "Allow assigning room while making the reservation", "check", 1,
				  hint="On: a room is assigned when the reservation is made. Off: the reservation holds a "
				       "room type only, and the room is chosen at check-in. Walk-ins keep their room. "
				       "Availability still counts the stay against the room type."),
			)),
			Section("pricing", "Pricing", "", (
				S("rate_plan_required", "Require a rate plan on every booking", "check", 0,
				  hint="When enabled, new reservations and walk-ins must use a rate plan. When disabled, staff can choose the standard rate if the property still uses it."),
			)),
			Section("holds", "Holds & selling", "", (
				S("hold_minutes", "Hold unconfirmed bookings for", "number", 120, P, min=5, max=10080, unit="min"),
				S("confirm_hold_on_advance", "Confirm held bookings on advance payment", "check", 1, P,
				  hint="On: taking an advance payment moves a Held booking to Confirmed. Off: the stay stays "
				       "Held until the desk confirms it. Pending Payment bookings always confirm on payment."),
				S("hold_release_fee_policy", "Fee when releasing a hold", "select", "No fee", P,
				  options=("No fee", "Apply cancellation policy"),
				  hint="No fee: releasing a Held or Pending Payment booking is free. Apply cancellation policy: "
				       "uses the property's cancellation window and fee."),
				S("sell_message", "Sell message", "textarea", store=P,
				  hint="Shown in the booking dialog and used by the AI agent as its upsell prompt."),
			)),
			Section("noshow", "Night audit & no-shows",
			        "When the night audit turns an arrival that never came into a No Show, and who pays for it. "
			        "The fee itself is the no-show charge under Stay policies.", (
				S("no_show_timing", "Mark no-shows", "select", "At audit for arrival date", P,
				  options=("At audit for arrival date", "One day later"),
				  hint="At audit for arrival date: the audit closing the arrival date marks it. "
				       "One day later: the arrival stays Due In until the next day's audit."),
				S("protect_late_arrivals", "Hold late arrivals until the next audit", "check", 1, P,
				  hint="An arrival due on the day being closed stays Due In if it is flagged Late arrival, "
				       "or its ETA is later than the moment the audit runs (property time; an ETA before "
				       "06:00 means after midnight). The next audit marks it a no-show if it still has not arrived."),
				S("waive_no_show_fee_for_ota", "No no-show fee on OTA bookings", "check", 1, P,
				  hint="Bookings from an OTA or channel are still marked No Show, but no fee is posted - "
				       "the OTA charges the guest under its own policy."),
				S("no_show_credit_default", "When a no-show paid more than the fee", "select", "Refund", P,
				  options=("Refund", "Keep as forfeited deposit"),
				  hint="What the desk is offered first for the rest of the advance after a no-show. "
				       "The desk still picks and gives a reason; the audit pack lists no-shows left in credit."),
				S("non_guaranteed_release_time", "Release non-guaranteed arrivals at", "time", None, P,
				  hint="Leave blank to never release. At this time, today's arrivals with no advance, "
				       "payment or deposit on the folio, and that are not an OTA or company booking, "
				       "are cancelled with no fee and the room goes back on sale. Late arrivals and "
				       "bookings made after this time are kept."),
			)),
			Section("nightaudit", "Automatic night audit",
			        "When the scheduler closes the business date. It runs on the property's "
			        "time zone (Property settings) and closes one day per run.", (
				S("night_audit_auto", "Run the night audit automatically", "check", 1,
				  hint="Off: the scheduler never closes this property; staff close the day "
				       "from End of Day."),
				S("night_audit_time", "Run at", "time", "03:00",
				  hint="Property local time. Checked every 15 minutes, so the audit starts "
				       "within 15 minutes of this time."),
				S("default_audit_print_orientation", "Default audit pack print orientation", "select", "landscape",
				  options=("landscape", "auto", "portrait"),
				  hint="Page orientation used when printing or downloading Night Audit PDFs. "
				       "Staff can still switch orientation per report."),
				S("night_audit_grace_minutes", "Wait after that time", "number", 0,
				  min=0, max=120, unit="min",
				  hint="Extra delay, for a bar or restaurant still posting after the set time."),
				S("night_audit_catch_up_days", "Catch up at most", "number", 3,
				  min=1, max=7, unit="days",
				  hint="How many missed business dates the automatic night audit closes on "
				       "its own. Beyond this, close the open days from End of Day."),
				S("na_earliest_manual_close_time", "Earliest manual close time", "time", "22:00",
				  hint="Property local time when today's business date enters its normal manual close "
				       "window (18:00 to 23:59). Past/missed dates can always be closed immediately."),
				S("na_post_close_cooldown_minutes", "Post-close cooldown", "number", 120,
				  min=30, max=720, unit="min",
				  hint="Minimum wait after closing the previous day before today's newly opened "
				       "business date can be closed normally."),
				S("na_early_close_override_roles", "Roles allowed for early-close override", "select",
				  "Finance & Hotel Admin",
				  options=("Finance & Hotel Admin", "Hotel Admin only", "System Manager only"),
				  hint="Front Desk and Night Auditor can never override an early close. Every override "
				       "requires a reason code, rationale, date confirmation, and alerts leadership."),
			)),
			Section("auditchecks", "Night audit checklist",
			        "Checks run before the night audit closes the day (Finance → End of Day). "
			        "A blocking check stops a manual run until it is resolved or a supervisor "
			        "acknowledges it with a reason; a warning is listed in the audit pack only.", (
				S("na_block_open_tills", "Open tills block the audit", "check", 1,
				  hint="Cashier sessions not yet closed (cash counted) for the business date. "
				       "Off: listed as a warning."),
				S("na_block_open_pos", "Open restaurant bills block the audit", "check", 1,
				  hint="POS bills still open, or served and neither paid nor posted to a room. "
				       "Off: listed as a warning."),
				S("na_block_departures", "Departures still in house block the audit", "check", 1,
				  hint="Guests due out on the business date who are still Checked In: check them "
				       "out or extend the stay. Off: listed as a warning."),
				S("na_block_charges_outside_stay", "Billed nights outside the stay block the audit", "check", 1,
				  hint="Standing auto-posted night charges whose service date falls outside the "
				       "reservation's stay dates. Off: listed as a warning."),
				S("na_auto_extend", "Extend unchecked-out departures one night", "check", 0,
				  hint="On: a guest still Checked In past their departure date is extended by one "
				       "night when the audit runs, and that night is posted like any other. A stay "
				       "that can't be extended (the room is booked) stays on the checklist."),
				S("na_high_balance_threshold", "Flag in-house folios owing more than", "number", None,
				  min=0, hint="0 turns the high-balance check off."),
				S("na_rate_variance_tolerance", "Rate variance tolerance", "number", 1.0,
				  min=0, max=100000,
				  hint="A room night posted more than this away from the booked (locked) "
				       "nightly rate is listed as a rate variance."),
				S("allow_na_gl_variance_override", "Allow accounting GL variance overrides", "check", 0,
				  hint="Finance or Hotel Admin can acknowledge a verified accounting GL variance with a reason."),
				S("front_desk_may_close_day", "Allow Front Desk to close the day", "check", 1, P,
				  hint="On: Front Desk can close the business date from End of Day. "
				       "Off: closing the day needs a Night Auditor, Finance, Accounts Manager or Hotel Admin."),
				S("na_auto_audit_with_blockers", "Scheduled audit when checks block", "select",
				  "Run and report exceptions",
				  options=("Run and report exceptions", "Hold and alert"),
				  hint="Run and report exceptions: the date always rolls; open items go in the "
				       "audit pack as exceptions. Hold and alert: the business date is not "
				       "rolled and Hotel Admin and Finance are alerted."),
			)),
			Section("dayview", "Hourly view", "The time window on the day-use / hourly tape.", (
				S("hourly_view_start", "Day starts", "time", "06:00", P),
				S("hourly_view_end", "Day ends", "time", "23:00", P),
			)),
		),
	),
	Module(
		"housekeeping", "Housekeeping", "Task deadlines, room turnover and laundry pricing.",
		editors=("Hotel Admin", "Housekeeping Supervisor"), toggle=True,
		related=(("Laundry orders", "/laundry"), ("Room board", "/housekeeping-board")),
		sections=(
			Section("sla", "Task deadlines", "How long a housekeeping task may stay open before it is overdue and escalates.", (
				S("hk_sla_urgent", "Urgent", "number", 20, min=1, max=1440, unit="min", hint=SLA_HINT),
				S("hk_sla_high", "High", "number", 45, min=1, max=1440, unit="min"),
				S("hk_sla_medium", "Medium", "number", 90, min=1, max=1440, unit="min"),
				S("hk_sla_low", "Low", "number", 180, min=1, max=2880, unit="min"),
			)),
			# Only knobs that code acts on live here. Clean duration, the
			# sellable buffer and same-day turns are fields on the Turnover
			# Profile, but nothing reads them yet - showing them would promise
			# behaviour that doesn't exist.
			Section("turnover", "Room turnover", "Inspection after checkout cleans.", (
				S("requires_inspection", "Inspect after every checkout clean", "check", 0, "turnover",
				  hint="When a checkout clean is done, a supervisor inspection task is created. "
				       "Passing it marks the room Ready."),
				S("inspect_duration_minutes", "Inspection takes", "number", 30, "turnover", min=5, max=480, unit="min",
				  hint="The inspection task is due this long after the clean is done."),
			)),
			Section("laundry", "Laundry", "", (
				S("laundry_express_multiplier", "Express price", "number", 1.5, min=1, max=5, unit="x regular",
				  hint="Used when a rate card line leaves its express price blank."),
			)),
		),
	),
	Module(
		"operations", "Operations", "Guest request deadlines.",
		editors=("Hotel Admin",), toggle=True,
		related=(("Channels", "/channels"), ("SLA report", "/ops-sla")),
		sections=(
			Section("sla", "Guest request deadlines", "How long a guest request may stay open before it is overdue.", (
				S("ticket_sla_urgent", "Urgent", "number", 15, min=1, max=1440, unit="min"),
				S("ticket_sla_high", "High", "number", 30, min=1, max=1440, unit="min"),
				S("ticket_sla_medium", "Medium", "number", 60, min=1, max=1440, unit="min"),
				S("ticket_sla_low", "Low", "number", 240, min=1, max=2880, unit="min"),
			)),
		),
	),
	Module(
		"fnb", "F&B", "Restaurant outlets, the menu and table reservations.",
		editors=("Hotel Admin", "Finance", "F&B Manager"), toggle=True,
		related=(("Outlets", "/outlets"), ("Menu", "/menu-items"), ("Ingredients", "/ingredients"),
		         ("Kitchen inventory", "/inventory"),
		         ("Kitchen display", "/kitchen"), ("Printers", "/printers")),
		sections=(
			Section("kot", "Kitchen orders (KOT)", "What happens when a captain sends an order to the kitchen.", (
				S("pos_auto_kot", "Auto-accept and print KOT", "check", 0,
				  hint="On: sending an order prints the KOT and shows it on the kitchen display as "
				       "started, so nobody presses Start. Off: the kitchen presses Start and each till "
				       "chooses whether to print. An outlet can override this on its own record."),
				S("pos_print_void_slips", "Print void slips in the kitchen", "check", 1,
				  hint="A line voided or an order cancelled after its KOT was sent prints a VOID "
				       "slip on the kitchen printer that had it, so the cook stops."),
				S("pos_unfired_alert_min", "Flag a bill not sent to the kitchen after", "number", 15,
				  min=1, max=240, unit="min",
				  hint="A bill with items that nobody sent to the kitchen turns red on the till "
				       "after this long, so a forgotten order gets sent or cancelled."),
			)),
			Section("tables", "Table reservations", "Which bookings show against a table on the POS floor.", (
				S("pos_reservation_before_min", "Show a reservation from", "number", 60, min=0, max=480, unit="min before"),
				S("pos_reservation_after_min", "Keep showing it until", "number", 240, min=0, max=720, unit="min after"),
			)),
			Section("external_pos", "External POS", "A third-party POS posting room charges through the POS interface.", (
				S("pos_room_charge_limit", "Largest room charge from an external POS", "number", 0, min=0,
				  hint="One ticket above this is refused - settle it at the outlet. 0 means no limit."),
				S("pos_room_charge_credit_check", "Room-charge credit check", "select", "Off",
				  options=("Off", "Warn", "Block", "Manager Override"),
				  hint="Check available credit after the folio balance and unposted room nights."),
				S("pos_room_charge_allowance", "Payment-method allowance", "number", 0, min=0,
				  hint="Property currency. Available credit uses the greater of this allowance and held security."),
			)),
			Section("menu_masters", "Menu master lists",
			        "Labels used when adding a dish. Edit here once; every New Menu form and the kitchen use them.", (
				S("menu_allergen_tags", "Allergens & dietary tags", "textarea",
				  "Egg\nDairy\nNuts\nPeanuts\nGluten\nSoy\nShellfish\nFish\nSesame\nSulphites",
				  hint="One per line. Shown as chips on each menu item (Egg, Nuts, …). Matched against the guest's allergy note on the kitchen display."),
				S("menu_prep_stations", "Prep stations", "textarea",
				  "Kitchen\nTandoor\nGrill\nFryer\nBar",
				  hint="One per line. Which KOT a dish prints to, and how the kitchen display groups tickets."),
				S("menu_courses", "Courses", "textarea",
				  "Starter\nMain\nDessert\nDrink",
				  hint="One per line. Serving order on the kitchen display (starters before mains)."),
				S("menu_categories", "Menu categories", "textarea",
				  "Starters\nMains\nBreads\nRice\nDesserts\nBeverages\nBar",
				  hint="One per line. Suggestions when typing a category on a menu item - free text still allowed."),
			)),
		),
	),
	Module(
		"events", "Banquets & Groups", "Quotation margins, payment milestones and follow-ups for functions.",
		editors=("Hotel Admin", "Revenue Manager"), toggle=True,
		related=(("Halls & venues", "/venues"), ("Menus & services", "/banquet-catalogue")),
		sections=(
			Section("margins", "Quotation margins", "Function quotes are checked against these before they go out.", (
				S("banquet_target_margin", "Target margin", "number", 40, min=0, max=95, unit="%"),
				S("banquet_floor_margin", "Floor margin", "number", 25, min=0, max=95, unit="%",
				  hint="Quotes below this are flagged for approval."),
			)),
			Section("payments", "Default payment milestones", "Applied to a new function; each can be changed on the function.", (
				S("banquet_advance_pct", "Advance at confirmation", "number", 25, min=0, max=100, unit="%"),
				S("banquet_interim_pct", "Interim payment", "number", 50, min=0, max=100, unit="%"),
				S("banquet_interim_days", "Interim due", "number", 15, min=0, max=365, unit="days before"),
			)),
			Section("followup", "Sales follow-up", "", (
				S("banquet_follow_up_days", "Follow up an enquiry after", "number", 2, min=0, max=60, unit="days"),
			)),
			Section("billing", "Billing", "How function line types map to folio transaction codes.", (
				S("banquet_default_transaction_code", "Default banquet revenue code", "text", None,
				  hint="Optional fallback Revenue Transaction Code for unmapped function line types. Leave blank to require an explicit Banquet Revenue Mapping."),
			)),
		),
	),
	Module(
		"revenue", "Revenue", "How far the house may oversell, plus demand pricing.",
		editors=("Hotel Admin", "Revenue Manager"), toggle=True,
		related=(("Rate plans", "/rate-plans"), ("Seasons", "/seasons"), ("Guardrails", "/guardrails")),
		sections=(
			Section("inventory", "Overbooking", "", (
				S("house_overbooking_limit", "House overbooking limit", "number", 0, P, min=0),
				S("overbooking_protection", "Overbooking protection", "check", 1, P),
				S("overbooking_pct", "Overbooking allowance", "number", 0, P, min=0, max=50, unit="%",
				  hint="Default room-type allowance within the house limit. A dated sell limit overrides it."),
			)),
			# OPERA's rate code Complimentary and House Use flags; read by
			# kamra.room_statistics (every report) and the booking's sign-off
			Section("rate_categories", "Complimentary and house use",
			        "Each rate plan has a category. A category can be left out of ADR, RevPAR or "
			        "occupancy, and a booking on it can need a manager's sign-off.", (
				# the configuration privilege's only, not the page's editors nor
				# the approvers (kamra.room_statistics.can_configure)
				S("rate_categories", "Rate categories", "textarea",
				  "Standard\nComplimentary: sign-off, no ADR\nHouse Use: sign-off, no ADR", editors=(),
				  hint="One category per line. Flags: sign-off, no ADR, no RevPAR, no occupancy, employee. The first category is the default. Employee rates require an active employee and supervisor approval."),
				S("rate_category_approvers", "Who signs them off", "textarea", "Hotel Admin\nFinance",
				  editors=(),
				  hint="One role a line. A user with one of these roles and a cashier PIN signs off a "
				       "booking on a category that needs it, never their own. AI agents can't."),
			)),
		),
	),
	Module(
		"finance", "Finance", "Room tax, fees, company credit and cashier controls.",
		editors=("Hotel Admin", "Finance"), toggle=True,
		related=(("Currency desk", "/cashier/fx"), ("Ledgers", "/ledgers"),
		         ("Transaction codes", "/transaction-codes"), ("Reason codes", "/reason-codes")),
		sections=(
			Section("tax", "Room tax", "Tax on the room rate. Outlet and service rates come from the country pack.", (
				S("gst_mode", "Tax mode", "select", None, P, options=("Slab", "Fixed"),
				  hint="Slab: the rate switches at the threshold per night."),
				S("gst_slab_threshold", "Slab threshold per night", "number", None, P, min=0),
				S("gst_rate_low", "Rate below threshold", "number", None, P, min=0, max=100, unit="%"),
				S("gst_rate_high", "Rate above threshold", "number", None, P, min=0, max=100, unit="%"),
				S("rates_include_tax", "Displayed rates include tax", "check", 0, P),
			)),
			Section("fees", "Fees & levies", "", (
				S("room_levy_label", "Room levy name", store=P, hint="Municipality fee, city or tourism tax."),
				S("room_levy_percent", "Room levy", "number", 0, P, min=0, max=100, unit="%"),
				S("room_levy_per_night", "Room levy per night", "number", 0, P, min=0,
				  hint="A fixed amount per occupied room per night (a local hotel tax). Adds to the %."),
				S("room_levy_taxable", "Tax applies to the levy", "check", 1, P),
				S("room_levy_inclusive", "Room levy included in tariff", "check", 0, P,
				  hint="Deduct the levy from the quoted room tariff. When cleared, add it to the tariff."),
				S("cleaning_fee", "Cleaning fee per stay", "number", 0, P, min=0),
				S("cleaning_fee_taxable", "Cleaning fee is taxable", "check", 1, P),
				S("pets_allowed", "Pets allowed", "check", 0, P,
				  hint="Shows a Pets count on the booking pages and the desk booking form."),
				S("sells_alcohol", "Sells alcohol", "check", 1,
				  hint="Off for a dry property: every alcohol field, tick box and label is hidden, in "
				       "every language. Nothing posted before changes."),
				S("pet_charge", "Pet charge", "number", 0, P, min=0,
				  hint="Per pet, taxed at the room's rate. 0 lets pets stay free."),
				S("pet_charge_basis", "Pet charge applies", "select", "Per stay", P,
				  options=("Per stay", "Per night")),
			)),
			Section("reference_currency", "Foreign-currency contracts",
			        "How a bill shows a stay priced in a foreign-currency contract beside the home amounts.", (
				S("reference_currency_calculation", "Reference currency on bills", "select", "ACTUAL", P,
				  options=("ACTUAL", "CURRENT"),
				  hint="ACTUAL: each charge and payment at the exchange rate of the day it was priced or "
				       "posted. CURRENT: the whole bill at today's published rate."),
			)),
			Section("corporate", "Corporate billing",
			        "Who pays what on a credit company's stay when that company has no billing rules of its own. "
			        "A company's own rules always win.", (
				S("default_company_billing", "When a credit company has no billing rules", "select",
				  "Room and F&B", P,
				  options=("Room and F&B", "Room only", "Everything",
				           "Nothing (guest pays unless rules say so)"),
				  hint="Room covers the room night, its meal plan, levies, early check-in / late checkout and the "
				       "cleaning fee. Laundry, minibar, spa and misc extras stay with the guest unless "
				       "'Everything' is chosen."),
				S("folio_windows", "Folio windows", "number", 8, min=1, max=8,
				  hint="How many separate bills a stay or a group's master bill can have, each with its "
				       "own payer and invoice. Window 1 is the guest's and takes every charge that is not "
				       "routed elsewhere."),
				S("beverage_transaction_code", "Default beverage transaction code", "text", "2010",
				  hint="Transaction code used for alcoholic beverage postings from POS, banquets and the "
				       "desk when an item or outlet has no code of its own."),
			)),
			Section("credit", "Company credit",
			        "Payment terms and credit control for companies billed on the city ledger. "
			        "The check runs when a stay is booked on company billing and when a bill moves to the "
			        "city ledger at check-out. Set each company's credit limit and credit days on its "
			        "corporate account.", (
				S("default_credit_days", "Default payment terms", "number", 30, min=0, max=365, unit="days",
				  hint="Days after the invoice date a company bill is due, for companies set to use the property "
				       "default (the default for every company). 0 means due on the invoice date."),
				S("credit_control", "Credit control", "select", "Warn", options=("Off", "Warn", "Block"),
				  hint="Checks the credit limit and overdue bills. Warn: the desk sees a warning and can go "
				       "ahead. Block: refused unless Finance or a Hotel Admin overrides it with a reason, "
				       "which is logged. AI agents can never override."),
				S("credit_overdue_grace_days", "Overdue grace period", "number", 0, min=0, max=365, unit="days",
				  hint="A bill counts against the company only once it is this many days past its due date."),
				S("credit_reminders", "Email payment reminders", "check", 0,
				  hint="Each morning, email a company's billing contact 3 days before a bill is due, on the "
				       "due date and 15 days after, with its statement attached. Each reminder goes once per "
				       "bill, and Finance gets a notice of what was sent."),
				S("city_ledger_payment_pin", "Ask for a PIN on every company payment", "check", 0,
				  hint="On: the person recording a company payment confirms it with their own cashier PIN. "
				       "A payment an AI agent records always waits for a Finance user to confirm it with "
				       "their PIN, whatever this is set to."),
			)),
			Section("cashier", "Cashier controls", "", (
				S("print_receipt_after_payment", "Print receipt after payment", "select", "ask", options=("ask", "always", "never")),
				S("receipt_paper", "Receipt paper", "select", "a4", options=("a4", "80mm")),
				S("receipt_reprint_reason_required", "Require a receipt reprint reason", "check", 0),
				S("use_cashier_tills", "Take money through cashier tills", "check", 1,
				  hint="On: staff open their till (with an opening float) before taking or giving back "
				       "money, and close it with a cash count. Off, for a small place with no cash drawer: "
				       "payments and refunds are recorded without a till."),
				S("require_cashier_pin", "Require cashier PIN on money actions", "check", 0, P,
				  hint="Payments, invoices, allowances and settlements re-confirm who is acting. Agents are exempt."),
				S("pin_max_attempts", "Lock a PIN after", "number", 5, min=3, max=5, unit="wrong tries"),
				S("pin_lock_minutes", "Lock for / stay unlocked for", "number", 15, min=1, max=240, unit="min"),
				S("fx_difference_amount", "Maximum exchange difference amount", "number", 0.0, min=0, editors=("Finance", "Hotel Admin")),
				S("fx_difference_pct", "Maximum exchange difference", "number", 0.0, min=0, max=100, unit="%", editors=("Finance", "Hotel Admin")),
				S("settlement_difference_amount", "Maximum payment difference amount", "number", 0.0, min=0, editors=("Finance", "Hotel Admin")),
				S("settlement_difference_pct", "Maximum payment difference percentage", "number", 0.0, min=0, max=100, unit="%", editors=("Finance", "Hotel Admin")),
				S("settlement_difference_gain_amount", "Maximum payment difference gain amount", "number", None, min=0, editors=("Finance", "Hotel Admin"),
				  hint="Over-payment limit in property currency. Leave blank to use the symmetric payment difference amount."),
				S("settlement_difference_gain_pct", "Maximum payment difference gain percentage", "number", None, min=0, max=100, unit="%", editors=("Finance", "Hotel Admin"),
				  hint="Over-payment limit as a percentage of payments. Leave blank to use the symmetric payment difference percentage."),
				S("settlement_difference_loss_amount", "Maximum payment difference loss amount", "number", None, min=0, editors=("Finance", "Hotel Admin"),
				  hint="Under-payment limit in property currency. Leave blank to use the symmetric payment difference amount."),
				S("settlement_difference_loss_pct", "Maximum payment difference loss percentage", "number", None, min=0, max=100, unit="%", editors=("Finance", "Hotel Admin"),
				  hint="Under-payment limit as a percentage of payments. Leave blank to use the symmetric payment difference percentage."),
				S("settlement_difference_limits_by_role", "Payment difference limits by role", "textarea", "", editors=("Finance", "Hotel Admin"),
				  hint="Optional role ceilings for payment differences, one role per line (for example Front Desk: 500, 0.5% or Night Auditor: loss=1500/1%, gain=1000/1%) or JSON. When set, the lower of the user's role limit, customer group limit, and property limit applies; unlisted roles fail closed to 0."),
				S("settlement_difference_customer_limits", "Payment difference limits by customer group", "textarea", "", editors=("Finance", "Hotel Admin"),
				  hint="Optional customer or group limits (for example Company, Travel Agent, VIP, or a corporate account name), one per line or JSON. When set, the lower of customer, role, and property limits applies."),
				S("auto_clear_fx_difference_at_checkout", "Automatically clear exchange differences at checkout", "check", 0, editors=("Finance",)),
				S("checkout_with_pending_refund", "Allow checkout with a pending refund", "check", 0),
				S("pending_refund_sla_hours", "Pending refund SLA (hours)", "number", 48, min=1),
				S("max_cash_refund", "Cash refund limit for new cashiers", "number", None, min=0),
				S("till_variance_tolerance", "Till variance that needs a manager", "number", 0, min=0,
				  hint="A till closed over or short by more than this is flagged for a manager to review. 0 turns the check off."),
				S("restriction_override_roles", "Override stay restriction", "textarea", "Revenue Manager\nHotel Admin",
				  editors=("Hotel Admin",), hint="One role per line. These roles may authorize a restricted stay at this property."),
				S("allowance_approval", "Allowances need a manager's approval", "select", "Off",
				  options=("Off", "Hotel Admin", "Hotel Admin or Finance"),
				  hint="Who approves an allowance the desk asks for. Until approved it stays off the bill. "
				       "A manager approves on the spot with their PIN, or later from Allowances to approve. "
				       "AI agents can ask, never approve."),
				S("allowance_approval_above", "Only allowances above", "number", 0, min=0,
				  hint="Smaller allowances post straight away. 0 means every allowance needs approval."),
				S("rate_override_limit_pct", "Front desk may lower a stay's rate by up to", "number", 0,
				  min=0, max=100, unit="%",
				  hint="An agreed rate for one stay (Agreed rate on the reservation), with a reason. A bigger "
				       "cut follows the manager approval policy. The desk rate raise limit sets increases. Revenue "
				       "Managers and Hotel Admins set any rate. At 0, every desk cut is over the limit."),
				S("rate_override_limits_by_role", "Limits by role", "textarea", "",
				  hint="One role a line with its own limit, for example Front Desk: 5 and Duty Manager: 15. "
				       "A person takes the highest limit among their roles; anyone with none of them takes "
				       "the limit above. An AI agent takes its own line (AI Assistant: 3), or with none the "
				       "lowest limit here. Revenue Managers and Hotel Admins set any rate."),
				S("discount_reason_categories", "Reason codes a discount takes", "textarea",
				  "Rate Change\nAdjust",
				  hint="One Reason Code category a line. A reservation or walk-in discount takes the active "
				       "reason codes of these categories; add or switch off the codes under Reason Codes."),
				S("agreed_rate_reason_categories", "Reason codes an agreed rate takes", "textarea",
				  "Rate Change",
				  hint="One Reason Code category a line. An agreed rate (or a custom rate on a room move) "
				       "takes the active reason codes of these categories."),
			)),
			Section("manager_approvals", "Manager approvals", "", (
				S("approval_pin_rates", "Manager PIN for discounts and agreed rates over the desk limit or below the floor", "check", 1,
				  editors=("Hotel Admin", "Finance"), hint=MANAGER_APPROVAL_HINT),
				S("approval_pin_comps", "Manager PIN for a night given away free (100% off)", "check", 1,
				  editors=("Hotel Admin", "Finance"), hint=MANAGER_APPROVAL_HINT),
				S("approval_pin_allowances", "Manager PIN for allowances on a reason that needs a manager", "check", 1,
				  editors=("Hotel Admin", "Finance"), hint=MANAGER_APPROVAL_HINT),
				S("approval_pin_corrections", "Manager PIN for payment reversals, partial refunds and repeat corrections", "check", 1,
				  editors=("Hotel Admin", "Finance"), hint=MANAGER_APPROVAL_HINT),
				S("approval_pin_restrictions", "Manager PIN to book through a stay restriction", "check", 1,
				  editors=("Hotel Admin", "Finance"), hint=MANAGER_APPROVAL_HINT),
				S("approval_pin_manager_resign", "Managers re-enter their PIN when approving or correcting charged nights", "check", 1,
				  editors=("Hotel Admin", "Finance"), hint=MANAGER_APPROVAL_HINT),
				S("desk_rate_raise_limit_pct", "Front desk may raise a stay's rate by up to", "number", 0,
				  min=0, max=500, unit="%", editors=("Hotel Admin", "Finance")),
				S("rate_variance_confirm_pct", "Confirm fixed rates that differ from published by more than", "number", 0,
				  min=0, max=1000, unit="%", editors=("Hotel Admin", "Finance"),
				  hint="A hand-entered rate whose home equivalent differs from the published rate by more than this "
				       "percentage in either direction requires explicit confirmation before booking, for every role. "
				       "0 turns the check off."),
			)),
			Section("fx", "Exchange rates",
			        "A guest paying in foreign money needs today's rate: typed in on the Currency Desk, "
			        "or fetched from an online market rate. A rate typed in by staff always wins over "
			        "a fetched one for the same day.", (
				S("fx_currencies", "Foreign currencies taken", "text",
				  "USD, EUR, GBP, AED, SAR, SGD, AUD, JPY",
				  hint="ISO codes, separated by commas. Fetch today's rates gets these."),
				S("fx_margin_pct", "Margin on the market rate", "number", 2.0, min=0, max=20, unit="%",
				  hint="Buy rate = market rate less this; sell rate = market rate plus this."),
				S("fx_auto_fetch", "Fetch rates automatically every day", "check", 0,
				  hint="Each business date, rates missing for these currencies are fetched online. "
				       "Off: Finance fetches or types them on the Currency Desk."),
				S("fx_stale_warning_days", "Warn when an exchange rate is older than", "number", 0,
				  min=0, max=365, unit="days",
				  hint="Show an amber age badge on the booking rate picker when the approved selling rate is "
				       "older than this many calendar days. 0 turns the warning off."),
			)),
		),
	),
	Module(
		"booking-engine", "Booking Engine", "The public /book page: on or off, how it confirms and how guests pay.",
		editors=("Hotel Admin", "Revenue Manager"), toggle=True,
		related=(("Hotel profile", "/booking-settings/profile"), ("Photos", "/booking-settings/photos"),
		         ("FAQ", "/booking-settings/faq"), ("SEO", "/booking-settings/seo")),
		sections=(
			Section("page", "Booking page", "", (
				S("booking_engine_enabled", "Public booking page is live", "check", 1, P),
				S("booking_mode", "Booking mode", "select", "Instant", P, options=("Instant", "Request to Book")),
			)),
			Section("payment", "Guest payment", "", (
				S("booking_payment_mode", "Guests pay", "select", "Pay at hotel", P,
				  options=("Pay at hotel", "Advance percent", "Registration fee", "Full online")),
				S("advance_percent", "Advance", "number", 0, P, min=0, max=100, unit="%",
				  hint="Used when guests pay an advance percent."),
				S("registration_fee", "Registration fee", "number", 0, P, min=0,
				  hint="Used when guests pay a registration fee."),
			)),
		),
	),
)

BY_ID = {m.id: m for m in MODULES}
SETTINGS: dict[str, tuple[Module, S]] = {
	s.key: (m, s) for m in MODULES for sec in m.sections for s in sec.settings
}
assert len(SETTINGS) == sum(len(sec.settings) for m in MODULES for sec in m.sections), \
	"duplicate setting key in the registry"


# --- reading -----------------------------------------------------------------

def clear_cache(property: str | None = None):
	if property:
		frappe.cache().hdel(CACHE_KEY, property)
	else:
		frappe.cache().delete_key(CACHE_KEY)


def _kv_values(property: str) -> dict:
	cached = frappe.cache().hget(CACHE_KEY, property)
	if cached is not None:
		return cached
	rows = frappe.get_all("Property Setting", filters={"property": property},
	                      fields=["setting_key", "value"])
	out = {}
	for r in rows:
		try:
			out[r.setting_key] = json.loads(r.value)
		except (TypeError, ValueError):
			out[r.setting_key] = r.value
	frappe.cache().hset(CACHE_KEY, property, out)
	return out


def read_kv(property: str, key: str, default=None):
	"""A Property Setting value that is not a registry field (a structured
	value like the Today layout). Cached with the registry values."""
	val = _kv_values(property).get(key)
	return default if val is None else val


def write_kv(property: str, key: str, val, module: str | None = None):
	"""The one writer of a Property Setting row. Callers check roles and
	log the change; this stores the JSON value. The row is saved as a
	document, so its validate/on_update events, a site's own Before Save
	rule and Version history see every write. module names the settings
	page the change came from (flags.kamra_settings_module); only
	save_settings passes it. The caller clears the cache (clear_cache)
	once it is done writing."""
	value = json.dumps(val)
	name = frappe.db.get_value("Property Setting", {"property": property, "setting_key": key})
	if name:
		doc = frappe.get_doc("Property Setting", name)
		if doc.value == value:
			return
		doc.value = value
	else:
		doc = frappe.get_doc({"doctype": "Property Setting", "property": property,
		                      "setting_key": key, "value": value})
	doc.flags.kamra_settings_module = module
	if name:
		doc.save(ignore_permissions=True)  # roles checked by the caller
	else:
		doc.insert(ignore_permissions=True)


def _turnover_name(property: str) -> str | None:
	if not frappe.db.exists("DocType", "Turnover Profile"):
		return None
	return frappe.db.get_value("Turnover Profile", {"property": property, "is_default": 1}, "name")


def fx_currencies_default(property: str) -> str:
	"""The country pack's usual foreign currencies (FX_CURRENCIES, else the
	generic list), less the property's own currency."""
	from kamra.ledger import home_currency
	from kamra.localization import generic, pack_for
	home = home_currency(property)
	codes = getattr(pack_for(property), "FX_CURRENCIES", generic.FX_CURRENCIES)
	return ", ".join(c for c in codes if c != home)


# ponytail: one setting whose default depends on the property; a callable
# field on S when a second one appears
PROPERTY_DEFAULTS = {"fx_currencies": fx_currencies_default}


def _default(property: str | None, spec: S):
	"""A setting's value when nothing is saved: a property-derived default,
	else the country pack's (amounts in its currency, its tax slab - see
	kamra.localization.setting_default), else the registry's. Money
	thresholds have no registry default: a country that names none leaves
	them unset, and nothing acts on them until the hotel sets one."""
	fn = PROPERTY_DEFAULTS.get(spec.key)
	if fn and property:
		try:
			return fn(property)
		except Exception:
			return spec.default
	if property:
		try:
			from kamra.localization import setting_default
			value = setting_default(property, spec.key)
		except Exception:
			value = None
		if value is not None:
			return value
	return spec.default


def get_setting(property: str | None, key: str, default=None):
	"""The value of one registry setting for a property, or its default.
	Safe to call from anywhere (scheduler, hooks) - never raises on a
	missing property or row."""
	_, spec = SETTINGS[key]
	fallback = _default(property, spec) if default is None else default
	if not property:
		return fallback
	try:
		if spec.store == "kv":
			val = _kv_values(property).get(key)
		elif spec.store == "property":
			val = frappe.db.get_value("Property", property, key)
		else:
			name = _turnover_name(property)
			val = frappe.db.get_value("Turnover Profile", name, key) if name else None
	except Exception:
		return fallback
	if val is None or (val == "" and key != "restriction_override_roles"):
		return fallback
	return _coerce(spec, val)


def parse_list(raw) -> list[str]:
	"""Split a master-list setting (textarea: one per line, or commas) into
	trimmed unique labels, keeping first-seen order."""
	if raw is None or raw == "":
		return []
	if isinstance(raw, (list, tuple)):
		parts = [str(x) for x in raw]
	else:
		parts = str(raw).replace(",", "\n").splitlines()
	out, seen = [], set()
	for p in parts:
		label = p.strip()
		if not label:
			continue
		key = label.casefold()
		if key in seen:
			continue
		seen.add(key)
		out.append(label)
	return out


def list_setting(property: str | None, key: str) -> list[str]:
	"""A registry textarea/text setting as an ordered list of labels."""
	return parse_list(get_setting(property, key))


def _coerce(spec: S, val):
	if spec.key in GATES.values():
		# A malformed stored value must never waive a manager's approval.
		return int(val not in (0, "0", "false"))
	if spec.type == "number":
		f = float(val)
		return int(f) if f.is_integer() and not isinstance(spec.default, float) else f
	if spec.type == "check":
		return 1 if val in (1, "1", True, "true") else 0
	if spec.type == "time":
		parts = str(val).split(":")
		return f"{int(parts[0]):02d}:{parts[1][:2] if len(parts) > 1 else '00'}"
	return val


def _visible_sections(module: Module, *, external_pos, slab_mode):
	from kamra.ownership import mcp_disabled

	for sec in module.sections:
		if external_pos and sec.id != "external_pos":
			continue
		items = []
		for spec in sec.settings:
			if spec.key == "room_charge_whatsapp" and mcp_disabled():
				continue
			if not slab_mode and spec.key in ("gst_mode", "gst_slab_threshold", "gst_rate_high"):
				continue
			items.append(spec)
		if items or not sec.settings:
			yield sec, items


def _values(property: str, module: Module) -> dict:
	keys = [s for sec in module.sections for s in sec.settings]
	prop_fields = [s.key for s in keys if s.store == P]
	prop = frappe.db.get_value("Property", property, prop_fields, as_dict=True) if prop_fields else {}
	turnover = None
	if any(s.store == "turnover" for s in keys):
		name = _turnover_name(property)
		turnover = frappe.db.get_value("Turnover Profile", name,
		                               [s.key for s in keys if s.store == "turnover"],
		                               as_dict=True) if name else {}
	kv = _kv_values(property)
	out = {}
	for s in keys:
		if s.type == "password":
			out[s.key] = ""
			continue
		raw = (prop or {}).get(s.key) if s.store == P else \
			(turnover or {}).get(s.key) if s.store == "turnover" else kv.get(s.key)
		if s.key == "door_lock_endpoint" and raw:
			# Hide legacy credential-bearing URLs from settings responses and change snapshots.
			from kamra.bridge_transport import bridge_endpoint
			try:
				bridge_endpoint(raw)
			except ValueError:
				raw = None
		out[s.key] = _default(property, s) if raw is None or (raw == "" and s.key != "restriction_override_roles") else _coerce(s, raw)
	return out


# --- access ------------------------------------------------------------------

def _roles() -> set:
	return set(frappe.get_roles())


def can_edit(module: Module, roles: set | None = None) -> bool:
	roles = roles if roles is not None else _roles()
	return bool(roles & (set(ADMIN) | set(module.editors)))


def can_edit_setting(spec: S, roles: set | None = None) -> bool:
	"""A setting narrower than its page (S.editors): admins and those roles."""
	if spec.editors is None:
		return True
	roles = roles if roles is not None else _roles()
	if spec.key == "auto_clear_fx_difference_at_checkout":
		return bool(roles & {"Finance", "System Manager", "Administrator"})
	return bool(roles & (set(ADMIN) | set(spec.editors)))


def _enabled_modules(property: str) -> list:
	from kamra.api import ALL_MODULES
	raw = frappe.db.get_value("Property", property, "enabled_modules")
	picked = [m.strip() for m in (raw or "").split(",") if m.strip()]
	return picked or list(ALL_MODULES)


# --- endpoints ---------------------------------------------------------------

def _spec_json(s: S, property: str | None = None, roles: set | None = None) -> dict:
	d = {"key": s.key, "label": s.label, "type": s.type, "default": _default(property, s),
	     "hint": s.hint, "store": s.store}
	if s.editors is not None:
		# shown read-only to the page's other editors (save_settings refuses it)
		d["can_edit"] = can_edit_setting(s, roles)
	for k in ("options", "options_source", "min", "max", "unit"):
		v = _adapter_options() if s.key == "door_lock_adapter" and k == "options" else getattr(s, k)
		if v not in (None, "", ()):
			d[k] = list(v) if isinstance(v, tuple) else v
	return d


@frappe.whitelist()
@require_roles("Hotel Admin", "Front Desk", "Revenue Manager")
def rate_plan_readiness(property: str) -> dict:
	"""Readiness check for switching on `rate_plan_required`: reports the
	property's default plan and lists active/future reservations without a
	rate plan. Existing reservations are never repriced when toggled."""
	assert_property_access(property)
	from kamra.business_date import get_business_date

	business_date = str(get_business_date(property))
	active_plans = frappe.get_all(
		"Rate Plan",
		filters={"property": property, "disabled": 0},
		fields=["name", "rate_plan_name", "code", "is_default"],
		order_by="rate_plan_name asc, name asc",
	)
	default_row = next((p for p in active_plans if p.get("is_default")), None)
	default_info = (
		{"name": default_row["name"], "label": default_row.get("rate_plan_name") or default_row["name"],
		 "code": default_row.get("code") or ""}
		if default_row else None
	)
	rows = frappe.db.sql(
		"""
		SELECT r.name, r.guest_name, r.room_type,
		       COALESCE(rt.room_type_name, r.room_type) AS room_type_name,
		       r.check_in_date, r.check_out_date, r.status
		FROM `tabReservation` r
		LEFT JOIN `tabRoom Type` rt ON rt.name = r.room_type
		WHERE r.property = %(property)s
		  AND r.status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment', 'Requested')
		  AND r.check_out_date >= %(business_date)s
		  AND COALESCE(r.rate_plan, '') = ''
		ORDER BY r.check_in_date ASC, r.name ASC
		LIMIT 50
		""",
		{"property": property, "business_date": business_date},
		as_dict=True,
	)
	total_without_plan = int(frappe.db.sql(
		"""
		SELECT COUNT(*) FROM `tabReservation`
		WHERE property = %(property)s
		  AND status IN ('Confirmed', 'Checked In', 'Held', 'Pending Payment', 'Requested')
		  AND check_out_date >= %(business_date)s
		  AND COALESCE(rate_plan, '') = ''
		""",
		{"property": property, "business_date": business_date},
	)[0][0] or 0)
	for row in rows:
		row["check_in_date"] = str(row["check_in_date"])
		row["check_out_date"] = str(row["check_out_date"])
	return {
		"property": property,
		"rate_plan_required": bool(get_setting(property, "rate_plan_required")),
		"default_plan": default_info,
		"active_plan_count": len(active_plans),
		"total_without_plan": total_without_plan,
		"future_bookings_without_plan": rows,
	}


@frappe.whitelist()
@require_roles("Finance", "Front Desk", "Night Auditor", "F&B Manager", "Revenue Manager",
               "Kamra Agent")
def menu_masters(property: str) -> dict:
	"""Allergen tags, prep stations, courses and category suggestions for
	the Menu form and kitchen display. Edited under Settings → F&B → Menu
	master lists. Also the property's rate categories for the Rate Plans
	form (Settings → Revenue → Complimentary and house use)."""
	from kamra.room_statistics import category_rules
	assert_property_access(property)
	from kamra.erp_books import erp_pos_url

	if erp_pos_url():
		return {"allergens": [], "prep_stations": [], "courses": [], "categories": [],
		        "rate_categories": list(category_rules(property).categories)}
	return {
		"allergens": list_setting(property, "menu_allergen_tags"),
		"prep_stations": list_setting(property, "menu_prep_stations"),
		"courses": list_setting(property, "menu_courses"),
		"categories": list_setting(property, "menu_categories"),
		"rate_categories": list(category_rules(property).categories),
	}


def _cashier_readiness(property: str) -> dict:
	rows = frappe.get_all("Cashier", filters={"property": property, "disabled": 0}, pluck="user")
	users = list({user for user in rows if user})
	enrolled = frappe.db.count("Cashier PIN", {"name": ("in", users), "must_reset": 0}) if users else 0
	return {"configured": len(rows), "pin_enrolled": enrolled}


@frappe.whitelist()
@require_roles("Front Desk", "Finance", "Revenue Manager", "Housekeeping",
               "Housekeeping Supervisor", "F&B Manager")
def settings_schema(property: str) -> dict:
	"""Every settings page this user may see for the property, with current
	values. Pages they can't change come back read-only (can_edit=False)."""
	assert_property_access(property)
	from kamra.localization import pack_for, uses_tax_slab
	slab_mode = uses_tax_slab(pack_for(property))
	roles = _roles()
	enabled = _enabled_modules(property)
	from kamra.ownership import mcp_disabled
	from kamra.erp_books import erp_pos_url
	modules = []
	for m in MODULES:
		editable = can_edit(m, roles)
		if not editable:
			continue
		external_pos = m.id == "fnb" and erp_pos_url()
		sections_out = []
		for sec, specs in _visible_sections(m, external_pos=external_pos, slab_mode=slab_mode):
			items = []
			for s in specs:
				spec = _spec_json(s, property, roles)
				if s.key == "gst_rate_low" and not slab_mode:
					spec["label"] = "Room tax rate"
					spec["hint"] = "Flat rate applied to room nights when the property calculates tax locally."
				items.append(spec)
			section_obj = {
				"id": sec.id, "title": sec.title, "description": sec.description,
				"settings": items,
			}
			if m.id == "front-desk" and sec.id == "nightaudit":
				from kamra.day_close_guard import effective_policy
				notice = effective_policy(property).get("effective_floor_notice")
				if notice:
					section_obj["effective_floor_notice"] = notice
			sections_out.append(section_obj)
		values = _values(property, m)
		modules.append({
			"id": m.id, "title": m.title, "description": m.description,
			"group": m.group, "toggle": m.toggle,
			"enabled": (m.id in enabled) if m.toggle else True,
			"editors": list(m.editors), "can_edit": editable,
			"related": [] if external_pos else [{"label": a, "to": b} for a, b in m.related
			                                    if b != "/channels" or not mcp_disabled()],
			"sections": sections_out,
			"values": {s["key"]: values[s["key"]] for sec in sections_out for s in sec["settings"]},
		})
		if m.id == "finance":
			modules[-1]["cashier_readiness"] = _cashier_readiness(property)
	return {
		"modules": modules,
		"enabled_modules": enabled,
		"is_admin": bool(roles & set(ADMIN)),
		"is_it_admin": bool(roles & {"System Manager", "Administrator"}),
	}


def _adapter_options():
	from kamra.door_lock import registered_adapters
	return tuple(registered_adapters())


def _validate_approval_limits(before, changes):
	pins = set(GATES.values())
	if not changes.keys() & (pins | {"rate_override_limit_pct", "rate_override_limits_by_role"}):
		return
	effective = before | changes
	if effective["rate_override_limit_pct"] <= 0 or all(effective[key] for key in pins):
		return
	for line in str(effective["rate_override_limits_by_role"] or "").splitlines():
		role, sep, pct = line.rpartition(":")
		if sep and role.strip().casefold() == "ai assistant":
			try:
				if math.isfinite(float(pct)):
					return
			except ValueError:
				continue
	frappe.throw(_("Add an 'AI Assistant: 0' line first, so AI agents keep their own limit."))


def _validate(spec: S, val):
	if spec.key == "na_earliest_manual_close_time":
		from kamra.day_close_guard import validate_earliest_close_time
		return validate_earliest_close_time(val)
	if spec.key == "na_post_close_cooldown_minutes":
		from kamra.day_close_guard import validate_cooldown_minutes
		return validate_cooldown_minutes(val)
	if spec.key == "na_early_close_override_roles":
		from kamra.day_close_guard import validate_override_roles_preset
		return validate_override_roles_preset(val)
	if spec.type == "check":
		return _coerce(spec, val)
	if spec.type == "number":
		if val in (None, ""):
			return spec.default
		try:
			num = float(val)
		except (TypeError, ValueError):
			frappe.throw(_("{0} must be a number.").format(_(spec.label)))
		if not math.isfinite(num):
			frappe.throw(_("{0} must be a number.").format(_(spec.label)))
		if spec.key == "pending_refund_sla_hours" and not num.is_integer():
			frappe.throw(_("{0} must be a whole number.").format(_(spec.label)))
		if spec.min is not None and num < spec.min:
			frappe.throw(_("{0} can't be below {1}.").format(_(spec.label), spec.min))
		if spec.max is not None and num > spec.max:
			frappe.throw(_("{0} can't be above {1}.").format(_(spec.label), spec.max))
		return int(num) if num.is_integer() and not isinstance(spec.default, float) else num
	if spec.key in ("settlement_difference_limits_by_role", "settlement_difference_customer_limits"):
		from kamra.settlement_difference import parse_tolerance_tiers
		try:
			parse_tolerance_tiers(val, strict=True)
		except ValueError:
			frappe.throw(
				_("Invalid settlement tolerance limit for {0}. Enter positive finite amounts or percentages.").format(
					_(spec.label)
				)
			)
		if isinstance(val, dict):
			return json.dumps(val, allow_nan=False, default=str)
		return str(val or "").strip()
	if spec.key == "restriction_override_roles":
		roles = []
		for value in parse_list(val):
			role = frappe.db.exists("Role", value)
			if not role or role in {"All", "Guest", "Front Desk", "Desk User"}:
				frappe.throw(_("Choose an existing supervisory role for stay overrides: {0}.").format(value))
			roles.append(role)
		return "\n".join(roles)
	if spec.key == "door_lock_endpoint" and val:
		from kamra.bridge_transport import bridge_endpoint
		try:
			bridge_endpoint(val)
		except ValueError:
			frappe.throw(_("Enter an HTTPS endpoint without credentials, query or fragment."))
	options = _adapter_options() if spec.key == "door_lock_adapter" else spec.options
	if spec.type == "select" and options and val not in options and val not in ("", None):
		frappe.throw(_("{0}: pick one of {1}.").format(_(spec.label), ", ".join(options)))
	if spec.type == "time" and val:
		try:
			h, mnt = str(val).split(":")[:2]
			assert 0 <= int(h) < 24 and 0 <= int(mnt) < 60
		except Exception:
			frappe.throw(_("{0} must be a time like 14:00.").format(_(spec.label)))
		return f"{int(h):02d}:{int(mnt):02d}"
	return "" if val is None else val


@frappe.whitelist(methods=["POST"])
@require_roles("Finance", "Revenue Manager", "Housekeeping Supervisor", "F&B Manager")
def save_settings(property: str, module: str, changes, password: str | None = None) -> dict:
	"""Change some settings on one module page. Validates every key against
	the registry, refuses keys from another module, and writes one
	Activity log row with the before/after values."""
	assert_property_access(property)
	if isinstance(changes, str):
		changes = json.loads(changes or "{}")
	mod = BY_ID.get(module)
	if not mod:
		frappe.throw(_("Unknown settings page: {0}").format(module))
	if not can_edit(mod):
		frappe.throw(_("Your role can't change {0} settings.").format(_(mod.title)),
		             frappe.PermissionError)
	if not frappe.db.exists("Property", property):
		frappe.throw(_("Unknown property."))

	if "door_lock_secret" in changes:
		frappe.throw(_("Use the protected password field."))
	if password and module != "front-desk":
		frappe.throw(_("Unknown setting on this page."))
	from kamra.erp_books import erp_pos_url
	from kamra.localization import pack_for, uses_tax_slab

	sections = _visible_sections(mod, external_pos=module == "fnb" and erp_pos_url(),
	                             slab_mode=module != "finance" or uses_tax_slab(pack_for(property)))
	visible_keys = [spec.key for _, specs in sections for spec in specs]
	before_all = _values(property, mod)
	clean: dict = {}
	roles = _roles()
	for key, val in (changes or {}).items():
		owner = SETTINGS.get(key)
		if not owner or owner[0].id != module:
			frappe.throw(_("{0} isn't a setting on this page.").format(key))
		if key == "room_charge_whatsapp":
			from kamra.ownership import require_local_assistant
			require_local_assistant()
		if module == "fnb" and any(key == spec.key for sec in mod.sections if sec.id != "external_pos" for spec in sec.settings):
			from kamra.ownership import require_local_pos
			require_local_pos()
		if key not in visible_keys:
			frappe.throw(_("{0} isn't a setting on this page.").format(key))
		clean[key] = _validate(owner[1], val)
		if key == "house_overbooking_limit" and not isinstance(clean[key], int):
			frappe.throw(_("Enter a whole number of rooms."))
		# a setting narrower than its page: refused when it would change
		if clean[key] != before_all.get(key) and not can_edit_setting(owner[1], roles):
			frappe.throw(_("Your role can't change {0}.").format(_(owner[1].label)),
			             frappe.PermissionError)
	if module == "finance":
		_validate_approval_limits(before_all, clean)
	if password:
		from frappe.utils.password import set_encrypted_password
		set_encrypted_password("Property", property, password.reveal(), fieldname="door_lock_secret")
	if not clean:
		return {"ok": True, "values": {k: before_all[k] for k in visible_keys}}

	by_store: dict[str, dict] = {}
	for key, val in clean.items():
		by_store.setdefault(SETTINGS[key][1].store, {})[key] = val

	if by_store.get(P):
		doc = frappe.get_doc("Property", property)
		doc.update(by_store[P])
		doc.save(ignore_permissions=True)  # role checked above; controller validation still runs
	if by_store.get("turnover"):
		from kamra.turnover import ensure_default_profile
		name = ensure_default_profile(property)
		if name:
			tp = frappe.get_doc("Turnover Profile", name)
			tp.update(by_store["turnover"])
			tp.save(ignore_permissions=True)
	for key, val in (by_store.get("kv") or {}).items():
		write_kv(property, key, val, module=module)
	clear_cache(property)

	after_all = _values(property, mod)
	changed = {k: after_all[k] for k in clean if before_all.get(k) != after_all.get(k)}
	if changed:
		from kamra.savings import log_action
		labels = ", ".join(SETTINGS[k][1].label for k in changed)
		log_action("settings_changed", "Property", property, property=property,
		           rationale=f"{mod.title} settings: {labels}",
		           before_snapshot={k: before_all.get(k) for k in changed},
		           after_snapshot=changed)
	if any(k in changed for k in ("country", "currency", "locale", "date_format", "booking_language")):
		frappe.clear_cache()
	return {"ok": True, "values": {k: after_all[k] for k in visible_keys}, "changed": list(changed)}


@frappe.whitelist(methods=["POST"])
@require_roles("Hotel Admin")
def set_module_enabled(property: str, module: str, enabled) -> dict:
	"""Switch one module on or off for the property."""
	from kamra.api import set_enabled_modules
	mod = BY_ID.get(module)
	if not mod or not mod.toggle:
		frappe.throw(_("{0} can't be switched off.").format(module))
	on = str(enabled).lower() in ("1", "true")
	current = set(_enabled_modules(property))
	current = current | {module} if on else current - {module}
	res = set_enabled_modules(property, sorted(current))
	from kamra.savings import log_action
	log_action("module_enabled" if on else "module_disabled", "Property", property,
	           property=property, rationale=f"{mod.title} switched {'on' if on else 'off'}")
	return res
