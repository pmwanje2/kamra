import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { Link, useOutletContext } from "react-router-dom"
import { ChevronRight, FileText } from "lucide-react"
import { call, getCurrentProperty, myProperties, setCurrentProperty, type PropertyRow } from "../lib/api"
import { serverError } from "../lib/resource"
import { fmtMoney, useLocale } from "../lib/money"
import { getLang } from "../lib/dir"
import { useRealtime } from "../lib/realtime"
import { useAuth } from "../lib/auth"
import { visibleApps } from "../lib/apps"
import { externalRoute, keptInErp } from "../lib/erpBooks"
import type { ShellContext } from "../AppShell"
import { useT } from "../lib/i18n"
import {
  Overview,
  PortfolioView,
  selectedOverview,
  readAuditPeriod,
  loadPortfolio,
  usePeriod,
  type OverviewData,
  type PortfolioRow,
} from "./Dashboard"
import { PeriodSelector } from "../components/analytics"
import { cn } from "../lib/utils"

interface Snapshot extends OverviewData {
  outlets?: NonNullable<OverviewData["today"]>["outlets"]
  deferred_revenue?: number
  advances_held?: number
  exceptions?: { approvals_waived: number; fixed_rate_variance_count: number }
  outlet_warning?: { message: string } | null
  pending_tariffs?: number
  property_name: string
  date: string
  total_rooms: number
  movement: { arrivals: number; departures: number; in_house: number; no_shows: number }
  outlook: { date: string; booked: number; occupancy_pct: number }[]
  guest_balances: number
  open_folios: number
  /** null while the accounting system keeps the receivables and cannot be read */
  city_ledger: number | null
  city_ledger_overdue: number | null
  audits: { name: string; business_date: string; status: string; has_pack: boolean }[] | null
}

const day = (d: string, opts: Intl.DateTimeFormatOptions) =>
  new Date(d + "T00:00:00").toLocaleDateString(getLang(), opts)

function Section({ title, children, className }: { title: string; children: ReactNode; className?: string }) {
  return (
    <section className={cn("rounded-2xl border border-line bg-surface p-4 shadow-sm", className)}>
      <h2 className="mb-3 text-xs font-semibold uppercase tracking-wider text-muted-ink">{title}</h2>
      {children}
    </section>
  )
}

function Bar({ pct }: { pct: number }) {
  return (
    <div className="h-2 flex-1 overflow-hidden rounded-full bg-subtle">
      <div
        className="h-full rounded-full bg-accent-fill"
        style={{ width: `${Math.min(100, Math.max(0, pct))}%` }}
      />
    </div>
  )
}

function Line({ label, value, tone, to }: { label: string; value: ReactNode; tone?: string; to?: string }) {
  const external = to ? externalRoute(to) : undefined
  const body = (
    <>
      <span className="text-secondary-ink">{label}</span>
      <span className={cn("ms-auto font-semibold tabular-nums", tone ?? "text-ink")}>{value}</span>
      {to && <ChevronRight className="size-4 shrink-0 text-muted-ink rtl:rotate-180" aria-hidden />}
    </>
  )
  const cls = "flex min-h-11 items-center gap-2 text-sm"
  if (external)
    return (
      <a href={external} className={cls}>
        {body}
      </a>
    )
  return to ? (
    <Link to={to} className={cls}>
      {body}
    </Link>
  ) : (
    <div className={cls}>{body}</div>
  )
}

export default function Owner() {
  const { t } = useT()
  useLocale()
  const { roles } = useAuth()
  const shell = useOutletContext<ShellContext | undefined>()
  const apps = new Set(visibleApps(roles, shell?.modules).map((a) => a.id))
  // kamra.dashboards.portfolio_dashboard's roles: a night auditor gets one hotel at a time
  const chainWide = ["Finance", "Revenue Manager", "Hotel Admin", "System Manager", "Administrator"].some(
    (r) => roles.includes(r),
  )
  const canReadLedgers = apps.has("finance")
  const period = usePeriod()
  const [scope, setScope] = useState<"property" | "all">("property")
  const [props, setProps] = useState<PropertyRow[]>([])
  const [snap, setSnap] = useState<Snapshot | null>(null)
  const [port, setPort] = useState<PortfolioRow[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    myProperties()
      .then(setProps)
      .catch(() => setProps([]))
  }, [])

  const request = useRef(0)
  const activeProperty = getCurrentProperty({ confirmedOnly: true })
  const load = useCallback(() => {
    const token = ++request.current
    setError(null)
    const fail = (e: unknown) => {
      if (token === request.current) {
        setError(serverError(e))
        setSnap(null)
        setPort(null)
      }
    }
    if (scope === "all") {
      loadPortfolio(period)
        .then((r) => {
          if (token === request.current) setPort(r)
        })
        .catch(fail)
      return
    }
    // the server counts the period from the property's business date, never the phone's clock
    if (!activeProperty) return
    call<Snapshot>("kamra.dashboards.owner_snapshot", {
      property: activeProperty,
      period: period === "mtd" ? "month" : "today",
    })
      .then(async (d) => {
        if (token !== request.current) return
        if (!d.periods?.ytd && !d.ytd && period === "ytd") {
          const dashboard = await call<OverviewData>("kamra.dashboards.property_dashboard", {
            property: activeProperty,
            with_comparison: 1,
          }).catch(() => null)
          if (token !== request.current) return
          if (!dashboard?.figures_hidden) {
            const annual = await selectedOverview(activeProperty, period, dashboard ?? d)
            d = {
              ...d,
              periods: annual.periods ?? d.periods,
              ytd: annual.ytd,
              outlet_warning: annual.outlet_warning,
              comparison: annual.comparison,
              collectionPeriod: annual.collectionPeriod ?? "day",
              collections: annual.collections,
            }
          }
        }
        if (period !== "ytd" && !d.periods?.[period]) {
          const key = period === "day" ? "today" : "mtd"
          const row = d[key]
          const outlets = row?.outlets ?? d.outlets
          const audit = outlets ? undefined : await readAuditPeriod(activeProperty, period, d.date)
          d = {
            ...d,
            [key]: {
              ...row,
              outlets: outlets ?? (audit?.outlet_warning ? undefined : audit?.outlets),
              deferred_revenue: row?.deferred_revenue ?? d.deferred_revenue ?? audit?.deferred_revenue,
            },
          }
        }
        if (d.advances_held == null && canReadLedgers && token === request.current) {
          const result = await call<{ ledgers: { ledger: string; balance: number | null }[] }>(
            "kamra.ledger.ledger_balances",
            { property: activeProperty },
          ).catch(() => null)
          const deposit = result?.ledgers?.find((row) => row.ledger === "Deposit")?.balance
          if (deposit != null) d = { ...d, advances_held: -deposit }
        }
        if (token === request.current)
          setSnap({ ...d, collectionPeriod: d.collectionPeriod ?? (period === "ytd" ? "day" : period) })
      })
      .catch(fail)
  }, [activeProperty, scope, period, canReadLedgers])
  useEffect(() => {
    setSnap(null)
    setPort(null)
    load()
    return () => {
      request.current++
    }
  }, [load])
  useRealtime(load)

  const selected = snap?.periods?.[period]
  const balance = (n?: number) => (n == null ? "—" : fmtMoney(n, selected?.currency ?? snap?.currency))

  return (
    <div className="mx-auto max-w-6xl space-y-3 pb-8">
      <div>
        <h1 className="text-xl font-semibold text-ink">{t("Owner view")}</h1>
        {scope === "property" && (snap?.pending_tariffs ?? 0) > 0 && (
          <Link className="text-accent-ink underline" to="/tariffs?tab=pending">
            {t("Pending approval ({n})", { n: snap!.pending_tariffs! })}
          </Link>
        )}
        {props.length > 1 ? (
          <select
            aria-label={t("Property")}
            value={scope === "all" ? "" : getCurrentProperty()}
            onChange={(e) => {
              const p = e.target.value
              if (!p) return setScope("all")
              setCurrentProperty(p)
              // the header switcher follows (AppShell listens), which remounts this screen
              window.dispatchEvent(new CustomEvent("kamra:property", { detail: p }))
              setScope("property")
            }}
            className="mt-2 min-h-11 w-full rounded-xl border border-line bg-surface px-3 text-base font-medium"
          >
            {props.map((p) => (
              <option key={p.name} value={p.name}>
                {p.property_name}
              </option>
            ))}
            {chainWide && <option value="">{t("All properties")}</option>}
          </select>
        ) : (
          <p className="truncate text-sm text-muted-ink">{snap?.property_name}</p>
        )}
      </div>

      <PeriodSelector />

      {error && (
        <p className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
          {error}
        </p>
      )}

      {scope === "all" && port && <PortfolioView rows={port} id={period} />}

      {scope === "property" && snap?.outlet_warning && <p role="status">{snap.outlet_warning.message}</p>}
      {scope === "property" && !snap && !error && (
        <p className="py-10 text-center text-sm text-muted-ink">{t("Loading…")}</p>
      )}

      {scope === "property" && snap && (
        <>
          <Overview data={snap} id={period} owner />
          <Section title={t("Exceptions")}>
            {selected?.warnings.map((w) => (
              <p key={w}>{t(w)}</p>
            ))}
            {!!selected?.allowances.unallocated && (
              <p role="status">
                {t("Unallocated allowances")} · TC 9100 · {balance(selected.allowances.unallocated)}
              </p>
            )}
            {snap.exceptions && (
              <>
                <Line
                  label={t("Approvals waived by property policy")}
                  value={snap.exceptions.approvals_waived}
                />
                <Line
                  label={t("Fixed-rate variance against published rate")}
                  value={snap.exceptions.fixed_rate_variance_count}
                />
              </>
            )}
          </Section>
          {snap.movement && (
            <Section title={t("Guests")}>
              <div className="grid grid-cols-4 gap-2 text-center">
                {(
                  [
                    [t("Arrivals"), snap.movement.arrivals, "/in-house?tab=arrivals"],
                    [t("Departures"), snap.movement.departures, "/in-house?tab=departures"],
                    [t("In house"), snap.movement.in_house, "/in-house?tab=in-house"],
                    [t("No-shows"), snap.movement.no_shows, undefined],
                  ] as [string, number, string | undefined][]
                ).map(([label, n, to]) => {
                  const inner = (
                    <>
                      <div className="text-xl font-semibold tabular-nums text-ink">{n}</div>
                      <div className="truncate text-[11px] text-muted-ink">{label}</div>
                    </>
                  )
                  const cls = "rounded-xl bg-canvas px-1 py-2"
                  return to && apps.has("front-desk") ? (
                    <Link key={label} to={to} className={cls}>
                      {inner}
                    </Link>
                  ) : (
                    <div key={label} className={cls}>
                      {inner}
                    </div>
                  )
                })}
              </div>
            </Section>
          )}

          <Section title={t("Money")}>
            <Line label={t("Advances held")} value={balance(snap.advances_held)} />
            <div className="text-xs text-muted-ink">{t("Balances as of now")}</div>
            <Line
              label={t("Guest balances ({n} open bills)", { n: snap.open_folios })}
              value={balance(snap.guest_balances)}
              to={apps.has("finance") ? "/billing" : undefined}
            />
            <Line
              label={t("Company accounts (city ledger)")}
              value={snap.city_ledger == null ? "—" : balance(snap.city_ledger)}
              to={apps.has("finance") ? (keptInErp("/receivables") ? "/receivables" : "/ledgers") : undefined}
            />
            {snap.city_ledger_overdue != null && snap.city_ledger_overdue > 0 && (
              <Line label={t("Overdue")} value={balance(snap.city_ledger_overdue)} tone="text-danger-text" />
            )}
          </Section>

          <Section title={t("Next 7 days")}>
            <div className="space-y-2">
              {snap.outlook?.map((o) => (
                <div key={o.date} className="flex items-center gap-3 text-sm">
                  <span className="w-28 shrink-0 text-secondary-ink">
                    {day(o.date, { weekday: "short", day: "numeric", month: "short" })}
                  </span>
                  <Bar pct={o.occupancy_pct} />
                  <span className="w-20 shrink-0 text-end tabular-nums">
                    {o.occupancy_pct}% <span className="text-xs text-muted-ink">({o.booked})</span>
                  </span>
                </div>
              ))}
            </div>
          </Section>

          {snap.audits && (
            <Section title={t("Night audits")}>
              {snap.audits.length === 0 && (
                <p className="text-sm text-muted-ink">{t("No night audits yet.")}</p>
              )}
              {snap.audits.map((a) => (
                <Line
                  key={a.name}
                  label={day(a.business_date, {
                    weekday: "short",
                    day: "numeric",
                    month: "short",
                    year: "numeric",
                  })}
                  value={
                    a.has_pack ? (
                      <span className="inline-flex items-center gap-1 text-accent-ink">
                        <FileText className="size-4" aria-hidden />
                        {t("Audit pack")}
                      </span>
                    ) : (
                      t(a.status)
                    )
                  }
                  to={a.has_pack ? `/end-of-day/pack/${encodeURIComponent(a.name)}` : undefined}
                />
              ))}
            </Section>
          )}

          <Section title={t("More reports")}>
            {apps.has("finance") && <Line label={t("Manager flash")} value="" to="/reports/flash" />}
            {apps.has("revenue") && <Line label={t("Revenue dashboard")} value="" to="/dashboard" />}
            <Line label={t("All reports")} value="" to="/reports" />
          </Section>
        </>
      )}
    </div>
  )
}
