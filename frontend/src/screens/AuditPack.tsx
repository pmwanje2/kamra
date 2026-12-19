/*  The audit pack: the End of Day's final reports, read from the JSON the
    night audit saved on its Night Audit Run - so a past night prints
    exactly what was printed that night. One report at a time with Print /
    Download PDF (the browser's Save as PDF), or Print all as one A4 run. */

import { Fragment, createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { createPortal, flushSync } from "react-dom"
import { ArrowLeft, Clock, CheckCircle2, Download, Printer, TriangleAlert } from "lucide-react"
import { Link, useParams } from "react-router-dom"
import { reconcilingItems, tieOutItemState, tieOutState, tieOutLabels, tieOutPrecision, completeTieOut, auditPack, rebuildAuditPack, type ControlTieOutSummary, type Pack, type PackResponse } from "../lib/eod"
import { keptInErp, outletReferenceUrl, outletTillUrl } from "../lib/erpBooks"
import { serverError } from "../lib/resource"
import { Button } from "../components/ui/button"
import { Card } from "../components/ui/card"
import { Badge } from "../components/ui/badge"
import { fmtAmount, instantLabel, moneyDigits, moneyLocale, useLocale } from "../lib/money"
import { useT, t as translate, useUILanguage, uiDateLocale } from "../lib/i18n"
import { UnmatchedVoucherTable, StructuredPack as PackSheets, structuredTitles, structuredPrintWidth, chargeGroups, PackRevenue, PackOutlets, ProofBridge, OpeningReceiptWarning, RevisionBanner, revisionPack, OriginalCloseBadge } from "../components/audit-pack/StructuredPack"
import { RevenueBasisBadge } from "../components/analytics"
import { PrintOrientationControl } from "../components/PrintOrientationControl"
import { effectiveOrientation, measureWidth, printWithOrientation, storedOrientation, subscribeOrientation, type PrintOrientation, type PrintWidth } from "../lib/print"
export function StructuredPack(props: Omit<React.ComponentProps<typeof PackSheets>, "renderGL">) {
  const p = printablePack(props.p)
  return <>
    {(props.selected == null || props.selected === 0) && <PackWarnings p={p} />}
    <PackSheets {...props} p={p} renderGL={(gl, currency) => <ControlTieOutCard tieout={gl as ControlTieOutSummary} currency={currency} saved showVouchers={false} />} />
  </>
}
import { useAuth } from "../lib/auth"
import { cn } from "../lib/utils"
import { downloadCsv } from "../lib/csv"


/* eslint-disable @typescript-eslint/no-explicit-any */

export interface PackMoneyContext {
  currency?: string
  symbol?: string
}

/** Currency and symbol for the report / wizard's own property, so viewing
 *  another property's EOD or audit pack never formats with the header's locale. */
export const PackMoney = createContext<PackMoneyContext>({})

function usePackMoney() {
  const loc = useLocale()
  const ctx = useContext(PackMoney)
  const currency = ctx.currency || undefined
  const symbol =
    ctx.symbol !== undefined
      ? ctx.symbol
      : !currency || currency === loc.currency
        ? loc.currency_symbol
        : `${currency} `
  const money = (n: unknown) => fmtAmount(n, currency)
  return { currency, symbol, money }
}

export const fmtDay = (d: unknown) =>
  d
    ? new Date(String(d).slice(0, 10) + "T00:00:00").toLocaleDateString(uiDateLocale(moneyLocale()), {
        day: "2-digit",
        month: "short",
        year: "numeric",
      })
    : "-"

/** Inside an audit pack report every table offers CSV, named after the
 *  report and its business date. */
const PackExport = createContext<string | null>(null)

export interface Col {
  key: string
  label: string
  kind?: "money" | "num" | "date" | "text"
  render?: (row: any) => ReactNode
}

export function DataTable({
  cols,
  rows,
  empty,
  total,
  dense,
  compact,
  rowClass,
  exportName,
}: {
  cols: Col[]
  rows: any[]
  empty?: string
  total?: Record<string, ReactNode>
  compact?: boolean
  rowClass?: (row: any) => string
  dense?: boolean
  /** Shows an Export CSV button; the file gets this name. */
  exportName?: string
}) {
  const { t } = useT()
  const { money } = usePackMoney()
  const packName = useContext(PackExport)
  exportName = exportName ?? packName ?? undefined
  const cell = (c: Col, r: any) => {
    if (c.render) return c.render(r)
    const v = r?.[c.key]
    if (v === null || v === undefined || v === "") return "-"
    if (c.kind === "money") return money(v)
    if (c.kind === "date") return <span className="whitespace-nowrap">{fmtDay(v)}</span>
    return String(v)
  }
  const right = (c: Col) => (c.kind === "money" || c.kind === "num" ? "text-end tabular-nums" : "")
  const dataKind = (c: Col) => (c.kind === "money" ? "money" : c.kind === "num" ? "number" : c.kind === "date" ? "date" : undefined)
  // the file carries the raw figures, not the formatted cells
  const exportCsv = () =>
    downloadCsv(exportName!, cols.map((c) => t(c.label)), rows.map((r) => cols.map((c) => {
      const v = r?.[c.key]
      return typeof v === "number" || typeof v === "string" ? v : v == null ? null : String(v)
    })))
  return (
    <div className="overflow-x-auto print:overflow-visible">
      {exportName && rows.length > 0 && (
        <div className="mb-1 flex justify-end print:hidden">
          <Button variant="ghost" className="h-7 px-2 text-xs" onClick={exportCsv}>
            <Download className="size-3.5" aria-hidden />
            {t("Export CSV")}
          </Button>
        </div>
      )}
      {/* about 7rem a column on screen, so a wide report scrolls instead of
          numbers running into each other; print fits the page */}
      <table
        data-dense={cols.length >= 14 ? "" : undefined}
        style={{ ["--table-min" as string]: `${Math.max(32, cols.length * 7 + 3)}rem` }}
        className={cn("w-full print:min-w-0",
          dense ? "text-xs" : "text-sm", compact ? "min-w-0 [overflow-wrap:break-word]" : "min-w-[var(--table-min)]")}
      >
        <thead>
          <tr className="border-b border-line text-start text-[11px] font-medium uppercase tracking-wider text-muted-ink">
            {cols.map((c) => (
              <th
                key={c.key}
                data-kind={dataKind(c)}
                className={cn(
                  "px-2 py-1.5 text-start",
                  right(c),
                )}
              >
                {t(c.label)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-line-subtle">
          {rows.map((r, i) => (
            <tr key={i} className={cn("break-inside-avoid", rowClass?.(r))}>
              {cols.map((c, index) => {
                const Cell = compact && index === 0 ? "th" : "td"
                return <Cell key={c.key} scope={Cell === "th" ? "row" : undefined} data-kind={dataKind(c)}
                  className={cn("px-2 py-1.5 text-start align-top font-[inherit]", right(c))}>{cell(c, r)}</Cell>
              })}
            </tr>
          ))}
          {rows.length === 0 && (
            <tr>
              <td colSpan={cols.length} className="px-2 py-4 text-center text-muted-ink">
                {t(empty ?? "Nothing to report.")}
              </td>
            </tr>
          )}
        </tbody>
        {total && rows.length > 0 && (
          <tfoot>
            <tr className="border-t-2 border-control font-semibold">
              {cols.map((c) => (
                <td key={c.key} data-kind={dataKind(c)} className={cn("px-2 py-1.5", right(c))}>
                  {total[c.key] ?? ""}
                </td>
              ))}
            </tr>
          </tfoot>
        )}
      </table>
    </div>
  )
}

const sum = (rows: any[], key: string) =>
  rows.reduce((a, r) => a + Number(r?.[key] ?? 0), 0)

function Sub({ children }: { children: ReactNode }) {
  return (
    <h4 className="mb-1 mt-4 text-xs font-semibold uppercase tracking-wider text-muted-ink">
      {children}
    </h4>
  )
}

function Stat({ label, value }: { label: string; value: ReactNode }) {
  const { t } = useT()
  return (
    <div className="rounded-lg border border-line px-3 py-2">
      <div className="text-[11px] uppercase tracking-wider text-muted-ink">{t(label)}</div>
      <div className="mt-0.5 text-lg font-semibold tabular-nums text-ink">{value}</div>
    </div>
  )
}

/* --- the reports ---------------------------------------------------------- */

const amountCol = (key: string, label: string): Col => ({ key, label, kind: "money" })
const countCol = (key: string, label: string): Col => ({ key, label, kind: "num" })

export function OutletWarning({ warning }: { warning?: { message: string } | null }) {
  const { t } = useT()
  return warning ? <p role="status"><Badge tone="amber">{t("Unverified")}</Badge> {warning.message}</p> : null
}

function PostingTables({ section }: { section: Period }) {
  const { t } = useT()
  return <>
    <Sub>{t("Outlet postings to rooms")}</Sub>
    <OutletWarning warning={section.postings_warning}/>
    {!section.postings_warning && section.room_postings_unverified && <p>{t("Month-to-date room postings are unverified.")}</p>}
    <DataTable dense rows={(section.room_postings || []).map((r: Period) => ({...r, outlet:r.outlet_name || r.outlet}))} cols={[
      {key: "bill_no", label: "Bill"}, {key: "outlet", label: "Outlet"}, {key: "room", label: "Room"},
      {key: "guest_name", label: "Guest"}, {key: "folio", label: "Folio"}, amountCol("total", "Amount"),
      {key: "room_mismatch", label: "Mismatch", render: r => r.room_mismatch ? <Badge tone="amber">{t("Mismatch")}</Badge> : "—"},
    ]}/>
    <Sub>{t("Direct postings")}</Sub>
    <DataTable dense rows={section.direct_postings || []} cols={[
      {key: "outlet_name", label: "Outlet"}, {key: "posting_type", label: "Type"},
      {key: "reference", label: "Reference"}, {key: "party", label: "Party"},
      {key: "room", label: "Room"}, {key: "folio", label: "Folio"}, amountCol("amount", "Amount"),
    ]}/>
  </>
}

function RevenueCentres({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  return <>{(["day", "mtd"] as const).map(key => {
    const section = p.revenue_centres?.[key]
    if (!section) return <PackOutlets key={key} p={p} periodKey={key} />
    const sales = section.outlets || []
    return <section key={key} className="mb-6">
      <h4 className="font-semibold">{t(key === "day" ? "Day" : "Month to date")}</h4>
      <OutletWarning warning={section.outlet_warning}/>
      {p.version >= 3 ? <PackOutlets p={p} periodKey={key} /> : <>
      <Sub>{t("Outlet sales summary")}</Sub>
      <DataTable dense rows={sales} cols={[
        {key: "name", label: "Outlet"}, countCol("bills","Bills"), countCol("covers","Covers"),
        amountCol("food","Food"), amountCol("beverage","Beverage"), amountCol("other","Other"),
        amountCol("total","Net"), amountCol("tax","Tax"), amountCol("gross_total","Gross"),
      ]} total={{name:t("Total"), total:money(sum(sales,"total")), tax:money(sum(sales,"tax")), gross_total:money(sum(sales,"gross_total"))}}/>
      </>}
      {sales.some((o: Period) => o.cost_center || o.discounts || o.service_charge || o.tips || o.round_off || o.alcohol != null || o.non_alcoholic_beverage != null) && <>
        <Sub>{t("Sales detail")}</Sub>
        <DataTable dense rows={sales} cols={[{key:"name",label:"Outlet"},{key:"cost_center",label:"Cost centre"},
          {key:"usali_department",label:"Department"},amountCol("alcohol","Alcohol"),
          amountCol("non_alcoholic_beverage","Non-alcoholic beverages"),amountCol("discounts","Discounts"),
          amountCol("service_charge","Service charge"),amountCol("tips","Tips"),amountCol("round_off","Rounding")]}/>
      </>}
      <Sub>{t("Collections by mode and outlet")}</Sub>
      <DataTable rows={section.payments_by_mode || []} cols={[
        {key:"outlet_name",label:"Outlet"}, {key:"mode",label:"Mode"}, countCol("txns","Transactions"),
        amountCol("amount","Amount"), {key:"is_room_charge",label:"Settlement",render:r => t(r.is_room_charge ? "Room charge" : r.is_direct_bill ? "Direct bill" : "Direct payment")},
      ]}/>
      <PostingTables section={section}/>
      <Sub>{t("Outlet tax summary")}</Sub>
      <DataTable rows={section.taxes_by_account || []} cols={[
        {key:"account",label:"Account"}, {key:"description",label:"Description"},
        amountCol("taxable_net","Taxable net"), amountCol("tax_amount","Tax"),
      ]}/>
    </section>
  })}</>
}

function ManagerFlash({ p }: { p: Pack }) {
  const { t } = useT()
  const { money, symbol } = usePackMoney()
  const f = p.manager_flash || {}
  const today = f.today || p.statistics || {}
  const mtd = f.mtd || {}
  const mv = f.movement || {}
  const modes = f.collections?.modes || []
  return (
    <div>
      {f.outlet_warning && <p role="status">{f.outlet_warning.message}</p>}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <Stat label={translate("Occupancy")} value={`${today.occupancy_pct ?? 0}%`} />
        <Stat label={translate("ADR")} value={`${symbol}${money(today.adr)}`} />
        <Stat label={translate("RevPAR")} value={`${symbol}${money(today.revpar)}`} />
        <Stat label={translate("Total revenue")} value={`${symbol}${money(today.total_revenue)}`} />
      </div>
      <Sub>{t("Day and month to date")}</Sub>
      <DataTable
        cols={[
          { key: "label", label: "" },
          { key: "rooms_sold", label: "Rooms sold", kind: "num" },
          { key: "occupancy_pct", label: "Occ %", kind: "num" },
          { key: "room_revenue", label: "Room revenue", kind: "money" },
          { key: "fnb_revenue", label: "F&B revenue", kind: "money" },
          { key: "other_revenue", label: "Other revenue", kind: "money" },
          { key: "allowances", label: "Allowances", kind: "money" },
          { key: "adr", label: "ADR", kind: "money" },
          { key: "revpar", label: "RevPAR", kind: "money" },
          amountCol("trevpar", "TRevPAR"), amountCol("revpax", "RevPAX"),
        ]}
        rows={[
          { label: t("Day"), ...today },
          { label: t("Month to date"), ...mtd },
        ]}
      />
      <Sub>{t("Movement")}</Sub>
      <DataTable
        cols={[
          { key: "arrivals", label: "Arrivals", kind: "num" },
          { key: "departures", label: "Departures", kind: "num" },
          { key: "in_house", label: "In house", kind: "num" },
          { key: "no_shows", label: "No-shows", kind: "num" },
        ]}
        rows={[mv]}
      />
      <Sub>{t("Collections by mode")}</Sub>
      <DataTable
        cols={[
          { key: "mode", label: "Mode" },
          ...(modes.some((r: Period) => r.front_desk != null) ? [amountCol("front_desk", "Front desk"), amountCol("outlets", "Outlets")] : []),
          { key: "txns", label: "Transactions", kind: "num" },
          { key: "total", label: "Amount", kind: "money" },
        ]}
        rows={modes}
        total={{ mode: t("Total"), total: money(sum(modes, "total")) }}
      />
      {!!f.collections?.transfers?.length && <>
        <Sub>{t("Internal transfers and direct bills")}</Sub>
        <DataTable rows={f.collections.transfers} cols={[{key:"mode",label:"Mode"}, countCol("txns","Transactions"), amountCol("amount","Amount")]}/>
      </>}
    </div>
  )
}

function Journal({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const j = p.journal || { lines: [], subtotals: [] }
  const byCashier = useMemo(() => {
    const m = new Map<string, any[]>()
    for (const l of j.lines || []) {
      const k = l.cashier || "-"
      if (!m.has(k)) m.set(k, [])
      m.get(k)!.push(l)
    }
    return [...m.entries()]
  }, [j])
  const cols: Col[] = [
    { key: "date", label: "Date", kind: "date" },
    { key: "time", label: "Time" },
    { key: "room", label: "Room" },
    { key: "guest_name", label: "Guest" },
    { key: "transaction_code", label: "Code" },
    { key: "description", label: "Description" },
    { key: "debit", label: "Debit", kind: "money" },
    { key: "credit", label: "Credit", kind: "money" },
    { key: "cashier", label: "Cashier" },
  ]
  if (p.figures_hidden) return <DataTable rows={j.lines || []} cols={cols.filter(c=>c.kind !== "money" && c.key!=="description")}/>
  return (
    <div>
      {byCashier.length === 0 && <p className="text-sm text-muted-ink">{t("No postings on this business date.")}</p>}
      {byCashier.map(([cashier, lines]) => (
        <div key={cashier} className="mb-4">
          <Sub>{t("Cashier {c}", { c: cashier })}</Sub>
          <DataTable
            dense
            cols={cols}
            rows={lines}
            total={{
              description: t("Cashier total"),
              debit: money(sum(lines, "debit")),
              credit: money(sum(lines, "credit")),
            }}
          />
        </div>
      ))}
      <Sub>{t("Subtotals by cashier and transaction code")}</Sub>
      <DataTable
        dense
        cols={[
          { key: "cashier", label: "Cashier" },
          { key: "transaction_code", label: "Code" },
          { key: "description", label: "Description" },
          { key: "entries", label: "Entries", kind: "num" },
          { key: "debit", label: "Debit", kind: "money" },
          { key: "credit", label: "Credit", kind: "money" },
        ]}
        rows={j.subtotals || []}
        total={{
          description: t("Total"),
          debit: money(j.total_debit),
          credit: money(j.total_credit),
        }}
      />
      {p.revenue_centres?.day && <PostingTables section={p.revenue_centres.day}/>}
    </div>
  )
}

/** Till columns; the instant-mode bucket (system_upi) only where the
 *  country pack has instant modes. */
export const sessionCols = (): Col[] => [
  { key: "cashier_id", label: "Cashier", render: (r) => r.cashier_id || r.user_name || r.user },
  { key: "outlet", label: "Outlet / location", render: r => r.outlet_name || r.outlet || r.terminal || translate("Front desk") },
  { key: "status", label: "Status" },
  { key: "opening_float", label: "Float", kind: "money" },
  { key: "cash", label: "Cash", kind: "money" },
  { key: "card", label: "Card", kind: "money" },
  ...(instantLabel() ? [{ key: "upi", label: instantLabel(), kind: "money" as const }] : []),
  { key: "paid_outs", label: "Paid out", kind: "money" },
  { key: "expected_cash", label: "Expected", kind: "money" },
  { key: "counted_cash", label: "Counted", kind: "money" },
  {
    key: "foreign_drawers",
    label: "Foreign drawers",
    render: (r) => {
      const fds = (r.foreign_drawers as { currency: string; expected_fx: number; variance_fx?: number | null }[] | undefined) || []
      if (!fds.length) return "-"
      return fds
        .map((fd) => {
          const digits = moneyDigits(fd.currency)
          const eps = 0.5 * 10 ** -digits
          const base = `${fd.currency} ${fmtAmount(fd.expected_fx ?? 0, fd.currency)}`
          return fd.variance_fx != null && Math.abs(Number(fd.variance_fx)) >= eps
            ? `${base} (${fmtAmount(fd.variance_fx, fd.currency)})`
            : base
        })
        .join(" · ")
    },
  },
  { key: "variance", label: "Variance", kind: "money" },
]

function CashierSummary({ p }: { p: Pack }) {
  useUILanguage()
  const { money } = usePackMoney()
  const rows = p.cashier_sessions || []
  if (p.figures_hidden) return <DataTable rows={rows} cols={sessionCols().filter(c=>["cashier_id","outlet","status"].includes(c.key))}/>
  return (
    <>
    <OutletWarning warning={p.cashier_warning}/>
    <DataTable
      cols={sessionCols()}
      rows={rows}
      empty={translate("No cashier sessions on this business date.")}
      total={{
        cashier_id: "Total",
        cash: money(sum(rows, "cash")),
        card: money(sum(rows, "card")),
        upi: money(sum(rows, "upi")),
        expected_cash: money(sum(rows, "expected_cash")),
        counted_cash: money(sum(rows, "counted_cash")),
        variance: money(sum(rows, "variance")),
      }}
    />
      {(["mode", "user"] as const).map(key => p[`cashier_collections_by_${key}`] && <section key={key}>
        <Sub>{translate(key === "mode" ? "Collections by mode" : "Collections by user")}</Sub>
        <DataTable rows={p[`cashier_collections_by_${key}`]} cols={[{key,label:key === "mode" ? "Mode" : "User"}, amountCol("amount","Amount"),
          ...(key === "mode" ? [amountCol("attributed","Attributed to cashiers"),amountCol("difference","Difference")] : [])]}/>
      </section>)}
    </>
  )
}

function GuestLedger({ p }: { p: Pack }) {
  useUILanguage()
  const { money } = usePackMoney()
  const rows = p.in_house || []
  return (
    <DataTable
      cols={[
        { key: "room", label: "Room" },
        { key: "guest_name", label: "Guest" },
        { key: "reservation", label: "Confirmation" },
        { key: "check_in_date", label: "Arrival", kind: "date" },
        { key: "check_out_date", label: "Departure", kind: "date" },
        { key: "rate", label: "Rate", kind: "money" },
        { key: "folio", label: "Folio" },
        { key: "balance", label: "Balance", kind: "money" },
      ]}
      rows={rows}
      empty={translate("No guests in house.")}
      total={{ room: "Total", balance: money(sum(rows, "balance")) }}
    />
  )
}

function CityLedger({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const kept = keptInErp("/receivables")
  const loadError = p.errors?.city_ledger
  if (loadError || (!Array.isArray(p.city_ledger?.accounts) && kept)) {
    return (
      <div className="space-y-2 rounded-lg border border-warning-line bg-warning-subtle px-4 py-3 text-sm text-warning-ink">
        <p className="font-medium">
          {t("Not verified")} — {t("Company receivables could not be verified in the accounting system.")}
        </p>
        {kept && (
          <p>
            <a className="font-medium text-accent-ink underline" href={kept.url}>
              {t("Open {v0}", { v0: kept.label })}
            </a>
          </p>
        )}
      </div>
    )
  }
  const rows = p.city_ledger?.accounts || []
  // packs saved before due-date aging only carry the invoice-age buckets
  const byDue = rows.length === 0 || "not_due" in rows[0]
  return (
    <DataTable
      cols={
        byDue
          ? [
              { key: "company", label: "Company" },
              { key: "account_number", label: "Account" },
              { key: "credit_limit", label: "Credit limit", kind: "money" },
              { key: "credit_days", label: "Terms (days)" },
              { key: "not_due", label: "Not due", kind: "money" },
              { key: "d1_30", label: "1-30 overdue", kind: "money" },
              { key: "d31_60", label: "31-60", kind: "money" },
              { key: "d61_90", label: "61-90", kind: "money" },
              { key: "d90p", label: "90+", kind: "money" },
              { key: "open_balance", label: "Open balance", kind: "money" },
            ]
          : [
              { key: "company", label: "Company" },
              { key: "account_number", label: "Account" },
              { key: "credit_limit", label: "Credit limit", kind: "money" },
              { key: "current", label: "0-30", kind: "money" },
              { key: "b30", label: "31-60", kind: "money" },
              { key: "b60", label: "61-90", kind: "money" },
              { key: "b90", label: "91-120", kind: "money" },
              { key: "b90p", label: "120+", kind: "money" },
              { key: "open_balance", label: "Open balance", kind: "money" },
            ]
      }
      rows={rows}
      empty={translate("No city ledger accounts.")}
      total={{ company: "Total", open_balance: money(sum(rows, "open_balance")) }}
    />
  )
}

function DepositLedger({ p }: { p: Pack }) {
  useUILanguage()
  const { money } = usePackMoney()
  const d = p.deposit_ledger || { items: [] }
  return (
    <DataTable
      cols={[
        { key: "reservation", label: "Confirmation" },
        { key: "guest_name", label: "Guest" },
        { key: "check_in_date", label: "Arrival", kind: "date" },
        { key: "status", label: "Status" },
        { key: "folio", label: "Folio" },
        { key: "balance", label: "Balance", kind: "money" },
      ]}
      rows={d.items || []}
      empty={translate("No deposits held.")}
      total={{ reservation: "Total", balance: money(d.total) }}
    />
  )
}

const itemActionLabels = {
  pending_till: "Close till",
  pending_merge: "Wait for the POS merge",
  merge_failed: "Retry the POS merge",
  posted_cutoff: "Review the invoice posted after cutoff",
} as const

function PosEntryReferences({ opening, closing }: { opening?: string | null; closing?: string | null }) {
  const { t } = useT()
  return <>
    {opening && <>{t("POS Opening Entry")}: <bdi>{opening}</bdi></>}
    {opening && closing && " · "}
    {closing && <>{t("POS Closing Entry")}: <bdi>{closing}</bdi></>}
  </>
}

function gateOnlyPresentation(tieout?: ControlTieOutSummary | null, blockedCategory = tieout?.blocked_category) {
  if (!tieout || tieout.status || blockedCategory) return
  const decision = tieout.gate_only_decision
  if (decision === "balanced" && tieout.close_gate?.status === "Balanced") {
    return {decision, label: translate("Accounting GL control balances agree."), tone: "green"} as const
  }
  if (decision === "external-parked" && tieout.close_gate?.status === "Unverified") {
    return {decision, label: translate("Accounting is kept in external books."), tone: "sky"} as const
  }
}

function tieOutPresentation(tieout?: ControlTieOutSummary | null, actions = false) {
  const classification = tieOutState(tieout)
  const verified = tieout?.figures_hidden !== true && completeTieOut(tieout)
  const hiddenCutoff = tieout?.figures_hidden === true && tieout.ok !== false && classification === "explained" && tieout.in_balance === true
    && !tieout.controls && Array.isArray(tieout.reconciled_timing?.items)
  const items = reconcilingItems(tieout?.reconciling_items)
  const operationalOnly = actions && !tieout?.controls && tieout?.status === "Variance" && items.length > 0
  const unverified = tieout?.status === "Unverified" || tieout?.category === "1a"
  const available = !!tieout && (unverified || verified || operationalOnly || hiddenCutoff)
  const state = available ? classification : "unverified"
  const timing = state === "pending_till" || state === "pending_merge" || state === "posted_cutoff"
  const isBalanced = state === "balanced" || state === "explained"
  const tone: "green" | "amber" | "rose" = isBalanced ? "green" : timing || state === "unverified" ? "amber" : "rose"
  return {items, state, tone, timing, isBalanced, verified, hiddenCutoff, operationalOnly, available}
}

function resolveControlTieOut(
  tieout?: ControlTieOutSummary | null,
  actions = false,
  blockedCategory = tieout?.blocked_category,
) {
  const presentation = tieOutPresentation(tieout, actions)
  const gateBlock = Boolean(blockedCategory && tieout?.close_gate && (tieout.in_balance === true || blockedCategory !== tieout.category))
  const gateOnly = gateOnlyPresentation(tieout, blockedCategory)
  const state = gateOnly?.decision === "balanced" ? "balanced" : (gateBlock ? (blockedCategory === "1a" ? "unverified" : "variance") : presentation.state)
  const timing = gateBlock ? blockedCategory === "2" : presentation.timing
  const isBalanced = gateOnly?.decision === "balanced" || (!gateBlock && presentation.isBalanced)
  const tone = gateOnly?.tone ?? (gateBlock ? (timing || state === "unverified" ? "amber" : "rose") : presentation.tone)
  return {...presentation, gateBlock, gateOnly, state, timing, isBalanced, tone}
}

export function ControlTieOutCard({
  tieout,
  saved = false,
  showVouchers = true,
  actions = false,
  blockedCategory = tieout?.blocked_category,
  tills = {},
  currency: overrideCurrency,
  symbol: overrideSymbol,
}: {
  tieout: ControlTieOutSummary | null
  showVouchers?: boolean
  actions?: boolean
  blockedCategory?: ControlTieOutSummary["category"]
  tills?: Record<string, {outlet?: string; user_name?: string}>
  saved?: boolean
  currency?: string
  symbol?: string
}) {
  const { t } = useT()
  const packMoney = usePackMoney()
  const controls = Array.isArray(tieout?.controls) ? tieout.controls : []
  const {
    items, verified, hiddenCutoff, operationalOnly, available,
    gateBlock, gateOnly, state, timing, isBalanced, tone,
  } = resolveControlTieOut(tieout, actions, blockedCategory)
  const exceptions = tieout?.close_gate?.voucher_exceptions
  const bills = Array.isArray(exceptions) ? exceptions : []
  if (!tieout || (!available && !gateBlock && !gateOnly)) {
    return (
      <p className="rounded-lg border border-line bg-canvas px-3 py-2 text-sm text-secondary-ink">
        {saved ? t("Accounting GL control tie-out could not be verified.") : t("Accounting GL control tie-out figures are restricted.")}
      </p>
    )
  }
  const resolvedCurrency = tieout.currency || overrideCurrency || packMoney.currency || undefined
  const places = tieOutPrecision(tieout)
  const resolvedDigits = Number.isInteger(places) && places >= 0 && places <= 20 ? places : undefined
  const symbolCurrency = overrideSymbol !== undefined ? overrideCurrency : packMoney.currency
  const resolvedSymbol = resolvedCurrency && resolvedCurrency !== symbolCurrency
    ? `${resolvedCurrency} ` : (overrideSymbol ?? packMoney.symbol ?? "")
  const fmt = (n: unknown) => fmtAmount(n, resolvedCurrency, resolvedDigits)
  const fmtWithCur = (n: unknown) => `${resolvedSymbol}${fmt(n)}`
  const isUnverified = state === "unverified"
  const toneClass = gateOnly?.decision === "external-parked" ? "border-line bg-surface" : isBalanced ? "border-success-line bg-success-subtle/40"
    : tone === "amber" ? "border-warning-line bg-warning-subtle/40" : "border-danger-line bg-danger-subtle/40"
  const varianceInk = state === "explained" ? "text-secondary-ink" : timing ? "text-warning-ink" : "text-danger-ink"
  const showBreakdown = state === "variance" && verified &&
    (tieout.timing_variance != null || tieout.unexplained_variance != null)
  const lead = state === "pending_till" ? t("Timing only. It clears when the till closes and its bills post.")
    : state === "pending_merge" ? t("Timing only. It clears when the POS merge finishes.")
    : state === "merge_failed" ? t("The POS merge failed. Retry it; the difference then clears.") : null
  const StateIcon = gateOnly || isBalanced ? CheckCircle2 : timing ? Clock : TriangleAlert

  return (
    <section
      data-tieout-state={gateOnly?.decision ?? state}
      data-testid="gl-control-tieout-card"
      aria-label={t("Accounting GL Control Tie-Out")}
      className={cn("mb-4 space-y-3 rounded-xl border p-4 text-start", toneClass)}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0 space-y-0.5">
          <h4 className="text-sm font-semibold text-ink">
            {t("Accounting GL Control Tie-Out")}
          </h4>
          <p className="text-xs text-muted-ink">
            {tieout.business_date && fmtDay(tieout.business_date)}
            {!hiddenCutoff && Number.isFinite(tieout.tolerance) && (
              <>{tieout.business_date && " · "}{t("Tolerance {amount}", { amount: fmtWithCur(tieout.tolerance) })}</>
            )}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Badge tone={tone}>
            <StateIcon className="me-1 size-3.5 shrink-0" aria-hidden />
            {gateOnly ? gateOnly.label
              : gateBlock ? (isUnverified ? t("Evidence check needed") : t("Variance — action required"))
              : isBalanced && tieout.close_gate ? t("Balanced") : isBalanced ? t("Control Tie-Out: Balanced") : isUnverified ? t("Control Tie-Out: Not verified")
              : !verified ? t(tieOutLabels[state])
              : state === "variance" ? t("Control Tie-Out: Variance ({amount})", {amount: fmtWithCur(tieout.total_variance)})
              : t("Control Tie-Out: {state} ({amount})", {state: t(tieOutLabels[state]), amount: fmtWithCur(tieout.total_variance)})}
          </Badge>
          {state === "explained" && <Badge tone="green">{t("Explained cutoff")}</Badge>}
        </div>
      </div>
      {!isBalanced && !isUnverified && (items.length > 0 || showBreakdown) && (
        <section role="region" aria-label={t("Cause of the difference")} className={cn("rounded-lg border p-3 text-sm", toneClass)}>
          {lead && <p className="font-medium">{lead}</p>}
          {showBreakdown && <dl className="grid grid-cols-[auto_1fr] gap-x-3 tabular-nums">
            {tieout.timing_variance != null && <><dt>{t("Timing variance")}</dt><dd>{fmtWithCur(tieout.timing_variance)}</dd></>}
            {tieout.unexplained_variance != null && <><dt>{t("Unexplained variance")}</dt><dd>{fmtWithCur(tieout.unexplained_variance)}</dd></>}
          </dl>}
          {items.length > 0 && <ul>{items.map((item, index) => {
            const till = item.till || item.pos_opening_entry
            const session = till ? tills[till] : undefined
            const outlet = item.outlet || session?.outlet
            const itemState = tieOutItemState(item.reason)
            const url = itemState === "pending_till" && actions && outletTillUrl(till)
            const action = t(itemState ? itemActionLabels[itemState] : "Check POS consolidation")
            return <li key={index}>
              {item.pos_closing_entry
                ? <PosEntryReferences opening={item.pos_opening_entry || till} closing={item.pos_closing_entry} />
                : till && <bdi>{till}</bdi>}
              {outlet && <> · {outlet}</>}
              {session?.user_name && <> · {t("held by {name}", {name: session.user_name})}</>}
              {item.pos_invoice && <> · <bdi>{item.pos_invoice}</bdi></>}
              {itemState === "posted_cutoff" && item.sales_invoice && <> · <bdi>{item.sales_invoice}</bdi></>}
              {verified && item.amount != null && <> · <span className="tabular-nums">{fmtWithCur(item.amount)}</span></>}
              {" → "}{url ? <a href={url} className="inline-flex min-h-11 items-center underline md:min-h-8">{action}</a> : action}
            </li>
          })}</ul>}
        </section>
      )}

      {bills.length > 0 && <details className="text-sm">
        <summary>{t("Outlet bills to review")}</summary>
        {isBalanced && <p>{t("The total agrees. Finance should still review these bills; they do not stop the close.")}</p>}
        <ul className="list-disc ps-5">{bills.map((item, index) => {
          const refs = typeof item === "string" ? {bill: item} : item
          if (!refs || typeof refs !== "object") return null
          return <li key={index}>{["bill", "voucher", "voucher_no", "pos_invoice", "till", "pos_opening_entry", "consolidated_invoice", "sales_invoice"].map(field => {
            const value = refs[field]
            if (typeof value !== "string" || !value.trim()) return null
            const url = outletReferenceUrl(field, value)
            return <bdi className="me-2" key={field}>{url ? <a className="underline" href={url}>{value}</a> : value}</bdi>
          })}</li>
        })}</ul>
      </details>}
      {gateOnly ? null : operationalOnly || hiddenCutoff || (gateBlock && !verified) ? <p>{t("Accounting GL control tie-out figures are restricted.")}</p> : isUnverified && !verified ? (
        <div className="rounded-lg border border-warning-line bg-surface px-3 py-2.5 text-sm text-warning-ink">
          {tieout.reason
            ? t(tieout.reason)
            : t("Accounting GL control tie-out could not be verified.")}
        </div>
      ) : (
        <>
          <div className="space-y-2 md:hidden print:hidden">
            {controls.map((row) => {
              const showState = row.status !== "Balanced" || (state === "explained" && row.key === "guest_ledger_clearing")
              return (
                <div
                  key={row.key}
                  data-control-key={row.key}
                  className={cn(
                    "space-y-2 rounded-lg border bg-surface p-3",
                    showState ? toneClass : "border-line",
                  )}
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="text-sm font-medium text-ink">{t(row.label || row.key || "—")}</div>
                      {row.account && (
                        <div className="truncate text-xs text-muted-ink">{row.account}</div>
                      )}
                    </div>
                    <Badge
                      tone={showState ? tone : "green"}
                      className={row.status === "Unverified" ? "dark:text-amber-800" : undefined}
                    >
                      {showState ? t(tieOutLabels[state]) : t("Balanced")}
                    </Badge>
                  </div>
                  <dl className="grid grid-cols-3 gap-2 border-t border-line-subtle pt-2 text-xs">
                    <div className="min-w-0">
                      <dt className="text-muted-ink">{t("Subledger")}</dt>
                      <dd className="mt-0.5 font-medium tabular-nums text-ink">
                        {fmt(row.subledger_balance)}
                      </dd>
                    </div>
                    <div className="min-w-0">
                      <dt className="text-muted-ink">{t("Accounting GL")}</dt>
                      <dd className="mt-0.5 font-medium tabular-nums text-ink">
                        {fmt(row.gl_balance)}
                      </dd>
                    </div>
                    <div className="min-w-0 text-end">
                      <dt title={t("Accounting GL minus subledger")} aria-description={t("Accounting GL minus subledger")} className="text-muted-ink">{t("Variance")}</dt>
                      <dd
                        className={cn(
                          "mt-0.5 font-semibold tabular-nums",
                          showState ? varianceInk : "text-success-ink",
                        )}
                      >
                        {fmt(row.variance)}
                      </dd>
                    </div>
                  </dl>
                </div>
              )
            })}
          </div>

          <div className="hidden overflow-x-auto rounded-lg border border-line bg-surface md:block print:block print:overflow-visible">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-line bg-canvas text-[11px] font-medium uppercase tracking-wider text-muted-ink">
                  <th className="px-3 py-2 text-start">{t("Control bucket")}</th>
                  <th className="px-3 py-2 text-end">{t("Subledger")}</th>
                  <th className="px-3 py-2 text-end">{t("Accounting GL")}</th>
                  <th title={t("Accounting GL minus subledger")} aria-description={t("Accounting GL minus subledger")} className="px-3 py-2 text-end">{t("Variance")}</th>
                  <th className="px-3 py-2 text-end">{t("Status")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-line-subtle">
                {controls.map((row) => {
                  const showState = row.status !== "Balanced" || (state === "explained" && row.key === "guest_ledger_clearing")
                  return (
                    <tr
                      key={row.key}
                      data-control-key={row.key}
                      className={cn("break-inside-avoid", showState && toneClass)}
                    >
                      <td className="px-3 py-2 align-top text-start">
                        <div className="font-medium text-ink">{t(row.label || row.key || "—")}</div>
                        {row.account && (
                          <div className="text-xs text-muted-ink">{row.account}</div>
                        )}
                      </td>
                      <td className="px-3 py-2 align-top text-end tabular-nums text-ink">
                        {fmt(row.subledger_balance)}
                      </td>
                      <td className="px-3 py-2 align-top text-end tabular-nums text-ink">
                        {fmt(row.gl_balance)}
                      </td>
                      <td
                        className={cn(
                          "px-3 py-2 align-top text-end font-semibold tabular-nums",
                          showState ? varianceInk : "text-success-ink",
                        )}
                      >
                        {fmt(row.variance)}
                      </td>
                      <td className="px-3 py-2 align-top text-end">
                        <Badge
                          tone={showState ? tone : "green"}
                          className={row.status === "Unverified" ? "dark:text-amber-800" : undefined}
                        >
                          {showState ? t(tieOutLabels[state]) : t("Balanced")}
                        </Badge>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
      {showVouchers && verified && !isUnverified && !gateOnly && (
        <UnmatchedVoucherTable summary={tieout} currency={resolvedCurrency} actions={actions} />
      )}
      {state === "explained" && !!tieout.reconciled_timing?.items?.length && (
        <details open={saved || undefined} className="print:[&::details-content]:contents print:[&::details-content]:[content-visibility:visible]">
          <summary>{t("Explained: consolidated after cutoff")}</summary>
          {hiddenCutoff ? (
            <ul>{tieout.reconciled_timing.items.map((item, index) => <li key={index}>
              {item.pos_invoice && <>{t("POS Invoice")}: <bdi>{item.pos_invoice}</bdi></>}
              {item.pos_invoice && (item.till || item.pos_opening_entry || item.pos_closing_entry) && " · "}
              <PosEntryReferences opening={item.pos_opening_entry || item.till} closing={item.pos_closing_entry} />
            </li>)}</ul>
          ) : <table className="w-full text-start text-sm">
            <thead><tr><th className="text-start">{t("POS Invoice")}</th><th className="text-start">{t("Consolidated Sales Invoice")}</th>
              <th className="text-end">{t("Amount")}</th></tr></thead>
            <tbody>{tieout.reconciled_timing.items.map((item, index) => <tr key={index}>
              <td><bdi>{item.pos_invoice}</bdi></td><td><bdi>{item.sales_invoice ?? item.consolidated_invoice}</bdi></td>
              <td className="text-end tabular-nums">{fmtWithCur(item.amount)}</td>
            </tr>)}</tbody>
          </table>}
        </details>
      )}
    </section>
  )
}

function TrialBalance({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const tb = p.ledger_balances || { ledgers: [] }
  const memo = p.departmental_reconciliation?.package_entitlement
  const ledgers = (tb.ledgers || []).filter((row: Period) => !memo || row.ledger !== "Package")
  const debit = memo ? sum(ledgers, "debit") : tb.total_debit
  const credit = memo ? sum(ledgers, "credit") : tb.total_credit
  const codes = p.revenue_by_transaction_code?.rows || []
  const tieout = p.gl_control_tieout && typeof p.gl_control_tieout === "object"
    ? (p.gl_control_tieout as ControlTieOutSummary)
    : null
  return (
    <div>
      {p.departmental_reconciliation && <>
        <Sub>{t("Departmental revenue and tax reconciliation")}</Sub>
        <DataTable rows={p.departmental_reconciliation.departments || []} cols={[
          {key:"name",label:"Department"}, amountCol("net","Net"), amountCol("tax","Tax"), amountCol("gross","Gross"),
        ]}/>
        {p.version >= 3 && <ProofBridge proof={p.departmental_reconciliation} currency={p.currency} />}
        <OpeningReceiptWarning period={p.audit_report?.periods?.[0]} proof={p.departmental_reconciliation} />
        {p.departmental_reconciliation.status && <>
          <Badge tone={p.departmental_reconciliation.status === "Balanced" ? "green" : p.departmental_reconciliation.status === "Out of Balance" ? "rose" : "amber"}>
            {t(p.departmental_reconciliation.status)}
          </Badge>
          <p className="my-2 text-sm">{t(p.departmental_reconciliation.delta_k != null
            ? "Revenue + taxes + pass-throughs = collections + change in guest, AR and external receivables − change in deposit and package liabilities + write-offs"
            : "Revenue + taxes + pass-throughs = collections + change in guest, AR and external receivables − change in deposits + write-offs")}</p>
          <DataTable rows={[p.departmental_reconciliation]} cols={[
            amountCol("lhs","Charges"), amountCol("rhs","Settlement and ledger movement"),amountCol("variance","Variance"),
            amountCol("city_transfers","City ledger transfers"),amountCol("write_offs","Write-offs"),
          ]}/>
        </>}
        <DataTable rows={[p.departmental_reconciliation]} cols={[
          amountCol("net","Net revenue"),amountCol("tax","Taxes"),amountCol("payments","Payments"),amountCol("net_ledger_movement","Net ledger movement"),
        ]}/>
      </>}
      {tieout && <ControlTieOutCard tieout={tieout} saved />}
      <DataTable
        cols={[
          { key: "ledger", label: "Ledger" },
          { key: "debit", label: "Debit", kind: "money", render: (r) => (r.debit == null ? "—" : money(r.debit)) },
          { key: "credit", label: "Credit", kind: "money", render: (r) => (r.credit == null ? "—" : money(r.credit)) },
          {
            key: "balance",
            label: "Balance",
            kind: "money",
            render: (r) => (r.unverified ? t("Not verified") : r.balance == null ? "—" : money(r.balance)),
          },
        ]}
        rows={ledgers}
        total={{
          ledger: t("Total"),
          debit: money(debit),
          credit: money(credit),
          // a pack carries the folio reconciliation from this release on;
          // an older pack's in_balance compared debits with credits, which
          // never match while guests owe money - show the net instead
          balance: tb.reconciliation
            ? tb.in_balance
              ? tb.ar_unverified
                ? t("Not verified")
                : tb.ar_kept_in_erp
                  ? t("Kept in the accounting system")
                  : t("Agrees with folios")
              : t("Differs from folios by {amount}", { amount: money(tb.reconciliation.difference) })
            : money(Number(debit ?? 0) - Number(credit ?? 0)),
        }}
      />
      {memo && <>
        <Sub>{t("Package entitlement ledger (memo)")}</Sub>
        <DataTable rows={[memo]} cols={[amountCol("opening", "Opening"), amountCol("movement", "Movement"), amountCol("closing", "Closing")]}/>
      </>}
      <Sub>{t("Revenue by transaction code")}</Sub>
      <DataTable
        cols={[
          { key: "transaction_code", label: "Code" },
          { key: "description", label: "Description" },
          { key: "entries", label: "Entries", kind: "num" },
          { key: "debit", label: "Debit", kind: "money" },
          { key: "credit", label: "Credit", kind: "money" },
        ]}
        rows={codes}
        total={{ description: t("Total"), debit: money(sum(codes, "debit")), credit: money(sum(codes, "credit")) }}
      />
    </div>
  )
}

// Both print layouts use the same charge grouping. Prefer the saved v3 list,
// including an explicitly empty list, over the earlier billed-ahead field.
function printablePack(p: Pack): Pack {
  return p.version >= 3 && Array.isArray(p.billed_ahead_room_charges)
    ? {...p, billed_ahead_charges: p.billed_ahead_room_charges}
    : p
}

function PackWarnings({ p }: { p: Pack }) {
  const { t } = useT()
  if (!(p.version >= 3) || p.figures_hidden || !Array.isArray(p.warnings)) return null
  const warnings = p.warnings.filter(w => w && typeof w.message === "string")
  if (!warnings.length) return null
  return <aside>
    <Sub>{t("Warnings")}</Sub>
    <ul className="space-y-1">
      {warnings.map((w, i) => <li className="break-inside-avoid" key={i}>
        <Badge tone={w.severity === "info" ? "sky" : "amber"}>{w.severity === "info" ? t("Info") : t("Warning")}</Badge>
        {" "}{w.message}{w.code && <> (<code>{w.code}</code>)</>}
        {w.day_count != null && <> · {t("Day")} {w.day_count}</>}
        {w.mtd_count != null && <> · {t("Month to date")} {w.mtd_count}</>}
      </li>)}
    </ul>
  </aside>
}

function Occupancy({ p: saved }: { p: Pack }) {
  const p = printablePack(saved)
  const { t } = useT()
  const { money, symbol } = usePackMoney()
  const s = p.statistics || {}
  return (
    <div>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <Stat label={translate("Occupancy")} value={`${s.occupancy_pct ?? 0}%`} />
        <Stat label={translate("Rooms sold / available")} value={`${s.rooms_sold ?? 0} / ${s.available_rooms ?? s.total_rooms ?? 0}`} />
        <Stat label={translate("ADR")} value={`${symbol}${money(s.adr)}`} />
        <Stat label={translate("RevPAR")} value={`${symbol}${money(s.revpar)}`} />
      </div>
      <Sub>{t("Revenue")}</Sub>
      <DataTable
        cols={[
          { key: "room_revenue", label: "Room", kind: "money" },
          { key: "fnb_revenue", label: "F&B", kind: "money" },
          { key: "other_revenue", label: "Other", kind: "money" },
          { key: "allowances", label: "Allowances", kind: "money" },
          { key: "total_revenue", label: "Total", kind: "money" },
          { key: "pax", label: "Guests", kind: "num" },
          { key: "revpax", label: "RevPAX", kind: "money" },
        ]}
        rows={[s]}
      />
      {p.room_status && <>
        <Sub>{t("Room status and pax summary")}</Sub>
        <DataTable compact rows={[p.room_status]} cols={[countCol("total_rooms","Rooms"),countCol("sellable","Sellable"),
          countCol("out_of_order","Out of order"),{...countCol("out_of_service","Out of service"), ...(revisionPack(p) && {render: (row: Pack) => <>{row.out_of_service} <OriginalCloseBadge /></>})},countCol("occupied","Occupied"),countCol("vacant","Vacant")]}/>
        <DataTable compact rows={["arrived","stayover","checked_out"].map((key,i) => ({
          label:t(["Arrived","Stayover","Checked out"][i]), rooms:p.room_status[key+"_rooms"],
          adults:p.room_status[key+"_adults"], children:p.room_status[key+"_children"],
        }))} cols={[{key:"label",label:"Movement"},countCol("rooms","Rooms"),countCol("adults","Adults"),countCol("children","Children")]}/>
        <Sub>{t("Pax by rate plan")}</Sub>
        <DataTable rows={p.room_status.pax_by_rate_plan || []} cols={[{key:"rate_plan",label:"Rate plan"}, countCol("adults","Adults"),countCol("children","Children")]}/>
      </>}
      <PackWarnings p={p} />
      <PackRevenue p={p} />
      {(p.room_charges || (p.version >= 3 && p.billed_ahead_charges)) && chargeGroups(p, "Room charges detail").map(({title, rows}) => <Fragment key={title}>
        <Sub>{title}</Sub>
        <DataTable dense rows={rows} cols={[{key:"stay_date",label:"Night",kind:"date"},{key:"room",label:"Room"},{key:"guest_name",label:"Guest"},
          amountCol("standard_rate","Standard rate"),amountCol("booked_rate","Booked rate"),amountCol("posted_rate","Posted"),
          ...(rows.some((r: Pack) => Number(r.included_package || 0) !== 0) ? [amountCol("included_package", "Included package")] : []),
          amountCol("tax","Tax"),amountCol("total","Total"),countCol("variance_pct","Var %"),{key:"checked_in_by",label:"Check-in user"}]}/>
      </Fragment>)}
      {p.checked_out_settlements && (() => {
        const coRows: Pack[] = p.checked_out_settlements
        const coCols: Col[] = [
          { key: "room", label: "Room" },
          { key: "guest_name", label: "Guest" },
          { key: "invoice_number", label: "Invoice" },
          { key: "arrival", label: "Arrival", kind: "date" },
          { key: "departure", label: "Departure", kind: "date" },
          { key: "nights", label: "Nights", kind: "num", render: (r: Pack) => r.stay_type === "day_use" ? t("Day use") : (r.nights ?? "-") },
          amountCol("room_revenue", "Room revenue"),
          amountCol("discount", "Discount"),
          amountCol("extras", "Extras"),
          ...(coRows.some((r) => "levy" in r) ? [amountCol("levy", "Levy")] : []),
          amountCol("tax", "Tax"),
          ...(coRows.some((r) => "outlet_transfers" in r) ? [amountCol("outlet_transfers", "Outlet transfers")] : []),
          ...(coRows.some((r) => "tips" in r) ? [amountCol("tips", "Tips")] : []),
          ...(coRows.some((r) => Number(r.opening || 0) !== 0) ? [amountCol("opening", "Opening balance")] : []),
          ...(coRows.some((r) => Number(r.other || 0) !== 0) ? [amountCol("other", "Other")] : []),
          ...(coRows.some((r) => "total_charged" in r) ? [amountCol("total_charged", "Total charged")] : []),
          amountCol("payment", "Payment"),
          amountCol("balance", "Balance"),
          ...(coRows.some((r) => Number(r.identity_variance || 0) !== 0 || r.warning === "KMR-COF-001")
            ? [{
                key: "identity_variance",
                label: "Unreconciled difference",
                kind: "money" as const,
                render: (r: Pack) => (
                  <span className="inline-flex items-center gap-1.5">
                    {money(r.identity_variance)}
                    {r.warning === "KMR-COF-001" && <Badge tone="amber">KMR-COF-001</Badge>}
                  </span>
                ),
              }]
            : []),
        ]
        const hasTransfersCol = coRows.some((r) => "outlet_transfers" in r)
        return <>
          <Sub>{t("Checked-out settlement summary")}</Sub>
          <DataTable dense rows={coRows} cols={coCols} />
          {hasTransfersCol && (
            <p className="mt-1.5 text-xs text-muted-ink">
              {t("Outlet transfers include VAT charged on the outlet's tax invoice; that VAT is reported in POS & Outlets.")}
            </p>
          )}
        </>
      })()}
      <Sub>{t("Arrivals")}</Sub>
      <DataTable cols={MOVE_COLS} rows={p.arrivals || []} dense />
      <Sub>{t("Departures")}</Sub>
      <DataTable cols={MOVE_COLS} rows={p.departures || []} dense />
    </div>
  )
}

const MOVE_COLS: Col[] = [
  { key: "reservation", label: "Confirmation" },
  { key: "guest_name", label: "Guest" },
  { key: "room", label: "Room" },
  { key: "room_type", label: "Room type" },
  { key: "check_in_date", label: "Arrival", kind: "date" },
  { key: "check_out_date", label: "Departure", kind: "date" },
  { key: "status", label: "Status" },
  { key: "source", label: "Source" },
]

function NoShows({ p }: { p: Pack }) {
  const { t } = useT()
  return (
    <div>
      <Sub>{t("No-shows")}</Sub>
      <DataTable
        cols={[
          { key: "reservation", label: "Confirmation" },
          { key: "guest_name", label: "Guest" },
          { key: "room_type", label: "Room type" },
          { key: "check_in_date", label: "Arrival", kind: "date" },
          { key: "source", label: "Source" },
          { key: "outcome", label: "Policy outcome" },
          { key: "fee_amount", label: "Fee", kind: "money" },
        ]}
        rows={p.no_shows || []}
        empty={translate("No no-shows.")}
      />
      <Sub>{t("Held late arrivals")}</Sub>
      <DataTable
        cols={[
          { key: "reservation", label: "Confirmation" },
          { key: "guest_name", label: "Guest" },
          { key: "eta", label: "ETA" },
          { key: "reason", label: "Reason" },
        ]}
        rows={p.held_late_arrivals || []}
        empty={translate("None held.")}
      />
      {!p.figures_hidden && <>
      <Sub>{t("No-shows still in credit (refund or keep)")}{revisionPack(p) && <> <OriginalCloseBadge /></>}</Sub>
      <DataTable
        cols={[
          { key: "reservation", label: "Confirmation" },
          { key: "guest_name", label: "Guest" },
          { key: "check_in_date", label: "Arrival", kind: "date" },
          { key: "credit", label: "Credit", kind: "money" },
          { key: "default", label: "Policy default" },
        ]}
        rows={p.no_show_credits || []}
        empty={translate("None in credit.")}
      />
      </>}
      <Sub>{t("Cancellations")}</Sub>
      <DataTable
        cols={[
          { key: "reservation", label: "Confirmation" },
          { key: "cancellation_number", label: "Cancellation no" },
          { key: "guest_name", label: "Guest" },
          { key: "check_in_date", label: "Arrival", kind: "date" },
          { key: "reason", label: "Reason" },
          { key: "fee", label: "Fee", kind: "money" },
        ]}
        rows={p.cancellations || []}
        empty={translate("No cancellations.")}
      />
    </div>
  )
}

function WaivedApprovals({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const section = p.approvals_waived ?? { count: 0, items: [], total_amount_home: 0 }
  return <div className="space-y-3">
    <div className="grid grid-cols-2 gap-2">
      <Stat label="Exceptions" value={section.count}/>
      <Stat label="Total" value={section.total_amount_home == null ? t("Unknown") : money(section.total_amount_home)}/>
    </div>
    <DataTable rows={section.items} dense cols={[
      { key: "time", label: "Time" }, { key: "user", label: "User" },
      { key: "action", label: "Action" }, { key: "reference_doctype", label: "Document type" },
      { key: "reference_name", label: "Reference" }, { key: "amount", label: "Amount", kind: "num" },
      { key: "currency", label: "Currency" },
    ]}/>
    {section.items.map((row: Period, index: number) => <div key={index} className="break-inside-avoid border-t border-line pt-2 text-sm">
      <strong>{row.reference_name} · {row.action}</strong>
      <p>{row.reason_code} · {row.reason}</p>
      <p>{t("Control")}: {row.control} · {t("Policy state")}: {row.policy_state}</p>
      <p>{t("Before")}: {JSON.stringify(row.original_value)} · {t("After")}: {JSON.stringify(row.overridden_value)}</p>
    </div>)}
  </div>
}

function FixedRateVariance({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const section = p.fixed_rate_variance ?? { count: 0, items: [], total_variance_home: 0 }
  return <div className="space-y-3">
    <div className="grid grid-cols-2 gap-2">
      <Stat label="Exceptions" value={section.count}/>
      <Stat label="Variance" value={money(section.total_variance_home)}/>
    </div>
    <DataTable rows={section.items} dense cols={[
      { key: "reservation", label: "Confirmation" }, { key: "room", label: "Room" },
      { key: "guest", label: "Guest" }, amountCol("published_rate_home", "Published rate"),
      amountCol("fixed_rate_home", "Fixed rate"), amountCol("variance_home", "Variance"),
      countCol("variance_pct", "Var %"),
    ]}/>
    {section.items.length > 0 && <>
      <Sub>{t("Details")}</Sub>
      <DataTable rows={section.items} dense cols={[
        { key: "reservation", label: "Confirmation" }, { key: "quote_currency", label: "Currency" },
        { key: "quote_amount", label: "Quoted amount", kind: "num" }, countCol("fx_rate", "Exchange rate"),
        { key: "user", label: "User" }, { key: "reason_code", label: "Reason code" },
        { key: "policy_state", label: "Policy state" },
      ]}/>
    </>}
  </div>
}

function RateVariance({ p }: { p: Pack }) {
  const { t } = useT()
  const rv = p.rate_variance?.items || []
  const zero = (p.prechecks || []).find((c: any) => c.key === "zero_rate")?.items || []
  return (
    <div>
      <DataTable
        cols={[
          { key: "room", label: "Room" },
          { key: "guest_name", label: "Guest" },
          { key: "reservation", label: "Confirmation" },
          { key: "expected", label: "Booked rate", kind: "money" },
          { key: "posted", label: "Posted", kind: "money" },
          { key: "difference", label: "Difference", kind: "money" },
          { key: "manual", label: "Manual", render: (r) => (r.manual ? t("Yes") : t("No")) },
        ]}
        rows={rv}
        empty={translate("Every room night was posted at its booked rate.")}
      />
      <Sub>{t("Zero-rate and complimentary rooms")}</Sub>
      <DataTable
        cols={[
          { key: "room", label: "Room" },
          { key: "guest_name", label: "Guest" },
          { key: "reservation", label: "Confirmation" },
          { key: "rate_plan", label: "Rate plan" },
        ]}
        rows={zero}
        empty={translate("None.")}
      />
    </div>
  )
}

function Exceptions({ p }: { p: Pack }) {
  const { t } = useT()
  return (
    <div>
      {p.prechecks_source === "live_rebuild" && <p>{t("Pre-checks rebuilt from live data")} · {p.prechecks_rebuilt_at || p.rebuilt_at}</p>}
      {p.notes && (
        <div className="mb-3 rounded-lg border border-line px-3 py-2 text-sm">
          <div className="text-[11px] uppercase tracking-wider text-muted-ink">{t("Notes for the manager")}</div>
          <p className="mt-1 whitespace-pre-wrap">{p.notes}</p>
        </div>
      )}
      <DataTable
        cols={[
          { key: "title", label: "Check", render: (r) => revisionPack(p) && ["high_balance", "credit_limit", "overdue_ar"].includes(r.key) ? <>{t(r.title)} <OriginalCloseBadge /></> : t(r.title) },
          { key: "severity", label: "Severity", render: (r) => t(r.severity) },
          { key: "count", label: "Items", kind: "num", render: (r) => (r.unverified ? t("Not verified") : String(r.count ?? 0)) },
          {
            key: "acknowledgement",
            label: "Acknowledged",
            render: (r) =>
              r.acknowledgement
                ? `${r.acknowledgement.by_name || r.acknowledgement.by} · ${String(r.acknowledgement.at).slice(0, 16)} · ${r.acknowledgement.note}`
                : r.exception
                  ? t("Not acknowledged")
                  : "-",
          },
        ]}
        rows={p.prechecks || []}
      />
    </div>
  )
}

/* Day, month to date and year to date side by side; packs saved before
   this report existed simply have no audit_report section. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Period = Record<string, any>
function AuditReport({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const r = p.audit_report
  if (!r) return <p className="text-sm text-muted-ink">{t("This audit was closed before the night audit report existed.")}</p>
  const periods: Period[] = r.periods || []
  const hierarchy = new Map<string, Period>()
  function add(key: string, name: string, index: number, net: number, tax?: number, gross?: number, depth = 0) {
    const row = hierarchy.get(key) || {name, depth, key}
    row[["day","mtd","ytd"][index]] = net
    if (index === 0) Object.assign(row, {tax, gross})
    hierarchy.set(key, row)
  }
  periods.forEach((per, i) => {
    const groups = per.usali_departments || [
      {name:"Rooms",net:per.room_revenue},
      {name:"Food & Beverage",net:(per.food || 0)+(per.beverage || 0),
        children:(per.outlets || []).map((o: Period) => ({key:o.outlet,name:o.name,net:o.total}))},
      {name:"Banquets & Catering",net:per.banquets}, {name:"Meal plan & minibar",net:per.meal_plan_minibar},
      {name:"Other Operated Departments",net:per.other}, {name:"Discounts & allowances",net:per.allowances},
    ]
    for (const group of groups) {
      if (group.name === "Taxes & Levies") {
        add("levy","Room levy",i,group.tax,group.tax,group.tax)
        continue
      }
      add(group.name,group.name,i,group.net,group.tax,group.gross)
      for (const child of group.children || []) {
        add(group.name + "/" + child.key,child.name,i,child.net,child.tax,child.gross,1)
      }
    }
    add("net","Net operating revenue",i,per.total_revenue)
    if (per.tax != null) add("tax","Taxes & levies",i,per.tax,per.tax)
    if (per.gross_revenue != null) add("gross","Gross property revenue",i,per.gross_revenue,undefined,per.gross_revenue)
  })
  // Keep MTD/YTD-only children under the same department as Day children.
  const rows = [...hierarchy.values()]
  const ordered = rows.filter(r => !r.depth).flatMap(r => [r, ...rows.filter(child => child.depth && child.key.startsWith(r.key + "/"))])
  const sales = new Map<string, Period>()
  periods.forEach((period, index) => {
    for (const outlet of period.outlets || []) {
      for (const [field, label] of [["food","Food"], ["beverage","Beverage"], ["other","Other"]]) {
        if (!outlet[field]) continue
        const key = JSON.stringify([outlet.outlet, field])
        const row = sales.get(key) || { name: outlet.name, category: t(label) }
        row[String(index)] = outlet[field]
        sales.set(key, row)
      }
    }
  })
  return (
    <div>
      <OutletWarning warning={periods.find(per => per.outlet_warning)?.outlet_warning}/>
      <Sub>{t("Room statistics")}</Sub>
      <DataTable compact dense cols={[{key:"label",label:"Statistic"}, ...periods.map((per,i) => ({
          key:String(i), label:per.label, kind:"num" as const,
          render:(r: Period) => r[i] == null ? "—" : r.monetary ? money(r[i]) : r[i],
        }))]}
        rows={[["rooms_sold","Room nights"],["available_rooms","Available"],["occupancy_pct","Occ %"],
          ["adr","ADR"],["revpar","RevPAR"],["trevpar","TRevPAR"]].map(([key,label]) => ({label:t(label),
            monetary: ["adr","revpar","trevpar"].includes(key), ...Object.fromEntries(periods.map((per,i) => [i,per[key]])),
          }))}/>
      <Sub>{t("Operated departments and revenue centres")}</Sub>
      <DataTable compact dense rows={ordered} rowClass={r => r.key === "gross" ? "border-b-4 border-double font-bold" : r.depth ? "" : "font-semibold"}
        cols={[{key:"name",label:"Department",render:r => <span className={r.depth ? "ps-3" : ""}>{t(r.name)}</span>},
          {...amountCol("day","Day net"),render:r => ["levy","tax","gross"].includes(r.key) || r.day == null ? "—" : money(r.day)},
          amountCol("tax","Day tax"),amountCol("gross","Day gross"),amountCol("mtd","MTD"),amountCol("ytd","YTD")]}/>
      {sales.size > 0 && <>
        <Sub>{t("Sales by outlet and category")}</Sub>
        <DataTable compact dense rows={[...sales.values()]} cols={[{key:"name",label:"Outlet"},
          {key:"category",label:"Category"}, ...periods.map((per,i) => amountCol(String(i),per.label))]}/>
      </>}
      {periods.some(per => per.banquet?.functions) && <>
        <Sub>{t("Banquets")}</Sub>
        <DataTable compact dense rows={periods.map(per => ({label:t(per.label), ...per.banquet}))}
          cols={[{key:"label",label:"Period"},countCol("functions","Functions"),amountCol("fnb","Food & beverage"),
            amountCol("hall","Hall"),amountCol("other","Other"),amountCol("total","Total")]}/>
      </>}
      <Sub>{t("Balances brought and carried forward")}</Sub>
      <DataTable compact
        cols={[
          { key: "label", label: "" },
          ...(["brought_forward", "debit", "credit", "carried_forward"] as const).map((key, idx) => ({
            key,
            label: ["Brought forward", "Debits today", "Credits today", "Carried forward"][idx],
            kind: "money" as const,
            render: (row: Period) => (row?.[key] == null ? "—" : money(row[key])),
          })),
        ]}
        rows={(r.balances || []).map((b: Period) => ({ ...b, label: t(b.label) }))}
      />

    </div>
  )
}

const sheets: { key: string; title: string; Body: (props: { p: Pack }) => ReactNode }[] = [
  { key: "audit_report", title: "Night audit report", Body: AuditReport },
  { key: "manager_flash", title: "Manager's flash", Body: ManagerFlash },
  { key: "revenue_centres", title: "Revenue centres & outlets", Body: RevenueCentres },
  { key: "journal", title: "Journal by cashier and transaction code", Body: Journal },
  { key: "cashier_summary", title: "Cashier summary", Body: CashierSummary },
  { key: "guest_ledger", title: "Guest ledger detail", Body: GuestLedger },
  { key: "city_ledger", title: "City ledger / AR summary", Body: CityLedger },
  { key: "deposit_ledger", title: "Deposit ledger balance", Body: DepositLedger },
  { key: "trial_balance", title: "Trial balance", Body: TrialBalance },
  { key: "occupancy", title: "Occupancy & revenue", Body: Occupancy },
  { key: "no_shows", title: "No-shows and cancellations", Body: NoShows },
  { key: "rate_variance", title: "Rate variance", Body: RateVariance },
  { key: "approvals_waived", title: "Approvals waived by property policy", Body: WaivedApprovals },
  { key: "fixed_rate_variance", title: "Fixed-rate variance against published rate", Body: FixedRateVariance },
  { key: "exceptions", title: "Pre-checks and exceptions", Body: Exceptions },
]

const reportGroups = [
  ["Executive & Revenue", ["audit_report","manager_flash","revenue_centres","occupancy"]],
  ["Cashiering & Audit Trail", ["journal","cashier_summary"]],
  ["Ledgers & Financial Control", ["trial_balance","guest_ledger","city_ledger","deposit_ledger"]],
  ["Exceptions & Compliance", ["rate_variance","approvals_waived","fixed_rate_variance","no_shows","exceptions"]],
] as const

export const REPORTS = reportGroups.flatMap(([, keys]) => keys.map(key => sheets.find(sheet => sheet.key === key)!))

function ExecutiveStrip({ p }: { p: Pack }) {
  const { t } = useT()
  const { money } = usePackMoney()
  const day = p.manager_flash?.today || p.statistics
  if (!day || p.figures_hidden) return null
  const {state, tone, gateOnly, gateBlock} = resolveControlTieOut(p.gl_control_tieout)
  const statusLabel = gateOnly ? gateOnly.label
    : gateBlock ? (state === "unverified" ? t("Evidence check needed") : t("Variance — action required"))
    : t(tieOutLabels[state])
  return <div className="mb-4 space-y-2 print:hidden">
    <div className="flex flex-wrap items-center gap-2">
      <Badge tone={tone}>{t("GL control")} · {statusLabel}</Badge>
      <RevenueBasisBadge basis={p.revenue_basis} />
    </div>
    <div className="grid grid-cols-2 gap-2 xl:grid-cols-5">
      <Stat label="Occupancy" value={day.occupancy_pct == null ? "—" : day.occupancy_pct + "%"}/>
      <Stat label="ADR / RevPAR" value={money(day.adr) + " / " + money(day.revpar)}/>
      <Stat label="TRevPAR" value={day.trevpar == null ? "—" : money(day.trevpar)}/>
      <Stat label="Total revenue" value={money(day.total_revenue)}/>
      <Stat label="Collections" value={p.manager_flash?.collections ? money(p.manager_flash.collections.grand_total) : "—"}/>
    </div>
  </div>
}

function ReportSheet({ p, report, first }: { p: Pack; report: (typeof REPORTS)[number]; first: boolean }) {
  const { t } = useT()
  const Body = report.Body
  return (
    <section className={cn("audit-sheet", !first && "print:break-before-page")}>
      <div className="mb-3 flex flex-wrap items-end justify-between gap-2 border-b border-line pb-2">
        <div>
          <div className="text-xs text-muted-ink">{p.property_name}{p.city ? ` · ${p.city}` : ""}</div>
          <h3 className="text-base font-semibold text-ink">{t(report.title)}{report.key === "city_ledger" && revisionPack(p) && <> <OriginalCloseBadge /></>}</h3>
        </div>
        <div className="text-end text-xs text-muted-ink">
          <div>{t("Business date {d}", { d: fmtDay(p.business_date) })}</div>
          <div>{t("Printed from the audit pack of {when}", { when: String(p.generated_at || "").slice(0, 16) })}</div>
        </div>
      </div>
      <PackMoney.Provider value={{ currency: p.currency || undefined, symbol: p.currency_symbol }}>
        <PackExport.Provider value={`${report.key}-${String(p.business_date || "").slice(0, 10)}`}>
          <Body p={p} />
        </PackExport.Provider>
      </PackMoney.Provider>
    </section>
  )
}

type AuditPackViewProps = { audit: string; embedded?: boolean }

export function AuditPackView(props: AuditPackViewProps) {
  return <AuditPackContent key={props.audit} {...props} />
}

function AuditPackContent({ audit, embedded = false }: AuditPackViewProps) {
  useLocale()
  const { t } = useT()
  const [data, setData] = useState<PackResponse | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const {user} = useAuth()
  const [printing,setPrinting] = useState(false)
  const [printedAt, setPrintedAt] = useState(new Date())
  const [active, setActive] = useState("structured-0")
  const [all, setAll] = useState(false)
  const [busy, setBusy] = useState(false)
  const [rebuildError, setRebuildError] = useState<string | null>(null)
  const contentRef = useRef<HTMLDivElement>(null)
  const [measuredWidth, setMeasuredWidth] = useState<PrintWidth>("narrow")
  const defaultOrientation: PrintOrientation = data?.default_print_orientation ?? "landscape"
  const [orientationChoice, setOrientationChoice] = useState<PrintOrientation>(() =>
    storedOrientation("audit-pack", "landscape"),
  )

  useEffect(() => {
    setOrientationChoice(storedOrientation("audit-pack", defaultOrientation))
    return subscribeOrientation("audit-pack", () =>
      setOrientationChoice(storedOrientation("audit-pack", defaultOrientation)),
    )
  }, [defaultOrientation])

  useEffect(() => {
    auditPack(audit).then(setData).catch((e) => setErr(serverError(e)))
  }, [audit])

  useEffect(() => {
    if (contentRef.current) setMeasuredWidth(measureWidth(contentRef.current))
  }, [active, all, data])

  useEffect(() => {
    const prepare = () => flushSync(() => {
      setPrintedAt(new Date())
      setPrinting(true)
    })
    const done = () => {setAll(false); setPrinting(false)}
    window.addEventListener("beforeprint",prepare)
    window.addEventListener("afterprint", done)
    return () => {
      window.removeEventListener("beforeprint",prepare)
      window.removeEventListener("afterprint",done)
    }
  }, [])

  const print = (everything: boolean) => {
    flushSync(() => {
      setPrintedAt(new Date())
      setAll(everything)
    })
    const pack = data?.pack
    const isStructured = !!pack && pack.version >= 2 && !pack.figures_hidden
    const sel = isStructured && active.startsWith("structured-") ? Number(active.slice(11)) : undefined
    const width: PrintWidth = isStructured && (everything || sel != null)
      ? structuredPrintWidth(pack, everything ? undefined : sel)
      : contentRef.current
        ? measureWidth(contentRef.current)
        : "narrow"
    printWithOrientation({ reportKey: "audit-pack", width, defaultChoice: defaultOrientation })
  }

  async function rebuild() {
    setRebuildError(null)
    const reason = window.prompt(t("Enter a reason note."))?.trim()
    if (reason === undefined) return
    if (!reason) {
      setRebuildError(t("Enter a reason note."))
      return
    }
    setBusy(true)
    try {
      setData(await rebuildAuditPack(audit, reason))
    } catch (e) {
      setRebuildError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const rebuildFeedback = rebuildError && <p role="alert" className="text-sm text-danger-text print:hidden">{rebuildError}</p>
  if (err) return <p className="text-sm text-danger-text">{err}</p>
  if (!data) return <p className="text-sm text-muted-ink">{t("Loading the audit pack…")}</p>
  if (!data.has_pack || !data.pack)
    return (
      <Card className="space-y-3 p-5 text-sm text-secondary-ink">
        <p>{data.message || t("No audit pack was saved for this run.")}</p>
        {rebuildFeedback}
        {data.can_rebuild !== false && (
          <Button disabled={busy} onClick={rebuild}>
            {busy ? t("Building…") : t("Rebuild pack to print")}
          </Button>
        )}
      </Card>
    )
  const p = data.pack.prior_revision_file
    ? { ...data.pack, previous_revision_url: data.pack.prior_revision_file }
    : data.pack
  // the server leaves the money reports out of the pack for the front desk
  const reports = REPORTS.filter(r => (!p.figures_hidden || ["journal","cashier_summary","no_shows","exceptions"].includes(r.key)) && (!p.reports || p.reports.some((x: { key: string }) => x.key === r.key))
    && (!["revenue_centres", "approvals_waived", "fixed_rate_variance"].includes(r.key) || p[r.key] || (p.version >= 3 && r.key === "revenue_centres" && p.period_payload)))
  const structured = p.version >= 2 && !p.figures_hidden
  const selected = structured && active.startsWith("structured-") ? Number(active.slice(11)) : undefined
  const current = reports.some((r) => r.key === active) ? active : reports[0]?.key
  const structuredReport = (
    <StructuredPack
      p={p}
      audit={audit}
      showRevision={printing}
      printedBy={user || "—"}
      printedAt={printedAt}
      selected={all ? undefined : selected}
      onRebuild={data.can_rebuild && !busy ? rebuild : undefined}
    />
  )
  const printableReport = printing
    ? createPortal(<div className="audit-print-root">{structuredReport}</div>, document.body)
    : structuredReport
  const shown = all ? reports : reports.filter((r) => r.key === current)
  const currentPrintWidth: PrintWidth = structured && (selected != null || all)
    ? structuredPrintWidth(p, all ? undefined : selected)
    : measuredWidth
  return (
    <div className={cn("grid gap-4 print:block", !embedded && "lg:grid-cols-[260px_1fr]", embedded && "2xl:grid-cols-[240px_1fr]")}>
      <Card className="h-fit p-2 print:hidden">
        <div className="px-2 pb-1 pt-1 text-xs font-medium uppercase tracking-wider text-muted-ink">
          {t("Final reports")}
        </div>
        {structured && (
          <nav aria-label={t("Night Audit")}>
            {structuredTitles.map((title, i) => (
              <button key={title} type="button" aria-current={selected === i ? "page" : undefined}
                onClick={() => setActive("structured-" + i)}
                className="block rounded-lg px-2 py-2 text-start text-sm aria-[current=page]:bg-accent-subtle">
                {t(title)}
              </button>
            ))}
          </nav>
        )}
        {reportGroups.map(([label, keys]) => {
          const group = keys.flatMap(key => reports.filter(r => r.key === key))
          if (!group.length) return null
          return <nav key={label} aria-label={t(label)}>
          <h4 className="mt-3 px-2 text-[11px] font-semibold uppercase tracking-wide text-muted-ink">{t(label)}</h4>
        <ul className={cn(embedded && "flex flex-wrap gap-1 2xl:block")}>
          {group.map((r) => (
            <li key={r.key}>
              <button
                type="button"
                aria-current={selected == null && current === r.key ? "page" : undefined}
                onClick={() => setActive(r.key)}
                className={cn(
                  "rounded-lg px-2 py-1.5 text-start text-sm hover:bg-subtle",
                  embedded ? "2xl:w-full" : "w-full",
                  selected == null && current === r.key && "bg-accent-subtle font-medium text-accent-ink",
                )}
              >
                {t(r.title)}
              </button>
            </li>
          ))}
        </ul></nav>
        })}
        <div className="mt-2 border-t border-line-subtle p-2">
          <Button className="w-full" onClick={() => print(true)}>
            <Printer className="size-4" aria-hidden />
            {t("Print all")}
          </Button>
        </div>
      </Card>
      <Card className="min-w-0 p-5 print:border-0 print:p-0 print:shadow-none">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 print:hidden">
          <div className="flex items-center gap-2">
            <Badge tone={String(data.run.status).includes("Warnings") ? "amber" : "green"}>
              {t(String(data.run.status))}
            </Badge>
            <span className="text-xs text-muted-ink">{data.audit}</span>
          </div>
          <div className="flex flex-wrap items-start gap-2">
            <PrintOrientationControl reportKey="audit-pack" width={currentPrintWidth} defaultChoice={defaultOrientation} />
            {data.can_rebuild && (
              <Button variant="outline" disabled={busy} onClick={rebuild}>
                {busy ? t("Building…") : t("Rebuild pack")}
              </Button>
            )}
            <Button variant="outline" onClick={() => print(false)}>
              <Printer className="size-4" aria-hidden />
              {t("Print")}
            </Button>
            <a
              download={`${audit}.pdf`}
              href={`/api/method/kamra.night_audit.download_audit_pack_pdf?audit=${encodeURIComponent(audit)}&orientation=${encodeURIComponent(effectiveOrientation(orientationChoice, currentPrintWidth) ?? "landscape")}`}
              className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg border border-control bg-surface px-3 text-sm font-medium text-ink shadow-xs transition-colors hover:bg-subtle focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus"
            >
              <Download className="size-4" aria-hidden />
              {t("Download PDF")}
            </a>
          </div>
        </div>
        {rebuildFeedback}
        {!p.figures_hidden && !printing && <RevisionBanner p={p} audit={audit}/>}
        <PackMoney.Provider value={{currency:p.currency, symbol:p.currency_symbol}}><ExecutiveStrip p={p}/></PackMoney.Provider>
        <div ref={contentRef} className="space-y-8">
          {structured && (selected != null || all) ? printableReport : shown.map((r, i) => (
            <ReportSheet key={r.key} p={p} report={r} first={i === 0} />
          ))}
        </div>
      </Card>
    </div>
  )
}

export default function AuditPackScreen() {
  const { t } = useT()
  const { audit = "" } = useParams()
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between print:hidden">
        <Link to="/end-of-day" className="inline-flex items-center gap-1 text-sm text-muted-ink hover:text-ink">
          <ArrowLeft className="size-4" aria-hidden />
          {t("Night Audit")}
        </Link>
        <span className="text-xs text-muted-ink">{audit}</span>
      </div>
      <AuditPackView audit={decodeURIComponent(audit)} />
    </div>
  )
}
