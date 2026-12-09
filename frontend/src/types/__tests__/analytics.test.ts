import { expect, expectTypeOf, it } from "vitest"
import canonical from "../../../../kamra/tests/fixtures/period_payload.v1.json"
import fixture from "../../test/fixtures/periodPayload.v1.json"
import type { PeriodPayload } from "../analytics"

it("shares the canonical December MTD payload with the backend", () => {
  expect(fixture).toEqual(canonical)
  expect(fixture.id).toBe("mtd")
  expect(fixture.status).toBe("open")
  // JSON imports widen string literals. Verify the values before narrowing.
  expectTypeOf({ ...fixture, id: "mtd", status: "open" } as const).toMatchTypeOf<PeriodPayload>()
})

it("reconciles department net revenue and allowances to period revenue", () => {
  const net = fixture.departments.reduce((sum, row) => sum + row.net, 0)
  const allowances = Object.values(fixture.allowances).reduce((sum, amount) => sum + amount, 0)
  expect(net + allowances).toBe(fixture.total_revenue)
  const checkGross = (rows: PeriodPayload["departments"]) => {
    for (const row of rows) {
      expect(row.net + row.tax).toBe(row.gross)
      checkGross(row.children)
    }
  }
  checkGross(fixture.departments)
})
