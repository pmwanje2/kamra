// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { expect, it, vi } from "vitest"
import PaymentReceipt from "../src/screens/PaymentReceipt"
import folio from "../src/screens/FolioView.tsx?raw"
import deposit from "../src/components/DepositPanel.tsx?raw"

const { read } = vi.hoisted(() => ({ read: vi.fn() }))
vi.mock("../src/lib/api", () => ({ frappeFetch: read }))
it.each([["original", "ORIGINAL"], ["copy", "COPY – reprint 2"], ["void", "VOID"]])("renders %s", async (status, label) => {
  read.mockResolvedValue({ message: { header: {status, revision: 2, title: "Payment Receipt"},
    property: {currency: "USD"}, party: {}, stay: {}, running: {}, payment: {} } })
  const node = document.createElement("div")
  const root = createRoot(node)
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/receipt/F/A"]}><Routes>
      <Route path="/receipt/:folio/:payment" element={<PaymentReceipt />} /></Routes></MemoryRouter>))
    expect(node.textContent).toContain(label)
    expect(node.querySelector("button")?.closest('[class~="print:hidden"]')).toBeTruthy()
  } finally { await act(async () => root.unmount()) }
})
it("offers receipt actions at both posting locations and every folio payment row", () => {
  expect(folio).toContain('t("Receipt")')
  for (const screen of [folio, deposit]) expect(screen).toContain('t("Print receipt")')
})
