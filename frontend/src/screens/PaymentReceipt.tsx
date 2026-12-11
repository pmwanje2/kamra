import { BillingActions, useBillingDocuments } from "../components/BillingOutput"
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react"
import { flushSync } from "react-dom"
import { useParams } from "react-router-dom"
import { frappeFetch, serverError } from "../lib/api"
import { serverLang, useT } from "../lib/i18n"
import { formatDate } from "../lib/utils"
import { printWithOrientation } from "../lib/print"
import { Button } from "../components/ui/button"

type Status = "original" | "copy" | "void"
interface Receipt {
  header: { kind: string; title: string; receipt_no: string; business_date: string; received_on: string; printed_on: string;
    status: Status; revision: number; paper: string; amount_in_words: string; reprint_reason_required: number;
    void_reason?: string; cancelled_on?: string; transferred_to?: string }
  property: { name: string; legal_name: string; address: string; phone: string; email: string; gstin: string;
    tax_id_label: string; logo_url?: string; currency: string; locale?: string }
  party: { guest_name: string; bill_to: string }
  stay: { reservation: string; room_label: string; check_in: string; check_out: string }
  payment: { amount: number; currency: string; mode: string; reference?: string; received_by: string;
    fx_currency?: string; fx_amount?: number; exchange_rate?: number; exchange_rate_date?: string }
  running: { stay_total: number; paid_to_date: number; balance_due: number; credit?: number }
  applied_tax_invoice?: string | null
  applied_to?: string[]
  legal_note: string
}

function dateTime(value?: string) {
  return value && `${formatDate(value.slice(0, 10))} ${value.slice(11, 16)}`.trim()
}

function receiptLegend(header: Receipt["header"], t: ReturnType<typeof useT>["t"]) {
  if (header.status === "void") return t("VOID")
  return header.revision > 1 ? t("COPY {n}", { n: header.revision - 1 }) : t("ORIGINAL")
}

export default function PaymentReceipt() {
  const { folio = "", payment = "" } = useParams()
  return <ReceiptPage key={JSON.stringify([folio, payment])} folio={folio} payment={payment} />
}

function ReceiptPage({ folio, payment }: { folio: string; payment: string }) {
  const { lang, t } = useT()
  const billing = useBillingDocuments(folio)
  const [doc, setDoc] = useState<Receipt>()
  const [reason, setReason] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const activeRef = useRef(false)
  useLayoutEffect(() => {
    activeRef.current = true
    return () => { activeRef.current = false }
  }, [folio, payment])
  const seqRef = useRef(0)
  const refreshReceipt = useCallback(async () => {
    const seq = ++seqRef.current
    const params = new URLSearchParams({ folio, payment, _lang: serverLang() })
    try {
      const { message } = await frappeFetch<{message: Receipt}>(`/api/method/kamra.receipts.payment_receipt?${params}`)
      if (activeRef.current && seq === seqRef.current) setDoc(message)
    } catch (e) {
      if (activeRef.current && seq === seqRef.current) setError(serverError(e))
    }
  }, [folio, payment])
  useEffect(() => { void refreshReceipt() }, [lang, refreshReceipt])
  if (!doc) return <p role="status">{error || t("Loading…")}</p>
  const { header, property, party, stay, running, payment: tender } = doc
  const money = (amount: number, currency = property.currency) => new Intl.NumberFormat(property.locale || undefined,
    { style: "currency", currency, currencyDisplay: "code" }).format(amount)
  const needsReason = header.revision > 1 && !!header.reprint_reason_required
  const thermal = header.paper === "80mm"
  const status = receiptLegend(header, t)
  const facts = [
    [t("Receipt No."), header.receipt_no], [t("Business date"), header.business_date && formatDate(header.business_date)],
    [t("Received on"), dateTime(header.received_on)], [t("Guest"), party.guest_name],
    [t("Bill to"), party.bill_to !== party.guest_name && party.bill_to], [t("Stay"), stay.reservation],
    [t("Room"), stay.room_label], [t("Stay dates"), [stay.check_in, stay.check_out].filter(Boolean).map(formatDate).join(" – ")],
    [t("Method"), tender.mode], [t("Reference"), tender.reference],
    [t("Foreign amount"), tender.fx_currency && money(tender.fx_amount!, tender.fx_currency)],
    [t("Exchange rate"), tender.fx_currency && [tender.exchange_rate, tender.exchange_rate_date && formatDate(tender.exchange_rate_date)].filter(Boolean).join(" · ")],
    [t("Void reason"), header.void_reason], [t("Cancelled on"), dateTime(header.cancelled_on)], [t("Transferred to"), header.transferred_to],
  ]
  async function print() {
    setBusy(true)
    setError("")
    try {
      const { message } = await frappeFetch<{message?: {receipt?: Receipt | null}}>(
        "/api/method/kamra.receipts.record_receipt_print", {
          method: "POST", body: JSON.stringify({ folio, payment, reason, _lang: serverLang(lang) }), allowRetry: false,
        })
      if (!activeRef.current) return
      const printed = message?.receipt
      if (!printed) {
        await refreshReceipt()
        return
      }
      seqRef.current += 1
      flushSync(() => { if (activeRef.current) setDoc(printed) })
      if (!activeRef.current) return
      setReason("")
      printWithOrientation({ reportKey: "payment-receipt", width: "narrow", delayMs: 0 })
      if (!activeRef.current) return
      setDoc(prev => prev && ({ ...prev, header: { ...prev.header,
        status: printed.header.status === "void" ? "void" : "copy", revision: printed.header.revision + 1 } }))
    } catch (e) {
      if (!activeRef.current) return
      setError(serverError(e))
      await refreshReceipt()
    } finally { if (activeRef.current) setBusy(false) }
  }
  return <main className="mx-auto max-w-3xl p-4 text-ink print:p-0">
    <style>{thermal ? "@page { size: auto; margin: 0 }" : "@page { margin: 15mm }"}</style>
    <div className="mb-4 flex flex-wrap items-end justify-end gap-3 print:hidden">
      <BillingActions folio={folio} documents={billing?.receipts?.filter(d => d.name === header.receipt_no && (!d.payment || d.payment === payment)) ?? []}
        reason={reason} onIssued={() => void refreshReceipt()} />
      {needsReason && <label>{t("Reprint reason")}<input className="ms-2 rounded border border-control bg-surface p-2"
        value={reason} onChange={event => setReason(event.target.value)} /></label>}
      <Button disabled={busy || (needsReason && !reason.trim())} onClick={print}>{t("Print")}</Button>
      {error && <p role="alert">{error}</p>}
    </div>
    <article className={`relative mx-auto space-y-5 rounded-xl border border-line bg-surface p-6 print:rounded-none print:border-0 ${thermal ? "print:max-w-[72mm] print:p-1" : ""}`}>
      {header.status === "void" && <div aria-hidden className="pointer-events-none absolute inset-0 hidden items-center justify-center print:flex">
        <b className="-rotate-45 text-6xl text-danger-ink opacity-25">{t("VOID")}</b></div>}
      <header className="border-b border-line pb-4">
        {property.logo_url && <img alt="" className="mb-2 max-h-14 max-w-full" src={property.logo_url} />}
        <h1 className="text-xl font-semibold">{property.legal_name || property.name}</h1>
        <p>{property.address}</p><p>{[property.phone, property.email].filter(Boolean).join(" · ")}</p>
        {property.gstin && <p>{property.tax_id_label} {property.gstin}</p>}
      </header>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="rounded-full bg-info-subtle px-3 py-1 font-semibold text-info-ink">{t(header.title)}</h2>
        <strong role="status" className={`rounded px-2 py-1 text-sm ${header.status === "void" ? "bg-danger-subtle text-danger-ink" : header.status === "copy" ? "bg-info-subtle text-info-ink" : "bg-success-subtle text-success-ink"}`}>{status}</strong>
      </div>
      <dl className={`grid gap-3 sm:grid-cols-2 ${thermal ? "print:grid-cols-1" : "print:grid-cols-2"}`}>
        {facts.filter(([, value]) => value).map(([label, value]) => <div key={String(label)}>
          <dt className="text-xs text-muted-ink">{label}</dt><dd className="break-words">{value}</dd></div>)}
      </dl>
      <section className="border-y border-line py-3"><strong className="text-2xl tabular-nums">{money(tender.amount, tender.currency)}</strong>
        <p>{header.amount_in_words}</p></section>
      <dl>{[[t("Stay total"), running.stay_total], [t("Paid to date"), running.paid_to_date],
        [t("Balance due"), running.balance_due], ...(running.credit ? [[t("Credit"), running.credit]] : [])].map(([label, value]) =>
        <div key={label} className="flex justify-between gap-2"><dt>{label}</dt><dd>{money(Number(value))}</dd></div>)}</dl>
      {doc.applied_to?.map(n => <p key={n}>{n === doc.applied_tax_invoice ? t("Applied to Tax Invoice {n}", { n }) : t("Applied to Invoice {n}", { n })}</p>)}
      <p>{header.kind === "refund" ? t("Refund paid by {mode}.", {mode: tender.mode}) : doc.legal_note && t(doc.legal_note)}</p>
      <footer><p>{t("Received by {name}", { name: tender.received_by })}</p>
        <p className="mt-10 max-w-64 border-t border-control text-sm text-muted-ink">{t("Signature")}</p></footer>
    </article>
  </main>
}
