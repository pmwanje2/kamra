// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom"
import { afterEach, describe, expect, it, vi } from "vitest"
import TapeChart from "./TapeChart"
import ReservationDetail from "./ReservationDetail"

const { rpc } = vi.hoisted(() => {
  return { rpc: vi.fn() }
})

vi.mock("../lib/api", async (original) => ({
  ...(await original<typeof import("../lib/api")>()),
  call: rpc,
  reservationDetail: (reservation: string) => rpc("kamra.api.reservation_detail", { reservation }),
  getCurrentProperty: () => "PROP-1",
}))

vi.mock("../lib/auth", () => ({
  useAuth: () => ({ roles: ["Front Desk", "Hotel Admin"] }),
}))

vi.mock("../lib/realtime", () => ({
  useRealtime: () => {},
}))

vi.mock("../lib/money", async (original) => {
  const money = await original<typeof import("../lib/money")>()
  return {
    ...money,
    useLocale: () => ({
      ...money.locale(),
      currency: "USD",
      currency_symbol: "$",
      decimals: 2,
      cancellation_reasons: [{ value: "Guest request", label: "Guest request" }],
    }),
  }
})

afterEach(() => {
  vi.unstubAllGlobals()
  rpc.mockReset()
})

function todayIso() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`
}

function addDaysIso(iso: string, days: number) {
  const [y, m, d] = iso.split("-").map(Number)
  const dt = new Date(y, m - 1, d + days)
  return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`
}

describe("K-HOLD TapeChart & ReservationDetail hold lifecycle UI (H7, H12)", () => {
  it("renders Held (dashed neutral) and Pending Payment (warning) bars, legend, resize handle, and wires Confirm hold / Extend / Confirm & check in", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    const today = todayIso()
    const dates = Array.from({ length: 14 }, (_, i) => addDaysIso(today, i))
    const heldExpiry = `${today} 16:45:00`
    const pendingExpiry = `${today} 15:15:00`

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.tape_chart") {
        return {
          start: today,
          dates,
          position: dates.map((date) => ({
            date,
            sold: 2,
            capacity: 4,
            occupancy: 50,
            limit: 4,
            overbooked: false,
            premium_pct: 0,
            min_rate: 0,
          })),
          conflicts: [],
          rooms: [
            {
              name: "RM-101",
              room_number: "101",
              room_type: "RT-STD",
              room_type_name: "Standard",
              housekeeping_status: "Inspected",
              bookings: [
                {
                  name: "RES-HELD-1",
                  room: "RM-101",
                  guest_name: "Ada Lovelace",
                  status: "Held",
                  check_in_date: today,
                  check_out_date: addDaysIso(today, 2),
                  is_day_use: 0,
                  hold_expires_on: heldExpiry,
                },
              ],
            },
            {
              name: "RM-102",
              room_number: "102",
              room_type: "RT-STD",
              room_type_name: "Standard",
              housekeeping_status: "Inspected",
              bookings: [
                {
                  name: "RES-PP-1",
                  room: "RM-102",
                  guest_name: "Grace Hopper",
                  status: "Pending Payment",
                  check_in_date: today,
                  check_out_date: addDaysIso(today, 2),
                  is_day_use: 0,
                  hold_expires_on: pendingExpiry,
                },
              ],
            },
          ],
        }
      }
      if (method === "kamra.tape_queue.unassigned_queue") return { items: [] }
      if (method === "kamra.tape_queue.room_metadata") return { floors: [], rooms: {} }
      if (method === "kamra.api.confirm_pending_reservation") {
        return { reservation: "RES-HELD-1", status: "Confirmed", deposit_state: { status: "Required" } }
      }
      if (method === "kamra.api.extend_hold") {
        return { reservation: "RES-HELD-1", status: "Held", hold_expires_on: `${today} 18:00:00` }
      }
      return {}
    })

    const host = document.createElement("div")
    document.body.appendChild(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={["/tape"]}>
            <Routes>
              <Route
                element={
                  <Outlet
                    context={{
                      refreshKey: 0,
                      canBook: true,
                      openBooking: () => {},
                    }}
                  />
                }
              >
                <Route path="/tape" element={<TapeChart />} />
              </Route>
            </Routes>
          </MemoryRouter>,
        )
      })

      const heldBar = host.querySelector<HTMLButtonElement>('button[data-stay="RES-HELD-1"]')
      expect(heldBar).not.toBeNull()
      expect(heldBar!.className).toContain("border-dashed")
      expect(heldBar!.textContent).toContain("Held · until 16:45")
      expect(heldBar!.querySelector('[data-handle="start"]')).not.toBeNull()

      const ppBar = host.querySelector<HTMLButtonElement>('button[data-stay="RES-PP-1"]')
      expect(ppBar).not.toBeNull()
      expect(ppBar!.className).toContain("warning")
      // P3-5: Pending Payment bar uses "Pending payment · until ..." (not "Held · until")
      expect(ppBar!.textContent).toContain("Pending payment · until 15:15")
      expect(ppBar!.textContent).not.toContain("Held · until")

      // Legend includes both Held and Pending Payment
      expect(host.textContent).toContain("Pending Payment")

      // P3-5: Opening Pending Payment selection sheet shows "Pending payment · until ...", not "Held · until"
      await act(async () => {
        ppBar!.click()
      })
      expect(host.textContent).toContain("Pending payment · until 15:15")
      expect(host.textContent).not.toContain("Held · until 15:15")

      // Click the Held bar to open the selection sheet
      await act(async () => {
        heldBar!.click()
      })

      const buttons = [...host.querySelectorAll("button")]
      const confirmBtn = buttons.find((b) => b.textContent?.includes("Confirm hold"))
      const extendBtn = buttons.find((b) => b.textContent?.includes("Extend hold"))
      const releaseBtn = buttons.find((b) => b.textContent?.includes("Release hold"))
      const confirmCheckInBtn = buttons.find((b) => b.textContent?.includes("Confirm & check in"))

      expect(confirmBtn).toBeDefined()
      expect(extendBtn).toBeDefined()
      expect(releaseBtn).toBeDefined()
      expect(confirmCheckInBtn).toBeDefined()

      // P3-4: clicking Extend hold + Save expiry invokes kamra.api.extend_hold
      await act(async () => {
        extendBtn!.click()
      })
      const saveExpiryBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Save expiry"),
      )
      expect(saveExpiryBtn).toBeDefined()
      await act(async () => {
        saveExpiryBtn!.click()
      })
      expect(rpc).toHaveBeenCalledWith(
        "kamra.api.extend_hold",
        expect.objectContaining({
          reservation: "RES-HELD-1",
          hold_expires_on: expect.stringMatching(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/),
        }),
      )

      // Re-select Held bar and verify H7 UI wiring: clicking Confirm hold calls kamra.api.confirm_pending_reservation
      await act(async () => {
        host.querySelector<HTMLButtonElement>('button[data-stay="RES-HELD-1"]')!.click()
      })
      const confirmBtn2 = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Confirm hold"),
      )
      await act(async () => {
        confirmBtn2!.click()
      })
      expect(rpc).toHaveBeenCalledWith("kamra.api.confirm_pending_reservation", {
        reservation: "RES-HELD-1",
      })
    } finally {
      await act(async () => {
        root.unmount()
      })
      host.remove()
    }
  })

  it("P3-5: multi-day hold expiry on another calendar date includes the date as well as HH:MM", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    const today = todayIso()
    const dates = Array.from({ length: 14 }, (_, i) => addDaysIso(today, i))
    const multiDayDate = addDaysIso(today, 3)
    const multiDayDayNum = String(Number(multiDayDate.slice(8, 10)))
    const multiDayExpiry = `${multiDayDate} 16:45:00`

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.tape_chart") {
        return {
          start: today,
          dates,
          position: dates.map((date) => ({
            date,
            sold: 1,
            capacity: 4,
            occupancy: 25,
            limit: 4,
            overbooked: false,
            premium_pct: 0,
            min_rate: 0,
          })),
          conflicts: [],
          rooms: [
            {
              name: "RM-101",
              room_number: "101",
              room_type: "RT-STD",
              room_type_name: "Standard",
              housekeeping_status: "Inspected",
              bookings: [
                {
                  name: "RES-MULTI-1",
                  room: "RM-101",
                  guest_name: "Multi Day Guest",
                  status: "Held",
                  check_in_date: addDaysIso(today, 4),
                  check_out_date: addDaysIso(today, 6),
                  is_day_use: 0,
                  hold_expires_on: multiDayExpiry,
                },
              ],
            },
          ],
        }
      }
      if (method === "kamra.tape_queue.unassigned_queue") return { items: [] }
      if (method === "kamra.tape_queue.room_metadata") return { floors: [], rooms: {} }
      return {}
    })

    const host = document.createElement("div")
    document.body.appendChild(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <MemoryRouter initialEntries={["/tape"]}>
            <Routes>
              <Route
                element={
                  <Outlet
                    context={{
                      refreshKey: 0,
                      canBook: true,
                      openBooking: () => {},
                    }}
                  />
                }
              >
                <Route path="/tape" element={<TapeChart />} />
              </Route>
            </Routes>
          </MemoryRouter>,
        )
      })
      const bar = host.querySelector<HTMLButtonElement>('button[data-stay="RES-MULTI-1"]')
      expect(bar).not.toBeNull()
      // Must NOT collapse a multi-day hold into bare "Held · until 16:45"
      expect(bar!.textContent).not.toContain("Held · until 16:45")
      expect(bar!.textContent).toContain("16:45")
      expect(bar!.textContent).toContain(multiDayDayNum)
    } finally {
      await act(async () => {
        root.unmount()
      })
      host.remove()
    }
  })

  it("ReservationDetail shows Held banner with countdown and Confirm / Extend / Release actions", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    const futureExpiry = new Date(Date.now() + 90 * 60_000)
    const pad = (n: number) => String(n).padStart(2, "0")
    const expiryStr =
      `${futureExpiry.getFullYear()}-${pad(futureExpiry.getMonth() + 1)}-${pad(futureExpiry.getDate())} ` +
      `${pad(futureExpiry.getHours())}:${pad(futureExpiry.getMinutes())}:00`

    rpc.mockImplementation(async (method: string) => {
      if (method === "kamra.api.reservation_detail") {
        return {
          name: "RES-HELD-2",
          status: "Held",
          hold_expires_on: expiryStr,
          hold_minutes: 120,
          hold_max_minutes: 10080,
          source: "Manual",
          channel: null,
          booking_type: "Individual",
          property: "PROP-1",
          property_currency: "USD",
          check_in_date: addDaysIso(todayIso(), 2),
          check_out_date: addDaysIso(todayIso(), 4),
          nights: 2,
          adults: 2,
          children: 0,
          room: "RM-101",
          room_number: "101",
          room_type: "RT-STD",
          room_type_name: "Standard",
          meal_plan: null,
          rate_plan: null,
          special_requests: null,
          eta: null,
          precheckin_status: "Not Started",
          precheckin_token: null,
          amount_after_tax: 400,
          advance_paid: 0,
          company: null,
          travel_agent: null,
          folio_name: null,
          group: null,
          money: { total: 400, paid: 0, due: 400, has_folio: false, source: "booking" },
          deposit: { expected: 100, paid: 0, due: 100, pct: 25, can_take: true },
          security_deposit: null,
          guest: { name: "G-1", full_name: "Ada Lovelace", phone: null, email: null, vip: 0, blacklisted: 0, stays: 0, last_stay: null },
          booker: null,
          cancellation: null,
          id_document: null,
          id_document_source: null,
          id_document_on: null,
          id_document_discarded: 0,
          precheckin_verified_by: null,
          precheckin_verified_on: null,
          actions: {
            can_check_in: false,
            can_check_out: false,
            can_cancel: true,
            can_quote: true,
            can_amend: true,
            can_reinstate: false,
            can_confirm_hold: true,
            can_extend_hold: true,
            can_release_hold: true,
          },
          warnings: { id_document_missing: false, id_unverified: false },
          checkin_backfill: [],
          traces: [],
          alerts: { items: [], blocking_count: 0, warning_count: 0, info_count: 0 },
        }
      }
      if (method === "kamra.api.confirm_pending_reservation") {
        return { reservation: "RES-HELD-2", status: "Confirmed", deposit_state: { status: "Required" } }
      }
      if (method === "kamra.api.extend_hold") {
        return { reservation: "RES-HELD-2", status: "Held", hold_expires_on: expiryStr }
      }
      return { items: [], folios: [], reservations: [], allowances: [] }
    })

    const host = document.createElement("div")
    document.body.appendChild(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <MemoryRouter>
            <ReservationDetail row={{ name: "RES-HELD-2", status: "Held" }} reload={() => {}} onClose={() => {}} />
          </MemoryRouter>,
        )
      })
      expect(host.textContent).toContain("Held reservation")
      expect(host.textContent).toMatch(/Expires in \d+/)
      const confirmBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Confirm hold"),
      )
      const extendBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Extend hold"),
      )
      const releaseBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Release hold"),
      )
      expect(confirmBtn).toBeDefined()
      expect(extendBtn).toBeDefined()
      expect(releaseBtn).toBeDefined()

      // P3-4: clicking Extend hold + Save expiry invokes kamra.api.extend_hold
      await act(async () => {
        extendBtn!.click()
      })
      const saveExpiryBtn = [...host.querySelectorAll("button")].find((b) =>
        b.textContent?.includes("Save expiry"),
      )
      expect(saveExpiryBtn).toBeDefined()
      await act(async () => {
        saveExpiryBtn!.click()
      })
      expect(rpc).toHaveBeenCalledWith(
        "kamra.api.extend_hold",
        expect.objectContaining({
          reservation: "RES-HELD-2",
          hold_expires_on: expect.stringMatching(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/),
        }),
      )

      await act(async () => {
        confirmBtn!.click()
      })
      expect(rpc).toHaveBeenCalledWith("kamra.api.confirm_pending_reservation", {
        reservation: "RES-HELD-2",
      })
    } finally {
      await act(async () => {
        root.unmount()
      })
      host.remove()
    }
  })
})
