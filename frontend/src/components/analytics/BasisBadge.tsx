import { CircleCheck, Clock, TriangleAlert, CircleX } from "lucide-react"
import type { PeriodStatus } from "../../types/analytics"
import { useT } from "../../lib/i18n"

const badges = {
  closed: [CircleCheck, "Audited", "bg-success-subtle text-success-ink"],
  open: [Clock, "Open day", "bg-info-subtle text-info-ink"],
  projected: [TriangleAlert, "Projected", "bg-warning-subtle text-warning-ink"],
  unavailable: [CircleX, "Unavailable", "bg-danger-subtle text-danger-ink"],
} as const
export type BasisStatus = PeriodStatus | "projected" | "unavailable"
export function BasisBadge({ status }: { status: BasisStatus }) {
  const { t } = useT()
  const [Icon, label, color] = badges[status]
  return (
    <span className={`inline-flex items-center gap-1 rounded px-2 py-1 text-xs ${color}`}>
      <Icon size={14} aria-hidden="true" />
      {t(label)}
    </span>
  )
}
