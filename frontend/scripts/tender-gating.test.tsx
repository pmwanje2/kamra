// @vitest-environment jsdom
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import GroupControl from "../src/components/GroupControl"
import { StayBilling } from "../src/components/RoomStayPanels"
import NoShowDialog from "../src/components/NoShowDialog"
import type { RoomDetail } from "../src/lib/rooms"
import { call } from "../src/lib/api"

import CheckOutDialog from "../src/components/CheckOutDialog"
import FolioWindowTabs from "../src/components/FolioWindowTabs"
import CRS from "../src/screens/CRS"

const offered = ["Cash", "Card", "MTN MOMO", "AIRTEL MONEY"]
let mapped = offered
vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  return { ...money, useLocale: () => ({
    ...money.locale(), currency: "UGX",
    payment_modes: ["Bank Transfer", "Cash", "Card", "Mobile Money"],
    tender_modes: [...mapped.map(mode => ({ mode, currencies: ["UGX"] })),
      { mode: "Foreign Cash", currencies: ["USD"] }],
  }) }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: vi.fn(),
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Hotel Admin"] }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({}) }))

let host: HTMLDivElement
let root: Root
beforeEach(() => {
  mapped = offered
  vi.clearAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  root = createRoot(host)
  vi.mocked(call).mockImplementation(async (method) => {
    if (method.endsWith(".no_show_preview")) return { paid: 100, credit_default: "Refund" }
    if (method.endsWith(".eod_mark_no_show")) return { credit: 100 }
    if (method.endsWith(".reservation_folios")) return []
    if (method.endsWith(".group_detail")) return {
      group: { name: "G", status: "Confirmed", group_name: "Conference", rooms_total: 1 },
      pickup: [], money: { due: 100 }, attrition: {}, room_types: [], rooming_list: [],
      master_folio: "F", master_folio_status: "Open", master_folio_balance: 100,
    }
    return null
  })
})
afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
})

async function render(panel: ReactNode) {
  await act(async () => root.render(<MemoryRouter>{panel}</MemoryRouter>))
}
async function click(label: string) {
  const button = [...host.querySelectorAll("button")].find(b => b.textContent === label)
  expect(button, label).toBeDefined()
  await act(async () => button!.click())
}
function expectTenders() {
  const controls = [...host.querySelectorAll("select, [role=radiogroup]")]
  const picker = controls.find(el => [...el.querySelectorAll("option, [role=radio]")]
    .some(option => option.textContent === "Cash"))
  expect(picker).toBeDefined()
  expect([...picker!.querySelectorAll("option, [role=radio]")].map(el => el.textContent)).toEqual(offered)
}

it("gates the security deposit collection picker", async () => {
  const deposit = { history: [], status: "Required", can_collect: true, due: 100 } as unknown as SecurityDepositState
  await render(<SecurityDepositPanel reservation="R" deposit={deposit} canStart onChanged={vi.fn()} />)
  await click("Collect deposit")
  expectTenders()
})

it("gates the room stay payment picker", async () => {
  await render(<StayBilling d={{ stay: { name: "R" } } as RoomDetail} onChanged={vi.fn()} />)
  expectTenders()
})

it("gates the no-show refund picker", async () => {
  await render(<NoShowDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  await click("Mark no-show")
  expectTenders()
})

it("gates the group bill settlement picker", async () => {
  await render(<GroupControl row={{ name: "G" }} reload={vi.fn()} />)
  await click("Settle group bill")
  expectTenders()
})

const noModes = "No payment methods are available for UGX"

function button(pattern: RegExp) {
  const match = [...host.querySelectorAll("button")].find(el => pattern.test(el.textContent ?? ""))
  expect(match, String(pattern)).toBeDefined()
  return match!
}

function checkout(modes: string[]) {
  return {
    reservation: { name: "R", status: "Checked In" }, currency: "UGX", currency_symbol: "UGX ",
    payment_modes: modes, till_open: true, till: { open: true }, folios: [], groups: {},
    totals: { owed: 100, refund_due: 30 }, billing: { rules: [] }, actions: {}, sop: { steps: [] },
    collect: [{ folio: "F", folio_type: "Guest", amount: 100 }],
    refunds: [{ kind: "deposit", folio: "G", source: "security_deposit", amount: 30, mode: modes[0] ?? null }],
    pending_bills: [], blockers: [], notices: [], companions: [], city_ledger: [],
  }
}

async function showCheckout(getModes: () => string[]) {
  vi.mocked(call).mockImplementation(async method => method.endsWith(".checkout_context") ? checkout(getModes()) : null)
  await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  await act(async () => button(/Payment/).click())
}

it("blocks a deposit refund without a selectable tender", async () => {
  await showCheckout(() => [])
  const refund = button(/^Refund UGX/)
  await act(async () => refund.click())
  expect(call).not.toHaveBeenCalledWith("kamra.api.refund_security_deposit", expect.anything())
  expect(refund.disabled).toBe(true)
  expect(host.textContent).toContain(noModes)
})

it("blocks collection and extra splits without a selectable tender", async () => {
  await showCheckout(() => [])
  const collect = button(/^Collect UGX/)
  await act(async () => collect.click())
  expect(call).not.toHaveBeenCalledWith("kamra.api.add_folio_payments", expect.anything())
  expect(collect.disabled).toBe(true)
  expect(button(/Add another payment mode/).disabled).toBe(true)
  expect(host.textContent).toContain(noModes)
})

it("revalidates the collection line when a refund refreshes checkout", async () => {
  let modes = ["Cash"]
  await showCheckout(() => modes)
  expect(button(/^Collect UGX/).disabled).toBe(false)
  modes = ["Card"]
  await act(async () => button(/^Refund UGX/).click())
  expect(call).toHaveBeenCalledWith("kamra.api.refund_security_deposit", expect.objectContaining({ mode: "Cash" }))
  expect(button(/^Collect UGX/).disabled).toBe(true) // Card requires a reference
  expect(host.textContent).toContain("Reference (required)")
})

it("explains an empty home currency matrix at the room-stay picker", async () => {
  mapped = []
  await render(<StayBilling d={{ stay: { name: "R" } } as RoomDetail} onChanged={vi.fn()} />)
  expect(host.textContent).toContain(noModes)
})

it("retains a direct-bill window's stored Company Credit on save", async () => {
  const window = { name: "W", folio_type: "Company", payee_type: "Company", payee_company: "C",
    payment_method: "Company Credit", status: "Open", balance: 0, grand_total: 0, payments_total: 0 }
  await render(<FolioWindowTabs currentFolio="W" windows={[window]} currency="UGX" reservation="R"
    groupBooking={null} windowCap={8} canAddWindow busy={false} onDeleteEmpty={vi.fn()}
    onWindowChanged={vi.fn()} act={async fn => { await fn() }} />)
  await click("Edit payee")
  const picker = host.querySelector<HTMLSelectElement>('[aria-label="Window payment method"]')!
  expect(picker.value).toBe("Company Credit")
  await click("Save window")
  expect(call).toHaveBeenCalledWith("kamra.payment_transfers.update_folio_window",
    expect.objectContaining({ payment_method: "Company Credit" }))
})

it("uses the paying legs' common tenders after every CRS replan", async () => {
  let modes = ["Card"]
  const trip = { name: "ITN-1", status: "Confirmed", guest_name: "Musa", total: 100,
    legs: [{ reservation: "R", property: "P", status: "Confirmed" }] }
  vi.mocked(call).mockImplementation(async method => {
    if (method.endsWith(".list_itineraries")) return [trip]
    if (method.endsWith(".get_itinerary")) return trip
    if (method.endsWith(".trip_advance_preview")) return {
      currency: "UGX", currency_symbol: "UGX ", legs: [], amount: 100, payment_modes: modes,
    }
    return null
  })
  await render(<CRS />)
  await act(async () => button(/ITN-1/).click())
  await click("Take trip advance")
  const picker = host.querySelector<HTMLSelectElement>('select[aria-label="Payment mode"]')!
  expect([...picker.options].map(o => o.value)).toEqual(["Card"])
  modes = ["Cash"]
  await click("Show split")
  expect(picker.value).toBe("Cash")
  modes = []
  await click("Show split")
  expect(picker.options.length).toBe(0)
  expect(button(/^Take UGX/).disabled).toBe(true)
  expect(host.textContent).toContain(noModes)
})

it("settles an outlet bill using the displayed mode after checkout refresh", async () => {
  let payModes = ["Cash", "Card"]
  vi.mocked(call).mockImplementation(async method => method.endsWith(".checkout_context") ? {
    ...checkout(["Cash"]),
    pending_bills: [
      { kind: "pos", name: "MEAL", label: "Restaurant", status: "Open", hint: "", pay_modes: payModes, can_act: true, amount: 100 },
      { kind: "laundry", name: "BAG", label: "Laundry", status: "In Process", hint: "", pay_modes: [], can_act: true, can_mark_ready: true },
    ],
  } : null)
  await render(<CheckOutDialog reservation="R" onDone={vi.fn()} onClose={vi.fn()} />)
  const picker = host.querySelector<HTMLSelectElement>('[data-testid="pending-bill"] select')!
  await act(async () => {
    picker.value = "Card"
    picker.dispatchEvent(new Event("change", { bubbles: true }))
  })
  expect(picker.value).toBe("Card")
  payModes = ["Cash"]
  await click("Bag is back: mark ready")
  expect(picker.value).toBe("Cash")
  await click("Settle separately")
  expect(call).toHaveBeenCalledWith("kamra.pos.pay_order", { order: "MEAL", mode: "Cash" })
})
