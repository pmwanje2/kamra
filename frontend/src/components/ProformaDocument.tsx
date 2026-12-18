import { useState } from "react"
import { call, serverError } from "../lib/api"
import { Button } from "./ui/button"
import { useT } from "../lib/i18n"
import { decimalRatio } from "../lib/decimalRatio"
import { fmtMoney, moneyDigits, type MoneyContext } from "../lib/money"
import { formatDate } from "../lib/utils"
import { DocumentLetterhead, type LetterheadProperty } from "./DocumentLetterhead"

interface EstimateLine {
  posting_date: string
  stay_date?: string | null
  description?: string | null
  charge_type?: string
  total: number
  included_elements?: string[]
}

export interface Proforma {
  proforma: string
  issued_on?: string
  revision?: number
  is_void?: boolean
  invoice: {
    can_deliver_proforma?: boolean
    folio: { name: string; payments_total: number; charges: EstimateLine[] }
    property: LetterheadProperty & MoneyContext
    guest: { name: string }
    bill_to?: { name?: string | null } | null
    stay: { reservation?: string | null; room?: string | null; room_number?: string | null; room_type?: string | null
      room_type_name?: string | null; check_in?: string; check_out?: string; nights?: number }
    document?: { date: string }
    projected_lines: EstimateLine[]
    commercial_projected_lines?: EstimateLine[]
    lines?: EstimateLine[]
    commercial_lines?: EstimateLine[]
    estimate: { grand_total: number; balance: number }
    payments?: Array<{ row: string; posting_date: string; amount: number; mode: string; mode_label?: string
      reference?: string | null; receipt_no?: string; payment_entry?: string }>
    tax_display?: { amount: number; label: string; inclusive: boolean } | null
  }
}

export function ProformaDocument({ payload, canDeliver = payload.invoice.can_deliver_proforma }: { payload: Proforma; canDeliver?: boolean }) {
  const { t } = useT()
  const { property, guest, stay, folio, estimate, payments, tax_display: tax } = payload.invoice
  const [sending, setSending] = useState(false)
  const [feedback, setFeedback] = useState("")
  async function email() {
    setSending(true)
    setFeedback("")
    try {
      const result = await call<{ sent_to: string }>("kamra.api.email_proforma", { proforma: payload.proforma })
      setFeedback(t("Email queued for {email}.", { email: result.sent_to }))
    } catch (error) {
      setFeedback(serverError(error))
    } finally {
      setSending(false)
    }
  }
  const payee = payload.invoice.bill_to?.name?.trim()
  const guestName = guest.name?.trim()
  const currencyDigits = moneyDigits(property.currency, property.decimals ?? undefined)
  const amount = (value: number) => {
    const n = Number(value)
    if (currencyDigits || !Number.isFinite(n) || Number.isInteger(n)) return fmtMoney(value, property, currencyDigits)
    // Historic receipts can carry subunits even when the currency normally prints whole amounts.
    const [, scale] = decimalRatio(n)
    return fmtMoney(n, property, scale.toString().length - 1)
  }
  const posted = payload.invoice.commercial_lines ?? payload.invoice.lines ?? folio.charges
  const projected = payload.invoice.commercial_projected_lines ?? payload.invoice.projected_lines
  const lines = [...posted, ...projected]
  return <article className="space-y-5 rounded-lg bg-surface p-4 text-ink sm:p-6 print:p-0">
    {canDeliver && <div className="flex flex-wrap items-center gap-3 print:hidden">
      <a className="font-medium text-accent-ink underline" download
        href={`/api/method/kamra.api.download_proforma_pdf?proforma=${encodeURIComponent(payload.proforma)}`}>{t("Download PDF")}</a>
      <Button variant="outline" disabled={sending} onClick={() => void email()}>{sending ? t("Sending…") : t("Email")}</Button>
      <span role="status">{feedback}</span>
    </div>}
    <DocumentLetterhead property={property} />
    <header className="flex flex-wrap items-center gap-3 border-y border-line py-3">
      <h1 className="text-xl font-semibold">{t("Proforma")} · {payload.proforma}</h1>
      <span>{formatDate(payload.issued_on || payload.invoice.document?.date)}</span>
    </header>
    <section>
      <p className="font-semibold">{payee ? <>{t("Bill to")}: {payee}</> : guestName}</p>
      {payee && guestName && payee !== guestName && <p>{t("Guest")}: {guestName}</p>}
      <p>{[stay.reservation, stay.room_number || stay.room, stay.room_type_name || stay.room_type].filter(Boolean).join(" · ")}</p>
      {stay.reservation && <p>{formatDate(stay.check_in)} → {formatDate(stay.check_out)} · {t("Nights")}: {stay.nights}</p>}
    </section>
    <table className="w-full text-start text-sm">
      <thead><tr><th className="text-start">{t("Date")}</th><th className="text-start">{t("Description")}</th><th className="text-end">{t("Amount")}</th></tr></thead>
      <tbody>{lines.map((line, i) => <tr key={i} className="border-t border-line"><td>{formatDate(line.stay_date || line.posting_date)}</td>
        <td>{line.description || line.charge_type}{line.included_elements?.length ? <small className="ms-2 text-muted-ink">{t("Includes {items}", { items: line.included_elements.join(", ") })}</small> : null}{i >= posted.length && <small className="ms-2 text-muted-ink">{t("Projected")}</small>}</td><td className="text-end tabular-nums">{amount(line.total)}</td></tr>)}</tbody>
    </table>
    <section><h2 className="font-semibold">{t("Deposits and payments received")}</h2>
      <ul>{payments?.map(p => <li key={p.row || p.receipt_no || p.payment_entry} className="flex flex-wrap justify-between gap-2 border-b border-line py-1 text-sm">
        <span>{[formatDate(p.posting_date), p.mode_label || p.mode, p.reference, p.receipt_no || p.payment_entry].filter(Boolean).join(" · ")}</span>
        <span className="tabular-nums">{amount(p.amount)}</span>
      </li>)}</ul>
    </section>
    <dl className="ms-auto grid w-fit grid-cols-[1fr_auto] gap-x-6 text-end tabular-nums">
      <dt>{t("Estimated total")}</dt><dd>{amount(estimate.grand_total)}</dd>
      {tax && tax.amount > 0 && <><dt>{tax.inclusive ? t("of which {tax} ≈", { tax: tax.label }) : t("{tax} ≈", { tax: tax.label })}</dt><dd>{amount(tax.amount)}</dd></>}
      <dt>{t("Less received")}</dt><dd>{amount(folio.payments_total)}</dd>
      <dt>{t("Estimated balance due")}</dt><dd>{amount(Math.max(0, estimate.balance))}</dd>
      {estimate.balance < 0 && <><dt>{t("Credit on stay")}</dt><dd>{amount(-estimate.balance)}</dd></>}
    </dl>
    <footer className="border-t border-line pt-3 text-sm">{t("Pro forma – estimate only, not a tax invoice. The tax invoice is issued at check-out.")}</footer>
  </article>
}
