// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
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
  const state = { business_date: "2026-11-24", server_date: "2026-11-24", property_now: "2026-11-24 23:00",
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
  expect(acknowledge).toHaveBeenCalledWith("", "gl_control_tieout", note, "displayed")
  await act(async () => close.click())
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
  await act(async () => close.click())
  expect(run).toHaveBeenCalledOnce()
})

it("shows a Finance reminder and a currency-specific FX desk link without disabling Close", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  const message = "Finance must approve a new USD→UGX book rate before 2026-11-25"
  session.mockResolvedValue({
    business_date: "2026-11-24", server_date: "2026-11-24", property_now: "2026-11-24 23:00",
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
  await act(async () => close.click())
  expect(run).toHaveBeenCalledWith("", { business_date: "2026-11-24", acknowledge: ["gl_control_tieout"], note })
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
    business_date: "2026-11-24", server_date: "2026-11-25", property_now: "2026-11-25 02:00",
    checks: [
      { key: "gl_control_tieout", title: "GL tie-out", action: "Reconcile", severity: "block", count: 1,
        items: [], can_override_gl_variance: test.canOverride, has_cutoff_close_role: test.hasRole, summary: { status: "Variance", variance_kind: "timing",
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
  await act(async () => close.click())
  if (test.disabled) expect(run).not.toHaveBeenCalled()
  else expect(run).toHaveBeenCalledWith("", { business_date: "2026-11-24", acknowledge: ["gl_control_tieout", "open_tills"], note })
})

it.each(["open_tills", "open_pos_bills"])("keeps an unverified %s under Needs you", async key => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  const warning = "Outlet verification unavailable. Figures shown are partial."
  session.mockResolvedValue({
    business_date: "2026-11-24", server_date: "2026-11-24", property_now: "2026-11-24 23:00",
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
  await renderWizard(0, false, "block", { status: "Balanced", in_balance: true, currency: "KWD", precision: 3 },
    { reconciled_timing: { items: [{ pos_invoice: "POS-1", consolidated_invoice: "SI-1", amount: 4.125 }] } })
  for (const text of ["Explained: consolidated after cutoff", "POS-1", "SI-1", "4.125"]) expect(host.textContent).toContain(text)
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
  expect(reason.value).toBe(note)
})

it("keeps the close refusal visible after reloading the session", async () => {
  const close = await renderWizard(0, false)
  const refusal = "[HSP-NA-GL-003] Review the current variance."
  run.mockRejectedValueOnce({ status: 417, body: JSON.stringify({ exception: "ValidationError: " + refusal }) })
  await act(async () => close.click())
  expect(session).toHaveBeenCalledTimes(2)
  expect(host.textContent).toContain(refusal)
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
  await act(async () => close.click())
  expect(progress).not.toHaveBeenCalled()
  expect(run).toHaveBeenCalledWith("", { business_date: "2026-11-24" })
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
  await act(async () => close.click())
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
  history.mockImplementationOnce(() => new Promise(() => {}))
  const field = host.querySelectorAll("input[type=date]")[index]
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, "2026-12-07")
    field.dispatchEvent(new Event("change", { bubbles: true }))
  })
  expect(history).toHaveBeenLastCalledWith("Hotel", 400, ...(index ? ["", "2026-12-07"] : ["2026-12-07", ""]))
  expect(button(/Export CSV/).disabled).toBe(true)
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
