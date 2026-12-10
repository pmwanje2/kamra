/*  End of Day (night audit) - the API the wizard, the landing page and the
    audit pack viewer share. Every call goes to kamra.night_audit /
    kamra.api.run_night_audit; the server decides what blocks, what a
    no-show costs and what the pack holds. */

import { call } from "./api"
import { decimalRatio } from "./decimalRatio"

export type Severity = "block" | "warn" | "info"
export type StepStatus = "pending" | "running" | "done" | "blocked" | "skipped"

export const CHARGES_OUTSIDE_STAY_KEY = "charges_outside_stay" as const

export interface ChargeOutsideStayItem {
  name: string
  charge: string
  folio: string
  folio_status?: string
  invoice_number?: string | null
  reservation: string
  reservation_status?: string
  guest_name?: string | null
  room?: string | null
  check_in_date?: string | null
  check_out_date?: string | null
  stay_date: string
  posting_date?: string | null
  charge_type: string
  state: "unconsumed" | "audited" | string
  amount: number
}

export function isChargesOutsideStayCheck(check?: Pick<Check, "key"> | null): boolean {
  return check?.key === CHARGES_OUTSIDE_STAY_KEY
}

export type CheckItem = Record<string, unknown>

export interface ControlTieOutRow {
  key: string
  label: string
  account?: string
  subledger_balance: number
  gl_balance: number
  ple_balance?: number
  variance: number
  status: "Balanced" | "Variance" | "Unverified" | string
}

export interface ReconcilingItem {
  outlet?: string
  till?: string | null
  pos_opening_entry?: string | null
  pos_closing_entry?: string | null
  pos_invoice?: string
  sales_invoice?: string | null
  amount?: number | null
  reason: string
}

export function reconcilingItems(items: unknown): ReconcilingItem[] {
  return Array.isArray(items) ? items.filter(item => item !== null && typeof item === "object" && !Array.isArray(item)) : []
}

export const TIEOUT_REASON_GROUPS = {
  till: new Set(["open_till", "later_posting_date_unconsolidated"]),
  merge: new Set(["merge_queued", "unconsolidated_closed_till", "unconsolidated_clearing_tender"]),
}

export const tieOutLabels = {
  balanced: "Balanced", explained: "Explained cutoff", pending_till: "Pending till close",
  pending_merge: "Pending POS merge", merge_failed: "POS consolidation failed",
  posted_cutoff: "Posted after cutoff", variance: "Variance", unverified: "Not verified",
} as const
export type TieOutState = keyof typeof tieOutLabels

export function tieOutItemState(reason: string) {
  if (TIEOUT_REASON_GROUPS.till.has(reason)) return "pending_till"
  if (TIEOUT_REASON_GROUPS.merge.has(reason)) return "pending_merge"
  if (reason === "merge_failed") return "merge_failed"
  if (reason === "consolidated_after_as_of_date") return "posted_cutoff"
}

export function tieOutState(summary?: ControlTieOutSummary | null): TieOutState {
  if (!summary || summary.status === "Unverified" || summary.category === "1a") return "unverified"
  const itemStates = reconcilingItems(summary.reconciling_items).map(item => tieOutItemState(item.reason))
  if (summary.category === "2-hard" || itemStates.includes("merge_failed")) return "merge_failed"
  if (String(summary.category) === "3") {
    return summary.status === "Balanced" && summary.reconciliation === "explained" &&
      summary.reconciled_timing?.proof === "P" ? "explained" : "unverified"
  }
  if (summary.category == null && summary.status === "Balanced" && summary.in_balance) return "balanced"
  if (String(summary.category) === "2" || (summary.category == null && summary.variance_kind === "timing")) {
    if (itemStates.includes("pending_till")) return "pending_till"
    const outstanding = itemStates.filter(state => state !== "posted_cutoff")
    if (itemStates.length && !outstanding.length) return "posted_cutoff"
    if (outstanding.length && outstanding.every(state => state === "pending_merge")) return "pending_merge"
  }
  return "variance"
}

interface TieOutEvidence {
  category?: null | 2 | 3 | "3" | "1a" | "1b" | "2" | "2-hard"
  approvable?: boolean
  remedy?: string | null
  expected_evidence?: string | null
  fingerprint?: string | null
  reconciliation?: "explained"
  reconciled_timing?: {
    amount?: number
    proof: string
    fingerprint?: string
    items?: (Partial<ReconcilingItem> & { consolidated_invoice?: string })[]
  }
}

export interface ControlTieOutSummary extends TieOutEvidence {
  gate_only_decision?: "balanced" | "external-parked"
  blocked_category?: TieOutEvidence["category"]
  close_gate?: { status?: string; category?: TieOutEvidence["category"]; remedy?: string; voucher_exceptions?: unknown }
  figures_hidden?: boolean
  ok?: boolean
  status?: "Balanced" | "Variance" | "Unverified" | string
  in_balance?: boolean
  property?: string
  company?: string
  currency?: string
  precision?: number
  tolerance?: number
  business_date?: string
  variance_kind?: string | null
  timing_variance?: number
  unexplained_variance?: number
  override_allowed?: boolean
  reconciling_items?: ReconcilingItem[]
  total_variance?: number | null
  error_code?: string
  reason?: string
  controls?: ControlTieOutRow[]
}

// Match Python str.strip() and U+FEFF when checking whether a fingerprint has content.
const fingerprintContent = /[^\p{White_Space}\u001c-\u001f\ufeff]/u

const requiredControls = ["guest_ledger", "guest_advance_received", "guest_ledger_clearing", "room_tax_revenue", "city_ledger_ar"]

// Non-default CLDR minor units from Babel 2.16, used by kamra.pricing._minor_unit.
const zeroDigitCurrencies = new Set("ADP AFN ALL BIF BYR CLP DJF ESP GNF IQD IRR ISK ITL JPY KMF KPW KRW LAK LBP LUF MGA MGF MMK MRO PYG RSD RWF SLL SOS STD SYP TMM TRL UGX UYI VND VUV XAF XOF XPF YER ZMK ZWD".split(" "))
const threeDigitCurrencies = new Set("BHD JOD KWD LYD OMR TND".split(" "))
const fourDigitCurrencies = new Set("CLF UYW".split(" "))

export function tieOutPrecision(tieout?: Pick<ControlTieOutSummary, "precision" | "currency"> | null) {
  if (tieout?.precision != null) return tieout.precision
  const currency = tieout?.currency ?? ""
  if (zeroDigitCurrencies.has(currency)) return 0
  if (threeDigitCurrencies.has(currency)) return 3
  if (fourDigitCurrencies.has(currency)) return 4
  return 2
}

export function completeTieOut(tieout?: ControlTieOutSummary | null) {
  if (tieout?.ok === false) return false
  const rows = tieout?.controls
  const tolerance = tieout?.tolerance
  const total = tieout?.total_variance
  if (!Array.isArray(rows) ||
      tolerance == null || !Number.isFinite(tolerance) || tolerance < 0 ||
      total == null || !Number.isFinite(total) || total < 0) return false
  const keys = new Set(rows.map(row => row?.key))
  if (keys.size !== rows.length || rows.some(row => typeof row?.key !== "string" || !row.key.trim()) || !requiredControls.every(key => keys.has(key))) return false
  if (Object.prototype.hasOwnProperty.call(tieout, "currency") && (typeof tieout?.currency !== "string" || !tieout.currency.trim())) return false
  const places = tieOutPrecision(tieout)
  if (!Number.isInteger(places) || places < 0 || places > 20) return false
  const scale = 10n ** BigInt(places)
  function minorUnits(value: number) {
    const [digits, divisor] = decimalRatio(Math.abs(value))
    // Round half up, matching the ledger, before restoring the sign.
    const units = (digits * scale + divisor / 2n) / divisor
    return value < 0 ? -units : units
  }
  let clearingUnits = 0n
  let otherBalanced = true
  let absoluteTotal = 0n
  let balanced = true
  for (const row of rows) {
    if (![row.subledger_balance, row.gl_balance, row.variance].every(Number.isFinite)) return false
    const units = minorUnits(row.variance)
    if (minorUnits(row.gl_balance) - minorUnits(row.subledger_balance) !== units) return false
    const within = Math.abs(row.variance) <= tolerance
    if (row.status !== (within ? "Balanced" : "Variance")) return false
    if (row.key === "guest_ledger_clearing") clearingUnits = units
    else otherBalanced &&= within
    balanced &&= within
    absoluteTotal += units < 0n ? -units : units
  }
  if (absoluteTotal !== minorUnits(total)) return false
  const category3 = tieout?.category === 3 || tieout?.category === "3"
  if (category3 || tieout?.reconciliation === "explained") {
    const timing = tieout?.reconciled_timing
    if (!category3 || tieout?.reconciliation !== "explained" ||
        timing == null || typeof timing !== "object" || Array.isArray(timing) || timing.proof !== "P" ||
        typeof tieout.fingerprint !== "string" || !fingerprintContent.test(tieout.fingerprint) ||
        timing.fingerprint !== tieout.fingerprint || typeof timing.amount !== "number" || !Number.isFinite(timing.amount)) return false
    const amountUnits = minorUnits(timing.amount)
    const {unexplained_variance, timing_variance} = tieout
    if (Object.hasOwn(tieout, "unexplained_variance") && unexplained_variance !== undefined && unexplained_variance !== 0) return false
    if (Object.hasOwn(tieout, "timing_variance") && timing_variance !== undefined &&
        (!Number.isFinite(timing_variance) || minorUnits(timing_variance) !== clearingUnits)) return false
    if ("items" in timing) {
      if (!Array.isArray(timing.items)) return false
      const unitLimit = BigInt(Number.MAX_SAFE_INTEGER)
      let itemTotal = 0n
      for (const item of timing.items) {
        if (item === null || typeof item !== "object") return false
        const prototype = Object.getPrototypeOf(item)
        if ((prototype !== Object.prototype && prototype !== null) || typeof item.amount !== "number" || !Number.isFinite(item.amount)) return false
        const units = minorUnits(item.amount)
        itemTotal += units
        if (units <= -unitLimit || units >= unitLimit || itemTotal <= -unitLimit || itemTotal >= unitLimit) return false
      }
      if (itemTotal !== amountUnits) return false
    }
    return clearingUnits + amountUnits === 0n && otherBalanced &&
      tieout.in_balance === true && tieout.status === "Balanced"
  }
  return (balanced === (total <= tolerance)) &&
    tieout?.in_balance === balanced && tieout.status === (balanced ? "Balanced" : "Variance")
}

export interface Check extends TieOutEvidence {
  key: string
  title: string
  severity: Severity
  count: number
  items: CheckItem[]
  front_desk_count?: number
  truncated?: boolean
  action: string
  action_key?: string
  resolve?: string | null
  amount?: number
  threshold?: number
  enabled?: boolean
  outcomes?: Record<string, number>
  mismatches?: number
  acknowledgement?: Acknowledgement | null
  exception?: boolean
  unverified?: boolean
  gl_override_policy_enabled?: boolean
  has_cutoff_close_role?: boolean | null
  can_override_gl_variance?: boolean
  can_acknowledge?: boolean
  owns_open_till?: boolean
  total?: number | null
  summary?: ControlTieOutSummary | null
}

export interface Acknowledgement {
  key: string
  title: string
  count: number
  note: string
  by: string
  by_name?: string
  at: string
  evidence?: string | null
  gl_variance_override?: boolean
  auto?: number
}

export interface Step {
  index: number
  key: string
  title: string
  checks: string[]
  status: StepStatus
  count: number
  blocking: string[]
}

export interface Session {
  session: string
  user: string
  user_name?: string
  cashier_id?: string
  business_date?: string
  status: string
  terminal?: string
  opening_float: number
  cash: number
  card: number
  upi: number
  other: number
  paid_outs: number
  drops: number
  petty_cash: number
  expected_cash: number
  counted_cash: number | null
  variance: number | null
  opened_at?: string
  closed_at?: string
}

export interface EodState {
  can_recover: boolean
  can_acknowledge?: boolean
  can_close?: boolean
  front_desk_may_close_day?: number
  prechecks_source?: string
  prechecks_rebuilt_at?: string
  property: string
  property_name: string
  currency?: string
  currency_symbol?: string
  business_date: string
  /** Property's open BD (may still equal a closed audit day when stuck). */
  open_business_date?: string
  server_date: string
  server_time: string
  property_now: string
  require_cashier_pin: number
  blind_count: number
  high_balance_threshold: number
  auto_audit_with_blockers: string
  reports: { key: string; title: string }[]
  audit: string
  ran: boolean
  status: string
  current_step: number
  notes?: string | null
  acknowledgements: Acknowledgement[]
  checks: Check[]
  blockers?: string[]
  steps: Step[]
  sessions: Session[]
  cashier_warning?: {message: string} | null
  has_pack?: boolean
  /** Completed audit for the open BD but the date roll did not stick. */
  stuck_date?: {
    audit: string
    status: string
    business_date: string
    run_trigger?: string
  } | null
}

export interface OverviewRow {
  can_recover: boolean
  can_close?: boolean
  front_desk_may_close_day?: number
  property: string
  property_name: string
  business_date: string
  property_now: string
  arrivals_pending: number
  departures_pending: number
  open_cashiers: number
  unverified_checks?: Pick<Check, "key" | "title" | "severity" | "action" | "unverified">[]
  open_pos_bills: number
  charges_outside_stay?: number
  blockers: number
  blocker_keys: string[]
  draft_step: number | null
  /** next automatic audit on the property clock; null = manual only */
  next_auto_run: string | null
  /** scheduled Hold and alert: BD not rolled; resolve and run EOD. */
  held: { at: string; detail: string } | null
  /** Completed audit for current BD but date roll did not stick. */
  stuck_date: {
    audit: string
    status: string
    business_date: string
    run_trigger?: string
  } | null
  last_run: {
    audit: string
    business_date: string
    status: string
    run_trigger?: string
    has_pack?: boolean
  } | null
}

export interface RunRow {
  name: string
  business_date: string
  status: string
  room_charges_posted: number
  amount_posted: number
  no_shows_flagged: number
  late_arrivals_held: number
  folios_opened: number
  run_trigger?: string
  run_by?: string
  exceptions?: number
  creation: string
  has_pack: boolean
}

// The pack is a JSON snapshot; sections are read loosely and rendered as
// tables, so an older pack missing a section still prints the rest.
export type Pack = Record<string, any> // eslint-disable-line @typescript-eslint/no-explicit-any

export interface PackResponse {
  audit: string
  run: Record<string, unknown>
  has_pack: boolean
  pack: Pack | null
  message?: string
  can_rebuild?: boolean
}

export const eodOverview = () =>
  call<OverviewRow[]>("kamra.night_audit.eod_overview")

export const eodSession = (property: string, audit?: string | null) =>
  call<EodState>("kamra.night_audit.eod_session", { property, audit: audit ?? undefined })

export const eodProgress = (
  property: string,
  args: { step?: number; key?: string; status?: string; notes?: string; business_date?: string },
) => call("kamra.night_audit.eod_progress", { property, ...args })

export const eodAcknowledge = (property: string, key: string, reason: string, expectedEvidence: string | null | undefined, businessDate: string) =>
  call("kamra.night_audit.eod_acknowledge", { property, key, reason, expected_evidence: expectedEvidence, business_date: businessDate })

function businessDateChanged<T>(result: T): T {
  window.dispatchEvent(new Event("kamra:business-date"))
  return result
}

export const runNightAudit = (property: string, close: { business_date: string; acknowledge?: string[]; note?: string; expected_evidence?: string }) =>
  call<{
    audit?: string
    already_ran?: boolean
    status?: string
    room_charges_posted?: number
    fixed_charges_posted?: number
    fixed_charges_amount?: number
    package_elements_posted?: number
    package_elements_amount?: number
    package_breakage_count?: number
    package_breakage_total?: number
    amount_posted?: number
    no_shows_flagged?: number
    next_business_date?: string
  }>("kamra.api.run_night_audit", { property, ...close }).then(businessDateChanged)

export const auditHistory = (property: string, limit = 60, from_date?: string, to_date?: string) =>
  call<RunRow[]>("kamra.night_audit.night_audit_history", {
    property, limit, from_date: from_date || undefined, to_date: to_date || undefined,
  })

export const auditPack = (audit: string) =>
  call<PackResponse>("kamra.night_audit.night_audit_pack", { audit })

export const rebuildAuditPack = (audit: string, rebuild_reason?: string) =>
  call<PackResponse>("kamra.night_audit.rebuild_audit_pack", { audit, rebuild_reason })

export const recoverStuckBusinessDate = (property: string) =>
  call<{ ok: boolean; audit: string; business_date: string; next_business_date: string }>(
    "kamra.night_audit.recover_stuck_business_date",
    { property },
  ).then(businessDateChanged)
