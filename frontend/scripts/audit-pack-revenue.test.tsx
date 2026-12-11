import { describe, expect, it, vi } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { completeTieOut } from "../src/lib/eod"
import { locale } from "../src/lib/money"
import * as erpBooks from "../src/lib/erpBooks"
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
  return renderToStaticMarkup(<StructuredPack p={{version:2, ...pack}} printedBy="Auditor" printedAt={new Date("2026-01-01T00:00:00Z")} />)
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
  expect(html).not.toContain("No outlet activity")
})

it("distinguishes standalone and redacted sheets", () => {
  expect(structured({pos_audit:{integrated:false,outlets:[],controls:null}})).toContain("No outlet activity")
  const redacted = structured({figures_hidden:true})
  expect(redacted).not.toContain("No outlet activity")
  expect(redacted).not.toContain("0.00")
})

function sheet(index: number, pack: Record<string, unknown>) {
  return renderToStaticMarkup(<StructuredPack selected={index} p={{currency:"USD", ...pack}} printedBy="Auditor" printedAt={new Date("2026-01-01T00:00:00Z")} />)
}

it.each([["UGX","1,235"], ["USD","1,234.56"], ["KWD","1,234.560"]])("formats saved %s decimals", (currency, expected) => {
  const html = sheet(0, {currency,room_charges:[{room:"00123",standard_rate:"1234.560000000"}]})
  expect(html).toContain(expected)
  expect(html).toContain(">00123<")
})

it.each([[true, 0, "Unverified"], [false, -7, "Out of Balance"]] as const)("checks both tender verification and counted cash (%s, %i)", (unverified, variance, expected) => {
  const html = sheet(3, {pos_audit:{till_reconciliation_applicable:true,till_variance:[],till_reconciliation:[{mode:"Card",mode_breakdown_unverified:unverified}]},
    cashier_sessions:[{session:"Shift 9",status:"Closed",variance}]})
  const till = html.split("<h4>Till reconciliation</h4>")[1]
  expect(till.match(/<span class="[^"]*">([^<]+)/)?.[1]).toBe(expected)
  expect(html).toContain("Shift 9")
})

it("prints settlement inputs and entitlement for each period", () => {
  const periods = [1,2,3].map(i => ({departmental_reconciliation:{payments:i*91,pass_through:i*92,
    city_receipts:i*93,write_offs:i*94,delta_g:i*95,delta_a:i*96,delta_x:i*97,delta_d:i*98,
    package_entitlement:{opening:i*99,movement:i*90,closing:i*89}}}))
  const html = sheet(3,{audit_report:{periods}})
  for (const i of [1,2,3]) for (let n=89;n<=99;n++) expect(html).toContain('>'+i*n+'.00<')
})

it("rejects incomplete GL evidence and renders complete balances", () => {
  const gl = {status:"Balanced",in_balance:true,total_variance:0,controls:[{}]}
  expect(sheet(3,{gl_control_tieout:gl})).not.toContain(">Balanced<")
  expect(sheet(3,{gl_control_tieout:{...gl,tolerance:0.01,controls:["guest_ledger","guest_advance_received","guest_ledger_clearing","room_tax_revenue","city_ledger_ar"].map(key => ({key,status:"Balanced",subledger_balance:102,gl_balance:102,variance:0}))}})).toContain("102.00")
})
it.each(["absent","disabled","restricted","unavailable"])("preserves recorded GL cause %s", cause => {
  expect(sheet(3,{gl_control_tieout:null,gl_control_tieout_cause:cause})).toContain(cause)
})

it("renders mismatch charge evidence and ledger movements with cause", () => {
  const pack = {pos_audit:{mismatches:[{reference:"B-9",amount:123,folio_charges:[{charge:"FC-7",folio:"F-9",amount:88}]}]},
    audit_report:{periods:[{ledger_continuity:[{ledger:"Guest",components:[{key:"deposit_credit",amount:76}],reason:"posting_missing",unexplained:0,status:"Out of Balance"}]}]}}
  for (const value of ["FC-7","F-9","88.00","123.00","deposit_credit","76.00","posting_missing"]) expect(sheet(3,pack)).toContain(value)
  expect(sheet(2,pack)).toContain("posting_missing")
})

it("keeps period currency activity, transfer kinds and counts", () => {
  const collections = {by_tender_currency:[{mode:"Wire",currency:"KWD",fx_amount:92.123}],modes:[{mode:"Wire",txns:14}],transfers:[{mode:"Internal",internal_transfer:1,amount:8}]}
  const html = sheet(2,{audit_report:{periods:[{collections:{}},{collections},{collections:{...collections,by_tender_currency:[]}}]}})
  for (const value of ["92.123",">14<","Internal transfer","Currency breakdown unavailable","Nil activity"]) expect(html).toContain(value)
})

it("aligns same-name outlet IDs and discloses historical discounts per period", () => {
  const outlet = (outlet:string,total:number) => ({outlet,name:"Lobby",total,discounts:3})
  const periods = [[outlet("A",1),outlet("B",2)],[outlet("B",22),outlet("A",11)],[outlet("A",111)]].map(outlets => ({outlets}))
  const html = sheet(2,{audit_report:{periods}})
  expect(html).toContain("<td>1.00</td><td>11.00</td><td>111.00</td>")
  expect(html.match(/Discount breakdown unavailable/g)).toHaveLength(3)
})

it("retains daily, house posting and drawer detail", () => {
  const daily = sheet(0,{room_charges:[{stay_date:"2026-03-19",variance_pct:17}],checked_out_settlements:[{reservation:"RES-99",room_revenue:53}],
    receipt_detail:{receipts:[{reference:"REF-13",payment_kind:"Advance",session:"Till-13"}]},room_status:{out_of_service:4}})
  for (const s of ["2026-03-19","17","RES-99","53.00","REF-13","Advance","Till-13","Out of service"]) expect(daily).toContain(s)
  const pos = sheet(1,{cashier_warning:{message:"Till offline"},cashier_sessions:[{foreign_drawers:[{currency:"KWD",variance_fx:1.123}]}],
    pos_audit:{house_postings:{house:[{room:"101A",folio:"HOUSE-9"}]}}})
  for (const s of ["Till offline","1.123","101A","HOUSE-9"]) expect(pos).toContain(s)
})

it("dates live-rebuilt prechecks on the saved exceptions sheet", () => {
  const Body = REPORTS.find(r=>r.key==="exceptions")!.Body
  const html = renderToStaticMarkup(<Body p={{prechecks_source:"live_rebuild",rebuilt_at:"2026-06-22 12:34:56"}}/>)
  expect(html).toContain("2026-06-22 12:34:56")
  expect(html.toLowerCase()).toContain("rebuilt")
})

it("prints the physical till shortage above the outlet tables", () => {
  const html = sheet(1,{cashier_sessions:[{session:"S",status:"Closed",variance:-7}],
    pos_audit:{status:"Balanced",till_reconciliation_applicable:true,till_variance:[],
      till_reconciliation:[{mode:"Card",difference:0,mode_breakdown_unverified:true}]}})
  expect(html).toContain(">Out of Balance<")
  expect(html).not.toContain(">Balanced<")
})

it("rejects contradictory GL proof and suppresses unmeasured totals", () => {
  const gl = {status:"Balanced",in_balance:true,tolerance:0.01,total_variance:50,
    controls:[{key:"guest_ledger",subledger_balance:50,gl_balance:0,variance:-50,status:"Variance"}]}
  expect(sheet(3,{gl_control_tieout:gl})).not.toContain("Control Tie-Out: Balanced")
})

it("prints the recorded GL failure without a zero variance", () => {
  const html = sheet(3,{gl_control_tieout:{status:"Unverified",reason:"Restricted",controls:[],total_variance:0}})
  expect(html).toContain("Restricted")
  expect(html).not.toContain(">Total variance<")
})

it("discloses uncovered direct tenders on the period currency table", () => {
  const html = sheet(2,{audit_report:{periods:[{collections:{modes:[{mode:"Card",outlets:77,front_desk:0}],
    by_tender_currency:[],grand_total:77}}]}})
  const currencyTable = html.split("Collections by currency").pop()!
  expect(currencyTable).not.toContain("Nil activity")
  expect(currencyTable).toContain("77.00")
})

it("renders saved provider state independently of the current site", () => {
  const pack = {pos_audit:{outlets:[],integrated:false,controls:null}}
  const saved = structured(pack)
  const live = vi.spyOn(erpBooks,"erpPosUrl").mockReturnValue("/erp")
  try {
    expect(structured(pack)).toBe(saved)
    expect(structured({pos_audit:{outlets:[]}})).toContain("Provider state not recorded")
  } finally { live.mockRestore() }
})

it("prints IDs for outlets with colliding names", () => {
  const outlets = ["A","B"].map(outlet => ({name:"Lobby",outlet,total:1}))
  for (const html of [sheet(1,{pos_audit:{outlets}}),sheet(2,{audit_report:{periods:[{outlets}]}})]) {
    for (const id of ["A","B"]) expect(html).toContain("Lobby (" + id + ")")
  }
})

it.each([1, 3])("prints independently counted shortage on sheet %i", index => {
  const html = sheet(index, {cashier_sessions: [{session: "Till A", status: "Closed", expected_cash: 100, counted_cash: 93, variance: 0}],
    pos_audit: {status: "Balanced", till_reconciliation_applicable: true, till_variance: [], mismatches: [], room_postings: [{name: "Check A", amount: 10}]}})
  expect(html).toContain(">Out of Balance<")
  expect(html).toContain(">Room postings matched<")
  expect(html).toContain("-7.00")
  expect(html).not.toContain(">Balanced<")
})

it("activates reconciliation proof from a closed saved session alone", () => {
  const html = sheet(3, {cashier_sessions: [{session: "Till A", status: "Closed", variance: -7}],
    pos_audit: {status: "Balanced", till_variance: []}})
  expect(html).toContain(">Out of Balance<")
  expect(html).toContain("Till A")
  expect(html).toContain("-7.00")
})

it.each([1, 3])("identifies an uncounted foreign drawer on sheet %i", index => {
  const html = sheet(index, {cashier_sessions: [{session: "Till A", status: "Closed", expected_cash: 100, counted_cash: 100,
    variance: 0, foreign_drawers: [{currency: "EUR", expected_fx: 100, counted_fx: null, variance_fx: null}]}],
    pos_audit: {status: "Balanced", till_variance: []}})
  expect(html).toContain("Till A · EUR")
  expect(html).toContain(">Unverified<")
  expect(html).not.toContain(">Balanced<")
})

it.each([undefined, "Provider offline"])("renders saved till evidence without provider data (%s)", error => {
  const html = sheet(1, {cashier_sessions: [{session: "Till A", status: "Closed", expected_cash: 100, counted_cash: 93, variance: 0}],
    errors: error ? {pos_audit: error} : {}})
  expect(html).toContain(">Out of Balance<")
  expect(html).toContain("Till A")
  expect(html).toContain("-7.00")
  expect(html).toContain(error || "Outlet totals unavailable")
})

it.each([1, 3])("itemizes a closed card count on sheet %i", index => {
  const html = sheet(index, {cashier_sessions: [{session: "Shift B", status: "Closed", variance: 0,
    expected_cash: 10, counted_cash: 10, payment_modes: [{mode: "Card", expected: 100, counted: 93, difference: 0}]}],
    pos_audit: {status: "Balanced", till_variance: [], till_reconciliation: [{mode: "Card", direct_tenders: 100, expected: 100, difference: 0}]}})
  expect(html).toContain(">Out of Balance<")
  expect(html).toContain('<td data-kind="id">Shift B</td><td>Card</td><td data-kind="money">100.00</td><td data-kind="money">93.00</td><td data-kind="money">-7.00</td>')
})

it.each([1, 3])("shows a reconciled short tender alongside an uncounted drawer on sheet %i", index => {
  const row = {session: "B", mode: "Card", direct_tenders: 100, expected: 93, difference: -7}
  const html = sheet(index, {cashier_sessions: [{session: "A", status: "Closed",
    foreign_drawers: [{currency: "EUR", expected_fx: 20, counted_fx: null}]}],
    pos_audit: {till_reconciliation: [row], till_variance: [row]}})
  for (const text of [">Out of Balance<", "A · EUR", ">Unverified<", "-7.00"]) expect(html).toContain(text)
})

it("omits a disabled till control while displaying direct sales", () => {
  const pack = {pos_audit: {till_reconciliation_applicable: false, till_variance: [],
    till_reconciliation: [{mode: "Cash", direct_tenders: 20, expected: null, difference: null}]}}
  expect(sheet(1, pack)).toContain("20.00")
  expect(sheet(3, pack)).not.toContain(">Till reconciliation<")
})

it("activates proof for a saved matched room posting", () => {
  const html = sheet(3, {pos_audit: {room_postings: [{name: "Check A", amount: 10}], mismatches: []}})
  expect(html).toContain(">Room postings matched<")
  expect(html).toContain("Check A")
})

it.each([[1, "LOUNGE"], [3, "LOUNGE"], [1, null], [3, null]] as const)(
  "confirms the Grill variance on sheet %i with open shift outlet %s", (index, outlet) => {
  const row = {outlet: "GRILL", mode: "Card", direct_tenders: 100, expected: 93, difference: 7}
  const html = sheet(index, {cashier_sessions: [
    {session: "A", outlet: "GRILL", status: "Closed"},
    {session: "B", outlet, status: "Open"},
  ], pos_audit: {integrated: true, status: "Provisional", till_reconciliation: [row], till_variance: [row]}})
  expect(html).toContain(">Out of Balance<")
})

it("prints the GL tie-out's saved precision in the proof total", () => {
  const keys = ["guest_ledger", "guest_advance_received", "guest_ledger_clearing", "room_tax_revenue", "city_ledger_ar"]
  const controls = keys.map((key, index) => {
    const variance = index === 0 ? 0.01 : 0
    return {key, subledger_balance: 0, gl_balance: variance, variance, status: "Balanced"}
  })
  const html = sheet(3, {currency: "UGX", gl_control_tieout: {currency: "UGX", precision: 2,
    total_variance: 0.01, tolerance: 0.01, in_balance: true, status: "Balanced", controls}})
  expect(html.split("<h4>Total variance</h4>")[1]?.split("</table>")[0]).toContain('<td data-kind="money">0.01</td>')
})

it("describes empty outlet activity on the POS sheet", () => {
  const html = sheet(1, {pos_audit: {integrated: false, outlets: [], controls: null}})
  expect(html).toContain("No outlet activity")
  expect(html).not.toContain("No outlets configured")
})

function savedVariance(subledger: number, gl: number, variance: number) {
  const keys = ["guest_ledger", "guest_advance_received", "guest_ledger_clearing", "room_tax_revenue", "city_ledger_ar"]
  const controls = keys.map((key, index) => ({
    key, label: key, subledger_balance: index === 0 ? subledger : 0, gl_balance: index === 0 ? gl : 0,
    variance: index === 0 ? variance : 0, status: index === 0 ? "Variance" : "Balanced",
  }))
  return {controls, total_variance: variance, tolerance: 0, in_balance: false, status: "Variance"}
}

it("prints the historical two-decimal proof total in a UGX pack", () => {
  const html = sheet(3, {currency: "UGX", gl_control_tieout: savedVariance(0, 0.01, 0.01)})
  expect(html.split("<h4>Total variance</h4>")[1]?.split("</table>")[0]).toContain('<td data-kind="money">0.01</td>')
})

it("verifies and prints a saved USD variance when the display uses whole dollars", () => {
  const settings = locale()
  const previous = settings.currency_decimals
  try {
    settings.currency_decimals = {...previous, USD: 0}
    const tieOut = {...savedVariance(0.40, 0.60, 0.20), currency: "USD"}
    expect(completeTieOut(tieOut)).toBe(true)
    const html = sheet(3, {currency: "USD", gl_control_tieout: tieOut})
    expect(html.split("<h4>Total variance</h4>")[1]?.split("</table>")[0]).toContain('<td data-kind="money">0.20</td>')
    expect(html).toContain(">0.60<")
  } finally {
    settings.currency_decimals = previous
  }
})

it("preserves a closed card shortage when USD displays whole dollars", () => {
  const settings = locale()
  const previous = settings.currency_decimals
  try {
    settings.currency_decimals = {...previous, USD: 0}
    const card = {mode: "Card", expected: 0.60, counted: 0.40, difference: -0.20}
    const html = sheet(3, {currency: "USD",
      cashier_sessions: [{session: "Shift B", status: "Closed", payment_modes: [card]}],
      pos_audit: {status: "Out of Balance", till_variance: [{session: "Shift B", ...card}]},
    })
    expect(html.match(/>(Balanced|Out of Balance)</g)).toEqual([">Out of Balance<"])
    expect(html).toContain('<td>Card</td><td data-kind="money">0.60</td><td data-kind="money">0.40</td><td data-kind="money">-0.20</td>')
  } finally {
    settings.currency_decimals = previous
  }
})
