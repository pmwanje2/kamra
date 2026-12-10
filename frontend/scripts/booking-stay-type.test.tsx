// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { expect, it, vi } from "vitest"
import { BookingDialog } from "../src/components/BookingDialog"

// Round 6 (OPERA Cloud / SAP S/4HANA parity): the booking dialog's Rate Options show the company's own
// tariff, as the quote below them does (OPERA Rate Query with a Company, SAP PR02 A305), and say how
// each plan fixes its exchange rate and what it derives from.
const { rpc } = vi.hoisted(() => {
  // Node's own localStorage stub hides jsdom's; the real api module reads it on import.
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: jsdom.window.localStorage })
  return { rpc: vi.fn() }
})
vi.mock("../src/lib/api", async (original) => ({
  ...await original<typeof import("../src/lib/api")>(),
  call: (method: string, params: unknown) => rpc(method, params),
  getBookingOptions: () => rpc("kamra.api.booking_options", {}),
  getQuote: (params: unknown) => rpc("kamra.api.get_quote", params),
  getCurrentProperty: () => "Test Hotel",
  frappeFetch: async (path: string) => ({ data: path.includes("?") ? [] : {} }),
  serverError: (error: Error) => error.message,
}))
vi.mock("../src/lib/auth", () => ({ useAuth: () => ({ status: "authed", roles: ["Front Desk"] }) }))

it("switches the picker and announces the fitting plan when stay type changes", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  const catalog = [{ name: "DAY", rate_plan_name: "Day pass", stay_type: "Day Use" },
    { name: "BAR", rate_plan_name: "Flexible night", stay_type: "Overnight" }]
  rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
    if (method === "kamra.api.property_locale") return { locale: "en", currency: "USD", payment_modes: ["Cash"] }
    if (method === "kamra.api.booking_options") return { room_types: [{ name: "Room", room_type_name: "Room",
      base_price: 100, adults_capacity: 2 }], rate_plans: catalog, default_plan: "BAR", rate_plan_required: true,
      companies: [], experiences: [], travel_agents: [], meal_plans: [], ota_channels: [], property: {} }
    if (method === "kamra.rates.rate_options") {
      const row = catalog[args.check_in_date === args.check_out_date ? 0 : 1]
      return { default_plan: row.name, stay_type: row.stay_type, plans: [{ ...row, label: row.rate_plan_name,
        sellable: true, available: true, vs_plain: 0, room_total: 100 }], nights: [], plain: { room_total: 100 } }
    }
    if (method === "kamra.api.get_quote") return { nightly: [], nights: 1, room_total: 100, meal_total: 0, tax_amount: 0, discount: 0, amount_before_tax: 100, amount_after_tax: 100, currency: "USD" }
    return []
  })
  try {
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Room",
      stays: 1 }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    const picker = () => host.querySelector<HTMLSelectElement>("#booking-rate-plan")!
    await vi.waitFor(async () => {
      await act(() => new Promise(resolve => setTimeout(resolve, 25)))
      expect(picker().value).toBe("BAR")
      expect(Array.from(picker().options, o => o.value)).not.toContain("DAY")
    })
    await act(async () => Array.from(host.querySelectorAll<HTMLButtonElement>('[role="radio"]'))
      .find(b => b.textContent === "Day use")!.click())
    await vi.waitFor(async () => {
      await act(() => new Promise(resolve => setTimeout(resolve, 25)))
      expect(picker().value).toBe("DAY")
      expect(host.textContent).toContain("Rate plan changed to Day pass")
      expect(Array.from(picker().options, o => o.value)).not.toContain("BAR")
    }, { timeout: 3000 })
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
}, 15_000)

it("offers stay controls and shows flat billing while storing Nightly", async () => {
  const { ratePlansConfig } = await import("../src/screens/configs")
  const fields = ratePlansConfig.form!
  expect(fields.find(f => f.field === "stay_type")?.default).toBe("Overnight")
  expect(fields.map(f => f.field)).toEqual(expect.arrayContaining(["min_stay_through", "max_stay_through"]))
  expect(fields.find(f => f.field === "billing_basis")).toMatchObject({
    options: ["Nightly", "Hourly", "Block"], optionLabels: { Nightly: "Flat (per night or per day)" },
  })
})

it("gives French-speaking staff the flat billing label and restriction actions", async () => {
  const { default: fr } = await import("../src/i18n/locales/fr.json")
  expect(fr).toHaveProperty("Flat (per night or per day)", "Forfait (par nuit ou par jour)")
  expect(fr).toHaveProperty("Book with override", "Réserver avec dérogation")
})

it("translates stay types and restriction actions in every desk locale", () => {
  const dictionaries = import.meta.glob<Record<string, string>>("../src/i18n/locales/*.json", { eager: true, import: "default" })
  for (const [locale, text] of Object.entries(dictionaries)) {
    for (const key of ["Day Use", "Overnight", "Book with override", "Show closed rates ({count})", "Minimum stay through"]) {
      expect(text[key], locale + " " + key).toBeTruthy()
    }
  }
})

it("P2-1: opens in Day use mode preserving handed-over times and rate plan when initial.nights === 0", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  const catalog = [
    { name: "BAR", rate_plan_name: "Flexible night", is_default: 1, stay_type: "Overnight" },
    { name: "DAY", rate_plan_name: "Day pass", stay_type: "Day Use" },
    { name: "DAY-BLK", rate_plan_name: "Afternoon block", stay_type: "Day Use" },
  ]
  const quoteCalls: Record<string, unknown>[] = []
  rpc.mockReset()
  rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
    if (method === "kamra.api.property_locale") return { locale: "en", currency: "USD", payment_modes: ["Cash"] }
    if (method === "kamra.api.booking_options") {
      return {
        room_types: [{ name: "Room", room_type_name: "Room", base_price: 100, adults_capacity: 2 }],
        rate_plans: catalog,
        default_plan: "BAR",
        default_rate_plan: "BAR",
        default_plan_by_stay_type: { overnight: "BAR", day_use: null },
        rate_plan_required: true,
        companies: [],
        experiences: [],
        travel_agents: [],
        meal_plans: [],
        ota_channels: [],
        property: { checkin_time: "14:00", checkout_time: "11:00" },
      }
    }
    if (method === "kamra.rates.rate_options") {
      const sameDay = args.check_in_date === args.check_out_date
      const matching = sameDay ? catalog.slice(1) : catalog.slice(0, 1)
      return {
        default_plan: matching[0].name,
        stay_type: sameDay ? "Day Use" : "Overnight",
        plans: matching.map((row) => ({
          ...row,
          label: row.rate_plan_name,
          sellable: true,
          available: true,
          vs_plain: 0,
          room_total: sameDay ? 60 : 100,
        })),
        nights: [],
        plain: { room_total: sameDay ? 60 : 100 },
      }
    }
    if (method === "kamra.api.get_quote") {
      quoteCalls.push(args)
      return {
        nightly: [{ date: args.check_in_date, rate: 60 }],
        nights: args.check_in_date === args.check_out_date ? 0 : 1,
        room_total: 60,
        meal_total: 0,
        tax_amount: 0,
        discount: 0,
        amount_before_tax: 60,
        amount_after_tax: 60,
        currency: "USD",
      }
    }
    return []
  })
  try {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <BookingDialog
            initial={{
              room_type: "Room",
              date: "2030-03-10",
              nights: 0,
              rate_plan: "DAY-BLK",
              check_in_time: "09:30",
              check_out_time: "16:00",
            }}
            onClose={() => {}}
            onBooked={() => {}}
          />
        </MemoryRouter>,
      ),
    )

    const radios = () => Array.from(host.querySelectorAll<HTMLButtonElement>('[role="radio"]'))
    const dayUseRadio = () => radios().find((b) => b.textContent === "Day use")
    const overnightRadio = () => radios().find((b) => b.textContent === "Overnight")
    expect(dayUseRadio()?.getAttribute("aria-checked")).toBe("true")
    expect(overnightRadio()?.getAttribute("aria-checked")).toBe("false")

    const fromInput = host.querySelector<HTMLInputElement>('input[aria-label="From"]')
    const toInput = host.querySelector<HTMLInputElement>('input[aria-label="To"]')
    expect(fromInput?.value).toBe("09:30")
    expect(toInput?.value).toBe("16:00")

    await vi.waitFor(
      async () => {
        await act(() => new Promise((resolve) => setTimeout(resolve, 25)))
        expect(
          quoteCalls.some(
            (q) =>
              q.check_in_date === "2030-03-10" &&
              q.check_out_date === "2030-03-10" &&
              q.check_in_time === "09:30" &&
              q.check_out_time === "16:00" &&
              q.rate_plan === "DAY-BLK",
          ),
        ).toBe(true)
      },
      { timeout: 3000 },
    )
    expect(host.querySelector<HTMLSelectElement>("#booking-rate-plan")?.value).toBe("DAY-BLK")
    expect(quoteCalls.every((q) => q.check_out_date === "2030-03-10")).toBe(true)

    // Switching back to Overnight restores a valid >= 1 night stay
    await act(async () => overnightRadio()!.click())
    const nightsInput = Array.from(host.querySelectorAll<HTMLLabelElement>("label"))
      .find((el) => el.textContent?.includes("Nights"))
      ?.querySelector<HTMLInputElement>('input[type="number"]')
    expect(nightsInput?.value).toBe("1")
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
}, 15_000)

it("R2 P2: overnight handoff with default rate_plan still switches to a company's negotiated plan", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  const host = document.createElement("div")
  document.body.append(host)
  const root = createRoot(host)
  const catalog = [
    { name: "BAR", rate_plan_name: "Flexible night", is_default: 1, stay_type: "Overnight" },
    { name: "CORP", rate_plan_name: "Corporate rate", stay_type: "Overnight" },
  ]
  const quoteCalls: Record<string, unknown>[] = []
  rpc.mockReset()
  rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
    if (method === "kamra.api.property_locale") return { locale: "en", currency: "USD", payment_modes: ["Cash"] }
    if (method === "kamra.api.booking_options") {
      return {
        room_types: [{ name: "Room", room_type_name: "Room", base_price: 100, adults_capacity: 2 }],
        rate_plans: catalog,
        default_plan: "BAR",
        default_rate_plan: "BAR",
        default_plan_by_stay_type: { overnight: "BAR", day_use: null },
        rate_plan_required: true,
        companies: [{ name: "ACME", company_name: "Acme Corp", negotiated_rate_plan: "CORP" }],
        experiences: [],
        travel_agents: [],
        meal_plans: [],
        ota_channels: [],
        property: { checkin_time: "14:00", checkout_time: "11:00" },
      }
    }
    if (method === "kamra.rates.rate_options") {
      const preferred = args.company === "ACME" ? "CORP" : "BAR"
      return {
        default_plan: preferred,
        stay_type: "Overnight",
        plans: catalog.map((row) => ({
          ...row,
          label: row.rate_plan_name,
          sellable: true,
          available: true,
          vs_plain: 0,
          room_total: row.name === "CORP" ? 80 : 100,
        })),
        nights: [],
        plain: { room_total: 100 },
      }
    }
    if (method === "kamra.api.get_quote") {
      quoteCalls.push(args)
      return {
        nightly: [{ date: args.check_in_date, rate: args.rate_plan === "CORP" ? 80 : 100 }],
        nights: 1,
        room_total: args.rate_plan === "CORP" ? 80 : 100,
        meal_total: 0,
        tax_amount: 0,
        discount: 0,
        amount_before_tax: args.rate_plan === "CORP" ? 80 : 100,
        amount_after_tax: args.rate_plan === "CORP" ? 80 : 100,
        currency: "USD",
      }
    }
    return []
  })
  try {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <BookingDialog
            initial={{
              room_type: "Room",
              date: "2030-03-10",
              nights: 1,
              rate_plan: "BAR",
            }}
            onClose={() => {}}
            onBooked={() => {}}
          />
        </MemoryRouter>,
      ),
    )

    const picker = () => host.querySelector<HTMLSelectElement>("#booking-rate-plan")!
    await vi.waitFor(async () => {
      await act(() => new Promise((resolve) => setTimeout(resolve, 25)))
      expect(picker().value).toBe("BAR")
    })

    // Expand Company section and select ACME (negotiated plan CORP)
    const moreBtn = Array.from(host.querySelectorAll<HTMLButtonElement>("button")).find((b) =>
      b.textContent?.includes("Company, add-ons"),
    )
    expect(moreBtn).toBeTruthy()
    await act(async () => moreBtn!.click())

    const companySelect = Array.from(host.querySelectorAll<HTMLSelectElement>("select")).find((s) =>
      Array.from(s.options).some((o) => o.value === "ACME"),
    )
    expect(companySelect).toBeTruthy()
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
      setter.call(companySelect, "ACME")
      companySelect!.dispatchEvent(new Event("change", { bubbles: true }))
    })

    await vi.waitFor(
      async () => {
        await act(() => new Promise((resolve) => setTimeout(resolve, 25)))
        expect(picker().value).toBe("CORP")
        expect(quoteCalls.some((q) => q.company === "ACME" && q.rate_plan === "CORP")).toBe(true)
      },
      { timeout: 3000 },
    )
  } finally {
    await act(async () => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  }
}, 15_000)
