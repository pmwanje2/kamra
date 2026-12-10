// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import SupervisorSignOff from "./SupervisorSignOff"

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
    const extra = {
      onBlockedChange: (next: boolean) => {
        setBlocked(next)
        onBlockedChange(next)
      },
    }
    return (
      <div>
        <SupervisorSignOff
          supervisors={[]}
          supervisor={supervisor}
          pin={pin}
          onSupervisor={setSupervisor}
          onPin={setPin}
          {...(extra as Record<string, unknown>)}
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
    const extra = { onBlockedChange }
    return (
      <SupervisorSignOff
        supervisors={[{ user: "gm@tankhill.local", full_name: "General Manager" }]}
        supervisor={supervisor}
        pin={pin}
        onSupervisor={setSupervisor}
        onPin={setPin}
        {...(extra as Record<string, unknown>)}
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
