// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import DepositPanel from "../src/components/DepositPanel"
import FolioView from "../src/screens/FolioView"
import { SettlementPreview } from "../src/components/SettlementPreview"
import { tenderAmount } from "../src/components/TenderPicker"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))

const usd = { currency: "USD", rate: 4198.45, settlement_rate: 4198.45, rate_type: "M",
  rate_source: "Currency Exchange", rate_date: "2026-12-01", valid_through: "2026-12-07", tenderable: true }
const rows = [usd, ...["EUR", "GBP"].map(currency => ({ ...usd, currency, tenderable: false }))]
const host = document.createElement("div")
let root: ReturnType<typeof createRoot>
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  root = createRoot(host)
  rpc.mockReset().mockImplementation(async (method: string, args) => {
    if (method.endsWith("list_exchange_rates")) return { business_date: "2026-12-05", settlement_rates: rows,
      tender_rates: rows, rates: rows.map(r => ({ currency: r.currency, rate_date: "2026-12-05", market_rate: 4262.604118 })) }
    if (method.endsWith("property_locale")) return { locale: "en", currency: "UGX", payment_modes: ["Cash"],
      tender_modes: [{ mode: "Cash", currencies: ["UGX", "USD"] }], fx_currencies: ["USD", "EUR", "GBP"] }
    if (method.endsWith("folio_invoice")) return {
      property: { name: "Hotel", currency: "UGX" }, stay: {}, gst_summary: [],
      folio: { name: "FX", property: "Hotel", status: "Open", charges: [], payments: [], balance: 419845,
        charges_total: 419845, grand_total: 419845, tax_total: 0, payments_total: 0 },
    }
    if (method.endsWith("payment_rate")) return { ...usd, home_currency: "UGX", home_amount: Math.round(args.amount * usd.rate), quote_id: "Q" }
    return []
  })
})
afterEach(async () => { await act(async () => root.unmount()); vi.unstubAllGlobals() })
function overrideRateResponse(response: object) {
  const original = rpc.getMockImplementation()!
  rpc.mockImplementation((method, args) => method.endsWith("list_exchange_rates") ? Promise.resolve(response) : original(method, args))
}
async function openBill() {
  await act(async () => root.render(<MemoryRouter initialEntries={["/billing/FX"]}><Routes>
    <Route path="/billing/:name" element={<FolioView />} />
  </Routes></MemoryRouter>))
}
const usdButton = () => [...host.querySelectorAll("button")].find(button => button.textContent === "USD")!

it("keeps the approved USD rate selectable after Night Audit", async () => {
  await openBill()
  expect(usdButton().disabled).toBe(false)
})
it("fills the amount using the book rate and requests the corresponding settlement quote", async () => {
  await openBill()
  await act(async () => usdButton().click())
  expect(rpc).toHaveBeenCalledWith("kamra.ledger.payment_rate", { property: "Hotel", currency: "USD", amount: 100 })
})
it("fills the nearest amount again when notes are changed to a card in the same currency", async () => {
  const original = rpc.getMockImplementation()!
  rpc.mockImplementation(async (method, args) => {
    const answer = await original(method, args)
    if (method.endsWith("property_locale")) return { ...answer, payment_modes: ["Cash", "Card USD"],
      payment_tender_types: { Cash: "Cash", "Card USD": "Card" },
      tender_modes: [{ mode: "Cash", currencies: ["UGX", "USD"] }, { mode: "Card USD", currencies: ["USD"] }] }
    // USD 100.004
    if (method.endsWith("folio_invoice")) return { ...answer, folio: { ...answer.folio, balance: 419860, grand_total: 419860 } }
    return answer
  })
  await openBill()
  const press = (label: string) => act(async () => [...host.querySelectorAll("button")].find(b => b.textContent === label)!.click())
  const amount = () => host.querySelector<HTMLInputElement>('input[aria-label="Amount collected"]')!
  await press("USD")
  expect(amount().value).toBe("100.01")
  await press("Card USD")
  expect(amount().value).toBe("100")
  await press("Cash")
  await press("USD")
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(amount(), "40")
    amount().dispatchEvent(new Event("input", { bubbles: true }))
  })
  await press("Card USD")
  expect(amount().value).toBe("40")
})
it("discloses the selected book rate and validity window", async () => {
  await openBill()
  await act(async () => usdButton().click())
  const disclosure = [...host.querySelectorAll("p")].find(p => p.textContent.includes("Book rate"))
  expect(disclosure?.textContent).toBe("USD 1 = UGX 4,198.45 · Book rate (M) · valid from Dec 1, 2026 to Dec 7, 2026")
})
it("offers only tenderable foreign currencies in Show in", async () => {
  await openBill()
  const select = [...host.querySelectorAll("select")].find(s => s.closest("label")?.textContent?.includes("Show in"))
  expect([...select!.options].map(option => option.value)).toEqual(["", "USD"])
  expect(select!.options[1].textContent).toContain("at today's settlement rate")
})
it("honors an empty settlement book even when the alias and desk have rows", async () => {
  overrideRateResponse({ settlement_rates: [], tender_rates: [usd], rates: [{ ...usd, market_rate: 4262.604118 }] })
  await openBill()
  expect(usdButton().disabled).toBe(true)
})
it("accepts a rate-only alias row and discloses an open-ended validity period", async () => {
  overrideRateResponse({ tender_rates: [{ ...usd, settlement_rate: undefined, valid_through: undefined }] })
  await openBill()
  await act(async () => usdButton().click())
  const disclosure = [...host.querySelectorAll("p")].find(p => p.textContent.includes("Book rate"))
  expect(disclosure?.textContent).toBe("USD 1 = UGX 4,198.45 · Book rate (M) · valid from Dec 1, 2026")
})
it.each([["USD", usd.rate], ["EUR", 4451.67], ["GBP", 5202.35]] as const)(
  "settles rounded home balances for 1 through 1000 %s", (currency, rate) => {
    for (let amount = 1; amount <= 1000; amount++) {
      const balance = Math.round(amount * rate)
      const tender = Number(tenderAmount(balance, currency, "UGX", { [currency]: rate }))
      expect(tender.toFixed(2)).toBe(amount.toFixed(2))
      const quote = { currency, rate, rate_date: usd.rate_date, quote_id: "Q", home_currency: "UGX", home_amount: Math.round(tender * rate) }
      expect(quote.home_amount).toBe(balance)
      const preview = renderToStaticMarkup(<SettlementPreview result={{ key: "Q", quote }} amount={tender} balance={balance} />)
      expect(preview).toContain("Settled in full")
      expect(preview).not.toContain("Change due")
    }
  })

it.each([
  { balance: 100.25, amount: 10, rate: 10, received: 100, label: "Remaining balance", value: "UGX 0.25" },
  { balance: 100.25, amount: 10.05, rate: 10, received: 101, label: "Credit on folio", value: "UGX 0.75" },
  { balance: 6912, amount: 2.30, rate: 3005, received: 6912, label: "Settled in full", value: "UGX 0" },
  { balance: 100, amount: 5, rate: 10, received: 50, label: "Remaining balance", value: "UGX 50" },
])("shows $label of $value for USD $amount against UGX $balance", async ({ balance, amount, rate, received, label, value }) => {
  const quote = { ...usd, rate, home_currency: "UGX", home_decimals: 0, home_amount: received, quote_id: "Q" }
  await act(async () => root.render(<SettlementPreview result={{ key: "Q", quote }} amount={amount} balance={balance} />))
  const status = host.querySelector("dl > div:last-child")!
  expect(status.querySelector("dt")?.textContent).toBe(label)
  expect(status.querySelector("dd")?.textContent).toBe(value)
})

it("fills the lower USD cent when its exact half-shilling posts in full", () => {
  expect(Number(tenderAmount(6912, "USD", "UGX", { USD: 3005 }))).toBe(2.30)
})

async function openHistoricalAdvance(due: number, homeDecimals = 2) {
  const original = rpc.getMockImplementation()!
  rpc.mockImplementation(async (method, args) => {
    if (method.endsWith("list_exchange_rates")) return { settlement_rates: [{ ...usd, settlement_rate: 10 }] }
    if (method.endsWith("payment_rate")) return { ...usd, rate: 10, home_currency: "UGX",
      home_decimals: homeDecimals, home_amount: Math.round(args.amount * 10 * 10 ** homeDecimals) / 10 ** homeDecimals, quote_id: "advance-quote" }
    return original(method, args)
  })
  const click = (label: string) => act(async () => {
    const button = [...host.querySelectorAll("button")].find(b => b.textContent === label)
    expect(button, label).toBeDefined()
    button!.click()
  })
  await act(async () => root.render(<DepositPanel reservation="RES" property="Hotel" onChanged={vi.fn()}
    deposit={{ pct: 10, due, expected: due, paid: 0, can_take: true, link_url: null, link_amount: null }} />))
  await click("Record payment")
  await click("USD")
  return click
}

it("requests and displays the reservation's historical FX settlement quote", async () => {
  await openHistoricalAdvance(100.30)
  expect(rpc).toHaveBeenCalledWith("kamra.ledger.payment_rate", { property: "Hotel", reservation: "RES", currency: "USD", amount: 10.03 })
  expect(host.textContent).toContain("UGX 100.30")
})

it("fills the full advance using the quoted home settlement precision", async () => {
  const click = await openHistoricalAdvance(100.25)
  await click("Full amount")
  expect(host.querySelector<HTMLInputElement>('input[aria-label="Amount collected"]')?.value).toBe("10.03")
})

it("fills the first USD cent whose whole-shilling receipt covers the exact fractional advance", async () => {
  const click = await openHistoricalAdvance(100.25, 0)
  await click("Full amount")
  expect(host.querySelector<HTMLInputElement>('input[aria-label="Amount collected"]')?.value).toBe("10.05")
  expect(host.textContent).toContain("UGX 101")
})

it.each([2, undefined])("shows the fractional advance received and still due (settlement precision %s)", async home_decimals => {
  await act(async () => root.render(<DepositPanel reservation="RES" property="Hotel" onChanged={vi.fn()}
    deposit={{ pct: 10, expected: 201, paid: 100.75, due: 100.25, home_decimals,
      can_take: true, link_url: null, link_amount: null }} />))
  const figures = [...host.querySelectorAll("dl dd")].map(el => el.textContent)
  expect(figures).toEqual([expect.stringContaining("201.00"), expect.stringContaining("100.75"), expect.stringContaining("100.25")])
})
