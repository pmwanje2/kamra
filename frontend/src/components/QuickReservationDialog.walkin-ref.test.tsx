// @vitest-environment jsdom
import { act } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import QuickReservationDialog from "./QuickReservationDialog"

const apiMock = vi.hoisted(() => ({
  calls: [] as { method: string; args: Record<string, unknown> }[],
  sharedReference: false,
}))

vi.mock("../lib/api", async (original) => {
  const actual = await original<typeof import("../lib/api")>()
  return {
    ...actual,
    getCurrentProperty: () => "Tankhill Inn",
    call: vi.fn(async (method: string, args: Record<string, unknown> = {}) => {
      apiMock.calls.push({ method, args })
      if (method === "kamra.api.booking_options") {
        return {
          room_types: [{ name: "DLX", room_type_name: "Deluxe" }],
          rate_plans: [{ name: "BAR", rate_plan_name: "Standard" }],
          default_plan: "BAR",
          meal_plans: [],
          companies: [],
          travel_agents: [],
          experiences: [],
          ota_channels: [],
          salutations: ["Mr"],
          price_currencies: [{ currency: "UGX", status: "Available", rate_date: "2026-12-10", age_days: 0, stale: false }],
          rates_include_tax: true,
          fixed_rate_reason_codes: [],
          can_discount: false,
          can_set_rate: false,
          assign_room_on_booking: true,
          property: {
            local_datetime: "2026-12-10 14:00:00",
            business_date: "2026-12-10",
            country: "Uganda",
            checkin_time: "14:00",
            checkout_time: "11:00",
          },
        }
      }
      if (method === "kamra.api.get_quote") {
        return {
          currency: "UGX",
          amount_after_tax: 200000,
          nights: 1,
        }
      }
      if (method === "kamra.ledger.list_exchange_rates") {
        return { business_date: "2026-12-10", settlement_rates: [], tender_rates: [] }
      }
      if (method === "kamra.cashier.my_till") {
        return { property: "Tankhill Inn", required: false, open: true, can_open: true, who_can_open: [] }
      }
      if (apiMock.sharedReference && method === "kamra.api.walk_in" && !args.shared_reference_reason) {
        throw Object.assign(new Error(), { status: 417, body: JSON.stringify({ exc_type: "ValidationError",
          _server_messages: JSON.stringify([JSON.stringify({ message: "KMR-PAY-004: AUTH-4455 is already used." })]) }) })
      }
      if (method === "kamra.api.walk_in" || method === "kamra.api.create_booking") {
        return { reservation: "RES-1" }
      }
      return {}
    }),
  }
})

vi.mock("../lib/cashierAuth", () => ({
  useCashierAuth: () => ({ status: { required: false }, ensureUnlocked: vi.fn(async () => true) }),
}))

vi.mock("../lib/money", async (original) => {
  const money = await original<typeof import("../lib/money")>()
  const locale = () => ({
    ...money.locale(),
    locale: "en-UG",
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    currency_decimals: { UGX: 0, USD: 2 },
    payment_modes: ["Cash", "Card", "Mobile Money"],
    payment_tender_types: { Cash: "Cash", Card: "Card", "Mobile Money": "Instant" },
    tender_modes: [
      { mode: "Cash", currencies: ["UGX"] },
      { mode: "Card", currencies: ["UGX"] },
      { mode: "Mobile Money", currencies: ["UGX"] },
    ],
    fx_currencies: [],
  })
  return { ...money, locale, useLocale: locale }
})

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.useFakeTimers()
  apiMock.calls = []
  apiMock.sharedReference = false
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

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
  setter.call(input, value)
  input.dispatchEvent(new Event("input", { bubbles: true }))
  input.dispatchEvent(new Event("change", { bubbles: true }))
}

describe("QuickReservationDialog walk-in reference submit block (P2-3, P3-4)", () => {
  it("blocks submit in production QuickReservationDialog, renders a single alert when expanded, and hides alert when drawer is collapsed", async () => {
    const onBooked = vi.fn()
    await act(async () => {
      root.render(
        <QuickReservationDialog
          initial={{ date: "2026-12-10", nights: 1, room_type: "DLX", room: "101", walkIn: true }}
          viewer="desk@example.com"
          onClose={vi.fn()}
          onBooked={onBooked}
        />,
      )
    })
    await act(async () => {
      vi.advanceTimersByTime(300)
    })

    // Fill guest name so only payment reference could block submit
    const guestInput = host.querySelector<HTMLInputElement>('input[placeholder="Full name"], input[aria-label="Guest name"]')
      ?? Array.from(host.querySelectorAll("label")).find((l) => l.textContent?.includes("Guest"))?.querySelector("input")
    if (guestInput) {
      await act(async () => {
        setInputValue(guestInput, "Walk In Guest")
      })
    }

    // Expand More details drawer
    const moreBtn = Array.from(host.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("More details"),
    )!
    await act(async () => {
      moreBtn.click()
    })

    // Switch to Card and enter payment amount 100000 with blank reference
    const cardBtn = Array.from(host.querySelectorAll<HTMLButtonElement>('div[aria-label="Payment mode"] button')).find(
      (b) => b.textContent?.trim() === "Card",
    )!
    await act(async () => {
      cardBtn.click()
    })
    const paymentLabel = Array.from(host.querySelectorAll("label")).find((l) =>
      l.textContent?.includes("Payment amount"),
    )!
    const amountInput = paymentLabel.querySelector<HTMLInputElement>("input")!
    await act(async () => {
      setInputValue(amountInput, "100000")
    })

    // P2-3: Real QuickReservationDialog submit button is disabled and never posts
    const submitBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Walk-in"]')!
    expect(submitBtn.disabled).toBe(true)
    await act(async () => {
      submitBtn.click()
    })
    expect(apiMock.calls.filter((c) => c.method.includes("walk_in") || c.method.includes("create_booking"))).toHaveLength(0)

    // P3-4: Only ONE role="alert" for "Enter the transaction reference" when drawer is open (no duplicate!)
    const refAlertsOpen = Array.from(host.querySelectorAll('[role="alert"]')).filter((el) =>
      el.textContent?.includes("Enter the transaction reference"),
    )
    expect(refAlertsOpen).toHaveLength(1)

    // P3-4: Collapsing drawer hides the dialog's reference alert while keeping submit disabled
    await act(async () => {
      moreBtn.click()
    })
    const refAlertsCollapsed = Array.from(host.querySelectorAll('[role="alert"]')).filter((el) =>
      el.textContent?.includes("Enter the transaction reference"),
    )
    expect(refAlertsCollapsed).toHaveLength(0)
    expect(submitBtn.disabled).toBe(true)

    // Re-open drawer and enter whitespace (still blocked), then real reference (unblocked)
    await act(async () => {
      moreBtn.click()
    })
    const refInput = host.querySelector<HTMLInputElement>('input[aria-label="Reference"]')!
    await act(async () => {
      setInputValue(refInput, "   ")
    })
    expect(submitBtn.disabled).toBe(true)

    await act(async () => {
      setInputValue(refInput, "AUTH-4455")
    })
    expect(submitBtn.disabled).toBe(false)
    const refAlertsAfter = Array.from(host.querySelectorAll('[role="alert"]')).filter((el) =>
      el.textContent?.includes("Enter the transaction reference"),
    )
    expect(refAlertsAfter).toHaveLength(0)

    // the slip was used on another bill: the desk says why, and only then is it taken
    apiMock.sharedReference = true
    const reason = () => host.querySelector<HTMLInputElement>('input[aria-label="Reason for the split"]')
    expect(reason()).toBeNull()
    await act(async () => submitBtn.click())
    expect(submitBtn.disabled).toBe(true)
    await act(async () => setInputValue(reason()!, "One slip for two rooms"))
    await act(async () => submitBtn.click())
    expect(apiMock.calls.filter((c) => c.method === "kamra.api.walk_in").map((c) => c.args.shared_reference_reason))
      .toEqual([undefined, "One slip for two rooms"])
    expect(onBooked).toHaveBeenCalledOnce()
  })
})
