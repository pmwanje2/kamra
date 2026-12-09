import { useT } from "../../lib/i18n"
import { fmtAmount } from "../../lib/money"
import type { PeriodPayload } from "../../types/analytics"
import { BasisBadge } from "./BasisBadge"
import { State, TableFrame, numeric, type AnalyticsState } from "./shared"
export type TrendDay = { date: string } & (
  | { period: PeriodPayload; outletUnavailable?: false; reason?: string }
  | { period: PeriodPayload; outletUnavailable: true; reason: string }
  | { period: null; outletUnavailable?: boolean; reason: string }
)
export function TrendTable({ days, ...state }: AnalyticsState & { days: readonly TrendDay[] }) {
  const { t, lang } = useT()
  const percent = new Intl.NumberFormat(lang, {
    style: "percent",
    maximumFractionDigits: new Intl.NumberFormat(lang).resolvedOptions().maximumFractionDigits,
  })
  const trailing = [...days].sort((a, b) => a.date.localeCompare(b.date)).slice(-14)
  return (
    <State {...state} empty={state.empty || !days.length}>
      <TableFrame>
        <table className="w-full">
          <caption>{t("Daily performance")}</caption>
          <thead>
            <tr>
              {[
                "Date",
                "Rooms sold",
                "Occupancy %",
                "Earned room revenue",
                "Outlet F&B revenue",
                "Total revenue",
                "ADR",
                "RevPAR",
                "TRevPAR",
                "Status",
              ].map((label) => (
                <th key={label} scope="col">
                  {t(label)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {trailing.map(({ date, period: p, reason, outletUnavailable }) => {
              const amount = (n: number | undefined) => (p && n != null ? fmtAmount(n, p.currency) : "—")
              const outletNet = p?.outlets.reduce((sum, row) => sum + row.net, 0)
              const values = [
                p?.rooms.sold.toLocaleString(lang),
                p && percent.format(p.rooms.occupancy_pct / 100),
                amount(p?.rooms.earned),
                amount(outletUnavailable ? undefined : outletNet),
                amount(p?.total_revenue),
                amount(p?.rooms.adr),
                amount(p?.rooms.revpar),
                amount(p?.trevpar),
              ]
              return (
                <tr key={date}>
                  <th scope="row">
                    <time dateTime={date}>{date}</time>
                    {p && <small className="block">{p.currency}</small>}
                  </th>
                  {values.map((v, i) => (
                    <td key={i} className={numeric}>
                      {v ?? "—"}
                    </td>
                  ))}
                  <td>
                    <BasisBadge status={p?.status ?? "unavailable"} />
                    {[...new Set([reason, ...(p?.warnings ?? [])])].filter(Boolean).map((w) => (
                      <span className="block rounded bg-warning-subtle text-warning-ink" key={w}>
                        {t(w!)}
                      </span>
                    ))}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </TableFrame>
    </State>
  )
}
