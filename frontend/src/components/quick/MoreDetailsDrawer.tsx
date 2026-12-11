import { useEffect, useRef, useState } from "react"
import { useT } from "../../lib/i18n"
import { activeMoneyLocale, useLocale } from "../../lib/money"
import { getCurrentProperty } from "../../lib/api"
import { needsRateReason, type Preview, type Stay, type Options } from "../../lib/quickReservation"
import { resolveWalkInTender, tenderNeedsReference } from "../../lib/tender"
import { currencyText, tariffDate } from "../ContractTariff"
import { RateReasonFields } from "./CurrencyRateField"
import type { useSettlementQuote } from "../SettlementPreview"
import TenderPicker, { tenderModes, useTenderRates } from "../TenderPicker"
import TillCard, { useTill } from "../TillCard"

export default function MoreDetailsDrawer({
  stay,
  options,
  previews,
  change,
  totalHome,
  settlementQuote,
}: {
  stay: Stay
  previews: (Preview | undefined)[]
  options: Options | null
  change: (patch: Partial<Stay>) => void
  totalHome?: number
  settlementQuote?: ReturnType<typeof useSettlementQuote>
}) {
  const { t, tn } = useT()
  const loc = useLocale()
  const home = loc.currency
  const numberLocale = loc.locale || activeMoneyLocale()
  const walk = stay.mode === "Walk-in"
  const { till, refresh } = useTill(undefined, walk)
  const { today, rates, decimals, loaded } = useTenderRates(getCurrentProperty(), walk)
  const modes = tenderModes(loc, home)
  const firstPreview = previews[0]
  const stayFixedCurrency = (stay.rooms[0]?.fixed_rate?.currency || firstPreview?.currency || "")
    .trim()
    .toUpperCase()
  const homeUpper = home.trim().toUpperCase()
  const [autoDefault, setAutoDefault] = useState(() => !stay.currency && !(stay.payment_amount > 0))
  const prevStayCurrency = useRef(stayFixedCurrency)
  useEffect(() => {
    if (prevStayCurrency.current === stayFixedCurrency) return
    prevStayCurrency.current = stayFixedCurrency
    if (!(stay.payment_amount > 0)) {
      setAutoDefault(true)
    }
  }, [stayFixedCurrency, stay.payment_amount])
  const canAutoSwitch = autoDefault && !(stay.payment_amount > 0)
  const chosen = resolveWalkInTender(
    modes,
    home,
    { mode: stay.payment_mode, currency: canAutoSwitch ? "" : stay.currency },
    stayFixedCurrency,
    today,
  )
  useEffect(() => {
    if (!walk || !loaded || !canAutoSwitch || !chosen.mode || !chosen.currency) return
    if (stay.payment_mode !== chosen.mode || stay.currency !== chosen.currency) {
      change({ payment_mode: chosen.mode, currency: chosen.currency })
    }
  }, [walk, loaded, canAutoSwitch, chosen.mode, chosen.currency, stay.payment_mode, stay.currency, change])

  const needsReference = walk && tenderNeedsReference(loc, chosen.mode)
  const missingReference = Boolean(needsReference && stay.payment_amount > 0 && !stay.payment_reference.trim())

  const previewMatchesStay =
    !firstPreview?.currency || firstPreview.currency.trim().toUpperCase() === stayFixedCurrency
  const foreignDue =
    stayFixedCurrency &&
    stayFixedCurrency !== homeUpper &&
    previewMatchesStay &&
    firstPreview?.total_quote_currency != null &&
    Number.isFinite(firstPreview.total_quote_currency) &&
    firstPreview.total_quote_currency > 0
      ? firstPreview.total_quote_currency
      : undefined
  const homeDue =
    previewMatchesStay &&
    firstPreview?.total_home != null &&
    Number.isFinite(firstPreview.total_home) &&
    firstPreview.total_home > 0
      ? firstPreview.total_home
      : totalHome != null && Number.isFinite(totalHome) && totalHome > 0
        ? totalHome
        : undefined
  const dualDue =
    walk && stayFixedCurrency && stayFixedCurrency !== homeUpper && foreignDue != null && homeDue != null
      ? { currency: stayFixedCurrency, foreignAmount: foreignDue, homeAmount: homeDue }
      : null

  const activeForeignCurrency =
    walk && chosen.currency && chosen.currency.trim().toUpperCase() !== homeUpper ? chosen.currency : ""
  const quoteMatch =
    activeForeignCurrency && settlementQuote?.quote?.currency === activeForeignCurrency
      ? settlementQuote.quote
      : undefined
  const rateMatch = activeForeignCurrency ? rates.find((r) => r.currency === activeForeignCurrency) : undefined
  const staleMeta = quoteMatch?.stale !== undefined ? quoteMatch : rateMatch
  const showStaleBadge = Boolean(
    activeForeignCurrency &&
      staleMeta?.stale &&
      staleMeta.age_days != null &&
      Number.isFinite(staleMeta.age_days) &&
      staleMeta.rate_date,
  )

  const idTypes = loc.id_types ?? []

  return (
    <section className="space-y-3 rounded-lg border border-line p-3">
      <div className="quick-grid">
        <label>
          {t("Company")}
          <select value={stay.company} onChange={(e) => change({ company: e.target.value })}>
            <option />
            {options?.companies?.map((c) => (
              <option key={c.name} value={c.name}>
                {c.company_name}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t("Travel agent")}
          <select value={stay.travel_agent} onChange={(e) => change({ travel_agent: e.target.value })}>
            <option />
            {options?.travel_agents?.map((c) => (
              <option key={c.name} value={c.name}>
                {c.agent_name}
              </option>
            ))}
          </select>
        </label>
        {(stay.rooms.length > 1 ? (["group_name"] as const) : walk ? [] : (["notes", "eta"] as const)).map(
          (k) => (
            <label key={k}>
              {k === "group_name" ? t("Group") : k === "eta" ? t("ETA") : t("Notes")}
              <input
                type={k === "eta" ? "time" : "text"}
                value={stay[k]}
                onChange={(e) => change({ [k]: e.target.value })}
              />
            </label>
          ),
        )}
        {!walk && stay.rooms.length === 1 && (
          <>
            <label>
              {t("Email")}
              <input
                id="booking-email"
                type="email"
                autoComplete="email"
                value={stay.email}
                onChange={(e) => change({ email: e.target.value })}
              />
            </label>
            <label>
              {t("Market segment")}
              <select value={stay.market_segment} onChange={(e) => change({ market_segment: e.target.value })}>
                <option />
                {loc.market_codes?.map((c) => (
                  <option key={c.value} value={c.value}>
                    {t(c.label)}
                  </option>
                ))}
              </select>
            </label>
          </>
        )}
        {options?.can_discount && stay.rooms.length === 1 && !stay.rooms[0].fixed_rate && (
          <>
            <label>
              {t("Discount (%)")}
              <input
                type="number"
                min="0"
                max="100"
                step="any"
                value={stay.discount_value || ""}
                onChange={(e) => change({ discount_value: Number(e.target.value) })}
              />
            </label>
            <label>
              {t("Discount reason")}
              <select
                value={stay.discount_reason}
                onChange={(e) => change({ discount_reason: e.target.value })}
              >
                <option />
                {options.discount_reasons?.map((r) => (
                  <option key={r.name} value={r.name}>
                    {t(r.description)}
                  </option>
                ))}
              </select>
            </label>
          </>
        )}
        {stay.rooms.map(
          (line, i) =>
            line.fixed_rate &&
            !needsRateReason(previews[i]) && (
              <RateReasonFields
                key={line.id}
                line={line}
                reasons={options?.fixed_rate_reason_codes ?? []}
                change={(patch) =>
                  change({ rooms: stay.rooms.map((r) => (r.id === line.id ? { ...r, ...patch } : r)) })
                }
              />
            ),
        )}
        {walk && (
          <>
            <label>
              {t("ID type")}
              {idTypes.length > 0 ? (
                <select value={stay.id_type} onChange={(e) => change({ id_type: e.target.value })}>
                  <option value="" />
                  {stay.id_type && !idTypes.includes(stay.id_type) && (
                    <option value={stay.id_type}>{t(stay.id_type)}</option>
                  )}
                  {idTypes.map((idType) => (
                    <option key={idType} value={idType}>
                      {t(idType)}
                    </option>
                  ))}
                </select>
              ) : (
                <input value={stay.id_type} onChange={(e) => change({ id_type: e.target.value })} />
              )}
            </label>
            <label>
              {t("ID number")}
              <input value={stay.id_number} onChange={(e) => change({ id_number: e.target.value })} />
            </label>
          </>
        )}
      </div>
      {!walk && !!options?.property?.deposit_pct && (
        <p className="text-xs text-secondary-ink">{t("Deposit: {n}%", { n: options.property.deposit_pct })}</p>
      )}
      {walk && (
        <div data-walkin-payment className="space-y-2 border-t border-line-subtle pt-2">
          <TillCard till={till} onOpened={() => void refresh()} />
          <TenderPicker
            home={home}
            chosen={chosen}
            modes={modes}
            rates={today}
            rateDetails={rates}
            onChange={(c) => {
              setAutoDefault(false)
              change({ payment_mode: c.mode, currency: c.currency })
            }}
            onModeChange={(c) => {
              const target = modes.find((m) => m.mode === c.mode)
              if (target?.useForeignCash) {
                setAutoDefault(false)
                change({ payment_mode: c.mode, currency: c.currency })
                return
              }
              if (stay.payment_amount > 0) {
                setAutoDefault(false)
                const keepCurrency = stay.currency && target?.currencies.includes(stay.currency)
                  ? stay.currency
                  : c.currency
                change({ payment_mode: c.mode, currency: keepCurrency })
                return
              }
              setAutoDefault(true)
              const next = resolveWalkInTender(
                modes,
                home,
                { mode: c.mode, currency: "" },
                stayFixedCurrency,
                today,
              )
              change({ payment_mode: next.mode, currency: next.currency })
            }}
          />
          {showStaleBadge && staleMeta?.rate_date && staleMeta.age_days != null && (
            <span
              data-fx-stale-badge
              role="status"
              className="inline-flex items-center rounded-full border border-warning-line bg-warning-subtle px-2 py-0.5 text-xs font-semibold text-warning-ink"
            >
              {tn(
                staleMeta.age_days,
                "Rate from {date} ({n} day old)",
                "Rate from {date} ({n} days old)",
                { date: tariffDate(staleMeta.rate_date, numberLocale) },
              )}
            </span>
          )}
          {dualDue && (
            <p data-walkin-due className="text-xs font-medium text-secondary-ink tabular-nums">
              {t("Due {foreign} ≈ {home}", {
                foreign: currencyText(
                  dualDue.currency,
                  dualDue.foreignAmount,
                  numberLocale,
                  decimals[dualDue.currency],
                ),
                home: currencyText(home, dualDue.homeAmount, numberLocale, decimals[home]),
              })}
            </p>
          )}
          <div className="quick-grid">
            <label>
              {t("Payment amount")}
              <input
                type="number"
                min="0"
                step="any"
                value={stay.payment_amount || ""}
                onChange={(e) => {
                  const amount = Number(e.target.value)
                  if (amount > 0) setAutoDefault(false)
                  change({
                    payment_amount: amount,
                    payment_mode: chosen.mode,
                    currency: chosen.currency,
                  })
                }}
              />
            </label>
            {needsReference && (
              <label>
                {t("Reference")}
                <input
                  id="walkin-payment-reference"
                  type="text"
                  aria-label={t("Reference")}
                  required
                  aria-invalid={missingReference}
                  aria-describedby={missingReference ? "walkin-payment-reference-error" : undefined}
                  placeholder={t("Reference")}
                  value={stay.payment_reference}
                  onChange={(e) => change({ payment_reference: e.target.value })}
                />
                {missingReference && (
                  <span id="walkin-payment-reference-error" role="alert" className="text-xs text-danger-ink">
                    {t("Enter the transaction reference")}
                  </span>
                )}
              </label>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
