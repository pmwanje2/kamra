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
