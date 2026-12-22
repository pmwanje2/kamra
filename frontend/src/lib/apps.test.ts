// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from "vitest"

import { appForPath, APPS, visibleApps } from "./apps"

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

// lib/apps reads the brand at call time: these set it after the module loaded.
describe("ERP back office link", () => {
  const DESK = import.meta.env.PROD ? "" : "http://localhost:8000"
  const items = (...roles: string[]) => visibleApps(roles).flatMap(app => app.items)
  const erpLinks = (...roles: string[]) => items(...roles)
    .filter(item => item.href?.startsWith(`${DESK}/desk`) || item.href?.includes("/app/"))
    .map(({ href, label }) => ({ href, label }))
  const setBrand = (white_label: boolean) => {
    window.kamra_brand = { product: "Maximus Hotel", assistant: "Eve", white_label }
  }

  beforeEach(() => setBrand(true))
  afterEach(() => { delete window.kamra_brand })

  const backOfficeRoles = [
    "Hotel Admin", "Hotel Manager", "Accounts Manager", "Stock Manager", "System Manager", "Administrator",
  ]

  it.each(backOfficeRoles)("gives %s one neutral link to the ERP home on a white-label site", role => {
    expect(erpLinks(role)).toEqual([{ href: `${DESK}/desk`, label: "Back Office" }])
    const words = visibleApps([role]).flatMap(app =>
      [app.name, app.description, ...app.items.flatMap(item => [item.label, ...(item.keywords ?? [])])])
    expect(words.filter(word => /Frappe|Kamra|ERPNext/i.test(word))).toEqual([])
  })

  it.each(["Front Desk", "Housekeeping", "Housekeeping Supervisor", "POS Cashier", "Night Auditor", "Finance"])(
    "gives %s no ERP link", role => {
      for (const white of [true, false]) {
        setBrand(white)
        expect(erpLinks(role)).toEqual([])
      }
    })

  it.each(backOfficeRoles)("names the desk for %s on an upstream-branded site", role => {
    setBrand(false)
    expect(erpLinks(role)).toEqual([{ href: `${DESK}/desk`, label: "Frappe Desk" }])
  })

  it.each(["Hotel Manager", "Stock Manager"])("gives %s the link and no other screen", role => {
    expect(visibleApps([role]).map(app => [app.name, app.items.map(item => item.label)]))
      .toEqual([["Back Office", ["Back Office"]]])
  })

  it("adds only the link to an Accounts Manager's finance menu", () => {
    const apps = visibleApps(["Accounts Manager"])
    expect(apps.map(app => app.name)).toEqual(["Finance", "Back Office"])
    expect(apps[1].items.map(item => item.label)).toEqual(["Back Office"])
    // a link out of the app owns no page here, so it never takes over the sidebar
    expect(appForPath("/settings/staff", apps).id).not.toBe("admin")
  })

  it("keeps the admin menu for Hotel Admin and System Manager", () => {
    const menu = [
      "Settings", "System Health", "Floors", "Room Types", "Rooms", "Activity Log",
      "Go-live Import", "Staff & Access", "Back Office",
    ]
    expect(labels("Hotel Admin", "admin")).toEqual(menu)
    expect(labels("System Manager", "admin")).toEqual(menu)
    expect(appForPath("/settings/staff", visibleApps(["Hotel Admin"])).id).toBe("admin")
  })

  it("hides upstream-only routes on a white-label site only", () => {
    const upstream = ["/marketplace", "/developers", "/setup", "/finish-setup", "/assistant"]
    const shown = () => items(...backOfficeRoles).map(item => item.to).filter(to => to && upstream.includes(to))
    expect(items(...backOfficeRoles).map(item => item.to)).not.toContain("/agents")
    expect(shown()).toEqual([])
    setBrand(false)
    expect(new Set(shown())).toEqual(new Set(upstream))
  })

  it("still strips the ERP build page from a white-label menu", () => {
    const admin = APPS.find(app => app.id === "admin")!
    admin.items.push({ href: `${DESK}/app/build`, label: "Build", icon: admin.icon })
    try {
      expect(items("System Manager").map(item => item.href)).not.toContain(`${DESK}/app/build`)
    } finally {
      admin.items.pop()
    }
  })
})
