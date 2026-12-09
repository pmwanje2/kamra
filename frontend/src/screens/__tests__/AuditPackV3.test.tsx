// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import { REPORTS, StructuredPack } from "../AuditPack"
import fixture from "../../test/fixtures/periodPayload.v1.json"

const date = "2026-12-08"
const charges = [date, "2026-12-09", "2026-12-10"].map(stay_date => ({ stay_date, room: "106" }))
const bridge = ["Deferral movement", "Opening balances (TC 8900)", "Prior-system advances"]
const pack = {
  version: 3, currency: "USD", business_date: date, revision: 2, rebuilt_at: date,
  rebuilt_by: "Night auditor", rebuild_reason: "Late posting", previous_revision_url: "/private/files/original.json",
  period_payload: { ...fixture, currency: "USD", id: "day" },
  room_charges: charges, billed_ahead_charges: charges.slice(1),
  departmental_reconciliation: { bridge_rows: bridge.map((name, i) => ({ name, amount: i + 1 })),
    variance: 0, status: "Balanced" },
  high_balance: {items: []}, credit_limit: {items: []}, overdue_ar: {items: []},
  city_ledger: {accounts: []}, no_show_credits: [], out_of_service_rooms: [],
}
function structured(version = 3, changes: Record<string, unknown> = {}) {
  return renderToStaticMarkup(<StructuredPack p={{...pack, version, ...changes}} printedBy="Auditor" printedAt={new Date("2026-12-08T23:00:00Z")} />)
}
function report(key: string, version: number) {
  const Body = REPORTS.find(r => r.key === key)!.Body
  return renderToStaticMarkup(<Body p={{...pack, version}} />)
}

describe("saved Night Audit Pack versions", () => {
  it.each([1, 2])("preserves historical room charges for version %s", async version => {
    const html = version === 1 ? report("occupancy", version) : structured(version)
    expect(html).toContain(version === 1 ? "Room charges detail" : "Room charges")
    // Complete fixture markup captured from K-U0 at fc3717e0, with a fixed print timestamp.
    const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>("node:crypto")
    const digest = await webcrypto.subtle.digest("SHA-256", new TextEncoder().encode(html))
    const hex = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("")
    expect(hex).toBe(version === 1
      ? "70efa97afdf62791393c552734a3a802b808904e4080de8e10d6b08df59a1331"
      : "5c5fe4dc5bd20e033e3a18115e60b73b977dad1870b266c196571a2646dd1dab")
    expect(html).not.toMatch(/Rooms served|Billed ahead today|As at original close|Late posting/)
  })
  it("identifies the archived predecessor and all six carried sections", () => {
    const doc = new DOMParser().parseFromString(structured(), "text/html")
    expect(doc.body.textContent).toContain("Revision 2 · rebuilt 2026-12-08 by Night auditor · Late posting")
    expect(doc.querySelector('a[href="/private/files/original.json"]')).toBeTruthy()
    expect(doc.body.textContent?.match(/As at original close/g)).toHaveLength(6)
  })
  it.each(["structured", "occupancy"])("separates service nights in %s", key => {
    const doc = new DOMParser().parseFromString(key === "structured" ? structured() : report(key, 3), "text/html")
    for (const [label, expected] of [["Rooms served", 1], ["Billed ahead today", 2]] as const) {
      const title = [...doc.querySelectorAll("h4")].find(el => el.textContent === label)
      expect(title?.nextElementSibling?.querySelectorAll("tbody tr")).toHaveLength(expected)
    }
  })
  it("renders the saved rooms revenue bridge and Grill revenue centre", () => {
    expect(structured()).toContain("Revenue bridge")
    for (const html of [structured(), report("revenue_centres", 3)]) {
      for (const value of ["Main Grill", "842,160", "151,590", "993,750"]) expect(html).toContain(value)
    }
  })
  it("prints the saved tender detail and a dash for a zero-cover outlet", () => {
    const row = {...fixture.outlets[0], covers: 0, average_check: 999, unreconciled_balance: 25}
    const doc = new DOMParser().parseFromString(structured(3, {
      period_payload: {...fixture, outlets: [row]},
    }), "text/html")
    const tables = [...doc.querySelectorAll("table")]
    const table = tables.find(el => el.textContent?.includes("Average check"))
    const headings = [...table!.querySelectorAll("th")].map(el => el.textContent)
    const cells = table!.querySelectorAll("td")
    expect(cells[headings.indexOf("Average check")].textContent).toBe("—")
    expect(cells[headings.indexOf("Unreconciled Balance")].textContent).toBe("25.00")
    expect(doc.body.textContent).toContain("Cash677,750.00")
  })
  it("marks a superseding pack even without a revision number and leaves first closes unmarked", () => {
    const changes = {revision: 1, rebuild_reason: null}
    expect(structured(3, changes)).not.toContain("As at original close")
    expect(structured(4, {...changes, supersedes_sha256: "previous-digest"})).toContain("As at original close")
  })
  it("renders signed settlement bridge rows alongside the balanced result", () => {
    for (const html of [structured(), report("trial_balance", 3)]) {
      for (const name of bridge) expect(html).toContain(name)
      expect(html).toContain("Balanced")
      expect(html).toContain("0.00")
    }
  })
})
