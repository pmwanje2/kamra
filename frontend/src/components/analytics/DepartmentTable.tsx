import { Fragment, useState } from "react"
import { useT } from "../../lib/i18n"
import { fmtAmount } from "../../lib/money"
import type { DepartmentRevenueRow, PeriodPayload } from "../../types/analytics"
import { State, TableFrame, numeric, type AnalyticsState } from "./shared"

const periodLabels = { day: "Day", mtd: "MTD", ytd: "YTD" }
const amounts = ["net", "tax", "gross"] as const
const allowanceLabels = {
  rooms: "Rooms",
  fnb: "Food & Beverage",
  other: "Other Operated Departments",
  unallocated: "Unallocated allowances",
  prior_day_corrections: "Prior day corrections",
  closed_bill_credit_notes: "Closed-bill credit notes",
} as const
export function DepartmentTable({
  periods,
  ...state
}: AnalyticsState & { periods: readonly PeriodPayload[] }) {
  const { t } = useT()
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set())
  const currency = periods[0]?.currency
  const mixed = periods.some((p) => p.currency !== currency)
  function cells(values: readonly (number | null | undefined)[]) {
    return values.map((n, i) => (
      <td key={i} className={numeric}>
        {n == null ? "—" : fmtAmount(n, currency)}
      </td>
    ))
  }
  function rows(groups: DepartmentRevenueRow[][], parent = ""): React.ReactNode {
    const supplied = groups.flat()
    const labels = new Map<string, string>()
    if (!parent) {
      for (const [defaultKey, name] of [
        ["rooms", "Rooms"],
        ["fnb", "Food & Beverage"],
        ["banquets", "Banquets & Catering"],
        ["other", "Other Operated Departments"],
      ]) {
        const match = supplied.find((row) => row.key === defaultKey || row.name === name)
        labels.set(match?.key ?? defaultKey, match?.name ?? name)
      }
    }
    for (const row of supplied) labels.set(row.key, row.name)
    return Array.from(labels, ([key, label]) => {
      const id = parent + "/" + key
      const matches = groups.map((group) => group.find((row) => row.key === key))
      const children = matches.map((row) => row?.children ?? [])
      const open = expanded.has(id)
      return (
        <Fragment key={id}>
          <tr>
            <th scope="row" className={parent ? "ps-6 text-start" : "ps-2 text-start"}>
              {children.some((group) => group.length) ? (
                <button
                  type="button"
                  aria-expanded={open}
                  onClick={() =>
                    setExpanded((old) => {
                      const next = new Set(old)
                      if (open) next.delete(id)
                      else next.add(id)
                      return next
                    })
                  }
                >
                  {t(label)}
                </button>
              ) : (
                t(label)
              )}
            </th>
            {cells(matches.flatMap((row) => amounts.map((k) => row?.[k])))}
          </tr>
          {open && rows(children, id)}
        </Fragment>
      )
    })
  }
  return (
    <State
      {...state}
      error={state.error || (mixed ? "Currencies differ" : undefined)}
      empty={state.empty || !periods.length}
      warnings={[...(state.warnings ?? []), ...periods.flatMap((p) => p.warnings)]}
    >
      <TableFrame>
        <table className="w-full" aria-label={t("Operated departments")}>
          <thead>
            {periods.length > 1 && (
              <tr>
                <th rowSpan={2} scope="col">
                  {t("Operated departments")} ({currency})
                </th>
                {periods.map((p) => (
                  <th key={p.id} colSpan={3} scope="colgroup">
                    {t(periodLabels[p.id])}
                  </th>
                ))}
              </tr>
            )}
            <tr>
              {periods.length === 1 && (
                <th scope="col">
                  {t("Operated departments")} ({currency})
                </th>
              )}
              {periods.map((p) => (
                <Fragment key={p.id}>
                  {["Net", "Tax", "Gross"].map((label) => (
                    <th key={label} scope="col" className={numeric}>
                      {t(label)}
                    </th>
                  ))}
                </Fragment>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows(periods.map((p) => p.departments))}
            <tr>
              <th colSpan={1 + 3 * periods.length} className="text-start">
                {t("Allowances")}
              </th>
            </tr>
            {(Object.keys(allowanceLabels) as (keyof typeof allowanceLabels)[]).map((k) => (
              <tr key={k}>
                <th className="ps-6 text-start" scope="row">
                  {k === "unallocated" && periods.some((p) => p.allowances[k] !== 0) && (
                    <span aria-label={t("Warning")}>⚠ </span>
                  )}
                  {t(allowanceLabels[k])}
                </th>
                {cells(periods.flatMap((p) => [p.allowances[k], null, null]))}
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr>
              <th scope="row">{t("Total Operating Revenue")}</th>
              {cells(
                periods.flatMap((p) => {
                  const tax = p.departments.reduce((sum, row) => sum + row.tax, 0)
                  return [p.total_revenue, tax, p.total_revenue + tax]
                }),
              )}
            </tr>
          </tfoot>
        </table>
      </TableFrame>
    </State>
  )
}
