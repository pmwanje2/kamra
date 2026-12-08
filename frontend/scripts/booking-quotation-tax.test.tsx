// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { expect, it, vi } from "vitest"
import { call } from "../src/lib/api"
import BookingQuotation from "../src/screens/BookingQuotation"

vi.mock("../src/lib/api", () => ({ call: vi.fn() }))

const estimate = {
  label: "VAT 18%", rate: 18, inclusive: true, amount: 192133, currency: "UGX",
  text: "VAT 18% ≈ UGX 192,133 · final on tax invoice",
}

it.each([
  { site: "bridge", taxFields: { tax_display: estimate } },
  { site: "non-bridge", taxFields: {} },
])("renders the quotation tax for a $site site", async ({ site, taxFields }) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.mocked(call).mockResolvedValue({
    property: { property_name: "Hotel", tax_label: "VAT", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG" },
    booking: { name: "R1", guest_name: "Guest", check_in_date: "2026-03-20", check_out_date: "2026-03-21", nights: 1 },
    nights: [], lines: [], terms: [], issued_on: "2026-03-19",
    totals: { total: 1259536, tax: 0, deposit_due: 0, ...taxFields },
  })
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/R1"]}><Routes>
      <Route path="/:name" element={<BookingQuotation />} />
    </Routes></MemoryRouter>))
    const rows = [...host.querySelectorAll("tr")].map(row =>
      [...row.cells].map(cell => cell.textContent?.trim()).join(" "))
    if (site === "bridge") {
      expect(rows.join(" ")).toContain(estimate.text)
      expect(rows).not.toContain("VAT UGX 0")
    } else {
      expect(rows).toContain("VAT UGX 0")
      expect(host.textContent).not.toContain("final on tax invoice")
    }
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

it("prints the confirmed booking, advance receipt, balance and payment instructions", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  const root = createRoot(host)
  vi.mocked(call).mockResolvedValue({
    title: "Booking Confirmation", property: { currency: "USD", tax_label: "Tax" },
    booking: { name: "R1", status: "Confirmed" }, nights: [], lines: [], terms: [],
    totals: { total: 240 }, confirmation: { deposits: [{ receipt_no: "PE-7", amount: 40 }],
      received: 40, balance_due: 200, instructions: ["Example Bank · 123"] },
  })
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/R1"]}><Routes>
      <Route path="/:name" element={<BookingQuotation />} /></Routes></MemoryRouter>))
    for (const label of ["Booking Confirmation", "Deposits received", "PE-7", "40", "Balance due", "200", "Example Bank · 123"])
      expect(host.textContent).toContain(label)
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
