// @vitest-environment jsdom
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { Link, MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import GroupControl from "../src/components/GroupControl"
import { StayBilling } from "../src/components/RoomStayPanels"
import NoShowDialog from "../src/components/NoShowDialog"
import type { RoomDetail } from "../src/lib/rooms"
import { call, getCurrentProperty, setCurrentProperty } from "../src/lib/api"

import TenderPicker, { tenderModes } from "../src/components/TenderPicker"
import CheckOutDialog from "../src/components/CheckOutDialog"
import FolioWindowTabs from "../src/components/FolioWindowTabs"
import * as money from "../src/lib/money"
import FolioView from "../src/screens/FolioView"
import POS from "../src/screens/POS"
import { OrderView } from "../src/screens/pos/PosSidePanel"
import CRS from "../src/screens/CRS"

const offered = ["Cash", "Card", "MTN MOMO", "AIRTEL MONEY"]
let mapped = offered
vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  const locale = () => ({
    ...money.locale(), currency: "UGX",
    outlet_payment_modes: ["Cash", "Card", "Mobile Money"],
    payment_modes: ["Bank Transfer", "Cash", "Card", "Mobile Money"],
    tender_modes: [...mapped.map(mode => ({ mode, currencies: ["UGX"] })),
      { mode: "Foreign Cash", currencies: ["USD"] }],
  })
  return { ...money, locale, useLocale: locale }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: vi.fn(),
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Hotel Admin"] }) }))
const { unlock } = vi.hoisted(() => ({ unlock: vi.fn(async (_property?: string) => {}) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: (property?: string) => ({ ensureUnlocked: (target = property) => unlock(target) }) }))

let host: HTMLDivElement
let root: Root
beforeEach(() => {
  mapped = offered
  vi.clearAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  root = createRoot(host)
  vi.mocked(call).mockImplementation(async (method) => {
    if (method.endsWith(".no_show_preview")) return { paid: 100, credit_default: "Refund" }
    if (method.endsWith(".eod_mark_no_show")) return { credit: 100 }
    if (method.endsWith(".reservation_folios")) return []
    if (method.endsWith(".group_detail")) return {
      group: { name: "G", property: "Group Hotel", status: "Confirmed", group_name: "Conference", rooms_total: 1 },
      pickup: [], money: { due: 100 }, attrition: {}, room_types: [], rooming_list: [],
      master_folio: "F", master_folio_status: "Open", master_folio_balance: 100,
    }
    return null
  })
})
afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
})

async function render(panel: ReactNode) {
  await act(async () => root.render(<MemoryRouter>{panel}</MemoryRouter>))
}
async function click(label: string) {
  const button = [...host.querySelectorAll("button")].find(b => b.textContent === label)
  expect(button, label).toBeDefined()
  await act(async () => button!.click())
}
function expectTenders() {
  const controls = [...host.querySelectorAll("select, [role=radiogroup]")]
  const picker = controls.find(el => [...el.querySelectorAll("option, [role=radio]")]
    .some(option => option.textContent === "Cash"))
  expect(picker).toBeDefined()
  expect([...picker!.querySelectorAll("option, [role=radio]")].map(el => el.textContent)).toEqual(offered)
}

it("gates the security deposit collection picker", async () => {
  const deposit = { history: [], status: "Required", can_collect: true, due: 100 } as unknown as SecurityDepositState
  await render(<SecurityDepositPanel reservation="R" deposit={deposit} canStart onChanged={vi.fn()} />)
  await click("Collect deposit")
  expectTenders()
})

it("gates the room stay payment picker", async () => {
  await render(<StayBilling d={{ stay: { name: "R" } } as RoomDetail} onChanged={vi.fn()} />)
  expectTenders()
})

it("gates the no-show refund picker", async () => {
  await render(<NoShowDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  await click("Mark no-show")
  expectTenders()
})

it("gates the group bill settlement picker", async () => {
  await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
  await click("Settle group bill")
  expectTenders()
})

const noModes = "No payment methods are available for UGX"

function button(pattern: RegExp) {
  const match = [...host.querySelectorAll("button")].find(el => pattern.test(el.textContent ?? ""))
  expect(match, String(pattern)).toBeDefined()
  return match!
}

function checkout(modes: string[]) {
  return {
    reservation: { name: "R", status: "Checked In" }, currency: "UGX", currency_symbol: "UGX ",
    payment_modes: modes, till_open: true, till: { open: true }, folios: [], groups: {},
    totals: { owed: 100, refund_due: 30 }, billing: { rules: [] }, actions: {}, sop: { steps: [] },
    collect: [{ folio: "F", folio_type: "Guest", amount: 100 }],
    refunds: [{ kind: "deposit", folio: "G", source: "security_deposit", amount: 30, mode: modes[0] ?? null }],
    pending_bills: [], blockers: [], notices: [], companions: [], city_ledger: [],
  }
}

async function showCheckout(getModes: () => string[]) {
  vi.mocked(call).mockImplementation(async method => method.endsWith(".checkout_context") ? checkout(getModes()) : null)
  await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  await act(async () => button(/Payment/).click())
}

it.each(["pending", "failed"])("withholds every checkout tender while the stay locale is %s", async state => {
  const realMoney = await vi.importActual<typeof money>("../src/lib/money")
  const scoped = vi.spyOn(money, "useLocale").mockImplementation(realMoney.useLocale)
  let resolve!: (locale: object) => void
  const pending = new Promise<object>(done => { resolve = done })
  const ctx = { ...checkout(["Cash"]), pending_bills: [
    { kind: "pos", name: "MEAL", label: "Restaurant", pay_modes: ["Cash"], status: "Open", hint: "", can_act: true },
  ] }
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".checkout_context")) return ctx
    if (method.endsWith(".property_locale")) {
      if (state === "failed") throw new Error("Locale unavailable")
      return pending
    }
    return null
  })
  try {
    await render(<CheckOutDialog property="Stay Hotel" reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
    expect.soft(host.querySelector('[data-testid="pending-bill"] select')).toBeNull()
    await act(async () => button(/Payment/).click())
    const collect = button(/^Collect UGX/)
    const refund = button(/^Refund UGX/)
    expect.soft(collect.disabled).toBe(true)
    expect.soft(refund.disabled).toBe(true)
    await act(async () => { collect.click(); refund.click() })
    expect(call).not.toHaveBeenCalledWith("kamra.api.add_folio_payments", expect.anything())
    expect(call).not.toHaveBeenCalledWith("kamra.api.refund_security_deposit", expect.anything())
    if (state === "pending") {
      await act(async () => resolve({ currency: "UGX", payment_modes: ["Cash"] }))
      expect(button(/^Collect UGX/).disabled).toBe(false)
      expect(button(/^Refund UGX/).disabled).toBe(false)
    }
  } finally { scoped.mockRestore() }
})

it("posts the historical fractional UGX balance across checkout folios", async () => {
  const ctx = { ...checkout(["Cash"]), currency_decimals: 2, collect: [
    { folio: "F", folio_type: "Guest", amount: 100 }, { folio: "G", folio_type: "Guest", amount: 0.25 },
  ] }
  vi.mocked(call).mockImplementation(async method => method.endsWith(".checkout_context") ? ctx : null)
  await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  await act(async () => button(/Payment/).click())
  await act(async () => button(/^Collect UGX/).click())
  expect(call).toHaveBeenCalledWith("kamra.api.add_folio_payments", { payments: [
    expect.objectContaining({ folio: "F", amount: 100 }), expect.objectContaining({ folio: "G", amount: 0.25 }),
  ] })
})

it("offers standalone Payment Link only when it is an enabled property method", () => {
  const loc = { currency: "UGX", tender_modes: null, payment_modes: ["Cash"], payment_tender_types: { Cash: "Cash" } }
  expect(tenderModes(loc, "UGX", true).map(m => m.mode)).not.toContain("Payment Link")
  expect(tenderModes({ ...loc, payment_tender_types: { ...loc.payment_tender_types, "Payment Link": "Payment Link" } },
    "UGX", true).map(m => m.mode)).toContain("Payment Link")
})

it("blocks a deposit refund without a selectable tender", async () => {
  await showCheckout(() => [])
  const refund = button(/^Refund UGX/)
  await act(async () => refund.click())
  expect(call).not.toHaveBeenCalledWith("kamra.api.refund_security_deposit", expect.anything())
  expect(refund.disabled).toBe(true)
  expect(host.textContent).toContain(noModes)
})

it("blocks collection and extra splits without a selectable tender", async () => {
  await showCheckout(() => [])
  const collect = button(/^Collect UGX/)
  await act(async () => collect.click())
  expect(call).not.toHaveBeenCalledWith("kamra.api.add_folio_payments", expect.anything())
  expect(collect.disabled).toBe(true)
  expect(button(/Add another payment mode/).disabled).toBe(true)
  expect(host.textContent).toContain(noModes)
})

it("revalidates the collection line when a refund refreshes checkout", async () => {
  let modes = ["Cash"]
  await showCheckout(() => modes)
  expect(button(/^Collect UGX/).disabled).toBe(false)
  modes = ["Card"]
  await act(async () => button(/^Refund UGX/).click())
  expect(call).toHaveBeenCalledWith("kamra.api.refund_security_deposit", expect.objectContaining({ mode: "Cash" }))
  expect(button(/^Collect UGX/).disabled).toBe(true) // Card requires a reference
  expect(host.textContent).toContain("Reference (required)")
})

it("explains an empty home currency matrix at the room-stay picker", async () => {
  mapped = []
  await render(<StayBilling d={{ stay: { name: "R" } } as RoomDetail} onChanged={vi.fn()} />)
  expect(host.textContent).toContain(noModes)
})

it("retains a direct-bill window's stored Company Credit on save", async () => {
  const window = { name: "W", folio_type: "Company", payee_type: "Company", payee_company: "C",
    payment_method: "Company Credit", status: "Open", balance: 0, grand_total: 0, payments_total: 0 }
  await render(<FolioWindowTabs currentFolio="W" paymentModes={["Cash"]} windows={[window]} currency="UGX" reservation="R"
    groupBooking={null} windowCap={8} canAddWindow busy={false} onDeleteEmpty={vi.fn()}
    onWindowChanged={vi.fn()} act={async fn => { await fn() }} />)
  await click("Edit payee")
  const picker = host.querySelector<HTMLSelectElement>('[aria-label="Window payment method"]')!
  expect(picker.value).toBe("Company Credit")
  await click("Save window")
  expect(call).toHaveBeenCalledWith("kamra.payment_transfers.update_folio_window",
    expect.objectContaining({ payment_method: "Company Credit" }))
})

it("uses the paying legs' common tenders after every CRS replan", async () => {
  let modes = ["Card"]
  const trip = { name: "ITN-1", status: "Confirmed", guest_name: "Musa", total: 100,
    legs: [{ reservation: "R", property: "P", status: "Confirmed" }] }
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".list_itineraries")) return [trip]
    if (method.endsWith(".get_itinerary")) return trip
    if (method.endsWith(".trip_advance_preview")) return {
      currency: "UGX", currency_symbol: "UGX ", legs: [], amount: 100, payment_modes: modes,
    }
    return null
  })
  await render(<CRS />)
  await act(async () => button(/ITN-1/).click())
  await click("Take trip advance")
  const picker = host.querySelector<HTMLSelectElement>('select[aria-label="Payment mode"]')!
  expect([...picker.options].map(o => o.value)).toEqual(["Card"])
  modes = ["Cash"]
  await click("Show split")
  expect(picker.value).toBe("Cash")
  modes = []
  await click("Show split")
  expect(picker.options.length).toBe(0)
  expect(button(/^Take UGX/).disabled).toBe(true)
  expect(host.textContent).toContain(noModes)
})

it("settles an outlet bill using the displayed mode after checkout refresh", async () => {
  let payModes = ["Cash", "Card"]
  vi.mocked(call).mockImplementation(async method => method.endsWith(".checkout_context") ? {
    ...checkout(["Cash"]),
    pending_bills: [
      { kind: "pos", name: "MEAL", label: "Restaurant", status: "Open", hint: "", pay_modes: payModes, can_act: true, amount: 100 },
      { kind: "laundry", name: "BAG", label: "Laundry", status: "In Process", hint: "", pay_modes: [], can_act: true, can_mark_ready: true },
    ],
  } : null)
  await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  const picker = host.querySelector<HTMLSelectElement>('[data-testid="pending-bill"] select')!
  await act(async () => {
    picker.value = "Card"
    picker.dispatchEvent(new Event("change", { bubbles: true }))
  })
  expect(picker.value).toBe("Card")
  payModes = ["Cash"]
  await click("Bag is back: mark ready")
  expect(picker.value).toBe("Cash")
  await click("Settle separately")
  expect(call).toHaveBeenCalledWith("kamra.pos.pay_order", { order: "MEAL", mode: "Cash" })
})

function posBill(state: "open" | "paid", paidMode = "Mobile Money") {
  const bill = { name: "MEAL", property: "Restaurant Hotel", label: "Lunch", order_type: "Takeaway", state, status: "Confirmed",
    payment_mode: state === "paid" ? paidMode : "", creation: "2031-03-12 10:00:00",
    items: [], order_total: 100 }
  vi.mocked(call).mockImplementation(async method => {
    switch (method) {
      case "kamra.pos.outlets": return [{ name: "CAFE", outlet_name: "Cafe", gst_rate: 0 }]
      case "kamra.pos.open_orders": return [bill]
      case "kamra.pos.order_detail": return bill
      case "kamra.pos.table_map": return { tables: [] }
      case "kamra.pos.pos_menu": return { categories: [] }
      case "kamra.printing.print_bill": return { unrouted: false }
      default: return []
    }
  })
}

it("revalidates a pending POS settlement against the current home-currency methods", async () => {
  posBill("open")
  mapped = ["Cash", "Card", "Bank Transfer"]
  await render(<POS />)
  for (const key of ["F3", "F4"]) {
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key })) })
  }
  await click("Card")
  mapped = []
  await act(async () => button(/^Confirm Card/).click())
  expect(call).not.toHaveBeenCalledWith("kamra.pos.pay_order", expect.anything())
  await render(<POS />)
  const sheet = host.querySelector('[role="dialog"]')!
  expect(sheet.textContent).toContain(noModes)
  expect(sheet.textContent).not.toContain("Confirm Card")
  mapped = ["Cash", "Bank Transfer"]
  await render(<POS />)
  const labels = [...sheet.querySelectorAll("button")].map(b => b.textContent)
  expect(labels).toContain("Cash")
  for (const mode of ["Card", "Bank Transfer", "Mobile Money"]) expect(labels).not.toContain(mode)
  await act(async () => button(/^Confirm Cash/).click())
  expect(call).toHaveBeenCalledWith("kamra.pos.pay_order", { order: "MEAL", mode: "Cash" })
  expect(unlock).toHaveBeenCalledWith("Restaurant Hotel")
})

it("rechecks the outlet correction buttons before changing a paid bill's mode", async () => {
  posBill("paid")
  mapped = ["Cash", "Card", "Bank Transfer"]
  const view = () => <OrderView name="MEAL" onBack={vi.fn()} onOpenBill={vi.fn()} />
  await render(view())
  await click("Wrong payment mode? Change it")
  // The cache can refresh between rendering a button and handling its click.
  mapped = []
  await click("Card")
  expect(call).not.toHaveBeenCalledWith("kamra.pos.change_payment_mode", expect.anything())
  await render(view())
  expect(host.textContent).toContain(noModes)
  mapped = ["Cash", "Bank Transfer"]
  await render(view())
  const labels = [...host.querySelectorAll("button")].map(b => b.textContent)
  expect(labels).not.toContain("Card")
  expect(labels).not.toContain("Bank Transfer")
  await click("Cash")
  expect(call).toHaveBeenCalledWith("kamra.pos.change_payment_mode", { order: "MEAL", mode: "Cash", reason: "" })
  expect(unlock).toHaveBeenCalledWith("Restaurant Hotel")
})

it("keeps the Cash row's mapped currencies and selects USD under Cash", async () => {
  const cash = { mode: "Cash", currencies: ["UGX", "USD"] }
  const foreignCash = { mode: "Foreign Cash", currencies: ["EUR"] }
  const loc = { payment_modes: ["Cash", "Foreign Cash"], fx_currencies: ["USD", "EUR"],
    cash_fx_posting_mode: "Cash", tender_modes: [cash, foreignCash] }
  const onChange = vi.fn()
  await render(<TenderPicker home="UGX" chosen={{ mode: "Cash", currency: "UGX" }}
    modes={tenderModes(loc, "UGX")} rates={{ USD: 3700, EUR: 4000 }} onChange={onChange} />)
  const buttons = host.querySelectorAll('[aria-label="Tender currency"] button')
  expect([...buttons].map(button => button.textContent)).toEqual(["UGX", "USD"])
  await click("USD")
  expect(onChange).toHaveBeenCalledWith({ mode: "Cash", currency: "USD" })
  expect(tenderModes({ ...loc, tender_modes: [cash], cash_fx_posting_mode: "Foreign Cash" }, "UGX")).toEqual([cash])
})

it("hides POS correction when Cash is the only eligible mode on a Cash bill", async () => {
  posBill("paid", "Cash")
  const view = () => <OrderView name="MEAL" onBack={vi.fn()} onOpenBill={vi.fn()} />
  mapped = ["Cash"]
  await render(view())
  expect(host.textContent).toContain("Paid by Cash")
  expect(host.textContent).not.toContain("Wrong payment mode? Change it")
  expect(host.textContent).not.toContain(noModes)
  mapped = []
  await render(view())
  expect(host.textContent).toContain(noModes)
  expect(host.textContent).not.toContain("Wrong payment mode? Change it")
})

it("collects in the folio property's currency and ignores a late locale from the previous folio", async () => {
  const realMoney = await vi.importActual<typeof money>("../src/lib/money")
  const useLocale = vi.spyOn(money, "useLocale").mockImplementation(realMoney.useLocale)
  const previous = getCurrentProperty()
  const confirmed = getCurrentProperty({ confirmedOnly: true })
  setCurrentProperty("UGX Hotel", { confirmed: true })
  const propertyLocale = (currency: string, mode: string) => ({
    currency, payment_modes: [mode], tender_modes: [{ mode, currencies: [currency] }],
  })
  let resolveFirst!: (value: ReturnType<typeof propertyLocale>) => void
  const lateLocale = new Promise<ReturnType<typeof propertyLocale>>(resolve => { resolveFirst = resolve })
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".property_locale")) {
      if (args?.property === "First Hotel") return lateLocale
      if (args?.property === "KWD Hotel") return propertyLocale("KWD", "Cash")
      return propertyLocale("UGX", "Card")
    }
    if (method.endsWith(".folio_invoice")) {
      const first = args?.folio === "FIRST"
      return {
        folio: { name: args?.folio, property: first ? "First Hotel" : "KWD Hotel", status: "Open",
          charges: [], payments: [], balance: 12.375, charges_total: 12.375,
          grand_total: 12.375, tax_total: 0, payments_total: 0 },
        property: { name: first ? "First Hotel" : "KWD Hotel", currency: "KWD" }, stay: {}, gst_summary: [],
      }
    }
    return []
  })
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/billing/FIRST"]}>
      <Link to="/billing/SECOND">Next folio</Link>
      <Routes><Route path="/billing/:name" element={<FolioView />} /></Routes>
    </MemoryRouter>))
    expect(call).toHaveBeenCalledWith("kamra.api.property_locale", { property: "First Hotel" })
    expect(button(/^Record$/).disabled).toBe(true)
    await act(async () => host.querySelector<HTMLAnchorElement>('a[href="/billing/SECOND"]')!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.property_locale", { property: "KWD Hotel" })
    expect(call).toHaveBeenCalledWith("kamra.ledger.list_exchange_rates", { property: "KWD Hotel" })
    await act(async () => resolveFirst(propertyLocale("KWD", "Card")))
    const selected = (label: string) =>
      host.querySelector(`[aria-label="${label}"] [aria-pressed="true"]`)?.textContent
    expect(selected("Payment mode")).toBe("Cash")
    expect(selected("Tender currency")).toBe("KWD")
    expect(button(/^Record$/).disabled).toBe(false)
    expect(getCurrentProperty()).toBe("UGX Hotel")
  } finally {
    useLocale.mockRestore()
    setCurrentProperty(previous, { confirmed: previous === confirmed })
  }
})

it("offers standalone foreign notes to a cashier who cannot take domestic Cash", async () => {
  const modes = tenderModes({ currency: "UGX", tender_modes: null, payment_modes: [],
    cash_fx_posting_mode: "Foreign Cash", cashier_allowed_modes: ["Foreign Cash"], fx_currencies: ["USD"],
  }, "UGX")
  expect(modes).toEqual([{ mode: "Foreign Cash", currencies: ["USD"] }])
  const onChange = vi.fn()
  await render(<TenderPicker home="UGX" chosen={{ mode: "Foreign Cash", currency: "" }}
    modes={modes} rates={{ USD: 3700 }} onChange={onChange} />)
  await click("USD")
  expect(onChange).toHaveBeenCalledWith({ mode: "Foreign Cash", currency: "USD" })
})

it("keeps standalone notes independent of a property override for domestic Cash", () => {
  const loc = { currency: "UGX", tender_modes: null, payment_modes: [], fx_currencies: ["USD"],
    cash_fx_posting_mode: null, foreign_cash_mode: "Foreign Cash", cashier_allowed_modes: ["Foreign Cash"] }
  expect(tenderModes(loc, "UGX")).toEqual([{ mode: "Foreign Cash", currencies: ["USD"] }])
  expect(tenderModes({ ...loc, payment_modes: ["Cash"], cashier_allowed_modes: ["Cash", "Foreign Cash"],
    cash_fx_posting_mode: "Cash" }, "UGX")).toEqual([
    { mode: "Cash", currencies: ["UGX", "USD"] }, { mode: "Foreign Cash", currencies: ["USD"] },
  ])
})

async function openRefundFolio({ failLocale = false } = {}) {
  const realMoney = await vi.importActual<typeof money>("../src/lib/money")
  const useLocale = vi.spyOn(money, "useLocale").mockImplementation(realMoney.useLocale)
  const previous = getCurrentProperty()
  const confirmed = getCurrentProperty({ confirmedOnly: true })
  setCurrentProperty("UGX Hotel", { confirmed: true })
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".property_locale")) {
      if (args?.property === "KWD Hotel" && failLocale) throw new Error("Locale unavailable")
      return args?.property === "KWD Hotel"
        ? { currency: "KWD", payment_modes: ["KNET"] }
        : { currency: "UGX", payment_modes: ["Mobile Money"] }
    }
    if (method.endsWith(".folio_invoice")) {
      if (args?.folio === "NEXT") return new Promise(() => {})
      return {
        folio: { name: "BILL", property: "KWD Hotel", status: "Open", payment_method: "Company Credit",
          charges: [], payments: [{ name: "PAY", mode: "Cash", amount: 10, posting_date: "2031-03-12" }],
          balance: -10, charges_total: 0, grand_total: 0, tax_total: 0, payments_total: 10 },
        property: { name: "KWD Hotel", currency: "KWD" }, stay: {}, gst_summary: [],
      }
    }
    if (method.endsWith(".folio_windows_overview")) return {
      windows: [{ name: "BILL", status: "Open", payment_method: "Company Credit" }],
    }
    if (method.endsWith(".payment_correction_options")) return {
      actions: [{ id: "partial_refund", label: "Partial refund", requires: [],
        reason_codes: [{ name: "REF", description: "Return credit", requires_supervisor: 0 }] }],
      blocked: [], supervisors: [], refund_cap: 10,
    }
    return []
  })
  await act(async () => root.render(<MemoryRouter initialEntries={["/billing/BILL"]}>
    <Link to="/billing/NEXT">Next folio</Link>
    <Routes><Route path="/billing/:name" element={<FolioView />} /></Routes>
  </MemoryRouter>))
  return () => {
    useLocale.mockRestore()
    setCurrentProperty(previous, { confirmed: previous === confirmed })
  }
}

async function fillPartialRefund() {
  await click("Correct…")
  for (const [label, value] of [["Reason note", "Return credit"], ["Refund amount", "1.25"]]) {
    const input = host.querySelector<HTMLInputElement>(`[aria-label="${label}"]`)!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
      input.dispatchEvent(new Event("input", { bubbles: true }))
    })
  }
}

it("removes the previous folio's open refund form while the next invoice loads", async () => {
  const restore = await openRefundFolio()
  try {
    await fillPartialRefund()
    expect(button(/^Confirm correction$/).disabled).toBe(false)
    await act(async () => host.querySelector<HTMLAnchorElement>('a[href="/billing/NEXT"]')!.click())
    expect(host.querySelector('[aria-label="Refund amount"]')).toBeNull()
    expect(host.textContent).toContain("Loading")
  } finally { restore() }
})

it("blocks partial refunds when the current folio's locale fails to load", async () => {
  const restore = await openRefundFolio({ failLocale: true })
  try {
    await fillPartialRefund()
    const confirm = button(/^Confirm correction$/)
    expect(confirm.disabled).toBe(true)
    await act(async () => confirm.click())
    expect(call).not.toHaveBeenCalledWith("kamra.api.correct_folio_payment", expect.anything())
  } finally { restore() }
})

it("edits a KWD folio window with its own methods and preserves its stored billing method", async () => {
  const restore = await openRefundFolio()
  try {
    await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="edit-window-payee-btn"]')!.click())
    const picker = host.querySelector<HTMLSelectElement>('[aria-label="Window payment method"]')!
    expect(picker.value).toBe("Company Credit")
    expect([...picker.options].map(option => option.value)).toEqual(["", "KNET", "Company Credit"])
    await act(async () => {
      picker.value = "KNET"
      picker.dispatchEvent(new Event("change", { bubbles: true }))
    })
    await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="save-window-payee-btn"]')!.click())
    expect(call).toHaveBeenCalledWith("kamra.payment_transfers.update_folio_window",
      expect.objectContaining({ folio: "BILL", payment_method: "KNET" }))
  } finally { restore() }
})

it.each(["confirm", "edit", "close", "unmount"])("honors %s while waiting for the trip advance tills", async action => {
  const trip = { name: "ITN-1", status: "Confirmed", guest_name: "Musa", total: 100,
    legs: [{ reservation: "R", property: "A", status: "Confirmed" }] }
  const legs = [["B", 25], ["A", 0], ["B", 25], ["C", 50]].map(([property, share], i) => ({
    reservation: `R-${i}`, property, property_name: `Hotel ${property}`, share, advance_due: share, advance_percent: 100,
  }))
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".list_itineraries")) return [trip]
    if (method.endsWith(".get_itinerary") || method.endsWith(".record_trip_advance")) return trip
    if (method.endsWith(".trip_advance_preview")) return {
      currency: "UGX", currency_symbol: "UGX ", legs, amount: 100, payment_modes: ["Cash"],
    }
    return null
  })
  let release!: () => void
  const locked = new Promise<void>(resolve => { release = resolve })
  unlock.mockImplementation(async property => { if (property === "C") await locked })
  try {
    await render(<CRS />)
    await act(async () => button(/ITN-1/).click())
    await click("Take trip advance")
    await act(async () => button(/^Take UGX/).click())
    expect(unlock.mock.calls).toEqual([["B"], ["C"]])
    expect(call).not.toHaveBeenCalledWith("kamra.crs.record_trip_advance", expect.anything())
    if (action === "edit") {
      const field = host.querySelector<HTMLInputElement>('input[aria-label="Amount"]')!
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, "50")
        field.dispatchEvent(new Event("input", { bubbles: true }))
      })
    } else if (action === "close") {
      await act(async () => [...host.querySelectorAll("button")].reverse().find(b => b.textContent === "Close")!.click())
    } else if (action === "unmount") {
      await render(null)
    }
    await act(async () => release())
    if (action === "confirm") {
      expect(call).toHaveBeenCalledWith("kamra.crs.record_trip_advance", expect.objectContaining({ amount: 100 }))
    } else {
      expect(call).not.toHaveBeenCalledWith("kamra.crs.record_trip_advance", expect.anything())
    }
  } finally {
    release()
    unlock.mockReset()
  }
})

it("formats the trip and leg advance in KWD when workspace money is USD", async () => {
  const money = await vi.importActual<typeof import("../src/lib/money")>("../src/lib/money")
  const workspace = money.locale()
  const previous = workspace.currency
  workspace.currency = "USD"
  try {
    const trip = { name: "ITN-1", status: "Confirmed", guest_name: "Musa", total: 10.01, advance_due: 1.001,
      legs: [{ reservation: "R", property: "Hotel", status: "Confirmed", currency: "KWD", currency_symbol: "KD ",
        amount_after_tax: 10.01, advance_percent: 10, deposit_due: 1.001 }] }
    vi.mocked(call).mockImplementation(async method => method.endsWith(".list_itineraries") ? [trip]
      : method.endsWith(".get_itinerary") ? trip : null)
    await render(<CRS />)
    await act(async () => button(/ITN-1/).click())
    expect.soft(host.textContent).toContain("advance due KD 1.001")
    expect(host.querySelector("ol")?.textContent).toContain("Advance due KD 1.001 (10%)")
  } finally { workspace.currency = previous }
})
