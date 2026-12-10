import { useT } from "../../lib/i18n"
import { nightsBetween } from "../../lib/stay"
import { choices, type Stay, type Options } from "../../lib/quickReservation"
export default function StayBar({
  stay,
  options,
  change,
  resize,
}: {
  stay: Stay
  options: Options | null
  change: (patch: Partial<Stay>) => void
  resize: (delta: number) => void
}) {
  const { t, tn } = useT()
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
                onChange={(e) => change({ [k]: e.target.value })}
              />
            </label>
          ),
      )}
      <span>{tn(nightsBetween(stay.check_in_date, stay.check_out_date), "{n} night", "{n} nights")}</span>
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
