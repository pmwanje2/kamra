// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import FolioView from "../src/screens/FolioView"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Front Desk"] }) }))

const host = document.createElement("div")
let root: ReturnType<typeof createRoot>
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  root = createRoot(host)
})
afterEach(async () => { await act(async () => root.unmount()); vi.unstubAllGlobals() })

async function collect(balance: number, mode: string, amount: number, currency = "UGX", reference = "") {
  rpc.mockReset().mockImplementation(async (method: string, args) => {
    if (method.endsWith("property_locale")) return { locale: "en", currency: "UGX",
      payment_modes: ["Cash", "Card", "Mobile Money", "Bank Transfer"], fx_currencies: ["USD"] }
    const rate = { currency: "USD", rate: 4198.45, rate_date: "2026-12-01" }
    if (method.endsWith("list_exchange_rates")) return { settlement_rates: [rate] }
    if (method.endsWith("payment_rate")) return { ...rate, home_currency: "UGX",
      home_amount: Math.round(args.amount * rate.rate), quote_id: "book-quote" }
    if (method.endsWith("folio_invoice")) return {
      property: { name: "Hotel", currency: "UGX" }, stay: {}, gst_summary: [],
      folio: { name: "F", property: "Hotel", status: "Open", charges: [], payments: [], balance,
        charges_total: balance, grand_total: balance, tax_total: 0, payments_total: 0 },
    }
    return []
  })
  await act(async () => root.render(<MemoryRouter initialEntries={["/billing/F"]}><Routes>
    <Route path="/billing/:name" element={<FolioView />} />
  </Routes></MemoryRouter>))
  const click = async (label: string) => {
    const button = [...host.querySelectorAll("button")].find(b => b.textContent === label)!
    await act(async () => button.click())
  }
  await click(mode)
  if (currency !== "UGX") await click(currency)
  const enter = async (label: string, value: string) => {
    const input = host.querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
      input.dispatchEvent(new Event("input", { bubbles: true }))
    })
  }
  await enter("Amount collected", String(amount))
  if (reference) await enter("Reference", reference)
  const preview = host.textContent
  await click("Record")
  const payment = rpc.mock.calls.find(([method]) => method === "kamra.api.add_folio_payment")?.[1]
  return { preview, payment }
}

it("returns excess home cash as change", async () => {
  const { preview, payment } = await collect(218319, "Cash", 250000)
  expect.soft(payment).toMatchObject({ amount: 218319 })
  expect.soft(preview).toContain("Change to give UGX 31,681")
  expect(preview).not.toContain("Credit on folio")
})

it("settles an exact home cash payment", async () => {
  const { preview, payment } = await collect(218319, "Cash", 218319)
  expect(payment).toMatchObject({ amount: 218319 })
  expect(preview).toContain("Settled in full")
  expect(preview).not.toContain("Change to give")
})

it.each([["Card", "CARD-001"], ["Mobile Money", ""], ["Bank Transfer", "BANK-001"]])("credits the full %s tender", async (mode, reference) => {
  const { preview, payment } = await collect(218319, mode, 250000, "UGX", reference)
  expect(payment).toMatchObject({ amount: 250000, mode })
  expect(preview).toContain("Credit on folio")
  expect(preview).not.toContain("Change to give")
})

it("settles USD cash at the quoted rate", async () => {
  const { preview, payment } = await collect(159541, "Cash", 38, "USD")
  expect(payment).toMatchObject({ amount: 38, currency: "USD", quote_id: "book-quote" })
  expect(preview).toContain("Settled in full")
  expect(preview).not.toContain("Change to give")
})

it.each([0, -10000])("accepts full cash with posted balance %s", async balance => {
  const { preview, payment } = await collect(balance, "Cash", 250000)
  expect(payment).toMatchObject({ amount: 250000 })
  expect(preview).not.toContain("Change to give")
})
