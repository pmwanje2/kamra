// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { expect, it, vi } from "vitest"
import GroupQuotation from "../src/screens/GroupQuotation"
import { call } from "../src/lib/api"

vi.mock("../src/lib/api", () => ({ call: vi.fn() }))
vi.mock("../src/lib/money", () => ({ cur: () => "$", fmtAmount: String }))

it.each([
  [1, 1, 130, 260], [1, 0, 120, 240], [0, 1, 110, 220],
])("prints the sold nightly rate and subtotal (tax %i, levy %i)", async (tax, levy, rate, subtotal) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.mocked(call).mockResolvedValue({
    property: { property_name: "Hotel", tax_label: "VAT" }, group: { name: "G" },
    prices: { nights: 2, rates_include_tax: tax, room_levy_inclusive: levy,
      before_tax: 200, tax: 40, levy: 20, total: 260,
      rows: [{ room_type: "Suite", room_nights: 2, rooms: 1, nightly: {}, rate: 100,
        before_tax: 200, tax: 40, levy: 20, total: 260 }] },
  })
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/G"]}><Routes>
      <Route path="/:name" element={<GroupQuotation />} /></Routes></MemoryRouter>))
    expect(host.querySelector("tbody tr")?.children[3].textContent).toBe("$" + rate)
    expect(host.querySelector("tfoot tr")?.lastElementChild?.textContent).toBe("$" + subtotal)
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
