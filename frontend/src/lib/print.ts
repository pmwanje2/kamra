export type PrintOrientation = "auto" | "landscape" | "portrait"
export type PrintWidth = "wide" | "narrow"
export const WIDE_COLUMN_THRESHOLD = 9

const STORAGE_PREFIX = "kamra.print.orientation"
const ORIENTATION_EVENT = "kamra:print-orientation"
const STYLE_ATTR = "data-print-orientation"
const FALLBACK_CLEANUP_MS = 60_000

let activeCleanup: (() => void) | null = null

export function effectiveOrientation(
  choice: PrintOrientation,
  width: PrintWidth,
): "landscape" | "portrait" | null {
  if (choice === "landscape" || choice === "portrait") return choice
  return width === "wide" ? "landscape" : null
}

export function measureWidth(root: ParentNode): PrintWidth {
  for (const table of root.querySelectorAll("table")) {
    const firstRow = table.querySelector("thead tr")
    if (!firstRow) continue
    if (firstRow.querySelectorAll("th").length >= WIDE_COLUMN_THRESHOLD) return "wide"
  }
  return "narrow"
}

export function orientationCss(o: "landscape" | "portrait" | null): string {
  if (o === "landscape") return "@page { size: A4 landscape; }"
  if (o === "portrait") return "@page { size: A4 portrait; }"
  return ""
}

export function storedOrientation(
  reportKey: string,
  defaultChoice: PrintOrientation = "auto",
): PrintOrientation {
  try {
    if (typeof window === "undefined") return defaultChoice
    const value = window.localStorage.getItem(`${STORAGE_PREFIX}.${reportKey}`)
    if (value === "auto" || value === "landscape" || value === "portrait") return value
  } catch {
    // Ignore storage errors in restricted browsing contexts.
  }
  return defaultChoice
}

export function storeOrientation(reportKey: string, o: PrintOrientation): void {
  try {
    if (typeof window !== "undefined") {
      window.localStorage.setItem(`${STORAGE_PREFIX}.${reportKey}`, o)
      window.dispatchEvent(new CustomEvent(ORIENTATION_EVENT, { detail: { reportKey, orientation: o } }))
    }
  } catch {
    // Ignore storage errors in restricted browsing contexts.
  }
}

export function subscribeOrientation(reportKey: string, onChange: () => void): () => void {
  if (typeof window === "undefined") return () => {}
  const handler = (event: Event) => {
    const detail = (event as CustomEvent<{ reportKey?: string }>).detail
    if (!detail?.reportKey || detail.reportKey === reportKey) onChange()
  }
  window.addEventListener(ORIENTATION_EVENT, handler)
  return () => window.removeEventListener(ORIENTATION_EVENT, handler)
}

function clearInjectedStyles() {
  if (activeCleanup) {
    const fn = activeCleanup
    activeCleanup = null
    fn()
  }
  if (typeof document !== "undefined") {
    document.head?.querySelectorAll(`style[${STYLE_ATTR}]`).forEach((el) => el.remove())
  }
}

export function printWithOrientation(opts: {
  reportKey: string
  width?: PrintWidth
  root?: ParentNode
  choice?: PrintOrientation
  defaultChoice?: PrintOrientation
  delayMs?: number
}): void {
  const choice = opts.choice ?? storedOrientation(opts.reportKey, opts.defaultChoice ?? "auto")
  const width =
    opts.width ??
    (opts.root ? measureWidth(opts.root) : typeof document !== "undefined" ? measureWidth(document) : "narrow")
  const orientation = effectiveOrientation(choice, width)
  const css = orientationCss(orientation)

  clearInjectedStyles()

  if (css && typeof document !== "undefined" && document.head) {
    const style = document.createElement("style")
    style.setAttribute(STYLE_ATTR, orientation!)
    style.textContent = css
    document.head.appendChild(style)

    let cleaned = false
    let timer: ReturnType<typeof setTimeout> | null = null
    const cleanup = () => {
      if (cleaned) return
      cleaned = true
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("afterprint", cleanup)
      }
      style.remove()
      if (activeCleanup === cleanup) activeCleanup = null
    }
    activeCleanup = cleanup
    if (typeof window !== "undefined") {
      window.addEventListener("afterprint", cleanup, { once: true })
    }
    timer = setTimeout(cleanup, FALLBACK_CLEANUP_MS)
  }

  if (typeof window === "undefined") return
  const delay = opts.delayMs ?? 60
  if (delay <= 0) {
    window.print()
  } else {
    window.setTimeout(() => window.print(), delay)
  }
}
