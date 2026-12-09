// @vitest-environment jsdom
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import GroupControl from "../src/components/GroupControl"
import { StayBilling } from "../src/components/RoomStayPanels"
import type { RoomDetail } from "../src/lib/rooms"
import { call } from "../src/lib/api"

import CRS from "../src/screens/CRS"
import CheckOutDialog from "../src/components/CheckOutDialog"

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
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: (property?: string) => ({ status: {required: true}, ensureUnlocked: (target = property) => unlock(target) }) }))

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
      pickup: [], money: { due: 100, deposits: 0, deposit_due: 30 }, attrition: {}, room_types: [], rooming_list: [],
      master_folio: "F", master_folio_status: "Open", master_folio_balance: 100,
    }
    if (method.endsWith(".group_master_folio")) return {folio: "F"}
    if (method.endsWith(".posted_receipt_action")) return {payment: "P", preference: "ask"}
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

const rows = ["P1", "P2"].map(payment => ({folio: "F", payment, kind: "Payment"}))
const receiptLinks = () => [...host.querySelectorAll("a")].filter(a => a.pathname.startsWith("/receipt/"))

async function checkoutStep(ctx: object, step: RegExp, billing = false) {
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".billing_documents")) return {available: billing, invoice: {doctype: "Sales Invoice", name: "SI-42"}, receipts: [], credit_notes: []}
    if (method.endsWith(".checkout_context")) return ctx
    if (method.endsWith(".add_folio_payments")) return {rows}
    if (method.endsWith(".refund_folio_payment")) return {refund: "R1"}
    return "ask"
  })
  await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  await act(async () => button(step).click())
}

it("offers each posted split payment separately", async () => {
  await checkoutStep(checkout(["Cash"]), /Payment/)
  await act(async () => button(/^Collect UGX/).click())
  expect(receiptLinks().map(a => [a.textContent, a.pathname])).toEqual(
    rows.map(r => ["Print receipt", "/receipt/F/" + r.payment]))
})

it("clears receipt links and the popup notice when switching reservations", async () => {
  const open = vi.spyOn(window, "open").mockReturnValue(null)
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".checkout_context")) return {...checkout(["Cash"]), property: "Stay Hotel",
      reservation: {name: args?.reservation, status: "Checked In"}}
    if (method.endsWith(".receipt_print_preference")) return "always"
    if (method.endsWith(".add_folio_payments")) return {rows: rows.slice(0, 1)}
    return null
  })
  try {
    await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
    await act(async () => button(/Payment/).click())
    await act(async () => button(/^Collect UGX/).click())
    expect(receiptLinks().map(a => a.pathname)).toEqual(["/receipt/F/P1"])
    expect(host.textContent).toMatch(/blocked a receipt window/i)
    await render(<CheckOutDialog reservation="COMPANION" onDone={vi.fn()} onClose={vi.fn()} />)
    await act(async () => button(/Payment/).click())
    expect(receiptLinks()).toHaveLength(0)
    expect(host.textContent).not.toMatch(/blocked a receipt window/i)
  } finally { open.mockRestore() }
})

it("offers the posted refund voucher", async () => {
  await checkoutStep({...checkout(["Cash"]), actions: [{id:"refund_local", enabled:true, folio:"F"}],
    refunds: [{kind: "folio", folio: "F", amount: 30, mode: "Cash"}],
    refund: {F: {due:30, tenders:[{row:"P", mode:"Cash", refundable:30}], enabled_modes:["Cash"],
      lanes:{L1:{enabled:false,limit:0}}, cash_payout:{enabled:true}, pending_requests:[]}}}, /Payment/)
  await act(async () => button(/^Refund UGX/).click())
  expect(receiptLinks().map(a => [a.textContent, a.pathname])).toContainEqual(["Print refund voucher", "/receipt/F/R1"])
})

it.each([true, false])("shows the ERP tax invoice with email capability %s", async available => {
  await checkoutStep({...checkout(["Cash"]), reservation: {status: "Checked Out"}, folios: [{
    folio: "F", folio_type: "Guest", status: "Closed", charges: [], sales_invoice: "SI-42",
    invoice_number: "INV-99", fiscal_state: "fiscalised", fiscal_is_final: true, receipts: rows,
  }]}, /Invoice/, available)
  expect(host.textContent?.includes("Email invoice and receipts")).toBe(available)
  for (const label of ["SI-42", "Issued", "Receipts (2)", "Print tax invoice"]) expect(host.textContent).toContain(label)
  expect(receiptLinks().map(a => a.pathname)).toEqual(["/receipt/F/P1", "/receipt/F/P2"])
})

it("links a recorded security deposit", async () => {
  const deposit = { history: [{kind: "Collected", amount: 30, folio: "F", payment: "P"}],
    status: "Collected", held: 30 } as unknown as SecurityDepositState
  await render(<SecurityDepositPanel reservation="R" deposit={deposit} canStart onChanged={vi.fn()} />)
  expect(receiptLinks().map(a => a.pathname)).toContain("/receipt/F/P")
})

it("offers the receipt for a group advance", async () => {
  await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
  await click("Take deposit")
  await click("Receive")
  expect(receiptLinks().map(a => a.pathname)).toContain("/receipt/F/P")
})

it("offers the receipt after a room stay payment", async () => {
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".reservation_folios")) return [{name: "F", status: "Open", folio_type: "Guest", balance: 100}]
    if (method.endsWith(".posted_receipt_action")) return {payment: "P", preference: "ask"}
    return null
  })
  await render(<StayBilling d={{ stay: { name: "R" } } as RoomDetail} onChanged={vi.fn()} />)
  await click("Record payment")
  expect(receiptLinks().map(a => a.pathname)).toContain("/receipt/F/P")
})

it.each([
  [null, "Not fiscal", "Print invoice"],
  ["unverified", "Fiscal status unavailable", "Print folio"],
])("shows the matching status and print action for %s", async (state, status, label) => {
  await checkoutStep({...checkout(["Cash"]), reservation: {status: "Checked Out"}, folios: [{
    folio: "F", folio_type: "Guest", status: "Closed", charges: [], sales_invoice: "SI-1",
    fiscal_state: state, fiscal_is_final: false, accounting_invoice_resolved: true,
  }]}, /Invoice/)
  expect(host.textContent).toContain(status)
  expect([...host.querySelectorAll("a")].map(link => link.textContent?.trim())).toContain(label)
})

it("prints a folio when the stored invoice failed payer validation", async () => {
  await checkoutStep({...checkout(["Cash"]), reservation: {status: "Checked Out"}, folios: [{
    folio: "F", folio_type: "Guest", status: "Closed", charges: [], invoice_number: "OLD",
    sales_invoice: null, accounting_invoice_resolved: false,
  }]}, /Invoice/)
  expect(host.textContent).toContain("Print folio")
})

it.each(["pending", "sandbox"])("prints a folio for a %s fiscal document", async scenario => {
  await checkoutStep({...checkout(["Cash"]), reservation: {status: "Checked Out"}, folios: [{
    folio: "F", folio_type: "Guest", status: "Closed", charges: [], sales_invoice: "SI-1",
    fiscal_state: scenario === "sandbox" ? "fiscalised" : "pending", fiscal_is_final: false,
    fiscal_sandbox: scenario === "sandbox",
  }]}, /Invoice/)
  expect(host.textContent).toContain(scenario === "sandbox" ? "Test fiscal number - not a valid tax invoice" : "Fiscal document pending")
  expect(host.textContent).toContain("Print folio")
  expect(host.textContent).not.toContain("Print tax invoice")
  expect(host.textContent).not.toContain("Issued")
})

it.each(["always", "never"])("waits for the %s preference before enabling collection", async preference => {
  let resolve!: (value: string) => void
  const setting = new Promise<string>(done => { resolve = done })
  const redirect = vi.fn()
  const open = vi.spyOn(window, "open").mockReturnValue({location: {replace: redirect}} as unknown as Window)
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".checkout_context")) return {...checkout(["Cash"]), property: "Stay Hotel",
      pin_required: true, collect: [{folio: "F", folio_type: "Guest", amount: 50}, {folio: "G", folio_type: "Guest", amount: 50}]}
    if (method.endsWith(".add_folio_payments")) return {rows}
    if (method.endsWith(".receipt_print_preference")) return setting
    return null
  })
  try {
    await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
    await act(async () => button(/Payment/).click())
    const collect = button(/^Collect UGX/)
    expect(collect.disabled).toBe(true)
    await act(async () => collect.click())
    expect(call).not.toHaveBeenCalledWith("kamra.api.add_folio_payments", expect.anything())
    expect(receiptLinks()).toHaveLength(0)
    await act(async () => resolve(preference))
    expect(collect.disabled).toBe(false)
    await act(async () => {
      collect.click()
      expect(open).toHaveBeenCalledTimes(preference === "always" ? 2 : 0)
    })
    expect(redirect.mock.calls.flat()).toEqual(preference === "always" ? ["/receipt/F/P1", "/receipt/F/P2"] : [])
    if (preference === "never") expect(receiptLinks()).toHaveLength(0)
  } finally { open.mockRestore() }
})

it("keeps a printable link and explains a blocked receipt popup", async () => {
  const open = vi.spyOn(window, "open").mockReturnValue(null)
  const ctx = {...checkout(["Cash"]), property: "Stay Hotel"}
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".checkout_context")) return ctx
    if (method.endsWith(".receipt_print_preference")) return "always"
    if (method.endsWith(".add_folio_payments")) return {rows: rows.slice(0, 1)}
    return null
  })
  try {
    await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
    await act(async () => button(/Payment/).click())
    await act(async () => button(/^Collect UGX/).click())
    expect(receiptLinks().map(a => a.pathname)).toEqual(["/receipt/F/P1"])
    expect(host.querySelector('[role="status"]')?.textContent).toMatch(/blocked.*Print receipt/i)
    expect(open).toHaveBeenCalledTimes(1)
  } finally { open.mockRestore() }
})

it.each(["group", "room", "trip"])("restores receipt links on opening an already-paid %s", async panel => {
  const mock = vi.mocked(call).getMockImplementation()!
  const trip = {name: "ITN-1", status: "Confirmed", guest_name: "Guest", total: 100,
    legs: [{reservation: "R", property: "P", status: "Confirmed"}], receipts: rows}
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".list_itineraries")) return [trip]
    if (method.endsWith(".get_itinerary")) return trip
    if (method.endsWith(".reservation_folios")) return [{name: "F", status: "Open", folio_type: "Guest", receipts: rows}]
    if (method.endsWith(".group_detail")) return {...await mock(method, args) as object, receipts: rows}
    return mock(method, args)
  })
  if (panel === "group") await render(<GroupControl row={{name: "G"}} reload={vi.fn()} />)
  if (panel === "room") await render(<StayBilling d={{stay: {name: "R"}} as RoomDetail} onChanged={vi.fn()} />)
  if (panel === "trip") {
    await render(<CRS />)
    await act(async () => button(/ITN-1/).click())
  }
  expect(receiptLinks().map(a => a.pathname)).toEqual(["/receipt/F/P1", "/receipt/F/P2"])
})

async function openMoneyForm(panel: string, setting: Promise<string>) {
  const mock = vi.mocked(call).getMockImplementation()!
  const trip = {name: "ITN-1", status: "Confirmed", guest_name: "Guest", total: 100,
    legs: [{reservation: "R", property: "P", status: "Confirmed"}]}
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".receipt_print_preference")) return setting
    if (method.endsWith(".reservation_folios")) return [{name: "F", status: "Open", folio_type: "Guest", balance: 100}]
    if (method.endsWith(".posted_receipt_action")) return {payment: "P", preference: "always"}
    if (method.endsWith(".settle_group_bill")) return {rows: [{folio: "F", payment: "P", kind: "Payment"}], closed: true}
    if (method.endsWith(".list_itineraries")) return [trip]
    if (method.endsWith(".get_itinerary")) return trip
    if (method.endsWith(".trip_advance_preview")) return {
      currency: "UGX", currency_symbol: "UGX ", legs: [{...trip.legs[0], share: 100, advance_due: 100}],
      amount: 100, payment_modes: ["Cash"], print_preferences: {P: await setting},
    }
    if (method.endsWith(".record_trip_advance")) return {...trip, receipt_folios: [{reservation: "R", folio: "F"}]}
    return mock(method, args)
  })
  if (panel === "room") {
    await render(<StayBilling d={{stay: {name: "R"}, room: {property: "P"}} as RoomDetail} onChanged={vi.fn()} />)
    return /^Record payment$/
  }
  if (panel === "trip") {
    await render(<CRS />)
    await act(async () => button(/ITN-1/).click())
    await click("Take trip advance")
    return /^Take UGX/
  }
  await render(<GroupControl row={{name: "G"}} reload={vi.fn()} />)
  if (panel === "settlement") {
    await click("Bill")
    await click("Settle group bill")
    return /^Collect and close$/
  }
  await click("Take deposit")
  return /^Receive$/
}

it.each(["group", "settlement", "room", "trip"])("shows the %s receipt when a popup is blocked", async panel => {
  let loaded!: (value: string) => void
  const setting = new Promise<string>(resolve => { loaded = resolve })
  const open = vi.spyOn(window, "open").mockReturnValue(null)
  try {
    const action = await openMoneyForm(panel, setting)
    if (panel !== "trip") expect(button(action).disabled).toBe(true)
    else expect([...host.querySelectorAll("button")].some(b => action.test(b.textContent ?? ""))).toBe(false)
    await act(async () => loaded("always"))
    await act(async () => {
      button(action).click()
      expect(open).toHaveBeenCalledTimes(1)
    })
    expect(open).toHaveBeenCalledTimes(1)
    expect(receiptLinks().map(link => link.pathname)).toContain("/receipt/F/P")
    expect(host.textContent).toMatch(/blocked a receipt window/i)
  } finally { open.mockRestore() }
})

it.each(["group", "settlement", "room", "trip"])("closes the reserved %s receipt when authorization is cancelled", async panel => {
  const close = vi.fn()
  const open = vi.spyOn(window, "open").mockReturnValue({close} as unknown as Window)
  unlock.mockRejectedValueOnce(new Error("PIN cancelled"))
  try {
    const action = await openMoneyForm(panel, Promise.resolve("always"))
    await act(async () => button(action).click())
    expect(close).toHaveBeenCalledOnce()
    expect(call).not.toHaveBeenCalledWith(expect.stringMatching(/\.(add_folio_payment|settle_group_bill|record_trip_advance)$/), expect.anything())
    expect(receiptLinks()).toHaveLength(0)
  } finally { open.mockRestore() }
})

it("reuses the group collection key after a lost response and renews it for the next collection", async () => {
  const action = await openMoneyForm("settlement", Promise.resolve("ask"))
  const handler = vi.mocked(call).getMockImplementation()!
  const keys: unknown[] = []
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".settle_group_bill")) {
      keys.push(args?.idempotency_key)
      if (keys.length === 1) throw new Error("Lost response")
      return { rows: [], closed: false }
    }
    return handler(method, args)
  })
  await act(async () => button(action).click())
  await act(async () => button(action).click())
  await click("Settle group bill")
  await act(async () => button(action).click())
  expect(keys).toHaveLength(3)
  expect(keys[0]).toEqual(expect.any(String))
  expect(keys[1]).toBe(keys[0])
  expect(keys[2]).not.toBe(keys[0])
})

it.each(["fx", "payment"])("clears a governed %s difference in the Payment step", async kind => {
  const settlement = { kind, folio: "F", residual: -54, clearable: true, modified: "version-1",
    foreign_currency: "USD", foreign_charges: 99, foreign_payments: 99 }
  await checkoutStep({ ...checkout(["Cash"]), settlement, collect: [],
    actions: [{id:"refund_local", enabled:true, folio:"F"}],
    refunds: [{kind: "folio", folio: "F", amount: 54, mode: "Cash"}],
    refund: {F: {due:54, tenders:[{row:"P", mode:"Cash", refundable:54}], enabled_modes:["Cash"],
      lanes:{L1:{enabled:false,limit:0}}, cash_payout:{enabled:true}, pending_requests:[]}} }, /Payment/)
  expect(host.textContent).toContain(kind === "fx" ? "exchange rates" : "settlement tolerance")
  expect([...host.querySelectorAll("button")].some(b => /^Refund /.test(b.textContent ?? ""))).toBe(false)
  await act(async () => button(/Clear .*54.*continue/i).click())
  expect(call).toHaveBeenCalledWith("kamra.api.clear_settlement_difference", {
    folio: "F", idempotency_key: expect.any(String), expected_modified: "version-1",
  })
})

it("keeps ordinary settlement actions outside tolerance", async () => {
  await checkoutStep({ ...checkout(["Cash"]), settlement: { clearable: false } }, /Payment/)
  expect(host.textContent).not.toMatch(/Clear .*continue/i)
})

it("offers each eligible window while retaining other window payments", async () => {
  const settlements = ["F", "G"].map((folio, i) => ({
    folio, kind: "payment", clearable: true, residual: 2 + i, modified: "version-" + folio,
  }))
  await checkoutStep({ ...checkout(["Cash"]), settlements, collect: [
    { folio: "H", amount: 50, folio_type: "Guest" },
  ], refunds: [] }, /Payment/)
  expect(host.textContent).toContain("H")
  await act(async () => button(/Clear .*3.*continue/i).click())
  expect(call).toHaveBeenCalledWith("kamra.api.clear_settlement_difference", {
    folio: "G", idempotency_key: expect.any(String), expected_modified: "version-G",
  })
})

it("explains a partial foreign payment without promising the guest paid in full", async () => {
  const settlement = { kind: "fx", folio: "F", residual: 47, clearable: true, modified: "version-2",
    foreign_currency: "USD", foreign_charges: 99, foreign_payments: 98.99 }
  await checkoutStep({ ...checkout(["Cash"]), settlement }, /Payment/)
  expect(host.textContent).toContain("USD 98.99")
  expect(host.textContent).toContain("FX tolerance")
  expect(host.textContent).not.toContain("comes from exchange rates")
})
