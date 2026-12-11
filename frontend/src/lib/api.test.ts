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

  it("P1-1: preserves Kamra 422 save_fixed_charge msgprint when Frappe stamps default title Message", () => {
    const out = make4xx(
      [
        {
          message: "No exchange rate from USD to UGX for 2026-12-10.",
          title: "Message",
        },
      ],
      { status: 422 },
    )
    expect(out).toBe("No exchange rate from USD to UGX for 2026-12-10.")
    expect(out).not.toBe("That didn't go through. Please try again.")
  })

  it("P1-1: preserves plain msgprint with default title Message followed by bare ValidationError", () => {
    const out = make4xx(
      [{ message: "Cannot post to a closed period.", title: "Message" }],
      {
        status: 417,
        exc_type: "ValidationError",
        exception: "frappe.exceptions.ValidationError",
      },
    )
    expect(out).toBe("Cannot post to a closed period.")
  })

  it("P1-1: preserves orange warning msgprint with default title Message", () => {
    const out = make4xx(
      [
        {
          message: "Credit limit exceeded for corporate account.",
          indicator: "orange",
          title: "Message",
        },
      ],
      { status: 417 },
    )
    expect(out).toBe("Credit limit exceeded for corporate account.")
  })

  it("P1-1: preserves translated MandatoryError message when Frappe keeps default title Message", () => {
    const out = make4xx(
      [
        {
          message: "Erreur : Valeur manquante pour Payment Entry : Centre de coût",
          title: "Message",
        },
      ],
      {
        status: 417,
        exc_type: "MandatoryError",
        exception: "frappe.exceptions.MandatoryError: [Payment Entry, None]: cost_center",
      },
    )
    expect(out).toBe("Erreur : Valeur manquante pour Payment Entry : Centre de coût")
  })

  it("P3-5: returns the first missing-field MandatoryError message after skipping Successfully Reconciled", () => {
    const out = make4xx(
      [
        SUCCESSFULLY_RECONCILED,
        {
          message: "Error: Value missing for Payment Entry: Cost Center",
          title: "Message",
        },
        {
          message: "Error: Value missing for Payment Entry: Party",
          title: "Message",
        },
      ],
      {
        status: 417,
        exc_type: "MandatoryError",
        exception: "frappe.exceptions.MandatoryError: [Payment Entry, None]: cost_center, party",
      },
    )
    expect(out).toBe("Error: Value missing for Payment Entry: Cost Center")
  })
})
