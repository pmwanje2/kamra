// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { BookingDialog } from "../src/components/BookingDialog"
import { RateOptions } from "../src/components/RateOptions"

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

const nights = [
  { date: "2026-12-30", nightly: 100, agreed_rate: 365000, item_price: "IP-2026" },
  { date: "2026-12-31", nightly: 100, agreed_rate: 365000, item_price: "IP-2026" },
  { date: "2027-01-01", nightly: 200, agreed_rate: 730000, item_price: "IP-2027" },
]
const tariff = { currency: "USD", nightly: 100, property_currency: "UGX", fx_rate: 3650, fx_date: "2026-12-20", nights }
const night = (date: string, rate: number) =>
  ({ date, bar: rate, after_season: rate, rate, season: null, demand: null, occupancy: 0 })
const options = (companyPlan: string | null) => ({
  nights: companyPlan
    ? nights.map((n) => night(n.date, n.agreed_rate))
    : nights.map((n) => night(n.date, 100000)),
  plain: { room_total: 300000, amount_after_tax: 300000 },
  plans: [
    { name: "BAR", label: "Best available", code: "BAR", room_total: 300000, vs_plain: 0, available: true, tariff: null,
      fx_lock_policy: "Fixed at Reservation", derived_from: null },
    { name: "CORP", label: "Corporate", code: "CORP", room_total: 1460000, vs_plain: 1160000, available: true, tariff,
      agreed_rate: 365000, fx_lock_policy: "Fixed at Check In", derived_from: "Best available" },
  ],
  voucher: null, company_plan: companyPlan, default_plan: companyPlan, tax_inclusive: false,
})

describe("Rate Options", () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    vi.setSystemTime(new Date(2026, 11, 30, 12))
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
    vi.stubGlobal("localStorage", jsdom.window.localStorage)
    rpc.mockReset().mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === "kamra.rates.rate_options") return options(params.company ? "CORP" : null)
      if (method === "kamra.api.property_locale") return { locale: "en", currency: "UGX", payment_modes: ["Cash"] }
      if (method === "kamra.api.booking_options") return {
        room_types: [{ name: "Test Hotel-DLX", room_type_name: "Deluxe", base_price: 100000, adults_capacity: 2,
          children_capacity: 0 }],
        meal_plans: [], rate_plans: [{ name: "BAR", rate_plan_name: "Best available", code: "BAR" },
          { name: "CORP", rate_plan_name: "Corporate", code: "CORP" }],
        companies: [{ name: "Client Co", company_name: "Client Co", negotiated_rate_plan: "CORP" }],
        travel_agents: [], experiences: [], property: { country: "Uganda" }, ota_channels: [], can_set_rate: false,
      }
      if (method === "kamra.api.get_quote") return { nights: 3, nightly: [], room_total: 300000, meal_total: 0,
        amount_before_tax: 300000, tax_amount: 0, amount_after_tax: 300000, discount: 0, currency: "UGX" }
      return []
    })
    host = document.createElement("div")
    document.body.append(host)
    root = createRoot(host)
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    host.remove()
    localStorage.clear()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  const optionCalls = () => rpc.mock.calls.filter(([method]) => method === "kamra.rates.rate_options")
    .map(([, params]) => params as Record<string, unknown>)
  const button = (label: string) => Array.from(host.querySelectorAll("button"))
    .find((node) => node.textContent?.includes(label))

  async function render(company?: string) {
    const props = { roomType: "Test Hotel-DLX", checkIn: "2026-12-30", checkOut: "2027-01-02", adults: 2, children: 0,
      ratePlan: "", onPickPlan: () => {}, nightPrices: {}, onNightPrices: () => {}, canSetPrice: false }
    await act(async () => root.render(<RateOptions {...props} {...(company ? { company } : {})} />))
    await vi.waitFor(async () => {
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
      expect(host.textContent).toContain("Rate plans")
    }, { interval: 5, timeout: 5000 })
  }

  it("debounces pricing inputs and requests new stay dates immediately", async () => {
    vi.useRealTimers()
    vi.useFakeTimers()
    const draw = async (voucher: string, adults: number, extraBeds: number, checkOut: string) => {
      await act(async () => root.render(<RateOptions roomType="STD" checkIn="2027-01-03" checkOut={checkOut}
        adults={adults} children={0} ratePlan="" voucher={voucher} extraBeds={extraBeds} onPickPlan={() => {}}
        nightPrices={{}} onNightPrices={() => {}} canSetPrice={false} />))
    }
    try {
      await draw("", 2, 0, "2027-01-04")
      expect(optionCalls()).toHaveLength(1)
      await draw("A", 3, 0, "2027-01-04")
      await draw("AB", 3, 1, "2027-01-04")
      await act(async () => vi.advanceTimersByTime(349))
      expect(optionCalls()).toHaveLength(1)
      await act(async () => vi.advanceTimersByTime(1))
      expect(optionCalls().at(-1)).toMatchObject({ voucher_code: "AB", adults: 3, extra_beds: 1 })
      await draw("ABC", 3, 1, "2027-01-04")
      await draw("ABC", 3, 1, "2027-01-03")
      expect(optionCalls().at(-1)?.check_out_date).toBe("2027-01-03")
      await act(async () => vi.advanceTimersByTime(350))
      expect(optionCalls()).toHaveLength(3)
    } finally { vi.useRealTimers() }
  })

  it("disables the picker until the dated list arrives", async () => {
    const original = rpc.getMockImplementation()!
    let release!: (value: unknown) => void
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) =>
      method === "kamra.rates.rate_options" ? new Promise(resolve => { release = resolve }) : original(method, args))
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    const picker = host.querySelector<HTMLSelectElement>("#booking-rate-plan")!
    expect(picker.disabled).toBe(true)
    await vi.waitFor(() => expect(release).toBeDefined())
    await act(async () => release(options(null)))
    expect(picker.disabled).toBe(false)
  })

  it("keeps the form usable when dated availability is missing from a response", async () => {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) =>
      method === "kamra.rates.rate_options" ? {} : original(method, args))
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await act(() => new Promise(resolve => setTimeout(resolve, 600)))
    expect(host.querySelector("#booking-rate-plan")).not.toBeNull()
  })

  it("requests a fresh review when the restrictions in an open panel change", async () => {
    const data = options(null)
    Object.assign(data.plans[1], { restricted: true, restriction_reason: "Closed to arrival",
      restrictions: [{ code: "cta", date: "2027-01-03", message: "Closed to arrival" }] })
    rpc.mockResolvedValue(data)
    await render()
    await act(async () => button("Show closed rates")!.click())
    await act(async () => button("Corporate")!.click())
    expect(host.querySelector('[aria-label="Stay restrictions"]')).not.toBeNull()
    const changed = structuredClone(data)
    Object.assign(changed.plans[1], { restrictions: [{ code: "stop_sell", date: "2027-01-03", message: "Sales stopped" }] })
    rpc.mockResolvedValue(changed)
    await act(async () => window.dispatchEvent(new CustomEvent("kamra:tariffs-changed")))
    expect(host.querySelector('[aria-label="Stay restrictions"]')).toBeNull()
    expect(document.activeElement).toBe(button("Corporate"))
  })

  it("hides closed rates and opens their restriction details on request", async () => {
    const data = options(null)
    Object.assign(data.plans[1], { restricted: true, sellable: false, restriction_reason: "Minimum 3 nights",
      restrictions: [{ code: "min_los", required: 3, message: "Minimum 3 nights" }] })
    rpc.mockResolvedValue(data)
    await render()
    expect(button("Corporate")).toBeUndefined()
    const toggle = button("Show closed rates (1)")!
    await act(async () => toggle.click())
    const card = button("Corporate")!
    expect(card.getAttribute("aria-disabled")).toBe("true")
    await act(async () => card.click())
    expect(host.querySelector('[role="dialog"]')?.textContent).toContain("Extend to 3 nights")
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })))
    expect(document.activeElement).toBe(card)
  })

  it("links closed reasons for property-prefixed plan names and applies the offered night count", async () => {
    const data = options(null)
    Object.assign(data.plans[1], { name: "Test Hotel-CORP", restricted: true, restriction_reason: "Maximum 2 nights",
      restrictions: [{ code: "max_stay_through", maximum: 2, message: "Maximum 2 nights" }] })
    rpc.mockResolvedValue(data)
    localStorage.setItem("kamra.showClosedRates", "1")
    const onPickPlan = vi.fn(), onStayLength = vi.fn()
    await act(async () => root.render(<RateOptions roomType="STD" checkIn="2027-01-03" checkOut="2027-01-08"
      adults={2} children={0} ratePlan="" onPickPlan={onPickPlan} onStayLength={onStayLength}
      nightPrices={{}} onNightPrices={() => {}} canSetPrice={false} />))
    const card = button("Corporate")!
    const ids = card.getAttribute("aria-describedby")!.split(/\s+/)
    expect(document.getElementById(ids[0])?.getAttribute("aria-hidden")).toBe("true")
    expect(ids.map(id => document.getElementById(id)?.textContent)).toEqual(["Maximum 2 nights"])
    await act(async () => card.click())
    await act(async () => button("Shorten to 2 nights")!.click())
    expect(onStayLength).toHaveBeenCalledWith(2)
    expect(onPickPlan).not.toHaveBeenCalled()
  })

  it("asks for the company's own rates and shows its plan as the one pricing the stay", async () => {
    await render("Client Co")
    expect(optionCalls().at(-1)).toMatchObject({ property: "Test Hotel", room_type: "Test Hotel-DLX", company: "Client Co" })
    // with no plan picked the company's negotiated plan prices the stay, as the quote below does
    expect(button("Corporate")?.getAttribute("aria-pressed")).toBe("true")
    expect(button("Standard rate")).toBeUndefined()
  })

  it("names each plan's exchange rate lock and the plan it derives from", async () => {
    await render()
    expect(optionCalls().at(-1)).not.toHaveProperty("company")
    expect(button("Standard rate")).toBeDefined()
    const corporate = button("Corporate")!.textContent ?? ""
    expect(corporate).toContain("Fixed at Check In")
    expect(corporate).toContain("Derived from Best available")
    // a home-currency plan has nothing to convert, so its lock is not shown
    expect(button("Best available")!.textContent).not.toContain("Fixed at Reservation")
  })

  it("starts on the sellable dated default and keeps a chosen plan visible when it closes", async () => {
    let closed = "BAR"
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
      if (method === "kamra.api.booking_options") return { ...await original(method, args), default_plan: "BAR" }
      if (method !== "kamra.rates.rate_options") return original(method, args)
      const data = options(null)
      return { ...data, stay_type: "Overnight", default_plan: closed === "BAR" ? "CORP" : "BAR",
        plans: data.plans.map(p => ({ ...p, restricted: p.name === closed, sellable: p.name !== closed,
          restriction_reason: p.name === closed ? "Closed to arrival" : "" })) }
    })
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    const picker = () => host.querySelector<HTMLSelectElement>("#booking-rate-plan")!
    await vi.waitFor(async () => {
      await act(() => new Promise(resolve => setTimeout(resolve, 25)))
      expect(picker().value).toBe("CORP")
    }, { timeout: 3000 })
    closed = "CORP"
    await act(async () => window.dispatchEvent(new CustomEvent("kamra:tariffs-changed")))
    await vi.waitFor(async () => {
      await act(() => new Promise(resolve => setTimeout(resolve, 25)))
      expect(button("Corporate")?.getAttribute("aria-disabled")).toBe("true")
      expect(button("Corporate")?.textContent).toContain("Closed to arrival")
      expect(picker().selectedOptions[0].disabled).toBe(true)
      expect(picker().selectedOptions[0].textContent).toContain("closed: Closed to arrival")
      expect(picker().value).toBe("CORP")
    }, { timeout: 3000 })
  })

  it("books standard day use when the property has no required plan", async () => {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
      if (method === "kamra.rates.rate_options") return { ...options(null), plans: [] }
      if (method === "kamra.api.create_booking") return { reservation: "RES-DAY" }
      return original(method, args)
    })
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      guest_name: "Desk Guest", phone: "+256772111222", date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await act(async () => Array.from(host.querySelectorAll<HTMLButtonElement>('[role="radio"]')).find(b => b.textContent === "Day use")!.click())
    await vi.waitFor(async () => {
      await act(() => new Promise(resolve => setTimeout(resolve, 25)))
      expect(rpc.mock.calls.filter(([m]) => m === "kamra.api.get_quote").at(-1)?.[1]).toMatchObject({
        check_in_date: "2027-01-02", check_out_date: "2027-01-02",
      })
    })
    expect(host.textContent).not.toContain("No rate plan sells day use")
    await act(async () => button("Confirm booking")!.click())
    expect(rpc.mock.calls.find(([m]) => m === "kamra.api.create_booking")?.[1].rate_plan).toBeUndefined()
    expect(rpc.mock.calls.some(([m]) => m === "kamra.api.create_booking")).toBe(true)
  })

  it("explains how to proceed when no plan sells day use", async () => {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
      if (method === "kamra.api.booking_options") return { ...await original(method, args), rate_plans: [], rate_plan_required: true }
      if (method === "kamra.rates.rate_options") return { ...options(null), plans: [], stay_type: "Day Use" }
      return original(method, args)
    })
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await act(async () => Array.from(host.querySelectorAll<HTMLButtonElement>('[role="radio"]')).find(b => b.textContent === "Day use")!.click())
    expect(host.querySelector("#booking-rate-plan")).not.toBeNull()
    expect(host.textContent).toContain("No rate plan sells day use")
    expect(host.textContent).toContain("Choose other stay dates or configure a fitting rate plan.")
  })

  it("requires the desk to choose when its contracted plan needs sign-off", async () => {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
      if (method === "kamra.rates.rate_options" && args.company)
        return { ...options("CORP"), default_plan: null, negotiated_plan: "CORP" }
      return original(method, args)
    })
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await act(async () => button("Company, add-ons & arrival details")!.click())
    const company = Array.from(host.querySelectorAll("select")).find(s => Array.from(s.options).some(o => o.value === "Client Co"))!
    await act(async () => { company.value = "Client Co"; company.dispatchEvent(new Event("change", { bubbles: true })) })
    expect((host.querySelector("#booking-rate-plan") as HTMLSelectElement).value).toBe("")
    expect(button("Corporate")?.getAttribute("aria-pressed")).toBe("false")
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Choose a rate plan")
  })

  it("requires a reason and supervisor PIN, then sends them only with the booking", async () => {
    const original = rpc.getMockImplementation()!
    rpc.mockImplementation(async (method: string, args: Record<string, unknown>) => {
      if (method === "kamra.rates.rate_options") {
        const data = options(null)
        Object.assign(data.plans[1], { restricted: true, restriction_reason: "Closed to arrival",
          restrictions: [{ code: "cta", date: "2027-01-02", message: "Closed to arrival" }] })
        return { ...data, can_override_restrictions: false, restriction_supervisors: [{ user: "manager", full_name: "Manager" }] }
      }
      if (method === "kamra.api.create_group_booking") throw new Error("Group request declined")
      if (method === "kamra.api.create_booking") throw Object.assign(new Error("New stop-sell"), { body: '{"exc_type":"StayRestrictionError"}' })
      return original(method, args)
    })
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      guest_name: "Desk Guest", phone: "+256772111222", date: "2027-01-02" }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await act(async () => button("Show closed rates")!.click())
    await act(async () => button("Corporate")!.click())
    const panel = host.querySelector<HTMLElement>('[role="dialog"][aria-label="Stay restrictions"]')!
    const authorize = button("Book with override")!
    expect(authorize.disabled).toBe(true)
    const input = async (node: HTMLInputElement, value: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(node, value)
      node.dispatchEvent(new Event("input", { bubbles: true }))
    })
    await input(panel.querySelector("label input")!, "Group release")
    await act(async () => {
      const supervisor = panel.querySelector("select")!
      supervisor.value = "manager"
      supervisor.dispatchEvent(new Event("change", { bubbles: true }))
    })
    expect(authorize.disabled).toBe(true)
    await input(panel.querySelector('input[type="password"]')!, "3462")
    await act(async () => authorize.click())
    await vi.waitFor(async () => {
      await act(() => new Promise(resolve => setTimeout(resolve, 20)))
      expect(rpc.mock.calls.filter(([m]) => m === "kamra.api.get_quote").at(-1)?.[1]).toMatchObject({ rate_plan: "CORP" })
    })
    await act(async () => button("Add another room")!.click())
    await act(async () => button("Corporate")!.click())
    expect(button("Book with override")).toBeUndefined()
    const groupPanel = host.querySelector<HTMLElement>('[role="dialog"][aria-label="Stay restrictions"]')!
    expect(groupPanel.querySelector('input[type="password"]')).toBeNull()
    await act(async () => groupPanel.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })))
    await act(async () => button("Confirm booking")!.click())
    expect(rpc.mock.calls.some(([m]) => m === "kamra.api.create_group_booking")).toBe(false)
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Remove room 2"]')!.click())
    await act(async () => button("Confirm booking")!.click())
    const sent = rpc.mock.calls.find(([m]) => m === "kamra.api.create_booking")?.[1]
    expect(sent).toMatchObject({ restriction_override_violations: [{ code: "cta", date: "2027-01-02" }], rate_plan: "CORP", restriction_override_reason: "Group release",
      restriction_supervisor_user: "manager", restriction_supervisor_pin: "3462" })
    expect(rpc.mock.calls.filter(([m]) => m !== "kamra.api.create_booking").every(([,args]) => !args?.restriction_supervisor_pin)).toBe(true)
    expect(document.activeElement).toBe(host.querySelector("#booking-rate-plan"))
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("New stop-sell")
  })

  it("passes the booking's company from the booking dialog", async () => {
    await act(async () => root.render(<MemoryRouter><BookingDialog initial={{ room_type: "Test Hotel-DLX",
      date: "2026-12-30", stays: 3 }} onClose={() => {}} onBooked={() => {}} /></MemoryRouter>))
    await vi.waitFor(async () => {
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
      expect(optionCalls().length).toBeGreaterThan(0)
    }, { interval: 20, timeout: 15000 })
    await act(async () => button("Company, add-ons & arrival details")!.click())
    const company = Array.from(host.querySelectorAll("select"))
      .find((node) => Array.from(node.options).some((option) => option.value === "Client Co"))!
    await act(async () => {
      company.value = "Client Co"
      company.dispatchEvent(new Event("change", { bubbles: true }))
    })
    await vi.waitFor(async () => {
      await act(() => new Promise((resolve) => setTimeout(resolve, 20)))
      expect(optionCalls().at(-1)).toMatchObject({ company: "Client Co" })
    }, { interval: 20, timeout: 15000 })
  }, 40000)
})
