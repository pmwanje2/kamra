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

const offered = ["Cash", "Card", "MTN MOMO", "AIRTEL MONEY"]
vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  return { ...money, useLocale: () => ({
    ...money.locale(), currency: "UGX",
    payment_modes: ["Bank Transfer", "Cash", "Card", "Mobile Money"],
    tender_modes: [...offered.map(mode => ({ mode, currencies: ["UGX"] })),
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
