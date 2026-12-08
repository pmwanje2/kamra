import { useEffect, useState } from "react"
import { call, postRaw, serverError } from "../lib/api"
import { useT } from "../lib/i18n"
import { Button } from "./ui/button"

interface OutputDocument {
  doctype: "Sales Invoice" | "Payment Entry"
  name: string
  kind?: string
  recipients?: string[]
  reprint_reason_required?: number
  payment?: string
  advances?: {payment_entry: string; allocated_amount: number}[]
  outstanding?: number
}
interface Catalog {
  available: boolean
  charged_company?: string
  invoice?: OutputDocument
  receipts?: OutputDocument[]
  credit_notes?: OutputDocument[]
}

export function useBillingDocuments(folio?: string, revision?: unknown) {
  const [result, setResult] = useState<{folio: string; revision: unknown; catalog: Catalog}>()
  useEffect(() => {
    let current = true
    if (folio) void (async () => {
      try {
        const catalog = await call<Catalog>("kamra.receipts.billing_documents", {folio})
        if (current && catalog?.available) setResult({folio, revision, catalog})
      } catch { /* Optional output capability. Desk printing remains available. */ }
    })()
    return () => { current = false }
  }, [folio, revision])
  return result && result.folio === folio && result.revision === revision ? result.catalog : undefined
}

export function BillingActions({folio, documents, reason: deskReason, mode = "document", onIssued}: {
  folio: string; documents: OutputDocument[]; reason?: string
  mode?: "document" | "checkout" | "credit"; onIssued?: () => void
}) {
  const { t } = useT()
  const [to, setTo] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState("")
  const [reason, setReason] = useState("")
  if (!documents.length) return null
  const recipients = (documents[0].recipients ?? []).filter(address => documents.every(doc =>
    doc.recipients?.some(other => other.toLowerCase() === address.toLowerCase())))
  const issueReason = deskReason ?? reason
  async function issue(email: boolean) {
    setBusy(true)
    setMessage("")
    const viewer = !email && mode === "credit" ? window.open("", "_blank") : null
    if (viewer) viewer.opener = null
    try {
      if (email) {
        const outcome = await call<{sent_to: string[]; not_sent_to: string[]}>("kamra.receipts.email_billing_documents", {folio, reason: issueReason,
          documents: documents.map(({doctype, name}) => ({doctype, name})), recipients: to})
        setTo(outcome.not_sent_to.length ? outcome.not_sent_to.join(", ") : null)
        setMessage([
          outcome.sent_to.length && t("Queued") + ": " + outcome.sent_to.join(", "),
          outcome.not_sent_to.length && t("Not sent") + ": " + outcome.not_sent_to.join(", "),
        ].filter(Boolean).join(" · "))
      } else {
        const {doctype, name} = documents[0]
        const response = await postRaw("/api/method/kamra.receipts.document_pdf", {folio, doctype, name, reason: issueReason})
        if (!response.ok) throw {status: response.status, body: await response.text()}
        if (!response.headers.get("content-type")?.includes("application/pdf")) throw new Error(t("Download failed"))
        const url = URL.createObjectURL(await response.blob())
        if (viewer && !viewer.closed) {
          viewer.location.replace(url)
        } else {
          const link = document.createElement("a")
          link.href = url
          link.download = name.replace(/[^A-Za-z0-9._-]+/g, "-") + ".pdf"
          link.click()
        }
        window.setTimeout(() => URL.revokeObjectURL(url), 60000)
      }
      onIssued?.()
    } catch (error) {
      viewer?.close()
      setMessage(serverError(error))
    }
    finally { setBusy(false) }
  }
  return <span className="inline-flex flex-wrap items-center gap-2 print:hidden">
    {deskReason === undefined && documents.some(d => d.reprint_reason_required) && <label>{t("Reprint reason")}
      <input value={reason} onChange={event => setReason(event.target.value)} className="rounded border border-control bg-surface p-2" /></label>}
    {to === null && <Button type="button" variant="outline" disabled={busy}
      onClick={() => { setMessage(""); setTo(recipients.join(", ")) }}>
      {mode === "checkout" ? t("Email invoice and receipts") : t("Email")}</Button>}
    {mode !== "checkout" && <Button type="button" variant="outline" disabled={busy} onClick={() => void issue(false)}>
      {mode === "credit" ? t("Print credit note (PDF)") : t("Download PDF")}</Button>}
    {to !== null && <><label>{t("Recipients")} <input value={to} disabled={busy}
      onChange={event => setTo(event.target.value)} className="rounded border border-control bg-surface p-2" /></label>
      <Button type="button" disabled={busy || !to.trim()} onClick={() => void issue(true)}>{t("Send")}</Button>
      <Button type="button" disabled={busy} variant="outline" onClick={() => setTo(null)}>{t("Cancel")}</Button></>}
    {message && <span role="status">{message}</span>}
  </span>
}

export function CheckoutEmail({folio}: {folio: string}) {
  const catalog = useBillingDocuments(folio)
  if (!catalog?.invoice) return null
  const receipts = catalog.receipts?.filter(row => row.kind !== "Refund" && row.kind !== "Security Deposit") ?? []
  return <BillingActions folio={folio} mode="checkout"
    documents={[catalog.invoice, ...receipts]} />
}
