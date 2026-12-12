import { useEffect, useRef } from "react"
import { FileText, Info, RefreshCw } from "lucide-react"
import { Button } from "../ui/button"
import { extractLocalDate, extractLocalTime, type DayCloseRefusal } from "../../lib/eod"
import { useT } from "../../lib/i18n"
import { fmtDay } from "../../screens/AuditPack"

function formatClosedWhen(iso?: string | null): string {
  const d = extractLocalDate(iso)
  const tm = extractLocalTime(iso)
  if (d && tm) return `${fmtDay(d)} ${tm}`
  if (tm) return tm
  if (d) return fmtDay(d)
  return ""
}

export default function StaleDateConflictDialog({
  expectedBusinessDate,
  refusal,
  onInspectPack,
  onReload,
}: {
  expectedBusinessDate: string
  refusal: DayCloseRefusal
  onInspectPack: (auditId: string) => void
  onReload: () => void
}) {
  const { t } = useT()
  const reloadRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    reloadRef.current?.focus()
  }, [])

  const expectedLabel = fmtDay(expectedBusinessDate)
  const currentDate = refusal.expected?.current_business_date || ""
  const currentLabel = currentDate ? fmtDay(currentDate) : ""
  const lastAudit = refusal.last_closed_audit
  const closedAudit = lastAudit?.audit || refusal.expected?.closed_audit || null
  const hasPack = lastAudit ? lastAudit.has_pack !== false : Boolean(closedAudit)
  const trigger = lastAudit?.run_trigger || refusal.expected?.closed_trigger || null
  const closedBy = lastAudit?.run_by_name || lastAudit?.run_by || t("Staff")
  const when = formatClosedWhen(lastAudit?.closed_at_property_local || refusal.expected?.closed_at_local)

  const body =
    when && currentLabel
      ? trigger === "Scheduled"
        ? t(
            "{expected} was closed automatically at {when}. The property's current open business date is now {current}. No changes were made to {current}.",
            { expected: expectedLabel, when, current: currentLabel },
          )
        : t(
            "{expected} was closed manually by {who} at {when}. The property's current open business date is now {current}. No changes were made to {current}.",
            { expected: expectedLabel, who: closedBy, when, current: currentLabel },
          )
      : currentLabel
        ? t("The property's current open business date is now {current}. No changes were made to {current}.", {
            current: currentLabel,
          })
        : t("The property's business date has changed. No changes were made.")

  return (
    <div
      className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center"
      role="dialog"
      aria-modal="true"
      aria-labelledby="stale-conflict-title"
    >
      <div className="absolute inset-0 bg-black/40" aria-hidden />
      <div className="relative w-full max-w-lg rounded-t-2xl bg-surface shadow-2xl sm:rounded-2xl">
        <header className="flex items-start gap-2.5 border-b border-warning-line bg-warning-subtle/50 px-5 py-4">
          <Info className="mt-0.5 size-5 shrink-0 text-warning-ink" aria-hidden />
          <h2 id="stale-conflict-title" className="text-lg font-semibold text-ink">
            {t("Business date {d} is already closed", { d: expectedLabel })}
          </h2>
        </header>

        <div className="px-5 py-4 text-sm text-secondary-ink">
          <p className="leading-relaxed">{body}</p>
        </div>

        <footer className="flex flex-wrap justify-end gap-2 border-t border-line-subtle px-5 py-3">
          {closedAudit && hasPack && (
            <Button type="button" variant="outline" onClick={() => onInspectPack(closedAudit)}>
              <FileText className="size-4" aria-hidden />
              {t("Inspect {d} Audit Pack", { d: expectedLabel })}
            </Button>
          )}
          <Button ref={reloadRef} type="button" variant="primary" onClick={onReload}>
            <RefreshCw className="size-4" aria-hidden />
            {currentLabel ? t("Reload End of Day ({d})", { d: currentLabel }) : t("Reload End of Day")}
          </Button>
        </footer>
      </div>
    </div>
  )
}
