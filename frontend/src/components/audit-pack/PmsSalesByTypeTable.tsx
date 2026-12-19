import { Fragment, useState } from "react"
import { ChevronDown, ChevronRight, Download } from "lucide-react"
import { Badge } from "../ui/badge"
import { Button } from "../ui/button"
import { downloadCsv } from "../../lib/csv"
import { fmtAmount, roundMoney } from "../../lib/money"
import { t } from "../../lib/i18n"
import { erpVoucherUrl, type Pack } from "../../lib/eod"

export interface PmsSalesFolioRow {
  folio: string
  room?: string
  guest_name?: string
  customer?: string
  tax_status: "posted" | "estimated" | "unresolved" | "standalone" | string
  source?: string
  erp_document_type?: string | null
  erp_document?: string | null
  tax_template?: string | null
  effective_rates?: number[]
  net: number | null
  vat: number | null
  levy: number
  gross: number
  error_code?: string | null
  error_message?: string | null
}

export interface PmsSalesRow {
  type: string
  tax_status?: "posted" | "estimated" | "mixed" | "unresolved" | "standalone" | string
  net: number | null
  vat: number | null
  levy?: number | null
  discount?: number | null
  adjustment?: number | null
  gross: number | null
  posted_net?: number | null
  posted_vat?: number | null
  estimated_net?: number | null
  estimated_vat?: number | null
  unresolved_count?: number
  unresolved_gross?: number | null
  folios?: PmsSalesFolioRow[]
  folios_truncated?: boolean
  folios_total_count?: number
}

export interface TaxDeterminationMeta {
  version?: number
  as_of_date?: string | null
  status?: "posted" | "estimated" | "mixed" | "unresolved" | "standalone" | "no_activity" | string
  mode?: string
  property_template?: string | null
  property_tax_label?: string | null
  property_tax_rate?: number | null
  inclusive?: number | boolean
  room_levy_taxable?: number | boolean
  room_levy_label?: string | null
  posted_gross?: number | null
  estimated_gross?: number | null
  unresolved_gross?: number | null
  unresolved_count?: number
  error_codes?: string[]
  disclosure_text?: string | null
}

const SALES_TYPE_LABELS: Record<string, string> = {
  room: "Room",
  day_use: "Day use",
  no_show: "No-show",
  cancellation: "Cancellation",
  late_checkout: "Late checkout",
  early_checkin: "Early check-in",
  incidental: "Incidental",
  allowance: "Allowance",
  credit_note: "Credit note",
}

function salesTypeLabel(type: string): string {
  const key = SALES_TYPE_LABELS[type]
  if (key) return t(key)
  return type.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase())
}

/** Detect pre-v2 bridged audit packs saved with VAT=0 and Gross-as-Net without mutating stored data. */
export function isLegacyUnrebuiltTaxPack(p?: Pack | null): boolean {
  if (!p || p.tax_determination != null) return false
  const rows: PmsSalesRow[] = Array.isArray(p.pms_sales_by_type) ? p.pms_sales_by_type : []
  if (!rows.length) return false
  if (rows.some((r) => r.tax_status != null || r.net == null || r.vat == null)) return false
  const mode = typeof p.revenue_basis?.mode === "string" ? p.revenue_basis.mode : ""
  const bridged = Boolean(p.erp_tax_managed || mode.startsWith("bridge_") || p.gl_control_tieout)
  if (!bridged) return false
  const totalVat = rows.reduce((acc, r) => acc + Number(r.vat ?? 0), 0)
  if (Math.abs(totalVat) > 1e-6) return false
  const totalNet = rows.reduce((acc, r) => acc + Number(r.net ?? 0), 0)
  const totalLevy = rows.reduce((acc, r) => acc + Number(r.levy ?? 0), 0)
  const totalGross = rows.reduce((acc, r) => acc + Number(r.gross ?? 0), 0)
  return totalNet > 0 && Math.abs(totalNet + totalLevy - totalGross) <= 1e-6
}

/** Build CSV header + raw rows preserving null unresolved Net/VAT as empty cells (never "0"). */
export function buildPmsSalesCsvRows(rows: PmsSalesRow[]): {
  header: string[]
  rows: (string | number | null)[][]
} {
  const hasDiscount = rows.some((r) => "discount" in r)
  const hasAdjustment = rows.some((r) => "adjustment" in r)
  const header = [
    t("Type"),
    t("Net"),
    t("VAT"),
    t("Room levy"),
    ...(hasDiscount ? [t("Discounts (memo)")] : []),
    ...(hasAdjustment ? [t("Adjustments (memo)")] : []),
    t("Gross"),
  ]
  const csvRows = rows.map((r) => {
    const unresolved = r.tax_status === "unresolved"
    const netVal = unresolved || r.net == null ? null : r.net
    const vatVal = unresolved || r.vat == null ? null : r.vat
    const levyVal = r.levy == null ? null : r.levy
    const grossVal = r.gross == null ? null : r.gross
    return [
      salesTypeLabel(r.type),
      netVal,
      vatVal,
      levyVal,
      ...(hasDiscount ? [r.discount == null ? null : r.discount] : []),
      ...(hasAdjustment ? [r.adjustment == null ? null : r.adjustment] : []),
      grossVal,
    ]
  })
  return { header, rows: csvRows }
}

function statusPill(status?: string) {
  switch (status) {
    case "posted":
      return <Badge tone="green">{t("Posted")}</Badge>
    case "estimated":
      return <Badge tone="sky">{t("Estimated (Tax Rule)")}</Badge>
    case "mixed":
      return <Badge tone="sky">{t("Posted + Estimated")}</Badge>
    case "unresolved":
      return <Badge tone="rose">{t("Tax Unresolved")}</Badge>
    default:
      return null
  }
}

function folioStatusBadge(status?: string) {
  switch (status) {
    case "posted":
      return <Badge tone="green">{t("Posted")}</Badge>
    case "estimated":
      return <Badge tone="sky">{t("Estimated")}</Badge>
    case "unresolved":
      return <Badge tone="rose">{t("Tax Unresolved")}</Badge>
    default:
      return null
  }
}

function statusDotClass(status?: string) {
  switch (status) {
    case "posted":
      return "bg-emerald-500"
    case "estimated":
    case "mixed":
      return "bg-sky-500"
    case "unresolved":
      return "bg-rose-500"
    default:
      return ""
  }
}

function formatMoneyCell(value: number | null | undefined, currency: string): string {
  if (value == null || !Number.isFinite(Number(value))) return "—"
  return fmtAmount(Number(value), currency)
}

function sumResolved(rows: PmsSalesRow[], key: "net" | "vat" | "levy" | "discount" | "adjustment" | "gross", currency: string): number | null {
  if (rows.some((r) => r[key] == null || (key === "net" || key === "vat") && r.tax_status === "unresolved")) {
    return null
  }
  return roundMoney(
    rows.reduce((acc, r) => acc + Number(r[key] ?? 0), 0),
    currency,
  )
}

function resolveDisclosure(taxDet?: TaxDeterminationMeta | null, effectiveStatus?: string): string {
  if (taxDet?.disclosure_text) return taxDet.disclosure_text
  if ((effectiveStatus === "estimated" || effectiveStatus === "mixed") && taxDet?.property_tax_rate != null) {
    const rate = String(taxDet.property_tax_rate)
    return taxDet.inclusive
      ? t("Rates include estimated VAT ({rate}%). Final tax breakdown is issued on the accounting tax invoice at settlement.", { rate })
      : t("Estimated VAT ({rate}%) is calculated on the accounting tax invoice at settlement.", { rate })
  }
  return ""
}

export function PmsSalesByTypeTable({
  rows = [],
  taxDetermination,
  currency,
  legacySnapshot = false,
  onRebuild,
  exportName,
}: {
  rows?: PmsSalesRow[]
  taxDetermination?: TaxDeterminationMeta | null
  currency: string
  legacySnapshot?: boolean
  onRebuild?: () => void
  exportName?: string
}) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})
  if (!rows.length) return null

  const hasDiscount = rows.some((r) => "discount" in r)
  const hasAdjustment = rows.some((r) => "adjustment" in r)
  const anyUnresolved =
    taxDetermination?.status === "unresolved" ||
    rows.some((r) => r.tax_status === "unresolved" || r.net == null || r.vat == null)
  const overallStatus = anyUnresolved
    ? "unresolved"
    : taxDetermination?.status && taxDetermination.status !== "standalone" && taxDetermination.status !== "no_activity"
      ? taxDetermination.status
      : undefined
  const isBridged = Boolean(overallStatus)

  const totalNet = anyUnresolved ? null : sumResolved(rows, "net", currency)
  const totalVat = anyUnresolved ? null : sumResolved(rows, "vat", currency)
  const totalLevy = rows.some((r) => "levy" in r) ? sumResolved(rows, "levy", currency) : 0
  const totalDiscount = hasDiscount ? sumResolved(rows, "discount", currency) : null
  const totalAdjustment = hasAdjustment ? sumResolved(rows, "adjustment", currency) : null
  const totalGross = sumResolved(rows, "gross", currency)

  const postedNet = roundMoney(rows.reduce((acc, r) => acc + Number(r.posted_net ?? 0), 0), currency)
  const postedVat = roundMoney(rows.reduce((acc, r) => acc + Number(r.posted_vat ?? 0), 0), currency)
  const estNet = roundMoney(rows.reduce((acc, r) => acc + Number(r.estimated_net ?? 0), 0), currency)
  const estVat = roundMoney(rows.reduce((acc, r) => acc + Number(r.estimated_vat ?? 0), 0), currency)
  const showMixedSubline =
    overallStatus === "mixed" &&
    !anyUnresolved &&
    rows.some((r) => r.posted_net != null || r.estimated_net != null)

  const colCount = 5 + (hasDiscount ? 1 : 0) + (hasAdjustment ? 1 : 0)
  const levyConduit = !taxDetermination?.room_levy_taxable
  const levyAmount = totalLevy ?? 0
  const levyTooltip =
    levyConduit && (isBridged || levyAmount !== 0)
      ? t("Local Hotel Tax — statutory pass-through outside the VAT base")
      : undefined
  const disclosure = resolveDisclosure(taxDetermination, overallStatus)
  const showConduitFootnote = isBridged && levyConduit && Math.abs(levyAmount) > 1e-9
  const errorCodes = (taxDetermination?.error_codes || []).filter(Boolean)

  const toggle = (key: string) => setExpanded((prev) => ({ ...prev, [key]: !prev[key] }))
  const handleExportCsv = () => {
    if (!exportName) return
    const { header, rows: csvRows } = buildPmsSalesCsvRows(rows)
    downloadCsv(exportName, header, csvRows)
  }

  return (
    <div className="audit-block">
      {legacySnapshot && (
        <aside
          role="status"
          className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning bg-warning-subtle p-3 text-sm"
        >
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone="amber">{t("Legacy snapshot")}</Badge>
            <span>
              {t(
                "This audit pack was saved before authoritative tax breakdown was enabled. Rebuild the audit pack to calculate historical VAT and room levy without changing posted accounting entries.",
              )}
            </span>
          </div>
          {onRebuild && (
            <Button variant="outline" className="print:hidden" onClick={onRebuild}>
              {t("Rebuild audit pack")}
            </Button>
          )}
        </aside>
      )}
      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h4>{t("PMS sales by type")}</h4>
          {statusPill(overallStatus)}
        </div>
        {exportName && (
          <Button variant="ghost" className="h-7 px-2 text-xs print:hidden" onClick={handleExportCsv}>
            <Download className="size-3.5" aria-hidden />
            {t("Export CSV")}
          </Button>
        )}
      </div>
      {anyUnresolved && (
        <div role="alert" className="mb-2 rounded-lg border border-danger bg-danger-subtle px-3 py-2 text-xs text-danger-ink">
          <strong>{t("Tax Unresolved")}</strong>
          {" · "}
          {t("Tax breakdown could not be determined for all PMS charges; Net and VAT are withheld.")}
          {errorCodes.length > 0 && (
            <>
              {" ("}
              <code>{errorCodes.join(", ")}</code>
              {")"}
            </>
          )}
        </div>
      )}
      <div className="audit-scroll">
        <table>
          <thead>
            <tr>
              <th data-kind="code">{t("Type")}</th>
              <th data-kind="money">{t("Net")}</th>
              <th data-kind="money">{t("VAT")}</th>
              <th data-kind="money" title={levyTooltip}>
                {t("Room levy")}
              </th>
              {hasDiscount && (
                <th data-kind="money" className="text-muted-ink">
                  {t("Discounts (memo)")}
                </th>
              )}
              {hasAdjustment && (
                <th data-kind="money" className="text-muted-ink">
                  {t("Adjustments (memo)")}
                </th>
              )}
              <th data-kind="money">{t("Gross")}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, idx) => {
              const rowKey = `${row.type}-${idx}`
              const folios = Array.isArray(row.folios) ? row.folios : []
              const canExpand = folios.length > 0
              const isOpen = Boolean(expanded[rowKey])
              const rowUnresolved = row.tax_status === "unresolved"
              const dotClass = isBridged ? statusDotClass(row.tax_status) : ""
              return (
                <Fragment key={rowKey}>
                  <tr>
                    <td data-kind="code">
                      {canExpand ? (
                        <button
                          type="button"
                          aria-expanded={isOpen}
                          onClick={() => toggle(rowKey)}
                          className="inline-flex items-center gap-1.5 text-start font-medium hover:underline"
                        >
                          <span className="print:hidden" aria-hidden>
                            {isOpen ? <ChevronDown className="size-3.5" /> : <ChevronRight className="size-3.5" />}
                          </span>
                          {dotClass && <span className={`inline-block size-2 rounded-full ${dotClass}`} aria-hidden />}
                          <span>{salesTypeLabel(row.type)}</span>
                        </button>
                      ) : (
                        <span className="inline-flex items-center gap-1.5">
                          {dotClass && <span className={`inline-block size-2 rounded-full ${dotClass}`} aria-hidden />}
                          <span>{salesTypeLabel(row.type)}</span>
                        </span>
                      )}
                    </td>
                    <td data-kind="money">{rowUnresolved ? "—" : formatMoneyCell(row.net, currency)}</td>
                    <td data-kind="money">{rowUnresolved ? "—" : formatMoneyCell(row.vat, currency)}</td>
                    <td data-kind="money">{formatMoneyCell("levy" in row ? row.levy : 0, currency)}</td>
                    {hasDiscount && (
                      <td data-kind="money" className="text-muted-ink">
                        {formatMoneyCell(row.discount, currency)}
                      </td>
                    )}
                    {hasAdjustment && (
                      <td data-kind="money" className="text-muted-ink">
                        {formatMoneyCell(row.adjustment, currency)}
                      </td>
                    )}
                    <td data-kind="money">{formatMoneyCell(row.gross, currency)}</td>
                  </tr>
                  {canExpand && isOpen && (
                    <tr className="print:hidden">
                      <td colSpan={colCount} className="bg-subtle/60 p-2">
                        <table className="w-full text-xs">
                          <thead>
                            <tr className="text-muted-ink">
                              <th>{t("Folio")}</th>
                              <th>{t("Room")}</th>
                              <th>{t("Guest")}</th>
                              <th>{t("Payer")}</th>
                              <th>{t("Basis")}</th>
                              <th>{t("Reference")}</th>
                              <th data-kind="money">{t("Net")}</th>
                              <th data-kind="money">{t("VAT")}</th>
                              <th data-kind="money">{t("Room levy")}</th>
                              <th data-kind="money">{t("Gross")}</th>
                            </tr>
                          </thead>
                          <tbody>
                            {folios.map((f, fIdx) => {
                              const href = erpVoucherUrl(f.erp_document_type ?? undefined, f.erp_document ?? undefined)
                              const fUnres = f.tax_status === "unresolved"
                              return (
                                <tr key={`${f.folio}-${fIdx}`}>
                                  <td data-kind="id">
                                    <bdi>{f.folio || "—"}</bdi>
                                  </td>
                                  <td data-kind="id">{f.room || "—"}</td>
                                  <td>{f.guest_name || "—"}</td>
                                  <td>{f.customer || "—"}</td>
                                  <td>{folioStatusBadge(f.tax_status)}</td>
                                  <td>
                                    {href ? (
                                      <a
                                        className="text-accent-ink underline"
                                        href={href}
                                        target="_blank"
                                        rel="noopener noreferrer"
                                      >
                                        <bdi>{f.erp_document}</bdi> ↗
                                      </a>
                                    ) : f.erp_document ? (
                                      <bdi>{f.erp_document}</bdi>
                                    ) : f.error_code ? (
                                      <span className="text-danger-ink">
                                        <code>{f.error_code}</code>
                                        {f.error_message ? ` · ${f.error_message}` : ""}
                                      </span>
                                    ) : (
                                      f.tax_template || "—"
                                    )}
                                  </td>
                                  <td data-kind="money">{fUnres ? "—" : formatMoneyCell(f.net, currency)}</td>
                                  <td data-kind="money">{fUnres ? "—" : formatMoneyCell(f.vat, currency)}</td>
                                  <td data-kind="money">{formatMoneyCell(f.levy, currency)}</td>
                                  <td data-kind="money">{formatMoneyCell(f.gross, currency)}</td>
                                </tr>
                              )
                            })}
                          </tbody>
                        </table>
                        {row.folios_truncated && row.folios_total_count != null && (
                          <p className="mt-1 text-xs text-muted-ink">
                            {t("Showing first {shown} of {total} folios.", {
                              shown: String(folios.length),
                              total: String(row.folios_total_count),
                            })}
                          </p>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              )
            })}
          </tbody>
          <tfoot>
            <tr className="border-t-2 border-control font-semibold">
              <td>{t("Total")}</td>
              <td data-kind="money">{formatMoneyCell(totalNet, currency)}</td>
              <td data-kind="money">{formatMoneyCell(totalVat, currency)}</td>
              <td data-kind="money">{formatMoneyCell(totalLevy, currency)}</td>
              {hasDiscount && (
                <td data-kind="money" className="text-muted-ink">
                  {formatMoneyCell(totalDiscount, currency)}
                </td>
              )}
              {hasAdjustment && (
                <td data-kind="money" className="text-muted-ink">
                  {formatMoneyCell(totalAdjustment, currency)}
                </td>
              )}
              <td data-kind="money">{formatMoneyCell(totalGross, currency)}</td>
            </tr>
            {showMixedSubline && (
              <tr className="text-xs text-muted-ink">
                <td colSpan={colCount}>
                  {t("Posted: Net {postedNet} · VAT {postedVat} | Estimated (open folios): Net {estNet} · VAT {estVat}", {
                    postedNet: fmtAmount(postedNet, currency),
                    postedVat: fmtAmount(postedVat, currency),
                    estNet: fmtAmount(estNet, currency),
                    estVat: fmtAmount(estVat, currency),
                  })}
                </td>
              </tr>
            )}
          </tfoot>
        </table>
      </div>
      {disclosure && <p className="mt-1.5 text-xs text-muted-ink">{disclosure}</p>}
      {showConduitFootnote && (
        <p className="mt-1 text-xs text-muted-ink">
          {t("Local Hotel Tax (Room levy) is a non-VATable statutory pass-through excluded from the VAT base.")}
        </p>
      )}
    </div>
  )
}
