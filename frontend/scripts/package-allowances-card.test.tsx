// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { beforeEach, afterEach, expect, it, vi } from "vitest"

const rpc = vi.hoisted(() => vi.fn())
vi.mock("../src/lib/api", () => ({ call: rpc, serverError: (e: Error) => e.message }))
vi.mock("../src/lib/i18n", () => ({ useT: () => ({ t: (s: string) => s }) }))

let host: HTMLDivElement, root: Root
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => { await act(() => root.unmount()); host.remove(); vi.unstubAllGlobals() })

async function render(roles = ["Revenue Manager"]) {
  const { default: Card } = await import("../src/components/PackageAllowancesCard")
  rpc.mockImplementation(async (method: string) => method.endsWith("summary") ? {
    rows: ["Open", "Consumed", "Settled", "Voided"].map((status, i) => ({
      name: String(i), element: "Breakfast", night_date: "2026-03-01", consumption_date: "2026-03-02",
      valid_until: "2026-03-03", allocated_amount: 10, consumed_amount: 0, remaining_amount: 10,
      status, source_refs: ["POS-22"],
    })), total_allocated: 40, total_consumed: 10, total_remaining: 20, total_breakage: 10,
    currency: "USD", source_documents: { "POS-22": "POS Order" }, ledger_tie: { in_sync: true, ledger_balance: 20, rows_remaining: 20, variance: 0 },
  } : { missing: [{ element: "Lunch", night_date: "2026-02-28", amount: 25 }],
    adjusted: [], orphan: [], requires_approval: true })
  await act(async () => root.render(<Card reservation="RES" roles={roles} />))
}

it("shows night rows, usable dates, consumption references, statuses, totals and ledger tie", async () => {
  await render(["Finance"])
  for (const label of ["Breakfast", "2026-03-01", "2026-03-02", "2026-03-03", "Open", "Used", "Expired",
    "Voided", "POS-22", "40", "Ledger in sync"]) expect(host.textContent).toContain(label)
  expect(host.querySelector("a")?.getAttribute("href")).toBe("/printview?doctype=POS+Order&name=POS-22")
  expect(host.textContent).not.toContain("Reconcile allowances")
})

it("previews the diff and requires a second approver for a past night", async () => {
  await render()
  await act(async () => host.querySelector("button")!.click())
  expect(host.querySelector('[role="dialog"]')?.textContent).toContain("Lunch")
  expect(host.querySelector('input[type="password"]')).toBeTruthy()
  expect([...host.querySelectorAll("button")].find(b => b.textContent === "Confirm")?.disabled).toBe(true)
})

it("labels remaining credit in both the table and totals", async () => {
  await render()
  for (const selector of ["th", "dt"])
    expect([...host.querySelectorAll(selector)].some(el => el.textContent === "Remaining balance")).toBe(true)
})

it("sends the confirmed digest and refreshes a stale preview before allowing another confirm", async () => {
  await render()
  const first = { missing: [{ element: "Breakfast", night_date: "2026-03-01", amount: 20 }],
    adjusted: [], orphan: [], requires_approval: false, preview_digest: "first" }
  rpc.mockResolvedValueOnce(first)
  await act(async () => host.querySelector("button")!.click())
  rpc.mockRejectedValueOnce(Object.assign(new Error("Preview changed"), { status: 409 }))
    .mockResolvedValueOnce({ ...first, preview_digest: "second", missing: [{ ...first.missing[0], amount: 30 }] })
  const confirm = () => [...host.querySelectorAll("button")].find(b => b.textContent === "Confirm")!.click()
  await act(async () => confirm())
  expect(rpc).toHaveBeenCalledWith("kamra.packages.reconcile_package_allowances",
    { reservation: "RES", mode: "apply", preview_digest: "first" })
  expect(host.querySelector("dialog")?.textContent).toContain("30")
  await act(async () => confirm())
  expect(rpc).toHaveBeenCalledWith("kamra.packages.reconcile_package_allowances",
    { reservation: "RES", mode: "apply", preview_digest: "second" })
})
