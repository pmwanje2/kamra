/*  Night Audit - <property> - <business date>.

    One page: what needs the auditor first (blocking checks, then warnings),
    each with its list and the buttons that clear it; information-only and
    clear checks folded away; notes; and one Close button. The close runs
    the same audit the scheduler runs, and the saved audit pack opens on the
    same page. Acknowledgements live on the draft Night Audit Run, so
    reopening keeps them. */

import { upstreamOnly } from "../lib/brand"
import { useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import {
  ArrowLeft,
  CheckCircle2,
  Info,
  Loader2,
  MoonStar,
  Search,
  Sparkles,
  TriangleAlert,
} from "lucide-react"
import { Link, matchRoutes, useNavigate, useParams, useSearchParams } from "react-router-dom"
import { call, getCurrentProperty, setCurrentProperty } from "../lib/api"
import CheckOutDialog from "../components/CheckOutDialog"
import CheckInDialog from "../components/CheckInDialog"
import NoShowDialog from "../components/NoShowDialog"
import AuditSummaryCard from "../components/AuditSummaryCard"
import ConfirmCloseDialog from "../components/eod/ConfirmCloseDialog"
import EarlyCloseOverrideDialog, { type EarlyCloseOverridePayload } from "../components/eod/EarlyCloseOverrideDialog"
import RecentlyClosedStrip from "../components/eod/RecentlyClosedStrip"
import StaleDateConflictDialog from "../components/eod/StaleDateConflictDialog"
import {
  addCivilDays,
  effectiveCloseWindowState,
  extractLocalDate,
  extractLocalTime,
  isChargesOutsideStayCheck,
  isDateConflictRefusal,
  isLockBusyRefusal,
  parseDayCloseRefusal,
  reconcilingItems, tieOutState, tieOutLabels,
  eodAcknowledge,
  eodProgress,
  eodSession,
  recoverStuckBusinessDate,
  runNightAudit,
  type ChargeOutsideStayItem,
  type Check,
  type CheckItem,
  type DayCloseRefusal,
  type EodState,
  type ControlTieOutSummary,
} from "../lib/eod"
import { serverError } from "../lib/resource"
import { useCashierAuth } from "../lib/cashierAuth"
import { fixFor, askVars } from "../lib/eodFixes"
import { outletTillUrl } from "../lib/erpBooks"
import AppLink from "../components/AppLink"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { Card } from "../components/ui/card"
import { fmtAmount, loadLocale, moneyEps, useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"
import { cn } from "../lib/utils"
import { AuditPackView, ControlTieOutCard, OutletWarning, PackMoney, sessionCols, DataTable, fmtDay } from "./AuditPack"


const money = (n: unknown, currency?: string) =>
  n === null || n === undefined || n === "" ? "-" : fmtAmount(n, currency || undefined)

const zeroBalanceEps = (currency?: string) => Math.min(moneyEps(currency), 0.005)

interface Column {
  key: string
  label: string
  kind?: "money" | "num" | "date"
  render?: (row: CheckItem) => ReactNode
}

/* --- a searchable, sortable list -------------------------------------------- */

function StepTable({
  cols,
  rows,
  guidance,
  actions,
  empty,
  currency: propCurrency,
}: {
  cols: Column[]
  rows: CheckItem[]
  guidance?: (shown: CheckItem[]) => ReactNode
  actions?: (row: CheckItem) => ReactNode
  empty?: string
  currency?: string
}) {
  const { t } = useT()
  const { currency: ctxCurrency } = useContext(PackMoney)
  const currency = propCurrency ?? ctxCurrency
  const [q, setQ] = useState("")
  const [sort, setSort] = useState<{ key: string; dir: 1 | -1 } | null>(null)
  const shown = useMemo(() => {
    const s = q.trim().toLowerCase()
    let out = s
      ? rows.filter((r) => Object.values(r).some((v) => String(v ?? "").toLowerCase().includes(s)))
      : rows
    if (sort) {
      out = [...out].sort((a, b) => {
        const x = a[sort.key] as never
        const y = b[sort.key] as never
        if (typeof x === "number" && typeof y === "number") return (x - y) * sort.dir
        return String(x ?? "").localeCompare(String(y ?? ""), undefined, { numeric: true }) * sort.dir
      })
    }
    return out
  }, [rows, q, sort])
  const cell = (c: Column, r: CheckItem) => {
    if (c.render) return c.render(r)
    const v = r[c.key]
    if (v === null || v === undefined || v === "") return "-"
    if (c.kind === "money") return money(v, currency)
    if (c.kind === "date") return fmtDay(v)
    return String(v)
  }
  const right = (c: Column) => (c.kind === "money" || c.kind === "num" ? "text-end tabular-nums" : "")
  return (
    <div className="rounded-lg border border-line">
      {guidance?.(shown)}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line-subtle px-3 py-2">
        <label className="relative min-w-0 flex-1 sm:flex-none">
          <Search className="pointer-events-none absolute start-2.5 top-3.5 size-4 text-muted-ink sm:top-2.5" aria-hidden />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder={t("Search")}
            className="min-h-11 w-full rounded-lg border border-control bg-surface py-1.5 ps-8 pe-2 text-sm sm:min-h-9 sm:w-56"
          />
        </label>
        <span className="text-xs text-muted-ink">{t("{n} of {m}", { n: shown.length, m: rows.length })}</span>
      </div>
      <div data-testid="eod-mobile-cards" className="divide-y divide-line-subtle md:hidden">
        {shown.length === 0 ? (
          <div className="px-3 py-5 text-center text-sm text-muted-ink">
            {t(empty ?? "Nothing here.")}
          </div>
        ) : (
          shown.map((r, i) => (
            <div
              key={`card-${String(r.order ?? r.session ?? r.folio ?? r.reservation ?? r.room_id ?? r.account ?? "")}-${i}`}
              className="space-y-2.5 p-3"
            >
              <dl className="grid grid-cols-2 gap-x-3 gap-y-2 text-sm">
                {cols.map((c) => (
                  <div key={c.key} className="min-w-0">
                    <dt className="text-[11px] font-medium uppercase tracking-wider text-muted-ink">
                      {t(c.label)}
                    </dt>
                    <dd className="mt-0.5 min-w-0 break-words text-ink">{cell(c, r)}</dd>
                  </div>
                ))}
              </dl>
              {actions && (
                <div className="border-t border-line-subtle pt-2">
                  {actions(r)}
                </div>
              )}
            </div>
          ))
        )}
      </div>
      <div data-testid="eod-desktop-table" className="hidden overflow-x-auto md:block">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-line text-[11px] font-medium uppercase tracking-wider text-muted-ink">
              {cols.map((c) => (
                <th key={c.key} className={cn("px-2 py-2 text-start", right(c))}>
                  <button
                    type="button"
                    className="uppercase hover:text-ink"
                    onClick={() =>
                      setSort((s) => (s?.key === c.key ? { key: c.key, dir: s.dir === 1 ? -1 : 1 } : { key: c.key, dir: 1 }))
                    }
                  >
                    {t(c.label)}
                    {sort?.key === c.key ? (sort.dir === 1 ? " ↑" : " ↓") : ""}
                  </button>
                </th>
              ))}
              {actions && <th className="px-2 py-2" />}
            </tr>
          </thead>
          <tbody className="divide-y divide-line-subtle">
            {shown.map((r, i) => (
              <tr key={`${String(r.order ?? r.session ?? r.folio ?? r.reservation ?? r.room_id ?? r.account ?? "")}-${i}`}>
                {cols.map((c) => (
                  <td key={c.key} className={cn("px-2 py-1.5 align-top", right(c))}>{cell(c, r)}</td>
                ))}
                {actions && <td className="whitespace-nowrap px-2 py-1.5 text-end">{actions(r)}</td>}
              </tr>
            ))}
            {shown.length === 0 && (
              <tr>
                <td colSpan={cols.length + (actions ? 1 : 0)} className="px-2 py-5 text-center text-muted-ink">
                  {t(empty ?? "Nothing here.")}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/* --- columns ---------------------------------------------------------------- */

const resLink = (r: CheckItem) =>
  r.reservation ? (
    <Link className="font-medium text-accent-ink hover:underline" to={`/reservations?q=${encodeURIComponent(String(r.reservation))}`}>
      {String(r.reservation)}
    </Link>
  ) : (
    "-"
  )
const folioLink = (r: CheckItem) =>
  r.folio ? (
    <Link className="text-accent-ink hover:underline" to={`/billing/${encodeURIComponent(String(r.folio))}`}>
      {String(r.folio)}
    </Link>
  ) : (
    "-"
  )

const STAY_COLS: Column[] = [
  { key: "reservation", label: "Confirmation", render: resLink },
  { key: "guest_name", label: "Guest" },
  { key: "check_in_date", label: "Arrival", kind: "date" },
  { key: "check_out_date", label: "Departure", kind: "date" },
  { key: "nights", label: "Nights", kind: "num" },
  { key: "room_type", label: "Room type" },
  { key: "rate_plan", label: "Rate plan" },
  { key: "rate", label: "Rate", kind: "money" },
  { key: "room", label: "Room" },
  { key: "balance", label: "Balance", kind: "money" },
  { key: "adults", label: "Ad/Ch", render: (r) => `${r.adults ?? 0}/${r.children ?? 0}` },
  { key: "source", label: "Source" },
]

/* Arrivals carry two more columns (ETA, no-show policy) and two buttons,
   so the stay's detail folds into fewer columns - the full twelve overflowed
   the card at laptop widths and cut off the policy the step is about. */
const arrivalCols = (currency?: string): Column[] => [
  { key: "reservation", label: "Confirmation", render: resLink },
  {
    key: "guest_name",
    label: "Guest",
    render: (r) => (
      <div className="min-w-32">
        <div>{String(r.guest_name ?? "-")}</div>
        <div className="text-xs text-muted-ink">
          {[r.room_type, r.room, `${r.adults ?? 0}/${r.children ?? 0}`, r.source]
            .filter((v) => v !== null && v !== undefined && v !== "")
            .join(" · ")}
        </div>
      </div>
    ),
  },
  {
    key: "check_in_date",
    label: "Arrival",
    kind: "date",
    render: (r) => (
      <div className="whitespace-nowrap">
        <div>{r.check_in_date ? fmtDay(r.check_in_date) : "-"}</div>
        <div className="text-xs text-muted-ink">
          {Number(r.nights) === 1 ? translate("1 night") : translate("{v0} nights", { v0: String(r.nights ?? 0) })}
        </div>
      </div>
    ),
  },
  {
    key: "rate",
    label: "Rate",
    kind: "money",
    render: (r) => (
      <div>
        <div>{r.rate === null || r.rate === undefined || r.rate === "" ? "-" : money(r.rate, currency)}</div>
        {r.rate_plan ? <div className="text-xs text-muted-ink">{String(r.rate_plan)}</div> : null}
      </div>
    ),
  },
]

const FOLIO_COLS: Column[] = [
  { key: "folio", label: "Folio", render: folioLink },
  { key: "folio_type", label: "Type" },
  { key: "reservation", label: "Confirmation", render: resLink },
  { key: "guest_name", label: "Guest" },
  { key: "room", label: "Room" },
  { key: "check_out_date", label: "Departure", kind: "date" },
  { key: "balance", label: "Balance", kind: "money" },
]

const POS_COLS: Column[] = [
  { key: "outlet", label: "Outlet" },
  { key: "bill_no", label: "Bill no" },
  { key: "table_no", label: "Table" },
  { key: "room", label: "Room" },
  { key: "guest_name", label: "Guest" },
  { key: "state", label: "State" },
  { key: "amount", label: "Amount", kind: "money" },
]

const POSTING_COLS: Column[] = [
  { key: "outlet", label: "Outlet" },
  { key: "bill_no", label: "Bill no" },
  { key: "room", label: "Room" },
  { key: "bill_room", label: "Bill's room" },
  { key: "guest_name", label: "Guest" },
  { key: "folio", label: "Folio", render: folioLink },
  { key: "total", label: "Amount", kind: "money" },
]

/* --- small pieces ----------------------------------------------------------- */

function Message({ tone, children }: { tone: "info" | "warn" | "block" | "ok"; children: ReactNode }) {
  const cls = {
    info: "border-line bg-canvas text-secondary-ink",
    ok: "border-success-line bg-success-subtle text-success-ink",
    warn: "border-warning-line bg-warning-subtle text-warning-ink",
    block: "border-danger-line bg-danger-subtle text-danger-ink",
  }[tone]
  return <div className={cn("rounded-lg border px-3 py-2 text-sm", cls)}>{children}</div>
}

/** What to do about a check: usual fixes, ask the agent, or override. */
function FixHelp({ check, count, date, canOverride, tills }: { check: Check; count: number | null; date: string; canOverride: boolean; tills: ReturnType<typeof tillJoin> }) {
  const property = decodeURIComponent(useParams().property ?? "")
  const { t } = useT()
  const navigate = useNavigate()
  const fix = fixFor(check)
  if (!fix) return null
  const prompt = count === null
    ? t("For {date}, review the open front-desk tills. Show who holds each till, its expected balance, and who should count and close it.", { date })
    : t(fix.ask(count, date), askVars(check, date, count, tills))
  return (
    <div className="rounded-lg border border-line bg-surface p-3 text-sm">
      <p className="text-xs font-semibold uppercase tracking-wide text-muted-ink">
        {check.key === "open_tills" ? t("How to close front-desk tills") : t("How to clear this")}
      </p>
      <p className="mt-1 text-secondary-ink">{t(fix.why)}</p>
      <ol className="mt-2 list-decimal space-y-1 ps-5 text-secondary-ink">
        {fix.steps.map((st) => (
          <li key={st.text}>
            {t(st.text)}
            {st.to && (
              <AppLink to={st.to} className="ms-2 text-accent-ink hover:underline">
                {t(st.cta ?? "Open")} →
              </AppLink>
            )}
          </li>
        ))}
      </ol>
      {!upstreamOnly("/assistant") && <div className="mt-3 flex flex-wrap items-center gap-2">
        <Button
          variant="outline"
          className="min-h-11 px-3 text-xs md:min-h-8"
          onClick={() => navigate("/assistant", { state: { prompt, property } })}
        >
          <Sparkles className="me-1.5 size-3.5" aria-hidden />
          {t("Ask {assistant} to help")}
        </Button>
        <span className="text-xs text-muted-ink">{t("It opens the agent with this check described. You approve what it changes.")}</span>
      </div>}
      {canOverride && fix.override && <p className="mt-3 text-xs text-muted-ink">
        <span className="font-medium text-secondary-ink">{t("If you override:")}</span> {t(fix.override)}
      </p>}
    </div>
  )
}

function unverifiedOutlet(check: Check) {
  return check.unverified && (check.key === "open_tills" || check.key === "open_pos_bills")
}

function requiresFinanceOverride(check: Check) {
  return check.key === "gl_control_tieout" || check.can_override_gl_variance !== undefined
}

function isCutoffTiming(summary?: ControlTieOutSummary | null) {
  const items = reconcilingItems(summary?.reconciling_items)
  return summary?.variance_kind === "timing" && items.length > 0 &&
    items.every(item => item.reason === "consolidated_after_as_of_date" || item.reason === "later_posting_date_unconsolidated")
}

function tieOutPermitsOverride(check: Check) {
  if (check.category === "2-hard" || tieOutState(check.summary) === "merge_failed") return false
  if (check.approvable !== undefined) return check.approvable
  const summary = check.summary
  if (!summary || (summary.variance_kind == null && summary.timing_variance == null && summary.override_allowed === undefined)) return true // pre-v8
  return isCutoffTiming(summary) || (summary.override_allowed === true && summary.variance_kind === "unexplained")
}

function tillJoin(checks: Check[]) {
  const result: Record<string, {outlet?: string; user_name?: string}> = {}
  for (const row of checks.find(check => check.key === "open_tills")?.items ?? []) {
    if (row.source === "outlet" && typeof row.session === "string") {
      result[row.session] = {outlet: typeof row.outlet === "string" ? row.outlet : undefined,
        user_name: typeof row.user_name === "string" ? row.user_name : undefined}
    }
  }
  return result
}

function isHubOrSelf(to: string) {
  return matchRoutes([{ path: "/end-of-day/:property?" }], to) !== null
}

function frontDeskTillCount(check: Check) {
  return check.front_desk_count ?? check.items.filter((row) => row.source !== "outlet").length
}

function CheckBlock({
  check,
  children,
  state,
  onAck,
  locked,
}: {
  check?: Check
  children?: ReactNode
  state: EodState
  locked: boolean
  onAck: (key: string, reason: string, evidence?: string | null) => Promise<boolean>
}) {
  const { t } = useT()
  const [reason, setReason] = useState("")
  const [busy, setBusy] = useState(false)
  if (!check) return null
  const outletUnavailable = unverifiedOutlet(check)
  const ack = !outletUnavailable && state.acknowledgements.find((a) => a.key === check.key)
  const blocking = check.severity === "block" && (check.count > 0 || !!check.unverified)
  const isTillCheck = check.key === "open_tills"
  const localTillCount = isTillCheck ? frontDeskTillCount(check) : undefined
  const unknownTillBreakdown = isTillCheck && check.truncated && check.front_desk_count == null
  const cashierLinkWithoutLocalTills = localTillCount === 0 && check.resolve === "/cashier/sessions"
  const financeOverride = requiresFinanceOverride(check)
  const canAcknowledgeCheck = !financeOverride && state.can_acknowledge !== false && check.can_acknowledge !== false
  const canOverride = !outletUnavailable && (
    financeOverride
      ? (!check.unverified && check.can_override_gl_variance === true && tieOutPermitsOverride(check))
      : canAcknowledgeCheck
  )
  const minReasonLen = financeOverride ? 10 : 3
  const glState = financeOverride && check.summary ? tieOutState(check.summary) : undefined
  // Older saved checks used one accounting instruction for every variance.
  const legacyCutoff = !check.action_key && glState === "posted_cutoff" && check.summary?.category == null && check.category == null &&
    check.action === "Reconcile the control account variance in Accounting before closing the business date."
  const timing = glState === "pending_till" || glState === "pending_merge" || glState === "posted_cutoff"
  const evidenceNeeded = check.unverified || check.category === "1a"
  const timingApproval = String(check.category) === "2" && (check.approvable ?? check.summary?.approvable ?? check.can_override_gl_variance) === true
  const needsAttention = check.count > 0 || !!check.unverified
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-ink">
          {t(check.title)}{" "}
          <Badge tone={financeOverride && check.category && needsAttention ? (evidenceNeeded || timingApproval ? "amber" : "rose") : timing || glState === "unverified" || check.unverified ? "amber" : check.count === 0 ? "green" : check.severity === "block" ? "rose" : check.severity === "warn" ? "amber" : "zinc"}>
            {financeOverride && needsAttention && check.category
              ? evidenceNeeded ? t("Evidence check needed") : timingApproval ? t("Timing — Finance approval needed") : t("Variance — action required")
              : check.unverified ? t("Not verified") : check.count}
          </Badge>
        </h3>
        {check.resolve && needsAttention && !isHubOrSelf(check.resolve) && !cashierLinkWithoutLocalTills && (
          <AppLink to={check.resolve} className="text-xs text-accent-ink hover:underline">
            {t("Resolve")} →
          </AppLink>
        )}
      </div>
      {outletUnavailable && <Message tone="block">{t(check.action)}</Message>}
      {needsAttention && !outletUnavailable && !isTillCheck && (check.key !== "fx_expiry" || check.unverified) && (
        <p className="text-xs text-muted-ink">{legacyCutoff ? t("Review the invoice posted after cutoff") : t(check.action_key ?? check.action)}</p>
      )}
      {needsAttention && !outletUnavailable && localTillCount !== 0 && !state.ran && check.severity !== "info" && (
        <FixHelp tills={tillJoin(state.checks)} check={check} count={unknownTillBreakdown ? null : localTillCount ?? check.count} date={state.business_date} canOverride={canOverride} />
      )}
      {financeOverride && needsAttention && (
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 text-sm">
          {check.category && <><dt>{t("Category")}</dt><dd>{check.category}{glState && !(needsAttention && glState === "balanced") && ` · ${t(tieOutLabels[glState])}`}</dd></>}
          {check.remedy && (check.summary?.close_gate || !["2", "2-hard"].includes(String(check.category))) && <><dt>{t("Remedy")}</dt><dd>{check.remedy}</dd></>}
          {check.fingerprint && <><dt>{t("Fingerprint")}</dt><dd><code>{check.fingerprint}</code></dd></>}
        </dl>
      )}
      {children}
      {blocking && !ack && !state.ran && canOverride && (
        <div className={cn("rounded-lg border p-3", timing ? "border-warning-line bg-warning-subtle/40" : "border-danger-line bg-danger-subtle/60")}>
          <p className={cn("text-xs", timing ? "text-warning-ink" : "text-danger-ink")}>
            {glState === "pending_merge" ? t("This blocks the audit until the POS merge finishes. Finance can approve closing with the timing difference: give a note of at least 10 characters.")
              : glState === "pending_till" ? t("This blocks the audit until the till closes. Finance can approve closing with the timing difference: give a note of at least 10 characters.") : minReasonLen >= 10
              ? t("This blocks the audit. Reconcile the variance above, or override with an explanatory note of at least 10 characters if policy permits.")
              : t("This blocks the audit. Fix it above, or override it with a reason - your name and the time are recorded on the audit.")}
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <input
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder={t("Reason")}
              className="min-h-11 min-w-0 flex-1 rounded-lg border border-control bg-surface px-2 py-1.5 text-sm md:min-h-9"
            />
            <Button
              variant="outline"
              className="min-h-11 md:min-h-9"
              disabled={locked || busy || reason.trim().length < minReasonLen}
              onClick={async () => {
                setBusy(true)
                try {
                  const saved = await onAck(check.key, reason.trim(), financeOverride ? check.fingerprint ?? check.expected_evidence : undefined)
                  if (saved) setReason("")
                } finally {
                  setBusy(false)
                }
              }}
            >
              {t("Override with reason")}
            </Button>
          </div>
        </div>
      )}
      {blocking && !ack && !state.ran && !financeOverride && !outletUnavailable && !canOverride && (
        <p className="rounded-lg border border-warning-line bg-warning-subtle/40 px-3 py-2 text-xs text-warning-ink">
          {check.owns_open_till
            ? t("You can't acknowledge your own open till. Close it, or ask another night auditor.")
            : t("Overriding a blocking End of Day check needs a Night Auditor, Finance or Hotel Admin.")}
        </p>
      )}
      {ack && (
        <p className="text-xs text-muted-ink">
          {t("Acknowledged by {who} at {when}: {why}", {
            who: ack.by_name || ack.by,
            when: String(ack.at).slice(0, 16),
            why: ack.note,
          })} {ack.evidence && <code>{ack.evidence}</code>}
        </p>
      )}
    </div>
  )
}

/* --- the page ---------------------------------------------------------------- */

const SEVERITY_ORDER: Record<string, number> = { block: 0, warn: 1, info: 2 }

/** Counted cash as typed: a comma decimal works, anything else is NaN. */
const cash = (v?: string) => (v && v.trim() ? Number(v.trim().replace(/\s/g, "").replace(",", ".")) : NaN)

export default function EndOfDayWizard() {
  const { property: rawProperty = "" } = useParams()
  const property = decodeURIComponent(rawProperty)
  const syncedPropRef = useRef<string | null>(null)
  useEffect(() => {
    if (!property) return
    const changed = getCurrentProperty() !== property
    if (changed) {
      setCurrentProperty(property)
      window.dispatchEvent(new CustomEvent("kamra:property", { detail: property }))
    }
    if (syncedPropRef.current !== null && changed) {
      void loadLocale()
    }
    syncedPropRef.current = property
  }, [property])
  const loc = useLocale()
  const [params] = useSearchParams()
  const audit = params.get("audit")
  const [lastRun, setLastRun] = useState<Awaited<ReturnType<typeof runNightAudit>> | null>(null)
  return <WizardSession key={JSON.stringify([property, audit])} property={property} audit={audit} loc={loc}
    runOut={audit && lastRun?.audit === audit ? lastRun : null} onRun={setLastRun} />
}

function WizardSession({ property, audit, loc, runOut, onRun }: {
  property: string
  audit: string | null
  loc: ReturnType<typeof useLocale>
  runOut: Awaited<ReturnType<typeof runNightAudit>> | null
  onRun: (result: Awaited<ReturnType<typeof runNightAudit>>) => void
}) {
  const { t } = useT()
  const navigate = useNavigate()
  const mounted = useRef(true)
  const runAuditLockRef = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const [, setParams] = useSearchParams()
  const { withPin } = useCashierAuth()

  const [state, setState] = useState<EodState | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [notes, setNotes] = useState("")
  const [counted, setCounted] = useState<Record<string, string>>({})
  const [closing, setClosing] = useState(false)
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [overrideOpen, setOverrideOpen] = useState(false)
  const [overrideErr, setOverrideErr] = useState<string | null>(null)
  const [staleConflict, setStaleConflict] = useState<{ expectedDate: string; refusal: DayCloseRefusal } | null>(null)
  const [lockBusy, setLockBusy] = useState(false)

  const load = useCallback(async (refusal?: string, keepNotesFor?: EodState) => {
    try {
      const s = await eodSession(property, audit)
      if (!mounted.current || s.property !== property || (audit && s.audit !== audit)) return
      setState(s)
      if (!keepNotesFor || s.property !== keepNotesFor.property || s.business_date !== keepNotesFor.business_date) {
        setNotes(s.notes ?? "")
      }
      setErr(refusal ?? null)
    } catch (e) {
      setErr(refusal ?? serverError(e))
    }
  }, [property, audit])
  useEffect(() => {
    void load()
  }, [load])

  // check-out opens the guided check-out sheet (settle, credit, invoice)
  const [checkingOut, setCheckingOut] = useState<string | null>(null)
  const [checkingIn, setCheckingIn] = useState<string | null>(null)
  const [markingNoShow, setMarkingNoShow] = useState<string | null>(null)

  const mutationPending = !!busy || closing

  function reviewError(error: unknown) {
    const message = serverError(error)
    return message.includes("HSP-NA-GL-003")
      ? message + " " + t("Review the five control buckets below to identify which account has a variance.")
      : message
  }

  async function act(label: string, fn: () => Promise<unknown>) {
    if (mutationPending) return false
    setBusy(label)
    setErr(null)
    let refusal: string | undefined
    try {
      await fn()
      return true
    } catch (e) {
      refusal = reviewError(e)
      setErr(refusal)
      return false
    } finally {
      // reload either way: a loop that stopped half way still changed things
      await load(refusal)
      setBusy(null)
    }
  }

  const ack = (key: string, reason: string, evidence?: string | null) =>
    state?.property === property
      ? act("ack", () => eodAcknowledge(state.property, key, reason, evidence, state.business_date))
      : Promise.resolve(false)

  const pendingNotes = useRef<{ property: string; date: string; notes: string; saved: Promise<void> } | null>(null)
  function saveNotes() {
    if (!state || state.property !== property || state.ran) return
    const date = state.business_date
    const pending = pendingNotes.current
    if (pending?.property === property && pending.date === date && pending.notes === notes) return pending.saved
    if (!pending && notes === (state.notes ?? "")) return
    // Blur and Close can arrive together. Queue edits in order and await the same save.
    const saved = (pending?.saved ?? Promise.resolve()).catch(() => {}).then(async () => {
      await eodProgress(state.property, { notes, business_date: date })
      setState(s => s?.property === state.property && s?.business_date === date ? { ...s, notes } : s)
    }).finally(() => {
      if (pendingNotes.current?.saved === saved) pendingNotes.current = null
    })
    pendingNotes.current = { property, date, notes, saved }
    return saved
  }

  async function runAudit(override?: EarlyCloseOverridePayload) {
    if (!state || state.property !== property || mutationPending || runAuditLockRef.current) return
    if (override ? !canOpenEarlyOverride : !canClose) return
    runAuditLockRef.current = true
    if (!override) setConfirmOpen(false)
    setClosing(true)
    setErr(null)
    setLockBusy(false)
    setOverrideErr(null)
    try {
      await saveNotes()
      if (!mounted.current) return
      // Older outlet gates read the approved cutoff and till keys from the request.
      const cutoff = isCutoffTiming(glTieOutCheck?.summary)
        ? state.acknowledgements.find(a => a.key === "gl_control_tieout" && a.gl_variance_override)
        : undefined
      const acknowledge = ["gl_control_tieout"]
      const tills = state.checks.find(c => c.key === "open_tills")
      if (reconcilingItems(glTieOutCheck?.summary?.reconciling_items).some(item => item.till) &&
          (tills?.severity === "warn" || acked.has("open_tills"))) acknowledge.push("open_tills")
      const out = await runNightAudit(state.property, {
        business_date: state.business_date,
        expected_business_date: state.business_date,
        ...(cutoff && { acknowledge, note: cutoff.note,
          expected_evidence: glTieOutCheck?.fingerprint ?? glTieOutCheck?.expected_evidence ?? undefined }),
        ...(override && {
          early_close_override: 1 as const,
          early_close_reason_code: override.reasonCode,
          early_close_rationale: override.rationale,
          confirm_business_date: override.confirmBusinessDate,
        }),
      })
      if (!mounted.current) return
      setOverrideOpen(false)
      onRun(out)
      if (out.audit) {
        if (out.audit === audit) await load()
        else {
          setState(null)
          setParams({ audit: out.audit })
        }
      }
    } catch (e) {
      if (!mounted.current) return
      const parsedRefusal = parseDayCloseRefusal(e)
      if (isDateConflictRefusal(parsedRefusal)) {
        setOverrideOpen(false)
        setStaleConflict({ expectedDate: state.business_date, refusal: parsedRefusal! })
        return
      }
      if (isLockBusyRefusal(parsedRefusal)) {
        setOverrideOpen(false)
        setLockBusy(true)
        return
      }
      const refusal = reviewError(e)
      if (override && (parsedRefusal?.rule_id === "HSP-NA-014" || parsedRefusal?.rule_id === "HSP-NA-018")) {
        setOverrideErr(refusal)
        return
      }
      setOverrideOpen(false)
      setErr(refusal)
      await load(refusal, notes !== (state.notes ?? "") ? state : undefined)
    } finally {
      runAuditLockRef.current = false
      if (mounted.current) setClosing(false)
    }
  }

  async function recoverStuck() {
    if (!state || state.property !== property || mutationPending) return
    const expectedBd = state.stuck_date?.business_date || state.business_date
    setBusy("recover")
    setErr(null)
    setLockBusy(false)
    try {
      await recoverStuckBusinessDate(property, expectedBd)
      if (!mounted.current) return
      setParams({})
      await load()
    } catch (e) {
      if (!mounted.current) return
      const parsedRefusal = parseDayCloseRefusal(e)
      if (isDateConflictRefusal(parsedRefusal)) {
        setStaleConflict({ expectedDate: expectedBd, refusal: parsedRefusal! })
        return
      }
      if (isLockBusyRefusal(parsedRefusal)) {
        setLockBusy(true)
        return
      }
      const refusal = reviewError(e)
      setErr(refusal)
      await load(refusal)
    } finally {
      if (mounted.current) setBusy(null)
    }
  }

  if (err && state?.property !== property)
    return <p className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">{translate(err)}</p>
  if (!state || state.property !== property) return <p className="text-sm text-muted-ink">{t("Preparing the night audit…")}</p>

  const acked = new Set(state.acknowledgements.map((a) => a.key))
  for (const check of state.checks) {
    if (unverifiedOutlet(check)) acked.delete(check.key)
  }
  const glTieOutCheck = state.checks.find((c) => c.key === "gl_control_tieout")
  const savedGlApproval = state.acknowledgements.some(a => a.key === "gl_control_tieout" && a.gl_variance_override)
  const cutoffCloseBlocked = !savedGlApproval && glTieOutCheck?.summary?.status === "Variance" && isCutoffTiming(glTieOutCheck?.summary) && glTieOutCheck?.can_override_gl_variance !== true
  const open = (c: Check) => (cutoffCloseBlocked && c === glTieOutCheck) ||
    ((c.count > 0 || !!c.unverified) && c.severity !== "info" && !acked.has(c.key))
  const blockers = state.checks.filter(c => c.severity === "block" && open(c))
  const ownerBlocker = blockers.find(requiresFinanceOverride)
  const awaitingGlApproval = ownerBlocker && ownerBlocker.gl_override_policy_enabled !== false && !ownerBlocker.unverified && tieOutPermitsOverride(ownerBlocker) && (
    ownerBlocker.approvable === true || ownerBlocker.can_override_gl_variance || (cutoffCloseBlocked && !ownerBlocker.has_cutoff_close_role)
  )
  const balancedGlTieOut =
    !ownerBlocker && glTieOutCheck?.summary && glTieOutCheck.summary.in_balance === true && glTieOutCheck.summary.status === "Balanced"
      ? glTieOutCheck.summary
      : null
  const needs = state.checks
    .filter(open)
    .sort((a, b) => (SEVERITY_ORDER[a.severity] ?? 3) - (SEVERITY_ORDER[b.severity] ?? 3))
  const otherNeeds = needs.filter(c => c !== ownerBlocker)
  const counted_ = state.checks.filter((c) => c.severity !== "info")
  const clearN = counted_.length - needs.length
  const clear = counted_.filter((c) => c !== ownerBlocker && c.count === 0 && !c.unverified)
  const fyi = state.checks.filter(c => !open(c) && (
    (c.severity === "info" && (c.count > 0 || !!c.summary?.close_gate)) || (c.count > 0 && acked.has(c.key))
  ))
  const windowState = effectiveCloseWindowState(state)
  const cw = state.close_window ?? null
  const propDate = state.property_date || extractLocalDate(state.property_now) || state.server_date
  const nextBusinessDate = addCivilDays(state.business_date, 1)
  const warningsCount = needs.filter((c) => c.severity === "warn").length
  const closeAllowedByRole = state.can_close !== false
  const windowAllowsNormalClose = windowState === "eligible" || windowState === "catching_up"
  const canClose = !state.ran && windowAllowsNormalClose && !state.stuck_date && blockers.length === 0 && closeAllowedByRole
  const showEarlyOverrideCta =
    !state.ran &&
    windowState === "early_override_eligible" &&
    cw?.early_close_override_allowed === true
  const canOpenEarlyOverride = showEarlyOverrideCta && closeAllowedByRole && blockers.length === 0
  const isEarlyState = windowState === "early_blocked" || windowState === "early_override_eligible"
  const eligibleTimeOnly = extractLocalTime(cw?.eligible_at_local) || cw?.earliest_manual_close_time || ""
  const eligibleDate = extractLocalDate(cw?.eligible_at_local)
  const eligibleLabel =
    eligibleDate && eligibleDate !== state.business_date && eligibleTimeOnly
      ? `${fmtDay(eligibleDate)} ${eligibleTimeOnly}`
      : eligibleTimeOnly || "—"
  const cooldownActive = Boolean(
    cw?.cooldown_until_local &&
    (cw.cooldown_until_utc && state.property_now_utc
      ? Date.parse(cw.cooldown_until_utc) > Date.parse(state.property_now_utc)
      : Date.parse(cw.cooldown_until_local) > Date.parse(state.property_now)),
  )
  const cooldownDate = extractLocalDate(cw?.cooldown_until_local)
  const cooldownTimeOnly = extractLocalTime(cw?.cooldown_until_local)
  const cooldownLabel =
    cooldownDate && cooldownDate !== state.business_date && cooldownTimeOnly
      ? `${fmtDay(cooldownDate)} ${cooldownTimeOnly}`
      : cooldownTimeOnly || "—"
  const autoNextDate = extractLocalDate(cw?.auto_audit_next_run_local)
  const autoNextTime = extractLocalTime(cw?.auto_audit_next_run_local)
  const autoNextLabel =
    cw?.auto_audit_enabled && autoNextDate && autoNextTime
      ? `${fmtDay(autoNextDate)} ${autoNextTime}`
      : cw?.auto_audit_enabled && cw.auto_audit_next_run_local
        ? cw.auto_audit_next_run_local
        : null
  const showGateStrip =
    !state.ran &&
    (isEarlyState || windowState === "future_blocked" || (windowState === "catching_up" && cw !== null))
  const closeDescribedBy =
    [
      ownerBlocker ? "audit-blocker-owner" : null,
      !closeAllowedByRole ? "audit-close-role" : null,
      isEarlyState || windowState === "future_blocked" ? "audit-close-window-gate" : null,
    ]
      .filter(Boolean)
      .join(" ") || undefined
  const wizardCurrency = state.currency || loc.currency || undefined
  const wizardSymbol =
    state.currency_symbol !== undefined
      ? state.currency_symbol
      : !wizardCurrency || wizardCurrency === loc.currency
        ? loc.currency_symbol
        : `${wizardCurrency} `
  const wizardMoney = (n: unknown) => money(n, wizardCurrency)

  /* each check's list and its buttons, under the check's heading */
  const body = (c: Check): ReactNode => {
    const items = c.items ?? []
    if (unverifiedOutlet(c) && !items.length) return null
    if (isChargesOutsideStayCheck(c)) {
      const orphanCols: (Omit<Column, "key"> & { key: keyof ChargeOutsideStayItem })[] = [
        { key: "room", label: "Room" },
        { key: "guest_name", label: "Guest" },
        { key: "reservation", label: "Confirmation", render: resLink },
        { key: "folio", label: "Folio", render: folioLink },
        { key: "stay_date", label: "Date", kind: "date" },
        { key: "charge_type", label: "Type" },
        { key: "amount", label: "Amount", kind: "money" },
      ]
      return (
        <StepTable
          currency={wizardCurrency}
          cols={orphanCols}
          rows={items}
          empty={translate("No billed nights outside their stay dates.")}
        />
      )
    }
    switch (c.key) {
      case "fx_expiry":
        if (!items.length) return null
        return <StepTable rows={items} cols={[
          { key: "currency", label: "Currency", render: row =>
            <AppLink className="text-accent-ink underline" to={"/cashier/fx?currency=" + encodeURIComponent(String(row.currency))}>
              {String(row.currency)}
            </AppLink> },
          { key: "valid_through", label: "Valid until", kind: "date" },
          { key: "message", label: "Action", render: row =>
            t("Finance must approve a new {currency}→{home} book rate before {date}", {
              currency: String(row.currency), home: String(row.home_currency), date: String(row.next_business_date),
            }) },
        ]} />
      case "missing_posting_fx":
        return <StepTable cols={[{ key: "reservation", label: "Reservation" }, { key: "currency", label: "Currency",
          render: r => <AppLink className="text-accent-ink underline" to={"/cashier/fx?currency=" + encodeURIComponent(String(r.currency))}>{String(r.currency)}</AppLink> },
          { key: "date", label: "Date" }, { key: "status", label: "Status", render: r => t(String(r.status)) }]}
          rows={items} empty={t("No missing posting rates.")} />
      case "arrivals_pending":
        return (
          <StepTable
            currency={wizardCurrency}
            cols={[
              ...arrivalCols(wizardCurrency),
              { key: "eta", label: "ETA" },
              {
                key: "policy",
                label: "No-show policy",
                render: (r) => (
                  <span className={r.outcome === "no_show" ? "text-danger-ink" : "text-warning-ink"}>
                    {t(String(r.policy))}
                    {Number(r.fee_amount) > 0 ? ` · ${wizardSymbol}${wizardMoney(r.fee_amount)}` : ""}
                  </span>
                ),
              },
            ]}
            rows={items}
            empty={translate("Every arrival is checked in.")}
            actions={(r) =>
              state.ran ? null : (
                <div className="flex flex-col items-stretch gap-1.5 md:gap-1">
                  <Button variant="outline" className="min-h-11 px-3 text-xs md:min-h-7 md:px-2"
                    disabled={mutationPending} onClick={() => setCheckingIn(String(r.reservation))}>
                    {t("Check in")}
                  </Button>
                  <Button variant="ghost" className="min-h-11 px-3 text-xs text-danger-ink md:min-h-7 md:px-2" disabled={mutationPending}
                    onClick={() => setMarkingNoShow(String(r.reservation))}>
                    {t("Mark no-show")}
                  </Button>
                </div>
              )
            }
          />
        )
      case "departures_due": {
        const zero = items.filter((r) => Math.abs(Number(r.balance ?? 0)) <= zeroBalanceEps(wizardCurrency))
        return (
          <>
            {!state.ran && zero.length > 0 && (
              <div className="flex justify-end">
                <Button variant="outline" className="min-h-11 md:min-h-9" disabled={mutationPending}
                  onClick={() =>
                    act("bulk", () =>
                      withPin(async (pin) => {
                        for (const r of zero)
                          await call("kamra.ledger.quick_checkout", { reservation: r.reservation, pin })
                      }),
                    )
                  }>
                  {t("Quick check out {n} zero-balance departures", { n: zero.length })}
                </Button>
              </div>
            )}
            <StepTable
              currency={wizardCurrency}
              cols={STAY_COLS}
              rows={items}
              empty={translate("Every departure is checked out.")}
              actions={(r) =>
                state.ran ? null : (
                  <div className="flex flex-wrap justify-end gap-1.5 md:gap-1">
                    <Button variant="outline" className="min-h-11 px-3 text-xs md:min-h-7 md:px-2" disabled={mutationPending}
                      onClick={() => setCheckingOut(String(r.reservation))}>
                      {t("Check out")}
                    </Button>
                    <Button variant="ghost" className="min-h-11 px-3 text-xs md:min-h-7 md:px-2"
                      onClick={() => navigate(`/reservations?q=${encodeURIComponent(String(r.reservation))}`)}>
                      {t("Extend stay")}
                    </Button>
                  </div>
                )
              }
            />
          </>
        )
      }
      case "high_balance":
        return (
          <>
            {c.enabled && (
              <p className="text-xs text-muted-ink">{t("Threshold {cur}{n}", { cur: wizardSymbol, n: wizardMoney(c.threshold) })}</p>
            )}
            <StepTable currency={wizardCurrency} cols={FOLIO_COLS} rows={items} empty={translate("No in-house folio is over the threshold.")} />
          </>
        )
      case "departed_balances":
        return <StepTable currency={wizardCurrency} cols={FOLIO_COLS} rows={items} empty={translate("No balances on departed stays.")} />
      case "credit_limit":
        return c.unverified ? (
          <Message tone="warn">{t("Not verified")} — {t(c.action)}</Message>
        ) : (
          <StepTable
            currency={wizardCurrency}
            cols={[
              { key: "company", label: "Company" },
              { key: "credit_limit", label: "Credit limit", kind: "money" },
              { key: "ar_balance", label: "AR balance", kind: "money" },
              { key: "in_house", label: "In-house folios", kind: "money" },
              { key: "exposure", label: "Exposure", kind: "money" },
              { key: "over_by", label: "Over by", kind: "money" },
            ]}
            rows={items}
            empty={translate("No company is over its credit limit.")}
          />
        )
      case "overdue_ar":
        return c.unverified ? (
          <Message tone="warn">{t("Not verified")} — {t(c.action)}</Message>
        ) : (
          <StepTable
            currency={wizardCurrency}
            cols={[
              { key: "company", label: "Company" },
              { key: "credit_days", label: "Terms (days)" },
              { key: "oldest_due_date", label: "Oldest due", kind: "date" },
              { key: "d1_30", label: "1-30 days", kind: "money" },
              { key: "d31_60", label: "31-60", kind: "money" },
              { key: "d61_90", label: "61-90", kind: "money" },
              { key: "d90p", label: "90+", kind: "money" },
              { key: "overdue", label: "Overdue", kind: "money" },
            ]}
            rows={items}
            empty={translate("No company has an overdue bill.")}
          />
        )
      case "gl_control_tieout":
        if (c.severity === "info" && c.summary?.close_gate) return <p>{t(c.action)}</p>
        if (c.unverified && !c.summary) {
          return <Message tone="block">{t("Control Tie-Out: Not verified")} — {t(c.action_key ?? c.action)}</Message>
        }
        return c.severity !== "info" && (
          <ControlTieOutCard tieout={c.summary ?? null} blockedCategory={c.unverified ? "1a" : c.count ? c.category : undefined} currency={wizardCurrency} symbol={wizardSymbol} tills={tillJoin(state.checks)} actions />
        )
      case "open_pos_bills":
        return <StepTable currency={wizardCurrency} cols={POS_COLS} rows={items} empty={c.unverified ? undefined : translate("Every outlet bill is settled.")} />
      case "pos_room_postings":
        if (c.unverified) return null // CheckBlock displays the provider warning.
        return (
          <>
            {(c.mismatches ?? 0) > 0 && (
              <Message tone="warn">{t("{n} bill(s) were taken for a different room than the folio they posted to.", { n: c.mismatches! })}</Message>
            )}
            <StepTable
              currency={wizardCurrency}
              cols={[
                ...POSTING_COLS,
                {
                  key: "room_mismatch",
                  label: "Check",
                  render: (r) => (r.room_mismatch ? <Badge tone="rose">{t("Wrong room?")}</Badge> : ""),
                },
              ]}
              rows={items}
              empty={translate("No outlet bills were posted to rooms today.")}
            />
          </>
        )
      case "rate_variance":
        return (
          <StepTable
            currency={wizardCurrency}
            cols={[
              { key: "room", label: "Room" },
              { key: "guest_name", label: "Guest" },
              { key: "reservation", label: "Confirmation", render: resLink },
              { key: "expected", label: "Booked rate", kind: "money" },
              { key: "posted", label: "Posted", kind: "money" },
              { key: "difference", label: "Difference", kind: "money" },
              { key: "manual", label: "Manual", render: (r) => (r.manual ? t("Yes") : t("No")) },
              { key: "folio", label: "Folio", render: folioLink },
            ]}
            rows={items}
            empty={translate("Every room night posted so far matches its booked rate.")}
          />
        )
      case "zero_rate":
        return <StepTable currency={wizardCurrency} cols={STAY_COLS} rows={items} empty={translate("No zero-rate rooms tonight.")} />
      case "room_status":
        return (
          <StepTable
            cols={[
              { key: "room", label: "Room" },
              { key: "front_office", label: "Front office" },
              { key: "room_board", label: "Room board" },
              { key: "housekeeping_status", label: "Housekeeping" },
              { key: "guest_name", label: "Guest" },
              { key: "issue", label: "Issue", render: (r) => t(String(r.issue)) },
            ]}
            rows={items}
            empty={translate("Front office and the room board agree.")}
          />
        )
      case "vacant_rooms":
        return (
          <StepTable
            cols={[
              { key: "room", label: "Room" },
              { key: "room_type", label: "Room type" },
              { key: "housekeeping_status", label: "Housekeeping" },
              { key: "room_board", label: "Room board" },
            ]}
            rows={items}
            empty={translate("No vacant rooms.")}
          />
        )
      case "open_tills": {
        const blind = !!state.blind_count
        const localCount = frontDeskTillCount(c)
        const mayHaveOutletTills = c.front_desk_count == null
          ? c.truncated || items.some(row => row.source === "outlet")
          : c.count > localCount
        const instruction = !mayHaveOutletTills ? t(c.action) : localCount === 0
          ? t("Close outlet tills in the outlet POS.")
          : t("Close outlet tills in the outlet POS. Count and close local tills here.")
        return (
          <StepTable
            currency={wizardCurrency}
            guidance={(shown) => {
              if (c.unverified) return null
              const listUrl = mayHaveOutletTills && !shown.some(row => row.source === "outlet") && outletTillUrl()
              return (
                <p className="px-3 pt-2 text-xs text-muted-ink">
                  {instruction}
                  {listUrl && (
                    <a href={listUrl} className="ms-2 text-accent-ink underline">
                      {t("Close in outlet POS")} <span aria-hidden="true">↗</span>
                    </a>
                  )}
                </p>
              )
            }}
            cols={[
              { key: "cashier_id", label: "Cashier", render: (r) => String(r.cashier_id || r.user_name || r.user || r.outlet || r.terminal || r.session || "") },
              { key: "business_date", label: "Business date", kind: "date" },
              { key: "opened_at", label: "Opened", render: (r) => String(r.opened_at ?? "").slice(0, 16) },
              { key: "opening_float", label: "Float", kind: "money" },
              { key: "transactions", label: "Transactions", kind: "num" },
              ...(blind ? [] : [{ key: "cash_taken", label: "Cash taken", kind: "money" as const }]),
            ]}
            rows={items}
            empty={c.unverified ? undefined : translate("Every till is closed.")}
            actions={(r) => {
              if (state.ran) return null
              if (r.source === "outlet") {
                const url = outletTillUrl(typeof r.session === "string" ? r.session : undefined)
                return url
                  ? <a href={url} className="text-xs text-accent-ink underline">{t("Close in outlet POS")} <span aria-hidden="true">↗</span></a>
                  : <span className="text-xs text-muted-ink">{t("Close in outlet POS")}</span>
              }
              return (
                <div className="flex flex-wrap items-center justify-end gap-1.5 md:gap-1">
                  <input
                    inputMode="decimal"
                    aria-label={t("Counted cash")}
                    placeholder={t("Counted cash")}
                    value={counted[String(r.session)] ?? ""}
                    onChange={(e) => setCounted((m) => ({ ...m, [String(r.session)]: e.target.value }))}
                    className="min-h-11 w-full rounded-md border border-control px-2 text-xs md:min-h-7 md:w-28"
                  />
                  <Button variant="outline" className="min-h-11 px-3 text-xs md:min-h-7 md:px-2"
                    disabled={mutationPending || !Number.isFinite(cash(counted[String(r.session)]))}
                    onClick={() =>
                      act("close", () =>
                        withPin((pin) =>
                          call("kamra.cashier.close_session", {
                            session: r.session,
                            counted_cash: cash(counted[String(r.session)]),
                            notes: "Closed at Night Audit",
                            pin,
                          }),
                        ),
                      )
                    }>
                    {t("Count and close")}
                  </Button>
                </div>
              )
            }}
          />
        )
      }
      default:
        return items.length ? (
          <StepTable cols={Object.keys(items[0]).slice(0, 6).map((key) => ({ key, label: key }))} rows={items} />
        ) : null
    }
  }

  const checkCard = (c: Check) => (
    <Card key={c.key} className="p-4">
      <CheckBlock check={c} state={state} onAck={ack} locked={mutationPending}>
        {!state.ran && ["open_pos_bills","credit_limit"].includes(c.key) && <p className="text-xs text-muted-ink">{t("as at print time")}</p>}
        {body(c)}
      </CheckBlock>
    </Card>
  )

  const tillsTable = state.sessions.length > 0 && (
    <DataTable
      dense
      exportName={`tills-${state.business_date}`}
      cols={state.blind_count ? sessionCols().filter((x) => x.key !== "expected_cash" && x.key !== "variance") : sessionCols()}
      rows={state.sessions}
      empty={translate("No cashier sessions on this business date.")}
    />
  )

  return (
    <PackMoney.Provider value={{ currency: wizardCurrency, symbol: wizardSymbol }}>
    <div className="mx-auto max-w-6xl space-y-4">
      {markingNoShow && (
        <NoShowDialog
          reservation={markingNoShow}
          onClose={() => setMarkingNoShow(null)}
          onDone={() => {
            setMarkingNoShow(null)
            void load()
          }}
        />
      )}
      {checkingIn && (
        <CheckInDialog
          reservation={checkingIn}
          onClose={() => setCheckingIn(null)}
          onDone={() => {
            setCheckingIn(null)
            void load()
          }}
        />
      )}
      {checkingOut && (
        <CheckOutDialog
          reservation={checkingOut}
          onClose={() => setCheckingOut(null)}
          onDone={() => {
            setCheckingOut(null)
            void load()
          }}
          onOpenReservation={(name) => setCheckingOut(name)}
        />
      )}
      {confirmOpen && (
        <ConfirmCloseDialog
          propertyName={state.property_name || state.property}
          businessDate={state.business_date}
          nextBusinessDate={nextBusinessDate}
          propertyNow={state.property_now}
          warningsCount={warningsCount}
          overriddenBlockersCount={state.acknowledgements.length}
          busy={closing}
          onCancel={() => setConfirmOpen(false)}
          onConfirm={() => void runAudit()}
        />
      )}
      {overrideOpen && cw && (
        <EarlyCloseOverrideDialog
          key={state.business_date}
          businessDate={state.business_date}
          nextBusinessDate={nextBusinessDate}
          propertyDate={propDate}
          propertyNow={state.property_now}
          closeWindow={cw}
          busy={closing}
          error={overrideErr}
          onCancel={() => {
            setOverrideOpen(false)
            setOverrideErr(null)
          }}
          onSubmit={(payload) => void runAudit(payload)}
        />
      )}
      {staleConflict && (
        <StaleDateConflictDialog
          expectedBusinessDate={staleConflict.expectedDate}
          refusal={staleConflict.refusal}
          onInspectPack={(auditId) => {
            setStaleConflict(null)
            navigate(`/end-of-day/pack/${encodeURIComponent(auditId)}`)
          }}
          onReload={() => {
            setStaleConflict(null)
            void load()
          }}
        />
      )}

      <div className="flex flex-wrap items-end justify-between gap-3 print:hidden">
        <div>
          <Link to="/end-of-day" className="inline-flex min-h-11 items-center gap-1 text-xs text-muted-ink hover:text-ink md:min-h-0">
            <ArrowLeft className="size-3.5 rtl:rotate-180" aria-hidden />
            {t("Night Audit")}
          </Link>
          <h1 className="text-xl font-semibold text-ink">
            {state.ran
              ? t("{d} closed", { d: fmtDay(state.business_date) })
              : t("Close {d}", { d: fmtDay(state.business_date) })}
          </h1>
          <p className="text-sm text-muted-ink">
            {state.property_name} · {t("property time {now}", { now: state.property_now.slice(11, 16) })}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Badge
            tone={
              windowState === "stuck_date"
                ? "rose"
                : state.ran
                  ? "green"
                  : windowState === "future_blocked"
                    ? "rose"
                    : blockers.length
                      ? "rose"
                      : isEarlyState || windowState === "catching_up" || needs.length
                        ? "amber"
                        : "green"
            }
          >
            {windowState === "stuck_date" ? (
              t("Date stuck")
            ) : state.ran ? (
              t("Closed")
            ) : windowState === "future_blocked" ? (
              <>
                <TriangleAlert className="me-1 size-3" aria-hidden />
                {t("Future date")}
              </>
            ) : blockers.length ? (
              <>
                <TriangleAlert className="me-1 size-3" aria-hidden />
                {t("{n} to look at", { n: needs.length })}
              </>
            ) : isEarlyState ? (
              <>
                <TriangleAlert className="me-1 size-3" aria-hidden />
                {t("Opens {time}", { time: eligibleTimeOnly || eligibleLabel })}
              </>
            ) : windowState === "catching_up" && cw ? (
              t("Catching up")
            ) : needs.length ? (
              <>
                <TriangleAlert className="me-1 size-3" aria-hidden />
                {t("{n} to look at", { n: needs.length })}
              </>
            ) : (
              <>
                <CheckCircle2 className="me-1 size-3" aria-hidden />
                {t("Ready")}
              </>
            )}
          </Badge>
          {showEarlyOverrideCta && (
            <Button
              type="button"
              variant="outline"
              className="min-h-11 md:min-h-9"
              disabled={mutationPending || !canOpenEarlyOverride}
              onClick={() => {
                setOverrideErr(null)
                setOverrideOpen(true)
              }}
            >
              {t("Early Close (Admin Override)…")}
            </Button>
          )}
          {!state.ran && (
            <Button
              className="min-h-11 md:min-h-9"
              disabled={mutationPending || !canClose}
              onClick={() => setConfirmOpen(true)}
              aria-describedby={closeDescribedBy}
            >
              {closing ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <MoonStar className="size-4" aria-hidden />}
              {closing ? t("Posting…") : ownerBlocker?.category && !awaitingGlApproval ? t("Close blocked — GL tie-out") : t("Close {d}", { d: fmtDay(state.business_date) })}
            </Button>
          )}
        </div>
      </div>

      {!state.ran && cw?.recently_closed && state.last_closed_audit && (
        <div className="print:hidden">
          <RecentlyClosedStrip
            audit={state.last_closed_audit}
            currentBusinessDate={state.business_date}
            currency={wizardCurrency}
            currencySymbol={wizardSymbol}
            onInspectPack={(auditId) => navigate(`/end-of-day/pack/${encodeURIComponent(auditId)}`)}
          />
        </div>
      )}

      {showGateStrip && (
        <div
          id="audit-close-window-gate"
          role={windowState === "future_blocked" || isEarlyState ? "alert" : "status"}
          className={cn(
            "flex items-start gap-2.5 rounded-lg border px-3.5 py-2.5 text-sm print:hidden",
            windowState === "future_blocked"
              ? "border-danger-line bg-danger-subtle text-danger-ink"
              : isEarlyState
                ? "border-warning-line bg-warning-subtle text-warning-ink"
                : "border-sky-200 bg-sky-50 text-sky-900 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-100",
          )}
        >
          {windowState === "catching_up" ? (
            <Info className="mt-0.5 size-4 shrink-0" aria-hidden />
          ) : (
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          )}
          <div className="min-w-0 flex-1 space-y-1">
            {windowState === "catching_up" && (
              <p>
                {t("Business date {bd} is behind today ({prop_date}). Close when checks are clear.", {
                  bd: fmtDay(state.business_date),
                  prop_date: fmtDay(propDate),
                })}
              </p>
            )}
            {windowState === "future_blocked" && (
              <p>
                {t("Business date {bd} is ahead of property date {prop_date}. It cannot be closed until that day begins.", {
                  bd: fmtDay(state.business_date),
                  prop_date: fmtDay(propDate),
                })}
              </p>
            )}
            {isEarlyState && (
              <>
                <p>
                  {cooldownActive
                    ? t("Too early to close {bd} — normal close window opens at {eligible} (post-close cooldown active until {cooldown}).", {
                        bd: fmtDay(state.business_date),
                        eligible: eligibleLabel,
                        cooldown: cooldownLabel,
                      })
                    : t("Too early to close {bd} — normal close window opens at {eligible}.", {
                        bd: fmtDay(state.business_date),
                        eligible: eligibleLabel,
                      })}
                </p>
                {autoNextLabel && <p>{t("Next automatic night audit: {at}.", { at: autoNextLabel })}</p>}
                {showEarlyOverrideCta && (
                  <p>{t("Authorized Finance or Hotel Admin override is available for emergencies.")}</p>
                )}
              </>
            )}
          </div>
        </div>
      )}

      {!state.ran && !closeAllowedByRole && (
        <div id="audit-close-role" className="print:hidden">
          <Message tone="block">{t("Closing the day needs a Night Auditor on this hotel.")}</Message>
        </div>
      )}

      {!state.ran && ownerBlocker && (
        <div id="audit-blocker-owner" className="print:hidden">
          <Message tone="block">
            {awaitingGlApproval ? t("Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed.") : <>
              <strong>{t(ownerBlocker.title)}</strong>{" — "}
              {ownerBlocker.unverified
                ? t("Accounting GL control tie-out is unverified and blocks closing until control accounts are configured and verified.")
                : !tieOutPermitsOverride(ownerBlocker)
                  ? t("Reconcile the variance before closing.")
                  : ownerBlocker.gl_override_policy_enabled === false
                    ? t("Variance overrides are disabled for this property.")
                    : t("Finance or Hotel Admin can override this variance only when property policy allows it.")}
            </>}
          </Message>
        </div>
      )}
      {ownerBlocker && !state.ran && checkCard(ownerBlocker)}
      {state.stuck_date && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink print:hidden">
          <p>
            {t("The night audit already closed {d}, but the business date did not move. Advance it without posting again.", {
              d: fmtDay(state.stuck_date.business_date),
            })}
          </p>
          {state.can_recover && <Button
            variant="outline"
            className="min-h-11 md:min-h-9"
            disabled={mutationPending}
            onClick={() => void recoverStuck()}
          >
            {busy === "recover" ? t("Saving…") : t("Advance date")}
          </Button>}
        </div>
      )}
      {lockBusy && (
        <div
          role="alert"
          data-testid="eod-lock-busy-notice"
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning-line bg-warning-subtle px-3.5 py-2.5 text-sm text-warning-ink print:hidden"
        >
          <div className="flex min-w-0 flex-1 items-start gap-2">
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
            <p className="min-w-0 flex-1">
              {t("Another night audit operation is already in progress for this property. Wait a moment and reload End of Day.")}
            </p>
          </div>
          <Button
            type="button"
            variant="outline"
            className="shrink-0 bg-surface text-ink"
            disabled={mutationPending}
            onClick={() => {
              setLockBusy(false)
              void load()
            }}
          >
            {t("Reload")}
          </Button>
        </div>
      )}
      {err && <p className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink print:hidden">{translate(err)}</p>}

      {state.ran ? (
        <>
          <Message tone="ok">
            {runOut?.already_ran
              ? t("This audit was already closed. The business date is now {next}.", { next: fmtDay(runOut.next_business_date) })
              : runOut?.amount_posted != null ? t("Posted {n} room nights, {pkg} package splits, {fc} fixed charges ({amount}), {ns} no-shows. The business date is now {next}.", {
                  n: Number(runOut.room_charges_posted ?? 0),
                  pkg: Number(runOut.package_elements_posted ?? 0),
                  fc: Number(runOut.fixed_charges_posted ?? 0),
                  amount: `${wizardSymbol}${wizardMoney(runOut.amount_posted)}`,
                  ns: Number(runOut.no_shows_flagged ?? 0),
                  next: fmtDay(runOut.next_business_date),
                })
              : t("Room and tax were posted and the business date rolled.")}
          </Message>
          {runOut && (!runOut.already_ran || runOut.room_charges_posted != null || runOut.fixed_charges_posted != null) && (
            <AuditSummaryCard currency={wizardCurrency} currencySymbol={wizardSymbol} summary={runOut} />
          )}
          {state.prechecks_source === "live_rebuild" && <p>{t("Pre-checks rebuilt from live data")} · {state.prechecks_rebuilt_at}</p>}
          <AuditPackView audit={state.audit} embedded />
        </>
      ) : (
        <>
          <Card className="p-4 print:hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
              <span className="font-medium text-ink">
                {t("{a} of {b} checks clear", { a: clearN, b: counted_.length })}
              </span>
              <span className="text-muted-ink">
                {windowState === "future_blocked"
                  ? t("Business date {bd} is ahead of property date {prop_date}. It cannot be closed until that day begins.", {
                      bd: fmtDay(state.business_date),
                      prop_date: fmtDay(propDate),
                    })
                  : isEarlyState
                    ? t("Normal close window opens at {eligible}.", { eligible: eligibleLabel })
                    : blockers.some(unverifiedOutlet)
                      ? t("Restore outlet verification before closing the day.")
                      : blockers.length
                        ? (state.can_acknowledge === false
                          ? t("Resolve {n} blocking check(s), or ask a Night Auditor, Finance or Hotel Admin to override.", { n: blockers.length })
                          : t("Fix or override {n} blocking check(s) to close the day.", { n: blockers.length }))
                        : !closeAllowedByRole
                          ? t("Closing the day needs a Night Auditor on this hotel.")
                          : needs.length
                            ? t("Warnings do not stop the close. Look them over first.")
                            : t("Everything is clear. Closing posts room and tax for every in-house guest and rolls the date. It cannot be undone.")}
              </span>
            </div>
            <div className="mt-2 h-2 overflow-hidden rounded-full bg-subtle" aria-hidden>
              <div className="h-2 bg-accent-fill" style={{ width: `${counted_.length ? (clearN / counted_.length) * 100 : 100}%` }} />
            </div>
          </Card>

          {otherNeeds.length > 0 && (
            <section className="space-y-3">
              <h2 className="text-sm font-semibold text-ink">{t("Needs you")}</h2>
              {otherNeeds.map(checkCard)}
            </section>
          )}

          {balancedGlTieOut && (
            <section className="space-y-2">
              <ControlTieOutCard
                tieout={balancedGlTieOut}
                currency={wizardCurrency}
                symbol={wizardSymbol}
              />
            </section>
          )}

          {fyi.length > 0 && (
            <details className="rounded-xl border border-line bg-surface p-4">
              <summary className="cursor-pointer text-sm font-semibold text-ink">
                {t("For information · {n}", { n: fyi.length })}
              </summary>
              <div className="mt-3 space-y-3">{fyi.map(checkCard)}</div>
            </details>
          )}

          {clear.length > 0 && (
            <details className="rounded-xl border border-line bg-surface p-4">
              <summary className="flex cursor-pointer items-center gap-2 text-sm font-semibold text-success-ink">
                <CheckCircle2 className="size-4" aria-hidden />
                {t("All clear · {n}", { n: clear.length })}
              </summary>
              <ul className="mt-3 flex flex-wrap gap-2">
                {clear.map((c) => (
                  <li key={c.key} className="rounded-full bg-success-subtle px-2.5 py-0.5 text-xs text-success-ink">{t(c.title)}</li>
                ))}
              </ul>
            </details>
          )}

          <OutletWarning warning={state.cashier_warning}/>
          {tillsTable && (
            <details className="rounded-xl border border-line bg-surface p-4">
              <summary className="cursor-pointer text-sm font-semibold text-ink">{t("Tills on this date: expected and counted")}</summary>
              <div className="mt-3">{tillsTable}</div>
            </details>
          )}

          <Card className="p-4">
            <label className="block text-sm">
              <span className="mb-1 block font-medium text-ink">{t("Notes for the manager")}</span>
              <span className="mb-2 block text-xs text-muted-ink">{t("Weather, incidents, hand-over. They print on the audit pack.")}</span>
              <textarea
                readOnly={closing}
                value={notes}
                onChange={(e) => setNotes(e.target.value)}
                onBlur={() => void saveNotes()?.catch(e => setErr(serverError(e)))}
                rows={3}
                className="w-full rounded-lg border border-control bg-surface p-3 text-sm"
              />
            </label>
            {state.acknowledgements.length > 0 && (
              <div className="mt-3">
                <DataTable
                  dense
                  cols={[
                    { key: "title", label: "Overridden check", render: (a) => t(a.title) },
                    { key: "count", label: "Items", kind: "num" },
                    { key: "by_name", label: "By", render: (a) => a.by_name || a.by },
                    { key: "at", label: "When", render: (a) => String(a.at).slice(0, 16) },
                    { key: "note", label: "Reason" },
                  ]}
                  rows={state.acknowledgements}
                />
              </div>
            )}
            <p className="mt-3 text-xs text-muted-ink">
              {t("Scheduled audit when checks block: {mode}", { mode: t(state.auto_audit_with_blockers) })}
            </p>
          </Card>
        </>
      )}
    </div>
    </PackMoney.Provider>
  )
}
