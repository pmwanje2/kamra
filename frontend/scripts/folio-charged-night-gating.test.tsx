// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from "react-router-dom"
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

function invoiceFor(name: string, enabled: boolean) {
  const folio = { name, property: "Hotel", status: "Open", folio_type: "Guest", balance: 0,
    charges: [], payments: [], charges_total: 0, tax_total: 0, payments_total: 0, grand_total: 0 }
  return {
    folio, charged_night_correction: enabled, property: { name: "Hotel", currency: "USD" },
    guest: { name: "Guest" }, stay: { reservation: `RES-${name}`, status: "Checked In" },
    lines: [], summary_by_head: [], tax_summary: [], gst_summary: [],
  }
}

it.each([false, true])("gates the charged-night preview on capability %s", async enabled => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  auth.roles = enabled ? [] : ["Finance"]
  const invoice = invoiceFor("FOL", enabled)
  rpc.mockReset().mockImplementation(async (method: string) => {
    if (method === "kamra.api.folio_invoice") return invoice
    if (method.endsWith("linked_records")) return { folios: [], reservations: [] }
    if (method.endsWith("folio_windows_overview")) return { windows: [invoice.folio] }
    return []
  })
  const root = createRoot(document.createElement("div"))
  try {
    await act(async () => root.render(<MemoryRouter initialEntries={["/billing/FOL"]}><Routes>
      <Route path="/billing/:name" element={<FolioView />} />
    </Routes></MemoryRouter>))
    const preview = "kamra.api.correct_charged_nights"
    expect(rpc.mock.calls.filter(([method]) => method === preview)).toEqual(
      enabled ? [[preview, { reservation: "RES-FOL", dry_run: 1 }]] : [],
    )
  } finally {
    await act(async () => root.unmount())
  }
})

it.each(["pending", "edited"])("discards the %s correction on navigation", async phase => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  auth.roles = ["Finance"]
  const previewA = { nights: [{ date: "2030-01-01", charged: 20, new: 10 }] }
  let resolveA!: (value: typeof previewA) => void
  const delayedA = new Promise<typeof previewA>(resolve => { resolveA = resolve })
  let resolveB!: (value: ReturnType<typeof invoiceFor>) => void
  const delayedB = new Promise<ReturnType<typeof invoiceFor>>(resolve => { resolveB = resolve })
  rpc.mockReset().mockImplementation(async (method, args) => {
    if (method === "kamra.api.folio_invoice") {
      return args.folio === "B" ? delayedB : invoiceFor(args.folio, true)
    }
    if (method === "kamra.api.correct_charged_nights") {
      return args.reservation === "RES-A" ? delayedA : { nights: [{ date: "2030-02-01", charged: 30, new: 10 }] }
    }
    if (method.endsWith("linked_records")) return { folios: [], reservations: [] }
    if (method.endsWith("folio_windows_overview")) return { windows: [] }
    return []
  })
  const router = createMemoryRouter([{ path: "/billing/:name", element: <FolioView /> }], {
    initialEntries: ["/billing/A"],
  })
  const host = document.createElement("div")
  const root = createRoot(host)
  const pin = () => host.querySelector<HTMLInputElement>('input[placeholder="Your PIN"]')
  try {
    await act(async () => root.render(<RouterProvider router={router} />))
    expect(rpc).toHaveBeenCalledWith("kamra.api.correct_charged_nights", { reservation: "RES-A", dry_run: 1 })
    if (phase === "edited") {
      await act(async () => resolveA(previewA))
      const input = pin()!
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "1234")
        input.dispatchEvent(new Event("input", { bubbles: true }))
      })
      expect(input.value).toBe("1234")
    }
    await act(async () => router.navigate("/billing/B"))
    if (phase === "pending") await act(async () => resolveA(previewA))
    expect.soft(host.textContent).not.toContain("2030-01-01")
    expect.soft(pin()).toBeNull()
    await act(async () => resolveB(invoiceFor("B", false)))
    expect(pin()).toBeNull()
    await act(async () => router.navigate("/billing/C"))
    expect(host.textContent).toContain("2030-02-01")
    expect(pin()?.value).toBe("")
  } finally {
    await act(async () => root.unmount())
    router.dispose()
  }
})
