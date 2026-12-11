import { useEffect, useRef, useState } from "react"
import { Pencil } from "lucide-react"
import { isTaxUndetermined, type TaxBasis } from "../../lib/api"
import { useT } from "../../lib/i18n"
import {
  fixedRateApproval,
  isMatchingRatePreview,
  isVarianceConfirmed,
  needsRateReason,
  rateVarianceInfo,
  varianceConfirmKey,
  type Line,
  type Preview,
  type RateReason,
  type PriceCurrency,
} from "../../lib/quickReservation"
import { activeMoneyLocale, roundMoney, useLocale } from "../../lib/money"
import { currencyText, formatFxRate, tariffDate } from "../ContractTariff"
import SupervisorSignOff from "../SupervisorSignOff"

function formatTaxTag(basis?: TaxBasis | null, locale?: string): string {
  if (!basis || isTaxUndetermined(basis)) return ""
  const rawLabel = (basis.label || "").trim()
  if (!rawLabel) return ""
  const rate = Number(basis.rate)
  const hasRate = basis.rate !== undefined && basis.rate !== null && Number.isFinite(rate) && rate >= 0
  if (hasRate && !rawLabel.includes("%")) {
    const rateText = new Intl.NumberFormat(locale || activeMoneyLocale(), {
      maximumFractionDigits: 2,
      useGrouping: false,
    }).format(rate)
    return `${rawLabel} ${rateText}%`
  }
  return rawLabel
}

function formatSignedPercent(pct: number, threshold?: number, locale?: string): string {
  let value = pct
  let digits = 1
  if (threshold != null && Number.isFinite(threshold) && threshold > 0) {
    if (pct > threshold) {
      while (digits < 4) {
        const scale = 10 ** digits
        if (Math.round(pct * scale) / scale > threshold) break
        digits += 1
      }
      const scale = 10 ** digits
      if (Math.round(pct * scale) / scale <= threshold) {
        value = Math.ceil(pct * scale) / scale
      }
    } else if (pct < 0) {
      const downBoundary = -(100 * threshold) / (100 + threshold)
      if (pct < downBoundary) {
        while (digits < 4) {
          const scale = 10 ** digits
          if (Math.round(pct * scale) / scale < downBoundary) break
          digits += 1
        }
        const scale = 10 ** digits
        if (Math.round(pct * scale) / scale >= downBoundary) {
          value = -Math.ceil(Math.abs(pct) * scale) / scale
        }
      }
    }
  }
  return new Intl.NumberFormat(locale || activeMoneyLocale(), {
    maximumFractionDigits: digits,
    signDisplay: "exceptZero",
  }).format(value)
}

export type RateLine = Pick<Line, "fixed_rate" | "pin" | "supervisor" | "id">
export default function CurrencyRateField({
  line,
  currencies,
  home,
  change,
  inclusive,
  preview,
  reasons = [],
  raiseLimit,
  canSetRate,
  publishedRate,
  taxBasis,
  rateVarianceConfirmPct,
  onBlockedChange,
}: {
  line: RateLine
  currencies: PriceCurrency[]
  home: string
  change: (patch: Partial<RateLine>) => void
  canSetRate?: boolean
  raiseLimit?: number
  inclusive?: boolean
  preview?: Preview
  reasons?: RateReason[]
  publishedRate?: number
  taxBasis?: TaxBasis | null
  rateVarianceConfirmPct?: number
  onBlockedChange?: (blocked: boolean) => void
}) {
  const { t, tn } = useT()
  const loc = useLocale()
  const [selected, select] = useState(home)
  const [supervisorBlocked, setSupervisorBlocked] = useState(false)
  const amountInputRef = useRef<HTMLInputElement>(null)
  const f = line.fixed_rate
  const currency =
    f?.currency ||
    (currencies.some((c) => c.currency === selected && c.status === "Available")
      ? selected
      : currencies.find((c) => c.status === "Available")?.currency || "")
  const isHomeCurrency = currency.trim().toUpperCase() === home.trim().toUpperCase()
  const activePreview = isMatchingRatePreview(preview, currency, f) ? preview : undefined
  const effectiveTaxBasis = taxBasis !== undefined ? taxBasis : loc.tax_basis
  const taxUndetermined = isTaxUndetermined(effectiveTaxBasis)
  const effectiveInclusive = taxUndetermined
    ? Boolean(inclusive ?? loc.rates_include_tax)
    : effectiveTaxBasis && Number(effectiveTaxBasis.determined) && effectiveTaxBasis.inclusive !== undefined
      ? Boolean(Number(effectiveTaxBasis.inclusive))
      : Boolean(
          inclusive ??
            loc.rates_include_tax ??
            (effectiveTaxBasis?.inclusive !== undefined ? Boolean(Number(effectiveTaxBasis.inclusive)) : false),
        )
  const taxTag = formatTaxTag(effectiveTaxBasis, loc.locale)
  const grossLabel = taxTag ? t("incl. {tax}", { tax: taxTag }) : t("incl. tax")
  const netLabel = taxTag ? t("excl. {tax}", { tax: taxTag }) : t("excl. tax")
  const undeterminedHint = taxUndetermined
    ? effectiveInclusive
      ? t(
          "KMR-RATE-003: Tax rate could not be read from the ERP. Enter the rate tax-inclusive, or ask Finance to fix the property's sales tax template.",
        )
      : t(
          "KMR-RATE-003: Tax rate could not be read from the ERP. Enter the rate tax-exclusive, or ask Finance to fix the property's sales tax template.",
        )
    : undefined
  const activeCurrencyRow = currencies.find((c) => c.currency === currency && c.status === "Available")
  const staleRateDate = activeCurrencyRow?.rate_date ?? activeCurrencyRow?.date ?? null
  const showStaleBadge = Boolean(
    !isHomeCurrency &&
      activeCurrencyRow?.stale &&
      activeCurrencyRow.age_days != null &&
      Number.isFinite(activeCurrencyRow.age_days) &&
      staleRateDate,
  )
  const activeVariance = f ? rateVarianceInfo(activePreview, rateVarianceConfirmPct) : null
  const varianceBlocked = Boolean(f && activeVariance?.needsConfirmation && !isVarianceConfirmed(f, activeVariance))
  const combinedBlocked = supervisorBlocked || varianceBlocked
  useEffect(() => {
    onBlockedChange?.(combinedBlocked)
    return () => {
      if (combinedBlocked) onBlockedChange?.(false)
    }
  }, [combinedBlocked, onBlockedChange])
  const previewHomeMatches =
    !preview?.home_currency || preview.home_currency.trim().toUpperCase() === home.trim().toUpperCase()
  const publishedHome =
    publishedRate != null && Number.isFinite(publishedRate) && publishedRate > 0
      ? publishedRate
      : previewHomeMatches
        ? preview?.nightly?.[0]?.published
        : undefined
  const bookRate = isHomeCurrency ? 1 : activeCurrencyRow?.rate
  const publishedInCurrency =
    publishedHome != null &&
    publishedHome > 0 &&
    bookRate != null &&
    Number.isFinite(bookRate) &&
    bookRate > 0
      ? roundMoney(publishedHome / bookRate, currency)
      : undefined
  const publishedLabel =
    publishedInCurrency != null && currency
      ? t("Published: {amount}", {
          amount: currencyText(currency, publishedInCurrency, loc.locale),
        })
      : undefined
  return (
    <div className="flex min-w-0 flex-wrap items-end gap-2">
      <label>
        {t("Currency")}
        <select
          aria-label={t("Currency")}
          value={currency}
          onChange={(e) => {
            const nextCurrency = e.target.value
            select(nextCurrency)
            if (f && nextCurrency !== f.currency) {
              change({
                fixed_rate: {
                  ...f,
                  currency: nextCurrency,
                  amount: 0,
                  confirm_variance: false,
                  confirm_variance_key: undefined,
                },
                supervisor: "",
                pin: "",
              })
              amountInputRef.current?.focus()
            }
          }}
        >
          {currencies.map((c) => (
            <option
              key={c.currency}
              value={c.currency}
              disabled={c.status !== "Available"}
              title={t(c.status)}
            >
              {c.currency}
              {c.status !== "Available" && " · " + t(c.status)}
            </option>
          ))}
        </select>
      </label>
      {showStaleBadge && staleRateDate && activeCurrencyRow?.age_days != null && (
        <span
          data-fx-stale-badge
          role="status"
          className="inline-flex items-center rounded-full border border-warning-line bg-warning-subtle px-2 py-0.5 text-xs font-semibold text-warning-ink"
        >
          {tn(
            activeCurrencyRow.age_days,
            "Rate from {date} ({n} day old)",
            "Rate from {date} ({n} days old)",
            { date: tariffDate(staleRateDate, loc.locale) },
          )}
        </span>
      )}
      {!f ? (
        <>
          {publishedLabel && !isHomeCurrency && (
            <span data-published-preview className="text-xs text-secondary-ink tabular-nums">
              {publishedLabel}
            </span>
          )}
          <button
            type="button"
            disabled={!currency}
            aria-label={t("Edit nightly rate")}
            title={t("Edit nightly rate")}
            className="inline-flex items-center gap-1 border border-line bg-surface text-xs font-medium text-secondary-ink hover:border-control hover:text-ink"
            onClick={() =>
              change({
                fixed_rate: {
                  amount: 0,
                  currency,
                  basis: effectiveInclusive ? "gross" : "net",
                  reason_code: "",
                  note: "",
                },
              })
            }
          >
            <Pencil size={14} aria-hidden />
            <span>{t("Set nightly rate")}</span>
          </button>
        </>
      ) : (
        <>
          <label>
            {t("Nightly rate")}
            <input
              ref={amountInputRef}
              type="number"
              step="any"
              min="0"
              value={f.amount || ""}
              placeholder={publishedLabel}
              aria-invalid={!(f.amount > 0)}
              onChange={(e) =>
                change({
                  fixed_rate: {
                    ...f,
                    amount: Number(e.target.value),
                    confirm_variance: false,
                    confirm_variance_key: undefined,
                  },
                })
              }
            />
          </label>
          <label>
            {t("Tax basis")}
            <select
              aria-label={t("Tax basis")}
              value={f.basis}
              onChange={(e) =>
                change({
                  fixed_rate: {
                    ...f,
                    basis: e.target.value === "gross" ? "gross" : "net",
                    confirm_variance: false,
                    confirm_variance_key: undefined,
                  },
                })
              }
            >
              <option
                value="gross"
                disabled={taxUndetermined && !effectiveInclusive}
                title={taxUndetermined && !effectiveInclusive ? undeterminedHint : undefined}
              >
                {grossLabel}
              </option>
              <option
                value="net"
                disabled={taxUndetermined && effectiveInclusive}
                title={taxUndetermined && effectiveInclusive ? undeterminedHint : undefined}
              >
                {netLabel}
              </option>
            </select>
          </label>
          {undeterminedHint && (
            <span role="note" className="text-xs text-warning-ink">
              {undeterminedHint}
            </span>
          )}
          <button onClick={() => change({ fixed_rate: undefined, supervisor: "", pin: "" })}>
            {t("Use published rate")}
          </button>
          {activePreview?.approval_waived_by_policy && <span>{t("Approval waived by property policy")}</span>}
          {!!activePreview?.cut_pct && <span>{t("−{n}%", { n: Number(activePreview.cut_pct.toFixed(1)) })}</span>}
          {!!activePreview?.raise_pct && <span>{t("+{n}%", { n: Number(activePreview.raise_pct.toFixed(1)) })}</span>}
          {raiseLimit != null && <span>{t("Desk raise limit: {n}%", { n: raiseLimit })}</span>}
          {!isHomeCurrency && activePreview?.fx_rate != null && activePreview.fx_date && (
            <span>
              {t("Locked rate: 1 {currency} = {rate} {home} · {date}", {
                currency,
                rate: formatFxRate(activePreview.fx_rate, loc.locale),
                home,
                date: tariffDate(activePreview.fx_date, loc.locale),
              })}
            </span>
          )}
          {needsRateReason(activePreview) && <RateReasonFields {...{ line, change, reasons }} required />}
          <FixedRateVarianceConfirm
            {...{ line, preview: activePreview, home, rateVarianceConfirmPct, change }}
          />
          <FixedRateSignOff
            {...{ line, preview: activePreview, reasons, canSetRate, change }}
            onBlockedChange={setSupervisorBlocked}
          />
        </>
      )}
    </div>
  )
}

export function FixedRateVarianceConfirm({
  line,
  preview,
  home,
  rateVarianceConfirmPct,
  change,
}: {
  line: RateLine
  preview?: Preview
  home: string
  rateVarianceConfirmPct?: number
  change: (patch: Partial<RateLine>) => void
}) {
  const { t } = useT()
  const loc = useLocale()
  const f = line.fixed_rate
  const validPreview = f && isMatchingRatePreview(preview, f.currency || "", f) ? preview : undefined
  const variance = f ? rateVarianceInfo(validPreview, rateVarianceConfirmPct) : null
  const confirmKey = f && variance ? varianceConfirmKey(f, variance) : undefined
  const staleConfirm = Boolean(
    f?.confirm_variance && f.confirm_variance_key && confirmKey && f.confirm_variance_key !== confirmKey,
  )
  useEffect(() => {
    if (staleConfirm && f) {
      change({ fixed_rate: { ...f, confirm_variance: false, confirm_variance_key: undefined } })
    }
  }, [staleConfirm, f, change])
  if (!f || !variance?.needsConfirmation) return null
  const checked = isVarianceConfirmed(f, variance)
  return (
    <label
      data-rate-variance-confirm
      className="flex items-center gap-2 rounded-md border border-warning-line bg-warning-subtle px-2 py-1 text-xs font-medium text-warning-ink"
    >
      <input
        type="checkbox"
        checked={checked}
        onChange={(e) =>
          change({
            fixed_rate: {
              ...f,
              confirm_variance: e.target.checked,
              confirm_variance_key: e.target.checked ? confirmKey : undefined,
            },
          })
        }
      />
      <span>
        {variance.variancePct != null
          ? t("I checked the amount and currency (≈ {home} a night, {pct}%)", {
              home: currencyText(home, variance.entryHome, loc.locale),
              pct: formatSignedPercent(variance.variancePct, variance.threshold, loc.locale),
            })
          : t("I checked the amount and currency (≈ {home} a night, no published rate)", {
              home: currencyText(home, variance.entryHome, loc.locale),
            })}
      </span>
    </label>
  )
}

export function FixedRateSignOff({
  line, preview, reasons, canSetRate, change, onBlockedChange,
}: {
  line: RateLine
  preview?: Preview
  reasons?: RateReason[]
  canSetRate?: boolean
  change: (patch: Partial<RateLine>) => void
  onBlockedChange?: (blocked: boolean) => void
}) {
  const f = line.fixed_rate
  const validPreview = isMatchingRatePreview(preview, f?.currency || "", f) ? preview : undefined
  const reason = reasons?.find((r) => r.name === f?.reason_code)
  const approval = fixedRateApproval(validPreview, reason, canSetRate)
  if (!approval?.needs_supervisor) return null
  return (
    <SupervisorSignOff
      supervisors={approval.supervisors ?? []}
      supervisor={line.supervisor}
      pin={line.pin}
      onSupervisor={(supervisor) => change({ supervisor })}
      onPin={(pin) => change({ pin })}
      onBlockedChange={onBlockedChange}
    />
  )
}

export function RateReasonFields({
  line,
  change,
  reasons,
  required = false,
}: {
  line: RateLine
  change: (patch: Partial<RateLine>) => void
  reasons: RateReason[]
  required?: boolean
}) {
  const { t } = useT()
  const f = line.fixed_rate
  if (!f) return null
  return (
    <>
      <label>
        {t("Reason code")}
        <select
          aria-label={t("Reason code")}
          required={required}
          value={f.reason_code}
          onChange={(e) => change({ fixed_rate: { ...f, reason_code: e.target.value } })}
        >
          <option value="">{t("Select")}</option>
          {reasons.map((r) => (
            <option key={r.name} value={r.name}>
              {t(r.description || r.code || r.name)}
            </option>
          ))}
        </select>
      </label>
      <label>
        {t("Note")}
        <input
          required={!!reasons.find((r) => r.name === f.reason_code)?.requires_supervisor}
          value={f.note}
          onChange={(e) => change({ fixed_rate: { ...f, note: e.target.value } })}
        />
      </label>
    </>
  )
}
