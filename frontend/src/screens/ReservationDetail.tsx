import PackageAllowancesCard from "../components/PackageAllowancesCard"
import { PendingRefundStatus } from "../components/PendingRefundStatus"
import { formatDateTime, roomNumberFromKey } from "../lib/utils"
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Link, useNavigate } from "react-router-dom"
import { useRealtime } from "../lib/realtime"
import { AddedNightsPreview, AgreedTermsNote, StayRateNote } from "../components/ContractTariff"
import {
  BedDouble,
  CalendarDays,
  CheckCircle2,
  Clock,
  CreditCard,
  Fingerprint,
  FileText,
  LogIn,
  LogOut,
  ShieldCheck,
  Star,
  TriangleAlert,
  User,
  UserX,
} from "lucide-react"

import {
  acceptBookingRequest,
  amendStay,
  amendStayPreview,
  call,
  clearChannelReview,
  declineBookingRequest,
  idDocumentImage,
  promoteWaitlist,
  reservationDetail,
  setLateArrival,
  stayWindowRefusalCode,
  verifyPrecheckin,
  type RepricePreview,
  type ReservationDetail as Detail,
} from "../lib/api"
import { IdDocumentField } from "../components/IdDocumentField"
import { serverError, updateResource, type Row } from "../lib/resource"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import CancelPanel from "../components/CancelPanel"
import NoShowDialog from "../components/NoShowDialog"
import ReinstatePanel from "../components/ReinstatePanel"
import RevocationWarnings, { type RevocationWarning } from "../components/RevocationWarnings"
import ReverseCheckInPanel from "../components/ReverseCheckInPanel"
import LinkedRecords from "../components/LinkedRecords"
import DepositPanel from "../components/DepositPanel"
import SecurityDepositPanel from "../components/SecurityDepositPanel"
import RoomChangeDialog from "../components/RoomChangeDialog"
import CheckOutDialog from "../components/CheckOutDialog"
import CheckInDialog from "../components/CheckInDialog"
import AgreedRatePanel from "../components/AgreedRatePanel"
import ChangesLog from "../components/ChangesLog"
import SupervisorSignOff, { SignOffReasons } from "../components/SupervisorSignOff"
import BilledNightsPreview from "../components/BilledNightsPreview"
import { useCashierAuth } from "../lib/cashierAuth"
import { supervisorArgs } from "../lib/reservationDiscount"
import { useAuth } from "../lib/auth"
import ShareReservations from "../components/ShareReservations"
import DoorKeyControls from "../components/DoorKeyControls"
import WalkReservation from "../components/WalkReservation"
import StayInstructions from "../components/StayInstructions"
import AlertBanner from "../components/AlertBanner"
import { fmtMoney, moneyDigits, moneyEps, taxLabel, useLocale } from "../lib/money"
import { formatHoldExpiryForServer, formatLocalDateTimeInput } from "../lib/quickReservation"
import { HOTKEY_EVENTS } from "../lib/hotkeys"
import { t as translate, useUILanguage } from "../lib/i18n"

const FixedChargesPanel = lazy(() => import("../components/FixedChargesPanel"))

/** Whole nights from `a` to `b` (YYYY-MM-DD). */
const nightsBetween = (a: string, b: string) =>
  Math.round((new Date(b).getTime() - new Date(a).getTime()) / 86_400_000)

const STATUS_TONE: Record<string, string> = {
  Waitlist: "bg-warning-muted text-warning-ink",
  Held: "border border-dashed border-control-strong bg-subtle text-ink",
  "Pending Payment": "bg-warning-muted text-warning-ink",
  Confirmed: "bg-info-muted text-info-ink",
  "Checked In": "bg-success-muted text-success-ink",
  "Checked Out": "bg-muted text-secondary-ink",
  Cancelled: "bg-danger-muted text-danger-ink",
  "No Show": "bg-warning-muted text-warning-ink",
}

function parseLocalDateTime(iso?: string | null): Date | null {
  if (!iso) return null
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/)
  if (!m) return null
  return new Date(
    Number(m[1]),
    Number(m[2]) - 1,
    Number(m[3]),
    Number(m[4]),
    Number(m[5]),
    Number(m[6] || 0),
  )
}

function defaultHoldExtendInput(current?: string | null, holdMinutes = 120): string {
  const parsed = parseLocalDateTime(current)
  if (parsed && parsed.getTime() > Date.now()) {
    parsed.setMinutes(parsed.getMinutes() + 60)
    return formatLocalDateTimeInput(parsed)
  }
  const next = new Date()
  next.setMinutes(next.getMinutes() + Math.max(5, Math.min(10080, holdMinutes)))
  return formatLocalDateTimeInput(next)
}

function formatHoldCountdown(iso?: string | null, nowMs = Date.now()): string {
  const exp = parseLocalDateTime(iso)
  if (!exp) return ""
  const diffMin = Math.ceil((exp.getTime() - nowMs) / 60_000)
  if (diffMin <= 0) return translate("Hold expired")
  if (diffMin < 60) return translate("Expires in {m}m", { m: diffMin })
  if (diffMin < 1440) {
    const h = Math.floor(diffMin / 60)
    const m = diffMin % 60
    return m > 0 ? translate("Expires in {h}h {m}m", { h, m }) : translate("Expires in {h}h", { h })
  }
  const days = Math.floor(diffMin / 1440)
  const h = Math.floor((diffMin % 1440) / 60)
  return h > 0 ? translate("Expires in {d}d {h}h", { d: days, h }) : translate("Expires in {d}d", { d: days })
}

function Card(props: {
  icon: React.ReactNode
  title: string
  action?: React.ReactNode
  children: React.ReactNode
}) {
  useUILanguage()
  return (
    <div className="rounded-xl border border-line bg-surface p-4">
      <div className="mb-3 flex items-center justify-between">
        <div className="flex items-center gap-2 text-sm font-semibold text-secondary-ink">
          <span className="text-muted-ink">{props.icon}</span>
          {translate(props.title)}
        </div>
        {props.action}
      </div>
      {props.children}
    </div>
  )
}

function Field(props: { label: string; value: React.ReactNode }) {
  useUILanguage()
  // min-w-0 and the wrap let a long value (a guest's email) break inside its
  // own grid column instead of running into the next one
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted-ink">{translate(props.label)}</dt>
      <dd className="mt-0.5 break-words text-sm text-ink [overflow-wrap:anywhere]">{props.value || "-"}</dd>
    </div>
  )
}

/* The guest's ID for this stay: the photo, and whether a human has checked it
   against the person. The image is fetched through a role-gated endpoint, not
   linked by its /private/files/ URL - Frappe authorises that URL through the
   Reservation's doctype permissions, which this site's Custom DocPerm rows
   deny to Front Desk. Linking it would show the GM a photo and the desk a
   broken image. */
function IdentityCard({ d, reload }: { d: Detail; reload: () => void }) {
  useUILanguage()
  const [img, setImg] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    setImg(null)
    if (!d.id_document) return
    idDocumentImage(d.name).then((r) => setImg(r.data)).catch(() => setImg(null))
  }, [d.id_document, d.name])

  const verify = async () => {
    setBusy(true)
    setErr(null)
    try {
      await verifyPrecheckin(d.name)
      reload()
    } catch (e) {
      setErr(e instanceof Error ? translate(e.message) : String(e))
    } finally {
      setBusy(false)
    }
  }

  const open = d.status === "Confirmed" || d.status === "Checked In"

  return (
    <Card
      icon={<Fingerprint className="size-4" />}
      title={translate("Identity")}
      action={
        d.warnings.id_unverified ? (
          <Button variant="outline" className="min-h-11 sm:min-h-9" disabled={busy} onClick={verify}>
            <ShieldCheck className="size-4" />{translate(" Verify identity")}</Button>
        ) : d.precheckin_verified_by ? (
          <span className="inline-flex items-center gap-1 text-xs font-medium text-success-ink">
            <ShieldCheck className="size-3.5" />{translate("Verified by ")}{d.precheckin_verified_by.split("@")[0]}
          </span>
        ) : undefined
      }
    >
      <dl className="mb-3 grid grid-cols-2 gap-3">
        <Field label={translate("Pre-check-in")} value={d.precheckin_status} />
        <Field label={translate("ID captured by")} value={d.id_document_source} />
      </dl>

      {img ? (
        <img src={img} alt={translate("Guest ID document")}
          className="max-h-56 w-auto rounded-lg border border-line" />
      ) : d.id_document ? (
        <p className="text-sm text-muted-ink">{translate("Loading the document…")}</p>
      ) : d.id_document_discarded ? (
        <p className="rounded-lg border border-line bg-canvas px-3 py-2 text-xs text-muted-ink">{translate("ID document discarded at checkout, per this property's retention policy.")}</p>
      ) : open ? (
        <div className="space-y-2">
          {/* A warning, never a gate. The guest is standing here with a
              physical card; check-in works with or without this. */}
          <div className="flex items-start gap-1.5 rounded-lg border border-warning-line-strong bg-warning-subtle px-3 py-2 text-xs font-medium text-warning-ink">
            <TriangleAlert className="mt-px size-3.5 shrink-0" />{translate("No ID document on file - capture it at the counter.")}</div>
          <IdDocumentField
            method="kamra.api.upload_id_document"
            params={{ reservation: d.name }}
            uploaded={false}
            onUploaded={reload}
            label={translate("Photograph the guest's ID")}
          />
        </div>
      ) : null}

      {err && (
        <p className="mt-2 rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-xs text-danger-ink">
          {translate(err)}
        </p>
      )}
    </Card>
  )
}

function todayLocal() {
  const d = new Date()
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, "0")
  const day = String(d.getDate()).padStart(2, "0")
  return `${y}-${m}-${day}`
}

export default function ReservationDetail({
  row,
  reload,
  onClose,
}: {
  row: Row
  reload: () => void
  onClose: () => void
}) {
  useUILanguage()
  const name = String(row.name)
  const [d, setD] = useState<Detail | null>(null)
  const loc = useLocale(d?.property ?? "")
  const fmtReservationMoney = (n: number) => fmtMoney(Number(n || 0), loc.currency ? loc : d?.property_currency)

  /** One amount, or the lowest to the highest when the nights differ. */
  const rangeOf = (values: number[], currency?: string) => {
    const fmt = (v: number) => (currency ? fmtMoney(v, currency) : fmtReservationMoney(v))
    return new Set(values).size === 1
      ? fmt(values[0])
      : `${fmt(Math.min(...values))}-${fmt(Math.max(...values))}`
  }
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [reinstated, setReinstated] = useState<string[]>([])
  const [reverseWarnings, setReverseWarnings] = useState<RevocationWarning[]>([])
  const [reverseKeys, setReverseKeys] = useState<string | null>(null)
  const [changingRoom, setChangingRoom] = useState(false)
  const [declineReason, setDeclineReason] = useState("")
  const [extendOpen, setExtendOpen] = useState(false)
  const [extendUntil, setExtendUntil] = useState("")
  const [nowTick, setNowTick] = useState(() => Date.now())
  // the roles set_agreed_rate admits (Hotel Admin and System Manager as admins)
  const { roles } = useAuth()
  const canAgreeRate = ["Front Desk", "Revenue Manager", "Hotel Admin", "System Manager"]
    .some((r) => roles.includes(r))
  // who may fix a rate over a plan that takes no discount: the server's
  // answer (actions.can_set_rate, kamra.api._can_set_rate), not a role list
  const canOverrideFixed = !!d?.actions.can_set_rate
  // booking_quotation / email_booking_quotation: Front Desk and above
  const canQuote = ["Front Desk", "Revenue Manager", "Hotel Admin", "System Manager"]
    .some((r) => roles.includes(r))
  const canClearChannelReview = ["Front Desk", "Revenue Manager", "Hotel Admin", "System Manager"]
    .some((r) => roles.includes(r))

  const refresh = useCallback(() => {
    reservationDetail(name)
      .then(setD)
      .catch((e) => setError(serverError(e)))
  }, [name])

  useEffect(() => refresh(), [refresh])

  // A payment through the gateway lands server-side (webhook → folio save →
  // "kamra_changed"); re-fetch this booking when the property changes.
  useRealtime(refresh)

  // While a payment link is out and money is still due, also poll gently
  // (the socket may be down, e.g. behind the dev proxy) and re-check when
  // the tab regains focus - the guest often pays while staff wait.
  const linkPending =
    !!d?.deposit?.link_url && (d?.deposit?.due ?? 0) > moneyEps(d?.property_currency, loc.decimals)
  useEffect(() => {
    if (!linkPending) return
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") refresh()
    }, 8000)
    const onVis = () => {
      if (document.visibilityState === "visible") refresh()
    }
    document.addEventListener("visibilitychange", onVis)
    return () => {
      clearInterval(timer)
      document.removeEventListener("visibilitychange", onVis)
    }
  }, [linkPending, refresh])

  // stay-date amend - re-seeded only when the stored dates change, so a
  // background refresh never wipes what staff are typing
  const [ci, setCi] = useState("")
  const [co, setCo] = useState("")
  const savedCi = d?.check_in_date
  const savedCo = d?.check_out_date
  const savedHoldExpiry = d?.hold_expires_on ?? null
  const isHoldStatus = d?.status === "Held" || d?.status === "Pending Payment"
  useEffect(() => {
    if (savedHoldExpiry || isHoldStatus) {
      setExtendUntil(defaultHoldExtendInput(savedHoldExpiry, d?.hold_minutes ?? 120))
    }
  }, [savedHoldExpiry, isHoldStatus, d?.hold_minutes])
  useEffect(() => {
    if (!isHoldStatus || !savedHoldExpiry) return
    const timer = setInterval(() => setNowTick(Date.now()), 30_000)
    return () => clearInterval(timer)
  }, [isHoldStatus, savedHoldExpiry])
  useEffect(() => {
    if (savedCi) setCi(savedCi)
    if (savedCo) setCo(savedCo)
  }, [savedCi, savedCo])
  // New dates re-price the stay: the server's preview is shown in the page
  // and the save sends confirm_price from it. A window.confirm() gate here
  // dropped the save silently whenever the browser suppressed the dialog.
  const [datePreview, setDatePreview] = useState<RepricePreview | null>(null)
  const [previewVersion, setPreviewVersion] = useState(0)
  const [staleBillMessage, setStaleBillMessage] = useState<string | null>(null)
  const previewReqSeq = useRef(0)
  const lastPreviewDates = useRef("")
  // a discounted stay's new dates may need a manager's sign-off, given here
  const [dateSupervisor, setDateSupervisor] = useState("")
  const [datePin, setDatePin] = useState("")
  // audited billed nights outside the new dates need Finance or Hotel Admin sign-off
  const [reversalSupervisor, setReversalSupervisor] = useState("")
  const [reversalSupervisorPin, setReversalSupervisorPin] = useState("")
  const [reversalReason, setReversalReason] = useState("")
  const [reversalCashierPin, setReversalCashierPin] = useState("")
  const { ensureUnlocked, status: cashierPinStatus } = useCashierAuth(d?.property ?? "")
  const dateGov = datePreview?.discount_governance ?? null
  const dateSignOff = supervisorArgs(dateGov, dateSupervisor, datePin)
  const dateSigned = !dateGov?.needs_supervisor || !!dateSignOff.supervisor_user
  const datesDiffer = !!savedCi && (ci !== savedCi || co !== savedCo)
  const datesValid = !!ci && !!co && ci < co
  // The stay's rate plan (OPERA Stay Details' Rate Code), changed through
  // Amend stay: from the current business date for the nights still to
  // come, the posted ones keeping their rate. A Complimentary or House Use
  // plan takes a second manager's sign-off (comp_governance).
  const savedPlan = d?.rate_plan ?? ""
  const [plan, setPlan] = useState("")
  useEffect(() => {
    setPlan(savedPlan)
  }, [savedPlan])
  const planDiffers = !!d?.rate_plans?.length && !!plan && plan !== savedPlan
  const [beneficiary, setBeneficiary] = useState("")
  const [compSupervisor, setCompSupervisor] = useState("")
  const [compPin, setCompPin] = useState("")
  const compGov = datePreview?.comp_governance ?? null
  // one manager whose roles cover both prompts signs both (OPERA's one authorizer)
  const discountCoversComp = !!dateGov?.needs_supervisor && !!dateSupervisor &&
    !!compGov?.supervisors.some((s) => s.user === dateSupervisor)
  const compAsks = !!compGov?.needs_supervisor && !discountCoversComp
  const compSigned = !compAsks || (!!compSupervisor && !!compPin.trim())
  const compSignOff = compAsks && compSupervisor && compPin.trim()
    ? { comp_supervisor_user: compSupervisor, comp_supervisor_pin: compPin.trim() } : {}
  const billedNights = datePreview?.billed_nights ?? null
  const reversalBlocked = Boolean(billedNights?.blocked?.length)
  const reversalNeedsSupervisor = Boolean(billedNights && !reversalBlocked && billedNights.requires?.supervisor)
  const reversalNeedsCashierPin = Boolean(
    billedNights && !reversalBlocked && billedNights.requires?.cashier_pin && !cashierPinStatus?.unlocked,
  )
  const reversalSupervisors = useMemo(
    () => (billedNights?.audited_supervisors ?? []).filter((s) => s.has_pin !== false),
    [billedNights],
  )
  const reversalSigned =
    !reversalNeedsSupervisor ||
    (Boolean(reversalSupervisor) && Boolean(reversalSupervisorPin.trim()) && Boolean(reversalReason.trim()))
  const reversalCashierReady = !reversalNeedsCashierPin || Boolean(reversalCashierPin.trim())

  useEffect(() => {
    if (reversalSupervisors.length === 1) {
      setReversalSupervisor((prev) => prev || reversalSupervisors[0].user)
    } else if (reversalSupervisor && !reversalSupervisors.some((s) => s.user === reversalSupervisor)) {
      setReversalSupervisor("")
    }
  }, [reversalSupervisors, reversalSupervisor])

  useEffect(() => {
    return () => {
      setDatePin("")
      setCompPin("")
      setReversalSupervisorPin("")
      setReversalCashierPin("")
    }
  }, [])

  useEffect(() => {
    const datesKey = `${name}|${ci}|${co}|${plan}`
    const datesOrSelectionChanged = lastPreviewDates.current !== datesKey
    lastPreviewDates.current = datesKey
    const seq = ++previewReqSeq.current
    setDatePreview(null)
    setDatePin("")
    setCompPin("")
    setReversalSupervisorPin("")
    setReversalCashierPin("")
    if (datesOrSelectionChanged) {
      setStaleBillMessage(null)
      setReversalReason("")
    }
    if ((!datesDiffer && !planDiffers) || !datesValid) return
    amendStayPreview(name, ci, co, planDiffers ? { rate_plan: plan } : undefined)
      .then((p) => {
        if (seq !== previewReqSeq.current) return
        setDatePreview(p)
        if (p.supervisors?.length === 1) setDateSupervisor(p.supervisors[0].user)
        if (p.comp_governance?.supervisors.length === 1) setCompSupervisor(p.comp_governance.supervisors[0].user)
      })
      .catch((e) => {
        if (seq === previewReqSeq.current) setError(serverError(e))
      })
    return () => {
      previewReqSeq.current++
    }
  }, [name, ci, co, datesDiffer, datesValid, planDiffers, plan, previewVersion])

  // editable special requests
  const [req, setReq] = useState<string>("")
  const [reqDirty, setReqDirty] = useState(false)
  const savedReq = d ? d.special_requests ?? "" : null
  useEffect(() => {
    if (savedReq !== null) {
      setReq(savedReq)
      setReqDirty(false)
    }
  }, [savedReq])
  const navigate = useNavigate()
  const [checkingOut, setCheckingOut] = useState(false)
  const [checkingIn, setCheckingIn] = useState(false)
  const [markingNoShow, setMarkingNoShow] = useState(false)
  const [groupNotice, setGroupNotice] = useState<string | null>(null)

  useEffect(() => {
    const onShortcutCheckIn = (e: Event) => {
      if (!d?.actions.can_check_in || busy) return
      e.preventDefault()
      setCheckingIn(true)
    }
    window.addEventListener(HOTKEY_EVENTS.shortcutCheckIn, onShortcutCheckIn)
    return () => window.removeEventListener(HOTKEY_EVENTS.shortcutCheckIn, onShortcutCheckIn)
  }, [d?.actions.can_check_in, busy])

  function checkInGroup(group: NonNullable<Detail["group"]>) {
    if (!confirm(translate("Check in all {v0} waiting rooms of {v1}? Rooms with no room number get a free room of their type.", {
      v0: String(group.to_check_in), v1: group.group_name,
    }))) return
    act(async () => {
      const out = await call<{ results: { checked_in?: number; skipped?: string; error?: string }[] }>(
        "kamra.api.group_check_in", { group_booking: group.name })
      const done = out.results.filter((r) => r.checked_in).length
      const failed = out.results.filter((r) => r.skipped || r.error)
      setGroupNotice([
        translate("{v0} checked in", { v0: String(done) }),
        failed.length
          ? translate("{v0} skipped: {v1}", {
              v0: String(failed.length),
              v1: [...new Set(failed.map((r) => translate(r.skipped ?? r.error ?? "")))].join("; "),
            })
          : "",
      ].filter(Boolean).join(", "))
    })
  }

  async function act(fn: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await fn()
      refresh()
      reload()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  if (!d)
    return (
      <p className="py-10 text-center text-sm text-muted-ink">
        {translate(error) ?? translate("Loading…")}
      </p>
    )

  const datesChanged = ci !== d.check_in_date || co !== d.check_out_date || planDiffers
  const money = d.money
  const homeCurrency = (d.property_currency || d.tariff?.property_currency || loc.currency || "").toUpperCase()
  const rateCurrency = (d.rate_currency || d.tariff?.currency || homeCurrency).toUpperCase()
  const isForeignStay = Boolean(rateCurrency && homeCurrency && rateCurrency !== homeCurrency)
  const stayFxRate = d.discount?.fx_rate ?? d.tariff?.fx_rate ?? null
  // the desk's discount at a glance (OPERA Stay Details): what it takes off
  // and its reason, without opening the editor
  const disc = d.discount
  const offText = (type: "Percent" | "Amount", value: number, reason?: string | null, currency?: string | null) =>
    [type === "Percent"
      ? translate("{pct}% off", { pct: value })
      : translate("{amount} off a night", {
          amount: currency ? fmtMoney(value, currency) : fmtReservationMoney(value),
        }),
    reason].filter(Boolean).join(" · ")
  // a discount given only in Daily Details: each night's own, and its reason
  const ownNights = (d.night_rates ?? []).filter((n) => n.discount_type && Number(n.discount_value) > 0)
  const stayDiscount = disc?.discount_type
    ? offText(disc.discount_type, disc.discount_value, disc.discount_reason, disc.discount_currency)
    : ownNights.length
      ? [...new Set(ownNights.map((n) => offText(
          n.discount_type!, Number(n.discount_value), n.discount_reason, n.discount_currency || disc?.discount_currency,
        )))].join(", ")
      : null
  const foreignBaseRates = isForeignStay
    ? (d.night_rates ?? []).filter((n) => n.contract_base_rate !== undefined).map((n) => n.contract_base_rate!)
    : []
  const foreignNetRates = isForeignStay
    ? (d.night_rates ?? []).filter((n) => n.contract_rate !== undefined).map((n) => n.contract_rate!)
    : []

  return (
    <div className="space-y-4">
            <LinkedRecords doctype="Reservation" name={String(row.name)} currency={loc.currency} currencySymbol={loc.currency_symbol} numberLocale={loc.locale} />
      {/* status + provenance */}
      <div className="flex flex-wrap items-center gap-2">
        <span
          className={
            "rounded-full px-2.5 py-1 text-xs font-semibold " +
            (STATUS_TONE[d.status] ?? "bg-subtle text-secondary-ink")
          }
        >
          {translate(d.status)}
        </span>
        {d.booking_type && d.booking_type !== "Individual" && (
          <Badge>{translate(d.booking_type)}</Badge>
        )}
        {d.source && <Badge>{translate(d.source)}</Badge>}
        {d.channel && <Badge>{translate(d.channel)}</Badge>}
        {d.guest?.vip === 1 && (
          <span className="inline-flex items-center gap-1 rounded-full bg-warning-muted px-2 py-0.5 text-xs font-semibold text-warning-ink">
            <Star className="size-3" /> VIP
          </span>
        )}
        {d.guest?.blacklisted === 1 && <Badge tone="rose">{translate("Blacklisted")}</Badge>}
        {d.channel_review_needed === 1 && (
          <span className="inline-flex items-center gap-1 rounded-full border border-warning-line-strong bg-warning-subtle px-2.5 py-0.5 text-xs font-semibold text-warning-ink">
            <TriangleAlert className="size-3" />
            {translate("Channel review needed")}
          </span>
        )}
      </div>

      <PendingRefundStatus rows={d.pending_refunds} />
      {d.channel_review_needed === 1 && (() => {
        const reviewReason =
          d.channel_review_reason ??
          d.channel_reviews?.[0]?.reason ??
          (d.channel_reviews?.some(
            (r) => r.action_type === "channel.modify_needs_review" || r.action_type === "channel.cancel_needs_review",
          )
            ? "update_not_applied"
            : d.channel_reviews?.some((r) => r.action_type === "channel.restriction_mismatch")
              ? "restriction_mismatch"
              : d.channel_reviews?.some((r) => r.action_type === "channel.modify_discount_removed")
                ? "discount_removed"
                : d.channel_reviews?.some((r) => r.action_type === "channel.modify_discount_review")
                  ? "discount_review"
                  : "update_not_applied")
        const reviewTitle =
          reviewReason === "restriction_mismatch"
            ? translate("OTA booking honored despite active stay restrictions — review required")
            : reviewReason === "discount_removed"
              ? translate("Channel update applied — desk discount removed")
              : reviewReason === "discount_review"
                ? translate("Channel update applied — discount review required")
                : translate("Channel update not applied — review required")
        const reviewBody =
          reviewReason === "restriction_mismatch"
            ? translate(
                "The channel booking was accepted to avoid a walk even though active stay restrictions were in place. Review the restriction details below and adjust the stay or channel availability if needed.",
              )
            : reviewReason === "discount_removed"
              ? translate(
                  "The channel update was applied and removed the desk discount (new total: {total}). Review what was removed below and re-apply a discount if needed.",
                  { total: fmtReservationMoney(money.total) },
                )
              : reviewReason === "discount_review"
                ? translate(
                    "The channel update was applied (new total: {total}). Approved discounted nights were kept; added nights were priced without the unapproved discount. Review below and adjust if needed.",
                    { total: fmtReservationMoney(money.total) },
                  )
                : translate(
                    "The stay's dates, room, and charges were left unchanged. Review what the channel sent below and update the stay manually if needed.",
                  )
        return (
          <div className="rounded-xl border border-warning-line-strong bg-warning-subtle px-4 py-3 text-sm text-warning-ink">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="flex items-center gap-1.5 font-semibold">
                <TriangleAlert className="size-4 shrink-0 text-warning-ink" />
                {reviewTitle}
              </div>
              {canClearChannelReview && (
                <Button
                  variant="outline"
                  className="min-h-11 sm:min-h-9"
                  disabled={busy}
                  onClick={() => act(() => clearChannelReview(name))}
                >
                  {translate("Mark as reviewed")}
                </Button>
              )}
            </div>
            <p className="mt-1 text-xs text-warning-ink">{reviewBody}</p>
            {(d.channel_reviews ?? []).length > 0 && (
              <ul className="mt-2 space-y-1 text-xs text-warning-ink">
                {(d.channel_reviews ?? []).map((item) => (
                  <li key={item.name} className="rounded-md bg-surface/70 px-2.5 py-1.5">
                    <span>{item.rationale}</span>
                    {item.executed_at && (
                      <span className="ms-2 text-warning-ink/80">{item.executed_at.slice(0, 16)}</span>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )
      })()}

      {error && (
        <div className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
          {translate(error)}
        </div>
      )}

      {(d.status === "Held" || d.status === "Pending Payment") && (
        <div
          className={
            "space-y-3 rounded-xl px-4 py-3 text-sm " +
            (d.status === "Held"
              ? "border border-dashed border-control-strong bg-subtle/70 text-ink"
              : "border border-warning-line-strong bg-warning-subtle text-warning-ink")
          }
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <p className="font-semibold">
                {d.status === "Held"
                  ? translate("Held reservation")
                  : translate("Pending payment hold")}
              </p>
              {d.hold_expires_on && (
                <p className="mt-0.5 text-xs opacity-85 tabular-nums">
                  {formatHoldCountdown(d.hold_expires_on, nowTick)} · {d.hold_expires_on.slice(0, 16)}
                </p>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                className="min-h-11 sm:min-h-9"
                disabled={busy}
                onClick={() =>
                  act(() =>
                    call("kamra.api.confirm_pending_reservation", {
                      reservation: name,
                    }),
                  )
                }
              >
                <CheckCircle2 className="size-4" />
                {translate("Confirm hold")}
              </Button>
              {d.status === "Held" && d.check_in_date <= (d.business_date || todayLocal()) && (
                <Button
                  variant="outline"
                  className="min-h-11 sm:min-h-9"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true)
                    setError(null)
                    try {
                      await call("kamra.api.confirm_pending_reservation", {
                        reservation: name,
                      })
                      refresh()
                      reload()
                      setCheckingIn(true)
                    } catch (e) {
                      setError(serverError(e))
                    } finally {
                      setBusy(false)
                    }
                  }}
                >
                  <LogIn className="size-4" />
                  {translate("Confirm & check in")}
                </Button>
              )}
              <Button
                variant="outline"
                className="min-h-11 sm:min-h-9"
                disabled={busy}
                aria-expanded={extendOpen}
                onClick={() => setExtendOpen((prev) => !prev)}
              >
                <Clock className="size-4" />
                {translate("Extend hold")}
              </Button>
            </div>
          </div>
          {extendOpen && (
            <div className="flex flex-wrap items-end gap-2">
              <label className="min-w-0 flex-1">
                <span className="mb-1 block text-xs font-medium text-secondary-ink">
                  {translate("Hold until")}
                </span>
                <input
                  type="datetime-local"
                  value={extendUntil}
                  onChange={(e) => setExtendUntil(e.target.value)}
                  className="min-h-11 w-full rounded-lg border border-control bg-surface px-3 py-1.5 text-sm text-ink focus:outline-2 focus:outline-offset-1 focus:outline-focus sm:min-h-9"
                />
              </label>
              <Button
                className="min-h-11 sm:min-h-9"
                disabled={busy || !extendUntil}
                onClick={() =>
                  act(async () => {
                    await call("kamra.api.extend_hold", {
                      reservation: name,
                      hold_expires_on: formatHoldExpiryForServer(extendUntil),
                    })
                    setExtendOpen(false)
                  })
                }
              >
                {translate("Save expiry")}
              </Button>
            </div>
          )}
          <CancelPanel
            property={d.property}
            row={{ ...row, name: d.name, status: d.status }}
            reload={() => {
              refresh()
              reload()
            }}
          />
        </div>
      )}

      <AlertBanner
        trigger="Reservation"
        property={d.property}
        reservation={name}
        guest={d.guest?.name ?? undefined}
        initialAlerts={d.alerts?.items ?? []}
        canCreate={!["Cancelled", "Checked Out", "No Show"].includes(d.status)}
        onAlertsChanged={refresh}
      />

      {/* money - the question everyone asks first */}
      <Card
        icon={<CreditCard className="size-4" />}
        title={translate("Billing")}
        action={
          d.folio_name ? (
            <Link
              to={`/billing/${encodeURIComponent(d.folio_name)}`}
              onClick={onClose}
              className="inline-flex min-h-11 items-center text-xs font-medium text-accent-ink hover:underline sm:min-h-9"
            >{translate("Open folio →")}</Link>
          ) : undefined
        }
      >
        {money.balance_warning && <p role="status" className="mb-2 text-sm text-warning-ink">{money.balance_warning}</p>}
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3 sm:gap-3">
          <div className="flex min-w-0 items-baseline justify-between gap-2 sm:block">
            <div className="text-xs text-muted-ink">{translate("Total")}</div>
            <div className="break-words text-base font-semibold tabular-nums text-ink sm:text-lg">
              {money.balance_warning ? "—" : fmtReservationMoney(money.total)}
            </div>
          </div>
          <div className="flex min-w-0 items-baseline justify-between gap-2 sm:block">
            <div className="text-xs text-muted-ink">{translate("Paid")}</div>
            <div className="break-words text-base font-semibold tabular-nums text-success-ink sm:text-lg">
              {fmtReservationMoney(money.paid)}
            </div>
          </div>
          <div className="flex min-w-0 items-baseline justify-between gap-2 sm:block">
            <div className="text-xs text-muted-ink">{translate("Balance due")}</div>
            <div
              className={
                "break-words text-base font-semibold tabular-nums sm:text-lg " +
                (money.due > 0 ? "text-danger-text" : "text-muted-ink")
              }
            >
              {money.balance_warning ? "—" : fmtReservationMoney(money.due)}
            </div>
          </div>
        </div>
        {Number(money.refund_due ?? 0) > 0 && (
          <div className="mt-3 rounded-lg border border-warning-line bg-warning-subtle px-3 py-2 text-sm text-warning-ink">{translate("Refund due: ")}<span className="font-semibold">{fmtReservationMoney(money.refund_due ?? 0)}</span>{" "}{translate("- the advance taken at booking, with no folio or fee against it.")}</div>
        )}
        <p className="mt-2 text-xs text-muted-ink">
          {money.source === "folio"
            ? translate("Live from the guest folio.")
            : money.source === "none"
              ? translate("The booking ended without a stay - nothing is owed.")
              : money.has_folio
                ? translate("Booking total; deposits sit on the guest folio and count at check-in.")
                : money.paid > 0
                  ? translate("Advance taken at booking; the rest is due at check-in.")
                  : translate("No payment yet - take a deposit below to secure the booking.")}
        </p>
      </Card>

      {d.room_type_to_charge_name && (
        <div className="flex flex-wrap gap-2 text-sm">
          <span className="rounded-full border border-control px-3 py-1 font-medium">
            {translate("Room type to charge: {type}", { type: d.room_type_to_charge_name })}
          </span>
          {d.upgrade_type && d.upgrade_type !== "None" && (
            <span className="rounded-full bg-accent-subtle px-3 py-1 text-accent-ink">
              {translate(d.upgrade_type)}
            </span>
          )}
        </div>
      )}

      {/* Pack 2 slot: <ReservationAlertsBanner /> / <ReservationTracesCard /> / <FixedChargesCard /> */}

      <PackageAllowancesCard key={d.name} reservation={d.name} roles={roles} />
      {d.deposit && (d.deposit.can_take || d.deposit.paid > 0) && (
        <DepositPanel
          property={d.property}
          reservation={d.name}
          deposit={d.deposit}
          guestPhone={d.guest?.phone}
          onChanged={() => refresh()}
        />
      )}

      {d.security_deposit && (
        <SecurityDepositPanel
          property={d.property}
          reservation={d.name}
          deposit={d.security_deposit}
          canStart={["Confirmed", "Checked In"].includes(d.status)}
          onChanged={() => {
            refresh()
            reload()
          }}
        />
      )}

      <div className="grid gap-4 sm:grid-cols-2">
        {/* stay + dates (editable) */}
        <Card icon={<CalendarDays className="size-4" />} title={translate("Stay")}>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="block">
              <span className="text-xs text-muted-ink">{translate("Check-in")}</span>
              <input
                type="date"
                value={ci}
                min={
                  // keep existing past check-in visible for in-house stays,
                  // but do not allow amending into an earlier past date
                  d.check_in_date && d.check_in_date < todayLocal()
                    ? d.check_in_date
                    : todayLocal()
                }
                disabled={!d.actions.can_amend}
                onChange={(e) => setCi(e.target.value)}
                className="mt-0.5 min-h-11 w-full rounded-lg border border-control bg-surface px-2 py-1.5 text-sm disabled:bg-canvas disabled:text-muted-ink sm:min-h-9"
              />
            </label>
            <label className="block">
              <span className="text-xs text-muted-ink">{translate("Check-out")}</span>
              <input
                type="date"
                value={co}
                disabled={!d.actions.can_amend}
                onChange={(e) => setCo(e.target.value)}
                className="mt-0.5 min-h-11 w-full rounded-lg border border-control bg-surface px-2 py-1.5 text-sm disabled:bg-canvas disabled:text-muted-ink sm:min-h-9"
              />
            </label>
          </div>
          {d.actions.can_amend && (d.rate_plans?.length ?? 0) > 0 && (
            <label className="mt-3 block">
              <span className="text-xs text-muted-ink">{translate("Rate plan")}</span>
              <select
                aria-label={translate("Rate plan")}
                value={plan}
                disabled={busy}
                onChange={(e) => setPlan(e.target.value)}
                className="mt-0.5 min-h-11 w-full rounded-lg border border-control bg-surface px-2 py-1.5 text-sm disabled:bg-canvas disabled:text-muted-ink sm:min-h-9"
              >
                {!savedPlan && <option value="">—</option>}
                {(d.rate_plans ?? []).map((p) => (
                  <option key={p.name} value={p.name}>{p.rate_plan_name || p.code || p.name}</option>
                ))}
              </select>
            </label>
          )}
          {datesChanged && d.actions.can_amend && (
            <div className="mt-3 space-y-2">
              {!datesValid ? (
                <p className="text-xs text-danger-text">{translate("Check-out must be after check-in.")}</p>
              ) : !datePreview ? (
                !error && <p className="text-xs text-muted-ink">{translate("Checking price")}</p>
              ) : datePreview.difference === 0 ? (
                <p className="text-sm text-secondary-ink">
                  {translate("{n} nights. No change to the price.", { n: nightsBetween(ci, co) })}
                </p>
              ) : (
                <p className={`text-sm ${datePreview.difference > 0 ? "text-warning-ink" : "text-success-ink"}`}>
                  {datePreview.difference > 0
                    ? translate("{n} nights. Stay total {from} to {to} (+{amt}).", {
                        n: nightsBetween(ci, co),
                        from: fmtReservationMoney(datePreview.current_amount),
                        to: fmtReservationMoney(datePreview.new_amount),
                        amt: fmtReservationMoney(datePreview.difference),
                      })
                    : translate("{n} nights. Stay total {from} to {to} (-{amt}).", {
                        n: nightsBetween(ci, co),
                        from: fmtReservationMoney(datePreview.current_amount),
                        to: fmtReservationMoney(datePreview.new_amount),
                        amt: fmtReservationMoney(Math.abs(datePreview.difference)),
                      })}
                </p>
              )}
              {staleBillMessage && (
                <p role="alert" className="rounded-lg border border-warning-line-strong bg-warning-subtle px-3 py-2 text-xs font-medium text-warning-ink">
                  {staleBillMessage}
                </p>
              )}
              {billedNights && (
                <BilledNightsPreview
                  plan={billedNights}
                  money={loc.currency ? loc : d.property_currency ? { currency: d.property_currency } : undefined}
                  context="amend"
                  reservation={name}
                  onOpenCheckOut={d.actions.can_check_out ? () => setCheckingOut(true) : undefined}
                  onNavigate={onClose}
                />
              )}
              {planDiffers && (
                <p className="text-xs text-muted-ink">
                  {translate("Applies from the current business date for remaining nights; posted nights keep their rate.")}
                </p>
              )}
              {datePreview?.added_nights && datePreview.added_nights.length > 0 && (
                <AddedNightsPreview
                  addedNights={datePreview.added_nights}
                  policy={datePreview.extension_rate_policy}
                  formatMoney={fmtReservationMoney}
                />
              )}
              {dateGov?.needs_supervisor && (
                <SupervisorSignOff reason={dateGov.refusal_message || <SignOffReasons gov={dateGov} />}
                  supervisors={datePreview?.supervisors ?? dateGov.supervisors}
                  supervisor={dateSupervisor} pin={datePin} onSupervisor={setDateSupervisor} onPin={setDatePin} />
              )}
              {compGov?.require_employee_beneficiary && (
                <label>{translate("Staff beneficiary")}
                  <input className="ms-2 rounded border border-control p-2" value={beneficiary}
                    onChange={(e) => setBeneficiary(e.target.value)} />
                </label>
              )}
              {compAsks && compGov && (
                <SupervisorSignOff
                  reason={translate("A {category} rate plan needs a manager's sign-off.",
                    { category: translate(compGov.rate_category) })}
                  supervisors={compGov.supervisors} supervisor={compSupervisor} pin={compPin}
                  onSupervisor={setCompSupervisor} onPin={setCompPin} />
              )}
              {reversalNeedsSupervisor && (
                <div className="space-y-2">
                  <label className="block">
                    <span className="mb-1 block text-xs text-muted-ink">{translate("Reason for reversal")}</span>
                    <input
                      aria-label={translate("Reason for reversal")}
                      placeholder={translate("Reason (required)")}
                      value={reversalReason}
                      onChange={(e) => setReversalReason(e.target.value)}
                      className="min-h-11 w-full rounded-lg border border-control bg-surface px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus sm:min-h-9"
                    />
                  </label>
                  <SupervisorSignOff
                    approverLabel={translate("Finance or Hotel Admin")}
                    reason={translate("Audited nights require Finance or Hotel Admin sign-off.")}
                    supervisors={reversalSupervisors}
                    supervisor={reversalSupervisor}
                    pin={reversalSupervisorPin}
                    onSupervisor={setReversalSupervisor}
                    onPin={setReversalSupervisorPin}
                  />
                </div>
              )}
              {reversalNeedsCashierPin && (
                <label className="block">
                  <span className="mb-1 block text-xs text-muted-ink">{translate("Cashier PIN")}</span>
                  <input
                    type="password"
                    inputMode="numeric"
                    autoComplete="off"
                    aria-label={translate("Cashier PIN")}
                    placeholder={translate("Cashier PIN")}
                    value={reversalCashierPin}
                    onChange={(e) => setReversalCashierPin(e.target.value.replace(/\D/g, "").slice(0, 8))}
                    className="min-h-11 w-32 rounded-lg border border-control bg-surface px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus sm:min-h-9"
                  />
                </label>
              )}
              {!reversalBlocked && (
                <div className="flex flex-wrap items-center gap-2">
                  {billedNights && (
                    <Button
                      variant="outline"
                      className="min-h-11 sm:min-h-9"
                      disabled={busy}
                      onClick={() => {
                        setCi(d.check_in_date)
                        setCo(d.check_out_date)
                        setStaleBillMessage(null)
                        setReversalSupervisorPin("")
                        setReversalCashierPin("")
                        setReversalReason("")
                      }}
                    >
                      {translate("Cancel")}
                    </Button>
                  )}
                  <Button
                    className="min-h-11 sm:min-h-9"
                    disabled={
                      busy ||
                      !datesValid ||
                      !datePreview ||
                      !dateSigned ||
                      !compSigned ||
                      !reversalSigned ||
                      !reversalCashierReady
                    }
                    onClick={async () => {
                      if (!datePreview) return
                      const revSupPin = reversalSupervisorPin.trim()
                      const revCashierPin = reversalCashierPin.trim()
                      const reversalSignOff = billedNights
                        ? {
                            confirm_reversal: billedNights.token,
                            ...(revCashierPin ? { pin: revCashierPin } : {}),
                            ...(reversalNeedsSupervisor
                              ? {
                                  reversal_supervisor_user: reversalSupervisor,
                                  reversal_supervisor_pin: revSupPin,
                                  reversal_reason: reversalReason.trim(),
                                }
                              : {}),
                          }
                        : {}
                      setDatePin("")
                      setCompPin("")
                      setReversalSupervisorPin("")
                      setReversalCashierPin("")
                      setBusy(true)
                      setError(null)
                      setStaleBillMessage(null)
                      try {
                        if (billedNights?.requires?.cashier_pin && !revCashierPin) {
                          await ensureUnlocked()
                        }
                        await amendStay(name, ci, co, datePreview.needs_confirmation ? 1 : 0, {
                          ...dateSignOff,
                          ...compSignOff,
                          ...reversalSignOff,
                          ...(compGov?.require_employee_beneficiary && beneficiary.trim() ? { staff_beneficiary: beneficiary.trim() } : {}),
                          ...(planDiffers ? { rate_plan: plan } : {}),
                        })
                        refresh()
                        reload()
                      } catch (e) {
                        if (stayWindowRefusalCode(e) === "KMR-STAY-001") {
                          setStaleBillMessage(translate("The bill changed. Check the credit again before you confirm."))
                          setDatePreview(null)
                          setPreviewVersion((v) => v + 1)
                        } else {
                          setError(serverError(e))
                        }
                      } finally {
                        setDatePin("")
                        setCompPin("")
                        setReversalSupervisorPin("")
                        setReversalCashierPin("")
                        setBusy(false)
                      }
                    }}
                  >
                    {busy
                      ? translate("Updating…")
                      : billedNights && billedNights.nights.length > 0
                        ? billedNights.credit_total != null && !billedNights.redacted
                          ? translate("Credit {amt} and change the dates", {
                              amt: fmtReservationMoney(billedNights.credit_total),
                            })
                          : translate("Confirm reversal and change the dates")
                        : planDiffers
                          ? datePreview?.needs_confirmation
                            ? translate("Confirm rate plan and price")
                            : translate("Confirm rate plan")
                          : datePreview?.needs_confirmation
                            ? translate("Confirm new dates and price")
                            : translate("Confirm new dates")}
                  </Button>
                </div>
              )}
            </div>
          )}
          {d.status === "Confirmed" && (
            <label className="mt-3 flex min-h-11 items-start gap-2 text-sm text-secondary-ink">
              <span className="inline-flex min-h-11 min-w-11 shrink-0 items-center justify-center sm:min-h-6 sm:min-w-6">
                <input
                  type="checkbox"
                  checked={Boolean(d.late_arrival)}
                  disabled={busy}
                  onChange={(e) => act(() => setLateArrival(name, e.target.checked))}
                />
              </span>
              <span className="pt-2 sm:pt-0">{translate("Late arrival")}<span className="block text-xs text-muted-ink">{translate("The night audit holds this arrival as Due In instead of marking a no-show; the next audit decides.")}</span>
              </span>
            </label>
          )}
          <dl className="mt-3 grid grid-cols-2 gap-3">
            <Field label={translate("Nights")} value={d.nights} />
            <Field
              label={translate("Guests")}
              value={`${d.adults} adult${d.adults === 1 ? "" : "s"}${
                d.children ? ` · ${d.children} child` : ""
              }`}
            />
            {d.eta && <Field label={translate("ETA")} value={d.eta} />}
            {stayDiscount && <Field label={translate("Discount")} value={stayDiscount} />}
            {stayDiscount && d.night_rates && d.night_rates.length > 0 && (
              <Field
                label={translate("Base rate / night")}
                value={
                  foreignBaseRates.length > 0 ? (
                    <>
                      <span>{rangeOf(foreignBaseRates, rateCurrency)}</span>
                      <span className="ms-1 text-xs text-muted-ink">
                        ({rangeOf(d.night_rates.map((n) => n.entry_base_rate ?? n.base_rate ?? n.rate))})
                      </span>
                    </>
                  ) : rangeOf(d.night_rates.map((n) => n.entry_base_rate ?? n.base_rate ?? n.rate))
                }
              />
            )}
            {d.night_rates && d.night_rates.length > 0 && (
              <Field
                label={translate("Confirmed rate / night")}
                value={
                  <>
                    {foreignNetRates.length > 0 ? (
                      <>
                        <span>{rangeOf(foreignNetRates, rateCurrency)}</span>
                        <span className="ms-1 text-xs text-muted-ink">
                          ({rangeOf(d.night_rates.map((n) => n.entry_rate ?? n.rate))})
                        </span>
                      </>
                    ) : rangeOf(d.night_rates.map((n) => n.entry_rate ?? n.rate))}
                    {d.discount?.fixed_rate ? <Badge className="ms-2">{translate("Fixed rate")}</Badge> : null}
                  </>
                }
              />
            )}
            {d.precheckin_status && d.precheckin_status !== "Not Started" && (
              <Field label={translate("Pre-check-in")} value={d.precheckin_status} />
            )}
          </dl>
          <AgreedTermsNote stay={d} home={homeCurrency} taxName={taxLabel()} className="mt-3" />
          {d.actions.can_amend && ((d.night_rates?.length ?? 0) > 0 || d.can_adjust_charged_nights) && canAgreeRate && (
            <AgreedRatePanel reservation={name} nightRates={d.night_rates ?? []} current={d.discount}
              fxResidual={d.fx_residual} canOverrideFixed={canOverrideFixed} reasonCategories={d.reason_categories}
              rateCurrency={isForeignStay ? rateCurrency : undefined}
              homeCurrency={homeCurrency || undefined}
              fxRate={stayFxRate}
              onSaved={() => { refresh(); reload() }} />
          )}
          <ChangesLog reservation={name} money={fmtReservationMoney} />
          {d.booked_check_out_date && (
            <p className="mt-3 rounded-lg bg-warning-subtle px-3 py-2 text-xs text-warning-ink">
              {translate("Left early: booked to {date}.", { date: d.booked_check_out_date })}
              {d.early_departure_reason ? ` ${d.early_departure_reason}` : ""}
            </p>
          )}
          {(d.occupants ?? []).length > 0 && (
            <div className="mt-3">
              <span className="text-xs text-muted-ink">{translate("In the room")}</span>
              <ul className="mt-1 space-y-0.5 text-sm">
                {(d.occupants ?? []).map((o, i) => (
                  <li key={i} className="flex flex-wrap justify-between gap-x-2">
                    <span className={o.left_at ? "text-muted-ink line-through" : ""}>{o.full_name}</span>
                    <span className="text-xs tabular-nums text-muted-ink">
                      {o.arrived_at ? translate("Arrived {time}", { time: o.arrived_at.slice(0, 16) }) : ""}
                      {o.left_at ? ` · ${translate("Left {time}", { time: o.left_at.slice(0, 16) })}` : ""}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </Card>

        <IdentityCard d={d} reload={refresh} />

        {/* room */}
        <Card
          icon={<BedDouble className="size-4" />}
          title={translate("Room")}
          action={
            ["Confirmed", "Checked In", "Held", "Pending Payment"].includes(d.status) ? (
              <button
                type="button"
                onClick={() => setChangingRoom(true)}
                className="inline-flex min-h-11 items-center text-xs font-medium text-accent-ink hover:underline sm:min-h-9"
              >
                {d.room ? translate("Change room") : translate("Assign room")}
              </button>
            ) : undefined
          }
        >
          <dl className="grid grid-cols-2 gap-3">
            <Field label={translate("Room type")} value={d.room_type_name ?? d.room_type} />
            <Field label={translate("Room")} value={d.room_number || (d.room ? roomNumberFromKey(d.room, d.property) : translate("Unassigned"))} />
            {d.meal_plan && <Field label={translate("Meal plan")} value={d.meal_plan_name || d.meal_plan} />}
            {d.rate_plan && (
              <Field
                label={translate("Rate plan")}
                value={
                  d.rate_plan_name ||
                  d.rate_plans?.find((p) => p.name === d.rate_plan)?.rate_plan_name ||
                  roomNumberFromKey(d.rate_plan, d.property)
                }
              />
            )}
          </dl>
          <StayRateNote stay={d} home={homeCurrency} />
          {!d.room && d.status === "Confirmed" && (
            <p className="mt-2 text-xs text-warning-text">{translate("No room assigned yet - use Assign room above before check-in.")}</p>
          )}
        </Card>

        {/* guest - connected to the journey */}
        <Card
          icon={<User className="size-4" />}
          title={translate("Guest")}
          action={
            d.guest ? (
              <Link
                to={`/guests/${encodeURIComponent(d.guest.name)}`}
                onClick={onClose}
                className="inline-flex min-h-11 items-center text-xs font-medium text-accent-ink hover:underline sm:min-h-9"
              >{translate("Guest journey →")}</Link>
            ) : undefined
          }
        >
          {d.guest ? (
            <dl className="grid grid-cols-2 gap-3">
              <Field label={translate("Name")} value={d.guest.full_name} />
              <Field label={translate("Phone")} value={d.guest.phone} />
              {d.guest.email && <Field label={translate("Email")} value={d.guest.email} />}
              <Field
                label={translate("History")}
                value={
                  d.guest.stays > 0
                    ? `${d.guest.stays} stay${d.guest.stays === 1 ? "" : "s"}${
                        d.guest.last_stay ? ` · last ${d.guest.last_stay}` : ""
                      }`
                    : "First stay"
                }
              />
            </dl>
          ) : (
            <p className="text-sm text-muted-ink">{translate("No linked guest profile.")}</p>
          )}
        </Card>

        {/* booker / company, when someone booked on the guest's behalf */}
        {(d.booker || d.company || d.travel_agent) && (
          <Card icon={<User className="size-4" />} title={translate("Booked by")}>
            <dl className="grid grid-cols-2 gap-3">
              {d.booker && (
                <>
                  <Field label={translate("Booker")} value={d.booker.name} />
                  <Field label={translate("Phone")} value={d.booker.phone} />
                  {d.booker.relation && (
                    <Field label={translate("Relation")} value={d.booker.relation} />
                  )}
                  {d.booker.contact_preference && (
                    <Field
                      label={translate("Send updates to")}
                      value={d.booker.contact_preference}
                    />
                  )}
                </>
              )}
              {d.company && <Field label={translate("Company")} value={d.company} />}
              {d.travel_agent && (
                <Field label={translate("Travel agent")} value={d.travel_agent} />
              )}
            </dl>
          </Card>
        )}
      </div>

      {/* recurring fixed charges (Reservation Fixed Charge rows) */}
      <Suspense fallback={null}>
        <FixedChargesPanel reservation={name} status={d.status} />
      </Suspense>

      {/* special requests - editable */}
      <Card icon={<FileText className="size-4" />} title={translate("Special requests")}>
        <textarea
          value={req}
          onChange={(e) => {
            setReq(e.target.value)
            setReqDirty(true)
          }}
          placeholder={translate("Late check-in, high floor, allergies…")}
          className="w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus"
          rows={2}
        />
        {reqDirty && (
          <Button
            variant="outline"
            className="mt-2 min-h-11 sm:min-h-9"
            disabled={busy}
            onClick={() =>
              act(() =>
                updateResource("Reservation", name, {
                  special_requests: req,
                }),
              )
            }
          >{translate("Save note")}</Button>
        )}
      </Card>

      {d.share && <ShareReservations key={name} reservation={name} summary={d.share}
        property={d.property} roomType={d.room_type} room={d.room}
        checkIn={d.check_in_date} checkOut={d.check_out_date}
        reload={() => { refresh(); reload() }} />}

      {/* per-department instructions (Stay Instruction rows) */}
      <StayInstructions
        reservation={name}
        businessDate={d.business_date}
        checkInDate={d.check_in_date}
        initialTraces={Array.isArray(d.traces) ? d.traces : undefined}
        canAdd={!["Cancelled", "Checked Out", "No Show"].includes(d.status)}
      />

      {/* cancellation record, if any */}
      {d.cancellation && (
        <div className="rounded-xl border border-danger-line bg-danger-subtle px-4 py-3 text-sm text-danger-ink">
          <p className="font-semibold">{translate("Cancelled - ")}{d.cancellation.number}
          </p>
          <p className="mt-0.5">
            {d.cancellation.reason}
            {d.cancellation.fee > 0
              ? translate(" · fee {v0}", { v0: String(fmtReservationMoney(d.cancellation.fee)) })
              : translate(" · no fee")}
            {d.cancellation.cancelled_on
              ? ` · ${formatDateTime(d.cancellation.cancelled_on)}`
              : ""}
          </p>
          <Link
            to={`/cancelled/${encodeURIComponent(name)}`}
            onClick={onClose}
            className="mt-1 inline-block font-medium text-danger-ink underline"
          >{translate("Cancellation letter")}</Link>
        </div>
      )}

      {d.status === "Requested" && (
        <div className="rounded-xl border border-warning-line bg-warning-subtle px-4 py-3 text-sm text-warning-ink">
          <p className="font-semibold">{translate("Booking request - waiting for your answer")}</p>
          <p className="mt-0.5 text-xs">{translate("A request holds no room. Accepting checks availability again and takes a room; declining cancels it with no fee and tells the guest.")}</p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <Button className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => act(() => acceptBookingRequest(name))}>{translate("Accept")}</Button>
            <input
              value={declineReason}
              onChange={(e) => setDeclineReason(e.target.value)}
              placeholder={translate("Reason for declining")}
              className="min-h-11 min-w-0 flex-1 rounded-lg border border-control bg-surface px-3 py-1.5 text-sm focus:outline-2 focus:outline-offset-1 focus:outline-focus sm:min-h-9"
            />
            <Button
              variant="outline"
              className="min-h-11 sm:min-h-9"
              disabled={busy || !declineReason.trim()}
              onClick={() =>
                act(() => declineBookingRequest(name, declineReason.trim()))
              }
            >{translate("Decline")}</Button>
          </div>
        </div>
      )}

      {/* Pack 2 slot: reservation actions extensions */}
      {/* primary actions */}
      <div className="flex flex-wrap items-center gap-2 border-t border-line pt-4">
        {d.status === "Waitlist" && (
          <Button
            className="min-h-11 sm:min-h-9"
            disabled={busy}
            onClick={() =>
              act(async () => {
                await promoteWaitlist(name)
              })
            }
          >
            <LogIn className="size-4" />{translate(" Promote to a room")}</Button>
        )}
        {/* Adjacent to the button, never wired into it: can_check_in stays
            `status === "Confirmed" && room`. A stale or missing upload must
            not turn a real guest away at the counter. */}
        {d.actions.can_check_in && d.warnings.id_document_missing && (
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-warning-line-strong bg-warning-subtle px-2.5 py-1.5 text-xs font-medium text-warning-ink">
            <TriangleAlert className="size-3.5" />{translate(" No ID document on file")}</span>
        )}
        {d.actions.can_check_in && (
          <Button className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => setCheckingIn(true)}>
            <LogIn className="size-4" />{translate(" Check in")}</Button>
        )}
        {d.group && d.group.to_check_in > 1 && (
          <Button variant="outline" className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => checkInGroup(d.group!)}>
            <LogIn className="size-4" />
            {translate("Check in whole group ({v0})", { v0: String(d.group.to_check_in) })}
          </Button>
        )}
        {groupNotice && (
          <span className="rounded-lg border border-success-line bg-success-subtle px-2.5 py-1.5 text-xs font-medium text-success-ink">
            {d.group?.group_name}: {groupNotice}
          </span>
        )}
        {d.status === "Confirmed" && ["Front Desk", "Hotel Admin", "System Manager"].some(role => roles.includes(role)) && (
          <WalkReservation reservation={name} protectedGuest={!!d.walk_protected} currency={d.property_currency}
            onDone={() => { refresh(); reload() }} />
        )}
        {d.relocation && <dl className="grid w-full gap-2 rounded-lg border border-control p-3 sm:grid-cols-2">
          {[
            ["Relocated property", d.relocation.property], ["Relocation reason", d.relocation.reason],
            ["Relocation cost", fmtMoney(d.relocation.cost_minor / 10 ** moneyDigits(d.relocation.currency), d.relocation.currency)],
            ["Recovery reference", d.relocation.reference],
          ].map(([label, value]) => value && <div key={label}><dt className="text-xs text-muted-ink">{translate(label)}</dt><dd>{value}</dd></div>)}
        </dl>}
        {["Confirmed", "Checked In", "Checked Out"].includes(d.status) && ["Front Desk", "Night Auditor", "Hotel Admin", "System Manager"].some(role => roles.includes(role)) && (
          <DoorKeyControls reservation={name} auditOnly={d.status !== "Checked In"} />
        )}
        {d.status === "Checked In" && (d.checkin_backfill?.length ?? 0) > 0 && (
          <Button variant="outline" className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => setCheckingIn(true)}>
            <TriangleAlert className="size-4 text-warning-text" />
            {translate("Finish check-in ({n})", { n: d.checkin_backfill.length })}
          </Button>
        )}
        {d.actions.can_no_show && (
          <Button variant="outline" className="min-h-11 text-danger-ink sm:min-h-9" disabled={busy} onClick={() => setMarkingNoShow(true)}>
            <UserX className="size-4" />{translate("Mark no-show")}</Button>
        )}
        {d.actions.can_check_out && d.security_deposit?.blocks_checkout && (
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-warning-line-strong bg-warning-subtle px-2.5 py-1.5 text-xs font-medium text-warning-ink">
            <ShieldCheck className="size-3.5" />
            {d.security_deposit.blocks_checkout_card_hold
              ? translate("Before check-out: capture any damage from the card hold or release the hold.")
              : translate(" Security deposit still held - withhold or refund it")}
          </span>
        )}
        {d.actions.can_check_out && (
          <Button className="min-h-11 sm:min-h-9" disabled={busy} onClick={() => setCheckingOut(true)}>
            <LogOut className="size-4" />{translate(" Check out")}</Button>
        )}
        {d.actions.can_reinstate && (
          <ReinstatePanel reservation={name} onDone={(w) => { setReinstated(w); refresh(); reload() }} />
        )}
        {d.actions.can_reverse_check_in && (
          <ReverseCheckInPanel reservation={name} onDone={(k, warnings) => { setReverseKeys(k); setReverseWarnings(warnings); refresh(); reload() }} />
        )}
        <RevocationWarnings warnings={reverseWarnings} />
        {reverseKeys && reverseWarnings.length === 0 && (
          <div className="w-full rounded-xl border border-warning-line bg-warning-subtle p-3 text-sm text-warning-ink">
            <p>{translate(reverseKeys)}</p>
          </div>
        )}
        {reinstated.length > 0 && (
          <div className="w-full space-y-1 rounded-xl border border-warning-line bg-warning-subtle p-3 text-sm text-warning-ink">
            {reinstated.map((w) => <p key={w}>{w}</p>)}
          </div>
        )}
        <Link
          to={`/grc/${encodeURIComponent(name)}`}
          onClick={onClose}
          className="inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-line px-3 py-1.5 text-sm font-medium text-secondary-ink hover:border-accent-control hover:text-accent-ink sm:min-h-9"
        >
          <FileText className="size-4" />{translate(" Registration card")}</Link>
        {d.actions.can_quote && canQuote && (
          <Link
            to={`/booking-quote/${encodeURIComponent(name)}`}
            onClick={onClose}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-lg border border-line px-3 py-1.5 text-sm font-medium text-secondary-ink hover:border-accent-control hover:text-accent-ink sm:min-h-9"
          >
            <FileText className="size-4" />{d.status === "Confirmed" || d.status === "Checked In" ? translate("Booking Confirmation") : translate("Booking Quotation")}</Link>
        )}
      </div>

      {/* cancel flow (Held / Pending Payment renders inside the Held banner above) */}
      {d.actions.can_cancel && d.status !== "Held" && d.status !== "Pending Payment" && (
        <CancelPanel
          property={d.property}
          row={row}
          reload={() => {
            refresh()
            reload()
          }}
        />
      )}
      {markingNoShow && (
        <NoShowDialog
          property={d.property}
          reservation={name}
          onClose={() => setMarkingNoShow(false)}
          onDone={() => {
            setMarkingNoShow(false)
            refresh()
            reload()
          }}
        />
      )}
      {checkingIn && (
        <CheckInDialog
          property={d.property}
          reservation={name}
          onClose={() => {
            setCheckingIn(false)
            refresh()
          }}
          onDone={() => {
            setCheckingIn(false)
            refresh()
            reload()
          }}
        />
      )}
      {checkingOut && (
        <CheckOutDialog
          property={d.property}
          reservation={name}
          onClose={() => setCheckingOut(false)}
          onDone={() => {
            setCheckingOut(false)
            refresh()
            reload()
          }}
          onOpenReservation={(resName) => {
            setCheckingOut(false)
            onClose()
            navigate("/", { state: { checkout: resName } })
          }}
        />
      )}
      {changingRoom && (
        <RoomChangeDialog
          reservation={d.name}
          currentRoomNumber={d.room_number}
          onClose={() => setChangingRoom(false)}
          onMoved={() => {
            refresh()
            reload()
          }}
        />
      )}
    </div>
  )
}
