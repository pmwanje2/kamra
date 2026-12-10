// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import { REPORTS, StructuredPack } from "../AuditPack"
import fixture from "../../test/fixtures/periodPayload.v1.json"

import { ProofBridge } from "../../components/audit-pack/StructuredPack"
import { getLang, setLang } from "../../lib/dir"
import { ensureDictionary } from "../../lib/locales"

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
function report(key: string, version: number, changes: Record<string, unknown> = {}) {
  const Body = REPORTS.find(r => r.key === key)!.Body
  return renderToStaticMarkup(<Body p={{...pack, version, ...changes}} />)
}

describe("saved Night Audit Pack versions", () => {
  it.each([
    pack.departmental_reconciliation,
    {deferral_movement: 1, opening_balances: 2, prior_system_advances: 3},
  ])("renders French settlement bridge labels for stored and reconstructed rows", async proof => {
    const previous = getLang()
    try {
      await ensureDictionary("fr")
      setLang("fr")
      const html = renderToStaticMarkup(<ProofBridge proof={proof} currency="USD" />)
      const doc = new DOMParser().parseFromString(html, "text/html")
      expect([...doc.querySelectorAll("tbody tr td:first-child")].map(cell => cell.textContent)).toEqual([
        "Variation des produits constatés d’avance", "Soldes d’ouverture (TC 8900)", "Avances du système précédent",
      ])
    } finally {
      setLang(previous)
    }
  })

  it.each([
    ["en", "Opening receipts require reconciliation"],
    ["fr", "Les encaissements d’ouverture doivent être rapprochés"],
  ] as const)("shows each affected payment beside a balanced settlement in %s", async (lang, label) => {
    const previous = getLang()
    try {
      await ensureDictionary(lang)
      setLang(lang)
      const warning = {warnings: ["opening_receipt_reconciliation_required"]}
      const ids = {opening_receipts_to_reconcile: ["PAY-001", "PAY-002"]}
      const flagged = {...warning, ...ids}
      function notice(period: object, proof: object) {
        const html = structured(3, {audit_report: {periods: [{
          ...period, departmental_reconciliation: {...pack.departmental_reconciliation, ...proof},
        }]}})
        const doc = new DOMParser().parseFromString(html, "text/html")
        return [...doc.querySelectorAll("aside")].find(el => el.textContent?.includes(label))
      }
      expect(notice({}, {})).toBeUndefined()
      for (const [period, proof] of [[flagged, {}], [{}, flagged], [ids, {}], [{}, ids], [flagged, ids]]) {
        const block = notice(period, proof)
        expect(block?.textContent ?? "").toContain("PAY-001, PAY-002")
        expect(block?.textContent?.match(/PAY-001/g)).toHaveLength(1)
        expect(block?.previousElementSibling?.querySelector("table")).toBeTruthy()
      }
      const split = notice({opening_receipts_to_reconcile: ["PAY-001"]}, {opening_receipts_to_reconcile: ["PAY-002"]})
      expect(split?.textContent).toContain("PAY-001, PAY-002")
      for (const changes of [
        {audit_report: {periods: [flagged]}},
        {departmental_reconciliation: {...pack.departmental_reconciliation, ...flagged}},
      ]) {
        const doc = new DOMParser().parseFromString(report("trial_balance", 3, changes), "text/html")
        const block = [...doc.querySelectorAll("aside")].find(el => el.textContent?.includes(label))
        expect(block?.textContent ?? "").toContain("PAY-001, PAY-002")
      }
      expect(notice(warning, {})?.textContent).toContain(label)
      expect(notice({}, warning)?.textContent).toContain(label)
    } finally {
      setLang(previous)
    }
  })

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

function sheet(changes: Record<string, unknown>, title: string) {
  const doc = new DOMParser().parseFromString(structured(3, changes), "text/html")
  return [...doc.querySelectorAll(".structured-sheet")].find(el => el.querySelector("h3")?.textContent === title)!
}

it("preserves unavailable carried checks and distinguishes a verified empty check", () => {
  const unavailable = {unverified: true, items: [], action: "Check receivables in accounting"}
  const day = sheet({credit_limit: unavailable, overdue_ar: unavailable}, "Night Audit")
  for (const title of ["Companies over their credit limit", "Companies with overdue bills"]) {
    const section = [...day.querySelectorAll("section")].find(el => el.querySelector("h4")?.textContent?.startsWith(title))
    expect(section?.querySelector('[role="status"]')?.textContent).toContain("Unverified")
    expect(section?.textContent).toContain(unavailable.action)
    expect(section?.textContent).not.toContain("Nothing to report.")
  }
  expect(day.textContent).toContain("High balances in house As at original closeNothing to report.")
})

it("shows independent session and till evidence on the POS sheet with saved outlet sales", () => {
  const pos = sheet({cashier_sessions: [{session: "TILL-42", status: "Closed", expected_cash: 100, counted_cash: 90}]}, "POS & Outlets")
  for (const text of ["Main Grill", "Cashier sessions", "TILL-42", "Out of Balance", "-10.00"]) {
    expect(pos.textContent).toContain(text)
  }
  expect(pos.textContent).not.toContain("Outlet totals unavailable")
})

it("uses the saved net average throughout the printed POS sheet", () => {
  const pos = sheet({pos_audit: {outlets: [{outlet: "GRILL", name: "Main Grill", total: 842160,
    gross_total: 993750, bills: 27, covers: 27}]}}, "POS & Outlets")
  const averages = [...pos.querySelectorAll("table")].flatMap(table => {
    const i = [...table.querySelectorAll("thead th")].findIndex(th => th.textContent === "Average check")
    return i < 0 ? [] : [...table.querySelectorAll("tbody tr")].map(tr => tr.children[i].textContent)
  })
  expect([...new Set(averages)]).toEqual(["31,191.00"])
})

it("links normalized archive filenames and falls back for paths outside the archive roots", () => {
  const href = (path: string) => sheet({audit: "AUD-1", previous_revision_url: path}, "Night Audit")
    .querySelector("aside a")?.getAttribute("href")
  for (const path of ["/files/../secret", "/private/files/%2e%2e/secret", "/files/%252e%252e%252fsecret",
    "/files/%5csecret", "//host.invalid/files/a", "https://host.invalid/files/a", "/files/%ZZ", "/files/"]) {
    expect(href(path), path).toBe("/app/file?attached_to_doctype=Night%20Audit%20Run&attached_to_name=AUD-1")
  }
  expect(href("/private/files/./Night%20Audit.json")).toBe("/private/files/Night%20Audit.json")
  expect(href("/files/original.json")).toBe("/files/original.json")
})

describe("average check by outlet in the printed Settlement table", () => {
  const posRows = [
    {outlet: "A", name: "Grill", total: 10, bills: 1, covers: 1},
    {outlet: "B", name: "Grill", total: 20, bills: 1, covers: 1},
  ]
  function averages(changes: Record<string, unknown>) {
    const pos = sheet({pos_audit: {outlets: posRows}, ...changes}, "POS & Outlets")
    const table = [...pos.querySelectorAll("h4")].find(el => el.textContent === "Settlement")!
      .parentElement!.querySelector("table")!
    const index = [...table.querySelectorAll("th")].findIndex(th => th.textContent === "Average check")
    return [...table.querySelectorAll("tbody tr")].map(tr => [tr.children[0].textContent, tr.children[index].textContent])
  }
  it("preserves the two distinct outlet IDs when normalizing saved POS rows", () => {
    expect(averages({period_payload: undefined})).toEqual([["Grill (A)", "10.00"], ["Grill (B)", "20.00"]])
  })
  it("matches an explicit saved average by ID across different row orders", () => {
    const outlets = [...posRows].reverse().map(r => ({
      ...fixture.outlets[0], outlet_id: r.outlet, outlet: r.name, covers: 1, bills: 1,
      average_check: r.total + 1,
    }))
    expect(averages({period_payload: {...fixture, outlets}})).toEqual([["Grill (A)", "11.00"], ["Grill (B)", "21.00"]])
  })
  it("uses each current row when a name-only snapshot is ambiguous", () => {
    const outlet = {...fixture.outlets[0], outlet: "Grill", average_check: 99}
    expect(averages({period_payload: {...fixture, outlets: [outlet]}})).toEqual([["Grill (A)", "10.00"], ["Grill (B)", "20.00"]])
  })
})

describe("printing the saved K-F1 pack", () => {
  const warnings = [
    {code: "unallocated_9100", severity: "warning", message: "Allowance lines have no department mapping", day_count: 0, mtd_count: 2},
    {code: "ooo_history_incomplete", severity: "warning", message: "Out-of-order room supply history is incomplete"},
    {code: "no_room_vat", severity: "info", message: "No VAT set on room charges"},
  ]
  const fields = {
    room_charges: [charges[0]],
    billed_ahead_room_charges: charges.slice(1).map((r, i) => ({...r, guest_name: "Future guest " + (i + 1)})),
    billed_ahead_charges: undefined,
    warnings,
  }
  const printView = (view: string) => {
    const html = view === "occupancy" ? report(view, 3, fields) : structured(3, fields)
    return new DOMParser().parseFromString(html, "text/html")
  }
  it.each(["occupancy", "structured"])("prints both saved charge lists in %s", view => {
    const doc = printView(view)
    const bodyFor = (heading: string) => [...doc.querySelectorAll("h4")].find(el => el.textContent === heading)
      ?.nextElementSibling?.querySelector("tbody")
    expect(bodyFor("Rooms served")?.rows).toHaveLength(1)
    expect(bodyFor("Billed ahead today")?.rows).toHaveLength(2)
    expect(bodyFor("Billed ahead today")?.textContent).toContain("Future guest 2")
  })
  it.each(["occupancy", "structured"])("prints structured warnings in %s", view => {
    const doc = printView(view)
    for (const w of warnings) {
      expect(doc.body.textContent).toContain(w.code)
      expect(doc.body.textContent).toContain(w.message)
    }
    expect(doc.body.textContent).toMatch(/Day\s*[:·]?\s*0/)
    expect(doc.body.textContent).toMatch(/Month to date\s*[:·]?\s*2/)
  })
  it.each([1, 2])("keeps historical printable markup identical with v3 fields present at version %i", version => {
    const extra = {billed_ahead_room_charges: fields.billed_ahead_room_charges, warnings}
    expect(report("occupancy", version, extra)).toBe(report("occupancy", version))
    expect(structured(version, extra)).toBe(structured(version))
  })
})
