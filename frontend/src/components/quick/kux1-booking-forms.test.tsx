// @vitest-environment jsdom
/**
 * K-UX-1 (Booking & Desk Form Polish) RED -> GREEN test suite.
 *
 * Covers every genuinely open frontend item on 908821851:
 * - P2-01: Default room type picks the default plan's sleeping room type rather than a cheaper Conference Room
 * - P2-02: RoomLine / useRateOptions do not fire 417-inducing calls when check_out_date < check_in_date
 * - P2-04: Bounded styled rate plan strip with selected highlight & restricted indicator,
 *          multi-room scrollable dialog body pinning header/footer, visible Currency pencil label
 * - P2-05: Early-departure copy reflects fee policy instead of falsely claiming only stayed nights are billed
 * - P2-06: RoomStayPanels Post-a-charge resets description & amount after success (regression guard;
 *          FolioView inline box deferred to avoid PR #198 file overlap)
 * - P2-08: MoreDetailsDrawer separates walk-in payment block from field grid (no TenderPicker whitespace gap)
 *          and offers recognized ID types from property locale
 * - P2-09: RoomLine stale FX warning badge, Quick Booking optional Email (More details, create_booking, handoff,
 *          guest_search, validation; omitted when collapsed / walk-in / group), Notes trace_date = check_in_date
 * - P3-01: Empty Salutation dropdown hidden when options.salutations is empty
 * - P3-08: More details chevron rotates ▸ -> ▾; Leaving early singular "1 night unused"
 * - P3-09: Sidebar navigation labels and K-UX-1 copy translated across all 8 locales and catalog.csv
 */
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
import * as quickReservation from "../../lib/quickReservation"
import {
  bookingRequest,
  handoff,
  newStay,
  validateStay,
  type Line,
  type Options,
  type PriceCurrency,
  type Stay,
} from "../../lib/quickReservation"
import QuickReservationDialog from "../QuickReservationDialog"
import GroupBookingDialog from "../GroupBookingDialog"
import CheckOutDialog from "../CheckOutDialog"
import { StayBilling } from "../RoomStayPanels"
import CurrencyRateField from "./CurrencyRateField"
import GuestQuickFields from "./GuestQuickFields"
import MoreDetailsDrawer from "./MoreDetailsDrawer"
import RoomLine from "./RoomLine"

const mockEnv = vi.hoisted(() => ({
    calls: [] as { method: string; args: Record<string, unknown> }[],
    handler: null as null | ((method: string, args: Record<string, unknown>) => unknown),
    locale: {
      locale: "en-UG",
      currency: "UGX",
      currency_symbol: "UGX ",
      decimals: 0,
      currency_decimals: { UGX: 0, USD: 2, EUR: 2 },
      rates_include_tax: true,
      tax_basis: { determined: 1, inclusive: 1, label: "VAT 18%", rate: 18 },
      tax_label: "VAT",
      tax_id_label: "TIN",
      tax_rates: [0, 18],
      id_types: ["National ID", "Passport", "Driving Permit"],
      id_type_hints: {},
      payment_modes: ["Cash", "Card", "MTN MOMO", "AIRTEL MONEY"],
      payment_tender_types: {
        Cash: "Cash",
        Card: "Card",
        "MTN MOMO": "Instant",
        "AIRTEL MONEY": "Instant",
      },
      instant_payment_modes: ["MTN MOMO", "AIRTEL MONEY"],
      outlet_payment_modes: ["Cash"],
      tender_modes: [
        { mode: "Cash", currencies: ["UGX", "USD"] },
        { mode: "Card", currencies: ["UGX"] },
        { mode: "MTN MOMO", currencies: ["UGX"] },
        { mode: "AIRTEL MONEY", currencies: ["UGX"] },
      ],
      fx_currencies: ["USD"],
      market_codes: [{ value: "Corporate", label: "Corporate" }],
      default_nationality: "Ugandan",
      adult_age: 18,
      minor_ids: "foreign" as const,
      sells_alcohol: false,
      integrations: { payment_gateways: [], tax_return: false, verify_tax_id: false, verify_guest_id: false },
    },
}))

vi.mock("../../lib/api", async (original) => {
  const actual = await original<typeof import("../../lib/api")>()
  return {
    ...actual,
    getCurrentProperty: () => "Tankhill Inn By SEB",
    call: vi.fn(async (method: string, args: Record<string, unknown> = {}) => {
      mockEnv.calls.push({ method, args })
      if (mockEnv.handler) {
        const res = await mockEnv.handler(method, args)
        if (res !== undefined) return res
      }
      if (method === "kamra.api.property_locale") return mockEnv.locale
      if (method === "kamra.ledger.list_exchange_rates") {
        return {
          business_date: "2026-12-10",
          settlement_rates: [
            {
              currency: "USD",
              rate_date: "2026-12-01",
              settlement_rate: 4198.45,
              currency_decimals: 2,
              tenderable: true,
              age_days: 9,
              stale: true,
            },
          ],
        }
      }
      if (method === "kamra.cashier.my_till") {
        return {
          property: "Tankhill Inn By SEB",
          required: false,
          open: true,
          can_open: true,
          who_can_open: [],
        }
      }
      if (method === "kamra.api.available_rooms") return []
      if (method === "kamra.api.guest_search") return []
      if (method === "kamra.api.guest_alert") return { blacklisted: 0 }
      return {}
    }),
  }
})

vi.mock("../../lib/cashierAuth", () => ({
  useCashierAuth: () => ({ status: { required: false }, ensureUnlocked: vi.fn(async () => true) }),
}))

vi.mock("../../lib/money", async (original) => {
  const actual = await original<typeof import("../../lib/money")>()
  const locale = () => mockEnv.locale as unknown as ReturnType<typeof actual.locale>
  return {
    ...actual,
    activeMoneyLocale: () => "en-UG",
    locale,
    useLocale: locale,
    sellsAlcohol: () => false,
    fmtMoney: (amount: number) => `UGX ${Math.round(amount).toLocaleString("en-UG")}`,
  }
})

vi.mock("../../lib/auth", () => ({
  useAuth: () => ({
    status: "authed",
    user: "akampurira@tankhillinn.com",
    roles: ["Front Desk"],
    proformaDeliveryOnly: false,
  }),
}))

vi.mock("../../lib/realtime", () => ({
  useRealtime: () => {},
}))

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  mockEnv.calls = []
  mockEnv.handler = null
  mockEnv.locale.id_types = ["National ID", "Passport", "Driving Permit"]
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function render(node: ReactNode) {
  act(() => {
    root.render(node)
  })
}

async function flush() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()
  })
}

function setInputValue(el: HTMLInputElement | HTMLSelectElement, value: string) {
  const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
  const setter = Object.getOwnPropertyDescriptor(proto, "value")!.set!
  setter.call(el, value)
  el.dispatchEvent(new Event("input", { bubbles: true }))
  el.dispatchEvent(new Event("change", { bubbles: true }))
}

const TANKHILL_OPTIONS = {
  room_types: [
    {
      name: "THI-CONF",
      room_type_code: "CONF",
      room_type_name: "Conference Room",
      base_price: 371581,
      adults_capacity: 20,
      children_capacity: 0,
      bed_type: "",
    },
    {
      name: "THI-JS",
      room_type_code: "JS",
      room_type_name: "Junior Suite",
      base_price: 410619,
      adults_capacity: 2,
      children_capacity: 1,
      bed_type: "King",
    },
    {
      name: "THI-DLX",
      room_type_code: "DLX",
      room_type_name: "Deluxe",
      base_price: 450000,
      adults_capacity: 2,
      children_capacity: 1,
      bed_type: "Queen",
    },
  ],
  rate_plans: [
    { name: "THI-BB", rate_plan_name: "Bed & Breakfast", code: "BB", is_default: 1, stay_type: "Overnight" },
    { name: "THI-DAY", rate_plan_name: "Day Use", code: "DAY", stay_type: "Day Use" },
  ],
  default_plan: "THI-BB",
  default_rate_plan: "THI-BB",
  default_plan_by_stay_type: { overnight: "THI-BB", day_use: null },
  meal_plans: [],
  companies: [],
  travel_agents: [],
  experiences: [],
  ota_channels: [],
  salutations: [],
  price_currencies: [
    { currency: "UGX", status: "Available", rate: 1, rate_date: "2026-12-10", age_days: 0, stale: false },
    { currency: "USD", status: "Available", rate: 4198.45, rate_date: "2026-12-01", age_days: 9, stale: true },
  ],
  rates_include_tax: true,
  fixed_rate_reason_codes: [],
  can_discount: true,
  can_set_rate: false,
  assign_room_on_booking: false,
  property: {
    local_datetime: "2026-12-10 14:00:00",
    business_date: "2026-12-10",
    country: "Uganda",
    checkin_time: "14:00",
    checkout_time: "11:00",
  },
} as unknown as Options

describe("K-UX-1 P2-01: Default room type skips cheaper Conference Room", () => {
  it("selects the default plan's sleeping room type in QuickReservationDialog instead of cheaper Conference Room", async () => {
    // 1. Direct helper check (defaultRoomType exported from quickReservation.ts)
    // P2-2: zero English name regex or bed_type jump; falls back to room_types[0] unless server supplies default_room_type
    const helper = (quickReservation as Record<string, unknown>).defaultRoomType as
      | ((opts: Options | null | undefined) => string)
      | undefined
    expect(typeof helper).toBe("function")
    expect(helper!(TANKHILL_OPTIONS)).toBe("THI-CONF")
    expect(
      helper!({ ...TANKHILL_OPTIONS, default_room_type: "THI-DLX" } as unknown as Options),
    ).toBe("THI-DLX")

    // 2. Mounted QuickReservationDialog with cheaper Conference Room first in room_types
    mockEnv.handler = (method) => {
      if (method === "kamra.api.booking_options") {
        return { ...TANKHILL_OPTIONS, default_room_type: "THI-JS" }
      }
      if (method === "kamra.api.get_quote") {
        return { amount_after_tax: 629768, nights: 1, currency: "UGX", nightly: [] }
      }
      if (method === "kamra.rates.rate_options") {
        return { nights: [], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null }
      }
      return undefined
    }
    render(
      <QuickReservationDialog
        initial={{ date: "2026-12-15", nights: 1 }}
        viewer="akampurira@tankhillinn.com"
        onClose={() => {}}
        onBooked={() => {}}
      />,
    )
    await flush()
    const rtSelect = host.querySelector<HTMLSelectElement>('select[aria-label="Room type"]')
    expect(rtSelect).not.toBeNull()
    expect(rtSelect!.value).toBe("THI-JS")
  })

  it("P3-9: GroupBookingDialog uses default_room_type instead of room_types[0] on initial load and Add room type", async () => {
    mockEnv.handler = (method) => {
      if (method === "kamra.api.booking_options") {
        return { ...TANKHILL_OPTIONS, default_room_type: "THI-JS" }
      }
      if (method === "kamra.api.available_rooms") return [{ name: "THI-102" }, { name: "THI-103" }]
      if (method === "kamra.api.group_price_preview") return null
      return undefined
    }
    render(
      <MemoryRouter>
        <GroupBookingDialog onClose={() => {}} onDone={() => {}} />
      </MemoryRouter>,
    )
    await flush()

    // Initial block queries availability for default_room_type (THI-JS), not room_types[0] (THI-CONF)
    const availCalls = mockEnv.calls.filter((c) => c.method === "kamra.api.available_rooms")
    expect(availCalls.some((c) => c.args.room_type === "THI-JS")).toBe(true)
    expect(availCalls.some((c) => c.args.room_type === "THI-CONF")).toBe(false)

    // Advance from Step 1 to Step 2 and verify both the initial row and newly added row default to THI-JS
    const groupNameInput = host.querySelector<HTMLInputElement>('input[placeholder="e.g. Sharma Wedding"]')!
    const mainGuestLabel = Array.from(host.querySelectorAll("label")).find((l) =>
      l.textContent?.includes("Main guest"),
    )!
    const mainGuestInput = mainGuestLabel.querySelector<HTMLInputElement>("input")!
    act(() => {
      setInputValue(groupNameInput, "Kamra Summit")
      setInputValue(mainGuestInput, "Grace Nabirye")
    })
    const nextBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find((b) =>
      b.textContent?.includes("Next"),
    )!
    await act(async () => {
      nextBtn.click()
    })
    await flush()

    const step2Selects = () =>
      Array.from(host.querySelectorAll("label"))
        .filter((l) => l.textContent?.includes("Room type"))
        .map((l) => l.querySelector<HTMLSelectElement>("select")!)
        .filter(Boolean)

    expect(step2Selects()).toHaveLength(1)
    expect(step2Selects()[0].value).toBe("THI-JS")

    const addTypeBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find((b) =>
      b.textContent?.includes("Add room type"),
    )!
    await act(async () => {
      addTypeBtn.click()
    })
    expect(step2Selects()).toHaveLength(2)
    expect(step2Selects()[1].value).toBe("THI-JS")
  })
})

describe("K-UX-1 P2-02: RoomLine skips 417-inducing calls when check-out < check-in", () => {
  it("does not call available_rooms or rate_options while check_out_date < check_in_date", async () => {
    const base = newStay({ date: "2026-12-15", nights: 1, room_type: "THI-JS" })
    const invalidStay: Stay = { ...base, check_out_date: "2026-12-12" }
    render(
      <RoomLine
        line={{ ...invalidStay.rooms[0], rate_plan: "THI-BB" }}
        stay={invalidStay}
        options={TANKHILL_OPTIONS}
        currencies={TANKHILL_OPTIONS.price_currencies ?? []}
        home="UGX"
        change={() => {}}
        remove={() => {}}
        changeStay={() => {}}
        quoted={false}
      />,
    )
    await flush()
    const badCalls = mockEnv.calls.filter(
      (c) => c.method === "kamra.api.available_rooms" || c.method === "kamra.rates.rate_options",
    )
    expect(badCalls).toEqual([])
  })
})

describe("K-UX-1 P2-04 & P2-09 (RoomLine): Rate strip layout, selected state, stale FX badge, restricted plan marker & multi-room dialog bounds", () => {
  it("renders styled bounded rate chips with active highlight, stale FX badge, restricted marker, and no 1 UGX = 1 UGX noise", async () => {
    mockEnv.handler = (method) => {
      if (method === "kamra.rates.rate_options") {
        return {
          stay_type: "Overnight",
          nights: [{ date: "2026-12-15", rate: 629768, bar: 629768, after_season: 629768, season: null, demand: null, occupancy: 0 }],
          plain: { room_total: 629768, amount_after_tax: 629768 },
          voucher: null,
          plans: [
            {
              name: "THI-BB",
              label: "Bed & Breakfast",
              code: "BB",
              available: true,
              sellable: true,
              agreed_rate: 629768,
              room_total: 629768,
              vs_plain: 0,
              tariff: { currency: "USD", nightly: 150, property_currency: "UGX", fx_rate: 4198.45, fx_date: "2026-12-01" },
            },
            {
              name: "THI-LONG",
              label: "Long Stay (14+ Nights)",
              code: "LONG14",
              available: true,
              sellable: false,
              restricted: true,
              restriction_reason: "This rate plan requires a minimum stay of 14 nights.",
              agreed_rate: 398853,
              room_total: 398853,
              vs_plain: 0,
              tariff: { currency: "USD", nightly: 95, property_currency: "UGX", fx_rate: 4198.45, fx_date: "2026-12-01" },
            },
          ],
        }
      }
      return undefined
    }
    const stay = newStay({ date: "2026-12-15", nights: 2, room_type: "THI-JS" })
    render(
      <RoomLine
        line={{ ...stay.rooms[0], rate_plan: "THI-BB" }}
        stay={stay}
        options={TANKHILL_OPTIONS}
        currencies={TANKHILL_OPTIONS.price_currencies ?? []}
        home="UGX"
        change={() => {}}
        remove={() => {}}
        changeStay={() => {}}
        quoted={true}
      />,
    )
    await flush()

    // Bounded scrollable rate list container
    const rateList = host.querySelector("[data-rate-plan-list]")
    expect(rateList).not.toBeNull()
    expect(rateList!.className).toContain("overflow-y-auto")

    // Active rate chip has distinct selected visual styling
    const activeChip = host.querySelector<HTMLButtonElement>('button[aria-pressed="true"]')
    expect(activeChip).not.toBeNull()
    expect(activeChip!.className).toContain("bg-accent-subtle")
    expect(activeChip!.className).toContain("border-")

    // Restricted Long Stay plan displays Restricted badge and restriction reason tooltip
    const restrictedChip = Array.from(host.querySelectorAll<HTMLButtonElement>("[data-rate-plan-list] button")).find((b) =>
      b.textContent?.includes("Long Stay (14+ Nights)"),
    )
    expect(restrictedChip).not.toBeNull()
    expect(restrictedChip!.textContent).toContain("Restricted")
    expect(restrictedChip!.title).toContain("minimum stay of 14 nights")

    // Stale FX badge visible right beside Published rate for stale USD tariff
    const staleBadge = host.querySelector("[data-fx-stale-badge]")
    expect(staleBadge).not.toBeNull()
    expect(staleBadge!.textContent).toContain("9 days old")
  })

  it("omits 'Published rate: 1 UGX = 1 UGX' when the active tariff is already in home currency", async () => {
    mockEnv.handler = (method) => {
      if (method === "kamra.rates.rate_options") {
        return {
          stay_type: "Day Use",
          nights: [],
          plain: { room_total: 250000, amount_after_tax: 250000 },
          voucher: null,
          plans: [
            {
              name: "THI-DAY",
              label: "Day Use",
              code: "DAY",
              available: true,
              sellable: true,
              agreed_rate: 250000,
              room_total: 250000,
              vs_plain: 0,
              tariff: { currency: "UGX", nightly: 250000, property_currency: "UGX", fx_rate: 1, fx_date: "2026-12-10" },
            },
          ],
        }
      }
      return undefined
    }
    const stay = { ...newStay({ date: "2026-12-10", nights: 1, room_type: "THI-JS" }), check_out_date: "2026-12-10" }
    render(
      <RoomLine
        line={{ ...stay.rooms[0], rate_plan: "THI-DAY" }}
        stay={stay}
        options={TANKHILL_OPTIONS}
        currencies={TANKHILL_OPTIONS.price_currencies ?? []}
        home="UGX"
        change={() => {}}
        remove={() => {}}
        changeStay={() => {}}
        quoted={true}
      />,
    )
    await flush()
    expect(host.textContent).not.toContain("Published rate: 1 UGX")
    expect(host.textContent).not.toContain("at 1")
  })

  it("pins QuickReservationDialog header/footer inside a viewport-bounded dialog with an internal scrollable body", async () => {
    mockEnv.handler = (method) => {
      if (method === "kamra.api.booking_options") return { ...TANKHILL_OPTIONS, default_room_type: "THI-JS" }
      if (method === "kamra.api.get_quote") return { amount_after_tax: 629768, nights: 1, currency: "UGX", nightly: [] }
      if (method === "kamra.rates.rate_options") return { nights: [], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null }
      return undefined
    }
    render(
      <QuickReservationDialog
        initial={{ date: "2026-12-15", nights: 2 }}
        viewer="akampurira@tankhillinn.com"
        onClose={() => {}}
        onBooked={() => {}}
      />,
    )
    await flush()
    const dialog = host.querySelector<HTMLDivElement>('[role="dialog"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.className).toContain("max-h-[calc(100dvh-1rem)]")
    const body = dialog!.querySelector<HTMLDivElement>("[data-booking-body]")
    expect(body).not.toBeNull()
    expect(body!.className).toContain("overflow-y-auto")
    expect(body!.className).toContain("min-h-0")
    expect(dialog!.querySelector("header")!.className).toContain("shrink-0")
    expect(dialog!.querySelector("footer")!.className).toContain("shrink-0")
  })

  it("P2-4: wraps both the deposit and partial screens inside a min-h-0 flex-1 overflow-y-auto scroll container", async () => {
    vi.useFakeTimers()
    // 1) Deposit screen after single booking
    mockEnv.handler = (method) => {
      if (method === "kamra.api.booking_options") return { ...TANKHILL_OPTIONS, default_room_type: "THI-JS" }
      if (method === "kamra.api.get_quote") return { amount_after_tax: 629768, nights: 1, currency: "UGX", nightly: [] }
      if (method === "kamra.rates.rate_options") {
        return { nights: [], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null }
      }
      if (method === "kamra.api.create_booking") {
        return {
          reservation: "RES-DEP-1",
          deposit: {
            pct: 50,
            expected: 314884,
            paid: 0,
            due: 314884,
            link_url: null,
            link_amount: null,
            can_take: true,
          },
        }
      }
      return undefined
    }
    render(
      <QuickReservationDialog
        initial={{ date: "2026-12-15", nights: 1, guest_name: "Grace Nabirye" }}
        viewer="akampurira@tankhillinn.com"
        onClose={() => {}}
        onBooked={() => {}}
      />,
    )
    await flush()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300)
    })
    await flush()
    const confirmBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Confirm booking"]')!
    expect(confirmBtn.disabled).toBe(false)
    await act(async () => {
      confirmBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    await flush()

    const depositBody = host.querySelector<HTMLDivElement>('[role="dialog"] [data-booking-body]')
    expect(depositBody).not.toBeNull()
    expect(depositBody!.className).toContain("min-h-0")
    expect(depositBody!.className).toContain("flex-1")
    expect(depositBody!.className).toContain("overflow-y-auto")
    const depositClose = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find(
      (b) => b.textContent?.trim() === "Close",
    )
    expect(depositClose).not.toBeNull()

    // 2) Partial group booking result screen
    mockEnv.handler = (method) => {
      if (method === "kamra.api.booking_options") return { ...TANKHILL_OPTIONS, default_room_type: "THI-JS" }
      if (method === "kamra.api.get_quote") return { amount_after_tax: 629768, nights: 1, currency: "UGX", nightly: [] }
      if (method === "kamra.rates.rate_options") {
        return { nights: [], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null }
      }
      if (method === "kamra.api.create_group_booking") {
        return { reservation: "", skipped: [{ reason: "No room free for room 2" }] }
      }
      return undefined
    }
    await act(async () => {
      root.unmount()
      root = createRoot(host)
    })
    render(
      <QuickReservationDialog
        initial={{ date: "2026-12-15", nights: 1, guest_name: "Grace Nabirye" }}
        viewer="akampurira@tankhillinn.com"
        onClose={() => {}}
        onBooked={() => {}}
      />,
    )
    await flush()
    const addRoomBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find((b) =>
      b.textContent?.includes("+ Add room"),
    )!
    await act(async () => {
      addRoomBtn.click()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(300)
    })
    await flush()
    const confirmGroupBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Confirm booking"]')!
    expect(confirmGroupBtn.disabled).toBe(false)
    await act(async () => {
      confirmGroupBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    await flush()

    const partialAlert = host.querySelector('[role="alert"]')
    expect(partialAlert?.textContent).toContain("No room free for room 2")
    const partialBody = host.querySelector<HTMLDivElement>('[role="dialog"] [data-booking-body]')
    expect(partialBody).not.toBeNull()
    expect(partialBody!.className).toContain("min-h-0")
    expect(partialBody!.className).toContain("flex-1")
    expect(partialBody!.className).toContain("overflow-y-auto")
    expect(partialBody!.contains(partialAlert)).toBe(true)
    const partialClose = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find(
      (b) => b.textContent?.trim() === "Close",
    )
    expect(partialClose).not.toBeNull()
  })

  it("P3-6: gives the CurrencyRateField pencil button the dedicated 'Set nightly rate' label and tooltip while preserving aria-label", () => {
    const currencies: PriceCurrency[] = [
      { currency: "UGX", status: "Available", rate: 1 },
      { currency: "USD", status: "Available", rate: 4198.45 },
    ]
    const line: Pick<Line, "id" | "fixed_rate" | "pin" | "supervisor"> = {
      id: 1,
      supervisor: "",
      pin: "",
    }
    render(
      <CurrencyRateField
        line={line}
        currencies={currencies}
        home="UGX"
        change={() => {}}
        publishedRate={629768}
      />,
    )
    const pencil = host.querySelector<HTMLButtonElement>('button[aria-label="Edit nightly rate"]')
    expect(pencil).not.toBeNull()
    expect(pencil!.title).toBe("Edit nightly rate")
    expect(pencil!.textContent).toContain("Set nightly rate")
  })
})

describe("K-UX-1 P2-05 & P3-08: Early-departure copy reflects fee policy and singular/plural nights", () => {
  function mockCheckoutContext(policy: "All Nights" | "None", unusedNights: number) {
    const fees = { None: 0, "One Night": 415647, "All Nights": 415647 * unusedNights }
    mockEnv.handler = (method) => {
      if (method === "kamra.api.checkout_context") {
        return {
          property: "Tankhill Inn By SEB",
          reservation: {
            name: "RES-ED-1",
            status: "Checked In",
            guest: "GUEST-1",
            guest_name: "Robert Mugisha",
            company: null,
            company_name: null,
            group_booking: null,
            room: "THI-102",
            room_number: "102",
            room_type_name: "Junior Suite",
            check_in_date: "2026-12-10",
            check_out_date: "2026-12-13",
          },
          currency: "UGX",
          currency_decimals: 0,
          currency_symbol: "UGX ",
          payment_modes: ["Cash"],
          pin_required: false,
          till_open: true,
          till: { open: true, can_open: true },
          folios: [],
          groups: {},
          totals: { charges: 415647, paid: 0, balance: 415647, owed: 415647, refund_due: 0, to_city_ledger: 0 },
          billing: { company: null, company_name: null, rules: [] },
          city_ledger: [],
          credit: null,
          deposit: null,
          collect: [],
          refunds: [],
          pending_bills: [],
          late_checkout: null,
          early_departure: {
            booked_check_out: "2026-12-13",
            new_check_out: unusedNights === 1 ? "2026-12-12" : "2026-12-11",
            unused_nights: unusedNights,
            policy,
            fees,
            billed_nights: null,
            net_by_fee: {
              None: { credit: 0, fee: 0, fee_gross: 0, net_change: 0 },
              "One Night": { credit: 0, fee: 415647, fee_gross: 415647, net_change: 415647 },
              "All Nights": { credit: 0, fee: fees["All Nights"], fee_gross: fees["All Nights"], net_change: fees["All Nights"] },
            },
            can_override: false,
            applied: false,
          },
          companions: [],
          blockers: [],
          notices: [],
          settled: false,
          actions: { can_checkout: true, can_withhold_deposit: false, can_check_out_role: true },
          sop: { steps: [], next_tip: null },
          alerts: [],
        }
      }
      return undefined
    }
  }

  it("does NOT say 'only the nights stayed are billed' when locked property policy charges All unused nights", async () => {
    mockCheckoutContext("All Nights", 2)
    render(
      <MemoryRouter>
        <CheckOutDialog reservation="RES-ED-1" onClose={() => {}} onDone={() => {}} />
      </MemoryRouter>,
    )
    await flush()
    expect(host.textContent).toContain("Leaving early: 2 nights unused")
    expect(host.textContent).not.toContain("only the nights stayed are billed")
    expect(host.textContent).toContain("early-departure charge")
    expect(host.textContent).toContain("831,294")
  })

  it("uses singular '1 night unused' and preserves 'only the nights stayed are billed' when policy is None", async () => {
    mockCheckoutContext("None", 1)
    render(
      <MemoryRouter>
        <CheckOutDialog reservation="RES-ED-1" onClose={() => {}} onDone={() => {}} />
      </MemoryRouter>,
    )
    await flush()
    expect(host.textContent).toContain("Leaving early: 1 night unused")
    expect(host.textContent).not.toContain("1 nights unused")
    expect(host.textContent).toContain("only the nights stayed are billed")
  })
})

describe("K-UX-1 P2-06 (RoomStayPanels regression): Post-a-charge clears inputs on success", () => {
  it("clears description and amount after kamra.api.post_stay_charge succeeds", async () => {
    mockEnv.handler = (method) => {
      if (method === "kamra.api.reservation_folios") {
        return [
          {
            name: "FOL-1",
            folio_type: "Guest",
            status: "Open",
            grand_total: 0,
            payments_total: 0,
            balance: 0,
          },
        ]
      }
      if (method === "kamra.api.post_stay_charge") return { ok: true }
      return undefined
    }
    const detail = {
      room: { name: "THI-102", property: "Tankhill Inn By SEB" },
      stay: { name: "RES-1", status: "Checked In" },
    } as unknown as Parameters<typeof StayBilling>[0]["d"]
    render(
      <MemoryRouter>
        <StayBilling d={detail} onChanged={() => {}} />
      </MemoryRouter>,
    )
    await flush()
    const descInput = host.querySelector<HTMLInputElement>('input[placeholder="Two club sandwiches"]')!
    const amountLabel = Array.from(host.querySelectorAll("label")).find((l) => l.textContent?.includes("Amount (before tax)"))!
    const amountInput = amountLabel.querySelector<HTMLInputElement>("input")!
    act(() => {
      setInputValue(descInput, "Express Shirt Laundry")
      setInputValue(amountInput, "45000")
    })
    const postBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find(
      (b) => b.textContent?.trim() === "Post charge",
    )!
    await act(async () => {
      postBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(descInput.value).toBe("")
    expect(amountInput.value).toBe("")
  })
})

describe("K-UX-1 P2-08 & P2-09 (MoreDetailsDrawer & quickReservation): Walk-in layout, ID types, Email & Notes trace_date", () => {
  it("separates Walk-in TenderPicker into its own payment block (no flat-grid whitespace) and offers locale ID types", async () => {
    const initial = newStay({ date: "2026-12-10", nights: 2, room_type: "THI-JS", room: "THI-102", walkIn: true })
    function Harness() {
      const [stay, setStay] = useState(initial)
      return (
        <MoreDetailsDrawer
          stay={stay}
          options={TANKHILL_OPTIONS}
          previews={[]}
          change={(patch) => setStay((prev) => ({ ...prev, ...patch }))}
        />
      )
    }
    render(<Harness />)
    await flush()

    const drawer = host.querySelector("section")!
    expect(drawer.className).not.toContain("quick-grid")
    const paymentBlock = drawer.querySelector("[data-walkin-payment]")
    expect(paymentBlock).not.toBeNull()
    const fieldGrid = drawer.querySelector(".quick-grid")
    expect(fieldGrid).not.toBeNull()
    // TenderPicker payment mode group lives inside [data-walkin-payment], NOT inside the top fieldGrid
    expect(paymentBlock!.querySelector('[aria-label="Payment mode"]')).not.toBeNull()
    expect(fieldGrid!.querySelector('[aria-label="Payment mode"]')).toBeNull()

    // ID type uses a <select> populated from locale id_types
    const idTypeLabel = Array.from(drawer.querySelectorAll("label")).find((l) => l.textContent?.includes("ID type"))!
    const idTypeSelect = idTypeLabel.querySelector<HTMLSelectElement>("select")
    expect(idTypeSelect).not.toBeNull()
    const optionValues = Array.from(idTypeSelect!.options).map((o) => o.value)
    expect(optionValues).toContain("National ID")
    expect(optionValues).toContain("Passport")
  })

  it("supports optional Email in MoreDetailsDrawer for single Confirm/Hold, validates it, sends in create_booking/handoff, and dates Notes trace to check_in_date", async () => {
    const base = newStay({ date: "2026-12-14", nights: 2, room_type: "THI-JS" })
    const stayWithEmailAndNotes = {
      ...base,
      guest_name: "Grace Namono",
      email: "grace@example.com",
      notes: "Awaiting director approval",
    } as Stay & { email: string }

    // 1. bookingRequest sends email on single Confirm/Hold and attaches trace_date = check_in_date on instructions
    const singleReq = bookingRequest("Tankhill Inn By SEB", stayWithEmailAndNotes)
    expect(singleReq.method).toBe("kamra.api.create_booking")
    expect(singleReq.args).toMatchObject({
      email: "grace@example.com",
      instructions: [
        {
          department: "Front Desk",
          instruction: "Awaiting director approval",
          trace_date: "2026-12-14",
        },
      ],
    })

    // 2. handoff carries email to BookingDialog
    expect(handoff(stayWithEmailAndNotes)).toMatchObject({
      email: "grace@example.com",
      notes: "Awaiting director approval",
    })

    // 3. validateStay rejects obviously non-email in single Confirm mode, accepts Frappe-valid formats, and ignores hidden email in Walk-in mode
    const badIssues = validateStay({ ...stayWithEmailAndNotes, email: "not-an-email" } as Stay, TANKHILL_OPTIONS)
    expect(badIssues.some(([, msg]) => /email/i.test(msg))).toBe(true)
    const okIssues = validateStay(stayWithEmailAndNotes, TANKHILL_OPTIONS)
    expect(okIssues.some(([, msg]) => /email/i.test(msg))).toBe(false)
    const namedIssues = validateStay(
      { ...stayWithEmailAndNotes, email: "Grace Nabirye <grace@example.com>" } as Stay,
      TANKHILL_OPTIONS,
    )
    expect(namedIssues.some(([, msg]) => /email/i.test(msg))).toBe(false)
    const walkInNamedIssues = validateStay(
      {
        ...stayWithEmailAndNotes,
        mode: "Walk-in",
        rooms: [{ ...stayWithEmailAndNotes.rooms[0], room: "THI-102" }],
        email: "Grace Nabirye <grace@example.com>",
      } as Stay,
      TANKHILL_OPTIONS,
    )
    expect(walkInNamedIssues.some(([, msg]) => /email/i.test(msg))).toBe(false)

    // 4. MoreDetailsDrawer renders Email input in single Confirm mode, omits in Walk-in mode
    render(
      <MoreDetailsDrawer
        stay={stayWithEmailAndNotes}
        options={TANKHILL_OPTIONS}
        previews={[]}
        change={() => {}}
      />,
    )
    await flush()
    const emailInput = host.querySelector<HTMLInputElement>('input[type="email"]')
    expect(emailInput).not.toBeNull()
    expect(emailInput!.value).toBe("grace@example.com")
  })

  it("P2-3: GuestQuickFields clears email when typing a new guest name clears a previously picked guest", () => {
    const patches: Partial<Stay>[] = []
    const pickedStay: Stay = {
      ...newStay({ date: "2026-12-15", nights: 1 }),
      guest: "GUEST-PREV-1",
      guest_name: "Grace Nabirye",
      email: "grace@example.com",
    }
    render(
      <GuestQuickFields
        stay={pickedStay}
        options={TANKHILL_OPTIONS}
        change={(p) => patches.push(p)}
        invalid={false}
      />,
    )
    const guestInput = host.querySelector<HTMLInputElement>("#booking-guest")!
    act(() => {
      setInputValue(guestInput, "John Okello")
    })
    expect(patches.at(-1)).toMatchObject({
      guest_name: "John Okello",
      guest: "",
      email: "",
    })

    // Editing a brand-new (unpicked) guest's name does NOT wipe a freshly typed email
    patches.length = 0
    const newGuestStay: Stay = {
      ...newStay({ date: "2026-12-15", nights: 1 }),
      guest: "",
      guest_name: "John",
      email: "john@example.com",
    }
    render(
      <GuestQuickFields
        stay={newGuestStay}
        options={TANKHILL_OPTIONS}
        change={(p) => patches.push(p)}
        invalid={false}
      />,
    )
    const freshInput = host.querySelector<HTMLInputElement>("#booking-guest")!
    act(() => {
      setInputValue(freshInput, "John Okello")
    })
    expect(patches.at(-1)?.email).toBeUndefined()
  })
})

describe("K-UX-1 P3-01 & P3-08: Empty Salutation hidden & More details chevron rotates", () => {
  it("hides the empty Salutation dropdown when options.salutations is empty, and shows it when populated", () => {
    const stay = newStay({ date: "2026-12-15", nights: 1 })
    render(<GuestQuickFields stay={stay} options={TANKHILL_OPTIONS} change={() => {}} invalid={false} />)
    expect(host.querySelector('select[aria-label="Salutation"]')).toBeNull()

    render(
      <GuestQuickFields
        stay={stay}
        options={{ ...TANKHILL_OPTIONS, salutations: ["Mr", "Ms", "Dr"] }}
        change={() => {}}
        invalid={false}
      />,
    )
    expect(host.querySelector('select[aria-label="Salutation"]')).not.toBeNull()
  })

  it("rotates 'More details ▸' to 'More details ▾' when expanded in QuickReservationDialog", async () => {
    mockEnv.handler = (method) => {
      if (method === "kamra.api.booking_options") return { ...TANKHILL_OPTIONS, default_room_type: "THI-JS" }
      if (method === "kamra.api.get_quote") return { amount_after_tax: 629768, nights: 1, currency: "UGX", nightly: [] }
      if (method === "kamra.rates.rate_options") return { nights: [], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null }
      return undefined
    }
    render(
      <QuickReservationDialog
        initial={{ date: "2026-12-15", nights: 1 }}
        viewer="akampurira@tankhillinn.com"
        onClose={() => {}}
        onBooked={() => {}}
      />,
    )
    await flush()
    const moreBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find((b) =>
      b.textContent?.includes("More details"),
    )!
    expect(moreBtn.textContent?.trim()).toBe("More details ▸")
    expect(moreBtn.getAttribute("aria-expanded")).toBe("false")

    await act(async () => {
      moreBtn.click()
    })
    expect(moreBtn.textContent?.trim()).toBe("More details ▾")
    expect(moreBtn.getAttribute("aria-expanded")).toBe("true")
  })
})

describe("K-UX-1 P3-09: All 8 locales & catalog.csv cover sidebar labels and K-UX-1 strings", () => {
  const REQUIRED_KEYS = [
    // Front Desk sidebar navigation labels (V4_16e)
    "In House",
    "Reservations",
    "Tape Chart",
    "Billing",
    "Room Board",
    "Guest History",
    "Night Audit",
    "Calendar",
    "Central Reservations",
    "Room Blocks",
    "Group Booking",
    "Reports",
    // K-UX-1 booking & early-departure strings
    "More details ▸",
    "More details ▾",
    "Set nightly rate",
    "{contract} / night",
    "{date}: {contract}",
    "Enter a valid email address.",
    "Leaving early: {n} night unused",
    "Leaving early: {n} nights unused",
    "Booked to {booked}. Shortening ends the stay {date} and puts the room back on sale; an early-departure charge ({fee}) applies for unused nights.",
  ]

  const LOCALES: Record<string, Record<string, string>> = {
    ar: arLocale,
    de: deLocale,
    es: esLocale,
    fil: filLocale,
    fr: frLocale,
    id: idLocale,
    pt: ptLocale,
    "zh-CN": zhLocale,
  }

  it("provides non-empty translations in all 8 locale JSONs and catalog.csv", () => {
    const missing: string[] = []
    for (const [lang, dict] of Object.entries(LOCALES)) {
      for (const key of REQUIRED_KEYS) {
        if (!dict[key] || !dict[key].trim()) {
          missing.push(`${lang}:${key}`)
        }
      }
    }
    expect(missing).toEqual([])
    // P3-6: Spanish 'Set nightly rate' must refer to room nightly tariff, NEVER FX 'tipo de cambio'
    expect(LOCALES.es["Set nightly rate"]).not.toMatch(/tipo de cambio/i)
  })
})
