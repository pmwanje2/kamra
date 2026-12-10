// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import AllowanceRequests from "./AllowanceRequests"
import SupervisorSignOff from "./SupervisorSignOff"

const { callMock } = vi.hoisted(() => ({ callMock: vi.fn() }))

vi.mock("../lib/api", async (original) => {
  const actual = await original<typeof import("../lib/api")>()
  return { ...actual, call: (method: string, params?: Record<string, unknown>) => callMock(method, params) }
})

vi.mock("../lib/cashierAuth", () => ({
  useCashierAuth: () => ({ status: { required: false }, ensureUnlocked: vi.fn() }),
}))

const EXPECTED_KMR_PIN_001 =
  "KMR-PIN-001: No manager at this property has an approval PIN yet. A manager enrols one under My Approval PIN."

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.clearAllMocks()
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
