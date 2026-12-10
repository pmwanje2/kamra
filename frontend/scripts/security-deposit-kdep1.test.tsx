// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import { call, serverError } from "../src/lib/api"

vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  const locale = () => ({
    ...money.locale(),
    currency: "USD",
    decimals: 2,
    payment_modes: ["Cash", "Card"],
    tender_modes: [
      { mode: "Cash", currencies: ["USD"] },
      { mode: "Card", currencies: ["USD"] },
    ],
  })
  return { ...money, locale, useLocale: locale }
})
vi.mock("../src/lib/api", async (original) => ({
  ...(await original<typeof import("../src/lib/api")>()),
  call: vi.fn(),
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Front Desk"] }) }))
vi.mock("../src/lib/cashierAuth", () => ({
  useCashierAuth: () => ({ status: { required: false }, ensureUnlocked: vi.fn(async () => {}) }),
}))

const KMR_DEP_001 =
  "KMR-DEP-001: On this hotel a deposit refund is a refund request. Use Deposit → Request refund; a second person approves it. Nothing was paid out."

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
})

it("renders KMR-DEP-001 refusal text cleanly from a Frappe 417 ValidationError response", async () => {
  const body = JSON.stringify({
    exc_type: "ValidationError",
    _server_messages: JSON.stringify([
      JSON.stringify({
        message: KMR_DEP_001,
        title: "Message",
        indicator: "red",
        raise_exception: 1,
      }),
    ]),
  })
  const err = Object.assign(new Error(), { status: 417, body })
  err.message = serverError(err)
  expect(err.message).toBe(KMR_DEP_001)

  vi.mocked(call).mockRejectedValueOnce(err)
  const onChanged = vi.fn()
  const deposit: SecurityDepositState = {
    name: "DEP-1",
    status: "Held",
    policy_amount: 100,
    required: 100,
    collected: 100,
    withheld: 0,
    refunded: 0,
    held: 100,
    due: 0,
    reason: null,
    folio: "FOL-1",
    folio_credit: 100,
    history: [{ kind: "Collected", date: "2026-12-10", amount: 100, mode: "Cash" }],
    can_collect: false,
    can_waive: false,
    can_withhold: true,
    can_refund: true,
    blocks_checkout: true,
  }

  await act(async () =>
    root.render(
      <MemoryRouter>
        <SecurityDepositPanel reservation="RES-1" property="Hotel-1" deposit={deposit} canStart onChanged={onChanged} />
      </MemoryRouter>,
    ),
  )

  const openRefund = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Refund deposit"))
  expect(openRefund).toBeDefined()
  await act(async () => openRefund!.click())

  const submitRefund = [...host.querySelectorAll("button")].find((b) => /^Refund\s/.test(b.textContent ?? ""))
  expect(submitRefund).toBeDefined()
  await act(async () => submitRefund!.click())

  expect(call).toHaveBeenCalledWith("kamra.api.refund_security_deposit", {
    reservation: "RES-1",
    amount: 100,
    mode: "Cash",
    note: undefined,
  })
  expect(onChanged).not.toHaveBeenCalled()
  expect(host.textContent).toContain(KMR_DEP_001)
  expect(host.textContent).not.toContain("417")
  expect(host.textContent).not.toContain("Traceback")
})
