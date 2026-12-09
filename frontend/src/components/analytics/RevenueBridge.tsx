import type { PeriodPayload } from "../../types/analytics"
import { fmtAmount } from "../../lib/money"
import { useT } from "../../lib/i18n"
import { State, numeric, type AnalyticsState } from "./shared"
export function RevenueBridge({ period, ...state }: AnalyticsState & { period?: PeriodPayload | null }) {
  const { t } = useT()
  const rooms = period?.rooms
  const movement = rooms?.deferral
  const rows: [string, number][] =
    rooms && movement
      ? [
          ["Billed in period", rooms.billed],
          ["Less: Billed ahead for future nights", -movement.billed_ahead],
          ["Plus: Released from prior billing", movement.released],
          ["Earned revenue", rooms.earned],
          ["Opening deferred revenue", movement.opening],
          ["Closing deferred revenue", movement.closing],
          ["Revenue reconciliation", rooms.billed - movement.billed_ahead + movement.released - rooms.earned],
          [
            "Deferred revenue reconciliation",
            movement.opening + movement.billed_ahead - movement.released - movement.closing,
          ],
        ]
      : []
  return (
    <State
      {...state}
      empty={state.empty || !period}
      warnings={[...(period?.warnings ?? []), ...(state.warnings ?? [])]}
    >
      <section className="rounded-xl border border-line bg-surface p-4">
        <h2>
          {t("Revenue bridge")} ({period?.currency})
        </h2>
        <dl>
          {rows.map(([label, amount]) => (
            <div
              key={label}
              className={`flex items-baseline justify-between ${label === "Earned revenue" ? "border-t font-semibold" : ""}`}
            >
              <dt>{t(label)}</dt>
              <dd className={numeric}>{fmtAmount(amount, period?.currency)}</dd>
            </div>
          ))}
        </dl>
      </section>
    </State>
  )
}
