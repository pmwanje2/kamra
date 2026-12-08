// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom"
import { expect, it, vi } from "vitest"
import { outletTillUrl } from "../src/lib/erpBooks"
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

it.each([
  ["//elsewhere.test/pos", undefined],
  [`//${window.location.host}/pos`, undefined],
  [`${window.location.origin}//elsewhere.test`, undefined],
  [`${window.location.origin}/pos`, "/pos/open-entries?entry=S1"],
  ["javascript:alert(1)", undefined],
  ["https://elsewhere.test/pos", undefined],
  ["/pos?desk=1", "/pos/open-entries?desk=1&entry=S1"],
  ["/pos#frag", "/pos/open-entries?entry=S1"],
  ["/pos", "/pos/open-entries?entry=S1"],
])("builds a same-origin till destination from %s", (base, expected) => {
  vi.stubGlobal("kamra_erp_pos_url", base)
  try {
    expect(outletTillUrl(" S1 ")).toBe(expected)
  } finally {
    vi.unstubAllGlobals()
  }
})

const dictionaries = import.meta.glob<Record<string, string>>("../src/i18n/locales/*.json", { eager: true, import: "default" })
const tillDrillDownKeys = [
  // Till table and shared table controls
  "Cashier",
  "Business date",
  "Opened",
  "Float",
  "Transactions",
  "Cash taken",
  "Every till is closed.",
  "Search",
  "{n} of {m}",
  // Check status and acknowledgement
  "Not verified",
  "Reason",
  "Override with reason",
  "Acknowledged by {who} at {when}: {why}",
  "This blocks the audit. Fix it above, or override it with a reason - your name and the time are recorded on the audit.",
  "This blocks the audit. Reconcile the variance above, or override with an explanatory note of at least 10 characters if policy permits.",
  // Variance details and reconciliation actions
  "Timing variance",
  "Unexplained variance",
  "Outlet room charges are on the guest folio before their consolidated general ledger entry for this business date.",
  "Close till",
  "Wait for the POS merge",
  "Retry the POS merge",
  "Review the invoice posted after cutoff",
  "Check POS consolidation",
  "Accounting GL control tie-out",
  "Reconcile the control account variance in Accounting before closing the business date.",
  // GL variance FixHelp
  "How to clear this",
  "One or more hotel subledger control buckets do not match the posted general ledger balances within currency tolerance.",
  "Review the five control buckets below to identify which account has a variance.",
  "Verify any unposted invoices, unsubmitted payment entries, or manual journal entries posted to control accounts.",
  "Reconcile the ledger variance in Accounting and reload End of Day to confirm Control Tie-Out: Balanced.",
  "Only Finance or Hotel Admin may override a verified variance when property policy permits it, with an explanatory note of at least 10 characters. Unverified tie-outs cannot be overridden.",
  "Resolve",
  "Close each till under Finance → Cashier: count the cash and record the variance.",
  "Close outlet tills in the outlet POS.",
  "Close outlet tills in the outlet POS. Count and close local tills here.",
  "Close in outlet POS",
  "Count and close",
  "Counted cash",
  "Open cashier tills",
  "How to close front-desk tills",
  "A till that is still open has money in it nobody has counted. Every till should be counted and closed for the business date.",
  "Count the drawer and close the session on its row below (it asks for the counted cash).",
  "The cashier has gone home: a manager counts the drawer with the envelope and closes it.",
  "See every till and who holds it.",
  "All tills",
  "The till stays open and rolls into tomorrow with its float and takings. Variance is not recorded for tonight.",
  "Ask {assistant} to help",
  "It opens the agent with this check described. You approve what it changes.",
  "If you override:",
  "For {date}, review the open front-desk tills. Show who holds each till, its expected balance, and who should count and close it.",
  "For {date}, review the open front-desk tills (count: {n}). Show who holds each till, its expected balance, and who should count and close it."
]

it.each(["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"])("translates the till table, FixHelp, and variance details in %s", lang => {
  const dictionary = dictionaries[`../src/i18n/locales/${lang}.json`]
  expect(tillDrillDownKeys.filter(key => !dictionary[key]?.trim())).toEqual([])
})

function AssistantPrompt() {
  return <p>{useLocation().state?.prompt}</p>
}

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
        <Routes>
          <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          <Route path="/assistant" element={<AssistantPrompt />} />
        </Routes>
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
    expect.soft(host.textContent).toContain("How to close front-desk tills")
    expect(host.querySelector('a[href="/pos/open-entries"]')).toBeNull()
    const search = host.querySelector<HTMLInputElement>('input[placeholder="Search"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(search, "Desk cashier")
      search.dispatchEvent(new Event("input", { bubbles: true }))
    })
    expect(host.querySelector("tbody tr a")).toBeNull()
    expect(host.querySelector('a[href="/pos/open-entries"]')?.textContent).toContain("Close in outlet POS")
    const ask = [...host.querySelectorAll("button")].find(button => button.textContent?.startsWith("Ask "))
    await act(async () => ask!.click())
    expect(host.textContent).toContain("open front-desk tills (count: 1)")
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
})

it.each([
  { frontDeskCount: undefined, pos: "/pos", outletGuidance: true, listLink: true },
  { frontDeskCount: 500, pos: "/pos", outletGuidance: true, listLink: true },
  { frontDeskCount: 501, pos: "/pos", outletGuidance: false, listLink: false },
  { frontDeskCount: 500, pos: null, outletGuidance: true, listLink: false },
  { frontDeskCount: 500, pos: "/app/pos", outletGuidance: true, listLink: false },
])("handles a truncated till list with front_desk_count=$frontDeskCount and POS $pos", async ({ frontDeskCount, pos, outletGuidance, listLink }) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("kamra_erp_pos_url", pos)
  const host = document.createElement("div")
  const root = createRoot(host)
  const items = Array.from({ length: 500 }, (_, i) => ({ session: `DESK-${i}` }))
  rpc.mockResolvedValue({
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-24",
    property_now: "2026-11-24 23:00:00", auto_audit_with_blockers: "Hold and alert",
    reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: [{ key: "open_tills", title: "Open cashier tills", severity: "block", count: 501, truncated: true,
      items, action: "Close each till under Finance → Cashier: count the cash and record the variance.",
      resolve: "/cashier/sessions", ...(frontDeskCount === undefined ? {} : { front_desk_count: frontDeskCount, outlet_count: 501 - frontDeskCount }) }],
  })
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes>
          <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          <Route path="/assistant" element={<AssistantPrompt />} />
        </Routes>
      </MemoryRouter>,
    ))
    const guidance = [...host.querySelectorAll("p")].find(p => p.textContent?.includes("Close outlet tills in the outlet POS."))
    expect(Boolean(guidance)).toBe(outletGuidance)
    expect(host.querySelector('a[href="/cashier/sessions"]')?.textContent).toContain("Resolve")
    if (listLink) {
      expect(guidance?.querySelector('a[href="/pos/open-entries"]')?.textContent).toContain("Close in outlet POS")
    } else {
      expect(guidance?.querySelector("a")).toBeFalsy()
      expect(host.querySelector('a[href*="/open-entries"]')).toBeNull()
    }
    const ask = [...host.querySelectorAll("button")].find(button => button.textContent?.startsWith("Ask "))
    await act(async () => ask!.click())
    if (frontDeskCount === undefined) {
      expect(host.textContent).toContain("For 2026-11-24, review the open front-desk tills.")
      expect(host.textContent).not.toMatch(/500|501|count:/)
    } else {
      expect(host.textContent).toContain(`open front-desk tills (count: ${frontDeskCount})`)
    }
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

it.each([null, "/cashier/sessions"])("omits cashier navigation for an outlet-only check with resolve %s", async resolve => {
  vi.stubGlobal("kamra_erp_pos_url", "/app/pos")
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  rpc.mockResolvedValue({
    property: "Hotel", business_date: "2026-11-24", server_date: "2026-11-24",
    property_now: "2026-11-24 23:00:00", auto_audit_with_blockers: "Hold and alert",
    reports: [], acknowledgements: [], steps: [], sessions: [],
    checks: [{ key: "open_tills", title: "Open cashier tills", severity: "block", count: 1,
      items: [{ session: "S1", source: "outlet" }], resolve }],
  })
  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={["/end-of-day/Hotel"]}>
        <Routes><Route path="/end-of-day/:property" element={<EndOfDayWizard />} /></Routes>
      </MemoryRouter>,
    ))
    expect(host.textContent).toContain("Close in outlet POS")
    expect.soft(host.querySelector("tbody tr a")).toBeNull()
    expect.soft(host.textContent).not.toContain("Count and close local tills here")
    expect.soft(host.textContent).not.toContain("How to close front-desk tills")
    expect.soft(host.querySelector('a[href="/cashier/sessions"]')).toBeNull()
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
    subledger_balance: 100, gl_balance: 100 + timing + unexplained, variance: timing + unexplained }
  const items = test.reason ? [{ till: "Pool Bar 12", pos_invoice: "POS-1", reason: test.reason, amount: 42 }] : []
  if (test.extraReason) items.push({ till: "Lobby", pos_invoice: "POS-2", reason: test.extraReason, amount: 10 })
  const summary = test.redacted ? {
    status: "Variance", variance_kind: test.kind, override_allowed: false,
    reconciling_items: [{ till: "Register 1", outlet: "Pool Bar 12", reason: test.reason }],
  } : { ok: true, status: "Variance", in_balance: false, currency: "USD", precision: 2,
    total_variance: Math.abs(control.variance), variance_kind: test.kind, timing_variance: timing,
    unexplained_variance: unexplained, override_allowed: test.allowed, tolerance: 0,
    controls: [control, ...["guest_ledger", "guest_advance_received", "room_tax_revenue", "city_ledger_ar"].map(key =>
      ({key, label: key, status: "Balanced", subledger_balance: 0, gl_balance: 0, variance: 0}))],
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
        <Routes>
          <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          <Route path="/assistant" element={<AssistantPrompt />} />
        </Routes>
      </MemoryRouter>,
    ))
    if (timing) {
      if (test.kind === "mixed") expect(host.textContent).toMatch(/Timing variance[^0-9]*42/)
      expect(host.textContent).toContain("Pool Bar 12")
      expect(host.textContent).toContain(test.instruction)
    }
    if (test.redacted) {
      expect(host.textContent).not.toContain("Finance or Hotel Admin can override")
      expect(host.textContent).not.toContain("Unexplained variance")
    } else if (test.kind === "mixed" || test.kind === "unexplained") {
      expect(host.textContent).toMatch(new RegExp("Unexplained variance[^0-9]*" + unexplained))
    }
    const closeTill = [...host.querySelectorAll("a")].find(a => a.textContent === "Close till")
    expect(closeTill?.getAttribute("href")).toBe(test.link ? test.url + "/open-entries?entry=Pool+Bar+12" : undefined)
    expect(host.textContent?.includes("Override with reason")).toBe(
      test.kind === "unexplained" && test.allowed ||
      !test.extraReason && (test.reason === cutoff || test.reason === "later_posting_date_unconsolidated"),
    )
    if (test.kind === "mixed") {
      const ask = [...host.querySelectorAll("button")].find(b => b.textContent?.includes("Ask"))!
      await act(async () => ask.click())
      expect(host.textContent).toContain("unexplained variance of USD 7.00")
    }
  } finally {
    await act(async () => root.unmount())
    delete window.kamra_erp_pos_url
    vi.unstubAllGlobals()
  }
})
