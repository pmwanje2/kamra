// @vitest-environment jsdom
// Screens whose books the site's ERP keeps: hidden from navigation and,
// opened by URL, pointed at the ERP screen. The server refuses their
// endpoints (kamra.erp_books); window.kamra_erp_screens is what it boots.
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Outlet } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import App from "../src/App"
import { BookingDialog } from "../src/components/BookingDialog"
import CheckOutDialog from "../src/components/CheckOutDialog"
import CreditTermsEditor from "../src/components/CreditTermsEditor"
import { APPS, visibleApps } from "../src/lib/apps"
import { keptInErp } from "../src/lib/erpBooks"
import { loadLocale } from "../src/lib/money"
import { allocate, splitProblem, splitTotals } from "../src/lib/splitPayment"
import { AuditPackView } from "../src/screens/AuditPack"
import CashierTill from "../src/screens/CashierTill"
import Ledgers from "../src/screens/Ledgers"
import Owner from "../src/screens/Owner"
import PosDashboard from "../src/screens/PosDashboard"
import Reports from "../src/screens/Reports"

const { rpc, localeRef } = vi.hoisted(() => ({
  rpc: vi.fn(),
  localeRef: {
    value: {
      locale: "en-UG",
      currency: "UGX",
      currency_symbol: "UGX ",
      tax_label: "VAT",
      tax_id_label: "TIN",
      tax_rates: [0],
      id_types: ["Passport"],
      id_type_hints: {},
      payment_modes: ["Cash"],
      instant_payment_modes: [],
      outlet_payment_modes: ["Cash"],
      default_nationality: "Ugandan",
      adult_age: 18,
      minor_ids: "foreign",
      integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
    } as Record<string, unknown>,
  },
}))
vi.mock("../src/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/lib/api")>()
  return {
    ...actual,
    call: (method: string, params?: Record<string, unknown>) => method === "kamra.api.property_locale"
      ? Promise.resolve(localeRef.value) : rpc(method, params),
    getCurrentProperty: () => "Test Hotel",
    myProperties: () => Promise.resolve([]),
    setCurrentProperty: () => undefined,
    newIdempotencyKey: () => "idem-1",
    frappeFetch: async (path: string) => ({ data: path.includes("?") ? [] : {} }),
    serverError: (error: Error) => error.message,
  }
})
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Finance", "Front Desk", "Night Auditor"] }) }))
vi.mock("../src/lib/cashierAuth", () => ({
  useCashierAuth: () => ({
    status: { required: false, unlocked: true },
    ensureUnlocked: async () => undefined,
    withPin: async (_p: string, fn: () => Promise<unknown>) => fn(),
  }),
}))
vi.mock("../src/lib/realtime", () => ({
  useRealtime: () => undefined,
  subscribeRealtime: () => () => undefined,
}))
vi.mock("../src/AppShell", () => ({ default: () => <Outlet /> }))

const PAYABLES = { label: "Purchase Invoice", url: "/app/purchase-invoice" }
const PNL = { label: "Profit and Loss Statement", url: "/app/query-report/Profit%20and%20Loss%20Statement" }
const RECEIVABLES = { label: "Accounts Receivable", url: "/app/query-report/Accounts%20Receivable" }
const EXPORT = { label: "Sales Register", url: "/app/query-report/Sales%20Register" }

type Screens = Record<string, { label: string; url: string }>
const boot = (screens?: Screens, posUrl?: string | null) => {
  if (screens) window.kamra_erp_screens = screens
  else delete window.kamra_erp_screens
  if (posUrl !== undefined) (window as Window & { kamra_erp_pos_url?: string | null }).kamra_erp_pos_url = posUrl
  else delete (window as Window & { kamra_erp_pos_url?: string | null }).kamra_erp_pos_url
}
const finance = () => visibleApps(["Finance"]).find((a) => a.id === "finance")!
const routes = () => finance().items.map((i) => i.to)

describe("ERP-kept books", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    rpc.mockReset().mockImplementation(async (method: string) => {
      if (method === "kamra.payables.vendor_bills") return { bills: [] }
      if (method === "kamra.payables.vendors") return { vendors: [], categories: [] }
      if (method === "kamra.payables.payables_aging")
        return { totals: { not_due: 0, "0_30": 0, "31_60": 0, "61_90": 0, "90_plus": 0, total: 0 } }
      return null
    })
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    boot()
    vi.unstubAllGlobals()
  })

  async function render(path: string) {
    await act(async () => root.render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>))
    await vi.waitFor(async () => {
      await act(() => new Promise((resolve) => setTimeout(resolve, 10)))
      expect(host.textContent).not.toMatch(/^Loading…$/)
    }, { interval: 1 })
  }

  it("keeps every books screen in the navigation when the site declares none", () => {
    boot()
    expect(routes()).toEqual(expect.arrayContaining(
      ["/receivables", "/payables", "/cash-forecast", "/profit-and-loss", "/accounting-export"]))
    expect(keptInErp("/payables")).toBeUndefined()
  })

  it("hides only the screens the ERP keeps", () => {
    boot({ payables: PAYABLES, profit_and_loss: PNL, receivables: RECEIVABLES })
    expect(routes()).not.toContain("/payables")
    expect(routes()).not.toContain("/profit-and-loss")
    expect(routes()).not.toContain("/receivables")
    expect(routes()).toEqual(expect.arrayContaining(["/cash-forecast", "/accounting-export", "/folio-history"]))
    // the static registry is untouched: another site's boot shows them again
    expect(APPS.find((a) => a.id === "finance")!.items.map((i) => i.to)).toContain("/payables")
  })

  it("maps each route and its detail pages to the screen key", () => {
    boot({ receivables: RECEIVABLES, balance_sheet: PNL, accounting_export: PAYABLES, cash_forecast: PNL })
    expect(keptInErp("/receivables/CLA-0001")).toEqual(RECEIVABLES)
    expect(keptInErp("/Receivables/")).toEqual(RECEIVABLES)
    expect(keptInErp("/balance-sheet")).toEqual(PNL)
    expect(keptInErp("/accounting-export")).toEqual(PAYABLES)
    expect(keptInErp("/cash-forecast")).toEqual(PNL)
    expect(keptInErp("/receivables-report")).toBeUndefined()
    expect(keptInErp("/folio-history")).toBeUndefined()
  })

  it("points a kept screen opened by URL to the ERP and never loads its books", async () => {
    boot({ payables: PAYABLES })
    await render("/payables")
    expect(host.textContent).toContain("This is kept in the accounting system.")
    const link = Array.from(host.querySelectorAll("a")).find((a) => a.textContent === "Open Purchase Invoice")
    expect(link?.getAttribute("href")).toBe("/app/purchase-invoice")
    expect(rpc.mock.calls.filter(([method]) => String(method).startsWith("kamra.payables."))).toEqual([])
    expect(host.textContent).not.toMatch(/ERPNext|Frappe|Kamra/i)
  })

  it("opens the screen as before on a site that keeps its own books", async () => {
    boot()
    await render("/payables")
    expect(host.textContent).not.toContain("This is kept in the accounting system.")
    expect(rpc).toHaveBeenCalledWith("kamra.payables.vendor_bills", expect.objectContaining({ property: "Test Hotel" }))
  })

  it("deduplicates CheckOutDialog blocker banners and uses outlet wording for external checks", async () => {
    const blockerMsg = "1 bill(s) for this stay are still open at the outlet: Main Dining ACC-PSINV-1 (Open). Settle them at the outlet before check-out."
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.checkout_context") {
        return {
          reservation: {
            name: "RES-1", status: "Checked In", guest: "G-1", guest_name: "Priya Sharma",
            company: null, company_name: null, group_booking: null,
            room: "Test Hotel-101", room_number: "101", room_type_name: "DLX",
            check_in_date: "2026-11-23", check_out_date: "2026-11-24",
          },
          currency_symbol: "₹", payment_modes: ["Cash"], pin_required: false,
          till_open: true, till: { open: true, required: false, can_open: false, who_can_open: [] },
          folios: [], groups: {},
          totals: { charges: 0, paid: 0, balance: 0, owed: 0, refund_due: 0, to_city_ledger: 0 },
          billing: { company: null, company_name: null, rules: [] },
          city_ledger: [], credit: null, deposit: null, collect: [], refunds: [],
          pending_bills: [{
            kind: "outlet", name: "ACC-PSINV-1", label: "Main Dining", status: "Open", amount: 450,
            complimentary: false, can_act: true, can_post_to_room: false, can_mark_ready: false,
            billable: true, pay_modes: [], act_roles: [],
            hint: "Still open at the outlet. Settle it there before check-out: charge it to the room, take payment or void it.",
          }],
          late_checkout: null, early_departure: null, companions: [],
          blockers: [{ code: "pending_bills", step: "review", message: blockerMsg }],
          notices: [], settled: true,
          actions: { can_checkout: false, can_withhold_deposit: false, can_check_out_role: true },
          sop: { steps: [], next_tip: blockerMsg },
        }
      }
      return null
    })
    await act(async () => {
      root.render(
        <MemoryRouter>
          <CheckOutDialog reservation="RES-1" onDone={() => undefined} onClose={() => undefined} />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.textContent).toContain("Main Dining")
    })
    // Review step: blocker text must appear ONCE (not duplicated in both amber tip and red alert).
    expect(host.textContent?.split(blockerMsg).length).toBe(2)

    // Jump to Check out (confirm) step via step header button.
    const confirmTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Check out"))
    expect(confirmTab).toBeTruthy()
    await act(async () => { confirmTab!.click() })
    expect(host.textContent?.split(blockerMsg).length).toBe(2)
    expect(host.textContent).not.toContain("Go back to the Bill step and post them to the room")
    expect(host.textContent).toContain("Settle them at the outlet")
  })

  it("points EndOfDayWizard Open POS and Receivables links at site-local external routes when bridged", async () => {
    boot({ receivables: RECEIVABLES }, "/pos")
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return {
          property: "Test Hotel", property_name: "Test Hotel", business_date: "2026-11-23",
          server_date: "2026-11-24", server_time: "02:30", property_now: "02:30",
          require_cashier_pin: 0, blind_count: 0, high_balance_threshold: 0,
          auto_audit_with_blockers: "warn", reports: [], audit: "NA-1", ran: false, status: "Draft",
          current_step: 0, notes: "", acknowledgements: [], sessions: [],
          steps: [{ index: 0, key: "review", title: "Review", checks: ["open_pos_bills", "credit_limit"], status: "blocked", count: 2, blocking: ["open_pos_bills"] }],
          checks: [
            {
              key: "open_pos_bills", title: "Open restaurant bills", severity: "block", count: 1,
              action: "Settle each bill at its outlet.", resolve: "/pos", amount: 450,
              items: [{ order: "ACC-PSINV-1", outlet: "Main Dining", table_no: "IRD-101", room: "101", state: "open", amount: 450 }],
            },
            {
              key: "credit_limit", title: "Companies over their credit limit", severity: "warn", count: 1,
              action: "Ask the company for a payment.", resolve: "/receivables",
              items: [{ company: "Acme Corp", credit_limit: 1000, ar_balance: 1200, in_house: 0, exposure: 1200, over_by: 200 }],
            },
          ],
        }
      }
      return null
    })
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra/end-of-day/Test%20Hotel"]}>
          <App />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.textContent).toContain("Open restaurant bills")
    }, { timeout: 5000 })
    const hrefs = Array.from(host.querySelectorAll("a")).map((a) => ({
      text: a.textContent?.trim() ?? "",
      href: a.getAttribute("href"),
    }))
    const openPos = hrefs.find((l) => l.text.includes("Open POS"))
    expect(openPos?.href).toBe("/pos")
    expect(hrefs.some((l) => l.href === "/kamra/pos")).toBe(false)
    expect(hrefs.some((l) => l.href === "/kamra/receivables")).toBe(false)
    expect(hrefs.some((l) => l.href === RECEIVABLES.url)).toBe(true)
  })

  const bridgedScreensRpc = () => rpc.mockImplementation(async (method: string) => {
    if (method === "kamra.ledger.ledger_balances") {
      return {
        business_date: "2026-11-23", in_balance: true, reconciliation: null,
        ledgers: [{ ledger: "AR", debit: 400, credit: 0, balance: 400 }],
      }
    }
    if (method === "kamra.ledger.journal_by_transaction_code") return { rows: [] }
    if (method === "kamra.custom_reports.list_custom_reports") return []
    if (method === "kamra.custom_reports.list_report_datasets") return []
    if (method === "kamra.custom_reports.list_report_packs") return []
    if (method === "kamra.dashboards.owner_snapshot") {
      return {
        property_name: "Test Hotel", date: "2026-11-23", total_rooms: 10,
        today: { rooms_sold: 5, occupancy_pct: 50, adr: 100, revpar: 50, room_revenue: 500, fnb_revenue: 0, other_revenue: 0, allowances: 0, total_revenue: 500 },
        movement: { arrivals: 1, departures: 1, in_house: 5, no_shows: 0 },
        collections: { grand_total: 500, modes: [] },
        outlook: [], guest_balances: 0, open_folios: 0,
        city_ledger: 400, city_ledger_overdue: 100, audits: null,
      }
    }
    return null
  })
  const hrefsOf = () => Array.from(host.querySelectorAll("a")).map((a) => a.getAttribute("href"))

  it("Ledgers: the receivables links (footer and AR help card) point at the ERP Accounts Receivable report, never /kamra/receivables", async () => {
    boot({ receivables: RECEIVABLES, accounting_export: EXPORT })
    bridgedScreensRpc()
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/ledgers"]}><Ledgers /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Books check") })
    const infoBtn = host.querySelector('button[aria-label="What is this ledger?"]') as HTMLButtonElement | null
    expect(infoBtn).toBeTruthy()
    await act(async () => { infoBtn!.click() })
    await vi.waitFor(() => { expect(host.textContent).toContain("What it is") })
    const hrefs = hrefsOf()
    expect(hrefs).not.toContain("/kamra/receivables")
    expect(hrefs.filter((h) => h === RECEIVABLES.url).length).toBeGreaterThanOrEqual(2)
  })

  it("EndOfDayWizard: unverified ERP checks show Not verified (not All clear), and overdue_ar links to ERP Receivables", async () => {
    boot({ receivables: RECEIVABLES }, "/pos")
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return {
          property: "Test Hotel", property_name: "Test Hotel", business_date: "2026-11-23",
          server_date: "2026-11-24", server_time: "02:30", property_now: "02:30",
          require_cashier_pin: 0, blind_count: 0, high_balance_threshold: 0,
          auto_audit_with_blockers: "warn", reports: [], audit: "NA-1", ran: false, status: "Draft",
          current_step: 0, notes: "", acknowledgements: [], sessions: [],
          steps: [{
            index: 0, key: "folios", title: "Open folios and high balances",
            checks: ["credit_limit", "overdue_ar"], status: "pending", count: 0, blocking: [],
          }],
          checks: [
            {
              key: "credit_limit", title: "Companies over their credit limit", severity: "warn",
              count: 0, unverified: true, items: [],
              action: "Company receivables could not be verified in the accounting system.",
              resolve: "/receivables",
            },
            {
              key: "overdue_ar", title: "Companies with overdue bills", severity: "warn",
              count: 0, total: null, unverified: true, items: [],
              action: "Company receivables could not be verified in the accounting system.",
              resolve: "/receivables",
            },
          ],
        }
      }
      return null
    })
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra/end-of-day/Test%20Hotel"]}>
          <App />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => {
      expect(host.textContent).toContain("Companies over their credit limit")
    }, { timeout: 5000 })
    // Must appear in Needs you with "Not verified", never in green All clear or empty-clear tables.
    expect(host.textContent).toContain("Needs you")
    expect(host.textContent).toContain("Not verified")
    expect(host.textContent).not.toContain("All clear")
    expect(host.textContent).not.toContain("No company is over its credit limit.")
    expect(host.textContent).not.toContain("No company has an overdue bill.")
    // overdue_ar fix step and resolve links point at ERP Accounts Receivable, never /kamra/ledgers or /kamra/receivables.
    const hrefs = hrefsOf()
    expect(hrefs).not.toContain("/kamra/ledgers")
    expect(hrefs).not.toContain("/kamra/receivables")
    expect(hrefs.filter((h) => h === RECEIVABLES.url).length).toBeGreaterThanOrEqual(4)
  })

  it("saves a local credit limit only when its value changes", async () => {
    rpc.mockResolvedValue({
      credit_allowed: true, can_edit: true, credit_limit: 0, credit_source: "city_ledger",
      credit_days: 15, use_default_credit_days: false, balance: 0,
    })
    await act(async () => root.render(<CreditTermsEditor row={{ name: "Acme" }} reload={() => undefined} />))
    const [limit, days] = host.querySelectorAll<HTMLInputElement>('input[type="number"]')
    const save = host.querySelector("button")!
    async function edit(input: HTMLInputElement, value: string) {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
        input.dispatchEvent(new Event("input", { bubbles: true }))
      })
    }
    await edit(days, "21")
    await act(async () => save.click())
    expect(rpc).toHaveBeenLastCalledWith("kamra.credit.set_company_credit_terms", {
      company: "Acme", property: "Test Hotel", credit_days: 21, use_default_credit_days: 0,
    })
    await edit(limit, "250")
    await act(async () => save.click())
    expect(rpc).toHaveBeenLastCalledWith("kamra.credit.set_company_credit_terms", {
      company: "Acme", property: "Test Hotel", credit_days: 15, use_default_credit_days: 0, credit_limit: 250,
    })
  })

  it.each([
    ["erp", "Kept in the accounting system"],
    ["unavailable", "Unavailable"],
    [undefined, "Unavailable"],
  ])("keeps the limit read-only when its source is %s", async (source, hint) => {
    rpc.mockResolvedValue({
      credit_allowed: true, can_edit: true, credit_limit: 100, credit_source: source,
      credit_days: 15, use_default_credit_days: false, balance: 0,
    })
    await act(async () => root.render(<CreditTermsEditor row={{ name: "Acme" }} reload={() => undefined} />))
    const [limit, days] = host.querySelectorAll<HTMLInputElement>('input[type="number"]')
    expect(limit.disabled).toBe(true)
    expect(days.disabled).toBe(false)
    expect(host.textContent).toContain(hint)
    await act(async () => host.querySelector("button")!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.credit.set_company_credit_terms", {
      company: "Acme", property: "Test Hotel", credit_days: 15, use_default_credit_days: 0,
    })
  })

  it("CreditTermsEditor: shows a dash, not zero, when receivables balance is null", async () => {
    boot({ receivables: RECEIVABLES })
    rpc.mockImplementation(async (method: string) => method === "kamra.credit.company_credit_terms" ? {
      company: "Acme Corp", credit_allowed: true, account: "CLA-1", credit_limit: 2000,
      credit_days: 15, use_default_credit_days: false, effective_credit_days: 15,
      default_credit_days: 30, balance: null, policy: "block", can_edit: true,
    } : null)
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
          <CreditTermsEditor row={{ name: "Acme Corp" }} reload={() => undefined} />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Credit terms at this property") })
    expect(host.textContent).toContain("Owes —")
    expect(host.textContent).not.toMatch(/Owes\s+[^\s—]*0/)
  })

  it("PosDashboard and CashierTill: POS links use AppLink and point at external pos_url, never /kamra/pos", async () => {
    boot({ receivables: RECEIVABLES }, "/pos")
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.pos.outlets") return []
      if (method === "kamra.cashier.current_session") {
        return {
          open: true, name: "CS-1", business_date: "2026-11-23", opening_float: 0,
          expected_cash: 0, system_cash: 0, system_card: 0, system_upi: 0, system_other: 0,
          paid_outs: 0, drops: 0, petty_cash: 0, transactions: [],
        }
      }
      if (method === "kamra.cashier.terminals") return []
      return null
    })
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/pos-dashboard"]}><PosDashboard /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Open POS") })
    expect(hrefsOf()).toContain("/pos")
    expect(hrefsOf()).not.toContain("/kamra/pos")

    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/cashier"]}><CashierTill /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Restaurant POS") })
    expect(hrefsOf()).toContain("/pos")
    expect(hrefsOf()).not.toContain("/kamra/pos")
  })

  it("AuditPack: shows dashes for unavailable ERP city ledger balances and Not verified on unverified prechecks", async () => {
    boot({ receivables: RECEIVABLES })
    rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
      audit: "NA-1", run: { name: "NA-1", status: "Completed", business_date: "2026-11-23" },
      has_pack: true, can_rebuild: true,
      pack: {
        property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
        reports: [
          { key: "audit_report", title: "Night audit report" },
          { key: "exceptions", title: "Pre-checks and exceptions" },
        ],
        audit_report: {
          periods: [],
          balances: [
            { ledger: "Guest", label: "Guest ledger", brought_forward: 100, debit: 50, credit: 20, carried_forward: 130 },
            { ledger: "AR", label: "City ledger", brought_forward: null, debit: null, credit: null, carried_forward: null, kept_in_erp: true, unverified: true },
          ],
        },
        prechecks: [
          { key: "credit_limit", title: "Companies over their credit limit", severity: "warn", count: 0, unverified: true },
        ],
      },
    } : null)
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
          <AuditPackView audit="NA-1" embedded />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("City ledger") })
    const arRow = Array.from(host.querySelectorAll("tr")).find((tr) => tr.textContent?.includes("City ledger"))
    expect(arRow?.textContent).toContain("—")
    expect(arRow?.textContent).not.toContain("0.00")

    const excTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Pre-checks and exceptions"))
    expect(excTab).toBeTruthy()
    await act(async () => { excTab!.click() })
    await vi.waitFor(() => { expect(host.textContent).toContain("Companies over their credit limit") })
    expect(host.textContent).toContain("Not verified")
  })

  it("Reports: the accounting export link points at the ERP report, never /kamra/accounting-export", async () => {
    boot({ receivables: RECEIVABLES, accounting_export: EXPORT })
    bridgedScreensRpc()
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/reports/custom"]}><Reports /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Accounting export") })
    expect(hrefsOf()).not.toContain("/kamra/accounting-export")
    expect(hrefsOf()).toContain(EXPORT.url)
  })

  it("Owner: the company accounts row opens the ERP Accounts Receivable report", async () => {
    boot({ receivables: RECEIVABLES })
    bridgedScreensRpc()
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/owner"]}><Owner /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Company accounts (city ledger)") })
    expect(hrefsOf()).toContain(RECEIVABLES.url)
    expect(hrefsOf()).not.toContain("/kamra/ledgers")
  })

  it("Owner: shows a dash, not zero, when the accounting system keeps the receivables and cannot be read", async () => {
    boot({ receivables: RECEIVABLES })
    rpc.mockImplementation(async (method: string) => method === "kamra.dashboards.owner_snapshot" ? {
      property_name: "Test Hotel", date: "2026-11-23", total_rooms: 10,
      today: { rooms_sold: 5, occupancy_pct: 50, adr: 100, revpar: 50, room_revenue: 500, fnb_revenue: 0, other_revenue: 0, allowances: 0, total_revenue: 500 },
      movement: { arrivals: 1, departures: 1, in_house: 5, no_shows: 0 },
      collections: { grand_total: 500, modes: [] },
      outlook: [], guest_balances: 0, open_folios: 0,
      city_ledger: null, city_ledger_overdue: null, audits: null,
    } : null)
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/owner"]}><Owner /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Company accounts (city ledger)") })
    const row = Array.from(host.querySelectorAll("a, div")).find((e) => e.textContent?.startsWith("Company accounts (city ledger)"))
    expect(row?.textContent).toContain("—")
    expect(row?.textContent).not.toMatch(/0\s*$/)
  })

  it("AuditPack: City ledger / AR summary honours pack.errors.city_ledger and keptInErp, never 'No city ledger accounts.' when unread", async () => {
    // 1. Pack built while ERP AR was unavailable -> pack.errors.city_ledger set, pack.city_ledger omitted.
    boot({ receivables: RECEIVABLES })
    rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
      audit: "NA-ERR-1", run: { name: "NA-ERR-1", status: "Completed", business_date: "2026-11-23" },
      has_pack: true, can_rebuild: true,
      pack: {
        property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
        reports: [{ key: "city_ledger", title: "City ledger / AR summary" }],
        errors: {
          city_ledger: "This is kept in the accounting system. Open Accounts Receivable: /app/query-report/Accounts%20Receivable",
        },
      },
    } : null)
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
          <AuditPackView key="pack-err-bridged" audit="NA-ERR-1" embedded />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("City ledger / AR summary") })
    expect(host.textContent).toContain("Not verified")
    expect(host.textContent).not.toContain("No city ledger accounts.")
    expect(hrefsOf()).toContain(RECEIVABLES.url)
    expect(host.textContent).not.toMatch(/\b(?:Kamra|ERPNext|Frappe|URY)\b/i)

    // 2. Archived pack with pack.errors.city_ledger even without window.kamra_erp_screens.
    boot()
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
          <AuditPackView key="pack-err-unbooted" audit="NA-ERR-1" embedded />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("City ledger / AR summary") })
    expect(host.textContent).toContain("Not verified")
    expect(host.textContent).not.toContain("No city ledger accounts.")

    // 3. Kept in ERP and pack omitted city_ledger without an explicit errors entry.
    boot({ receivables: RECEIVABLES })
    rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
      audit: "NA-OMIT-1", run: { name: "NA-OMIT-1", status: "Completed", business_date: "2026-11-23" },
      has_pack: true, can_rebuild: true,
      pack: {
        property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
        reports: [{ key: "city_ledger", title: "City ledger / AR summary" }],
      },
    } : null)
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
          <AuditPackView key="pack-omit-kept" audit="NA-OMIT-1" embedded />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("City ledger / AR summary") })
    expect(host.textContent).toContain("Not verified")
    expect(host.textContent).not.toContain("No city ledger accounts.")
    expect(hrefsOf()).toContain(RECEIVABLES.url)

    // 4. Off-bridge genuinely read with zero accounts still says "No city ledger accounts."
    boot()
    rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
      audit: "NA-EMPTY-1", run: { name: "NA-EMPTY-1", status: "Completed", business_date: "2026-11-23" },
      has_pack: true, can_rebuild: true,
      pack: {
        property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
        reports: [{ key: "city_ledger", title: "City ledger / AR summary" }],
        city_ledger: { accounts: [], totals: {} },
      },
    } : null)
    await act(async () => {
      root.render(
        <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
          <AuditPackView key="pack-empty-local" audit="NA-EMPTY-1" embedded />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("No city ledger accounts.") })
  })

  it("BookingDialog: shows Not verified instead of hiding credit status when credit lookup fails or is unverified", async () => {
    const bookingOptions = {
      room_types: [{ name: "STD", room_type_name: "Standard", base_price: 250000, adults_capacity: 2, children_capacity: 1 }],
      meal_plans: [{ name: "RO", code: "RO", label: "Room only", price_per_adult: 0, is_default: 1 }],
      rate_plans: [],
      companies: [{ name: "Acme Corp", company_name: "Acme Corp" }],
      travel_agents: [],
      experiences: [],
      property: {
        sell_message: null, free_cancel_days: 0, cancellation_fee: "None", no_show_charge: "None",
        deposit_pct: 0, country: "Uganda", pets_allowed: 0, pet_charge: 0,
        pet_charge_basis: "Per stay", checkin_time: "14:00", checkout_time: "11:00",
      },
    }
    const quote = {
      nights: 1, room_total: 250000, meal_total: 0, extra_bed_total: 0, addon_total: 0,
      discount: 0, amount_before_tax: 250000, tax_amount: 0, gst_rate: 0,
      amount_after_tax: 250000, advance_due: 0, night_rates: [],
    }

    // Case 1: company_credit_status rejects (e.g. PermissionError / network failure) -> shows Not verified banner.
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.booking_options") return bookingOptions
      if (method === "kamra.api.get_quote") return quote
      if (method === "kamra.api.available_rooms") return []
      if (method === "kamra.credit.company_credit_status") throw new Error("Permission denied")
      return null
    })
    await act(async () => {
      root.render(
        <MemoryRouter>
          <BookingDialog
            key="dlg-reject"
            initial={{ room_type: "STD", guest_name: "Grace Nambi", phone: "+256772111222" }}
            onClose={() => undefined}
            onBooked={() => undefined}
          />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Company, add-ons & arrival details") })
    const moreBtn = Array.from(host.querySelectorAll("button")).find(
      (b) => b.textContent?.includes("Company, add-ons & arrival details"),
    ) as HTMLButtonElement
    await act(async () => { moreBtn.click() })
    const companySelect = Array.from(host.querySelectorAll("label")).find(
      (l) => l.textContent?.includes("Company (bill corporate)"),
    )?.querySelector("select") as HTMLSelectElement
    expect(companySelect).toBeTruthy()
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
      setter.call(companySelect, "Acme Corp")
      companySelect.dispatchEvent(new Event("change", { bubbles: true }))
    })
    await vi.waitFor(() => {
      const alert = host.querySelector('[role="alert"]')
      expect(alert?.textContent).toContain("Not verified")
    }, { timeout: 3000 })
    expect(host.textContent).not.toMatch(/\b(?:Kamra|ERPNext|Frappe|URY)\b/i)

    // Case 2: server returns fail-closed unverified credit block -> shows Not verified alongside block reason.
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.booking_options") return bookingOptions
      if (method === "kamra.api.get_quote") return quote
      if (method === "kamra.api.available_rooms") return []
      if (method === "kamra.credit.company_credit_status") {
        return {
          applies: true, ok: false, blocked: true, unverified: true, policy: "block",
          company: "Acme Corp", can_override: false,
          reasons: ["Company receivables could not be verified in the accounting system."],
        }
      }
      return null
    })
    await act(async () => {
      root.render(
        <MemoryRouter>
          <BookingDialog
            key="dlg-unverified"
            initial={{ room_type: "STD", guest_name: "Grace Nambi", phone: "+256772111222" }}
            onClose={() => undefined}
            onBooked={() => undefined}
          />
        </MemoryRouter>,
      )
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Company, add-ons & arrival details") })
    const moreBtn2 = Array.from(host.querySelectorAll("button")).find(
      (b) => b.textContent?.includes("Company, add-ons & arrival details"),
    ) as HTMLButtonElement
    await act(async () => { moreBtn2.click() })
    const companySelect2 = Array.from(host.querySelectorAll("label")).find(
      (l) => l.textContent?.includes("Company (bill corporate)"),
    )?.querySelector("select") as HTMLSelectElement
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
      setter.call(companySelect2, "Acme Corp")
      companySelect2.dispatchEvent(new Event("change", { bubbles: true }))
    })
    await vi.waitFor(() => {
      const alert = host.querySelector('[role="alert"]')
      expect(alert?.textContent).toContain("Not verified")
      expect(alert?.textContent).toContain("Company receivables could not be verified in the accounting system.")
    }, { timeout: 3000 })
  })

  it("Ledgers: hides green agree banner and AR 0.00 when AR is kept in the ERP or unreadable, and uses property currency/decimals (UGX, never ₹)", async () => {
    // Seed INR into cache first to verify UGX hotel never shows ₹ or .00 decimals.
    localeRef.value = { ...localeRef.value, locale: "en-IN", currency: "INR", currency_symbol: "₹" }
    await loadLocale()
    localeRef.value = { ...localeRef.value, locale: "en-UG", currency: "UGX", currency_symbol: "UGX " }

    // 1. AR kept in ERP and unreadable (unverified).
    boot({ receivables: RECEIVABLES })
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.ledger.ledger_balances") {
        return {
          business_date: "2026-11-23", in_balance: true,
          reconciliation: { in_balance: true, ledger_net: 0, folios_net: 0, difference: 0, folios_out: 0, folios: [] },
          ar_kept_in_erp: true, ar_unverified: true,
          ledgers: [
            { ledger: "Guest", debit: 150000, credit: 150000, balance: 0 },
            { ledger: "Deposit", debit: 0, credit: 0, balance: 0 },
            { ledger: "AR", debit: null, credit: null, balance: null, kept_in_erp: true, unverified: true },
            { ledger: "Package", debit: 0, credit: 0, balance: 0 },
          ],
        }
      }
      if (method === "kamra.ledger.journal_by_transaction_code") {
        return { rows: [{ transaction_code: "1000", description: "Room Charge", debit: 150000, credit: 0, entries: 1 }] }
      }
      return null
    })
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/ledgers"]}><Ledgers key="ledgers-unverified" /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("UGX 150,000") })
    expect(host.textContent).not.toContain("Folios and ledgers agree.")
    expect(host.querySelector(".bg-emerald-50")).toBeNull()
    expect(host.textContent).toContain("Not verified")
    expect(host.textContent).not.toContain("₹")
    expect(host.textContent).not.toContain("150,000.00")
    expect(host.textContent).not.toContain("0.00")
    const arCard = Array.from(host.querySelectorAll("div")).find(
      (el) => el.querySelector("h3")?.textContent?.includes("AR ledger") && el.textContent?.includes("Open Accounts Receivable"),
    )
    expect(arCard).toBeTruthy()
    expect(arCard?.textContent).toContain("Not verified")
    expect(arCard?.textContent).not.toContain("Who makes it up")
    expect(hrefsOf()).toContain(RECEIVABLES.url)

    // 2. AR kept in ERP (reachable) -> still no green "Folios and ledgers agree." and no "AR ledger 0.00".
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.ledger.ledger_balances") {
        return {
          business_date: "2026-11-23", in_balance: true,
          reconciliation: { in_balance: true, ledger_net: 0, folios_net: 0, difference: 0, folios_out: 0, folios: [] },
          ar_kept_in_erp: true, ar_unverified: false,
          ledgers: [
            { ledger: "Guest", debit: 150000, credit: 150000, balance: 0 },
            { ledger: "Deposit", debit: 0, credit: 0, balance: 0 },
            { ledger: "AR", debit: null, credit: null, balance: null, kept_in_erp: true, unverified: false },
            { ledger: "Package", debit: 0, credit: 0, balance: 0 },
          ],
        }
      }
      if (method === "kamra.ledger.journal_by_transaction_code") return { rows: [] }
      return null
    })
    await act(async () => {
      root.render(<MemoryRouter basename="/kamra" initialEntries={["/kamra/ledgers"]}><Ledgers key="ledgers-kept" /></MemoryRouter>)
    })
    await vi.waitFor(() => { expect(host.textContent).toContain("Kept in the accounting system") })
    expect(host.textContent).not.toContain("Folios and ledgers agree.")
    expect(host.querySelector(".bg-emerald-50")).toBeNull()
    expect(host.textContent).not.toContain("₹")
    expect(host.textContent).not.toContain("0.00")
  })

  it("EndOfDayWizard: formats money with property currency decimals (0dp UGX, 2dp USD, 3dp KWD)", async () => {
    const prevLocale = localeRef.value
    const makeSession = (outlet: string, bill: string, amount: number, threshold: number) => ({
      property: "Test Hotel", property_name: "Test Hotel", business_date: "2026-11-23",
      server_date: "2026-11-24", server_time: "02:30", property_now: "02:30",
      require_cashier_pin: 0, blind_count: 0, high_balance_threshold: threshold,
      auto_audit_with_blockers: "warn", reports: [], audit: "NA-1", ran: false, status: "Draft",
      current_step: 0, notes: "", acknowledgements: [], sessions: [],
      steps: [{ index: 0, key: "review", title: "Review", checks: ["open_pos_bills", "high_balance"], status: "blocked", count: 2, blocking: ["open_pos_bills"] }],
      checks: [
        {
          key: "open_pos_bills", title: "Open restaurant bills", severity: "block", count: 1,
          action: "Settle each bill at its outlet.", resolve: "/pos", amount,
          items: [{ order: bill, bill_no: bill, outlet, table_no: "T-09", room: "101", state: "open", amount }],
        },
        {
          key: "high_balance", title: "High balances in house", severity: "warn", count: 1,
          enabled: true, threshold, action: "Take a payment.",
          items: [{ folio: "FOL-1", folio_type: "Guest", reservation: "RES-1", guest_name: "Guest One", room: "101", check_out_date: "2026-11-24", balance: amount }],
        },
      ],
    })
    try {
      // UGX (0dp): 42,000 — never 42,000.00
      localeRef.value = { ...prevLocale, locale: "en-UG", currency: "UGX", currency_symbol: "UGX " }
      await loadLocale()
      rpc.mockImplementation(async (method: string) =>
        method === "kamra.night_audit.eod_session"
          ? makeSession("Rooftop Tapas Lounge", "PSINV-UGX-01", 42000, 100000)
          : null,
      )
      await act(async () => {
        root.render(
          <MemoryRouter key="eod-ugx" basename="/kamra" initialEntries={["/kamra/end-of-day/Test%20Hotel"]}>
            <App />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("PSINV-UGX-01") }, { timeout: 5000 })
      expect(host.textContent).toContain("42,000")
      expect(host.textContent).not.toContain("42,000.00")
      expect(host.textContent).toContain("100,000")
      expect(host.textContent).not.toContain("100,000.00")

      // KWD (3dp): 12.345 — never 12.35
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "KWD " }
      await loadLocale()
      rpc.mockImplementation(async (method: string) =>
        method === "kamra.night_audit.eod_session"
          ? makeSession("Pearl Tea Room", "PSINV-KWD-01", 12.345, 50.125)
          : null,
      )
      await act(async () => {
        root.render(
          <MemoryRouter key="eod-kwd" basename="/kamra" initialEntries={["/kamra/end-of-day/Test%20Hotel"]}>
            <App />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("PSINV-KWD-01") }, { timeout: 5000 })
      expect(host.textContent).toContain("12.345")
      expect(host.textContent).not.toContain("12.35")
      expect(host.textContent).toContain("50.125")

      // USD (2dp): 125.75
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "USD", currency_symbol: "$" }
      await loadLocale()
      rpc.mockImplementation(async (method: string) =>
        method === "kamra.night_audit.eod_session"
          ? makeSession("Harbor Bistro", "PSINV-USD-01", 125.75, 500)
          : null,
      )
      await act(async () => {
        root.render(
          <MemoryRouter key="eod-usd" basename="/kamra" initialEntries={["/kamra/end-of-day/Test%20Hotel"]}>
            <App />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("PSINV-USD-01") }, { timeout: 5000 })
      expect(host.textContent).toContain("125.75")
      expect(host.textContent).toContain("500.00")
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("AuditPack: formats money with property currency decimals (0dp UGX, 2dp USD, 3dp KWD)", async () => {
    const prevLocale = localeRef.value
    try {
      // UGX (0dp): 42,000 — never 42,000.00
      localeRef.value = { ...prevLocale, locale: "en-UG", currency: "UGX", currency_symbol: "UGX " }
      await loadLocale()
      rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
        audit: "NA-UGX-1", run: { name: "NA-UGX-1", status: "Completed", business_date: "2026-11-23" },
        has_pack: true, can_rebuild: true,
        pack: {
          property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
          reports: [
            { key: "audit_report", title: "Night audit report" },
            { key: "manager_flash", title: "Manager's flash" },
          ],
          audit_report: {
            periods: [],
            balances: [
              { ledger: "Guest", label: "Guest ledger", brought_forward: 42000, debit: 15000, credit: 5000, carried_forward: 52000 },
            ],
          },
          manager_flash: {
            today: { occupancy_pct: 50, adr: 42000, revpar: 21000, total_revenue: 42000 },
            mtd: {}, movement: {}, collections: { modes: [] },
          },
        },
      } : null)
      await act(async () => {
        root.render(
          <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
            <AuditPackView key="pack-ugx" audit="NA-UGX-1" embedded />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("Guest ledger") })
      expect(host.textContent).toContain("42,000")
      expect(host.textContent).toContain("52,000")
      expect(host.textContent).not.toContain("42,000.00")
      expect(host.textContent).not.toContain("52,000.00")

      const flashTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Manager's flash"))
      expect(flashTab).toBeTruthy()
      await act(async () => { flashTab!.click() })
      await vi.waitFor(() => { expect(host.textContent).toContain("UGX 42,000") })
      expect(host.textContent).not.toContain("42,000.00")

      // KWD (3dp): 12.345 / 13.350 / 123.456 — never 12.35 / 123.46
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "KWD " }
      await loadLocale()
      rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
        audit: "NA-KWD-1", run: { name: "NA-KWD-1", status: "Completed", business_date: "2026-11-23" },
        has_pack: true, can_rebuild: true,
        pack: {
          property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
          reports: [
            { key: "audit_report", title: "Night audit report" },
            { key: "city_ledger", title: "City ledger / AR summary" },
          ],
          audit_report: {
            periods: [],
            balances: [
              { ledger: "Guest", label: "Guest ledger", brought_forward: 12.345, debit: 1.005, credit: 0, carried_forward: 13.35 },
            ],
          },
          city_ledger: {
            accounts: [{
              company: "Gulf Corp", account_number: "CL-KWD-1", credit_limit: 500.125,
              credit_days: 30, not_due: 0, d1_30: 123.456, d31_60: 0, d61_90: 0, d90p: 0,
              open_balance: 123.456,
            }],
            totals: {},
          },
        },
      } : null)
      await act(async () => {
        root.render(
          <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
            <AuditPackView key="pack-kwd" audit="NA-KWD-1" embedded />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("Guest ledger") })
      expect(host.textContent).toContain("12.345")
      expect(host.textContent).toContain("1.005")
      expect(host.textContent).toContain("13.350")
      expect(host.textContent).not.toMatch(/12\.35(?!0)/)

      const clTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("City ledger / AR summary"))
      expect(clTab).toBeTruthy()
      await act(async () => { clTab!.click() })
      await vi.waitFor(() => { expect(host.textContent).toContain("Gulf Corp") })
      expect(host.textContent).toContain("123.456")
      expect(host.textContent).toContain("500.125")
      expect(host.textContent).not.toContain("123.46")

      // USD (2dp): 125.75
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "USD", currency_symbol: "$" }
      await loadLocale()
      rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
        audit: "NA-USD-1", run: { name: "NA-USD-1", status: "Completed", business_date: "2026-11-23" },
        has_pack: true, can_rebuild: true,
        pack: {
          property_name: "Test Hotel", business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
          reports: [{ key: "audit_report", title: "Night audit report" }],
          audit_report: {
            periods: [],
            balances: [
              { ledger: "Guest", label: "Guest ledger", brought_forward: 125.75, debit: 0, credit: 0, carried_forward: 125.75 },
            ],
          },
        },
      } : null)
      await act(async () => {
        root.render(
          <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
            <AuditPackView key="pack-usd" audit="NA-USD-1" embedded />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("125.75") })
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("EndOfDayWizard: formats amounts with the wizard's own property currency even when header locale differs", async () => {
    const prevLocale = localeRef.value
    try {
      // Header is on KH41-KWD (3dp) while user opens /end-of-day/KH41-UGX (0dp)
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "د.ك" }
      await loadLocale()
      rpc.mockImplementation(async (method: string) =>
        method === "kamra.night_audit.eod_session"
          ? {
              property: "KH41-UGX", property_name: "KH41-UGX", currency: "UGX", currency_symbol: "UGX ",
              business_date: "2026-11-24", server_date: "2026-11-24", server_time: "17:17", property_now: "2026-11-24 17:17",
              require_cashier_pin: 0, blind_count: 0, high_balance_threshold: 100000,
              auto_audit_with_blockers: "warn", reports: [], audit: "NA-UGX-MISMATCH", ran: false, status: "Draft",
              current_step: 0, notes: "", acknowledgements: [], sessions: [],
              steps: [{
                index: 0, key: "review", title: "Review",
                checks: ["open_pos_bills", "high_balance", "arrivals_pending", "credit_limit"],
                status: "blocked", count: 4, blocking: ["open_pos_bills"],
              }],
              checks: [
                {
                  key: "open_pos_bills", title: "Open restaurant bills", severity: "block", count: 1,
                  action: "Settle each bill at its outlet.", resolve: "/pos", amount: 42000,
                  items: [{ order: "PSINV-UGX-01", bill_no: "PSINV-UGX-01", outlet: "Rooftop Tapas Lounge", table_no: "IRD-U27", room: "U-27", state: "open", amount: 42000 }],
                },
                {
                  key: "high_balance", title: "High balances in house", severity: "warn", count: 1,
                  enabled: true, threshold: 100000, action: "Take a payment.",
                  items: [{ folio: "FOL-UGX-1", folio_type: "Guest", reservation: "RES-UGX-1", guest_name: "Grace Namukasa", room: "U-27", check_out_date: "2026-11-25", balance: 42000 }],
                },
                {
                  key: "arrivals_pending", title: "Arrivals still pending", severity: "warn", count: 1,
                  action: "Check in or mark no-show.",
                  items: [{ reservation: "RES-UGX-2", guest_name: "Samuel Okello", check_in_date: "2026-11-24", nights: 1, rate: 250000, eta: "18:00", policy: "First night fee", outcome: "no_show", fee_amount: 42000 }],
                },
                {
                  key: "credit_limit", title: "Companies over their credit limit", severity: "warn", count: 1,
                  action: "Ask the company for a payment.", resolve: "/receivables",
                  items: [{ company: "Kampala Corp", credit_limit: 500000, ar_balance: 0, in_house: 0, exposure: 0, over_by: 0 }],
                },
              ],
            }
          : null,
      )
      await act(async () => {
        root.render(
          <MemoryRouter key="eod-ugx-header-kwd" basename="/kamra" initialEntries={["/kamra/end-of-day/KH41-UGX"]}>
            <App />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("PSINV-UGX-01") }, { timeout: 5000 })
      expect(host.textContent).toContain("42,000")
      expect(host.textContent).toContain("100,000")
      expect(host.textContent).toContain("250,000")
      expect(host.textContent).toContain("500,000")
      expect(host.textContent).not.toContain("42,000.000")
      expect(host.textContent).not.toContain("42,000.00")
      expect(host.textContent).not.toContain("0.000")
      expect(host.textContent).not.toContain("د.ك")

      // Header is on KH41-UGX (0dp) while user opens /end-of-day/KH41-KWD (3dp)
      localeRef.value = { ...prevLocale, locale: "en-UG", currency: "UGX", currency_symbol: "UGX " }
      await loadLocale()
      rpc.mockImplementation(async (method: string) =>
        method === "kamra.night_audit.eod_session"
          ? {
              property: "KH41-KWD", property_name: "KH41-KWD", currency: "KWD", currency_symbol: "د.ك",
              business_date: "2026-11-24", server_date: "2026-11-24", server_time: "19:47", property_now: "2026-11-24 19:47",
              require_cashier_pin: 0, blind_count: 0, high_balance_threshold: 50.125,
              auto_audit_with_blockers: "warn", reports: [], audit: "NA-KWD-MISMATCH", ran: false, status: "Draft",
              current_step: 0, notes: "", acknowledgements: [], sessions: [],
              steps: [{
                index: 0, key: "review", title: "Review",
                checks: ["open_pos_bills", "credit_limit"],
                status: "blocked", count: 3, blocking: ["open_pos_bills"],
              }],
              checks: [
                {
                  key: "open_pos_bills", title: "Open restaurant bills", severity: "block", count: 2,
                  action: "Settle each bill at its outlet.", resolve: "/pos", amount: 10,
                  items: [
                    { order: "PSINV-KWD-01", bill_no: "PSINV-KWD-01", outlet: "Pearl Tea Room", table_no: "IRD-K10", room: "K-10", state: "open", amount: 12.345 },
                    { order: "PSINV-KWD-RET", bill_no: "PSINV-KWD-RET", outlet: "Pearl Tea Room", table_no: "IRD-K11", room: "K-11", state: "open", amount: -2.345 },
                  ],
                },
                {
                  key: "credit_limit", title: "Companies over their credit limit", severity: "warn", count: 1,
                  action: "Ask the company for a payment.", resolve: "/receivables",
                  items: [{ company: "Gulf Corp", credit_limit: 100.125, ar_balance: 123.456, in_house: 0, exposure: 123.456, over_by: 23.331 }],
                },
              ],
            }
          : null,
      )
      await act(async () => {
        root.render(
          <MemoryRouter key="eod-kwd-header-ugx" basename="/kamra" initialEntries={["/kamra/end-of-day/KH41-KWD"]}>
            <App />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("PSINV-KWD-01") }, { timeout: 5000 })
      expect(host.textContent).toContain("12.345")
      expect(host.textContent).toContain("-2.345")
      expect(host.textContent).toContain("123.456")
      expect(host.textContent).toContain("100.125")
      expect(host.textContent).toContain("23.331")
      expect(host.textContent).not.toContain("UGX ")
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("AuditPack: formats amounts with the pack's own property currency even when header locale differs", async () => {
    const prevLocale = localeRef.value
    try {
      // Header is KH41-KWD (3dp) while viewing KH41-UGX pack (0dp)
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "د.ك" }
      await loadLocale()
      rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
        audit: "AUDIT-2026-11-23-KH41-UGX",
        run: { name: "AUDIT-2026-11-23-KH41-UGX", status: "Completed", business_date: "2026-11-23" },
        has_pack: true, can_rebuild: true,
        pack: {
          property: "KH41-UGX", property_name: "KH41-UGX", currency: "UGX", currency_symbol: "UGX ",
          business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
          reports: [
            { key: "audit_report", title: "Night audit report" },
            { key: "city_ledger", title: "City ledger / AR summary" },
            { key: "manager_flash", title: "Manager's flash" },
          ],
          audit_report: {
            periods: [],
            balances: [
              { ledger: "Guest", label: "Guest ledger", brought_forward: 0, debit: 84000, credit: 0, carried_forward: 84000 },
              { ledger: "AR", label: "City ledger", brought_forward: null, debit: null, credit: null, carried_forward: 42000 },
            ],
          },
          city_ledger: {
            accounts: [{
              company: "Kampala Corp", account_number: "AR-Kampala Corp", credit_limit: 500000,
              credit_days: 15, not_due: 0, d1_30: 42000, d31_60: 0, d61_90: 0, d90p: 0,
              open_balance: 42000,
            }],
            totals: {},
          },
          manager_flash: {
            today: { occupancy_pct: 50, adr: 42000, revpar: 21000, total_revenue: 84000 },
            mtd: {}, movement: {}, collections: { modes: [] },
          },
        },
      } : null)
      await act(async () => {
        root.render(
          <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
            <AuditPackView key="pack-ugx-header-kwd" audit="AUDIT-2026-11-23-KH41-UGX" embedded />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("Guest ledger") })
      expect(host.textContent).toContain("84,000")
      expect(host.textContent).toContain("42,000")
      expect(host.textContent).not.toContain("84,000.000")
      expect(host.textContent).not.toContain("42,000.000")
      expect(host.textContent).not.toContain("0.000")

      const ugxClTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("City ledger / AR summary"))
      await act(async () => { ugxClTab!.click() })
      await vi.waitFor(() => { expect(host.textContent).toContain("Kampala Corp") })
      expect(host.textContent).toContain("500,000")
      expect(host.textContent).toContain("42,000")
      expect(host.textContent).not.toContain("42,000.000")
      expect(host.textContent).not.toContain("0.000")

      const ugxFlashTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Manager's flash"))
      await act(async () => { ugxFlashTab!.click() })
      await vi.waitFor(() => { expect(host.textContent).toContain("UGX 42,000") })
      expect(host.textContent).not.toContain("د.ك")
      expect(host.textContent).not.toContain("42,000.000")

      // Header is KH41-UGX (0dp) while viewing KH41-KWD pack (3dp)
      localeRef.value = { ...prevLocale, locale: "en-UG", currency: "UGX", currency_symbol: "UGX " }
      await loadLocale()
      rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
        audit: "AUDIT-2026-11-23-KH41-KWD",
        run: { name: "AUDIT-2026-11-23-KH41-KWD", status: "Completed", business_date: "2026-11-23" },
        has_pack: true, can_rebuild: true,
        pack: {
          property: "KH41-KWD", property_name: "KH41-KWD", currency: "KWD", currency_symbol: "د.ك",
          business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
          reports: [
            { key: "audit_report", title: "Night audit report" },
            { key: "city_ledger", title: "City ledger / AR summary" },
            { key: "manager_flash", title: "Manager's flash" },
          ],
          audit_report: {
            periods: [],
            balances: [
              { ledger: "Guest", label: "Guest ledger", brought_forward: 0, debit: 12.345, credit: 2.345, carried_forward: 10 },
              { ledger: "AR", label: "City ledger", brought_forward: null, debit: null, credit: null, carried_forward: 123.456 },
            ],
          },
          city_ledger: {
            accounts: [{
              company: "Gulf Corp", account_number: "AR-Gulf Corp", credit_limit: 100.125,
              credit_days: 15, not_due: 0, d1_30: 123.456, d31_60: 0, d61_90: 0, d90p: 0,
              open_balance: 123.456,
            }],
            totals: {},
          },
          manager_flash: {
            today: { occupancy_pct: 100, adr: 12.345, revpar: 12.345, total_revenue: 12.345 },
            mtd: {}, movement: {}, collections: { modes: [] },
          },
        },
      } : null)
      await act(async () => {
        root.render(
          <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
            <AuditPackView key="pack-kwd-header-ugx" audit="AUDIT-2026-11-23-KH41-KWD" embedded />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("Guest ledger") })
      expect(host.textContent).toContain("12.345")
      expect(host.textContent).toContain("2.345")
      expect(host.textContent).toContain("10.000")
      expect(host.textContent).toContain("123.456")

      const kwdClTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("City ledger / AR summary"))
      await act(async () => { kwdClTab!.click() })
      await vi.waitFor(() => { expect(host.textContent).toContain("Gulf Corp") })
      expect(host.textContent).toContain("100.125")
      expect(host.textContent).toContain("123.456")

      const kwdFlashTab = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Manager's flash"))
      await act(async () => { kwdFlashTab!.click() })
      await vi.waitFor(() => { expect(host.textContent).toContain("د.ك12.345") })
      expect(host.textContent).not.toContain("UGX ")
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("AuditPack: foreign_drawers formats each drawer using its own currency decimal places (0dp UGX, 2dp USD, 3dp KWD)", async () => {
    const prevLocale = localeRef.value
    try {
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "USD", currency_symbol: "$" }
      await loadLocale()
      rpc.mockImplementation(async (method: string) => method === "kamra.night_audit.night_audit_pack" ? {
        audit: "NA-FX-DRAWERS",
        run: { name: "NA-FX-DRAWERS", status: "Completed", business_date: "2026-11-23" },
        has_pack: true, can_rebuild: true,
        pack: {
          property: "KH41-USD", property_name: "KH41-USD", currency: "USD", currency_symbol: "$",
          business_date: "2026-11-23", generated_at: "2026-11-24 02:00",
          reports: [{ key: "cashier_summary", title: "Cashier summary" }],
          cashier_sessions: [{
            session: "CS-FX-1", cashier_id: "C-01", status: "Closed",
            opening_float: 100, cash: 200, card: 0, upi: 0, paid_outs: 0,
            expected_cash: 300, counted_cash: 300, variance: 0,
            foreign_drawers: [
              { currency: "UGX", expected_fx: 42000, variance_fx: -500 },
              { currency: "USD", expected_fx: 125.75, variance_fx: 0.25 },
              { currency: "KWD", expected_fx: 12.345, variance_fx: -0.002 },
            ],
          }],
        },
      } : null)
      await act(async () => {
        root.render(
          <MemoryRouter basename="/kamra" initialEntries={["/kamra"]}>
            <AuditPackView key="pack-fx-drawers" audit="NA-FX-DRAWERS" embedded />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("C-01") })
      expect(host.textContent).toContain("UGX 42,000 (-500)")
      expect(host.textContent).not.toContain("42000.00")
      expect(host.textContent).not.toContain("42,000.00")
      expect(host.textContent).toContain("USD 125.75 (0.25)")
      expect(host.textContent).toContain("KWD 12.345 (-0.002)")
      expect(host.textContent).not.toContain("KWD 12.35")
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("EndOfDayWizard: does not classify a 0.005 KWD departure as zero-balance for quick checkout", async () => {
    const prevLocale = localeRef.value
    try {
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "د.ك" }
      await loadLocale()
      rpc.mockImplementation(async (method: string) =>
        method === "kamra.night_audit.eod_session"
          ? {
              property: "KH41-KWD", property_name: "KH41-KWD", currency: "KWD", currency_symbol: "د.ك",
              business_date: "2026-11-24", server_date: "2026-11-24", server_time: "23:00", property_now: "2026-11-24 23:00",
              require_cashier_pin: 0, blind_count: 0, high_balance_threshold: 0,
              auto_audit_with_blockers: "warn", reports: [], audit: "NA-KWD-EPS", ran: false, status: "Draft",
              current_step: 0, notes: "", acknowledgements: [], sessions: [],
              steps: [{
                index: 0, key: "review", title: "Review",
                checks: ["departures_due"], status: "blocked", count: 1, blocking: ["departures_due"],
              }],
              checks: [{
                key: "departures_due", title: "Departures still in house", severity: "block", count: 1,
                action: "Check out or extend.",
                items: [{
                  reservation: "RES-KWD-0005", guest_name: "Five Fils Guest", room: "K-05",
                  check_out_date: "2026-11-24", balance: 0.005, rate: 0.005,
                }],
              }],
            }
          : null,
      )
      await act(async () => {
        root.render(
          <MemoryRouter key="eod-kwd-eps" basename="/kamra" initialEntries={["/kamra/end-of-day/KH41-KWD"]}>
            <App />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => { expect(host.textContent).toContain("Five Fils Guest") }, { timeout: 5000 })
      expect(host.textContent).toContain("0.005")
      expect(host.textContent).not.toContain("Quick check out 1 zero-balance departures")
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("CheckOutDialog and splitPayment: enforce KWD 3dp EPS (0.005 KWD is unpaid) and preserve 12.345 / 0.005", async () => {
    const prevLocale = localeRef.value
    try {
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "د.ك" }
      await loadLocale()

      // 1. splitPayment helpers preserve KWD 3dp (12.345 & 0.005, never rounding to 12.35 or skipping 0.005)
      const line12345 = [{ id: "1", mode: "Cash", amount: "12.345", reference: "", key: "k1" }]
      expect(splitTotals(line12345, 12.345, "KWD")).toEqual({ entered: 12.345, left: 0 })
      expect(splitProblem(line12345, 12.345, (s) => s, "KWD")).toBeNull()
      expect(allocate(line12345, [{ folio: "FOL-1", amount: 12.345 }], "KWD")).toEqual([
        { folio: "FOL-1", mode: "Cash", amount: 12.345, reference: undefined, kind: "Payment", idempotency_key: "k1:FOL-1" },
      ])

      const line0005 = [{ id: "2", mode: "Cash", amount: "0.005", reference: "", key: "k2" }]
      expect(splitTotals(line0005, 0.005, "KWD")).toEqual({ entered: 0.005, left: 0 })
      expect(splitProblem(line0005, 0.005, (s) => s, "KWD")).toBeNull()
      expect(allocate(line0005, [{ folio: "FOL-2", amount: 0.005 }], "KWD")).toEqual([
        { folio: "FOL-2", mode: "Cash", amount: 0.005, reference: undefined, kind: "Payment", idempotency_key: "k2:FOL-2" },
      ])
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })

  it("CheckOutDialog: treats 0.005 KWD as unpaid using currency-aware EPS (shows Why this total)", async () => {
    const prevLocale = localeRef.value
    try {
      localeRef.value = { ...prevLocale, locale: "en-US", currency: "KWD", currency_symbol: "د.ك" }
      await loadLocale()
      const blockerMsg = "Collect د.ك0.005 before departure."
      rpc.mockImplementation(async (method: string) => {
        if (method === "kamra.api.checkout_context") {
          return {
            reservation: {
              name: "RES-KWD-5FILS", status: "Checked In", guest: "G-5", guest_name: "Five Fils Guest",
              company: null, company_name: null, group_booking: null,
              room: "KH41-KWD-K05", room_number: "K05", room_type_name: "KSTD",
              check_in_date: "2026-11-23", check_out_date: "2026-11-24",
            },
            currency: "KWD", currency_symbol: "د.ك", payment_modes: ["Cash"], pin_required: false,
            till_open: true, till: { open: true, required: false, can_open: false, who_can_open: [] },
            folios: [{
              folio: "FOL-KWD-5", name: "FOL-KWD-5", folio_type: "Guest", status: "Open",
              invoice_number: null, balance: 0.005, grand_total: 0.005, paid_total: 0,
              refundable: 0, city_ledger_company: null, city_ledger_company_name: null,
              can_city_ledger: false, side: "guest", has_charges: true, lines: [],
            }],
            groups: {},
            bill_split: {
              company: null, on_folio_now: 0, will_post: 0.005, at_checkout: 0.005,
              will_post_lines: [{ charge_type: "Room", description: "Room night", posting_date: "2026-11-23", amount: 0.005, gst_amount: 0, folio: "FOL-KWD-5" }],
              pending_not_on_folio: 0.005,
            },
            totals: { charges: 0.005, paid: 0, balance: 0.005, owed: 0.005, refund_due: 0, to_city_ledger: 0 },
            billing: { company: null, company_name: null, rules: [] },
            city_ledger: [], credit: null, deposit: null,
            collect: [{ folio: "FOL-KWD-5", folio_type: "Guest", amount: 0.005 }],
            refunds: [], pending_bills: [],
            late_checkout: null, early_departure: null, companions: [],
            blockers: [{ code: "owed", step: "settle", amount: 0.005, message: blockerMsg }],
            notices: [], settled: false,
            actions: { can_checkout: false, can_withhold_deposit: false, can_check_out_role: true },
            sop: { steps: [], next_tip: blockerMsg },
          }
        }
        return null
      })
      await act(async () => {
        root.render(
          <MemoryRouter>
            <CheckOutDialog reservation="RES-KWD-5FILS" onDone={() => undefined} onClose={() => undefined} />
          </MemoryRouter>,
        )
      })
      await vi.waitFor(() => {
        expect(host.textContent).toContain("Five Fils Guest")
      })
      // Review step must show "Why this total" because 0.005 KWD > KWD EPS (0.0005), NOT hidden by EPS=0.009
      expect(host.textContent).toContain("Why this total")
      expect(host.textContent).toContain("د.ك0.005")
    } finally {
      localeRef.value = prevLocale
      await loadLocale()
    }
  })
})

it("offers Night Audit in the finance navigation used by the launcher and palette for Accounts Manager", () => {
  const apps = visibleApps(["Accounts Manager"], ["finance"])
  expect(apps.flatMap(app => app.items.map(item => item.to))).toContain("/end-of-day")
})
