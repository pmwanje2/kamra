// @vitest-environment jsdom
/**
 * RED -> GREEN frontend tests for Kamra PR K-FIGURES-1:
 * - AuditPack Occupancy tile shows "Rooms sold / available" using available_rooms ?? total_rooms
 * - StructuredPack Checked-out folios §7.4 column order, details row (base + adjustment),
 *   Tankhill FOLIO-2026-02556 & FOLIO-2026-02785 figures, and outlet-transfer VAT footnote
 * - Net of VAT badge (label="net_of_vat") and warning (label="gross_incl_tax") on
 *   Dashboard, Manager's Report, and Audit Pack (omitted on standalone "as_posted")
 * - FolioView printed invoice outlet-transfers disclosure when outlet_transfers_vat_included
 * - 8-language i18n coverage across catalog.csv and all 8 locale JSONs
 */
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { PackMoney, REPORTS, StructuredPack } from "../src/screens/AuditPack"
import { Overview } from "../src/screens/Dashboard"
import Reports from "../src/screens/Reports"
import FolioView from "../src/screens/FolioView"
import fixture from "../src/test/fixtures/periodPayload.v1.json"
import ar from "../src/i18n/locales/ar.json"
import de from "../src/i18n/locales/de.json"
import es from "../src/i18n/locales/es.json"
import fil from "../src/i18n/locales/fil.json"
import fr from "../src/i18n/locales/fr.json"
import id from "../src/i18n/locales/id.json"
import pt from "../src/i18n/locales/pt.json"
import zhCN from "../src/i18n/locales/zh-CN.json"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))
vi.mock("../src/lib/api", async (original) => ({
  ...(await original<typeof import("../src/lib/api")>()),
  call: (method: string, params?: unknown) => rpc(method, params),
  reverseUnusedNights: () => Promise.resolve(null),
  getCurrentProperty: () => "Tankhill Inn By SEB",
  newIdempotencyKey: () => "key-kf1",
}))
vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({ status: "authed", roles: ["Finance"] }),
}))

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FOOTNOTE =
  "Outlet transfers include VAT charged on the outlet's tax invoice; that VAT is reported in POS & Outlets."
const UNDETERMINED_WARNING =
  "Revenue is shown including tax because the ERP tax basis could not be read."
const PRINTED_TRANSFER_LABEL =
  "Outlet transfers (VAT included per outlet tax invoice)"

function renderOccupancy(pack: Record<string, unknown>) {
  const Body = REPORTS.find((r) => r.key === "occupancy")!.Body
  const currency = typeof pack.currency === "string" ? pack.currency : undefined
  const symbol = typeof pack.currency_symbol === "string" ? pack.currency_symbol : undefined
  return renderToStaticMarkup(
    <PackMoney.Provider value={{ currency, symbol }}>
      <Body p={pack} />
    </PackMoney.Provider>,
  )
}

describe("K-FIGURES-1 AuditPack rooms sold / available", () => {
  it("renders Rooms sold / available using available_rooms when present", () => {
    const html = renderOccupancy({
      version: 3,
      currency: "UGX",
      currency_symbol: "UGX ",
      business_date: "2026-12-10",
      statistics: {
        occupancy_pct: 66.7,
        rooms_sold: 8,
        available_rooms: 12,
        total_rooms: 15,
        adr: 250000,
        revpar: 166667,
      },
    })
    const doc = new DOMParser().parseFromString(html, "text/html")
    expect(doc.body.textContent).toContain("Rooms sold / available")
    expect(doc.body.textContent).toContain("8 / 12")
    expect(doc.body.textContent).not.toContain("8 / 15")
  })

  it("falls back to total_rooms for historical packs without available_rooms", () => {
    const html = renderOccupancy({
      version: 2,
      currency: "UGX",
      currency_symbol: "UGX ",
      business_date: "2026-12-01",
      statistics: {
        occupancy_pct: 53.3,
        rooms_sold: 8,
        total_rooms: 15,
        adr: 250000,
        revpar: 133333,
      },
    })
    const doc = new DOMParser().parseFromString(html, "text/html")
    expect(doc.body.textContent).toContain("Rooms sold / available")
    expect(doc.body.textContent).toContain("8 / 15")
  })
})

describe("K-FIGURES-1 StructuredPack Checked-out folios columns, details row & footnote", () => {
  const tankhillRows = [
    {
      name: "FOLIO-2026-02556",
      reservation: "RES-2026-01412",
      invoice_number: "ACC-SINV-2026-00045",
      room: "107",
      guest_name: "David Okello Kaggwa",
      arrival: "2026-12-08",
      departure: "2026-12-10",
      nights: 2,
      stay_type: "overnight",
      room_revenue: 1694915,
      room_revenue_base: 1694915,
      adjustment: 0,
      discount: 0,
      extras: 0,
      levy: 0,
      tax: 305085,
      outlet_transfers: 165000,
      tips: 0,
      opening: 0,
      other: 0,
      total_charged: 2165000,
      payment: 2165000,
      balance: 0,
      identity_variance: 0,
    },
    {
      name: "FOLIO-2026-02785",
      reservation: "RES-2026-01418",
      invoice_number: "ACC-SINV-2026-00047",
      room: "108",
      guest_name: "Grace Nampomba",
      arrival: "2026-12-10",
      departure: "2026-12-10",
      nights: 0,
      stay_type: "day_use",
      room_revenue: 211864,
      room_revenue_base: 220000,
      adjustment: -8136,
      discount: 0,
      extras: 0,
      levy: 0,
      tax: 38136,
      outlet_transfers: 0,
      tips: 0,
      opening: 0,
      other: 0,
      total_charged: 250000,
      payment: 250000,
      balance: 0,
      identity_variance: 0,
    },
  ]

  it("orders Checked-out folios columns left-to-right per §7.4, puts base/adjustment in details row, and prints the VAT footnote", () => {
    const html = renderToStaticMarkup(
      <StructuredPack
        p={{
          version: 3,
          currency: "UGX",
          business_date: "2026-12-10",
          revenue_basis: { mode: "bridge_inclusive", label: "net_of_vat", vat_rate: 18 },
          checked_out_settlements: tankhillRows,
          pms_sales_by_type: [
            { type: "room", net: 1906779, vat: 343221, levy: 0, discount: 0, adjustment: 0, gross: 2250000 },
            { type: "allowance", net: -25424, vat: -4576, levy: 0, discount: -25424, adjustment: 0, gross: -30000 },
          ],
        }}
        printedBy="Night Auditor"
        renderGL={() => null}
      />,
    )
    const doc = new DOMParser().parseFromString(html, "text/html")
    const heading = [...doc.querySelectorAll("h4")].find((el) => el.textContent === "Checked-out folios")
    expect(heading).toBeTruthy()
    const block = heading!.closest(".audit-block")!
    const headers = [...block.querySelectorAll("thead th")].map((th) => th.textContent)
    expect(headers).toEqual([
      "Name",
      "Reservation",
      "Invoice number",
      "Room",
      "Guest name",
      "Arrival",
      "Departure",
      "Nights",
      "Room revenue",
      "Discount",
      "Extras",
      "Levy",
      "Tax",
      "Outlet transfers",
      "Tips",
      "Total charged",
      "Payment",
      "Balance",
    ])
    // room_revenue_base and adjustment moved out of main headers into a details row
    expect(headers).not.toContain("Base room revenue")
    expect(headers).not.toContain("Adjustment")
    expect(block.textContent).toContain("Base room revenue")
    expect(block.textContent).toContain("Adjustment")
    expect(block.textContent).toContain("1,694,915")
    expect(block.textContent).toContain("305,085")
    expect(block.textContent).toContain("165,000")
    expect(block.textContent).toContain("2,165,000")
    expect(block.textContent).toContain("211,864")
    expect(block.textContent).toContain("38,136")
    expect(block.textContent).toContain("250,000")
    expect(block.textContent).toContain(FOOTNOTE)
    expect(doc.body.textContent).toContain("Net of VAT")
    expect(doc.body.textContent).toContain("Allowance")
  })

  it("shows Unreconciled difference when a checked-out folio carries KMR-COF-001 variance", () => {
    const html = renderToStaticMarkup(
      <StructuredPack
        p={{
          version: 3,
          currency: "UGX",
          business_date: "2026-12-10",
          checked_out_settlements: [
            { ...tankhillRows[0], total_charged: 2165500, identity_variance: 500, warning: "KMR-COF-001" },
          ],
        }}
        printedBy="Night Auditor"
        renderGL={() => null}
      />,
    )
    const doc = new DOMParser().parseFromString(html, "text/html")
    const heading = [...doc.querySelectorAll("h4")].find((el) => el.textContent === "Checked-out folios")!
    const block = heading.closest(".audit-block")!
    expect(block.textContent).toContain("Unreconciled difference")
    expect(block.textContent).toContain("500")
  })

  it("shows the gross_incl_tax warning on StructuredPack when revenue basis is undetermined", () => {
    const html = renderToStaticMarkup(
      <StructuredPack
        p={{
          version: 3,
          currency: "UGX",
          business_date: "2026-12-10",
          revenue_basis: { mode: "bridge_undetermined", label: "gross_incl_tax", vat_rate: null },
          checked_out_settlements: tankhillRows,
        }}
        printedBy="Night Auditor"
        renderGL={() => null}
      />,
    )
    expect(html).toContain(UNDETERMINED_WARNING)
    expect(html).not.toContain("Net of VAT")
  })

  it("renders interactive Occupancy Checked-out settlement summary with levy, outlet_transfers, tips, total_charged, KMR-COF-001 badge, and VAT footnote", () => {
    const html = renderOccupancy({
      version: 3,
      currency: "UGX",
      currency_symbol: "UGX ",
      business_date: "2026-12-10",
      statistics: {
        occupancy_pct: 66.7,
        rooms_sold: 2,
        available_rooms: 3,
        total_rooms: 3,
        adr: 250000,
        revpar: 166667,
      },
      checked_out_settlements: tankhillRows,
    })
    const doc = new DOMParser().parseFromString(html, "text/html")
    const heading = [...doc.querySelectorAll("h4")].find((el) => el.textContent === "Checked-out settlement summary")
    expect(heading).toBeTruthy()
    const tableWrap = heading!.nextElementSibling!
    const headers = [...tableWrap.querySelectorAll("thead th")].map((th) => th.textContent)
    expect(headers).toContain("Levy")
    expect(headers).toContain("Outlet transfers")
    expect(headers).toContain("Tips")
    expect(headers).toContain("Total charged")
    expect(tableWrap.textContent).toContain("1,694,915")
    expect(tableWrap.textContent).toContain("165,000")
    expect(tableWrap.textContent).toContain("305,085")
    expect(tableWrap.textContent).toContain("2,165,000")
    expect(doc.body.textContent).toContain(FOOTNOTE)

    // Variance row surfaces Unreconciled difference + KMR-COF-001 warning badge
    const warnHtml = renderOccupancy({
      version: 3,
      currency: "UGX",
      currency_symbol: "UGX ",
      business_date: "2026-12-10",
      statistics: { occupancy_pct: 50, rooms_sold: 1, available_rooms: 2, total_rooms: 2, adr: 250000, revpar: 125000 },
      checked_out_settlements: [
        { ...tankhillRows[0], total_charged: 2165500, identity_variance: 500, warning: "KMR-COF-001" },
      ],
    })
    const warnDoc = new DOMParser().parseFromString(warnHtml, "text/html")
    const warnHeading = [...warnDoc.querySelectorAll("h4")].find(
      (el) => el.textContent === "Checked-out settlement summary",
    )!
    const warnTableWrap = warnHeading.nextElementSibling!
    const warnHeaders = [...warnTableWrap.querySelectorAll("thead th")].map((th) => th.textContent)
    expect(warnHeaders).toContain("Unreconciled difference")
    expect(warnTableWrap.textContent).toContain("500")
    expect(warnTableWrap.textContent).toContain("KMR-COF-001")
  })
})

describe("K-FIGURES-1 Net of VAT badge & warning on Dashboard and Manager's Report", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
    rpc.mockReset()
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
  })

  it("shows Net of VAT badge on Dashboard Overview when label is net_of_vat, warning on gross_incl_tax, and neither on as_posted", () => {
    const netHtml = renderToStaticMarkup(
      <Overview
        id="day"
        data={{
          currency: "UGX",
          periods: {
            day: {
              ...fixture,
              id: "day",
              revenue_basis: { mode: "bridge_inclusive", label: "net_of_vat", vat_rate: 18 },
            } as typeof fixture & { revenue_basis: { mode: string; label: string; vat_rate: number | null } },
          },
        }}
      />,
    )
    expect(netHtml).toContain("Net of VAT")
    expect(netHtml).not.toContain(UNDETERMINED_WARNING)

    const warnHtml = renderToStaticMarkup(
      <Overview
        id="day"
        data={{
          currency: "UGX",
          periods: {
            day: {
              ...fixture,
              id: "day",
              revenue_basis: { mode: "bridge_undetermined", label: "gross_incl_tax", vat_rate: null },
            } as typeof fixture & { revenue_basis: { mode: string; label: string; vat_rate: number | null } },
          },
        }}
      />,
    )
    expect(warnHtml).toContain(UNDETERMINED_WARNING)
    expect(warnHtml).not.toContain("Net of VAT")

    const standaloneHtml = renderToStaticMarkup(
      <Overview
        id="day"
        data={{
          currency: "UGX",
          periods: {
            day: {
              ...fixture,
              id: "day",
              revenue_basis: { mode: "standalone", label: "as_posted", vat_rate: null },
            } as typeof fixture & { revenue_basis: { mode: string; label: string; vat_rate: number | null } },
          },
        }}
      />,
    )
    expect(standaloneHtml).not.toContain("Net of VAT")
    expect(standaloneHtml).not.toContain(UNDETERMINED_WARNING)
  })

  it("shows Net of VAT badge and gross_incl_tax warning on Manager's Report (Reports flash)", async () => {
    const makeFlash = (label: string, mode: string, vat_rate: number | null) => ({
      date: fixture.to_date,
      report_date: fixture.to_date,
      business_date: fixture.to_date,
      from_date: fixture.to_date,
      movement: {},
      collections: { modes: [], grand_total: 0 },
      trend: [],
      periods: {
        today: { ...fixture, id: "day", from_date: fixture.to_date, revenue_basis: { mode, label, vat_rate } },
        mtd: { ...fixture, revenue_basis: { mode, label, vat_rate } },
      },
    })

    rpc.mockImplementation(async (method: string) =>
      method.endsWith("manager_flash") ? makeFlash("net_of_vat", "bridge_inclusive", 18) : [],
    )
    await act(async () => {
      root.render(
        <MemoryRouter>
          <Reports initialTab="flash" />
        </MemoryRouter>,
      )
    })
    expect(host.textContent).toContain("Net of VAT")
    expect(host.textContent).not.toContain(UNDETERMINED_WARNING)

    rpc.mockImplementation(async (method: string) =>
      method.endsWith("manager_flash") ? makeFlash("gross_incl_tax", "bridge_undetermined", null) : [],
    )
    await act(async () => {
      root.render(
        <MemoryRouter key="warn">
          <Reports initialTab="flash" />
        </MemoryRouter>,
      )
    })
    expect(host.textContent).toContain(UNDETERMINED_WARNING)
  })

  it("discloses outlet_transfers_total on printed bridged invoice when outlet_transfers_vat_included is true", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith("folio_invoice")) {
        return {
          folio: {
            name: "FOLIO-2026-02556",
            property: "Tankhill Inn By SEB",
            status: "Closed",
            folio_type: "Guest",
            invoice_number: "ACC-SINV-2026-00045",
            sales_invoice: "ACC-SINV-2026-00045",
            guest_name: "David Okello Kaggwa",
            charges: [],
            payments: [],
            charges_total: 1859915.25,
            tax_total: 305084.75,
            grand_total: 2165000,
            payments_total: 2165000,
            balance: 0,
          },
          property: {
            currency: "UGX",
            name: "Tankhill Inn By SEB",
            address: "Kampala",
            tax_label: "VAT",
            tax_id_label: "TIN",
          },
          stay: {
            reservation: "RES-2026-01412",
            check_in: "2026-12-08",
            check_out: "2026-12-10",
            nights: 2,
            adults: 1,
            children: 0,
            room_number: "107",
          },
          document: {
            title: "Tax Invoice",
            is_final: true,
            number: "ACC-SINV-2026-00045",
            date: "2026-12-10",
            amount_in_words: "UGX Two Million One Hundred Sixty Five Thousand Only",
            footer: "This is a computer-generated invoice.",
            service_code_label: "SAC",
          },
          lines: [
            {
              row: "c1",
              posting_date: "2026-12-08",
              charge_type: "Room",
              description: "Room 107",
              qty: 1,
              rate: 1694915.25,
              amount: 1694915.25,
              gst_rate: 18,
              gst_amount: 305084.75,
              total: 2000000,
            },
            {
              row: "c2",
              posting_date: "2026-12-09",
              charge_type: "Food & Beverage",
              description: "Main Grill Dinner",
              qty: 1,
              rate: 165000,
              amount: 165000,
              gst_rate: 0,
              gst_amount: 0,
              total: 165000,
            },
          ],
          guest: { name: "David Okello Kaggwa" },
          summary_by_head: [],
          tax_source: "accounting",
          outlet_transfers_total: 165000,
          outlet_transfers_vat_included: true,
          tax_summary: [{ rate: 18, taxable: 1694915.25, total_tax: 305084.75, parts: [{ label: "VAT", rate: 18, amount: 305084.75 }] }],
          gst_summary: [{ rate: 18, taxable: 1694915.25, cgst: 305084.75, sgst: 0, total_tax: 305084.75 }],
        }
      }
      if (method.endsWith("property_locale")) {
        return {
          currency: "UGX",
          currency_symbol: "UGX ",
          locale: "en-UG",
          tax_label: "VAT",
          tax_id_label: "TIN",
          tax_rates: [0],
          payment_modes: ["Cash"],
          instant_payment_modes: [],
          outlet_payment_modes: ["Cash"],
          id_types: ["Passport"],
          id_type_hints: {},
          default_nationality: "Ugandan",
          adult_age: 18,
          minor_ids: "foreign",
          integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
        }
      }
      if (method.endsWith("allowance_requests")) return { requests: [], can_decide: false }
      if (method.endsWith("correct_charged_nights")) return { nights: [] }
      if (method.endsWith("linked_records")) return null
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/folios/FOLIO-2026-02556"]}>
          <Routes>
            <Route path="/folios/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain(PRINTED_TRANSFER_LABEL)
    expect(host.textContent).toContain("165,000")
  })
})

describe("K-FIGURES-1 8-language i18n coverage", () => {
  const REQUIRED_KEYS = [
    "Rooms sold / available",
    "Net of VAT",
    "Outlet transfers",
    "Total charged",
    "Levy",
    "Opening balance",
    "Unreconciled difference",
    FOOTNOTE,
    UNDETERMINED_WARNING,
    PRINTED_TRANSFER_LABEL,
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
  const VENDOR_RE = /(?<![a-z0-9])(?:kamra|frappe|erpnext|ury)(?![a-z0-9])/i

  it("translates every new K-FIGURES-1 key across all 8 shipped locale JSONs and catalog.csv without vendor leaks", () => {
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
