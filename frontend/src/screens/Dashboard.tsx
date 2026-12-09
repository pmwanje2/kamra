import { useCallback, useEffect, useRef, useState } from "react"
import { Link, useOutletContext, useSearchParams } from "react-router-dom"
import { SERVICE_ROLE } from "../lib/brand"
import { useAuth } from "../lib/auth"
import { useRealtime } from "../lib/realtime"
import type { ShellContext } from "../AppShell"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card"
import { activeMoneyLocale, cur, fmtAmount, fmtMoney } from "../lib/money"
import { useT } from "../lib/i18n"
import {
  BasisBadge,
  DepartmentTable,
  KpiCard,
  OutletSalesTable,
  PeriodSelector,
  RevenueBridge,
  TrendTable,
  type TrendDay,
} from "../components/analytics"
import type { PeriodId, PeriodPayload } from "../types/analytics"

const inr = (n: unknown) => fmtAmount(n)
const count = (n: unknown) => Number(n).toLocaleString(activeMoneyLocale())
const labels = { day: "Today", mtd: "Month to date", ytd: "Year to date" }
export function usePeriod(): PeriodId {
  const [params] = useSearchParams()
  const id = params.get("period")
  return id === "mtd" || id === "ytd" ? id : "day"
}
type Periods = Partial<Record<PeriodId, PeriodPayload>>
export interface OverviewData {
  periods?: Periods
  currency?: string
  available_rooms?: number
  total_rooms?: number
  sellable?: number
  rooms_occupied?: number
  rooms_sold?: number
  occupancy_now?: { sellable: number; occupied: number }
  statistics?: { mtd_revenue: number; adr: number; rooms_sold_mtd: number }
  today?: LegacyDay
  ytd?: LegacyDay
  mtd?: LegacyDay
  comparison?: { financial_year_start: string; periods: Period[] }
  revenue_today?: number
  room_revenue_today?: number
  adr?: number
  collections_today?: number
  collectionPeriod?: PeriodId
  collections?: { grand_total: number; modes?: { front_desk?: number; outlets?: number }[] }
  trend?: (TrendDay | PeriodPayload | (LegacyDay & { date: string }))[]
  date?: string
  outlet_warning?: { message: string } | null
  pending_tariffs?: number
  figures_hidden?: boolean
}
interface LegacyDay {
  outlets?: { outlet: string; name?: string; total: number }[]
  occupancy_pct?: number
  revparUnavailable?: boolean
  deferred_revenue?: number
  revpar?: number
  rooms_sold?: number
  rooms_occupied?: number
  available_rooms?: number
  adr?: number
  total_revenue?: number
  room_revenue?: number
  other_revenue?: number
  allowances?: number
  fnb_revenue?: number
  projected_room_revenue?: number
}
export interface PortfolioRow extends OverviewData {
  property: string
  property_name: string
  outstanding?: number
  arrivals?: number
  departures?: number
  in_house?: number
}

type Metric = "occupancy_pct" | "rooms_sold" | "room_revenue" | "total_revenue" | "adr" | "revpar"
interface Period {
  id: "today" | "mtd" | "ytd" | "on_the_books"
  from_date: string
  to_date: string
  ly_from_date: string
  ly_to_date: string
  this_year: Partial<Record<Metric, number>> & LegacyDay
  last_year: Partial<Record<Metric, number>>
  change_pct: Partial<Record<Metric, number | null>>
}
interface Figures {
  sold?: number
  occupied?: number
  sellable?: number
  ooo?: number
  earned?: number
  occupancy?: number
  adr?: number
  revpar?: number
  trevpar?: number
  total?: number
  collected?: number
  desk?: number
  outlets?: number
  projected?: number
}
function divide(n?: number, d?: number) {
  return n != null && d ? n / d : undefined
}
function figures(data: OverviewData, id: PeriodId): Figures {
  const p = data.periods?.[id]
  if (p) {
    const projected = p.projected?.room_revenue ?? p.projected?.projected_room_revenue ?? p.projected?.earned
    return {
      sold: p.rooms.sold,
      occupied: p.rooms.occupied,
      sellable: p.supply.sellable,
      ooo: p.supply.ooo,
      earned: p.rooms.earned,
      occupancy: p.rooms.occupancy_pct,
      adr: p.rooms.adr,
      revpar: p.rooms.revpar,
      trevpar: p.trevpar,
      total: p.total_revenue,
      collected: p.collections.total,
      desk: p.collections.front_desk,
      outlets: p.collections.outlets,
      projected: typeof projected === "number" ? projected : undefined,
    }
  }

  const daily = id === "day"
  const selected = daily ? data.today : id === "mtd" ? data.mtd : data.ytd
  const row = selected ?? data.comparison?.periods.find((p) => p.id === (daily ? "today" : id))?.this_year
  const stats = id === "mtd" ? data.statistics : undefined
  const earned = row?.room_revenue ?? (daily ? data.room_revenue_today : undefined)
  const total = row?.total_revenue ?? (daily ? data.revenue_today : undefined) ?? stats?.mtd_revenue
  const sellable =
    row?.available_rooms ??
    (daily ? (data.sellable ?? data.occupancy_now?.sellable ?? data.available_rooms) : undefined)
  const occupied =
    row?.rooms_occupied ?? (daily ? (data.rooms_occupied ?? data.occupancy_now?.occupied) : undefined)
  const sold = row?.rooms_sold ?? stats?.rooms_sold_mtd ?? (daily ? data.rooms_sold : undefined)
  const ratio = divide(occupied, sellable)
  const collections = id === (data.collectionPeriod ?? "day") ? data.collections : undefined
  return {
    sold,
    occupied,
    sellable,
    earned,
    total,
    occupancy: ratio == null ? selected?.occupancy_pct : ratio * 100,
    ooo: daily && data.total_rooms != null && sellable != null ? data.total_rooms - sellable : undefined,
    adr: row?.adr ?? stats?.adr ?? (daily ? data.adr : undefined),
    revpar: selected?.revparUnavailable ? undefined : (selected?.revpar ?? divide(earned, sellable)),
    trevpar: divide(total, sellable),
    collected: collections?.grand_total ?? (daily ? data.collections_today : undefined),
    desk: collections?.modes?.every((m) => m.front_desk != null)
      ? collections.modes.reduce((sum, m) => sum + m.front_desk!, 0)
      : undefined,
    outlets: collections?.modes?.every((m) => m.outlets != null)
      ? collections.modes.reduce((sum, m) => sum + m.outlets!, 0)
      : undefined,
    projected: row?.projected_room_revenue,
  }
}
function Hero({
  f,
  id,
  currency,
  status,
  unlabelledCurrency = false,
}: {
  unlabelledCurrency?: boolean
  f: Figures
  id: PeriodId
  currency?: string
  status?: PeriodPayload["status"]
}) {
  const { t, lang } = useT()
  const money = (n?: number) => (n == null ? null : unlabelledCurrency ? fmtAmount(n) : fmtMoney(n, currency))
  const basis =
    f.sellable == null
      ? t(labels[id])
      : t("{period} · {sellable} sellable", { period: t(labels[id]), sellable: f.sellable })
  const supply =
    f.occupied != null && f.sellable != null && f.ooo != null
      ? t("{sold} of {sellable} sellable · {ooo} OOO", { sold: f.occupied, sellable: f.sellable, ooo: f.ooo })
      : basis
  const items = (pairs: [string, string | number | null | undefined][]) =>
    pairs.map(([label, value]) => ({ label: t(label), value: value ?? "—" }))
  function rateItems(
    label: string,
    rate: number | undefined,
    denominator: number | undefined,
    denominatorLabel: string,
  ) {
    // Reported ADR can use service-night revenue and exclude rate categories.
    // Never explain it with gross room revenue when those operands disagree.
    if (rate != null && money(rate) !== money(divide(f.earned, denominator))) {
      return items([
        [label, money(rate)],
        ["View calculation", t("Unavailable")],
      ])
    }
    return items([
      ["Earned room revenue", money(f.earned)],
      [denominatorLabel, denominator],
    ])
  }
  const cards = [
    {
      title: "Occupancy",
      value:
        f.occupancy == null
          ? null
          : new Intl.NumberFormat(lang, { style: "unit", unit: "percent" }).format(f.occupancy),
      basis: supply,
      items: items([
        ["Occupied", f.occupied],
        ["Sellable rooms", f.sellable],
      ]),
    },
    {
      title: "ADR",
      value: money(f.adr),
      items: rateItems("ADR", f.adr, f.sold, "Rooms sold"),
    },
    {
      title: "RevPAR",
      value: money(f.revpar),
      items: rateItems("RevPAR", f.revpar, f.sellable, "Sellable rooms"),
    },
    {
      title: "TRevPAR",
      value: money(f.trevpar),
      items: items([
        ["Total revenue", money(f.total)],
        ["Sellable rooms", f.sellable],
      ]),
    },
    {
      title: "Total revenue",
      value: money(f.total),
      items: items([
        ["Earned room revenue", money(f.earned)],
        ["Other", money(f.total != null && f.earned != null ? f.total - f.earned : undefined)],
      ]),
    },
    {
      title: "Collections",
      value: money(f.collected),
      items: items([
        ["Front Desk", money(f.desk)],
        ["Outlets", money(f.outlets)],
      ]),
    },
  ]
  return (
    <section
      aria-label={t("Revenue Dashboard")}
      className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6 [&>.rounded-xl]:relative [&_button[aria-haspopup=dialog]]:after:absolute [&_button[aria-haspopup=dialog]]:after:inset-0"
    >
      {cards.map((card) => (
        <KpiCard
          key={card.title}
          title={t(card.title)}
          value={card.value}
          basis={card.basis ?? basis}
          status={status ?? "unavailable"}
          reconciliation={{ steps: [basis], items: card.items }}
        />
      ))}
    </section>
  )
}

function DailyTrend({ data }: { data: OverviewData }) {
  const { t, lang } = useT()
  const rows = data.trend ?? []
  const legacy = rows.filter(
    (row): row is LegacyDay & { date: string } => "date" in row && !("period" in row) && !("rooms" in row),
  )
  if (legacy.length)
    return (
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <caption>{t("Daily performance")}</caption>
          <thead>
            <tr>
              {[
                "Date",
                "Rooms sold",
                "Occupancy %",
                "Earned room revenue",
                "Total revenue",
                "ADR",
                "RevPAR",
                "TRevPAR",
              ].map((label) => (
                <th key={label}>{t(label)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {legacy.slice(-14).map((row) => {
              const occ = divide(row.rooms_occupied, row.available_rooms)
              return (
                <tr key={row.date}>
                  <th scope="row">{row.date}</th>
                  <td>{row.rooms_sold ?? "—"}</td>
                  <td>{occ == null ? "—" : (occ * 100).toLocaleString(lang) + "%"}</td>
                  {[
                    row.room_revenue,
                    row.total_revenue,
                    row.adr,
                    row.revpar ?? divide(row.room_revenue, row.available_rooms),
                    divide(row.total_revenue, row.available_rooms),
                  ].map((n, i) => (
                    <td key={i}>{n == null ? "—" : fmtMoney(n, data.currency)}</td>
                  ))}
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    )
  const days: TrendDay[] = []
  for (const row of rows) {
    if ("period" in row) days.push(row)
    else if ("rooms" in row) days.push({ date: row.to_date, period: row })
  }
  return <TrendTable days={days} />
}

export function Overview({ data, id, owner = false }: { data: OverviewData; id: PeriodId; owner?: boolean }) {
  const { t } = useT()
  const period = data.periods?.[id]
  const f = figures(data, id)
  const currency = period?.currency ?? data.currency
  const legacyDay = !period && (id === "day" ? data.today : id === "mtd" ? data.mtd : data.ytd)
  return (
    <>
      <Hero f={f} id={id} currency={currency} status={period?.status} />
      {id === "day" && (period?.status === "open" || f.projected != null) && (
        <section className="grid gap-3 sm:grid-cols-2">
          {(["Posted", "Projected"] as const).map((label) => {
            const rate = label === "Posted" ? f.revpar : divide(f.projected, f.sellable)
            return (
              <KpiCard
                key={label}
                title={t(label) + " · " + t("RevPAR")}
                value={rate == null ? null : fmtMoney(rate, currency)}
                basis={t("{period} · {sellable} sellable", {
                  period: t("Today"),
                  sellable: f.sellable ?? "—",
                })}
                status={label === "Posted" ? "open" : "projected"}
              />
            )
          })}
        </section>
      )}
      {(!owner || legacyDay) && (
        <section>
          <h2>{t("Operated departments")}</h2>
          {legacyDay ? (
            <dl>
              {(
                [
                  ["Rooms", legacyDay.room_revenue],
                  ["Food & Beverage", legacyDay.fnb_revenue],
                  ["Other", legacyDay.other_revenue],
                  ["Allowances", legacyDay.allowances],
                ] as const
              ).map(([label, amount]) => (
                <div key={label} className="flex justify-between">
                  <dt>{t(label)}</dt>
                  <dd>{amount == null ? "—" : fmtMoney(amount, currency)}</dd>
                </div>
              ))}
            </dl>
          ) : (
            <DepartmentTable periods={period ? [period] : []} />
          )}
        </section>
      )}
      <section>
        <h2>{t("Outlets")}</h2>
        {period ? (
          <OutletSalesTable period={period} />
        ) : legacyDay && legacyDay.outlets && !data.outlet_warning ? (
          <dl>
            {legacyDay.outlets.length === 0 && (
              <div>
                <dt>{t("No data")}</dt>
              </div>
            )}
            {legacyDay.outlets.map((row) => (
              <div key={row.outlet}>
                <dt>{row.name ?? row.outlet}</dt>
                <dd>{fmtMoney(row.total, currency)}</dd>
              </div>
            ))}
          </dl>
        ) : (
          <BasisBadge status="unavailable" />
        )}
      </section>
      <section>
        {!period && <h2>{t("Revenue bridge")}</h2>}
        {period ? (
          <RevenueBridge period={period} />
        ) : legacyDay && legacyDay.deferred_revenue != null ? (
          <dl>
            <dt>{t("Closing deferred revenue")}</dt>
            <dd>{fmtMoney(legacyDay.deferred_revenue, currency)}</dd>
          </dl>
        ) : (
          <BasisBadge status="unavailable" />
        )}
      </section>
      {!owner && (
        <section>
          <h2>{t("Trailing 14 days")}</h2>
          <DailyTrend data={data} />
        </section>
      )}
    </>
  )
}

function propertyCurrency(data: OverviewData, id: PeriodId) {
  return data.periods?.[id]?.currency?.trim().toUpperCase() || data.currency?.trim().toUpperCase()
}

type AuditPeriod = LegacyDay & {
  food?: number
  beverage?: number
  other?: number
  usali_departments?: { name: string; net: number }[]
  label: string
  from_date: string
  to_date: string
  collections?: OverviewData["collections"]
  outlet_warning?: OverviewData["outlet_warning"]
}
export async function readAuditPeriod(property: string, id: PeriodId, date?: string) {
  // The endpoint defaults to yesterday. Always request the snapshot business date.
  if (!date) return undefined
  const report = await call<{ periods: AuditPeriod[] }>("kamra.audit_report.night_audit_report", {
    property,
    date,
  }).catch(() => null)
  if (!Array.isArray(report?.periods)) return undefined
  return report.periods.find((p) => p.label === (id === "day" ? "Day" : labels[id]) && p.to_date === date)
}
const dayMs = 86400000
async function flashSpans(property: string, start: number, end: number) {
  const parts: OverviewData[] = []
  const iso = (utc: number) => new Date(utc).toISOString().slice(0, 10)
  for (let lower = start; lower <= end; lower += 92 * dayMs) {
    parts.push(
      await call<OverviewData>("kamra.reports.manager_flash", {
        property,
        from_date: iso(lower),
        date: iso(Math.min(end, lower + 91 * dayMs)),
      }),
    )
  }
  return parts
}

async function auditOccupied(property: string, audit: AuditPeriod) {
  if (audit.rooms_occupied != null) return audit.rooms_occupied
  const { available_rooms: supply, occupancy_pct: pct, rooms_sold: sold } = audit
  if (supply == null || pct == null || sold == null) return undefined
  if (!supply) return sold === 0 ? 0 : undefined
  // The audit rounds occupancy to one decimal. Only infer nights when exactly
  // one integer in the reported rounding interval is possible after exclusions.
  const tenths = Math.round(pct * 10)
  const min = Math.max(0, Math.ceil(((2 * tenths - 1) * supply) / 2000))
  const max = Math.min(sold, Math.floor(((2 * tenths + 1) * supply) / 2000))
  if (min === max) return min
  if (min > max) return undefined
  const parts = await flashSpans(property, Date.parse(audit.from_date), Date.parse(audit.to_date)).catch(
    () => [],
  )
  if (!parts.length || parts.some((p) => p.today?.rooms_occupied == null || p.today.available_rooms == null))
    return undefined
  const counted = parts.reduce((sum, p) => sum + p.today!.rooms_occupied!, 0)
  const sellable = parts.reduce((sum, p) => sum + p.today!.available_rooms!, 0)
  return sellable === supply && counted >= min && counted <= max ? counted : undefined
}

export async function selectedOverview(
  property: string,
  id: PeriodId,
  data: OverviewData,
): Promise<OverviewData> {
  if (data.figures_hidden || data.periods?.[id]) return data
  const range = data.comparison?.periods.find((p) => p.id === (id === "day" ? "today" : id))
  if (id === "ytd") {
    const audit = await readAuditPeriod(property, id, range?.to_date ?? data.date)
    if (audit && (!range || audit.from_date === range.from_date))
      return {
        ...data,
        ytd: {
          ...audit,
          rooms_occupied: await auditOccupied(property, audit),
          fnb_revenue:
            audit.usali_departments?.find((row) => row.name === "Food & Beverage")?.net ??
            audit.fnb_revenue ??
            (audit.food != null && audit.beverage != null ? audit.food + audit.beverage : undefined),
          other_revenue:
            audit.usali_departments?.find((row) => row.name === "Other Operated Departments")?.net ??
            audit.other_revenue ??
            audit.other,
        },
        collections: audit.collections,
        collectionPeriod: id,
        outlet_warning: audit.outlet_warning,
      }
    if (!range) return data
  }
  const query = (from_date?: string, date?: string) =>
    call<OverviewData>("kamra.reports.manager_flash", { property, from_date, date })
  try {
    const start = Date.parse(range?.from_date ?? ""),
      end = Date.parse(range?.to_date ?? "")
    if (id === "ytd" && end - start >= 92 * dayMs) {
      const parts = await flashSpans(property, start, end)
      const totals: LegacyDay = { adr: range?.this_year.adr }
      for (const field of [
        "rooms_sold",
        "rooms_occupied",
        "available_rooms",
        "room_revenue",
        "total_revenue",
        "fnb_revenue",
        "other_revenue",
        "allowances",
      ] as const) {
        if (parts.every((part) => part.today?.[field] != null))
          totals[field] = parts.reduce((acc, p) => acc + p.today![field]!, 0)
      }
      // Range comparisons expose fiscal ADR. RevPAR uses sellable room nights;
      // rounded category-adjusted component rates cannot recover its numerator.
      if (
        parts.some(
          (p) =>
            p.today?.revpar != null &&
            fmtAmount(p.today.revpar, data.currency) !==
              fmtAmount(divide(p.today.room_revenue, p.today.available_rooms), data.currency),
        )
      ) {
        totals.revparUnavailable = true
      }
      const collections = parts.every((p) => p.collections?.grand_total != null)
        ? {
            grand_total: parts.reduce((acc, p) => acc + p.collections!.grand_total, 0),
            modes: parts.every((p) => p.collections?.modes)
              ? parts.flatMap((p) => p.collections!.modes!)
              : undefined,
          }
        : undefined
      return {
        ...data,
        ytd: totals,
        collections,
        collectionPeriod: id,
        trend: parts.flatMap((p) => p.trend ?? []).slice(-14),
      }
    }
    const flash = await query(range?.from_date, range?.to_date ?? data.date)
    if (!flash) return data
    const selected = id === "ytd" ? flash.today : id === "mtd" ? (flash.mtd ?? flash.today) : flash.today
    return {
      ...data,
      ...flash,
      comparison: data.comparison,
      [id === "day" ? "today" : id]: selected,
      collectionPeriod: range ? id : "day",
    }
  } catch {
    // Preserve the complete comparison and current balances when enrichment fails.
    return data
  }
}

export async function loadPortfolio(id: PeriodId) {
  const result = await call<{ properties: PortfolioRow[] }>("kamra.dashboards.portfolio_dashboard", {})
  return Promise.all(
    result.properties.map(async (row) => {
      let data: OverviewData = row
      if (!row.periods?.[id] && !(id === "mtd" ? row.mtd : id === "ytd" ? row.ytd : row.today)) {
        const detail = await call<OverviewData>("kamra.dashboards.property_dashboard", {
          property: row.property,
          with_comparison: 1,
        }).catch(() => null)
        if (detail && !detail.figures_hidden) data = await selectedOverview(row.property, id, detail)
      }
      const currency =
        propertyCurrency(data, id) ||
        propertyCurrency(row, id) ||
        (
          await call<{ currency?: string }>("kamra.api.property_locale", { property: row.property }).catch(
            () => null,
          )
        )?.currency
          ?.trim()
          .toUpperCase()
      const merged = { ...row, ...data, currency }
      // Daily portfolio receipts and revenue are the amounts displayed in its property rows.
      if (id === "day" && !merged.periods?.day) {
        if (row.collections_today != null) merged.collections = { grand_total: row.collections_today }
        if (row.revenue_today != null) merged.today = { ...merged.today, total_revenue: row.revenue_today }
      }
      return merged
    }),
  )
}

export function PortfolioView({ rows, id }: { rows: PortfolioRow[]; id: PeriodId }) {
  const { t } = useT()
  const groups = new Map<string, PortfolioRow[]>()
  for (const row of rows) {
    const key = propertyCurrency(row, id) || "?" + row.property
    groups.set(key, [...(groups.get(key) ?? []), row])
  }
  return (
    <>
      {new Set(rows.map((row) => propertyCurrency(row, id)).filter(Boolean)).size > 1 && (
        <p role="status">{t("Currencies differ")}</p>
      )}
      {Array.from(groups, ([key, group]) => {
        const currency = key.startsWith("?") ? undefined : key
        const values = group.map((row) => figures(row, id))
        function sum(field: keyof Figures) {
          let result = 0
          for (const row of values) {
            const n = row[field]
            if (n == null) return undefined
            result += n
          }
          return result
        }
        const occupied = sum("occupied"),
          sellable = sum("sellable"),
          earned = sum("earned"),
          sold = sum("sold"),
          total = sum("total")
        const ratio = divide(occupied, sellable)
        const status = group.every((r) => r.periods?.[id])
          ? group.some((r) => r.periods?.[id]?.status === "open")
            ? "open"
            : "closed"
          : undefined
        return (
          <section key={key} className="space-y-3">
            <h2>{currency ?? group[0].property_name}</h2>
            <Hero
              id={id}
              currency={currency}
              unlabelledCurrency={!currency}
              status={status}
              f={
                values.length === 1
                  ? values[0]
                  : {
                      occupied,
                      sellable,
                      earned,
                      sold,
                      total,
                      ooo: sum("ooo"),
                      occupancy: ratio == null ? undefined : ratio * 100,
                      adr: values.every(
                        (f, i) =>
                          group[i].periods?.[id] ||
                          f.adr == null ||
                          fmtAmount(f.adr, currency) === fmtAmount(divide(f.earned, f.sold), currency),
                      )
                        ? divide(earned, sold)
                        : undefined,
                      revpar: values.every(
                        (f, i) =>
                          group[i].periods?.[id] ||
                          (f.revpar != null &&
                            fmtAmount(f.revpar, currency) ===
                              fmtAmount(divide(f.earned, f.sellable), currency)),
                      )
                        ? divide(earned, sellable)
                        : undefined,
                      trevpar: divide(total, sellable),
                      collected: sum("collected"),
                      desk: sum("desk"),
                      outlets: sum("outlets"),
                    }
              }
            />
            <h3>{t("By property")}</h3>
            {group.map((row, index) => (
              <div key={row.property} className="flex flex-wrap justify-between gap-3">
                <strong>{row.property_name}</strong>
                <span>
                  {t("Total revenue")}{" "}
                  {values[index].total == null ? "—" : fmtAmount(values[index].total, currency)}
                </span>
                <span>
                  {t("Collections")}{" "}
                  {values[index].collected == null && id === "day" && row.collections_today != null
                    ? fmtAmount(row.collections_today, currency)
                    : values[index].collected == null
                      ? "—"
                      : fmtAmount(values[index].collected, currency)}
                </span>
                {row.outstanding != null && (
                  <span>
                    {t("Outstanding")} {fmtAmount(row.outstanding, currency)}
                  </span>
                )}
                {id === "day" && (
                  <span>
                    {t("Arrivals")} {row.arrivals ?? "—"} · {t("Departures")} {row.departures ?? "—"} ·{" "}
                    {t("In house")} {row.in_house ?? "—"}
                  </span>
                )}
                {row.outlet_warning && <p role="status">{row.outlet_warning.message}</p>}
              </div>
            ))}
          </section>
        )
      })}
    </>
  )
}

export default function Dashboard() {
  const { t } = useT()
  const id = usePeriod()
  const { roles } = useAuth()
  const frontDeskOnly =
    roles.includes("Front Desk") &&
    !roles.some((role) =>
      [
        "Finance",
        "Night Auditor",
        SERVICE_ROLE,
        "Revenue Manager",
        "Owner Approver",
        "Accounts Manager",
        "Accounts User",
        "Administrator",
        "Hotel Admin",
        "System Manager",
      ].includes(role),
    )
  const { property } = useOutletContext<ShellContext>()
  const [multi, setMulti] = useState(false)
  const [portfolio, setPortfolio] = useState(false)
  const [prop, setProp] = useState<OverviewData | null>(null)
  const [rows, setRows] = useState<PortfolioRow[] | null>(null)
  const [error, setError] = useState("")
  const request = useRef(0)
  useEffect(() => {
    call<unknown[]>("kamra.api.my_properties")
      .then((p) => setMulti(p?.length > 1))
      .catch(() => setMulti(false))
  }, [])
  const load = useCallback(() => {
    const token = ++request.current
    setError("")
    if (frontDeskOnly) {
      setProp(null)
      setRows(null)
      setError(t("The revenue dashboard is for Finance, Revenue and managers."))
      return
    }
    if (!property) return
    const handleError = (e: unknown) => {
      if (token === request.current) {
        setProp(null)
        setRows(null)
        setError(serverError(e))
      }
    }
    if (portfolio) {
      loadPortfolio(id)
        .then((rows) => {
          if (token === request.current) setRows(rows)
        })
        .catch(handleError)
    } else {
      call<OverviewData>("kamra.dashboards.property_dashboard", { property, with_comparison: 1 })
        .then(async (d) => {
          if (token === request.current) {
            d = await selectedOverview(property, id, d)
            if (token !== request.current) return
            setProp(d.figures_hidden ? null : d)
            if (d.figures_hidden) setError(t("The revenue dashboard is for Finance, Revenue and managers."))
          }
        })
        .catch(handleError)
    }
  }, [property, portfolio, id, frontDeskOnly, t])
  useEffect(() => {
    setProp(null)
    setRows(null)
    load()
    return () => {
      request.current++
    }
  }, [load])
  useRealtime(load)
  return (
    <div className="space-y-5">
      <h1 className="text-xl font-semibold">{t("Revenue Dashboard")}</h1>
      <Link to="/owner">{t("Owner view")}</Link>
      {multi && !frontDeskOnly && (
        <div className="flex gap-3">
          {[false, true].map((all) => (
            <button key={String(all)} aria-pressed={portfolio === all} onClick={() => setPortfolio(all)}>
              {t(all ? "All properties" : "This property")}
            </button>
          ))}
        </div>
      )}
      {error && <p role="alert">{error}</p>}
      {!error && !frontDeskOnly && <PeriodSelector />}
      {!frontDeskOnly && portfolio && rows && <PortfolioView rows={rows} id={id} />}
      {!frontDeskOnly && !portfolio && prop && (
        <>
          {!!prop.pending_tariffs && (
            <Link to="/tariffs?tab=pending">{t("Pending approval ({n})", { n: prop.pending_tariffs })}</Link>
          )}
          {prop.outlet_warning && <p role="status">{prop.outlet_warning.message}</p>}
          <Overview data={prop} id={id} />
          {prop.comparison && <Comparison data={prop.comparison} id={id} />}
          <nav className="flex gap-4">
            <Link to="/housekeeping">{t("Housekeeping")}</Link>
            <Link to="/billing">{t("Finance")}</Link>
          </nav>
        </>
      )}
    </div>
  )
}
const METRICS: [Metric, "pct" | "count" | "money"][] = [
  ["occupancy_pct", "pct"],
  ["rooms_sold", "count"],
  ["room_revenue", "money"],
  ["total_revenue", "money"],
  ["adr", "money"],
  ["revpar", "money"],
]

/** This year against the same dates last year: today, month to date, year
 * to date (from the country's financial year) and the next 90 days on the
 * books against what last year sold. kamra.dashboards.comparison */
function Comparison({ data, id }: { data: NonNullable<OverviewData["comparison"]>; id: PeriodId }) {
  const { t } = useT()
  const p = data.periods.find((row) => row.id === (id === "day" ? "today" : id))
  if (!p) return null
  const metricLabel: Record<Metric, string> = {
    occupancy_pct: t("Occupancy"),
    rooms_sold: t("Rooms sold"),
    room_revenue: t("Room revenue"),
    total_revenue: t("Total revenue"),
    adr: t("ADR"),
    revpar: t("RevPAR"),
  }
  const show = (v: number | undefined, kind: string) =>
    v == null ? "" : kind === "pct" ? `${v}%` : kind === "money" ? `${cur()}${inr(v)}` : count(v)
  const range = (a: string, b: string) => (a === b ? a : t("{from} to {to}", { from: a, to: b }))
  return (
    <Card>
      <CardHeader className="flex flex-wrap items-center justify-between gap-2">
        <CardTitle>{t("This year against last year")}</CardTitle>
      </CardHeader>
      <CardContent>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-line text-xs font-medium text-muted-ink">
                <th className="py-2 pe-3 text-start" />
                <th className="py-2 pe-3 text-end" title={range(p.from_date, p.to_date)}>
                  {p.id === "on_the_books" ? t("On the books") : t("This year")}
                </th>
                <th className="py-2 pe-3 text-end" title={range(p.ly_from_date, p.ly_to_date)}>
                  {t("Last year")}
                </th>
                <th className="py-2 text-end">{t("Change %")}</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line-subtle">
              {METRICS.filter(([m]) => p.this_year[m] != null).map(([m, kind]) => {
                const ch = p.change_pct[m]
                return (
                  <tr key={m}>
                    <td className="py-1.5 pe-3 text-secondary-ink">{metricLabel[m]}</td>
                    <td className="py-1.5 pe-3 text-end font-semibold tabular-nums text-ink">
                      {show(p.this_year[m], kind)}
                    </td>
                    <td className="py-1.5 pe-3 text-end tabular-nums text-muted-ink">
                      {show(p.last_year[m], kind)}
                    </td>
                    <td
                      className={
                        "py-1.5 text-end tabular-nums " +
                        (ch == null || ch === 0
                          ? "text-muted-ink"
                          : ch > 0
                            ? "text-success-ink"
                            : "text-danger-ink")
                      }
                    >
                      {ch == null ? t("n/a") : `${ch > 0 ? "▲ +" : ch < 0 ? "▼ " : ""}${ch}%`}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        <p className="mt-2 text-[11px] text-muted-ink">
          {t("{this} against {last}. Year to date starts {fy}.", {
            this: range(p.from_date, p.to_date),
            last: range(p.ly_from_date, p.ly_to_date),
            fy: data.financial_year_start,
          })}
        </p>
      </CardContent>
    </Card>
  )
}
