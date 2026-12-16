// @vitest-environment jsdom
import { StrictMode, act, createElement } from "react"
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
import {
  applyStayDates,
  bookingRequest,
  defaultHoldExpiresOn,
  defaultRoomType,
  fixedArgs,
  fixedQuoteArgs,
  handoff,
  isMatchingRatePreview,
  newStay,
  quoteArgs,
  rateProblem,
  rateVarianceInfo,
  resolveDayUsePlan,
  resolveMealPlanForRatePlan,
  validateStay,
  type FixedRate,
  type Options,
  type Preview,
} from "./quickReservation"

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
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", stay_type: "Overnight" },
    { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", is_default: 1, stay_type: "Day Use" },
    { name: "DAY-BLK", rate_plan_name: "Block Day Use", code: "DAY-BLK", stay_type: "Day Use" },
  ],
  default_plan: "DAY",
  default_rate_plan: "DAY",
  default_plan_by_stay_type: { overnight: null, day_use: "DAY" },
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
  room_types: [{ name: "RT-STD", room_type_name: "Standard", base_price: 100 }],
  rate_plans: [
    { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
    { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", stay_type: "Day Use" },
    { name: "DAY-BLK", rate_plan_name: "Block Day Use", code: "DAY-BLK", stay_type: "Day Use" },
  ],
  default_plan: "BAR",
  default_rate_plan: "BAR",
  default_plan_by_stay_type: { overnight: "BAR", day_use: null },
  rate_plan_required: true,
  property: DAY_USE_BY_DEFAULT_OPTIONS.property,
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
  it("validateStay allows check_in == check_out with a sellable day-use plan or optional blank plan, and rejects missing/incompatible plans", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" })
    const sameDayDayPlan = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY" }],
    }
    const sameDayFlexPlan = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "FLEX" }],
    }
    const sameDayBlankPlan = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "" }],
    }
    const sameDayOvernightPlan = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "BAR" }],
    }
    const optionalDayUseOptions = {
      ...DAY_USE_IN_CATALOG_ONLY_OPTIONS,
      rate_plan_required: false,
    } as unknown as Options

    expect(validateStay(sameDayDayPlan, DAY_USE_BY_DEFAULT_OPTIONS)).toEqual([])
    expect(validateStay(sameDayDayPlan, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toEqual([])
    expect(validateStay(sameDayFlexPlan, COMBINED_STAY_TYPE_OPTIONS)).toEqual([])
    // Blank plan allowed when rate_plan_required is false (keeps quote & booking in lockstep)
    expect(validateStay(sameDayBlankPlan, optionalDayUseOptions)).toEqual([])
    // Blank plan refused when rate_plan_required is true (bookingRequest must not silently substitute)
    expect(validateStay(sameDayBlankPlan, DAY_USE_BY_DEFAULT_OPTIONS)).toContainEqual(["", "Check room details."])
    expect(validateStay(sameDayBlankPlan, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toContainEqual(["", "Check room details."])
    // Overnight-only plan refused on same-day stay even when options sell day use
    expect(validateStay(sameDayOvernightPlan, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toContainEqual(["", DAY_USE_MESSAGE])
    // Multi-room same-day stay rejects when any room carries an overnight-only plan
    const mixedGroup = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [
        { ...base.rooms[0], id: 1, rate_plan: "DAY" },
        { ...base.rooms[0], id: 2, rate_plan: "BAR" },
      ],
    }
    expect(validateStay(mixedGroup, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toContainEqual(["", DAY_USE_MESSAGE])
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

  it("P2-2: bookingRequest sends the room's actual quoted rate_plan without silently substituting another plan across confirm, walk-in, and group stays", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" })
    const optionalDayUseOptions = {
      ...DAY_USE_IN_CATALOG_ONLY_OPTIONS,
      rate_plan_required: false,
    } as unknown as Options

    // applyStayDates chooses the plan ONCE when transitioning 1 -> 0 nights
    const overnightStay = {
      ...base,
      rooms: [{ ...base.rooms[0], rate_plan: "BAR" }],
    }
    const dayUseStay = {
      ...overnightStay,
      ...applyStayDates(overnightStay, { check_out_date: "2026-12-10" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS),
    }
    expect(dayUseStay.rooms[0].rate_plan).toBe("DAY")
    const singleQuote = quoteArgs("PROP-1", dayUseStay, dayUseStay.rooms[0])
    const singleReq = bookingRequest("PROP-1", dayUseStay, "idem-du-1", [], DAY_USE_IN_CATALOG_ONLY_OPTIONS)
    expect(singleReq.method).toBe("kamra.api.create_booking")
    expect(singleReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: singleQuote.rate_plan,
    })
    expect(singleReq.args.rate_plan).toBe("DAY")

    // Blank plan (e.g. rate_plan_required: false or negotiated company day-use rate) stays undefined in BOTH quote and booking
    const blankCompanyStay = {
      ...base,
      company: "ACME",
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "" }],
    }
    const blankDateTransition = applyStayDates(
      { ...blankCompanyStay, check_out_date: "2026-12-11" },
      { check_out_date: "2026-12-10" },
      optionalDayUseOptions,
    )
    expect(blankDateTransition.rooms).toBeUndefined()
    const blankQuote = quoteArgs("PROP-1", blankCompanyStay, blankCompanyStay.rooms[0])
    const blankSingleReq = bookingRequest("PROP-1", blankCompanyStay, "idem-du-blank", [], optionalDayUseOptions)
    expect(blankQuote.rate_plan).toBeUndefined()
    expect(blankSingleReq.args.rate_plan).toBeUndefined()

    // Explicit day-use plan preserved
    const explicitBlockDayUse = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY-BLK" }],
    }
    const blockQuote = quoteArgs("PROP-1", explicitBlockDayUse, explicitBlockDayUse.rooms[0])
    const blockReq = bookingRequest("PROP-1", explicitBlockDayUse, "idem-du-2", [], DAY_USE_BY_DEFAULT_OPTIONS)
    expect(blockReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: blockQuote.rate_plan,
    })
    expect(blockReq.args.rate_plan).toBe("DAY-BLK")

    // Walk-in day-use: blank rate_plan must match quote (undefined), explicit FLEX matches FLEX
    const walkInBlank = {
      ...base,
      mode: "Walk-in",
      company: "ACME",
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], room: "ROOM-101", rate_plan: "" }],
    }
    const walkInBlankQuote = quoteArgs("PROP-1", walkInBlank, walkInBlank.rooms[0])
    const walkInBlankReq = bookingRequest("PROP-1", walkInBlank, "idem-du-3", [], {
      ...COMBINED_STAY_TYPE_OPTIONS,
      rate_plan_required: false,
    } as unknown as Options)
    expect(walkInBlankReq.method).toBe("kamra.api.walk_in")
    expect(walkInBlankQuote.rate_plan).toBeUndefined()
    expect(walkInBlankReq.args.rate_plan).toBeUndefined()

    const walkInFlex = {
      ...walkInBlank,
      rooms: [{ ...base.rooms[0], room: "ROOM-101", rate_plan: "FLEX" }],
    }
    const walkInFlexQuote = quoteArgs("PROP-1", walkInFlex, walkInFlex.rooms[0])
    const walkInFlexReq = bookingRequest("PROP-1", walkInFlex, "idem-du-3b", [], COMBINED_STAY_TYPE_OPTIONS)
    expect(walkInFlexReq.args).toMatchObject({
      check_in_date: "2026-12-10",
      check_out_date: "2026-12-10",
      rate_plan: walkInFlexQuote.rate_plan,
    })
    expect(walkInFlexReq.args.rate_plan).toBe("FLEX")

    // Group day-use: each room keeps its exact quoted plan (never silently rewritten)
    const groupDayUse = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [
        { ...base.rooms[0], id: 1, rate_plan: "" },
        { ...base.rooms[0], id: 2, rate_plan: "DAY-BLK" },
      ],
    }
    const groupQuotes = groupDayUse.rooms.map((r) => quoteArgs("PROP-1", groupDayUse, r))
    const groupReq = bookingRequest("PROP-1", groupDayUse, "idem-du-4", [], optionalDayUseOptions)
    expect(groupReq.method).toBe("kamra.api.create_group_booking")
    if (!("rooms" in groupReq.args)) throw new Error("Expected group request rooms")
    expect(groupReq.args.rate_plan).toBe(groupQuotes[0].rate_plan)
    expect(groupReq.args.rate_plan).toBeUndefined()
    expect(groupReq.args.rooms).toEqual([
      expect.objectContaining({ rate_plan: undefined }),
      expect.objectContaining({ rate_plan: "DAY-BLK" }),
    ])
  })

  it("P2-1: handoff sends nights: 0 along with day-use rate_plan and slot times for same-day drafts", () => {
    const base = newStay({ date: "2030-03-10", nights: 1, room_type: "RT-STD", guest_name: "Ada Lovelace" })
    const sameDay = {
      ...base,
      check_out_date: "2030-03-10",
      check_in_time: "09:30",
      check_out_time: "16:00",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY-BLK" }],
    }
    expect(handoff(sameDay)).toMatchObject({
      mode: "full",
      date: "2030-03-10",
      nights: 0,
      rate_plan: "DAY-BLK",
      check_in_time: "09:30",
      check_out_time: "16:00",
    })

    const twoNight = { ...base, check_out_date: "2030-03-12" }
    expect(handoff(twoNight).nights).toBe(2)
  })

  it("P3-1: applyStayDates keeps a dual-purpose Overnight and Day Use plan like FLEX when stepping 0 -> 1 night, while restoring BAR from DAY", () => {
    const dualCatalogOptions = {
      ...DAY_USE_IN_CATALOG_ONLY_OPTIONS,
      rate_plans: [
        { name: "BAR", rate_plan_name: "Flexible Overnight", code: "BAR", is_default: 1, stay_type: "Overnight" },
        { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", stay_type: "Day Use" },
        { name: "FLEX", rate_plan_name: "Flexible All-Stay", code: "FLEX", stay_type: "Overnight and Day Use" },
      ],
    } as unknown as Options
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const start = { ...base, rooms: [{ ...base.rooms[0], rate_plan: "BAR" }] }

    // 1 -> 0 remembers BAR and switches to DAY; user explicitly picks FLEX; 0 -> 1 keeps FLEX
    const rememberedFlex: Record<number, string> = {}
    const atDayUse = {
      ...start,
      ...applyStayDates(start, { check_out_date: "2026-12-10" }, dualCatalogOptions, rememberedFlex),
    }
    expect(atDayUse.rooms[0].rate_plan).toBe("DAY")
    expect(rememberedFlex[1]).toBe("BAR")

    const switchedToFlex = { ...atDayUse, rooms: [{ ...atDayUse.rooms[0], rate_plan: "FLEX" }] }
    const backToOvernightWithFlex = {
      ...switchedToFlex,
      ...applyStayDates(switchedToFlex, { check_out_date: "2026-12-11" }, dualCatalogOptions, rememberedFlex),
    }
    expect(backToOvernightWithFlex.rooms[0].rate_plan).toBe("FLEX")

    // 1 -> 0 -> 1 while still on day-use-only DAY restores remembered BAR
    const rememberedDay: Record<number, string> = {}
    const atDayOnly = {
      ...start,
      ...applyStayDates(start, { check_out_date: "2026-12-10" }, dualCatalogOptions, rememberedDay),
    }
    expect(atDayOnly.rooms[0].rate_plan).toBe("DAY")
    const backToOvernightFromDay = {
      ...atDayOnly,
      ...applyStayDates(atDayOnly, { check_out_date: "2026-12-11" }, dualCatalogOptions, rememberedDay),
    }
    expect(backToOvernightFromDay.rooms[0].rate_plan).toBe("BAR")
  })

  it("P3-3: resolveDayUsePlan skips complimentary, house-use, and sign-off category plans when an ordinary sellable day-use plan exists", () => {
    const withCompAndHouseBeforeStandard = {
      room_types: [{ name: "RT-STD", room_type_name: "Standard", base_price: 100 }],
      rate_plans: [
        { name: "BAR", rate_plan_name: "Best Available", code: "BAR", is_default: 1, stay_type: "Overnight", rate_category: "Standard" },
        { name: "COMP-DAY", rate_plan_name: "Complimentary Day Use", code: "COMP-DAY", stay_type: "Day Use", rate_category: "Complimentary" },
        { name: "HOUSE-DAY", rate_plan_name: "Day House Use", code: "HOUSE-DAY", stay_type: "Day Use", rate_category: "House Use" },
        { name: "EMP-DAY", rate_plan_name: "Day Staff Rate", code: "EMP-DAY", stay_type: "Day Use", rate_category: "Employee" },
        { name: "DAY", rate_plan_name: "Day Pass", code: "DAY", stay_type: "Day Use", rate_category: "Standard" },
      ],
      default_plan: "BAR",
      default_rate_plan: "BAR",
      default_plan_by_stay_type: { overnight: "BAR", day_use: null },
      property: DAY_USE_BY_DEFAULT_OPTIONS.property,
    } as unknown as Options

    expect(resolveDayUsePlan(withCompAndHouseBeforeStandard)).toBe("DAY")
    // Explicit user choice of a comp day-use plan is still honoured when already selected
    expect(resolveDayUsePlan(withCompAndHouseBeforeStandard, "COMP-DAY")).toBe("COMP-DAY")

    // Even when a complimentary day-use plan has is_default: 1 (excluded by server booking_default_plan),
    // prefer an ordinary Overnight and Day Use plan over it
    const defaultCompWithOrdinaryFlex = {
      ...withCompAndHouseBeforeStandard,
      rate_plans: [
        { name: "COMP-DAY", rate_plan_name: "Complimentary Day Use", code: "COMP-DAY", is_default: 1, stay_type: "Day Use", rate_category: "Complimentary" },
        { name: "FLEX", rate_plan_name: "Flexible All-Stay", code: "FLEX", stay_type: "Overnight and Day Use", rate_category: null },
      ],
      default_plan: null,
      default_rate_plan: null,
      default_plan_by_stay_type: { overnight: null, day_use: null },
    } as unknown as Options
    expect(resolveDayUsePlan(defaultCompWithOrdinaryFlex)).toBe("FLEX")

    // Falls back to complimentary/house-use day-use plan only when no ordinary day-use plan exists
    const compOnlyDayUse = {
      ...withCompAndHouseBeforeStandard,
      rate_plans: [
        { name: "BAR", rate_plan_name: "Best Available", code: "BAR", is_default: 1, stay_type: "Overnight", rate_category: "Standard" },
        { name: "COMP-DAY", rate_plan_name: "Complimentary Day Use", code: "COMP-DAY", stay_type: "Day Use", rate_category: "Complimentary" },
      ],
    } as unknown as Options
    expect(resolveDayUsePlan(compOnlyDayUse)).toBe("COMP-DAY")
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
            StrictMode,
            null,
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
  }, 15_000)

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

describe("K-RATE-GUARD quickReservation fixedArgs & rateProblem", () => {
  it("fixedArgs sends fixed_rate_confirm_variance=1 only when confirmed, while fixedQuoteArgs omits it", () => {
    const unconfirmed: FixedRate = {
      amount: 350000,
      currency: "USD",
      basis: "gross",
      reason_code: "RATE-PROMO",
      note: "",
    }
    expect(fixedArgs(unconfirmed)).not.toHaveProperty("fixed_rate_confirm_variance")

    const confirmed: FixedRate = { ...unconfirmed, confirm_variance: true }
    expect(fixedArgs(confirmed)).toMatchObject({
      fixed_rate_amount: 350000,
      fixed_rate_currency: "USD",
      fixed_rate_basis: "gross",
      fixed_rate_confirm_variance: 1,
    })
    expect(fixedQuoteArgs(confirmed)).not.toHaveProperty("fixed_rate_confirm_variance")

    // Single booking, walk-in, and group booking forward fixed_rate_confirm_variance per room
    const baseStay = {
      ...newStay({ date: "2026-12-15", nights: 2, room_type: "RT-STD" }),
      guest_name: "Ada Lovelace",
      rooms: [{ ...newStay({ date: "2026-12-15", nights: 2, room_type: "RT-STD" }).rooms[0], fixed_rate: confirmed }],
    }
    const singleReq = bookingRequest("PROP-1", baseStay, "idem-var-1")
    expect(singleReq.method).toBe("kamra.api.create_booking")
    expect(singleReq.args).toMatchObject({ fixed_rate_confirm_variance: 1 })

    const walkInReq = bookingRequest("PROP-1", { ...baseStay, mode: "Walk-in" }, "idem-var-2")
    expect(walkInReq.method).toBe("kamra.api.walk_in")
    expect(walkInReq.args).toMatchObject({ fixed_rate_confirm_variance: 1 })

    const groupStay = {
      ...baseStay,
      rooms: [
        { ...baseStay.rooms[0], id: 1, fixed_rate: unconfirmed },
        { ...baseStay.rooms[0], id: 2, fixed_rate: confirmed },
      ],
    }
    const groupReq = bookingRequest("PROP-1", groupStay, "idem-var-3")
    expect(groupReq.method).toBe("kamra.api.create_group_booking")
    const groupRooms = (groupReq.args as { rooms: Record<string, unknown>[] }).rooms
    expect(groupRooms[0]).not.toHaveProperty("fixed_rate_confirm_variance")
    expect(groupRooms[1]).toMatchObject({ fixed_rate_confirm_variance: 1 })
  })

  it("rateProblem blocks submit when preview exceeds rate_variance_confirm_pct until confirm_variance is ticked", () => {
    const preview: Preview = {
      currency: "USD",
      home_currency: "UGX",
      nightly: [{ entry: 1469457500, published: 629768 }],
      total_home: 1469457500,
      total_quote_currency: 350000,
      raise_allowed: true,
      needs_supervisor: false,
      needs_variance_confirmation: true,
      variance_pct: 233233.1,
      rate_variance_confirm_pct: 100,
    }
    const reasons = [{ name: "RATE-PROMO", description: "Promotion", requires_supervisor: 0 }]
    const line = {
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350000,
        currency: "USD",
        basis: "gross" as const,
        reason_code: "RATE-PROMO",
        note: "",
      },
    }
    expect(rateProblem(line, preview, reasons, true, 100)).toBe(
      "Confirm the nightly rate amount and currency before booking.",
    )
    expect(
      rateProblem(
        { ...line, fixed_rate: { ...line.fixed_rate, confirm_variance: true } },
        preview,
        reasons,
        true,
        100,
      ),
    ).toBe("")
  })

  it("P1-2 & P2-1: rateVarianceInfo uses symmetric ratio measure at threshold 100 and flags all-zero published nights", () => {
    // UGX 350 vs UGX 629,768 at threshold 100 -> ratio 179,834% > 100%, signed -99.94%
    const low = rateVarianceInfo(
      {
        currency: "UGX",
        amount: 350,
        basis: "gross",
        home_currency: "UGX",
        nightly: [{ entry: 350, published: 629768 }],
      },
      100,
    )
    expect(low?.needsConfirmation).toBe(true)
    expect(low?.variancePct).toBeLessThan(-99.9)

    // Exact 0.5x published (314,884) -> ratio 100% <= 100% -> false; -60% (251,907) -> ratio 150% > 100% -> true
    expect(
      rateVarianceInfo({ currency: "UGX", nightly: [{ entry: 314884, published: 629768 }] }, 100)?.needsConfirmation,
    ).toBe(false)
    expect(
      rateVarianceInfo({ currency: "UGX", nightly: [{ entry: 251907, published: 629768 }] }, 100)?.needsConfirmation,
    ).toBe(true)

    // All-zero published night with positive entry triggers confirmation at any positive threshold
    const zeroPub = rateVarianceInfo(
      {
        currency: "USD",
        amount: 350000,
        basis: "gross",
        home_currency: "UGX",
        nightly: [{ entry: 1469457500, published: 0 }],
      },
      100,
    )
    expect(zeroPub?.needsConfirmation).toBe(true)
    expect(zeroPub?.variancePct).toBeNull()
    expect(zeroPub?.publishedHome).toBe(0)
    expect(
      rateVarianceInfo({ currency: "USD", nightly: [{ entry: 1469457500, published: 0 }] }, 0)?.needsConfirmation,
    ).toBe(false)
  })

  it("P2-2: isMatchingRatePreview verifies amount, currency, and basis; rateProblem blocks stale previews", () => {
    const usd350Preview: Preview = {
      currency: "USD",
      amount: 350,
      basis: "gross",
      home_currency: "UGX",
      nightly: [{ entry: 1469458, published: 629768 }],
      total_home: 1469458,
      total_quote_currency: 350,
      raise_allowed: true,
      needs_supervisor: false,
      needs_variance_confirmation: true,
      variance_pct: 133.3,
      variance_entry_home: 1469458,
      variance_published_home: 629768,
      rate_variance_confirm_pct: 100,
    }
    const matching: FixedRate = {
      amount: 350,
      currency: "USD",
      basis: "gross",
      reason_code: "RATE-PROMO",
      note: "",
    }
    const editedAmount: FixedRate = { ...matching, amount: 350000, confirm_variance: true }
    const editedBasis: FixedRate = { ...matching, basis: "net", confirm_variance: true }

    expect(isMatchingRatePreview(usd350Preview, "USD", matching)).toBe(true)
    expect(isMatchingRatePreview(usd350Preview, "USD", editedAmount)).toBe(false)
    expect(isMatchingRatePreview(usd350Preview, "USD", editedBasis)).toBe(false)

    const reasons = [{ name: "RATE-PROMO", description: "Promotion", requires_supervisor: 0 }]
    // Even if confirm_variance was true, a stale preview with mismatched amount/basis must block submit
    expect(rateProblem({ supervisor: "", pin: "", fixed_rate: editedAmount }, usd350Preview, reasons, true, 100)).toBe(
      "Wait for the fixed rate quote.",
    )
    expect(rateProblem({ supervisor: "", pin: "", fixed_rate: editedBasis }, usd350Preview, reasons, true, 100)).toBe(
      "Wait for the fixed rate quote.",
    )
  })
})

describe("K-TENDER quickReservation payment_reference", () => {
  it("newStay initializes payment_reference and walk-in bookingRequest forwards trimmed payment_reference only when paying", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "DLX", room: "101", walkIn: true })
    expect((base as unknown as { payment_reference?: string }).payment_reference).toBe("")

    const paid = {
      ...base,
      guest_name: "Ada Lovelace",
      payment_mode: "Card",
      payment_amount: 150000,
      currency: "UGX",
      payment_reference: "  AUTH-9090  ",
    }
    const paidReq = bookingRequest("PROP-1", paid, "idem-ktender-1")
    expect(paidReq.method).toBe("kamra.api.walk_in")
    expect(paidReq.args).toMatchObject({
      payment_mode: "Card",
      payment_amount: 150000,
      payment_reference: "AUTH-9090",
    })

    // Whitespace-only reference or zero payment_amount omits payment_reference
    const blankRefReq = bookingRequest("PROP-1", { ...paid, payment_reference: "   " }, "idem-ktender-2")
    expect((blankRefReq.args as Record<string, unknown>).payment_reference).toBeUndefined()

    const unpaidReq = bookingRequest("PROP-1", { ...paid, payment_amount: 0 }, "idem-ktender-3")
    expect((unpaidReq.args as Record<string, unknown>).payment_reference).toBeUndefined()
  })
})

describe("K-UX-1 Opus 5.5 R1: P1-1 keystroke-safe OPERA dates, P2-2 defaultRoomType, P2-3 email gating", () => {
  it("P1-1: preserves stay length across Chromium day keystrokes ('2026-12-01' -> '2026-12-15') for 3-night stay", () => {
    const start = newStay({ date: "2026-12-10", nights: 3, room_type: "RT-STD" })
    const step1 = { ...start, ...applyStayDates(start, { check_in_date: "2026-12-01" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS) }
    expect(step1.check_in_date).toBe("2026-12-01")
    expect(step1.check_out_date).toBe("2026-12-04")

    const step2 = { ...step1, ...applyStayDates(step1, { check_in_date: "2026-12-15" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS) }
    expect(step2.check_in_date).toBe("2026-12-15")
    expect(step2.check_out_date).toBe("2026-12-18")
  })

  it("P1-1: preserves Day Use (0 nights) and DAY rate plan across intermediate Chromium day keystrokes", () => {
    const base = newStay({ date: "2026-12-10", nights: 1, room_type: "RT-STD" })
    const start = {
      ...base,
      check_out_date: "2026-12-10",
      rooms: [{ ...base.rooms[0], rate_plan: "DAY" }],
    }
    const step1 = { ...start, ...applyStayDates(start, { check_in_date: "2026-12-01" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS) }
    expect(step1.check_in_date).toBe("2026-12-01")
    expect(step1.check_out_date).toBe("2026-12-01")
    expect(step1.rooms[0].rate_plan).toBe("DAY")

    const step2 = { ...step1, ...applyStayDates(step1, { check_in_date: "2026-12-15" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS) }
    expect(step2.check_in_date).toBe("2026-12-15")
    expect(step2.check_out_date).toBe("2026-12-15")
    expect(step2.rooms[0].rate_plan).toBe("DAY")
  })

  it("P1-1: preserves 3 nights across Chromium 4-digit year keystrokes ('0002' -> '0020' -> '0202' -> '2027')", () => {
    let cur = newStay({ date: "2026-12-10", nights: 3, room_type: "RT-STD" })
    for (const typed of ["0002-12-10", "0020-12-10", "0202-12-10", "2027-12-10"]) {
      cur = { ...cur, ...applyStayDates(cur, { check_in_date: typed }, DAY_USE_IN_CATALOG_ONLY_OPTIONS) }
    }
    expect(cur.check_in_date).toBe("2027-12-10")
    expect(cur.check_out_date).toBe("2027-12-13")
  })

  it("P2-2: defaultRoomType honors server default_room_type and falls back to room_types[0] with zero English regex or bed_type jump", () => {
    const opts = {
      room_types: [
        { name: "THI-CONF", room_type_code: "CONF", room_type_name: "Conference Room", bed_type: "" },
        { name: "THI-JS", room_type_code: "JS", room_type_name: "Junior Suite", bed_type: "King" },
      ],
    } as unknown as Options
    expect(defaultRoomType(opts)).toBe("THI-CONF")
    expect(defaultRoomType({ ...opts, default_room_type: "THI-JS" })).toBe("THI-JS")
  })

  it("P2-3: validateStay allows Frappe-valid emails and never validates hidden email in Walk-in or multi-room mode", () => {
    const single = {
      ...newStay({ date: "2026-12-10", nights: 2, room_type: "RT-STD", guest_name: "Grace Nabirye" }),
      rooms: [{ ...newStay({ date: "2026-12-10", nights: 2, room_type: "RT-STD" }).rooms[0], rate_plan: "BAR" }],
    }
    expect(
      validateStay({ ...single, email: "Grace Nabirye <grace@example.com>" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS),
    ).toEqual([])
    expect(
      validateStay({ ...single, email: "a@x.com, b@y.com" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS),
    ).toEqual([])

    const walkIn = {
      ...single,
      mode: "Walk-in",
      rooms: [{ ...single.rooms[0], room: "101" }],
      email: "Grace Nabirye <grace@example.com>",
    }
    expect(validateStay(walkIn, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toEqual([])
    expect(validateStay({ ...walkIn, email: "not-an-email" }, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toEqual([])
    expect((bookingRequest("PROP-1", walkIn).args as Record<string, unknown>).email).toBeUndefined()

    const multiRoom = {
      ...single,
      email: "not-an-email",
      rooms: [single.rooms[0], { ...single.rooms[0], id: 2 }],
    }
    expect(validateStay(multiRoom, DAY_USE_IN_CATALOG_ONLY_OPTIONS)).toEqual([])
    expect((bookingRequest("PROP-1", multiRoom).args as Record<string, unknown>).email).toBeUndefined()
  })
})

it("restores guest board after a day-use plan locks the meal", () => {
  const options = {rate_plans: [
    {name: "overnight", stay_type: "Overnight"},
    {name: "day", stay_type: "Day Use", meal_plan_policy: "Room Only"},
    {name: "bundle", stay_type: "Overnight", meal_plan_policy: "Fixed Meal Plan", default_meal_plan: "included"},
  ]} as unknown as Options
  expect(resolveMealPlanForRatePlan(options, "bundle", "choice")).toMatchObject({mealPlan: "included", locked: true})
  const stay = newStay({date: "2026-12-10", nights: 1})
  Object.assign(stay.rooms[0], {rate_plan: "overnight", meal_plan: "choice"})
  const plans = {}, meals = {}
  const day = {...stay, ...applyStayDates(stay, {check_out_date: stay.check_in_date}, options, plans, meals)}
  expect(day.rooms[0]).toMatchObject({rate_plan: "day", meal_plan: ""})
  const night = applyStayDates(day, {check_out_date: stay.check_out_date}, options, plans, meals)
  expect(night.rooms?.[0]).toMatchObject({rate_plan: "overnight", meal_plan: "choice"})
})

it("hands each group's negotiated meal terms to the full booking dialog", () => {
  const options = {
    companies: [{ name: "Co", negotiated_rate_plan: "board" }],
    rate_plans: [
      { name: "room", meal_plan_policy: "Room Only" },
      { name: "board", meal_plan_policy: "Fixed Meal Plan", default_meal_plan: "dinner" },
    ],
  } as unknown as Options
  const stay = newStay({ date: "2026-12-10", nights: 1, room_type: "STD" })
  stay.company = "Co"
  stay.rooms.push({ ...stay.rooms[0], id: 2, rate_plan: "" })
  stay.rooms[0].rate_plan = "room"
  const expected = [{ rate_plan: "room", meal_plan: "" }, { rate_plan: "board", meal_plan: "dinner" }]
  expect(bookingRequest("p", stay, undefined, [], options).args).toMatchObject({ rooms: expected })
  const full = handoff(stay, options)
  const extra = full.extra_rooms[0]
  expect(full).toMatchObject(expected[0])
  expect(resolveMealPlanForRatePlan(options, extra.rate_plan || full.rate_plan, extra.meal_plan))
    .toMatchObject({ locked: true, mealPlan: "dinner" })
  expect(extra).toMatchObject(expected[1])
})
