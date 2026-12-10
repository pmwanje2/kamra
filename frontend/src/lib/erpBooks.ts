/*  Books screens the site's ERP keeps (kamra.erp_books on the server).
    The shell boot sets window.kamra_erp_screens to {screen: {label, url}};
    a kept screen is left out of the navigation and, opened by URL, points
    at the ERP screen instead. Its endpoints refuse on the server anyway.
    It also sets window.kamra_erp_pos_url to the site's own point of sale
    when another one runs the restaurants (null otherwise). */

export interface KeptScreen {
  label: string
  url: string
}

declare global {
  interface Window {
    kamra_erp_screens?: Record<string, KeptScreen>
    kamra_erp_pos_url?: string | null
  }
}

const ROUTE_SCREEN: Record<string, string> = {
  "/payables": "payables",
  "/cash-forecast": "cash_forecast",
  "/profit-and-loss": "profit_and_loss",
  "/balance-sheet": "balance_sheet",
  "/accounting-export": "accounting_export",
  "/receivables": "receivables",
}

/** The ERP screen that keeps this route's books, or undefined. */
export function keptInErp(path: string): KeptScreen | undefined {
  const screens = typeof window === "undefined" ? undefined : window.kamra_erp_screens
  if (!screens) return undefined
  const clean = path.replace(/\/+$/, "").toLowerCase()
  const route = Object.keys(ROUTE_SCREEN).find((r) => clean === r || clean.startsWith(r + "/"))
  return route ? screens[ROUTE_SCREEN[route]] : undefined
}

/** The site-local route of the point of sale that runs the restaurants, when it is not this app's own. */
export function erpPosUrl(): string | undefined {
  return (typeof window === "undefined" ? undefined : window.kamra_erp_pos_url) || undefined
}

export function outletTillUrl(session?: string | null): string | undefined {
  const base = erpPosUrl()?.trim()
  if (!base || base.startsWith("//") || base.includes("\\") || !/^(?:\/|https?:\/\/)/i.test(base)) return undefined

  try {
    const url = new URL(base, window.location.origin)
    if (url.origin !== window.location.origin || !/^https?:$/.test(url.protocol)) return undefined
    // A returned pathname must remain site-relative. Desk screens cannot close tills.
    if (url.pathname.startsWith("//") || /^\/app(?:\/|$)/i.test(decodeURIComponent(url.pathname))) return undefined

    url.pathname = url.pathname.replace(/\/+$/, "") + "/open-entries"
    const trimmed = session?.trim()
    if (trimmed) url.searchParams.set("entry", trimmed)
    else url.searchParams.delete("entry")
    return url.pathname + url.search
  } catch {
    return undefined
  }
}

export function outletReferenceUrl(field: string, value: string): string | undefined {
  if (field === "till" || field === "pos_opening_entry") return outletTillUrl(value)
  if (!outletTillUrl() || value === "." || value === "..") return undefined
  const doc = field === "pos_invoice" ? "pos-invoice"
    : field === "consolidated_invoice" || field === "sales_invoice" ? "sales-invoice" : undefined
  return doc ? `/app/${doc}/${encodeURIComponent(value)}` : undefined
}

/** Where an in-app route lives when this app no longer does the job: the ERP
 *  screen that keeps a books route, or the outlet point of sale for /pos. */
export function externalRoute(path: string): string | undefined {
  const kept = keptInErp(path)
  if (kept) return kept.url
  const clean = path.replace(/\/+$/, "").toLowerCase()
  return clean === "/pos" ? erpPosUrl() : undefined
}
