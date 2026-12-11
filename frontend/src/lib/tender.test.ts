import { describe, expect, it } from "vitest"
import { resolveWalkInTender, tenderNeedsReference } from "./tender"

describe("K-TENDER frontend/src/lib/tender", () => {
  const ugLocale = {
    payment_tender_types: {
      Cash: "Cash",
      "Foreign Cash": "Foreign Cash",
      Card: "Card",
      "Bank Transfer": "Bank Transfer",
      "Mobile Money": "Instant",
      "Payment Link": "Payment Link",
      "PDQ Visa": "Card",
      "Airtel Money": "Instant",
      "Stanbic Wire": "Bank Transfer",
    },
  }

  it("tenderNeedsReference matches FolioView's former inline predicate across all tender types", () => {
    for (const mode of ["Card", "Bank Transfer", "Mobile Money", "PDQ Visa", "Airtel Money", "Stanbic Wire"]) {
      expect(tenderNeedsReference(ugLocale, mode), mode).toBe(true)
    }
    for (const mode of ["Cash", "Foreign Cash", "Payment Link", "Unknown", ""]) {
      expect(tenderNeedsReference(ugLocale, mode), mode || "(empty)").toBe(false)
    }
    expect(tenderNeedsReference(ugLocale, null)).toBe(false)
    expect(tenderNeedsReference(ugLocale, undefined)).toBe(false)

    // Fallback when payment_tender_types is omitted (default system modes)
    expect(tenderNeedsReference({}, "Card")).toBe(true)
    expect(tenderNeedsReference({}, "Bank Transfer")).toBe(true)
    expect(tenderNeedsReference({}, "Cash")).toBe(false)
    expect(tenderNeedsReference({}, "Foreign Cash")).toBe(false)
    expect(tenderNeedsReference({}, "Unknown")).toBe(false)
    expect(tenderNeedsReference({ payment_tender_types: { UPI: "Instant" } }, "UPI")).toBe(true)
  })

  it("resolveWalkInTender defaults to stay fixed-rate currency when tenderable for the chosen mode, else home", () => {
    const modes = [
      { mode: "Cash", currencies: ["UGX", "USD"] },
      { mode: "Card", currencies: ["UGX"] },
      { mode: "Bank Transfer", currencies: ["UGX", "USD"] },
    ]
    const rates = { USD: 4198.45 }

    // USD stay + Cash (takes USD & tenderable) -> defaults to USD
    expect(resolveWalkInTender(modes, "UGX", { mode: "", currency: "" }, "USD", rates)).toEqual({
      mode: "Cash",
      currency: "USD",
    })

    // USD stay + Card (takes UGX only) -> defaults to home UGX
    expect(resolveWalkInTender(modes, "UGX", { mode: "Card", currency: "" }, "USD", rates)).toEqual({
      mode: "Card",
      currency: "UGX",
    })

    // EUR stay + Cash (EUR not in Cash currencies / not tenderable) -> defaults to home UGX
    expect(resolveWalkInTender(modes, "UGX", { mode: "Cash", currency: "" }, "EUR", rates)).toEqual({
      mode: "Cash",
      currency: "UGX",
    })

    // USD stay + Cash when USD is NOT tenderable (absent from tenderable rates) -> defaults to home UGX
    expect(resolveWalkInTender(modes, "UGX", { mode: "Cash", currency: "" }, "USD", {})).toEqual({
      mode: "Cash",
      currency: "UGX",
    })

    // Explicit user override (e.g. picked UGX on Cash for a USD stay) is preserved
    expect(resolveWalkInTender(modes, "UGX", { mode: "Cash", currency: "UGX" }, "USD", rates)).toEqual({
      mode: "Cash",
      currency: "UGX",
    })
  })

  it("P2-2: resolveWalkInTender promotes standalone Cash + foreign preferred currency to Foreign Cash", () => {
    const standaloneModes = [
      { mode: "Cash", currencies: ["UGX", "USD"], useForeignCash: true },
      { mode: "Card", currencies: ["UGX"] },
      { mode: "Foreign Cash", currencies: ["USD"] },
    ]
    const rates = { USD: 4198.45 }
    expect(
      resolveWalkInTender(standaloneModes, "UGX", { mode: "", currency: "" }, "USD", rates),
    ).toEqual({ mode: "Foreign Cash", currency: "USD" })
    expect(
      resolveWalkInTender(standaloneModes, "UGX", { mode: "Cash", currency: "" }, "USD", rates),
    ).toEqual({ mode: "Foreign Cash", currency: "USD" })
    expect(
      resolveWalkInTender(standaloneModes, "UGX", { mode: "Cash", currency: "UGX" }, "USD", rates),
    ).toEqual({ mode: "Cash", currency: "UGX" })
  })
})
