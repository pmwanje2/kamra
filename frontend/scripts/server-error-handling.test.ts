import { expect, it, vi } from "vitest"
import { serverError } from "../src/lib/api"

vi.mock("../src/lib/i18n", () => ({ t: (text: string) => text }))

const notice = { message: "Book Advance Payments as Liability option is chosen." }
const refusal = "HSP-CASHIER-ADJUSTMENT: Cashier receipts cannot carry deductions."
const raising = { message: `<b>${refusal}</b>`, raise_exception: 1 }

function response(entries: unknown[], exception?: string) {
  return serverError({ status: 417, body: JSON.stringify({
    _server_messages: JSON.stringify(entries.map(entry =>
      typeof entry === "string" ? entry : JSON.stringify(entry))),
    exception,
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
