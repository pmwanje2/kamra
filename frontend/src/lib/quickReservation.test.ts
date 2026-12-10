// @vitest-environment jsdom
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { describe, expect, it } from "vitest"
import CancelPanel from "../components/CancelPanel"
import StayBar from "../components/quick/StayBar"
import { bookingRequest, defaultHoldExpiresOn, newStay, type Options } from "./quickReservation"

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
