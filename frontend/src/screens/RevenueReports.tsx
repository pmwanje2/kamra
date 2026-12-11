import { Fragment, useCallback, useEffect, useState } from "react"
import { ChevronLeft, ChevronRight, Target } from "lucide-react"

import { call, getCurrentProperty } from "../lib/api"
import { serverError } from "../lib/resource"
import { Button } from "../components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card"
import { cur, fmtAmount } from "../lib/money"
import { BasisBadge } from "../components/analytics"
import type { DepartmentRevenueRow, PeriodPayload } from "../types/analytics"
import { t as translate, useUILanguage } from "../lib/i18n"

const inr = (n: number) => fmtAmount(n || 0)

interface BvaRow {
  metric: string
  key: string
  actual: number
  target: number
  target_full_month?: number
  target_to_date?: number
  variance?: number
  attainment?: number | null
  variance_full_month?: number
  attainment_full_month?: number | null
}
interface Bva {
  period: string
  business_date?: string
  currency?: string
  days_elapsed: number
  total_days: number
  rows: BvaRow[]
  has_budget: boolean
  /** "posted": actual = Room charges on folios (End of Day posts them) */
  basis?: string
  posted_nights?: number
  posted_through?: string | null
  /** sold room nights in the elapsed window, posted or not */
  on_books_nights?: number
  unposted_nights?: number
}
interface Contrib {
  by: string
  basis?: string
  total: number
  rows: { label: string; bookings: number; room_nights: number; revenue: number; commission: number; share: number | null }[]
}

function shiftMonth(period: string, by: number) {
  const [y, m] = period.split("-").map(Number)
  const d = new Date(y, m - 1 + by, 1)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`
}
const isPct = (k: string) => k === "occupancy_pct"
const fmt = (k: string, n: number, currency?: string) =>
  isPct(k) ? `${n}%` : `${currency ?? cur()} ${fmtAmount(n, currency)}`

function attainTone(a: number | null) {
  if (a === null) return "text-muted-ink"
  if (a >= 100) return "text-success-text"
  if (a >= 80) return "text-warning-text"
  return "text-danger-text"
}

// ---------------------------------------------------------------------------

function BudgetVsActual() {
  useUILanguage()
  const property = getCurrentProperty()
  const [period, setPeriod] = useState(() =>
    new Date().toISOString().slice(0, 7),
  )
  const [data, setData] = useState<Bva | null>(null)
  const [edit, setEdit] = useState(false)
  const [draft, setDraft] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [revision, setRevision] = useState(0)
  const [actuals, setActuals] = useState<Record<string, number | undefined>>({})
  const [cutoff, setCutoff] = useState("")
  useEffect(() => {
    let active = true
    setData(null)
    setError(null)
    async function load() {
      const budget = await call<Bva>("kamra.reports.budget_vs_actual", { property, period })
      if (!active) return
      const start = budget.period + "-01"
      const boundary = new Date(Date.parse(start) + budget.days_elapsed * 864e5)
      const end = new Date(boundary.getTime() - 864e5).toISOString().slice(0, 10)
      const values: Record<string, number | undefined> = {}
      setCutoff(budget.days_elapsed > 0 ? end : "")
      setActuals({})
      setData(budget)
      setDraft(Object.fromEntries(budget.rows.map(r => {
        const full = r.target_full_month ?? r.target
        return [r.key, full ? String(full) : ""]
      })))
      if (budget.days_elapsed > 0) {
        const flash = await call<RevenueFlash>("kamra.reports.manager_flash", { property, date: end })
        if (!active) return
        const mtd = flash.periods?.mtd
        if (mtd && mtd.from_date === start && mtd.to_date === end) {
          setData({ ...budget, currency: mtd.currency })
          Object.assign(values, { room_revenue: mtd.rooms.earned, adr: mtd.rooms.adr,
            occupancy_pct: mtd.rooms.occupancy_pct, revpar: mtd.rooms.revpar })
        } else if (flash.mtd && flash.report_date === end) {
          // A legacy posting-date amount cannot isolate future service nights.
          // ADR uses service nights already, as does occupancy on closed dates.
          values.adr = flash.mtd.adr
          values.occupancy_pct = flash.mtd.occupancy_pct
        }
      } else {
        for (const row of budget.rows) values[row.key] = 0
      }
      setActuals(values)
    }
    load().catch(e => { if (active) setError(serverError(e)) })
    return () => { active = false }
  }, [property, period, revision])

  const save = () =>
    act(() =>
      call("kamra.reports.save_budget", {
        property,
        period,
        room_revenue_target: Number(draft.room_revenue) || 0,
        occupancy_target: Number(draft.occupancy_pct) || 0,
        adr_target: Number(draft.adr) || 0,
        revpar_target: Number(draft.revpar) || 0,
      }).then(() => setEdit(false)),
    )

  async function act(fn: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await fn()
      setRevision(n => n + 1)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card>
      <CardHeader>
        <div>
          <CardTitle className="flex items-center gap-2">
            <Target className="size-4 text-accent-text" aria-hidden />{translate("Budget vs Actual")}</CardTitle>
          <p className="mt-0.5 text-xs text-muted-ink">{translate("Month-to-date performance against your targets.")} {data && <strong>{cutoff ? <>{translate("to")} {cutoff}</> : <>0{translate(" days elapsed.")}</>}</strong>}</p>
        </div>
        <div className="flex items-center gap-1.5">
          <Button variant="outline" onClick={() => setPeriod((p) => shiftMonth(p, -1))}>
            <ChevronLeft className="size-4" />
          </Button>
          <span className="min-w-20 text-center text-sm font-medium">{period}</span>
          <Button variant="outline" onClick={() => setPeriod((p) => shiftMonth(p, 1))}>
            <ChevronRight className="size-4" />
          </Button>
          <Button variant="outline" onClick={() => setEdit((e) => !e)}>
            {edit ? translate("Cancel") : data?.has_budget ? translate("Edit targets") : translate("Set targets")}
          </Button>
        </div>
      </CardHeader>
      <CardContent>
        {error && (
          <div className="mb-3 rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
            {translate(error)}
          </div>
        )}
        {data && (
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-line text-start text-xs font-medium uppercase tracking-wider text-muted-ink">
                <th className="py-2 pe-3">{translate("Metric")}</th>
                <th className="py-2 pe-3 text-end">{translate("Actual (MTD)")}</th>
                <th className="py-2 pe-3 text-end">{translate("Target to date")}</th>
                <th className="py-2 pe-3 text-end">{translate("Full-month target")}</th>
                <th className="py-2 pe-3 text-end">{translate("Variance")}</th>
                <th className="py-2 text-end">{translate("Attainment")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line-subtle">
              {data.rows.map((r) => {
                const actual = actuals[r.key]
                const fullTarget = r.target_full_month ?? r.target
                const targetToDate = r.target_to_date ?? fullTarget
                const useApiDiff = actual != null && actual === r.actual
                const variance = actual == null
                  ? null
                  : (useApiDiff && r.variance != null ? r.variance : actual - targetToDate)
                const attainment = actual == null
                  ? null
                  : (useApiDiff && r.attainment !== undefined
                    ? r.attainment
                    : (targetToDate ? Math.round(actual / targetToDate * 100) : null))
                return (
                <tr key={r.key}>
                  <td className="py-2.5 pe-3 font-medium">{translate(r.metric)}</td>
                  <td className="py-2.5 pe-3 text-end tabular-nums">
                    {actual == null ? translate("Unavailable") : fmt(r.key, actual, data.currency)}
                  </td>
                  <td className="py-2.5 pe-3 text-end tabular-nums">
                    {targetToDate ? (
                      fmt(r.key, targetToDate, data.currency)
                    ) : (
                      <span className="text-muted-ink">-</span>
                    )}
                  </td>
                  <td className="py-2.5 pe-3 text-end tabular-nums">
                    {edit ? (
                      <input
                        type="number"
                        className="w-24 rounded-lg border border-control px-2 py-1 text-end text-sm"
                        value={draft[r.key] ?? ""}
                        onChange={(e) =>
                          setDraft((d) => ({ ...d, [r.key]: e.target.value }))
                        }
                      />
                    ) : fullTarget ? (
                      fmt(r.key, fullTarget, data.currency)
                    ) : (
                      <span className="text-muted-ink">-</span>
                    )}
                  </td>
                  <td
                    className={
                      "py-2.5 pe-3 text-end tabular-nums " +
                      ((variance ?? 0) >= 0 ? "text-success-text" : "text-danger-text")
                    }
                  >
                    {targetToDate && variance != null
                      ? ((variance ?? 0) >= 0 ? "+" : "") + fmt(r.key, variance, data.currency)
                      : "-"}
                  </td>
                  <td className="py-2.5 text-end">
                    {attainment !== null ? (
                      <span
                        className={
                          "font-semibold tabular-nums " +
                          attainTone(attainment)
                        }
                      >
                        {attainment}%
                      </span>
                    ) : (
                      <span className="text-muted-ink">-</span>
                    )}
                  </td>
                </tr>
              )})}
            </tbody>
          </table>
        )}
        {edit && (
          <div className="mt-3 flex justify-end">
            <Button disabled={busy || !data} onClick={save}>
              {busy ? translate("Saving...") : translate("Save targets")}
            </Button>
          </div>
        )}
        {data && !data.has_budget && !edit && (
          <p className="mt-3 text-xs text-muted-ink">{translate("No targets set for ")}{data.period}{translate(" yet - \"Set targets\" to track attainment.")}</p>
        )}
      </CardContent>
    </Card>
  )
}

// ---------------------------------------------------------------------------

const BY_OPTIONS: { key: string; label: string }[] = [
  { key: "source", label: "By source" },
  { key: "company", label: "By company" },
  { key: "travel_agent", label: "By travel agent" },
  { key: "channel", label: "By channel" },
]

interface RevenueFlash {
  business_date?: string
  report_date: string
  periods?: { today?: PeriodPayload; mtd?: PeriodPayload }
  mtd?: { adr: number; occupancy_pct: number }
}

function NightContribution() {
  const property = getCurrentProperty()
  const [date, setDate] = useState("")
  const [flash, setFlash] = useState<RevenueFlash | null>(null)
  const [error, setError] = useState("")
  useEffect(() => {
    let active = true
    setFlash(null)
    setError("")
    call<RevenueFlash>("kamra.reports.manager_flash", { property, date: date || undefined })
      .then(result => { if (active) setFlash(result) })
      .catch(e => { if (active) setError(serverError(e)) })
    return () => { active = false }
  }, [property, date])
  const candidate = flash?.periods?.today
  const p = candidate && candidate.from_date === candidate.to_date &&
    (!date || candidate.to_date === date) ? candidate : undefined
  function rows(list: DepartmentRevenueRow[], parent = ""): React.ReactNode {
    return list.map(r => <Fragment key={r.key}><tr>
      <th scope="row" className={parent ? "ps-6 text-start" : "text-start"}>{translate(r.name)}</th>
      <td className="text-end tabular-nums">{fmtAmount(r.key === "rooms" ? p?.rooms.earned : r.net, p?.currency)}</td>
    </tr>{rows(r.children, r.key)}</Fragment>)
  }
  return <Card><CardHeader><CardTitle>{translate("Operated departments")}</CardTitle>
    <label>{translate("Report date")} <input type="date" value={date || flash?.report_date || ""} onChange={e => setDate(e.target.value)} /></label>
  </CardHeader><CardContent><p>EARNED_DAY {p && <BasisBadge status={p.status} />}</p>
    {p ? <table className="w-full"><thead><tr><th className="text-start">{translate("Contribution analysis")}</th>
      <th className="text-end">{translate("Net")} ({p.currency})</th></tr></thead><tbody>{rows(p.departments)}</tbody></table>
      : <p>{error || translate(flash ? "Unavailable" : "Loading…")}</p>}
  </CardContent></Card>
}

function Contribution() {
  useUILanguage()
  const property = getCurrentProperty()
  const today = new Date().toISOString().slice(0, 10)
  const monthAgo = new Date(Date.now() - 30 * 864e5).toISOString().slice(0, 10)
  const [from, setFrom] = useState(monthAgo)
  const [to, setTo] = useState(today)
  const [by, setBy] = useState("source")
  const [data, setData] = useState<Contrib | null>(null)

  const load = useCallback(() => {
    call<Contrib>("kamra.reports.contribution", {
      property,
      from_date: from,
      to_date: to,
      by,
    }).then(setData)
  }, [property, from, to, by])
  useEffect(load, [load])

  return (
    <Card>
      <CardHeader>
        <div>
          <CardTitle>{translate("Contribution analysis")}</CardTitle>
          <p className="mt-0.5 text-xs text-muted-ink">{translate("Who brings the business - revenue and share by channel.")}</p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <input
            type="date"
            className="rounded-lg border border-control px-2 py-1.5 text-sm"
            value={from}
            onChange={(e) => setFrom(e.target.value)}
            aria-label={translate("From")}
          />
          <span className="text-xs text-muted-ink">{translate("to")}</span>
          <input
            type="date"
            className="rounded-lg border border-control px-2 py-1.5 text-sm"
            value={to}
            onChange={(e) => setTo(e.target.value)}
            aria-label={translate("To")}
          />
          <select
            className="rounded-lg border border-control px-2.5 py-1.5 text-sm"
            value={by}
            onChange={(e) => setBy(e.target.value)}
            aria-label={translate("Group by")}
          >
            {BY_OPTIONS.map((o) => (
              <option key={o.key} value={o.key}>
                {translate(o.label)}
              </option>
            ))}
          </select>
        </div>
      </CardHeader>
      <CardContent>
        {data && data.rows.length === 0 && (
          <p className="py-6 text-center text-sm text-muted-ink">{translate("No bookings in this window.")}</p>
        )}
        {data && data.rows.length > 0 && (
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-line text-left text-xs font-medium uppercase tracking-wider text-muted-ink">
                <th className="py-2 pr-3">{translate(BY_OPTIONS.find((o) => o.key === by)?.label.replace("By ", ""))}</th>
                <th className="py-2 pr-3 text-right">{translate("Bookings")}</th>
                <th className="py-2 pr-3 text-right">{translate("Room nights")}</th>
                <th className="py-2 pr-3 text-right">{translate("Revenue ")}{cur()}</th>
                <th className="py-2 pr-3 text-right">{translate("Commission")}</th>
                <th className="py-2 text-right">{translate("Share")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line-subtle">
              {data.rows.map((r) => (
                <tr key={r.label}>
                  <td className="py-2.5 pr-3 font-medium">{by === "source" || r.label === "Direct" ? translate(r.label) : r.label}</td>
                  <td className="py-2.5 pr-3 text-right tabular-nums">{r.bookings}</td>
                  <td className="py-2.5 pr-3 text-right tabular-nums">{r.room_nights}</td>
                  <td className="py-2.5 pr-3 text-right tabular-nums">{inr(r.revenue)}</td>
                  <td className="py-2.5 pr-3 text-right tabular-nums">{r.commission ? inr(r.commission) : "-"}</td>
                  <td className="py-2.5 text-end">
                    <div className="flex items-center justify-end gap-2">
                      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-subtle">
                        <div
                          className="h-full rounded-full bg-accent-fill"
                          style={{ width: `${r.share ?? 0}%` }}
                        />
                      </div>
                      <span className="w-10 text-end tabular-nums">
                        {r.share == null ? "-" : `${r.share}%`}
                      </span>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr className="border-t border-line font-semibold">
                <td className="py-2 pe-3">{translate("Total")}</td>
                <td />
                <td />
                <td className="py-2 pe-3 text-end tabular-nums">{inr(data.total)}</td>
                <td className="py-2 pe-3 text-end tabular-nums">
                  {inr(data.rows.reduce((s, r) => s + (r.commission || 0), 0))}
                </td>
                <td className="py-2 text-end">{data.total ? "100%" : "-"}</td>
              </tr>
            </tfoot>
          </table>
        )}
      </CardContent>
    </Card>
  )
}

export default function RevenueReports() {
  useUILanguage()
  return (
    <div className="space-y-6">
      <header>
        <h1 className="text-xl font-semibold tracking-tight">{translate("Revenue Reports")}</h1>
        <p className="mt-0.5 text-sm text-muted-ink">{translate("Targets vs performance, and where the business comes from.")}</p>
      </header>
      <BudgetVsActual />
      <NightContribution />
      <Contribution />
    </div>
  )
}
