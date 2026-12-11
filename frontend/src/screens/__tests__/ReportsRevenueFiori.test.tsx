// @vitest-environment jsdom
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { beforeEach, afterEach, expect, it, vi } from "vitest"
import Reports from "../Reports"
import RevenueReports from "../RevenueReports"
import fixture from "../../test/fixtures/periodPayload.v1.json"
import { fmtAmount } from "../../lib/money"

const { call } = vi.hoisted(() => ({ call: vi.fn() }))
vi.mock("../../lib/api", async (original) => ({
  ...await original<object>(), call, getCurrentProperty: () => "Hotel",
}))
vi.mock("../../lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))
const date = fixture.to_date
const day = { ...fixture, id: "day", from_date: date }
const periods = { today: day, mtd: fixture, ytd: { ...fixture, id: "ytd" } }
const flash = {
  periods, date, report_date: date, business_date: date, from_date: date,
  movement: {}, collections: { modes: [], grand_total: 0 },
  trend: [
    { date: "2026-12-08", period: { ...day, to_date: "2026-12-08", from_date: "2026-12-08" }, outletUnavailable: true, reason: "Outlet totals unavailable" },
    { date: "2026-12-07", period: null, reason: "Offline" },
  ],
}
let host: HTMLDivElement
let root: Root
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
  call.mockImplementation(async (method: string, args: { date?: string }) => {
    if (method.endsWith("manager_flash")) {
      if (args.date === "2026-12-08") return { ...flash, periods: { ...periods, mtd: { ...fixture, to_date: args.date } } }
      return flash
    }
    if (method.endsWith("budget_vs_actual")) return {
      period: "2026-12", business_date: date, days_elapsed: 8, total_days: 31,
      rows: [{ metric: "Room Revenue", key: "room_revenue", actual: 99999999, target: 31000, target_full_month: 31000, target_to_date: 8000 }],
    }
    if (method.endsWith("contribution")) return { rows: [] }
    return []
  })
})
afterEach(() => { act(() => root.unmount()); host.remove() })
async function render(node: ReactNode) {
  await act(async () => root.render(<MemoryRouter>{node}</MemoryRouter>))
}
function button(label: string) {
  return Array.from(host.querySelectorAll("button")).find(b => b.textContent === label)
}
it("renders comparable departments, outlet tenders and the deferral bridge", async () => {
  await render(<Reports initialTab="flash" />)
  expect(Array.from(host.querySelectorAll('th[scope="colgroup"]'), el => el.textContent)).toEqual(["Day", "MTD", "YTD"])
  act(() => button("Main Grill")!.click())
  expect(host.textContent).toContain("Tender mix")
  expect(host.textContent).toContain("Released from prior billing")
  expect(host.textContent).toContain("Available (USALI)")
})
it("retains verified daily cells and shows reasons in a trailing cross-month window", async () => {
  await render(<Reports initialTab="flash" />)
  const rows = Array.from(host.querySelectorAll("tr")).filter(r => r.querySelector("time"))
  expect(rows).toHaveLength(14)
  expect(rows[0].textContent).toContain("2026-11-26")
  expect(rows[11].textContent).toContain("Offline")
  expect(rows[12].textContent).toContain("Outlet totals unavailable")
  expect(rows[12].textContent).toContain(fmtAmount(day.rooms.earned, day.currency))
})
it("reconciles the earned room revenue card to its footer", async () => {
  await render(<Reports initialTab="flash" />)
  const drill = button("View calculation")
  expect(drill).toBeDefined()
  act(() => drill!.click())
  expect(host.querySelector('[role="dialog"] footer strong')?.textContent).toBe(fmtAmount(day.rooms.earned, day.currency))
})
it("uses elapsed service nights for actuals and prorates the monthly revenue target", async () => {
  await render(<RevenueReports />)
  expect(host.textContent).toContain("to 2026-12-08")
  const row = Array.from(host.querySelectorAll("tr")).find(r => r.textContent?.includes("Room Revenue"))
  expect(row?.textContent).toContain(fmtAmount(fixture.rooms.earned, fixture.currency))
  expect(row?.textContent).toContain(fmtAmount(8000, fixture.currency))
  expect(host.textContent).not.toContain("99,999,999")
  expect(host.textContent).toContain("EARNED_DAY")
  expect(host.textContent).toContain("Main Grill")
})

it("shows a dash for zero covers and the supplied unreconciled balance", async () => {
  const outlet = { ...day.outlets[0], covers: 0, unreconciled_balance: 471 }
  call.mockImplementation(async (method: string) => method.endsWith("manager_flash")
    ? { ...flash, periods: { ...periods, today: { ...day, outlets: [outlet] } } } : [])
  await render(<Reports initialTab="flash" />)
  act(() => button(outlet.outlet)!.click())
  const value = (label: string) => Array.from(host.querySelectorAll("dt")).find(el => el.textContent === label)?.nextElementSibling?.textContent
  expect(value("Average check")).toBe("—")
  expect(value("Unreconciled Balance")).toBe(fmtAmount(471, day.currency))
})

it("requests the cross-month legacy range and retains room metrics on a partial day", async () => {
  const partial = { date: "2026-11-26", rooms_sold: 7, adr: 26000, total_revenue: null }
  const valid = { date, rooms_sold: 12, adr: 27000, total_revenue: 40000 }
  call.mockImplementation(async (method: string, args: { from_date?: string }) => method.endsWith("manager_flash")
    ? { ...flash, periods: undefined, today: valid, trend: args.from_date ? [partial, valid] : [valid] } : [])
  await render(<Reports initialTab="flash" />)
  const rows = Array.from(host.querySelectorAll("tr")).filter(r => r.querySelector("time"))
  expect(rows).toHaveLength(14)
  expect(rows[0].textContent).toContain(fmtAmount(26000))
  expect(rows[0].textContent).toContain("Outlet totals unavailable")
  expect(rows[13].textContent).toContain(fmtAmount(40000))
})

it("withholds unverified legacy revenue while preserving elapsed occupancy", async () => {
  call.mockImplementation(async (method: string, args: { date?: string }) => {
    if (method.endsWith("budget_vs_actual")) return {
      period: "2026-12", days_elapsed: 8, total_days: 31, posted_through: "2026-12-31",
      rows: [{ key: "room_revenue", metric: "Room Revenue", actual: 99999999, target: 31000 },
        { key: "occupancy_pct", metric: "Occupancy %", actual: 88, target: 90 }],
    }
    if (method.endsWith("contribution")) return { rows: [] }
    return { report_date: args.date, business_date: date, mtd: { room_revenue: 99999999, occupancy_pct: 32, adr: 876 } }
  })
  await render(<RevenueReports />)
  const rows = Array.from(host.querySelectorAll("tbody tr"))
  expect(rows[0].textContent).toContain("Unavailable")
  expect(rows[1].textContent).toContain("32%")
  expect(host.textContent).not.toContain("99,999,999")
})

it("identifies a budget month with zero elapsed nights", async () => {
  call.mockImplementation(async (method: string) => {
    if (method.endsWith("budget_vs_actual")) return {
      period: "2026-12", business_date: "2026-12-01", days_elapsed: 0, total_days: 31, rows: [],
    }
    return method.endsWith("contribution") ? { rows: [] } : flash
  })
  await render(<RevenueReports />)
  expect(host.textContent).toContain("0 days elapsed.")
  expect(host.textContent).not.toContain("to 2026-")
})

it("keeps the monthly target editable and saveable after elapsed Flash fails", async () => {
  call.mockImplementation(async (method: string, args: { date?: string }) => {
    if (method.endsWith("budget_vs_actual")) return {
      period: "2026-12", days_elapsed: 8, total_days: 31, has_budget: true,
      rows: [{ key: "room_revenue", metric: "Room Revenue", target: 31000, target_full_month: 31000, target_to_date: 8000 }],
    }
    if (method.endsWith("manager_flash") && args.date) throw new Error("Flash offline")
    return method.endsWith("contribution") ? { rows: [] } : flash
  })
  await render(<RevenueReports />)
  expect(host.textContent).toContain("Something unexpected went wrong.")
  const row = Array.from(host.querySelectorAll("tbody tr")).find(r => r.querySelector("td")?.textContent === "Room Revenue")
  expect(row?.textContent).toContain("Unavailable")
  expect(row?.textContent).toContain(fmtAmount(8000))
  act(() => button("Edit targets")!.click())
  expect(row?.querySelector("input")?.value).toBe("31000")
  await act(async () => button("Save targets")!.click())
  expect(call).toHaveBeenCalledWith("kamra.reports.save_budget", expect.objectContaining({ room_revenue_target: 31000 }))
})
