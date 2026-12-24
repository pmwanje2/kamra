import { clearSettlementDifference, type SettlementDifference } from "../lib/settlementDifference"
import CheckoutRefund, { type Capability, type RefundOptions } from "./CheckoutRefund"
import { CheckoutEmail } from "./BillingOutput"
import { cardAccountNote, homeTenderModeNames, NoPaymentMethods, tenderAmount, tenderModes, useTenderRates } from "./TenderPicker"
import SplitReason, { useSplitReason } from "./SplitReason"
import TenderCurrency, { currencyModes, hasForeignTender } from "./TenderCurrency"
import { SettlementPreview, useSettlementQuotes } from "./SettlementPreview"
import { erpPosUrl } from "../lib/erpBooks"
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { Check, ExternalLink, Lightbulb, Loader2, Printer, TriangleAlert } from "lucide-react"
import { call, newIdempotencyKey, stayWindowRefusalCode, type BilledNightsPlan } from "../lib/api"
import { MAX_LINES, allocate, isCash, lineDue, splitProblem, splitTotals, type PayLine } from "../lib/splitPayment"
import { checkOutWithCredit } from "./CreditCheckout"
import { useCashierAuth } from "../lib/cashierAuth"
import { lateFeeDefault, lateFeeExceedsNight } from "../lib/lateFee"
import { serverError } from "../lib/resource"
import { ruleKey, ruleLabel, type BillingRuleRow } from "../lib/billingRules"
import { usePostedReceipt } from "./DepositPanel"
import { receiptPath, toFullPath } from "../lib/routing"
import { useLocale, activeMoneyLocale, fmtAmount, moneyDigits, moneyEps, moneyStep, roundMoney, type TenderMode } from "../lib/money"
import { useT, t as translate, useUILanguage } from "../lib/i18n"
import { cn } from "../lib/utils"
import { Button } from "./ui/button"
import { Sheet } from "./ui/sheet"
import { StepFlowFooter, StepFlowHeader, useStepFlow, type FlowStep } from "./StepFlow"
import TillCard, { type TillState } from "./TillCard"
import ChangeCompany from "./ChangeCompany"
import FolioDiscount from "./FolioDiscount"
import BilledNightsPreview from "./BilledNightsPreview"
import AlertBanner, { type GuestAlertItem } from "./AlertBanner"


/* Guided check-out, one stay at a time:
     Bill (folios, lines, bills not on the folio yet)
     -> Late check-out (only when the guest leaves after check-out time)
     -> Company bill (only when a company pays: what goes to its account,
        and the credit check)
     -> Payment (collect what is owed or refund what is due; a held
        security deposit goes back through its own refund)
     -> Guest moment (the property's SOP, optional)
     -> Check out
     -> Invoice (close each folio and issue its invoice, print links).
   Every number and refusal comes from kamra.api.checkout_context, which
   writes nothing; each button calls the one existing endpoint for that
   action, and check_out stays the only write that departs the guest.
   The invoice comes after check-out on purpose: check-out may still post
   the last night and move the company's share to the city ledger, and a
   folio invoiced before that is frozen and stops the check-out. When the
   till is already open, Check out closes ready folios automatically;
   Finish will not dismiss while an invoice is still owed. */

interface ChargeLine {
  name: string
  charge_type: string
  description: string
  amount: number
  gst_amount: number
  is_alcohol: number
  group: string
  folio: string
  folio_type: string
  /** True when this line is not on the folio yet - check-out will post it. */
  posts_at_checkout?: boolean
}

type ReceiptDetail = { mode?: string | null; amount?: number | null }
type ReceiptRow = { folio: string; payment: string; kind: string; mode?: string | null; amount?: number | null }

interface FolioRow {
  accounting_invoice_resolved?: boolean
  sales_invoice?: string | null
  fiscal_state?: string | null
  fiscal_fdn?: string | null
  fiscal_is_final?: boolean
  fiscal_tax_invoice?: boolean
  fiscal_sandbox?: boolean
  receipts?: ReceiptRow[]
  receipt_details?: Record<string, ReceiptDetail>
  folio: string
  name: string
  folio_type: string
  status: string
  invoice_number: string | null
  balance: number
  grand_total: number
  paid_total: number
  refundable: number
  city_ledger_company: string | null
  city_ledger_company_name?: string | null
  side: "guest" | "company" | "group"
  has_charges: boolean
  charges: ChargeLine[]
}

interface BillSplit {
  on_folio_now: number
  at_checkout: number
  will_post: number
  will_post_lines: {
    charge_type: string
    description: string
    posting_date: string
    amount: number
    gst_amount: number
    folio: string
    folio_type: string
    group: string
  }[]
  pending_not_on_folio: number
  guest_pays: number
  company_pays: number
  company: string | null
  company_name: string | null
  rules: BillingRuleRow[]
  explained: boolean
}

interface SopStep {
  step_key: string
  step_type: string
  title: string
  instruction: string
  prompt_to_guest: string
  is_blocking: number
  sequence: number
  state: "done" | "blocked" | "todo"
  tip: string
}

interface CreditCheck {
  ok: boolean
  blocked: boolean
  company: string
  amount: number
  reasons: string[]
}

interface PendingBill {
  kind: "pos" | "laundry"
  name: string
  label: string
  status: string
  amount: number
  complimentary: boolean
  /** the operator's role may act on it (POS or laundry endpoints) */
  can_act: boolean
  can_post_to_room: boolean
  /** laundry still at the laundry: can be moved on to Ready */
  can_mark_ready: boolean
  /** money that is not on the guest's bill while it stays open */
  billable: boolean
  pay_modes: string[]
  /** what the desk can do about it, in plain words */
  hint: string
  act_roles: string[]
  pieces_missing?: number
  items?: { row: string; item_name: string; qty: number }[]
}

interface Blocker {
  code: string
  step: string
  message: string
  folio?: string | null
  can_override?: boolean
}

interface RefundAction {
  kind: "deposit" | "folio"
  folio: string
  folio_type: string
  amount: number
  source: "security_deposit" | "overpayment"
  mode: string | null
  native?: boolean
  lane?: string
}

interface CheckoutPermissions {
  can_checkout: boolean
  can_withhold_deposit: boolean
  can_check_out_role: boolean
}

export interface CheckoutContext {
  settlements?: SettlementDifference[]
  settlement?: SettlementDifference | null
  property?: string
  reservation: {
    name: string
    status: string
    guest: string | null
    guest_name: string
    company: string | null
    company_name: string | null
    group_booking: string | null
    room: string | null
    room_number: string | null
    room_type_name: string | null
    check_in_date: string
    check_out_date: string
  }
  currency?: string
  currency_decimals?: number
  currency_symbol: string
  payment_modes: string[]
  pin_required: boolean
  till_open: boolean
  till: TillState
  folios: FolioRow[]
  groups: Record<string, { group: string; amount: number; count: number; lines: ChargeLine[] }>
  bill_split?: BillSplit
  totals: {
    charges: number
    paid: number
    balance: number
    owed: number
    refund_due: number
    to_city_ledger: number
  }
  billing: {
    company: string | null
    company_name: string | null
    rules: BillingRuleRow[]
  }
  city_ledger: { folio: string; company: string; company_name: string; amount: number }[]
  credit: { checks: CreditCheck[]; ok: boolean; blocked: boolean; can_override: boolean } | null
  deposit: { name: string; status: string; held: number; folio: string | null } | null
  collect: { folio: string; folio_type: string; amount: number; invoiced: boolean }[]
  refunds: RefundAction[]
  pending_bills: PendingBill[]
  late_checkout: {
    checkout_time: string
    now: string
    late: boolean
    requested: boolean
    already_charged: boolean
    folio: string | null
    tax_rate: number
    /** the property's rule (Property.late_checkout_fee_mode / _value) */
    fee_mode?: "None" | "Fixed" | "Percent of Night"
    fee_value?: number
    /** the stay's last room night, to catch a fee bigger than one night */
    night_rate?: number
    suggested_fee?: number | null
  } | null
  /** Leaving before the booked date: the plan, or what was done */
  early_departure: {
    applied?: boolean
    booked_check_out: string
    new_check_out: string
    reason?: string
    unused_nights?: number
    policy?: EarlyFee
    fees?: Record<EarlyFee, number>
    lines?: Record<EarlyFee, { nights: number; amount: number; tax_rate: number }[]>
    billed_nights?: BilledNightsPlan | null
    net_by_fee?: Record<
      EarlyFee,
      {
        credit: number | null
        fee: number
        fee_gross: number
        net_change: number | null
      }
    >
    can_override?: boolean
  } | null
  companions: { name: string; guest_name: string; room_number: string | null }[]
  blockers: Blocker[]
  notices: { code: string; message: string }[]
  settled: boolean
  actions: Capability[] | CheckoutPermissions
  refund?: Record<string, RefundOptions>
  can_checkout_with_pending_refund?: boolean
  checkout_permissions?: CheckoutPermissions
  sop: { steps: SopStep[]; next_tip: string | null }
  alerts?: GuestAlertItem[]
}

type EarlyFee = "None" | "One Night" | "All Nights"
const EARLY_FEES: EarlyFee[] = ["None", "One Night", "All Nights"]

type StepKey = "early" | "review" | "late" | "company" | "settle" | "guest" | "confirm" | "invoice"

const GROUP_ORDER = ["Room", "Restaurant", "Laundry", "Spa", "Damages", "Discounts", "Extras"]

const inputCls =
  "w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus"

function Section(props: { title: string; tone?: "warn" | "info" | "ok"; children: ReactNode }) {
  useUILanguage()
  return (
    <section
      className={cn(
        "rounded-xl border p-3 sm:p-4",
        props.tone === "warn" && "border-warning-line bg-warning-subtle/60",
        props.tone === "info" && "border-info-line bg-info-subtle/50",
        props.tone === "ok" && "border-success-line bg-success-subtle/60",
        !props.tone && "border-line",
      )}
    >
      <h3 className="mb-2 text-sm font-semibold text-ink">{translate(props.title)}</h3>
      {props.children}
    </section>
  )
}

function Problems(props: { items: Blocker[]; folioLink?: (f: string) => string }) {
  const { t } = useT()
  if (!props.items.length) return null
  return (
    <ul role="alert" className="space-y-2 rounded-xl border border-danger-line bg-danger-subtle p-3 text-sm text-danger-ink">
      {props.items.map((b) => (
        <li key={b.code + (b.folio ?? "")} className="flex items-start gap-2">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>
            {translate(b.message)}
            {b.folio && props.folioLink ? (
              <>
                {" "}
                <a href={props.folioLink(b.folio)} target="_blank" rel="noreferrer"
                  className="font-medium underline">
                  {t("Open folio")}
                </a>
              </>
            ) : null}
          </span>
        </li>
      ))}
    </ul>
  )
}

import RevocationWarnings, { outstandingWarnings, type RevocationWarning } from "./RevocationWarnings"

export default function CheckOutDialog(props: {
  reservation: string
  property?: string
  /** After a check-out: the desk is done (also called on close once checked out). */
  onDone: () => void
  onClose: () => void
  /** Open another stay's check-out (group companions). */
  onOpenReservation?: (reservation: string) => void
}) {
  const [revocations, setRevocations] = useState<RevocationWarning[]>([])
  const { t, tn } = useT()
  const loc = useLocale(props.property)
  const [loaded, setCtx] = useState<CheckoutContext | null>(null)
  const { ensureUnlocked, withPin } = useCashierAuth(loaded?.property ?? props.property)
  const ctx = useMemo(() => {
    if (!loaded || props.property === undefined) return loaded
    const modes = new Set(loaded.currency && loaded.currency === loc.currency
      ? homeTenderModeNames(loc, loaded.currency) : [])
    return {
      ...loaded,
      payment_modes: loaded.payment_modes.filter(mode => modes.has(mode)),
      pending_bills: loaded.pending_bills.map(bill => ({
        ...bill, pay_modes: bill.pay_modes.filter(mode => modes.has(mode)),
      })),
    }
  }, [loaded, props.property, loc])
  const [loadError, setLoadError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [checkedOut, setCheckedOut] = useState(false)
  const [hasBlockingAlert, setHasBlockingAlert] = useState(false)
  const [creditWarnings, setCreditWarnings] = useState<string[]>([])
  // per-step desk input
  // the payment lines to collect with: one or several modes (#597). Each line
  // keeps its idempotency key across retries until the collect succeeds (#550)
  const { preference, prepare } = usePostedReceipt(ctx?.property || props.property || null)
  const receiptScope = JSON.stringify([props.reservation, ...(ctx?.folios.map(f => f.folio) ?? []).sort()])
  const [posted, setPosted] = useState({scope: receiptScope, rows: [] as ReceiptRow[], popupBlocked: false})
  if (posted.scope !== receiptScope) setPosted({scope: receiptScope, rows: [], popupBlocked: false})

  function addReceiptRows(rows: ReceiptRow[], popupBlocked?: boolean) {
    setPosted(previous => previous.scope === receiptScope
      ? {...previous, rows: [...previous.rows, ...rows], popupBlocked: popupBlocked ?? previous.popupBlocked}
      : previous)
  }
  const [payLines, setPayLines] = useState<PayLine[]>([])
  // what a line can be collected with; refunds and outlet bills stay in the hotel currency
  const home = ctx?.currency ?? ""
  const tenders = home && home === loc.currency ? currencyModes(loc, home) : []
  const collectable = JSON.stringify(!ctx ? [] : [
    ...ctx.payment_modes.map(mode => tenders.find(item => item.mode === mode) ?? { mode, currencies: [home] }),
    ...tenders.filter(({ currencies }) => !currencies.includes(home)),
  ])
  const collectModes = useMemo(() => JSON.parse(collectable) as TenderMode[], [collectable])
  const { today: fxRates, decimals: rateDecimals } = useTenderRates(ctx?.property ?? "",
    !!ctx?.collect.length && hasForeignTender(collectModes, home))
  const fxDecimals = { ...loc.currency_decimals, ...rateDecimals }
  const inCurrency = useRef((amount: number, _currency: string) => String(amount))
  inCurrency.current = (amount, currency) => tenderAmount(amount, currency, home, fxRates,
    { ...fxDecimals, ...(ctx?.currency_decimals != null && { [home]: ctx.currency_decimals }) }, true)
  const [refundModes, setRefundModes] = useState<Record<string, string>>({})
  const [refundReason, setRefundReason] = useState("")
  const [discountOn, setDiscountOn] = useState(false)
  const [discountNotice, setDiscountNotice] = useState<string | null>(null)
  const [withholdAmt, setWithholdAmt] = useState("")
  const [withholdReason, setWithholdReason] = useState("")
  const [earlyReason, setEarlyReason] = useState("")
  const [earlyFee, setEarlyFee] = useState<EarlyFee | "">("")
  const [lateAmt, setLateAmt] = useState("")
  const [lateDesc, setLateDesc] = useState("")
  const [lateRate, setLateRate] = useState("")
  const [lateOverNightOk, setLateOverNightOk] = useState(false)
  const [outletModes, setOutletModes] = useState<Record<string, string>>({})
  const [companyOk, setCompanyOk] = useState(false)
  const [changingCompany, setChangingCompany] = useState(false)
  const [override, setOverride] = useState("")
  const [skipped, setSkipped] = useState<Record<string, boolean>>({})
  const [ticked, setTicked] = useState<Record<string, boolean>>({})
  const clearAttempts = useRef(new Map<string, string>())
  const shown = useRef(new Set<StepKey>())

  const load = useCallback(async () => {
    try {
      const c = await call<CheckoutContext>("kamra.api.checkout_context", {
        reservation: props.reservation, capability_contract: 1,
      })
      if (!c.checkout_permissions && !Array.isArray(c.actions)) c.checkout_permissions = c.actions
      const settlements = c.settlements ?? (c.settlement ? [c.settlement] : [])
      const clearing = new Set(settlements.filter(row => row.clearable).map(row => row.folio))
      const context = {
        ...c, settlements,
        refund: Object.fromEntries(Object.entries(c.refund ?? {}).filter(([key, opt]) => opt.kind === "deposit_refund" || !clearing.has(opt.folio ?? key))),
        collect: c.collect.filter(row => !clearing.has(row.folio)),
        refunds: c.refunds.filter(row => !clearing.has(row.folio) || row.kind === "deposit"),
      }
      setCtx(context)
      setLoadError(null)
      if (c.reservation.status !== "Checked In") setCheckedOut(true)
      return context
    } catch (e) {
      setLoadError(serverError(e))
      return null
    }
  }, [props.reservation])

  useEffect(() => {
    void load()
  }, [load])

  // sensible defaults once the context arrives
  useEffect(() => {
    if (!ctx) return
    // one line for the whole balance until the cashier splits it; a single
    // line follows the balance if it changes (a discount, a late charge)
    const due = roundMoney(ctx.collect.reduce((sum, c) => sum + c.amount, 0), ctx.currency, ctx.currency_decimals)
    setPayLines((ls) => {
      if (!ctx.collect.length || !ctx.payment_modes.length) return []
      if (ls.length === 0) {
        return [{ id: newIdempotencyKey(), key: newIdempotencyKey(),
          mode: ctx.payment_modes[0], amount: String(due), reference: "" }]
      }
      return ls.map(line => {
        const taken = collectModes.find(({ mode }) => mode === line.mode)?.currencies ?? []
        const currency = line.currency && taken.includes(line.currency) ? line.currency : undefined
        const next = { ...line, currency, mode: taken.length ? line.mode : "" }
        const owing = lineDue(next, ctx.collect, ctx.currency, ctx.currency_decimals)
        return { ...next, amount: ls.length > 1 ? line.amount : currency ? inCurrency.current(owing, currency) : String(owing) }
      })
    })
    setRefundModes((prev) => {
      const next: Record<string, string> = {}
      for (const r of ctx.refunds) {
        const key = r.kind + r.folio
        next[key] = ctx.payment_modes.includes(prev[key]) ? prev[key]
          : r.mode && ctx.payment_modes.includes(r.mode) ? r.mode : ""
      }
      return next
    })
    setRefundReason((r) => r || t("Refund of overpayment at check-out"))
    setLateDesc((d) => d || t("Late check-out"))
    if (ctx.late_checkout) setLateRate((r) => r || String(ctx.late_checkout?.tax_rate ?? 0))
    if (ctx.late_checkout) setLateAmt((a) => a || lateFeeDefault(ctx.late_checkout))
  }, [ctx, collectModes, t])

  const sym = ctx?.currency_symbol ?? ""
  const eps = moneyEps(ctx?.currency, ctx?.currency_decimals)
  const step = moneyStep(ctx?.currency, ctx?.currency_decimals)
  const fmt = (n: number) =>
    `${sym}${fmtAmount(n || 0, ctx?.currency, ctx?.currency_decimals, loc.locale)}`
  const fmtRefund = (amount: number) => sym + amount.toLocaleString(loc.locale || activeMoneyLocale(), {
    minimumFractionDigits: moneyDigits(ctx?.currency, ctx?.currency_decimals),
    maximumFractionDigits: 20,
  })
  const folioLink = (f: string) => toFullPath(`/billing/${encodeURIComponent(f)}`)
  const blockersFor = (step: StepKey) => (ctx?.blockers ?? []).filter((b) => b.step === step &&
    !["owed", "refund", "deposit_refund"].includes(b.code))

  const settleProblems = blockersFor("settle")
  const reviewProblems = blockersFor("review")
  const credit = ctx?.credit
  const creditBlocked = Boolean(credit?.blocked)
  const guestSteps = useMemo(
    () => (ctx?.sop.steps ?? []).filter((s) => ["ask_guest", "confirm"].includes(s.step_type)),
    [ctx?.sop.steps],
  )
  const inHouse = ctx?.reservation.status === "Checked In"

  const early = ctx?.early_departure ?? null
  const earlyProblems = blockersFor("early")
  const need: Record<StepKey, boolean> = {
    early: Boolean(inHouse && early),
    review: true,
    late: Boolean(inHouse && ctx?.late_checkout),
    company: Boolean(inHouse && ((ctx?.city_ledger.length ?? 0) > 0 || credit)),
    settle: Boolean(inHouse && ctx && (ctx.collect.length || ctx.refunds.length ||
      Object.values(ctx.refund ?? {}).some(block => block.pending_requests.length > 0) ||
      settleProblems.length || !ctx.settled)),
    guest: Boolean(inHouse && guestSteps.length),
    confirm: true,
    invoice: true,
  }
  for (const k of Object.keys(need) as StepKey[]) if (need[k]) shown.current.add(k)

  const settleDone = Boolean(ctx?.settled && !settleProblems.length)
  const steps: FlowStep[] = useMemo(() => {
    const done = (k: StepKey) => checkedOut && k !== "invoice"
    const allInvoiced = Boolean(ctx && ctx.folios.filter((f) => f.side !== "group" && f.has_charges)
      .every((f) => f.status === "Closed"))
    const list: (FlowStep & { key: StepKey })[] = [
      // first: shortening the stay changes the bill every later step shows
      { key: "early", label: t("Leaving early"), optional: !earlyProblems.length,
        status: done("early") || early?.applied ? "done"
          : earlyProblems.length ? "blocked" : skipped.early ? "skipped" : undefined },
      { key: "review", label: t("Bill"),
        status: done("review") ? "done" : reviewProblems.length ? "blocked" : undefined },
      { key: "late", label: t("Late check-out"), optional: true,
        status: done("late") || ctx?.late_checkout?.already_charged ? "done"
          : skipped.late ? "skipped" : undefined },
      { key: "company", label: t("Company bill"),
        status: done("company") || companyOk ? "done"
          : creditBlocked && !credit?.can_override ? "blocked" : undefined },
      { key: "settle", label: t("Payment"),
        status: done("settle") || settleDone ? "done" : settleProblems.length ? "blocked" : undefined },
      { key: "guest", label: t("Guest moment"), optional: true,
        status: done("guest") ? "done" : skipped.guest ? "skipped" : undefined },
      { key: "confirm", label: t("Check out"), status: checkedOut ? "done" : undefined },
      { key: "invoice", label: t("Invoice"), status: allInvoiced && checkedOut ? "done" : undefined },
    ]
    return list.map((s) => ({ ...s, hidden: !shown.current.has(s.key) }))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ctx, checkedOut, skipped, companyOk, settleDone, creditBlocked, t])

  const flow = useStepFlow(steps)
  const current = flow.current as StepKey

  // Guest moment: 1-9 toggles each routine item; A ticks all (desk keypad / till).
  useEffect(() => {
    if (current !== "guest" || guestSteps.length === 0) return
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (e.target as HTMLElement)?.isContentEditable)
        return
      if (e.metaKey || e.ctrlKey || e.altKey) return
      const k = e.key.toLowerCase()
      if (k === "a") {
        e.preventDefault()
        setTicked((p) => {
          const next = { ...p }
          for (const s of guestSteps) if (s.step_key) next[s.step_key] = true
          return next
        })
        return
      }
      const n = Number(e.key)
      if (n >= 1 && n <= guestSteps.length) {
        e.preventDefault()
        const key = guestSteps[n - 1]?.step_key
        if (!key) return
        setTicked((p) => ({ ...p, [key]: !p[key] }))
      }
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [current, guestSteps])
  // a step the desk has moved past counts as done unless it says otherwise
  const headerSteps = useMemo(() => {
    const order = flow.visible.map((s) => s.key)
    const at = order.indexOf(current)
    return steps.map((s) =>
      !s.status && order.indexOf(s.key) > -1 && order.indexOf(s.key) < at
        ? { ...s, status: "done" as const } : s)
  }, [steps, flow.visible, current])
  // a stay leaving early opens on that step: it changes the bill
  const earlyShown = useRef(false)
  useEffect(() => {
    if (!early || early.applied || earlyShown.current || checkedOut) return
    earlyShown.current = true
    flow.goTo("early")
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [early, checkedOut])
  // a stay that is already checked out opens on its invoices
  useEffect(() => {
    if (checkedOut) flow.goTo("invoice")
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [checkedOut])

  async function run(fn: (pin?: string) => Promise<unknown>, money = true, forwardPin = false) {
    setBusy(true)
    setError(null)
    try {
      if (money && ctx?.pin_required && forwardPin) await withPin(fn, true)
      else {
        if (money && ctx?.pin_required) await ensureUnlocked()
        await fn()
      }
    } catch (e) {
      if (stayWindowRefusalCode(e) === "KMR-STAY-001") {
        setError(t("The bill changed. Check the credit again before you confirm."))
      } else {
        setError(serverError(e))
      }
    } finally {
      await load()
      setBusy(false)
    }
  }

  async function clearDifference(difference: SettlementDifference) {
    const version = JSON.stringify([difference.folio, difference.modified])
    const key = clearAttempts.current.get(version) ?? newIdempotencyKey()
    clearAttempts.current.set(version, key)
    setBusy(true)
    setError(null)
    try {
      if (ctx?.pin_required) await ensureUnlocked()
      await clearSettlementDifference(difference, key)
      const fresh = await load()
      if (fresh?.settled && !fresh.blockers.some(b => b.step === "settle")) flow.next()
    } catch (e) {
      setError(serverError(e))
      await load()
    } finally {
      setBusy(false)
    }
  }

  const clearableDifferences = (ctx?.settlements ?? []).filter(row => row.clearable)
  const collectTotal = (ctx?.collect ?? []).reduce((s, c) => s + c.amount, 0)
  const nativeDepositFolios = new Set(
    Object.values(ctx?.refund ?? {})
      .filter((b) => b.kind === "deposit_refund")
      .map((b) => b.folio)
      .filter((f): f is string => Boolean(f)),
  )
  const depositRefunds = (ctx?.refunds ?? []).filter(
    (r) => r.kind === "deposit" && !r.native && !nativeDepositFolios.has(r.folio),
  )
  const refundTotal = depositRefunds.reduce((s, r) => s + r.amount, 0)

  const owed = ctx?.collect ?? []
  // a line in another currency pays one folio, the first one unless the cashier picks another
  const placedLines = payLines.map(line => line.currency
    ? { ...line, folio: (owed.find(bill => bill.folio === line.folio) ?? owed[0])?.folio } : line)
  const quoteOf = useSettlementQuotes(ctx?.property ?? "", placedLines, error)
  const lines: PayLine[] = placedLines.map(line => {
    const quote = line.currency ? quoteOf(line)?.quote : undefined
    return quote ? { ...line, quote: { ...quote, unit: quote.rate / 10 ** moneyDigits(line.currency, fxDecimals[line.currency!]) } } : line
  })
  const splitTotal = splitTotals(lines, owed, ctx?.currency, ctx?.currency_decimals)
  const splitIssue = splitProblem(lines, owed, t, ctx?.currency, ctx?.currency_decimals)

  const split = useSplitReason(error, payLines.map(line => line.reference).join("\n"))
  const collectReady = !!ctx && preference !== undefined && !splitIssue && !split.missing &&
    lines.every(line => collectModes.some(({ mode }) => mode === line.mode))
  const refundReady = !!ctx && !!depositRefunds.length &&
    depositRefunds.every(r => ctx.payment_modes.includes(refundModes[r.kind + r.folio]))

  function updateLine(id: string, patch: Partial<PayLine>) {
    setPayLines((ls) => ls.map((l) => (l.id === id ? { ...l, ...patch } : l)))
  }

  /** Change how a line is paid. The amount follows when its currency or folio changes. */
  function chooseTender(line: PayLine, { mode = line.mode, currency = line.currency, folio = line.folio }: Partial<PayLine>) {
    if (!ctx) return
    const taken = collectModes.find(item => item.mode === mode)?.currencies ?? []
    const code = [currency, home, ...taken].find(item => item && taken.includes(item)) ?? home
    const foreign = code !== home
    if (code === (line.currency ?? home) && folio === line.folio) return updateLine(line.id, { mode })
    const others = lines.filter(({ id }) => id !== line.id)
    const bill = owed.find(item => item.folio === folio) ?? owed[0]
    const left = Math.min(splitTotals(others, owed, ctx.currency, ctx.currency_decimals).left, ...(foreign && bill
      ? [splitTotals(others.filter(item => item.currency), [bill], ctx.currency, ctx.currency_decimals).left] : []))
    updateLine(line.id, { mode, folio, currency: foreign ? code : undefined, amount: left > 0 ? inCurrency.current(left, code) : "" })
  }

  function addLine() {
    if (!ctx?.payment_modes.length) return
    setPayLines((ls) => ls.length >= MAX_LINES ? ls : [...ls, {
      id: newIdempotencyKey(), key: newIdempotencyKey(),
      mode: ctx.payment_modes.find((m) => !ls.some((l) => l.mode === m)) || ctx.payment_modes[0],
      amount: splitTotal.left > 0 ? String(splitTotal.left) : "", reference: "",
    }])
  }

  function removeLine(id: string) {
    setPayLines((ls) => ls.length > 1 ? ls.filter((l) => l.id !== id) : ls)
  }

  function collect() {
    if (!collectReady) return
    const payments = allocate(lines, ctx.collect, ctx.currency, ctx.currency_decimals)
      .map(payment => ({ ...payment, ...split.args(payment.reference ?? "") }))
    // Reserve the receipt windows on the click, before a cashier PIN or posting can suspend it.
    const tabs = payments.map(() => prepare())
    return run(async () => {
      const result = await call<{ rows: ReceiptRow[]; receipt_details?: Record<string, ReceiptDetail> }>(
        "kamra.api.add_folio_payments",
        { payments },
      )
      const rawRows = result?.rows ?? []
      const details = result?.receipt_details ?? {}
      const rows = rawRows.map((row, idx) => {
        const d = details[row.payment]
        const fallback =
          !d &&
          row.mode == null &&
          row.amount == null &&
          payments.length === rawRows.length &&
          payments[idx]?.folio === row.folio
            ? payments[idx]
            : null
        return {
          ...row,
          mode: row.mode ?? d?.mode ?? fallback?.mode ?? null,
          amount: row.amount ?? d?.amount ?? fallback?.amount ?? null,
        }
      })
      if (preference !== "never") addReceiptRows(rows, preference === "always" && rows.some((_, i) => !tabs[i]))
      if (preference === "always") {
        rows.forEach((row, i) => {
          tabs[i]?.location.replace(receiptPath(row.folio, row.payment))
          tabs[i] = null
        })
      }
      setPayLines([])
      split.clear()
    }).finally(() => tabs.forEach(tab => tab?.close()))
  }

  function refund() {
    if (!refundReady || !refundReason.trim()) return
    const reason = refundReason.trim()
    return run(async () => {
      for (const r of depositRefunds) {
        const mode = refundModes[r.kind + r.folio]
        const result = await call<{rows: ReceiptRow[]}>("kamra.api.refund_security_deposit", {
          reservation: props.reservation, amount: r.amount, mode, note: reason,
        })
        if (result?.rows) addReceiptRows(result.rows)
      }
    })
  }

  function withhold() {
    return run(async () => {
      await call("kamra.api.withhold_security_deposit", {
        reservation: props.reservation, amount: Number(withholdAmt), reason: withholdReason.trim(),
      })
      setWithholdAmt("")
      setWithholdReason("")
    })
  }

  function shortenStay() {
    if (!early || early.applied) return
    if (early.billed_nights?.blocked?.length) return
    const needsPin = Boolean(early.billed_nights?.requires?.cashier_pin)
    return run(async (pin?: string) => {
      await call("kamra.api.early_departure", {
        reservation: props.reservation,
        reason: earlyReason.trim(),
        fee: earlyFee && earlyFee !== early.policy ? earlyFee : undefined,
        ...(early.billed_nights?.token ? { confirm_reversal: early.billed_nights.token } : {}),
        ...(pin ? { pin } : {}),
      })
    }, needsPin, needsPin)
  }

  function addLateFee() {
    const lc = ctx?.late_checkout
    if (!lc?.folio) return
    if (lateFeeExceedsNight(Number(lateAmt), lc.night_rate) && !lateOverNightOk) return
    return run(async () => {
      await call("kamra.api.add_folio_charge", {
        folio: lc.folio, charge_type: "Late Checkout",
        description: lateDesc.trim() || t("Late check-out"),
        amount: Number(lateAmt), gst_rate: Number(lateRate || 0),
      })
      setLateAmt("")
      setLateDesc("")
      setLateOverNightOk(false)
    }, false)
  }

  function postToRoom(b: PendingBill) {
    return run(async () => {
      if (b.kind === "pos") {
        await call("kamra.pos.deliver_order", { order: b.name })
        return
      }
      // handing the bag back: every piece is back, then it bills the stay
      if ((b.pieces_missing ?? 0) > 0 && b.items?.length)
        await call("kamra.laundry.return_items", {
          order: b.name,
          rows: Object.fromEntries(b.items.map((i) => [i.row, i.qty])),
        })
      await call("kamra.laundry.deliver_laundry", { order: b.name })
    }, false)
  }

  function markReady(b: PendingBill) {
    return run(async () => {
      if (b.status === "Collected")
        await call("kamra.laundry.laundry_status", { order: b.name, status: "In Process" })
      await call("kamra.laundry.laundry_status", { order: b.name, status: "Ready" })
    }, false)
  }

  function outletMode(b: PendingBill) {
    const selected = outletModes[b.name]
    return b.pay_modes.includes(selected) ? selected : b.pay_modes[0]
  }

  function payAtOutlet(b: PendingBill) {
    const mode = outletMode(b)
    if (!mode) return
    return run(async () => {
      await call("kamra.pos.pay_order", { order: b.name, mode })
    })
  }

  /** Open charge-bearing folios ready to close (zero balance, not group). */
  function readyToInvoice(c: CheckoutContext | null | undefined) {
    if (!c) return [] as FolioRow[]
    const tol = moneyEps(c.currency, c.currency_decimals)
    return c.folios.filter((f) =>
      f.side !== "group" && f.status === "Open" && f.has_charges && Math.abs(f.balance) <= tol)
  }

  async function invoice(folios: string[]): Promise<boolean> {
    setBusy(true)
    setError(null)
    try {
      if (ctx?.pin_required) await ensureUnlocked()
      for (const f of folios) await call("kamra.api.close_folio", { folio: f })
      await load()
      return true
    } catch (e) {
      setError(serverError(e))
      await load()
      return false
    } finally {
      setBusy(false)
    }
  }

  async function doCheckOut() {
    setBusy(true)
    setError(null)
    try {
      const out = await checkOutWithCredit(
        props.reservation,
        creditBlocked && override.trim() ? override.trim() : undefined,
      )
      setRevocations(await outstandingWarnings(out.pending_revocations))
      setCreditWarnings(
        (out.credit_warnings ?? []).filter((w) => !w.overridden)
          .flatMap((w) => w.reasons.map((r) => `${w.company}: ${r}`)),
      )
      setCheckedOut(true)
      const fresh = await load()
      // Issue invoices in the same beat when the till is already open -
      // Finish used to dismiss with folios still Open and no INV-.
      try {
        const ready = readyToInvoice(fresh)
        if (fresh?.till.open && ready.length) {
          if (fresh.pin_required) await ensureUnlocked()
          for (const f of ready) await call("kamra.api.close_folio", { folio: f.folio })
          await load()
        }
      } catch (invErr) {
        setError(serverError(invErr))
      }
    } catch (e) {
      const msg = serverError(e)
      setError(msg.replace(/^CREDIT_BLOCKED:\s*/, ""))
      await load()
      if (msg.includes("CREDIT_BLOCKED")) flow.goTo("company")
    } finally {
      setBusy(false)
    }
  }

  const readyInvoices = readyToInvoice(ctx)
  const invoicesPending = checkedOut && readyInvoices.length > 0
  const tillBlocksInvoice = Boolean(invoicesPending && ctx && !ctx.till.open)

  async function finishCheckout() {
    if (tillBlocksInvoice) {
      setError(t("Open your till above to issue the invoice."))
      flow.goTo("invoice")
      return
    }
    if (invoicesPending) {
      const ok = await invoice(readyInvoices.map((f) => f.folio))
      if (!ok) return
    }
    props.onDone()
  }

  const close = checkedOut ? () => void finishCheckout() : props.onClose
  const r = ctx?.reservation
  // The amber tip repeats the first blocker. Where that blocker is already
  // shown in red on this step, the tip stays out so the sentence is not twice on screen.
  const blockersHere: Blocker[] = !ctx ? [] : current === "review" ? reviewProblems
    : current === "company" ? blockersFor("company")
    : current === "settle" ? settleProblems
    : current === "confirm" ? ctx.blockers.filter((b) => !["owed", "refund", "deposit_refund", "credit_blocked"].includes(b.code))
    : []

  // ---- footer: what Continue means on each step ----------------------
  let continueLabel: string | undefined
  let continueDisabled = false
  let disabledReason: string | undefined
  let onContinue: (() => void) | undefined = flow.next
  if (current === "review") {
    continueDisabled = reviewProblems.length > 0 || hasBlockingAlert
    if (hasBlockingAlert) disabledReason = t("Resolve blocking alerts before check-out.")
  }
  if (current === "early" && early && !early.applied) {
    continueDisabled = earlyProblems.length > 0
    if (continueDisabled) disabledReason = t("Shorten the stay above to continue.")
  }
  if (current === "company") {
    continueDisabled = !companyOk || (creditBlocked && (!credit?.can_override || !override.trim()))
    if (!companyOk) disabledReason = t("Tick the confirmation above to continue.")
    else if (creditBlocked && credit?.can_override && !override.trim())
      disabledReason = t("Write the reason for the override to continue.")
  }
  if (current === "settle") {
    continueDisabled = !settleDone
    if (!settleDone) continueLabel = t("Settle to continue")
    if (!settleDone && ctx && !ctx.till.open)
      disabledReason = t("Open your till above, then collect or refund.")
  }
  if (current === "confirm") {
    continueLabel = busy ? t("Checking out…") : t("Check out")
    continueDisabled = checkedOut || !ctx?.checkout_permissions?.can_checkout &&
      !(creditBlocked && credit?.can_override && override.trim() && ctx?.settled)
    onContinue = () => void doCheckOut()
    if (ctx && !ctx.checkout_permissions?.can_check_out_role) {
      continueDisabled = true
      disabledReason = t("Only Front Desk or a Hotel Admin can check the guest out.")
    } else if (hasBlockingAlert) {
      continueDisabled = true
      disabledReason = t("Resolve blocking alerts before check-out.")
    }
  }
  if (current === "invoice") {
    continueLabel = invoicesPending ? t("Generate invoices & finish") : t("Finish")
    continueDisabled = !checkedOut || tillBlocksInvoice
    onContinue = () => void finishCheckout()
    if (tillBlocksInvoice)
      disabledReason = t("Open your till above to issue the invoice.")
  }

  const footer = (
    <StepFlowFooter
      start={<Button variant="outline" onClick={close}>{checkedOut ? t("Close") : t("Cancel")}</Button>}
      error={error}
      busy={busy || !ctx}
      onBack={!flow.isFirst && !(checkedOut && current === "invoice") ? flow.back : undefined}
      onSkip={flow.step?.optional && !checkedOut ? () => {
        setSkipped((s) => ({ ...s, [current]: true }))
        flow.next()
      } : undefined}
      onContinue={onContinue}
      continueLabel={continueLabel}
      continueDisabled={continueDisabled}
      disabledReason={disabledReason}
    />
  )

  const receiptLinkLabel = (row: ReceiptRow, detail?: ReceiptDetail, fallbackRef?: string) => {
    const base = row.kind === "Refund" ? t("Print refund voucher") : t("Print receipt")
    const mode = row.mode ?? detail?.mode ?? null
    const amountVal = row.amount ?? detail?.amount ?? null
    const parts = [
      base,
      mode ? t(mode) : null,
      amountVal != null && Number.isFinite(Number(amountVal)) ? fmt(Math.abs(Number(amountVal))) : null,
    ].filter(Boolean)
    if (parts.length > 1) return parts.join(" · ")
    return fallbackRef ? `${base} · ${fallbackRef}` : base
  }

  return (
    <Sheet
      wide
      title={(r ? t("Check out {name}", { name: r.guest_name }) : t("Check out"))}
      description={(r ? [
        r.room_number ? t("Room {n}", { n: r.room_number }) : null,
        r.room_type_name,
        `${r.check_in_date} → ${r.check_out_date}`,
      ].filter(Boolean).join(" · ") : undefined)}
      onClose={close}
      footer={footer}
    >
      <RevocationWarnings warnings={revocations} />
      {!ctx && !loadError && (
        <p className="flex items-center gap-2 text-sm text-muted-ink">
          <Loader2 className="size-4 animate-spin" aria-hidden />
          {t("Loading bill…")}
        </p>
      )}
      {loadError && !ctx && <p role="alert" className="text-sm text-danger-ink">{loadError}</p>}
      {ctx && r && (
        <div className="space-y-4">
          <StepFlowHeader
            steps={headerSteps}
            current={current}
            onSelect={(k) => {
              if (checkedOut) return
              if (k === "invoice") return
              flow.goTo(k)
            }}
          />

          {posted.popupBlocked && (
            <p role="status" className="text-sm text-warning-ink">
              {t("Your browser blocked a receipt window. Use Print receipt below.")}
            </p>
          )}
          {(!(checkedOut && current === "invoice") ||
            (posted.popupBlocked && !ctx.folios.some((f) => f.side !== "group" && (f.receipts?.length ?? 0) > 0))) &&
            posted.rows.length > 0 && (
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
              {posted.rows.map((row) => (
                <a
                  key={row.payment}
                  href={receiptPath(row.folio, row.payment)}
                  className="inline-block text-accent-ink underline"
                  target="_blank"
                  rel="noreferrer"
                >
                  {receiptLinkLabel(row)}
                </a>
              ))}
            </div>
          )}

          {!checkedOut && (
            <AlertBanner
              trigger="Check-Out"
              reservation={props.reservation}
              guest={ctx.reservation.guest ?? undefined}
              initialAlerts={ctx.alerts ?? []}
              onAlertsChanged={() => void load()}
              onBlockingChange={setHasBlockingAlert}
            />
          )}

          {ctx.sop.next_tip && !checkedOut && !blockersHere.some((b) => b.message === ctx.sop.next_tip) && (
            <div className="flex items-start gap-2 rounded-xl border border-warning-line bg-warning-subtle px-3 py-2.5 text-sm text-warning-ink">
              <Lightbulb className="mt-0.5 size-4 shrink-0 text-warning-text" aria-hidden />
              <p>{t(ctx.sop.next_tip)}</p>
            </div>
          )}

          {current === "review" && (
            <div className="space-y-4">
              <Problems items={reviewProblems} folioLink={folioLink} />
              {ctx.notices.length > 0 && (
                <ul className="space-y-1 rounded-xl border border-info-line bg-info-subtle p-3 text-sm text-info-ink">
                  {ctx.notices.map((n) => <li key={n.code}>{translate(n.message)}</li>)}
                </ul>
              )}

              {ctx.bill_split && (
                <Section title={t("Who pays")} tone={ctx.bill_split.company ? "info" : undefined}>
                  {ctx.bill_split.company ? (
                    <div className="space-y-2 text-sm">
                      <p className="font-medium text-info-ink">
                        {t("Corporate billing: {name}", {
                          name: ctx.bill_split.company_name || ctx.bill_split.company,
                        })}
                      </p>
                      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                        <div>
                          <dt className="text-xs text-muted-ink">{t("Company pays at check-out")}</dt>
                          <dd className="font-medium tabular-nums text-info-ink">
                            {fmt(ctx.bill_split.company_pays)}
                          </dd>
                        </div>
                        <div>
                          <dt className="text-xs text-muted-ink">{t("Guest pays")}</dt>
                          <dd className="font-medium tabular-nums">{fmt(ctx.bill_split.guest_pays)}</dd>
                        </div>
                      </dl>
                      {ctx.bill_split.rules.length > 0 ? (
                        <ul className="space-y-0.5 text-xs text-secondary-ink">
                          {ctx.bill_split.rules.map((rule) => (
                            <li key={ruleKey(rule)}>
                              {ruleLabel(rule, t)} →{" "}
                              {rule.pay_by === "Company"
                                ? t("Company")
                                : t("Guest")}
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <p className="text-xs text-muted-ink">
                          {t("No charge-type rules on this company - check the Company folio before collecting.")}
                        </p>
                      )}
                    </div>
                  ) : (
                    <p className="text-sm text-secondary-ink">
                      {ctx.folios.some((f) => f.side === "group")
                        ? t("Part of a group: this guest pays only what is on their own bill. The rest is on the group bill.")
                        : t("No corporate account on this stay - the guest pays the full bill.")}
                    </p>
                  )}
                </Section>
              )}
              {inHouse && (changingCompany ? (
                <ChangeCompany reservation={props.reservation} current={ctx.reservation.company}
                  onCancel={() => setChangingCompany(false)}
                  onDone={() => { setChangingCompany(false); setCompanyOk(false); void load() }} />
              ) : (
                <Button variant="outline" onClick={() => setChangingCompany(true)}>
                  {t("Change company")}
                </Button>
              ))}

              {ctx.bill_split && (ctx.bill_split.will_post > eps
                || ctx.bill_split.pending_not_on_folio > eps
                || Math.abs(ctx.bill_split.at_checkout - ctx.bill_split.on_folio_now) > eps) && (
                <Section title={t("Why this total")} tone="warn">
                  <p className="mb-2 text-sm text-secondary-ink">
                    {t("Folio View shows what is posted today. Check-out uses the full stay once remaining nights are posted.")}
                  </p>
                  <dl className="space-y-1.5 text-sm">
                    <div className="flex justify-between gap-3">
                      <dt className="text-secondary-ink">{t("Already on the folio")}</dt>
                      <dd className="font-medium tabular-nums">{fmt(ctx.bill_split.on_folio_now)}</dd>
                    </div>
                    {ctx.bill_split.will_post > eps && (
                      <div className="flex justify-between gap-3">
                        <dt className="text-secondary-ink">
                          {t("Posts at check-out")}
                          <span className="ms-1 text-xs text-warning-ink">
                            ({ctx.bill_split.will_post_lines.length === 1
                              ? t("1 night / charge")
                              : t("{n} nights / charges", { n: ctx.bill_split.will_post_lines.length })})
                          </span>
                        </dt>
                        <dd className="font-medium tabular-nums text-warning-ink">
                          +{fmt(ctx.bill_split.will_post)}
                        </dd>
                      </div>
                    )}
                    <div className="flex justify-between gap-3 border-t border-warning-line/80 pt-1.5">
                      <dt className="font-medium text-ink">{t("Check-out total")}</dt>
                      <dd className="font-semibold tabular-nums">{fmt(ctx.bill_split.at_checkout)}</dd>
                    </div>
                    {ctx.bill_split.pending_not_on_folio > eps && (
                      <div className="flex justify-between gap-3 text-danger-ink">
                        <dt>
                          {t("Restaurant / laundry not on folio yet")}
                          <span className="ms-1 text-xs font-normal">
                            ({t("post to room or settle separately")})
                          </span>
                        </dt>
                        <dd className="font-medium tabular-nums">
                          {fmt(ctx.bill_split.pending_not_on_folio)}
                        </dd>
                      </div>
                    )}
                  </dl>
                  {ctx.bill_split.will_post_lines.length > 0 && (
                    <ul className="mt-2 space-y-1 border-t border-warning-line/80 pt-2 text-xs text-secondary-ink">
                      {ctx.bill_split.will_post_lines.map((l, i) => (
                        <li key={`${l.folio}-${l.posting_date}-${i}`} className="flex justify-between gap-2">
                          <span>
                            {t(l.charge_type)}
                            {l.description ? `: ${l.description}` : ""}
                            {l.posting_date ? ` · ${l.posting_date}` : ""}
                          </span>
                          <span className="shrink-0 tabular-nums">
                            {fmt(l.amount + l.gst_amount)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </Section>
              )}

              <Section title={t("Stay summary")}>
                <dl className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-4">
                  {[
                    [t("Charges"), ctx.totals.charges, ""],
                    [t("Paid"), ctx.totals.paid, ""],
                    [t("Guest owes"), ctx.totals.owed, "text-danger-ink"],
                    [t("Owed to guest"), ctx.totals.refund_due, "text-warning-ink"],
                  ].map(([label, n, tone]) => (
                    <div key={String(label)}>
                      <dt className="text-xs text-muted-ink">{translate(label)}</dt>
                      <dd className={cn("font-medium tabular-nums", String(tone))}>{fmt(Number(n))}</dd>
                    </div>
                  ))}
                </dl>
                {ctx.totals.to_city_ledger > eps && (
                  <p className="mt-2 text-xs text-info-ink">
                    {t("{amount} is billed to the company.", { amount: fmt(ctx.totals.to_city_ledger) })}
                  </p>
                )}
              </Section>

              {ctx.pending_bills.length > 0 && (
                <Section title={t("Restaurant & other bills to check")} tone="warn">
                  <ul className="space-y-3 text-sm">
                    {ctx.pending_bills.map((b) => (
                      <li key={b.name} className="space-y-2" data-testid="pending-bill">
                        <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                          <span>
                            <span className="font-medium">{translate(b.label)}</span>{" "}
                            <span className="text-muted-ink">· {b.name} · {t(b.status)}</span>
                            {b.complimentary ? (
                              <span className="ms-1 text-xs text-muted-ink">({t("complimentary")})</span>
                            ) : null}
                            <span className="ms-2 font-medium tabular-nums">{fmt(b.amount)}</span>
                          </span>
                          <span className="flex flex-wrap items-center gap-2">
                            {b.can_mark_ready && (
                              <Button variant="outline" disabled={busy} onClick={() => void markReady(b)}>
                                {t("Bag is back: mark ready")}
                              </Button>
                            )}
                            {b.can_post_to_room && (b.kind !== "pos" || !erpPosUrl()) && (
                              <Button variant="outline" disabled={busy} onClick={() => void postToRoom(b)}>
                                {b.kind === "laundry" ? t("Hand back and post to room") : t("Post to room")}
                              </Button>
                            )}
                            {b.pay_modes.length > 0 && !erpPosUrl() && (
                              <>
                                <select
                                  aria-label={t("Payment mode")}
                                  className="rounded-lg border border-control bg-surface px-2 py-1.5 text-sm"
                                  value={outletMode(b)}
                                  onChange={(e) => setOutletModes((m) => ({ ...m, [b.name]: e.target.value }))}
                                >
                                  {b.pay_modes.map((m) => <option key={m} value={m}>{t(m)}</option>)}
                                </select>
                                <Button variant="ghost" disabled={busy || !ctx.till.open} onClick={() => void payAtOutlet(b)}>
                                  {t("Settle separately")}
                                </Button>
                              </>
                            )}
                          </span>
                        </div>
                        <p className="text-xs text-secondary-ink">
                          {t(b.hint)}
                          {!b.can_act && (
                            <>
                              {" "}
                              {t("Your role can't change this bill. Ask {who}.", {
                                who: b.act_roles.map((r) => t(r)).join(", "),
                              })}
                            </>
                          )}
                        </p>
                      </li>
                    ))}
                  </ul>
                  {!ctx.till.open && ctx.pending_bills.some((b) => b.pay_modes.length > 0) && (
                    <p className="mt-2 text-xs text-muted-ink">
                      {t("Settling a bill separately takes money: open your till on the Payment step first.")}
                    </p>
                  )}
                </Section>
              )}

              {GROUP_ORDER.filter((g) => ctx.groups[g]).map((g) => {
                const grp = ctx.groups[g]
                return (
                  <Section key={g} title={(`${t(g)} · ${fmt(grp.amount)}`)}>
                    <ul className="divide-y divide-line-subtle text-sm">
                      {grp.lines.map((line) => (
                        <li key={line.name} className="flex items-start justify-between gap-3 py-1.5">
                          <span className="min-w-0 text-secondary-ink">
                            <span className="font-medium">{t(line.charge_type)}</span>
                            {line.description ? <span className="text-muted-ink">: {line.description}</span> : null}
                            {line.is_alcohol ? (
                              <span className="ms-1 text-[10px] font-semibold uppercase text-danger-text">{t("Guest only")}</span>
                            ) : null}
                            {line.posts_at_checkout ? (
                              <span className="ms-1 text-[10px] font-semibold uppercase text-warning-ink">
                                {t("At check-out")}
                              </span>
                            ) : null}
                            <span className="ms-1 text-xs text-muted-ink">({t(line.folio_type)})</span>
                          </span>
                          <span className="shrink-0 tabular-nums text-ink">
                            {fmt(line.amount + line.gst_amount)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </Section>
                )
              })}

              <ul className="space-y-1 text-xs text-muted-ink">
                {ctx.folios.map((f) => (
                  <li key={f.folio} className="flex flex-wrap items-center justify-between gap-2">
                    <span>
                      {t("{type} folio", { type: t(f.folio_type) })} · {f.folio}
                      {f.invoice_number ? ` · ${f.invoice_number}` : ""}
                      {" · "}
                      {f.side === "company"
                        ? t("Billed to {name}", {
                            name: f.city_ledger_company_name || f.city_ledger_company || t("Company"),
                          })
                        : f.side === "group"
                          ? f.status === "Open"
                            ? t("Group bill stays open until the group is settled")
                            : t("Group bill")
                          : t("Billed to guest")}
                      {" · "}{f.balance < 0 ? t("Advance") : t("Balance")} {fmt(Math.abs(f.balance))}
                    </span>
                    <a href={folioLink(f.folio)} target="_blank" rel="noreferrer"
                      className="inline-flex items-center gap-1 font-medium text-accent-ink hover:underline">
                      {t("Open folio")}
                      <ExternalLink className="size-3" aria-hidden />
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {current === "early" && early && (() => {
            const selectedEarlyFee: EarlyFee = (earlyFee || early.policy || "All Nights") as EarlyFee
            const earlyBilled = early.billed_nights ?? null
            const earlyBlocked = Boolean(earlyBilled?.blocked?.length)
            const netRow = early.net_by_fee?.[selectedEarlyFee]
            const creditedAmt = netRow
              ? netRow.credit
              : earlyBilled
                ? (earlyBilled.net_credit_total ?? earlyBilled.credit_total)
                : 0
            const feeGrossAmt = netRow ? netRow.fee_gross : (early.fees?.[selectedEarlyFee] ?? 0)
            const netChangeAmt = netRow
              ? netRow.net_change
              : creditedAmt != null
                ? feeGrossAmt - creditedAmt
                : null
            return (
              <Section title={t("Leaving early")} tone={early.applied ? "ok" : "warn"}>
                {early.applied ? (
                  <p className="text-sm text-secondary-ink">
                    {t("The stay now ends {date} (booked to {booked}).", {
                      date: early.new_check_out, booked: early.booked_check_out })}
                    {early.reason ? ` ${early.reason}` : ""}
                  </p>
                ) : (
                  <div className="space-y-3 text-sm text-secondary-ink">
                    <p className="font-medium text-ink">
                      {tn(
                        early.unused_nights ?? 0,
                        "Leaving early: {n} night unused",
                        "Leaving early: {n} nights unused",
                      )}
                    </p>
                    <p>
                      {selectedEarlyFee !== "None" && feeGrossAmt > 0
                        ? t(
                            "Booked to {booked}. Shortening ends the stay {date} and puts the room back on sale; an early-departure charge ({fee}) applies for unused nights.",
                            {
                              booked: early.booked_check_out,
                              date: early.new_check_out,
                              fee: fmt(feeGrossAmt),
                            },
                          )
                        : t(
                            "Booked to {booked}. Shortening ends the stay {date}: only the nights stayed are billed, and the room goes back on sale.",
                            {
                              booked: early.booked_check_out,
                              date: early.new_check_out,
                            },
                          )}
                    </p>
                    {earlyBilled && (
                      <BilledNightsPreview
                        plan={earlyBilled}
                        money={{
                          currency: ctx.currency,
                          currency_symbol: ctx.currency_symbol,
                          decimals: ctx.currency_decimals,
                          locale: loc.locale,
                        }}
                        context="checkout"
                        folioHref={folioLink}
                      />
                    )}
                    <label className="block text-xs">
                      <span className="mb-1 block text-muted-ink">
                        {t("Charge for the unused nights")}
                        {!early.can_override && ` · ${t("property policy")}`}
                      </span>
                      <select className={inputCls} value={selectedEarlyFee}
                        disabled={!early.can_override}
                        onChange={(e) => setEarlyFee(e.target.value as EarlyFee)}>
                        {EARLY_FEES.map((f) => (
                          <option key={f} value={f}>
                            {t(f === "None" ? "No charge" : f === "One Night" ? "One night" : "All unused nights")}
                            {` (${fmt(early.fees?.[f] ?? 0)})`}
                            {f === early.policy ? ` · ${t("policy")}` : ""}
                          </option>
                        ))}
                      </select>
                      {early.can_override && earlyFee && earlyFee !== early.policy && (
                        <span className="mt-1 block text-warning-ink">
                          {t("Differs from the property policy: the reason below is logged.")}
                        </span>
                      )}
                    </label>
                    <dl
                      data-testid="early-departure-summary"
                      aria-live="polite"
                      className="space-y-1 rounded-xl border border-line bg-surface p-3 text-xs text-ink"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <dt className="text-secondary-ink">{t("Billed nights credited")}</dt>
                        <dd className="font-medium">
                          {creditedAmt == null ? (
                            t("Restricted")
                          ) : (
                            <span dir="ltr" className="inline-block tabular-nums">
                              {creditedAmt > 0 ? `−${fmt(creditedAmt)}` : fmt(0)}
                            </span>
                          )}
                        </dd>
                      </div>
                      <div className="flex items-center justify-between gap-2">
                        <dt className="text-secondary-ink">{t("Early-departure charge")}</dt>
                        <dd className="font-medium">
                          <span dir="ltr" className="inline-block tabular-nums">
                            {feeGrossAmt > 0 ? `+${fmt(feeGrossAmt)}` : fmt(0)}
                          </span>
                        </dd>
                      </div>
                      <div className="flex items-center justify-between gap-2 border-t border-line-subtle pt-1 font-semibold">
                        <dt>{t("Net change")}</dt>
                        <dd>
                          {netChangeAmt == null ? (
                            t("Restricted")
                          ) : (
                            <span dir="ltr" className="inline-block tabular-nums">
                              {netChangeAmt < 0
                                ? `−${fmt(Math.abs(netChangeAmt))}`
                                : netChangeAmt > 0
                                  ? `+${fmt(netChangeAmt)}`
                                  : fmt(0)}
                            </span>
                          )}
                        </dd>
                      </div>
                    </dl>
                    {!earlyBlocked && (
                      <>
                        <label className="block text-xs">
                          <span className="mb-1 block text-muted-ink">{t("Reason")}</span>
                          <input className={inputCls} value={earlyReason}
                            placeholder={t("Flight changed, family emergency…")}
                            onChange={(e) => setEarlyReason(e.target.value)} />
                        </label>
                        <Button disabled={busy || !earlyReason.trim()} onClick={() => void shortenStay()}>
                          {t("Shorten the stay")}
                        </Button>
                      </>
                    )}
                    {!earlyProblems.length && (
                      <p className="text-xs text-muted-ink">
                        {t("Or skip: every booked night stays on the bill.")}
                      </p>
                    )}
                  </div>
                )}
              </Section>
            )
          })()}

          {current === "late" && ctx.late_checkout && (
            <div className="space-y-4">
              <Section title={t("Late check-out")} tone="warn">
                <p className="text-sm text-secondary-ink">
                  {t("Check-out time is {time}; it is now {now}.", {
                    time: ctx.late_checkout.checkout_time, now: ctx.late_checkout.now,
                  })}{" "}
                  {ctx.late_checkout.already_charged
                    ? t("A late check-out charge is already on the bill.")
                    : t("Add the late check-out fee your property charges, or skip to waive it.")}
                </p>
                {!ctx.late_checkout.already_charged && (ctx.late_checkout.folio ? (
                  <div className="mt-3 grid gap-2 sm:grid-cols-3">
                    <label className="block text-xs">
                      <span className="mb-1 block text-muted-ink">{t("Amount")}</span>
                      <input className={inputCls} type="number" min="0" step={step} inputMode="decimal"
                        value={lateAmt} onChange={(e) => { setLateAmt(e.target.value); setLateOverNightOk(false) }} />
                    </label>
                    <label className="block text-xs">
                      <span className="mb-1 block text-muted-ink">{t("Tax rate")}</span>
                      <select className={inputCls} value={lateRate} onChange={(e) => setLateRate(e.target.value)}>
                        {Array.from(new Set([...(loc.tax_rates ?? []), ctx.late_checkout.tax_rate])).map((n) => (
                          <option key={n} value={String(n)}>{n}%</option>
                        ))}
                      </select>
                    </label>
                    <label className="block text-xs">
                      <span className="mb-1 block text-muted-ink">{t("Description")}</span>
                      <input className={inputCls} value={lateDesc} onChange={(e) => setLateDesc(e.target.value)} />
                    </label>
                    {ctx.late_checkout.fee_mode && ctx.late_checkout.fee_mode !== "None" && (
                      <p className="text-xs text-muted-ink sm:col-span-3">
                        {ctx.late_checkout.fee_mode === "Fixed"
                          ? t("The property's late check-out fee is {fee}.", { fee: fmt(ctx.late_checkout.fee_value ?? 0) })
                          : t("The property's late check-out fee is {pct}% of a night ({fee}).", {
                            pct: String(ctx.late_checkout.fee_value ?? 0),
                            fee: fmt(ctx.late_checkout.suggested_fee ?? 0),
                          })}
                      </p>
                    )}
                    {lateFeeExceedsNight(Number(lateAmt), ctx.late_checkout.night_rate) && (
                      <div role="alert" className="space-y-2 rounded-xl border border-danger-line-strong bg-danger-subtle p-3 text-sm text-danger-ink sm:col-span-3">
                        <p className="flex items-start gap-2 font-medium">
                          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
                          {t("This late fee exceeds one night's room rate ({night}). Check it is not the whole bill.", {
                            night: fmt(ctx.late_checkout.night_rate ?? 0),
                          })}
                        </p>
                        <label className="flex items-center gap-2">
                          <input type="checkbox" checked={lateOverNightOk}
                            onChange={(e) => setLateOverNightOk(e.target.checked)} />
                          {t("I confirm the late fee of {fee}", { fee: fmt(Number(lateAmt)) })}
                        </label>
                      </div>
                    )}
                    <div className="sm:col-span-3">
                      <Button disabled={busy || !(Number(lateAmt) > 0)
                        || (lateFeeExceedsNight(Number(lateAmt), ctx.late_checkout.night_rate) && !lateOverNightOk)}
                        onClick={() => void addLateFee()}>
                        {t("Add late check-out fee")}
                      </Button>
                    </div>
                  </div>
                ) : (
                  <p className="mt-2 text-sm text-danger-ink">
                    {t("The guest folio is closed, so a charge can't be added here. Open the folio.")}
                  </p>
                ))}
              </Section>
            </div>
          )}

          {current === "company" && (
            <div className="space-y-4">
              <Problems items={blockersFor("company")} />
              <Section title={t("What the company pays")} tone="info">
                {ctx.city_ledger.length ? (
                  <ul className="space-y-1 text-sm text-info-ink">
                    {ctx.city_ledger.map((c) => (
                      <li key={c.folio} className="flex flex-wrap justify-between gap-2">
                        <span>{t("{type} folio", { type: t("Company") })} · {c.folio} → {c.company_name}</span>
                        <span className="font-medium tabular-nums">{fmt(c.amount)}</span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <p className="text-sm text-secondary-ink">{t("Nothing moves to the company's account.")}</p>
                )}
                {ctx.billing.rules.length > 0 && (
                  <ul className="mt-2 space-y-0.5 text-xs text-secondary-ink">
                    {ctx.billing.rules.map((rule) => (
                      <li key={ruleKey(rule)}>{ruleLabel(rule, t)}: {t(rule.pay_by)}</li>
                    ))}
                  </ul>
                )}
                <p className="mt-2 text-xs text-muted-ink">
                  {t("At check-out this moves to the company's account (city ledger).")}
                </p>
              </Section>
              {credit && !credit.ok && (
                <Section title={(creditBlocked ? t("Company credit is blocked") : t("Company credit warning"))} tone="warn">
                  <ul className="list-disc space-y-1 ps-5 text-sm text-secondary-ink">
                    {credit.checks.filter((c) => !c.ok).flatMap((c) =>
                      c.reasons.map((reason) => <li key={c.company + reason}>{translate(reason)}</li>))}
                  </ul>
                  {creditBlocked && credit.can_override && (
                    <label className="mt-3 block">
                      <span className="mb-1 block text-sm text-secondary-ink">
                        {t("Reason for the override (logged with your name)")}
                      </span>
                      <textarea className={inputCls} rows={3} maxLength={500} value={override}
                        onChange={(e) => setOverride(e.target.value)} />
                    </label>
                  )}
                  {creditBlocked && !credit.can_override && (
                    <p className="mt-2 rounded-lg bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
                      {t("Ask Finance or a Hotel Admin to override it, take payment from the guest, or have the company settle its account first.")}
                    </p>
                  )}
                </Section>
              )}
              <label className="flex items-start gap-2 text-sm text-ink">
                <input type="checkbox" className="mt-0.5 size-4 accent-focus" checked={companyOk}
                  onChange={(e) => setCompanyOk(e.target.checked)} />
                {t("I confirmed with the guest that the company pays this part of the bill.")}
              </label>
              {inHouse && (changingCompany ? (
                <ChangeCompany reservation={props.reservation} current={ctx.reservation.company}
                  onCancel={() => setChangingCompany(false)}
                  onDone={() => { setChangingCompany(false); setCompanyOk(false); void load() }} />
              ) : (
                <Button variant="outline" onClick={() => setChangingCompany(true)}>
                  {t("Change company")}
                </Button>
              ))}
            </div>
          )}

          {current === "settle" && (
            <div className="space-y-4">
              <Problems items={settleProblems.filter((b) => !(b.code === "till_closed" && ctx.till.can_open))}
                folioLink={folioLink} />
              {clearableDifferences.map(row => {
                const amount = `${ctx.currency} ${fmtAmount(Math.abs(row.residual), ctx.currency, ctx.currency_decimals, loc.locale)}`
                let message = t("{difference} is left over after payment — within this hotel's settlement tolerance. Clear it to Payment differences.", { difference: amount })
                if (row.kind === "fx") {
                  const values = { cur: row.foreign_currency, paid: row.foreign_payments, charge: row.foreign_charges, difference: amount }
                  message = row.foreign_charges === row.foreign_payments
                    ? t("The guest paid {cur} {paid} for a {cur} {charge} stay. The {difference} difference comes from exchange rates. Clear it to Exchange gain/loss — the guest is not owed money.", values)
                    : t("The guest paid {cur} {paid} toward a {cur} {charge} stay. The {difference} balance is within this hotel's FX tolerance.", values)
                }
                return (
                  <div key={row.folio} role="status" className="rounded-xl border border-accent-line bg-accent-subtle p-4">
                    {(ctx.settlements?.length ?? 0) > 1 && <p className="font-medium">{row.folio}</p>}
                    <p className="text-sm">{message}</p>
                    <Button className="mt-3" disabled={busy} onClick={() => void clearDifference(row)}>
                      {t("Clear {amount} & continue", { amount })}
                    </Button>
                  </div>
                )
              })}
              {(ctx.collect.length > 0 || ctx.refunds.length > 0) && (
                <TillCard till={ctx.till} amountStep={step} onOpened={() => void load()}
                  purpose={ctx.refunds.length && !ctx.collect.length
                    ? t("to give the money back") : t("to take the payment")} />
              )}
              {settleDone && (
                <p className="rounded-xl border border-success-line bg-success-subtle px-3 py-2 text-sm text-success-ink">
                  <Check className="me-1 inline size-4" aria-hidden />
                  {t("The guest's bill is settled.")}
                </p>
              )}

              {discountNotice && <p role="status" className="text-sm text-warning-ink">{discountNotice}</p>}
              {ctx.collect.length > 0 && (
                <Section title={t("The guest owes {amount}", { amount: fmt(collectTotal) })}>
                  <ul className="mb-3 space-y-1 text-sm text-secondary-ink">
                    {ctx.collect.map((c) => (
                      <li key={c.folio} className="flex justify-between gap-2">
                        <span>{t("{type} folio", { type: t(c.folio_type) })} · {c.folio}</span>
                        <span className="font-medium tabular-nums">{fmt(c.amount)}</span>
                      </li>
                    ))}
                  </ul>
                  {discountOn ? (
                    <div className="mb-3 rounded-lg border border-line p-3">
                      <FolioDiscount folio={ctx.collect[0].folio}
                        act={async (fn) => {
                          setError(null)
                          try { await fn() } catch (e) { setError(serverError(e)) }
                        }}
                        onResult={({ notice, rejectedOnly }) => {
                          setDiscountNotice(notice)
                          setDiscountOn(rejectedOnly)
                          void load()
                        }} />
                    </div>
                  ) : (
                    <button type="button" className="mb-3 text-xs font-medium text-accent-ink hover:underline"
                      onClick={() => { setDiscountNotice(null); setDiscountOn(true) }}>
                      {t("Give a discount before collecting")}
                    </button>
                  )}
                  <div className="space-y-2">
                    {lines.map((l, i) => (
                      <div key={l.id} className="grid grid-cols-[1fr_7rem_auto] items-end gap-2 sm:grid-cols-[10rem_8rem_1fr_auto]">
                        <label className="block text-xs">
                          <span className="mb-1 block text-muted-ink">{t("Payment mode")}</span>
                          <select aria-label={t("Payment mode")} className={inputCls} value={l.mode}
                            onChange={(e) => chooseTender(l, { mode: e.target.value })}>
                            {!l.mode && <option value="">{t("Select…")}</option>}
                            {collectModes.map(({ mode }) => <option key={mode} value={mode}>{t(mode)}</option>)}
                          </select>
                          <TenderCurrency home={home} currency={l.currency ?? home} rates={fxRates}
                            note={cardAccountNote(t, home === loc.currency ? tenderModes(loc, home) : [], l.mode, home)}
                            currencies={collectModes.find(({ mode }) => mode === l.mode)?.currencies ?? []}
                            className={cn(inputCls, "mt-1")} onChange={(currency) => chooseTender(l, { currency })} />
                          {l.currency && owed.length > 1 && <select aria-label={t("Folio")} className={cn(inputCls, "mt-1")} value={l.folio}
                            onChange={(e) => chooseTender(l, { folio: e.target.value })}>
                            {owed.map((bill) => <option key={bill.folio} value={bill.folio}>
                              {t("{type} folio", { type: t(bill.folio_type) })} · {fmt(bill.amount)}</option>)}
                          </select>}
                        </label>
                        <label className="block text-xs">
                          <span className="mb-1 block text-muted-ink">{t("Amount")}</span>
                          <input className={cn(inputCls, "tabular-nums")} type="number" min="0" inputMode="decimal"
                            step={l.currency ? moneyStep(l.currency, fxDecimals[l.currency]) : step}
                            value={l.amount} onChange={(e) => updateLine(l.id, { amount: e.target.value })} />
                        </label>
                        <label className="col-span-2 block text-xs sm:col-span-1">
                          <span className="mb-1 block text-muted-ink">
                            {isCash(l.mode) ? t("Reference (optional)") : t("Reference (required)")}
                          </span>
                          <input aria-label={t("Reference")} aria-required={!isCash(l.mode)} className={inputCls} value={l.reference}
                            onChange={(e) => updateLine(l.id, { reference: e.target.value })} />
                        </label>
                        <button type="button" aria-label={t("Remove payment line")}
                          className="mb-1 rounded-md px-2 py-1 text-sm text-muted-ink hover:bg-subtle disabled:opacity-30"
                          disabled={payLines.length < 2} onClick={() => removeLine(l.id)}>
                          &times;<span className="sr-only">{i + 1}</span>
                        </button>
                        {l.currency && <div className="col-span-full">
                          <SettlementPreview result={quoteOf(l)} amount={Number(l.amount)} decimals={fxDecimals} />
                        </div>}
                      </div>
                    ))}
                  </div>
                  <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                    <button type="button" className="font-medium text-accent-ink hover:underline disabled:opacity-40"
                      disabled={!ctx.payment_modes.length || payLines.length >= MAX_LINES} onClick={addLine}>
                      {t("+ Add another payment mode")}
                    </button>
                    <span className="tabular-nums text-secondary-ink">
                      {t("Entered {entered} · Left {left}", { entered: fmt(splitTotal.entered), left: fmt(splitTotal.left) })}
                    </span>
                  </div>
                  {!ctx.payment_modes.length && <NoPaymentMethods currency={ctx.currency} />}
                  <SplitReason {...split} className={inputCls} />
                  {splitIssue && payLines.length > 0 && (
                    <p className="mt-1 text-xs text-warning-ink">{splitIssue}</p>
                  )}
                  <Button className="mt-3 w-full sm:w-auto" disabled={busy || !ctx.till_open || !collectReady} onClick={() => void collect()}>
                    {t("Collect {amount}", { amount: fmt(collectTotal) })}
                  </Button>
                </Section>
              )}

              {ctx.can_checkout_with_pending_refund && <details className="rounded-lg border border-warning-line bg-warning-subtle p-3">
                <summary>{t("Refund requests")}</summary>
                <Button type="button" onClick={flow.next}>{t("Refund later")}</Button>
              </details>}
              {Object.entries(ctx.refund ?? {}).map(([key, options]) => {
                const targetFolio = options.folio ?? key
                return <CheckoutRefund key={key}
                  folio={targetFolio} reservation={ctx.reservation.name} homeCurrency={ctx.currency} options={options} actions={Array.isArray(ctx.actions) ? ctx.actions : []} fmt={fmtRefund}
                  busy={busy} run={(fn, money) => run(fn, money, true)} receipt={payment => addReceiptRows([{folio: targetFolio, payment, kind:"Refund"}])} />
              })}
              {depositRefunds.length > 0 && (
                <Section title={t("The guest is owed {amount}", { amount: fmt(refundTotal) })}>
                  <ul className="mb-3 space-y-2 text-sm text-secondary-ink">
                    {depositRefunds.map((rf) => (
                      <li key={rf.kind + rf.folio} className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                        <span>
                          {rf.source === "security_deposit"
                            ? t("Security deposit held")
                            : t("Paid more than the bill")}
                          <span className="ms-2 font-medium tabular-nums">{fmt(rf.amount)}</span>
                        </span>
                        <select
                          aria-label={t("Refund by")}
                          className="rounded-lg border border-control bg-surface px-2 py-1.5 text-sm"
                          value={refundModes[rf.kind + rf.folio] || ""}
                          onChange={(e) => setRefundModes((m) => ({ ...m, [rf.kind + rf.folio]: e.target.value }))}
                        >
                          {!refundModes[rf.kind + rf.folio] && ctx.payment_modes.length > 0 && <option value="">{t("Select…")}</option>}
                          {ctx.payment_modes.map((m) => <option key={m} value={m}>{t(m)}</option>)}
                        </select>
                      </li>
                    ))}
                  </ul>
                  <label className="block text-xs">
                    <span className="mb-1 block text-muted-ink">{t("Reason (required, goes on the record)")}</span>
                    <input className={inputCls} value={refundReason} onChange={(e) => setRefundReason(e.target.value)} />
                  </label>
                  {!ctx.payment_modes.length && <NoPaymentMethods currency={ctx.currency} />}
                  <Button className="mt-3 w-full sm:w-auto" disabled={busy || !ctx.till_open || !refundReady || !refundReason.trim()}
                    onClick={() => void refund()}>
                    {t("Refund {amount}", { amount: fmt(refundTotal) })}
                  </Button>
                </Section>
              )}

              {ctx.deposit && ctx.deposit.held > eps && ctx.checkout_permissions?.can_withhold_deposit && (
                <Section title={t("Damage to the room?")}>
                  <p className="mb-2 text-xs text-muted-ink">
                    {t("Keep part of the security deposit ({held} held) against damage before refunding the rest.", {
                      held: fmt(ctx.deposit.held),
                    })}
                  </p>
                  <div className="grid gap-2 sm:grid-cols-3">
                    <input className={inputCls} type="number" min="0" step={step} inputMode="decimal"
                      placeholder={t("Amount")} value={withholdAmt}
                      onChange={(e) => setWithholdAmt(e.target.value)} />
                    <input className={cn(inputCls, "sm:col-span-2")} placeholder={t("What was damaged")}
                      value={withholdReason} onChange={(e) => setWithholdReason(e.target.value)} />
                  </div>
                  <Button className="mt-2" variant="outline"
                    disabled={busy || !(Number(withholdAmt) > 0) || !withholdReason.trim()}
                    onClick={() => void withhold()}>
                    {t("Withhold for damage")}
                  </Button>
                </Section>
              )}

              <p className="text-xs text-muted-ink">
                {t("Anything unusual (a split, an allowance, a correction)? Open the folio, then come back here.")}{" "}
                {ctx.folios[0] && (
                  <a href={folioLink(ctx.folios[0].folio)} target="_blank" rel="noreferrer"
                    className="font-medium text-accent-ink hover:underline">
                    {t("Open folio")}
                  </a>
                )}
              </p>
            </div>
          )}

          {current === "guest" && (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-sm text-secondary-ink">
                  {t("Your property's check-out routine. Tick each one as you go.")}
                  <span className="ms-1 text-muted-ink">
                    {t("Keys {range} · {all} all", {
                      range: `1-${Math.min(guestSteps.length, 9)}`,
                      all: "A",
                    })}
                  </span>
                </p>
                <Button type="button" variant="outline" className="h-8 shrink-0 text-xs"
                  onClick={() => setTicked((p) => {
                    const next = { ...p }
                    for (const s of guestSteps) if (s.step_key) next[s.step_key] = true
                    return next
                  })}>
                  {t("Tick all")}
                  <kbd className="ms-1.5 rounded border border-control bg-canvas px-1 py-0.5 text-[10px] font-semibold text-muted-ink">A</kbd>
                </Button>
              </div>
              {guestSteps.map((s, i) => {
                const done = ticked[s.step_key] || s.state === "done"
                const hotkey = i < 9 ? String(i + 1) : null
                return (
                  <button key={s.step_key || s.title} type="button"
                    onClick={() => setTicked((p) => ({ ...p, [s.step_key]: !p[s.step_key] }))}
                    className={cn(
                      "flex w-full items-start gap-3 rounded-xl border p-3 text-start",
                      done ? "border-success-line bg-success-subtle/60" : "border-line hover:border-accent-line-strong",
                    )}>
                    <span className={cn(
                      "mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full border",
                      done ? "border-emerald-500 bg-success-fill text-on-solid" : "border-control",
                    )}>
                      {done ? <Check className="size-3" aria-hidden /> : null}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex items-center gap-2">
                        <span className="block text-sm font-semibold text-ink">{t(s.title)}</span>
                        {hotkey && (
                          <kbd className="rounded border border-control bg-surface px-1.5 py-0.5 text-[10px] font-semibold tabular-nums text-muted-ink"
                            title={t("Press {key} to tick", { key: hotkey })}>
                            {hotkey}
                          </kbd>
                        )}
                      </span>
                      <span className="mt-1 block text-sm text-secondary-ink">
                        {s.prompt_to_guest ? `"${t(s.prompt_to_guest)}"` : s.tip || t(s.instruction)}
                      </span>
                    </span>
                  </button>
                )
              })}
            </div>
          )}

          {current === "confirm" && (
            <div className="space-y-4">
              <Problems items={ctx.blockers.filter((b) => !["owed", "refund", "deposit_refund", "credit_blocked"].includes(b.code))}
                folioLink={folioLink} />
              <Section title={t("Ready to check out")}>
                <ul className="space-y-1 text-sm text-secondary-ink">
                  <li>
                    {r.guest_name}
                    {r.room_number ? ` · ${t("Room {n}", { n: r.room_number })}` : ""}
                  </li>
                  <li>{t("Guest's balance")}: {fmt(ctx.totals.owed - ctx.totals.refund_due)}</li>
                  {ctx.totals.to_city_ledger > eps && (
                    <li className="text-info-ink">
                      {t("{amount} moves to the company's account.", { amount: fmt(ctx.totals.to_city_ledger) })}
                    </li>
                  )}
                </ul>
              </Section>
              {!ctx.settled && (
                <p className="text-sm text-danger-ink">{t("Settle the guest's bill first (Payment step).")}</p>
              )}
              {ctx.pending_bills.some((b) => b.billable) && (
                <Section title={t("Still not on the bill")} tone="warn">
                  <ul className="space-y-1 text-sm text-secondary-ink">
                    {ctx.pending_bills.filter((b) => b.billable).map((b) => (
                      <li key={b.name} className="flex justify-between gap-2">
                        <span>{translate(b.label)} · {b.name} · {t(b.status)}</span>
                        <span className="font-medium tabular-nums">{fmt(b.amount)}</span>
                      </li>
                    ))}
                  </ul>
                  <p className="mt-2 text-xs text-warning-ink">
                    {ctx.pending_bills.some((b) => b.billable && b.can_post_to_room)
                      ? t("Check-out waits for these. Go back to the Bill step and post them to the room, or settle them at the outlet.")
                      : t("Check-out waits for these. Settle them at the outlet.")}
                  </p>
                </Section>
              )}
              {ctx.companions.length > 0 && (
                <Section title={t("Others from this group still in house")} tone="warn">
                  <p className="mb-2 text-xs text-warning-ink">
                    {t("This checks out {name} only. Check out the others one at a time when they leave.", { name: r.guest_name })}
                  </p>
                  <ul className="space-y-1.5 text-sm">
                    {ctx.companions.map((c) => (
                      <li key={c.name} className="flex items-center justify-between gap-2">
                        <span>
                          {c.guest_name}
                          {c.room_number ? ` · ${t("Room {n}", { n: c.room_number })}` : ""}
                        </span>
                        {props.onOpenReservation && (
                          <button type="button" className="text-sm font-medium text-accent-ink hover:underline"
                            onClick={() => props.onOpenReservation?.(c.name)}>
                            {t("Check out")}
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                </Section>
              )}
              <p className="text-xs text-muted-ink">
                {t("Checking out frees the room for housekeeping and records who checked the guest out.")}
              </p>
            </div>
          )}

          {current === "invoice" && (
            <div className="space-y-4">
              {checkedOut ? (
                <p className="rounded-xl border border-success-line bg-success-subtle px-3 py-2 text-sm text-success-ink">
                  <Check className="me-1 inline size-4" aria-hidden />
                  {t("{name} is checked out.", { name: r.guest_name })}
                </p>
              ) : (
                <p className="text-sm text-secondary-ink">{t("Invoices are issued once the guest is checked out.")}</p>
              )}
              {creditWarnings.length > 0 && (
                <Section title={t("Checked out with a company credit warning")} tone="warn">
                  <ul className="list-disc ps-5 text-sm">{creditWarnings.map((w) => <li key={w}>{translate(w)}</li>)}</ul>
                </Section>
              )}
              {checkedOut && (() => {
                const own = ctx.folios.filter((f) => f.side !== "group")
                return (
                  <>
                  {readyInvoices.length > 0 && (
                    <TillCard till={ctx.till} amountStep={step} onOpened={() => void load()}
                      purpose={t("to issue the invoice")} />
                  )}
                  <Section title={t("Invoices")}>
                    <ul className="divide-y divide-line-subtle text-sm">
                      {own.map((f) => (
                        <li key={f.folio} className="flex flex-col gap-2 py-2 sm:flex-row sm:items-center sm:justify-between">
                          <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                            <span>{t("{type} folio", { type: t(f.folio_type) })} · {f.folio}</span>
                            {(f.sales_invoice || (!f.fiscal_state && f.invoice_number)) ? (
                              <span className="font-mono font-medium text-success-ink">{f.sales_invoice || f.invoice_number}</span>
                            ) : null}
                            {f.fiscal_state === "fiscalised" && f.fiscal_fdn ? (
                              <span className="font-mono text-xs text-secondary-ink">
                                {t("FDN {fdn}", { fdn: f.fiscal_fdn })}
                              </span>
                            ) : null}
                          </span>
                          {f.status === "Closed" && (
                            <span
                              className={cn(
                                "inline-flex shrink-0 items-center whitespace-nowrap rounded-full border px-2 py-0.5 text-xs font-medium",
                                f.fiscal_state === "fiscalised" && f.fiscal_is_final && !f.fiscal_sandbox
                                  ? "border-success-line bg-success-subtle text-success-ink"
                                  : f.fiscal_state === "unverified" || f.fiscal_sandbox || (f.fiscal_state && f.fiscal_state !== "not_efris")
                                    ? "border-warning-line bg-warning-subtle text-warning-ink"
                                    : "border-line bg-surface-raised text-secondary-ink",
                              )}
                            >
                              {f.fiscal_state === "unverified" ? t("Fiscal status unavailable")
                                : f.fiscal_sandbox ? t("Test fiscal number - not a valid tax invoice")
                                : f.fiscal_state === "fiscalised" && f.fiscal_is_final ? t("Issued") : f.fiscal_state && f.fiscal_state !== "not_efris"
                                ? t("Fiscal document pending") : t("Not fiscal")}
                            </span>
                          )}
                          {f.status === "Closed" && (f.fiscal_is_final || (!f.fiscal_state && f.accounting_invoice_resolved)) &&
                            <CheckoutEmail folio={f.folio} />}
                          <details open={posted.popupBlocked && (f.receipts?.length ?? 0) > 0}>
                            <summary>{t("Receipts ({n})", {n: f.receipts?.length ?? 0})}</summary>
                            {f.receipts?.map(row => <a className="block text-accent-ink underline" key={row.payment}
                              href={receiptPath(f.folio, row.payment)} target="_blank" rel="noreferrer">
                              {receiptLinkLabel(row, f.receipt_details?.[row.payment], row.payment)}
                            </a>)}
                          </details>
                          {f.status === "Closed" ? (
                            <a href={folioLink(f.folio)} target="_blank" rel="noreferrer"
                              className="inline-flex items-center gap-1 font-medium text-accent-ink hover:underline">
                              <Printer className="size-4" aria-hidden />
                              {f.fiscal_is_final && (f.fiscal_state === "fiscalised" || f.fiscal_tax_invoice) ? t("Print tax invoice")
                                : f.fiscal_is_final || (!f.fiscal_state && f.accounting_invoice_resolved) ? t("Print invoice") : t("Print folio")}
                            </a>
                          ) : !f.has_charges ? (
                            <span className="text-xs text-muted-ink">{t("Nothing to invoice")}</span>
                          ) : Math.abs(f.balance) > eps ? (
                            <a href={folioLink(f.folio)} target="_blank" rel="noreferrer"
                              className="text-xs font-medium text-danger-ink underline">
                              {t("Has a balance of {amount}: open the folio", { amount: fmt(f.balance) })}
                            </a>
                          ) : (
                            <Button variant="outline" disabled={busy || !ctx.till.open} onClick={() => void invoice([f.folio])}>
                              {t("Close and generate invoice")}
                            </Button>
                          )}
                        </li>
                      ))}
                    </ul>
                    {readyInvoices.length > 1 && (
                      <Button className="mt-3" disabled={busy || !ctx.till.open}
                        onClick={() => void invoice(readyInvoices.map((f) => f.folio))}>
                        {t("Generate all invoices")}
                      </Button>
                    )}
                  </Section>
                  </>
                )
              })()}
            </div>
          )}
        </div>
      )}
    </Sheet>
  )
}
