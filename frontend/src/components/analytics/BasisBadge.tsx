import { CircleCheck, Clock, TriangleAlert, CircleX } from "lucide-react"
import type { PeriodStatus } from "../../types/analytics"
import { useT } from "../../lib/i18n"

const badges = {
  closed: [CircleCheck, "Audited", "bg-green-50 text-green-800"],
  open: [Clock, "Open day", "bg-blue-50 text-blue-800"],
  projected: [TriangleAlert, "Projected", "bg-amber-50 text-amber-900"],
  unavailable: [CircleX, "Unavailable", "bg-red-50 text-red-800"],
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
