// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { Link, MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import EndOfDay from "../src/screens/EndOfDay"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"

const { overview, session, acknowledge, progress, run, history, csv } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { history: vi.fn(async (_property: string) => [] as Record<string, unknown>[]), csv: vi.fn(), overview: vi.fn(), session: vi.fn(), acknowledge: vi.fn(), progress: vi.fn(), run: vi.fn() }
})
vi.mock("../src/lib/eod", async (original) => ({
  ...await original<typeof import("../src/lib/eod")>(),
  eodOverview: overview, auditHistory: history,
  eodSession: session, eodAcknowledge: acknowledge, eodProgress: progress, runNightAudit: run,
}))
vi.mock("../src/lib/csv", () => ({ downloadCsv: csv }))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ user: "desk@example.test" }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({}) }))

expect.extend({
  toBeDisabled(button: HTMLButtonElement) {
    return { pass: button.matches(":disabled"), message: () => "Expected the audit action to be disabled" }
  },
})

let root: ReturnType<typeof createRoot>
const host = document.createElement("div")
async function renderWizard(count: number, canOverride: boolean, severity: "block" | "info" = "block", summary?: object, fields: object = {}) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  const check = { key: "gl_control_tieout", title: "Accounting GL control tie-out", action: "Reconcile",
    severity, count, summary, ...fields, items: [], can_override_gl_variance: canOverride }
  const state = { property: "", business_date: "2026-11-24", server_date: "2026-11-24", property_now: "2026-11-24 23:00",
    checks: [check], acknowledgements: [], sessions: [], auto_audit_with_blockers: "Hold and alert" }
  session.mockResolvedValue(state)
  acknowledge.mockImplementation(async (_property, key, note) => {
    session.mockResolvedValue({ ...state, acknowledgements: [{ key, note, by: "Finance", gl_variance_override: true, count, title: check.title }] })
  })
  run.mockResolvedValue({})
  await act(async () => root.render(<MemoryRouter><EndOfDayWizard /></MemoryRouter>))
  return button(/^Close /)
}

function button(label: RegExp) {
  const match = [...host.querySelectorAll("button")].find(b => label.test(b.textContent ?? ""))
  if (!match) throw new Error(`Missing button ${label}`)
  return match
}

async function clickCloseAndConfirm(closeBtn: HTMLButtonElement) {
  await act(async () => closeBtn.click())
  await act(async () => button(/^Confirm & Close /).click())
}

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})

it("disables Close and identifies the override owner at the action for Front Desk", async () => {
  const close = await renderWizard(1, false)
  expect(close).toBeDisabled()
  await act(async () => close.click())
  expect(run).not.toHaveBeenCalled()
  const guidance = document.getElementById(close.getAttribute("aria-describedby") ?? "")
  expect(guidance?.textContent).toMatch(/Finance or Hotel Admin/)
  expect(guidance!.closest("[hidden], details:not([open])")).toBeNull()
  expect(getComputedStyle(guidance!).display).not.toBe("none")
})

it.each([
  ["bridge fingerprint", { fingerprint: "displayed" }],
  ["legacy control digest", { expected_evidence: "displayed" }],
] as const)("submits the displayed %s with the Finance override", async (_source, evidence) => {
  const close = await renderWizard(1, true, "block", { status: "Variance" }, evidence)
  const reason = host.querySelector<HTMLInputElement>('input[placeholder="Reason"]')!
  const note = "Finance reviewed the variance"
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(reason, note)
    reason.dispatchEvent(new Event("input", { bubbles: true }))
  })
  await act(async () => button(/Override with reason/).click())
  expect(acknowledge).toHaveBeenCalledWith("", "gl_control_tieout", note, "displayed", "2026-11-24")
  await clickCloseAndConfirm(close)
  expect(run).toHaveBeenCalledOnce()
})

it.each([
  ["balanced", "block"],
  ["not enabled", "info"],
] as const)("allows Front Desk to close when the GL check is %s", async (_state, severity) => {
  const close = await renderWizard(0, false, severity)
  expect(close).not.toBeDisabled()
  expect(close.getAttribute("aria-describedby")).toBeNull()
  expect(document.getElementById("audit-blocker-owner")).toBeNull()
  await clickCloseAndConfirm(close)
  expect(run).toHaveBeenCalledOnce()
})

it("shows a Finance reminder and a currency-specific FX desk link without disabling Close", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  const message = "Finance must approve a new USD→UGX book rate before 2026-11-25"
  session.mockResolvedValue({
    property: "", business_date: "2026-11-24", server_date: "2026-11-24", property_now: "2026-11-24 23:00",
    checks: [{ key: "fx_expiry", title: "Settlement book rates", severity: "warn", count: 1,
      items: [{ currency: "USD", home_currency: "UGX", next_business_date: "2026-11-25",
        valid_through: "2026-11-24", message }] }],
    acknowledgements: [], sessions: [], auto_audit_with_blockers: "Hold and alert",
  })
  await act(async () => root.render(<MemoryRouter><EndOfDayWizard /></MemoryRouter>))
  expect(host.querySelector('a[href="/cashier/fx?currency=USD"]')?.textContent).toBe("USD")
  expect(host.textContent).toContain(message)
  expect(host.textContent).toContain("How to clear this")
  expect(button(/^Close /)).not.toBeDisabled()
})

it("closes using the persisted approval without submitting a fresh approval", async () => {
  const close = await renderWizard(1, true, "block", {
    status: "Variance", variance_kind: "timing", override_allowed: false,
    reconciling_items: [{ reason: "consolidated_after_as_of_date", pos_invoice: "POS-1", sales_invoice: "SI-1" }],
  })
  const note = "Finance verified the invoice posted after cutoff"
  const reason = host.querySelector<HTMLInputElement>('input[placeholder="Reason"]')
  expect(reason).toBeTruthy()
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(reason, note)
    reason!.dispatchEvent(new Event("input", { bubbles: true }))
  })
  await act(async () => button(/Override with reason/).click())
  await clickCloseAndConfirm(close)
  expect(run).toHaveBeenCalledWith("", { business_date: "2026-11-24", expected_business_date: "2026-11-24", acknowledge: ["gl_control_tieout"], note })
})

it.each([
  { canOverride: false, hasRole: false, tillSeverity: "warn", disabled: false },
  { canOverride: false, hasRole: true, tillSeverity: "warn", disabled: true },
  { canOverride: true, hasRole: true, tillSeverity: "warn", disabled: false },
  { canOverride: true, hasRole: true, tillSeverity: "block", disabled: true },
])("checks closing authority and open till policy for a saved cutoff ($canOverride, assigned role $hasRole, $tillSeverity)", async test => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  const note = "Finance verified the posting date"
  session.mockResolvedValue({
    property: "", business_date: "2026-11-24", server_date: "2026-11-25", property_now: "2026-11-25 02:00",
    checks: [
      { key: "gl_control_tieout", title: "GL tie-out", action: "Reconcile", severity: "block", count: 1,
        items: [], fingerprint: "displayed", can_override_gl_variance: test.canOverride, has_cutoff_close_role: test.hasRole, summary: { status: "Variance", variance_kind: "timing",
          reconciling_items: [{ reason: "later_posting_date_unconsolidated", till: "Register 1" }] } },
      { key: "open_tills", title: "Open tills", action: "Review", severity: test.tillSeverity, count: 1, items: [] },
    ],
    acknowledgements: [{ key: "gl_control_tieout", note, gl_variance_override: !test.hasRole || test.canOverride, evidence: "abcdef0123456789", by: "Finance", count: 1, title: "GL tie-out" }],
    sessions: [], auto_audit_with_blockers: "Hold and alert",
  })
  run.mockResolvedValue({})
  await act(async () => root.render(<MemoryRouter><EndOfDayWizard /></MemoryRouter>))
  const close = button(/^Close /)
  expect(close.disabled).toBe(test.disabled)
  if (!test.canOverride && test.disabled) {
    expect(document.getElementById(close.getAttribute("aria-describedby") ?? "")?.textContent)
      .toContain(test.hasRole ? "only when property policy allows it" : "Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed.")
  }
  if (test.disabled) {
    await act(async () => close.click())
    expect(run).not.toHaveBeenCalled()
  } else {
    await clickCloseAndConfirm(close)
    expect(run).toHaveBeenCalledWith("", { business_date: "2026-11-24", expected_business_date: "2026-11-24", acknowledge: ["gl_control_tieout", "open_tills"], note, expected_evidence: "displayed" })
  }
})

it.each(["open_tills", "open_pos_bills"])("keeps an unverified %s under Needs you", async key => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  const warning = "Outlet verification unavailable. Figures shown are partial."
  session.mockResolvedValue({
    property: "", business_date: "2026-11-24", server_date: "2026-11-24", property_now: "2026-11-24 23:00",
    checks: [{ key, title: key, severity: "block", count: 0, items: [], unverified: true, action: warning }],
    acknowledgements: [], sessions: [], auto_audit_with_blockers: "Hold and alert",
  })
  await act(async () => root.render(<MemoryRouter><EndOfDayWizard /></MemoryRouter>))
  const needs = [...host.querySelectorAll("h2")].find(h => h.textContent === "Needs you")?.closest("section")
  expect(needs?.textContent).toContain(warning)
  expect(needs?.textContent).not.toContain("Override with reason")
  expect(needs?.textContent).not.toMatch(/Every till is closed|Every outlet bill is settled/)
  const summary = [...host.querySelectorAll("span")].find(el => el.textContent === "0 of 1 checks clear")?.parentElement
  expect(summary?.textContent).not.toMatch(/override/i)
  expect(summary?.textContent).toMatch(/restore outlet verification/i)
  expect(host.textContent).not.toContain("Everything is clear")
  expect(button(/^Close /)).toBeDisabled()
})

it.each([
  ["open_tills", 0, "Not verified", "0"],
  ["open_pos_bills", 0, "0", "Not verified"],
  ["open_tills", 3, "3 (partial)", "3"],
  ["open_pos_bills", 3, "3", "3 (partial)"],
])("marks only the unverified %s count when the local count is %i", async (key, count, cashiers, bills) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  overview.mockResolvedValue([{
    property: "Hotel", property_name: "Hotel", business_date: "2026-11-24", property_now: "2026-11-24 23:00",
    arrivals_pending: 0, departures_pending: 0, open_cashiers: count, open_pos_bills: count, blockers: 1,
    unverified_checks: [{ key, unverified: true, severity: "block", action: "Outlet offline" }],
  }])
  await act(async () => root.render(<MemoryRouter><EndOfDay /></MemoryRouter>))
  const value = (label: string) => [...host.querySelectorAll("div")].find(el => el.textContent === label)?.nextElementSibling?.textContent
  expect(value("Open cashiers")).toBe(cashiers)
  expect(value("Open POS bills")).toBe(bills)
})

it("shows explained invoice pairs at property precision", async () => {
  const controls = ["guest_ledger", "guest_advance_received", "guest_ledger_clearing", "room_tax_revenue", "city_ledger_ar"].map(key => {
    const amount = key === "guest_ledger_clearing" ? 4.125 : 0
    return {key, label: key, subledger_balance: amount, gl_balance: 0, variance: -amount, status: amount ? "Variance" : "Balanced"}
  })
  await renderWizard(0, false, "block", { status: "Balanced", in_balance: true, currency: "KWD", precision: 3,
    controls, tolerance: 0, total_variance: 4.125, category: 3, fingerprint: "proof", reconciliation: "explained",
    reconciled_timing: {proof: "P", fingerprint: "proof", amount: 4.125,
      items: [{ pos_invoice: "POS-1", consolidated_invoice: "SI-1", amount: 4.125 }]} })
  for (const text of ["Explained: consolidated after cutoff", "POS-1", "SI-1", "4.125"]) expect(host.textContent).toContain(text)
})

it("shows Close when balanced reconciled timing omits items", async () => {
  const close = await renderWizard(0, false, "block", { status: "Balanced", in_balance: true },
    { reconciled_timing: {} })
  expect(close.disabled).toBe(false)
})

it("shows the live approval evidence and remedy", async () => {
  await renderWizard(1, true, "block", { status: "Variance", override_allowed: false },
    { category: "1b", remedy: "Review Pool till", fingerprint: "abcdef0123456789", approvable: true })
  for (const text of ["1b", "Review Pool till", "abcdef0123456789"]) expect(host.textContent).toContain(text)
  expect(button(/Override with reason/)).toBeTruthy()
})

it("keeps an explained balanced cutoff eligible for close", async () => {
  const close = await renderWizard(0, false, "block", { status: "Balanced", in_balance: true, variance_kind: "timing",
    reconciling_items: [{ reason: "consolidated_after_as_of_date" }] }, { category: 3, reconciled_timing: { items: [] } })
  expect(close.disabled).toBe(false)
})

it("directs a cutoff awaiting approval to Step 4", async () => {
  const close = await renderWizard(1, false, "block", { status: "Variance", variance_kind: "timing",
    reconciling_items: [{ reason: "consolidated_after_as_of_date" }] })
  expect(document.getElementById(close.getAttribute("aria-describedby") ?? "")?.textContent).toContain("approve the GL tie-out override in Step 4")
})

it.each([true, false])("shows the Step 4 owner for category 2 when caller can approve: %s", async canApprove => {
  const close = await renderWizard(1, canApprove, "block", { status: "Variance" }, { approvable: true, category: "2" })
  expect(document.getElementById(close.getAttribute("aria-describedby") ?? "")?.textContent).toContain("approve the GL tie-out override in Step 4")
})

it("keeps the typed reason and server refusal after an approval refresh", async () => {
  await renderWizard(1, true)
  const note = "Finance reviewed this invoice"
  const reason = host.querySelector<HTMLInputElement>('input[placeholder="Reason"]')!
  const refusal = "[HSP-NA-GL-003] The variance changed."
  acknowledge.mockRejectedValueOnce({ status: 417, body: JSON.stringify({ exception: "ValidationError: " + refusal }) })
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(reason, note)
    reason.dispatchEvent(new Event("input", { bubbles: true }))
  })
  await act(async () => button(/Override with reason/).click())
  expect(session).toHaveBeenCalledTimes(2)
  expect.soft(host.textContent).toContain(refusal)
  expect(host.textContent).toContain("Review the five control buckets below")
  expect(reason.value).toBe(note)
})

it("keeps the close refusal visible after reloading the session", async () => {
  const close = await renderWizard(0, false)
  const refusal = "[HSP-NA-GL-003] Review the current variance."
  run.mockRejectedValueOnce({ status: 417, body: JSON.stringify({ exception: "ValidationError: " + refusal }) })
  await clickCloseAndConfirm(close)
  expect(session).toHaveBeenCalledTimes(2)
  expect(host.textContent).toContain(refusal)
  expect(host.textContent).toContain("Review the five control buckets below")
})

it("explains when property policy disables a category 2 override", async () => {
  const close = await renderWizard(1, false, "block", { status: "Variance" },
    { category: "2", approvable: true, gl_override_policy_enabled: false })
  expect(close.disabled).toBe(true)
  expect(document.getElementById("audit-blocker-owner")?.textContent).toContain("Variance overrides are disabled for this property.")
})

it("closes without saving unchanged progress", async () => {
  const close = await renderWizard(0, false)
  progress.mockRejectedValue(new Error("progress unavailable"))
  await clickCloseAndConfirm(close)
  expect(progress).not.toHaveBeenCalled()
  expect(run).toHaveBeenCalledWith("", { business_date: "2026-11-24", expected_business_date: "2026-11-24" })
})

it("formats and exports the selected history property's posted amounts on a fresh session", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const locales = {
    "Dollar Hotel": { currency: "USD", currency_symbol: "$", decimals: 2, locale: "en-US" },
    "Dinar Hotel": { currency: "KWD", currency_symbol: "€", decimals: 3, locale: "en-GB" },
  }
  vi.stubGlobal("fetch", vi.fn(async (_url, init) => {
    const property = JSON.parse(init.body).property as keyof typeof locales
    return new Response(JSON.stringify({ message: locales[property] }))
  }))
  overview.mockResolvedValue(Object.keys(locales).map(property => ({
    property, property_name: property, business_date: "2026-12-06", property_now: "2026-12-08 02:00",
    arrivals_pending: 0, departures_pending: 0, open_cashiers: 0, open_pos_bills: 0, blockers: 0,
  })))
  history.mockImplementation(async property => [{
    name: property + "-run", business_date: "2026-12-06", status: "Completed", amount_posted: 42.125,
    room_charges_posted: 1, no_shows_flagged: 0, has_pack: true,
  }])
  document.body.append(host)
  root = createRoot(host)
  await act(async () => root.render(<MemoryRouter><EndOfDay /></MemoryRouter>))
  const select = host.querySelector("select")!
  await act(async () => {
    select.value = "Dinar Hotel"
    select.dispatchEvent(new Event("change", { bubbles: true }))
  })
  expect(history).toHaveBeenLastCalledWith("Dinar Hotel", 60, "", "")
  expect.soft(host.querySelector("table")?.textContent).toContain("42.125")
  expect.soft(host.querySelector("thead")?.textContent).toContain("Posted KWD")
  await act(async () => button(/Export CSV/).click())
  expect(csv).toHaveBeenCalledWith("night-audits-Dinar Hotel", expect.arrayContaining(["Posted KWD"]), expect.any(Array))
})

it("saves manager notes against the date reviewed before close", async () => {
  const close = await renderWizard(0, false)
  const field = host.querySelector("textarea")!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, "Late checkout")
    field.dispatchEvent(new Event("input", { bubbles: true }))
  })
  await clickCloseAndConfirm(close)
  expect(progress).toHaveBeenCalledWith("", { notes: "Late checkout", business_date: "2026-11-24" })
})

async function renderHistory(localeResponse: () => Promise<Response>, canRecover = false) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("fetch", localeResponse)
  overview.mockResolvedValue([{ property: "Hotel", property_name: "Hotel", business_date: "2026-12-06",
    property_now: "2026-12-07 02:00", stuck_date: { business_date: "2026-12-06" }, can_recover: canRecover }])
  history.mockResolvedValue([{ name: "Run", business_date: "2026-12-06", status: "Completed", amount_posted: 4.125 }])
  document.body.append(host)
  root = createRoot(host)
  await act(async () => root.render(<MemoryRouter><EndOfDay /></MemoryRouter>))
}

const kuwaitiLocale = async () => new Response(JSON.stringify({ message: { currency: "KWD", decimals: 3 } }))

it.each([0, 1])("disables export while date field %i is reloading", async index => {
  await renderHistory(kuwaitiLocale)
  expect(button(/Export CSV/).disabled).toBe(false)
  let finish!: (rows: []) => void
  history.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const field = host.querySelectorAll("input[type=date]")[index]
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, "2026-12-07")
    field.dispatchEvent(new Event("change", { bubbles: true }))
  })
  expect(history).toHaveBeenLastCalledWith("Hotel", 400, ...(index ? ["", "2026-12-07"] : ["2026-12-07", ""]))
  expect(button(/Export CSV/).disabled).toBe(true)
  expect(host.querySelector("tbody")?.textContent).toContain("Loading…")
  await act(async () => finish([]))
  expect(host.querySelector("tbody")?.textContent).toContain("No audits found.")
})

it.each([true, false])("shows the recovery action according to recovery permission %s", async allowed => {
  await renderHistory(kuwaitiLocale, allowed)
  expect(host.textContent).toContain("Date stuck")
  expect([...host.querySelectorAll("button")].some(b => b.textContent === "Advance date")).toBe(allowed)
})

it("lets the operator retry a failed history currency lookup", async () => {
  let available = false
  await renderHistory(async () => available ? kuwaitiLocale() : new Response("Currency lookup unavailable", { status: 417 }))
  expect(button(/Export CSV/).disabled).toBe(true)
  expect(host.querySelector('[role="alert"]')?.textContent).toMatch(/currency/i)
  available = true
  await act(async () => button(/retry/i).click())
  expect(host.querySelector("thead")?.textContent).toContain("Posted KWD")
  expect(button(/Export CSV/).disabled).toBe(false)
})

it("preserves the typed handover after a failed save and retries it on Close", async () => {
  const close = await renderWizard(0, false)
  const field = host.querySelector("textarea")!
  progress.mockRejectedValueOnce(new Error("Save failed"))
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, "Late arrival expected")
    field.dispatchEvent(new Event("input", { bubbles: true }))
  })
  await clickCloseAndConfirm(close)
  expect(run).not.toHaveBeenCalled()
  expect(field.value).toBe("Late arrival expected")
  await clickCloseAndConfirm(close)
  expect(progress).toHaveBeenCalledTimes(2)
  expect(run).toHaveBeenCalledOnce()
})

const openSession = { property: "A", business_date: "2026-12-06", server_date: "2026-12-07",
  property_now: "2026-12-07 02:00", auto_audit_with_blockers: "Hold and alert", checks: [], acknowledgements: [], sessions: [] }

async function renderRoutedWizard() {
  run.mockResolvedValue({})
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  await act(async () => root.render(<MemoryRouter initialEntries={["/eod/A"]}>
    <Link to="/eod/A?audit=PAST">Past audit</Link>
    <Link to="/eod/B">Switch hotel</Link>
    <Routes><Route path="/eod/:property" element={<EndOfDayWizard />} /></Routes>
  </MemoryRouter>))
}

it.each([false, true])("blocks stale actions while switching hotels (GL blocker %s)", async variance => {
  let resolveB!: (s: object) => void
  session.mockImplementation((p) => p === "B" ? new Promise(resolve => { resolveB = resolve }) :
    Promise.resolve({ ...openSession, checks: variance ? [{ key: "gl_control_tieout", title: "GL", action: "Review",
      count: 1, items: [], severity: "block", can_override_gl_variance: true }] : [] }))
  await renderRoutedWizard()
  expect(host.querySelector("textarea")).toBeTruthy()
  if (variance) expect(button(/Override with reason/)).toBeTruthy()
  else expect(button(/^Close /).disabled).toBe(false)
  await act(async () => host.querySelector<HTMLAnchorElement>('a[href="/eod/B"]')!.click())
  expect(session).toHaveBeenLastCalledWith("B", null)
  expect(host.textContent).toContain("Preparing the night audit")
  expect(host.querySelector("textarea:not(:disabled)")).toBeNull()
  expect([...host.querySelectorAll("button:not(:disabled)")].some(b => /Close |Override with reason/.test(b.textContent!))).toBe(false)
  expect(run).not.toHaveBeenCalled()
  expect(progress).not.toHaveBeenCalled()
  expect(acknowledge).not.toHaveBeenCalled()
  await act(async () => resolveB({ ...openSession, property: "B", business_date: "2026-12-07" }))
  await clickCloseAndConfirm(button(/^Close /))
  expect(run).toHaveBeenCalledWith("B", { business_date: "2026-12-07", expected_business_date: "2026-12-07" })
})

it.each([false, true])("requires session recovery permission for Advance date (%s)", async allowed => {
  session.mockResolvedValue({ ...openSession, stuck_date: { business_date: openSession.business_date }, can_recover: allowed })
  await renderRoutedWizard()
  expect(host.textContent).toContain("Date stuck")
  expect([...host.querySelectorAll("button")].some(b => b.textContent === "Advance date")).toBe(allowed)
})

it("identifies a replay as already closed and reports the current open date", async () => {
  session.mockImplementation((_p, audit) => Promise.resolve({ ...openSession, audit, ran: !!audit }))
  await renderRoutedWizard()
  run.mockResolvedValue({ already_ran: true, audit: "Prior audit", next_business_date: "2026-12-09",
    room_charges_posted: 3, amount_posted: 420 })
  await clickCloseAndConfirm(button(/^Close /))
  expect(host.textContent).toMatch(/already closed/i)
  expect(host.textContent).toMatch(/09 Dec|Dec 09/)
  expect(host.textContent).not.toMatch(/Posted 3 room nights/)
})

it("discards a late open session after selecting a historical audit at the same hotel", async () => {
  let finishOpen!: (state: object) => void
  session.mockImplementation((_property, audit) => audit
    ? Promise.resolve({ ...openSession, business_date: "2026-12-01", audit, ran: true })
    : new Promise(resolve => { finishOpen = resolve }))
  await renderRoutedWizard()
  await act(async () => host.querySelector<HTMLAnchorElement>('a[href*="audit=PAST"]')!.click())
  expect(host.querySelector("h1")?.textContent).toMatch(/closed/i)
  await act(async () => finishOpen(openSession))
  expect(host.querySelector("h1")?.textContent).toMatch(/closed/i)
  expect(host.querySelector("textarea")).toBeNull()
})

it("locks manager notes while Close awaits the reviewed note save", async () => {
  const close = await renderWizard(0, false)
  const field = host.querySelector("textarea")!
  let finish!: () => void
  progress.mockImplementation(() => new Promise<void>(resolve => { finish = resolve }))
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, "Hand over room 21")
    field.dispatchEvent(new Event("input", { bubbles: true }))
  })
  await clickCloseAndConfirm(close)
  expect(field.readOnly || field.disabled).toBe(true)
  expect(run).not.toHaveBeenCalled()
  await act(async () => finish())
  expect(run).toHaveBeenCalledOnce()
})

it("locks bulk checkout and till closure during Close", async () => {
  session.mockResolvedValue({ ...openSession, checks: [
    { key: "departures_due", title: "Departures", action: "Review departures", count: 1, severity: "warn", items: [{ reservation: "R1", balance: 0 }] },
    { key: "open_tills", title: "Tills", action: "Review tills", count: 1, severity: "warn", items: [{ session: "T1" }] },
  ] })
  await renderRoutedWizard()
  const cash = host.querySelector<HTMLInputElement>('input[aria-label="Counted cash"]')!
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(cash, "10")
    cash.dispatchEvent(new Event("input", { bubbles: true }))
  })
  const actions = [button(/Quick check out/), button(/Count and close/)]
  expect(actions.map(action => action.disabled)).toEqual([false, false])
  let finish!: (result: object) => void
  run.mockImplementation(() => new Promise(resolve => { finish = resolve }))
  await clickCloseAndConfirm(button(/^Close /))
  expect(run).toHaveBeenCalledOnce()
  expect(actions.map(action => action.disabled)).toEqual([true, true])
  await act(async () => finish({}))
})

it("shows Front Desk replay counts without monetary amounts", async () => {
  session.mockImplementation((_property, audit) => Promise.resolve({ ...openSession, audit, ran: !!audit, currency: "USD" }))
  await renderRoutedWizard()
  run.mockResolvedValue({ already_ran: true, audit: "Prior audit", next_business_date: "2026-12-09",
    room_charges_posted: 3, fixed_charges_posted: 2, fixed_charges_amount: null })
  await clickCloseAndConfirm(button(/^Close /))
  const card = host.querySelector('section[aria-label="Night audit posting summary"]')
  expect(card?.textContent).toContain("Room nights posted3")
  expect(card?.textContent).toContain("Fixed charges posted2")
  expect(card?.textContent).not.toMatch(/Total posted|0\.00/)
})

it.each([null, "   ", "  Recover the missing snapshot  "])("submits a rebuild only with a reason (%j)", async reason => {
  const post = vi.fn(async (_url: string, _init: RequestInit) => kuwaitiLocale())
  await renderHistory(kuwaitiLocale)
  vi.stubGlobal("fetch", post)
  vi.stubGlobal("prompt", vi.fn(() => reason))
  await act(async () => button(/^Rebuild pack$/).click())
  const requests = post.mock.calls.filter(([url]) => url.endsWith("/kamra.night_audit.rebuild_audit_pack"))
  expect(requests.map(([, init]) => JSON.parse(String(init.body)))).toEqual(reason?.trim()
    ? [{ audit: "Run", rebuild_reason: "Recover the missing snapshot" }]
    : [])
})

it("shows the second gate evidence blocker first when the first gate balances", async () => {
  const checks = Array.from({length: 13}, (_, i) => ({key: String(i), title: String(i), action: "", severity: "block", count: 0, items: []}))
  session.mockResolvedValue({...openSession, checks: [...checks, {key: "gl_control_tieout", title: "GL", action: "Review",
    severity: "block", count: 0, unverified: true, category: "1a", items: [],
    summary: {status: "Balanced", in_balance: true, close_gate: {status: "Unverified", category: "1a"}}}]})
  await renderRoutedWizard()
  const close = button(/^Close blocked — GL tie-out$/)
  expect(close.disabled).toBe(true)
  expect(close.getAttribute("aria-describedby")).toBe("audit-blocker-owner")
  expect(host.querySelector("#audit-blocker-owner > div")?.classList.contains("bg-danger-subtle")).toBe(true)
  expect(host.textContent).toContain("13 of 14 checks clear")
  expect(host.textContent).not.toContain("Warnings do not stop the close")
  expect(host.textContent!.indexOf("Evidence check needed")).toBeGreaterThan(-1)
  expect(host.textContent!.indexOf("Evidence check needed")).toBeLessThan(host.textContent!.indexOf("13 of 14 checks clear"))
})
