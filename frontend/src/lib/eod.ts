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

export interface UnmatchedVoucher {
  bucket_key?: string | null
  bucket_label?: string | null
  account?: string | null
  voucher_type: string
  voucher_no: string
  posting_date?: string | null
  party_type?: string | null
  party?: string | null
  amount: number
  reason: string
}

interface VoucherEvidence {
  unmatched_vouchers?: UnmatchedVoucher[]
  unmatched_vouchers_truncated?: boolean
}

export interface ControlTieOutRow extends VoucherEvidence {
  key: string
  label: string
  account?: string
  subledger_balance: number
  gl_balance: number
  ple_balance?: number
  variance: number
  status: "Balanced" | "Variance" | "Unverified" | string
}

const unmatchedVoucherReasons = new Set([
  "unlinked_payment_entry",
  "manual_journal_entry",
  "voucher_amount_mismatch",
  "unlinked_gl_posting",
])

const optionalVoucherStringKeys = [
  "bucket_key",
  "bucket_label",
  "account",
  "posting_date",
  "party_type",
  "party",
] as const

export function unmatchedVouchers(summary?: ControlTieOutSummary | null): UnmatchedVoucher[] {
  if (!summary || summary.figures_hidden) return []
  const unique = new Map<string, UnmatchedVoucher>()
  function collect(items?: UnmatchedVoucher[], row?: ControlTieOutRow) {
    if (!Array.isArray(items)) return
    for (const item of items.slice(0, 25)) {
      if (!item || typeof item !== "object" || !Number.isFinite(item.amount) ||
          ![item.voucher_type, item.voucher_no].every(v => typeof v === "string" && v.trim()) ||
          typeof item.reason !== "string" || !unmatchedVoucherReasons.has(item.reason) ||
          optionalVoucherStringKeys.some(k => item[k] !== undefined && typeof item[k] !== "string")) continue
      const voucher = row ? {
        ...item, bucket_key: item.bucket_key ?? row.key, bucket_label: item.bucket_label ?? row.label,
        account: item.account ?? row.account,
      } : item
      const key = JSON.stringify([voucher.bucket_key, voucher.voucher_type, voucher.voucher_no, voucher.reason])
      if (!unique.has(key)) unique.set(key, voucher)
    }
  }
  collect(summary.unmatched_vouchers)
  if (!unique.size && Array.isArray(summary.controls)) {
    for (const row of summary.controls) collect(row?.unmatched_vouchers, row)
  }
  return [...unique.values()]
}

const voucherRoutes = new Map([
  ["Payment Entry", "payment-entry"], ["Journal Entry", "journal-entry"],
  ["Sales Invoice", "sales-invoice"], ["POS Invoice", "pos-invoice"],
  ["Purchase Invoice", "purchase-invoice"],
])

export function erpVoucherUrl(voucherType?: string, voucherNo?: string): string | null {
  const route = voucherRoutes.get(voucherType ?? "")
  const id = typeof voucherNo === "string" && voucherNo.trim()
  if (!route || !id || id === "." || id === "..") return null
  try {
    return `/app/${route}/${encodeURIComponent(id)}`
  } catch {
    return null // Invalid UTF-16 in a saved identifier.
  }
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

export interface ControlTieOutSummary extends TieOutEvidence, VoucherEvidence {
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

export type CloseWindowState =
  | "catching_up"
  | "eligible"
  | "early_blocked"
  | "early_override_eligible"
  | "future_blocked"
  | "stuck_date"

export interface EarlyCloseReasonOption {
  code: string
  label: string
}

export const DEFAULT_EARLY_CLOSE_REASONS: EarlyCloseReasonOption[] = [
  { code: "SEASONAL_SHUTDOWN", label: "Seasonal / temporary property closure" },
  { code: "EMERGENCY_EARLY_CLOSE", label: "Emergency / force majeure early close" },
  { code: "PROPERTY_TRANSFER_CUTOVER", label: "Ownership transfer / system cutover" },
  { code: "AUDIT_CORRECTION_APPROVED", label: "Finance-approved audit alignment" },
  { code: "OTHER", label: "Other (explain in rationale)" },
]

export interface LastClosedAudit {
  audit: string
  business_date: string
  status: string
  run_trigger?: string | null
  run_by?: string | null
  run_by_name?: string | null
  closed_at_utc?: string | null
  closed_at_property_local?: string | null
  elapsed_minutes: number
  room_charges_posted: number
  amount_posted?: number | null
  currency?: string | null
  no_shows_flagged: number
  exceptions: number
  has_pack: boolean
  early_close_override: boolean
}

export interface CloseWindow {
  state: CloseWindowState
  expected_business_date: string
  earliest_manual_close_time: string
  earliest_manual_close_at_local: string
  earliest_manual_close_at_utc: string
  cooldown_minutes: number
  cooldown_until_local: string | null
  cooldown_until_utc: string | null
  eligible_at_local: string
  eligible_at_utc: string
  seconds_until_eligible: number
  policy_source: "company_floor" | "property_setting" | "default" | string
  recently_closed: boolean
  recently_closed_window_minutes: number
  auto_audit_enabled: boolean
  auto_audit_next_run_local: string | null
  early_close_override_allowed: boolean
  early_close_reason_codes: EarlyCloseReasonOption[]
}

export interface DayCloseRefusalExpected {
  current_business_date?: string
  closed_audit?: string
  closed_trigger?: string
  closed_at_local?: string
  eligible_at_local?: string
  cooldown_until_local?: string | null
  auto_audit_next_run_local?: string | null
  property_date?: string
  retry_after_ms?: number
  confirm_business_date?: string
  min_length?: number
  allowed_reason_codes?: string[]
  format?: string
  [key: string]: unknown
}

export interface DayCloseRefusal {
  rule_id: string
  reason_code: string
  stage: string
  recoverable: boolean
  retryable: boolean
  message: string
  field?: string
  expected?: DayCloseRefusalExpected
  last_closed_audit?: LastClosedAudit | null
  close_window?: CloseWindow | null
}

const DAY_CLOSE_RULE_DEFAULTS: Record<string, { reason_code: string; stage: string; recoverable: boolean; retryable: boolean }> = {
  "HSP-NA-010": { reason_code: "HSP-NA-DATE-REQUIRED", stage: "mandatory", recoverable: true, retryable: false },
  "HSP-NA-011": { reason_code: "HSP-NA-DATE-CONFLICT", stage: "optimistic_lock_conflict", recoverable: true, retryable: false },
  "HSP-NA-012": { reason_code: "HSP-NA-EARLY-CLOSE-BLOCKED", stage: "controller_validate", recoverable: false, retryable: false },
  "HSP-NA-013": { reason_code: "HSP-NA-EARLY-OVERRIDE-DENIED", stage: "permission_doctype", recoverable: false, retryable: false },
  "HSP-NA-014": { reason_code: "HSP-NA-EARLY-REASON-REQUIRED", stage: "mandatory", recoverable: true, retryable: false },
  "HSP-NA-015": { reason_code: "HSP-NA-FUTURE-DATE-BLOCKED", stage: "controller_validate", recoverable: false, retryable: false },
  "HSP-NA-016": { reason_code: "HSP-NA-LOCK-BUSY", stage: "optimistic_lock_conflict", recoverable: true, retryable: true },
  "HSP-NA-017": { reason_code: "HSP-NA-POLICY-BOUNDS", stage: "controller_validate", recoverable: true, retryable: false },
  "HSP-NA-018": { reason_code: "HSP-NA-CONFIRM-DATE-MISMATCH", stage: "controller_validate", recoverable: true, retryable: false },
}

function asDayCloseRefusal(raw: unknown): DayCloseRefusal | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null
  const r = raw as Record<string, unknown>
  const rule_id = typeof r.rule_id === "string" ? r.rule_id.trim() : ""
  const reason_code = typeof r.reason_code === "string" ? r.reason_code.trim() : ""
  if (!rule_id && !reason_code) return null
  const defaults = DAY_CLOSE_RULE_DEFAULTS[rule_id]
  return {
    rule_id: rule_id || reason_code,
    reason_code: reason_code || defaults?.reason_code || rule_id,
    stage: typeof r.stage === "string" ? r.stage : defaults?.stage ?? "controller_validate",
    recoverable: typeof r.recoverable === "boolean" ? r.recoverable : defaults?.recoverable ?? true,
    retryable: typeof r.retryable === "boolean" ? r.retryable : defaults?.retryable ?? false,
    message: typeof r.message === "string" ? r.message : "",
    ...(typeof r.field === "string" ? { field: r.field } : {}),
    ...(r.expected && typeof r.expected === "object" && !Array.isArray(r.expected)
      ? { expected: r.expected as DayCloseRefusalExpected }
      : {}),
    ...(r.last_closed_audit && typeof r.last_closed_audit === "object" && !Array.isArray(r.last_closed_audit)
      ? { last_closed_audit: r.last_closed_audit as LastClosedAudit }
      : r.last_closed_audit === null
        ? { last_closed_audit: null }
        : {}),
    ...(r.close_window && typeof r.close_window === "object" && !Array.isArray(r.close_window)
      ? { close_window: r.close_window as CloseWindow }
      : r.close_window === null
        ? { close_window: null }
        : {}),
  }
}

/** Extract structured day_close_refusal metadata attached by kamra/day_close_guard.py
 *  from an API error (preferred: response.day_close_refusal; fallback: coded message). */
export function parseDayCloseRefusal(err: unknown): DayCloseRefusal | null {
  if (!err || typeof err !== "object") return null
  const candidate = err as { day_close_refusal?: unknown; body?: unknown; message?: unknown }
  const direct = asDayCloseRefusal(candidate.day_close_refusal)
  if (direct) return direct

  let parsedBody: Record<string, unknown> | null = null
  if (typeof candidate.body === "string" && candidate.body.trim()) {
    try {
      const json = JSON.parse(candidate.body) as Record<string, unknown>
      if (json && typeof json === "object") {
        parsedBody = json
        const fromBody = asDayCloseRefusal(json.day_close_refusal)
        if (fromBody) return fromBody
        if (json.message && typeof json.message === "object") {
          const nested = asDayCloseRefusal((json.message as Record<string, unknown>).day_close_refusal)
          if (nested) return nested
        }
      }
    } catch {
      /* non-JSON body */
    }
  }

  // Fallback for proxies/mocks that strip top-level day_close_refusal but preserve the coded message.
  const texts: string[] = []
  if (typeof candidate.message === "string") texts.push(candidate.message)
  if (parsedBody && typeof parsedBody.exception === "string") texts.push(parsedBody.exception)
  if (parsedBody && typeof parsedBody._server_messages === "string") {
    try {
      const entries = JSON.parse(parsedBody._server_messages) as unknown[]
      if (Array.isArray(entries)) {
        for (const entry of entries) {
          if (typeof entry === "string") {
            try {
              const parsed = JSON.parse(entry) as { message?: unknown } | string
              if (typeof parsed === "string") {
                texts.push(parsed)
              } else if (typeof parsed?.message === "string") {
                texts.push(parsed.message)
              } else {
                texts.push(entry)
              }
            } catch {
              texts.push(entry)
            }
          } else if (entry && typeof entry === "object" && typeof (entry as { message?: unknown }).message === "string") {
            texts.push((entry as { message: string }).message)
          }
        }
      }
    } catch {
      /* ignore malformed _server_messages envelope */
    }
  }
  const matchRefusalText = (raw: string, sanitizedMessage?: string): DayCloseRefusal | null => {
    const match = /\b(HSP-NA-01[0-8])\b/.exec(raw)
    if (match) {
      const ruleId = match[1]
      const meta = DAY_CLOSE_RULE_DEFAULTS[ruleId]
      return {
        rule_id: ruleId,
        reason_code: meta.reason_code,
        stage: meta.stage,
        recoverable: meta.recoverable,
        retryable: meta.retryable,
        message: sanitizedMessage ?? raw,
      }
    }
    const reasonMatch = Object.entries(DAY_CLOSE_RULE_DEFAULTS).find(([, meta]) => raw.includes(meta.reason_code))
    if (reasonMatch) {
      const [ruleId, meta] = reasonMatch
      return {
        rule_id: ruleId,
        reason_code: meta.reason_code,
        stage: meta.stage,
        recoverable: meta.recoverable,
        retryable: meta.retryable,
        message: sanitizedMessage ?? raw,
      }
    }
    return null
  }
  for (const text of texts) {
    const matched = matchRefusalText(text)
    if (matched) return matched
  }
  if (parsedBody && parsedBody.exc !== undefined) {
    const excList: string[] = []
    if (typeof parsedBody.exc === "string") {
      try {
        const parsedExc = JSON.parse(parsedBody.exc) as unknown
        if (Array.isArray(parsedExc)) {
          for (const item of parsedExc) if (typeof item === "string") excList.push(item)
        } else if (typeof parsedExc === "string") {
          excList.push(parsedExc)
        }
      } catch {
        excList.push(parsedBody.exc)
      }
    } else if (Array.isArray(parsedBody.exc)) {
      for (const item of parsedBody.exc) if (typeof item === "string") excList.push(item)
    }
    for (const trace of excList) {
      const lines = trace.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
      const tail = lines[lines.length - 1] ?? ""
      const codeMatch = /\b(HSP-NA-01[0-8])\b/.exec(trace)
      const concise =
        codeMatch && tail.includes(codeMatch[1])
          ? tail.slice(tail.indexOf(codeMatch[1]))
          : codeMatch
            ? `${codeMatch[1]}: ${DAY_CLOSE_RULE_DEFAULTS[codeMatch[1]].reason_code}`
            : ""
      const matched = matchRefusalText(trace, concise || undefined)
      if (matched) {
        if (!concise) matched.message = `${matched.rule_id}: ${matched.reason_code}`
        return matched
      }
    }
  }
  return null
}

export function isDateConflictRefusal(refusal: DayCloseRefusal | null): boolean {
  return Boolean(refusal && (refusal.rule_id === "HSP-NA-011" || refusal.reason_code === "HSP-NA-DATE-CONFLICT"))
}

export function isLockBusyRefusal(refusal: DayCloseRefusal | null): boolean {
  return Boolean(refusal && (refusal.rule_id === "HSP-NA-016" || refusal.reason_code === "HSP-NA-LOCK-BUSY"))
}

/** Resolve the close-window state from server-authoritative close_window, falling back
 *  only for legacy payloads that predate K-DAYCLOSE-1. */
export function effectiveCloseWindowState(source: {
  business_date: string
  server_date?: string
  property_date?: string
  stuck_date?: unknown
  close_window?: CloseWindow | null
}): CloseWindowState {
  if (source.close_window?.state) return source.close_window.state
  if (source.stuck_date) return "stuck_date"
  const refDate = source.property_date || source.server_date
  if (refDate && source.business_date > refDate) return "future_blocked"
  if (refDate && source.business_date < refDate) return "catching_up"
  return "eligible"
}

/** Civil YYYY-MM-DD date arithmetic in pure UTC so DST/browser timezone never shifts days. */
export function addCivilDays(isoDate: string, days: number): string {
  const m = /^(\d{4})-(\d\d)-(\d\d)/.exec(String(isoDate || ""))
  if (!m) return isoDate
  const dt = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]) + days))
  const y = dt.getUTCFullYear()
  const mo = String(dt.getUTCMonth() + 1).padStart(2, "0")
  const d = String(dt.getUTCDate()).padStart(2, "0")
  return `${y}-${mo}-${d}`
}

/** Extract HH:MM from a property-local ISO or space-separated timestamp without browser TZ shift. */
export function extractLocalTime(iso?: string | null): string {
  const m = /[T ](\d\d:\d\d)/.exec(String(iso ?? ""))
  return m ? m[1] : ""
}

/** Extract YYYY-MM-DD from a property-local ISO or space-separated timestamp. */
export function extractLocalDate(iso?: string | null): string {
  const m = /^(\d{4}-\d\d-\d\d)/.exec(String(iso ?? ""))
  return m ? m[1] : ""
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
  property_timezone?: string
  property_date?: string
  currency?: string
  currency_symbol?: string
  business_date: string
  /** Property's open BD (may still equal a closed audit day when stuck). */
  open_business_date?: string
  server_date: string
  server_time: string
  property_now: string
  property_now_utc?: string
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
  last_closed_audit?: LastClosedAudit | null
  close_window?: CloseWindow | null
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
  property_timezone?: string
  property_date?: string
  currency?: string
  currency_symbol?: string
  business_date: string
  property_now: string
  property_now_utc?: string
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
  last_closed_audit?: LastClosedAudit | null
  close_window?: CloseWindow | null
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
  default_print_orientation?: "auto" | "landscape" | "portrait"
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

export interface RunNightAuditParams {
  business_date: string
  expected_business_date?: string
  acknowledge?: string[]
  note?: string
  expected_evidence?: string
  early_close_override?: 0 | 1 | boolean
  early_close_reason_code?: string
  early_close_rationale?: string
  confirm_business_date?: string
}

export const runNightAudit = (property: string, close: RunNightAuditParams) => {
  const { early_close_override, expected_business_date, ...rest } = close
  return call<{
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
    closed_at_utc?: string
    closed_at_property_local?: string
    early_close_override?: boolean
    early_close_reason_code?: string
  }>("kamra.api.run_night_audit", {
    property,
    ...rest,
    expected_business_date: expected_business_date ?? close.business_date,
    ...(early_close_override ? { early_close_override: 1 } : {}),
  }).then(businessDateChanged)
}

export const auditHistory = (property: string, limit = 60, from_date?: string, to_date?: string) =>
  call<RunRow[]>("kamra.night_audit.night_audit_history", {
    property, limit, from_date: from_date || undefined, to_date: to_date || undefined,
  })

export const auditPack = (audit: string) =>
  call<PackResponse>("kamra.night_audit.night_audit_pack", { audit })

export const rebuildAuditPack = (audit: string, rebuild_reason?: string) =>
  call<PackResponse>("kamra.night_audit.rebuild_audit_pack", { audit, rebuild_reason })

export const recoverStuckBusinessDate = (property: string, expectedBusinessDate?: string) =>
  call<{ ok: boolean; audit: string; business_date: string; next_business_date: string }>(
    "kamra.night_audit.recover_stuck_business_date",
    {
      property,
      ...(expectedBusinessDate ? { expected_business_date: expectedBusinessDate } : {}),
    },
  ).then(businessDateChanged)
