import { renderToStaticMarkup } from "react-dom/server"
import { expect, it, vi } from "vitest"
import { SettlementPreview } from "../src/components/SettlementPreview"

vi.mock("../src/lib/i18n", () => ({ t: (text: string) => text }))
vi.mock("../src/lib/api", () => ({}))
vi.mock("../src/lib/resource", () => ({}))
vi.mock("../src/lib/utils", () => ({ formatDate: (date: string) => date }))

function preview(balance?: number) {
  const quote = {
    currency: "USD", home_currency: "UGX", rate: 4262.6, rate_date: "2026-12-04",
    quote_id: "deposit", home_amount: 85252,
  }
  return renderToStaticMarkup(<SettlementPreview result={{ key: "deposit", quote }} amount={20} balance={balance} />)
}

it.each([0, undefined, -100])("shows the advance with no open balance (%s)", balance => {
  const html = preview(balance)
  expect(html).toContain("UGX 85,252")
  expect(html).not.toContain("Change due")
  expect(html).not.toContain("NaN")
})
it("shows the excess as folio credit and warns against handing out cash", () => {
  const html = preview(80000)
  expect(html).toContain("Credit on folio")
  expect(html).toContain("UGX 5,252")
  expect(html).toContain("Full tender posts to the folio; do not hand out cash change.")
  expect(html).not.toContain("Change due")
})
it("shows a fully settled balance for an exact tender", () => {
  expect(preview(85252)).toContain("Settled in full")
})
