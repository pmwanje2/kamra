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

const fiscalRange = {
  id: "ytd",
  from_date: "2026-01-01",
  to_date: "2026-04-03",
  this_year: { adr: 30, room_revenue: 2790, rooms_sold: 93, total_revenue: 3720 },
  last_year: {},
  change_pct: {},
}
const legacy = {
  ...data,
  periods: undefined,
  property_name: "Sample hotel",
  currency: "UGX",
  comparison: { periods: [fiscalRange] },
  collections: { grand_total: 19, modes: [] },
}
const hero = () => host.querySelector('[aria-label="Revenue Dashboard"]')!
it.each([Dashboard, Owner])(
  "loads fiscal day 93 in supported spans and preserves the snapshot on supplemental failure (%#)",
  async (Screen) => {
    history.replaceState(null, "", "/?period=ytd")
    let fail = false
    const lengths: number[] = []
    rpc.mockImplementation(async (name: string, args) => {
      if (name.endsWith("my_properties")) return []
      if (args?.from_date) {
        const days = (Date.parse(args.date) - Date.parse(args.from_date)) / 86400000 + 1
        lengths.push(days)
        if (days > 92 || fail) throw Error("Range unavailable")
        return {
          today: {
            room_revenue: 30 * days,
            total_revenue: 40 * days,
            rooms_sold: days,
            rooms_occupied: days,
            available_rooms: days * 2,
          },
          collections: { grand_total: 7 * days },
        }
      }
      return legacy
    })
    await render(Screen)
    expect(hero()?.textContent).toContain(fmtMoney(651, "UGX"))
    expect(hero()?.textContent).toContain("186 sellable")
    expect(Math.max(...lengths)).toBeLessThanOrEqual(92)
    fail = true
    await click("Today")
    await click("Year to date")
    expect(hero()?.textContent).toContain(fmtMoney(3720, "UGX"))
    expect(hero()?.textContent).not.toContain(fmtMoney(651, "UGX"))
    if (Screen === Owner) expect(host.textContent).toContain("Guest balances")
  },
)
it.each(["day", "mtd", "ytd"])(
  "aggregates shipped portfolio rows using each property's metadata for %s",
  async (id) => {
    history.replaceState(null, "", "/?period=" + id)
    const rows = ["A", "B"].map((property) => ({
      property,
      property_name: property,
      collections_today: 12,
      revenue_today: 35,
      available_rooms: 2,
      rooms_occupied: 1,
      rooms_sold: 1,
    }))
    rpc.mockImplementation(async (name: string) => {
      if (name.endsWith("my_properties")) return rows
      if (name.endsWith("portfolio_dashboard")) return { properties: rows }
      if (name.endsWith("property_locale")) return { currency: "UGX" }
      if (name.endsWith("property_dashboard"))
        return {
          ...legacy,
          comparison: {
            periods: [{ ...fiscalRange, id: id === "day" ? "today" : id, from_date: "2026-04-01" }],
          },
        }
      const summary = {
        rooms_sold: 3,
        available_rooms: 6,
        rooms_occupied: 3,
        room_revenue: 90,
        total_revenue: 105,
        adr: 30,
        revpar: 15,
      }
      return { today: summary, mtd: summary, collections: { grand_total: 36 } }
    })
    await render()
    await click("All properties")
    expect(host.querySelectorAll('[aria-label="Revenue Dashboard"]')).toHaveLength(1)
    expect(hero().textContent).toContain(fmtMoney(id === "day" ? 24 : 72, "UGX"))
    if (id !== "day") expect(hero().textContent).toContain(fmtMoney(210, "UGX"))
  },
)
it("isolates each unknown currency even when currency is an empty string", async () => {
  const rows = ["A", "B"].map((property) => ({ property, periods: { day: { ...day, currency: "" } } }))
  rpc.mockImplementation(async (name) =>
    name.endsWith("portfolio_dashboard")
      ? { properties: rows }
      : name.endsWith("my_properties")
        ? rows
        : data,
  )
  await render()
  await click("All properties")
  expect(host.querySelectorAll('[aria-label="Revenue Dashboard"]')).toHaveLength(2)
})
it("labels unavailable legacy owner breakdowns and renders supplied outlet and deferral amounts", async () => {
  rpc.mockResolvedValue(legacy)
  await render(Owner)
  const section = (title: string) =>
    Array.from(host.querySelectorAll("h2")).find((h) => h.textContent === title)?.parentElement
  expect(section("Outlets")?.textContent).toContain("Unavailable")
  expect(section("Revenue bridge")?.textContent).toContain("Unavailable")
  rpc.mockResolvedValue({
    ...legacy,
    mtd: { outlets: [{ outlet: "Lounge", total: 123 }], deferred_revenue: 891 },
  })
  await click("Month to date")
  expect(section("Outlets")?.textContent).toContain("Lounge")
  expect(section("Revenue bridge")?.textContent).toContain(fmtMoney(891, "UGX"))
})
it("reconciles category-adjusted legacy rates without attributing them to unadjusted room revenue", async () => {
  rpc.mockResolvedValue({
    ...legacy,
    today: { rooms_sold: 5, available_rooms: 10, room_revenue: 1000, adr: 310, revpar: 80 },
  })
  await render()
  for (const [label, rate] of [
    ["ADR", 310],
    ["RevPAR", 80],
  ] as const) {
    const card = Array.from(hero().querySelectorAll(".rounded-xl")).find((e) =>
      e.textContent?.startsWith(label),
    )!
    expect(card.textContent).toContain(fmtMoney(rate, "UGX"))
    await act(async () => card.querySelector("button")!.click())
    const dialog = host.querySelector("[role=dialog]")!
    expect(dialog.querySelector("footer strong")?.textContent).toBe(fmtMoney(rate, "UGX"))
    expect(dialog.querySelector("dl")?.textContent).not.toContain(fmtMoney(1000, "UGX"))
    await click("Close")
  }
})

const annualAudit = {
  label: "Year to date",
  from_date: fiscalRange.from_date,
  to_date: fiscalRange.to_date,
  occupancy_pct: 50,
  available_rooms: 10,
  rooms_sold: 5,
  food: 20,
  beverage: 10,
  other: 7,
  room_revenue: 140,
  total_revenue: 177,
  outlets: [],
  outlet_warning: null,
}
type AuditFixture = typeof annualAudit & {
  usali_departments?: { name: string; net: number }[]
}
function mockAnnualAudit(overrides: Record<string, unknown> = {}, second: Record<string, unknown> = {}) {
  history.replaceState(null, "", "/?period=ytd")
  const properties = ["A", "B"].map((property) => ({ property, property_name: property, currency: "UGX" }))
  rpc.mockImplementation(async (name: string, args) => {
    if (name.endsWith("my_properties")) return properties
    if (name.endsWith("portfolio_dashboard")) return { properties }
    if (name.endsWith("night_audit_report"))
      return { periods: [{ ...annualAudit, ...overrides, ...(args.property === "B" ? second : {}) }] }
    if (name.endsWith("manager_flash")) {
      const days = (Date.parse(args.date) - Date.parse(args.from_date)) / 86400000 + 1
      if (days > 92) throw Error("Invalid range")
      return {
        today: {
          occupancy_basis: days === 1 ? "in_house" : "posted",
          rooms_occupied: days === 1 ? 4 : 5000,
          available_rooms: days === 1 ? 10 : 9990,
        },
      }
    }
    return { ...legacy, date: fiscalRange.to_date, outlet_warning: null }
  })
}
async function portfolioOccupancy() {
  await render()
  await click("All properties")
  return Array.from(hero().querySelectorAll(".rounded-xl")).find((card) =>
    card.textContent?.startsWith("Occupancy"),
  )!
}
it.each([
  ["equal occupancies", {}, {}, "50%"],
  [
    "different supply and excluded room nights",
    { rooms_sold: 8 },
    { rooms_sold: 10, available_rooms: 40, occupancy_pct: 25 },
    "30%",
  ],
  [
    "exact posted counts on large inventories",
    { available_rooms: 10000, rooms_sold: 6000, rooms_occupied: 5001 },
    {},
    "50.01%",
  ],
] as const)(
  "aggregates counted room nights from successful annual audits: %s",
  async (_, first, second, expected) => {
    mockAnnualAudit(first, second)
    const card = await portfolioOccupancy()
    expect(card.textContent).toContain(expected)
  },
)
it.each([Dashboard, Owner])("maps annual audit department totals on screen %#", async (Screen) => {
  for (const [overrides, fnb, other] of [
    [{}, 30, 7],
    [
      {
        usali_departments: [
          { name: "Food & Beverage", net: 48 },
          { name: "Other Operated Departments", net: 0 },
        ],
      },
      48,
      0,
    ],
  ] as [Partial<AuditFixture>, number, number][]) {
    mockAnnualAudit(overrides)
    await render(Screen)
    await click("Today")
    await click("Year to date")
    const row = (label: string) =>
      Array.from(host.querySelectorAll("dt")).find((dt) => dt.textContent === label)?.nextElementSibling
        ?.textContent
    expect(row("Food & Beverage")).toBe(fmtMoney(fnb, "UGX"))
    expect(row("Other")).toBe(fmtMoney(other, "UGX"))
  }
})
it("preserves the annual outlet warning on Owner despite a healthy daily snapshot", async () => {
  mockAnnualAudit({ outlet_warning: { message: "Annual outlet provider unavailable" } })
  await render(Owner)
  const section = Array.from(host.querySelectorAll("h2")).find(
    (h) => h.textContent === "Outlets",
  )?.parentElement
  expect(section?.textContent).toContain("Unavailable")
  expect(host.textContent).toContain("Annual outlet provider unavailable")
})

it("keeps live in-house nights out of a posted YTD portfolio", async () => {
  // A has 5,000 posted nights after exclusions, but its rounded report omits
  // the exact count. Its flash includes four live nights. B reports its count.
  mockAnnualAudit({ available_rooms: 10000, rooms_sold: 5010 }, { rooms_occupied: 5000 })
  const card = await portfolioOccupancy()
  expect(card.textContent).not.toContain("50.02%")
  expect(card.textContent).toContain("Unavailable")
  expect(card.textContent).not.toContain("%")
  expect(card.querySelector('[aria-haspopup="dialog"]')).toBeNull()
})
