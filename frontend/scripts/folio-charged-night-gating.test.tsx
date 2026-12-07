// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import FolioView from "../src/screens/FolioView"

const { rpc, auth } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), auth: { roles: [] as string[] } }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => auth }))
afterEach(() => vi.unstubAllGlobals())

it.each([false, true])("gates the charged-night preview on capability %s", async enabled => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  auth.roles = enabled ? [] : ["Finance"]
  const folio = { name: "FOL", property: "Hotel", status: "Open", folio_type: "Guest", balance: 0,
    charges: [], payments: [], charges_total: 0, tax_total: 0, payments_total: 0, grand_total: 0 }
  rpc.mockReset().mockImplementation(async (method: string) => {
    if (method === "kamra.api.folio_invoice") return {
      folio, charged_night_correction: enabled, property: { name: "Hotel", currency: "USD" },
      guest: { name: "Guest" }, stay: { reservation: "RES", status: "Checked In" },
      lines: [], summary_by_head: [], tax_summary: [], gst_summary: [],
    }
    if (method.endsWith("linked_records")) return { folios: [], reservations: [] }
    if (method.endsWith("folio_windows_overview")) return { windows: [folio] }
    return []
  })
  const root = createRoot(document.createElement("div"))
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/billing/FOL"]}><Routes>
      <Route path="/billing/:name" element={<FolioView />} />
    </Routes></MemoryRouter>))
    const preview = "kamra.api.correct_charged_nights"
    expect(rpc.mock.calls.filter(([method]) => method === preview)).toEqual(
      enabled ? [[preview, { reservation: "RES", dry_run: 1 }]] : [],
    )
  } finally {
    await act(async () => root.unmount())
  }
})
