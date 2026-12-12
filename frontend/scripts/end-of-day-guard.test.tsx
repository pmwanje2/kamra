// @vitest-environment jsdom
/**
 * Strict RED -> GREEN frontend tests for Kamra K-DAYCLOSE-2:
 * - Structured API & refusal wire contract (eod.ts + api.ts): expected_business_date,
 *   early-close override params, recoverStuckBusinessDate CAS, day_close_refusal extraction
 * - Component 1: Recently Closed Information MessageStrip (EndOfDay & EndOfDayWizard,
 *   Scheduled vs Manual copy, sees_figures() redaction, one-click Audit Pack navigation)
 * - Component 2: Server-driven 6-state Close Window Gate MessageStrip & CTA state machine
 *   (catching_up, eligible, early_blocked, early_override_eligible, future_blocked, stuck_date)
 * - Component 3: Mandatory Normal-Close Confirmation Dialog (ConfirmCloseDialog)
 * - Component 4: Privileged Early-Close Override Dialog (EarlyCloseOverrideDialog)
 * - Component 5: Stale-Tab Optimistic Concurrency Recovery Dialog (StaleDateConflictDialog)
 *   for HSP-NA-011 / HSP-NA-DATE-CONFLICT + clean HSP-NA-012..018 / HSP-NA-016 error handling
 * - Component 6: Settings ModulePage effective_floor_notice Information MessageStrip
 * - 8-language i18n parity, catalog.csv integrity, white-label purity, and RTL logical CSS
 */
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import EndOfDay from "../src/screens/EndOfDay"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"
import { ModulePage } from "../src/screens/settings/ModulePage"
import type { SettingsModule } from "../src/screens/settings/api"
import * as eod from "../src/lib/eod"
import { adoptUiLocale } from "../src/lib/money"
import { setLang } from "../src/lib/dir"
import ar from "../src/i18n/locales/ar.json"
import de from "../src/i18n/locales/de.json"
import es from "../src/i18n/locales/es.json"
import fil from "../src/i18n/locales/fil.json"
import fr from "../src/i18n/locales/fr.json"
import id from "../src/i18n/locales/id.json"
import pt from "../src/i18n/locales/pt.json"
import zhCN from "../src/i18n/locales/zh-CN.json"

const { rpc, useRealCall } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), useRealCall: { current: false } }
})

vi.mock("../src/lib/api", async (original) => {
  const actual = await original<typeof import("../src/lib/api")>()
  return {
    ...actual,
    call: (method: string, params?: Record<string, unknown>) =>
      useRealCall.current ? actual.call(method, params) : rpc(method, params),
    getCurrentProperty: () => "Tankhill Inn By SEB",
  }
})
vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({ status: "authed", user: "auditor@tankhill.test", roles: ["Night Auditor", "Finance", "Hotel Admin"] }),
}))
vi.mock("../src/lib/cashierAuth", () => ({
  useCashierAuth: () => ({ withPin: async (fn: (pin: string) => unknown) => fn("1234") }),
}))
vi.mock("../src/screens/AuditPack", async (original) => ({
  ...(await original<typeof import("../src/screens/AuditPack")>()),
  AuditPackView: () => <div data-testid="audit-pack-stub" />,
}))

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const FORBIDDEN_VENDOR_RE = /(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|Tridz|BuildSuite|HeyKoala)(?![a-z0-9])/i
const PHYSICAL_DIR_RE = /\b(?:text-left|text-right|ml-|mr-|pl-|pr-)\b/

const REASON_CODES = [
  { code: "SEASONAL_SHUTDOWN", label: "Seasonal / temporary property closure" },
  { code: "EMERGENCY_EARLY_CLOSE", label: "Emergency / force majeure early close" },
  { code: "PROPERTY_TRANSFER_CUTOVER", label: "Ownership transfer / system cutover" },
  { code: "AUDIT_CORRECTION_APPROVED", label: "Finance-approved audit alignment" },
  { code: "OTHER", label: "Other (explain in rationale)" },
]

function makeLastClosedAudit(overrides: Record<string, unknown> = {}) {
  return {
    audit: "AUDIT-2026-12-11-Tankhill Inn By SEB",
    business_date: "2026-12-11",
    status: "Completed",
    run_trigger: "Scheduled",
    run_by: "Administrator",
    run_by_name: "Automatic Night Audit",
    closed_at_utc: "2026-12-12T00:00:55Z",
    closed_at_property_local: "2026-12-12T03:00:55+03:00",
    elapsed_minutes: 4,
    room_charges_posted: 6,
    amount_posted: null as number | null,
    no_shows_flagged: 1,
    exceptions: 0,
    has_pack: true,
    early_close_override: false,
    ...overrides,
  }
}

function makeCloseWindow(overrides: Record<string, unknown> = {}) {
  return {
    state: "early_blocked",
    expected_business_date: "2026-12-12",
    earliest_manual_close_time: "22:00",
    earliest_manual_close_at_local: "2026-12-12T22:00:00+03:00",
    earliest_manual_close_at_utc: "2026-12-12T19:00:00Z",
    cooldown_minutes: 120,
    cooldown_until_local: "2026-12-12T05:00:55+03:00",
    cooldown_until_utc: "2026-12-12T02:00:55Z",
    eligible_at_local: "2026-12-12T22:00:00+03:00",
    eligible_at_utc: "2026-12-12T19:00:00Z",
    seconds_until_eligible: 68082,
    policy_source: "company_floor",
    recently_closed: true,
    recently_closed_window_minutes: 360,
    auto_audit_enabled: true,
    auto_audit_next_run_local: "2026-12-13T03:00:00+03:00",
    early_close_override_allowed: false,
    early_close_reason_codes: REASON_CODES,
    ...overrides,
  }
}

function makeWizardState(overrides: Record<string, unknown> = {}) {
  return {
    property: "Tankhill Inn By SEB",
    property_name: "Tankhill Inn By SEB",
    property_timezone: "Africa/Kampala",
    property_date: "2026-12-12",
    currency: "UGX",
    currency_symbol: "UGX ",
    business_date: "2026-12-12",
    open_business_date: "2026-12-12",
    server_date: "2026-12-12",
    server_time: "00:05",
    property_now: "2026-12-12T03:05:18+03:00",
    property_now_utc: "2026-12-12T00:05:18Z",
    require_cashier_pin: 0,
    blind_count: 0,
    high_balance_threshold: 0,
    auto_audit_with_blockers: "Hold and alert",
    reports: [],
    audit: "AUDIT-2026-12-12-Tankhill Inn By SEB",
    ran: false,
    status: "Draft",
    current_step: 1,
    notes: "",
    acknowledgements: [],
    checks: [],
    steps: [],
    sessions: [],
    can_recover: true,
    can_acknowledge: true,
    can_close: true,
    stuck_date: null,
    last_closed_audit: makeLastClosedAudit(),
    close_window: makeCloseWindow(),
    ...overrides,
  }
}

function makeOverviewRow(overrides: Record<string, unknown> = {}) {
  return {
    property: "Tankhill Inn By SEB",
    property_name: "Tankhill Inn By SEB",
    property_timezone: "Africa/Kampala",
    property_date: "2026-12-12",
    business_date: "2026-12-12",
    property_now: "2026-12-12T03:05:18+03:00",
    property_now_utc: "2026-12-12T00:05:18Z",
    arrivals_pending: 0,
    departures_pending: 0,
    open_cashiers: 0,
    open_pos_bills: 0,
    blockers: 0,
    blocker_keys: [],
    draft_step: null,
    next_auto_run: "2026-12-13 03:00:00",
    held: null,
    stuck_date: null,
    can_recover: true,
    can_close: true,
    last_closed_audit: makeLastClosedAudit(),
    close_window: makeCloseWindow(),
    last_run: {
      audit: "AUDIT-2026-12-11-Tankhill Inn By SEB",
      business_date: "2026-12-11",
      status: "Completed",
      run_trigger: "Scheduled",
      has_pack: true,
    },
    ...overrides,
  }
}

function PackRouteStub() {
  const { audit } = useParams()
  return <div data-testid="pack-route">{decodeURIComponent(audit ?? "")}</div>
}

let host: HTMLDivElement
let root: Root

function findButton(label: RegExp, container: ParentNode = host): HTMLButtonElement | undefined {
  return [...container.querySelectorAll("button")].find((b) => label.test(b.textContent ?? ""))
}

function setFieldValue(el: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement, val: string) {
  const proto =
    el instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : el instanceof HTMLSelectElement
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, val)
  el.dispatchEvent(new Event("input", { bubbles: true }))
  el.dispatchEvent(new Event("change", { bubbles: true }))
}

function parseCsvKeys(text: string): Set<string> {
  const clean = text.charCodeAt(0) === 0xfeff ? text.slice(1) : text
  const rows: string[][] = []
  let row: string[] = []
  let field = ""
  let quoted = false
  for (let i = 0; i < clean.length; i++) {
    const c = clean[i]
    if (quoted) {
      if (c === '"' && clean[i + 1] === '"') {
        field += '"'
        i++
      } else if (c === '"') {
        quoted = false
      } else {
        field += c
      }
    } else if (c === '"') {
      quoted = true
    } else if (c === ",") {
      row.push(field)
      field = ""
    } else if (c === "\n" || c === "\r") {
      if (c === "\r" && clean[i + 1] === "\n") i++
      row.push(field)
      if (row.some((cell) => cell.length)) rows.push(row)
      row = []
      field = ""
    } else {
      field += c
    }
  }
  if (field.length || row.length) {
    row.push(field)
    if (row.some((cell) => cell.length)) rows.push(row)
  }
  const keyCol = rows[0]?.indexOf("key") ?? 0
  return new Set(rows.slice(1).map((r) => r[keyCol]).filter(Boolean))
}

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  useRealCall.current = false
  rpc.mockReset()
  setLang("en")
  document.documentElement.dir = "ltr"
  adoptUiLocale({ currency: "UGX", currency_symbol: "UGX ", locale: "en-GB", decimals: 0 })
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
  useRealCall.current = false
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe("K-DAYCLOSE-2 API contract & structured day_close_refusal parsing", () => {
  it("transmits expected_business_date, early-close override fields, and recover CAS to Frappe endpoints", async () => {
    rpc.mockResolvedValue({ ok: true, audit: "AUDIT-2026-12-12-Tankhill Inn By SEB", next_business_date: "2026-12-13" })

    await eod.runNightAudit("Tankhill Inn By SEB", {
      business_date: "2026-12-12",
      expected_business_date: "2026-12-12",
      early_close_override: 1,
      early_close_reason_code: "EMERGENCY_EARLY_CLOSE",
      early_close_rationale: "Emergency generator cutover approved by GM",
      confirm_business_date: "2026-12-12",
    })
    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.run_night_audit",
      expect.objectContaining({
        property: "Tankhill Inn By SEB",
        business_date: "2026-12-12",
        expected_business_date: "2026-12-12",
        early_close_override: 1,
        early_close_reason_code: "EMERGENCY_EARLY_CLOSE",
        early_close_rationale: "Emergency generator cutover approved by GM",
        confirm_business_date: "2026-12-12",
      }),
    )

    await eod.recoverStuckBusinessDate("Tankhill Inn By SEB", "2026-12-11")
    expect(rpc).toHaveBeenLastCalledWith("kamra.night_audit.recover_stuck_business_date", {
      property: "Tankhill Inn By SEB",
      expected_business_date: "2026-12-11",
    })
  })

  it("extracts structured day_close_refusal from Frappe HTTP error responses without brittle string hacks", async () => {
    useRealCall.current = true
    const refusalPayload = {
      rule_id: "HSP-NA-011",
      reason_code: "HSP-NA-DATE-CONFLICT",
      stage: "optimistic_lock_conflict",
      recoverable: true,
      retryable: false,
      field: "expected_business_date",
      message: "HSP-NA-011: Business date 2026-12-11 was already closed automatically at 2026-12-12T03:00:55+03:00.",
      expected: {
        current_business_date: "2026-12-12",
        closed_audit: "AUDIT-2026-12-11-Tankhill Inn By SEB",
        closed_trigger: "Scheduled",
        closed_at_local: "2026-12-12T03:00:55+03:00",
      },
      last_closed_audit: makeLastClosedAudit(),
    }
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            day_close_refusal: refusalPayload,
            exc_type: "TimestampMismatchError",
            exception: "frappe.exceptions.TimestampMismatchError: " + refusalPayload.message,
            _server_messages: JSON.stringify([JSON.stringify({ message: refusalPayload.message, raise_exception: 1 })]),
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        ),
      ),
    )

    let caught: unknown
    try {
      await eod.runNightAudit("Tankhill Inn By SEB", {
        business_date: "2026-12-11",
        expected_business_date: "2026-12-11",
      })
    } catch (err) {
      caught = err
    }

    expect(caught).toBeDefined()
    const parser = (eod as Record<string, unknown>).parseDayCloseRefusal as
      | ((err: unknown) => { rule_id: string; reason_code: string; expected?: { current_business_date?: string } } | null)
      | undefined
    expect(typeof parser).toBe("function")
    const parsed = parser!(caught)
    expect(parsed).toMatchObject({
      rule_id: "HSP-NA-011",
      reason_code: "HSP-NA-DATE-CONFLICT",
      stage: "optimistic_lock_conflict",
      expected: { current_business_date: "2026-12-12" },
    })
    expect((caught as { day_close_refusal?: unknown }).day_close_refusal).toMatchObject({
      rule_id: "HSP-NA-011",
      reason_code: "HSP-NA-DATE-CONFLICT",
    })
  })
})

describe("K-DAYCLOSE-2 Component 1 — Recently Closed Information MessageStrip", () => {
  it("renders SAP Fiori sky Info strip for Scheduled close without leaking null/NaN when sees_figures is false, and navigates to Audit Pack", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") return makeWizardState()
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
            <Route path="/end-of-day/pack/:audit" element={<PackRouteStub />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const strip = host.querySelector('[data-testid="recently-closed-strip"]')
    expect(strip).not.toBeNull()
    expect(strip!.className).toContain("border-sky-200")
    expect(strip!.className).toContain("bg-sky-50")
    expect(strip!.className).toContain("text-sky-900")
    expect(strip!.textContent).toContain("11 Dec 2026")
    expect(strip!.textContent).toContain("03:00")
    expect(strip!.textContent).toContain("6 room nights")
    expect(strip!.textContent).toContain("1 no-shows")
    expect(strip!.textContent).toContain("12 Dec 2026")
    expect(strip!.textContent).not.toMatch(/null|NaN|undefined/i)
    expect(strip!.textContent).not.toContain("posted")
    expect(strip!.innerHTML).not.toMatch(PHYSICAL_DIR_RE)
    expect(strip!.textContent).not.toMatch(FORBIDDEN_VENDOR_RE)

    const packBtn = findButton(/View 11 Dec 2026 Audit Pack/, strip!)
    expect(packBtn).toBeDefined()
    await act(async () => packBtn!.click())
    expect(host.querySelector('[data-testid="pack-route"]')?.textContent).toBe("AUDIT-2026-12-11-Tankhill Inn By SEB")
  })

  it("renders Manual variant with actor name and formatted amount when sees_figures is true, and hides pack button when has_pack is false", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          last_closed_audit: makeLastClosedAudit({
            run_trigger: "Manual",
            run_by: "nampomba@tankhill.test",
            run_by_name: "Grace Nampomba",
            amount_posted: 1250000,
            has_pack: false,
          }),
        })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const strip = host.querySelector('[data-testid="recently-closed-strip"]')
    expect(strip).not.toBeNull()
    expect(strip!.textContent).toContain("closed manually by Grace Nampomba")
    expect(strip!.textContent).toContain("UGX 1,250,000")
    expect(findButton(/Audit Pack/, strip!)).toBeUndefined()
  })

  it("renders Recently Closed Information MessageStrip and Opens badge on EndOfDay overview card", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_overview") return [makeOverviewRow()]
      if (method === "kamra.night_audit.night_audit_history") return []
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day"]}>
          <Routes>
            <Route path="/end-of-day" element={<EndOfDay />} />
            <Route path="/end-of-day/pack/:audit" element={<PackRouteStub />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const strip = host.querySelector('[data-testid="recently-closed-strip"]')
    expect(strip).not.toBeNull()
    expect(strip!.className).toContain("border-sky-200")
    expect(strip!.className).toContain("bg-sky-50")
    expect(strip!.textContent).toContain("11 Dec 2026")
    expect(host.textContent).toContain("Opens 22:00")
    expect(host.textContent).not.toMatch(/null|NaN/)

    const packBtn = findButton(/View 11 Dec 2026 Audit Pack/, strip!)
    expect(packBtn).toBeDefined()
    await act(async () => packBtn!.click())
    expect(host.querySelector('[data-testid="pack-route"]')?.textContent).toBe("AUDIT-2026-12-11-Tankhill Inn By SEB")
  })
})

describe("K-DAYCLOSE-2 Component 2 — Server-driven 6-state Close Window Gate & CTA state machine", () => {
  it("early_blocked: shows Opens 22:00 badge, Warning strip with cooldown and next auto audit, disables Close with aria-describedby, and hides override button", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") return makeWizardState()
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Opens 22:00")
    const gate = host.querySelector("#audit-close-window-gate")
    expect(gate).not.toBeNull()
    expect(gate!.textContent).toContain("22:00")
    expect(gate!.textContent).toContain("05:00")
    expect(gate!.textContent).toContain("13 Dec 2026")
    expect(gate!.textContent).toContain("03:00")

    const closeBtn = findButton(/^Close 12 Dec 2026/)
    expect(closeBtn).toBeDefined()
    expect(closeBtn!.disabled).toBe(true)
    expect(closeBtn!.getAttribute("aria-describedby")).toContain("audit-close-window-gate")
    expect(findButton(/Early Close \(Admin Override\)/)).toBeUndefined()
  })

  it("early_override_eligible: disables primary Close button, shows emergency note, and reveals Early Close (Admin Override) CTA", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          close_window: makeCloseWindow({
            state: "early_override_eligible",
            early_close_override_allowed: true,
          }),
        })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Opens 22:00")
    expect(host.querySelector("#audit-close-window-gate")?.textContent).toContain("override is available for emergencies")
    expect(findButton(/^Close 12 Dec 2026/)!.disabled).toBe(true)
    const overrideBtn = findButton(/Early Close \(Admin Override\)/)
    expect(overrideBtn).toBeDefined()
    expect(overrideBtn!.disabled).toBe(false)
  })

  it("catching_up: shows Catching up badge, Info strip, enabled Close CTA, and hides override button", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          business_date: "2026-12-10",
          property_date: "2026-12-12",
          close_window: makeCloseWindow({
            state: "catching_up",
            expected_business_date: "2026-12-10",
            recently_closed: false,
            early_close_override_allowed: false,
          }),
        })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Catching up")
    expect(host.querySelector("#audit-close-window-gate")?.textContent).toContain("behind today")
    expect(findButton(/^Close 10 Dec 2026/)!.disabled).toBe(false)
    expect(findButton(/Early Close \(Admin Override\)/)).toBeUndefined()
  })

  it("future_blocked: shows Future date Rose badge, Error strip, disabled Close CTA, and NEVER shows override button", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          business_date: "2026-12-13",
          property_date: "2026-12-12",
          close_window: makeCloseWindow({
            state: "future_blocked",
            expected_business_date: "2026-12-13",
            recently_closed: false,
            early_close_override_allowed: false,
          }),
        })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Future date")
    const gate = host.querySelector("#audit-close-window-gate")
    expect(gate).not.toBeNull()
    expect(gate!.textContent).toContain("ahead of property date")
    const closeBtn = findButton(/^Close 13 Dec 2026/)!
    expect(closeBtn.disabled).toBe(true)
    expect(closeBtn.getAttribute("aria-describedby")).toContain("audit-close-window-gate")
    expect(findButton(/Early Close \(Admin Override\)/)).toBeUndefined()
  })

  it("uses server-driven close_window.state even when client business_date > server_date (timezone divergence)", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          business_date: "2026-12-12",
          server_date: "2026-12-11", // UTC server is still on Dec 11 while property in UTC+13 is late Dec 12
          property_date: "2026-12-12",
          property_now: "2026-12-12T22:30:00+13:00",
          close_window: makeCloseWindow({
            state: "eligible",
            recently_closed: false,
            seconds_until_eligible: 0,
          }),
        })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Ready")
    expect(findButton(/^Close 12 Dec 2026/)!.disabled).toBe(false)
  })

  it("stuck_date: Advance date sends expected_business_date CAS on EndOfDayWizard and EndOfDay", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          business_date: "2026-12-11",
          stuck_date: { audit: "AUDIT-2026-12-11-Tankhill Inn By SEB", status: "Completed", business_date: "2026-12-11" },
          close_window: makeCloseWindow({ state: "stuck_date", expected_business_date: "2026-12-11", recently_closed: false }),
        })
      }
      if (method === "kamra.night_audit.recover_stuck_business_date") {
        return { ok: true, audit: "AUDIT-2026-12-11-Tankhill Inn By SEB", business_date: "2026-12-11", next_business_date: "2026-12-12" }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    expect(host.textContent).toContain("Date stuck")
    expect(findButton(/^Close 11 Dec 2026/)!.disabled).toBe(true)
    await act(async () => findButton(/^Advance date$/)!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.night_audit.recover_stuck_business_date", {
      property: "Tankhill Inn By SEB",
      expected_business_date: "2026-12-11",
    })
  })

  it("stuck_date on EndOfDay overview: Advance date sends expected_business_date CAS and opens StaleDateConflictDialog on HSP-NA-011", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_overview") {
        return [
          makeOverviewRow({
            business_date: "2026-12-11",
            stuck_date: { audit: "AUDIT-2026-12-11-Tankhill Inn By SEB", status: "Completed", business_date: "2026-12-11" },
            close_window: makeCloseWindow({ state: "stuck_date", expected_business_date: "2026-12-11", recently_closed: false }),
          }),
        ]
      }
      if (method === "kamra.night_audit.recover_stuck_business_date") {
        const refusal = {
          rule_id: "HSP-NA-011",
          reason_code: "HSP-NA-DATE-CONFLICT",
          stage: "optimistic_lock_conflict",
          recoverable: true,
          retryable: false,
          message: "HSP-NA-011: Business date 2026-12-11 already advanced.",
          expected: { current_business_date: "2026-12-12", closed_audit: "AUDIT-2026-12-11-Tankhill Inn By SEB" },
          last_closed_audit: makeLastClosedAudit(),
        }
        throw Object.assign(new Error(refusal.message), { status: 409, day_close_refusal: refusal })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day"]}>
          <Routes>
            <Route path="/end-of-day" element={<EndOfDay />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/^Advance date$/)!.click())
    expect(rpc).toHaveBeenCalledWith("kamra.night_audit.recover_stuck_business_date", {
      property: "Tankhill Inn By SEB",
      expected_business_date: "2026-12-11",
    })
    const dialog = host.querySelector('[role="dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.textContent).toContain("Business date 11 Dec 2026 is already closed")
  })
})

describe("K-DAYCLOSE-2 Component 3 — Mandatory Normal-Close Confirmation Dialog", () => {
  it("opens ConfirmCloseDialog with summary details, default-focused Cancel, and submits expected_business_date only after Confirm", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          property_now: "2026-12-12T22:30:00+03:00",
          property_now_utc: "2026-12-12T19:30:00Z",
          checks: [
            { key: "high_balance", title: "High balances", severity: "warn", count: 2, items: [], action: "Review" },
          ],
          acknowledgements: [
            { key: "departures_due", title: "Departures still in house", count: 1, note: "Late flight", by: "auditor@tankhill.test", at: "2026-12-12 22:10" },
          ],
          close_window: makeCloseWindow({
            state: "eligible",
            recently_closed: false,
            seconds_until_eligible: 0,
          }),
        })
      }
      if (method === "kamra.api.run_night_audit") {
        return { audit: "AUDIT-2026-12-12-Tankhill Inn By SEB", next_business_date: "2026-12-13", status: "Completed" }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    // First click opens ConfirmCloseDialog — NEVER invokes run_night_audit directly
    await act(async () => findButton(/^Close 12 Dec 2026/)!.click())
    expect(rpc.mock.calls.filter(([m]) => m === "kamra.api.run_night_audit")).toHaveLength(0)

    const dialog = host.querySelector('[role="dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.textContent).toContain("Confirm Night Audit — 12 Dec 2026")
    expect(dialog!.textContent).toContain("Tankhill Inn By SEB")
    expect(dialog!.textContent).toContain("12 Dec 2026")
    expect(dialog!.textContent).toContain("13 Dec 2026")
    expect(dialog!.textContent).toContain("Unresolved warnings")
    expect(dialog!.textContent).toContain("Overridden blockers")
    expect(dialog!.textContent).toContain("This cannot be undone.")
    expect(dialog!.innerHTML).not.toMatch(PHYSICAL_DIR_RE)

    const cancelBtn = findButton(/^Cancel$/, dialog!)
    expect(cancelBtn).toBeDefined()
    expect(document.activeElement).toBe(cancelBtn)

    // Cancelling closes the modal without running audit
    await act(async () => cancelBtn!.click())
    expect(host.querySelector('[role="dialog"]')).toBeNull()
    expect(rpc.mock.calls.filter(([m]) => m === "kamra.api.run_night_audit")).toHaveLength(0)

    // Reopen and confirm
    await act(async () => findButton(/^Close 12 Dec 2026/)!.click())
    const confirmDialog = host.querySelector('[role="dialog"]')!
    const confirmBtn = findButton(/^Confirm & Close 12 Dec 2026$/, confirmDialog)
    expect(confirmBtn).toBeDefined()
    await act(async () => confirmBtn!.click())

    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.run_night_audit",
      expect.objectContaining({
        property: "Tankhill Inn By SEB",
        business_date: "2026-12-12",
        expected_business_date: "2026-12-12",
      }),
    )
  })
})

describe("K-DAYCLOSE-2 Component 4 — Privileged Early-Close Override Dialog", () => {
  it("enforces reason code, >=15-char rationale with live counter, and exact target date echo before enabling rose critical submit", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          close_window: makeCloseWindow({
            state: "early_override_eligible",
            early_close_override_allowed: true,
          }),
        })
      }
      if (method === "kamra.api.run_night_audit") {
        return {
          audit: "AUDIT-2026-12-12-Tankhill Inn By SEB",
          next_business_date: "2026-12-13",
          status: "Completed",
          early_close_override: true,
          early_close_reason_code: "EMERGENCY_EARLY_CLOSE",
        }
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/Early Close \(Admin Override\)/)!.click())

    const dialog = host.querySelector('[role="dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.textContent).toContain("Early Night Audit Override — 12 Dec 2026")
    expect(dialog!.textContent).toContain("18h 55m before normal window")
    expect(dialog!.textContent).toContain("13 Dec 2026")
    expect(dialog!.textContent).toContain("Future calendar date!")
    expect(dialog!.textContent).toContain("alert Hotel Admin and Finance")
    expect(dialog!.textContent).toContain("0 / 15 min characters")
    expect(dialog!.innerHTML).not.toMatch(PHYSICAL_DIR_RE)

    const submitBtn = findButton(/^Override & Close 12 Dec 2026 Early$/, dialog!)
    expect(submitBtn).toBeDefined()
    expect(submitBtn!.className).toContain("bg-rose-600")
    expect(submitBtn!.className).toContain("text-white")
    expect(submitBtn!.disabled).toBe(true)

    const reasonSelect = dialog!.querySelector<HTMLSelectElement>('select[name="early_close_reason_code"]')!
    const rationaleInput = dialog!.querySelector<HTMLTextAreaElement>('textarea[name="early_close_rationale"]')!
    const confirmInput = dialog!.querySelector<HTMLInputElement>('input[name="confirm_business_date"]')!
    expect(reasonSelect).not.toBeNull()
    expect(rationaleInput).not.toBeNull()
    expect(confirmInput).not.toBeNull()
    expect([...reasonSelect.options].map((o) => o.value)).toContain("EMERGENCY_EARLY_CLOSE")

    // 1. Select reason only -> still disabled
    await act(async () => setFieldValue(reasonSelect, "EMERGENCY_EARLY_CLOSE"))
    expect(submitBtn!.disabled).toBe(true)

    // 2. Short rationale (<15 trimmed chars) -> live counter updates, still disabled
    await act(async () => setFieldValue(rationaleInput, "  short  "))
    expect(dialog!.textContent).toContain("5 / 15 min characters")
    expect(submitBtn!.disabled).toBe(true)

    // 3. Repeated single character (>=15 chars but <3 distinct alnum) -> still disabled
    await act(async () => setFieldValue(rationaleInput, "aaaaaaaaaaaaaaa"))
    await act(async () => setFieldValue(confirmInput, "2026-12-12"))
    expect(submitBtn!.disabled).toBe(true)

    // 4. Valid rationale but wrong date -> still disabled
    const validRationale = "Emergency municipal power cutover approved by GM"
    await act(async () => setFieldValue(rationaleInput, `  ${validRationale}  `))
    expect(dialog!.textContent).toContain(`${validRationale.length} / 15 min characters`)
    await act(async () => setFieldValue(confirmInput, "2026-12-11"))
    expect(submitBtn!.disabled).toBe(true)

    // 5. All 3 inputs valid -> enabled & submits exact payload
    await act(async () => setFieldValue(confirmInput, "2026-12-12"))
    expect(submitBtn!.disabled).toBe(false)

    await act(async () => submitBtn!.click())
    expect(rpc).toHaveBeenCalledWith(
      "kamra.api.run_night_audit",
      expect.objectContaining({
        property: "Tankhill Inn By SEB",
        business_date: "2026-12-12",
        expected_business_date: "2026-12-12",
        early_close_override: 1,
        early_close_reason_code: "EMERGENCY_EARLY_CLOSE",
        early_close_rationale: validRationale,
        confirm_business_date: "2026-12-12",
      }),
    )
  })
})

describe("K-DAYCLOSE-2 Component 5 — Stale-Tab Optimistic Concurrency Recovery & Refusal Handling", () => {
  it("opens StaleDateConflictDialog on HSP-NA-011 without stack trace or auto-retry, supports Inspect Pack & Reload", async () => {
    const staleState = makeWizardState({
      business_date: "2026-12-11",
      open_business_date: "2026-12-11",
      property_now: "2026-12-12T02:55:00+03:00",
      last_closed_audit: null,
      close_window: makeCloseWindow({
        state: "catching_up",
        expected_business_date: "2026-12-11",
        recently_closed: false,
      }),
    })
    const reloadedState = makeWizardState()

    let sessionCalls = 0
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        sessionCalls++
        return sessionCalls === 1 ? staleState : reloadedState
      }
      if (method === "kamra.api.run_night_audit") {
        const refusal = {
          rule_id: "HSP-NA-011",
          reason_code: "HSP-NA-DATE-CONFLICT",
          stage: "optimistic_lock_conflict",
          recoverable: true,
          retryable: false,
          field: "expected_business_date",
          message: "HSP-NA-011: Business date 2026-12-11 was already closed automatically at 2026-12-12T03:00:55+03:00.",
          expected: {
            current_business_date: "2026-12-12",
            closed_audit: "AUDIT-2026-12-11-Tankhill Inn By SEB",
            closed_trigger: "Scheduled",
            closed_at_local: "2026-12-12T03:00:55+03:00",
          },
          last_closed_audit: makeLastClosedAudit(),
        }
        throw Object.assign(new Error(refusal.message), {
          status: 409,
          day_close_refusal: refusal,
          body: JSON.stringify({
            day_close_refusal: refusal,
            exc: "Traceback (most recent call last): File \"folio.py\", line 99",
          }),
        })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
            <Route path="/end-of-day/pack/:audit" element={<PackRouteStub />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/^Close 11 Dec 2026/)!.click())
    await act(async () => findButton(/^Confirm & Close 11 Dec 2026$/)!.click())

    // NEVER auto-retries for 2026-12-12!
    expect(rpc.mock.calls.filter(([m]) => m === "kamra.api.run_night_audit")).toHaveLength(1)
    expect(sessionCalls).toBe(1)

    const dialog = host.querySelector('[role="dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.textContent).toContain("Business date 11 Dec 2026 is already closed")
    expect(dialog!.textContent).toContain("03:00")
    expect(dialog!.textContent).toContain("No changes were made to 12 Dec 2026.")
    expect(dialog!.textContent).not.toContain("Traceback")
    expect(dialog!.innerHTML).not.toMatch(PHYSICAL_DIR_RE)
    expect(findButton(/Inspect 11 Dec 2026 Audit Pack/, dialog!)).toBeDefined()

    // Click Reload End of Day (12 Dec 2026) -> closes modal & transitions to 12 Dec 2026 early_blocked state
    const reloadBtn = findButton(/Reload End of Day \(12 Dec 2026\)/, dialog!)
    expect(reloadBtn).toBeDefined()
    await act(async () => reloadBtn!.click())

    expect(host.querySelector('[role="dialog"]')).toBeNull()
    expect(sessionCalls).toBe(2)
    expect(host.querySelector('[data-testid="recently-closed-strip"]')).not.toBeNull()
    expect(host.querySelector("#audit-close-window-gate")).not.toBeNull()
  })

  it("navigates to Audit Pack when clicking Inspect Audit Pack inside StaleDateConflictDialog", async () => {
    const staleState = makeWizardState({
      business_date: "2026-12-11",
      close_window: makeCloseWindow({ state: "catching_up", expected_business_date: "2026-12-11", recently_closed: false }),
    })
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") return staleState
      if (method === "kamra.api.run_night_audit") {
        const refusal = {
          rule_id: "HSP-NA-011",
          reason_code: "HSP-NA-DATE-CONFLICT",
          stage: "optimistic_lock_conflict",
          recoverable: true,
          retryable: false,
          message: "HSP-NA-011: Business date already closed.",
          expected: {
            current_business_date: "2026-12-12",
            closed_audit: "AUDIT-2026-12-11-Tankhill Inn By SEB",
            closed_trigger: "Manual",
            closed_at_local: "2026-12-12T03:00:55+03:00",
          },
          last_closed_audit: makeLastClosedAudit({ run_trigger: "Manual", run_by_name: "Grace Nampomba" }),
        }
        throw Object.assign(new Error(refusal.message), { status: 409, day_close_refusal: refusal })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
            <Route path="/end-of-day/pack/:audit" element={<PackRouteStub />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/^Close 11 Dec 2026/)!.click())
    await act(async () => findButton(/^Confirm & Close 11 Dec 2026$/)!.click())

    const dialog = host.querySelector('[role="dialog"]')!
    expect(dialog.textContent).toContain("closed manually by Grace Nampomba")
    await act(async () => findButton(/Inspect 11 Dec 2026 Audit Pack/, dialog)!.click())
    expect(host.querySelector('[data-testid="pack-route"]')?.textContent).toBe("AUDIT-2026-12-11-Tankhill Inn By SEB")
  })

  it("opens StaleDateConflictDialog when recoverStuckBusinessDate rejects with HSP-NA-011", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({
          business_date: "2026-12-11",
          stuck_date: { audit: "AUDIT-2026-12-11-Tankhill Inn By SEB", status: "Completed", business_date: "2026-12-11" },
          close_window: makeCloseWindow({ state: "stuck_date", expected_business_date: "2026-12-11", recently_closed: false }),
        })
      }
      if (method === "kamra.night_audit.recover_stuck_business_date") {
        const refusal = {
          rule_id: "HSP-NA-011",
          reason_code: "HSP-NA-DATE-CONFLICT",
          stage: "optimistic_lock_conflict",
          recoverable: true,
          retryable: false,
          message: "HSP-NA-011: Business date 2026-12-11 already advanced.",
          expected: { current_business_date: "2026-12-12", closed_audit: "AUDIT-2026-12-11-Tankhill Inn By SEB" },
          last_closed_audit: makeLastClosedAudit(),
        }
        throw Object.assign(new Error(refusal.message), { status: 409, day_close_refusal: refusal })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/^Advance date$/)!.click())
    const dialog = host.querySelector('[role="dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.textContent).toContain("Business date 11 Dec 2026 is already closed")
  })

  it("surfaces retryable HSP-NA-016 lock busy notice cleanly with a Reload button", async () => {
    const eligibleState = makeWizardState({
      close_window: makeCloseWindow({ state: "eligible", recently_closed: false, seconds_until_eligible: 0 }),
    })
    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.night_audit.eod_session") return eligibleState
      if (method === "kamra.api.run_night_audit") {
        const refusal = {
          rule_id: "HSP-NA-016",
          reason_code: "HSP-NA-LOCK-BUSY",
          stage: "optimistic_lock_conflict",
          recoverable: true,
          retryable: true,
          message: "HSP-NA-016: Another night audit operation is already in progress for this property. Wait a moment and reload End of Day.",
          expected: { retry_after_ms: 3000 },
        }
        throw Object.assign(new Error(refusal.message), { status: 409, day_close_refusal: refusal })
      }
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/^Close 12 Dec 2026/)!.click())
    await act(async () => findButton(/^Confirm & Close 12 Dec 2026$/)!.click())

    const lockBanner = host.querySelector('[data-testid="eod-lock-busy-notice"]')
    expect(lockBanner).not.toBeNull()
    expect(lockBanner!.textContent).toContain("already in progress")
    expect(findButton(/^Reload$/, lockBanner!)).toBeDefined()
    expect(host.textContent).not.toContain("Traceback")
  })
})

describe("K-DAYCLOSE-2 Component 6 — Settings ModulePage effective_floor_notice strip", () => {
  const baseModule = (notice?: string | null): SettingsModule => ({
    id: "front-desk",
    title: "Front Desk",
    description: "Check-in, checkout, and night audit",
    group: "modules",
    toggle: false,
    enabled: true,
    editors: ["Hotel Admin"],
    can_edit: true,
    related: [],
    sections: [
      {
        id: "nightaudit",
        title: "Night audit schedule & closing guardrails",
        description: "Automatic schedule and manual close protection",
        ...(notice !== undefined ? { effective_floor_notice: notice } : {}),
        settings: [
          {
            key: "na_earliest_manual_close_time",
            label: "Earliest manual close time",
            type: "time",
            default: "22:00",
            hint: "Property local time when today's business date enters its normal manual close window (18:00 to 23:59). Past/missed dates can always be closed immediately.",
            store: "kv",
          },
        ],
      } as SettingsModule["sections"][number],
    ],
    values: { na_earliest_manual_close_time: "22:00" },
  })

  it("renders SAP Fiori sky Information MessageStrip when effective_floor_notice is non-empty", async () => {
    const notice = "Company finance policy enforces an earliest close time of 22:00 and a post-close cooldown of 120 minutes."
    await act(async () => {
      root.render(
        <MemoryRouter>
          <ModulePage
            module={baseModule(notice)}
            sources={{ countries: [], timezones: [], locales: [], languages: [] }}
            onSaved={() => {}}
            onDirtyChange={() => {}}
          />
        </MemoryRouter>,
      )
    })

    const strip = host.querySelector('[data-testid="section-floor-notice-nightaudit"]')
    expect(strip).not.toBeNull()
    expect(strip!.className).toContain("border-sky-200")
    expect(strip!.className).toContain("bg-sky-50")
    expect(strip!.className).toContain("text-sky-900")
    expect(strip!.textContent).toContain(notice)
    expect(strip!.innerHTML).not.toMatch(PHYSICAL_DIR_RE)
  })

  it("does not render floor notice strip when effective_floor_notice is absent or empty", async () => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <ModulePage
            module={baseModule(null)}
            sources={{ countries: [], timezones: [], locales: [], languages: [] }}
            onSaved={() => {}}
            onDirtyChange={() => {}}
          />
        </MemoryRouter>,
      )
    })

    expect(host.querySelector('[data-testid="section-floor-notice-nightaudit"]')).toBeNull()
  })
})

describe("K-DAYCLOSE-2 8-language i18n & white-label parity", () => {
  const REQUIRED_KEYS = [
    "Business date {prev_bd} was closed automatically at {time} ({n} room nights, {ns} no-shows). Today's open business date is {cur_bd}.",
    "Business date {prev_bd} was closed automatically at {time} ({n} room nights, {amount} posted, {ns} no-shows). Today's open business date is {cur_bd}.",
    "Business date {prev_bd} was closed manually by {who} at {time} ({n} room nights, {ns} no-shows). Today's open business date is {cur_bd}.",
    "Business date {prev_bd} was closed manually by {who} at {time} ({n} room nights, {amount} posted, {ns} no-shows). Today's open business date is {cur_bd}.",
    "View {d} Audit Pack",
    "Catching up",
    "Opens {time}",
    "Future date",
    "Business date {bd} is behind today ({prop_date}). Close when checks are clear.",
    "Too early to close {bd} — normal close window opens at {eligible} (post-close cooldown active until {cooldown}).",
    "Too early to close {bd} — normal close window opens at {eligible}.",
    "Next automatic night audit: {at}.",
    "Authorized Finance or Hotel Admin override is available for emergencies.",
    "Business date {bd} is ahead of property date {prop_date}. It cannot be closed until that day begins.",
    "Normal close window opens at {eligible}.",
    "Early Close (Admin Override)…",
    "Another night audit operation is already in progress for this property. Wait a moment and reload End of Day.",
    "Confirm Night Audit — {d}",
    "Closing business date",
    "Next business date",
    "Property local time",
    "Unresolved warnings",
    "Overridden blockers",
    "Closing posts room and tax for in-house guests, applies no-show policy, and rolls the business date to {next}. This cannot be undone.",
    "Confirm & Close {d}",
    "Early Night Audit Override — {d}",
    "Property local clock",
    "Next business date after close",
    "{h}h {m}m before normal window",
    "{m}m before normal window",
    "Future calendar date!",
    "Closing {bd} early will immediately post room nights and settle daily package breakage, roll the hotel into {next}, and alert Hotel Admin and Finance. This action cannot be undone.",
    "Select a reason code…",
    "Seasonal / temporary property closure",
    "Emergency / force majeure early close",
    "Ownership transfer / system cutover",
    "Finance-approved audit alignment",
    "Other (explain in rationale)",
    "Written rationale",
    "{n} / 15 min characters",
    "Explain why this business date must close before {time}…",
    "Rationale must include at least 3 distinct letters or numbers.",
    "Confirm target business date",
    "Type {date} (YYYY-MM-DD) to confirm",
    "Override & Close {d} Early",
    "Business date {d} is already closed",
    "{expected} was closed automatically at {when}. The property's current open business date is now {current}. No changes were made to {current}.",
    "{expected} was closed manually by {who} at {when}. The property's current open business date is now {current}. No changes were made to {current}.",
    "The property's current open business date is now {current}. No changes were made to {current}.",
    "The property's business date has changed. No changes were made.",
    "Inspect {d} Audit Pack",
    "Reload End of Day ({d})",
    "Reload End of Day",
    "Earliest manual close time",
    "Property local time when today's business date enters its normal manual close window (18:00 to 23:59). Past/missed dates can always be closed immediately.",
    "Post-close cooldown",
    "Minimum wait after closing the previous day before today's newly opened business date can be closed normally.",
    "Roles allowed for early-close override",
    "Finance & Hotel Admin",
    "Hotel Admin only",
    "System Manager only",
    "Front Desk and Night Auditor can never override an early close. Every override requires a reason code, rationale, date confirmation, and alerts leadership.",
  ]

  const LOCALES: [string, Record<string, string>][] = [
    ["ar", ar],
    ["de", de],
    ["es", es],
    ["fil", fil],
    ["fr", fr],
    ["id", id],
    ["pt", pt],
    ["zh-CN", zhCN],
  ]

  const placeholders = (s: string) => [...new Set([...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]))].sort()

  it("includes every K-DAYCLOSE-2 key across all 8 locale JSONs and catalog.csv with matching placeholders and zero vendor leaks", () => {
    const catalogPath = path.resolve(__dirname, "../src/i18n/catalog.csv")
    const catalogKeys = parseCsvKeys(fs.readFileSync(catalogPath, "utf8"))

    for (const key of REQUIRED_KEYS) {
      expect(catalogKeys.has(key), `catalog.csv missing "${key}"`).toBe(true)
      expect(FORBIDDEN_VENDOR_RE.test(key), `English key leaks vendor name: ${key}`).toBe(false)
      for (const [code, dict] of LOCALES) {
        const val = dict[key]
        expect(val?.trim(), `${code}.json missing translation for "${key}"`).toBeTruthy()
        expect(placeholders(val), `${code}.json placeholder mismatch for "${key}"`).toEqual(placeholders(key))
        expect(FORBIDDEN_VENDOR_RE.test(val), `${code}.json leaks vendor name for "${key}": ${val}`).toBe(false)
      }
    }
  })

  it("German (de) future_blocked message states business date is after property date (not 'liegt vor')", () => {
    const aheadKey = "Business date {bd} is ahead of property date {prop_date}. It cannot be closed until that day begins."
    const deAhead = (de as Record<string, string>)[aheadKey]
    expect(deAhead).toBeTruthy()
    expect(deAhead).not.toContain("liegt vor")
    expect(deAhead).toMatch(/liegt nach|voraus/)

    const catalogRaw = fs.readFileSync(path.resolve(__dirname, "../src/i18n/catalog.csv"), "utf8")
    expect(catalogRaw).toContain(deAhead)
  })
})

describe("K-DAYCLOSE-2 R1 regression guards — overview currency, refusal parsing & double-click lock", () => {
  it("EndOfDay RecentlyClosedStrip formats property currency & decimals via useLocale when eod_overview omits currency", async () => {
    // Deliberately seed a different global currency (EUR, 2dp) so bare/global fallback would fail UGX 0dp.
    adoptUiLocale({ currency: "EUR", currency_symbol: "€", locale: "en-IE", decimals: 2 })
    rpc.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "kamra.night_audit.eod_overview") {
        return [
          makeOverviewRow({
            property: "Tankhill Inn By SEB",
            property_name: "Tankhill Inn By SEB",
            last_closed_audit: makeLastClosedAudit({ amount_posted: 1500000 }),
          }),
          makeOverviewRow({
            property: "Salama Hotel",
            property_name: "Salama Hotel",
            last_closed_audit: makeLastClosedAudit({
              audit: "AUDIT-2026-12-11-Salama Hotel",
              amount_posted: 425.5,
            }),
          }),
        ]
      }
      if (method === "kamra.api.property_locale") {
        if (params?.property === "Salama Hotel") {
          return { currency: "USD", currency_symbol: "$", locale: "en-US", decimals: 2 }
        }
        return { currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", decimals: 0 }
      }
      if (method === "kamra.night_audit.night_audit_history") return []
      return []
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day"]}>
          <Routes>
            <Route path="/end-of-day" element={<EndOfDay />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const strips = [...host.querySelectorAll('[data-testid="recently-closed-strip"]')]
    expect(strips).toHaveLength(2)
    expect(strips[0].textContent).toContain("UGX 1,500,000 posted")
    expect(strips[0].textContent).not.toContain("1,500,000.00")
    expect(strips[1].textContent).toContain("$425.50 posted")
  })

  it("parseDayCloseRefusal survives malformed/plain _server_messages entries and parses exc without leaking tracebacks", () => {
    const mixedServerMessages = {
      body: JSON.stringify({
        _server_messages: JSON.stringify([
          "{not-valid-json",
          "Plain notice without JSON wrapper",
          JSON.stringify({ message: "HSP-NA-011: Business date 2026-12-11 is already closed." }),
        ]),
      }),
    }
    const fromMixed = eod.parseDayCloseRefusal(mixedServerMessages)
    expect(fromMixed).not.toBeNull()
    expect(fromMixed!.rule_id).toBe("HSP-NA-011")
    expect(fromMixed!.reason_code).toBe("HSP-NA-DATE-CONFLICT")

    const excOnly = {
      body: JSON.stringify({
        exc: JSON.stringify([
          "Traceback (most recent call last):\n  File \"/app/kamra/day_close_guard.py\", line 310\nfrappe.exceptions.DocumentLockedError: HSP-NA-016: Another night audit is in progress.",
        ]),
      }),
    }
    const fromExc = eod.parseDayCloseRefusal(excOnly)
    expect(fromExc).not.toBeNull()
    expect(fromExc!.rule_id).toBe("HSP-NA-016")
    expect(fromExc!.reason_code).toBe("HSP-NA-LOCK-BUSY")
    expect(fromExc!.retryable).toBe(true)
    expect(fromExc!.message).not.toContain("Traceback")
  })

  it("EndOfDayWizard prevents synchronous double-click double-submit on Confirm & Close and keys EarlyCloseOverrideDialog by business_date", async () => {
    let resolveAudit!: (val: unknown) => void
    const runAuditCalls: unknown[] = []
    rpc.mockImplementation(async (method: string, params?: Record<string, unknown>) => {
      if (method === "kamra.night_audit.eod_session") {
        return makeWizardState({ close_window: makeCloseWindow({ state: "eligible", recently_closed: false }) })
      }
      if (method === "kamra.api.run_night_audit") {
        runAuditCalls.push(params)
        return new Promise((res) => {
          resolveAudit = res
        })
      }
      return {}
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/end-of-day/Tankhill%20Inn%20By%20SEB"]}>
          <Routes>
            <Route path="/end-of-day/:property" element={<EndOfDayWizard />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await act(async () => findButton(/^Close 12 Dec 2026/)!.click())
    const confirmBtn = findButton(/^Confirm & Close 12 Dec 2026$/)!
    expect(confirmBtn).toBeDefined()

    // Two synchronous clicks before React re-renders closing=true must issue only ONE run_night_audit call.
    await act(async () => {
      confirmBtn.click()
      confirmBtn.click()
    })
    expect(runAuditCalls).toHaveLength(1)
    await act(async () => {
      resolveAudit({ audit: "AUDIT-2026-12-12-Tankhill Inn By SEB", business_date: "2026-12-12" })
    })

    const wizardSrc = fs.readFileSync(path.resolve(__dirname, "../src/screens/EndOfDayWizard.tsx"), "utf8")
    expect(wizardSrc).toMatch(/<EarlyCloseOverrideDialog\s+key=\{state\.business_date\}/)
  })
})
