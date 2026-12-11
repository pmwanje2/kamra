import { Badge } from "../ui/badge"
import { useT } from "../../lib/i18n"
import type { RevenueBasisInfo } from "../../types/analytics"

export function RevenueBasisBadge({ basis }: { basis?: RevenueBasisInfo | null }) {
  const { t } = useT()
  if (!basis || basis.label === "as_posted") return null
  if (basis.label === "net_of_vat") {
    return <Badge tone="sky">{t("Net of VAT")}</Badge>
  }
  if (basis.label === "gross_incl_tax") {
    return (
      <span role="status" className="inline-flex flex-wrap items-center gap-1.5 text-xs text-warning-ink">
        <Badge tone="amber">{t("Warning")}</Badge>
        <span>{t("Revenue is shown including tax because the ERP tax basis could not be read.")}</span>
      </span>
    )
  }
  return null
}
