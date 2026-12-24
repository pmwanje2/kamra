import { SettlementPreview, useSettlementQuote } from "./SettlementPreview"
import SplitReason, { useSplitReason } from "./SplitReason"
import TenderPicker, { TenderInput, resolveTender, takesExact, tenderAmount, tenderModes, tenderReady, useTenderRates } from "./TenderPicker"
/*  Take a deposit on a booking before arrival (#114): record it as paid at
    the desk, or send the guest a payment link. Either way it lands on the
    guest folio as an Advance, so the balance at check-in is right. Used in
    the reservation drawer and on the booking-confirmed screen. */

import { receiptPath } from "../lib/routing"
import { useEffect, useState } from "react"
import { Check, Copy, Link2, MessageCircle } from "lucide-react"
import { getCurrentProperty, call, newIdempotencyKey, uploadTo } from "../lib/api"
import { serverError } from "../lib/resource"
import { useCashierAuth } from "../lib/cashierAuth"
import { fmtMoney, moneyDigits, useLocale } from "../lib/money"
import { useT, t as translate } from "../lib/i18n"
import { Button } from "./ui/button"


export interface DepositState {
  home_decimals?: number
  pct: number
  expected: number
  paid: number
  due: number
  link_url: string | null
  link_amount: number | null
  can_take: boolean
}

const inputCls =
  "w-full rounded-lg border border-control bg-surface px-3 py-2 text-sm " +
  "focus:outline-2 focus:outline-offset-1 focus:outline-focus"

function fractionalPlaces(amount: number) {
  const [mantissa, exponent = "0"] = String(amount).split("e")
  return Math.max(0, (mantissa.split(".")[1]?.length ?? 0) - Number(exponent))
}

export type ReceiptRow = { folio: string; payment: string }
export type ReceiptLink = { folio: string; href: string; blocked: boolean }

export function reserveReceiptTab(preference?: string) {
  const tab = preference === "always" ? window.open("about:blank", "_blank") : null
  if (tab) tab.opener = null
  return tab
}

export function PostedReceiptLinks({ rows = [], recent = [] }: { rows?: ReceiptRow[]; recent?: ReceiptLink[] }) {
  const { t } = useT()
  const links = new Map<string, string>()
  for (const row of rows) links.set(receiptPath(row.folio, row.payment), row.payment)
  for (const link of recent) if (!links.has(link.href)) links.set(link.href, link.folio)
  return <>{recent.some(link => link.blocked) && <p role="status" className="text-sm text-warning-ink">
    {t("Your browser blocked a receipt window. Use Print receipt below.")}
  </p>}{[...links].map(([href, label]) => <a key={href} className="me-2 text-accent-ink underline" href={href}>
    {t("Print receipt")}{links.size > 1 && " · " + label}
  </a>)}</>
}

export function usePostedReceipt(property: string | null, scope = property) {
  const [setting, setSetting] = useState<{property: string; value: string} | null>(null)
  useEffect(() => {
    let active = true
    if (!property) return
    const request = call<string>("kamra.receipts.receipt_print_preference", { property })
      .then(value => value || "ask", () => "ask")
    request.then(value => { if (active) setSetting({property, value}) })
    return () => { active = false }
  }, [property])
  const preference = property ? (setting?.property === property ? setting.value : undefined) : "ask"
  const [last, setLast] = useState<{scope: typeof scope; link: ReceiptLink} | null>(null)
  function show(folio: string, payment: string | null, setting: string, tab: Window | null) {
    if (!payment || setting !== "always") tab?.close()
    if (!payment || setting === "never") return
    const href = receiptPath(folio, payment)
    if (setting === "always" && tab) {
      tab.location.replace(href)
      return
    }
    const link = {folio, href, blocked: setting === "always"}
    setLast({scope, link})
    return link
  }
  async function posted(folio: string, key: string, pending: Window | null) {
    setLast(null)
    const result = await call<{payment: string | null; preference: string}>("kamra.receipts.posted_receipt_action",
      { folio, idempotency_key: key }).catch(() => null)
    if (!result) {
      pending?.close()
      return
    }
    return show(folio, result.payment, result.preference, pending)
  }
  return { receipt: last?.scope === scope ? last?.link : null, prepare: () => reserveReceiptTab(preference),
    posted, show, preference, clear: () => setLast(null) }
}

export function PriorSystemAdvance({ folio, property, reservation, onPosted }: {
  folio: string; property: string; reservation: string; onPosted: () => void
}) {
  const { t } = useT()
  const [open, setOpen] = useState(false)
  const [amount, setAmount] = useState("")
  const [evidence, setEvidence] = useState("")
  const [preview, setPreview] = useState<{csv: string; amount: number; currency: string} | null>(null)
  const [message, setMessage] = useState("")
  const [busy, setBusy] = useState(false)
  const decimal = amount.trim()
  const validAmount = /^[0-9]+(?:\.[0-9]+)?$/.test(decimal) && /[1-9]/.test(decimal)
  const csv = "Type,Reservation,Amount,Mode,Evidence\n" +
    ["Deposit", reservation, decimal, "Prior-system advance", evidence.trim()]
      .map(value => '"' + value.replaceAll('"', '""') + '"').join(",")

  async function submit() {
    if (!validAmount || !evidence || busy) return
    setBusy(true)
    setMessage("")
    const args = { property, csv_text: csv }
    try {
      if (preview?.csv === csv) {
        const result = await call<{ errors: { error: string }[]; already_posted: number }>("kamra.golive.run_opening", args)
        if (result.errors.length) setMessage(result.errors[0].error)
        else {
          setMessage(result.already_posted ? t("Already posted") : t("Posted"))
          setOpen(false)
          setAmount("")
          setEvidence("")
          onPosted()
        }
        setPreview(null)
      } else {
        const result = await call<{ ok: number; currency: string; sample: {amount: number}[]; issues: { error: string }[]; categories?: { already_posted: number }[] }>(
          "kamra.golive.preview_opening", args)
        if (result.categories?.some(category => category.already_posted)) setMessage(t("Already posted"))
        else if (result.ok === 1 && !result.issues.length && result.sample[0]?.amount > 0) {
          setPreview({csv, amount: result.sample[0].amount, currency: result.currency})
        }
        else setMessage(result.issues[0]?.error || t("Nothing to show."))
      }
    } catch (error) { setMessage(serverError(error)) }
    finally { setBusy(false) }
  }
  async function attach(file?: File) {
    setEvidence("")
    setPreview(null)
    setMessage("")
    if (!file) return
    setBusy(true)
    try {
      const result = await uploadTo("upload_file", file, { is_private: "1", doctype: "Folio", docname: folio })
      setEvidence(result.file_url)
    } catch (error) { setMessage(serverError(error)) }
    finally { setBusy(false) }
  }

  return <div className="w-full space-y-2 border-t border-line-subtle pt-3">
    <Button type="button" variant="outline" aria-expanded={open} disabled={busy}
      onClick={() => { setOpen(!open); setEvidence(""); setPreview(null); setMessage("") }}>{t("Prior-system advance")}</Button>
    {open && <div className="flex flex-wrap items-end gap-2">
      <label>{t("Advance amount")}<input className={inputCls} type="text" inputMode="decimal" aria-invalid={!!amount && !validAmount}
        aria-label={t("Advance amount")} value={amount} disabled={busy}
        onChange={event => { setAmount(event.target.value); setPreview(null) }} /></label>
      <label>{t("File")}<input className={inputCls} type="file" required disabled={busy}
        onChange={event => void attach(event.target.files?.[0])} /></label>
      {preview?.csv === csv && <output dir="ltr">
        {fmtMoney(preview.amount, {currency: preview.currency, currency_symbol: preview.currency + " "})}
      </output>}
      <Button type="button" disabled={busy || !validAmount || !evidence}
        onClick={submit}>{preview?.csv === csv ? t("Post advance") : t("Preview")}</Button>
    </div>}
    {message && <p role="status">{message}</p>}
  </div>
}

export default function DepositPanel(props: {
  reservation: string
  property?: string
  deposit: DepositState
  guestPhone?: string | null
  onChanged: (d: DepositState) => void
}) {
  const { t } = useT()
  const loc = useLocale(props.property)
  const { ensureUnlocked } = useCashierAuth(props.property)
  const { deposit } = props
  const [mode, setMode] = useState<"record" | "link" | null>(null)
  const [amount, setAmount] = useState(String(deposit.due || ""))
  const [requested, setRequested] = useState({ mode: "", currency: "" })
  const property = props.property ?? getCurrentProperty()
  const { receipt, prepare, posted, clear, preference } = usePostedReceipt(property)
  const { today: settlementRates, rates: rateDetails, decimals: fxDecimals } = useTenderRates(property, mode === "record")
  const modes = tenderModes(loc, loc.currency)
  const tender = resolveTender(modes, loc.currency, requested)
  const decimals = { ...loc.currency_decimals, ...fxDecimals }
  const payCurrency = tender.currency
  const foreign = mode === "record" && !!payCurrency && payCurrency !== loc.currency
  const paymentReady = tenderReady(tender, loc.currency, settlementRates)
  const [error, setError] = useState<string | null>(null)
  const fx = useSettlementQuote(property, foreign && paymentReady ? payCurrency : "", Number(amount),
    { reservation: props.reservation, refusal: error })
  const settlementDecimals = fx?.quote?.home_decimals ?? deposit.home_decimals
  const homeDecimals = Math.max(
    moneyDigits(loc.currency, settlementDecimals ?? loc.decimals ?? decimals[loc.currency]),
    ...[deposit.expected, deposit.paid, deposit.due, deposit.link_amount ?? 0].map(fractionalPlaces),
  )
  decimals[loc.currency] = homeDecimals
  const fmt = (n: number) => props.property && !loc.currency ? "—" : fmtMoney(n || 0, loc, homeDecimals)
  const [reference, setReference] = useState("")
  const split = useSplitReason(error, reference)
  // one key per "Take advance": a retry after a lost response replays
  const [advKey, setAdvKey] = useState(newIdempotencyKey)
  const [busy, setBusy] = useState(false)
  const [link, setLink] = useState<{ url: string; message: string; test_mode: boolean } | null>(
    null,
  )
  const [copied, setCopied] = useState(false)

  if (!deposit.can_take && !deposit.paid) return null

  function open(m: "record" | "link") {
    clear()
    setRequested({ mode: "", currency: "" })
    setMode(m)
    setError(null)
    setAmount(String(deposit.due || ""))
  }

  function fullAmount(currency: string, payMode = tender.mode) {
    // FX coverage uses the ledger's rounding even if an earlier payment has more digits.
    const places = currency === loc.currency || settlementDecimals === undefined
      ? decimals : { ...decimals, [loc.currency]: settlementDecimals }
    return tenderAmount(deposit.due, currency, loc.currency, settlementRates, places, takesExact(loc, payMode))
  }

  async function record() {
    let pending: Window | null = null
    setBusy(true)
    setError(null)
    try {
      if (!paymentReady) throw new Error(t("Choose an available payment method and currency."))
      if (foreign && !fx?.quote) throw new Error(fx?.error || t("Wait for the settlement preview."))
      pending = prepare()
      await ensureUnlocked()
      const r = await call<{ folio: string; deposit: DepositState }>("kamra.api.record_advance", {
        reservation: props.reservation,
        amount: Number(amount),
        mode: tender.mode, currency: foreign ? payCurrency : undefined, quote_id: fx?.quote?.quote_id,
        reference: reference.trim() || undefined, ...split.args(reference),
        idempotency_key: advKey,
      })
      setAdvKey(newIdempotencyKey())
      props.onChanged(r.deposit)
      setMode(null)
      setReference("")
      split.clear()
      await posted(r.folio, advKey, pending)
    } catch (e) {
      pending?.close()
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  async function sendLink() {
    setBusy(true)
    setError(null)
    try {
      const r = await call<{
        url: string
        message: string
        test_mode: boolean
        deposit: DepositState
      }>("kamra.api.deposit_payment_link", {
        reservation: props.reservation,
        amount: Number(amount) || undefined,
      })
      setLink(r)
      props.onChanged(r.deposit)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  async function simulate() {
    setBusy(true)
    setError(null)
    try {
      const r = await call<{ deposit: DepositState }>("kamra.api.simulate_payment_link", {
        reservation: props.reservation,
      })
      props.onChanged(r.deposit)
      setLink(null)
      setMode(null)
    } catch (e) {
      setError(serverError(e))
    } finally {
      setBusy(false)
    }
  }

  const waPhone = (props.guestPhone || "").replace(/[^\d]/g, "")
  const secured = deposit.expected > 0 && deposit.due <= 0

  return (
    <div className="rounded-xl border border-line bg-surface p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-semibold text-ink">{t("Deposit")}</h3>
        <span
          className={
            "rounded-full px-2 py-0.5 text-xs font-medium " +
            (secured
              ? "bg-success-subtle text-success-ink"
              : deposit.paid > 0
                ? "bg-warning-subtle text-warning-ink"
                : "bg-subtle text-secondary-ink")
          }
        >
          {secured
            ? t("Secured")
            : deposit.paid > 0
              ? t("Part paid")
              : t("Not paid")}
        </span>
      </div>
      <dl className="mt-2 grid grid-cols-3 gap-2 text-sm">
        <div>
          <dt className="text-xs text-muted-ink">
            {deposit.pct > 0 ? t("Expected ({pct}%)", { pct: deposit.pct }) : t("Expected")}
          </dt>
          <dd className="font-semibold tabular-nums text-ink">
            {deposit.expected > 0 ? fmt(deposit.expected) : "-"}
          </dd>
        </div>
        <div>
          <dt className="text-xs text-muted-ink">{t("Received")}</dt>
          <dd className="font-semibold tabular-nums text-success-ink">{fmt(deposit.paid)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-ink">{t("Still due")}</dt>
          <dd
            className={
              "font-semibold tabular-nums " +
              (deposit.due > 0 ? "text-danger-text" : "text-muted-ink")
            }
          >
            {fmt(deposit.due)}
          </dd>
        </div>
      </dl>
      <p className="mt-2 text-xs text-muted-ink">
        {t("Carried to the guest folio - at check-in it counts against the bill.")}
      </p>

      {receipt && <a className="inline-block rounded bg-accent-subtle px-3 py-2 font-semibold text-accent-ink print:hidden" href={receipt.href}>{t("Print receipt")}</a>}

      {deposit.link_url && !link && (
        <p className="mt-2 flex items-center gap-1.5 truncate text-xs text-muted-ink">
          <Link2 className="size-3.5 shrink-0" aria-hidden />
          {t("Link sent")}
          {deposit.link_amount ? ` · ${fmt(deposit.link_amount)}` : ""} ·{" "}
          <a href={deposit.link_url} target="_blank" rel="noreferrer" className="truncate text-accent-ink hover:underline">
            {deposit.link_url}
          </a>
        </p>
      )}

      {deposit.can_take && !mode && (
        <div className="mt-3 flex flex-wrap gap-2">
          <Button variant="outline" onClick={() => open("record")}>
            {t("Record payment")}
          </Button>
          {loc.integrations.payment_gateways.length > 0 && (
            <Button variant="outline" onClick={() => open("link")}>
              <Link2 className="size-4" aria-hidden />
              {t("Send payment link")}
            </Button>
          )}
        </div>
      )}

      {mode && (
        <div className="mt-3 space-y-3 rounded-lg bg-canvas p-3">
          {mode === "record" && <TenderPicker home={loc.currency} chosen={tender} modes={modes} rates={settlementRates} rateDetails={rateDetails}
            onChange={(choice) => {
              setRequested(choice)
              if (choice.currency !== payCurrency || amount === fullAmount(payCurrency)) setAmount(fullAmount(choice.currency, choice.mode))
            }} />}
          <TenderInput currency={mode === "record" ? payCurrency : loc.currency} value={amount}
            decimals={decimals[mode === "record" ? payCurrency : loc.currency]}
            full={fullAmount(mode === "record" ? payCurrency : loc.currency)}
            onChange={setAmount} />

          {mode === "record" && (
            <>
              {tender.mode && tender.mode !== "Cash" && (
                <input
                  className={inputCls}
                  placeholder={t("Card slip / transfer ref (optional)")}
                  value={reference}
                  onChange={(e) => setReference(e.target.value)}
                />
              )}
              <SplitReason {...split} className={inputCls} />
              {foreign && <SettlementPreview result={fx} amount={Number(amount)} balance={deposit.due} decimals={decimals} />}
              <div className="flex gap-2">
                <Button disabled={busy || split.missing || preference === undefined || !paymentReady || !(Number(amount) > 0) || (foreign && !fx?.quote)} onClick={record}>
                  {busy ? t("Saving…") : t("Record {amt}", { amt: foreign?`${payCurrency} ${amount}`:fmt(Number(amount) || 0) })}
                </Button>
                <Button variant="ghost" onClick={() => setMode(null)}>
                  {t("Cancel")}
                </Button>
              </div>
            </>
          )}

          {mode === "link" && !link && (
            <div className="flex gap-2">
              <Button disabled={busy || !loc.currency || !(Number(amount) > 0)} onClick={sendLink}>
                {busy ? t("Creating…") : t("Create link for {amt}", { amt: foreign?`${payCurrency} ${amount}`:fmt(Number(amount) || 0) })}
              </Button>
              <Button variant="ghost" onClick={() => setMode(null)}>
                {t("Cancel")}
              </Button>
            </div>
          )}

          {mode === "link" && link && (
            <div className="space-y-2">
              <p className="break-all rounded-md border border-line bg-surface px-2.5 py-2 text-xs text-secondary-ink">
                {translate(link.message)}
              </p>
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="outline"
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(link.message)
                      setCopied(true)
                      setTimeout(() => setCopied(false), 1500)
                    } catch {
                      /* clipboard blocked - the text is selectable */
                    }
                  }}
                >
                  {copied ? <Check className="size-4" aria-hidden /> : <Copy className="size-4" aria-hidden />}
                  {copied ? t("Copied") : t("Copy message")}
                </Button>
                {waPhone && (
                  <a
                    className="inline-flex items-center gap-1.5 rounded-lg border border-control px-3 py-2 text-sm font-medium text-secondary-ink hover:bg-canvas"
                    href={`https://wa.me/${waPhone}?text=${encodeURIComponent(link.message)}`}
                    target="_blank"
                    rel="noreferrer"
                  >
                    <MessageCircle className="size-4" aria-hidden />{translate("WhatsApp")}</a>
                )}
                {link.test_mode && (
                  <Button variant="ghost" disabled={busy} onClick={simulate}>
                    {t("Simulate payment (test mode)")}
                  </Button>
                )}
              </div>
              <p className="text-xs text-muted-ink">
                {t("When the guest pays, the deposit posts here automatically.")}
              </p>
            </div>
          )}
        </div>
      )}

      {error && (
        <div className="mt-3 rounded-lg border border-danger-line bg-danger-subtle px-3 py-2 text-sm text-danger-ink">
          {translate(error)}
        </div>
      )}
    </div>
  )
}
