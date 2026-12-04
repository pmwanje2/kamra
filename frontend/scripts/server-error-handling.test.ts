import { expect, it, vi } from "vitest"
import { serverError } from "../src/lib/api"

vi.mock("../src/lib/i18n", () => ({ t: (text: string) => text }))

const notice = { message: "Book Advance Payments as Liability option is chosen." }
const refusal = "HSP-CASHIER-ADJUSTMENT: Cashier receipts cannot carry deductions."
const raising = { message: `<b>${refusal}</b>`, raise_exception: 1 }

function response(entries: unknown[], exception?: string, exc_type?: string) {
  return serverError({ status: 417, body: JSON.stringify({
    _server_messages: JSON.stringify(entries.map(entry =>
      typeof entry === "string" ? entry : JSON.stringify(entry))),
    exception, exc_type,
  }) })
}

it("returns the blocking payment refusal after an informational notice", () => {
  expect(response([notice, raising])).toBe(refusal)
})
it("uses the exception when the server messages are only informational", () => {
  expect(response([notice], `frappe.exceptions.ValidationError: ${refusal}`)).toBe(refusal)
})
it("strips HTML from a single raising message", () => {
  expect(response([raising])).toBe(refusal)
})
it("selects the last raising message even around malformed entries", () => {
  expect(response([{ ...notice, raise_exception: 1 }, "invalid", raising, notice])).toBe(refusal)
})
it.each(["red", "error"])("prefers an indicator of %s over the exception fallback", indicator => {
  expect(response([notice, { message: refusal, indicator }], "ValidationError: Other failure")).toBe(refusal)
})
it("falls back to the first notice when the exception is empty", () => {
  expect(response([notice, { message: "Later notice" }], "  ")).toBe(notice.message)
})

it.each([
  ["MandatoryError", "[Payment Entry, None]: cost_center"],
  [undefined, "frappe.exceptions.MandatoryError: [Payment Entry, None]: cost_center"],
])("shows the missing field label for %s / %s", (type, exception) => {
  const message = "Error: Value missing for Payment Entry: Cost Center"
  expect(response([{ message }], exception, type)).toBe(message)
})

it.each([undefined, "frappe.exceptions.ValidationError: ['Row 1: bad', 'Row 2: bad']"])(
  "formats list-style refusals with exception %s", exception => {
    const message = ["<b>Row 1</b>: bad", "<b>Row 2</b>: bad"]
    expect(response([{ message, raise_exception: 1 }], exception)).toBe("Row 1: bad; Row 2: bad")
  },
)

it.each(["frappe.exceptions.ValidationError", "frappe.exceptions.ValidationError: "])(
  "uses the plain message for bare exception %s", exception => {
    expect(response([{ message: refusal }], exception)).toBe(refusal)
  },
)

it("shows the missing field after a Payment Entry alert", () => {
  const message = "Error: Value missing for Payment Entry: Cost Center"
  const exception = "frappe.exceptions.MandatoryError: [Payment Entry, None]: cost_center"
  expect(response([{ ...notice, alert: 1 }, { message }], exception, "MandatoryError")).toBe(message)
})

it("uses the alert when it is the only message and there is no exception", () => {
  expect(response([{ ...notice, alert: 1 }])).toBe(notice.message)
})
