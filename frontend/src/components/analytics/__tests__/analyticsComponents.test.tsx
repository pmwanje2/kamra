// @vitest-environment jsdom
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { BrowserRouter } from "react-router-dom"
import { beforeEach, afterEach, it, expect, vi } from "vitest"
import fixture from "../../../test/fixtures/periodPayload.v1.json"
import type { PeriodPayload } from "../../../types/analytics"
import { fmtAmount } from "../../../lib/money"
import {
  BasisBadge,
  DepartmentTable,
  KpiCard,
  OutletSalesTable,
  PeriodSelector,
  ReconciliationDrawer,
  RevenueBridge,
  TrendTable,
} from ".."

const period = fixture as PeriodPayload
let host: HTMLDivElement
let root: Root
function render(node: ReactNode) {
  act(() => root.render(<BrowserRouter>{node}</BrowserRouter>))
}
function click(button: Element) {
  act(() => (button as HTMLButtonElement).click())
}
beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  history.replaceState(null, "", "/?property=hotel")
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})
afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

it("labels the basis, status, states and drilldown of a KPI", () => {
  const onDrilldown = vi.fn()
  const props = {
    title: "Occupancy",
    value: "17.8%",
    basis: "16 of 90 sellable",
    status: period.status,
    onDrilldown,
  }
  render(<KpiCard {...props} />)
  expect(host.textContent).toContain(props.basis)
  expect(host.textContent).toContain("Open day")
  click(host.querySelector("button")!)
  expect(onDrilldown).toHaveBeenCalledOnce()
  for (const [status, label] of [
    ["closed", "Audited"],
    ["projected", "Projected"],
    ["unavailable", "Unavailable"],
  ] as const) {
    render(<BasisBadge status={status} />)
    expect(host.textContent).toContain(label)
    expect(host.querySelector('[aria-hidden="true"]')).toBeTruthy()
  }
})
it.each([
  ["loading", { loading: true }, "Loading…", "status"],
  ["empty", { empty: true }, "No data", "status"],
  ["null value", { value: null }, "No data", "status"],
  ["refused", { refused: "Access denied" }, "Access denied", "alert"],
  ["error", { error: "Offline" }, "Offline", "alert"],
] as const)("keeps the KPI context visible for %s", (_, state, message, role) => {
  render(<KpiCard title="Occupancy" value="17.8%" basis="16 of 90 sellable" status={period.status}
    onDrilldown={vi.fn()} {...state} />)
  expect(host.querySelector(`[role=${role}]`)?.textContent).toBe(message)
  expect(host.textContent).toContain("Occupancy")
  expect(host.textContent).toContain("16 of 90 sellable")
  expect(host.textContent).toContain("Open day")
  expect(host.textContent).not.toContain("17.8%")
  expect(host.querySelector("button")).toBeNull()
})

it("restores and navigates URL-backed period tabs", () => {
  history.replaceState(null, "", "/?property=hotel&period=mtd")
  render(<PeriodSelector allowRange />)
  const tabs = host.querySelectorAll<HTMLElement>("[role=tab]")
  expect(tabs[1].getAttribute("aria-selected")).toBe("true")
  act(() => tabs[1].dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })))
  expect(document.activeElement).toBe(tabs[2])
  expect(location.search).toContain("period=ytd")
  expect(location.search).toContain("property=hotel")
})
it("shows one currency header, reconciled values and comparable department columns", () => {
  render(<DepartmentTable periods={[period]} />)
  expect(host.querySelector("thead")?.textContent?.match(/UGX/g)).toHaveLength(1)
  const row = Array.from(host.querySelectorAll("tr")).find(
    (r) => r.querySelector("th")?.textContent === "Food & Beverage",
  )!
  expect(Array.from(row.querySelectorAll("td")).map((cell) => cell.textContent)).toEqual(
    [4001479, 720266, 4001479 + 720266].map((n) => fmtAmount(n, period.currency)),
  )
  expect(row.querySelector("td")?.className).toContain("tabular-nums")
  click(row.querySelector("button")!)
  expect(host.textContent).toContain("Main Grill")
  render(<DepartmentTable periods={[{ ...period, id: "day" }, period, { ...period, id: "ytd" }]} />)
  for (const label of ["Day", "MTD", "YTD"]) expect(host.querySelector("thead")?.textContent).toContain(label)
})
it("expands outlet categories, yields, deductions and unreconciled tenders", () => {
  render(
    <OutletSalesTable period={{ ...period, outlets: [{ ...period.outlets[0], covers: 0, tenders: [] }] }} />,
  )
  const button = host.querySelector("button")!
  click(button)
  expect(button.getAttribute("aria-expanded")).toBe("true")
  for (const label of [
    "Food",
    "Non-Alcoholic Beverage",
    "Alcohol",
    "Item Discounts",
    "Order Discounts",
    "Net per cover",
    "—",
    "Cash",
    "Room Charge",
    "Unreconciled Balance",
  ])
    expect(host.textContent).toContain(label)
  click(button)
  expect(host.textContent).not.toContain("Net per cover")
})
it.each([["B1", "B1"], ["", "—"]])("labels an unnamed outlet button with ID '%s'", (id, label) => {
  const outlet = { ...period.outlets[0], outlet: "", outlet_id: id }
  render(<OutletSalesTable period={{ ...period, outlets: [outlet] }} />)
  expect(host.querySelector("tbody button")?.textContent).toBe(label)
})

it.each([3, 0])("uses the supplied average check and reports net per cover for %i covers", (covers) => {
  const outlet = { ...period.outlets[0], average_check: 12345, covers }
  render(<OutletSalesTable period={{ ...period, outlets: [outlet] }} />)
  click(host.querySelector("button")!)
  const detail = (label: string) =>
    Array.from(host.querySelectorAll("dt")).find(term => term.textContent === label)?.nextElementSibling?.textContent
  expect(detail("Net per cover")).toBe(covers ? fmtAmount(outlet.net / covers, period.currency) : "—")
  expect(detail("Average check")).toBe(fmtAmount(outlet.average_check, period.currency))
})

it("shows the ordered earned revenue calculation", () => {
  render(<RevenueBridge period={period} />)
  expect(host.textContent).toMatch(
    /Billed in period.*Billed ahead for future nights.*Released from prior billing.*Earned revenue/s,
  )
  expect(host.textContent).toContain(fmtAmount(period.rooms.earned, period.currency))
})
it("shows the KPI value and source link in a mobile modal and closes on Escape", () => {
  Object.defineProperty(window, "innerWidth", { value: 320, configurable: true })
  const close = vi.fn()
  render(
    <ReconciliationDrawer
      title="RevPAR"
      value="60,073"
      steps={["Earned ÷ sellable"]}
      items={[{ label: "Folio 1", value: "60,073", href: "/billing/1" }]}
      onClose={close}
    />,
  )
  const dialog = host.querySelector("[role=dialog]")!
  expect(dialog.className).toContain("w-full")
  expect(dialog.getAttribute("aria-modal")).toBe("true")
  expect(dialog.querySelector("footer")?.textContent).toContain("60,073")
  expect(dialog.querySelector("a")?.getAttribute("href")).toContain("/billing/1")
  act(() =>
    document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })),
  )
  expect(close).toHaveBeenCalledOnce()
})
it("retains available trend rows alongside individual refusal reasons", () => {
  render(
    <TrendTable
      days={[
        { date: "2026-12-08", period: null, reason: "Outlet sales unavailable: offline" },
        { date: period.to_date, period },
      ]}
    />,
  )
  expect(host.textContent).toContain("Outlet sales unavailable: offline")
  expect(host.textContent).toContain(fmtAmount(period.rooms.earned, period.currency))
})

it("ties the drawer footer to the triggering card and restores keyboard focus", () => {
  const value = fmtAmount(period.rooms.revpar, period.currency)
  render(
    <KpiCard
      title="RevPAR"
      basis="90 sellable"
      value={value}
      status={period.status}
      reconciliation={{
        steps: ["Earned ÷ sellable"],
        items: [{ label: "Reservation A", value, href: "/reservations?q=A" }],
      }}
    />,
  )
  const trigger = host.querySelector("button")!
  trigger.focus()
  click(trigger)
  const dialog = host.querySelector("[role=dialog]")!
  expect(dialog.querySelector("footer strong")?.textContent).toBe(
    host.querySelector(".tabular-nums span")?.textContent,
  )
  const press = (key: string, shiftKey = false) =>
    act(() =>
      document.activeElement?.dispatchEvent(
        new KeyboardEvent("keydown", { key, shiftKey, bubbles: true, cancelable: true }),
      ),
    )
  expect(document.activeElement).toBe(dialog.querySelector("button"))
  press("Tab", true)
  expect(document.activeElement).toBe(dialog.querySelector("a"))
  press("Tab")
  expect(document.activeElement).toBe(dialog.querySelector("button"))
  press("Escape")
  expect(host.querySelector("[role=dialog]")).toBeNull()
  expect(document.activeElement).toBe(trigger)
})

it("shows partial warnings alongside figures and preserves the refusal reason", () => {
  render(<DepartmentTable periods={[{ ...period, warnings: ["Incomplete supply history"] }]} />)
  expect(host.querySelector("[role=status]")?.textContent).toContain("Incomplete supply history")
  expect(host.querySelector("tfoot")?.textContent).toContain(fmtAmount(period.total_revenue, period.currency))
  render(<OutletSalesTable refused="Property access required" />)
  expect(host.querySelector("[role=alert]")?.textContent).toBe("Property access required")
})
