// @vitest-environment jsdom
// A card is taken in every currency the hotel has a card settlement account for.
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import cardAmounts from "../../kamra/tests/fixtures/card_amounts.json"
import CheckOutDialog from "../src/components/CheckOutDialog"
import DepositPanel from "../src/components/DepositPanel"
import GroupControl from "../src/components/GroupControl"
import { StayBilling } from "../src/components/RoomStayPanels"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import TenderPicker, { tenderAmount, tenderModes } from "../src/components/TenderPicker"
import { call } from "../src/lib/api"
import { moneyDigits } from "../src/lib/money"
import type { RoomDetail } from "../src/lib/rooms"
import { allocate, lineDue, splitProblem, splitTotals, type PayLine } from "../src/lib/splitPayment"

const TYPES = { Cash: "Cash", Card: "Card", "Card USD": "Card", "Bank Transfer": "Bank Transfer", "Mobile Money": "Instant" }
const vocabulary = {
  currency: "UGX", fx_currencies: ["USD"], payment_tender_types: TYPES,
  payment_modes: ["Cash", "Card", "Bank Transfer", "Mobile Money"], outlet_payment_modes: ["Cash", "Card"],
}
const CARD_USD = [{ mode: "Cash", currencies: ["UGX"] }, { mode: "Card", currencies: ["UGX", "USD"] },
  { mode: "Mobile Money", currencies: ["UGX"] }]
const CARD_HOME = [{ mode: "Cash", currencies: ["UGX", "USD"] }, { mode: "Card", currencies: ["UGX"] },
  { mode: "Mobile Money", currencies: ["UGX"] }]
let matrix: { mode: string; currencies: string[] }[] = CARD_USD
vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  // one object per matrix, as the real hook gives: a new one each render would never settle
  const known = new Map<unknown, unknown>()
  const locale = () => {
    if (!known.has(matrix)) known.set(matrix, { ...money.locale(), ...vocabulary, tender_modes: matrix })
    return known.get(matrix)
  }
  return { ...money, locale, useLocale: locale }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: vi.fn(),
}))
const live = vi.hoisted(() => ({ reload: () => {} }))
vi.mock("../src/lib/realtime", async (original) => ({
  ...await original<typeof import("../src/lib/realtime")>(), useRealtime: (reload: () => void) => { live.reload = reload },
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Hotel Admin"] }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({ ensureUnlocked: async () => {} }) }))

let host: HTMLDivElement
let root: Root
const quote = (args?: Record<string, unknown>) => ({
  currency: "USD", home_currency: "UGX", rate: 3700, rate_date: "2031-03-11", fx_amount: args?.amount,
  home_amount: Number(args?.amount) * 3700, home_decimals: 0, quote_id: `q-${args?.amount}`,
})
beforeEach(() => {
  matrix = CARD_USD
  vi.clearAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
  vi.mocked(call).mockImplementation(async (method, args) => {
    if (method.endsWith(".list_exchange_rates")) return { settlement_rates: [{ currency: "USD", rate: 3700, rate_date: "2031-03-11" }] }
    if (method.endsWith(".payment_rate")) return quote(args)
    if (method.endsWith(".receipt_print_preference")) return "never"
    if (method.endsWith(".reservation_folios")) return [{ name: "F", status: "Open", folio_type: "Guest", balance: 74000 }]
    if (method.endsWith(".group_master_folio")) return { folio: "F" }
    if (method.endsWith(".settle_group_bill")) return { closed: false, rows: [] }
    if (method.endsWith(".add_folio_payments")) return { rows: [] }
    if (method.endsWith(".checkout_context")) return checkout()
    if (method.endsWith(".group_detail")) return {
      group: { name: "G", property: "Hotel", status: "Confirmed", group_name: "Conference", rooms_total: 1 },
      pickup: [], money: { due: 74000, deposits: 0, deposit_due: 74000 }, attrition: {}, room_types: [], rooming_list: [],
      master_folio: "F", master_folio_status: "Open", master_folio_balance: 74000,
    }
    return null
  })
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

function checkout() {
  return {
    reservation: { name: "R", status: "Checked In" }, property: "Hotel", currency: "UGX", currency_symbol: "UGX ",
    payment_modes: ["Cash", "Card", "Mobile Money"], till_open: true, till: { open: true }, folios: [], groups: {},
    totals: { owed: 74000, refund_due: 0 }, billing: { rules: [] }, actions: {}, sop: { steps: [] },
    collect: [{ folio: "F", folio_type: "Guest", amount: 74000 }], refunds: [],
    pending_bills: [], blockers: [], notices: [], companions: [], city_ledger: [],
  }
}
async function render(panel: ReactNode) {
  await act(async () => root.render(<MemoryRouter>{panel}</MemoryRouter>))
}
function button(label: string | RegExp) {
  const match = [...host.querySelectorAll("button")].find(b => typeof label === "string"
    ? b.textContent?.trim() === label : label.test(b.textContent ?? ""))
  expect(match, String(label)).toBeDefined()
  return match!
}
const click = (label: string | RegExp) => act(async () => button(label).click())
async function set(selector: string, value: string) {
  const field = host.querySelector<HTMLInputElement | HTMLSelectElement>(selector)
  expect(field, selector).not.toBeNull()
  const type = field instanceof HTMLSelectElement ? HTMLSelectElement : HTMLInputElement
  await act(async () => {
    Object.getOwnPropertyDescriptor(type.prototype, "value")!.set!.call(field, value)
    field!.dispatchEvent(new Event(field instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }))
  })
}
const sent = (method: string) => vi.mocked(call).mock.calls.filter(([m]) => m.endsWith(method)).map(([, args]) => args!)
const CURRENCY = 'select[aria-label="Tender currency"]'

describe("payment method currencies", () => {
  it("follows the settlement accounts of a card, and of nothing else that was home only", () => {
    const listed = tenderModes({ ...vocabulary, tender_modes: [
      { mode: "Card", currencies: ["UGX", "USD"] }, { mode: "Card USD", currencies: ["USD"] },
      { mode: "Mobile Money", currencies: ["UGX", "USD"] },
    ] }, "UGX")
    expect(Object.fromEntries(listed.map(m => [m.mode, m.currencies]))).toEqual({
      Card: ["UGX", "USD"], "Card USD": ["USD"], "Mobile Money": ["UGX"],
    })
    const standalone = tenderModes({ ...vocabulary, tender_modes: null }, "UGX")
    expect(standalone.find(m => m.mode === "Card")?.currencies).toEqual(["UGX"])
  })

  it("says which account a card is missing and who adds it", async () => {
    matrix = CARD_HOME
    const show = (mode: string, tender_modes: typeof matrix | null) => render(<TenderPicker home="UGX" chosen={{ mode, currency: "UGX" }}
      modes={tenderModes({ ...vocabulary, tender_modes }, "UGX")} rates={{ USD: 3700 }} onChange={vi.fn()} />)
    await show("Card", CARD_HOME)
    expect(host.textContent).toContain("Card takes UGX only. To take USD, Finance adds a Card method with a settlement account in that currency, under Payment Methods.")
    expect(button("USD").disabled).toBe(true)
    await show("Mobile Money", CARD_HOME)
    expect(host.textContent).toContain("Mobile Money accepts UGX only.")
    expect(host.textContent).not.toContain("Finance")
    // without the accounting link there is no account for Finance to add
    await show("Card", null)
    expect(host.textContent).toContain("Card accepts UGX only.")
  })

  it("points to the card method that already takes the currency", async () => {
    await render(<TenderPicker home="UGX" chosen={{ mode: "Card", currency: "UGX" }} rates={{ USD: 3700 }} onChange={vi.fn()}
      modes={tenderModes({ ...vocabulary, tender_modes: [...CARD_HOME, { mode: "Card USD", currencies: ["USD"] }] }, "UGX")} />)
    expect(host.textContent).toContain("Card takes UGX only. Choose Card USD to take USD.")
    expect(host.textContent).not.toContain("Finance")
  })

  it("fills the nearest card amount, as notes that get change fill the next one up", () => {
    const fill = (due: number, nearest?: boolean) => tenderAmount(due, "USD", "UGX", { USD: 3700 }, undefined, nearest)
    expect([fill(235_280), fill(235_280, true)]).toEqual(["63.59", "63.59"])
    expect([fill(235_250), fill(235_250, true)]).toEqual(["63.59", "63.58"])
  })

  it.each(cardAmounts)("fills $currency $amount for $home $due at $rate, the amount the server charges and saves", (row) => {
    const amount = tenderAmount(row.due, row.currency, row.home, { [row.currency]: row.rate }, undefined, true)
    expect(Number(amount)).toBe(row.amount)
    const quote = { home_amount: row.posted, quote_id: "q", rate: row.rate, unit: row.rate / 10 ** moneyDigits(row.currency) }
    const paid: PayLine = { id: "1", key: "k", mode: "Card", amount, reference: "AUTH", currency: row.currency, folio: "F1", quote }
    expect(splitProblem([paid], [{ folio: "F1", amount: row.due }], (s) => s, row.home)).toBeNull()
  })
})

describe("card currency on the other payment screens", () => {
  it("settles a group bill in the card currency", async () => {
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click("Settle group bill")
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    expect(host.querySelector<HTMLInputElement>('input[aria-label="Amount"]')!.value).toBe("20")
    expect(host.textContent).toContain("Local equivalent")
    await click("Collect and close")
    expect(sent(".settle_group_bill")[0]).toMatchObject({ mode: "Card", amount: 20, currency: "USD", quote_id: "q-20" })
  })

  it("clears the rounding of a group card payment, then closes the bill", async () => {
    const answer = vi.mocked(call).getMockImplementation()!
    const difference = { folio: "F", modified: "m1", residual: -3, clearable: true, kind: "fx" }
    vi.mocked(call).mockImplementation(async (method, args) => {
      if (method.endsWith(".settle_group_bill")) return args?.mode
        ? { closed: false, balance: -3, window_no: 2, rows: [], difference }
        : { closed: true, balance: 0, window_no: 2, rows: [], invoice_number: "INV-7" }
      return answer(method, args)
    })
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click("Settle group bill")
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    await click("Collect and close")
    const [paid, closed] = sent(".settle_group_bill")
    expect(sent(".clear_settlement_difference")).toEqual([
      { folio: "F", expected_modified: "m1", idempotency_key: `${paid.idempotency_key}:rounding` }])
    expect(closed).toEqual({ group_booking: "G", window_no: 2 })
    expect(host.textContent).toContain("Group bill closed, invoice INV-7.")
  })

  it("finishes a group bill after the clearing failed, without a second payment", async () => {
    const answer = vi.mocked(call).getMockImplementation()!
    let failing = true, due = 74_000
    vi.mocked(call).mockImplementation(async (method, args) => {
      if (method.endsWith(".group_detail")) {
        const detail = await answer(method, args) as { money: object }
        return { ...detail, money: { ...detail.money, due }, master_folio_balance: due }
      }
      if (method.endsWith(".settle_group_bill")) {
        due = -3
        return args?.mode ? { closed: false, balance: -3, window_no: 1, rows: [], difference: { folio: "F", modified: "m1", clearable: true, kind: "fx" } }
          : { closed: true, balance: 0, window_no: 1, rows: [], invoice_number: "INV-8" }
      }
      if (method.endsWith(".clear_settlement_difference") && failing) throw new Error("offline")
      return answer(method, args)
    })
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click("Settle group bill")
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    await click("Collect and close")
    await act(async () => live.reload())
    failing = false
    await click("Collect and close")
    const payments = sent(".settle_group_bill").filter(args => args.mode)
    expect(payments.map(args => [args.amount, args.idempotency_key])).toEqual(Array(2).fill([20, payments[0].idempotency_key]))
    expect(host.textContent).toContain("Group bill closed, invoice INV-8.")
  })

  it("says why the rounding of a group card payment stays on the bill", async () => {
    const answer = vi.mocked(call).getMockImplementation()!
    vi.mocked(call).mockImplementation(async (method, args) => method.endsWith(".settle_group_bill")
      ? { closed: false, balance: -3, window_no: 1, rows: [],
        difference: { folio: "F", modified: "m1", residual: -3, clearable: false, kind: "fx", reason_if_not_clearable: "Finance sets the account of 9400." } }
      : answer(method, args))
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click("Settle group bill")
    await click("Collect and close")
    expect(sent(".settle_group_bill")).toHaveLength(1)
    expect(sent(".clear_settlement_difference")).toHaveLength(0)
    expect(host.textContent).toContain("Finance sets the account of 9400.")
  })

  it("fills a booking deposit with the nearest card amount", async () => {
    await render(<DepositPanel reservation="R" property="Hotel" onChanged={vi.fn()}
      deposit={{ pct: 100, due: 235_250, expected: 235_250, paid: 0, can_take: true, link_url: null, link_amount: null }} />)
    await click("Record payment")
    await click("Card")
    await click("USD")
    expect(host.querySelector<HTMLInputElement>('input[aria-label="Amount collected"]')!.value).toBe("63.58")
  })

  it("takes a group deposit in the card currency", async () => {
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click(/Bill/)
    await click("Take deposit")
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    await click("Receive")
    expect(sent(".add_folio_payment")[0]).toMatchObject({ mode: "Card", amount: 20, currency: "USD", quote_id: "q-20", kind: "Advance" })
  })

  it("takes a room payment in the card currency", async () => {
    await render(<StayBilling d={{ stay: { name: "R" }, room: { property: "Hotel" } } as RoomDetail} onChanged={vi.fn()} />)
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    await click("Record payment")
    expect(sent(".add_folio_payment")[0]).toMatchObject({ mode: "Card", amount: 20, currency: "USD", quote_id: "q-20" })
  })

  it("keeps a home currency payment as it was", async () => {
    await render(<StayBilling d={{ stay: { name: "R" }, room: { property: "Hotel" } } as RoomDetail} onChanged={vi.fn()} />)
    expect(host.querySelector(CURRENCY)).toBeNull()
    await click("Record payment")
    expect(sent(".add_folio_payment")[0]).toMatchObject({ mode: "Cash", amount: 74000 })
    expect(sent(".add_folio_payment")[0].currency).toBeUndefined()
  })

  it("says on every screen which account the card is missing", async () => {
    matrix = CARD_HOME
    const missing = "Card takes UGX only. To take USD, Finance adds a Card method with a settlement account in that currency, under Payment Methods."
    await render(<StayBilling d={{ stay: { name: "R" }, room: { property: "Hotel" } } as RoomDetail} onChanged={vi.fn()} />)
    expect(host.textContent).not.toContain(missing)
    await set('select[aria-label="Payment mode"]', "Card")
    expect(host.textContent).toContain(missing)
    await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
    await click("Settle group bill")
    await set('select[aria-label="Payment mode"]', "Card")
    expect(host.textContent).toContain(missing)
    await render(<CheckOutDialog reservation="R" property="Hotel" onDone={vi.fn()} onClose={vi.fn()} />)
    await click(/Payment/)
    await set('select[aria-label="Payment mode"]', "Card")
    expect(host.textContent).toContain(missing)
  })

  it("asks for the new rate after the old one was refused", async () => {
    const answer = vi.mocked(call).getMockImplementation()!
    let published = "old"
    vi.mocked(call).mockImplementation(async (method, args) => {
      if (method.endsWith(".payment_rate")) return { ...quote(args), quote_id: published }
      if (method.endsWith(".add_folio_payment") && args?.quote_id === "old")
        throw Object.assign(new Error(), { status: 417, body: JSON.stringify({ exc_type: "ValidationError", _server_messages: JSON.stringify(
          [JSON.stringify({ message: "HSP-CASHIER-FX-RATE: The published rate changed. Refresh the preview and confirm again." })]) }) })
      return answer(method, args)
    })
    await render(<StayBilling d={{ stay: { name: "R" }, room: { property: "Hotel" } } as RoomDetail} onChanged={vi.fn()} />)
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    published = "new"
    await click("Record payment")
    expect(host.textContent).toContain("The published rate changed.")
    await click("Record payment")
    expect(sent(".add_folio_payment").map(args => args.quote_id)).toEqual(["old", "new"])
  })

  it("takes a security deposit in the card currency only where its refund keeps it", async () => {
    const deposit = { history: [], status: "Required", can_collect: true, due: 74000, refund_lane: "native", foreign_currency: true } as unknown as SecurityDepositState
    await render(<SecurityDepositPanel reservation="R" property="Hotel" deposit={deposit} canStart onChanged={vi.fn()} />)
    await click("Collect deposit")
    await click("Card")
    await set(CURRENCY, "USD")
    await click(/^Collect USD 20/)
    expect(sent(".collect_security_deposit")[0]).toMatchObject({ mode: "Card", amount: 20, currency: "USD", quote_id: "q-20" })
    await render(<SecurityDepositPanel key="legacy" reservation="R" property="Hotel" deposit={{ ...deposit, foreign_currency: false }} canStart onChanged={vi.fn()} />)
    await click("Collect deposit")
    await click("Card")
    expect(host.querySelector(CURRENCY)).toBeNull()
  })

  it("collects at check-out in the card currency", async () => {
    await render(<CheckOutDialog reservation="R" property="Hotel" onDone={vi.fn()} onClose={vi.fn()} />)
    await click(/Payment/)
    await set('select[aria-label="Payment mode"]', "Card")
    await set(CURRENCY, "USD")
    await set('input[aria-label="Reference"]', "AUTH-1")
    await click(/^Collect UGX/)
    expect(sent(".add_folio_payments")[0].payments).toEqual([
      expect.objectContaining({ folio: "F", mode: "Card", amount: 20, currency: "USD", quote_id: "q-20", reference: "AUTH-1" }),
    ])
  })
})

describe("a check-out split with a foreign line", () => {
  const line = (patch: Partial<PayLine>): PayLine => ({ id: "1", key: "k", mode: "Card", amount: "", reference: "A", ...patch })
  const usd = (amount: string, home: number, folio = "F1") => line({
    id: "usd", key: "usd", amount, currency: "USD", folio, quote: { home_amount: home, quote_id: "q", rate: 3700, unit: 37 } })
  const say = (s: string) => s

  it("counts the hotel-currency value and keeps the line on one bill", () => {
    const lines = [line({ amount: "1000" }), usd("20", 74000)]
    expect(splitTotals(lines, 75000, "UGX")).toEqual({ entered: 75000, left: 0 })
    expect(splitProblem(lines, [{ folio: "F1", amount: 74500 }, { folio: "F2", amount: 500 }], say, "UGX")).toBeNull()
    expect(allocate(lines, [{ folio: "F1", amount: 74500 }, { folio: "F2", amount: 500 }], "UGX")).toEqual([
      expect.objectContaining({ folio: "F1", amount: 20, currency: "USD", quote_id: "q", idempotency_key: "usd:F1" }),
      expect.objectContaining({ folio: "F1", amount: 500, idempotency_key: "k:F1" }),
      expect.objectContaining({ folio: "F2", amount: 500, idempotency_key: "k:F2" }),
    ])
  })

  it("accepts the nearest foreign amount, under or over, and nothing further off", () => {
    const problem = (due: number, amount: string, home: number) => splitProblem([usd(amount, home)], [{ folio: "F1", amount: due }], say, "UGX")
    expect(problem(235_280, "63.59", 235_283)).toBeNull()
    expect(problem(235_250, "63.58", 235_246)).toBeNull()
    expect(problem(235_250, "63.59", 235_283)).toBe("The lines add up to more than the balance.")
    expect(problem(235_280, "63.58", 235_246)).toBe("The lines do not cover the balance yet.")
  })

  it("accepts exactly the difference the hotel clears as rounding", () => {
    const problem = (cash: string) => splitProblem([line({ mode: "Cash", amount: cash }), usd("63.59", 235_283)],
      [{ folio: "F1", amount: 335_280 }], say, "UGX")
    expect(["99979", "100015"].map(problem)).toEqual([null, null])
    expect(problem("99978")).toBe("The lines do not cover the balance yet.")
    expect(problem("100016")).toBe("The lines add up to more than the balance.")
    // 1.00 is the nearest amount to UGX 3,742 at 3,760.5, although it posts UGX 19 more
    const nearest = { ...usd("1", 3761), quote: { home_amount: 3761, quote_id: "q", rate: 3760.5, unit: 37.605 } }
    expect(splitProblem([nearest], [{ folio: "F1", amount: 3742 }], say, "UGX")).toBeNull()
    expect(splitProblem([nearest], [{ folio: "F1", amount: 3741 }], say, "UGX")).toBe("The lines add up to more than the balance.")
  })

  it("records the hotel-currency money as typed next to a rounded foreign line", () => {
    for (const [due, amount, home] of [[335_280, "63.59", 235_283], [335_250, "63.58", 235_246]] as const) {
      const lines = [line({ mode: "Cash", amount: "100000" }), usd(amount, home)]
      const bills = [{ folio: "F1", amount: due }, { folio: "F2", amount: 0 }]
      expect(splitTotals(lines, bills, "UGX").left).toBe(0)
      expect(splitProblem(lines, bills, say, "UGX")).toBeNull()
      expect(allocate(lines, bills, "UGX")).toEqual([
        expect.objectContaining({ folio: "F1", amount: Number(amount), currency: "USD" }),
        expect.objectContaining({ folio: "F1", amount: 100_000, mode: "Cash" }),
      ])
    }
  })

  it("fills a single line with its own bill in another currency, with every bill in the hotel's", () => {
    const bills = [{ folio: "F1", amount: 74_000 }, { folio: "F2", amount: 37_000 }]
    expect(lineDue(line({}), bills, "UGX")).toBe(111_000)
    expect(lineDue(usd("10", 37_000, "F2"), bills, "UGX")).toBe(37_000)
  })

  it("asks for the preview, and for one line per bill", () => {
    expect(splitProblem([{ ...usd("20", 0), quote: undefined }], [{ folio: "F1", amount: 74000 }], say, "UGX"))
      .toBe("Wait for the settlement preview.")
    expect(splitProblem([usd("20", 74000)], [{ folio: "F1", amount: 40000 }, { folio: "F2", amount: 34000 }], say, "UGX"))
      .toBe("A payment in another currency pays one bill. Add a line for each bill.")
  })
})
