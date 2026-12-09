// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import FolioView from "../src/screens/FolioView"

const { rpc, auth } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), auth: { roles: ["Finance"], proformaDeliveryOnly: false } }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => auth }))
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

async function openBill(currency: string, balance: number, status = "Checked Out", kind = "Guest", generate = true, deliver = false, eligibleRefund = false) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const folio = { name: "R11", property: "Hotel", status: "Open", folio_type: kind, balance: 0,
    window_no: 1, charges: [], payments: [], charges_total: 99, grand_total: 99, payments_total: 99, tax_total: 0 }
  const invoice = { folio, can_generate_proforma: generate, can_deliver_proforma: deliver, settlement_balance: balance, net_collectible_balance: Math.max(0, balance),
    property: { name: "Hotel", currency }, guest: { name: "Guest" }, stay: { reservation: "S1", status, nights: 1 },
    lines: [], summary_by_head: [], tax_summary: [], gst_summary: [] }
  rpc.mockImplementation(async (method: string, args?: { amount: number; gst_rate: number; allow_proforma_fallback?: boolean }) => {
    if (method.endsWith("property_locale")) return { currency, tax_rates: [0, 10] }
    if (method.endsWith("preview_allowance") && args) {
      return { balance_now: balance, balance_after: balance - args.amount - args.amount * args.gst_rate / 100 }
    }
    if (method.endsWith("folio_invoice")) {
      if (auth.roles.includes("Revenue Manager") && !eligibleRefund) {
        if (args?.allow_proforma_fallback) return { view: "issued_proforma" }
        throw Object.assign(new Error("Forbidden"), { status: 403 })
      }
      return invoice
    }
    if (method.endsWith("latest_folio_proforma")) return { proforma: "PF-SAVED", invoice: { ...invoice,
      projected_lines: [], estimate: { grand_total: 211, balance: 122 },
    } }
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

it.each(["UGX", "USD", "KWD"])("prints the returned %s estimate and restores the live folio", async currency => {
  const view = await openBill(currency, 55)
  let printed = ""
  vi.spyOn(window, "print").mockImplementation(() => {
    printed = view.host.textContent ?? ""
    window.dispatchEvent(new Event("afterprint"))
  })
  try {
    await act(async () => view.button("Proforma").click())
    expect(printed).toContain("Projected suite night")
    expect(printed).toContain("119")
    expect(printed).toContain("75")
    expect(view.host.textContent).not.toContain("Projected suite night")
  } finally { await view.close() }
})

it.each(["UGX", "USD", "KWD"])("restricts final closure on %s settled and in-house bills", async currency => {
  for (const [balance, status, kind, disabled] of [
    [30, "Checked Out", "Guest", true], [25, "Checked Out", "Guest", true], [-15, "Checked Out", "Guest", true],
    [0, "Checked In", "Guest", true], [0, "Checked In", "Company", false], [0, "Checked Out", "Guest", false],
  ] as const) {
    const view = await openBill(currency, balance, status, kind)
    try {
      const close = view.button("Close & generate invoice")
      expect.soft(close.disabled).toBe(disabled)
      if (disabled) expect.soft(close.title || close.getAttribute("aria-describedby")).toBeTruthy()
    } finally { await view.close() }
  }
})


it.each([[true, false], [true, true], [false, false], [false, true]])("uses server generation %s and delivery %s permissions", async (generate, deliver) => {
  const view = await openBill("USD", 20, "Confirmed", "Guest", generate, deliver)
  try {
    expect(!!view.button("View proforma")).toBe(generate || deliver)
    expect(!!view.button("Pro forma (stay estimate)")).toBe(generate)
    if (generate || deliver) {
      await act(async () => view.button("View proforma").click())
      expect(!!view.button("Email")).toBe(deliver)
      expect(!!view.host.querySelector('a[download]')).toBe(deliver)
    }
  } finally { await view.close() }
})

it("lets a Revenue Manager open and deliver the issued snapshot without generating or reading the live folio", async () => {
  auth.roles = ["Revenue Manager"]
  auth.proformaDeliveryOnly = true
  rpc.mockClear()
  const view = await openBill("USD", 20, "Confirmed", "Guest", false, true)
  try {
    const open = view.button("View proforma")
    if (open) await act(async () => open.click())
    expect(view.host.textContent).toContain("PF-SAVED")
    expect(view.host.querySelector("a[download]")?.getAttribute("href")).toContain("PF-SAVED")
    expect(view.button("Email")).toBeTruthy()
    expect(rpc.mock.calls.map(([method]) => method)).not.toContain("kamra.ledger.generate_proforma")
    expect(rpc.mock.calls.map(([method]) => method)).not.toContain("kamra.api.folio_invoice")
  } finally { auth.roles = ["Finance"]; auth.proformaDeliveryOnly = false; await view.close() }
})

it.each([false, true])("opens the entitled view for a dual-role manager with eligible refund %s", async eligible => {
  auth.roles = ["Revenue Manager", "Accounts Manager"]
  rpc.mockClear()
  const view = await openBill("USD", 20, "Confirmed", "Guest", false, true, eligible)
  try {
    if (eligible) {
      expect(view.button("View proforma")).toBeTruthy()
      expect(view.host.textContent).not.toContain("PF-SAVED")
    } else {
      expect(view.host.textContent).toContain("PF-SAVED")
      expect(view.host.querySelector("a[download]")).toBeTruthy()
      expect(view.button("View proforma")).toBeUndefined()
    }
  } finally { auth.roles = ["Finance"]; await view.close() }
})

it("shows the empty state when Frappe returns {} for an unissued proforma", async () => {
  const api = await vi.importActual<typeof import("../src/lib/api")>("../src/lib/api")
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({})))
  rpc.mockImplementationOnce(api.call)
  auth.roles = ["Revenue Manager"]
  auth.proformaDeliveryOnly = true
  const view = await openBill("UGX", 0)
  try {
    expect(fetch).toHaveBeenCalledWith("/api/method/kamra.api.latest_folio_proforma", expect.anything())
    expect(view.host.querySelector('[role="status"]')?.textContent).toBe("Nothing to show.")
    expect(view.button("Email")).toBeUndefined()
  } finally { auth.roles = ["Finance"]; auth.proformaDeliveryOnly = false; await view.close() }
})

it.each([[100, 200, -100, "creates credit"], [-54, 54, -108, "increases credit"]] as const)(
  "previews a guest credit against settlement balance %i", async (balance, amount, after, badge) => {
    const view = await openBill("UGX", balance, "Checked In")
    try {
      const field = view.host.querySelector<HTMLInputElement>('input[aria-label="Credit amount"]')
      expect(field).toBeTruthy()
      expect(view.button("Post credit")).toBeTruthy()
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, String(amount))
        field!.dispatchEvent(new Event("input", { bubbles: true }))
      })
      const preview = view.host.querySelector('[aria-live="polite"][aria-label="Credit balance preview"]')
      expect(preview?.textContent).toMatch(new RegExp(`Balance now.*${balance}`))
      expect(preview?.textContent).toMatch(new RegExp(`Balance after.*${after}`))
      expect(preview?.textContent).toContain(badge)
      expect(preview?.textContent).toContain("This would leave the hotel owing the guest")
      expect(view.button("Send for approval")).toBeTruthy()
    } finally { await view.close() }
  },
)

it("updates the projected balance and approval action when allowance tax changes", async () => {
  const view = await openBill("UGX", 105, "Checked In")
  try {
    const field = view.host.querySelector<HTMLInputElement>('input[aria-label="Credit amount"]')!
    const rate = field.closest("label")!.nextElementSibling as HTMLSelectElement
    const preview = view.host.querySelector('[aria-label="Credit balance preview"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, "100")
      field.dispatchEvent(new Event("input", { bubbles: true }))
    })
    expect(preview.textContent).toMatch(/Balance after.*5.*guest owes hotel/)
    expect(view.button("Post credit")).toBeTruthy()
    await act(async () => {
      rate.value = "10"
      rate.dispatchEvent(new Event("change", { bubbles: true }))
    })
    expect(rate.value).toBe("10")
    expect(preview.textContent).toMatch(/Balance after.*-5.*hotel owes guest/)
    expect(preview.textContent).toContain("This would leave the hotel owing the guest")
    expect(view.button("Send for approval")).toBeTruthy()
  } finally { await view.close() }
})

it.each([
  { flow: "allowance", preserve: true, response: { pending: false, status: "Rejected", request: "REQ-1" }, notices: ["Rejected", "REQ-1"] },
  { flow: "discount", preserve: true, response: { pending: false, results: [{ status: "Rejected", request: "REQ-1" }] },
    notices: ["Rejected", "REQ-1"] },
  { flow: "discount", preserve: false, response: { pending: true, results: [
    { serial: "D-1" }, { status: "Rejected", request: "REQ-1" }, { pending: true, request: "REQ-2" },
  ] }, notices: ["Posted (1) D-1", "Pending (1) REQ-2", "Rejected (1) REQ-1"] },
])("shows the $flow submission outcome $notices on the folio", async ({ flow, response, notices, preserve }) => {
  const view = await openBill("UGX", 100)
  const discount = flow === "discount"
  const original = rpc.getMockImplementation()!
  const endpoint = discount ? "kamra.api.post_discount" : "kamra.api.post_allowance"
  rpc.mockImplementation(async (method, args) => {
    if (method !== endpoint) return original(method, args)
    if (args.preview) return { lines: [], total: 10, label: "Discount" }
    return response
  })
  const enter = (field: HTMLInputElement, value: string) => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, value)
    field.dispatchEvent(new Event("input", { bubbles: true }))
  }
  try {
    const field = view.host.querySelector<HTMLInputElement>(discount ? 'input[aria-label="Discount"]' : 'input[aria-label="Credit amount"]')!
    const submit = view.button(discount ? "Give discount" : "Post credit")
    await act(async () => {
      enter(field, "10")
      enter(submit.parentElement!.querySelector('input[placeholder="Reason (required)"]')!, "Recovery")
    })
    if (discount) await act(async () => { await new Promise(resolve => setTimeout(resolve, 400)) })
    expect(submit.disabled).toBe(false)
    await act(async () => submit.click())
    expect(rpc).toHaveBeenCalledWith(endpoint, expect.objectContaining({ reason: "Recovery" }))
    const status = [...view.host.querySelectorAll('[role="status"]')].map(el => el.textContent).join(" ")
    for (const notice of notices) expect(status).toContain(notice)
    expect(field.value).toBe(preserve ? "10" : "")
  } finally { await view.close() }
})
