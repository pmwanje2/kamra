import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react"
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
  defaultChoice = "auto",
  className,
}: {
  reportKey: string
  width: PrintWidth
  defaultChoice?: PrintOrientation
  className?: string
}) {
  const { t } = useT()
  const labelId = useId()
  const buttonRefs = useRef<(HTMLButtonElement | null)[]>([])
  const [choice, setChoice] = useState<PrintOrientation>(() => storedOrientation(reportKey, defaultChoice))

  useEffect(() => {
    setChoice(storedOrientation(reportKey, defaultChoice))
    return subscribeOrientation(reportKey, () => setChoice(storedOrientation(reportKey, defaultChoice)))
  }, [reportKey, defaultChoice])

  const select = (next: PrintOrientation) => {
    setChoice(next)
    storeOrientation(reportKey, next)
  }

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let nextIdx: number | null = null
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      nextIdx = (index + 1) % OPTIONS.length
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      nextIdx = (index - 1 + OPTIONS.length) % OPTIONS.length
    } else if (event.key === "Home") {
      nextIdx = 0
    } else if (event.key === "End") {
      nextIdx = OPTIONS.length - 1
    }
    if (nextIdx === null) return
    event.preventDefault()
    select(OPTIONS[nextIdx].value)
    buttonRefs.current[nextIdx]?.focus()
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
                ref={(el) => {
                  buttonRefs.current[idx] = el
                }}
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
