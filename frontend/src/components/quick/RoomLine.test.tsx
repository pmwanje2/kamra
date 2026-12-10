// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import type { TaxBasis } from "../../lib/api"
import type { Line, Options, Preview, PriceCurrency, QuickQuote, Stay } from "../../lib/quickReservation"
import { BookingDialog } from "../BookingDialog"
import RoomLine from "./RoomLine"

const { callMock, localeState } = vi.hoisted(() => ({
  callMock: vi.fn(),
  localeState: {
    locale: "en-UG",
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    currency_decimals: { UGX: 0, USD: 2, GBP: 2, EUR: 2 },
    rates_include_tax: true as boolean | undefined,
    tax_basis: null as TaxBasis | null,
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
    call: (method: string, params?: Record<string, unknown>) => callMock(method, params),
    getCurrentProperty: () => "Tankhill Inn",
  }
})

vi.mock("../../lib/money", async (original) => {
  const money = await original<typeof import("../../lib/money")>()
  const locale = () => localeState
  return { ...money, locale, useLocale: locale }
})

const CURRENCIES: PriceCurrency[] = [
  { currency: "UGX", status: "Available", rate: 1 },
  { currency: "USD", status: "Available", rate: 4198.45 },
  { currency: "GBP", status: "Available", rate: 5434.78 },
]

function makeStay(line: Line): Stay {
  return {
    mode: "Confirm",
    check_in_date: "2026-12-10",
    check_out_date: "2026-12-11",
    check_in_time: "14:00",
    check_out_time: "11:00",
    rooms: [line],
    status: "Confirmed",
    source: "",
    guest: "",
    guest_name: "",
    salutation: "",
    phone: "",
    compSupervisor: "",
    compPin: "",
    staff_beneficiary: "",
    vip: false,
    company: "",
    travel_agent: "",
    group_name: "",
    notes: "",
    market_segment: "",
    eta: "",
    id_number: "",
    id_type: "",
    payment_mode: "",
    payment_amount: 0,
    currency: "",
    quote_id: "",
    discount_value: 0,
    discount_reason: "",
  }
}

function makeOptions(overrides: Partial<Options> = {}): Options {
  return {
    room_types: [
      { name: "STD", room_type_name: "Standard", base_price: 629768, adults_capacity: 2, children_capacity: 1 },
    ],
    meal_plans: [],
    rate_plans: [{ name: "BAR", rate_plan_name: "Best Available", code: "BAR" }],
    companies: [],
    travel_agents: [],
    experiences: [],
    price_currencies: CURRENCIES,
    rates_include_tax: true,
    fixed_rate_reason_codes: [
      { name: "RATE-PROMO", code: "RATE-PROMO", description: "Promotion", requires_supervisor: 0 },
    ],
    property: {
      business_date: "2026-12-10",
      local_datetime: "2026-12-10T10:00:00",
      sell_message: null,
      free_cancel_days: 0,
      cancellation_fee: "None",
      no_show_charge: "None",
      deposit_pct: 0,
      country: "Uganda",
      pets_allowed: 0,
      pet_charge: 0,
      pet_charge_basis: "Per stay",
      checkin_time: "14:00",
      checkout_time: "11:00",
    },
    ...overrides,
  }
}

function setSelectValue(select: HTMLSelectElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
  setter.call(select, value)
  select.dispatchEvent(new Event("change", { bubbles: true }))
}

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  localeState.rates_include_tax = true
  localeState.tax_basis = null
  callMock.mockImplementation(async (method: string) => {
    if (method === "kamra.rates.rate_options") {
      return { nights: [{ date: "2026-12-10", bar: 629768, after_season: 629768, rate: 629768, season: null, demand: null, occupancy: 0 }], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null, tax_inclusive: true }
    }
    if (method === "kamra.api.available_rooms") return []
    return {}
  })
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

const settle = () => act(() => new Promise((r) => setTimeout(r, 15)))

it("P2-2: real RoomLine renders pre-Pencil 'Published: USD 150.00' preview from live quote without any fake harness prop", async () => {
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
        stay={makeStay(line)}
        options={makeOptions()}
        currencies={CURRENCIES}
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
        stay={makeStay(initialLine)}
        options={makeOptions({ room_types: [{ name: "STD", room_type_name: "Standard", base_price: 0, adults_capacity: 2, children_capacity: 1 }] })}
        currencies={CURRENCIES}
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
  localeState.tax_basis = null
  await act(async () =>
    root.render(
      <RoomLine
        line={initialLine}
        stay={makeStay(initialLine)}
        options={makeOptions({ tax_basis: { label: "VAT", rate: 18, inclusive: true, determined: true } })}
        currencies={CURRENCIES}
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
        stay={makeStay(initialLine)}
        options={makeOptions({
          rates_include_tax: true,
          tax_basis: { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 },
        })}
        currencies={CURRENCIES}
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
        stay={makeStay(line)}
        options={makeOptions()}
        currencies={CURRENCIES}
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
      return makeOptions({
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
    if (method === "kamra.rates.rate_options") {
      return { nights: [{ date: "2026-12-10", bar: 629768, after_season: 629768, rate: 629768, season: null, demand: null, occupancy: 0 }], plans: [], plain: { room_total: 629768, amount_after_tax: 629768 }, voucher: null, tax_inclusive: true }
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
