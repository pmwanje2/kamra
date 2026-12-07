// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import FolioView from "../src/screens/FolioView"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

vi.mock("../src/lib/money", async original => {
  const money = await original<typeof import("../src/lib/money")>()
  return { ...money, useLocale: () => ({ ...money.locale(), payment_modes: ["Cash", "Wallet", "Bank Transfer", "Card", "Foreign Cash"],
    payment_tender_types: { Wallet: "Instant" }, fx_currencies: ["USD"], tender_modes: null }) }
})

async function openCard(status = "Checked In", folioType = "Guest", posted = -170232, hasPosition = true) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const folio = { name: "R11", property: "Hotel", status: "Open", folio_type: folioType, balance: posted,
    window_no: 1, charges: [], payments: ["A", "B"].map(name => ({ name, amount: 25, mode: "Legacy", payment_kind: "Advance", reference: "folio:private", posting_date: "2031-01-02" })), charges_total: 99, grand_total: 99, payments_total: 99, tax_total: 0 }
  const invoice = { folio, document: { title: "Invoice", number: "INV", is_final: status !== "Confirmed", prints: 0 }, settlement_balance: posted, net_collectible_balance: Math.max(0, posted),
    property: { name: "Hotel", currency: "UGX" }, guest: { name: "Guest" }, stay: { reservation: "S1", status, nights: 1 },
    lines: [], summary_by_head: [], tax_summary: [], gst_summary: [] }
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("folio_invoice")) return invoice
    if (method.endsWith("get_stay_position")) return hasPosition ? { unposted_nights: 1, estimated_balance_due: 45000, credit: 0, posted_charges: 0, total_cost_of_stay: 215232 } : null
    if (method.endsWith("payment_display")) return {
      A: { mode_label: "Mobile wallet", display_kind: "Deposit", reference: "customer-7" },
      B: { mode_label: "Desk cash", display_kind: "Payment", reference: null },
    }
    if (method.endsWith("list_exchange_rates")) return { settlement_rates: [{ currency: "USD", settlement_rate: 3750 }] }
    if (method.endsWith("linked_records")) return { folios: [], reservations: [] }
    if (method.endsWith("folio_windows_overview")) return { windows: [folio] }
    return []
  })
  const host = document.createElement("div")
  const root = createRoot(host)
  await act(async () => root.render(<MemoryRouter initialEntries={["/billing/R11"]}><Routes>
    <Route path="/billing/:name" element={<FolioView />} />
  </Routes></MemoryRouter>))
  const button = (label: string) => [...host.querySelectorAll("button")].find(b => b.textContent === label)!
  return { host, button, close: () => act(async () => root.unmount()) }
}



it("shows posted credit, estimated due and full stay in the tender currency", async () => {
  const { host, button, close } = await openCard()
  try {
    expect(host.textContent).toContain("Posted balance")
    expect(host.textContent).toMatch(/Credit.*170,232/)
    const estimated = [...host.querySelectorAll("dt")].find(label => label.textContent === "Estimated stay balance")
    expect(estimated?.nextElementSibling?.className).toContain("warning")
    const posted = [...host.querySelectorAll("dt")].find(label => label.textContent === "Posted balance")
    expect(posted?.nextElementSibling?.className).toContain("success")
    expect(host.textContent).toContain("Night charges post at the night audit")
    expect(button("Posted balance").disabled).toBe(true)
    const amount = host.querySelector<HTMLInputElement>('[aria-label="Amount collected"]')!
    expect(amount.value).toBe("45000")
    await act(async () => button("Foreign Cash").click())
    await act(async () => button("Full stay").click())
    expect(amount.value).toBe("12")
  } finally { await close() }
})

it("returns home cash above the full-stay estimate as change when the posted folio is in credit", async () => {
  const { host, button, close } = await openCard("Checked In", "Guest", -800000)
  try {
    await act(async () => button("Cash").click())
    const amount = host.querySelector<HTMLInputElement>('[aria-label="Amount collected"]')!
    expect(amount.value).toBe("45000")
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(amount, "50000")
      amount.dispatchEvent(new Event("input", { bubbles: true }))
    })
    expect(host.textContent).toContain("Change to give UGX 5,000")
    rpc.mockClear()
    await act(async () => button("Record").click())
    const payment = rpc.mock.calls.find(([method]) => method === "kamra.api.add_folio_payment")?.[1]
    expect(payment).toMatchObject({ amount: 45000, mode: "Cash" })
  } finally { await close() }
})

it.each(["Checked In", "Confirmed"])("offers phase-specific kinds for %s", async status => {
  const { button, close } = await openCard(status)
  try {
    expect(button(status === "Confirmed" ? "Deposit" : "Payment")?.getAttribute("aria-pressed")).toBe("true")
    expect(button("Security deposit")).toBeTruthy()
    expect(button(status === "Confirmed" ? "Payment" : "Deposit")).toBeUndefined()
    expect(button("Advance")).toBeUndefined()
  } finally { await close() }
})

it.each(["Wallet", "Card", "Bank Transfer", "Cash", "Foreign Cash"])("validates the reference for %s", async mode => {
  const { host, button, close } = await openCard()
  try {
    await act(async () => button(mode).click())
    const required = ["Wallet", "Card", "Bank Transfer"].includes(mode)
    expect(host.textContent!.includes("Enter the transaction reference")).toBe(required)
    const input = host.querySelector<HTMLInputElement>('input[placeholder*="Reference"]')!
    expect(input.getAttribute("aria-label")).toBe("Reference")
    expect(input.required).toBe(required)
    if (required) {
      expect(input.getAttribute("aria-invalid")).toBe("true")
      expect(button("Record").disabled).toBe(true)
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "AUTH-21")
        input.dispatchEvent(new Event("input", { bubbles: true }))
      })
      expect(button("Record").disabled).toBe(false)
    }
  } finally { await close() }
})

it("moves advance posting into More and renders customer payment details", async () => {
  const { host, button, close } = await openCard()
  try {
    expect(button("Advance bill").closest("details")?.querySelector("summary")?.textContent).toBe("More")
    const rows = [...host.querySelectorAll("li")]
    const deposit = rows.find(row => row.textContent?.includes("Mobile wallet"))!
    expect(deposit.textContent).toContain("customer-7")
    expect(deposit.textContent).toContain("Deposit")
    const ordinary = rows.find(row => row.textContent?.includes("Desk cash"))!
    expect(ordinary.textContent).not.toContain("Payment")
    expect(host.textContent).not.toContain("folio:private")
  } finally { await close() }
})

it.each(["Extra", "Company", "Guest"])("uses the posted balance for %s without an applicable stay estimate", async type => {
  const { host, button, close } = await openCard("Checked In", type, 20000, type !== "Guest")
  try {
    const input = host.querySelector<HTMLInputElement>('[aria-label="Amount collected"]')!
    expect(input.value).toBe("20000")
    expect(button("Full stay")).toBeUndefined()
    await act(async () => button("Foreign Cash").click())
    expect(input.value).toBe("5.34")
  } finally { await close() }
})

it("shows an error when the settlement quote has no rate or quote ID", async () => {
  const { host, button, close } = await openCard()
  try {
    await act(async () => button("Foreign Cash").click())
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("rate")
    expect(host.textContent).not.toContain("Enter the currency and amount to preview")
  } finally { await close() }
})

it.each([
  ["kamra.payment_display.payment_display", "folio"],
  ["kamra.stay_position.get_stay_position", "reservation"],
])("requests %s by GET with an encoded identifier", async (method, key) => {
  const { call } = await vi.importActual<typeof import("../src/lib/api")>("../src/lib/api")
  const fetch = vi.fn().mockResolvedValue(Response.json({ message: { ok: true } }))
  vi.stubGlobal("fetch", fetch)
  expect(await call(method, { [key]: "A & B" })).toEqual({ ok: true })
  expect(fetch).toHaveBeenCalledWith(`/api/method/${method}?${key}=A+%26+B`, expect.objectContaining({ method: "GET" }))
})

it("wraps the payment title and balance group with space between them", async () => {
  const { host, close } = await openCard()
  try {
    const header = [...host.querySelectorAll("h2")].find(h => h.textContent === "Record a payment")!.parentElement!
    expect(header.querySelector("dl")?.textContent).toContain("Estimated stay balance")
    expect(header.classList.contains("flex-wrap")).toBe(true)
    expect(header.className).toMatch(/\bgap-[1-9]/)
  } finally { await close() }
})
