// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { BrowserRouter, Outlet, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import Dashboard from "../Dashboard"
import Owner from "../Owner"
import fixture from "../../test/fixtures/periodPayload.v1.json"
import { fmtMoney } from "../../lib/money"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))
vi.mock("../../lib/api", async (original) => ({
  ...await original<typeof import("../../lib/api")>(), call: rpc,
  getCurrentProperty: () => "A", myProperties: async () => [],
}))
vi.mock("../../lib/realtime", () => ({ useRealtime: () => {} }))
vi.mock("../../lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))
const day = { ...fixture, id: "day", supply: { ...fixture.supply, physical: 13, sellable: 10, ooo: 3 },
  rooms: { ...fixture.rooms, occupied: 2, sold: 2, earned: 1200, occupancy_pct: 20, adr: 600, revpar: 120 },
  total_revenue: 2600, trevpar: 260, collections: { ...fixture.collections, front_desk: 101, outlets: 202, total: 303 },
  allowances: { ...fixture.allowances, unallocated: -23 } }
const data = { periods: { day, mtd: fixture }, today: {}, statistics: {}, housekeeping: {room_status:{}},
  finance: {}, movement: {}, collections: { modes: [] }, outlook: [], advances_held: 1234, guest_balances: 5678 }
let host: HTMLDivElement, root: Root
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  history.replaceState(null, "", "/")
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
  rpc.mockImplementation(async (name: string) => name.endsWith("my_properties") ? [{}, {}] : data)
})
afterEach(() => { act(() => root.unmount()); host.remove() })
async function render(Screen = Dashboard) {
  await act(async () => root.render(<BrowserRouter><Routes><Route element={<Outlet context={{property: "A"}}/>}>
    <Route index element={<Screen/>}/></Route></Routes></BrowserRouter>))
}
async function click(label: string) {
  const button = Array.from(host.querySelectorAll("button")).find(b => b.textContent === label)
  expect(button).toBeDefined()
  await act(async () => button!.click())
}
it("binds all six KPIs and their calculations to one URL period", async () => {
  await render()
  expect(host.querySelectorAll("[role=tablist]")).toHaveLength(1)
  expect(host.textContent).not.toContain("Statistics (month to date)")
  for (const p of [day, fixture]) {
    if (p === fixture) await click("Month to date")
    const cards = host.querySelectorAll('[aria-label="Revenue Dashboard"] [aria-haspopup="dialog"]')
    expect(cards).toHaveLength(6)
    const expected = [p.rooms.occupancy_pct+"%", ...[p.rooms.adr,p.rooms.revpar,p.trevpar,p.total_revenue,p.collections.total].map(n=>fmtMoney(n,p.currency))]
    cards.forEach((b,i) => expect(b.closest(".rounded-xl")?.textContent).toContain(expected[i]))
    expect(host.textContent).toContain(p.rooms.sold+" of "+p.supply.sellable+" sellable · "+p.supply.ooo+" OOO")
  }
  expect(location.search).toContain("period=mtd")
  await click("View calculation")
  expect(host.querySelector("[role=dialog]")).toBeTruthy()
})
it("hides financial data when the server redacts Front Desk figures", async () => {
  rpc.mockResolvedValue({...data, figures_hidden: true})
  await render()
  expect(host.textContent).toContain("The revenue dashboard is for Finance")
  expect(host.textContent).not.toMatch(/UGX|View calculation|Main Grill/)
})
it("shows owner sellable supply, outlets, deferral, balances and exceptions", async () => {
  await render(Owner)
  for (const text of ["2 of 10 sellable · 3 OOO","Main Grill","Closing deferred revenue","Advances held","Guest balances","Exceptions","9100"])
    expect(host.textContent).toContain(text)
})
it("aggregates earned revenue over summed supply and sales within each currency", async () => {
  const second = {...day, rooms:{...day.rooms, sold:8, earned:5800}, supply:{...day.supply,sellable:40}}
  const properties = [day, second, {...day,currency:"USD"}].map((p,i)=>({property:String(i), periods:{day:p}}))
  rpc.mockImplementation(async (name:string)=>name.endsWith("portfolio_dashboard") ? {properties, totals:{}} : name.endsWith("my_properties") ? properties : data)
  await render()
  await click("All properties")
  expect(host.textContent).toContain("Currencies differ")
  for (const amount of [700,140]) expect(host.textContent).toContain(fmtMoney(amount,"UGX"))
  expect(host.textContent).toContain(fmtMoney(120,"USD"))
  expect(host.textContent).not.toContain(fmtMoney(7800,"UGX"))
})
