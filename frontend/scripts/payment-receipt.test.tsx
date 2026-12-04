// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import PaymentReceipt from "../src/screens/PaymentReceipt"
import DepositPanel from "../src/components/DepositPanel"
import FolioView from "../src/screens/FolioView"

const { read, rpc } = vi.hoisted(() => ({ read: vi.fn(), rpc: vi.fn() }))
vi.mock("../src/lib/api", async (original) => ({ ...await original<typeof import("../src/lib/api")>(),
  frappeFetch: read, call: rpc, newIdempotencyKey: () => "submission", getCurrentProperty: () => "P" }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({ status: { required: false } }) }))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Front Desk"] }) }))
const vocabulary = { currency: "USD", currency_symbol: "$", locale: "en-US", tax_rates: [0],
  payment_modes: ["Cash"], integrations: { payment_gateways: [] } }
vi.mock("../src/lib/money", async original => ({ ...await original<typeof import("../src/lib/money")>(),
  useLocale: () => vocabulary, loadLocale: async () => vocabulary }))
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("localStorage", jsdom.window.localStorage)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })
it.each([["original", "ORIGINAL"], ["copy", "COPY – reprint 2"], ["void", "VOID"]])("renders %s", async (status, label) => {
  read.mockResolvedValue({ message: { header: {status, revision: 2, title: "Payment Receipt"},
    property: {currency: "USD"}, party: {}, stay: {}, running: {}, payment: {} } })
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/receipt/F/A"]}><Routes>
      <Route path="/receipt/:folio/:payment" element={<PaymentReceipt />} /></Routes></MemoryRouter>))
    expect(node.textContent).toContain(label)
    expect(node.querySelector("button")?.closest('[class~="print:hidden"]')).toBeTruthy()
  } finally { await act(async () => root.unmount()) }
})
it.each(["ask", "always", "never"])("honours %s after an advance posts", async preference => {
  const deposit = { pct: 20, expected: 10, paid: 0, due: 10, link_url: null, link_amount: null, can_take: true }
  const redirect = vi.fn()
  const open = vi.spyOn(window, "open").mockReturnValue({ location: { replace: redirect } } as unknown as Window)
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("receipt_print_preference")) return preference
    if (method.endsWith("record_advance")) return { folio: "F 1", deposit }
    if (method.endsWith("posted_receipt_action")) return { preference, payment: "P/1" }
    return {}
  })
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<DepositPanel reservation="RES" deposit={deposit} onChanged={() => {}} />))
    const button = (label: RegExp) => [...node.querySelectorAll("button")].find(b => label.test(b.textContent!))!
    await act(async () => button(/^Record payment$/).click())
    await act(async () => button(/^Record /).click())
    expect(rpc).toHaveBeenCalledWith("kamra.receipts.posted_receipt_action", {folio: "F 1", idempotency_key: "submission"})
    const link = [...node.querySelectorAll("a")].find(a => a.textContent === "Print receipt")
    if (preference === "ask") expect(link?.getAttribute("href")).toBe("/receipt/F%201/P%2F1")
    else expect(link).toBeUndefined()
    if (preference === "always") expect(redirect).toHaveBeenCalledWith("/receipt/F%201/P%2F1")
    else expect(open).not.toHaveBeenCalled()
  } finally { await act(async () => root.unmount()) }
})

it("links each folio row including a reversal to its own receipt", async () => {
  const payments = [{name: "P/1", amount: 25}, {name: "P/2", amount: -25, reversal_of: "P/1"}]
  const payload = {
    folio: { name: "F 1", property: "P", status: "Open", balance: 35, grand_total: 35, charges: [], payments },
    stay: {}, property: {...vocabulary, name: "P"}, guest: {name: "Guest"}, lines: [],
    summary_by_head: [], gst_summary: [], tax_summary: [], document: {title: "Folio"},
  }
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("posted_receipt_action")) return {preference: "ask", payment: "P/3"}
    if (method.endsWith("folio_invoice")) return payload
    if (method.endsWith("property_locale")) return vocabulary
    if (method.endsWith("allowance_requests")) return {requests: []}
    return []
  })
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/billing/F%201"]}><Routes>
      <Route path="/billing/:name" element={<FolioView />} /></Routes></MemoryRouter>))
    const links = [...node.querySelectorAll("a")].filter(a => a.textContent === "Receipt")
    expect(links.map(a => a.getAttribute("href"))).toEqual(["/receipt/F%201/P%2F1", "/receipt/F%201/P%2F2"])
    expect(links.every(a => a.classList.contains("print:hidden"))).toBe(true)
    const record = [...node.querySelectorAll("button")].find(b => b.textContent === "Record")!
    await act(async () => record.click())
    const prompt = [...node.querySelectorAll("a")].find(a => a.textContent === "Print receipt")
    expect(prompt?.getAttribute("href")).toBe("/receipt/F%201/P%2F3")
  } finally { await act(async () => root.unmount()) }
})

it("prints the logged revision and requires a reason on the next print", async () => {
  read.mockResolvedValueOnce({message: {header: {status: "original", revision: 0,
    title: "Payment Receipt", reprint_reason_required: 1}, property: {currency: "USD"},
    party: {}, stay: {}, running: {}, payment: {} }})
  read.mockResolvedValueOnce({message: {status: "original", revision: 1}})
  const print = vi.spyOn(window, "print").mockImplementation(() => {})
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/receipt/F/A"]}><Routes>
      <Route path="/receipt/:folio/:payment" element={<PaymentReceipt />} /></Routes></MemoryRouter>))
    expect(node.querySelector("input")).toBeNull()
    await act(async () => node.querySelector("button")!.click())
    expect(read).toHaveBeenLastCalledWith("/api/method/kamra.receipts.record_receipt_print", {
      method: "POST", body: JSON.stringify({folio: "F", payment: "A", reason: ""}), allowRetry: false,
    })
    expect(print).toHaveBeenCalledOnce()
    expect(node.querySelector("input")).toBeTruthy()
    expect(node.querySelector("button")!.disabled).toBe(true)
  } finally { await act(async () => root.unmount()) }
})
