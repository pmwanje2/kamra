// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import { REPORTS, StructuredPack, fmtDay } from "../AuditPack"
import sharedOutletSales from "../../../../kamra/tests/fixtures/shared_outlet_sales.json"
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
    for (const day of [date, "2026-12-09", "2026-12-10"]) expect(html).toContain(version === 1 ? fmtDay(day) : day)
    expect(html).not.toMatch(/Rooms served|Billed ahead today|As at original close|Late posting/)
    if (version === 1) expect(html).toContain("Rooms sold / available")
    // K-FIGURES-1 (§7.6): Occupancy stat label deliberately updated from "Rooms sold" to
    // "Rooms sold / available" (with available_rooms ?? total_rooms fallback for old packs).
    // Normalising that single label keeps the full historical markup SHA-256 pin byte-identical
    // against K-PRINT-1 / K-U0 so any unintended markup change still fails immediately.
    const pinnedHtml = version === 1 ? html.replace(">Rooms sold / available<", ">Rooms sold<") : html
    // Structural SHA-256 pin verified byte-identical to pre-K-PRINT-1 base e42d66003 once only
    // print-layout attributes (data-kind, data-dense, data-print-width, class, style) and the
    // @page <style> block are stripped, preserving full DOM, column, room, date & amount pinning.
    const stripped = pinnedHtml
      .replace(/\s+(?:data-kind|data-dense|data-print-width|class|style)="[^"]*"/g, "")
      .replace(/<style>[\s\S]*?<\/style>/g, "<style/>")
    const { webcrypto } = await vi.importActual<{ webcrypto: Crypto }>("node:crypto")
    const digest = await webcrypto.subtle.digest("SHA-256", new TextEncoder().encode(stripped))
    const hex = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("")
    expect(hex).toBe(version === 1
      ? "9e80d3871c406fa0845c5251d07f9b431556bfd55bc8b759812e4f5fb58b5076"
      : "d577cc4e1e746674430d7e1af71350fdc9f9af42d2b24c39f694ae35f2d0bb06")
    // Full head-markup SHA-256 pin (Opus R2 P3-A) keeps all remaining classes (text-end,
    // tabular-nums, etc.) and inline --table-min styles pinned against regressions.
    const fullDigest = await webcrypto.subtle.digest("SHA-256", new TextEncoder().encode(pinnedHtml))
    const fullHex = Array.from(new Uint8Array(fullDigest), byte => byte.toString(16).padStart(2, "0")).join("")
    expect(fullHex).toBe(version === 1
      ? "cdb44253828ba5714e07a7bd72d0924e199d3247a1070ede6d38e6b155f5188e"
      : "609edf79f6ceebf64c495ce6384ac9b2622f95426ea0cc77f49a402322f7c532")
    expect(html).not.toContain("table-fixed")
    expect(html).not.toContain("print:[overflow-wrap:anywhere]")
    expect(html).not.toMatch(/@page\s+(?:audit|wide)\b/)
    if (version === 2) expect(html).toContain('data-print-width="wide"')
  })

  it("allows translated ProofBridge settlement labels to wrap without data-kind=id", () => {
    const html = renderToStaticMarkup(<ProofBridge proof={pack.departmental_reconciliation} currency="USD" />)
    const doc = new DOMParser().parseFromString(html, "text/html")
    const firstCells = [...doc.querySelectorAll("thead th:first-child, tbody td:first-child")]
    expect(firstCells.length).toBeGreaterThan(1)
    for (const el of firstCells) {
      expect(el.getAttribute("data-kind")).toBeNull()
    }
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

it("keeps each saved tender with its outlet when a profile ID equals a legacy label", () => {
  const pos = sheet({period_payload: undefined, pos_audit: {
    outlets: [
      {outlet: "Bar", name: "Bar", total: 77, gross_total: 77, legacy_outlet: true},
      {outlet: "Bar", name: "Cafe", total: 99, gross_total: 99},
    ],
    payments_by_mode: [
      {outlet: "Bar", mode: "Card", amount: 77, legacy_outlet: true},
      {outlet: "Bar", mode: "Card", amount: 99},
    ],
  }}, "POS & Outlets")
  const groups = [...pos.querySelectorAll("h4")].filter(el => el.textContent === "Tender mix")
  expect(groups.map(el => [...el.nextElementSibling!.querySelectorAll("tbody tr")].map(tr => tr.textContent)))
    .toEqual([["Card77.00"], ["Card99.00"]])
})

describe.each([1, 2])("tender fallback for %i historical unmarked period rows", count => {
  it.each(["section outlets", "section payments only", "report payments only", "unnamed payments with section outlets", "only legacy receipt named"])(
    "keeps Bar and Cafe receipts separate using %s", source => {
      const outlets = sharedOutletSales.slice(0, count).map(({outlet, outlet_id, net, gross}) => ({
        outlet, outlet_id, net, gross, bills: 1, covers: 1,
      }))
      const saved = {
        outlets: source.includes("section outlets") ? sharedOutletSales.map(r => ({
          outlet: r.outlet_id, name: r.outlet, legacy_outlet: r.legacy_outlet, total: r.net,
        })) : undefined,
        payments_by_mode: sharedOutletSales.map(r => ({
          outlet: r.outlet_id,
          outlet_name: source.startsWith("unnamed") || (source === "only legacy receipt named" && !r.legacy_outlet)
            ? undefined : r.outlet,
          legacy_outlet: r.legacy_outlet, mode: "Card", amount: r.net,
        })),
      }
      const pos = sheet({
        period_payload: {...fixture, outlets},
        ...(source === "report payments only" ? {audit_report: {periods: [saved]}} : {pos_audit: saved}),
      }, "POS & Outlets")
      const titles = [...pos.querySelectorAll("h4")].filter(el => el.textContent === "Tender mix")
      expect(titles.map(el => [...el.nextElementSibling!.querySelectorAll("tbody tr")].map(tr => tr.textContent)))
        .toEqual([["Card77.00"], ["Card99.00"]].slice(0, count))
    },
  )
})

describe("historical period outlets without section outlets or saved tenders", () => {
  function historicalPOS(namedReceipt?: "Bar" | "Cafe", reverseOutlets = false) {
    const outlets = sharedOutletSales.map(({outlet, outlet_id, net, gross}) => ({
      outlet, outlet_id, net, gross, bills: 1, covers: 1,
    }))
    const payments_by_mode = sharedOutletSales.map(r => ({
      outlet: r.outlet_id, legacy_outlet: r.legacy_outlet, mode: "Card", amount: r.net,
      outlet_name: r.outlet === namedReceipt ? namedReceipt : undefined,
    }))
    return sheet({period_payload: {...fixture, outlets: reverseOutlets ? outlets.reverse() : outlets}, pos_audit: {payments_by_mode}}, "POS & Outlets")
  }

  it("keeps ambiguous unnamed receipts in collections without assigning them to outlet detail", () => {
    const pos = historicalPOS()
    const headings = [...pos.querySelectorAll("h4")]
    const collections = headings.find(el => el.textContent === "Collections by mode and outlet")!
      .parentElement!.querySelector("table")!
    expect([...collections.querySelectorAll("tbody td")].map(el => el.textContent)).toEqual(["77.00", "99.00"])
    const tenderRows = headings.filter(el => el.textContent === "Tender mix")
      .flatMap(el => [...el.nextElementSibling!.querySelectorAll("tbody tr")].map(tr => tr.textContent))
    expect(tenderRows).toEqual([])
  })

  it.each([false, true])("uses a neutral shared collection heading with reversed outlets %s", reverse => {
    const pos = historicalPOS(undefined, reverse)
    const table = [...pos.querySelectorAll("h4")].find(el => el.textContent === "Collections by mode and outlet")!
      .parentElement!.querySelector("table")!
    expect([...table.querySelectorAll("thead th")].map(el => el.textContent)).toEqual(["Tender", "Bar", "Bar"])
    expect([...table.querySelectorAll("tbody td")].map(el => el.textContent)).toEqual(["77.00", "99.00"])
  })

  it("keeps named receipts unassigned when the historical ID and display name both collide", () => {
    const outlets = sharedOutletSales.map(({outlet_id, net, gross}) => ({
      outlet: "Bar", outlet_id, net, gross, bills: 1, covers: 1,
    }))
    const payments_by_mode = sharedOutletSales.map(r => ({
      outlet: r.outlet_id, outlet_name: "Bar", legacy_outlet: r.legacy_outlet, mode: "Card", amount: r.net,
    }))
    const pos = sheet({period_payload: {...fixture, outlets}, pos_audit: {payments_by_mode}}, "POS & Outlets")
    const headings = [...pos.querySelectorAll("h4")]
    const collections = headings.find(el => el.textContent === "Collections by mode and outlet")!
      .parentElement!.querySelector("table")!
    expect([...collections.querySelectorAll("tbody td")].map(el => el.textContent)).toEqual(["77.00", "99.00"])
    const details = headings.filter(el => el.textContent === "Tender mix")
      .flatMap(el => [...el.nextElementSibling!.querySelectorAll("tbody tr")].map(tr => tr.textContent))
    expect(details).toEqual([])
  })

  it("uses saved period display names for the collections columns", () => {
    const pos = historicalPOS("Bar")
    const table = [...pos.querySelectorAll("h4")].find(el => el.textContent === "Collections by mode and outlet")!
      .parentElement!.querySelector("table")!
    expect([...table.querySelectorAll("thead th")].map(el => el.textContent)).toEqual(["Tender", "Bar", "Cafe"])
    expect([...table.querySelectorAll("tbody td")].map(el => el.textContent)).toEqual(["77.00", "99.00"])
  })

  it("assigns the unnamed legacy tender when only the explicit Cafe receipt is named", () => {
    const titles = [...historicalPOS("Cafe").querySelectorAll("h4")].filter(el => el.textContent === "Tender mix")
    expect(titles.map(el => [...el.nextElementSibling!.querySelectorAll("tbody tr")].map(tr => tr.textContent)))
      .toEqual([["Card77.00"], ["Card99.00"]])
  })
})

describe.each(["legacy label equals a profile ID", "two legacy outlets share a label"])("%s", scenario => {
  function savedPOS() {
    const shared = scenario === "two legacy outlets share a label"
    const outlet = shared ? "Shared" : "Bar"
    const outlets = [
      {outlet, name: "Bar", legacy_outlet: true, bills: 1, covers: 1, total: 77, gross_total: 77},
      {outlet, name: "Cafe", legacy_outlet: shared, bills: 1, covers: 1, total: 99, gross_total: 99},
    ]
    const payments_by_mode = outlets.map(r => ({
      outlet, outlet_name: r.name, legacy_outlet: r.legacy_outlet, mode: "Card", amount: r.total, txns: 1,
    }))
    return sheet({period_payload: undefined, pos_audit: {outlets, payments_by_mode}}, "POS & Outlets")
  }

  function table(title: string) {
    return [...savedPOS().querySelectorAll("h4")].find(el => el.textContent === title)!
      .parentElement!.querySelector("table")!
  }

  it("renders a collections column per outlet", () => {
    const collections = table("Collections by mode and outlet")
    expect([...collections.querySelectorAll("thead th")].map(el => el.textContent)).toEqual(["Tender", "Bar", "Cafe"])
    expect([...collections.querySelectorAll("tbody td")].map(el => el.textContent)).toEqual(["77.00", "99.00"])
  })

  it("looks up the saved average for each settlement row", () => {
    const settlement = table("Settlement")
    const average = [...settlement.querySelectorAll("thead th")].findIndex(th => th.textContent === "Average check")
    expect([...settlement.querySelectorAll("tbody tr")].map(tr => [tr.children[0].textContent, tr.children[average].textContent]))
      .toEqual([["Bar", "77.00"], ["Cafe", "99.00"]])
  })

  it("prints each named receipt in its own tender mix", () => {
    const titles = [...savedPOS().querySelectorAll("h4")].filter(el => el.textContent === "Tender mix")
    expect(titles.map(el => [...el.nextElementSibling!.querySelectorAll("tbody tr")].map(tr => tr.textContent)))
      .toEqual([["Card77.00"], ["Card99.00"]])
  })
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
  it.each(["sales output", "historical payload", "historical payload with settlement totals omitted"])(
    "disambiguates the shared outlet ID in %s", source => {
      const outlets = sharedOutletSales.map(({legacy_outlet, ...row}) =>
        source === "sales output" && legacy_outlet ? {...row, legacy_outlet} : row)
      const pos = sharedOutletSales.map(row => ({
        outlet: row.outlet_id, name: row.outlet, legacy_outlet: row.legacy_outlet, covers: 1, bills: 1,
        gross_total: row.gross, total: source.endsWith("omitted") ? undefined : row.net,
      }))
      for (const saved of [outlets, [...outlets].reverse()]) {
        expect(averages({pos_audit: {outlets: pos}, period_payload: {...fixture, outlets: saved}}))
          .toEqual([["Bar", "77.00"], ["Cafe", "99.00"]])
      }
    },
  )
  it("uses the current outlet average when a partial historical payload only covers its shared-ID neighbour", () => {
    const pos = sharedOutletSales.map(row => ({
      outlet: row.outlet_id, name: row.outlet, legacy_outlet: row.legacy_outlet, total: row.net, bills: 1, covers: 1,
    }))
    const bar = {outlet: "Bar", outlet_id: "Bar", net: 77, average_check: 77, bills: 1, covers: 1}
    expect(averages({pos_audit: {outlets: pos}, period_payload: {...fixture, outlets: [bar]}}))
      .toEqual([["Bar", "77.00"], ["Cafe", "99.00"]])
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

it.each(["occupancy", "structured"])("shows included package only for nonzero splits in %s", view => {
  const html = (included_package: number) => {
    const data = {room_charges: [{...charges[0], posted_rate: 80, included_package}]}
    return view === "structured" ? structured(3, data) : report(view, 3, data)
  }
  expect(html(0)).not.toContain("Included package")
  expect(html(20)).toMatch(/Posted<\/th>\s*<th[^>]*>Included package/)
})
