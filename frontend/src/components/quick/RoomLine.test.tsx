// @vitest-environment jsdom
import { act, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import arLocale from "../../i18n/locales/ar.json"
import deLocale from "../../i18n/locales/de.json"
import esLocale from "../../i18n/locales/es.json"
import filLocale from "../../i18n/locales/fil.json"
import frLocale from "../../i18n/locales/fr.json"
import idLocale from "../../i18n/locales/id.json"
import ptLocale from "../../i18n/locales/pt.json"
import zhLocale from "../../i18n/locales/zh-CN.json"
import { bookingRequest, newStay, type Line, type Options, type Stay } from "../../lib/quickReservation"
import RoomLine from "./RoomLine"
import CheckInDialog from "../CheckInDialog"

const callMock = vi.fn()

vi.mock("../../lib/api", () => ({
  call: (...args: unknown[]) => callMock(...args),
  getCurrentProperty: () => "Grand Hotel",
  serverError: (e: unknown) => (e instanceof Error ? e.message : String(e)),
}))

vi.mock("../RateOptions", () => ({
  useRateOptions: () => ({ data: null }),
}))

vi.mock("../../lib/money", () => ({
  activeMoneyLocale: () => "en-UG",
  fmtAmount: (amount: number) => String(amount),
  useLocale: () => ({ currency: "UGX", decimals: 0, locale: "en-UG", tax_basis: { inclusive: false, label: "VAT" } }),
  fmtMoney: (amount: number) => `UGX ${amount}`,
  moneyStep: () => 1,
}))

vi.mock("../../lib/i18n", () => {
  const t = (s: string, vars?: Record<string, string | number>) =>
    vars ? s.replace(/\{(\w+)\}/g, (_, k) => String(vars[k] ?? `{${k}}`)) : s
  const useTValue = { t }
  return {
    useT: () => useTValue,
    t,
    useUILanguage: () => "en",
  }
})

let host: HTMLDivElement
let root: Root

function render(node: ReactNode) {
  act(() => {
    root.render(node)
  })
}

async function flush() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

function makeOptions(overrides: Partial<Options> = {}): Options {
  return {
    room_types: [
      {
        name: "STD",
        room_type_name: "Standard",
        base_price: 200000,
        adults_capacity: 2,
        children_capacity: 1,
      },
    ],
    meal_plans: [],
    rate_plans: [],
    companies: [],
    travel_agents: [],
    experiences: [],
    assign_room_on_booking: true,
    property: {
      business_date: "2026-12-10",
      local_datetime: "2026-12-10T14:00:00",
      sell_message: "",
      free_cancel_days: 1,
      cancellation_fee: "None",
      no_show_charge: "None",
      deposit_pct: 0,
      country: "Uganda",
      pets_allowed: 0,
      pet_charge: 0,
      pet_charge_basis: "Per stay",
      checkin_room_readiness: "Require ready",
      requires_inspection: 0,
    },
    room_readiness_supervisors: [{ user: "gm@hotel.test", full_name: "Duty Manager" }],
    ...overrides,
  } as Options
}

function makeWalkInStay(room = ""): Stay {
  const s = newStay({ date: "2026-12-10", nights: 1, walkIn: true, room_type: "STD", room })
  return { ...s, guest_name: "Walk-In Guest" }
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  callMock.mockReset()
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => {
    root.unmount()
  })
  host.remove()
})

describe("RoomLine room readiness badges, sorting, and supervisor override", () => {
  it("sorts ready rooms first and shows HK readiness labels and 'Needs supervisor' under Require ready", async () => {
    callMock.mockResolvedValueOnce([
      { name: "R-102", room_number: "102", housekeeping_status: "Dirty" },
      { name: "R-101", room_number: "101", housekeeping_status: "Clean" },
      { name: "R-103", room_number: "103", housekeeping_status: "Inspected" },
    ])
    const stay = makeWalkInStay("R-102")
    const onChange = vi.fn()
    render(
      <RoomLine
        line={stay.rooms[0]}
        stay={stay}
        options={makeOptions()}
        currencies={[{ currency: "UGX", status: "Available", rate: 1 }]}
        home="UGX"
        change={onChange}
        remove={() => {}}
        changeStay={() => {}}
        quoted={false}
      />,
    )
    await flush()

    const select = host.querySelector('select[aria-label="Room"]') as HTMLSelectElement
    const optionTexts = Array.from(select.options)
      .filter((o) => o.value)
      .map((o) => o.textContent)
    // Inspected -> Clean -> Dirty
    expect(optionTexts[0]).toContain("103")
    expect(optionTexts[0]).toContain("Inspected")
    expect(optionTexts[1]).toContain("101")
    expect(optionTexts[1]).toContain("Clean")
    expect(optionTexts[2]).toContain("102")
    expect(optionTexts[2]).toContain("Dirty")
    expect(optionTexts[2]).toContain("Needs supervisor")
    // Selected Dirty room displays badge, 'Needs supervisor', reason input, and SupervisorSignOff
    expect(host.textContent).toContain("Needs supervisor")
    expect(host.textContent).toContain("Dirty room override reason")
    expect(host.querySelector('select[aria-label="Manager"]')).toBeTruthy()
    expect(host.querySelector('input[aria-label="Manager PIN"]')).toBeTruthy()
  })

  it("marks Clean rooms as 'Needs supervisor' when requires_inspection is enabled", async () => {
    callMock.mockResolvedValueOnce([
      { name: "R-101", room_number: "101", housekeeping_status: "Clean" },
      { name: "R-103", room_number: "103", housekeeping_status: "Inspected" },
    ])
    const stay = makeWalkInStay("R-101")
    const options = makeOptions({
      property: {
        ...makeOptions().property,
        checkin_room_readiness: "Require ready",
        requires_inspection: 1,
      },
    })
    render(
      <RoomLine
        line={stay.rooms[0]}
        stay={stay}
        options={options}
        currencies={[{ currency: "UGX", status: "Available", rate: 1 }]}
        home="UGX"
        change={() => {}}
        remove={() => {}}
        changeStay={() => {}}
        quoted={false}
      />,
    )
    await flush()

    const select = host.querySelector('select[aria-label="Room"]') as HTMLSelectElement
    const cleanOpt = Array.from(select.options).find((o) => o.value === "R-101")
    expect(cleanOpt?.textContent).toContain("Clean")
    expect(cleanOpt?.textContent).toContain("Needs supervisor")
    expect(host.textContent).toContain("Dirty room override reason")
  })

  it("keeps Warn only behavior without requiring supervisor override", async () => {
    callMock.mockResolvedValueOnce([
      { name: "R-102", room_number: "102", housekeeping_status: "Dirty" },
      { name: "R-101", room_number: "101", housekeeping_status: "Clean" },
    ])
    const stay = makeWalkInStay("R-102")
    const options = makeOptions({
      property: {
        ...makeOptions().property,
        checkin_room_readiness: "Warn only",
        requires_inspection: 0,
      },
    })
    render(
      <RoomLine
        line={stay.rooms[0]}
        stay={stay}
        options={options}
        currencies={[{ currency: "UGX", status: "Available", rate: 1 }]}
        home="UGX"
        change={() => {}}
        remove={() => {}}
        changeStay={() => {}}
        quoted={false}
      />,
    )
    await flush()

    expect(host.textContent).not.toContain("Needs supervisor")
    expect(host.textContent).not.toContain("Dirty room override reason")
  })

  it("includes dirty-room supervisor override fields in walk-in bookingRequest", () => {
    const stay = makeWalkInStay("R-102")
    const line: Line = {
      ...stay.rooms[0],
      dirtyRoomReason: "VIP early handover",
      dirtyRoomSupervisor: "gm@hotel.test",
      dirtyRoomPin: "4821",
    } as Line
    const req = bookingRequest("Grand Hotel", { ...stay, rooms: [line] }, "idem-1")
    expect(req.method).toBe("kamra.api.walk_in")
    expect(req.args).toMatchObject({
      room: "R-102",
      dirty_room_reason: "VIP early handover",
      dirty_room_supervisor_user: "gm@hotel.test",
      dirty_room_supervisor_pin: "4821",
    })
  })
})

describe("CheckInDialog readiness override and future-arrival guard UX", () => {
  function baseFlow(overrides: Record<string, unknown> = {}) {
    return {
      business_date: "2026-12-10",
      alerts: [],
      early_checkin_fee: { amount: 0, currency: "UGX", places: 0, waiver_approval_required: false },
      room_readiness: {
        policy: "Require ready",
        requires_inspection: false,
        required_label: "Clean or Inspected",
        ready_statuses: ["Clean", "Inspected", "Ready"],
        needs_supervisor: true,
        supervisors: [{ user: "gm@hotel.test", full_name: "Duty Manager" }],
      },
      reservation: {
        name: "RES-1",
        status: "Confirmed",
        guest: "G-1",
        guest_name: "Amina Kato",
        room_type: "STD",
        check_in_date: "2026-12-10",
        check_out_date: "2026-12-12",
        nights: 2,
        adults: 2,
        children: 0,
        vip: 0,
        source: "Direct",
        special_requests: "",
      },
      guest: {
        name: "G-1",
        full_name: "Amina Kato",
        phone: "+256700000001",
        email: null,
        nationality: null,
        id_type: null,
        id_number: null,
        id_on_file: false,
        id_status: "none",
        id_expiry_date: null,
        id_used_count: 0,
        address: "",
        has_photo: false,
      },
      vocabulary: { id_types: ["Passport"] },
      steps: [
        {
          step_key: "assign_room",
          step_type: "action",
          title: "Room",
          instruction: "Assign room",
          prompt_to_guest: "",
          is_blocking: 1,
          relevant: 1,
          state: "done",
        },
      ],
      missing_required: [],
      pending_backfill: [],
      rooms: [],
      request_presets: [],
      ids: { ok: true, missing: [], online: false, precheckin_status: "Not sent", precheckin_on: null, occupants: [] },
      billing: {
        payer: "Guest",
        source: "Direct",
        channel: null,
        ota_ref: null,
        pay_at_hotel: 1,
        company: null,
        company_name: null,
        billing_rules: [],
        group_booking: null,
        group_name: null,
        stay_total: 200000,
        advance_paid: 0,
        credit: 0,
        projection_unavailable: 0,
        balance_due: 200000,
        options: ["Guest"],
      },
      room: {
        room: "R-102",
        room_number: "102",
        housekeeping_status: "Dirty",
        entire_place: null,
        room_type_name: "Standard",
        assigned_by: "desk@hotel.test",
        assigned_at: "2026-12-10 12:00:00",
      },
      deposit: {
        applies: false,
        satisfied: true,
        security: { status: "None", required: 0, held: 0, due: 0 },
        advance: { can_take: false, due: 0 },
        security_due: 0,
        advance_due: 0,
      },
      grc: { signed: true },
      keys: { count: 1, cards: "", issued_by: null, adapter: "manual", adapter_label: "Manual", manual: true },
      stay_info: {
        guest_wifi_name: "",
        guest_wifi_password: "",
        breakfast_hours: "",
        emergency_number: "",
        guest_info_note: "",
        checkout_time: "11:00",
        configured: false,
      },
      room_charges: { allowed: true, recommend_block: false },
      till: { open: true, required: false },
      records: {},
      ...overrides,
    }
  }

  it("requires supervisor PIN and reason before checking into a Dirty room under Require ready", async () => {
    callMock.mockImplementation((method: string) => {
      if (method === "kamra.checkin.checkin_flow") return Promise.resolve(baseFlow())
      if (method === "kamra.api.check_in") return Promise.resolve({ ok: true, room: "R-102" })
      return Promise.resolve({})
    })

    render(<CheckInDialog reservation="RES-1" onDone={() => {}} onClose={() => {}} />)
    await flush()

    expect(host.textContent).toContain("Needs supervisor")
    expect(host.textContent).toContain("Dirty room override reason")

    const confirmBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Check in to room 102"),
    ) as HTMLButtonElement
    expect(confirmBtn).toBeTruthy()
    expect(confirmBtn.disabled).toBe(true)

    // Filling reason + supervisor + PIN enables Check in and sends override payload
    const reasonInput = host.querySelector('input[aria-label="Dirty room override reason"]') as HTMLInputElement
    const managerSelect = host.querySelector('select[aria-label="Manager"]') as HTMLSelectElement
    const pinInput = host.querySelector('input[aria-label="Manager PIN"]') as HTMLInputElement
    const setValue = (el: HTMLInputElement | HTMLSelectElement, val: string) => {
      const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
      Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, val)
      el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }))
    }
    act(() => {
      setValue(reasonInput, "VIP arrived early")
      setValue(managerSelect, "gm@hotel.test")
      setValue(pinInput, "4821")
    })
    expect(confirmBtn.disabled).toBe(false)
    await act(async () => {
      confirmBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(callMock).toHaveBeenCalledWith(
      "kamra.api.check_in",
      expect.objectContaining({
        reservation: "RES-1",
        dirty_room_reason: "VIP arrived early",
        dirty_room_supervisor_user: "gm@hotel.test",
        dirty_room_pin_secret: "4821",
      }),
    )
    const sent = callMock.mock.calls.find(([m]) => m === "kamra.api.check_in")?.[1] as Record<string, unknown>
    expect(sent.supervisor_user).toBeUndefined()
    expect(sent.pin_secret).toBeUndefined()
  })

  it("keeps early check-in waiver and dirty-room supervisor credentials separate when both are needed", async () => {
    const flow = baseFlow({
      early_checkin_fee: {
        amount: 50000,
        currency: "UGX",
        places: 0,
        waiver_approval_required: true,
        supervisors: [{ user: "fom@hotel.test", full_name: "Front Office Manager" }],
      },
    })
    callMock.mockImplementation((method: string) => {
      if (method === "kamra.checkin.checkin_flow") return Promise.resolve(flow)
      if (method === "kamra.api.check_in") return Promise.resolve({ ok: true, room: "R-102" })
      return Promise.resolve({})
    })

    render(<CheckInDialog reservation="RES-1" onDone={() => {}} onClose={() => {}} />)
    await flush()

    const setValue = (el: HTMLInputElement | HTMLSelectElement, val: string) => {
      const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
      Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(el, val)
      el.dispatchEvent(new Event(el instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }))
    }

    // Enable early check-in fee waiver
    const waiveCheckbox = host.querySelector('input[type="checkbox"]') as HTMLInputElement
    act(() => {
      waiveCheckbox.click()
    })

    const reasonInput = host.querySelector('input[aria-label="Dirty room override reason"]') as HTMLInputElement
    const waiverLabel = Array.from(host.querySelectorAll("label")).find((l) =>
      l.textContent?.includes("Waiver reason"),
    )
    const waiverReasonInput = waiverLabel?.querySelector("input") as HTMLInputElement
    const managerSelects = Array.from(host.querySelectorAll('select[aria-label="Manager"]')) as HTMLSelectElement[]
    const pinInputs = Array.from(host.querySelectorAll('input[aria-label="Manager PIN"]')) as HTMLInputElement[]
    expect(managerSelects).toHaveLength(2)
    expect(pinInputs).toHaveLength(2)

    act(() => {
      setValue(reasonInput, "VIP arrived early")
      setValue(managerSelects[0], "gm@hotel.test")
      setValue(pinInputs[0], "4821")
      setValue(waiverReasonInput, "Loyalty tier benefit")
      setValue(managerSelects[1], "fom@hotel.test")
      setValue(pinInputs[1], "9911")
    })

    const confirmBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Check in to room 102"),
    ) as HTMLButtonElement
    expect(confirmBtn.disabled).toBe(false)
    await act(async () => {
      confirmBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(callMock).toHaveBeenCalledWith(
      "kamra.api.check_in",
      expect.objectContaining({
        reservation: "RES-1",
        waive_early_checkin_reason: "Loyalty tier benefit",
        supervisor_user: "fom@hotel.test",
        pin_secret: "9911",
        dirty_room_reason: "VIP arrived early",
        dirty_room_supervisor_user: "gm@hotel.test",
        dirty_room_pin_secret: "4821",
      }),
    )
  })

  it("blocks future-dated arrival on confirm step with Amend Stay guidance", async () => {
    const flow = baseFlow({
      room_readiness: {
        policy: "Warn only",
        requires_inspection: false,
        required_label: "Clean or Inspected",
        ready_statuses: ["Clean", "Inspected", "Ready"],
        needs_supervisor: false,
        supervisors: [],
      },
      reservation: {
        ...baseFlow().reservation,
        check_in_date: "2026-12-21",
        check_out_date: "2026-12-23",
      },
      room: { ...baseFlow().room, housekeeping_status: "Clean" },
    })
    callMock.mockResolvedValue(flow)

    render(<CheckInDialog reservation="RES-1" onDone={() => {}} onClose={() => {}} />)
    await flush()

    expect(host.textContent).toContain("Amend Stay")
    const confirmBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Check in to room 102"),
    ) as HTMLButtonElement
    expect(confirmBtn.disabled).toBe(true)
  })
})

describe("i18n coverage across all 8 locale JSON files", () => {
  const locales: Array<[string, Record<string, string>]> = [
    ["ar.json", arLocale],
    ["de.json", deLocale],
    ["es.json", esLocale],
    ["fil.json", filLocale],
    ["fr.json", frLocale],
    ["id.json", idLocale],
    ["pt.json", ptLocale],
    ["zh-CN.json", zhLocale],
  ]
  const requiredKeys = [
    "Needs supervisor",
    "Dirty room override reason",
    "Supervisor approval to check into a room that isn't ready",
    "Supervisor approval and reason are required for a room that isn't ready.",
    "Room {room} is {status}. Housekeeping must mark it {required}, or a supervisor can approve handing it over now.",
    "Room {room} is {status}. A supervisor PIN and reason will be needed to check in.",
    "This booking arrives on {date}. Move the arrival to today with Amend Stay before checking in.",
    "Move the arrival to today with Amend Stay before checking in.",
    "Complete the supervisor approval and reason for the unready room.",
    "Clean or Inspected",
  ]

  it.each(locales)("contains all K-CHECKIN strings in %s", (filename, dict) => {
    for (const key of requiredKeys) {
      expect(dict[key], `${filename} missing ${key}`).toBeTruthy()
    }
  })
})
