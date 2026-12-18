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
import { sheetPrintWidth } from "../../components/audit-pack/StructuredPack"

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

  it("treats all 4 structured audit sheets including Manager's Report as wide (landscape)", () => {
    expect(sheetPrintWidth["Night Audit"]).toBe("wide")
    expect(sheetPrintWidth["POS & Outlets"]).toBe("wide")
    expect(sheetPrintWidth["Manager's Report"]).toBe("wide")
    expect(sheetPrintWidth["Reconciliation Proof"]).toBe("wide")
  })

  it("defaults AuditPack orientation to Landscape and wires Download PDF to server endpoint with active orientation", async () => {
    localStorage.clear()
    auditPackMock.mockResolvedValue({
      audit: "AUDIT-2026-12-17-THI",
      has_pack: true,
      can_rebuild: false,
      default_print_orientation: "landscape",
      run: { status: "Completed" },
      pack: {
        version: 3,
        figures_hidden: false,
        property: "Tankhill Inn By SEB",
        property_name: "Tankhill Inn By SEB",
        business_date: "2026-12-17",
        currency: "UGX",
        currency_symbol: "UGX ",
        reports: [{ key: "cashier_summary" }],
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
        root.render(<AuditPackView audit="AUDIT-2026-12-17-THI" embedded />)
      })
      await act(async () => {
        await Promise.resolve()
      })

      // Default orientation is Landscape when no localStorage override exists
      const radios = [...host.querySelectorAll<HTMLButtonElement>('[role="radio"]')]
      expect(radios.map((r) => r.getAttribute("aria-checked"))).toEqual(["false", "true", "false"])

      // Download PDF is a direct anchor/download link to server endpoint (NOT window.print)
      const pdfLink = host.querySelector<HTMLAnchorElement>('a[href*="download_audit_pack_pdf"]')
      expect(pdfLink).not.toBeNull()
      expect(pdfLink!.getAttribute("href")).toContain("audit=AUDIT-2026-12-17-THI")
      expect(pdfLink!.getAttribute("href")).toContain("orientation=landscape")

      // Switching orientation to Portrait updates Download PDF link orientation
      await act(async () => {
        radios[2].click()
      })
      const updatedLink = host.querySelector<HTMLAnchorElement>('a[href*="download_audit_pack_pdf"]')
      expect(updatedLink!.getAttribute("href")).toContain("orientation=portrait")
      expect(printWithOrientationSpy).not.toHaveBeenCalled()
    } finally {
      localStorage.clear()
      await act(async () => root.unmount())
    }
  })

  it("applies compact density attribute for 9-13 column tables so wide audit tables auto-fit in print", async () => {
    auditPackMock.mockResolvedValue({
      audit: "AUDIT-2026-12-17-THI",
      has_pack: true,
      can_rebuild: false,
      run: { status: "Completed" },
      pack: {
        version: 1,
        figures_hidden: false,
        property: "Prop A",
        business_date: "2026-12-17",
        currency: "UGX",
        currency_symbol: "UGX ",
        reports: [{ key: "cashier_summary" }],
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
        root.render(<AuditPackView audit="AUDIT-2026-12-17-THI" embedded />)
      })
      await act(async () => {
        await Promise.resolve()
      })
      const table = host.querySelector("table")
      expect(table).not.toBeNull()
      expect(table!.getAttribute("data-density")).toBe("compact")
    } finally {
      await act(async () => root.unmount())
    }
  })
})
