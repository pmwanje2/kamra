// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, expect, it, vi } from "vitest"
import CheckInDialog from "../src/components/CheckInDialog"
import { call } from "../src/lib/api"

vi.mock("../src/lib/api", async (original) => ({ ...await original<typeof import("../src/lib/api")>(), call: vi.fn() }))
vi.mock("../src/components/AlertBanner", () => ({ default: () => null }))
vi.mock("../src/lib/money", async (original) => ({
  ...await original<typeof import("../src/lib/money")>(),
  fmtMoney: (n: number) => "UGX " + n.toLocaleString("en-US"),
}))

let root: Root
async function renderBilling(credit = 0, projectionUnavailable = 0) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.mocked(call).mockResolvedValue({
    reservation: { name: "K6", guest_name: "Guest", adults: 1 }, records: {}, keys: {}, room: {},
    guest: {}, room_charges: {}, missing_required: [], alerts: [],
    steps: [{ step_key: "billing_check", relevant: true, state: "todo", title: "Billing" }],
    deposit: { security: { held: 100000 } },
    billing: { payer: "Guest", options: ["Guest"], stay_total: 1259536, advance_paid: credit ? 1300000 : 800000,
      balance_due: credit ? 0 : 459536, credit, projection_unavailable: projectionUnavailable },
  })
  const host = document.createElement("div")
  root = createRoot(host)
  await act(async () => root.render(<CheckInDialog reservation="K6" onDone={vi.fn()} onClose={vi.fn()} />))
  return host
}

afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
})

function amount(host: HTMLElement, label: string) {
  return Array.from(host.querySelectorAll("dt")).find(term => term.textContent === label)?.nextElementSibling
}

it("shows the stay estimate, receipts, security hold and outstanding amount", async () => {
  const host = await renderBilling()
  expect(amount(host, "Stay total (estimated)")?.textContent).toBe("UGX 1,259,536")
  expect(amount(host, "Deposits received")?.textContent).toBe("UGX 800,000")
  expect(amount(host, "Security deposit held")?.textContent).toBe("UGX 100,000")
  const due = amount(host, "Estimated balance due")
  expect(due?.textContent).toBe("UGX 459,536")
  expect(due?.classList.contains("text-warning-ink")).toBe(true)
})

it("shows an overpayment as a positive credit", async () => {
  const host = await renderBilling(40464)
  const credit = amount(host, "Credit on stay")
  expect(credit?.textContent).toBe("UGX 40,464")
  expect(credit?.classList.contains("text-success-ink")).toBe(true)
  expect(host.textContent).not.toMatch(/Left to pay|Estimated balance due|[-−]40,464/)
})

it("explains the booked-total fallback", async () => {
  const host = await renderBilling(0, 1)
  expect(host.querySelector('[role="status"].bg-info-subtle')?.textContent)
    .toBe("Estimate uses the booked total; remaining nights could not be projected.")
})
