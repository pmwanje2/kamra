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
  [1, 1, 130, 260], [1, 0, 120, 240], [0, 1, 110, 220], [0, 0, 100, 200],
])("prints the sold nightly rate and subtotal (tax %i, levy %i)", async (tax, levy, rate, subtotal) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.mocked(call).mockResolvedValue({
    property: { property_name: "Hotel", tax_label: "VAT" }, group: { name: "G" },
    prices: { nights: 2, rates_include_tax: tax, room_levy_inclusive: levy,
      sold_subtotal: subtotal, room_tax: 40, levy_tax: 0, before_tax: 200, tax: 40, levy: 20, total: 260,
      rows: [{ room_type: "Suite", room_nights: 2, rooms: 1, nightly: {}, rate: 100, sold_rate: rate,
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

it("prints only room VAT as included when a taxable levy is added", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  const amounts = { before_tax: 200000, tax: 36396, levy: 2000, total: 238596, cleaning_fee: 200, cleaning_tax: 36,
    sold_subtotal: 236000, room_tax: 36000, levy_tax: 360 }
  vi.mocked(call).mockResolvedValue({
    property: { property_name: "Hotel", tax_label: "VAT" }, group: { name: "G" },
    prices: { ...amounts, nights: 2, rates_include_tax: 1, room_levy_inclusive: 0,
      rows: [{ ...amounts, room_type: "Suite", room_nights: 2, rooms: 1, nightly: {},
        rate: 100000, sold_rate: 118000, cleaning_fee_per_room: 236 }] },
  })
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/G"]}><Routes>
      <Route path="/:name" element={<GroupQuotation />} /></Routes></MemoryRouter>))
    expect(host.querySelector("tbody tr")?.children[3].textContent).toBe("$118000")
    const footer = host.querySelector("tfoot")!.textContent
    expect(footer).toContain("Room subtotal$236000")
    expect(host.querySelector("tbody")?.textContent).toMatch(/Cleaning fee per room.*\$236/)
    expect(footer).toContain("Cleaning fee$236")
    expect(footer).toContain("VAT on cleaning fee (included)$36")
    expect(footer).toContain("VAT (included)$36000")
    expect([...host.querySelectorAll("tfoot tr")].map(r => r.lastElementChild?.textContent)).toContain("$360")
    expect(footer).not.toContain("(included)$36360")
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
