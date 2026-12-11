import { describe, expect, it, vi } from "vitest"
import { serverError } from "./api"

vi.mock("./i18n", () => ({ t: (text: string) => text }))

function make4xx(
  entries: unknown[],
  opts: { status?: number; exception?: string; exc_type?: string } = {},
) {
  return serverError({
    status: opts.status ?? 417,
    body: JSON.stringify({
      _server_messages: JSON.stringify(
        entries.map((entry) => (typeof entry === "string" ? entry : JSON.stringify(entry))),
      ),
      ...(opts.exception !== undefined ? { exception: opts.exception } : {}),
      ...(opts.exc_type !== undefined ? { exc_type: opts.exc_type } : {}),
    }),
  })
}

const SUCCESSFULLY_RECONCILED = {
  message: "Successfully Reconciled",
  as_table: false,
  title: "Message",
}

describe("F-5 serverError() _server_messages refusal hygiene", () => {
  it("prefers a raising coded refusal over an earlier Successfully Reconciled msgprint", () => {
    const out = make4xx([
      SUCCESSFULLY_RECONCILED,
      {
        message: "[HSP-TRF-001] Transfer clearing failed: Payment Entry has no remaining allocation.",
        raise_exception: 1,
      },
    ])
    expect(out).toBe(
      "[HSP-TRF-001] Transfer clearing failed: Payment Entry has no remaining allocation.",
    )
  })

  it("returns the real MandatoryError message instead of an earlier Successfully Reconciled msgprint", () => {
    const out = make4xx(
      [
        SUCCESSFULLY_RECONCILED,
        { message: "Error: Value missing for Payment Entry: Cost Center" },
      ],
      {
        exc_type: "MandatoryError",
        exception: "frappe.exceptions.MandatoryError: [Payment Entry, None]: cost_center",
      },
    )
    expect(out).toBe("Error: Value missing for Payment Entry: Cost Center")
    expect(out).not.toContain("Successfully Reconciled")
  })

  it("never surfaces Successfully Reconciled on MandatoryError when only the info msgprint is in _server_messages", () => {
    const out = make4xx([SUCCESSFULLY_RECONCILED], {
      exc_type: "MandatoryError",
      exception: "frappe.exceptions.MandatoryError: [Payment Entry, None]: cost_center",
    })
    expect(out).not.toContain("Successfully Reconciled")
    expect(out).toBe("[Payment Entry, None]: cost_center")
  })

  it("returns a non-raising coded ValidationError refusal over an earlier Successfully Reconciled dict entry", () => {
    const out = make4xx(
      [
        SUCCESSFULLY_RECONCILED,
        { message: "[HSP-TRF-002] Debtors account currency must match property currency." },
      ],
      {
        exc_type: "ValidationError",
        exception: "frappe.exceptions.ValidationError",
      },
    )
    expect(out).toBe("[HSP-TRF-002] Debtors account currency must match property currency.")
    expect(out).not.toContain("Successfully Reconciled")
  })

  it("returns a coded refusal when _server_messages contains JSON-encoded plain string entries", () => {
    const out = make4xx(
      [
        JSON.stringify("Successfully Reconciled"),
        JSON.stringify("[HSP-TRF-002] Debtors account currency mismatch."),
      ],
      {
        exc_type: "ValidationError",
        exception: "frappe.exceptions.ValidationError",
      },
    )
    expect(out).toBe("[HSP-TRF-002] Debtors account currency mismatch.")
    expect(out).not.toContain("Successfully Reconciled")
  })

  it("skips a green informational msgprint before a non-raising KMR refusal", () => {
    const out = make4xx(
      [
        { message: "Reconciliation complete", indicator: "green", title: "Message" },
        { message: "[KMR-PAY-001] Folio balance changed during settlement." },
      ],
      {
        exc_type: "ValidationError",
        exception: "frappe.exceptions.ValidationError: ",
      },
    )
    expect(out).toBe("[KMR-PAY-001] Folio balance changed during settlement.")
  })

  it("never surfaces a lone Successfully Reconciled msgprint as the error on a failed 4xx request", () => {
    const out = make4xx([SUCCESSFULLY_RECONCILED], { status: 417 })
    expect(out).not.toContain("Successfully Reconciled")
    expect(out).toBe("That didn't go through. Please try again.")
  })

  it("prefers the last red/error indicator refusal after earlier informational messages", () => {
    const out = make4xx([
      SUCCESSFULLY_RECONCILED,
      { message: "Payment entry updated", indicator: "blue", title: "Message" },
      { message: "[HSP-TRF-003] Final blocking refusal", indicator: "red" },
    ])
    expect(out).toBe("[HSP-TRF-003] Final blocking refusal")
  })
})
