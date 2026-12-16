import { useRef } from "react"
import { useT } from "../../lib/i18n"
import { shiftDate } from "../../lib/stay"
import {
  applyStayDates,
  canSellDayUse,
  choices,
  stayNights,
  type Stay,
  type Options,
} from "../../lib/quickReservation"
export default function StayBar({
  stay,
  options,
  change,
  resize,
  rememberedMeal,
}: {
  stay: Stay
  options: Options | null
  change: (patch: Partial<Stay>) => void
  resize: (delta: number) => void
  rememberedMeal?: Record<number, string>
}) {
  const { t, tn } = useT()
  const localMeals = useRef<Record<number, string>>({})
  const prevOvernight = useRef<Record<number, string>>({})
  const dayUseSellable = canSellDayUse(options)
  const minNights = dayUseSellable ? 0 : 1
  const rawNights = stayNights(stay.check_in_date, stay.check_out_date)
  const nights = Math.max(minNights, rawNights)
  const changeDates = (patch: Partial<Stay>) =>
    change(applyStayDates(stay, patch, options, prevOvernight.current, rememberedMeal ?? localMeals.current))
  const stepNights = (delta: number) => {
    const nextNights = Math.max(minNights, rawNights + delta)
    const nextOut = shiftDate(stay.check_in_date, nextNights)
    if (!nextOut || nextOut === stay.check_out_date) return
    changeDates({ check_out_date: nextOut })
  }
  const allowed =
    stay.mode === "Confirm"
      ? stay.rooms.length > 1
        ? ["Confirmed"]
        : ["Confirmed", "Pending Payment"]
      : [stay.mode === "Hold" ? "Held" : "walk_in"]
  return (
    <section className="quick-grid">
      {(["check_in_date", "check_in_time", "check_out_date", "check_out_time"] as const).map(
        (k, i) =>
          (stay.rooms.length === 1 || i % 2 === 0) && (
            <label key={k}>
              {t(["Check-in date", "Check-in time", "Check-out date", "Check-out time"][i])}
              <input
                type={i % 2 ? "time" : "date"}
                disabled={k === "check_in_date" && stay.mode === "Walk-in"}
                value={stay[k]}
                onChange={(e) =>
                  i % 2 ? change({ [k]: e.target.value }) : changeDates({ [k]: e.target.value })
                }
              />
            </label>
          ),
      )}
      <div>
        {t("Nights")}
        <div className="flex items-center gap-2">
          <button
            type="button"
            aria-label={t("Fewer nights")}
            disabled={nights <= minNights}
            onClick={() => stepNights(-1)}
          >
            −
          </button>
          <span>{nights === 0 ? t("Day use") : tn(nights, "{n} night", "{n} nights")}</span>
          <button
            type="button"
            aria-label={t("More nights")}
            onClick={() => stepNights(1)}
          >
            +
          </button>
        </div>
      </div>
      <div>
        {t("Rooms")}
        <div className="flex items-center gap-2">
          <button aria-label={t("Remove room")} disabled={stay.rooms.length < 2} onClick={() => resize(-1)}>
            −
          </button>
          {stay.rooms.length}
          <button disabled={stay.mode === "Walk-in"} aria-label={t("Add room")} onClick={() => resize(1)}>
            +
          </button>
        </div>
      </div>
      <label>
        {t("Reservation type")}
        <select
          value={stay.mode === "Confirm" && stay.rooms.length === 1 ? stay.status : allowed[0]}
          onChange={(e) => change({ status: e.target.value })}
        >
          {choices(
            stay.mode === "Walk-in"
              ? allowed
              : (options?.reservation_statuses ?? options?.statuses ?? allowed),
          )
            .filter((s) => allowed.includes(s.value))
            .map((s) => (
              <option key={s.value} value={s.value}>
                {t(s.value === "walk_in" ? "Walk-in" : s.label)}
              </option>
            ))}
        </select>
      </label>
      {stay.mode === "Hold" && (
        <label>
          {t("Hold until")}
          <input
            type="datetime-local"
            value={stay.hold_expires_on}
            onChange={(e) => change({ hold_expires_on: e.target.value })}
          />
        </label>
      )}
      {stay.rooms.length === 1 && stay.mode !== "Walk-in" && (
        <label>
          {t("Business source")}
          <select value={stay.source} onChange={(e) => change({ source: e.target.value })}>
            <option />
            {choices(options?.origin_codes ?? options?.sources).map((s) => (
              <option key={s.value} value={s.value}>
                {t(s.label)}
              </option>
            ))}
          </select>
        </label>
      )}
    </section>
  )
}
