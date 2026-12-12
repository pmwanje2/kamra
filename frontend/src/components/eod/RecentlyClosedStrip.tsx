import { FileText, Info } from "lucide-react"
import { Button } from "../ui/button"
import { extractLocalTime, type LastClosedAudit } from "../../lib/eod"
import { fmtAmount } from "../../lib/money"
import { useT } from "../../lib/i18n"
import { fmtDay } from "../../screens/AuditPack"

export default function RecentlyClosedStrip({
  audit,
  currentBusinessDate,
  currency,
  currencySymbol,
  onInspectPack,
  className,
}: {
  audit: LastClosedAudit
  currentBusinessDate: string
  currency?: string
  currencySymbol?: string
  onInspectPack: (auditId: string) => void
  className?: string
}) {
  const { t } = useT()
  const prevBd = fmtDay(audit.business_date)
  const curBd = fmtDay(currentBusinessDate)
  const time = extractLocalTime(audit.closed_at_property_local) || "—"
  const n = Number(audit.room_charges_posted ?? 0)
  const ns = Number(audit.no_shows_flagged ?? 0)
  const isScheduled = audit.run_trigger === "Scheduled"
  const who = audit.run_by_name || audit.run_by || t("Staff")

  const hasAmount = typeof audit.amount_posted === "number" && Number.isFinite(audit.amount_posted)
  const effectiveCurrency = currency || audit.currency || undefined
  const formattedAmount = hasAmount
    ? `${currencySymbol ?? (effectiveCurrency ? `${effectiveCurrency} ` : "")}${fmtAmount(audit.amount_posted, effectiveCurrency)}`
    : null

  const copy = isScheduled
    ? formattedAmount
      ? t(
          "Business date {prev_bd} was closed automatically at {time} ({n} room nights, {amount} posted, {ns} no-shows). Today's open business date is {cur_bd}.",
          { prev_bd: prevBd, time, n, amount: formattedAmount, ns, cur_bd: curBd },
        )
      : t(
          "Business date {prev_bd} was closed automatically at {time} ({n} room nights, {ns} no-shows). Today's open business date is {cur_bd}.",
          { prev_bd: prevBd, time, n, ns, cur_bd: curBd },
        )
    : formattedAmount
      ? t(
          "Business date {prev_bd} was closed manually by {who} at {time} ({n} room nights, {amount} posted, {ns} no-shows). Today's open business date is {cur_bd}.",
          { prev_bd: prevBd, who, time, n, amount: formattedAmount, ns, cur_bd: curBd },
        )
      : t(
          "Business date {prev_bd} was closed manually by {who} at {time} ({n} room nights, {ns} no-shows). Today's open business date is {cur_bd}.",
          { prev_bd: prevBd, who, time, n, ns, cur_bd: curBd },
        )

  return (
    <div
      role="status"
      data-testid="recently-closed-strip"
      className={[
        "flex flex-wrap items-center justify-between gap-3 rounded-lg border border-sky-200 bg-sky-50 px-3.5 py-2.5 text-sm text-sky-900 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-100",
        className ?? "",
      ]
        .filter(Boolean)
        .join(" ")}
    >
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <Info className="mt-0.5 size-4 shrink-0" aria-hidden />
        <p className="min-w-0 flex-1">{copy}</p>
      </div>
      {audit.has_pack && audit.audit && (
        <Button
          type="button"
          variant="outline"
          className="shrink-0 bg-surface text-ink"
          onClick={() => onInspectPack(audit.audit)}
        >
          <FileText className="size-4" aria-hidden />
          {t("View {d} Audit Pack", { d: prevBd })}
        </Button>
      )}
    </div>
  )
}
