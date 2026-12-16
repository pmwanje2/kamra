// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { AuditPackView, ControlTieOutCard } from "../src/screens/AuditPack"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"
import { adoptUiLocale } from "../src/lib/money"
import { StructuredPack } from "../src/components/audit-pack/StructuredPack"
import { askVars, fixFor } from "../src/lib/eodFixes"
import { t } from "../src/lib/i18n"
import { completeTieOut, unmatchedVouchers, erpVoucherUrl, type Check } from "../src/lib/eod"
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

it("accepts a billion-scale cent variance", () => {
  const controls = makeControls({guest_ledger: {subledger: 5_000_000_000.01, gl: 5_000_000_000, variance: -0.01, status: "Balanced"}})
  expect(completeTieOut({controls, currency: "UGX", precision: 2, status: "Balanced", in_balance: true,
    tolerance: 0.01, total_variance: 0.01})).toBe(true)
})

it.each([50, -50])("checks signed GL variance %i against GL less subledger", variance => {
  const controls = makeControls({guest_ledger_clearing: {subledger: 50, gl: 0, variance, status: "Variance"}})
  expect(completeTieOut({controls, status: "Variance", in_balance: false, tolerance: 0.01, total_variance: 50})).toBe(variance === -50)
})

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

it("verifies the open till and the cutoff explained by its consolidation", () => {
  expect(completeTieOut(openTillTieOut())).toBe(true)
  expect(completeTieOut(explainedCutoff())).toBe(true)
  expect(completeTieOut({...explainedCutoff(), category: "3"})).toBe(true)
})

it.each([{fingerprint: ""}, {fingerprint: "other"}, {proof: "X"}, {amount: 59999}, {amount: -60000}])(
  "rejects invalid cutoff evidence %o", fields => {
    const payload = explainedCutoff()
    Object.assign(payload.reconciled_timing, fields)
    expect(completeTieOut(payload)).toBe(false)
  })

it.each([null, {}, [null], [1], ["invoice"], [[]]].map(items => ({items})))(
  "rejects malformed explained cutoff items $items", ({items}) => {
    const payload = explainedCutoff()
    Object.assign(payload.reconciled_timing, {items})
    expect(completeTieOut(payload)).toBe(false)
  })

it.each([
  {unexplained_variance: null}, {timing_variance: null}, {unexplained_variance: 100}, {unexplained_variance: 0.49}, {unexplained_variance: -0.49}, {unexplained_variance: false}, {unexplained_variance: NaN},
  {unexplained_variance: "0"}, {timing_variance: 1}, {timing_variance: 60000},
  {timing_variance: true}, {timing_variance: Infinity}, {timing_variance: "-60000"},
])("rejects contradictory or nonnumeric cutoff components %o", fields => {
  const payload = explainedCutoff()
  Object.assign(payload, fields)
  expect(completeTieOut(payload)).toBe(false)
})

it.each([[], [{}], [{amount: 1}], [{amount: true}], [{amount: NaN}], [{amount: 1e309}],
  [{amount: "60000"}]].map(items => ({items})))("rejects unsubstantiated invoice amounts %o", ({items}) => {
  const payload = explainedCutoff()
  Object.assign(payload.reconciled_timing, {items})
  expect(completeTieOut(payload)).toBe(false)
})

it.each([{timing_variance: -60000.49, unexplained_variance: 0},
  {timing_variance: -60000.49, unexplained_variance: -0},
  {timing_variance: undefined, unexplained_variance: undefined}, {}])("reconciles each invoice in UGX minor units %o", fields => {
  const payload = explainedCutoff()
  const [invoice] = payload.reconciled_timing.items
  payload.reconciled_timing.items = [{...invoice, amount: 20000.49}, {...invoice, amount: 40000.49}]
  Object.assign(payload, fields)
  expect(completeTieOut(payload)).toBe(true)
})

const limit = Number.MAX_SAFE_INTEGER
it.each([
  {precision: 0, amounts: JSON.parse("[9007199254740993,-9007199254740992,60000]") as number[], valid: false},
  {precision: 0, amounts: [1 - limit, limit, 59999], valid: false},
  {precision: 0, amounts: [limit - 1, 1, 1 - limit, 59999], valid: false},
  {precision: 0, amounts: [1 - limit, -1, limit - 1, 60001], valid: false},
  {precision: 0, amounts: [limit - 1, 1 - limit, 60000], valid: true},
  {precision: 2, amounts: [1e14, -1e14, 60000], valid: false},
])("checks invoice and running total bounds in minor units %o", ({precision, amounts, valid}) => {
  const payload = explainedCutoff()
  payload.precision = precision
  const [invoice] = payload.reconciled_timing.items
  payload.reconciled_timing.items = amounts.map(amount => ({...invoice, amount}))
  expect(completeTieOut(payload)).toBe(valid)
})

it("accepts an explained cutoff with omitted items", () => {
  const payload = explainedCutoff()
  Reflect.deleteProperty(payload.reconciled_timing, "items")
  expect(completeTieOut(payload)).toBe(true)
})

it("rejects an oversized JSON timing amount", () => {
  const payload = explainedCutoff()
  payload.reconciled_timing.amount = JSON.parse("1e309")
  expect(completeTieOut(payload)).toBe(false)
})

it.each([
  ["\ufeff", "\ufeff", false], ["\u0085", "\u0085", false],
  [" \u0085\ufeff\u001c", " \u0085\ufeff\u001c", false],
  ["\u0085fp", "\u0085fp", true], ["\u0085fp", "fp", false],
] as const)("checks cutoff fingerprint %j against %j", (fingerprint, proofFingerprint, valid) => {
  const payload = explainedCutoff()
  payload.fingerprint = fingerprint
  payload.reconciled_timing.fingerprint = proofFingerprint
  expect(completeTieOut(payload)).toBe(valid)
})

it("rejects an explained cutoff with a second bucket in variance", () => {
  const payload = explainedCutoff()
  Object.assign(payload.controls[0], {subledger_balance: 250, gl_balance: 251, variance: 1, status: "Variance"})
  payload.total_variance += 1
  expect(completeTieOut(payload)).toBe(false)
})

it.each([{ok: false}, {total_variance: 0.01}])("rejects contradictory balanced GL summary %o", fields => {
  expect(completeTieOut({controls: makeControls(), status: "Balanced", in_balance: true,
    tolerance: 0.01, total_variance: 0, ...fields})).toBe(false)
})

describe("P40 Subledger-to-GL Control Tie-Out UI (AuditPack & EndOfDayWizard)", () => {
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

  describe("unmatched vouchers", () => {
    beforeEach(() => { rpc.mockResolvedValue({}) })
    const receipt = {
      voucher_type: "Payment Entry", voucher_no: "ACC-PAY-2026-00024", amount: 300000,
      party: "Benjamin", posting_date: "2026-12-15", reason: "unlinked_payment_entry",
    }
    const controls = makeControls({guest_advance_received: {subledger: 0, gl: 300000, variance: 300000, status: "Variance"}})
    const summary = {
      status: "Variance", in_balance: false, category: "1b" as const, total_variance: 300000,
      currency: "UGX", precision: 0, tolerance: 0,
      controls: controls.map(row => row.key === "guest_advance_received"
        ? {...row, unmatched_vouchers: [receipt, receipt], unmatched_vouchers_truncated: true} : row),
    }

    it("inherits control identity, prefers summary evidence and deduplicates by tuple", () => {
      expect(unmatchedVouchers(null)).toEqual([])
      expect(unmatchedVouchers({controls})).toEqual([])
      expect(unmatchedVouchers(summary)).toEqual([{...receipt, bucket_key: "guest_advance_received",
        bucket_label: "Guest Advance Received", account: "Guest Advance Received - GP"}])
      const other = {...receipt, bucket_key: "deposit"}
      const list = [other, {...other, reason: "voucher_amount_mismatch"}, {...other, bucket_key: "advance"},
        {...other, voucher_type: "Journal Entry"}, {...other, voucher_no: "PAY-2"}]
      expect(unmatchedVouchers({...summary, unmatched_vouchers: [
        ...list, other,
        {...other, voucher_no: "PAY-BAD-REASON", reason: "unexpected_reason"},
        {...other, voucher_no: "PAY-BAD-PARTY", party: {} as unknown as string},
        {...other, voucher_no: "PAY-BAD-ACCT", account: [] as unknown as string},
      ]})).toEqual(list)
    })

    it("allows only known voucher routes and encodes the identifier", () => {
      for (const type of ["Journal Entry", "Payment Entry", "Sales Invoice", "POS Invoice", "Purchase Invoice"]) {
        expect(erpVoucherUrl(type, " A/B ?# ")).toBe("/app/" + type.toLowerCase().replace(" ", "-") + "/A%2FB%20%3F%23")
      }
      for (const type of ["javascript:alert(1)", "__proto__", "constructor", "File", undefined])
        expect(erpVoucherUrl(type, "A")).toBeNull()
      expect(erpVoucherUrl("Payment Entry", " ")).toBeNull()
      expect(erpVoucherUrl("Payment Entry", "..")).toBeNull()
    })

    it("shows a linked receipt, localized causes, amount, truncation and folio guidance", async () => {
      const extras = ["manual_journal_entry", "voucher_amount_mismatch", "unlinked_gl_posting"].map(reason =>
        ({...receipt, reason, voucher_type: "Unknown", voucher_no: reason}))
      const tieout = {...summary, unmatched_vouchers: [{...receipt, account: "Advance Received - THI"}, ...extras]}
      await act(async () => root.render(<ControlTieOutCard actions tieout={tieout} />))
      const table = host.querySelector('table[aria-label="Unmatched accounting vouchers"]')
      expect(Array.from(table!.querySelectorAll("th"), cell => cell.textContent)).toEqual(
        ["Voucher", "Date", "Party", "Control account", "Cause", "Amount"])
      expect(table!.querySelectorAll("a")).toHaveLength(1)
      expect(table!.querySelector("a")?.getAttribute("href")).toBe("/app/payment-entry/" + receipt.voucher_no)
      for (const value of ["Benjamin", "2026-12-15", "Advance Received - THI", "Unlinked direct receipt",
        "Manual journal entry", "Amount mismatch", "Unlinked GL posting", "UGX", "300,000", "↗"])
        expect(table!.textContent).toContain(value)
      expect(host.textContent).toMatch(/folio link/)
      expect(host.textContent).toMatch(/Only some unmatched vouchers/)
    })

    it("retains the evidence once without links in saved cards and structured print", async () => {
      for (const view of [<ControlTieOutCard saved tieout={summary} />,
        <StructuredPack selected={3} p={{version: 3, gl_control_tieout: summary, currency: "UGX"}}
          printedBy="Audit" renderGL={() => null} />]) {
        await act(async () => root.render(view))
        expect(host.textContent?.split(receipt.voucher_no)).toHaveLength(2)
        expect(host.querySelector('a[href*="payment-entry"]')).toBeNull()
        expect(host.textContent).toContain("Benjamin")
      }
    })

    it("withholds evidence for operational, restricted and unverified checks", async () => {
      for (const data of [{...openTillTieOut(), controls: undefined}, {...summary, status: "Unverified"},
        {...explainedCutoff(), figures_hidden: true, controls: undefined}, {...summary, figures_hidden: true}]) {
        await act(async () => root.render(<ControlTieOutCard actions tieout={{...data, unmatched_vouchers: [receipt]}} />))
        expect(host.textContent).not.toContain(receipt.voucher_no)
      }
    })

    it("includes exact voucher numbers in Ask Eve and keeps the old fallback", () => {
      const prompt = (check: Check) => t(fixFor(check).ask(1, "2026-12-16"), askVars(check, "2026-12-16", 1))
      const check: Check = {key: "gl_control_tieout", count: 1, title: "", severity: "block", items: [], action: "", summary}
      expect(prompt(check)).toContain(receipt.voucher_no)
      expect(prompt({...check, summary: {...summary, controls}})).toContain("List the vouchers behind each")
    })
  })

  it.each(["balanced", "external-parked"] as const)("renders a saved gate-only %s decision without a fabricated ledger table", async decision => {
    rpc.mockResolvedValue({})
    const balanced = decision === "balanced"
    const summary = {gate_only_decision: decision, close_gate: {status: balanced ? "Balanced" : "Unverified",
      voucher_exceptions: balanced ? ["INV-451"] : []}}
    await act(async () => root.render(<ControlTieOutCard saved tieout={summary as Parameters<typeof ControlTieOutCard>[0]["tieout"]} />))
    expect(host.textContent).toContain(balanced ? "Accounting GL control balances agree." : "Accounting is kept in external books.")
    expect(host.textContent).not.toContain("could not be verified")
    expect(host.querySelector("table")).toBeNull()
    if (balanced) expect(host.querySelector("details")?.textContent).toContain("INV-451")
    else expect(host.textContent).not.toContain("Balanced")
  })

  it.each(["balanced", "external-parked"] as const)("shows the saved %s outcome in the executive header and card", async decision => {
    const balanced = decision === "balanced"
    const label = balanced ? "Accounting GL control balances agree." : "Accounting is kept in external books."
    rpc.mockResolvedValue({
      audit: "GATE-ONLY", has_pack: true, run: {status: "Completed", business_date: "2026-11-24"},
      pack: {business_date: "2026-11-24", statistics: {occupancy_pct: 75},
        reports: [{key: "trial_balance"}], ledger_balances: {ledgers: []},
        gl_control_tieout: {gate_only_decision: decision, close_gate: {status: balanced ? "Balanced" : "Unverified"}}},
    })
    await act(async () => root.render(<MemoryRouter><AuditPackView audit="GATE-ONLY" /></MemoryRouter>))
    expect(host.querySelector('[data-testid="gl-control-tieout-card"]')?.textContent).toContain(label)
    expect(host.textContent).toContain("75%")
    expect(host.textContent).toContain(`GL control · ${label}`)
  })

  it.each([
    ["1b", "Variance", "Variance — action required"],
    ["2", "Variance", "Variance — action required"],
    ["2-hard", "Variance", "Variance — action required"],
    ["1a", "Unverified", "Evidence check needed"],
  ] as const)("aligns the executive header with ControlTieOutCard when Gate 1 is balanced and Gate 2 blocks (%s)", async (blockedCategory, gateStatus, expectedLabel) => {
    rpc.mockResolvedValue({
      audit: "GATE2-BLOCK", has_pack: true, run: {status: "Completed", business_date: "2026-11-24"},
      pack: {
        business_date: "2026-11-24",
        statistics: {occupancy_pct: 75},
        reports: [{key: "trial_balance"}],
        ledger_balances: {ledgers: []},
        gl_control_tieout: {
          status: "Balanced",
          in_balance: true,
          currency: "USD",
          precision: 2,
          tolerance: 0.01,
          total_variance: 0,
          controls: makeControls(),
          blocked_category: blockedCategory,
          close_gate: {status: gateStatus, category: blockedCategory},
        },
      },
    })
    await act(async () => root.render(<MemoryRouter><AuditPackView audit="GATE2-BLOCK" /></MemoryRouter>))
    expect(host.querySelector('[data-testid="gl-control-tieout-card"]')?.textContent).toContain(expectedLabel)
    expect(host.textContent).toContain(`GL control · ${expectedLabel}`)
    expect(host.textContent).not.toContain("GL control · Balanced")
  })

  it("AuditPackView (TrialBalance) renders Control Tie-Out: Balanced with 5 rows formatted at 3dp KWD", async () => {
    adoptUiLocale({ currency: "KWD", currency_symbol: "KD ", locale: "en-GB", decimals: 3 })
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.night_audit_pack") {
        return {
          audit: "AUDIT-2026-11-24-KWD",
          run: { name: "AUDIT-2026-11-24-KWD", status: "Completed", business_date: "2026-11-24" },
          has_pack: true,
          can_rebuild: true,
          pack: {
            property_name: "Kuwait Grand",
            currency: "KWD",
            currency_symbol: "KD ",
            business_date: "2026-11-24",
            generated_at: "2026-11-25 03:00",
            reports: [{ key: "trial_balance", title: "Trial balance" }],
            ledger_balances: { ledgers: [], total_debit: 0, total_credit: 0, in_balance: true },
            revenue_by_transaction_code: { rows: [] },
            gl_control_tieout: {
              ok: true,
              status: "Balanced",
              in_balance: true,
              property: "Kuwait Grand",
              company: "Kuwait Hospitality Co",
              currency: "KWD",
              precision: 3,
              tolerance: 0.001,
              business_date: "2026-11-24",
              total_variance: 0,
              controls: makeControls(),
            },
          },
        }
      }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/audit-pack/AUDIT-2026-11-24-KWD"]}>
          <AuditPackView audit="AUDIT-2026-11-24-KWD" />
        </MemoryRouter>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="gl-control-tieout-card"]')).not.toBeNull()
    })

    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(card.textContent).toContain("Accounting GL Control Tie-Out")
    expect(card.textContent).toContain("Control Tie-Out: Balanced")
    expect(card.textContent).toContain("Guest Ledger")
    expect(card.textContent).toContain("Guest Advance Received")
    expect(card.textContent).toContain("Guest Ledger Clearing")
    expect(card.textContent).toContain("Room & Tax Revenue")
    expect(card.textContent).toContain("City Ledger AR")
    // 3dp KWD formatting
    expect(card.textContent).toContain("125.500")
    expect(card.textContent).toContain("40.125")
    expect(card.textContent).toContain("12.375")
    expect(card.textContent).toContain("0.000")
    expect(card.textContent).toContain("KD 0.001")
    // 100% Maximus white-label
    expect(card.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)
  })

  it("AuditPackView (TrialBalance) renders 0dp UGX Variance, Unverified state, and omits card when redacted", async () => {
    adoptUiLocale({ currency: "UGX", currency_symbol: "UGX ", locale: "en-GB", decimals: 0 })
    const makePackResponse = (tieout: Record<string, unknown> | null | undefined) => ({
      audit: "AUDIT-2026-11-24-UGX",
      run: { name: "AUDIT-2026-11-24-UGX", status: "Completed with Warnings", business_date: "2026-11-24" },
      has_pack: true,
      can_rebuild: true,
      pack: {
        property_name: "Kampala Grand",
        currency: "UGX",
        currency_symbol: "UGX ",
        business_date: "2026-11-24",
        generated_at: "2026-11-25 03:00",
        reports: [{ key: "trial_balance", title: "Trial balance" }],
        ledger_balances: { ledgers: [], total_debit: 0, total_credit: 0, in_balance: true },
        revenue_by_transaction_code: { rows: [] },
        ...(tieout !== undefined ? { gl_control_tieout: tieout } : {}),
      },
    })

    // 1. UGX Variance (0dp: UGX 1, never 1.00)
    rpc.mockReset().mockResolvedValue(
      makePackResponse({
        ok: true,
        status: "Variance",
        in_balance: false,
        currency: "UGX",
        precision: 0,
        tolerance: 0,
        business_date: "2026-11-24",
        total_variance: 1,
        controls: makeControls({
          guest_ledger: { subledger: 250000, gl: 250000, ple: 250000, variance: 0, status: "Balanced" },
          guest_advance_received: { subledger: 100000, gl: 100000, ple: 100000, variance: 0, status: "Balanced" },
          guest_ledger_clearing: { subledger: 50000, gl: 49999, ple: 0, variance: -1, status: "Variance" },
          room_tax_revenue: { subledger: 200000, gl: 200000, ple: 0, variance: 0, status: "Balanced" },
          city_ledger_ar: { subledger: 300000, gl: 300000, ple: 300000, variance: 0, status: "Balanced" },
        }),
      }),
    )

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/audit-pack/UGX-VAR"]}>
          <AuditPackView key="ugx-var" audit="UGX-VAR" />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="gl-control-tieout-card"]')).not.toBeNull()
    })
    const varCard = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(varCard.textContent).toContain("Control Tie-Out: Variance (UGX 1)")
    expect(varCard.textContent).toContain("49,999")
    expect(varCard.textContent).not.toContain("49,999.00")
    expect(varCard.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)

    // 2. Unverified state (fail-closed amber card, never Balanced)
    rpc.mockReset().mockResolvedValue(
      makePackResponse({
        ok: false,
        status: "Unverified",
        in_balance: false,
        currency: "UGX",
        precision: 0,
        tolerance: 0,
        business_date: "2026-11-24",
        total_variance: 0,
        reason: "Required control accounts are not configured on the company.",
        controls: [],
      }),
    )
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/audit-pack/UGX-UNV"]}>
          <AuditPackView key="ugx-unv" audit="UGX-UNV" />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.textContent).toContain("Control Tie-Out: Not verified")
    })
    expect(host.textContent).toContain("Required control accounts are not configured on the company.")
    expect(host.textContent).not.toContain("Control Tie-Out: Balanced")

    // 3. Redacted / non-ERP pack (no gl_control_tieout section) -> card omitted
    rpc.mockReset().mockResolvedValue(makePackResponse(undefined))
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/audit-pack/UGX-NONE"]}>
          <AuditPackView key="ugx-none" audit="UGX-NONE" />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.textContent).toContain("Trial balance")
    })
    expect(host.querySelector('[data-testid="gl-control-tieout-card"]')).toBeNull()
  })

  it("EndOfDayWizard renders USD variance blocker card, disables Close, and enforces >=10 char override note", async () => {
    adoptUiLocale({ currency: "USD", currency_symbol: "$", locale: "en-GB", decimals: 2 })
    const varianceControls = makeControls({
      guest_ledger: { subledger: 400, gl: 400, ple: 400, variance: 0, status: "Balanced" },
      guest_advance_received: { subledger: 150, gl: 150, ple: 150, variance: 0, status: "Balanced" },
      guest_ledger_clearing: { subledger: 80, gl: 79.95, ple: 0, variance: -0.05, status: "Variance" },
      room_tax_revenue: { subledger: 320, gl: 320, ple: 0, variance: 0, status: "Balanced" },
      city_ledger_ar: { subledger: 500, gl: 500, ple: 500, variance: 0, status: "Balanced" },
    })

    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return {
          property: "Grand Plaza",
          property_name: "Grand Plaza",
          currency: "USD",
          currency_symbol: "$",
          business_date: "2026-11-24",
          server_date: "2026-11-24",
          server_time: "23:15",
          property_now: "2026-11-24 23:15",
          require_cashier_pin: 0,
          blind_count: 0,
          high_balance_threshold: 0,
          auto_audit_with_blockers: "Hold and alert",
          reports: [],
          audit: "AUDIT-2026-11-24-Grand Plaza",
          ran: false,
          status: "Draft",
          current_step: 4,
          acknowledgements: [],
          steps: [],
          sessions: [],
          checks: [
            {
              key: "gl_control_tieout",
              title: "Accounting GL control tie-out",
              severity: "block",
              count: 1,
              unverified: false,
              can_override_gl_variance: true,
              items: [varianceControls[2]],
              action: "Reconcile the control account variance in Accounting before closing the business date.",
              resolve: "/end-of-day",
              summary: {
                ok: true,
                status: "Variance",
                in_balance: false,
                property: "Grand Plaza",
                company: "Grand Plaza LLC",
                currency: "USD",
                precision: 2,
                tolerance: 0.01,
                business_date: "2026-11-24",
                total_variance: 0.05,
                controls: varianceControls,
              },
            },
          ],
        }
      }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Grand%20Plaza"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="gl-control-tieout-card"]')).not.toBeNull()
    })
    expect(host.textContent).toContain("Control Tie-Out: Variance ($0.05)")
    expect(host.textContent).toContain("Guest Ledger Clearing")
    expect(host.textContent).toContain("79.95")
    expect(host.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)

    // Close button MUST be disabled while gl_control_tieout blocks
    const closeBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Close 24 Nov 2026"),
    )
    expect(closeBtn).toBeDefined()
    expect(closeBtn!.disabled).toBe(true)

    // Override button stays disabled for short reason (< 10 chars) and enables at >= 10 chars
    const reasonInput = host.querySelector<HTMLInputElement>('input[placeholder="Reason"]')
    const overrideBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Override with reason"),
    )
    expect(reasonInput).not.toBeNull()
    expect(overrideBtn).toBeDefined()
    expect(overrideBtn!.disabled).toBe(true)

    const setNative = (el: HTMLInputElement, val: string) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(el, val)
      el.dispatchEvent(new Event("input", { bubbles: true }))
      el.dispatchEvent(new Event("change", { bubbles: true }))
    }
    await act(async () => setNative(reasonInput!, "short"))
    expect(overrideBtn!.disabled).toBe(true)

    await act(async () => setNative(reasonInput!, "Approved by Finance controller pending JV"))
    expect(overrideBtn!.disabled).toBe(false)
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
      }],
    })
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Grand%20Plaza"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => expect(host.textContent).toContain("Accounting GL control tie-out"))
  }

  it.each([
    ["2", true, "Timing — Finance approval needed", "warning"],
    ["1b", true, "Variance — action required", "danger"],
    ["1b", false, "Variance — action required", "danger"],
    ["2-hard", false, "Variance — action required", "danger"],
    ["1a", false, "Evidence check needed", "warning"],
  ])("shows the close decision for %s (approval %s)", async (category, approvable, label, color) => {
    await renderVarianceCheck({ category, approvable, unverified: category === "1a" })
    const badge = [...host.querySelectorAll("span")].find(node => node.textContent === label)
    expect(badge?.className).toContain(color)
  })

  it("submits the reviewed fingerprint and reloads a changed variance for review", async () => {
    await renderVarianceCheck({ category: "1b", approvable: true, can_override_gl_variance: true, fingerprint: "reviewed" })
    const reason = host.querySelector<HTMLInputElement>('input[placeholder="Reason"]')!
    const note = "Finance reviewed the outlet bills"
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(reason, note)
      reason.dispatchEvent(new Event("input", {bubbles: true}))
    })
    rpc.mockRejectedValueOnce({status: 417, body: JSON.stringify({exception: "ValidationError: [HSP-NA-GL-003] The variance changed."})})
    await act(async () => [...host.querySelectorAll("button")].find(b => b.textContent?.includes("Override with reason"))!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.night_audit.eod_acknowledge", {
      property: "Grand Plaza", key: "gl_control_tieout", reason: note, expected_evidence: "reviewed", business_date: "2026-11-24",
    })
    expect(rpc.mock.calls.filter(([method]) => method === "kamra.night_audit.eod_session")).toHaveLength(2)
    expect(host.textContent).toContain("Review the five control buckets below")
  })

  it("shows a green balanced decision and keeps exception bills available for Finance", async () => {
    const summary = {status: "Balanced", in_balance: true, controls: makeControls(), precision: 2,
      tolerance: 0.01, total_variance: 0, close_gate: {status: "Balanced", voucher_exceptions: [{bill: "BILL-2"}]}}
    await renderVarianceCheck({count: 0, items: [], summary})
    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(card.querySelector("span.text-success-ink")?.textContent).toBe("Balanced")
    expect(card.querySelector("details")?.textContent).toContain("BILL-2")
    expect(card.querySelector("details a")).toBeNull()
    const close = [...host.querySelectorAll("button")].find(b => b.textContent?.includes("Close 24 Nov 2026"))
    expect(close?.disabled).toBe(false)
  })

  it("lists voucher exceptions with a till link and plain bill reference", async () => {
    vi.stubGlobal("kamra_erp_pos_url", "/pos")
    const summary = {...openTillTieOut(), close_gate: {status: "Variance", category: "1b",
      voucher_exceptions: [{pos_invoice: "BILL-4", till: "TILL-4", consolidated_invoice: "SI-4"}]}}
    await renderVarianceCheck({ summary, category: "1b", approvable: false })
    const list = [...host.querySelectorAll("details")].find(el => el.querySelector("summary")?.textContent?.includes("Outlet bills to review"))
    expect(list?.textContent).toContain("BILL-4")
    expect(list?.textContent).toContain("SI-4")
    expect(list?.querySelector('a[href="/pos/open-entries?entry=TILL-4"]')).toBeTruthy()
  })

  it("shows the Category 2 clearing figures on the wizard card", async () => {
    const summary = openTillTieOut()
    await renderVarianceCheck({summary, category: summary.category, items: [summary.controls[2]]})
    const card = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(card.textContent).toContain("Guest Ledger Clearing")
    expect(card.textContent).toContain("166,000")
    expect(card.textContent).not.toMatch(/could not be verified|figures are restricted/i)
  })

  it.each(["/end-of-day", "/end-of-day/Grand%20Plaza", "/%65nd-of-day/Hotel"])("suppresses legacy Resolve to %s", async resolve => {
    await renderVarianceCheck({ resolve })
    expect([...host.querySelectorAll("a")].some(a => a.textContent?.includes("Resolve"))).toBe(false)
  })

  it("preserves the separate audit-pack route", async () => {
    const resolve = "/end-of-day/pack/AUD-1"
    await renderVarianceCheck({ resolve })
    expect(host.querySelector(`a[href="${resolve}"]`)?.textContent).toContain("Resolve")
  })

  it.each([
    ["POS-OPE-2026-00016", "/pos/open-entries?entry=POS-OPE-2026-00016"],
    [null, "/pos/open-entries"],
  ])("links a timing variance for till %s to %s", async (till, expected) => {
    vi.stubGlobal("kamra_erp_pos_url", "/pos")
    await renderVarianceCheck({ summary: {
      status: "Variance", variance_kind: "timing",
      reconciling_items: [{ reason: "open_till", till }],
    } })
    const link = [...host.querySelectorAll("a")].find(a => a.textContent === "Close till")
    expect(link?.getAttribute("href")).toBe(expected)
  })

  it.each([
    ["Finance", "property policy disables overrides"],
    ["Night Auditor", "role is ineligible"],
  ])("EndOfDayWizard hides the override controls for %s when %s", async (role) => {
    auth.roles = [role]
    await renderVarianceCheck()
    expect(host.querySelector('input[placeholder="Reason"]')).toBeNull()
    expect(host.textContent).not.toContain("Override with reason")
    expect(host.textContent).toContain("Finance or Hotel Admin can override this variance only when property policy allows it.")
    expect(host.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)
  })

  it("EndOfDayWizard shows restricted figures for a redacted verified tie-out", async () => {
    auth.roles = ["Front Desk"]
    await renderVarianceCheck({
      summary: null,
      items: [{ key: "guest_ledger_clearing", label: "Guest Ledger Clearing", status: "Variance" }],
    })
    expect(host.textContent).not.toContain("0.00")
    expect(host.textContent).not.toContain("Control Tie-Out: Variance (")
    expect(host.textContent).toContain("Accounting GL control tie-out figures are restricted.")
  })

  it("EndOfDayWizard blocks Close and hides Override when gl_control_tieout is Unverified (even count=0)", async () => {
    adoptUiLocale({ currency: "USD", currency_symbol: "$", locale: "en-GB", decimals: 2 })
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return {
          property: "Grand Plaza",
          property_name: "Grand Plaza",
          currency: "USD",
          currency_symbol: "$",
          business_date: "2026-11-24",
          server_date: "2026-11-24",
          server_time: "23:15",
          property_now: "2026-11-24 23:15",
          require_cashier_pin: 0,
          blind_count: 0,
          high_balance_threshold: 0,
          auto_audit_with_blockers: "Hold and alert",
          reports: [],
          audit: "AUDIT-2026-11-24-Grand Plaza",
          ran: false,
          status: "Draft",
          current_step: 4,
          acknowledgements: [],
          steps: [],
          sessions: [],
          checks: [
            {
              key: "gl_control_tieout",
              title: "Accounting GL control tie-out",
              severity: "block",
              count: 0,
              unverified: true,
              items: [],
              action: "Accounting GL control tie-out could not be verified. Configure control accounts and verify balances before closing.",
              resolve: "/end-of-day",
              summary: {
                ok: false,
                status: "Unverified",
                in_balance: false,
                property: "Grand Plaza",
                currency: "USD",
                precision: 2,
                tolerance: 0.01,
                business_date: "2026-11-24",
                total_variance: 0,
                reason: "Required control accounts are not configured on the company.",
                controls: [],
              },
            },
          ],
        }
      }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Grand%20Plaza"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await vi.waitFor(() => {
      expect(host.textContent).toContain("Control Tie-Out: Not verified")
    })
    const closeBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Close 24 Nov 2026"),
    )
    expect(closeBtn).toBeDefined()
    expect(closeBtn!.disabled).toBe(true)
    const overrideBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Override with reason"),
    )
    expect(overrideBtn).toBeUndefined()
    expect(host.textContent).not.toContain("All clear")
  })

  it("EndOfDayWizard shows Balanced tie-out card translated in French (fr) and Arabic RTL (ar) with logical CSS", async () => {
    adoptUiLocale({ currency: "KWD", currency_symbol: "KD ", locale: "en-GB", decimals: 3 })
    const balancedControls = makeControls()
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return {
          property: "Grand Plaza",
          property_name: "Grand Plaza",
          currency: "KWD",
          currency_symbol: "KD ",
          business_date: "2026-11-24",
          server_date: "2026-11-24",
          server_time: "23:15",
          property_now: "2026-11-24 23:15",
          require_cashier_pin: 0,
          blind_count: 0,
          high_balance_threshold: 0,
          auto_audit_with_blockers: "Hold and alert",
          reports: [],
          audit: "AUDIT-2026-11-24-Grand Plaza",
          ran: false,
          status: "Draft",
          current_step: 4,
          acknowledgements: [],
          steps: [],
          sessions: [],
          checks: [
            {
              key: "gl_control_tieout",
              title: "Accounting GL control tie-out",
              severity: "block",
              count: 0,
              unverified: false,
              items: [],
              action: "All five accounting GL control buckets agree within currency tolerance.",
              resolve: "/end-of-day",
              summary: {
                ok: true,
                status: "Balanced",
                in_balance: true,
                property: "Grand Plaza",
                company: "Grand Plaza KWD",
                currency: "KWD",
                precision: 3,
                tolerance: 0.001,
                business_date: "2026-11-24",
                total_variance: 0,
                controls: balancedControls,
              },
            },
          ],
        }
      }
      return {}
    })

    // French (fr)
    await ensureDictionary("fr")
    setLang("fr")
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Grand%20Plaza"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard key="fr-balanced" />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="gl-control-tieout-card"]')).not.toBeNull()
    })
    const frCard = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(frCard.textContent).toContain("Rapprochement de contrôle : Équilibré")
    expect(frCard.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)

    // Arabic RTL (ar)
    await ensureDictionary("ar")
    setLang("ar")
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Grand%20Plaza"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard key="ar-balanced" />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="gl-control-tieout-card"]')?.textContent).toContain("مطابقة حسابات المراقبة: متوازن")
    })
    const arCard = host.querySelector('[data-testid="gl-control-tieout-card"]')!
    expect(document.documentElement.dir).toBe("rtl")
    expect(arCard.innerHTML).not.toMatch(/\b(?:text-left|text-right|ml-|mr-|pl-|pr-)\b/)
    expect(arCard.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)
  })
})

it("rejects a numeric saved GL currency with omitted precision", () => {
  expect(completeTieOut({controls: makeControls(), status: "Balanced", in_balance: true,
    tolerance: 0.01, total_variance: 0, currency: 123 as unknown as string})).toBe(false)
})

it.each([null, 123, "", " "])("rejects malformed currency %j with explicit precision", currency => {
  expect(completeTieOut({controls: makeControls(), currency: currency as string, precision: 2,
    status: "Balanced", in_balance: true, tolerance: 0.01, total_variance: 0})).toBe(false)
})

it("accepts a historical tie-out with omitted currency and explicit precision", () => {
  expect(completeTieOut({controls: makeControls(), precision: 2, status: "Balanced",
    in_balance: true, tolerance: 0.01, total_variance: 0})).toBe(true)
})

it("verifies the figures for a settlement variance and rejects a stale total", () => {
  const controls = makeControls()
  const extra = {...controls[0], key: "settlement:cash", gl_balance: controls[0].subledger_balance + 3, variance: 3, status: "Variance"}
  const summary = {controls: [...controls, extra], currency: "USD", precision: 2, status: "Variance", in_balance: false, tolerance: 0.01, total_variance: 3}
  expect(completeTieOut(summary)).toBe(true)
  expect(completeTieOut({...summary, total_variance: 0})).toBe(false)
})
