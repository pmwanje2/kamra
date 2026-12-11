import { useEffect, useId, useState, type KeyboardEvent } from "react"
import { useT } from "../lib/i18n"
import {
  effectiveOrientation,
  storeOrientation,
  storedOrientation,
  subscribeOrientation,
  type PrintOrientation,
  type PrintWidth,
} from "../lib/print"
import { cn } from "../lib/utils"

const OPTIONS: { value: PrintOrientation; label: string }[] = [
  { value: "auto", label: "Auto" },
  { value: "landscape", label: "Landscape" },
  { value: "portrait", label: "Portrait" },
]

export function PrintOrientationControl({
  reportKey,
  width,
  className,
}: {
  reportKey: string
  width: PrintWidth
  className?: string
}) {
  const { t } = useT()
  const labelId = useId()
  const [choice, setChoice] = useState<PrintOrientation>(() => storedOrientation(reportKey))

  useEffect(() => {
    setChoice(storedOrientation(reportKey))
    return subscribeOrientation(reportKey, () => setChoice(storedOrientation(reportKey)))
  }, [reportKey])

  const select = (next: PrintOrientation) => {
    setChoice(next)
    storeOrientation(reportKey, next)
  }

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return
    event.preventDefault()
    const delta = event.key === "ArrowRight" ? 1 : -1
    const nextIdx = (index + delta + OPTIONS.length) % OPTIONS.length
    select(OPTIONS[nextIdx].value)
  }

  const effective = effectiveOrientation(choice, width)
  const caption =
    effective !== null
      ? t("{product} sets the page orientation. The browser's Layout option follows it.")
      : t("Your browser's Layout option decides.")

  return (
    <div className={cn("inline-flex flex-col gap-1 print:hidden", className)}>
      <div className="flex flex-wrap items-center gap-2">
        <span id={labelId} className="text-xs font-medium text-muted-ink">
          {t("Print orientation")}
        </span>
        <div
          role="radiogroup"
          aria-label={t("Print orientation")}
          aria-labelledby={labelId}
          className="inline-flex items-center gap-0.5 rounded-lg border border-control bg-surface p-0.5"
        >
          {OPTIONS.map((opt, idx) => {
            const checked = choice === opt.value
            return (
              <button
                key={opt.value}
                type="button"
                role="radio"
                aria-checked={checked}
                tabIndex={checked ? 0 : -1}
                onClick={() => select(opt.value)}
                onKeyDown={(e) => onKeyDown(e, idx)}
                className={cn(
                  "rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus",
                  checked
                    ? "bg-accent-subtle text-accent-ink"
                    : "text-secondary-ink hover:bg-subtle",
                )}
              >
                {t(opt.label)}
              </button>
            )
          })}
        </div>
      </div>
      <p className="text-[11px] text-muted-ink">{caption}</p>
    </div>
  )
}
