import { Fragment, useState } from "react"
import type { OutletSalesRow, PeriodPayload } from "../../types/analytics"
import { fmtAmount, roundMoney } from "../../lib/money"
import { useT } from "../../lib/i18n"
import { State, numeric, TableFrame, type AnalyticsState } from "./shared"

const tenderLabels = {
  cash: "Cash",
  card: "Card",
  mobile_money: "Mobile Money",
  room_charge: "Room Charge",
  direct_bill: "Direct Bill",
  package_allowance: "Package Allowance",
  other: "Other",
}
function Outlet({ row, currency }: { row: OutletSalesRow & { outlet_id?: string }; currency: string }) {
  const { t, lang } = useT()
  const [open, setOpen] = useState(false)
  const money = (n: number) => fmtAmount(n, currency)
  const mix = new Map(Object.keys(tenderLabels).map((key) => [key, 0]))
  for (const tender of row.tenders) {
    const key = mix.has(tender.class) ? tender.class : "other"
    mix.set(key, mix.get(key)! + tender.amount)
  }
  const balance = roundMoney(row.gross - row.tenders.reduce((sum, item) => sum + item.amount, 0), currency)
  const details: [string, string][] = [
    ["Food", money(row.food)],
    ["Non-Alcoholic Beverage", money(row.non_alcoholic_beverage)],
    ["Alcohol", money(row.alcohol)],
    ["Other", money(row.other)],
    ["Unclassified", money(row.unclassified)],
    ["Bills", row.bills.toLocaleString(lang)],
    ["Covers", row.covers.toLocaleString(lang)],
    ["Average check", money(row.average_check)],
    ["Net per cover", row.covers ? money(row.net / row.covers) : "—"],
    ["Item Discounts", money(row.item_discount)],
    ["Order Discounts", money(row.order_discount)],
  ]
  function detail(label: string, value: string) {
    return (
      <div key={label} className="flex justify-between">
        <dt>{t(label)}</dt>
        <dd className={numeric}>{value}</dd>
      </div>
    )
  }
  return (
    <Fragment>
      <tr>
        <th scope="row">
          <button type="button" className="underline" aria-expanded={open} onClick={() => setOpen(!open)}>
            {row.outlet || row.outlet_id || "—"}
          </button>
        </th>
        {[row.net, row.tax, row.gross].map((n, i) => (
          <td className={numeric} key={i}>
            {money(n)}
          </td>
        ))}
      </tr>
      {open && (
        <tr>
          <td colSpan={4} className="bg-subtle p-4">
            <dl>{details.map(([label, value]) => detail(label, value))}</dl>
            <h3>{t("Tender mix")}</h3>
            <dl>
              {Object.entries(tenderLabels).map(([key, label]) => detail(label, money(mix.get(key)!)))}
              {balance !== 0 && detail("Unreconciled Balance", money(balance))}
            </dl>
          </td>
        </tr>
      )}
    </Fragment>
  )
}
export function OutletSalesTable({ period, ...state }: AnalyticsState & { period?: PeriodPayload | null }) {
  const { t } = useT()
  return (
    <State
      {...state}
      empty={state.empty || !period?.outlets.length}
      warnings={[...(state.warnings ?? []), ...(period?.warnings ?? [])]}
    >
      <TableFrame>
        <table className="w-full">
          <thead>
            <tr>
              <th scope="col">
                {t("Outlet")} ({period?.currency})
              </th>
              {["Net", "Tax (VAT)", "Gross"].map((label) => (
                <th key={label} scope="col" className={numeric}>
                  {t(label)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {period?.outlets.map((row) => (
              <Outlet key={row.outlet} row={row} currency={period.currency} />
            ))}
          </tbody>
        </table>
      </TableFrame>
    </State>
  )
}
