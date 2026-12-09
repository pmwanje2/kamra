import type { ReactNode } from "react"
import { useT } from "../../lib/i18n"

export interface AnalyticsState {
  loading?: boolean
  empty?: boolean
  error?: string
  refused?: string
  warnings?: readonly string[]
}

export function State({
  loading,
  empty,
  error,
  refused,
  warnings,
  children,
}: AnalyticsState & { children: ReactNode }) {
  const { t } = useT()
  if (loading) return <p role="status">{t("Loading…")}</p>
  if (error || refused) return <p role="alert">{t(error || refused!)}</p>
  return (
    <>
      {warnings?.length ? (
        <div role="status" className="rounded bg-warning-subtle p-2 text-warning-ink">
          {[...new Set(warnings)].map((w) => (
            <p key={w}>{t(w)}</p>
          ))}
        </div>
      ) : null}
      {empty ? <p role="status">{t("No data")}</p> : children}
    </>
  )
}

export const numeric = "text-end tabular-nums px-3 py-2"
export function TableFrame({ children }: { children: ReactNode }) {
  return (
    <div className="min-w-0 max-w-full overflow-x-auto rounded-xl border border-line bg-surface">
      {children}
    </div>
  )
}
