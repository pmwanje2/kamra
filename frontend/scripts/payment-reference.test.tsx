// @vitest-environment jsdom
// One charge is recorded once: the desk sees why a reference was refused, and confirms a real split.
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import CheckOutDialog from "../src/components/CheckOutDialog"
import DepositPanel, { type DepositState } from "../src/components/DepositPanel"
import GroupControl from "../src/components/GroupControl"
import { StayBilling } from "../src/components/RoomStayPanels"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import FolioView from "../src/screens/FolioView"
import { call } from "../src/lib/api"
import type { RoomDetail } from "../src/lib/rooms"

const MODES = vi.hoisted(() => ["Cash", "Card", "Mobile Money"])
vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  // one object, as the real hook gives: a new one each render would never settle
  const settled = {
    ...money.locale(), currency: "UGX", payment_modes: MODES, outlet_payment_modes: MODES, fx_currencies: [],
    payment_tender_types: { Cash: "Cash", Card: "Card", "Mobile Money": "Instant" },
    tender_modes: MODES.map(mode => ({ mode, currencies: ["UGX"] })),
  }
  return { ...money, locale: () => settled, useLocale: () => settled }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: vi.fn(), getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Hotel Admin", "Front Desk"] }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({ ensureUnlocked: async () => {}, withPin: async (fn: () => unknown) => fn() }) }))

const SHARED = "KMR-PAY-004: AUTH 77 is already used for UGX 50,000 by Card on FOL-1."
const DUPLICATE = "KMR-PAY-003: AUTH 77 is already recorded on this bill."
const REASON = 'input[aria-label="Reason for the split"]'
const WRITERS = /\.(add_folio_payments?|settle_group_bill|record_advance|collect_security_deposit)$/

let host: HTMLDivElement
let root: Root
let answer: (args: Record<string, unknown>) => Promise<unknown>
let otherwise: unknown
const refusal = (message: string) => Object.assign(new Error(), {
  status: 417, body: JSON.stringify({ exc_type: "ValidationError", _server_messages: JSON.stringify([JSON.stringify({ message })]) }) })
/** The server keeps refusing until it is told why the reference is used again. */
const untilConfirmed = async (args: Record<string, unknown>) => {
  if (!JSON.stringify(args).includes("shared_reference_reason")) throw refusal(SHARED)
  return { rows: [], folio: "F", deposit: {}, closed: false }
}
beforeEach(() => {
  answer = untilConfirmed
  otherwise = null
  vi.clearAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (WRITERS.test(method)) return answer(args!)
    if (method.endsWith(".receipt_print_preference")) return "never"
    if (method.endsWith(".reservation_folios")) return [{ name: "F", status: "Open", folio_type: "Guest", balance: 74000 }]
    if (method.endsWith(".group_master_folio")) return { folio: "F" }
    if (method.endsWith(".checkout_context")) return {
      reservation: { name: "R", status: "Checked In" }, property: "Hotel", currency: "UGX", currency_symbol: "UGX ",
      payment_modes: MODES, till_open: true, till: { open: true }, folios: [], groups: {},
      totals: { owed: 74000, refund_due: 0 }, billing: { rules: [] }, actions: {}, sop: { steps: [] },
      collect: [{ folio: "F", folio_type: "Guest", amount: 74000 }], refunds: [],
      pending_bills: [], blockers: [], notices: [], companions: [], city_ledger: [],
    }
    if (method.endsWith(".group_detail")) return {
      group: { name: "G", property: "Hotel", status: "Confirmed", group_name: "Conference", rooms_total: 1 },
      pickup: [], money: { due: 74000, deposits: 0, deposit_due: 74000 }, attrition: {}, room_types: [], rooming_list: [],
      master_folio: "F", master_folio_status: "Open", master_folio_balance: 74000,
    }
    if (method.endsWith(".folio_invoice")) return {
      property: { name: "Hotel", currency: "UGX" }, stay: {}, gst_summary: [],
      folio: { name: "F", property: "Hotel", status: "Open", charges: [], payments: [], balance: 74000,
        charges_total: 74000, grand_total: 74000, tax_total: 0, payments_total: 0 },
    }
    return otherwise
  })
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

const render = (panel: ReactNode) => act(async () => root.render(<MemoryRouter initialEntries={["/billing/F"]}>{panel}</MemoryRouter>))
function button(label: string | RegExp) {
  const match = [...host.querySelectorAll("button")].find(b => typeof label === "string"
    ? b.textContent?.trim() === label : label.test(b.textContent ?? ""))
  expect(match, String(label)).toBeDefined()
  return match!
}
const click = (label: string | RegExp) => act(async () => button(label).click())
const references = () => [...host.querySelectorAll("input")].filter(field => /^(Reference|Card slip)/.test(
  field.getAttribute("aria-label") || field.placeholder || field.closest("label")?.textContent || ""))
const REFERENCE = "the reference"
async function set(selector: string, value: string, index = 0) {
  const field = selector === REFERENCE ? references()[index]
    : host.querySelectorAll<HTMLInputElement | HTMLSelectElement>(selector)[index]
  expect(field, `${selector} ${index}`).toBeDefined()
  const type = field instanceof HTMLSelectElement ? HTMLSelectElement : HTMLInputElement
  await act(async () => {
    Object.getOwnPropertyDescriptor(type.prototype, "value")!.set!.call(field, value)
    field.dispatchEvent(new Event(field instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }))
  })
}
const sent = () => vi.mocked(call).mock.calls.filter(([method]) => WRITERS.test(method)).map(([, args]) => args!)

/** Refused, asked for the reason, taken with it. */
async function confirmSplit(record: string | RegExp) {
  expect(host.querySelector(REASON)).toBeNull()
  await click(record)
  expect(host.textContent).toContain("AUTH 77 is already used")
  expect(button(record).disabled).toBe(true)
  await set(REASON, "   ")
  expect(button(record).disabled).toBe(true)
  await set(REASON, " One slip for two rooms ")
  await click(record)
  const [refused, taken] = sent()
  expect(JSON.stringify(refused)).not.toContain("shared_reference_reason")
  expect(host.querySelector(REASON)).toBeNull()
  return taken
}
const CONFIRMED = { reference: "AUTH 77", shared_reference_reason: "One slip for two rooms" }
const stay = <StayBilling d={{ stay: { name: "R" }, room: { property: "Hotel" } } as RoomDetail} onChanged={vi.fn()} />
const folio = () => {
  otherwise = []
  return render(<Routes><Route path="/billing/:name" element={<FolioView />} /></Routes>)
}

describe("a reference that is already used", () => {
  it("is confirmed as a split on the room screen", async () => {
    await render(stay)
    await set('select[aria-label="Payment mode"]', "Card")
    await set(REFERENCE, "AUTH 77")
    expect(await confirmSplit("Record payment")).toMatchObject(CONFIRMED)
  })

  it("is confirmed as a split on the folio", async () => {
    await folio()
    await click("Card")
    await set(REFERENCE, "AUTH 77")
    expect(await confirmSplit("Record")).toMatchObject(CONFIRMED)
  })

  it("is confirmed as a split for a booking deposit", async () => {
    const deposit = { due: 74000, can_take: true } as unknown as DepositState
    await render(<DepositPanel reservation="R" property="Hotel" deposit={deposit} onChanged={vi.fn()} />)
    await click("Record payment")
    await click("Card")
    await set(REFERENCE, "AUTH 77")
    expect(await confirmSplit(/^Record /)).toMatchObject(CONFIRMED)
  })

  it("is confirmed as a split for a security deposit", async () => {
    const deposit = { history: [], status: "Required", can_collect: true, due: 74000, refund_lane: "native" } as unknown as SecurityDepositState
    await render(<SecurityDepositPanel reservation="R" property="Hotel" deposit={deposit} canStart onChanged={vi.fn()} />)
    await click("Collect deposit")
    await click("Card")
    await set(REFERENCE, "AUTH 77")
    expect(await confirmSplit(/^Collect (?!deposit)/)).toMatchObject(CONFIRMED)
  })

  it("is confirmed as a split on a group bill and a group deposit", async () => {
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click("Settle group bill")
    await set('select[aria-label="Payment mode"]', "Card")
    await set(REFERENCE, "AUTH 77")
    expect(await confirmSplit("Collect and close")).toMatchObject(CONFIRMED)
    vi.mocked(call).mockClear()
    await click(/Bill/)
    await click("Take deposit")
    await set('select[aria-label="Payment mode"]', "Card")
    await set(REFERENCE, "AUTH 77")
    expect(await confirmSplit("Receive")).toMatchObject({ ...CONFIRMED, kind: "Advance" })
  })

  it("is confirmed at check-out for the line that uses it only", async () => {
    await render(<CheckOutDialog reservation="R" property="Hotel" onDone={vi.fn()} onClose={vi.fn()} />)
    await click(/Payment/)
    await set('select[aria-label="Payment mode"]', "Card")
    await set('input[type="number"]', "50000")
    await set(REFERENCE, "auth 77")
    await click("+ Add another payment mode")
    await set('select[aria-label="Payment mode"]', "Mobile Money", 1)
    await set(REFERENCE, "MM-1", 1)
    const { payments } = await confirmSplit(/^Collect UGX/) as { payments: unknown[] }
    expect(payments).toEqual([
      expect.objectContaining({ ...CONFIRMED, reference: "auth 77", amount: 50000 }),
      expect.not.objectContaining({ shared_reference_reason: expect.anything() }),
    ])
  })

  it("asks for no reason when the same charge is on the bill already", async () => {
    answer = async () => { throw refusal(DUPLICATE) }
    await render(stay)
    await set('select[aria-label="Payment mode"]', "Card")
    await set(REFERENCE, "AUTH 77")
    await click("Record payment")
    expect(host.textContent).toContain("AUTH 77 is already recorded on this bill.")
    expect(host.querySelector(REASON)).toBeNull()
  })

  it("asks again when the reference is changed", async () => {
    await render(stay)
    await set('select[aria-label="Payment mode"]', "Card")
    await set(REFERENCE, "AUTH 77")
    await click("Record payment")
    await set(REASON, "One slip for two rooms")
    await set(REFERENCE, "AUTH 78")
    expect(host.querySelector(REASON)).toBeNull()
    await click("Record payment")
    expect(sent()[1].shared_reference_reason).toBeUndefined()
  })
})

describe("the folio's payment form", () => {
  it("takes one press at a time and is empty after the payment", async () => {
    let finish!: () => void
    answer = () => new Promise(resolve => { finish = () => resolve({}) })
    await folio()
    await click("Card")
    await set(REFERENCE, "AUTH 77")
    await click("Record")
    expect(button("Record").disabled).toBe(true)
    await click("Record")
    expect(sent()).toHaveLength(1)
    await act(async () => finish())
    expect(references()[0].value).toBe("")
    expect(button("Record").disabled).toBe(true)
  })
})
