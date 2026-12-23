import { describe, expect, it } from "vitest"
import bookingFormTests from "./kux1-booking-forms.test.tsx?raw"

const EMAIL = /[\w.%+-]+@([a-z0-9-]+(?:\.[a-z0-9-]+)*)/gi

/** Domains RFC 2606 and RFC 6761 reserve, so they can never reach a mailbox. */
function isReserved(domain: string): boolean {
  return /(?:^|\.)(?:example\.(?:com|net|org)|example|test|invalid|localhost)$/i.test(domain)
}

describe("booking form test fixtures", () => {
  it("use only RFC 2606 placeholder email domains", () => {
    const perLine = bookingFormTests
      .split("\n")
      .map((line) => Array.from(line.matchAll(EMAIL), (match) => match[1]))
    expect(perLine.flat().length).toBeGreaterThan(0)

    // Compare a count, never the addresses: a failure must not print them.
    const offendingLines = perLine.filter((domains) => domains.some((d) => !isReserved(d))).length
    expect(offendingLines, "lines with a non-placeholder email address").toBe(0)
  })
})
