import { useT } from "../../lib/i18n"
import { useLocale } from "../../lib/money"
import { getCurrentProperty } from "../../lib/api"
import { needsRateReason, type Preview, type Stay, type Options } from "../../lib/quickReservation"
import { RateReasonFields } from "./CurrencyRateField"
import TenderPicker, { tenderModes, useTenderRates, resolveTender } from "../TenderPicker"
import TillCard, { useTill } from "../TillCard"
export default function MoreDetailsDrawer({
  stay,
  options,
  previews,
  change,
}: {
  stay: Stay
  previews: (Preview | undefined)[]
  options: Options | null
  change: (patch: Partial<Stay>) => void
}) {
  const { t } = useT()
  const loc = useLocale()
  const walk = stay.mode === "Walk-in"
  const { till, refresh } = useTill(undefined, walk)
  const { today } = useTenderRates(getCurrentProperty(), walk)
  const modes = tenderModes(loc, loc.currency)
  const chosen = resolveTender(modes, loc.currency, { mode: stay.payment_mode, currency: stay.currency })
  return (
    <section className="quick-grid rounded-lg border border-line p-2">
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
      {!walk && !!options?.property?.deposit_pct && (
        <p>{t("Deposit: {n}%", { n: options.property.deposit_pct })}</p>
      )}
      {walk && (
        <>
          <label>
            {t("ID type")}
            <input value={stay.id_type} onChange={(e) => change({ id_type: e.target.value })} />
          </label>
          <label>
            {t("ID number")}
            <input value={stay.id_number} onChange={(e) => change({ id_number: e.target.value })} />
          </label>
          <TillCard till={till} onOpened={() => void refresh()} />
          <TenderPicker
            home={loc.currency}
            chosen={chosen}
            modes={modes}
            rates={today}
            onChange={(c) => change({ payment_mode: c.mode, currency: c.currency })}
          />
          <label>
            {t("Payment amount")}
            <input
              type="number"
              min="0"
              step="any"
              value={stay.payment_amount || ""}
              onChange={(e) =>
                change({
                  payment_amount: Number(e.target.value),
                  payment_mode: chosen.mode,
                  currency: chosen.currency,
                })
              }
            />
          </label>
        </>
      )}
    </section>
  )
}
