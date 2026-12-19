// @vitest-environment jsdom
/**
 * RED -> GREEN frontend tests for Kamra PR 3 (Authoritative Night Audit VAT & Room Levy UI):
 * - PmsSalesByTypeTable: status pills (Posted / Estimated / Posted + Estimated / Tax Unresolved),
 *   exact Tankhill AUDIT-2026-12-18 figures, Totals tfoot + Posted/Estimated sub-line,
 *   aligned inclusive/exclusive disclosure footer, Local Hotel Tax conduit tooltip + footnote
 * - Interactive row click folio drill-down (Sales Invoice ↗ link, Tax Rule, HSP-NA-TAX-002, truncation note)
 * - Fail-closed unresolved render ("—" never "0" in Net/VAT and Totals, alert callout)
 * - Legacy frozen bridged snapshot detection (amber "Legacy snapshot" banner + "Rebuild audit pack" action
 *   gated on can_rebuild, never mutating stored figures client-side)
 * - Standalone pack renders cleanly without bridge status pills or legacy banner
 * - Manager's Report "Taxes & levies" upgraded rows (PMS VAT Posted / Estimated / Total, POS VAT,
 *   Total Property VAT, Local Hotel Tax) including "—" on unresolved nulls
 * - CSV export null safety (null -> empty cell, never "0")
 * - 8-language i18n coverage across catalog.csv and all 8 locale JSONs with zero vendor leaks
 */
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { AuditPackView, StructuredPack } from "../src/screens/AuditPack"
import { toCsv } from "../src/lib/csv"
import {
  buildPmsSalesCsvRows,
  isLegacyUnrebuiltTaxPack,
  PmsSalesByTypeTable,
} from "../src/components/audit-pack/PmsSalesByTypeTable"
import ar from "../src/i18n/locales/ar.json"
import de from "../src/i18n/locales/de.json"
import es from "../src/i18n/locales/es.json"
import fil from "../src/i18n/locales/fil.json"
import fr from "../src/i18n/locales/fr.json"
import id from "../src/i18n/locales/id.json"
import pt from "../src/i18n/locales/pt.json"
import zhCN from "../src/i18n/locales/zh-CN.json"

const { auditPack, rebuildAuditPack } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { auditPack: vi.fn(), rebuildAuditPack: vi.fn() }
})
vi.mock("../src/lib/eod", async (original) => ({
  ...(await original<typeof import("../src/lib/eod")>()),
  auditPack,
  rebuildAuditPack,
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ user: "Night Auditor", roles: ["Finance"] }) }))

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const INCLUSIVE_DISCLOSURE =
  "Rates include estimated VAT (18%). Final tax breakdown is issued on the accounting tax invoice at settlement."
const EXCLUSIVE_DISCLOSURE =
  "Estimated VAT (18%) is calculated on the accounting tax invoice at settlement."
const CONDUIT_TOOLTIP = "Local Hotel Tax — statutory pass-through outside the VAT base"
const CONDUIT_FOOTNOTE =
  "Local Hotel Tax (Room levy) is a non-VATable statutory pass-through excluded from the VAT base."
const UNRESOLVED_CALLOUT =
  "Tax breakdown could not be determined for all PMS charges; Net and VAT are withheld."
const LEGACY_BANNER_MSG =
  "This audit pack was saved before authoritative tax breakdown was enabled. Rebuild the audit pack to calculate historical VAT and room levy without changing posted accounting entries."

const MIXED_TANKHILL_PACK = {
  version: 3,
  revision: 2,
  currency: "UGX",
  property_name: "Tankhill Inn By SEB",
  business_date: "2026-12-18",
  revenue_basis: { mode: "bridge_inclusive", label: "net_of_vat", vat_rate: 18 },
  tax_determination: {
    version: 2,
    as_of_date: "2026-12-18",
    status: "mixed",
    mode: "bridge_inclusive",
    property_template: "VAT 18% Inclusive - THI",
    property_tax_label: "VAT",
    property_tax_rate: 18,
    inclusive: 1,
    room_levy_taxable: 0,
    room_levy_label: "Local Hotel Tax",
    posted_gross: 255892,
    estimated_gross: 578333,
    unresolved_gross: 0,
    unresolved_count: 0,
    error_codes: [],
    disclosure_text: INCLUSIVE_DISCLOSURE,
  },
  pms_sales_by_type: [
    {
      type: "incidental",
      tax_status: "estimated",
      net: 32203,
      vat: 5797,
      levy: 0,
      discount: 0,
      adjustment: 0,
      gross: 38000,
      posted_net: 0,
      posted_vat: 0,
      estimated_net: 32203,
      estimated_vat: 5797,
      unresolved_count: 0,
      unresolved_gross: 0,
      folios: [
        {
          folio: "FOLIO-2026-02896",
          room: "104",
          guest_name: "Amina K.",
          customer: "Walk-In Guest",
          tax_status: "estimated",
          source: "erp_tax_rule",
          erp_document_type: null,
          erp_document: null,
          tax_template: "VAT 18% Inclusive - THI",
          effective_rates: [18],
          net: 32203,
          vat: 5797,
          levy: 0,
          gross: 38000,
          error_code: null,
          error_message: null,
        },
      ],
    },
    {
      type: "room",
      tax_status: "mixed",
      net: 673072,
      vat: 121153,
      levy: 2000,
      discount: 0,
      adjustment: 0,
      gross: 796225,
      posted_net: 216858,
      posted_vat: 39034,
      estimated_net: 456214,
      estimated_vat: 82119,
      unresolved_count: 0,
      unresolved_gross: 0,
      folios_truncated: true,
      folios_total_count: 215,
      folios: [
        {
          folio: "FOLIO-2026-02896",
          room: "104",
          guest_name: "Amina K.",
          customer: "SEB Corporate",
          tax_status: "posted",
          source: "sales_invoice",
          erp_document_type: "Sales Invoice",
          erp_document: "ACC-SINV-2026-00075",
          tax_template: "VAT 18% Inclusive - THI",
          effective_rates: [18],
          net: 216858,
          vat: 39034,
          levy: 0,
          gross: 255892,
          error_code: null,
          error_message: null,
        },
        {
          folio: "FOLIO-2026-02960",
          room: "107",
          guest_name: "Murungi Shallot",
          customer: "Walk-In Guest",
          tax_status: "estimated",
          source: "erp_tax_rule",
          erp_document_type: null,
          erp_document: null,
          tax_template: "VAT 18% Inclusive - THI",
          effective_rates: [18],
          net: 210169,
          vat: 37831,
          levy: 2000,
          gross: 250000,
          error_code: null,
          error_message: null,
        },
      ],
    },
  ],
  audit_report: {
    periods: [
      {
        label: "Today",
        taxes: {
          status: "mixed",
          vat_pms: 126950,
          vat_pms_posted: 39034,
          vat_pms_estimated: 87916,
          vat_pms_unresolved_gross: 0,
          vat_pos: [{ account: "VAT Output - THI", amount: 24300 }],
          vat_pos_total: 24300,
          vat_total: 151250,
          levy: 2000,
          levy_label: "Local Hotel Tax",
          levy_taxable: 0,
        },
      },
      {
        label: "MTD",
        taxes: {
          status: "unresolved",
          vat_pms: null,
          vat_pms_posted: 500000,
          vat_pms_estimated: 120000,
          vat_pms_unresolved_gross: 250000,
          vat_pos: [{ account: "VAT Output - THI", amount: 80000 }],
          vat_pos_total: 80000,
          vat_total: null,
          levy: 12000,
          levy_label: "Local Hotel Tax",
          levy_taxable: 0,
        },
      },
      {
        label: "YTD",
        taxes: {
          status: "posted",
          vat_pms: 4200000,
          vat_pms_posted: 4200000,
          vat_pms_estimated: 0,
          vat_pms_unresolved_gross: 0,
          vat_pos: [{ account: "VAT Output - THI", amount: 900000 }],
          vat_pos_total: 900000,
          vat_total: 5100000,
          levy: 140000,
          levy_label: "Local Hotel Tax",
          levy_taxable: 0,
        },
      },
    ],
  },
}

const LEGACY_TANKHILL_2026_12_18_PACK = {
  version: 3,
  revision: 1,
  currency: "UGX",
  property_name: "Tankhill Inn By SEB",
  business_date: "2026-12-18",
  erp_tax_managed: true,
  gl_control_tieout: { status: "Balanced", in_balance: true, total_variance: 0 },
  pms_sales_by_type: [
    { type: "incidental", net: 38000, vat: 0, levy: 0, discount: 0, adjustment: 0, gross: 38000 },
    { type: "room", net: 794225, vat: 0, levy: 2000, discount: 0, adjustment: 0, gross: 796225 },
  ],
}

describe("PR 3 PmsSalesByTypeTable rendering, drill-down, fail-closed, legacy banner & Taxes & levies", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
    auditPack.mockReset()
    rebuildAuditPack.mockReset()
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("renders Tankhill AUDIT-2026-12-18 mixed pack with status pill, Totals tfoot, Posted/Estimated sub-line, disclosure & LHT conduit tooltip/footnote", () => {
    const html = renderToStaticMarkup(
      <StructuredPack p={MIXED_TANKHILL_PACK} printedBy="Night Auditor" selected={0} />,
    )
    const doc = new DOMParser().parseFromString(html, "text/html")
    const heading = [...doc.querySelectorAll("h4")].find((el) => el.textContent?.includes("PMS sales by type"))
    expect(heading).toBeTruthy()
    const block = heading!.closest(".audit-block")!
    expect(block.textContent).toContain("Posted + Estimated")
    expect(block.textContent).toContain("673,072")
    expect(block.textContent).toContain("121,153")
    expect(block.textContent).toContain("2,000")
    expect(block.textContent).toContain("796,225")

    const tfoot = block.querySelector("tfoot")
    expect(tfoot).toBeTruthy()
    expect(tfoot!.textContent).toContain("Total")
    expect(tfoot!.textContent).toContain("705,275")
    expect(tfoot!.textContent).toContain("126,950")
    expect(tfoot!.textContent).toContain("834,225")
    // Posted vs Estimated sub-line inside tfoot
    expect(tfoot!.textContent).toContain("216,858")
    expect(tfoot!.textContent).toContain("39,034")
    expect(tfoot!.textContent).toContain("488,417")
    expect(tfoot!.textContent).toContain("87,916")

    // Aligned disclosure + Local Hotel Tax conduit tooltip & footnote
    expect(block.textContent).toContain(INCLUSIVE_DISCLOSURE)
    expect(block.textContent).toContain(CONDUIT_FOOTNOTE)
    expect(block.querySelector(`[title="${CONDUIT_TOOLTIP}"]`)).toBeTruthy()
    expect(block.textContent).not.toMatch(/\b(Frappe|ERPNext|Kamra)\b/i)
  })

  it("expands and collapses interactive folio drill-down with Sales Invoice link, Tax Rule, truncation notice, and print:hidden", async () => {
    await act(async () => {
      root.render(
        <PmsSalesByTypeTable
          rows={MIXED_TANKHILL_PACK.pms_sales_by_type}
          taxDetermination={MIXED_TANKHILL_PACK.tax_determination}
          currency="UGX"
        />,
      )
    })

    const roomToggle = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Room"))
    expect(roomToggle).toBeTruthy()
    expect(roomToggle!.getAttribute("aria-expanded")).toBe("false")
    expect(host.textContent).not.toContain("ACC-SINV-2026-00075")

    await act(async () => {
      roomToggle!.click()
    })
    expect(roomToggle!.getAttribute("aria-expanded")).toBe("true")
    const drillRow = host.querySelector("tr.print\\:hidden")
    expect(drillRow).toBeTruthy()
    const invLink = drillRow!.querySelector('a[href="/app/sales-invoice/ACC-SINV-2026-00075"]')
    expect(invLink).toBeTruthy()
    expect(invLink!.textContent).toContain("ACC-SINV-2026-00075")
    expect(drillRow!.textContent).toContain("FOLIO-2026-02960")
    expect(drillRow!.textContent).toContain("VAT 18% Inclusive - THI")
    expect(drillRow!.textContent).toContain("Showing first 2 of 215 folios.")

    await act(async () => {
      roomToggle!.click()
    })
    expect(roomToggle!.getAttribute("aria-expanded")).toBe("false")
    expect(host.textContent).not.toContain("ACC-SINV-2026-00075")
  })

  it("fails closed on unresolved tax rows: shows Tax Unresolved pill, em-dash (never 0) in Net/VAT & Totals, error callout & HSP-NA-TAX-002 drill-down", async () => {
    const unresolvedRows = [
      {
        type: "room",
        tax_status: "unresolved",
        net: null,
        vat: null,
        levy: 0,
        discount: 0,
        adjustment: 0,
        gross: 250000,
        unresolved_count: 1,
        unresolved_gross: 250000,
        folios: [
          {
            folio: "FOLIO-2026-02999",
            room: "109",
            guest_name: "Corporate Guest",
            customer: "Missing Tax Rule Ltd",
            tax_status: "unresolved",
            source: "tax_rule_missing",
            erp_document_type: null,
            erp_document: null,
            tax_template: null,
            effective_rates: [],
            net: null,
            vat: null,
            levy: 0,
            gross: 250000,
            error_code: "HSP-NA-TAX-002",
            error_message: "No Tax Rule matched payer.",
          },
        ],
      },
    ]
    const unresolvedMeta = {
      version: 2,
      status: "unresolved",
      mode: "bridge_inclusive",
      unresolved_count: 1,
      unresolved_gross: 250000,
      error_codes: ["HSP-NA-TAX-002"],
    }

    await act(async () => {
      root.render(
        <PmsSalesByTypeTable rows={unresolvedRows} taxDetermination={unresolvedMeta} currency="UGX" />,
      )
    })

    expect(host.textContent).toContain("Tax Unresolved")
    const alert = host.querySelector('[role="alert"]')
    expect(alert).toBeTruthy()
    expect(alert!.textContent).toContain(UNRESOLVED_CALLOUT)
    expect(alert!.textContent).toContain("HSP-NA-TAX-002")

    // Main row Net and VAT cells must be "—" (never "0"), Gross remains exact "250,000"
    const bodyCells = [...host.querySelectorAll("tbody tr:first-child td")].map((td) => td.textContent?.trim())
    expect(bodyCells[1]).toBe("—")
    expect(bodyCells[2]).toBe("—")
    expect(bodyCells.at(-1)).toBe("250,000")

    // Totals row Net and VAT cells must also be "—"
    const footCells = [...host.querySelectorAll("tfoot tr:first-child td")].map((td) => td.textContent?.trim())
    expect(footCells[1]).toBe("—")
    expect(footCells[2]).toBe("—")
    expect(footCells.at(-1)).toBe("250,000")

    // Expand drill-down to inspect HSP-NA-TAX-002
    const toggle = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Room"))!
    await act(async () => toggle.click())
    expect(host.textContent).toContain("FOLIO-2026-02999")
    expect(host.textContent).toContain("HSP-NA-TAX-002")
  })

  it("renders exclusive-tax disclosure footer when inclusive is 0 and no prebuilt disclosure_text is set", () => {
    const html = renderToStaticMarkup(
      <PmsSalesByTypeTable
        rows={[{ type: "room", tax_status: "estimated", net: 100000, vat: 18000, levy: 0, gross: 118000 }]}
        taxDetermination={{
          version: 2,
          status: "estimated",
          mode: "bridge_exclusive",
          property_tax_rate: 18,
          inclusive: 0,
          room_levy_taxable: 0,
        }}
        currency="UGX"
      />,
    )
    expect(html).toContain("Estimated (Tax Rule)")
    expect(html).toContain(EXCLUSIVE_DISCLOSURE)
  })

  it("detects legacy frozen bridged AUDIT-2026-12-18 snapshot without mutating figures and gates Rebuild audit pack on can_rebuild", async () => {
    expect(isLegacyUnrebuiltTaxPack(LEGACY_TANKHILL_2026_12_18_PACK)).toBe(true)
    expect(isLegacyUnrebuiltTaxPack(MIXED_TANKHILL_PACK)).toBe(false)
    expect(
      isLegacyUnrebuiltTaxPack({
        version: 3,
        currency: "UGX",
        pms_sales_by_type: [{ type: "room", net: 100000, vat: 0, levy: 0, gross: 100000 }],
      }),
    ).toBe(false)

    // Authorized user (can_rebuild: true) sees amber Legacy snapshot banner + Rebuild audit pack trigger
    auditPack.mockResolvedValue({
      audit: "AUDIT-2026-12-18-Tankhill Inn By SEB",
      run: { status: "Completed" },
      has_pack: true,
      can_rebuild: true,
      pack: LEGACY_TANKHILL_2026_12_18_PACK,
    })
    rebuildAuditPack.mockResolvedValue({
      audit: "AUDIT-2026-12-18-Tankhill Inn By SEB",
      run: { status: "Completed" },
      has_pack: true,
      can_rebuild: true,
      pack: MIXED_TANKHILL_PACK,
    })
    vi.spyOn(window, "prompt").mockReturnValue("Backfill historical VAT breakdown")

    await act(async () => {
      root.render(
        <MemoryRouter>
          <AuditPackView audit="AUDIT-2026-12-18-Tankhill Inn By SEB" />
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Legacy snapshot")
    expect(host.textContent).toContain(LEGACY_BANNER_MSG)
    // Stored figures MUST remain untouched client-side before rebuild
    expect(host.textContent).toContain("794,225")
    const rebuildBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Rebuild audit pack"))
    expect(rebuildBtn).toBeTruthy()
    await act(async () => {
      rebuildBtn!.click()
    })
    expect(rebuildAuditPack).toHaveBeenCalledWith(
      "AUDIT-2026-12-18-Tankhill Inn By SEB",
      "Backfill historical VAT breakdown",
    )
    expect(host.textContent).toContain("673,072")
    expect(host.textContent).toContain("121,153")
    expect(host.textContent).not.toContain("Legacy snapshot")

    // Unauthorized user (can_rebuild: false) sees Legacy snapshot notice but NO Rebuild audit pack button
    auditPack.mockResolvedValue({
      audit: "AUDIT-2026-12-18-Tankhill Inn By SEB",
      run: { status: "Completed" },
      has_pack: true,
      can_rebuild: false,
      pack: LEGACY_TANKHILL_2026_12_18_PACK,
    })
    await act(async () => {
      root.render(
        <MemoryRouter key="no-rebuild">
          <AuditPackView audit="AUDIT-2026-12-18-Tankhill Inn By SEB" />
        </MemoryRouter>,
      )
    })
    expect(host.textContent).toContain("Legacy snapshot")
    const hiddenBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Rebuild audit pack"))
    expect(hiddenBtn).toBeUndefined()
  })

  it("renders standalone packs cleanly with no bridge status pills or legacy banner", () => {
    const html = renderToStaticMarkup(
      <StructuredPack
        p={{
          version: 3,
          currency: "USD",
          property_name: "Standalone Lodge",
          business_date: "2026-12-18",
          revenue_basis: { mode: "standalone", label: "as_posted", vat_rate: null },
          tax_determination: { version: 2, status: "standalone", mode: "standalone" },
          pms_sales_by_type: [
            { type: "room", tax_status: "standalone", net: 500, vat: 50, levy: 10, discount: 0, adjustment: 0, gross: 560 },
          ],
        }}
        printedBy="Night Auditor"
        selected={0}
      />,
    )
    expect(html).toContain("PMS sales by type")
    expect(html).toContain("500.00")
    expect(html).toContain("50.00")
    expect(html).toContain("560.00")
    expect(html).not.toContain("Posted + Estimated")
    expect(html).not.toContain("Estimated (Tax Rule)")
    expect(html).not.toContain("Tax Unresolved")
    expect(html).not.toContain("Legacy snapshot")
  })

  it("renders upgraded Manager's Report Taxes & levies rows including Posted/Estimated split, Total Property VAT, Local Hotel Tax, and em-dash for unresolved nulls", () => {
    const html = renderToStaticMarkup(
      <StructuredPack p={MIXED_TANKHILL_PACK} printedBy="Night Auditor" selected={2} />,
    )
    const doc = new DOMParser().parseFromString(html, "text/html")
    const heading = [...doc.querySelectorAll("h4")].find((el) => el.textContent === "Taxes & levies")
    expect(heading).toBeTruthy()
    const block = heading!.closest(".audit-block")!
    const rows = new Map(
      [...block.querySelectorAll("tbody tr")].map((tr) => [
        tr.querySelector("th")?.textContent?.trim() ?? "",
        [...tr.querySelectorAll("td")].map((td) => td.textContent?.trim()),
      ]),
    )
    expect(rows.get("PMS VAT — Posted")).toEqual(["39,034", "500,000", "4,200,000"])
    expect(rows.get("PMS VAT — Estimated")).toEqual(["87,916", "120,000", "0"])
    expect(rows.get("PMS VAT")).toEqual(["126,950", "—", "4,200,000"])
    expect(rows.get("POS VAT")).toEqual(["24,300", "80,000", "900,000"])
    expect(rows.get("Total Property VAT")).toEqual(["151,250", "—", "5,100,000"])
    expect(rows.get("Local Hotel Tax (Room levy)")).toEqual(["2,000", "12,000", "140,000"])
  })

  it("exports null unresolved Net and VAT as empty CSV cells (never '0')", () => {
    const { header, rows } = buildPmsSalesCsvRows([
      {
        type: "room",
        tax_status: "unresolved",
        net: null,
        vat: null,
        levy: 2000,
        discount: null,
        adjustment: 0,
        gross: 250000,
      },
    ])
    const csv = toCsv(header, rows)
    const lines = csv.split("\r\n")
    expect(lines).toHaveLength(2)
    // Room, <empty net>, <empty vat>, 2000, <empty discount>, 0, 250000
    expect(lines[1]).toBe("Room,,,2000,,0,250000")
  })

  it("wires Export CSV button in PmsSalesByTypeTable, guards null levy/legacy rows, avoids mislabeling non-LHT levy_label, and preserves em-dash in Manager's Report PMS sales", async () => {
    // 1. isLegacyUnrebuiltTaxPack rejects partial-null pre-v2 rows
    expect(
      isLegacyUnrebuiltTaxPack({
        ...LEGACY_TANKHILL_2026_12_18_PACK,
        pms_sales_by_type: [
          { type: "room", net: 100000, vat: null, levy: 0, gross: 100000 },
        ],
      }),
    ).toBe(false)

    // 2. Export CSV button is rendered in PmsSalesByTypeTable (print:hidden) and explicit levy: null renders "—" (not "0")
    await act(async () => {
      root.render(
        <PmsSalesByTypeTable
          rows={[{ type: "room", tax_status: "estimated", net: 100000, vat: 18000, levy: null, gross: 118000 }]}
          taxDetermination={{ version: 2, status: "estimated", room_levy_taxable: 0 }}
          currency="UGX"
          exportName="pms-sales-by-type-2026-12-18"
        />,
      )
    })
    const exportBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Export CSV"))
    expect(exportBtn).toBeTruthy()
    expect(exportBtn!.className).toContain("print:hidden")
    const levyCell = [...host.querySelectorAll("tbody tr:first-child td")][3]?.textContent?.trim()
    const footLevyCell = [...host.querySelectorAll("tfoot tr:first-child td")][3]?.textContent?.trim()
    expect(levyCell).toBe("—")
    expect(footLevyCell).toBe("—")

    // 3. Manager's Report: custom levy_label ("City Tax") is not mislabeled as Local Hotel Tax,
    //    differing levy_label across periods stays in a single row, and unresolved PMS sales keeps "—" rows
    const mgrHtml = renderToStaticMarkup(
      <StructuredPack
        p={{
          version: 3,
          currency: "USD",
          property_name: "City Hotel",
          business_date: "2026-12-18",
          audit_report: {
            periods: [
              {
                label: "Today",
                pms_sales_by_type: [
                  { type: "room", tax_status: "unresolved", net: null, vat: null, levy: 0, gross: 100 },
                ],
                taxes: {
                  status: "unresolved",
                  vat_pms: null,
                  vat_pms_posted: 0,
                  vat_pms_estimated: 0,
                  vat_pos_total: 0,
                  vat_total: null,
                  levy: 5,
                  levy_label: "City Tax",
                },
              },
              {
                label: "MTD",
                pms_sales_by_type: [
                  { type: "room", tax_status: "unresolved", net: null, vat: null, levy: 0, gross: 200 },
                ],
                taxes: {
                  status: "unresolved",
                  vat_pms: null,
                  vat_pms_posted: 0,
                  vat_pms_estimated: 0,
                  vat_pos_total: 0,
                  vat_total: null,
                  levy: 10,
                  levy_label: "Room levy",
                },
              },
            ],
          },
        }}
        printedBy="Night Auditor"
        selected={2}
      />,
    )
    const doc = new DOMParser().parseFromString(mgrHtml, "text/html")
    const taxHeading = [...doc.querySelectorAll("h4")].find((el) => el.textContent === "Taxes & levies")!
    const taxBlock = taxHeading.closest(".audit-block")!
    expect(taxBlock.textContent).not.toContain("Local Hotel Tax (Room levy)")
    const levyRows = [...taxBlock.querySelectorAll("tbody tr")].filter((tr) =>
      tr.querySelector("th")?.textContent?.includes("Room levy"),
    )
    expect(levyRows).toHaveLength(1)
    expect([...levyRows[0].querySelectorAll("td")].map((td) => td.textContent?.trim())).toEqual(["5.00", "10.00", "—"])

    const pmsHeading = [...doc.querySelectorAll("h4")].find((el) => el.textContent === "PMS sales by type")!
    const pmsBlock = pmsHeading.closest(".audit-block")!
    const pmsRows = new Map(
      [...pmsBlock.querySelectorAll("tbody tr")].map((tr) => [
        tr.querySelector("th")?.textContent?.trim() ?? "",
        [...tr.querySelectorAll("td")].map((td) => td.textContent?.trim()),
      ]),
    )
    expect(pmsRows.get("Room · Net")).toEqual(["—", "—", "—"])
    expect(pmsRows.get("Room · VAT")).toEqual(["—", "—", "—"])
  })
})

describe("PR 3 8-language i18n coverage without vendor leaks", () => {
  const REQUIRED_KEYS = [
    "Posted",
    "Estimated",
    "Estimated (Tax Rule)",
    "Posted + Estimated",
    "Tax Unresolved",
    "Legacy snapshot",
    "Rebuild audit pack",
    "Credit note",
    "PMS VAT — Posted",
    "PMS VAT — Estimated",
    "Total Property VAT",
    "Local Hotel Tax (Room levy)",
    CONDUIT_TOOLTIP,
    CONDUIT_FOOTNOTE,
    "Rates include estimated VAT ({rate}%). Final tax breakdown is issued on the accounting tax invoice at settlement.",
    "Estimated VAT ({rate}%) is calculated on the accounting tax invoice at settlement.",
    UNRESOLVED_CALLOUT,
    LEGACY_BANNER_MSG,
    "Posted: Net {postedNet} · VAT {postedVat} | Estimated (open folios): Net {estNet} · VAT {estVat}",
    "Showing first {shown} of {total} folios.",
    "Payer",
    "Basis",
    "Folio",
    "Room levy",
    "Discounts (memo)",
    "Adjustments (memo)",
  ]
  const LOCALES: Record<string, Record<string, string>> = {
    ar,
    de,
    es,
    fil,
    fr,
    id,
    pt,
    "zh-CN": zhCN,
  }
  const VENDOR_RE = /(?<![a-z0-9])(?:kamra|frappe|erpnext|ury|tridz|buildsuite)(?![a-z0-9])/i

  it("translates every new PR 3 key across all 8 shipped locale JSONs and catalog.csv without vendor leaks", () => {
    const catalogPath = path.resolve(__dirname, "../src/i18n/catalog.csv")
    const catalogLines = fs.readFileSync(catalogPath, "utf8").split(/\r?\n/)
    const catalogKeys = new Set(
      catalogLines.slice(1).map((line) => {
        if (!line) return ""
        if (line.startsWith('"')) {
          const end = line.indexOf('",')
          return end > 0 ? line.slice(1, end).replaceAll('""', '"') : line
        }
        return line.split(",", 1)[0]
      }),
    )
    for (const key of REQUIRED_KEYS) {
      expect(catalogKeys.has(key), `catalog.csv missing ${key}`).toBe(true)
      for (const [lang, dict] of Object.entries(LOCALES)) {
        const value = dict[key]
        expect(value, `${lang}.json missing translation for ${key}`).toBeTruthy()
        expect(VENDOR_RE.test(value), `${lang}.json vendor leak in ${key}: ${value}`).toBe(false)
      }
    }
  })
})
