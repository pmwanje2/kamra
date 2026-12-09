// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { expect, it, vi } from "vitest"
import { MemoryRouter } from "react-router-dom"
import CheckOutDialog from "../src/components/CheckOutDialog"
import { call } from "../src/lib/api"

vi.mock("../src/lib/api", async original => ({ ...await original<typeof import("../src/lib/api")>(), call: vi.fn() }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({ ensureUnlocked: vi.fn() }) }))
it("uses the bridge request capability and selected receipt and reason", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  const ctx = {
    reservation: { name: "R", status: "Checked In" }, currency: "UGX", currency_symbol: "UGX ",
    payment_modes: ["Cash", "Card"], till_open: true, till: { open: true }, folios: [], groups: {},
    totals: { owed: 0, refund_due: 30 }, billing: { rules: [] }, sop: { steps: [] },
    collect: [], refunds: [{kind:"folio", folio:"F", amount:30, mode:"Card"}],
    pending_bills: [], blockers: [], notices: [], companions: [], city_ledger: [],
    actions: [{id:"refund_local", enabled:false, hidden:true, folio:"F"}, {id:"request_refund", enabled:true, folio:"F"}],
    refund: {F: {due:30, tenders:[{row:"P", mode:"Card", refundable:30}], enabled_modes:["Cash","Card"],
      cross_tender_reasons:[{code:"CLOSED",description:"Card closed/expired"}], pending_requests:[],
      lanes:{L1:{enabled:false,limit:0}, L2:{approvers:[]}}, cash_payout:{enabled:true}}},
  }
  vi.mocked(call).mockImplementation(async m => m.endsWith(".checkout_context") ? ctx : null)
  const buttons = () => [...host.querySelectorAll("button")]
  try {
    await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} /></MemoryRouter>))
    await act(async () => buttons().find(b => /Payment/.test(b.textContent!))!.click())
    expect(buttons().some(b => /^Refund UGX/.test(b.textContent!))).toBe(false)
    const change = async (label: string, value: string) => {
      const field = host.querySelector<HTMLSelectElement>(`select[aria-label="${label}"]`)!
      await act(async () => { field.value = value; field.dispatchEvent(new Event("change", { bubbles:true })) })
    }
    await change("Another payment method", "Cash")
    await change("Cross-tender reason", "CLOSED")
    await act(async () => buttons().find(b => b.textContent === "Request supervisor approval")!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.request_folio_refund", expect.objectContaining({
      payment_row:"P", idempotency_key:expect.stringMatching(/.+/), destination_mode:"Cash", reason_code:"CLOSED",
    }))
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
