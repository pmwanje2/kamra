// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import AllowanceRequests from "../src/components/AllowanceRequests"
import FolioView from "../src/screens/FolioView"

const { rpc, auth } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn(), auth: { roles: [] as string[] } }
})
vi.mock("../src/lib/api", async original => ({
  ...await original<typeof import("../src/lib/api")>(), call: rpc, getCurrentProperty: () => "Hotel",
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => auth }))
vi.mock("../src/components/AllowanceRequests", () => ({
  default: vi.fn(({ onChanged }: { onChanged: () => void }) => <button data-testid="reload" onClick={onChanged}>Reload</button>),
}))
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

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

async function openFolioA(invoice: (name: string) => unknown, preview: () => unknown) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  auth.roles = ["Finance"]
  rpc.mockReset().mockImplementation(async (method, args) => {
    if (method === "kamra.api.folio_invoice") return invoice(args.folio)
    if (method === "kamra.api.correct_charged_nights") return preview()
    if (method.endsWith("linked_records")) return { folios: [], reservations: [] }
    if (method.endsWith("folio_windows_overview")) return { windows: [] }
    return []
  })
  const router = createMemoryRouter([{ path: "/billing/:name", element: <FolioView /> }], {
    initialEntries: ["/billing/A"],
  })
  const host = document.createElement("div")
  const root = createRoot(host)
  await act(async () => root.render(<RouterProvider router={router} />))
  return { host, router, close: async () => {
    await act(async () => root.unmount())
    router.dispose()
  } }
}

it("waits for the new invoice when returning to A before B loads", async () => {
  const b = deferred<ReturnType<typeof invoiceFor>>()
  const freshA = deferred<ReturnType<typeof invoiceFor>>()
  const invoice = vi.fn().mockReturnValueOnce(invoiceFor("A", true))
    .mockReturnValueOnce(b.promise).mockReturnValueOnce(freshA.promise)
  const preview = vi.fn(() => ({ nights: [{ date: "2030-01-01", charged: 20, new: 10 }] }))
  const { host, router, close } = await openFolioA(invoice, preview)
  try {
    expect(host.textContent).toContain("Correct charged nights")
    await act(async () => router.navigate("/billing/B"))
    await act(async () => router.navigate("/billing/A"))
    expect(invoice.mock.calls).toEqual([["A"], ["B"], ["A"]])
    expect.soft(preview).toHaveBeenCalledTimes(1)
    expect.soft(host.textContent).not.toContain("Correct charged nights")
    await act(async () => {
      b.resolve(invoiceFor("B", true))
      freshA.resolve(invoiceFor("A", false))
    })
    expect(preview).toHaveBeenCalledTimes(1)
    expect(host.textContent).not.toContain("Correct charged nights")
  } finally { await close() }
})

it.each(["failed", "pending"])("refreshes a %s preview after an unchanged invoice reload", async phase => {
  const old = deferred<{ nights: { date: string; charged: number; new: number }[] }>()
  const invoice = vi.fn(() => invoiceFor("A", true))
  const preview = vi.fn().mockResolvedValue({ nights: [{ date: "2030-02-02", charged: 20, new: 15 }] })
  if (phase === "failed") preview.mockRejectedValueOnce(new Error("Service unavailable"))
  else preview.mockReturnValueOnce(old.promise)
  const { host, close } = await openFolioA(invoice, preview)
  try {
    expect(preview).toHaveBeenCalledTimes(1)
    await act(async () => host.querySelector<HTMLButtonElement>('[data-testid="reload"]')!.click())
    expect(invoice).toHaveBeenCalledTimes(2)
    expect.soft(preview).toHaveBeenCalledTimes(2)
    await act(async () => old.resolve({ nights: [{ date: "2030-01-01", charged: 20, new: 10 }] }))
    expect.soft(host.textContent).not.toContain("2030-01-01")
    expect(host.textContent).toContain("2030-02-02")
  } finally { await close() }
})

it("ignores A's late allowance callback while loading and after accepting B", async () => {
  const b = deferred<ReturnType<typeof invoiceFor>>()
  const invoice = vi.fn((name: string) => name === "B" ? b.promise : invoiceFor(name, true))
  const preview = vi.fn(() => ({ nights: [{ date: "2030-02-02", charged: 20, new: 15 }] }))
  const { host, router, close } = await openFolioA(invoice, preview)
  try {
    const reloadA = vi.mocked(AllowanceRequests).mock.lastCall![0].onChanged!
    await act(async () => router.navigate("/billing/B"))
    await act(async () => reloadA())
    await act(async () => b.resolve(invoiceFor("B", true)))
    expect.soft(rpc).toHaveBeenCalledWith("kamra.api.correct_charged_nights", { reservation: "RES-B", dry_run: 1 })
    await act(async () => reloadA())
    expect.soft(invoice.mock.calls).toEqual([["A"], ["B"]])
    expect.soft(preview).toHaveBeenCalledTimes(2)
    expect(host.textContent).toContain("Correct charged nights")
  } finally { await close() }
})

it.each([false, true, undefined])("submits a correction with preview PIN requirement %s", async requiresPin => {
  const { host, close } = await openFolioA(name => invoiceFor(name, true), () => ({
    nights: [{ date: "2030-01-01", charged: 20, new: 10 }], requires_pin: requiresPin,
  }))
  async function enter(input: HTMLInputElement, value: string) {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value)
      input.dispatchEvent(new Event("input", { bubbles: true }))
    })
  }
  try {
    const button = Array.from(host.querySelectorAll("button")).find(el => el.textContent === "Correct")!
    const form = button.parentElement!
    expect(button.disabled).toBe(true)
    await enter(form.querySelector('input[placeholder="Reason (required)"]')!, "Tariff correction")
    const pin = form.querySelector<HTMLInputElement>('input[type="password"]')
    if (requiresPin === false) {
      expect(pin).toBeNull()
    } else {
      expect(button.disabled).toBe(true)
      await enter(pin!, "2468")
    }
    expect(button.disabled).toBe(false)
    await act(async () => button.click())
    const submissions = rpc.mock.calls.filter(([method, args]) =>
      method === "kamra.api.correct_charged_nights" && !args.dry_run)
    expect(submissions).toStrictEqual([["kamra.api.correct_charged_nights", {
      reservation: "RES-A", reason: "Tariff correction", ...(requiresPin === false ? {} : { pin: "2468" }),
    }]])
  } finally { await close() }
})
