// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { describe, expect, it, vi } from "vitest"
import { newStay, type Options, type Stay } from "../../lib/quickReservation"
import StayBar from "./StayBar"

it.each([[1, "1 night"], [2, "2 nights"]] as const)("labels a %i-night stay", (nights, label) => {
  const stay = newStay({ date: "2026-12-05", nights })
  const html = renderToStaticMarkup(<StayBar stay={stay} options={null} change={() => {}} resize={() => {}} />)
  expect(html).toContain(`<span>${label}</span>`)
})

const DAY_USE_OPTIONS = {
  room_types: [{ name: "RT-STD", room_type_name: "Standard" }],
  rate_plans: [
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
    { name: "CORP", rate_plan_name: "Corporate Overnight", code: "CORP", stay_type: "Overnight" },
    { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", stay_type: "Day Use" },
  ],
  default_plan: "BAR",
  default_rate_plan: "BAR",
  default_plan_by_stay_type: { overnight: "BAR", day_use: null },
  property: {
    checkin_time: "14:00",
    checkout_time: "11:00",
    country: "Uganda",
  },
} as unknown as Options

const SHARED_PLAN_OPTIONS = {
  room_types: [{ name: "RT-STD", room_type_name: "Standard" }],
  rate_plans: [
    {
      name: "FLEX",
      rate_plan_name: "Flexible All-Stay",
      code: "FLEX",
      is_default: 1,
      stay_type: "Overnight and Day Use",
    },
  ],
  default_plan: "FLEX",
  default_rate_plan: "FLEX",
  default_plan_by_stay_type: { overnight: "FLEX", day_use: "FLEX" },
  property: {
    checkin_time: "14:00",
    checkout_time: "11:00",
    country: "Uganda",
  },
} as unknown as Options

const OVERNIGHT_ONLY_OPTIONS = {
  room_types: [{ name: "RT-STD", room_type_name: "Standard" }],
  rate_plans: [
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
  ],
  default_plan: "BAR",
  default_rate_plan: "BAR",
  default_plan_by_stay_type: { overnight: "BAR", day_use: null },
  property: {
    checkin_time: "14:00",
    checkout_time: "11:00",
    country: "Uganda",
  },
} as unknown as Options

function mountHarness(initialStay: Stay, options: Options | null) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  let latest = initialStay
  const changes: Partial<Stay>[] = []

  function Harness() {
    const [stay, setStay] = useState(initialStay)
    latest = stay
    return (
      <StayBar
        stay={stay}
        options={options}
        change={(patch) => {
          changes.push(patch)
          setStay((prev) => {
            const next = { ...prev, ...patch }
            latest = next
            return next
          })
        }}
        resize={() => {}}
      />
    )
  }

  act(() => {
    root.render(<Harness />)
  })

  return {
    host,
    changes,
    getStay: () => latest,
    button: (label: string) =>
      host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`),
    dateInput: (label: string) =>
      Array.from(host.querySelectorAll<HTMLLabelElement>("label"))
        .find((el) => el.textContent?.includes(label))
        ?.querySelector<HTMLInputElement>("input") ?? null,
    unmount: () => {
      act(() => root.unmount())
      host.remove()
      vi.unstubAllGlobals()
    },
  }
}

function setNativeInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set
  setter?.call(input, value)
  input.dispatchEvent(new Event("input", { bubbles: true }))
  input.dispatchEvent(new Event("change", { bubbles: true }))
}

describe("K-DAYUSE StayBar nights stepper and plan switching (BUG-P1-04)", () => {
  it("allows stepping down to 0 nights ('Day use'), switches rate plan to day use, and restores previous overnight plan on step back up", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const initial: Stay = {
      ...base,
      check_in_time: "14:00",
      check_out_time: "11:00",
      rooms: [{ ...base.rooms[0], rate_plan: "CORP" }],
    }
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const fewer = h.button("Fewer nights")
      const more = h.button("More nights")
      expect(fewer).not.toBeNull()
      expect(more).not.toBeNull()
      expect(fewer!.disabled).toBe(false)

      act(() => fewer!.click())

      expect(h.getStay().check_in_date).toBe("2026-12-10")
      expect(h.getStay().check_out_date).toBe("2026-12-10")
      expect(h.getStay().rooms[0].rate_plan).toBe("DAY")
      expect(h.getStay().check_in_time).toBe("10:00")
      expect(h.getStay().check_out_time).toBe("18:00")
      expect(h.host.innerHTML).toContain("<span>Day use</span>")
      expect(h.button("Fewer nights")!.disabled).toBe(true)

      act(() => h.button("More nights")!.click())

      expect(h.getStay().check_in_date).toBe("2026-12-10")
      expect(h.getStay().check_out_date).toBe("2026-12-11")
      expect(h.getStay().rooms[0].rate_plan).toBe("CORP")
      expect(h.getStay().check_in_time).toBe("14:00")
      expect(h.getStay().check_out_time).toBe("11:00")
      expect(h.host.innerHTML).toContain("<span>1 night</span>")
      expect(h.button("Fewer nights")!.disabled).toBe(false)
    } finally {
      h.unmount()
    }
  })

  it("keeps a combined 'Overnight and Day Use' plan when toggling between 1 night and 0 nights", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const initial: Stay = {
      ...base,
      rooms: [{ ...base.rooms[0], rate_plan: "FLEX" }],
    }
    const h = mountHarness(initial, SHARED_PLAN_OPTIONS)
    try {
      act(() => h.button("Fewer nights")!.click())
      expect(h.getStay().check_out_date).toBe("2026-12-10")
      expect(h.getStay().rooms[0].rate_plan).toBe("FLEX")
      expect(h.host.innerHTML).toContain("<span>Day use</span>")

      act(() => h.button("More nights")!.click())
      expect(h.getStay().check_out_date).toBe("2026-12-11")
      expect(h.getStay().rooms[0].rate_plan).toBe("FLEX")
    } finally {
      h.unmount()
    }
  })

  it("switches to the day-use plan and back to default overnight plan when editing check-out date directly", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const initial: Stay = {
      ...base,
      rooms: [{ ...base.rooms[0], rate_plan: "BAR" }],
    }
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const outInput = h.dateInput("Check-out date")
      expect(outInput).not.toBeNull()

      act(() => setNativeInputValue(outInput!, "2026-12-10"))
      expect(h.getStay().check_out_date).toBe("2026-12-10")
      expect(h.getStay().rooms[0].rate_plan).toBe("DAY")
      expect(h.host.innerHTML).toContain("<span>Day use</span>")

      act(() => setNativeInputValue(outInput!, "2026-12-12"))
      expect(h.getStay().check_out_date).toBe("2026-12-12")
      expect(h.getStay().rooms[0].rate_plan).toBe("BAR")
      expect(h.host.innerHTML).toContain("<span>2 nights</span>")
    } finally {
      h.unmount()
    }
  })

  it("P3-1: preserves a dual-purpose Overnight and Day Use plan picked on 0 nights when stepping back to 1 night", () => {
    const mixedOptions = {
      ...DAY_USE_OPTIONS,
      rate_plans: [
        { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
        { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", stay_type: "Day Use" },
        { name: "FLEX", rate_plan_name: "Flexible All-Stay", code: "FLEX", stay_type: "Overnight and Day Use" },
      ],
    } as unknown as Options
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    const host = document.createElement("div")
    document.body.append(host)
    const root = createRoot(host)
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    let latest: Stay = { ...base, rooms: [{ ...base.rooms[0], rate_plan: "BAR" }] }
    let setExternalStay: ((next: Stay) => void) | null = null

    function DualPlanHarness() {
      const [stay, setStay] = useState(latest)
      latest = stay
      setExternalStay = (next) => {
        latest = next
        setStay(next)
      }
      return (
        <StayBar
          stay={stay}
          options={mixedOptions}
          change={(patch) => {
            setStay((prev) => {
              const next = { ...prev, ...patch }
              latest = next
              return next
            })
          }}
          resize={() => {}}
        />
      )
    }

    try {
      act(() => root.render(<DualPlanHarness />))
      act(() => host.querySelector<HTMLButtonElement>('button[aria-label="Fewer nights"]')!.click())
      expect(latest.check_out_date).toBe("2026-12-10")
      expect(latest.rooms[0].rate_plan).toBe("DAY")

      // User explicitly picks FLEX (Overnight and Day Use) while on 0 nights
      act(() => {
        setExternalStay!({
          ...latest,
          rooms: [{ ...latest.rooms[0], rate_plan: "FLEX" }],
        })
      })
      expect(latest.rooms[0].rate_plan).toBe("FLEX")

      // Stepping back to 1 night must keep FLEX instead of clobbering it with remembered BAR
      act(() => host.querySelector<HTMLButtonElement>('button[aria-label="More nights"]')!.click())
      expect(latest.check_out_date).toBe("2026-12-11")
      expect(latest.rooms[0].rate_plan).toBe("FLEX")
    } finally {
      act(() => root.unmount())
      host.remove()
      vi.unstubAllGlobals()
    }
  })

  it("clamps nights at >= 1 and disables stepping to 0 when no day-use plan is sellable", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const initial: Stay = {
      ...base,
      rooms: [{ ...base.rooms[0], rate_plan: "BAR" }],
    }
    const h = mountHarness(initial, OVERNIGHT_ONLY_OPTIONS)
    try {
      const fewer = h.button("Fewer nights")
      expect(fewer).not.toBeNull()
      expect(fewer!.disabled).toBe(true)

      act(() => fewer!.click())
      expect(h.changes).toEqual([])
      expect(h.getStay().check_out_date).toBe("2026-12-11")
      expect(h.getStay().rooms[0].rate_plan).toBe("BAR")

      act(() => h.button("More nights")!.click())
      expect(h.getStay().check_out_date).toBe("2026-12-12")
      expect(h.host.innerHTML).toContain("<span>2 nights</span>")
      expect(h.button("Fewer nights")!.disabled).toBe(false)

      act(() => h.button("Fewer nights")!.click())
      expect(h.getStay().check_out_date).toBe("2026-12-11")
      expect(h.button("Fewer nights")!.disabled).toBe(true)
    } finally {
      h.unmount()
    }

    // Even when a stay already has equal dates, unsellable options never label it Day use
    const sameDay: Stay = { ...initial, check_out_date: "2026-12-10" }
    const html = renderToStaticMarkup(
      <StayBar stay={sameDay} options={OVERNIGHT_ONLY_OPTIONS} change={() => {}} resize={() => {}} />,
    )
    expect(html).not.toContain("Day use")
  })
})

describe("K-UX-1 P2-02 StayBar check-in auto-shifts check-out by current nights", () => {
  it("shifts check-out forward by current nights when check-in moves past check-out", () => {
    const initial = newStay({ date: "2026-12-10", nights: 3, room_type: "RT-STD" })
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")
      expect(inInput).not.toBeNull()
      act(() => setNativeInputValue(inInput!, "2026-12-15"))
      expect(h.getStay().check_in_date).toBe("2026-12-15")
      expect(h.getStay().check_out_date).toBe("2026-12-18")
      expect(h.host.innerHTML).toContain("<span>3 nights</span>")
    } finally {
      h.unmount()
    }
  })

  it("shifts check-out forward when overnight check-in moves onto check-out instead of collapsing to 0 nights", () => {
    const initial = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")
      act(() => setNativeInputValue(inInput!, "2026-12-11"))
      expect(h.getStay().check_in_date).toBe("2026-12-11")
      expect(h.getStay().check_out_date).toBe("2026-12-12")
      expect(h.host.innerHTML).toContain("<span>1 night</span>")
    } finally {
      h.unmount()
    }
  })

  it("OPERA invariant: shifts check-out by preserved nights even when check-in advances while staying before previous check-out", () => {
    const initial = newStay({ date: "2026-12-10", nights: 5, room_type: "RT-STD" })
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")
      act(() => setNativeInputValue(inInput!, "2026-12-12"))
      expect(h.getStay().check_in_date).toBe("2026-12-12")
      expect(h.getStay().check_out_date).toBe("2026-12-17")
      expect(h.host.innerHTML).toContain("<span>5 nights</span>")
    } finally {
      h.unmount()
    }
  })

  it("P1-1: preserves 3 nights across Chromium day keystrokes ('2026-12-01' -> '2026-12-15')", () => {
    const initial = newStay({ date: "2026-12-10", nights: 3, room_type: "RT-STD" })
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")!
      act(() => setNativeInputValue(inInput, "2026-12-01"))
      expect(h.getStay().check_in_date).toBe("2026-12-01")
      expect(h.getStay().check_out_date).toBe("2026-12-04")

      act(() => setNativeInputValue(inInput, "2026-12-15"))
      expect(h.getStay().check_in_date).toBe("2026-12-15")
      expect(h.getStay().check_out_date).toBe("2026-12-18")
      expect(h.host.innerHTML).toContain("<span>3 nights</span>")
    } finally {
      h.unmount()
    }
  })

  it("P1-1: preserves Day Use (0 nights) and DAY plan across Chromium day keystrokes ('2026-12-01' -> '2026-12-15')", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const dayUseStay: Stay = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY" }],
    }
    const h = mountHarness(dayUseStay, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")!
      act(() => setNativeInputValue(inInput, "2026-12-01"))
      expect(h.getStay().check_in_date).toBe("2026-12-01")
      expect(h.getStay().check_out_date).toBe("2026-12-01")
      expect(h.getStay().rooms[0].rate_plan).toBe("DAY")

      act(() => setNativeInputValue(inInput, "2026-12-15"))
      expect(h.getStay().check_in_date).toBe("2026-12-15")
      expect(h.getStay().check_out_date).toBe("2026-12-15")
      expect(h.getStay().rooms[0].rate_plan).toBe("DAY")
      expect(h.host.innerHTML).toContain("<span>Day use</span>")
    } finally {
      h.unmount()
    }
  })

  it("P1-1: preserves 3 nights across Chromium year keystrokes ('0002' -> '0020' -> '0202' -> '2027')", () => {
    const initial = newStay({ date: "2026-12-10", nights: 3, room_type: "RT-STD" })
    const h = mountHarness(initial, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")!
      for (const typed of ["0002-12-10", "0020-12-10", "0202-12-10", "2027-12-10"]) {
        act(() => setNativeInputValue(inInput, typed))
      }
      expect(h.getStay().check_in_date).toBe("2027-12-10")
      expect(h.getStay().check_out_date).toBe("2027-12-13")
      expect(h.host.innerHTML).toContain("<span>3 nights</span>")
    } finally {
      h.unmount()
    }
  })

  it("shifts same-day Day Use check-out to match when check-in moves to a later date", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const dayUseStay: Stay = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY" }],
    }
    const h = mountHarness(dayUseStay, DAY_USE_OPTIONS)
    try {
      const inInput = h.dateInput("Check-in date")
      act(() => setNativeInputValue(inInput!, "2026-12-15"))
      expect(h.getStay().check_in_date).toBe("2026-12-15")
      expect(h.getStay().check_out_date).toBe("2026-12-15")
      expect(h.host.innerHTML).toContain("<span>Day use</span>")
    } finally {
      h.unmount()
    }
  })
})
