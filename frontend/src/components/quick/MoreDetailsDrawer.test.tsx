// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { newStay, type Options, type Preview, type Stay } from "../../lib/quickReservation"
import { SettlementPreview } from "../SettlementPreview"
import MoreDetailsDrawer from "./MoreDetailsDrawer"

type MockRateRow = {
  currency: string
  rate_date: string
  settlement_rate: number
  currency_decimals?: number
  tenderable?: boolean
  age_days?: number | null
  stale?: boolean
}

const mockState = vi.hoisted(() => ({
  settlementRates: [] as MockRateRow[],
  tenderModes: [
    { mode: "Cash", currencies: ["UGX", "USD"] },
    { mode: "Card", currencies: ["UGX"] },
    { mode: "Bank Transfer", currencies: ["UGX", "USD"] },
    { mode: "Mobile Money", currencies: ["UGX"] },
  ] as { mode: string; currencies: string[] }[] | null,
  paymentModes: ["Cash", "Card", "Bank Transfer", "Mobile Money"],
  cashFxPostingMode: undefined as string | null | undefined,
  paymentTenderTypes: {
    Cash: "Cash",
    "Foreign Cash": "Foreign Cash",
    Card: "Card",
    "Bank Transfer": "Bank Transfer",
    "Mobile Money": "Instant",
  } as Record<string, string>,
}))

vi.mock("../../lib/api", async (original) => {
  const actual = await original<typeof import("../../lib/api")>()
  return {
    ...actual,
    getCurrentProperty: () => "Tankhill Inn",
    call: vi.fn(async (method: string) => {
      if (method === "kamra.ledger.list_exchange_rates") {
        return {
          business_date: "2026-12-10",
          settlement_rates: mockState.settlementRates,
          tender_rates: mockState.settlementRates,
        }
      }
      if (method === "kamra.cashier.my_till") {
        return {
          property: "Tankhill Inn",
          required: true,
          open: true,
          session: "SESS-1",
          can_open: true,
          who_can_open: [],
          business_date: "2026-12-10",
        }
      }
      return {}
    }),
  }
})

vi.mock("../../lib/money", async (original) => {
  const money = await original<typeof import("../../lib/money")>()
  const locale = () => ({
    ...money.locale(),
    locale: "en-UG",
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    currency_decimals: { UGX: 0, USD: 2, EUR: 2, GBP: 2 },
    payment_modes: mockState.paymentModes,
    payment_tender_types: mockState.paymentTenderTypes,
    cash_fx_posting_mode: mockState.cashFxPostingMode,
    tender_modes: mockState.tenderModes,
    fx_currencies: ["USD"],
  })
  return { ...money, locale, useLocale: locale }
})

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.clearAllMocks()
  mockState.settlementRates = [
    {
      currency: "USD",
      rate_date: "2026-12-10",
      settlement_rate: 4198.45,
      currency_decimals: 2,
      tenderable: true,
      age_days: 0,
      stale: false,
    },
  ]
  mockState.paymentModes = ["Cash", "Card", "Bank Transfer", "Mobile Money"]
  mockState.cashFxPostingMode = undefined
  mockState.tenderModes = [
    { mode: "Cash", currencies: ["UGX", "USD"] },
    { mode: "Card", currencies: ["UGX"] },
    { mode: "Bank Transfer", currencies: ["UGX", "USD"] },
    { mode: "Mobile Money", currencies: ["UGX"] },
  ]
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true)
  host = document.createElement("div")
  document.body.append(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
  setter.call(input, value)
  input.dispatchEvent(new Event("input", { bubbles: true }))
  input.dispatchEvent(new Event("change", { bubbles: true }))
}

function makeWalkInStay(overrides: Partial<Stay> = {}): Stay {
  return {
    ...newStay({ date: "2026-12-10", nights: 1, room_type: "DLX", room: "101", walkIn: true }),
    guest_name: "Walk In Guest",
    ...overrides,
  }
}

const BASE_OPTIONS = {
  companies: [],
  travel_agents: [],
  fixed_rate_reason_codes: [],
} as unknown as Options

async function renderDrawer(props: {
  initial: Stay
  previews?: (Preview | undefined)[]
}) {
  let latest = props.initial
  let updateStay!: (patch: Partial<Stay>) => void
  function Harness() {
    const [stay, setStay] = useState<Stay>(props.initial)
    latest = stay
    updateStay = (patch) => setStay((prev) => ({ ...prev, ...patch }))
    return (
      <MoreDetailsDrawer
        stay={stay}
        options={BASE_OPTIONS}
        previews={props.previews ?? []}
        change={(patch) => setStay((prev) => ({ ...prev, ...patch }))}
      />
    )
  }
  await act(async () => {
    root.render(<Harness />)
  })
  return { getStay: () => latest, updateStay }
}

describe("K-TENDER MoreDetailsDrawer (P1-04, P2-02, P1-06)", () => {
  it("P1-04: Card, Instant, and Bank Transfer show Reference input and mark invalid until non-blank", async () => {
    const { getStay } = await renderDrawer({
      initial: makeWalkInStay({ payment_mode: "Card", currency: "UGX", payment_amount: 100000 }),
    })

    const refInput = host.querySelector<HTMLInputElement>('input[aria-label="Reference"]')
    expect(refInput).not.toBeNull()
    expect(refInput?.required).toBe(true)
    expect(refInput?.getAttribute("aria-invalid")).toBe("true")
    expect(host.textContent).toContain("Enter the transaction reference")

    // Whitespace-only remains invalid
    await act(async () => {
      setInputValue(refInput!, "   ")
    })
    expect(refInput?.getAttribute("aria-invalid")).toBe("true")
    expect(host.textContent).toContain("Enter the transaction reference")

    // Non-blank reference clears error
    await act(async () => {
      setInputValue(refInput!, "AUTH-4455")
    })
    expect((getStay() as Stay & { payment_reference?: string }).payment_reference).toBe("AUTH-4455")
    expect(refInput?.getAttribute("aria-invalid")).toBe("false")
    expect(host.textContent).not.toContain("Enter the transaction reference")

    // Switching to Cash hides Reference input
    const cashBtn = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.trim() === "Cash")
    expect(cashBtn).toBeDefined()
    await act(async () => {
      cashBtn!.click()
    })
    expect(host.querySelector('input[aria-label="Reference"]')).toBeNull()

    // Switching to Mobile Money (Instant) shows Reference input again
    const momoBtn = Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.trim() === "Mobile Money")
    expect(momoBtn).toBeDefined()
    await act(async () => {
      momoBtn!.click()
    })
    expect(host.querySelector('input[aria-label="Reference"]')).not.toBeNull()
  })

  it("P2-1: already-entered payment amount is NOT silently re-denominated when stay currency changes", async () => {
    const base = makeWalkInStay({ payment_mode: "Cash", currency: "UGX", payment_amount: 0 })
    const { getStay, updateStay } = await renderDrawer({ initial: base })

    const amountInput = host.querySelector<HTMLInputElement>('input[type="number"]')
    expect(amountInput).not.toBeNull()
    await act(async () => {
      setInputValue(amountInput!, "440837")
    })
    expect(getStay().payment_amount).toBe(440837)
    expect(getStay().currency).toBe("UGX")

    // Now set a USD fixed rate on the stay -> must keep UGX (must NOT turn 440,837 UGX into 440,837 USD!)
    await act(async () => {
      updateStay({
        rooms: [
          {
            ...base.rooms[0],
            fixed_rate: { amount: 105, currency: "USD", basis: "gross", reason_code: "RATE-PROMO", note: "" },
          },
        ],
      })
    })
    expect(getStay().currency).toBe("UGX")
    expect(getStay().payment_amount).toBe(440837)
  })

  it("P2-2: standalone Cash promotes auto-default to Foreign Cash and clicking Cash returns to home UGX", async () => {
    mockState.tenderModes = null
    mockState.paymentModes = ["Cash", "Card"]
    mockState.cashFxPostingMode = "Foreign Cash"
    const base = makeWalkInStay()
    const usdStay: Stay = {
      ...base,
      rooms: [
        {
          ...base.rooms[0],
          fixed_rate: { amount: 105, currency: "USD", basis: "gross", reason_code: "RATE-PROMO", note: "" },
        },
      ],
    }
    const { getStay } = await renderDrawer({ initial: usdStay })

    // Opens auto-defaulted to Foreign Cash + USD (no dual {Cash, USD} state)
    expect(getStay().payment_mode).toBe("Foreign Cash")
    expect(getStay().currency).toBe("USD")
    const foreignCashBtn = Array.from(host.querySelectorAll('div[aria-label="Payment mode"] button')).find(
      (b) => b.textContent?.trim() === "Foreign Cash",
    )
    expect(foreignCashBtn?.getAttribute("aria-pressed")).toBe("true")

    // Clicking Cash mode button switches back to home-currency Cash (UGX)
    const cashBtn = Array.from(host.querySelectorAll<HTMLButtonElement>('div[aria-label="Payment mode"] button')).find(
      (b) => b.textContent?.trim() === "Cash",
    )
    expect(cashBtn).toBeDefined()
    await act(async () => {
      cashBtn!.click()
    })
    expect(getStay().payment_mode).toBe("Cash")
    expect(getStay().currency).toBe("UGX")

    // Clicking USD pill on standalone Cash promotes back to Foreign Cash + USD
    const usdPill = Array.from(host.querySelectorAll<HTMLButtonElement>('div[aria-label="Tender currency"] button')).find(
      (b) => b.textContent?.trim() === "USD",
    )
    expect(usdPill).toBeDefined()
    await act(async () => {
      usdPill!.click()
    })
    expect(getStay().payment_mode).toBe("Foreign Cash")
    expect(getStay().currency).toBe("USD")
  })

  it("P2-02: USD fixed-rate stay + Cash accepting USD defaults to USD and shows dual-currency due line", async () => {
    const base = makeWalkInStay()
    const usdStay: Stay = {
      ...base,
      rooms: [
        {
          ...base.rooms[0],
          fixed_rate: { amount: 105, currency: "USD", basis: "gross", reason_code: "RATE-PROMO", note: "" },
        },
      ],
    }
    const preview: Preview = {
      currency: "USD",
      amount: 105,
      basis: "gross",
      home_currency: "UGX",
      total_quote_currency: 105,
      total_home: 440837,
    }
    await renderDrawer({ initial: usdStay, previews: [preview] })

    const usdPill = Array.from(host.querySelectorAll('div[aria-label="Tender currency"] button')).find(
      (b) => b.textContent?.trim() === "USD",
    )
    expect(usdPill).toBeDefined()
    expect(usdPill?.getAttribute("aria-pressed")).toBe("true")

    const dueLine = host.querySelector("[data-walkin-due]")
    expect(dueLine).not.toBeNull()
    expect(dueLine?.textContent).toContain("Due USD 105.00 ≈ UGX 440,837")

    // Also when USD is marked tenderable: false in list_exchange_rates, Cash defaults to home UGX
    mockState.settlementRates = [
      {
        currency: "USD",
        rate_date: "2026-12-10",
        settlement_rate: 4198.45,
        currency_decimals: 2,
        tenderable: false,
        age_days: 0,
        stale: false,
      },
    ]
    await renderDrawer({
      initial: { ...usdStay, payment_mode: "Cash", currency: "" },
      previews: [preview],
    })
    const ugxCashPill = Array.from(host.querySelectorAll('div[aria-label="Tender currency"] button')).find(
      (b) => b.textContent?.trim() === "UGX",
    )
    expect(ugxCashPill?.getAttribute("aria-pressed")).toBe("true")
    expect(host.querySelector("[data-walkin-due]")?.textContent).toContain("Due USD 105.00 ≈ UGX 440,837")
  })

  it("P2-02: USD fixed-rate stay + non-USD tender defaults to home (UGX) and shows dual-currency due line", async () => {
    const base = makeWalkInStay({ payment_mode: "Card" })
    const usdStay: Stay = {
      ...base,
      rooms: [
        {
          ...base.rooms[0],
          fixed_rate: { amount: 105, currency: "USD", basis: "gross", reason_code: "RATE-PROMO", note: "" },
        },
      ],
    }
    const preview: Preview = {
      currency: "USD",
      amount: 105,
      basis: "gross",
      home_currency: "UGX",
      total_quote_currency: 105,
      total_home: 440837,
    }
    await renderDrawer({ initial: usdStay, previews: [preview] })

    const ugxPill = Array.from(host.querySelectorAll('div[aria-label="Tender currency"] button')).find(
      (b) => b.textContent?.trim() === "UGX",
    )
    expect(ugxPill).toBeDefined()
    expect(ugxPill?.getAttribute("aria-pressed")).toBe("true")

    const dueLine = host.querySelector("[data-walkin-due]")
    expect(dueLine).not.toBeNull()
    expect(dueLine?.textContent).toContain("Due USD 105.00 ≈ UGX 440,837")

    // Also when USD is marked tenderable: false in list_exchange_rates, Cash defaults to home UGX
    mockState.settlementRates = [
      {
        currency: "USD",
        rate_date: "2026-12-10",
        settlement_rate: 4198.45,
        currency_decimals: 2,
        tenderable: false,
        age_days: 0,
        stale: false,
      },
    ]
    await renderDrawer({
      initial: { ...usdStay, payment_mode: "Cash", currency: "" },
      previews: [preview],
    })
    const ugxCashPill = Array.from(host.querySelectorAll('div[aria-label="Tender currency"] button')).find(
      (b) => b.textContent?.trim() === "UGX",
    )
    expect(ugxCashPill?.getAttribute("aria-pressed")).toBe("true")
    expect(host.querySelector("[data-walkin-due]")?.textContent).toContain("Due USD 105.00 ≈ UGX 440,837")
  })

  it("P1-06: stale payment FX shows amber badge in MoreDetailsDrawer and SettlementPreview", async () => {
    mockState.settlementRates = [
      {
        currency: "USD",
        rate_date: "2026-12-01",
        settlement_rate: 4198.45,
        currency_decimals: 2,
        tenderable: true,
        age_days: 9,
        stale: true,
      },
    ]
    await renderDrawer({
      initial: makeWalkInStay({ payment_mode: "Cash", currency: "USD", payment_amount: 50 }),
    })

    const badge = host.querySelector("[data-fx-stale-badge]")
    expect(badge).not.toBeNull()
    expect(badge?.getAttribute("role")).toBe("status")
    expect(badge?.textContent).toContain("9 days old")
    expect(badge?.textContent).toMatch(/1 Dec 2026|Dec 1, 2026/)

    // SettlementPreview also renders the amber badge when payment_rate returns stale=true
    const previewHost = document.createElement("div")
    document.body.append(previewHost)
    const previewRoot = createRoot(previewHost)
    try {
      await act(async () => {
        previewRoot.render(
          <SettlementPreview
            amount={50}
            balance={440837}
            result={{
              key: "k",
              quote: {
                currency: "USD",
                home_currency: "UGX",
                rate: 4198.45,
                rate_date: "2026-12-01",
                age_days: 9,
                stale: true,
                home_amount: 209922,
                quote_id: "a".repeat(64),
              } as never,
            }}
          />,
        )
      })
      const spBadge = previewHost.querySelector("[data-fx-stale-badge]")
      expect(spBadge).not.toBeNull()
      expect(spBadge?.textContent).toContain("9 days old")
    } finally {
      await act(async () => previewRoot.unmount())
      previewHost.remove()
    }

    // Fresh rate (stale: false) renders NO amber badge
    mockState.settlementRates = [
      {
        currency: "USD",
        rate_date: "2026-12-10",
        settlement_rate: 4198.45,
        currency_decimals: 2,
        tenderable: true,
        age_days: 0,
        stale: false,
      },
    ]
    await renderDrawer({
      initial: makeWalkInStay({ payment_mode: "Cash", currency: "USD", payment_amount: 50 }),
    })
    expect(host.querySelector("[data-fx-stale-badge]")).toBeNull()
  })
})
