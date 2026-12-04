import { expect, it } from "vitest"
import {
  fixedArgs,
  quoteArgs,
  bookingRequest,
  newStay,
  preferFull,
  setPreferFull,
} from "../src/lib/quickReservation"

const fixed = {
  amount: 125,
  currency: "USD",
  basis: "inclusive",
  reason_code: "RATE",
  note: "Contract",
} as const
const stay = newStay({ room_type: "DLX", date: "2030-03-04", room: "101" })
const line = { ...stay.rooms[0], rate_plan: "CORP", fixed_rate: fixed }
it("quotes dates, occupancy, selected plan and tax basis without guest details", () => {
  expect(quoteArgs("Hotel", stay, line)).toEqual({
    property: "Hotel",
    room_type: "DLX",
    adults: 2,
    children: 0,
    check_in_date: "2030-03-04",
    check_out_date: "2030-03-05",
    rate_plan: "CORP",
    ...fixedArgs(fixed),
  })
  expect(fixedArgs(fixed)).toMatchObject({
    fixed_rate_amount: 125,
    fixed_rate_currency: "USD",
    fixed_rate_basis: "inclusive",
  })
})
it("preserves each group's own fixed rate", () => {
  const result = bookingRequest("Hotel", {
    ...stay,
    rooms: [line, { ...line, fixed_rate: { ...fixed, amount: 99 } }],
  })
  expect(result.method).toBe("kamra.api.create_group_booking")
  expect(result.args.rooms.map((r) => r.fixed_rate_amount)).toEqual([125, 99])
})
it("routes walk-ins and holds", () => {
  expect(bookingRequest("Hotel", { ...stay, mode: "Walk-in" }).method).toBe("kamra.api.walk_in")
  expect(bookingRequest("Hotel", { ...stay, mode: "Hold" }).args.status).toBe("Held")
})
it("survives unavailable preference storage", () => {
  setPreferFull("a", true)
  expect(preferFull("a")).toBe(false)
})
import { rateProblem, handoff } from "../src/lib/quickReservation"
it("requires a fresh preview and the mandatory policy reason", () => {
  expect(rateProblem(line, undefined)).toBeTruthy()
  expect(
    rateProblem({ ...line, fixed_rate: { ...fixed, note: "" } }, { approval_waived_by_policy: true }),
  ).toBeTruthy()
  expect(rateProblem(line, { needs_supervisor: true })).toBeTruthy()
  expect(rateProblem(line, { raise_allowed: false, message: "Above desk limit" })).toBe("Above desk limit")
})
it("hands pinned room, guest title and fixed rate to the full booking form", () => {
  expect(handoff({ ...stay, salutation: "Dr", rooms: [line] })).toMatchObject({
    mode: "full",
    date: stay.check_in_date,
    room: "101",
    room_type: "DLX",
    salutation: "Dr",
    fixed_rate: fixed,
  })
})
