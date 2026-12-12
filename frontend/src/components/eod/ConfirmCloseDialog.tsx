import { useEffect, useRef } from "react"
import { MoonStar, TriangleAlert, X } from "lucide-react"
import { Button } from "../ui/button"
import { extractLocalDate, extractLocalTime } from "../../lib/eod"
import { useT } from "../../lib/i18n"
import { fmtDay } from "../../screens/AuditPack"

function formatPropertyLocal(iso?: string | null): string {
  const d = extractLocalDate(iso)
  const tm = extractLocalTime(iso)
  if (d && tm) return `${fmtDay(d)} ${tm}`
  if (d) return fmtDay(d)
  return tm || "—"
}

export default function ConfirmCloseDialog({
  propertyName,
  businessDate,
  nextBusinessDate,
  propertyNow,
  warningsCount,
  overriddenBlockersCount,
  busy = false,
  onCancel,
  onConfirm,
}: {
  propertyName: string
  businessDate: string
  nextBusinessDate: string
  propertyNow: string
  warningsCount: number
  overriddenBlockersCount: number
  busy?: boolean
  onCancel: () => void
  onConfirm: () => void
}) {
  const { t } = useT()
  const cancelRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    cancelRef.current?.focus()
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !busy) onCancel()
    }
    document.addEventListener("keydown", onKey)
    return () => document.removeEventListener("keydown", onKey)
  }, [busy, onCancel])

  const bdLabel = fmtDay(businessDate)
  const nextLabel = fmtDay(nextBusinessDate)

  return (
    <div
      className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center"
      role="dialog"
      aria-modal="true"
      aria-labelledby="confirm-close-title"
    >
      <div className="absolute inset-0 bg-black/40" onClick={() => !busy && onCancel()} aria-hidden />
      <div className="relative w-full max-w-lg rounded-t-2xl bg-surface shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-line px-5 py-4">
          <div className="min-w-0">
            <h2 id="confirm-close-title" className="text-lg font-semibold text-ink">
              {t("Confirm Night Audit — {d}", { d: bdLabel })}
            </h2>
          </div>
          <Button type="button" variant="ghost" disabled={busy} onClick={onCancel} aria-label={t("Close")}>
            <X className="size-5" aria-hidden />
          </Button>
        </header>

        <div className="space-y-4 px-5 py-4 text-sm">
          <dl className="grid grid-cols-2 gap-x-4 gap-y-3 rounded-lg border border-line bg-canvas p-3.5">
            <div>
              <dt className="text-xs text-muted-ink">{t("Property")}</dt>
              <dd className="mt-0.5 font-medium text-ink">{propertyName}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-ink">{t("Property local time")}</dt>
              <dd className="mt-0.5 font-medium tabular-nums text-ink">{formatPropertyLocal(propertyNow)}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-ink">{t("Closing business date")}</dt>
              <dd className="mt-0.5 font-semibold text-ink">{bdLabel}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-ink">{t("Next business date")}</dt>
              <dd className="mt-0.5 font-semibold text-ink">{nextLabel}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-ink">{t("Unresolved warnings")}</dt>
              <dd className="mt-0.5 font-medium tabular-nums text-ink">{warningsCount}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-ink">{t("Overridden blockers")}</dt>
              <dd className="mt-0.5 font-medium tabular-nums text-ink">{overriddenBlockersCount}</dd>
            </div>
          </dl>

          <div className="flex items-start gap-2.5 rounded-lg border border-warning-line bg-warning-subtle px-3.5 py-2.5 text-warning-ink">
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
            <p className="min-w-0 flex-1">
              {t(
                "Closing posts room and tax for in-house guests, applies no-show policy, and rolls the business date to {next}. This cannot be undone.",
                { next: nextLabel },
              )}
            </p>
          </div>
        </div>

        <footer className="flex flex-wrap justify-end gap-2 border-t border-line-subtle px-5 py-3">
          <Button ref={cancelRef} type="button" variant="outline" disabled={busy} onClick={onCancel}>
            {t("Cancel")}
          </Button>
          <Button type="button" variant="primary" disabled={busy} onClick={onConfirm}>
            <MoonStar className="size-4" aria-hidden />
            {t("Confirm & Close {d}", { d: bdLabel })}
          </Button>
        </footer>
      </div>
    </div>
  )
}
