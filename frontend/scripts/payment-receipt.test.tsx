// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import PaymentReceipt from "../src/screens/PaymentReceipt"
import DepositPanel from "../src/components/DepositPanel"
import FolioView from "../src/screens/FolioView"

const { read, rpc, cashier } = vi.hoisted(() => ({ read: vi.fn(), rpc: vi.fn(),
  cashier: {status: {required: false}, ensureUnlocked: vi.fn()} }))
vi.mock("../src/lib/api", async (original) => ({ ...await original<typeof import("../src/lib/api")>(),
  frappeFetch: read, call: rpc, newIdempotencyKey: () => "submission", getCurrentProperty: () => "P" }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => cashier }))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Front Desk"] }) }))
const vocabulary = { currency: "USD", currency_symbol: "$", locale: "en-US", tax_rates: [0],
  payment_modes: ["Cash"], integrations: { payment_gateways: [] } }
vi.mock("../src/lib/money", async original => ({ ...await original<typeof import("../src/lib/money")>(),
  useLocale: () => vocabulary, loadLocale: async () => vocabulary }))
beforeEach(() => {
  cashier.status.required = false
  cashier.ensureUnlocked.mockReset()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.stubGlobal("localStorage", jsdom.window.localStorage)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })
it.each([["original", 1, "ORIGINAL"], ["copy", 2, "COPY 1"], ["copy", 4, "COPY 3"], ["void", 3, "VOID"]])("renders %s", async (status, revision, label) => {
  read.mockResolvedValue({ message: { header: {status, revision, title: "Payment Receipt"},
    applied_to: ["SI-42"], property: {currency: "USD"}, party: {}, stay: {}, running: {}, payment: {} } })
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/receipt/F/A"]}><Routes>
      <Route path="/receipt/:folio/:payment" element={<PaymentReceipt />} /></Routes></MemoryRouter>))
    expect(node.textContent).toContain("Applied to Invoice SI-42")
    expect(node.querySelector("strong[role=status]")?.textContent).toBe(label)
    expect(node.querySelector("button")?.closest('[class~="print:hidden"]')).toBeTruthy()
  } finally { await act(async () => root.unmount()) }
})
it("prints the billed company once when a group has no guest", async () => {
  const company = "UT Group Billing Corp"
  read.mockResolvedValue({ message: { header: {status: "original", revision: 1, title: "Payment Receipt"},
    property: {currency: "USD"}, party: {bill_to: company, guest_name: null}, stay: {}, running: {}, payment: {} } })
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter><PaymentReceipt /></MemoryRouter>))
    const labels = [...node.querySelectorAll("article dt")]
    expect(labels.find(label => label.textContent === "Bill to")?.nextElementSibling?.textContent).toBe(company)
    expect(labels.some(label => label.textContent === "Guest")).toBe(false)
    expect([...node.querySelectorAll("article dd")].filter(value => value.textContent === company)).toHaveLength(1)
  } finally { await act(async () => root.unmount()) }
})
it.each(["ask", "always", "never", "lookup failure", "PIN"])("honours %s after an advance posts", async preference => {
  const deposit = { pct: 20, expected: 10, paid: 0, due: 10, link_url: null, link_amount: null, can_take: true }
  const preferenceValue = preference === "PIN" ? "always" : preference
  cashier.status.required = preference === "PIN"
  const redirect = vi.fn()
  const open = vi.spyOn(window, "open").mockReturnValue({ location: { replace: redirect } } as unknown as Window)
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("receipt_print_preference")) return preferenceValue
    if (method.endsWith("record_advance")) return { folio: "F 1", deposit }
    if (method.endsWith("posted_receipt_action")) {
      if (preference === "lookup failure") throw Object.assign(new Error("Receipt lookup unavailable"), {network: true})
      return {preference: preferenceValue, payment: "P/1"}
    }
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
    expect(node.textContent).not.toContain("Receipt lookup unavailable")
    if (preference === "PIN") expect(cashier.ensureUnlocked.mock.invocationCallOrder[0]).toBeGreaterThan(open.mock.invocationCallOrder[0])
    if (preferenceValue === "always") expect(redirect).toHaveBeenCalledWith("/receipt/F%201/P%2F1")
    else expect(open).not.toHaveBeenCalled()
  } finally { await act(async () => root.unmount()) }
})

it.each(["cancel", "post error", "blocked"])("waits for preference and handles %s", async scenario => {
  const deposit = { pct: 20, expected: 10, paid: 0, due: 10, link_url: null, link_amount: null, can_take: true }
  let finishPreference!: (value: string) => void
  const preference = new Promise<string>(resolve => { finishPreference = resolve })
  const close = vi.fn()
  const open = vi.spyOn(window, "open").mockReturnValue(scenario === "blocked" ? null : {close} as unknown as Window)
  cashier.ensureUnlocked.mockImplementation(async () => {
    if (scenario === "cancel") throw new Error("Cancelled")
  })
  rpc.mockImplementation(async method => {
    if (method.endsWith("receipt_print_preference")) return preference
    if (method.endsWith("record_advance")) {
      if (scenario === "post error") throw new Error("Posting failed")
      return {folio: "F", deposit}
    }
    if (method.endsWith("posted_receipt_action")) return {preference: "always", payment: "P"}
    return {}
  })
  const node = document.createElement("div")
  const root = createRoot(node)
  const record = () => [...node.querySelectorAll("button")].find(b => /^Record /.test(b.textContent!))!
  try {
    await act(async () => root.render(<DepositPanel reservation="RES" deposit={deposit} onChanged={() => {}} />))
    await act(async () => record().click())
    expect(record().disabled).toBe(true)
    await act(async () => finishPreference("always"))
    expect(record().disabled).toBe(false)
    await act(async () => record().click())
    expect(open.mock.invocationCallOrder[0]).toBeLessThan(cashier.ensureUnlocked.mock.invocationCallOrder[0])
    if (scenario === "blocked") expect(node.querySelector("a")?.getAttribute("href")).toBe("/receipt/F/P")
    else expect(close).toHaveBeenCalledOnce()
  } finally { await act(async () => root.unmount()) }
})

it.each(["ask", "lookup failure", "PIN"])("links each folio row and handles %s after posting", async scenario => {
  cashier.status.required = scenario === "PIN"
  const open = vi.spyOn(window, "open").mockReturnValue({ location: {replace: vi.fn()} } as unknown as Window)
  const payments = [{name: "P/1", amount: 25}, {name: "P/2", amount: -25, reversal_of: "P/1"}]
  const payload = {
    folio: { name: "F 1", property: "P", status: "Open", balance: 35, grand_total: 35, charges: [], payments },
    stay: {}, property: {...vocabulary, name: "P"}, guest: {name: "Guest"}, lines: [],
    summary_by_head: [], gst_summary: [], tax_summary: [], document: {title: "Folio"},
  }
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("receipt_print_preference")) return scenario === "PIN" ? "always" : "ask"
    if (method.endsWith("posted_receipt_action")) {
      if (scenario === "lookup failure") throw Object.assign(new Error("Receipt lookup unavailable"), {network: true})
      return {preference: scenario === "PIN" ? "always" : "ask", payment: "P/3"}
    }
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
    if (scenario === "ask") expect(prompt?.getAttribute("href")).toBe("/receipt/F%201/P%2F3")
    if (scenario === "PIN") expect(cashier.ensureUnlocked.mock.invocationCallOrder[0]).toBeLessThan(open.mock.invocationCallOrder[0])
    expect(node.textContent).not.toContain("Receipt lookup unavailable")
  } finally { await act(async () => root.unmount()) }
})

it("prints the refunded totals from the logged revision in an already-open tab", async () => {
  const receipt = { header: {status: "original", revision: 1, title: "Payment Receipt"},
    property: {currency: "USD", locale: "en-US"}, payment: {amount: 100}, party: {}, stay: {},
    running: {stay_total: 1000, balance_due: 0, paid_to_date: 1100, credit: 100} }
  read.mockResolvedValueOnce({message: receipt})
  const header = {...receipt.header, status: "void"}
  read.mockResolvedValueOnce({message: {...header, receipt: {...receipt, header,
    running: {...receipt.running, paid_to_date: 1000, credit: 0}}}})
  const node = document.createElement("div")
  const root = createRoot(node)
  const total = (label: string) => [...node.querySelectorAll("dt")].find(dt => dt.textContent === label)
    ?.nextElementSibling?.textContent?.replace(/\s/g, " ")
  const snapshot = () => [node.querySelector("strong[role=status]")?.textContent, total("Paid to date"), total("Credit")]
  const print = vi.spyOn(window, "print").mockImplementation(snapshot)
  try {
    await act(async () => root.render(<MemoryRouter><PaymentReceipt /></MemoryRouter>))
    expect(snapshot()).toEqual(["ORIGINAL", "USD 1,100.00", "USD 100.00"])
    await act(async () => node.querySelector("button")!.click())
    expect(print).toHaveReturnedWith(["VOID", "USD 1,000.00", undefined])
  } finally { await act(async () => root.unmount()) }
})

it("prints the logged revision and requires a reason on the next print", async () => {
  const receipt = {header: {status: "original", revision: 0,
    title: "Payment Receipt", reprint_reason_required: 1}, property: {currency: "USD"},
    party: {}, stay: {}, running: {}, payment: {} }
  read.mockResolvedValueOnce({message: receipt})
  read.mockResolvedValueOnce({message: {status: "original", revision: 1,
    receipt: {...receipt, header: {...receipt.header, revision: 1}}}})
  const print = vi.spyOn(window, "print").mockImplementation(() => {})
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/receipt/F/A"]}><Routes>
      <Route path="/receipt/:folio/:payment" element={<PaymentReceipt />} /></Routes></MemoryRouter>))
    expect(node.querySelector("input")).toBeNull()
    await act(async () => node.querySelector("button")!.click())
    expect(read).toHaveBeenLastCalledWith("/api/method/kamra.receipts.record_receipt_print", {
      method: "POST", body: JSON.stringify({folio: "F", payment: "A", reason: "", _lang: "en"}), allowRetry: false,
    })
    expect(print).toHaveBeenCalledOnce()
    expect(node.textContent).toContain("COPY 1")
    expect(node.querySelector("input")).toBeTruthy()
    expect(node.querySelector("button")!.disabled).toBe(true)
  } finally { await act(async () => root.unmount()) }
})

it("uses the desk date format and civil posting time", async () => {
  vi.stubGlobal("kamra_date_format", "dd/mm/yyyy")
  read.mockResolvedValueOnce({message: {header: {title: "Payment Receipt", status: "original",
    business_date: "2026-03-15", received_on: "2026-03-16 01:04:03.123456"},
    property: {currency: "USD"}, party: {}, stay: {}, running: {}, payment: {} }})
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter><PaymentReceipt /></MemoryRouter>))
    expect(node.textContent).toContain("15/03/2026")
    expect(node.textContent).toContain("16/03/2026 01:04")
    expect(node.textContent).not.toContain("123456")
  } finally { await act(async () => root.unmount()) }
})

const dictionaries = import.meta.glob<Record<string, string>>("../src/i18n/locales/*.json", {eager: true, import: "default"})
it.each(Object.entries(dictionaries))("ships receipt terms in %s", (_path, dict) => {
  for (const key of ["ORIGINAL", "COPY {n}", "VOID", "Receipt No.", "Received on", "Stay dates",
    "Foreign amount", "Method", "Reprint reason", "Received by {name}", "Cancelled on", "Transferred to",
    "Paid to date", "Print receipt", "Void reason", "Signature", "Print receipt after payment", "Receipt paper",
    "Require a receipt reprint reason", "Advance Deposit Receipt", "Payment Receipt", "Security Deposit Receipt", "Refund Voucher"]) {
    expect(dict[key], key).toBeTruthy()
  }
})

const preview = {header: {status: "original", revision: 1, title: "Payment Receipt"},
  property: {currency: "USD"}, party: {}, stay: {}, running: {}, payment: {}}

it("keeps the preview visible and refreshes once after a revision-only print response", async () => {
  read.mockClear().mockResolvedValueOnce({message: preview}).mockResolvedValueOnce({message: {revision: 2}})
  let finishRefresh!: (value: unknown) => void
  read.mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve }))
  const print = vi.spyOn(window, "print").mockImplementation(() => {})
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter><PaymentReceipt /></MemoryRouter>))
    await act(async () => node.querySelector("button")!.click())
    expect(node.querySelector("article")?.textContent).toContain("Payment Receipt")
    expect(print).not.toHaveBeenCalled()
    expect(read.mock.calls.map(([url]) => url)).toEqual([
      expect.stringContaining(".payment_receipt?"), expect.stringContaining(".record_receipt_print"),
      expect.stringContaining(".payment_receipt?"),
    ])
    expect(node.querySelector("button")!.disabled).toBe(true)
    await act(async () => finishRefresh({message: {...preview, header: {...preview.header, revision: 2}}}))
    expect(node.querySelector("strong[role=status]")?.textContent).toBe("COPY 1")
    expect(node.querySelector("button")!.disabled).toBe(false)
    expect(read).toHaveBeenCalledTimes(3)
    expect(print).not.toHaveBeenCalled()
  } finally { read.mockReset(); await act(async () => root.unmount()) }
})

it("keeps COPY 2 when an earlier language refresh resolves with COPY 1", async () => {
  const copy = {...preview, header: {...preview.header, status: "copy", revision: 2}}
  let finishRefresh!: (value: unknown) => void
  read.mockResolvedValueOnce({message: preview})
    .mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve }))
    .mockResolvedValueOnce({message: {receipt: copy}})
  const print = vi.spyOn(window, "print").mockImplementation(() => {})
  const node = document.createElement("div")
  const root = createRoot(node)
  const legend = () => node.querySelector("strong[role=status]")?.textContent
  const previousLang = localStorage.getItem("kamra-lang")
  try {
    localStorage.setItem("kamra-lang", "es")
    await act(async () => root.render(<MemoryRouter><PaymentReceipt /></MemoryRouter>))
    await act(async () => {
      localStorage.setItem("kamra-lang", "en")
      window.dispatchEvent(new Event("kamra:lang"))
    })
    expect(read).toHaveBeenLastCalledWith(expect.stringContaining("_lang=en"))
    await act(async () => node.querySelector("button")!.click())
    expect(print).toHaveBeenCalledOnce()
    expect(legend()).toBe("COPY 2")
    await act(async () => finishRefresh({message: copy}))
    expect(legend()).toBe("COPY 2")
  } finally {
    await act(async () => root.unmount())
    if (previousLang === null) localStorage.removeItem("kamra-lang")
    else localStorage.setItem("kamra-lang", previousLang)
    read.mockReset()
  }
})

it("ignores a pending print response after unmount", async () => {
  let finishPrint!: (value: unknown) => void
  read.mockResolvedValueOnce({message: preview})
    .mockImplementationOnce(() => new Promise(resolve => { finishPrint = resolve }))
  const print = vi.spyOn(window, "print").mockImplementation(() => {})
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter><PaymentReceipt /></MemoryRouter>))
    await act(async () => node.querySelector("button")!.click())
  } finally { await act(async () => root.unmount()) }
  await act(async () => finishPrint({message: {receipt: preview}}))
  expect(print).not.toHaveBeenCalled()
})

it.each([true, false])("offers ERP receipt actions with capability %s", async available => {
  rpc.mockResolvedValue({available, receipts: [{doctype: "Payment Entry", name: "PE-7", payment: "P"}]})
  read.mockResolvedValue({message: {header: {receipt_no: "PE-7", revision: 1, title: "Payment Receipt"}, property: {currency: "USD"},
    party: {}, stay: {}, running: {}, payment: {}}})
  const host = document.createElement("div")
  const root = createRoot(host)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/receipt/F/P"]}><Routes>
      <Route path="/receipt/:folio/:payment" element={<PaymentReceipt />} /></Routes></MemoryRouter>))
    for (const label of ["Email", "Download PDF"]) expect(host.textContent?.includes(label)).toBe(available)
    expect(host.textContent).toContain("Print")
  } finally { await act(async () => root.unmount()) }
})
