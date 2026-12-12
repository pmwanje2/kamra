/*  Night Audit: one card per property the user can reach, with the
    business date, the property's clock and what is still open, then the
    history of past audits (a date range, exportable) with their packs. */

import { useCallback, useEffect, useState } from "react"
import { CheckCircle2, Download, FileText, MoonStar, TriangleAlert } from "lucide-react"
import { Link, useNavigate } from "react-router-dom"
import { getCurrentProperty } from "../lib/api"
import {
  auditHistory,
  effectiveCloseWindowState,
  eodOverview,
  extractLocalTime,
  isDateConflictRefusal,
  parseDayCloseRefusal,
  rebuildAuditPack,
  recoverStuckBusinessDate,
  type DayCloseRefusal,
  type LastClosedAudit,
  type OverviewRow,
  type RunRow,
} from "../lib/eod"
import RecentlyClosedStrip from "../components/eod/RecentlyClosedStrip"
import StaleDateConflictDialog from "../components/eod/StaleDateConflictDialog"
import { serverError } from "../lib/resource"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card"
import { fmtAmount, useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"
import { fmtDay } from "./AuditPack"
import { downloadCsv } from "../lib/csv"


function Count({ label, n, warn, unverified }: { label: string; n: number; warn?: boolean; unverified?: boolean }) {
  const { t } = useT()
  return (
    <div className="rounded-lg border border-line px-3 py-2">
      <div className="text-[11px] uppercase tracking-wider text-muted-ink">{t(label)}</div>
      <div className={`mt-0.5 text-lg font-semibold tabular-nums ${(unverified || n > 0) && warn ? "text-danger-text" : "text-ink"}`}>
        {unverified ? (n > 0 ? t("{n} (partial)", { n }) : t("Not verified")) : n}
      </div>
    </div>
  )
}

function OverviewRecentlyClosedStrip({
  property,
  audit,
  currentBusinessDate,
  currency,
  currencySymbol,
  fallbackCurrency,
  fallbackCurrencySymbol,
  onInspectPack,
}: {
  property: string
  audit: LastClosedAudit
  currentBusinessDate: string
  currency?: string
  currencySymbol?: string
  fallbackCurrency?: string
  fallbackCurrencySymbol?: string
  onInspectPack: (auditId: string) => void
}) {
  const directCurrency = currency || audit.currency || fallbackCurrency || ""
  const needsLocale = audit.amount_posted != null && !directCurrency
  const propLocale = useLocale(needsLocale ? property : "")
  const resolvedCurrency = directCurrency || propLocale.currency || undefined
  const resolvedSymbol =
    currencySymbol ||
    (directCurrency && directCurrency === fallbackCurrency ? fallbackCurrencySymbol : undefined) ||
    propLocale.currency_symbol ||
    undefined
  return (
    <RecentlyClosedStrip
      className="mb-3"
      audit={audit}
      currentBusinessDate={currentBusinessDate}
      currency={resolvedCurrency}
      currencySymbol={resolvedSymbol}
      onInspectPack={onInspectPack}
    />
  )
}

export default function EndOfDay() {
  const { t } = useT()
  const navigate = useNavigate()
  const [rows, setRows] = useState<OverviewRow[] | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [histProp, setHistProp] = useState(getCurrentProperty())
  const [historyError, setHistoryError] = useState<{ key: string; message: string }>()
  const historyLocale = useLocale(histProp)
  const [from, setFrom] = useState("")
  const [to, setTo] = useState("")
  const historyKey = JSON.stringify([histProp, from, to])
  const [loadedHistory, setLoadedHistory] = useState<{ key: string; rows: RunRow[] }>()
  const history = loadedHistory?.key === historyKey ? loadedHistory.rows : []
  const [busy, setBusy] = useState<string | null>(null)
  const [staleConflict, setStaleConflict] = useState<{ expectedDate: string; refusal: DayCloseRefusal } | null>(null)

  const loadOverview = useCallback(() => {
    eodOverview()
      .then((r) => {
        setRows(r)
        if (r.length && !r.some((x) => x.property === histProp)) setHistProp(r[0].property)
      })
      .catch((e) => setErr(serverError(e)))
  }, [histProp])

  useEffect(() => {
    loadOverview()
  }, [loadOverview])

  const limit = from || to ? 400 : 60
  const loadHistory = useCallback(() => {
    if (!histProp) return
    setLoadedHistory(undefined)
    setHistoryError(undefined)
    let stale = false
    auditHistory(histProp, limit, from, to)
      .then((r) => {
        if (stale) return
        setLoadedHistory({ key: historyKey, rows: r })
        setHistoryError(undefined)
      })
      .catch((e) => {
        if (stale) return
        setLoadedHistory(undefined)
        setHistoryError({ key: historyKey, message: serverError(e) })
      })
    return () => { stale = true }
  }, [histProp, from, to, limit, historyKey])
  useEffect(loadHistory, [loadHistory])

  async function recover(property: string, expectedBusinessDate: string) {
    setBusy(property)
    setErr(null)
    try {
      await recoverStuckBusinessDate(property, expectedBusinessDate)
      loadOverview()
    } catch (e) {
      const parsedRefusal = parseDayCloseRefusal(e)
      if (isDateConflictRefusal(parsedRefusal)) {
        setStaleConflict({ expectedDate: expectedBusinessDate, refusal: parsedRefusal! })
        return
      }
      setErr(serverError(e))
    } finally {
      setBusy(null)
    }
  }

  async function rebuild(audit: string) {
    const input = window.prompt(t("Enter a reason note."))
    if (input == null) return
    const reason = input.trim()
    if (!reason) {
      setErr("Enter a reason note.")
      return
    }
    setBusy(audit)
    setErr(null)
    try {
      await rebuildAuditPack(audit, reason)
      loadOverview()
      navigate(`/end-of-day/pack/${encodeURIComponent(audit)}`)
    } catch (e) {
      setErr(serverError(e))
    } finally {
      setBusy(null)
    }
  }


  const exportHistory = () =>
    downloadCsv(
      `night-audits-${histProp}${from ? `-from-${from}` : ""}${to ? `-to-${to}` : ""}`,
      [t("Business date"), t("Status"), t("Trigger"), t("Room nights"), t("Posted {cur}", { cur: historyLocale.currency }), t("No-shows"), t("Exceptions")],
      history.map((r) => [r.business_date, r.status, r.run_trigger || "Manual", r.room_charges_posted,
        r.amount_posted, r.no_shows_flagged, r.exceptions || 0]),
    )

  return (
    <div className="space-y-4">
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
            loadOverview()
          }}
        />
      )}
      <div>
        <h1 className="text-lg font-semibold text-ink">{t("Night Audit")}</h1>
        <p className="text-sm text-muted-ink">
          {t("Close each property's business date. The automatic audit does the same at the time set in Settings, Front Desk.")}
        </p>
      </div>
      {err && <p className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">{translate(err)}</p>}
      {!rows && !err && <p className="text-sm text-muted-ink">{t("Loading…")}</p>}
      <div className="grid gap-4 lg:grid-cols-2">
        {(rows ?? []).map((r) => {
          const cw = r.close_window ?? null
          const windowState = effectiveCloseWindowState(r)
          const isEarlyState = windowState === "early_blocked" || windowState === "early_override_eligible"
          const opensTime = extractLocalTime(cw?.eligible_at_local) || cw?.earliest_manual_close_time || ""
          return (
          <Card key={r.property}>
            <CardHeader>
              <div>
                <CardTitle>{r.property_name}</CardTitle>
                <p className="mt-0.5 text-xs text-muted-ink">
                  {t("Business date {bd} · property time {now}", {
                    bd: fmtDay(r.business_date),
                    now: r.property_now.slice(11, 16),
                  })}
                  {" · "}
                  {r.next_auto_run
                    ? t("next automatic audit {at}", { at: r.next_auto_run.slice(0, 16) })
                    : t("automatic audit off")}
                </p>
              </div>
              {r.stuck_date || windowState === "stuck_date" ? (
                <Badge tone="rose">
                  <TriangleAlert className="me-1 size-3" aria-hidden />
                  {t("Date stuck")}
                </Badge>
              ) : windowState === "future_blocked" ? (
                <Badge tone="rose">
                  <TriangleAlert className="me-1 size-3" aria-hidden />
                  {t("Future date")}
                </Badge>
              ) : r.held ? (
                <Badge tone="amber">
                  <TriangleAlert className="me-1 size-3" aria-hidden />
                  {t("Audit held")}
                </Badge>
              ) : r.blockers ? (
                <Badge tone="rose">
                  <TriangleAlert className="me-1 size-3" aria-hidden />
                  {t("{n} blocker(s)", { n: r.blockers })}
                </Badge>
              ) : isEarlyState ? (
                <Badge tone="amber">
                  <TriangleAlert className="me-1 size-3" aria-hidden />
                  {t("Opens {time}", { time: opensTime })}
                </Badge>
              ) : windowState === "catching_up" && cw ? (
                <Badge tone="amber">
                  {t("Catching up")}
                </Badge>
              ) : (
                <Badge tone="green">
                  <CheckCircle2 className="me-1 size-3" aria-hidden />
                  {t("Ready")}
                </Badge>
              )}
            </CardHeader>
            <CardContent className="pt-3">
              {cw?.recently_closed && r.last_closed_audit && (
                <OverviewRecentlyClosedStrip
                  property={r.property}
                  audit={r.last_closed_audit}
                  currentBusinessDate={r.business_date}
                  currency={r.currency}
                  currencySymbol={r.currency_symbol}
                  fallbackCurrency={r.property === histProp ? historyLocale.currency : undefined}
                  fallbackCurrencySymbol={r.property === histProp ? historyLocale.currency_symbol : undefined}
                  onInspectPack={(auditId) => navigate(`/end-of-day/pack/${encodeURIComponent(auditId)}`)}
                />
              )}
              {r.stuck_date && (
                <p className="mb-3 rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-xs text-danger-ink">
                  {t("The night audit already closed {d}, but the business date did not move. Advance it without posting again.", {
                    d: fmtDay(r.stuck_date.business_date),
                  })}
                </p>
              )}
              {r.held && !r.stuck_date && (
                <p className="mb-3 rounded-lg border border-warning-line bg-warning-subtle px-3 py-2 text-xs text-warning-ink">
                  {t("The scheduled audit held the date. Clear the blockers, then close the day.")}
                </p>
              )}
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                <Count label={translate("Arrivals pending")} n={r.arrivals_pending} />
                <Count label={translate("Departures pending")} n={r.departures_pending} warn />
                <Count label={translate("Open cashiers")} n={r.open_cashiers} warn
                  unverified={r.unverified_checks?.some(c => c.key === "open_tills")} />
                <Count label={translate("Open POS bills")} n={r.open_pos_bills} warn
                  unverified={r.unverified_checks?.some(c => c.key === "open_pos_bills")} />
              </div>
              <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs text-muted-ink">
                  {r.last_run
                    ? t("Last closed {d}", { d: fmtDay(r.last_run.business_date) })
                    : t("No audit run yet")}
                  {r.last_run?.run_trigger ? ` · ${t(r.last_run.run_trigger)}` : ""}
                </span>
                <div className="flex flex-wrap gap-2">
                  {r.stuck_date && r.can_recover && (
                    <Button
                      variant="outline"
                      disabled={busy === r.property}
                      onClick={() => void recover(r.property, r.stuck_date!.business_date || r.business_date)}
                    >
                      {busy === r.property ? t("Saving…") : t("Advance date")}
                    </Button>
                  )}
                  {r.last_run?.has_pack && (
                    <Button
                      variant="outline"
                      onClick={() => navigate(`/end-of-day/pack/${encodeURIComponent(r.last_run!.audit)}`)}
                    >
                      <FileText className="size-4" aria-hidden />
                      {t("Print pack")}
                    </Button>
                  )}
                  <Button onClick={() => navigate(`/end-of-day/${encodeURIComponent(r.property)}`)}>
                    <MoonStar className="size-4" aria-hidden />
                    {r.can_close === false || windowState === "early_blocked" || windowState === "future_blocked"
                      ? t("Review")
                      : r.blockers || r.held || windowState === "early_override_eligible"
                        ? t("Review and close")
                        : t("Close the day")}
                  </Button>
                </div>
              </div>
            </CardContent>
          </Card>
          )
        })}
      </div>

      <Card>
        <CardHeader className="flex-wrap gap-2">
          <CardTitle>{t("Audit history")}</CardTitle>
          <div className="flex flex-wrap items-center gap-2">
            {(rows?.length ?? 0) > 1 && (
              <select
                className="rounded-lg border border-control bg-surface px-2 py-1.5 text-sm"
                value={histProp}
                onChange={(e) => setHistProp(e.target.value)}
                aria-label={t("Property")}
              >
                {rows!.map((r) => (
                  <option key={r.property} value={r.property}>{r.property_name}</option>
                ))}
              </select>
            )}
            <label className="flex items-center gap-1 text-sm text-muted-ink">
              {t("From")}
              <input type="date" value={from} onChange={(e) => setFrom(e.target.value)}
                className="rounded-lg border border-control bg-surface px-2 py-1 text-sm" />
            </label>
            <label className="flex items-center gap-1 text-sm text-muted-ink">
              {t("To")}
              <input type="date" value={to} onChange={(e) => setTo(e.target.value)}
                className="rounded-lg border border-control bg-surface px-2 py-1 text-sm" />
            </label>
            <Button variant="outline" disabled={!history.length || !historyLocale.currency} onClick={exportHistory}>
              <Download className="size-4" aria-hidden />
              {t("Export CSV")}
            </Button>
          </div>
        </CardHeader>
        <CardContent className="pt-2">
          {historyLocale.error && (
            <div role="alert" className="mb-2 flex items-center gap-2 text-sm text-danger-ink">
              {t("Could not load the billing currency.")}
              <Button variant="outline" onClick={historyLocale.retry}>{t("Retry")}</Button>
            </div>
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-line text-start text-xs font-medium uppercase tracking-wider text-muted-ink">
                  <th className="py-2 pe-3 text-start">{t("Business date")}</th>
                  <th className="py-2 pe-3 text-start">{t("Status")}</th>
                  <th className="py-2 pe-3 text-start">{t("Trigger")}</th>
                  <th className="py-2 pe-3 text-end">{t("Room nights")}</th>
                  <th className="py-2 pe-3 text-end">{t("Posted {cur}", { cur: historyLocale.currency })}</th>
                  <th className="py-2 pe-3 text-end">{t("No-shows")}</th>
                  <th className="py-2 pe-3 text-end">{t("Exceptions")}</th>
                  <th className="py-2 text-end">{t("Audit pack")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line-subtle">
                {history.map((r) => (
                  <tr key={r.name}>
                    <td className="py-2 pe-3 font-medium">{fmtDay(r.business_date)}</td>
                    <td className="py-2 pe-3">
                      <Badge tone={r.status === "Completed" ? "green" : "amber"}>{t(r.status)}</Badge>
                    </td>
                    <td className="py-2 pe-3 text-muted-ink">{t(r.run_trigger || "Manual")}</td>
                    <td className="py-2 pe-3 text-end tabular-nums">{r.room_charges_posted}</td>
                    <td className="py-2 pe-3 text-end tabular-nums">{historyLocale.currency
                      ? fmtAmount(r.amount_posted, historyLocale.currency, historyLocale.decimals, historyLocale.locale)
                      : "—"}</td>
                    <td className="py-2 pe-3 text-end tabular-nums">{r.no_shows_flagged}</td>
                    <td className="py-2 pe-3 text-end tabular-nums">{r.exceptions || 0}</td>
                    <td className="py-2 text-end">
                      {r.has_pack ? (
                        <Link
                          to={`/end-of-day/pack/${encodeURIComponent(r.name)}`}
                          className="inline-flex items-center gap-1 text-accent-ink hover:underline"
                        >
                          <FileText className="size-4" aria-hidden />
                          {t("Print")}
                        </Link>
                      ) : (
                        <Button
                          variant="ghost"
                          className="h-8 px-2 text-xs"
                          disabled={busy === r.name}
                          onClick={() => rebuild(r.name)}
                        >
                          {busy === r.name ? t("Building…") : t("Rebuild pack")}
                        </Button>
                      )}
                    </td>
                  </tr>
                ))}
                {history.length === 0 && (
                  <tr>
                    <td colSpan={8} className="py-6 text-center text-muted-ink">
                      {historyError?.key === historyKey ? historyError.message
                        : histProp && loadedHistory?.key !== historyKey ? t("Loading…") : t("No audits found.")}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          {history.length >= limit && (
            <p className="mt-2 text-xs text-muted-ink">
              {t("Showing the latest {n}. Pick From and To dates to see others.", { n: limit })}
            </p>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
