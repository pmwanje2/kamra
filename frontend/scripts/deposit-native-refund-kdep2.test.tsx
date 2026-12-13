// @vitest-environment jsdom
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import CheckOutDialog from "../src/components/CheckOutDialog"
import CheckoutRefund, { type RefundOptions } from "../src/components/CheckoutRefund"
import { PendingRefundStatus } from "../src/components/PendingRefundStatus"
import SecurityDepositPanel, { type SecurityDepositState } from "../src/components/SecurityDepositPanel"
import checkoutRefundSource from "../src/components/CheckoutRefund.tsx?raw"
import pendingRefundSource from "../src/components/PendingRefundStatus.tsx?raw"
import { call } from "../src/lib/api"

vi.mock("../src/lib/money", async (original) => {
  const money = await original<typeof import("../src/lib/money")>()
  const locale = () => ({
    ...money.locale(),
    currency: "USD",
    decimals: 2,
    payment_modes: ["Cash", "Card", "Bank Transfer"],
    tender_modes: [
      { mode: "Cash", currencies: ["USD"] },
      { mode: "Card", currencies: ["USD"] },
      { mode: "Bank Transfer", currencies: ["USD"] },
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
  useCashierAuth: () => ({
    status: { required: false },
    ensureUnlocked: vi.fn(async () => {}),
    withPin: (fn: (pin: string) => unknown) => fn("test-pin"),
  }),
}))

const FORBIDDEN_BRAND =
  /(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])|kamrapms\.com|github\.com\/Kamra|HeyKoala/i

const BASE_DEPOSIT: SecurityDepositState = {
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
  folio_credit: 0,
  history: [{ kind: "Collected", date: "2026-12-10", amount: 100, mode: "Card" }],
  can_collect: false,
  can_waive: false,
  can_withhold: true,
  can_refund: true,
  blocks_checkout: true,
}

const NATIVE_REFUND_OPTIONS: RefundOptions = {
  kind: "deposit_refund",
  folio: "FOL-1",
  reservation: "RES-1",
  due: 100,
  available: 100,
  tenders: [{ row: "SD-ROW-1", mode: "Card", default_refund_mode: "Card", refundable: 100 }],
  enabled_modes: ["Cash", "Card", "Bank Transfer"],
  cash_modes: ["Cash"],
  cross_tender_reasons: [{ code: "CLOSED", description: "Card closed/expired" }],
  lanes: { L1: { enabled: true, limit: 75 }, L2: { enabled: true }, L3: { enabled: true } },
  cash_payout: { enabled: true },
  pending_requests: [],
}

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.resetAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  vi.unstubAllGlobals()
})

it("SecurityDepositPanel routes through request_security_deposit_refund when refund_lane is native", async () => {
  vi.mocked(call).mockResolvedValueOnce({
    payment_entry: "ACC-PAY-DEP-0001",
    workflow_state: "Draft",
    lane: "desk",
    needs_approval: true,
    cross_tender: 0,
    idempotent_replay: 0,
  })
  const onChanged = vi.fn()
  const deposit = {
    ...BASE_DEPOSIT,
    refund_lane: "native",
    refund_options: NATIVE_REFUND_OPTIONS,
    refund_policy: { limit: 75, approver_role: "Accounts Manager", within_limit: false },
  } as SecurityDepositState

  await act(async () =>
    root.render(
      <MemoryRouter>
        <SecurityDepositPanel reservation="RES-1" property="Hotel-1" deposit={deposit} canStart onChanged={onChanged} />
      </MemoryRouter>,
    ),
  )

  expect(host.textContent).toContain("Governed refund workflow")
  const openBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Request deposit refund"))
  expect(openBtn).toBeDefined()
  await act(async () => openBtn!.click())

  // Default amount must use held/available (100) even though folio_credit is 0 on bridged sites
  const amountInput = host.querySelector<HTMLInputElement>('input[type="number"]')!
  expect(amountInput.value).toBe("100")
  expect(host.textContent).not.toContain("only has")

  const submitBtn = [...host.querySelectorAll("button")].find((b) => /Request refund/.test(b.textContent ?? ""))
  expect(submitBtn).toBeDefined()
  expect(submitBtn!.disabled).toBe(false)
  await act(async () => submitBtn!.click())

  expect(call).toHaveBeenCalledWith(
    "kamra.api.request_security_deposit_refund",
    expect.objectContaining({
      reservation: "RES-1",
      amount: 100,
      destination_mode: "Card",
      reason_code: "REF-DEP",
      lane: "desk",
      idempotency_key: expect.stringMatching(/.+/),
    }),
  )
  expect(call).not.toHaveBeenCalledWith("kamra.api.refund_security_deposit", expect.anything())
  expect(onChanged).toHaveBeenCalledTimes(1)
  expect(host.querySelector('[role="status"]')?.textContent).toContain("ACC-PAY-DEP-0001")
  expect(FORBIDDEN_BRAND.test(host.textContent ?? "")).toBe(false)
})

it("SecurityDepositPanel supports treasury lane submission on native deposit refunds", async () => {
  vi.mocked(call)
    .mockResolvedValueOnce({
      payment_entry: "ACC-PAY-DEP-0002",
      workflow_state: "Draft",
      lane: "treasury",
      needs_approval: true,
      cross_tender: 0,
    })
    .mockResolvedValueOnce({ payment_entry: "ACC-PAY-DEP-0002", workflow_state: "Pending Approval" })

  const deposit = {
    ...BASE_DEPOSIT,
    refund_lane: "native",
    refund_options: NATIVE_REFUND_OPTIONS,
    refund_policy: { limit: 75, approver_role: "Accounts Manager", within_limit: false },
  } as SecurityDepositState

  await act(async () =>
    root.render(
      <MemoryRouter>
        <SecurityDepositPanel reservation="RES-1" property="Hotel-1" deposit={deposit} canStart onChanged={vi.fn()} />
      </MemoryRouter>,
    ),
  )

  const openBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Request deposit refund"))!
  await act(async () => openBtn.click())

  const treasuryRadio = [...host.querySelectorAll('button[role="radio"]')].find((b) =>
    b.textContent?.includes("Treasury / Approvals"),
  )
  expect(treasuryRadio).toBeDefined()
  await act(async () => treasuryRadio!.click())

  const sendBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Send to Approvals / Chat"))!
  await act(async () => sendBtn.click())

  expect(call).toHaveBeenCalledWith(
    "kamra.api.request_security_deposit_refund",
    expect.objectContaining({ reservation: "RES-1", lane: "treasury" }),
  )
  expect(call).toHaveBeenCalledWith("kamra.api.send_refund_for_release", { payment_entry: "ACC-PAY-DEP-0002" })
  expect(host.querySelector('[role="status"]')?.textContent).toContain("ACC-PAY-DEP-0002")
})

it("SecurityDepositPanel preserves legacy refund_security_deposit when refund_lane is legacy", async () => {
  vi.mocked(call).mockResolvedValueOnce({ status: "Refunded" })
  const deposit = {
    ...BASE_DEPOSIT,
    folio_credit: 100,
    refund_lane: "legacy",
  } as SecurityDepositState

  await act(async () =>
    root.render(
      <MemoryRouter>
        <SecurityDepositPanel reservation="RES-1" property="Hotel-1" deposit={deposit} canStart onChanged={vi.fn()} />
      </MemoryRouter>,
    ),
  )

  const openBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Refund deposit"))
  expect(openBtn).toBeDefined()
  await act(async () => openBtn!.click())

  const submitBtn = [...host.querySelectorAll("button")].find((b) => /^Refund\s/.test(b.textContent ?? ""))!
  await act(async () => submitBtn.click())

  expect(call).toHaveBeenCalledWith("kamra.api.refund_security_deposit", {
    reservation: "RES-1",
    amount: 100,
    mode: "Card",
    note: undefined,
  })
  expect(call).not.toHaveBeenCalledWith("kamra.api.request_security_deposit_refund", expect.anything())
})

it("CheckoutRefund routes kind=deposit_refund to request_security_deposit_refund with source_row", async () => {
  vi.mocked(call).mockResolvedValueOnce({ payment_entry: "ACC-PAY-DEP-0003", needs_approval: true })

  await act(async () =>
    root.render(
      <CheckoutRefund
        folio="FOL-1"
        reservation="RES-1"
        options={NATIVE_REFUND_OPTIONS}
        actions={[
          { id: "request_deposit_refund", kind: "deposit_refund", folio: "FOL-1", enabled: true },
          { id: "request_deposit_treasury_refund", kind: "deposit_refund", folio: "FOL-1", enabled: true },
        ]}
        fmt={(n) => `$${n.toFixed(2)}`}
        busy={false}
        receipt={vi.fn()}
        run={async (fn) => {
          await fn("test-pin")
        }}
      />,
    ),
  )

  expect(host.textContent).toContain("Security deposit refund due: $100.00")
  const btn = [...host.querySelectorAll("button")].find((b) => b.textContent === "Request supervisor approval")
  expect(btn).toBeDefined()
  await act(async () => btn!.click())

  expect(call).toHaveBeenCalledWith(
    "kamra.api.request_security_deposit_refund",
    expect.objectContaining({
      reservation: "RES-1",
      folio: "FOL-1",
      source_row: "SD-ROW-1",
      amount: 100,
      destination_mode: "Card",
      reason_code: "REF-DEP",
      lane: "desk",
      pin_secret: "test-pin",
      idempotency_key: expect.stringMatching(/.+/),
    }),
  )
  expect(call).not.toHaveBeenCalledWith("kamra.api.request_folio_refund", expect.anything())
})

it("SecurityDepositPanel supports multi-receipt (40 + 60 = 100) native deposit refund without pinning a single oldest row", async () => {
  vi.mocked(call)
    .mockResolvedValueOnce({
      payment_entry: "ACC-PAY-DEP-NEW",
      payment_entries: ["ACC-PAY-DEP-NEW", "ACC-PAY-DEP-OLD"],
      drafts: [
        { payment_entry: "ACC-PAY-DEP-NEW", workflow_state: "Draft", lane: "treasury", needs_approval: true },
        { payment_entry: "ACC-PAY-DEP-OLD", workflow_state: "Draft", lane: "treasury", needs_approval: true },
      ],
      workflow_state: "Draft",
      lane: "treasury",
      needs_approval: true,
      amount: 100,
    })
    .mockResolvedValueOnce({ payment_entry: "ACC-PAY-DEP-NEW", workflow_state: "Pending Approval" })
    .mockResolvedValueOnce({ payment_entry: "ACC-PAY-DEP-OLD", workflow_state: "Pending Approval" })

  const multiDeposit = {
    ...BASE_DEPOSIT,
    refund_lane: "native",
    history: [
      { kind: "Collected", date: "2026-12-10", amount: 40, mode: "Cash" },
      { kind: "Collected", date: "2026-12-11", amount: 60, mode: "Card" },
    ],
    refund_options: {
      ...NATIVE_REFUND_OPTIONS,
      due: 100,
      available: 100,
      // Newest-first (as returned by options()), and also works without pinning oldest row
      tenders: [
        { row: "SD-NEW", mode: "Card", default_refund_mode: "Card", refundable: 60 },
        { row: "SD-OLD", mode: "Cash", default_refund_mode: "Cash", refundable: 40 },
      ],
    },
    refund_policy: { limit: 75, approver_role: "Accounts Manager", within_limit: false },
  } as SecurityDepositState

  await act(async () =>
    root.render(
      <MemoryRouter>
        <SecurityDepositPanel reservation="RES-1" property="Hotel-1" deposit={multiDeposit} canStart onChanged={vi.fn()} />
      </MemoryRouter>,
    ),
  )

  const openBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Request deposit refund"))!
  await act(async () => openBtn.click())

  // Full 100 spans Card (60) + Cash (40) -> defaulting to newest receipt mode Card requires cross-tender reason for the Cash chunk
  const amountInput = host.querySelector<HTMLInputElement>('input[type="number"]')!
  expect(amountInput.value).toBe("100")
  const reasonSelect = host.querySelector<HTMLSelectElement>('select[aria-label="Cross-tender reason"]')
  expect(reasonSelect).not.toBeNull()
  await act(async () => {
    reasonSelect!.value = "CLOSED"
    reasonSelect!.dispatchEvent(new Event("change", { bubbles: true }))
  })

  const treasuryRadio = [...host.querySelectorAll('button[role="radio"]')].find((b) =>
    b.textContent?.includes("Treasury / Approvals"),
  )!
  await act(async () => treasuryRadio.click())

  const sendBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Send to Approvals / Chat"))!
  expect(sendBtn.disabled).toBe(false)
  await act(async () => sendBtn.click())

  const reqCall = vi.mocked(call).mock.calls.find(([m]) => m === "kamra.api.request_security_deposit_refund")
  expect(reqCall).toBeDefined()
  const reqArgs = reqCall![1] as Record<string, unknown>
  expect(reqArgs.amount).toBe(100)
  expect(reqArgs.destination_mode).toBe("Card")
  expect(reqArgs.reason_code).toBe("CLOSED")
  expect(reqArgs.source_row).toBeUndefined()

  // Both created treasury drafts must be submitted for release
  expect(call).toHaveBeenCalledWith("kamra.api.send_refund_for_release", { payment_entry: "ACC-PAY-DEP-NEW" })
  expect(call).toHaveBeenCalledWith("kamra.api.send_refund_for_release", { payment_entry: "ACC-PAY-DEP-OLD" })
  const statusText = host.querySelector('[role="status"]')?.textContent ?? ""
  expect(statusText).toContain("ACC-PAY-DEP-NEW")
  expect(statusText).toContain("ACC-PAY-DEP-OLD")
})

it("CheckOutDialog renders governed deposit_refund block, handles deposit_refund blocker like refund, and hides legacy local deposit form", async () => {
  const ctx = {
    reservation: { name: "RES-1", status: "Checked In" },
    currency: "USD",
    currency_symbol: "$",
    currency_decimals: 2,
    payment_modes: ["Cash", "Card"],
    till_open: true,
    till: { open: true },
    folios: [],
    groups: {},
    totals: { owed: 0, refund_due: 100 },
    billing: { rules: [] },
    sop: { steps: [], next_tip: "Request the deposit refund ($100.00) before departure." },
    collect: [],
    refunds: [{ kind: "deposit", folio: "FOL-1", amount: 100, mode: "Card", source: "security_deposit", native: true }],
    pending_bills: [],
    blockers: [{ code: "deposit_refund", step: "settle", amount: 100, message: "Request the deposit refund ($100.00) before departure." }],
    notices: [],
    companions: [],
    city_ledger: [],
    settled: false,
    actions: [{ id: "request_deposit_refund", kind: "deposit_refund", folio: "FOL-1", enabled: true }],
    refund: { "deposit:FOL-1": NATIVE_REFUND_OPTIONS },
  }
  vi.mocked(call).mockImplementation(async (m) => (m.endsWith(".checkout_context") ? ctx : { payment_entry: "PE-1", needs_approval: true }))

  await act(async () =>
    root.render(
      <MemoryRouter>
        <CheckOutDialog reservation="RES-1" onDone={vi.fn()} onClose={vi.fn()} />
      </MemoryRouter>,
    ),
  )

  const paymentTab = [...host.querySelectorAll("button")].find((b) => /Payment/.test(b.textContent ?? ""))!
  await act(async () => paymentTab.click())

  expect(host.textContent).toContain("Security deposit refund due:")
  expect(host.textContent).toContain("Request the deposit refund ($100.00) before departure.")
  // Consistent with "refund" / "owed", deposit_refund must NOT render as a red <Problems /> alert box on settle
  expect(host.querySelector('ul[role="alert"]')).toBeNull()
  // Legacy local deposit form button ("Refund $100.00") must NOT render when governed deposit block is active
  expect([...host.querySelectorAll("button")].some((b) => b.textContent === "Refund $100.00")).toBe(false)

  // Confirm step must also exclude deposit_refund from <Problems /> (consistent with refund/owed)
  const confirmTab = [...host.querySelectorAll("button")].find((b) => /Check out/.test(b.textContent ?? ""))!
  await act(async () => confirmTab.click())
  expect(host.querySelector('ul[role="alert"]')).toBeNull()
})

it("PendingRefundStatus renders distinct security deposit badge and message for kind=deposit_refund", async () => {
  await act(async () =>
    root.render(
      <PendingRefundStatus
        rows={[
          { currency: "USD", amount: 100, role: "Accounts Manager", kind: "deposit_refund", lane: "treasury" },
          { currency: "USD", amount: 25, role: "Finance", kind: "folio" },
        ]}
      />,
    ),
  )

  const statuses = [...host.querySelectorAll('[role="status"]')]
  expect(statuses).toHaveLength(2)
  expect(statuses[0].getAttribute("data-refund-kind")).toBe("deposit_refund")
  expect(statuses[0].textContent).toContain("Security deposit")
  expect(statuses[0].textContent).toContain("Security deposit refund pending: USD 100.00 (awaiting Accounts Manager)")
  expect(statuses[1].getAttribute("data-refund-kind")).toBe("folio")
  expect(statuses[1].textContent).toContain("Refund pending: USD 25.00 (awaiting Finance)")
})

it("translates all K-DEP-2 deposit refund keys across all 8 locales with zero brand leaks", () => {
  const rootDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..")
  const localeDir = path.join(rootDir, "src/i18n/locales")
  const localeFiles = fs.readdirSync(localeDir).filter((f) => f.endsWith(".json")).sort()
  expect(localeFiles).toHaveLength(8)

  const requiredKeys = new Set<string>([
    ...[...checkoutRefundSource.matchAll(/\bt\("([^"]+)"/g)].map((m) => m[1]),
    ...[...pendingRefundSource.matchAll(/\bt\("([^"]+)"/g)].map((m) => m[1]),
    "Security deposit",
    "Request deposit refund",
    "Request refund {amt}",
    "Governed refund workflow",
    "Desk payout",
    "Treasury / Approvals",
    "Treasury",
    "Refund lane",
    "Amount (available {amt})",
    "Security deposit refund due: {amount}",
    "Security deposit refund requests",
    "Security deposit refund at check-out",
    "Security deposit refund pending: {currency} {amount} (awaiting {role})",
    "Deposit refund request {pe} created — awaiting approval.",
    "Deposit refund request {pe} ready for desk payout.",
    "Deposit refund request {pe} sent for treasury release.",
    "Up to {amt} can be paid out at the desk; higher amounts or another payment method require {role} approval.",
    "Pending deposit refund requests",
  ])

  const paramsOf = (s: string) => [...new Set([...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]))].sort()

  for (const filename of localeFiles) {
    const dict = JSON.parse(fs.readFileSync(path.join(localeDir, filename), "utf8")) as Record<string, string>
    for (const key of requiredKeys) {
      const value = dict[key]
      expect(value?.trim(), `${filename}: missing translation for "${key}"`).toBeTruthy()
      expect(paramsOf(value), `${filename}: placeholder mismatch for "${key}"`).toEqual(paramsOf(key))
      expect(FORBIDDEN_BRAND.test(value), `${filename}: brand leak in "${key}"`).toBe(false)
    }
  }
})
