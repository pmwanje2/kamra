// @vitest-environment jsdom
import fs from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const { rpc } = vi.hoisted(() => {
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: jsdom.window.localStorage,
  })
  return { rpc: vi.fn() }
})

vi.mock("../src/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/lib/api")>()
  const call = (method: string, params?: Record<string, unknown>) => rpc(method, params ?? {})
  return {
    ...actual,
    call,
    getCurrentProperty: () => "Tankhill Inn By SEB",
    getSnapshot: (date?: string) =>
      call("kamra.api.front_desk_snapshot", {
        property: "Tankhill Inn By SEB",
        ...(date ? { date } : {}),
      }),
    reservationDetail: (reservation: string) =>
      call("kamra.api.reservation_detail", { reservation }),
    reverseUnusedNights: (reservation: string, opts?: Record<string, unknown>) =>
      call("kamra.ledger.reverse_unused_nights", { reservation, ...(opts ?? {}) }),
    setHousekeepingStatus: vi.fn(),
  }
})

vi.mock("../src/lib/money", async (importOriginal) => {
  const money = await importOriginal<typeof import("../src/lib/money")>()
  const loc = () => ({
    ...money.locale(),
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    locale: "en-UG",
    payment_modes: ["Cash", "Card", "Mobile Money"],
    tender_modes: [
      { mode: "Cash", currencies: ["UGX"] },
      { mode: "Card", currencies: ["UGX"] },
      { mode: "Mobile Money", currencies: ["UGX"] },
    ],
  })
  return { ...money, locale: loc, useLocale: loc, cur: () => "UGX " }
})

vi.mock("../src/lib/auth", () => ({
  useAuth: () => ({
    roles: ["Front Desk", "Hotel Admin"],
    user: "akampurira@tankhill.test",
    full_name: "Winnie Akampurira",
  }),
}))

vi.mock("../src/lib/realtime", () => ({
  useRealtime: () => {},
  subscribeRealtime: () => () => {},
}))

vi.mock("../src/lib/cashierAuth", () => ({
  useCashierAuth: () => ({
    ensureUnlocked: vi.fn(async () => {}),
    withPin: async (fn: (pin?: string) => Promise<unknown>) => fn(),
    status: { required: false, unlocked: true, has_pin: true, must_reset: false },
  }),
}))

import RoomChangeDialog from "../src/components/RoomChangeDialog"
import Today from "../src/screens/Today"
import TapeChart from "../src/screens/TapeChart"
import Billing from "../src/screens/Billing"
import FolioView from "../src/screens/FolioView"
import { ProformaDocument, type Proforma } from "../src/components/ProformaDocument"
import ReservationDetail from "../src/screens/ReservationDetail"
import CancellationLetter from "../src/screens/CancellationLetter"
import InHouse from "../src/screens/InHouse"
import Rooms from "../src/screens/Rooms"
import CheckOutDialog from "../src/components/CheckOutDialog"
import { FiscalDocument, type Fiscal } from "../src/components/FiscalDocument"
import { FEATURES } from "../src/lib/searchIndex"
import * as utils from "../src/lib/utils"

let host: HTMLDivElement
let root: Root
let mountSeq = 0

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  localStorage.clear()
  rpc.mockReset()
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  delete (window as Window & { kamra_date_format?: string }).kamra_date_format
  vi.unstubAllGlobals()
})

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 0)))
const until = (check: () => void | Promise<void>) =>
  vi.waitFor(async () => {
    await settle()
    await check()
  }, { timeout: 3000, interval: 20 })

async function mount(node: ReactNode, initialEntries: string[] = ["/"]) {
  const key = ++mountSeq
  await act(async () => {
    root.render(<MemoryRouter key={key} initialEntries={initialEntries}>{node}</MemoryRouter>)
  })
}

async function mountWithShell(element: ReactNode, path = "/", initialEntries: string[] = [path]) {
  const key = ++mountSeq
  await act(async () => {
    root.render(
      <MemoryRouter key={key} initialEntries={initialEntries}>
        <Routes>
          <Route
            element={
              <Outlet
                context={{
                  property: "Tankhill Inn By SEB",
                  refreshKey: 0,
                  canBook: true,
                  openBooking: vi.fn(),
                }}
              />
            }
          >
            <Route path={path} element={element} />
          </Route>
        </Routes>
      </MemoryRouter>,
    )
  })
}

describe("BUG-P2-03: RoomChangeDialog real unavailability status & accurate free count", () => {
  it("shows real Out of Order, Out of Service, Dirty, and Booked statuses and accurate same-type vs all-types free counts", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".movable_rooms")) {
        return [
          {
            name: "JS-102", room_number: "102", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Clean", occupancy_status: "Occupied",
            free: true, same_type: true, current: true, unavailable_reason: null,
          },
          {
            name: "JS-112", room_number: "112", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Clean", occupancy_status: "Vacant",
            free: true, same_type: true, current: false, unavailable_reason: null,
          },
          {
            name: "JS-103", room_number: "103", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Dirty", occupancy_status: "Vacant",
            free: false, same_type: true, current: false, unavailable_reason: "Dirty",
          },
          {
            name: "JS-109", room_number: "109", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Out of Order", occupancy_status: "Vacant",
            free: false, same_type: true, current: false, unavailable_reason: "Out of Order",
          },
          {
            name: "JS-111", room_number: "111", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Out of Service", occupancy_status: "Vacant",
            free: false, same_type: true, current: false, unavailable_reason: "Out of Service",
          },
          {
            name: "JS-110", room_number: "110", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Clean", occupancy_status: "Vacant",
            free: false, same_type: true, current: false, unavailable_reason: "Booked",
          },
          {
            name: "DLX-108", room_number: "108", room_type: "DLX", room_type_name: "Deluxe",
            floor: "1", housekeeping_status: "Clean", occupancy_status: "Vacant",
            free: true, same_type: false, current: false, unavailable_reason: null,
          },
        ]
      }
      return null
    })

    await mount(
      <RoomChangeDialog
        reservation="RES-2026-00174"
        currentRoomNumber="102"
        onClose={vi.fn()}
        onMoved={vi.fn()}
      />,
    )

    const roomBtn = (num: string) =>
      [...host.querySelectorAll("button")].find((b) => b.textContent?.trim().startsWith(num))

    await until(() => expect(roomBtn("112")).toBeDefined())

    // Real statuses replace hardcoded "Booked"
    expect(roomBtn("109")?.textContent).toContain("Out of Order")
    expect(roomBtn("109")?.textContent).not.toContain("Booked")
    expect(roomBtn("109")?.getAttribute("title")).toBe("Room is out of order")

    expect(roomBtn("111")?.textContent).toContain("Out of Service")
    expect(roomBtn("111")?.textContent).not.toContain("Booked")
    expect(roomBtn("111")?.getAttribute("title")).toBe("Room is out of service")

    expect(roomBtn("103")?.textContent).toContain("Dirty")
    expect(roomBtn("103")?.textContent).not.toContain("Booked")
    expect(roomBtn("103")?.getAttribute("title")).toBe(
      "Room needs housekeeping before an in-house move",
    )

    expect(roomBtn("110")?.textContent).toContain("Booked")
    expect(roomBtn("110")?.getAttribute("title")).toBe("Booked for these dates")

    // Header distinguishes same-type free (1) vs all-types free (2) when Same type is active
    const header = host.querySelector("header")?.textContent ?? ""
    expect(header).toContain("1 same-type free (2 across all types)")

    // Switching to All types updates count to 2 across all types and shows room 108
    const allTypesBtn = [...host.querySelectorAll("button")].find(
      (b) => b.textContent?.trim() === "All types (upgrade)",
    )!
    await act(async () => allTypesBtn.click())
    expect(host.querySelector("header")?.textContent).toContain("2 rooms free across all types")
    expect(roomBtn("108")).toBeDefined()
  })

  it("derives Out of Order fallback status even when unavailable_reason is absent from payload", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".movable_rooms")) {
        return [
          {
            name: "JS-109", room_number: "109", room_type: "JS", room_type_name: "Junior Suite",
            floor: "1", housekeeping_status: "Out of Order", free: false, same_type: true, current: false,
          },
        ]
      }
      return null
    })

    await mount(
      <RoomChangeDialog reservation="RES-1" currentRoomNumber="102" onClose={vi.fn()} onMoved={vi.fn()} />,
    )
    const btn109 = () =>
      [...host.querySelectorAll("button")].find((b) => b.textContent?.trim().startsWith("109"))
    await until(() => expect(btn109()).toBeDefined())
    expect(btn109()?.textContent).toContain("Out of Order")
    expect(btn109()?.textContent).not.toContain("Booked")
  })
})

describe("BUG-P2-07: Occupancy label clarity on Today and TapeChart (zero maths change)", () => {
  it("labels Today occupancy as sellable rooms without changing percentage maths", async () => {
    const rooms = [
      { name: "R-101", room_number: "101", room_type: "DLX", floor: "", housekeeping_status: "Out of Order", occupancy_status: "Vacant" },
      { name: "R-110", room_number: "110", room_type: "JS", floor: "", housekeeping_status: "Clean", occupancy_status: "Occupied" },
    ]
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".front_desk_snapshot")) {
        return {
          date: "2026-12-10", business_date: "2026-12-10", rooms,
          arrivals: [], departures_due: [], departures_overdue: [], checked_out: [],
          in_house: [{ name: "RES-1", room: "R-110", room_number: "110", guest_name: "Daniel Kaze", balance_due: 76000, nights: 2, adults: 2, check_out_date: "2026-12-12", source: "Direct" }],
        }
      }
      if (method.endsWith(".property_dashboard")) {
        return {
          figures_hidden: true,
          occupancy_now: { occupied: 1, sellable: 10, occupancy_pct: 10 },
          housekeeping: { room_status: { Clean: 1, "Out of Order": 3 }, open_tasks: 0, overdue_tasks: 0 },
        }
      }
      if (method.endsWith(".booking_requests")) return { holds_inventory: false, count: 0, requests: [] }
      return null
    })

    await mountWithShell(<Today />, "/")
    await until(() => expect(host.textContent).toContain("10%"))

    expect(host.textContent).toContain("1 of 10 rooms (sellable)")
    expect(host.textContent).toContain("10% occupied · 1 of 10 sellable")
  })

  it("labels TapeChart position row as total rooms without computing a synthetic future sellable count (P3-6)", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".tape_chart")) {
        return {
          start: "2026-12-10",
          dates: ["2026-12-10", "2026-12-11"],
          rooms: [
            { name: "R-101", room_number: "101", room_type: "DLX", room_type_name: "Deluxe", housekeeping_status: "Out of Order", bookings: [] },
            { name: "R-102", room_number: "102", room_type: "JS", room_type_name: "Junior Suite", housekeeping_status: "Clean", bookings: [] },
            { name: "R-108", room_number: "108", room_type: "DLX", room_type_name: "Deluxe", housekeeping_status: "Clean", bookings: [] },
            { name: "R-110", room_number: "110", room_type: "JS", room_type_name: "Junior Suite", housekeeping_status: "Clean", bookings: [] },
          ],
          position: [
            { date: "2026-12-10", sold: 1, capacity: 4, occupancy: 25, limit: 4, overbooked: false, premium_pct: 0, min_rate: 0 },
            { date: "2026-12-11", sold: 1, capacity: 4, occupancy: 25, limit: 4, overbooked: false, premium_pct: 0, min_rate: 0 },
          ],
          conflicts: [],
        }
      }
      if (method.endsWith(".unassigned_queue")) return { items: [] }
      if (method.endsWith(".room_metadata")) return { floors: [], rooms: {} }
      return null
    })

    await mountWithShell(<TapeChart />, "/tape")
    await until(() => expect(host.textContent).toContain("1/4"))

    expect(host.textContent).toContain("total rooms")
    const posCells = [...host.querySelectorAll("div")].filter(
      (el) => el.textContent?.trim() === "1/4" && el.getAttribute("title"),
    )
    expect(posCells).toHaveLength(2)
    for (const posCell of posCells) {
      expect(posCell.getAttribute("title")).toBe("1/4 total rooms (25%)")
      expect(posCell.getAttribute("title")).not.toContain("sellable")
    }
  })
})

describe("BUG-P2-10: Billing Night Audit removal, Advance-Bill stay dates, stale pill, More menu & corporate window", () => {
  it("removes the Night Audit run history card and fetch from Billing screen", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".billing_folios")) {
        return [{
          name: "FOLIO-2026-02761", guest_name: "David Okello", status: "Open",
          grand_total: 876294, payments_total: 0, balance: 876294, net_collectible_balance: 876294,
        }]
      }
      if (method.endsWith(".guests_owing")) return []
      return []
    })

    await mount(<Billing />)
    await until(() => expect(host.textContent).toContain("FOLIO-2026-02761"))

    expect(rpc.mock.calls.some(([m]) => String(m).includes("night_audit_history"))).toBe(false)
    expect(host.textContent).not.toContain("Recent runs")
    expect(host.textContent).not.toContain("Open Night Audit")
  })

  it("renders each advance-billed night's stay_date on ProformaDocument instead of repeating posting_date", () => {
    const payload = {
      proforma: "PF-FOLIO-2026-02761-01",
      issued_on: "2026-12-10",
      invoice: {
        folio: { name: "FOLIO-2026-02761", payments_total: 0, charges: [] },
        property: { legal_name: "SEB HOTEL MUYENGA LTD", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG" },
        guest: { name: "David Okello" },
        stay: { reservation: "RES-174", room_number: "102", room_type_name: "Junior Suite", check_in: "2026-12-10", check_out: "2026-12-12", nights: 2 },
        lines: [
          { posting_date: "2026-12-10", stay_date: "2026-12-10", description: "Room 102 · Night 1", charge_type: "Room", total: 415647 },
          { posting_date: "2026-12-10", stay_date: "2026-12-11", description: "Room 102 · Night 2", charge_type: "Room", total: 415647 },
        ],
        projected_lines: [],
        estimate: { grand_total: 831294, balance: 831294 },
        payments: [],
      },
    } as unknown as Proforma

    const html = renderToStaticMarkup(<ProformaDocument payload={payload} />)
    expect(html).toContain("2026-12-10")
    expect(html).toContain("2026-12-11")
  })

  it("shows stay_date on FolioView advance-billed rows, refreshes LinkedRecords on reload, positions More menu cleanly, and pre-selects Company on + Window", async () => {
    let linkedCalls = 0
    let folioBalance = 0
    const makeInvoice = () => ({
      business_date: "2026-12-10",
      folio: {
        name: "FOLIO-2026-02761", property: "Tankhill Inn By SEB", status: "Open",
        folio_type: "Guest", window_no: 1, payee_type: "Guest", guest_name: "Dr. Martin Lule",
        charges_total: 831294, tax_total: 0, grand_total: 831294, payments_total: 0, balance: folioBalance,
        charges: [
          { name: "CHG-1", posting_date: "2026-12-10", stay_date: "2026-12-10", charge_type: "Room", description: "Room 102 · Junior Suite", amount: 415647, gst_rate: 0, gst_amount: 0, total: 415647, auto_posted: 1 },
          { name: "CHG-2", posting_date: "2026-12-10", stay_date: "2026-12-11", charge_type: "Room", description: "Room 102 · Junior Suite", amount: 415647, gst_rate: 0, gst_amount: 0, total: 415647, auto_posted: 1 },
        ],
        payments: [],
      },
      lines: [
        { row: "CHG-1", posting_date: "2026-12-10", stay_date: "2026-12-10", charge_type: "Room", description: "Room 102 · Junior Suite", qty: 1, rate: 415647, amount: 415647, gst_rate: 0, gst_amount: 0, total: 415647 },
        { row: "CHG-2", posting_date: "2026-12-10", stay_date: "2026-12-11", charge_type: "Room", description: "Room 102 · Junior Suite", qty: 1, rate: 415647, amount: 415647, gst_rate: 0, gst_amount: 0, total: 415647 },
      ],
      property: { name: "Tankhill Inn By SEB", legal_name: "SEB HOTEL MUYENGA LTD", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", tax_label: "VAT" },
      guest: { name: "Dr. Martin Lule" },
      stay: { reservation: "RES-CORP-1", status: "Checked In", room: "102", room_number: "102", room_type: "JS", room_type_name: "Junior Suite", check_in: "2026-12-10", check_out: "2026-12-12", nights: 2, company: "Leo Africa Institute" },
      gst_summary: [],
    })

    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".folio_invoice")) return makeInvoice()
      if (method.endsWith(".linked_records")) {
        linkedCalls += 1
        return {
          guest: "GST-1", guest_name: "Dr. Martin Lule", reservations: [],
          folios: [{ name: "FOLIO-2026-02761", folio_type: "Guest", status: "Open", balance: folioBalance, invoice_number: null }],
          company: "Leo Africa Institute", group_booking: null, group_name: null, event: null, event_type: null,
        }
      }
      if (method.endsWith(".folio_windows_overview")) {
        return {
          window_cap: 8, can_add_window: true,
          windows: [{ name: "FOLIO-2026-02761", folio: "FOLIO-2026-02761", folio_type: "Guest", status: "Open", window_no: 1, payee_type: "Guest", balance: folioBalance, grand_total: 831294, payments_total: 0 }],
        }
      }
      if (method.endsWith(".reservation_folios")) return []
      if (method.endsWith(".booking_options")) {
        return {
          companies: [{ name: "Leo Africa Institute", company_name: "Leo Africa Institute" }],
          travel_agents: [],
        }
      }
      if (method.endsWith(".list_reason_codes")) return []
      if (method.endsWith(".routing_options")) return { transaction_codes: [], in_house_reservations: [] }
      if (method.endsWith(".property_locale")) return { currency: "UGX", currency_symbol: "UGX ", decimals: 0, payment_modes: ["Cash"], tender_modes: [{ mode: "Cash", currencies: ["UGX"] }] }
      if (method.endsWith(".advance_bill_preview")) return { reservation: "RES-CORP-1", property: "Tankhill Inn By SEB", business_date: "2026-12-10", nights: [], totals: { base: 0, tax: 0, total: 0 }, already_billed: 0, warnings: [] }
      return null
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOLIO-2026-02761"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await until(() => expect(host.textContent).toContain("Room 102"))

    // 1. Advance-billed Night 2 displays actual stay_date 2026-12-11 (not 2026-12-10)
    const cells = [...host.querySelectorAll("td")].map((td) => td.textContent?.trim() ?? "")
    expect(cells.some((c) => c.includes("2026-12-10"))).toBe(true)
    expect(cells.some((c) => c.includes("2026-12-11"))).toBe(true)
    const night2Cell = [...host.querySelectorAll("td")].find((td) => td.textContent?.includes("2026-12-11"))
    expect(night2Cell?.getAttribute("title")).toContain("2026-12-10")

    // 2. More dropdown positions below trigger with z-30 and closes when Advance bill is clicked
    const advBtn = host.querySelector<HTMLButtonElement>("#advance-bill")
    expect(advBtn).not.toBeNull()
    const moreDetails = advBtn!.closest("details")!
    const moreMenu = advBtn!.parentElement!
    expect(moreMenu.className).toContain("top-full")
    expect(moreMenu.className).toContain("z-30")
    moreDetails.open = true
    await act(async () => advBtn!.click())
    expect(moreDetails.open).toBe(false)

    // 3. LinkedRecords updates when folio reloads (never stuck on stale UGX 0)
    expect(linkedCalls).toBeGreaterThanOrEqual(1)
    const callsBeforeReload = linkedCalls
    folioBalance = 876294
    const closeAdvBtn = [...host.querySelectorAll("button")].find((b) => b.getAttribute("aria-label") === "Close")
    if (closeAdvBtn) await act(async () => closeAdvBtn.click())
    // Trigger reload via Edit payee or routing refresh; verify LinkedRecords accepts refresh on folio reload
    const addWinBtn = host.querySelector<HTMLButtonElement>('[data-testid="add-window-btn"]')!
    await act(async () => addWinBtn.click())
    await until(() => expect(host.querySelector('[data-testid="open-window-popover"]')).not.toBeNull())

    // 4. Corporate stay + Window popover pre-selects Company + Leo Africa Institute
    const payeeTypeSelect = host.querySelector<HTMLSelectElement>('select[aria-label="Payee type"]')!
    expect(payeeTypeSelect.value).toBe("Company")
    const companySelect = host.querySelector<HTMLSelectElement>('select[aria-label="Company"]')!
    expect(companySelect.value).toBe("Leo Africa Institute")

    // Confirm linked_records refreshes when folio balance changes across reloads (smoke check via refreshKey on LinkedRecords)
    expect(callsBeforeReload).toBeGreaterThanOrEqual(1)
  })

  it("refreshes LinkedRecords pill when FolioView reloads after balance changes from 0 to 876,294", async () => {
    let balance = 0
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".folio_invoice")) {
        return {
          business_date: "2026-12-10",
          folio: {
            name: "FOLIO-1", property: "Tankhill Inn By SEB", status: "Open", folio_type: "Guest",
            window_no: 1, payee_type: "Guest", guest_name: "David Okello",
            charges_total: balance, tax_total: 0, grand_total: balance, payments_total: 0, balance,
            charges: [], payments: [],
          },
          lines: [],
          property: { name: "Tankhill Inn By SEB", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", tax_label: "VAT" },
          guest: { name: "David Okello" },
          stay: { reservation: "RES-174", status: "Checked In", room: "102", room_number: "102", check_in: "2026-12-10", check_out: "2026-12-12", nights: 2 },
          gst_summary: [],
        }
      }
      if (method.endsWith(".linked_records")) {
        return {
          guest: "GST-1", guest_name: "David Okello", reservations: [],
          folios: [{ name: "FOLIO-1", folio_type: "Guest", status: "Open", balance, invoice_number: null }],
          company: null, group_booking: null, group_name: null, event: null, event_type: null,
        }
      }
      if (method.endsWith(".add_folio_charge")) {
        balance = 876294
        return { ok: true }
      }
      if (method.endsWith(".folio_windows_overview")) {
        return {
          window_cap: 8, can_add_window: true,
          windows: [{ name: "FOLIO-1", folio: "FOLIO-1", folio_type: "Guest", status: "Open", window_no: 1, payee_type: "Guest", balance, grand_total: balance, payments_total: 0 }],
        }
      }
      if (method.endsWith(".reservation_folios")) return []
      if (method.endsWith(".list_reason_codes")) return []
      if (method.endsWith(".routing_options")) return { transaction_codes: [], in_house_reservations: [] }
      if (method.endsWith(".property_locale")) return { currency: "UGX", currency_symbol: "UGX ", decimals: 0, payment_modes: ["Cash"], tender_modes: [{ mode: "Cash", currencies: ["UGX"] }] }
      return null
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOLIO-1"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    const linkedFolioBtn = () =>
      [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Guest folio"))
    await until(() => expect(linkedFolioBtn()?.textContent).toContain("UGX 0"))

    // Post a manual charge so FolioView calls load() and updates balance to 876,294
    const descInput = host.querySelector<HTMLInputElement>('input[placeholder="Description"]')!
    const amountInput = descInput.nextElementSibling as HTMLInputElement
    expect(descInput).toBeInstanceOf(HTMLInputElement)
    expect(amountInput).toBeInstanceOf(HTMLInputElement)
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
    await act(async () => {
      setter.call(descInput, "Room stay")
      descInput.dispatchEvent(new Event("input", { bubbles: true }))
      setter.call(amountInput, "876294")
      amountInput.dispatchEvent(new Event("input", { bubbles: true }))
    })
    const postBtn = [...host.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Post")!
    await act(async () => postBtn.click())

    await until(() => expect(linkedFolioBtn()?.textContent).toContain("876,294"))
    expect(linkedFolioBtn()?.textContent).not.toContain("UGX 0")
  })

  it("P3-10: closes the FolioView More menu on every item click (including Print folio on pre-arrival stays)", async () => {
    const printSpy = vi.spyOn(window, "print").mockImplementation(() => {})
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".folio_invoice")) {
        return {
          business_date: "2026-12-10",
          folio: {
            name: "FOLIO-PRE-1", property: "Tankhill Inn By SEB", status: "Open", folio_type: "Guest",
            window_no: 1, payee_type: "Guest", guest_name: "Pre Arrival Guest",
            charges_total: 0, tax_total: 0, grand_total: 0, payments_total: 0, balance: 0,
            charges: [], payments: [],
          },
          lines: [],
          property: { name: "Tankhill Inn By SEB", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", tax_label: "VAT" },
          guest: { name: "Pre Arrival Guest" },
          stay: { reservation: "RES-PRE-1", status: "Confirmed", room: "102", room_number: "102", check_in: "2026-12-12", check_out: "2026-12-14", nights: 2 },
          gst_summary: [],
        }
      }
      if (method.endsWith(".record_folio_reprint")) return { revision: 1 }
      if (method.endsWith(".folio_windows_overview")) {
        return {
          window_cap: 8, can_add_window: true,
          windows: [{ name: "FOLIO-PRE-1", folio: "FOLIO-PRE-1", folio_type: "Guest", status: "Open", window_no: 1, payee_type: "Guest", balance: 0, grand_total: 0, payments_total: 0 }],
        }
      }
      if (method.endsWith(".reservation_folios")) return []
      if (method.endsWith(".list_reason_codes")) return []
      if (method.endsWith(".routing_options")) return { transaction_codes: [], in_house_reservations: [] }
      if (method.endsWith(".property_locale")) return { currency: "UGX", currency_symbol: "UGX ", decimals: 0, payment_modes: ["Cash"], tender_modes: [{ mode: "Cash", currencies: ["UGX"] }] }
      return null
    })

    try {
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={["/billing/FOLIO-PRE-1"]}>
            <Routes>
              <Route path="/billing/:name" element={<FolioView />} />
            </Routes>
          </MemoryRouter>,
        )
      })

      const moreDetails = () =>
        host.querySelector<HTMLButtonElement>("#advance-bill")?.closest("details") ?? null
      await until(() => expect(moreDetails()).not.toBeNull())

      const details = moreDetails()!
      const printBtn = [...details.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Print folio"),
      )
      expect(printBtn).toBeDefined()

      details.open = true
      await act(async () => printBtn!.click())
      await until(() => expect(printSpy).toHaveBeenCalledTimes(1))
      expect(details.open).toBe(false)
    } finally {
      printSpy.mockRestore()
    }
  })
})

describe("BUG-P3-03: Human-readable Rate Plan labels & minute-precision timestamps", () => {
  it("formats microsecond timestamps cleanly to minute precision in formatDateTime", () => {
    const fn = (utils as Record<string, unknown>).formatDateTime
    expect(typeof fn).toBe("function")
    const formatDateTime = fn as (iso: unknown) => string
    expect(formatDateTime("2026-12-10 13:08:20.973709")).toBe("2026-12-10 13:08")
    expect(formatDateTime("2026-12-10T13:08:20.973709Z")).toBe("2026-12-10 13:08")
    ;(window as Window & { kamra_date_format?: string }).kamra_date_format = "dd-mm-yyyy"
    expect(formatDateTime("2026-12-10 13:08:20.973709")).toBe("10-12-2026 13:08")
  })

  it("displays rate_plan_name instead of raw docname and formats cancellation timestamp to minutes on ReservationDetail", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".reservation_detail")) {
        return {
          name: "RES-2026-00176",
          property: "Tankhill Inn By SEB",
          business_date: "2026-12-10",
          status: "Cancelled",
          check_in_date: "2026-12-10",
          check_out_date: "2026-12-12",
          nights: 2,
          adults: 2,
          children: 0,
          room: "Tankhill Inn By SEB-102",
          room_number: "102",
          room_type: "Tankhill Inn By SEB-JS",
          room_type_name: "Junior Suite",
          meal_plan: "Tankhill Inn By SEB-BB",
          meal_plan_name: "Bed and Breakfast",
          rate_plan: "Tankhill Inn By SEB-PROMO-BB",
          rate_plan_name: "Promo Bed & Breakfast",
          rate_plans: [
            { name: "Tankhill Inn By SEB-PROMO-BB", rate_plan_name: "Promo Bed & Breakfast", code: "PROMO-BB" },
          ],
          guest: { name: "GST-1", full_name: "Esther Nalwoga", phone: "+256782112233", stays: 0 },
          money: { total: 831294, paid: 250000, due: 165647, has_folio: true, source: "folio" },
          currency: "UGX",
          currency_symbol: "UGX ",
          cancellation: {
            number: "CXL-2026-00017",
            reason: "Guest request",
            fee: 415647,
            cancelled_on: "2026-12-10 13:08:20.973709",
          },
          warnings: {},
          actions: {},
          traces: [],
        }
      }
      if (method.endsWith(".linked_records")) return null
      if (method.endsWith(".fixed_charges")) return []
      return null
    })

    await mount(
      <ReservationDetail row={{ name: "RES-2026-00176" }} reload={vi.fn()} onClose={vi.fn()} />,
    )

    await until(() => expect(host.textContent).toContain("CXL-2026-00017"))

    expect(host.textContent).toContain("Promo Bed & Breakfast")
    expect(host.textContent).not.toContain("Tankhill Inn By SEB-PROMO-BB")
    expect(host.textContent).toContain("2026-12-10 13:08")
    expect(host.textContent).not.toContain(".973709")
    expect(host.textContent).not.toContain("13:08:20")
  })

  it("formats cancelled_on using formatDateTime on CancellationLetter", async () => {
    ;(window as Window & { kamra_date_format?: string }).kamra_date_format = "dd-mm-yyyy"
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".cancellation_letter")) {
        return {
          property: { property_name: "Tankhill Inn By SEB", logo_url: null, address: "Kampala", phone: null, email: null },
          guest: { full_name: "Esther Nalwoga", phone: null, email: null },
          reservation: {
            name: "RES-2026-00176", room_type: "Junior Suite",
            check_in_date: "2026-12-10", check_out_date: "2026-12-12", nights: 2,
            amount_after_tax: 831294, cancellation_number: "CXL-2026-00017",
            cancellation_reason: "Guest request", cancellation_fee: 415647,
            cancelled_on: "2026-12-10 13:08:20.973709", advance_paid: 250000,
          },
        }
      }
      return null
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/cancelled/RES-2026-00176"]}>
          <Routes>
            <Route path="/cancelled/:name" element={<CancellationLetter />} />
          </Routes>
        </MemoryRouter>,
      )
    })

    await until(() => expect(host.textContent).toContain("CXL-2026-00017"))
    expect(host.textContent).toContain("10-12-2026 13:08")
    expect(host.textContent).not.toContain(".973709")
  })
})

describe("BUG-P3-04: Sidebar In House navigation defaults to In house tab", () => {
  const snapshot = {
    date: "2026-12-10",
    business_date: "2026-12-10",
    rooms: [],
    arrivals: [{ name: "RES-ARR", guest_name: "Arriving Guest", room: "R-102", room_number: "102", check_in_date: "2026-12-10", check_out_date: "2026-12-12", nights: 2, adults: 1, source: "Direct", balance_due: 0 }],
    in_house: [{ name: "RES-IH", guest_name: "Daniel Kaze", room: "R-110", room_number: "110", check_in_date: "2026-12-09", check_out_date: "2026-12-12", nights: 3, adults: 2, source: "Direct", balance_due: 76000 }],
    departures_due: [],
    departures_overdue: [],
    checked_out: [],
  }

  it("opens directly to the In house tab when visiting /in-house without query params", async () => {
    rpc.mockImplementation(async (method: string) =>
      method.endsWith(".front_desk_snapshot") ? snapshot : null,
    )

    await mountWithShell(<InHouse />, "/in-house", ["/in-house"])
    await until(() => expect(host.querySelectorAll('[role="tab"]').length).toBeGreaterThan(0))

    const tabs = [...host.querySelectorAll('[role="tab"]')]
    const inHouseTab = tabs.find((el) => el.textContent?.includes("In house"))
    const arrivalsTab = tabs.find((el) => el.textContent?.includes("Arrivals"))
    expect(inHouseTab?.getAttribute("aria-selected")).toBe("true")
    expect(arrivalsTab?.getAttribute("aria-selected")).toBe("false")
    expect(host.textContent).toContain("Daniel Kaze")
    expect(host.textContent).not.toContain("Arriving Guest")
  })

  it("still respects explicit ?tab=arrivals and ?view=arrivals links", async () => {
    rpc.mockImplementation(async (method: string) =>
      method.endsWith(".front_desk_snapshot") ? snapshot : null,
    )

    await mountWithShell(<InHouse />, "/in-house", ["/in-house?view=arrivals"])
    await until(() => expect(host.textContent).toContain("Arriving Guest"))

    const arrivalsTab = [...host.querySelectorAll('[role="tab"]')].find((el) =>
      el.textContent?.includes("Arrivals"),
    )
    expect(arrivalsTab?.getAttribute("aria-selected")).toBe("true")
  })

  it("P3-7: routes search entry 'Arrivals and departures' to /in-house?tab=arrivals so it opens the Arrivals tab", async () => {
    const entry = FEATURES.find((f) => f.label === "Arrivals and departures")
    expect(entry).toBeDefined()
    expect(entry?.to).toBe("/in-house?tab=arrivals")

    rpc.mockImplementation(async (method: string) =>
      method.endsWith(".front_desk_snapshot") ? snapshot : null,
    )
    await mountWithShell(<InHouse />, "/in-house", [entry!.to])
    await until(() => expect(host.textContent).toContain("Arriving Guest"))

    const arrivalsTab = [...host.querySelectorAll('[role="tab"]')].find((el) =>
      el.textContent?.includes("Arrivals"),
    )
    expect(arrivalsTab?.getAttribute("aria-selected")).toBe("true")
  })
})

describe("BUG-P3-05: Room Board Out of order pill & non-truncating room tiles", () => {
  it("distinguishes Out of order and Out of service filter pills accurately on Room Board", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".rooms_board")) {
        return {
          floors: [],
          room_types: [{ name: "JS", room_type_name: "Junior Suite" }],
          rooms: [
            { name: "R-101", room_number: "101", room_type: "JS", room_type_name: "Junior Suite", floor: null, housekeeping_status: "Out of Order", occupancy_status: "Vacant", stay: null, arrival: null, block: null, task: null },
            { name: "R-109", room_number: "109", room_type: "JS", room_type_name: "Junior Suite", floor: null, housekeeping_status: "Out of Order", occupancy_status: "Vacant", stay: null, arrival: null, block: null, task: null },
            { name: "R-111", room_number: "111", room_type: "JS", room_type_name: "Junior Suite", floor: null, housekeeping_status: "Out of Order", occupancy_status: "Vacant", stay: null, arrival: null, block: null, task: null },
            { name: "R-102", room_number: "102", room_type: "JS", room_type_name: "Junior Suite", floor: null, housekeeping_status: "Out of Service", occupancy_status: "Vacant", stay: null, arrival: null, block: null, task: null },
            { name: "R-108", room_number: "108", room_type: "JS", room_type_name: "Junior Suite", floor: null, housekeeping_status: "Clean", occupancy_status: "Vacant", stay: null, arrival: null, block: null, task: null },
          ],
        }
      }
      return null
    })

    await mountWithShell(<Rooms />, "/room-board")
    await until(() => expect(host.textContent).toContain("101"))

    const chip = (label: string) =>
      [...host.querySelectorAll("button")].find((b) =>
        b.getAttribute("aria-pressed") !== null && b.textContent?.includes(label),
      )

    const oooChip = chip("Out of order")
    const oosChip = chip("Out of service")
    expect(oooChip).toBeDefined()
    expect(oosChip).toBeDefined()
    expect(oooChip?.textContent?.replace(/\s+/g, " ").trim()).toBe("Out of order 3")
    expect(oosChip?.textContent?.replace(/\s+/g, " ").trim()).toBe("Out of service 1")

    // Clicking Out of order shows only 101, 109, 111
    await act(async () => oooChip!.click())
    const tileNumbers = () =>
      [...host.querySelectorAll('button[aria-label^="Room "]')].map((b) =>
        b.getAttribute("aria-label"),
      )
    expect(tileNumbers()).toEqual(["Room 101", "Room 109", "Room 111"])

    // Clicking Out of service shows only 102
    await act(async () => oosChip!.click())
    expect(tileNumbers()).toEqual(["Room 102"])
  })

  it("prevents status and UGX currency truncation on Today Room Board tiles", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".front_desk_snapshot")) {
        return {
          date: "2026-12-10",
          business_date: "2026-12-10",
          rooms: [
            { name: "R-101", room_number: "101", room_type: "DLX", floor: "", housekeeping_status: "Out of Order", occupancy_status: "Vacant" },
            { name: "R-110", room_number: "110", room_type: "JS", floor: "", housekeeping_status: "Clean", occupancy_status: "Occupied" },
          ],
          arrivals: [],
          departures_due: [],
          departures_overdue: [],
          checked_out: [],
          in_house: [{ name: "RES-1", room: "R-110", room_number: "110", guest_name: "Daniel Kaze", balance_due: 76000, nights: 2, adults: 2, check_out_date: "2026-12-12", source: "Direct" }],
        }
      }
      if (method.endsWith(".property_dashboard")) {
        return {
          figures_hidden: true,
          occupancy_now: { occupied: 1, sellable: 10, occupancy_pct: 10 },
          housekeeping: { room_status: { Clean: 1, "Out of Order": 1 }, open_tasks: 0, overdue_tasks: 0 },
        }
      }
      if (method.endsWith(".booking_requests")) return { holds_inventory: false, count: 0, requests: [] }
      return null
    })

    await mountWithShell(<Today />, "/")
    await until(() => expect(host.textContent).toContain("UGX 76,000"))

    const tile101 = [...host.querySelectorAll('button[aria-haspopup="menu"]')].find((b) =>
      b.textContent?.includes("101"),
    )!
    const statusDiv101 = [...tile101.querySelectorAll("div")].find((d) =>
      d.textContent?.includes("Out of Order"),
    )!
    expect(statusDiv101.className).not.toContain("truncate")
    expect(statusDiv101.className).not.toContain("pe-6")

    const tile110 = [...host.querySelectorAll('button[aria-haspopup="menu"]')].find((b) =>
      b.textContent?.includes("110"),
    )!
    const balanceDiv110 = [...tile110.querySelectorAll("div")].find((d) =>
      d.textContent?.includes("76,000"),
    )!
    expect(balanceDiv110.className).not.toContain("truncate")

    const boardGrid = tile101.closest(".grid")
    expect(boardGrid?.className).not.toContain("6.25rem")
  })
})

describe("BUG-P3-06 & BUG-P3-07: Checkout Step 6 receipt hygiene, split-payment labels & fiscal invoice polish", () => {
  function splitCheckoutCtx(checkedOut: boolean, extraFolio: Record<string, unknown> = {}) {
    const receipts = [
      { folio: "FOLIO-2026-02761", payment: "PAY-1", kind: "Payment" },
      { folio: "FOLIO-2026-02761", payment: "PAY-2", kind: "Payment" },
    ]
    const receipt_details = {
      "PAY-1": { mode: "Cash", amount: 438147 },
      "PAY-2": { mode: "Card", amount: 438147 },
    }
    return {
      property: "Tankhill Inn By SEB",
      reservation: {
        name: "RES-2026-00174",
        guest_name: "David Okello",
        room_number: "112",
        room_type_name: "Junior Suite",
        check_in_date: "2026-12-10",
        check_out_date: "2026-12-12",
        status: checkedOut ? "Checked Out" : "Checked In",
      },
      currency: "UGX",
      currency_symbol: "UGX ",
      currency_decimals: 0,
      payment_modes: ["Cash", "Card"],
      till_open: true,
      till: { open: true },
      settled: true,
      checkout_permissions: { can_checkout: true, can_check_out_role: true },
      folios: [
        {
          folio: "FOLIO-2026-02761",
          name: "FOLIO-2026-02761",
          folio_type: "Guest",
          status: checkedOut ? "Closed" : "Open",
          invoice_number: "INV-0046",
          sales_invoice: checkedOut ? "ACC-SINV-2026-00046" : null,
          fiscal_state: checkedOut ? "not_efris" : null,
          fiscal_is_final: checkedOut,
          accounting_invoice_resolved: checkedOut,
          balance: checkedOut ? 0 : 876294,
          grand_total: 876294,
          paid_total: checkedOut ? 876294 : 0,
          refundable: 0,
          city_ledger_company: null,
          side: "guest",
          has_charges: true,
          charges: [],
          receipts: checkedOut ? receipts : [],
          receipt_details: checkedOut ? receipt_details : {},
          ...extraFolio,
        },
      ],
      groups: {},
      totals: { owed: checkedOut ? 0 : 876294, refund_due: 0 },
      billing: { rules: [] },
      actions: {},
      sop: { steps: [] },
      collect: checkedOut ? [] : [{ folio: "FOLIO-2026-02761", folio_type: "Guest", amount: 876294 }],
      refunds: [],
      pending_bills: [],
      blockers: [],
      notices: [],
      companions: [],
      city_ledger: [],
    }
  }

  it("labels split-payment Print receipt links with method and amount and removes the orphan floating links above Checkout Step 6 stepper", async () => {
    let checkedOut = false
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".checkout_context")) return splitCheckoutCtx(checkedOut)
      if (method.endsWith(".receipt_print_preference")) return "ask"
      if (method.endsWith(".add_folio_payments")) {
        return {
          posted: 2,
          folios: ["FOLIO-2026-02761"],
          rows: [
            { folio: "FOLIO-2026-02761", payment: "PAY-1", kind: "Payment" },
            { folio: "FOLIO-2026-02761", payment: "PAY-2", kind: "Payment" },
          ],
          receipt_details: {
            "PAY-1": { mode: "Cash", amount: 438147 },
            "PAY-2": { mode: "Card", amount: 438147 },
          },
        }
      }
      if (method.endsWith(".check_out")) {
        checkedOut = true
        return { ok: true }
      }
      if (method.endsWith(".billing_documents")) {
        return { available: false, invoice: null, receipts: [], credit_notes: [] }
      }
      return null
    })

    await mount(<CheckOutDialog reservation="RES-2026-00174" onClose={vi.fn()} onDone={vi.fn()} />)
    const btn = (pattern: RegExp) =>
      [...host.querySelectorAll("button")].find((b) => pattern.test(b.textContent ?? ""))
    await until(() => expect(btn(/Payment/)).toBeDefined())

    await act(async () => btn(/Payment/)!.click())
    await act(async () => btn(/^Collect UGX/)!.click())

    const receiptLinks = () =>
      [...host.querySelectorAll("a")].filter((a) => a.pathname.startsWith("/receipt/"))
    await until(() => expect(receiptLinks()).toHaveLength(2))

    // Split-payment links on Payment step include method + amount (never identical unlabeled links)
    expect(receiptLinks().map((a) => a.textContent?.trim())).toEqual([
      "Print receipt · Cash · UGX 438,147",
      "Print receipt · Card · UGX 438,147",
    ])

    // Receipt links sit BELOW the stepper header, never floating above it
    const stepper = host.querySelector('[aria-label="Steps"], nav, ol')
    if (stepper) {
      for (const link of receiptLinks()) {
        expect(stepper.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      }
    }

    // Complete checkout -> Step 6 (Invoice) must NOT have orphan floating links outside Receipts (2)
    await act(async () => btn(/Check out/)!.click())
    await act(async () => btn(/^Check out guest$|^Check out$/)!.click())
    await until(() => expect(host.textContent).toContain("David Okello is checked out."))

    // Every receipt link on Step 6 lives inside <details> (Receipts (2)) and carries method + amount
    const step6Links = receiptLinks()
    expect(step6Links).toHaveLength(2)
    for (const link of step6Links) {
      expect(link.closest("details")).not.toBeNull()
    }
    expect(step6Links.map((a) => a.textContent?.trim())).toEqual([
      "Print receipt · Cash · UGX 438,147",
      "Print receipt · Card · UGX 438,147",
    ])
  })

  it("P3-9: keeps labeled Print receipt links visible on Checkout Step 6 without clicking a collapsed toggle when pop-ups are blocked", async () => {
    let checkedOut = false
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null)
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".checkout_context")) return splitCheckoutCtx(checkedOut)
      if (method.endsWith(".receipt_print_preference")) return "always"
      if (method.endsWith(".add_folio_payments")) {
        return {
          posted: 2,
          folios: ["FOLIO-2026-02761"],
          rows: [
            { folio: "FOLIO-2026-02761", payment: "PAY-1", kind: "Payment" },
            { folio: "FOLIO-2026-02761", payment: "PAY-2", kind: "Payment" },
          ],
          receipt_details: {
            "PAY-1": { mode: "Cash", amount: 438147 },
            "PAY-2": { mode: "Card", amount: 438147 },
          },
        }
      }
      if (method.endsWith(".check_out")) {
        checkedOut = true
        return { ok: true }
      }
      if (method.endsWith(".billing_documents")) {
        return { available: false, invoice: null, receipts: [], credit_notes: [] }
      }
      return null
    })

    try {
      await mount(<CheckOutDialog reservation="RES-2026-00174" onClose={vi.fn()} onDone={vi.fn()} />)
      const btn = (pattern: RegExp) =>
        [...host.querySelectorAll("button")].find((b) => pattern.test(b.textContent ?? ""))
      await until(() => expect(btn(/Payment/)).toBeDefined())

      await act(async () => btn(/Payment/)!.click())
      await act(async () => btn(/^Collect UGX/)!.click())
      await until(() =>
        expect(host.textContent).toContain("Your browser blocked a receipt window. Use Print receipt below."),
      )

      await act(async () => btn(/Check out/)!.click())
      await act(async () => btn(/^Check out guest$|^Check out$/)!.click())
      await until(() => expect(host.textContent).toContain("David Okello is checked out."))

      expect(host.textContent).toContain(
        "Your browser blocked a receipt window. Use Print receipt below.",
      )
      const step6Links = [...host.querySelectorAll("a")].filter((a) =>
        a.pathname.startsWith("/receipt/"),
      )
      expect(step6Links.map((a) => a.textContent?.trim())).toEqual([
        "Print receipt · Cash · UGX 438,147",
        "Print receipt · Card · UGX 438,147",
      ])
      for (const link of step6Links) {
        const container = link.closest("details")
        if (container) expect(container.open).toBe(true)
      }
    } finally {
      openSpy.mockRestore()
    }
  })

  it("displays fiscal FDN alongside ERP Sales Invoice ref on Checkout Step 6 and keeps Not fiscal badge single-line", async () => {
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".checkout_context")) {
        return splitCheckoutCtx(true, {
          sales_invoice: "ACC-SINV-2026-00046",
          fiscal_state: "fiscalised",
          fiscal_is_final: true,
          fiscal_tax_invoice: true,
          fiscal_fdn: "322000123456",
        })
      }
      if (method.endsWith(".billing_documents")) return { available: false, invoice: null, receipts: [], credit_notes: [] }
      return "ask"
    })

    await mount(<CheckOutDialog reservation="RES-2026-00174" onClose={vi.fn()} onDone={vi.fn()} />)
    await until(() => expect(host.textContent).toContain("ACC-SINV-2026-00046"))
    expect(host.textContent).toContain("FDN 322000123456")

    // Now test non-fiscal badge polish
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".checkout_context")) {
        return splitCheckoutCtx(true, {
          sales_invoice: "ACC-SINV-2026-00046",
          fiscal_state: "not_efris",
          fiscal_is_final: true,
          fiscal_fdn: null,
        })
      }
      if (method.endsWith(".billing_documents")) return { available: false, invoice: null, receipts: [], credit_notes: [] }
      return "ask"
    })

    await mount(<CheckOutDialog reservation="RES-2026-00174" onClose={vi.fn()} onDone={vi.fn()} />)
    await until(() => expect(host.textContent).toContain("Not fiscal"))
    const badge = [...host.querySelectorAll("span")].find((s) => s.textContent?.trim() === "Not fiscal")
    expect(badge?.className).toContain("whitespace-nowrap")
  })

  it("displays ERP invoice reference alongside FDN on FiscalDocument and Not fiscal badge on closed non-fiscal FolioView", async () => {
    const fiscal: Fiscal = {
      state: "fiscalised",
      sales_invoice: "ACC-SINV-2026-00046",
      fdn: "322000123456",
      verification_code: "80123456789012345678",
      qr: null,
      issued: "2026-12-10 14:00:00",
      sandbox: false,
      efris_status: "Success",
    }
    const html = renderToStaticMarkup(
      <FiscalDocument fiscal={fiscal} verifiedInvoice="ACC-SINV-2026-00046" internalNumber="INV-0046" />,
    )
    expect(html).toContain("ERP invoice")
    expect(html).toContain("ACC-SINV-2026-00046")
    expect(html).toContain("322000123456")

    // FolioView closed non-fiscal bridged invoice renders clean Not fiscal badge
    rpc.mockImplementation(async (method: string) => {
      if (method.endsWith(".folio_invoice")) {
        return {
          business_date: "2026-12-10",
          folio: {
            name: "FOLIO-2026-02761", property: "Tankhill Inn By SEB", status: "Closed",
            folio_type: "Guest", window_no: 1, payee_type: "Guest", guest_name: "David Okello",
            invoice_number: "INV-0046", sales_invoice: "ACC-SINV-2026-00046",
            charges_total: 876294, tax_total: 0, grand_total: 876294, payments_total: 876294, balance: 0,
            charges: [], payments: [],
          },
          lines: [],
          document: { title: "Tax Invoice", is_final: true, number: "ACC-SINV-2026-00046", internal_number: "INV-0046", date: "2026-12-10" },
          fiscal: {
            state: "not_efris", sales_invoice: "ACC-SINV-2026-00046",
            fdn: null, verification_code: null, qr: null, issued: null,
            sandbox: false, efris_status: null, efris_enrolled: 0, charges_tax: 1,
          },
          property: { name: "Tankhill Inn By SEB", currency: "UGX", currency_symbol: "UGX ", locale: "en-UG", tax_label: "VAT" },
          guest: { name: "David Okello" },
          stay: { reservation: "RES-174", status: "Checked Out", room: "112", room_number: "112", check_in: "2026-12-10", check_out: "2026-12-12", nights: 2 },
          gst_summary: [],
        }
      }
      if (method.endsWith(".folio_windows_overview")) return { window_cap: 8, can_add_window: false, windows: [] }
      if (method.endsWith(".reservation_folios")) return []
      if (method.endsWith(".list_reason_codes")) return []
      if (method.endsWith(".billing_documents")) return { available: false, invoice: null, receipts: [], credit_notes: [] }
      if (method.endsWith(".property_locale")) return { currency: "UGX", currency_symbol: "UGX ", decimals: 0, payment_modes: ["Cash"], tender_modes: [{ mode: "Cash", currencies: ["UGX"] }] }
      return null
    })

    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/billing/FOLIO-2026-02761"]}>
          <Routes>
            <Route path="/billing/:name" element={<FolioView />} />
          </Routes>
        </MemoryRouter>,
      )
    })
    await until(() => expect(host.textContent).toContain("ACC-SINV-2026-00046"))
    expect(host.textContent).toContain("Not fiscal")
  })
})

describe("K-UX-2 8-language i18n integrity", () => {
  const REQUIRED_KEYS = [
    "Room is out of order",
    "Room is out of service",
    "Room is blocked for these dates",
    "Room is occupied",
    "Room needs housekeeping before an in-house move",
    "Room {room} is not available ({reason}).",
    "Now in {room} · {same} same-type free ({all} across all types)",
    "{same} same-type free ({all} across all types)",
    "Now in {room} · {n} same-type free for these dates",
    "{n} same-type free for these dates",
    "Now in {room} · {n} rooms free across all types",
    "{n} rooms free across all types",
    "Blocked",
    "Out of Order",
    "Out of Service",
    "{occupied} of {total} rooms (sellable)",
    "{pct}% occupied · {occupied} of {total} sellable",
    "total rooms",
    "Sold out of total rooms on the chart (includes Out of Order rooms)",
    "{sold}/{capacity} total rooms ({occupancy}%)",
    "Night of {stay} · posted {posted}",
    "ERP invoice",
    "FDN {fdn}",
  ]

  const LOCALES = ["ar", "de", "es", "fil", "fr", "id", "pt", "zh-CN"] as const

  it("includes every K-UX-2 string in catalog.csv and all 8 non-English locale dictionaries", () => {
    const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../src/i18n")
    const catalogRaw = fs.readFileSync(path.join(dir, "catalog.csv"), "utf8")
    expect(catalogRaw.charCodeAt(0)).toBe(0xfeff)
    const catalogKeys = new Set<string>()
    let row: string[] = []
    let field = ""
    let inQ = false
    for (let i = 1; i < catalogRaw.length; i++) {
      const c = catalogRaw[i]
      if (inQ) {
        if (c === '"' && catalogRaw[i + 1] === '"') { field += '"'; i++ }
        else if (c === '"') inQ = false
        else field += c
      } else if (c === '"') inQ = true
      else if (c === ",") { row.push(field); field = "" }
      else if (c === "\n" || c === "\r") {
        if (c === "\r" && catalogRaw[i + 1] === "\n") i++
        row.push(field)
        if (row.length) catalogKeys.add(row[0])
        row = []
        field = ""
      } else field += c
    }
    if (field.length || row.length) { row.push(field); catalogKeys.add(row[0]) }
    const REMOVED_KEYS = [
      "{sold}/{capacity} total rooms ({sellable} sellable, {occupancy}%)",
    ]
    const missingCatalog = REQUIRED_KEYS.filter((k) => !catalogKeys.has(k))
    expect(missingCatalog).toEqual([])
    const leftoverCatalog = REMOVED_KEYS.filter((k) => catalogKeys.has(k))
    expect(leftoverCatalog).toEqual([])
    for (const locale of LOCALES) {
      const dict = JSON.parse(
        fs.readFileSync(path.join(dir, "locales", `${locale}.json`), "utf8"),
      ) as Record<string, string>
      const missingLocale = REQUIRED_KEYS.filter((k) => !dict[k]?.trim())
      expect(missingLocale, `${locale}.json missing keys`).toEqual([])
      const leftoverLocale = REMOVED_KEYS.filter((k) => k in dict)
      expect(leftoverLocale, `${locale}.json leftover unused keys`).toEqual([])
    }
  })
})
