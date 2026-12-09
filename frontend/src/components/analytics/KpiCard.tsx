import { useState, type ComponentProps } from "react"
import { ChartColumn } from "lucide-react"
import { StatCard } from "../ui/stat-card"
import { BasisBadge, type BasisStatus } from "./BasisBadge"
import { State, type AnalyticsState } from "./shared"
import { useT } from "../../lib/i18n"

import { ReconciliationDrawer, type ReconciliationDrawerProps } from "./ReconciliationDrawer"

export interface KpiCardProps extends AnalyticsState {
  title: string
  value: string | number | null
  basis: string
  status: BasisStatus
  delta?: ComponentProps<typeof StatCard>["delta"]
  secondaryLine?: string
  reconciliation?: Pick<ReconciliationDrawerProps, "steps" | "items">
  onDrilldown?: () => void
}
export function KpiCard({
  title,
  value,
  basis,
  status,
  delta,
  secondaryLine,
  reconciliation,
  onDrilldown,
  ...state
}: KpiCardProps) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const empty = state.empty || value == null
  const ready = !empty && !state.loading && !state.refused && !state.error
  return (
    <>
      <StatCard
        label={title}
        icon={<ChartColumn aria-hidden="true" />}
        className="[&>div:nth-child(2)]:justify-end"
        value={
          <State {...state} empty={empty}>
            <span className="block text-right tabular-nums">{value}</span>
          </State>
        }
        delta={ready ? delta : undefined}
        sub={
          <div className="space-y-1">
            <p>{t(basis)}</p>
            <BasisBadge status={status} />
            {ready && secondaryLine && <p>{t(secondaryLine)}</p>}
            {ready && (onDrilldown || reconciliation) && (
              <button
                type="button"
                className="block underline"
                aria-haspopup="dialog"
                onClick={() => {
                  onDrilldown?.()
                  if (reconciliation) setOpen(true)
                }}
              >
                {t("View calculation")}
              </button>
            )}
          </div>
        }
      />
      {ready && open && reconciliation && (
        <ReconciliationDrawer
          {...reconciliation}
          title={title}
          value={value}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  )
}
