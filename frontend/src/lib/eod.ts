/*  End of Day (night audit) - the API the wizard, the landing page and the
    audit pack viewer share. Every call goes to kamra.night_audit /
    kamra.api.run_night_audit; the server decides what blocks, what a
    no-show costs and what the pack holds. */

import { call } from "./api"

export type Severity = "block" | "warn" | "info"
export type StepStatus = "pending" | "running" | "done" | "blocked" | "skipped"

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

interface TieOutEvidence {
  category?: 3 | "3" | "1a" | "1b" | "2" | "2-hard"
  approvable?: boolean
  remedy?: string | null
  expected_evidence?: string | null
  fingerprint?: string | null
  reconciliation?: "explained"
  reconciled_timing?: {
    amount: number
    proof: string
    fingerprint: string
    items: { reason: string; pos_invoice: string; consolidated_invoice: string; amount: number }[]
  }
}

export interface ControlTieOutSummary extends TieOutEvidence {
  ok?: boolean
  status: "Balanced" | "Variance" | "Unverified" | string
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
  reconciling_items?: {
    outlet?: string
    pos_invoice?: string
    till?: string | null
    pos_closing_entry?: string | null
    sales_invoice?: string | null
    reason: string
  }[]
  total_variance?: number
  error_code?: string
  reason?: string
  controls?: ControlTieOutRow[]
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
  property: string
  property_name: string
  business_date: string
  property_now: string
  arrivals_pending: number
  departures_pending: number
  open_cashiers: number
  unverified_checks?: Pick<Check, "key" | "title" | "severity" | "action" | "unverified">[]
  open_pos_bills: number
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

export const rebuildAuditPack = (audit: string) =>
  call<PackResponse>("kamra.night_audit.rebuild_audit_pack", { audit })

export const recoverStuckBusinessDate = (property: string) =>
  call<{ ok: boolean; audit: string; business_date: string; next_business_date: string }>(
    "kamra.night_audit.recover_stuck_business_date",
    { property },
  ).then(businessDateChanged)
