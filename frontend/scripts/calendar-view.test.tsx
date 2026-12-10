// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { afterEach, expect, it, vi } from "vitest"
import { CalendarView } from "../src/components/CalendarView"

const { getCalendar } = vi.hoisted(() => ({ getCalendar: vi.fn() }))

vi.mock("../src/lib/api", () => ({
  getCalendar,
  getCurrentProperty: () => "Test Hotel",
}))

vi.mock("../src/lib/money", () => ({
  cur: () => "UGX ",
  fmtAmount: (n: number) => Number(n ?? 0).toLocaleString("en-GB", { maximumFractionDigits: 0 }),
  moneyLocale: () => "en-GB",
}))

const host = document.createElement("div")
let root: ReturnType<typeof createRoot>

afterEach(() => {
  act(() => root?.unmount())
  vi.unstubAllGlobals()
})

it("renders quoted plan label and shows No public rate when cell rate is null", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const onPick = vi.fn()
  getCalendar.mockResolvedValue({
    start: "2026-12-01",
    days: 2,
    dates: ["2026-12-01", "2026-12-02"],
    rate_plan: "CONTRACT",
    rate_plan_label: "Corporate tariff",
    room_types: [
      {
        room_type: "Test Hotel-STD",
        room_type_name: "Standard",
        total_rooms: 3,
        rate_plan: "CONTRACT",
        rate_plan_label: "Corporate tariff",
        cells: [
          { date: "2026-12-01", available: 2, rate: 474000 },
          { date: "2026-12-02", available: 3, rate: null, rate_label: "No public rate" },
        ],
      },
    ],
  })

  root = createRoot(host)
  await act(async () => {
    root.render(<CalendarView onPick={onPick} refreshKey={0} />)
  })

  expect(host.textContent).toContain("Corporate tariff")
  expect(host.textContent).toContain("UGX 474,000")
  expect(host.textContent).toContain("No public rate")
  expect(host.textContent).not.toContain("UGX 0")

  const buttons = Array.from(host.querySelectorAll("tbody button")) as HTMLButtonElement[]
  expect(buttons).toHaveLength(2)
  expect(buttons[0].title).toContain("UGX 474,000")
  expect(buttons[1].title).toContain("No public rate")
  expect(buttons[1].title).not.toContain("UGX 0")
  expect(buttons[1].disabled).toBe(false)
  await act(async () => buttons[1].click())
  expect(onPick).toHaveBeenCalledWith("Test Hotel-STD", "2026-12-02")
})

it("shows No public rate across every cell when the property has no default public plan", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  getCalendar.mockResolvedValue({
    start: "2026-12-01",
    days: 2,
    dates: ["2026-12-01", "2026-12-02"],
    rate_plan: null,
    rate_plan_label: null,
    room_types: [
      {
        room_type: "Test Hotel-STD",
        room_type_name: "Standard",
        total_rooms: 2,
        rate_plan: null,
        rate_plan_label: null,
        cells: [
          { date: "2026-12-01", available: 2, rate: null, rate_label: "No public rate" },
          { date: "2026-12-02", available: 1, rate: null, rate_label: "No public rate" },
        ],
      },
    ],
  })

  root = createRoot(host)
  await act(async () => {
    root.render(<CalendarView onPick={vi.fn()} refreshKey={1} />)
  })

  expect(host.textContent).toContain("No public rate")
  expect(host.textContent).not.toContain("UGX 0")
  const buttons = Array.from(host.querySelectorAll("tbody button")) as HTMLButtonElement[]
  expect(buttons).toHaveLength(2)
  for (const btn of buttons) {
    expect(btn.title).toContain("No public rate")
    expect(btn.title).not.toContain("UGX 0")
  }
})
