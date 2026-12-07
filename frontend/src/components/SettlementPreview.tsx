import { useEffect, useState } from "react"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import { currencyText, formatFxRate, tariffDate } from "./ContractTariff"
import { t } from "../lib/i18n"
import { moneyDigits, moneyLocale } from "../lib/money"

type Quote = {
  home_decimals?: number
  fx_amount?: number
  rate: number
  rate_date: string
  currency: string
  home_currency: string
  home_amount: number
  quote_id: string
}

export function useSettlementQuote(
  property: string,
  currency: string,
  amount: number,
  { folio, reservation }: { folio?: string; reservation?: string } = {},
) {
  const key = JSON.stringify([property, currency, amount, folio, reservation])
  const [result, setResult] = useState<{
    key: string
    quote?: Quote
    error?: string
  }>()
  useEffect(() => {
    if (!currency || !property || !(amount > 0)) return
    let active = true
    call<Quote>("kamra.ledger.payment_rate", { property, currency, amount, ...(folio && { folio }), ...(reservation && { reservation }) })
      .then((quote) => {
        if (!active) return
        if (!quote?.quote_id || !Number.isFinite(quote.rate) || quote.rate <= 0 ||
            !quote.currency || !quote.home_currency || !quote.rate_date || !Number.isFinite(quote.home_amount)) {
          setResult({ key, error: t("The stay currency exchange rate is unavailable.") })
          return
        }
        setResult({ key, quote })
      })
      .catch((e) => {
        if (active) setResult({ key, error: serverError(e) })
      })
    return () => {
      active = false
    }
  }, [property, currency, amount, folio, reservation, key])
  return result?.key === key ? result : undefined
}

export function SettlementPreview({
  result,
  amount,
  balance,
  decimals,
}: {
  decimals?: Readonly<Record<string, number>>
  result: ReturnType<typeof useSettlementQuote>
  amount: number
  balance?: number | null
}) {
  if (result?.error)
    return (
      <p role="alert" className="text-danger-ink">
        {result.error}
      </p>
    )
  const q = result?.quote
  if (!q)
    return (
      <p role="status">
        {t("Enter the currency and amount to preview the published rate.")}
      </p>
    )
  const locale = moneyLocale()
  const homeDigits = q.home_decimals ?? decimals?.[q.home_currency]
  const facts = [
    [t("Amount tendered"), currencyText(q.currency, q.fx_amount ?? amount, locale, decimals?.[q.currency])],
    [t("Exchange rate"), `1 ${q.currency} = ${formatFxRate(q.rate, locale)} ${q.home_currency}`],
    [t("Effective rate date"), tariffDate(q.rate_date, locale)],
    [t("Local equivalent"), currencyText(q.home_currency, q.home_amount, locale, homeDigits)],
  ]
  return <dl className="w-full rounded-xl border border-line bg-canvas/80 p-3.5 text-xs" aria-live="polite">
    {facts.map(([label, value]) => <div key={label} className="flex items-center justify-between gap-3 py-1">
      <dt>{label}</dt><dd className="text-right font-semibold tabular-nums">{value}</dd>
    </div>)}
    <SettlementBalance currency={q.home_currency} decimals={homeDigits} amount={q.home_amount} balance={balance} />
  </dl>
}

export function SettlementBalance({ currency, amount, balance, cash = false, decimals }: {
  currency: string; amount: number; balance?: number | null; cash?: boolean; decimals?: number
}) {
  if (balance == null || balance <= 0) return null
  const scale = 10 ** moneyDigits(currency, decimals)
  const rest = (Math.round(balance * scale) - Math.round(amount * scale)) / scale
  const giveChange = cash && rest < 0
  const formatted = currencyText(currency, Math.abs(rest), moneyLocale(), decimals)
  const tone = rest === 0 ? "bg-success-subtle text-success-ink border-success-line"
    : rest > 0 ? "bg-warning-subtle text-warning-ink border-warning-line" : "bg-info-subtle text-info-ink border-info-line"
  return <div className="mt-2 flex flex-wrap items-center justify-between gap-3 border-t border-line pt-2.5">
    <dt className={`rounded-full border px-2 py-1 font-medium ${tone}`}>
      {giveChange ? t("Change to give {amount}", { amount: formatted })
        : rest === 0 ? t("Settled in full") : rest > 0 ? t("Remaining balance") : t("Credit on folio")}
    </dt>
    {!giveChange && <dd className="font-bold tabular-nums">{formatted}</dd>}
    {rest < 0 && !giveChange && <dd className="w-full text-info-ink">
      {t("Full tender posts to the folio; do not hand out cash change.")}
    </dd>}
  </div>
}
