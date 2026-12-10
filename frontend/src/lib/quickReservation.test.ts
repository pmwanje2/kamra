// @vitest-environment jsdom
import { act, createElement } from "react"
import { createRoot } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { describe, expect, it, vi } from "vitest"
import arLocale from "../i18n/locales/ar.json"
import deLocale from "../i18n/locales/de.json"
import esLocale from "../i18n/locales/es.json"
import filLocale from "../i18n/locales/fil.json"
import frLocale from "../i18n/locales/fr.json"
import idLocale from "../i18n/locales/id.json"
import ptLocale from "../i18n/locales/pt.json"
import zhLocale from "../i18n/locales/zh-CN.json"
import CancelPanel from "../components/CancelPanel"
import QuickReservationDialog from "../components/QuickReservationDialog"
import StayBar from "../components/quick/StayBar"
import { setCurrentProperty } from "./api"
import { bookingRequest, defaultHoldExpiresOn, newStay, validateStay, type Options } from "./quickReservation"

describe("K-HOLD quickReservation & CancelPanel (H15, H16)", () => {
  it("H15: bookingRequest in Hold mode sends hold_expires_on for single and group bookings", () => {
    const single = {
      ...newStay({ date: "2026-12-15", nights: 2, room_type: "RT-STD" }),
      mode: "Hold",
      guest_name: "Ada Lovelace",
      hold_expires_on: "2026-12-10T16:30",
    }
    const singleReq = bookingRequest("PROP-1", single, "idem-1")
    expect(singleReq.method).toBe("kamra.api.create_booking")
    expect(singleReq.args).toMatchObject({
      status: "Held",
      hold_expires_on: "2026-12-10 16:30:00",
    })

    // Default hold_expires_on is still sent even if caller left input unset
    const defaultSingle = {
      ...newStay({ date: "2026-12-15", nights: 2, room_type: "RT-STD" }),
      mode: "Hold",
      guest_name: "Ada Lovelace",
    }
    const defaultReq = bookingRequest("PROP-1", defaultSingle, "idem-2")
    expect((defaultReq.args as Record<string, unknown>).hold_expires_on).toBeTruthy()

    // Group booking in Hold mode also forwards hold_expires_on
    const group = {
      ...single,
      rooms: [single.rooms[0], { ...single.rooms[0], id: 2 }],
    }
    const groupReq = bookingRequest("PROP-1", group, "idem-3")
    expect(groupReq.method).toBe("kamra.api.create_group_booking")
    expect(groupReq.args).toMatchObject({
      status: "Held",
      hold_expires_on: "2026-12-10 16:30:00",
    })
  })

  it("StayBar in Hold mode renders the Hold until datetime control", () => {
    const stay = {
      ...newStay({ date: "2026-12-15", nights: 2 }),
      mode: "Hold",
    }
    const options = { hold_minutes: 120, hold_max_minutes: 10080 } as unknown as Options
    const html = renderToStaticMarkup(
      createElement(StayBar, { stay, options, change: () => {}, resize: () => {} }),
    )
    expect(html).toContain("Hold until")
    expect(html).toContain('type="datetime-local"')
  })

  it("H16: CancelPanel renders Release hold for Held and Pending Payment stays", () => {
    for (const status of ["Held", "Pending Payment"] as const) {
      const html = renderToStaticMarkup(
        createElement(
          MemoryRouter,
          null,
          createElement(CancelPanel, {
            row: { name: "RES-HOLD-1", status },
            reload: () => {},
          }),
        ),
      )
      expect(html).toContain("Release hold")
      expect(html).not.toContain("Cancel this stay")
    }
  })

  it("P2-1: defaultHoldExpiresOn clamps same-day arrival and handles within-5-minute / late-night holds identically to server", () => {
    // 10:00 with 11:00 check-in and 120m default -> clamped to 11:00 (arrival)
    const opts11 = {
      hold_minutes: 120,
      property: {
        local_datetime: "2026-12-10T10:00:00",
        checkin_time: "11:00",
      },
    } as unknown as Options
    expect(defaultHoldExpiresOn(opts11, undefined, "2026-12-10")).toBe("2026-12-10T11:00")

    // bookingRequest fallback when hold_expires_on is empty uses the same clamped default
    const sameDayStay = {
      ...newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" }),
      mode: "Hold",
      guest_name: "Ada Lovelace",
    }
    const sameDayReq = bookingRequest("PROP-1", sameDayStay, "idem-p21", [], opts11)
    expect((sameDayReq.args as Record<string, unknown>).hold_expires_on).toBe("2026-12-10 11:00:00")

    // 10:00 with 10:03 check-in (within 5 min of arrival, same-day hold) -> 12:00 (capped by 23:59)
    const optsNear = {
      hold_minutes: 120,
      property: {
        local_datetime: "2026-12-10T10:00:00",
        checkin_time: "10:03",
      },
    } as unknown as Options
    expect(defaultHoldExpiresOn(optsNear, undefined, "2026-12-10")).toBe("2026-12-10T12:00")

    // 23:57 late-night same-day hold -> max(23:59, now + 5m) = next day 00:02
    const optsLate = {
      hold_minutes: 120,
      property: {
        local_datetime: "2026-12-10T23:57:00",
        checkin_time: "14:00",
      },
    } as unknown as Options
    expect(defaultHoldExpiresOn(optsLate, undefined, "2026-12-10")).toBe("2026-12-11T00:02")
  })
})

const DAY_USE_MESSAGE =
  "Check-out must be on or after check-in. Same-day stays need a day-use rate."

const DAY_USE_BY_DEFAULT_OPTIONS = {
  room_types: [{ name: "RT-STD", room_type_name: "Standard", base_price: 100 }],
  rate_plans: [
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
    { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", stay_type: "Day Use" },
    { name: "DAY-BLK", rate_plan_name: "Block Day Use", code: "DAY-BLK", stay_type: "Day Use" },
  ],
  default_plan: "BAR",
  default_rate_plan: "BAR",
  default_plan_by_stay_type: { overnight: "BAR", day_use: "DAY" },
  rate_plan_required: true,
  property: {
    local_datetime: "2026-12-10T09:00:00",
    business_date: "2026-12-10",
    checkin_time: "14:00",
    checkout_time: "11:00",
    country: "Uganda",
  },
} as unknown as Options

const DAY_USE_IN_CATALOG_ONLY_OPTIONS = {
  ...DAY_USE_BY_DEFAULT_OPTIONS,
  default_plan_by_stay_type: { overnight: "BAR", day_use: null },
} as unknown as Options

const COMBINED_STAY_TYPE_OPTIONS = {
  room_types: [{ name: "RT-STD", room_type_name: "Standard", base_price: 100 }],
  rate_plans: [
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
    { name: "FLEX", rate_plan_name: "Flexible All-Stay", code: "FLEX", stay_type: "Overnight and Day Use" },
  ],
  default_plan: "BAR",
  default_rate_plan: "BAR",
  default_plan_by_stay_type: { overnight: "BAR", day_use: null },
  rate_plan_required: true,
  property: DAY_USE_BY_DEFAULT_OPTIONS.property,
} as unknown as Options

const OVERNIGHT_ONLY_OPTIONS = {
  room_types: [{ name: "RT-STD", room_type_name: "Standard", base_price: 100 }],
  rate_plans: [
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
  ],
  default_plan: "BAR",
  default_rate_plan: "BAR",
  default_plan_by_stay_type: { overnight: "BAR", day_use: null },
  rate_plan_required: true,
  property: DAY_USE_BY_DEFAULT_OPTIONS.property,
} as unknown as Options

describe("K-DAYUSE same-day booking path (BUG-P1-04)", () => {
  it("validateStay allows check_in == check_out when options sell day use via default_plan_by_stay_type or rate_plans", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" })
    const sameDay = {
      ...base,
      check_out_date: "2026-12-10",
    }

    expect(validateStay(sameDay, DAY_USE_BY_DEFAULT_OPTIONS)).toEqual([])
    expect(validateStay(sameDay, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toEqual([])
    expect(validateStay(sameDay, COMBINED_STAY_TYPE_OPTIONS)).toEqual([])
  })

  it("validateStay rejects same-day without a sellable day-use plan and rejects check_out < check_in with localized day-use message", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" })
    const sameDay = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "BAR" }],
    }
    const inverted = {
      ...base,
      check_out_date: "2026-12-09",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY" }],
    }

    expect(validateStay(sameDay, OVERNIGHT_ONLY_OPTIONS)).toContainEqual(["", DAY_USE_MESSAGE])
    expect(validateStay(sameDay, null)).toContainEqual(["", DAY_USE_MESSAGE])
    expect(validateStay(inverted, DAY_USE_BY_DEFAULT_OPTIONS)).toContainEqual(["", DAY_USE_MESSAGE])
  })

  it("bookingRequest sends equal check_in_date == check_out_date and resolves the day-use rate_plan for confirm, walk-in, and group stays", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" })
    const sameDayWithOvernightPlan = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "BAR" }],
    }

    const singleReq = bookingRequest(
      "PROP-1",
      sameDayWithOvernightPlan,
      "idem-du-1",
      [],
      DAY_USE_IN_CATALOG_ONLY_OPTIONS,
    )
    expect(singleReq.method).toBe("kamra.api.create_booking")
    expect(singleReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: "DAY",
    })

    // Preserves an already-selected sellable day-use plan instead of clobbering it
    const explicitBlockDayUse = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY-BLK" }],
    }
    const blockReq = bookingRequest(
      "PROP-1",
      explicitBlockDayUse,
      "idem-du-2",
      [],
      DAY_USE_BY_DEFAULT_OPTIONS,
    )
    expect(blockReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: "DAY-BLK",
    })

    // Walk-in day-use
    const walkInDayUse = {
      ...sameDayWithOvernightPlan,
      mode: "Walk-in",
      rooms: [{ ...base.rooms[0], room: "ROOM-101", rate_plan: "" }],
    }
    const walkInReq = bookingRequest(
      "PROP-1",
      walkInDayUse,
      "idem-du-3",
      [],
      COMBINED_STAY_TYPE_OPTIONS,
    )
    expect(walkInReq.method).toBe("kamra.api.walk_in")
    expect(walkInReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: "FLEX",
    })

    // Group day-use
    const groupDayUse = {
      ...sameDayWithOvernightPlan,
      rooms: [
        { ...base.rooms[0], id: 1, rate_plan: "BAR" },
        { ...base.rooms[0], id: 2, rate_plan: "DAY-BLK" },
      ],
    }
    const groupReq = bookingRequest(
      "PROP-1",
      groupDayUse,
      "idem-du-4",
      [],
      DAY_USE_IN_CATALOG_ONLY_OPTIONS,
    )
    expect(groupReq.method).toBe("kamra.api.create_group_booking")
    expect(groupReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: "DAY",
      rooms: [
        expect.objectContaining({ rate_plan: "DAY" }),
        expect.objectContaining({ rate_plan: "DAY-BLK" }),
      ],
    })
  })

  it("QuickReservationDialog quotes and books same-day day-use when stepping to 0 nights, and restores overnight plan on step back up", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    setCurrentProperty("PROP-1", { confirmed: true })
    const calls: { method: string; args: Record<string, unknown> }[] = []
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url
      const method = url.split("/api/method/")[1]?.split("?")[0] ?? ""
      const args = init?.body && typeof init.body === "string" ? JSON.parse(init.body) : {}
      calls.push({ method, args })
      let message: unknown = []
      if (method === "kamra.api.booking_options") message = DAY_USE_IN_CATALOG_ONLY_OPTIONS
      else if (method === "kamra.api.get_quote") {
        message = {
          amount_after_tax: args.check_in_date === args.check_out_date ? 60 : 120,
          room_total: args.check_in_date === args.check_out_date ? 60 : 120,
          nightly: [{ date: args.check_in_date, rate: 60 }],
          nights: args.check_in_date === args.check_out_date ? 0 : 1,
          day_use: args.check_in_date === args.check_out_date,
        }
      } else if (method === "kamra.api.create_booking") {
        message = { reservation: "RES-DU-1" }
      } else if (method === "kamra.rates.rate_options") {
        message = { default_plan: "BAR", plans: [], nights: [], plain: { room_total: 100 } }
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ message }),
        text: async () => JSON.stringify({ message }),
      } as Response
    })

    const host = document.createElement("div")
    document.body.append(host)
    const root = createRoot(host)
    const onBooked = vi.fn()
    const onClose = vi.fn()

    try {
      await act(async () => {
        root.render(
          createElement(
            MemoryRouter,
            null,
            createElement(QuickReservationDialog, {
              initial: { date: "2026-12-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" },
              viewer: "desk@example.invalid",
              onBooked,
              onClose,
            }),
          ),
        )
      })

      await vi.waitFor(() => {
        const fewer = host.querySelector<HTMLButtonElement>('button[aria-label="Fewer nights"]')
        expect(fewer).not.toBeNull()
        expect(fewer!.disabled).toBe(false)
      })

      // Step down to 0 nights -> Day use
      await act(async () => {
        host.querySelector<HTMLButtonElement>('button[aria-label="Fewer nights"]')!.click()
      })
      expect(host.innerHTML).toContain("<span>Day use</span>")

      // Wait for debounced get_quote on same-day dates with day-use plan
      await vi.waitFor(
        () => {
          expect(
            calls.some(
              (c) =>
                c.method === "kamra.api.get_quote" &&
                c.args.check_in_date === "2026-12-10" &&
                c.args.check_out_date === "2026-12-10" &&
                c.args.rate_plan === "DAY",
            ),
          ).toBe(true)
        },
        { timeout: 2000 },
      )

      // Step back up to 1 night -> restores BAR and quotes overnight
      await act(async () => {
        host.querySelector<HTMLButtonElement>('button[aria-label="More nights"]')!.click()
      })
      expect(host.innerHTML).toContain("<span>1 night</span>")
      await vi.waitFor(
        () => {
          expect(
            calls.some(
              (c) =>
                c.method === "kamra.api.get_quote" &&
                c.args.check_in_date === "2026-12-10" &&
                c.args.check_out_date === "2026-12-11" &&
                c.args.rate_plan === "BAR",
            ),
          ).toBe(true)
        },
        { timeout: 2000 },
      )

      // Step back to 0 nights and submit booking
      await act(async () => {
        host.querySelector<HTMLButtonElement>('button[aria-label="Fewer nights"]')!.click()
      })
      const confirmBtn = () =>
        host.querySelector<HTMLButtonElement>('button[aria-label="Confirm booking"]')!
      await vi.waitFor(() => expect(confirmBtn().disabled).toBe(false), { timeout: 2000 })
      await act(async () => {
        confirmBtn().click()
      })

      await vi.waitFor(() => expect(onBooked).toHaveBeenCalledTimes(1), { timeout: 2000 })
      const createCall = calls.find((c) => c.method === "kamra.api.create_booking")
      expect(createCall?.args).toMatchObject({
        check_in_date: "2026-12-10",
        check_out_date: "2026-12-10",
        rate_plan: "DAY",
      })
    } finally {
      await act(async () => root.unmount())
      host.remove()
      fetchSpy.mockRestore()
      vi.unstubAllGlobals()
    }
  })

  it("ships localized day-use validation and stepper strings in all 8 locales", () => {
    const locales = {
      ar: arLocale as Record<string, string>,
      de: deLocale as Record<string, string>,
      es: esLocale as Record<string, string>,
      fil: filLocale as Record<string, string>,
      fr: frLocale as Record<string, string>,
      id: idLocale as Record<string, string>,
      pt: ptLocale as Record<string, string>,
      "zh-CN": zhLocale as Record<string, string>,
    }
    const newKeys = [DAY_USE_MESSAGE, "Fewer nights", "More nights"]
    for (const [code, dict] of Object.entries(locales)) {
      for (const key of newKeys) {
        expect(dict[key]?.trim(), `${code}: ${key}`).toBeTruthy()
        expect(dict[key], `${code}: ${key} should not fall back to English`).not.toBe(key)
      }
    }
  })
})
