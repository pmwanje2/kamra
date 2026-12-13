import { useEffect, useRef, useState } from "react"
import { call, newIdempotencyKey } from "../lib/api"
import { useT } from "../lib/i18n"
import { Button } from "./ui/button"

export interface Capability {
  id: string
  folio: string
  kind?: "folio" | "deposit_refund"
  payment_entry?: string
  enabled: boolean
  hidden?: boolean
  why?: string
}
type Approver = { user: string; full_name: string }
export interface Pending {
  name: string
  workflow_state: string
  paid_amount: number
  home_amount?: number | null
  base_paid_amount?: number
  destination_tender?: string
  mode_of_payment: string
  paid_from_account_currency?: string | null
  paid_to_account_currency?: string | null
  kamra_correction_row: string
  approvers: Approver[]
}
export interface RefundOptions {
  kind?: "folio" | "deposit_refund"
  folio?: string
  reservation?: string | null
  treasury_only?: boolean
  due: number
  available?: number
  tenders: { row: string; mode: string; default_refund_mode?: string; refundable: number }[]
  enabled_modes: string[]
  cash_modes: string[]
  cross_tender_reasons: { code: string; description: string }[]
  lanes: { L1: { enabled: boolean; limit: number }; L2?: { enabled?: boolean }; L3?: { enabled?: boolean } }
  cash_payout: { enabled: boolean }
  can_checkout_with_pending_refund?: boolean
  pending_requests: Pending[]
  deposit?: RefundOptions | null
  actions?: Capability[]
}
type Run = (fn: (pin?: string) => Promise<unknown>, money?: boolean) => Promise<void>

export function PendingRequest({ pe, actions, busy, run, retry }: {pe: Pending; actions: Capability[]; busy: boolean; run: Run; retry?: () => void}) {
  const { t } = useT()
  const [reference, setReference] = useState("")
  const [user, setUser] = useState("")
  const [pin, setPin] = useState("")
  const action = (id: string) => actions.find(a => a.id === id && !a.hidden && a.payment_entry === pe.name)
  const payout = action("pay_out_refund")
  const submit = (method: string, args = {}) => {
    const isPayout = method === "kamra.api.pay_out_folio_refund"
    return run(async pin => {
      const result = await call(method, {payment_entry: pe.name, ...args, ...(pin ? {pin_secret:pin} : {})})
      if (isPayout) setReference("")
      return result
    }, isPayout)
  }
  return <article className="space-y-2 border-t pt-3">
    <p>{pe.name} · {t(pe.workflow_state)} · {pe.paid_from_account_currency || pe.paid_to_account_currency} {pe.paid_amount} · {pe.mode_of_payment}</p>
    {action("approve_refund")?.enabled && <fieldset className="flex flex-wrap gap-2">
      <legend>{t("Supervisor approval")}</legend>
      <select aria-label={t("Supervisor")} value={user} onChange={e => setUser(e.target.value)}>
        <option value="">{t("Select…")}</option>
        {pe.approvers.map(a => <option key={a.user} value={a.user}>{a.full_name}</option>)}
      </select>
      <input aria-label={t("Supervisor PIN")} type="password" autoComplete="off" value={pin} onChange={e => setPin(e.target.value)} />
      <Button disabled={busy || !pin || !user} onClick={() => {
        setPin("")
        void submit("kamra.api.approve_folio_refund", {pin_secret:pin, supervisor_user:user})
      }}>{t("Approve refund")}</Button>
    </fieldset>}
    {action("send_refund_for_release")?.enabled && <Button disabled={busy} onClick={() => void submit("kamra.api.send_refund_for_release")}>{t("Send to Approvals / Chat")}</Button>}
    {payout?.why === "no_open_till" && <p>{t("Open your till to pay out cash, or refund to how the guest paid.")}</p>}
    {payout?.enabled && <label>{t("Terminal approval code / receipt reference")}
      <input value={reference} onChange={e => setReference(e.target.value)} />
      <Button disabled={busy || !reference.trim()} onClick={() => void submit("kamra.api.pay_out_folio_refund", {reference_no:reference})}>{t("Pay Out")}</Button>
    </label>}
    {action("retry_refund")?.enabled && retry && <Button disabled={busy} onClick={retry}>{t("Retry")}</Button>}
    {action("withdraw_refund")?.enabled && <Button disabled={busy} onClick={() => void submit("kamra.api.withdraw_folio_refund")}>{t("Withdraw")}</Button>}
  </article>
}

export default function CheckoutRefund({ folio, reservation, options, actions, fmt, busy, run, receipt, homeCurrency }: {
  homeCurrency?: string; folio: string; reservation?: string; options: RefundOptions; actions: Capability[]; fmt: (amount: number) => string
  busy: boolean; run: Run; receipt: (payment: string) => void
}) {
  const { t } = useT()
  const isDeposit = options.kind === "deposit_refund"
  const [selected, setSelected] = useState("")
  const [retryAmount, setRetryAmount] = useState<number | null>(null)
  const [override, setOverride] = useState("")
  const [reason, setReason] = useState("")
  const [ref, setRef] = useState("")
  const [note, setNote] = useState(isDeposit ? t("Security deposit refund at check-out") : t("Refund of overpayment at check-out"))
  const receiptSelect = useRef<HTMLSelectElement>(null)
  const keys = useRef(new Map<string,string>())
  const available = options.tenders.filter(p => p.refundable > 0)
  const source = available.find(p => p.row === selected) ?? (retryAmount === null ? available[0] : undefined)
  useEffect(() => { setRef("") }, [source?.row])
  const mode = override || source?.default_refund_mode || source?.mode || ""
  const cross = mode !== source?.mode
  const amount = Math.min(options.available ?? options.due, source?.refundable ?? 0, retryAmount ?? Infinity)
  const pendingNames = new Set(options.pending_requests.map(pe => pe.name))
  const caps = actions.filter(a => a.folio === folio && !a.hidden && (
    isDeposit
      ? (a.kind === "deposit_refund" || a.id === "request_deposit_refund" || a.id === "request_deposit_treasury_refund" || (a.payment_entry ? pendingNames.has(a.payment_entry) : false))
      : a.kind !== "deposit_refund"
  ))
  const local = !isDeposit && caps.some(a => a.id === "refund_local" && a.enabled)
  const request = isDeposit
    ? (caps.find(a => a.id === "request_deposit_refund") ?? caps.find(a => a.id === "request_refund"))
    : caps.find(a => a.id === "request_refund")
  const l1 = !options.treasury_only && !cross && options.lanes.L1.enabled && amount <= options.lanes.L1.limit
  const treasury = isDeposit
    ? caps.some(a => (a.id === "request_deposit_treasury_refund" || a.id === "request_treasury_refund") && a.enabled)
    : caps.some(a => a.id === "request_treasury_refund" && a.enabled)
  const remoteApproval = treasury && (options.treasury_only || (!l1 && options.lanes.L2?.enabled === false))
  const noTill = !local && (options.cash_modes ?? []).includes(mode) && !options.cash_payout.enabled
  const send = (lane: "desk" | "treasury") => run(async pin => {
    if (!source) return
    const intent = JSON.stringify([isDeposit ? "deposit" : "folio", source.row, source.refundable, options.due, amount, mode, reason, lane, note])
    const key = keys.current.get(intent) || newIdempotencyKey()
    keys.current.set(intent, key)
    if (local) {
      const result = await call<{refund?:string}>("kamra.api.refund_folio_payment", {folio, payment_row:source.row, amount, idempotency_key:key, mode, reason:note})
      if (result?.refund) receipt(result.refund)
    } else if (isDeposit) {
      const result = await call<{payment_entry:string; needs_approval:boolean}>("kamra.api.request_security_deposit_refund", {
        reservation: reservation || options.reservation || undefined,
        folio,
        source_row: source.row,
        amount,
        idempotency_key: key,
        ...(pin ? {pin_secret:pin} : {}),
        destination_mode: mode,
        reason_code: cross ? reason : "REF-DEP",
        note,
        lane,
      })
      if (lane === "treasury") await call("kamra.api.send_refund_for_release", {payment_entry:result.payment_entry})
      else if (l1 && !noTill && !result.needs_approval) {
        await call("kamra.api.pay_out_folio_refund", {payment_entry:result.payment_entry, reference_no:ref, ...(pin ? {pin_secret:pin} : {})})
        setRef("")
      }
      setRetryAmount(null)
    } else {
      const result = await call<{payment_entry:string; needs_approval:boolean}>("kamra.api.request_folio_refund", {
        folio, payment_row:source.row, amount, idempotency_key:key, ...(pin ? {pin_secret:pin} : {}), destination_mode:mode, reason_code:cross ? reason : "REF-OVER", note, lane,
      })
      if (lane === "treasury") await call("kamra.api.send_refund_for_release", {payment_entry:result.payment_entry})
      else if (l1 && !noTill && !result.needs_approval) {
        await call("kamra.api.pay_out_folio_refund", {payment_entry:result.payment_entry, reference_no:ref, ...(pin ? {pin_secret:pin} : {})})
        setRef("")
      }
      setRetryAmount(null)
    }
  })
  const invalid = busy || !options.enabled_modes.includes(mode) || (!local && cross && !reason)
  const heading = isDeposit
    ? (options.due > 0 ? t("Security deposit refund due: {amount}", {amount:fmt(options.due)}) : t("Security deposit refund requests"))
    : (options.due > 0 ? t("The guest is owed {amount}", {amount:fmt(options.due)}) : t("Refund requests"))
  return <section className="space-y-3 rounded-lg border p-4">
    <h3>{heading} · {folio}</h3>
    {request?.why === "bridge_upgrade_required" && <p>{t("Native refund requests are unavailable on this site.")}</p>}
    {(local || request?.enabled) && source && amount > 0 && <>
      <label>{t("Original receipt")}
        <select ref={receiptSelect} value={source.row} onChange={e => { setSelected(e.target.value); setRetryAmount(null); setOverride(""); setReason("") }}>
          {available.map(p => <option key={p.row} value={p.row}>{p.row} · {p.mode} · {fmt(p.refundable)}</option>)}
        </select>
      </label>
      {request?.enabled && <details><summary>{t("Another payment method…")}</summary>
        <p>{t("A different payment method always needs a supervisor and a reason.")}</p>
        <select aria-label={t("Another payment method")} value={mode} onChange={e => { setOverride(e.target.value); setReason("") }}>
          {options.enabled_modes.map(m => <option key={m}>{m}</option>)}
        </select>
        {cross && <select aria-label={t("Cross-tender reason")} value={reason} onChange={e => setReason(e.target.value)}>
          <option value="">{t("Select…")}</option>
          {options.cross_tender_reasons.map(r => <option key={r.code} value={r.code}>{r.description}</option>)}
        </select>}
      </details>}
      {local && <label>{t("Refund by")}
        <select value={mode} onChange={e => setOverride(e.target.value)}>
          {options.enabled_modes.map(m => <option key={m}>{m}</option>)}
        </select>
      </label>}
      {local && <label>{t("Reason")}<input value={note} onChange={e => setNote(e.target.value)} /></label>}
      {retryAmount !== null && (!l1 || noTill) && <p>{t("Refund {amount}", {amount:fmt(amount)})}</p>}
      {noTill && <p>{t("Open your till to pay out cash, or refund to how the guest paid.")}</p>}
      {!local && l1 && !noTill && <label>{t("Terminal approval code / receipt reference")}<input value={ref} onChange={e => setRef(e.target.value)} /></label>}
      <Button disabled={invalid || (local ? !note.trim() : l1 && !noTill && !ref.trim())} onClick={() => void send(remoteApproval ? "treasury" : "desk")}>
        {local ? t("Refund {amount}", {amount:fmt(amount)}) : l1 && noTill ? t("Request refund") : l1 ? t("Refund {amount} to {mode}", {amount:fmt(amount), mode})  : remoteApproval ? t("Send to Approvals / Chat") : t("Request supervisor approval")}
      </Button>
      {request?.enabled && treasury && !remoteApproval && <Button disabled={invalid} onClick={() => void send("treasury")}>{t("Send to Approvals / Chat")}</Button>}
    </>}
    {options.pending_requests.map(pe => <PendingRequest key={pe.name} pe={pe} actions={caps} busy={busy} run={run} retry={() => {
      keys.current.clear()
      setSelected(pe.kamra_correction_row)
      const receiptAvailable = available.find(p => p.row === pe.kamra_correction_row)?.refundable ?? 0
      const previousAmount = pe.home_amount === undefined
        ? pe.base_paid_amount ?? (homeCurrency && pe.paid_from_account_currency === homeCurrency ? pe.paid_amount : null)
        : pe.home_amount
      setRetryAmount(previousAmount ?? receiptAvailable)
      setOverride(pe.destination_tender ?? pe.mode_of_payment)
      setReason("")
      setRef("")
      receiptSelect.current?.focus()
    }} />)}
  </section>
}
