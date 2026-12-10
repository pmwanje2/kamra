// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import FolioView from "../src/screens/FolioView"

const { rpc, upload } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), upload: vi.fn().mockResolvedValue({ file_url: "/private/files/proof.pdf" }) }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, uploadTo: upload, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: mutableRoles }) }))
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

vi.mock("../src/lib/money", async original => {
  const money = await original<typeof import("../src/lib/money")>()
  return { ...money, useLocale: () => ({ ...money.locale(), payment_modes: ["Cash", "Wallet", "Bank Transfer", "Card", "Foreign Cash"],
    payment_tender_types: { Wallet: "Instant" }, fx_currencies: ["USD"], tender_modes: null }) }
})

let mutableRoles = ["Finance"]
async function openCard(status = "Checked In", folioType = "Guest", posted = -170232, hasPosition = true) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const folio = { name: "R11", property: "Hotel", status: "Open", folio_type: folioType, balance: posted,
    window_no: 1, charges: [], payments: ["A", "B"].map(name => ({ name, amount: 25, mode: "Legacy", payment_kind: "Advance", reference: "folio:private", posting_date: "2031-01-02" })), charges_total: 99, grand_total: 99, payments_total: 99, tax_total: 0 }
  const invoice = { folio, document: { title: "Invoice", number: "INV", is_final: status !== "Confirmed", prints: 0 }, settlement_balance: posted, net_collectible_balance: Math.max(0, posted),
    property: { name: "Hotel", currency: "UGX" }, guest: { name: "Guest" }, stay: { reservation: "S1", status, nights: 1 },
    lines: [], summary_by_head: [], tax_summary: [], gst_summary: [] }
  rpc.mockImplementation(async (method: string) => {
    if (method.endsWith("preview_opening")) return {ok: 1, skipped: 0, issues: [], currency: "UGX", sample: [{amount: 25}]}
    if (method.endsWith("run_opening")) return {posted: {deposit: 1}, errors: []}
    if (method.endsWith("preview_allowance")) throw { status: 417, body: JSON.stringify({ _server_messages: JSON.stringify([{ message: "KMR-ALW-011", raise_exception: 1 }]) }) }
    if (method.endsWith("folio_invoice")) return invoice
    if (method.endsWith("get_stay_position")) return hasPosition ? { unposted_nights: 1, estimated_balance_due: 45000, credit: 0, posted_charges: 0, total_cost_of_stay: 215232 } : null
    if (method.endsWith("payment_display")) return {
      A: { mode_label: "Mobile wallet", display_kind: "Deposit", reference: "customer-7" },
      B: { mode_label: "Desk cash", display_kind: "Payment", reference: null },
    }
    if (method.endsWith("list_exchange_rates")) return { settlement_rates: [{ currency: "USD", settlement_rate: 3750 }] }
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



async function enter(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
    input.dispatchEvent(new Event("input", { bubbles: true }))
  })
}

it("switches the denied allowance to an in-house advance with the same amount", async () => {
  const { host, button, close } = await openCard()
  try {
    await enter(host.querySelector('[aria-label="Credit amount"]')!, "123")
    expect(host.textContent).toContain("KMR-ALW-011")
    await act(async () => button("Record an advance payment").click())
    expect(button("Advance payment").getAttribute("aria-pressed")).toBe("true")
    expect(host.querySelector<HTMLInputElement>('[aria-label="Amount collected"]')?.value).toBe("123")
  } finally { await close() }
})

it("marks exponent notation invalid before upload or preview", async () => {
  const { host, button, close } = await openCard()
  try {
    await act(async () => button("Prior-system advance").click())
    const input = host.querySelector<HTMLInputElement>('[aria-label="Advance amount"]')!
    await enter(input, "1e3")
    expect(input.getAttribute("aria-invalid")).toBe("true")
  } finally { await close() }
})

it("previews and posts the same evidenced opening deposit", async () => {
  mutableRoles = ["Finance"]
  const { host, button, close } = await openCard()
  try {
    await act(async () => button("Prior-system advance").click())
    await enter(host.querySelector('[aria-label="Advance amount"]')!, "25")
    const input = host.querySelector<HTMLInputElement>('input[type="file"]')!
    const file = new File(["receipt"], "proof.pdf", {type: "application/pdf"})
    Object.defineProperty(input, "files", {value: [file]})
    await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })))
    expect(upload).toHaveBeenCalledWith("upload_file", file, expect.objectContaining({ is_private: "1" }))
    await enter(host.querySelector('[aria-label="Advance amount"]')!, "1e3")
    expect(button("Preview").disabled).toBe(true)
    await enter(host.querySelector('[aria-label="Advance amount"]')!, "24.8")
    await act(async () => button("Preview").click())
    expect(button("Post advance").parentElement?.textContent).toMatch(/UGX\s*25/)
    await act(async () => button("Post advance").click())
    const preview = rpc.mock.calls.find(([m]) => m === "kamra.golive.preview_opening")!
    expect(preview[1].csv_text).toContain('"/private/files/proof.pdf"')
    expect(rpc.mock.calls).toContainEqual(["kamra.golive.run_opening", preview[1]])
  } finally { await close() }
})

it.each(["Front Desk", "System Manager"])("keeps the migration form out of %s actions", async role => {
  mutableRoles = [role]
  const { button, close } = await openCard()
  try { expect(button("Prior-system advance")).toBeUndefined() }
  finally { await close(); mutableRoles = ["Finance"] }
})
