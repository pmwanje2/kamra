// @vitest-environment jsdom
import { act, useState, type ReactNode } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import arLocale from "../../i18n/locales/ar.json"
import deLocale from "../../i18n/locales/de.json"
import esLocale from "../../i18n/locales/es.json"
import filLocale from "../../i18n/locales/fil.json"
import frLocale from "../../i18n/locales/fr.json"
import idLocale from "../../i18n/locales/id.json"
import ptLocale from "../../i18n/locales/pt.json"
import zhLocale from "../../i18n/locales/zh-CN.json"
import type { TaxBasis } from "../../lib/api"
import {
  bookingRequest,
  handoff,
  newStay,
  rateProblem,
  type Line,
  type Options,
  type Preview,
  type PriceCurrency,
  type QuickQuote,
  type Stay,
} from "../../lib/quickReservation"
import { BookingDialog } from "../BookingDialog"
import RoomLine from "./RoomLine"
import CheckInDialog from "../CheckInDialog"

const { callMock, localeState, rateOptionsState } = vi.hoisted(() => ({
  callMock: vi.fn(),
  rateOptionsState: { useReal: false },
  localeState: {
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    currency_decimals: { UGX: 0, USD: 2, GBP: 2, EUR: 2 } as Record<string, number>,
    locale: "en-UG",
    rates_include_tax: undefined as boolean | undefined,
    tax_basis: { inclusive: false, label: "VAT", rate: 0 } as TaxBasis | null,
    tax_label: "VAT",
    tax_id_label: "TIN",
    tax_rates: [0, 18],
    id_types: [] as string[],
    id_type_hints: {} as Record<string, string>,
    payment_modes: ["Cash"],
    instant_payment_modes: [] as string[],
    outlet_payment_modes: ["Cash"],
    default_nationality: "Ugandan",
    adult_age: 18,
    minor_ids: "foreign" as const,
    integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
  },
}))

vi.mock("../../lib/api", async (original) => {
  const actual = await original<typeof import("../../lib/api")>()
  return {
    ...actual,
    call: (...args: unknown[]) => callMock(...args),
    getCurrentProperty: () => "Grand Hotel",
    serverError: (e: unknown) => (e instanceof Error ? e.message : String(e)),
  }
})

vi.mock("../RateOptions", async (original) => {
  const actual = await original<typeof import("../RateOptions")>()
  return {
    ...actual,
    useRateOptions: (query: Parameters<typeof actual.useRateOptions>[0]) =>
      rateOptionsState.useReal ? actual.useRateOptions(query) : { data: null, err: null },
  }
})

vi.mock("../../lib/money", async (original) => {
  const actual = await original<typeof import("../../lib/money")>()
  const locale = () => localeState
  return {
    ...actual,
    activeMoneyLocale: () => "en-UG",
    fmtAmount: (amount: number) => String(amount),
    locale,
    useLocale: locale,
    fmtMoney: (amount: number) => `UGX ${amount}`,
    moneyStep: () => 1,
  }
})

vi.mock("../../lib/i18n", () => {
  const t = (s: string, vars?: Record<string, string | number>) =>
    vars ? s.replace(/\{(\w+)\}/g, (_, k) => String(vars[k] ?? `{${k}}`)) : s
  const tn = (n: number, one: string, many: string, vars?: Record<string, string | number>) =>
    t(n === 1 ? one : many, { n, ...vars })
  const useTValue = { t, tn }
  return {
    useT: () => useTValue,
    t,
    tn,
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
  localeState.rates_include_tax = undefined
  localeState.tax_basis = { inclusive: false, label: "VAT", rate: 0 }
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
describe("K-RATE-ENTRY: RoomLine & BookingDialog pre-Pencil preview, tax basis & stale preview guards", () => {
  const KRATE_CURRENCIES: PriceCurrency[] = [
    { currency: "UGX", status: "Available", rate: 1 },
    { currency: "USD", status: "Available", rate: 4198.45 },
    { currency: "GBP", status: "Available", rate: 5434.78 },
  ]

  const settle = () => act(() => new Promise((r) => setTimeout(r, 15)))

  function setSelectValue(select: HTMLSelectElement, value: string) {
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
    setter.call(select, value)
    select.dispatchEvent(new Event("change", { bubbles: true }))
  }

  function makeRateOptions(overrides: Partial<Options> = {}): Options {
    return makeOptions({
      room_types: [
        {
          name: "STD",
          room_type_name: "Standard",
          base_price: 629768,
          adults_capacity: 2,
          children_capacity: 1,
        },
      ],
      rate_plans: [{ name: "BAR", rate_plan_name: "Best Available", code: "BAR" }],
      price_currencies: KRATE_CURRENCIES,
      rates_include_tax: true,
      fixed_rate_reason_codes: [
        { name: "RATE-PROMO", code: "RATE-PROMO", description: "Promotion", requires_supervisor: 0 },
      ],
      ...overrides,
    })
  }

  function makeConfirmStay(line: Line): Stay {
    return {
      ...newStay({ date: "2026-12-10", nights: 1, room_type: "STD" }),
      rooms: [line],
    }
  }

  it("P2-2: real RoomLine renders pre-Pencil 'Published: USD 150.00' preview from live quote without any fake harness prop", async () => {
    localeState.rates_include_tax = true
    localeState.tax_basis = null
    callMock.mockResolvedValue([])
    const onLineChange = vi.fn()
    const initialLine: Line = {
      id: 1,
      room_type: "STD",
      room: "",
      rate_plan: "",
      meal_plan: "",
      adults: 2,
      children: 0,
      supervisor: "",
      pin: "",
    }
    const liveQuote: QuickQuote = {
      nights: 1,
      property_currency: "UGX",
      nightly: [{ date: "2026-12-10", rate: 629768 }],
      room_total: 629768,
      room_base_total: 629768,
      meal_total: 0,
      discount: 0,
      amount_before_tax: 629768,
      tax_percent: 0,
      tax_amount: 0,
      amount_after_tax: 629768,
    }

    function Harness() {
      const [line, setLine] = useState<Line>(initialLine)
      return (
        <RoomLine
          line={line}
          stay={makeConfirmStay(line)}
          options={makeRateOptions()}
          currencies={KRATE_CURRENCIES}
          home="UGX"
          quoted
          quote={liveQuote}
          change={(patch) => {
            onLineChange(patch)
            setLine((prev) => ({ ...prev, ...patch }))
          }}
          changeStay={() => {}}
          remove={() => {}}
        />
      )
    }

    await act(async () => root.render(<Harness />))
    await settle()

    const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
    expect(currencySelect).not.toBeNull()
    await act(async () => setSelectValue(currencySelect, "USD"))

    expect(host.querySelector("[data-published-preview]")?.textContent).toContain("Published: USD 150.00")
    expect(host.querySelector('input[type="number"][step="any"]')).toBeNull()
    expect(onLineChange).not.toHaveBeenCalled()

    // Wrong-currency quote must NEVER show a mismatched currency's figure
    await act(async () => root.unmount())
    root = createRoot(host)
    const wrongCurrencyQuote: QuickQuote = { ...liveQuote, property_currency: "KES" }
    await act(async () =>
      root.render(
        <RoomLine
          line={initialLine}
          stay={makeConfirmStay(initialLine)}
          options={makeRateOptions({
            room_types: [{ name: "STD", room_type_name: "Standard", base_price: 0, adults_capacity: 2, children_capacity: 1 }],
          })}
          currencies={KRATE_CURRENCIES}
          home="UGX"
          quoted
          quote={wrongCurrencyQuote}
          change={() => {}}
          changeStay={() => {}}
          remove={() => {}}
        />,
      ),
    )
    await settle()
    const wrongSelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
    await act(async () => setSelectValue(wrongSelect, "USD"))
    expect(host.querySelector("[data-published-preview]")).toBeNull()
  })

  it("P2-1: RoomLine forwards options.tax_basis and keeps incl. enabled under real undetermined bridge shape", async () => {
    callMock.mockResolvedValue([])
    const initialLine: Line = {
      id: 1,
      room_type: "STD",
      room: "",
      rate_plan: "",
      meal_plan: "",
      adults: 2,
      children: 0,
      supervisor: "",
      pin: "",
      fixed_rate: { amount: 600000, currency: "UGX", basis: "gross", reason_code: "", note: "" },
    }

    // Case A: loc.tax_basis is null, options.tax_basis has determined VAT 18% -> must render 'incl. VAT 18%'
    localeState.rates_include_tax = true
    localeState.tax_basis = null
    await act(async () =>
      root.render(
        <RoomLine
          line={initialLine}
          stay={makeConfirmStay(initialLine)}
          options={makeRateOptions({ tax_basis: { label: "VAT", rate: 18, inclusive: true, determined: true } })}
          currencies={KRATE_CURRENCIES}
          home="UGX"
          quoted
          change={() => {}}
          changeStay={() => {}}
          remove={() => {}}
        />,
      ),
    )
    await settle()
    const selectDet = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
    expect((selectDet.querySelector('option[value="gross"]') as HTMLOptionElement).textContent).toBe("incl. VAT 18%")
    expect((selectDet.querySelector('option[value="net"]') as HTMLOptionElement).textContent).toBe("excl. VAT 18%")

    // Case B: real undetermined bridge shape (determined: 0, inclusive: 0) on inclusive property
    await act(async () => root.unmount())
    root = createRoot(host)
    localeState.tax_basis = { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 }
    await act(async () =>
      root.render(
        <RoomLine
          line={initialLine}
          stay={makeConfirmStay(initialLine)}
          options={makeRateOptions({
            rates_include_tax: true,
            tax_basis: { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 },
          })}
          currencies={KRATE_CURRENCIES}
          home="UGX"
          quoted
          change={() => {}}
          changeStay={() => {}}
          remove={() => {}}
        />,
      ),
    )
    await settle()
    const selectUndet = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
    expect((selectUndet.querySelector('option[value="gross"]') as HTMLOptionElement).disabled).toBe(false)
    expect((selectUndet.querySelector('option[value="net"]') as HTMLOptionElement).disabled).toBe(true)
    expect(host.textContent).toContain("Enter the rate tax-inclusive")
    expect(host.textContent).not.toContain("Enter the rate tax-exclusive")
  })

  it("P2-3: RoomLine suppresses stale UGX lastPreview after switching currency UGX -> USD", async () => {
    localeState.rates_include_tax = true
    localeState.tax_basis = null
    callMock.mockResolvedValue([])
    const initialLine: Line = {
      id: 1,
      room_type: "STD",
      room: "",
      rate_plan: "",
      meal_plan: "",
      adults: 2,
      children: 0,
      supervisor: "",
      pin: "",
      fixed_rate: { amount: 350000, currency: "UGX", basis: "gross", reason_code: "", note: "" },
    }
    const staleUgx: Preview = {
      currency: "UGX",
      home_currency: "UGX",
      fx_rate: 1,
      fx_date: "2026-12-10",
      cut_pct: 44.4,
      nightly: [{ entry: 350000, published: 629768 }],
      needs_supervisor: true,
      supervisors: [],
    }

    function Harness() {
      const [line, setLine] = useState<Line>(initialLine)
      return (
        <RoomLine
          line={line}
          stay={makeConfirmStay(line)}
          options={makeRateOptions()}
          currencies={KRATE_CURRENCIES}
          home="UGX"
          quoted={false}
          quote={undefined}
          lastPreview={staleUgx}
          change={(patch) => setLine((prev) => ({ ...prev, ...patch }))}
          changeStay={() => {}}
          remove={() => {}}
        />
      )
    }

    await act(async () => root.render(<Harness />))
    await settle()

    const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
    await act(async () => setSelectValue(currencySelect, "USD"))

    expect(host.textContent).not.toContain("1 USD = 1 UGX")
    expect(host.textContent).not.toContain("−44.4%")
    expect(host.textContent).not.toContain("KMR-PIN-001")
    const rateInput = host.querySelector('input[type="number"][step="any"]') as HTMLInputElement
    expect(rateInput.placeholder).toContain("Published: USD 150.00")
  })

  it("P2-1 & P2-2: BookingDialog passes inclusive, taxBasis, and publishedRate to CurrencyRateField under real undetermined bridge", async () => {
    localeState.rates_include_tax = true
    localeState.tax_basis = { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 }
    callMock.mockImplementation(async (method: string) => {
      if (method === "kamra.api.booking_options") {
        return makeRateOptions({
          rates_include_tax: true,
          tax_basis: { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 },
        })
      }
      if (method === "kamra.api.get_quote") {
        return {
          nights: 1,
          property_currency: "UGX",
          nightly: [{ date: "2026-12-10", rate: 629768 }],
          room_total: 629768,
          room_base_total: 629768,
          meal_total: 0,
          discount: 0,
          amount_before_tax: 629768,
          tax_percent: 0,
          tax_amount: 0,
          amount_after_tax: 629768,
          tax_basis: { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 },
        }
      }
      if (method === "kamra.api.available_rooms") return []
      if (method === "kamra.cashier.my_till") return { required: false, open: true }
      if (method === "kamra.ledger.list_exchange_rates") return { business_date: "2026-12-10", rates: [] }
      return {}
    })

    await act(async () =>
      root.render(
        <MemoryRouter>
          <BookingDialog
            initial={{
              room_type: "STD",
              fixed_rate: { amount: 600000, currency: "UGX", basis: "gross", reason_code: "", note: "" },
            }}
            onClose={() => {}}
            onBooked={() => {}}
          />
        </MemoryRouter>,
      ),
    )

    await vi.waitFor(async () => {
      await settle()
      expect(host.textContent).toContain("Active fixed rate")
    })

    const editBtn = Array.from(host.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Edit nightly rate",
    ) as HTMLButtonElement
    expect(editBtn).toBeDefined()
    await act(async () => editBtn.click())
    await settle()

    const basisSelect = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
    expect(basisSelect).not.toBeNull()
    expect((basisSelect.querySelector('option[value="gross"]') as HTMLOptionElement).disabled).toBe(false)
    expect((basisSelect.querySelector('option[value="net"]') as HTMLOptionElement).disabled).toBe(true)
    expect(host.textContent).toContain("Enter the rate tax-inclusive")
    expect(host.textContent).not.toContain("Enter the rate tax-exclusive")

    const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
    await act(async () => setSelectValue(currencySelect, "USD"))
    const rateInput = host.querySelector('input[type="number"][step="any"]') as HTMLInputElement
    expect(rateInput.placeholder).toContain("Published: USD 150.00")
  })

  it("P2-2: RoomLine hides stale USD 350 variance checkbox while USD 350,000 quote loads and requires fresh confirmation", async () => {
    localeState.rates_include_tax = true
    localeState.tax_basis = null
    callMock.mockResolvedValue([])
    const reasons = [{ name: "RATE-PROMO", code: "RATE-PROMO", description: "Promotion", requires_supervisor: 0 }]
    const usd350Preview: Preview = {
      currency: "USD",
      amount: 350,
      basis: "gross",
      home_currency: "UGX",
      fx_rate: 4198.45,
      fx_date: "2026-12-10",
      nightly: [{ entry: 1469458, published: 629768 }],
      total_home: 1469458,
      total_quote_currency: 350,
      raise_allowed: true,
      needs_supervisor: false,
      needs_variance_confirmation: true,
      variance_pct: 133.3,
      variance_entry_home: 1469458,
      variance_published_home: 629768,
      rate_variance_confirm_pct: 100,
    }
    const usd350kPreview: Preview = {
      currency: "USD",
      amount: 350000,
      basis: "gross",
      home_currency: "UGX",
      fx_rate: 4198.45,
      fx_date: "2026-12-10",
      nightly: [{ entry: 1469457500, published: 629768 }],
      total_home: 1469457500,
      total_quote_currency: 350000,
      raise_allowed: true,
      needs_supervisor: false,
      needs_variance_confirmation: true,
      variance_pct: 233233.1,
      variance_entry_home: 1469457500,
      variance_published_home: 629768,
      rate_variance_confirm_pct: 100,
    }
    const initialLine: Line = {
      id: 1,
      room_type: "STD",
      room: "",
      rate_plan: "",
      meal_plan: "",
      adults: 2,
      children: 0,
      supervisor: "",
      pin: "",
      fixed_rate: { amount: 350, currency: "USD", basis: "gross", reason_code: "RATE-PROMO", note: "" },
    }
    let latestLine = initialLine
    let setQuoteState!: (next: QuickQuote | undefined) => void
    let setLastPreviewState!: (next: Preview | undefined) => void

    function Harness() {
      const [line, setLine] = useState<Line>(initialLine)
      const [quote, setQuote] = useState<QuickQuote | undefined>({ fixed_rate: usd350Preview } as QuickQuote)
      const [lastPreview, setLastPreview] = useState<Preview | undefined>(usd350Preview)
      latestLine = line
      setQuoteState = setQuote
      setLastPreviewState = setLastPreview
      return (
        <RoomLine
          line={line}
          stay={makeConfirmStay(line)}
          options={makeRateOptions({
            can_set_rate: true,
            rate_variance_confirm_pct: 100,
            fixed_rate_reason_codes: reasons,
          })}
          currencies={KRATE_CURRENCIES}
          home="UGX"
          quoted={Boolean(quote)}
          quote={quote}
          lastPreview={lastPreview}
          change={(patch) => {
            setLine((prev) => {
              const next = { ...prev, ...patch }
              latestLine = next
              return next
            })
            // Simulate QuickReservationDialog clearing current quote while lastPreview remains stale
            if (patch.fixed_rate && patch.fixed_rate.amount !== line.fixed_rate?.amount) {
              setQuote(undefined)
            }
          }}
          changeStay={() => {}}
          remove={() => {}}
        />
      )
    }

    await act(async () => root.render(<Harness />))
    await settle()

    // Step 1: USD 350 live preview shows its confirmation checkbox
    const label1 = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
    expect(label1).not.toBeNull()
    expect(label1.textContent).toContain("UGX 1,469,458")

    // Step 2: Change amount to USD 350,000 while fresh quote is still in flight (quote=undefined, lastPreview=USD 350)
    const rateInput = host.querySelector('input[type="number"][step="any"]') as HTMLInputElement
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
    await act(async () => {
      setter.call(rateInput, "350000")
      rateInput.dispatchEvent(new Event("input", { bubbles: true }))
      rateInput.dispatchEvent(new Event("change", { bubbles: true }))
    })
    await settle()

    // Stale USD 350 checkbox MUST be hidden so user cannot tick the old UGX 1,469,458 figure
    expect(host.querySelector("[data-rate-variance-confirm]")).toBeNull()
    expect(rateProblem(latestLine, undefined, reasons, true, 100)).toBeTruthy()
    expect(rateProblem(latestLine, usd350Preview, reasons, true, 100)).toBeTruthy()

    // Step 3: Fresh USD 350,000 quote arrives -> checkbox shows UGX 1,469,457,500 unchecked, submit blocked until ticked
    await act(async () => {
      setQuoteState({ fixed_rate: usd350kPreview } as QuickQuote)
      setLastPreviewState(usd350kPreview)
    })
    await settle()

    const label2 = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
    expect(label2).not.toBeNull()
    expect(label2.textContent).toContain("UGX 1,469,457,500")
    const checkbox2 = label2.querySelector('input[type="checkbox"]') as HTMLInputElement
    expect(checkbox2.checked).toBe(false)
    expect(rateProblem(latestLine, usd350kPreview, reasons, true, 100)).toBeTruthy()

    // Ticking the fresh USD 350,000 checkbox unblocks submit
    await act(async () => checkbox2.click())
    expect(checkbox2.checked).toBe(true)
    expect(rateProblem(latestLine, usd350kPreview, reasons, true, 100)).toBe("")

    // Defense-in-depth: if published figure subsequently changes (e.g. season/room change), tick does NOT survive
    const shiftedPublishedPreview: Preview = {
      ...usd350kPreview,
      nightly: [{ entry: 1469457500, published: 100000 }],
      variance_published_home: 100000,
      variance_pct: 1469357.5,
    }
    await act(async () => {
      setQuoteState({ fixed_rate: shiftedPublishedPreview } as QuickQuote)
      setLastPreviewState(shiftedPublishedPreview)
    })
    await settle()
    const checkbox3 = host.querySelector('[data-rate-variance-confirm] input[type="checkbox"]') as HTMLInputElement
    expect(checkbox3.checked).toBe(false)
    expect(rateProblem(latestLine, shiftedPublishedPreview, reasons, true, 100)).toBeTruthy()
  })
})

describe("meal plan policy", () => {
  const options = makeOptions({
    default_rate_plan: "bundle",
    rate_plans: [
      {name: "bundle", code: "bundle", rate_plan_name: "Bundle", meal_plan_policy: "Fixed Meal Plan", default_meal_plan: "included"},
      {name: "bare", code: "bare", rate_plan_name: "Bare", meal_plan_policy: "Room Only"},
    ],
  })

  it("RoomLine locks fixed meals and clears them atomically for room only", () => {
    callMock.mockResolvedValue([])
    const stay = newStay({date: "2026-12-10", nights: 1, room_type: "STD"})
    const line = {...stay.rooms[0], rate_plan: "bundle", meal_plan: "included"}
    const change = vi.fn()
    render(<RoomLine line={line} stay={stay} options={options} currencies={[]} home="UGX"
      change={change} remove={() => {}} changeStay={() => {}} quoted={false} />)
    const meal = host.querySelector<HTMLSelectElement>('select[aria-label="Meal plan"]')!
    expect(meal.disabled).toBe(true)
    expect(meal.value).toBe("included")
    const rate = host.querySelector<HTMLSelectElement>('select[aria-label="Rate plan"]')!
    act(() => {
      rate.value = "bare"
      rate.dispatchEvent(new Event("change", {bubbles: true}))
    })
    expect(change).toHaveBeenCalledWith({rate_plan: "bare", meal_plan: ""})
  })

  it("BookingDialog initializes the fixed meal even when absent from the active list", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-12-10T12:00:00Z"))
    try {
      const validQuote = {
        nights: 1, room_total: 100000, tax_amount: 0, tax_percent: 0, tax_total: 0, total: 100000,
        grand_total: 100000, amount_before_tax: 100000, amount_after_tax: 100000, meal_total: 0,
        currency: "UGX", base_currency: "UGX", nightly: [],
      }
      callMock.mockImplementation(async method => method === "kamra.api.booking_options" ? options :
        method === "kamra.api.available_rooms" ? [] :
        method === "kamra.api.get_quote" ? validQuote : {})
      render(<MemoryRouter><BookingDialog initial={{room_type: "STD", rate_plan: "bundle", check_in_date: "2026-12-20", nights: 1}}
        onClose={() => {}} onBooked={() => {}} /></MemoryRouter>)
      await act(async () => { await Promise.resolve(); await Promise.resolve() })
      await act(async () => { await vi.advanceTimersByTimeAsync(350) })
      expect(callMock).toHaveBeenCalledWith("kamra.api.get_quote", expect.objectContaining({ rate_plan: "bundle", meal_plan: "included" }))
      expect(host.textContent).toContain("Included in rate plan")
      expect(Array.from(host.querySelectorAll("select")).some(s => s.disabled && s.value === "included")).toBe(true)
    } finally {
      vi.useRealTimers()
    }
  })

  it("BookingDialog preserves explicit eligible first-room plan on mandatory-plan mixed-group handoff", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-12-10T12:00:00Z"))
    rateOptionsState.useReal = true
    try {
      const mandatoryOptions = makeOptions({
        rate_plan_required: true,
        default_rate_plan: "board",
        companies: [{ name: "ACME", company_name: "Acme Corp", negotiated_rate_plan: "board" }],
        meal_plans: [{ name: "dinner", code: "dinner", label: "Dinner", price_per_adult: 25000, is_default: 0 }],
        rate_plans: [
          { name: "bare", code: "bare", rate_plan_name: "Bare", meal_plan_policy: "Room Only", stay_type: "Overnight" },
          { name: "board", code: "board", rate_plan_name: "Board", meal_plan_policy: "Fixed Meal Plan", default_meal_plan: "dinner", stay_type: "Overnight" },
        ],
      })
      const baseStay = newStay({ date: "2026-12-20", nights: 1, room_type: "STD" })
      const mixedStay: Stay = {
        ...baseStay,
        company: "ACME",
        rooms: [
          { ...baseStay.rooms[0], rate_plan: "bare", meal_plan: "" },
          { ...baseStay.rooms[0], id: 2, rate_plan: "", meal_plan: "" },
        ],
      }
      const quotes: Array<Record<string, unknown>> = []
      const validQuote = {
        nights: 1, room_total: 100000, tax_amount: 0, tax_percent: 0, tax_total: 0, total: 100000,
        grand_total: 100000, amount_before_tax: 100000, amount_after_tax: 100000, meal_total: 0,
        currency: "UGX", base_currency: "UGX", nightly: [],
      }
      callMock.mockImplementation(async (method: string, args?: Record<string, unknown>) => {
        if (method === "kamra.api.booking_options") return mandatoryOptions
        if (method === "kamra.api.available_rooms") return []
        if (method === "kamra.rates.rate_options") {
          return {
            default_plan: "board",
            plain: { room_total: 100000, amount_after_tax: 100000 },
            voucher: null,
            plans: [
              { name: "bare", label: "Bare", code: "bare", available: true, restricted: false, room_total: 100000, vs_plain: 0 },
              { name: "board", label: "Board", code: "board", available: true, restricted: false, room_total: 120000, vs_plain: 20000 },
            ],
            nights: [],
          }
        }
        if (method === "kamra.api.get_quote") {
          quotes.push(args ?? {})
          return validQuote
        }
        return {}
      })
      const initial = handoff(mixedStay, mandatoryOptions)
      render(<MemoryRouter><BookingDialog initial={initial} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>)
      await act(async () => { await Promise.resolve(); await Promise.resolve() })
      await act(async () => { await vi.advanceTimersByTimeAsync(400) })
      await act(async () => { await vi.advanceTimersByTimeAsync(400) })
      const finalQuotes = quotes.slice(-2)
      expect(finalQuotes.some(q => q.rate_plan === "bare" && !q.meal_plan)).toBe(true)
      expect(finalQuotes.some(q => q.rate_plan === "board" && q.meal_plan === "dinner")).toBe(true)
    } finally {
      rateOptionsState.useReal = false
      vi.useRealTimers()
    }
  })

  it("BookingDialog falls back to dated default when explicit initial plan is restricted", async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-12-10T12:00:00Z"))
    rateOptionsState.useReal = true
    try {
      const mandatoryOptions = makeOptions({
        rate_plan_required: true,
        default_rate_plan: "board",
        meal_plans: [{ name: "dinner", code: "dinner", label: "Dinner", price_per_adult: 25000, is_default: 0 }],
        rate_plans: [
          { name: "bare", code: "bare", rate_plan_name: "Bare", meal_plan_policy: "Room Only", stay_type: "Overnight" },
          { name: "board", code: "board", rate_plan_name: "Board", meal_plan_policy: "Fixed Meal Plan", default_meal_plan: "dinner", stay_type: "Overnight" },
        ],
      })
      const quotes: Array<Record<string, unknown>> = []
      callMock.mockImplementation(async (method: string, args?: Record<string, unknown>) => {
        if (method === "kamra.api.booking_options") return mandatoryOptions
        if (method === "kamra.api.available_rooms") return []
        if (method === "kamra.rates.rate_options") {
          return {
            default_plan: "board",
            plain: { room_total: 100000, amount_after_tax: 100000 },
            voucher: null,
            plans: [
              { name: "bare", label: "Bare", code: "bare", available: true, restricted: true, restriction_reason: "Closed", room_total: 100000, vs_plain: 0 },
              { name: "board", label: "Board", code: "board", available: true, restricted: false, room_total: 120000, vs_plain: 20000 },
            ],
            nights: [],
          }
        }
        if (method === "kamra.api.get_quote") {
          quotes.push(args ?? {})
          return {
            nights: 1, room_total: 100000, tax_amount: 0, tax_percent: 0, tax_total: 0, total: 100000,
            grand_total: 100000, amount_before_tax: 100000, amount_after_tax: 100000, meal_total: 0,
            currency: "UGX", base_currency: "UGX", nightly: [],
          }
        }
        return {}
      })
      render(<MemoryRouter><BookingDialog initial={{ room_type: "STD", rate_plan: "bare", check_in_date: "2026-12-20", nights: 1 }}
        onClose={() => {}} onBooked={() => {}} /></MemoryRouter>)
      await act(async () => { await Promise.resolve(); await Promise.resolve() })
      await act(async () => { await vi.advanceTimersByTimeAsync(400) })
      await act(async () => { await vi.advanceTimersByTimeAsync(400) })
      expect(quotes.at(-1)?.rate_plan).toBe("board")
      expect(quotes.at(-1)?.meal_plan).toBe("dinner")
    } finally {
      rateOptionsState.useReal = false
      vi.useRealTimers()
    }
  })
})
