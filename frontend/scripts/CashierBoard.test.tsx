// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, expect, it, vi } from "vitest"
import CashierBoard from "../src/screens/CashierBoard"

const { rpc } = vi.hoisted(() => ({ rpc: vi.fn() }))
vi.mock("../src/lib/api", () => ({ call: rpc, getCurrentProperty: () => "Hotel" }))
vi.mock("../src/lib/resource", () => ({ serverError: (error: Error) => error.message }))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ roles: ["Finance"] }) }))
vi.mock("../src/lib/cashierAuth", () => ({ useCashierAuth: () => ({}) }))

const host = document.createElement("div")
let root: ReturnType<typeof createRoot>

async function renderBoard() {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  rpc.mockReset().mockImplementation(async (method: string) => {
    if (method === "kamra.printing.printers") throw new Error("Printer lookup failed")
    if (method === "kamra.cashier.tills_board") return {
      business_date: "2026-12-07", tills: [], pending_transfers: [], variance_review: [],
    }
    if (method === "kamra.cashier.terminals") return [{
      name: "TERM-1", terminal_name: "Reception", outlet: "Lobby", kind: "Front Desk",
    }]
    return []
  })
  root = createRoot(host)
  await act(async () => root.render(<MemoryRouter><CashierBoard /></MemoryRouter>))
}

afterEach(() => {
  act(() => root.unmount())
  delete window.kamra_erp_pos_url
  vi.unstubAllGlobals()
})

it("shows the URY board without local POS requests or printer controls", async () => {
  window.kamra_erp_pos_url = "/pos"
  await renderBoard()
  const methods = rpc.mock.calls.map(([method]) => method)
  expect(methods).not.toContain("kamra.printing.printers")
  expect(methods).not.toContain("kamra.pos.outlets")
  expect(host.textContent).toContain("Business date 2026-12-07")
  expect(host.textContent).toContain("Reception")
  expect(host.textContent).toContain("Lobby")
  expect(host.textContent).not.toContain("Printer lookup failed")
  await act(async () => Array.from(host.querySelectorAll("button")).find(b => b.textContent === "Edit")!.click())
  expect(host.textContent).not.toContain("Bill printer")
  expect(host.querySelector('a[href="/printers"]')).toBeNull()
})

it("shows the business date and an inline notice when the local printer lookup fails", async () => {
  await renderBoard()
  expect(host.textContent).toContain("Business date 2026-12-07")
  expect(host.querySelector('[role="status"]')?.textContent).toContain("Printer lookup failed")
})
