import type { TenderMode } from "./money"

export const DEFAULT_TENDER_TYPES: Readonly<Record<string, string>> = {
  Cash: "Cash",
  "Foreign Cash": "Foreign Cash",
  Card: "Card",
  "Bank Transfer": "Bank Transfer",
  "Payment Link": "Payment Link",
}

export const REFERENCE_REQUIRED_TENDER_TYPES = ["Instant", "Bank Transfer", "Card"] as const

export type TenderLocale = {
  payment_tender_types?: Record<string, string>
}

export type TenderChoice = {
  mode: string
  currency: string
}

export function tenderTypeOf(
  locale: TenderLocale | null | undefined,
  mode: string | null | undefined,
): string {
  if (!mode) return "Other"
  return locale?.payment_tender_types?.[mode] ?? DEFAULT_TENDER_TYPES[mode] ?? "Other"
}

export function tenderNeedsReference(
  locale: TenderLocale | null | undefined,
  mode: string | null | undefined,
): boolean {
  if (!mode) return false
  return (REFERENCE_REQUIRED_TENDER_TYPES as readonly string[]).includes(
    tenderTypeOf(locale, mode),
  )
}

export type WalkInTenderMode = TenderMode & { useForeignCash?: boolean }

export function resolveWalkInTender(
  modes: WalkInTenderMode[],
  home: string,
  requested: TenderChoice,
  preferredCurrency?: string | null,
  tenderableRates: Readonly<Record<string, number>> = {},
): TenderChoice {
  const item =
    modes.find(({ mode }) => mode === requested.mode) ??
    modes.find(({ currencies }) => currencies.includes(home)) ??
    modes[0]
  if (!item) return { mode: "", currency: "" }
  if (requested.currency) {
    const valid = item.mode === requested.mode && item.currencies.includes(requested.currency)
    return { mode: item.mode, currency: valid ? requested.currency : "" }
  }
  const preferred = (preferredCurrency || "").trim().toUpperCase()
  const homeCode = (home || "").trim().toUpperCase()
  if (
    preferred &&
    preferred !== homeCode &&
    item.currencies.includes(preferred) &&
    Number(tenderableRates[preferred]) > 0
  ) {
    const promoted =
      item.useForeignCash &&
      modes.some((m) => m.mode === "Foreign Cash" && m.currencies.includes(preferred))
        ? "Foreign Cash"
        : item.mode
    return { mode: promoted, currency: preferred }
  }
  if (item.currencies.includes(home)) {
    return { mode: item.mode, currency: home }
  }
  const enabled = item.currencies.filter((code) => Number(tenderableRates[code]) > 0)
  return { mode: item.mode, currency: enabled.length === 1 ? enabled[0] : "" }
}
