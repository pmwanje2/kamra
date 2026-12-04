import { expect, it } from "vitest"
import {
  fixedArgs,
  rateProblem,
  handoff,
  quoteArgs,
  bookingRequest,
  newStay,
  preferFull,
  setPreferFull,
} from "../src/lib/quickReservation"

const fixed = {
  amount: 125,
  currency: "USD",
  basis: "gross",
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
    fixed_rate_amount: 125,
    fixed_rate_currency: "USD",
    fixed_rate_basis: "gross",
    fixed_rate_reason_code: "RATE",
  })
  const withNewNote = { ...line, fixed_rate: { ...fixed, note: "Follow-up" } }
  expect(quoteArgs("Hotel", stay, withNewNote)).toEqual(quoteArgs("Hotel", stay, line))
  expect(fixedArgs(fixed)).toMatchObject({
    fixed_rate_amount: 125,
    fixed_rate_currency: "USD",
    fixed_rate_basis: "gross",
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
it("requires a fresh preview and the mandatory policy reason", () => {
  expect(rateProblem(line, undefined)).toBeTruthy()
  expect(
    rateProblem(
      { ...line, fixed_rate: { ...fixed, reason_code: "" } },
      { cut_pct: 5, approval_waived_by_policy: true, total_home: 500000, total_quote_currency: 125 },
    ),
  ).toBeTruthy()
  expect(rateProblem(line, { needs_supervisor: true })).toBeTruthy()
  expect(rateProblem(line, { raise_allowed: false })).toBe("Rate exceeds the desk limit.")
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

it("validates changed nights and the selected server reason", () => {
  const totals = { total_quote_currency: 125, total_home: 500000 }
  const reasons = [
    { name: "RATE", description: "Contract", requires_supervisor: 0 },
    { name: "AUTH", description: "Exception", requires_supervisor: 1 },
  ]
  const changed = { ...totals, cut_pct: 0, raise_pct: 0, nightly: [{ entry: 125, published: 0 }] }
  const override = (code: string, note = "") => ({
    ...line,
    fixed_rate: { ...fixed, reason_code: code, note },
  })
  for (const p of [changed, { ...totals, cut_pct: 5 }, { ...totals, raise_pct: 5 }]) {
    expect(rateProblem(override(""), p, reasons)).toBeTruthy()
    expect(rateProblem(override("unlisted"), p, reasons)).toBeTruthy()
    expect(rateProblem(override("RATE"), p, reasons)).toBe("")
    expect(rateProblem(override("AUTH"), p, reasons)).toBeTruthy()
    expect(rateProblem(override("AUTH", "Approved"), { ...p, approval_waived_by_policy: true }, reasons)).toBe("")
  }
  expect(rateProblem({ ...line, fixed_rate: { ...fixed, amount: -1 } })).toMatch(
    /positive|greater than zero/i,
  )
})
it("passes group defaults only for matching reasons and preserves distinct per-room approvals", () => {
  const second = { ...line, rate_plan: "RACK", supervisor: "gm", pin: "1234" }
  const group = {
    ...stay,
    rooms: [line, second],
    mode: "Hold",
    notes: "private",
    source: "OTA",
    email: "x@y.test",
  }
  const { args } = bookingRequest("Hotel", group, "request")
  expect(args).toMatchObject({
    status: "Held",
    fixed_rate_reason_code: "RATE",
    fixed_rate_note: "Contract",
    rooms: [
      { ...fixedArgs(fixed), rate_plan: "CORP" },
      { ...fixedArgs(fixed), rate_plan: "RACK", supervisor_user: "gm", supervisor_pin: "1234" },
    ],
  })
  for (const k of ["email", "instructions", "source", "guest", "idempotency_key"])
    expect(args).not.toHaveProperty(k)
  const mixed = bookingRequest("Hotel", {
    ...group,
    rooms: [line, { ...second, fixed_rate: { ...fixed, note: "different" } }],
  })
  expect(mixed.args.fixed_rate_note).toBeUndefined()
})
it("keeps single-booking details out of walk-in writes", () => {
  const data = { ...stay, guest: "GUEST", source: "OTA", notes: "hello", eta: "10:00", market_segment: "A" }
  for (const mode of ["Walk-in", "Confirm"]) {
    const { args } = bookingRequest("Hotel", { ...data, mode }, "request")
    expect(args).toMatchObject({ guest: "GUEST", idempotency_key: "request" })
    if (mode === "Walk-in")
      for (const k of ["instructions", "stay_details", "market_segment", "source", "email"])
        expect(args).not.toHaveProperty(k)
  }
})
it("checks fixed-rate sign-off against the eligible manager list", () => {
  const signed = { ...line, supervisor: "gm", pin: "1234" }
  const p = { needs_supervisor: true, total_home: 100, total_quote_currency: 1 }
  expect(rateProblem(signed, { ...p, supervisors: [] })).toBeTruthy()
  expect(rateProblem(signed, { ...p, supervisors: [{ user: "gm", full_name: "Manager" }] })).toBe("")
  expect(handoff({ ...stay, rooms: [signed] })).toMatchObject({
    supervisor_user: "gm",
    supervisor_pin: "1234",
  })
})

it("guards a within-limit cut when RATE-MGR requires approval unless the policy waives it", () => {
  const reasons = [{ name: "RATE-MGR", description: "Manager agreement", requires_supervisor: 1 }]
  const preview = {
    total_home: 90000, total_quote_currency: 90, cut_pct: 10, needs_supervisor: false,
    supervisors: [{ user: "GM", full_name: "Manager" }],
  }
  const override = { ...line, fixed_rate: { ...fixed, reason_code: "RATE-MGR", note: "Matched contract" } }
  expect(rateProblem(override, preview, reasons)).toBe("Manager sign-off required.")
  expect(rateProblem({ ...override, supervisor: "GM" }, preview, reasons)).toBeTruthy()
  expect(rateProblem({ ...override, supervisor: "Other", pin: "1234" }, preview, reasons)).toBeTruthy()
  expect(rateProblem({ ...override, supervisor: "GM", pin: "1234" }, preview, reasons)).toBe("")
  expect(rateProblem(override, { ...preview, approval_waived_by_policy: true }, reasons)).toBe("")
})

it("lets rate setters use RATE-MGR without a second manager while respecting an explicit quote gate", () => {
  const reasons = [{ name: "RATE-MGR", description: "Manager agreement", requires_supervisor: 1 }]
  const override = { ...line, fixed_rate: { ...fixed, reason_code: "RATE-MGR", note: "Matched contract" } }
  const preview = { total_home: 90000, total_quote_currency: 90, cut_pct: 10, needs_supervisor: false, supervisors: [] }
  expect(rateProblem(override, preview, reasons, true)).toBe("")
  expect(rateProblem(override, { ...preview, needs_supervisor: true }, reasons, true)).toBeTruthy()
})
