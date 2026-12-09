import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it } from "vitest"
import { JSDOM } from "jsdom"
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
function structured(version = 3) {
  return renderToStaticMarkup(<StructuredPack p={{...pack, version}} printedBy="Auditor" />)
}
function report(key: string, version: number) {
  const Body = REPORTS.find(r => r.key === key)!.Body
  return renderToStaticMarkup(<Body p={{...pack, version}} />)
}

describe("saved Night Audit Pack versions", () => {
  it.each([1, 2])("preserves historical room charges for version %s", version => {
    const html = version === 1 ? report("occupancy", version) : structured(version)
    expect(html).toContain(version === 1 ? "Room charges detail" : "Room charges")
    expect(html.match(/>106</g)?.length).toBeGreaterThanOrEqual(3)
    expect(html).not.toMatch(/Rooms served|Billed ahead today|As at original close|Late posting/)
  })
  it("identifies the archived predecessor and all six carried sections", () => {
    const doc = new JSDOM(structured()).window.document
    expect(doc.body.textContent).toContain("Revision 2 · rebuilt 2026-12-08 by Night auditor · Late posting")
    expect(doc.querySelector('a[href="/private/files/original.json"]')).toBeTruthy()
    expect(doc.body.textContent?.match(/As at original close/g)).toHaveLength(6)
  })
  it.each(["structured", "occupancy"])("separates service nights in %s", key => {
    const doc = new JSDOM(key === "structured" ? structured() : report(key, 3)).window.document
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
  it("renders signed settlement bridge rows alongside the balanced result", () => {
    for (const html of [structured(), report("trial_balance", 3)]) {
      for (const name of bridge) expect(html).toContain(name)
      expect(html).toContain("Balanced")
      expect(html).toContain("0.00")
    }
  })
})
