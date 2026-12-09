// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { expect, it, vi } from "vitest"
import { MemoryRouter } from "react-router-dom"
import CheckOutDialog from "../src/components/CheckOutDialog"
import refundSource from "../src/components/CheckoutRefund.tsx?raw"
import { call } from "../src/lib/api"

vi.mock("../src/lib/api", async original => ({ ...await original<typeof import("../src/lib/api")>(), call: vi.fn() }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({ ensureUnlocked: vi.fn(), withPin: (fn: (pin: string) => unknown) => fn("test-pin") }) }))
const checkoutFixture = () => ({
    reservation: { name: "R", status: "Checked In" }, currency: "UGX", currency_symbol: "UGX ",
    payment_modes: ["Cash", "Card"], till_open: true, till: { open: true }, folios: [], groups: {},
    totals: { owed: 0, refund_due: 30 }, billing: { rules: [] }, sop: { steps: [] },
    collect: [], refunds: [{kind:"folio", folio:"F", amount:30, mode:"Card"}],
    pending_bills: [], blockers: [], notices: [], companions: [], city_ledger: [],
    actions: [{id:"refund_local", enabled:false, hidden:true, folio:"F"}, {id:"request_refund", enabled:true, folio:"F"}],
    refund: {F: {due:30, tenders:[{row:"P", mode:"Card", refundable:30}], enabled_modes:["Cash","Card"],
      cross_tender_reasons:[{code:"CLOSED",description:"Card closed/expired"}], pending_requests:[],
      lanes:{L1:{enabled:false,limit:0}, L2:{approvers:[]}}, cash_payout:{enabled:true}}},
  })

it("uses the bridge request capability and selected receipt and reason", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  const ctx = checkoutFixture()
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

it.each([["A", 0.32], ["B", 0.68]] as const)(
  "displays and submits the exact local payout for receipt %s", async (row, amount) => {
    const ctx = checkoutFixture()
    const payload = {...ctx, currency_decimals:0, totals:{owed:0, refund_due:1},
      refunds:[{kind:"folio",folio:"F",amount:1,mode:"Card"}],
      actions:[{id:"refund_local",enabled:true,folio:"F"}],
      refund:{F:{...ctx.refund.F, due:1, available:1, tenders:[
        {row:"A",mode:"Card",refundable:0.32}, {row:"B",mode:"Card",refundable:0.68},
      ]}}}
    const rpc = vi.mocked(call).mockClear().mockImplementation(async m => m.endsWith(".checkout_context") ? payload : null)
    const host = document.createElement("div")
    const root = createRoot(host)
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    try {
      await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} /></MemoryRouter>))
      const buttons = () => [...host.querySelectorAll("button")]
      await act(async () => buttons().find(b=>/Payment/.test(b.textContent!))!.click())
      const select = [...host.querySelectorAll("select")].find(s=>[...s.options].some(o=>o.value==="A"))!
      await act(async () => { select.value=row; select.dispatchEvent(new Event("change",{bubbles:true})) })
      const pay = buttons().find(b=>b.textContent?.startsWith("Refund UGX"))!
      expect(pay.textContent).toBe("Refund UGX " + amount)
      await act(async () => pay.click())
      expect(rpc).toHaveBeenCalledWith("kamra.api.refund_folio_payment", expect.objectContaining({payment_row:row, amount}))
    } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
  },
)

it("shows an enabled standalone cash refund without an open-till warning", async () => {
  const {default: CheckoutRefund} = await import("../src/components/CheckoutRefund")
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<CheckoutRefund folio="F" options={{
      due:30, tenders:[{row:"P", mode:"Cash", refundable:30}], cash_modes:["Cash"],
      enabled_modes:["Cash"], cross_tender_reasons:[], pending_requests:[],
      lanes:{L1:{enabled:false,limit:0}}, cash_payout:{enabled:false},
    }} actions={[{id:"refund_local", enabled:true, folio:"F"}]} busy={false} fmt={String}
    receipt={vi.fn()} run={async fn => { await fn() }} />))
    expect(host.querySelector("button")?.disabled).toBe(false)
    expect(host.textContent).not.toContain("Open your till")
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it("defaults a standalone FX receipt to the mapped home cash tender", async () => {
  const {default: CheckoutRefund} = await import("../src/components/CheckoutRefund")
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<CheckoutRefund folio="F" options={{
      due:30, tenders:[{row:"P", mode:"Foreign Cash", default_refund_mode:"Home Cash", refundable:30}],
      enabled_modes:["Home Cash"], cash_modes:["Home Cash"], cross_tender_reasons:[],
      pending_requests:[], lanes:{L1:{enabled:false,limit:0}}, cash_payout:{enabled:true},
    }} actions={[{id:"refund_local", enabled:true, folio:"F"}]} busy={false} fmt={String}
    receipt={vi.fn()} run={async fn => { await fn() }} />))
    const button = host.querySelector("button")!
    expect(button.disabled).toBe(false)
    await act(async () => button.click())
    expect(call).toHaveBeenCalledWith("kamra.api.refund_folio_payment", expect.objectContaining({payment_row:"P", mode:"Home Cash"}))
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it.each([["USD", "EUR", "USD"], ["", "EUR", "EUR"]])(
  "shows the pending payout currency (%s, %s) and keeps withdrawal available without credit", async (paidFrom, paidTo, expected) => {
  const {default: CheckoutRefund} = await import("../src/components/CheckoutRefund")
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<CheckoutRefund folio="F" options={{
      due:0, available:0, tenders:[], enabled_modes:[], cash_modes:[], cross_tender_reasons:[],
      pending_requests:[{name:"PE",workflow_state:"Draft",paid_amount:30,mode_of_payment:"Card",
        paid_from_account_currency:paidFrom,paid_to_account_currency:paidTo,kamra_correction_row:"P",approvers:[]}],
      lanes:{L1:{enabled:false,limit:0}}, cash_payout:{enabled:false},
    }} actions={[{id:"withdraw_refund", enabled:true, folio:"F", payment_entry:"PE"}]} busy={false} fmt={String}
    receipt={vi.fn()} run={async fn => { await fn() }} />))
    expect(host.querySelector("article p")?.textContent).toContain(expected + " 30")
    expect(host.textContent).not.toContain("The guest is owed 0")
    await act(async () => host.querySelector("button")!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.withdraw_folio_refund", {payment_entry:"PE"})
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it("reopens the Payment step for a settled bill with a pending refund", async () => {
  const ctx = checkoutFixture()
  const pending = {name:"PE", workflow_state:"Draft", paid_amount:30, mode_of_payment:"Card",
    paid_from_account_currency:"USD", kamra_correction_row:"P", approvers:[]}
  const payload = {...ctx, settled:true, refunds:[], totals:{owed:0,refund_due:0},
    refund:{F:{...ctx.refund.F, due:0, pending_requests:[pending]}},
    actions:[{id:"withdraw_refund",folio:"F",payment_entry:"PE",enabled:true}]}
  vi.mocked(call).mockImplementation(async m => m.endsWith(".checkout_context") ? payload : null)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} /></MemoryRouter>))
    const button = (label: string) => [...host.querySelectorAll("button")].find(b => b.textContent?.includes(label))
    expect(button("Payment")).toBeDefined()
    await act(async () => button("Payment")!.click())
    await act(async () => button("Withdraw")!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.withdraw_folio_refund", {payment_entry:"PE"})
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it("retries with the Kamra destination and forwards a required cashier PIN at payout", async () => {
  const ctx = checkoutFixture()
  const pe = {name:"PE", workflow_state:"Rejected", paid_amount:30, mode_of_payment:"MTN MoMo",
    destination_tender:"Mobile Money", paid_from_account_currency:"UGX", kamra_correction_row:"P", approvers:[]}
  const payload = {...ctx, pin_required:true, refund:{F:{...ctx.refund.F,
    enabled_modes:["Card","Mobile Money"], pending_requests:[pe]}},
    actions:[...ctx.actions, ...["retry_refund","pay_out_refund"].map(id=>({id,folio:"F",payment_entry:"PE",enabled:true}))]}
  vi.mocked(call).mockImplementation(async m => m.endsWith(".checkout_context") ? payload : null)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} /></MemoryRouter>))
    const buttons = () => [...host.querySelectorAll("button")]
    await act(async () => buttons().find(b=>/Payment/.test(b.textContent!))!.click())
    await act(async () => buttons().find(b=>b.textContent === "Retry")!.click())
    expect(host.querySelector<HTMLSelectElement>('select[aria-label="Another payment method"]')!.value).toBe("Mobile Money")
    const input = host.querySelector<HTMLInputElement>("article input")!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,"TERM-1")
      input.dispatchEvent(new Event("input",{bubbles:true}))
    })
    await act(async () => buttons().find(b=>b.textContent === "Pay Out")!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.pay_out_folio_refund",
      {payment_entry:"PE",reference_no:"TERM-1",pin_secret:"test-pin"})
    expect(input.value).toBe("")
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it.each([[100, 100, 30, 30], [20, 100, 30, 20], [100, 15, 30, 15], [100, 65, null, 65]] as const)(
  "retries the rejected home amount within folio %i and receipt %i", async (available, refundable, homeAmount, expected) => {
    const ctx = checkoutFixture()
    const rejected = {name:"REJECTED", workflow_state:"Rejected", paid_amount:2, home_amount:homeAmount, base_paid_amount:homeAmount, paid_to_account_currency:"EUR",
      mode_of_payment:"Card", paid_from_account_currency:"EUR", kamra_correction_row:"P", approvers:[]}
    const payload = {...ctx, actions:[...ctx.actions, {id:"retry_refund",folio:"F",payment_entry:"REJECTED",enabled:true}],
      refund:{F:{...ctx.refund.F, due:100, available, tenders:[{row:"P",mode:"Card",refundable}],
        lanes:{L1:{enabled:true,limit:100}}, pending_requests:[rejected]}}}
    vi.mocked(call).mockClear().mockImplementation(async m => m.endsWith(".checkout_context") ? payload : {needs_approval:true})
    const host = document.createElement("div")
    const root = createRoot(host)
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    try {
      await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} /></MemoryRouter>))
      const buttons = () => [...host.querySelectorAll("button")]
      await act(async () => buttons().find(b=>/Payment/.test(b.textContent!))!.click())
      await act(async () => buttons().find(b=>b.textContent === "Retry")!.click())
      const refund = buttons().find(b=>b.textContent?.endsWith("to Card"))!
      expect(refund.textContent).toContain(String(expected))
      const input = refund.closest("section")!.querySelector("input")!
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,"receipt")
        input.dispatchEvent(new Event("input",{bubbles:true}))
      })
      await act(async () => refund.click())
      expect(call).toHaveBeenCalledWith("kamra.api.request_folio_refund", expect.objectContaining({payment_row:"P", amount:expected}))
    } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
  },
)

it.each(["payout and refresh", "manual selection", "automatic selection"])(
  "requires a fresh terminal reference after %s", async change => {
    const {default: CheckoutRefund} = await import("../src/components/CheckoutRefund")
    const host = document.createElement("div")
    const root = createRoot(host)
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    const rpc = vi.mocked(call).mockClear().mockImplementation(async (_method, args) => ({
      payment_entry: "PE-" + args?.payment_row, needs_approval: false,
    }))
    const renderRows = (rows: string[]) => act(async () => root.render(<CheckoutRefund
      folio="F" options={{...checkoutFixture().refund.F, cash_modes:[], lanes:{L1:{enabled:true,limit:100}},
        tenders:rows.map(row => ({row,mode:"Card",refundable:30}))}}
      actions={checkoutFixture().actions} busy={false} fmt={String} receipt={vi.fn()} run={async fn => {await fn()}} />))
    const input = () => host.querySelector("input")!
    const payout = () => host.querySelector("button")!
    const enter = (value: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input(),value)
      input().dispatchEvent(new Event("input",{bubbles:true}))
    })
    try {
      await renderRows(["A","B"])
      await enter("TERM-A")
      if (change === "payout and refresh") {
        await act(async () => payout().click())
        expect(rpc).toHaveBeenCalledWith("kamra.api.pay_out_folio_refund", {payment_entry:"PE-A", reference_no:"TERM-A"})
        expect(input().value).toBe("")
      }
      if (change === "manual selection") {
        await act(async () => {
          const select = host.querySelector("select")!
          select.value = "B"
          select.dispatchEvent(new Event("change",{bubbles:true}))
        })
      } else {
        await renderRows(["B"])
      }
      expect(input().value).toBe("")
      expect(payout().disabled).toBe(true)
      await enter("TERM-B")
      await act(async () => payout().click())
      expect(rpc).toHaveBeenCalledWith("kamra.api.pay_out_folio_refund", {payment_entry:"PE-B", reference_no:"TERM-B"})
    } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
  },
)

it("translates every checkout refund label in all eight dictionaries", () => {
  const labels = [...refundSource.matchAll(/\bt\("([^"]+)"/g)].map(m=>m[1])
  expect(new Set(labels).size).toBeGreaterThanOrEqual(26)
  const locales = import.meta.glob<Record<string,string>>("../src/i18n/locales/*.json",{eager:true,import:"default"})
  expect(Object.keys(locales)).toHaveLength(8)
  for (const [locale, dict] of Object.entries(locales)) {
    for (const label of labels) expect(dict[label]?.trim(), locale + " " + label).toBeTruthy()
  }
})

it.each([true, false])("gates Refund later on the server capability %s", async enabled => {
  const ctx = {...checkoutFixture(), can_checkout_with_pending_refund: enabled}
  vi.mocked(call).mockImplementation(async m => m.endsWith(".checkout_context") ? ctx : null)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<MemoryRouter><CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} /></MemoryRouter>))
    await act(async () => [...host.querySelectorAll("button")].find(b => /Payment/.test(b.textContent!))!.click())
    expect([...host.querySelectorAll("button")].some(b => b.textContent === "Refund later")).toBe(enabled)
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it("shows the native refund decision on a PMS approval card", async () => {
  const {default: Approvals} = await import("../src/screens/AllowanceApprovals")
  vi.mocked(call).mockResolvedValue({requests:[], refunds:[{name:"PE-42", folio:"F",
    workflow_state:"Pending Approval", currency:"USD", amount:42, actions:["Release"]}]})
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<MemoryRouter><Approvals /></MemoryRouter>))
    expect(host.textContent).toContain("PE-42")
    await act(async () => [...host.querySelectorAll("button")].find(b => b.textContent === "Release")!.click())
    expect(call).toHaveBeenCalledWith("kamra.api.decide_folio_refund", {payment_entry:"PE-42", action:"Release"})
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})

it("reconciles an ambiguous refund decision in PMS and formats the amount", async () => {
  const {default: Approvals} = await import("../src/screens/AllowanceApprovals")
  const {PendingRefundStatus} = await import("../src/components/PendingRefundStatus")
  const {fmtAmount} = await import("../src/lib/money")
  const row = {name:"PE-ambiguous", folio:"F", workflow_state:"Pending Approval", currency:"EUR", amount:12.5, actions:["Reject"]}
  let pending = true
  vi.mocked(call).mockImplementation(async m => {
    if (m.endsWith("decide_folio_refund")) { pending = false; throw Error("Response lost") }
    return {requests:[], refunds:pending ? [row] : []}
  })
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  try {
    await act(async () => root.render(<MemoryRouter><Approvals /><PendingRefundStatus rows={[{...row, role:"Finance"}]} /></MemoryRouter>))
    expect.soft(host.textContent).not.toContain("Open in Approvals Inbox")
    expect.soft(host.querySelector('a[href^="/app/"]')).toBeNull()
    const formatted = fmtAmount(12.5, "EUR")
    expect.soft(host.querySelector("article")?.textContent).toContain(formatted)
    expect.soft(host.querySelector('[role="status"]')?.textContent).toContain(formatted)
    await act(async () => [...host.querySelectorAll("button")].find(b => b.textContent === "Reject")!.click())
    expect(host.textContent).not.toContain("PE-ambiguous")
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals() }
})
