import type { AddedNightPreview, AgreedTerms, ContractTariff, ReferenceCurrency, TariffReference } from "../lib/api"
import { t, useT } from "../lib/i18n"
import { activeMoneyLocale, moneyDigits, taxLabel } from "../lib/money"

export function currencyText(currency: string, amount: number, locale: string, decimals?: number) {
  const digits = moneyDigits(currency, decimals)
  return `${currency} ${amount.toLocaleString(locale, { minimumFractionDigits: digits, maximumFractionDigits: digits })}`
}

export function formatFxRate(rate: number, locale: string) {
  return rate.toLocaleString(locale, { useGrouping: true, maximumFractionDigits: rate >= 100 ? 2 : rate >= 1 ? 4 : 6 })
}

export function tariffDate(value: string, locale: string) {
  const date = new Date(`${value}T00:00:00Z`)
  if (!Number.isFinite(date.getTime())) return value
  return new Intl.DateTimeFormat(locale, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" })
    .format(date)
}

/** A rate plan's rounding rule (pricing.round_rate_amount): its step, else the currency's smallest unit. */
export function roundingRule(step: number | null | undefined, mode: string | null | undefined, locale: string) {
  const how = t(mode || "Nearest")
  return step ? t("Rounded to {step}, {mode}", { step: step.toLocaleString(locale), mode: how })
    : t("Rounded to the currency's smallest unit, {mode}", { mode: how })
}

/** What a rate plan's exchange rate lock (OPERA Exchange Type) means for the local price. */
export function fxLockNote(policy: string | null | undefined) {
  switch (policy) {
    case "Fixed at Check In": return t("Fixed at Check In: converted again at the check-in date's rate.")
    case "Current Date": return t("Current Date: each night converts at its posting date's rate.")
    default: return t("Fixed at Reservation: the local price is fixed when the stay is booked.")
  }
}

/** A server timestamp ("YYYY-MM-DD HH:MM:SS", the site's own clock) as the site shows it. */
export function tariffDateTime(value: string, locale: string) {
  const date = new Date(`${value.slice(0, 19).replace(" ", "T")}Z`)
  if (!Number.isFinite(date.getTime())) return value
  return new Intl.DateTimeFormat(locale, {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", timeZone: "UTC",
  }).format(date)
}

export function TariffNight({ tariff, agreed_rate, hideFx }: TariffReference & { hideFx?: boolean }) {
  const { t } = useT()
  const locale = activeMoneyLocale()
  if (!tariff || agreed_rate == null) return null
  // the stay's own first night: a stay shortened from the front or moved keeps its check-in night's scalars
  const first = tariff.nights?.[0] ?? { nightly: tariff.nightly, agreed_rate }
  // a stay over a tariff change: the nights priced apart from the first night
  const changes = (tariff.nights ?? []).filter((night) => night.nightly !== first.nightly || night.agreed_rate !== first.agreed_rate)
  const sameCurrency = Boolean(
    tariff.currency &&
      tariff.property_currency &&
      tariff.currency.trim().toUpperCase() === tariff.property_currency.trim().toUpperCase(),
  )
  const firstContract = currencyText(tariff.currency, first.nightly, locale)
  const firstHome = currencyText(tariff.property_currency, first.agreed_rate, locale)
  const firstSameAmount = sameCurrency && firstContract === firstHome
  return <span className="tabular-nums">{firstSameAmount
    ? t("{contract} / night", { contract: firstHome })
    : t(sameCurrency || hideFx || !tariff.fx_rate ? "{contract} / night · {home}" : "{contract} / night · {home} at {rate} ({date})", {
        contract: firstContract,
        home: firstHome,
        rate: tariff.fx_rate ? formatFxRate(tariff.fx_rate, locale) : "—",
        date: tariff.fx_date ? tariffDate(tariff.fx_date, locale) : "—",
      })}
    {changes.map((night) => {
      const nightContract = currencyText(tariff.currency, night.nightly, locale)
      const nightHome = currencyText(tariff.property_currency, night.agreed_rate, locale)
      return <span key={night.date} className="block text-xs text-secondary-ink">
        {sameCurrency && nightContract === nightHome
          ? t("{date}: {contract}", {
              date: tariffDate(night.date, locale),
              contract: nightHome,
            })
          : t("{date}: {contract} · {home}", {
              date: tariffDate(night.date, locale),
              contract: nightContract,
              home: nightHome,
            })}
      </span>
    })}
  </span>
}

export function StayRateNote({ stay, home, reference }: { stay: TariffReference; home: string; reference?: ReferenceCurrency | null }) {
  const { t } = useT()
  if (stay.pricing_basis === "fixed_home" && stay.fixed_rate_amount != null) {
    return <p className="mb-3 text-sm text-secondary-ink">{t("Fixed agreed rate: {amount} / night", {
      amount: currencyText(home, stay.fixed_rate_amount, activeMoneyLocale()),
    })}</p>
  }
  if (!stay.tariff) return null
  const sameFx = reference?.currency === stay.tariff.currency && reference.home_currency === stay.tariff.property_currency
    && reference.fx_rate === stay.tariff.fx_rate && reference.fx_date === stay.tariff.fx_date
  return <p className="mb-3 text-sm text-secondary-ink">
    {stay.pricing_basis === "fixed_foreign" ? t("Agreed contract rate") : t("Booked contract tariff")}: <TariffNight {...stay} hideFx={sameFx} />
  </p>
}

type FolioReference = ReferenceCurrency & { paid_reference?: number; fx_lock_policy?: string; fx_rate_diff_reference?: number; home_balance?: number }

/** The folio in its reference currency, including actual tender and settlement-rate differences. */
export function ReferenceCurrencyNote({ reference }: { reference?: FolioReference | null }) {
  const { t, tn } = useT()
  const locale = activeMoneyLocale()
  if (!reference?.currency || !Number.isFinite(reference.fx_rate) || reference.fx_rate <= 0) return null
  const current = reference.calculation === "CURRENT"
  const nights = reference.posted_nights ?? 0
  const hasTotals = reference.grand_total_reference != null && reference.balance_reference != null
  if (!current && hasTotals && reference.paid_reference != null && reference.fx_lock_policy) {
    const money = (amount: number) => currencyText(reference.currency, amount, locale)
    const balance = reference.balance_reference!
    const rate = formatFxRate(reference.fx_rate, locale)
    const date = reference.fx_date ? tariffDate(reference.fx_date, locale) : "—"
    const policyLabels: Record<string, string> = {
      "Fixed at Reservation": t("Fixed at Reservation"),
      "Fixed at Check In": t("Fixed at Check In"),
      "Fixed at Block": t("Fixed at Block"),
      "Current Date": t("Current Date"),
      "Fixed rate": t("Fixed rate"),
    }
    const values = { total: money(reference.grand_total_reference!), rate, date,
      policy: policyLabels[reference.fx_lock_policy] ?? "—", paid: money(reference.paid_reference),
      balance: money(Math.abs(balance)) }
    const settled = balance === 0 && (reference.home_balance ?? 0) <= 0
    return <p data-reference-currency className="mb-3 text-sm text-secondary-ink tabular-nums">
      {settled ? t("Total {total} @ {rate} ({date}, {policy}) · Paid {paid} · Settled", values)
        : balance < 0 ? t("Total {total} @ {rate} ({date}, {policy}) · Paid {paid} · Advance {balance}", values)
        : t("Total {total} @ {rate} ({date}, {policy}) · Paid {paid} · Balance {balance}", values)}
      {!!reference.fx_rate_diff_reference && <> · {t("FX rate diff {amount}", { amount: money(reference.fx_rate_diff_reference) })}</>}
      {nights > 0 && <> · {tn(nights, "Rate {n} night posted at", "Average of the rates {n} nights posted at")}</>}
    </p>
  }
  return <p data-reference-currency className="mb-3 text-sm text-secondary-ink tabular-nums"
    title={current ? t("Converted at today's published rate.") : t("Converted at the rate the stay was priced or posted at.")}>
    {t(current ? "Reference currency {currency} · Current: 1 {currency} = {rate} {home} ({date})"
      : "Reference currency {currency} · Actual: 1 {currency} = {rate} {home} ({date})", {
      currency: reference.currency, rate: formatFxRate(reference.fx_rate, locale), home: reference.home_currency,
      date: reference.fx_date ? tariffDate(reference.fx_date, locale) : "—",
    })}
    {nights > 0 && <> · {tn(nights, "Rate {n} night posted at", "Average of the rates {n} nights posted at")}</>}
    {hasTotals && <span className="block font-medium text-ink">{t(reference.balance_reference! < 0 ? "Total {total} · Advance {balance}" : "Total {total} · Balance {balance}", {
      total: currencyText(reference.currency, reference.grand_total_reference!, locale),
      balance: currencyText(reference.currency, Math.abs(reference.balance_reference!), locale),
    })}</span>}
  </p>
}

export function TariffRoomTotal({ tariff, nights, agreedRate, locale }: {
  tariff: ContractTariff; nights: number; agreedRate: number; locale: string
}) {
  const { t } = useT()
  // a stay over a tariff change adds up each night's own tariff
  const own = tariff.nights?.length ? tariff.nights : null
  return <span className="tabular-nums">{t("Room tariff subtotal: {contract} · {home}", {
    contract: currencyText(tariff.currency, own ? own.reduce((sum, night) => sum + night.nightly, 0)
      : tariff.nightly * Math.max(1, nights), locale),
    home: currencyText(tariff.property_currency, own ? own.reduce((sum, night) => sum + night.agreed_rate, 0)
      : agreedRate * Math.max(1, nights), locale),
  })}</span>
}

function resolveAgreedTerms(stay: TariffReference): AgreedTerms | null {
  if (stay.desk_agreed?.currency && Number.isFinite(stay.desk_agreed.amount) && stay.desk_agreed.amount > 0) {
    return stay.desk_agreed
  }
  if (stay.agreed_override?.currency && Number.isFinite(stay.agreed_override.amount) && stay.agreed_override.amount > 0) {
    return stay.agreed_override
  }
  return null
}

/** Persisted desk-agreed or manager-agreed rate terms on Reservation Detail & Folio View (P1-01, P2-03). */
export function AgreedTermsNote({
  stay,
  home,
  taxName,
  className = "mb-3",
}: {
  stay: TariffReference
  home: string
  taxName?: string
  className?: string
}) {
  const { t } = useT()
  const terms = resolveAgreedTerms(stay)
  if (!terms) return null
  const locale = activeMoneyLocale()
  const cur = terms.currency
  const amountText = currencyText(cur, terms.amount, locale)
  const resolvedTax = taxName || taxLabel() || "VAT"
  const basisText =
    terms.basis === "net"
      ? t("excl. {tax}", { tax: resolvedTax })
      : terms.basis === "gross"
        ? t("incl. {tax}", { tax: resolvedTax })
        : ""
  const fxRate = Number(terms.fx_rate ?? 0)
  const isForeign = Boolean(cur && home && cur !== home && Number.isFinite(fxRate) && fxRate > 0)
  const homeAmount =
    terms.home_amount != null && Number.isFinite(terms.home_amount)
      ? terms.home_amount
      : isForeign
        ? terms.amount * fxRate
        : terms.amount
  const published =
    terms.published_home != null && Number.isFinite(terms.published_home) && terms.published_home > 0
      ? terms.published_home
      : stay.desk_agreed && stay.agreed_rate != null && stay.agreed_rate > 0
        ? stay.agreed_rate
        : null
  const publishedText = published != null && home ? currencyText(home, published, locale) : ""
  const homeText = home ? currencyText(home, homeAmount, locale) : ""

  let line: string
  if (isForeign && homeText) {
    const rateText = formatFxRate(fxRate, locale)
    if (basisText && publishedText) {
      line = t("Agreed: {amount} ({basis}) @ {rate} = {home}; published {published}", {
        amount: amountText,
        basis: basisText,
        rate: rateText,
        home: homeText,
        published: publishedText,
      })
    } else if (basisText) {
      line = t("Agreed: {amount} ({basis}) @ {rate} = {home}", {
        amount: amountText,
        basis: basisText,
        rate: rateText,
        home: homeText,
      })
    } else if (publishedText) {
      line = t("Agreed: {amount} @ {rate} = {home}; published {published}", {
        amount: amountText,
        rate: rateText,
        home: homeText,
        published: publishedText,
      })
    } else {
      line = t("Agreed: {amount} @ {rate} = {home}", {
        amount: amountText,
        rate: rateText,
        home: homeText,
      })
    }
  } else if (basisText && publishedText) {
    line = t("Agreed: {amount} ({basis}); published {published}", {
      amount: amountText,
      basis: basisText,
      published: publishedText,
    })
  } else if (basisText) {
    line = t("Agreed: {amount} ({basis})", {
      amount: amountText,
      basis: basisText,
    })
  } else if (publishedText) {
    line = t("Agreed: {amount}; published {published}", {
      amount: amountText,
      published: publishedText,
    })
  } else {
    line = t("Agreed: {amount}", { amount: amountText })
  }

  return (
    <p
      data-agreed-terms
      className={`${className} rounded-lg border border-line bg-subtle/50 px-3 py-2 text-sm text-ink tabular-nums`}
    >
      {line}
    </p>
  )
}

/** Per-added-night breakdown in Amend Stay preview showing Agreed rate vs Current rate (P1-03). */
export function AddedNightsPreview({
  addedNights,
  policy,
  formatMoney,
}: {
  addedNights?: AddedNightPreview[] | null
  policy?: "Carry agreed price" | "Current rate" | null
  formatMoney: (amount: number) => string
}) {
  const { t } = useT()
  if (!addedNights || addedNights.length === 0) return null
  return (
    <div
      data-added-nights-preview
      className="space-y-1.5 rounded-lg border border-line bg-subtle/40 px-3 py-2 text-xs text-ink"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 font-medium">
        <span>{t("Added nights")}</span>
        {policy && <span className="text-muted-ink">{t(policy)}</span>}
      </div>
      <ul className="space-y-1">
        {addedNights.map((night) => {
          const basisLabel = night.basis === "agreed" ? t("Agreed rate") : t("Current rate")
          return (
            <li key={night.date} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 tabular-nums">
              <span className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium">{night.date}</span>
                <span className="rounded bg-surface px-1.5 py-0.5 text-[11px] text-secondary-ink border border-line">
                  {basisLabel}
                </span>
              </span>
              <span className="text-end">
                <span className="font-medium">{formatMoney(night.applied_rate)}</span>
                {night.discount > 0 && (
                  <span className="ms-1.5 text-muted-ink">
                    ({t("published {published}, discount {discount}", {
                      published: formatMoney(night.published_rate),
                      discount: formatMoney(night.discount),
                    })})
                  </span>
                )}
              </span>
            </li>
          )
        })}
      </ul>
    </div>
  )
}
