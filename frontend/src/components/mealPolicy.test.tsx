// @vitest-environment jsdom
import { act } from "react"
import { createRoot } from "react-dom/client"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { call, callGuest } from "../lib/api"
import PublicListing from "../screens/PublicListing"
import { DirectBookingCheckout } from "./DirectBookingCart"
import QuickReservationDialog from "./QuickReservationDialog"

vi.mock("../lib/api", async (original) => ({
  ...await original<typeof import("../lib/api")>(),
  call: vi.fn(), callGuest: vi.fn(),
}))

const plans = [
  { name: "RO", label: "Basic", meal_plan_policy: "Room Only" as const },
  { name: "FP", label: "Board", meal_plan_policy: "Fixed Meal Plan" as const, default_meal_plan: "full" },
]
const meals = [{ name: "breakfast", label: "Breakfast", is_default: 1 }, { name: "full", label: "Full board" }]
const room = { name: "rt", room_type_name: "Standard", base_price: 100, adults_capacity: 2, media: [], amenities: [] }
const host = document.createElement("div")
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  vi.useFakeTimers()
  document.body.append(host)
  root = createRoot(host)
})
afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

function select(control: HTMLSelectElement, value: string) {
  act(() => {
    control.value = value
    control.dispatchEvent(new Event("change", { bubbles: true }))
  })
}

it.each(["", "full"])("listing submits the displayed quote's meal %j", async (meal_plan) => {
  vi.mocked(callGuest).mockResolvedValueOnce({ kind: "listing", property: "p", listing_slug: "studio" })
    .mockResolvedValueOnce({ property: { property_name: "Hotel" }, room_types: [room], locations: [], meal_plans: meals })
    .mockResolvedValueOnce([{ room_type: "rt", plans: [{ meal_plan }], quote: { nights: 1, amount_after_tax: 100 } }])
    .mockResolvedValueOnce({ reservation: "R", amount_after_tax: 100 })
  await act(async () => root.render(<MemoryRouter initialEntries={["/stay/studio"]}>
    <Routes><Route path="/stay/:slug/*" element={<PublicListing />} /></Routes>
  </MemoryRouter>))
  await act(async () => vi.advanceTimersByTimeAsync(350))
  act(() => host.querySelector<HTMLButtonElement>("#sticky-book")!.click())
  const dialog = host.querySelector('[role="dialog"]')!
  const inputs = dialog.querySelectorAll("input")
  for (const [index, value] of ["Test Guest", "+256700000998"].entries()) {
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(inputs[index], value)
      inputs[index].dispatchEvent(new Event("input", { bubbles: true }))
    })
  }
  await act(async () => Array.from(dialog.querySelectorAll("button")).find(b => b.textContent === "Reserve")!.click())
  expect(callGuest).toHaveBeenCalledWith("kamra.public_api.book", expect.objectContaining({ meal_plan }))
})

it.each([["RO", "", "Room only — set by rate plan"], ["FP", "full", "Included in rate plan"]])(
  "cart changes rate and meal together and locks %s", async (rate_plan, meal_plan, hint) => {
    const change = vi.fn()
    const line = { room_type: "rt", room_name: "Standard", adults: 2, children: 0, upsells: [],
      check_in_date: "2026-12-10", check_out_date: "2026-12-11", meal_plan: "breakfast" }
    const render = (next: typeof line) => root.render(<MemoryRouter>
      <DirectBookingCheckout property="p" lines={[next]} ratePlans={plans} mealPlans={meals} upsells={[]}
        privacy={null} onChange={change} onClose={vi.fn()} onBooked={vi.fn()} />
    </MemoryRouter>)
    act(() => render(line))
    select(host.querySelector("select")!, rate_plan)
    expect(change).toHaveBeenCalledTimes(1)
    expect(change).toHaveBeenCalledWith([{ ...line, rate_plan, meal_plan }])
    act(() => render(change.mock.calls[0][0][0]))
    expect(host.querySelectorAll("select")[1]).toMatchObject({ disabled: true, value: meal_plan })
    expect(host.textContent).toContain(hint)
  },
)

it("quick quotes follow agent, then company, then explicit rate policy", async () => {
  vi.mocked(call).mockImplementation(async (method) => method === "kamra.api.booking_options" ? {
    property: { business_date: "2026-12-10" }, room_types: [room], meal_plans: meals,
    rate_plans: plans.map(p => ({ ...p, rate_plan_name: p.label })),
    companies: [{ name: "corp", company_name: "Corp", negotiated_rate_plan: "RO" }],
    travel_agents: [{ name: "agent", agent_name: "Agency", negotiated_rate_plan: "FP" }],
  } : { plans: [] })
  await act(async () => root.render(<MemoryRouter>
    <QuickReservationDialog initial={{ date: "2026-12-10", room_type: "rt" }} viewer="desk"
      onClose={vi.fn()} onBooked={vi.fn()} />
  </MemoryRouter>))
  act(() => Array.from(host.querySelectorAll("button")).find(b => b.textContent?.startsWith("More details"))!.click())
  for (const [value, meal] of [["agent", "full"], ["corp", ""], ["FP", "full"]]) {
    select(host.querySelector<HTMLOptionElement>(`option[value="${value}"]`)!.closest("select")!, value)
    await act(async () => vi.advanceTimersByTimeAsync(300))
    const quote = vi.mocked(call).mock.calls.filter(([method]) => method === "kamra.api.get_quote").at(-1)
    expect(quote).toBeDefined()
    expect.soft(quote?.[1]?.meal_plan).toBe(meal || undefined)
    expect.soft(host.querySelector('[aria-label="Meal plan"]')).toMatchObject({ disabled: true, value: meal })
  }
})
