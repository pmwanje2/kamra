// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import AllowanceRequests from "./AllowanceRequests"
import SupervisorSignOff from "./SupervisorSignOff"

const { callMock, cashier } = vi.hoisted(() => ({
  callMock: vi.fn(),
  cashier: { required: false, ensureUnlocked: vi.fn() },
}))

vi.mock("../lib/api", async (original) => {
  const actual = await original<typeof import("../lib/api")>()
  return { ...actual, call: (method: string, params?: Record<string, unknown>) => callMock(method, params) }
})

vi.mock("../lib/cashierAuth", () => ({
  useCashierAuth: () => ({ status: { required: cashier.required }, ensureUnlocked: cashier.ensureUnlocked }),
}))

const EXPECTED_KMR_PIN_001 =
  "KMR-PIN-001: No manager at this property has an approval PIN yet. A manager enrols one under My Approval PIN."

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.clearAllMocks()
  cashier.required = false
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

it("P2-01 UI: empty supervisors list renders KMR-PIN-001 guidance, reports blocked state, and disables Confirm", async () => {
  const onBlockedChange = vi.fn()

  function ParentDialog() {
    const [supervisor, setSupervisor] = useState("stale.mgr@tankhill.local")
    const [pin, setPin] = useState("1234")
    const [blocked, setBlocked] = useState(false)
    return (
      <div>
        <SupervisorSignOff
          supervisors={[]}
          supervisor={supervisor}
          pin={pin}
          onSupervisor={setSupervisor}
          onPin={setPin}
          onBlockedChange={(next) => {
            setBlocked(next)
            onBlockedChange(next)
          }}
        />
        <button type="button" disabled={blocked || !supervisor || !pin.trim()}>
          Confirm
        </button>
      </div>
    )
  }

  await act(async () => root.render(<ParentDialog />))

  expect(host.textContent).toContain("KMR-PIN-001")
  expect(host.textContent).toContain(EXPECTED_KMR_PIN_001)
  expect(host.querySelector("select")).toBeNull()
  expect(host.querySelector('input[type="password"]')).toBeNull()
  expect(host.querySelector('[data-blocked="true"]')).not.toBeNull()
  expect(onBlockedChange).toHaveBeenCalledWith(true)

  const confirm = host.querySelector("button") as HTMLButtonElement
  expect(confirm.disabled).toBe(true)
})

it("P2-01 UI: non-empty supervisors list renders approver controls and reports unblocked state", async () => {
  const onBlockedChange = vi.fn()

  function ParentDialog() {
    const [supervisor, setSupervisor] = useState("")
    const [pin, setPin] = useState("")
    return (
      <SupervisorSignOff
        supervisors={[{ user: "gm@tankhill.local", full_name: "General Manager" }]}
        supervisor={supervisor}
        pin={pin}
        onSupervisor={setSupervisor}
        onPin={setPin}
        onBlockedChange={onBlockedChange}
      />
    )
  }

  await act(async () => root.render(<ParentDialog />))

  expect(host.textContent).not.toContain("KMR-PIN-001")
  expect(host.querySelector("select")).not.toBeNull()
  expect(host.querySelector('input[type="password"]')).not.toBeNull()
  expect(host.querySelector('[data-blocked="true"]')).toBeNull()
  expect(onBlockedChange).toHaveBeenCalledWith(false)
})

it("P3-5: AllowanceRequests renders KMR-PIN-001 guidance when no approver has an approval PIN", async () => {
  callMock.mockImplementation(async (method: string) => {
    if (method === "kamra.api.allowance_requests") {
      return {
        can_decide: false,
        requests: [
          {
            name: "ALW-0001",
            serial: null,
            folio: "FOL-0001",
            amount: 50000,
            reason: "Noise complaint",
            status: "Pending",
            requested_by: "desk@tankhill.local",
            requested_on: "2026-12-10 10:00:00",
            channel: "Desk",
            decided_by: null,
            decided_on: null,
            decision_note: null,
            guest_name: "Guest",
            room: "101",
            folio_status: "Open",
            bill_to_name: null,
          },
        ],
      }
    }
    if (method === "kamra.api.allowance_approvers") return []
    return {}
  })

  await act(async () =>
    root.render(
      <MemoryRouter>
        <AllowanceRequests property="Tankhill Inn" folio="FOL-0001" />
      </MemoryRouter>,
    ),
  )
  await vi.waitFor(() => expect(host.textContent).toContain("Manager approves now"))

  const btn = Array.from(host.querySelectorAll("button")).find((b) =>
    b.textContent?.includes("Manager approves now"),
  ) as HTMLButtonElement
  await act(async () => btn.click())
  await vi.waitFor(() => expect(host.textContent).toContain("KMR-PIN-001"))

  expect(host.textContent).toContain(EXPECTED_KMR_PIN_001)
  const approveBtn = Array.from(host.querySelectorAll("button")).find(
    (b) => b.textContent?.trim() === "Approve",
  ) as HTMLButtonElement
  expect(approveBtn.disabled).toBe(true)
})

const pending = (values: Record<string, unknown> = {}) => ({
  name: "ALW-0001", serial: null, folio: "FOL-0001", amount: 50000, reason: "Noise complaint", status: "Pending",
  requested_by: "desk@tankhill.local", requested_on: "2026-12-10 10:00:00", channel: "Desk", decided_by: null,
  decided_on: null, decision_note: null, guest_name: "Guest", room: "101", folio_status: "Open", bill_to_name: null,
  ...values,
})
const NO_PIN = { has_workflow: false, pin_required: false, pin_reason: "policy_off", self_requested: false, can_decide_row: true }
const SELF_NOTE = "You requested this allowance; another manager must approve it."
const CAP_NOTE = "Above the no-PIN limit — enter your PIN to approve."

const GM = { user: "gm@tankhill.local", full_name: "General Manager" }
const FINANCE = { user: "finance@tankhill.local", full_name: "Finance Lead" }

async function renderRequests(requests: unknown[], canDecide = true, approvers = [GM]) {
  callMock.mockImplementation(async (method: string) => {
    if (method === "kamra.api.allowance_requests") return { can_decide: canDecide, requests }
    if (method === "kamra.api.allowance_approvers") return approvers
    return { ok: true }
  })
  await act(async () => root.render(
    <MemoryRouter><AllowanceRequests property="Tankhill Inn" folio="FOL-0001" /></MemoryRouter>,
  ))
  await vi.waitFor(() => expect(host.textContent).toContain("Asked by"))
}
/** The request's own box, found by its reason. */
const box = (reason: string) => {
  const found = [...host.querySelectorAll<HTMLElement>("div.rounded-lg")].find((node) => node.textContent?.includes(reason))
  if (!found) throw new Error(`No request for ${reason}`)
  return found
}
const button = (scope: ParentNode, label: string) =>
  [...scope.querySelectorAll("button")].find((node) => node.textContent?.trim() === label)
const pinInput = (scope: ParentNode) => scope.querySelector<HTMLInputElement>('input[type="password"]')
async function type(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
  await act(async () => {
    setter.call(input, value)
    input.dispatchEvent(new Event("input", { bubbles: true }))
  })
}
const decisions = () => callMock.mock.calls.filter(([method]) => method === "kamra.api.decide_allowance").map(([, params]) => params)

it("approves in one click without a PIN field, and sends no PIN, when none is required", async () => {
  await renderRequests([pending(NO_PIN)])
  expect(pinInput(host)).toBeNull()
  expect(button(host, "Approve")!.disabled).toBe(false)
  await act(async () => button(host, "Approve")!.click())
  expect(decisions()).toStrictEqual([{ allowance_request: "ALW-0001", approve: 1 }])
  expect(cashier.ensureUnlocked).not.toHaveBeenCalled()
})

it("keeps a settled bill's request from being approved without a PIN", async () => {
  await renderRequests([pending({ ...NO_PIN, folio_status: "Closed" })])
  expect(pinInput(host)).toBeNull()
  expect(button(host, "Approve")!.disabled).toBe(true)
  expect(button(host, "Reject")!.disabled).toBe(false)
})

it("keeps each request's PIN to itself and explains a PIN asked above the limit", async () => {
  await renderRequests([
    pending({ ...NO_PIN, name: "ALW-A", reason: "Large credit", pin_required: true, pin_reason: "doa_cap" }),
    pending({ ...NO_PIN, name: "ALW-B", reason: "Policy credit", pin_required: true, pin_reason: "policy_on" }),
  ])
  expect(box("Large credit").textContent).toContain(CAP_NOTE)
  expect(box("Policy credit").textContent).not.toContain(CAP_NOTE)
  await type(pinInput(box("Large credit"))!, "2468")
  expect(pinInput(box("Policy credit"))!.value).toBe("")
  expect(button(box("Policy credit"), "Approve")!.disabled).toBe(true)
  await act(async () => button(box("Large credit"), "Approve")!.click())
  expect(decisions()).toStrictEqual([{ allowance_request: "ALW-A", approve: 1, pin: "2468" }])
})

it("asks for the PIN when the server does not say whether one is needed", async () => {
  await renderRequests([pending()])
  expect(pinInput(host)).not.toBeNull()
  expect(button(host, "Approve")!.disabled).toBe(true)
  expect(host.textContent).not.toContain(SELF_NOTE)
})

it("stops the maker deciding their own request but lets a second manager approve at the desk", async () => {
  await renderRequests([pending({ ...NO_PIN, self_requested: true, can_decide_row: false })])
  expect(host.textContent).toContain(SELF_NOTE)
  expect(button(host, "Approve")).toBeUndefined()
  expect(button(host, "Reject")).toBeUndefined()

  await act(async () => button(host, "Manager approves now")!.click())
  await vi.waitFor(() => expect(host.querySelector("select")!.value).toBe("gm@tankhill.local"))
  await type(pinInput(host)!, "1357")
  await act(async () => button(host, "Approve")!.click())
  expect(decisions()).toStrictEqual([
    { allowance_request: "ALW-0001", approve: 1, supervisor: "gm@tankhill.local", supervisor_pin: "1357" },
  ])
})

const offered = (scope: ParentNode) =>
  [...scope.querySelectorAll<HTMLOptionElement>("select option")].map((node) => node.value).filter(Boolean)
async function openPicker(scope: () => HTMLElement) {
  await act(async () => button(scope(), "Manager approves now")!.click())
  await vi.waitFor(() => expect(scope().querySelector("select")!.textContent).not.toContain("Loading"))
}

it("never offers the maker as the manager who approves, by requester or owner in any case", async () => {
  await renderRequests([
    pending({ reason: "Credit from GM", requested_by: "GM@Tankhill.local", can_decide_row: false }),
    pending({ name: "ALW-0002", reason: "Credit owned by GM", owner: "Gm@TANKHILL.local", can_decide_row: false }),
    pending({ name: "ALW-0003", reason: "Credit from desk", owner: "desk@tankhill.local", can_decide_row: false }),
  ], false, [FINANCE, GM])
  for (const [reason, managers] of [
    ["Credit from GM", [FINANCE.user]], ["Credit owned by GM", [FINANCE.user]], ["Credit from desk", [FINANCE.user, GM.user]],
  ] as const) {
    await openPicker(() => box(reason))
    expect(offered(box(reason)), reason).toEqual(managers)
    // the only manager left is picked for the desk; a choice is left to them
    expect(box(reason).querySelector("select")!.value, reason).toBe(managers.length === 1 ? managers[0] : "")
  }
})

it("does not carry a manager or PIN from one request to the next", async () => {
  await renderRequests([
    pending({ reason: "Asked by desk", can_decide_row: false }),
    pending({ name: "ALW-0002", reason: "Asked by GM", requested_by: GM.user, can_decide_row: false }),
  ], false, [FINANCE, GM])
  await openPicker(() => box("Asked by desk"))
  const select = box("Asked by desk").querySelector("select")!
  await act(async () => {
    select.value = GM.user
    select.dispatchEvent(new Event("change", { bubbles: true }))
  })
  await type(pinInput(box("Asked by desk"))!, "1357")

  await openPicker(() => box("Asked by GM"))
  expect(pinInput(box("Asked by GM"))!.value).toBe("")
  expect(button(box("Asked by GM"), "Approve")!.disabled).toBe(true)
  await type(pinInput(box("Asked by GM"))!, "8642")
  await act(async () => button(box("Asked by GM"), "Approve")!.click())
  expect(decisions()).toStrictEqual([
    { allowance_request: "ALW-0002", approve: 1, supervisor: FINANCE.user, supervisor_pin: "8642" },
  ])
})

it("says no manager can approve when the maker is the only one with a PIN", async () => {
  await renderRequests([pending({ requested_by: "GM@tankhill.local", can_decide_row: false })], false, [GM])
  await openPicker(() => box("Noise complaint"))
  expect(offered(host)).toEqual([])
  expect(host.querySelector('[role="alert"]')?.textContent).toContain(EXPECTED_KMR_PIN_001)
  await type(pinInput(host)!, "1357")
  expect(button(host, "Approve")!.disabled).toBe(true)
})

it("unlocks the till for a rejection only where no approval workflow decides it", async () => {
  cashier.required = true
  for (const [hasWorkflow, unlocks] of [[true, 0], [false, 1]] as const) {
    callMock.mockReset()
    cashier.ensureUnlocked.mockClear()
    await renderRequests([pending({ ...NO_PIN, has_workflow: hasWorkflow })])
    await act(async () => button(host, "Reject")!.click())
    await type(host.querySelector<HTMLInputElement>("input:not([type='password'])")!, " Not justified ")
    await act(async () => [...host.querySelectorAll("button")].filter((node) => node.textContent?.trim() === "Reject").at(-1)!.click())
    expect(decisions()).toStrictEqual([{ allowance_request: "ALW-0001", approve: 0, note: "Not justified" }])
    expect(cashier.ensureUnlocked).toHaveBeenCalledTimes(unlocks)
    await act(async () => root.unmount())
    root = createRoot(host)
  }
})
