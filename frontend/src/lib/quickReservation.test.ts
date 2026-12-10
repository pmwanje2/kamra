// @vitest-environment jsdom
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { describe, expect, it } from "vitest"
import CancelPanel from "../components/CancelPanel"
import StayBar from "../components/quick/StayBar"
import {
  bookingRequest,
  defaultHoldExpiresOn,
  fixedArgs,
  fixedQuoteArgs,
  newStay,
  rateProblem,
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
})
