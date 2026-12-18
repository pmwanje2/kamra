// @vitest-environment jsdom
/** SAP S/4HANA + SAP Fiori + Oracle OPERA Cloud Inclusive Package Folio UI/UX tests. */
import { act } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import FolioView from "../src/screens/FolioView"
import { ProformaDocument } from "../src/components/ProformaDocument"
import ar from "../src/i18n/locales/ar.json"
import de from "../src/i18n/locales/de.json"
import es from "../src/i18n/locales/es.json"
import fil from "../src/i18n/locales/fil.json"
import fr from "../src/i18n/locales/fr.json"
import id from "../src/i18n/locales/id.json"
import pt from "../src/i18n/locales/pt.json"
import zhCN from "../src/i18n/locales/zh-CN.json"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))
vi.mock("../src/lib/api", () => ({
  call: (method: string, params: unknown) => rpc(method, params),
  reverseUnusedNights: (reservation: string, opts: Record<string, unknown> = {}) =>
    rpc("kamra.ledger.reverse_unused_nights", { reservation, dry_run: 1, ...opts }),
  stayWindowRefusalCode: () => null,
  getCurrentProperty: () => "Tankhill Inn By SEB",
  newIdempotencyKey: () => "key-pkg-folio",
}))
vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({ status: "authed", roles: ["Front Desk", "Finance"] }),
}))

function tankhillFolioPayload(displayMode: "Inclusive" | "Separate Add-on" = "Inclusive") {
  const charges = [
    {
      name: "ch-room-1", posting_date: "2026-12-15", stay_date: "2026-12-15",
      charge_type: "Room", transaction_code: "1000",
      description: "Room 104 · Junior Suite · Bed and Breakfast",
      qty: 1, rate: 255892, amount: 255892, gst_rate: 0, gst_amount: 0, total: 255892,
      idempotency_key: "pkg:RES-2026-00104:room:2026-12-15",
    },
    {
      name: "ch-meal-1", posting_date: "2026-12-15", stay_date: "2026-12-15",
      charge_type: "Meal Plan", transaction_code: "1100",
      description: "Bed and Breakfast · Breakfast",
      qty: 1, rate: 38000, amount: 38000, gst_rate: 0, gst_amount: 0, total: 38000,
      idempotency_key: "pkg:RES-2026-00104:el-bf:2026-12-15",
    },
    {
      name: "ch-pos-1", posting_date: "2026-12-17", stay_date: "2026-12-17",
      charge_type: "Food & Beverage", transaction_code: "2000",
      description: "Outlet transfer (POS THI00248)",
      qty: 1, rate: 80000, amount: 80000, gst_rate: 0, gst_amount: 0, total: 80000,
      source_ref: "THI00248", idempotency_key: "",
    },
  ]
  const rawLines = charges.map((c) => ({
    ...c,
    row: c.name,
    service_code: null,
    bundle_key: c.name !== "ch-pos-1" ? "bundle:RES-2026-00104:2026-12-15" : null,
    bundle_rows: c.name !== "ch-pos-1" ? ["ch-room-1", "ch-meal-1"] : [c.name],
    package_included_child: c.name === "ch-meal-1",
  }))
  const commercialLines = displayMode === "Inclusive"
    ? [
        {
          row: "ch-room-1",
          posting_date: "2026-12-15",
          stay_date: "2026-12-15",
          charge_type: "Room",
          transaction_code: "1000",
          description: "Room 104 · Junior Suite · Bed and Breakfast",
          qty: 1,
          rate: 293892,
          amount: 293892,
          gst_rate: 0,
          gst_rates: [0],
          gst_amount: 0,
          total: 293892,
          bundled: true,
          bundle_key: "bundle:RES-2026-00104:2026-12-15",
          bundle_rows: ["ch-room-1", "ch-meal-1"],
          included_elements: ["Breakfast"],
          breakdown: rawLines.slice(0, 2),
        },
        { ...rawLines[2], bundled: false, included_elements: [], breakdown: [] },
      ]
    : rawLines.map((ln) => ({ ...ln, bundled: false, included_elements: [], breakdown: [] }))

  const commercialSummary = displayMode === "Inclusive"
    ? [
        { head: "Room", amount: 293892, tax: 0, total: 293892, lines: 1 },
        { head: "Food & Beverage", amount: 80000, tax: 0, total: 80000, lines: 1 },
      ]
    : [
        { head: "Room", amount: 255892, tax: 0, total: 255892, lines: 1 },
        { head: "Food & Beverage", amount: 80000, tax: 0, total: 80000, lines: 1 },
        { head: "Meal Plan", amount: 38000, tax: 0, total: 38000, lines: 1 },
      ]

  return {
    folio: {
      name: "FOLIO-2026-02896",
      property: "Tankhill Inn By SEB",
      status: "Open",
      folio_type: "Guest",
      invoice_number: null,
      guest_name: "Mr Lwanga Peter Sentongo",
      charges,
      payments: [],
      charges_total: 373892,
      tax_total: 0,
      grand_total: 373892,
      payments_total: 0,
      balance: 373892,
    },
    property: {
      currency: "UGX",
      currency_symbol: "UGX ",
      locale: "en-UG",
      name: "Tankhill Inn By SEB",
      legal_name: "Tankhill Inn By SEB",
      logo_url: null,
      address: "Kampala",
      state: null,
      gstin: null,
      phone: null,
      email: null,
      sac: null,
      place_of_supply: "Kampala",
      tax_label: "VAT",
      tax_id_label: "TIN",
    },
    stay: {
      reservation: "RES-2026-00104",
      status: "Checked In",
      check_in: "2026-12-15",
      check_out: "2026-12-29",
      arrival: "2026-12-15 10:16",
      departure: null,
      nights: 14,
      room: "104",
      room_number: "104",
      room_type: "Junior Suite",
      room_type_name: "Junior Suite",
      adults: 1,
      children: 0,
      pax: 1,
      meal_plan: "Tankhill Inn By SEB-CP",
      meal_plan_name: "Bed and Breakfast",
      company: null,
      group_booking: null,
      booked_by_name: null,
      booked_by_phone: null,
      contact_preference: null,
    },
    guest: { name: "Mr Lwanga Peter Sentongo", nationality: "Ugandan" },
    bill_to: null,
    document: { title: "Provisional Bill", date: "2026-12-18" },
    business_date: "2026-12-18",
    lines: rawLines,
    commercial_lines: commercialLines,
    summary_by_head: [
      { head: "Room", amount: 255892, tax: 0, total: 255892, lines: 1 },
      { head: "Food & Beverage", amount: 80000, tax: 0, total: 80000, lines: 1 },
      { head: "Meal Plan", amount: 38000, tax: 0, total: 38000, lines: 1 },
    ],
    commercial_summary_by_head: commercialSummary,
    package_display_mode: displayMode,
    has_inclusive_packages: true,
    tax_summary: [],
    gst_summary: [],
    statutory: null,
    settlement_balance: 373892,
  }
}

describe("Inclusive Package Folio SAP Fiori / OPERA UX", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    host = document.createElement("div")
    document.body.appendChild(host)
    root = createRoot(host)
    rpc.mockReset()
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  })

  function stubFolioRpc(initialMode: "Inclusive" | "Separate Add-on" = "Inclusive") {
    let mode = initialMode
    rpc.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "kamra.api.folio_invoice") return tankhillFolioPayload(mode)
      if (method === "kamra.packages.set_reservation_package_display_mode") {
        mode = (params?.display_mode as "Inclusive" | "Separate Add-on") || "Inclusive"
        return { ok: true, package_display_mode: mode }
      }
      if (method === "kamra.api.reservation_folios") {
        return [
          { name: "FOLIO-2026-02896", status: "Open", folio_type: "Guest", window_no: 1, balance: 373892, grand_total: 373892 },
          { name: "FOLIO-2026-02897", status: "Open", folio_type: "Company", window_no: 2, balance: 0, grand_total: 0 },
        ]
      }
      if (method === "kamra.packages.package_allowance_summary") return { rows: [], totals: { allocated: 38000, used: 38000, remaining: 0, breakage: 0 }, ledger_in_sync: true }
      if (method === "kamra.api.transfer_folio_charges") return { ok: true }
      if (method === "kamra.api.linked_records") return null
      if (method === "kamra.api.list_allowance_requests") return { requests: [] }
      return {}
    })
  }

  it("renders one bundled 293,892 night row with Includes Breakfast pill, hides standalone Meal Plan, supports breakdown drilldown and atomic Move", async () => {
    stubFolioRpc("Inclusive")
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOLIO-2026-02896"]}>
          <Routes><Route path="/billing/:name" element={<FolioView />} /></Routes>
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => expect(host.textContent).toContain("293,892"))

    // Bundled commercial row shows 293,892 + Includes Breakfast, NOT standalone Meal Plan 38,000 in table or summary
    expect(host.textContent).toContain("Includes Breakfast")
    expect(host.textContent).not.toContain("255,892")
    expect(host.textContent).not.toContain("Meal Plan")

    // Expandable Front Desk GL breakdown reveals read-only 255,892 and 38,000 with NO child checkboxes/Move/Correct
    const expandBtn = host.querySelector<HTMLButtonElement>('[data-package-breakdown-toggle="bundle:RES-2026-00104:2026-12-15"]')
    expect(expandBtn).not.toBeNull()
    await act(async () => expandBtn!.click())
    expect(host.textContent).toContain("255,892")
    expect(host.textContent).toContain("38,000")
    const breakdownRows = host.querySelectorAll('[data-package-breakdown-row="true"]')
    expect(breakdownRows.length).toBe(2)
    for (const tr of breakdownRows) {
      expect(tr.querySelector('input[type="checkbox"]')).toBeNull()
      expect(tr.querySelector("button")).toBeNull()
    }

    // Clicking Move on the bundled night selects BOTH constituent rows atomically and moves them together
    const bundleRow = host.querySelector('[data-package-bundle-row="bundle:RES-2026-00104:2026-12-15"]')
    expect(bundleRow).not.toBeNull()
    const moveBtn = [...bundleRow!.querySelectorAll("button")].find((b) => b.textContent?.includes("Move"))
    expect(moveBtn).toBeDefined()
    await act(async () => moveBtn!.click())
    // Partial split must be disabled for an inclusive package bundle
    expect(host.textContent).not.toContain("move only")
    const targetBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Company"))
    expect(targetBtn).toBeDefined()
    await act(async () => targetBtn!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.api.transfer_folio_charges", {
      from_folio: "FOLIO-2026-02896",
      charge_rows: ["ch-room-1", "ch-meal-1"],
      to_folio: "FOLIO-2026-02897",
    })
  })

  it("toggles between Inclusive and Itemized (OPERA Style 24) via set_reservation_package_display_mode while keeping child rows bundle-locked", async () => {
    stubFolioRpc("Inclusive")
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOLIO-2026-02896"]}>
          <Routes><Route path="/billing/:name" element={<FolioView />} /></Routes>
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => expect(host.textContent).toContain("293,892"))

    const itemizedBtn = host.querySelector<HTMLButtonElement>('[data-package-display-mode="Separate Add-on"]')
    expect(itemizedBtn).not.toBeNull()
    await act(async () => itemizedBtn!.click())

    expect(rpc).toHaveBeenCalledWith("kamra.packages.set_reservation_package_display_mode", {
      reservation: "RES-2026-00104",
      display_mode: "Separate Add-on",
    })
    await vi.waitFor(() => expect(host.textContent).toContain("255,892"))
    // Even in Itemized view, the included Meal Plan child row must NOT expose standalone Move / Correct buttons
    const mealRow = host.querySelector('[data-package-included-child="ch-meal-1"]')
    expect(mealRow).not.toBeNull()
    expect(mealRow!.textContent).toContain("Included in room rate")
    expect(mealRow!.querySelector("button")).toBeNull()
  })

  it("renders bundled commercial_lines and commercial_projected_lines on ProformaDocument without leaking Meal Plan rows", () => {
    const html = renderToStaticMarkup(
      <ProformaDocument
        payload={{
          proforma: "PF-FOLIO-2026-02896-01",
          issued_on: "2026-12-18",
          invoice: {
            folio: { name: "FOLIO-2026-02896", payments_total: 0, charges: [] },
            property: { legal_name: "Tankhill Inn By SEB", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG" },
            guest: { name: "Mr Lwanga Peter Sentongo" },
            stay: { reservation: "RES-2026-00104", room_number: "104", room_type_name: "Junior Suite", nights: 2, check_in: "2026-12-15", check_out: "2026-12-17" },
            lines: [
              { posting_date: "2026-12-15", description: "Room 104 · Junior Suite · Bed and Breakfast", charge_type: "Room", total: 255892 },
              { posting_date: "2026-12-15", description: "Bed and Breakfast · Breakfast", charge_type: "Meal Plan", total: 38000 },
            ],
            commercial_lines: [
              { posting_date: "2026-12-15", stay_date: "2026-12-15", description: "Room 104 · Junior Suite · Bed and Breakfast", charge_type: "Room", total: 293892, included_elements: ["Breakfast"] },
            ],
            projected_lines: [
              { posting_date: "2026-12-16", description: "Room 104 · Junior Suite · Bed and Breakfast", charge_type: "Room", total: 255892 },
              { posting_date: "2026-12-16", description: "Bed and Breakfast · Breakfast", charge_type: "Meal Plan", total: 38000 },
            ],
            commercial_projected_lines: [
              { posting_date: "2026-12-16", stay_date: "2026-12-16", description: "Room 104 · Junior Suite · Bed and Breakfast", charge_type: "Room", total: 293892, included_elements: ["Breakfast"] },
            ],
            estimate: { grand_total: 587784, balance: 587784 },
          },
        }}
      />,
    )
    expect(html).toContain("UGX 293,892")
    expect(html).not.toContain("255,892")
    expect(html).not.toContain("38,000")
  })

  it.each([
    ["ar", ar],
    ["de", de],
    ["es", es],
    ["fil", fil],
    ["fr", fr],
    ["id", id],
    ["pt", pt],
    ["zh-CN", zhCN],
  ])("translates all new Inclusive Package Folio UI strings in %s", (_lang, dict: Record<string, string>) => {
    for (const key of [
      "Inclusive",
      "Itemized",
      "Includes {items}",
      "Show package breakdown",
      "Hide package breakdown",
      "Included in room rate",
      "Package breakdown",
    ]) {
      expect(dict[key], `${_lang} missing key ${key}`).toBeTruthy()
    }
  })
})
