import { useCallback, useEffect, useRef, useState } from "react"
import { useSearchParams } from "react-router-dom"
import { call, getCurrentProperty } from "../lib/api"
import { serverError } from "../lib/resource"
import { useCashierAuth } from "../lib/cashierAuth"
import { SERVICE_ROLE } from "../lib/brand"
import { useAuth } from "../lib/auth"
import { Button } from "../components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card"
import { formatFxRate } from "../components/ContractTariff"
import { fmtAmount, moneyLocale, useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"


const FETCH_ROLES = ["Finance", "Hotel Admin", "System Manager", "Administrator"]

export default function CurrencyDesk() {
  const { lang, t } = useT()
  const { currency: home } = useLocale()
  const { roles } = useAuth()
  const canFetch = roles.some((r) => FETCH_ROLES.includes(r))
  const canExchange = canFetch || roles.some(r => r === "Front Desk" || r === SERVICE_ROLE)
  const [params] = useSearchParams()
  const requestedCurrency = params.get("currency") || undefined
  const [fetching, setFetching] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const { withPin } = useCashierAuth()
  const [rates, setRates] = useState<
    {
      currency: string
      buy_rate: number
      sell_rate: number
      service_tax_pct: number
      max_exchange?: number
      rate_date?: string
      source?: string
      set_by?: string
      market_rate?: number
    }[]
  >([])
  const [posting, setPosting] = useState<{ currency: string; rate: number | null; date: string | null; stale_days: number | null; status: string; workflow_state: string | null }[]>([])
  const [history, setHistory] = useState<Record<string, unknown>[]>([])
  const [currency, setCurrency] = useState("")
  const [fxAmount, setFxAmount] = useState("100")
  const [direction, setDirection] = useState<"Buy" | "Sell">("Buy")
  const [calc, setCalc] = useState<Record<string, number | string> | null>(null)
  const quoteRequest = useRef(0)
  const [businessDate, setBusinessDate] = useState<string>()
  const [editCurrency, setEditCurrency] = useState("")
  const [changes, setChanges] = useState<Partial<Record<"buy" | "sell" | "tax" | "limit", string>>>({})
  const [savingRate, setSavingRate] = useState(false)
  const existing = rates.find(row => row.currency === editCurrency)
  const buy = changes.buy ?? String(existing?.buy_rate ?? "")
  const sell = changes.sell ?? String(existing?.sell_rate ?? "")
  const tax = changes.tax ?? String(existing?.service_tax_pct ?? 0)
  const limit = changes.limit ?? String(existing?.max_exchange ?? "")
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const r = await call<{ business_date: string; rates: typeof rates; posting_rates?: typeof posting }>(
        "kamra.ledger.list_exchange_rates",
        { property: getCurrentProperty(), currency: requestedCurrency },
      )
      setRates(r.rates)
      setBusinessDate(r.business_date)
      setCurrency(old => r.rates.some(row => row.currency === old) ? old : r.rates[0]?.currency ?? "")
      setPosting(r.posting_rates ?? [])
      if (!canExchange) return
      const h = await call<{ transactions: Record<string, unknown>[] }>(
        "kamra.ledger.exchange_history",
        { property: getCurrentProperty() },
      )
      setHistory(h.transactions)
    } catch (e) {
      setErr(serverError(e))
    }
  }, [canExchange, requestedCurrency])

  useEffect(() => {
    void load()
  }, [load])

  const invalidateQuote = () => {
    // An earlier calculation may still be in flight when Finance saves new terms.
    quoteRequest.current += 1
    setCalc(null)
  }

  const doCalc = async () => {
    const request = ++quoteRequest.current
    try {
      const out = await call<Record<string, number | string>>(
        "kamra.ledger.currency_calculator",
        {
          property: getCurrentProperty(),
          currency,
          fx_amount: fxAmount,
          direction,
        },
      )
      if (request === quoteRequest.current) setCalc(out)
    } catch (e) {
      if (request === quoteRequest.current) setErr(serverError(e))
    }
  }

  const post = async () => {
    try {
      await withPin(async (pin) => {
        await call("kamra.ledger.post_exchange", {
          property: getCurrentProperty(),
          currency,
          fx_amount: fxAmount,
          direction,
          pin,
        })
      })
      await load()
    } catch (e) {
      setErr(serverError(e))
    }
  }

  const fetchRates = async () => {
    setFetching(true)
    setErr(null)
    setNote(null)
    try {
      const out = await call<{
        updated: string[]
        kept_manual: string[]
        not_offered: string[]
      }>("kamra.ledger.fetch_exchange_rates", { property: getCurrentProperty() })
      if (out.updated.length) invalidateQuote()
      const parts = [t("Updated: {v0}", { v0: out.updated.join(", ") || "-" })]
      if (out.kept_manual.length)
        parts.push(t("Kept typed-in rates: {v0}", { v0: out.kept_manual.join(", ") }))
      if (out.not_offered.length)
        parts.push(t("Not offered online: {v0}", { v0: out.not_offered.join(", ") }))
      setNote(parts.join(". "))
      await load()
    } catch (e) {
      setErr(serverError(e))
    } finally {
      setFetching(false)
    }
  }

  const saveRate = async () => {
    const isNewRate = !existing || existing.rate_date !== businessDate
    setSavingRate(true)
    try {
      const saved = await call<(typeof rates)[number]>("kamra.ledger.upsert_exchange_rate", {
        property: getCurrentProperty(),
        currency: editCurrency,
        ...(!isNewRate && changes.buy === undefined ? {} : { buy_rate: Number(buy) }),
        ...(!isNewRate && changes.sell === undefined ? {} : { sell_rate: Number(sell) }),
        ...(changes.tax === undefined ? {} : { service_tax_pct: Number(tax) }),
        ...(changes.limit === undefined ? {} : { max_exchange: Number(limit) }),
      })
      invalidateQuote()
      setRates(rows => [...rows.filter(row => row.currency !== saved.currency), saved])
      setChanges({})
      await load()
    } catch (e) {
      setErr(serverError(e))
    } finally {
      setSavingRate(false)
    }
  }

  return (
    <div className="w-full space-y-4">
      <div>
        <p className="text-[10px] font-semibold uppercase tracking-[0.14em] text-muted-ink">{translate("Cashier")}</p>
        <h1 className="text-2xl font-semibold">{translate("Currency Desk")} · {home}</h1>
      </div>
      {err ? <p className="text-sm text-danger-text">{translate(err)}</p> : null}
      {note ? <p className="text-sm text-success-ink">{note}</p> : null}

      {!canFetch && <p className="text-sm text-secondary-ink">{t("Rates are read-only. Contact Finance to publish an approved rate.")}</p>}
      {posting.length > 0 && <Card><CardHeader><CardTitle>{t("Governed posting FX")}</CardTitle></CardHeader>
        <CardContent><ul>{posting.map(row => <li key={row.currency} className="tabular-nums">
          {row.currency} → {home} · {row.rate == null ? (row.status === "Missing" ? t("Missing approved FX rate") : t(row.status)) : formatFxRate(row.rate, moneyLocale())}
          {row.workflow_state && <> · {t(row.workflow_state)}</>}
          {row.date && <> · {row.date} · {t("Age in days")}: {row.stale_days}</>}
        </li>)}</ul></CardContent></Card>}
      {canExchange && <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="text-base">{translate("Calculator")}</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex flex-wrap gap-2">
              <select
                className="rounded-lg border border-control px-2 py-1.5 text-sm"
                value={currency}
                onChange={(e) => setCurrency(e.target.value)}
              >
                {rates.map((r) => r.currency).map(
                  (c) => (
                    <option key={c}>{c}</option>
                  ),
                )}
              </select>
              <select
                className="rounded-lg border border-control px-2 py-1.5 text-sm"
                value={direction}
                onChange={(e) => setDirection(e.target.value as "Buy" | "Sell")}
              >
                <option value="Buy">{translate("Buy (guest sells FX)")}</option>
                <option value="Sell">{translate("Sell (guest buys FX)")}</option>
              </select>
              <input
                className="w-28 rounded-lg border border-control px-2 py-1.5 text-sm"
                value={fxAmount}
                onChange={(e) => setFxAmount(e.target.value)}
              />
            </div>
            <div className="flex gap-2">
              <Button variant="outline" disabled={!currency} onClick={() => void doCalc()}>{translate("Calculate")}</Button>
              <Button disabled={!currency} onClick={() => void post()}>{translate("Post exchange")}</Button>
            </div>
            {calc && calc.direction === direction && calc.currency === currency && calc.fx_amount === Number(fxAmount) ? (
              <p className="text-sm text-secondary-ink">
                {calc.direction === "Buy" ? t("Net Buy rate") : t("Net Sell rate")}{" "}
                {Number(calc.net_rate).toLocaleString(moneyLocale(), { maximumSignificantDigits: 15 })}
                <br />
                {t("Gross")} {fmtAmount(calc.gross_local, home)}{" "}
                {calc.direction === "Buy" ? "−" : "+"} {t("Commission")} {fmtAmount(calc.commission_amount, home)}{" "}
                = <span className="font-semibold tabular-nums">{fmtAmount(calc.total, home)} {home}</span>
              </p>
            ) : null}
          </CardContent>
        </Card>

        {canFetch && <Card>
          <CardHeader>
            <CardTitle className="text-base">{t("Set rate")} · {home}</CardTitle>
          </CardHeader>
          <CardContent>
            <fieldset disabled={savingRate} className="flex flex-wrap gap-2">
              <input
                className="w-20 rounded-lg border px-2 py-1.5 text-sm"
                value={editCurrency}
                onChange={(e) => {
                  setEditCurrency(e.target.value.trim().toUpperCase())
                  setChanges({})
                }}
                placeholder={translate("CCY")}
              />
              <input
                className="w-24 rounded-lg border px-2 py-1.5 text-sm"
                value={buy}
                onChange={(e) => setChanges((r) => ({ ...r, buy: e.target.value }))}
                placeholder={translate("Buy")}
              />
              <input
                className="w-24 rounded-lg border px-2 py-1.5 text-sm"
                value={sell}
                onChange={(e) =>
                  setChanges((r) => ({ ...r, sell: e.target.value }))
                }
                placeholder={translate("Sell")}
              />
              <label className="text-sm">
                {t("Commission %")}
                <input type="number" min="0" step="any" value={tax}
                  className="block w-24 rounded-lg border px-2 py-1.5"
                  onChange={e => setChanges(r => ({ ...r, tax: e.target.value }))} />
              </label>
              <label className="text-sm">
                {t("Transaction limit")}
                <input type="number" min="0" step="any" value={limit}
                  className="block w-28 rounded-lg border px-2 py-1.5"
                  onChange={e => setChanges(r => ({ ...r, limit: e.target.value }))} />
              </label>
              <Button variant="outline" onClick={() => void saveRate()}>{translate("Save")}</Button>
              <Button variant="outline" disabled={fetching} onClick={() => void fetchRates()}>
                  {fetching ? t("Fetching...") : t("Fetch today's rates")}
              </Button>
              <p className="w-full text-xs text-muted-ink">
                {t("Rates are hotel currency per 1 unit of the foreign currency, for today's business date. Buy and sell rates apply to currency exchange. Bill payments use the published settlement rate.")}
              </p>
            </fieldset>
          </CardContent>
        </Card>}
      </div>}

      <div className="overflow-x-auto rounded-xl border bg-surface">
        <table className="w-full text-left text-sm">
          <thead className="border-b text-xs uppercase text-muted-ink">
            <tr>
              <th className="px-3 py-2">{translate("Currency")}</th>
              <th className="px-3 py-2">{translate("Buy")}</th>
              <th className="px-3 py-2">{translate("Sell")}</th>
              <th className="px-3 py-2">{t("Commission %")}</th>
              <th className="px-3 py-2">{t("Set on")}</th>
              <th className="px-3 py-2">{t("Source")}</th>
            </tr>
          </thead>
          <tbody>
            {rates.map((r) => (
              <tr key={r.currency} className="border-t">
                <td className="px-3 py-2 font-medium">{r.currency}</td>
                <td className="px-3 py-2 tabular-nums">{formatFxRate(r.buy_rate, moneyLocale())}</td>
                <td className="px-3 py-2 tabular-nums">{formatFxRate(r.sell_rate, moneyLocale())}</td>
                <td className="px-3 py-2">{r.service_tax_pct}</td>
                <td className="px-3 py-2 tabular-nums">{r.rate_date}</td>
                <td className="px-3 py-2 text-xs text-muted-ink">
                  {r.source === "Online"
                    ? t("Online, market {v0}", { v0: formatFxRate(Number(r.market_rate), moneyLocale()) })
                    : t("Manual")}
                  {r.set_by ? ` · ${r.set_by}` : ""}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {rates.some((r) => r.source === "Online") ? (
          <p className="border-t px-3 py-2 text-xs text-muted-ink">
            <a href="https://www.exchangerate-api.com" target="_blank" rel="noreferrer">
              Rates By Exchange Rate API
            </a>
          </p>
        ) : null}
      </div>

      {canExchange && <div>
        <h2 className="mb-2 text-sm font-semibold">{translate("Today's exchanges")}</h2>
        <div className="overflow-x-auto rounded-xl border bg-surface">
          <table className="w-full text-left text-sm">
            <thead className="border-b text-xs uppercase text-muted-ink">
              <tr>
                <th className="px-3 py-2">{translate("Dir")}</th>
                <th className="px-3 py-2">{translate("FX")}</th>
                <th className="px-3 py-2">{(lang !== "en") ? t("Exchange rate") : translate("Rate")}</th>
                <th className="px-3 py-2">{translate("Local")}</th>
              </tr>
            </thead>
            <tbody>
              {history.map((h) => (
                <tr key={String(h.name)} className="border-t">
                  <td className="px-3 py-2">{String(h.direction)}</td>
                  <td className="px-3 py-2">
                    {String(h.fx_amount)} {String(h.currency)}
                  </td>
                  <td className="px-3 py-2">{formatFxRate(Number(h.exchange_rate), moneyLocale())}</td>
                  <td className="px-3 py-2 tabular-nums">
                    {h.net_local == null ? "—" : fmtAmount(h.net_local, home)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>}
    </div>
  )
}
