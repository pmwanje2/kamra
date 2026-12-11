// @vitest-environment jsdom
/**
 * RED -> GREEN frontend tests for Kamra PR K-FIGURES-2:
 * - RevenueReports: drops client-side pro-ration, renders API "Target to date",
 *   "Full-month target", variance, and attainment verbatim (§8.4)
 * - TapeChart: renders {sold}/{sellable} and "Sellable rooms" when sellable is provided (§8.5)
 * - Today: renders "Occupied now" tile (occupancy_now), "Tonight" tile (tonight),
 *   and "Room status differs from in-house stays" discrepancy line (§8.6)
 * - Reports custom report preview: renders "Revenue total (net of VAT)" footer for
 *   folio_charges, "Order total (as rung)" column & "Outlet sales are reported from ERP POS"
 *   notice linking to "POS & Outlets" for pos_orders (§8.10)
 * - DepartmentTable: renders "Closed-bill credit notes" allowance row (§8.2)
 * - 8-language i18n coverage across catalog.csv and all 8 locale JSONs for all 10 K-FIGURES-2 keys (§10.1)
 */
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import RevenueReports from "../src/screens/RevenueReports"
import TapeChart from "../src/screens/TapeChart"
import Today from "../src/screens/Today"
import Reports from "../src/screens/Reports"
import { DepartmentTable } from "../src/components/analytics"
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
  getSnapshot: () => rpc("kamra.api.front_desk_snapshot", {}),
  getCurrentProperty: () => "Tankhill Inn By SEB",
}))
vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({ status: "authed", roles: ["Finance", "Front Desk", "Hotel Admin"] }),
}))
vi.mock("../src/lib/realtime", () => ({
  useRealtime: () => {},
}))

const __dirname = path.dirname(fileURLToPath(import.meta.url))

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  rpc.mockReset()
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

describe("K-FIGURES-2 RevenueReports Budget vs Actual API target_to_date (§8.4)", () => {
  it("renders API Target to date, Full-month target, variance, and attainment without client-side pro-ration", async () => {
    // Deliberately make API target_to_date (12345) differ from 31000 * 10 / 31 (10000)
    // so any client-side pro-ration fails immediately.
    const mtdPeriod = {
      ...fixture,
      id: "mtd",
      currency: "USD",
      from_date: "2026-12-01",
      to_date: "2026-12-10",
      rooms: {
        ...fixture.rooms,
        earned: 10000,
        adr: 100,
        occupancy_pct: 75,
        revpar: 75,
      },
    }
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith("budget_vs_actual")) {
        return {
          period: "2026-12",
          currency: "USD",
          days_elapsed: 10,
          total_days: 31,
          has_budget: true,
          periods: { mtd: mtdPeriod },
          rows: [
            {
              metric: "Room Revenue",
              key: "room_revenue",
              actual: 10000,
              target: 31000,
              target_full_month: 31000,
              target_to_date: 12345,
              variance: -2345,
              attainment: 81,
              variance_full_month: -21000,
              attainment_full_month: 32,
            },
          ],
        }
      }
      if (method.endsWith("manager_flash")) {
        return {
          report_date: "2026-12-10",
          business_date: "2026-12-11",
          periods: { today: { ...mtdPeriod, id: "day", from_date: "2026-12-10" }, mtd: mtdPeriod },
        }
      }
      if (method.endsWith("contribution")) {
        return { by: "source", basis: "earned", total: 0, rows: [{ label: "Direct", bookings: 1, room_nights: 1, revenue: 0, commission: 0, share: null }] }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <RevenueReports />
        </MemoryRouter>,
      )
    })

    const headers = [...host.querySelectorAll("thead th")].map((el) => el.textContent?.trim())
    expect(headers).toContain("Target to date")
    expect(headers).toContain("Full-month target")
    const row = [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent?.includes("Room Revenue"))
    expect(row).toBeDefined()
    expect(row!.textContent).toContain("12,345")
    expect(row!.textContent).toContain("31,000")
    expect(row!.textContent).toContain("-2,345")
    expect(row!.textContent).toContain("81%")
    // Share null renders gracefully (never "null%")
    expect(host.textContent).not.toContain("null%")
  })

  it("uses only logical directional classes (text-start, text-end, pe-3) in the Contribution table", async () => {
    const screenPath = path.resolve(__dirname, "../src/screens/RevenueReports.tsx")
    const src = fs.readFileSync(screenPath, "utf8")
    const contribStart = src.indexOf("function Contribution()")
    const contribEnd = src.indexOf("export default function RevenueReports()")
    expect(contribStart).toBeGreaterThan(-1)
    expect(contribEnd).toBeGreaterThan(contribStart)
    const contribSrc = src.slice(contribStart, contribEnd)

    const physicalHits = contribSrc.match(/\b(?:text-left|text-right|pr-3|pl-3)\b/g) ?? []
    expect(physicalHits, `Physical directional classes in RevenueReports Contribution table: ${physicalHits.join(", ")}`).toEqual([])
    expect(contribSrc).toContain("text-start")
    expect(contribSrc).toContain("text-end")
    expect(contribSrc).toContain("pe-3")
  })
})

describe("K-FIGURES-2 TapeChart {sold}/{sellable} house position (§8.5)", () => {
  it("renders sold/sellable and Sellable rooms label when sellable is provided by API", async () => {
    const dates = ["2026-12-10", "2026-12-11"]
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.tape_chart") {
        return {
          start: "2026-12-10",
          dates,
          rooms: [
            { name: "R-101", room_number: "101", room_type: "STD", room_type_name: "Standard", housekeeping_status: "Clean", bookings: [] },
            { name: "R-102", room_number: "102", room_type: "STD", room_type_name: "Standard", housekeeping_status: "Clean", bookings: [] },
            { name: "R-103", room_number: "103", room_type: "STD", room_type_name: "Standard", housekeeping_status: "Out of Order", bookings: [] },
          ],
          position: [
            {
              date: "2026-12-10",
              sold: 3,
              sellable: 2,
              capacity: 3,
              occupancy: 150,
              limit: 2,
              overbooked: true,
              day_use_rooms: 1,
              premium_pct: 0,
              min_rate: 0,
            },
            {
              date: "2026-12-11",
              sold: 1,
              sellable: 2,
              capacity: 3,
              occupancy: 50,
              limit: 2,
              overbooked: false,
              day_use_rooms: 0,
              premium_pct: 0,
              min_rate: 0,
            },
          ],
          conflicts: [],
        }
      }
      if (method === "kamra.tape_queue.unassigned_queue") return { items: [] }
      if (method === "kamra.tape_queue.room_metadata") return { floors: [], rooms: {} }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/tape"]}>
          <Routes>
            <Route element={<Outlet context={{ refreshKey: 0, canBook: true, openBooking: () => {} }} />}>
              <Route path="/tape" element={<TapeChart />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Sellable rooms")
    expect(host.textContent).toContain("3/2")
    expect(host.textContent).toContain("OB")
    expect(host.textContent).toContain("1/2")
    expect(host.textContent).not.toContain("3/3")
    expect(host.textContent).not.toContain("1/3")
  })
})

describe("K-FIGURES-2 Today Occupied now, Tonight, and room_discrepancies (§8.6)", () => {
  it("renders Occupied now tile, Tonight tile, and Room status differs from in-house stays exception line", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.front_desk_snapshot") {
        return {
          date: "2026-12-10",
          business_date: "2026-12-10",
          rooms: [
            { name: "R-101", room_number: "101", room_type: "STD", floor: "1", housekeeping_status: "Clean", occupancy_status: "Occupied" },
            { name: "R-102", room_number: "102", room_type: "STD", floor: "1", housekeeping_status: "Clean", occupancy_status: "Vacant" },
          ],
          arrivals: [],
          departures_due: [],
          departures_overdue: [],
          checked_out: [],
          in_house: [],
          tonight: { date: "2026-12-10", sold: 7, sellable: 10, occupancy_pct: 70, day_use_rooms: 1 },
          room_discrepancies: {
            hk_occupied_without_stay: ["101"],
            in_house_without_hk_occupied: ["102"],
          },
        }
      }
      if (method === "kamra.dashboards.property_dashboard") {
        return {
          figures_hidden: true,
          occupancy_now: { occupied: 5, sellable: 10, occupancy_pct: 50 },
          tonight: { date: "2026-12-10", sold: 7, sellable: 10, occupancy_pct: 70, day_use_rooms: 1 },
          room_discrepancies: {
            hk_occupied_without_stay: ["101"],
            in_house_without_hk_occupied: ["102"],
          },
          housekeeping: { room_status: { Clean: 2 }, occupied: 1, vacant: 1, open_tasks: 0, overdue_tasks: 0 },
        }
      }
      if (method.endsWith("booking_requests")) return { holds_inventory: false, count: 0, requests: [] }
      return null
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route element={<Outlet context={{ refreshKey: 0, canBook: true, openBooking: () => {} }} />}>
              <Route path="/" element={<Today />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Occupied now")
    expect(host.textContent).toContain("50%")
    expect(host.textContent).toContain("Tonight")
    expect(host.textContent).toContain("70%")
    expect(host.textContent).toContain("7 of 10 rooms (sellable)")
    expect(host.textContent).toContain("Room status differs from in-house stays")
    expect(host.textContent).toContain("101")
    expect(host.textContent).toContain("102")
  })
})

describe("K-FIGURES-2 Custom report totals & ERP POS notice + DepartmentTable closed-bill credit notes (§8.2, §8.10)", () => {
  it("renders Revenue total (net of VAT) footer for folio_charges and ERP POS notice for pos_orders", async () => {
    const datasets = [
      {
        id: "folio_charges",
        label: "Folio charges",
        description: "Posted folio charge lines by posting date.",
        needs_range: true,
        columns: [
          { id: "charge_type", label: "Type", type: "string" },
          { id: "net_amount", label: "Net amount", type: "number" },
          { id: "vat", label: "VAT", type: "number" },
        ],
        filter_ops: ["="],
      },
      {
        id: "pos_orders",
        label: "POS orders",
        description: "Restaurant / outlet orders by creation date.",
        needs_range: true,
        columns: [
          { id: "name", label: "Order", type: "string" },
          { id: "grand_total", label: "Order total (as rung)", type: "number" },
        ],
        filter_ops: ["="],
      },
    ]

    rpc.mockImplementation(async (method: string, params?: { dataset?: string }) => {
      if (method.endsWith("list_report_datasets")) return datasets
      if (method.endsWith("list_custom_reports")) return []
      if (method.endsWith("list_report_packs")) return []
      if (method.endsWith("run_custom_report")) {
        if (params?.dataset === "pos_orders") {
          return {
            title: "POS orders",
            dataset: "pos_orders",
            from_date: "2026-12-10",
            to_date: "2026-12-10",
            columns: datasets[1].columns,
            rows: [{ name: "ORD-1", grand_total: 120 }],
            row_count: 1,
            totals: { grand_total: 120 },
            notice: {
              message: "Outlet sales are reported from ERP POS",
              link_label: "POS & Outlets",
              link_url: "/pos",
            },
          }
        }
        return {
          title: "Folio charges",
          dataset: "folio_charges",
          from_date: "2026-12-10",
          to_date: "2026-12-10",
          columns: datasets[0].columns,
          rows: [
            { charge_type: "Room", net_amount: 100000, vat: 18000 },
            { charge_type: "Outlet Tip", net_amount: 20000, vat: 0 },
          ],
          row_count: 2,
          totals_label: "Revenue total (net of VAT)",
          totals: { net_amount: 100000, vat: 18000 },
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter>
          <Reports initialTab="builder" />
        </MemoryRouter>,
      )
    })

    const previewBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Preview")
    expect(previewBtn).toBeDefined()
    await act(async () => {
      previewBtn!.click()
    })
    expect(host.querySelector("tfoot")?.textContent).toContain("Revenue total (net of VAT)")
    expect(host.querySelector("tfoot")?.textContent).toContain("100000")

    // Switch dataset to pos_orders and preview
    const select = host.querySelector("select") as HTMLSelectElement
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
      setter.call(select, "pos_orders")
      select.dispatchEvent(new Event("change", { bubbles: true }))
    })
    await act(async () => {
      previewBtn!.click()
    })
    expect(host.textContent).toContain("Order total (as rung)")
    expect(host.textContent).toContain("Outlet sales are reported from ERP POS")
    expect(host.textContent).toContain("POS & Outlets")
  })

  it("renders Closed-bill credit notes inside DepartmentTable when non-zero", () => {
    const periodWithCn = {
      ...fixture,
      allowances: { ...fixture.allowances, closed_bill_credit_notes: -50000 },
    }
    const html = renderToStaticMarkup(<DepartmentTable periods={[periodWithCn]} />)
    expect(html).toContain("Closed-bill credit notes")
    expect(html).toContain("-50,000")
  })
})

describe("K-FIGURES-2 8-language i18n coverage (§10.1)", () => {
  const REQUIRED_KEYS = [
    "Occupied now",
    "Day-use rooms",
    "Day-use revenue",
    "Target to date",
    "Full-month target",
    "Room status differs from in-house stays",
    "Closed-bill credit notes",
    "Revenue total (net of VAT)",
    "Order total (as rung)",
    "Outlet sales are reported from ERP POS",
  ]
  const LOCALES: [string, Record<string, string>][] = [
    ["ar", ar],
    ["de", de],
    ["es", es],
    ["fil", fil],
    ["fr", fr],
    ["id", id],
    ["pt", pt],
    ["zh-CN", zhCN],
  ]

  it("includes every K-FIGURES-2 key across all 8 locale JSONs and catalog.csv without vendor leaks", () => {
    const vendorRe = /(?<![a-z0-9])(?:kamra|frappe|erpnext|ury)(?![a-z0-9])/i
    const catalogPath = path.resolve(__dirname, "../src/i18n/catalog.csv")
    const catalogText = fs.readFileSync(catalogPath, "utf8")

    for (const key of REQUIRED_KEYS) {
      expect(catalogText, `catalog.csv missing ${key}`).toContain(`${key},`)
      for (const [code, dict] of LOCALES) {
        const val = dict[key]
        expect(val, `${code}.json missing translation for "${key}"`).toBeTruthy()
        expect(vendorRe.test(val), `${code}.json translation for "${key}" leaks vendor name: ${val}`).toBe(false)
      }
    }
  })
})
