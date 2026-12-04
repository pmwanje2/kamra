import { useEffect, useState } from "react"
import { call, getCurrentProperty } from "../../lib/api"
import { useT } from "../../lib/i18n"
import type { Line, Stay, Options, Preview, PriceCurrency } from "../../lib/quickReservation"
import { useLocale } from "../../lib/money"
import { useRateOptions } from "../RateOptions"
import { TariffNight, formatFxRate } from "../ContractTariff"
import CurrencyRateField from "./CurrencyRateField"
export default function RoomLine({
  line,
  stay,
  options,
  currencies,
  home,
  change,
  remove,
  preview,
  quoted,
  lastPreview,
}: {
  line: Line
  stay: Stay
  options: Options | null
  currencies: PriceCurrency[]
  home: string
  change: (patch: Partial<Line>) => void
  remove: () => void
  preview?: Preview
  quoted: boolean
  lastPreview?: Preview
}) {
  const { t } = useT()
  const loc = useLocale()
  const dated = useRateOptions({
    roomType: line.room_type,
    checkIn: stay.check_in_date,
    checkOut: stay.check_out_date,
    adults: line.adults,
    children: line.children,
    mealPlan: line.meal_plan,
    ratePlan: line.rate_plan,
    company: stay.company,
    travelAgent: stay.travel_agent,
  })
  const plan = dated.data?.plans?.find((p) => p.name === line.rate_plan)
  const [rooms, setRooms] = useState<{ name: string; room_number: string }[]>([])
  useEffect(() => {
    let live = true
    setRooms([])
    if (line.room_type)
      call<typeof rooms>("kamra.api.available_rooms", {
        property: getCurrentProperty(),
        room_type: line.room_type,
        ready_now: stay.mode === "Walk-in" ? 1 : undefined,
        for_assignment: 1,
        check_in_date: stay.check_in_date,
        check_out_date: stay.check_out_date,
      })
        .then((list) => {
          if (live) setRooms(list ?? [])
        })
        .catch(() => {})
    return () => {
      live = false
    }
  }, [line.room_type, stay.check_in_date, stay.check_out_date, stay.mode])
  return (
    <section className="rounded-lg border border-line p-2">
      <div className="quick-grid">
        <label>
          {t("Room type")}
          <select
            aria-label={t("Room type")}
            value={line.room_type}
            onChange={(e) => change({ room_type: e.target.value, room: "" })}
          >
            {options?.room_types?.map((r) => (
              <option key={r.name} value={r.name}>
                {r.room_type_name}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span>{t("Rate plan")}</span>
          <select
            aria-label={t("Rate plan")}
            value={line.rate_plan}
            onChange={(e) => change({ rate_plan: e.target.value })}
          >
            <option />
            {options?.rate_plans?.map((r) => (
              <option key={r.name} value={r.name}>
                {r.rate_plan_name}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t("Meal plan")}
          <select
            aria-label={t("Meal plan")}
            value={line.meal_plan}
            onChange={(e) => change({ meal_plan: e.target.value })}
          >
            <option />
            {options?.meal_plans?.map((r) => (
              <option key={r.name} value={r.name}>
                {r.label}
              </option>
            ))}
          </select>
        </label>
        {(stay.mode === "Walk-in" || line.room || options?.assign_room_on_booking) && (
          <label>
            {t("Room")}
            <select
              aria-label={t("Room")}
              value={line.room}
              onChange={(e) => change({ room: e.target.value })}
            >
              <option />
              {line.room && !rooms.some((r) => r.name === line.room) && (
                <option value={line.room}>{line.room}</option>
              )}
              {rooms.map((r) => (
                <option key={r.name} value={r.name}>
                  {r.room_number}
                </option>
              ))}
            </select>
          </label>
        )}
        {(["adults", "children"] as const).map((k) => (
          <label key={k}>
            {t(k === "adults" ? "Adults" : "Children")}
            <input
              type="number"
              min={k === "adults" ? 1 : 0}
              value={line[k]}
              onChange={(e) => change({ [k]: Number(e.target.value) })}
            />
          </label>
        ))}
      </div>
      {quoted && plan?.tariff && !line.fixed_rate && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span>{t("Rates for these dates")}</span>
          {dated.data?.plans
            .filter((p) => p.available && p.tariff)
            .map((p) => (
              <button
                key={p.name}
                aria-pressed={p.name === line.rate_plan}
                onClick={() => change({ rate_plan: p.name })}
              >
                {p.label} <TariffNight tariff={p.tariff} agreed_rate={p.agreed_rate} />
              </button>
            ))}
          <span>
            {t("Published rate: 1 {foreign} = {rate} {home}", {
              foreign: plan.tariff.currency,
              rate: formatFxRate(plan.tariff.fx_rate, loc.locale),
              home,
            })}
          </span>
          {loc.tax_basis?.inclusive ? <span>{t("Includes {tax}", { tax: loc.tax_basis.label })}</span> : null}
        </div>
      )}
      <CurrencyRateField
        {...{ line, currencies, home, change }}
        preview={preview ?? lastPreview}
        inclusive={options?.rates_include_tax ?? !!loc.tax_basis?.inclusive}
        reasons={options?.discount_reasons}
      />
      {stay.rooms.length > 1 && <button onClick={remove}>{t("Remove room")}</button>}
    </section>
  )
}
