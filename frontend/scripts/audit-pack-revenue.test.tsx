import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { REPORTS } from "../src/screens/AuditPack"

describe("saved audit pack reports", () => {
  it("renders a revenue centre with the saved property figures", () => {
    const sheet = REPORTS.find(r => r.key === "revenue_centres")
    expect(sheet).toBeDefined()
    const Body = sheet!.Body
    expect(renderToStaticMarkup(<Body p={{revenue_centres: {day: {
      outlets: [{outlet: "S", name: "Wellness", other: 80, total: 80}],
    }}}} />)).toContain("Wellness")
  })
  it("can open each sheet of a historical pack", () => {
    for (const {Body} of REPORTS) {
      expect(() => renderToStaticMarkup(<Body p={{business_date: "2026-01-01"}} />)).not.toThrow()
    }
  })
})
