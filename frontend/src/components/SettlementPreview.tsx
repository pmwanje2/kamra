import { useEffect, useMemo, useState } from "react"
import { call } from "../lib/api"
import { serverError } from "../lib/resource"
import { currencyText, formatFxRate, tariffDate } from "./ContractTariff"
import { t, tn } from "../lib/i18n"
import { moneyDigits, moneyLocale } from "../lib/money"
import { decimalRatio } from "../lib/decimalRatio"

type Quote = {
  home_decimals?: number
  fx_amount?: number
  rate: number
  rate_date: string
  age_days?: number | null
  stale?: boolean
  currency: string
  home_currency: string
  home_amount: number
  quote_id: string
}

type Result = { key: string; quote?: Quote; error?: string }

function askQuote(key: string, args: Record<string, unknown>): Promise<Result> {
  return call<Quote>("kamra.ledger.payment_rate", args)
    .then((quote) => !quote?.quote_id || !Number.isFinite(quote.rate) || quote.rate <= 0 ||
        !quote.currency || !quote.home_currency || !quote.rate_date || !Number.isFinite(quote.home_amount)
      ? { key, error: t("The stay currency exchange rate is unavailable.") }
      : { key, quote })
    .catch((e) => ({ key, error: serverError(e) }))
}

/** One quote for each payment line in another currency. A new `refusal` asks again: the rate may have changed. */
export function useSettlementQuotes(property: string, lines: { currency?: string; amount: string; folio?: string }[],
  refusal?: string | null) {
  const [results, setResults] = useState<Record<string, Result>>({})
  const keyOf = ({ currency, amount, folio }: (typeof lines)[number]) =>
    property && currency && Number(amount) > 0 ? JSON.stringify([property, currency, Number(amount), folio]) : ""
  const wanted = JSON.stringify([...new Set(lines.map(keyOf).filter(Boolean))].sort())
  const keys = useMemo(() => JSON.parse(wanted) as string[], [wanted])
  useEffect(() => {
    let active = true
    for (const key of keys) {
      const [property, currency, amount, folio] = JSON.parse(key)
      void askQuote(key, { property, currency, amount, ...(folio && { folio }) })
        .then((result) => { if (active) setResults((known) => ({ ...known, [key]: result })) })
    }
    return () => { active = false }
  }, [keys, refusal])
  return (line: (typeof lines)[number]) => results[keyOf(line)] as Result | undefined
}

export function useSettlementQuote(
  property: string,
  currency: string,
  amount: number,
  { folio, reservation, refusal }: { folio?: string; reservation?: string; refusal?: string | null } = {},
) {
  const key = JSON.stringify([property, currency, amount, folio, reservation])
  const [result, setResult] = useState<Result>()
  useEffect(() => {
    if (!currency || !property || !(amount > 0)) return
    let active = true
    void askQuote(key, { property, currency, amount, ...(folio && { folio }), ...(reservation && { reservation }) })
      .then((next) => { if (active) setResult(next) })
    return () => {
      active = false
    }
  }, [property, currency, amount, folio, reservation, key, refusal])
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
  const showStaleBadge = Boolean(
    q.stale && q.age_days != null && Number.isFinite(q.age_days) && q.rate_date,
  )
  return <dl className="w-full rounded-xl border border-line bg-canvas/80 p-3.5 text-xs" aria-live="polite">
    {showStaleBadge && q.age_days != null && (
      <div className="mb-2">
        <span
          data-fx-stale-badge
          role="status"
          className="inline-flex items-center rounded-full border border-warning-line bg-warning-subtle px-2 py-0.5 text-xs font-semibold text-warning-ink"
        >
          {tn(
            q.age_days,
            "Rate from {date} ({n} day old)",
            "Rate from {date} ({n} days old)",
            { date: tariffDate(q.rate_date, locale) },
          )}
        </span>
      </div>
    )}
    {facts.map(([label, value]) => <div key={label} className="flex items-center justify-between gap-3 py-1">
      <dt>{label}</dt><dd className="text-right font-semibold tabular-nums">{value}</dd>
    </div>)}
    <SettlementBalance currency={q.home_currency} decimals={homeDigits} amount={q.home_amount} balance={balance} />
  </dl>
}

function formatBalance(currency: string, units: bigint, scale: bigint, decimals?: number) {
  const locale = moneyLocale()
  const places = scale.toString().length - 1
  const fraction = (units % scale).toString().padStart(places, "0").replace(/0+$/, "")
    .padEnd(moneyDigits(currency, decimals), "0")
  // Let Intl group the whole units and place the separator without converting the balance to a float.
  const parts = new Intl.NumberFormat(locale, { minimumFractionDigits: fraction ? 1 : 0 })
    .formatToParts(units / scale)
  const amount = parts.map(part => part.type === "fraction"
    ? fraction.replace(/\d/g, digit => Number(digit).toLocaleString(locale)) : part.value).join("")
  return `${currency} ${amount}`
}

export function SettlementBalance({ currency, amount, balance, cash = false, decimals }: {
  currency: string; amount: number; balance?: number | null; cash?: boolean; decimals?: number
}) {
  if (balance == null || !Number.isFinite(balance) || balance <= 0 || !Number.isFinite(amount)) return null
  const [due, dueScale] = decimalRatio(balance)
  const [received, receiptScale] = decimalRatio(amount)
  const scale = dueScale > receiptScale ? dueScale : receiptScale
  const rest = due * (scale / dueScale) - received * (scale / receiptScale)
  const giveChange = cash && rest < 0n

  const formatted = formatBalance(currency, rest < 0n ? -rest : rest, scale, decimals)
  const tone = rest === 0n ? "bg-success-subtle text-success-ink border-success-line"
    : rest > 0n ? "bg-warning-subtle text-warning-ink border-warning-line" : "bg-info-subtle text-info-ink border-info-line"
  return <div className="mt-2 flex flex-wrap items-center justify-between gap-3 border-t border-line pt-2.5">
    <dt className={`rounded-full border px-2 py-1 font-medium ${tone}`}>
      {giveChange ? t("Change to give {amount}", { amount: formatted })
        : rest === 0n ? t("Settled in full") : rest > 0n ? t("Remaining balance") : t("Credit on folio")}
    </dt>
    {!giveChange && <dd className="font-bold tabular-nums">{formatted}</dd>}
    {rest < 0n && !giveChange && <dd className="w-full text-info-ink">
      {t("Full tender posts to the folio; do not hand out cash change.")}
    </dd>}
  </div>
}
