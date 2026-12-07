// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Routes, Route } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import AppShell from "../src/AppShell"
import Today from "../src/screens/Today"
import Dashboard from "../src/screens/Dashboard"
import Owner from "../src/screens/Owner"
import Setup from "../src/screens/Setup"
import { setCurrentProperty, type PropertyRow } from "../src/lib/api"

vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))
vi.mock("../src/lib/realtime", () => ({ useRealtime: () => {}, subscribeRealtime: () => () => {} }))

const host = document.createElement("div")
let root: ReturnType<typeof createRoot>
let resolveProperties: (rows: PropertyRow[]) => void
const requests: { method: string; property?: string }[] = []
const hotel = { name: "Hotel", property_name: "Hotel", city: null, business_date: "2026-12-07", calendar_date: "2026-12-07" }

beforeEach(() => {
  window.kamra_brand = { white_label: true, product: "Hotel", assistant: "Guide" }
  setCurrentProperty("")
  localStorage.clear()
  requests.length = 0
  const properties = new Promise<PropertyRow[]>(resolve => { resolveProperties = resolve })
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const method = url.split("/").pop()
    requests.push({ method, ...JSON.parse(String(init?.body || "{}")) })
    const message = method === "kamra.api.my_properties" ? await properties
      : method === "kamra.dashboards.property_dashboard" ? { figures_hidden: true }
      : method === "kamra.api.front_desk_snapshot" ? { arrivals: [], departures_due: [], in_house: [], departures_overdue: [], checked_out: [] }
      : method === "kamra.dashboards.owner_snapshot" ? null
      : ["kamra.api.enabled_modules", "kamra.api.localization_countries"].includes(method!) ? [] : {}
    return Response.json({ message })
  })
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  delete window.kamra_brand
  vi.unstubAllGlobals()
})

async function render(path: string) {
  await act(async () => root.render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route element={<AppShell />}>
      <Route index element={<Today />} />
      <Route path="/dashboard" element={<Dashboard />} />
      <Route path="/owner" element={<Owner />} />
      <Route path="/setup" element={<Setup />} />
    </Route>
  </Routes></MemoryRouter>))
}

it("waits for property confirmation before loading modules and the owner snapshot", async () => {
  await render("/owner")
  expect(requests.filter(r => r.property === "")).toEqual([])
  await act(async () => resolveProperties([hotel]))
  for (const method of ["kamra.api.enabled_modules", "kamra.dashboards.owner_snapshot"]) {
    expect(requests.filter(r => r.method === method)).toEqual([expect.objectContaining({ property: hotel.name })])
  }
})

it("renders Setup when no property exists", async () => {
  delete window.kamra_brand
  await render("/setup")
  await act(async () => resolveProperties([]))
  expect(host.textContent).toContain("Set up a new property")
  expect(requests.filter(r => r.property === "")).toEqual([])
})

it.each([
  ["/", "kamra.api.front_desk_snapshot"],
  ["/", "kamra.dashboards.property_dashboard"],
  ["/dashboard", "kamra.dashboards.property_dashboard"],
])("waits for the active property on %s before requesting %s", async (path, method) => {
  await render(path)
  expect(requests.filter(r => r.method === method)).toEqual([])
  await act(async () => resolveProperties([hotel]))
  expect([...new Set(requests.filter(r => r.method === method).map(r => r.property))]).toEqual([hotel.name])
})

it.each(["", "Former Hotel"])("waits for confirmation on Today with cached property %j", async cached => {
  if (cached) setCurrentProperty(cached)
  await render("/")
  expect(requests.filter(r => "property" in r)).toEqual([])
  await act(async () => resolveProperties([hotel]))
  const scoped = requests.filter(r => "property" in r)
  expect(scoped.map(r => r.method)).toEqual(expect.arrayContaining([
    "kamra.today_layout.get_today_layout", "kamra.notifications.bell",
    "kamra.api.front_desk_snapshot", "kamra.dashboards.property_dashboard",
  ]))
  expect([...new Set(scoped.map(r => r.property))]).toEqual([hotel.name])
})
