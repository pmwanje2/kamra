import { useMemo } from "react"
import { isPhoneComplete } from "./phone"
import { roundMoney, type Choice } from "./money"
import type { BookingInitial } from "../AppShell"
import type { BookingOptions, Quote, TaxBasis } from "./api"
import { parseDate, shiftDate, todayPlus } from "./stay"

export interface FixedRate {
  amount: number
  currency: string
  basis: "gross" | "net"
  reason_code: string
  note: string
  confirm_variance?: boolean
  confirm_variance_key?: string
}
export interface PriceCurrency {
  currency: string
  status: string
  rate?: number
  date?: string | null
  rate_date?: string | null
  age_days?: number | null
  stale?: boolean
}
export interface Options extends Omit<BookingOptions, "room_types"> {
  room_types: (BookingOptions["room_types"][number] & {
    bed_type?: string | null
    room_type_code?: string | null
  })[]
  default_room_type?: string | null
  price_currencies?: PriceCurrency[]
  salutations?: (Choice | string)[]
  origin_codes?: (Choice | string)[]
  reservation_statuses?: (Choice | string)[]
  statuses?: string[]
  sources?: (Choice | string)[]
  fixed_rate_reason_codes?: RateReason[]
  desk_rate_raise_limit_pct?: number
  rate_variance_confirm_pct?: number
  fx_stale_warning_days?: number
  rates_include_tax?: boolean
  tax_basis?: TaxBasis | null
  assign_room_on_booking?: boolean
}
export interface RateReason {
  name: string
  code?: string
  description: string
  requires_supervisor?: number | boolean
}
export interface Approval {
  needs_supervisor?: boolean
  approval_waived_by_policy?: boolean
  supervisors?: { user: string; full_name: string }[]
}
export interface Preview extends Approval {
  currency?: string
  amount?: number
  basis?: "gross" | "net"
  home_currency?: string
  total_quote_currency?: number
  total_home?: number
  cut_pct?: number
  nightly?: { entry: number; published: number }[]
  fx_rate?: number
  fx_date?: string | null
  raise_limit_pct?: number
  raise_pct?: number
  raise_allowed?: boolean
  variance_pct?: number | null
  rate_variance_confirm_pct?: number
  needs_variance_confirmation?: boolean
  variance_published_home?: number
  variance_entry_home?: number
  message?: string
}
export function choices(rows?: (Choice | string)[]): Choice[] {
  return (rows ?? []).map((row) => (typeof row === "string" ? { value: row, label: row } : row))
}
export type QuickQuote = Quote & {
  fixed_rate?: Preview
  discount_governance?: (NonNullable<Quote["discount_governance"]> & Approval) | null
  comp_governance?: (NonNullable<Quote["comp_governance"]> & Approval) | null
  restriction?: NonNullable<Quote["restriction"]> & Approval & { can_override_restrictions?: boolean }
}
export interface Line {
  id: number
  room_type: string
  room: string
  rate_plan: string
  meal_plan: string
  adults: number
  children: number
  fixed_rate?: FixedRate
  supervisor: string
  pin: string
  restrictionReason?: string
  restrictionUser?: string
  restrictionPin?: string
  restrictionKey?: string
  roomStatus?: string
  dirtyRoomReason?: string
  dirtyRoomSupervisor?: string
  dirtyRoomPin?: string
}
export function newStay(initial: BookingInitial & { email?: string }) {
  const date = initial.date || todayPlus(0)
  const first: Line = {
    id: 1,
    room_type: initial.room_type || "",
    room: initial.room || "",
    adults: initial.adults ?? 2,
    children: initial.children ?? 0,
    rate_plan: "",
    meal_plan: "",
    supervisor: "",
    pin: "",
  }
  return {
    mode: initial.walkIn ? "Walk-in" : "Confirm",
    check_in_date: date,
    check_out_date: shiftDate(date, initial.nights || 1),
    check_in_time: "",
    check_out_time: "",
    rooms: [first],
    status: "Confirmed",
    source: "",
    guest: initial.guest || "",
    guest_name: initial.guest_name || "",
    salutation: initial.salutation || "",
    phone: initial.phone || "",
    email: initial.email || "",
    compSupervisor: "",
    compPin: "",
    staff_beneficiary: "",
    vip: false,
    company: "",
    travel_agent: "",
    group_name: "",
    notes: "",
    market_segment: "",
    eta: "",
    id_number: "",
    id_type: "",
    payment_mode: "",
    payment_amount: 0,
    payment_reference: "",
    currency: "",
    quote_id: "",
    discount_value: 0,
    discount_reason: "",
    hold_expires_on: initial.hold_expires_on || "",
  }
}

export function formatLocalDateTimeInput(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0")
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function parseCheckInTimeHM(raw?: string | null): [number, number] {
  const m = String(raw ?? "").trim().match(/^(\d{1,2}):(\d{2})/)
  if (m) {
    const h = Number(m[1])
    const min = Number(m[2])
    if (h >= 0 && h < 24 && min >= 0 && min < 60) return [h, min]
  }
  return [14, 0]
}

/**
 * Mirror server `desk_hold_expiry` default clamping so the pre-filled UI default
 * is always accepted by the server:
 * - arrival >= now + 5m: cap default at min(arrival, now + 10080m)
 * - arrival < now + 5m (same-day near/late arrival): cap at min(now + 10080m, max(23:59 on arrival date, now + 5m))
 */
export function defaultHoldExpiresOn(
  options: Options | null,
  now?: Date,
  checkInDate?: string,
): string {
  const rawMinutes = Number(options?.hold_minutes ?? 120)
  const mins = Number.isFinite(rawMinutes) ? Math.max(5, Math.min(10080, Math.round(rawMinutes))) : 120
  let base: Date
  if (now) {
    base = new Date(now.getTime())
  } else if (options?.property?.local_datetime) {
    const m = options.property.local_datetime.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/)
    base = m
      ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), Number(m[6] || 0))
      : new Date()
  } else {
    base = new Date()
  }
  // datetime-local is minute-precision; round up partial seconds so default is never behind server now + 5m
  if (base.getSeconds() > 0 || base.getMilliseconds() > 0) {
    base.setMinutes(base.getMinutes() + 1, 0, 0)
  } else {
    base.setSeconds(0, 0)
  }

  const minMs = base.getTime() + 5 * 60_000
  const maxCapMs = base.getTime() + 10080 * 60_000
  const rawDefaultMs = base.getTime() + mins * 60_000

  let upperCapMs = maxCapMs
  const ciMatch = String(checkInDate ?? "").match(/^(\d{4})-(\d{2})-(\d{2})/)
  if (ciMatch) {
    const ciY = Number(ciMatch[1])
    const ciM = Number(ciMatch[2]) - 1
    const ciD = Number(ciMatch[3])
    const [h, min] = parseCheckInTimeHM(options?.property?.checkin_time)
    const arrivalMs = new Date(ciY, ciM, ciD, h, min, 0, 0).getTime()
    const endOfArrivalDayMs = new Date(ciY, ciM, ciD, 23, 59, 0, 0).getTime()
    if (arrivalMs < minMs) {
      upperCapMs = Math.min(maxCapMs, Math.max(endOfArrivalDayMs, minMs))
    } else if (arrivalMs < maxCapMs) {
      upperCapMs = arrivalMs
    }
  }

  return formatLocalDateTimeInput(new Date(Math.min(rawDefaultMs, upperCapMs)))
}

/**
 * Format a hold expiry timestamp for compact UI badges:
 * - Same calendar date as referenceDate (default local today): "HH:MM"
 * - Different calendar date (multi-day holds up to 7 days): "<short date> HH:MM"
 */
export function formatHoldUntil(
  iso?: string | null,
  referenceDate?: string,
  dateLocale?: string | string[],
): string {
  if (!iso) return ""
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})/)
  if (!m) {
    const fallback = String(iso).match(/(\d{2}:\d{2})/)
    return fallback ? fallback[1] : ""
  }
  const datePart = `${m[1]}-${m[2]}-${m[3]}`
  const timePart = m[4]
  const today = referenceDate || todayPlus(0)
  if (datePart === today) return timePart
  const dt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))
  const dayLabel = dt.toLocaleDateString(dateLocale || undefined, { day: "numeric", month: "short" })
  return `${dayLabel} ${timePart}`
}

export function formatHoldExpiryForServer(value?: string | null): string | undefined {
  const raw = (value ?? "").trim()
  if (!raw) return undefined
  const normalized = raw.replace("T", " ")
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(normalized)) return `${normalized}:00`
  return normalized
}
export type Stay = ReturnType<typeof newStay>
export function usePriceCurrencies(options: Options | null, home: string) {
  return useMemo(
    () => options?.price_currencies ?? [{ currency: home, status: "Available", rate: 1 }],
    [options, home],
  )
}
export function fixedQuoteArgs(f?: FixedRate) {
  return f
    ? {
        fixed_rate_amount: f.amount,
        fixed_rate_currency: f.currency,
        fixed_rate_basis: f.basis,
        fixed_rate_reason_code: f.reason_code || undefined,
      }
    : {}
}
export function fixedArgs(f?: FixedRate) {
  return f
    ? {
        ...fixedQuoteArgs(f),
        fixed_rate_note: f.note || undefined,
        ...(f.confirm_variance ? { fixed_rate_confirm_variance: 1 as const } : {}),
      }
    : {}
}
export function sharedRateReason(rates: (FixedRate | undefined)[]) {
  const first = rates[0]
  if (!first) return {}
  return {
    fixed_rate_reason_code: rates.every((f) => f?.reason_code === first.reason_code)
      ? first.reason_code || undefined
      : undefined,
    fixed_rate_note: rates.every((f) => f?.note === first.note) ? first.note || undefined : undefined,
  }
}
export function needsRateReason(p?: Preview) {
  return (
    (p?.cut_pct ?? 0) > 0 || (p?.raise_pct ?? 0) > 0 || !!p?.nightly?.some((n) => n.entry !== n.published)
  )
}
export function isMatchingRatePreview(
  preview: Preview | undefined,
  currency: string,
  fixedRate?: FixedRate,
): boolean {
  if (!preview) return false
  if (fixedRate && !(Number.isFinite(Number(fixedRate.amount)) && Number(fixedRate.amount) > 0)) return false
  if (
    preview.currency &&
    currency &&
    preview.currency.trim().toUpperCase() !== currency.trim().toUpperCase()
  ) {
    return false
  }
  if (fixedRate) {
    if (preview.basis && fixedRate.basis && preview.basis !== fixedRate.basis) {
      return false
    }
    if (preview.amount != null && Number.isFinite(Number(preview.amount))) {
      const cur = currency || fixedRate.currency || ""
      const previewCur = preview.currency || cur
      const entered = roundMoney(Number(fixedRate.amount), cur)
      const quoted = roundMoney(Number(preview.amount), previewCur)
      if (Math.abs(entered - quoted) > 1e-6) {
        return false
      }
    }
  }
  return true
}
export function publishedHomeRate(args: {
  home: string
  quote?: QuickQuote | null
  lastPreview?: Preview | null
  datedPlan?: {
    agreed_rate?: number | null
    room_total?: number
    tariff?: { property_currency?: string } | null
  } | null
  datedNights?: { rate: number }[] | null
  roomTypeBasePrice?: number | null
}): number | undefined {
  const homeCode = args.home.trim().toUpperCase()
  const positive = (n: unknown): number | undefined => {
    const v = Number(n)
    return Number.isFinite(v) && v > 0 ? v : undefined
  }
  const sameHome = (cur?: string | null) => !cur || !homeCode || cur.trim().toUpperCase() === homeCode

  const liveFr = args.quote?.fixed_rate
  if (liveFr) {
    if (!sameHome(liveFr.home_currency)) return undefined
    const pub = positive(liveFr.nightly?.[0]?.published)
    if (pub != null) return pub
  }

  const q = args.quote
  if (q && !q.fixed_rate) {
    if (!sameHome(q.property_currency)) return undefined
    if (q.tariff && sameHome(q.tariff.property_currency)) {
      const agreed = positive(q.agreed_rate)
      if (agreed != null) return agreed
    }
    const nights = Math.max(1, q.nightly?.length || q.nights || 1)
    const fromBaseTotal = q.room_base_total != null ? positive(q.room_base_total / nights) : undefined
    if (fromBaseTotal != null) return fromBaseTotal
    const fromNight = positive(q.nightly?.[0]?.base_rate ?? q.nightly?.[0]?.rate)
    if (fromNight != null) return fromNight
    const fromRoomTotal = q.room_total != null ? positive(q.room_total / nights) : undefined
    if (fromRoomTotal != null) return fromRoomTotal
    if (q.room_base_total === 0 || q.room_total === 0) return undefined
  }

  if (args.lastPreview && sameHome(args.lastPreview.home_currency)) {
    const pub = positive(args.lastPreview.nightly?.[0]?.published)
    if (pub != null) return pub
  }

  const plan = args.datedPlan
  const datedCount = Math.max(1, args.datedNights?.length || 1)
  if (plan && (!plan.tariff || sameHome(plan.tariff.property_currency))) {
    const fromPlan =
      positive(plan.agreed_rate) ?? (plan.room_total != null ? positive(plan.room_total / datedCount) : undefined)
    if (fromPlan != null) return fromPlan
  }
  const fromDatedNight = positive(args.datedNights?.[0]?.rate)
  if (fromDatedNight != null) return fromDatedNight

  return positive(args.roomTypeBasePrice)
}
export function fixedRateApproval(
  preview: Preview | undefined, reason?: RateReason, canSetRate = false,
): Approval | undefined {
  if (preview && !canSetRate && reason?.requires_supervisor && !preview.approval_waived_by_policy) {
    return { ...preview, needs_supervisor: true }
  }
  return preview
}
export function signOffMissing(g: Approval | null | undefined, user: string, pin: string) {
  return (
    !!g?.needs_supervisor &&
    !(pin.trim() && g.supervisors?.some((s) => s.user === user))
  )
}
export interface RateVarianceInfo {
  threshold: number
  variancePct: number | null
  entryHome: number
  publishedHome: number
  needsConfirmation: boolean
}

function varianceRatioPct(entry: number, published: number): number {
  if (!Number.isFinite(entry) || entry <= 0) return Number.POSITIVE_INFINITY
  if (!Number.isFinite(published) || published <= 0) return Number.POSITIVE_INFINITY
  return entry >= published
    ? ((entry - published) / published) * 100
    : ((published - entry) / entry) * 100
}

export function varianceConfirmKey(
  f: Pick<FixedRate, "amount" | "currency" | "basis">,
  variance: Pick<RateVarianceInfo, "entryHome" | "publishedHome">,
): string {
  const cur = (f.currency || "").trim().toUpperCase()
  return JSON.stringify([cur, roundMoney(Number(f.amount), cur), f.basis, variance.entryHome, variance.publishedHome])
}

export function isVarianceConfirmed(
  f: FixedRate,
  variance: Pick<RateVarianceInfo, "entryHome" | "publishedHome">,
): boolean {
  if (!f.confirm_variance) return false
  if (!f.confirm_variance_key) return true
  return f.confirm_variance_key === varianceConfirmKey(f, variance)
}

export function rateVarianceInfo(
  preview?: Preview,
  rateVarianceConfirmPct?: number,
): RateVarianceInfo | null {
  if (!preview) return null
  const rawThreshold =
    preview.rate_variance_confirm_pct != null && Number.isFinite(preview.rate_variance_confirm_pct)
      ? preview.rate_variance_confirm_pct
      : rateVarianceConfirmPct != null && Number.isFinite(rateVarianceConfirmPct)
        ? rateVarianceConfirmPct
        : 0
  const threshold = rawThreshold > 0 ? rawThreshold : 0
  const hasExplicitVariancePct = preview.variance_pct !== undefined
  let variancePct: number | null | undefined =
    preview.variance_pct === null
      ? null
      : preview.variance_pct != null && Number.isFinite(preview.variance_pct)
        ? preview.variance_pct
        : undefined
  let entryHome =
    preview.variance_entry_home != null && Number.isFinite(preview.variance_entry_home)
      ? preview.variance_entry_home
      : preview.nightly?.[0]?.entry
  let publishedHome =
    preview.variance_published_home != null && Number.isFinite(preview.variance_published_home)
      ? preview.variance_published_home
      : preview.nightly?.[0]?.published

  let maxRatio = -1
  let hasPositive = false
  let hasZeroPublished = false
  let zeroEntry: number | undefined

  if (preview.nightly?.length) {
    for (const night of preview.nightly) {
      if (!Number.isFinite(night.entry) || night.entry <= 0) continue
      if (Number.isFinite(night.published) && night.published > 0) {
        const ratio = varianceRatioPct(night.entry, night.published)
        const signedPct = ((night.entry - night.published) / night.published) * 100
        if (!hasPositive || ratio > maxRatio) {
          hasPositive = true
          maxRatio = ratio
          if (!hasExplicitVariancePct) {
            variancePct = signedPct
            entryHome = night.entry
            publishedHome = night.published
          }
        }
      } else if (Number.isFinite(night.published) && night.published <= 0) {
        hasZeroPublished = true
        if (zeroEntry === undefined) zeroEntry = night.entry
      }
    }
  } else if (entryHome !== undefined && publishedHome !== undefined && Number.isFinite(entryHome) && entryHome > 0) {
    if (Number.isFinite(publishedHome) && publishedHome > 0) {
      hasPositive = true
      maxRatio = varianceRatioPct(entryHome, publishedHome)
    } else if (Number.isFinite(publishedHome) && publishedHome <= 0) {
      hasZeroPublished = true
      zeroEntry = entryHome
    }
  }

  if (hasZeroPublished && (!hasPositive || maxRatio <= threshold)) {
    if (!hasExplicitVariancePct) {
      variancePct = null
      publishedHome = 0
      if (zeroEntry !== undefined) entryHome = zeroEntry
    }
  }

  if (entryHome === undefined || publishedHome === undefined) {
    return null
  }
  if (variancePct === undefined) {
    if (publishedHome <= 0 && entryHome > 0) {
      variancePct = null
    } else if (publishedHome > 0) {
      variancePct = ((entryHome - publishedHome) / publishedHome) * 100
    } else {
      return null
    }
  }

  const ratioForCheck =
    hasZeroPublished
      ? Number.POSITIVE_INFINITY
      : hasPositive
        ? maxRatio
        : varianceRatioPct(entryHome, publishedHome)
  const needsConfirmation =
    preview.needs_variance_confirmation !== undefined
      ? Boolean(preview.needs_variance_confirmation)
      : threshold > 0 && ratioForCheck > threshold
  return {
    threshold,
    variancePct,
    entryHome,
    publishedHome,
    needsConfirmation,
  }
}

export function rateProblem(
  line: Pick<Line, "fixed_rate" | "supervisor" | "pin">,
  p?: Preview,
  reasons: RateReason[] = [],
  canSetRate = false,
  rateVarianceConfirmPct?: number,
) {
  const f = line.fixed_rate
  if (!f) return ""
  if (!(f.amount > 0) || !Number.isFinite(f.amount)) return "Enter a positive nightly rate."
  if (!p || typeof p !== "object" || !isMatchingRatePreview(p, f.currency, f))
    return "Wait for the fixed rate quote."
  const variance = rateVarianceInfo(p, rateVarianceConfirmPct)
  if (variance?.needsConfirmation && !isVarianceConfirmed(f, variance)) {
    return "Confirm the nightly rate amount and currency before booking."
  }
  if (p.raise_allowed === false) return p.message || "Rate exceeds the desk limit."
  const reason = reasons.find((r) => r.name === f.reason_code)
  if (signOffMissing(fixedRateApproval(p, reason, canSetRate), line.supervisor, line.pin)) return "Manager sign-off required."
  if (needsRateReason(p)) {
    if (!reason) return "Pick a reason code for the agreed rate."
    if (reason.requires_supervisor && !f.note.trim()) return "Enter a note for this fixed rate."
  }
  if (!Number.isFinite(p.total_home) || !Number.isFinite(p.total_quote_currency))
    return "Wait for the fixed rate quote."
  return ""
}

export function quickMealRule(options: Options | null | undefined, stay: Stay, line: Line) {
  const ratePlan = line.rate_plan ||
    options?.companies?.find(c => c.name === stay.company)?.negotiated_rate_plan ||
    options?.travel_agents?.find(a => a.name === stay.travel_agent)?.negotiated_rate_plan || ""
  return { ratePlan, ...resolveMealPlanForRatePlan(options, ratePlan, line.meal_plan) }
}

export function quoteArgs(property: string, s: Stay, r: Line, options?: Options | null) {
  return {
    property,
    check_in_date: s.check_in_date,
    check_out_date: s.check_out_date,
    check_in_time: s.rooms.length === 1 ? s.check_in_time || undefined : undefined,
    check_out_time: s.rooms.length === 1 ? s.check_out_time || undefined : undefined,
    company: s.company || undefined,
    travel_agent: s.travel_agent || undefined,
    room_type: r.room_type,
    adults: r.adults,
    children: r.children,
    meal_plan: quickMealRule(options, s, r).mealPlan || undefined,
    rate_plan: r.rate_plan || undefined,
    ...fixedQuoteArgs(r.fixed_rate),
    ...(s.rooms.length === 1 && !r.fixed_rate && s.discount_value
      ? { discount_type: "Percent", discount_value: s.discount_value, discount_reason: s.discount_reason }
      : {}),
  }
}
export function restrictionApprovalKey(
  property: string,
  stay: Stay,
  line: Line,
  restriction?: QuickQuote["restriction"],
  options?: Options | null,
) {
  return JSON.stringify([quoteArgs(property, stay, line, options), restriction])
}
export function bookingRequest(
  property: string,
  s: Stay,
  idempotencyKey?: string,
  quotes: QuickQuote[] = [],
  options?: Options | null,
) {
  const rooms = s.rooms.map((r) => {
    // A group header can carry another room's explicit plan. Keep negotiated terms per room.
    const rule = quickMealRule(options, s, r)
    return {
      room_type: r.room_type,
      room: r.room || undefined,
      rate_plan: rule.ratePlan || undefined,
      meal_plan: rule.mealPlan,
      count: 1,
      adults: r.adults,
      children: r.children,
      ...fixedArgs(r.fixed_rate),
      supervisor_user: r.supervisor || undefined,
      supervisor_pin: r.pin || undefined,
    }
  })
  const guest = {
    guest_name: s.guest_name.trim(),
    phone: s.phone || undefined,
    salutation: s.salutation || undefined,
    company: s.company || undefined,
    travel_agent: s.travel_agent || undefined,
    ...(quotes.some((q) => q.comp_governance?.needs_supervisor)
      ? { comp_supervisor_user: s.compSupervisor, comp_supervisor_pin: s.compPin }
      : {}),
  }
  const holdExpiresOn =
    s.mode === "Hold"
      ? formatHoldExpiryForServer(
          s.hold_expires_on || defaultHoldExpiresOn(options ?? null, undefined, s.check_in_date),
        )
      : undefined
  if (rooms.length > 1)
    return {
      method: "kamra.api.create_group_booking",
      args: {
        property,
        ...guest,
        group_name: s.group_name || guest.guest_name,
        rate_plan: rooms[0].rate_plan,
        status: s.mode === "Hold" ? "Held" : "Confirmed",
        ...(holdExpiresOn ? { hold_expires_on: holdExpiresOn } : {}),
        ...sharedRateReason(s.rooms.map((r) => r.fixed_rate)),
        check_in_date: s.check_in_date,
        check_out_date: s.check_out_date,
        rooms,
      },
    }
  const r = s.rooms[0]
  const args = {
    ...quoteArgs(property, s, r, options),
    ...fixedArgs(r.fixed_rate),
    guest: s.guest || undefined,
    idempotency_key: idempotencyKey,
    ...(quotes[0]?.comp_governance?.require_employee_beneficiary
      ? { staff_beneficiary: s.staff_beneficiary }
      : {}),
    ...(quotes[0]?.restriction?.allowed === false &&
    r.restrictionKey === restrictionApprovalKey(property, s, r, quotes[0].restriction, options)
      ? {
          restriction_override_reason: r.restrictionReason,
          ...(quotes[0].restriction.needs_supervisor !== false && !quotes[0].restriction.approval_waived_by_policy
            ? { restriction_supervisor_user: r.restrictionUser, restriction_supervisor_pin: r.restrictionPin }
            : {}),
          restriction_override_violations: quotes[0].restriction.violations,
        }
      : {}),
    ...guest,
    room: r.room || undefined,
    supervisor_user: r.supervisor || undefined,
    supervisor_pin: r.pin || undefined,
  }
  if (s.mode === "Walk-in")
    return {
      method: "kamra.api.walk_in",
      args: {
        ...args,
        id_type: s.id_type || undefined,
        id_number: s.id_number || undefined,
        payment_mode: s.payment_amount ? s.payment_mode : undefined,
        payment_amount: s.payment_amount,
        payment_reference: s.payment_amount ? s.payment_reference.trim() || undefined : undefined,
        currency: s.currency || undefined,
        quote_id: s.quote_id || undefined,
        ...(r.dirtyRoomReason?.trim()
          ? {
              dirty_room_reason: r.dirtyRoomReason.trim(),
              dirty_room_supervisor_user: r.dirtyRoomSupervisor || undefined,
              dirty_room_supervisor_pin: r.dirtyRoomPin || undefined,
            }
          : {}),
      },
    }
  return {
    method: "kamra.api.create_booking",
    args: {
      ...args,
      email: s.email?.trim() || undefined,
      source: s.source || undefined,
      market_segment: s.market_segment || undefined,
      instructions: s.notes
        ? [{ department: "Front Desk", instruction: s.notes, trace_date: s.check_in_date }]
        : undefined,
      stay_details: s.eta ? { arrival_datetime: s.check_in_date + " " + s.eta } : undefined,
      status: s.mode === "Hold" ? "Held" : s.status,
      ...(holdExpiresOn ? { hold_expires_on: holdExpiresOn } : {}),
    },
  }
}
export function handoff(s: Stay, options?: Options | null) {
  const r = s.rooms[0]
  const nights = stayNights(s.check_in_date, s.check_out_date)
  const first = quickMealRule(options, s, r)
  return {
    room_type: r.room_type,
    room: r.room,
    rate_plan: first.ratePlan,
    meal_plan: first.mealPlan,
    adults: r.adults,
    children: r.children,
    fixed_rate: r.fixed_rate,
    company: s.company,
    travel_agent: s.travel_agent,
    market_segment: s.market_segment,
    group_name: s.group_name,
    extra_rooms: s.rooms.slice(1).map((line) => {
      const rule = quickMealRule(options, s, line)
      return {
        room_type: line.room_type,
        room: line.room,
        adults: line.adults,
        children: line.children,
        rate_plan: rule.ratePlan,
        meal_plan: rule.mealPlan,
        fixed_rate: line.fixed_rate,
        supervisor_user: line.supervisor,
        supervisor_pin: line.pin,
        guest_name: "",
        count: 1,
      }
    }),
    supervisor_user: r.supervisor,
    supervisor_pin: r.pin,
    check_in_time: s.check_in_time,
    check_out_time: s.check_out_time,
    mode: "full",
    status: s.mode === "Hold" ? "Held" : s.status,
    hold_expires_on: s.mode === "Hold" ? s.hold_expires_on : undefined,
    source: s.source,
    notes: s.notes,
    eta: s.eta,
    date: s.check_in_date,
    nights: nights === 0 ? 0 : Math.max(1, nights),
    walkIn: s.mode === "Walk-in",
    guest: s.guest,
    guest_name: s.guest_name,
    phone: s.phone,
    email: s.email,
    salutation: s.salutation,
  }
}
export function preferFull(viewer: string) {
  try {
    return localStorage.getItem("kamra:full-booking:" + viewer) === "1"
  } catch {
    return false
  }
}
export function setPreferFull(viewer: string, value: boolean) {
  try {
    localStorage.setItem("kamra:full-booking:" + viewer, value ? "1" : "0")
  } catch {
    /* storage disabled */
  }
}

export const CHECK_OUT_DATE_ERROR =
  "Check-out must be on or after check-in. Same-day stays need a day-use rate."

export function stayNights(checkIn: string, checkOut: string): number {
  const start = parseDate(checkIn)
  const end = parseDate(checkOut)
  if (!start || !end) return 1
  const startUtc = new Date(0)
  startUtc.setUTCFullYear(start.getFullYear(), start.getMonth(), start.getDate())
  const endUtc = new Date(0)
  endUtc.setUTCFullYear(end.getFullYear(), end.getMonth(), end.getDate())
  return Math.round((endUtc.getTime() - startUtc.getTime()) / 86_400_000)
}

export function planSellsStay(
  plan: { stay_type?: string } | null | undefined,
  nights: number,
): boolean {
  if (!plan || nights < 0) return false
  const stay = plan.stay_type
  return stay === "Overnight and Day Use" || stay === (nights === 0 ? "Day Use" : "Overnight")
}

function isOrdinaryPlan(plan: { rate_category?: string | null; restricted?: boolean }): boolean {
  if (plan.restricted) return false
  const category = (plan.rate_category ?? "").trim().toLowerCase()
  return !category || category === "standard"
}

export function resolveDayUsePlan(
  options: Options | null | undefined,
  currentPlan?: string,
): string | null {
  if (!options) return null
  const plans = options.rate_plans ?? []
  const defaultDayUse = options.default_plan_by_stay_type?.day_use || null
  if (currentPlan) {
    if (defaultDayUse === currentPlan) return currentPlan
    const matched = plans.find((p) => p.name === currentPlan)
    if (matched && planSellsStay(matched, 0)) return currentPlan
  }
  if (defaultDayUse) {
    const listed = plans.find((p) => p.name === defaultDayUse)
    if (!listed || !listed.stay_type || planSellsStay(listed, 0)) return defaultDayUse
  }
  const ordinaryDefault = plans.find((p) => p.is_default && isOrdinaryPlan(p) && planSellsStay(p, 0))
  if (ordinaryDefault) return ordinaryDefault.name
  const ordinaryDedicated = plans.find((p) => isOrdinaryPlan(p) && p.stay_type === "Day Use")
  if (ordinaryDedicated) return ordinaryDedicated.name
  const ordinaryShared = plans.find((p) => isOrdinaryPlan(p) && planSellsStay(p, 0))
  if (ordinaryShared) return ordinaryShared.name
  const defaultMatch = plans.find((p) => p.is_default && planSellsStay(p, 0))
  if (defaultMatch) return defaultMatch.name
  const dedicated = plans.find((p) => p.stay_type === "Day Use")
  if (dedicated) return dedicated.name
  const shared = plans.find((p) => planSellsStay(p, 0))
  return shared ? shared.name : null
}

export function canSellDayUse(options: Options | null | undefined): boolean {
  return Boolean(resolveDayUsePlan(options))
}

export function resolveOvernightPlan(
  options: Options | null | undefined,
  currentPlan?: string,
  previousPlan?: string,
): string {
  const plans = options?.rate_plans ?? []
  const sellsOvernight = (name?: string | null): boolean => {
    if (!name) return false
    const listed = plans.find((p) => p.name === name)
    if (!listed) return true
    return !listed.stay_type || planSellsStay(listed, 1)
  }
  if (currentPlan && sellsOvernight(currentPlan)) return currentPlan
  if (previousPlan && sellsOvernight(previousPlan)) return previousPlan
  const defaultOvernight = options?.default_plan_by_stay_type?.overnight
  if (defaultOvernight && sellsOvernight(defaultOvernight)) return defaultOvernight
  const propDefault = options?.default_rate_plan || options?.default_plan
  if (propDefault && sellsOvernight(propDefault)) return propDefault
  const ordinaryDefault = plans.find((p) => p.is_default && isOrdinaryPlan(p) && planSellsStay(p, 1))
  if (ordinaryDefault) return ordinaryDefault.name
  const ordinaryOvernight = plans.find((p) => isOrdinaryPlan(p) && planSellsStay(p, 1))
  if (ordinaryOvernight) return ordinaryOvernight.name
  const defaultMatch = plans.find((p) => p.is_default && planSellsStay(p, 1))
  if (defaultMatch) return defaultMatch.name
  const anyOvernight = plans.find((p) => planSellsStay(p, 1))
  if (anyOvernight) return anyOvernight.name
  const untyped = plans.find((p) => !p.stay_type)
  return untyped ? untyped.name : ""
}

export function defaultRoomType(
  options: { room_types?: { name: string }[]; default_room_type?: string | null } | null | undefined,
): string {
  const types = options?.room_types ?? []
  if (!types.length) return ""
  const serverDefault = options?.default_room_type
  if (serverDefault && types.some((rt) => rt.name === serverDefault)) return serverDefault
  return types[0].name
}

export type MealPolicyPlan = Pick<Options["rate_plans"][number], "name" | "meal_plan_policy" | "default_meal_plan">

export function resolveMealPlanForRatePlan(
  options: { rate_plans: MealPolicyPlan[] } | null | undefined,
  ratePlanName: string | undefined,
  currentMealPlan: string,
  opts: { previousRatePlan?: string; rememberedMeal?: string } = {},
) {
  const plans = options?.rate_plans
  const plan = plans?.find(p => p.name === ratePlanName)
  const previous = plans?.find(p => p.name === opts.previousRatePlan)
  const previousLocked = previous?.meal_plan_policy === "Room Only" || previous?.meal_plan_policy === "Fixed Meal Plan"
  const rememberedMeal = previousLocked ? opts.rememberedMeal : currentMealPlan
  if (plan?.meal_plan_policy === "Room Only")
    return { mealPlan: "", locked: true, rememberedMeal, hint: "Room only — set by rate plan" }
  if (plan?.meal_plan_policy === "Fixed Meal Plan")
    return { mealPlan: plan.default_meal_plan || "", locked: true, rememberedMeal, hint: "Included in rate plan" }
  return { mealPlan: rememberedMeal ?? "", locked: false, rememberedMeal, hint: "" }
}

export function lineRateChange(
  options: Options | null | undefined, line: Line, rate_plan: string, remembered?: Record<number, string>,
) {
  const rule = resolveMealPlanForRatePlan(options, rate_plan, line.meal_plan, {
    previousRatePlan: line.rate_plan, rememberedMeal: remembered?.[line.id] ?? options?.meal_plans?.find(m => m.is_default)?.name,
  })
  if (remembered && rule.rememberedMeal !== undefined) remembered[line.id] = rule.rememberedMeal
  return { rate_plan, meal_plan: rule.mealPlan }
}

export function applyStayDates(
  prev: Stay,
  patch: Partial<Stay>,
  options: Options | null | undefined,
  rememberedOvernight?: Record<number, string>,
  rememberedMeal?: Record<number, string>,
): Partial<Stay> {
  const nextCheckIn = patch.check_in_date ?? prev.check_in_date
  let nextCheckOut = patch.check_out_date ?? prev.check_out_date
  if (!parseDate(nextCheckIn) || !parseDate(nextCheckOut)) return patch
  const prevValid = Boolean(parseDate(prev.check_in_date) && parseDate(prev.check_out_date))
  const prevNights = prevValid ? stayNights(prev.check_in_date, prev.check_out_date) : 1
  let effectivePatch = patch
  if (
    "check_in_date" in patch &&
    !("check_out_date" in patch) &&
    nextCheckIn !== prev.check_in_date &&
    nextCheckOut === prev.check_out_date
  ) {
    const preservedNights =
      prevNights === 0 && canSellDayUse(options) ? 0 : Math.max(1, prevNights)
    const shifted = shiftDate(nextCheckIn, preservedNights)
    if (shifted) {
      nextCheckOut = shifted
      effectivePatch = { ...patch, check_out_date: shifted }
    }
  }
  const nextNights = stayNights(nextCheckIn, nextCheckOut)
  const baseRooms = effectivePatch.rooms ?? prev.rooms

  if (nextNights === 0 && canSellDayUse(options)) {
    let roomsChanged = false
    const updatedRooms = baseRooms.map((r, i) => {
      const prevPlan = prev.rooms[i]?.rate_plan ?? r.rate_plan
      const targetPlan = r.rate_plan
        ? (resolveDayUsePlan(options, r.rate_plan) ?? r.rate_plan)
        : options?.rate_plan_required
          ? (resolveDayUsePlan(options) ?? "")
          : ""
      if (rememberedOvernight && prevNights > 0 && prevPlan && prevPlan !== targetPlan) {
        rememberedOvernight[r.id] = prevPlan
      }
      if (targetPlan !== r.rate_plan) {
        roomsChanged = true
        return { ...r, ...lineRateChange(options, r, targetPlan, rememberedMeal) }
      }
      return r
    })
    const timePatch: Partial<Stay> = {}
    if (
      prevNights > 0 &&
      !("check_in_time" in effectivePatch) &&
      !("check_out_time" in effectivePatch) &&
      prev.check_in_time &&
      prev.check_out_time &&
      prev.check_out_time <= prev.check_in_time
    ) {
      timePatch.check_in_time = "10:00"
      timePatch.check_out_time = "18:00"
    }
    return {
      ...effectivePatch,
      ...timePatch,
      ...(roomsChanged ? { rooms: updatedRooms } : {}),
    }
  }

  if (nextNights > 0) {
    let roomsChanged = false
    const updatedRooms = baseRooms.map((r) => {
      const saved = prevNights === 0 ? rememberedOvernight?.[r.id] : undefined
      if (saved && rememberedOvernight) delete rememberedOvernight[r.id]
      const targetPlan = r.rate_plan
        ? resolveOvernightPlan(options, r.rate_plan, saved)
        : options?.rate_plan_required && saved
          ? resolveOvernightPlan(options, undefined, saved)
          : r.rate_plan
      if (targetPlan !== r.rate_plan) {
        roomsChanged = true
        return { ...r, ...lineRateChange(options, r, targetPlan, rememberedMeal) }
      }
      return r
    })
    const timePatch: Partial<Stay> = {}
    if (
      prevNights === 0 &&
      !("check_in_time" in effectivePatch) &&
      !("check_out_time" in effectivePatch) &&
      prev.check_in_time === "10:00" &&
      prev.check_out_time === "18:00" &&
      options?.property?.checkin_time &&
      options?.property?.checkout_time
    ) {
      timePatch.check_in_time = options.property.checkin_time.slice(0, 5)
      timePatch.check_out_time = options.property.checkout_time.slice(0, 5)
    }
    return {
      ...effectivePatch,
      ...timePatch,
      ...(roomsChanged ? { rooms: updatedRooms } : {}),
    }
  }

  return effectivePatch
}

export function validateStay(s: Stay, options: Options | null) {
  const issues: [string, string][] = []
  if (!s.guest_name.trim()) issues.push(["booking-guest", "Enter the guest name."])
  if (s.phone && !isPhoneComplete(s.phone, options?.property?.country))
    issues.push(["booking-phone", "Enter a valid guest phone."])
  if (s.mode !== "Walk-in" && s.rooms.length === 1 && s.email?.trim() && !s.email.includes("@"))
    issues.push(["booking-email", "Enter a valid email address."])
  if (s.mode === "Walk-in" && !s.rooms[0].room) issues.push(["", "Select a room."])
  const validDates = Boolean(parseDate(s.check_in_date) && parseDate(s.check_out_date))
  const nights = validDates ? stayNights(s.check_in_date, s.check_out_date) : -1
  const dayUsePlan = resolveDayUsePlan(options)
  const roomBlocksDayUse = (r: Line): boolean => {
    const { ratePlan } = quickMealRule(options, s, r)
    if (nights !== 0 || !ratePlan) return false
    const listed = options?.rate_plans?.find((p) => p.name === ratePlan)
    return Boolean(listed && !planSellsStay(listed, 0))
  }
  if (
    s.rooms.some(
      (r) =>
        !r.room_type ||
        r.adults < 1 ||
        r.children < 0 ||
        (options?.rate_plan_required && !quickMealRule(options, s, r).ratePlan),
    )
  )
    issues.push(["", "Check room details."])
  if (
    !validDates ||
    nights < 0 ||
    (nights === 0 && (!dayUsePlan || s.rooms.some(roomBlocksDayUse)))
  )
    issues.push(["", CHECK_OUT_DATE_ERROR])
  if (
    s.rooms.length === 1 &&
    !s.rooms[0].fixed_rate &&
    s.discount_value &&
    (s.discount_value < 0 || s.discount_value > 100 || !s.discount_reason)
  )
    issues.push(["", "Check the discount and reason."])
  return issues
}

export function walkInArrival(options: BookingOptions | null) {
  if (!options) return ""
  const local = options.property?.local_datetime
  if (!local) return todayPlus(0)
  const today = local.slice(0, 10)
  const open = options.property.business_date
  return local.slice(11, 13) < "06" && open === shiftDate(today, -1) ? open : today
}
