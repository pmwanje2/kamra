// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { BookingDialog } from "../src/components/BookingDialog"
import GroupBookingDialog from "../src/components/GroupBookingDialog"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(),
  call: (method: string, params: unknown) => rpc(method, params),
  getBookingOptions: () => rpc("kamra.api.booking_options"),
  getQuote: (params: unknown) => rpc("kamra.api.get_quote", params),
  getCurrentProperty: () => "Hotel",
  frappeFetch: async (path: string) => ({ data: path.includes("?") ? [] : {} }),
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Front Desk"] }) }))

const estimate = { text: "VAT 18% ≈ UGX 19,068 · final on tax invoice", amount: 19068,
  label: "VAT 18%", inclusive: true, currency: "UGX", rate: 18 }
const base = { nightly: [], nights: 1, room_total: 125000, meal_total: 0, tax_amount: 0, discount: 0,
  amount_before_tax: 125000, amount_after_tax: 125000, currency: "UGX" }
let host: HTMLDivElement
let root: Root
let quote: Record<string, unknown>
let prices: Record<string, unknown>

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
  quote = { ...base }
  prices = { rows: [], before_tax: 125000, total: 125000, tax: 0, levy: 0 }
  rpc.mockImplementation(async (method: string, args) => {
    switch (method) {
      case "kamra.api.booking_options":
        return { room_types: [{ name: "Room", room_type_name: "Room", base_price: 125000 }],
          companies: [], experiences: [], rate_plans: [], meal_plans: [], travel_agents: [], ota_channels: [], property: {} }
      case "kamra.api.property_locale":
        return { currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", tax_label: "VAT",
          payment_modes: ["Cash"], fx_currencies: ["USD"] }
      case "kamra.ledger.payment_rate":
        return { currency: "USD", home_currency: "UGX", rate: 4198.45, rate_date: "2026-12-01",
          home_amount: Math.round(args.amount * 4198.45), quote_id: "Q" }
      case "kamra.cashier.my_till": return { open: true }
      case "kamra.api.available_rooms": return [{ name: "R1", room_number: "101", housekeeping_status: "Clean" }]
      case "kamra.api.get_quote": return quote
      case "kamra.api.group_price_preview": return prices
      case "kamra.ledger.list_exchange_rates": return { settlement_rates: [{ currency: "USD", settlement_rate: 4198.45 }] }
      default: return []
    }
  })
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

function button(name: string) {
  return [...host.querySelectorAll("button")].find(el => el.textContent === name)!
}
async function fill(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
    input.dispatchEvent(new Event("input", { bubbles: true }))
  })
}

async function open(dialog: string, walkIn = false) {
  await act(async () => root.render(<MemoryRouter>{dialog === "Group"
    ? <GroupBookingDialog onClose={() => {}} onDone={() => {}} />
    : <BookingDialog initial={{ room_type: "Room", nights: 1, walkIn }} onClose={() => {}} onBooked={() => {}} />}
  </MemoryRouter>))
  if (dialog === "Group") {
    for (const name of ["Group name", "Main guest"]) {
      const label = [...host.querySelectorAll("label")].find(el => el.firstElementChild?.textContent === name)!
      await fill(label.querySelector("input")!, name)
    }
    await act(async () => button("Next").click())
  }
  await act(() => new Promise(resolve => setTimeout(resolve, 500)))
  await vi.waitFor(async () => {
    await act(() => new Promise(resolve => setTimeout(resolve, 30)))
    expect(host.textContent).toContain(dialog === "Group" ? "125,000" : "1 night")
  }, { timeout: 3500 })
}

for (const dialog of ["Booking", "Group"]) {
  it(dialog + " shows the estimate and hides the unconfigured local hotel tax", async () => {
    Object.assign(dialog === "Group" ? prices : quote, {
      tax_display: estimate, room_levy_inclusive: 1, room_levy_label: "Local Hotel Tax",
    })
    await open(dialog)
    expect.soft(host.textContent).toContain(estimate.text)
    expect(host.textContent).not.toContain("Local Hotel Tax")
  })
  it(dialog + " hides a zero levy without a tax estimate", async () => {
    Object.assign(dialog === "Group" ? prices : quote, {
      room_levy_inclusive: 1, room_levy_label: "Local Hotel Tax", room_levy: 0,
    })
    await open(dialog)
    expect(host.textContent).not.toContain("Local Hotel Tax")
  })
  it(dialog + " displays the formatted levy alongside the estimate", async () => {
    Object.assign(dialog === "Group" ? prices : quote, {
      tax_display: estimate, levy_display: { label: "Local Hotel Tax", amount: 2500 },
    })
    await open(dialog)
    expect(host.textContent).toMatch(/Local Hotel Tax \([^)]*2,500[^)]*\)/)
  })
  it(dialog + " preserves the standalone tax summary", async () => {
    Object.assign(quote, { tax_percent: 18, tax_amount: 22500, amount_after_tax: 147500 })
    Object.assign(prices, { tax: 22500, total: 147500 })
    await open(dialog)
    expect(host.textContent).toContain(dialog === "Booking" ? "VAT 18%" : "before tax")
    expect(host.textContent).toContain("22,500")
  })
}

it.each([0, 10000])("settles the walk-in balance at today's rate after a UGX %i discount", async discount => {
  const balance = 159541
  Object.assign(quote, { amount_after_tax: balance, room_total: balance, room_base_total: balance + discount,
    reservation_discount_total: discount, agreed_rate: balance + discount, rate_currency: "USD",
    tariff: { currency: "USD", property_currency: "UGX", nightly: 40, fx_rate: (balance + discount) / 40 } })
  await open("Booking", true)
  await act(async () => button("USD").click())
  const amount = host.querySelector<HTMLInputElement>('input[aria-label="Amount collected"]')!
  await fill(amount, "1")
  await act(async () => button("Full amount").click())
  expect(amount.valueAsNumber).toBe(38)
  expect(Math.round(amount.valueAsNumber * 4198.45)).toBe(balance)
})
