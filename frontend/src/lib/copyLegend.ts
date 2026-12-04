type LegendOptions = { isVoid?: boolean; isDraft?: boolean }
type LegendState = "error" | "neutral" | "info" | "warning"

export function copyLegend(revision: number | null | undefined, options: LegendOptions = {}): {
  label: string
  state: LegendState
} {
  if (options.isVoid) return { label: "VOID", state: "error" }
  if (options.isDraft) return { label: "DRAFT", state: "neutral" }
  if (revision != null && revision >= 2) return { label: `COPY ${revision - 1}`, state: "warning" }
  return { label: "ORIGINAL", state: "info" }
}
