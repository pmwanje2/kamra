import { it, expect } from "vitest"
import { agreedRateReady, type AgreedRatePreview } from "../src/lib/agreedRate"
it.each([true, false, undefined])("honours server raise decision %s", (raise_allowed) => {
  const preview = { raises: true, raise_allowed, can_set_rate: false } as AgreedRatePreview
  expect(
    agreedRateReady({ preview, reasonCode: "RATE", supervisor: "", pin: "", codeNeedsSupervisor: false }),
  ).toBe(raise_allowed === true)
})
