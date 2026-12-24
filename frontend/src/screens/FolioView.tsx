import PackageAllowancesCard from "../components/PackageAllowancesCard"
import CheckoutRefund, { type RefundOptions, type Capability } from "../components/CheckoutRefund"
import { PendingRefundStatus } from "../components/PendingRefundStatus"
import { BillingActions, useBillingDocuments } from "../components/BillingOutput"
import { ProformaDocument, type Proforma } from "../components/ProformaDocument"
import { DocumentLetterhead, DocumentLegend } from "../components/DocumentLetterhead"
import { PriorSystemAdvance, usePostedReceipt } from "../components/DepositPanel"
import { SettlementBalance, SettlementPreview, useSettlementQuote } from "../components/SettlementPreview"
import SplitReason, { useSplitReason } from "../components/SplitReason"
import TenderPicker, { TenderInput, resolveTender, takesExact, tenderAmount, tenderModes, tenderReady, tenderTypeOf, useTenderRates } from "../components/TenderPicker"
import { AgreedTermsNote, currencyText, formatFxRate, ReferenceCurrencyNote, StayRateNote } from "../components/ContractTariff"
import RowCorrection from "../components/RowCorrection"
import { FiscalDocument, type Fiscal } from "../components/FiscalDocument"
import FolioWindowTabs, { type FolioWindowTabItem } from "../components/FolioWindowTabs"
import RoutingInstructionDrawer from "../components/RoutingInstructionDrawer"
import ReceiptTransferDialog from "../components/ReceiptTransferDialog"
import CreditRebillDialog from "../components/CreditRebillDialog"
import { ResponsiveList, Popin } from "../components/ui/responsive-list"
import { flushSync } from "react-dom"
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react"
import { ArrowLeft, ArrowRightLeft, ChevronDown, ChevronRight, Printer, TriangleAlert } from "lucide-react"
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom"
import { formatDate, roomLabel } from "../lib/utils"
import { printWithOrientation } from "../lib/print"
import {
  call,
  getCurrentProperty,
  newIdempotencyKey,
  reverseUnusedNights,
  stayWindowRefusalCode,
  type BilledNightsPlan,
  type ReferenceCurrency,
  type TariffReference,
} from "../lib/api"
import AdvanceBillDialog from "../components/AdvanceBillDialog"
import BilledNightsPreview from "../components/BilledNightsPreview"
import SupervisorSignOff from "../components/SupervisorSignOff"
import EditableNationality from "../components/EditableNationality"
import LinkedRecords from "../components/LinkedRecords"
import AllowanceRequests from "../components/AllowanceRequests"
import FolioDiscount from "../components/FolioDiscount"
import { billingOutcome, type BillingSubmission } from "../lib/billingOutcome"
import { ADVANCE_BILL_ACTION } from "../lib/discountHint"
import ChangeCompany from "../components/ChangeCompany"
import {
  cur,
  fmtAmount,
  fmtMoney,
  type MoneyContext,
  locale,
  moneyDigits,
  roundMoney,
  sellsAlcohol,
  taxLabel,
  taxRates,
  useLocale,
} from "../lib/money"
import { defaultChargeTaxRate } from "../lib/chargeTax"
import { windowBalance, folioLabel, shareFolioArgs, windowBadge, type SiblingFolio } from "../lib/folioLabel"
import { tenderNeedsReference } from "../lib/tender"
import { serverError } from "../lib/resource"
import { useCashierAuth } from "../lib/cashierAuth"
import { useAuth } from "../lib/auth"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { useT, t as translate, useUILanguage } from "../lib/i18n"
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "../components/ui/card"

interface ChargedNightPreview {
  nights: { date: string; charged: number; new: number }[]
  requires_pin?: boolean
}

interface CommercialLine {
  row: string
  posting_date: string
  stay_date?: string | null
  charge_type: string
  description: string | null
  qty?: number
  rate?: number
  amount: number
  gst_rate: number | null
  gst_rates?: number[]
  gst_amount: number
  total: number
  service_code?: string | null
  transaction_code?: string | null
  idempotency_key?: string | null
  reversal_of?: string | null
  split_of?: string | null
  /** an outlet (POS) charge sent to the folio, or its reversal */
  is_outlet_transfer?: boolean
  bundled?: boolean
  bundle_key?: string | null
  bundle_rows?: string[]
  package_included_child?: boolean
  included_elements?: string[]
  breakdown?: {
    row: string
    posting_date?: string
    stay_date?: string | null
    charge_type: string
    transaction_code?: string | null
    description: string | null
    amount: number
    gst_rate: number | null
    gst_amount: number
    total: number
  }[]
}

interface InvoiceData {
  pending_refunds?: import("../components/PendingRefundStatus").PendingRefund[]
  business_date?: string
  can_generate_proforma: boolean
  can_deliver_proforma: boolean
  currency_decimals?: number
  folio: {
    name: string
    property?: string
    status: "Open" | "Closed"
    folio_type?: string
    window_no?: number | null
    payee_type?: string | null
    payee_company?: string | null
    payee_agent?: string | null
    payment_method?: string | null
    group_booking?: string | null
    bill_to_name?: string | null
    invoice_number: string | null
    /** the accounting system's invoice for this folio, where it issued one:
     *  it is then corrected there (credit note and re-bill), never here */
    sales_invoice?: string | null
    guest_name: string
    charges: {
      name: string
      posting_date: string
      stay_date?: string | null
      auto_posted?: number | boolean
      idempotency_key?: string | null
      fixed_charge_key?: string | null
      native_pos_order?: string | null
      charge_type: string
      description: string
      qty?: number
      rate?: number
      transaction_code?: string | null
      routing_instruction?: string | null
      allowance_serial?: string | null
      /** on a void's reversal line: the line it reverses (both stay on the bill) */
      reversal_of?: string | null
      void_reason?: string | null
      voided_by?: string | null
      /** the line a split part, or a split's reversal, came from */
      split_of?: string | null
      /** outlet charge reference (e.g. POS order) — moves whole, never splits */
      source_ref?: string | null
      amount: number
      gst_rate: number
      gst_amount: number
      total: number
    }[]
    payments: {
      name: string
      exchange_rate_date?: string | null
      payment_kind?: string | null
      posting_date: string
      mode: string
      amount: number
      reference: string | null
      currency?: string | null
      fx_amount?: number | null
      exchange_rate?: number | null
      refund_of?: string | null
      reversal_of?: string | null
      transferred_from?: string | null
      transferred_to?: string | null
      transfer_group_key?: string | null
    }[]
    charges_total: number
    tax_total: number
    grand_total: number
    payments_total: number
    balance: number
  }
  property: {
    currency: string
    currency_symbol?: string
    decimals?: number
    locale?: string
    name: string
    legal_name: string | null
    logo_url: string | null
    address: string
    state: string | null
    gstin: string | null
    phone: string | null
    email: string | null
    sac: string | null
    place_of_supply: string | null
    tax_label?: string
    tax_id_label?: string
    /** the pack's line on how tax is shown (India: GST inclusive) */
    tax_note?: string
  }
  /** an Account folio (raised on a company's AR account) has no stay:
   *  only reservation (null) and company come back */
  stay: TariffReference & {
    /** the contract currency, its rate and the bill in it (Property reference currency calculation) */
    reference_currency?: ReferenceCurrency | null
    reservation: string | null
    status?: string
    check_in: string
    check_out: string
    arrival: string | null
    departure: string | null
    nights: number
    adults: number
    children: number
    pax: number
    room_type_name?: string | null
    meal_plan_name?: string | null
    meal_plan: string | null
    room_type: string | null
    room: string | null
    room_number?: string | null
    company: string | null
    group_booking: string | null
    booked_by_name: string | null
    booked_by_phone: string | null
    contact_preference: string | null
  }
  gst_summary: {
    rate: number
    taxable: number
    cgst: number
    sgst: number
    total_tax: number
  }[]
  bill_to: { name: string; gstin: string | null } | null
  /** What the tax authority requires on the bill - ZATCA's QR code and
   *  bilingual title in Saudi Arabia; null elsewhere. */
  statutory?: {
    title_ar: string
    qr_image: string
    uuid: string
    icv: number
    status: string
  } | null
  /** Under the ERP accounting bridge: the Sales Invoice behind a settled
   *  folio and its fiscal identifiers (null on an open folio or without it). */
  fiscal?: Fiscal | null
  /** The signed-in user can preview and approve charged-night corrections on this folio. */
  charged_night_correction?: boolean
  /** true when hospitality_kamra.credit_and_rebill is installed on this bridge site */
  bridge_credit_and_rebill?: boolean
  outlet_transfers_total?: number
  outlet_transfers_vat_included?: boolean
  document: {
    title: string
    title_local?: string | null
    is_final: boolean
    number: string
    /** this folio's own number, when the ERP invoice is the tax invoice */
    internal_number?: string | null
    reprint?: number | null
    prints?: number
    is_void?: boolean
    date: string
    amount_in_words: string
    footer: string | null
    invoice_footer?: string | null
    service_code_label: string
    accounting_tax_note?: string | null
  }
  /** Where the printed tax breakdown came from: folio lines, the linked
   *  accounting invoice, or accounting_unavailable when it could not be read. */
  tax_source?: "folio" | "accounting" | "accounting_unavailable" | "accounting_deferred"
  /** Charges with the service code the tax authority expects per LINE -
   *  a room night, a restaurant cover and a laundry bag are three
   *  different supplies and can't share one code. */
  lines: {
    row: string
    posting_date: string
    stay_date?: string | null
    charge_type: string
    description: string | null
    qty: number
    rate: number
    amount: number
    gst_rate: number
    gst_amount: number
    total: number
    service_code: string | null
    transaction_code?: string | null
    idempotency_key?: string | null
    reversal_of?: string | null
    split_of?: string | null
    is_outlet_transfer?: boolean
    bundle_key?: string | null
    bundle_rows?: string[]
    package_included_child?: boolean
  }[]
  commercial_lines?: CommercialLine[]
  commercial_summary_by_head?: {
    head: string
    amount: number
    tax: number
    total: number
    lines: number
    service_code?: string | null
  }[]
  package_display_mode?: "Inclusive" | "Separate Add-on"
  has_inclusive_packages?: boolean
  guest: {
    guest_id?: string
    name: string
    phone: string | null
    email: string | null
    nationality: string | null
    address: string
    id_type: string | null
  }
  /** what the issued credit notes on this invoice add up to */
  credited?: number
  credited_amount?: number
  credit_notes?: string[]
  credit_status?: "Credited" | "Partially credited" | null
  settlement_balance?: number
  net_collectible_balance?: number
  summary_by_head: {
    head: string
    amount: number
    tax: number
    total: number
    lines: number
    service_code: string | null
  }[]
  tax_summary: {
    rate: number
    taxable: number
    total_tax: number
    parts: { label: string; rate: number; amount: number }[]
  }[]
}

interface TransactionCodeChoice {
  code: string
  description: string
  charge_type?: string | null
  is_alcohol?: number
}

interface InHouseRoomChoice {
  name: string
  room_number?: string | null
  guest_name?: string | null
}

const CHARGE_TYPES = [
  "Food & Beverage", "Minibar", "Laundry", "Spa", "Taxi",
  "Early Check-in", "Late Checkout", "Pet Charge", "Discount", "Misc",
]

const FALLBACK_CODES: TransactionCodeChoice[] = [
  { code: "2000", description: "Food & Beverage", charge_type: "Food & Beverage", is_alcohol: 0 },
  { code: "2010", description: "Beverage & Alcohol", charge_type: "Food & Beverage", is_alcohol: 1 },
  { code: "2100", description: "Minibar", charge_type: "Minibar", is_alcohol: 0 },
  { code: "3000", description: "Laundry", charge_type: "Laundry", is_alcohol: 0 },
  { code: "3100", description: "Spa", charge_type: "Spa", is_alcohol: 0 },
  { code: "3200", description: "Taxi", charge_type: "Taxi", is_alcohol: 0 },
  { code: "8000", description: "Miscellaneous", charge_type: "Misc", is_alcohol: 0 },
]

const inputCls =
  "rounded-lg border border-control bg-surface px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus"

/** One labelled fact on the printed bill - label and value stay on the
 *  same line so the header block reads as a form, not a paragraph. */
function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  useUILanguage()
  return (
    <div className="flex gap-2">
      <dt className="min-w-24 max-w-44 shrink-0 break-words text-muted-ink">{translate(label)}</dt>
      <dd className="min-w-0">{children}</dd>
    </div>
  )
}

/** Kamra Verify: check the bill-to tax ID before the invoice goes out.
 *  Offered where the country pack has it (India: GSTIN); paid per check
 *  from the Kamra Connect wallet. */
function VerifyTaxId({ taxId, name, symbol }: { taxId: string; name: string; symbol?: string }) {
  const { t } = useT()
  const [busy, setBusy] = useState(false)
  const [res, setRes] = useState<{ ok: boolean; text: string } | null>(null)
  return (
    <span className="print:hidden">
      {" "}
      <button type="button" disabled={busy}
        className="text-xs font-medium text-accent-ink hover:underline disabled:opacity-50"
        title={t("ID verification partner checks this tax ID with the tax network. Charged per check to your verification wallet.")}
        onClick={async () => {
          setBusy(true); setRes(null)
          try {
            const r = await call<{ valid: boolean; legal_name: string; status: string; charged: number }>(
              "kamra.api.verify_tax_id",
              { property: getCurrentProperty(), tax_id: taxId, business_name: name })
            setRes({
              ok: r.valid && (r.status || "").toLowerCase() === "active",
              text: `${r.valid ? r.legal_name || t("Valid") : t("Not a valid tax ID")}${r.status ? ` · ${r.status}` : ""} · ${symbol ?? cur()}${r.charged}`,
            })
          } catch (e) {
            setRes({ ok: false, text: serverError(e) })
          } finally {
            setBusy(false)
          }
        }}>
        {busy ? t("Checking…") : t("Verify")}
      </button>
      {res && <span className={`ms-1 text-xs ${res.ok ? "text-success-ink" : "text-critical-ink"}`}>{translate(res.text)}</span>}
    </span>
  )
}

const NIGHT_CHARGE_TYPES = new Set(["Room", "Room Levy", "Extra Guests", "Meal Plan"])
const NIGHTLY_FIXED_RE = /:(\d{4}-\d{2}-\d{2})$/

function isAuditedNightCharge(
  c: InvoiceData["folio"]["charges"][number],
  stayDate: string | null,
  businessDate: string | null,
): boolean {
  if (!businessDate || !c.posting_date) return false
  if (c.source_ref || c.native_pos_order) return false
  const idem = c.idempotency_key ?? ""
  if (idem.startsWith("pkgover:")) return false
  const fcKey = c.fixed_charge_key ?? ""
  if (fcKey.endsWith(":arrival") || fcKey.endsWith(":departure")) return false
  let night: string | null = null
  const m = NIGHTLY_FIXED_RE.exec(fcKey)
  if (m) night = m[1]
  else if (idem.startsWith("pkg:") && stayDate) night = stayDate
  else if (NIGHT_CHARGE_TYPES.has(c.charge_type)) night = stayDate || c.posting_date
  else if (c.charge_type === "Rate Adjustment" && stayDate) night = stayDate
  if (!night) return false
  return night < businessDate && c.posting_date < businessDate
}

/** A charge line's actions on one compact line (OPERA folio billing); while the inline
 *  correction form is open it has the cell to itself, and Move comes back when it closes. */
function ChargeActions({ folio, row, property, businessDate, auditedNight, correct, onMove, act }: {
  folio: string
  row: string
  property?: string
  businessDate?: string | null
  auditedNight?: boolean
  correct: boolean
  onMove: (() => void) | null
  act: (fn: () => Promise<unknown>, onError: (message: string) => void) => Promise<void>
}) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const correcting = correct && open
  if (!correct && !onMove) return null
  return (
    <div data-row-actions
      className={correcting ? "grid min-w-56 gap-1.5 text-start" : "inline-flex items-center justify-end gap-1.5"}>
      {correct && (
        <RowCorrection
          folio={folio}
          row={row}
          property={property}
          businessDate={businessDate}
          auditedNight={auditedNight}
          modes={[]}
          act={act}
          onOpenChange={setOpen}
        />
      )}
      {onMove && !correcting && (
        <button
          aria-label={t("Move or split this charge")}
          className="inline-flex min-h-11 items-center gap-1 rounded-md border border-line px-2 py-1 text-xs text-muted-ink hover:border-accent-control hover:text-ink"
          onClick={onMove}
        >
          <ArrowRightLeft className="size-3" aria-hidden />
          {t("Move")}
        </button>
      )}
    </div>
  )
}

function settlementPrecision(invoice: InvoiceData, locale?: ReturnType<typeof useLocale>, fxDecimals?: Record<string, number>) {
  const home = invoice.property.currency
  return {
    ...locale?.currency_decimals,
    ...fxDecimals,
    [home]: moneyDigits(home, invoice.currency_decimals ?? invoice.property.decimals
      ?? locale?.currency_decimals?.[home] ?? locale?.decimals),
  }
}

function latestProforma(folio: string) {
  return call<Proforma | null | undefined>("kamra.api.latest_folio_proforma", { folio })
}

function IssuedFolioProforma({ folio }: { folio: string }) {
  const { t } = useT()
  const [doc, setDoc] = useState<Proforma | null | undefined>(undefined)
  const [error, setError] = useState("")
  useEffect(() => {
    let active = true
    latestProforma(folio).then(result => { if (active) setDoc(result ?? null) })
      .catch(e => { if (active) setError(serverError(e)) })
    return () => { active = false }
  }, [folio])
  if (error) return <p role="alert">{error}</p>
  if (doc) return <ProformaDocument payload={doc} canDeliver />
  return <p role="status">{doc === undefined ? t("Loading…") : t("Nothing to show.")}</p>
}

export default function FolioView() {
  const { proformaDeliveryOnly } = useAuth()
  const { name } = useParams()
  if (proformaDeliveryOnly && name) return <IssuedFolioProforma key={name} folio={name} />
  return <LiveFolioView />
}

function LiveFolioView() {
  const { t } = useT()
  const { name } = useParams()
  const [searchParams] = useSearchParams()
  const navigate = useNavigate()
  const [data, setData] = useState<InvoiceData | null>(null)
  const billing = useBillingDocuments(
    data?.folio.name === name && data?.folio.status === "Closed" ? name : undefined,
    JSON.stringify([data?.folio.sales_invoice, data?.credit_notes]),
  )
  const chargedCompany = billing?.charged_company || (data?.folio.payee_type === "Company" && data.folio.payee_company)
  const invoice = billing?.invoice
  const [proforma, setProforma] = useState<Proforma | null>(null)
  useEffect(() => {
    const restore = () => setProforma(null)
    window.addEventListener("afterprint", restore)
    return () => window.removeEventListener("afterprint", restore)
  }, [])
  const [siblings, setSiblings] = useState<SiblingFolio[]>([])
  const [windowOverview, setWindowOverview] = useState<{
    window_cap: number
    can_add_window: boolean
    windows: FolioWindowTabItem[]
  } | null>(null)
  const [txnCodes, setTxnCodes] = useState<TransactionCodeChoice[]>([])
  const [inHouseRooms, setInHouseRooms] = useState<InHouseRoomChoice[]>([])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const [charge, setCharge] = useState({
    charge_type: "Food & Beverage",
    transaction_code: "",
    description: "",
    amount: "",
    // the property's own rate (0% where it charges no tax), never a made-up one
    gst_rate: defaultChargeTaxRate(taxRates(), locale().services_tax_rate),
  })
  const taxPicked = useRef(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [expandedBundles, setExpandedBundles] = useState<Set<string>>(new Set())
  const [displayModeBusy, setDisplayModeBusy] = useState(false)
  const [splitMode, setSplitMode] = useState<"auto" | "qty">("auto")
  const [partVal, setPartVal] = useState("")
  const [qtyVal, setQtyVal] = useState("1")
  const [moveRoomTarget, setMoveRoomTarget] = useState("")
  const [moveRoomReason, setMoveRoomReason] = useState("")
  const loc = useLocale()
  const [display, setDisplay] = useState<Record<string, { mode_label: string; display_kind: string; reference: string | null }>>({})
  type StayPosition = { unposted_nights?: number | null; estimated_balance_due: number; credit: number; posted_charges: number; total_cost_of_stay: number }
  const [position, setPosition] = useState<StayPosition | null>(null)
  const [fillStay, setFillStay] = useState(false)
  const [payment, setPayment] = useState({
    mode: "",
    amount: "",
    reference: "",
    kind: "Payment",
    currency: "",
  })
  // one key per Record press; reused on retry (#550)
  const [paymentKey, setPaymentKey] = useState(newIdempotencyKey)
  const folioProperty = data && data.folio.name === name ? data.folio.property || data.property.name : ""
  const tenderLocale = useLocale(folioProperty)
  const { receipt, prepare, posted } = usePostedReceipt(data?.folio.property || null)
  const home = data?.property.currency || tenderLocale.currency
  const { today: settlementRates, rates: fxRates, decimals: fxDecimals } = useTenderRates(folioProperty, !!folioProperty)
  const currentTender = useRef({ property: folioProperty, rates: settlementRates, locale: tenderLocale, fxDecimals })
  useEffect(() => {
    currentTender.current = { property: folioProperty, rates: settlementRates, locale: tenderLocale, fxDecimals }
  }, [folioProperty, settlementRates, tenderLocale, fxDecimals])
  const availableTenders = tenderModes(tenderLocale, home, true)
  const paymentTenders = payment.kind === "Security Deposit"
    ? availableTenders.filter(({ currencies }) => currencies.includes(home)).map(({ mode }) => ({ mode, currencies: [home] }))
    : availableTenders
  const tender = resolveTender(paymentTenders, home, payment)
  const paymentReady = tenderReady(tender, home, settlementRates)
  const needsReference = tenderNeedsReference(tenderLocale, tender.mode)
  const missingReference = needsReference && !payment.reference.trim()
  const split = useSplitReason(error, payment.reference)
  const foreign = !!tender.currency && tender.currency !== home
  const [showIn, setShowIn] = useState("")
  const [shown, setShown] = useState<{
    currency: string; rate: number; rate_date: string; home_currency: string
    grand_total: number; balance: number
  } | null>(null)
  const quote = useSettlementQuote(folioProperty, foreign && paymentReady ? tender.currency : "",
    Number(payment.amount), { folio: data?.currency_decimals != null ? name : undefined, refusal: error })
  const [showCreditRebill, setShowCreditRebill] = useState(false)
  const [showRouting, setShowRouting] = useState(false)
  const [showAdvanceBill, setShowAdvanceBill] = useState(false)
  const moreMenuRef = useRef<HTMLDetailsElement>(null)
  const [unusedPlan, setUnusedPlan] = useState<BilledNightsPlan | null>(null)
  const [unusedRefresh, setUnusedRefresh] = useState(0)
  const [unusedStaleMessage, setUnusedStaleMessage] = useState<string | null>(null)
  const [unusedSupervisor, setUnusedSupervisor] = useState("")
  const [unusedSupervisorPin, setUnusedSupervisorPin] = useState("")
  const [unusedReason, setUnusedReason] = useState("")
  const [unusedCashierPin, setUnusedCashierPin] = useState("")
  const unusedSupervisors = useMemo(
    () => (unusedPlan?.audited_supervisors ?? []).filter((s) => s.has_pin !== false),
    [unusedPlan],
  )
  const [transferPayment, setTransferPayment] = useState<InvoiceData["folio"]["payments"][number] | null>(null)
  const [allowance, setAllowance] = useState({ amount: "", department: "", reason: "", gst_rate: "0", reason_code: "" })
  const creditAmount = Number(allowance.amount)
  const creditRate = Number(allowance.gst_rate)
  const validCredit = Number.isFinite(creditAmount) && creditAmount > 0
  type CreditPreview = { balance_now: number; balance_after: number }
  const [creditResult, setCreditResult] = useState<{
    invoice: InvoiceData; amount: number; rate: number; preview?: CreditPreview; error?: string
  }>()
  useEffect(() => {
    if (!data || data.folio.name !== name || !validCredit) return
    let active = true
    const input = { invoice: data, amount: creditAmount, rate: creditRate }
    call<CreditPreview>("kamra.api.preview_allowance", { folio: name, amount: creditAmount, gst_rate: creditRate })
      .then(preview => { if (active) setCreditResult({ ...input, preview }) })
      .catch(error => { if (active) setCreditResult({ ...input, error: serverError(error) }) })
    return () => { active = false }
  }, [name, data, validCredit, creditAmount, creditRate])
  const [adjustCodes, setAdjustCodes] = useState<{ name: string; description: string }[]>([])
  const [allowanceNote, setAllowanceNote] = useState<string | null>(null)
  const [allowanceKey, setAllowanceKey] = useState(0)
  const [allowancePin, setAllowancePin] = useState<string | null>(null)
  const creditSubmission = useMemo(newIdempotencyKey, [name, allowance, allowancePin])
  const [panel, setPanel] = useState<"company" | "share" | null>(null)
  const [shares, setShares] = useState<Record<string, string>>({})
  const { ensureUnlocked, withPin: runWithPin, status: pinStatus } = useCashierAuth(folioProperty)
  const [refundBlock, setRefundBlock] = useState<(RefundOptions & { actions: Capability[]; folio: string }) | null>(null)
  useEffect(() => {
    let active = true
    setRefundBlock(null)
    if (name && data?.folio.name === name && data.stay.status === "Checked Out") {
      call<RefundOptions & { actions: Capability[] }>("kamra.api.refund_options", { folio: name })
        .then(block => {
          if (!active || !block) return
          const canRequest = data.folio.status === "Open" && block.due > 0 &&
            block.actions?.some(a => a.folio === name && !a.hidden && a.enabled &&
              (a.id === "request_refund" || a.id === "request_treasury_refund"))
          if (block.pending_requests.length || canRequest) setRefundBlock({ ...block, folio: name })
        })
        .catch(() => { if (active) setRefundBlock(null) })
    }
    return () => { active = false }
  }, [data, name])

  const { roles } = useAuth()
  const canRequestCorrection = roles.some(r => ["Front Desk", "Finance", "Hotel Admin", "System Manager", "Administrator"].includes(r))
  const canCorrect = roles.some((r) =>
    ["Finance", "Hotel Admin", "System Manager", "Administrator"].includes(r))
  const canCreditInvoice = roles.some((r) =>
    ["Finance", "Hotel Admin", "System Manager", "Administrator"].includes(r))
  const [correctionPreview, setCorrectionPreview] = useState<ChargedNightPreview | null>(null)
  const correctionRequiresPin = correctionPreview?.requires_pin !== false
  const [correction, setCorrection] = useState({ reason: "", pin: "" })

  const latestLoad = useRef(0)
  const activeFolio = useRef(name)
  useLayoutEffect(() => {
    activeFolio.current = name
    return () => {
      activeFolio.current = undefined
      latestLoad.current++
    }
  }, [name])
  const [issuedOnlyFolio, setIssuedOnlyFolio] = useState<string>()
  const [acceptedInvoiceLoadSeq, setAcceptedInvoiceLoadSeq] = useState<number | null>(null)
  const load = useCallback(() => {
    if (!name || name !== activeFolio.current) return
    const request = ++latestLoad.current
    setAcceptedInvoiceLoadSeq(null)
    call<InvoiceData | { view: "issued_proforma" }>("kamra.api.folio_invoice", { folio: name, allow_proforma_fallback: true })
      .then(async (d) => {
        if (request !== latestLoad.current) return
        if ("view" in d) {
          setData(null)
          setIssuedOnlyFolio(name)
          return
        }
        setIssuedOnlyFolio(undefined)
        const [labels, stayPosition] = await Promise.all([
          d.folio.payments.length ? call<typeof display>("kamra.payment_display.payment_display", { folio: name }).catch(() => ({})) : {},
          (d.folio.folio_type || "Guest") === "Guest" && d.stay.reservation && d.folio.status === "Open"
            ? call<StayPosition>("kamra.stay_position.get_stay_position", { reservation: d.stay.reservation }).catch(() => null)
            : null,
        ])
        if (request !== latestLoad.current) return
        const useStayBalance = d.stay.status === "Checked In" && stayPosition?.estimated_balance_due != null
        setFillStay(useStayBalance)
        setDisplay(labels)
        setPosition(stayPosition)
        setData(d)
        setAcceptedInvoiceLoadSeq(request)
        const arrival = d.stay.status && !["Checked In", "Checked Out", "Cancelled", "No Show"].includes(d.stay.status)
        const posted = windowBalance({ ...d, balance: d.folio.balance })
        const initial = useStayBalance ? stayPosition.estimated_balance_due : posted
        const scoped = currentTender.current.property === (d.folio.property || d.property.name)
          ? currentTender.current : undefined
        const decimals = settlementPrecision(d, scoped?.locale, scoped?.fxDecimals)
        setPayment((p) => ({
          ...p,
          kind: arrival ? "Advance" : "Payment",
          amount: tenderAmount(initial, p.currency || d.property.currency, d.property.currency, scoped?.rates ?? {}, decimals,
            takesExact(scoped?.locale, p.mode)),
        }))
        const [ov, sibs] = await Promise.all([
          call<{
            window_cap?: number
            can_add_window?: boolean
            windows?: Array<FolioWindowTabItem & { folio?: string }>
          }>("kamra.payment_transfers.folio_windows_overview", { folio: name }).catch(() => null),
          d.stay.reservation
            ? call<SiblingFolio[]>("kamra.api.reservation_folios", {
                reservation: d.stay.reservation,
              }).catch(() => [])
            : Promise.resolve([]),
        ])
        if (request !== latestLoad.current) return
        const normalizedSibs = Array.isArray(sibs) ? sibs : []
        if (ov && Array.isArray(ov.windows) && ov.windows.length > 0) {
          const mapped: FolioWindowTabItem[] = ov.windows.map((w) => ({
            ...w,
            name: w.folio || w.name,
            folio_type: w.folio_type || "Guest",
            status: w.status || "Open",
            balance: Number(w.balance ?? 0),
            grand_total: Number(w.grand_total ?? w.charges_total ?? 0),
            payments_total: Number(w.payments_total ?? 0),
          }))
          setWindowOverview({
            window_cap: ov.window_cap ?? 8,
            can_add_window: ov.can_add_window ?? false,
            windows: mapped,
          })
          setSiblings(normalizedSibs.length ? normalizedSibs : mapped)
        } else {
          setWindowOverview(null)
          setSiblings(normalizedSibs)
        }
      })
      .catch((e) => { if (request === latestLoad.current) setError(serverError(e)) })
  }, [name])

  useEffect(load, [load])
  useEffect(() => {
    call<{ name: string; description: string }[]>("kamra.ledger.list_reason_codes", { category: "Adjust" })
      .then((list) => setAdjustCodes(Array.isArray(list) ? list : []))
      .catch(() => {})
  }, [])

  const stayRes = data?.stay.reservation
  const folioOpen = data?.folio.status === "Open"
  useEffect(() => {
    if (!folioOpen || !folioProperty) return
    call<{
      transaction_codes?: TransactionCodeChoice[]
      in_house_reservations?: InHouseRoomChoice[]
    }>("kamra.routing.routing_options", {
      property: folioProperty,
      reservation: stayRes || undefined,
    })
      .then((res) => {
        if (Array.isArray(res?.transaction_codes) && res.transaction_codes.length > 0) {
          setTxnCodes(res.transaction_codes)
        }
        if (Array.isArray(res?.in_house_reservations)) {
          setInHouseRooms(res.in_house_reservations)
        }
      })
      .catch(() => {})
  }, [folioOpen, folioProperty, stayRes])

  const otherRates = fxRates.filter((rate) => rate.currency !== home)
  const displayCurrency = otherRates.some(r => r.currency === showIn) ? showIn : ""
  const balanceNow = data?.settlement_balance ?? data?.net_collectible_balance ?? data?.folio.balance
  useEffect(() => {
    setShown(null)
    if (!displayCurrency || !name) return
    let active = true
    call<NonNullable<typeof shown>>("kamra.ledger.folio_in_currency", { folio: name, currency: displayCurrency })
      .then((result) => { if (active) setShown(result) })
      .catch((e) => { if (active) setError(serverError(e)) })
    return () => { active = false }
  }, [displayCurrency, name, balanceNow])

  const correctionReservation = acceptedInvoiceLoadSeq !== null && data?.folio.name === name
    && data?.charged_night_correction ? stayRes : undefined
  useEffect(() => {
    setCorrectionPreview(null)
    setCorrection({ reason: "", pin: "" })
    if (!correctionReservation || acceptedInvoiceLoadSeq !== latestLoad.current) return
    let active = true
    call<ChargedNightPreview>(
      "kamra.api.correct_charged_nights", { reservation: correctionReservation, dry_run: 1 })
      .then((r) => { if (active) setCorrectionPreview(Array.isArray(r?.nights) ? r : null) })
      .catch(() => { if (active) setCorrectionPreview(null) })
    return () => { active = false }
  }, [correctionReservation, acceptedInvoiceLoadSeq])

  const unusedEligibleStatus =
    !data?.stay.status ||
    ["Confirmed", "Held", "Pending Payment", "Checked In", "Checked Out"].includes(data.stay.status)
  const unusedReservation =
    acceptedInvoiceLoadSeq !== null && data?.folio.name === name && stayRes && unusedEligibleStatus
      ? stayRes
      : undefined
  useEffect(() => {
    return () => {
      setUnusedSupervisorPin("")
      setUnusedCashierPin("")
    }
  }, [])
  useEffect(() => {
    setUnusedPlan(null)
    setUnusedSupervisorPin("")
    setUnusedCashierPin("")
    if (!unusedReservation || acceptedInvoiceLoadSeq !== latestLoad.current) return
    let active = true
    reverseUnusedNights(unusedReservation, { dry_run: 1 })
      .then((res) => {
        if (!active) return
        const plan = res && typeof res === "object" && "billed_nights" in res ? res.billed_nights : null
        if (plan && ((plan.nights?.length ?? 0) > 0 || (plan.blocked?.length ?? 0) > 0)) {
          setUnusedPlan(plan)
        } else {
          setUnusedPlan(null)
        }
      })
      .catch(() => {
        if (active) setUnusedPlan(null)
      })
    return () => {
      active = false
    }
  }, [unusedReservation, acceptedInvoiceLoadSeq, unusedRefresh])

  useEffect(() => {
    if (unusedSupervisors.length === 1) {
      setUnusedSupervisor((prev) => prev || unusedSupervisors[0].user)
    } else if (unusedSupervisor && !unusedSupervisors.some((s) => s.user === unusedSupervisor)) {
      setUnusedSupervisor("")
    }
  }, [unusedSupervisors, unusedSupervisor])

  const rates = loc.tax_rates
  const defaultRate = defaultChargeTaxRate(rates, loc.services_tax_rate)
  useEffect(() => {
    if (!taxPicked.current)
      setCharge((c) => ({ ...c, gst_rate: defaultRate }))
  }, [defaultRate])
  const noTax = rates.length === 1 && Number(rates[0]) === 0
  const effectiveCodes = (txnCodes.length ? txnCodes : FALLBACK_CODES).filter(
    (c) => sellsAlcohol() || !c.is_alcohol,
  )
  const chosenCode = effectiveCodes.find((c) => c.code === charge.transaction_code)
  const fnbWords = loc.fnb_charge_words ?? []
  const chargeText = `${charge.charge_type} ${charge.description}`.toLowerCase()
  const fixedRate: number | null =
    !chosenCode?.is_alcohol && loc.fnb_tax_rate != null && fnbWords.some((w) => chargeText.includes(w))
      ? Number(loc.fnb_tax_rate)
      : null

  const withPin = (params: Record<string, unknown>) => params

  async function act(fn: () => Promise<unknown>, onError: (message: string) => void = setError) {
    const request = latestLoad.current
    setBusy(true)
    setError(null)
    try {
      await ensureUnlocked()
      if (request !== latestLoad.current) return
      await fn()
      if (request === latestLoad.current) load()
    } catch (e) {
      onError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  function removeFolio(target: SiblingFolio) {
    act(async () => {
      await call("kamra.api.delete_folio", { folio: target.name })
      if (target.name === name) {
        const guest = siblings.find((s) => s.folio_type === "Guest")
        navigate(
          guest ? `/billing/${encodeURIComponent(guest.name)}` : "/billing",
        )
      }
    })
  }

  function closeMoreMenu() {
    if (moreMenuRef.current) moreMenuRef.current.open = false
  }

  function advanceBill() {
    if (!stayRes) return
    closeMoreMenu()
    setShowAdvanceBill(true)
  }

  const wantsAdvanceBill = searchParams.get("action") === ADVANCE_BILL_ACTION
  const focusedAdvanceBill = useRef(false)
  useEffect(() => {
    if (!wantsAdvanceBill || !data || !folioOpen || !stayRes || focusedAdvanceBill.current) return
    focusedAdvanceBill.current = true
    const button = document.getElementById(ADVANCE_BILL_ACTION)
    if (button) {
      const menu = button.closest("details")
      if (menu) menu.open = true
      button.scrollIntoView({ block: "center" })
      button.focus()
    }
    setShowAdvanceBill(true)
  }, [wantsAdvanceBill, data, folioOpen, stayRes])

  if (name && issuedOnlyFolio === name) return <IssuedFolioProforma key={name} folio={name} />
  if (!data || data.folio.name !== name)
    return error ? (
      <div className="my-6 rounded-lg border border-danger-line bg-danger-subtle px-4 py-3 text-sm text-danger-ink">
        {translate(error)}
      </div>
    ) : (
      <p className="py-10 text-center text-sm text-muted-ink">{t("Loading…")}</p>
    )

  const { folio, property, stay, gst_summary } = data
  const propertyLabel = (name: string) => folio.property && name.startsWith(folio.property + "-") ? name.slice(folio.property.length + 1) : name
  const doc = data.document
  const docCurrency = property.currency || loc.currency
  const docSymbol =
    property.currency_symbol != null
      ? property.currency_symbol
      : property.currency && property.currency !== loc.currency
        ? `${property.currency} `
        : cur()
  const docLocale = property.locale || loc.locale
  const decimals = settlementPrecision(data, tenderLocale, fxDecimals)
  const money: MoneyContext = { currency: docCurrency, currency_symbol: docSymbol, locale: docLocale, decimals: decimals[docCurrency] }
  const fmt = (n: unknown) => fmtAmount(n ?? 0, docCurrency, money.decimals, docLocale)
  const amount = (n: unknown) => <span dir="ltr" className="inline-block tabular-nums">{fmtMoney(n, money)}</span>
  const taxName = property.tax_label || taxLabel()
  const docTaxLabel = t(taxName.toUpperCase() === "TAX" ? "Tax" : taxName)
  const lines = data.lines ?? folio.charges.map((c) => ({ ...c, row: c.name, qty: c.qty ?? 1, rate: c.rate ?? c.amount, service_code: null }))
  const lineByRow = new Map(lines.map((l) => [l.row, l]))
  const taxRows = data.tax_summary ?? []
  const taxUnavailable = data.tax_source === "accounting_unavailable" || data.tax_source === "accounting_deferred"
  const taxed = taxUnavailable || Number(folio.tax_total) !== 0 ||
    lines.some((l) => Number(l.gst_rate) !== 0 || Number(l.gst_amount) !== 0) ||
    taxRows.length > 0
  const showLineTax = taxed && !taxUnavailable
  const displayedBalance = windowBalance({ ...data, balance: folio.balance })
  const currentCredit = creditResult?.invoice === data && creditResult.amount === creditAmount &&
    creditResult.rate === creditRate ? creditResult : undefined
  const creditNow = currentCredit?.preview?.balance_now ?? displayedBalance
  const creditAfter = validCredit ? currentCredit?.preview?.balance_after : creditNow
  const createsCredit = creditAfter != null && creditAfter < 0 && creditAfter < creditNow
  const balanceStatus = (value: number) => value < 0 ? t("hotel owes guest") : value > 0 ? t("guest owes hotel") : t("settled")

  const beforeArrival = !!(stay.reservation && stay.status && !["Checked In", "Checked Out", "Cancelled", "No Show"].includes(stay.status))
  const showStayFill = position?.estimated_balance_due != null && (folio.folio_type || "Guest") === "Guest"
  const stayDue = Math.max(0, position?.estimated_balance_due ?? 0)
  const fullBalance = fillStay && showStayFill ? stayDue : displayedBalance
  const exactTender = takesExact(tenderLocale, tender.mode)
  const fillFor = (choice: typeof tender) => tenderAmount(fullBalance, choice.currency, home, settlementRates, decimals, takesExact(tenderLocale, choice.mode))
  const fullTender = tenderAmount(showStayFill ? stayDue : displayedBalance, tender.currency, home, settlementRates, decimals, exactTender)
  const postedTender = tenderAmount(displayedBalance, tender.currency, home, settlementRates, decimals, exactTender)
  const tendered = Number(payment.amount)
  const homePayment = payment.kind === "Payment" && tender.currency === home
  const homeCash = homePayment && tenderTypeOf(tenderLocale, tender.mode) === "Cash"
  const paymentAmount = homeCash && fullBalance > 0 ? Math.min(tendered, fullBalance) : tendered
  const closeHint = displayedBalance !== 0 ? t("Settle the balance before closing this folio.")
    : (folio.folio_type || "Guest") === "Guest" && stay.status === "Checked In"
      ? t("This guest is still in house. Use Settle & continue stay.") : undefined
  const open = folio.status === "Open"
  const invoiced = !!(folio.invoice_number || folio.sales_invoice)
  const isFinal = doc ? doc.is_final : Boolean(folio.invoice_number)
  const hasServiceCode = lines.some((l) => Boolean(l.service_code))
  const groupBookingId = stay.group_booking || folio.group_booking || null

  const windowTabs: FolioWindowTabItem[] = windowOverview?.windows?.length
    ? windowOverview.windows
    : siblings.length
      ? siblings
      : (stay.reservation || groupBookingId)
        ? [{
            name: folio.name,
            folio_type: folio.folio_type || "Guest",
            status: folio.status,
            invoice_number: folio.invoice_number,
            sales_invoice: folio.sales_invoice,
            window_no: folio.window_no ?? 1,
            payee_type: folio.payee_type ?? "Guest",
            payee_company: folio.payee_company,
            payee_agent: folio.payee_agent,
            payment_method: folio.payment_method,
            bill_to_name: folio.bill_to_name,
            balance: folio.balance,
            settlement_balance: data.settlement_balance,
            net_collectible_balance: data.net_collectible_balance,
            grand_total: folio.grand_total,
            payments_total: folio.payments_total,
          }]
        : []

  const openTransferTargets = windowTabs.filter(
    (s) => s.status === "Open" && !s.invoice_number && !s.sales_invoice && s.name !== folio.name,
  )

  function remainingTransferable(p: InvoiceData["folio"]["payments"][number]): number {
    const origAmt = Number(p.amount || 0)
    if (origAmt <= 0) return 0
    const prefix = `PT:${p.name}:`
    let deducted = 0
    for (const row of folio.payments) {
      if (row.name === p.name) continue
      const rowAmt = Number(row.amount || 0)
      if (rowAmt >= 0) continue
      if (row.refund_of === p.name) {
        deducted += Math.abs(rowAmt)
      } else if (row.transferred_to && (row.transfer_group_key || "").startsWith(prefix)) {
        deducted += Math.abs(rowAmt)
      }
    }
    return Math.max(0, roundMoney(origAmt - deducted, home))
  }

  if (proforma && proforma.invoice.folio.name === name) {
    return <>
      <Button variant="outline" className="print:hidden" onClick={() => setProforma(null)}>{t("Back")}</Button>
      <ProformaDocument payload={proforma} canDeliver={data?.can_deliver_proforma === true} />
    </>
  }

  const preArrival = open && stay.reservation && stay.status &&
    !["Checked In", "Checked Out", "Cancelled", "No Show"].includes(stay.status) && folio.charges.length === 0
  const prints = doc?.reprint ?? doc?.prints ?? 0
  const printFolio = <Button className="min-h-11 sm:min-h-0" variant="outline" disabled={busy} onClick={async () => {
    closeMoreMenu()
    setBusy(true)
    try {
      if (isFinal) {
        const printed = await call<InvoiceData>("kamra.api.reprint_fiscal_folio", { folio: folio.name })
        flushSync(() => setData(printed))
      } else {
        const result = await call<{ revision: number }>("kamra.ledger.record_folio_reprint", {
          folio: folio.name, document: "Interim Folio",
        })
        flushSync(() => setData({ ...data, document: { ...doc, reprint: result.revision } }))
      }
      printWithOrientation({ reportKey: "folio", width: "narrow", delayMs: 0 })
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }}>
    <Printer className="size-4" aria-hidden />
    {isFinal ? (prints > 0 ? t("Reprint invoice") : t("Print invoice")) : t("Print folio")}
  </Button>

  return (
    <div>
      <PendingRefundStatus rows={data.pending_refunds} />
      {refundBlock?.folio === name && <details className="mb-3 print:hidden">
        <summary>{t("Refund requests")}</summary>
        <div className="space-y-3">
          <CheckoutRefund folio={name} options={refundBlock} actions={refundBlock.actions} busy={busy}
            fmt={value => fmtMoney(value, money)} homeCurrency={docCurrency} receipt={() => load()}
            run={async (fn, moneyAction = true) => {
              setBusy(true)
              try {
                if (moneyAction) await runWithPin(fn, true)
                else await fn()
                load()
              } catch (e) { setError(serverError(e)) }
              finally { setBusy(false) }
            }} />
          {refundBlock.deposit && (refundBlock.deposit.due > 0 || refundBlock.deposit.pending_requests.length > 0) && (
            <CheckoutRefund folio={name} reservation={refundBlock.deposit.reservation ?? undefined} options={refundBlock.deposit}
              actions={refundBlock.deposit.actions ?? []} busy={busy}
              fmt={value => fmtMoney(value, money)} homeCurrency={docCurrency} receipt={() => load()}
              run={async (fn, moneyAction = true) => {
                setBusy(true)
                try {
                  if (moneyAction) await runWithPin(fn, true)
                  else await fn()
                  load()
                } catch (e) { setError(serverError(e)) }
                finally { setBusy(false) }
              }} />
          )}
        </div>
      </details>}
      {preArrival && <p role="status" className="mb-4 rounded-lg bg-info-subtle p-3 text-info-ink print:hidden">
        {t("No charges are posted before arrival. Print the pro forma for the stay estimate, or the deposit receipt for money received.")}
      </p>}
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2 print:hidden">
        <Link
          to="/billing"
          className="inline-flex min-h-11 items-center gap-1 text-sm text-muted-ink hover:text-ink sm:min-h-0"
        >
          <ArrowLeft className="size-4 rtl:rotate-180" aria-hidden />
          {t("Billing")}
        </Link>
        <div className="flex max-w-full flex-wrap gap-2">
          {open && displayedBalance > 0 && tenderLocale.integrations.payment_gateways.length > 0 && (
            <Button className="min-h-11 sm:min-h-0"
              variant="outline"
              disabled={busy}
              onClick={() =>
                act(async () => {
                  const r = await call<{ url: string }>(
                    "kamra.api.folio_payment_link",
                    { folio: folio.name },
                  )
                  navigator.clipboard.writeText(r.url)
                })
              }
              title={translate("Creates a payment link for the balance and copies it - send to the {v0}", { v0: String(data.stay.contact_preference === "Booker" &&
                data.stay.booked_by_name
                  ? `booker, ${data.stay.booked_by_name}${data.stay.booked_by_phone ? ` (${data.stay.booked_by_phone})` : ""}`
                  : data.stay.contact_preference === "Both" &&
                      data.stay.booked_by_name
                    ? `guest and the booker (${data.stay.booked_by_name})`
                    : "guest") })}
            >
              {t("Payment link")}
            </Button>
          )}
          {open && siblings.find((s) => s.folio_type === "Guest" && s.status === "Open")?.name === folio.name && (
            <Button className="min-h-11 sm:min-h-0"
              variant="outline"
              disabled={busy}
              title={t("A separate bill for each guest sharing the room, in their own name")}
              onClick={() =>
                act(async () => {
                  await call("kamra.api.open_guest_bills", { reservation: data.stay.reservation })
                  setPanel("share")
                })
              }
            >
              {t("Bill each guest")}
            </Button>
          )}
          {open && data.stay.reservation && (
            <Button className="min-h-11 sm:min-h-0" variant="outline" disabled={busy}
              onClick={() => setPanel(panel === "company" ? null : "company")}>
              {t("Change company")}
            </Button>
          )}
          {open &&
            data.stay.group_booking &&
            !siblings.some((s) => s.folio_type === "Group") && (
              <Button className="min-h-11 sm:min-h-0"
                variant="outline"
                disabled={busy}
                title={t("One consolidated company bill across every room of the group")}
                onClick={() =>
                  act(() =>
                    call("kamra.api.group_master_folio", {
                      group_booking: data.stay.group_booking,
                    }),
                  )
                }
              >
                {t("Group folio")}
              </Button>
            )}
          {(data.can_generate_proforma || data.can_deliver_proforma) &&
            <Button variant="outline" disabled={busy} onClick={async () => {
              const request = latestLoad.current
              setBusy(true)
              setError(null)
              try {
                let result = data.can_deliver_proforma ? await latestProforma(folio.name) : null
                if (request !== latestLoad.current) return
                if (!result && data.can_generate_proforma) {
                  await ensureUnlocked()
                  if (request !== latestLoad.current) return
                  result = await call<Proforma>("kamra.ledger.generate_proforma", { folio: folio.name })
                }
                if (request !== latestLoad.current) return
                if (result) setProforma(result)
                else setError(t("Nothing to show."))
              } catch (e) {
                if (request === latestLoad.current) setError(serverError(e))
              } finally {
                setBusy(false)
              }
            }}>{t("View proforma")}</Button>}
          {data.can_generate_proforma &&
          <Button className="min-h-11 sm:min-h-0" variant={preArrival ? "primary" : "outline"} disabled={busy} onClick={() =>
              act(async () => {
                const result = await call<Proforma>("kamra.ledger.generate_proforma", { folio: folio.name })
                const print = await call<{ revision: number }>("kamra.ledger.record_folio_reprint", {
                  folio: folio.name, document: "Proforma", internal_number: result.proforma,
                })
                flushSync(() => setProforma({ ...result, revision: print.revision }))
                try {
                  printWithOrientation({ reportKey: "folio", width: "narrow", delayMs: 0 })
                } catch (error) {
                  setProforma(null)
                  throw error
                }
              })
            }>
            {preArrival ? t("Pro forma (stay estimate)") : t("Proforma")}
          </Button>}
          {!open && invoiced && (folio.sales_invoice
            ? canCreditInvoice && data.bridge_credit_and_rebill !== false
            : canCreditInvoice || (folio.folio_type !== "Account" && roles.includes("Front Desk"))) ? (
            <Button className="min-h-11 sm:min-h-0"
              variant="outline"
              disabled={busy}
              data-testid="open-credit-rebill-btn"
              onClick={() => setShowCreditRebill(true)}
            >
              {t("Credit & Rebill")}
            </Button>
          ) : null}
          {!preArrival && printFolio}
          {isFinal && invoice && <BillingActions key={folio.name} folio={folio.name} documents={[invoice]} />}
          {open && stay.reservation && <details ref={moreMenuRef} className="relative">
            <summary className="cursor-pointer rounded-lg border border-control px-3 py-1.5 text-sm">{t("More")}</summary>
            <div
              className="absolute end-0 top-full z-30 mt-1 flex flex-col gap-1 whitespace-nowrap rounded-lg border border-line bg-surface p-1.5 shadow-lg"
              onClick={(e) => {
                if ((e.target as HTMLElement | null)?.closest("button, a")) closeMoreMenu()
              }}
            >
              {preArrival && printFolio}
              <Button className="min-h-11 sm:min-h-0" variant="outline" disabled={busy} id={ADVANCE_BILL_ACTION}
                title={t("Post future room & tax ahead of night audit")}
                onClick={advanceBill}>
                {t("Advance bill")}
              </Button>
            </div>
          </details>}
          {open &&
            displayedBalance === 0 &&
            folio.charges.length > 0 && (
              <Button className="min-h-11 sm:min-h-0"
                variant="outline"
                disabled={busy}
                title={translate("Interim invoice: freeze this paid folio and keep the stay running on a fresh one - for long stays settled every few days")}
                onClick={() =>
                  act(async () => {
                    const r = await call<{ new_folio: string }>(
                      "kamra.api.part_settle_folio",
                      withPin({ folio: folio.name }),
                    )
                    navigate(`/billing/${encodeURIComponent(r.new_folio)}`)
                  })
                }
              >
                {t("Settle & continue stay")}
              </Button>
            )}
          {open && (
            <div className="flex max-w-64 flex-col items-start gap-1">
              <Button className="min-h-11 sm:min-h-0"
                disabled={busy || !!closeHint}
                aria-describedby={closeHint ? "folio-close-hint" : undefined}
                onClick={() =>
                  act(() => call("kamra.api.close_folio", withPin({ folio: folio.name })))
                }
              >
                {t("Close & generate invoice")}
              </Button>
              {closeHint && <small id="folio-close-hint" className="text-muted-ink">{closeHint}</small>}
            </div>
          )}
        </div>
      </div>

      {windowTabs.length > 0 && (
        <FolioWindowTabs
          currentFolio={folio.name}
          paymentModes={tenderLocale.payment_modes}
          property={folioProperty}
          windows={windowTabs}
          currency={home}
          money={money}
          reservation={stay.reservation}
          groupBooking={groupBookingId}
          stayCompany={stay.company}
          windowCap={windowOverview?.window_cap ?? 8}
          canAddWindow={windowOverview ? windowOverview.can_add_window : windowTabs.length < 8}
          busy={busy}
          onDeleteEmpty={removeFolio}
          onOpenRouting={() => setShowRouting(true)}
          onWindowChanged={(targetFolio) => {
            if (targetFolio && targetFolio !== folio.name) {
              navigate(`/billing/${encodeURIComponent(targetFolio)}`)
            } else {
              load()
            }
          }}
          act={act}
        />
      )}

      <RoutingInstructionDrawer
        open={showRouting}
        onClose={() => setShowRouting(false)}
        property={folioProperty}
        currency={home}
        money={money}
        reservation={stay.reservation}
        groupBooking={groupBookingId}
        onChanged={load}
      />

      {transferPayment && open && !invoiced && (
        <ReceiptTransferDialog
          property={folioProperty}
          folio={folio.name}
          currency={home}
          money={money}
          payment={transferPayment}
          maxAmount={remainingTransferable(transferPayment)}
          siblings={windowTabs}
          targets={openTransferTargets}
          onClose={() => setTransferPayment(null)}
          onDone={() => {
            setTransferPayment(null)
            load()
          }}
        />
      )}

      {showCreditRebill && !open && invoiced && (
        <CreditRebillDialog
          property={folioProperty}
          folio={folio}
          currency={home}
          money={money}
          fiscalScheme={data.fiscal?.scheme || (data.fiscal?.efris_enrolled || data.fiscal?.state === "fiscalised" ? "efris" : null)}
          allowFull={folio.folio_type !== "Account"}
          allowPartial={canCreditInvoice}
          credited={data.credited ?? 0}
          onClose={() => setShowCreditRebill(false)}
          onDone={() => {
            setShowCreditRebill(false)
            load()
          }}
        />
      )}

      {showAdvanceBill && open && stay.reservation && (
        <AdvanceBillDialog
          reservation={stay.reservation}
          property={folioProperty}
          money={money}
          onClose={() => setShowAdvanceBill(false)}
          onPosted={() => {
            setShowAdvanceBill(false)
            load()
          }}
        />
      )}

      {unusedPlan && stay.reservation && (() => {
        const unusedBlocked = unusedPlan.blocked.length > 0
        const unusedNeedsSup = !unusedBlocked && Boolean(unusedPlan.requires?.supervisor)
        const unusedNeedsPin = !unusedBlocked && Boolean(unusedPlan.requires?.cashier_pin && !pinStatus?.unlocked)
        const unusedSupReady =
          !unusedNeedsSup ||
          (Boolean(unusedSupervisor) && Boolean(unusedSupervisorPin.trim()) && Boolean(unusedReason.trim()))
        const unusedPinReady = !unusedNeedsPin || Boolean(unusedCashierPin.trim())
        const bannerTitle =
          unusedPlan.nights.length === 1
            ? t("The night of {date} is billed but is outside this stay ({from}–{to}).", {
                date: formatDate(unusedPlan.nights[0].date),
                from: formatDate(stay.check_in),
                to: formatDate(stay.check_out),
              })
            : t("Billed nights outside this stay ({from}–{to}): {dates}", {
                from: formatDate(stay.check_in),
                to: formatDate(stay.check_out),
                dates: unusedPlan.nights.map((n) => formatDate(n.date)).join(", "),
              })

        const creditUnused = async () => {
          if (!stay.reservation || unusedBlocked) return
          const supPin = unusedSupervisorPin.trim()
          const cashPin = unusedCashierPin.trim()
          setUnusedSupervisorPin("")
          setUnusedCashierPin("")
          setBusy(true)
          setError(null)
          setUnusedStaleMessage(null)
          try {
            if (unusedPlan.requires?.cashier_pin && !cashPin) {
              await ensureUnlocked()
            }
            await reverseUnusedNights(stay.reservation, {
              dry_run: 0,
              confirm_reversal: unusedPlan.token,
              ...(unusedReason.trim() ? { reason: unusedReason.trim() } : {}),
              ...(cashPin ? { pin: cashPin } : {}),
              ...(unusedNeedsSup
                ? { supervisor_user: unusedSupervisor, supervisor_pin: supPin }
                : {}),
            })
            setUnusedReason("")
            load()
          } catch (e) {
            if (stayWindowRefusalCode(e) === "KMR-STAY-001") {
              setUnusedStaleMessage(t("The bill changed. Check the credit again before you confirm."))
              setUnusedRefresh((n) => n + 1)
            } else {
              setError(serverError(e))
            }
          } finally {
            setUnusedSupervisorPin("")
            setUnusedCashierPin("")
            setBusy(false)
          }
        }

        return (
          <div
            data-testid="orphan-nights-banner"
            aria-live="polite"
            className="mb-4 space-y-3 rounded-xl border border-warning-line-strong bg-warning-subtle p-4 text-sm text-warning-ink print:hidden"
          >
            <p className="flex items-start gap-2 font-semibold">
              <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
              <span>{bannerTitle}</span>
            </p>
            {unusedStaleMessage && (
              <p role="alert" className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-xs text-danger-ink">
                {unusedStaleMessage}
              </p>
            )}
            <BilledNightsPreview plan={unusedPlan} money={money} context="folio" />
            {unusedNeedsSup && (
              <div className="space-y-2">
                <label className="block">
                  <span className="mb-1 block text-xs text-secondary-ink">{t("Reason for reversal")}</span>
                  <input
                    aria-label={t("Reason for reversal")}
                    placeholder={t("Reason (required)")}
                    value={unusedReason}
                    onChange={(e) => setUnusedReason(e.target.value)}
                    className={`${inputCls} min-h-11 w-full sm:min-h-9`}
                  />
                </label>
                <SupervisorSignOff
                  approverLabel={t("Finance or Hotel Admin")}
                  reason={t("Audited nights require Finance or Hotel Admin sign-off.")}
                  supervisors={unusedSupervisors}
                  supervisor={unusedSupervisor}
                  pin={unusedSupervisorPin}
                  onSupervisor={setUnusedSupervisor}
                  onPin={setUnusedSupervisorPin}
                />
              </div>
            )}
            {unusedNeedsPin && (
              <label className="block">
                <span className="mb-1 block text-xs text-secondary-ink">{t("Cashier PIN")}</span>
                <input
                  type="password"
                  inputMode="numeric"
                  autoComplete="off"
                  aria-label={t("Cashier PIN")}
                  placeholder={t("Cashier PIN")}
                  value={unusedCashierPin}
                  onChange={(e) => setUnusedCashierPin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                  className={`${inputCls} min-h-11 w-32 sm:min-h-9`}
                />
              </label>
            )}
            {!unusedBlocked && (
              <Button
                className="min-h-11 sm:min-h-9"
                disabled={busy || !unusedSupReady || !unusedPinReady}
                onClick={() => void creditUnused()}
              >
                {t("Credit unused nights")}
              </Button>
            )}
          </div>
        )
      })()}

      {stay.reservation && (
        <div className="mb-4 print:hidden">
          <PackageAllowancesCard key={stay.reservation} reservation={stay.reservation} roles={roles} />
          <LinkedRecords doctype="Reservation" name={stay.reservation}
            refreshKey={`${acceptedInvoiceLoadSeq ?? 0}:${folio.balance}:${folio.grand_total}:${folio.payments_total}`}
            currency={docCurrency} currencySymbol={docSymbol} numberLocale={docLocale} />
        </div>
      )}

      {pinStatus?.required ? (
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-canvas px-4 py-2 text-sm print:hidden">
          <span className="text-secondary-ink">
            {pinStatus.unlocked
              ? t("Cashier unlocked - money actions are open for {n} minutes.", { n: pinStatus.unlock_minutes ?? 15 })
              : pinStatus.must_reset || !pinStatus.has_pin
                ? t("Set your cashier PIN to post payments and settle folios.")
                : t("Cashier PIN required for money actions.")}
          </span>
          {!pinStatus.unlocked ? (
            <Button className="min-h-11 sm:min-h-0"
              variant="outline"
              disabled={busy}
              onClick={() => void ensureUnlocked().catch((e) => setError(serverError(e)))}
            >
              {pinStatus.must_reset || !pinStatus.has_pin ? t("Set PIN") : t("Unlock")}
            </Button>
          ) : null}
        </div>
      ) : null}
      {error && (
        <div className="mb-4 rounded-lg border border-danger-line bg-danger-subtle px-4 py-2 text-sm text-danger-ink print:hidden">
          {translate(error)}
        </div>
      )}
      {panel === "company" && data.stay.reservation && (
        <div className="mb-4 print:hidden">
          <ChangeCompany reservation={data.stay.reservation} current={data.stay.company}
            onCancel={() => setPanel(null)}
            onDone={() => { setPanel(null); load() }} />
        </div>
      )}
      {panel === "share" && open && (() => {
        const bills = siblings.filter((s) => s.bill_to_name && s.status === "Open" && s.name !== folio.name)
        const rows = selected.size
          ? folio.charges.filter((c) => selected.has(c.name))
          : folio.charges.filter((c) => ["Room", "Meal Plan", "Room Levy"].includes(c.charge_type) && c.amount > 0)
        const even = (100 / (bills.length + 1)).toFixed(2)
        const pct = (f: string) => shares[f] ?? even
        const total = bills.reduce((n, b) => n + Number(pct(b.name) || 0), 0)
        return (
          <div className="mb-4 space-y-2 rounded-lg border border-line bg-surface p-3 text-sm print:hidden">
            <p className="font-medium text-ink">{t("Share charges with the other guests' bills")}</p>
            {bills.length === 0 ? (
              <p className="text-muted-ink">{t("Add the other guests' names to the stay, then press Bill each guest.")}</p>
            ) : (
              <>
                <p className="text-xs text-muted-ink">
                  {selected.size
                    ? t("{n} ticked line(s) are shared.", { n: rows.length })
                    : t("{n} room line(s) are shared. Tick lines on the bill to share others.", { n: rows.length })}
                </p>
                {bills.map((b) => (
                  <label key={b.name} className="flex items-center gap-2">
                    <span className="w-40 truncate">{b.bill_to_name}</span>
                    <input className={`${inputCls} w-20`} type="number" min={0} max={100} step="any" inputMode="decimal"
                      value={pct(b.name)} onChange={(e) => setShares({ ...shares, [b.name]: e.target.value })} />
                    <span className="text-muted-ink">%</span>
                  </label>
                ))}
                <p className="text-xs text-muted-ink">
                  {t("This bill keeps {pct}%.", { pct: (100 - total).toFixed(2) })}
                </p>
                <div className="flex gap-2">
                  <Button className="min-h-11 sm:min-h-0" variant="outline" disabled={busy || !rows.length || total >= 100}
                    onClick={() =>
                      act(async () => {
                        await call(
                          "kamra.api.share_folio_charges",
                          shareFolioArgs(
                            folio.name,
                            rows.map((c) => c.name),
                            bills.map((b) => b.name),
                            shares,
                          ),
                        )
                        setSelected(new Set())
                        setShares({})
                        setPanel(null)
                      })
                    }>
                    {t("Share these charges")}
                  </Button>
                  <Button className="min-h-11 sm:min-h-0" variant="ghost" onClick={() => { setShares({}); setPanel(null) }}>{t("Cancel")}</Button>
                </div>
              </>
            )}
          </div>
        )
      })()}

      {/* printable document */}
      <Card className="print:border-0 print:shadow-none">
        <CardContent className="py-6">
          <div className="mb-4 flex items-center justify-center gap-3">
            <span
              className={
                "rounded-full px-3 py-1 text-[11px] font-semibold uppercase tracking-[0.18em] " +
                (doc?.is_final
                  ? "bg-inverse text-on-inverse"
                  : "border border-dashed border-amber-400 bg-warning-subtle text-warning-ink")
              }
            >
              {translate(doc?.title) ?? (isFinal ? t("Invoice") : t("Provisional Bill"))}
              {doc?.title_local && (
                <>
                  <span aria-hidden className="mx-2 opacity-50">·</span>
                  <span dir="rtl" lang="ar" className="normal-case tracking-normal">
                    {doc.title_local}
                  </span>
                </>
              )}
            </span>
          </div>
          <div className="mb-6 flex flex-wrap items-start justify-between gap-4 border-b border-line pb-5">
            <DocumentLetterhead property={property} />
            <div className="text-end">
              <p className="font-mono text-lg font-semibold">
                {doc?.number ?? folio.invoice_number ?? folio.name}
              </p>
              {data.fiscal &&
                folio.sales_invoice &&
                data.fiscal.sales_invoice === folio.sales_invoice &&
                data.fiscal.state === "fiscalised" &&
                data.fiscal.fdn && (
                  <p className="font-mono text-xs font-medium text-success-ink">
                    {t("FDN {fdn}", { fdn: data.fiscal.fdn })}
                  </p>
                )}
              <p className="text-sm text-muted-ink">
                {doc?.date ?? ""}
              </p>
              {property.place_of_supply && (
                <p className="mt-1 text-xs text-muted-ink">
                  {t("Place of supply")}: {property.place_of_supply}
                </p>
              )}
              {doc?.is_final && <DocumentLegend revision={prints} isVoid={doc.is_void} />}
              {!doc?.is_final && doc?.is_void && <Badge tone="rose">{t("VOID")}</Badge>}
              {data.fiscal ? (
                <FiscalDocument fiscal={data.fiscal} verifiedInvoice={folio.sales_invoice ?? null} internalNumber={doc?.internal_number} />
              ) : !doc?.is_final && (
                <p className="mt-1 max-w-52 text-xs text-warning-ink">
                  {t("Not a tax invoice yet - the number is issued when the folio is settled.")}
                </p>
              )}
              <div className="mt-1 flex flex-wrap justify-end gap-1.5">
                {data.fiscal &&
                  data.fiscal.state === "not_efris" &&
                  !data.fiscal.efris_enrolled && (
                    <Badge tone="zinc">{t("Not fiscal")}</Badge>
                  )}
                <Badge tone={open ? "amber" : "green"}>{t(folio.status)}</Badge>
              </div>
            </div>
          </div>

          {data.bill_to && (
            <div className="mb-4 rounded-lg bg-canvas px-4 py-2.5 text-sm">
              <span className="text-muted-ink">{t("Bill to")}: </span>
              <span className="font-medium">{data.bill_to.name}</span>
              {data.bill_to.gstin && (
                <span className="text-muted-ink">{" · "}{translate(property.tax_id_label ?? "Tax ID")}{" "}{data.bill_to.gstin}</span>
              )}
              {data.bill_to.gstin && loc.integrations.verify_tax_id && (
                <VerifyTaxId taxId={data.bill_to.gstin} name={data.bill_to.name} symbol={docSymbol} />
              )}
            </div>
          )}
          <AgreedTermsNote stay={stay} home={docCurrency} taxName={property.tax_label || taxLabel()} />
          <StayRateNote stay={stay} home={docCurrency} reference={stay.reference_currency} />
          <ReferenceCurrencyNote reference={stay.reference_currency} />
          <dl className="mb-6 grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
            <Fact label={t("Guest")}>
              <span className="font-medium">
                {data.guest?.name ?? folio.guest_name}
              </span>
              {stay.company && (
                <span className="text-muted-ink"> · {stay.company}</span>
              )}
            </Fact>
            {stay.reservation && (<>
            <Fact label={t("Room")}>
              {roomLabel(stay)}
              {stay.room_type && (
                <span className="text-muted-ink">
                  {" "}
                  · {stay.room_type_name || propertyLabel(stay.room_type)}
                </span>
              )}
            </Fact>
            <Fact label={t("Stay")}>
              {stay.check_in} → {stay.check_out} · {stay.nights === 1 ? t("{n} night", { n: stay.nights }) : t("{n} nights", { n: stay.nights })}
            </Fact>
            <Fact label={t("Pax / plan")}>
              {stay.pax || stay.adults || "-"}
              {stay.children ? ` (${stay.adults}+${stay.children})` : ""}
              {stay.meal_plan && (
                <span className="text-muted-ink">
                  {" "}
                  · {stay.meal_plan_name || propertyLabel(stay.meal_plan)}
                </span>
              )}
            </Fact>
            {(stay.arrival || stay.departure) && (
              <Fact label={t("In / out")}>
                {(stay.arrival ?? "").slice(0, 16).replace("T", " ") || "-"}
                {" → "}
                {(stay.departure ?? "").slice(0, 16).replace("T", " ") || "-"}
              </Fact>
            )}
            </>)}
            {data.guest?.guest_id && (
              <Fact label={t("Nationality")}>
                <EditableNationality
                  guestId={data.guest.guest_id}
                  value={data.guest.nationality}
                  onSaved={(nationality) =>
                    setData((d) =>
                      d
                        ? {
                            ...d,
                            guest: { ...d.guest, nationality },
                          }
                        : d,
                    )
                  }
                />
              </Fact>
            )}
            {data.guest?.address && (
              <Fact label={t("Address")}>{data.guest.address}</Fact>
            )}
          </dl>

          {(() => {
            const targets = siblings
              .filter((s) => s.status === "Open" && s.name !== folio.name)
              .map((s) => ({ ...s, balance: windowBalance(s) }))
            const editable = open
            const activePkgMode: "Inclusive" | "Separate Add-on" =
              data.package_display_mode === "Separate Add-on" ? "Separate Add-on" : "Inclusive"
            const setPackageDisplayMode = async (mode: "Inclusive" | "Separate Add-on") => {
              if (!stay.reservation || displayModeBusy || mode === activePkgMode) return
              setDisplayModeBusy(true)
              setError(null)
              try {
                await call("kamra.packages.set_reservation_package_display_mode", {
                  reservation: stay.reservation,
                  display_mode: mode,
                })
                setSelected(new Set())
                setExpandedBundles(new Set())
                load()
              } catch (e) {
                setError(serverError(e))
              } finally {
                setDisplayModeBusy(false)
              }
            }
            const chargeByName = new Map(folio.charges.map((c) => [c.name, c]))
            const displayLines: CommercialLine[] = data.commercial_lines ?? folio.charges.map((c) => {
              const ln = lineByRow.get(c.name)
              return {
                row: c.name,
                posting_date: c.posting_date,
                stay_date: c.stay_date ?? ln?.stay_date ?? null,
                charge_type: c.charge_type,
                description: c.description,
                qty: ln?.qty ?? c.qty ?? 1,
                rate: ln?.rate ?? c.rate ?? c.amount,
                amount: ln ? ln.amount : c.amount,
                gst_rate: ln ? ln.gst_rate : c.gst_rate,
                gst_amount: ln ? ln.gst_amount : c.gst_amount,
                total: ln ? ln.total : c.total,
                service_code: ln?.service_code ?? null,
                transaction_code: c.transaction_code ?? ln?.transaction_code ?? null,
                idempotency_key: c.idempotency_key ?? ln?.idempotency_key ?? null,
                reversal_of: c.reversal_of ?? ln?.reversal_of ?? null,
                split_of: c.split_of ?? ln?.split_of ?? null,
                is_outlet_transfer: ln?.is_outlet_transfer,
                bundled: false,
                bundle_key: ln?.bundle_key ?? null,
                bundle_rows: ln?.bundle_rows ?? [c.name],
                package_included_child: ln?.package_included_child ?? false,
                included_elements: [],
                breakdown: [],
              }
            })
            return (
              <>
                {data.has_inclusive_packages && stay.reservation && canRequestCorrection && (
                  <div className="mb-3 flex flex-wrap items-center justify-end gap-2 print:hidden">
                    <span className="text-xs text-muted-ink">{t("Package breakdown")}:</span>
                    <div
                      role="group"
                      aria-label={t("Package breakdown")}
                      className="inline-flex rounded-lg border border-control bg-canvas p-0.5 text-xs"
                    >
                      <button
                        type="button"
                        data-package-display-mode="Inclusive"
                        aria-pressed={activePkgMode === "Inclusive"}
                        disabled={displayModeBusy}
                        onClick={() => void setPackageDisplayMode("Inclusive")}
                        className={
                          "rounded-md px-2.5 py-1 transition-colors disabled:opacity-50 " +
                          (activePkgMode === "Inclusive"
                            ? "bg-surface font-medium text-ink shadow-xs"
                            : "text-muted-ink hover:text-ink")
                        }
                      >
                        {t("Inclusive")}
                      </button>
                      <button
                        type="button"
                        data-package-display-mode="Separate Add-on"
                        aria-pressed={activePkgMode === "Separate Add-on"}
                        disabled={displayModeBusy}
                        onClick={() => void setPackageDisplayMode("Separate Add-on")}
                        className={
                          "rounded-md px-2.5 py-1 transition-colors disabled:opacity-50 " +
                          (activePkgMode === "Separate Add-on"
                            ? "bg-surface font-medium text-ink shadow-xs"
                            : "text-muted-ink hover:text-ink")
                        }
                      >
                        {t("Itemized")}
                      </button>
                    </div>
                  </div>
                )}
                {open && selected.size > 0 && (() => {
                  const sel = folio.charges.filter((c) => selected.has(c.name))
                  const selTotal = sel.reduce((s, c) => s + (c.total || 0), 0)
                  const one = sel.length === 1 ? sel[0] : null
                  const oneLine = one ? lineByRow.get(one.name) : null
                  const rowQty = Number(oneLine?.qty ?? one?.qty ?? 1)
                  const hasBundleRow = sel.some((c) => {
                    const ln = lineByRow.get(c.name)
                    const idem = c.idempotency_key ?? ln?.idempotency_key ?? ""
                    return (ln?.bundle_rows?.length ?? 1) > 1 || Boolean(ln?.package_included_child) || idem.startsWith("pkg:")
                  })
                  const canSplit =
                    !!one && !hasBundleRow && !one.source_ref && one.charge_type !== "Meal Plan" && (one.amount || 0) > 0
                  const canQtySplit = canSplit && rowQty > 1
                  const activeMode = splitMode === "qty" && canQtySplit ? "qty" : "auto"

                  const v = partVal.trim()
                  const isPct = v.endsWith("%")
                  const num = Number(v.replace("%", ""))
                  const autoPartOk =
                    canSplit && !!v && num > 0 &&
                    (isPct ? num < 100 : num < (one!.amount || 0))
                  const autoPartBad = canSplit && !!v && !autoPartOk

                  const qTrim = qtyVal.trim()
                  const qtyNum = Number(qTrim)
                  const qtyOk =
                    activeMode === "qty" &&
                    !!qTrim &&
                    Number.isInteger(qtyNum) &&
                    qtyNum >= 1 &&
                    qtyNum < rowQty
                  const qtyBad = activeMode === "qty" && !qtyOk

                  const partOk = activeMode === "qty" ? qtyOk : autoPartOk
                  const partBad = activeMode === "qty" ? qtyBad : autoPartBad

                  const movedTotal = !partOk
                    ? selTotal
                    : activeMode === "qty"
                      ? roundMoney(((one!.total || 0) * qtyNum) / rowQty, home)
                      : isPct
                        ? roundMoney(((one!.total || 0) * num) / 100, home)
                        : roundMoney(num * (1 + (one!.gst_rate || 0) / 100), home)
                  const keptTotal = partOk && one ? roundMoney((one.total || 0) - movedTotal, home) : 0

                  const resetSelection = () => {
                    setSelected(new Set())
                    setPartVal("")
                    setQtyVal("1")
                    setSplitMode("auto")
                    setMoveRoomTarget("")
                    setMoveRoomReason("")
                  }

                  const moveTo = (to: string) =>
                    act(async () => {
                      if (one && activeMode === "qty" && qtyOk) {
                        await call("kamra.api.split_folio_charge", {
                          from_folio: folio.name,
                          charge_row: one.name,
                          to_folio: to,
                          qty: qtyNum,
                        })
                      } else if (one && activeMode === "auto" && autoPartOk) {
                        await call("kamra.api.split_folio_charge", {
                          from_folio: folio.name,
                          charge_row: one.name,
                          to_folio: to,
                          percent: isPct ? num : null,
                          amount: isPct ? null : num,
                        })
                      } else {
                        await call("kamra.api.transfer_folio_charges", {
                          from_folio: folio.name,
                          charge_rows: [...selected],
                          to_folio: to,
                        })
                      }
                      resetSelection()
                    })

                  const moveToNew = (type: "Extra" | "Company") =>
                    act(async () => {
                      const r = await call<{ folio: string }>(
                        "kamra.api.split_folio",
                        { reservation: data.stay.reservation, folio_type: type },
                      )
                      if (one && activeMode === "qty" && qtyOk) {
                        await call("kamra.api.split_folio_charge", {
                          from_folio: folio.name,
                          charge_row: one.name,
                          to_folio: r.folio,
                          qty: qtyNum,
                        })
                      } else if (one && activeMode === "auto" && autoPartOk) {
                        await call("kamra.api.split_folio_charge", {
                          from_folio: folio.name,
                          charge_row: one.name,
                          to_folio: r.folio,
                          percent: isPct ? num : null,
                          amount: isPct ? null : num,
                        })
                      } else {
                        await call("kamra.api.transfer_folio_charges", {
                          from_folio: folio.name,
                          charge_rows: [...selected],
                          to_folio: r.folio,
                        })
                      }
                      resetSelection()
                    })

                  const moveToRoom = () =>
                    act(async () => {
                      await call("kamra.api.transfer_folio_charges", {
                        from_folio: folio.name,
                        charge_rows: [...selected],
                        to_reservation: moveRoomTarget,
                        reason: moveRoomReason.trim(),
                      })
                      resetSelection()
                    })

                  return (
                    <div className="mb-3 rounded-xl border border-accent-line bg-accent-subtle/40 p-3 text-sm print:hidden">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium">
                          {t("{n} line{s} · {cur}{amount} selected", {
                            n: sel.length,
                            s: sel.length > 1 ? "s" : "",
                            cur: docSymbol,
                            amount: fmt(selTotal),
                          })}
                        </span>
                        {canSplit ? (
                          <span className="inline-flex flex-wrap items-center gap-1.5 text-xs text-secondary-ink">
                            <span>· {t("move only")}</span>
                            <span className="inline-flex overflow-hidden rounded-md border border-line bg-surface">
                              <button
                                type="button"
                                data-testid="split-mode-auto"
                                onClick={() => setSplitMode("auto")}
                                className={
                                  "px-2 py-1 text-xs " +
                                  (activeMode === "auto"
                                    ? "bg-accent-fill font-medium text-on-solid"
                                    : "text-secondary-ink hover:bg-canvas")
                                }
                              >
                                {t("% / Amount")}
                              </button>
                              {canQtySplit && (
                                <button
                                  type="button"
                                  data-testid="split-mode-qty"
                                  onClick={() => setSplitMode("qty")}
                                  className={
                                    "px-2 py-1 text-xs " +
                                    (activeMode === "qty"
                                      ? "bg-accent-fill font-medium text-on-solid"
                                      : "text-secondary-ink hover:bg-canvas")
                                  }
                                >
                                  {t("By Qty")}
                                </button>
                              )}
                            </span>
                            {activeMode === "qty" ? (
                              <>
                                <input
                                  className="w-20 rounded-md border border-control bg-surface px-2 py-1 text-xs"
                                  type="number"
                                  min={1}
                                  max={Math.max(1, Math.floor(rowQty) - 1)}
                                  step={1}
                                  inputMode="numeric"
                                  aria-label={t("Quantity to split")}
                                  value={qtyVal}
                                  onChange={(e) => setQtyVal(e.target.value)}
                                />
                                <span className="text-muted-ink">
                                  {t("of {total} units", { total: rowQty })}
                                </span>
                              </>
                            ) : (
                              <>
                                <input
                                  className="w-24 rounded-md border border-control bg-surface px-2 py-1 text-xs"
                                  aria-label={t("Part to move (percent, or {cur} before {tax})", { cur: docSymbol, tax: docTaxLabel })}
                                  placeholder={t("30% or 1500")}
                                  value={partVal}
                                  onChange={(e) => setPartVal(e.target.value)}
                                />
                                <span className="text-muted-ink">
                                  ({docSymbol} = {t("before {tax}", { tax: docTaxLabel })})
                                </span>
                              </>
                            )}
                          </span>
                        ) : one ? (
                          <span className="text-xs text-muted-ink">
                            · {t("Moves whole (cannot be split)")}
                          </span>
                        ) : null}
                        <button
                          className="ms-auto text-xs text-muted-ink hover:text-secondary-ink"
                          onClick={resetSelection}
                        >
                          {t("Clear")}
                        </button>
                      </div>
                      {partOk && one && (
                        <p className="mt-1.5 text-xs text-accent-ink">
                          {t("Preview: Kept {kept} · Moved {moved}", {
                            kept: `${docSymbol}${fmt(keptTotal)}`,
                            moved: `${docSymbol}${fmt(movedTotal)}`,
                          })}
                        </p>
                      )}
                      {partBad && (
                        <p className="mt-1.5 text-xs text-danger-text">
                          {activeMode === "qty"
                            ? t("Enter a whole quantity from 1 to {max}.", { max: Math.max(1, Math.floor(rowQty) - 1) })
                            : t("Enter 1-99%, or a {cur} amount under the line's {cur}{amount} (before {tax}).", {
                                cur: docSymbol,
                                amount: fmt(one!.amount),
                                tax: docTaxLabel,
                              })}
                        </p>
                      )}
                      <div className="mt-2 flex flex-wrap items-center gap-1.5">
                        <span className="text-xs text-muted-ink">
                          {t("Send {cur}{amount} to", { cur: docSymbol, amount: fmt(movedTotal) })}
                        </span>
                        {targets.map((s) => (
                          <button
                            key={s.name}
                            className="min-h-11 rounded-lg border border-line bg-surface px-2.5 py-1.5 text-xs hover:border-accent-control disabled:opacity-50"
                            disabled={busy || partBad}
                            onClick={() => moveTo(s.name)}
                          >
                            {s.window_no ? (
                              <span className="me-1 font-mono text-[11px] text-muted-ink">
                                {windowBadge(s)}
                              </span>
                            ) : null}
                            <span className="font-medium">
                              {folioLabel(siblings, s, t)}
                            </span>
                            <span
                              className={
                                s.balance > 0
                                  ? "ms-1.5 text-warning-text"
                                  : "ms-1.5 text-muted-ink"
                              }
                            >
                              {s.balance < 0
                                ? t("credit {amount}", { amount: `\u2066${fmtMoney(Math.abs(s.balance), money)}\u2069` })
                                : t("owes {cur}{amount}", { cur: "", amount: `\u2066${fmtMoney(s.balance, money)}\u2069` })}
                            </span>
                          </button>
                        ))}
                        <button
                          className="min-h-11 rounded-lg border border-dashed border-control bg-surface px-2.5 py-1.5 text-xs text-secondary-ink hover:border-accent-control disabled:opacity-50"
                          disabled={busy || partBad}
                          onClick={() => moveToNew("Company")}
                        >
                          {t("+ New Company folio")}
                        </button>
                        <button
                          className="min-h-11 rounded-lg border border-dashed border-control bg-surface px-2.5 py-1.5 text-xs text-secondary-ink hover:border-accent-control disabled:opacity-50"
                          disabled={busy || partBad}
                          onClick={() => moveToNew("Extra")}
                        >
                          {t("+ New Extra folio")}
                        </button>
                      </div>
                      {canCorrect && inHouseRooms.length > 0 && !partOk && (
                        <div className="mt-2.5 flex flex-wrap items-center gap-1.5 border-t border-accent-line/70 pt-2">
                          <span className="text-xs text-muted-ink">{t("Or transfer to another room")}:</span>
                          <select
                            aria-label={t("Destination room")}
                            className="rounded-md border border-control bg-surface px-2 py-1 text-xs"
                            value={moveRoomTarget}
                            onChange={(e) => setMoveRoomTarget(e.target.value)}
                          >
                            <option value="">{t("Select in-house room")}</option>
                            {inHouseRooms.map((rm) => (
                              <option key={rm.name} value={rm.name}>
                                {rm.room_number ? `${rm.room_number} · ` : ""}
                                {rm.guest_name || rm.name}
                              </option>
                            ))}
                          </select>
                          {moveRoomTarget && (
                            <>
                              <input
                                className="min-w-40 flex-1 rounded-md border border-control bg-surface px-2 py-1 text-xs"
                                placeholder={t("Reason (required)")}
                                value={moveRoomReason}
                                onChange={(e) => setMoveRoomReason(e.target.value)}
                              />
                              <button
                                type="button"
                                className="rounded-lg border border-accent-control bg-accent-fill px-2.5 py-1 text-xs font-medium text-on-solid disabled:opacity-50"
                                disabled={busy || !moveRoomReason.trim()}
                                onClick={moveToRoom}
                              >
                                {t("Move to room")}
                              </button>
                            </>
                          )}
                        </div>
                      )}
                    </div>
                  )
                })()}
                <ResponsiveList className="mb-5 w-full text-sm">
                  <thead>
                    <tr className="border-b border-line text-start text-xs font-medium uppercase tracking-wider text-muted-ink">
                      {open && (
                        <th className="w-6 py-2 pe-2 print:hidden" aria-label={t("Select")} />
                      )}
                      <th className="py-2 pe-3">{t("Date")}</th>
                      <th className="py-2 pe-3">{t("Item")}</th>
                      {hasServiceCode && (
                        <th className="hidden py-2 pe-3 print:table-cell">
                          {doc?.service_code_label ?? t("SAC")}
                        </th>
                      )}
                      <th className="py-2 pe-3 text-end">{t("Amount {cur}", { cur: docSymbol })}</th>
                      {showLineTax && <th className="py-2 pe-3 text-end">{docTaxLabel} %</th>}
                      {showLineTax && <th className="py-2 pe-3 text-end">{docTaxLabel} {docSymbol}</th>}
                      <th className="py-2 text-end">{t("Total {cur}", { cur: docSymbol })}</th>
                      {editable && (
                        <th className="py-2 ps-3 print:hidden" aria-label={t("Actions")} />
                      )}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line-subtle">
                    {(() => {
                      const orphanRowNames = new Set(
                        (unusedPlan?.nights ?? [])
                          .flatMap((n) => n.lines)
                          .filter((l) => !l.redacted && l.name && (!l.folio || l.folio === folio.name))
                          .map((l) => l.name as string),
                      )
                      const openBusinessDate = data.business_date || unusedPlan?.business_date || null
                      return displayLines.map((rowLine, i) => {
                      const c = chargeByName.get(rowLine.row)
                      const bundleRows = rowLine.bundle_rows && rowLine.bundle_rows.length ? rowLine.bundle_rows : [rowLine.row]
                      const isBundled = Boolean(rowLine.bundled && rowLine.bundle_key && (rowLine.breakdown?.length ?? 0) > 1)
                      const isIncludedChild = Boolean(!isBundled && rowLine.package_included_child)
                      const isExpanded = Boolean(isBundled && rowLine.bundle_key && expandedBundles.has(rowLine.bundle_key))
                      const voided = Boolean(rowLine.reversal_of || c?.reversal_of || folio.charges.some((r) => r.reversal_of === rowLine.row))
                      const split = voided && ((rowLine.reversal_of || c?.reversal_of)
                        ? Boolean(rowLine.split_of || c?.split_of)
                        : folio.charges.some((r) => r.reversal_of === rowLine.row && !!r.split_of))
                      const isOutletTransfer = Boolean(c?.source_ref || rowLine.is_outlet_transfer)
                      const isOrphanRow = !voided && bundleRows.some((rn) => orphanRowNames.has(rn))
                      const rowStayDate = rowLine.stay_date ?? c?.stay_date ?? lineByRow.get(rowLine.row)?.stay_date ?? null
                      const auditedNightRow = !voided && bundleRows.some((rn) => {
                        const ch = chargeByName.get(rn)
                        return ch ? isAuditedNightCharge(ch, ch.stay_date ?? lineByRow.get(rn)?.stay_date ?? null, openBusinessDate) : false
                      })
                      const allBundleSelected = bundleRows.every((rn) => selected.has(rn))
                      const rateText = rowLine.gst_rate != null
                        ? `${rowLine.gst_rate}%`
                        : (rowLine.gst_rates ?? []).map((r) => `${r}%`).join(" / ")
                      return (
                      <Fragment key={rowLine.bundle_key && isBundled ? rowLine.bundle_key : (rowLine.row ?? i)}>
                        <tr
                          data-package-bundle-row={isBundled ? (rowLine.bundle_key ?? undefined) : undefined}
                          data-package-included-child={isIncludedChild ? rowLine.row : undefined}
                          className={[voided && "text-muted-ink", isOrphanRow && "bg-warning-subtle/40", split && "print:hidden"]
                            .filter(Boolean).join(" ") || undefined}
                        >
                          {open && (
                            <Popin label={t("Select")} importance="medium" className="py-2 pe-2 print:hidden">
                              {!voided && !isIncludedChild && <input
                                type="checkbox"
                                className="size-3.5 accent-focus"
                                aria-label={t("Select charge")}
                                checked={allBundleSelected}
                                onChange={(e) =>
                                  setSelected((prev) => {
                                    const next = new Set(prev)
                                    for (const rn of bundleRows) {
                                      if (e.target.checked) next.add(rn)
                                      else next.delete(rn)
                                    }
                                    return next
                                  })
                                }
                              />}
                            </Popin>
                          )}
                          <Popin
                            label={t("Date")}
                            importance="medium"
                            className="py-2 pe-3 text-muted-ink"
                            title={rowStayDate && rowStayDate !== rowLine.posting_date
                              ? t("Night of {stay} · posted {posted}", {
                                  stay: formatDate(rowStayDate),
                                  posted: formatDate(rowLine.posting_date),
                                })
                              : undefined}
                          >
                            {rowStayDate && rowStayDate !== rowLine.posting_date
                              ? formatDate(rowStayDate)
                              : formatDate(rowLine.posting_date)}
                          </Popin>
                          <Popin label={t("Item")} importance="high" className="py-2 pe-3">
                            <span className="font-medium">{translate(rowLine.charge_type === "Allowance" ? "Discount" : rowLine.charge_type)}</span>
                            {rowLine.description && (
                              <span className="text-muted-ink"> - {rowLine.description === "Early Check-In Fee" ? translate("Early Check-In Fee") : rowLine.description}</span>
                            )}
                            {isBundled && rowLine.included_elements && rowLine.included_elements.length > 0 && (
                              <span className="ms-1.5 inline-flex items-center rounded-full border border-line bg-canvas px-2 py-0.5 text-xs font-medium text-secondary-ink">
                                {t("Includes {items}", { items: rowLine.included_elements.join(", ") })}
                              </span>
                            )}
                            {isBundled && rowLine.bundle_key && (
                              <button
                                type="button"
                                data-package-breakdown-toggle={rowLine.bundle_key}
                                aria-expanded={isExpanded}
                                aria-label={isExpanded ? t("Hide package breakdown") : t("Show package breakdown")}
                                title={isExpanded ? t("Hide package breakdown") : t("Show package breakdown")}
                                className="ms-1 inline-flex items-center rounded px-1 py-0.5 align-middle text-xs text-muted-ink hover:bg-subtle hover:text-ink print:hidden"
                                onClick={() =>
                                  setExpandedBundles((prev) => {
                                    const next = new Set(prev)
                                    if (rowLine.bundle_key) {
                                      if (next.has(rowLine.bundle_key)) next.delete(rowLine.bundle_key)
                                      else next.add(rowLine.bundle_key)
                                    }
                                    return next
                                  })
                                }
                              >
                                {isExpanded ? <ChevronDown className="size-3.5" aria-hidden /> : <ChevronRight className="size-3.5" aria-hidden />}
                              </button>
                            )}
                            {isOrphanRow && (
                              <span
                                data-orphan-night="true"
                                className="ms-1 inline-flex items-center gap-1 rounded bg-warning-subtle px-1.5 py-0.5 text-xs font-medium text-warning-ink"
                              >
                                <TriangleAlert className="size-3" aria-hidden />
                                {t("Billed outside the stay")}
                              </span>
                            )}
                            {voided && (
                              <span className="ms-1 rounded bg-subtle px-1 text-xs text-muted-ink">
                                {split ? t("status|Split") : t("Voided")}
                              </span>
                            )}
                            {c?.allowance_serial && (
                              <Link to={`/allowance-voucher/${encodeURIComponent(c.allowance_serial)}`}
                                className="ms-1 font-mono text-xs text-accent-ink hover:underline print:text-muted-ink print:no-underline"
                                title={t("Print voucher")}>
                                {c.allowance_serial}
                              </Link>
                            )}
                          </Popin>
                          {hasServiceCode && (
                            <td className="hidden py-2 pe-3 font-mono text-xs text-muted-ink print:table-cell">
                              {rowLine.service_code ?? lineByRow.get(rowLine.row)?.service_code ?? ""}
                            </td>
                          )}
                          <Popin label={t("Amount")} importance="medium" className="py-2 pe-3 text-end">{fmt(rowLine.amount)}</Popin>
                          {showLineTax && <Popin label={`${docTaxLabel} %`} importance="medium" className="py-2 pe-3 text-end">{rateText}</Popin>}
                          {showLineTax && <Popin label={docTaxLabel} importance="medium" className="py-2 pe-3 text-end">{fmt(rowLine.gst_amount)}</Popin>}
                          <Popin label={t("Total")} importance="medium" className="py-2 text-end font-medium">{fmt(rowLine.total)}</Popin>
                          {editable && (
                            <Popin label={t("Actions")} importance="medium" className="relative whitespace-nowrap py-2 ps-3 text-end print:hidden">
                              {isOutletTransfer && !voided && (
                                <span className="mb-1 ms-auto block max-w-44 whitespace-normal text-xs text-muted-ink">
                                  {t("Void at outlet POS or post allowance")}
                                </span>
                              )}
                              {isIncludedChild ? (
                                <span className="text-xs text-muted-ink">{t("Included in room rate")}</span>
                              ) : (
                                <ChargeActions
                                  folio={folio.name}
                                  row={rowLine.row}
                                  property={folioProperty}
                                  businessDate={openBusinessDate}
                                  auditedNight={auditedNightRow}
                                  act={act}
                                  correct={canRequestCorrection && rowLine.charge_type !== "Allowance" && !voided && !isOutletTransfer}
                                  onMove={open && !voided && !allBundleSelected
                                    ? () => setSelected((prev) => {
                                        const next = new Set(prev)
                                        for (const rn of bundleRows) next.add(rn)
                                        return next
                                      })
                                    : null}
                                />
                              )}
                            </Popin>
                          )}
                        </tr>
                        {isExpanded && (rowLine.breakdown ?? []).map((part, pIdx) => (
                          <tr
                            key={`${rowLine.bundle_key}-${part.row || pIdx}`}
                            data-package-breakdown-row="true"
                            className="bg-canvas/70 text-xs text-muted-ink print:hidden"
                          >
                            {open && <td className="py-1.5 pe-2" />}
                            <td className="py-1.5 pe-3 font-mono text-[11px]">{part.transaction_code ?? ""}</td>
                            <td className="py-1.5 pe-3 ps-4">
                              <span className="font-medium text-secondary-ink">{translate(part.charge_type)}</span>
                              {part.description && <span> - {part.description}</span>}
                            </td>
                            {hasServiceCode && <td className="hidden py-1.5 pe-3 print:table-cell" />}
                            <td className="py-1.5 pe-3 text-end tabular-nums">{fmt(part.amount)}</td>
                            {showLineTax && <td className="py-1.5 pe-3 text-end tabular-nums">{part.gst_rate ?? 0}%</td>}
                            {showLineTax && <td className="py-1.5 pe-3 text-end tabular-nums">{fmt(part.gst_amount)}</td>}
                            <td className="py-1.5 text-end tabular-nums font-medium">{fmt(part.total)}</td>
                            {editable && <td className="py-1.5 ps-3" />}
                          </tr>
                        ))}
                      </Fragment>
                      )
                    })})()}
                  </tbody>
                </ResponsiveList>
              </>
            )
          })()}

          {(() => {
            const summaryHeads = data.commercial_summary_by_head ?? data.summary_by_head
            if ((summaryHeads?.length ?? 0) <= 1) return null
            return (
              <div className="mb-6 break-inside-avoid rounded-xl bg-canvas px-4 py-3">
                <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-ink">
                  {t("Summary")}
                </h3>
                <table className="w-full text-sm">
                  <tbody>
                    {summaryHeads.map((h) => (
                      <tr key={h.head}>
                        <td className="py-1">
                          {translate(h.head)}
                          <span className="ms-1.5 text-xs text-muted-ink">
                            {t("{n} line{s}", { n: h.lines, s: h.lines === 1 ? "" : "s" })}
                          </span>
                        </td>
                        <td className="py-1 text-end text-muted-ink">
                          {amount(h.amount)}
                        </td>
                        {showLineTax && (
                          <td className="py-1 text-end text-muted-ink">
                            + {amount(h.tax)} {docTaxLabel.toLowerCase()}
                          </td>
                        )}
                        <td className="py-1 text-end font-medium">
                          {amount(h.total)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          })()}

          <div className="mb-6 grid gap-6 sm:grid-cols-2">
            {taxed ? <div>
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-ink">
                {t("{tax} summary", { tax: docTaxLabel })}
              </h3>
              {taxUnavailable ? (
                <p className="text-sm text-secondary-ink">
                  {(data.tax_source === "accounting_deferred" && doc?.accounting_tax_note) || t("Tax as per the accounting invoice")}
                </p>
              ) : (
                <table className="w-full text-sm">
                  <tbody className="divide-y divide-line-subtle">
                    {(taxRows.length ? taxRows : gst_summary.map((g) => ({
                      rate: g.rate, taxable: g.taxable, total_tax: g.total_tax,
                      parts: [
                        { label: "CGST", rate: g.rate / 2, amount: g.cgst },
                        { label: "SGST", rate: g.rate / 2, amount: g.sgst },
                      ],
                    }))).map((r, idx) => (
                      <tr key={`${r.rate}-${idx}`}>
                        <td className="py-1.5 pe-3">{r.rate === 0 && Number(r.total_tax) !== 0 ? "—" : `${r.rate}%`}</td>
                        <td className="py-1.5 pe-3 text-end text-muted-ink">
                          {t("taxable {cur}{amount}", { cur: docSymbol, amount: fmt(r.taxable) })}
                        </td>
                        <td className="py-1.5 text-end">
                          {r.parts
                            .map((x) => x.rate === 0
                              ? `${x.label} ${docSymbol}${fmt(x.amount)}`
                              : `${x.label} @ ${x.rate}% ${docSymbol}${fmt(x.amount)}`)
                            .join(" · ")}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div> : <div />}
            <div className="space-y-1.5 text-sm sm:text-end">
              <p className="text-muted-ink">
                {t("Charges")}: <span className="text-ink">{amount(folio.charges_total)}</span>
              </p>
              {Boolean(data.outlet_transfers_vat_included) && Number(data.outlet_transfers_total || 0) !== 0 && (
                <p className="text-xs text-muted-ink">
                  {t("Outlet transfers (VAT included per outlet tax invoice)")}:{" "}
                  <span className="text-ink">{amount(data.outlet_transfers_total ?? 0)}</span>
                </p>
              )}
              {showLineTax && (
                <p className="text-muted-ink">
                  {docTaxLabel}: <span className="text-ink">{amount(folio.tax_total)}</span>
                </p>
              )}
              <p className="text-lg font-semibold">
                {t("Grand total")}: {amount(folio.grand_total)}
              </p>
              {isFinal && invoice && <section>
                {!!invoice.advances?.length && <>
                  <h3>{t("Less: advance deposits applied")}</h3>
                  {invoice.advances.map((advance, index) => <p key={advance.payment_entry + index}>
                    {advance.payment_entry} · {amount(advance.allocated_amount)}
                  </p>)}
                </>}
                {chargedCompany
                  ? <p>{t("Charged to {company} account", {company: chargedCompany})}</p>
                  : invoice.outstanding != null && <p>{t("Balance due")}: {amount(invoice.outstanding)}</p>}
              </section>}
              {data.credit_status || data.credit_notes?.length ? (
                <div className="space-y-1">
                  {data.credit_status && (
                    <Badge tone={data.credit_status === "Credited" ? "green" : "amber"}>
                      {data.credit_status === "Credited" ? t("Credited") : t("Partially credited")}
                    </Badge>
                  )}
                  <p>{t("Credited amount")}: {amount(data.credited_amount ?? 0)}</p>
                  {Boolean(data.credit_notes?.length) && (
                    <p>{t("Credit notes")}: {data.credit_notes?.map((number, i) => (
                      <span key={number}>{i > 0 && ", "}<bdi className="font-mono">{number}</bdi>
                        <BillingActions folio={folio.name} mode="credit" documents={billing?.credit_notes?.filter(d => d.name === number) ?? []} /></span>
                    ))}</p>
                  )}
                </div>
              ) : (data.credited ?? 0) > 0 && (
                <p className="text-sm font-medium text-danger-text">
                  {t("Credited")}: −{amount(data.credited)}
                </p>
              )}
              {doc?.amount_in_words && (
                <p className="text-xs italic text-muted-ink">
                  {doc.amount_in_words}
                </p>
              )}
              {otherRates.length > 0 && (
                <label className="flex items-center justify-end gap-2 text-xs text-muted-ink print:hidden">
                  {t("Show in")}
                  <select className="rounded border border-line px-1.5 py-0.5"
                    value={displayCurrency} onChange={(e) => setShowIn(e.target.value)}>
                    <option value="">{stay.reference_currency ? t("Contract currency ({currency})", { currency: stay.reference_currency.currency }) : t("Hotel currency only")}</option>
                    {otherRates.map((r) => <option key={r.currency} value={r.currency}>{t("{currency} at today's settlement rate", { currency: r.currency })}</option>)}
                  </select>
                </label>
              )}
              {shown && shown.currency === displayCurrency && (
                <p className="text-xs text-secondary-ink">
                  {t(shown.balance < 0 ? "Approx. {cur} {total} (advance {cur} {balance}) at {rate}, rate of {date}. Tax invoice amounts are in {home}."
                    : "Approx. {cur} {total} (balance {cur} {balance}) at {rate}, rate of {date}. Tax invoice amounts are in {home}.", {
                    cur: shown.currency,
                    total: fmtAmount(shown.grand_total, shown.currency),
                    balance: fmtAmount(Math.abs(shown.balance), shown.currency),
                    rate: shown.rate, date: shown.rate_date, home: shown.home_currency,
                  })}
                </p>
              )}
              {data.statutory && (
                <div className="flex items-center justify-end gap-3 pt-2">
                  <div className="text-end text-[10px] leading-tight text-muted-ink">
                    <p>{translate("ZATCA · ICV ")}{data.statutory.icv}</p>
                    <p className="font-mono">{data.statutory.uuid}</p>
                  </div>
                  <img
                    src={data.statutory.qr_image}
                    alt={t("E-invoice QR code")}
                    className="size-28 shrink-0"
                  />
                </div>
              )}
              <p className="text-muted-ink">
                {t("Paid")}: {amount(folio.payments_total)} ·{" "}
                {displayedBalance < 0 ? t("Advance") : t("Balance")}:{" "}
                <span
                  className={
                    displayedBalance > 0
                      ? "font-medium text-warning-text"
                      : "font-medium text-success-text"
                  }
                >
                  {amount(Math.abs(displayedBalance))}
                </span>
              </p>
            </div>
          </div>

          {folio.payments.length > 0 && (
            <div className="text-sm">
              <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-muted-ink">
                {t("Payments")}
              </h3>
              <ul className="divide-y divide-line-subtle">
                {folio.payments.map((p) => {
                  const details = display[p.name]
                  const kind = details?.display_kind ?? (p.payment_kind === "Advance" ? "Deposit" : p.payment_kind)
                  const canTransferRow =
                    open &&
                    !invoiced &&
                    Number(p.amount) > 0 &&
                    (!p.payment_kind || p.payment_kind === "Payment" || p.payment_kind === "Advance") &&
                    !p.transferred_from &&
                    !p.transferred_to &&
                    !p.reversal_of &&
                    !p.refund_of &&
                    !Number(p.fx_amount) &&
                    openTransferTargets.length > 0 &&
                    remainingTransferable(p) > 0
                  return (
                    <li key={p.name} className="flex flex-wrap items-center justify-between gap-2 py-1.5">
                      <span>
                        {formatDate(p.posting_date)} · {translate(details?.mode_label || p.mode)}
                        {kind && kind !== "Payment" && (
                          <span className={"ms-1.5 rounded px-1.5 py-0.5 text-[10px] font-semibold " +
                            (kind === "Refund" ? "bg-danger-subtle text-danger-text"
                              : kind === "Security Deposit" ? "bg-violet-subtle text-violet-ink"
                                : "bg-info-subtle text-info-ink")}>
                            {t(kind)}
                          </span>
                        )}
                        {p.transferred_to && (
                          <span className="ms-1.5 rounded bg-warning-subtle px-1.5 py-0.5 text-[10px] font-semibold text-warning-ink">
                            {t("Transferred out")}
                          </span>
                        )}
                        {p.transferred_from && (
                          <span className="ms-1.5 rounded bg-success-subtle px-1.5 py-0.5 text-[10px] font-semibold text-success-ink">
                            {t("Transferred in")}
                          </span>
                        )}
                        {details?.reference && (
                          <span className="text-muted-ink"> · {details.reference}</span>
                        )}
                        {!!Number(p.fx_amount) && (
                          <span className="text-muted-ink"> · {currencyText(p.currency!, Number(p.fx_amount), loc.locale)} @ {formatFxRate(Number(p.exchange_rate), loc.locale)}{p.exchange_rate_date && ` · ${formatDate(p.exchange_rate_date)}`}</span>
                        )}
                      </span>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className={Number(p.amount) < 0 ? "font-medium text-danger-text" : ""}>
                          <span dir="ltr" className="inline-block tabular-nums">{docCurrency} {fmt(p.amount)}</span>
                        </span>
                        {p.mode !== "Company Credit" && <Link className="text-accent-ink underline print:hidden" to={`/receipt/${encodeURIComponent(folio.name)}/${encodeURIComponent(p.name)}`}>{t("Receipt")}</Link>}
                        {canTransferRow && (
                          <button
                            type="button"
                            data-testid={`transfer-payment-${p.name}`}
                            className="inline-flex min-h-11 items-center gap-1 rounded-md border border-line px-2 py-1 text-xs text-secondary-ink hover:border-accent-control hover:text-ink print:hidden"
                            onClick={() => setTransferPayment(p)}
                          >
                            <ArrowRightLeft className="size-3" aria-hidden />
                            {t("Transfer")}
                          </button>
                        )}
                        {canRequestCorrection && <RowCorrection folio={folio.name} row={p.name}
                          home={home} currency={Number(p.fx_amount) > 0 ? p.currency || home : home}
                          localeReady={!!tenderLocale.currency && tenderLocale.currency === home}
                          cashFxPostingMode={tenderLocale.cash_fx_posting_mode}
                          tenderTypes={tenderLocale.payment_tender_types ?? {}}
                          modes={availableTenders.filter(({ mode }) => mode !== p.mode && tenderTypeOf(tenderLocale, mode) !== "Payment Link"
                            && !(Number(p.fx_amount) > 0 && mode === "Cash" && tenderLocale.cash_fx_posting_mode === p.mode))} act={act} />}
                      </div>
                    </li>
                  )
                })}
              </ul>
            </div>
          )}

          {isFinal && (
            <div className="mt-8 flex flex-wrap items-end justify-between gap-4 border-t border-line pt-4 text-xs text-muted-ink">
              <p className="max-w-md">
                {doc?.footer
                  ? t(doc.footer)
                  : t("This is a computer-generated invoice.")}
                {property.gstin && property.tax_note
                  ? ` ${t(property.tax_note)}`
                  : ""}
                {doc?.invoice_footer && (
                  <span className="mt-2 block whitespace-pre-line">
                    {doc.invoice_footer}
                  </span>
                )}
              </p>
              <div className="text-center">
                <div className="mb-1 h-8 w-40 border-b border-control" />
                {t("For {name}", { name: property.legal_name || property.name })}
                <br />
                {t("Authorised signatory")}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {open && (
        <div className="mt-4 grid gap-4 md:grid-cols-2 print:hidden">
          <Card>
            <CardHeader>
              <CardTitle>{t("Post a charge")}</CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap items-end gap-2">
              <select
                className={inputCls}
                aria-label={t("Charge type")}
                value={charge.charge_type}
                onChange={(e) =>
                  setCharge({ ...charge, charge_type: e.target.value })
                }
              >
                {CHARGE_TYPES.map((ct) => (
                  <option key={ct} value={ct}>{t(ct)}</option>
                ))}
              </select>
              <select
                className={inputCls}
                aria-label={t("Transaction Code")}
                value={charge.transaction_code}
                onChange={(e) => {
                  const tcCode = e.target.value
                  const match = effectiveCodes.find((c) => c.code === tcCode)
                  setCharge({
                    ...charge,
                    transaction_code: tcCode,
                    charge_type: match?.charge_type && CHARGE_TYPES.includes(match.charge_type)
                      ? match.charge_type
                      : charge.charge_type,
                  })
                }}
              >
                <option value="">{t("Default code")}</option>
                {effectiveCodes.map((tc) => (
                  <option key={tc.code} value={tc.code}>
                    {tc.code} · {translate(tc.description)}
                  </option>
                ))}
              </select>
              <input
                className={`${inputCls} min-w-36 flex-1`}
                placeholder={t("Description")}
                value={charge.description}
                onChange={(e) =>
                  setCharge({ ...charge, description: e.target.value })
                }
              />
              <input
                className={`${inputCls} w-28`}
                type="number"
                step="any"
                inputMode={moneyDigits(docCurrency, money.decimals ?? undefined) === 0 ? "numeric" : "decimal"}
                placeholder={translate(`${docSymbol}`)}
                value={charge.amount}
                onChange={(e) => setCharge({ ...charge, amount: e.target.value })}
              />
              {noTax ? null : fixedRate !== null ? (
                <span
                  className="rounded-lg border border-line bg-canvas px-3 py-1.5 text-sm text-secondary-ink"
                  title={t("Food & beverage is taxed at the property's F&B rate.")}
                >
                  {t("{tax} {rate}%", { tax: docTaxLabel, rate: fixedRate })}
                  <span className="ms-1 text-xs text-muted-ink">{t("(F&B rate)")}</span>
                </span>
              ) : (
                <select
                  className={inputCls}
                  aria-label={t("{tax} rate", { tax: docTaxLabel })}
                  value={charge.gst_rate}
                  onChange={(e) => {
                    taxPicked.current = true
                    setCharge({ ...charge, gst_rate: e.target.value })
                  }}
                >
                  {rates.map((n) => String(n)).map((r) => (
                    <option key={r} value={r}>
                      {t("{tax} {rate}%", { tax: docTaxLabel, rate: r })}
                    </option>
                  ))}
                </select>
              )}
              <Button className="min-h-11 sm:min-h-0"
                disabled={busy || !charge.amount}
                onClick={() =>
                  act(() =>
                    call("kamra.api.add_folio_charge", {
                      folio: folio.name,
                      charge_type: charge.charge_type,
                      description: charge.description,
                      amount: Number(charge.amount),
                      gst_rate: fixedRate !== null && rates.includes(fixedRate)
                        ? fixedRate
                        : Number(charge.gst_rate),
                      ...(charge.transaction_code ? { transaction_code: charge.transaction_code } : {}),
                    }),
                  )
                }
              >
                {t("Post")}
              </Button>
              <FolioDiscount folio={folio.name} adjustCodes={adjustCodes} act={act}
                currency={docCurrency} currencySymbol={docSymbol} numberLocale={docLocale}
                onAdvanceBill={stay?.reservation ? advanceBill : undefined}
                refreshKey={data}
                onResult={({ notice }) => {
                  setAllowanceNote(notice)
                  setAllowanceKey((k) => k + 1)
                }} />
              <div className="mt-1 w-full border-t border-line-subtle pt-3">
                <div className="mb-2 text-xs font-medium uppercase tracking-wider text-muted-ink">
                  {t("Allowance")} · {t("Reduce the bill")}
                </div>
                <div aria-live="polite" aria-label={t("Credit balance preview")} className="mb-3 space-y-1 text-sm">
                  <p>{t("Balance now")} {amount(creditNow)} · {balanceStatus(creditNow)}</p>
                  <p>{t("Balance after")} {creditAfter == null ? "…" : <>{amount(creditAfter)} · {balanceStatus(creditAfter)}</>}
                    {createsCredit && <span className="ms-2 rounded bg-warning-soft px-2 text-warning-ink">
                      {creditNow < 0 ? t("increases credit") : t("creates credit")}
                    </span>}
                  </p>
                  {validCredit && (beforeArrival || stay.status === "Checked In") && <Button type="button" variant="outline"
                    onClick={() => {
                      setPayment({ mode: availableTenders.find(item => item.currencies.includes(home))?.mode || "",
                        currency: home, reference: "", kind: "Advance", amount: allowance.amount })
                      document.getElementById("folio-payment-kind")?.focus()
                    }}>{t("Record an advance payment")}</Button>}
                  {currentCredit?.error && <p role="alert" className="text-danger-ink">{currentCredit.error}</p>}
                  {createsCredit && <p className="rounded border border-warning-ink p-2 text-warning-ink">
                    {t("This would leave the hotel owing the guest {after}. A credit reduces what the guest owes. To give money back, a supervisor approves this credit and you then refund it.",
                      { after: fmtMoney(Math.abs(creditAfter), money) })}
                  </p>}
                </div>
                <div className="flex flex-wrap items-end gap-2">
                  <label className="flex flex-col gap-1 text-sm">
                    {t("Credit amount")}
                    <input
                      aria-label={t("Credit amount")}
                      min="0"
                      className={`${inputCls} w-28`}
                      type="number"
                      step="any"
                      inputMode={moneyDigits(docCurrency, money.decimals ?? undefined) === 0 ? "numeric" : "decimal"}
                      placeholder={translate(`${docSymbol}`)}
                      value={allowance.amount}
                      onChange={(e) =>
                        setAllowance({ ...allowance, amount: e.target.value })
                      }
                    />
                  </label>
                  {!noTax && (
                  <select
                    className={inputCls}
                    value={allowance.gst_rate}
                    onChange={(e) =>
                      setAllowance({ ...allowance, gst_rate: e.target.value })
                    }
                  >
                    {rates.map((n) => String(n)).map((r) => (
                      <option key={r} value={r}>
                        {t("{tax} {rate}%", { tax: docTaxLabel, rate: r })}
                      </option>
                    ))}
                  </select>
                  )}
                  <label className="flex flex-col gap-1 text-sm">{t("Department")}
                    <select className={inputCls} value={allowance.department}
                      onChange={event => setAllowance({ ...allowance, department: event.target.value })}>
                      <option value="">{t("Other")}</option>
                      {["Room", "F&B", "Spa", "Laundry", "Minibar", "Experience"].map(group =>
                        <option key={group} value={group}>{t(group)}</option>)}
                    </select>
                  </label>
                  {adjustCodes.length > 0 && (
                    <select
                      className={inputCls}
                      aria-label={t("Allowance reason")}
                      value={allowance.reason_code}
                      onChange={(e) => setAllowance({ ...allowance, reason_code: e.target.value })}
                    >
                      <option value="">{t("Reason…")}</option>
                      {adjustCodes.map((c) => (
                        <option key={c.name} value={c.name}>{translate(c.description)}</option>
                      ))}
                    </select>
                  )}
                  <input
                    className={`${inputCls} min-w-40 flex-1`}
                    placeholder={allowance.reason_code ? t("Details (optional)") : t("Reason (required)")}
                    value={allowance.reason}
                    onChange={(e) =>
                      setAllowance({ ...allowance, reason: e.target.value })
                    }
                  />
                  {allowancePin !== null && (
                    <input
                      className={`${inputCls} w-24`}
                      type="password" inputMode="numeric" autoComplete="off" autoFocus
                      value={allowancePin}
                      onChange={(e) => setAllowancePin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                      placeholder={t("Your PIN")} aria-label={t("Your PIN")}
                    />
                  )}
                  <Button className="min-h-11 sm:min-h-0"
                    variant="outline"
                    disabled={busy || !validCredit || creditAfter == null || !(allowance.reason.trim() || allowance.reason_code)
                      || allowancePin === ""}
                    onClick={() =>
                      act(async () => {
                        const r = await call<BillingSubmission>("kamra.api.post_allowance", withPin({
                          folio: folio.name,
                          amount: creditAmount,
                          idempotency_key: creditSubmission,
                          reason: [allowance.department, allowance.reason.trim()].filter(Boolean).join(" · "),
                          gst_rate: Number(allowance.gst_rate),
                          reason_code: allowance.reason_code || undefined,
                          pin: allowancePin || undefined,
                        })).catch((e) => {
                          if (serverError(e).includes("SUPERVISOR_PIN_REQUIRED")) {
                            setAllowancePin("")
                            return null
                          }
                          throw e
                        })
                        if (!r) return
                        const outcome = billingOutcome(r)
                        if (!outcome.rejectedOnly) {
                          setAllowancePin(null)
                          setAllowance({ amount: "", department: "", reason: "", gst_rate: "0", reason_code: "" })
                        }
                        setAllowanceNote(outcome.notice)
                        setAllowanceKey((k) => k + 1)
                      })
                    }
                  >
                    {createsCredit ? t("Send for approval") : t("Post credit")}
                  </Button>
                </div>
                {allowancePin !== null && (
                  <p className="mt-2 text-xs text-secondary-ink">{t("Your PIN signs this allowance, like the paper voucher.")}</p>
                )}
                {allowanceNote && <p role="status" className="mt-2 text-xs text-warning-ink">{allowanceNote}</p>}
                <div className="mt-2">
                  <AllowanceRequests property={folio.property ?? getCurrentProperty()} folio={folio.name}
                    currency={docCurrency} currencySymbol={docSymbol} numberLocale={docLocale}
                    refreshKey={allowanceKey} onChanged={load} />
                </div>
              </div>
              {correctionReservation && correctionPreview && correctionPreview.nights.length > 0 && folio.status !== "Closed" && (
                <div className="mt-1 w-full border-t border-line-subtle pt-3">
                  <div className="mb-1 text-xs font-medium uppercase tracking-wider text-muted-ink">
                    {t("Correct charged nights")}
                  </div>
                  <p className="mb-2 text-xs text-muted-ink">
                    {t("Each night is reversed and posted again at the current rate, dated today.")}
                  </p>
                  <ul className="mb-2 space-y-0.5 text-xs text-secondary-ink">
                    {correctionPreview.nights.map((n) => (
                      <li key={n.date}>
                        {t("Night of {date}: {from} to {to}", {
                          date: n.date, from: fmt(n.charged), to: fmt(n.new),
                        })}
                      </li>
                    ))}
                  </ul>
                  <div className="flex flex-wrap items-end gap-2">
                    <input
                      className={`${inputCls} min-w-40 flex-1`}
                      placeholder={t("Reason (required)")}
                      value={correction.reason}
                      onChange={(e) => setCorrection({ ...correction, reason: e.target.value })}
                    />
                    {correctionRequiresPin && (
                      <input
                        className={`${inputCls} w-28`}
                        type="password"
                        inputMode="numeric"
                        autoComplete="off"
                        placeholder={t("Your PIN")}
                        value={correction.pin}
                        onChange={(e) => setCorrection({ ...correction, pin: e.target.value })}
                      />
                    )}
                    <Button className="min-h-11 sm:min-h-0"
                      variant="outline"
                      disabled={busy || !correction.reason.trim() || (correctionRequiresPin && !correction.pin.trim())}
                      onClick={() =>
                        act(async () => {
                          await call("kamra.api.correct_charged_nights", {
                            reservation: correctionReservation,
                            reason: correction.reason.trim(),
                            ...(correctionRequiresPin ? { pin: correction.pin.trim() } : {}),
                          })
                          setCorrection({ reason: "", pin: "" })
                        })
                      }
                    >
                      {t("Correct")}
                    </Button>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex-wrap gap-3">
              <CardTitle>{t("Record a payment")}</CardTitle>
              <dl className="flex flex-wrap gap-6">
                <div><dt className="text-sm">{t("Posted balance")}</dt>
                  <dd className={displayedBalance < 0 ? "font-semibold text-success-ink" : "font-semibold"}>
                    {displayedBalance < 0 && t("Credit")} {amount(Math.abs(displayedBalance))}
                  </dd></div>
                {position?.estimated_balance_due != null && <div><dt className="text-sm">{t("Estimated stay balance")}</dt>
                  <dd className={position.credit > 0 ? "font-semibold text-success-ink" : position.estimated_balance_due > 0 ? "font-semibold text-warning-ink" : "font-semibold"}>
                    {position.credit > 0 && t("Credit on stay")} {amount(Math.max(0, position.credit || position.estimated_balance_due))}
                  </dd></div>}
              </dl>
              {stay.status === "Checked In" && position && (position.unposted_nights == null
                ? position.total_cost_of_stay > position.posted_charges : position.unposted_nights > 0) &&
                <p role="status" className="rounded-lg bg-info-subtle p-3 text-info-ink">{t("Night charges post at the night audit. Money taken now stays on the folio as a credit until then.")}</p>}
              {receipt?.folio === folio.name && <a className="text-accent-ink underline print:hidden" href={receipt.href}>{t("Print receipt")}</a>}
            </CardHeader>
            <CardContent className="flex flex-wrap items-end gap-2">
              <div id="folio-payment-kind" tabIndex={-1} role="group" aria-label={t("Payment kind")} className="flex gap-2">
                {[beforeArrival ? "Advance" : "Payment", ...(stay.status === "Checked In" ? ["Advance"] : []), "Security Deposit"].map(kind => (
                  <button type="button" key={kind} aria-pressed={payment.kind === kind} disabled={foreign && kind === "Security Deposit"}
                    className="rounded-full border px-3 py-1 aria-pressed:bg-accent-subtle disabled:opacity-50"
                    onClick={() => setPayment({ ...payment, kind })}>
                    {kind === "Advance" ? (beforeArrival ? t("Deposit") : t("Advance payment")) : kind === "Security Deposit" ? t("Security deposit") : t("Payment")}
                  </button>
                ))}
              </div>
              <TenderPicker home={home} chosen={tender} modes={paymentTenders} rates={settlementRates} rateDetails={fxRates}
                onChange={(choice) => setPayment({
                  ...payment, ...choice,
                  amount: choice.currency === tender.currency && payment.amount !== fillFor(tender) ? payment.amount : fillFor(choice),
                })} />
              <TenderInput currency={tender.currency} decimals={decimals[tender.currency]} value={payment.amount}
                fullLabel={showStayFill ? t("Full stay") : undefined}
                full={fullTender}
                onFull={() => {
                  setFillStay(showStayFill)
                  setPayment({ ...payment, amount: fullTender })
                }}
                onChange={amount => setPayment({ ...payment, amount })} />
              {showStayFill && <button type="button" className="rounded-full border px-2 py-1 text-xs disabled:opacity-50"
                disabled={!postedTender}
                onClick={() => {
                  setFillStay(false)
                  setPayment({ ...payment, amount: postedTender })
                }}>
                {t("Posted balance")}
              </button>}
              <input
                aria-label={t("Reference")} required={needsReference} aria-invalid={missingReference} aria-describedby={missingReference ? "payment-reference-error" : undefined}
                className={`${inputCls} flex-1 aria-invalid:border-danger-text`}
                placeholder={needsReference ? t("Reference") : t("Reference (optional)")}
                value={payment.reference}
                onChange={(e) =>
                  setPayment({ ...payment, reference: e.target.value })
                }
              />
              <SplitReason {...split} className={inputCls} />
              {homePayment && fullBalance > 0 && tendered > 0 && <dl aria-live="polite">
                <SettlementBalance currency={home} decimals={decimals[home]} amount={tendered} balance={fullBalance} cash={homeCash} />
              </dl>}
              {missingReference && <span id="payment-reference-error" className="text-sm text-danger-text">{t("Enter the transaction reference")}</span>}
              {foreign && <SettlementPreview result={quote} decimals={decimals} amount={Number(payment.amount)} balance={fullBalance} />}
              <Button className="min-h-11 sm:min-h-0"
                disabled={busy || split.missing || missingReference || !paymentReady || !(Number(payment.amount) > 0) || (foreign && !quote?.quote)}
                onClick={() => {
                  let pending: Window | null = null
                  void act(async () => {
                    if (!paymentReady) throw new Error(t("Choose an available payment method and currency."))
                    if (foreign && !quote?.quote) throw new Error(quote?.error || t("Wait for the settlement preview."))
                    pending = prepare()
                    await call("kamra.api.add_folio_payment", withPin({
                      folio: folio.name,
                      mode: tender.mode,
                      kind: payment.kind,
                      amount: paymentAmount,
                      reference: payment.reference.trim() || undefined, ...split.args(payment.reference),
                      currency: tender.currency, quote_id: quote?.quote?.quote_id,
                      idempotency_key: paymentKey,
                    }))
                    setPaymentKey(newIdempotencyKey())
                    // the next payment has its own reference; the reloaded folio fills what is still due
                    setPayment(p => ({ ...p, amount: "", reference: "" }))
                    split.clear()
                    await posted(folio.name, paymentKey, pending)
                  }, message => { pending?.close(); setError(message) })
                }}
              >
                {t("Record")}
              </Button>
              {stay.status === "Checked In" && stay.reservation && (folio.folio_type || "Guest") === "Guest" &&
                roles.some(role => role === "Finance" || role === "Hotel Admin") &&
                <PriorSystemAdvance key={folio.name} folio={folio.name} property={folioProperty} reservation={stay.reservation} onPosted={load} />}
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  )
}
