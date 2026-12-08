// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import CheckOutDialog from "../src/components/CheckOutDialog"
import FolioView from "../src/screens/FolioView"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

async function openBill(currency: string, balance: number, status: string, prints = 0, isVoid = false) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const folio = { name: "R11", property: "Hotel", status: status === "Confirmed" ? "Open" : "Closed", folio_type: "Guest", balance: 0,
    window_no: 1, charges: [], payments: [], charges_total: 99, grand_total: 99, payments_total: 99, tax_total: 0 }
  const invoice = { folio, can_generate_proforma: true, can_deliver_proforma: false, document: { title: "Invoice", number: "INV", is_final: status !== "Confirmed", prints, is_void: isVoid }, settlement_balance: balance, net_collectible_balance: Math.max(0, balance),
    property: { name: "Hotel", logo_url: "/broken.svg", currency }, guest: { name: "Guest" }, stay: { reservation: "S1", status, nights: 1 },
    lines: [], summary_by_head: [], tax_summary: [], gst_summary: [] }
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("folio_invoice")) return invoice
    if (method.endsWith("generate_proforma")) return { proforma: "PF-11", invoice: { ...invoice,
      projected_lines: [{ posting_date: "2031-01-02", charge_type: "Room", description: "Projected suite night", total: 20 }],
      estimate: { posted_total: 99, projected_total: 20, grand_total: 119, balance: 75 },
    } }
    if (method.endsWith("linked_records")) return { folios: [], reservations: [] }
    if (method.endsWith("folio_windows_overview")) return { windows: [folio] }
    return []
  })
  const host = document.createElement("div")
  const root = createRoot(host)
  await act(async () => root.render(<MemoryRouter initialEntries={["/billing/R11"]}><Routes>
    <Route path="/billing/:name" element={<FolioView />} />
  </Routes></MemoryRouter>))
  const button = (label: string) => [...host.querySelectorAll("button")].find(b => b.textContent === label)!
  return { host, button, close: () => act(async () => root.unmount()) }
}


it.each([[1, "ORIGINAL", "info"], [2, "COPY 1", "warning"], [3, "COPY 2", "warning"]] as const)(
  "formats revision %i", async (revision, label, state) => {
    const { copyLegend } = await import("../src/lib/copyLegend")
    expect(copyLegend(revision)).toEqual({ label, state })
    expect(copyLegend(revision, { isVoid: true, isDraft: true })).toEqual({ label: "VOID", state: "error" })
    expect(copyLegend(revision, { isDraft: true })).toEqual({ label: "DRAFT", state: "neutral" })
  })

it("offers the estimate before arrival and audits the interim print from More", async () => {
  const view = await openBill("UGX", 0, "Confirmed")
  vi.spyOn(window, "print").mockImplementation(() => {})
  try {
    expect(view.host.textContent).toContain("No charges are posted before arrival. Print the pro forma for the stay estimate, or the deposit receipt for money received.")
    expect(view.button("Pro forma (stay estimate)").className).toContain("bg-primary-button")
    const more = view.host.querySelector("details")!
    expect(more.querySelector("summary")?.textContent).toBe("More")
    await act(async () => more.querySelector("summary")!.click())
    await act(async () => more.querySelector("button")!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.ledger.record_folio_reprint", { folio: "R11", document: "Interim Folio" })
  } finally { await view.close() }
})

it.each([[0, "Print invoice", "ORIGINAL"], [1, "Reprint invoice", "ORIGINAL"], [2, "Reprint invoice", "COPY 1"]] as const)(
  "uses the invoice's own %i prints", async (prints, label, legend) => {
    const view = await openBill("UGX", 0, "Checked Out", prints)
    try {
      expect(view.button(label)).toBeTruthy()
      expect(view.host.textContent).toContain(legend)
    } finally { await view.close() }
  })

it("labels the closed invoice action at checkout", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  rpc.mockImplementation(async (method: string) => method.endsWith("checkout_context") ? {
    reservation: { name: "S1", status: "Checked Out" }, currency: "UGX",
    folios: [{ folio: "R11", folio_type: "Guest", status: "Closed", invoice_number: "INV",
      sales_invoice: "SI-1", accounting_invoice_resolved: true }],
    groups: {}, totals: {}, billing: { rules: [] }, actions: {}, sop: { steps: [] },
    collect: [], refunds: [], notices: [], pending_bills: [], blockers: [], companions: [],
    city_ledger: [], payment_modes: [], settled: true, till: { open: true },
  } : null)
  const root = createRoot(document.body.appendChild(document.createElement("div")))
  try {
    await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="S1"
      onDone={() => {}} onClose={() => {}} /></MemoryRouter>))
    const link = [...document.querySelectorAll("a")].find(a => a.textContent === "Print invoice")
    expect(link?.href).toContain("R11")
  } finally { await act(async () => root.unmount()) }
})

it("omits the legend on an interim bill after multiple prints", async () => {
  const view = await openBill("UGX", 0, "Confirmed", 2)
  try { expect(view.host.textContent).not.toMatch(/ORIGINAL|COPY \d+/) } finally { await view.close() }
})

it("prints VOID for a void final invoice", async () => {
  const view = await openBill("UGX", 0, "Checked Out", 2, true)
  try { expect(view.host.textContent).toContain("VOID") } finally { await view.close() }
})

it("hides a letterhead logo that fails to load", async () => {
  const view = await openBill("UGX", 0, "Checked Out")
  try {
    const logo = view.host.querySelector<HTMLImageElement>('img[src="/broken.svg"]')!
    await act(async () => logo.dispatchEvent(new Event("error")))
    expect(getComputedStyle(logo).display).toBe("none")
  } finally { await view.close() }
})
