// The currency of a payment on the screens with a plain method list: room, group, deposit and check-out.
// A card or a bank transfer is taken in every currency it has a settlement account for. Foreign notes
// can need change, so they stay on the folio's own payment form.
import { t, useT } from "../lib/i18n"
import { moneyStep, type TenderMode } from "../lib/money"
import { useSettlementQuote } from "./SettlementPreview"
import { cardAccountNote, resolveTender, tenderAmount, tenderModes, tenderReady, tenderTypeOf, useTenderRates } from "./TenderPicker"

type Vocabulary = Parameters<typeof tenderModes>[0] & { currency_decimals?: Record<string, number> }

export function currencyModes(loc: Vocabulary, home: string): TenderMode[] {
  return tenderModes(loc, home).flatMap(({ mode, currencies }) => {
    const type = tenderTypeOf(loc, mode)
    const taken = type === "Card" || type === "Bank Transfer" ? currencies : currencies.filter(code => code === home)
    // a wire account in another currency only is a treasury matter, a card terminal is at the desk
    return taken.includes(home) || (type === "Card" && taken.length) ? [{ mode, currencies: taken }] : []
  })
}

export function hasForeignTender(modes: TenderMode[], home: string) {
  return modes.some(({ currencies }) => currencies.some(code => code !== home))
}

/** `amount` left out means the whole balance, in whichever currency is chosen. */
export function useTenderCurrency(property: string, loc: Vocabulary & { currency: string }, chosen: {
  mode: string; currency?: string; amount?: string
}, { balance = 0, homeOnly = false, folio, reservation, refusal }: {
  balance?: number; homeOnly?: boolean; folio?: string; reservation?: string; refusal?: string | null
} = {}) {
  const home = loc.currency
  const listed = currencyModes(loc, home)
  const modes = homeOnly ? listed.filter(({ currencies }) => currencies.includes(home))
    .map(({ mode }) => ({ mode, currencies: [home] })) : listed
  const { today: rates, decimals: rateDecimals } = useTenderRates(property, hasForeignTender(modes, home))
  const settle = (mode: string, currency = "") => {
    const listed = modes.find(item => item.mode === mode)?.currencies.includes(currency)
    const tender = resolveTender(modes, home, { mode, currency: listed ? currency : "" })
    const only = modes.find(item => item.mode === tender.mode)?.currencies
    return tender.currency ? tender : { ...tender, currency: only?.length === 1 ? only[0] : "" }
  }
  const tender = settle(chosen.mode, chosen.currency)
  const foreign = !!tender.currency && tender.currency !== home
  const payable = tenderReady(tender, home, rates)
  const decimals = { ...loc.currency_decimals, ...rateDecimals }
  const fullAmount = (currency: string) => currency !== home ? tenderAmount(balance, currency, home, rates, decimals, true)
    : balance > 0 ? String(balance) : ""
  const amount = chosen.amount ?? fullAmount(tender.currency || home)
  const result = useSettlementQuote(property, foreign && payable ? tender.currency : "", Number(amount), { folio, reservation, refusal })
  return {
    ...tender, home, modes, foreign, rates, result, decimals, amount, fullAmount,
    currencies: modes.find(item => item.mode === tender.mode)?.currencies ?? [],
    note: homeOnly ? "" : cardAccountNote(t, tenderModes(loc, home), tender.mode, home),
    step: moneyStep(tender.currency || home, decimals[tender.currency || home]),
    ready: payable && Number(amount) > 0 && (!foreign || !!result?.quote),
    args: { mode: tender.mode, ...(foreign && { currency: tender.currency, quote_id: result?.quote?.quote_id }) },
    /** The new choice. A typed amount is dropped with its currency. */
    choose(mode: string, currency?: string) {
      const next = settle(mode, currency)
      return next.currency === tender.currency ? next : { ...next, amount: undefined }
    },
  }
}

export default function TenderCurrency({ home, currencies, currency, rates, note, onChange, className }: {
  home: string; currencies: string[]; currency: string; rates: Readonly<Record<string, number>>
  note?: string; onChange: (currency: string) => void; className?: string
}) {
  const { t } = useT()
  if (!currencies.some(code => code !== home)) return note ? <p className="text-xs text-muted-ink">{note}</p> : null
  const unpriced = currencies.filter(code => code !== home && !(rates[code] > 0))
  return <>
    <select aria-label={t("Tender currency")} className={className} value={currency} onChange={e => onChange(e.target.value)}>
      {!currency && <option value="">{t("Select…")}</option>}
      {currencies.map(code => <option key={code} value={code} disabled={unpriced.includes(code)}>{code}</option>)}
    </select>
    {unpriced.map(code => <p key={code} className="text-xs text-muted-ink">
      {t("No published rate for {currency} on the business date.", { currency: code })}
    </p>)}
  </>
}
