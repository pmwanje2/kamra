// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import EndOfDay from "../src/screens/EndOfDay"
import EndOfDayWizard from "../src/screens/EndOfDayWizard"

const { overview, session, acknowledge, progress, run, history, csv } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return {
    history: vi.fn(async (_property: string) => [] as Record<string, unknown>[]),
    csv: vi.fn(),
    overview: vi.fn(),
    session: vi.fn(),
    acknowledge: vi.fn(),
    progress: vi.fn(),
    run: vi.fn(),
  }
})

vi.mock("../src/lib/eod", async (original) => ({
  ...await original<typeof import("../src/lib/eod")>(),
  eodOverview: overview,
  auditHistory: history,
  eodSession: session,
  eodAcknowledge: acknowledge,
  eodProgress: progress,
  runNightAudit: run,
}))
vi.mock("../src/lib/csv", () => ({ downloadCsv: csv }))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ user: "winnie@tankhill.test" }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({}) }))

const dictionaries = import.meta.glob<Record<string, string>>("../src/i18n/locales/*.json", { eager: true, import: "default" })
const sodKeys = [
  "Overriding a blocking End of Day check needs a Night Auditor, Finance or Hotel Admin.",
  "You can't acknowledge your own open till. Close it, or ask another night auditor.",
  "Closing the day needs a Night Auditor on this hotel.",
  "Resolve {n} blocking check(s), or ask a Night Auditor, Finance or Hotel Admin to override.",
  "Review",
]

let root: ReturnType<typeof createRoot>
const host = document.createElement("div")

function button(label: RegExp) {
  const match = [...host.querySelectorAll("button")].find(b => label.test(b.textContent ?? ""))
  if (!match) throw new Error(`Missing button ${label}`)
  return match
}

afterEach(async () => {
  if (root) await act(async () => root.unmount())
  host.remove()
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})

it.each(["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"])(
  "translates all Night Audit SoD copy in %s",
  (lang) => {
    const dictionary = dictionaries[`../src/i18n/locales/${lang}.json`]
    expect(sodKeys.filter(key => !dictionary[key]?.trim())).toEqual([])
  },
)

it("hides Override and disables Close with clear guidance for Front Desk when front_desk_may_close_day is off", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  session.mockResolvedValue({
    property: "",
    property_name: "Tankhill Inn",
    business_date: "2026-11-24",
    server_date: "2026-11-24",
    property_now: "2026-11-24 23:00",
    can_acknowledge: false,
    can_close: false,
    front_desk_may_close_day: 0,
    can_recover: false,
    checks: [
      {
        key: "open_tills",
        title: "Open cashier tills",
        severity: "block",
        count: 1,
        items: [{ session: "CS-1", user: "other@tankhill.test", user_name: "Other Cashier" }],
        action: "Close each till under Finance -> Cashier.",
        can_acknowledge: false,
        owns_open_till: false,
      },
    ],
    acknowledgements: [],
    sessions: [],
    steps: [],
    reports: [],
    auto_audit_with_blockers: "Hold and alert",
  })
  await act(async () => root.render(<MemoryRouter><EndOfDayWizard /></MemoryRouter>))
  const close = button(/^Close /)
  expect(close.disabled).toBe(true)
  expect(host.textContent).toContain("Closing the day needs a Night Auditor on this hotel.")
  expect(host.textContent).toContain("Overriding a blocking End of Day check needs a Night Auditor, Finance or Hotel Admin.")
  expect(host.textContent).not.toContain("Override with reason")
  await act(async () => close.click())
  expect(run).not.toHaveBeenCalled()
})

it("blocks self-acknowledgement on own open till while allowing override on other blocking checks", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  session.mockResolvedValue({
    property: "",
    property_name: "Tankhill Inn",
    business_date: "2026-11-24",
    server_date: "2026-11-24",
    property_now: "2026-11-24 23:00",
    can_acknowledge: true,
    can_close: true,
    front_desk_may_close_day: 0,
    can_recover: false,
    checks: [
      {
        key: "open_tills",
        title: "Open cashier tills",
        severity: "block",
        count: 1,
        items: [{ session: "CS-1", user: "auditor@tankhill.test", user_name: "Night Auditor" }],
        action: "Close each till under Finance -> Cashier.",
        can_acknowledge: false,
        owns_open_till: true,
      },
      {
        key: "departures_due",
        title: "Departures still in house",
        severity: "block",
        count: 1,
        items: [{ reservation: "RES-1", guest_name: "Guest One" }],
        action: "Check out or extend.",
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
  expect(host.textContent).toContain("You can't acknowledge your own open till. Close it, or ask another night auditor.")
  const overrideButtons = [...host.querySelectorAll("button")].filter(b => /Override with reason/.test(b.textContent ?? ""))
  expect(overrideButtons).toHaveLength(1)
})

it("shows Review instead of Close the day on EndOfDay overview when can_close is false", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  document.body.append(host)
  root = createRoot(host)
  overview.mockResolvedValue([
    {
      property: "Tankhill Inn",
      property_name: "Tankhill Inn",
      business_date: "2026-11-24",
      property_now: "2026-11-24 23:00",
      arrivals_pending: 0,
      departures_pending: 0,
      open_cashiers: 0,
      open_pos_bills: 0,
      blockers: 0,
      blocker_keys: [],
      can_recover: false,
      can_close: false,
      front_desk_may_close_day: 0,
    },
  ])
  await act(async () => root.render(<MemoryRouter><EndOfDay /></MemoryRouter>))
  expect(button(/^Review$/)).toBeTruthy()
  expect(host.textContent).not.toContain("Close the day")
})
