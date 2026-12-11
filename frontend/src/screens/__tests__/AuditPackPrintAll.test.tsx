// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const printWithOrientationSpy = vi.fn()
const auditPackMock = vi.fn()

vi.mock("../../lib/eod", async () => {
  const actual = await vi.importActual<typeof import("../../lib/eod")>("../../lib/eod")
  return {
    ...actual,
    auditPack: (...args: unknown[]) => auditPackMock(...args),
  }
})

vi.mock("../../lib/print", async () => {
  const actual = await vi.importActual<typeof import("../../lib/print")>("../../lib/print")
  return {
    ...actual,
    printWithOrientation: (...args: unknown[]) => printWithOrientationSpy(...args),
  }
})

vi.mock("../../lib/auth", () => ({
  useAuth: () => ({ user: "Auditor" }),
}))

import { AuditPackView } from "../AuditPack"

describe("AuditPack Print all width measurement on v1 packs (P3-5)", () => {
  let host: HTMLDivElement

  beforeEach(() => {
    ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
    host = document.createElement("div")
    document.body.appendChild(host)
    printWithOrientationSpy.mockReset()
    auditPackMock.mockReset()
  })

  afterEach(() => {
    host.remove()
  })

  it("measures all reports after flushing setAll(true) so Print all passes width='wide' from a narrow tab", async () => {
    auditPackMock.mockResolvedValue({
      audit: "AUDIT-2026-12-10-PROP",
      has_pack: true,
      can_rebuild: false,
      run: { status: "Completed" },
      pack: {
        version: 1,
        figures_hidden: false,
        property: "Prop A",
        business_date: "2026-12-10",
        currency: "UGX",
        currency_symbol: "UGX",
        reports: [{ key: "no_shows" }, { key: "cashier_summary" }],
        no_shows: [
          { reservation: "RES-1", guest_name: "Alice", room_type: "Std", check_in_date: "2026-12-10", deposit: 0 },
        ],
        cashier_sessions: [
          {
            cashier_id: "Nampomba",
            outlet: "Front desk",
            status: "Closed",
            opening_float: 0,
            cash: 100000,
            card: 0,
            paid_outs: 0,
            expected_cash: 100000,
            counted_cash: 100000,
            variance: 0,
          },
        ],
      },
    })

    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(<AuditPackView audit="AUDIT-2026-12-10-PROP" embedded />)
      })
      await act(async () => {
        await Promise.resolve()
      })

      // Switch to narrow tab (no_shows: 5 cols) first
      const noShowsBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("No-shows and cancellations"),
      )
      expect(noShowsBtn).toBeTruthy()
      await act(async () => {
        noShowsBtn!.click()
      })

      // Clicking Print all from the narrow tab must flush all reports (including 11-col
      // cashier_summary) before measureWidth runs, yielding width="wide".
      const printAllBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Print all"),
      )
      expect(printAllBtn).toBeTruthy()
      await act(async () => {
        printAllBtn!.click()
      })

      expect(printWithOrientationSpy).toHaveBeenCalledWith(
        expect.objectContaining({ reportKey: "audit-pack", width: "wide" }),
      )
    } finally {
      await act(async () => root.unmount())
    }
  })
})
