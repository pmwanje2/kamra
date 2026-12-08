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

it("shows the levy separately from the total tax", () => {
  const Body = REPORTS.find(r => r.key === "audit_report")!.Body
  const html = renderToStaticMarkup(<Body p={{audit_report:{periods:[{label:'Day',tax:12,usali_departments:[
    {name:"Rooms",net:100,tax:10,gross:110},{name:"Taxes & Levies",net:0,tax:2,gross:2},
  ]}]}}}/>)
  expect(html).toContain("Room levy")
})

it("labels MTD and YTD columns for their mixed net, tax and gross rows", () => {
  const Body = REPORTS.find(r => r.key === "audit_report")!.Body
  const html = renderToStaticMarkup(<Body p={{audit_report:{periods:[{label:"Day",total_revenue:10,tax:2,gross_revenue:12}]}}}/>)
  expect(html).toContain(">MTD<")
  expect(html).toContain(">YTD<")
})

it("prints the executive sheets before cashiering and the trial balance before ledger detail", () => {
  const keys = REPORTS.map(r => r.key)
  expect(keys.indexOf("occupancy")).toBeLessThan(keys.indexOf("journal"))
  expect(keys.indexOf("trial_balance")).toBeLessThan(keys.indexOf("guest_ledger"))
  expect(keys.indexOf("rate_variance")).toBeLessThan(keys.indexOf("no_shows"))
})

it("identifies an unverified departmental reconciliation explicitly", () => {
  const Body = REPORTS.find(r => r.key === "trial_balance")!.Body
  const html = renderToStaticMarkup(<Body p={{departmental_reconciliation:{status:"Unverified",lhs:115,rhs:null,variance:null}}}/>)
  expect(html).toContain("Unverified")
  expect(html).toContain("Variance")
})

it("warns the reader when outlet revenue was unavailable for their role", () => {
  const Body = REPORTS.find(r => r.key === "manager_flash")!.Body
  const html = renderToStaticMarkup(<Body p={{manager_flash:{outlet_warning:{status:"Unverified",message:"Outlet totals unavailable"}}}}/>)
  expect(html).toContain("Outlet totals unavailable")
})

it.each([
  ["Balanced", "bg-success-subtle"],
  ["Unverified", "bg-warning-subtle"],
  ["Out of Balance", "bg-danger-subtle"],
])("uses the correct reconciliation badge for %s", (status, tone) => {
  const Body = REPORTS.find(r => r.key === "trial_balance")!.Body
  const html = renderToStaticMarkup(<Body p={{departmental_reconciliation: {status}}}/>)
  expect(html.match(new RegExp('<span class="([^"]*)">' + status + '</span>'))?.[1]).toContain(tone)
})

it("keeps the package entitlement opening, movement and closing below the control ledgers", () => {
  const Body = REPORTS.find(r => r.key === "trial_balance")!.Body
  const html = renderToStaticMarkup(<Body p={{
    departmental_reconciliation: {status: "Balanced", package_entitlement: {opening: 60, movement: -60, closing: 0}},
    ledger_balances: {ledgers: [{ledger: "Guest", debit: 40}]},
  }}/>)
  expect(html.indexOf("Package entitlement ledger")).toBeGreaterThan(html.indexOf(">Guest<"))
  expect(html).toContain("-60")
  expect(html).not.toContain("deposit and package liabilities")
})

it.each([
  ["revenue_centres", {revenue_centres: {day: {postings_warning: {message: "Posting verification pending"}}}}, "Posting verification pending"],
  ["revenue_centres", {revenue_centres: {mtd: {outlet_warning: {message: "Sales verification pending"}}}}, "Sales verification pending"],
  ["cashier_summary", {cashier_warning: {message: "Cashier verification pending"}}, "Cashier verification pending"],
  ["audit_report", {audit_report: {periods: [{label: "Day"}, {label: "MTD", outlet_warning: {message: "Revenue verification pending"}}]}}, "Revenue verification pending"],
] as const)("renders the saved %s warning as an unverified status", (key, pack, message) => {
  const Body = REPORTS.find(r => r.key === key)!.Body
  const html = renderToStaticMarkup(<Body p={pack}/>)
  expect(html).toMatch(new RegExp('<p role="status"><span[^>]*>Unverified</span> ' + message + '</p>'))
})

import { StructuredPack } from "../src/screens/AuditPack"

function structured(pack: Record<string, unknown>) {
  return renderToStaticMarkup(<StructuredPack p={{version:2, ...pack}} printedBy="Auditor" />)
}

it("prints the four v2 sheets with the saved precision and period labels", () => {
  const html = structured({currency:"KWD", room_charges:[{standard_rate:1.234, rack_variance_pct:-0.125}],
    pos_audit:{outlets:[{name:"Grill Room"}], controls:{detail:false}},
    audit_report:{periods:["Day","Month to date","Year to date"].map((label,i)=>({label,revenue_summary:{property_net:10+i}}))},
    departmental_reconciliation:{status:"Balanced", variance:0}})
  for (const value of ["Night Audit", "1.234", "-12.5%", "Grill Room", "Detail withheld for your role",
    "Today","MTD","YTD","10.000","11.000","12.000","Reconciliation Proof"]) expect(html).toContain(value)
})

it("shows the recorded outlet warning and controls provider cause", () => {
  const html = structured({pos_audit:{outlets:[], warnings:[{reason:"timeout",message:"Request expired"}],
    controls:{status:"Unverified",reason:"controls_provider_missing"}}})
  for (const value of ["Unverified","Request expired","timeout","Controls provider not installed"]) expect(html).toContain(value)
  expect(html).not.toContain("No outlets configured")
})

it("distinguishes standalone and redacted sheets", () => {
  expect(structured({pos_audit:{outlets:[],controls:null}})).toContain("No outlets configured")
  const redacted = structured({figures_hidden:true})
  expect(redacted).not.toContain("No outlets configured")
  expect(redacted).not.toContain("0.00")
})
