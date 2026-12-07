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
  vi.stubGlobal("kamra_erp_pos_url", "/pos")
  const action = "Close each till under Finance → Cashier: count the cash and record the variance."
  const items = [
    { session: "POS-OPE-2026-00016", source: "outlet", outlet: "Pool Bar", cashier_id: null, user_name: null, user: null },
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
    expect(host.textContent).not.toContain("Timing difference")
    expect(host.textContent).not.toContain("Timing variance")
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
    expect.soft(outlet.querySelector("a")?.getAttribute("href")).toBe("/pos/open-entries?entry=POS-OPE-2026-00016")
    expect.soft([...host.querySelectorAll('a[href="/cashier/sessions"]')].some(a => a.textContent?.includes("Resolve"))).toBe(true)
    expect(host.textContent).not.toContain(action)
    expect(host.textContent).toContain("close the session on its row below")
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
})

it("omits cashier navigation for an outlet-only check", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  rpc.mockResolvedValue({
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-24",
    property_now: "2026-11-24 23:00:00", auto_audit_with_blockers: "Hold and alert",
    reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: [{ key: "open_tills", title: "Open cashier tills", severity: "block", count: 1,
      items: [{ session: "S1", source: "outlet" }], resolve: null }],
  })
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes><Route path="/end-of-day/:property" element={<EndOfDayWizard />} /></Routes>
      </MemoryRouter>,
    ))
    expect(host.textContent).toContain("Close in outlet POS")
    expect(host.querySelector('a[href="/cashier/sessions"]')).toBeNull()
  } finally {
    await act(async () => root.unmount())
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

const cutoff = "consolidated_after_as_of_date"
const cases = [
  { reason: cutoff, url: "", link: false, instruction: "Review the invoice posted after cutoff", kind: "timing", allowed: false },
  { reason: cutoff, extraReason: "open_till", url: "", link: false, instruction: "Close till", kind: "timing", allowed: false },
  { reason: "open_till", url: "", link: false, instruction: "Close till", kind: "mixed", allowed: true },
  { reason: "open_till", redacted: true, url: "", link: false, instruction: "Close till", kind: "timing", allowed: false },
  { reason: "open_till", url: "/outlet/register", link: true, instruction: "Close till", kind: "timing", allowed: false },
  { reason: "open_till", url: "", link: false, instruction: "Close till", kind: "timing", allowed: true },
  { reason: "later_posting_date_unconsolidated", url: "/app/pos", link: false, instruction: "Close till", kind: "timing", allowed: false },
  { reason: "merge_queued", url: "/outlet/register", link: false, instruction: "Wait for the POS merge", kind: "mixed", allowed: false },
  { reason: "merge_failed", url: "/outlet/register", link: false, instruction: "Retry the POS merge", kind: "timing", allowed: false },
  { reason: "", url: "", link: false, instruction: "", kind: "unexplained", allowed: false },
  { reason: "", url: "", link: false, instruction: "", kind: "unexplained", allowed: true },
]
it.each(cases)("shows the v8 action for $reason / $kind (POS $url, override $allowed)", async test => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  window.kamra_erp_pos_url = test.url
  const host = document.createElement("div")
  const root = createRoot(host)
  const timing = test.reason ? -42 : 0
  const unexplained = test.kind === "timing" ? 0 : 7
  const control = { key: "guest_ledger_clearing", label: "Guest Ledger Clearing", status: "Variance",
    subledger_balance: 100 + timing + unexplained, gl_balance: 100, variance: timing + unexplained }
  const items = test.reason ? [{ till: "Pool Bar 12", pos_invoice: "POS-1", reason: test.reason, amount: 42 }] : []
  if (test.extraReason) items.push({ till: "Lobby", pos_invoice: "POS-2", reason: test.extraReason, amount: 10 })
  const summary = test.redacted ? {
    status: "Variance", variance_kind: test.kind, override_allowed: false,
    reconciling_items: [{ till: "Register 1", outlet: "Pool Bar 12", reason: test.reason }],
  } : { ok: true, status: "Variance", in_balance: false, currency: "USD", precision: 2,
    total_variance: Math.abs(control.variance), variance_kind: test.kind, timing_variance: timing,
    unexplained_variance: unexplained, override_allowed: test.allowed, controls: [control],
    reconciling_items: items }
  rpc.mockResolvedValue({
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-25",
    property_now: "2026-11-25 01:00:00", auto_audit_with_blockers: "Hold and alert",
    reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: [{ key: "gl_control_tieout", summary, severity: "block", title: "GL tie-out",
      action: "Reconcile", items: [control], count: 1, can_override_gl_variance: !test.redacted }],
  })
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes><Route path="/end-of-day/:property" element={<EndOfDayWizard />} /></Routes>
      </MemoryRouter>,
    ))
    if (timing) {
      if (!test.redacted) expect(host.textContent).toMatch(/Timing variance[^0-9]*42/)
      expect(host.textContent).toMatch(/guest folio/i)
      expect(host.textContent).toContain("Pool Bar 12")
      expect(host.textContent).toContain(test.instruction)
    }
    if (test.redacted) {
      expect(host.textContent).not.toContain("Finance or Hotel Admin can override")
      expect(host.textContent).not.toContain("Unexplained variance")
    } else {
      expect(host.textContent).toMatch(new RegExp("Unexplained variance[^0-9]*" + unexplained))
    }
    const closeTill = [...host.querySelectorAll("a")].find(a => a.textContent === "Close till")
    expect(closeTill?.getAttribute("href")).toBe(test.link ? test.url + "/open-entries?entry=Pool%20Bar%2012" : undefined)
    expect(host.textContent?.includes("Override with reason")).toBe(
      test.kind === "unexplained" && test.allowed ||
      !test.extraReason && (test.reason === cutoff || test.reason === "later_posting_date_unconsolidated"),
    )
  } finally {
    await act(async () => root.unmount())
    delete window.kamra_erp_pos_url
    vi.unstubAllGlobals()
  }
})
