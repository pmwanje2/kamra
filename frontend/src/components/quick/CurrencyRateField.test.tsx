// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import type { TaxBasis } from "../../lib/api"
import { rateProblem, type Preview, type PriceCurrency, type RateReason } from "../../lib/quickReservation"
import CurrencyRateField, { FixedRateSignOff, type RateLine } from "./CurrencyRateField"

const mockLocaleState = vi.hoisted(() => ({
  rates_include_tax: true as boolean | undefined,
  tax_basis: null as TaxBasis | null,
}))

vi.mock("../../lib/money", async (original) => {
  const money = await original<typeof import("../../lib/money")>()
  const locale = () => ({
    ...money.locale(),
    locale: "en-UG",
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    currency_decimals: { UGX: 0, USD: 2, GBP: 2, EUR: 2 },
    rates_include_tax: mockLocaleState.rates_include_tax,
    tax_basis: mockLocaleState.tax_basis,
  })
  return { ...money, locale, useLocale: locale }
})

const CURRENCIES: PriceCurrency[] = [
  { currency: "UGX", status: "Available", rate: 1 },
  { currency: "USD", status: "Available", rate: 4198.45 },
  { currency: "GBP", status: "Available", rate: 5434.78 },
]

const REASONS: RateReason[] = [
  { name: "RATE-PROMO", code: "RATE-PROMO", description: "Promotion", requires_supervisor: 0 },
]

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  vi.clearAllMocks()
  mockLocaleState.rates_include_tax = true
  mockLocaleState.tax_basis = null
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

function setSelectValue(select: HTMLSelectElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value")!.set!
  setter.call(select, value)
  select.dispatchEvent(new Event("change", { bubbles: true }))
}

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!
  setter.call(input, value)
  input.dispatchEvent(new Event("input", { bubbles: true }))
  input.dispatchEvent(new Event("change", { bubbles: true }))
}

function renderHarness(props: {
  initial: RateLine
  home?: string
  currencies?: PriceCurrency[]
  inclusive?: boolean
  preview?: Preview
  reasons?: RateReason[]
  publishedRate?: number
  taxBasis?: TaxBasis | null
  canSetRate?: boolean
  rateVarianceConfirmPct?: number
  onBlockedChange?: (blocked: boolean) => void
  onLineChange?: (next: RateLine, patch: Partial<RateLine>) => void
}) {
  let latest = props.initial
  function Harness() {
    const [line, setLine] = useState<RateLine>(props.initial)
    latest = line
    return (
      <CurrencyRateField
        line={line}
        home={props.home ?? "UGX"}
        currencies={props.currencies ?? CURRENCIES}
        inclusive={props.inclusive}
        preview={props.preview}
        reasons={props.reasons ?? REASONS}
        publishedRate={props.publishedRate}
        taxBasis={props.taxBasis}
        canSetRate={props.canSetRate}
        rateVarianceConfirmPct={props.rateVarianceConfirmPct}
        onBlockedChange={props.onBlockedChange}
        change={(patch) => {
          setLine((prev) => {
            const next = { ...prev, ...patch }
            latest = next
            props.onLineChange?.(next, patch)
            return next
          })
        }}
      />
    )
  }
  return {
    getLine: () => latest,
    mount: () => act(async () => root.render(<Harness />)),
  }
}

it("P0-01: switching currency clears fixed_rate.amount, preserves basis & reason, focuses input, and shows Published placeholder", async () => {
  const changes: Partial<RateLine>[] = []
  const h = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 0,
        currency: "UGX",
        basis: "net",
        reason_code: "RATE-PROMO",
        note: "Corporate repeat guest",
      },
    },
    preview: {
      nightly: [{ entry: 350000, published: 629768 }],
      cut_pct: 44.4,
    },
    publishedRate: 629768,
    onLineChange: (_next, patch) => changes.push(patch),
  })
  await h.mount()

  const rateInput = host.querySelector('input[type="number"]') as HTMLInputElement
  expect(rateInput).not.toBeNull()
  await act(async () => setInputValue(rateInput, "350000"))
  expect(h.getLine().fixed_rate?.amount).toBe(350000)

  const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
  expect(currencySelect).not.toBeNull()
  await act(async () => setSelectValue(currencySelect, "USD"))

  const after = h.getLine().fixed_rate
  expect(after?.currency).toBe("USD")
  expect(after?.amount).toBe(0)
  expect(after?.basis).toBe("net")
  expect(after?.reason_code).toBe("RATE-PROMO")
  expect(after?.note).toBe("Corporate repeat guest")
  expect(rateInput.value).toBe("")
  expect(document.activeElement).toBe(rateInput)
  expect(rateInput.placeholder).toContain("Published: USD 150.00")
  expect(changes.at(-1)?.fixed_rate?.amount).toBe(0)
})

it("P3-01: omits 'Locked rate' line when fixed_rate currency equals home currency, but renders it for foreign currency", async () => {
  const homeHarness = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350000,
        currency: "UGX",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    preview: {
      fx_rate: 1,
      fx_date: "2026-12-10",
    },
  })
  await homeHarness.mount()
  expect(host.textContent).not.toContain("Locked rate:")

  await act(async () => root.unmount())
  root = createRoot(host)

  const fxHarness = renderHarness({
    initial: {
      id: 2,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 150,
        currency: "USD",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    preview: {
      fx_rate: 4198.45,
      fx_date: "2026-12-10",
    },
  })
  await fxHarness.mount()
  expect(host.textContent).toContain("Locked rate: 1 USD = 4,198.45 UGX")
})

it("P3-02: switching currency before Pencil previews published rate in chosen currency without creating fixed_rate", async () => {
  const onLineChange = vi.fn()
  const h = renderHarness({
    initial: { id: 1, supervisor: "", pin: "" },
    inclusive: true,
    publishedRate: 629768,
    onLineChange,
  })
  await h.mount()

  expect(h.getLine().fixed_rate).toBeUndefined()
  const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
  await act(async () => setSelectValue(currencySelect, "USD"))

  // Published nightly rate converted at USD book rate (629768 / 4198.45 = 150.00) shown read-only
  expect(host.textContent).toContain("Published: USD 150.00")
  expect(host.querySelector('input[type="number"]')).toBeNull()
  expect(h.getLine().fixed_rate).toBeUndefined()
  expect(onLineChange).not.toHaveBeenCalled()

  // Pressing Pencil creates fixed_rate in the chosen currency
  const pencil = host.querySelector('button[aria-label="Edit nightly rate"]') as HTMLButtonElement
  expect(pencil).not.toBeNull()
  await act(async () => pencil.click())
  expect(h.getLine().fixed_rate).toEqual({
    amount: 0,
    currency: "USD",
    basis: "gross",
    reason_code: "",
    note: "",
  })
})

it("P0-04 UI: labels tax basis select with ERP tax_basis ('incl. VAT 18%' / 'excl. VAT 18%') without duplicating %", async () => {
  const h = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 110.5,
        currency: "GBP",
        basis: "net",
        reason_code: "",
        note: "",
      },
    },
    taxBasis: { label: "VAT", rate: 18, inclusive: true, determined: true },
  })
  await h.mount()

  const basisSelect = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  expect(basisSelect).not.toBeNull()
  const gross = basisSelect.querySelector('option[value="gross"]') as HTMLOptionElement
  const net = basisSelect.querySelector('option[value="net"]') as HTMLOptionElement
  expect(gross.textContent).toBe("incl. VAT 18%")
  expect(net.textContent).toBe("excl. VAT 18%")
  expect(gross.disabled).toBe(false)
  expect(net.disabled).toBe(false)

  // Also verify label already containing '%' (e.g. "VAT 18%") is not duplicated into "VAT 18% 18%"
  await act(async () => root.unmount())
  root = createRoot(host)
  const h2 = renderHarness({
    initial: {
      id: 2,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 110.5,
        currency: "GBP",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    taxBasis: { label: "VAT 18%", rate: 18, inclusive: 1, determined: 1 },
  })
  await h2.mount()
  const basisSelect2 = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  expect((basisSelect2.querySelector('option[value="gross"]') as HTMLOptionElement).textContent).toBe("incl. VAT 18%")
  expect((basisSelect2.querySelector('option[value="net"]') as HTMLOptionElement).textContent).toBe("excl. VAT 18%")
  // Fractional tax rate (e.g. 16.5%) formats cleanly via Intl.NumberFormat without .toFixed(2)
  await act(async () => root.unmount())
  root = createRoot(host)
  const h3 = renderHarness({
    initial: {
      id: 3,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 110.5,
        currency: "GBP",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    taxBasis: { label: "VAT", rate: 16.5, inclusive: true, determined: true },
  })
  await h3.mount()
  const basisSelect3 = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  expect((basisSelect3.querySelector('option[value="gross"]') as HTMLOptionElement).textContent).toBe("incl. VAT 16.5%")
  expect((basisSelect3.querySelector('option[value="net"]') as HTMLOptionElement).textContent).toBe("excl. VAT 16.5%")
})

it("P0-04 / P2-1 UI: real undetermined bridge shape (determined: 0, inclusive: 0) on inclusive property keeps incl. enabled and disables excl. with KMR-RATE-003", async () => {
  // Real shipped bridge returns { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 }.
  // Case 1: inclusive prop omitted (as in BookingDialog before wiring) with loc.rates_include_tax = true
  mockLocaleState.rates_include_tax = true
  mockLocaleState.tax_basis = { label: "Sales tax not set up", rate: 0, inclusive: 0, determined: 0 }
  const omittedPropHarness = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 600000,
        currency: "UGX",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    inclusive: undefined,
    taxBasis: undefined,
  })
  await omittedPropHarness.mount()

  const selectOmitted = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  const grossOmitted = selectOmitted.querySelector('option[value="gross"]') as HTMLOptionElement
  const netOmitted = selectOmitted.querySelector('option[value="net"]') as HTMLOptionElement
  expect(grossOmitted.disabled).toBe(false)
  expect(netOmitted.disabled).toBe(true)
  expect(netOmitted.title).toContain("KMR-RATE-003")
  expect(host.textContent).toContain("Enter the rate tax-inclusive")
  expect(host.textContent).not.toContain("Enter the rate tax-exclusive")

  // Case 2: inclusive={true} explicitly passed with real bridge { determined: false, inclusive: false }
  await act(async () => root.unmount())
  root = createRoot(host)
  const inclusiveHarness = renderHarness({
    initial: {
      id: 2,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 600000,
        currency: "UGX",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    inclusive: true,
    taxBasis: { label: "Sales tax not set up", rate: 0, inclusive: false, determined: false },
  })
  await inclusiveHarness.mount()

  const selectInc = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  const grossInc = selectInc.querySelector('option[value="gross"]') as HTMLOptionElement
  const netInc = selectInc.querySelector('option[value="net"]') as HTMLOptionElement
  expect(grossInc.disabled).toBe(false)
  expect(netInc.disabled).toBe(true)
  expect(netInc.title).toContain("KMR-RATE-003")
  expect(host.textContent).toContain("Enter the rate tax-inclusive")

  // Case 3: Exclusive property -> gross ("incl.") is mismatched and disabled
  await act(async () => root.unmount())
  root = createRoot(host)
  mockLocaleState.rates_include_tax = false
  const exclusiveHarness = renderHarness({
    initial: {
      id: 3,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 500000,
        currency: "UGX",
        basis: "net",
        reason_code: "",
        note: "",
      },
    },
    inclusive: false,
    taxBasis: { label: "Sales tax not set up", rate: 0, inclusive: false, determined: false },
  })
  await exclusiveHarness.mount()

  const selectExc = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  const grossExc = selectExc.querySelector('option[value="gross"]') as HTMLOptionElement
  const netExc = selectExc.querySelector('option[value="net"]') as HTMLOptionElement
  expect(grossExc.disabled).toBe(true)
  expect(netExc.disabled).toBe(false)
  expect(grossExc.title).toContain("KMR-RATE-003")
  expect(host.textContent).toContain("Enter the rate tax-exclusive")
})

it("P2-3: switching UGX 350,000 -> USD with stale UGX preview does not render '1 USD = 1 UGX', stale -44.4%, or stale sign-off", async () => {
  const staleUgxPreview: Preview = {
    currency: "UGX",
    home_currency: "UGX",
    fx_rate: 1,
    fx_date: "2026-12-10",
    nightly: [{ entry: 350000, published: 629768 }],
    cut_pct: 44.4,
    needs_supervisor: true,
    supervisors: [{ user: "gm@tankhill.local", full_name: "General Manager" }],
  }
  const h = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350000,
        currency: "UGX",
        basis: "gross",
        reason_code: "",
        note: "",
      },
    },
    inclusive: true,
    preview: staleUgxPreview,
    publishedRate: 629768,
  })
  await h.mount()

  // Before switch: UGX preview is live -> shows -44.4% and Manager PIN, hides home Locked rate
  expect(host.textContent).toContain("−44.4%")
  expect(host.querySelector('input[aria-label="Manager PIN"]')).not.toBeNull()
  expect(host.textContent).not.toContain("Locked rate:")

  // Switch currency UGX -> USD while the same stale UGX preview prop remains passed in
  const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
  await act(async () => setSelectValue(currencySelect, "USD"))

  expect(h.getLine().fixed_rate?.currency).toBe("USD")
  expect(h.getLine().fixed_rate?.amount).toBe(0)
  expect(host.textContent).not.toContain("1 USD = 1 UGX")
  expect(host.textContent).not.toContain("Locked rate:")
  expect(host.textContent).not.toContain("−44.4%")
  expect(host.querySelector('input[aria-label="Manager PIN"]')).toBeNull()
  expect(host.querySelector('select[aria-label="Reason code"]')).toBeNull()
  const rateInput = host.querySelector('input[type="number"]') as HTMLInputElement
  expect(rateInput.placeholder).toContain("Published: USD 150.00")

  // Even after typing a USD amount before the new USD quote returns, stale UGX preview must stay suppressed
  await act(async () => setInputValue(rateInput, "150"))
  expect(host.textContent).not.toContain("1 USD = 1 UGX")
  expect(host.textContent).not.toContain("Locked rate:")
  expect(host.textContent).not.toContain("−44.4%")
  expect(host.querySelector('input[aria-label="Manager PIN"]')).toBeNull()
})

it("P3-5: FixedRateSignOff forwards onBlockedChange when supervisors list is empty", async () => {
  const onBlockedChange = vi.fn()
  const line: RateLine = {
    id: 1,
    supervisor: "",
    pin: "",
    fixed_rate: {
      amount: 100,
      currency: "USD",
      basis: "gross",
      reason_code: "RATE-PROMO",
      note: "",
    },
  }
  await act(async () =>
    root.render(
      <FixedRateSignOff
        line={line}
        preview={{ currency: "USD", needs_supervisor: true, supervisors: [] }}
        reasons={REASONS}
        canSetRate={false}
        change={() => {}}
        onBlockedChange={onBlockedChange}
      />,
    ),
  )

  expect(host.textContent).toContain("KMR-PIN-001")
  expect(host.querySelector('[data-blocked="true"]')).not.toBeNull()
  expect(onBlockedChange).toHaveBeenCalledWith(true)
})

it("K-RATE-GUARD (P0-01): preview over threshold renders variance confirmation checkbox, blocks submit until ticked, and resets on amount or currency change", async () => {
  const onBlockedChange = vi.fn()
  const preview: Preview = {
    currency: "USD",
    home_currency: "UGX",
    fx_rate: 4198.45,
    fx_date: "2026-12-10",
    nightly: [{ entry: 1469457500, published: 629768 }],
    total_home: 1469457500,
    total_quote_currency: 350000,
    raise_pct: 233233.1,
    raise_allowed: true,
    needs_supervisor: false,
  }
  const h = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350000,
        currency: "USD",
        basis: "gross",
        reason_code: "RATE-PROMO",
        note: "",
      },
    },
    canSetRate: true,
    rateVarianceConfirmPct: 100,
    preview,
    publishedRate: 629768,
    onBlockedChange,
  })
  await h.mount()

  const label = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
  expect(label).not.toBeNull()
  expect(label.textContent).toContain(
    "I checked the amount and currency (≈ UGX 1,469,457,500 a night, +233,233.1%)",
  )
  const checkbox = label.querySelector('input[type="checkbox"]') as HTMLInputElement
  expect(checkbox).not.toBeNull()
  expect(checkbox.checked).toBe(false)
  expect(onBlockedChange).toHaveBeenLastCalledWith(true)
  expect(rateProblem(h.getLine(), preview, REASONS, true, 100)).toBeTruthy()

  // Ticking the checkbox unblocks submit and records confirm_variance=true
  await act(async () => checkbox.click())
  expect(h.getLine().fixed_rate?.confirm_variance).toBe(true)
  expect(checkbox.checked).toBe(true)
  expect(onBlockedChange).toHaveBeenLastCalledWith(false)
  expect(rateProblem(h.getLine(), preview, REASONS, true, 100)).toBe("")

  // Changing the amount resets confirmation to unchecked and blocks again
  const rateInput = host.querySelector('input[type="number"]') as HTMLInputElement
  await act(async () => setInputValue(rateInput, "350001"))
  expect(h.getLine().fixed_rate?.confirm_variance).toBe(false)
  expect(checkbox.checked).toBe(false)
  expect(onBlockedChange).toHaveBeenLastCalledWith(true)
  expect(rateProblem(h.getLine(), preview, REASONS, true, 100)).toBeTruthy()

  // Re-tick then switch currency -> confirmation resets to false and amount clears
  await act(async () => checkbox.click())
  expect(h.getLine().fixed_rate?.confirm_variance).toBe(true)
  const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
  await act(async () => setSelectValue(currencySelect, "GBP"))
  expect(h.getLine().fixed_rate?.currency).toBe("GBP")
  expect(h.getLine().fixed_rate?.amount).toBe(0)
  expect(h.getLine().fixed_rate?.confirm_variance).toBe(false)
})

it("K-RATE-GUARD (P0-01): symmetric negative variance (-99.9%) renders checkbox and threshold 0 disables it", async () => {
  const lowPreview: Preview = {
    currency: "UGX",
    home_currency: "UGX",
    fx_rate: 1,
    fx_date: "2026-12-10",
    nightly: [{ entry: 350, published: 629768 }],
    total_home: 350,
    total_quote_currency: 350,
    cut_pct: 99.94,
    raise_allowed: true,
    needs_supervisor: false,
  }
  const h = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350,
        currency: "UGX",
        basis: "gross",
        reason_code: "RATE-PROMO",
        note: "",
      },
    },
    canSetRate: true,
    rateVarianceConfirmPct: 50,
    preview: lowPreview,
    publishedRate: 629768,
  })
  await h.mount()

  const label = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
  expect(label).not.toBeNull()
  expect(label.textContent).toContain("I checked the amount and currency (≈ UGX 350 a night, -99.9%)")
  expect(rateProblem(h.getLine(), lowPreview, REASONS, true, 50)).toBeTruthy()

  // Threshold 0 disables the checkbox and submit block
  await act(async () => root.unmount())
  root = createRoot(host)
  const hOff = renderHarness({
    initial: {
      id: 2,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350,
        currency: "UGX",
        basis: "gross",
        reason_code: "RATE-PROMO",
        note: "",
      },
    },
    canSetRate: true,
    rateVarianceConfirmPct: 0,
    preview: lowPreview,
    publishedRate: 629768,
  })
  await hOff.mount()
  expect(host.querySelector("[data-rate-variance-confirm]")).toBeNull()
  expect(rateProblem(hOff.getLine(), lowPreview, REASONS, true, 0)).toBe("")
})

it("K-RATE-GUARD (P1-06): stale foreign FX renders amber age badge pre-Pencil and in edit mode, hidden for fresh or home currency", async () => {
  const currenciesWithAge: PriceCurrency[] = [
    { currency: "UGX", status: "Available", rate: 1, rate_date: "2026-12-10", age_days: 0, stale: false },
    { currency: "USD", status: "Available", rate: 4198.45, rate_date: "2026-12-01", age_days: 9, stale: true },
    { currency: "EUR", status: "Available", rate: 4545.45, rate_date: "2026-12-09", age_days: 1, stale: true },
    { currency: "GBP", status: "Available", rate: 5434.78, rate_date: "2026-12-10", age_days: 0, stale: false },
  ]
  const h = renderHarness({
    initial: { id: 1, supervisor: "", pin: "" },
    currencies: currenciesWithAge,
    publishedRate: 629768,
  })
  await h.mount()

  // Home currency UGX -> no stale badge
  expect(host.querySelector("[data-fx-stale-badge]")).toBeNull()

  // Pre-Pencil select stale USD -> amber badge rendered
  const currencySelect = host.querySelector('select[aria-label="Currency"]') as HTMLSelectElement
  await act(async () => setSelectValue(currencySelect, "USD"))
  const prePencilBadge = host.querySelector("[data-fx-stale-badge]") as HTMLElement
  expect(prePencilBadge).not.toBeNull()
  expect(prePencilBadge.textContent).toContain("Rate from 1 Dec 2026 (9 days old)")

  // Press Pencil -> badge remains visible while editing
  const pencil = host.querySelector('button[aria-label="Edit nightly rate"]') as HTMLButtonElement
  await act(async () => pencil.click())
  const editBadge = host.querySelector("[data-fx-stale-badge]") as HTMLElement
  expect(editBadge).not.toBeNull()
  expect(editBadge.textContent).toContain("Rate from 1 Dec 2026 (9 days old)")

  // Singular 1-day-old stale EUR -> singular wording
  await act(async () => setSelectValue(currencySelect, "EUR"))
  const singularBadge = host.querySelector("[data-fx-stale-badge]") as HTMLElement
  expect(singularBadge).not.toBeNull()
  expect(singularBadge.textContent).toContain("Rate from 9 Dec 2026 (1 day old)")

  // Fresh GBP -> no badge
  await act(async () => setSelectValue(currencySelect, "GBP"))
  expect(host.querySelector("[data-fx-stale-badge]")).toBeNull()

  // Home UGX -> no badge
  await act(async () => setSelectValue(currencySelect, "UGX"))
  expect(host.querySelector("[data-fx-stale-badge]")).toBeNull()
})

it("K-RATE-GUARD R1 (P1-2): UGX 350 on UGX 629,768 at threshold 100 renders checkbox and blocks submit", async () => {
  const lowPreview100: Preview = {
    currency: "UGX",
    amount: 350,
    basis: "gross",
    home_currency: "UGX",
    fx_rate: 1,
    fx_date: "2026-12-10",
    nightly: [{ entry: 350, published: 629768 }],
    total_home: 350,
    total_quote_currency: 350,
    raise_allowed: true,
    needs_supervisor: false,
  }
  const hLow = renderHarness({
    initial: {
      id: 1,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350,
        currency: "UGX",
        basis: "gross",
        reason_code: "RATE-PROMO",
        note: "",
      },
    },
    canSetRate: true,
    rateVarianceConfirmPct: 100,
    preview: lowPreview100,
    publishedRate: 629768,
  })
  await hLow.mount()
  const lowLabel = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
  expect(lowLabel).not.toBeNull()
  expect(lowLabel.textContent).toContain("I checked the amount and currency (≈ UGX 350 a night, -99.9%)")
  expect(rateProblem(hLow.getLine(), lowPreview100, REASONS, true, 100)).toBeTruthy()
})

it("K-RATE-GUARD R1 (P2-1): all-zero published night renders confirmation checkbox without misleading 0% or NaN", async () => {
  const zeroPubPreview: Preview = {
    currency: "USD",
    amount: 350000,
    basis: "gross",
    home_currency: "UGX",
    fx_rate: 4198.45,
    fx_date: "2026-12-10",
    nightly: [{ entry: 1469457500, published: 0 }],
    total_home: 1469457500,
    total_quote_currency: 350000,
    raise_allowed: true,
    needs_supervisor: false,
    variance_pct: null,
    variance_published_home: 0,
    variance_entry_home: 1469457500,
    needs_variance_confirmation: true,
    rate_variance_confirm_pct: 100,
  }
  const hZero = renderHarness({
    initial: {
      id: 2,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 350000,
        currency: "USD",
        basis: "gross",
        reason_code: "RATE-PROMO",
        note: "",
      },
    },
    canSetRate: true,
    rateVarianceConfirmPct: 100,
    preview: zeroPubPreview,
  })
  await hZero.mount()
  const zeroLabel = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
  expect(zeroLabel).not.toBeNull()
  expect(zeroLabel.textContent).toContain("UGX 1,469,457,500")
  expect(zeroLabel.textContent).not.toContain("0%")
  expect(zeroLabel.textContent).not.toContain("NaN")
  expect(rateProblem(hZero.getLine(), zeroPubPreview, REASONS, true, 100)).toBeTruthy()
})

it("K-RATE-GUARD R1 (P3-2): near-threshold +100.0001588% at threshold 100 displays +100.0002%, never +100%", async () => {
  const nearThresholdPreview: Preview = {
    currency: "UGX",
    amount: 1259537,
    basis: "gross",
    home_currency: "UGX",
    fx_rate: 1,
    fx_date: "2026-12-10",
    nightly: [{ entry: 1259537, published: 629768 }],
    total_home: 1259537,
    total_quote_currency: 1259537,
    raise_allowed: true,
    needs_supervisor: false,
    variance_pct: 100.0001587886,
    variance_published_home: 629768,
    variance_entry_home: 1259537,
    needs_variance_confirmation: true,
    rate_variance_confirm_pct: 100,
  }
  const hNear = renderHarness({
    initial: {
      id: 3,
      supervisor: "",
      pin: "",
      fixed_rate: {
        amount: 1259537,
        currency: "UGX",
        basis: "gross",
        reason_code: "RATE-PROMO",
        note: "",
      },
    },
    canSetRate: true,
    rateVarianceConfirmPct: 100,
    preview: nearThresholdPreview,
  })
  await hNear.mount()
  const nearLabel = host.querySelector("[data-rate-variance-confirm]") as HTMLLabelElement
  expect(nearLabel).not.toBeNull()
  expect(nearLabel.textContent).toContain("+100.0002%")
  expect(nearLabel.textContent).not.toContain("+100%)")
})
