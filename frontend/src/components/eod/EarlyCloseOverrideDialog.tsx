import { useEffect, useRef, useState } from "react"
import { TriangleAlert, X } from "lucide-react"
import { Badge } from "../ui/badge"
import { Button } from "../ui/button"
import {
  DEFAULT_EARLY_CLOSE_REASONS,
  extractLocalDate,
  extractLocalTime,
  type CloseWindow,
} from "../../lib/eod"
import { useT } from "../../lib/i18n"
import { fmtDay } from "../../screens/AuditPack"

const MIN_RATIONALE_LEN = 15
const MAX_RATIONALE_LEN = 500
const MIN_DISTINCT_ALNUM = 3

const inputCls =
  "w-full rounded-lg border border-control bg-surface px-3 py-1.5 text-sm text-ink " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus disabled:opacity-60"

function formatPropertyLocal(iso?: string | null): string {
  const d = extractLocalDate(iso)
  const tm = extractLocalTime(iso)
  if (d && tm) return `${fmtDay(d)} ${tm}`
  if (d) return fmtDay(d)
  return tm || "—"
}

function countDistinctAlnum(text: string): number {
  const chars = new Set<string>()
  for (const ch of text.toLowerCase()) {
    if (/[\p{L}\p{N}]/u.test(ch)) chars.add(ch)
  }
  return chars.size
}

export interface EarlyCloseOverridePayload {
  reasonCode: string
  rationale: string
  confirmBusinessDate: string
}

export default function EarlyCloseOverrideDialog({
  businessDate,
  nextBusinessDate,
  propertyDate,
  propertyNow,
  closeWindow,
  busy = false,
  error,
  onCancel,
  onSubmit,
}: {
  businessDate: string
  nextBusinessDate: string
  propertyDate?: string
  propertyNow: string
  closeWindow: CloseWindow
  busy?: boolean
  error?: string | null
  onCancel: () => void
  onSubmit: (payload: EarlyCloseOverridePayload) => void
}) {
  const { t } = useT()
  const cancelRef = useRef<HTMLButtonElement>(null)
  const [reasonCode, setReasonCode] = useState("")
  const [rationale, setRationale] = useState("")
  const [confirmDate, setConfirmDate] = useState("")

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
  const reasons =
    closeWindow.early_close_reason_codes && closeWindow.early_close_reason_codes.length > 0
      ? closeWindow.early_close_reason_codes
      : DEFAULT_EARLY_CLOSE_REASONS

  const totalEarlyMinutes = Math.max(1, Math.round((closeWindow.seconds_until_eligible || 0) / 60))
  const earlyHours = Math.floor(totalEarlyMinutes / 60)
  const earlyMinutes = totalEarlyMinutes % 60
  const earlyDeltaText =
    earlyHours > 0
      ? t("{h}h {m}m before normal window", { h: earlyHours, m: earlyMinutes })
      : t("{m}m before normal window", { m: totalEarlyMinutes })

  const refPropertyDate = propertyDate || extractLocalDate(propertyNow)
  const rollsIntoFuture = Boolean(refPropertyDate && nextBusinessDate > refPropertyDate)

  const rationaleTrimmed = rationale.trim()
  const distinctAlnum = countDistinctAlnum(rationaleTrimmed)
  const rationaleValid =
    rationaleTrimmed.length >= MIN_RATIONALE_LEN &&
    rationaleTrimmed.length <= MAX_RATIONALE_LEN &&
    distinctAlnum >= MIN_DISTINCT_ALNUM
  const confirmValid = confirmDate.trim() === businessDate
  const canSubmit = Boolean(reasonCode) && rationaleValid && confirmValid && !busy

  const eligibleTime = extractLocalTime(closeWindow.eligible_at_local) || closeWindow.earliest_manual_close_time

  return (
    <div
      className="fixed inset-0 z-[60] flex items-end justify-center sm:items-center"
      role="dialog"
      aria-modal="true"
      aria-labelledby="early-override-title"
    >
      <div className="absolute inset-0 bg-black/40" onClick={() => !busy && onCancel()} aria-hidden />
      <div className="relative max-h-[92vh] w-full max-w-2xl overflow-y-auto rounded-t-2xl bg-surface shadow-2xl sm:rounded-2xl">
        <header className="flex items-start justify-between gap-3 border-b border-danger-line bg-danger-subtle/50 px-5 py-4">
          <div className="flex min-w-0 items-start gap-2.5">
            <TriangleAlert className="mt-0.5 size-5 shrink-0 text-danger-text" aria-hidden />
            <h2 id="early-override-title" className="text-lg font-semibold text-danger-ink">
              {t("Early Night Audit Override — {d}", { d: bdLabel })}
            </h2>
          </div>
          <Button type="button" variant="ghost" disabled={busy} onClick={onCancel} aria-label={t("Close")}>
            <X className="size-5" aria-hidden />
          </Button>
        </header>

        <div className="space-y-4 px-5 py-4 text-sm">
          <div className="grid gap-3 rounded-lg border border-line bg-canvas p-3.5 sm:grid-cols-3">
            <div>
              <div className="text-xs text-muted-ink">{t("Closing business date")}</div>
              <div className="mt-0.5 font-semibold text-ink">{bdLabel}</div>
              <div className="text-xs tabular-nums text-muted-ink">{businessDate}</div>
            </div>
            <div>
              <div className="text-xs text-muted-ink">{t("Property local clock")}</div>
              <div className="mt-0.5 font-medium tabular-nums text-ink">{formatPropertyLocal(propertyNow)}</div>
              <div className="text-xs text-warning-ink">{earlyDeltaText}</div>
            </div>
            <div>
              <div className="text-xs text-muted-ink">{t("Next business date after close")}</div>
              <div className="mt-0.5 font-semibold text-ink">{nextLabel}</div>
              {rollsIntoFuture && (
                <Badge tone="rose" className="mt-1">
                  {t("Future calendar date!")}
                </Badge>
              )}
            </div>
          </div>

          <div
            role="alert"
            className="flex items-start gap-2.5 rounded-lg border border-danger-line bg-danger-subtle px-3.5 py-2.5 text-danger-ink"
          >
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
            <p className="min-w-0 flex-1">
              {t(
                "Closing {bd} early will immediately post room nights and settle daily package breakage, roll the hotel into {next}, and alert Hotel Admin and Finance. This action cannot be undone.",
                { bd: bdLabel, next: nextLabel },
              )}
            </p>
          </div>

          <div className="space-y-3">
            <label className="block">
              <span className="mb-1 block font-medium text-ink">{t("Reason code")}</span>
              <select
                name="early_close_reason_code"
                value={reasonCode}
                disabled={busy}
                onChange={(e) => setReasonCode(e.target.value)}
                className={inputCls}
                required
              >
                <option value="">{t("Select a reason code…")}</option>
                {reasons.map((opt) => (
                  <option key={opt.code} value={opt.code}>
                    {t(opt.label)}
                  </option>
                ))}
              </select>
            </label>

            <label className="block">
              <div className="mb-1 flex items-center justify-between gap-2">
                <span className="font-medium text-ink">{t("Written rationale")}</span>
                <span className="text-xs tabular-nums text-muted-ink">
                  {t("{n} / 15 min characters", { n: rationaleTrimmed.length })}
                </span>
              </div>
              <textarea
                name="early_close_rationale"
                rows={3}
                maxLength={MAX_RATIONALE_LEN}
                value={rationale}
                disabled={busy}
                onChange={(e) => setRationale(e.target.value)}
                placeholder={t("Explain why this business date must close before {time}…", { time: eligibleTime })}
                className={inputCls}
                required
              />
              {rationaleTrimmed.length >= MIN_RATIONALE_LEN && distinctAlnum < MIN_DISTINCT_ALNUM && (
                <p className="mt-1 text-xs text-danger-text">
                  {t("Rationale must include at least 3 distinct letters or numbers.")}
                </p>
              )}
            </label>

            <label className="block">
              <span className="mb-1 block font-medium text-ink">{t("Confirm target business date")}</span>
              <span className="mb-1 block text-xs text-muted-ink">
                {t("Type {date} (YYYY-MM-DD) to confirm", { date: businessDate })}
              </span>
              <input
                type="text"
                name="confirm_business_date"
                autoComplete="off"
                value={confirmDate}
                disabled={busy}
                onChange={(e) => setConfirmDate(e.target.value)}
                placeholder={businessDate}
                className={`${inputCls} tabular-nums`}
                required
              />
            </label>
          </div>

          {error && (
            <p role="alert" className="rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-danger-ink">
              {error}
            </p>
          )}
        </div>

        <footer className="flex flex-wrap justify-end gap-2 border-t border-line-subtle px-5 py-3">
          <Button ref={cancelRef} type="button" variant="outline" disabled={busy} onClick={onCancel}>
            {t("Cancel")}
          </Button>
          <button
            type="button"
            disabled={!canSubmit}
            onClick={() =>
              onSubmit({
                reasonCode,
                rationale: rationaleTrimmed,
                confirmBusinessDate: confirmDate.trim(),
              })
            }
            className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3 py-1.5 text-sm font-medium text-white dark:text-white transition-colors hover:bg-rose-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus disabled:pointer-events-none disabled:opacity-50"
          >
            <TriangleAlert className="size-4" aria-hidden />
            {t("Override & Close {d} Early", { d: bdLabel })}
          </button>
        </footer>
      </div>
    </div>
  )
}
