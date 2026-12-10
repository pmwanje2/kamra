// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import * as eod from "../src/lib/eod"
import { CHECK_FIXES, fixFor } from "../src/lib/eodFixes"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"

const { session, acknowledge, progress, run, isOutsideCheckSpy } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return {
    session: vi.fn(),
    acknowledge: vi.fn(),
    progress: vi.fn(),
    run: vi.fn(),
    isOutsideCheckSpy: vi.fn(),
  }
})

vi.mock("../src/lib/eod", async (original) => {
  const actual = await original<typeof import("../src/lib/eod")>()
  return {
    ...actual,
    isChargesOutsideStayCheck: (check?: Parameters<typeof actual.isChargesOutsideStayCheck>[0]) => {
      isOutsideCheckSpy(check)
      return actual.isChargesOutsideStayCheck(check)
    },
    eodSession: session,
    eodAcknowledge: acknowledge,
    eodProgress: progress,
    runNightAudit: run,
  }
})
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ user: "auditor@cedarridge.test" }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({}) }))

const dictionaries = import.meta.glob<Record<string, string>>("../src/i18n/locales/*.json", { eager: true, import: "default" })
const ks3EodKeys = [
  "Billed nights outside the stay",
  "No billed nights outside their stay dates.",
  "Reverse unused billed nights on the folio before closing the business date.",
]

let root: ReturnType<typeof createRoot>
const host = document.createElement("div")

afterEach(async () => {
  if (root) await act(async () => root.unmount())
  host.remove()
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})

it("exports CHARGES_OUTSIDE_STAY_KEY and isChargesOutsideStayCheck from eod.ts", () => {
  expect((eod as Record<string, unknown>).CHARGES_OUTSIDE_STAY_KEY).toBe("charges_outside_stay")
  const guard = (eod as Record<string, unknown>).isChargesOutsideStayCheck as ((c?: eod.Check | null) => boolean) | undefined
  expect(typeof guard).toBe("function")
  expect(guard?.({ key: "charges_outside_stay", title: "", severity: "block", count: 1, items: [], action: "" })).toBe(true)
  expect(guard?.({ key: "open_tills", title: "", severity: "block", count: 1, items: [], action: "" })).toBe(false)
})

it("registers charges_outside_stay guidance in CHECK_FIXES / fixFor", () => {
  const check: eod.Check = {
    key: "charges_outside_stay",
    title: "Billed nights outside the stay",
    severity: "block",
    count: 1,
    items: [],
    action: "Reverse unused billed nights on the folio before closing the business date.",
  }
  expect(CHECK_FIXES.charges_outside_stay).toBeDefined()
  expect(fixFor(check)).toBe(CHECK_FIXES.charges_outside_stay)
})

it("renders charges_outside_stay check table in EndOfDayWizard with Night Auditor override", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  session.mockResolvedValue({
    property: "",
    property_name: "Cedar Ridge Hotel",
    currency: "UGX",
    currency_symbol: "UGX ",
    business_date: "2031-05-10",
    server_date: "2031-05-10",
    server_time: "2031-05-10 23:00",
    property_now: "2031-05-10 23:00",
    require_cashier_pin: 0,
    blind_count: 0,
    high_balance_threshold: 0,
    can_acknowledge: true,
    can_close: true,
    front_desk_may_close_day: 0,
    can_recover: false,
    audit: "NAR-CR-1",
    ran: false,
    status: "Draft",
    current_step: 1,
    checks: [
      {
        key: "charges_outside_stay",
        title: "Billed nights outside the stay",
        severity: "block",
        count: 1,
        items: [
          {
            name: "FC-ORPH-1",
            charge: "FC-ORPH-1",
            folio: "FOLIO-CR-101",
            reservation: "RES-CR-101",
            guest_name: "Amara Osei",
            room: "201",
            stay_date: "2031-05-10",
            charge_type: "Room",
            state: "unconsumed",
            amount: 400000,
          },
        ],
        action: "Reverse unused billed nights on the folio before closing the business date.",
        can_acknowledge: true,
      },
    ],
    acknowledgements: [],
    sessions: [],
    steps: [],
    reports: [],
    auto_audit_with_blockers: "Hold and alert",
  })
  await act(async () => root.render(<MemoryRouter><EndOfDayWizard /></MemoryRouter>))
  expect(isOutsideCheckSpy).toHaveBeenCalled()
  expect(host.textContent).toContain("Billed nights outside the stay")
  expect(host.textContent).toContain("Amara Osei")
  expect(host.textContent).toContain("FOLIO-CR-101")
  expect(host.textContent).toContain("400,000")
  expect(host.textContent).toContain("Override with reason")
})

it.each(["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"])(
  "translates K-S3 End of Day strings in %s",
  (lang) => {
    const dictionary = dictionaries[`../src/i18n/locales/${lang}.json`]
    expect(ks3EodKeys.filter(key => !dictionary[key]?.trim())).toEqual([])
  },
)
