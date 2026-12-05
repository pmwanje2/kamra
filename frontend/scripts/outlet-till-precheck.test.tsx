// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { expect, it, vi } from "vitest"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})

vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(),
  call: rpc,
  getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/cashierAuth", () => ({
  useCashierAuth: () => ({ withPin: (fn: (pin: string) => unknown) => fn("1234") }),
}))

it("routes outlet tills to their POS and only counts local tills in the wizard", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  document.body.appendChild(host)
  const root = createRoot(host)
  const action = "Close each till under Finance → Cashier: count the cash and record the variance."
  const items = [
    { session: "S1", source: "outlet", outlet: "Pool Bar", cashier_id: null, user_name: null, user: null },
    { session: "LOCAL", cashier_id: "Desk cashier" },
  ]
  rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.eod_session" ? {
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-24",
    property_now: "2026-11-24 23:00:00", auto_audit_with_blockers: "Hold and alert", reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: [{ key: "open_tills", title: "Open cashier tills", severity: "block", count: 2, items, action, resolve: "/cashier/sessions" }],
  } : {})
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes><Route path="/end-of-day/:property" element={<EndOfDayWizard />} /></Routes>
      </MemoryRouter>,
    ))
    const [outlet, local] = host.querySelectorAll("tbody tr")
    expect(local.textContent).toContain("Desk cashier")
    const input = local.querySelector<HTMLInputElement>('input[aria-label="Counted cash"]')!
    expect(input).toBeTruthy()
    expect(local.textContent).toContain("Count and close")
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "50")
      input.dispatchEvent(new Event("input", { bubbles: true }))
    })
    await act(async () => local.querySelector("button")!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.cashier.close_session", expect.objectContaining({
      session: "LOCAL", counted_cash: 50, pin: "1234",
    }))
    expect(outlet.querySelector("input")).toBeNull()
    expect(outlet.textContent).not.toContain("Count and close")
    expect(outlet.textContent).not.toContain("null")
    expect(outlet.textContent).toContain("Pool Bar")
    expect(outlet.textContent).toContain("Close in outlet POS")
    expect(host.querySelector('a[href="/cashier/sessions"]')).toBeNull()
    expect(host.textContent).not.toContain(action)
    expect(host.textContent).not.toContain("close the session on its row below")
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
})

it("shows unverified room postings and a cashier warning when outlet verification is unavailable", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  const posting = "Room postings could not be verified."
  const cashier = "Cashier verification pending"
  rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.eod_session" ? {
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-24",
    property_now: "2026-11-24 23:00:00", auto_audit_with_blockers: "Hold and alert", reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: [{key: "pos_room_postings", title: "Outlet bills charged to rooms", severity: "warn",
      count: 0, items: [], unverified: true, action: posting}],
    cashier_warning: {status: "Unverified", message: cashier},
  } : {})
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes><Route path="/end-of-day/:property" element={<EndOfDayWizard />} /></Routes>
      </MemoryRouter>,
    ))
    expect(host.textContent).not.toContain("Close till")
    expect(host.textContent).toContain(posting)
    expect(host.textContent).toContain("Not verified")
    expect(host.textContent).not.toContain("No outlet bills were posted to rooms today.")
    const statuses = [...host.querySelectorAll('[role="status"]')].map(node => node.textContent)
    expect(statuses).toContain("Unverified " + cashier)
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

it.each(["summary", "outlet"])("explains the %s timing difference and links to the outlet POS", async (source) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  window.kamra_erp_pos_url = "/outlet/register"
  const host = document.createElement("div")
  const root = createRoot(host)
  const checks = source === "summary"
    ? [{ key: "gl_control_tieout", summary: { status: "Balanced", in_balance: true, timing_variance: true, total_variance: 0,
        controls: [{ key: "guest", label: "Guest", status: "Balanced", subledger_balance: 0, gl_balance: 0, variance: 0 }] }, items: [], count: 0 }]
    : [{ key: "open_tills", items: [{ session: "Pool", source: "outlet" }], count: 1 }]
  rpc.mockResolvedValue({
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-25",
    property_now: "2026-11-25 01:00:00", auto_audit_with_blockers: "Hold and alert",
    reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: checks.map(check => ({ ...check, severity: "warn", title: "Check", action: "" })),
  })
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes><Route path="/end-of-day/:property" element={<EndOfDayWizard />} /></Routes>
      </MemoryRouter>,
    ))
    expect(host.textContent).toMatch(/after midnight/i)
    expect(host.querySelector('a[href="/outlet/register"]')?.textContent).toBe("Close till")
  } finally {
    await act(async () => root.unmount())
    delete window.kamra_erp_pos_url
    vi.unstubAllGlobals()
  }
})
