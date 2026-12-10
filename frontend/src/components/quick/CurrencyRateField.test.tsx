// @vitest-environment jsdom
import { act, useState } from "react"
import { createRoot, type Root } from "react-dom/client"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import type { TaxBasis } from "../../lib/api"
import type { Preview, PriceCurrency, RateReason } from "../../lib/quickReservation"
import CurrencyRateField, { type RateLine } from "./CurrencyRateField"

vi.mock("../../lib/money", async (original) => {
  const money = await original<typeof import("../../lib/money")>()
  const locale = () => ({
    ...money.locale(),
    locale: "en-UG",
    currency: "UGX",
    currency_symbol: "UGX ",
    decimals: 0,
    currency_decimals: { UGX: 0, USD: 2, GBP: 2, EUR: 2 },
    tax_basis: null,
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
  onLineChange?: (next: RateLine, patch: Partial<RateLine>) => void
}) {
  let latest = props.initial
  function Harness() {
    const [line, setLine] = useState<RateLine>(props.initial)
    latest = line
    const extra = {
      ...(props.publishedRate !== undefined ? { publishedRate: props.publishedRate } : {}),
      ...(props.taxBasis !== undefined ? { taxBasis: props.taxBasis } : {}),
    }
    return (
      <CurrencyRateField
        line={line}
        home={props.home ?? "UGX"}
        currencies={props.currencies ?? CURRENCIES}
        inclusive={props.inclusive ?? true}
        preview={props.preview}
        reasons={props.reasons ?? REASONS}
        change={(patch) => {
          setLine((prev) => {
            const next = { ...prev, ...patch }
            latest = next
            props.onLineChange?.(next, patch)
            return next
          })
        }}
        {...(extra as Record<string, unknown>)}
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
})

it("P0-04 UI: when tax_basis.determined is false, disables the mismatched basis option with KMR-RATE-003 explanation", async () => {
  // Inclusive property -> net ("excl.") is mismatched and disabled
  const inclusiveHarness = renderHarness({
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
    inclusive: true,
    taxBasis: { label: "", rate: 0, inclusive: true, determined: false },
  })
  await inclusiveHarness.mount()

  const selectInc = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  const grossInc = selectInc.querySelector('option[value="gross"]') as HTMLOptionElement
  const netInc = selectInc.querySelector('option[value="net"]') as HTMLOptionElement
  expect(grossInc.disabled).toBe(false)
  expect(netInc.disabled).toBe(true)
  expect(netInc.title).toContain("KMR-RATE-003")
  expect(host.textContent).toContain("KMR-RATE-003")

  // Exclusive property -> gross ("incl.") is mismatched and disabled
  await act(async () => root.unmount())
  root = createRoot(host)
  const exclusiveHarness = renderHarness({
    initial: {
      id: 2,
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
    taxBasis: { label: "", rate: 0, inclusive: false, determined: false },
  })
  await exclusiveHarness.mount()

  const selectExc = host.querySelector('select[aria-label="Tax basis"]') as HTMLSelectElement
  const grossExc = selectExc.querySelector('option[value="gross"]') as HTMLOptionElement
  const netExc = selectExc.querySelector('option[value="net"]') as HTMLOptionElement
  expect(grossExc.disabled).toBe(true)
  expect(netExc.disabled).toBe(false)
  expect(grossExc.title).toContain("KMR-RATE-003")
  expect(host.textContent).toContain("KMR-RATE-003")
})
