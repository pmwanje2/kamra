// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import AppShell from "../src/AppShell"
import AppLauncher from "../src/screens/AppLauncher"
import { setCurrentProperty } from "../src/lib/api"

const auth = vi.hoisted(() => ({ user: "staff@example.test", roles: [] as string[] }))
vi.mock("../src/lib/auth", () => ({ useAuth: () => auth }))
vi.mock("../src/lib/realtime", () => ({ useRealtime: () => {}, subscribeRealtime: () => () => {} }))

const DESK_HOME = `${import.meta.env.PROD ? "" : "http://localhost:8000"}/desk`
const MODULES = ["front-desk", "housekeeping", "operations", "fnb", "banquet", "revenue", "finance", "booking-engine", "admin"]
const hotel = { name: "Hotel", property_name: "Hotel", city: null, business_date: "2026-12-07", calendar_date: "2026-12-07" }
const host = document.createElement("div")
const open = vi.fn()
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  window.kamra_brand = { white_label: true, product: "Maximus Hotel", assistant: "Eve" }
  localStorage.clear()
  sessionStorage.clear()
  setCurrentProperty("Hotel")
  open.mockReset()
  vi.stubGlobal("open", open)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("fetch", async (url: string) => {
    const method = url.split("/").pop()
    const message = method === "kamra.api.my_properties" ? [hotel]
      : method === "kamra.api.enabled_modules" ? MODULES
      : method === "kamra.apps.my_apps" ? [] : {}
    return Response.json({ message })
  })
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  delete window.kamra_brand
  vi.unstubAllGlobals()
})

async function render(path: string, ...roles: string[]) {
  auth.roles = roles
  await act(async () => root.render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route element={<AppShell />}>
      <Route path="/apps" element={<AppLauncher />} />
      <Route path="*" element={<p>Screen</p>} />
    </Route>
  </Routes></MemoryRouter>))
}

const button = (scope: ParentNode, label: string) =>
  [...scope.querySelectorAll("button")].find(node => node.querySelector("span.text-sm, span:last-child")?.textContent === label)

it("shows a Hotel Admin the Back Office link in the admin sidebar", async () => {
  await render("/settings/general", "Hotel Admin")
  const links = [...host.querySelectorAll(`a[href="${DESK_HOME}"]`)]
  expect(links.length).toBeGreaterThan(0)
  expect(new Set(links.map(link => link.textContent))).toEqual(new Set(["Back Office"]))
  expect(host.querySelector('a[href*="/app/build"]')).toBeNull()
})

it("opens the ERP home from an Accounts Manager's launcher tile", async () => {
  await render("/apps", "Accounts Manager")
  const tile = button(host.querySelector("main")!, "Back Office")
  expect(tile, "launcher tile").toBeTruthy()
  await act(async () => tile!.click())
  expect(open).toHaveBeenCalledExactlyOnceWith(DESK_HOME, "_blank", "noreferrer")
})

it("opens the ERP home from an Accounts Manager's app switcher", async () => {
  await render("/cashier", "Accounts Manager")
  await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="Switch app"]')!.click())
  const tile = button(host.querySelector("header") ?? host, "Back Office")
  expect(tile, "switcher tile").toBeTruthy()
  await act(async () => tile!.click())
  expect(open).toHaveBeenCalledExactlyOnceWith(DESK_HOME, "_blank", "noreferrer")
})

it("shows Front Desk no ERP link", async () => {
  await render("/apps", "Front Desk")
  expect(button(host.querySelector("main")!, "Front Desk"), "launcher rendered").toBeTruthy()
  expect(host.textContent).not.toContain("Back Office")
  expect(host.querySelector(`a[href="${DESK_HOME}"]`)).toBeNull()
})

it.each(["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"])("carries the Back Office label in %s", async lang => {
  const { default: catalog } = await import(`../src/i18n/locales/${lang}.json`)
  expect(catalog["Back Office"]).toBeTruthy()
  expect(catalog["Back Office"]).not.toMatch(/frappe|kamra|erpnext/i)
})
