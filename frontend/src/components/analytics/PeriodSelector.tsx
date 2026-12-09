import { useRef } from "react"
import { useSearchParams } from "react-router-dom"
import { useT } from "../../lib/i18n"
import type { PeriodId } from "../../types/analytics"

const options = [
  ["day", "Today"],
  ["mtd", "Month to date"],
  ["ytd", "Year to date"],
  ["range", "Date range"],
] as const
export interface PeriodSelection {
  period: PeriodId | "range"
  from_date?: string
  to_date?: string
}
export function PeriodSelector({
  allowRange = false,
  onChange,
}: {
  allowRange?: boolean
  onChange?: (value: PeriodSelection) => void
}) {
  const { t } = useT()
  const [params, setParams] = useSearchParams()
  const tabs = useRef<(HTMLButtonElement | null)[]>([])
  const choices = allowRange ? options : options.slice(0, 3)
  const selected = choices.find(([id]) => id === params.get("period"))?.[0] ?? "day"
  function update(period: PeriodSelection["period"], field?: string, value?: string) {
    const next = new URLSearchParams(params)
    next.set("period", period)
    if (period !== "range") {
      next.delete("from_date")
      next.delete("to_date")
    }
    if (field) {
      if (value) next.set(field, value)
      else next.delete(field)
    }
    setParams(next)
    onChange?.({
      period,
      from_date: next.get("from_date") ?? undefined,
      to_date: next.get("to_date") ?? undefined,
    })
  }
  return (
    <div>
      <div role="tablist" aria-label={t("Period")} className="flex flex-wrap gap-1">
        {choices.map(([id, label], i) => (
          <button
            type="button"
            role="tab"
            key={id}
            ref={(el) => {
              tabs.current[i] = el
            }}
            aria-selected={id === selected}
            className="rounded px-3 py-2 aria-selected:bg-accent-subtle"
            tabIndex={id === selected ? 0 : -1}
            onClick={() => update(id)}
            onKeyDown={(e) => {
              const next = {
                ArrowLeft: (i + choices.length - 1) % choices.length,
                ArrowRight: (i + 1) % choices.length,
                Home: 0,
                End: choices.length - 1,
              }[e.key]
              if (next === undefined) return
              e.preventDefault()
              update(choices[next][0])
              tabs.current[next]?.focus()
            }}
          >
            {t(label)}
          </button>
        ))}
      </div>
      {selected === "range" &&
        (["from_date", "to_date"] as const).map((field) => (
          <label key={field}>
            {t(field === "from_date" ? "From date" : "To date")}
            <input
              type="date"
              value={params.get(field) ?? ""}
              max={field === "from_date" ? (params.get("to_date") ?? undefined) : undefined}
              min={field === "to_date" ? (params.get("from_date") ?? undefined) : undefined}
              onChange={(e) => update("range", field, e.target.value)}
            />
          </label>
        ))}
    </div>
  )
}
