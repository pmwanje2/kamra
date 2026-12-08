// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, useLocation, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { AuditPackView, ControlTieOutCard } from "../src/screens/AuditPack"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"
import { adoptUiLocale } from "../src/lib/money"
import { tieOutState, type ControlTieOutSummary } from "../src/lib/eod"
import { CHECK_FIXES } from "../src/lib/eodFixes"
import { t } from "../src/lib/i18n"
import { setLang } from "../src/lib/dir"
import { ensureDictionary } from "../src/lib/locales"

const { rpc, auth } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), auth: { status: "authed", roles: ["Finance", "Hotel Admin"] } }
})

vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(),
  call: (method: string, params: unknown) => rpc(method, params),
  getCurrentProperty: () => "Grand Plaza",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => auth }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({ ensure: async () => true, withPin: async (fn: (p: string) => unknown) => fn("1234") }) }))

const FORBIDDEN_VENDOR_RE = /(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite)(?![a-z0-9])/i

function makeControls(overrides: Partial<Record<string, { subledger: number; gl: number; ple?: number; variance: number; status: string }>> = {}) {
  const base = [
    { key: "guest_ledger", label: "Guest Ledger", account: "Debtors - GP", subledger: 125.5, gl: 125.5, ple: 125.5, variance: 0, status: "Balanced" },
    { key: "guest_advance_received", label: "Guest Advance Received", account: "Guest Advance Received - GP", subledger: 40.125, gl: 40.125, ple: 40.125, variance: 0, status: "Balanced" },
    { key: "guest_ledger_clearing", label: "Guest Ledger Clearing", account: "Guest Ledger Clearing - GP", subledger: 12.375, gl: 12.375, ple: 0, variance: 0, status: "Balanced" },
    { key: "room_tax_revenue", label: "Room & Tax Revenue", account: "", subledger: 85.0, gl: 85.0, ple: 0, variance: 0, status: "Balanced" },
    { key: "city_ledger_ar", label: "City Ledger AR", account: "Debtors - GP", subledger: 210.25, gl: 210.25, ple: 210.25, variance: 0, status: "Balanced" },
  ]
  return base.map((row) => {
    const ov = overrides[row.key]
    return {
      key: row.key,
      label: row.label,
      account: row.account,
      subledger_balance: ov?.subledger ?? row.subledger,
      gl_balance: ov?.gl ?? row.gl,
      ple_balance: ov?.ple ?? row.ple,
      variance: ov?.variance ?? row.variance,
      status: ov?.status ?? row.status,
    }
  })
}

function openTillTieOut() {
  return {
    status: "Variance", in_balance: false, category: "2" as const, fingerprint: "fp-cat2",
    approvable: true, currency: "UGX", precision: 0, tolerance: 0, total_variance: 60000,
    controls: makeControls({guest_ledger_clearing: {subledger: 226000, gl: 166000, variance: -60000, status: "Variance"}}),
    reconciling_items: [{pos_invoice: "INV-TEST-0001", till: "POS-OPE-TEST-0001", amount: 60000, reason: "open_till"}],
  }
}

function explainedCutoff() {
  return {...openTillTieOut(), status: "Balanced", in_balance: true, category: 3 as const,
    approvable: false, reconciliation: "explained" as const, fingerprint: "fp-cat3",
    reconciled_timing: {proof: "P", fingerprint: "fp-cat3", amount: 60000, items: [
      {reason: "consolidated_after_as_of_date", pos_invoice: "INV-TEST-0001", consolidated_invoice: "SI-1", amount: 60000},
    ]}}
}

describe("Operational GL tie-out", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    auth.roles = ["Finance", "Hotel Admin"]
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    vi.stubGlobal("localStorage", jsdom.window.localStorage)
    setLang("en")
    host = document.createElement("div")
    document.body.appendChild(host)
    root = createRoot(host)
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    localStorage.clear()
    setLang("en")
    document.documentElement.dir = "ltr"
    vi.unstubAllGlobals()
  })

  async function renderVarianceCheck(overrides: Record<string, unknown> = {}) {
    adoptUiLocale({ currency: "USD", currency_symbol: "$", locale: "en-GB", decimals: 2 })
    const controls = makeControls({
      guest_ledger_clearing: { subledger: 80, gl: 79.95, variance: -0.05, status: "Variance" },
    })
    rpc.mockReset().mockResolvedValue({
      property: "Grand Plaza",
      property_name: "Grand Plaza",
      currency: "USD",
      currency_symbol: "$",
      business_date: "2026-11-24",
      server_date: "2026-11-24",
      property_now: "2026-11-24 23:15",
      auto_audit_with_blockers: "Hold and alert",
      ran: false,
      acknowledgements: [],
      sessions: [],
      checks: [{
        key: "gl_control_tieout",
        title: "Accounting GL control tie-out",
        severity: "block",
        count: 1,
        unverified: false,
        can_override_gl_variance: false,
        items: [controls[2]],
        action: "Reconcile the control account variance in Accounting before closing the business date.",
        summary: {
          ok: true,
          status: "Variance",
          in_balance: false,
          currency: "USD",
          precision: 2,
          tolerance: 0.01,
          total_variance: 0.05,
          controls,
        },
        ...overrides,
      }, {key: "open_tills", title: "Open tills", count: 1, severity: "block", action: "", items: [{source: "outlet", session: "POS-OPE-TEST-0001", outlet: "Grill Room POS", user_name: "Test Cashier"}]}],
    })
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Grand%20Plaza"]}>
          <Routes>
            <Route path="/assistant" element={<Prompt />} />
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => expect(host.textContent).toContain(t("Accounting GL control tie-out")))
  }

  function Prompt() { return <output>{useLocation().state?.prompt}</output> }

  it.each([
    [undefined, [], "balanced"], ["3", [], "explained"], ["1a", [], "unverified"],
    ["2", ["merge_queued", "open_till"], "pending_till"], ["2", ["merge_queued"], "pending_merge"],
    ["2-hard", [], "merge_failed"], ["1b", ["open_till"], "variance"],
    [undefined, ["open_till"], "pending_till"], [undefined, ["merge_failed"], "merge_failed"],
  ] as const)("classifies %s %j as %s", (category, reasons, expected) => {
    const balanced = ["balanced", "explained"].includes(expected)
    expect(tieOutState({...explainedCutoff(), category, status: balanced ? "Balanced" : "Variance",
      in_balance: balanced, variance_kind: "timing", reconciling_items: reasons.map(reason => ({reason}))})).toBe(expected)
  })

  it.each([true, false])("verifies the executive GL badge against the detail evidence (complete=%s)", async complete => {
    const tieout = openTillTieOut()
    if (!complete) tieout.controls.pop()
    rpc.mockReset().mockResolvedValue({
      audit: "AUDIT-TEST", run: {status: "Completed with Warnings"}, has_pack: true,
      pack: {business_date: "2026-11-24", statistics: {occupancy_pct: 75},
        reports: [{key: "trial_balance", title: "Trial balance"}], gl_control_tieout: tieout},
    })
    await act(async () => root.render(<MemoryRouter><AuditPackView audit="AUDIT-TEST" /></MemoryRouter>))
    const badge = [...host.querySelectorAll("span")].find(el => el.textContent?.startsWith("GL control · "))
    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')
    if (complete) {
      expect(card?.getAttribute("data-tieout-state")).toBe("pending_till")
      expect(card?.querySelector(".text-warning-ink")?.textContent).toContain("Pending till close")
    } else {
      expect(card).toBeNull()
    }
    expect(badge?.textContent).toBe(complete ? "GL control · Pending till close" : "GL control · Not verified")
    expect(badge?.classList.contains("text-warning-ink")).toBe(true)
  })

  it("ignores null reconciling items in a saved variance pack", async () => {
    rpc.mockReset().mockResolvedValue({
      audit: "AUDIT-TEST", run: {status: "Completed with Warnings"}, has_pack: true,
      pack: {business_date: "2026-11-24", reports: [{key: "trial_balance", title: "Trial balance"}],
        gl_control_tieout: {...openTillTieOut(), reconciling_items: [null]}},
    })
    await act(async () => root.render(<MemoryRouter><AuditPackView audit="AUDIT-TEST" /></MemoryRouter>))
    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')
    expect(card?.getAttribute("data-tieout-state")).toBe("variance")
    expect(card?.querySelector('[aria-label="Cause of the difference"]')).toBeNull()
  })

  it("renders a French session's action in the active German Desk language", async () => {
    await ensureDictionary("de")
    setLang("de")
    const key = "Close the outlet till named below. Its bills then post to the general ledger and the control account balances."
    const french = "Fermez la caisse du point de vente indiquée ci-dessous. Ses tickets seront alors comptabilisés au grand livre et le compte de contrôle sera équilibré."
    await renderVarianceCheck({summary: openTillTieOut(), action: french, action_key: key})
    expect(t(key)).toMatch(/^Schließen Sie/)
    expect(host.textContent).toContain(t(key))
    expect(host.textContent).not.toContain(french)
    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(card.textContent).not.toMatch(/Accounting GL Control Tie-Out|Tolerance|Control bucket/)
    expect(card.textContent).toContain("Abstimmung der Hauptbuchkontrollkonten")
    expect(card.textContent).toContain("Toleranz UGX 0")
    expect([...card.querySelectorAll("thead th")].map(th => th.textContent)).toEqual([
      "Kontengruppe", "Nebenbuch", "Hauptbuch", "Abweichung", "Status",
    ])
    expect([...card.querySelectorAll("tbody tr td:first-child > :first-child")].map(el => el.textContent)).toEqual([
      "Gästebuchhaltung", "Erhaltene Gästeanzahlungen", "Verrechnungskonto der Gästebuchhaltung",
      "Zimmererlöse und Steuern", "Debitorenforderungen",
    ])
  })

  it("assigns actions independently to failed and queued closings", async () => {
    const summary = {...openTillTieOut(), category: "2-hard" as const, reconciling_items: [
      {reason: "merge_failed", pos_closing_entry: "CLOSE-FAILED"},
      {reason: "merge_queued", pos_closing_entry: "CLOSE-QUEUED"},
    ]}
    await renderVarianceCheck({summary, category: "2-hard"})
    const rows = [...host.querySelectorAll('[aria-label="Cause of the difference"] li')]
    expect(rows.map(row => row.textContent)).toEqual([
      expect.stringMatching(/CLOSE-FAILED.*Retry the POS merge/),
      expect.stringMatching(/CLOSE-QUEUED.*Wait for the POS merge/),
    ])
  })

  it.each([
    ["open_till", "consolidated_after_as_of_date"],
    ["merge_queued", "consolidated_after_as_of_date"],
    ["merge_failed", "merge_queued"],
  ])("includes only the evidence for %s in the assistant prompt", async (reason, otherReason) => {
    const summary = {...openTillTieOut(), reconciling_items: [
      {reason, pos_invoice: "BILL-ACTION", till: "TILL-ACTION", pos_closing_entry: "CLOSE-ACTION"},
      {reason: otherReason, pos_invoice: "BILL-OTHER", till: "TILL-OTHER", pos_closing_entry: "CLOSE-OTHER"},
    ]}
    await renderVarianceCheck({summary})
    const heading = [...host.querySelectorAll("h3")].find(el => el.textContent?.includes("Accounting GL control tie-out"))!
    const ask = [...heading.parentElement!.parentElement!.querySelectorAll("button")].find(b => b.textContent?.includes("Ask"))!
    await act(async () => ask.click())
    const prompt = host.querySelector("output")?.textContent
    expect(prompt).toContain("BILL-ACTION")
    expect(prompt).toContain(reason === "open_till" ? "TILL-ACTION" : "CLOSE-ACTION")
    expect(prompt).not.toContain("-OTHER")
  })

  it("shows posted-invoice guidance for a legacy check saved with the generic accounting action", async () => {
    await renderVarianceCheck({summary: {...openTillTieOut(), category: undefined, variance_kind: "timing",
      reconciling_items: [{reason: "consolidated_after_as_of_date", sales_invoice: "SI-LATE"}]}})
    expect(host.textContent).toContain("Review the invoice posted after cutoff")
    expect(host.textContent).not.toContain("Reconcile the control account variance in Accounting before closing the business date.")
  })

  it("directs a completed merge to the posted sales invoice", async () => {
    const summary = {...openTillTieOut(), reconciling_items: [{reason: "consolidated_after_as_of_date", sales_invoice: "SI-LATE"}]}
    await renderVarianceCheck({summary, category: "2"})
    expect(tieOutState(summary)).not.toBe("pending_merge")
    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(card.textContent).toContain("Review the invoice posted after cutoff")
    expect(card.textContent).toContain("SI-LATE")
    expect(host.textContent).not.toContain("Wait for the POS merge")
  })

  it.each([true, false])("names both entries on failed merges (redacted %s)", async redacted => {
    const item = {reason: "merge_failed", pos_opening_entry: "POS-OPE-1", pos_closing_entry: "POS-CLO-1"}
    const summary = {...(redacted ? {status: "Variance"} : openTillTieOut()), category: "2-hard", reconciling_items: [item]}
    await renderVarianceCheck({summary, category: "2-hard"})
    const strip = host.querySelector('[aria-label="Cause of the difference"]')!
    expect(strip.textContent).toMatch(/POS Opening Entry\s*[:·]?\s*POS-OPE-1/)
    expect(strip.textContent).toMatch(/POS Closing Entry\s*[:·]?\s*POS-CLO-1/)
  })

  it("deep-links an opening entry without a till alias", async () => {
    vi.stubGlobal("kamra_erp_pos_url", "/pos")
    const summary = {...openTillTieOut(), reconciling_items: [{reason: "open_till", pos_opening_entry: "POS-OPE-REF"}]}
    await renderVarianceCheck({summary})
    expect(host.querySelector('[aria-label="Cause of the difference"] a')?.getAttribute("href")).toBe("/pos/open-entries?entry=POS-OPE-REF")
  })

  it("shows operational cutoff references to a cashier without amounts", async () => {
    const summary = {category: 3, status: "Balanced", in_balance: true, figures_hidden: true, reconciliation: "explained",
      reconciled_timing: {proof: "P", items: [{pos_invoice: "POS-REDACTED", pos_opening_entry: "OPEN-3", pos_closing_entry: "CLOSE-3"}]}}
    await renderVarianceCheck({summary, category: 3, count: 0, items: []})
    const card = host.querySelector('[data-tieout-state="explained"]')!
    expect(card.textContent).toContain("Control Tie-Out: Balanced")
    expect(card.textContent).toContain("Explained cutoff")
    for (const id of ["POS-REDACTED", "OPEN-3", "CLOSE-3"]) expect(card.querySelector("details")?.textContent).toContain(id)
    expect(card.textContent).not.toMatch(/Amount|Tolerance|Subledger|Accounting GL minus/)
  })

  it("asks for configuration help for an unverified zero-count block", async () => {
    await renderVarianceCheck({summary: null, category: "1a", unverified: true, count: 0, items: []})
    const heading = [...host.querySelectorAll("h3")].find(el => el.textContent?.includes("Accounting GL control tie-out"))!
    const block = heading.parentElement!.parentElement!
    expect(block.textContent).toMatch(/control account mappings/i)
    expect(block.textContent).not.toContain("manual journal entries")
    const ask = [...block.querySelectorAll("button")].find(b => b.textContent?.includes("Ask"))!
    await act(async () => ask.click())
    expect(host.textContent).toMatch(/2026-11-24.*verif/i)
    expect(host.textContent).not.toContain("unexplained variance")
  })

  it("explains a pending merge approval after the till has closed", async () => {
    await renderVarianceCheck({category: "2", can_override_gl_variance: true, approvable: true,
      summary: {...openTillTieOut(), reconciling_items: [{reason: "merge_queued"}]}})
    expect(host.textContent).toMatch(/until the POS merge finishes.*10 characters/)
    expect(host.textContent).not.toContain("until the till closes")
  })

  it("places amber timing evidence above the control rows and opens an evidence-specific assistant prompt", async () => {
    vi.stubGlobal("kamra_erp_pos_url", "/pos")
    const summary = openTillTieOut()
    await renderVarianceCheck({summary, category: "2", can_override_gl_variance: true})
    const card = host.querySelector('[data-tieout-state="pending_till"]')!
    expect(card.className).toContain("border-warning-line")
    expect(card.innerHTML).not.toContain("danger-")
    expect(card.textContent).toContain("Control Tie-Out: Pending till close")
    expect(card.querySelector("tr[data-control-key=guest_ledger_clearing]")?.textContent).toMatch(/-60,000.*Pending till close/)
    const strip = card.querySelector('[role=region][aria-label="Cause of the difference"]')!
    expect(strip.compareDocumentPosition(card.querySelector("table")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(strip.textContent).toContain("POS-OPE-TEST-0001 · Grill Room POS · held by Test Cashier · INV-TEST-0001")
    expect(strip.querySelector(".tabular-nums")?.textContent).toContain("60,000")
    expect(strip.querySelector("a")?.getAttribute("href")).toBe("/pos/open-entries?entry=POS-OPE-TEST-0001")
    expect([...strip.querySelectorAll("bdi")].map(e => e.textContent)).toEqual(expect.arrayContaining(["INV-TEST-0001","POS-OPE-TEST-0001"]))
    const heading = [...host.querySelectorAll("h3")].find(e => e.textContent?.includes("Accounting GL control tie-out"))!
    expect(heading.innerHTML).toMatch(/warning|amber/)
    expect(host.textContent).not.toContain("Verify any unposted invoices")
    const ask = [...heading.parentElement!.parentElement!.querySelectorAll("button")].find(b => b.textContent?.includes("Ask"))!
    await act(async () => ask.click())
    expect(host.textContent).toMatch(/INV-TEST-0001.*POS-OPE-TEST-0001.*Do not suggest journal entries\./)
  })

  it.each([["2-hard", "merge_failed"], ["1b", "variance"]] as const)("shows the correct resolution for %s", async (category, state) => {
    const summary = {...openTillTieOut(), category, reconciling_items: [{reason: state}]}
    await renderVarianceCheck({summary, category, can_override_gl_variance: true, approvable: category === "1b"})
    expect(host.querySelector(`[data-tieout-state="${state}"]`)?.className).toContain("border-danger")
    expect(host.textContent).toContain(category === "1b" ? "Reconcile the ledger variance in Accounting" : "Retry the POS merge")
    const heading = [...host.querySelectorAll("h3")].find(e => e.textContent?.includes("Accounting GL control tie-out"))!
    expect(Boolean(heading.parentElement!.parentElement!.querySelector('input[placeholder="Reason"]'))).toBe(category === "1b")
  })

  it("prints proved sales invoices inside the green disclosure", async () => {
    const summary: ControlTieOutSummary = explainedCutoff()
    summary.reconciled_timing!.items[0] = {pos_invoice:"P1", sales_invoice:"SALE1", amount:60000, reason:"consolidated_after_as_of_date"}
    await act(async () => root.render(<ControlTieOutCard tieout={summary} saved />))
    expect(host.querySelector("[data-tieout-state=explained]")?.textContent).toContain("Explained cutoff")
    expect(host.querySelector("details[open]")?.textContent).toContain("SALE1")
  })

  it("localizes the pending card in Arabic", async () => {
    await ensureDictionary("ar")
    setLang("ar")
    await act(async () => root.render(<ControlTieOutCard tieout={openTillTieOut()} />))
    expect(host.textContent).not.toMatch(/Pending till close|Timing only|Balanced|Variance|Subledger/)
  })

  it("ships translated operational labels with matching placeholders", () => {
    const dictionaries = import.meta.glob<Record<string,string>>("../src/i18n/locales/*.json", {eager:true, import:"default"})
    expect(Object.keys(dictionaries)).toHaveLength(8)
    const fixes = ["pending_till", "pending_merge", "merge_failed", "unverified", "posted_cutoff"].map(state => CHECK_FIXES[`gl_control_tieout:${state}`])
    const guidance = fixes.flatMap(fix => [fix.why, ...fix.steps.map(step => step.text), ...(fix.override ? [fix.override] : []), fix.ask(1, "2026-11-24")])
    for (const dict of Object.values(dictionaries)) for (const key of [...guidance, CHECK_FIXES.gl_control_tieout.ask(1, "2026-11-24"),
      "POS Opening Entry", "POS Closing Entry", "Posted after cutoff", "held by {name}", "Timing only. It clears when the till closes and its bills post.", "Timing only. It clears when the POS merge finishes.",
      "The POS merge failed. Retry it; the difference then clears.","Balanced","Variance","Subledger","Accounting GL","Control Tie-Out: Balanced","Control Tie-Out: Not verified","Control Tie-Out: Variance ({amount})","Control Tie-Out: {state} ({amount})","Pending till close","Pending POS merge","POS consolidation failed","Explained cutoff","Cause of the difference","Accounting GL minus subledger"]) {
      expect(dict[key], key).toBeTruthy()
      expect(dict[key]).not.toBe(key)
      expect(dict[key]).not.toMatch(FORBIDDEN_VENDOR_RE)
      expect(dict[key].match(/\{\w+\}/g)?.sort()).toEqual(key.match(/\{\w+\}/g)?.sort())
    }
  })
})
