// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { expect, it, vi } from "vitest"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import FolioView from "../src/screens/FolioView"
import DepositPanel from "../src/components/DepositPanel"
import { CashierAuthProvider, useCashierAuth } from "../src/lib/cashierAuth"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Test Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Hotel Admin"] }) }))

function Till() {
  const { ensureUnlocked } = useCashierAuth()
  return <button onClick={() => { void ensureUnlocked().catch(() => {}) }}>Open till</button>
}

it("collects an account password and both PIN entries before enrolling on a till", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const dialog = HTMLDialogElement.prototype
  if (!dialog.showModal) dialog.showModal = function () { this.open = true }
  if (!dialog.close) dialog.close = function () { this.open = false }
  rpc.mockImplementation(async (method) => method === "kamra.api.cashier_pin_status"
    ? { required: true, has_pin: false, unlocked: false }
    : { ok: true })
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  const button = (label: string) => [...host.querySelectorAll("button")].find((item) => item.textContent === label)!
  const click = (label: string) => act(async () => button(label).click())

  try {
    await act(async () => root.render(<CashierAuthProvider><Till /></CashierAuthProvider>))
    await click("Open till")
    for (const digit of "4067") await click(digit)
    await click("Set PIN")
    for (const digit of "4067") await click(digit)
    const password = host.querySelector<HTMLInputElement>('input[autocomplete="current-password"]')
    expect(password?.type).toBe("password")
    expect(button("Confirm").disabled).toBe(true)
    expect(rpc.mock.calls.some(([method]) => method === "kamra.api.set_cashier_pin")).toBe(false)

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(password, "synthetic-password")
      password!.dispatchEvent(new Event("input", { bubbles: true }))
    })
    await click("Confirm")

    expect(rpc).toHaveBeenCalledWith("kamra.api.set_cashier_pin", {
      pin: "4067", current_password: "synthetic-password",
    })
    expect(rpc).toHaveBeenCalledWith("kamra.api.verify_cashier_pin", { property: "Test Hotel", pin: "4067" })
    expect(host.querySelector("dialog")).toBeNull()
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
})

it("unlocks the reservation hotel's till before recording a cross-property advance", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  let unlocked = false
  rpc.mockClear().mockImplementation(async (method, args) => {
    if (method.endsWith(".property_locale")) return { currency: "USD", currency_symbol: "$", payment_modes: ["Cash"] }
    if (method.endsWith(".cashier_pin_status")) return {
      required: args.property === "Stay Hotel", has_pin: true, unlocked,
    }
    if (method.endsWith(".verify_cashier_pin")) unlocked = args.property === "Stay Hotel"
    if (method.endsWith(".record_advance")) return { folio: "F", deposit: {} }
    return null
  })
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  const click = (label: string) => act(async () => {
    const button = [...host.querySelectorAll("button")].find(b => b.textContent === label)
    expect(button, label).toBeDefined()
    button!.click()
  })
  try {
    await act(async () => root.render(<CashierAuthProvider>
      <DepositPanel reservation="R" property="Stay Hotel" onChanged={vi.fn()}
        deposit={{ pct: 10, expected: 10, due: 10, paid: 0, can_take: true, link_url: null, link_amount: null }} />
    </CashierAuthProvider>))
    await click("Record payment")
    await click("Record $10.00")
    expect(rpc).not.toHaveBeenCalledWith("kamra.api.record_advance", expect.anything())
    expect(host.querySelector("dialog")).toBeTruthy()
    for (const digit of "4067") await click(digit)
    await click("Unlock")
    expect(rpc).toHaveBeenCalledWith("kamra.api.verify_cashier_pin", { property: "Stay Hotel", pin: "4067" })
    expect(rpc).toHaveBeenCalledWith("kamra.api.record_advance", expect.objectContaining({ reservation: "R", amount: 10 }))
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
})

async function withHistoricalFolio(run: (host: HTMLElement, click: (label: string) => Promise<void>,
  releaseStatus: () => void) => Promise<void>) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  let releaseStatus!: () => void
  const statusReady = new Promise<void>(resolve => { releaseStatus = resolve })
  let unlocked = false
  rpc.mockClear().mockImplementation(async (method, args) => {
    if (method.endsWith(".folio_invoice")) return {
      folio: { name: "BILL", property: "Stay Hotel", status: "Open", charges: [], payments: [],
        balance: 100.25, grand_total: 100.25, charges_total: 100.25, tax_total: 0, payments_total: 0 },
      property: { name: "Stay Hotel", currency: "UGX" }, currency_decimals: 2, stay: {}, gst_summary: [],
    }
    if (method.endsWith(".property_locale")) return { currency: "UGX", decimals: 0,
      currency_decimals: { UGX: 0, USD: 3 }, payment_modes: ["Cash"],
      tender_modes: [{ mode: "Cash", currencies: ["UGX", "USD"] }] }
    if (method.endsWith(".list_exchange_rates")) return { tender_rates: [{ currency: "USD", rate: 10, currency_decimals: 2, rate_date: "2026-01-01" }] }
    if (method.endsWith(".cashier_pin_status")) {
      if (args.property === "Stay Hotel") {
        await statusReady
        return { required: true, unlocked, has_pin: true }
      }
      return { required: false, unlocked: true }
    }
    if (method.endsWith(".verify_cashier_pin")) unlocked = args.property === "Stay Hotel"
    return []
  })
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  const click = async (label: string) => {
    const button = [...host.querySelectorAll("button")].find(b => b.textContent === label)
    expect(button, label).toBeDefined()
    await act(async () => button!.click())
  }
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/billing/BILL"]}>
      <CashierAuthProvider><Routes><Route path="/billing/:name" element={<FolioView />} /></Routes></CashierAuthProvider>
    </MemoryRouter>))
    await run(host, click, releaseStatus)
  } finally {
    await act(async () => { releaseStatus(); root.unmount() })
    host.remove()
    vi.unstubAllGlobals()
  }
}

it("waits for the folio hotel's PIN policy and unlock before recording payment", async () => {
  const dialog = HTMLDialogElement.prototype
  if (!dialog.showModal) dialog.showModal = function () { this.open = true }
  if (!dialog.close) dialog.close = function () { this.open = false }
  await withHistoricalFolio(async (host, click, releaseStatus) => {
    await click("Record")
    expect(rpc).not.toHaveBeenCalledWith("kamra.api.add_folio_payment", expect.anything())
    await act(async () => releaseStatus())
    expect(host.querySelector("dialog[open]")).toBeTruthy()
    for (const digit of "4067") await click(digit)
    const unlock = [...host.querySelectorAll("dialog button")].find(button => button.textContent === "Unlock")!
    await act(async () => unlock.click())
    expect(rpc).toHaveBeenCalledWith("kamra.api.verify_cashier_pin", { property: "Stay Hotel", pin: "4067" })
    expect(rpc).toHaveBeenCalledWith("kamra.api.add_folio_payment", expect.objectContaining({ folio: "BILL" }))
  })
})

it("uses folio settlement and scoped FX precision for payment fills and input steps", async () => {
  await withHistoricalFolio(async (host, click) => {
    const input = host.querySelector<HTMLInputElement>('[aria-label="Amount collected"]')!
    expect.soft([input.value, input.step]).toEqual(["100.25", "0.01"])
    await click("Full amount")
    expect.soft(input.value).toBe("100.25")
    await click("USD")
    expect.soft([input.value, input.step]).toEqual(["10.03", "0.01"])
    expect(rpc).toHaveBeenCalledWith("kamra.ledger.payment_rate", {
      property: "Stay Hotel", currency: "USD", amount: 10.03, folio: "BILL",
    })
    await click("UGX")
    expect([input.value, input.step]).toEqual(["100.25", "0.01"])
  })
})
