// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { BrowserRouter, Outlet, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import Dashboard from "../Dashboard"
import Owner from "../Owner"
import fixture from "../../test/fixtures/periodPayload.v1.json"
import { fmtMoney } from "../../lib/money"

const { rpc, auth } = vi.hoisted(() => ({ rpc: vi.fn(), auth: { roles: ["Finance"] } }))
vi.mock("../../lib/api", async (original) => ({
  ...(await original<typeof import("../../lib/api")>()),
  call: rpc,
  getCurrentProperty: () => "A",
  myProperties: async () => [],
}))
vi.mock("../../lib/realtime", () => ({ useRealtime: () => {} }))
vi.mock("../../lib/auth", () => ({ useAuth: () => auth }))
const day = {
  ...fixture,
  id: "day",
  supply: { ...fixture.supply, physical: 13, sellable: 10, ooo: 3 },
  rooms: { ...fixture.rooms, occupied: 2, sold: 2, earned: 1200, occupancy_pct: 20, adr: 600, revpar: 120 },
  total_revenue: 2600,
  trevpar: 260,
  projected: { room_revenue: 1800, revpar: 9999 },
  collections: { ...fixture.collections, front_desk: 101, outlets: 202, total: 303 },
  allowances: { ...fixture.allowances, unallocated: -23 },
}
const year = {
  ...day,
  id: "ytd",
  rooms: { ...day.rooms, occupied: 5, sold: 5, occupancy_pct: 50, adr: 876, revpar: 438 },
  total_revenue: 5000,
  trevpar: 500,
  collections: { ...day.collections, total: 777, front_desk: 500, outlets: 277 },
}
const data = {
  periods: { day, mtd: fixture, ytd: year },
  today: {},
  statistics: {},
  housekeeping: { room_status: {} },
  finance: {},
  movement: {},
  collections: { modes: [] },
  outlook: [],
  advances_held: 1234,
  guest_balances: 5678,
}
let host: HTMLDivElement, root: Root
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  auth.roles = ["Finance"]
  history.replaceState(null, "", "/")
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
  rpc.mockImplementation(async (name: string) => (name.endsWith("my_properties") ? [{}, {}] : data))
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
})
async function render(Screen = Dashboard) {
  await act(async () =>
    root.render(
      <BrowserRouter>
        <Routes>
          <Route element={<Outlet context={{ property: "A" }} />}>
            <Route index element={<Screen />} />
          </Route>
        </Routes>
      </BrowserRouter>,
    ),
  )
}
async function click(label: string) {
  const button = Array.from(host.querySelectorAll("button")).find((b) => b.textContent === label)
  expect(button).toBeDefined()
  await act(async () => button!.click())
}
it("binds all six KPIs and their calculations to one URL period", async () => {
  await render()
  expect(host.querySelectorAll("[role=tablist]")).toHaveLength(1)
  expect(host.textContent).not.toContain("Statistics (month to date)")
  for (const p of [day, fixture, year]) {
    if (p === fixture) await click("Month to date")
    if (p === year) await click("Year to date")
    const cards = host.querySelectorAll('[aria-label="Revenue Dashboard"] [aria-haspopup="dialog"]')
    expect(cards).toHaveLength(6)
    const expected = [
      p.rooms.occupancy_pct + "%",
      ...[p.rooms.adr, p.rooms.revpar, p.trevpar, p.total_revenue, p.collections.total].map((n) =>
        fmtMoney(n, p.currency),
      ),
    ]
    cards.forEach((b, i) => expect(b.closest(".rounded-xl")?.textContent).toContain(expected[i]))
    expect(host.textContent).toContain(
      p.rooms.sold + " of " + p.supply.sellable + " sellable · " + p.supply.ooo + " OOO",
    )
  }
  expect(location.search).toContain("period=ytd")
  await click("View calculation")
  expect(host.querySelector("[role=dialog]")).toBeTruthy()
})
it("hides financial data when the server redacts Front Desk figures", async () => {
  rpc.mockResolvedValue({ ...data, figures_hidden: true })
  await render()
  expect(host.textContent).toContain("The revenue dashboard is for Finance")
  expect(host.textContent).not.toMatch(/UGX|View calculation|Main Grill/)
})
it("shows owner sellable supply, outlets, deferral, balances and exceptions", async () => {
  await render(Owner)
  for (const text of [
    "2 of 10 sellable · 3 OOO",
    "Main Grill",
    "Closing deferred revenue",
    "Advances held",
    "Guest balances",
    "Exceptions",
    "9100",
  ])
    expect(host.textContent).toContain(text)
})
it("aggregates earned revenue over summed supply and sales within each currency", async () => {
  const second = {
    ...day,
    rooms: { ...day.rooms, sold: 8, earned: 5800 },
    supply: { ...day.supply, sellable: 40 },
  }
  const properties = [day, second, { ...day, currency: "USD" }].map((p, i) => ({
    property: String(i),
    periods: { day: p },
  }))
  rpc.mockImplementation(async (name: string) =>
    name.endsWith("portfolio_dashboard")
      ? { properties, totals: {} }
      : name.endsWith("my_properties")
        ? properties
        : data,
  )
  await render()
  await click("All properties")
  expect(host.textContent).toContain("Currencies differ")
  for (const amount of [700, 140]) expect(host.textContent).toContain(fmtMoney(amount, "UGX"))
  expect(host.textContent).toContain(fmtMoney(120, "USD"))
  expect(host.textContent).not.toContain(fmtMoney(7800, "UGX"))
})

it("keeps Posted and Projected RevPAR on the open day's ten sellable rooms", async () => {
  await render()
  for (const [label, rate] of [
    ["Posted", 120],
    ["Projected", 180],
  ] as const) {
    const section = Array.from(host.querySelectorAll(".rounded-xl")).find((card) =>
      card.textContent?.startsWith(label + " · RevPAR"),
    )
    expect(section?.textContent).toContain(fmtMoney(rate, "UGX"))
    expect(section?.textContent).toContain("10 sellable")
  }
})
it("suppresses financial cards for a Front Desk-only session", async () => {
  auth.roles = ["Front Desk"]
  await render()
  expect(host.textContent).not.toMatch(/View calculation|Main Grill|All properties/)
})
it("adapts legacy MTD flash data without using day receipts or physical inventory", async () => {
  history.replaceState(null, "", "/?period=mtd")
  rpc.mockImplementation(async (name: string) => {
    if (name.endsWith("my_properties")) return []
    if (name.endsWith("manager_flash"))
      return {
        mtd: {
          rooms_sold: 6,
          rooms_occupied: 8,
          available_rooms: 40,
          room_revenue: 900,
          adr: 150,
          total_revenue: 2000,
        },
        collections: { grand_total: 333, modes: [{ front_desk: 111, outlets: 222 }] },
      }
    return {
      total_rooms: 13,
      revenue_today: 444,
      collections_today: 999,
      comparison: {
        periods: [
          {
            id: "mtd",
            from_date: "2026-12-01",
            to_date: "2026-12-04",
            this_year: {},
            last_year: {},
            change_pct: {},
          },
        ],
      },
    }
  })
  await render()
  const strip = host.querySelector('[aria-label="Revenue Dashboard"]')
  for (const amount of [150, 900 / 40, 50, 2000, 333]) expect(strip?.textContent).toContain(fmtMoney(amount))
  expect(strip?.textContent).not.toContain(fmtMoney(999))
})
