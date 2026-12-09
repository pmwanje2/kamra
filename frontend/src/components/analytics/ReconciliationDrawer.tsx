import { useEffect, useId, useRef } from "react"
import { Link, useLocation } from "react-router-dom"
import { useT } from "../../lib/i18n"
import { State, numeric, type AnalyticsState } from "./shared"

export interface ReconciliationDrawerProps extends AnalyticsState {
  title: string
  /** Pass the same display value used by KpiCard. */
  value: string | number
  steps: readonly string[]
  items: readonly { label: string; value: string | number; href?: string }[]
  onClose: () => void
}
export function ReconciliationDrawer({
  title,
  value,
  steps,
  items,
  onClose,
  ...state
}: ReconciliationDrawerProps) {
  const { t } = useT()
  const { search } = useLocation()
  const id = useId()
  const panel = useRef<HTMLDivElement>(null)
  const closeRef = useRef(onClose)
  useEffect(() => {
    closeRef.current = onClose
  }, [onClose])
  useEffect(() => {
    const trigger = document.activeElement
    const overflow = document.body.style.overflow
    document.body.style.overflow = "hidden"
    panel.current?.querySelector("button")?.focus()
    function handle(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault()
        closeRef.current()
        return
      }
      if (e.key !== "Tab") return
      const elements = panel.current?.querySelectorAll<HTMLElement>("button,a[href]")
      if (!elements?.length) return
      const first = elements[0],
        last = elements[elements.length - 1]
      if (
        !panel.current?.contains(document.activeElement) ||
        document.activeElement === (e.shiftKey ? first : last)
      ) {
        e.preventDefault()
        ;(e.shiftKey ? last : first).focus()
      }
    }
    document.addEventListener("keydown", handle)
    return () => {
      document.removeEventListener("keydown", handle)
      document.body.style.overflow = overflow
      if (trigger instanceof HTMLElement) trigger.focus()
    }
  }, [])
  function target(href: string) {
    const url = new URL(href, window.location.origin)
    new URLSearchParams(search).forEach((v, k) => {
      if (!url.searchParams.has(k)) url.searchParams.set(k, v)
    })
    return url.pathname + url.search + url.hash
  }
  return (
    <div className="fixed inset-0 z-50 bg-black/40">
      <div
        ref={panel}
        role="dialog"
        aria-modal="true"
        aria-labelledby={id}
        className="absolute inset-y-0 end-0 flex w-full flex-col bg-surface shadow-xl sm:max-w-lg"
      >
        <header className="flex justify-between border-b p-4">
          <h2 id={id}>{t(title)}</h2>
          <button type="button" onClick={onClose}>
            {t("Close")}
          </button>
        </header>
        <State {...state}>
          <div className="flex-1 overflow-y-auto p-4">
            <ol className="list-decimal ps-5">
              {steps.map((step, i) => (
                <li key={i}>{t(step)}</li>
              ))}
            </ol>
            <dl>
              {items.map((item, i) => (
                <div key={i} className="flex justify-between">
                  <dt>
                    {item.href ? (
                      <Link className="underline" to={target(item.href)}>
                        {item.label}
                      </Link>
                    ) : (
                      item.label
                    )}
                  </dt>
                  <dd className={numeric}>{item.value}</dd>
                </div>
              ))}
            </dl>
          </div>
          <footer className="flex justify-between border-t p-4">
            {t("Total")}
            <strong className={numeric}>{value}</strong>
          </footer>
        </State>
      </div>
    </div>
  )
}
