import { describe, expect, it } from "vitest"

import { visibleApps } from "./apps"

function labels(role: string, appId: string) {
  return visibleApps([role]).find(app => app.id === appId)?.items.map(item => item.label)
}

const tills = ["My Till", "All Tills", "Sessions", "Petty Cash", "Shift Handover", "Currency Desk"]

describe("role-specific navigation", () => {
  it("shows the Night Auditor's desk and finance reads", () => {
    expect(labels("Night Auditor", "front-desk")).toEqual([
      "Today", "In House", "Reservations", "Room Board", "Billing", "Night Audit", "Reports",
    ])
    expect(labels("Night Auditor", "finance")).toEqual([
      ...tills, "Night Audit", "Owner view", "Billing", "Folio History", "Books check", "Reports",
    ])
  })

  it("keeps the Front Desk workflow and hides accounting export", () => {
    expect(labels("Front Desk", "front-desk")).toEqual([
      "Today", "{assistant}", "In House", "Reservations", "Tape Chart", "Room Board",
      "Guest History", "Billing", "Night Audit", "Calendar", "Central Reservations",
      "Room Blocks", "Group Booking", "Reports",
    ])
    expect(labels("Front Desk", "finance")).toEqual([
      ...tills, "Night Audit", "Billing", "Folio History", "Allowances to approve",
      "Receivables", "Books check", "Reports",
    ])
  })

  it("preserves the Finance menu", () => {
    expect(labels("Finance", "finance")).toEqual([
      ...tills, "Night Audit", "Owner view", "Billing", "Folio History", "Allowances to approve",
      "Receivables", "Books check", "Payables", "Cash outlook", "Profit and loss",
      "Transaction Codes", "Reason Codes", "Reports", "Accounting Export", "Settings",
    ])
  })
})
