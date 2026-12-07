// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { expect, it, vi } from "vitest"
import DepositPanel from "../src/components/DepositPanel"
import { CashierAuthProvider, useCashierAuth } from "../src/lib/cashierAuth"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Test Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed" }) }))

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
