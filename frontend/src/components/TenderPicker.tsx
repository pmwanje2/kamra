import { useEffect, useState } from "react"
import { call } from "../lib/api"
import { useT } from "../lib/i18n"
import { formatFxRate, tariffDate } from "./ContractTariff"
import { formatDate } from "../lib/utils"
import { activeMoneyLocale, moneyDigits, moneyStep, roundMoney, type TenderMode } from "../lib/money"
import { decimalRatio } from "../lib/decimalRatio"
import { tenderTypeOf } from "../lib/tender"

export { tenderTypeOf }

type Vocabulary = {
  currency?: string
  payment_modes: string[]
  payment_tender_types?: Record<string, string>
  foreign_cash_mode?: string | null
  cash_fx_posting_mode?: string | null
  cashier_allowed_modes?: string[] | null
  tender_modes?: TenderMode[] | null
  fx_currencies?: string[]
}
type Rate = {
  currency_decimals?: number
  currency: string
  rate_date: string
  age_days?: number | null
  stale?: boolean
  rate?: number
  settlement_rate?: number
  rate_type?: string
  valid_through?: string | null
  tenderable?: boolean
}
type Rates = { settlement_rates?: Rate[]; tender_rates?: Rate[] }
type PickerMode = TenderMode & {
  useForeignCash?: boolean
  /** a card with no settlement account in the other currencies this hotel takes */
  /** a card on the accounting link: it takes the currencies it has settlement accounts for */
  card?: boolean
}
type Choice = { mode: string; currency: string }
type SettlementRates = Readonly<Record<string, number>>

export function useTenderRates(property: string, enabled = true) {
  const [state, setState] = useState<{ property: string; data: Rates }>()
  useEffect(() => {
    if (!property || !enabled) return
    let active = true
    call<Rates>("kamra.ledger.list_exchange_rates", { property })
      .then((data) => { if (active) setState({ property, data }) })
      .catch(() => { if (active) setState(undefined) })
    return () => { active = false }
  }, [property, enabled])
  const data = state?.property === property ? state.data : undefined
  const rates = (data?.settlement_rates ?? data?.tender_rates ?? [])
    .filter((r) => r.tenderable !== false && Number(r.settlement_rate ?? r.rate) > 0)
  const today: SettlementRates = Object.fromEntries(
    rates.map((r) => [r.currency, Number(r.settlement_rate ?? r.rate)]),
  )
  const decimals: Record<string, number> = {}
  for (const rate of rates) {
    if (rate.currency_decimals != null) decimals[rate.currency] = rate.currency_decimals
  }
  const loaded = !property || !enabled || state?.property === property
  return { today, rates, decimals, loaded }
}

export function tenderModes(loc: Vocabulary, home: string, paymentLink = false): PickerMode[] {
  if (!home || (loc.tender_modes && loc.currency && loc.currency !== home)) return []
  const foreign = [...new Set((loc.fx_currencies ?? [])
    .map((c) => c.trim().toUpperCase()).filter((c) => /^[A-Z]{3}$/.test(c) && c !== home))]
  const codes = [home, ...foreign]
  const standalone = loc.tender_modes == null
  const mapped = loc.tender_modes ?? [
    ...loc.payment_modes.map((mode) => {
      const tt = tenderTypeOf(loc, mode)
      const takesForeign = tt === "Bank Transfer" || (tt === "Cash" && (mode !== "Cash" || loc.cash_fx_posting_mode !== null))
      const currencies = tt === "Foreign Cash"
        ? foreign
        : takesForeign ? codes : [home]
      return { mode, currencies }
    }),
    ...(paymentLink && loc.payment_tender_types?.["Payment Link"] ? [{ mode: "Payment Link", currencies: [home] }] : []),
  ]
  const gotForeignCash = mapped.some(({ mode }) => mode === "Foreign Cash")
  const cashCodes = mapped.filter(({ mode }) => mode === (gotForeignCash ? "Foreign Cash" : "Cash"))
    .flatMap(({ currencies }) => currencies.filter((c) => c !== home))
  const byMode = new Map<string, string[]>()
  for (const { mode, currencies } of mapped) {
    const tt = tenderTypeOf(loc, mode)
    const allowed = standalone && mode === "Cash" && tt === "Cash" && loc.cash_fx_posting_mode !== null
      ? [...currencies.filter((c) => c === home), ...cashCodes]
      : tt === "Foreign Cash"
        ? currencies.filter((c) => c !== home)
        // a card charges the currency of its settlement account, which only the posting matrix knows
        : tt === "Bank Transfer" || tt === "Cash" || (tt === "Card" && !standalone)
          ? currencies
          : currencies.filter((c) => c === home)
    byMode.set(mode, [...(byMode.get(mode) ?? []), ...allowed])
  }
  const legacyNotesMode = loc.cash_fx_posting_mode === undefined ? "Foreign Cash" : loc.cash_fx_posting_mode
  const notesMode = loc.foreign_cash_mode === undefined ? legacyNotesMode : loc.foreign_cash_mode
  if (standalone && notesMode && notesMode !== "Cash" && !byMode.has(notesMode) && foreign.length) {
    byMode.set(notesMode, foreign)
  }
  const cashUsesForeignNotes = loc.cash_fx_posting_mode === undefined || loc.cash_fx_posting_mode === "Foreign Cash"
  const allowedSet = Array.isArray(loc.cashier_allowed_modes) ? new Set(loc.cashier_allowed_modes) : null
  return [...byMode]
    .filter(([mode]) => !allowedSet || allowedSet.has(mode))
    .map(([mode, allowed]) => ({
      mode,
      currencies: standalone ? codes.filter(c => allowed.includes(c)) : [...new Set(allowed)],
      ...(standalone && mode === "Cash" && cashUsesForeignNotes && byMode.has("Foreign Cash") ? { useForeignCash: true } : {}),
      ...(!standalone && tenderTypeOf(loc, mode) === "Card" ? { card: true } : {}),
    }))
    .filter(({ currencies }) => currencies.length > 0)
}

/** Why a card takes the hotel's currency only, and what to do about it. */
export function cardAccountNote(t: ReturnType<typeof useT>["t"], modes: PickerMode[], mode: string, home: string) {
  const foreignIn = (listed: PickerMode[]) => [...new Set(listed.flatMap(({ currencies }) => currencies.filter(code => code !== home)))]
  const chosen = modes.find(item => item.mode === mode)
  const wanted = foreignIn(modes)
  if (!chosen?.card || !wanted.length || foreignIn([chosen]).length) return ""
  const others = modes.filter(item => item.card && foreignIn([item]).length)
  return others.length
    ? t("{mode} takes {home} only. Choose {method} to take {currencies}.",
      { mode: t(mode), home, method: others.map(item => t(item.mode)).join(", "), currencies: foreignIn(others).join(", ") })
    : t("{mode} takes {home} only. To take {currencies}, Finance adds a {mode} method with a settlement account in that currency, under Payment Methods.",
      { mode: t(mode), home, currencies: wanted.join(", ") })
}

export function NoPaymentMethods({ currency }: { currency?: string }) {
  const { t } = useT()
  return <p role="status" className="text-sm text-muted-ink">
    {currency ? t("No payment methods are available for {currency}", { currency }) : t("No payment methods are available.")}
  </p>
}

export function homeTenderModeNames(loc: Vocabulary, home: string): string[] {
  return tenderModes(loc, home).filter(({ currencies }) => currencies.includes(home)).map(({ mode }) => mode)
}

export function outletTenderModeNames(loc: Vocabulary & { currency: string; outlet_payment_modes: string[] }): string[] {
  const homeModes = homeTenderModeNames(loc, loc.currency)
  return loc.outlet_payment_modes.filter(mode => homeModes.includes(mode))
}

export function resolveTender(modes: TenderMode[], home: string, requested: Choice): Choice {
  const item = modes.find(({ mode }) => mode === requested.mode) ??
    modes.find(({ currencies }) => currencies.includes(home)) ?? modes[0]
  if (!item) return { mode: "", currency: "" }
  const currency = requested.currency
    ? item.mode === requested.mode && item.currencies.includes(requested.currency) ? requested.currency : ""
    : item.currencies.includes(home) ? home : ""
  return { mode: item.mode, currency }
}

export function tenderReady({ mode, currency }: Choice, home: string, rates: SettlementRates) {
  return !!(mode && currency && (currency === home || rates[currency] > 0))
}

function halfUp(numerator: bigint, denominator: bigint) {
  return (2n * numerator + denominator) / (2n * denominator)
}

function ceilDiv(numerator: bigint, denominator: bigint) {
  return (numerator + denominator - 1n) / denominator
}

/** A card or a wire is charged to the cent; notes come in what the guest has, with change. */
export function takesExact(loc: Parameters<typeof tenderTypeOf>[0], mode: string) {
  return ["Card", "Bank Transfer"].includes(tenderTypeOf(loc, mode))
}

/** The money that pays `balance`. Foreign notes cover it and leave change; a card or a wire takes the `nearest` amount,
 *  and the hotel clears the rounding. */
export function tenderAmount(balance: number, currency: string, home: string, rates: SettlementRates,
  decimals?: Readonly<Record<string, number>>, nearest = false) {
  if (!(balance > 0) || !currency) return ""
  if (currency === home) {
    const rounded = roundMoney(balance, currency, decimals?.[currency])
    return rounded > 0 ? String(rounded) : ""
  }
  const rate = rates[currency]
  if (!(rate > 0) || !Number.isFinite(rate) || !Number.isFinite(balance)) return ""
  const places = moneyDigits(currency, decimals?.[currency])
  const scale = 10n ** BigInt(places)
  const homeScale = 10n ** BigInt(moneyDigits(home, decimals?.[home]))
  const [due, dueScale] = decimalRatio(balance)
  const [price, priceScale] = decimalRatio(rate)
  let units = nearest ? halfUp(due * priceScale * scale, dueScale * price) : due * priceScale * scale / (dueScale * price)
  const posted = halfUp(units * price * homeScale, scale * priceScale)
  if (!nearest && posted * dueScale < due * homeScale) {
    const requiredHomeUnits = ceilDiv(due * homeScale, dueScale)
    // Half-up first reaches this receipt at (requiredHomeUnits - 1/2) home minor units.
    units = ceilDiv((2n * requiredHomeUnits - 1n) * scale * priceScale, 2n * price * homeScale)
  }
  const fraction = String(units % scale).padStart(places, "0").replace(/0+$/, "")
  return String(units / scale) + (fraction ? "." + fraction : "")
}

export function TenderInput({ currency, decimals, value, full, onChange, onFull, fullLabel }: {
  decimals?: number
  currency: string; value: string; full: string; onChange: (amount: string) => void
  fullLabel?: string
  onFull?: () => void
}) {
  const { t } = useT()
  return <div className="flex items-center gap-2">
    <label className="flex min-w-0 items-center gap-2 rounded-lg border border-control bg-surface px-2.5 py-1.5">
      <span className="text-xs font-medium text-muted-ink">{currency}</span>
      <input type="number" min="0" step={moneyStep(currency, decimals)} inputMode="decimal" aria-label={t("Amount collected")}
        className="w-24 min-w-0 text-right tabular-nums" value={value} onChange={e => onChange(e.target.value)} />
    </label>
    <button type="button" disabled={!full} className="rounded-full border px-2 py-1 text-xs disabled:opacity-50"
      onClick={onFull ?? (() => onChange(full))}>{fullLabel ?? t("Full amount")}</button>
  </div>
}

function bookRateDate(date: string, locale: string) {
  const formatted = formatDate(date)
  return formatted === date ? tariffDate(date, locale) : formatted
}

export default function TenderPicker({
  home, chosen, modes, rates = {}, rateDetails, onChange, onModeChange, fixedCurrency,
}: {
  home: string
  chosen: Choice
  modes: PickerMode[]
  rateDetails?: Rate[]
  rates?: SettlementRates
  onChange: (value: Choice) => void
  onModeChange?: (value: Choice) => void
  fixedCurrency?: string
}) {
  const { t } = useT()
  const active = modes.find(({ mode }) => mode === chosen.mode)
  const codes = fixedCurrency ? [fixedCurrency] : active?.currencies ?? []
  const selectedRate = chosen.currency !== home && rateDetails?.find(r => r.currency === chosen.currency)
  const locale = activeMoneyLocale()
  const disclosure = selectedRate && selectedRate.rate_type && {
    currency: selectedRate.currency, home, rate: formatFxRate(rates[selectedRate.currency], locale),
    type: selectedRate.rate_type, from: bookRateDate(selectedRate.rate_date, locale),
  }
  const homeOnly = !fixedCurrency && codes.length === 1 && codes[0] === home
  const foreignCurrencies = [...new Set(modes.flatMap(({ currencies }) => currencies.filter((c) => c !== home)))]
  const homeOnlyReason = cardAccountNote(t, modes, chosen.mode, home)
    || t("{mode} accepts {currency} only.", { mode: t(chosen.mode), currency: home })
  const displayed = homeOnly ? [home, ...foreignCurrencies] : codes
  const pill = (selected: boolean) => "rounded-lg border px-3 py-1.5 text-sm font-medium disabled:opacity-50 " +
    (selected ? "border-accent-control bg-accent-subtle text-accent-ink" : "border-line bg-surface text-secondary-ink")

  return (
    <div className="w-full min-w-0 space-y-2">
      <div role="group" aria-label={t("Payment mode")} className="flex flex-wrap gap-2">
        {modes.map(({ mode, currencies }) => (
          <button key={mode} type="button" aria-pressed={chosen.mode === mode} className={pill(chosen.mode === mode)}
            onClick={() => {
              if (chosen.mode === mode) return
              const enabled = currencies.filter(code => rates[code] > 0)
              const currency = fixedCurrency || (currencies.includes(home) ? home : enabled.length === 1 ? enabled[0] : "")
              ;(onModeChange ?? onChange)({ mode, currency })
            }}>
            {t(mode)}
          </button>
        ))}
      </div>
      {modes.length === 0 && <p className="text-xs">{t("No payment methods are available.")}</p>}
      {displayed.length > 0 && (
        <div role="group" aria-label={t("Tender currency")} className="space-y-1">
          <p className="text-xs">{t("Tender currency")}</p>
          <div className="flex flex-wrap gap-2">
            {displayed.map((code) => {
              const wrongMode = homeOnly && code !== home
              const noRate = !fixedCurrency && code !== home && !(rates[code] > 0)
              const reason = wrongMode ? homeOnlyReason
                : noRate ? t("No published rate for {currency} on the business date.", { currency: code }) : ""
              return (
                <button key={code} type="button" aria-pressed={code === chosen.currency}
                  title={reason || undefined} disabled={!!reason || !!fixedCurrency}
                  className={pill(code === chosen.currency)}
                  onClick={() => {
                    if (code !== chosen.currency)
                      onChange({
                        currency: code,
                        mode: active?.useForeignCash && code !== home
                          && modes.some((m) => m.mode === "Foreign Cash" && m.currencies.includes(code))
                          ? "Foreign Cash"
                          : chosen.mode,
                      })
                  }}>
                  {code}
                </button>
              )
            })}
          </div>
          {disclosure && <p className="text-xs tabular-nums text-muted-ink">
            {selectedRate.valid_through
              ? t("{currency} 1 = {home} {rate} · Book rate ({type}) · valid from {from} to {to}", {
                ...disclosure, to: bookRateDate(selectedRate.valid_through, locale),
              })
              : t("{currency} 1 = {home} {rate} · Book rate ({type}) · valid from {from}", disclosure)}
          </p>}
          {homeOnly && foreignCurrencies.length > 0 && <p className="text-xs">{homeOnlyReason}</p>}
          {!homeOnly && !fixedCurrency && codes.filter((code) => code !== home && !(rates[code] > 0)).map((code) =>
            <p key={code} className="text-xs">{t("No published rate for {currency} on the business date.", { currency: code })}</p>
          )}
        </div>
      )}
    </div>
  )
}
