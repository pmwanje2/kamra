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
      rows: [{ metric: "Room Revenue", key: "room_revenue", actual: 99999999, target: 31000 }],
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
  expect(host.textContent).toContain("to " + date)
  const row = Array.from(host.querySelectorAll("tr")).find(r => r.textContent?.includes("Room Revenue"))
  expect(row?.textContent).toContain(fmtAmount(fixture.rooms.earned, fixture.currency))
  expect(row?.textContent).toContain(fmtAmount(8000, fixture.currency))
  expect(host.textContent).not.toContain("99,999,999")
  expect(host.textContent).toContain("EARNED_DAY")
  expect(host.textContent).toContain("Main Grill")
})
