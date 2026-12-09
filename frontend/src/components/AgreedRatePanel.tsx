/*  Stay rate & daily details for one stay (OPERA Stay Details / Daily
    Details), two ways:

    Discount - a % OR an amount off each night still to come, or nights of
    their own with "Apply to future nights", with a Rate Change or Adjust
    reason. kamra.api.discount_preview shows each night's base, discount and
    net and the new total; kamra.api.set_reservation_discount saves it. The
    base rate, an agreed rate and a contract's snapshot stay as booked.

    Fixed rate - agree a different nightly rate (OPERA rate override /
    negotiated rate): kamra.api.rate_override_preview shows each night's old
    rate, new rate and difference plus the new total; kamra.api.set_agreed_rate
    saves it with a Rate Change reason code.

    An agreed rate is OPERA's Fixed Rate: it replaces the stay's discount,
    so the rate entered is what the guest pays, and its cut is measured from
    each night's rate-code amount. Either way the front desk works within
    the property's limit and above the rate floor; past them, or for a
    reason code that needs a supervisor, a Hotel Admin or Finance user signs
    it off with their PIN. The rate card is never touched. */

import { useEffect, useState } from "react"
import { call } from "../lib/api"
import {
  agreedRateNeedsSupervisor,
  agreedRateReady,
  agreedRateReasonCodes,
  agreedRateRows,
  discountReasonCodes,
  type ReasonCategories,
  type AgreedRatePreview,
} from "../lib/agreedRate"
import { cur, fmtMoney, moneyDigits, moneyEps, moneyStep, roundMoney } from "../lib/money"
import {
  discountArgs,
  discountNote,
  discountReady,
  emptyDiscount,
  supervisorArgs,
  type DiscountGovernance,
  type DiscountReason,
  type DiscountState,
  type DiscountType,
} from "../lib/reservationDiscount"
import { serverError } from "../lib/resource"
import { formatDate } from "../lib/utils"
import { useT } from "../lib/i18n"
import DiscountPanel from "./DiscountPanel"
import SupervisorSignOff from "./SupervisorSignOff"
import { Button } from "./ui/button"

const inputCls =
  "rounded-lg border border-control bg-surface px-3 py-1.5 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus"


/** kamra.api.discount_preview: the rules plus what saving would do. */
interface DiscountPlan extends DiscountGovernance {
  current_amount: number
  new_amount: number
  difference: number
  needs_confirmation: boolean
  discount_currency?: string | null
  rate_currency?: string
  nights: {
    date: string; base_rate: number; discount_amount: number; rate: number; charged: boolean
    /** base and net on the basis the desk enters a discount (gross where rates include tax) */
    entry_base_rate?: number; entry_rate?: number
    contract_currency?: string; contract_base_rate?: number; contract_discount_amount?: number; contract_rate?: number
  }[]
}

export default function AgreedRatePanel({ reservation, nightRates, current, fxResidual, canOverrideFixed = false,
  reasonCategories, rateCurrency, homeCurrency, fxRate, onSaved }: {
  reservation: string
  /** the nightly rates the folio bills now (reservation_detail.night_rates) */
  nightRates: {
    date: string; rate: number; base_rate?: number; discount_type?: DiscountType | null; discount_value?: number
    discount_currency?: string | null
    /** the night's own reason (blank: the stay's) */
    discount_reason?: string | null
    /** the night's base on the basis the desk enters a discount */
    entry_base_rate?: number
    contract_currency?: string; contract_base_rate?: number; contract_discount_amount?: number; contract_rate?: number
    /** already on the folio: its discount is a folio allowance, never re-sent */
    charged?: boolean
  }[]
  /** the stay's discount now (reservation_detail.discount); fixed_rate: it
   * holds a manager's fixed-rate override */
  current?: {
    discount_type: DiscountType | null; discount_value: number; discount_currency?: string | null
    discount_reason: string | null; fixed_rate?: number
  } | null
  /** a Revenue Manager / Hotel Admin: may override a plan that takes no
   * discount with a fixed rate (kamra.api._can_set_rate) */
  canOverrideFixed?: boolean
  fxResidual?: boolean
  /** the reason-code categories the discount and the agreed rate take (the
   * property's settings, reservation_detail.reason_categories) */
  reasonCategories?: ReasonCategories | null
  rateCurrency?: string | null
  homeCurrency?: string
  fxRate?: number | null
  onSaved: () => void
}) {
  const { t } = useT()
  const homeCur = (homeCurrency || "").trim().toUpperCase()
  const money = (n: number, currency = homeCur) => fmtMoney(n || 0, currency)
  const signed = (n: number, currency?: string) => `${n > 0 ? "+" : n < 0 ? "−" : ""}${money(Math.abs(n), currency)}`
  const rateCur = (rateCurrency || "").trim().toUpperCase()
  const isForeign = Boolean(rateCur && homeCur && rateCur !== homeCur)
  const [open, setOpen] = useState(false)
  const [mode, setMode] = useState<"discount" | "fixed">("discount")
  const [overrideCurrency, setOverrideCurrency] = useState<string>(() => (isForeign ? rateCur : homeCur))
  const activeOverrideCurrency = overrideCurrency || (isForeign ? rateCur : homeCur)
  const rateStep = moneyStep(moneyDigits(activeOverrideCurrency || undefined))
  const [chargedChoice, setChargedChoice] = useState("")
  const [rate, setRate] = useState("")
  const [preview, setPreview] = useState<AgreedRatePreview | null>(null)
  const currencyChoices = (preview?.price_currencies ?? preview?.allowed_currencies ?? [rateCur, homeCur])
    .filter(c => typeof c === "string" || !c.status || c.status === "Available").map(c => typeof c === "string" ? c : c.currency)
  const codesForRate = [...new Set(currencyChoices.filter(Boolean))]
  const [reasonCode, setReasonCode] = useState("")
  const [reason, setReason] = useState("")
  const [supervisor, setSupervisor] = useState("")
  const [pin, setPin] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    setPreview(null)
    if (!open || mode !== "fixed" || !(Number(rate) > 0)) return
    let live = true
    const id = setTimeout(() => {
      call<AgreedRatePreview>("kamra.api.rate_override_preview", {
        reservation,
        agreed_rate: Number(rate),
        ...(chargedChoice ? { charged_nights: chargedChoice } : {}),
        ...(isForeign || activeOverrideCurrency !== homeCur ? { override_currency: activeOverrideCurrency } : {}),
      })
        .then((p) => {
          if (!live) return
          setPreview(p)
          setError(null)
          setSupervisor(selected => p.supervisors.some(s => s.user === selected) ? selected
            : p.supervisors.length === 1 ? p.supervisors[0].user : "")
        })
        .catch((e) => live && setError(serverError(e)))
    }, 350)
    return () => {
      live = false
      clearTimeout(id)
    }
  }, [open, mode, rate, activeOverrideCurrency, isForeign, reservation, chargedChoice])

  // --- Discount: the stay's, or Daily Details nights of their own. A night
  // already on the folio keeps its discount there and is never sent again.
  const openNights = nightRates.filter((n) => !n.charged)
  const initial = (): DiscountState => ({
    ...emptyDiscount(),
    type: current?.discount_type ?? "Percent",
    value: current?.discount_type ? String(current.discount_value) : "",
    currency: current?.discount_currency
      || (current?.discount_type === "Amount" ? (homeCur || undefined) : (isForeign ? rateCur : undefined)),
    reason: current?.discount_reason ?? "",
    nights: Object.fromEntries(openNights.filter((n) => n.discount_type)
      .map((n) => [n.date, {
        type: n.discount_type as DiscountType,
        value: String(n.discount_value ?? 0),
        ...(n.discount_currency ? { currency: n.discount_currency } : {}),
        ...(n.discount_reason ? { reason: n.discount_reason } : {}),
      }])),
  })
  const [discount, setDiscount] = useState<DiscountState>(initial)
  // a stay that holds a manager's fixed-rate override reopens with it on
  const seededOverride = () => Boolean(current?.fixed_rate && canOverrideFixed)
  const [fixedOverride, setFixedOverride] = useState(seededOverride)
  const [allCodes, setAllCodes] = useState<DiscountReason[]>([])
  // each one's reasons: the codes of the categories the property set
  const discountCodes = discountReasonCodes(allCodes, reasonCategories?.discount)
  const postsToday = preview?.charged_nights?.nights.some(night => night.action === "adjust_today")
  const codes = agreedRateReasonCodes(allCodes, reasonCategories?.agreed_rate)
    .filter(code => !postsToday || code.category === "Rate Change")
  const [plan, setPlan] = useState<DiscountPlan | null>(null)
  const stayNights = openNights.map((n) => n.date)
  const args = discountArgs(discount, stayNights, isForeign ? rateCur : (homeCur || undefined))
  const hadDiscount = !!current?.discount_type || openNights.some((n) => n.discount_type)
  // clearing a discount the stay has is a change too
  const asks = !!(args.discount_type || args.night_discounts?.length) || hadDiscount
  const argsKey = JSON.stringify([args, fixedOverride])

  // one request for every reason the panel offers, each code listed once
  useEffect(() => {
    if (!open) return
    call<DiscountReason[]>("kamra.ledger.list_reason_codes", {})
      .then((all) => setAllCodes(all ?? []))
      .catch((e) => setError(serverError(e)))
  }, [open])

  useEffect(() => {
    setPlan(null)
    if (!open || mode !== "discount" || !asks) return
    let live = true
    const id = setTimeout(() => {
      call<DiscountPlan>("kamra.api.discount_preview", {
        reservation,
        discount_type: args.discount_type,
        discount_value: args.discount_value,
        ...(args.discount_currency ? { discount_currency: args.discount_currency } : {}),
        reason_code: args.discount_reason,
        night_discounts: args.night_discounts,
        fixed_rate: fixedOverride ? 1 : 0,
      })
        .then((p) => {
          if (!live) return
          setPlan(p)
          setError(null)
          if (p.supervisors.length === 1) setSupervisor(p.supervisors[0].user)
        })
        .catch((e) => live && setError(serverError(e)))
    }, 350)
    return () => {
      live = false
      clearTimeout(id)
    }
    // argsKey stands for args and the override
  }, [open, mode, argsKey, reservation])

  // a cleared discount is ready too (it puts the stay back on its rate); a
  // plan that takes no discount needs a manager's fixed-rate override
  const discountOk = !!plan && discountReady({ args, governance: plan, supervisor, pin, fixedOverride })

  async function saveDiscount() {
    if (!plan || !discountOk) return
    setBusy(true)
    setError(null)
    try {
      await call("kamra.api.set_reservation_discount", {
        reservation,
        discount_type: args.discount_type,
        discount_value: args.discount_value,
        ...(args.discount_currency ? { discount_currency: args.discount_currency } : {}),
        reason_code: args.discount_reason,
        night_discounts: args.night_discounts,
        fixed_rate: fixedOverride ? 1 : 0,
        ...supervisorArgs(plan, supervisor, pin),
        ...discountNote(discount, args),
        // the desk has seen the new price in the preview
        confirm_price: 1,
      })
      close()
      onSaved()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  function close() {
    setOpen(false)
    setMode("discount")
    setDiscount(initial())
    setFixedOverride(false)
    setPlan(null)
    setRate("")
    setChargedChoice("")
    setOverrideCurrency(isForeign ? rateCur : homeCur)
    setPreview(null)
    setReasonCode("")
    setReason("")
    setSupervisor("")
    setPin("")
    setError(null)
  }

  const selectedCode = codes.find(c => c.name === reasonCode)
  const codeNeedsSupervisor = !!selectedCode?.requires_supervisor
  const askSupervisor = !!preview && agreedRateNeedsSupervisor(preview, codeNeedsSupervisor)
  const ready = agreedRateReady({ preview, reasonCode: selectedCode?.name ?? "", codeNeedsSupervisor, supervisor, pin })
  const rows = preview ? agreedRateRows(nightRates, preview) : []

  async function save() {
    if (!preview || !ready) return
    setBusy(true)
    setError(null)
    try {
      await call("kamra.api.set_agreed_rate", {
        reservation,
        agreed_rate: Number(rate),
        ...(chargedChoice ? { charged_nights: chargedChoice } : {}),
        ...(isForeign || activeOverrideCurrency !== homeCur ? { override_currency: activeOverrideCurrency } : {}),
        reason_code: reasonCode,
        reason: reason.trim(),
        expected_modified: preview.expected_modified,
        confirm_price: preview.needs_confirmation ? 1 : 0,
        supervisor: askSupervisor ? supervisor : undefined,
        pin: askSupervisor ? pin.trim() : undefined,
      })
      close()
      onSaved()
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  // every time it opens, it starts from the stay as it is now (a save
  // elsewhere, or this panel's own, re-renders it with fresh props)
  function openPanel() {
    setDiscount(initial())
    setFixedOverride(seededOverride())
    setOverrideCurrency(isForeign ? rateCur : homeCur)
    setPlan(null)
    setOpen(true)
  }

  if (!open)
    return (
      <Button variant="outline" className="mt-3" onClick={openPanel}>
        {t("Stay rate & daily details")}
      </Button>
    )

  const tab = (key: "discount" | "fixed", label: string) => (
    <button type="button" role="tab" aria-selected={mode === key} onClick={() => { setMode(key); setError(null) }}
      className={`px-3 py-1 text-sm font-medium ${mode === key ? "rounded-md bg-surface text-ink shadow-sm" : "text-muted-ink"}`}>
      {label}
    </button>
  )
  const planNights = new Map((plan?.nights ?? []).map((n) => [n.date, n]))

  return (
    <div className="mt-3 min-w-0 space-y-2 rounded-lg border border-accent-control/30 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs font-medium uppercase tracking-wider text-muted-ink">
          {t("Stay rate & daily details")}
          <span className="ms-1.5 normal-case tracking-normal">{t("- this stay only; the rate card stays as it is")}</span>
        </div>
        <div role="tablist" className="inline-flex rounded-lg bg-subtle p-0.5">
          {tab("discount", t("Discount"))}
          {tab("fixed", t("Fixed rate"))}
        </div>
      </div>

      {mode === "discount" && (<>
        <DiscountPanel value={discount} onChange={setDiscount} reasons={discountCodes}
          eligible={!plan || plan.eligible || fixedOverride} governance={plan}
          rateCurrency={isForeign ? rateCur : undefined}
          homeCurrency={homeCur || undefined}
          fxRate={fxRate}
          nights={nightRates.map((n) => {
            const p = planNights.get(n.date)
            return {
              date: n.date,
              base_rate: p?.entry_base_rate ?? p?.base_rate ?? n.entry_base_rate ?? n.base_rate ?? n.rate,
              contract_base_rate: p?.contract_base_rate ?? n.contract_base_rate,
              contract_currency: p?.contract_currency ?? n.contract_currency,
              charged: !!(n.charged || p?.charged),
            }
          })}
          supervisor={supervisor} pin={pin} onSupervisor={setSupervisor} onPin={setPin} money={money}>
          {plan && !plan.eligible && plan.can_set_rate && (
            <label className="flex items-center gap-2 text-xs text-secondary-ink">
              <input type="checkbox" checked={fixedOverride} onChange={(e) => setFixedOverride(e.target.checked)} />
              {t("Fixed rate override")}
            </label>
          )}
        </DiscountPanel>
        {plan && (() => {
          const totalBase = plan.nights.reduce((s, n) => s + (n.entry_base_rate ?? n.base_rate), 0)
          const totalDiscount = plan.nights.reduce((s, n) => s + (n.discount_amount || 0), 0)
          const totalNet = plan.nights.reduce((s, n) => s + (n.entry_rate ?? n.rate), 0)
          const hasForeignPlan = isForeign && plan.nights.some((n) => n.contract_currency && n.contract_base_rate !== undefined)
          const cTotalBase = hasForeignPlan ? plan.nights.reduce((s, n) => s + (n.contract_base_rate ?? 0), 0) : 0
          const cTotalDisc = hasForeignPlan ? plan.nights.reduce((s, n) => s + (n.contract_discount_amount ?? 0), 0) : 0
          const cTotalNet = hasForeignPlan ? plan.nights.reduce((s, n) => s + (n.contract_rate ?? 0), 0) : 0
          return (
            <div className="space-y-1.5">
              <div className="w-full min-w-0 max-w-full overflow-x-auto">
                <table className="w-full table-fixed break-words text-xs tabular-nums">
                  <thead>
                    <tr className="text-muted-ink">
                      <th className="pe-2 text-start font-normal">{t("Night")}</th>
                      <th className="px-1.5 text-end font-normal">{t("Base")}</th>
                      <th className="px-1.5 text-end font-normal">{t("Discount")}</th>
                      <th className="ps-1.5 text-end font-normal">{t("Net")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {plan.nights.map((n) => (
                      <tr key={n.date} className={n.charged ? "text-muted-ink" : ""}>
                        <td className="pe-2">{n.date}</td>
                        <td className="px-1.5 text-end">
                          {hasForeignPlan && n.contract_currency && n.contract_base_rate !== undefined ? (
                            <>
                              <div>{money(n.contract_base_rate, n.contract_currency)}</div>
                              <div className="text-[11px] text-muted-ink">{money(n.entry_base_rate ?? n.base_rate)}</div>
                            </>
                          ) : money(n.entry_base_rate ?? n.base_rate)}
                        </td>
                        <td className="px-1.5 text-end text-success-ink">
                          {hasForeignPlan && n.contract_currency && (n.contract_discount_amount ?? 0) > 0 ? (
                            <>
                              <div>{signed(-(n.contract_discount_amount ?? 0), n.contract_currency)}</div>
                              <div className="text-[11px] text-muted-ink">{signed(-n.discount_amount)}</div>
                            </>
                          ) : (n.discount_amount ? signed(-n.discount_amount) : "-")}
                        </td>
                        <td className="ps-1.5 text-end">
                          {hasForeignPlan && n.contract_currency && n.contract_rate !== undefined ? (
                            <>
                              <div>{money(n.contract_rate, n.contract_currency)}</div>
                              <div className="text-[11px] text-muted-ink">{money(n.entry_rate ?? n.rate)}</div>
                            </>
                          ) : money(n.entry_rate ?? n.rate)}
                        </td>
                      </tr>
                    ))}
                    <tr className="border-t border-line font-medium">
                      <td className="pe-2">{t("Total")}</td>
                      <td className="px-1.5 text-end">
                        {hasForeignPlan ? (
                          <>
                            <div>{money(cTotalBase, rateCur)}</div>
                            <div className="text-[11px] font-normal text-muted-ink">{money(totalBase)}</div>
                          </>
                        ) : money(totalBase)}
                      </td>
                      <td className="px-1.5 text-end text-success-ink">
                        {hasForeignPlan && cTotalDisc > 0 ? (
                          <>
                            <div>{signed(-cTotalDisc, rateCur)}</div>
                            <div className="text-[11px] font-normal text-muted-ink">{signed(-totalDiscount)}</div>
                          </>
                        ) : (totalDiscount ? signed(-totalDiscount) : "-")}
                      </td>
                      <td className="ps-1.5 text-end">
                        {hasForeignPlan ? (
                          <>
                            <div>{money(cTotalNet, rateCur)}</div>
                            <div className="text-[11px] font-normal text-muted-ink">{money(totalNet)}</div>
                          </>
                        ) : money(totalNet)}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              {Math.abs(plan.difference) >= moneyEps(homeCur) && (
                <p className="flex flex-wrap items-baseline justify-between gap-2 text-xs tabular-nums text-secondary-ink">
                  <span>{t("Change from current booking")}</span>
                  <span className="font-medium text-ink">
                    {money(plan.current_amount)} → {money(plan.new_amount)} ({signed(plan.difference)})
                  </span>
                </p>
              )}
            </div>
          )
        })()}
        {error && <p className="text-xs text-danger-text">{t(error)}</p>}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" onClick={close}>{t("Cancel")}</Button>
          <Button disabled={busy || !discountOk} onClick={() => void saveDiscount()}>
            {busy ? t("Saving…") : t("Save discount")}
          </Button>
        </div>
      </>)}

      {fxResidual && <p role="note" className="rounded-lg bg-subtle p-2 text-sm">
        {t("This stay's difference comes from exchange rates. Use Clear difference at check-out instead.")}
      </p>}
      {mode === "fixed" && (<>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs font-medium uppercase tracking-wider text-muted-ink">
          {t("Agreed rate")}
        </div>
        {codesForRate.length > 1 && (
          <div role="group" aria-label={t("Agreed rate currency")} className="inline-flex rounded-lg bg-subtle p-0.5">
            {codesForRate.map((code) => (
              <button key={code} type="button" aria-pressed={activeOverrideCurrency === code}
                onClick={() => setOverrideCurrency(code)}
                className={`px-2.5 py-1 text-xs font-medium ${activeOverrideCurrency === code
                  ? "rounded-md bg-surface text-ink shadow-sm" : "text-muted-ink"}`}>
                {code}
              </button>
            ))}
          </div>
        )}
      </div>
      {hadDiscount && (
        <p className="text-xs text-muted-ink">{t("The agreed rate replaces this stay's discount.")}</p>
      )}
      <label className="block">
        <span className="text-xs text-muted-ink">{t("New rate / night")}</span>
        <div className="mt-0.5 flex items-center gap-1.5">
          {isForeign && (
            <span className="inline-flex items-center rounded-md border border-line bg-subtle px-2 py-1.5 text-xs font-semibold tabular-nums text-secondary-ink">
              {activeOverrideCurrency}
            </span>
          )}
          <input className={`${inputCls} w-full min-w-0`} type="number" min="0" step={rateStep} inputMode="decimal"
            placeholder={isForeign ? activeOverrideCurrency : homeCur || cur()} value={rate} onChange={(e) => setRate(e.target.value)} />
        </div>
      </label>
      {isForeign && activeOverrideCurrency === rateCur && Number(rate) > 0 && Number(fxRate || 0) > 0 && (
        <p className="text-xs tabular-nums text-muted-ink">
          {t("≈ {amt} / night", { amt: money(roundMoney(Number(rate) * Number(fxRate), homeCur), homeCur) })}
        </p>
      )}

      {preview && (
        <>
          <div className="w-full min-w-0 max-w-full overflow-x-auto">
            <table className="w-full table-fixed break-words text-xs tabular-nums">
              <thead>
                <tr className="text-xs text-muted-ink">
                  <th className="pe-2 text-start font-normal">{t("Night (before tax)")}</th>
                  <th className="px-2 text-end font-normal">{t("Was")}</th>
                  <th className="px-2 text-end font-normal">{t("Now")}</th>
                  <th className="ps-2 text-end font-normal">{t("Difference")}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.date}>
                    <td className="pe-2">{r.date}</td>
                    <td className="px-2 text-end">{money(r.was)}</td>
                    <td className="px-2 text-end">{money(r.now)}</td>
                    <td className={`ps-2 text-end ${r.diff < 0 ? "text-success-ink" : r.diff > 0 ? "text-warning-ink" : ""}`}>
                      {signed(r.diff)}
                    </td>
                  </tr>
                ))}
                <tr className="border-t border-line font-medium">
                  <td className="pe-2">{t("Total (including tax)")}</td>
                  <td className="px-2 text-end">{money(preview.current_amount)}</td>
                  <td className="px-2 text-end">{money(preview.new_amount)}</td>
                  <td className="ps-2 text-end">{signed(preview.difference)}</td>
                </tr>
              </tbody>
            </table>
          </div>
          {(preview.raise_limit_pct ?? 0) > 0 && <p>{t("The desk may raise the rate up to {n}%.", { n: preview.raise_limit_pct ?? 0 })}</p>}
          {preview.charged_night_policy === "Post the difference today" && (
            <label className="block text-xs">
              {t("Already-charged nights")}
              <select className={inputCls} value={chargedChoice || "post_difference"}
                onChange={e => setChargedChoice(e.target.value)}>
                <option value="keep">{t("Keep as charged")}</option>
                <option value="post_difference">{t("Post the difference today")}</option>
              </select>
            </label>
          )}
          {preview.charged_nights?.nights.filter(n => n.action === "adjust_today").map(n => {
            const fx = n.fx_rate || preview.fx_rate || 0
            const foreign = fx > 0 && activeOverrideCurrency !== homeCur
            return <p key={n.date} className="text-sm tabular-nums">
              {formatDate(n.date)} {t("Charged")} {foreign ? money(n.charged / fx, activeOverrideCurrency) : money(n.charged)}
              {" → "}{foreign ? money(n.new / fx, activeOverrideCurrency) : money(n.new)}
              {" "}{foreign && signed(n.delta / fx, activeOverrideCurrency)} ({signed(n.delta)}){" "}
              {t("before tax")}{" · "}{t("posts today {date}", { date: formatDate(preview.business_date) })}
            </p>
          })}
        </>
      )}

      <div className="flex flex-wrap items-end gap-2">
        <select className={inputCls} aria-label={t("Reason…")} value={selectedCode?.name ?? ""}
          onChange={(e) => setReasonCode(e.target.value)}>
          <option value="">{t("Reason…")}</option>
          {codes.map((c) => <option key={c.name} value={c.name}>{t(c.description)}</option>)}
        </select>
        <input className={`${inputCls} min-w-40 flex-1`} placeholder={t("Details (optional)")}
          value={reason} onChange={(e) => setReason(e.target.value)} />
      </div>

      {askSupervisor && preview && (
        <SupervisorSignOff approverLabel={preview.needs_raise_approval ? t("Approver") : undefined} supervisors={preview.supervisors} supervisor={supervisor} pin={pin}
          onSupervisor={user => { setSupervisor(user); setPin("") }} onPin={setPin}
          reason={preview.needs_credit_approval ? t("Creating guest credit requires a distinct supervisor's PIN.") : preview.needs_raise_approval ? t("Revenue Manager / Hotel Admin approval is required for this raise.") : preview.discount_governance?.comp
            ? t("A 100% discount (comp) needs a manager's sign-off.")
            : <>
                {preview.needs_supervisor && preview.reduction_pct > preview.limit_pct
                  ? t("A cut of {pct}% is over the front desk's limit of {limit}%.", {
                      pct: preview.reduction_pct, limit: preview.limit_pct,
                    }) + " " : ""}
                {preview.floor_breach?.length
                  ? t("Below the rate floor on {dates}.", { dates: preview.floor_breach.join(", ") }) + " " : ""}
                {codeNeedsSupervisor ? t("This reason needs a manager's sign-off.") : ""}
              </>} />
      )}

      {error && <p className="text-xs text-danger-text">{t(error)}</p>}

      <div className="flex justify-end gap-2">
        <Button variant="ghost" onClick={close}>{t("Cancel")}</Button>
        <Button disabled={busy || !ready} onClick={() => void save()}>
          {busy ? t("Saving…") : t("Save agreed rate")}
        </Button>
      </div>
      </>)}
    </div>
  )
}
