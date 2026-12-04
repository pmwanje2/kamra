// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const { rpc } = vi.hoisted(() => {
  // Node's own localStorage global hides jsdom's; lib/api reads it on import
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/lib/api")>()
  const call = (method: string, params?: Record<string, unknown>) => rpc(method, params ?? {})
  return {
    ...actual,
    call,
    getCurrentProperty: () => "Test Hotel",
    getBookingOptions: () => call("kamra.api.booking_options", { property: "Test Hotel" }),
    getQuote: (params: Record<string, unknown>) => call("kamra.api.get_quote", { property: "Test Hotel", ...params }),
    createBooking: (params: Record<string, unknown>) =>
      call("kamra.api.create_booking", { property: "Test Hotel", ...params }),
    guestAlert: async () => ({ guest: null, blacklisted: 0, blacklist_reason: null }),
    guestSearch: async () => [],
  }
})

import { BookingDialog } from "../src/components/BookingDialog"

const NIGHTS = ["2031-03-17", "2031-03-18"]
const REASONS = [
  { name: "RATE-PROMO", code: "RATE-PROMO", description: "Promotional rate change", category: "Rate Change", requires_supervisor: 0 },
  { name: "RATE-MGR", code: "RATE-MGR", description: "Manager rate override", category: "Rate Change", requires_supervisor: 1 },
  { name: "ADJ-RATE", code: "ADJ-RATE", description: "Rate correction", category: "Adjust", requires_supervisor: 0 },
]
const governance = (over: Record<string, unknown> = {}) => ({
  base_total: 2000, discount_total: 200, net_total: 1800, effective_pct: 10, max_pct: 10,
  limit_pct: 10, needs_supervisor: false, can_set_rate: false, agent: false, eligible: true,
  comp: false, floor_breach: [], reason_requires_supervisor: false,
  supervisors: [{ user: "gm@test", full_name: "General Manager" }], ...over,
})

let host: HTMLDivElement
let root: Root
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

const byLabel = <T extends Element>(label: string, scope: ParentNode = host) =>
  scope.querySelector<T>(`[aria-label="${label}"]`)
async function typeInto(node: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
  await act(async () => {
    setter.call(node, value)
    node.dispatchEvent(new Event("input", { bubbles: true }))
  })
}
async function choose(node: HTMLSelectElement, value: string) {
  await act(async () => {
    node.value = value
    node.dispatchEvent(new Event("change", { bubbles: true }))
  })
}
async function press(label: string, scope: ParentNode = host) {
  const button = Array.from(scope.querySelectorAll("button")).find((b) => b.textContent?.trim() === label)
  expect(button, `Missing button: ${label}`).toBeDefined()
  await act(async () => button!.click())
}
const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 0)))

const OPTIONS = {
  room_types: [{ name: "STD", room_type_name: "Standard", base_price: 1000, adults_capacity: 2, children_capacity: 1 }],
  meal_plans: [], companies: [], travel_agents: [], experiences: [], ota_channels: [], ota_commission: {},
  rate_plans: [
    { name: "TARIFF", rate_plan_name: "Corporate tariff", code: "CORP", discount_eligible: 1 },
    { name: "NRF", rate_plan_name: "Non-refundable", code: "NRF", discount_eligible: 0 },
  ],
  default_plan: "TARIFF", rate_plan_required: true, can_set_rate: false,
  can_discount: true, rate_override_limit_pct: 10, discount_reasons: REASONS,
  property: { sell_message: "", free_cancel_days: 0, cancellation_fee: "None", no_show_charge: "None",
    deposit_pct: 0, country: "Kenya", pets_allowed: 0, pet_charge: 0, pet_charge_basis: "Per stay",
    checkin_time: "14:00", checkout_time: "11:00" },
}

function quoteFor(params: Record<string, unknown>) {
  const value = Number(params.discount_value ?? 0)
  const off = params.discount_type === "Percent" ? 1000 * value / 100 : params.discount_type === "Amount" ? value : 0
  const net = 1000 - off
  return {
    nights: 2, nightly: NIGHTS.map((date) => ({ date, rate: net, base_rate: 1000, discount_amount: off,
      discount_type: params.discount_type ?? null, discount_value: value, fixed_rate: 0 })),
    room_total: 2 * net, room_base_total: 2000, reservation_discount_total: 2 * off,
    meal_total: 0, discount: 2 * off, voucher_discount: 0, rate_plan: params.rate_plan,
    amount_before_tax: 2 * net, tax_percent: 0, tax_amount: 0, amount_after_tax: 2 * net,
    advance: { percent: 0, season: null, amount: 0 }, tax_basis: null,
    cancellation: { free_now: true, free_until: null, fee_basis: "None", fee_label: "", non_refundable_season: null },
    ...(params.discount_type ? { discount_governance: governance({
      effective_pct: value, max_pct: value, needs_supervisor: value > 10,
      discount_total: 2 * off, net_total: 2 * net,
    }) } : {}),
  }
}

// per-test changes to what the server answers (reset before each test)
let optionsOver: Record<string, unknown> = {}
let quoteOver: (params: Record<string, unknown>) => Record<string, unknown> = () => ({})

function serve(method: string, params: Record<string, unknown>) {
  switch (method) {
    case "kamra.api.booking_options": return Promise.resolve({ ...OPTIONS, ...optionsOver })
    case "kamra.api.get_quote": return Promise.resolve({ ...quoteFor(params), ...quoteOver(params) })
    case "kamra.api.available_rooms": return Promise.resolve([{ name: "STD-101", room_number: "101", housekeeping_status: "Clean" }])
    case "kamra.api.property_locale": return Promise.resolve({ currency: "KES", currency_symbol: "KES ", locale: "en", tax_label: "VAT", tax_rates: [0], payment_modes: ["Cash"] })
    case "kamra.rates.rate_options": return Promise.resolve({ nights: [], plans: OPTIONS.rate_plans.map(p => ({ ...p, label: p.rate_plan_name, available: true, sellable: true, room_total: 1000, vs_plain: 0 })), voucher: null,
      plain: { room_total: 2000, amount_after_tax: 2000, discount: 0 }, tax_inclusive: false })
    case "kamra.cashier.my_till": return Promise.resolve({ open: true })
    case "kamra.ledger.list_exchange_rates": return Promise.resolve({})
    case "kamra.api.create_group_booking": return Promise.resolve({ created: ["R1", "R2"], skipped: [], group_booking: "G" })
    case "kamra.api.create_booking": return Promise.resolve({ reservation: "RES-1", room: "STD-101", room_number: "101" })
    case "kamra.api.walk_in": return Promise.resolve({ reservation: "RES-2", room: "STD-101", room_number: "101", folio: null, checked_in: 0 })
    case "kamra.api.reservation_detail": return Promise.resolve({ deposit: null })
    default: return Promise.resolve(null)
  }
}

describe("BookingDialog group discounts", () => {
  beforeEach(() => {
    optionsOver = {}
    quoteOver = () => ({})
    rpc.mockReset().mockImplementation(serve)
  })
  const quoteCalls = () => rpc.mock.calls.filter(([m]) => m === "kamra.api.get_quote").map(([, p]) => p)

  async function open(extra_rooms?: NonNullable<Parameters<typeof BookingDialog>[0]["initial"]["extra_rooms"]>) {
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ extra_rooms, room_type: "STD" }}
      onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await vi.waitFor(async () => {
      await settle()
      expect(quoteCalls().length).toBeGreaterThan(0)
      expect(byLabel("Discount value")).not.toBeNull()
    }, { timeout: 3000, interval: 20 })
  }

  it("keeps the booking discount and submits a room override with one sign-off", async () => {
    await open()
    await typeInto(host.querySelector<HTMLInputElement>("#booking-guest")!, "Ada Guest")
    await press("Add another room")
    expect(byLabel("Discount value")).not.toBeNull()
    await typeInto(byLabel<HTMLInputElement>("Discount value")!, "10")
    await choose(byLabel<HTMLSelectElement>("Discount reason")!, "RATE-PROMO")
    await press("Override room discount")
    const inputs = host.querySelectorAll<HTMLInputElement>('[aria-label="Discount value"]')
    await typeInto(inputs[1], "25")
    await choose(host.querySelectorAll<HTMLSelectElement>('[aria-label="Discount reason"]')[1], "RATE-PROMO")
    await vi.waitFor(async () => {
      await settle()
      expect(host.querySelectorAll('[aria-label="Manager PIN"]')).toHaveLength(1)
    }, { timeout: 3000 })
    await choose(byLabel<HTMLSelectElement>("Manager")!, "gm@test")
    await typeInto(byLabel<HTMLInputElement>("Manager PIN")!, "4321")
    await press("Confirm booking")
    expect(rpc.mock.calls.find(([m]) => m === "kamra.api.create_group_booking")?.[1]).toMatchObject({
      discount_type: "Percent", discount_value: 10, discount_reason: "RATE-PROMO",
      supervisor: "gm@test", supervisor_pin: "4321",
      rooms: [{room_type:"STD"}, {room_type:"STD", discount_type:"Percent", discount_value:25}],
    })
  })

  it("switches the extra room's inherited discount off and on", async () => {
    await open()
    await press("Add another room")
    await typeInto(byLabel<HTMLInputElement>("Discount value")!, "10")
    await choose(byLabel<HTMLSelectElement>("Discount reason")!, "RATE-PROMO")
    const toggle = byLabel<HTMLInputElement>("Apply to all rooms")
    expect(toggle?.checked).toBe(true)
    for (const enabled of [false, true]) {
      const before = quoteCalls().length
      await act(async () => toggle!.click())
      expect(toggle!.checked).toBe(enabled)
      await vi.waitFor(() => {
        expect(quoteCalls().length).toBeGreaterThan(before)
        expect(quoteCalls().at(-1)?.discount_type ?? null).toBe(enabled ? "Percent" : null)
      })
    }
  })

  it("books an inherited discount alongside an extra room's fixed rate", async () => {
    optionsOver = { fixed_rate_reason_codes: REASONS }
    quoteOver = p => p.fixed_rate_amount ? { fixed_rate: {
      total_home: 1900, total_quote_currency: 1900, cut_pct: 5, needs_supervisor: false,
      nightly: [], currency: "KES",
    } } : {}
    await open([{ room_type: "STD", adults: 2, children: 0, count: 1, guest_name: "", meal_plan: "",
      fixed_rate: { amount: 950, note: "", currency: "KES", basis: "gross", reason_code: "RATE-PROMO" } }])
    expect(host.textContent).not.toContain("Override room discount")
    await typeInto(byLabel<HTMLInputElement>("Discount value")!, "10")
    await choose(byLabel<HTMLSelectElement>("Discount reason")!, "RATE-PROMO")
    await typeInto(host.querySelector<HTMLInputElement>("#booking-guest")!, "Ada Guest")
    await vi.waitFor(async () => {
      await settle()
      expect(quoteCalls().some(p => p.discount_reason === "RATE-PROMO")).toBe(true)
      expect(quoteCalls().some(p => p.fixed_rate_amount === 950)).toBe(true)
    })
    await press("Confirm booking")
    expect(rpc.mock.calls.find(([m]) => m === "kamra.api.create_group_booking")?.[1]).toMatchObject({
      discount_type: "Percent", rooms: [{room_type: "STD"}, {discount_type: null, fixed_rate_amount: 950}],
    })
  })
})
