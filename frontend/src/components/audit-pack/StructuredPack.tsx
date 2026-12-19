import { Fragment, useContext, createContext, type ReactNode } from "react"
import { Badge } from "../ui/badge"
import { fmtAmount, moneyLocale, roundMoney } from "../../lib/money"
import { t } from "../../lib/i18n"
import { erpVoucherUrl, unmatchedVouchers, tieOutState, reconcilingItems, completeTieOut, tieOutPrecision, type ControlTieOutSummary, type Pack } from "../../lib/eod"

import { getLang } from "../../lib/dir"
import type { PrintWidth } from "../../lib/print"
import { RevenueBridge } from "../analytics/RevenueBridge"
import { RevenueBasisBadge } from "../analytics/RevenueBasisBadge"
import { OutletSalesTable } from "../analytics/OutletSalesTable"
import { PmsSalesByTypeTable, isLegacyUnrebuiltTaxPack } from "./PmsSalesByTypeTable"
import type { PeriodPayload } from "../../types/analytics"

export function revisionPack(p: Pack) {
  return p.version >= 3 && !!(p.revision > 1 || p.supersedes_sha256 || p.rebuild_reason)
}

export function OriginalCloseBadge() {
  return <Badge tone="amber">{getLang() === "en" ? "As at original close" : t("As of {0}", {0: t("Close")})}</Badge>
}

function archivePath(value: unknown): string | undefined {
  if (typeof value !== "string" || !value.startsWith("/") || value.startsWith("//")) return
  try {
    const parts = value.slice(1).split("/").map(part => decodeURIComponent(part))
    // Reject parent traversal, hidden delimiters and residual (nested) escapes.
    if (parts.some(part => !part || part === ".." || /[/\\?#\u0000-\u001f\u007f]|%[0-9a-f]{2}/i.test(part))) return
    if (parts.at(-1) === ".") return
    const path = "/" + parts.filter(part => part !== ".").map(encodeURIComponent).join("/")
    return /^\/(?:private\/)?files\/.+$/.test(path) ? path : undefined
  } catch {
    return undefined
  }
}

export function RevisionBanner({ p, audit }: { p: Pack; audit?: string }) {
  if (!revisionPack(p)) return null
  const file = archivePath(p.previous_revision_url ?? p.previous_revision?.file_url)
  const run = audit || p.audit
  return <aside className="mb-4 rounded-lg border border-warning bg-warning-subtle p-3">
    <strong>{t("Revision")} {p.revision ?? "—"} · {getLang() === "en" ? "rebuilt" : t("Date")} {p.rebuilt_at || "—"} {getLang() === "en" ? "by" : t("By")} {p.rebuilt_by || "—"}{p.rebuild_reason && " · " + p.rebuild_reason}</strong>
    {(file || run) && <p><a className="underline" href={file || "/app/file?attached_to_doctype=Night%20Audit%20Run&attached_to_name=" + encodeURIComponent(run)}>{getLang() === "en" ? "Inspect archived previous revision" : t("Open {v0}", {v0: t("Previous") + " · " + t("Revision")})}</a></p>}
    {p.supersedes_sha256 && <code className="break-all">{p.supersedes_sha256}</code>}
  </aside>
}

export function chargeGroups(p: Pack, legacyTitle: string): { title: string; rows: Pack[] }[] {
  const rows: Pack[] = p.room_charges || []
  if (!(p.version >= 3)) return [{title: t(legacyTitle), rows}]
  return [
    {title: getLang() === "en" ? "Rooms served" : t("Rooms sold"), rows: rows.filter(row => row.stay_date === p.business_date)},
    {title: getLang() === "en" ? "Billed ahead today" : t("Less: Billed ahead for future nights"), rows: (p.billed_ahead_charges ?? rows).filter((row: Pack) => row.stay_date > p.business_date)},
  ]
}

type PackPeriod = Omit<PeriodPayload, "outlets"> & {
  outlets: (PeriodPayload["outlets"][number] & { outlet_id?: string; legacy_outlet?: boolean; joinKey: string })[]
}

const outletName = (row: Pack) => row.outlet_name || row.name || row.outlet
const outletId = (row: Pack) => row.outlet_id ?? (row.outlet_name || row.name ? row.outlet : undefined)

function outletJoinKey(row: Pack, outlets: Pack[] = []): string {
  if (!row.legacy_outlet) return "id:" + row.outlet
  let name = row.outlet_name ?? row.name
  if (name == null) {
    // Older packs can omit the receipt name. Only infer it for a unique legacy outlet.
    const names = new Set(outlets.filter(o => o.legacy_outlet && o.outlet === row.outlet)
      .map(o => o.outlet_name ?? o.name).filter(n => n != null))
    if (names.size === 1) [name] = names
  }
  return "legacy:" + JSON.stringify([row.outlet, name ?? ""])
}

function savedPeriod(p: Pack, key: "day" | "mtd" | "ytd" = "day") {
  if (!(p.version >= 3)) return undefined
  const index = ["day", "mtd", "ytd"].indexOf(key)
  const report = p.audit_report?.periods?.[index]
  const payload = p.period_payload?.[key] ?? (key === "day" && p.period_payload?.rooms ? p.period_payload : report)
  const section = p.revenue_centres?.[key] ?? (key === "day" ? p.pos_audit : undefined)
  const periodRows = p.period_payload ? payload?.outlets : undefined
  const referenceRows: Pack[] | undefined = section?.outlets ?? report?.outlets
  const rows: Pack[] | undefined = periodRows ?? referenceRows
  const payments: Pack[] = section?.payments_by_mode ?? report?.payments_by_mode ?? []
  const rooms = payload?.rooms ?? (report?.deferral && {
    billed: report.billed_revenue, earned: report.room_revenue, deferral: report.deferral,
  })
  if (!rooms && !Array.isArray(rows)) return undefined
  const resolved = (rows || []).map((r: Pack) => {
    // Period payload rows put the display name in outlet and the ID in outlet_id.
    const source = r.outlet_id && !r.name && !r.outlet_name ? {...r, outlet: r.outlet_id, name: r.outlet} : r
    const historical = rows === periodRows && payload !== report && r.legacy_outlet == null
    const name = outletName(r)
    const declarations = historical ? referenceRows?.filter(o => outletId(o) === source.outlet) ?? [] : []
    const named = declarations.filter(o => outletName(o) === name)
    const receipts = payments.filter(v => v.outlet === source.outlet)
    let legacy = r.legacy_outlet
    if (named.length === 1) {
      legacy = named[0].legacy_outlet
    } else if (historical && name && receipts.some(v => v.legacy_outlet)) {
      const explicitNames = new Set([
        ...receipts.filter(v => !v.legacy_outlet).map(v => v.outlet_name ?? v.name),
        ...declarations.filter(o => !o.legacy_outlet).map(outletName),
        ...(rows ?? []).filter(o => o.legacy_outlet === false && outletId(o) === source.outlet).map(outletName),
      ].filter(Boolean))
      if (receipts.some(v => v.legacy_outlet && (v.outlet_name ?? v.name) === name) ||
          (explicitNames.size > 0 && !explicitNames.has(name))) legacy = true
    }
    const identity: Pack = {...source, legacy_outlet: legacy}
    const shared = receipts.length > 1 || declarations.length > 1 ||
      rows?.some(other => other !== r && outletId(other) === identity.outlet)
    return {r, identity, historical, preferName: shared || named.length !== 1}
  })
  // Only attach a fallback receipt if the whole list identifies a single owner.
  const identities = [...(referenceRows ?? []), ...resolved.map(entry => entry.identity)]
  const candidates = resolved.map(entry => ({
    ...entry, joinKey: outletJoinKey(entry.identity, identities), tenders: [] as Pack[],
  }))
  for (const payment of payments) {
    const name = payment.outlet_name ?? payment.name
    const key = outletJoinKey(payment, identities)
    const matches = candidates.filter(({r, identity, historical, preferName, joinKey}) => {
      if (payment.outlet !== identity.outlet) return false
      if (historical && name && (preferName || Boolean(payment.legacy_outlet) !== Boolean(identity.legacy_outlet))) {
        return name === outletName(r)
      }
      return key === joinKey
    })
    if (matches.length === 1) matches[0].tenders.push(payment)
  }
  const outlets = candidates.map(({r, identity, joinKey, tenders}) => {
    return {
      ...r, legacy_outlet: identity.legacy_outlet, joinKey, bills: r.bills ?? 0, covers: r.covers ?? 0,
      average_check: r.average_check ?? (r.bills ? (r.net ?? r.total) / r.bills : null),
      outlet_id: outletId(r), outlet: outletName(r), net: r.net ?? r.total, gross: r.gross ?? r.gross_total,
      tenders: r.tenders ?? tenders
        .map((v: Pack) => ({...v, class: v.class ?? (v.is_room_charge ? "room_charge" : v.is_direct_bill ? "direct_bill" : v.mode?.toLowerCase().replaceAll(" ", "_"))})),
    }
  })
  return {...payload, rooms, outlets, currency: p.currency, warnings: payload?.warnings || []} as PackPeriod
}

export function PackRevenue({p}: {p: Pack}) {
  const period = savedPeriod(p)
  return period?.rooms?.deferral ? <RevenueBridge period={period} /> : null
}

export function PackOutlets({p, periodKey = "day"}: {p: Pack; periodKey?: "day" | "mtd"}) {
  const period = savedPeriod(p, periodKey)
  if (!period?.outlets.length) return null
  // Print all detail without expanding rows. Use the same detail on screen when
  // the shared table's calculated balance or average would misstate the saved record.
  const printable = period.outlets.map(row => {
    const reported = (row as typeof row & {unreconciled_balance?: number}).unreconciled_balance
    const calculated = roundMoney(row.gross - row.tenders.reduce((sum, tender) => sum + tender.amount, 0), period.currency)
    return {
      ...row, average_check: row.covers ? row.average_check : null,
      unreconciled_balance: reported ?? calculated,
      interactive: row.covers > 0 && (reported == null || reported === calculated),
    }
  })
  const interactive = period.outlets.filter((_, i) => printable[i].interactive)
  return <>
    {interactive.length > 0 && <div className="print:hidden"><OutletSalesTable period={{...period, outlets: interactive}} /></div>}
    {printable.map((row, i) => <div key={i} className={row.interactive ? "hidden print:block" : ""}>
      <Table title="Outlet sales summary" rows={[row]} currency={period.currency}
        fields="outlet food non_alcoholic_beverage alcohol other unclassified bills covers average_check item_discount order_discount net tax gross unreconciled_balance" />
      <Table title="Tender mix" rows={row.tenders} currency={period.currency} fields="mode amount" />
    </div>)}
    <div className="print:hidden"><Table title="Unreconciled Balance" rows={printable.filter(r => r.interactive)}
      fields="outlet unreconciled_balance" currency={period.currency}/></div>
  </>
}

export function OpeningReceiptWarning({ period, proof }: {period?: Pack; proof?: Pack}) {
  const sources = [period, proof]
  const ids = [...new Set<string>(sources.flatMap(source => source?.opening_receipts_to_reconcile ?? []))]
  if (!ids.length && !sources.some(source => source?.warnings?.includes("opening_receipt_reconciliation_required"))) {
    return null
  }
  return <aside className="my-2 rounded-lg border border-warning bg-warning-subtle p-3">
    <strong>{t("Opening receipts require reconciliation")}</strong>
    {ids.length > 0 && <div>{ids.join(", ")}</div>}
  </aside>
}

export function ProofBridge({ proof, currency }: {proof: Pack; currency: string}) {
  const fields = [
    ["deferral_movement", "Deferral movement", "lhs"],
    ["opening_balances", "Opening balances (TC 8900)", "lhs"],
    ["prior_system_advances", "Prior-system advances", "rhs"],
  ]
  const rows = proof.bridge_rows ?? fields.filter(([key]) => proof[key] != null)
    .map(([key, name, side]) => ({name, side, amount: proof[key]}))
  return <Table title="Settlement" rows={rows.map((row: Pack) => ({...row, name: t(row.name)}))}
    fields="name side amount" currency={currency} kindOverrides={{ name: undefined }} />
}

function OriginalSections({p}: {p: Pack}) {
  if (!revisionPack(p)) return null
  const sections: [string, Pack[], string, Pack?][] = [
    ["High balances in house", p.high_balance?.items, "folio room guest_name balance", p.high_balance],
    ["Companies over their credit limit", p.credit_limit?.items, "company credit_limit balance open_balance", p.credit_limit],
    ["Companies with overdue bills", p.overdue_ar?.items, "company overdue open_balance", p.overdue_ar],
    ["City ledger", p.city_ledger?.accounts, "company account_number not_due d1_30 d31_60 d61_90 d90p open_balance"],
    ["No-shows still in credit (refund or keep)", p.no_show_credits, "reservation guest_name credit"],
    ["Out of service", p.out_of_service_rooms ?? (p.room_status?.out_of_service != null ? [{out_of_service: p.room_status.out_of_service}] : undefined), "room reason out_of_service"],
  ]
  return <>{sections.filter(([,rows]) => Array.isArray(rows)).map(([label,rows,fields,check]) =>
    <section key={label}><h4>{t(label)} <OriginalCloseBadge /></h4>
      {check?.unverified && status("Unverified", check.action)}
      {rows.length ? <Table title="Details" rows={rows} fields={fields} /> : !check?.unverified && <p>{t("Nothing to report.")}</p>}
    </section>)}</>
}

const Currency = createContext("")
const labels: Record<string, string> = {
  unreconciled_balance: "Unreconciled Balance",
  stay_date: "Night",
  variance_pct: "Var %",
  key: "Component",
  expected_fx: "Expected",
  counted_fx: "Counted",
  variance_fx: "Variance",
  delta_g: "Guest ledger movement",
  delta_a: "City ledger movement",
  delta_d: "Deposit ledger movement",
  delta_x: "External receivables",
  delta_k: "Package entitlement ledger",
  city_transfers: "City ledger transfers",
  write_offs: "Write-offs",
  no_shows: "No-shows",
  walk_ins: "Walk-ins",
  room: "Room",
  day_use: "Day use",
  no_show: "No-show",
  cancellation: "Cancellation",
  late_checkout: "Late checkout",
  early_checkin: "Early check-in",
  incidental: "Incidental",
  allowance: "Allowance",
  credit_note: "Credit note",
  txns: "Transactions",
  guest_name: "Guest",
  pos_invoice: "POS invoice",
  pos_to_house: "POS to house",
  property_tax: "Property tax",
  property_gross: "Gross property revenue",
  front_desk: "Front desk",
  house_use: "House use",
  checked_out_rooms: "Departures",
  arrived_rooms: "Arrivals",
  stayover_rooms: "Stayovers",
  standard_total: "Total",
  collection_total: "Total",
  standard_rate: "Published rate",
  booked_rate: "Booked rate",
  rack_variance_pct: "Rack variance %",
  posted_rate: "Posted",
  included_package: "Included package",
  posting_variance: "Posting variance",
  checked_in_by: "Checked in by",
  name: "Name",
  posted_at: "Time",
  received_by: "Cashier",
  posting_date: "Posting date",
  fx_amount: "Foreign amount",
  mode: "Tender",
  total: "Net",
  gross_total: "Gross",
  non_alcoholic_beverage: "Non-alcoholic beverages",
  alcohol: "Alcohol",
  round_off: "Rounding",
  direct_bill: "Direct bill",
  direct_payments: "Direct payment",
  to_rooms: "Room postings",
  posted_by: "User",
  home_amount: "Home amount",
  property_net: "Total Net Revenue",
  pos_to_pms: "POS to PMS · excluded from revenue, included in Guest Ledger debits",
  available_usali: "Available (USALI)",
  available_sellable: "Sellable",
  adr: "ADR",
  trevpar: "TRevPAR",
  revpar: "RevPAR",
  vat: "VAT",
  vat_pms: "PMS VAT",
  vat_pms_posted: "PMS VAT — Posted",
  vat_pms_estimated: "PMS VAT — Estimated",
  vat_pos_total: "POS VAT",
  vat_total: "Total Property VAT",
  levy: "Room levy",
  levy_lht: "Local Hotel Tax (Room levy)",
  tax: "Tax",
  lhs: "Revenue and pass-through",
  rhs: "Collections and movement",
  variance: "Variance",
  unexplained: "Unexplained",
  room_revenue_base: "Base room revenue",
  bill_no: "Bill",
  pos_net: "POS net",
  pms_net: "PMS net",
  banquet_net: "Banquet revenue",
  ooo_nights: "Out of order",
  avg_guests_per_room: "Average guests per room",
  occupancy_pct: "Occ %",
  pax_by_rate_plan: "Rate plan",
  outlet_transfers: "Outlet transfers",
  total_charged: "Total charged",
  opening: "Opening balance",
  identity_variance: "Unreconciled difference",
  tips: "Tips",
  other: "Other",
}
const name = (key: string) => t(labels[key] || key.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase()))
function status(value: string, cause?: string) {
  return (
    <span role="status">
      <Badge
        tone={
          ["Balanced", "Room postings matched"].includes(value) ? "green" : ["Variance", "Out of Balance"].includes(value) ? "rose" : "amber"
        }
      >
        {t(value)}
      </Badge>
      {cause && <> {cause}</>}
    </span>
  )
}
function warning(w?: Pack) {
  return w && <p>{status(w.status || "Unverified", [w.reason, w.message].filter(Boolean).join(" · "))}</p>
}
const monetary = new Set((
  "unreconciled_balance credit open_balance overdue credit_limit not_due d1_30 d31_60 d61_90 d90p standard_rate booked_rate posted_rate included_package posting_variance standard_total room_revenue room_revenue_base adjustment discount extras tax payment balance " +
  "net vat levy outlet_transfers total_charged identity_variance gross fx_amount home_amount expected_cash counted_cash variance direct_tenders expected counted difference amount posted food beverage other " +
  "non_alcoholic_beverage alcohol unclassified total gross_total discounts item_discount order_discount service_charge tips round_off direct_payments " +
  "room_postings direct_bill average_check pos_to_pms pos_to_house allowance_applied pms_net pos_net banquet_net property_net property_tax property_gross " +
  "front_desk outlets collection_total grand_total adr revpar trevpar opening closing unexplained vat_pms vat_pms_posted vat_pms_estimated vat_pos_total vat_total levy_lht lhs rhs payments pass_through city_transfers " +
  "city_receipts write_offs delta_g delta_a delta_d delta_x delta_k net_ledger_movement movement house_postings allowance expected_fx counted_fx variance_fx"
).split(" "))
const FIELD_KIND: Record<string, "money" | "number" | "date" | "id" | "code"> = {
  // money
  standard_rate: "money", booked_rate: "money", posted_rate: "money", included_package: "money", posting_variance: "money", tax: "money", vat: "money",
  standard_total: "money", room_revenue: "money", room_revenue_base: "money", adjustment: "money", discount: "money",
  extras: "money", levy: "money", outlet_transfers: "money", tips: "money", opening: "money", other: "money",
  total_charged: "money", payment: "money", balance: "money", net: "money", gross: "money", fx_amount: "money",
  home_amount: "money", amount: "money", total: "money", identity_variance: "money",
  // number
  nights: "number", rack_variance_pct: "number", variance_pct: "number", exchange_rate: "number", count: "number",
  // date
  stay_date: "date", arrival: "date", departure: "date", posting_date: "date", posted_at: "date",
  // id
  name: "id", reservation: "id", folio: "id", invoice_number: "id", receipt: "id", reference: "id", session: "id", room: "id",
  // code
  currency: "code", type: "code",
}
function fieldKind(key: string): "money" | "number" | "date" | "id" | "code" | undefined {
  return FIELD_KIND[key] ?? (monetary.has(key) ? "money" : undefined)
}
function cell(key: string, value: unknown, currency: string, row: Pack, precision?: number): ReactNode {
  if (key === "nights" && row.stay_type === "day_use") return t("Day use")
  if (value == null) return "—"
  if (key === "status")
    return ["Closed", "Open"].includes(String(value)) ? t(String(value)) : status(String(value))
  if (key === "rack_variance_pct")
    return new Intl.NumberFormat(moneyLocale(), { style: "percent", maximumFractionDigits: 2 }).format(
      Number(value),
    )
  if (key === "variance_pct") return Number.isFinite(Number(value)) ? Number(value) + "%" : "—"
  if (monetary.has(key) && (typeof value === "number" || (typeof value === "string" && /^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(value.trim())))) {
    const amount = Number(value)
    return Number.isFinite(amount) ? fmtAmount(amount, key === "fx_amount" || key.endsWith("_fx") ? row.currency || currency : currency, precision) : "—"
  }
  return key === "type" ? name(String(value)) : String(value)
}
function Table({ title, rows = [], fields, currency, precision, localizedTitle, kindOverrides }: {
  title: string; localizedTitle?: boolean; rows?: Pack[]; fields: string; currency?: string; precision?: number;
  kindOverrides?: Record<string, "money" | "number" | "date" | "id" | "code" | undefined>
}) {
  const packCurrency = useContext(Currency)
  if (!rows.length) return null
  const keys = fields.split(" ").filter((k) => rows.some((r) => k in r))
  if (!keys.length) return null
  const dense = keys.length >= 14
  const kindFor = (k: string) => (kindOverrides && k in kindOverrides ? kindOverrides[k] : fieldKind(k))
  return (
    <div className="audit-block">
      <h4>{localizedTitle ? title : t(title)}</h4>
      <div className="audit-scroll">
        <table data-dense={dense ? "" : undefined}>
          <thead>
            <tr>
              {keys.map((k) => (
                <th key={k} data-kind={kindFor(k)}>{name(k)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i}>
                {keys.map((k) => (
                  <td key={k} data-kind={kindFor(k)}>{cell(k, r[k], currency || packCurrency, r, precision)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}
const sales = "net vat levy discount adjustment gross"
const outletFields = "food non_alcoholic_beverage alcohol beverage other unclassified total tax gross_total"
const settlements =
  "discounts item_discount order_discount service_charge tips round_off direct_payments room_postings direct_bill bills covers average_check"
function outletLabels(rows: Pack[]) {
  const identities = new Map<string, Set<string>>()
  const names = new Map<string, string | null>()
  for (const row of rows) {
    const label = row.outlet_name || row.name
    if (!row.outlet || !label) continue
    const ids = identities.get(label) || new Set<string>()
    const key = row.joinKey ?? outletJoinKey(row, rows)
    ids.add(key)
    identities.set(label, ids)
    if (!names.has(key)) names.set(key, label)
    else if (names.get(key) !== label) names.set(key, null)
  }
  return (row: Pack, grouped = false) => {
    const candidateName = names.get(row.joinKey ?? outletJoinKey(row, rows))
    if (grouped && candidateName === null) return row.outlet
    const label = row.outlet_name || row.name || candidateName || row.outlet
    return row.outlet && (identities.get(label)?.size || 0) > 1 ? label + " (" + row.outlet + ")" : label
  }
}
function outlets(rows: Pack[] = [], period?: PackPeriod): Pack[] {
  const average = (row: Pack) => {
    if (!period) return row.bills && row.gross_total != null ? row.gross_total / row.bills : null
    const id = outletId(row)
    const key = outletJoinKey(row, rows)
    const name = outletName(row)
    let matches = id ? period.outlets.filter(outlet => outlet.outlet_id && outlet.joinKey === key) : []
    if (!matches.length && id && row.legacy_outlet) {
      // Early v3 payloads omitted the legacy marker even when two rows shared an ID.
      matches = period.outlets.filter(outlet => outlet.legacy_outlet == null && outlet.outlet_id === id && outlet.outlet === name)
    }
    const sharedId = Boolean(id && rows.filter(other => outletId(other) === id).length > 1)
    if (sharedId || matches.length > 1) matches = matches.filter(outlet => outlet.outlet === name)
    let saved = matches.length === 1 ? matches[0] : undefined
    if (!saved) {
      // Older snapshots only stored names. Match one only if both lists identify a single outlet.
      const candidates = period.outlets.filter(outlet => outlet.outlet === name)
      if (name && candidates.length === 1 && (!id || !candidates[0].outlet_id)
          && rows.filter(other => outletName(other) === name).length === 1) {
        saved = candidates[0]
      }
    }
    if (saved) return saved.covers ? saved.average_check : null
    const net = row.net ?? row.total
    return row.covers ? row.average_check ?? (row.bills && net != null ? net / row.bills : null) : null
  }
  return rows.map((r) => ({
    ...r,
    item_discount: r.item_discount,
    order_discount: r.order_discount,
    room_postings: r.room_postings ?? r.to_rooms,
    average_check: average(r),
    unclassified:
      r.unclassified ??
      (r.beverage == null ? undefined : r.beverage - (r.alcohol || 0) - (r.non_alcoholic_beverage || 0)),
  }))
}
const CHECKED_OUT_FIELDS = [
  "name",
  "reservation",
  "invoice_number",
  "room",
  "guest_name",
  "arrival",
  "departure",
  "nights",
  "room_revenue",
  "discount",
  "extras",
  "levy",
  "tax",
  "outlet_transfers",
  "tips",
  "total_charged",
  "payment",
  "balance",
] as const
const CHECKED_OUT_LABELS: Record<string, string> = {
  guest_name: "Guest name",
  levy: "Levy",
}
function CheckedOutFoliosTable({ rows = [] }: { rows?: Pack[] }) {
  const currency = useContext(Currency)
  if (!rows.length) return null
  const keys: string[] = CHECKED_OUT_FIELDS.filter((k) => rows.some((r) => k in r))
  if (rows.some((r) => Number(r.opening || 0) !== 0)) keys.push("opening")
  if (rows.some((r) => Number(r.other || 0) !== 0)) keys.push("other")
  if (rows.some((r) => Number(r.identity_variance || 0) !== 0 || r.warning === "KMR-COF-001")) {
    keys.push("identity_variance")
  }
  if (!keys.length) return null
  const dense = keys.length >= 14
  const headerLabel = (k: string) => (k in CHECKED_OUT_LABELS ? t(CHECKED_OUT_LABELS[k]) : name(k))
  const hasTransfersCol = rows.some((r) => "outlet_transfers" in r)
  return (
    <div className="audit-block">
      <h4>{t("Checked-out folios")}</h4>
      <div className="audit-scroll">
        <table data-dense={dense ? "" : undefined}>
          <thead>
            <tr>
              {keys.map((k) => (
                <th key={k} data-kind={fieldKind(k)}>{headerLabel(k)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => {
              const hasBreakdown = r.room_revenue_base != null || r.adjustment != null
              const hasVariance = r.warning === "KMR-COF-001"
              return (
                <Fragment key={i}>
                  <tr>
                    {keys.map((k) => (
                      <td key={k} data-kind={fieldKind(k)}>{cell(k, r[k], currency, r)}</td>
                    ))}
                  </tr>
                  {(hasBreakdown || hasVariance) && (
                    <tr className="audit-detail-row text-xs text-muted-ink">
                      <td colSpan={keys.length}>
                        {r.room_revenue_base != null && (
                          <span>
                            {t("Base room revenue")}: {cell("room_revenue_base", r.room_revenue_base, currency, r)}
                          </span>
                        )}
                        {r.adjustment != null && (
                          <span>
                            {r.room_revenue_base != null ? " · " : ""}
                            {t("Adjustment")}: {cell("adjustment", r.adjustment, currency, r)}
                          </span>
                        )}
                        {hasVariance && (
                          <span>
                            {hasBreakdown ? " · " : ""}
                            {t("Unreconciled difference")}: {cell("identity_variance", r.identity_variance, currency, r)} (KMR-COF-001)
                          </span>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              )
            })}
          </tbody>
        </table>
      </div>
      {hasTransfersCol && (
        <p className="mt-1.5 text-xs text-muted-ink">
          {t("Outlet transfers include VAT charged on the outlet's tax invoice; that VAT is reported in POS & Outlets.")}
        </p>
      )}
    </div>
  )
}
function Day({ p, onRebuild }: { p: Pack; onRebuild?: () => void }) {
  const currency = useContext(Currency)
  const groups = chargeGroups(p, "Room charges")
  const receipts = p.receipt_detail
  const rooms = p.room_status
  const roomByFolio = new Map<string, string>()
  for (const row of [
    ...(p.journal?.lines || []),
    ...(p.in_house || []),
    ...(p.checked_out_settlements || []),
  ]) {
    if (row.room && (row.folio || row.name)) roomByFolio.set(row.folio || row.name, row.room)
  }
  return (
    <>
      <PackRevenue p={p} />
      {groups.map(({title, rows}) => <Table key={title} localizedTitle
        title={title}
        rows={rows.map((r: Pack) => ({ ...r, standard_total: r.total }))}
        fields={"stay_date room guest_name folio standard_rate booked_rate rack_variance_pct posted_rate" +
          (rows.some((r: Pack) => Number(r.included_package || 0) !== 0) ? " included_package" : "") +
          " posting_variance variance_pct tax standard_total"}
      />)}
      <Table
        title="Booking details"
        rows={groups[0].rows}
        fields="room reservation source company rate_plan rate_category checked_in_by"
      />
      <CheckedOutFoliosTable rows={p.checked_out_settlements} />
      <PmsSalesByTypeTable
        rows={p.pms_sales_by_type}
        taxDetermination={p.tax_determination}
        currency={currency}
        legacySnapshot={isLegacyUnrebuiltTaxPack(p)}
        onRebuild={onRebuild}
        exportName={p.business_date ? `pms-sales-by-type-${String(p.business_date).slice(0, 10)}` : undefined}
      />
      <Table
        title="Receipt detail"
        rows={receipts?.receipts?.map((r: Pack) => ({ ...r, room: r.room || roomByFolio.get(r.folio) }))}
        fields="posted_at receipt reference payment_kind session folio room mode currency fx_amount exchange_rate home_amount received_by posted_by posting_date"
      />
      <Table
        title="Collections by cashier"
        rows={receipts?.by_cashier_tender}
        fields="posted_by mode home_amount"
      />
      <Table
        title="Front-desk collections by currency"
        rows={receipts?.by_tender_currency}
        fields="mode currency fx_amount home_amount"
      />
      <Table
        title="Room status"
        rows={rooms ? [rooms] : []}
        fields="total_rooms sellable occupied due_out reserved vacant out_of_order out_of_service"
      />
      <Table
        title="Movement"
        rows={rooms ? [rooms] : []}
        fields="arrived_rooms arrived_adults arrived_children stayover_rooms stayover_adults stayover_children checked_out_rooms checked_out_adults checked_out_children"
      />
      <OriginalSections p={p} />
      <Table title="Pax by rate plan" rows={rooms?.pax_by_rate_plan} fields="rate_plan adults children" />
    </>
  )
}
function openTill(p: Pack) {
  return p.pos_audit?.status === "Provisional" || p.cashier_sessions?.some((r: Pack) => r.status === "Open")
}
function hasTillEvidence(p: Pack) {
  if (p.pos_audit?.till_reconciliation_applicable === false) return false
  return Boolean(p.cashier_sessions?.length || p.pos_audit?.till_reconciliation_applicable || p.pos_audit?.till_reconciliation?.length)
}
function countedDifference(session: Pack) {
  if (session.status === "Closed" && session.counted_cash != null && session.expected_cash != null)
    return Number(session.counted_cash) - Number(session.expected_cash)
}
function tenderDifference(row: Pack, currency: string) {
  return roundMoney(Number.isFinite(row.counted) && Number.isFinite(row.expected)
    ? row.counted - row.expected : row.difference, tieOutPrecision({ currency }))
}
function tenderCounts(p: Pack): Pack[] {
  const sessions: Pack[] = p.cashier_sessions || []
  const rows: Pack[] = sessions.length ? sessions.filter(session => session.status === "Closed").flatMap(session =>
    (session.payment_modes || []).map((mode: Pack) => ({...mode, session: session.session}))) : p.pos_audit?.till_variance || []
  return rows.filter(row => row.counted != null).map(row => ({
    ...row,
    difference: tenderDifference(row, p.currency),
  }))
}
function tillProof(p: Pack, includeOutletChecks = false) {
  const pos = p.pos_audit || {}
  const rows: Pack[] = pos.till_reconciliation || []
  const counted = (p.cashier_sessions || []).filter((r: Pack) => {
    if (r.status !== "Closed") return false
    return Number(r.variance ?? 0) !== 0 || (countedDifference(r) ?? 0) !== 0 || r.foreign_drawers?.some((d: Pack) =>
      d.variance_fx != null && Number(d.variance_fx) !== 0)
  })
  const shortages = tenderCounts(p).filter(mode => mode.difference)
  const affected = [
    ...shortages.map(r => [r.session, r.mode].filter(Boolean).join(" · ")),
    ...counted.map((r: Pack) => r.session),
    ...rows.filter(r => r.mode_breakdown_unverified || Number(r.difference))
      .map(r => [r.session || r.outlet, r.mode].filter(Boolean).join(" · ")),
  ].filter(Boolean).join(", ")
  const uncounted = p.cashier_sessions?.length ? p.cashier_sessions.filter((r: Pack) => r.status === "Closed")
    .flatMap((r: Pack) => (r.foreign_drawers || [])
      .filter((d: Pack) => Number(d.expected_fx ?? 0) !== 0 && d.counted_fx == null)
      .map((d: Pack) => [r.session, d.currency].filter(Boolean).join(" · ")))
    : (pos.uncounted_foreign_drawers || []).map((d: Pack) => [d.session, d.currency].filter(Boolean).join(" · "))
  const open = openTill(p)
  const closed = new Set((p.cashier_sessions || []).filter((r: Pack) => r.status === "Closed").map((r: Pack) => r.session).filter(Boolean))
  const openSessions = (p.cashier_sessions || []).filter((r: Pack) => r.status === "Open")
  const openOutlets = new Set(openSessions.map((r: Pack) => r.outlet).filter(Boolean))
  const variances = [...(pos.till_variance || []).filter((r: Pack) => r.counted == null || tenderDifference(r, p.currency)), ...rows.filter(r => Number(r.difference))]
  if (counted.length || shortages.length || variances.some(r => !open || closed.has(r.session) ||
      (pos.integrated && !r.session && r.outlet && r.outlet !== "Unassigned" && openSessions.length > 0 &&
        !openOutlets.has(r.outlet))))
    return <>{status("Out of Balance", affected)}{uncounted.length > 0 && status("Unverified", uncounted.join(", "))}</>
  if (uncounted.length) return status("Unverified", uncounted.join(", "))
  if (open) return status("Provisional", affected || t("Open till"))
  if (includeOutletChecks && (pos.mismatches?.length || pos.status === "Out of Balance")) return status("Out of Balance", affected)
  if (includeOutletChecks && (pos.controls?.status === "Unverified" || pos.status === "Unverified")) return status("Unverified", affected)
  if (pos.warnings?.length || p.cashier_warning || !pos.till_variance || rows.some(r => r.mode_breakdown_unverified))
    return status("Unverified", affected)
  return status("Balanced")
}
function tillTables(p: Pack) {
  const precision = tieOutPrecision({ currency: p.currency })
  const pos = p.pos_audit
  return (
    <>
      {warning(p.cashier_warning)}
      <Table title="Tender" precision={precision} rows={tenderCounts(p)} fields="session mode expected counted difference" />
      <Table title="Foreign drawers" rows={(p.cashier_sessions || []).flatMap((r: Pack) =>
        (r.foreign_drawers || []).map((drawer: Pack) => ({...drawer, session:r.session})))} fields="session currency expected_fx counted_fx variance_fx" />
      <Table
        title="Cashier sessions"
        precision={precision}
        rows={p.cashier_sessions?.map((session: Pack) => {
          const difference = countedDifference(session)
          return difference == null ? session : {...session, difference}
        })}
        fields="session outlet user status expected_cash counted_cash difference variance"
      />
      <Table
        title="Till reconciliation"
        precision={precision}
        rows={pos?.till_reconciliation}
        fields="session outlet mode direct_tenders expected difference"
      />
      {pos?.till_reconciliation?.some((r: Pack) => r.mode_breakdown_unverified) &&
        status("Unverified", t("Tender breakdown unavailable"))}
    </>
  )
}
function roomPostingTable(pos: Pack) {
  return (
    <Table
      title="Outlet postings to rooms"
      rows={pos.room_postings?.map((r: Pack) => ({
        ...r,
        bill_no: r.bill_no || r.name,
        amount: r.total ?? r.amount,
        status:
          pos.mismatches?.some((m: Pack) => m.reference === (r.bill_no || r.name)) ||
          r.mismatch ||
          r.room_mismatch
            ? "Out of Balance"
            : pos.warnings?.length || !Array.isArray(pos.mismatches)
              ? "Unverified"
              : "Room postings matched",
      }))}
      fields="outlet bill_no room folio guest_name amount folio_charge status"
    />
  )
}
function Pos({ p }: { p: Pack }) {
  const currency = useContext(Currency)
  const pos = p.pos_audit
  if (!pos) return <>
    {!p.errors?.pos_audit && !savedPeriod(p)?.outlets.length && warning({message: t("Outlet totals unavailable")})}
    {hasTillEvidence(p) && <>{tillProof(p)}{tillTables(p)}</>}
  </>
  const controls = pos.controls
  const payments: Pack[] = pos.payments_by_mode || []
  const period = savedPeriod(p)
  const savedOutlets = period?.outlets.map(o => ({outlet: o.outlet_id ?? o.outlet, name: o.outlet,
    legacy_outlet: o.legacy_outlet, joinKey: o.joinKey})) ?? []
  const identities = [...savedOutlets, ...(pos.outlets ?? [])]
  const label = outletLabels([...identities, ...payments])
  const rows = outlets(pos.outlets, period).map(r => ({...r, name:label(r)} as Pack))
  const modes = [...new Set(payments.map((r) => r.mode))]
  const venues = new Map<string, {label: string; amounts: Map<string, number>}>()
  for (const payment of payments) {
    const key = outletJoinKey(payment, identities)
    const venue = venues.get(key) ?? {label: label(payment, true), amounts: new Map<string, number>()}
    venue.amounts.set(payment.mode, (venue.amounts.get(payment.mode) ?? 0) + Number(payment.amount))
    venues.set(key, venue)
  }
  return (
    <>
      {hasTillEvidence(p) ? tillProof(p, true) : pos.status && status(pos.status)}
      {pos.integrated == null && <p>{t("Provider state not recorded")}</p>}
      {(pos.warnings || []).map((w: Pack, i: number) => (
        <Fragment key={i}>{warning(w)}</Fragment>
      ))}
      {!rows.length && pos?.integrated === false && !controls && !pos.warnings?.length && (
        <p>{t("No outlet activity")}</p>
      )}
      <Table
        title="Outlet sales summary"
        rows={rows}
        fields={
          "name " +
          (rows.some((r) => r.unclassified) ? outletFields : outletFields.replace(" unclassified", ""))
        }
      />
      {rows.some((r) => r.discounts != null && (r.item_discount == null || r.order_discount == null)) &&
        status("Unverified", t("Discount breakdown unavailable"))}
      <Table title="Settlement" rows={rows} fields={"name " + settlements} />
      {!!payments.length && (
        <div className="audit-block">
          <h4>{t("Collections by mode and outlet")}</h4>
          <div className="audit-scroll">
            <table>
              <thead>
                <tr>
                  <th>{t("Tender")}</th>
                  {[...venues].map(([key, venue]) => (
                    <th key={key}>{venue.label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {modes.map((m) => (
                  <tr key={m}>
                    <th>{m}</th>
                    {[...venues].map(([key, venue]) => (
                      <td key={key}>{venue.amounts.has(m) ? fmtAmount(venue.amounts.get(m)!, currency) : "—"}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
      {tillTables(p)}
      {roomPostingTable(pos)}
      <Table
        title="Mismatch"
        rows={pos.mismatches}
        fields="reference outlet folio expected posted amount difference reason"
      />
      {Object.entries(pos.house_postings || {}).map(([group, items]) => (
        <Table
          key={group}
          title={group}
          rows={items as Pack[]}
          fields="outlet reference posting_type party room folio amount"
        />
      ))}
      {controls?.detail === false || pos.detail === false ? (
        <p>{t("Detail withheld for your role")}</p>
      ) : controls?.reason === "controls_provider_missing" || (!controls && pos.integrated === true) ? (
        <>
          {status("Unverified", t("Controls provider not installed"))}
          {warning(controls)}
        </>
      ) : controls?.status === "Unverified" ? (
        warning(controls)
      ) : controls?.controls?.length === 0 ? (
        <p>
          {t("POS controls")} · {t("Nil activity")}
        </p>
      ) : (
        <Table title="POS controls" rows={controls?.controls} fields="control outlet reference amount" />
      )}
    </>
  )
}

const periodLabels = ["Today", "MTD", "YTD"]
type Measure = { group?: string; id?: string; field: string; value: unknown; currency?: string }
function measures(row: Pack | undefined, fields: string, group?: string, id?: string): Measure[] {
  return row
    ? fields
        .split(" ")
        .filter((field) => row[field] != null)
        .map((field) => ({ field, value: row[field], group, id, currency: row.currency }))
    : []
}
function series(
  title: string,
  periods: Pack[],
  read: (period: Pack, index: number) => Measure[],
  currency: string,
) {
  const values = new Map<string, { label: string; cells: ReactNode[] }>()
  periods.forEach((period, index) => {
    const occurrences = new Map<string, number>()
    for (const m of read(period, index)) {
      const identity = JSON.stringify([m.id ?? m.group, m.field])
      const occurrence = occurrences.get(identity) || 0
      occurrences.set(identity, occurrence + 1)
      const key = JSON.stringify([identity, occurrence])
      const row = values.get(key) || {
        label: [m.group, name(m.field)].filter(Boolean).join(" · "),
        cells: ["—", "—", "—"],
      }
      row.cells[index] = cell(m.field, m.value, currency, m)
      values.set(key, row)
    }
  })
  return (
    values.size > 0 && (
      <div className="audit-block">
        <h4>{t(title)}</h4>
        <table>
          <thead>
            <tr>
              <th>{t("Description")}</th>
              {periodLabels.map((l) => (
                <th key={l}>{t(l)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {[...values].map(([key, row]) => (
              <tr key={key}>
                <th>{row.label}</th>
                {row.cells.map((c, i) => (
                  <td key={i}>{c}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  )
}
function departmentNet(period: Pack) {
  const departments: Pack[] | undefined = period.usali_departments
  if (!departments?.length || departments.some((d) => d.net == null)) return undefined
  return departments.reduce((total, d) => total + Number(d.net), 0)
}
function managerBlocks(p: Pack) {
  const periods: Pack[] = p.audit_report?.periods || []
  const outletLabel = outletLabels(periods.flatMap(r => [...(r.outlets || []), ...(r.payments_by_mode || [])]))
  const block = (title: string, read: (period: Pack, index: number) => Measure[]) =>
    series(title, periods, read, p.currency)
  return (
    <>
      {openTill(p) && (
        <p>
          {t("Today")} · {status("Provisional", t("Open till"))}
        </p>
      )}
      {periods.map((r, i) => (
        <Fragment key={i}>
          {r.outlets?.some((o: Pack) => o.discounts != null && (o.item_discount == null || o.order_discount == null)) && <p>{t(periodLabels[i])} · {t("Discount breakdown unavailable")}</p>}
          {r.outlet_warning && (
            <div>
              {t(periodLabels[i])}
              {warning(r.outlet_warning)}
            </div>
          )}
        </Fragment>
      ))}
      {block("PMS sales by type", (r) =>
        (r.pms_sales_by_type || []).flatMap((s: Pack) => {
          const group = name(s.type)
          const rowMeasures = measures(s, sales, group)
          const present = new Set(rowMeasures.map((m) => m.field))
          if (s.tax_status === "unresolved" || s.net === null || s.vat === null) {
            if (!present.has("net") && ("net" in s || s.tax_status === "unresolved")) {
              rowMeasures.unshift({ field: "net", value: null, group })
            }
            if (!present.has("vat") && ("vat" in s || s.tax_status === "unresolved")) {
              const netIdx = rowMeasures.findIndex((m) => m.field === "net")
              rowMeasures.splice(netIdx >= 0 ? netIdx + 1 : 0, 0, { field: "vat", value: null, group })
            }
          }
          return rowMeasures
        }),
      )}
      {block("USALI departments", (r) => [
        ...(r.usali_departments || []).flatMap((d: Pack) => [
          ...measures(d, "net tax gross", t(d.name)),
          ...(d.children || []).flatMap((c: Pack) => measures(c, "net tax gross", d.name + " / " + c.name, c.key)),
        ]),
        ...measures({ property_net: departmentNet(r) }, "property_net"),
      ])}
      {block("Taxes & levies", (r) => {
        const tx = r.taxes
        if (!tx) return []
        const hasV2 = "vat_pms_posted" in tx || "vat_total" in tx || "status" in tx
        if (!hasV2) {
          return [
            ...measures(tx, "vat_pms levy"),
            ...(tx.vat_pos || []).flatMap((v: Pack) =>
              measures(v, "amount", t("POS VAT") + " · " + v.account),
            ),
          ]
        }
        const rows: Measure[] = []
        if ("vat_pms_posted" in tx) rows.push({ field: "vat_pms_posted", value: tx.vat_pms_posted })
        if ("vat_pms_estimated" in tx) rows.push({ field: "vat_pms_estimated", value: tx.vat_pms_estimated })
        if ("vat_pms" in tx) rows.push({ field: "vat_pms", value: tx.vat_pms })
        if ("vat_pos_total" in tx) rows.push({ field: "vat_pos_total", value: tx.vat_pos_total })
        for (const v of tx.vat_pos || []) {
          rows.push(...measures(v, "amount", t("POS VAT") + " · " + v.account))
        }
        if ("vat_total" in tx) rows.push({ field: "vat_total", value: tx.vat_total })
        if ("levy" in tx) {
          const anyLht = periods.some((per) => per.taxes?.levy_label === "Local Hotel Tax")
          rows.push({ field: anyLht ? "levy_lht" : "levy", value: tx.levy })
        }
        return rows
      })}
      {block("Transfers", (r) => measures(r.transfers, "pos_to_pms pos_to_house allowance_applied"))}
      {block("Revenue by source", (r) =>
        measures(r.revenue_summary, "pms_net pos_net banquet_net property_net property_tax property_gross"),
      )}
      {block("Collections", (r) => [
        ...(r.collections?.modes || []).flatMap((m: Pack) =>
          measures({ ...m, collection_total: m.total }, "front_desk outlets collection_total txns", m.mode),
        ),
        ...(r.collections?.transfers || []).flatMap((m: Pack) =>
          measures(m, "amount txns", [t("Transfers"), m.outlet, m.mode, m.internal_transfer ? t("Internal transfer") : m.is_direct_bill ? t("Direct bill") : m.is_room_charge ? t("Room charge") : ""].filter(Boolean).join(" · ")),
        ),
        ...measures(r.collections, "grand_total"),
      ])}
      {block("Collections by currency", (period, i) => {
        const rows = period.collections?.by_tender_currency ?? (i === 0 ? p.receipt_detail?.by_tender_currency : undefined)
        const modes: Pack[] | undefined = period.collections?.modes
        const direct = modes?.reduce((sum, m) => sum + Number(m.outlets || 0), 0)
        const covered = (rows || []).filter((m: Pack) => m.source === "outlets")
          .reduce((sum: number, m: Pack) => sum + Number(m.home_amount), 0)
        const sumRecorded = (rows || []).reduce((sum: number, m: Pack) => sum + Number(m.home_amount || 0), 0)
        const missing = direct != null ? direct - covered : (period.collections?.grand_total ?? sumRecorded) - sumRecorded
        const hasGap = Math.abs(missing) > 1e-8
        const data = (rows || []).flatMap((m: Pack) => {
          const label = m.mode + " · " + m.currency
          const group = m.source === "outlets" ? t("Direct outlet collections") :
            hasGap ? t("Front-desk collections by currency") : ""
          return measures(m, "fx_amount home_amount", [group, label].filter(Boolean).join(" · "))
        })
        if (hasGap) data.push(...measures({amount:missing}, "amount", t("Direct outlet collections outside front-desk currency breakdown")))
        return data.length ? data : measures({status:rows ? "Nil activity" : "Currency breakdown unavailable"}, "status")
      })}
      {block("Room statistics", (r) =>
        measures(
          r.room_summary,
          "room_nights ooo_nights available_usali available_sellable sold day_use complimentary house_use no_shows adults children avg_guests_per_room reservations_confirmed reservations_unconfirmed walk_ins occupancy_pct adr revpar trevpar",
        ),
      )}
      {block("Outlet sales summary", (r, i) =>
        outlets(r.outlets, savedPeriod(p, (["day", "mtd", "ytd"] as const)[i])).flatMap((o) => measures(o, outletFields + " " + settlements, outletLabel(o), outletJoinKey(o, r.outlets))),
      )}
      {block("Collections by mode and outlet", (r) =>
        (r.payments_by_mode || []).flatMap((m: Pack) =>
          measures(m, "amount txns", outletLabel(m) + " · " + m.mode, JSON.stringify([outletJoinKey(m, r.outlets), m.mode])),
        ),
      )}
      {block("Ledger continuity", (r) =>
        (r.ledger_continuity || []).flatMap((l: Pack) => [
          ...measures(l, "source opening", l.ledger),
          ...(l.components || []).flatMap((c: Pack) => measures(c, "amount", l.ledger + " · " + c.key)),
          ...measures(l, "closing unexplained status reason message", l.ledger),
        ]),
      )}
    </>
  )
}
function voucherCause(reason: string) {
  switch (reason) {
    case "unlinked_payment_entry": return t("Unlinked direct receipt")
    case "manual_journal_entry": return t("Manual journal entry")
    case "voucher_amount_mismatch": return t("Amount mismatch")
    default: return t("Unlinked GL posting")
  }
}

export function UnmatchedVoucherTable({summary, actions = false, currency}: {
  summary: ControlTieOutSummary
  actions?: boolean
  currency?: string
}) {
  const vouchers = unmatchedVouchers(summary)
  if (!vouchers.length || summary.blocked_category === "1a" || tieOutState(summary) === "unverified" ||
      !completeTieOut(summary)) return null
  const truncated = summary.unmatched_vouchers_truncated || summary.controls?.some(row => row.unmatched_vouchers_truncated)
  const code = summary.currency || currency
  const title = t("Unmatched accounting vouchers")
  return (
    <section className="mt-4 space-y-2 border-t border-line pt-3 text-sm">
      <h4 className="font-semibold">{title}</h4>
      <div className="overflow-x-auto print:overflow-visible">
        <table aria-label={title} className="w-full text-start print:table-fixed print:[overflow-wrap:anywhere]">
          <thead className="bg-subtle text-secondary-ink">
            <tr className="*:px-2 *:py-2 *:text-start">
              <th scope="col">{t("accounting|Voucher")}</th>
              <th scope="col">{t("Date")}</th>
              <th scope="col">{t("accounting|Party")}</th>
              <th scope="col">{t("Control account")}</th>
              <th scope="col">{t("Cause")}</th>
              <th scope="col" className="text-end!">{t("Amount")}</th>
            </tr>
          </thead>
          <tbody>
            {vouchers.map((item, index) => {
              const url = actions && erpVoucherUrl(item.voucher_type, item.voucher_no)
              const number = <bdi>{item.voucher_no}</bdi>
              return (
                <tr key={index} className="border-b border-line break-inside-avoid *:px-2 *:py-2 *:align-top">
                  <td>{url ? <a className="text-accent-ink underline" href={url} target="_blank" rel="noopener noreferrer">{number} ↗</a> : number}</td>
                  <td><bdi>{item.posting_date || "—"}</bdi></td>
                  <td><bdi>{item.party || "—"}</bdi></td>
                  <td><bdi>{item.account || item.bucket_label || item.bucket_key || "—"}</bdi></td>
                  <td><Badge tone="amber" className="whitespace-normal">{voucherCause(item.reason)}</Badge></td>
                  <td className="text-end tabular-nums"><bdi>{code} {fmtAmount(item.amount, code, tieOutPrecision(summary))}</bdi></td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {truncated && <p className="text-warning-ink">{t("Only some unmatched vouchers are shown. Review the full ledger in Accounting.")}</p>}
      {vouchers.some(item => item.reason === "unlinked_payment_entry") &&
        <p>{t("For a receipt without a folio link, cancel and record it on the guest folio, allocate it to an open invoice, or reclassify it to a non-hotel advance account.")}</p>}
      {vouchers.some(item => item.reason !== "unlinked_payment_entry") &&
        <p>{t("Compare each voucher with the folio. Ask Finance to correct the source posting and rerun the tie-out.")}</p>}
    </section>
  )
}

function proof(p: Pack, renderGL: (gl: Pack, currency: string) => ReactNode) {
  const periods: Pack[] = p.audit_report?.periods || []
  const pos = p.pos_audit
  const gl = p.gl_control_tieout
  return (
    <>
      {(periods.length ? periods : [{}]).map((r, i) => {
        const dept = r.departmental_reconciliation || (!i && p.departmental_reconciliation)
        return (
          <div key={i}>
            <h4>{t(periodLabels[i])}</h4>
            {dept ? (
              <>
                <Table title="Departmental reconciliation" rows={[dept]} fields="net tax gross pass_through lhs" />
                <Table title="Settlement" rows={[dept]} fields="payments city_receipts city_transfers write_offs delta_g delta_a delta_x delta_d delta_k net_ledger_movement rhs variance status" />
                {p.version >= 3 && <ProofBridge proof={dept} currency={p.currency} />}
              </>
            ) : (
              status("Unverified", t("Departmental reconciliation unavailable"))
            )}
            <OpeningReceiptWarning period={r} proof={dept} />
            {dept?.package_entitlement && <Table title="Package entitlement ledger" rows={[dept.package_entitlement]} fields="opening movement closing" />}
            {warning(r.outlet_warning)}
            <Table
              title="Gross + allowance = direct tenders + room postings + house postings"
              rows={r.outlet_reconciliation}
              fields="outlet gross allowance direct_tenders room_postings house_postings difference status"
            />
            <Table
              title="Ledger continuity"
              rows={r.ledger_continuity}
              fields="ledger source opening closing unexplained status reason message"
            />
            <Table title="Ledger continuity" rows={(r.ledger_continuity || []).flatMap((l: Pack) =>
              (l.components || []).map((c: Pack) => ({ledger:l.ledger, ...c})))} fields="ledger key amount" />
          </div>
        )
      })}
      {pos && !standaloneWithoutOutlets(p) && (
        <>
          {(pos.warnings || []).map((w: Pack, i: number) => (
            <Fragment key={i}>{warning(w)}</Fragment>
          ))}
          {pos.room_postings?.length ? roomPostingTable(pos) : <h4>{t("Outlet postings to rooms")}</h4>}
          {status(
            pos.mismatches?.length
              ? "Out of Balance"
              : Array.isArray(pos.mismatches) && !pos.warnings?.length
                ? "Room postings matched"
                : "Unverified",
          )}
          <Table
            title="Mismatch"
            rows={pos.mismatches}
            fields="reference outlet folio expected posted amount difference reason"
          />
          <Table title="Folio charges" rows={(pos.mismatches || []).flatMap((m: Pack) =>
            (m.folio_charges || []).map((c: Pack) => ({reference:m.reference,...c})))} fields="reference charge folio amount" />
        </>
      )}
      {hasTillEvidence(p) && (
        <>
          <h4>{t("Till reconciliation")}</h4>
          {tillProof(p)}
          {tillTables(p)}
        </>
      )}
      {!gl && (p.gl_control_tieout_cause || pos?.integrated === true) && status("Unverified", t(p.gl_control_tieout_cause) || t("Accounting GL control tie-out could not be verified."))}
      {gl && (
        <div>
          {renderGL(gl, p.currency)}
          <UnmatchedVoucherTable summary={gl} currency={p.currency} />
          {completeTieOut(gl as ControlTieOutSummary) && <Table title="Total variance" rows={[{variance:gl.total_variance}]} fields="variance" currency={gl.currency} precision={tieOutPrecision(gl)} />}
          {[gl.cause,gl.variance_kind,gl.reason,gl.error_code].filter(Boolean).join(" · ")}
          <Table
            title="Details"
            rows={reconcilingItems(gl.reconciling_items)}
            fields="outlet pos_invoice till sales_invoice reason"
          />
        </div>
      )}
    </>
  )
}
function standaloneWithoutOutlets(p: Pack) {
  const pos = p.pos_audit
  return (
    pos?.integrated === false &&
    Array.isArray(pos?.outlets) &&
    !pos.outlets.length &&
    !pos.controls &&
    !pos.warnings?.length &&
    !pos.payments_by_mode?.length &&
    !pos.room_postings?.length &&
    !pos.mismatches?.length &&
    !pos.till_reconciliation?.length &&
    !p.cashier_sessions?.length &&
    !Object.keys(pos.house_postings || {}).length
  )
}
export const structuredTitles = ["Night Audit", "POS & Outlets", "Manager's Report", "Reconciliation Proof"]
export const sheetPrintWidth: Record<string, PrintWidth> = {
  "Night Audit": "wide",
  "POS & Outlets": "wide",
  "Manager's Report": "narrow",
  "Reconciliation Proof": "wide",
}
const sources = [
  ["room_status", "room_charges", "checked_out_settlements", "pms_sales_by_type", "receipt_detail"],
  ["pos_audit", "cashier_sessions"],
  ["audit_report"],
  ["departmental_reconciliation", "gl_control_tieout"],
]
const hasRows = (v: unknown): boolean =>
  Array.isArray(v)
    ? v.length > 0
    : !!v && typeof v === "object" && Object.values(v).some((x) => typeof x === "number" || (typeof x === "string" && x.length > 0) || hasRows(x))

function activeStructuredSheets(p: Pack, selected?: number): boolean[] {
  const periods: Pack[] = p.audit_report?.periods || []
  const active = [
    !!savedPeriod(p)?.rooms || !!(p.version >= 3 && p.billed_ahead_charges?.length) || revisionPack(p) || sources[0].some((k) => hasRows(p[k])),
    !!savedPeriod(p)?.outlets.length || !!p.cashier_sessions?.length || (!!p.pos_audit && (!standaloneWithoutOutlets(p) || selected === 1)),
    periods.some(
      (r) =>
        r.outlet_warning ||
        [
          "pms_sales_by_type",
          "usali_departments",
          "taxes",
          "transfers",
          "revenue_summary",
          "collections",
          "room_summary",
          "outlets",
          "ledger_continuity",
          "payments_by_mode",
        ].some((k) => hasRows(r[k])),
    ),
    !!(
      p.departmental_reconciliation ||
      p.gl_control_tieout || p.gl_control_tieout_cause || hasTillEvidence(p) ||
      p.pos_audit?.room_postings?.length || p.pos_audit?.mismatches?.length ||
      periods.some((r) => r.departmental_reconciliation || r.usali_departments?.length || r.ledger_continuity?.length || r.outlet_reconciliation?.length)
    ),
  ]
  sources.forEach((keys, i) => {
    if (keys.some((k) => p.errors?.[k])) active[i] = true
  })
  return active
}

export function structuredPrintWidth(p: Pack, selected?: number): PrintWidth {
  if (p.figures_hidden) return "narrow"
  if (selected != null) return sheetPrintWidth[structuredTitles[selected]] ?? "narrow"
  const active = activeStructuredSheets(p)
  const first = Math.max(0, active.indexOf(true))
  return structuredTitles.some((title, i) => (active[i] || first === i) && sheetPrintWidth[title] === "wide")
    ? "wide"
    : "narrow"
}

// CSS string escapes also prevent user-controlled names from terminating the style element.
function quoted(value: string) {
  return '"' + value.replace(/["\\<>\u0000-\u001f]/g, (c) => "\\" + c.charCodeAt(0).toString(16) + " ") + '"'
}
export function StructuredPack({
  p,
  printedBy,
  audit,
  renderGL,
  selected,
  showRevision = true,
  printedAt = new Date(),
  onRebuild,
}: {
  p: Pack
  printedBy: string
  audit?: string
  showRevision?: boolean
  renderGL: (gl: Pack, currency: string) => ReactNode
  selected?: number
  printedAt?: Date
  onRebuild?: () => void
}) {
  if (p.figures_hidden) return <p>{t("Detail withheld for your role")}</p>
  const active = activeStructuredSheets(p, selected)
  const nil = structuredTitles.filter((_, i) => !active[i])
  const first = selected ?? Math.max(0, active.indexOf(true))
  const stamp = t("Printed on {when} by {user}", {
    when: printedAt.toISOString().slice(0, 19).replace("T", " ") + " UTC",
    user: printedBy,
  })
  const footer =
    "@bottom-left { content: " +
    quoted(stamp) +
    "; font: 8pt sans-serif } @bottom-right { content: " +
    quoted(t("Page")) +
    ' " " counter(page) " ' +
    t("of") +
    ' " counter(pages); font: 8pt sans-serif }'
  return (
    <Currency.Provider value={p.currency}>
      <div className="structured-pack">
        <style>{"@page {" + footer + "}"}</style>
        {structuredTitles.map((title, i) => {
          if ((selected != null && i !== selected) || (!active[i] && first !== i)) return null
          return (
            <section className="structured-sheet" data-print-width={sheetPrintWidth[title]} key={title}>
              <header>
                <span>
                  {p.property_name} · {p.business_date} · {p.currency}
                </span>
                <h3>{t(title)}</h3>
                {(i === 0 || i === 2) && <RevenueBasisBadge basis={p.revenue_basis} />}
              </header>
              {first === i && showRevision && <RevisionBanner p={p} audit={audit} />}
              {first === i && nil.length > 0 && (
                <p>
                  {t("Nil activity")} · {nil.map((k) => t(k)).join(", ")}
                  {standaloneWithoutOutlets(p) && <> · {t("No outlet activity")}</>}
                </p>
              )}
              {sources[i].map(
                (k) => p.errors?.[k] && <p key={k}>{status("Unverified", k + " · " + p.errors[k])}</p>,
              )}
              {active[i] &&
                [() => <Day p={p} onRebuild={onRebuild} />, () => <><PackOutlets p={p}/><Pos p={p} /></>, () => managerBlocks(p), () => proof(p, renderGL)][i]()}
            </section>
          )
        })}
      </div>
    </Currency.Provider>
  )
}
